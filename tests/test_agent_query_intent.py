"""Query intent regressions with synthetic resources and no external services."""

import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, g, session

from services.tongji_account_service import AccountNotFoundError
from services.voice_agent_service import (AgentError, _execute, _last_note_search, _selected_note,
                                         _validate, run_voice_agent)
from tests.test_voice_agent import FakeClient, reply, tool


NOW = datetime.fromisoformat("2026-10-24T12:00:00+08:00")


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


class QueryAccounts:
    def __init__(self, lectures):
        self.lectures = lectures
        self.courses = [{"id": "linear", "name": "线性代数", "teacher": "教师甲", "semester": "2026秋"}]

    def get_active_account(self, user):
        self.get_owned_account(user, "owned")
        return {"id": "owned"}

    def get_owned_account(self, user, account):
        if user != "alice" or account != "owned":
            raise AccountNotFoundError()
        return {"id": account}

    def get_courses(self, user, account):
        self.get_owned_account(user, account)
        return self.courses

    def call(self, user, account, operation):
        self.get_owned_account(user, account)
        return operation(SimpleNamespace(get_lectures=lambda course: self.lectures))


def lesson(identifier, date, start, title=None):
    return {"id": identifier, "title": title or identifier, "date": date,
            "start_time": start, "end_time": "18:00:00", "replay_status": "AVAILABLE"}


class AgentQueryIntentTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "query-intent-test"
        self.lectures = [lesson("future", "2099-10-25", "08:00:00"),
                         lesson("older", "2026-10-10", "08:00:00"),
                         lesson("same-day-early", "2026-10-23", "08:00:00"),
                         lesson("target", "2026-10-23", "14:00:00", "矩阵的秩")]
        self.accounts = QueryAccounts(self.lectures)
        self.notes = []
        for item in (
            patch("services.voice_agent_service.get_tongji_account_service", return_value=self.accounts),
            patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                base_url="https://example.invalid", api_key="mock", model="mock")),
            patch("services.voice_agent_service.read_notes", side_effect=lambda: self.notes),
            patch("services.search_service.read_notes", side_effect=lambda: self.notes),
            patch("services.voice_agent_service._verified_lecture_dates", return_value={}),
            patch("services.voice_agent_service._agent_diag"),
            patch("services.voice_agent_service.datetime", FrozenDateTime),
        ):
            item.start()
            self.addCleanup(item.stop)

    def execute(self, name, args, *, user="alice"):
        with self.app.test_request_context("/"):
            session.update(user_id=user, username=user)
            return _execute(name, args, user, reference_time=NOW)

    def ask(self, text, calls, answer, *, history=None):
        client = FakeClient([reply([tool(name, args, f"call-{i}") for i, (name, args) in enumerate(calls)]),
                             reply(content=answer)])
        with self.app.test_request_context("/"):
            session.update(user_id="alice", username="alice")
            actual, turn = run_voice_agent(text, "alice", client, history=history, return_turn=True)
            self.assertIsNone(g.agent_navigation)
        return actual, turn

    def lecture_query(self, **args):
        return self.execute("list_lectures", {"course_id": "linear", **args})

    def test_latest_single_answer_respects_context_and_no_table(self):
        expected = "最近已上过的是 2026 年 10 月 23 日 14:00 的《矩阵的秩》。"
        answer, turn = self.ask("最新的一次课次是哪次？不要给我一张表。",
                                [("list_lectures", {"course_id": "linear", "time_scope": "past", "limit": 1})],
                                expected, history=[{"role": "user", "content": "这门课只看已经上过的课次。"},
                                                   {"role": "assistant", "content": "好的，按已经开始的课次查询。"}])
        self.assertEqual(answer, expected)
        self.assertNotIn("|", answer)
        result = next(json.loads(m["content"]) for m in turn if m["role"] == "tool")
        self.assertEqual([row["id"] for row in result["lectures"]], ["target"])

    def test_all_lectures_allows_complete_table_and_preserves_model_answer(self):
        expected = "|课次|\n|---|\n|future|\n|older|\n|same-day-early|\n|矩阵的秩|"
        answer, _ = self.ask("列出这门课的全部课次。",
                             [("list_lectures", {"course_id": "linear", "time_scope": "all"})], expected)
        self.assertEqual(answer, expected)
        self.assertEqual([x["id"] for x in self.lecture_query(time_scope="all")["lectures"]],
                         [x["id"] for x in self.lectures])

    def test_recent_two_uses_actual_dates_and_same_day_start_times(self):
        result = self.lecture_query(time_scope="past", limit=2)
        self.assertEqual([x["id"] for x in result["lectures"]], ["target", "same-day-early"])
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["matched_total"], 3)
        self.assertEqual(result["selection_total"], 2)
        answer, _ = self.ask("最近两次课是什么时候？",
                             [("list_lectures", {"course_id": "linear", "time_scope": "past", "limit": 2})],
                             "最近两次分别是 10 月 23 日 14:00 和 08:00。")
        self.assertEqual(answer, "最近两次分别是 10 月 23 日 14:00 和 08:00。")

    def test_negative_next_does_not_override_full_list(self):
        expected = "全部课次包括未来课、10 月 10 日课和 10 月 23 日的两次课。"
        answer, _ = self.ask("不要下一次，列出所有课次。",
                             [("list_lectures", {"course_id": "linear", "time_scope": "all"})], expected)
        self.assertEqual(answer, expected)

    def test_upcoming_scope_is_ascending_and_excludes_exact_now(self):
        self.lectures[:] = [lesson("later", "2026-10-25", "09:00:00"),
                            lesson("exact", "2026-10-24", "12:00:00"),
                            lesson("next", "2026-10-24", "12:01:00")]
        self.assertEqual([x["id"] for x in self.lecture_query(time_scope="upcoming", limit=2)["lectures"]],
                         ["next", "later"])
        self.assertEqual(self.lecture_query(time_scope="past", limit=1)["lectures"][0]["id"], "exact")

    def test_explicit_date_range_and_order_filter_before_limit(self):
        result = self.lecture_query(date_from="2026-10-23", date_to="2026-10-23", order="asc", limit=1)
        self.assertEqual([x["id"] for x in result["lectures"]], ["same-day-early"])
        self.assertEqual(result["matched_total"], 2)

    def test_date_range_time_summary_uses_the_same_candidate_scope(self):
        result = self.lecture_query(date_from="2026-10-10", date_to="2026-10-10")
        temporal = result["temporal_queries"]
        self.assertEqual([x["id"] for x in result["lectures"]], ["older"])
        self.assertEqual(temporal["most_recent_past"]["id"], "older")
        self.assertEqual(temporal["last_scheduled"]["id"], "older")
        self.assertIsNone(temporal["next_upcoming"])

    def test_exact_start_time_range_normalizes_shanghai_and_utc(self):
        for bounds in (
            {"starts_from": "2026-10-23T13:30:00", "starts_to": "2026-10-23T15:00:00"},
            {"starts_from": "2026-10-23T06:00:00Z", "starts_to": "2026-10-23T06:00:00+00:00"},
        ):
            with self.subTest(bounds=bounds):
                _validate("list_lectures", {"course_id": "linear", **bounds})
                result = self.lecture_query(**bounds)
                self.assertEqual([x["id"] for x in result["lectures"]], ["target"])
                self.assertEqual(result["total"], 1)
                self.assertEqual(result["temporal_queries"]["most_recent_past"]["id"], "target")
                self.assertEqual(result["temporal_queries"]["last_scheduled"]["id"], "target")

    def test_invalid_and_reverse_start_time_ranges_are_rejected(self):
        for bounds in (
            {"starts_from": "2026-10-23 14:00:00"},
            {"starts_to": "2026-10-23"},
            {"starts_from": "2026-02-30T14:00:00"},
            {"starts_to": "2026-10-23T25:00:00"},
            {"starts_from": "2026-10-23T16:00:00+08:00", "starts_to": "2026-10-23T06:00:00Z"},
        ):
            with self.subTest(bounds=bounds), self.assertRaises(AgentError):
                _validate("list_lectures", {"course_id": "linear", **bounds})

    def test_out_of_range_missing_time_does_not_make_date_range_incomplete(self):
        self.lectures.append(lesson("outside-unknown-time", "2026-10-10", ""))
        args = {"date_from": "2026-10-23", "date_to": "2026-10-23", "time_scope": "past", "limit": 1}
        temporal = self.lecture_query(**args)["temporal_queries"]
        self.assertTrue(temporal["complete"])
        self.assertEqual(temporal["untimed_lecture_count"], 0)
        self.lectures.append(lesson("unknown-date", "", ""))
        temporal = self.lecture_query(**args)["temporal_queries"]
        self.assertFalse(temporal["complete"])
        self.assertEqual(temporal["untimed_lecture_count"], 1)

    def test_explicit_lecture_id_selects_original_resource(self):
        result = self.lecture_query(lecture_id="older")
        self.assertEqual([x["id"] for x in result["lectures"]], ["older"])
        self.assertEqual(result["total"], 1)

    def test_partial_time_metadata_is_explicit(self):
        self.lectures.append(lesson("unknown", "", ""))
        temporal = self.lecture_query(time_scope="past", limit=1)["temporal_queries"]
        self.assertEqual(temporal["untimed_lecture_count"], 1)
        self.assertFalse(temporal["complete"])
        answer, _ = self.ask("最近一次课是什么时候？",
                             [("list_lectures", {"course_id": "linear", "time_scope": "past", "limit": 1})],
                             "全部课次中最新的是 10 月 23 日。")
        self.assertRegex(answer, "无法|缺少|已知|不完整|不能确定")
        self.assertNotIn("全部课次中最新的是", answer)

    def test_ambiguous_latest_with_known_course_can_clarify_without_resource_access(self):
        client = FakeClient([
            reply([tool("get_assistant_help", {"topic": "clarify_lecture_time"}, "clarify")]),
            reply(content="你指最近已上过的一次，还是排期最晚的一次？"),
        ])
        history = [{"role": "user", "content": "我在查看线性代数课程。"},
                   {"role": "assistant", "content": "好的，当前讨论线性代数。"}]
        with self.app.test_request_context("/"), patch(
                "services.voice_agent_service.get_tongji_account_service", return_value=self.accounts) as manager:
            session.update(user_id="alice", username="alice")
            answer, turn = run_voice_agent("最新的一次课次是哪次？", "alice", client,
                                           history=history, return_turn=True)
        manager.assert_not_called()
        tools = [call["function"]["name"] for message in turn for call in message.get("tool_calls", [])]
        self.assertEqual(tools, ["get_assistant_help"])
        self.assertRegex(answer, "已.*(?:上|开始)|排期|未来")

    def test_latest_target_beyond_previous_fifty_row_limit(self):
        start = NOW - timedelta(days=70)
        self.lectures[:] = [lesson(f"lecture-{i}", (start + timedelta(days=i)).date().isoformat(), "08:00:00")
                            for i in range(60)]
        result = self.lecture_query(time_scope="past", limit=1)
        self.assertEqual([x["id"] for x in result["lectures"]], ["lecture-59"])
        self.assertLess(len(json.dumps(result, ensure_ascii=False)), 8000)

    def test_all_lecture_pages_cover_selected_set_without_duplicates(self):
        self.lectures[:] = [lesson(f"lecture-{i}", "2026-10-23", "08:00:00") for i in range(110)]
        seen, offset = [], 0
        while True:
            result = self.lecture_query(time_scope="all", offset=offset)
            self.assertEqual(result["total"], 110)
            seen.extend(item["id"] for item in result["lectures"])
            if result.get("next_offset") is None:
                break
            self.assertGreater(result["next_offset"], offset)
            offset = result["next_offset"]
            self.assertLessEqual(offset, 110)
        self.assertEqual(seen, [x["id"] for x in self.lectures])

    def test_course_search_preserves_natural_language_or_table(self):
        for expected in ("找到《线性代数》，教师甲授课。", "|课程|教师|\n|---|---|\n|线性代数|教师甲|"):
            with self.subTest(expected=expected):
                answer, _ = self.ask("帮我查找线性代数课程。", [("search_courses", {"query": "线性代数"})], expected)
                self.assertEqual(answer, expected)

    def test_course_limit_and_offset_select_from_full_matches(self):
        self.accounts.courses[:] = [{"id": f"c{i}", "name": f"课程{i}"} for i in range(110)]
        first = self.execute("search_courses", {"query": "课程", "limit": 3})
        second = self.execute("search_courses", {"query": "课程", "limit": 3, "offset": 2})
        self.assertEqual(first["total"], 110)
        self.assertEqual(first["selection_total"], 3)
        self.assertEqual([x["id"] for x in second["courses"]], ["c2"])

    def populate_notes(self):
        self.notes[:] = [{"id": f"note-{i}", "user_id": "alice", "source_type": "manual",
                          "title": "矩阵" if i == 0 else f"笔记{i}", "content": "矩阵内容",
                          "updated_at": f"2026-10-{i + 1:02d}T09:00:00", "created_at": "2026-01-01T09:00:00"}
                         for i in range(25)]
        self.notes.extend([{**self.notes[-1], "id": "foreign", "user_id": "bob", "updated_at": "2099-01-01"},
                           {**self.notes[-1], "id": "deleted", "note_state": "deleted", "updated_at": "2099-01-02"}])

    def test_latest_note_beyond_previous_twenty_results_only_returns_title(self):
        self.populate_notes()
        result = self.execute("search_notes", {"query": "矩阵", "sort_by": "updated_at", "limit": 1})
        self.assertEqual([x["id"] for x in result["notes"]], ["note-24"])
        self.assertEqual(result["total"], 25)
        self.assertEqual(result["matched_total"], 25)
        self.assertEqual(result["selection_total"], 1)
        answer, _ = self.ask("查找最新的一篇笔记，只要标题。",
                             [("search_notes", {"sort_by": "updated_at", "limit": 1})], "笔记24")
        self.assertEqual(answer, "笔记24")

    def test_global_note_search_rejects_history_course_filter_then_recovers(self):
        from services.search_service import search_notes_by_keyword

        self.populate_notes()
        client = FakeClient([
            reply([tool("search_notes", {"query": "线性代数", "sort_by": "updated_at", "limit": 1,
                                         "view": "titles"}, "bad-filter")]),
            reply([tool("search_notes", {"sort_by": "updated_at", "limit": 1,
                                         "view": "titles"}, "corrected")]),
            reply(content="笔记24"),
        ])
        history = [{"role": "user", "content": "帮我查找线性代数课程。"},
                   {"role": "assistant", "content": "已找到线性代数课程。"}]
        with self.app.test_request_context("/"), patch(
                "services.voice_agent_service.search_notes_by_keyword", wraps=search_notes_by_keyword) as search:
            session.update(user_id="alice", username="alice")
            answer, turn = run_voice_agent("查找最新的一篇笔记，只要标题。", "alice", client,
                                           history=history, return_turn=True)
            self.assertIsNone(g.agent_navigation)
        search.assert_called_once_with("")
        self.assertEqual(answer, "笔记24")
        results = [json.loads(message["content"]) for message in turn if message["role"] == "tool"]
        self.assertFalse(results[0]["ok"])
        self.assertTrue(results[1]["ok"])
        self.assertEqual(results[1]["notes"], [{"id": "note-24", "title": "笔记24"}])

    def test_explicit_course_reference_allows_history_course_note_filter(self):
        self.populate_notes()
        client = FakeClient([
            reply([tool("search_notes", {"query": "线性代数"}, "course-search")]),
            reply(content="找到这门课的笔记。"),
        ])
        history = [{"role": "user", "content": "我在查看线性代数课程。"},
                   {"role": "assistant", "content": "好的，当前讨论线性代数。"}]
        with self.app.test_request_context("/"), patch(
                "services.voice_agent_service.search_notes_by_keyword", return_value=self.notes[:1]) as search:
            session.update(user_id="alice", username="alice")
            _, turn = run_voice_agent("查找这门课的笔记。", "alice", client,
                                      history=history, return_turn=True)
            self.assertIsNone(g.agent_navigation)
        search.assert_called_once_with("线性代数")
        result = next(json.loads(message["content"]) for message in turn if message["role"] == "tool")
        self.assertTrue(result["ok"])

    def test_note_titles_view_is_minimal_after_global_update_sort(self):
        self.populate_notes()
        result = self.execute("search_notes", {"query": "矩阵", "sort_by": "updated_at",
                                               "limit": 1, "view": "titles"})
        self.assertEqual(result["notes"], [{"id": "note-24", "title": "笔记24"}])
        self.assertEqual(result["total"], 25)
        self.assertEqual(result["selection_total"], 1)

    def test_note_relevance_and_update_sort_have_distinct_results(self):
        self.populate_notes()
        relevant = self.execute("search_notes", {"query": "矩阵", "sort_by": "relevance", "limit": 1})
        recent = self.execute("search_notes", {"query": "矩阵", "sort_by": "updated_at", "limit": 2})
        self.assertEqual(relevant["notes"][0]["id"], "note-0")
        self.assertEqual([x["id"] for x in recent["notes"]], ["note-24", "note-23"])

    def test_note_update_date_filter_precedes_limit(self):
        self.populate_notes()
        result = self.execute("search_notes", {"sort_by": "updated_at", "date_from": "2026-10-20",
                                               "date_to": "2026-10-22", "limit": 2})
        self.assertEqual([x["id"] for x in result["notes"]], ["note-21", "note-20"])
        self.assertEqual(result["matched_total"], 3)

    def test_limited_note_search_does_not_manufacture_unique_navigation(self):
        self.populate_notes()
        result = self.execute("search_notes", {"sort_by": "updated_at", "limit": 1})
        self.assertTrue(result["truncated"])
        self.assertIsNone(_selected_note("打开它", {"ok": True, "query_grounded": True, **result},
                                         allow_ordinal=True))

    def navigate_filtered_notes(self, text):
        self.notes[:] = [{"id": "dated-one", "user_id": "alice", "title": "矩阵甲", "content": "矩阵",
                         "updated_at": "2026-10-23T09:00:00"},
                        {"id": "dated-two", "user_id": "alice", "title": "矩阵乙", "content": "矩阵",
                         "updated_at": "2026-10-22T09:00:00"}]
        client = FakeClient([
            reply([tool("search_notes", {"query": "矩阵", "date_from": "2026-10-23",
                                         "date_to": "2026-10-23"}, "search")]),
            reply([tool("open_note", {"note_id": "dated-one"}, "open")]),
            reply(content="已定位笔记。"),
        ])
        with self.app.test_request_context("/"):
            session.update(user_id="alice", username="alice")
            answer, turn = run_voice_agent(text, "alice", client, return_turn=True)
            return answer, turn, g.agent_navigation

    def test_model_invented_date_filter_cannot_manufacture_unique_navigation(self):
        _, turn, navigation = self.navigate_filtered_notes("查找标题包含“矩阵”的笔记并打开。")
        result = next(json.loads(m["content"]) for m in turn if m["role"] == "tool")
        self.assertEqual(result["total"], 1)
        self.assertFalse(result["query_grounded"])
        self.assertIsNone(navigation)

    def test_transport_and_sort_controls_do_not_authorize_targetless_navigation(self):
        self.notes[:] = [{"id": "only-note", "user_id": "alice", "title": "矩阵甲", "content": "矩阵",
                         "updated_at": "2026-10-23T09:00:00"}]
        for controls in ({"sort_by": "updated_at"}, {"limit": 1}, {"offset": 0}):
            with self.subTest(controls=controls), self.app.test_request_context("/"):
                session.update(user_id="alice", username="alice")
                client = FakeClient([
                    reply([tool("search_notes", controls, "search")]),
                    reply([tool("open_note", {"note_id": "only-note"}, "open")]),
                    reply(content="已定位笔记。"),
                ])
                _, turn = run_voice_agent("打开笔记。", "alice", client, return_turn=True)
                result = next(json.loads(m["content"]) for m in turn if m["role"] == "tool")
                self.assertFalse(result["query_grounded"])
                self.assertIsNone(g.agent_navigation)

    def test_user_explicit_update_date_allows_unique_navigation(self):
        _, turn, navigation = self.navigate_filtered_notes(
            "查找标题包含“矩阵”、更新时间为2026-10-23的笔记，并打开唯一结果。")
        result = next(json.loads(m["content"]) for m in turn if m["role"] == "tool")
        self.assertEqual(result["total"], 1)
        self.assertTrue(result["query_grounded"])
        self.assertEqual(navigation["note_id"], "dated-one")

    def test_all_note_pages_cover_full_matching_set_and_history(self):
        self.notes[:] = [{"id": f"n{i}", "user_id": "alice", "title": f"矩阵笔记{i}",
                         "content": "课程内容", "updated_at": f"2026-10-23T08:{i // 60:02}:{i % 60:02}"}
                        for i in range(100)]
        offset, seen, turn = 0, [], [{"role": "user", "content": "查找全部矩阵笔记"}]
        while True:
            args = {"query": "矩阵", "sort_by": "updated_at", "offset": offset}
            result = self.execute("search_notes", args)
            result.update(ok=True, query_grounded=True)
            self.assertEqual(result["total"], 100)
            seen.extend(row["id"] for row in result["notes"])
            identifier = f"page-{offset}"
            turn.extend([{"role": "assistant", "content": "", "tool_calls": [{
                "id": identifier, "type": "function", "function": {
                    "name": "search_notes", "arguments": json.dumps(args)}}]},
                         {"role": "tool", "tool_call_id": identifier,
                          "content": json.dumps(result, ensure_ascii=False)}])
            if result.get("next_offset") is None:
                break
            self.assertGreater(result["next_offset"], offset)
            offset = result["next_offset"]
            self.assertLess(offset, 100)
        self.assertEqual(seen, [f"n{i}" for i in reversed(range(100))])
        self.assertEqual([row["id"] for row in _last_note_search(turn)["notes"]], seen)

    def test_runner_can_present_answer_after_five_sequential_note_pages(self):
        self.notes[:] = [{"id": f"n{i}", "user_id": "alice", "title": f"短笔记{i}", "content": "简短内容",
                         "updated_at": f"2026-10-23T08:{i // 60:02}:{i % 60:02}"} for i in range(100)]
        responses = [reply([tool("search_notes", {"sort_by": "updated_at", "offset": offset}, f"page-{offset}")])
                     for offset in (0, 20, 40, 60, 80)]
        expected = "已找到全部 100 篇笔记，按更新时间从新到旧排列。"
        client = FakeClient([*responses, reply(content=expected)])
        with self.app.test_request_context("/"):
            session.update(user_id="alice", username="alice")
            answer, turn = run_voice_agent("查找全部笔记，按更新时间排序。", "alice", client, return_turn=True)
        self.assertEqual(answer, expected)
        self.assertEqual(len(client.messages), 6)
        merged = _last_note_search(turn)
        self.assertEqual(merged["total"], 100)
        self.assertEqual([row["id"] for row in merged["notes"]], [f"n{i}" for i in reversed(range(100))])

    def test_query_argument_validation_rejects_invalid_controls(self):
        for name, args in (("list_lectures", {"course_id": "linear", "limit": True}),
                           ("list_lectures", {"course_id": "linear", "limit": 0}),
                           ("list_lectures", {"course_id": "linear", "limit": 10001}),
                           ("list_lectures", {"course_id": "linear", "offset": -1}),
                           ("list_lectures", {"course_id": "linear", "date_from": "2026-02-30"}),
                           ("search_notes", {"sort_by": "random"})):
            with self.subTest(name=name, args=args), self.assertRaises(AgentError):
                _validate(name, args)

    def test_foreign_course_access_remains_denied(self):
        with self.assertRaises(AccountNotFoundError):
            self.execute("list_lectures", {"course_id": "linear", "time_scope": "past", "limit": 1}, user="bob")


if __name__ == "__main__":
    unittest.main()
