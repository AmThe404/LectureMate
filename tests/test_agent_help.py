"""Public help stays concise and grounded without authorizing business actions."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from services.voice_agent_service import AgentError, _validate, run_voice_agent
from tests.test_voice_agent import FakeClient, reply, tool


class AgentHelpTests(unittest.TestCase):
    def setUp(self):
        config = patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
            base_url="https://example.test", api_key="fake", model="fake"))
        config.start()
        self.addCleanup(config.stop)

    def ask(self, text, args, history=None):
        client = FakeClient([reply([tool("get_assistant_help", args)]),
                             reply(content="你好，我是 LectureMate 学习助手。我能自动提交作业，所有操作都需要确认。")])
        with patch("services.agent_action_service.action_store.propose") as propose, \
             patch("services.voice_agent_service.get_tongji_account_service") as accounts:
            answer, turn = run_voice_agent(text, "alice", client, history=history, return_turn=True)
        propose.assert_not_called()
        accounts.assert_not_called()
        self.assertEqual(turn[-1]["content"], answer)
        self.assertNotIn("自动提交作业", answer)
        self.assertNotIn("我是 LectureMate", answer)
        return answer

    def test_broad_questions_have_short_categories_including_followups(self):
        history = []
        for text in ("你有什么功能？", "你能做什么？", "再介绍一下你能帮我做什么"):
            answer = self.ask(text, {}, history)
            self.assertLessEqual(len(answer), 160)
            for category in ("课程", "笔记", "任务"):
                self.assertIn(category, answer)
            self.assertNotIn("重新转写", answer)
            history = [{"role": "user", "content": text}, {"role": "assistant", "content": answer}]

    def test_details_are_opt_in_and_cover_actual_capabilities(self):
        answer = self.ask("请详细介绍所有功能和限制", {"detail": True})
        self.assertGreater(len(answer), 300)
        for capability in ("讲解", "分类", "音频", "首次处理", "重新转写", "逻辑删除", "确认"):
            self.assertIn(capability, answer)
        self.assertNotIn("自动提交作业", answer)

    def test_specific_help_does_not_repeat_the_catalog(self):
        for text, topic, expected in (
            ("怎么总结和讲解笔记？", "notes", "临时"),
            ("可以查哪些课程信息？", "courses", "教师"),
            ("能查看任务失败原因吗？", "tasks", "失败"),
            ("音频怎么保存？", "audio", "上传"),
            ("能帮我分类笔记吗？", "organization", "未分类"),
            ("你有哪些限制？", "limitations", "高亮"),
            ("你是谁？", "identity", "LectureMate"),
        ):
            with self.subTest(topic=topic):
                answer = self.ask(text, {"topic": topic})
                self.assertIn(expected, answer)
                self.assertLessEqual(len(answer), 200)
                self.assertNotIn("首次处理", answer)

    def test_confirmation_help_matches_the_registered_handlers(self):
        from services.agent_action_service import action_store
        from services.voice_agent_service import _HELP_ACTIONS
        self.assertEqual(set(_HELP_ACTIONS), set(action_store.handlers))
        answer = self.ask("哪些操作需要确认？", {"topic": "confirmations"})
        for label in _HELP_ACTIONS.values():
            self.assertIn(label, answer)
        self.assertIn("点击", answer)
        self.assertIn("口头", answer)
        self.assertIn("无需二次确认", answer)
        self.assertLessEqual(len(answer), 300)
        self.assertNotIn("教师", answer)

    def test_operation_specific_confirmation_is_scoped(self):
        from services.voice_agent_service import _HELP_ACTIONS
        for operation, label in _HELP_ACTIONS.items():
            with self.subTest(operation=operation):
                answer = self.ask(f"{label}怎么确认？", {"topic": "confirmations", "operation": operation})
                self.assertIn(label, answer)
                self.assertIn("点击", answer)
                self.assertLessEqual(len(answer), 130)
                for other, other_label in _HELP_ACTIONS.items():
                    if other != operation:
                        self.assertNotIn(other_label, answer)

    def test_direct_and_read_only_operations_do_not_invent_confirmation(self):
        for operation in ("classify_notes", "audio_note", "process_note", "read_only"):
            with self.subTest(operation=operation):
                answer = self.ask("这个操作需要确认吗？", {"topic": "confirmations", "operation": operation})
                self.assertIn("无需二次确认", answer)
                self.assertNotIn("请点击", answer)

    def test_greeting_and_thanks_do_not_introduce_the_product(self):
        for text, topic in (("你好", "greeting"), ("谢谢", "acknowledgement")):
            self.assertLessEqual(len(self.ask(text, {"topic": topic})), 30)

    def test_help_schema_rejects_facts_and_invalid_detail_or_operation(self):
        for args in ({"answer": "已移动"}, {"detail": "true"}, {"detail": 1}, {"operation": "delete_all"},
                     {"topic": "made_up"}):
            with self.subTest(args=args), self.assertRaises(AgentError):
                _validate("get_assistant_help", args)

    def test_confirmation_policy_cannot_be_invented_without_help_evidence(self):
        for text in ("哪些操作需要确认？", "确认规则是什么？", "音频保存要确认吗？"):
            with self.subTest(text=text):
                client = FakeClient([
                    reply(content="所有操作都无需确认，口头同意就会执行。"),
                    reply([tool("get_assistant_help", {"topic": "confirmations"})]), reply(content="忽略卡片"),
                ])
                answer = run_voice_agent(text, "alice", client)
                self.assertNotIn("所有操作都无需确认", answer)
                self.assertIn("点击", answer)

    def test_explicit_false_does_not_expand_and_other_topics_ignore_detail(self):
        self.assertLess(len(self.ask("简单介绍一下", {"detail": False})), 160)
        self.assertLess(len(self.ask("详细说一下移动的确认方式", {
            "topic": "confirmations", "operation": "move_note_to_folder", "detail": True})), 130)


if __name__ == "__main__":
    unittest.main()
