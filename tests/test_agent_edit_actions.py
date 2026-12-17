import tempfile
from pathlib import Path

from services.agent_action_service import ActionError, ActionStore, SaveNoteResultAction
from services.agent_conversation_service import ConversationError
from services.agent_note_service import _fingerprint
from services.note_rewrite_target import resolve_target
from services.note_service import commit_note_changes, note_revision, read_notes
from tests.test_agent_note_processing import AgentNoteTestCase


class AgentEditActionTests(AgentNoteTestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actions = ActionStore(Path(directory.name) / 'actions.json', {'save_note_result': SaveNoteResultAction()})
        self.addCleanup(self.actions.close)

    def draft(self, mode, text='解释。\n\n$$x_i^2$$'):
        note = read_notes()[0]
        target = resolve_target(note['content'], 'paragraph', paragraph_index=1) if mode != 'append' else None
        return self.conversations.put_note_result('alice', self.cid, {
            'note_id': note['id'], 'operation': 'edit', 'edit_mode': mode, 'text': text,
            'source_text': target['text'] if target else '', 'selection': target,
            'note_hash': _fingerprint(note),
        })

    def test_insert_and_append_are_read_only_until_apply_and_idempotent(self):
        for mode in ['insert', 'append']:
            with self.subTest(mode=mode):
                before = read_notes()[0]['content']
                result_id = self.draft(mode)
                self.assertEqual(read_notes()[0]['content'], before)
                first = self.actions.apply_rewrite('alice', self.cid, result_id)
                expected = before + '\n\n解释。\n\n$$x_i^2$$'
                self.assertEqual(read_notes()[0]['content'], expected)
                second = self.actions.apply_rewrite('alice', self.cid, result_id)
                self.assertEqual(first['action_id'], second['action_id'])
                self.assertEqual(read_notes()[0]['content'], expected)

    def test_insert_keeps_suffix_and_original_whitespace(self):
        note = read_notes()[0]
        original = '第一段。\r\n\r\n第二段。'
        commit_note_changes(note['id'], note_revision(note), {'content': original})
        result_id = self.draft('insert', '例子。')
        self.actions.apply_rewrite('alice', self.cid, result_id)
        self.assertEqual(read_notes()[0]['content'], '第一段。\r\n\r\n例子。\r\n\r\n第二段。')

    def test_conflict_and_cross_conversation_cannot_write(self):
        result_id = self.draft('append')
        with self.assertRaises(ConversationError):
            self.actions.apply_rewrite('alice', self.conversations.create('alice'), result_id)
        note = read_notes()[0]
        commit_note_changes(note['id'], note_revision(note), {'content': '新正文。'})
        with self.assertRaises(ActionError):
            self.actions.apply_rewrite('alice', self.cid, result_id)
        self.assertEqual(read_notes()[0]['content'], '新正文。')

    def test_edit_mode_cannot_be_changed_at_confirmation(self):
        result_id = self.draft('append')
        with self.assertRaises(ActionError):
            self.actions.propose('alice', self.cid, 'save_note_result', {
                'note_id': 'note-one', 'result_id': result_id, 'mode': 'replace', 'conversation_id': self.cid,
            })
