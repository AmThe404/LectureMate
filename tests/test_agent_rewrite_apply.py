"""Rewrite previews apply through the existing guarded Note/Action services.

tests.__init__ redirects all storage to a temporary directory. Only the LLM
boundary and explicit save failures are mocked; no real notes are touched.
"""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from services.agent_action_service import ActionStore, SaveNoteResultAction
from services.agent_rate_limiter import AgentRateLimiter
from services.note_service import commit_note_changes, note_revision, read_notes
from tests import test_agent_note_processing as note_tests


class AgentRewriteApplyTests(note_tests.AgentNoteTestCase):
    query = note_tests.AgentNoteCallingTests.query
    call = staticmethod(note_tests.AgentNoteCallingTests.call)

    def setUp(self):
        super().setUp()
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actions = ActionStore(Path(directory.name) / "actions.json", {
            "save_note_result": SaveNoteResultAction()})
        self.addCleanup(self.actions.close)
        for target, value in (
                ("routes.voice_agent_routes.conversation_store", self.conversations),
                ("routes.voice_agent_routes.action_store", self.actions),
                ("services.agent_action_service.action_store", self.actions),
                ("routes.voice_agent_routes.rate_limiter", AgentRateLimiter())):
            item = patch(target, value)
            item.start()
            self.addCleanup(item.stop)

    def preview(self, text="改写当前笔记", content="改写后的正文。", context=None, operation="rewrite"):
        with patch("services.ai_service.rewrite_text", return_value={"rewritten_content": content}), \
                patch("services.ai_service.summarize_text", return_value={"summary": content}):
            response = self.query(text, iter([
                self.call("process_note", {"operation": operation}),
                {"content": "处理完成", "tool_calls": []}]), context or {"note_id": "note-one"})
        self.assertTrue(response["success"], response)
        return response["data"]

    def apply(self, result_id, *, cid=None, csrf=True, **kwargs):
        conversation_id = cid or self.cid
        token = self.client.get(f"/api/voice-agent/conversations/{conversation_id}").get_json()["data"].get("action_csrf", "")
        headers = {"X-Agent-Conversation-ID": conversation_id}
        if csrf:
            headers["X-Agent-CSRF"] = token
        return self.client.post(f"/api/voice-agent/note-results/{result_id}/apply", headers=headers, **kwargs)

    def test_whole_note_is_unchanged_until_apply_and_cannot_apply_twice(self):
        data = self.preview()
        self.assertEqual(read_notes()[0]["content"], self.note["content"])
        self.assertEqual(len(data["rewrite_previews"]), 1)
        preview = data["rewrite_previews"][0]
        self.assertEqual(preview["note_id"], "note-one")
        self.assertEqual(preview["text"], "改写后的正文。")
        first = self.apply(preview["result_id"])
        self.assertEqual(first.status_code, 200, first.get_json())
        first_action = first.get_json()["data"]
        self.assertEqual(first_action["status"], "succeeded")
        self.assertEqual(read_notes()[0]["content"], preview["text"])
        saved_note = read_notes()[0]
        second = self.apply(preview["result_id"])
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertEqual(second.get_json()["data"]["action_id"], first_action["action_id"])
        self.assertEqual(read_notes()[0], saved_note)

    def test_selection_apply_preserves_the_rest_of_the_note(self):
        data = self.preview("改写选区", content="事务保持正确。", context={
            "note_id": "note-one", "selection": {"text": "事务保证一致性。", "start": 0, "end": 8}})
        self.assertEqual(read_notes()[0]["content"], self.note["content"])
        response = self.apply(data["rewrite_previews"][0]["result_id"])
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(read_notes()[0]["content"], "事务保持正确。索引用于加速查询。")

    def test_two_preview_messages_apply_the_selected_result(self):
        first = self.preview(content="第一条改写。")
        second = self.preview(content="第二条改写。")
        first_id = first["rewrite_previews"][0]["result_id"]
        second_id = second["rewrite_previews"][0]["result_id"]
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(len(second["rewrite_previews"]), 1)
        response = self.apply(first_id)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(read_notes()[0]["content"], "第一条改写。")
        stale = self.apply(second_id)
        self.assertEqual(stale.status_code, 409, stale.get_json())
        self.assertEqual(read_notes()[0]["content"], "第一条改写。")

    def test_edit_during_preview_causes_conflict_without_overwrite(self):
        data = self.preview()
        note = read_notes()[0]
        commit_note_changes("note-one", note_revision(note), {"content": "预览期间用户保存的新内容"})
        response = self.apply(data["rewrite_previews"][0]["result_id"])
        self.assertEqual(response.status_code, 409, response.get_json())
        self.assertEqual(read_notes()[0]["content"], "预览期间用户保存的新内容")

    def test_save_failure_preserves_preview_and_can_retry_safely(self):
        data = self.preview()
        preview = data["rewrite_previews"][0]
        with patch("services.note_service.commit_note_changes", side_effect=OSError("mock disk failure")):
            failed = self.apply(preview["result_id"])
        self.assertGreaterEqual(failed.status_code, 400, failed.get_json())
        self.assertEqual(read_notes()[0]["content"], self.note["content"])
        self.assertEqual(self.conversations.get_note_result("alice", self.cid, preview["result_id"])["text"], preview["text"])
        retried = self.apply(preview["result_id"])
        self.assertEqual(retried.status_code, 200, retried.get_json())
        self.assertEqual(read_notes()[0]["content"], preview["text"])

    def test_existing_replace_proposal_is_reused_by_apply(self):
        data = self.preview()
        preview = data["rewrite_previews"][0]
        proposed = self.actions.propose("alice", self.cid, "save_note_result", {
            "note_id": "note-one", "result_id": preview["result_id"],
            "conversation_id": self.cid, "mode": "replace"})
        response = self.apply(preview["result_id"])
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["data"]["action_id"], proposed["action_id"])
        self.assertEqual(len(self.actions.list_conversation("alice", self.cid)), 1)
        self.assertEqual(read_notes()[0]["content"], preview["text"])

    def test_committed_save_with_lost_acknowledgement_is_reconciled_once(self):
        data = self.preview()
        result_id = data["rewrite_previews"][0]["result_id"]

        def save_then_raise(*args, **kwargs):
            commit_note_changes(*args, **kwargs)
            raise OSError("mock acknowledgement lost after commit")

        with patch("services.note_service.commit_note_changes", side_effect=save_then_raise):
            first = self.apply(result_id)
        self.assertEqual(first.status_code, 200, first.get_json())
        self.assertEqual(first.get_json()["data"]["status"], "succeeded")
        saved_note = read_notes()[0]
        self.assertEqual(saved_note["content"], "改写后的正文。")
        second = self.apply(result_id)
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertEqual(read_notes()[0], saved_note)

    def test_unknown_save_result_does_not_allow_another_execution(self):
        data = self.preview()
        result_id = data["rewrite_previews"][0]["result_id"]
        with patch("services.note_service.commit_note_changes", side_effect=RuntimeError("unclassified failure")):
            first = self.apply(result_id)
        self.assertEqual(first.status_code, 503, first.get_json())
        actions = self.actions.list_conversation("alice", self.cid)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["status"], "unknown")
        with patch("services.note_service.commit_note_changes") as save:
            second = self.apply(result_id)
        self.assertEqual(second.status_code, 409, second.get_json())
        save.assert_not_called()
        self.assertEqual(read_notes()[0]["content"], self.note["content"])

    def test_non_rewrite_reply_has_no_rewrite_preview_and_summary_cannot_apply(self):
        summary = self.preview("概括当前笔记", operation="summarize")
        self.assertEqual(summary.get("rewrite_previews", []), [])
        _cid, history = self.conversations.begin("alice", self.cid)
        result_id = next(json.loads(m["content"])["result_id"] for m in history
                         if m["role"] == "tool" and "result_id" in json.loads(m["content"]))
        self.conversations.finish("alice", self.cid)
        response = self.apply(result_id)
        self.assertGreaterEqual(response.status_code, 400, response.get_json())
        search = self.query("搜索当前笔记里的事务", iter([
            self.call("process_note", {"operation": "search", "query": "事务"}),
            {"content": "搜索完成", "tool_calls": []}]), {"note_id": "note-one"})
        self.assertEqual(search["data"].get("rewrite_previews", []), [])
        self.assertEqual(read_notes()[0]["content"], self.note["content"])

    def test_history_restore_does_not_offer_executable_preview_metadata(self):
        self.preview()
        restored = self.client.get(f"/api/voice-agent/conversations/{self.cid}").get_json()["data"]
        self.assertNotIn("rewrite_previews", restored)
        self.assertFalse(any("rewrite_previews" in message or "result_id" in message for message in restored["messages"]))

    def test_apply_requires_result_owner_conversation_and_csrf(self):
        data = self.preview()
        result_id = data["rewrite_previews"][0]["result_id"]
        missing_csrf = self.apply(result_id, csrf=False)
        self.assertEqual(missing_csrf.status_code, 403, missing_csrf.get_json())
        other_cid = self.conversations.create("alice")
        wrong_conversation = self.apply(result_id, cid=other_cid)
        self.assertGreaterEqual(wrong_conversation.status_code, 400, wrong_conversation.get_json())
        with self.client.session_transaction() as session:
            session.update(user_id="bob", username="bob")
        wrong_owner = self.client.post(f"/api/voice-agent/note-results/{result_id}/apply", headers={
            "X-Agent-Conversation-ID": self.cid, "X-Agent-CSRF": "invalid"})
        self.assertGreaterEqual(wrong_owner.status_code, 400, wrong_owner.get_json())
        self.assertEqual(read_notes()[0]["content"], self.note["content"])

    def test_apply_rejects_client_supplied_replacement_text(self):
        data = self.preview()
        response = self.apply(data["rewrite_previews"][0]["result_id"], json={"text": "客户端伪造正文"})
        self.assertEqual(response.status_code, 400, response.get_json())
        self.assertEqual(read_notes()[0]["content"], self.note["content"])
