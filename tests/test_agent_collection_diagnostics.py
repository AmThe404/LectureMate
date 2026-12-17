"""Bounded query failures remain distinguishable, correlated and private."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from flask import Flask

from routes.voice_agent_routes import voice_agent_bp
from services.agent_conversation_service import ConversationStore
from services.agent_rate_limiter import AgentRateLimiter
from services.llm.openai_compatible_provider import LLMProviderError, OpenAICompatibleProvider
from services.voice_agent_service import run_voice_agent
from tests.test_voice_agent import FakeClient, reply, tool


class CollectionDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = 'diagnostics-test'
        self.app.register_blueprint(voice_agent_bp)
        self.client = self.app.test_client()
        with self.client.session_transaction() as state:
            state.update(user_id='alice', username='alice')
        self.store = ConversationStore()
        self.cid = self.store.create('alice')
        for target, kwargs in (
            ('routes.voice_agent_routes.conversation_store', {'new': self.store}),
            ('routes.voice_agent_routes.rate_limiter', {'new': AgentRateLimiter()}),
            ('routes.voice_agent_routes.action_store.list_conversation', {'return_value': []}),
            ('services.voice_agent_service.get_llm_service', {'return_value': SimpleNamespace(
                base_url='https://example.invalid', api_key='mock', model='mock')}),
        ):
            handle = patch(target, **kwargs)
            handle.start()
            self.addCleanup(handle.stop)

    def post(self, responses, text='查询课程'):
        provider = FakeClient(responses)
        with patch('routes.voice_agent_routes.run_voice_agent', side_effect=lambda text, user, **kwargs:
                   run_voice_agent(text, user, provider, **kwargs)):
            return self.client.post('/api/voice-agent/query', json={'text': text, 'conversation_id': self.cid})

    def test_call_budget_has_own_code_and_request_correlation(self):
        with self.assertLogs('services.voice_agent_service', level='WARNING') as captured:
            response = self.post([reply([tool('search_courses', {}, str(i)) for i in range(11)])])
        payload = response.get_json()
        self.assertFalse(payload['success'])
        self.assertEqual(payload['data']['code'], 'AGENT_CALL_LIMIT')
        self.assertIn('调用次数', payload['message'])
        request_id = payload['data']['request_id']
        self.assertEqual(response.headers['X-Agent-Request-ID'], request_id)
        events = [json.loads(line.split('AGENT_DIAG ', 1)[1]) for line in captured.output if 'AGENT_DIAG ' in line]
        self.assertTrue(all(event['request_id'] == request_id for event in events))
        self.assertIn('api_request_finished', [event['event'] for event in events])

    def test_round_budget_is_distinct_from_model_and_tool_failure(self):
        with patch('services.voice_agent_service._execute', return_value={'courses': [], 'total': 0}):
            response = self.post([reply([tool('search_courses', {}, str(i))]) for i in range(5)])
        self.assertEqual(response.get_json()['data']['code'], 'AGENT_ROUND_LIMIT')
        self.assertIn('轮数', response.get_json()['message'])

    def test_tool_failure_logs_type_call_id_duration_without_private_message(self):
        secret = 'private-cookie=secret-note-content'
        with patch('services.voice_agent_service._execute', side_effect=RuntimeError(secret)), \
                self.assertLogs('services.voice_agent_service', level='WARNING') as captured:
            response = self.post([reply([tool('search_courses', {}, 'failed-call')]), reply(content='成功')])
        self.assertEqual(response.status_code, 200)
        self.assertIn('业务查询', response.get_json()['data']['answer'])
        events = [json.loads(line.split('AGENT_DIAG ', 1)[1]) for line in captured.output if 'AGENT_DIAG ' in line]
        failures = [event for event in events if event['event'] == 'tool_failed']
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]['call_id'], 'failed-call')
        self.assertEqual(failures[0]['error_type'], 'RuntimeError')
        self.assertEqual(failures[0]['code'], 'AGENT_TOOL_FAILED')
        self.assertIn('elapsed_ms', failures[0])
        self.assertTrue(failures[0]['exception_chain'])
        self.assertNotIn(secret, '\n'.join(captured.output))
        self.assertNotIn(secret, json.dumps(response.get_json()))

    def test_api_unexpected_failure_is_safe_and_releases_conversation(self):
        with patch('routes.voice_agent_routes.run_voice_agent', side_effect=RuntimeError('private-api-token')):
            response = self.client.post('/api/voice-agent/query', json={'text': '查询课程', 'conversation_id': self.cid})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_json()['data']['code'], 'AGENT_REQUEST_FAILED')
        self.assertNotIn('private-api-token', response.get_data(as_text=True))
        self.assertFalse(self.store.snapshot('alice', self.cid)[1])

    def test_model_timeout_and_protocol_failure_keep_distinct_codes(self):
        for error, expected in ((httpx.ReadTimeout('private-provider-token'), 'LLM_TIMEOUT'),
                                (None, 'LLM_RESPONSE_INVALID')):
            client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
                create=Mock(side_effect=error, return_value={'choices': []}))))
            provider = OpenAICompatibleProvider('https://example.invalid', 'mock', 'mock', client_factory=lambda **_: client)
            with self.subTest(expected=expected), self.assertRaises(LLMProviderError) as caught:
                provider.generate_with_tools([], [])
            self.assertEqual(caught.exception.code, expected)

    def test_model_failure_has_user_feedback_and_safe_cause_diagnostics(self):
        error = LLMProviderError('private-model-payload', 'LLM_TIMEOUT')
        error.__cause__ = httpx.ReadTimeout('private-provider-token')
        with patch('services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools', side_effect=error), \
                self.assertLogs('services.voice_agent_service', level='WARNING') as captured:
            response = self.post([])
        payload = response.get_json()
        self.assertEqual(payload['data']['code'], 'LLM_TIMEOUT')
        self.assertIn('模型', payload['message'])
        self.assertIn('超时', payload['message'])
        events = [json.loads(line.split('AGENT_DIAG ', 1)[1]) for line in captured.output if 'AGENT_DIAG ' in line]
        failure = next(event for event in events if event['event'] == 'model_request_failed')
        self.assertEqual(failure['code'], 'LLM_TIMEOUT')
        self.assertEqual([item['type'] for item in failure['exception_chain']], ['LLMProviderError', 'ReadTimeout'])
        self.assertNotIn('private-model-payload', '\n'.join(captured.output))
        self.assertNotIn('private-provider-token', '\n'.join(captured.output))

    def test_oversized_tool_result_is_logged_as_failed_after_size_check(self):
        with patch('services.voice_agent_service._execute', return_value={'courses': [{'name': 'x' * 9000}]}), \
                self.assertLogs('services.voice_agent_service', level='WARNING') as captured:
            response = self.post([reply([tool('search_courses', {}, 'oversized')]), reply(content='已查完')])
        self.assertIn('查询结果太多', response.get_json()['data']['answer'])
        events = [json.loads(line.split('AGENT_DIAG ', 1)[1]) for line in captured.output if 'AGENT_DIAG ' in line]
        finished = next(event for event in events if event['event'] == 'tool_finished')
        self.assertFalse(finished['ok'])
        self.assertEqual(finished['code'], 'RESULT_TOO_LARGE')
