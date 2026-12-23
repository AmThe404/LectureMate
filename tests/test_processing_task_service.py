import queue
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.lecture_manifest_service import ManifestValidationError
from services.processing_task_runtime import should_start_processing_task_worker
from services.processing_task_service import ProcessingTaskService, ProcessingTaskWorker, validate_retry_resources
from services.lecture_processing_service import KeyedLockRegistry


class ProcessingTaskServiceTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.service = ProcessingTaskService(Path(self.workspace.name) / "processing_tasks.json", retry_validator=lambda _task: None)
        self.source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}

    def tearDown(self):
        self.workspace.cleanup()

    def test_creates_persistent_task_and_deduplicates_active_lecture(self):
        first, created = self.service.create_or_get_active("owner", self.source)
        second, created_again = self.service.create_or_get_active("owner", self.source)
        reloaded = ProcessingTaskService(self.service.path)

        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["status"], "queued")
        self.assertEqual(reloaded.get_owned(first["id"], "owner")["source"], self.source)

    def test_retry_preserves_explicit_operation_and_attempt_reference(self):
        for operation in ("process", "regenerate", "reprocess"):
            with self.subTest(operation=operation):
                task, _ = self.service.create_or_get_active("owner", self.source, operation=operation)
                self.service.transition(task["id"], "running", run_id="attempt-1")
                self.service.transition(task["id"], "failed")
                retried = self.service.retry(task["id"], "owner", enqueue=lambda _id: None)
                self.assertEqual(retried["operation"], operation)
                self.assertEqual(retried["run_id"], "attempt-1")
                self.service.transition(task["id"], "cancelled")

    def test_retry_rejects_active_lecture_conflict_and_duplicate(self):
        first, _ = self.service.create_or_get_active("owner", self.source)
        self.service.transition(first["id"], "running")
        self.service.transition(first["id"], "failed")
        active, _ = self.service.create_or_get_active("owner", self.source, operation="reprocess")
        with self.assertRaises(ValueError):
            self.service.retry(first["id"], "owner", enqueue=lambda _id: None)
        self.assertEqual(self.service.get(first["id"])["status"], "failed")
        self.service.transition(active["id"], "cancelled")
        called = []
        self.service.retry(first["id"], "owner", enqueue=called.append)
        with self.assertRaises(ValueError):
            self.service.retry(first["id"], "owner", enqueue=called.append)
        self.assertEqual(called, [first["id"]])

    def test_regeneration_admission_reuses_queue_and_refuses_conflicts(self):
        validator_calls, delivered = [], []
        def validate():
            validator_calls.append(True)
            return {"snapshot": {"manifest": "hash"}, "display": {"course_name": "课程", "lecture_name": "课次"},
                    "source_run_id": "published", "note_id": "note-one", "restore_deleted_token": "", "require_active_note": False}
        task, created = self.service.enqueue_regeneration("owner", self.source, validate=validate, enqueue=delivered.append)
        self.assertTrue(created)
        self.assertEqual((task["status"], task["operation"], task["regenerate_source_run_id"]), ("queued", "regenerate", "published"))
        self.assertEqual(delivered, [task["id"]])
        repeated, created = self.service.enqueue_regeneration("owner", self.source, validate=validate, enqueue=delivered.append)
        self.assertFalse(created)
        self.assertEqual(repeated["id"], task["id"])
        self.assertEqual(len(validator_calls), 1)
        with self.assertRaisesRegex(ValueError, "活跃任务"):
            self.service.enqueue_regeneration("owner", self.source, validate=validate, enqueue=delivered.append, action_id="a" * 32)

    def test_regeneration_enqueue_failure_rolls_back_and_accepted_receipt_is_durable(self):
        def validate():
            return {"snapshot": {"manifest": "hash"}, "display": {"course_name": "课程", "lecture_name": "课次"},
                    "source_run_id": "published", "note_id": "note-one", "restore_deleted_token": "", "require_active_note": True}
        with self.assertRaises(RuntimeError):
            self.service.enqueue_regeneration("owner", self.source, validate=validate,
                enqueue=lambda _id: (_ for _ in ()).throw(RuntimeError("offline")), action_id="a" * 32)
        self.assertEqual(self.service.list_owned("owner"), [])
        delivered = []
        task, _ = self.service.enqueue_regeneration("owner", self.source, validate=validate,
            enqueue=delivered.append, action_id="a" * 32)
        self.assertTrue(task["regenerate_accepted"])
        self.assertEqual(task["regenerate_action_id"], "a" * 32)
        self.assertEqual(delivered, [task["id"]])

    def test_enqueue_failure_restores_entire_original_record(self):
        task, _ = self.service.create_or_get_active("owner", self.source, operation="regenerate")
        self.service.transition(task["id"], "running", stage="analyzing", run_id="run-1")
        self.service.transition(task["id"], "failed", error={"code": "LLM_FAILED"})
        before = deepcopy(self.service.get(task["id"]))
        with self.assertRaises(RuntimeError):
            self.service.retry(task["id"], "owner", enqueue=lambda _id: (_ for _ in ()).throw(RuntimeError("worker offline")))
        self.assertEqual(self.service.get(task["id"]), before)

    def test_task_write_failure_never_enqueues_retry(self):
        task, _ = self.service.create_or_get_active("owner", self.source)
        self.service.transition(task["id"], "running")
        self.service.transition(task["id"], "failed")
        before = self.service.get(task["id"])
        enqueued = []
        with patch.object(self.service, "_write", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.service.retry(task["id"], "owner", enqueue=enqueued.append)
        self.assertEqual(enqueued, [])
        self.assertEqual(self.service.get(task["id"]), before)

    def test_concurrent_retry_only_queues_once(self):
        task, _ = self.service.create_or_get_active("owner", self.source)
        self.service.transition(task["id"], "running")
        self.service.transition(task["id"], "interrupted")
        gate = threading.Barrier(3)
        sent, failures = [], []
        def submit():
            gate.wait()
            try:
                self.service.retry(task["id"], "owner", enqueue=sent.append)
            except ValueError:
                failures.append(1)
        threads = [threading.Thread(target=submit) for _ in range(2)]
        for thread in threads:
            thread.start()
        gate.wait()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(sent, [task["id"]])
        self.assertEqual(failures, [1])

    def test_manifest_and_account_validation_reject_unsafe_retries(self):
        from services.tongji_account_service import AccountNotFoundError
        from unittest.mock import Mock
        task = {"owner_user_id": "owner", "source": self.source, "source_type": "look",
                "task_type": "lecture_processing", "operation": "process", "run_id": "attempt-1"}
        manager = Mock()
        manager.get_courses.return_value = [{"id": "course"}]
        manifest = {"active_result": {"run_id": "published", "note_id": "retry-validation-unique-note"},
                    "latest_attempt": {"run_id": "attempt-1", "status": "failed", "operation": "process"}}
        with patch("services.tongji_account_service.get_tongji_account_service", return_value=manager), \
             patch("routes.look_routes.account_output_dir", return_value=Path(self.workspace.name)), \
             patch("services.lecture_manifest_service.read_manifest", return_value=manifest):
            with self.assertRaisesRegex(ValueError, "发布结果"):
                validate_retry_resources(task)
            manager.get_owned_account.side_effect = AccountNotFoundError()
            with self.assertRaisesRegex(ValueError, "账号已解绑"):
                validate_retry_resources(task)
            manager.get_owned_account.side_effect = None
            manifest["active_result"] = None
            manifest["latest_attempt"]["run_id"] = "different-run"
            with self.assertRaisesRegex(ValueError, "批次已变化"):
                validate_retry_resources(task)

    def test_regenerate_requires_published_inputs_and_does_not_restore_deleted_note(self):
        from unittest.mock import Mock
        from services.storage_service import read_json_list, write_json_list
        from utils.config import DATA_FILE
        task = {"owner_user_id": "owner", "source": self.source, "source_type": "look",
                "task_type": "lecture_processing", "operation": "regenerate", "run_id": "attempt-2"}
        manifest = {"active_result": {"run_id": "published", "note_id": "note-one", "artifacts": {}},
                    "latest_attempt": {"run_id": "attempt-2", "status": "failed", "operation": "regenerate"}}
        previous_notes = read_json_list(DATA_FILE, "笔记数据读取失败")
        self.addCleanup(write_json_list, DATA_FILE, previous_notes)
        with patch("services.tongji_account_service.get_tongji_account_service", return_value=Mock()), \
             patch("routes.look_routes.account_output_dir", return_value=Path(self.workspace.name)), \
             patch("services.lecture_manifest_service.read_manifest", return_value=manifest), \
             patch("services.lecture_processing_service.LectureProcessingService._regeneration_inputs"):
            write_json_list(DATA_FILE, [{"id": "note-one", "user_id": "owner", "source_type": "look",
                                         "source": self.source, "note_state": "deleted"}])
            with self.assertRaisesRegex(ValueError, "笔记已删除"):
                validate_retry_resources(task)
            write_json_list(DATA_FILE, [])
            self.assertIs(validate_retry_resources(task), manifest)
            manifest["active_result"] = None
            with self.assertRaisesRegex(ValueError, "缺少已发布"):
                validate_retry_resources(task)

    def test_completed_manifest_allows_only_matching_missing_note_sync_recovery(self):
        from unittest.mock import Mock
        from services.storage_service import read_json_list, write_json_list
        from utils.config import DATA_FILE
        task = {"owner_user_id": "owner", "source": self.source, "source_type": "look",
                "task_type": "lecture_processing", "operation": "process", "run_id": "run-1"}
        manifest = {"active_result": {"run_id": "run-1", "note_id": "note-one"},
                    "latest_attempt": {"run_id": "run-1", "status": "completed", "operation": "process"}}
        previous = read_json_list(DATA_FILE, "笔记数据读取失败")
        self.addCleanup(write_json_list, DATA_FILE, previous)
        write_json_list(DATA_FILE, [])
        manager = Mock()
        manager.get_courses.return_value = [{"id": "course"}]
        with patch("services.tongji_account_service.get_tongji_account_service", return_value=manager), \
             patch("routes.look_routes.account_output_dir", return_value=Path(self.workspace.name)), \
             patch("services.lecture_manifest_service.read_manifest", return_value=manifest):
            self.assertIs(validate_retry_resources(task), manifest)
            write_json_list(DATA_FILE, [{"id": "note-one", "user_id": "owner", "source_type": "look", "source": self.source}])
            with self.assertRaisesRegex(ValueError, "完成的处理结果"):
                validate_retry_resources(task)
            write_json_list(DATA_FILE, [{"id": "note-one", "user_id": "other", "source_type": "look", "source": self.source}])
            with self.assertRaisesRegex(ValueError, "身份与任务不一致"):
                validate_retry_resources(task)
            write_json_list(DATA_FILE, [])
            with self.assertRaisesRegex(ValueError, "缺少可核对的处理批次"):
                validate_retry_resources({**task, "run_id": None})

    def test_rejects_invalid_operation_before_persisting_task(self):
        with self.assertRaises(ValueError):
            self.service.create_or_get_active("owner", self.source, operation="restore")
        self.assertEqual(self.service.list_owned("owner"), [])

    def test_updates_optional_display_metadata_without_changing_task_source(self):
        task, _created = self.service.create_or_get_active("owner", self.source)

        updated = self.service.update_display(task["id"], {"course_name": "课程名称", "lecture_name": "课次名称"})

        self.assertEqual(updated["display"], {"course_name": "课程名称", "lecture_name": "课次名称"})
        self.assertEqual(updated["source"], self.source)

    def test_enforces_status_transitions_and_owner_isolation(self):
        task, _created = self.service.create_or_get_active("owner", self.source)

        self.assertIsNone(self.service.get_owned(task["id"], "other"))
        with self.assertRaises(ValueError):
            self.service.transition(task["id"], "completed")
        running = self.service.transition(task["id"], "running", stage="preparing")
        completed = self.service.transition(running["id"], "completed", stage="completed", note_id="note-1")

        self.assertIsNotNone(running["started_at"])
        self.assertIsNotNone(completed["finished_at"])
        self.assertEqual(completed["note_id"], "note-1")

    def test_recovery_marks_running_tasks_interrupted(self):
        task, _created = self.service.create_or_get_active("owner", self.source)
        self.service.transition(task["id"], "running", stage="transcribing")

        recovered = self.service.recover_interrupted()

        self.assertEqual([item["id"] for item in recovered], [task["id"]])
        self.assertEqual(self.service.get_owned(task["id"], "owner")["status"], "interrupted")

    def test_recovery_replaces_stale_progress_with_retry_hint(self):
        task, _created = self.service.create_or_get_active("owner", self.source)
        self.service.transition(task["id"], "running", stage="transcribing")
        self.service.update_progress(task["id"], "transcribing",
                                     {"percent": 40, "message": "正在转写", "detail": "已完成 1 段"})

        recovered, = self.service.recover_interrupted()

        self.assertEqual(recovered["status"], "interrupted")
        self.assertEqual(recovered["progress"],
                         {"percent": None, "message": "上次处理已中断，可重试", "detail": "已完成 1 段"})

    def test_terminal_transitions_refresh_cached_lecture_task_state(self):
        from services.look_cache_service import LookCacheService

        cache = LookCacheService(Path(self.workspace.name) / "look-cache")
        cache.save_lectures("owner", "account", "course", [{"id": "lecture"}])
        cache.update_lecture_note_state("owner", "account", "course", "lecture", note_status="active", note_id="old-note")
        with patch("services.look_cache_service.get_look_cache_service", return_value=cache):
            for terminal in ("completed", "failed", "interrupted"):
                with self.subTest(terminal=terminal):
                    task, _ = self.service.create_or_get_active("owner", self.source, operation="regenerate")
                    self.service.transition(task["id"], "running", stage="generating_notes", run_id="attempt-" + terminal)
                    self.service.transition(task["id"], terminal,
                                            stage="completed" if terminal == "completed" else "generating_notes",
                                            error={"code": "LLM_PROCESSING_FAILED"} if terminal == "failed" else None)

                    state = cache.get_lecture_states("owner", "account", "course")["states"]["lecture"]
                    self.assertEqual(state["task_status"], terminal)
                    self.assertEqual(state["task"]["status"], terminal)
                    self.assertEqual(state["task"]["run_id"], "attempt-" + terminal)
                    self.assertFalse(state["is_running"])
                    self.assertEqual(state["note_status"], "active")
                    self.assertEqual(state["note_id"], "old-note")

    def test_recovery_exposes_stranded_queued_task_for_owned_retry(self):
        task, _created = self.service.create_or_get_active("owner", self.source, operation="regenerate")
        restarted = ProcessingTaskService(self.service.path, retry_validator=lambda _task: None)

        recovered = restarted.recover_interrupted()

        self.assertEqual([item["id"] for item in recovered], [task["id"]])
        self.assertEqual(restarted.get_owned(task["id"], "owner")["status"], "interrupted")
        self.assertIsNone(restarted.get_owned(task["id"], "other"))
        retried = restarted.retry(task["id"], "owner", enqueue=lambda _id: None)
        self.assertEqual(retried["status"], "queued")
        self.assertEqual(retried["operation"], "regenerate")

    def test_debug_reloader_starts_worker_only_in_serving_child(self):
        self.assertFalse(should_start_processing_task_worker(True, {}))
        self.assertTrue(should_start_processing_task_worker(True, {"WERKZEUG_RUN_MAIN": "true"}))
        self.assertTrue(should_start_processing_task_worker(False, {}))

    def test_deletes_only_owned_terminal_records_without_touching_artifacts(self):
        artifact = Path(self.workspace.name) / "generation" / "notes.md"
        artifact.parent.mkdir()
        artifact.write_text("artifact", encoding="utf-8")
        completed, _created = self.service.create_or_get_active("owner", self.source)
        self.service.transition(completed["id"], "running")
        self.service.transition(completed["id"], "completed")
        queued, _created = self.service.create_or_get_active("owner", {**self.source, "lecture_id": "queued"})
        foreign, _created = self.service.create_or_get_active("other", self.source)
        self.service.transition(foreign["id"], "running")
        self.service.transition(foreign["id"], "cancelled")

        self.assertIsNone(self.service.delete_terminal(completed["id"], "other"))
        with self.assertRaises(ValueError):
            self.service.delete_terminal(queued["id"], "owner")
        self.assertEqual(self.service.delete_terminal(completed["id"], "owner")["id"], completed["id"])
        self.assertTrue(artifact.is_file())
        self.assertIsNotNone(self.service.get_owned(foreign["id"], "other"))

    def test_deleting_shared_run_task_preserves_audio_until_last_reference_is_removed(self):
        root = Path(self.workspace.name) / "lecture"
        for registered in (False, True):
            with self.subTest(registered=registered):
                self.service = ProcessingTaskService(Path(self.workspace.name) / f"tasks-{registered}.json",
                                                      retry_validator=lambda _task: None)
                run_id = f"run-{registered}"
                audio = root / ".staging" / run_id / "temp" / "audio.mp3"
                audio.parent.mkdir(parents=True, exist_ok=True)
                audio.write_bytes(b"mp3")
                with patch("routes.look_routes.account_output_dir", return_value=root):
                    old, _ = self.service.create_or_get_active("owner", self.source, operation="reprocess")
                    self.service.transition(old["id"], "running", run_id=run_id)
                    self.service.transition(old["id"], "failed")
                    current, _ = self.service.create_or_get_active("owner", self.source, operation="process")
                    self.service.transition(current["id"], "running",
                                            run_id=run_id if registered else None)

                    self.service.delete_terminal(old["id"], "owner")
                    self.assertIsNotNone(self.service.get_owned(current["id"], "owner"))
                    self.assertTrue(audio.is_file())

                    self.service.transition(current["id"], "running", run_id=run_id)
                    self.service.transition(current["id"], "failed")
                    self.service.delete_terminal(current["id"], "owner")
                    self.assertFalse(audio.exists())

    def test_deleting_unshared_failed_task_removes_its_audio(self):
        root = Path(self.workspace.name) / "lecture"
        audio = root / ".staging" / "run-only" / "temp" / "audio.mp3"
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"mp3")
        with patch("routes.look_routes.account_output_dir", return_value=root):
            task, _ = self.service.create_or_get_active("owner", self.source)
            self.service.transition(task["id"], "running", run_id="run-only")
            self.service.transition(task["id"], "failed")
            self.service.delete_terminal(task["id"], "owner")
        self.assertFalse(audio.exists())

    def test_bulk_clear_removes_only_completed_and_cancelled_for_owner(self):
        tasks = []
        for lecture_id, status in (("completed", "completed"), ("cancelled", "cancelled"), ("failed", "failed"), ("interrupted", "interrupted"), ("queued", "queued")):
            task, _created = self.service.create_or_get_active("owner", {**self.source, "lecture_id": lecture_id})
            if status != "queued":
                self.service.transition(task["id"], "running")
                self.service.transition(task["id"], status)
            tasks.append((task, status))
        foreign, _created = self.service.create_or_get_active("other", {**self.source, "lecture_id": "completed"})
        self.service.transition(foreign["id"], "running")
        self.service.transition(foreign["id"], "completed")

        self.assertEqual(self.service.clear_owned_completed_or_cancelled("owner"), 2)
        remaining = {task["id"] for task in self.service.list_owned("owner")}
        self.assertEqual(remaining, {task["id"] for task, status in tasks if status not in {"completed", "cancelled"}})
        self.assertIsNotNone(self.service.get_owned(foreign["id"], "other"))


class WaitingRetryStateTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.service = ProcessingTaskService(Path(self.workspace.name) / "processing_tasks.json", retry_validator=lambda _task: None)
        self.source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}

    def tearDown(self):
        self.workspace.cleanup()

    def _running_task(self):
        task, _ = self.service.create_or_get_active("owner", self.source)
        self.service.transition(task["id"], "running", stage="transcribing", run_id="run-1")
        return task

    def test_defer_for_retry_parks_task_and_keeps_active_dedup(self):
        task = self._running_task()
        waiting = {"task_id": task["id"], "run_id": "run-1", "remote_task_id": "task",
                   "retry_count": 1, "retry_limit": 3, "delay_seconds": 10.0, "next_at": 1000.0, "token": "tok"}
        parked = self.service.defer_for_retry(task["id"], waiting)
        self.assertEqual(parked["status"], "waiting_retry")
        self.assertEqual(parked["waiting_retry"]["remote_task_id"], "task")
        self.assertIsNone(parked["error"])
        # Still owns the lecture: a duplicate create_or_get_active returns the same task.
        duplicate, created = self.service.create_or_get_active("owner", self.source)
        self.assertFalse(created)
        self.assertEqual(duplicate["id"], task["id"])

    def test_claim_waiting_retry_requires_due_time_and_token(self):
        task = self._running_task()
        self.service.defer_for_retry(task["id"], {"next_at": 1000.0, "token": "tok", "retry_count": 1})
        # Before next_at: not due and not claimable.
        self.assertEqual(self.service.due_waiting_retry(now=999.0), [])
        self.assertIsNone(self.service.claim_waiting_retry(task["id"], now=999.0, token="tok"))
        # Wrong token: stale callback ignored.
        self.assertIsNone(self.service.claim_waiting_retry(task["id"], now=1001.0, token="stale"))
        # Due with the right token: resumed to running, waiting_retry kept for budget.
        claimed = self.service.claim_waiting_retry(task["id"], now=1001.0, token="tok")
        self.assertEqual(claimed["status"], "running")
        self.assertEqual(claimed["waiting_retry"]["retry_count"], 1)
        # A duplicate claim is ignored once the task is running again.
        self.assertIsNone(self.service.claim_waiting_retry(task["id"], now=1002.0, token="tok"))

    def test_recover_interrupted_leaves_waiting_retry_alone(self):
        task = self._running_task()
        self.service.defer_for_retry(task["id"], {"next_at": 1000.0, "token": "tok", "retry_count": 2})
        self.assertEqual(self.service.recover_interrupted(), [])
        self.assertEqual(self.service.get(task["id"])["status"], "waiting_retry")
        # A plain queued/running task is still marked interrupted.
        other, _ = self.service.create_or_get_active("owner", {**self.source, "lecture_id": "lecture-2"})
        self.service.transition(other["id"], "running")
        recovered = self.service.recover_interrupted()
        self.assertEqual([item["id"] for item in recovered], [other["id"]])
        self.assertEqual(self.service.get(other["id"])["status"], "interrupted")

    def test_waiting_retry_cannot_be_retried_or_deleted(self):
        task = self._running_task()
        self.service.defer_for_retry(task["id"], {"next_at": 1000.0, "token": "tok", "retry_count": 1})
        with self.assertRaises(ValueError):
            self.service.retry(task["id"], "owner", enqueue=lambda _id: None)
        with self.assertRaises(ValueError):
            self.service.delete_terminal(task["id"], "owner")


class ProcessingTaskWorkerTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.service = ProcessingTaskService(Path(self.workspace.name) / "processing_tasks.json", retry_validator=lambda _task: None)

    def tearDown(self):
        self.workspace.cleanup()

    def test_worker_completes_tasks_serially_and_continues_after_failure(self):
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        first, _created = self.service.create_or_get_active("owner", source)
        second, _created = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-2"})
        completed = threading.Event()
        active = 0
        peak = 0
        lock = threading.Lock()

        def processor(task, report):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                if task["id"] == first["id"]:
                    raise RuntimeError("expected failure")
                report("saving", {"message": "saving"})
                return {"note_id": "note-2", "run_id": "run-2"}
            finally:
                with lock:
                    active -= 1
                completed.set()

        worker = ProcessingTaskWorker(self.service, processor)
        worker.start()
        try:
            worker.enqueue(first["id"])
            worker.enqueue(second["id"])
            self.assertTrue(completed.wait(timeout=2))
            worker.join_idle(timeout=2)
        finally:
            worker.stop()

        self.assertEqual(self.service.get_owned(first["id"], "owner")["status"], "failed")
        second_result = self.service.get_owned(second["id"], "owner")
        self.assertEqual(second_result["status"], "completed")
        self.assertEqual(second_result["note_id"], "note-2")
        self.assertEqual(peak, 1)

    def test_retry_uses_existing_worker_and_reports_actual_task_state(self):
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        task, _ = self.service.create_or_get_active("owner", source, operation="reprocess")
        worker = ProcessingTaskWorker(self.service, lambda _task, _report: (_ for _ in ()).throw(RuntimeError("mock failure")))
        with patch("services.processing_task_service.logger.exception"):
            worker.start()
            try:
                worker.enqueue(task["id"])
                self.assertTrue(worker.join_idle(timeout=2))
                self.assertEqual(self.service.get(task["id"])["status"], "failed")
                worker.processor = lambda _task, _report: {"run_id": "retry-run", "note_id": "mock-note"}
                self.service._retry_validator = lambda _task: None
                queued = self.service.retry(task["id"], "owner", enqueue=worker.enqueue)
                self.assertEqual((queued["status"], queued["id"], queued["operation"]), ("queued", task["id"], "reprocess"))
                self.assertTrue(worker.join_idle(timeout=2))
            finally:
                worker.stop()
        self.assertEqual(self.service.get(task["id"])["status"], "completed")

    def test_manifest_validation_failure_keeps_preparing_stage_and_safe_error(self):
        task, _ = self.service.create_or_get_active("owner", {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}, operation="reprocess")
        worker = ProcessingTaskWorker(self.service, lambda _task, _report: (_ for _ in ()).throw(ManifestValidationError("处理状态无效")))
        with patch("services.processing_task_service.log_processing_event") as log:
            worker.start()
            try:
                worker.enqueue(task["id"])
                self.assertTrue(worker.join_idle(timeout=2))
            finally:
                worker.stop()
        failed = self.service.get(task["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["stage"], "preparing")
        self.assertEqual(failed["error"], {"code": "MANIFEST_VALIDATION_ERROR", "message": "历史处理记录格式无效"})
        self.assertNotIn("Traceback", str(failed))
        log.assert_any_call("task_failed", stage="preparing", error=unittest.mock.ANY)

    def test_other_failures_preserve_the_stage_reached_before_failure(self):
        task, _ = self.service.create_or_get_active("owner", {"account_id": "account", "course_id": "course", "lecture_id": "lecture"})

        def fail(_task, report):
            report("extracting_audio", {"message": "正在提取音频"})
            raise RuntimeError("private upstream failure")

        worker = ProcessingTaskWorker(self.service, fail)
        with patch("services.processing_task_service.logger.exception"):
            worker.start()
            try:
                worker.enqueue(task["id"])
                self.assertTrue(worker.join_idle(timeout=2))
            finally:
                worker.stop()
        failed = self.service.get(task["id"])
        self.assertEqual((failed["status"], failed["stage"]), ("failed", "extracting_audio"))
        self.assertEqual(failed["error"]["code"], "UNEXPECTED_ERROR")
        self.assertNotIn("private upstream failure", str(failed))

    def test_deferred_retry_releases_thread_and_resumes_same_task(self):
        from services.bcut_asr_service import DeferredRetry
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        deferred_task, _ = self.service.create_or_get_active("owner", source)
        other_task, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-2"})
        calls = []
        resumed = threading.Event()
        other_done = threading.Event()
        clock = {"now": 1000.0}
        deferred_once = {"done": False}

        def processor(task, report):
            calls.append(task["id"])
            if task["id"] == deferred_task["id"] and not deferred_once["done"]:
                deferred_once["done"] = True
                raise DeferredRetry({"task_id": task["id"], "run_id": "run-1", "remote_task_id": "task",
                                     "retry_count": 1, "retry_limit": 3, "delay_seconds": 10.0,
                                     "next_at": clock["now"] + 10.0})
            if task["id"] == other_task["id"]:
                other_done.set()
            if task["id"] == deferred_task["id"]:
                resumed.set()
            return {"run_id": "run-1", "note_id": "note"}

        worker = ProcessingTaskWorker(self.service, processor, clock=lambda: clock["now"])
        worker.start()
        try:
            worker.enqueue(deferred_task["id"])
            self.assertTrue(worker.join_idle(timeout=2))
            parked = self.service.get(deferred_task["id"])
            self.assertEqual(parked["status"], "waiting_retry")
            self.assertEqual(parked["waiting_retry"]["retry_count"], 1)
            # The worker thread is free: another task completes while the first waits.
            worker.enqueue(other_task["id"])
            self.assertTrue(other_done.wait(timeout=2))
            self.assertTrue(worker.join_idle(timeout=2))
            self.assertEqual(self.service.get(other_task["id"])["status"], "completed")
            self.assertEqual(self.service.get(deferred_task["id"])["status"], "waiting_retry")
            # Advance the fake clock to the due time: the same task is resumed.
            clock["now"] += 11.0
            self.assertTrue(self._wait_until(lambda: self.service.get(deferred_task["id"])["status"] == "completed", timeout=3))
            self.assertTrue(resumed.is_set())
            self.assertTrue(worker.join_idle(timeout=2))
        finally:
            worker.stop()
        finished = self.service.get(deferred_task["id"])
        self.assertEqual(finished["status"], "completed")
        self.assertNotIn("waiting_retry", finished)

    def test_due_retry_is_claimed_before_next_queued_task_without_preemption(self):
        from services.bcut_asr_service import DeferredRetry
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        deferred_task, _ = self.service.create_or_get_active("owner", source)
        filler, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-filler"})
        clock = {"now": 1000.0}
        lock = threading.Lock()
        active = {"count": 0, "peak": 0}
        deferred_once = {"done": False}
        filler_entered = threading.Event()
        release_filler = threading.Event()
        filler_done = threading.Event()
        resumed = threading.Event()
        run_order = []

        def processor(task, report):
            with lock:
                active["count"] += 1
                active["peak"] = max(active["peak"], active["count"])
                run_order.append(task["id"])
            try:
                if task["id"] == deferred_task["id"] and not deferred_once["done"]:
                    deferred_once["done"] = True
                    raise DeferredRetry({"task_id": task["id"], "run_id": "run-1", "remote_task_id": "task",
                                         "retry_count": 1, "retry_limit": 3, "delay_seconds": 10.0,
                                         "next_at": clock["now"] + 10.0})
                if task["id"] == filler["id"]:
                    filler_entered.set()
                    release_filler.wait(timeout=3)
                    filler_done.set()
                if task["id"] == deferred_task["id"]:
                    resumed.set()
                return {"run_id": "run-1", "note_id": "note"}
            finally:
                with lock:
                    active["count"] -= 1

        worker = ProcessingTaskWorker(self.service, processor, clock=lambda: clock["now"])
        worker.start()
        try:
            worker.enqueue(deferred_task["id"])
            self.assertTrue(worker.join_idle(timeout=2))
            # The filler blocks while the fake clock crosses the due time with
            # more ordinary tasks already queued: no preemption is allowed.
            worker.enqueue(filler["id"])
            self.assertTrue(filler_entered.wait(timeout=2))
            for index in range(3):
                extra, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": f"extra-{index}"})
                worker.enqueue(extra["id"])
            clock["now"] += 11.0
            self.assertFalse(resumed.wait(timeout=0.1))
            self.assertEqual(self.service.get(deferred_task["id"])["status"], "waiting_retry")
            self.assertEqual(active["peak"], 1)
            release_filler.set()
            self.assertTrue(filler_done.wait(timeout=2))
            self.assertTrue(resumed.wait(timeout=2))
            self.assertTrue(worker.join_idle(timeout=2))
        finally:
            release_filler.set()
            worker.stop()
        self.assertEqual(active["peak"], 1)
        # Right after the running task finished, the due retry was claimed
        # before the next ordinary queued task, reusing the same task record.
        self.assertEqual(run_order[:3], [deferred_task["id"], filler["id"], deferred_task["id"]])
        finished = self.service.get(deferred_task["id"])
        self.assertEqual(finished["id"], deferred_task["id"])
        self.assertEqual(finished["status"], "completed")
        self.assertEqual([item["status"] for item in self.service.list_owned("owner")], ["completed"] * 5)

    def test_scan_failure_is_logged_backed_off_and_worker_keeps_draining(self):
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        task, _ = self.service.create_or_get_active("owner", source)
        due_task, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-2"})
        self.service.transition(due_task["id"], "running", stage="transcribing")
        self.service.defer_for_retry(due_task["id"], {"next_at": 1000.0, "token": "tok", "retry_count": 1})
        # The fake clock advances with real time so queue waits (which sleep for
        # the capped timeout) wake the loop when the backoff elapses.
        origin = time.monotonic()
        clock = {"now": lambda: 1000.0 + (time.monotonic() - origin)}
        real_due = self.service.due_waiting_retry
        failures = {"due": 1}
        seen = {"due_calls": 0}
        real_scan_failed = ProcessingTaskWorker._scan_failed
        backoff_seen = []

        def record_backoff(self, error):
            real_scan_failed(self, error)
            backoff_seen.append(self._backoff_until - clock["now"]())

        def flaky_due(now=None):
            seen["due_calls"] += 1
            if failures["due"]:
                failures["due"] -= 1
                raise OSError("temporary storage read failure")
            return real_due(now)

        self.service.due_waiting_retry = flaky_due
        worker = ProcessingTaskWorker(self.service, lambda _task, _report: {"run_id": "run", "note_id": "note"},
                                      clock=clock["now"])
        worker._scan_failed = record_backoff.__get__(worker)
        with patch("services.processing_task_service.logger.warning") as warning, \
                patch("services.processing_task_service.log_processing_event") as log:
            worker.start()
            try:
                worker.enqueue(task["id"])
                self.assertTrue(worker.join_idle(timeout=2))
                self.assertEqual(self.service.get(task["id"])["status"], "completed")
                # The failed scan was logged and scheduled a bounded backoff.
                self.assertTrue(warning.called)
                log.assert_any_call("task_scan_failed", error=unittest.mock.ANY)
                self.assertTrue(backoff_seen)
                self.assertGreater(backoff_seen[0], 0)
                self.assertLessEqual(backoff_seen[0], worker.SCAN_BACKOFF_MAX_SECONDS)
                # An ordinary task enqueued right away is still consumed (during
                # or right after the short bounded backoff).
                other, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-3"})
                worker.enqueue(other["id"])
                self.assertTrue(worker.join_idle(timeout=2))
                self.assertEqual(self.service.get(other["id"])["status"], "completed")
                # Once the backoff elapses the due task is claimed and resumed
                # with the same task record.
                self.assertTrue(self._wait_until(lambda: self.service.get(due_task["id"])["status"] == "completed", timeout=4))
                self.assertTrue(worker.join_idle(timeout=2))
            finally:
                worker.stop()
        self.assertEqual(self.service.get(due_task["id"])["status"], "completed")
        self.assertGreaterEqual(seen["due_calls"], 2)
        self.assertFalse(worker._thread.is_alive())

    def test_scan_failure_on_empty_queue_recovers_without_enqueue(self):
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        due_task, _ = self.service.create_or_get_active("owner", source)
        self.service.transition(due_task["id"], "running", stage="transcribing")
        self.service.defer_for_retry(due_task["id"], {"next_at": 1000.0, "token": "tok", "retry_count": 1})
        # The fake clock advances with real time so the (real) capped queue wait
        # elapses when the backoff does; nothing is enqueued while waiting.
        origin = time.monotonic()
        clock = {"now": lambda: 1000.0 + (time.monotonic() - origin)}
        real_due = self.service.due_waiting_retry
        failures = {"due": 1}

        def flaky_due(now=None):
            if failures["due"]:
                failures["due"] -= 1
                raise OSError("temporary storage read failure")
            return real_due(now)

        self.service.due_waiting_retry = flaky_due
        seen = []
        worker = ProcessingTaskWorker(self.service, lambda task, _report: (seen.append(task["id"]) or {"run_id": "run", "note_id": "note"}),
                                      clock=clock["now"])
        self.addCleanup(worker.stop)
        with patch("services.processing_task_service.logger.warning") as warning:
            worker.start()
            # The first idle scan fails; the wait must stay finite so the loop
            # wakes on its own and claims the due retry without any enqueue.
            self.assertTrue(self._wait_until(lambda: self.service.get(due_task["id"])["status"] == "completed", timeout=4))
        self.assertTrue(warning.called)
        self.assertEqual(seen, [due_task["id"]])
        self.assertEqual(failures["due"], 0)
        worker.stop()
        self.assertFalse(worker._thread.is_alive())

    def test_scan_failure_at_dequeue_keeps_held_item_and_claims_due_retry_first(self):
        # Regression: the retry fell due exactly when the ordinary item was
        # dequeued and the following due scan raised OSError. The held item
        # must not be released/run as if nothing were due; the worker backs
        # off, rescans, claims the due retry first, then runs the held item
        # exactly once and settles each queue item with one ``task_done``.
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        due_task, _ = self.service.create_or_get_active("owner", source)
        ordinary, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-2"})
        self.service.transition(due_task["id"], "running", stage="transcribing")
        self.service.defer_for_retry(due_task["id"], {"next_at": 1010.0, "token": "tok", "retry_count": 1})
        origin = time.monotonic()
        clock = {"base": 1000.0, "origin": origin}
        clock["now"] = lambda: clock["base"] + (time.monotonic() - clock["origin"])
        real_due = self.service.due_waiting_retry
        failures = {"scan": 0, "injected": False}
        state = {"dequeued": False}
        seen = []
        finished = threading.Event()
        scan_failed = threading.Event()

        def due_waiting_retry(now=None):
            # The due scan reads the persisted task list; only the first scan
            # after the dequeue fails (injected after the ordinary item was
            # taken from the queue), every later scan succeeds.
            result = real_due(now)
            if state["dequeued"] and not failures["injected"]:
                failures["injected"] = True
                scan_failed.set()
                raise OSError("temporary storage read failure")
            return result

        self.service.due_waiting_retry = due_waiting_retry

        class CountingAdvancingQueue(queue.Queue):
            def __init__(inner):
                super().__init__()
                inner.done_calls = 0
                inner.put_calls = 0

            def put(inner, item, *args, **kwargs):
                inner.put_calls += 1
                return super().put(item, *args, **kwargs)

            def get(inner, *args, **kwargs):
                item = super().get(*args, **kwargs)
                # The retry is not due before dequeue; it falls due exactly
                # when the ordinary item is taken from the queue, and only
                # the scan after this dequeue fails.
                if isinstance(item, str) and item == ordinary["id"] and not state["dequeued"]:
                    state["dequeued"] = True
                    clock["base"] = 1010.0
                    clock["origin"] = time.monotonic()
                return item

            def task_done(inner):
                inner.done_calls += 1
                super().task_done()

        def processor(task, _report):
            seen.append(task["id"])
            if task["id"] == ordinary["id"]:
                finished.set()
            return {"run_id": "run-1", "note_id": "note"}

        worker = ProcessingTaskWorker(self.service, processor, clock=lambda: clock["now"]())
        worker._queue = CountingAdvancingQueue()
        self.addCleanup(worker.stop)
        with patch("services.processing_task_service.logger.warning") as warning:
            worker.start()
            self.assertTrue(self._wait_until(lambda: clock["now"]() >= 1000.0 + 3.0, timeout=3))
            # The retry is not due yet and the failure was not injected.
            self.assertEqual(failures["scan"], 0)
            worker.enqueue(ordinary["id"])
            self.assertTrue(scan_failed.wait(timeout=3), f"seen={seen} pending={worker._pending_task_id} backoff={worker._backoff_until}")
            # Poll: the ordinary task finishes shortly after the bounded
            # backoff of the injected failure has elapsed.
            self.assertTrue(self._wait_until(finished.is_set, timeout=4), f"seen={seen} pending={worker._pending_task_id} backoff={worker._backoff_until} now={clock['now']()}")
            self.assertTrue(worker.join_idle(timeout=3))
        self.assertTrue(state["dequeued"])
        self.assertTrue(failures["injected"])
        self.assertTrue(scan_failed.is_set())
        self.assertTrue(warning.called)
        self.assertEqual(seen, [due_task["id"], ordinary["id"]])
        self.assertEqual(seen.count(ordinary["id"]), 1)
        self.assertEqual(self.service.get(ordinary["id"])["status"], "completed")
        self.assertEqual(self.service.get(due_task["id"])["status"], "completed")
        # One enqueue, settled exactly once; stop puts nothing on the queue.
        self.assertEqual(worker._queue.put_calls, 1)
        self.assertEqual(worker._queue.done_calls, 1)
        worker.stop()
        self.assertFalse(worker._thread.is_alive())
        self.assertEqual(worker._queue.put_calls, 1)
        self.assertEqual(worker._queue.done_calls, 1)
        self.assertTrue(worker.join_idle(timeout=1))

    def test_claim_failure_is_logged_backed_off_and_both_task_kinds_continue(self):
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        due_task, _ = self.service.create_or_get_active("owner", source)
        self.service.transition(due_task["id"], "running", stage="transcribing")
        self.service.defer_for_retry(due_task["id"], {"next_at": 1000.0, "token": "tok", "retry_count": 1})
        ordinary, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-2"})
        origin = time.monotonic()
        clock = {"now": lambda: 1000.0 + (time.monotonic() - origin)}
        real_claim = self.service.claim_waiting_retry
        failures = {"claim": 1}
        claims = {"count": 0}

        def flaky_claim(task_id, **kwargs):
            claims["count"] += 1
            if failures["claim"]:
                failures["claim"] -= 1
                raise OSError("temporary storage read failure")
            return real_claim(task_id, **kwargs)

        self.service.claim_waiting_retry = flaky_claim
        seen = []
        worker = ProcessingTaskWorker(self.service, lambda task, _report: (seen.append(task["id"]) or {"run_id": "run", "note_id": "note"}),
                                      clock=clock["now"])
        self.addCleanup(worker.stop)
        with patch("services.processing_task_service.logger.warning") as warning, \
                patch("services.processing_task_service.log_processing_event") as log:
            worker.start()
            # The first claim fails: logged with a bounded backoff, the task
            # stays waiting_retry and the worker keeps running.
            self.assertTrue(self._wait_until(lambda: failures["claim"] == 0, timeout=2))
            self.assertTrue(warning.called)
            log.assert_any_call("task_scan_failed", error=unittest.mock.ANY)
            self.assertGreater(worker._backoff_until - clock["now"](), 0)
            self.assertLessEqual(worker._backoff_until - clock["now"](), worker.SCAN_BACKOFF_MAX_SECONDS)
            # An ordinary task is still consumed during the backoff (or right
            # after it, when the bounded backoff elapses before the enqueue is
            # processed); either way the retry is never skipped and the same
            # task record is resumed afterwards.
            worker.enqueue(ordinary["id"])
            self.assertTrue(worker.join_idle(timeout=2))
            self.assertEqual(self.service.get(ordinary["id"])["status"], "completed")
            self.assertIn(seen[0], (ordinary["id"], due_task["id"]))
            self.assertEqual(set(seen[:2]), {ordinary["id"], due_task["id"]})
            # The due retry is resumed as the same task record.
            self.assertTrue(self._wait_until(lambda: self.service.get(due_task["id"])["status"] == "completed", timeout=3))
        self.assertEqual(set(seen), {ordinary["id"], due_task["id"]})
        self.assertEqual(len(seen), 2)
        self.assertGreaterEqual(claims["count"], 2)
        worker.stop()
        self.assertFalse(worker._thread.is_alive())

    def test_due_retry_persisted_before_start_is_claimed_before_queued_task(self):
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        due_task, _ = self.service.create_or_get_active("owner", source)
        ordinary, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-2"})
        self.service.transition(due_task["id"], "running", stage="transcribing")
        self.service.defer_for_retry(due_task["id"], {"task_id": due_task["id"], "remote_task_id": "remote-1",
                                                       "retry_count": 1, "retry_limit": 3, "delay_seconds": 10.0,
                                                       "next_at": 1000.0, "token": "tok"})
        clock = {"now": 1005.0}
        seen = []
        resumed = threading.Event()

        def processor(task, _report):
            seen.append((task["id"], task.get("run_id"), (task.get("waiting_retry") or {}).get("remote_task_id")))
            if task["id"] == due_task["id"]:
                resumed.set()
            return {"run_id": "run-1", "note_id": "note"}

        worker = ProcessingTaskWorker(self.service, processor, clock=lambda: clock["now"])
        self.addCleanup(worker.stop)
        # Both are queued before start: the due retry must still be claimed first.
        worker.enqueue(ordinary["id"])
        worker.start()
        try:
            self.assertTrue(resumed.wait(timeout=3))
            self.assertTrue(worker.join_idle(timeout=3))
        finally:
            worker.stop()
        self.assertEqual([item[0] for item in seen], [due_task["id"], ordinary["id"]])
        # The resumed attempt reuses the persisted ProcessingTask record and remote binding.
        self.assertEqual(seen[0], (due_task["id"], None, "remote-1"))
        finished = self.service.get(due_task["id"])
        self.assertEqual((finished["id"], finished["status"]), (due_task["id"], "completed"))
        self.assertNotIn("waiting_retry", finished)
        self.assertEqual(self.service.get(ordinary["id"])["status"], "completed")
        self.assertFalse(worker._thread.is_alive())

    def test_held_ordinary_task_runs_after_due_retry_and_is_never_dropped(self):
        # Regression: an ordinary task taken from the queue while a deferred
        # retry just became due used to be released with ``task_done`` and
        # left ``queued`` forever. It must stay pending, run exactly once after
        # the retry, and also survive a scan/claim failure backoff.
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        due_task, _ = self.service.create_or_get_active("owner", source)
        ordinary, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-2"})
        self.service.transition(due_task["id"], "running", stage="transcribing")
        self.service.defer_for_retry(due_task["id"], {"next_at": 1000.0, "token": "tok", "retry_count": 1})
        origin = time.monotonic()
        clock = {"jump": 0.0}
        clock["now"] = lambda: 1000.0 + (time.monotonic() - origin) + clock["jump"]
        real_claim = self.service.claim_waiting_retry
        real_due = self.service.due_waiting_retry
        # The worker idles (nothing is due yet). The fake clock advances to
        # ``next_at`` exactly when the worker takes the ordinary item from the
        # queue, so the due retry falls due at dequeue time. ``mode`` selects
        # the path: ``claim`` claims the retry, ``scan`` makes the due scan
        # fail once, ``claim_error`` makes the claim fail once. The held
        # ordinary item must survive all three and run exactly once after the
        # retry.
        mode = self._held_task_mode
        # ``scan`` fails the post-dequeue due scan once, ``claim_error`` fails
        # the claim once, ``claim_error_twice`` fails the claim until the
        # bounded backoff (0.5s then 1s) has elapsed, ``stale`` removes the
        # deferred task from storage after dequeue so no due retry remains.
        failures = {"scan": 1 if mode == "scan" else 0,
                    "claim": 1 if mode == "claim_error" else (2 if mode == "claim_error_twice" else 0)}
        seen = []
        lock = threading.Lock()
        finished = threading.Event()
        state = {"dequeued": False}

        class AdvancingQueue(queue.Queue):
            def get(inner, *args, **kwargs):
                item = super().get(*args, **kwargs)
                if isinstance(item, str) and item == ordinary["id"] and not state["dequeued"]:
                    state["dequeued"] = True
                    clock["jump"] = 5.0
                    if mode == "stale":
                        tasks = [task for task in self.service._read() if task.get("id") != due_task["id"]]
                        self.service._write(tasks)
                        # The deferred task is gone (already completed or
                        # removed): the held ordinary task must not wait for it.
                        clock["jump"] = 0.0
                return item

        def due_waiting_retry(now=None):
            if failures["scan"]:
                failures["scan"] -= 1
                raise OSError("temporary storage read failure")
            return real_due(now)

        def flaky_claim(task_id, **kwargs):
            if failures["claim"]:
                failures["claim"] -= 1
                raise OSError("temporary storage read failure")
            return real_claim(task_id, **kwargs)

        self.service.due_waiting_retry = due_waiting_retry
        self.service.claim_waiting_retry = flaky_claim

        def processor(task, _report):
            with lock:
                seen.append(task["id"])
                if task["id"] == ordinary["id"]:
                    finished.set()
            return {"run_id": "run", "note_id": "note"}

        worker = ProcessingTaskWorker(self.service, processor, clock=clock["now"])
        worker._queue = AdvancingQueue()
        self.addCleanup(worker.stop)
        with patch("services.processing_task_service.logger.warning") as warning:
            worker.start()
            # The worker idles until the ordinary task is enqueued; the fake
            # clock reaches next_at as soon as that item is dequeued.
            self.assertTrue(self._wait_until(lambda: clock["now"]() >= 1000.0 + 3.0, timeout=3))
            worker.enqueue(ordinary["id"])
            self.assertTrue(finished.wait(timeout=5))
            self.assertTrue(worker.join_idle(timeout=5))
        self.assertTrue(state["dequeued"])
        if mode in ("claim", "stale"):
            # A claimed retry or a vanished deferred task is not a failure.
            self.assertFalse(warning.called)
        else:
            self.assertTrue(warning.called)
        self.assertEqual(seen, [due_task["id"], ordinary["id"]])
        self.assertEqual(seen.count(ordinary["id"]), 1)
        self.assertEqual(self.service.get(ordinary["id"])["status"], "completed")
        if mode == "stale":
            self.assertIsNone(self.service.get(due_task["id"]))
        else:
            self.assertEqual(self.service.get(due_task["id"])["status"], "completed")
        worker.stop()
        self.assertFalse(worker._thread.is_alive())

    def test_held_ordinary_task_survives_due_retry_at_dequeue_time(self):
        for mode in ("claim", "scan", "claim_error", "claim_error_twice", "stale"):
            with self.subTest(mode=mode):
                self._held_task_mode = mode
                self.test_held_ordinary_task_runs_after_due_retry_and_is_never_dropped()

    def test_stale_queue_item_is_released_once_and_does_not_block_later_tasks(self):
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        done_task, _ = self.service.create_or_get_active("owner", source)
        later, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-2"})
        self.service.transition(done_task["id"], "running", stage="preparing")
        self.service.transition(done_task["id"], "completed", stage="completed")
        seen = []
        later_done = threading.Event()

        class CountingQueue(queue.Queue):
            def __init__(inner):
                super().__init__()
                inner.done_calls = 0

            def task_done(inner):
                inner.done_calls += 1
                super().task_done()

        def processor(task, _report):
            seen.append(task["id"])
            later_done.set()
            return {"run_id": "run", "note_id": "note"}

        worker = ProcessingTaskWorker(self.service, processor)
        worker._queue = CountingQueue()
        self.addCleanup(worker.stop)
        worker.start()
        try:
            # A duplicate/stale queue entry for an already completed task, a
            # missing task id, then a runnable task: none may be blocked.
            worker.enqueue(done_task["id"])
            worker.enqueue("missing-task-id")
            worker.enqueue(later["id"])
            self.assertTrue(later_done.wait(timeout=3))
            self.assertTrue(worker.join_idle(timeout=3))
        finally:
            worker.stop()
        self.assertEqual(seen, [later["id"]])
        # Three enqueued items, each settled exactly once; stop adds none.
        self.assertEqual(worker._queue.done_calls, 3)
        self.assertEqual(self.service.get(later["id"])["status"], "completed")
        self.assertEqual(self.service.get(done_task["id"])["status"], "completed")
        self.assertFalse(worker._thread.is_alive())
        self.assertTrue(worker.join_idle(timeout=1))

    def test_stop_from_idle_settles_nothing_and_restart_consumes_new_tasks(self):
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        first, _ = self.service.create_or_get_active("owner", source)
        second, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-2"})
        seen = []

        def processor(task, _report):
            seen.append(task["id"])
            return {"run_id": "run", "note_id": "note"}

        worker = ProcessingTaskWorker(self.service, processor)
        self.addCleanup(worker.stop)
        worker.start()
        try:
            # Idle stop: nothing is put on the queue and join_idle returns.
            self.assertTrue(self._wait_until(lambda: worker._thread.is_alive(), timeout=2))
            worker.stop()
            self.assertFalse(worker._thread.is_alive())
            self.assertTrue(worker._queue.empty())
            self.assertTrue(worker.join_idle(timeout=1))
            # Restart on the same worker/queue: a new task is consumed and settled.
            worker.start()
            worker.enqueue(first["id"])
            self.assertTrue(worker.join_idle(timeout=2))
            self.assertEqual(self.service.get(first["id"])["status"], "completed")
            # A second restart keeps serving and settles each item once.
            worker.stop()
            self.assertTrue(worker.join_idle(timeout=1))
            worker.start()
            worker.enqueue(second["id"])
            self.assertTrue(worker.join_idle(timeout=2))
            self.assertEqual(self.service.get(second["id"])["status"], "completed")
            self.assertTrue(worker._thread.is_alive())
        finally:
            worker.stop()
        self.assertEqual(seen, [first["id"], second["id"]])
        self.assertFalse(worker._thread.is_alive())
        self.assertTrue(worker.join_idle(timeout=1))

    def test_stop_while_holding_item_in_backoff_settles_only_held_item_and_keeps_backlog(self):
        # Regression: stopping while one item is held in backoff and three more
        # are queued used to re-queue the first backlog item via the sentinel
        # drain (reordering FIFO and leaving its dequeue unsettled), so
        # ``join_idle`` timed out after restart. Stopping must settle only the
        # held item once, leave the backlog untouched, and a restart must
        # consume the backlog in order followed by new work.
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        held_task, _ = self.service.create_or_get_active("owner", source)
        backlog = [self.service.create_or_get_active("owner", {**source, "lecture_id": f"lecture-{index}"})[0]
                   for index in range(1, 4)]
        next_task, _ = self.service.create_or_get_active("owner", {**source, "lecture_id": "lecture-4"})
        real_due = self.service.due_waiting_retry
        scan_failures = {"remaining": 2}
        failed = threading.Event()

        def flaky_due(now=None):
            if scan_failures["remaining"]:
                scan_failures["remaining"] -= 1
                failed.set()
                raise OSError("temporary storage read failure")
            return real_due(now)

        self.service.due_waiting_retry = flaky_due
        seen = []

        class CountingQueue(queue.Queue):
            def __init__(inner):
                super().__init__()
                inner.done_calls = 0
                inner.put_calls = 0

            def put(inner, item, *args, **kwargs):
                inner.put_calls += 1
                return super().put(item, *args, **kwargs)

            def task_done(inner):
                inner.done_calls += 1
                super().task_done()

        worker = ProcessingTaskWorker(self.service, lambda task, _report: (seen.append(task["id"]) or {"run_id": "run", "note_id": "note"}))
        worker._queue = CountingQueue()
        self.addCleanup(worker.stop)
        with patch("services.processing_task_service.logger.warning"), patch("services.processing_task_service.log_processing_event"):
            worker.start()
            try:
                # Enqueue while scans fail: the first ordinary item is taken
                # and held in the bounded backoff without running or settling;
                # three more items stay queued behind it.
                for task in [held_task] + backlog:
                    worker.enqueue(task["id"])
                self.assertTrue(failed.wait(timeout=2))
                self.assertTrue(self._wait_until(lambda: worker._pending_task_id == held_task["id"], timeout=2))
                self.assertEqual(seen, [])
                worker.stop()
                self.assertFalse(worker._thread.is_alive())
                # Only the held dequeue is settled; the three backlog items
                # stay queued, in order and still unsettled.
                self.assertEqual(worker._queue.done_calls, 1)
                self.assertEqual(worker._queue.put_calls, 4)
                self.assertEqual(list(worker._queue.queue), [task["id"] for task in backlog])
                self.assertFalse(worker.join_idle(timeout=0.2))
                # The stopped worker never ran the held task; restarting serves
                # the backlog in order, then new work, and join_idle succeeds.
                self.assertEqual(seen, [])
                scan_failures["remaining"] = 0
                worker.start()
                worker.enqueue(next_task["id"])
                self.assertTrue(worker.join_idle(timeout=3))
                expected = [task["id"] for task in backlog] + [next_task["id"]]
                self.assertEqual(seen, expected)
                for task_id in expected:
                    self.assertEqual(self.service.get(task_id)["status"], "completed")
                self.assertEqual(self.service.get(held_task["id"])["status"], "queued")
                self.assertEqual(worker._queue.put_calls, 5)
                self.assertEqual(worker._queue.done_calls, 5)
            finally:
                worker.stop()
        self.assertFalse(worker._thread.is_alive())
        self.assertTrue(worker.join_idle(timeout=1))

    def test_enqueue_after_stop_signal_before_exit_stays_queued_and_runs_fifo_on_restart(self):
        # Regression: with the worker idle in its queue wait, a stop signal
        # followed by one more enqueue before the thread exited lost that item
        # (queue length and unsettled count both dropped 1 -> 0) so a restart
        # never ran it. Stop state and non-blocking dequeue share one lock, so
        # anything enqueued after the stop signal stays queued, in FIFO order
        # and unsettled, until the restarted worker consumes it.
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        tasks = [self.service.create_or_get_active("owner", {**source, "lecture_id": f"lecture-{index}"})[0]
                 for index in range(4)]
        seen = []

        def processor(task, _report):
            seen.append(task["id"])
            return {"run_id": "run", "note_id": "note"}

        worker = ProcessingTaskWorker(self.service, processor)
        self.addCleanup(worker.stop)
        worker.start()
        # The idle worker is now waiting in the condition wait with an empty
        # queue. Stop it, then enqueue one item before the thread exits.
        self.assertTrue(self._wait_until(lambda: worker._waiting_idle, timeout=2))
        worker.stop()
        worker.enqueue(tasks[0]["id"])
        self.assertFalse(worker._thread.is_alive())
        self.assertEqual(list(worker._queue.queue), [tasks[0]["id"]])
        self.assertEqual(worker._queue.unfinished_tasks, 1)
        self.assertFalse(worker.join_idle(timeout=0.2))
        self.assertEqual(seen, [])
        self.assertEqual(self.service.get(tasks[0]["id"])["status"], "queued")
        # Restart: the post-stop item runs first, followed by newly enqueued
        # items in FIFO order, each settled once, and join_idle() succeeds.
        worker.start()
        for task in tasks[1:]:
            worker.enqueue(task["id"])
        self.assertTrue(worker.join_idle(timeout=3))
        self.assertEqual(seen, [task["id"] for task in tasks])
        for task in tasks:
            self.assertEqual(self.service.get(task["id"])["status"], "completed")
        self.assertTrue(worker._queue.empty())
        self.assertEqual(worker._queue.unfinished_tasks, 0)
        worker.stop()
        self.assertTrue(worker.join_idle(timeout=1))

    def test_enqueue_during_stop_after_signal_before_thread_exit_stays_queued_for_restart(self):
        # Regression: an item enqueued in the window after the stop signal is
        # observed but before the worker thread exits used to be lost (queue
        # length and unsettled count both dropped) so a restart never ran it.
        # The item must stay queued and unsettled, run first after restart in
        # FIFO order, and join_idle() must succeed.
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        tasks = [self.service.create_or_get_active("owner", {**source, "lecture_id": f"lecture-{index}"})[0]
                 for index in range(3)]
        seen = []

        def processor(task, _report):
            seen.append(task["id"])
            return {"run_id": "run", "note_id": "note"}

        worker = ProcessingTaskWorker(self.service, processor)
        self.addCleanup(worker.stop)
        real_dequeue = worker._dequeue
        in_window = threading.Event()
        release = threading.Event()
        gate = {"used": False}

        def gated_dequeue(timeout):
            item = real_dequeue(timeout)
            # The worker has taken no item and is about to see the stop flag;
            # hold it here so the stop() caller returns while the thread is
            # still alive, leaving the window open for an enqueue.
            if item is None and worker._stopping and not gate["used"]:
                gate["used"] = True
                in_window.set()
                release.wait(timeout=2)
            return item

        worker._dequeue = gated_dequeue
        worker.start()
        try:
            # The worker is now inside its idle queue wait.
            self.assertTrue(self._wait_until(lambda: worker._waiting_idle, timeout=2))
            stop_thread = threading.Thread(target=worker.stop, daemon=True)
            stop_thread.start()
            self.assertTrue(in_window.wait(timeout=2))
            # The thread has seen the stop signal but has not exited yet.
            self.assertTrue(worker._thread.is_alive())
            worker.enqueue(tasks[0]["id"])
            release.set()
            stop_thread.join(timeout=2)
            self.assertFalse(worker._thread.is_alive())
            self.assertEqual(list(worker._queue.queue), [tasks[0]["id"]])
            self.assertEqual(worker._queue.unfinished_tasks, 1)
            self.assertFalse(worker.join_idle(timeout=0.2))
            self.assertEqual(seen, [])
            self.assertEqual(self.service.get(tasks[0]["id"])["status"], "queued")
            # Restart: the item enqueued in the stop window runs first, then
            # newly enqueued items in FIFO order, and join_idle() succeeds.
            worker._dequeue = real_dequeue
            worker.start()
            for task in tasks[1:]:
                worker.enqueue(task["id"])
            self.assertTrue(worker.join_idle(timeout=3))
            self.assertEqual(seen, [task["id"] for task in tasks])
            for task in tasks:
                self.assertEqual(self.service.get(task["id"])["status"], "completed")
            self.assertEqual(worker._queue.unfinished_tasks, 0)
        finally:
            release.set()
            worker.stop()
        self.assertFalse(worker._thread.is_alive())
        self.assertTrue(worker.join_idle(timeout=1))

    def test_concurrent_start_and_stop_never_joins_unstarted_thread(self):
        # Regression: start() used to release the state lock before starting
        # the thread, so a concurrent stop() could join a thread that had not
        # been started yet (RuntimeError). Thread check, registration and start
        # now happen under the same lock; the join stays outside it.
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        task, _ = self.service.create_or_get_active("owner", source)
        seen = []
        worker = ProcessingTaskWorker(self.service, lambda item, _report: (seen.append(item["id"]) or {"run_id": "run", "note_id": "note"}))
        self.addCleanup(worker.stop)
        real_thread = threading.Thread
        allow_start = threading.Event()
        errors = []
        started = threading.Event()
        # Records every attempt to acquire the worker state lock, keyed by
        # the calling thread, so the test can wait until the concurrent call
        # really reached the lock instead of guessing with a sleep.
        lock_attempts = threading.local()

        stop_attempted = threading.Event()
        stop_probing = threading.Event()
        stop_probe = threading.Event()
        # Any barrier that times out instead of being released explicitly by
        # the test is recorded here so the assertions below fail loudly.
        gate_timeouts = []

        # (events appended to by every acquire attempt of the registered
        #  thread, non-blocking probe list, probe release event). The probe
        # list only exists once the concurrent call has attempted the lock.
        class ObservedLock:
            # Same interface as the state lock. Every acquire attempt made by
            # a thread that registered an observation is reported to it.
            def __init__(inner):
                inner._lock = original_lock

            def acquire(inner, *args, **kwargs):
                observation = getattr(lock_attempts, "observation", None)
                if observation is not None:
                    attempted, events, held_list, probing, release_probe = observation
                    events.append(attempted)
                    attempted.set()
                    if held_list is not None:
                        # Probe without blocking: report whether the state lock
                        # is really held right now, then wait for the test to
                        # release before the real blocking acquire. The state
                        # lock is the real non-re-entrant lock, so a successful
                        # probe means this call really took it and released it.
                        acquired = inner._lock.acquire(False)
                        if acquired:
                            inner._lock.release()
                        held_list.append(not acquired)
                        probing.set()
                        if not release_probe.wait(timeout=10):
                            gate_timeouts.append("probe")
                return inner._lock.acquire(*args, **kwargs)

            def release(inner):
                return inner._lock.release()

            def __enter__(inner):
                inner.acquire()
                return inner

            def __exit__(inner, *_exc):
                inner.release()

        class GatedThread(real_thread):
            def start(inner):
                # Runs under the worker state lock: announce the start and
                # hold it so a concurrent stop() reaches the lock while the
                # thread is registered but not started yet.
                started.set()
                # Only the test may release this gate, after it has observed
                # the probe result; a timeout is recorded as a failure.
                if not allow_start.wait(timeout=10):
                    gate_timeouts.append("start")
                super().start()

        def run_stop():
            lock_attempts.observation = (stop_attempted, stop_events, stop_held, stop_probing, stop_probe)
            try:
                worker.stop()
            except Exception as exc:  # pragma: no cover - assertion below reports it
                errors.append(exc)

        stop_held = []
        stop_events = []
        starter = stopper = None
        with patch("services.processing_task_service.Thread", GatedThread):
            original_lock = worker._state_lock
            worker._state_lock = ObservedLock()
            worker._state = threading.Condition(worker._state_lock)
            # Register the observation on this thread before any thread is
            # created so a start() racing ahead of the test cannot run
            # unintercepted.
            lock_attempts.observation = (stop_attempted, stop_events, stop_held, stop_probing, stop_probe)
            try:
                starter = real_thread(target=worker.start, daemon=True)
                starter.start()
                self.assertTrue(started.wait(timeout=2))
                # start() has registered the thread but not started it yet and
                # still holds the state lock, so stop() must block on it.
                stopper = real_thread(target=run_stop, daemon=True)
                stopper.start()
                self.assertTrue(stop_attempted.wait(timeout=2))
                self.assertTrue(stop_probing.wait(timeout=5))
                self.assertEqual(gate_timeouts, [])
                self.assertEqual(stop_held, [True])
                self.assertEqual(stop_events, [stop_attempted])
                # The test releases the still-blocked start() only now, so
                # the lock was held when stop() tried it.
                allow_start.set()
                stop_probe.set()
                starter.join(timeout=5)
                stopper.join(timeout=5)
                self.assertFalse(starter.is_alive())
                self.assertFalse(stopper.is_alive())
                # Neither barrier may have fallen through by timeout.
                self.assertEqual(gate_timeouts, [])
            finally:
                allow_start.set()
                stop_probe.set()
                for thread in (starter, stopper):
                    if thread is not None:
                        thread.join(timeout=5)
                worker._state_lock = original_lock
                worker._state = threading.Condition(original_lock)
        self.assertFalse(starter.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertEqual(errors, [])
        self.assertFalse(worker._thread.is_alive())
        self.assertTrue(worker.join_idle(timeout=1))
        # The worker still serves tasks after the concurrent start/stop.
        worker.start()
        try:
            worker.enqueue(task["id"])
            self.assertTrue(worker.join_idle(timeout=2))
            self.assertEqual(seen, [task["id"]])
        finally:
            worker.stop()
        self.assertFalse(worker._thread.is_alive())

    def test_concurrent_start_runs_a_single_worker(self):
        # Regression: two concurrent start() calls could both pass the liveness
        # check and start two worker threads. Only one worker may run.
        source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        task, _ = self.service.create_or_get_active("owner", source)
        seen = []
        worker = ProcessingTaskWorker(self.service, lambda item, _report: (seen.append(item["id"]) or {"run_id": "run", "note_id": "note"}))
        self.addCleanup(worker.stop)
        real_thread = threading.Thread
        entered_start = threading.Event()
        allow_start = threading.Event()
        created = []
        second_attempted = threading.Event()
        second_probing = threading.Event()
        second_probe = threading.Event()
        gate_timeouts = []
        second_held = []
        second_events = []
        errors = []
        lock_attempts = threading.local()

        class ObservedLock:
            # Same interface as the state lock. Every acquire attempt made by
            # a thread that registered an observation is reported to it.
            def __init__(inner):
                inner._lock = original_lock

            def acquire(inner, *args, **kwargs):
                observation = getattr(lock_attempts, "observation", None)
                if observation is not None:
                    attempted, events, held_list, probing, release_probe = observation
                    events.append(attempted)
                    attempted.set()
                    if held_list is not None:
                        # Probe without blocking: report whether the state lock
                        # is really held right now, then wait for the test to
                        # release before the real blocking acquire. The state
                        # lock is the real non-re-entrant lock, so a successful
                        # probe means this call really took it and released it.
                        acquired = inner._lock.acquire(False)
                        if acquired:
                            inner._lock.release()
                        held_list.append(not acquired)
                        probing.set()
                        if not release_probe.wait(timeout=10):
                            gate_timeouts.append("probe")
                return inner._lock.acquire(*args, **kwargs)

            def release(inner):
                return inner._lock.release()

            def __enter__(inner):
                inner.acquire()
                return inner

            def __exit__(inner, *_exc):
                inner.release()

        class GatedThread(real_thread):
            def __init__(inner, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(inner)

            def start(inner):
                entered_start.set()
                # Only the test may release this gate, after it has observed
                # the probe result; a timeout is recorded as a failure.
                if not allow_start.wait(timeout=10):
                    gate_timeouts.append("start")
                super().start()

        def run_second_start():
            lock_attempts.observation = (second_attempted, second_events, second_held, second_probing, second_probe)
            try:
                worker.start()
            except Exception as exc:  # pragma: no cover - assertion below reports it
                errors.append(exc)

        first = second = None
        with patch("services.processing_task_service.Thread", GatedThread):
            original_lock = worker._state_lock
            worker._state_lock = ObservedLock()
            worker._state = threading.Condition(worker._state_lock)
            try:
                first = real_thread(target=worker.start, daemon=True)
                first.start()
                self.assertTrue(entered_start.wait(timeout=2))
                second = real_thread(target=run_second_start, daemon=True)
                second.start()
                # The second start() has really tried to take the state lock
                # held by the first, so it cannot pass the liveness check and
                # start a second thread once the first releases the lock.
                self.assertTrue(second_attempted.wait(timeout=2))
                self.assertTrue(second_probing.wait(timeout=5))
                self.assertEqual(gate_timeouts, [])
                # The second start()'s first lock attempt found the state lock
                # held by the still-blocked first start(), so the second call
                # could not have run its liveness check before the first
                # released the lock.
                self.assertEqual(second_held, [True])
                self.assertEqual(second_events, [second_attempted])
                allow_start.set()
                second_probe.set()
                first.join(timeout=5)
                second.join(timeout=5)
                self.assertFalse(first.is_alive())
                self.assertFalse(second.is_alive())
                # Neither barrier may have fallen through by timeout.
                self.assertEqual(gate_timeouts, [])
            finally:
                allow_start.set()
                second_probe.set()
                for thread in (first, second):
                    if thread is not None:
                        thread.join(timeout=5)
                worker._state_lock = original_lock
                worker._state = threading.Condition(original_lock)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        try:
            self.assertEqual(len(created), 1)
            self.assertTrue(worker._thread.is_alive())
            self.assertIs(worker._thread, created[0])
            worker.enqueue(task["id"])
            self.assertTrue(worker.join_idle(timeout=2))
            self.assertEqual(seen, [task["id"]])
        finally:
            worker.stop()
        self.assertFalse(worker._thread.is_alive())
        self.assertTrue(worker.join_idle(timeout=1))

    _held_task_mode = "claim"

    @staticmethod
    def _wait_until(predicate, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()


class ProcessingTaskRouteTests(unittest.TestCase):
    def setUp(self):
        import app as app_module

        self.workspace = tempfile.TemporaryDirectory()
        self.service = ProcessingTaskService(Path(self.workspace.name) / "processing_tasks.json", retry_validator=lambda _task: None)
        self.app = app_module.create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="task-route-test")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="owner", username="owner", display_name="Owner")
        self.service_patch = patch("routes.task_routes.get_processing_task_service", return_value=self.service)
        self.enqueue_patch = patch("routes.task_routes.enqueue_processing_task")
        self.runtime_patch = patch("services.processing_task_runtime._task_service", self.service)
        self.lease_patch = patch("routes.look_routes._lecture_processing.registry", KeyedLockRegistry())
        account_service = SimpleNamespace(
            _lock=threading.RLock(),
            get_owned_account=lambda _owner, account: {"id": account},
            get_courses=lambda _owner, _account: [{"id": "c", "name": "Course"}],
            call=lambda _owner, _account, operation: operation(SimpleNamespace(get_lectures=lambda _course: [{"id": "l"}])),
        )
        self.account_patch = patch("services.tongji_account_service.get_tongji_account_service", new=lambda: account_service)
        self.service_patch.start()
        self.enqueue_mock = self.enqueue_patch.start()
        self.runtime_patch.start()
        self.lease_patch.start()
        self.account_patch.start()
        notes_path = Path(self.workspace.name) / "notes.json"
        notes_path.write_text("[]", encoding="utf-8")
        notes_patch = patch("services.note_service.DATA_FILE", notes_path)
        notes_patch.start()
        self.addCleanup(notes_patch.stop)

    def tearDown(self):
        self.enqueue_patch.stop()
        self.service_patch.stop()
        self.runtime_patch.stop()
        self.lease_patch.stop()
        self.account_patch.stop()
        self.workspace.cleanup()

    def test_lists_detail_and_retries_only_owned_failed_task(self):
        task, _created = self.service.create_or_get_active("owner", {"account_id": "a", "course_id": "c", "lecture_id": "l"})
        self.service.transition(task["id"], "running")
        self.service.transition(task["id"], "failed", error={"code": "ASR_FAILED", "message": "失败", "detail": ""})
        foreign, _created = self.service.create_or_get_active("other", {"account_id": "a", "course_id": "c", "lecture_id": "l"})

        listing = self.client.get("/api/tasks")
        detail = self.client.get(f"/api/tasks/{task['id']}")
        forbidden = self.client.get(f"/api/tasks/{foreign['id']}")
        retried = self.client.post(f"/api/tasks/{task['id']}/retry")

        self.assertEqual([item["id"] for item in listing.get_json()["data"]["tasks"]], [task["id"]])
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(forbidden.status_code, 404)
        self.assertEqual(retried.status_code, 202)
        self.enqueue_mock.assert_called_once_with(task["id"])

    def test_retry_route_rolls_back_on_enqueue_failure_and_rejects_duplicate(self):
        task, _ = self.service.create_or_get_active("owner", {"account_id": "a", "course_id": "c", "lecture_id": "l"})
        self.service.transition(task["id"], "running")
        self.service.transition(task["id"], "failed", error={"code": "ASR_FAILED"})
        previous = self.service.get(task["id"])
        self.enqueue_mock.side_effect = RuntimeError("Worker offline")
        response = self.client.post(f"/api/tasks/{task['id']}/retry")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.service.get(task["id"]), previous)
        self.enqueue_mock.side_effect = None
        self.assertEqual(self.client.post(f"/api/tasks/{task['id']}/retry").status_code, 202)
        self.assertEqual(self.client.post(f"/api/tasks/{task['id']}/retry").status_code, 409)

    def test_deletes_only_terminal_owned_tasks_and_bulk_clears_safe_statuses(self):
        completed, _created = self.service.create_or_get_active("owner", {"account_id": "a", "course_id": "c", "lecture_id": "done"})
        self.service.transition(completed["id"], "running")
        self.service.transition(completed["id"], "completed")
        cancelled, _created = self.service.create_or_get_active("owner", {"account_id": "a", "course_id": "c", "lecture_id": "cancelled"})
        self.service.transition(cancelled["id"], "running")
        self.service.transition(cancelled["id"], "cancelled")
        failed, _created = self.service.create_or_get_active("owner", {"account_id": "a", "course_id": "c", "lecture_id": "failed"})
        self.service.transition(failed["id"], "running")
        self.service.transition(failed["id"], "failed")
        running, _created = self.service.create_or_get_active("owner", {"account_id": "a", "course_id": "c", "lecture_id": "running"})
        self.service.transition(running["id"], "running")
        foreign, _created = self.service.create_or_get_active("other", {"account_id": "a", "course_id": "c", "lecture_id": "done"})
        self.service.transition(foreign["id"], "running")
        self.service.transition(foreign["id"], "completed")

        active_delete = self.client.delete(f"/api/tasks/{running['id']}")
        foreign_delete = self.client.delete(f"/api/tasks/{foreign['id']}")
        deleted = self.client.delete(f"/api/tasks/{failed['id']}")
        cleared = self.client.delete("/api/tasks")

        self.assertEqual(active_delete.status_code, 409)
        self.assertEqual(foreign_delete.status_code, 404)
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(cleared.get_json()["data"]["deleted_count"], 2)
        self.assertIsNotNone(self.service.get_owned(running["id"], "owner"))
        self.assertIsNotNone(self.service.get_owned(foreign["id"], "other"))

    def test_completed_task_resolves_current_note_by_source_and_preserves_history(self):
        from services.note_service import write_notes

        task, _ = self.service.create_or_get_active("owner", {"account_id": "a", "course_id": "c", "lecture_id": "l"})
        self.service.transition(task["id"], "running")
        original = self.service.transition(task["id"], "completed", note_id="old-note")
        write_notes([{"id": "current-note", "user_id": "owner", "source_type": "look", "source": task["source"]}])
        before = self.service.path.read_bytes()
        for payload in (
            self.client.get("/api/tasks").get_json()["data"]["tasks"][0],
            self.client.get(f'/api/tasks/{task["id"]}').get_json()["data"],
        ):
            self.assertEqual(payload["note_status"], "active")
            self.assertEqual(payload["current_note_id"], "current-note")
            self.assertEqual(payload["note_id"], "old-note")
        self.assertEqual(self.service.path.read_bytes(), before)
        self.assertEqual(self.service.get_owned(task["id"], "owner"), original)

    def test_task_refresh_reflects_note_deletion_without_changing_task(self):
        from services.note_service import write_notes

        task, _ = self.service.create_or_get_active("owner", {"account_id": "a", "course_id": "c", "lecture_id": "l"})
        self.service.transition(task["id"], "running")
        self.service.transition(task["id"], "completed", note_id="note")
        write_notes([{"id": "note", "user_id": "owner", "source_type": "look", "source": task["source"]}])
        before = self.service.path.read_bytes()
        self.assertEqual(self.client.get("/api/tasks").get_json()["data"]["tasks"][0]["note_status"], "active")
        note = {"id": "note", "user_id": "owner", "source_type": "look", "source": task["source"]}
        identity = {"owner_user_id": "owner", **task["source"]}
        snapshot = {"note_hash": "note", "manifest_hash": "manifest", "source": dict(task["source"]),
                    "title": "note", "course_name": "Course", "lecture_name": "Lecture"}
        with patch("services.note_service._look_delete_resources", return_value=([note], note, identity, snapshot)):
            self.assertEqual(self.client.delete("/api/notes/note").status_code, 200)
        for payload in (
            self.client.get("/api/tasks").get_json()["data"]["tasks"][0],
            self.client.get(f'/api/tasks/{task["id"]}').get_json()["data"],
        ):
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["note_status"], "deleted")
            self.assertEqual(payload["current_note_id"], "")
            self.assertEqual(payload["note_id"], "note")
        self.assertEqual(self.service.path.read_bytes(), before)

    def test_completed_task_missing_note_does_not_trust_cached_id_or_other_account(self):
        from services.note_service import write_notes

        task, _ = self.service.create_or_get_active("owner", {"account_id": "a", "course_id": "c", "lecture_id": "l"})
        self.service.transition(task["id"], "running")
        self.service.transition(task["id"], "completed", note_id="cached-note")
        write_notes([{"id": "cached-note", "user_id": "owner", "source_type": "look", "source": {**task["source"], "account_id": "other"}}])
        payload = self.client.get("/api/tasks").get_json()["data"]["tasks"][0]
        self.assertEqual(payload["note_status"], "missing")
        self.assertEqual(payload["current_note_id"], "")


if __name__ == "__main__":
    unittest.main()
