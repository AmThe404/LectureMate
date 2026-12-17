import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, g, session

from services.agent_conversation_service import ConversationStore
from services.tongji_account_service import AccountNotFoundError
from services.voice_agent_service import (AgentError, _execute, _read_transcript_window,
                                          _remember_transcript_evidence, _transcript_evidence_answer,
                                          _validate, run_voice_agent)
from tests.test_agent_query_intent import QueryAccounts, lesson
from tests.test_voice_agent import FakeClient, reply, tool


class TranscriptFixture(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = 'transcript-test'
        context = app.test_request_context('/')
        context.push()
        self.addCleanup(context.pop)
        session.update(user_id='alice', username='alice')
        self.target = {'account_id': 'owned', 'course_id': 'linear', 'lecture_id': 'target'}
        self.note = {'id': 'published-note', 'user_id': 'alice', 'source_type': 'look',
                     'source': self.target, 'content': '本节课讲了矩阵的秩。'}
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        artifact = Path(folder.name) / 'transcript.json'
        artifact.write_text(json.dumps({'utterances': [
            {'transcript': '实验报告可以', 'start_time': 74000, 'end_time': 76000},
            {'transcript': '补交，周五之前发给我。', 'start_time': 76000, 'end_time': 79000},
        ]}, ensure_ascii=False), encoding='utf-8')
        accounts = QueryAccounts([lesson('target', '2026-10-23', '14:00:00'),
                                  lesson('other', '2026-10-22', '14:00:00')])
        self.accounts = accounts
        self.manifest = {'active_result': {'note_id': self.note['id']}}
        for key, kwargs in (
            ('services.voice_agent_service.get_tongji_account_service', {'return_value': accounts}),
            ('services.voice_agent_service.get_llm_service', {'return_value': SimpleNamespace(
                base_url='https://example.invalid', api_key='mock', model='mock')}),
            ('services.voice_agent_service.read_notes', {'return_value': [self.note]}),
            ('services.voice_agent_service.read_manifest', {'return_value': self.manifest}),
            ('services.voice_agent_service._agent_diag', {}),
            ('services.note_service.artifact_path', {'side_effect': lambda note, kind:
                                                         artifact if kind == 'transcript_json' else None}),
        ):
            handle = patch(key, **kwargs)
            handle.start()
            self.addCleanup(handle.stop)

    def ask(self, text, *responses):
        return run_voice_agent(text, 'alice', FakeClient(responses), return_turn=True)

    def ask_turn(self, store, conversation_id, text, *responses):
        """Run one turn through the conversation store like the API route does."""
        _, history = store.begin('alice', conversation_id)
        g.agent_transcript_context = store.transcript_context('alice', conversation_id)
        answer, turn = run_voice_agent(text, 'alice', FakeClient(responses), history=history,
                                       return_turn=True)
        store.finish('alice', conversation_id, turn,
                     transcript_context=getattr(g, 'agent_transcript_context', None))
        return answer, turn


class AgentLectureTranscriptTests(TranscriptFixture):
    def test_course_page_finds_timestamped_quote_missing_from_note(self):
        g.agent_note_context = {'note_id': self.note['id']}
        answer, turn = self.ask('笔记没写，老师在这节课上有没有说实验报告能补交？',
                                reply([tool('search_lecture_transcript', {'query': '可以补交'})]),
                                reply(content='提过。约 01:14，转写原文是「实验报告可以补交，周五之前发给我。」'))
        result = next(json.loads(m['content']) for m in turn if m['role'] == 'tool')
        self.assertIn('提过', answer)
        self.assertEqual(result['matches'], [
            {'start_seconds': 74.0, 'end_seconds': 79.0, 'text': '实验报告可以\n补交，周五之前发给我。'}
        ])
        self.assertEqual(result['lecture_id'], 'target')

    def test_no_hit_is_not_a_claim_that_teacher_never_said_it(self):
        answer, _ = self.ask('target 这节课老师提到换教室了吗？',
                             reply([tool('search_lecture_transcript', {**self.target, 'query': '换教室'})]),
                             reply(content='老师没有提到换教室。'))
        self.assertIn('转写中未找到', answer)
        self.assertNotIn('老师没有提到', answer)

    def test_missing_active_publication_is_not_a_no_hit(self):
        self.manifest.clear()
        with self.assertRaises(AgentError) as failure:
            _execute('search_lecture_transcript', {**self.target, 'query': '补交'}, 'alice')
        self.assertEqual(failure.exception.code, 'LECTURE_TRANSCRIPT_UNAVAILABLE')

    def test_model_must_not_choose_a_lecture_for_an_ambiguous_request(self):
        answer, turn = self.ask('老师有没有说实验报告能补交？',
                                reply([tool('search_lecture_transcript', {**self.target, 'query': '补交'})]),
                                reply(content='有。'))
        result = next(json.loads(m['content']) for m in turn if m['role'] == 'tool')
        self.assertEqual(result['code'], 'LECTURE_TRANSCRIPT_TARGET_REQUIRED')
        self.assertIn('课次', answer)

    def test_listing_only_one_of_multiple_lectures_does_not_resolve_target(self):
        _, turn = self.ask('老师有没有说实验报告能补交？',
                           reply([tool('list_lectures', {'course_id': 'linear', 'limit': 1}, 'list')]),
                           reply([tool('search_lecture_transcript', {**self.target, 'query': '补交'}, 'search')]),
                           reply(content='有。'))
        listed, searched = [json.loads(m['content']) for m in turn if m['role'] == 'tool']
        self.assertEqual(listed['total'], 2)
        self.assertNotIn('focus_lecture', listed)
        self.assertEqual(searched['code'], 'LECTURE_TRANSCRIPT_TARGET_REQUIRED')

    def test_search_uses_a_uniquely_selected_latest_lecture(self):
        answer, turn = self.ask('线性代数最近一次课上有没有提及实验报告补交？',
                                reply([tool('list_lectures', {
                                    'course_id': 'linear', 'time_scope': 'past', 'limit': 1}, 'list')]),
                                reply([tool('search_lecture_transcript', {
                                    **self.target, 'lecture_id': 'other', 'query': '补交'}, 'search')]),
                                reply(content='提过，约在 01:16。'))
        searched = next(json.loads(m['content']) for m in turn if m.get('tool_call_id') == 'search')
        self.assertEqual(searched['lecture_id'], 'target')
        self.assertIn('01:16', answer)

    def test_other_accounts_are_rejected_before_reading_the_transcript(self):
        with patch('services.voice_agent_service.load_note_transcript') as load:
            with self.assertRaises(AccountNotFoundError):
                _execute('search_lecture_transcript', {**self.target, 'account_id': 'other', 'query': '补交'}, 'alice')
            load.assert_not_called()

    def test_time_window_reads_the_current_note_without_a_keyword(self):
        g.agent_note_context = {'note_id': self.note['id']}
        answer, turn = self.ask('回放 74 到 79 秒这段时间老师讲了什么？',
                                reply([tool('read_lecture_transcript_window', {
                                    'start_seconds': 74, 'end_seconds': 79})]),
                                reply(content='约 01:14 老师说到实验报告可以补交，周五之前发给他。'))
        result = next(json.loads(m['content']) for m in turn if m['role'] == 'tool')
        self.assertEqual([row['text'] for row in result['segments']],
                         ['实验报告可以', '补交，周五之前发给我。'])
        self.assertEqual((result['start_seconds'], result['end_seconds']), (74.0, 79.0))
        self.assertEqual(result['note_id'], self.note['id'])
        self.assertEqual(result['lecture_id'], 'target')
        self.assertIsNone(result['next_start_seconds'])
        self.assertIn('01:14', answer)

    def test_open_ended_explanation_can_search_then_read_surrounding_transcript(self):
        g.agent_note_context = {'note_id': self.note['id']}
        answer, turn = self.ask('笔记里没写清楚，老师当时在课上是怎么解释补交的？',
                                reply([tool('search_lecture_transcript', {'query': '补交'}, 'search')]),
                                reply([tool('read_lecture_transcript_window', {
                                    'start_seconds': 70, 'end_seconds': 80}, 'window')]),
                                reply(content='约 01:16 的原话是「实验报告可以补交，周五之前发给我。」'))
        searched, window = [json.loads(m['content']) for m in turn if m['role'] == 'tool']
        self.assertIn('补交', searched['matches'][0]['text'])
        self.assertIn('实验报告可以', [row['text'] for row in window['segments']])
        self.assertIn('01:16', answer)
        self.assertNotIn('还没能核对原始转写', answer)

    def test_reading_the_transcript_without_a_keyword_is_grounded(self):
        g.agent_note_context = {'note_id': self.note['id']}
        answer, turn = self.ask('读取这节课的原始转写，我想获取更多信息。',
                                reply([tool('read_lecture_transcript_window', {'start_seconds': 0})]),
                                reply(content='开头先回顾上次内容，随后老师说到实验报告可以补交。'))
        result = next(json.loads(m['content']) for m in turn if m['role'] == 'tool')
        self.assertIn('实验报告可以', [row['text'] for row in result['segments']])
        self.assertNotIn('还没能核对原始转写', answer)
        self.assertIn('实验报告', answer)

    def test_window_requires_a_current_look_note(self):
        with self.assertRaises(AgentError) as failure:
            _execute('read_lecture_transcript_window', {}, 'alice')
        self.assertEqual(failure.exception.code, 'LECTURE_TRANSCRIPT_TARGET_REQUIRED')
        self.assertIn('当前页面', str(failure.exception))

    def test_window_cannot_be_retargeted_to_another_lecture(self):
        with self.assertRaises(AgentError) as failure:
            _validate('read_lecture_transcript_window', {**self.target})
        self.assertEqual(str(failure.exception), '工具参数不符合要求')

    def test_window_beyond_the_transcript_reports_an_empty_range(self):
        g.agent_note_context = {'note_id': self.note['id']}
        result = _execute('read_lecture_transcript_window', {'start_seconds': 5000}, 'alice')
        self.assertEqual(result['segments'], [])
        self.assertEqual(result['duration_seconds'], 79.0)
        self.assertIn('该时间段没有转写分段', result['notice'])

    def test_window_without_a_matching_publication_returns_no_transcript(self):
        self.manifest.clear()
        g.agent_note_context = {'note_id': self.note['id']}
        with self.assertRaises(AgentError) as failure:
            _execute('read_lecture_transcript_window', {}, 'alice')
        self.assertEqual(failure.exception.code, 'LECTURE_TRANSCRIPT_UNAVAILABLE')

    def test_current_note_window_never_asks_look(self):
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service._owned_resources',
                   side_effect=AssertionError('本地已发布转写不应依赖 Look 目录查询')):
            result = _execute('read_lecture_transcript_window',
                              {'start_seconds': 74, 'end_seconds': 79}, 'alice')
        self.assertEqual([row['text'] for row in result['segments']],
                         ['实验报告可以', '补交，周五之前发给我。'])
        self.assertEqual((result['start_seconds'], result['end_seconds']), (74.0, 79.0))

    def test_current_note_search_never_asks_look(self):
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service._owned_resources',
                   side_effect=AssertionError('本地已发布转写不应依赖 Look 目录查询')):
            result = _execute('search_lecture_transcript', {'query': '补交'}, 'alice')
        self.assertEqual(result['lecture_id'], 'target')
        self.assertIn('补交', result['matches'][0]['text'])

    def test_model_echoed_ids_still_use_the_local_transcript(self):
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service._owned_resources',
                   side_effect=AssertionError('本地已发布转写不应依赖 Look 目录查询')):
            result = _execute('search_lecture_transcript', {**self.target, 'query': '补交'}, 'alice')
        self.assertIn('补交', result['matches'][0]['text'])

    def test_current_note_read_keeps_the_account_boundary(self):
        g.agent_note_context = {'note_id': self.note['id']}
        with patch.object(self.accounts, 'get_owned_account', side_effect=AccountNotFoundError()), \
                patch('services.voice_agent_service.load_note_transcript') as load:
            with self.assertRaises(AccountNotFoundError):
                _execute('read_lecture_transcript_window', {}, 'alice')
            load.assert_not_called()

    def test_another_users_note_is_not_read_locally(self):
        foreign = {**self.note, 'user_id': 'bob'}
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.read_notes', return_value=[foreign]), \
                patch('services.voice_agent_service.load_note_transcript') as load:
            with self.assertRaises(AgentError) as failure:
                _execute('read_lecture_transcript_window', {}, 'alice')
            load.assert_not_called()
        self.assertEqual(failure.exception.code, 'LECTURE_TRANSCRIPT_TARGET_REQUIRED')

    def test_current_note_search_without_a_matching_publication_returns_no_transcript(self):
        self.manifest.clear()
        g.agent_note_context = {'note_id': self.note['id']}
        with self.assertRaises(AgentError) as failure:
            _execute('search_lecture_transcript', {'query': '补交'}, 'alice')
        self.assertEqual(failure.exception.code, 'LECTURE_TRANSCRIPT_UNAVAILABLE')

    def test_transcript_question_is_answered_when_look_is_unavailable(self):
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service._owned_resources',
                   side_effect=AssertionError('本地已发布转写不应依赖 Look 目录查询')):
            answer, turn = self.ask('笔记没写，老师当时在课上是怎么解释补交的？',
                                    reply([tool('search_lecture_transcript', {'query': '补交'})]),
                                    reply(content='约 01:14 老师说到实验报告可以补交，周五之前发给他。'))
        searched = next(json.loads(m['content']) for m in turn if m['role'] == 'tool')
        self.assertTrue(searched['ok'])
        self.assertIn('补交', searched['matches'][0]['text'])
        self.assertIn('01:14', answer)

    def test_whole_lecture_overview_is_read_without_look(self):
        note = {**self.note, 'analysis': {'class_analysis': {'topics': [
            {'title': '矩阵的秩', 'overview': '秩的定义与计算'}]}}}
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.read_notes', return_value=[note]), \
                patch('services.voice_agent_service._owned_resources',
                      side_effect=AssertionError('本地课堂概览不应依赖 Look 目录查询')):
            result = _execute('get_lecture_overview', {}, 'alice')
        self.assertEqual(result['note_id'], self.note['id'])
        self.assertEqual(result['lecture_id'], 'target')
        self.assertEqual(result['overview']['topics'][0]['title'], '矩阵的秩')

    def test_whole_lecture_overview_is_read_through_the_question_path(self):
        note = {**self.note, 'analysis': {'class_analysis': {'topics': [
            {'title': '矩阵的秩', 'overview': '秩的定义与计算'}]}}}
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.read_notes', return_value=[note]), \
                patch('services.voice_agent_service._owned_resources',
                      side_effect=AssertionError('本地课堂概览不应依赖 Look 目录查询')):
            answer, turn = self.ask(
                '结合原始转写，讲讲这节课的主线和重点例子。',
                reply([tool('get_lecture_overview', {}, 'overview')]),
                reply([tool('search_lecture_transcript', {'query': '补交'}, 'search')]),
                reply(content='主线是实验报告可以补交，见 01:14 的原话。'))
        overview, searched = [json.loads(m['content']) for m in turn if m['role'] == 'tool']
        self.assertTrue(overview['ok'])
        self.assertEqual(overview['note_id'], self.note['id'])
        self.assertEqual(overview['overview']['topics'][0]['title'], '矩阵的秩')
        self.assertTrue(searched['ok'])
        self.assertIn('01:14', answer)

    def test_overview_without_a_current_note_asks_for_a_target(self):
        self.assertEqual(_validate('get_lecture_overview', {}), {})
        with self.assertRaises(AgentError) as failure:
            _execute('get_lecture_overview', {}, 'alice')
        self.assertEqual(failure.exception.code, 'LECTURE_TARGET_REQUIRED')

    def test_excerpts_from_two_lectures_are_not_merged(self):
        evidence = []
        _remember_transcript_evidence(evidence, {'lecture_id': 'target', 'matches': [
            {'start_seconds': 74.0, 'end_seconds': 79.0, 'text': '实验报告可以补交。'}]})
        _remember_transcript_evidence(evidence, {'lecture_id': 'other', 'segments': [
            {'start_seconds': 74.0, 'end_seconds': 79.0, 'text': '实验报告可以补交。'}]})
        answer = _transcript_evidence_answer(evidence, '其余时间段的转写尚未读取。')
        self.assertEqual(len(evidence), 2)
        self.assertIn('来自不同课次', answer)
        self.assertIn('[课次 target 01:14]', answer)
        self.assertIn('[课次 other 01:14]', answer)


        g.agent_note_context = {'note_id': self.note['id']}
        batch = [tool('search_lecture_transcript', {'query': f'关键词{index}'}, f'x{index}')
                 for index in range(10)]
        answer, turn = self.ask('老师在这节课上是怎么解释补交的？',
                                reply([tool('search_lecture_transcript', {'query': '补交'}, 'hit')]),
                                reply(batch))
        self.assertIn('补交', answer)
        self.assertIn('01:16', answer)
        self.assertIn('尚未读取', answer)
        self.assertIn('已从这节课的原始转写中读到以下片段', answer)
        self.assertNotIn('来自不同课次', answer)
        self.assertNotIn('调用次数已达上限', answer)
        self.assertTrue(any(message['role'] == 'tool' for message in turn))

    def test_a_tool_free_answer_is_requested_before_showing_excerpts(self):
        g.agent_note_context = {'note_id': self.note['id']}
        batch = [tool('search_lecture_transcript', {'query': f'关键词{index}'}, f'x{index}')
                 for index in range(10)]
        client = FakeClient([
            reply([tool('search_lecture_transcript', {'query': '补交'}, 'hit')]),
            reply(batch),
            reply(content='根据已读片段，老师说明实验报告可以补交，周五之前发给他。'),
        ])
        answer, _ = run_voice_agent('老师在这节课上是怎么解释补交的？', 'alice', client, return_turn=True)
        self.assertEqual(answer, '根据已读片段，老师说明实验报告可以补交，周五之前发给他。')
        self.assertIn('不能再调用工具', client.messages[-1][-1]['content'])

    def test_whole_lecture_questions_are_told_to_use_the_overview_first(self):
        g.agent_note_context = {'note_id': self.note['id']}
        client = FakeClient([
            reply([tool('search_lecture_transcript', {'query': '补交'}, 'hit')]),
            reply(content='这节课的主线是补交要求。'),
        ])
        answer, _ = run_voice_agent('结合原始转写，讲讲这节课的主线和重点例子。', 'alice', client, return_turn=True)
        system = client.messages[0][0]['content']
        self.assertIn('整节课的主线', system)
        self.assertIn('get_lecture_overview', system)
        self.assertIn('不得用有限片段声称覆盖整节', system)
        self.assertIn('补交', answer)

    def test_dense_transcript_window_still_fits_the_tool_result_budget(self):
        dense = [{'text': '这一段转写比较长' * 4, 'start': index, 'end': index + 1}
                 for index in range(600)]
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}):
            answer, turn = self.ask('读取这节课 0 到 10 分钟的原始转写。',
                                    reply([tool('read_lecture_transcript_window',
                                                {'start_seconds': 0, 'end_seconds': 600})]),
                                    reply(content='已读取开头部分转写，后续可继续读取。'))
        result = next(json.loads(m['content']) for m in turn if m['role'] == 'tool')
        self.assertTrue(result['ok'])
        self.assertTrue(result['segments'])
        self.assertTrue(result['truncated'])
        self.assertIsInstance(result['next_start_seconds'], int)
        self.assertEqual(result['covered_until_seconds'], result['segments'][-1]['end_seconds'])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False)), 8000)
        self.assertIn('已读取', answer)

    def test_continuation_from_the_reported_second_keeps_every_segment(self):
        dense = [{'text': f'第{index}段' + '内容' * 12, 'start': index, 'end': index + 1}
                 for index in range(600)]
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}):
            _, first_turn = self.ask('读取这节课 0 到 10 分钟的原始转写。',
                                     reply([tool('read_lecture_transcript_window',
                                                 {'start_seconds': 0, 'end_seconds': 600})]),
                                     reply(content='先读到这里。'))
            first = next(json.loads(m['content']) for m in first_turn if m['role'] == 'tool')
            cursor = first['next_start_seconds']
            self.assertIsInstance(cursor, int)
            _, second_turn = self.ask('继续读取后面的原始转写。',
                                      reply([tool('read_lecture_transcript_window',
                                                  {'start_seconds': cursor, 'end_seconds': 600})]),
                                      reply(content='已继续读取。'))
        second = next(json.loads(m['content']) for m in second_turn if m['role'] == 'tool')
        self.assertTrue(second['ok'])
        self.assertIn(dense[len(first['segments'])]['text'],
                      [row['text'] for row in second['segments']])
        self.assertLessEqual(len(json.dumps(second, ensure_ascii=False)), 8000)

    def test_window_budget_covers_the_full_result_envelope(self):
        dense = [{'text': '这一段转写比较长' * 4, 'start': index, 'end': index + 1}
                 for index in range(700)]
        focus = {key: 'a' * 128 for key in ('account_id', 'course_id', 'lecture_id')}
        result = _read_transcript_window(dense, {'start_seconds': 0, 'end_seconds': 600},
                                         focus, 'b' * 32)
        self.assertTrue(result['segments'])
        self.assertTrue(result['truncated'])
        self.assertLessEqual(len(json.dumps({'ok': True, **result}, ensure_ascii=False)), 8000)

    def test_continuation_in_the_same_conversation_starts_at_the_first_unread_segment(self):
        dense = [{'text': f'第{index}段' + '内容' * 12, 'start': index, 'end': index + 1}
                 for index in range(600)]
        store = ConversationStore()
        conversation_id = store.create('alice')
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}):
            _, first_turn = self.ask_turn(
                store, conversation_id, '读取这节课 0 到 10 分钟的原始转写。',
                reply([tool('read_lecture_transcript_window',
                            {'start_seconds': 0, 'end_seconds': 600})]),
                reply(content='已读取开头部分，后面还可以继续读。'))
            first = next(json.loads(m['content']) for m in first_turn if m['role'] == 'tool')
            # The follow-up names no range: the saved cursor decides the position.
            _, second_turn = self.ask_turn(
                store, conversation_id, '继续读取。',
                reply([tool('read_lecture_transcript_window', {})]),
                reply(content='已继续读取后面的转写。'))
        second = next(json.loads(m['content']) for m in second_turn if m['role'] == 'tool')
        self.assertTrue(first['truncated'])
        self.assertTrue(second['ok'])
        self.assertEqual(second['segments'][0]['text'], dense[len(first['segments'])]['text'])
        self.assertGreater(second['segments'][0]['start_seconds'],
                           first['segments'][-1]['start_seconds'])

    def test_continuation_after_a_long_reply_does_not_hit_the_context_limit(self):
        dense = [{'text': f'第{index}段' + '内容' * 12, 'start': index, 'end': index + 1}
                 for index in range(600)]
        store = ConversationStore()
        conversation_id = store.create('alice')
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}):
            self.ask_turn(store, conversation_id, '读取这节课 0 到 10 分钟的原始转写。',
                          reply([tool('read_lecture_transcript_window',
                                      {'start_seconds': 0, 'end_seconds': 600})]),
                          reply(content='这一段说明' * 2000))
            answer, second_turn = self.ask_turn(
                store, conversation_id, '继续读取。',
                reply([tool('read_lecture_transcript_window', {})]),
                reply(content='已继续读取后面的转写。'))
        second = next(json.loads(m['content']) for m in second_turn if m['role'] == 'tool')
        self.assertTrue(second['ok'])
        self.assertTrue(second['segments'])
        self.assertIn('已继续读取', answer)

    def test_continuation_after_the_range_is_complete_reports_completion(self):
        short = [{'text': f'第{index}段', 'start': index * 10, 'end': (index + 1) * 10}
                 for index in range(60)]
        store = ConversationStore()
        conversation_id = store.create('alice')
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': short}):
            _, first_turn = self.ask_turn(store, conversation_id, '读取这节课 0 到 10 分钟的原始转写。',
                                          reply([tool('read_lecture_transcript_window',
                                                      {'start_seconds': 0, 'end_seconds': 600})]),
                                          reply(content='已读取该时间范围。'))
            first = next(json.loads(m['content']) for m in first_turn if m['role'] == 'tool')
            _, second_turn = self.ask_turn(store, conversation_id, '继续读取。',
                                           reply([tool('read_lecture_transcript_window', {})]),
                                           reply(content='该时间范围已经读完。'))
        second = next(json.loads(m['content']) for m in second_turn if m['role'] == 'tool')
        self.assertFalse(first['truncated'])
        self.assertEqual(second['segments'], [])
        self.assertIn('已读取完毕', second['notice'])

    def test_unreadable_single_segment_is_reported_in_the_notice(self):
        huge = [{'text': '长' * 9000, 'start': 0, 'end': 5}]
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': huge}):
            answer, turn = self.ask('读取这节课 0 到 10 分钟的原始转写。',
                                    reply([tool('read_lecture_transcript_window',
                                                {'start_seconds': 0, 'end_seconds': 600})]),
                                    reply(content='这一段转写过长，无法一次读取。'))
        result = next(json.loads(m['content']) for m in turn if m['role'] == 'tool')
        self.assertEqual(result['segments'], [])
        self.assertEqual(result['covered_until_seconds'], 0.0)
        self.assertEqual(result['next_start_seconds'], 0)
        self.assertIn('无法一次读取', result['notice'])
        self.assertIn('过长', answer)

    def test_rejected_page_does_not_move_the_saved_position(self):
        # The loop retries a page that overflows the request budget. A retry
        # must restart at the same segment, so the accepted page never skips.
        dense = [{'text': f'第{index}段' + '内容' * 12, 'start': index, 'end': index + 1}
                 for index in range(600)]
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}):
            first_state = {}
            first = _execute('read_lecture_transcript_window',
                             {'start_seconds': 0, 'end_seconds': 600}, 'alice',
                             read_state=first_state)
            self.assertIsNone(getattr(g, 'agent_transcript_context', None))
            retry_state = {}
            retry = _execute('read_lecture_transcript_window',
                             {'start_seconds': 0, 'end_seconds': 600}, 'alice',
                             result_budget=3000, read_state=retry_state)
        self.assertEqual(retry['segments'][0]['text'], first['segments'][0]['text'])
        self.assertLess(len(retry['segments']), len(first['segments']))
        self.assertEqual(retry_state['cursor'], len(retry['segments']))

    def test_shrunk_page_still_joins_the_next_continuation(self):
        dense = [{'text': f'第{index}段' + '内容' * 12, 'start': index, 'end': index + 1}
                 for index in range(600)]
        store = ConversationStore()
        conversation_id = store.create('alice')
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}), \
                patch('services.voice_agent_service._MAX_CONTEXT', 9000), \
                patch('services.voice_agent_service._window_result_budget', return_value=8000):
            _, first_turn = self.ask_turn(
                store, conversation_id, '读取这节课 0 到 10 分钟的原始转写。',
                reply([tool('read_lecture_transcript_window',
                            {'start_seconds': 0, 'end_seconds': 600})]),
                reply(content='先读到这里。'))
            first = next(json.loads(m['content']) for m in first_turn if m['role'] == 'tool')
            _, second_turn = self.ask_turn(
                store, conversation_id, '继续读取。',
                reply([tool('read_lecture_transcript_window', {})]),
                reply(content='已继续读取后面的转写。'))
        second = next(json.loads(m['content']) for m in second_turn if m['role'] == 'tool')
        self.assertTrue(first['truncated'])
        self.assertLessEqual(len(json.dumps({'ok': True, **first}, ensure_ascii=False)), 8000)
        self.assertEqual(second['segments'][0]['text'], dense[len(first['segments'])]['text'])

    def test_oversized_segment_keeps_the_same_position_for_the_next_attempt(self):
        huge = [{'text': '长' * 9000, 'start': 0, 'end': 5},
                {'text': '后面的内容', 'start': 605, 'end': 610}]
        g.agent_note_context = {'note_id': self.note['id']}
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': huge}):
            state = {}
            first = _execute('read_lecture_transcript_window',
                             {'start_seconds': 0, 'end_seconds': 600}, 'alice', read_state=state)
            self.assertEqual(first['segments'], [])
            self.assertEqual(state['cursor'], 0)
            g.agent_transcript_context = state
            second = _execute('read_lecture_transcript_window', {}, 'alice')
        self.assertEqual(second['unread_segment'], first['unread_segment'])
        self.assertIn('无法一次读取', second['notice'])

    def test_saved_position_from_another_note_requires_a_new_range(self):
        g.agent_note_context = {'note_id': self.note['id']}
        g.agent_transcript_context = {'note_id': 'other-note', 'fingerprint': 'other',
                                      'start_seconds': 0, 'end_seconds': 600, 'cursor': 3}
        with self.assertRaises(AgentError) as failure:
            _execute('read_lecture_transcript_window', {}, 'alice')
        self.assertEqual(failure.exception.code, 'TRANSCRIPT_RANGE_REQUIRED')
        from services.agent_feedback_service import error_presentation
        self.assertIn('重新指定', error_presentation(failure.exception)['message'])
        result = _execute('read_lecture_transcript_window', {'start_seconds': 0}, 'alice')
        self.assertTrue(result['segments'])

    def test_republished_transcript_does_not_reuse_the_saved_position(self):
        g.agent_note_context = {'note_id': self.note['id']}
        g.agent_transcript_context = {'note_id': self.note['id'], 'fingerprint': 'stale',
                                      'start_seconds': 0, 'end_seconds': 600, 'cursor': 3}
        with self.assertRaises(AgentError) as failure:
            _execute('read_lecture_transcript_window', {}, 'alice')
        self.assertEqual(failure.exception.code, 'TRANSCRIPT_RANGE_REQUIRED')

    def test_history_trimming_drops_whole_turns_only(self):
        from services.voice_agent_service import _drop_oldest_history
        messages = [{'role': 'system', 'content': 's'},
                    {'role': 'user', 'content': 'u1'},
                    {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'c1'}]},
                    {'role': 'tool', 'tool_call_id': 'c1', 'content': 'x' * 500},
                    {'role': 'assistant', 'content': 'a1'},
                    {'role': 'user', 'content': 'u2'},
                    {'role': 'assistant', 'content': 'a2'},
                    {'role': 'user', 'content': 'u3'}]
        turn_start = _drop_oldest_history(messages, 7, 300)
        self.assertEqual([message['role'] for message in messages],
                         ['system', 'system', 'user', 'assistant', 'user'])
        self.assertEqual(messages[turn_start]['content'], 'u3')
        self.assertIn('已省略', messages[1]['content'])


