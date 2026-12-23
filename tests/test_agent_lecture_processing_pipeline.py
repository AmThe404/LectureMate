"""A confirmed Agent process Task traverses the real worker and publication path.

Only external replay, ASR and generation dependencies are synthetic. No model,
download, FFmpeg or paid API is invoked.
"""
import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_agent_lecture_processing as processing


class AgentLecturePipelineTests(unittest.TestCase):
    setUp = processing.LectureProcessingActionTests.setUp
    conversation = processing.LectureProcessingActionTests.conversation
    headers = processing.LectureProcessingActionTests.headers
    empty = processing.LectureProcessingActionTests.empty
    ask = processing.LectureProcessingActionTests.ask
    focus = processing.LectureProcessingActionTests.focus
    proposal = processing.LectureProcessingActionTests.proposal
    confirm = processing.LectureProcessingActionTests.confirm

    def test_confirmed_first_process_reaches_real_worker_pipeline_note_and_manifest(self):
        from routes import look_routes
        from services.bcut_asr_service import BcutTranscriptionService, BcutTranscriptionResult
        from services.lecture_manifest_service import read_manifest
        from services.processing_task_service import ProcessingTaskWorker
        from services.storage_service import read_json_list
        from services import note_service

        self.empty()
        observed = []
        transcript = '矩阵可以用来表示线性方程组。实验报告周五可以补交。'
        srt = '1\n00:00:00,000 --> 00:00:10,000\n' + transcript + '\n'
        utterances = [{'start_time': 0, 'end_time': 10000, 'transcript': transcript}]
        write_artifacts = BcutTranscriptionService._write_artifacts

        def replay(course, lecture):
            self.assertEqual((course, lecture), ('course', 'lecture'))
            observed.append('replay')
            return SimpleNamespace(url='https://example.invalid/synthetic-replay')

        def transcribe(resource, output, metadata, stage_reporter=None):
            self.assertEqual(resource.url, 'https://example.invalid/synthetic-replay')
            observed.append('audio_asr')
            if stage_reporter:
                stage_reporter('audio')
                stage_reporter('asr')
            return write_artifacts(Path(output), BcutTranscriptionResult(transcript, srt, utterances), metadata)

        def slides(_look, _course, _lecture, _output):
            observed.append('slides')
            return None

        def timeline(content):
            self.assertEqual(content, srt)
            observed.append('timeline')
            return '00:00:00-00:00:10：矩阵与线性方程组\n'

        def notes(**kwargs):
            self.assertEqual(kwargs['transcript'], transcript)
            self.assertIn('矩阵', kwargs['timeline'])
            observed.append('notes_llm')
            return '# 线性代数课堂\n\n矩阵可以表示线性方程组。'

        def overview(_notes):
            observed.append('overview_llm')
            return {'topics': [{'title': '矩阵与线性方程组', 'overview': '矩阵可以表示线性方程组。'}]}

        def notifications(*_args):
            observed.append('notifications_llm')
            return {'local_events': []}

        remote = SimpleNamespace(
            get_lectures=lambda _course: self.lectures,
            get_replay_resource=replay,
        )
        self.manager.call = lambda user, account, fn: fn(remote)
        worker = ProcessingTaskWorker(self.service, look_routes.process_processing_task)
        with ExitStack() as stack:
            stack.enter_context(patch('routes.look_routes.read_users', return_value=[{'id': self.owner, 'username': 'student'}]))
            for target, value in (
                ('routes.look_routes.BcutTranscriptionService',
                 SimpleNamespace(transcribe_replay=transcribe)),
                ('services.lecture_pipeline.SlideService', SimpleNamespace(download=slides)),
                ('services.llm_settings_service.get_llm_settings_service',
                 SimpleNamespace(connection_config=lambda _user: {})),
            ):
                stack.enter_context(patch(target, return_value=value))
            for target, replacement in (
                ('services.lecture_pipeline.generate_timeline', timeline),
                ('services.lecture_pipeline.generate_markdown_notes', notes),
                ('services.lecture_pipeline.generate_structured_class_overview', overview),
                ('services.lecture_pipeline.extract_structured_notification_events', notifications),
            ):
                stack.enter_context(patch(target, replacement))
            stack.enter_context(patch('routes.look_routes.enqueue_processing_task', worker.enqueue))
            progress = stack.enter_context(patch.object(
                self.service, 'update_progress', wraps=self.service.update_progress))
            worker.start()
            try:
                action = self.proposal()
                self.assertEqual(self.service.list_owned(self.owner), [])
                response = self.confirm(action)
                self.assertEqual(response.status_code, 200, response.get_json())
                task_id = response.get_json()['data']['result']['task_id']
                self.assertTrue(worker.join_idle(timeout=5), 'Synthetic worker did not drain')
                task = self.service.get(task_id)
                self.assertEqual(task['status'], 'completed', task)
                self.assertEqual(task['operation'], 'process')
                self.assertEqual(task['source'], self.source)
                manifest = read_manifest(self.output, self.identity)
                self.assertEqual(manifest['latest_attempt']['status'], 'completed')
                self.assertEqual(manifest['active_result']['note_id'], task['note_id'])
                self.assertEqual(manifest['active_result']['run_id'], task['run_id'])
                saved = read_json_list(note_service.DATA_FILE, 'notes unavailable')
                self.assertEqual(len(saved), 1)
                self.assertEqual(saved[0]['id'], task['note_id'])
                self.assertEqual(saved[0]['source']['lecture_id'], self.source['lecture_id'])
                self.assertIn('矩阵可以表示线性方程组', saved[0]['content'])
                output = self.output / 'generations' / task['run_id']
                self.assertTrue((output / 'notes.md').is_file())
                self.assertEqual(json.loads((output / 'lecture_analysis.json').read_text(
                    encoding='utf-8'))['status'], 'success')
                self.assertEqual(set(observed), {'replay', 'audio_asr', 'timeline', 'slides',
                                                  'notes_llm', 'overview_llm', 'notifications_llm'})
                self.assertEqual(observed.count('replay'), 1)
                self.assertEqual(observed.count('audio_asr'), 1)
                self.assertLess(observed.index('replay'), observed.index('audio_asr'))
                self.assertLess(observed.index('audio_asr'), observed.index('timeline'))
                self.assertLess(observed.index('timeline'), observed.index('notes_llm'))
                self.assertLess(observed.index('notes_llm'), observed.index('overview_llm'))
                self.assertNotIn('补交', saved[0]['content'])
                data, provider = self.ask('这节课老师有说实验报告的补交时间吗？',
                                          'search_lecture_transcript', {**self.source, 'query': '补交'},
                                          '约 00:00，转写写的是「实验报告周五可以补交。」')
                evidence = json.loads(provider.messages[-1][-1]['content'])
                self.assertEqual(evidence['matches'], [{
                    'start_seconds': 0.0, 'end_seconds': 10.0, 'text': transcript,
                }])
                self.assertIn('实验报告周五可以补交', data['answer'])
                self.assertEqual([item['action_id'] for item in data['actions']], [action['action_id']])
                self.assertEqual(len(self.service.list_owned(self.owner)), 1)
                self.assertEqual(observed.count('audio_asr'), 1)
                stages = [call.args[1] for call in progress.call_args_list]
                for stage in ('downloading', 'extracting_audio', 'transcribing',
                              'generating_timeline', 'generating_slides',
                              'generating_notes', 'analyzing', 'saving'):
                    self.assertIn(stage, stages)
            finally:
                worker.stop()
