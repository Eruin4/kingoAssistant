import concurrent.futures
import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import wave

sys.path.insert(0, str(Path(__file__).resolve().parent))
import home_voice_server as voice


FAKE_KEY = "test-only-api-key"  # antislop: ignore -- Fake credential used only by loopback tests.


def wav_bytes(samples=b"\x00\x00\x20\x20", rate=16000, channels=1):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(samples)
    return stream.getvalue()


class QuietHandler(voice.HomeVoiceHandler):
    def log_message(self, *args):  # antislop: ignore -- HTTP logging hook intentionally suppresses test output.
        pass


class HTTPTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        key = mock.patch.object(voice, "API_KEY", FAKE_KEY)
        key.start()
        self.addCleanup(key.stop)
        recordings = mock.patch.object(voice, "RECORDINGS", self.root / "recordings")
        recordings.start()
        self.addCleanup(recordings.stop)
        self.server = voice.HomeVoiceServer(("127.0.0.1", 0), QuietHandler)
        self.server.schedule_store = voice.ScheduleStore(self.root / "schedule.json")
        self.server.kingogpt_solver = self.root / "missing-solver.py"
        self.server.whisper_exe = self.root / "missing-whisper"
        self.server.model_path = self.root / "missing-model"
        self.server.whisper_timeout = 1
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.thread.join(2)
        self.server.server_close()

    def request(self, method, path, body=None, content_type="application/json", auth=FAKE_KEY):
        headers = {"Content-Type": content_type}
        if auth is not None:
            headers["Authorization"] = "Bearer " + auth
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def raw_request(self, headers, body=b"", end=True):
        with socket.create_connection(self.server.server_address, timeout=3) as connection:
            connection.sendall(("POST /task HTTP/1.0\r\nAuthorization: Bearer " + FAKE_KEY
                                + "\r\n" + headers + "\r\n\r\n").encode() + body)
            if end:
                connection.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(connection)
            response.begin()
            return response.status, json.loads(response.read())

    def test_auth_on_every_endpoint_before_side_effects(self):
        routes = [("GET", "/health"), ("GET", "/schedule"), ("POST", "/command"),
                  ("POST", "/stt-command"), ("POST", "/proposal/accept"),
                  ("POST", "/proposal/reject"), ("POST", "/proposal/accept-all"),
                  ("POST", "/event"), ("POST", "/task"),
                  ("DELETE", "/event/id"), ("DELETE", "/task/id")]
        with mock.patch.object(voice, "run_kingogpt") as ai, mock.patch.object(voice, "transcribe_wav") as stt:
            for method, path in routes:
                for key in (None, "wrong-test-key"):
                    with self.subTest(method=method, path=path, key=key):
                        self.assertEqual(401, self.request(method, path, b"{}", auth=key)[0])
            ai.assert_not_called()
            stt.assert_not_called()
        self.assertFalse((self.root / "schedule.json").exists())
        self.assertEqual(200, self.request("GET", "/health")[0])

    def test_empty_key_never_disables_auth(self):
        with mock.patch.object(voice, "API_KEY", ""):
            self.assertEqual(401, self.request("POST", "/task", b'{"title":"task"}', auth=None)[0])
            self.assertEqual(401, self.request("GET", "/health", auth="")[0])

    def test_voice_command_uses_resident_whisper_when_configured(self):
        audio = wav_bytes()
        endpoint = voice.urlsplit("http://whisper:8080/inference")
        self.server.whisper_endpoint = endpoint
        with mock.patch.object(voice, "HTTPConnection") as factory, mock.patch.object(voice, "transcribe_wav") as cli:
            upstream = factory.return_value.getresponse.return_value.__enter__.return_value
            upstream.status = 200
            upstream.read.return_value = '{"text":"  우유 사기  "}'.encode()
            status, result = self.request("POST", "/stt-command", audio, "audio/wav")
            self.assertEqual(200, status)
            self.assertEqual("우유 사기", result["stt"])
            self.assertTrue(result["wav_deleted"])
            cli.assert_not_called()
            factory.assert_called_once_with("whisper", 8080, timeout=1)
            method, path, body, headers = factory.return_value.request.call_args.args
            self.assertEqual(("POST", "/inference"), (method, path))
            self.assertEqual(audio, voice.parse_multipart(headers["Content-Type"], body)["file"])
            factory.return_value.close.assert_called_once()

    def test_resident_whisper_failures_preserve_voice_status_codes(self):
        self.server.whisper_endpoint = voice.urlsplit("http://whisper:8080/inference")
        cases = [(504, b"{}", 504), (500, b"{}", 502), (200, b"{", 502), (200, b'{"text":""}', 422)]
        with mock.patch.object(voice, "HTTPConnection") as factory, mock.patch.object(voice, "run_kingogpt") as ai:
            upstream = factory.return_value.getresponse.return_value.__enter__.return_value
            for backend_status, response, expected in cases:
                with self.subTest(backend_status=backend_status, response=response):
                    upstream.status = backend_status
                    upstream.read.return_value = response
                    self.assertEqual(expected, self.request("POST", "/stt-command", wav_bytes(), "audio/wav")[0])
            ai.assert_not_called()
        self.assertFalse((self.root / "schedule.json").exists())

    def test_content_length_validation(self):
        cases = [("", 411), ("Content-Length: -1", 400), ("Content-Length: nope", 400),
                 ("Content-Length: 2\r\nContent-Length: 2", 400),
                 ("Content-Length: 999999999999999999999999", 413),
                 (f"Content-Length: {voice.MAX_JSON_BODY + 1}", 413),
                 ("Content-Length: 2\r\nTransfer-Encoding: chunked", 400),
                 ("Content-Length: 20", 400)]
        for headers, expected in cases:
            with self.subTest(headers=headers):
                self.assertEqual(expected, self.raw_request(headers)[0])
        self.assertFalse((self.root / "schedule.json").exists())

    def test_stalled_body_has_deadline(self):
        with mock.patch.object(voice, "REQUEST_TIMEOUT", 0.05):
            self.assertEqual(408, self.raw_request("Content-Length: 10", b"{", end=False)[0])

    def test_invalid_json_and_media_types_do_not_create_tasks(self):
        for body in (b"{", b"[]", b"null", b"\xff", b'{"title":"\\ud800"}', b"[" * 2000):
            with self.subTest(body_length=len(body)):
                self.assertEqual(400, self.request("POST", "/task", body)[0])
        self.assertEqual(415, self.request("POST", "/task", b"{}", "text/plain")[0])
        self.assertEqual([], self.server.schedule_store.snapshot()["tasks"])

    def test_task_event_and_proposal_http_flow(self):
        status, payload = self.request("POST", "/task", b'{"title":"Milk"}')
        self.assertEqual(200, status)
        task_id = payload["schedule"]["tasks"][0]["id"]
        self.assertTrue(self.request("DELETE", "/task/" + task_id)[1]["applied"])
        status, payload = self.request("POST", "/event", b'{"title":"Meeting"}')
        self.assertEqual(200, status)
        event_id = payload["schedule"]["calendars"]["calendar_1"][0]["id"]
        self.assertTrue(self.request("DELETE", "/event/" + event_id)[1]["applied"])
        status, payload = self.request("POST", "/command", b'{"command":"Read book"}')
        self.assertEqual(200, status)
        proposal = payload["schedule"]["proposals"][0]["proposal_id"]
        accepted = self.request("POST", "/proposal/accept", json.dumps({"proposal_id": proposal}))[1]
        self.assertEqual("accepted", accepted["status"])
        self.assertEqual("Read book", accepted["schedule"]["tasks"][0]["title"])
        self.assertEqual(200, self.request("GET", "/schedule")[0])

    def test_commands_require_text_and_keep_plain_text_support(self):
        for body in (b"{}", b'{"command":[]}', b'{"command":" "}'):
            self.assertEqual(400, self.request("POST", "/command", body)[0])
        self.assertEqual(200, self.request("POST", "/command", b"Read book", "text/plain")[0])

    def test_model_cannot_bypass_proposal_approval(self):
        for action in ("add_task", "delete_task", "add_event", "delete_event"):
            with self.subTest(action=action), mock.patch.object(
                    voice, "run_kingogpt", return_value=(json.dumps({"action": action, "title": "AI task"}), None)):
                status, payload = self.request("POST", "/command", b'{"command":"Task"}')
                self.assertEqual(200, status)
                self.assertFalse(payload["applied"])
                self.assertEqual("propose_" + action, payload["structured_command"]["action"])
        self.assertEqual([], self.server.schedule_store.snapshot()["tasks"])

    def test_invalid_model_action_uses_local_fallback(self):
        for output in ('{"action":[]}', '{"action":"message","message":"\\ud800"}', "[" * 2000):
            with self.subTest(output_length=len(output)), mock.patch.object(voice, "run_kingogpt", return_value=(output, None)):
                self.assertEqual(200, self.request("POST", "/command", b'{"command":"Task"}')[0])

    def test_invalid_audio_is_rejected_before_stt_or_disk_write(self):
        cases = [(b"not audio", "audio/wav", 400), (b"", "audio/wav", 400),
                 (wav_bytes()[:-1], "audio/wav", 400),
                 (wav_bytes(rate=8000), "audio/wav", 400),
                 (wav_bytes(channels=2), "audio/wav", 400),
                 (wav_bytes(samples=b""), "audio/wav", 400),
                 (wav_bytes(), "application/octet-stream", 415),
                 (b"bad multipart", "multipart/form-data", 400)]
        with mock.patch.object(voice, "transcribe_wav") as stt:
            for body, media_type, expected in cases:
                with self.subTest(media_type=media_type, size=len(body)):
                    self.assertEqual(expected, self.request("POST", "/stt-command", body, media_type)[0])
            stt.assert_not_called()
        self.assertFalse((self.root / "recordings").exists())

    def test_audio_body_limit_before_upload(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            connection.putrequest("POST", "/stt-command")
            connection.putheader("Authorization", "Bearer " + FAKE_KEY)
            connection.putheader("Content-Length", str(voice.MAX_AUDIO_BODY + 1))
            connection.endheaders()
            self.assertEqual(413, connection.getresponse().status)
        finally:
            connection.close()

    def test_multipart_preserves_audio_bytes_and_deletes_temporary_file(self):
        audio = wav_bytes()  # PCM ends in whitespace bytes: old parser stripped these.
        body = (b'--fixture\r\nContent-Disposition: form-data; name="audio"; filename="../../bad.wav"\r\n'
                b'Content-Type: audio/wav\r\n\r\n' + audio + b'\r\n--fixture--\r\n')
        observed = []

        def transcribe(path, *args):
            observed.append(path.read_bytes())
            self.assertEqual(self.root / "recordings", path.parent)
            if os.name != "nt":
                self.assertEqual(0o600, path.stat().st_mode & 0o777)
            return "Read book", None

        with mock.patch.object(voice, "transcribe_wav", side_effect=transcribe):
            status, payload = self.request("POST", "/stt-command", body, 'multipart/form-data; boundary="fixture"')
        self.assertEqual(200, status)
        self.assertEqual([audio], observed)
        self.assertTrue(payload["wav_deleted"])
        self.assertEqual([], list((self.root / "recordings").iterdir()))

    def test_malformed_multipart_is_rejected(self):
        part = b'--fixture\r\nContent-Disposition: form-data; name="audio"\r\n\r\n' + wav_bytes() + b'\r\n'
        for body in (part, part + part + b'--fixture--\r\n'):
            with self.subTest(size=len(body)):
                self.assertEqual(400, self.request("POST", "/stt-command", body,
                                                  "multipart/form-data; boundary=fixture")[0])

    def test_partial_audio_write_is_removed_and_processing_lock_released(self):
        original = voice.tempfile.NamedTemporaryFile

        def failing_file(*args, **kwargs):
            handle = original(*args, **kwargs)
            handle.write = mock.Mock(side_effect=OSError("test disk full"))
            return handle

        with mock.patch.object(voice.tempfile, "NamedTemporaryFile", side_effect=failing_file):
            self.assertEqual(503, self.request("POST", "/stt-command", wav_bytes(), "audio/wav")[0])
        self.assertEqual([], list((self.root / "recordings").iterdir()))
        self.assertEqual(200, self.request("POST", "/command", b'{"command":"Task"}')[0])

    def test_stt_errors_do_not_mutate_schedule_and_delete_audio(self):
        for error, expected in (("Whisper timed out after 1s", 504), ("Whisper failed with exit code 1", 502)):
            with self.subTest(error=error), mock.patch.object(voice, "transcribe_wav", return_value=("", error)):
                self.assertEqual(expected, self.request("POST", "/stt-command", wav_bytes(), "audio/wav")[0])
        with mock.patch.object(voice, "transcribe_wav", return_value=("", None)):
            self.assertEqual(422, self.request("POST", "/stt-command", wav_bytes(), "audio/wav")[0])
        self.assertFalse((self.root / "schedule.json").exists())
        self.assertEqual([], list((self.root / "recordings").iterdir()))

    def test_voice_deadline_stops_before_starting_another_backend(self):
        with (
            mock.patch.object(voice, "VOICE_COMMAND_TIMEOUT", 0.5),
            mock.patch.object(voice, "transcribe_wav") as stt,
            mock.patch.object(voice, "run_kingogpt") as solver,
        ):
            self.assertEqual(504, self.request("POST", "/stt-command", wav_bytes(), "audio/wav")[0])
        stt.assert_not_called()
        solver.assert_not_called()
        self.assertEqual([], list((self.root / "recordings").iterdir()))

    def test_busy_commands_fail_promptly_and_lock_recovers(self):
        entered, release = threading.Event(), threading.Event()

        def transcribe(*args):
            entered.set()
            if not release.wait(2):
                raise AssertionError("test did not release STT")
            return "Read book", None

        with mock.patch.object(voice, "transcribe_wav", side_effect=transcribe):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                first = executor.submit(self.request, "POST", "/stt-command", wav_bytes(), "audio/wav")
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(503, self.request("POST", "/command", b'{"command":"Task"}')[0])
                    self.assertEqual(200, self.request("GET", "/health")[0])
                finally:
                    release.set()
                self.assertEqual(200, first.result(timeout=3)[0])
        self.assertEqual(200, self.request("POST", "/command", b'{"command":"Next task"}')[0])

    def test_disk_failure_is_json_error_and_does_not_apply_task(self):
        with mock.patch.object(voice.os, "replace", side_effect=OSError("test disk failure")):
            status, payload = self.request("POST", "/task", b'{"title":"Milk"}')
        self.assertEqual(503, status)
        self.assertIn("error", payload)
        self.assertEqual([], self.server.schedule_store.snapshot()["tasks"])


class PersistenceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "schedule.json"

    def test_invalid_state_refuses_load_and_preserves_bytes(self):
        for data in (b"{bad json", b"[]", b"\xff"):
            with self.subTest(data=data):
                self.path.write_bytes(data)
                with self.assertRaises(ValueError):
                    voice.ScheduleStore(self.path)
                self.assertEqual(data, self.path.read_bytes())

    def test_failed_replacement_keeps_disk_and_memory_unchanged(self):
        store = voice.ScheduleStore(self.path)
        store.add_task({"title": "Original"})
        before = self.path.read_bytes()
        with mock.patch.object(voice.os, "replace", side_effect=OSError("test disk full")):
            with self.assertRaises(OSError):
                store.add_task({"title": "Not saved"})
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(["Original"], [task["title"] for task in store.snapshot()["tasks"]])
        self.assertEqual([self.path], list(self.path.parent.iterdir()))

    def test_concurrent_mutations_preserve_all_tasks_on_reload(self):
        store = voice.ScheduleStore(self.path)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda i: store.add_task({"title": str(i)}), range(32)))
        reloaded = voice.ScheduleStore(self.path).snapshot()
        self.assertEqual({str(i) for i in range(32)}, {task["title"] for task in reloaded["tasks"]})


