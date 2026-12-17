import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, g, session

from services.agent_conversation_service import ConversationStore
from services.voice_agent_service import (AgentError, _execute, _explicit_note_conditions,
                                         _last_note_search, _validate, _verified_note_lecture_date, run_voice_agent)


def call(name, arguments, identifier="call-1"):
    return {"id": identifier, "name": name, "arguments": arguments}


def reply(*calls, content="已完成"):
    return {"content": content, "tool_calls": list(calls)}


def search_history(notes, total=None):
    return [{"role": "assistant", "content": "", "tool_calls": [{
        "id": "history-search", "type": "function", "function": {
            "name": "search_notes", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "history-search", "content": json.dumps({
            "ok": True, "notes": [{"id": note["id"], "title": note["title"]} for note in notes],
            "total": len(notes) if total is None else total, "query_grounded": True})}]


def opened_history(identifier):
    return [{"role": "assistant", "content": "", "tool_calls": [{
        "id": "history-open", "type": "function", "function": {
            "name": "open_note", "arguments": json.dumps({"note_id": identifier})}}]},
        {"role": "tool", "tool_call_id": "history-open", "content": json.dumps({
            "ok": True, "id": identifier, "title": "先前打开的笔记"})}]


class NoteNavigationTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "navigation-unit-test"
        self.notes = [
            {"id": "n1", "user_id": "alice", "title": "矩阵求逆", "content": "正文" * 4000},
            {"id": "n2", "user_id": "alice", "title": "矩阵分解", "content": "第二篇正文"},
            {"id": "foreign", "user_id": "bob", "title": "秘密", "content": "secret"},
            {"id": "deleted", "user_id": "alice", "note_state": "deleted", "title": "已删除"},
        ]
        for item in [patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                base_url="https://example.invalid", api_key="mock", model="mock")),
                patch("services.voice_agent_service.read_notes", side_effect=lambda: self.notes)]:
            item.start()
            self.addCleanup(item.stop)

    def run_agent(self, text, responses, history=None):
        with self.app.test_request_context("/"):
            session.update(user_id="alice", username="alice")
            with patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools",
                       side_effect=responses) as provider:
                answer, turn = run_voice_agent(text, "alice", history=history, return_turn=True)
            return answer, turn, getattr(g, "agent_navigation", None), provider

    def assert_navigation(self, navigation, identifier="n1"):
        self.assertEqual(navigation, {"type": "note", "note_id": identifier,
                                     "href": f"/api/voice-agent/resources/note/{identifier}"})

    def test_unique_search_references_survive_real_conversation_compaction(self):
        store = ConversationStore()
        identifier, _ = store.begin("alice")
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:1]):
            _, turn, _, _ = self.run_agent("查找矩阵的笔记", [
                reply(call("search_notes", {"query": "矩阵"})), reply()])
        store.finish("alice", identifier, turn)
        _, history = store.begin("alice", identifier)
        for text in ("打开这篇笔记", "打开刚才那篇", "帮我打开它", "打开刚才找到的笔记"):
            with self.subTest(text=text):
                self.assertEqual(_explicit_note_conditions(text), {})
                _, _, navigation, _ = self.run_agent(text, [
                    reply(call("open_note", {"note_id": "n1"})), reply()], history)
                self.assert_navigation(navigation)

    def test_reference_rejects_wrong_id_and_incomplete_or_ungrounded_history(self):
        for identifier, changes in (("n2", {}), ("n1", {"total": 2}),
                                    ("n1", {"truncated": True}),
                                    ("n1", {"history_truncated": True}),
                                    ("n1", {"query_grounded": False})):
            history = search_history(self.notes[:1])
            result = json.loads(history[-1]["content"])
            result.update(changes)
            history[-1]["content"] = json.dumps(result)
            with self.subTest(identifier=identifier, changes=changes):
                _, _, navigation, _ = self.run_agent("打开这篇笔记", [
                    reply(call("open_note", {"note_id": identifier})), reply()], history)
                self.assertIsNone(navigation)

    def test_reference_without_candidates_cannot_be_recreated_by_model_search(self):
        for history in (None, search_history([])):
            with self.subTest(history=history), patch(
                    "services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:1]):
                _, _, navigation, _ = self.run_agent("打开这篇笔记", [
                    reply(call("search_notes", {"query": "这篇"})),
                    reply(call("open_note", {"note_id": "n1"})), reply()], history)
                self.assertIsNone(navigation)

    def test_multi_candidate_reference_cannot_be_narrowed_in_followup(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:1]):
            answer, turn, navigation, _ = self.run_agent("打开这篇笔记", [
                reply(call("search_notes", {"query": "矩阵求逆"})),
                reply(call("open_note", {"note_id": "n1"})), reply()], search_history(self.notes[:2]))
        self.assertIsNone(navigation)
        self.assertNotIn("open_note", answer)
        self.assertEqual(_last_note_search(turn)["total"], 2)

    def test_same_turn_course_candidates_cannot_be_overwritten_by_narrowing(self):
        for note in self.notes[:2]:
            note["source"] = {"course_name": "矩阵"}
        with patch("services.voice_agent_service.search_notes_by_keyword", side_effect=[self.notes[:2], self.notes[:1]]):
            _, turn, navigation, _ = self.run_agent("打开课程《矩阵》的笔记", [
                reply(call("search_notes", {"query": "矩阵"})),
                reply(call("search_notes", {"query": "矩阵求逆"}, "second")),
                reply(call("open_note", {"note_id": "n1"})), reply()])
        self.assertIsNone(navigation)
        results = [json.loads(m["content"]) for m in turn if m["role"] == "tool" and "total" in json.loads(m["content"])]
        self.assertEqual([result["total"] for result in results], [2, 2])

    def test_search_display_and_followup_use_the_same_candidates(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", side_effect=[self.notes[:2], self.notes[1:2]]):
            answer, turn, _, _ = self.run_agent("查找矩阵的笔记", [
                reply(call("search_notes", {"query": "矩阵"})),
                reply(call("search_notes", {"query": "分解"}, "second")), reply(content="找到2篇：1. 矩阵求逆；2. 矩阵分解")])
        self.assertIn("找到2篇", answer)
        self.assertIn("矩阵求逆", answer)
        self.assertIn("矩阵分解", answer)
        self.assertEqual(_last_note_search(turn)["total"], 2)

    def test_user_requested_new_search_replaces_previous_ambiguity(self):
        for text in ("重新筛选矩阵求逆的笔记并打开", "查找矩阵求逆的笔记并打开"):
            with self.subTest(text=text), patch("services.voice_agent_service.search_notes_by_keyword",
                                                return_value=self.notes[:1]):
                _, turn, navigation, _ = self.run_agent(text, [
                    reply(call("search_notes", {"query": "矩阵求逆"})),
                    reply(call("open_note", {"note_id": "n1"})), reply()], search_history(self.notes[:2]))
                self.assert_navigation(navigation)
                self.assertEqual(_last_note_search(turn)["total"], 1)

    def test_empty_or_failed_new_search_does_not_revive_previous_candidates(self):
        history = [{"role": "user", "content": "查找矩阵"}, *search_history(self.notes[:1])]
        for result in ({"ok": True, "notes": [], "total": 0}, {"ok": False, "error": "查询失败"}):
            newer = [{"role": "user", "content": "重新筛选其他笔记"}, *search_history([])]
            newer[-1]["content"] = json.dumps(result)
            _, _, navigation, _ = self.run_agent("打开这篇", [
                reply(call("open_note", {"note_id": "n1"})), reply()], [*history, *newer])
            self.assertIsNone(navigation)

    def test_idle_chat_preserves_reference_but_other_conversation_and_pruning_do_not(self):
        store = ConversationStore()
        identifier, _ = store.begin("alice")
        store.finish("alice", identifier, [{"role": "user", "content": "查找矩阵"},
                                          *search_history(self.notes[:1]), {"role": "assistant", "content": "找到一篇"}])
        store.begin("alice", identifier)
        store.finish("alice", identifier, [{"role": "user", "content": "谢谢"}, {"role": "assistant", "content": "不客气"}])
        _, history = store.begin("alice", identifier)
        _, _, navigation, _ = self.run_agent("打开它", [reply(call("open_note", {"note_id": "n1"})), reply()], history)
        self.assert_navigation(navigation)
        _, fresh = store.begin("alice")
        _, _, navigation, _ = self.run_agent("打开它", [reply(call("open_note", {"note_id": "n1"})), reply()], fresh)
        self.assertIsNone(navigation)
        store.finish("alice", identifier)
        store.max_history_chars = 200
        _, pruned = store.begin("alice", identifier)
        _, _, navigation, _ = self.run_agent("打开它", [reply(call("open_note", {"note_id": "n1"})), reply()], pruned)
        self.assertIsNone(navigation)

    def test_unique_reference_still_rechecks_deleted_and_foreign_note(self):
        history = search_history(self.notes[:1])
        for changes in ({"note_state": "deleted"}, {"user_id": "bob"}):
            with self.subTest(changes=changes):
                self.notes[0].update(changes)
                _, _, navigation, _ = self.run_agent("打开它", [reply(call("open_note", {"note_id": "n1"})), reply()], history)
                self.assertIsNone(navigation)
                self.notes[0].update(note_state="active", user_id="alice")

    def test_unique_history_does_not_override_explicit_different_target(self):
        for text in ("打开其他课程的笔记", "打开标题为其他笔记的笔记"):
            with self.subTest(text=text):
                _, _, navigation, _ = self.run_agent(text, [
                    reply(call("open_note", {"note_id": "n1"})), reply()], search_history(self.notes[:1]))
                self.assertIsNone(navigation)

    def test_condition_ordinal_rejects_incorrect_model_id(self):
        for note in self.notes[:2]:
            note["source"] = {"course_name": "矩阵"}
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:2]):
            _, _, navigation, _ = self.run_agent("查找课程《矩阵》的笔记并打开第一篇", [
                reply(call("search_notes", {"course_name": "矩阵"})),
                reply(call("open_note", {"note_id": "n2"})), reply()])
        self.assertIsNone(navigation)

    def test_compaction_preserves_all_displayed_notes_and_full_identifiers(self):
        notes = [{**self.notes[0], "id": f"note-{index}", "title": f"笔记 {index}"} for index in range(20)]
        notes[-1]["id"] = "n" * 128
        notes[-1]["title"] = "完整标题" * 40
        self.notes.extend(notes)
        store = ConversationStore()
        identifier, _ = store.begin("alice")
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=notes):
            displayed = "\n".join(f"{i}. {note['title']}" for i, note in enumerate(notes, 1))
            with self.app.test_request_context("/"):
                session.update(user_id="alice", username="alice")
                next_offset = _execute("search_notes", {}, "alice")["next_offset"]
            responses = [reply(call("search_notes", {}))]
            if next_offset is not None:
                responses.append(reply(call("search_notes", {"offset": next_offset}, "next-page")))
            responses.append(reply(content=displayed))
            answer, turn, _, _ = self.run_agent("查找笔记", responses)
        self.assertIn("20.", answer)
        store.finish("alice", identifier, turn)
        _, history = store.begin("alice", identifier)
        candidates = _last_note_search(history)
        self.assertEqual(len(candidates["notes"]), 20)
        self.assertEqual(candidates["notes"][-1]["id"], "n" * 128)
        self.assertEqual(candidates["notes"][-1]["title"], notes[-1]["title"])
        _, _, navigation, _ = self.run_agent("打开第20篇", [
            reply(call("open_note", {"note_id": "n" * 128})), reply()], history)
        self.assert_navigation(navigation, "n" * 128)

    def test_search_snapshot_incomplete_after_compaction_cannot_become_unique(self):
        store = ConversationStore()
        identifier, _ = store.begin("alice")
        history = search_history(self.notes[:1])
        result = json.loads(history[-1]["content"])
        result["history_truncated"] = True
        history[-1]["content"] = json.dumps(result)
        store.finish("alice", identifier, [{"role": "user", "content": "查找笔记"}, *history,
                                          {"role": "assistant", "content": "部分结果"}])
        _, compacted = store.begin("alice", identifier)
        _, _, navigation, _ = self.run_agent("打开这篇", [
            reply(call("open_note", {"note_id": "n1"})), reply()], compacted)
        self.assertIsNone(navigation)

    def test_unique_reference_rechecks_revoked_look_account(self):
        from services.tongji_account_service import AccountNotFoundError
        self.notes[0].update(source_type="look", source={"account_id": "revoked"})
        with patch("services.tongji_account_service.get_tongji_account_service") as manager:
            manager.return_value.get_owned_account.side_effect = AccountNotFoundError()
            _, _, navigation, _ = self.run_agent("打开这篇", [
                reply(call("open_note", {"note_id": "n1"})), reply()], search_history(self.notes[:1]))
        self.assertIsNone(navigation)

    def test_open_explicit_id_returns_metadata_without_body(self):
        answer, turn, navigation, _ = self.run_agent("打开笔记 n1", [
            reply(call("open_note", {"note_id": "n1"})), reply()])
        self.assert_navigation(navigation)
        result = json.loads(turn[2]["content"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["title"], "矩阵求逆")
        self.assertNotIn("content", result)
        self.assertNotIn("navigation", result)
        self.assertNotIn("href", result)

    def test_search_and_summary_and_negative_open_never_navigate(self):
        for text in ("搜索笔记 n1", "总结笔记 n1", "不要打开笔记 n1，只总结", "不打开 n1", 
                     "不用帮我打开 n1，只读取正文", "不要跳转到 n1，读一下内容", "do not open n1; summarize it"):
            with self.subTest(text=text):
                answer, _, navigation, _ = self.run_agent(text, [
                    reply(call("open_note", {"note_id": "n1"})), reply(content="已打开")])
                self.assertIsNone(navigation)
                self.assertIn("明确", answer)

    def test_navigation_only_blocks_body_before_execution(self):
        with patch("services.voice_agent_service._execute", wraps=_execute) as execute:
            answer, _, navigation, _ = self.run_agent("打开笔记 n1，不要总结", [
                reply(call("get_note_detail", {"note_id": "n1"})), reply()])
        self.assertIsNone(navigation)
        execute.assert_not_called()
        self.assertIn("正文", answer)

    def test_mixed_open_and_summary_allows_both(self):
        _, turn, navigation, _ = self.run_agent("打开并总结笔记 n1", [
            reply(call("get_note_detail", {"note_id": "n1"}), call("open_note", {"note_id": "n1"}, "call-2")),
            reply()])
        self.assert_navigation(navigation)
        detail = json.loads(turn[2]["content"])
        self.assertEqual(len(detail["content"]), 5000)
        self.assertEqual(detail["next_offset"], "5000")

    def test_negative_summary_does_not_cancel_positive_open(self):
        _, _, navigation, _ = self.run_agent("不要总结，只打开笔记 n1", [
            reply(call("open_note", {"note_id": "n1"})), reply()])
        self.assert_navigation(navigation)

    def test_open_word_inside_quoted_title_is_not_navigation_intent(self):
        for text in ('总结《打开笔记》的笔记 n1', '搜索“打开”的笔记 n1', 'summarize "open" note n1'):
            with self.subTest(text=text):
                _, _, navigation, _ = self.run_agent(text, [
                    reply(call("open_note", {"note_id": "n1"})), reply()])
                self.assertIsNone(navigation)

    def test_unique_search_can_open_in_same_batch(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.notes[0]]):
            _, _, navigation, _ = self.run_agent("打开矩阵求逆的笔记", [
                reply(call("search_notes", {"query": "矩阵求逆"}), call("open_note", {"note_id": "n1"}, "call-2")),
                reply()])
        self.assert_navigation(navigation)

    def test_explicit_course_and_date_disambiguate_structured_candidates(self):
        self.notes[0].update(title="2026-09-23第5-6节", source={
            "course_name": "线性代数 B", "lecture_date": "2026-09-23", "lecture_sequence_label": "第5-6节"})
        self.notes[1].update(title="2026-09-23第5-6节", source={
            "course_name": "线性代数 A", "lecture_date": "2026-09-23", "lecture_sequence_label": "第5-6节"})
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:2]):
            _, _, navigation, _ = self.run_agent("打开 9 月 23 日线性代数 B 的笔记", [
                reply(call("search_notes", {"query": "线性代数", "course_name": "线性代数 B"}),
                      call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assert_navigation(navigation)

    def test_course_date_and_same_turn_ordinal_select_first_matching_note(self):
        self.notes[0]["source_type"] = self.notes[1]["source_type"] = "look"
        permission = patch("services.tongji_account_service.get_tongji_account_service")
        permission.start()
        self.addCleanup(permission.stop)
        self.notes[0].update(title="课堂笔记一", source={
            "course_name": "线性代数B", "lecture_date": "2026-09-23", "account_id": "owned"})
        self.notes[1].update(title="课堂笔记二", source={
            "course_name": "线性代数B", "lecture_date": "2026-09-23", "account_id": "owned"})
        other_course = {"id": "n3", "user_id": "alice", "title": "其他课程笔记", "content": "",
                        "source": {"course_name": "线性代数A", "lecture_date": "2026-09-23"}}
        with patch("services.voice_agent_service.search_notes_by_keyword",
                   return_value=[self.notes[0], self.notes[1], other_course]):
            answer, _, navigation, _ = self.run_agent(
                "帮我找出线性代数B在2026年9月23日的所有课堂笔记。找到后，打开第1篇笔记。", [
                    reply(call("search_notes", {"query": "线性代数B 2026-09-23"}),
                          call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assert_navigation(navigation, "n1")
        self.assertIn("正在打开", answer)

    def test_course_date_ordinal_out_of_range_does_not_open(self):
        for note in self.notes[:2]:
            note["source"] = {"course_name": "线性代数B", "lecture_date": "2026-09-23"}
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:2]):
            answer, _, navigation, _ = self.run_agent(
                "找出线性代数B在2026年9月23日的笔记，打开第3篇。", [
                    reply(call("search_notes", {"query": "线性代数B 2026-09-23"}),
                          call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assertIsNone(navigation)
        self.assertIn("超出候选范围", answer)

    def test_identical_search_arguments_reuse_the_same_search_result(self):
        self.notes[0].update(title="课堂笔记", source={
            "course_name": "线性代数B", "lecture_date": "2026-09-23"})
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.notes[0]]) as search_notes:
            _, _, navigation, _ = self.run_agent(
                "找出线性代数B在2026年9月23日的笔记并打开第一篇。", [
                    reply(call("search_notes", {"query": "线性代数B 2026-09-23"})),
                    reply(call("search_notes", {"query": "线性代数B 2026-09-23"}, "call-2")),
                    reply(call("open_note", {"note_id": "n1"}, "call-3")), reply()])
        self.assert_navigation(navigation, "n1")
        search_notes.assert_called_once()

    def test_diagnostic_logs_include_tool_trace_without_note_content_or_credentials(self):
        private_content = "PRIVATE_NOTE_BODY_DO_NOT_LOG"
        self.notes[0].update(title="PRIVATE_NOTE_TITLE_DO_NOT_LOG", content=private_content,
                             source={"course_name": "线性代数B", "lecture_date": "2026-09-23"})
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.notes[0]]), \
             self.assertLogs("services.voice_agent_service", level="WARNING") as captured:
            self.run_agent("帮我找出线性代数B在2026年9月23日的笔记，打开第1篇。", [
                reply(call("search_notes", {"query": "线性代数B 2026-09-23"}),
                      call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        diagnostics = "\n".join(captured.output)
        self.assertIn('"event": "model_request"', diagnostics)
        self.assertIn('"event": "note_search_results"', diagnostics)
        self.assertIn('"event": "open_authorized"', diagnostics)
        self.assertIn('"event": "request_finished"', diagnostics)
        self.assertNotIn(private_content, diagnostics)
        self.assertNotIn("PRIVATE_NOTE_TITLE_DO_NOT_LOG", diagnostics)
        self.assertNotIn("线性代数B", diagnostics)
        self.assertNotIn('"note_id": "n1"', diagnostics)
        self.assertNotIn('"api_key"', diagnostics)

    def test_explicit_course_date_and_period_open_unique_label_when_date_is_unverified(self):
        self.notes[0]["source_type"] = self.notes[1]["source_type"] = "look"
        permission = patch("services.tongji_account_service.get_tongji_account_service")
        permission.start()
        self.addCleanup(permission.stop)
        self.notes[0].update(title="2026-09-23第5-6节", source={
            "course_id": "course-b", "lecture_id": "lecture-56", "course_name": "线性代数B", "account_id": "owned",
            "lecture_date": "2026-9-4", "lecture_name": "2026-09-23第5-6节", "lecture_sequence_label": "2026-9-4"})
        self.notes[1].update(title="2026-09-23第7-8节", source={
            "course_id": "course-b", "lecture_id": "lecture-78", "course_name": "线性代数B", "account_id": "owned",
            "lecture_date": "2026-9-4", "lecture_name": "2026-09-23第7-8节", "lecture_sequence_label": "2026-9-4"})
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:2]):
            answer, _, navigation, _ = self.run_agent("帮我打开线性代数B在2026年9月23日第5-6节的课堂笔记", [
                reply(call("search_notes", {"query": "线性代数B 2026-09-23 第5-6节"}),
                      call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assert_navigation(navigation)
        self.assertIn("未提供可验证的授课日期", answer)

    def test_metadata_date_conflict_does_not_use_title_date_to_override_it(self):
        self.notes[0].update(title="2026-09-23第5-6节", source={
            "course_name": "线性代数B", "lecture_date": "2026-09-04",
            "lecture_name": "2026-09-23第5-6节", "lecture_sequence_label": "2026-9-4"})
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:1]):
            _, _, navigation, _ = self.run_agent("打开线性代数B在2026年9月23日第5-6节的课堂笔记", [
                reply(call("search_notes", {"query": "线性代数B 2026-09-23 第5-6节"}),
                      call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assertIsNone(navigation)

    def test_old_note_date_is_unverified_but_new_structured_date_can_match_sequence(self):
        old = {"lecture_date": "2026-10-2", "lecture_sequence_label": "2026-10-2"}
        new = {**old, "lecture_date_source": "class_begin"}
        self.assertEqual(_verified_note_lecture_date(old), "")
        self.assertEqual(_verified_note_lecture_date(new), "2026-10-2")

    def test_search_uses_fresh_owned_lecture_date_over_stale_note_sequence(self):
        stale = {"id": "n1", "user_id": "alice", "title": "2026-09-23第5-6节", "content": "",
                 "source": {"account_id": "owned", "course_id": "course-b", "lecture_id": "lecture-56",
                            "course_name": "线性代数B", "lecture_date": "2026-9-4",
                            "lecture_sequence_label": "2026-9-4"}}
        cache = SimpleNamespace(
            get_courses_state=lambda user, account: {"courses": [{"id": "course-b"}], "cache": {"stale": False}},
            get_lectures_state=lambda user, account, course: {"lectures": [{
                "id": "lecture-56", "date": "2026-09-23", "date_source": "class_begin"}],
                "cache": {"stale": False}},
        )
        accounts = SimpleNamespace(get_owned_account=lambda user, account: {"id": "owned"})
        with self.app.test_request_context("/"):
            session.update(user_id="alice", username="alice")
            with patch("services.voice_agent_service.search_notes_by_keyword", side_effect=[[], [stale]]), \
                 patch("services.voice_agent_service.get_tongji_account_service", return_value=accounts), \
                 patch("services.look_cache_service.get_look_cache_service", return_value=cache):
                keyword_result = _execute("search_notes", {"query": "线性代数B 2026-09-23"}, "alice")
                result = _execute("search_notes", {"course_name": "线性代数B"}, "alice")
        self.assertEqual(keyword_result["total"], 0)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["notes"][0]["lecture_date"], "2026-09-23")

    def test_latest_search_supersedes_empty_first_search_and_server_selects_ordinal(self):
        permission = patch("services.tongji_account_service.get_tongji_account_service")
        permission.start()
        self.addCleanup(permission.stop)
        for note in self.notes[:2]:
            note.update(source_type="look", source={"course_name": "线性代数B", "lecture_date": "2026-09-23", "account_id": "owned",
                                "lecture_date_source": "class_begin"})
        with patch("services.voice_agent_service.search_notes_by_keyword",
                   side_effect=[[], self.notes[:2]]):
            answer, _, navigation, provider = self.run_agent(
                "找出线性代数B在2026年9月23日的所有课堂笔记，打开第1篇。", [
                    reply(call("search_notes", {"query": "线性代数B 2026年9月23日"})),
                    reply(call("list_folders", {})), reply(call("list_folders", {})),
                    reply(call("search_notes", {"course_name": "线性代数B"})),
                    reply(call("open_note", {"note_id": "n1"}))])
        self.assert_navigation(navigation, "n1")
        self.assertIn("正在打开", answer)
        self.assertEqual(provider.call_count, 5)

    def test_last_round_no_matching_result_finishes_with_not_found(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=[]):
            answer, _, navigation, provider = self.run_agent(
                "找出线性代数B在2026年9月23日的笔记并打开第1篇。", [
                    reply(call("search_notes", {"query": "线性代数B 2026-09-23"})),
                    reply(call("list_folders", {})), reply(call("list_folders", {})),
                    reply(call("list_folders", {})), reply(call("open_note", {"note_id": "n1"}))])
        self.assertIsNone(navigation)
        self.assertIn("未找到符合指定课程和日期", answer)
        self.assertEqual(provider.call_count, 5)

    def test_corresponding_note_references_last_successfully_opened_id(self):
        _, _, navigation, _ = self.run_agent("帮我打开对应的课堂笔记", [
            reply(call("open_note", {"note_id": "n1"})), reply()], opened_history("n1"))
        self.assert_navigation(navigation)

    def test_corresponding_note_reference_still_rechecks_ownership(self):
        self.notes[0]["user_id"] = "bob"
        answer, _, navigation, _ = self.run_agent("帮我打开对应的课堂笔记", [
            reply(call("open_note", {"note_id": "n1"})), reply()], opened_history("n1"))
        self.assertIsNone(navigation)
        self.assertIn("不存在或无权", answer)

    def test_course_date_conditions_reject_duplicate_or_missing_matches(self):
        for candidates, expected in ((2, "多个"), (0, "未找到")):
            with self.subTest(candidates=candidates):
                self.notes[0].update(title="2026-09-23第5-6节", source={
                    "course_name": "线性代数 B", "lecture_date": "2026-09-23"})
                self.notes[1].update(title="2026-09-23第7-8节", source={
                    "course_name": "线性代数 B", "lecture_date": "2026-09-23"})
                with patch("services.voice_agent_service.search_notes_by_keyword",
                           return_value=self.notes[:candidates]):
                    answer, _, navigation, _ = self.run_agent("打开 9 月 23 日线性代数 B 的笔记", [
                        reply(call("search_notes", {"query": "线性代数", "course_name": "线性代数 B"}),
                              call("open_note", {"note_id": "n1"}, "call-2")), reply()])
                self.assertIsNone(navigation)
                self.assertIn(expected, answer)

    def test_date_condition_cannot_match_different_course(self):
        self.notes[0].update(title="2026-09-23第5-6节", source={
            "course_name": "线性代数 A", "lecture_date": "2026-09-23"})
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:1]):
            answer, _, navigation, _ = self.run_agent("打开 9 月 23 日线性代数 B 的笔记", [
                reply(call("search_notes", {"query": "线性代数", "course_name": "线性代数"}),
                      call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assertIsNone(navigation)
        self.assertIn("未找到", answer)

    def test_multiple_candidates_cannot_be_chosen_by_model_or_narrowed(self):
        for narrow in (False, True):
            with self.subTest(narrow=narrow), patch("services.voice_agent_service.search_notes_by_keyword",
                    side_effect=[self.notes[:2], [self.notes[0]]] if narrow else [self.notes[:2]]):
                responses = [reply(call("search_notes", {"query": "矩阵"}))]
                if narrow:
                    responses.append(reply(call("search_notes", {"query": "矩阵求逆"}, "call-2")))
                responses.extend([reply(call("open_note", {"note_id": "n1"}, "call-3")), reply()])
                answer, _, navigation, _ = self.run_agent("打开矩阵的笔记", responses)
                self.assertIsNone(navigation)
                self.assertIn("候选", answer)

    def test_same_batch_ambiguity_does_not_read_or_open(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:2]), \
             patch("services.voice_agent_service._execute", wraps=_execute) as execute:
            answer, _, navigation, _ = self.run_agent("打开矩阵的笔记", [
                reply(call("search_notes", {"query": "矩阵"}), call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assertIsNone(navigation)
        self.assertEqual([item.args[0] for item in execute.call_args_list], ["search_notes"])
        self.assertIn("候选", answer)

    def test_explicit_title_selects_one_candidate_but_duplicate_titles_do_not(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:2]):
            _, _, navigation, _ = self.run_agent("打开标题为矩阵求逆的笔记", [
                reply(call("search_notes", {"query": "矩阵"}), call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assert_navigation(navigation)
        duplicates = [{**self.notes[0]}, {**self.notes[1], "title": "矩阵求逆"}]
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=duplicates):
            _, _, navigation, _ = self.run_agent("打开标题为矩阵求逆的笔记", [
                reply(call("search_notes", {"query": "矩阵求逆"}), call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assertIsNone(navigation)

    def test_history_first_item_is_selection_not_permission(self):
        history = search_history(self.notes[:2])
        _, _, navigation, _ = self.run_agent("打开刚才搜索的第一条", [
            reply(call("open_note", {"note_id": "n1"})), reply()], history)
        self.assert_navigation(navigation)
        self.notes[0]["user_id"] = "bob"
        answer, _, navigation, _ = self.run_agent("打开刚才搜索的第一条", [
            reply(call("open_note", {"note_id": "n1"})), reply(content="成功")], history)
        self.assertIsNone(navigation)
        self.assertIn("不存在或无权", answer)

    def test_history_ordinal_must_match_and_ambiguous_reference_is_rejected(self):
        for text, identifier in (("打开第一条", "n2"), ("打开刚才那篇", "n1"), ("打开第十一条", "n1")):
            with self.subTest(text=text):
                _, _, navigation, _ = self.run_agent(text, [
                    reply(call("open_note", {"note_id": identifier})), reply()], search_history(self.notes[:2], 20))
                self.assertIsNone(navigation)

    def test_open_missing_foreign_deleted_or_free_url_never_navigates(self):
        for identifier in ("missing", "foreign", "deleted", "https://evil.invalid", "../n1"):
            with self.subTest(identifier=identifier):
                answer, _, navigation, _ = self.run_agent(f"打开笔记 {identifier}", [
                    reply(call("open_note", {"note_id": identifier})), reply(content="成功")])
                self.assertIsNone(navigation)
                self.assertNotIn("成功", answer)
        with self.assertRaises(AgentError):
            _validate("open_note", {"note_id": "n1", "href": "https://evil.invalid"})

    def test_unselected_id_cannot_open_without_search(self):
        _, _, navigation, _ = self.run_agent("打开我的笔记", [
            reply(call("open_note", {"note_id": "n1"})), reply()])
        self.assertIsNone(navigation)

    def test_content_query_does_not_navigate_and_preserves_long_answer(self):
        _, _, navigation, _ = self.run_agent("总结笔记 n1", [
            reply(call("get_note_detail", {"note_id": "n1"})), reply()])
        self.assertIsNone(navigation)
        answer, _, navigation, _ = self.run_agent("读取笔记 n1", [
            reply(call("get_note_detail", {"note_id": "n1"})), reply(content="a" * 5000)])
        self.assertEqual(answer, "a" * 5000)
        self.assertIsNone(navigation)

    def test_failed_turn_does_not_publish_earlier_open(self):
        _, _, navigation, _ = self.run_agent("打开并总结笔记 n1", [
            reply(call("open_note", {"note_id": "n1"}), call("get_note_detail", {"note_id": "missing"}, "call-2")), reply()])
        self.assertIsNone(navigation)

    def test_model_cannot_invent_first_search_condition(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.notes[0]]):
            _, _, navigation, _ = self.run_agent("打开矩阵的笔记", [
                reply(call("search_notes", {"query": "矩阵求逆"}), call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assertIsNone(navigation)

    def test_title_selection_cannot_bypass_ungrounded_first_search(self):
        self.notes[0]["title"] = "矩阵"
        self.notes[1]["title"] = "矩阵"
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.notes[0]]):
            _, _, navigation, _ = self.run_agent("打开标题为矩阵的笔记", [
                reply(call("search_notes", {"query": "求逆"}), call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assertIsNone(navigation)

    def test_title_words_do_not_grant_navigation_or_body_permission(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.notes[0]]):
            _, _, navigation, _ = self.run_agent("搜索标题包含打开的笔记", [
                reply(call("search_notes", {"query": "打开"}), call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assertIsNone(navigation)
        with patch("services.voice_agent_service._execute", wraps=_execute) as execute:
            self.run_agent("打开标题为课程内容的笔记 n1", [
                reply(call("get_note_detail", {"note_id": "n1"})), reply()])
        execute.assert_not_called()

    def test_quoted_title_ordinal_is_not_history_selection(self):
        self.notes[1]["title"] = "第一条"
        history = search_history(self.notes[:2])
        _, _, navigation, _ = self.run_agent("打开标题为《第一条》的笔记", [
            reply(call("open_note", {"note_id": "n2"})), reply()], history)
        self.assert_navigation(navigation, "n2")
        _, _, navigation, _ = self.run_agent("打开标题为《第一条》的笔记", [
            reply(call("open_note", {"note_id": "n1"})), reply()], history)
        self.assertIsNone(navigation)

    def test_unfiltered_unique_list_does_not_authorize_open(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.notes[0]]):
            _, _, navigation, _ = self.run_agent("打开我的笔记", [
                reply(call("search_notes", {}), call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assertIsNone(navigation)

    def test_pure_open_success_uses_short_server_description_not_model_body(self):
        answer, _, navigation, _ = self.run_agent("打开笔记 n1", [
            reply(call("open_note", {"note_id": "n1"})), reply(content="伪造正文" * 1000)])
        self.assert_navigation(navigation)
        self.assertNotIn("伪造正文", answer)
        self.assertLess(len(answer), 200)

    def test_failed_open_preserves_authorized_search_for_next_selection(self):
        conversations = ConversationStore()
        identifier, _ = conversations.begin("alice")
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:2]):
            answer, turn, navigation, _ = self.run_agent("打开矩阵的笔记", [
                reply(call("search_notes", {"query": "矩阵"}), call("open_note", {"note_id": "n1"}, "call-2")), reply()])
        self.assertIsNone(navigation)
        self.assertIsNotNone(turn)
        conversations.finish("alice", identifier, turn)
        _, history = conversations.begin("alice", identifier)
        _, _, navigation, _ = self.run_agent("打开第一条", [
            reply(call("open_note", {"note_id": "n1"})), reply()], history)
        self.assert_navigation(navigation)
        conversations.finish("alice", identifier)

    def test_history_ordinal_uses_first_search_not_model_narrowed_results(self):
        history = [{"role": "user", "content": "找矩阵笔记"},
                   *search_history(self.notes[:2]), *search_history([self.notes[1]])]
        _, _, navigation, _ = self.run_agent("打开刚才找到的第一条", [
            reply(call("open_note", {"note_id": "n1"})), reply()], history)
        self.assert_navigation(navigation)

    def test_missing_open_result_cannot_be_reported_as_opened(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=[]):
            answer, _, navigation, _ = self.run_agent("打开不存在的笔记", [
                reply(call("search_notes", {"query": "不存在"})), reply(content="已打开")])
        self.assertIsNone(navigation)
        self.assertIn("未找到", answer)
        self.assertNotIn("已打开", answer)

    def test_two_open_targets_do_not_use_last_success(self):
        _, _, navigation, _ = self.run_agent("打开笔记 n1 和 n2", [
            reply(call("open_note", {"note_id": "n1"}), call("open_note", {"note_id": "n2"}, "call-2")), reply()])
        self.assertIsNone(navigation)

    def test_out_of_range_ordinal_cannot_be_replaced_by_new_unique_search(self):
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.notes[0]]):
            _, _, navigation, _ = self.run_agent("打开第十一条", [
                reply(call("search_notes", {}), call("open_note", {"note_id": "n1"}, "call-2")), reply()],
                search_history(self.notes[:2], 20))
        self.assertIsNone(navigation)

    def test_url_embedded_id_is_not_explicit_selection(self):
        _, _, navigation, _ = self.run_agent("打开 https://evil.invalid/n1", [
            reply(call("open_note", {"note_id": "n1"})), reply()])
        self.assertIsNone(navigation)

    def test_open_english_and_negative_content(self):
        _, _, navigation, _ = self.run_agent("open note n1, do not summarize", [
            reply(call("open_note", {"note_id": "n1"})), reply()])
        self.assert_navigation(navigation)
        with patch("services.voice_agent_service._execute", wraps=_execute) as execute:
            _, _, navigation, _ = self.run_agent("open note n1, do not summarize", [
                reply(call("get_note_detail", {"note_id": "n1"})), reply()])
        self.assertIsNone(navigation)
        execute.assert_not_called()

    def test_query_returns_navigation_once_and_history_never_replays_it(self):
        from routes.voice_agent_routes import voice_agent_bp
        self.app.register_blueprint(voice_agent_bp)
        conversations = ConversationStore()
        client = self.app.test_client()
        with client.session_transaction() as current:
            current.update(user_id="alice", username="alice")
        with patch("routes.voice_agent_routes.conversation_store", conversations), \
             patch("routes.voice_agent_routes.action_store.list_conversation", return_value=[]), \
             patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", side_effect=[
                 reply(call("open_note", {"note_id": "n1"})), reply(), reply(content="没有导航"),
                 reply(call("get_assistant_help", {"topic": "acknowledgement"})), reply(content="不客气")]):
            first = client.post("/api/voice-agent/query", json={"text": "打开笔记 n1"}).get_json()["data"]
            self.assert_navigation(first["navigation"])
            identifier = first["conversation_id"]
            snapshot = client.get(f"/api/voice-agent/conversations/{identifier}").get_json()["data"]
            self.assertNotIn("navigation", json.dumps(snapshot))
            second = client.post("/api/voice-agent/query", json={"text": "谢谢", "conversation_id": identifier}).get_json()["data"]
            self.assertIsNone(second["navigation"])
            _, history = conversations.begin("alice", identifier)
            self.assertNotIn("navigation", json.dumps(history))
            conversations.finish("alice", identifier)

    def test_resource_redirect_rechecks_current_ownership(self):
        from routes.voice_agent_routes import voice_agent_bp
        self.app.register_blueprint(voice_agent_bp)
        client = self.app.test_client()
        with client.session_transaction() as current:
            current.update(user_id="alice", username="alice")
        with patch("routes.voice_agent_routes.read_notes", side_effect=lambda: self.notes):
            response = client.get("/api/voice-agent/resources/note/n1")
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], "/notes/n1")
            self.notes[0]["user_id"] = "bob"
            self.assertEqual(client.get("/api/voice-agent/resources/note/n1").status_code, 404)


if __name__ == "__main__":
    unittest.main()
