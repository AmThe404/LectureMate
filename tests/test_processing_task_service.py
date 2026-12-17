import tempfile
import threading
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
