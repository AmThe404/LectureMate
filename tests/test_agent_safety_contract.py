"""Side effects must stay inside the user's target and execution request."""
import unittest
from unittest.mock import patch

from flask import g

from tests import test_agent_classification as classification
from tests import test_agent_note_navigation as navigation
from tests import test_agent_audio_save_intent as audio
from services.voice_agent_service import AgentError


class DateEvidenceTests(unittest.TestCase):
    setUp = navigation.NoteNavigationTests.setUp
    run_agent = navigation.NoteNavigationTests.run_agent

    def test_missing_date_and_label_cannot_authorize_date_navigation(self):
        self.notes[0]['source'] = {'course_name': '矩阵'}
        with patch('services.voice_agent_service.search_notes_by_keyword', return_value=self.notes[:1]):
            _, _, target, _ = self.run_agent('打开2026年9月23日课程《矩阵》的笔记', [
                navigation.reply(navigation.call('search_notes', {'query': '矩阵'})),
                navigation.reply(navigation.call('open_note', {'note_id': 'n1'})), navigation.reply()])
        self.assertIsNone(target)


class ClassificationScopeTests(unittest.TestCase):
    setUp = classification.AgentClassificationTests.setUp
    gateway = classification.AgentClassificationTests.gateway
    raw = classification.AgentClassificationTests.raw
    note = classification.AgentClassificationTests.note

    def test_unresolved_subset_does_not_default_to_all(self):
        before = self.raw()
        with self.assertRaises(AgentError):
            self.gateway('给这些笔记分类')
        self.assertEqual(self.raw(), before)

    def test_classification_consultation_does_not_execute(self):
        before = self.raw()
        with self.assertRaises(AgentError):
            self.gateway('帮我看看哪些笔记需要分类？')
        self.assertEqual(self.raw(), before)

    def test_explicit_title_subset_changes_only_selected_notes(self):
        result = self.gateway('将《数据库》和《索引》分类')
        self.assertEqual({item['note_id'] for item in result['results']}, {'one', 'two'})
        self.assertEqual(self.note('foreign')['folder_id'], '')

    def test_complete_historical_subset_does_not_expand(self):
        g.agent_note_candidates = {'ok': True, 'query_grounded': True, 'total': 1,
                                   'notes': [{'id': 'one', 'title': '数据库'}]}
        result = self.gateway('给这些笔记分类')
        self.assertEqual([item['note_id'] for item in result['results']], ['one'])
        self.assertEqual(self.note('two')['folder_id'], '')


class AudioExecutionRequestTests(unittest.TestCase):
    setUp_audio = audio.AgentAudioSaveIntentTests.setUp_audio
    setUp = audio.AgentAudioSaveIntentTests.setUp
    page = audio.AgentAudioSaveIntentTests.page
    query = audio.AgentAudioSaveIntentTests.query

    def test_audio_consultation_and_quoted_instructions_never_start(self):
        for text in ('音频转写需要多久？', '如何保存这个音频？', '老师说“保存音频”，是什么意思？',
                     '不要保存，告诉我怎么转写', '请介绍保存音频的功能', '如果保存音频会发生什么'):
            with self.subTest(text=text), patch('services.agent_audio_service.start_audio') as start:
                self.query(text, page_context=self.page(), responses=[
                    audio.AgentAudioSaveIntentTests.call('audio_note', {'operation': 'start'}),
                    {'content': '未保存。', 'tool_calls': []}])
                start.assert_not_called()
