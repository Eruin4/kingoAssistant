import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from antislop import Detector
import home_voice_server as voice
import test_http_server as fixtures


SLOPPY = "I took a deep breath."
CLEAN = "Buy milk today."


class DetectorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.detector = Detector()

    def test_phrase_positions_weight_and_index(self):
        result = self.detector.detect(SLOPPY.upper())
        self.assertEqual(5, result.word_count)
        self.assertEqual(400, result.slop_index)
        self.assertEqual(1, len(result.matches))
        hit = result.matches[0]
        self.assertEqual(("took a deep breath", "phrase", 2, 20, 2.0),
                         (hit.pattern, hit.kind, hit.start, hit.end, hit.weight))
        self.assertEqual(SLOPPY.upper()[hit.start:hit.end], hit.text)

    def test_words_and_repeated_hits_are_additive(self):
        result = self.detector.detect("Elara elara")
        self.assertEqual([(0, 5), (6, 11)], [(h.start, h.end) for h in result.matches])
        self.assertTrue(all(h.kind == "word" for h in result.matches))
        self.assertEqual(1000, result.slop_index)

    def test_overlapping_phrase_and_word_hits(self):
        result = self.detector.detect("voice barely above a whisper")
        patterns = {h.pattern for h in result.matches}
        self.assertIn("voice barely above a whisper", patterns)
        self.assertIn("whisper", patterns)
        self.assertEqual(sum(h.weight for h in result.matches) * 200, result.slop_index)

    def test_clean_short_empty_and_korean(self):
        for text in (CLEAN, "OK", "", " \t\n", "우유를 사세요.", "오늘 할 일을 추가했습니다."):
            with self.subTest(text=text):
                self.assertEqual(0, self.detector.detect(text).slop_index)
        self.assertEqual(1000, self.detector.detect("ELARA").slop_index)

    def test_unicode_boundaries_and_casefold_offsets(self):
        for text in ("xelarax", "elara_suffix", "한elara글", "untook a deep breathlessly"):
            self.assertEqual((), self.detector.detect(text).matches)
        text = "İß took a deep breath."
        hit = self.detector.detect(text).matches[0]
        self.assertEqual((3, 21), (hit.start, hit.end))
        self.assertEqual("took a deep breath", text[hit.start:hit.end])

    def test_all_three_regexes_and_boundaries(self):
        for text in ("NOT just a task BUT a reminder", "EACH moment a", "EVERY moment a"):
            regexes = [h for h in self.detector.detect(text).matches if h.kind == "regex"]
            self.assertEqual(1, len(regexes))
            self.assertEqual(text[regexes[0].start:regexes[0].end], regexes[0].text)
        for text in ("not just a task butterfly", "uneach moment a", "not just. a task but"):
            self.assertFalse(any(h.kind == "regex" for h in self.detector.detect(text).matches))

    def test_korean_pack_requires_only_data(self):
        with tempfile.TemporaryDirectory() as directory:
            pack = Path(directory) / "ko"
            pack.mkdir()
            (pack / "phrases.json").write_text(json.dumps(["깊이 탐구", "s", "ss"], ensure_ascii=False), encoding="utf-8")
            (pack / "patterns.json").write_text(json.dumps({
                "sources": [{"file": "phrases.json", "kind": "phrase", "weight": 3}],
                "regexes": [{"prefix": "매번", "pattern": "매번 .{1,10} 합니다", "weight": 2}]
            }, ensure_ascii=False), encoding="utf-8")
            detector = Detector(Path(directory))
            self.assertEqual(1000, detector.detect("이를 깊이 탐구").slop_index)
            self.assertEqual("regex", detector.detect("매번 탐구 합니다").matches[0].kind)
            self.assertEqual(["ss"], [h.pattern for h in detector.detect("ß").matches])


