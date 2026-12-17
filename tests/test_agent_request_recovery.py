"""Capacity exhaustion after successful work must keep its recoverable receipt."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_agent_note_processing import AgentNoteTestCase
from tests.test_voice_agent import FakeClient, reply, tool
from services import voice_agent_service as agent
from services.agent_action_service import ActionStore, SaveNoteResultAction


class RequestRecoveryTests(unittest.TestCase):
    setUp_note = AgentNoteTestCase.setUp

    def setUp(self):
        self.setUp_note()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actions = ActionStore(Path(directory.name) / 'actions.json', {'save_note_result': SaveNoteResultAction()})
        self.addCleanup(self.actions.close)
        self.client = self.app.test_client()
        with self.client.session_transaction() as state:
            state.update(user_id='alice', username='alice')
        for target, value in [('routes.voice_agent_routes.conversation_store', self.conversations),
                              ('routes.voice_agent_routes.action_store', self.actions),
                              ('services.agent_action_service.action_store', self.actions)]:
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch('services.voice_agent_service.get_llm_service', return_value=SimpleNamespace(
            base_url='https://example.invalid', api_key='mock', model='mock'))
        p.start()
        self.addCleanup(p.stop)

    def query(self, responses, fail_after):
        provider = FakeClient(responses)
        execute = agent._execute
        def capacity(name, args, user, **kw):
            result = execute(name, args, user, **kw)
            if name == fail_after:
                agent._MAX_CONTEXT = 1
            return result
        with patch.object(agent, '_MAX_CONTEXT', 24000), patch.object(agent, '_execute', side_effect=capacity), \
             patch('services.ai_service.summarize_text', return_value={'summary': '概括事务'}), \
             patch('routes.voice_agent_routes.run_voice_agent', side_effect=lambda text, user, **kw:
                   agent.run_voice_agent(text, user, provider, **kw)):
            response = self.client.post('/api/voice-agent/query', json={'text': '概括当前笔记并保存结果',
                'conversation_id': self.cid, 'note_context': {'note_id': 'note-one'}})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertFalse(self.conversations.snapshot('alice', self.cid)[1])
        return response.get_json()['data']

    def test_generated_result_is_retained_when_followup_exceeds_context(self):
        result = self.query([reply([tool('process_note', {'operation': 'summarize'})])], 'process_note')
        self.assertIn('概括事务', result['answer'])
        self.assertEqual(len(self.conversations.visible_messages('alice', self.cid)), 2)

    def test_expired_request_starts_no_model_or_tools_and_releases_conversation(self):
        with patch.object(agent, '_MAX_REQUEST_SECONDS', 0), \
             patch('services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools') as model:
            response = self.client.post('/api/voice-agent/query', json={'text': '查询课程', 'conversation_id': self.cid})
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.get_json()['data']['code'], 'AGENT_TIMEOUT')
        self.assertFalse(self.conversations.snapshot('alice', self.cid)[1])
        model.assert_not_called()

    def test_tool_client_explicit_retry_setting_is_forwarded_to_sdk(self):
        from services.llm.openai_compatible_provider import OpenAICompatibleProvider
        with patch('openai.OpenAI') as sdk:
            OpenAICompatibleProvider('https://example.invalid', 'mock', 'mock', max_retries=0)._client()
        self.assertEqual(sdk.call_args.kwargs['max_retries'], 0)
        sdk.call_args.kwargs['http_client'].close()

    def test_created_proposal_survives_capacity_failure_without_duplicate_writes(self):
        result_id = [None]
        def first(**kwargs):
            if kwargs['messages'][-1]['role'] == 'user':
                return reply([tool('process_note', {'operation': 'summarize'})])
            import json
            result_id[0] = json.loads(kwargs['messages'][-1]['content'])['result_id']
            return reply([tool('save_note_result', {'result_id': result_id[0], 'mode': 'append'})])
        provider = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=first)))
        execute = agent._execute
        def capacity(name, args, user, **kw):
            value = execute(name, args, user, **kw)
            if name == 'save_note_result':
                agent._MAX_CONTEXT = 1
            return value
        with patch.object(agent, '_MAX_CONTEXT', 24000), patch.object(agent, '_execute', side_effect=capacity), \
             patch('services.ai_service.summarize_text', return_value={'summary': '概括事务'}), \
             patch('routes.voice_agent_routes.run_voice_agent', side_effect=lambda text, user, **kw:
                   agent.run_voice_agent(text, user, provider, **kw)):
            response = self.client.post('/api/voice-agent/query', json={'text': '概括当前笔记并保存结果',
                'conversation_id': self.cid, 'note_context': {'note_id': 'note-one'}})
        self.assertEqual(response.status_code, 200, response.get_json())
        actions = response.get_json()['data']['actions']
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]['status'], 'pending')
        self.assertIn('确认', response.get_json()['data']['answer'])
