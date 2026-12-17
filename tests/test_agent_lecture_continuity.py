"""Three real query requests, compacted history and owner-bound Note storage."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_agent_note_processing import AgentNoteTestCase
from tests.test_agent_query_intent import QueryAccounts, lesson
from tests.test_voice_agent import FakeClient, reply, tool
from services.voice_agent_service import run_voice_agent
from services.storage_service import write_json_list
from utils.config import DATA_FILE


class LectureContinuityTests(unittest.TestCase):
    setUp_note = AgentNoteTestCase.setUp

    def setUp(self):
        self.setUp_note()
        self.client = self.app.test_client()
        with self.client.session_transaction() as state:
            state.update(user_id='alice', username='alice')
        self.accounts = QueryAccounts([lesson('older', '2026-10-10', '08:00:00'),
                                       lesson('latest', '2026-10-23', '14:00:00')])
        self.note.update(source_type='look', source={'account_id': 'owned', 'course_id': 'linear',
                                                   'lecture_id': 'latest', 'course_name': '线性代数'})
        write_json_list(DATA_FILE, [self.note])
        for target, value in (
            ('routes.voice_agent_routes.conversation_store', self.conversations),
            ('services.voice_agent_service.get_tongji_account_service', self.accounts),
            ('services.tongji_account_service.get_tongji_account_service', self.accounts),
            ('services.agent_resource_links.get_tongji_account_service', self.accounts),
            ('services.voice_agent_service.get_llm_service', SimpleNamespace(
                base_url='https://example.invalid', api_key='mock', model='mock')),
        ):
            p = (patch(target, value) if 'conversation_store' in target
                 else patch(target, return_value=value))
            p.start()
            self.addCleanup(p.stop)
        manifest = patch('services.voice_agent_service.read_manifest', return_value={
            'active_result': {'note_id': self.note['id']}, 'latest_attempt': {'status': 'completed'}})
        manifest.start()
        self.addCleanup(manifest.stop)

    def query(self, text, responses):
        provider = FakeClient(responses)
        with patch('routes.voice_agent_routes.run_voice_agent', side_effect=lambda text, user, **kw:
                   run_voice_agent(text, user, provider, **kw)):
            response = self.client.post('/api/voice-agent/query', json={'text': text, 'conversation_id': self.cid})
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()['data'], provider

    def test_latest_status_open_uses_compacted_identity_not_model_guess(self):
        self.query('最近一次课是什么？', [reply([tool('list_lectures', {
            'course_id': 'linear', 'time_scope': 'past', 'order': 'desc', 'limit': 1})]), reply(content='最近一次是矩阵课。')])
        data, provider = self.query('这节课有笔记吗', [reply([tool('get_lecture_status', {
            'course_id': 'linear', 'lecture_id': 'older'})]), reply(content='有可访问的笔记。')])
        self.assertIn('有', data['answer'])
        self.assertNotIn('换种说法', data['answer'])
        status = json.loads(provider.messages[-1][-1]['content'])
        self.assertEqual(status['lecture_id'], 'latest')
        self.assertEqual(status['note_id'], self.note['id'])
        data, _ = self.query('打开它的笔记', [reply([tool('open_note', {'note_id': 'model-guessed'})]), reply(content='已定位。')])
        self.assertEqual(data['navigation']['note_id'], self.note['id'])

    def test_multiple_lectures_require_selection_then_follow_selected_identity(self):
        self.query('列出课次', [reply([tool('list_lectures', {'course_id': 'linear'})]), reply(content='1. 第一讲\n2. 第二讲')])
        for text in ('这节课有笔记吗', '有笔记吗', '有没有笔记'):
            data, _ = self.query(text, [reply([tool('get_lecture_status', {
                'course_id': 'linear', 'lecture_id': 'latest'})]), reply(content='有笔记')])
            self.assertIsNone(data['navigation'])
            self.assertNotEqual(data['answer'], '有笔记')
            self.assertIn('课次', data['answer'])
            self.assertIn('选择', data['answer'])
            self.assertNotIn('稍后再试', data['answer'])
        data, provider = self.query('第二节课有笔记吗', [reply([tool('get_lecture_status', {
            'course_id': 'linear', 'lecture_id': 'older'})]), reply(content='有笔记')])
        self.assertEqual(json.loads(provider.messages[-1][-1]['content'])['lecture_id'], 'latest')

    def test_related_note_is_rechecked_after_deletion(self):
        self.query('最近一次课是什么', [reply([tool('list_lectures', {
            'course_id': 'linear', 'time_scope': 'past', 'limit': 1})]), reply(content='最近一节课。')])
        write_json_list(DATA_FILE, [{**self.note, 'note_state': 'deleted'}])
        data, _ = self.query('打开它的笔记', [reply([tool('open_note', {'note_id': self.note['id']})]), reply(content='已打开')])
        self.assertIsNone(data['navigation'])

    def test_explicit_note_target_takes_precedence_over_previous_lecture_focus(self):
        self.query('最近一次课是什么', [reply([tool('list_lectures', {
            'course_id': 'linear', 'time_scope': 'past', 'limit': 1})]), reply(content='最近一节课。')])
        write_json_list(DATA_FILE, [self.note, {'id': 'other-note', 'user_id': 'alice',
                                             'title': '另一篇笔记', 'source_type': 'manual', 'content': '正文'}])
        result, _ = self.query('这节课先放一边，打开笔记 other-note', [
            reply([tool('open_note', {'note_id': 'other-note'})]), reply(content='已定位。')])
        self.assertEqual(result['navigation']['note_id'], 'other-note')

    def test_status_resource_link_uses_executed_lecture_not_original_model_guess(self):
        self.query('最近一次课是什么', [reply([tool('list_lectures', {
            'course_id': 'linear', 'time_scope': 'past', 'limit': 1})]), reply(content='最近一节课。')])
        write_json_list(DATA_FILE, [])
        result, _ = self.query('这节课有笔记吗', [reply([tool('get_lecture_status', {
            'course_id': 'linear', 'lecture_id': 'older'})]), reply(content='没有笔记。')])
        self.assertIn('lecture_id=latest', result['links'][0]['href'])

    def test_reading_a_different_note_drops_previous_lecture_pronoun(self):
        self.query('最近一次课是什么', [reply([tool('list_lectures', {
            'course_id': 'linear', 'time_scope': 'past', 'limit': 1})]), reply(content='最近一节课。')])
        write_json_list(DATA_FILE, [self.note, {'id': 'other-note', 'user_id': 'alice',
                                             'title': '另一篇笔记', 'source_type': 'manual', 'content': '正文'}])
        self.query('读取笔记 other-note', [reply([tool('get_note_detail', {'note_id': 'other-note'})]),
                                        reply(content='已读取正文。')])
        result, _ = self.query('打开它的笔记', [reply([tool('open_note', {'note_id': self.note['id']})]),
                                            reply(content='已经打开。')])
        self.assertIsNone(result['navigation'])
