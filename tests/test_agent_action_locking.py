"""Slow action boundaries must not lock unrelated action state or lose receipts."""

import tempfile
import threading
import unittest
from pathlib import Path

from services.agent_action_service import ActionError, ActionStore


class ControlledAction:
    allowed_params = frozenset({'id'})

    def __init__(self):
        self.block = None
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0
        self.reconciles = 0
        self.receipts = {}
        self.recover = False
        self.fail_after_effect = False

    def resolve(self, user_id, args):
        if args['id'] == 'slow' and self.block == 'resolve':
            self.entered.set()
            if not self.release.wait(4):
                raise RuntimeError('controlled resolver did not release')
        return {'title': '受控操作', 'target': args['id'], 'params': args,
                'snapshot': {'version': 1}, 'impact': '仅写入隔离测试回执'}

    def execute(self, user_id, target, params, snapshot, action_id):
        self.calls += 1
        if target == 'slow' and self.block == 'execute':
            self.entered.set()
            if not self.release.wait(4):
                raise RuntimeError('controlled executor did not release')
        self.receipts[action_id] = {'target': target, 'saved': True}
        if self.fail_after_effect:
            raise OSError('controlled acknowledgement loss')
        return self.receipts[action_id]

    def reconcile(self, item):
        self.reconciles += 1
        return self.receipts.get(item['action_id']) if self.recover else None


class ActionLockingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.handler = ControlledAction()
        self.store = ActionStore(Path(directory.name) / 'actions.json', {'controlled': self.handler})
        self.addCleanup(self.store.close)
        self.slow = self.store.propose('alice', 'chat-a', 'controlled', {'id': 'slow'})['action_id']
        self.other = self.store.propose('bob', 'chat-b', 'controlled', {'id': 'other'})['action_id']
        self.threads = []
        self.errors = []
        self.addCleanup(self.stop_threads)

    def stop_threads(self):
        self.handler.release.set()
        for thread in self.threads:
            thread.join(timeout=5)
        self.assertFalse(any(thread.is_alive() for thread in self.threads))

    def run_thread(self, operation):
        def run():
            try:
                operation()
            except Exception as exc:
                self.errors.append(exc)
        thread = threading.Thread(target=run, daemon=True)
        self.threads.append(thread)
        thread.start()

    def test_slow_resolver_does_not_block_another_users_status(self):
        self.handler.block = 'resolve'
        self.run_thread(lambda: self.store.confirm('alice', 'chat-a', self.slow))
        self.assertTrue(self.handler.entered.wait(2))
        read = threading.Event()
        self.run_thread(lambda: (self.store.get('bob', 'chat-b', self.other), read.set()))
        timely = read.wait(0.5)
        self.stop_threads()
        self.assertTrue(timely, 'Unrelated status was held behind the slow resolver')
        self.assertEqual(self.errors, [])

    def test_live_execution_stays_executing_and_parallel_receipts_are_merged(self):
        self.handler.block = 'execute'
        confirmations, observed = [], []
        self.run_thread(lambda: confirmations.append(self.store.confirm('alice', 'chat-a', self.slow)))
        self.assertTrue(self.handler.entered.wait(2))
        read, other_done = threading.Event(), threading.Event()
        self.run_thread(lambda: (observed.append(self.store.get('alice', 'chat-a', self.slow)), read.set()))
        self.run_thread(lambda: (self.store.confirm('bob', 'chat-b', self.other), other_done.set()))
        self.run_thread(lambda: confirmations.append(self.store.confirm('alice', 'chat-a', self.slow)))
        timely = read.wait(0.5) and other_done.wait(0.5)
        self.stop_threads()
        self.assertTrue(timely, 'Unrelated confirmation or live status was blocked')
        self.assertEqual(observed[0]['status'], 'executing')
        self.assertEqual(self.handler.reconciles, 0, 'Live work is not an interrupted execution')
        self.assertEqual(self.errors, [])
        self.assertEqual(len(confirmations), 2)
        self.assertEqual(confirmations[0], confirmations[1])
        self.assertEqual(self.handler.calls, 2, 'One call per distinct action')
        self.assertEqual(self.store.get('bob', 'chat-b', self.other)['status'], 'succeeded')

    def test_unexpected_resolver_failure_is_safe_failed_and_never_executes(self):
        def broken(*_args):
            raise OSError('private-token: credential store failure')
        self.handler.resolve = broken
        with self.assertRaises(ActionError) as caught:
            self.store.confirm('alice', 'chat-a', self.slow)
        self.assertNotIn('private-token', str(caught.exception))
        self.assertEqual(self.store.get('alice', 'chat-a', self.slow)['status'], 'failed')
        self.assertEqual(self.handler.calls, 0)

    def test_effect_with_lost_acknowledgement_is_reconciled_once(self):
        self.handler.fail_after_effect = True
        self.handler.recover = True
        result = self.store.confirm('alice', 'chat-a', self.slow)
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(self.store.confirm('alice', 'chat-a', self.slow), result)
        self.assertEqual(self.handler.calls, 1)

    def test_unknown_effect_is_never_automatically_reexecuted(self):
        self.handler.fail_after_effect = True
        with self.assertRaises(ActionError):
            self.store.confirm('alice', 'chat-a', self.slow)
        self.assertEqual(self.store.get('alice', 'chat-a', self.slow)['status'], 'unknown')
        with self.assertRaises(ActionError):
            self.store.confirm('alice', 'chat-a', self.slow)
        self.assertEqual(self.handler.calls, 1)

    def test_lost_journal_acknowledgement_keeps_durable_success_replayable(self):
        from unittest.mock import patch
        original = self.store._write
        failed = False

        def write_then_raise(items):
            nonlocal failed
            original(items)
            if any(item['action_id'] == self.slow and item['status'] == 'succeeded' for item in items) and not failed:
                failed = True
                raise OSError('private journal acknowledgement')

        with patch.object(self.store, '_write', side_effect=write_then_raise):
            with self.assertRaises(ActionError) as caught:
                self.store.confirm('alice', 'chat-a', self.slow)
        self.assertNotIn('private journal', str(caught.exception))
        self.assertEqual(self.store.get('alice', 'chat-a', self.slow)['status'], 'succeeded')
        self.assertEqual(self.store.confirm('alice', 'chat-a', self.slow)['status'], 'succeeded')
        self.assertEqual(self.handler.calls, 1)

    def test_failed_claim_write_never_executes_and_can_retry(self):
        from unittest.mock import patch
        with patch.object(self.store, '_write', side_effect=OSError('private journal error')):
            with self.assertRaises(ActionError):
                self.store.confirm('alice', 'chat-a', self.slow)
        self.assertEqual(self.handler.calls, 0)
        self.assertEqual(self.store.get('alice', 'chat-a', self.slow)['status'], 'pending')
        self.assertEqual(self.store.confirm('alice', 'chat-a', self.slow)['status'], 'succeeded')
        self.assertEqual(self.handler.calls, 1)


