"""Credential failures must not silently change the context's receiving provider."""

import unittest
from unittest.mock import patch

from flask import Flask, session

from services.llm.llm_service import LLMServiceError, background_llm_connection, get_llm_service


class AgentLLMConfigFailureTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = 'config-failure-test'
        self.connection = {'provider': 'custom', 'base_url': 'https://worker.example/v1',
                           'model': 'worker-model', 'api_key': 'worker-key', 'temperature': 0.4}

    def test_logged_in_config_failure_raises_safe_error_without_environment_fallback(self):
        with self.app.test_request_context():
            session.update(user_id='alice', username='alice')
            with patch('services.llm_settings_service.get_llm_settings_service',
                       side_effect=RuntimeError('keyring secret=private-secret /private/path')), \
                    patch('services.llm.llm_service.OpenAICompatibleProvider') as provider, \
                    self.assertRaises(LLMServiceError) as caught:
                get_llm_service()
            self.assertEqual(caught.exception.status_code, 503)
            self.assertIn('模型配置', str(caught.exception))
            self.assertNotIn('private-secret', str(caught.exception))
            self.assertNotIn('/private/path', str(caught.exception))
            provider.assert_not_called()

    def test_headless_explicit_and_background_connections_do_not_read_user_credentials(self):
        with patch('services.llm_settings_service.get_llm_settings_service',
                   side_effect=AssertionError('Credentials must not be read')):
            with patch.dict('os.environ', {'LLM_BASE_URL': 'https://environment.example/v1',
                                         'LLM_MODEL': 'environment-model', 'LLM_API_KEY': 'environment-key'}):
                self.assertEqual(get_llm_service().model, 'environment-model')
            with self.app.test_request_context():
                session.update(user_id='alice', username='alice')
                self.assertEqual(get_llm_service(self.connection).model, 'worker-model')
                with background_llm_connection(self.connection):
                    self.assertEqual(get_llm_service().api_key, 'worker-key')

    def test_agent_query_returns_recoverable_configuration_error_without_provider_call(self):
        from app import create_app
        from services.agent_conversation_service import ConversationStore
        from services.agent_rate_limiter import AgentRateLimiter
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY='agent-config-query-test')
        client = app.test_client()
        with client.session_transaction() as identity:
            identity.update(user_id='alice', username='alice')
        with patch('routes.voice_agent_routes.conversation_store', ConversationStore()), \
                patch('routes.voice_agent_routes.rate_limiter', AgentRateLimiter()), \
                patch('services.llm_settings_service.get_llm_settings_service',
                      side_effect=RuntimeError('keyring secret=private-secret')), \
                patch('services.voice_agent_service.OpenAICompatibleProvider') as provider:
            response = client.post('/api/voice-agent/query', json={'text': '你好'})
        self.assertEqual(response.status_code, 503, response.get_json())
        self.assertEqual(response.get_json()['data']['code'], 'LLM_CONFIG_UNAVAILABLE')
        self.assertNotIn('private-secret', response.get_data(as_text=True))
        provider.assert_not_called()
