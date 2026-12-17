"""Exercise failed generation recovery across the worker, pipeline and publication."""

import base64
import json
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services import note_service
from services.lecture_manifest_service import complete_attempt, create_attempt, read_manifest
from services.lecture_pipeline import LecturePipeline
from services.lecture_processing_service import KeyedLockRegistry, LectureProcessingService
from services.look_cache_service import LookCacheService
from services.processing_task_service import ProcessingTaskService, ProcessingTaskWorker
from services.storage_service import atomic_write_text, read_json_list


class LectureFailureRecoveryTests(unittest.TestCase):
    identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
    names = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt",
             "transcript_json": "transcript.json", "timeline": "timeline.txt", "notes": "notes.md",
             "analysis": "lecture_analysis.json", "slides_index": "slides/index.json"}
    secret = "arbitrary-private-credential-7f24"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.outputs = self.workspace / "outputs"
        encoded = lambda text: base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
        self.root = (self.outputs / "users" / "owner" / "look" / "accounts" / encoded("account")
                     / "courses" / encoded("course") / "lectures" / encoded("lecture"))
        self.notes_path = self.workspace / "notes.json"
        self.notes_path.write_text("[]", encoding="utf-8")
        self.source = {key: self.identity[key] for key in ("account_id", "course_id", "lecture_id")}
        self.cache = LookCacheService(self.workspace / "cache")
        self.cache.save_lectures("owner", "account", "course", [{"id": "lecture"}])
        account = SimpleNamespace(_lock=threading.RLock(), get_owned_account=lambda *_args: {"id": "account"})
        stack = ExitStack()
        self.addCleanup(stack.close)
        for name, value in (("services.note_service.DATA_FILE", self.notes_path),
                            ("services.note_service.AUDIO_OUTPUT_FOLDER", self.outputs),
                            ("routes.look_routes.AUDIO_OUTPUT_FOLDER", self.outputs),
                            ("utils.config.DATA_FILE", self.notes_path)):
            stack.enter_context(patch(name, value))
        stack.enter_context(patch("services.look_cache_service.get_look_cache_service", return_value=self.cache))
        stack.enter_context(patch("services.tongji_account_service.get_tongji_account_service", return_value=account))
        stack.enter_context(patch("routes.look_routes.account_output_dir", return_value=self.root))
        self.tasks = ProcessingTaskService(self.workspace / "tasks.json")
        self.processing = LectureProcessingService(KeyedLockRegistry())
        self.published = self._publish_original()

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
        (generation / "transcript.json").write_text(json.dumps({**self.identity, "notes_status": "success"}), encoding="utf-8")
        (generation / "lecture_analysis.json").write_text(json.dumps({"status": "success", "notifications": [],
            "class_analysis": {"groups": [{"category": "other", "points": ["矩阵"]}]}}), encoding="utf-8")
        (generation / "slides/index.json").write_text('{"items":[]}', encoding="utf-8")
        (generation / "slides/status.json").write_text('{"status":"skipped_no_slides","count":0}', encoding="utf-8")
        note = self._sync_note(generation, "original-note")
        complete_attempt(self.root, attempt, self._artifacts(generation), note["id"])
        self.cache.update_lecture_note_state("owner", "account", "course", "lecture", note_status="active", note_id=note["id"])
        return generation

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


if __name__ == "__main__":
    unittest.main()
