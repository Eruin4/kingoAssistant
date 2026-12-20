#!/usr/bin/env python3
"""Conservative Python AST/comment checks; diagnostics never include source text."""
from __future__ import annotations

import argparse
import ast
import fnmatch
import io
import json
from pathlib import Path
import re
import sys
import tokenize


DEFAULT_CONFIG = Path(__file__).with_name("antislop_rules.json")


class Checker:
    def __init__(self, config: dict):
        self.config = config

    def matches(self, key: str, text: str) -> bool:
        return re.search(self.config[key], text) is not None

    def check(self, path: Path, display: str | None = None) -> list[dict]:
        config = self.config
        findings = {}
        try:
            source = path.read_text(encoding="utf-8-sig")
        except (UnicodeError, OSError):
            return [{"file": display or path.as_posix(), "line": 1, "rule": "parse-error",
                     "severity": config["rules"]["parse-error"]["severity"],
                     "message": config["rules"]["parse-error"]["message"]}]
        lines = source.splitlines()
        comments = {}
        tree = None
        is_python = path.suffix == ".py"
        if is_python:
            try:
                for token in tokenize.generate_tokens(io.StringIO(source).readline):
                    if token.type == tokenize.COMMENT:
                        comments[token.start[0]] = token.string[1:].strip()
                tree = ast.parse(source)
            except (SyntaxError, tokenize.TokenError, IndentationError):  # antislop: ignore -- A parse diagnostic is emitted below.
                tree = None
        else:
            for number, line in enumerate(lines, 1):
                quote = None
                escaped = False
                for index, char in enumerate(line):
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif quote:
                        if char == quote:
                            quote = None
                    elif char in "\"'":
                        quote = char
                    elif char == "#":
                        comments[number] = line[index + 1:].strip()
                        break

        def ignored(line: int) -> bool:
            return config["ignore_marker"] in comments.get(line, "")

        def emit(line: int, rule: str, kind: str | None = None):
            spec = config["rules"][rule]
            if spec.get("enabled", True) and not ignored(line):
                findings[line, rule] = {"file": display or path.as_posix(), "line": line,
                                         "rule": rule, "severity": spec["severity"],
                                         "message": kind or spec["message"]}

        def words(text: str) -> set[str]:
            text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
            return set(re.findall(r"[a-z]+", text.lower())) - set(config["noise_words"])

        license_lines = set()
        block = []
        for line in sorted(comments):
            if block and line != block[-1] + 1:
                if any(self.matches("license_pattern", comments[n]) for n in block):
                    license_lines.update(block)
                block = []
            block.append(line)
        if any(self.matches("license_pattern", comments[n]) for n in block):
            license_lines.update(block)

        for line, comment in comments.items():
            if line in license_lines or ignored(line) or any(re.search(p, comment) for p in config["ignore_comments"]):
                continue
            if self.matches("placeholder_pattern", comment):
                emit(line, "placeholder-marker")
            for rule, pattern in config["comment_rules"].items():
                if re.search(pattern, comment):
                    emit(line, rule)
            if is_python and self.matches("commented_code_pattern", comment):
                emit(line, "commented-code")
            if is_python and not self.matches("why_pattern", comment):
                next_code = lines[line].strip() if line < len(lines) else ""
                inline = lines[line - 1].split("#", 1)[0].strip()
                code = inline or next_code
                comment_words = words(comment)
                verbs = set(config["obvious_verbs"])
                if code and comment_words and (comment.split() or [""])[0].lower() in verbs:
                    if comment_words - verbs <= words(code):
                        emit(line, "comment-obvious")

        for kind, pattern in config["secret_value_patterns"].items():
            for match in re.finditer(pattern, source):
                emit(source.count("\n", 0, match.start()) + 1, "hardcoded-secret", kind)

        def secret_assignment(name: str, value: str, line: int):
            if (self.matches("secret_name_pattern", name)
                    and not self.matches("secret_nonvalue_pattern", name)
                    and len(value) >= config["secret_min_length"]
                    and not self.matches("secret_interpolation_pattern", value)):
                emit(line, "hardcoded-secret", "credential-assignment")

        if not is_python:
            for line, text in enumerate(lines, 1):
                for pattern in (config["quoted_assignment_pattern"], config["unquoted_assignment_pattern"]):
                    for match in re.finditer(pattern, text):
                        secret_assignment(match[1], match[2], line)
        if is_python and tree is None:
            emit(1, "parse-error")
        if tree is None:
            return sorted(findings.values(), key=lambda f: (f["line"], f["rule"]))

        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

        def name_of(node):
            if isinstance(node, ast.Name):
                return node.id
            if isinstance(node, ast.Attribute):
                return node.attr
            if isinstance(node, ast.Call):
                return name_of(node.func)
            return ""

        def doc_body(node):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                return body[1:]
            return body

        def scaffold(value):
            if isinstance(value, ast.Constant):
                return value.value in config["scaffold_values"] or value.value is Ellipsis
            return (isinstance(value, ast.Dict) and not value.keys
                    or isinstance(value, (ast.List, ast.Tuple, ast.Set)) and not value.elts)

        def abstract(node):
            decorators = [name_of(d) for d in node.decorator_list]
            parent = parents.get(node)
            return (bool(set(decorators) & set(config["abstract_decorators"]))
                    or isinstance(parent, ast.ClassDef)
                    and any(name_of(base) in config["interface_bases"] for base in parent.bases))

        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    for target in targets:
                        secret_assignment(name_of(target), node.value.value, node.lineno)
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and isinstance(key.value, str) and isinstance(value, ast.Constant) and isinstance(value.value, str):
                        secret_assignment(key.value, value.value, value.lineno)
                        if key.value in config["error_dict_keys"] and value.value.lower().strip(" .!") in config["generic_messages"]:
                            emit(value.lineno, "generic-error")
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if ignored(node.lineno) or abstract(node):
                    continue
                body = doc_body(node)
                if not body:
                    emit(node.lineno, "stub-body")
                elif len(body) == 1:
                    item = body[0]
                    if (isinstance(item, ast.Pass)
                            or isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant) and item.value.value is Ellipsis
                            or isinstance(item, ast.Return) and (item.value is None or scaffold(item.value))):
                        emit(node.lineno, "stub-body")
                doc = ast.get_docstring(node)
                if doc:
                    doc_line = node.body[0].lineno
                    if self.matches("placeholder_pattern", doc):
                        emit(doc_line, "placeholder-marker")
                    if self.matches("stub_text_pattern", doc):
                        emit(node.lineno, "stub-body")
                    signature = node.name + " " + " ".join(a.arg for a in node.args.args + node.args.kwonlyargs)
                    if words(doc) and words(doc) <= words(signature):
                        emit(doc_line, "comment-signature")
                    for rule, pattern in config["comment_rules"].items():
                        if re.search(pattern, doc):
                            emit(doc_line, rule)
            if isinstance(node, ast.Raise) and name_of(node.exc) in config["stub_exception_names"]:
                parent = parents.get(node)
                while parent is not None and not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    parent = parents.get(parent)
                if parent is None or not (abstract(parent) or ignored(parent.lineno)):
                    emit(node.lineno, "stub-body")
            if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                if self.matches("stub_text_pattern", node.value.value):
                    emit(node.lineno, "stub-body")
            if isinstance(node, ast.ExceptHandler):
                body = node.body
                if all(isinstance(n, ast.Pass) or isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and n.value.value is Ellipsis for n in body):
                    emit(node.lineno, "empty-except")
                else:
                    nodes = [n for item in body for n in ast.walk(item)]
                    signalled = any(isinstance(n, ast.Raise) or isinstance(n, ast.Call)
                                    and (name_of(n.func) in config["error_log_methods"]
                                         or ast.unparse(n.func) in config["diagnostic_calls"]) for n in nodes)
                    contextual_return = any(isinstance(n, ast.Return) and isinstance(n.value, ast.Tuple)
                                            and any(isinstance(v, (ast.JoinedStr, ast.Constant))
                                                    and (isinstance(v, ast.JoinedStr) or isinstance(v.value, str) and bool(v.value))
                                                    for v in n.value.elts) for n in nodes)
                    fallback = any(isinstance(n, (ast.Continue, ast.Break))
                                   or isinstance(n, ast.Return) and (n.value is None or scaffold(n.value) or isinstance(n.value, ast.Call))
                                   or isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None and scaffold(n.value)
                                   for n in nodes)
                    if fallback and not (signalled or contextual_return):
                        emit(node.lineno, "silent-fallback")
            if isinstance(node, ast.Call):
                parent = parents.get(node)
                error_sink = isinstance(parent, ast.Raise) or name_of(node.func) in config["error_log_methods"]
                if error_sink:
                    for arg in node.args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.lower().strip(" .!") in config["generic_messages"]:
                            emit(arg.lineno, "generic-error")
            if isinstance(node, (ast.If, ast.While)) and isinstance(node.test, ast.Constant):
                dead = node.body if not node.test.value else node.orelse if isinstance(node, ast.If) else []
                if dead:
                    emit(dead[0].lineno, "dead-code")
            for field in ("body", "orelse", "finalbody"):
                body = getattr(node, field, [])
                if isinstance(body, list):
                    for i, item in enumerate(body[:-1]):
                        if isinstance(item, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                            emit(body[i + 1].lineno, "dead-code")
                            break
        return sorted(findings.values(), key=lambda f: (f["line"], f["rule"]))


def scan(path: Path, config: dict) -> list[dict]:
    if not path.exists():
        raise ValueError("Scan path does not exist")
    root = path if path.is_dir() else path.parent
    candidates = sorted(path.rglob("*") if path.is_dir() else [path])
    checker = Checker(config)
    results = []
    for candidate in candidates:
        relative = candidate.relative_to(root).as_posix()
        if candidate.is_symlink() or not candidate.is_file():
            continue
        if any(fnmatch.fnmatch(relative, pattern) or pattern in candidate.relative_to(root).parts
               or relative.startswith(pattern.rstrip("/") + "/") for pattern in config["exclude"]):
            continue
        if candidate.suffix not in config["extensions"] and candidate.name not in ("Dockerfile", ".env"):
            continue
        results.extend(checker.check(candidate, relative))
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--json", action="store_true", help="Output a JSON array")
    args = parser.parse_args(argv)
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        findings = scan(args.path, config)
    except (ValueError, OSError, KeyError, re.error):
        parser.error("Cannot load rules or scan path; check config and path")
    if args.json:
        print(json.dumps(findings, indent=2))
    else:
        for finding in findings:
            print("{file}:{line}:{rule}:{message}".format(**finding))
    return int(any(f["severity"] == "error" for f in findings))


if __name__ == "__main__":
    sys.exit(main())
