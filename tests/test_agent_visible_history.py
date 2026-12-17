"""Visible chat history is bounded independently from model history and reply references."""

import json
import unittest

from services.agent_conversation_service import ConversationError, ConversationStore


class VisibleHistoryTests(unittest.TestCase):
    def setUp(self):
        self.store = ConversationStore()
        self.identifier = self.store.create("alice")

    def finish_turn(self, question, answer, **kwargs):
        self.store.begin("alice", self.identifier)
        self.store.finish("alice", self.identifier, [
            {"role": "user", "content": question},
            {"role": "assistant", "content": answer},
        ], **kwargs)

    def test_thirty_turns_remain_visible_with_monotonic_revision(self):
        for index in range(30):
            self.finish_turn(str(index), "完整回答")
        messages, busy = self.store.snapshot("alice", self.identifier)
        self.assertEqual(len(messages), 60)
        self.assertFalse(busy)
        self.assertEqual(self.store.history_status("alice", self.identifier), {
            "visible_truncated": False, "visible_revision": 30, "visible_notice": None,
        })

    def test_message_limit_discards_whole_oldest_turns_and_reports_truncation(self):
        self.store.max_visible_messages = 4
        for index in range(3):
            self.store.begin("alice", self.identifier)
            self.store.finish("alice", self.identifier, visible_response=(f"问题{index}", f"回答{index}"))
        messages, _ = self.store.snapshot("alice", self.identifier)
        self.assertEqual([message["content"] for message in messages], ["问题1", "回答1", "问题2", "回答2"])
        status = self.store.history_status("alice", self.identifier)
        self.assertTrue(status["visible_truncated"])
        self.assertEqual(status["visible_revision"], 3)
        self.assertTrue(status["visible_notice"])
        self.assertFalse(any(message["role"] == "system" for message in messages))

    def test_character_limit_keeps_complete_message_content(self):
        self.store.max_visible_chars = 350
        for index in range(3):
            self.finish_turn(f"问题{index}" + "问" * 80, "完整公式 $$F=ma$$ " + "答" * 80)
        messages, _ = self.store.snapshot("alice", self.identifier)
        self.assertLessEqual(len(json.dumps(messages, ensure_ascii=False)), 350)
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["content"], "问题2" + "问" * 80)
        self.assertEqual(messages[1]["content"], "完整公式 $$F=ma$$ " + "答" * 80)

    def test_oversized_turn_is_omitted_without_expiring_canonical_reply_or_draft(self):
        self.store.max_visible_chars = 200
        result_id = self.store.put_note_result("alice", self.identifier, {"note_id": "note", "text": "临时改写"})
        self.finish_turn("讲解", "完整讲解" * 100, reply_reference={"kind": "explain", "text": "完整讲解" * 100})
        messages, _ = self.store.snapshot("alice", self.identifier)
        self.assertEqual(messages, [])
        status = self.store.history_status("alice", self.identifier)
        self.assertTrue(status["visible_truncated"])
        self.assertTrue(status["visible_notice"])
        reference = self.store.reply_references("alice", self.identifier)[0]
        self.assertEqual(self.store.get_reply_reference("alice", self.identifier, reference["message_id"])["text"], "完整讲解" * 100)
        self.assertEqual(self.store.get_note_result("alice", self.identifier, result_id)["text"], "临时改写")

    def test_turns_with_multiple_visible_answers_are_not_split(self):
        self.store.max_visible_messages = 4
        self.store.begin("alice", self.identifier)
        self.store.finish("alice", self.identifier, [
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "第一部分"},
            {"role": "assistant", "content": "第二部分"},
        ])
        self.finish_turn("第二问", "第二答")
        self.assertEqual(self.store.visible_messages("alice", self.identifier), [
            {"role": "user", "content": "第二问"}, {"role": "assistant", "content": "第二答"},
        ])

    def test_history_metadata_requires_conversation_ownership(self):
        with self.assertRaises(ConversationError) as denied:
            self.store.history_status("bob", self.identifier)
        self.assertEqual(denied.exception.status, 404)

    def test_operation_events_restore_without_changing_model_history_or_query_revision(self):
        self.finish_turn("问题", "回答")
        self.store.record_event("alice", self.identifier, "request-1", "请求失败")
        self.store.record_event("alice", self.identifier, "request-1", "已核对结果")
        visible = self.store.visible_messages("alice", self.identifier)
        self.assertEqual(visible[-1], {"role": "operation", "event_id": "request-1", "content": "已核对结果"})
        self.assertEqual(len(visible), 3)
        self.assertEqual(self.store.history_status("alice", self.identifier)["visible_revision"], 1)
        _, history = self.store.begin("alice", self.identifier)
        self.assertEqual([m["content"] for m in history], ["问题", "回答"])
        self.store.finish("alice", self.identifier)

    def test_events_are_owner_bound_and_share_visible_history_budget(self):
        with self.assertRaises(ConversationError):
            self.store.record_event("bob", self.identifier, "bad", "错误")
        self.store.max_visible_messages = 3
        self.finish_turn("问题", "回答")
        for index in range(4):
            self.store.record_event("alice", self.identifier, str(index), "操作结果")
        visible = self.store.visible_messages("alice", self.identifier)
        self.assertEqual(len(visible), 3)
        self.assertEqual([m["event_id"] for m in visible], ["1", "2", "3"])


if __name__ == "__main__":
    unittest.main()
