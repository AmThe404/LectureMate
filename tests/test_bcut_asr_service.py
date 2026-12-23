import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import requests

from services.bcut_asr_service import (API_COMMIT_UPLOAD, API_CREATE_TASK, API_REQ_UPLOAD, BcutASRClient, BcutASRError,
                                       BcutTranscriptionService)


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
                        BcutASRClient(session=session, poll_interval_seconds=0, poll_limit=2).transcribe_file(audio)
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
                    BcutASRClient(session=TimeoutSession(), poll_interval_seconds=0, poll_limit=2).transcribe_file(audio)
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

    def test_transient_poll_disconnect_continues_same_task_without_uploading_again(self):
        class PollRecoverySession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append(("get", url, kwargs))
                self.polls += 1
                if self.polls == 1:
                    raise requests.ConnectionError("private-token")
                if self.polls == 2:
                    raise requests.Timeout("private-token")
                return FakeResponse({"data": {"state": 4, "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}'}})

        with tempfile.TemporaryDirectory() as workspace:
            audio = Path(workspace) / "audio.mp3"
            audio.write_bytes(b"mp3")
            session = PollRecoverySession()
            with self.assertLogs("lecturemate.processing", level="ERROR"):
                result = BcutASRClient(
                    session=session, poll_interval_seconds=0, poll_limit=5, retry_backoff_seconds=0,
                ).transcribe_file(audio)
        self.assertEqual(result.text, "课堂内容")
        kinds = [(call[0], call[1]) for call in session.calls]
        self.assertEqual(sum(1 for kind, url in kinds if kind == "post" and url.endswith("/resource/create")), 1)
        self.assertEqual(sum(1 for kind, url in kinds if kind == "post" and url.endswith("/resource/create/complete")), 1)
        self.assertEqual(sum(1 for kind, url in kinds if kind == "post" and url.endswith("/task")), 1)
        self.assertEqual(sum(1 for kind, _url in kinds if kind == "put"), 1)
        polls = [call for call in session.calls if call[0] == "get"]
        self.assertEqual(len(polls), 3)
        self.assertTrue(all(call[2]["params"]["task_id"] == "task" for call in polls))

    def test_create_task_timeout_is_submission_unknown_and_is_not_repeated(self):
        class CreateTaskTimeoutSession(FakeSession):
            def post(self, url, **kwargs):
                self.calls.append(("post", url, kwargs))
                if url.endswith("/task"):
                    raise requests.Timeout("private-token")
                if url.endswith("/resource/create"):
                    return FakeResponse({"data": {"in_boss_key": "key", "resource_id": "resource", "upload_id": "upload", "upload_urls": ["https://upload.example/1"], "per_size": 10}})
                return FakeResponse({"data": {"download_url": "https://download.example/audio"}})

        class Audio:
            def __init__(self):
                self.extractions = 0

            def process_replay_mp3(self, _resource, output):
                self.extractions += 1
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"mp3")

            def inspect_mp3(self, _path):
                return {"format": "mp3"}

            def probe_media_duration(self, _path):
                return 2.0

        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            audio = Audio()
            session = CreateTaskTimeoutSession()
            service = BcutTranscriptionService(
                audio_service=audio,
                asr_client=BcutASRClient(session=session, poll_interval_seconds=0, retry_backoff_seconds=0),
                retries=3, audio_backoff_seconds=0,
            )
            with self.assertRaises(BcutASRError) as raised:
                service.transcribe_replay(object(), output, metadata=identity)
            self.assertEqual(raised.exception.code, "ASR_TASK_SUBMISSION_UNKNOWN")
            self.assertEqual(sum(1 for call in session.calls if call[0] == "post" and call[1].endswith("/task")), 1)
            recovery = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
            self.assertEqual(recovery["submission"], "unknown")
            self.assertTrue(recovery["audio"])
            self.assertTrue((output / "temp" / "audio.mp3").exists())

            restarted_session = CreateTaskTimeoutSession()
            restarted = BcutTranscriptionService(
                audio_service=audio,
                asr_client=BcutASRClient(session=restarted_session, poll_interval_seconds=0, retry_backoff_seconds=0),
                retries=3, audio_backoff_seconds=0,
            )
            with self.assertRaises(BcutASRError) as raised_again:
                restarted.transcribe_replay(object(), output, metadata=identity)
            self.assertEqual(raised_again.exception.code, "ASR_TASK_SUBMISSION_UNKNOWN")
            self.assertEqual(audio.extractions, 1)
            self.assertEqual(restarted_session.calls, [])


    def test_restart_with_persisted_submission_intent_is_unknown_without_new_task(self):
        class NoCallsSession(FakeSession):
            def post(self, url, **kwargs):
                raise AssertionError("restart must not submit another task")
            def put(self, url, **kwargs):
                raise AssertionError("restart must not upload")
            def get(self, url, **kwargs):
                raise AssertionError("restart without task_id cannot poll")

        from services.lecture_recovery_service import write_recovery
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            write_recovery(output, {
                "schema_version": 1, "identity": identity, "audio": None,
                "remote_task": None, "submission": "submitting",
            }, identity)
            session = NoCallsSession()
            with self.assertRaises(BcutASRError) as raised:
                BcutTranscriptionService(
                    audio_service=object(),
                    asr_client=BcutASRClient(session=session, poll_interval_seconds=0, retry_backoff_seconds=0),
                    retries=2, audio_backoff_seconds=0,
                ).transcribe_replay(object(), output, metadata=identity)
            self.assertEqual(raised.exception.code, "ASR_TASK_SUBMISSION_UNKNOWN")
            self.assertEqual(session.calls, [])
            recovery = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
            self.assertEqual(recovery["submission"], "unknown")

    def test_upload_part_failure_restarts_bounded_upload_without_duplicate_task(self):
        class FlakyPartSession(FakeSession):
            def __init__(self):
                super().__init__()
                self.part_calls = 0

            def put(self, url, **kwargs):
                self.calls.append(("put", url, kwargs))
                self.part_calls += 1
                if self.part_calls == 1:
                    raise requests.ConnectionError("private-token")
                return FakeResponse(headers={"Etag": "etag-1"})

        class Audio:
            def process_replay_mp3(self, _resource, output):
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"mp3")

            def inspect_mp3(self, _path):
                return {"format": "mp3"}

            def probe_media_duration(self, _path):
                return 2.0

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            session = FlakyPartSession()
            service = BcutTranscriptionService(
                audio_service=Audio(),
                asr_client=BcutASRClient(session=session, poll_interval_seconds=0, retry_backoff_seconds=0),
                retries=2, audio_backoff_seconds=0,
            )
            with self.assertLogs("lecturemate.processing", level="INFO") as captured:
                result = service.transcribe_replay(object(), output)
            self.assertEqual(result.text, "课堂内容")
            self.assertEqual(sum(1 for call in session.calls if call[0] == "post" and call[1].endswith("/resource/create")), 2)
            self.assertEqual(session.part_calls, 2)
            self.assertEqual(sum(1 for call in session.calls if call[0] == "post" and call[1].endswith("/task")), 1)
            self.assertFalse((output / "temp" / "audio.mp3").exists())
            log = "\n".join(captured.output)
            self.assertIn("stage=bcut_upload", log)
            self.assertIn("stage=bcut_create_task", log)
            self.assertIn("stage=bcut_remote_wait", log)
            self.assertIn("stage=audio_extract", log)

    def test_restart_reuses_verified_audio_recovery_without_ffmpeg(self):
        class FailingUploadSession(FakeSession):
            def put(self, url, **kwargs):
                self.calls.append(("put", url, kwargs))
                raise requests.ConnectionError("private-token")

        class Audio:
            def __init__(self):
                self.extractions = 0

            def process_replay_mp3(self, _resource, output):
                self.extractions += 1
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"mp3")

            def inspect_mp3(self, _path):
                return {"format": "mp3"}

            def probe_media_duration(self, _path):
                return 2.0

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            audio = Audio()
            with self.assertRaises(BcutASRError):
                BcutTranscriptionService(
                    audio_service=audio,
                    asr_client=BcutASRClient(session=FailingUploadSession(), poll_interval_seconds=0, retry_backoff_seconds=0),
                    retries=1, audio_backoff_seconds=0,
                ).transcribe_replay(object(), output)
            self.assertEqual(audio.extractions, 1)
            recovery = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
            self.assertTrue(recovery["audio"])
            self.assertTrue((output / "temp" / "audio.mp3").exists())

            restarted_audio = Audio()
            restarted_audio.process_replay_mp3 = lambda *_args: (_ for _ in ()).throw(AssertionError("FFmpeg must not rerun"))
            result = BcutTranscriptionService(
                audio_service=restarted_audio,
                asr_client=BcutASRClient(session=FakeSession(), poll_interval_seconds=0, retry_backoff_seconds=0),
                retries=1, audio_backoff_seconds=0,
            ).transcribe_replay(object(), output)
            self.assertEqual(result.text, "课堂内容")
            self.assertFalse((output / "temp" / "audio.mp3").exists())
            cleared = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
            self.assertIsNone(cleared["audio"])


    def test_restart_with_saved_task_id_polls_same_task_without_upload(self):
        class FailingPollSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append(("get", url, kwargs))
                raise requests.ConnectionError("private-token")

        class NoUploadSession(FakeSession):
            def post(self, url, **kwargs):
                raise AssertionError("restart must not upload or create another task")
            def put(self, url, **kwargs):
                raise AssertionError("restart must not upload another part")
            def get(self, url, **kwargs):
                self.calls.append(("get", url, kwargs))
                return FakeResponse({"data": {"state": 4, "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "恢复成功"}]}'}})

        class Audio:
            def __init__(self):
                self.extractions = 0
            def process_replay_mp3(self, _resource, output):
                self.extractions += 1
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"mp3")
            def inspect_mp3(self, _path):
                return {"format": "mp3"}
            def probe_media_duration(self, _path):
                return 2.0

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            audio = Audio()
            first = FailingPollSession()
            with self.assertRaises(BcutASRError):
                BcutTranscriptionService(
                    audio_service=audio,
                    asr_client=BcutASRClient(session=first, poll_interval_seconds=0, poll_limit=1, retry_backoff_seconds=0),
                    retries=2, audio_backoff_seconds=0,
                ).transcribe_replay(object(), output)
            self.assertEqual(audio.extractions, 1)
            recovery = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
            self.assertEqual(recovery["remote_task"]["task_id"], "task")
            self.assertTrue(recovery["audio"])

            restarted_audio = Audio()
            restarted_audio.process_replay_mp3 = lambda *_args: (_ for _ in ()).throw(AssertionError("FFmpeg must not rerun"))
            restarted_session = NoUploadSession()
            result = BcutTranscriptionService(
                audio_service=restarted_audio,
                asr_client=BcutASRClient(session=restarted_session, poll_interval_seconds=0, poll_limit=2, retry_backoff_seconds=0),
                retries=2, audio_backoff_seconds=0,
            ).transcribe_replay(object(), output)
            self.assertEqual(result.text, "恢复成功")
            self.assertEqual(restarted_session.calls[0][2]["params"]["task_id"], "task")
            self.assertFalse((output / "temp" / "audio.mp3").exists())

    def test_expired_replay_resource_refreshes_address_and_retries_extraction(self):
        from services.audio_service import ReplayResourceExpiredError

        resources = []

        class Audio:
            def __init__(self):
                self.calls = 0
            def process_replay_mp3(self, resource, output):
                self.calls += 1
                resources.append(resource)
                if self.calls == 1:
                    raise ReplayResourceExpiredError("expired")
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"mp3")
            def inspect_mp3(self, _path):
                return {"format": "mp3"}
            def probe_media_duration(self, _path):
                return 2.0

        class ASR:
            def transcribe_file(self, _path):
                from services.bcut_asr_service import BcutTranscriptionResult
                return BcutTranscriptionResult("刷新成功", "1\n00:00:00,000 --> 00:00:01,000\n刷新成功\n", [{"start_time": 0, "end_time": 1000, "transcript": "刷新成功"}])

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            result = BcutTranscriptionService(
                audio_service=Audio(), asr_client=ASR(), audio_retries=2, audio_backoff_seconds=0,
            ).transcribe_replay("old", output, replay_provider=lambda: "new")
            self.assertEqual(result.text, "刷新成功")
            self.assertEqual(resources, ["old", "new"])

    def test_ffmpeg_interruption_retries_bounded_and_only_saves_verified_audio(self):
        from services.audio_service import AudioConversionFailedError

        class InterruptedAudio:
            def __init__(self):
                self.calls = 0
            def process_replay_mp3(self, _resource, output):
                self.calls += 1
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"partial")
                if self.calls == 1:
                    raise AudioConversionFailedError("interrupted")
                Path(output).write_bytes(b"mp3")
            def inspect_mp3(self, _path):
                return {"format": "mp3"}
            def probe_media_duration(self, _path):
                return 2.0

        class ASR:
            def transcribe_file(self, _path):
                from services.bcut_asr_service import BcutTranscriptionResult
                return BcutTranscriptionResult("重试成功", "1\n00:00:00,000 --> 00:00:01,000\n重试成功\n", [{"start_time": 0, "end_time": 1000, "transcript": "重试成功"}])

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            audio = InterruptedAudio()
            result = BcutTranscriptionService(
                audio_service=audio, asr_client=ASR(), audio_retries=2, audio_backoff_seconds=0,
            ).transcribe_replay(object(), output)
            self.assertEqual(result.text, "重试成功")
            self.assertEqual(audio.calls, 2)
            self.assertFalse((output / "temp" / "audio.mp3").exists())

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


    def test_damaged_result_after_task_id_never_reuploads_or_recreates_task(self):
        class Audio:
            def __init__(self):
                self.extractions = 0

            def process_replay_mp3(self, _resource, output):
                self.extractions += 1
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"mp3")

            def inspect_mp3(self, _path):
                return {"format": "mp3"}

            def probe_media_duration(self, _path):
                return 2.0

        damaged_results = (
            "{bad",
            '{"utterances": null}',
            '{"utterances": []}',
            '{"utterances": [{"start_time": 0, "end_time": 0, "transcript": "无效"}]}',
        )
        for raw_result in damaged_results:
            with self.subTest(raw_result=raw_result), tempfile.TemporaryDirectory() as workspace:
                class DamagedResultSession(FakeSession):
                    def get(self, url, **kwargs):
                        self.calls.append(("get", url, kwargs))
                        return FakeResponse({"data": {"state": 4, "result": raw_result}})

                class ResumeOnlySession(FakeSession):
                    def post(self, url, **kwargs):
                        raise AssertionError("a known task id must never upload or create another task")

                    def put(self, url, **kwargs):
                        raise AssertionError("a known task id must never upload another part")

                    def get(self, url, **kwargs):
                        self.calls.append(("get", url, kwargs))
                        return FakeResponse({"data": {"state": 4, "result": raw_result}})

                output = Path(workspace) / "lecture"
                audio = Audio()
                session = DamagedResultSession()
                service = BcutTranscriptionService(
                    audio_service=audio,
                    asr_client=BcutASRClient(session=session, poll_interval_seconds=0, retry_backoff_seconds=0),
                    retries=2, audio_backoff_seconds=0,
                )
                with self.assertLogs("lecturemate.processing", level="ERROR") as logs:
                    with self.assertRaises(BcutASRError) as raised:
                        service.transcribe_replay(object(), output)
                self.assertEqual(raised.exception.remote_task_id, "task")
                self.assertFalse(raised.exception.retryable)
                kinds = [(call[0], call[1]) for call in session.calls]
                self.assertEqual(sum(1 for kind, url in kinds if kind == "post" and url.endswith("/resource/create")), 1)
                self.assertEqual(sum(1 for kind, _url in kinds if kind == "put"), 1)
                self.assertEqual(sum(1 for kind, url in kinds if kind == "post" and url.endswith("/resource/create/complete")), 1)
                self.assertEqual(sum(1 for kind, url in kinds if kind == "post" and url.endswith("/task")), 1)
                self.assertEqual(sum(1 for kind, _url in kinds if kind == "get"), 1)
                self.assertIn("bcut_parse_failed", "\n".join(logs.output))
                recovery = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
                self.assertEqual(recovery["remote_task"]["task_id"], "task")
                self.assertEqual(recovery["submission"], "submitted")

                resumed_session = ResumeOnlySession()
                resumed = BcutTranscriptionService(
                    audio_service=audio,
                    asr_client=BcutASRClient(session=resumed_session, poll_interval_seconds=0, retry_backoff_seconds=0),
                    retries=2, audio_backoff_seconds=0,
                )
                with self.assertLogs("lecturemate.processing", level="ERROR"):
                    with self.assertRaises(BcutASRError) as raised_again:
                        resumed.transcribe_replay(object(), output)
                self.assertEqual(raised_again.exception.remote_task_id, "task")
                self.assertEqual(len(resumed_session.calls), 1)
                self.assertEqual(resumed_session.calls[0][2]["params"]["task_id"], "task")
                self.assertEqual(audio.extractions, 1)


    def test_create_task_rejection_clears_submission_intent_and_retry_can_submit(self):
        class Audio:
            def __init__(self):
                self.extractions = 0

            def process_replay_mp3(self, _resource, output):
                self.extractions += 1
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"mp3")

            def inspect_mp3(self, _path):
                return {"format": "mp3"}

            def probe_media_duration(self, _path):
                return 2.0

        class RejectingSession(FakeSession):
            def __init__(self, status):
                super().__init__()
                self.status = status

            def post(self, url, **kwargs):
                self.calls.append(("post", url, kwargs))
                if url.endswith("/resource/create"):
                    return FakeResponse({"data": {"in_boss_key": "key", "resource_id": "resource", "upload_id": "upload",
                                                  "upload_urls": ["https://upload.example/1"], "per_size": 10}})
                if url.endswith("/resource/create/complete"):
                    return FakeResponse({"data": {"download_url": "https://download.example/audio"}})
                response = requests.Response()
                response.status_code = self.status
                raise requests.HTTPError("private-token", response=response)

        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        for status in (403, 429):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as workspace:
                output = Path(workspace) / "lecture"
                session = RejectingSession(status)
                service = BcutTranscriptionService(
                    audio_service=Audio(),
                    asr_client=BcutASRClient(session=session, poll_interval_seconds=0, retry_backoff_seconds=0),
                    retries=2, audio_backoff_seconds=0,
                )
                with self.assertLogs("lecturemate.processing", level="ERROR"):
                    with self.assertRaises(BcutASRError) as raised:
                        service.transcribe_replay(object(), output, metadata=identity)
                self.assertEqual(raised.exception.retryable, status == 429)
                self.assertEqual(sum(1 for call in session.calls if call[0] == "post" and call[1].endswith("/task")),
                                 2 if status == 429 else 1)
                recovery = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
                self.assertIsNone(recovery["submission"])
                self.assertIsNone(recovery["remote_task"])
                self.assertTrue(recovery["audio"])

                restarted_audio = Audio()
                restarted_audio.process_replay_mp3 = lambda *_args: (_ for _ in ()).throw(
                    AssertionError("verified audio must be reused after a rejected task creation")
                )
                fixed_session = FakeSession()
                result = BcutTranscriptionService(
                    audio_service=restarted_audio,
                    asr_client=BcutASRClient(session=fixed_session, poll_interval_seconds=0, retry_backoff_seconds=0),
                    retries=2, audio_backoff_seconds=0,
                ).transcribe_replay(object(), output, metadata=identity)
                self.assertEqual(result.text, "课堂内容")
                self.assertEqual(sum(1 for call in fixed_session.calls if call[0] == "post" and call[1].endswith("/task")), 1)
                self.assertEqual(restarted_audio.extractions, 0)


    def test_remote_terminal_failure_clears_task_and_allows_new_task_on_retry(self):
        class TerminalSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append(("get", url, kwargs))
                return FakeResponse({"data": {"state": -1}})

        class Audio:
            def __init__(self):
                self.extractions = 0

            def process_replay_mp3(self, _resource, output):
                self.extractions += 1
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"mp3")

            def inspect_mp3(self, _path):
                return {"format": "mp3"}

            def probe_media_duration(self, _path):
                return 2.0

        from services.lecture_recovery_service import write_recovery
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            session = TerminalSession()
            service = BcutTranscriptionService(
                audio_service=Audio(),
                asr_client=BcutASRClient(session=session, poll_interval_seconds=0, retry_backoff_seconds=0),
                retries=2, audio_backoff_seconds=0,
            )
            with self.assertLogs("lecturemate.processing", level="ERROR") as logs:
                with self.assertRaises(BcutASRError) as raised:
                    service.transcribe_replay(object(), output, metadata=identity)
            self.assertEqual(raised.exception.code, "ASR_REMOTE_FAILED")
            self.assertTrue(raised.exception.remote_failed)
            self.assertIn("error_code=ASR_REMOTE_FAILED", "\n".join(logs.output))
            recovery = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
            self.assertIsNone(recovery["remote_task"])
            self.assertIsNone(recovery["submission"])
            self.assertTrue(recovery["audio"])

            retry_session = FakeSession()
            result = BcutTranscriptionService(
                audio_service=Audio(),
                asr_client=BcutASRClient(session=retry_session, poll_interval_seconds=0, retry_backoff_seconds=0),
                retries=2, audio_backoff_seconds=0,
            ).transcribe_replay(object(), output, metadata=identity)
            self.assertEqual(result.text, "课堂内容")
            self.assertEqual(sum(1 for call in retry_session.calls if call[0] == "post" and call[1].endswith("/task")), 1)

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            write_recovery(output, {
                "schema_version": 1, "identity": identity, "run_id": "run-1",
                "audio": None, "remote_task": {"task_id": "task"}, "submission": "submitted",
            }, identity, "run-1")
            with self.assertRaises(BcutASRError) as resumed:
                BcutTranscriptionService(
                    audio_service=object(),
                    asr_client=BcutASRClient(session=TerminalSession(), poll_interval_seconds=0, retry_backoff_seconds=0),
                    retries=2, audio_backoff_seconds=0,
                ).transcribe_replay(object(), output, metadata=identity)
            self.assertTrue(resumed.exception.remote_failed)
            cleared = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
            self.assertIsNone(cleared["remote_task"])
            self.assertIsNone(cleared["submission"])


    def test_audio_recovery_duration_mismatch_is_not_reused(self):
        class Audio:
            def __init__(self):
                self.extractions = 0

            def process_replay_mp3(self, _resource, output):
                self.extractions += 1
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"mp3")

            def inspect_mp3(self, _path):
                return {"format": "mp3"}

            def probe_media_duration(self, _path):
                return 2.0

        class ASR:
            def transcribe_file(self, _path):
                from services.bcut_asr_service import BcutTranscriptionResult
                return BcutTranscriptionResult("内容", "1\n00:00:00,000 --> 00:00:01,000\n内容\n",
                                               [{"start_time": 0, "end_time": 1000, "transcript": "内容"}])

        from services.lecture_recovery_service import write_recovery
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            (output / "temp").mkdir(parents=True)
            (output / "temp" / "audio.mp3").write_bytes(b"mp3")
            write_recovery(output, {
                "schema_version": 1, "identity": identity, "run_id": "run-1",
                "audio": {"path": "temp/audio.mp3", "bytes": 3, "duration_seconds": 99.0},
                "remote_task": None, "submission": None,
            }, identity, "run-1")
            audio = Audio()
            result = BcutTranscriptionService(audio_service=audio, asr_client=ASR(), retries=1).transcribe_replay(
                object(), output, metadata=identity,
            )
            self.assertEqual(result.text, "内容")
            self.assertEqual(audio.extractions, 1)


    def test_replay_refresh_permanent_look_error_is_not_retried(self):
        from services.look_service import LookPermanentRequestError
        service = BcutTranscriptionService(audio_service=object(), asr_client=object(), retries=3,
                                           audio_backoff_seconds=0)
        calls = []

        def provider():
            calls.append(True)
            raise LookPermanentRequestError("forbidden", status_code=403)

        with self.assertRaises(LookPermanentRequestError):
            service._refresh_replay(provider, 0)
        self.assertEqual(len(calls), 1)


