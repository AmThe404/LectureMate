"""Separate copied content from deterministic Markdown edit locations."""
import tempfile
from pathlib import Path
from unittest.mock import patch

from flask import g

from services.agent_action_service import ActionStore, SaveNoteResultAction
from services.agent_action_service import ActionError
from services.agent_conversation_service import ConversationError
from services.agent_note_service import NoteProcessingError
from services.note_service import read_notes
from services.storage_service import write_json_list
from tests.test_agent_note_processing import AgentNoteTestCase
from utils.config import DATA_FILE


class PreparedEditTests(AgentNoteTestCase):
    def setUp(self):
        super().setUp()
        self.original = '# 笔记\n\n## 一、基础\n\n第一段。\n\n## 二、原理\n\n第二段。\n\n### 四、子标题\n\n子正文。\n\n## 三、用法\n\n第三段。\n\n## 四、示例\n\n第四段。\n\n### 子节\n\n子节内容。\n\n## 五、总结\n\n保留这段。'
        self.note['content'] = self.original
        write_json_list(DATA_FILE, [self.note])
        g.agent_note_target = self.note['id']
        g.agent_rewrite_previews = []
        self.code = '```python\r\nif True:\r\n    print("原样")\r\n```'
        self.reference(self.code)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actions = ActionStore(Path(directory.name) / 'actions.json', {'save_note_result': SaveNoteResultAction()})
        self.addCleanup(self.actions.close)

    def reference(self, text):
        self.conversations.finish('alice', self.cid, [
            {'role': 'user', 'content': '给出示例'}, {'role': 'assistant', 'content': text}],
            reply_reference={'kind': 'answer'})
        return self.conversations.reply_references('alice', self.cid)[-1]['message_id']

    def prepare(self, request, **args):
        from services.agent_note_edit_prepare import prepare_note_edit
        g.agent_user_text = request
        return prepare_note_edit('alice', args)

    def apply(self, result):
        self.assertEqual(read_notes()[0]['content'], self.original)
        action = self.actions.apply_rewrite('alice', self.cid, result['result_id'])
        self.assertEqual(action['status'], 'succeeded')
        self.assertEqual(self.actions.apply_rewrite('alice', self.cid, result['result_id'])['action_id'], action['action_id'])
        return read_notes()[0]['content']

    def test_natural_code_reference_clarifies_then_appends_inside_fourth_section(self):
        from services.voice_agent_service import run_voice_agent
        with patch('services.voice_agent_service.get_llm_service', side_effect=AssertionError('deterministic edit')):
            first = run_voice_agent('把刚才的代码写入笔记。', 'alice')
            self.assertIn('位置', first)
            answer = run_voice_agent('把这段代码追加到笔记第四部分最后。', 'alice')
        self.assertIn('预览', answer)
        draft = g.agent_rewrite_previews[-1]
        updated = self.apply(draft)
        self.assertEqual(updated, self.original.replace('子节内容。', '子节内容。\n\n' + self.code))

    def test_original_reported_wording_keeps_code_source_separate_from_destination(self):
        from services.voice_agent_service import run_voice_agent
        with patch('services.voice_agent_service.get_llm_service', side_effect=AssertionError('no model')):
            first = run_voice_agent('能否把这段代码部分写入笔记？', 'alice')
            self.assertIn('位置', first)
            answer = run_voice_agent('能否把这段代码部分追加写入到笔记的第四部分的最后？', 'alice')
        self.assertIn('预览', answer)
        self.assertEqual(self.apply(g.agent_rewrite_previews[-1]),
                         self.original.replace('子节内容。', '子节内容。\n\n' + self.code))

    def test_section_number_title_and_position_boundaries(self):
        for request, args, marker, before in (
            ('把这段代码追加到第四章末尾', {}, '子节内容。', False),
            ('把这段代码插入第三节开头', {}, '第三段。', True),
            ('把这段代码插入“四、示例”之前', {}, '## 四、示例', True),
            ('把这段代码插入第四部分之后', {}, '## 五、总结', True),
            ('把这段代码插入第二段前面', {}, '第二段。', True),
        ):
            with self.subTest(request=request):
                result = self.prepare(request, source='code', mode='insert', **args)
                draft = self.conversations.get_note_result('alice', self.cid, result['result_id'])
                at = draft['selection']['end']
                self.assertLessEqual(at, self.original.index(marker) if before else len(self.original))
                if not before:
                    self.assertEqual(self.original[:at].rstrip()[-len(marker):], marker)

    def test_explanation_append_uses_section_end_including_subsections(self):
        from services.agent_note_edit_service import present_explanation
        from services.agent_note_service import _fingerprint
        from services.note_rewrite_target import resolve_target
        draft = {'note_id': self.note['id'], 'text': '补充讲解。', 'operation': 'explain',
                 'selection': resolve_target(self.original, 'section', section_index=4),
                 'source_text': '第四段。', 'note_hash': _fingerprint(self.note)}
        present_explanation('alice', draft, '讲解并追加到第四部分末尾')
        self.apply(g.agent_rewrite_previews[-1])
        self.assertEqual(read_notes()[0]['content'], self.original.replace('子节内容。', '子节内容。\n\n补充讲解。'))

    def test_multiple_code_blocks_need_choice_and_copy_exact_selected_block(self):
        self.reference(self.code + '\n\n```js\n  alert(1);\n```')
        with self.assertRaisesRegex(NoteProcessingError, '代码块'):
            self.prepare('把这段代码追加到笔记末尾', source='code', mode='append')
        result = self.prepare('把刚才回答的第二个代码块追加到笔记末尾', source='code', mode='append', code_index=2)
        self.assertTrue(self.apply(result).endswith('```js\n  alert(1);\n```'))

    def test_code_source_ordinal_is_not_a_target_paragraph_ordinal(self):
        self.reference(self.code + '\n\n```js\nalert(1)\n```')
        result = self.prepare('把刚才回答的第一段代码追加到第四部分末尾', source='code', mode='append')
        self.assertIn('内部末尾', result['target_label'])
        self.assertTrue(result['text'].startswith('```python'))

    def test_current_input_and_new_sibling_section(self):
        text = '## 新增案例\n\n```python\n    pass\n```'
        result = self.prepare('在第四部分之后插入以下内容：\n' + text,
                              source='input', text=text, mode='insert', scope='section', section_index=4, position='after')
        updated = self.apply(result)
        self.assertLess(updated.index(text), updated.index('## 五、总结'))
        self.assertIn('### 子节\n\n子节内容。', updated)

    def test_missing_ambiguous_or_unbound_sources_never_make_previews(self):
        for args in (
            dict(source='code', mode='insert', scope='section', section_index=99, position='end'),
            dict(source='reply', message_id='0' * 32, mode='append'),
            dict(source='input', text='模型杜撰的正文', mode='append'),
        ):
            with self.subTest(args=args), self.assertRaises(Exception):
                self.prepare('把内容追加到指定章节末尾', **args)
        self.assertEqual(g.agent_rewrite_previews, [])
        self.assertEqual(read_notes()[0]['content'], self.original)

    def test_scoped_append_cannot_fall_back_to_document_end(self):
        result = self.prepare('把这段代码追加到第四部分末尾', source='code', mode='append', scope='note')
        updated = self.apply(result)
        self.assertLess(updated.index(self.code), updated.index('## 五、总结'))

    def test_unique_title_and_duplicate_title_are_not_guessed(self):
        result = self.prepare('把这段代码插入“四、示例”末尾', source='code', mode='insert')
        self.assertIn('内部末尾', result['target_label'])
        self.note['content'] += '\n\n## 四、示例\n\n重复。'
        write_json_list(DATA_FILE, [self.note])
        with self.assertRaisesRegex(Exception, '不唯一'):
            self.prepare('把代码插入“四、示例”末尾', source='code', mode='insert')

    def test_replace_changes_only_the_chosen_section_body(self):
        result = self.prepare('把刚才的代码替换第四部分', source='code', mode='replace')
        updated = self.apply(result)
        self.assertEqual(updated, self.original.replace('第四段。\n\n### 子节\n\n子节内容。', self.code))

    def test_before_after_and_section_start_are_persisted_at_exact_boundaries(self):
        from services.agent_action_service import SaveNoteResultAction
        for request, marker, prefix in (
            ('把这段代码插入第四部分之前', '## 四、示例', True),
            ('把这段代码插入第四部分开头', '第四段。', True),
            ('把这段代码插入第四部分之后', '## 五、总结', True),
            ('把这段代码插入第二段之后', '第二段。', False),
        ):
            with self.subTest(request=request):
                write_json_list(DATA_FILE, [self.note])
                result = self.prepare(request, source='code', mode='insert')
                updated = self.apply(result)
                at = self.original.index(marker) + (0 if prefix else len(marker))
                self.assertEqual(updated, SaveNoteResultAction._insert(self.original, at, self.code))

    def test_explicit_current_input_keeps_whitespace_through_tool_validation(self):
        from services.voice_agent_service import _validate
        raw = '  leading\n\ntrailing  \n'
        args = _validate('prepare_note_edit', dict(source='input', text=raw, mode='append'))
        self.assertEqual(args['text'], raw)
        result = self.prepare('把以下内容追加到笔记末尾：\n' + raw, **args)
        self.assertTrue(self.apply(result).endswith(raw))

    def test_cancel_prevents_apply_and_previews_never_persist(self):
        result = self.prepare('把这段代码追加到笔记末尾', source='code', mode='append')
        action = self.actions.propose('alice', self.cid, 'save_note_result', {
            'note_id': self.note['id'], 'result_id': result['result_id'], 'mode': 'append', 'conversation_id': self.cid})
        self.actions.cancel('alice', self.cid, action['action_id'])
        with self.assertRaises(ActionError):
            self.actions.apply_rewrite('alice', self.cid, result['result_id'])
        self.assertEqual(read_notes()[0]['content'], self.original)

    def test_conflict_and_cross_session_or_owner_never_write(self):
        from services.note_service import commit_note_changes, note_revision
        result = self.prepare('把这段代码追加到笔记末尾', source='code', mode='append')
        for owner, cid in (('bob', self.cid), ('alice', self.conversations.create('alice'))):
            with self.subTest(owner=owner, cid=cid), self.assertRaises(ConversationError):
                self.actions.apply_rewrite(owner, cid, result['result_id'])
        with self.assertRaises(ConversationError):
            self.prepare('把指定回答追加到笔记末尾', source='reply', mode='append', message_id='0' * 32)
        commit_note_changes(self.note['id'], note_revision(read_notes()[0]), {'content': '用户的新版本'})
        with self.assertRaises(ActionError):
            self.actions.apply_rewrite('alice', self.cid, result['result_id'])
        self.assertEqual(read_notes()[0]['content'], '用户的新版本')

    def test_foreign_note_and_unrequested_target_cannot_create_preview(self):
        write_json_list(DATA_FILE, [self.note, {**self.note, 'id': 'foreign', 'user_id': 'bob'}])
        with self.assertRaises(NoteProcessingError):
            self.prepare('把代码追加到笔记 foreign 末尾', source='code', mode='append', note_id='foreign')
        with self.assertRaises(NoteProcessingError):
            self.prepare('把代码追加到笔记末尾', source='code', mode='append', note_id='another')
        self.assertFalse(g.agent_rewrite_previews)

    def test_pending_code_choice_keeps_source_and_target_and_can_be_cancelled(self):
        from services.voice_agent_service import run_voice_agent
        self.reference(self.code + '\n\n```js\nconsole.log(2)\n```')
        with patch('services.voice_agent_service.get_llm_service', side_effect=AssertionError('no model')):
            answer = run_voice_agent('把这段代码追加到第四部分最后', 'alice')
            self.assertIn('2 个代码块', answer)
            answer = run_voice_agent('第二个代码块', 'alice')
            self.assertIn('预览', answer)
        self.assertIn('内部末尾', g.agent_rewrite_previews[-1]['target_label'])
        self.assertEqual(g.agent_rewrite_previews[-1]['text'], '```js\nconsole.log(2)\n```')

    def test_actual_tool_loop_and_apply_api_with_mock_model(self):
        from types import SimpleNamespace
        from services.voice_agent_service import run_voice_agent
        from tests.test_voice_agent import FakeClient, reply, tool
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id='alice', username='alice')
        provider = FakeClient([reply([tool('prepare_note_edit', {
            'source': 'code', 'mode': 'insert', 'scope': 'section', 'section_index': 4, 'position': 'end'})])])
        with patch('services.agent_note_edit_service.handle_note_request', return_value=None), \
             patch('routes.voice_agent_routes.conversation_store', self.conversations), \
             patch('routes.voice_agent_routes.action_store', self.actions), \
             patch('services.voice_agent_service.get_llm_service', return_value=SimpleNamespace(
                 base_url='https://example.test', api_key='fake', model='fake')), \
             patch('routes.voice_agent_routes.run_voice_agent', side_effect=lambda text, owner, **kw:
                   run_voice_agent(text, owner, provider, **kw)):
            response = client.post('/api/voice-agent/query', json={
                'text': '把这段代码追加到笔记第四部分最后', 'conversation_id': self.cid,
                'note_context': {'note_id': self.note['id']}})
            self.assertEqual(response.status_code, 200, response.get_json())
            data = response.get_json()['data']
            self.assertEqual(len(data['rewrite_previews']), 1)
            self.assertEqual(read_notes()[0]['content'], self.original)
            preview = data['rewrite_previews'][0]
            applied = client.post(f"/api/voice-agent/note-results/{preview['result_id']}/apply", headers={
                'X-Agent-Conversation-ID': self.cid, 'X-Agent-CSRF': data['action_csrf']})
            self.assertEqual(applied.status_code, 200, applied.get_json())
            updated = read_notes()[0]['content']
            self.assertEqual(updated, self.original.replace('子节内容。', '子节内容。\n\n' + self.code))

    def test_model_cannot_guess_code_block_or_destination(self):
        self.reference(self.code + '\n\n```js\nconsole.log(2)\n```')
        for request, args in (
            ('把这段代码追加到第四部分末尾', dict(source='code', mode='append', code_index=1)),
            ('把刚才回答写入笔记', dict(source='reply', mode='insert', position='end')),
            ('把刚才回答写入笔记', dict(source='reply', mode='insert', scope='section', section_index=4, position='end')),
        ):
            with self.subTest(request=request, args=args), self.assertRaises(NoteProcessingError):
                self.prepare(request, **args)
        self.assertFalse(g.agent_rewrite_previews)

    def test_unknown_quoted_section_or_malformed_ordinal_never_appends_to_document(self):
        for request in ('把这段代码追加到“未知章节”最后', '把这段代码追加到第四个部分最后'):
            with self.subTest(request=request), self.assertRaises(NoteProcessingError):
                self.prepare(request, source='code', mode='append')

    def test_no_source_unclosed_code_and_multiple_replies_require_clarification(self):
        self.reference('没有代码')
        with self.assertRaisesRegex(NoteProcessingError, '没有完整代码块'):
            self.prepare('把这段代码追加到末尾', source='code', mode='append')
        with self.assertRaises(NoteProcessingError):
            self.prepare('把回答追加到笔记末尾', source='reply', mode='append')
        self.reference('```python\nprint(1)')
        with self.assertRaisesRegex(NoteProcessingError, '闭合'):
            self.prepare('把这段代码追加到末尾', source='code', mode='append')

    def test_save_failure_is_atomic_and_retry_uses_same_preview(self):
        result = self.prepare('把这段代码追加到第四部分末尾', source='code', mode='append')
        with patch('services.note_service.commit_note_changes', side_effect=OSError('test disk failure')):
            with self.assertRaises(ActionError):
                self.actions.apply_rewrite('alice', self.cid, result['result_id'])
        self.assertEqual(read_notes()[0]['content'], self.original)
        self.assertIn(self.code, self.apply(result))

    def test_pending_cancellation_and_new_learning_request_do_not_write(self):
        from services.voice_agent_service import run_voice_agent
        with patch('services.voice_agent_service.get_llm_service', side_effect=AssertionError('no model')), \
             patch('services.agent_note_edit_service.generate_note_explanation', return_value='学习解答'):
            run_voice_agent('把刚才的代码写入笔记', 'alice')
            self.assertEqual(run_voice_agent('解释一下事务', 'alice'), '学习解答')
            self.assertIsNone(self.conversations.pending_edit('alice', self.cid))
            run_voice_agent('把刚才的代码写入笔记', 'alice')
            self.assertIn('取消', run_voice_agent('取消', 'alice'))
        self.assertFalse(g.agent_rewrite_previews)
        self.assertEqual(read_notes()[0]['content'], self.original)

    def test_negated_or_quoted_writes_and_capability_questions_do_not_authorize_previews(self):
        for request in ('不要把这段代码追加到笔记末尾', '你能插入代码块吗？'):
            with self.subTest(request=request), self.assertRaises(NoteProcessingError):
                self.prepare(request, source='code', mode='append')
        raw = '```python\n# 写入笔记\npass\n```'
        with self.assertRaises(NoteProcessingError):
            self.prepare('解释代码：\n' + raw, source='input', text=raw, mode='append')

    def test_empty_section_can_receive_content_without_rewrite_range(self):
        self.note['content'] = '# 笔记\n\n## 一、空章\n\n## 二、结尾\n\n其他。'
        write_json_list(DATA_FILE, [self.note])
        result = self.prepare('把这段代码添加到第一部分末尾', source='code', mode='insert')
        draft = self.conversations.get_note_result('alice', self.cid, result['result_id'])
        self.assertLess(draft['selection']['end'], self.note['content'].index('## 二、结尾'))