class AntislopHTTPTest(unittest.TestCase):
    # Reuse the existing offline HTTP harness without re-running its test methods.
    request = fixtures.HTTPTest.request
    close_server = fixtures.HTTPTest.close_server

    def setUp(self):
        environment = mock.patch.dict(os.environ, {"ANTISLOP_MODE": "detect", "ANTISLOP_THRESHOLD": "50"})
        environment.start()
        self.addCleanup(environment.stop)
        fixtures.HTTPTest.setUp(self)

    def command(self):
        return self.request("POST", "/command", b'{"command":"Buy milk"}')

    def reply(self, text=SLOPPY, action="message", **fields):
        return json.dumps({"action": action, "message": text, **fields}), None

    def enforce(self):
        self.server.antislop_config = voice.AntislopConfig("enforce", 50)

    def test_detect_leaves_reply_raw_history_and_proposal_unchanged(self):
        initial = self.reply(action="propose_add_task", title="Milk")
        with mock.patch.object(voice, "run_kingogpt", return_value=initial) as ai:
            status, result = self.command()
        self.assertEqual(200, status)
        ai.assert_called_once()
        self.assertEqual(SLOPPY, result["response"])
        self.assertEqual(initial[0], result["ai_raw"])
        self.assertEqual(SLOPPY, result["structured_command"]["message"])
        self.assertEqual(SLOPPY, result["schedule"]["chat_history"][-1]["text"])
        self.assertEqual(SLOPPY, result["schedule"]["proposals"][-1]["message"])
        self.assertEqual(400, result["antislop"]["slop_index"])

    def test_enforce_once_and_commit_only_final_message(self):
        self.enforce()
        with mock.patch.object(voice, "run_kingogpt", side_effect=[
                self.reply(action="add_task", title="Milk"), (json.dumps({"message": CLEAN}), None)]) as ai:
            status, result = self.command()
        self.assertEqual(200, status)
        self.assertEqual(2, ai.call_count)
        self.assertIn("took a deep breath", ai.call_args.args[0])
        self.assertIn("deadline", ai.call_args.kwargs)
        self.assertEqual(CLEAN, result["response"])
        self.assertEqual(CLEAN, result["structured_command"]["message"])
        self.assertEqual(CLEAN, result["schedule"]["chat_history"][-1]["text"])
        self.assertEqual(CLEAN, result["schedule"]["proposals"][-1]["message"])
        self.assertEqual("propose_add_task", result["structured_command"]["action"])
        self.assertEqual([], result["schedule"]["tasks"])
        self.assertEqual(2, len(result["schedule"]["chat_history"]))
        self.assertTrue(result["antislop"]["regenerated"])
        self.assertEqual(0, result["antislop"]["slop_index"])

    def test_default_reply_is_scored_at_finalization(self):
        with mock.patch.object(voice, "run_kingogpt", return_value=(json.dumps({
                "action": "propose_add_task", "title": "Elara", "message": ""}), None)):
            status, result = self.command()
        self.assertEqual(200, status)
        self.assertEqual('Proposed task "Elara".', result["response"])
        self.assertEqual("elara", result["antislop"]["matches"][0]["pattern"])
        hit = result["antislop"]["matches"][0]
        self.assertEqual("Elara", result["response"][hit["start"]:hit["end"]])

    def test_failed_invalid_equal_or_worse_rewrites_keep_original(self):
        self.enforce()
        candidates = [("", "fake timeout"), ("invalid JSON", None), ('{"message":" "}', None),
                      ('{"message":[]}', None), ('{"message":"\\ud800"}', None),
                      (json.dumps({"message": SLOPPY}), None),
                      (json.dumps({"message": "Elara"}), None),
                      (json.dumps({"action": "add_task", "message": CLEAN}), None),
                      RuntimeError("fake failure")]
        for candidate in candidates:
            with self.subTest(candidate_type=type(candidate).__name__), mock.patch.object(
                    voice, "run_kingogpt", side_effect=[self.reply(), candidate]) as ai:
                status, result = self.command()
                self.assertEqual(200, status)
                self.assertEqual(SLOPPY, result["response"])
                self.assertFalse(result["antislop"]["regenerated"])
                self.assertEqual(2, ai.call_count)

    def test_clean_or_exact_threshold_reply_does_not_regenerate(self):
        self.enforce()
        for text, threshold in ((CLEAN, 50), (SLOPPY, 400)):
            self.server.antislop_config = voice.AntislopConfig("enforce", threshold)
            with mock.patch.object(voice, "run_kingogpt", return_value=self.reply(text)) as ai:
                self.assertEqual(text, self.command()[1]["response"])
                ai.assert_called_once()

    def test_off_does_not_detect_preview_annotate_or_regenerate(self):
        self.server.antislop_config = voice.AntislopConfig("off")
        with mock.patch.object(self.server.antislop_detector, "detect", side_effect=AssertionError("off detection")), \
                mock.patch.object(self.server.schedule_store, "preview_reply", side_effect=AssertionError("off preview")), \
                mock.patch.object(voice, "run_kingogpt", return_value=self.reply()) as ai:
            status, result = self.command()
        self.assertEqual(200, status)
        self.assertEqual(SLOPPY, result["response"])
        self.assertNotIn("antislop", result)
        ai.assert_called_once()

    def test_retry_runs_after_command_lock_release_and_overlaps_still_503(self):
        self.enforce()
        entered, release = threading.Event(), threading.Event()
        calls = []

        def model(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                self.assertTrue(self.server.processing_lock.locked())
                return self.reply()
            self.assertFalse(self.server.processing_lock.locked())
            self.assertTrue(self.server.solver_lock.locked())
            entered.set()
            if not release.wait(2):
                raise AssertionError("test did not release rewrite")
            return json.dumps({"message": CLEAN}), None

        with mock.patch.object(voice, "run_kingogpt", side_effect=model):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                first = executor.submit(self.command)
                try:
                    self.assertTrue(entered.wait(2))
                    for _ in range(2):
                        self.assertEqual(503, self.command()[0])
                        self.assertFalse(self.server.processing_lock.locked())
                    self.assertEqual(200, self.request("GET", "/health")[0])
                finally:
                    release.set()
                self.assertEqual(CLEAN, first.result(timeout=3)[1]["response"])
        self.assertEqual(2, len(calls))
        self.assertFalse(self.server.processing_lock.locked())
        self.assertFalse(self.server.solver_lock.locked())
        with mock.patch.object(voice, "run_kingogpt", return_value=self.reply(CLEAN)):
            self.assertEqual(200, self.command()[0])

    def test_expired_budget_skips_retry(self):
        self.enforce()
        handler = object.__new__(voice.HomeVoiceHandler)
        handler.server = self.server
        prepared = voice.PreparedCommand({"action": "message", "message": SLOPPY}, {"command": "Buy milk"}, 99)
        with mock.patch.object(voice, "run_kingogpt") as ai, \
                mock.patch.object(voice.time, "monotonic", return_value=100):
            result = handler.finalize_command(prepared)
        ai.assert_not_called()
        self.assertEqual(SLOPPY, result["response"])
        self.assertFalse(result["antislop"]["rewrite_attempted"])

    def test_late_retry_is_discarded(self):
        self.enforce()
        handler = object.__new__(voice.HomeVoiceHandler)
        handler.server = self.server
        prepared = voice.PreparedCommand({"action": "message", "message": SLOPPY}, {"command": "Buy milk"}, 131)
        with mock.patch.object(voice, "run_kingogpt", return_value=(json.dumps({"message": CLEAN}), None)), \
                mock.patch.object(voice.time, "monotonic", side_effect=[100.0, 132.0]):
            result = handler.finalize_command(prepared)
        self.assertEqual(SLOPPY, result["response"])

    def test_voice_uses_same_finalizer_and_deletes_audio_before_retry(self):
        self.enforce()
        calls = []

        def model(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                return self.reply()
            self.assertEqual([], list((self.root / "recordings").iterdir()))
            self.assertFalse(self.server.processing_lock.locked())
            return json.dumps({"message": CLEAN}), None

        with mock.patch.object(voice, "transcribe_wav", return_value=("Buy milk", None)), \
                mock.patch.object(voice, "run_kingogpt", side_effect=model):
            status, result = self.request("POST", "/stt-command", fixtures.wav_bytes(), "audio/wav")
        self.assertEqual(200, status)
        self.assertEqual(CLEAN, result["response"])
        self.assertTrue(result["wav_deleted"])
        self.assertEqual(2, len(calls))


class AntislopConfigTest(unittest.TestCase):
    def test_defaults_and_invalid_config(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(voice.AntislopConfig("detect", 50), voice.AntislopConfig.from_environment())
        for values in ({"ANTISLOP_MODE": "invalid"}, {"ANTISLOP_THRESHOLD": "nan"},
                       {"ANTISLOP_THRESHOLD": "inf"}, {"ANTISLOP_THRESHOLD": "-1"},
                       {"ANTISLOP_THRESHOLD": "oops"}):
            with self.subTest(values=values), mock.patch.dict(os.environ, values, clear=True):
                with self.assertRaises(ValueError):
                    voice.AntislopConfig.from_environment()

    def test_off_startup_does_not_load_data(self):
        with mock.patch.dict(os.environ, {"ANTISLOP_MODE": "off", "ANTISLOP_THRESHOLD": "ignored"}), \
                mock.patch.object(voice, "Detector", side_effect=AssertionError("data read in off mode")) as loader:
            server = voice.HomeVoiceServer(("127.0.0.1", 0), fixtures.QuietHandler)
            self.addCleanup(server.server_close)
            self.assertIsNone(server.antislop_detector)
            loader.assert_not_called()

    def test_empty_or_blank_key_still_refuses_every_bind_in_every_mode(self):
        for mode in ("off", "detect", "enforce"):
            for key in ("", " \t\n"):
                for host in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
                    with self.subTest(mode=mode, host=host, blank=bool(key)):
                        environment = os.environ.copy()
                        environment.update(HOME_VOICE_API_KEY=key, ANTISLOP_MODE=mode)
                        result = subprocess.run([sys.executable, str(Path(voice.__file__)), "--host", host],
                                                env=environment, capture_output=True, text=True, timeout=3)
                        self.assertEqual(2, result.returncode)
                        self.assertIn("HOME_VOICE_API_KEY is required for every bind address", result.stderr)

    def test_rewrite_subprocess_uses_only_remaining_timeout(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        solver = Path(temporary.name) / "fake-solver.py"
        solver.write_text("# offline fixture\n")
        server = mock.Mock(kingogpt_solver=solver, kingogpt_timeout=180,
                           kingogpt_no_auto_refresh=True, kingogpt_keep_chat_thread=False)
        with mock.patch.object(voice.time, "monotonic", return_value=100), \
                mock.patch.object(voice.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '{}')) as process:
            voice.run_kingogpt("fake rewrite", server, deadline=101.5)
            self.assertEqual(1.5, process.call_args.kwargs["timeout"])
            arguments = process.call_args.args[0]
            self.assertEqual("1", arguments[arguments.index("--request-timeout") + 1])
            process.reset_mock()
            self.assertTrue(voice.run_kingogpt("fake rewrite", server, deadline=100.5)[1])
            process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