class AccessRestricted412Tests(unittest.TestCase):
    @staticmethod
    def _restricted_response(headers=None, body=None):
        response = requests.Response()
        response.status_code = 412
        response.headers.update(headers or {})
        if body is not None:
            response._content = json.dumps(body).encode("utf-8")
        return response

    def test_result_query_412_raises_access_restricted_not_generic_retry(self):
        session = FakeSession()

        def get(url, **kwargs):
            session.calls.append(("get", url, kwargs))
            raise requests.HTTPError("private-token", response=self._restricted_response())

        session.get = get
        with tempfile.TemporaryDirectory() as workspace:
            audio = Path(workspace) / "audio.mp3"
            audio.write_bytes(b"mp3")
            with self.assertLogs("lecturemate.processing", level="ERROR") as captured:
                with self.assertRaises(BcutASRError) as raised:
                    BcutASRClient(session=session, poll_interval_seconds=0, retry_backoff_seconds=0).transcribe_file(audio)
        self.assertEqual(raised.exception.code, "ASR_ACCESS_RESTRICTED")
        self.assertEqual(raised.exception.remote_task_id, "task")
        self.assertFalse(raised.exception.retryable)
        # The 412 is never part of the generic retry loop: exactly one query.
        self.assertEqual(sum(1 for call in session.calls if call[0] == "get"), 1)
        self.assertIn("bcut_poll_restricted", "\n".join(captured.output))
        self.assertNotIn("private-token", "\n".join(captured.output))

    def test_412_manual_verification_marker_is_flagged(self):
        session = FakeSession()

        def get(url, **kwargs):
            session.calls.append(("get", url, kwargs))
            raise requests.HTTPError("private-token", response=self._restricted_response(body={"message": "请完成人机验证"}))

        session.get = get
        with tempfile.TemporaryDirectory() as workspace:
            audio = Path(workspace) / "audio.mp3"
            audio.write_bytes(b"mp3")
            with self.assertLogs("lecturemate.processing", level="ERROR"):
                with self.assertRaises(BcutASRError) as raised:
                    BcutASRClient(session=session, poll_interval_seconds=0, retry_backoff_seconds=0).transcribe_file(audio)
        self.assertTrue(getattr(raised.exception, "manual_verification_required", False))

    def test_412_retry_after_header_and_body_are_parsed(self):
        from services.bcut_asr_service import _access_restricted_details
        response = self._restricted_response(headers={"Retry-After": "45"}, body={"wait_seconds": 90})
        manual, retry_after = _access_restricted_details(response, None)
        self.assertFalse(manual)
        self.assertEqual(retry_after, 90.0)
        response = self._restricted_response(headers={"Retry-After": "45"})
        self.assertEqual(_access_restricted_details(response, None), (False, 45.0))