class StartupAndProcessTest(unittest.TestCase):
    def setUp(self):
        # /tmp may be mounted noexec; the timeout fixture must be executable.
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.model = self.root / "fake-model.bin"
        self.model.write_bytes(b"test fixture only")
        self.cli = self.root / "fake-whisper"
        self.cli.write_text("#!" + sys.executable + "\nimport time\ntime.sleep(5)\n")
        self.cli.chmod(0o700)

    def run_main(self, arguments, key=FAKE_KEY):
        with mock.patch.object(voice, "API_KEY", key), mock.patch.object(sys, "argv", ["server"] + arguments):
            with contextlib.redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as caught:
                    voice.main()
            self.assertEqual(2, caught.exception.code)
            self.assertNotIn("Traceback", error.getvalue())
            return error.getvalue()

    def test_no_key_fails_before_binding_on_all_addresses(self):
        for host in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
            with self.subTest(host=host), mock.patch.object(voice, "HomeVoiceServer") as server:
                self.assertIn("HOME_VOICE_API_KEY", self.run_main(["--host", host], key=""))
                server.assert_not_called()

    def test_missing_or_whitespace_environment_key_refuses_startup(self):
        for key in (None, " \t\n"):
            environment = os.environ.copy()
            environment.pop("HOME_VOICE_API_KEY", None)
            if key is not None:
                environment["HOME_VOICE_API_KEY"] = key
            result = subprocess.run([sys.executable, str(Path(voice.__file__)), "--host", "127.0.0.1"],
                                    env=environment, capture_output=True, text=True, timeout=3)
            self.assertEqual(2, result.returncode)
            self.assertIn("HOME_VOICE_API_KEY is required", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_missing_model_and_cli_are_clear_startup_errors(self):
        self.assertIn("model", self.run_main(["--model", str(self.root / "absent")]))
        self.assertIn("Whisper CLI", self.run_main(["--model", str(self.model), "--whisper-exe", str(self.root / "absent")]))

    def test_nonpositive_timeouts_rejected(self):
        for flag in ("--whisper-timeout", "--kingogpt-timeout"):
            self.assertIn("positive", self.run_main([flag, "0"]))

    def test_corrupt_schedule_is_clear_startup_error(self):
        schedule = self.root / "bad-state.json"
        schedule.write_text("{bad")
        self.assertIn("schedule state", self.run_main(["--model", str(self.model), "--whisper-exe", str(self.cli),
                                                       "--schedule-state", str(schedule)]))

    def test_successful_startup_passes_validated_config(self):
        with mock.patch.object(voice, "API_KEY", FAKE_KEY), mock.patch.object(voice, "HomeVoiceServer") as factory:
            server = factory.return_value
            args = ["server", "--model", str(self.model), "--whisper-exe", str(self.cli),
                    "--schedule-state", str(self.root / "schedule.json")]
            with mock.patch.object(sys, "argv", args), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, voice.main())
            server.serve_forever.assert_called_once()
            server.server_close.assert_called_once()
            self.assertEqual(self.model, server.model_path)

    def test_startup_with_resident_whisper_does_not_require_local_model_or_cli(self):
        url = "http://whisper:8080/inference"
        args = ["server", "--whisper-url", url, "--model", str(self.root / "missing-model"),
                "--whisper-exe", str(self.root / "missing-cli"), "--schedule-state", str(self.root / "schedule.json")]
        with mock.patch.object(voice, "API_KEY", FAKE_KEY), mock.patch.object(voice, "HomeVoiceServer") as factory:
            with mock.patch.object(sys, "argv", args), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, voice.main())
            self.assertEqual(voice.urlsplit(url), factory.return_value.whisper_endpoint)
            self.assertIsNone(factory.return_value.model_path)

    def test_subprocess_failures_never_become_commands(self):
        server = mock.Mock(kingogpt_solver=self.cli, kingogpt_timeout=1)
        failures = [OSError("test spawn failure"), UnicodeError("test decode failure"), subprocess.TimeoutExpired("fake", 1)]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__), mock.patch.object(voice.subprocess, "run", side_effect=failure):
                text, error = voice.transcribe_wav(self.root / "audio.wav", self.model, self.cli, 1)
                self.assertEqual("", text)
                self.assertTrue(error)
                text, error = voice.run_kingogpt("test prompt", server)
                self.assertEqual("", text)
                self.assertTrue(error)
        with mock.patch.object(voice.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "diagnostic output")):
            for text, error in (voice.transcribe_wav(self.root / "audio.wav", self.model, self.cli, 1),
                                voice.run_kingogpt("test prompt", server)):
                self.assertEqual("", text)
                self.assertIn("exit code 1", error)
                self.assertNotIn("diagnostic output", error)

    @unittest.skipIf(os.name == "nt", "fixture uses a POSIX executable script")
    def test_real_stt_subprocess_timeout(self):
        text, error = voice.transcribe_wav(self.root / "audio.wav", self.model, self.cli, 0.05)
        self.assertEqual("", text)
        self.assertIn("timed out", error)


if __name__ == "__main__":
    unittest.main()
