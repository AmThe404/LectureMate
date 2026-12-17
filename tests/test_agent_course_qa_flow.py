"""Phase 3 course Q&A: one note-backed thread across the five roadmap scenarios.

A student asks about a concept from the current lecture note, asks when the
formula holds, requests a simpler example, follows up on dropping the stated
condition, and finally asks whether the teacher covered an edge case. The model
is scripted; the assertions cover what the service actually delivers: real note
material, carried-over context and honest handling of missing material.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_agent_note_processing import AgentNoteTestCase
from tests.test_agent_query_intent import QueryAccounts, lesson
from tests.test_voice_agent import FakeClient, reply, tool
from services.voice_agent_service import run_voice_agent
from services.storage_service import write_json_list
from utils.config import DATA_FILE

NOTE_CONTENT = (
    "# 向量的内积\n\n"
    "## 概念\n\n"
    "内积 [x, y] = x1*y1 + x2*y2 度量两个向量的相似程度。"
    "注意：坐标表达式 [x, y] = x1*y1 + x2*y2 成立的前提是坐标取自直角坐标系（标准正交基）。\n\n"
    "## 例子\n\n"
    "力 F 作用下产生位移 s 时所做的功为 |F||s|cosθ，就是力向量与位移向量的内积。\n\n"
    "## 长度\n\n"
    "向量长度 ||x|| = sqrt([x, x])。")

CONCEPT_ANSWER = ("内积 [x, y] = x1*y1 + x2*y2，度量两个向量的相似程度。"
                  "笔记里特别说明：坐标表达式成立的前提是坐标取自直角坐标系（标准正交基）。"
                  "按这节课的例子，力做的功 |F||s|cosθ 就是力与位移的内积。")
CONDITION_ANSWER = ("笔记强调：[x, y] = x1*y1 + x2*y2 这个坐标表达式只有当坐标取自直角坐标系（标准正交基）时才成立，"
                    "一般坐标系下要用定义式计算。")
EXAMPLE_ANSWER = ("换一个例子：单位向量的内积只看方向——(1, 0) 和 (1, 0) 方向相同，内积 1*1 + 0*0 = 1；"
                  "(1, 0) 和 (0, 1) 互相垂直，内积 1*0 + 0*1 = 0；方向相反时内积是 -1。"
                  "数值只反映方向接近程度，这就是内积的直观含义。")
CONDITION_DROP_ANSWER = ("如果去掉直角坐标系这个前提，x1*y1 + x2*y2 就不再等于内积 [x, y]："
                         "斜坐标系下基向量不正交，会多出交叉项，所以这个公式不能随便用。")
UNGROUNDED_ANSWER = "内积就是把对应分量相乘再相加。"
SUPPLEMENT_ANSWER = ("笔记只讲了直角坐标系（标准正交基）下的坐标公式；斜坐标系怎么算，这节课的材料里没有展开。"
                     "以下是补充：斜基下要用基向量的 Gram 矩阵，[x, y] = x^T G y，不是简单分量相乘。")
MISSING_MATERIAL_ANSWER = ("在可检索的原始转写中没有找到「特例」的相关表述，无法确认老师是否讲过；"
                           "上面关于内积的说明来自笔记，这个特例属于补充的通用知识。")


class GroundingRecordingClient(FakeClient):
    """Records the tool_choice of each model request for repair assertions."""

    def __init__(self, replies):
        super().__init__(replies)
        self.tool_choices = []

    def create(self, **kwargs):
        self.tool_choices.append(kwargs.get("tool_choice"))
        return super().create(**kwargs)


class CourseQAFlowTests(unittest.TestCase):
    setUp_note = AgentNoteTestCase.setUp

    def setUp(self):
        self.setUp_note()
        self.provider_cls = FakeClient
        self.client = self.app.test_client()
        with self.client.session_transaction() as state:
            state.update(user_id='alice', username='alice')
        self.accounts = QueryAccounts([lesson('latest', '2026-10-23', '14:00:00')])
        self.note.update(source_type='look', source={'account_id': 'owned', 'course_id': 'linear',
                                                    'lecture_id': 'latest', 'course_name': '线性代数'},
                         content=NOTE_CONTENT)
        write_json_list(DATA_FILE, [self.note])
        for target, value in (
            ('routes.voice_agent_routes.conversation_store', self.conversations),
            ('services.voice_agent_service.get_tongji_account_service', self.accounts),
            ('services.tongji_account_service.get_tongji_account_service', self.accounts),
            ('services.agent_resource_links.get_tongji_account_service', self.accounts),
            ('services.voice_agent_service.get_llm_service', SimpleNamespace(
                base_url='https://example.invalid', api_key='mock', model='mock')),
        ):
            p = (patch(target, value) if 'conversation_store' in target
                 else patch(target, return_value=value))
            p.start()
            self.addCleanup(p.stop)
        manifest = patch('services.voice_agent_service.read_manifest', return_value={
            'active_result': {'note_id': self.note['id']}, 'latest_attempt': {'status': 'completed'}})
        manifest.start()
        self.addCleanup(manifest.stop)

    def ask(self, text, responses):
        provider = self.provider_cls(responses)
        with patch('routes.voice_agent_routes.run_voice_agent', side_effect=lambda t, user, **kw:
                   run_voice_agent(t, user, provider, **kw)):
            response = self.client.post('/api/voice-agent/query', json={
                'text': text, 'conversation_id': self.cid,
                'note_context': {'note_id': self.note['id']}})
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()['data'], provider

    def sent_content(self, provider):
        return '\n'.join(message.get('content') or '' for request in provider.messages
                         for message in request)

    def test_concept_question_reads_the_actual_note_material(self):
        # 「按这节课的讲法解释」必须基于真实笔记材料作答，不能把问题文本当讲解材料。
        with patch('services.note_explanation_service.generate_note_explanation') as teach:
            data, provider = self.ask('按这节课的讲法，解释一下内积这个概念。', [
                reply([tool('get_note_detail', {'note_id': self.note['id']})]),
                reply(content=CONCEPT_ANSWER)])
        teach.assert_not_called()
        self.assertEqual(data['answer'], CONCEPT_ANSWER)
        # The tool result carried the real note text, including the stated condition.
        self.assertIn('坐标取自直角坐标系', self.sent_content(provider))
        self.assertIn('力 F 作用下产生位移', self.sent_content(provider))

    def test_condition_followup_keeps_concept_and_condition_in_context(self):
        self.ask('按这节课的讲法，解释一下内积这个概念。', [
            reply([tool('get_note_detail', {'note_id': self.note['id']})]),
            reply(content=CONCEPT_ANSWER)])
        data, provider = self.ask('这个公式什么时候成立？', [reply(content=CONDITION_ANSWER)])
        self.assertEqual(data['answer'], CONDITION_ANSWER)
        sent = self.sent_content(provider)
        self.assertIn('按这节课的讲法', sent)
        self.assertIn(CONCEPT_ANSWER, sent)

    def test_example_switch_keeps_prior_answers_in_context(self):
        self.ask('按这节课的讲法，解释一下内积这个概念。', [
            reply([tool('get_note_detail', {'note_id': self.note['id']})]),
            reply(content=CONCEPT_ANSWER)])
        self.ask('这个公式什么时候成立？', [reply(content=CONDITION_ANSWER)])
        data, provider = self.ask('刚才这个例子没听懂，能换一个简单点的吗？', [reply(content=EXAMPLE_ANSWER)])
        self.assertEqual(data['answer'], EXAMPLE_ANSWER)
        sent = self.sent_content(provider)
        self.assertIn('这个公式什么时候成立', sent)
        self.assertIn(CONDITION_ANSWER, sent)

    def test_condition_drop_followup_still_carries_the_stated_condition(self):
        self.ask('按这节课的讲法，解释一下内积这个概念。', [
            reply([tool('get_note_detail', {'note_id': self.note['id']})]),
            reply(content=CONCEPT_ANSWER)])
        self.ask('这个公式什么时候成立？', [reply(content=CONDITION_ANSWER)])
        self.ask('刚才这个例子没听懂，能换一个简单点的吗？', [reply(content=EXAMPLE_ANSWER)])
        data, provider = self.ask('那如果去掉刚才那个条件呢？', [reply(content=CONDITION_DROP_ANSWER)])
        self.assertEqual(data['answer'], CONDITION_DROP_ANSWER)
        sent = self.sent_content(provider)
        # The question and the previous explanation with the condition are both present.
        self.assertIn('刚才这个例子没听懂', sent)
        self.assertIn('坐标取自直角坐标系', sent)
        self.assertIn(EXAMPLE_ANSWER, sent)

    def test_missing_material_is_reported_not_invented(self):
        self.ask('按这节课的讲法，解释一下内积这个概念。', [
            reply([tool('get_note_detail', {'note_id': self.note['id']})]),
            reply(content=CONCEPT_ANSWER)])
        with patch('services.voice_agent_service.load_note_transcript', return_value={
                'transcript': '', 'transcript_segments': [
                    {'text': '今天讲内积的定义和性质。', 'start': 10.0, 'end': 20.0}]}):
            data, provider = self.ask('老师有没有讲过这个特例？', [
                reply([tool('search_lecture_transcript', {'query': '特例'})]),
                reply(content=MISSING_MATERIAL_ANSWER)])
        # The transcript guidance was injected for the teacher question.
        self.assertIn('核对老师是否提过', provider.messages[0][0]['content'])
        # The search actually ran against the lecture transcript.
        self.assertIn('search_lecture_transcript', self.sent_content(provider))
        self.assertIn('特例', self.sent_content(provider))
        answer = data['answer']
        # Either the deterministic honest notice or the scripted honest reply;
        # never a claim that the teacher covered it.
        self.assertTrue('未找到' in answer or '没有找到' in answer, answer)
        self.assertNotIn('老师讲过这个特例', answer)
        self.assertNotIn('老师是讲过的', answer)


    def test_lesson_framing_answer_without_reading_the_note_is_rejected(self):
        # 复现过的问题：模型不读笔记直接给通用解释，曾被当作 safe_public_reply 放行。
        self.provider_cls = GroundingRecordingClient
        data, provider = self.ask('按这节课的讲法，解释一下内积这个概念。', [
            reply(content=UNGROUNDED_ANSWER),
            reply([tool('get_note_detail', {'note_id': self.note['id']})]),
            reply(content=CONCEPT_ANSWER)])
        # The ungrounded free-text reply triggered one grounded repair request.
        self.assertEqual(len(provider.messages), 3)
        self.assertEqual(provider.tool_choices[1], 'required')
        self.assertEqual(data['answer'], CONCEPT_ANSWER)
        self.assertIn('坐标取自直角坐标系', self.sent_content(provider))

    def test_supplement_is_marked_when_material_is_incomplete(self):
        self.provider_cls = GroundingRecordingClient
        data, provider = self.ask('按这节课的讲法，解释一下斜坐标系下内积怎么算；笔记没讲的话再补充说明。', [
            reply([tool('get_note_detail', {'note_id': self.note['id']})]),
            reply(content=SUPPLEMENT_ANSWER)])
        self.assertEqual(data['answer'], SUPPLEMENT_ANSWER)
        # The note material reached the model and the supplement contract is in the prompt.
        self.assertIn('坐标取自直角坐标系', self.sent_content(provider))
        self.assertIn('不把通用解释说成', provider.messages[0][0]['content'])
        self.assertIn('这节课的材料里没有展开', data['answer'])

    def test_full_five_round_thread_stays_grounded_read_only_and_honest(self):
        data1, provider1 = self.ask('按这节课的讲法，解释一下内积这个概念。', [
            reply([tool('get_note_detail', {'note_id': self.note['id']})]),
            reply(content=CONCEPT_ANSWER)])
        self.assertEqual(data1['answer'], CONCEPT_ANSWER)
        data2, provider2 = self.ask('这个公式什么时候成立？', [reply(content=CONDITION_ANSWER)])
        self.assertEqual(data2['answer'], CONDITION_ANSWER)
        self.assertIn(CONCEPT_ANSWER, self.sent_content(provider2))
        data3, provider3 = self.ask('刚才这个例子没听懂，能换一个简单点的吗？', [reply(content=EXAMPLE_ANSWER)])
        self.assertEqual(data3['answer'], EXAMPLE_ANSWER)
        self.assertIn(CONDITION_ANSWER, self.sent_content(provider3))
        data4, provider4 = self.ask('那如果去掉刚才那个条件呢？', [reply(content=CONDITION_DROP_ANSWER)])
        self.assertEqual(data4['answer'], CONDITION_DROP_ANSWER)
        sent4 = self.sent_content(provider4)
        self.assertIn('坐标取自直角坐标系', sent4)
        self.assertIn(EXAMPLE_ANSWER, sent4)
        with patch('services.voice_agent_service.load_note_transcript', return_value={
                'transcript': '', 'transcript_segments': [
                    {'text': '今天讲内积的定义和性质。', 'start': 10.0, 'end': 20.0}]}):
            data5, provider5 = self.ask('老师有没有讲过这个特例？', [
                reply([tool('search_lecture_transcript', {'query': '特例'})]),
                reply(content=MISSING_MATERIAL_ANSWER)])
        self.assertIn('search_lecture_transcript', self.sent_content(provider5))
        answer5 = data5['answer']
        self.assertTrue('未找到' in answer5 or '没有找到' in answer5, answer5)
        self.assertNotIn('老师讲过这个特例', answer5)
        # Read-only across the whole thread: no write proposals, no note mutation.
        for data in (data1, data2, data3, data4, data5):
            self.assertFalse(data.get('actions'), data.get('actions'))
            self.assertFalse(data.get('rewrite_previews'), data.get('rewrite_previews'))
        from services.note_service import read_notes
        self.assertEqual(read_notes()[0]['content'], NOTE_CONTENT)


if __name__ == '__main__':
    unittest.main()
