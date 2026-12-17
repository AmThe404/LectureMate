"""Isolated business tests: recommendation is mocked; persistence is real JSON."""

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.agent_action_service import ActionStore
from services.voice_agent_service import AgentError
from services.agent_classification_service import execute_classification, plan_classification
from services.agent_conversation_service import conversation_store
from services.folder_service import read_folders, write_folders
from services.note_service import commit_note_changes, note_revision, read_notes
from services.storage_service import read_json_list, write_json_list
from utils.config import DATA_FILE


class AgentClassificationTests(unittest.TestCase):
    def setUp(self):
        from app import create_app
        from flask import session
        from services.agent_rate_limiter import AgentRateLimiter
        limiter = patch("routes.voice_agent_routes.rate_limiter", AgentRateLimiter())
        limiter.start()
        self.addCleanup(limiter.stop)
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="classification-test")
        context = self.app.test_request_context()
        context.push()
        self.addCleanup(context.pop)
        session.update(user_id="alice", username="alice")
        self.notes = [
            {"id": "one", "user_id": "alice", "source_type": "manual", "title": "数据库", "content": "事务原理", "folder_id": ""},
            {"id": "two", "user_id": "alice", "source_type": "manual", "title": "索引", "content": "索引结构", "folder_id": ""},
            {"id": "filed", "user_id": "alice", "source_type": "manual", "title": "已分类", "content": "保持", "folder_id": "existing"},
            {"id": "foreign", "user_id": "bob", "source_type": "manual", "title": "他人", "content": "保持", "folder_id": ""},
            {"id": "deleted", "user_id": "alice", "source_type": "manual", "title": "已删除", "content": "保持", "note_state": "deleted"},
            {"id": "course", "user_id": "alice", "source_type": "look", "title": "课程", "content": "保持"},
        ]
        write_json_list(DATA_FILE, self.notes)
        write_folders([{"id": "existing", "user_id": "alice", "name": "已有目录"},
                       {"id": "foreign-folder", "user_id": "bob", "name": "学习资料"}])
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = ActionStore(Path(self.temp.name) / "actions.json",
                                 {})
        self.addCleanup(self.store.close)
        self.conversation = conversation_store.create("alice")
        self.addCleanup(lambda: conversation_store.delete("alice", self.conversation))
        recommendation = patch("services.agent_classification_service.classify_note_folder_name",
                               return_value=("学习资料", None))
        self.recommend = recommendation.start()
        self.addCleanup(recommendation.stop)

    def prepare(self, ids=None):
        return plan_classification("alice", ids)

    def execute(self, snapshot):
        return execute_classification("alice", snapshot)

    def gateway(self, text, *, current=None, args=None, legacy=False):
        from flask import g
        from services.voice_agent_service import _execute
        g.agent_conversation_id = self.conversation
        g.agent_user_text = text
        g.agent_note_context = {"note_id": current} if current else {}
        with patch("services.agent_action_service.action_store", self.store):
            return _execute("process_note" if legacy else "classify_notes",
                            {"operation": "classify", **(args or {})} if legacy else args or {}, "alice")

    def result_ids(self, result):
        return {row["note_id"] for row in result["results"]}

    def raw(self):
        return read_json_list(DATA_FILE, "test")

    def note(self, note_id):
        return next(note for note in read_notes() if note["id"] == note_id)

    def query(self, text, *, current=None, tool_name="classify_notes"):
        from tests.test_voice_agent import FakeClient, reply, tool
        from services.voice_agent_service import run_voice_agent
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        args = {"operation": "classify"} if tool_name == "process_note" else {}
        provider = FakeClient([reply([tool(tool_name, args)]), reply(content="等待确认；note_id；版本检查")])
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kwargs:
                   run_voice_agent(text, user, provider, **kwargs)), \
             patch("routes.voice_agent_routes.action_store", self.store), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                 base_url="http://mock", api_key="mock", model="mock")):
            response = client.post("/api/voice-agent/query", json={"text": text, "conversation_id": self.conversation,
                                    "note_context": {"note_id": current} if current else None})
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["data"]

    def test_query_returns_concise_result_without_model_confirmation_or_details(self):
        data = self.query("分类当前笔记", current="one")
        self.assertEqual(data["answer"], "已将《数据库》归类到「学习资料」。已创建文件夹「学习资料」。")
        self.assertEqual(data["actions"], [])
        self.assertEqual(data["links"], [])
        self.assertTrue(data["notes_changed"])
        messages, processing = conversation_store.snapshot("alice", self.conversation)
        self.assertFalse(processing)
        self.assertEqual(messages[-1]["content"], data["answer"])
        self.assertEqual(self.note("one")["content"], "事务原理")

    def test_query_failure_is_friendly_and_does_not_claim_success(self):
        self.recommend.return_value = ("已有目录", None)
        with patch("services.agent_classification_service.move_note_to_folder", side_effect=OSError("private/path disk error")):
            data = self.query("分类当前笔记", current="one")
        self.assertEqual(data["answer"], "1 篇笔记暂时无法分类，请稍后重试。")
        self.assertFalse(data["notes_changed"])
        self.assertEqual(data["actions"], [])
        self.assertEqual(self.note("one")["folder_id"], "")
        self.assertEqual(self.note("one")["content"], "事务原理")

    def test_query_folder_creation_failure_is_friendly(self):
        with patch("services.agent_classification_service.write_folders", side_effect=OSError("private disk error")):
            data = self.query("分类当前笔记", current="one")
        self.assertEqual(data["answer"], "1 篇笔记暂时无法分类，请稍后重试。")
        self.assertFalse(data["notes_changed"])
        self.assertEqual(self.note("one")["folder_id"], "")

    def test_query_partial_failure_reports_only_actual_outcome(self):
        from services.note_service import move_note_to_folder
        def move(user, note_id, *args):
            if note_id == "two":
                raise OSError("private failure")
            return move_note_to_folder(user, note_id, *args)
        with patch("services.agent_classification_service.move_note_to_folder", side_effect=move):
            data = self.query("分类所有未分类普通笔记")
        self.assertIn("已将 1 篇笔记归类到「学习资料」", data["answer"])
        self.assertIn("1 篇笔记暂时无法分类", data["answer"])
        self.assertNotIn("private", data["answer"])
        self.assertTrue(data["notes_changed"])
        self.assertEqual(self.note("two")["folder_id"], "")

    def test_query_recommendation_time_edit_is_not_overwritten(self):
        def recommend(note, _folders):
            commit_note_changes(note["id"], note_revision(note), {"content": "并发更新正文"})
            return "学习资料", None
        self.recommend.side_effect = recommend
        data = self.query("分类当前笔记", current="one")
        self.assertIn("未完成分类", data["answer"])
        self.assertFalse(data["notes_changed"])
        self.assertEqual(self.note("one")["content"], "并发更新正文")
        self.assertEqual(self.note("one")["folder_id"], "")

    def test_query_ambiguous_title_never_writes_or_shows_confirmation(self):
        write_json_list(DATA_FILE, [*self.notes, {**self.notes[0], "id": "duplicate"}])
        before = self.raw()
        data = self.query("分类《数据库》", current="two")
        self.assertIn("更准确的标题", data["answer"])
        self.assertFalse(data["notes_changed"])
        self.assertEqual(data["actions"], [])
        self.assertEqual(self.raw(), before)
        self.recommend.assert_not_called()

    def test_query_already_classified_and_course_notes_explain_business_rule(self):
        for note_id, expected in [("filed", "已经分类"), ("course", "课程笔记不参与分类")]:
            with self.subTest(note_id=note_id):
                data = (self.query("分类《课程》") if note_id == "course" else
                        self.query("分类当前笔记", current=note_id))
                self.assertIn(expected, data["answer"])
                self.assertFalse(data["notes_changed"])

    def test_query_large_batch_is_not_rejected_after_successful_writes(self):
        write_json_list(DATA_FILE, [{**self.notes[0], "id": f"batch-{i}"} for i in range(60)])
        data = self.query("分类所有未分类普通笔记")
        self.assertEqual(data["answer"], "已将 60 篇笔记归类到「学习资料」。已创建文件夹「学习资料」。")
        self.assertTrue(all(note["folder_id"] for note in read_notes()))

    def test_missing_specific_target_never_defaults_to_batch(self):
        for text in ("分类这篇笔记", "将找不到的笔记归类", "归档找不到的笔记"):
            with self.subTest(text=text), self.assertRaises(AgentError):
                self.gateway(text)
        self.recommend.assert_not_called()

    def test_retired_classification_actions_are_unavailable(self):
        from services.agent_action_service import ActionError, MoveNoteAction, action_store
        self.assertNotIn("classify_notes", action_store.handlers)
        self.store.handlers["move_note_to_folder"] = MoveNoteAction()
        action = self.store.propose("alice", self.conversation, "move_note_to_folder",
                                    {"note_id": "one", "folder_id": "existing"})
        items = self.store._read()
        items[0]["type"] = "classify_notes"
        self.store._write(items)
        self.assertEqual(self.store.list_conversation("alice", self.conversation), [])
        with self.assertRaises(ActionError):
            self.store.confirm("alice", self.conversation, action["action_id"])
        self.assertEqual(self.note("one")["folder_id"], "")

    def test_gateway_single_executes_without_confirmation_or_saved_plan(self):
        result = self.gateway("帮我分类", current="one")
        self.assertEqual(result.get("classified_count"), 1)
        self.assertNotIn("action", result)
        self.assertEqual(self.store._read(), [])
        self.assertEqual(self.note("one")["content"], "事务原理")
        self.assertEqual(self.note("two")["folder_id"], "")
        self.assertIn("学习资料", result["message"])
        self.assertNotIn("确认", result["message"])

    def test_gateway_batch_executes_only_eligible_notes(self):
        result = self.gateway("分类所有未分类普通笔记")
        self.assertEqual(result.get("classified_count"), 2)
        self.assertEqual(self.note("filed")["folder_id"], "existing")
        self.assertEqual(self.note("foreign")["folder_id"], "")
        self.assertEqual(self.store._read(), [])

    def test_snapshot_is_read_only_and_default_batch_only_eligible_manual_notes(self):
        notes, folders = self.raw(), read_folders()
        plan = self.prepare()
        self.assertEqual({entry["note_id"] for entry in plan["entries"]}, {"one", "two"})
        self.assertEqual(self.raw(), notes)
        self.assertEqual(read_folders(), folders)
        self.assertEqual(self.recommend.call_count, 2)

    def test_explicit_single_does_not_broaden_and_rejects_course_classified_foreign_deleted(self):
        plan = self.prepare(["two"])
        self.assertEqual([entry["note_id"] for entry in plan["entries"]], ["two"])
        for note_id in ("filed", "course", "foreign", "deleted", "missing"):
            with self.subTest(note_id=note_id), self.assertRaises(AgentError):
                plan_classification("alice", [note_id])

    def test_execute_batch_creates_one_folder_and_preserves_other_notes(self):
        before = {note["id"]: note for note in self.raw()}
        action = self.prepare()
        result = self.execute(action)
        self.assertEqual(result["classified_count"], 2)
        self.assertEqual(result["conflict_count"] + result["failed_count"] + result["skipped_count"], 0)
        self.assertEqual(len(result["created_folders"]), 1)
        folder = next(folder for folder in read_folders() if folder["id"] == self.note("one")["folder_id"])
        self.assertEqual(folder["user_id"], "alice")
        self.assertEqual(self.note("two")["folder_id"], folder["id"])
        after = {note["id"]: note for note in self.raw()}
        for note_id in ("filed", "foreign", "deleted", "course"):
            self.assertEqual(after[note_id], before[note_id])

    def test_execute_reuses_existing_unique_folder_without_calling_model_again(self):
        self.recommend.return_value = ("已有目录", None)
        action = self.prepare(["one"])
        self.assertEqual(self.recommend.call_count, 1)
        result = self.execute(action)
        self.assertEqual(self.recommend.call_count, 1)
        self.assertEqual(result["created_folders"], [])
        self.assertEqual(self.note("one")["folder_id"], "existing")

    def test_replaying_snapshot_does_not_repeat_writes(self):
        snapshot = self.prepare(["one"])
        self.execute(snapshot)
        after, folders = self.raw(), read_folders()
        self.assertEqual(self.execute(snapshot)["classified_count"], 1)
        self.assertEqual(self.raw(), after)
        self.assertEqual(read_folders(), folders)

    def test_cross_user_cannot_prepare_or_execute(self):
        from flask import session
        snapshot = self.prepare(["one"])
        session.update(user_id="bob", username="bob")
        with self.assertRaises(AgentError):
            plan_classification("alice")
        with self.assertRaises(AgentError):
            self.execute(snapshot)
        with self.assertRaises(AgentError):
            execute_classification("bob", snapshot)
        session.update(user_id="alice", username="alice")
        self.assertEqual(self.note("one")["folder_id"], "")

    def test_edited_target_conflicts_but_other_target_is_completed(self):
        action = self.prepare()
        original = self.note("one")
        commit_note_changes("one", note_revision(original), {"content": "最新正文"})
        result = self.execute(action)
        self.assertEqual((result["classified_count"], result["conflict_count"]), (1, 1))
        self.assertEqual(self.note("one")["content"], "最新正文")
        self.assertEqual(self.note("one")["folder_id"], "")
        self.assertNotEqual(self.note("two")["folder_id"], "")
        # A new attempt selects only remaining unclassified notes.
        plan = self.prepare()
        self.assertEqual([entry["note_id"] for entry in plan["entries"]], ["one"])

    def test_classified_target_is_skipped_without_reclassification(self):
        action = self.prepare()
        note = self.note("one")
        commit_note_changes("one", note_revision(note), {"folder_id": "existing"})
        result = self.execute(action)
        self.assertEqual((result["classified_count"], result["skipped_count"]), (1, 1))
        self.assertEqual(self.note("one")["folder_id"], "existing")

    def test_deleted_or_reassigned_target_conflicts_without_restoration(self):
        action = self.prepare()
        notes = self.raw()
        notes[0]["user_id"] = "bob"
        notes[1]["note_state"] = "deleted"
        write_json_list(DATA_FILE, notes)
        result = self.execute(action)
        self.assertEqual(result["conflict_count"], 2)
        self.assertEqual(result["classified_count"], 0)
        self.assertEqual(self.raw(), notes)

    def test_changed_existing_folder_snapshot_conflicts(self):
        self.recommend.return_value = ("已有目录", None)
        action = self.prepare(["one"])
        folders = read_folders()
        folders[0]["name"] = "被重命名"
        write_folders(folders)
        result = self.execute(action)
        self.assertEqual(result["conflict_count"], 1)
        self.assertEqual(self.note("one")["folder_id"], "")

    def test_new_folder_name_is_reused_if_created_during_recommendation(self):
        action = self.prepare()
        write_folders([*read_folders(), {"id": "created-meanwhile", "name": "学习资料", "user_id": "alice"}])
        result = self.execute(action)
        self.assertEqual(result["classified_count"], 2)
        self.assertEqual(result["created_folders"], [])
        self.assertEqual(self.note("one")["folder_id"], "created-meanwhile")
        self.assertEqual(self.note("two")["folder_id"], "created-meanwhile")

    def test_duplicate_folder_names_refused_before_and_after_recommendation(self):
        folders = read_folders()
        duplicate = [{"id": "first", "name": "学习资料", "user_id": "alice"},
                     {"id": "second", "name": "学习资料", "user_id": "alice"}]
        write_folders([*folders, *duplicate])
        with self.assertRaises(AgentError):
            self.prepare(["one"])
        write_folders(folders)
        action = self.prepare(["one"])
        write_folders([*folders, *duplicate])
        result = self.execute(action)
        self.assertEqual(result["conflict_count"], 1)
        self.assertEqual(self.note("one")["folder_id"], "")

    def test_partial_write_failure_and_new_attempt_only_select_remaining(self):
        from services.note_service import move_note_to_folder
        action = self.prepare()
        actual = move_note_to_folder
        def write(user_id, note_id, *args, **kwargs):
            if note_id == "two":
                raise OSError("simulated write failure")
            return actual(user_id, note_id, *args, **kwargs)
        with patch("services.agent_classification_service.move_note_to_folder", side_effect=write):
            result = self.execute(action)
        self.assertEqual((result["classified_count"], result["failed_count"]), (1, 1))
        plan = self.prepare()
        self.assertEqual([entry["note_id"] for entry in plan["entries"]], ["two"])
        self.assertEqual(self.execute(plan)["classified_count"], 1)
        self.assertEqual(len([folder for folder in read_folders() if folder["user_id"] == "alice" and folder["name"] == "学习资料"]), 1)

    def test_error_after_persisted_write_is_counted_as_completed_from_receipt(self):
        from services.note_service import move_note_to_folder
        action = self.prepare(["one"])
        actual = move_note_to_folder
        def interrupted(*args, **kwargs):
            actual(*args, **kwargs)
            raise OSError("after successful atomic write")
        with patch("services.agent_classification_service.move_note_to_folder", side_effect=interrupted):
            result = self.execute(action)
        self.assertEqual((result["classified_count"], result["failed_count"]), (1, 0))

    def test_new_classification_replaces_prior_move_receipt_after_manual_unfiling(self):
        from services.note_service import move_note_to_folder, note_move_snapshot
        move_note_to_folder("alice", "one", "existing", note_move_snapshot("alice", "one", "existing"), "a" * 32)
        note = self.note("one")
        commit_note_changes("one", note_revision(note), {"folder_id": ""})
        action = self.prepare(["one"])
        self.assertEqual(self.execute(action)["classified_count"], 1)
        self.assertEqual(self.note("one")["_last_agent_move_action_id"], action["plan_id"])
        self.assertNotEqual(self.note("one")["folder_id"], "")

    def test_recommendation_runs_without_holding_global_write_lock(self):
        from services.note_service import _note_mutation_lock
        free = []
        def recommend(_note, _folders):
            def probe():
                acquired = _note_mutation_lock.acquire(blocking=False)
                free.append(acquired)
                if acquired:
                    _note_mutation_lock.release()
            thread = threading.Thread(target=probe)
            thread.start()
            thread.join(timeout=2)
            return "学习资料", None
        self.recommend.side_effect = recommend
        self.prepare(["one"])
        self.assertEqual(free, [True])

    def test_gateway_scope_priority_default_current_explicit_and_all_over_course(self):
        cases = [("帮我分类笔记", None, {"one", "two"}),
                 ("帮我分类", "one", {"one"}),
                 ("把《索引》分类", "one", {"two"}),
                 ("整理所有未分类普通笔记", "course", {"one", "two"})]
        for text, current, expected in cases:
            with self.subTest(text=text):
                write_json_list(DATA_FILE, self.notes)
                self.assertEqual(self.result_ids(self.gateway(text, current=current)), expected)

    def test_gateway_current_course_and_same_title_require_clarification(self):
        from services.voice_agent_service import AgentError
        with self.assertRaises(AgentError):
            self.gateway("帮我分类", current="course")
        notes = self.raw()
        notes.append({**self.notes[0], "id": "duplicate-title"})
        write_json_list(DATA_FILE, notes)
        with self.assertRaises(AgentError):
            self.gateway("把《数据库》分类", current="two")
        self.assertEqual(self.store._read(), [])

    def test_gateway_model_id_cannot_override_current_or_force_single_batch_target(self):
        result = self.gateway("帮我分类", current="one", args={"note_id": "two"})
        self.assertEqual(self.result_ids(result), {"one"})
        write_json_list(DATA_FILE, self.notes)
        result = self.gateway("帮我分类笔记", args={"note_id": "two"})
        self.assertEqual(self.result_ids(result), {"one", "two"})
        write_json_list(DATA_FILE, self.notes)
        # Both exposed tool names use the same scope gate.
        result = self.gateway("帮我分类", current="one", args={"note_id": "two"}, legacy=True)
        self.assertEqual(self.result_ids(result), {"one"})

    def test_gateway_quoted_title_containing_all_does_not_expand_scope(self):
        notes = self.raw()
        notes[0]["title"] = "所有人的普通笔记"
        write_json_list(DATA_FILE, notes)
        result = self.gateway("把《所有人的普通笔记》分类", current="two")
        self.assertEqual(self.result_ids(result), {"one"})

    def test_gateway_negated_classification_does_not_execute(self):
        from services.voice_agent_service import AgentError
        with self.assertRaises(AgentError):
            self.gateway("不要分类所有未分类笔记")
        self.assertEqual(self.store._read(), [])
