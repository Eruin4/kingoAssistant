import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from code_antislop import Checker, DEFAULT_CONFIG, scan


FIXTURES = Path(__file__).with_name("fixtures") / "antislop"
SCRIPT = DEFAULT_CONFIG.with_name("code_antislop.py")


class CheckerTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(DEFAULT_CONFIG.read_text())
        self.checker = Checker(self.config)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def check_source(self, source, suffix=".py", checker=None):
        path = self.root / ("case" + suffix)
        path.write_text(source)
        return (checker or self.checker).check(path)

    def test_each_rule_has_a_positive_fixture(self):
        self.assertEqual(set(self.config["rules"]), {p.stem for p in (FIXTURES / "flag").glob("*.py")})
        for path in sorted((FIXTURES / "flag").glob("*.py")):
            with self.subTest(rule=path.stem):
                findings = self.checker.check(path)
                self.assertIn(path.stem, {f["rule"] for f in findings})
                self.assertTrue(all(f["line"] > 0 for f in findings))
                for finding in findings:
                    self.assertEqual("error" if finding["rule"] in {"hardcoded-secret", "stub-body"} else "warning", finding["severity"])

    def test_clean_fixtures(self):
        for path in sorted((FIXTURES / "clean").glob("*.py")):
            with self.subTest(path=path.name):
                self.assertEqual([], self.checker.check(path))

    def test_stub_variants(self):
        for body in ("...", "return", "return None", "return {}", "return []", "return False",
                     'return "not implemented"', "raise NotImplementedError"):
            with self.subTest(body=body):
                self.assertIn("stub-body", {f["rule"] for f in self.check_source("def pending():\n    " + body + "\n")})

    def test_comment_blocks_and_docstrings(self):
        source = '# def old():\n#     print("old")\ndef current(value):\n    """This function handles values."""\n    return value\n'
        rules = {f["rule"] for f in self.check_source(source)}
        self.assertTrue({"commented-code", "comment-narrator"} <= rules)

    def test_dead_branches_and_code_after_raise(self):
        for source in ('if False:\n    perform()\n', 'if True:\n    perform()\nelse:\n    old()\n',
                       'def result():\n    raise ValueError("Invalid input")\n    old()\n'):
            self.assertIn("dead-code", {f["rule"] for f in self.check_source(source)})

    def test_generic_messages_only_in_error_context(self):
        for source in ('logger.error("error")\n', 'payload = {"error": "failed"}\n'):
            self.assertIn("generic-error", {f["rule"] for f in self.check_source(source)})
        self.assertEqual([], self.check_source('key = "error"\npayload = {"error": "Cannot open schedule storage"}\n'))

    def test_exception_fallbacks_and_contextual_errors(self):
        for body in ('return None', 'continue', 'return parse_date(value)'):
            source = 'def parse(value):\n    for candidate in value:\n        try:\n            process(candidate)\n        except ValueError:\n            ' + body + '\n'
            self.assertIn("silent-fallback", {f["rule"] for f in self.check_source(source)})
        for body in ('return "", "Whisper timed out"', 'return "", f"Whisper timed out after {timeout}s"',
                     'self.close_connection = True'):
            source = 'def parse(value):\n    try:\n        process(value)\n    except ValueError:\n        ' + body + '\n'
            self.assertEqual([], self.check_source(source))

    def test_secret_diagnostics_never_include_values(self):
        fake = "fixture-only-credential"
        for suffix, source in ((".py", 'API_KEY = "' + fake + '"\n'),
                               (".yml", 'API_KEY: "' + fake + '"\n'),
                               (".env", 'API_KEY=' + fake + '\n')):
            findings = self.check_source(source, suffix)
            self.assertEqual(["credential-assignment"], [f["message"] for f in findings])
            self.assertNotIn(fake, json.dumps(findings))
        tokens = ["ghp_" + "a" * 25, "AKIA" + "A" * 16, "sk-" + "a" * 25,
                  "-----BEGIN " + "PRIVATE KEY-----"]
        for fake in tokens:
            findings = self.check_source('value = ' + repr(fake) + '\n')
            self.assertEqual(1, len(findings))
            self.assertEqual("hardcoded-secret", findings[0]["rule"])
            self.assertNotIn(fake, json.dumps(findings))

    def test_inline_ignore_is_a_comment_and_line_scoped(self):
        marker = self.config["ignore_marker"]
        self.assertEqual([], self.check_source('API_KEY = "fixture-only-credential"  # ' + marker + ' -- Fake.\n'))
        findings = self.check_source('message = "' + marker + '"\ndef unfinished():\n    pass\n')
        self.assertEqual(["stub-body"], [f["rule"] for f in findings])

    def test_inline_ignore_in_config_and_examples(self):
        marker = self.config["ignore_marker"]
        for suffix in (".md", ".env", ".yml"):
            source = 'API_KEY="fixture-only-credential"  # ' + marker + ' -- Documented fixture.\n'
            self.assertEqual([], self.check_source(source, suffix))
        source = 'API_KEY="fixture-only-credential # ' + marker + '"\n'
        self.assertEqual(["hardcoded-secret"], [f["rule"] for f in self.check_source(source, ".env")])

    def test_existing_stdout_diagnostic_prevents_silent_fallback(self):
        source = ('def parse(value):\n    try:\n        process(value)\n    except ValueError:\n'
                  '        sys.stdout.write("Cannot parse schedule date")\n        sys.stdout.flush()\n        return None\n')
        self.assertEqual([], self.check_source(source))

    def test_configuration_changes_patterns_severity_and_exclusions(self):
        config = copy.deepcopy(self.config)
        config["comment_rules"]["comment-hedging"] = "custom phrase"
        config["rules"]["comment-hedging"]["severity"] = "error"
        findings = self.check_source('# custom phrase\nvalue = 1\n', checker=Checker(config))
        self.assertEqual("error", findings[0]["severity"])
        config["rules"]["comment-hedging"]["enabled"] = False
        self.assertEqual([], self.check_source('# custom phrase\nvalue = 1\n', checker=Checker(config)))
        for name in ("generated", "vendor", "custom"):
            directory = self.root / name
            directory.mkdir()
            (directory / "bad.py").write_text('def pending():\n    pass\n')
        config["exclude"].append("custom")
        self.assertEqual([], scan(self.root, config))

    def test_cli_exit_codes_and_json(self):
        for name, code in (("comment-step", 0), ("stub-body", 1), ("hardcoded-secret", 1)):
            result = subprocess.run([sys.executable, str(SCRIPT), str(FIXTURES / "flag" / (name + ".py")), "--json"],
                                    text=True, capture_output=True)
            self.assertEqual(code, result.returncode, result.stderr)
            self.assertIn(name, {f["rule"] for f in json.loads(result.stdout)})
        result = subprocess.run([sys.executable, str(SCRIPT), str(FIXTURES / "clean" / "abstract.py")],
                                text=True, capture_output=True)
        self.assertEqual(0, result.returncode)
        self.assertEqual("", result.stdout)
        result = subprocess.run([sys.executable, str(SCRIPT), str(FIXTURES / "flag" / "comment-step.py")],
                                text=True, capture_output=True)
        self.assertIn("comment-step.py:1:comment-step:", result.stdout)
        result = subprocess.run([sys.executable, str(SCRIPT), str(self.root / "missing")],
                                text=True, capture_output=True)
        self.assertEqual(2, result.returncode)


if __name__ == "__main__":
    unittest.main()
