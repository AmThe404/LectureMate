"""Look processing proposals retain real admission, ActionStore and Task storage.

The provider chooses scripted tools; these tests do not claim real LLM selection.
Look membership and the worker enqueue boundary are the only external fakes.
"""
import json
import shutil
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_agent_regeneration as regeneration
from tests.test_voice_agent import FakeClient, reply, tool


class LectureProcessingActionTests(unittest.TestCase):
    conversation = regeneration.RegenerateActionTests.conversation
    headers = regeneration.RegenerateActionTests.headers

    def setUp(self):
        from services import agent_action_service as actions
        from services import processing_task_runtime
        handlers = dict(actions.action_store.handlers)
        self.real_enqueue = processing_task_runtime.enqueue_processing_task
        regeneration.RegenerateActionTests.setUp(self)
        self.store.handlers.update({name: handlers[name] for name in
                                   ('process_lecture', 'reprocess_lecture')})
        self.replay_status = 'AVAILABLE'
        self.lectures = [{'id': 'lecture', 'title': '2026-10-26 第1-2节',
                          'date': '2026-10-26', 'start_time': '08:00:00',
                          'end_time': '09:35:00', 'replay_status': 'AVAILABLE',
                          'has_replay': True}]
        self.manager.get_courses = lambda u, a: ([{'id': 'course', 'name': '线性代数B'}]
                                                if self.course else [])
        self.manager.call = lambda u, a, fn: fn(SimpleNamespace(
            get_lectures=lambda c: [{**item, 'replay_status': self.replay_status,
                                    'has_replay': self.replay_status == 'AVAILABLE'}
                                   for item in self.lectures] if self.lecture else []))
        for target, value in (
            ('services.voice_agent_service.get_tongji_account_service', self.manager),
            ('services.agent_resource_links.get_tongji_account_service', self.manager),
            ('services.voice_agent_service.get_processing_task_service', self.service),
            ('services.voice_agent_service.get_llm_service', SimpleNamespace(
                base_url='https://example.invalid', api_key='fake', model='fake')),
        ):
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        from services.agent_rate_limiter import AgentRateLimiter
        p = patch('routes.voice_agent_routes.rate_limiter', AgentRateLimiter())
        p.start()
        self.addCleanup(p.stop)
        self.cid = self.conversation()

    def empty(self, keep_inputs=False):
        from services import note_service
        from services.storage_service import write_json_list
        write_json_list(note_service.DATA_FILE, [])
        (self.output / 'manifest.json').unlink()
        if not keep_inputs:
            shutil.rmtree(self.generation)

    def ask(self, text, name, args, answer='已完成。'):
        from services.voice_agent_service import run_voice_agent
        provider = FakeClient([reply([tool(name, args)]), reply(content=answer)])
        with patch('routes.voice_agent_routes.run_voice_agent', side_effect=
                   lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)):
            response = self.client.post('/api/voice-agent/query', json={
                'text': text, 'conversation_id': self.cid})
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()['data'], provider

    def focus(self):
        return self.ask('最新一次课次是什么时候', 'list_lectures', {
            'account_id': 'account', 'course_id': 'course', 'time_scope': 'past',
            'order': 'desc', 'limit': 1}, '2026-10-26 08:00–09:35。')

    def proposal(self, name='process_lecture', text='需要'):
        self.focus()
        data, provider = self.ask(text, name, dict(self.source))
        pending = [item for item in data['actions'] if item['status'] == 'pending']
        self.assertEqual(len(pending), 1, data['answer'])
        action = pending[0]
        self.assertEqual((action['type'], action['status']), (name, 'pending'))
        self.assertEqual(action['resources'], self.source)
        return action

    def confirm(self, action, headers=None):
        return self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm",
                                headers=headers or self.headers(self.cid))

    def test_four_turn_first_process_requires_card_and_confirmation_is_idempotent(self):
        self.empty()
        self.ask('查询线性代数B', 'search_courses', {'query': '线性代数B'}, '找到了课程。')
        self.focus()
        data, provider = self.ask('最新一次课次有没有对应的笔记',
                                  'get_lecture_status', self.source,
                                  '尚未处理，是否需要生成笔记？')
        status = next(json.loads(m['content']) for m in reversed(provider.messages[-1])
                      if m.get('role') == 'tool')
        self.assertEqual((status['processing_status'], status['note_status']),
                         ('not_started', 'absent'))
        data, provider = self.ask('需要', 'process_lecture', dict(self.source), '笔记已生成。')
        self.assertEqual(len(data['actions']), 1, data['answer'])
        action = data['actions'][0]
        self.assertEqual((action['type'], action['status']), ('process_lecture', 'pending'))
        self.assertNotIn('笔记已生成', data['answer'])
        self.assertEqual(self.service.list_owned(self.owner), [])
        self.assertEqual(self.enqueued, [])
        confirmed = self.confirm(action)
        self.assertEqual(confirmed.status_code, 200, confirmed.get_json())
        result = confirmed.get_json()['data']['result']
        self.assertEqual((result['operation'], result['status']), ('process', 'queued'))
        task = self.service.get(result['task_id'])
        self.assertEqual(task['source'], self.source)
        self.assertEqual(self.confirm(action).get_json(), confirmed.get_json())
        self.assertEqual(len(self.service.list_owned(self.owner)), 1)
        self.assertEqual(self.enqueued, [result['task_id']])

    def test_explicit_reprocess_retains_distinct_operation_and_cost_confirmation(self):
        action = self.proposal('reprocess_lecture', '请从头重新获取并转写这次课')
        self.assertEqual(self.service.list_owned(self.owner), [])
        self.assertEqual(self.enqueued, [])
        self.assertIn('线性代数B', action['title'])
        response = self.confirm(action)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()['data']['result']['operation'], 'reprocess')
        self.assertEqual(len(self.enqueued), 1)

    def test_cancelled_action_never_creates_a_task(self):
        self.empty()
        action = self.proposal()
        response = self.client.post(f"/api/voice-agent/actions/{action['action_id']}/cancel",
                                    headers=self.headers(self.cid))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['data']['status'], 'cancelled')
        self.assertEqual(self.confirm(action).status_code, 409)
        self.assertEqual(self.service.list_owned(self.owner), [])
        self.assertEqual(self.enqueued, [])

    def test_expired_action_never_creates_a_task(self):
        self.empty()
        action = self.proposal()
        headers = self.headers(self.cid)
        self.store.clock = lambda: action['expires_at'] + 1
        response = self.confirm(action, headers)
        self.assertEqual(response.status_code, 409)
        self.assertIn('过期', response.get_json()['message'])
        self.assertEqual(self.service.list_owned(self.owner), [])
        self.assertEqual(self.enqueued, [])

    def test_new_active_task_between_proposal_and_confirmation_blocks_duplicate(self):
        self.empty()
        action = self.proposal()
        existing, _ = self.service.create_or_get_active(self.owner, self.source)
        response = self.confirm(action)
        self.assertEqual(response.status_code, 409)
        self.assertIn('任务', response.get_json()['message'])
        self.assertEqual([t['id'] for t in self.service.list_owned(self.owner)], [existing['id']])
        self.assertEqual(self.enqueued, [])

    def test_queued_and_running_tasks_are_not_offered_as_first_processing(self):
        self.empty()
        existing, _ = self.service.create_or_get_active(self.owner, self.source)
        self.focus()
        for status in ('queued', 'running'):
            if status == 'running':
                self.service.transition(existing['id'], status)
            data, _ = self.ask('开始处理这节课', 'process_lecture', dict(self.source))
            self.assertEqual(data['actions'], [])
            self.assertIn('任务', data['answer'])
            self.assertEqual(len(self.service.list_owned(self.owner)), 1)
            self.assertEqual(self.enqueued, [])

    def test_partial_transcript_without_published_result_does_not_use_regeneration(self):
        self.empty(keep_inputs=True)
        self.focus()
        data, _ = self.ask('重新生成这次课的笔记', 'regenerate_lecture_note', dict(self.source))
        self.assertEqual(data['actions'], [])
        self.assertNotIn('请稍后再试', data['answer'])
        action = self.proposal()
        response = self.confirm(action)
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()['data']['result']['operation'], 'process')

    def test_published_note_is_not_eligible_for_first_processing(self):
        self.focus()
        data, _ = self.ask('生成这节课的笔记', 'process_lecture', dict(self.source))
        self.assertEqual(data['actions'], [])
        self.assertEqual(self.service.list_owned(self.owner), [])
        self.assertEqual(self.enqueued, [])
        self.assertNotIn('请稍后再试', data['answer'])

    def assert_terminal_task_requires_retry(self, status):
        self.empty()
        task, _ = self.service.create_or_get_active(self.owner, self.source)
        self.service.transition(task['id'], 'running')
        self.service.transition(task['id'], status)
        self.focus()
        data, _ = self.ask('开始处理这次课', 'process_lecture', dict(self.source))
        self.assertEqual(data['actions'], [])
        self.assertIn('重试', data['answer'])
        self.assertEqual(len(self.service.list_owned(self.owner)), 1)
        self.assertEqual(self.enqueued, [])

    def test_failed_task_requires_retry_instead_of_new_process(self):
        self.assert_terminal_task_requires_retry('failed')

    def test_interrupted_task_requires_retry_instead_of_new_process(self):
        self.assert_terminal_task_requires_retry('interrupted')

    def test_access_and_replay_changes_are_rechecked_on_confirmation(self):
        self.empty()
        for field, value in (('lecture', False), ('bound', False),
                             ('replay_status', 'UNAVAILABLE')):
            action = self.proposal()
            previous = getattr(self, field)
            setattr(self, field, value)
            response = self.confirm(action)
            self.assertIn(response.status_code, (403, 404, 409))
            self.assertNotIn('请稍后再试', response.get_json()['message'])
            self.assertEqual(self.service.list_owned(self.owner), [])
            self.assertEqual(self.enqueued, [])
            setattr(self, field, previous)

    def test_short_reply_cannot_use_another_valid_lecture_or_ambiguous_history(self):
        self.empty()
        self.focus()
        self.lectures.append({**self.lectures[0], 'id': 'other', 'title': '其他课次'})
        data, _ = self.ask('需要', 'process_lecture', {**self.source, 'lecture_id': 'other'})
        self.assertEqual(data['actions'], [])
        self.assertEqual(self.service.list_owned(self.owner), [])
        self.cid = self.conversation()
        self.ask('列出这门课程全部课次', 'list_lectures', {
            'account_id': 'account', 'course_id': 'course'})
        data, _ = self.ask('开始吧', 'process_lecture', dict(self.source))
        self.assertEqual(data['actions'], [])
        self.assertEqual(self.enqueued, [])

    def test_natural_language_confirmation_does_not_execute_pending_action(self):
        self.empty()
        action = self.proposal()
        provider = FakeClient([reply(content='请点击确认卡片。')])
        from services.voice_agent_service import run_voice_agent
        with patch('routes.voice_agent_routes.run_voice_agent', side_effect=
                   lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)):
            response = self.client.post('/api/voice-agent/query', json={
                'text': '好的，开始吧', 'conversation_id': self.cid})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.store.get(self.owner, self.cid, action['action_id'])['status'], 'pending')
        self.assertEqual(self.service.list_owned(self.owner), [])
        self.assertEqual(self.enqueued, [])

    def test_worker_not_started_returns_specific_error_and_never_leaves_active_task(self):
        self.empty()
        action = self.proposal()
        with patch('services.processing_task_runtime._worker', None), patch(
                'routes.look_routes.enqueue_processing_task', self.real_enqueue):
            response = self.confirm(action)
        self.assertEqual(response.status_code, 503, response.get_json())
        self.assertIn('后台', response.get_json()['message'])
        self.assertNotIn('请稍后再试', response.get_json()['message'])
        self.assertFalse(any(task['status'] in {'queued', 'running'}
                             for task in self.service.list_owned(self.owner)))
        self.assertEqual(self.enqueued, [])

    def test_task_write_failure_is_reported_without_leaking_internal_details(self):
        self.empty()
        action = self.proposal()
        with patch.object(self.service, '_write', side_effect=OSError('private path secret')):
            response = self.confirm(action)
        self.assertEqual(response.status_code, 503, response.get_json())
        self.assertIn('任务', response.get_json()['message'])
        self.assertNotIn('private', response.get_json()['message'])
        self.assertEqual(self.service.list_owned(self.owner), [])
        self.assertEqual(self.enqueued, [])

    def test_enqueue_rejection_never_claims_generation_or_leaves_queued_task(self):
        self.empty()
        action = self.proposal()
        with patch('routes.look_routes.enqueue_processing_task',
                   side_effect=OSError('private worker location')):
            response = self.confirm(action)
        self.assertEqual(response.status_code, 503, response.get_json())
        self.assertIn('任务', response.get_json()['message'])
        self.assertNotIn('private', response.get_json()['message'])
        self.assertNotIn('已生成', response.get_json()['message'])
        self.assertFalse(any(task['status'] in {'queued', 'running'}
                             for task in self.service.list_owned(self.owner)))
        self.assertEqual(self.enqueued, [])

    def test_concurrent_confirmation_creates_and_enqueues_one_task(self):
        self.empty()
        action = self.proposal()
        barrier = threading.Barrier(2)
        results, errors = [], []

        def confirm():
            try:
                barrier.wait(timeout=3)
                results.append(self.store.confirm(self.owner, self.cid, action['action_id']))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=confirm) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]['status'], 'succeeded')

    def test_missing_context_and_unavailable_replay_never_offer_processing(self):
        self.empty()
        data, _ = self.ask('需要', 'process_lecture', dict(self.source))
        self.assertEqual(data['actions'], [])
        self.focus()
        self.replay_status = 'UNAVAILABLE'
        data, _ = self.ask('开始吧', 'process_lecture', dict(self.source))
        self.assertEqual(data['actions'], [])
        self.assertIn('回放', data['answer'])
        self.assertEqual(self.service.list_owned(self.owner), [])

    def test_failed_permission_check_does_not_publish_raw_backend_exception(self):
        self.empty()
        action = self.proposal()
        with patch.object(self.manager, 'get_courses', side_effect=RuntimeError('private credential path')):
            response = self.confirm(action)
        self.assertNotIn('private', str(response.get_json()))
        self.assertNotIn('private', str(self.store.get(self.owner, self.cid, action['action_id'])))
        self.assertEqual(self.enqueued, [])

    def test_regeneration_failure_cannot_automatically_escalate_to_reprocess(self):
        from services.voice_agent_service import run_voice_agent
        self.empty()
        self.focus()
        provider = FakeClient([
            reply([tool('regenerate_lecture_note', self.source)]),
            reply([tool('reprocess_lecture', self.source)]), reply(content='已开始'),
        ])
        with patch('routes.voice_agent_routes.run_voice_agent', side_effect=
                   lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)):
            response = self.client.post('/api/voice-agent/query', json={
                'text': '需要', 'conversation_id': self.cid})
        self.assertEqual(response.get_json()['data']['actions'], [])
        self.assertIn('明确', response.get_json()['data']['answer'])
        self.assertEqual(self.enqueued, [])

    def test_task_receipt_failure_does_not_allow_a_second_task_or_leak_details(self):
        self.empty()
        action = self.proposal()
        original = self.service._write

        def fail_receipt(tasks):
            if any(task.get('processing_accepted') for task in tasks):
                raise OSError('private receipt path')
            return original(tasks)

        with patch.object(self.service, '_write', side_effect=fail_receipt):
            response = self.confirm(action)
        self.assertEqual(response.status_code, 503)
        self.assertIn('勿重复', response.get_json()['message'])
        self.assertNotIn('private', str(self.store.get(self.owner, self.cid, action['action_id'])))
        self.assertEqual(len(self.service.list_owned(self.owner)), 1)
        self.assertEqual(len(self.enqueued), 1)
        self.confirm(action)
        self.assertEqual(len(self.enqueued), 1)
        self.assertEqual(len(self.service.list_owned(self.owner)), 1)
        self.assertEqual(len(self.enqueued), 1)
