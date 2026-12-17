"""Existing audio jobs projected into the normal task center; no real ASR/LLM."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from services import agent_audio_service as audio
from services import note_service as notes
from tests import test_agent_audio as fixture

class AudioTaskCenterTests(unittest.TestCase):
    wait = fixture.AgentAudioTests.wait
    def setUp(self):
        fixture.AgentAudioTests.setUp(self)
        self.client = self.app.test_client()
        with self.client.session_transaction() as value:
            value.update(user_id='audio-owner', username='audio-owner')

    def test_feedback_never_infers_success_from_incomplete_results_or_internal_filenames(self):
        queued = audio.audio_task_feedback({'status': 'queued', 'filename': 'audio.wav'})
        self.assertNotIn('audio.wav', queued)
        self.assertNotIn('queued', queued)
        for task in ({'status': 'completed'}, {'status': 'saving', 'note_id': 'reserved'},
                     {'status': 'running'}, {'status': 'failed', 'error': '写入失败'}):
            self.assertNotIn('成功', audio.audio_task_feedback(task))
        self.assertEqual(audio.audio_task_feedback({'status': 'failed', 'error': '写入失败'}), '写入失败')

    def test_original_filename_is_persisted_and_used_after_store_reload(self):
        bound = self.store.bind_existing('audio-owner', self.conversation, self.reference,
                                         original_filename='test.m4a')
        record = self.store._read()[0]
        self.assertEqual(record['original_filename'], 'test.m4a')
        self.assertEqual(record['audio_filename'], self.reference)
        self.assertEqual(record['audio_id'], bound['audio_id'])
        record.update(task_id='filename-task', status='failed')
        self.store._write([record])
        reloaded = audio.AgentAudioStore(self.store.path)
        self.assertEqual(reloaded.center_tasks('audio-owner')[0]['display']['title'], 'test.m4a')
        records = self.store._read()
        records[0].pop('original_filename')
        self.store._write(records)
        rebound = self.store.bind_existing('audio-owner', self.conversation, self.reference,
                                           original_filename='线性代数 第1讲.m4a')
        self.assertEqual(rebound['audio_id'], bound['audio_id'])
        self.assertEqual(self.store.center_tasks('audio-owner')[0]['display']['title'], '线性代数 第1讲.m4a')

    def test_historical_audio_name_falls_back_and_completed_note_title_is_real(self):
        self.store._write([{'owner': 'audio-owner', 'conversation_id': self.conversation,
                           'task_id': 'historical', 'status': 'completed', 'filename': 'audio.wav'}])
        tasks = self.client.get('/api/tasks').get_json()['data']['tasks']
        self.assertEqual(tasks[0]['display']['title'], '本地音频笔记')
        note, error = notes.create_note({'title': '真实课堂标题', 'content': '原始笔记正文'})
        self.assertIsNone(error)
        records = self.store._read()
        records[0]['note_id'] = note['id']
        self.store._write(records)
        for _ in range(2):
            task = self.client.get('/api/tasks/historical').get_json()['data']
            self.assertEqual(task['display']['title'], note['title'])
            self.assertEqual(task['current_note_id'], note['id'])
        self.assertEqual(notes.read_notes()[0]['content'], '原始笔记正文')

    def test_mixed_sources_order_by_creation_not_state_or_update_time(self):
        records = [
            {'owner': 'audio-owner', 'conversation_id': self.conversation, 'task_id': 'new-audio',
             'status': 'failed', 'filename': 'audio.wav', 'created_at': '2026-10-21 12:00:00'},
            {'owner': 'audio-owner', 'conversation_id': self.conversation, 'task_id': 'old-audio',
             'status': 'completed', 'filename': 'audio.wav', 'created_at': '2026-10-20 12:00:00',
             'updated_at': '2099-01-01 00:00:00'},
            {'owner': 'audio-owner', 'conversation_id': self.conversation, 'task_id': 'missing-date',
             'status': 'failed', 'filename': 'audio.wav'},
        ]
        look = [{'id': 'look', 'owner_user_id': 'audio-owner', 'source_type': 'look',
                 'status': 'queued', 'created_at': '2026-10-21 11:00:00'},
                {'id': 'tie-z', 'owner_user_id': 'audio-owner', 'source_type': 'look',
                 'status': 'queued', 'created_at': '2026-10-21 12:00:00'}]
        expected = ['tie-z', 'new-audio', 'look', 'old-audio', 'missing-date']
        self.store._workers['new-audio'] = object()
        with patch('routes.task_routes.get_processing_task_service', return_value=SimpleNamespace(list_owned=lambda _: list(look))):
            for status in ('queued', 'transcribing', 'completed', 'failed'):
                records[0]['status'] = status
                self.store._write(list(reversed(records)))
                tasks = self.client.get('/api/tasks').get_json()['data']['tasks']
                self.assertEqual([task['id'] for task in tasks], expected)
                self.assertEqual(tasks[1]['created_at'], '2026-10-21 12:00:00')

    def test_page_transcript_is_saved_through_shared_service_without_another_asr(self):
        bound = self.store.bind_existing('audio-owner', self.conversation, self.reference, '页面已有转写')
        with patch.object(audio, 'transcribe_existing_audio') as asr, patch('services.one_click_note_service.safe_metadata', return_value=({'title': '页面笔记', 'tags': ['课堂']}, None)):
            self.store.start('audio-owner', self.conversation, bound['audio_id'])
            self.wait()
        asr.assert_not_called()
        self.assertEqual(notes.read_notes()[0]['content'], '页面已有转写')
        self.assertEqual(notes.read_notes()[0]['audio_filename'], self.reference)

    def test_transcript_becoming_ready_updates_an_unstarted_binding(self):
        first = self.store.bind_existing('audio-owner', self.conversation, self.reference)
        second = self.store.bind_existing('audio-owner', self.conversation, self.reference, '已有正文')
        self.assertEqual(first['audio_id'], second['audio_id'])
        self.assertEqual(self.store._read()[0]['transcription']['transcript'], '已有正文')

    def test_binding_rechecks_file_after_page_context_validation(self):
        self.audio_path.unlink()
        with self.assertRaises(audio.AudioJobError) as raised:
            self.store.bind_existing('audio-owner', self.conversation, self.reference)
        self.assertEqual(raised.exception.status, 404)

    def test_center_retry_note_navigation_and_dismissal_keep_idempotency_and_owner_isolation(self):
        bound = self.store.bind_existing('audio-owner', self.conversation, self.reference)
        with patch.object(audio, 'transcribe_existing_audio', side_effect=RuntimeError('mock failure')):
            task = self.store.start('audio-owner', self.conversation, bound['audio_id'])
            self.wait()
        task_id = task['task_id']
        listed = self.client.get('/api/tasks').get_json()['data']['tasks']
        found = next(item for item in listed if item['id'] == task_id)
        self.assertEqual(found['source_type'], 'local_audio')
        self.assertEqual(found['status'], 'failed')
        with patch.object(audio, 'transcribe_existing_audio', return_value=self.transcription), patch('services.one_click_note_service.safe_metadata', return_value=({'title': '重试成功', 'tags': ['课堂']}, None)):
            retried = self.client.post(f'/api/tasks/{task_id}/retry')
            self.assertEqual(retried.status_code, 202)
            self.wait()
        complete = self.client.get(f'/api/tasks/{task_id}').get_json()['data']
        self.assertEqual(complete['note_status'], 'active')
        self.assertEqual(complete['current_note_id'], notes.read_notes()[0]['id'])
        with self.client.session_transaction() as value:
            value.update(user_id='other', username='other')
        self.assertEqual(self.client.get(f'/api/tasks/{task_id}').status_code, 404)
        self.assertEqual(self.client.post(f'/api/tasks/{task_id}/retry').status_code, 404)
        with self.client.session_transaction() as value:
            value.update(user_id='audio-owner', username='audio-owner')
        self.assertEqual(self.client.delete(f'/api/tasks/{task_id}').status_code, 200)
        self.assertFalse(any(item['id'] == task_id for item in self.client.get('/api/tasks').get_json()['data']['tasks']))
        repeated = self.store.start('audio-owner', self.conversation, bound['audio_id'])
        self.assertEqual(repeated['note_id'], complete['current_note_id'])
        self.assertEqual(len(notes.read_notes()), 1)
        self.assertTrue(self.store.task_record('audio-owner', task_id)['dismissed'])

    def test_clear_finished_skips_active_jobs_without_discarding_their_checkpoint(self):
        records = [{'owner': 'audio-owner', 'conversation_id': self.conversation, 'task_id': 'queued-task', 'status': 'queued'},
                   {'owner': 'audio-owner', 'conversation_id': self.conversation, 'task_id': 'done-task', 'status': 'completed'}]
        self.store._write(records)
        self.assertEqual(self.store.dismiss('audio-owner'), 1)
        preserved = self.store._read()
        self.assertNotIn('dismissed', preserved[0])
        self.assertTrue(preserved[1]['dismissed'])
        self.assertEqual(len(preserved), 2)
