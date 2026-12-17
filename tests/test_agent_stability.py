"""Request-to-reply stability gates; no live models or business writes."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

from routes.voice_agent_routes import voice_agent_bp
from services.agent_conversation_service import ConversationStore
from services.agent_rate_limiter import AgentRateLimiter
from tests.test_voice_agent import FakeClient, reply, tool
from services.voice_agent_service import run_voice_agent


class AgentStabilityTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = 'stability-test'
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
            ('routes.voice_agent_routes.links_from_turn', {'return_value': []}),
            ('services.voice_agent_service._agent_diag', {}),
            ('services.voice_agent_service.read_notes', {'return_value': []}),
            ('services.voice_agent_service.get_llm_service', {'return_value': SimpleNamespace(
                base_url='https://example.invalid', api_key='mock', model='mock')}),
        ):
            handle = patch(target, **kwargs)
            handle.start()
            self.addCleanup(handle.stop)

    def query(self, text, calls, answer, results=None):
        provider = FakeClient([reply(calls), reply(content=answer), reply(content=answer)])
        def execute(name, args, user, **kwargs):
            if name == 'get_assistant_help':
                return {'introduction': '请明确需要查询的资源。'}
            return (results or {}).get(name, {'courses': [], 'total': 0})
        with patch('services.voice_agent_service._execute', side_effect=execute) as execution, \
                patch('routes.voice_agent_routes.run_voice_agent', side_effect=lambda text, user, **kw:
                      run_voice_agent(text, user, provider, **kw)):
            response = self.client.post('/api/voice-agent/query', json={
                'text': text, 'conversation_id': self.cid})
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()['data']
        self.assertEqual(self.store.snapshot('alice', self.cid)[0][-1]['content'], data['answer'])
        return data, execution

    def test_denied_or_quoted_actions_preserve_successful_query(self):
        for text in ('不要删除，只查询课程', '不用重试，查询课程',
                     '查询名称包含“移动”的课程', '查询课程，删除操作怎么确认？',
                     '查询课程，不要重新生成', '查询课程，不要移动资源'):
            with self.subTest(text=text):
                data, _ = self.query(text, [tool('search_courses', {})], '课程查询结果。')
                self.assertEqual(data['answer'], '课程查询结果。')

    def test_affirmative_operation_without_receipt_is_not_claimed_complete(self):
        for text in ('请删除 n1，再查询课程', '把 n1 移动到 f1，查询课程',
                     '重试 t1，并查询课程', '重新生成结果，再查询课程'):
            with self.subTest(text=text):
                data, execution = self.query(text, [tool('search_courses', {})], '课程查询结果。')
                self.assertIn('未生成操作提案', data['answer'])
                self.assertEqual([call.args[0] for call in execution.call_args_list], ['search_courses'])

    def test_fabricated_execution_is_blocked_even_after_successful_read(self):
        for answer in ('已删除 note-1。', '已经移动笔记。', '已生成确认卡片。'):
            with self.subTest(answer=answer):
                data, _ = self.query('不要删除，只查询课程', [tool('search_courses', {})], answer)
                self.assertIn('未生成操作提案', data['answer'])
                self.assertEqual(data['actions'], [])

    def test_note_conditions_are_not_resource_targets(self):
        for text in ('查找音频相关笔记', '查找任务相关笔记', '查询通知相关笔记',
                     '查找标题包含“任务”的笔记', '列出标题包含“通知”的笔记',
                     '不要移动笔记，只查询课程'):
            with self.subTest(text=text):
                name = 'search_courses' if '查询课程' in text else 'search_notes'
                data, execution = self.query(text, [tool(name, {})], '正确查询结果。', {
                    'search_notes': {'notes': [], 'total': 0}})
                self.assertTrue(data['answer'].startswith('正确查询结果。'))
                if name == 'search_notes':
                    # A note query the tool answered now reports its verified
                    # result (I06-7); the target is still only the note search.
                    self.assertIn('没有找到匹配的笔记', data['answer'])
                self.assertEqual(execution.call_count, 1)

    def test_multi_resource_reads_require_each_requested_resource(self):
        results = {'search_notes': {'notes': [], 'total': 0},
                   'list_tasks': {'tasks': [], 'total': 0}}
        data, _ = self.query('查询笔记和任务', [tool('search_notes', {}, 'notes'),
                            tool('list_tasks', {}, 'tasks')], '没有笔记，也没有任务。', results)
        self.assertEqual(data['answer'], '没有笔记，也没有任务。')
        data, _ = self.query('查询笔记和任务', [tool('search_notes', {})], '没有任务。', results)
        self.assertNotEqual(data['answer'], '没有任务。')
        data, _ = self.query('查询笔记和任务', [tool('list_tasks', {})], '没有笔记。', results)
        self.assertNotEqual(data['answer'], '没有笔记。')

    def test_unrelated_read_does_not_ground_note_or_task_claims(self):
        for text in ('查询笔记', '查询音频任务', '查询通知'):
            with self.subTest(text=text):
                data, _ = self.query(text, [tool('search_courses', {})], '虚构的查询结果。')
                self.assertNotIn('虚构的查询结果', data['answer'])

    def test_teacher_and_task_queries_keep_both_results(self):
        data, _ = self.query('查询这门课程的教师，同时查询任务', [
            tool('search_courses', {}, 'courses'), tool('list_tasks', {}, 'tasks')],
            '教师为张老师，任务为空。', {
                'search_courses': {'courses': [{'id': 'c1', 'name': '课程', 'teacher': '张老师'}], 'total': 1},
                'list_tasks': {'tasks': [], 'total': 0}})
        self.assertEqual(data['answer'], '教师为张老师，任务为空。')