class RetryCardTargetTests(unittest.TestCase):
    def presentation(self, display):
        from unittest.mock import patch
        from types import SimpleNamespace
        from services.agent_action_service import RetryFailedTaskAction
        from services.agent_feedback_service import action_presentation
        task = {'id': 'private-task-id', 'source': {'account_id': 'private-account-id',
                'course_id': 'private-course-id', 'lecture_id': 'private-lecture-id'},
                'display': display, 'operation': 'reprocess', 'status': 'failed'}
        service = SimpleNamespace(retry_preview=lambda *_: (task, {'task_hash': 'hash', 'manifest_hash': 'hash'}))
        with patch('services.processing_task_runtime.get_processing_task_service', return_value=service):
            proposal = RetryFailedTaskAction().resolve('alice', {'task_id': task['id']})
        return action_presentation({'type': 'retry_failed_task', 'status': 'pending', **proposal})

    def test_retry_card_names_course_lecture_operation_and_resource_cost(self):
        presentation = self.presentation({'course_name': '数据库', 'lecture_name': '第六讲'})
        visible = ' '.join(presentation.values())
        for label in ('数据库', '第六讲', '重新处理', 'ASR'):
            self.assertIn(label, visible)
        self.assertNotIn('private-', visible)

    def test_retry_card_uses_safe_unnamed_labels_when_only_internal_ids_exist(self):
        visible = str(self.presentation({'course_name': 'private-course-id', 'lecture_name': 'private-lecture-id'}))
        self.assertNotIn('private-', visible)
        self.assertIn('未命名', visible)
