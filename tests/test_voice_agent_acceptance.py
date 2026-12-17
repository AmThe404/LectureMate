"""Acceptance regressions; external services and business storage stay isolated."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from services.voice_agent_service import _execute, run_voice_agent
from tests.test_voice_agent import Accounts, FakeClient, reply, tool


class VoiceAgentAcceptanceTests(unittest.TestCase):
    def setUp(self):
        connection = patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
            base_url="https://example.invalid", api_key="mock", model="mock"))
        connection.start()
        self.addCleanup(connection.stop)

    def test_normal_smalltalk_without_tools_preserves_answer_and_history(self):
        for history in ([], [{"role": "user", "content": "找课程"},
                             {"role": "assistant", "content": "请提供课程名称。"}]):
            with self.subTest(history=bool(history)):
                answer_text = "辛苦了，先休息一下，稍后我们再继续。"
                client = FakeClient([reply(content=answer_text), reply(content=answer_text)])
                answer, turn = run_voice_agent("今天有点累，想休息一下。", "alice", client,
                                              history=history, return_turn=True)
                self.assertEqual(answer, answer_text)
                self.assertEqual(len(client.messages), 1)
                self.assertEqual(turn[-1]["content"], answer_text)

    def test_lecture_table_can_include_dates_and_keeps_tool_metadata(self):
        result = {"lectures": [{"id": "internal-lecture", "title": "2026-10-07第5-6节",
                  "date": "2026-10-07", "start_time": "13:30:42", "end_time": "15:05:05",
                  "replay_status": "AVAILABLE"}], "total": 1, "truncated": False,
                  "temporal_queries": {"timed_lecture_count": 1}}
        client = FakeClient([reply([tool("list_lectures", {"course_id": "course_1"})]),
                            reply(content="|课次|时间|\n|---|---|\n|2026-10-07 第5-6节|13:30–15:05|")])
        with patch("services.voice_agent_service._execute", return_value=result):
            answer, turn = run_voice_agent("列出这门课程的课次", "alice", client, return_turn=True)
        self.assertIn("2026-10-07", answer)
        self.assertNotIn("internal-lecture", answer)
        self.assertIn("第5-6节", answer)
        self.assertIn("13:30–15:05", answer)
        stored = json.loads(next(message["content"] for message in turn if message["role"] == "tool"))
        self.assertEqual(stored["lectures"][0]["date"], "2026-10-07")
        self.assertEqual(stored["lectures"][0]["id"], "internal-lecture")

    def test_multi_course_lecture_listing_does_not_mix_candidates(self):
        client = FakeClient([reply([tool("search_courses", {})]),
                            reply([tool("list_lectures", {"course_id": "course_1"}, "lectures")]),
                            reply(content="有两门同名课程，请选择教师。")])
        results = [{"courses": [{"id": "course_1", "name": "同名课"},
                                {"id": "course_2", "name": "同名课"}], "total": 2},
                   {"lectures": [{"id": "l1", "title": "第一讲"}], "total": 1,
                    "temporal_queries": {}}]
        with patch("services.voice_agent_service._execute", side_effect=results):
            answer = run_voice_agent("列出同名课的课次", "alice", client)
        self.assertIn("选择", answer)

    def test_numeric_lecture_identifier_does_not_damage_title_or_date_metadata(self):
        result = {"lectures": [{"id": "1", "title": "第1节：函数", "date": "2026-10-01",
                                "start_time": "", "end_time": "2026-10-01 09:00"}], "total": 1}
        client = FakeClient([reply([tool("list_lectures", {"course_id": "course_1"})]),
                             reply(content="第1节：函数，时间未提供。")])
        with patch("services.voice_agent_service._execute", return_value=result):
            answer = run_voice_agent("列出课次", "alice", client)
        self.assertIn("第1节：函数", answer)
        self.assertNotIn("2026-10-01", answer)
        self.assertIn("时间未提供", answer)

    def test_bare_course_id_followup_still_requires_fresh_teacher_lookup(self):
        history = [{"role": "user", "content": "软件工程是谁教的？"},
                   {"role": "assistant", "content": "", "tool_calls": [{"id": "old", "type": "function",
                    "function": {"name": "search_courses", "arguments": "{}"}}]},
                   {"role": "tool", "tool_call_id": "old", "content": json.dumps({"ok": True,
                    "courses": [{"id": "course_1", "name": "软件工程", "teacher": "旧教师"}]})},
                   {"role": "assistant", "content": "请选择课程 ID。"}]
        client = FakeClient([reply(content="张某"), reply(content="张某")])
        answer = run_voice_agent("course_1", "alice", client, history=history)
        self.assertNotEqual(answer, "张某")
        self.assertEqual(len(client.messages), 2)

    def test_public_reply_cannot_invent_unregistered_capabilities(self):
        client = FakeClient([reply(content="我能替你自动签到。"), reply(content="我能替你自动签到。")])
        answer = run_voice_agent("嗨", "alice", client)
        self.assertNotIn("自动签到", answer)

    def test_bare_historical_note_reference_is_not_treated_as_smalltalk(self):
        history = [{"role": "assistant", "content": "", "tool_calls": [{"id": "old", "type": "function",
                    "function": {"name": "search_notes", "arguments": "{}"}}]},
                   {"role": "tool", "tool_call_id": "old", "content": json.dumps({"ok": True,
                    "notes": [{"id": "n1", "title": "私有题记"}], "total": 1})}]
        for reference in ("n1", "私有题记"):
            with self.subTest(reference=reference):
                client = FakeClient([reply(content="私有题记"), reply(content="私有题记")])
                self.assertNotIn("私有题记", run_voice_agent(reference, "alice", client, history=history))
        answer_text = "辛苦了，先休息一下，稍后我们再继续。"
        client = FakeClient([reply(content=answer_text)])
        self.assertEqual(run_voice_agent("今天有点累，想休息一下。", "alice", client, history=history), answer_text)

    def test_course_keyword_search_uses_source_metadata_and_keeps_owner_isolation(self):
        from app import app
        from flask import session
        notes = [{"id": "owned-note", "user_id": "alice", "title": "第一讲", "content": "归纳证明",
                  "source": {"course_name": "数理逻辑"}},
                 {"id": "foreign-note", "user_id": "bob", "title": "第二讲", "content": "其他正文",
                  "source": {"course_name": "数理逻辑"}},
                 {"id": "deleted-note", "user_id": "alice", "title": "第三讲", "content": "已删除",
                  "source": {"course_name": "数理逻辑"}, "note_state": "deleted"}]
        with app.test_request_context("/"), \
             patch("services.search_service.read_notes", return_value=notes), \
             patch("services.voice_agent_service._verified_lecture_dates", return_value={}):
            session.update(user_id="alice", username="alice")
            for query in ("数理逻辑", "逻辑"):
                with self.subTest(query=query):
                    result = _execute("search_notes", {"query": query, "course_name": "数理逻辑"}, "alice")
                    self.assertEqual([note["id"] for note in result["notes"]], ["owned-note"])
            self.assertEqual(_execute("search_notes", {"query": "不存在的课程"}, "alice")["total"], 0)

    def test_explicit_quoted_course_is_preserved_for_date_navigation(self):
        from app import app
        from flask import g
        note = {"id": "target-note", "title": "第一讲", "course_name": "逻辑系统",
                "lecture_date": "2026-09-23"}
        for quoted in ("“逻辑系统”", "《逻辑系统》", '"逻辑系统"'):
            with self.subTest(quoted=quoted), app.test_request_context("/"), \
                 patch("services.voice_agent_service._execute", side_effect=lambda name, args, user:
                       {"notes": [note], "total": 1} if name == "search_notes" else note):
                client = FakeClient([reply([tool("search_notes", {"query": "逻辑系统"})]),
                                     reply([tool("open_note", {"note_id": "target-note"}, "open")]), reply(content="已定位")])
                run_voice_agent(f"打开 2026-09-23 课程{quoted}的笔记", "alice", client)
                self.assertIsNotNone(g.agent_navigation)
                self.assertEqual(g.agent_navigation["note_id"], "target-note")

    def test_all_processing_states_reflect_manifest_or_active_task_without_writes(self):
        from app import app
        from services.processing_task_service import ProcessingTaskService
        for state in ("not_started", "completed", "failed", "queued", "running"):
            with self.subTest(state=state), app.test_request_context("/"), \
                 patch("services.voice_agent_service.get_tongji_account_service", return_value=Accounts()), \
                 patch("services.voice_agent_service.read_notes", return_value=[]), \
                 patch("services.voice_agent_service.read_manifest", return_value=(
                     None if state == "not_started" else {"latest_attempt": {"status": state}})), \
                 patch("services.voice_agent_service.get_processing_task_service", return_value=SimpleNamespace(
                     list_owned=lambda user: ([{"source_type": "look", "source": {
                         "account_id": "owned", "course_id": "course_1", "lecture_id": "lecture_1"},
                         "status": state}] if state in {"queued", "running"} else []))), \
                 patch.object(ProcessingTaskService, "create_or_get_active") as create:
                result = _execute("get_lecture_status", {"account_id": "owned", "course_id": "course_1",
                                  "lecture_id": "lecture_1"}, "alice")
                self.assertEqual(result["processing_status"], state)
                self.assertEqual(result["note_status"], "absent")
                create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
