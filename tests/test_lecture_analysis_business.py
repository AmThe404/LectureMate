import unittest
import json
from copy import deepcopy
from unittest.mock import patch

from services.lecture_analysis_service import AnalysisSchemaError, analyze_lecture, build_class_overview
from services.llm.business import cluster_lecture_notification_events, extract_lecture_notification_events, generate_class_overview, merge_lecture_notification_events, repair_class_overview, repair_local_notification_events, synthesize_lecture_notifications


class LectureAnalysisBusinessTests(unittest.TestCase):
    def test_local_parse_and_schema_share_one_repair_budget(self):
        class Service:
            def __init__(self): self.calls = 0
            def generate_text(self, *_args, **_kwargs):
                self.calls += 1
                return "not json" if self.calls == 1 else '{"class_analysis":{"text":"old schema"},"local_events":[]}'
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            result = analyze_lecture("讲授余子式。", analyzer=extract_lecture_notification_events, repairer=repair_local_notification_events)
        self.assertEqual(service.calls, 2)
        self.assertIn("error", result)

    def test_overview_parse_and_schema_share_one_repair_budget(self):
        class Service:
            def __init__(self): self.calls = 0
            def generate_text(self, *_args, **_kwargs):
                self.calls += 1
                return "not json" if self.calls == 1 else '{"text":"old schema"}'
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            with self.assertRaises(ValueError):
                build_class_overview("前半段余子式。\n后半段代数余子式。", generate_class_overview, repair_class_overview)
        self.assertEqual(service.calls, 2)

    def test_local_prompt_emits_strict_notification_only_payload(self):
        class Service:
            def __init__(self): self.prompts = []
            def generate_text(self, prompt, _content, **_kwargs):
                self.prompts.append(prompt)
                return '{"local_events":[]}'
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            result = extract_lecture_notification_events("讲授余子式。")
        self.assertEqual(result, {"local_events": []})
        self.assertEqual(len(service.prompts), 1)
        self.assertIn("local_events", service.prompts[0])
        self.assertNotIn("class_analysis", service.prompts[0])

    def test_overview_generator_uses_full_notes_in_one_model_call(self):
        notes = "# 课堂笔记\n前半课介绍余子式。\n后半课推导代数余子式。"
        output = {"topics": [{"title": "余子式", "overview": "理解余子式及其在行列式展开中的作用。"}]}
        class Service:
            def __init__(self): self.calls = []
            def generate_text(self, prompt, content, **kwargs):
                self.calls.append((prompt, content, kwargs))
                return json.dumps(output, ensure_ascii=False)
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            result = build_class_overview(notes, generate_class_overview, repair_class_overview)
        self.assertEqual(result, output)
        self.assertEqual(len(service.calls), 1)
        prompt, content, kwargs = service.calls[0]
        self.assertIn(notes, content)
        self.assertNotIn("transcript", content)
        self.assertNotIn("segments", content)
        self.assertEqual(kwargs["temperature"], 0.1)
        for word in ("topics", "title", "overview", "核心主题", "行政提醒"):
            self.assertIn(word, prompt)
        self.assertNotIn("summary不是必需的", prompt)

    def test_overview_extra_root_summary_is_stripped_without_a_second_model_call(self):
        class Service:
            def __init__(self): self.calls = 0
            def generate_text(self, _prompt, _content, **_kwargs):
                self.calls += 1
                return json.dumps({"summary": "学习路线。", "topics": [{"title": "余子式", "overview": "余子式的作用。"}]}, ensure_ascii=False)
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            result = build_class_overview("余子式课堂笔记。", generate_class_overview, repair_class_overview)
        self.assertEqual(result, {"topics": [{"title": "余子式", "overview": "余子式的作用。"}]})
        self.assertEqual(service.calls, 1)

    def test_empty_overview_regenerates_once_then_fails_clearly(self):
        class Service:
            def __init__(self): self.calls = 0
            def generate_text(self, *_args, **_kwargs):
                self.calls += 1
                return '{"topics":[]}'
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            with self.assertRaisesRegex(ValueError, "non-empty topics"):
                build_class_overview("完整课堂笔记", generate_class_overview, repair_class_overview)
        self.assertEqual(service.calls, 2)
    def test_local_and_global_prompts_define_deadline_as_task_cutoff_not_occurrence_date(self):
        class Service:
            prompts = []
            def generate_text(self, prompt, _content, **_kwargs):
                self.prompts.append(prompt)
                return '{"local_events":[]}' if len(self.prompts) == 1 else '{"canonical_events":[]}'
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            extract_lecture_notification_events("讲解矩阵。")
            merge_lecture_notification_events([], [])
        self.assertEqual(len(service.prompts), 2)
        for prompt in service.prompts:
            for rule in ("学生必须在某时间之前", "上课日期", "讲授日期", "讲评日期", "考勤发生日期", "普通活动发生日期", "deadline 应为空", "summary 和 evidence"):
                self.assertIn(rule, prompt)
            for example in ("下周一讲第一章作业并继续第二章", "下周一进行考勤", "第一章作业必须在下周一之前提交"):
                self.assertIn(example, prompt)

    def test_coreference_pass_sends_all_events_once_and_only_requests_group_membership(self):
        events = [
            {"event_id": "e1", "title": "第一章作业", "summary": "完成第一章全部练习。", "evidence": [{"segment_id": "S1", "text": "完成第一章全部练习。"}], "source_time": {"start": 1, "end": 2}},
            {"event_id": "e2", "title": "截止提醒", "summary": "这个周五前提交。", "deadline": "周五前", "evidence": [{"segment_id": "S2", "text": "这个第一章作业周五前提交。"}], "source_time": {"start": 3, "end": 4}},
            {"event_id": "e3", "title": "下周课程", "summary": "下周一上课。", "evidence": [{"segment_id": "S3", "text": "下周一上课。"}], "source_time": {"start": 10, "end": 11}},
        ]
        expected = {"groups": [
            {"group_id": "g1", "member_ids": ["e1", "e2"], "suggested_title": "第一章作业"},
            {"group_id": "g2", "member_ids": ["e3"], "suggested_title": "下周课程"},
        ]}
        class Service:
            def __init__(self): self.calls = []
            def generate_json(self, prompt, content, **kwargs):
                self.calls.append((prompt, json.loads(content), kwargs))
                return expected
        service = Service()
        before = deepcopy(events)
        with patch("services.llm.business.get_llm_service", return_value=service):
            result = cluster_lecture_notification_events(events)
        self.assertEqual(result, expected)
        self.assertEqual(events, before)
        self.assertEqual(len(service.calls), 1)
        prompt, content, kwargs = service.calls[0]
        self.assertEqual(content, {"events": events})
        self.assertEqual(kwargs["temperature"], 0.1)
        for rule in ("同一任务", "作业范围", "提交", "deadline", "成绩", "evidence", "source_time", "这个", "无法证明", "独立", "event_id", "group_id", "member_ids", "suggested_title", "groups"):
            self.assertIn(rule, prompt)
        self.assertIn("不要生成通知正文", prompt)

    def test_final_synthesis_is_one_structured_model_call_per_topic(self):
        class Service:
            calls = []
            def generate_json(self, prompt, content, **_kwargs):
                self.calls.append((prompt, json.loads(content)))
                self.temperatures.append(_kwargs.get("temperature"))
                return {"title": "课程群", "summary": "扫码加入课程群，昵称改为姓名+学号。"} if len(self.calls) == 1 else {"title": "第一章作业", "summary": "第一章内容及测验卷周五前在课堂派提交，计入平时成绩。"}
        service = Service()
        service.temperatures = []
        groups = [
            {"topic": "课程群", "canonical_events": [
                {"title": "扫码进群", "summary": "扫码进群。", "evidence": [{"segment_id": "S0001", "text": "扫码加入课程群。"}], "source_time": {"start": 1, "end": 2}},
                {"title": "扫码加入课程群", "summary": "群昵称改为姓名+学号。", "evidence": [{"segment_id": "S0002", "text": "昵称改为姓名+学号。"}], "source_time": {"start": 3, "end": 4}},
            ]},
            {"topic": "第一章作业", "canonical_events": [
                {"title": "第一章所有内容", "summary": "第一章所有内容周五前在课堂派提交。", "deadline": "周五前"},
                {"title": "第一章内容及测验卷", "summary": "第一章内容及测验卷计入平时成绩。"},
            ]},
        ]
        before = deepcopy(groups)
        with patch("services.llm.business.get_llm_service", return_value=service):
            results = [synthesize_lecture_notifications(group) for group in groups]
        self.assertEqual(len(service.calls), 2)
        self.assertEqual(service.temperatures, [0.1, 0.1])
        for group, (_, actual) in zip(groups, service.calls):
            self.assertEqual(group, actual)
        self.assertEqual(groups, before)
        self.assertEqual(results[0]["summary"].count("扫码"), 1)
        self.assertNotIn("截止时间之前", results[1]["summary"])
        for rule in ("扫码进群/扫码加入课程群", "第一章所有内容/第一章内容及测验卷", "截止时间之前",
                      "可能", "姓名", "学号", "平台", "成绩", "重复", "证据", "topic", "canonical_events",
                      "title", "summary", "不能原样照搬", "同一加入/实名/提交动作只写一次", "一个已经分组的 topic"):
            self.assertIn(rule, service.calls[0][0])
        for rule in (
            "先理解事实并进行语义归并", "不得按输入顺序逐条总结、逐字段复述", "不代表多个独立事实",
            "不是让每一个输入字段都体现在正文中", "具体事实覆盖泛化事实", "不能", "同一作业范围是否换了两种说法",
            "保留所有独立且会影响学生行动的事实", "可能、暂定、预计", "姓名和学号", "加课码/签到码",
            "输出前在内部检查", "不输出检查过程", "删除一句是否不会丢失新的行动信息",
            "通常1到2句", "允许3句", "完整、自然、不重复", "不输出分析、事实列表或检查过程",
            "示例1（课程群）", "扫二维码加入课程群", "尚未进群的同学请扫描课堂提供的二维码加入课程群",
            "示例2（第一章作业）", "练习册第一章全部内容，包括测验卷", "节日时间之前完成",
            "作业需在截止时间之前提交", "请完成练习册第一章全部内容（含测验卷），拍照上传，并在节日时间前提交；该作业计入平时成绩",
            "任务范围、提交地点/方式、截止时间、成绩影响", "正确主题只叫‘第一章作业’", "作业提交截止提醒、平时成绩提醒",
            "每个句子和分句都必须带来新的行动信息", "后文不得再出现‘练习册第一章所有内容’", "同一提交方式也不要换一种说法",
            "是否把同一任务的属性当成独立通知", "删掉重复分句是否损失独立事实",
        ):
            self.assertIn(rule, service.calls[0][0])

    def test_final_notification_copy_contract_for_six_student_scenarios(self):
        cases = [
            ("课程微信群", "微信群", "加入课程微信群（面对面建群：5555），昵称改为姓名+学号；通知在群内发布。", ["5555", "姓名+学号", "通知"], ["今天日期", "未到课", "0921"]),
            ("课堂派", "课堂派", "课堂派填写真实姓名和学号并加入课程；作业在课堂派提交，信息错误可能影响平时成绩。", ["真实姓名", "学号", "提交", "可能", "成绩"], ["老师说", "统计过程"]),
            ("第一章作业", "课堂派", "完成第一章作业并在课堂派提交，预计本周末截止。", ["第一章", "课堂派", "预计", "本周末"], ["大家需要", "老师说"]),
            ("课程安排", "教室", "周三上课；28日周一暂定讲解作业，可能为最后一节课，30日预计不上课。", ["周三", "28日", "暂定", "最后", "可能", "30日", "预计"], ["推算", "所以"]),
            ("考勤", "教室", "下课前找老师补签；离开后再找老师不算，将影响考勤成绩。", ["下课前", "补签", "离开后", "不算", "成绩"], ["背景"]),
            ("考试", "教室", "暂定10月20日闭卷考试，范围为第一至三章；不得携带计算器。", ["暂定", "10月20日", "闭卷", "第一至三章", "不得", "计算器"], ["老师说"]),
        ]
        for title, channel, summary, required, absent in cases:
            with self.subTest(title=title):
                event = {"title": title, "summary": summary, "channel": channel, "scope": "class", "category": "action", "evidence_segment_ids": ["S0001"]}
                candidate = {**event, "summary": f"老师说，大家需要注意这个安排。{summary}老师又重复说明了上述事项。"}
                evidence = [{"segment_id": "S0001", "text": candidate["summary"]}]
                before = deepcopy((candidate, evidence))
                class Service:
                    calls = 0
                    def generate_text(self, prompt, content, **_kwargs):
                        self.calls += 1
                        self.prompt = prompt
                        self.input = json.loads(content)
                        return json.dumps({"canonical_events": [event]}, ensure_ascii=False)
                service = Service()
                with patch("services.llm.business.get_llm_service", return_value=service):
                    result = merge_lecture_notification_events([candidate], evidence)
                self.assertEqual(result, {"canonical_events": [event]})
                self.assertEqual((candidate, evidence), before)
                self.assertEqual(service.calls, 1)
                self.assertEqual(service.input, {"local_events": [candidate], "evidence": evidence})
                self.assertEqual({key: value for key, value in result["canonical_events"][0].items() if key != "summary"}, {key: value for key, value in candidate.items() if key != "summary"})
                for rule in ["20到60", "1到2句话", "不能截断", "evidence 复述", "成绩", "考试时间、范围和形式", "离开后再找老师不算", "不删独立日期", "不确定安排", "不从其他事件补写", "今天日期"]:
                    self.assertIn(rule, service.prompt)
                for value in required:
                    self.assertIn(value, result["canonical_events"][0]["summary"])
                for value in absent:
                    self.assertNotIn(value, result["canonical_events"][0]["summary"])
                self.assertLessEqual(len(summary), 80)

    def test_notification_prompts_define_scope_event_boundaries_and_identifier_rules(self):
        class Service:
            def __init__(self): self.prompts = []
            def generate_text(self, prompt, *_args, **_kwargs):
                self.prompts.append(prompt)
                return '{"local_events":[]}' if len(self.prompts) == 1 else '{"canonical_events":[]}'

        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            extract_lecture_notification_events("课堂转写", [{"segment_id": "S0001", "text": "课堂内容"}])
            merge_lecture_notification_events([], [])

        self.assertIn("向谁发布要求", service.prompts[0])
        self.assertIn("同一现实事项", service.prompts[1])
        self.assertIn("明确将某个值表达为群号", service.prompts[1])
        self.assertIn("课后行动", service.prompts[0])
        self.assertIn("重复并丢弃", service.prompts[1])
        self.assertIn("学生要做什么", service.prompts[0])
        self.assertIn("少量", service.prompts[0])
        self.assertIn("课程安排", service.prompts[1])
        self.assertIn("不为凑数量", service.prompts[1])
        self.assertIn("无须展示来源", service.prompts[1])
        for rule in ("每个独立时间点", "信息完整优先于字数", "是否上课", "最后一次课", "可能", "暂定", "预计", "考试时间、范围和形式", "签到"):
            self.assertIn(rule, service.prompts[1])

    def test_schedule_canonical_summary_can_keep_all_independent_dates_and_uncertainty(self):
        source = {"title": "课程安排", "summary": "周三上课；28号周一可能上课并讲作业，可能是最后一次课；30号可能不上课。", "scope": "class", "category": "notice", "evidence_segment_ids": ["S1", "S2", "S3"]}
        class Service:
            def generate_text(self, prompt, *_args, **_kwargs):
                self.prompt = prompt
                return json.dumps({"canonical_events": [source]}, ensure_ascii=False)
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            output = merge_lecture_notification_events([source], [{"segment_id": segment, "text": source["summary"]} for segment in source["evidence_segment_ids"]])
        self.assertEqual(output["canonical_events"], [source])
        for fact in ("周三", "28号", "可能上课", "讲作业", "最后一次课", "30号", "可能不上课"):
            self.assertIn(fact, output["canonical_events"][0]["summary"])

    def test_class_overview_prompt_requires_strict_topics(self):
        class Service:
            def generate_text(self, prompt, content, **_kwargs):
                self.prompt = prompt
                self.content = content
                return '{"topics":[{"title":"定义","overview":"定义主题。"},{"title":"结论","overview":"结论主题。"}]}'
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            result = generate_class_overview("课堂笔记包含概念与结论。")
        self.assertEqual(result["topics"][0]["title"], "定义")
        self.assertIn("课堂笔记包含概念与结论。", service.content)
        self.assertIn("topics", service.prompt)
        self.assertIn("title", service.prompt)
        self.assertIn("overview", service.prompt)
        for rule in ("topics", "每个入选主题只能生成一个topic", "最多8个topic", "完整 notes.md", "summary"):
            self.assertIn(rule, service.prompt)

    def test_overview_uses_one_model_call_without_refinement(self):
        notes = "# 全课笔记\n前半课和后半课全部内容。\n"
        selected = {"topics": [{"title": "课程主线", "overview": "概括前后半课的核心内容。"}]}
        class Service:
            def __init__(self): self.requests = []
            def generate_text(self, prompt, content, **_kwargs):
                self.requests.append((prompt, content))
                return json.dumps(selected, ensure_ascii=False)
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            result = generate_class_overview(notes)
        self.assertEqual(result, selected)
        self.assertEqual(len(service.requests), 1)
        self.assertEqual(service.requests[0][1], notes)

    def test_duplicate_topics_are_rejected_without_refinement(self):
        raw = {"topics": [{"title": "主题", "overview": "第一概述。"}, {"title": "主题", "overview": "第二概述。"}]}
        class Service:
            def __init__(self): self.calls = 0
            def generate_text(self, *_args, **_kwargs):
                self.calls += 1
                return json.dumps(raw, ensure_ascii=False)
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            with self.assertRaises(AnalysisSchemaError):
                build_class_overview("完整课堂笔记", generate_class_overview, repair_class_overview)
        self.assertEqual(service.calls, 1)

    def test_overdense_topic_overview_fails_without_refinement(self):
        draft = {"topics": [{"title": f"主题{i}", "overview": f"主题{i}概述。"} for i in range(9)]}
        class Service:
            def __init__(self): self.calls = 0
            def generate_text(self, *_args, **_kwargs):
                self.calls += 1
                return json.dumps(draft, ensure_ascii=False)
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            with self.assertRaisesRegex(AnalysisSchemaError, "8"):
                build_class_overview("完整课堂笔记", generate_class_overview, repair_class_overview)
        self.assertEqual(service.calls, 1)

    def test_repairs_one_invalid_json_response(self):
        class Service:
            def __init__(self):
                self.calls = 0

            def generate_text(self, *_args, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    return "not json"
                return '{"local_events":[]}'

        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            result = analyze_lecture("课堂转写", analyzer=extract_lecture_notification_events, repairer=repair_local_notification_events)

        self.assertEqual(service.calls, 2)
        self.assertEqual(result, {"notifications": []})

    def test_repairs_one_schema_invalid_payload_when_requested_by_service(self):
        class Service:
            def generate_text(self, *_args, **_kwargs):
                return '{"local_events":[]}'

        with patch("services.llm.business.get_llm_service", return_value=Service()):
            result = repair_local_notification_events({"summary": "旧字段"}, "unexpected fields")

        self.assertEqual(result, {"local_events": []})

    def test_repair_class_overview_returns_parsed_topics(self):
        class Service:
            def generate_text(self, prompt, content, **_kwargs):
                self.prompt, self.content = prompt, content
                return '{"topics":[{"title":"定义","overview":"定义主题。"}]}'
        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            result = repair_class_overview({"text": "invalid"}, "groups required")
        self.assertEqual(result, {"topics": [{"title": "定义", "overview": "定义主题。"}]})
        self.assertIn("groups required", service.content)

    def test_global_notification_pass_repairs_invalid_json_once(self):
        class Service:
            def __init__(self): self.calls = 0
            def generate_text(self, *_args, **_kwargs):
                self.calls += 1
                return "not json" if self.calls == 1 else '{"canonical_events":[]}'

        service = Service()
        with patch("services.llm.business.get_llm_service", return_value=service):
            result = merge_lecture_notification_events([], [])
        self.assertEqual(result, {"canonical_events": []})
        self.assertEqual(service.calls, 2)


if __name__ == "__main__":
    unittest.main()