class RecordingProvider:
    """Stand-in for the OpenAI-compatible provider that records each request."""

    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []
        self.timeout = 30

    def generate_with_tools(self, messages, tools, *, tool_choice='auto', temperature=0):
        self.requests.append([dict(message) for message in messages])
        return next(self.replies)


class AgentTranscriptRouteBudgetTests(TranscriptFixture):
    def open_conversation(self):
        from app import create_app
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY='agent-transcript-route')
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id='alice', username='alice')
        return client

    def test_model_transcript_reads_keep_every_request_bounded(self):
        dense = [{'text': f'第{index}段' + '内容' * 12, 'start': index, 'end': index + 1}
                 for index in range(600)]
        provider = RecordingProvider([
            {'content': '', 'tool_calls': [{'id': 'c1', 'name': 'read_lecture_transcript_window',
                                            'arguments': {'start_seconds': 0, 'end_seconds': 600}}]},
            {'content': '已核对这段转写。', 'tool_calls': []},
            {'content': '', 'tool_calls': [{'id': 'c2', 'name': 'read_lecture_transcript_window',
                                            'arguments': {}}]},
            {'content': '已继续核对后面的转写。', 'tool_calls': []},
        ])
        client = self.open_conversation()
        store = ConversationStore()
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}), \
                patch('services.voice_agent_service.OpenAICompatibleProvider',
                      lambda *args, **kwargs: provider), \
                patch('services.agent_note_service.read_notes', return_value=[self.note]), \
                patch('services.tongji_account_service.get_tongji_account_service',
                      return_value=self.accounts), \
                patch('routes.voice_agent_routes.conversation_store', store), \
                patch('routes.voice_agent_routes.rate_limiter.acquire'):
            first = client.post('/api/voice-agent/query', json={
                'text': '老师在这节课 0 到 10 分钟的转写里有没有提到矩阵？',
                'note_context': {'note_id': self.note['id']}})
            self.assertEqual(first.status_code, 200, first.get_json())
            conversation_id = first.get_json()['data']['conversation_id']
            second = client.post('/api/voice-agent/query', json={
                'text': '老师在这节课 0 到 10 分钟的转写里后面还有没有提到矩阵？',
                'conversation_id': conversation_id,
                'note_context': {'note_id': self.note['id']}})
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertEqual(len(provider.requests), 4)
        for messages in provider.requests:
            self.assertLessEqual(len(json.dumps(messages, ensure_ascii=False)), 24000)
            for message in messages:
                if message['role'] == 'tool':
                    self.assertLessEqual(len(message['content']), 8000)
        first_page = json.loads(next(m for m in provider.requests[1] if m['role'] == 'tool')['content'])
        second_page = json.loads([m for m in provider.requests[3] if m['role'] == 'tool'][-1]['content'])
        self.assertTrue(first_page['truncated'])
        self.assertEqual(second_page['segments'][0]['text'],
                         dense[len(first_page['segments'])]['text'])

    def test_explicit_read_and_continuation_never_call_the_model(self):
        dense = [{'text': f'第{index}段' + '内容' * 12, 'start': index, 'end': index + 1}
                 for index in range(600)]
        provider = RecordingProvider([])
        client = self.open_conversation()
        store = ConversationStore()
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}), \
                patch('services.voice_agent_service.OpenAICompatibleProvider',
                      lambda *args, **kwargs: provider), \
                patch('services.agent_note_service.read_notes', return_value=[self.note]), \
                patch('services.tongji_account_service.get_tongji_account_service',
                      return_value=self.accounts), \
                patch('routes.voice_agent_routes.conversation_store', store), \
                patch('routes.voice_agent_routes.rate_limiter.acquire'):
            first = client.post('/api/voice-agent/query', json={
                'text': '读取这节课 0 到 10 分钟的原始转写。',
                'note_context': {'note_id': self.note['id']}})
            self.assertEqual(first.status_code, 200, first.get_json())
            conversation_id = first.get_json()['data']['conversation_id']
            saved = store.transcript_context('alice', conversation_id)
            second = client.post('/api/voice-agent/query', json={
                'text': '继续读取。', 'conversation_id': conversation_id,
                'note_context': {'note_id': self.note['id']}})
        self.assertEqual(second.status_code, 200, second.get_json())
        self.assertEqual(provider.requests, [])
        first_answer = first.get_json()['data']['answer']
        second_answer = second.get_json()['data']['answer']
        self.assertIn('已读取回放 00:00', first_answer)
        self.assertIn(dense[0]['text'], first_answer)
        self.assertIn('继续读取', first_answer)
        self.assertEqual((saved['start_seconds'], saved['end_seconds']), (0, 600))
        self.assertEqual(saved['cursor'], first_answer.count('\n['))
        self.assertIn(dense[saved['cursor']]['text'], second_answer)
        self.assertNotIn(dense[0]['text'], second_answer)

    def test_a_capped_range_continues_into_the_rest_of_the_requested_window(self):
        # Ten-second segments keep a full ten-minute page inside one result.
        dense = [{'text': f'第{index}段', 'start': index * 10, 'end': index * 10 + 10}
                 for index in range(120)]
        client = self.open_conversation()
        store = ConversationStore()
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}), \
                patch('services.agent_note_service.read_notes', return_value=[self.note]), \
                patch('services.tongji_account_service.get_tongji_account_service',
                      return_value=self.accounts), \
                patch('routes.voice_agent_routes.conversation_store', store), \
                patch('routes.voice_agent_routes.rate_limiter.acquire'):
            first = client.post('/api/voice-agent/query', json={
                'text': '读取这节课 0 到 20 分钟的原始转写。',
                'note_context': {'note_id': self.note['id']}})
            self.assertEqual(first.status_code, 200, first.get_json())
            conversation_id = first.get_json()['data']['conversation_id']
            saved = store.transcript_context('alice', conversation_id)
            second = client.post('/api/voice-agent/query', json={
                'text': '继续读取。', 'conversation_id': conversation_id,
                'note_context': {'note_id': self.note['id']}})
        self.assertEqual(second.status_code, 200, second.get_json())
        first_answer = first.get_json()['data']['answer']
        second_answer = second.get_json()['data']['answer']
        # The first page stops at the 10 minute cap but keeps the rest of the
        # requested range, so the promised continuation is not empty.
        self.assertEqual((saved['start_seconds'], saved['end_seconds']), (600, 1200))
        self.assertIn('可读后面的内容', first_answer)
        # The continuation delivers the rest of the requested window instead of
        # reporting completion right after promising more content.
        self.assertIn('已读取回放 10:00 到 20:00', second_answer)
        self.assertIn(dense[60]['text'], second_answer)
        self.assertIn(dense[119]['text'], second_answer)

    def test_current_note_continuation_is_not_blocked_by_a_look_timeout(self):
        from services.look_service import LookTimeoutError

        dense = [{'text': f'第{index}段' + '内容' * 12, 'start': index, 'end': index + 1}
                 for index in range(600)]
        client = self.open_conversation()
        store = ConversationStore()
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}), \
                patch('services.agent_note_service.read_notes', return_value=[self.note]), \
                patch('services.tongji_account_service.get_tongji_account_service',
                      return_value=self.accounts), \
                patch('routes.voice_agent_routes.conversation_store', store), \
                patch('routes.voice_agent_routes.rate_limiter.acquire'):
            first = client.post('/api/voice-agent/query', json={
                'text': '读取这节课 0 到 10 分钟的原始转写。',
                'note_context': {'note_id': self.note['id']}})
            self.assertEqual(first.status_code, 200, first.get_json())
            conversation_id = first.get_json()['data']['conversation_id']
            saved = store.transcript_context('alice', conversation_id)
            self.assertTrue(0 < saved['cursor'] < 600)
            with patch('services.voice_agent_service._owned_resources',
                       side_effect=LookTimeoutError('同济 Look 响应超时，请稍后重试')):
                continued = client.post('/api/voice-agent/query', json={
                    'text': '继续读取。', 'conversation_id': conversation_id,
                    'note_context': {'note_id': self.note['id']}})
        self.assertEqual(continued.status_code, 200, continued.get_json())
        answer = continued.get_json()['data']['answer']
        self.assertIn(dense[saved['cursor']]['text'], answer)
        self.assertNotIn(dense[0]['text'], answer)
        self.assertGreater(store.transcript_context('alice', conversation_id)['cursor'], saved['cursor'])

    def test_look_timeout_during_a_cross_lecture_search_is_reported_as_upstream(self):
        from services.look_service import LookTimeoutError

        provider = RecordingProvider([
            {'content': '', 'tool_calls': [{'id': 'c1', 'name': 'search_lecture_transcript',
                                            'arguments': {**self.target, 'lecture_id': 'other',
                                                          'query': '补交'}}]},
            {'content': '未能核实。', 'tool_calls': []},
        ])
        client = self.open_conversation()
        store = ConversationStore()
        with patch('services.voice_agent_service.OpenAICompatibleProvider',
                   lambda *args, **kwargs: provider), \
                patch('services.agent_note_service.read_notes', return_value=[self.note]), \
                patch('services.tongji_account_service.get_tongji_account_service',
                      return_value=self.accounts), \
                patch('services.voice_agent_service._owned_resources',
                      side_effect=LookTimeoutError('同济 Look 响应超时，请稍后重试')), \
                patch('routes.voice_agent_routes.conversation_store', store), \
                patch('routes.voice_agent_routes.rate_limiter.acquire'):
            response = client.post('/api/voice-agent/query', json={
                'text': '课次 other 的原始转写里有没有提到补交？'})
        self.assertEqual(response.status_code, 200, response.get_json())
        result = json.loads(next(m for m in provider.requests[1] if m['role'] == 'tool')['content'])
        self.assertFalse(result['ok'])
        self.assertEqual(result['code'], 'LOOK_TIMEOUT')
        self.assertIn('Look 响应超时', response.get_json()['data']['answer'])

    def test_a_failed_turn_does_not_persist_an_advanced_position(self):
        from services.look_service import LookTimeoutError

        dense = [{'text': f'第{index}段' + '内容' * 12, 'start': index, 'end': index + 1}
                 for index in range(600)]
        client = self.open_conversation()
        store = ConversationStore()

        def advance_then_fail(*args, **kwargs):
            g.agent_transcript_context = {**g.agent_transcript_context, 'cursor': 999}
            raise LookTimeoutError('同济 Look 响应超时，请稍后重试')

        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}), \
                patch('services.agent_note_service.read_notes', return_value=[self.note]), \
                patch('services.tongji_account_service.get_tongji_account_service',
                      return_value=self.accounts), \
                patch('routes.voice_agent_routes.conversation_store', store), \
                patch('routes.voice_agent_routes.rate_limiter.acquire'):
            first = client.post('/api/voice-agent/query', json={
                'text': '读取这节课 0 到 10 分钟的原始转写。',
                'note_context': {'note_id': self.note['id']}})
            self.assertEqual(first.status_code, 200, first.get_json())
            conversation_id = first.get_json()['data']['conversation_id']
            saved = store.transcript_context('alice', conversation_id)
            self.assertTrue(0 < saved['cursor'] < 600)
            with patch('routes.voice_agent_routes.run_voice_agent', side_effect=advance_then_fail):
                failed = client.post('/api/voice-agent/query', json={
                    'text': '继续读取。', 'conversation_id': conversation_id,
                    'note_context': {'note_id': self.note['id']}})
        self.assertEqual(failed.status_code, 504, failed.get_json())
        self.assertEqual(store.transcript_context('alice', conversation_id), saved)

    def test_unfinished_turn_keeps_the_saved_read_position(self):
        dense = [{'text': f'第{index}段' + '内容' * 12, 'start': index, 'end': index + 1}
                 for index in range(600)]
        provider = RecordingProvider([
            {'content': '', 'tool_calls': [{'id': f'c{index}', 'name': 'read_lecture_transcript_window',
                                            'arguments': {}}]} for index in range(6)])
        client = self.open_conversation()
        store = ConversationStore()
        with patch('services.voice_agent_service.load_note_transcript',
                   return_value={'transcript': '', 'transcript_segments': dense}), \
                patch('services.voice_agent_service.OpenAICompatibleProvider',
                      lambda *args, **kwargs: provider), \
                patch('services.agent_note_service.read_notes', return_value=[self.note]), \
                patch('services.tongji_account_service.get_tongji_account_service',
                      return_value=self.accounts), \
                patch('routes.voice_agent_routes.conversation_store', store), \
                patch('routes.voice_agent_routes.rate_limiter.acquire'):
            first = client.post('/api/voice-agent/query', json={
                'text': '老师在这节课 0 到 10 分钟的转写里有没有提到矩阵？',
                'note_context': {'note_id': self.note['id']}})
            # The budget runs out before the model can answer, so the turn
            # delivers the pages it already read instead of a bare error.
            self.assertEqual(first.status_code, 200, first.get_json())
            self.assertIn('尚未读取', first.get_json()['data']['answer'])
            self.assertIn(dense[0]['text'], first.get_json()['data']['answer'])
            self.assertTrue(store._items)
            # A failed turn leaves no saved position: the advanced page read was
            # dropped, so the next continue request asks for a range again.
            self.assertTrue(all(not item.get('transcript_context')
                                for item in store._items.values()))
            conversation_id = store.create('alice')
            follow = client.post('/api/voice-agent/query', json={
                'text': '继续读取。', 'conversation_id': conversation_id,
                'note_context': {'note_id': self.note['id']}})
        self.assertEqual(follow.status_code, 200, follow.get_json())
        self.assertIn('还没有保存的转写读取位置', follow.get_json()['data']['answer'])
