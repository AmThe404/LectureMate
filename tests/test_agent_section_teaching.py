"""Chapter-grounded teaching reads the current note and never prepares an edit."""
import json
from unittest.mock import Mock, patch

from services.storage_service import write_json_list
from services.note_service import read_notes
from services.note_explanation_service import generate_note_explanation
from tests.test_agent_note_processing import AgentNoteTestCase
from utils.config import DATA_FILE


REQUEST = '请先阅读当前笔记的第四部分，根据这一部分的知识点，自行编写一段合适的示例代码，并进行详细讲解。先在对话中展示结果，不要直接修改笔记。'
ANSWER = '```python\ndef merge(left, right):\n    return sorted(left + right)\n```\n\n这段示例演示有序序列的合并；教学实现可进一步使用双指针。'


class SectionTeachingTests(AgentNoteTestCase):
    def setUp(self):
        super().setUp()
        self.note['content'] = '# 算法笔记\n\n## 一、概述\n\n第一部分。\n\n## 二、准备\n\n第二部分。\n\n### 四、子标题\n\n不能当第四部分。\n\n## 三、基础\n\n第三部分。\n\n## 四、归并排序\n\n分治后合并两个有序序列。\n\n### 实现细节\n\n合并时使用双指针。\n\n## 五、其他\n\n不应读取的其他部分。'
        write_json_list(DATA_FILE, [self.note])
        self.original = read_notes()
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id='alice', username='alice')

    def ask(self, text, expected_source=None):
        llm = Mock()
        llm.generate_text.return_value = ANSWER
        with patch('routes.voice_agent_routes.conversation_store', self.conversations), \
             patch('services.voice_agent_service.get_llm_service', side_effect=AssertionError('no tool-routing model needed')), \
             patch('services.note_explanation_service.get_llm_service', return_value=llm), \
             patch('services.agent_note_service.generate_note_explanation', wraps=generate_note_explanation) as explain, \
             patch('services.agent_action_service.action_store.propose') as propose, \
             patch('services.agent_note_edit_service.prepare_edit') as edit:
            response = self.client.post('/api/voice-agent/query', json={
                'text': text, 'conversation_id': self.cid, 'note_context': {'note_id': self.note['id']}})
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()['data']
        self.assertEqual(data['rewrite_previews'], [])
        self.assertEqual(data['actions'], [])
        self.assertFalse(data['notes_changed'])
        self.assertEqual(read_notes(), self.original)
        propose.assert_not_called()
        edit.assert_not_called()
        if expected_source is not None:
            self.assertEqual(data['answer'], ANSWER)
            explain.assert_called_once()
            self.assertEqual(explain.call_args.args[0], expected_source)
            self.assertEqual(explain.call_args.kwargs['instructions'], text)
            prompt, payload = llm.generate_text.call_args.args
            self.assertIn('不修改或保存笔记', prompt)
            self.assertEqual(json.loads(payload)['目标原文'], expected_source)
            self.assertEqual(json.loads(payload)['当前问题'], text)
        else:
            explain.assert_not_called()
        return data['answer']

    def test_exact_reported_instruction_uses_current_note_and_only_fourth_chapter(self):
        self.ask(REQUEST, '分治后合并两个有序序列。\n\n### 实现细节\n\n合并时使用双指针。')

    def test_repeated_same_section_and_deictic_reference_are_one_target(self):
        for target in ('第四部分，根据第四部分的知识点', '第四章，根据这一段的知识点'):
            with self.subTest(target=target):
                self.ask(REQUEST.replace('第四部分，根据这一部分的知识点', target),
                         '分治后合并两个有序序列。\n\n### 实现细节\n\n合并时使用双指针。')

    def test_quoted_and_exact_unquoted_titles_are_read_without_manual_selection(self):
        for target in ('“四、归并排序”', '四、归并排序'):
            with self.subTest(target=target):
                self.ask(REQUEST.replace('第四部分', target),
                         '分治后合并两个有序序列。\n\n### 实现细节\n\n合并时使用双指针。')

    def test_missing_and_duplicate_chapters_give_specific_reasons(self):
        self.assertIn('不存在', self.ask(REQUEST.replace('第四部分', '第九部分')))
        self.note['content'] += '\n\n## 四、归并排序\n\n重复章节。'
        write_json_list(DATA_FILE, [self.note])
        self.original = read_notes()
        self.assertIn('不唯一', self.ask(REQUEST.replace('第四部分', '“四、归并排序”')))

    def test_real_multiple_ranges_are_still_ambiguous(self):
        self.assertIn('一次指定', self.ask(REQUEST.replace('第四部分', '第三部分和第四部分')))
        self.assertIn('不同范围', self.ask(REQUEST.replace('第四部分', '第四部分和“四、子标题”')))

    def test_same_section_by_number_and_title_is_consistent(self):
        self.ask(REQUEST.replace('第四部分', '第四部分“四、归并排序”'),
                 '分治后合并两个有序序列。\n\n### 实现细节\n\n合并时使用双指针。')

    def test_negated_edit_ranges_are_not_additional_read_targets(self):
        self.ask(REQUEST.replace('不要直接修改笔记', '不要改写整篇笔记或替换第二段'),
                 '分治后合并两个有序序列。\n\n### 实现细节\n\n合并时使用双指针。')

    def test_explicit_editor_selection_is_not_merged_into_a_different_chapter(self):
        self.assertIn('一次指定', self.ask(REQUEST.replace('第四部分', '第四部分和选区')))

    def test_editor_deictic_ranges_remain_ambiguous_for_actual_rewrites(self):
        from services.agent_note_service import NoteProcessingError, _rewrite_target
        with self.assertRaises(NoteProcessingError):
            _rewrite_target(self.note['content'], {'operation': 'rewrite'}, None, '改写第四部分和这一段')

    def test_foreign_current_note_is_rejected_before_generation(self):
        write_json_list(DATA_FILE, [self.note, {**self.note, 'id': 'foreign', 'user_id': 'bob'}])
        original = read_notes()
        with patch('services.agent_note_service.generate_note_explanation') as explain:
            response = self.client.post('/api/voice-agent/query', json={
                'text': REQUEST, 'conversation_id': self.cid, 'note_context': {'note_id': 'foreign'}})
        self.assertEqual(response.status_code, 404)
        explain.assert_not_called()
        self.assertEqual(read_notes(), original)

    def test_learning_request_cannot_complete_pending_code_edit(self):
        self.conversations.pending_edit('alice', self.cid, update={'prepared_args': {
            'source': 'code', 'mode': 'append'}, 'note_id': self.note['id'],
            'request': '把刚才代码追加到笔记末尾'})
        self.ask(REQUEST, '分治后合并两个有序序列。\n\n### 实现细节\n\n合并时使用双指针。')
        self.assertIsNone(self.conversations.pending_edit('alice', self.cid))
