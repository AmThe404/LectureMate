import tempfile
import json
import unittest
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask

from routes.folder_routes import folder_bp
from routes.note_routes import note_bp
from routes import look_routes
from services import lecture_processing_service, note_service
from services.bcut_asr_service import TranscriptArtifacts
from services.lecture_manifest_service import complete_attempt, create_attempt, read_manifest, update_attempt, write_manifest
from services.lecture_processing_service import KeyedLockRegistry
from services.processing_task_service import ProcessingTaskService


class LookNoteLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.output = Path(self.workspace.name) / "outputs"
        (Path(self.workspace.name) / "notes.json").write_text("[]", encoding="utf-8")
        self.identity = {"owner_user_id": "student", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        for target, value in (
            ("services.note_service.DATA_FILE", Path(self.workspace.name) / "notes.json"),
            ("routes.look_routes.DATA_FILE", Path(self.workspace.name) / "notes.json"),
            ("services.note_service.AUDIO_OUTPUT_FOLDER", self.output),
            ("routes.look_routes.AUDIO_OUTPUT_FOLDER", self.output),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        account_service = SimpleNamespace(
            _lock=threading.RLock(),
            get_owned_account=lambda _owner, account: {"id": account},
            get_courses=lambda _owner, _account: [{"id": "course", "name": "Course"}],
            call=lambda _owner, _account, operation: operation(SimpleNamespace(get_lectures=lambda _course: [{"id": "lecture"}])),
        )
        patcher = patch("services.tongji_account_service.get_tongji_account_service", new=lambda: account_service)
        patcher.start()
        self.addCleanup(patcher.stop)
        # These lifecycle tests are about Notes and manifests, not the separate
        # off-enrollment processing permission (covered by test_look_search).
        patcher = patch("routes.look_routes.require_search_processing_enabled")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("services.processing_task_runtime._task_service", new=ProcessingTaskService())
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("routes.look_routes._lecture_processing.registry", new=KeyedLockRegistry())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = look_routes.account_output_dir("student", "account", "course", "lecture")
        attempt = create_attempt(self.root, self.identity)
        self.generation = self.root / "generations" / attempt["run_id"]
        (self.generation / "slides").mkdir(parents=True)
        (self.generation / "slides/status.json").write_text('{"status": "skipped_no_slides", "count": 0}', encoding="utf-8")
        for name, content in {"notes.md": "note", "notes_status.json": json.dumps({"notes_status": "success"}), "transcript.txt": "transcript", "transcript.srt": "srt", "transcript.json": json.dumps({**self.identity, "utterances": [{"start_time": 0, "end_time": 10000, "transcript": "transcript"}]}), "lecture_analysis.json": json.dumps({"status": "success", "class_analysis": {"groups": [{"category": "other", "points": ["analysis"]}]}, "notifications": []}), "timeline.txt": "timeline", "slides/index.json": '{"items": []}'}.items():
            (self.generation / name).write_text(content, encoding="utf-8")
        self.app = Flask(__name__)
        self.app.secret_key = "test"
        self.app.register_blueprint(note_bp, url_prefix="/api/notes")
        self.app.register_blueprint(look_routes.look_bp, url_prefix="/api/look")
        self.app.register_blueprint(folder_bp, url_prefix="/api/folders")
        with self.app.test_request_context():
            self.note = self.sync_note()
        complete_attempt(self.root, attempt, look_routes._generation_artifacts(self.generation), self.note["id"])
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = "student"
            session["username"] = "student"

    def sync_note(self):
        return note_service.create_or_update_look_note("student", "course", "lecture", self.generation, account_id="account", username="student")

    def test_agent_save_preserves_published_manifest_and_artifacts(self):
        from flask import g, session
        from services.agent_action_service import SaveNoteResultAction
        from services.agent_conversation_service import ConversationStore
        from services.agent_note_service import process_note
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        conversations = ConversationStore()
        cid = conversations.create("student")
        with self.app.test_request_context(), patch("services.agent_conversation_service.conversation_store", conversations), \
                patch("services.ai_service.summarize_text", return_value={"summary": "saved summary"}):
            session.update(user_id="student", username="student")
            g.agent_conversation_id = cid
            g.agent_note_context = {"note_id": self.note["id"]}
            draft = process_note("student", {"operation": "summarize"})
            args = {"note_id": self.note["id"], "result_id": draft["result_id"], "conversation_id": cid, "mode": "append"}
            handler = SaveNoteResultAction()
            snapshot = handler.resolve("student", args)["snapshot"]
            handler.execute("student", self.note["id"], args, snapshot, "a" * 32)
            note = note_service.find_user_note(note_service.read_notes(), self.note["id"])
            self.assertEqual(note["content"], "note\n\nsaved summary")
            self.assertEqual(note["content_origin"], "user_modified")
            self.assertTrue(note["artifacts"])
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()})

    @staticmethod
    def owned_manager():
        manager = Mock()
        manager.get_courses.return_value = [{"id": "course", "name": "课程"}]
        manager.call.return_value = [{"id": "lecture", "title": "课次"}]
        return manager

    def test_agent_local_rewrite_updates_canonical_course_note_without_touching_artifacts(self):
        from flask import g, session
        from services.agent_action_service import SaveNoteResultAction
        from services.agent_conversation_service import ConversationStore
        from services.agent_note_service import process_note
        conversations = ConversationStore()
        cid = conversations.create('student')
        before = {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}
        with self.app.test_request_context(), patch('services.agent_conversation_service.conversation_store', conversations), \
                patch('services.ai_service.rewrite_text', return_value={'rewritten_content': '第二段改写。'}) as llm:
            session.update(user_id='student', username='student')
            current = note_service.find_user_note(note_service.read_notes(), self.note['id'])
            note_service.commit_note_changes(current['id'], note_service.note_revision(current), {'content': '第一段。\n\n第二段。'})
            g.agent_conversation_id, g.agent_note_context = cid, {'note_id': self.note['id']}
            g.agent_user_text = '改写第二段'
            draft = process_note('student', {'operation': 'rewrite'})
            self.assertEqual(llm.call_args.args[0], '第二段。')
            args = {'note_id': self.note['id'], 'result_id': draft['result_id'], 'conversation_id': cid, 'mode': 'replace'}
            handler = SaveNoteResultAction()
            handler.execute('student', self.note['id'], args, handler.resolve('student', args)['snapshot'], 'b' * 32)
        for _ in range(2):
            detail = self.client.get(f'/api/notes/{self.note["id"]}').get_json()['data']
            self.assertEqual(detail['content'], '第一段。\n\n第二段改写。')
            self.assertEqual(detail['content_origin'], 'user_modified')
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()})

    def result(self):
        return look_routes.lecture_result_payload_for_output(self.root, "student", "course", "lecture", "account")

    def test_delete_hides_note_and_keeps_artifacts_and_tombstone(self):
        before = {path: path.read_bytes() for path in self.generation.rglob("*") if path.is_file()}
        self.assertEqual(self.client.delete(f'/api/notes/{self.note["id"]}').status_code, 200)
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)
        payload = self.result()
        self.assertEqual(payload["processing_status"], "completed")
        self.assertEqual(payload["note_status"], "deleted")
        self.assertEqual(payload["note_id"], "")
        self.assertEqual(payload["active_result"]["note_id"], "")
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertIn("transcript_url", payload)
        self.assertIn("timeline_url", payload)
        self.assertIn("slides_index_url", payload)
        with self.app.test_request_context():
            from flask import session
            session["user_id"] = "student"
            self.assertEqual(note_service.user_notes(note_service.read_notes()), [])
            # An unrelated Note write must not discard the deletion marker.
            note_service.write_notes(note_service.read_notes() + [note_service.normalize_note({"id": "other", "user_id": "student"})])
            self.assertEqual(self.sync_note()["note_state"], "deleted")
        self.assertEqual(self.result()["note_status"], "deleted")

    def test_deleted_note_is_not_restored_by_completed_processing(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline:
            payload, started = look_routes.process_manifest_lecture(Mock(), "student", "account", "course", "lecture", username="student")
        self.assertFalse(started)
        pipeline.assert_not_called()
        self.assertEqual(payload["note_status"], "deleted")
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)

    def test_accidentally_missing_note_can_be_restored_without_pipeline(self):
        note_service.write_notes([])
        self.assertEqual(self.result()["note_status"], "missing")
        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline:
            payload, started = look_routes.process_manifest_lecture(Mock(), "student", "account", "course", "lecture", username="student")
        self.assertFalse(started)
        pipeline.assert_not_called()
        self.assertEqual(payload["note_status"], "active")
        self.assertTrue(payload["note_id"])

    def test_regenerate_refreshes_note_source_from_current_look_lecture(self):
        fresh_metadata = {"course_name": "线性代数B", "lecture_name": "2026-09-23第5-6节",
                          "lecture_sequence_label": "2026-9-4", "lecture_date": "2026-09-23",
                          "lecture_date_source": "class_begin"}
        manager = self.owned_manager()
        original_complete = lecture_processing_service.complete_attempt
        before_commit = {}

        def observe_before_commit(*args, **kwargs):
            note = note_service.find_note_by_source(
                note_service.read_notes(), "student", "look", "course", "lecture", "account")
            summary = next(item for item in note_service.read_note_summaries() if item["id"] == self.note["id"])
            before_commit.update(title=note["title"], source=dict(note["source"]),
                                 summary_title=summary["title"], summary_source=dict(summary["source"]))
            return original_complete(*args, **kwargs)

        with patch.object(look_routes, "cached_look_note_metadata", return_value=fresh_metadata) as lookup, \
             patch.object(look_routes, "BcutTranscriptionService"), \
             patch("services.lecture_pipeline.generate_markdown_notes", return_value="second content"), \
             patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "second analysis", "overview": "second analysis 概述。"}]}), \
             patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), \
             patch.object(lecture_processing_service, "complete_attempt", side_effect=observe_before_commit):
            payload, started = look_routes.process_manifest_lecture(
                manager, "student", "account", "course", "lecture", operation="regenerate", username="student")
        lookup.assert_called_once_with(manager, "student", "account", "course", "lecture")
        self.assertTrue(started)
        self.assertEqual(payload["note_status"], "active")
        self.assertEqual(before_commit["title"], "lecture")
        self.assertEqual(before_commit["summary_title"], "lecture")
        for key in ("course_name", "lecture_name", "lecture_date", "lecture_date_source", "lecture_sequence_label"):
            self.assertNotIn(key, before_commit["source"])
            self.assertNotIn(key, before_commit["summary_source"])
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["title"], fresh_metadata["lecture_name"])
        for key in ("course_name", "lecture_name", "lecture_date", "lecture_date_source", "lecture_sequence_label"):
            self.assertEqual(note["source"][key], fresh_metadata[key])
        listed = next(item for item in self.client.get("/api/notes").get_json()["data"] if item["id"] == self.note["id"])
        self.assertEqual(listed["title"], fresh_metadata["lecture_name"])
        for key in ("course_name", "lecture_name", "lecture_date", "lecture_date_source", "lecture_sequence_label"):
            self.assertEqual(listed["source"][key], fresh_metadata[key])

    def test_completed_missing_note_is_allowed_to_reach_recovery_worker(self):
        note_service.write_notes([])
        tasks = Mock()
        tasks.list_owned.return_value = []
        tasks.create_or_get_active.return_value = ({"id": "task"}, True)
        with patch.object(look_routes, "get_processing_task_service", return_value=tasks), patch.object(look_routes, "enqueue_processing_task"):
            task, result = look_routes.enqueue_lecture_processing_task("student", "account", "course", "lecture")
        self.assertEqual(task, {"id": "task"})
        self.assertIsNone(result)

    def test_deleted_identity_does_not_block_other_account(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        other = note_service.create_or_update_look_note("student", "course", "lecture", self.generation, account_id="other-account", username="student")
        self.assertEqual(other["note_state"], "active")
        self.assertNotEqual(other["id"], self.note["id"])
        self.assertEqual(self.result()["note_status"], "deleted")

    def test_stale_writes_cannot_overwrite_or_discard_tombstone(self):
        snapshot = note_service.read_notes()
        self.client.delete(f'/api/notes/{self.note["id"]}')
        note_service.write_notes(snapshot)
        self.assertEqual(self.result()["note_status"], "deleted")
        note_service.write_notes([])
        self.assertEqual(self.result()["note_status"], "deleted")
        snapshot[0]["id"] = "new-id-from-stale-writer"
        note_service.write_notes(snapshot)
        self.assertEqual(len(note_service.read_notes()), 1)
        self.assertEqual(self.result()["note_status"], "deleted")

    def test_result_api_returns_deleted_state_after_history_delete(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        with patch.object(look_routes, "current_account_id", return_value="account"), patch.object(look_routes, "get_tongji_account_service", return_value=Mock()), patch.object(look_routes, "cached_course_metadata", return_value={}):
            response = self.client.get("/api/look/courses/course/lectures/lecture/result")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()["data"]
        self.assertEqual(payload["processing_status"], "completed")
        self.assertEqual(payload["note_status"], "deleted")
        self.assertEqual(payload["note_id"], "")
        self.assertTrue(payload["active_result_available"])

    def test_stale_manifest_note_id_does_not_publish_unrelated_note(self):
        note_service.write_notes([])
        self.sync_note()
        payload = self.result()
        self.assertEqual(payload["note_status"], "missing")
        self.assertEqual(payload["note_id"], "")
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)

    def restore(self, account_id="account"):
        with patch.object(look_routes, "get_tongji_account_service", return_value=Mock()), patch.object(look_routes, "cached_course_metadata", return_value={}):
            return self.client.post(f"/api/look/accounts/{account_id}/courses/course/lectures/lecture/note/restore")

    def test_explicit_restore_reuses_generation_without_pipeline_asr_llm_or_task(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        before = {path: path.read_bytes() for path in self.generation.rglob("*") if path.is_file()}
        run_id = read_manifest(self.root, self.identity)["active_result"]["run_id"]
        self.assertTrue(self.result()["note_restore_available"])
        with patch.object(look_routes, "LecturePipeline") as pipeline, patch.object(look_routes, "BcutTranscriptionService") as asr, patch("services.llm.llm_service.OpenAICompatibleProvider") as llm, patch.object(look_routes, "enqueue_processing_task") as enqueue:
            response = self.restore()
        self.assertEqual(response.status_code, 200)
        pipeline.assert_not_called()
        asr.assert_not_called()
        llm.assert_not_called()
        enqueue.assert_not_called()
        payload = response.get_json()["data"]
        self.assertEqual(payload["processing_status"], "completed")
        self.assertEqual(payload["note_status"], "active")
        self.assertEqual(payload["note_id"], self.note["id"])
        self.assertEqual(read_manifest(self.root, self.identity)["active_result"]["run_id"], run_id)
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        restored = self.client.get(f'/api/notes/{self.note["id"]}')
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.get_json()["data"]["content"], "note")
        self.assertEqual(self.result()["note_status"], "active")
        self.assertEqual(note_service.read_notes()[0]["note_state"], "active")

    def test_restore_preserves_user_content_and_does_not_change_manifest(self):
        notes = note_service.read_notes()
        notes[0].update(content="my edited notes", content_origin="user_modified", title="my title", title_origin="user", tags=["exam"])
        note_service.write_notes(notes)
        before = note_service.read_notes()[0]
        manifest_before = read_manifest(self.root, self.identity)
        self.client.delete(f'/api/notes/{self.note["id"]}')
        self.assertEqual(self.restore().status_code, 200)
        restored = note_service.read_notes()[0]
        for key in before:
            if key not in {"note_state", "updated_at"}:
                self.assertEqual(restored[key], before[key], key)
        self.assertEqual(read_manifest(self.root, self.identity), manifest_before)

    def test_stale_deleted_snapshot_cannot_delete_restored_note_again(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        stale = note_service.read_notes()
        self.assertEqual(self.restore().status_code, 200)
        restored = note_service.read_notes()[0]
        note_service.write_notes(stale + [note_service.normalize_note({"id": "other", "user_id": "student", "content": "other note"})])
        self.assertEqual(note_service.read_notes()[0], restored)
        self.assertEqual(self.result()["note_status"], "active")

    def test_restore_uses_active_generation_after_a_failed_new_attempt(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        attempt = create_attempt(self.root, self.identity, force=True)
        update_attempt(self.root, self.identity, attempt, status="failed")
        manifest_before = read_manifest(self.root, self.identity)
        self.assertTrue(self.result()["note_restore_available"])
        self.assertEqual(self.restore().status_code, 200)
        self.assertEqual(read_manifest(self.root, self.identity), manifest_before)

    def test_failed_reprocess_after_success_then_delete_keeps_restore_and_regenerate_capabilities(self):
        original = read_manifest(self.root, self.identity)["active_result"]["run_id"]
        failed = create_attempt(self.root, self.identity, operation="reprocess")
        update_attempt(self.root, self.identity, failed, status="failed")
        self.assertEqual(self.client.delete(f'/api/notes/{self.note["id"]}').status_code, 200)
        payload = self.result()
        self.assertEqual(payload["note_status"], "deleted")
        self.assertTrue(payload["has_processing_history"])
        self.assertTrue(payload["has_completed_generation"])
        self.assertTrue(payload["note_restore_available"])
        self.assertTrue(payload["note_regenerate_available"])
        self.assertEqual(payload["active_result"]["run_id"], original)
        self.assertEqual(payload["latest_attempt"]["run_id"], failed["run_id"])
        self.assertEqual(payload["latest_attempt"]["operation"], "reprocess")
        self.assertEqual(self.restore().status_code, 200)
        self.assertEqual(self.result()["note_status"], "active")
        self.assertEqual(read_manifest(self.root, self.identity)["active_result"]["run_id"], original)

    def test_failed_regenerate_after_success_then_delete_keeps_restore_capability(self):
        failed = create_attempt(self.root, self.identity, operation="regenerate")
        update_attempt(self.root, self.identity, failed, status="failed")
        self.client.delete(f'/api/notes/{self.note["id"]}')
        payload = self.result()
        self.assertTrue(payload["has_processing_history"])
        self.assertTrue(payload["note_restore_available"])
        self.assertTrue(payload["note_regenerate_available"])
        self.assertEqual(payload["latest_attempt"]["operation"], "regenerate")

    def test_invalid_old_manifest_does_not_hide_deleted_history_or_invent_capabilities(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        path = self.root / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        del manifest["latest_attempt"]["operation"]
        path.write_text(json.dumps(manifest), encoding="utf-8")
        payload = self.result()
        self.assertEqual(payload["note_status"], "deleted")
        self.assertTrue(payload["has_processing_history"])
        self.assertFalse(payload["has_completed_generation"])
        self.assertFalse(payload["note_restore_available"])
        self.assertFalse(payload["note_regenerate_available"])
        self.assertIn("处理状态", payload["restore_reason"])
        self.assertIn("处理状态", payload["regenerate_reason"])

    def test_first_failed_process_counts_as_history_without_a_note(self):
        note_service.write_notes([])
        manifest = read_manifest(self.root, self.identity)
        manifest["active_result"] = None
        manifest["latest_attempt"].update(status="failed", operation="process")
        from services.lecture_manifest_service import write_manifest
        write_manifest(self.root, manifest)
        payload = self.result()
        self.assertEqual(payload["note_status"], "not_created")
        self.assertTrue(payload["has_processing_history"])
        self.assertFalse(payload["has_completed_generation"])
        self.assertFalse(payload["note_restore_available"])

    def test_orphaned_generation_still_counts_as_processing_history(self):
        note_service.write_notes([])
        (self.root / "manifest.json").unlink()
        payload = self.result()
        self.assertEqual(payload["note_status"], "not_created")
        self.assertTrue(payload["has_processing_history"])
        self.assertFalse(payload["has_completed_generation"])

    def test_course_results_keep_deleted_note_history_when_outputs_are_missing(self):
        import shutil

        self.client.delete(f'/api/notes/{self.note["id"]}')
        shutil.rmtree(self.root)
        with patch.object(look_routes, "cached_course_metadata", return_value={}):
            payloads = look_routes.course_result_payloads("student", "account", "course")
        self.assertEqual(payloads["lecture"]["note_status"], "deleted")
        self.assertTrue(payloads["lecture"]["has_processing_history"])
        self.assertFalse(payloads["lecture"]["note_restore_available"])

    def test_missing_active_generation_is_history_but_not_available_completed_generation(self):
        import shutil

        shutil.rmtree(self.generation)
        payload = self.result()
        self.assertTrue(payload["has_processing_history"])
        self.assertFalse(payload["has_completed_generation"])
        self.assertFalse(payload["note_regenerate_available"])

    def test_explicit_processing_routes_queue_distinct_operations_without_restoring(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        tasks = Mock()
        tasks.list_owned.return_value = []
        tasks.create_or_get_active.return_value = ({"id": "task", "status": "queued"}, True)
        tasks.enqueue_regeneration.return_value = ({"id": "task", "status": "queued", "operation": "regenerate"}, True)
        manager = Mock()
        manager.get_courses.return_value = [{"id": "course", "name": "课程"}]
        with patch.object(look_routes, "get_processing_task_service", return_value=tasks), patch.object(look_routes, "enqueue_processing_task"), patch.object(look_routes, "get_tongji_account_service", return_value=manager):
            for operation in ("regenerate", "reprocess"):
                response = self.client.post(f"/api/look/accounts/account/courses/course/lectures/lecture/{operation}")
                self.assertEqual(response.status_code, 202)
                if operation == "regenerate":
                    tasks.enqueue_regeneration.assert_called_once()
                else:
                    self.assertEqual(tasks.create_or_get_active.call_args.kwargs["operation"], operation)
                self.assertEqual(self.result()["note_status"], "deleted")

    def test_regenerate_rejects_invalid_source_before_queueing(self):
        (self.generation / "transcript.srt").unlink()
        manager = Mock()
        manager.get_courses.return_value = [{"id": "course", "name": "课程"}]
        manager.call.return_value = [{"id": "lecture", "title": "课次"}]
        with patch.object(look_routes, "get_processing_task_service") as tasks, patch.object(look_routes, "get_tongji_account_service", return_value=manager):
            tasks.return_value.enqueue_regeneration.side_effect = lambda _owner, _source, **options: options["validate"]()
            response = self.client.post("/api/look/accounts/account/courses/course/lectures/lecture/regenerate")
        self.assertEqual(response.status_code, 409)
        tasks.return_value.enqueue_regeneration.assert_called_once()

    def test_regenerate_route_reports_queue_delivery_failure_as_503(self):
        from services.processing_task_service import TaskRetryNotQueuedError
        tasks = Mock()
        tasks.enqueue_regeneration.side_effect = TaskRetryNotQueuedError("worker unavailable")
        with patch.object(look_routes, "get_processing_task_service", return_value=tasks), \
             patch.object(look_routes, "get_tongji_account_service", return_value=Mock()):
            response = self.client.post("/api/look/accounts/account/courses/course/lectures/lecture/regenerate")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["data"]["code"], "TASK_ENQUEUE_FAILED")

    def test_regeneration_preflight_rechecks_live_membership_and_note_state(self):
        manager = Mock()
        manager.get_courses.return_value = [{"id": "course", "name": "课程名称"}]
        manager.call.return_value = [{"id": "lecture", "title": "课堂标题"}]
        with patch.object(look_routes, "get_tongji_account_service", return_value=manager):
            ready = look_routes.regeneration_preflight("student", "account", "course", "lecture", require_active_note=True)
            self.assertEqual(ready["note_id"], self.note["id"])
            self.assertEqual(ready["display"], {"course_name": "课程名称", "lecture_name": "课堂标题"})
            manager.get_courses.return_value = []
            with self.assertRaisesRegex(ValueError, "无权访问该课程"):
                look_routes.regeneration_preflight("student", "account", "course", "lecture")
            manager.get_courses.return_value = [{"id": "course", "name": "课程名称"}]
            manager.call.return_value = []
            with self.assertRaisesRegex(ValueError, "不包含该课次"):
                look_routes.regeneration_preflight("student", "account", "course", "lecture")
            manager.call.return_value = [{"id": "lecture", "title": "课堂标题"}]
            self.client.delete(f'/api/notes/{self.note["id"]}')
            with self.assertRaisesRegex(ValueError, "笔记已删除"):
                look_routes.regeneration_preflight("student", "account", "course", "lecture", require_active_note=True)
            self.assertTrue(look_routes.regeneration_preflight("student", "account", "course", "lecture")["restore_deleted_token"])

    def test_restore_cache_cannot_override_newer_agent_tombstone(self):
        from services.look_cache_service import LookCacheService
        from services.processing_task_service import ProcessingTaskService
        cache = LookCacheService(root=Path(self.workspace.name) / "cache")
        cache.save_lectures("student", "account", "course", [{"id": "lecture", "title": "课次"}])
        cache.update_lecture_note_state("student", "account", "course", "lecture", note_status="active", note_id=self.note["id"])
        note_service.delete_look_note("student", self.note["id"])
        cache.update_lecture_note_state("student", "account", "course", "lecture", note_status="deleted", note_id=self.note["id"])
        manager = self.owned_manager()
        manager._lock = threading.RLock()
        tasks = ProcessingTaskService(Path(self.workspace.name) / "tasks.json")
        entered, proceed = threading.Event(), threading.Event()
        original_cache = look_routes.cache_lecture_result
        responses = []

        def pause_restored_cache(owner, account, course, lecture, payload):
            if payload.get("note_status") == "active":
                entered.set()
                if not proceed.wait(timeout=5):
                    raise RuntimeError("restore cache wait timed out")
            return original_cache(owner, account, course, lecture, payload)

        restoring = self.app.test_client()
        with restoring.session_transaction() as session:
            session.update(user_id="student", username="student")

        def restore():
            responses.append(restoring.post("/api/look/accounts/account/courses/course/lectures/lecture/note/restore"))

        with patch.object(look_routes, "get_tongji_account_service", return_value=manager), \
             patch("services.tongji_account_service.get_tongji_account_service", return_value=manager), \
             patch("services.processing_task_runtime.get_processing_task_service", return_value=tasks), \
             patch.object(look_routes, "get_look_cache_service", return_value=cache), \
             patch("services.look_cache_service.get_look_cache_service", return_value=cache), \
             patch.object(look_routes, "cache_lecture_result", side_effect=pause_restored_cache):
            thread = threading.Thread(target=restore)
            thread.start()
            try:
                self.assertTrue(entered.wait(timeout=5))
                if look_routes._lecture_processing.registry.is_locked(look_routes._lecture_processing.key(self.identity)):
                    proceed.set()
                    thread.join(timeout=5)
                    snapshot = note_service.look_note_delete_snapshot("student", self.note["id"])
                    note_service.delete_look_note_controlled("student", self.note["id"], snapshot, "f" * 32)
                else:
                    snapshot = note_service.look_note_delete_snapshot("student", self.note["id"])
                    note_service.delete_look_note_controlled("student", self.note["id"], snapshot, "f" * 32)
                    proceed.set()
                    thread.join(timeout=5)
            finally:
                proceed.set()
                thread.join(timeout=5)
        self.assertEqual([response.status_code for response in responses], [200])
        state = cache.get_lecture_states("student", "account", "course")["states"]["lecture"]
        self.assertEqual(state["note_status"], "deleted")

    def test_queued_regeneration_rejects_note_deleted_after_submission(self):
        manager = Mock()
        manager.get_courses.return_value = [{"id": "course", "name": "课程"}]
        manager.call.return_value = [{"id": "lecture", "title": "课次"}]
        with patch.object(look_routes, "get_tongji_account_service", return_value=manager):
            resolved = look_routes.regeneration_preflight("student", "account", "course", "lecture", require_active_note=True)
            self.assertEqual(self.client.delete(f'/api/notes/{self.note["id"]}').status_code, 200)
            task = {"id": "task", "owner_user_id": "student", "source": {"account_id": "account", "course_id": "course", "lecture_id": "lecture"},
                    "operation": "regenerate", "regenerate_snapshot": resolved["snapshot"], "regenerate_require_active_note": True,
                    "regenerate_restore_token": ""}
            with patch.object(look_routes, "process_manifest_lecture") as pipeline:
                with self.assertRaisesRegex(look_routes.ProcessingTaskExecutionError, "笔记状态已变化"):
                    look_routes.process_processing_task(task, lambda *_args, **_kwargs: None)
            pipeline.assert_not_called()
            self.assertEqual(self.result()["note_status"], "deleted")

    def test_regeneration_with_expired_login_asks_for_reauth(self):
        from services.look_service import LookAuthError
        task = {"id": "task", "owner_user_id": "student",
                "source": {"account_id": "account", "course_id": "course", "lecture_id": "lecture"},
                "operation": "regenerate", "regenerate_snapshot": {"note": {}, "inputs": {}},
                "regenerate_require_active_note": True, "regenerate_restore_token": ""}
        with patch.object(look_routes, "regeneration_preflight", side_effect=LookAuthError("expired")):
            with self.assertRaises(look_routes.ProcessingTaskExecutionError) as caught:
                look_routes.process_processing_task(task, lambda *_args, **_kwargs: None)
        self.assertEqual(caught.exception.task_error["code"], "LOOK_AUTH_REQUIRED")
        self.assertIn("重新登录", caught.exception.task_error["message"])

    def test_explicit_operations_require_login_and_owned_account(self):
        from services.tongji_account_service import AccountNotFoundError
        manager = Mock()
        manager.get_owned_account.side_effect = AccountNotFoundError("not owned")
        with patch.object(look_routes, "get_tongji_account_service", return_value=manager), patch.object(look_routes, "enqueue_processing_task") as enqueue:
            for operation in ("regenerate", "reprocess"):
                url = f"/api/look/accounts/account/courses/course/lectures/lecture/{operation}"
                self.assertEqual(self.app.test_client().post(url).status_code, 401)
                self.assertEqual(self.client.post(url).status_code, 404)
        enqueue.assert_not_called()

    def test_current_account_operations_and_conflicting_task(self):
        tasks = Mock()
        tasks.list_owned.return_value = []
        tasks.create_or_get_active.return_value = ({"id": "task", "status": "running", "operation": "regenerate"}, False)
        tasks.enqueue_regeneration.return_value = ({"id": "task", "status": "running", "operation": "regenerate"}, False)
        with patch.object(look_routes, "get_processing_task_service", return_value=tasks), patch.object(look_routes, "get_tongji_account_service", return_value=Mock()), patch.object(look_routes, "current_account_id", return_value="account"), patch.object(look_routes, "enqueue_processing_task") as enqueue:
            response = self.client.post("/api/look/courses/course/lectures/lecture/regenerate")
            self.assertEqual(response.status_code, 202)
            self.assertEqual(self.client.post("/api/look/courses/course/lectures/lecture/reprocess").status_code, 409)
            self.assertEqual(self.client.post("/api/look/accounts/account/courses/course/lectures/lecture/process", json={"force": True}).status_code, 400)
        enqueue.assert_not_called()

    def run_regenerate(self, *, fail_notes=False, fail_publication=False):
        manager = self.owned_manager()
        with patch("services.lecture_pipeline.generate_markdown_notes", side_effect=RuntimeError("LLM failed") if fail_notes else None, return_value="new AI notes") as notes, patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "new AI analysis", "overview": "new AI analysis 概述。"}]}) as overview, patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}) as analysis, patch.object(look_routes, "BcutTranscriptionService") as asr:
            if fail_publication:
                with patch("services.lecture_processing_service.complete_attempt", side_effect=RuntimeError("publish failed")):
                    with self.assertRaisesRegex(RuntimeError, "publish failed"):
                        look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="regenerate", username="student")
                result = None
            elif fail_notes:
                with self.assertRaises(RuntimeError) as failure:
                    look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="regenerate", username="student")
                self.assertEqual(failure.exception.task_error["code"], "LLM_PROCESSING_FAILED")
                result = None
            else:
                result = look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="regenerate", username="student")
        if fail_notes:
            manager.call.assert_not_called()
            manager.get_courses.assert_not_called()
        else:
            manager.call.assert_called()
            manager.get_courses.assert_called()
        asr.return_value.transcribe_replay.assert_not_called()
        notes.assert_called_once()
        if fail_notes:
            overview.assert_not_called()
            analysis.assert_called_once()
        else:
            overview.assert_called_once_with("new AI notes\n")
            analysis.assert_called_once()
        return result

    def test_regenerate_deleted_note_really_runs_llm_and_publishes_new_generation(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        original = read_manifest(self.root, self.identity)["active_result"]
        before = {path: path.read_bytes() for path in self.generation.rglob("*") if path.is_file()}
        payload, started = self.run_regenerate()
        self.assertTrue(started)
        self.assertNotEqual(payload["active_result"]["run_id"], original["run_id"])
        self.assertEqual(payload["note_id"], self.note["id"])
        restored = note_service.read_notes()[0]
        self.assertEqual(restored["content"], "new AI notes")
        self.assertEqual(restored["analysis"]["class_analysis"], {"topics": [{"title": "new AI analysis", "overview": "new AI analysis 概述。"}]})
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        generation = self.root / "generations" / payload["active_result"]["run_id"]
        for filename in ("transcript.txt", "transcript.srt", "timeline.txt", "slides/index.json"):
            self.assertEqual((generation / filename).read_bytes(), (self.generation / filename).read_bytes())

    def test_regenerate_failure_keeps_deleted_note_and_original_generation(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        original = read_manifest(self.root, self.identity)["active_result"]
        tombstone = note_service.read_notes()[0]
        self.run_regenerate(fail_notes=True)
        self.assertEqual(read_manifest(self.root, self.identity)["active_result"], original)
        self.assertEqual(note_service.read_notes()[0], tombstone)
        self.assertTrue(self.result()["note_restore_available"])

    def test_reprocess_runs_all_stages_from_fresh_replay_and_restores_only_on_success(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        before = {path: path.read_bytes() for path in self.generation.rglob("*") if path.is_file()}
        stages = []
        look = Mock()
        manager = Mock()
        manager.call.side_effect = lambda _user, _account, action: action(look)

        def transcribe(resource, output, metadata, *, stage_reporter):
            self.assertEqual(list(output.iterdir()), [])
            self.assertEqual(resource, look.get_replay_resource.return_value)
            self.assertEqual(self.result()["note_status"], "deleted")
            stage_reporter("audio")
            stage_reporter("asr")
            txt, srt, transcript_json = (output / name for name in ("transcript.txt", "transcript.srt", "transcript.json"))
            txt.write_text("fresh transcript", encoding="utf-8")
            srt.write_text("1\n00:00:00,000 --> 00:00:10,000\nfresh transcript\n", encoding="utf-8")
            transcript_json.write_text(json.dumps(metadata), encoding="utf-8")
            return TranscriptArtifacts("fresh transcript", [], txt, srt, transcript_json)

        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "BcutTranscriptionService") as asr, patch("services.lecture_pipeline.SlideService") as slides, patch("services.lecture_pipeline.generate_markdown_notes", return_value="fresh notes") as notes, patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "fresh analysis", "overview": "fresh analysis 概述。"}]}) as overview, patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}) as analysis:
            asr.return_value.transcribe_replay.side_effect = transcribe
            slides.return_value.download.return_value = None
            payload, started = look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="reprocess", username="student", on_stage_change=lambda stage, _attempt: stages.append(stage))
        self.assertTrue(started)
        look.get_replay_resource.assert_called_once_with("course", "lecture")
        asr.return_value.transcribe_replay.assert_called_once()
        slides.return_value.download.assert_called_once()
        notes.assert_called_once()
        overview.assert_called_once_with("fresh notes\n")
        analysis.assert_called_once()
        self.assertEqual(notes.call_args.kwargs["transcript"], "fresh transcript")
        self.assertIn("fresh transcript", notes.call_args.kwargs["timeline"])
        for stage in ("replay", "audio", "asr", "timeline", "slides", "notes", "analysis", "note_sync"):
            self.assertIn(stage, stages)
        self.assertNotEqual(payload["active_result"]["run_id"], self.generation.name)
        self.assertEqual(payload["note_status"], "active")
        self.assertEqual(note_service.read_notes()[0]["content"], "fresh notes")
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_publication_failure_rolls_back_exact_deleted_note(self):
        self.assertEqual(self.client.delete(f'/api/notes/{self.note["id"]}').status_code, 200)
        original = read_manifest(self.root, self.identity)["active_result"]
        tombstone = note_service.read_notes()[0]
        self.run_regenerate(fail_publication=True)
        self.assertEqual(read_manifest(self.root, self.identity)["active_result"], original)
        self.assertEqual(note_service.read_notes()[0], tombstone)

    def test_look_access_revoked_during_generation_blocks_publication(self):
        from services.tongji_account_service import AccountNotFoundError
        original = read_manifest(self.root, self.identity)["active_result"]
        note_before = note_service.read_legacy_note(self.note["id"])
        manager = self.owned_manager()

        def revoke(**_kwargs):
            manager.get_owned_account.side_effect = AccountNotFoundError("revoked")
            return "new generated notes"

        with patch("services.lecture_pipeline.generate_markdown_notes", side_effect=revoke), \
             patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "analysis", "overview": "analysis 概述。"}]}), \
             patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), \
             patch.object(look_routes, "BcutTranscriptionService"):
            with self.assertRaises(AccountNotFoundError):
                look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="regenerate", username="student")
        self.assertEqual(read_manifest(self.root, self.identity)["active_result"], original)
        self.assertEqual(note_service.read_legacy_note(self.note["id"]), note_before)

    def test_publication_failure_keeps_user_edits_made_during_generation(self):
        edited = []

        def generate(**_kwargs):
            notes = note_service.read_notes()
            notes[0].update(content="edited during processing", content_origin="user_modified", title="edited title", title_origin="user")
            note_service.write_notes(notes)
            edited.append(note_service.read_notes()[0])
            return "new generated notes"

        with patch("services.lecture_pipeline.generate_markdown_notes", side_effect=generate), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "new analysis", "overview": "new analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), patch("services.lecture_processing_service.complete_attempt", side_effect=RuntimeError("publish failed")), patch.object(look_routes, "BcutTranscriptionService"):
            with self.assertRaisesRegex(RuntimeError, "publish failed"):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        actual = dict(note_service.read_notes()[0])
        expected = dict(edited[0])
        actual.pop("updated_at", None)
        expected.pop("updated_at", None)
        self.assertEqual(actual, expected)

    def test_restore_rejects_incomplete_or_wrong_identity_artifacts_and_keeps_deleted(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        (self.generation / "transcript.json").write_text(json.dumps({**self.identity, "account_id": "foreign", "notes_status": "success"}), encoding="utf-8")
        self.assertFalse(self.result()["note_restore_available"])
        self.assertEqual(self.restore().status_code, 409)
        self.assertEqual(self.result()["note_status"], "deleted")
        self.assertEqual(self.restore("other-account").status_code, 409)
        self.assertEqual(self.result()["note_status"], "deleted")

    def test_restore_requires_authenticated_owned_account_and_idle_lecture(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        lease = look_routes._lecture_processing.registry.try_acquire(look_routes._lecture_processing.key(self.identity))
        try:
            self.assertEqual(self.restore().status_code, 409)
        finally:
            lease.release()
        from services.tongji_account_service import AccountNotFoundError
        manager = Mock()
        manager.get_owned_account.side_effect = AccountNotFoundError("not owned")
        with patch.object(look_routes, "get_tongji_account_service", return_value=manager):
            self.assertEqual(self.client.post("/api/look/accounts/account/courses/course/lectures/lecture/note/restore").status_code, 404)
        self.assertEqual(self.app.test_client().post("/api/look/accounts/account/courses/course/lectures/lecture/note/restore").status_code, 401)
        self.assertEqual(self.result()["note_status"], "deleted")

    def test_missing_artifact_disables_restore_and_preserves_tombstone(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        (self.generation / "notes.md").unlink()
        self.assertFalse(self.result()["note_restore_available"])
        self.assertEqual(self.restore().status_code, 409)
        self.assertEqual(self.result()["note_status"], "deleted")
        self.assertEqual(self.client.get("/api/look/accounts/account/courses/course/lectures/lecture/note/restore").status_code, 405)

    def test_broken_slide_references_disable_restore_and_preserve_tombstone(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        for filename in ("missing.jpg", "../audio.mp3"):
            with self.subTest(filename=filename):
                (self.generation / "slides/index.json").write_text(
                    json.dumps({"items": [{"filename": filename}]}), encoding="utf-8",
                )
                if filename == "../audio.mp3":
                    (self.generation / "audio.mp3").write_bytes(b"audio")
                manifest = read_manifest(self.root, self.identity)
                complete_attempt(self.root, manifest["latest_attempt"], look_routes._generation_artifacts(self.generation), self.note["id"])
                self.assertFalse(self.result()["note_restore_available"])
                self.assertEqual(self.restore().status_code, 409)
                self.assertEqual(note_service.read_notes()[0]["note_state"], "deleted")

    def test_current_account_restore_handles_missing_note_and_is_idempotent(self):
        note_service.write_notes([])
        status = self.result()
        self.assertEqual(status["note_status"], "missing")
        self.assertTrue(status["note_restore_available"])
        self.assertFalse(status["note_regenerate_available"])
        self.assertIn("请先恢复笔记", status["regenerate_reason"])
        with patch.object(look_routes, "current_account_id", return_value="account"), patch.object(look_routes, "get_tongji_account_service", return_value=Mock()), patch.object(look_routes, "cached_course_metadata", return_value={}):
            first = self.client.post("/api/look/courses/course/lectures/lecture/note/restore")
            second = self.client.post("/api/look/courses/course/lectures/lecture/note/restore")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.get_json()["data"]["note_id"], second.get_json()["data"]["note_id"])
        self.assertTrue(first.get_json()["data"]["note_regenerate_available"])
        self.assertEqual(len(note_service.read_notes()), 1)

    def test_explicit_reprocess_can_activate_deleted_note_with_new_generation(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        original_run = read_manifest(self.root, self.identity)["active_result"]["run_id"]
        files = {path.relative_to(self.generation): path.read_bytes() for path in self.generation.rglob("*") if path.is_file()}
        manager = Mock()
        manager.call.side_effect = lambda _user, _account, operation: operation(Mock())

        def process(_service, _course, _lecture, stage, **_kwargs):
            for relative, content in files.items():
                destination = stage / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"regenerated note" if relative.as_posix() == "notes.md" else content)
            return SimpleNamespace(llm_completed=True)

        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline, patch.object(look_routes, "BcutTranscriptionService"):
            pipeline.return_value.process.side_effect = process
            payload, started = look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="reprocess", username="student")
        pipeline.return_value.process.assert_called_once()
        self.assertTrue(started)
        self.assertEqual(payload["note_status"], "active")
        self.assertNotEqual(payload["active_result"]["run_id"], original_run)
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]["content"], "regenerated note")
        self.client.delete(f'/api/notes/{self.note["id"]}')
        self.sync_note()
        self.assertEqual(self.result()["note_status"], "deleted")

    def test_corrupt_analysis_does_not_clear_tombstone(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        analysis = self.generation / "lecture_analysis.json"
        original_size = analysis.stat().st_size
        for payload in (b"x" * original_size, b"\xff" * original_size, b"[]", b"{}", b'{"status": "failed"}'):
            with self.subTest(payload=payload):
                analysis.write_bytes(payload.ljust(original_size, b" "))
                self.assertFalse(self.result()["note_restore_available"])
                self.assertEqual(self.restore().status_code, 409)
                self.assertEqual(self.result()["note_status"], "deleted")

    def test_text_only_analysis_artifact_is_not_a_restorable_generation(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        (self.generation / "lecture_analysis.json").write_text(
            json.dumps({"status": "success", "class_analysis": {"text": "old shape"}, "notifications": []}),
            encoding="utf-8",
        )
        manifest = read_manifest(self.root, self.identity)
        complete_attempt(self.root, manifest["latest_attempt"], look_routes._generation_artifacts(self.generation), self.note["id"])

        self.assertFalse(self.result()["note_restore_available"])
        self.assertEqual(self.restore().status_code, 409)
        self.assertEqual(self.result()["note_status"], "deleted")

    def run_force_with_concurrent_delete(self, fail_completion=False):
        files = {path.relative_to(self.generation): path.read_bytes() for path in self.generation.rglob("*") if path.is_file()}
        manager = Mock()
        manager.call.side_effect = lambda _user, _account, operation: operation(Mock())

        def process(_service, _course, _lecture, stage, **_kwargs):
            for relative, content in files.items():
                destination = stage / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            self.assertEqual(self.client.delete(f'/api/notes/{self.note["id"]}').status_code, 409)
            return SimpleNamespace(llm_completed=True)

        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline, patch.object(look_routes, "BcutTranscriptionService"):
            pipeline.return_value.process.side_effect = process
            if fail_completion:
                with patch("services.lecture_processing_service.complete_attempt", side_effect=RuntimeError("publish failed")):
                    with self.assertRaisesRegex(RuntimeError, "publish failed"):
                        look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="reprocess", username="student")
            else:
                look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="reprocess", username="student")
        self.assertEqual(self.client.delete(f'/api/notes/{self.note["id"]}').status_code, 200)
        self.assertEqual(self.result()["note_status"], "deleted")
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)

    def test_deletion_during_force_processing_is_not_revived(self):
        self.run_force_with_concurrent_delete()

    def test_deletion_during_force_processing_is_not_revived_by_rollback(self):
        self.run_force_with_concurrent_delete(fail_completion=True)

    def test_termination_after_manifest_commit_projects_active_note_on_all_readers(self):
        original = read_manifest(self.root, self.identity)["active_result"]["run_id"]
        edited = note_service.read_notes()
        edited[0].update(content="my content", content_origin="user_modified", title="my title", title_origin="user")
        note_service.write_notes(edited)
        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "BcutTranscriptionService"), patch("services.lecture_pipeline.generate_markdown_notes", return_value="second content"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "second analysis", "overview": "second analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), patch.object(look_routes, "create_or_update_look_note", side_effect=KeyboardInterrupt("terminated after manifest")):
            with self.assertRaises(KeyboardInterrupt):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        active = read_manifest(self.root, self.identity)["active_result"]
        self.assertEqual(active["run_id"], original)
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["content"], "my content")
        self.assertEqual(note["title"], "my title")
        self.assertEqual(note["analysis"]["class_analysis"], self.note["analysis"]["class_analysis"])
        self.assertIn(original, note["artifacts"]["transcript_txt"])
        self.assertEqual(self.result()["note_id"], self.note["id"])
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}/transcript').status_code, 200)
        with self.client.get(f'/api/notes/{self.note["id"]}/export?format=txt') as exported:
            self.assertEqual(exported.status_code, 200)
        self.assertIn(original, note_service.read_legacy_note(self.note["id"])["artifacts"]["transcript_txt"])
        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline:
            with self.assertRaises(RuntimeError):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", retry_run_id=active["run_id"], username="student")
        self.assertEqual(read_manifest(self.root, self.identity)["active_result"]["run_id"], original)
        self.assertIn(active["run_id"], note_service.read_legacy_note(self.note["id"])["artifacts"]["transcript_txt"])

    def test_termination_before_manifest_commit_never_exposes_new_note(self):
        (self.generation / "lecture_analysis.json").write_text(json.dumps({
            "status": "success",
            "class_analysis": {"groups": [{"category": "other", "points": ["analysis"]}]},
            "notifications": [{"text": "old notice"}],
        }), encoding="utf-8")
        complete_attempt(self.root, read_manifest(self.root, self.identity)["latest_attempt"],
                         look_routes._generation_artifacts(self.generation), self.note["id"])
        old = read_manifest(self.root, self.identity)["active_result"]
        with patch.object(look_routes, "cached_look_note_metadata", return_value={"course_name": "课程", "lecture_name": "课次"}), patch.object(look_routes, "BcutTranscriptionService"), patch("services.lecture_pipeline.generate_markdown_notes", return_value="second content"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "second analysis", "overview": "second analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), patch("services.lecture_processing_service.complete_attempt", side_effect=KeyboardInterrupt("terminated before manifest")):
            with self.assertRaises(KeyboardInterrupt):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        self.assertEqual(read_manifest(self.root, self.identity)["active_result"], old)
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["content"], "note")
        self.assertEqual(note["title"], "lecture")
        self.assertNotIn("course_name", note["source"])
        self.assertEqual(note["analysis"]["class_analysis"], {"groups": [{"category": "other", "points": ["analysis"]}]})
        self.assertIn(old["run_id"], note["artifacts"]["transcript_txt"])
        summary = next(item for item in note_service.read_note_summaries() if item["id"] == self.note["id"])
        self.assertEqual(summary["preview"], "note")
        self.assertEqual(summary["title"], "lecture")
        self.assertTrue(summary["has_analysis"])
        self.assertTrue(summary["has_notices"])

    def test_successful_replacement_publishes_new_title_and_course_metadata(self):
        with patch.object(look_routes, "cached_look_note_metadata", return_value={"course_name": "课程", "lecture_name": "课次"}), patch.object(look_routes, "BcutTranscriptionService"), patch("services.lecture_pipeline.generate_markdown_notes", return_value="second content"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "second analysis", "overview": "second analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}):
            payload, started = look_routes.process_manifest_lecture(
                self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student"
            )
        self.assertTrue(started)
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["content"], "second content")
        self.assertEqual(note["title"], "课次")
        self.assertEqual(note["source"]["course_name"], "课程")
        self.assertEqual(note["source"]["lecture_name"], "课次")
        active = read_manifest(self.root, self.identity)["active_result"]
        self.assertEqual(active["display"]["title"], "课次")
        self.assertEqual(active["display"]["source"]["course_name"], "课程")

    def test_new_run_after_interrupted_replacement_keeps_committed_display(self):
        with patch.object(look_routes, "cached_look_note_metadata", return_value={"course_name": "课程", "lecture_name": "课次"}), patch.object(look_routes, "BcutTranscriptionService"), patch("services.lecture_pipeline.generate_markdown_notes", return_value="second content"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "second analysis", "overview": "second analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), patch("services.lecture_processing_service.complete_attempt", side_effect=KeyboardInterrupt("terminated before manifest")):
            with self.assertRaises(KeyboardInterrupt):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]["title"], "lecture")
        with patch.object(look_routes, "cached_look_note_metadata", return_value={"course_name": "新课程", "lecture_name": "新课次"}), patch.object(look_routes, "BcutTranscriptionService"), patch.object(look_routes, "LecturePipeline") as pipeline:
            pipeline.return_value.process.side_effect = RuntimeError("stop before publish")
            with self.assertRaises(RuntimeError):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["title"], "lecture")
        self.assertNotIn("course_name", note["source"])
        summary = next(item for item in note_service.read_note_summaries() if item["id"] == self.note["id"])
        self.assertEqual(summary["title"], "lecture")

    def test_user_title_edit_during_interrupted_replacement_is_not_hidden(self):
        with patch.object(look_routes, "cached_look_note_metadata", return_value={"course_name": "课程", "lecture_name": "课次"}), patch.object(look_routes, "BcutTranscriptionService"), patch("services.lecture_pipeline.generate_markdown_notes", return_value="second content"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "second analysis", "overview": "second analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), patch("services.lecture_processing_service.complete_attempt", side_effect=KeyboardInterrupt("terminated before manifest")):
            with self.assertRaises(KeyboardInterrupt):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        listed = lambda: next(item for item in self.client.get("/api/notes").get_json()["data"]
                              if item["id"] == self.note["id"])["title"]
        detail_response = self.client.get(f'/api/notes/{self.note["id"]}')
        self.assertEqual(detail_response.get_json()["data"]["title"], "lecture")
        self.assertEqual(listed(), "lecture")
        response = self.client.put(
            f'/api/notes/{self.note["id"]}', json={"title": "我的标题", "content": "my content"},
            headers={"If-Match": detail_response.headers["ETag"]},
        )
        self.assertEqual(response.status_code, 200)
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["title"], "我的标题")
        self.assertNotIn("course_name", note["source"])
        self.assertEqual(listed(), "我的标题")
        summary = next(item for item in note_service.read_note_summaries() if item["id"] == self.note["id"])
        self.assertEqual(summary["title"], "我的标题")
        with patch.object(look_routes, "cached_look_note_metadata", return_value={"course_name": "课程", "lecture_name": "课次"}), patch.object(look_routes, "BcutTranscriptionService"), patch("services.lecture_pipeline.generate_markdown_notes", return_value="third content"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "third analysis", "overview": "third analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}):
            payload, started = look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        self.assertTrue(started)
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["title"], "我的标题")
        self.assertEqual(note["source"]["course_name"], "课程")
        self.assertEqual(note["source"]["lecture_name"], "课次")
        self.assertEqual(listed(), "我的标题")

    def _legacy_interrupted_manifest(self):
        old_display = {
            "title": "lecture", "title_origin": "generated",
            "source": {"course_name": "", "lecture_name": "", "lecture_date": "",
                       "lecture_date_source": "", "lecture_sequence_label": ""},
        }
        manifest = read_manifest(self.root, self.identity)
        manifest["latest_attempt"].update({
            "run_id": "legacy-interrupted-run", "operation": "regenerate", "status": "interrupted",
            "stage": "note_sync", "pending_display": old_display,
        })
        write_manifest(self.root, manifest)
        raw = note_service.read_legacy_note(self.note["id"])
        note_service.write_notes([{
            **raw, "title": "新课次", "title_origin": "generated",
            "source": {**raw["source"], "course_name": "新课程", "lecture_name": "新课次"},
        }])

    def test_legacy_interrupted_pending_display_masks_unpublished_metadata(self):
        self._legacy_interrupted_manifest()
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["title"], "lecture")
        self.assertNotIn("course_name", note["source"])
        summary = next(item for item in note_service.read_note_summaries() if item["id"] == self.note["id"])
        self.assertEqual(summary["title"], "lecture")

    def test_new_run_materializes_legacy_pending_display_before_overwriting_attempt(self):
        self._legacy_interrupted_manifest()
        with patch.object(look_routes, "cached_look_note_metadata", return_value={"course_name": "新课程", "lecture_name": "新课次"}), patch.object(look_routes, "BcutTranscriptionService"), patch.object(look_routes, "LecturePipeline") as pipeline:
            pipeline.return_value.process.side_effect = RuntimeError("stop before publish")
            with self.assertRaises(RuntimeError):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        manifest = read_manifest(self.root, self.identity)
        self.assertEqual(manifest["active_result"]["display"]["title"], "lecture")
        self.assertNotIn("pending_display", manifest["latest_attempt"])
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["title"], "lecture")
        self.assertNotIn("course_name", note["source"])
        summary = next(item for item in note_service.read_note_summaries() if item["id"] == self.note["id"])
        self.assertEqual(summary["title"], "lecture")

    def test_cached_restore_does_not_rewrite_active_generation_display(self):
        old_display = {
            "title": "已发布标题", "title_origin": "generated",
            "source": {"course_name": "旧课程", "lecture_name": "旧课次", "lecture_date": "",
                       "lecture_date_source": "", "lecture_sequence_label": ""},
        }
        manifest = read_manifest(self.root, self.identity)
        complete_attempt(self.root, manifest["latest_attempt"], manifest["active_result"]["artifacts"],
                         self.note["id"], display=old_display)
        display_path = self.generation / "lecture_display.json"
        display_path.write_text(json.dumps(old_display, ensure_ascii=False), encoding="utf-8")
        before = display_path.read_bytes()
        note_service.write_notes([])
        with patch.object(look_routes, "look_note_metadata", return_value={"course_name": "新课程", "lecture_name": "新课次"}), patch.object(look_routes, "LecturePipeline") as pipeline:
            payload, started = look_routes.process_manifest_lecture(
                Mock(), "student", "account", "course", "lecture", username="student")
        self.assertFalse(started)
        pipeline.assert_not_called()
        self.assertEqual(display_path.read_bytes(), before)
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["title"], "已发布标题")
        self.assertEqual(note["source"]["course_name"], "旧课程")

    def test_cached_restore_without_committed_display_ignores_live_metadata(self):
        note_service.write_notes([])
        with patch.object(look_routes, "look_note_metadata", return_value={
                "course_name": "新课程", "lecture_name": "新课次", "lecture_date": "2026-12-19",
                "lecture_date_source": "class_begin", "lecture_sequence_label": "2026-12-19"}), \
             patch.object(look_routes, "LecturePipeline") as pipeline:
            payload, started = look_routes.process_manifest_lecture(
                Mock(), "student", "account", "course", "lecture", username="student")
        self.assertFalse(started)
        pipeline.assert_not_called()
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["title"], "lecture")
        summary = next(item for item in note_service.read_note_summaries() if item["id"] == self.note["id"])
        self.assertEqual(summary["title"], "lecture")
        for key in ("course_name", "lecture_name", "lecture_date", "lecture_date_source", "lecture_sequence_label"):
            self.assertNotIn(key, note["source"])
            self.assertNotIn(key, summary["source"])

    def test_deletion_during_reprocess_then_restore_uses_new_active_generation(self):
        self.run_force_with_concurrent_delete()
        active = read_manifest(self.root, self.identity)["active_result"]
        self.assertNotEqual(active["run_id"], self.generation.name)
        self.assertEqual(self.restore().status_code, 200)
        restored = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertIn(active["run_id"], restored["artifacts"]["transcript_txt"])

    def test_put_after_manifest_commit_cannot_persist_old_generated_fields(self):
        old = read_manifest(self.root, self.identity)["active_result"]
        attempt = create_attempt(self.root, self.identity, operation="reprocess")
        fresh = self.root / "generations" / attempt["run_id"]
        import shutil
        shutil.copytree(self.generation, fresh)
        (fresh / "notes.md").write_text("new generation", encoding="utf-8")
        (fresh / "lecture_analysis.json").write_text(json.dumps({"status": "success", "class_analysis": {"groups": [{"category": "other", "points": ["new analysis"]}]}, "notifications": []}), encoding="utf-8")
        complete_attempt(self.root, attempt, look_routes._generation_artifacts(fresh), self.note["id"])
        response = self.client.put(f'/api/notes/{self.note["id"]}', json={"title": "mine", "content": "mine"})
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(old["run_id"], attempt["run_id"])
        self.assertIn(attempt["run_id"], response.get_json()["data"]["artifacts"]["transcript_txt"])
        self.assertEqual(note_service.read_notes()[0]["analysis"]["class_analysis"], {"groups": [{"category": "other", "points": ["new analysis"]}]})
        old_ref = f"users/student/look/accounts/YWNjb3VudA/courses/Y291cnNl/lectures/bGVjdHVyZQ/generations/{old['run_id']}/transcript.txt"
        forged = self.client.put(f'/api/notes/{self.note["id"]}', json={"title": "mine", "content": "mine", "artifacts": {"transcript_txt": old_ref}})
        self.assertIn(attempt["run_id"], forged.get_json()["data"]["artifacts"]["transcript_txt"])
        self.assertIn(attempt["run_id"], note_service.read_legacy_note(self.note["id"])["artifacts"]["transcript_txt"])

    def test_published_look_analysis_cannot_be_overwritten_by_note_analyze(self):
        response = self.client.post(f'/api/notes/{self.note["id"]}/analyze')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(note_service.read_notes()[0]["analysis"]["class_analysis"], {"groups": [{"category": "other", "points": ["analysis"]}]})

    def test_first_publication_crash_before_note_write_reuses_manifest_note_id(self):
        note_service.write_notes([])
        (self.root / "manifest.json").unlink()
        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline, patch.object(look_routes, "BcutTranscriptionService"), patch.object(look_routes, "create_or_update_look_note", side_effect=KeyboardInterrupt("terminated")):
            def produce(_service, _course, _lecture, stage, **_kwargs):
                import shutil
                shutil.copytree(self.generation, stage, dirs_exist_ok=True)
                return SimpleNamespace(llm_completed=True)
            pipeline.return_value.process.side_effect = produce
            manager = Mock()
            manager.call.side_effect = lambda _user, _account, action: action(Mock())
            with self.assertRaises(KeyboardInterrupt):
                look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", username="student")
        active = read_manifest(self.root, self.identity)["active_result"]
        self.assertEqual(self.result()["note_status"], "not_created")
        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline:
            payload, started = look_routes.process_manifest_lecture(Mock(), "student", "account", "course", "lecture", username="student")
        self.assertTrue(started)

    def test_first_publication_crash_after_note_sync_hides_note_from_summaries(self):
        note_service.write_notes([])
        (self.root / "manifest.json").unlink()
        files = {path.relative_to(self.generation): path.read_bytes() for path in self.generation.rglob("*") if path.is_file()}
        manager = Mock()
        manager.call.side_effect = lambda _user, _account, action: action(Mock())

        def produce(_service, _course, _lecture, stage, **_kwargs):
            for relative, content in files.items():
                destination = stage / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            return SimpleNamespace(llm_completed=True)

        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline, patch.object(look_routes, "BcutTranscriptionService"), patch("services.lecture_processing_service.complete_attempt", side_effect=KeyboardInterrupt("terminated before manifest")):
            pipeline.return_value.process.side_effect = produce
            with self.assertRaises(KeyboardInterrupt):
                look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", username="student")
        raw_notes = json.loads((Path(self.workspace.name) / "notes.json").read_text(encoding="utf-8"))
        self.assertEqual(len(raw_notes), 1)
        self.assertIsNone(read_manifest(self.root, self.identity)["active_result"])
        self.assertEqual(note_service.read_note_summaries(), [])
        self.assertEqual(self.client.get(f'/api/notes/{raw_notes[0]["id"]}').status_code, 404)
        self.assertEqual(self.client.get("/api/notes").get_json()["data"], [])
        raw_notes[0]["folder_id"] = "folder-1"
        (Path(self.workspace.name) / "notes.json").write_text(json.dumps(raw_notes), encoding="utf-8")
        with patch("routes.folder_routes.read_folders",
                   return_value=[{"id": "folder-1", "name": "Folder", "user_id": "student"}]):
            folders = self.client.get("/api/folders").get_json()["data"]["folders"]
        self.assertEqual(folders[0]["note_count"], 0)

    def test_summary_requires_active_generation_analysis(self):
        (self.generation / "lecture_analysis.json").unlink()
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)
        self.assertEqual(note_service.read_note_summaries(), [])

    def test_invalid_manifest_never_exposes_active_note_detail_or_export(self):
        manifest_path = self.root / "manifest.json"
        manifest_path.write_text("{bad", encoding="utf-8")
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}/export?format=zip').status_code, 404)

    def test_mismatched_active_artifact_metadata_fails_closed_for_note_readers(self):
        from services.lecture_manifest_service import write_manifest
        manifest = read_manifest(self.root, self.identity)
        manifest["active_result"]["artifacts"]["transcript_txt"] = manifest["active_result"]["artifacts"]["notes"].copy()
        write_manifest(self.root, manifest)
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)

    def test_deletion_after_manifest_commit_is_not_revived_on_retry(self):
        note_id = self.note["id"]
        def terminate(*_args, **_kwargs):
            self.assertEqual(self.client.delete(f"/api/notes/{note_id}").status_code, 409)
            raise KeyboardInterrupt("terminated after delete")

        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "BcutTranscriptionService"), patch("services.lecture_pipeline.generate_markdown_notes", return_value="second content"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "second analysis", "overview": "second analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), patch.object(look_routes, "create_or_update_look_note", side_effect=terminate):
            with self.assertRaises(KeyboardInterrupt):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        run_id = read_manifest(self.root, self.identity)["active_result"]["run_id"]
        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline:
            with self.assertRaises(RuntimeError):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", retry_run_id=run_id, username="student")
        self.assertEqual(read_manifest(self.root, self.identity)["active_result"]["run_id"], run_id)

    def test_retry_after_deletion_during_reprocess_does_not_restore_tombstone(self):
        self.run_force_with_concurrent_delete(fail_completion=True)
        failed_run = read_manifest(self.root, self.identity)["latest_attempt"]["run_id"]
        files = {path.relative_to(self.generation): path.read_bytes() for path in self.generation.rglob("*") if path.is_file()}
        manager = Mock()
        manager.call.side_effect = lambda _user, _account, action: action(Mock())

        def produce(_service, _course, _lecture, stage, **_kwargs):
            for relative, content in files.items():
                destination = stage / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            return SimpleNamespace(llm_completed=True)

        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline, patch.object(look_routes, "BcutTranscriptionService"):
            pipeline.return_value.process.side_effect = produce
            with self.assertRaisesRegex(RuntimeError, "同步失败"):
                look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="reprocess", retry_run_id=failed_run, username="student")
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)

    def test_put_waits_for_note_sync_and_preserves_user_edit(self):
        entered, release, sync_entered = threading.Event(), threading.Event(), threading.Event()
        responses = []

        from routes import note_routes
        original_build = note_service.build_note

        def pause_build(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            return original_build(*args, **kwargs)

        def sync():
            with self.app.test_request_context():
                note_service.create_or_update_look_note("student", "course", "lecture", self.generation, account_id="account", before_sync=lambda _note: sync_entered.set())

        with patch.object(note_service, "build_note", side_effect=pause_build):
            editor = threading.Thread(target=lambda: responses.append(self.client.put(f'/api/notes/{self.note["id"]}', json={"title": "edited", "content": "edited"})))
            editor.start()
            self.assertTrue(entered.wait(timeout=5))
            worker = threading.Thread(target=sync)
            worker.start()
            try:
                self.assertFalse(sync_entered.wait(timeout=0.1))
            finally:
                release.set()
            worker.join(timeout=5)
        editor.join(timeout=5)
        self.assertTrue(sync_entered.is_set())
        self.assertEqual(responses[0].status_code, 200)
        self.assertEqual(note_service.read_notes()[0]["content"], "edited")

    def test_deleted_before_regenerate_failure_retry_restores_with_durable_intent(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        token = note_service.read_notes()[0]["deletion_token"]
        self.run_regenerate(fail_notes=True)
        failed = read_manifest(self.root, self.identity)["latest_attempt"]
        self.assertEqual(failed["restore_deleted_token"], token)
        self.assertEqual(self.result()["note_status"], "deleted")
        with patch("services.lecture_pipeline.generate_markdown_notes", return_value="retry notes"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "retry analysis", "overview": "retry analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), patch.object(look_routes, "BcutTranscriptionService"):
            payload, started = look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", retry_run_id=failed["run_id"], username="student")
        self.assertTrue(started)
        self.assertEqual(payload["note_status"], "active")
        self.assertEqual(payload["note_id"], self.note["id"])

    def test_regenerate_retry_does_not_revive_aba_deleted_note(self):
        with patch("services.note_service.now_text", return_value="same-second"):
            self.client.delete(f'/api/notes/{self.note["id"]}')
        first_deletion = note_service.read_notes()[0]
        self.run_regenerate(fail_notes=True)
        failed = read_manifest(self.root, self.identity)["latest_attempt"]
        self.assertEqual(self.restore().status_code, 200)
        with patch("services.note_service.now_text", return_value="same-second"):
            self.assertEqual(self.client.delete(f'/api/notes/{self.note["id"]}').status_code, 409)
        second_deletion = note_service.read_notes()[0]
        self.assertEqual(second_deletion["note_state"], "active")
        with patch("services.lecture_pipeline.generate_markdown_notes", return_value="retry notes"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "retry analysis", "overview": "retry analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), patch.object(look_routes, "BcutTranscriptionService"):
            payload, _started = look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", retry_run_id=failed["run_id"], username="student")
        self.assertEqual(payload["note_status"], "active")

    def test_deleted_before_reprocess_interruption_retry_restores(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        files = {path.relative_to(self.generation): path.read_bytes() for path in self.generation.rglob("*") if path.is_file()}
        manager = Mock()
        manager.call.side_effect = lambda _user, _account, action: action(Mock())

        def produce(_service, _course, _lecture, stage, **_kwargs):
            for relative, content in files.items():
                destination = stage / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            return SimpleNamespace(llm_completed=True)

        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline, patch.object(look_routes, "BcutTranscriptionService"), patch("services.lecture_processing_service.promote_staging_generation", side_effect=KeyboardInterrupt("terminated before commit")):
            pipeline.return_value.process.side_effect = produce
            with self.assertRaises(KeyboardInterrupt):
                look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="reprocess", username="student")
        failed = read_manifest(self.root, self.identity)["latest_attempt"]
        self.assertEqual(failed["restore_deleted_token"], note_service.read_notes()[0]["deletion_token"])
        with patch.object(look_routes, "look_note_metadata", return_value={}), patch.object(look_routes, "LecturePipeline") as pipeline, patch.object(look_routes, "BcutTranscriptionService"):
            pipeline.return_value.process.side_effect = produce
            payload, _started = look_routes.process_manifest_lecture(manager, "student", "account", "course", "lecture", operation="reprocess", retry_run_id=failed["run_id"], username="student")
        self.assertEqual(payload["note_status"], "active")

    def test_mismatched_raw_note_id_is_conflict_not_500_on_restore_or_process(self):
        note_service.write_notes([])
        self.sync_note()
        self.assertEqual(self.result()["note_status"], "missing")
        restored = self.restore()
        self.assertEqual(restored.status_code, 409)
        manager = Mock()
        manager.get_courses.return_value = [{"id": "course"}]
        with patch.object(look_routes, "get_tongji_account_service", return_value=manager), patch.object(look_routes, "get_processing_task_service") as tasks:
            response = self.client.post("/api/look/accounts/account/courses/course/lectures/lecture/process")
        self.assertEqual(response.status_code, 409)
        tasks.assert_not_called()
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)

    def test_replace_generated_look_content_is_user_modified_and_survives_projection(self):
        response = self.client.post(f'/api/notes/{self.note["id"]}/rewrite/replace', json={"rewritten_content": "my rewritten class notes"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["note"]["content_origin"], "user_modified")
        note = self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]
        self.assertEqual(note["content"], "my rewritten class notes")
        self.assertEqual(note_service.read_legacy_note(self.note["id"])["content_origin"], "user_modified")
        self.run_regenerate()
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').get_json()["data"]["content"], "my rewritten class notes")

    def test_intent_survives_termination_immediately_after_attempt_write(self):
        self.client.delete(f'/api/notes/{self.note["id"]}')
        token = note_service.read_notes()[0]["deletion_token"]
        with patch.object(look_routes, "look_note_metadata", return_value={}), patch("services.lecture_processing_service.update_attempt", side_effect=KeyboardInterrupt("terminated before task run id")):
            with self.assertRaises(KeyboardInterrupt):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        attempt = read_manifest(self.root, self.identity)["latest_attempt"]
        self.assertEqual(attempt["restore_deleted_token"], token)
        with patch("services.lecture_pipeline.generate_markdown_notes", return_value="retry notes"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "retry analysis", "overview": "retry analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), patch.object(look_routes, "BcutTranscriptionService"):
            payload, _started = look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        self.assertEqual(payload["note_status"], "active")

    def test_deletion_after_attempt_write_is_not_retry_restore_intent(self):
        with patch.object(look_routes, "look_note_metadata", return_value={}), patch("services.lecture_processing_service.update_attempt", side_effect=KeyboardInterrupt("terminated before task run id")):
            with self.assertRaises(KeyboardInterrupt):
                look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        self.assertEqual(read_manifest(self.root, self.identity)["latest_attempt"]["restore_deleted_token"], "")
        self.assertEqual(self.client.delete(f'/api/notes/{self.note["id"]}').status_code, 409)
        with patch("services.lecture_pipeline.generate_markdown_notes", return_value="retry notes"), patch("services.lecture_pipeline.generate_structured_class_overview", return_value={"topics": [{"title": "retry analysis", "overview": "retry analysis 概述。"}]}), patch("services.lecture_pipeline.extract_structured_notification_events", return_value={"local_events": []}), patch.object(look_routes, "BcutTranscriptionService"):
            payload, _started = look_routes.process_manifest_lecture(self.owned_manager(), "student", "account", "course", "lecture", operation="regenerate", username="student")
        self.assertEqual(payload["note_status"], "active")
