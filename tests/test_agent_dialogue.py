"""Dialogue routing must preserve public replies without trusting resource claims."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from services.agent_conversation_service import ConversationError, ConversationStore
from services.voice_agent_service import AgentError, _execute, _validate, run_voice_agent
from tests.test_voice_agent import Accounts, FakeClient, reply, tool


class RecordingClient(FakeClient):
    def __init__(self, replies):
        super().__init__(replies)
        self.choices = []
        self.offered = []

    def create(self, **kwargs):
        self.choices.append(kwargs["tool_choice"])
        self.offered.append({item["function"]["name"] for item in kwargs["tools"]})
        return super().create(**kwargs)


class AgentDialogueTests(unittest.TestCase):
    def setUp(self):
        self.history = [{"role": "user", "content": "找课程"},
                        {"role": "assistant", "content": "请告诉我课程名称。"}]
        for item in (
            patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                base_url="https://example.test", api_key="fake", model="fake")),
            patch("services.voice_agent_service.get_tongji_account_service", return_value=Accounts()),
        ):
            item.start()
            self.addCleanup(item.stop)

    def test_public_replies_with_and_without_history_or_initial_help_call(self):
        for history in ([], self.history):
            for text, topic in (("你好", "greeting"), ("谢谢你", "acknowledgement"),
                                ("你能帮我完成哪些操作？只介绍当前已经实现的功能。", "capabilities")):
                for initially_calls_help in (False, True):
                    with self.subTest(history=bool(history), text=text, initial_tool=initially_calls_help):
                        replies = [reply([tool("get_assistant_help", {"topic": topic})]),
                                   reply(content="我可以代交作业，课程由历史老师授课。")]
                        if not initially_calls_help:
                            replies.insert(0, reply(content="我可以代交作业，已经查询了所有课程。"))
                        client = RecordingClient(replies)
                        with patch("services.agent_action_service.action_store.propose") as propose:
                            answer, turn = run_voice_agent(text, "alice", client, history=history, return_turn=True)
                        self.assertIsNotNone(turn)
                        self.assertNotIn("没有重新查询", answer)
                        self.assertNotIn("代交作业", answer)
                        self.assertNotIn("历史老师", answer)
                        self.assertEqual(turn[-1]["content"], answer)
                        if not initially_calls_help:
                            self.assertEqual(client.choices[1], "required")
                            self.assertNotIn("move_note_to_folder", client.offered[1])
                        if topic == "capabilities":
                            self.assertEqual(answer, _execute("get_assistant_help", {}, "alice")["introduction"])
                        propose.assert_not_called()

    def test_course_clarification_is_canonical_and_enters_next_turn_history(self):
        store = ConversationStore()
        cid, history = store.begin("alice")
        client = RecordingClient([reply(content="你指哪门课程？"),
                                  reply([tool("get_assistant_help", {"topic": "clarify_course"})]),
                                  reply(content="课程是李老师教的")])
        answer, turn = run_voice_agent("这门课程是谁教的？", "alice", client, history=history, return_turn=True)
        self.assertIn("课程名称", answer)
        self.assertNotIn("李老师", answer)
        store.finish("alice", cid, turn)
        _, next_history = store.begin("alice", cid)
        self.assertEqual(next_history[-1]["content"], answer)
        self.assertEqual(next_history[0]["content"], "这门课程是谁教的？")
        next_client = FakeClient([reply([tool("search_courses", {"query": "软件工程"})]),
                                  reply(content="这门课肯定由王老师授课")])
        answer, turn = run_voice_agent("软件工程", "alice", next_client, history=next_history, return_turn=True)
        self.assertIn("张老师", answer)
        self.assertIn("李老师", answer)
        self.assertIn("选择", answer)
        self.assertNotIn("王老师", answer)
        store.finish("alice", cid, turn)
        with self.assertRaisesRegex(ConversationError, "未找到"):
            store.begin("bob", cid)

    def test_course_teacher_uses_fresh_data_and_handles_missing_ambiguous_or_denied(self):
        for courses, expected in (([{"id": "c1", "name": "软件工程", "teacher": "新老师"}], "新老师"),
                                  ([{"id": "c1", "name": "软件工程", "teacher": ""}], "未提供"),
                                  ([], "未找到"),
                                  (Accounts().get_courses("alice", "owned"), "选择")):
            with self.subTest(courses=courses):
                client = FakeClient([reply(content="历史老师授课，我已重新查询"),
                                     reply([tool("search_courses", {"query": "软件工程"})]),
                                     reply(content="就是历史老师")])
                with patch.object(Accounts, "get_courses", return_value=courses) as read:
                    answer = run_voice_agent("软件工程是谁教的？", "alice", client, history=self.history)
                self.assertIn(expected, answer)
                self.assertNotIn("历史老师", answer)
                read.assert_called_once_with("alice", "owned")
        client = FakeClient([reply([tool("search_courses", {"query": "软件工程"})]), reply(content="秘密老师")])
        answer = run_voice_agent("软件工程是谁教的？", "bob", client)
        self.assertIn("未完成", answer)
        self.assertNotIn("秘密老师", answer)

    def test_course_id_disambiguation_requeries_teacher_instead_of_reusing_history(self):
        store = ConversationStore()
        cid, history = store.begin("alice")
        _, turn = run_voice_agent("软件工程是谁教的？", "alice", FakeClient([
            reply([tool("search_courses", {"query": "软件工程"})]), reply(content="错误教师")]),
            history=history, return_turn=True)
        store.finish("alice", cid, turn)
        _, history = store.begin("alice", cid)
        courses = Accounts().get_courses("alice", "owned")
        courses[1]["teacher"] = "新教师"
        with patch.object(Accounts, "get_courses", return_value=courses) as read:
            answer, turn = run_voice_agent("course_2", "alice", FakeClient([
                reply([tool("search_courses", {})]), reply(content="旧教师授课")]), history=history, return_turn=True)
        read.assert_called_once_with("alice", "owned")
        self.assertIn("新教师", answer)
        self.assertNotIn("旧教师", answer)
        self.assertNotIn("张老师", answer)
        store.finish("alice", cid, turn)

    def test_history_or_unrelated_read_or_help_cannot_authorize_resource_facts(self):
        history = [*self.history, {"role": "assistant", "content": "", "tool_calls": [
            {"id": "old-course", "type": "function", "function": {
                "name": "search_courses", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "old-course", "content": json.dumps({
                "ok": True, "courses": [{"id": "old", "name": "软件工程", "teacher": "秘密老师"}]})},
            {"role": "assistant", "content": "以前查到教师是秘密老师"}]
        for initial in ([], [tool("list_tasks", {})], [tool("get_assistant_help", {})]):
            with self.subTest(initial=bool(initial)):
                replies = ([reply(initial)] if initial else []) + [reply(content="授课老师是秘密老师，已经查询确认。"),
                    reply(content="授课老师是秘密老师，已经查询确认。")]
                with patch("services.voice_agent_service._execute", side_effect=lambda name, args, user:
                           {"tasks": [], "total": 0} if name == "list_tasks" else
                           {"introduction": "我是 LectureMate 学习助手。"}):
                    answer, turn = run_voice_agent("这门课程是谁教的？", "alice", FakeClient(replies),
                                                  history=history, return_turn=True)
                self.assertNotIn("秘密老师", answer)
                self.assertIsNotNone(turn)

    def test_no_query_resource_claim_is_blocked_even_on_first_turn(self):
        for history in ([], self.history):
            client = FakeClient([reply(content="笔记正文是秘密内容，我已查询"),
                                 reply(content="笔记正文是秘密内容，我已查询")])
            answer, turn = run_voice_agent("读取笔记 n1", "alice", client, history=history, return_turn=True)
            self.assertNotIn("秘密内容", answer)
            self.assertIsNotNone(turn)

    def test_teacher_mention_in_a_note_request_does_not_change_its_resource_scope(self):
        client = FakeClient([reply([tool("get_note_detail", {"note_id": "n1"})]), reply(content="笔记总结")])
        with patch("services.voice_agent_service._execute", return_value={"id": "n1", "content": "课堂内容"}) as read:
            answer = run_voice_agent("总结老师讲的笔记 n1", "alice", client)
        read.assert_called_once_with("get_note_detail", {"note_id": "n1"}, "alice")
        self.assertEqual(answer, "笔记总结")

    def test_public_reply_parameters_cannot_contain_model_generated_facts(self):
        with self.assertRaises(AgentError):
            _validate("get_assistant_help", {"topic": "教师是秘密老师"})
        with self.assertRaises(AgentError):
            _validate("get_assistant_help", {"topic": "clarify_course", "answer": "教师是秘密老师"})

    def test_repair_cannot_create_a_write_proposal_even_if_model_ignores_offered_tools(self):
        client = FakeClient([reply(content="我可以直接改动你的笔记"),
                             reply([tool("move_note_to_folder", {"note_id": "n1", "folder_id": "f1"})]),
                             reply(content="已生成提案")])
        with patch("services.agent_action_service.action_store.propose") as propose:
            answer = run_voice_agent("你好", "alice", client, history=self.history)
        propose.assert_not_called()
        self.assertIn("未完成", answer)


if __name__ == "__main__":
    unittest.main()