class ProgressivePollingTests(unittest.TestCase):
    def test_interval_schedule_matches_5_10_20_seconds(self):
        from services.bcut_asr_service import progressive_poll_interval
        self.assertEqual(progressive_poll_interval(2, 0), 2)  # never exceeds the configured base
        self.assertEqual(progressive_poll_interval(60, 0), 5)
        self.assertEqual(progressive_poll_interval(60, 29.9), 5)
        self.assertEqual(progressive_poll_interval(60, 30), 10)
        self.assertEqual(progressive_poll_interval(60, 119), 10)
        self.assertEqual(progressive_poll_interval(60, 120), 20)
        self.assertEqual(progressive_poll_interval(60, 3600), 20)

    def _run_progressive(self, progressive, finish_after_seconds, base_interval):
        """Fake clock: return the query times (seconds) and the finish time."""
        from unittest.mock import patch
        from services.bcut_asr_service import BcutASRClient

        clock = [0.0]
        polls = []

        class ClockSession(FakeSession):
            def get(self, url, **kwargs):
                polls.append(clock[0])
                if clock[0] >= finish_after_seconds:
                    return FakeResponse({"data": {"state": 4, "result": '{"utterances": [{"start_time": 0, "end_time": 1000, "transcript": "ok"}]}'}})
                return FakeResponse({"data": {"state": 1}})

        def sleep(seconds):
            clock[0] += max(0.0, seconds)

        client = BcutASRClient(session=ClockSession(), poll_interval_seconds=base_interval, poll_limit=1000,
                               progressive_poll=progressive)
        with patch("services.bcut_asr_service.time.sleep", side_effect=sleep), \
             patch("services.bcut_asr_service.time.perf_counter", side_effect=lambda: clock[0]), \
             patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=lambda: clock[0]):
            client._poll_task("task")
        return polls, clock[0]

    def test_progressive_polling_reduces_queries_and_keeps_short_task_latency(self):
        """Fake clock: compare fixed 2s polling with the 5/10/20s progressive schedule."""
        fixed_polls, fixed_finish = self._run_progressive(False, 8, 2)
        progressive_polls, progressive_finish = self._run_progressive(True, 8, 20)
        # First query is immediate; the short task (ready at 8s) is fetched at the
        # 10s step (5s step at t=5 still sees pending), i.e. 2s later than fixed 2s polling.
        self.assertEqual(fixed_polls[0], 0.0)
        self.assertEqual(progressive_polls[0], 0.0)
        self.assertEqual(progressive_polls, [0.0, 5.0, 10.0])
        self.assertEqual(progressive_finish, 10.0)
        self.assertEqual(fixed_polls, [0.0, 2.0, 4.0, 6.0, 8.0])
        self.assertEqual(fixed_finish, 8.0)
        self.assertEqual(progressive_finish - fixed_finish, 2.0)
        # Latency stays within one 5s step of the task becoming ready.
        self.assertLessEqual(progressive_finish, fixed_finish + 5)
        self.assertLess(len(progressive_polls), len(fixed_polls))

    def test_progressive_polling_fake_clock_query_times_and_counts(self):
        """Fake clock: exact query times for each step (5s / 10s / 20s) and long-task savings."""
        # 90s task: 0,5,10,15,20,25,30 then 10s steps (40..90).
        polls, finish = self._run_progressive(True, 90, 20)
        self.assertEqual(polls, [0.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0])
        self.assertEqual(finish, 90.0)
        self.assertEqual(len(polls), 13)
        # 300s task: adds 20s steps from 120 on.
        polls, finish = self._run_progressive(True, 300, 20)
        self.assertEqual(polls[:13], [0.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0])
        self.assertEqual(polls[13:], [100.0, 110.0, 120.0, 140.0, 160.0, 180.0, 200.0, 220.0, 240.0, 260.0, 280.0, 300.0])
        self.assertEqual(finish, 300.0)
        self.assertEqual(len(polls), 25)
        fixed_polls, _ = self._run_progressive(False, 300, 2)
        self.assertEqual(len(fixed_polls), 151)
        self.assertLess(len(polls), len(fixed_polls))

    def test_progressive_steps_never_exceed_a_short_configured_base_interval(self):
        # A test override below the progressive steps keeps its own cadence.
        polls, finish = self._run_progressive(True, 8, 2)
        self.assertEqual(polls, [0.0, 2.0, 4.0, 6.0, 8.0])
        self.assertEqual(finish, 8.0)


