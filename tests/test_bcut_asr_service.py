import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import requests

from services.bcut_asr_service import BcutASRClient, BcutASRError, BcutTranscriptionService


class FakeResponse:
    def __init__(self, payload=None, *, headers=None, content=b""):
        self.payload = payload or {}
        self.headers = headers or {}
        self.content = content

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self):
        self.headers = {}
        self.calls = []
        self.polls = 0

    def post(self, url, **kwargs):
        self.calls.append(("post", url, kwargs))
        if url.endswith("/resource/create"):
            return FakeResponse({"data": {"in_boss_key": "key", "resource_id": "resource", "upload_id": "upload", "upload_urls": ["https://upload.example/1"], "per_size": 10}})
        if url.endswith("/resource/create/complete"):
            return FakeResponse({"data": {"download_url": "https://download.example/audio"}})
        return FakeResponse({"data": {"task_id": "task"}})

    def put(self, url, **kwargs):
        self.calls.append(("put", url, kwargs))
        return FakeResponse(headers={"Etag": "etag-1"})

    def get(self, url, **kwargs):
        self.calls.append(("get", url, kwargs))
        self.polls += 1
        return FakeResponse({"data": {"state": 4, "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}'}})


class BcutASRClientTests(unittest.TestCase):
    def test_poll_attempt_and_remote_terminal_state_are_logged(self):
        session = FakeSession()
        with tempfile.TemporaryDirectory() as workspace:
            audio = Path(workspace) / "audio.mp3"
            audio.write_bytes(b"mp3")
            for last_response, expected in ((FakeResponse({"data": {"state": -1}}), "remote_state=-1"),
                                            (None, "error_code=ASR_RESPONSE_INVALID")):
                with self.subTest(expected=expected), patch.object(session, "get", side_effect=[
                    FakeResponse({"data": {"state": 1}}), last_response]), \
                     self.assertLogs("lecturemate.processing", level="ERROR") as captured:
                    with self.assertRaises(BcutASRError):
                        BcutASRClient(session=session, poll_limit=2, poll_interval_seconds=0).transcribe_file(audio)
                text = "\n".join(captured.output)
                self.assertIn("poll_attempt=2", text)
                self.assertIn(expected, text)

    def test_existing_retry_limit_is_logged_without_changing_attempt_count(self):
        class Audio:
            def process_replay_mp3(self, _resource, output):
                output.parent.mkdir(parents=True)
                output.write_bytes(b"mp3")

            def probe_media_duration(self, _path):
                return None
        from unittest.mock import Mock
        client = Mock()
        client.transcribe_file.side_effect = BcutASRError("private-token")
        with tempfile.TemporaryDirectory() as workspace, patch("services.bcut_asr_service.time.sleep"), \
             self.assertLogs("lecturemate.processing", level="ERROR") as captured:
            with self.assertRaises(BcutASRError):
                BcutTranscriptionService(audio_service=Audio(), asr_client=client, retries=2).transcribe_replay(object(), workspace)
        self.assertEqual(client.transcribe_file.call_count, 2)
        text = "\n".join(captured.output)
        self.assertIn("retry_attempt=1 retry_limit=2", text)
        self.assertIn("retry_attempt=2 retry_limit=2", text)
        self.assertNotIn("private-token", text)

    def test_poll_exhaustion_reports_timeout_at_the_existing_limit(self):
        session = FakeSession()
        with tempfile.TemporaryDirectory() as workspace:
            audio = Path(workspace) / "audio.mp3"
            audio.write_bytes(b"mp3")
            with patch.object(session, "get", return_value=FakeResponse({"data": {"state": 1}})) as poll, \
                 self.assertLogs("lecturemate.processing", level="ERROR") as captured:
                with self.assertRaises(BcutASRError):
                    BcutASRClient(session=session, poll_limit=2, poll_interval_seconds=0).transcribe_file(audio)
            self.assertEqual(poll.call_count, 2)
            self.assertIn("error_code=ASR_TIMEOUT", "\n".join(captured.output))
            self.assertIn("poll_attempt=2 poll_limit=2", "\n".join(captured.output))

    def test_poll_transport_failures_reach_persistent_diagnostics(self):
        for status in (401, 429, 503, None, "connection", "missing"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as workspace:
                session = FakeSession()
                response = requests.Response()
                response.status_code = status if isinstance(status, int) else 200
                response._content = b'{"code":-9,"message":"private-token","data":null}'
                error = (requests.ConnectionError("private-token") if status == "connection" else
                         requests.HTTPError("private-token", response=response if status is not None else None))
                error.__cause__ = RuntimeError("private-token")
                with patch.object(session, "get", side_effect=error if status != "missing" else None,
                                  return_value=None), self.assertLogs("lecturemate.processing", level="ERROR") as captured:
                    audio = Path(workspace) / "audio.mp3"
                    audio.write_bytes(b"private-audio")
                    with self.assertRaises(BcutASRError):
                        BcutASRClient(session=session, poll_interval_seconds=0).transcribe_file(audio)
                text = "\n".join(captured.output)
                self.assertIn("bcut_poll_failed", text)
                self.assertIn("request_stage=poll_result", text)
                self.assertIn("poll_attempt=1", text)
                self.assertIn("Traceback (most recent call last)", text)
                if status != "missing":
                    self.assertIn("Caused by:", text)
                self.assertNotIn("private-token", text)
                self.assertNotIn("private-audio", text)
                if isinstance(status, int):
                    self.assertIn("http_status=" + str(status), text)
                    self.assertIn("api_code=-9", text)

    def test_poll_failure_logs_only_safe_metadata(self):
        class BrokenSession(FakeSession):
            def get(self, url, **kwargs):
                response = FakeResponse({"code": -9, "message": "secret-audio-url", "data": None})
                response.status_code = 200
                return response

        with tempfile.TemporaryDirectory() as workspace:
            audio = Path(workspace) / "audio.mp3"
            audio.write_bytes(b"mp3-data")
            with self.assertLogs("services.bcut_asr_service", level="WARNING") as captured:
                with self.assertRaisesRegex(BcutASRError, "查询任务失败"):
                    BcutASRClient(session=BrokenSession(), poll_interval_seconds=0).transcribe_file(audio)
        log = " ".join(captured.output)
        self.assertIn("error_type=ValueError", log)
        self.assertIn("http_status=200", log)
        self.assertIn("api_code=-9", log)
        self.assertNotIn("secret-audio-url", log)
        self.assertNotIn("task_id", log)

    def test_poll_timeout_log_does_not_include_exception_details(self):
        class TimeoutSession(FakeSession):
            def get(self, url, **kwargs):
                raise requests.Timeout("secret signed URL")

        with tempfile.TemporaryDirectory() as workspace:
            audio = Path(workspace) / "audio.mp3"
            audio.write_bytes(b"mp3-data")
            with self.assertLogs("services.bcut_asr_service", level="WARNING") as captured:
                with self.assertRaisesRegex(BcutASRError, "查询任务失败"):
                    BcutASRClient(session=TimeoutSession()).transcribe_file(audio)
        log = " ".join(captured.output)
        self.assertIn("error_type=Timeout", log)
        self.assertNotIn("secret signed URL", log)

    def test_uploads_audio_and_returns_txt_srt_and_utterances(self):
        with tempfile.TemporaryDirectory() as workspace:
            audio = Path(workspace) / "audio.mp3"
            audio.write_bytes(b"mp3-data")
            session = FakeSession()

            result = BcutASRClient(session=session, poll_interval_seconds=0).transcribe_file(audio)

        self.assertEqual(result.text, "课堂内容")
        self.assertIn("00:00:00,000 --> 00:00:01,250", result.srt_content)
        self.assertEqual(result.utterances[0]["transcript"], "课堂内容")
        self.assertEqual([call[0] for call in session.calls], ["post", "put", "post", "post", "get"])

    def test_writes_required_artifacts_and_removes_temporary_mp3(self):
        class Audio:
            def process_replay_mp3(self, _resource, output_path):
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(b"mp3")
                return Path(output_path)

            def probe_media_duration(self, _path):
                return 2.0

        class ASR:
            def transcribe_file(self, _path):
                from services.bcut_asr_service import BcutTranscriptionResult
                return BcutTranscriptionResult("内容", "1\n00:00:00,000 --> 00:00:01,000\n内容\n", [{"start_time": 0, "end_time": 1000, "transcript": "内容"}])

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            result = BcutTranscriptionService(audio_service=Audio(), asr_client=ASR()).transcribe_replay(object(), output)

            self.assertTrue(result.txt_path.exists())
            self.assertTrue(result.srt_path.exists())
            self.assertTrue(result.json_path.exists())
            self.assertFalse((output / "temp" / "audio.mp3").exists())
            payload = __import__("json").loads(result.json_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["audio_duration_seconds"], 2.0)
            self.assertEqual(payload["duration"], 1000)

    def test_rejects_recognition_far_shorter_than_the_audio(self):
        calls = []

        class Audio:
            def process_replay_mp3(self, _resource, output_path):
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(b"mp3")
                return Path(output_path)

            def probe_media_duration(self, _path):
                return 7200.0

        class ASR:
            def transcribe_file(self, _path):
                calls.append(1)
                from services.bcut_asr_service import BcutTranscriptionResult
                return BcutTranscriptionResult("开头", "1\n00:00:00,000 --> 00:00:11,550\n开头\n", [{"start_time": 0, "end_time": 11550, "transcript": "开头"}])

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            with self.assertRaises(BcutASRError):
                BcutTranscriptionService(audio_service=Audio(), asr_client=ASR(), retries=1).transcribe_replay(object(), output)

        self.assertEqual(calls, [1])
        self.assertFalse((output / "transcript.json").exists())
        self.assertFalse((output / "transcript.txt").exists())

    def test_accepts_recognition_covering_the_audio(self):
        class Audio:
            def process_replay_mp3(self, _resource, output_path):
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(b"mp3")
                return Path(output_path)

            def probe_media_duration(self, _path):
                return 3600.0

        class ASR:
            def transcribe_file(self, _path):
                from services.bcut_asr_service import BcutTranscriptionResult
                return BcutTranscriptionResult("内容", "1\n00:00:00,000 --> 00:00:30,000\n内容\n", [{"start_time": 0, "end_time": 30_000_000, "transcript": "内容"}])

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            result = BcutTranscriptionService(audio_service=Audio(), asr_client=ASR(), retries=1).transcribe_replay(object(), output)
            self.assertTrue(result.txt_path.exists())

    def test_skips_coverage_check_without_a_detectable_duration(self):
        class Audio:
            def process_replay_mp3(self, _resource, output_path):
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(b"mp3")
                return Path(output_path)

            def probe_media_duration(self, _path):
                return None

        class ASR:
            def transcribe_file(self, _path):
                from services.bcut_asr_service import BcutTranscriptionResult
                return BcutTranscriptionResult("内容", "1\n00:00:00,000 --> 00:00:01,000\n内容\n", [{"start_time": 0, "end_time": 1000, "transcript": "内容"}])

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            result = BcutTranscriptionService(audio_service=Audio(), asr_client=ASR(), retries=1).transcribe_replay(object(), output)
            self.assertTrue(result.txt_path.exists())
            self.assertNotIn("audio_duration_seconds", __import__("json").loads(result.json_path.read_text(encoding="utf-8")))

    def test_transcribes_local_media_through_the_same_bcut_client(self):
        class Audio:
            def process_local_mp3(self, input_path, output_path):
                self.input_path = input_path
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(b"mp3")

            def probe_media_duration(self, _path):
                return None

        class ASR:
            def transcribe_file(self, path):
                self.path = path
                from services.bcut_asr_service import BcutTranscriptionResult
                return BcutTranscriptionResult("内容", "1\n00:00:00,000 --> 00:00:01,000\n内容\n", [{"start_time": 0, "end_time": 1000, "transcript": "内容"}])

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            result = BcutTranscriptionService(audio_service=Audio(), asr_client=ASR()).transcribe_local_file("input.wav", output)

            self.assertEqual(result.text, "内容")
            self.assertTrue(result.srt_path.exists())
            self.assertFalse((output / "temp" / "audio.mp3").exists())


if __name__ == "__main__":
    unittest.main()
