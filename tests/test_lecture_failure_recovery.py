"""Exercise failed generation recovery across the worker, pipeline and publication."""

import base64
import json
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from services import note_service
from services.lecture_manifest_service import complete_attempt, create_attempt, read_manifest
from services.lecture_pipeline import LecturePipeline
from services.lecture_processing_service import KeyedLockRegistry, LectureProcessingService
from services.look_cache_service import LookCacheService
from services.processing_diagnostics import ProcessingFailure
from services.processing_task_service import ProcessingTaskService, ProcessingTaskWorker
from services.storage_service import atomic_write_text, read_json_list


def _recovery_fixture(test):
    """Shared fixture for lecture recovery tests: outputs, notes, cache, tasks, published result."""
    temporary = tempfile.TemporaryDirectory()
    test.addCleanup(temporary.cleanup)
    test.workspace = Path(temporary.name)
    test.outputs = test.workspace / "outputs"
    encoded = lambda text: base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
    test.root = (test.outputs / "users" / "owner" / "look" / "accounts" / encoded("account")
                 / "courses" / encoded("course") / "lectures" / encoded("lecture"))
    test.notes_path = test.workspace / "notes.json"
    test.notes_path.write_text("[]", encoding="utf-8")
    test.source = {key: test.identity[key] for key in ("account_id", "course_id", "lecture_id")}
    test.cache = LookCacheService(test.workspace / "cache")
    test.cache.save_lectures("owner", "account", "course", [{"id": "lecture"}])
    account = SimpleNamespace(_lock=threading.RLock(), get_owned_account=lambda *_args: {"id": "account"})
    stack = ExitStack()
    test.addCleanup(stack.close)
    for name, value in (("services.note_service.DATA_FILE", test.notes_path),
                        ("services.note_service.AUDIO_OUTPUT_FOLDER", test.outputs),
                        ("routes.look_routes.AUDIO_OUTPUT_FOLDER", test.outputs),
                        ("utils.config.DATA_FILE", test.notes_path)):
        stack.enter_context(patch(name, value))
    stack.enter_context(patch("services.look_cache_service.get_look_cache_service", return_value=test.cache))
    stack.enter_context(patch("services.tongji_account_service.get_tongji_account_service", return_value=account))
    stack.enter_context(patch("routes.look_routes.account_output_dir", return_value=test.root))
    test.tasks = ProcessingTaskService(test.workspace / "tasks.json")
    test.processing = LectureProcessingService(KeyedLockRegistry())
    test.published = test._publish_original()


class _RecoveryHelpers:
    identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
    names = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt",
             "transcript_json": "transcript.json", "timeline": "timeline.txt", "notes": "notes.md",
             "analysis": "lecture_analysis.json", "slides_index": "slides/index.json"}

    def _artifacts(self, directory):
        return {key: {"path": name, "bytes": (directory / name).stat().st_size}
                for key, name in self.names.items() if (directory / name).is_file()}

    def _sync_note(self, generation, note_id):
        return note_service.create_or_update_look_note(
            "owner", "course", "lecture", generation, account_id="account", username="owner", note_id=note_id,
        )

    def _find_note(self, note_id):
        return next((note for note in read_json_list(self.notes_path, "notes unavailable")
                     if not note_id or note.get("id") == note_id), None)

    def _publish_original(self):
        attempt = create_attempt(self.root, self.identity)
        generation = self.root / "generations" / attempt["run_id"]
        (generation / "slides").mkdir(parents=True)
        for name, text in (("transcript.txt", "矩阵与线性方程组"),
                           ("transcript.srt", "1\n00:00:00,000 --> 00:00:10,000\n矩阵与线性方程组\n"),
                           ("timeline.txt", "00:00:00-00:00:10：矩阵"),
                           ("notes.md", "# 原成功笔记\n矩阵")):
            (generation / name).write_text(text, encoding="utf-8")
        (generation / "transcript.json").write_text(json.dumps({
            **self.identity, "utterances": [{"start_time": 0, "end_time": 10000, "transcript": "矩阵与线性方程组"}],
        }), encoding="utf-8")
        (generation / "notes_status.json").write_text(json.dumps({"notes_status": "success"}), encoding="utf-8")
        (generation / "lecture_analysis.json").write_text(json.dumps({"status": "success", "notifications": [],
            "class_analysis": {"groups": [{"category": "other", "points": ["矩阵"]}]}}), encoding="utf-8")
        (generation / "slides/index.json").write_text('{"items":[]}', encoding="utf-8")
        (generation / "slides/status.json").write_text('{"status":"skipped_no_slides","count":0}', encoding="utf-8")
        note = self._sync_note(generation, "original-note")
        complete_attempt(self.root, attempt, self._artifacts(generation), note["id"])
        self.cache.update_lecture_note_state("owner", "account", "course", "lecture", note_status="active", note_id=note["id"])
        return generation


