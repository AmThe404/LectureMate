"""Local rewrite acceptance at the real query/preview/apply boundary (LLM mocked)."""
import tempfile
from pathlib import Path
from unittest.mock import patch

from flask import g

from services.agent_note_service import NoteProcessingError, process_note, validate_note_context
from services.note_service import commit_note_changes, note_revision, read_notes
from tests.test_agent_rewrite_apply import AgentRewriteApplyTests as _RewriteTests
from tests.test_agent_note_processing import AgentNoteTestCase


class LocalRewriteTests(AgentNoteTestCase):
    query = _RewriteTests.query
    call = staticmethod(_RewriteTests.call)
    apply = _RewriteTests.apply

    def setUp(self):
        super().setUp()
        from services.agent_action_service import ActionStore, SaveNoteResultAction
        from services.agent_rate_limiter import AgentRateLimiter
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id='alice', username='alice')
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actions = ActionStore(Path(directory.name) / 'actions.json', {'save_note_result': SaveNoteResultAction()})
        self.addCleanup(self.actions.close)
        for target, value in [('routes.voice_agent_routes.conversation_store', self.conversations),
                              ('routes.voice_agent_routes.action_store', self.actions),
                              ('services.agent_action_service.action_store', self.actions),
                              ('routes.voice_agent_routes.rate_limiter', AgentRateLimiter())]:
            item = patch(target, value)
            item.start()
            self.addCleanup(item.stop)

    def content(self, text):
        note = read_notes()[0]
        commit_note_changes(note['id'], note_revision(note), {'content': text})
        return text

    def preview(self, request, replacement='改写后的第二段。', args=None, context=None):
        with patch('services.ai_service.rewrite_text', return_value={'rewritten_content': replacement}) as llm:
            response = self.query(request, iter([
                self.call('process_note', {'operation': 'rewrite', **(args or {})}),
                {'content': '模型不应扩写整篇', 'tool_calls': []}]), context or {'note_id': 'note-one'})
        return response, llm

    def test_second_paragraph_only_generated_previewed_and_applied(self):
        original = self.content('# 标题\n\n第一段。\n软换行。\n\n第二段。\n\n- 列表\n\n```py\n代码\n```\n\n$$\nx=2\n$$\n\n最后一段。\n')
        response, llm = self.preview('帮我改写当前页面笔记的第二段', args={'scope': 'note'})
        self.assertTrue(response['success'], response)
        llm.assert_called_once()
        self.assertEqual(llm.call_args.args[0], '第二段。')
        preview = response['data']['rewrite_previews'][0]
        self.assertEqual(preview['source_text'], '第二段。')
        self.assertEqual(preview['target_label'], '第 2 段')
        self.assertNotIn('第一段', response['data']['answer'])
        self.assertEqual(read_notes()[0]['content'], original)
        applied = self.apply(preview['result_id'])
        self.assertEqual(applied.status_code, 200, applied.get_json())
        self.assertEqual(read_notes()[0]['content'], original.replace('第二段。', '改写后的第二段。'))

    def test_first_last_and_duplicate_paragraphs_have_exact_positions(self):
        for command, expected in [('优化第一段的表达', '新。\n\n重复。\n\n重复。'),
                                  ('将最后一段改成学术风格', '重复。\n\n重复。\n\n新。')]:
            with self.subTest(command=command):
                self.content('重复。\n\n重复。\n\n重复。')
                response, llm = self.preview(command, '新。')
                self.assertTrue(response['success'], response)
                self.assertEqual(llm.call_args.args[0], '重复。')
                self.assertEqual(self.apply(response['data']['rewrite_previews'][0]['result_id']).status_code, 200)
                self.assertEqual(read_notes()[0]['content'], expected)

    def test_missing_or_ambiguous_local_request_never_calls_rewrite(self):
        self.content('第一段。\n\n第二段。')
        for command in ['改写第九段', '改写第二段和第一段', '改写这一章节', '优化倒数第二段', '改写选中的内容']:
            with self.subTest(command=command):
                response, llm = self.preview(command)
                self.assertFalse(response['data'].get('rewrite_previews'), response)
                llm.assert_not_called()

    def test_long_note_local_input_is_bounded_and_full_note_rejected(self):
        self.content('第一段。\n\n第二段。\n\n' + '长文。' * 10000)
        response, llm = self.preview('把第三段写得更简洁', args={'scope': 'note'})
        llm.assert_not_called()
        self.assertFalse(response['data'].get('rewrite_previews'), response)
        response, llm = self.preview('改写第二段')
        self.assertEqual(llm.call_args.args[0], '第二段。')
        self.assertTrue(response['data']['rewrite_previews'])
        response, llm = self.preview('改写整篇笔记')
        llm.assert_not_called()
        self.assertFalse(response['data'].get('rewrite_previews'), response)

    def test_selection_positions_allow_duplicate_text_and_emoji(self):
        original = self.content('😀重复文字。\n\n重复文字。')
        start = original.rindex('重复文字')
        response, llm = self.preview('精简我选中的文字', '精简。', context={
            'note_id': 'note-one', 'selection': {'text': '重复文字。', 'start': start, 'end': len(original)}})
        self.assertTrue(response['success'], response)
        self.assertEqual(llm.call_args.args[0], '重复文字。')
        self.assertEqual(self.apply(response['data']['rewrite_previews'][0]['result_id']).status_code, 200)
        self.assertEqual(read_notes()[0]['content'], '😀重复文字。\n\n精简。')

    def test_missing_forged_and_stale_selection_fail_closed(self):
        original = self.content('第一段。\n\n第二段。')
        for selection in [{'text': '第二段。'}, {'text': '第二段。', 'start': 0, 'end': 4},
                          {'text': '第一段。', 'start': True, 'end': 4},
                          {'text': '第二段。', 'start': -4, 'end': len(original)}]:
            with self.subTest(selection=selection), self.assertRaises(NoteProcessingError):
                validate_note_context('alice', {'note_id': 'note-one', 'selection': selection})
        g.agent_note_context = validate_note_context('alice', {'note_id': 'note-one', 'selection': {
            'text': '第二段。', 'start': 6, 'end': 10}})
        self.content('第一段。\n\n内容改变')
        g.agent_user_text = '改写选区'
        with patch('services.ai_service.rewrite_text') as llm, self.assertRaises(NoteProcessingError):
            process_note('alice', {'operation': 'rewrite', 'scope': 'selection'})
        llm.assert_not_called()

    def test_cross_paragraph_selection_and_complex_selection(self):
        self.content('第一段。\n\n第二段。\n\n第三段。')
        response, _ = self.preview('改写选区', '合并后的两段。', context={'note_id': 'note-one', 'selection': {
            'text': '第一段。\n\n第二段。', 'start': 0, 'end': 10}})
        self.assertTrue(response['success'], response)
        self.assertEqual(self.apply(response['data']['rewrite_previews'][0]['result_id']).status_code, 200)
        self.assertEqual(read_notes()[0]['content'], '合并后的两段。\n\n第三段。')
        self.content('正文。\n\n```py\nx=1\n```')
        context = {'note_id': 'note-one', 'selection': {'text': 'x=1', 'start': 11, 'end': 14}}
        response, llm = self.preview('改写选区', context=context)
        llm.assert_not_called()
        self.assertFalse(response['data'].get('rewrite_previews'), response)
        # A valid raw range in code must not break unrelated read-only tools.
        g.agent_note_context = validate_note_context('alice', context)
        g.agent_user_text = '搜索当前笔记'
        self.assertEqual(process_note('alice', {'operation': 'search', 'query': '正文'})['total'], 1)

    def test_section_body_only_and_heading_hierarchy_preserved(self):
        original = self.content('# 课程\n\n引言。\n\n## 系统设计\n\n设计正文。\n\n### 组件\n\n组件正文。\n\n## 实验结果\n\n结果。')
        replacement = '新的设计。\n\n### 组件\n\n新的组件。'
        response, llm = self.preview('改写“系统设计”章节', replacement)
        self.assertTrue(response['success'], response)
        self.assertEqual(llm.call_args.args[0], '设计正文。\n\n### 组件\n\n组件正文。')
        self.assertEqual(self.apply(response['data']['rewrite_previews'][0]['result_id']).status_code, 200)
        self.assertEqual(read_notes()[0]['content'], original.replace('设计正文。\n\n### 组件\n\n组件正文。', replacement))

    def test_section_ordinal_and_duplicate_headings(self):
        self.content('# 课程\n\n## 第一节\n\n甲。\n\n## 第二节\n\n乙。\n\n## 第三节\n\n丙。')
        response, llm = self.preview('精简第三节', '精简。')
        self.assertEqual(llm.call_args.args[0], '丙。')
        self.assertEqual(self.apply(response['data']['rewrite_previews'][0]['result_id']).status_code, 200)
        self.content('## 系统设计\n\n甲。\n\n## 系统设计\n\n乙。')
        response, llm = self.preview('优化“系统设计”标题下的内容')
        llm.assert_not_called()
        self.assertFalse(response['data'].get('rewrite_previews'), response)

    def test_section_name_is_not_mistaken_for_another_notes_title(self):
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE
        original = self.content('## 系统设计\n\n当前页面的章节正文。')
        notes = read_notes()
        write_json_list(DATA_FILE, [*notes, {**self.note, 'id': 'other-note', 'title': '系统设计',
                                           'content': '## 系统设计\n\n另一篇笔记的正文。'}])
        for title in ['“系统设计”', '《系统设计》']:
            response, llm = self.preview(f'改写{title}章节', '新的正文。')
            self.assertTrue(response['success'], response)
            self.assertEqual(llm.call_args.args[0], '当前页面的章节正文。')
            self.assertEqual(response['data']['rewrite_previews'][0]['note_id'], 'note-one')
        self.assertEqual(read_notes()[0]['content'], original)

    def test_heading_changes_or_extra_blocks_are_not_applicable(self):
        self.content('第一段。\n\n第二段。')
        response, _ = self.preview('改写第二段', '# 新标题\n\n整篇笔记')
        self.assertFalse(response['data'].get('rewrite_previews'), response)
        self.content('## 设计\n\n正文。\n\n### 组件\n\n正文。')
        response, _ = self.preview('改写“设计”章节', '丢失子标题的内容')
        self.assertFalse(response['data'].get('rewrite_previews'), response)

    def test_local_conflict_and_duplicate_apply_keep_content_safe(self):
        self.content('第一段。\n\n第二段。')
        response, _ = self.preview('改写第二段')
        result_id = response['data']['rewrite_previews'][0]['result_id']
        self.content('第一段。\n\n用户修改的第二段。')
        self.assertEqual(self.apply(result_id).status_code, 409)
        self.assertEqual(read_notes()[0]['content'], '第一段。\n\n用户修改的第二段。')
        response, _ = self.preview('改写第二段')
        result_id = response['data']['rewrite_previews'][0]['result_id']
        self.assertEqual(self.apply(result_id).status_code, 200)
        saved = read_notes()[0]
        self.assertEqual(self.apply(result_id).status_code, 200)
        self.assertEqual(read_notes()[0], saved)

    def test_local_write_failure_does_not_partially_write(self):
        original = self.content('第一段。\n\n第二段。')
        response, _ = self.preview('改写第二段')
        result_id = response['data']['rewrite_previews'][0]['result_id']
        with patch('services.note_service.commit_note_changes', side_effect=OSError('mock disk failure')):
            self.assertEqual(self.apply(result_id).status_code, 503)
        self.assertEqual(read_notes()[0]['content'], original)
        self.assertEqual(self.apply(result_id).status_code, 200)

    def test_explicit_whole_note_still_rewrites_everything(self):
        original = self.content('第一段。\n\n第二段。')
        response, llm = self.preview('将全文调整为学术风格', '全文的新内容。')
        self.assertEqual(llm.call_args.args[0], original)
        self.assertEqual(self.apply(response['data']['rewrite_previews'][0]['result_id']).status_code, 200)
        self.assertEqual(read_notes()[0]['content'], '全文的新内容。')

    def test_tool_contract_accepts_numeric_indices_and_chinese_section_title(self):
        from services.voice_agent_service import _validate
        self.assertEqual(_validate('process_note', {'operation': 'rewrite', 'scope': 'paragraph', 'paragraph_index': 2})['paragraph_index'], 2)
        self.assertEqual(_validate('process_note', {'operation': 'rewrite', 'scope': 'section', 'section_title': '系统设计'})['section_title'], '系统设计')

    def test_course_local_rewrite_retains_account_permission_checks(self):
        from unittest.mock import Mock
        from services.storage_service import write_json_list
        from services.tongji_account_service import AccountNotFoundError
        from utils.config import DATA_FILE
        original = '第一段。\n\n第二段。'
        write_json_list(DATA_FILE, [{**self.note, 'content': original, 'source_type': 'look',
                                   'source': {'account_id': 'account', 'course_id': 'course', 'lecture_id': 'lecture'}}])
        manager = Mock()
        with patch('services.tongji_account_service.get_tongji_account_service', return_value=manager):
            response, _ = self.preview('改写第二段')
            self.assertTrue(response['success'], response)
            result_id = response['data']['rewrite_previews'][0]['result_id']
            manager.get_owned_account.side_effect = AccountNotFoundError('revoked')
            self.assertGreaterEqual(self.apply(result_id).status_code, 400)
            self.assertEqual(read_notes()[0]['content'], original)
            manager.get_owned_account.side_effect = None
            response, _ = self.preview('改写第二段')
            self.assertEqual(self.apply(response['data']['rewrite_previews'][0]['result_id']).status_code, 200)
            self.assertEqual(read_notes()[0]['content'], '第一段。\n\n改写后的第二段。')
            self.assertEqual(read_notes()[0]['content_origin'], 'user_modified')
