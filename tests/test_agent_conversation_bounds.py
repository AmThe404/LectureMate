"""Conversation compaction keeps resource identity without inventing a selection."""

import json
import unittest

from services.agent_conversation_service import ConversationStore


def tool_turn(name, result):
    return [
        {"role": "user", "content": "查询目标"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "lookup", "type": "function", "function": {
                "name": name, "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "lookup", "content": json.dumps(result, ensure_ascii=False)},
        {"role": "assistant", "content": "查询完成"},
    ]


class ConversationIdentityTests(unittest.TestCase):
    def compact(self, name, result):
        store = ConversationStore()
        identifier, _ = store.begin("alice")
        store.finish("alice", identifier, tool_turn(name, result))
        _, history = store.begin("alice", identifier)
        return json.loads(next(message["content"] for message in history if message["role"] == "tool"))

    def test_lecture_status_keeps_relationship_and_verified_focus(self):
        focus = {"account_id": "account", "course_id": "course", "lecture_id": "lecture",
                 "selection_basis": "explicit_selection"}
        result = {"ok": True, "account_id": "account", "course_id": "course", "lecture_id": "lecture",
                  "note_id": "note", "processing_status": "completed", "note_status": "present",
                  "note_validity_verified": True, "active_result_recorded": True, "focus_lecture": focus}
        compact = self.compact("get_lecture_status", result)
        for key, value in result.items():
            self.assertEqual(compact[key], value, key)

    def test_candidate_identity_and_complete_titles_survive_compaction(self):
        identifier, title = "l" * 128, "完整课次标题" * 30
        candidate = {"id": identifier, "title": title, "account_id": "a" * 128,
                     "course_id": "c" * 128, "lecture_id": identifier, "note_id": "n" * 128,
                     "date": "2026-10-25", "start_time": "08:00", "content": "不保留正文"}
        result = {"ok": True, "account_id": "account", "course_id": "course", "total": 1,
                  "selection_total": 1, "lectures": [candidate], "focus_lecture": {
                      "account_id": "account", "course_id": "course", "lecture_id": identifier,
                      "selection_basis": "unique_query"}}
        compact = self.compact("list_lectures", result)
        self.assertEqual(compact["course_id"], "course")
        self.assertEqual(compact["focus_lecture"], result["focus_lecture"])
        self.assertEqual(compact["lectures"][0], {key: value for key, value in candidate.items() if key != "content"})

    def test_status_and_multiple_candidates_do_not_invent_focus(self):
        for name, result in (
            ("get_lecture_status", {"ok": True, "lecture_id": "last", "note_id": "note"}),
            ("list_lectures", {"ok": True, "lectures": [{"id": "first"}, {"id": "last"}], "total": 2}),
        ):
            with self.subTest(name=name):
                self.assertNotIn("focus_lecture", self.compact(name, result))

    def test_unverified_focus_is_not_retained_as_selection(self):
        for focus in (
            {"account_id": "account", "course_id": "course", "lecture_id": "lecture", "selection_basis": "last_status"},
            {"course_id": "course", "lecture_id": "lecture", "selection_basis": "unique_query"},
        ):
            with self.subTest(focus=focus):
                compact = self.compact("get_lecture_status", {"ok": True, "focus_lecture": focus})
                self.assertNotIn("focus_lecture", compact)


if __name__ == "__main__":
    unittest.main()
