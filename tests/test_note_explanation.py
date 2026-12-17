"""Teaching generation is separate from cosmetic rewriting and note mutations."""

import unittest
from unittest.mock import Mock, patch

from flask import Flask, g, session

from services.agent_conversation_service import ConversationStore
from services.agent_note_service import NoteProcessingError, process_note
from services.note_explanation_service import ExplanationError, generate_note_explanation, infer_note_operation


class ExplanationGenerationTests(unittest.TestCase):
    def test_incomplete_delimiters_are_rejected_without_repair(self):
        llm = Mock()
        with patch('services.note_explanation_service.get_llm_service', return_value=llm):
            for text in (r'$$x_i$', r'$x_i', r'\(x_i', '```latex\n$x_i$'):
                with self.subTest(text=text), self.assertRaises(ExplanationError):
                    llm.generate_text.return_value = text
                    generate_note_explanation('原文', instructions='详细讲解')
            llm.generate_text.return_value = '示例代码：\n\n```latex\n$unclosed\n```\n\n$完整公式$'
            self.assertEqual(generate_note_explanation('原文'), llm.generate_text.return_value)

    def test_semantic_intents_distinguish_teaching_and_wording(self):
        for request, expected in (
            ("把这段文字写得更通俗", "rewrite"),
            ("详细优化第二段的措辞", "rewrite"),
            ("这一段我看不懂，请详细解释", "explain"),
            ("公式是怎么推导出来的？", "explain"),
            ("不要跳步，把过程展开", "explain"),
            ("举一个具体例子说明", "explain"),
            ("帮我详细解释第二段，然后替换原文", "explain"),
            ("提炼这一段的核心结论", "summarize"),
            ("把这部分精简成复习笔记", "summarize"),
            ("把第二段写得更简洁", "rewrite"),
            ("把刚才的讲解追加到笔记末尾", None),
            ("不要详细讲解，只优化措辞", "rewrite"),
            ("详细", None),
        ):
            with self.subTest(request=request):
                self.assertEqual(infer_note_operation(request), expected)
        self.assertEqual(infer_note_operation("再详细一点", has_explanation_context=True), "explain")

    def test_explanation_passes_prior_context_without_rewriting_or_truncation(self):
        answer = "## 概念\n\n解释符号。\n\n## 计算\n\n$$D_2=x_2-x_1$$\n\n" + "步骤说明。" * 1100
        llm = Mock()
        llm.generate_text.return_value = answer
        with patch("services.note_explanation_service.get_llm_service", return_value=llm):
            result = generate_note_explanation("原始公式", instructions="再举一个具体例子", previous_text="上一版讲解")
        self.assertEqual(result, answer)
        prompt, payload = llm.generate_text.call_args.args
        self.assertIn("上一版讲解", payload)
        self.assertIn("再举一个具体例子", payload)
        self.assertIn("原始公式", payload)
        self.assertIn("不修改", prompt)

    def test_input_and_output_limits_reject_whole_result(self):
        llm = Mock()
        with patch("services.note_explanation_service.get_llm_service", return_value=llm):
            with self.assertRaises(ExplanationError):
                generate_note_explanation("x" * 5001)
            llm.generate_text.assert_not_called()
            for answer in ("", "x" * 20001):
                llm.generate_text.return_value = answer
                with self.assertRaises(ExplanationError):
                    generate_note_explanation("原文")
            llm.generate_text.return_value = "x" * 20000
            self.assertEqual(len(generate_note_explanation("原文")), 20000)

    def test_incomplete_provider_output_does_not_become_teaching_result(self):
        from services.llm.llm_service import LLMService
        from tests.test_voice_agent import FakeClient, reply
        result = reply(content="$$D_n")
        result.choices[0].finish_reason = "length"
        llm = LLMService(base_url="https://example.invalid", api_key="mock", model="mock",
                         client_factory=lambda **_: FakeClient([result]))
        with patch("services.note_explanation_service.get_llm_service", return_value=llm), self.assertRaises(ExplanationError):
            generate_note_explanation("原文")


class ExplainNoteProcessingTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "explanation-test"
        context = app.test_request_context()
        context.push()
        self.addCleanup(context.pop)
        session.update(user_id="alice", username="alice")
        self.note = {"id": "n1", "user_id": "alice", "title": "数学", "content": "第一段。\n\n第二段公式。", "source_type": "manual"}
        self.store = ConversationStore()
        self.cid = self.store.create("alice")
        g.agent_conversation_id = self.cid
        g.agent_note_context = {"note_id": "n1"}
        g.agent_rewrite_previews = []
        g.agent_user_text = "第二段我看不懂，请详细讲解，不要跳步"
        for target, value in (("services.agent_note_service.read_notes", lambda: [self.note]),
                              ("services.agent_conversation_service.conversation_store", self.store)):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_paragraph_explanation_is_multiblock_read_only_and_has_no_preview(self):
        g.agent_user_text = "第2段我看不懂，请详细讲解，不要跳步"
        teaching = "## 符号\n\n说明。\n\n$$x_i^2$$\n\n## 例子\n\n计算。"
        with patch("services.agent_note_service.generate_note_explanation", return_value=teaching) as explain, \
             patch("services.ai_service.rewrite_text") as rewrite:
            result = process_note("alice", {"operation": "explain", "scope": "paragraph", "paragraph_index": 2})
        self.assertEqual(explain.call_args.args[0], "第二段公式。")
        self.assertEqual(result["text"], teaching)
        self.assertEqual(result["operation"], "explain")
        self.assertFalse(result["saved"])
        self.assertEqual(g.agent_rewrite_previews, [])
        self.assertEqual(self.note["content"], "第一段。\n\n第二段公式。")
        rewrite.assert_not_called()
        saved = self.store.get_note_result("alice", self.cid, result["result_id"])
        self.assertEqual(saved["selection"]["text"], "第二段公式。")

    def test_followup_reuses_verified_source_and_prior_explanation(self):
        g.agent_user_text = "再举一个具体例子"
        g.agent_explanation_context = {"note_id": "n1", "source_text": "第二段公式。", "text": "上一版讲解",
                                       "selection": {"start": 6, "end": 12, "text": "第二段公式。", "kind": "paragraph", "label": "第2段"}}
        with patch("services.agent_note_service.generate_note_explanation", return_value="新例子") as explain:
            process_note("alice", {"operation": "explain"})
        self.assertEqual(explain.call_args.args[0], "第二段公式。")
        self.assertEqual(explain.call_args.kwargs["previous_text"], "上一版讲解")

    def test_stale_followup_source_is_not_regenerated(self):
        g.agent_user_text = "再详细一点"
        g.agent_explanation_context = {"note_id": "n1", "source_text": "已过时原文", "text": "上一版", "selection": None}
        with patch("services.agent_note_service.generate_note_explanation") as explain, self.assertRaises(NoteProcessingError):
            process_note("alice", {"operation": "explain"})
        explain.assert_not_called()

    def test_section_and_selection_explanations_use_only_verified_range(self):
        self.note['content'] = "# 课程\n\n## 一、概念\n\n概念原文。\n\n## 二、例子\n\n例子原文。"
        g.agent_user_text = "详细讲解第1节"
        with patch("services.agent_note_service.generate_note_explanation", return_value="教学分步讲解") as explain:
            process_note("alice", {"operation": "explain", "scope": "section", "section_index": 1})
        self.assertEqual(explain.call_args.args[0], "概念原文。")
        start = self.note['content'].index("例子原文。")
        g.agent_note_context['selection'] = {"start": start, "end": start + 5, "text": "例子原文。"}
        g.agent_user_text = "这段我看不懂，请详细解释"
        with patch("services.agent_note_service.generate_note_explanation", return_value="选区讲解") as explain:
            process_note("alice", {"operation": "explain", "scope": "selection"})
        self.assertEqual(explain.call_args.args[0], "例子原文。")

    def test_cross_note_followup_does_not_reuse_other_note_source(self):
        g.agent_user_text = "讲解整篇笔记"
        g.agent_explanation_context = {"note_id": "foreign", "source_text": "其他笔记原文", "text": "其他笔记讲解", "selection": None}
        with patch("services.agent_note_service.generate_note_explanation", return_value="当前笔记讲解") as explain:
            process_note("alice", {"operation": "explain"})
        self.assertEqual(explain.call_args.args[0], self.note['content'])
        self.assertEqual(explain.call_args.kwargs['previous_text'], "")

    def test_generation_failure_does_not_store_partial_result(self):
        g.agent_user_text = "讲解整篇笔记"
        with patch("services.agent_note_service.generate_note_explanation", side_effect=ExplanationError("失败", "LLM_RESPONSE_INCOMPLETE")), \
             self.assertRaises(NoteProcessingError) as caught:
            process_note("alice", {"operation": "explain"})
        self.assertEqual(caught.exception.code, "LLM_RESPONSE_INCOMPLETE")
        self.assertNotIn("note_results", self.store._items[self.cid])


if __name__ == "__main__":
    unittest.main()
