"""Regression gates for durable action receipts and isolated concurrent actions."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from services.agent_action_service import ActionError, ActionStore, SaveNoteResultAction
from services.agent_conversation_service import ConversationStore
from services.note_service import read_notes
from tests.test_agent_note_processing import AgentNoteTestCase


class AppliedRewriteReceiptTests(AgentNoteTestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actions = ActionStore(Path(directory.name) / 'actions.json', {
            'save_note_result': SaveNoteResultAction()})
        self.addCleanup(self.actions.close)

    def applied(self):
        with patch('services.ai_service.rewrite_text', return_value={'rewritten_content': '新的正文。'}):
            draft = self.process('rewrite')
        action = self.actions.apply_rewrite('alice', self.cid, draft['result_id'])
        self.assertEqual(action['status'], 'succeeded')
        return draft['result_id'], action, read_notes()

    def test_successful_apply_returns_receipt_after_draft_eviction(self):
        result_id, action, saved = self.applied()
        for _ in range(11):
            self.conversations.put_note_result('alice', self.cid, {'operation': 'summarize'})
        self.assertEqual(self.actions.apply_rewrite('alice', self.cid, result_id), action)
        self.assertEqual(read_notes(), saved)

    def test_successful_apply_returns_receipt_after_conversation_restart(self):
        result_id, action, saved = self.applied()
        with patch('services.agent_conversation_service.conversation_store', ConversationStore()):
            self.assertEqual(self.actions.apply_rewrite('alice', self.cid, result_id), action)
        self.assertEqual(read_notes(), saved)

    def test_successful_receipt_remains_owner_and_conversation_bound(self):
        result_id, _action, saved = self.applied()
        with patch('services.agent_conversation_service.conversation_store', ConversationStore()):
            for owner, cid in [('bob', self.cid), ('alice', 'another-conversation')]:
                with self.subTest(owner=owner, cid=cid), self.assertRaises((ActionError, RuntimeError)):
                    self.actions.apply_rewrite(owner, cid, result_id)
        self.assertEqual(read_notes(), saved)
