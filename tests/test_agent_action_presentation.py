"""User-facing Action projections keep execution records out of chat content."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.agent_action_service import ActionStore, SaveNoteResultAction
from services.agent_conversation_service import ConversationStore


class AgentActionPresentationTests(unittest.TestCase):
    note_id = "12345678-abcd-4321-abcd-123456789012"

    def saved_action(self, *, status="succeeded", mode="replace", operation="rewrite", selection=None):
        return {
            "action_id": "rewrite-action", "conversation_id": "conversation-one", "owner_user_id": "alice",
            "type": "save_note_result", "status": status,
            "title": "保存处理结果：数据库", "target": self.note_id,
            "params": {"note_id": self.note_id, "result_id": "result-one", "mode": mode,
                       "conversation_id": "conversation-one"},
            "snapshot": {"note_id": self.note_id, "operation": operation, "selection": selection,
                         "text": "事务保持数据正确。", "source_text": "事务保证一致性。", "note_hash": "private-hash"},
            "impact": "覆盖整篇正文；执行前再次校验笔记，保留原文版本，确认后才写入。",
            "created_at": 1000, "expires_at": 1600, "retain_until": 90000,
            "result": {"mode": mode, "note_id": self.note_id, "saved": True} if status == "succeeded" else None,
            "error": None,
        }

    def present(self, item):
        from services.agent_feedback_service import action_presentation
        before = copy.deepcopy(item)
        presentation = action_presentation(item)
        self.assertEqual(item, before, "Presentation must never rewrite the internal action")
        self.assertEqual(set(presentation), {"title", "description", "message"})
        self.assertTrue(all(isinstance(value, str) for value in presentation.values()))
        return presentation

    def assert_no_debug_fields(self, presentation):
        displayed = "\n".join(presentation.values())
        for internal in (self.note_id, "private-hash", "保存处理结果", "覆盖整篇正文", "执行前再次校验",
                         "服务端结果", "执行成功", '"saved"', '"note_id"', '"mode"'):
            self.assertNotIn(internal, displayed)

    def test_rewrite_success_has_one_readable_named_result(self):
        presentation = self.present(self.saved_action())
        self.assertEqual(presentation["message"], "已成功将改写内容应用到《数据库》。")
        self.assert_no_debug_fields(presentation)

    def test_pending_selection_explains_user_effect_without_implementation_details(self):
        presentation = self.present(self.saved_action(status="pending", selection={"text": "事务", "start": 0, "end": 2}))
        self.assertIn("数据库", presentation["description"])
        self.assertIn("选区", presentation["description"])
        self.assert_no_debug_fields(presentation)

    def test_summary_append_and_rewrite_version_have_distinct_user_results(self):
        summary = self.present(self.saved_action(mode="append", operation="summarize"))
        version = self.present(self.saved_action(mode="version"))
        self.assertIn("数据库", summary["message"])
        self.assertIn("数据库", version["message"])
        self.assertNotEqual(summary["message"], version["message"])
        self.assertIn("版本", version["message"])
        self.assert_no_debug_fields(summary)
        self.assert_no_debug_fields(version)

    def test_failed_unknown_cancelled_and_expired_actions_do_not_display_raw_errors(self):
        messages = []
        for status in ("failed", "unknown", "cancelled", "expired"):
            with self.subTest(status=status):
                item = self.saved_action(status=status)
                item["error"] = f"RuntimeError(note_id={self.note_id}, token=private-token, response={{'saved':False}})"
                presentation = self.present(item)
                self.assertTrue(presentation["message"])
                self.assertNotIn("RuntimeError", json.dumps(presentation, ensure_ascii=False))
                self.assertNotIn("private-token", json.dumps(presentation, ensure_ascii=False))
                self.assert_no_debug_fields(presentation)
                messages.append(presentation["message"])
        self.assertGreater(len(set(messages)), 1, "Different end states need understandable feedback")

    def test_other_shared_action_types_do_not_render_internal_titles_results_or_resource_ids(self):
        for action_type in ("move_note_to_folder", "retry_failed_task", "regenerate_lecture_note", "delete_look_note"):
            with self.subTest(action_type=action_type):
                item = self.saved_action()
                item.update(type=action_type, title="internal-operation-title", result={"task_id": self.note_id, "status": "queued"})
                item["params"].update(account_id=self.note_id, course_id=self.note_id, lecture_id=self.note_id, folder_id=self.note_id)
                item["snapshot"].update(note_title="数据库", title="数据库", course_name="数据库课程",
                                        lecture_name="第一讲", from_name="未分类", to_name="课程资料",
                                        source={"account_id": self.note_id, "course_id": self.note_id, "lecture_id": self.note_id})
                presentation = self.present(item)
                self.assertTrue(presentation["message"])
                self.assertNotIn("internal-operation-title", json.dumps(presentation, ensure_ascii=False))
                self.assert_no_debug_fields(presentation)

    def test_unknown_action_type_has_safe_generic_presentation(self):
        item = self.saved_action()
        item.update(type="private_tool_name", title="internal-title", error="Traceback: confidential")
        presentation = self.present(item)
        self.assertTrue(presentation["message"])
        displayed = json.dumps(presentation, ensure_ascii=False)
        for private in ("private_tool_name", "internal-title", "confidential"):
            self.assertNotIn(private, displayed)
        self.assert_no_debug_fields(presentation)

    def test_resource_id_fallback_names_are_not_displayed_as_note_titles(self):
        for kind in ("move_note_to_folder", "delete_look_note"):
            with self.subTest(kind=kind):
                item = self.saved_action()
                item.update(type=kind)
                item["snapshot"].update(note_title=self.note_id, title=self.note_id,
                                        from_name="未分类", to_name="课程资料", source={})
                presentation = self.present(item)
                self.assertIn("未命名", presentation["message"])
                self.assert_no_debug_fields(presentation)

    def test_truncated_course_resource_ids_are_not_used_as_human_labels(self):
        item = self.saved_action(status="pending")
        identifier = "private-course-resource-" * 4
        item.update(type="regenerate_lecture_note", title=f"重新生成课堂笔记：{identifier[:48]} / 第一讲")
        item["params"].update(course_id=identifier, lecture_id="lecture-one", account_id="account-one")
        presentation = self.present(item)
        self.assertNotIn(identifier[:48], str(presentation))
        self.assertIn("第一讲", presentation["description"])

    def test_existing_persisted_actions_are_projected_without_rewriting_or_deleting_history(self):
        item = self.saved_action()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "actions.json"
            path.write_text(json.dumps([item], ensure_ascii=False), encoding="utf-8")
            before = path.read_bytes()
            store = ActionStore(path, {"save_note_result": SaveNoteResultAction()}, clock=lambda: 1200)
            try:
                restored = store.get("alice", "conversation-one", "rewrite-action")
                listed = store.list_conversation("alice", "conversation-one")
                self.assertEqual(restored["presentation"]["message"], "已成功将改写内容应用到《数据库》。")
                self.assertEqual(listed, [restored])
                self.assertEqual(restored["result"], item["result"], "Business state remains available to clients")
                self.assertEqual(restored["status"], "succeeded")
                self.assertEqual(path.read_bytes(), before, "Loading old action records must not migrate or delete them")
                self.assert_no_debug_fields(restored["presentation"])
            finally:
                store.close()

    def test_technical_json_in_user_text_assistant_reply_and_note_preview_is_preserved(self):
        technical_text = '{"mode":"replace","note_id":"example-user-value","saved":true}'
        conversations = ConversationStore()
        cid = conversations.create("alice")
        conversations.finish("alice", cid, visible_response=(technical_text, "示例 JSON：" + technical_text))
        messages, processing = conversations.snapshot("alice", cid)
        self.assertFalse(processing)
        self.assertEqual(messages[0]["content"], technical_text)
        self.assertEqual(messages[1]["content"], "示例 JSON：" + technical_text)
        item = self.saved_action(status="pending")
        item["snapshot"]["text"] = technical_text
        public = ActionStore._public(item)
        self.assertEqual(public["preview"], technical_text)

    def test_apply_failure_response_does_not_expose_internal_exception_text(self):
        from app import create_app
        from services.agent_action_service import ActionError

        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="action-failure-presentation")
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice", agent_action_csrf="test-token")
        internal = f"RuntimeError(note_id={self.note_id}, token=private-token)"
        with patch("routes.voice_agent_routes.action_store.apply_rewrite", side_effect=ActionError(internal, 503)):
            response = client.post("/api/voice-agent/note-results/result-one/apply", headers={
                "X-Agent-Conversation-ID": "conversation-one", "X-Agent-CSRF": "test-token"})
        self.assertEqual(response.status_code, 503)
        message = response.get_json()["message"]
        self.assertTrue(message)
        for private in ("RuntimeError", self.note_id, "private-token"):
            self.assertNotIn(private, message)


if __name__ == "__main__":
    unittest.main()
