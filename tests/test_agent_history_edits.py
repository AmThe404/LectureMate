"""Historical replies are copied by ID into the existing confirmed edit path."""
import tempfile
from pathlib import Path
from unittest.mock import patch

from flask import g

from tests.test_agent_note_processing import AgentNoteTestCase
from services.note_service import read_notes
from services.storage_service import write_json_list
from utils.config import DATA_FILE


class HistoricalEditTests(AgentNoteTestCase):
    def setUp(self):
        super().setUp()
        self.note['content'] = '# 课堂笔记\n\n第一段。\n\n第二段。\n\n第三段。\n\n## 六、范德蒙德行列式\n\n旧公式。\n\n## 七、应用\n\n其他章节。'
        write_json_list(DATA_FILE, [self.note])
        g.agent_rewrite_previews = []
        self.text = '先看二阶情形。\n\n$$D_2=x_2-x_1$$\n\n变量相等时两行相同，行列式为零。'

    def reference(self, text=None, kind='explain'):
        self.conversations.finish('alice', self.cid, [
            {'role': 'user', 'content': '详细讲解'}, {'role': 'assistant', 'content': text or self.text}],
            reply_reference={'kind': kind})
        return self.conversations.reply_references('alice', self.cid)[-1]['message_id']

    def ask(self, text):
        from services.voice_agent_service import run_voice_agent
        _, history = self.conversations.begin('alice', self.cid)
        try:
            with patch('services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools', side_effect=AssertionError('History edits must not generate again')):
                answer, turn = run_voice_agent(text, 'alice', history=history, return_turn=True)
            self.conversations.finish('alice', self.cid, turn, reply_reference=getattr(g, 'agent_reply_reference', None))
            return answer
        except Exception:
            self.conversations.finish('alice', self.cid)
            raise

    def draft(self):
        return self.conversations.get_note_result('alice', self.cid, g.agent_rewrite_previews[-1]['result_id'])

    def apply(self):
        from services.agent_action_service import ActionStore, SaveNoteResultAction
        with tempfile.TemporaryDirectory() as directory:
            store = ActionStore(Path(directory) / 'actions.json', {'save_note_result': SaveNoteResultAction()})
            try:
                result_id = g.agent_rewrite_previews[-1]['result_id']
                result = store.apply_rewrite('alice', self.cid, result_id)
                self.assertEqual(result['status'], 'succeeded')
                self.assertEqual(store.apply_rewrite('alice', self.cid, result_id)['action_id'], result['action_id'])
            finally:
                store.close()

    def test_title_replacement_uses_exact_reply_and_requires_confirmation(self):
        self.reference()
        self.ask('把你刚才讲的内容替换笔记中的六、范德蒙德行列式部分。')
        self.assertEqual(self.draft()['text'], self.text)
        self.assertEqual(read_notes()[0]['content'], self.note['content'])
        self.apply()
        self.assertEqual(read_notes()[0]['content'], self.note['content'].replace('旧公式。', self.text))

    def test_clarification_keeps_source_across_non_content_messages(self):
        source = self.reference()
        self.ask('把你刚才的讲解放进笔记。')
        self.assertEqual(self.conversations.pending_edit('alice', self.cid)['source_id'], source)
        self.ask('替换第六节。')
        self.assertEqual(self.draft()['text'], self.text)
        self.assertEqual(self.draft()['selection']['text'], '旧公式。')

    def test_insert_after_third_paragraph_and_idempotent_apply(self):
        self.reference()
        self.ask('把之前那个例子补充到第三段后面。')
        self.assertEqual(self.draft()['edit_mode'], 'insert')
        self.apply()
        self.assertEqual(read_notes()[0]['content'], self.note['content'].replace('第三段。', '第三段。\n\n' + self.text))

    def test_append_and_first_version(self):
        self.reference('第一版。')
        self.reference('第二版。')
        self.ask('把你第一次讲解的版本追加到当前笔记最后。')
        self.assertEqual(self.draft()['text'], '第一版。')
        self.apply()
        self.assertEqual(read_notes()[0]['content'], self.note['content'] + '\n\n第一版。')

    def test_append_target_survives_source_clarification(self):
        self.ask('把刚才讲解追加到第六节末尾。')
        self.reference()
        self.ask('第一次讲解。')
        self.assertEqual(self.draft()['edit_mode'], 'insert')
        self.apply()
        self.assertEqual(read_notes()[0]['content'], self.note['content'].replace('旧公式。', '旧公式。\n\n' + self.text))

    def test_status_message_does_not_replace_substantive_reference(self):
        self.reference()
        self.conversations.finish('alice', self.cid, [{'role': 'user', 'content': '失败'}, {'role': 'assistant', 'content': '无法确定范围。'}])
        self.ask('把刚才的讲解追加到当前笔记最后。')
        self.assertEqual(self.draft()['text'], self.text)

    def test_cancel_and_ambiguous_combination_do_not_edit(self):
        self.reference()
        self.ask('把刚才的讲解放进笔记。')
        self.ask('取消这次操作。')
        self.assertIsNone(self.conversations.pending_edit('alice', self.cid))
        self.ask('连同刚才的例子一起保存到笔记最后。')
        self.assertEqual(g.agent_rewrite_previews, [])
        self.assertEqual(read_notes()[0]['content'], self.note['content'])

    def test_missing_reply_and_foreign_id_are_rejected(self):
        self.ask('把刚才的讲解追加到当前笔记最后。')
        self.assertFalse(g.agent_rewrite_previews)
        self.reference()
        other = self.conversations.create('bob')
        self.conversations.finish('bob', other, [{'role': 'assistant', 'content': '秘密'}], reply_reference={'kind': 'explain'})
        foreign = self.conversations.reply_references('bob', other)[0]['message_id']
        self.ask(f'把消息 {foreign} 追加到当前笔记最后。')
        self.assertFalse(g.agent_rewrite_previews)

    def test_note_change_invalidates_pending_edit(self):
        self.reference()
        self.ask('把刚才的讲解放进笔记。')
        write_json_list(DATA_FILE, [{**self.note, 'content': self.note['content'] + '\n新内容。'}])
        self.ask('替换第六节。')
        self.assertFalse(g.agent_rewrite_previews)
        self.assertIsNone(self.conversations.pending_edit('alice', self.cid))

    def test_bare_heading_can_complete_a_clarification(self):
        self.reference()
        self.ask('用刚才的讲解替换第八节。')
        self.assertFalse(g.agent_rewrite_previews)
        self.ask('六、范德蒙德行列式')
        self.assertEqual(self.draft()['selection']['text'], '旧公式。')

    def test_source_clarification_keeps_previously_specified_target(self):
        self.reference('第一版。')
        self.reference('第二版。')
        self.ask('把之前那个回答替换第六节。')
        self.assertFalse(g.agent_rewrite_previews)
        self.ask('就用你第一次讲解的版本。')
        self.assertEqual(self.draft()['text'], '第一版。')
        self.assertEqual(self.draft()['selection']['text'], '旧公式。')

    def test_pending_expiry_and_same_user_other_conversation(self):
        source = self.reference()
        other = self.conversations.create('alice')
        from services.agent_conversation_service import ConversationError
        with self.assertRaises(ConversationError):
            self.conversations.get_reply_reference('alice', other, source)
        self.ask('把刚才的讲解放进笔记。')
        self.conversations._items[self.cid]['pending_edit']['created_at'] -= 601
        self.assertIn('过期', self.ask('替换第六节。'))
        self.assertFalse(g.agent_rewrite_previews)

    def test_eviction_does_not_renumber_the_first_explanation(self):
        for index in range(21):
            self.reference(f'版本{index + 1}。')
        self.ask('把你第一次讲解的版本追加到当前笔记最后。')
        self.assertFalse(g.agent_rewrite_previews)

    def test_new_learning_request_does_not_complete_a_pending_write(self):
        self.reference()
        self.ask('把刚才的讲解替换到笔记。')
        with patch('services.agent_note_service.generate_note_explanation', return_value='新的完整讲解。') as generate:
            self.assertEqual(self.ask('详细讲解第二段，不要修改笔记。'), '新的完整讲解。')
        generate.assert_called_once()
        self.assertFalse(g.agent_rewrite_previews)
        self.assertIsNone(self.conversations.pending_edit('alice', self.cid))

    def test_failed_edit_does_not_register_its_error_as_explanation(self):
        with patch('services.agent_note_service.generate_note_explanation', return_value='# 越级标题\n\n说明。'):
            self.ask('详细讲解第六节，然后替换原文。')
        self.assertFalse(self.conversations.reply_references('alice', self.cid))
        self.assertIsNone(g.agent_reply_reference)
        self.assertFalse(g.agent_rewrite_previews)

    def test_bare_note_title_completes_missing_note_context(self):
        self.reference()
        g.agent_note_context = {}
        self.ask('把刚才的讲解追加到笔记最后。')
        self.assertFalse(g.agent_rewrite_previews)
        self.ask('数据库课堂')
        self.assertEqual(self.draft()['text'], self.text)
        self.assertEqual(self.draft()['note_id'], 'note-one')

    def test_look_source_and_target_must_share_owned_account(self):
        origin = {**self.note, 'id': 'source-note', 'source_type': 'look', 'source': {'account_id': 'account-a'}}
        target = {**self.note, 'source_type': 'look', 'source': {'account_id': 'account-b'}}
        write_json_list(DATA_FILE, [origin, target])
        self.conversations.finish('alice', self.cid, [{'role': 'assistant', 'content': self.text}],
                                  reply_reference={'kind': 'explain', 'note_id': 'source-note'})
        with patch('services.tongji_account_service.get_tongji_account_service'):
            answer = self.ask('把刚才的讲解追加到当前笔记最后。')
        self.assertIn('不同课堂账号', answer)
        self.assertFalse(g.agent_rewrite_previews)

    def test_source_account_is_rechecked_when_applying(self):
        origin = {**self.note, 'id': 'source-note', 'source_type': 'look', 'source': {'account_id': 'account-a'}}
        write_json_list(DATA_FILE, [origin, self.note])
        self.conversations.finish('alice', self.cid, [{'role': 'assistant', 'content': self.text}],
                                  reply_reference={'kind': 'explain', 'note_id': 'source-note'})
        with patch('services.tongji_account_service.get_tongji_account_service'):
            self.ask('把刚才的讲解追加到当前笔记最后。')
        from services.tongji_account_service import AccountNotFoundError
        from services.agent_action_service import ActionError
        with patch('services.tongji_account_service.get_tongji_account_service') as accounts:
            accounts.return_value.get_owned_account.side_effect = AccountNotFoundError()
            with self.assertRaises(ActionError):
                self.apply()
        self.assertEqual(next(n for n in read_notes() if n['id'] == 'note-one')['content'], self.note['content'])

    def test_explanation_and_write_clarification_keep_only_canonical_content(self):
        with patch('services.agent_note_service.generate_note_explanation', return_value=self.text):
            self.assertIn('希望替换', self.ask('详细讲解第二段并写入笔记。'))
        self.assertFalse(g.agent_rewrite_previews)
        self.ask('追加到笔记最后。')
        self.assertEqual(self.draft()['text'], self.text)
        self.assertNotIn('希望替换', self.draft()['text'])

    def test_same_turn_explanation_and_replacement_is_read_only(self):
        with patch('services.agent_note_service.generate_note_explanation', return_value=self.text) as generate:
            self.ask('详细讲解第二段，然后替换原文。')
        generate.assert_called_once()
        self.assertEqual(self.draft()['selection']['text'], '第二段。')
        self.assertEqual(self.draft()['text'], self.text)
        self.assertEqual(read_notes()[0]['content'], self.note['content'])
