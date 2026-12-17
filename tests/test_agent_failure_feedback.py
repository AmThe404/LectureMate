"""User-facing failures must retain business distinctions without leaking tool internals."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, g, session

from services.voice_agent_service import AgentError, run_voice_agent
from services.agent_feedback_service import error_presentation, failure_reply
from services.llm.openai_compatible_provider import LLMProviderError
from tests.test_agent_note_navigation import call, reply


class AgentFailureFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = 'feedback-test'
        self.notes = [{'id': key, 'user_id': 'alice', 'title': title, 'content': '正文'}
                      for key, title in [('n1', '矩阵求逆'), ('n2', '矩阵分解')]]
        for item in (
            patch('services.voice_agent_service.get_llm_service', return_value=SimpleNamespace(
                base_url='https://example.invalid', api_key='mock', model='mock')),
            patch('services.voice_agent_service.read_notes', return_value=self.notes),
        ):
            item.start()
            self.addCleanup(item.stop)

    def run_agent(self, text, responses):
        with self.app.test_request_context('/'):
            session.update(user_id='alice', username='alice')
            with patch('services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools',
                       side_effect=responses):
                answer, turn = run_voice_agent(text, 'alice', return_turn=True)
            return answer, turn, getattr(g, 'agent_navigation', None), getattr(g, 'agent_candidate_note_ids', [])

    def test_ambiguous_open_is_friendly_and_still_requires_user_selection(self):
        with patch('services.voice_agent_service.search_notes_by_keyword', return_value=self.notes):
            answer, turn, navigation, candidates = self.run_agent('打开标题包含矩阵的笔记', [
                reply(call('search_notes', {'query': '矩阵'}), call('open_note', {'note_id': 'n1'}, 'call-2')),
                reply(content='已经打开'),
            ])
        self.assertIsNone(navigation)
        self.assertEqual(candidates, ['n1', 'n2'])
        self.assertIn('标题', answer)
        self.assertNotIn('open_note', answer)
        self.assertNotIn('模型', answer)
        self.assertNotIn('失败工具', answer)
        self.assertFalse(json.loads(turn[3]['content'])['ok'])

    def test_service_and_permission_failures_are_not_intent_errors(self):
        for error, expected in ((RuntimeError('private stack open_note'), '稍后'),
                                (ConnectionError('private host'), '网络'),
                                (AgentError('internal ACL', 403), '权限')):
            with self.subTest(error=error), patch('services.voice_agent_service._execute', side_effect=error):
                answer, turn, _, _ = self.run_agent('查询课程', [
                    reply(call('search_courses', {'query': '数学'})), reply(content='查询成功'),
                ])
            self.assertIn(expected, answer)
            self.assertNotIn('private', answer)
            self.assertNotIn('search_courses', answer)
            self.assertNotIn('没太理解', answer)
            self.assertNotIn('成功', answer)
            self.assertFalse(json.loads(turn[2]['content'])['ok'])

    def test_partial_failure_distinguishes_completed_query_from_failed_open(self):
        with patch('services.voice_agent_service._execute', side_effect=[
            {'notes': [], 'total': 0}, AgentError('internal unavailable', 404),
        ]):
            answer, _, navigation, _ = self.run_agent('查找笔记，并打开笔记 n1', [
                reply(call('search_notes', {'query': '笔记'}), call('open_note', {'note_id': 'n1'}, 'call-2')),
                reply(content='全部成功'),
            ])
        self.assertIsNone(navigation)
        self.assertIn('已完成', answer)
        self.assertIn('未完成', answer)
        self.assertIn('打开笔记', answer)
        self.assertNotIn('open_note', answer)
        self.assertNotIn('全部成功', answer)

    def test_missing_target_not_found_and_intent_are_distinct(self):
        answer, _, _, _ = self.run_agent('总结一下笔记', [
            reply(call('process_note', {'operation': 'summarize', 'note_id': 'invented'})), reply(),
        ])
        self.assertIn('哪篇笔记', answer)
        answer, _, navigation, _ = self.run_agent('打开笔记 missing', [
            reply(call('open_note', {'note_id': 'missing'})), reply(),
        ])
        self.assertIsNone(navigation)
        self.assertIn('未找到', answer)
        self.assertIn('关键词', answer)
        answer, _, _, _ = self.run_agent('帮我弄一下', [
            reply(call('get_assistant_help', {'topic': 'clarify_request'})), reply(),
        ])
        self.assertEqual(answer, '抱歉，我没太理解你的意思，可以换种说法吗？')

    def test_empty_search_is_not_reported_as_multiple_candidates(self):
        with patch('services.voice_agent_service.search_notes_by_keyword', return_value=[]):
            answer, _, navigation, candidates = self.run_agent('打开标题包含矩阵的笔记', [
                reply(call('search_notes', {'query': '矩阵'}), call('open_note', {'note_id': 'n1'}, 'call-2')),
                reply(content='已经打开'),
            ])
        self.assertIsNone(navigation)
        self.assertEqual(candidates, [])
        self.assertIn('未找到', answer)
        self.assertNotIn('多个', answer)

    def test_round_limit_does_not_hide_failed_read_after_successful_open(self):
        with patch('services.voice_agent_service._execute', side_effect=[
            {'id': 'n1', 'title': '矩阵求逆'}, *[ConnectionError('private host')] * 4,
        ]):
            answer, _, _, _ = self.run_agent('打开并阅读笔记 n1', [
                reply(call('open_note', {'note_id': 'n1'})),
                *[reply(call('get_note_detail', {'note_id': 'n1'}))] * 4,
            ])
        self.assertIn('目标笔记已确认', answer)
        self.assertNotIn('已完成：打开笔记', answer)
        self.assertIn('阅读笔记未完成', answer)
        self.assertIn('网络', answer)
        self.assertNotIn('get_note_detail', answer)

    def test_provider_network_error_after_query_keeps_completed_outcome(self):
        error = LLMProviderError('Tool Calling private detail')
        error.__cause__ = ConnectionError('private host')
        with patch('services.voice_agent_service._execute', return_value={'notes': [], 'total': 0}):
            answer, _, _, _ = self.run_agent('查找笔记', [
                reply(call('search_notes', {})), error,
            ])
        self.assertIn('已完成：笔记查询', answer)
        self.assertIn('回复未完成', answer)
        self.assertIn('网络', answer)
        self.assertNotIn('Tool Calling', answer)

    def test_partial_save_does_not_claim_confirmation_or_queued_audio_has_executed(self):
        error = {'name': 'search_courses', **error_presentation(RuntimeError('private'))}
        answer = failure_reply([error], {'audio_note'}, {'save_note_result'}, [{
            'status': 'queued', 'original_filename': 'test.m4a',
        }])
        self.assertIn('确认后才会执行', answer)
        self.assertIn('即将开始转写', answer)
        self.assertIn('课程查询未完成', answer)
        self.assertNotIn('已保存', answer)
        self.assertNotIn('已完成：音频处理', answer)

    def test_api_error_boundary_sanitizes_technical_exceptions_and_preserves_status(self):
        from routes.voice_agent_routes import voice_agent_bp
        from services.agent_conversation_service import ConversationStore
        self.app.register_blueprint(voice_agent_bp)
        client = self.app.test_client()
        with client.session_transaction() as value:
            value.update(user_id='alice', username='alice')
        network_error = AgentError('Tool Calling private stack', 502)
        network_error.__cause__ = ConnectionError('private host')
        for error, expected in ((network_error, '网络'), (AgentError('ACL internals', 403), '权限'),
                                (AgentError('traceback open_note', 502), '稍后')):
            with self.subTest(error=error), \
                    patch('routes.voice_agent_routes.conversation_store', ConversationStore()), \
                    patch('routes.voice_agent_routes.rate_limiter.acquire'), \
                    patch('routes.voice_agent_routes.run_voice_agent', side_effect=error):
                response = client.post('/api/voice-agent/query', json={'text': '查找笔记'})
            self.assertEqual(response.status_code, error.status)
            data = response.get_json()
            self.assertFalse(data['success'])
            self.assertIn(expected, data['message'])
            self.assertNotIn('open_note', data['message'])
            self.assertNotIn('Tool Calling', data['message'])
            self.assertNotIn('private', data['message'])

    def test_explicit_permission_rejection_takes_precedence_over_nested_network_error(self):
        error = AgentError('internal ACL', 403)
        error.__cause__ = ConnectionError('private host')
        self.assertEqual(error_presentation(error)['message'], '你目前没有权限执行这个操作。')
        # Prose alone must never be evidence of a network or intent failure.
        unknown = error_presentation(RuntimeError('network error open_note'))['message']
        self.assertNotIn('网络', unknown)
        self.assertNotIn('没太理解', unknown)


if __name__ == '__main__':
    unittest.main()
