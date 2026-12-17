"""Input budgets are Unicode character counts, shared by actual rewrite targets."""

import os
import unittest
from unittest.mock import patch

from flask import g

from services.agent_feedback_service import error_presentation
from services.agent_note_service import NoteProcessingError, process_note, validate_note_context
from services.note_service import commit_note_changes, note_revision, read_notes
from services.rewrite_limits import rewrite_character_limit, rewrite_limit_message
from services.rewrite_service import generate_rewrite
from tests.test_agent_note_processing import AgentNoteTestCase


class RewriteLimitConfigTests(unittest.TestCase):
    def test_default_and_invalid_configuration_are_bounded_by_default(self):
        with patch.dict(os.environ):
            os.environ.pop('REWRITE_MAX_CHARACTERS', None)
            self.assertEqual(rewrite_character_limit(), 5000)
        for value in ['', 'bad', '0', '-1']:
            with self.subTest(value=value), patch.dict(os.environ, {'REWRITE_MAX_CHARACTERS': value}):
                self.assertEqual(rewrite_character_limit(), 5000)

    def test_configuration_and_user_feedback_use_the_same_limit(self):
        with patch.dict(os.environ, {'REWRITE_MAX_CHARACTERS': '7000'}):
            self.assertEqual(rewrite_character_limit(), 7000)
            self.assertIn('7000', rewrite_limit_message())
            error = NoteProcessingError(rewrite_limit_message(), 409, code='NOTE_REWRITE_TOO_LONG')
            self.assertEqual(error_presentation(error)['message'], rewrite_limit_message())


class RewriteTargetLimitTests(AgentNoteTestCase):
    def setUp(self):
        super().setUp()
        item = patch.dict(os.environ, {'REWRITE_MAX_CHARACTERS': '5000'})
        item.start()
        self.addCleanup(item.stop)

    def set_content(self, content):
        note = read_notes()[0]
        commit_note_changes(note['id'], note_revision(note), {'content': content})
        g.agent_note_context = {'note_id': self.note['id']}
        return read_notes()[0]

    def test_each_scope_accepts_5000_emoji_and_rejects_5001_before_model(self):
        for count in [5000, 5001]:
            source = '😀' * count
            cases = [
                ('改写全文', source, {'scope': 'note'}, None),
                ('改写第二段', '第一段。\n\n' + source, {'scope': 'paragraph', 'paragraph_index': 2}, None),
                ('改写选区', '前缀' + source + '后缀', {'scope': 'selection'},
                 {'text': source, 'start': 2, 'end': count + 2}),
                ('改写“目标”章节', '## 目标\n\n' + source, {'scope': 'section', 'section_title': '目标'}, None),
            ]
            for request, content, args, selection in cases:
                with self.subTest(count=count, scope=args['scope']):
                    before = self.set_content(content)
                    if selection:
                        g.agent_note_context = validate_note_context('alice', {'note_id': self.note['id'], 'selection': selection})
                    g.agent_user_text = request
                    with patch('services.ai_service.rewrite_text', return_value={'rewritten_content': '新的正文。'}) as llm:
                        if count == 5000:
                            result = process_note('alice', {'operation': 'rewrite', **args})
                            self.assertTrue(result['result_id'])
                            self.assertEqual(llm.call_args.args[0], source)
                        else:
                            with self.assertRaises(NoteProcessingError) as rejected:
                                process_note('alice', {'operation': 'rewrite', **args})
                            self.assertEqual(rejected.exception.code, 'NOTE_REWRITE_TOO_LONG')
                            self.assertIn('5000', str(rejected.exception))
                            llm.assert_not_called()
                    self.assertEqual(read_notes()[0], before)

    def test_long_note_short_target_is_not_limited_by_whole_note(self):
        self.set_content('第一段。\n\n第二段。\n\n' + '长正文。' * 5000)
        g.agent_user_text = '改写第二段'
        with patch('services.ai_service.rewrite_text', return_value={'rewritten_content': '简洁正文。'}) as llm:
            process_note('alice', {'operation': 'rewrite'})
        self.assertEqual(llm.call_args.args[0], '第二段。')

    def test_configured_limit_above_6000_does_not_remove_output_protection(self):
        before = self.set_content('字' * 6001)
        g.agent_user_text = '改写选区'
        selection = {'text': before['content'], 'start': 0, 'end': 6001}
        g.agent_note_context = validate_note_context('alice', {'note_id': self.note['id'], 'selection': selection})
        with patch.dict(os.environ, {'REWRITE_MAX_CHARACTERS': '7000'}), \
                patch('services.ai_service.rewrite_text', return_value={'rewritten_content': '可接受的结果。'}) as llm:
            process_note('alice', {'operation': 'rewrite', 'scope': 'selection'})
            self.assertEqual(llm.call_args.args[0], before['content'])
            llm.return_value = {'rewritten_content': '字' * 6001}
            with self.assertRaises(NoteProcessingError):
                process_note('alice', {'operation': 'rewrite', 'scope': 'selection'})
        self.assertEqual(read_notes()[0], before)

    def test_existing_rewrite_endpoint_rejects_before_model_without_saving(self):
        before = self.set_content('😀' * 5001)
        with patch('services.ai_service.rewrite_text') as llm:
            result = generate_rewrite({'note_id': self.note['id']}, save=True)
        self.assertFalse(result['success'])
        self.assertIn('5000', result['message'])
        self.assertEqual(result['data']['code'], 'NOTE_REWRITE_TOO_LONG')
        llm.assert_not_called()
        self.assertEqual(read_notes()[0], before)

    def test_existing_rewrite_endpoint_accepts_exact_limit_and_configuration(self):
        for count, configured in [(5000, '5000'), (6001, '7000')]:
            with self.subTest(count=count), patch.dict(os.environ, {'REWRITE_MAX_CHARACTERS': configured}), \
                    patch('services.ai_service.rewrite_text', return_value={'rewritten_content': '改写结果。'}) as llm:
                source = '😀' * count
                self.assertTrue(generate_rewrite({'content': source})['success'])
                self.assertEqual(llm.call_args.args[0], source)