class _FakeClock:
    """Wall clock + perf_counter + sleep driven together for budget tests."""

    def __init__(self, start=1_000.0):
        self.now = float(start)

    def wall(self):
        return self.now

    def perf(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, float(seconds))


class PollBudgetAndServerWaitTests(unittest.TestCase):
    """Fake-clock checks for the persisted poll budget and Retry-After forms."""

    @staticmethod
    def _restricted(headers=None, body=None):
        response = requests.Response()
        response.status_code = 412
        response.headers.update(headers or {})
        if body is not None:
            response._content = json.dumps(body).encode("utf-8")
        return response

    def _client(self, get, **kwargs):
        session = FakeSession()
        session.get = get
        options = {"session": session, "poll_interval_seconds": 5, "poll_limit": 1000, "request_timeout_seconds": 30}
        options.update(kwargs)
        return BcutASRClient(**options)

    def test_retry_after_http_date_and_seconds_are_parsed(self):
        from email.utils import formatdate
        from services.bcut_asr_service import _access_restricted_details, _parse_retry_after
        now = 1_700_000_000.0
        with patch("services.bcut_asr_service._retry_after_wall_clock", return_value=now):
            date_value = formatdate(now + 45, usegmt=True)
            self.assertAlmostEqual(_parse_retry_after(date_value), 45.0, places=3)
            response = self._restricted(headers={"Retry-After": date_value})
            self.assertEqual(_access_restricted_details(response, None), (False, 45.0))
            self.assertEqual(_parse_retry_after(formatdate(now - 60, usegmt=True)), 0.0)
            self.assertEqual(_parse_retry_after("30"), 30.0)
            response = self._restricted(headers={"Retry-After": "45"}, body={"wait_seconds": 90})
            self.assertEqual(_access_restricted_details(response, None), (False, 90.0))
            self.assertIsNone(_parse_retry_after("not-a-date"))
            self.assertEqual(_access_restricted_details(self._restricted(headers={"Retry-After": "n/a"}), None),
                             (False, None))

    def test_manual_verification_is_flagged_without_retry_after(self):
        from services.bcut_asr_service import _access_restricted_details
        response = self._restricted(headers={"Retry-After": "45"}, body={"message": "请完成人机验证"})
        manual, _retry_after = _access_restricted_details(response, None)
        # The manual-verification flag stops automatic recovery; any wait is ignored.
        self.assertTrue(manual)

    def test_manual_verification_boolean_flag_is_flagged(self):
        """An explicit boolean flag such as captcha_required=true requires manual verification."""
        from services.bcut_asr_service import _access_restricted_details
        for body in ({"captcha_required": True}, {"captcha_required": "true"}, {"verify_required": True},
                     {"data": {"captcha_required": True}}):
            manual, _retry_after = _access_restricted_details(self._restricted(body=body), None)
            self.assertTrue(manual, body)
        # A false flag (or an unrelated boolean) never requests manual verification.
        for body in ({"captcha_required": False}, {"ok": True}):
            manual, _retry_after = _access_restricted_details(self._restricted(body=body), None)
            self.assertFalse(manual, body)

    def test_progressive_step_uses_the_original_polling_start_after_resume(self):
        """A deferred resume continues at the 10s/20s step, not from the 5s step again."""
        clock = _FakeClock()
        polls = []
        script = ["412"] + ["pending"] * 200

        def get(url, **kwargs):
            polls.append(clock.now)
            action = script.pop(0)
            if action == "412":
                raise requests.HTTPError("private", response=self._restricted())
            if action == "pending":
                return FakeResponse({"data": {"state": 1}})
            return FakeResponse({"data": {"state": 4, "result": '{"utterances": [{"start_time": 0, "end_time": 1000, "transcript": "ok"}]}'}})

        with patch("services.bcut_asr_service.time.perf_counter", side_effect=clock.perf), \
             patch("services.bcut_asr_service.time.sleep", side_effect=clock.sleep), \
             patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=clock.wall), \
             self.assertLogs("lecturemate.processing", level="ERROR"):
            started = clock.now
            client = self._client(get, max_wait_seconds=600, poll_interval_seconds=20)
            state = {}
            with self.assertRaises(BcutASRError) as first:
                client._poll_task("task", max_wait_seconds=600, on_poll_state=lambda s: state.update(s))
            self.assertEqual(first.exception.code, "ASR_ACCESS_RESTRICTED")
            self.assertEqual(state["poll_started_at"], started)
            # 50 seconds after the original polling start: already in the 10s step.
            clock.now = started + 50.0
            with self.assertRaises(BcutASRError) as second:
                client._poll_task("task", max_wait_seconds=600, budget=state, on_poll_state=lambda s: state.update(s))
            self.assertEqual(second.exception.code, "ASR_TIMEOUT")
        # Resumed at t=50: pending at 50, next step is 10s (not 5s) -> 60, then 70.
        resumed_polls = [t for t in polls if t >= started + 50.0]
        self.assertEqual(resumed_polls[:3], [started + 50.0, started + 60.0, started + 70.0])
        self.assertEqual(state["poll_started_at"], started)

    def test_poll_budget_survives_suspend_resume_and_pending_responses(self):
        """Fake clock: attempts and the original deadline persist across calls; exhaustion sends no query."""
        clock = _FakeClock()
        polls = []
        script = ["pending", "pending", "412", "pending", "412", "pending"]

        def get(url, **kwargs):
            polls.append(clock.now)
            action = script.pop(0) if script else "pending"
            if action == "412":
                raise requests.HTTPError("private", response=self._restricted())
            if action == "pending":
                return FakeResponse({"data": {"state": 1}})
            return FakeResponse({"data": {"state": 4, "result": '{"utterances": [{"start_time": 0, "end_time": 1000, "transcript": "ok"}]}'}})

        with patch("services.bcut_asr_service.time.perf_counter", side_effect=clock.perf), \
             patch("services.bcut_asr_service.time.sleep", side_effect=clock.sleep), \
             patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=clock.wall), \
             self.assertLogs("lecturemate.processing", level="ERROR"):
            started = clock.now
            client = self._client(get, max_wait_seconds=600)
            state = {}
            with self.assertRaises(BcutASRError) as first:
                client._poll_task("task", max_wait_seconds=600, on_poll_state=lambda s: state.update(s))
            self.assertEqual(first.exception.code, "ASR_ACCESS_RESTRICTED")
            self.assertEqual(state["poll_attempts"], len(polls))
            self.assertEqual(state["deadline_at"], started + 600)
            # Suspend for 10 seconds (the 412 retry delay), then resume with the
            # persisted budget and a *fresh* full max_wait_seconds: the budget
            # must not restart.
            clock.now += 10.0
            before_resume = len(polls)
            with self.assertRaises(BcutASRError) as second:
                client._poll_task("task", max_wait_seconds=600, budget=state,
                                  on_poll_state=lambda s: state.update(s))
            self.assertEqual(second.exception.code, "ASR_ACCESS_RESTRICTED")
            self.assertEqual(state["poll_attempts"], len(polls))
            self.assertEqual(state["deadline_at"], started + 600)
            self.assertEqual(len(polls) - before_resume, 2)  # "pending" then "412"
            # The original deadline was kept even though a full budget was passed.
            self.assertEqual(len(polls), 5)
            # Consume the rest of the budget with pending responses: the final
            # query happens before the original deadline, then polling stops.
            script[:] = ["pending"] * 10
            with self.assertRaises(BcutASRError) as timeout:
                client._poll_task("task", max_wait_seconds=600, budget=state,
                                  on_poll_state=lambda s: state.update(s))
            self.assertEqual(timeout.exception.code, "ASR_TIMEOUT")
            self.assertEqual(state["deadline_at"], started + 600)
            self.assertLessEqual(max(polls), started + 600)
            self.assertGreater(len(polls), 5)
            # Exhausted budget: a later resume (e.g. deferred recovery) with a
            # fresh max_wait_seconds sends no query at all.
            count = len(polls)
            clock.now = state["deadline_at"] + 1
            with self.assertRaises(BcutASRError) as exhausted:
                client._poll_task("task", max_wait_seconds=600, budget=state,
                                  on_poll_state=lambda s: state.update(s))
            self.assertEqual(exhausted.exception.code, "ASR_TIMEOUT")
            self.assertEqual(len(polls), count)
            # A resumed call continues the persisted count instead of restarting it.
            clock.now = state["deadline_at"] + 1
            resumed = {"deadline_at": clock.now + 100, "poll_attempts": 7, "max_wait_seconds": 100}
            with self.assertRaises(BcutASRError) as again:
                client._poll_task("task", max_wait_seconds=100, budget=resumed,
                                  on_poll_state=lambda s: resumed.update(s))
            self.assertEqual(again.exception.code, "ASR_TIMEOUT")
            issued = len(polls) - count
            self.assertGreater(issued, 0)
            self.assertEqual(resumed["poll_attempts"], 7 + issued)

    def test_zero_second_budget_is_exhausted_not_unbounded(self):
        clock = _FakeClock()
        polls = []

        def get(url, **kwargs):
            polls.append(clock.now)
            return FakeResponse({"data": {"state": 1}})

        with patch("services.bcut_asr_service.time.perf_counter", side_effect=clock.perf), \
             patch("services.bcut_asr_service.time.sleep", side_effect=clock.sleep), \
             patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=clock.wall), \
             self.assertLogs("lecturemate.processing", level="ERROR"):
            client = self._client(get, max_wait_seconds=0)
            with self.assertRaises(BcutASRError) as raised:
                client._poll_task("task", max_wait_seconds=0)
            self.assertEqual(raised.exception.code, "ASR_TIMEOUT")
            self.assertEqual(polls, [])
            # A persisted zero-remaining budget is exhausted too.
            with self.assertRaises(BcutASRError):
                client._poll_task("task", max_wait_seconds=600,
                                  budget={"deadline_at": clock.now, "poll_attempts": 0, "max_wait_seconds": 600})
            self.assertEqual(polls, [])

    def test_resume_with_one_query_left_sends_only_that_query_then_stops(self):
        """Fake clock: remaining cumulative quota (poll_limit - used) is enforced on resume."""
        clock = _FakeClock()
        polls = []

        def get(url, **kwargs):
            polls.append(clock.now)
            return FakeResponse({"data": {"state": 1}})

        with patch("services.bcut_asr_service.time.perf_counter", side_effect=clock.perf), \
             patch("services.bcut_asr_service.time.sleep", side_effect=clock.sleep), \
             patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=clock.wall), \
             self.assertLogs("lecturemate.processing", level="ERROR"):
            client = self._client(get, poll_limit=5)
            state = {"deadline_at": clock.now + 600, "poll_attempts": 4, "max_wait_seconds": 600}
            started = clock.now
            with self.assertRaises(BcutASRError) as raised:
                client._poll_task("task", max_wait_seconds=600, budget=state,
                                  on_poll_state=lambda s: state.update(s))
            self.assertEqual(raised.exception.code, "ASR_TIMEOUT")
            # Only the single remaining query is sent; the pending response
            # ends the poll immediately without waiting for another interval.
            self.assertEqual(len(polls), 1)
            self.assertEqual(clock.now, started)
            self.assertEqual(state["poll_attempts"], 5)
            self.assertEqual(state["deadline_at"], started + 600)

    def test_resume_with_exhausted_quota_sends_no_query(self):
        """Fake clock: used attempts >= poll_limit sends zero requests even before the deadline."""
        clock = _FakeClock()
        polls = []

        def get(url, **kwargs):
            polls.append(clock.now)
            return FakeResponse({"data": {"state": 1}})

        with patch("services.bcut_asr_service.time.perf_counter", side_effect=clock.perf), \
             patch("services.bcut_asr_service.time.sleep", side_effect=clock.sleep), \
             patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=clock.wall), \
             self.assertLogs("lecturemate.processing", level="ERROR"):
            client = self._client(get, poll_limit=5)
            for used in (5, 9):
                state = {"deadline_at": clock.now + 600, "poll_attempts": used, "max_wait_seconds": 600}
                with self.assertRaises(BcutASRError) as raised:
                    client._poll_task("task", max_wait_seconds=600, budget=state,
                                      on_poll_state=lambda s: state.update(s))
                self.assertEqual(raised.exception.code, "ASR_TIMEOUT")
                self.assertEqual(state["poll_attempts"], used)
            self.assertEqual(polls, [])
            # A zero-second wait budget also sends nothing.
            with self.assertRaises(BcutASRError):
                client._poll_task("task", max_wait_seconds=0)
            self.assertEqual(polls, [])

    def test_upload_and_create_task_412_never_enter_access_restricted(self):
        """412 during upload session, part PUT, commit or create task is a plain failure."""
        import tempfile

        def restricted_post(url, **kwargs):
            raise requests.HTTPError("private", response=self._restricted())

        def restricted_put(url, **kwargs):
            raise requests.HTTPError("private", response=self._restricted())

        # Each stage: the session call that carries the restricted request.
        expected_stage_call = {"create_upload": "post", "upload_part": "put", "commit_upload": "post", "create_task": "post"}
        for stage in ("create_upload", "upload_part", "commit_upload", "create_task"):
            session = FakeSession()
            healthy_post = session.post
            if stage == "create_upload":
                # Resource/create itself is restricted.
                def create_upload_restricted(url, _session=session, **kwargs):
                    _session.calls.append(("post", url, kwargs))
                    return restricted_post(url, **kwargs)

                session.post = create_upload_restricted
            elif stage == "upload_part":
                # Upload session and commit stay healthy; only the part PUT is restricted.
                def upload_part_restricted(url, _session=session, **kwargs):
                    _session.calls.append(("put", url, kwargs))
                    return restricted_put(url, **kwargs)

                session.put = upload_part_restricted
            elif stage == "commit_upload":
                def commit_restricted(url, _session=session, _healthy=healthy_post, **kwargs):
                    if url.endswith("/resource/create/complete"):
                        _session.calls.append(("post", url, kwargs))
                        return restricted_post(url, **kwargs)
                    return _healthy(url, **kwargs)

                session.post = commit_restricted
            else:
                # Upload session, part PUT and commit all succeed; only task creation is restricted.
                def create_task_restricted(url, _session=session, _healthy=healthy_post, **kwargs):
                    if url.endswith("/task"):
                        _session.calls.append(("post", url, kwargs))
                        return restricted_post(url, **kwargs)
                    return _healthy(url, **kwargs)

                session.post = create_task_restricted
            with tempfile.TemporaryDirectory() as workspace, self.subTest(stage=stage):
                audio = Path(workspace) / "audio.mp3"
                audio.write_bytes(b"mp3")
                with self.assertLogs("lecturemate.processing", level="ERROR") as captured, \
                     self.assertRaises(BcutASRError) as raised:
                    self._client(session.get, session=session, poll_interval_seconds=0,
                                 retry_backoff_seconds=0, poll_limit=10).transcribe_file(audio)
                self.assertNotEqual(getattr(raised.exception, "code", None), "ASR_ACCESS_RESTRICTED")
                self.assertFalse(getattr(raised.exception, "manual_verification_required", False))
                self.assertEqual(session.polls, 0)
                self.assertIsNone(getattr(raised.exception, "retry_after_seconds", None))
                # The 412 hit exactly the intended stage and never a result query.
                self.assertEqual(session.calls[-1][0], expected_stage_call[stage])
                self.assertEqual(sum(1 for call in session.calls if call[0] == "get"), 0)
                text = "\n".join(captured.output)
                # The logged failure names the stage that actually hit the 412.
                events = "\n".join(record.getMessage() for record in captured.records)
                if stage == "create_upload":
                    self.assertEqual([(call[0], call[1]) for call in session.calls], [("post", API_REQ_UPLOAD)])
                    self.assertIn("bcut_upload_failed", events)
                    self.assertIn("request_stage=upload", events)
                    self.assertNotIn("bcut_upload_part_failed", events)
                elif stage == "upload_part":
                    self.assertEqual(session.calls[-1][1], "https://upload.example/1")
                    self.assertIn("bcut_upload_part_failed", events)
                    self.assertIn("request_stage=upload_part", events)
                elif stage == "commit_upload":
                    # Upload session and part PUT succeeded; the 412 hit the single commit call.
                    self.assertEqual([(call[0], call[1]) for call in session.calls],
                                     [("post", API_REQ_UPLOAD), ("put", "https://upload.example/1"),
                                      ("post", API_COMMIT_UPLOAD)])
                    self.assertIn("bcut_upload_failed", events)
                    self.assertNotIn("bcut_upload_part_failed", events)
                else:
                    # Upload session, part PUT and commit all succeeded; the 412 hit task creation.
                    self.assertEqual([call[1] for call in session.calls],
                                     [API_REQ_UPLOAD, "https://upload.example/1", API_COMMIT_UPLOAD, API_CREATE_TASK])
                    self.assertIn("bcut_create_task_unknown", events)
                    self.assertIn("request_stage=create_task", events)
                    self.assertEqual(getattr(raised.exception, "code", None), "ASR_TASK_SUBMISSION_UNKNOWN")
                self.assertNotIn("bcut_poll_restricted", text)


if __name__ == "__main__":
    unittest.main()
