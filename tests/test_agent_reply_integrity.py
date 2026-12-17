"""Reply integrity across the real provider, Agent, route and in-memory history."""

import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

from flask import Flask

from routes.voice_agent_routes import voice_agent_bp
from services.agent_conversation_service import ConversationStore
from services.llm.openai_compatible_provider import LLMProviderError, OpenAICompatibleProvider
from tests.test_voice_agent import FakeClient, reply, tool
from tests.latex_fixtures import DISPLAY_MATRIX, MULTILINE_INLINE, VANDERMONDE


def completion(content, reason, calls=None):
    result = reply(calls=calls, content=content)
    result.choices[0].finish_reason = reason
    return result


class ProviderCompletionTests(unittest.TestCase):
    def provider(self, result):
        client = FakeClient([result])
        return OpenAICompatibleProvider("https://example.invalid", "mock", "mock", client_factory=lambda **_: client)

    def test_accepts_complete_text_and_function_calls(self):
        for reason in ("stop", None):
            with self.subTest(reason=reason):
                self.assertEqual(self.provider(completion("$x_i$", reason)).generate_with_tools([], [])["content"], "$x_i$")
        for reason in ("tool_calls", None):
            with self.subTest(reason=reason):
                result = self.provider(completion("", reason, [tool("search_notes", {"query": "矩阵"})])).generate_with_tools([], [])
                self.assertEqual(result["tool_calls"][0]["name"], "search_notes")

    def test_rejects_incomplete_or_inconsistent_completions(self):
        for reason, calls in (("length", None), ("content_filter", None), ("unknown", None),
                              ("tool_calls", None), ("stop", [tool("search_notes", {"query": "矩阵"})]),
                              ("length", [tool("search_notes", {"query": "矩阵"})])):
            with self.subTest(reason=reason, has_calls=bool(calls)), self.assertRaises(LLMProviderError):
                self.provider(completion("$$x_i", reason, calls)).generate_with_tools([], [])

    def test_model_reply_limit_accepts_exact_boundary(self):
        source = "x" * 100000
        self.assertEqual(self.provider(completion(source, "stop")).generate_with_tools([], [])["content"], source)


class ReplyRouteIntegrityTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config.update(TESTING=True, SECRET_KEY="reply-integrity-test")
        app.register_blueprint(voice_agent_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        self.store = ConversationStore()
        for target, value in (
            ("routes.voice_agent_routes.conversation_store", self.store),
            ("services.voice_agent_service.get_llm_service", lambda: NS(base_url="https://example.invalid", api_key="mock", model="mock")),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target in ("routes.voice_agent_routes.rate_limiter.acquire", "services.voice_agent_service._agent_diag"):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cid = self.store.create("alice")

    def query(self, results, text="解释数学公式"):
        sdk = FakeClient(results)
        with patch.object(OpenAICompatibleProvider, "_client", return_value=sdk):
            return self.client.post("/api/voice-agent/query", json={"text": text, "conversation_id": self.cid})

    def test_long_math_answer_survives_live_and_restored_text(self):
        source = "解释文字。" * 900 + "\n\n**结论**\n\n$$D_n=\\prod_{1\\le j<i\\le n}(x_i-x_j)$$"
        result = self.query([completion(source, "stop")])
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json()["data"]["answer"], source)
        messages, busy = self.store.snapshot("alice", self.cid)
        self.assertFalse(busy)
        self.assertEqual(messages[-1]["content"], source)
        self.assertEqual(self.client.get(f"/api/voice-agent/conversations/{self.cid}").get_json()["data"]["messages"][-1]["content"], source)

    def test_complex_tex_survives_sdk_agent_json_and_history_unchanged(self):
        for source in (MULTILINE_INLINE, DISPLAY_MATRIX, '**Matrix**\n\n' + DISPLAY_MATRIX,
                       'p' * 3990 + '\n\n' + MULTILINE_INLINE):
            with self.subTest(chars=len(source)):
                response = self.query([completion(source, 'stop')])
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()['data']['answer'], source)
                messages, busy = self.store.snapshot('alice', self.cid)
                self.assertFalse(busy)
                self.assertEqual(messages[-1]['content'], source)

    def test_matrix_length_interruption_and_unexpected_sdk_stream_never_save_partial(self):
        partial = '$$\n' + VANDERMONDE[:VANDERMONDE.index(r'\end')]
        for result in (completion(partial, 'length'), iter([{'delta': {'content': partial}}])):
            with self.subTest(stream=not hasattr(result, 'choices')):
                response = self.query([result])
                self.assertEqual(response.status_code, 502)
                self.assertNotIn(partial, response.get_json().get('data', {}).get('answer', ''))
                self.assertEqual(self.store.snapshot('alice', self.cid), ([], False))

    def test_tool_grounded_long_answer_is_complete(self):
        source = "a" * 4990 + "\n\n$$x_i^2$$"
        with patch("services.voice_agent_service._execute", return_value={"id": "n1", "content": "课堂内容"}):
            result = self.query([completion("", "tool_calls", [tool("get_note_detail", {"note_id": "n1"})]),
                                 completion(source, "stop")], "读取笔记 n1")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json()["data"]["answer"], source)

    def test_rejected_reply_is_not_saved_and_conversation_can_continue(self):
        for source, reason, code in (("$$x_i", "length", "LLM_RESPONSE_INCOMPLETE"),
                                     ("x" * 100001, "stop", "LLM_RESPONSE_TOO_LARGE")):
            with self.subTest(reason=reason):
                result = self.query([completion(source, reason)])
                self.assertEqual(result.status_code, 502)
                self.assertEqual(result.get_json()["data"]["code"], code)
                self.assertEqual(self.store.snapshot("alice", self.cid), ([], False))
        self.assertEqual(self.query([completion("完整回答", "stop")]).status_code, 200)

    def test_interrupted_reply_after_tool_preserves_only_safe_feedback(self):
        partial = "UNFINISHED_MATH_$$x_i"
        with patch("services.voice_agent_service._execute", return_value={"id": "n1", "content": "课堂内容"}):
            result = self.query([completion("", "tool_calls", [tool("get_note_detail", {"note_id": "n1"})]),
                                 completion(partial, "length")], "读取笔记 n1")
        # Completed tools still get their existing safe outcome feedback.
        self.assertEqual(result.status_code, 200)
        self.assertNotIn(partial, result.get_data(as_text=True))
        self.assertIn("未完整生成", result.get_json()["data"]["answer"])
        messages, busy = self.store.snapshot("alice", self.cid)
        self.assertFalse(busy)
        self.assertNotIn(partial, str(messages))


if __name__ == "__main__":
    unittest.main()