class LectureFailureRecoveryTests(_RecoveryHelpers, unittest.TestCase):
    secret = "arbitrary-private-credential-7f24"

    def setUp(self):
        _recovery_fixture(self)

    def _assert_failed_generation_can_retry(self, fault, expected_code, expected_type):
        pending = True
        llm_calls = []
        previous_manifest = read_manifest(self.root, self.identity)
        previous_note = note_service.read_notes()[0]
        previous_files = {str(path.relative_to(self.published)): path.read_bytes()
                          for path in self.published.rglob("*") if path.is_file()}
        real_write_notes = note_service.write_notes

        def generate(**_kwargs):
            nonlocal pending
            llm_calls.append(True)
            if pending and fault == "llm_timeout":
                pending = False
                raise TimeoutError("Authorization: Bearer " + self.secret)
            if pending and fault == "llm_invalid":
                pending = False
                return {"unexpected": self.secret}
            return "# 新成功笔记\n线性方程组与矩阵"

        def write_file(path, text):
            nonlocal pending
            if pending and fault == "notes_write" and Path(path).name == "notes.md":
                pending = False
                raise PermissionError("Cookie: session=" + self.secret)
            return atomic_write_text(path, text)

        def write_note(*args, **kwargs):
            nonlocal pending
            if pending and fault == "note_save":
                pending = False
                raise OSError("api_key=" + self.secret)
            return real_write_notes(*args, **kwargs)

        pipeline = LecturePipeline(
            object(), object(), note_generator=generate,
            class_overview_generator=lambda _notes: {"topics": [{"title": "矩阵", "overview": "矩阵基础概念。"}]},
            lecture_analyzer=lambda *_args: {"local_events": []}, analysis_debug=False,
        )

        def processor(task, report):
            def stage_changed(stage, attempt):
                report({"notes": "generating_notes", "analysis": "analyzing", "note_sync": "saving"}[stage],
                       {"message": "处理课堂"}, run_id=attempt["run_id"])

            def run(directory, checkpoint, stage_reporter):
                return pipeline.process(object(), "course", "lecture", directory, operation="regenerate",
                                        resume_transcript=checkpoint, stage_reporter=stage_reporter)

            manifest, _ = self.processing.process(
                self.root, self.identity, operation="regenerate", retry_run_id=task.get("run_id"),
                pipeline=run, sync_note=self._sync_note, find_note=self._find_note,
                artifact_builder=self._artifacts, on_stage_change=stage_changed,
            )
            return {"run_id": manifest["active_result"]["run_id"], "note_id": manifest["active_result"]["note_id"]}

        task, _ = self.tasks.create_or_get_active("owner", self.source, operation="regenerate")
        worker = ProcessingTaskWorker(self.tasks, processor)
        with patch("services.lecture_pipeline.atomic_write_text", side_effect=write_file), \
             patch("services.note_service.write_notes", side_effect=write_note), \
             self.assertLogs("lecturemate.processing", level="INFO") as logs:
            worker.start()
            try:
                worker.enqueue(task["id"])
                self.assertTrue(worker.join_idle(timeout=3))
                failed = self.tasks.get(task["id"])
                partial = read_manifest(self.root, self.identity)
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["error"]["code"], expected_code)
                self.assertEqual(failed["error"]["stage"], "note_sync" if fault == "note_save" else "notes")
                self.assertEqual(partial["latest_attempt"]["status"], "partial")
                self.assertEqual(partial["active_result"], previous_manifest["active_result"])
                self.assertEqual(note_service.read_notes()[0], previous_note)
                self.assertIn("transcript_txt", partial["latest_attempt"]["artifacts"])
                self.assertEqual(partial["latest_attempt"]["run_id"], failed["run_id"])
                self.assertNotIn(self.secret, json.dumps(failed))

                queued = self.tasks.retry(task["id"], "owner", enqueue=worker.enqueue)
                self.assertEqual((queued["id"], queued["run_id"]), (task["id"], failed["run_id"]))
                self.assertTrue(worker.join_idle(timeout=3))
            finally:
                worker.stop()

        completed = self.tasks.get(task["id"])
        published = read_manifest(self.root, self.identity)
        self.assertEqual((completed["status"], completed["stage"]), ("completed", "completed"))
        self.assertIsNone(completed["error"])
        self.assertEqual(published["latest_attempt"]["status"], "completed")
        self.assertEqual(published["active_result"]["run_id"], failed["run_id"])
        self.assertEqual(published["active_result"]["note_id"], completed["note_id"])
        self.assertIn("新成功笔记", note_service.read_notes()[0]["content"])
        state = self.cache.get_lecture_states("owner", "account", "course")["states"]["lecture"]
        self.assertEqual((state["task_status"], state["is_running"]), ("completed", False))
        self.assertEqual(len(llm_calls), 1 if fault == "note_save" else 2)
        self.assertEqual(previous_files, {str(path.relative_to(self.published)): path.read_bytes()
                                         for path in self.published.rglob("*") if path.is_file()})
        captured = "\n".join(logs.output)
        self.assertIn("Traceback (most recent call last)", captured)
        self.assertIn(expected_type, captured)
        self.assertIn(task["id"], " ".join(str(getattr(record, "task_id", "")) for record in logs.records))
        self.assertNotIn(self.secret, captured)

    def test_llm_request_failure_retries_same_task_and_publishes(self):
        self._assert_failed_generation_can_retry("llm_timeout", "LLM_TIMEOUT", "TimeoutError")

    def test_invalid_llm_response_retries_same_task_and_publishes(self):
        self._assert_failed_generation_can_retry("llm_invalid", "LLM_RESPONSE_INVALID", "ValueError")

    def test_note_file_write_failure_retries_same_task_and_publishes(self):
        self._assert_failed_generation_can_retry("notes_write", "NOTE_WRITE_FAILED", "PermissionError")

    def test_note_store_failure_retries_publication_without_repeating_llm(self):
        self._assert_failed_generation_can_retry("note_save", "NOTE_SAVE_FAILED", "OSError")

    def test_asr_failure_unifies_task_manifest_log_and_cache_without_overwriting_note(self):
        import requests
        from services.bcut_asr_service import BcutASRError
        from routes.look_routes import process_processing_task
        previous = read_manifest(self.root, self.identity)["active_result"]
        original_note = self.notes_path.read_bytes()
        cases = [(requests.ConnectionError("private"), "ASR_CONNECTION_FAILED"),
                 (requests.HTTPError("private"), "ASR_HTTP_FAILED")]
        for status, code in ((401, "ASR_AUTH_FAILED"), (429, "ASR_RATE_LIMITED"), (503, "ASR_HTTP_FAILED")):
            response = requests.Response()
            response.status_code = status
            cases.append((requests.HTTPError("private", response=response), code))
        for cause, code in cases:
            with self.subTest(code=code):
                self.cache.update_lecture_state("owner", "account", "course", "lecture", {
                    "stage": "analysis", "resume_available": True, "analysis_status": "failed",
                    "notifications_error": "old failure"})
                def run(*_args, stage_reporter, **_kwargs):
                    stage_reporter("asr")
                    raise BcutASRError("private") from cause
                manager = SimpleNamespace(call=lambda _user, _account, fn: fn(None))
                with patch("routes.look_routes._lecture_processing", self.processing), \
                     patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
                     patch("routes.look_routes.get_tongji_account_service", return_value=manager), \
                     patch("routes.look_routes.current_look_lecture_access_detail", return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
                     patch("routes.look_routes.look_note_metadata", return_value={}), \
                     patch("routes.look_routes.read_users", return_value=[]), \
                     patch("services.llm_settings_service.get_llm_settings_service", return_value=SimpleNamespace(connection_config=lambda _user: {})), \
                     patch("routes.look_routes.LecturePipeline") as pipeline, \
                     self.assertLogs("lecturemate.processing", level="INFO") as logs:
                    pipeline.return_value.process.side_effect = run
                    task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                    worker = ProcessingTaskWorker(self.tasks, process_processing_task)
                    worker.start()
                    try:
                        worker.enqueue(task["id"])
                        self.assertTrue(worker.join_idle(timeout=3))
                    finally:
                        worker.stop()
                task = self.tasks.get(task["id"])
                manifest = read_manifest(self.root, self.identity)
                states = self.cache.get_lecture_states("owner", "account", "course")["states"]
                self.assertIn("lecture", states, "\n".join(logs.output))
                state = states["lecture"]
                self.assertEqual(task["error"]["code"], code)
                self.assertEqual(manifest["latest_attempt"]["error"]["code"], code)
                self.assertIn("error_code=" + code, "\n".join(logs.output))
                self.assertNotIn("NOTE_WRITE_FAILED", "\n".join(logs.output))
                self.assertEqual((state["task_status"], state["task_stage"], state["stage"]), ("failed", "transcribing", "asr"))
                self.assertEqual(state["task"]["run_id"], manifest["latest_attempt"]["run_id"])
                self.assertFalse(state["resume_available"])
                self.assertTrue(state["retryable"])
                self.assertEqual(state["notifications_error"], "")
                self.assertEqual(manifest["active_result"], previous)
                self.assertEqual(self.notes_path.read_bytes(), original_note)

    def test_ordinary_process_and_task_retry_after_unknown_reprocess_submission_never_resubmit(self):
        import requests
        from routes.look_routes import process_processing_task
        from services.bcut_asr_service import BcutASRClient, BcutTranscriptionService

        class FakeResponse:
            def __init__(self, payload=None, headers=None):
                self.payload = payload or {}
                self.headers = headers or {}

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        class Session:
            def __init__(self):
                self.headers = {}
                self.task_posts = 0
                self.polled_task_ids = []

            def post(self, url, **kwargs):
                if url.endswith("/resource/create"):
                    return FakeResponse({"data": {
                        "in_boss_key": "key", "resource_id": "resource", "upload_id": "upload",
                        "upload_urls": ["https://upload.example/1"], "per_size": 10,
                    }})
                if url.endswith("/resource/create/complete"):
                    return FakeResponse({"data": {"download_url": "https://download.example/audio"}})
                if url.endswith("/task"):
                    self.task_posts += 1
                    if self.task_posts == 1:
                        raise requests.Timeout("submission outcome unknown")
                    return FakeResponse({"data": {"task_id": "task-2"}})
                raise AssertionError("unexpected POST " + url)

            def put(self, url, **kwargs):
                return FakeResponse(headers={"Etag": "etag-1"})

            def get(self, url, **kwargs):
                self.polled_task_ids.append(kwargs.get("params", {}).get("task_id"))
                return FakeResponse({"data": {
                    "state": 4,
                    "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}',
                }})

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

        class NoSlides:
            def download(self, *_args):
                return None

        session, audio = Session(), Audio()
        pipeline = LecturePipeline(
            BcutTranscriptionService(
                audio_service=audio,
                asr_client=BcutASRClient(session=session, poll_interval_seconds=0, poll_limit=1, retry_backoff_seconds=0),
                retries=1, audio_backoff_seconds=0,
            ),
            NoSlides(),
            note_generator=lambda **_kwargs: "# 新笔记\n内容",
            class_overview_generator=lambda _notes: {"topics": [{"title": "内容", "overview": "课堂概览。"}]},
            lecture_analyzer=lambda *_args: {"local_events": []},
            analysis_debug=False, slide_wait_seconds=0.1,
        )
        look = SimpleNamespace(get_replay_resource=lambda *_args: object())
        manager = SimpleNamespace(call=lambda _user, _account, fn: fn(look))
        worker = ProcessingTaskWorker(self.tasks, process_processing_task)
        with patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
             patch("routes.look_routes.get_tongji_account_service", return_value=manager), \
             patch("routes.look_routes.current_look_lecture_access_detail",
                   return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
             patch("routes.look_routes.look_note_metadata", return_value={}), \
             patch("routes.look_routes.read_users", return_value=[]), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("services.look_cache_service.get_look_cache_service", return_value=self.cache), \
             patch("services.llm_settings_service.get_llm_settings_service",
                   return_value=SimpleNamespace(connection_config=lambda _user: {})), \
             patch("routes.look_routes.LecturePipeline", return_value=pipeline):
            worker.start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(task["id"])
                self.assertTrue(worker.join_idle(timeout=5))
                failed = self.tasks.get(task["id"])
                attempt = read_manifest(self.root, self.identity)["latest_attempt"]
                self.assertEqual((failed["status"], failed["error"]["code"]),
                                 ("failed", "ASR_TASK_SUBMISSION_UNKNOWN"))
                self.assertEqual(failed["run_id"], attempt["run_id"])
                self.assertEqual(attempt["operation"], "reprocess")
                self.assertEqual(attempt["recovery"]["submission"], "unknown")
                self.assertEqual((session.task_posts, audio.extractions), (1, 1))

                retried = self.tasks.retry(task["id"], "owner", enqueue=worker.enqueue)
                self.assertEqual(retried["run_id"], attempt["run_id"])
                self.assertTrue(worker.join_idle(timeout=5))
                self.assertEqual(self.tasks.get(task["id"])["status"], "failed")
                self.assertEqual(read_manifest(self.root, self.identity)["latest_attempt"]["run_id"],
                                 attempt["run_id"])
                self.assertEqual((session.task_posts, audio.extractions), (1, 1))

                process_task, _ = self.tasks.create_or_get_active("owner", self.source, operation="process")
                worker.enqueue(process_task["id"])
                self.assertTrue(worker.join_idle(timeout=5))
                process_result = self.tasks.get(process_task["id"])
                current = read_manifest(self.root, self.identity)["latest_attempt"]
                self.assertEqual((process_result["status"], process_result["error"]["code"]),
                                 ("failed", "ASR_TASK_SUBMISSION_UNKNOWN"))
                self.assertEqual((current["run_id"], current["operation"]), (attempt["run_id"], "reprocess"))
                self.assertEqual((session.task_posts, audio.extractions), (1, 1))

                fresh_task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(fresh_task["id"])
                self.assertTrue(worker.join_idle(timeout=5))
            finally:
                worker.stop()
        completed = self.tasks.get(fresh_task["id"])
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(completed["status"], "completed")
        self.assertNotEqual(manifest["latest_attempt"]["run_id"], attempt["run_id"])
        self.assertEqual(manifest["active_result"]["run_id"], manifest["latest_attempt"]["run_id"])
        self.assertEqual((session.task_posts, audio.extractions), (2, 2))
        self.assertEqual(session.polled_task_ids, ["task-2"])
        self.assertIn("新笔记", note_service.read_notes()[0]["content"])

    def test_task_retry_after_equal_size_transcript_corruption_republishes_verified_content(self):
        import hashlib
        from routes.look_routes import process_processing_task
        from services.bcut_asr_service import BcutASRClient, BcutTranscriptionService

        class FakeResponse:
            def __init__(self, payload=None, headers=None):
                self.payload = payload or {}
                self.headers = headers or {}

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        class Session:
            def __init__(self):
                self.headers = {}
                self.task_posts = 0

            def post(self, url, **kwargs):
                if url.endswith("/resource/create"):
                    return FakeResponse({"data": {
                        "in_boss_key": "key", "resource_id": "resource", "upload_id": "upload",
                        "upload_urls": ["https://upload.example/1"], "per_size": 10,
                    }})
                if url.endswith("/resource/create/complete"):
                    return FakeResponse({"data": {"download_url": "https://download.example/audio"}})
                if url.endswith("/task"):
                    self.task_posts += 1
                    return FakeResponse({"data": {"task_id": "task-%d" % self.task_posts}})
                raise AssertionError("unexpected POST " + url)

            def put(self, url, **kwargs):
                return FakeResponse(headers={"Etag": "etag-1"})

            def get(self, url, **kwargs):
                return FakeResponse({"data": {
                    "state": 4,
                    "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}',
                }})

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

        class NoSlides:
            def download(self, *_args):
                return None

        session, audio = Session(), Audio()
        notes_attempts = []

        def generate_notes(**kwargs):
            notes_attempts.append(kwargs["transcript"])
            if len(notes_attempts) == 1:
                raise RuntimeError("model down")
            return "# Note\n" + kwargs["transcript"]

        pipeline = LecturePipeline(
            BcutTranscriptionService(
                audio_service=audio,
                asr_client=BcutASRClient(session=session, poll_interval_seconds=0, poll_limit=1, retry_backoff_seconds=0),
                retries=1, audio_backoff_seconds=0,
            ),
            NoSlides(),
            note_generator=generate_notes,
            class_overview_generator=lambda _notes: {"topics": [{"title": "内容", "overview": "课堂概览。"}]},
            lecture_analyzer=lambda *_args: {"local_events": []},
            analysis_debug=False, slide_wait_seconds=0.1,
        )
        look = SimpleNamespace(get_replay_resource=lambda *_args: object())
        manager = SimpleNamespace(call=lambda _user, _account, fn: fn(look))
        worker = ProcessingTaskWorker(self.tasks, process_processing_task)
        with patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
             patch("routes.look_routes.get_tongji_account_service", return_value=manager), \
             patch("routes.look_routes.current_look_lecture_access_detail",
                   return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
             patch("routes.look_routes.look_note_metadata", return_value={}), \
             patch("routes.look_routes.read_users", return_value=[]), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("services.look_cache_service.get_look_cache_service", return_value=self.cache), \
             patch("services.llm_settings_service.get_llm_settings_service",
                   return_value=SimpleNamespace(connection_config=lambda _user: {})), \
             patch("routes.look_routes.LecturePipeline", return_value=pipeline):
            worker.start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(task["id"])
                self.assertTrue(worker.join_idle(timeout=5))
                failed = self.tasks.get(task["id"])
                attempt = read_manifest(self.root, self.identity)["latest_attempt"]
                self.assertEqual((failed["status"], failed["error"]["code"]), ("failed", "LLM_PROCESSING_FAILED"))
                self.assertEqual((attempt["run_id"], attempt["status"], attempt["operation"]),
                                 (failed["run_id"], "partial", "reprocess"))
                stage = self.root / ".staging" / attempt["run_id"]
                recovery = json.loads((stage / "recovery.json").read_text(encoding="utf-8"))
                self.assertEqual(recovery["transcript"]["transcript_txt"]["sha256"],
                                 hashlib.sha256((stage / "transcript.txt").read_bytes()).hexdigest())
                original = (stage / "transcript.txt").read_bytes()
                corrupted = "XXXXXXXXXXXX\n".encode("utf-8")
                self.assertEqual(len(corrupted), len(original))
                (stage / "transcript.txt").write_bytes(corrupted)
                self.assertEqual((session.task_posts, audio.extractions), (1, 1))

                retried = self.tasks.retry(task["id"], "owner", enqueue=worker.enqueue)
                self.assertEqual(retried["run_id"], attempt["run_id"])
                self.assertTrue(worker.join_idle(timeout=5))
            finally:
                worker.stop()
        completed = self.tasks.get(task["id"])
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(manifest["latest_attempt"]["status"], "completed")
        self.assertEqual(manifest["active_result"]["run_id"], attempt["run_id"])
        self.assertEqual((session.task_posts, audio.extractions), (2, 2))
        self.assertEqual(notes_attempts, ["课堂内容", "课堂内容"])
        generation = self.root / "generations" / attempt["run_id"]
        self.assertEqual((generation / "transcript.txt").read_text(encoding="utf-8"), "课堂内容\n")
        timeline = (generation / "timeline.txt").read_text(encoding="utf-8")
        self.assertIn("课堂内容", timeline)
        self.assertNotIn("XXXXXXXXXXXX", timeline)
        content = note_service.read_notes()[0]["content"]
        self.assertIn("课堂内容", content)
        self.assertNotIn("XXXXXXXXXXXX", content)

    def _run_note_sync_failure_retry(self, corrupt, retry):
        """Fail note_sync once, corrupt the promoted generation, then run retry(worker, task, attempt, generation)."""
        from routes.look_routes import process_processing_task
        from services.bcut_asr_service import BcutASRClient, BcutTranscriptionService

        class FakeResponse:
            def __init__(self, payload=None, headers=None):
                self.payload = payload or {}
                self.headers = headers or {}

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        class Session:
            def __init__(self):
                self.headers = {}
                self.task_posts = 0

            def post(self, url, **kwargs):
                if url.endswith("/resource/create"):
                    return FakeResponse({"data": {
                        "in_boss_key": "key", "resource_id": "resource", "upload_id": "upload",
                        "upload_urls": ["https://upload.example/1"], "per_size": 10,
                    }})
                if url.endswith("/resource/create/complete"):
                    return FakeResponse({"data": {"download_url": "https://download.example/audio"}})
                if url.endswith("/task"):
                    self.task_posts += 1
                    return FakeResponse({"data": {"task_id": "task-%d" % self.task_posts}})
                raise AssertionError("unexpected POST " + url)

            def put(self, url, **kwargs):
                return FakeResponse(headers={"Etag": "etag-1"})

            def get(self, url, **kwargs):
                return FakeResponse({"data": {
                    "state": 4,
                    "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}',
                }})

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

        class NoSlides:
            def download(self, *_args):
                return None

        session, audio = Session(), Audio()
        notes_attempts = []
        real_write_notes = note_service.write_notes
        note_failures = []

        def generate_notes(**kwargs):
            notes_attempts.append(kwargs["transcript"])
            return "# Note\n" + kwargs["transcript"]

        def write_notes(*args, **kwargs):
            if not note_failures:
                note_failures.append(True)
                raise OSError("note store unavailable")
            return real_write_notes(*args, **kwargs)

        pipeline = LecturePipeline(
            BcutTranscriptionService(
                audio_service=audio,
                asr_client=BcutASRClient(session=session, poll_interval_seconds=0, poll_limit=1, retry_backoff_seconds=0),
                retries=1, audio_backoff_seconds=0,
            ),
            NoSlides(),
            note_generator=generate_notes,
            class_overview_generator=lambda _notes: {"topics": [{"title": "内容", "overview": "课堂概览。"}]},
            lecture_analyzer=lambda *_args: {"local_events": []},
            analysis_debug=False, slide_wait_seconds=0.1,
        )
        look = SimpleNamespace(get_replay_resource=lambda *_args: object())
        manager = SimpleNamespace(call=lambda _user, _account, fn: fn(look))
        worker = ProcessingTaskWorker(self.tasks, process_processing_task)
        previous_manifest = read_manifest(self.root, self.identity)
        previous_note = note_service.read_notes()[0]
        previous_summaries = note_service.read_note_summaries()
        with patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
             patch("routes.look_routes.get_tongji_account_service", return_value=manager), \
             patch("routes.look_routes.current_look_lecture_access_detail",
                   return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
             patch("routes.look_routes.look_note_metadata", return_value={}), \
             patch("routes.look_routes.read_users", return_value=[]), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("services.look_cache_service.get_look_cache_service", return_value=self.cache), \
             patch("services.llm_settings_service.get_llm_settings_service",
                   return_value=SimpleNamespace(connection_config=lambda _user: {})), \
             patch("routes.look_routes.LecturePipeline", return_value=pipeline), \
             patch("services.note_service.write_notes", side_effect=write_notes):
            worker.start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(task["id"])
                self.assertTrue(worker.join_idle(timeout=5))
                failed = self.tasks.get(task["id"])
                attempt = read_manifest(self.root, self.identity)["latest_attempt"]
                self.assertEqual((failed["status"], failed["error"]["code"]), ("failed", "NOTE_SAVE_FAILED"))
                self.assertEqual((attempt["status"], attempt["stage"]), ("partial", "note_sync"))
                generation = self.root / "generations" / attempt["run_id"]
                self.assertTrue(generation.is_dir())
                self.assertEqual((session.task_posts, audio.extractions), (1, 1))
                self.assertEqual(note_service.read_notes()[0], previous_note)
                self.assertIn("transcript", attempt["recovery"])
                corrupt(generation)
                retry(worker, task, attempt, generation)
            finally:
                worker.stop()
        return SimpleNamespace(
            generation=generation, attempt=attempt, task=task, session=session, audio=audio,
            notes_attempts=notes_attempts, previous_manifest=previous_manifest,
            previous_note=previous_note, previous_summaries=previous_summaries,
        )

    def _assert_note_sync_retry_rejects_damaged_generation(self, corrupt, after_rejected_retry=None):
        def retry(worker, task, attempt, generation):
            for _ in range(2):
                retried = self.tasks.retry(task["id"], "owner", enqueue=worker.enqueue)
                self.assertEqual(retried["run_id"], attempt["run_id"])
                self.assertTrue(worker.join_idle(timeout=5))
                current = self.tasks.get(task["id"])
                self.assertEqual((current["status"], current["error"]["code"]),
                                 ("failed", "GENERATION_ARTIFACTS_DAMAGED"))
            if after_rejected_retry:
                after_rejected_retry(generation, attempt, worker, task)

        state = self._run_note_sync_failure_retry(corrupt, retry)
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["active_result"], state.previous_manifest["active_result"])
        self.assertEqual((manifest["latest_attempt"]["status"], manifest["latest_attempt"]["stage"]),
                         ("partial", "note_sync"))
        self.assertEqual(manifest["latest_attempt"]["error"]["code"], "GENERATION_ARTIFACTS_DAMAGED")
        self.assertEqual((state.session.task_posts, state.audio.extractions), (1, 1))
        self.assertEqual(state.notes_attempts, ["课堂内容"])
        self.assertFalse((self.root / ".staging" / state.attempt["run_id"]).exists())
        self.assertEqual(note_service.read_notes()[0], state.previous_note)
        self.assertEqual(note_service.read_note_summaries(), state.previous_summaries)
        return state.generation

    def test_task_retry_after_note_sync_failure_rejects_damaged_promoted_generation(self):
        corrupted = "XXXXXXXXXXXX\n".encode("utf-8")

        def corrupt(generation):
            original = (generation / "transcript.txt").read_bytes()
            self.assertEqual(len(corrupted), len(original))
            (generation / "transcript.txt").write_bytes(corrupted)

        def remove_recovery(generation, _attempt, worker, task):
            # Losing the private recovery record must not fall back to a
            # path/size check while the manifest keeps the run's digest.
            (generation / "recovery.json").unlink()
            self.tasks.retry(task["id"], "owner", enqueue=worker.enqueue)
            self.assertTrue(worker.join_idle(timeout=5))
            current = self.tasks.get(task["id"])
            self.assertEqual((current["status"], current["error"]["code"]),
                             ("failed", "GENERATION_ARTIFACTS_DAMAGED"))

        generation = self._assert_note_sync_retry_rejects_damaged_generation(
            corrupt, after_rejected_retry=remove_recovery,
        )
        self.assertEqual((generation / "transcript.txt").read_bytes(), corrupted)
        self.assertNotIn("XXXXXXXXXXXX", note_service.read_notes()[0]["content"])

    def test_task_retry_after_note_sync_failure_rejects_damaged_notes_and_analysis(self):
        def replace_same_size(generation, name, data):
            path = generation / name
            self.assertEqual(len(data), len(path.read_bytes()))
            path.write_bytes(data)

        def invalid_json(generation):
            original = (generation / "lecture_analysis.json").read_bytes()
            replace_same_size(generation, "lecture_analysis.json", b"X" * len(original))

        def invalid_utf8(generation):
            original = (generation / "lecture_analysis.json").read_bytes()
            replace_same_size(generation, "lecture_analysis.json", b"\xff" * len(original))

        def non_object(generation):
            size = (generation / "lecture_analysis.json").stat().st_size
            replace_same_size(generation, "lecture_analysis.json", b"[]" + b" " * (size - 2))

        def invalid_contract(generation):
            size = (generation / "lecture_analysis.json").stat().st_size
            payload = b'{"status": "success"}'
            replace_same_size(generation, "lecture_analysis.json", payload + b" " * (size - len(payload)))

        def invalid_status_type(generation):
            path = generation / "lecture_analysis.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["status"] = []
            data = json.dumps(payload).encode("utf-8")
            size = path.stat().st_size
            self.assertLessEqual(len(data), size)
            replace_same_size(generation, "lecture_analysis.json", data + b" " * (size - len(data)))

        def blank_notes(generation):
            size = (generation / "notes.md").stat().st_size
            replace_same_size(generation, "notes.md", b" " * size)

        def invalid_notes_utf8(generation):
            size = (generation / "notes.md").stat().st_size
            replace_same_size(generation, "notes.md", b"\xff" * size)

        for case, corrupt in (
            ("analysis_json", invalid_json),
            ("analysis_utf8", invalid_utf8),
            ("analysis_non_object", non_object),
            ("analysis_contract", invalid_contract),
            ("analysis_status_type", invalid_status_type),
            ("blank_notes", blank_notes),
            ("notes_utf8", invalid_notes_utf8),
        ):
            with self.subTest(case=case):
                self._assert_note_sync_retry_rejects_damaged_generation(corrupt)

    def test_damaged_analysis_status_keeps_lecture_state_readable_and_reprocess_enqueueable(self):
        from routes.look_routes import enqueue_lecture_processing_task, lecture_result_payload_for_output

        def corrupt(generation):
            path = generation / "lecture_analysis.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["status"] = []
            data = json.dumps(payload).encode("utf-8")
            size = path.stat().st_size
            self.assertLessEqual(len(data), size)
            path.write_bytes(data + b" " * (size - len(data)))

        def retry(worker, task, attempt, generation):
            for _ in range(2):
                retried = self.tasks.retry(task["id"], "owner", enqueue=worker.enqueue)
                self.assertEqual(retried["run_id"], attempt["run_id"])
                self.assertTrue(worker.join_idle(timeout=5))
                current = self.tasks.get(task["id"])
                self.assertEqual((current["status"], current["error"]["code"]),
                                 ("failed", "GENERATION_ARTIFACTS_DAMAGED"))

        state = self._run_note_sync_failure_retry(corrupt, retry)
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["active_result"], state.previous_manifest["active_result"])
        self.assertEqual(note_service.read_notes()[0], state.previous_note)
        payload = lecture_result_payload_for_output(self.root, "owner", "course", "lecture", "account")
        self.assertEqual(payload["status"], "partial")
        self.assertTrue(payload["retryable"])
        self.assertEqual(payload["notes_status"], "success")
        self.assertEqual(payload["analysis_status"], "not_started")
        self.assertEqual((payload["overview_status"], payload["notifications_status"]), ("success", "success"))
        queued = []
        with patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
             patch("routes.look_routes.enqueue_processing_task", side_effect=queued.append):
            new_task, result = enqueue_lecture_processing_task(
                "owner", "account", "course", "lecture", operation="reprocess",
            )
        self.assertIsNone(result)
        self.assertEqual(new_task["operation"], "reprocess")
        self.assertEqual(queued, [new_task["id"]])
        self.assertEqual(self.tasks.get(new_task["id"])["status"], "queued")

    def _assert_damaged_branch_status_publishes_consistently(self, field):
        from routes.look_routes import lecture_result_payload_for_output

        def corrupt(generation):
            path = generation / "lecture_analysis.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn(payload.get(field), (None, "success"))
            payload[field] = []
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            size = path.stat().st_size
            self.assertLessEqual(len(data), size)
            path.write_bytes(data + b" " * (size - len(data)))

        def retry(worker, task, attempt, generation):
            retried = self.tasks.retry(task["id"], "owner", enqueue=worker.enqueue)
            self.assertEqual(retried["run_id"], attempt["run_id"])
            self.assertTrue(worker.join_idle(timeout=5))

        state = self._run_note_sync_failure_retry(corrupt, retry)
        completed = self.tasks.get(state.task["id"])
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual((completed["status"], completed["error"]), ("completed", None))
        self.assertEqual(manifest["latest_attempt"]["status"], "completed")
        self.assertEqual(manifest["active_result"]["run_id"], state.attempt["run_id"])
        self.assertEqual(completed["run_id"], state.attempt["run_id"])
        payload = lecture_result_payload_for_output(self.root, "owner", "course", "lecture", "account")
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["analysis_status"], "success")
        self.assertEqual(payload[field], "not_started")
        intact = "notifications_status" if field == "overview_status" else "overview_status"
        self.assertEqual(payload[intact], "success")
        self.assertEqual((payload["overview_error"], payload["notifications_error"]), ("", ""))
        self.assertEqual((state.session.task_posts, state.audio.extractions), (1, 1))
        self.assertEqual(state.notes_attempts, ["课堂内容"])
        self.assertIn("课堂内容", note_service.read_notes()[0]["content"])

    def test_damaged_overview_status_publishes_and_reports_completed_task(self):
        self._assert_damaged_branch_status_publishes_consistently("overview_status")

    def test_damaged_notifications_status_publishes_and_reports_completed_task(self):
        self._assert_damaged_branch_status_publishes_consistently("notifications_status")

    def test_task_retry_after_cross_operation_partial_reuses_run_and_keeps_published_note(self):
        import requests
        from routes.look_routes import process_processing_task
        from services.bcut_asr_service import BcutASRClient, BcutTranscriptionService

        class FakeResponse:
            def __init__(self, payload=None, headers=None):
                self.payload = payload or {}
                self.headers = headers or {}

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        class Session:
            def __init__(self):
                self.headers = {}
                self.task_posts = 0
                self.fail_poll = True
                self.polled = []

            def post(self, url, **kwargs):
                if url.endswith("/resource/create"):
                    return FakeResponse({"data": {
                        "in_boss_key": "key", "resource_id": "resource", "upload_id": "upload",
                        "upload_urls": ["https://upload.example/1"], "per_size": 10,
                    }})
                if url.endswith("/resource/create/complete"):
                    return FakeResponse({"data": {"download_url": "https://download.example/audio"}})
                if url.endswith("/task"):
                    self.task_posts += 1
                    return FakeResponse({"data": {"task_id": "task-1"}})
                raise AssertionError("unexpected POST " + url)

            def put(self, url, **kwargs):
                return FakeResponse(headers={"Etag": "etag-1"})

            def get(self, url, **kwargs):
                self.polled.append(kwargs.get("params", {}).get("task_id"))
                if self.fail_poll:
                    raise requests.ConnectionError("poll network failure")
                return FakeResponse({"data": {
                    "state": 4,
                    "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}',
                }})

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

        class NoSlides:
            def download(self, *_args):
                return None

        session, audio = Session(), Audio()
        notes_attempts = []

        def generate_notes(**kwargs):
            notes_attempts.append(kwargs["transcript"])
            if len(notes_attempts) == 1:
                raise RuntimeError("model down")
            return "# 新笔记\n内容"

        pipeline = LecturePipeline(
            BcutTranscriptionService(
                audio_service=audio,
                asr_client=BcutASRClient(session=session, poll_interval_seconds=0, poll_limit=1, retry_backoff_seconds=0),
                retries=1, audio_backoff_seconds=0,
            ),
            NoSlides(),
            note_generator=generate_notes,
            class_overview_generator=lambda _notes: {"topics": [{"title": "内容", "overview": "课堂概览。"}]},
            lecture_analyzer=lambda *_args: {"local_events": []},
            analysis_debug=False, slide_wait_seconds=0.1,
        )
        look = SimpleNamespace(get_replay_resource=lambda *_args: object())
        manager = SimpleNamespace(call=lambda _user, _account, fn: fn(look))
        worker = ProcessingTaskWorker(self.tasks, process_processing_task)
        with patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
             patch("routes.look_routes.get_tongji_account_service", return_value=manager), \
             patch("routes.look_routes.current_look_lecture_access_detail",
                   return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
             patch("routes.look_routes.look_note_metadata", return_value={}), \
             patch("routes.look_routes.read_users", return_value=[]), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("services.look_cache_service.get_look_cache_service", return_value=self.cache), \
             patch("services.llm_settings_service.get_llm_settings_service",
                   return_value=SimpleNamespace(connection_config=lambda _user: {})), \
             patch("routes.look_routes.LecturePipeline", return_value=pipeline):
            worker.start()
            try:
                reprocess_task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(reprocess_task["id"])
                self.assertTrue(worker.join_idle(timeout=5))
                failed = self.tasks.get(reprocess_task["id"])
                attempt = read_manifest(self.root, self.identity)["latest_attempt"]
                self.assertEqual((failed["status"], failed["error"]["code"]), ("failed", "ASR_CONNECTION_FAILED"))
                self.assertEqual((attempt["run_id"], attempt["status"], attempt["operation"]),
                                 (failed["run_id"], "failed", "reprocess"))
                self.assertEqual(attempt["recovery"]["remote_task"]["task_id"], "task-1")
                self.assertEqual((session.task_posts, audio.extractions), (1, 1))

                session.fail_poll = False
                process_task, _ = self.tasks.create_or_get_active("owner", self.source, operation="process")
                worker.enqueue(process_task["id"])
                self.assertTrue(worker.join_idle(timeout=5))
                partial_task = self.tasks.get(process_task["id"])
                partial = read_manifest(self.root, self.identity)["latest_attempt"]
                self.assertEqual((partial_task["status"], partial_task["error"]["code"]),
                                 ("failed", "LLM_PROCESSING_FAILED"))
                self.assertEqual((partial_task["run_id"], partial["run_id"], partial["status"], partial["operation"]),
                                 (attempt["run_id"], attempt["run_id"], "partial", "reprocess"))
                published_before = note_service.read_notes()
                self.assertEqual(len(published_before), 1)
                self.assertIn("原成功笔记", published_before[0]["content"])
                self.assertNotIn("课堂内容", published_before[0]["content"])

                retried = self.tasks.retry(process_task["id"], "owner", enqueue=worker.enqueue)
                self.assertEqual(retried["run_id"], attempt["run_id"])
                self.assertTrue(worker.join_idle(timeout=5))
            finally:
                worker.stop()
        completed = self.tasks.get(process_task["id"])
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual((completed["status"], completed["run_id"]), ("completed", attempt["run_id"]))
        self.assertEqual(manifest["latest_attempt"]["status"], "completed")
        self.assertEqual(manifest["active_result"]["run_id"], attempt["run_id"])
        self.assertEqual((session.task_posts, audio.extractions), (1, 1))
        self.assertEqual(session.polled, ["task-1", "task-1"])
        self.assertEqual(notes_attempts, ["课堂内容", "课堂内容"])
        published = note_service.read_notes()
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["id"], "original-note")
        self.assertIn("新笔记", published[0]["content"])

    def test_admission_failure_reports_its_own_code(self):
        from routes.look_routes import process_processing_task
        from services.lecture_processing_admission import LectureAdmissionError
        from services.look_service import LookAuthError, LookError
        from services.tongji_account_service import NoBoundAccountError
        cases = [
            (LectureAdmissionError("回放尚不可用", "LECTURE_REPLAY_UNAVAILABLE"), "LECTURE_REPLAY_UNAVAILABLE", "回放尚不可用"),
            (LookAuthError("look session expired"), "LOOK_AUTH_REQUIRED", "同济 Look 登录已失效，请重新登录后重试。"),
            (NoBoundAccountError(), "no_bound_account", "尚未绑定同济账号，请先前往同济账号管理"),
            (LookError("look session expired"), "LOOK_REQUEST_FAILED", "无法核对 Look 课次，请稍后重试。"),
        ]
        for cause, code, message in cases:
            with self.subTest(code=code):
                manager = SimpleNamespace(call=lambda _user, _account, fn: fn(None))
                with patch("services.lecture_processing_admission.require_processing_access", side_effect=cause), \
                     patch("routes.look_routes._lecture_processing", self.processing), \
                     patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
                     patch("routes.look_routes.get_tongji_account_service", return_value=manager), \
                     patch("routes.look_routes.look_note_metadata", return_value={}), \
                     patch("routes.look_routes.read_users", return_value=[]), \
                     patch("routes.look_routes.LecturePipeline"):
                    task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                    worker = ProcessingTaskWorker(self.tasks, process_processing_task)
                    worker.start()
                    try:
                        worker.enqueue(task["id"])
                        self.assertTrue(worker.join_idle(timeout=3))
                    finally:
                        worker.stop()
                task = self.tasks.get(task["id"])
                self.assertEqual(task["error"]["code"], code)
                self.assertEqual(task["error"]["message"], message)

    def test_late_old_task_transition_does_not_replace_new_run_cache(self):
        from services.lecture_manifest_service import update_attempt
        old, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
        self.tasks.transition(old["id"], "running", stage="analyzing", run_id="old-run")
        self.tasks.transition(old["id"], "failed", stage="analyzing")
        new, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
        attempt = create_attempt(self.root, self.identity, operation="reprocess")
        update_attempt(self.root, self.identity, attempt, stage="asr")
        self.tasks.transition(new["id"], "running", stage="transcribing", run_id=attempt["run_id"])
        before = self.cache.get_lecture_states("owner", "account", "course")["states"]["lecture"]
        self.tasks.transition(old["id"], "failed", stage="analyzing")
        self.assertEqual(self.cache.get_lecture_states("owner", "account", "course")["states"]["lecture"], before)

    def test_terminal_cache_refresh_retries_a_concurrent_revision_change(self):
        from services.lecture_manifest_service import update_attempt
        task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
        attempt = create_attempt(self.root, self.identity, operation="reprocess")
        update_attempt(self.root, self.identity, attempt, status="failed", stage="asr")
        self.tasks.transition(task["id"], "running", stage="transcribing", run_id=attempt["run_id"])
        write = self.cache.update_lecture_state
        pending = True
        def concurrent_update(*args, **kwargs):
            nonlocal pending
            if pending:
                pending = False
                write(*args[:4], {"note_status": "active", "note_regenerate_available": True})
            return write(*args, **kwargs)
        with patch.object(self.cache, "update_lecture_state", side_effect=concurrent_update):
            self.tasks.transition(task["id"], "failed", stage="transcribing")
        state = self.cache.get_lecture_states("owner", "account", "course")["states"]["lecture"]
        self.assertEqual(state["task_status"], "failed")
        self.assertFalse(state["is_running"])

    def test_projection_read_from_a_different_run_is_not_merged_with_old_task(self):
        from services.lecture_manifest_service import update_attempt
        task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
        attempt = create_attempt(self.root, self.identity, operation="reprocess")
        update_attempt(self.root, self.identity, attempt, status="failed", stage="asr")
        self.tasks.transition(task["id"], "running", stage="transcribing", run_id=attempt["run_id"])
        with patch("routes.look_routes.lecture_result_payload_for_output", return_value={
            "latest_attempt": {"run_id": "new-run"}, "stage": "analysis", "resume_available": True}):
            self.tasks.transition(task["id"], "failed", stage="transcribing")
        state = self.cache.get_lecture_states("owner", "account", "course")["states"]["lecture"]
        self.assertEqual(state["stage"], "asr")
        self.assertFalse(state["resume_available"])


class AccessRestrictedDeferralTests(_RecoveryHelpers, unittest.TestCase):
    """HTTP 412 on the Bcut result query of the existing remote task."""

    def setUp(self):
        _recovery_fixture(self)

    def _build(self, restricted_responses=1, *, script=None, poll_limit=1, poll_interval_seconds=0):
        """Build a Look worker whose Bcut session returns 412 then succeeds."""
        import requests
        from routes.look_routes import process_processing_task
        from services.bcut_asr_service import BcutASRClient, BcutTranscriptionService

        class FakeResponse:
            def __init__(self, payload=None, headers=None):
                self.payload = payload or {}
                self.headers = headers or {}

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        class Session:
            def __init__(self, restrictions):
                self.headers = {}
                self.restrictions = restrictions
                self.script = list(script) if script is not None else None
                self.task_posts = 0
                self.polls = []
                self.uploads = 0

            def post(self, url, **kwargs):
                if url.endswith("/resource/create"):
                    return FakeResponse({"data": {"in_boss_key": "key", "resource_id": "resource", "upload_id": "upload",
                                                  "upload_urls": ["https://upload.example/1"], "per_size": 10}})
                if url.endswith("/resource/create/complete"):
                    return FakeResponse({"data": {"download_url": "https://download.example/audio"}})
                if url.endswith("/task"):
                    self.task_posts += 1
                    return FakeResponse({"data": {"task_id": "task-2"}})
                raise AssertionError("unexpected POST " + url)

            def put(self, url, **kwargs):
                self.uploads += 1
                return FakeResponse(headers={"Etag": "etag-1"})

            def get(self, url, **kwargs):
                self.polls.append(kwargs.get("params", {}).get("task_id"))
                if self.script is not None:
                    action = self.script.pop(0) if self.script else "pending"
                    if action == "412":
                        response = requests.Response()
                        response.status_code = 412
                        raise requests.HTTPError("private", response=response)
                    if action == "pending":
                        return FakeResponse({"data": {"state": 1}})
                    return FakeResponse({"data": {"state": 4,
                        "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}'}})
                if len(self.polls) <= self.restrictions:
                    response = requests.Response()
                    response.status_code = 412
                    raise requests.HTTPError("private", response=response)
                return FakeResponse({"data": {"state": 4,
                    "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}'}})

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

        class NoSlides:
            def download(self, *_args):
                return None

        session, audio = Session(restricted_responses), Audio()
        pipeline = LecturePipeline(
            BcutTranscriptionService(
                audio_service=audio,
                asr_client=BcutASRClient(session=session, poll_interval_seconds=poll_interval_seconds,
                                         poll_limit=poll_limit, retry_backoff_seconds=0),
                retries=1, audio_backoff_seconds=0,
            ),
            NoSlides(), note_generator=lambda **_kwargs: "# 新笔记\n内容",
            class_overview_generator=lambda _notes: {"topics": [{"title": "内容", "overview": "课堂概览。"}]},
            lecture_analyzer=lambda *_args: {"local_events": []},
            analysis_debug=False, slide_wait_seconds=0.1,
        )
        replay = {"fetches": 0}

        def get_replay_resource(_course, _lecture):
            replay["fetches"] += 1
            return object()

        look = SimpleNamespace(get_replay_resource=get_replay_resource)
        manager = SimpleNamespace(call=lambda _user, _account, fn: fn(look))
        worker = ProcessingTaskWorker(self.tasks, process_processing_task)
        # Replay fetch, audio extraction, upload and remote task creation counts
        # are shared by every attempt of this worker (including a restarted one).
        stats = {"replay_fetches": lambda: replay["fetches"],
                 "extractions": lambda: audio.extractions,
                 "uploads": lambda: session.uploads,
                 "task_posts": lambda: session.task_posts}
        return session, audio, pipeline, manager, worker, stats

    def _patches(self, manager, pipeline):
        from contextlib import ExitStack
        stack = ExitStack()
        stack.enter_context(patch("routes.look_routes._lecture_processing", self.processing))
        stack.enter_context(patch("routes.look_routes.get_processing_task_service", return_value=self.tasks))
        stack.enter_context(patch("routes.look_routes.get_tongji_account_service", return_value=manager))
        stack.enter_context(patch("routes.look_routes.current_look_lecture_access_detail",
                                  return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")))
        stack.enter_context(patch("routes.look_routes.look_note_metadata", return_value={}))
        stack.enter_context(patch("routes.look_routes.read_users", return_value=[]))
        stack.enter_context(patch("routes.look_routes.get_look_cache_service", return_value=self.cache))
        stack.enter_context(patch("services.look_cache_service.get_look_cache_service", return_value=self.cache))
        stack.enter_context(patch("services.llm_settings_service.get_llm_settings_service",
                                  return_value=SimpleNamespace(connection_config=lambda _user: {})))
        stack.enter_context(patch("routes.look_routes.LecturePipeline", return_value=pipeline))
        return stack

    def _fake_clock_worker(self, manager, pipeline, clock, tasks=None):
        """Worker driven by a fake clock so its own loop claims due deferred tasks.

        Only the worker's clock and ``time.sleep`` (the loop's bounded wait)
        are virtual; ``time.time`` stays real for wall-clock bookkeeping in
        the task service. ``clock["now"]`` only moves forward, the same as
        real time, and the fake sleep never exceeds the real wait so the test
        never blocks.
        """
        import time as _time
        from routes.look_routes import process_processing_task

        real_sleep = _time.sleep

        def sleep(seconds):
            step = min(max(0.0, float(seconds)), 0.01)
            clock["now"] += max(0.0, float(seconds))
            real_sleep(step)

        worker = ProcessingTaskWorker(tasks if tasks is not None else self.tasks, process_processing_task, clock=lambda: clock["now"])
        return worker, sleep

    def _wait_for(self, predicate, timeout=10.0):
        import time as _time
        deadline = _time.monotonic() + timeout
        while _time.monotonic() < deadline:
            if predicate():
                return True
            _time.sleep(0.01)

    def test_412_then_success_resumes_same_task_without_reupload(self):
        # poll_limit=2 leaves one query for the resumed attempt after the 412
        # query: cumulative query counts span the deferral.
        session, audio, pipeline, manager, _, stats = self._build(restricted_responses=1, poll_limit=2)
        previous_manifest = read_manifest(self.root, self.identity)
        original_note = self.notes_path.read_bytes()
        clock = {"now": 100_000.0}
        worker, sleep = self._fake_clock_worker(manager, pipeline, clock)
        with self._patches(manager, pipeline), patch("services.processing_task_service.time.sleep", side_effect=sleep):
            worker.start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(task["id"])
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("status") == "waiting_retry"))
                parked = self.tasks.get(task["id"])
                # The deferral anchors next_at on real wall time: move the fake
                # clock to that same instant before it is advanced further.
                clock["now"] = float(parked["waiting_retry"]["requested_at"])
                self.assertEqual(parked["waiting_retry"]["remote_task_id"], "task-2")
                self.assertEqual(parked["waiting_retry"]["retry_count"], 1)
                self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
                # The published result and note are untouched while waiting.
                self.assertEqual(read_manifest(self.root, self.identity)["active_result"],
                                 previous_manifest["active_result"])
                self.assertEqual(self.notes_path.read_bytes(), original_note)
                # Not yet due: the worker's own loop must not resume it early.
                self.assertFalse(self._wait_for(lambda: self.tasks.get(task["id"])["status"] != "waiting_retry", timeout=0.2))
                # The due time is reached on the fake clock: the worker itself
                # claims the deferred task and finishes it.
                clock["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: self.tasks.get(task["id"])["status"] == "completed"))
            finally:
                worker.stop()
        finished = self.tasks.get(task["id"])
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["id"], task["id"])
        self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
        self.assertTrue(all(task_id == "task-2" for task_id in session.polls))
        self.assertEqual(len(session.polls), 2)
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], finished["run_id"])
        self.assertIn("新笔记", note_service.read_notes()[0]["content"])

    def test_412_deferred_reuses_slides_and_worker_claims_due_task(self):
        """Worker loop with a fake clock: the same run's slide branch starts once and is reused on resume."""
        import threading
        from routes import look_routes
        from services.lecture_manifest_service import staging_dir
        from services.processing_task_service import ACTIVE_TASK_STATUSES

        session, audio, pipeline, manager, _, stats = self._build(script=["412", "412", "success"], poll_limit=3)
        slide_started, slide_release, other_done = (threading.Event() for _ in range(3))
        slide_calls = []

        class GatedSlides:
            def download(self, _look, _course, _lecture, output_dir):
                slide_calls.append(str(output_dir))
                slide_started.set()
                slide_release.wait(5.0)
                target = Path(output_dir)
                target.mkdir(parents=True, exist_ok=True)
                (target / "slide.jpg").write_bytes(b"slide")
                index = target / "index.json"
                index.write_text('{"items": [{"filename": "slide.jpg"}]}', encoding="utf-8")
                return index

        pipeline.slide_service = GatedSlides()
        previous_manifest = read_manifest(self.root, self.identity)
        original_note = self.notes_path.read_bytes()
        import time as _time
        clock = {"now": _time.time()}
        worker, sleep = self._fake_clock_worker(manager, pipeline, clock)
        real_processor = worker.processor
        seen = {"task": [], "run_ids": [], "other": None, "order": []}

        def processor(task, report):
            seen["task"].append(task["id"])
            seen["order"].append(task["source"].get("lecture_id"))
            if task["source"].get("lecture_id") == "lecture-2":
                seen["other"] = task["id"]
                other_done.set()
                return {"run_id": "other-run", "note_id": "other-note"}
            seen["run_ids"].append(task.get("run_id"))
            return real_processor(task, report)

        worker.processor = processor
        with self._patches(manager, pipeline), patch("services.processing_task_service.time.sleep", side_effect=sleep):
            worker.start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                other, _ = self.tasks.create_or_get_active("owner", {**self.source, "lecture_id": "lecture-2"})
                worker.enqueue(task["id"])
                self.assertTrue(slide_started.wait(2.0))
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("status") == "waiting_retry"))
                parked = self.tasks.get(task["id"])
                waiting = parked["waiting_retry"]
                clock["now"] = float(waiting["requested_at"])
                self.assertEqual((waiting["remote_task_id"], waiting["retry_count"]), ("task-2", 1))
                self.assertEqual(waiting["stage"], "transcribing")
                self.assertEqual(waiting["next_at"], clock["now"] + 10.0)
                run_id = parked["run_id"]
                self.assertEqual(parked["progress"]["message"], "等待转写服务恢复")
                self.assertEqual(parked["progress"]["detail"], "进度已保存，无需重新上传音频")
                self.assertEqual(read_manifest(self.root, self.identity)["latest_attempt"]["run_id"], run_id)
                # Waiting is an active state: a repeated click returns the same
                # task and never starts another remote job.
                again, created = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                self.assertFalse(created)
                self.assertEqual(again["id"], task["id"])
                self.assertIn("waiting_retry", ACTIVE_TASK_STATUSES)
                # Suspended, not cancelled: the slide branch keeps running in its
                # private work directory and nothing is committed to staging yet.
                stage = staging_dir(self.root, run_id)
                self.assertFalse((stage / "slides" / "index.json").exists())
                self.assertEqual(len(slide_calls), 1)
                # The worker thread is free: another queued task runs before the due time.
                worker.enqueue(other["id"])
                self.assertTrue(other_done.wait(2.0))
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(other["id"]) or {}).get("status") == "completed"))
                self.assertEqual(seen["order"][:2], ["lecture", "lecture-2"])
                self.assertEqual(self.tasks.get(task["id"])["status"], "waiting_retry")
                # While waiting: not marked interrupted; old published result and note unchanged.
                with patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
                     patch("routes.look_routes._lecture_processing", self.processing), \
                     patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
                     patch("routes.look_routes.read_users", return_value=[]):
                    payload = look_routes.lecture_result_payload_for_output(
                        self.root, "owner", "course", "lecture", "account", recover_note=False)
                self.assertTrue(payload["is_running"])
                self.assertEqual(payload["latest_attempt"]["status"], "processing")
                self.assertEqual(read_manifest(self.root, self.identity)["active_result"],
                                 previous_manifest["active_result"])
                self.assertEqual(self.notes_path.read_bytes(), original_note)

                # Due time reached on the fake clock: the worker claims the task
                # itself. The same slide branch is reused (still one download) and
                # the second result query is restricted again.
                slide_release.set()
                clock["now"] = float(waiting["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("waiting_retry", {}).get("retry_count") == 2))
                second = self.tasks.get(task["id"])["waiting_retry"]
                self.assertEqual(self.tasks.get(task["id"])["status"], "waiting_retry")
                self.assertEqual((second["retry_count"], second["stage"]), (2, "transcribing"))
                self.assertEqual((second["run_id"], second["remote_task_id"]), (run_id, "task-2"))
                # The second deferral used the second delay (20s) on the fake clock.
                self.assertEqual(second["delay_seconds"], 20.0)
                self.assertEqual(second["next_at"], second["requested_at"] + 20.0)
                self.assertEqual(len(slide_calls), 1)
                self.assertFalse((stage / "slides" / "index.json").exists())
                self.assertEqual(read_manifest(self.root, self.identity)["active_result"],
                                 previous_manifest["active_result"])
                self.assertEqual(self.notes_path.read_bytes(), original_note)
                # Second due time: the worker resumes to completion and the
                # already finished slide branch is committed once.
                clock["now"] = float(second["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: self.tasks.get(task["id"])["status"] == "completed"))
            finally:
                slide_release.set()
                worker.stop()
        finished = self.tasks.get(task["id"])
        self.assertEqual((finished["id"], finished["run_id"]), (task["id"], run_id))
        self.assertEqual(seen["task"].count(task["id"]), 3)
        self.assertEqual(seen["task"].count(other["id"]), 1)
        # The resumed attempts were the same ProcessingTask carrying the same
        # run id; the first attempt had not bound its run id yet when it ran.
        self.assertEqual(seen["task"][0], task["id"])
        self.assertEqual(seen["task"][2], task["id"])
        self.assertEqual(seen["run_ids"][1:], [run_id, run_id])
        # Same remote task and same run throughout: one upload, one extraction,
        # one slide download for all three attempts.
        self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(len(slide_calls), 1)
        self.assertTrue(all(task_id == "task-2" for task_id in session.polls))
        self.assertEqual(len(session.polls), 3)
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertEqual(manifest["active_result"]["run_id"], run_id)
        self.assertEqual(manifest["active_result"]["artifacts"].get("slides_index", {}).get("path"),
                         "slides/index.json")
        self.assertIn("新笔记", note_service.read_notes()[0]["content"])

    def test_412_late_slide_branch_is_cancelled_and_never_committed(self):
        """A detached slide branch of a cancelled waiting task is cancelled; a stale due claim is ignored."""
        import threading
        import time as _time
        from services.lecture_manifest_service import staging_dir

        session, audio, pipeline, manager, _, stats = self._build(script=["412"], poll_limit=2)
        slide_release = threading.Event()
        slide_calls = []

        class GatedSlides:
            def download(self, _look, _course, _lecture, output_dir):
                slide_calls.append(str(output_dir))
                slide_release.wait(5.0)
                target = Path(output_dir)
                target.mkdir(parents=True, exist_ok=True)
                (target / "slide.jpg").write_bytes(b"slide")
                index = target / "index.json"
                index.write_text('{"items": [{"filename": "slide.jpg"}]}', encoding="utf-8")
                return index

        from services import lecture_pipeline
        original_discard = lecture_pipeline.discard_slide_branches
        discarded = []

        def tracking_discard(run_id):
            discarded.append(run_id)
            return original_discard(run_id)

        pipeline.slide_service = GatedSlides()
        clock = {"now": 100_000.0}
        worker, sleep = self._fake_clock_worker(manager, pipeline, clock)
        with self._patches(manager, pipeline), patch("services.processing_task_service.time.sleep", side_effect=sleep), \
                patch.object(lecture_pipeline, "discard_slide_branches", side_effect=tracking_discard):
            worker.start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(task["id"])
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("status") == "waiting_retry"))
                parked = self.tasks.get(task["id"])
                old_run = parked["run_id"]
                self.assertEqual(len(slide_calls), 1)
                # The detached branch is registered for the run's resume and
                # lives in the run's private work directory outside staging.
                from services import lecture_pipeline
                slides_dir = staging_dir(self.root, old_run) / "slides"
                work_dir = Path(slide_calls[0])
                self.assertEqual(work_dir.parent, slides_dir.parent.parent / ".slides_work")
                self.assertTrue(work_dir.name.startswith(
                    f"{lecture_pipeline._run_slot(old_run)}_{lecture_pipeline._SLIDES_BRANCH_KEY}_"))
                self.assertNotIn(staging_dir(self.root, old_run), work_dir.parents)
                key = lecture_pipeline._slide_branch_key(slides_dir, old_run)
                self.assertIn(key, lecture_pipeline._SLIDE_BRANCHES)
                # The task is cancelled while waiting: the detached branch is
                # cancelled too, its registration is removed and its private
                # work directory is cleaned up; its late result is never committed.
                self.tasks.transition(task["id"], "cancelled")
                self.assertTrue(self._wait_for(lambda: not work_dir.exists(), timeout=5.0))
                self.assertTrue(self._wait_for(lambda: discarded and discarded[-1] == old_run, timeout=5.0))
                self.assertNotIn(key, lecture_pipeline._SLIDE_BRANCHES)
                slide_release.set()
                _time.sleep(0.2)
                # A stale due time of the cancelled task is ignored by the worker.
                clock["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertFalse(self._wait_for(lambda: self.tasks.get(task["id"])["status"] != "cancelled", timeout=0.2))
                self.assertFalse((staging_dir(self.root, old_run) / "slides").exists())
                self.assertNotIn(key, lecture_pipeline._SLIDE_BRANCHES)
            finally:
                slide_release.set()
                worker.stop()
        self.assertEqual(self.tasks.get(task["id"])["status"], "cancelled")
        self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
        # The private work directory is gone and the branch is unregistered.
        self.assertFalse(work_dir.exists())
        self.assertNotIn(key, lecture_pipeline._SLIDE_BRANCHES)

    def _gated_slide_pipeline(self, script, poll_limit):
        """Build a pipeline whose slide download blocks until ``release`` is set."""
        import threading

        session, audio, pipeline, manager, _, stats = self._build(script=script, poll_limit=poll_limit)
        release = threading.Event()
        calls = []

        class GatedSlides:
            def download(self, _look, _course, _lecture, output_dir):
                calls.append(str(output_dir))
                release.wait(5.0)
                target = Path(output_dir)
                target.mkdir(parents=True, exist_ok=True)
                (target / "slide.jpg").write_bytes(b"slide")
                index = target / "index.json"
                index.write_text('{"items": [{"filename": "slide.jpg"}]}', encoding="utf-8")
                return index

        pipeline.slide_service = GatedSlides()
        return session, audio, pipeline, manager, release, calls, stats

    def test_412_resume_with_conflicting_recovery_fails_closed_and_cleans_slide_branch(self):
        """Due resume: run_id matches but the staging Bcut task id conflicts -> no new run/upload, branch cleaned."""
        import time as _time
        from services import lecture_pipeline
        from services.lecture_manifest_service import staging_dir
        from services.lecture_recovery_service import write_recovery

        session, audio, pipeline, manager, release, calls, stats = self._gated_slide_pipeline(["412", "success"], poll_limit=2)
        clock = {"now": _time.time()}
        worker, sleep = self._fake_clock_worker(manager, pipeline, clock)
        with self._patches(manager, pipeline), patch("services.processing_task_service.time.sleep", side_effect=sleep):
            worker.start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(task["id"])
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("status") == "waiting_retry"))
                parked = self.tasks.get(task["id"])
                run_id = parked["run_id"]
                stage = staging_dir(self.root, run_id)
                slides_dir = stage / "slides"
                work_dir = Path(calls[0])
                key = lecture_pipeline._slide_branch_key(slides_dir, run_id)
                self.assertIn(key, lecture_pipeline._SLIDE_BRANCHES)
                # Another remote task id is now recorded in the staging recovery
                # record for the same run: the parked task-2 cannot be confirmed.
                write_recovery(stage, {"schema_version": 1, "identity": self.identity, "run_id": run_id,
                                       "remote_task": {"task_id": "another-task"}, "submission": "submitted"},
                               self.identity, run_id)
                release.set()
                clock["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: self.tasks.get(task["id"])["status"] == "failed"))
                self.assertTrue(self._wait_for(lambda: not work_dir.exists(), timeout=5.0))
            finally:
                release.set()
                worker.stop()
        failed = self.tasks.get(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        # No new run and no new upload: the same run stays latest, one task post, one extraction.
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2"])
        self.assertEqual(len(calls), 1)
        self.assertFalse(work_dir.exists())
        self.assertNotIn(key, lecture_pipeline._SLIDE_BRANCHES)
        self.assertFalse(slides_dir.exists())

    def test_412_resume_without_recovery_record_fails_closed_and_cleans_slide_branch(self):
        """Due resume with no Bcut task id in the staging record -> fail closed, never start a new run/upload."""
        import time as _time
        from services import lecture_pipeline
        from services.lecture_manifest_service import staging_dir, write_manifest

        session, audio, pipeline, manager, release, calls, stats = self._gated_slide_pipeline(["412", "success"], poll_limit=2)
        clock = {"now": _time.time()}
        worker, sleep = self._fake_clock_worker(manager, pipeline, clock)
        with self._patches(manager, pipeline), patch("services.processing_task_service.time.sleep", side_effect=sleep):
            worker.start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(task["id"])
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("status") == "waiting_retry"))
                parked = self.tasks.get(task["id"])
                run_id = parked["run_id"]
                stage = staging_dir(self.root, run_id)
                work_dir = Path(calls[0])
                key = lecture_pipeline._slide_branch_key(stage / "slides", run_id)
                self.assertIn(key, lecture_pipeline._SLIDE_BRANCHES)
                # The staging recovery record lost its remote task id and the
                # manifest summary no longer names one either.
                (stage / "recovery.json").unlink()
                manifest = read_manifest(self.root, self.identity)
                manifest["latest_attempt"].pop("recovery", None)
                write_manifest(self.root, manifest)
                release.set()
                clock["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: self.tasks.get(task["id"])["status"] == "failed"))
                self.assertTrue(self._wait_for(lambda: not work_dir.exists(), timeout=5.0))
            finally:
                release.set()
                worker.stop()
        failed = self.tasks.get(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2"])
        self.assertFalse(work_dir.exists())
        self.assertNotIn(key, lecture_pipeline._SLIDE_BRANCHES)
        self.assertFalse((stage / "slides").exists())

    def test_412_poll_budget_survives_deferral_and_stops_after_exhaustion(self):
        """Fake clock end-to-end: original deadline + query count persist; exhausted budget sends no query."""
        import routes.look_routes as look_routes
        from routes.look_routes import ProcessingTaskExecutionError, process_processing_task
        from services.bcut_asr_service import BcutASRClient, BcutASRError, BcutTranscriptionService, DeferredRetry
        from utils.config import BCUT_ASR_MAX_WAIT_SECONDS
        # pending, pending, 412 | (resume) pending, 412 | (resume) pending... until timeout
        session_script = ["pending", "pending", "412", "pending", "412"]
        session, audio, pipeline, manager, worker, stats = self._build(
            script=session_script, poll_limit=1000, poll_interval_seconds=5)
        clock = {"now": 100_000.0}
        wall = lambda: clock["now"]

        def sleep(seconds):
            clock["now"] += max(0.0, float(seconds))

        def process(task):
            # The worker's own clock is real; only the ASR service and the
            # Look deferral helper see the fake clock while a task runs.
            with patch("time.time", side_effect=wall), \
                 patch("services.bcut_asr_service.time.time", side_effect=wall), \
                 patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=wall), \
                 patch("services.bcut_asr_service.time.perf_counter", side_effect=wall), \
                 patch("services.bcut_asr_service.time.sleep", side_effect=sleep), \
                 patch.object(look_routes, "_lecture_processing", self.processing), \
                 patch.object(look_routes, "get_processing_task_service", return_value=self.tasks), \
                 patch.object(look_routes, "get_tongji_account_service", return_value=manager), \
                 patch.object(look_routes, "current_look_lecture_access_detail",
                              return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
                 patch.object(look_routes, "look_note_metadata", return_value={}), \
                 patch.object(look_routes, "read_users", return_value=[]), \
                 patch.object(look_routes, "get_look_cache_service", return_value=self.cache), \
                 patch("services.look_cache_service.get_look_cache_service", return_value=self.cache), \
                 patch("services.llm_settings_service.get_llm_settings_service",
                       return_value=SimpleNamespace(connection_config=lambda _user: {})), \
                 patch.object(look_routes, "LecturePipeline", return_value=pipeline), \
                 self.assertLogs("lecturemate.processing", level="ERROR"):
                if task.get("status") == "queued":
                    task = self.tasks.transition(task["id"], "running", stage="preparing", progress={"message": "正在准备处理"})

                def report(stage, progress=None, **references):
                    # Same progress/run binding as ProcessingTaskWorker._execute.
                    self.tasks.update_progress(task["id"], stage, progress or {})
                    if references:
                        current = self.tasks.get(task["id"])
                        self.tasks.transition(task["id"], "running", stage=stage,
                                              run_id=references.get("run_id", current.get("run_id")),
                                              note_id=references.get("note_id", current.get("note_id")))

                try:
                    process_processing_task(task, report)
                except DeferredRetry as deferred:
                    # Same step as ProcessingTaskWorker._execute: the record was
                    # already persisted as waiting_retry under the run lock, so
                    # the worker only wakes the scheduler and never re-parks.
                    if not getattr(deferred, "delivered", False):
                        waiting = dict(deferred.waiting or {})
                        waiting["token"] = "tok-%s" % waiting.get("retry_count")
                        self.tasks.defer_for_retry(task["id"], waiting)
                except ProcessingTaskExecutionError as exc:
                    # Same terminal step as ProcessingTaskWorker._fail.
                    current = self.tasks.get(task["id"]) or {}
                    self.tasks.transition(task["id"], "failed", stage=current.get("stage") or "preparing",
                                          progress={"message": "处理失败"}, error=exc.task_error)

        started = clock["now"]
        task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
        process(task)
        parked = self.tasks.get(task["id"])
        self.assertEqual(parked["status"], "waiting_retry")
        waiting = parked["waiting_retry"]
        # Two pending + one restricted query spent; the deadline is the
        # original poll deadline (not restarted at the 412).
        self.assertEqual(waiting["poll_attempts"], 3)
        self.assertEqual(waiting["deadline_at"], started + BCUT_ASR_MAX_WAIT_SECONDS)
        self.assertEqual(len(session.polls), 3)
        # Suspend for the 10 second retry delay, then resume the same task.
        clock["now"] = float(waiting["next_at"])
        claimed = self.tasks.claim_waiting_retry(task["id"], now=clock["now"], token=waiting["token"])
        self.assertEqual(claimed["status"], "running")
        self.assertEqual(claimed["waiting_retry"]["poll_attempts"], 3)
        process(claimed)
        parked = self.tasks.get(task["id"])
        self.assertEqual(parked["status"], "waiting_retry")
        waiting = parked["waiting_retry"]
        # One pending + one restricted query more: the count continues.
        self.assertEqual(waiting["poll_attempts"], 5)
        self.assertEqual(waiting["deadline_at"], started + BCUT_ASR_MAX_WAIT_SECONDS)
        self.assertEqual(len(session.polls), 5)
        self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
        # Resume with the 20 second delay and poll pending responses until the
        # original deadline is reached: polling stops there, never restarting.
        clock["now"] = float(waiting["next_at"])
        claimed = self.tasks.claim_waiting_retry(task["id"], now=clock["now"], token=waiting["token"])
        process(claimed)
        failed = self.tasks.get(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
        self.assertTrue(all(task_id == "task-2" for task_id in session.polls))
        self.assertLessEqual(clock["now"], started + BCUT_ASR_MAX_WAIT_SECONDS)
        polls_at_failure = len(session.polls)
        # A late resume with the original budget (deadline passed) sends no query.
        clock["now"] = started + BCUT_ASR_MAX_WAIT_SECONDS + 1
        with patch("services.bcut_asr_service.time.time", side_effect=wall), \
             patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=wall), \
             patch("services.bcut_asr_service.time.perf_counter", side_effect=wall), \
             patch("services.bcut_asr_service.time.sleep", side_effect=sleep), \
             self.assertLogs("lecturemate.processing", level="ERROR"), \
             self.assertRaises(BcutASRError) as raised:
            BcutTranscriptionService(
                audio_service=audio,
                asr_client=BcutASRClient(session=session, poll_interval_seconds=5, poll_limit=1000),
                retries=1,
            ).transcribe_replay(None, self.root / "staging", metadata=self.identity,
                                recovery={"schema_version": 1, "identity": self.identity, "run_id": None,
                                          "remote_task": {"task_id": "task-2"}, "submission": "submitted"},
                                save_recovery=lambda _updated: None, max_wait_seconds=BCUT_ASR_MAX_WAIT_SECONDS,
                                poll_budget={"deadline_at": waiting["deadline_at"],
                                             "poll_attempts": waiting["poll_attempts"],
                                             "max_wait_seconds": BCUT_ASR_MAX_WAIT_SECONDS})
        self.assertEqual(raised.exception.code, "ASR_TIMEOUT")
        self.assertEqual(len(session.polls), polls_at_failure)

    def _budget_session(self, script):
        import requests

        class FakeResponse:
            def __init__(self, payload=None):
                self.payload = payload or {}
                self.headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        class Session:
            def __init__(self, actions):
                self.headers = {}
                self.script = list(actions)
                self.polls = []

            def get(self, url, **kwargs):
                self.polls.append(kwargs.get("params", {}).get("task_id"))
                action = self.script.pop(0) if self.script else "pending"
                if action == "412":
                    response = requests.Response()
                    response.status_code = 412
                    raise requests.HTTPError("private", response=response)
                if action == "network":
                    raise requests.ConnectionError("temporary network failure")
                if action == "pending":
                    return FakeResponse({"data": {"state": 1}})
                return FakeResponse({"data": {"state": 4,
                    "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}'}})

        return Session(script)

    def _budget_audio(self):
        class Audio:
            def process_replay_mp3(self, _resource, output):
                Path(output).parent.mkdir(parents=True, exist_ok=True)
                Path(output).write_bytes(b"mp3")

            def inspect_mp3(self, _path):
                return {"format": "mp3"}

            def probe_media_duration(self, _path):
                return 2.0

        return Audio()

    def _budget_task(self):
        from services.lecture_manifest_service import create_attempt, update_attempt, staging_dir
        from services.lecture_recovery_service import write_recovery
        task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
        attempt = create_attempt(self.root, self.identity, operation="reprocess")
        self.tasks.transition(task["id"], "running", stage="transcribing", run_id=attempt["run_id"])
        recovery = {"schema_version": 1, "identity": self.identity, "run_id": attempt["run_id"],
                    "remote_task": {"task_id": "task-2"}, "submission": "submitted"}
        update_attempt(self.root, self.identity, attempt, status="processing", stage="asr", recovery=recovery)
        stage = staging_dir(self.root, attempt["run_id"])
        write_recovery(stage, recovery, self.identity, attempt["run_id"])
        return task, attempt["run_id"], recovery, stage

    def test_412_poll_state_persists_across_process_exit_after_pending_or_network_error(self):
        """Fake clock + restart: pending responses / transient network errors persist the budget; a fresh process resumes the same round."""
        from services.bcut_asr_service import BcutASRClient, BcutASRError, BcutTranscriptionService
        from services.processing_task_service import ProcessingTaskService
        from utils.config import BCUT_ASR_MAX_WAIT_SECONDS

        clock = {"now": 100_000.0}
        wall = lambda: clock["now"]

        def sleep(seconds):
            clock["now"] += max(0.0, float(seconds))

        task, run_id, recovery, stage = self._budget_task()
        started = clock["now"]
        session1 = self._budget_session(["pending", "network", "412"])
        with patch("time.time", side_effect=wall), \
             patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=wall), \
             patch("services.bcut_asr_service.time.perf_counter", side_effect=wall), \
             patch("services.bcut_asr_service.time.sleep", side_effect=sleep), \
             self.assertLogs("lecturemate.processing", level="ERROR"):
            with self.assertRaises(BcutASRError) as raised:
                BcutTranscriptionService(
                    audio_service=self._budget_audio(),
                    asr_client=BcutASRClient(session=session1, poll_interval_seconds=5, poll_limit=4, retry_backoff_seconds=0),
                    retries=1,
                ).transcribe_replay(None, stage, metadata=self.identity, recovery=recovery,
                                    save_recovery=lambda _updated: None, max_wait_seconds=BCUT_ASR_MAX_WAIT_SECONDS,
                                    on_poll_state=lambda s: self.tasks.record_poll_state(task["id"], s))
        self.assertEqual(raised.exception.code, "ASR_ACCESS_RESTRICTED")
        # The poll state was persisted on the running task record (not only in memory).
        persisted = self.tasks.get(task["id"])
        self.assertEqual(persisted["status"], "running")
        self.assertEqual(persisted["waiting_retry"]["poll_attempts"], 3)
        self.assertEqual(persisted["waiting_retry"]["deadline_at"], started + BCUT_ASR_MAX_WAIT_SECONDS)
        self.assertEqual(persisted["waiting_retry"]["poll_started_at"], started)

        # Process "exits": the task is parked with its persisted budget, a fresh
        # task service reads the same task file and a fresh client resumes the
        # same remote task with the original deadline and spent queries.
        self.tasks.defer_for_retry(task["id"], {
            **persisted["waiting_retry"], "task_id": task["id"], "run_id": run_id,
            "remote_task_id": "task-2", "retry_count": 1, "retry_limit": 3, "delay_seconds": 10.0,
            "next_at": clock["now"] + 10.0, "token": "tok1",
        })
        restarted = ProcessingTaskService(self.tasks.path)
        claimed = restarted.claim_waiting_retry(task["id"], now=clock["now"] + 10.0, token="tok1")
        self.assertEqual(claimed["waiting_retry"]["poll_attempts"], 3)
        self.assertEqual(claimed["waiting_retry"]["deadline_at"], started + BCUT_ASR_MAX_WAIT_SECONDS)
        clock["now"] += 10.0
        # 3 of 4 queries are spent: the resumed process gets exactly one more
        # query (the pending response consumes it and ends the round).
        session2 = self._budget_session(["pending", "success"])
        with patch("time.time", side_effect=wall), \
             patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=wall), \
             patch("services.bcut_asr_service.time.perf_counter", side_effect=wall), \
             patch("services.bcut_asr_service.time.sleep", side_effect=sleep), \
             self.assertLogs("lecturemate.processing", level="ERROR"):
            with self.assertRaises(BcutASRError) as exhausted:
                BcutTranscriptionService(
                    audio_service=self._budget_audio(),
                    asr_client=BcutASRClient(session=session2, poll_interval_seconds=5, poll_limit=4, retry_backoff_seconds=0),
                    retries=1,
                ).transcribe_replay(None, stage, metadata=self.identity, recovery=recovery,
                                    save_recovery=lambda _updated: None, max_wait_seconds=BCUT_ASR_MAX_WAIT_SECONDS,
                                    poll_budget={"deadline_at": claimed["waiting_retry"]["deadline_at"],
                                                 "poll_attempts": claimed["waiting_retry"]["poll_attempts"],
                                                 "max_wait_seconds": BCUT_ASR_MAX_WAIT_SECONDS},
                                    on_poll_state=lambda s: restarted.record_poll_state(task["id"], s))
        self.assertEqual(exhausted.exception.code, "ASR_TIMEOUT")
        self.assertEqual(session2.polls, ["task-2"])
        self.assertEqual(restarted.get(task["id"])["waiting_retry"]["poll_attempts"], 4)
        self.assertEqual(restarted.get(task["id"])["waiting_retry"]["deadline_at"], started + BCUT_ASR_MAX_WAIT_SECONDS)
        # At the original deadline a resumed process sends zero queries.
        clock["now"] = started + BCUT_ASR_MAX_WAIT_SECONDS + 1
        session3 = self._budget_session(["pending"])
        with patch("time.time", side_effect=wall), \
             patch("services.bcut_asr_service._retry_after_wall_clock", side_effect=wall), \
             patch("services.bcut_asr_service.time.perf_counter", side_effect=wall), \
             patch("services.bcut_asr_service.time.sleep", side_effect=sleep), \
             self.assertLogs("lecturemate.processing", level="ERROR"):
            with self.assertRaises(BcutASRError) as expired:
                BcutTranscriptionService(
                    audio_service=self._budget_audio(),
                    asr_client=BcutASRClient(session=session3, poll_interval_seconds=5, poll_limit=100, retry_backoff_seconds=0),
                    retries=1,
                ).transcribe_replay(None, stage, metadata=self.identity, recovery=recovery,
                                    save_recovery=lambda _updated: None, max_wait_seconds=BCUT_ASR_MAX_WAIT_SECONDS,
                                    poll_budget={"deadline_at": started + BCUT_ASR_MAX_WAIT_SECONDS,
                                                 "poll_attempts": 4,
                                                 "max_wait_seconds": BCUT_ASR_MAX_WAIT_SECONDS})
        self.assertEqual(expired.exception.code, "ASR_TIMEOUT")
        self.assertEqual(session3.polls, [])

    # --- direct unit tests for _defer_access_restricted (budget/conflict logic) ---

    def _restricted_exc(self, *, retry_after=None, manual=False, task_id="remote-task-1"):
        from services.bcut_asr_service import BcutASRError
        exc = BcutASRError("restricted", code="ASR_ACCESS_RESTRICTED", retryable=False, remote_task_id=task_id,
                           retry_after_seconds=retry_after)
        exc.manual_verification_required = manual
        return exc

    def _running_task_with_remote(self, *, remote_task_id="remote-task-1"):
        from services.lecture_manifest_service import create_attempt, update_attempt, staging_dir
        from services.lecture_recovery_service import write_recovery
        task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
        attempt = create_attempt(self.root, self.identity, operation="reprocess")
        self.tasks.transition(task["id"], "running", stage="transcribing", run_id=attempt["run_id"])
        recovery = {"schema_version": 1, "identity": self.identity, "run_id": attempt["run_id"],
                    "remote_task": {"task_id": remote_task_id}, "submission": "submitted"}
        update_attempt(self.root, self.identity, attempt, status="processing", stage="asr", recovery=recovery)
        # The private recovery record lives in the run's staging directory.
        write_recovery(staging_dir(self.root, attempt["run_id"]), recovery, self.identity, attempt["run_id"])
        return self.tasks.get(task["id"]), attempt["run_id"]

    def _defer(self, task, exc):
        from routes.look_routes import _defer_access_restricted
        with patch("routes.look_routes.get_processing_task_service", return_value=self.tasks):
            return _defer_access_restricted(task, exc, run_id=task.get("run_id"))

    def test_412_budget_waits_10_20_30_then_fails_on_fourth(self):
        import time as _time
        task, run_id = self._running_task_with_remote()
        delays = []
        now = 10_000.0
        with patch("time.time", side_effect=lambda: now):
            for expected in (10.0, 20.0, 30.0):
                waiting = self._defer(task, self._restricted_exc())
                self.assertIsNotNone(waiting)
                self.assertEqual(waiting["delay_seconds"], expected)
                self.assertEqual(waiting["retry_count"], len(delays) + 1)
                self.assertEqual(waiting["run_id"], run_id)
                self.assertEqual(waiting["remote_task_id"], "remote-task-1")
                delays.append(waiting["delay_seconds"])
                # Persist the waiting record and move the clock to the next allowed time.
                task = self.tasks.defer_for_retry(task["id"], {**waiting, "token": f"tok{len(delays)}"})
                now = waiting["next_at"]
                task = self.tasks.claim_waiting_retry(task["id"], now=now, token=f"tok{len(delays)}")
            # Fourth consecutive 412: budget exhausted -> terminal failure.
            exc = self._restricted_exc()
            self.assertIsNone(self._defer(task, exc))
            self.assertEqual(exc.task_error["code"], "ASR_ACCESS_RESTRICTED")
        self.assertEqual(delays, [10.0, 20.0, 30.0])

    def test_412_original_deadline_and_attempts_persist_across_deferral(self):
        """Fake clock: the poll deadline/attempts reported by the poller are kept, never restarted."""
        from utils.config import BCUT_ASR_MAX_WAIT_SECONDS
        task, _ = self._running_task_with_remote()
        deadline = 20_000.0
        with patch("time.time", side_effect=lambda: 10_000.0):
            first = self._restricted_exc()
            first.poll_budget = {"deadline_at": deadline, "poll_attempts": 7, "max_wait_seconds": 600}
            waiting = self._defer(task, first)
            self.assertEqual(waiting["deadline_at"], deadline)
            self.assertEqual(waiting["poll_attempts"], 7)
            self.assertNotEqual(waiting["deadline_at"], 10_000.0 + BCUT_ASR_MAX_WAIT_SECONDS)
            task = self.tasks.defer_for_retry(task["id"], {**waiting, "token": "tok1"})
        with patch("time.time", side_effect=lambda: 10_011.0):
            task = self.tasks.claim_waiting_retry(task["id"], now=10_011.0, token="tok1")
            # A later 412 reports more queries spent on the same original deadline.
            second = self._restricted_exc()
            second.poll_budget = {"deadline_at": deadline, "poll_attempts": 9, "max_wait_seconds": 600}
            again = self._defer(task, second)
            self.assertEqual(again["deadline_at"], deadline)
            self.assertEqual(again["poll_attempts"], 9)
            self.assertEqual(again["retry_count"], 2)
            # Even if the poller reports a later deadline, the original one wins.
            later = self._restricted_exc()
            later.poll_budget = {"deadline_at": deadline + 500, "poll_attempts": 11, "max_wait_seconds": 600}
            task = self.tasks.defer_for_retry(task["id"], {**again, "token": "tok2"})
            due = float(again["next_at"])
            with patch("time.time", side_effect=lambda: due):
                task = self.tasks.claim_waiting_retry(task["id"], now=due, token="tok2")
                third = self._defer(task, later)
            self.assertEqual(third["deadline_at"], deadline)
            self.assertEqual(third["poll_attempts"], 11)
            self.assertEqual(third["retry_count"], 3)
        # Deadline passed while waiting: the next restriction cannot wait again.
        with patch("time.time", side_effect=lambda: deadline + 1):
            task = self.tasks.defer_for_retry(task["id"], {**third, "token": "tok3"})
            task = self.tasks.claim_waiting_retry(task["id"], now=deadline + 1, token="tok3")
            exc = self._restricted_exc()
            exc.poll_budget = {"deadline_at": deadline, "poll_attempts": 12, "max_wait_seconds": 600}
            self.assertIsNone(self._defer(task, exc))
            self.assertEqual(exc.task_error["code"], "ASR_ACCESS_RESTRICTED")

    def test_412_manual_verification_stops_and_retry_after_date_extends_wait(self):
        task, _ = self._running_task_with_remote()
        now = 10_000.0
        with patch("time.time", side_effect=lambda: now):
            manual = self._restricted_exc(manual=True)
            self.assertIsNone(self._defer(task, manual))
            self.assertEqual(manual.task_error["code"], "ASR_ACCESS_RESTRICTED_VERIFICATION")
            # HTTP-date Retry-After resolved by the client is longer than 10s: obey it.
            dated = self._restricted_exc()
            dated.retry_after_seconds = 60.0
            dated.poll_budget = {"deadline_at": now + 1800, "poll_attempts": 1, "max_wait_seconds": 1800}
            waiting = self._defer(task, dated)
            self.assertEqual(waiting["delay_seconds"], 60.0)
            self.assertEqual(waiting["next_at"], now + 60.0)

    def test_412_server_wait_is_respected_and_manual_verification_stops(self):
        task, _ = self._running_task_with_remote()
        waiting = self._defer(task, self._restricted_exc(retry_after=45.0))
        self.assertEqual(waiting["delay_seconds"], 45.0)
        exc = self._restricted_exc(manual=True)
        self.assertIsNone(self._defer(task, exc))
        self.assertEqual(exc.task_error["code"], "ASR_ACCESS_RESTRICTED_VERIFICATION")

    def test_412_manual_verification_boolean_flag_stops_end_to_end(self):
        """Full worker call chain: captcha_required=true in the 412 body stops with ASR_ACCESS_RESTRICTED_VERIFICATION."""
        import requests
        from routes.look_routes import process_processing_task
        from services.bcut_asr_service import BcutASRClient, BcutTranscriptionService

        class FakeResponse:
            def __init__(self, payload=None, headers=None):
                self.payload = payload or {}
                self.headers = headers or {}

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        class Session:
            def __init__(self):
                self.headers = {}
                self.task_posts = 0
                self.polls = []

            def post(self, url, **kwargs):
                if url.endswith("/resource/create"):
                    return FakeResponse({"data": {"in_boss_key": "key", "resource_id": "resource", "upload_id": "upload",
                                                  "upload_urls": ["https://upload.example/1"], "per_size": 10}})
                if url.endswith("/resource/create/complete"):
                    return FakeResponse({"data": {"download_url": "https://download.example/audio"}})
                if url.endswith("/task"):
                    self.task_posts += 1
                    return FakeResponse({"data": {"task_id": "task-2"}})
                raise AssertionError("unexpected POST " + url)

            def put(self, url, **kwargs):
                return FakeResponse(headers={"Etag": "etag-1"})

            def get(self, url, **kwargs):
                self.polls.append(kwargs.get("params", {}).get("task_id"))
                response = requests.Response()
                response.status_code = 412
                response._content = json.dumps({"captcha_required": True}).encode("utf-8")
                raise requests.HTTPError("private", response=response)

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

        class NoSlides:
            def download(self, *_args):
                return None

        session, audio = Session(), Audio()
        pipeline = LecturePipeline(
            BcutTranscriptionService(
                audio_service=audio,
                asr_client=BcutASRClient(session=session, poll_interval_seconds=0, poll_limit=4, retry_backoff_seconds=0),
                retries=1, audio_backoff_seconds=0,
            ),
            NoSlides(), note_generator=lambda **_kwargs: "# 新笔记\n内容",
            class_overview_generator=lambda _notes: {"topics": [{"title": "内容", "overview": "课堂概览。"}]},
            lecture_analyzer=lambda *_args: {"local_events": []},
            analysis_debug=False, slide_wait_seconds=0.1,
        )
        look = SimpleNamespace(get_replay_resource=lambda *_args: object())
        manager = SimpleNamespace(call=lambda _user, _account, fn: fn(look))
        worker = ProcessingTaskWorker(self.tasks, process_processing_task)
        with self._patches(manager, pipeline):
            worker.start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(task["id"])
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("status") == "failed"))
            finally:
                worker.stop()
        failed = self.tasks.get(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_ACCESS_RESTRICTED_VERIFICATION")
        # Manual verification stops automatic retry: a single result query, no waiting record.
        self.assertEqual(session.polls, ["task-2"])
        self.assertEqual((session.task_posts, audio.extractions), (1, 1))
        self.assertNotIn("waiting_retry", failed)

    def test_412_four_consecutive_waits_10_20_30_then_fails_with_one_upload_and_extraction(self):
        """Worker + fake clock: four consecutive 412 on the same remote task.

        The three automatic retries wait exactly 10, 20 and 30 seconds, the
        same remote task is queried four times in total, and replay fetch,
        audio extraction, upload and remote task creation happen once each.
        The old published note stays readable until a successful publication.
        """
        import time as _time
        session, audio, pipeline, manager, worker, stats = self._build(
            script=["412", "412", "412", "412"], poll_limit=4)
        previous_manifest = read_manifest(self.root, self.identity)
        original_note = self.notes_path.read_bytes()
        clock = {"now": _time.time()}
        worker, sleep = self._fake_clock_worker(manager, pipeline, clock)
        observed = []
        with self._patches(manager, pipeline), patch("services.processing_task_service.time.sleep", side_effect=sleep):
            worker.start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(task["id"])
                for expected in (10.0, 20.0, 30.0):
                    self.assertTrue(self._wait_for(
                        lambda: (self.tasks.get(task["id"]) or {}).get("status") == "waiting_retry", timeout=30.0))
                    parked = self.tasks.get(task["id"])
                    waiting = parked["waiting_retry"]
                    # The deferral anchors next_at on real wall time: move the
                    # fake clock to that instant before advancing it.
                    clock["now"] = float(waiting["requested_at"])
                    self.assertEqual(waiting["delay_seconds"], expected)
                    self.assertEqual(waiting["next_at"], waiting["requested_at"] + expected)
                    self.assertEqual((waiting["retry_count"], waiting["remote_task_id"]), (len(observed) + 1, "task-2"))
                    self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
                    self.assertEqual(len(session.polls), len(observed) + 1)
                    # While waiting the old published result and note stay readable.
                    self.assertEqual(read_manifest(self.root, self.identity)["active_result"],
                                     previous_manifest["active_result"])
                    self.assertEqual(self.notes_path.read_bytes(), original_note)
                    observed.append(waiting["delay_seconds"])
                    clock["now"] = float(waiting["next_at"]) + 1
                    self.assertTrue(self._wait_for(
                        lambda: (self.tasks.get(task["id"]) or {}).get("status") != "waiting_retry", timeout=30.0))
                self.assertTrue(self._wait_for(
                    lambda: (self.tasks.get(task["id"]) or {}).get("status") == "failed", timeout=30.0))
            finally:
                worker.stop()
        failed = self.tasks.get(task["id"])
        self.assertEqual(observed, [10.0, 20.0, 30.0])
        self.assertEqual(failed["error"]["code"], "ASR_ACCESS_RESTRICTED")
        self.assertNotIn("waiting_retry", failed)
        # Four result queries for the same remote task, no re-upload or new run.
        self.assertEqual(session.polls, ["task-2"] * 4)
        self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(read_manifest(self.root, self.identity)["active_result"], previous_manifest["active_result"])
        self.assertEqual(self.notes_path.read_bytes(), original_note)

    def test_412_server_wait_beyond_total_budget_fails_without_waiting(self):
        from utils.config import BCUT_ASR_MAX_WAIT_SECONDS
        task, _ = self._running_task_with_remote()
        exc = self._restricted_exc(retry_after=BCUT_ASR_MAX_WAIT_SECONDS + 1)
        self.assertIsNone(self._defer(task, exc))
        self.assertEqual(exc.task_error["code"], "ASR_ACCESS_RESTRICTED")

    def test_412_conflicting_recovery_record_fails_closed(self):
        from services.lecture_manifest_service import staging_dir
        from services.lecture_recovery_service import write_recovery
        task, run_id = self._running_task_with_remote(remote_task_id="remote-task-1")
        # A different remote task id is recorded in the run's staging record:
        # cannot confirm -> no deferral.
        write_recovery(staging_dir(self.root, run_id), {
            "schema_version": 1, "identity": self.identity, "run_id": run_id,
            "remote_task": {"task_id": "another-task"}, "submission": "submitted",
        }, self.identity, run_id)
        exc = self._restricted_exc(task_id="remote-task-1")
        self.assertIsNone(self._defer(task, exc))

    def test_412_missing_or_damaged_staging_record_fails_closed(self):
        """The private recovery record is read from .staging/<run_id>; missing or damaged refuses recovery."""
        from services.lecture_manifest_service import staging_dir
        from services.lecture_recovery_service import write_recovery
        # A record in the lecture root is not the private record: it is ignored.
        task, run_id = self._running_task_with_remote(remote_task_id="remote-task-1")
        (staging_dir(self.root, run_id) / "recovery.json").unlink()
        write_recovery(self.root, {"schema_version": 1, "identity": self.identity, "run_id": run_id,
                                   "remote_task": {"task_id": "remote-task-1"}, "submission": "submitted"},
                       self.identity, run_id)
        exc = self._restricted_exc(task_id="remote-task-1")
        self.assertIsNone(self._defer(task, exc))
        self.assertEqual(exc.task_error["code"], "ASR_ACCESS_RESTRICTED")
        # A damaged staging record refuses recovery too.
        task2, run_id2 = self._running_task_with_remote(remote_task_id="remote-task-1")
        (staging_dir(self.root, run_id2) / "recovery.json").write_text("{not-json", encoding="utf-8")
        exc2 = self._restricted_exc(task_id="remote-task-1")
        self.assertIsNone(self._defer(task2, exc2))
        self.assertEqual(exc2.task_error["code"], "ASR_ACCESS_RESTRICTED")

    def test_412_without_persisted_remote_task_fails_closed(self):
        task, _ = self._running_task_with_remote()
        exc = self._restricted_exc(task_id="unknown-task")
        self.assertIsNone(self._defer(task, exc))

    def test_412_budget_not_reset_by_resume_or_normal_response(self):
        task, _ = self._running_task_with_remote()
        waiting = self._defer(task, self._restricted_exc())
        self.assertEqual(waiting["retry_count"], 1)
        task = self.tasks.defer_for_retry(task["id"], {**waiting, "token": "tok1"})
        # Resume: the waiting record (budget) is kept on the running task.
        task = self.tasks.claim_waiting_retry(task["id"], now=waiting["next_at"], token="tok1")
        self.assertEqual(task["waiting_retry"]["retry_count"], 1)
        # A later 412 (after a normal pending response/network error in between)
        # continues from retry_count=1 instead of starting over at 10s.
        again = self._defer(task, self._restricted_exc())
        self.assertEqual(again["retry_count"], 2)
        self.assertEqual(again["delay_seconds"], 20.0)

    def test_waiting_retry_is_not_marked_interrupted_by_the_read_path(self):
        from routes import look_routes
        from services.lecture_manifest_service import read_manifest
        task, run_id = self._running_task_with_remote()
        waiting = self._defer(task, self._restricted_exc())
        self.tasks.defer_for_retry(task["id"], {**waiting, "token": "tok1"})
        with patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
             patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("routes.look_routes.read_users", return_value=[]):
            payload = look_routes.lecture_result_payload_for_output(
                self.root, "owner", "course", "lecture", "account", recover_note=False)
        self.assertTrue(payload["is_running"])
        self.assertEqual(payload["latest_attempt"]["status"], "processing")
        self.assertEqual(read_manifest(self.root, self.identity)["latest_attempt"]["run_id"], run_id)

    # --- resume boundary: standard recovery reader, no interrupted write, no new run ---

    def _park_task(self, script=("412",), poll_limit=2, *, hold_first_suspend=False):
        """Build a worker with a fake clock; the caller starts it and parks the task.

        With ``hold_first_suspend`` the real pipeline is stopped at its first
        deferral (inside the run lock, right before the waiting record is
        persisted on the running task): ``state["at_suspend"]`` is set then
        and the worker waits for ``state["resume_suspend"]``.
        """
        import threading
        import time as _time

        session, audio, pipeline, manager, _, stats = self._build(script=list(script), poll_limit=poll_limit)
        clock = {"now": _time.time()}
        worker, sleep = self._fake_clock_worker(manager, pipeline, clock)
        state = {"manager": manager, "pipeline": pipeline, "worker": worker, "sleep": sleep, "clock": clock,
                 "stats": stats, "at_suspend": None, "resume_suspend": None}
        if hold_first_suspend:
            state["at_suspend"] = threading.Event()
            state["resume_suspend"] = threading.Event()
            real_record = self.tasks.record_waiting_retry

            def gated_record(task_id, waiting):
                if not state["at_suspend"].is_set():
                    state["at_suspend"].set()
                state["resume_suspend"].wait(10.0)
                # The run lock must still be held while the waiting record is
                # persisted: this is the hand-over the read path relies on.
                state["lock_held_at_write"] = self.processing.is_processing(self.identity)
                state["waiting_at_write"] = dict(waiting)
                return real_record(task_id, waiting)

            self.tasks.record_waiting_retry = gated_record
            # The worker's park keeps the token already persisted under the run
            # lock; a second deferral would mint a new token (recorded here).
            real_defer = self.tasks.defer_for_retry
            state["parked_token"] = None

            def tracking_defer(task_id, waiting):
                state["parked_token"] = (waiting or {}).get("token")
                return real_defer(task_id, waiting)

            self.tasks.defer_for_retry = tracking_defer
        return session, audio, state

    def _run_until_waiting(self, state):
        task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
        state["worker"].enqueue(task["id"])
        self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("status") == "waiting_retry"))
        return self.tasks.get(task["id"])

    def test_412_resume_with_staging_record_deleted_fails_closed_despite_manifest_summary(self):
        """Only the staging recovery file is deleted: the manifest summary must not be accepted."""
        from services.lecture_manifest_service import attempt_remote_task, staging_dir

        session, audio, state = self._park_task()
        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                waiting = parked["waiting_retry"]
                stage = staging_dir(self.root, run_id)
                self.assertTrue((stage / "recovery.json").is_file())
                # The manifest summary still names task-2; the staging record is gone.
                self.assertEqual(attempt_remote_task(self.root, self.identity, run_id), "task-2")
                (stage / "recovery.json").unlink()
                self.assertIsNone(attempt_remote_task(self.root, self.identity, run_id))
                # Direct resume of the same run with the waiting record: fail closed.
                with self.assertRaises(Exception) as raised:
                    self.processing.process(
                        self.root, self.identity, operation="reprocess", retry_run_id=run_id, waiting_state=waiting,
                        pipeline=lambda *_args, **_kwargs: self.fail("pipeline must not run without the staging record"),
                        sync_note=self._sync_note, find_note=self._find_note, artifact_builder=self._artifacts,
                    )
                details = getattr(raised.exception, "task_error", None) or {}
                self.assertEqual(details.get("code"), "ASR_RECOVERY_CONFLICT")
                manifest = read_manifest(self.root, self.identity)
                self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
                self.assertEqual(manifest["latest_attempt"]["status"], "processing")
                self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](), state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
                self.assertEqual(session.polls, ["task-2"])
                # Through the worker: the due task fails, no new run, no new upload.
                state["clock"]["now"] = float(waiting["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: self.tasks.get(parked["id"])["status"] == "failed"))
            finally:
                state["worker"].stop()
        failed = self.tasks.get(parked["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](), state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2"])

    def test_412_ordinary_process_resuming_failed_reprocess_waits_and_recovers(self):
        """Process task resuming a failed reprocess run hits 412: parks on the run's operation and resumes it."""
        import time as _time

        # Four consecutive 412 for the reprocess task (three automatic retries
        # then the terminal ASR_ACCESS_RESTRICTED failure with the recovery
        # point kept), then a 412 for the ordinary process task that resumes
        # the failed reprocess run and parks on the run's own operation, and
        # finally the successful query of the resumed attempt.
        session, audio, pipeline, manager, worker, stats = self._build(
            script=["412", "412", "412", "412", "412", "success"], poll_limit=6)
        clock = {"now": _time.time()}
        worker, sleep = self._fake_clock_worker(manager, pipeline, clock)
        with self._patches(manager, pipeline), patch("services.processing_task_service.time.sleep", side_effect=sleep):
            worker.start()
            try:
                reprocess_task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                worker.enqueue(reprocess_task["id"])
                for retry_count, expected_delay in ((1, 10.0), (2, 20.0), (3, 30.0)):
                    self.assertTrue(self._wait_for(
                        lambda: (self.tasks.get(reprocess_task["id"]) or {}).get("status") == "waiting_retry",
                        timeout=30.0))
                    parked = self.tasks.get(reprocess_task["id"])
                    self.assertEqual(parked["waiting_retry"]["retry_count"], retry_count)
                    self.assertEqual(parked["waiting_retry"]["delay_seconds"], expected_delay)
                    self.assertEqual(parked["waiting_retry"]["next_at"],
                                     parked["waiting_retry"]["requested_at"] + expected_delay)
                    clock["now"] = float(parked["waiting_retry"]["requested_at"])
                    clock["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                    self.assertTrue(self._wait_for(
                        lambda: (self.tasks.get(reprocess_task["id"]) or {}).get("status") != "waiting_retry",
                        timeout=30.0))
                self.assertTrue(self._wait_for(
                    lambda: (self.tasks.get(reprocess_task["id"]) or {}).get("status") == "failed", timeout=30.0))
                failed = self.tasks.get(reprocess_task["id"])
                attempt = read_manifest(self.root, self.identity)["latest_attempt"]
                self.assertEqual((failed["error"]["code"], attempt["status"], attempt["operation"]),
                                 ("ASR_ACCESS_RESTRICTED", "failed", "reprocess"))
                self.assertEqual(attempt["run_id"], failed["run_id"])
                self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
                self.assertEqual(session.polls, ["task-2"] * 4)

                # The fake clock ran ahead of wall time during the reprocess
                # retries; the next deferral anchors next_at on real wall time.
                clock["now"] = _time.time()
                process_task, _ = self.tasks.create_or_get_active("owner", self.source, operation="process")
                self.assertNotEqual(process_task["id"], reprocess_task["id"])
                worker.enqueue(process_task["id"])
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(process_task["id"]) or {}).get("status") == "waiting_retry",
                                               timeout=30.0))
                parked = self.tasks.get(process_task["id"])
                waiting = parked["waiting_retry"]
                self.assertEqual((parked["operation"], waiting["operation"], waiting["run_id"], waiting["remote_task_id"]),
                                 ("process", "reprocess", failed["run_id"], "task-2"))
                self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
                self.assertEqual(session.polls, ["task-2"] * 5)
                # The deferral anchors next_at on real wall time: move the fake
                # clock to that same instant before it is advanced further, so
                # the worker's own loop does not claim the task early.
                clock["now"] = float(waiting["requested_at"])
                self.assertFalse(self._wait_for(lambda: self.tasks.get(process_task["id"])["status"] != "waiting_retry",
                                                timeout=0.2))
                clock["now"] = float(waiting["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: self.tasks.get(process_task["id"])["status"] == "completed",
                                               timeout=30.0))
            finally:
                worker.stop()
        finished = self.tasks.get(process_task["id"])
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual((finished["run_id"], finished["error"]), (failed["run_id"], None))
        self.assertEqual((manifest["latest_attempt"]["run_id"], manifest["latest_attempt"]["operation"],
                          manifest["latest_attempt"]["status"]), (failed["run_id"], "reprocess", "completed"))
        self.assertEqual(manifest["active_result"]["run_id"], failed["run_id"])
        # One upload, one extraction, the same remote task queried throughout.
        self.assertEqual((stats["replay_fetches"](), stats["extractions"](), stats["uploads"](), stats["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2"] * 6)
        self.assertIn("新笔记", note_service.read_notes()[0]["content"])

    def test_412_resume_rejects_a_run_whose_operation_differs_from_the_waiting_record(self):
        """The operation recorded when parked must match the run's operation: a mismatch fails closed."""
        from services.lecture_manifest_service import staging_dir
        from services.lecture_recovery_service import write_recovery

        task, run_id = self._running_task_with_remote()
        waiting = self._defer(task, self._restricted_exc())
        self.assertEqual(waiting["operation"], "reprocess")
        self.assertEqual(waiting["run_id"], run_id)
        # The manifest run now claims another operation: the parked record cannot confirm it.
        write_recovery(staging_dir(self.root, run_id), {
            "schema_version": 1, "identity": self.identity, "run_id": run_id,
            "remote_task": {"task_id": "remote-task-1"}, "submission": "submitted",
        }, self.identity, run_id)
        with self.assertRaises(Exception) as raised:
            self.processing.process(
                self.root, self.identity, operation="process", retry_run_id=run_id,
                waiting_state={**waiting, "operation": "regenerate"},
                pipeline=lambda *_args, **_kwargs: self.fail("pipeline must not run for a conflicting operation"),
                sync_note=self._sync_note, find_note=self._find_note, artifact_builder=self._artifacts,
            )
        details = getattr(raised.exception, "task_error", None) or {}
        self.assertEqual(details.get("code"), "ASR_RECOVERY_CONFLICT")

    def test_412_resume_reading_while_claimed_before_lock_does_not_mark_interrupted(self):
        """Claimed by the worker (running again) but not yet holding the run lock: still processing, never interrupted."""
        from routes import look_routes

        session, audio, state = self._park_task()
        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
            finally:
                state["worker"].stop()
        run_id = parked["run_id"]
        waiting = parked["waiting_retry"]
        claimed = self.tasks.claim_waiting_retry(parked["id"], now=float(waiting["next_at"]) + 1, token=waiting["token"])
        self.assertEqual(claimed["status"], "running")
        self.assertIsInstance(claimed.get("waiting_retry"), dict)
        self.assertFalse(self.processing.is_processing(self.identity))
        with patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
             patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("routes.look_routes.read_users", return_value=[]):
            payload = look_routes.lecture_result_payload_for_output(
                self.root, "owner", "course", "lecture", "account", recover_note=False)
        self.assertTrue(payload["is_running"])
        self.assertEqual(payload["latest_attempt"]["status"], "processing")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["status"], "processing")
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertNotIn("error", manifest["latest_attempt"])

    def test_412_first_suspend_window_read_keeps_manifest_processing(self):
        """First suspend: the waiting record is persisted before the run lock is released; a lecture read during the suspend never writes interrupted."""
        from routes import look_routes

        session, audio, state = self._park_task(hold_first_suspend=True)
        observed = {}
        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                state["worker"].enqueue(task["id"])
                # The real pipeline reached its first 412 deferral and is held
                # inside the run lock, before the waiting record is written.
                self.assertTrue(state["at_suspend"].wait(5.0))
                observed["lock_held_before_write"] = self.processing.is_processing(self.identity)
                observed["record_before_write"] = (self.tasks.get(task["id"]) or {}).get("waiting_retry") or {}
                # A lecture read right now must not write the attempt as
                # interrupted (the run lock is still held, task is running).
                with patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
                     patch("routes.look_routes._lecture_processing", self.processing), \
                     patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
                     patch("routes.look_routes.read_users", return_value=[]):
                    observed["during_suspend"] = look_routes.lecture_result_payload_for_output(
                        self.root, "owner", "course", "lecture", "account", recover_note=False)
                observed["manifest_during_suspend"] = read_manifest(self.root, self.identity)["latest_attempt"]
                state["resume_suspend"].set()
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("status") == "waiting_retry"))
            finally:
                state["resume_suspend"].set()
                state["worker"].stop()
        parked = self.tasks.get(task["id"])
        run_id = parked["run_id"]
        # The waiting record is persisted while the run lock is still held:
        # the record is already on the running task before the lock is released.
        self.assertTrue(observed["lock_held_before_write"])
        self.assertTrue(state["lock_held_at_write"])
        persisted = state["waiting_at_write"]
        self.assertEqual((persisted.get("retry_count"), persisted.get("remote_task_id")), (1, "task-2"))
        self.assertEqual(persisted.get("next_at"), persisted.get("requested_at", 0) + 10.0)
        self.assertEqual(persisted.get("next_at"), parked["waiting_retry"].get("next_at"))
        # The record persisted under the lock is the one the worker parks
        # with: the worker does not defer a second time (no new token).
        self.assertIsNone(state["parked_token"])
        self.assertTrue(parked["waiting_retry"].get("token"))
        self.assertTrue(observed["during_suspend"]["is_running"])
        self.assertEqual(observed["manifest_during_suspend"]["status"], "processing")
        self.assertEqual(observed["manifest_during_suspend"]["run_id"], run_id)
        # The record handed over under the lock is the one persisted: same
        # remote task binding, retry count and delay.
        waiting = parked["waiting_retry"]
        self.assertEqual((waiting["remote_task_id"], waiting["retry_count"], waiting["delay_seconds"]),
                         ("task-2", 1, 10.0))
        self.assertEqual((waiting["run_id"], waiting["task_id"]), (run_id, parked["id"]))
        # The waiting record is persisted before the run lock is released:
        # once the worker parked the task the lock is free and a lecture read
        # still sees the waiting task as running (never interrupted).
        self.assertFalse(self.processing.is_processing(self.identity))
        with patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
             patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("routes.look_routes.read_users", return_value=[]):
            payload = look_routes.lecture_result_payload_for_output(
                self.root, "owner", "course", "lecture", "account", recover_note=False)
        self.assertTrue(payload["is_running"])
        self.assertEqual(payload["latest_attempt"]["status"], "processing")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["status"], "processing")
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertNotIn("error", manifest["latest_attempt"])

    def test_412_first_suspend_read_with_task_list_failure_never_writes_interrupted(self):
        """Concurrent barrier: before the waiting record is written the run lock is still held, so a lecture read whose task list fails (OSError) still sees the lecture as running."""
        import threading
        from routes import look_routes

        session, audio, state = self._park_task(hold_first_suspend=True)
        observed = {}
        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                state["worker"].enqueue(task["id"])
                self.assertTrue(state["at_suspend"].wait(5.0))
                # The run lock is still held by the worker thread and the task
                # is still running (the worker has not parked it yet).
                self.assertTrue(self.processing.is_processing(self.identity))
                started = threading.Event()

                def read_with_failing_task_list():
                    failing = SimpleNamespace(list_owned=lambda _user: (_ for _ in ()).throw(OSError("task list unavailable")))
                    with patch("routes.look_routes.get_processing_task_service", return_value=failing), \
                         patch("routes.look_routes._lecture_processing", self.processing), \
                         patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
                         patch("routes.look_routes.read_users", return_value=[]):
                        started.set()
                        observed["payload"] = look_routes.lecture_result_payload_for_output(
                            self.root, "owner", "course", "lecture", "account", recover_note=False)

                reader = threading.Thread(target=read_with_failing_task_list)
                reader.start()
                self.assertTrue(started.wait(5.0))
                reader.join(5.0)
                self.assertFalse(reader.is_alive())
                self.assertTrue(observed["payload"]["is_running"])
                self.assertEqual(observed["payload"]["latest_attempt"]["status"], "processing")
                manifest = read_manifest(self.root, self.identity)
                self.assertEqual(manifest["latest_attempt"]["status"], "processing")
                self.assertNotIn("error", manifest["latest_attempt"])
                state["resume_suspend"].set()
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("status") == "waiting_retry"))
            finally:
                state["resume_suspend"].set()
                state["worker"].stop()
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["status"], "processing")
        self.assertEqual(manifest["latest_attempt"]["run_id"], self.tasks.get(task["id"])["run_id"])

    def test_412_first_suspend_handover_read_failure_after_lock_release_writes_once(self):
        """Barrier after the lock is released and before the worker handles the DeferredRetry signal.

        The waiting_retry status (with token) is persisted in one write under the
        run lock. Between the lock release and the worker waking its scheduler a
        lecture read whose task list fails (OSError) still must not write the
        attempt as interrupted, and the worker must not write the waiting record
        a second time.
        """
        import threading
        from routes import look_routes
        from services.bcut_asr_service import DeferredRetry

        session, audio, state = self._park_task(hold_first_suspend=True)
        observed = {}
        # The worker keeps the processor it was built with, so the barrier wraps
        # that callable directly: after DeferredRetry was raised the run lock is
        # already released and the worker has not yet handled the signal (woken
        # its scheduler).
        at_barrier = threading.Event()
        release_barrier = threading.Event()
        real_process = state["worker"].processor

        def gated_process(task, report):
            try:
                return real_process(task, report)
            except DeferredRetry as deferred:
                observed["delivered"] = getattr(deferred, "delivered", False)
                at_barrier.set()
                release_barrier.wait(10.0)
                raise

        state["worker"].processor = gated_process
        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()

            real_record = self.tasks.record_waiting_retry
            real_write = self.tasks._write
            record_writes = []

            def counting_write(tasks):
                for item in tasks:
                    if isinstance(item.get("waiting_retry"), dict) and item.get("status") == "waiting_retry":
                        record_writes.append((item["id"], item["status"], item["waiting_retry"].get("token")))
                return real_write(tasks)

            def counting_record(task_id, waiting):
                result = real_record(task_id, waiting)
                observed["lock_held_at_write"] = self.processing.is_processing(self.identity)
                observed["persisted_at_write"] = self.tasks.get(task_id)
                return result

            self.tasks.record_waiting_retry = counting_record
            self.tasks._write = counting_write
            try:
                task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                state["worker"].enqueue(task["id"])
                self.assertTrue(state["at_suspend"].wait(10.0))
                # Still inside the run lock, before the deferral record is written.
                observed["record_before_write"] = (self.tasks.get(task["id"]) or {}).get("waiting_retry")
                state["resume_suspend"].set()
                self.assertTrue(at_barrier.wait(10.0))
                # Lock released, worker not yet handling the signal.
                self.assertFalse(self.processing.is_processing(self.identity))
                # A lecture read whose task list raises OSError must not write
                # the manifest as interrupted.
                failing = SimpleNamespace(list_owned=lambda _user: (_ for _ in ()).throw(OSError("task list unavailable")))
                with patch("routes.look_routes.get_processing_task_service", return_value=failing), \
                     patch("routes.look_routes._lecture_processing", self.processing), \
                     patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
                     patch("routes.look_routes.read_users", return_value=[]):
                    observed["payload"] = look_routes.lecture_result_payload_for_output(
                        self.root, "owner", "course", "lecture", "account", recover_note=False)
                observed["manifest_at_barrier"] = read_manifest(self.root, self.identity)["latest_attempt"]
                observed["task_at_barrier"] = self.tasks.get(task["id"])
                release_barrier.set()
                self.assertTrue(self._wait_for(lambda: (self.tasks.get(task["id"]) or {}).get("status") == "waiting_retry"))
            finally:
                release_barrier.set()
                state["worker"].stop()
        persisted = observed["persisted_at_write"]
        # One write under the run lock persists the complete waiting_retry status
        # with its token; the worker's wake does not write it again.
        self.assertNotIn("next_at", observed["record_before_write"] or {})
        self.assertTrue(observed["delivered"])
        self.assertTrue(observed["lock_held_at_write"])
        self.assertEqual(persisted["status"], "waiting_retry")
        self.assertTrue(persisted["waiting_retry"].get("token"))
        self.assertEqual(len(record_writes), 1)
        self.assertEqual(record_writes[0], (persisted["id"], "waiting_retry", persisted["waiting_retry"]["token"]))
        parked = self.tasks.get(persisted["id"])
        self.assertEqual(parked["waiting_retry"]["token"], persisted["waiting_retry"]["token"])
        # The read during the barrier (task list unreadable) never wrote
        # interrupted: ownership is unknown, so the attempt stays processing.
        self.assertEqual(observed["payload"]["latest_attempt"]["status"], "processing")
        self.assertNotIn("error", observed["payload"]["latest_attempt"])
        self.assertEqual(observed["manifest_at_barrier"]["status"], "processing")
        self.assertEqual(observed["task_at_barrier"]["status"], "waiting_retry")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["status"], "processing")
        self.assertEqual(manifest["latest_attempt"]["run_id"], parked["run_id"])
        # A later read with the task list available sees the waiting task as running.
        with patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
             patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("routes.look_routes.read_users", return_value=[]):
            payload = look_routes.lecture_result_payload_for_output(
                self.root, "owner", "course", "lecture", "account", recover_note=False)
        self.assertTrue(payload["is_running"])
        self.assertEqual(payload["latest_attempt"]["status"], "processing")
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](), state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2"])

    def test_412_orphaned_processing_attempt_with_empty_task_table_is_marked_interrupted(self):
        """No run lock and the task table reads successfully but has no owner: the read marks the attempt interrupted in the response and the manifest."""
        from routes import look_routes

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=2)
        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
            finally:
                state["worker"].stop()
        # Nobody owns the run anymore: no run lease, and the persisted task table
        # is empty (e.g. the task record was lost).
        self.assertFalse(self.processing.is_processing(self.identity))
        self.tasks.path.write_text("[]", encoding="utf-8")
        self.assertEqual(self.tasks.list_owned("owner"), [])
        with patch("routes.look_routes.get_processing_task_service", return_value=self.tasks), \
             patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("routes.look_routes.read_users", return_value=[]):
            payload = look_routes.lecture_result_payload_for_output(
                self.root, "owner", "course", "lecture", "account", recover_note=False)
        self.assertEqual(payload["status"], "interrupted")
        self.assertEqual(payload["processing_status"], "interrupted")
        self.assertEqual(payload["latest_attempt"]["status"], "interrupted")
        self.assertFalse(payload["is_running"])
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["status"], "interrupted")
        self.assertEqual(manifest["latest_attempt"]["run_id"], parked["run_id"])
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](), state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))

    def test_412_claimed_then_restart_open_page_and_retry_resumes_original_task(self):
        """Claimed by the worker, process exits: restart + lecture page read + task-center retry resumes the same remote task.

        The restarted task service is bound to the routes and cache refresh
        before ``recover_interrupted()`` runs, so the recovery refresh, the
        lecture page read, the task-center retry and the worker all share the
        same restarted instance (not the runtime default task table). The
        manifest is explicitly set to ``interrupted`` to cover the branch where
        the user first reads the lecture page after the claimed task was
        marked interrupted.
        """
        from routes import look_routes
        from services.lecture_manifest_service import read_manifest, update_attempt
        from services.processing_task_service import ProcessingTaskService

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=2)
        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
            finally:
                state["worker"].stop()
        run_id = parked["run_id"]
        waiting = parked["waiting_retry"]
        # The worker claims the due retry (status running, waiting record kept)
        # and the process exits before the pipeline takes the run lease again.
        claimed = self.tasks.claim_waiting_retry(parked["id"], now=float(waiting["next_at"]) + 1, token=waiting["token"])
        self.assertEqual(claimed["status"], "running")
        self.assertIsInstance(claimed.get("waiting_retry"), dict)
        # Restart: a fresh task service reads the same task table. Bind it to
        # the routes (and therefore the cache refresh) BEFORE recover_interrupted
        # so recovery, the lecture page read, the task-center retry and the
        # worker all use the restarted instance.
        restarted = ProcessingTaskService(self.tasks.path)
        with patch("routes.look_routes.get_processing_task_service", return_value=restarted), \
             patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("routes.look_routes.read_users", return_value=[]), \
             patch("routes.look_routes.get_tongji_account_service", return_value=state["manager"]), \
             patch("routes.look_routes.current_look_lecture_access_detail",
                   return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
             patch("routes.look_routes.look_note_metadata", return_value={}):
            recovered = restarted.recover_interrupted()
            self.assertEqual([item["id"] for item in recovered], [parked["id"]])
            self.assertEqual(restarted.get(parked["id"])["status"], "interrupted")
            # Explicitly cover the already-interrupted manifest branch: the
            # recovery refresh may have projected processing; force the
            # manifest to interrupted and verify the page read keeps the task
            # resumable without rewriting it as interrupted.
            manifest = read_manifest(self.root, self.identity)
            latest = manifest["latest_attempt"]
            update_attempt(self.root, self.identity, latest, status="interrupted",
                           error={"code": "PROCESSING_INTERRUPTED"})
            self.assertEqual(read_manifest(self.root, self.identity)["latest_attempt"]["status"], "interrupted")
            # The user opens the lecture page: the task is interrupted and its
            # waiting record is kept, so the page reports the attempt as
            # running (not failed) and does not overwrite the manifest.
            payload = look_routes.lecture_result_payload_for_output(
                self.root, "owner", "course", "lecture", "account", recover_note=False)
            self.assertTrue(payload["is_running"])
            self.assertEqual(payload["latest_attempt"]["status"], "interrupted")
            self.assertEqual(read_manifest(self.root, self.identity)["latest_attempt"]["status"], "interrupted")
            # The user retries from the task center: the retry goes through the
            # task-center HTTP route (POST /api/tasks/<task_id>/retry), which
            # enqueues the same task on the restarted worker. The same task,
            # run and remote task id are kept and the original remote task is
            # queried again; no new run, no new replay fetch, upload or task.
            from flask import Flask
            from routes.task_routes import task_bp
            worker, sleep = self._fake_clock_worker(state["manager"], state["pipeline"], state["clock"], tasks=restarted)
            app = Flask(__name__)
            app.config.update(TESTING=True, SECRET_KEY="task-route-test")
            app.register_blueprint(task_bp)
            client = app.test_client()
            with client.session_transaction() as session_data:
                session_data.update(user_id="owner", username="owner", display_name="Owner")
            with patch("services.processing_task_service.time.sleep", side_effect=sleep), \
                 patch("routes.look_routes.get_processing_task_service", return_value=restarted), \
                 patch("routes.look_routes.LecturePipeline", return_value=state["pipeline"]), \
                 patch("routes.look_routes._lecture_processing", self.processing), \
                 patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
                 patch("routes.look_routes.read_users", return_value=[]), \
                 patch("routes.look_routes.get_tongji_account_service", return_value=state["manager"]), \
                 patch("routes.look_routes.look_note_metadata", return_value={}), \
                 patch("services.llm_settings_service.get_llm_settings_service",
                       return_value=SimpleNamespace(connection_config=lambda _user: {})), \
                 patch("routes.task_routes.current_user_id", return_value="owner"), \
                 patch("routes.task_routes.get_processing_task_service", return_value=restarted), \
                 patch("routes.task_routes.enqueue_processing_task", side_effect=worker.enqueue):
                response = client.post("/api/tasks/%s/retry" % parked["id"])
                self.assertEqual(response.status_code, 202, response.get_data(as_text=True))
                retried = response.get_json()["data"]
                self.assertEqual(retried["id"], parked["id"])
                self.assertEqual(retried["run_id"], run_id)
                self.assertEqual(retried["waiting_retry"]["remote_task_id"], "task-2")
                worker.start()
                try:
                    self.assertTrue(self._wait_for(lambda: restarted.get(parked["id"])["status"] == "completed"))
                finally:
                    worker.stop()
        finished = restarted.get(parked["id"])
        self.assertEqual((finished["status"], finished["run_id"]), ("completed", run_id))
        self.assertEqual(finished["id"], parked["id"])
        # No re-fetch, no re-upload, no new task: one replay fetch, extraction,
        # upload and task creation; task-2 queried twice (the original claim
        # query and the resume query).
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](), state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual((manifest["latest_attempt"]["run_id"], manifest["latest_attempt"]["status"]),
                         (run_id, "completed"))
        self.assertIn("新笔记", note_service.read_notes()[0]["content"])

    def test_412_resume_never_writes_interrupted_and_reuses_the_original_attempt(self):
        """A matching deferred resume goes straight to the original attempt: no interrupted write, no create_attempt."""
        from services import lecture_processing_service as lps

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=2)
        writes = []
        real_update = lps.update_attempt

        def tracking_update(root, identity, attempt, **kwargs):
            writes.append((attempt.get("run_id"), kwargs.get("status")))
            return real_update(root, identity, attempt, **kwargs)

        with self._patches(state["manager"], state["pipeline"]), \
                patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]), \
                patch.object(lps, "interrupt_attempt", side_effect=AssertionError("interrupt_attempt must not run on a deferred resume")), \
                patch.object(lps, "update_attempt", side_effect=tracking_update):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                state["clock"]["now"] = float(parked["waiting_retry"]["requested_at"])
                self.assertFalse(any(status == "interrupted" for _run, status in writes))
                state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: self.tasks.get(parked["id"])["status"] == "completed"))
            finally:
                state["worker"].stop()
        self.assertFalse(any(status == "interrupted" for _run, status in writes))
        self.assertTrue(all(run == run_id for run, _status in writes))
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](), state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(len(session.polls), 2)
        self.assertTrue(all(task_id == "task-2" for task_id in session.polls))
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertEqual(manifest["latest_attempt"]["status"], "completed")

    def _restart_and_retry_to_completion(self, parked, state, *, before_retry=None, expect_status="completed"):
        """Simulate a restart, then run the task-center retry to completion.

        A fresh task service bound to the routes runs ``recover_interrupted()``,
        the retry goes through the task-center HTTP route and the new worker
        executes it inside the same patch context. Returns the restarted task
        service, the recovery result and the retry response payload.
        """
        from flask import Flask
        from routes.task_routes import task_bp
        from services.processing_task_service import ProcessingTaskService

        restarted = ProcessingTaskService(self.tasks.path)
        with patch("routes.look_routes.get_processing_task_service", return_value=restarted), \
             patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("routes.look_routes.read_users", return_value=[]), \
             patch("routes.look_routes.get_tongji_account_service", return_value=state["manager"]), \
             patch("routes.look_routes.current_look_lecture_access_detail",
                   return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
             patch("routes.look_routes.look_note_metadata", return_value={}):
            recovered = restarted.recover_interrupted()
            if before_retry:
                before_retry(restarted)
            worker, sleep = self._fake_clock_worker(state["manager"], state["pipeline"], state["clock"], tasks=restarted)
            app = Flask(__name__)
            app.config.update(TESTING=True, SECRET_KEY="task-route-test")
            app.register_blueprint(task_bp)
            client = app.test_client()
            with client.session_transaction() as session_data:
                session_data.update(user_id="owner", username="owner", display_name="Owner")
            try:
                with patch("services.processing_task_service.time.sleep", side_effect=sleep), \
                     patch("routes.look_routes.get_processing_task_service", return_value=restarted), \
                     patch("routes.look_routes.LecturePipeline", return_value=state["pipeline"]), \
                     patch("routes.look_routes._lecture_processing", self.processing), \
                     patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
                     patch("routes.look_routes.read_users", return_value=[]), \
                     patch("routes.look_routes.get_tongji_account_service", return_value=state["manager"]), \
                     patch("routes.look_routes.look_note_metadata", return_value={}), \
                     patch("services.llm_settings_service.get_llm_settings_service",
                           return_value=SimpleNamespace(connection_config=lambda _user: {})), \
                     patch("routes.task_routes.current_user_id", return_value="owner"), \
                     patch("routes.task_routes.get_processing_task_service", return_value=restarted), \
                     patch("routes.task_routes.enqueue_processing_task", side_effect=worker.enqueue):
                    response = client.post("/api/tasks/%s/retry" % parked["id"])
                    self.assertEqual(response.status_code, 202, response.get_data(as_text=True))
                    retried = response.get_json()["data"]
                    worker.start()
                    self.assertTrue(self._wait_for(
                        lambda: (restarted.get(parked["id"]) or {}).get("status") == expect_status))
            finally:
                worker.stop()
        return restarted, recovered, retried

    def test_412_checkpoint_exit_before_promotion_first_retry_completes(self):
        """The process exits right after the transcription checkpoint is persisted.

        The remote wait is over at that boundary, but the interrupted task
        still carries the residual waiting record. The first task-center retry
        resumes the same run from the staging checkpoint and completes: no
        replay fetch, extraction, upload, task creation or result query.
        """
        from services.lecture_manifest_service import staging_dir
        from services.lecture_recovery_service import read_recovery_state

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        boundary = {"crashed": False}
        real_clear = self.tasks.clear_waiting_retry

        def exit_at_checkpoint(task_id):
            boundary["crashed"] = True
            raise SystemExit("process exit at the transcription checkpoint boundary")

        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                self.tasks.clear_waiting_retry = exit_at_checkpoint
                state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: boundary["crashed"]))
                self.assertTrue(self._wait_for(
                    lambda: (staging_dir(self.root, run_id) / "transcript.json").is_file()))
            finally:
                self.tasks.clear_waiting_retry = real_clear
                state["worker"].stop()
        # Exit state: the checkpoint is on disk with the remote task cleared,
        # while the task record still carries the residual waiting record.
        recovery, recovery_state = read_recovery_state(staging_dir(self.root, run_id), self.identity, run_id)
        self.assertEqual(recovery_state, "ok")
        self.assertTrue(recovery.get("transcript"))
        self.assertFalse(recovery.get("remote_task"))
        crashed = self.tasks.get(parked["id"])
        self.assertEqual(crashed["status"], "running")
        self.assertEqual(crashed["waiting_retry"]["remote_task_id"], "task-2")
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])

        restarted, recovered, retried = self._restart_and_retry_to_completion(parked, state)
        self.assertEqual([(item["id"], item["status"]) for item in recovered], [(parked["id"], "interrupted")])
        self.assertEqual(retried["id"], parked["id"])
        self.assertEqual(retried["run_id"], run_id)
        self.assertEqual(retried["waiting_retry"]["remote_task_id"], "task-2")
        finished = restarted.get(parked["id"])
        self.assertEqual((finished["status"], finished["run_id"]), ("completed", run_id))
        self.assertEqual(finished["note_id"], "original-note")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual((manifest["latest_attempt"]["run_id"], manifest["latest_attempt"]["status"]),
                         (run_id, "completed"))
        self.assertEqual((manifest["active_result"]["run_id"], manifest["active_result"]["note_id"]),
                         (run_id, "original-note"))
        # The recovery consumed the local checkpoint only: the remote task was
        # queried exactly twice (the restricted query and the successful one)
        # and nothing was fetched, extracted, uploaded or created again.
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])
        self.assertIn("新笔记", note_service.read_notes()[0]["content"])

    def test_412_exit_after_promotion_before_publish_first_retry_completes(self):
        """The process exits after promotion but before the formal publication.

        The residual waiting record was already cleared at the transcription
        checkpoint boundary, so the interrupted task is retried without one
        and the first retry publishes the promoted generation with the
        original run and note id; the old note stays readable before it.
        """
        from services import lecture_processing_service as lps
        from services.lecture_manifest_service import generation_dir, staging_dir

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        promoted = {"exited": False}
        real_promote = lps.promote_staging_generation

        def promote_then_exit(root, run_id):
            real_promote(root, run_id)
            promoted["exited"] = True
            raise SystemExit("process exit after promotion, before publish")

        with self._patches(state["manager"], state["pipeline"]), \
                patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]), \
                patch.object(lps, "promote_staging_generation", side_effect=promote_then_exit):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: promoted["exited"]))
            finally:
                state["worker"].stop()
        # Exit state: the generation is promoted (staging consumed) and the
        # waiting record was cleared at the checkpoint boundary.
        self.assertFalse(staging_dir(self.root, run_id).is_dir())
        self.assertTrue(generation_dir(self.root, run_id).is_dir())
        crashed = self.tasks.get(parked["id"])
        self.assertEqual(crashed["status"], "running")
        self.assertIsNone(crashed.get("waiting_retry"))
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])

        restarted, _recovered, retried = self._restart_and_retry_to_completion(parked, state)
        self.assertEqual(retried["id"], parked["id"])
        self.assertEqual(retried["run_id"], run_id)
        finished = restarted.get(parked["id"])
        self.assertEqual((finished["status"], finished["run_id"]), ("completed", run_id))
        self.assertEqual(finished["note_id"], "original-note")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual((manifest["latest_attempt"]["run_id"], manifest["latest_attempt"]["status"]),
                         (run_id, "completed"))
        self.assertEqual((manifest["active_result"]["run_id"], manifest["active_result"]["note_id"]),
                         (run_id, "original-note"))
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])
        self.assertIn("新笔记", note_service.read_notes()[0]["content"])

    def test_412_promoted_generation_with_residual_waiting_record_publishes_without_asr(self):
        """A resumed run that exits after promotion keeps its waiting record.

        The second resume validates the promoted generation under the lecture
        lock and publishes it directly: no pipeline restart, no ASR call, and
        the original run id and note id are kept.
        """
        from services import lecture_processing_service as lps
        from services.lecture_manifest_service import generation_dir, staging_dir

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        boundary = {"crashed": False}
        promoted = {"exited": False}
        real_clear = self.tasks.clear_waiting_retry
        real_promote = lps.promote_staging_generation

        def exit_at_checkpoint(task_id):
            boundary["crashed"] = True
            raise SystemExit("process exit at the transcription checkpoint boundary")

        def promote_then_exit(root, run_id):
            real_promote(root, run_id)
            promoted["exited"] = True
            raise SystemExit("process exit after promotion, before publish")

        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                waiting = dict(parked["waiting_retry"])
                self.tasks.clear_waiting_retry = exit_at_checkpoint
                state["clock"]["now"] = float(waiting["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: boundary["crashed"]))
            finally:
                self.tasks.clear_waiting_retry = real_clear
                state["worker"].stop()

        def run_pipeline(stage, checkpoint, report_stage, **_kwargs):
            return state["pipeline"].process(object(), "course", "lecture", stage, metadata=self.identity,
                                             resume_transcript=checkpoint, stage_reporter=report_stage,
                                             operation="reprocess")

        # First retry (direct service resume): the staging checkpoint continues
        # the same run and exits again after promotion, before publication.
        with patch.object(lps, "promote_staging_generation", side_effect=promote_then_exit):
            with self.assertRaises(SystemExit):
                self.processing.process(
                    self.root, self.identity, operation="reprocess", retry_run_id=run_id, waiting_state=waiting,
                    pipeline=run_pipeline, sync_note=self._sync_note, find_note=self._find_note,
                    artifact_builder=self._artifacts,
                )
        self.assertTrue(promoted["exited"])
        self.assertFalse(staging_dir(self.root, run_id).is_dir())
        self.assertTrue(generation_dir(self.root, run_id).is_dir())
        # The waiting record was never cleared (no task-service hook on the
        # direct resume), so the next resume still carries it.
        self.assertEqual(self.tasks.get(parked["id"])["waiting_retry"]["remote_task_id"], "task-2")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])

        previous = read_manifest(self.root, self.identity)
        on_stage_change = Mock()
        on_stage_change.on_waiting_retry_cleared.side_effect = lambda: self.tasks.clear_waiting_retry(parked["id"])
        before_publish = Mock()
        kwargs = dict(
            operation="reprocess", retry_run_id=run_id, waiting_state=waiting,
            pipeline=lambda *_args, **_kwargs: self.fail("promoted generation must not rerun the pipeline"),
            sync_note=self._sync_note, find_note=self._find_note, artifact_builder=self._artifacts,
            on_stage_change=on_stage_change, before_publish=before_publish,
        )
        with self.assertRaises(ProcessingFailure) as raised:
            self.processing.process(self.root, self.identity, allow_waiting_resume=lambda _run_id: False, **kwargs)
        self.assertEqual(raised.exception.task_error["code"], "ASR_RECOVERY_CONFLICT")
        self.assertEqual(read_manifest(self.root, self.identity), previous)
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertEqual(self.tasks.get(parked["id"])["waiting_retry"]["remote_task_id"], "task-2")
        on_stage_change.on_waiting_retry_cleared.assert_not_called()
        before_publish.assert_not_called()

        claim = Mock(side_effect=lambda candidate: (
            candidate == run_id and self.tasks.get(parked["id"])["waiting_retry"]["run_id"] == candidate
        ))
        before_publish.side_effect = lambda: self.assertIsNone(self.tasks.get(parked["id"]).get("waiting_retry"))
        manifest, _started = self.processing.process(self.root, self.identity, allow_waiting_resume=claim, **kwargs)
        claim.assert_called_once_with(run_id)
        on_stage_change.on_waiting_retry_cleared.assert_called_once_with()
        before_publish.assert_called_once_with()
        self.assertEqual((manifest["latest_attempt"]["run_id"], manifest["latest_attempt"]["status"]),
                         (run_id, "completed"))
        self.assertEqual((manifest["active_result"]["run_id"], manifest["active_result"]["note_id"]),
                         (run_id, "original-note"))
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])
        self.assertIn("新笔记", note_service.read_notes()[0]["content"])

    def test_412_checkpoint_recovery_clears_waiting_record_before_publish_exit(self):
        """A checkpoint-only resume ends the residual wait before publishing.

        The task record still carries the waiting record when the resume finds
        the verified staging checkpoint: the pipeline reuses it without
        transcribing again, so its own checkpoint hook would never run. The
        wait is ended under the run lock instead; a further exit before
        publication leaves no residual record, and the next retry completes
        from the promoted generation with the original run and note id.
        """
        from services import lecture_processing_service as lps
        from services.lecture_manifest_service import generation_dir, staging_dir
        from services.lecture_recovery_service import read_recovery_state

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        boundary = {"crashed": False}
        promoted = {"exited": False}
        real_clear = self.tasks.clear_waiting_retry
        real_promote = lps.promote_staging_generation

        def exit_at_checkpoint(task_id):
            boundary["crashed"] = True
            raise SystemExit("process exit at the transcription checkpoint boundary")

        def promote_then_exit(root, run_id):
            real_promote(root, run_id)
            promoted["exited"] = True
            raise SystemExit("process exit after promotion, before publish")

        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                waiting = dict(parked["waiting_retry"])
                self.tasks.clear_waiting_retry = exit_at_checkpoint
                state["clock"]["now"] = float(waiting["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: boundary["crashed"]))
                self.assertTrue(self._wait_for(
                    lambda: (staging_dir(self.root, run_id) / "transcript.json").is_file()))
            finally:
                self.tasks.clear_waiting_retry = real_clear
                state["worker"].stop()
        # Exit state: the checkpoint is on disk with the remote task cleared,
        # while the task record still carries the residual waiting record.
        recovery, recovery_state = read_recovery_state(staging_dir(self.root, run_id), self.identity, run_id)
        self.assertEqual(recovery_state, "ok")
        self.assertTrue(recovery.get("transcript"))
        self.assertFalse(recovery.get("remote_task"))
        self.assertEqual(self.tasks.get(parked["id"])["waiting_retry"]["remote_task_id"], "task-2")

        def run_pipeline(stage, checkpoint, report_stage, **_kwargs):
            return state["pipeline"].process(object(), "course", "lecture", stage, metadata=self.identity,
                                             resume_transcript=checkpoint, stage_reporter=report_stage,
                                             operation="reprocess")

        cleared = {"count": 0}

        def on_stage_change(stage, attempt):
            pass

        def clear_waiting_record():
            current = self.tasks.get(parked["id"]) or {}
            if isinstance(current.get("waiting_retry"), dict):
                cleared["count"] += 1
                self.tasks.clear_waiting_retry(parked["id"])

        on_stage_change.on_waiting_retry_cleared = clear_waiting_record

        # First retry: the staging checkpoint is the recovery point. The
        # residual waiting record is cleared under the lock before the run
        # continues, and the process exits again after promotion.
        with patch.object(lps, "promote_staging_generation", side_effect=promote_then_exit):
            with self.assertRaises(SystemExit):
                self.processing.process(
                    self.root, self.identity, operation="reprocess", retry_run_id=run_id, waiting_state=waiting,
                    pipeline=run_pipeline, sync_note=self._sync_note, find_note=self._find_note,
                    artifact_builder=self._artifacts, on_stage_change=on_stage_change,
                )
        self.assertTrue(promoted["exited"])
        self.assertEqual(cleared["count"], 1)
        # The waiting record is already gone before publication: another exit
        # cannot park the task on the consumed remote task again.
        resumed_task = self.tasks.get(parked["id"])
        self.assertIsNone(resumed_task.get("waiting_retry"))
        self.assertEqual(resumed_task["status"], "running")
        self.assertFalse(staging_dir(self.root, run_id).is_dir())
        self.assertTrue(generation_dir(self.root, run_id).is_dir())
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])

        # Second retry: the promoted generation is published; no ASR at all.
        manifest, _started = self.processing.process(
            self.root, self.identity, operation="reprocess", retry_run_id=run_id,
            pipeline=lambda *_args, **_kwargs: self.fail("promoted generation must not rerun the pipeline"),
            sync_note=self._sync_note, find_note=self._find_note, artifact_builder=self._artifacts,
        )
        self.assertEqual((manifest["latest_attempt"]["run_id"], manifest["latest_attempt"]["status"]),
                         (run_id, "completed"))
        self.assertEqual((manifest["active_result"]["run_id"], manifest["active_result"]["note_id"]),
                         (run_id, "original-note"))
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])
        self.assertIn("新笔记", note_service.read_notes()[0]["content"])

    def test_412_checkpoint_exit_after_clear_task_center_retry_completes_from_staging(self):
        """The process exits after the residual wait was cleared but before promotion.

        The interrupted task carries no waiting record, so the first task-center
        retry resumes the same run from the staging transcription checkpoint and
        completes: no replay fetch, extraction, upload, task creation or result
        query of the consumed remote task, and the original run and note id are
        kept.
        """
        from services import lecture_processing_service as lps
        from services.lecture_manifest_service import staging_dir
        from services.lecture_recovery_service import read_recovery_state

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        exited = {"promote": False}
        real_promote = lps.promote_staging_generation

        def exit_before_promotion(root, run_id):
            exited["promote"] = True
            raise SystemExit("process exit after the clear, before promotion")

        with self._patches(state["manager"], state["pipeline"]), \
                patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]), \
                patch.object(lps, "promote_staging_generation", side_effect=exit_before_promotion):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: exited["promote"]))
            finally:
                state["worker"].stop()
        # Exit state: the residual waiting record was cleared at the
        # transcription checkpoint boundary, the staging checkpoint is intact
        # and nothing was promoted yet.
        crashed = self.tasks.get(parked["id"])
        self.assertEqual(crashed["status"], "running")
        self.assertIsNone(crashed.get("waiting_retry"))
        recovery, recovery_state = read_recovery_state(staging_dir(self.root, run_id), self.identity, run_id)
        self.assertEqual(recovery_state, "ok")
        self.assertTrue(recovery.get("transcript"))
        self.assertFalse(recovery.get("remote_task"))
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])

        restarted, recovered, retried = self._restart_and_retry_to_completion(parked, state)
        self.assertEqual([(item["id"], item["status"]) for item in recovered], [(parked["id"], "interrupted")])
        self.assertEqual(retried["id"], parked["id"])
        self.assertEqual(retried["run_id"], run_id)
        self.assertNotIn("waiting_retry", retried)
        finished = restarted.get(parked["id"])
        self.assertEqual((finished["status"], finished["run_id"]), ("completed", run_id))
        self.assertEqual(finished["note_id"], "original-note")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual((manifest["latest_attempt"]["run_id"], manifest["latest_attempt"]["status"]),
                         (run_id, "completed"))
        self.assertEqual((manifest["active_result"]["run_id"], manifest["active_result"]["note_id"]),
                         (run_id, "original-note"))
        # The staging checkpoint was consumed locally only: the remote task was
        # queried exactly twice (the restricted query and the successful one)
        # and nothing was fetched, extracted, uploaded, created or queried again.
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])
        self.assertIn("新笔记", note_service.read_notes()[0]["content"])

    def _exit_after_checkpoint_clear(self):
        """Park, resume and exit after the residual wait was cleared.

        The worker resumes the parked task, the transcription checkpoint ends
        the remote wait (the waiting record is cleared) and the process exits
        right before promotion. Returns ``(session, parked, run_id, state)``.
        """
        from services import lecture_processing_service as lps

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        exited = {"promote": False}

        def exit_before_promotion(root, run_id):
            exited["promote"] = True
            raise SystemExit("process exit after the clear, before promotion")

        with self._patches(state["manager"], state["pipeline"]), \
                patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]), \
                patch.object(lps, "promote_staging_generation", side_effect=exit_before_promotion):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: exited["promote"]))
            finally:
                state["worker"].stop()
        return session, parked, run_id, state

    def _exit_between_commitment_and_clear(self):
        """Park, resume and exit between the commitment and the clear.

        The worker's due claim resumes the parked task; the transcription
        checkpoint commits the run to its local staging checkpoint and the
        process exits right between that commitment and the residual wait
        being cleared. Returns ``(session, parked, run_id, state)``.
        """
        from services.lecture_manifest_service import staging_dir
        from services.lecture_recovery_service import read_recovery_state

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        boundary = {"crashed": False}
        real_clear = self.tasks.clear_waiting_retry

        def exit_between_writes(task_id):
            boundary["crashed"] = True
            raise SystemExit("process exit between commitment and clear")

        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                self.tasks.clear_waiting_retry = exit_between_writes
                state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: boundary["crashed"]))
                self.assertTrue(self._wait_for(
                    lambda: (staging_dir(self.root, run_id) / "transcript.json").is_file()))
            finally:
                self.tasks.clear_waiting_retry = real_clear
                state["worker"].stop()
        # Exit state: the commitment is already persisted while the task
        # record still carries the claimed residual waiting record.
        manifest = read_manifest(self.root, self.identity)
        self.assertTrue(manifest["latest_attempt"].get("checkpoint_commitment"))
        crashed = self.tasks.get(parked["id"])
        self.assertEqual(crashed["status"], "running")
        self.assertEqual(crashed["waiting_retry"]["remote_task_id"], "task-2")
        recovery, recovery_state = read_recovery_state(staging_dir(self.root, run_id), self.identity, run_id)
        self.assertEqual(recovery_state, "ok")
        self.assertTrue(recovery.get("transcript"))
        self.assertFalse(recovery.get("remote_task"))
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        return session, parked, run_id, state

    def _assert_rejected_recovery_keeps_run(self, session, state, parked, run_id, restarted, retried=None):
        """The rejected retry keeps the run, the old result and spends no remote call."""
        if retried is not None:
            self.assertEqual(retried["id"], parked["id"])
            self.assertEqual(retried["run_id"], run_id)
        failed = restarted.get(parked["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        # recover_interrupted() marks the crashed processing attempt as
        # interrupted before the retry; the rejection never rewrote it.
        self.assertEqual(manifest["latest_attempt"]["status"], "interrupted")
        self.assertTrue(manifest["latest_attempt"].get("checkpoint_commitment"))
        self.assertEqual((manifest["active_result"] or {}).get("note_id"), "original-note")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])

    def _assert_rejected_without_remote_or_publish(self, session, state, parked, run_id, restarted, retried):
        """The rejected retry keeps the run, the old result and spends no remote call."""
        self.assertEqual(retried["id"], parked["id"])
        self.assertEqual(retried["run_id"], run_id)
        failed = restarted.get(parked["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertEqual(manifest["latest_attempt"]["status"], "partial")
        self.assertEqual((manifest["active_result"] or {}).get("note_id"), "original-note")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])

    def test_412_checkpoint_damaged_after_clear_task_center_retry_fails_closed(self):
        """A damaged staging checkpoint after the clear must not fall back to ASR.

        The residual waiting record was cleared at the transcription checkpoint
        boundary, so the first task-center retry carries none. The run keeps
        its checkpoint commitment: the damaged staging transcript fails closed
        with ``ASR_RECOVERY_CONFLICT`` — no replay fetch, extraction, upload,
        task creation or result query, no publication, and the old note stays
        readable.
        """
        from services.lecture_manifest_service import staging_dir
        from services.lecture_recovery_service import read_recovery_state

        session, parked, run_id, state = self._exit_after_checkpoint_clear()
        crashed = self.tasks.get(parked["id"])
        self.assertEqual(crashed["status"], "running")
        self.assertIsNone(crashed.get("waiting_retry"))
        stage = staging_dir(self.root, run_id)
        recovery, recovery_state = read_recovery_state(stage, self.identity, run_id)
        self.assertEqual(recovery_state, "ok")
        self.assertTrue(recovery.get("transcript"))
        self.assertFalse(recovery.get("remote_task"))
        # Damage the committed staging transcript payload on disk.
        (stage / "transcript.json").write_text('{"damaged"', encoding="utf-8")

        restarted, recovered, retried = self._restart_and_retry_to_completion(parked, state, expect_status="failed")
        self.assertEqual([(item["id"], item["status"]) for item in recovered], [(parked["id"], "interrupted")])
        self._assert_rejected_without_remote_or_publish(session, state, parked, run_id, restarted, retried)

    def test_412_checkpoint_missing_after_clear_task_center_retry_fails_closed(self):
        """A deleted staging checkpoint after the clear also rejects the retry.

        The manifest summary still carries the transcript digest, so the run
        keeps its checkpoint commitment; without the private record the
        recovery point is missing and the first task-center retry fails closed
        without any remote call or publication.
        """
        from services.lecture_manifest_service import staging_dir

        session, parked, run_id, state = self._exit_after_checkpoint_clear()
        stage = staging_dir(self.root, run_id)
        (stage / "recovery.json").unlink()

        restarted, recovered, retried = self._restart_and_retry_to_completion(parked, state, expect_status="failed")
        self._assert_rejected_without_remote_or_publish(session, state, parked, run_id, restarted, retried)

    def test_412_checkpoint_binding_conflict_after_clear_fails_closed(self):
        """A staged transcript bound to another lecture is not a recovery point.

        The same-run retry without a waiting record validates the checkpoint
        binding under the lecture lock and fails closed before the pipeline
        could discard it: no remote call, no publication, old note readable.
        """
        from services.lecture_manifest_service import staging_dir

        session, parked, run_id, state = self._exit_after_checkpoint_clear()
        stage = staging_dir(self.root, run_id)
        transcript_path = stage / "transcript.json"
        transcript_path.write_text(
            transcript_path.read_text(encoding="utf-8").replace('"course"', '"courss"'), encoding="utf-8")

        with self.assertRaises(ProcessingFailure) as raised:
            self.processing.process(
                self.root, self.identity, operation="reprocess", retry_run_id=run_id,
                pipeline=lambda *_args, **_kwargs: self.fail(
                    "a binding-conflicting checkpoint must not rerun the pipeline"),
                sync_note=self._sync_note, find_note=self._find_note, artifact_builder=self._artifacts,
            )
        self.assertEqual(raised.exception.task_error["code"], "ASR_RECOVERY_CONFLICT")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])

    def test_412_waiting_claim_with_missing_run_binding_fails_closed(self):
        """A waiting record whose task lost its run binding never resumes the run.

        The restarted worker's due claim must verify the persisted run
        binding before resuming: a task record without its run_id is a
        missing claim, so the resume is rejected without clearing the wait,
        creating a run, calling the remote service or publishing.
        """
        from services import lecture_processing_service as lps
        from services.lecture_manifest_service import staging_dir
        from services.storage_service import atomic_write_json

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                # The task record loses its run binding between the park and
                # the due claim (a rebound or damaged persisted record).
                records = read_json_list(self.tasks.path, "tasks unavailable")
                for record in records:
                    if record.get("id") == parked["id"]:
                        record["run_id"] = None
                atomic_write_json(self.tasks.path, records)
                self.assertIsNone(self.tasks.get(parked["id"]).get("run_id"))
                before = read_manifest(self.root, self.identity)
                with patch.object(lps, "create_attempt") as create, patch.object(lps, "complete_attempt") as publish:
                    state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                    self.assertTrue(self._wait_for(lambda: self.tasks.get(parked["id"])["status"] == "failed"))
                    create.assert_not_called()
                    publish.assert_not_called()
            finally:
                state["worker"].stop()
        failed = self.tasks.get(parked["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest, before)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertEqual(failed["waiting_retry"]["token"], parked["waiting_retry"]["token"])
        self.assertEqual((manifest["active_result"] or {}).get("note_id"), "original-note")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertTrue((staging_dir(self.root, run_id) / "recovery.json").is_file())
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2"])

    def test_412_waiting_record_without_token_fails_closed_on_due_claim(self):
        """A waiting record without its persisted token never resumes the run.

        The token is minted under the run lock and persisted with the waiting
        record; the worker's due claim and any resume must use that same
        record. A record whose token was lost or damaged is a missing claim:
        the due resume is rejected without clearing the wait, creating a run,
        calling the remote service or publishing, and the old note stays
        readable.
        """
        from services.lecture_manifest_service import staging_dir
        from services.storage_service import atomic_write_json

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                self.assertTrue(parked["waiting_retry"].get("token"))
                records = read_json_list(self.tasks.path, "tasks unavailable")
                for record in records:
                    if record.get("id") == parked["id"]:
                        record["waiting_retry"].pop("token", None)
                atomic_write_json(self.tasks.path, records)
                self.assertFalse((self.tasks.get(parked["id"])["waiting_retry"] or {}).get("token"))
                state["clock"]["now"] = max(state["clock"]["now"], float(parked["waiting_retry"]["requested_at"]))
                state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: self.tasks.get(parked["id"])["status"] == "failed"))
            finally:
                state["worker"].stop()
        failed = self.tasks.get(parked["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertEqual((manifest["active_result"] or {}).get("note_id"), "original-note")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertTrue((staging_dir(self.root, run_id) / "recovery.json").is_file())
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2"])

    def test_412_parked_record_without_run_or_operation_fails_closed(self):
        """A parked (token-carrying) record without its run or operation is rejected.

        The worker's due claim fails closed when the parked record lost its
        run binding or its operation: the wait is not cleared, no run is
        created, the remote service is not called and nothing is published.
        """
        from services.lecture_manifest_service import staging_dir
        from services.storage_service import atomic_write_json

        for missing in ("run_id", "operation"):
            with self.subTest(missing=missing):
                session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
                with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
                    state["worker"].start()
                    try:
                        parked = self._run_until_waiting(state)
                        run_id = parked["run_id"]
                        self.assertEqual(parked["waiting_retry"]["remote_task_id"], "task-2")
                        # Only the waiting record loses its run binding or its
                        # operation; the task record keeps its run id so the
                        # lecture output directory still resolves.
                        records = read_json_list(self.tasks.path, "tasks unavailable")
                        for record in records:
                            if record.get("id") == parked["id"]:
                                record["waiting_retry"].pop(missing, None)
                        atomic_write_json(self.tasks.path, records)
                        self.assertFalse((self.tasks.get(parked["id"])["waiting_retry"] or {}).get(missing))
                        state["clock"]["now"] = max(state["clock"]["now"], float(parked["waiting_retry"]["requested_at"]))
                        state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                        self.assertTrue(self._wait_for(lambda: self.tasks.get(parked["id"])["status"] == "failed"))
                    finally:
                        state["worker"].stop()
                failed = self.tasks.get(parked["id"])
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
                # The rejected resume neither created a run nor started a new
                # round: the task keeps its run binding and the old result.
                self.assertEqual(failed["run_id"], run_id)
                manifest = read_manifest(self.root, self.identity)
                self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
                self.assertEqual((manifest["active_result"] or {}).get("note_id"), "original-note")
                self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
                self.assertTrue((staging_dir(self.root, run_id) / "recovery.json").is_file())
                self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                                  state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
                self.assertEqual(session.polls, ["task-2"])

    def test_412_poll_budget_only_record_is_not_a_parked_resume(self):
        """A poll-budget-only record is distinct from a parked waiting record.

        The running task's record without a token, run or operation only
        carries the round's poll budget: it is not treated as a parked resume
        and the checkpoint resume completes.
        """
        session, parked, run_id, state = self._exit_after_checkpoint_clear()
        self.tasks.record_poll_state(parked["id"], {"deadline_at": state["clock"]["now"] + 60,
                                                   "poll_attempts": 2, "poll_limit": 3})
        self.assertNotIn("token", self.tasks.get(parked["id"])["waiting_retry"])
        restarted, _recovered, retried = self._restart_and_retry_to_completion(parked, state)
        self.assertEqual(retried["id"], parked["id"])
        self.assertEqual(retried["run_id"], run_id)
        self.assertEqual(restarted.get(parked["id"])["status"], "completed")
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])

    def test_412_committed_retry_missing_task_run_binding_fails_closed_before_attempt(self):
        """A committed retry whose task lost its run binding never creates a run.

        The task record lost its run binding after the retry was admitted and
        before the restarted worker claimed it: the claim check under the
        lecture lock fails before ``create_attempt``, the pipeline or any
        publication; the old note stays readable.
        """
        from services import lecture_processing_service as lps
        from services.processing_task_service import ProcessingTaskService
        from services.storage_service import atomic_write_json

        session, parked, run_id, state = self._exit_after_checkpoint_clear()
        restarted = ProcessingTaskService(self.tasks.path)
        with patch("routes.look_routes.get_processing_task_service", return_value=restarted), \
             patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("routes.look_routes.read_users", return_value=[]), \
             patch("routes.look_routes.get_tongji_account_service", return_value=state["manager"]), \
             patch("routes.look_routes.current_look_lecture_access_detail",
                   return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
             patch("routes.look_routes.look_note_metadata", return_value={}), \
             patch("routes.look_routes.LecturePipeline", return_value=state["pipeline"]), \
             patch("services.llm_settings_service.get_llm_settings_service",
                   return_value=SimpleNamespace(connection_config=lambda _user: {})), \
             patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]), \
             patch.object(lps, "create_attempt",
                          side_effect=AssertionError("a missing claim must not create an attempt")):
            recovered = restarted.recover_interrupted()
            self.assertEqual([(item["id"], item["status"]) for item in recovered], [(parked["id"], "interrupted")])
            # The task-center retry goes through the task service (the route
            # admission): it re-binds the record to its run and mints the
            # claim token of this admission.
            retried = restarted.retry(parked["id"], "owner", enqueue=state["worker"].enqueue)
            self.assertEqual((retried["id"], retried["run_id"]), (parked["id"], run_id))
            self.assertTrue(retried.get("claim_token"))
            worker, _sleep = self._fake_clock_worker(state["manager"], state["pipeline"], state["clock"], tasks=restarted)
            try:
                worker.enqueue(retried["id"])
                # The persisted task record loses its run binding after the
                # retry was admitted and before the worker claimed it, while
                # the lecture output directory still resolves for this run.
                records = read_json_list(self.tasks.path, "tasks unavailable")
                for record in records:
                    if record.get("id") == parked["id"]:
                        record["run_id"] = None
                atomic_write_json(self.tasks.path, records)
                # The manifest's latest attempt keeps its run id and status,
                # while the persisted claim no longer binds any run.
                worker.start()
                self.assertTrue(self._wait_for(lambda: (restarted.get(parked["id"]) or {}).get("status") == "failed"))
            finally:
                worker.stop()
        failed = restarted.get(parked["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        # The rejected retry never created a run or cleared the task's binding.
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertEqual((manifest["active_result"] or {}).get("note_id"), "original-note")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])

    def test_412_committed_retry_with_empty_run_binding_fails_closed_before_attempt(self):
        """A task bound to an empty run never creates a run or publishes.

        The direct service entry with an empty run binding is rejected under
        the lecture lock before the manifest is touched or ``create_attempt``
        runs: no pipeline rerun, no remote call, no publication.
        """
        from services import lecture_processing_service as lps

        session, parked, run_id, state = self._exit_after_checkpoint_clear()
        previous = read_manifest(self.root, self.identity)
        with patch.object(lps, "create_attempt",
                          side_effect=AssertionError("an empty binding must not create an attempt")):
            with self.assertRaises(ProcessingFailure) as raised:
                self.processing.process(
                    self.root, self.identity, operation="reprocess", retry_run_id="",
                    pipeline=lambda *_args, **_kwargs: self.fail("an empty binding must not rerun the pipeline"),
                    sync_note=self._sync_note, find_note=self._find_note, artifact_builder=self._artifacts,
                    verify_task_claim=lambda _run_id: True,
                )
        self.assertEqual(raised.exception.task_error["code"], "ASR_RECOVERY_CONFLICT")
        self.assertEqual(read_manifest(self.root, self.identity), previous)
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])

    def test_412_waiting_resume_claim_token_must_match_persisted_record(self):
        """The worker's claim token must match the persisted record, not merely be non-empty.

        A resume whose persisted task claim carries another token (the task
        was re-claimed or replaced) is rejected under the lecture lock before
        the residual wait is cleared or anything is published; the old note
        stays readable.
        """
        from services.lecture_manifest_service import staging_dir
        from services.storage_service import atomic_write_json

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        from services.processing_task_service import ProcessingTaskService
        restarted = ProcessingTaskService(self.tasks.path)
        with self._patches(state["manager"], state["pipeline"]), \
                patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
            finally:
                state["worker"].stop()
        run_id = parked["run_id"]
        restarted.recover_interrupted()
        self.assertEqual(restarted.get(parked["id"])["status"], "waiting_retry")
        worker, sleep = self._fake_clock_worker(state["manager"], state["pipeline"], state["clock"], tasks=restarted)
        claim_waiting_retry = restarted.claim_waiting_retry

        def replace_claim_after_snapshot(*args, **kwargs):
            claimed = claim_waiting_retry(*args, **kwargs)
            if claimed is not None:
                self.assertTrue(claimed["claim_token"])
                records = read_json_list(self.tasks.path, "tasks unavailable")
                record = next(item for item in records if item["id"] == claimed["id"])
                self.assertEqual(record["claim_token"], claimed["claim_token"])
                record["claim_token"] = "another-claim-token"
                atomic_write_json(self.tasks.path, records)
            return claimed

        with self._patches(state["manager"], state["pipeline"]), \
                patch("routes.look_routes.get_processing_task_service", return_value=restarted), \
                patch("services.processing_task_service.time.sleep", side_effect=sleep), \
                patch.object(restarted, "claim_waiting_retry", side_effect=replace_claim_after_snapshot):
            state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
            worker.start()
            try:
                self.assertTrue(self._wait_for(lambda: restarted.get(parked["id"])["status"] == "failed"))
            finally:
                worker.stop()
        failed = restarted.get(parked["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], run_id)
        self.assertEqual((manifest["active_result"] or {}).get("note_id"), "original-note")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertTrue((staging_dir(self.root, run_id) / "recovery.json").is_file())
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2"])

    def test_412_committed_retry_operation_binding_conflict_fails_closed_before_attempt(self):
        """An operation binding conflict is rejected before any new attempt.

        The task-center retry of the committed run resumes the run only when
        the recorded operation still matches the task's: a manifest whose
        attempt no longer carries the task's operation is rejected under the
        lecture lock before ``create_attempt`` could start a new run, so
        nothing is uploaded, queried or published and the old note stays
        readable.
        """
        from services import lecture_processing_service as lps
        from services.lecture_manifest_service import write_manifest

        session, parked, run_id, state = self._exit_after_checkpoint_clear()
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual((manifest["latest_attempt"]["run_id"], manifest["latest_attempt"]["operation"]),
                         (run_id, "reprocess"))

        def rewrite_operation(_service):
            rebound = {**manifest, "latest_attempt": {**manifest["latest_attempt"], "operation": "process"}}
            write_manifest(self.root, rebound)

        with patch.object(lps, "create_attempt",
                          side_effect=AssertionError("a binding conflict must not create an attempt")):
            restarted, _recovered, retried = self._restart_and_retry_to_completion(
                parked, state, before_retry=rewrite_operation, expect_status="failed")
        self._assert_rejected_without_remote_or_publish(session, state, parked, run_id, restarted, retried)

    def test_412_committed_retry_run_binding_conflict_fails_closed_before_attempt(self):
        """A run binding change between admission and execution is rejected.

        The task stays bound to its run while the manifest's latest attempt
        moves to another batch before the restarted worker claims the retry:
        the binding is verified under the lecture lock before
        ``create_attempt`` could start a third run, so nothing is uploaded,
        queried or published and the old note stays readable.
        """
        import uuid

        from services import lecture_processing_service as lps
        from services.lecture_manifest_service import write_manifest
        from services.processing_task_service import ProcessingTaskService

        session, parked, run_id, state = self._exit_after_checkpoint_clear()
        restarted = ProcessingTaskService(self.tasks.path)
        with patch("routes.look_routes.get_processing_task_service", return_value=restarted), \
             patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("routes.look_routes.read_users", return_value=[]), \
             patch("routes.look_routes.get_tongji_account_service", return_value=state["manager"]), \
             patch("routes.look_routes.current_look_lecture_access_detail",
                   return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
             patch("routes.look_routes.look_note_metadata", return_value={}), \
             patch("routes.look_routes.LecturePipeline", return_value=state["pipeline"]), \
             patch("services.llm_settings_service.get_llm_settings_service",
                   return_value=SimpleNamespace(connection_config=lambda _user: {})), \
             patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]), \
             patch.object(lps, "create_attempt",
                          side_effect=AssertionError("a binding conflict must not create an attempt")):
            recovered = restarted.recover_interrupted()
            self.assertEqual([(item["id"], item["status"]) for item in recovered], [(parked["id"], "interrupted")])
            worker, _sleep = self._fake_clock_worker(state["manager"], state["pipeline"], state["clock"], tasks=restarted)
            try:
                retried = restarted.retry(parked["id"], "owner", enqueue=worker.enqueue)
                self.assertEqual((retried["id"], retried["run_id"]), (parked["id"], run_id))
                # The manifest's latest attempt moved to another batch after
                # the retry was admitted and before the worker claimed it.
                manifest = read_manifest(self.root, self.identity)
                other_run = uuid.uuid4().hex
                rebound_attempt = {
                    "run_id": other_run, "operation": "reprocess", "status": "interrupted",
                    "stage": "note_sync", "artifacts": {},
                    "checkpoint_commitment": True,
                    "restore_deleted_token": manifest["latest_attempt"].get("restore_deleted_token", ""),
                    "started_at": manifest["latest_attempt"].get("started_at"),
                    "updated_at": manifest["latest_attempt"].get("updated_at"),
                }
                write_manifest(self.root, {**manifest, "latest_attempt": rebound_attempt})
                worker.start()
                self.assertTrue(self._wait_for(lambda: (restarted.get(parked["id"]) or {}).get("status") == "failed"))
            finally:
                worker.stop()
        failed = restarted.get(parked["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], other_run)
        self.assertEqual((manifest["active_result"] or {}).get("note_id"), "original-note")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])

    def test_412_exit_between_commitment_and_clear_task_center_retry_fails_closed(self):
        """An exit between the commitment and the clear still fails closed.

        The checkpoint commitment is persisted before the residual wait is
        cleared, so an exit between the two writes leaves the claimed waiting
        record in place: the first task-center retry validates the damaged
        staging checkpoint under the lecture lock and is rejected without any
        remote call, publication or loss of the old note.
        """
        from services.lecture_manifest_service import staging_dir

        session, parked, run_id, state = self._exit_between_commitment_and_clear()
        stage = staging_dir(self.root, run_id)
        (stage / "transcript.json").write_text('{"damaged"', encoding="utf-8")

        restarted, recovered, retried = self._restart_and_retry_to_completion(parked, state, expect_status="failed")
        self.assertEqual([(item["id"], item["status"]) for item in recovered], [(parked["id"], "interrupted")])
        self._assert_rejected_recovery_keeps_run(session, state, parked, run_id, restarted, retried)

    def test_412_exit_between_commitment_and_clear_restarted_worker_retry_fails_closed(self):
        """Both injection paths exit between the writes and still fail closed.

        The first between-writes exit happens on the worker's due claim; the
        second is injected on the restarted worker executing the task-center
        retry. Both leave the commitment persisted while the claimed waiting
        record stays, and the deleted checkpoint is then rejected without any
        remote call or publication.
        """
        from services.lecture_manifest_service import staging_dir
        from services.processing_task_service import ProcessingTaskService

        session, parked, run_id, state = self._exit_between_commitment_and_clear()
        restarted = ProcessingTaskService(self.tasks.path)
        second_exit = {"crashed": False}
        real_clear = restarted.clear_waiting_retry

        def exit_between_writes_again(task_id):
            second_exit["crashed"] = True
            raise SystemExit("process exit between the writes on the restarted worker")

        with patch("routes.look_routes.get_processing_task_service", return_value=restarted), \
             patch("routes.look_routes._lecture_processing", self.processing), \
             patch("routes.look_routes.get_look_cache_service", return_value=self.cache), \
             patch("routes.look_routes.read_users", return_value=[]), \
             patch("routes.look_routes.get_tongji_account_service", return_value=state["manager"]), \
             patch("routes.look_routes.current_look_lecture_access_detail",
                   return_value=({}, {"replay_status": "AVAILABLE"}, "enrolled")), \
             patch("routes.look_routes.look_note_metadata", return_value={}), \
             patch("routes.look_routes.LecturePipeline", return_value=state["pipeline"]), \
             patch("services.llm_settings_service.get_llm_settings_service",
                   return_value=SimpleNamespace(connection_config=lambda _user: {})), \
             patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            recovered = restarted.recover_interrupted()
            self.assertEqual([(item["id"], item["status"]) for item in recovered], [(parked["id"], "interrupted")])
            self.assertEqual((restarted.get(parked["id"]) or {}).get("waiting_retry", {}).get("remote_task_id"), "task-2")
            worker, sleep = self._fake_clock_worker(state["manager"], state["pipeline"], state["clock"], tasks=restarted)
            restarted.clear_waiting_retry = exit_between_writes_again
            try:
                worker.start()
                retried = restarted.retry(parked["id"], "owner", enqueue=worker.enqueue)
                self.assertEqual(retried["id"], parked["id"])
                self.assertTrue(self._wait_for(lambda: second_exit["crashed"]))
            finally:
                worker.stop()
                restarted.clear_waiting_retry = real_clear
        # The second between-writes exit also kept the commitment and the
        # claimed waiting record while the checkpoint stayed intact.
        self.assertTrue(read_manifest(self.root, self.identity)["latest_attempt"].get("checkpoint_commitment"))
        crashed_again = restarted.get(parked["id"])
        self.assertEqual(crashed_again["status"], "running")
        self.assertEqual(crashed_again["waiting_retry"]["remote_task_id"], "task-2")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])

        (staging_dir(self.root, run_id) / "recovery.json").unlink()
        finally_restarted, _recovered, finally_retried = self._restart_and_retry_to_completion(
            parked, state, expect_status="failed")
        self._assert_rejected_recovery_keeps_run(
            session, state, parked, run_id, finally_restarted, finally_retried)

    def test_412_exit_between_commitment_and_clear_binding_conflict_fails_closed(self):
        """A staged transcript bound to another lecture is rejected after the between-writes exit.

        The commitment was persisted before the residual wait was cleared, so
        the restart still resumes the claimed deferred recovery: the binding
        conflict fails closed under the lecture lock without any remote call,
        publication or loss of the old note.
        """
        from services.lecture_manifest_service import staging_dir

        session, parked, run_id, state = self._exit_between_commitment_and_clear()
        transcript_path = staging_dir(self.root, run_id) / "transcript.json"
        transcript_path.write_text(
            transcript_path.read_text(encoding="utf-8").replace('"course"', '"courss"'), encoding="utf-8")

        restarted, recovered, retried = self._restart_and_retry_to_completion(parked, state, expect_status="failed")
        self._assert_rejected_recovery_keeps_run(session, state, parked, run_id, restarted, retried)

    def test_412_promoted_generation_retry_with_failed_claim_fails_closed(self):
        """A promoted generation is only published by the task holding the claim.

        The process exits after promotion with the wait already cleared at the
        checkpoint boundary (the commitment persisted before the clear). A
        retry whose persisted task claim no longer binds the same run is
        rejected under the lecture lock: no pipeline rerun, no publication, no
        remote call, and the old note stays readable.
        """
        from services import lecture_processing_service as lps
        from services.lecture_manifest_service import generation_dir, staging_dir

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        promoted = {"exited": False}
        real_promote = lps.promote_staging_generation

        def promote_then_exit(root, run_id):
            real_promote(root, run_id)
            promoted["exited"] = True
            raise SystemExit("process exit after promotion, before publish")

        with self._patches(state["manager"], state["pipeline"]), \
                patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]), \
                patch.object(lps, "promote_staging_generation", side_effect=promote_then_exit):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                state["clock"]["now"] = float(parked["waiting_retry"]["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: promoted["exited"]))
            finally:
                state["worker"].stop()
        # Exit state: the generation is promoted, the residual wait was cleared
        # at the checkpoint boundary and the commitment was persisted before it.
        self.assertFalse(staging_dir(self.root, run_id).is_dir())
        self.assertTrue(generation_dir(self.root, run_id).is_dir())
        crashed = self.tasks.get(parked["id"])
        self.assertEqual(crashed["status"], "running")
        self.assertIsNone(crashed.get("waiting_retry"))
        self.assertTrue(read_manifest(self.root, self.identity)["latest_attempt"].get("checkpoint_commitment"))
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])

        def rebound_claim(service):
            real_get = service.get

            def conflicting_get(task_id):
                record = real_get(task_id)
                if record and record.get("id") == parked["id"]:
                    # The persisted claim no longer binds this run (the task
                    # was cancelled or rebound between admission and the lock).
                    return {**record, "run_id": "rebound-run"}
                return record

            service.get = conflicting_get

        restarted, _recovered, retried = self._restart_and_retry_to_completion(
            parked, state, before_retry=rebound_claim, expect_status="failed")
        self.assertEqual(retried["id"], parked["id"])
        self.assertEqual(retried["run_id"], run_id)
        failed = restarted.get(parked["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual((manifest["latest_attempt"]["run_id"], manifest["latest_attempt"]["status"]),
                         (run_id, "partial"))
        self.assertEqual((manifest["active_result"] or {}).get("note_id"), "original-note")
        self.assertTrue(generation_dir(self.root, run_id).is_dir())
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])

    def test_412_promoted_recovery_point_damaged_or_foreign_fails_closed(self):

        """A damaged or foreign promoted generation is not a valid recovery point.

        The resumed run keeps its residual waiting record and fails closed with
        ``ASR_RECOVERY_CONFLICT`` even though the claim passes: no clear, no
        publication, no pipeline rerun and no ASR call, and the old note stays
        readable.
        """
        from services import lecture_processing_service as lps
        from services.lecture_manifest_service import generation_dir, staging_dir

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=3)
        boundary = {"crashed": False}
        promoted = {"exited": False}
        real_clear = self.tasks.clear_waiting_retry
        real_promote = lps.promote_staging_generation

        def exit_at_checkpoint(task_id):
            boundary["crashed"] = True
            raise SystemExit("process exit at the transcription checkpoint boundary")

        def promote_then_exit(root, run_id):
            real_promote(root, run_id)
            promoted["exited"] = True
            raise SystemExit("process exit after promotion, before publish")

        with self._patches(state["manager"], state["pipeline"]), patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                run_id = parked["run_id"]
                waiting = dict(parked["waiting_retry"])
                self.tasks.clear_waiting_retry = exit_at_checkpoint
                state["clock"]["now"] = float(waiting["next_at"]) + 1
                self.assertTrue(self._wait_for(lambda: boundary["crashed"]))
            finally:
                self.tasks.clear_waiting_retry = real_clear
                state["worker"].stop()

        def run_pipeline(stage, checkpoint, report_stage, **_kwargs):
            return state["pipeline"].process(object(), "course", "lecture", stage, metadata=self.identity,
                                             resume_transcript=checkpoint, stage_reporter=report_stage,
                                             operation="reprocess")

        # First resume: the staging checkpoint promotes the generation and the
        # process exits again before publication, still without a clear hook.
        with patch.object(lps, "promote_staging_generation", side_effect=promote_then_exit):
            with self.assertRaises(SystemExit):
                self.processing.process(
                    self.root, self.identity, operation="reprocess", retry_run_id=run_id, waiting_state=waiting,
                    pipeline=run_pipeline, sync_note=self._sync_note, find_note=self._find_note,
                    artifact_builder=self._artifacts,
                )
        self.assertTrue(promoted["exited"])
        self.assertFalse(staging_dir(self.root, run_id).is_dir())
        generation = generation_dir(self.root, run_id)
        self.assertTrue(generation.is_dir())
        self.assertEqual(self.tasks.get(parked["id"])["waiting_retry"]["remote_task_id"], "task-2")
        previous = read_manifest(self.root, self.identity)
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])

        on_stage_change = Mock()
        on_stage_change.on_waiting_retry_cleared.side_effect = lambda: self.tasks.clear_waiting_retry(parked["id"])
        before_publish = Mock()
        kwargs = dict(
            operation="reprocess", retry_run_id=run_id, waiting_state=waiting,
            pipeline=lambda *_args, **_kwargs: self.fail("a damaged recovery point must not rerun the pipeline"),
            sync_note=self._sync_note, find_note=self._find_note, artifact_builder=self._artifacts,
            on_stage_change=on_stage_change, before_publish=before_publish,
            allow_waiting_resume=lambda _run_id: True,
        )

        # Binding conflict: the promoted transcript belongs to another lecture
        # (same byte size, so only the identity binding can reject it).
        transcript_path = generation / "transcript.json"
        original_transcript = transcript_path.read_text(encoding="utf-8")
        transcript_path.write_text(original_transcript.replace('"course"', '"courss"'), encoding="utf-8")
        with self.assertRaises(ProcessingFailure) as raised:
            self.processing.process(self.root, self.identity, **kwargs)
        self.assertEqual(raised.exception.task_error["code"], "ASR_RECOVERY_CONFLICT")
        transcript_path.write_text(original_transcript, encoding="utf-8")

        # Damage: a promoted artifact no longer matches its recorded bytes.
        (generation / "notes.md").write_text("# 被篡改的笔记", encoding="utf-8")
        with self.assertRaises(ProcessingFailure) as raised:
            self.processing.process(self.root, self.identity, **kwargs)
        self.assertEqual(raised.exception.task_error["code"], "ASR_RECOVERY_CONFLICT")

        # Both rejections happened before any clear or publication: the
        # manifest, the old note and the residual waiting record are unchanged.
        self.assertEqual(read_manifest(self.root, self.identity), previous)
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertEqual(self.tasks.get(parked["id"])["waiting_retry"]["remote_task_id"], "task-2")
        on_stage_change.on_waiting_retry_cleared.assert_not_called()
        before_publish.assert_not_called()
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])

    def test_412_committed_retry_without_run_binding_never_creates_a_run(self):
        session, parked, run_id, state = self._exit_after_checkpoint_clear()
        self._assert_retry_rejects_conflicting_record(session, parked, run_id, state, lose_run=True)

    def test_retry_before_first_run_binding_can_start_reprocess(self):
        session, _audio, state = self._park_task(script=("success",), poll_limit=3)
        output = self.root.with_name("first-run")
        with self._patches(state["manager"], state["pipeline"]), \
                patch("routes.look_routes.account_output_dir", return_value=output):
            task, _ = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
            self.tasks.transition(task["id"], "running")
            self.tasks.recover_interrupted()
            worker = state["worker"]
            retried = self.tasks.retry(task["id"], "owner", enqueue=worker.enqueue)
            self.assertIsNone(retried["run_id"])
            try:
                worker.start()
                self.assertTrue(self._wait_for(lambda: self.tasks.get(task["id"])["status"] in {"completed", "failed"}))
            finally:
                worker.stop()
        completed = self.tasks.get(task["id"])
        self.assertEqual(completed["status"], "completed", completed.get("error"))
        active = read_manifest(output, self.identity)["active_result"]
        self.assertTrue(completed["run_id"])
        self.assertEqual((completed["run_id"], completed["note_id"]), (active["run_id"], active["note_id"]))
        self.assertEqual(session.polls, ["task-2"])

    def test_412_poll_budget_only_record_conflicting_run_fails_closed(self):
        session, parked, run_id, state = self._exit_after_checkpoint_clear()
        self._assert_retry_rejects_conflicting_record(session, parked, run_id, state, lose_run=False)

    def _assert_retry_rejects_conflicting_record(self, session, parked, run_id, state, *, lose_run):
        from services import lecture_processing_service as lps
        from services.lecture_manifest_service import staging_dir
        from services.storage_service import atomic_write_json

        task_id = parked["id"]
        restarted = ProcessingTaskService(self.tasks.path)
        worker, sleep = self._fake_clock_worker(state["manager"], state["pipeline"], state["clock"], tasks=restarted)
        budget = None if lose_run else {"run_id": "another-run", "deadline_at": 1.0, "poll_attempts": 1}
        with self._patches(state["manager"], state["pipeline"]), \
                patch("routes.look_routes.get_processing_task_service", return_value=restarted), \
                patch("services.processing_task_service.time.sleep", side_effect=sleep), \
                patch.object(lps, "create_attempt") as create, \
                patch.object(lps, "complete_attempt") as publish, \
                patch.object(restarted, "clear_waiting_retry", wraps=restarted.clear_waiting_retry) as clear:
            self.assertEqual(restarted.get(task_id)["status"], "running")
            self.assertIsNone(restarted.get(task_id).get("waiting_retry"))
            recovered = restarted.recover_interrupted()
            self.assertEqual([(item["id"], item["status"]) for item in recovered], [(task_id, "interrupted")])
            retried = restarted.retry(task_id, "owner", enqueue=worker.enqueue)
            self.assertEqual((retried["id"], retried["status"], retried["run_id"]), (task_id, "queued", run_id))

            records = read_json_list(restarted.path, "tasks unavailable")
            record = next(item for item in records if item["id"] == task_id)
            if lose_run:
                record["run_id"] = None
            else:
                record["waiting_retry"] = budget
            atomic_write_json(restarted.path, records)
            before = read_manifest(self.root, self.identity)
            try:
                worker.start()
                self.assertTrue(self._wait_for(lambda: restarted.get(task_id)["status"] == "failed"))
            finally:
                worker.stop()
            create.assert_not_called()
            publish.assert_not_called()
            clear.assert_not_called()

        failed = restarted.get(task_id)
        self.assertEqual(failed["error"]["code"], "ASR_RECOVERY_CONFLICT")
        self.assertEqual(failed.get("run_id"), None if lose_run else run_id)
        self.assertEqual(failed.get("waiting_retry"), budget)
        self.assertEqual(read_manifest(self.root, self.identity), before)
        self.assertEqual(before["latest_attempt"]["run_id"], run_id)
        self.assertTrue(before["latest_attempt"]["checkpoint_commitment"])
        self.assertEqual(before["active_result"]["note_id"], "original-note")
        self.assertIn("原成功笔记", note_service.read_notes()[0]["content"])
        self.assertTrue((staging_dir(self.root, run_id) / "recovery.json").is_file())
        self.assertEqual((state["stats"]["replay_fetches"](), state["stats"]["extractions"](),
                          state["stats"]["uploads"](), state["stats"]["task_posts"]()), (1, 1, 1, 1))
        self.assertEqual(session.polls, ["task-2", "task-2"])

    def test_late_cleanup_of_old_slide_branch_keeps_the_new_work_dir(self):
        """A cancelled waiting task's real slide branch exits late: only its own directory and registry entry are removed."""
        import threading
        from services import lecture_pipeline
        from services.lecture_manifest_service import staging_dir

        session, audio, state = self._park_task(script=("412", "success"), poll_limit=2)
        old_release, new_release = (threading.Event() for _ in range(2))
        calls = []
        instances = []

        class GatedSlides:
            def download(self, _look, _course, _lecture, output_dir):
                calls.append(Path(output_dir))
                target = Path(output_dir)
                target.mkdir(parents=True, exist_ok=True)
                (target / "slide.jpg").write_bytes(b"slide")
                index = target / "index.json"
                index.write_text('{"items": [{"filename": "slide.jpg"}]}', encoding="utf-8")
                (old_release if len(calls) == 1 else new_release).wait(30.0)
                return index

        real_slide_download = lecture_pipeline._SlideDownload

        class TrackingSlides(real_slide_download):
            """The production download instance, recording the thread the pipeline started."""

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                instances.append(self)

            def start(self):
                super().start()
                self._observed_thread = self._thread

        state["pipeline"].slide_service = GatedSlides()
        # Give the new attempt time to wait for its own download after the old
        # branch's late cleanup has been observed.
        state["pipeline"].slide_wait_seconds = 5.0
        with self._patches(state["manager"], state["pipeline"]), \
                patch("services.processing_task_service.time.sleep", side_effect=state["sleep"]), \
                patch.object(lecture_pipeline, "_SlideDownload", TrackingSlides):
            state["worker"].start()
            try:
                parked = self._run_until_waiting(state)
                old_run = parked["run_id"]
                old_slides = staging_dir(self.root, old_run) / "slides"
                # The deferred attempt started a real download instance; its
                # private directory and registry entry survive the deferral.
                self.assertEqual(len(instances), 1)
                old_branch = instances[0]
                old_dir = old_branch.work_dir
                old_key = lecture_pipeline._slide_branch_key(old_slides, old_run)
                self.assertIn(old_key, lecture_pipeline._SLIDE_BRANCHES)
                self.assertEqual(calls, [old_dir])
                # The waiting task is cancelled while its branch is still
                # downloading: the branch is cancelled and unregistered, but its
                # thread has not exited yet.
                self.tasks.transition(parked["id"], "cancelled")
                self.assertNotIn(old_key, lecture_pipeline._SLIDE_BRANCHES)
                self.assertTrue(old_branch._observed_thread.is_alive())
                # A new task for the same lecture starts a new run and a second
                # real download instance through the production path.
                fresh, created = self.tasks.create_or_get_active("owner", self.source, operation="reprocess")
                self.assertTrue(created)
                state["worker"].enqueue(fresh["id"])
                self.assertTrue(self._wait_for(lambda: len(instances) == 2))
                new_branch = instances[1]
                new_run = self.tasks.get(fresh["id"])["run_id"]
                new_slides = staging_dir(self.root, new_run) / "slides"
                self.assertNotEqual(new_run, old_run)
                self.assertNotEqual(new_branch, old_branch)
                self.assertNotEqual(new_branch.work_dir, old_dir)
                self.assertEqual(new_branch.work_dir.parent, old_dir.parent)
                self.assertEqual(calls, [old_dir, new_branch.work_dir])
                self.assertTrue(new_branch.work_dir.is_dir())
                # The old branch actually exits: its late cleanup removes its own
                # directory and registry entry only; the new directory remains.
                old_release.set()
                old_branch._observed_thread.join(timeout=5.0)
                self.assertFalse(old_branch._observed_thread.is_alive())
                self.assertTrue(self._wait_for(lambda: not old_dir.exists(), timeout=5.0))
                self.assertNotIn(old_key, lecture_pipeline._SLIDE_BRANCHES)
                self.assertNotIn(lecture_pipeline._slide_branch_key(new_slides, new_run),
                                 lecture_pipeline._SLIDE_BRANCHES)
                self.assertTrue(new_branch.work_dir.is_dir())
                self.assertTrue(new_branch._thread.is_alive())
                # Releasing the new download lets its attempt commit the slides
                # and complete the new task; the old branch never commits.
                new_release.set()
                self.assertTrue(self._wait_for(lambda: self.tasks.get(fresh["id"])["status"] == "completed"))
                from services.lecture_manifest_service import generation_dir
                self.assertTrue((generation_dir(self.root, new_run) / "slides" / "index.json").is_file())
                self.assertFalse(old_slides.exists())
                self.assertFalse(old_dir.exists())
                self.assertFalse(new_branch.work_dir.exists())
            finally:
                old_release.set()
                new_release.set()
                state["worker"].stop()
        # The cancelled run's upload/extraction happened once; the new task
        # started its own run and uploaded/extracted once more, never reusing
        # the old run's remote task or committing its late slide branch.
        self.assertEqual((session.task_posts, audio.extractions), (2, 2))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], old_dir)
        self.assertEqual(calls[1], new_branch.work_dir)
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["latest_attempt"]["run_id"], new_run)
        self.assertEqual(manifest["latest_attempt"]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
