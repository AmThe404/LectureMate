"""Corrected tool calls and user-provided material retain their real outcome."""
import unittest
from unittest.mock import patch

from services import ai_service
from tests import test_agent_note_navigation as navigation


class ReplyRecoveryTests(unittest.TestCase):
    setUp = navigation.NoteNavigationTests.setUp
    run_agent = navigation.NoteNavigationTests.run_agent

    def test_corrected_invalid_call_can_publish_successful_navigation(self):
        answer, _, target, _ = self.run_agent('打开笔记 n1', [
            navigation.reply(navigation.call('unknown_tool', {})),
            navigation.reply(navigation.call('open_note', {'note_id': 'n1'})), navigation.reply()])
        self.assertEqual(target['note_id'], 'n1')
        self.assertNotIn('未完成', answer)

    def test_retry_same_read_target_resolves_only_its_failure(self):
        from services.voice_agent_service import AgentError, _execute
        count = [0]
        def execute(name, args, user, **kw):
            if name == 'get_note_detail' and args['note_id'] == 'n1':
                count[0] += 1
                if count[0] == 1:
                    raise AgentError('temporary unavailable', 503)
            return _execute(name, args, user, **kw)
        with patch('services.voice_agent_service._execute', side_effect=execute):
            answer, _, _, _ = self.run_agent('读取笔记 n1', [
                navigation.reply(navigation.call('get_note_detail', {'note_id': 'n1'})),
                navigation.reply(navigation.call('get_note_detail', {'note_id': 'n1'})),
                navigation.reply(content='已读取正文。')])
        self.assertEqual(answer, '已读取正文。')

    def test_success_for_another_target_does_not_hide_unresolved_failure(self):
        answer, _, _, _ = self.run_agent('读取笔记 missing 和 n2', [
            navigation.reply(navigation.call('get_note_detail', {'note_id': 'missing'}),
                             navigation.call('get_note_detail', {'note_id': 'n2'}, 'second')),
            navigation.reply(content='全部成功。')])
        self.assertIn('未完成', answer)
        self.assertNotEqual(answer, '全部成功。')

    def test_invalid_arguments_for_one_target_are_not_cleared_by_another(self):
        answer, _, _, _ = self.run_agent('读取笔记 n1 和 n2', [
            navigation.reply(navigation.call('get_note_detail', {'note_id': 'n1', 'offset': '-1'}),
                             navigation.call('get_note_detail', {'note_id': 'n2'}, 'second')),
            navigation.reply(content='两篇都已读取。')])
        self.assertIn('未完成', answer)

    def test_resource_counts_without_tools_are_not_accepted_as_knowledge(self):
        for text in ('笔记有多少篇？', '课程一共有多少门？'):
            with self.subTest(text=text):
                answer, _, _, _ = self.run_agent(text, [navigation.reply(content='共有3篇笔记。'),
                                                       navigation.reply(content='共有3篇笔记。')])
                self.assertNotEqual(answer, '共有3篇笔记。')

    def test_knowledge_answers_are_not_classified_by_answer_vocabulary(self):
        for text, answer in [('解释牛顿第二定律', '定律的内容是 $F=ma$。'),
                             ('什么是任务队列？', '任务队列保存待处理任务，可以按先后顺序执行。'),
                             ('总结一下光合作用的原理', '光合作用将光能转化为化学能。')]:
            with self.subTest(text=text):
                result, _, _, provider = self.run_agent(text, [navigation.reply(content=answer)])
                self.assertEqual(result, answer)
                self.assertEqual(provider.call_count, 1)

    def test_returning_from_resources_to_knowledge_does_not_force_tools(self):
        for text, answer in [
            ('先放下笔记，用一个Markdown表格比较TCP和UDP，并写出公式 $P(A\\cap B)=P(A)P(B)$。',
             '|协议|可靠性|\n|---|---|\n|TCP|可靠|\n|UDP|不保证|\n\n$P(A\\cap B)=P(A)P(B)$'),
            ('回到普通知识问答，为什么矩阵乘法通常不满足交换律？',
             '矩阵乘法按行与列做内积，交换顺序通常改变结果。'),
        ]:
            with self.subTest(text=text):
                result, _, _, provider = self.run_agent(text, [navigation.reply(content=answer), navigation.reply(content=answer)])
                self.assertEqual(result, answer)
                self.assertEqual(provider.call_count, 1)


class SummaryContractTests(unittest.TestCase):
    def test_explicit_empty_todos_remain_empty_for_knowledge_with_need_keyword(self):
        with patch.object(ai_service, 'generate_note_summary', return_value={
                'summary': '事务与一致性', 'main_points': ['一致性'], 'todos': [], 'keywords': []}):
            result = ai_service.summarize_text('数据库事务需要满足一致性。')
        self.assertEqual(result['todos'], [])

    def test_generation_failure_is_not_returned_as_a_complete_summary(self):
        with patch.object(ai_service, 'generate_note_summary', side_effect=RuntimeError('upstream unavailable')):
            with self.assertRaises(ai_service.LLMServiceError):
                ai_service.summarize_text('数据库事务需要满足一致性。')
