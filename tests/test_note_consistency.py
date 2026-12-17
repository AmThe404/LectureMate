"""Deterministic conflict/interleaving tests; all storage is isolated by tests.__init__."""
import threading
import unittest
from unittest.mock import patch

from flask import session

from services import note_service as notes
from services.storage_service import write_json_list
from utils.config import DATA_FILE


class NoteConsistencyTests(unittest.TestCase):
    def setUp(self):
        from app import create_app
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="consistency-test")
        self.context = self.app.test_request_context()
        self.context.push()
        session.update(user_id="alice", username="alice")
        self.addCleanup(self.context.pop)
        self.before = {"id": "one", "user_id": "alice", "title": "A", "content": "原文。重点。", "source_type": "manual"}
        write_json_list(DATA_FILE, [self.before, {**self.before, "id": "two", "title": "B"}])

    def test_targeted_commits_keep_different_notes_and_reject_same_note(self):
        one, two = notes.read_notes()
        notes.commit_note_changes("one", notes.note_revision(one), {"content": "新正文"})
        notes.commit_note_changes("two", notes.note_revision(two), {"tags": ["分类"]})
        current = notes.read_notes()
        self.assertEqual(current[0]["content"], "新正文")
        self.assertEqual(current[1]["tags"], ["分类"])
        with self.assertRaises(notes.NoteConflictError):
            notes.commit_note_changes("one", notes.note_revision(one), {"content": "过期正文"})

    def test_rewrite_interleaving_does_not_undo_other_note_update(self):
        from services.rewrite_service import generate_rewrite
        def rewrite(_text):
            other = notes.read_notes()[1]
            notes.commit_note_changes("two", notes.note_revision(other), {"content": "并发更新"})
            return {"rewritten_content": "改写结果"}
        with patch("services.ai_service.rewrite_text", side_effect=rewrite):
            result = generate_rewrite({"note_id": "one", "save": True})
        self.assertTrue(result["success"], result)
        self.assertEqual(notes.read_notes()[1]["content"], "并发更新")


    def test_classification_revalidates_after_model_and_preserves_other_note(self):
        from services.auto_classify_service import classify_note_to_folder
        from services.folder_service import write_folders
        write_folders([])
        def classify(_note, _folders):
            other = notes.read_notes()[1]
            notes.commit_note_changes("two", notes.note_revision(other), {"content": "另一篇新正文"})
            return "课程笔记", None
        with patch("services.auto_classify_service.classify_note_folder_name", side_effect=classify):
            result, error = classify_note_to_folder("one")
        self.assertIsNone(error)
        self.assertTrue(result["folder_id"])
        self.assertEqual(notes.read_notes()[1]["content"], "另一篇新正文")

    def test_editor_etag_rejects_stale_save_and_retains_original_version(self):
        client = self.app.test_client()
        with client.session_transaction() as session_data:
            session_data.update(user_id="alice", username="alice")
        revision = client.get("/api/notes/one").headers.get("ETag")
        self.assertTrue(revision)
        current = notes.read_notes()[0]
        notes.commit_note_changes("one", notes.note_revision(current), {"content": "Agent 修改"})
        result = client.put("/api/notes/one", json={"title": "旧编辑器", "content": "草稿"}, headers={"If-Match": revision})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.get_json()["data"]["code"], "NOTE_CONFLICT")
        current = notes.read_notes()[0]
        self.assertEqual(current["content"], "Agent 修改")
        self.assertIn(self.before["content"], [v["rewritten_content"] for v in current["rewrite_versions"]])

    def test_two_threads_commit_each_note_from_same_snapshot(self):
        snapshots = notes.read_notes()
        barrier = threading.Barrier(2)
        errors = []
        def edit(index):
            try:
                with self.app.test_request_context():
                    session.update(user_id="alice", username="alice")
                    barrier.wait(timeout=5)
                    note = snapshots[index]
                    notes.commit_note_changes(note["id"], notes.note_revision(note), {"content": f"线程 {index}"})
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=edit, args=(index,)) for index in (0, 1)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=8)
        self.assertFalse(errors, errors)
        self.assertEqual([n["content"] for n in notes.read_notes()], ["线程 0", "线程 1"])

    def test_same_note_concurrent_commits_have_one_conflict(self):
        snapshot = notes.read_notes()[0]
        barrier = threading.Barrier(2)
        outcomes = []
        def edit(text):
            with self.app.test_request_context():
                session.update(user_id="alice", username="alice")
                barrier.wait(timeout=5)
                try:
                    notes.commit_note_changes("one", notes.note_revision(snapshot), {"content": text})
                    outcomes.append("saved")
                except notes.NoteConflictError:
                    outcomes.append("conflict")
        threads = [threading.Thread(target=edit, args=(str(index),)) for index in (0, 1)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=8)
            self.assertFalse(thread.is_alive())
        self.assertCountEqual(outcomes, ["saved", "conflict"])

    def test_mutating_routes_require_revision_and_new_save_returns_new_revision(self):
        client = self.app.test_client()
        with client.session_transaction() as state:
            state.update(user_id="alice", username="alice")
        for method, path, payload in [
            ("PUT", "/api/notes/one", {"content": "过期"}),
            ("DELETE", "/api/notes/one", {}),
            ("POST", "/api/notes/one/rewrite/replace", {"content": "改写"}),
            ("POST", "/api/notes/one/classify", {}),
        ]:
            with self.subTest(path=path, method=method):
                response = client.open(path, method=method, json=payload, auto_revision=False)
                self.assertEqual(response.status_code, 428)
        before = client.get("/api/notes/one").headers["ETag"]
        response = client.put("/api/notes/one", json={"title": "A", "content": "编辑"}, headers={"If-Match": before})
        self.assertEqual(response.status_code, 200)
        after = response.headers["ETag"]
        self.assertNotEqual(before, after)
        self.assertEqual(client.get("/api/notes/one").headers["ETag"], after)
        deleted = client.delete("/api/notes/one", headers={"If-Match": before})
        self.assertEqual(deleted.status_code, 409)


    def test_batch_classification_reports_changed_note_and_keeps_other_changes(self):
        from services.auto_classify_service import auto_classify_unclassified_notes
        from services.folder_service import write_folders
        write_folders([])
        def classify(note, _folders):
            if note["id"] == "one":
                current = notes.read_notes()[0]
                notes.commit_note_changes("one", notes.note_revision(current), {"content": "并发编辑"})
            return "学习资料", None
        with patch("services.auto_classify_service.classify_note_folder_name", side_effect=classify):
            result = auto_classify_unclassified_notes()
        self.assertEqual((result["classified_count"], result["failed_count"]), (1, 1))
        self.assertEqual(notes.read_notes()[0]["content"], "并发编辑")
        self.assertFalse(notes.read_notes()[0]["folder_id"])
        self.assertTrue(notes.read_notes()[1]["folder_id"])

    def test_rewrite_preview_cannot_replace_new_content(self):
        from services.rewrite_service import generate_rewrite, replace_note_content_with_rewrite
        preview = generate_rewrite({"note_id": "one", "rewritten_content": "预览结果"})["data"]
        current = notes.read_notes()[0]
        notes.commit_note_changes("one", notes.note_revision(current), {"content": "较新正文"})
        with self.assertRaises(notes.NoteConflictError):
            replace_note_content_with_rewrite("one", preview["rewritten_content"], expected=preview["revision"])
        self.assertEqual(notes.read_notes()[0]["content"], "较新正文")

    def test_llm_computation_does_not_hold_note_lock(self):
        from services.rewrite_service import generate_rewrite
        def rewrite(_text):
            completed = threading.Event()
            def edit_other():
                with self.app.test_request_context():
                    session.update(user_id="alice", username="alice")
                    current = notes.read_notes()[1]
                    notes.commit_note_changes("two", notes.note_revision(current), {"content": "独立保存"})
                    completed.set()
            worker = threading.Thread(target=edit_other)
            worker.start()
            try:
                self.assertTrue(completed.wait(timeout=3), "LLM request held the Note lock")
            finally:
                worker.join(timeout=4)
            return {"rewritten_content": "版本"}
        with patch("services.ai_service.rewrite_text", side_effect=rewrite):
            self.assertTrue(generate_rewrite({"note_id": "one", "save": True})["success"])

    def test_unavailable_course_record_is_preserved_when_another_note_changes_or_is_created(self):
        from services.storage_service import read_json_list
        hidden = {"id": "hidden", "user_id": "alice", "source_type": "look", "content": "课程原文",
                  "source": {"course_id": "missing", "lecture_id": "missing", "account_id": "missing"}}
        write_json_list(DATA_FILE, [self.before, hidden])
        current = notes.read_notes()[0]
        notes.commit_note_changes("one", notes.note_revision(current), {"content": "修改"})
        self.assertIn("hidden", [item["id"] for item in read_json_list(DATA_FILE, "test read failed")])
        notes.create_note({"title": "新笔记", "content": "新内容"})
        self.assertIn("hidden", [item["id"] for item in read_json_list(DATA_FILE, "test read failed")])
