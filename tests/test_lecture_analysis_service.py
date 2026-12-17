import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from services.lecture_analysis_service import (
    AnalysisSchemaError, analyze_lecture, build_class_overview, canonicalize_class_analysis,
    validate_local_notification_result, _aggregate_related_events,
    _resolve_canonical_events, _validated_event,
)


def local_event(title, evidence_ids, **overrides):
    return {
        "title": title, "summary": f"{title} 摘要", "scope": "class", "category": "action",
        "evidence_segment_ids": evidence_ids, **overrides,
    }


class FinalSynthesisDiagnosticsTests(unittest.TestCase):
    def aggregate(self, summary, *, source="第1题作业本周提交。", evidence=True):
        event = {"title": "作业通知", "summary": source, "scope": "class", "category": "action",
                 "evidence_segment_ids": ["S0001"] if evidence else [],
                 "evidence": [{"segment_id": "S0001", "text": source, "start": 0, "end": 1}] if evidence else [],
                 "source_time": {"start": 0, "end": 1}}
        return _aggregate_related_events([event], lambda _events: {"groups": [
            {"group_id": "private-token", "member_ids": ["e1"], "suggested_title": "private-token"}]},
            lambda _group: {"title": "作业通知", "summary": summary}, None)

    def test_supported_synthesis_passes_without_rejection_log(self):
        with self.assertNoLogs("lecturemate.processing", level="ERROR"):
            result = self.aggregate("第1题作业本周提交。")
        self.assertEqual(result[0]["summary"], "第1题作业本周提交。")

    def test_rejection_explains_rule_field_group_and_evidence_without_content(self):
        for summary, evidence, reason, assessment in (
            ("第9题作业本周提交。", True, "UNSUPPORTED_NUMBER", "model_added_candidate"),
            ("第1题作业下周提交。", True, "UNSUPPORTED_TIME", "rule_review_required"),
            ("第9题作业本周提交。", False, "MISSING_EVIDENCE", "missing_evidence"),
        ):
            with self.subTest(reason=reason), self.assertLogs("lecturemate.processing", level="ERROR") as logs:
                with self.assertRaises(AnalysisSchemaError) as caught:
                    self.aggregate(summary, evidence=evidence)
            details = caught.exception.validation_details
            self.assertEqual(details["reason_code"], reason)
            self.assertEqual(details["assessment"], assessment)
            self.assertEqual(details["field_type"], "summary")
            self.assertEqual(details["group_index"], 1)
            self.assertEqual(details["evidence_ids"], "S0001" if evidence else "none")
            text = "\n".join(logs.output)
            self.assertIn("notification_validation_rejected", text)
            self.assertIn("reason_code=" + reason, text)
            self.assertNotIn(summary, text)
            self.assertNotIn("private-token", text)


class ClassAnalysisGroupsTests(unittest.TestCase):
    def test_single_category_one_point(self):
        analysis = {"groups": [{"category": "concept", "points": [" 余子式是一个行列式。 "]}]}
        self.assertEqual(canonicalize_class_analysis(analysis), {"groups": [{"category": "concept", "points": ["余子式是一个行列式。"]}]})

    def test_repeated_categories_keep_first_order_and_each_distinct_point(self):
        raw = {"groups": [
            {"category": "concept", "points": ["A"]},
            {"category": "property", "points": ["矩阵乘法一般不满足交换律。"]},
            {"category": "concept", "points": ["C", "A", " "]},
            {"category": "property", "points": ["非零矩阵的乘积可能为零。"]},
        ]}
        self.assertEqual(canonicalize_class_analysis(raw), {"groups": [
            {"category": "concept", "points": ["A", "C"]},
            {"category": "property", "points": ["矩阵乘法一般不满足交换律。", "非零矩阵的乘积可能为零。"]},
        ]})
        self.assertEqual(raw["groups"][2]["points"], ["C", "A", " "])

    def test_exact_dedup_does_not_collapse_superscript_and_subscript(self):
        analysis = {"groups": [{"category": "concept", "points": ["x²=4", "x₂=4", "x²=4"]}]}
        self.assertEqual(canonicalize_class_analysis(analysis)["groups"][0]["points"], ["x²=4", "x₂=4"])

    def test_overview_receives_full_notes_once_and_validates_topics(self):
        notes = "# 课堂笔记\n\n前半课的核心定义。\n\n后半课的新核心方法。"
        inputs = []
        def generate(content):
            inputs.append(content)
            return {"topics": [
                {"title": "前半课主题", "overview": "前半课的核心定义。"},
                {"title": "后半课主题", "overview": "后半课的新核心方法。"},
            ]}
        self.assertEqual(build_class_overview(notes, generate), {"topics": [
            {"title": "前半课主题", "overview": "前半课的核心定义。"},
            {"title": "后半课主题", "overview": "后半课的新核心方法。"},
        ]})
        self.assertEqual(inputs, [notes])

    def test_notification_chunks_never_require_a_class_merger(self):
        analyzed = []
        with patch("services.lecture_analysis_service.MAX_CHUNK_CHARS", 8):
            result = analyze_lecture("前半课讲授概念。后半课讲授方法。",
                [{"text": "前半课讲授概念。", "start": 1, "end": 2}, {"text": "后半课讲授方法。", "start": 3, "end": 4}],
                analyzer=lambda _text, segments: analyzed.append(segments[-1]["segment_id"]) or {"local_events": []})
        self.assertEqual(analyzed, ["S0001", "S0002"])
        self.assertEqual(result, {"notifications": []})

    def test_invalid_category_and_shape_fail_without_legacy_text_fallback(self):
        for analysis in (
            {"text": "旧课堂分析"}, {"groups": []}, {"groups": [{"category": "余子式", "points": ["A"]}]},
            {"groups": [{"category": "concept", "points": []}]},
            {"groups": [{"category": "concept", "points": [" "]}]},
            {"groups": [{"category": "concept", "points": [42]}]},
            {"groups": [{"category": "concept", "points": ["新概念：余子式的定义。"]}]},
            {"groups": [{"category": "concept", "points": ["余子式定义。\n代数余子式定义。"]}]},
            {"groups": [{"category": "concept", "points": ["- 余子式定义。"]}]},
            {"groups": [{"category": "concept", "points": ["### 余子式"]}]},
            {"groups": [{"category": "concept", "points": ["A"], "title": "新概念"}]},
        ):
            with self.subTest(analysis=analysis), self.assertRaises(AnalysisSchemaError):
                canonicalize_class_analysis(analysis)

    def test_invalid_topic_overview_does_not_use_a_second_model_call(self):
        attempts = []
        def repair(_raw, error):
            attempts.append(error)
            return {"topics": [{"title": "余子式", "overview": "余子式主题。"}]}
        with self.assertRaises(AnalysisSchemaError):
            build_class_overview("余子式课堂笔记。", lambda _notes: {"topics": [{"title": "", "overview": "无效。"}]}, repairer=repair)
        self.assertEqual(attempts, [])

    def test_overview_rejects_blank_notes_without_generating(self):
        for notes in ("", " \n ", None):
            with self.subTest(notes=notes):
                with self.assertRaises(AnalysisSchemaError):
                    build_class_overview(notes, lambda _notes: self.fail("blank notes must not generate"))

    def test_overview_rejects_invalid_or_empty_output(self):
        for payload in (None, {}, {"topics": []}, {"topics": [{"title": "", "overview": "A"}]}, {"topics": [{"title": "A", "overview": ""}]}, {"topics": [{"title": "A", "overview": "A"}, {"title": "A", "overview": "B"}]}):
            with self.subTest(payload=payload), self.assertRaises(AnalysisSchemaError):
                build_class_overview("完整课堂笔记", lambda _notes: payload)

    def test_overview_over_eight_topics_fails_without_python_truncation(self):
        topics = [{"title": f"主题{i}", "overview": f"主题{i}概述。"} for i in range(9)]
        output = {"topics": topics}
        with self.assertRaisesRegex(AnalysisSchemaError, "8"):
            build_class_overview("完整课堂笔记", lambda _notes: output)
        self.assertEqual(output["topics"], topics)

    def test_invalid_overview_format_uses_one_repair(self):
        repairs = []
        def repair(raw, error):
            repairs.append((raw, error))
            return {"topics": [{"title": "有效主题", "overview": "有效概述。"}]}
        result = build_class_overview("完整课堂笔记", lambda _notes: {"text": "无效"}, repairer=repair)
        self.assertEqual(len(repairs), 1)
        self.assertEqual(repairs[0][0], {"text": "无效"})
        self.assertEqual(result, {"topics": [{"title": "有效主题", "overview": "有效概述。"}]})

    def test_overview_extra_root_summary_is_stripped_without_a_model_call(self):
        draft = {"summary": "跨主题学习路线。", "topics": [{"title": "主题", "overview": "主题概述。"}]}
        repairs = []
        def repair(_raw, _error):
            repairs.append(_raw)
            return {"topics": []}
        result = build_class_overview("完整课堂笔记", lambda _notes: dict(draft), repairer=repair)
        self.assertEqual(repairs, [])
        self.assertEqual(result, {"topics": [{"title": "主题", "overview": "主题概述。"}]})

    def test_empty_overview_regenerates_from_notes_without_repair(self):
        generations, repairs = [], []
        def generate(notes):
            generations.append(notes)
            return {"topics": []} if len(generations) == 1 else {"topics": [{"title": "主题", "overview": "主题概述。"}]}
        def repair(_raw, _error):
            repairs.append(_raw)
            return {"topics": []}
        result = build_class_overview("完整课堂笔记", generate, repairer=repair)
        self.assertEqual(generations, ["完整课堂笔记", "完整课堂笔记"])
        self.assertEqual(repairs, [])
        self.assertEqual(result, {"topics": [{"title": "主题", "overview": "主题概述。"}]})

    def test_empty_overview_regeneration_failure_does_not_loop(self):
        calls = []
        def generate(_notes):
            calls.append(1)
            return {"topics": []}
        def repair(_raw, _error):
            self.fail("empty drafts must be regenerated, not repaired")
        with self.assertRaisesRegex(AnalysisSchemaError, "non-empty topics"):
            build_class_overview("完整课堂笔记", generate, repairer=repair)
        self.assertEqual(calls, [1, 1])

    def test_overview_blank_extra_fields_are_regenerated_not_repaired(self):
        generations, repairs = [], []
        def generate(_notes):
            generations.append(1)
            return {"text": ""} if len(generations) == 1 else {"topics": [{"title": "主题", "overview": "主题概述。"}]}
        def repair(_raw, _error):
            repairs.append(1)
            return {"topics": []}
        result = build_class_overview("完整课堂笔记", generate, repairer=repair)
        self.assertEqual(generations, [1, 1])
        self.assertEqual(repairs, [])
        self.assertEqual(result, {"topics": [{"title": "主题", "overview": "主题概述。"}]})

    def test_overview_repair_rejects_legacy_groups_shape(self):
        def repair(_raw, _error):
            return {"groups": [{"category": "concept", "points": ["旧格式知识点。"]}]}
        with self.assertRaisesRegex(AnalysisSchemaError, "topics array"):
            build_class_overview("完整课堂笔记", lambda _notes: {"text": "无效"}, repairer=repair)

    def test_overview_format_repair_failure_does_not_loop(self):
        repairs = []
        def repair(raw, _error):
            repairs.append(raw)
            return {"text": "仍然无效"}
        with self.assertRaises(AnalysisSchemaError):
            build_class_overview("完整课堂笔记", lambda _notes: {"text": "无效"}, repairer=repair)
        self.assertEqual(len(repairs), 1)

    def test_local_analysis_requires_only_local_events(self):
        self.assertEqual(validate_local_notification_result({"local_events": []}), {"local_events": []})
        for payload in ({"class_analysis": {"groups": []}, "local_events": []}, {"local_events": [], "extra": 1}, {"local_events": None}):
            with self.subTest(payload=payload), self.assertRaises(AnalysisSchemaError):
                validate_local_notification_result(payload)

    def test_invalid_local_events_use_one_repair(self):
        attempts = []
        def repair(raw, error):
            attempts.append((raw, error))
            return {"local_events": []}
        result = analyze_lecture("课堂知识内容。", analyzer=lambda *_: {"local_events": "invalid"}, repairer=repair)
        self.assertEqual(result, {"notifications": []})
        self.assertEqual(len(attempts), 1)


class LectureAnalysisServiceTests(unittest.TestCase):
    @staticmethod
    def coreferencer(*clusters):
        def group(candidates):
            selected = clusters or tuple((candidate["title"], [index]) for index, candidate in enumerate(candidates))
            return {"groups": [
                {"group_id": f"g{index}", "member_ids": [candidates[position]["event_id"] for position in members], "suggested_title": title}
                for index, (title, members) in enumerate(selected, 1)
            ]}
        return group

    def display_events(self, events, *clusters):
        segments = {}
        for index, event in enumerate(events):
            source = "。".join(value for field, value in event.items() if field != "evidence_segment_ids" and isinstance(value, str))
            if event.get("deadline"):
                source += f"。{event['deadline']}{event['summary']}"
            for segment_id in event["evidence_segment_ids"]:
                segments[segment_id] = {"text": source, "start": index, "end": index + 1}
        published, _ = _resolve_canonical_events(events, segments)
        def synthesize(group):
            result = self.join_summaries(group)
            for title, members in clusters:
                if group["canonical_events"][0]["evidence_segment_ids"] == events[members[0]]["evidence_segment_ids"]:
                    result["title"] = title
                    break
            return result
        return _aggregate_related_events(published, self.coreferencer(*clusters), synthesize)

    @staticmethod
    def join_summaries(group):
        return {"title": group["canonical_events"][0]["title"] if len(group["canonical_events"]) == 1 else group["topic"],
                "summary": "；".join(event["summary"] for event in group["canonical_events"])}

    def test_real_course_dates_form_one_schedule_without_swallowing_assignment_or_exam(self):
        events = [
            local_event("周三课程安排", ["S1"], summary="周三继续上课，先讲完第一章内容。", category="notice"),
            local_event("28号周一讲作业", ["S2"], summary="28号星期一上课时讲作业，可能为最后一次课。", category="notice", uncertainty="可能为最后一次课"),
            local_event("30号单周五无课", ["S3"], summary="30号是单周五，应该没有课。", category="notice", uncertainty="应该没有课"),
            local_event("布置作业", ["S4"], summary="作业本周之内完成。", deadline="本周之内"),
            local_event("期末考试", ["S5"], summary="期末考试闭卷。"),
            local_event("图书馆预约", ["S6"], summary="明天到图书馆预约讨论室。"),
        ]
        result = self.display_events(events, ("课程安排", [0, 1, 2]), ("布置作业", [3]), ("期末考试", [4]), ("图书馆预约", [5]))
        self.assertEqual([event["title"] for event in result], ["课程安排", "布置作业", "期末考试", "图书馆预约"])
        self.assertEqual(result[0]["evidence_segment_ids"], ["S1", "S2", "S3"])
        self.assertIn("可能", result[0]["summary"])
        self.assertIn("应该", result[0]["summary"])

    def test_lightweight_fact_guard_rejects_invented_values_without_another_model_call(self):
        source = "群号是5555。作业本周之内做完。28号星期一可能上课。"
        segments = {"S1": {"text": source, "start": 1, "end": 4}}
        events = [
            local_event("群号通知", ["S1"], summary="群号是5555。", identifier="5555"),
            local_event("错误群号", ["S1"], summary="群号是9999。", identifier="9999"),
            local_event("错误日期", ["S1"], summary="29号上课。"),
            local_event("错误截止", ["S1"], summary="完成作业。", deadline="下周五前"),
            local_event("错误周末", ["S1"], summary="完成作业。", deadline="本周末"),
            local_event("有效截止", ["S1"], summary="作业本周之内完成。", deadline="本周内"),
        ]
        published, decisions = _resolve_canonical_events(events, segments)
        self.assertEqual([event["title"] for event in published], ["群号通知", "错误截止", "错误周末", "有效截止"])
        self.assertEqual([decision["reason"] for decision in decisions if not decision["accepted"]], ["unsupported_facts"] * 2)
        self.assertEqual([event.get("deadline") for event in published], [None, None, None, "本周内"])
        self.assertEqual([decision["removed_fields"] for decision in decisions if decision["reason"] == "accepted_with_field_sanitization"], [["deadline"], ["deadline"]])
        self.assertEqual(published[0]["evidence"][0]["text"], source)

    def test_grounding_accepts_common_number_and_weekday_spellings(self):
        source = "二十八号星期一上课，作业在星期五之前提交，完成第三题。"
        event = local_event("28号周一", ["S1"], summary="28号周一上课，完成第3题。", deadline="周五前")
        published, _ = _resolve_canonical_events([event], {"S1": {"text": source, "start": None, "end": None}})
        self.assertEqual(len(published), 1)

    def test_grounding_does_not_reject_supported_quantity_spellings(self):
        source = "请在两周内提交三份报告，完成三道题。"
        event = local_event("报告作业", ["S1"], summary="在2周内提交3份报告，完成3道题。", deadline="2周内")
        published, _ = _resolve_canonical_events([event], {"S1": {"text": source, "start": None, "end": None}})
        self.assertEqual(len(published), 1)

    def test_course_context_supports_numbers_but_deadline_needs_its_own_evidence(self):
        segments = {
            "S1": {"text": "第一章后面有课后习题。", "start": 1, "end": 2},
            "S2": {"text": "作业本周之内做完。", "start": 3, "end": 4},
            "S3": {"text": "下周一提交另一份报告。", "start": 5, "end": 6},
        }
        events = [
            local_event("第一章作业", ["S2"], summary="完成第一章作业。", deadline="本周之内"),
            local_event("作业", ["S2"], summary="完成作业。", deadline="下周一"),
        ]
        published, _ = _resolve_canonical_events(events, segments)
        self.assertEqual([event["title"] for event in published], ["第一章作业", "作业"])
        self.assertEqual(published[0]["evidence_segment_ids"], ["S2"])
        self.assertNotIn("deadline", published[1])

    def test_generic_course_platform_joins_only_one_identified_platform(self):
        events = [
            local_event("课堂派实名", ["S1"], summary="课堂派填写真实姓名和学号。", channel="课堂派"),
            local_event("加入课程平台", ["S2"], summary="加课码发到群里，加入课程平台并使用真实姓名。", channel="群、课程平台"),
        ]
        result = self.display_events(events, ("课堂派", [0, 1]))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["title"], "课堂派")
        self.assertEqual(result[0]["evidence_segment_ids"], ["S1", "S2"])
        ambiguous = self.display_events(events + [local_event("其他平台", ["S3"], summary="另一个教学网站也需要注册。", channel="雨课堂")])
        self.assertEqual(len(ambiguous), 3)

    def test_date_components_cannot_be_recombined_into_a_new_date(self):
        source = "5月10日上课，6月20日停课。"
        event = local_event("课程安排", ["S1"], summary="5月20日停课。")
        published, _ = _resolve_canonical_events([event], {"S1": {"text": source, "start": None, "end": None}})
        self.assertEqual(published, [])

    def test_a_teaching_date_is_not_a_submission_deadline(self):
        segments = {"S1": {"text": "周五讲解作业。", "start": None, "end": None}}
        for deadline in ("周五前", "周五"):
            published, _ = _resolve_canonical_events([local_event("作业", ["S1"], summary="完成作业。", deadline=deadline)], segments)
            self.assertEqual(published, [])

    def test_course_date_in_deadline_is_removed_without_discarding_schedule(self):
        event = local_event("课程安排", ["S1"], summary="下周一先讲部分作业，然后继续学习第二章。", category="notice", deadline="下周一")
        original = deepcopy(event)
        segment = {"text": "下周一先讲部分作业，然后继续学习第二章。", "start": 5189.27, "end": 5209.11}
        published, decisions = _resolve_canonical_events([event], {"S1": segment})
        self.assertEqual(len(published), 1)
        self.assertNotIn("deadline", published[0])
        self.assertEqual(published[0]["summary"], original["summary"])
        self.assertEqual(published[0]["evidence"], [{"segment_id": "S1", **segment}])
        self.assertEqual(published[0]["source_time"], {"start": 5189.27, "end": 5209.11})
        self.assertEqual(event, original)
        self.assertTrue(decisions[0]["accepted"])
        self.assertEqual(decisions[0]["reason"], "accepted_with_field_sanitization")
        self.assertEqual(decisions[0]["removed_fields"], ["deadline"])
        self.assertEqual(decisions[0]["field_reasons"], {"deadline": "unsupported_deadline"})

    def test_attendance_occurrence_date_is_not_a_submission_deadline(self):
        event = local_event("考勤安排", ["S1"], summary="下周一进行考勤。", category="notice", deadline="下周一")
        published, decisions = _resolve_canonical_events([event], {"S1": {"text": "下周一进行考勤。", "start": 3033.77, "end": 3041.01}})
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["summary"], "下周一进行考勤。")
        self.assertNotIn("deadline", published[0])
        self.assertEqual(decisions[0]["removed_fields"], ["deadline"])

    def test_supported_assignment_deadline_remains_structured(self):
        event = local_event("第一章作业", ["S1"], summary="第一章作业必须在下周一之前提交。", deadline="下周一")
        published, decisions = _resolve_canonical_events([event], {"S1": {"text": "第一章作业必须在下周一之前提交。", "start": 10, "end": 12}})
        self.assertEqual(published[0]["deadline"], "下周一")
        self.assertEqual(decisions[0]["reason"], None)

    def test_supported_deadline_split_across_adjacent_utterances_is_retained(self):
        event = local_event("第一章作业", ["S1", "S2"], summary="第一章作业节日时间前拍照上传。", deadline="节日时间之前")
        segments = {"S1": {"text": "第一章作业在节日时间之前", "start": 1, "end": 2},
                    "S2": {"text": "还要完成并拍照上传", "start": 2, "end": 3}}
        published, decisions = _resolve_canonical_events([event], segments)
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["deadline"], "节日时间之前")
        self.assertEqual(decisions[0]["reason"], None)

    def test_unsupported_deadline_in_core_summary_rejects_entire_event(self):
        event = local_event("作业", ["S1"], summary="作业必须在下周一前提交。", deadline="下周一")
        published, decisions = _resolve_canonical_events([event], {"S1": {"text": "下周一讲评作业。", "start": 10, "end": 12}})
        self.assertEqual(published, [])
        self.assertEqual(decisions[0]["reason"], "unsupported_facts")
        self.assertFalse(decisions[0]["accepted"])

    def test_unsupported_submission_in_summary_without_before_is_still_rejected(self):
        event = local_event("作业", ["S1"], summary="作业下周一提交。", deadline="下周一")
        published, decisions = _resolve_canonical_events([event], {"S1": {"text": "下周一讲评作业。", "start": 10, "end": 12}})
        self.assertEqual(published, [])
        self.assertEqual(decisions[0]["reason"], "unsupported_facts")

    def test_another_task_submission_does_not_support_schedule_date_as_deadline(self):
        event = local_event("下周课程安排", ["S1"], summary="下周一讲评作业，周五前提交报告。", category="notice", deadline="下周一")
        published, decisions = _resolve_canonical_events([event], {"S1": {"text": "下周一讲评作业并提醒大家周五前提交报告。", "start": 10, "end": 13}})
        self.assertEqual(len(published), 1)
        self.assertNotIn("deadline", published[0])
        self.assertEqual(decisions[0]["removed_fields"], ["deadline"])

    def test_unsupported_optional_submission_action_is_removed(self):
        event = local_event("课程安排", ["S1"], summary="下周一讲评作业。", category="notice", action="下周一提交作业")
        published, decisions = _resolve_canonical_events([event], {"S1": {"text": "下周一讲评作业。", "start": 10, "end": 12}})
        self.assertEqual(len(published), 1)
        self.assertNotIn("action", published[0])
        self.assertEqual(decisions[0]["removed_fields"], ["action"])

    def test_unsupported_optional_identifier_is_removed_without_changing_other_facts(self):
        event = local_event("课程群", ["S1"], summary="加入课程群。", action="加入课程群", identifier="1234")
        published, decisions = _resolve_canonical_events([event], {"S1": {"text": "加入课程群。", "start": 1, "end": 2}})
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["action"], "加入课程群")
        self.assertNotIn("identifier", published[0])
        self.assertEqual(decisions[0]["removed_fields"], ["identifier"])

    def test_optional_field_order_is_fixed_regardless_of_input_order(self):
        event = local_event("课程群", ["S1"], summary="加入课程群。", action="加入课程群", channel="微信群", identifier="1234", deadline="周五前", constraint="实名", consequence="通知", uncertainty="可能")
        first = _validated_event(event, {"S1"})
        last = _validated_event(dict(reversed(list(event.items()))), {"S1"})
        self.assertEqual(list(first), ["title", "summary", "scope", "category", "evidence_segment_ids", "action", "channel", "identifier", "deadline", "constraint", "consequence", "uncertainty"])
        self.assertEqual(json.dumps(first, ensure_ascii=False), json.dumps(last, ensure_ascii=False))

    def test_incidental_class_time_does_not_change_the_platform_topic(self):
        result = self.display_events([
            local_event("课程微信群", ["S1"], summary="上课前加入微信群并修改群昵称。", channel="微信群"),
            local_event("课程安排", ["S2"], summary="下周停课。", category="notice"),
        ])
        self.assertEqual([event["title"] for event in result], ["课程微信群", "课程安排"])

    def test_duplicate_supplemental_evidence_is_unioned_before_grounding(self):
        events = [
            local_event("报告提交", ["S1"], summary="周五前提交报告。", deadline="周五前"),
            local_event("报告提交", ["S2"], summary="周五前提交报告。", deadline="周五前"),
        ]
        segments = {"S1": {"text": "报告周五前提交。", "start": 1, "end": 2}, "S2": {"text": "请大家按刚才的截止时间提交报告。", "start": 3, "end": 4}}
        published, _ = _resolve_canonical_events(events, segments)
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["evidence_segment_ids"], ["S1", "S2"])

    def test_duplicate_events_merge_evidence_but_conflicting_deadlines_stay_independent(self):
        events = [
            local_event("作业", ["S1"], summary="完成作业。", deadline="周一前"),
            local_event("作业", ["S2"], summary="完成作业。", deadline="周一前"),
            local_event("作业", ["S3"], summary="完成作业。", deadline="周二前"),
        ]
        segments = {key: {"text": text, "start": index, "end": index + 1} for index, (key, text) in enumerate([("S1", "作业周一前交。"), ("S2", "作业周一前交。"), ("S3", "另一项作业周二前交。")])}
        original = deepcopy(events)
        published, _ = _resolve_canonical_events(events, segments)
        self.assertEqual(len(published), 2)
        self.assertEqual(published[0]["evidence_segment_ids"], ["S1", "S2"])
        self.assertEqual(len(published[0]["evidence"]), 2)
        self.assertEqual(events, original)

    def test_effective_notifications_are_not_truncated_to_a_target_count(self):
        events = [local_event(f"事项{index}", [f"S{index}"], summary=f"独立的必要事项{index}。") for index in range(55)]
        self.assertEqual(len(self.display_events(events)), 55)

    def test_subject_precedes_delivery_channel_and_assignment_deadline_stays_independent(self):
        result = self.display_events([
            local_event("群使用", ["S1"], summary="微信群发布通知。", channel="微信群"),
            local_event("调课", ["S2"], summary="10月9日停课。", channel="微信群"),
            local_event("后续安排", ["S3"], summary="10月16日补课。", channel="课堂派"),
            local_event("课堂派实名", ["S4"], summary="课堂派使用真实姓名。", channel="课堂派"),
            local_event("作业提交", ["S5"], summary="在课堂派提交作业。", channel="课堂派", deadline="本周末"),
            local_event("期末安排", ["S6"], summary="期末考试闭卷。", channel="课堂派"),
            local_event("课堂要求", ["S7"], summary="课堂派进行考勤签到。", channel="课堂派"),
        ], ("群使用", [0]), ("课程安排", [1, 2]), ("课堂派实名", [3]), ("作业提交", [4]), ("期末安排", [5]), ("课堂要求", [6]))
        self.assertEqual([item["title"] for item in result], ["群使用", "课程安排", "课堂派实名", "作业提交", "期末安排", "课堂要求"])
        self.assertNotIn("deadline", result[2])
        self.assertEqual(result[3]["deadline"], "本周末")

    def test_different_or_ambiguous_groups_and_shared_delivery_channels_stay_independent(self):
        events = [
            local_event("微信群加入", ["S1"], channel="微信群"),
            local_event("加入QQ群", ["S2"], summary="加入助教QQ群。"),
            local_event("群平台关系", ["S3"], summary="微信群和课堂派的关系尚不明确。"),
            local_event("教材购买", ["S4"], channel="学校网站"),
            local_event("实验室安全培训", ["S5"], channel="学校网站"),
        ]
        self.assertEqual([item["title"] for item in self.display_events(events)], [item["title"] for item in events])

    def test_platform_subject_is_not_replaced_by_its_delivery_channel(self):
        result = self.display_events([
            local_event("微信群加入", ["S1"], summary="加入课程微信群。", channel="微信群"),
            local_event("课堂派加入码", ["S2"], summary="课堂派加入码发到微信群。", channel="微信群", identifier="ABC123"),
            local_event("课堂派实名", ["S3"], summary="课堂派使用真实姓名和学号。", channel="课堂派"),
        ], ("微信群加入", [0]), ("课堂派", [1, 2]))
        self.assertEqual([item["title"] for item in result], ["微信群加入", "课堂派"])
        self.assertEqual(result[1]["evidence_segment_ids"], ["S2", "S3"])
        self.assertIn("ABC123", result[1]["identifier"])

    def test_synthesis_can_include_title_only_numbers_and_related_facts(self):
        events = [
            local_event("微信群群号5555", ["S1"], summary="请加入课程群，昵称需要姓名+学号。", channel="微信群"),
            local_event("二维码", ["S2"], summary="二维码稍后发群。"),
            local_event("后续通知", ["S3"], summary="后续通知在群里发布。"),
        ]
        published, _ = _resolve_canonical_events(events, {
            f"S{index}": {"text": "。".join(str(value) for value in event.values()), "start": index, "end": index + 1}
            for index, event in enumerate(events, 1)
        })
        def synthesize(group):
            self.assertEqual([event["title"] for event in group["canonical_events"]], [event["title"] for event in events])
            return {"title": "课程微信群", "summary": "加入群号5555的课程群，昵称改为姓名+学号；二维码稍后发群，后续通知在群里发布。"}
        result = _aggregate_related_events(published, self.coreferencer(("课程微信群", [0, 1, 2])), synthesize)[0]
        for fact in ("5555", "二维码稍后发群", "姓名+学号", "后续通知在群里发布"):
            self.assertIn(fact, result["summary"])

    def test_platform_composition_fuses_facts_without_title_annotations_or_repeated_identity(self):
        events = [
            local_event("课堂派实名信息", ["S1"], summary="在课堂派中填写真实姓名和学号，否则导出平时成绩时可能找不到人，影响平时成绩。", channel="课堂派", consequence="可能影响平时成绩"),
            local_event("加入课程平台并实名", ["S2"], summary="加课码发到群里后加入课程平台，并在里面使用真实姓名，方便统计平时作业和平时成绩。", channel="群", action="加入课程平台并使用真实姓名"),
        ]
        before = deepcopy(events)
        def synthesize(group):
            self.assertEqual(len(group["canonical_events"]), 2)
            return {"title": "课堂派", "summary": "加课码发到群里后加入课程平台；在课堂派填写真实姓名和学号，可能影响平时成绩。"}
        segments = {f"S{index}": {"text": "。".join(str(value) for value in event.values()), "start": index, "end": index + 1} for index, event in enumerate(events, 1)}
        published, _ = _resolve_canonical_events(events, segments)
        result = _aggregate_related_events(published, self.coreferencer(("课堂派", [0, 1])), synthesize)
        self.assertEqual(len(result), 1)
        summary = result[0]["summary"]
        for fact in ("课堂派", "真实姓名", "学号", "加入课程平台", "加课码", "可能影响平时成绩"):
            self.assertIn(fact, summary)
        for redundant in ("身份设置：", "使用与通知：", "（课堂派实名信息）", "（加入课程平台并实名）", "可能找不到人", "方便统计", "里面使用真实姓名"):
            self.assertNotIn(redundant, summary)
        self.assertEqual(summary.count("真实姓名"), 1)
        self.assertEqual(summary.count("平时成绩"), 1)
        self.assertLessEqual(len(summary), 85)
        self.assertEqual(result[0]["evidence_segment_ids"], ["S1", "S2"])
        self.assertEqual(events, before)

    def test_platform_structured_slots_do_not_repeat_actions_already_in_summaries(self):
        events = [
            local_event("课堂派实名及作业提交", ["S1"], summary="在课堂派中填写真实姓名和学号，后续作业也在课堂派提交；未填真实姓名可能影响平时成绩。", channel="课堂派", action="在课堂派中填写真实姓名和学号并提交作业", constraint="必须填写真实姓名和学号", consequence="可能影响平时成绩"),
            local_event("加入课程平台并实名", ["S2"], summary="老师会把加课码发到群里，加一下课程平台，并在里面使用真实姓名，方便统计平时作业和平时成绩。", action="加入课程平台并使用真实姓名", constraint="使用真实姓名", consequence="方便统计平时作业和平时成绩"),
        ]
        segments = {f"S{index}": {"text": "。".join(str(value) for value in event.values()), "start": index, "end": index + 1} for index, event in enumerate(events, 1)}
        published, _ = _resolve_canonical_events(events, segments)
        result = _aggregate_related_events(published, self.coreferencer(("课堂派", [0, 1])), lambda group: {"title": "课堂派", "summary": "加课码发到群里后加入课程平台；在课堂派填写真实姓名和学号，在课堂派提交作业，可能影响平时成绩。"})
        self.assertEqual(len(result), 1)
        summary = result[0]["summary"]
        for fact in ("真实姓名", "学号", "课堂派提交", "加课码", "课程平台", "可能影响平时成绩"):
            self.assertIn(fact, summary)
        self.assertEqual(summary.count("填写真实姓名和学号"), 1)
        self.assertEqual(summary.count("影响平时成绩"), 1)
        self.assertNotIn("必须填写真实姓名和学号", summary)
        self.assertNotIn("加入课程平台并使用真实姓名", summary)
        self.assertNotIn("；使用真实姓名", summary)

    def test_aggregation_keeps_distinct_dates_uncertainty_and_critical_restrictions(self):
        events = [
            local_event("周三课程安排", ["S1"], summary="周三还有一次课。", category="notice"),
            local_event("28号课程安排", ["S2"], summary="28号星期一可能上课并讲解作业，可能是最后一次课。", category="notice", uncertainty="可能为最后一次课"),
            local_event("30号课程安排", ["S3"], summary="30号可能不上课。", category="notice", uncertainty="可能不上课"),
            local_event("考勤规则", ["S4"], summary="下课前找老师补签，离开后再找老师不算。"),
            local_event("期末考试", ["S5"], summary="10月20日第一至三章闭卷考试。"),
        ]
        result = self.display_events(events, ("课程安排", [0, 1, 2]), ("考勤规则", [3]), ("期末考试", [4]))
        schedule = result[0]["summary"]
        for fact in ("周三", "28号", "星期一", "可能上课", "最后一次课", "30号", "可能不上课"):
            self.assertIn(fact, schedule)
        self.assertEqual(result[1]["summary"], events[3]["summary"])
        self.assertEqual(result[2]["summary"], events[4]["summary"])

    def test_group_join_and_nickname_are_one_notification_with_both_actions(self):
        events = [
            local_event("扫码加入课程微信群", ["S1"], summary="扫码加入课程微信群，加入码1234。", channel="微信群", identifier="1234"),
            local_event("修改群昵称", ["S2"], summary="群昵称改为姓名+学号。", constraint="姓名+学号"),
        ]
        original = deepcopy(events)
        result = self.display_events(events, ("课程微信群", [0, 1]))
        self.assertEqual(len(result), 1)
        for fact in ("扫码加入", "1234", "群昵称", "姓名+学号"):
            self.assertIn(fact, result[0]["summary"])
        self.assertEqual(result[0]["evidence_segment_ids"], ["S1", "S2"])
        self.assertEqual(events, original)

    def test_one_assignment_collects_submission_deadline_and_grading_without_repeated_text(self):
        events = [
            local_event("第一章作业", ["S1"], summary="完成第一章作业。"),
            local_event("作业需在截止时间前提交", ["S2"], summary="第一章作业周五前在课堂派提交。", deadline="周五前", channel="课堂派", action="在课堂派提交作业"),
            local_event("作业计入平时成绩", ["S3"], summary="第一章作业计入平时成绩。", consequence="计入平时成绩"),
            local_event("再次提醒提交", ["S4"], summary="第一章作业周五前在课堂派提交。", action="在课堂派提交作业"),
        ]
        published, _ = _resolve_canonical_events(events, {
            f"S{index}": {"text": "。".join(str(value) for value in event.values()), "start": index, "end": index + 1}
            for index, event in enumerate(events, 1)
        })
        result = _aggregate_related_events(published, self.coreferencer(("第一章作业", [0, 1, 2, 3])), lambda group: {"title": "第一章作业", "summary": "完成第一章作业，周五前在课堂派提交，计入平时成绩。"})
        self.assertEqual(len(result), 1)
        summary = result[0]["summary"]
        for fact in ("第一章", "完成", "周五前", "课堂派提交", "计入平时成绩"):
            self.assertIn(fact, summary)
        self.assertEqual(summary.count("周五前在课堂派提交"), 1)
        self.assertEqual(result[0]["evidence_segment_ids"], ["S1", "S2", "S3", "S4"])
        self.assertIn("周五前", result[0]["deadline"])

    def test_final_synthesis_deduplicates_scope_and_deadline_but_keeps_grade_and_uncertainty(self):
        events = [
            local_event("第一章作业", ["S1"], summary="完成练习册第一章全部内容（含测验卷）。"),
            local_event("作业范围提醒", ["S2"], summary="第一章所有内容及测验卷都要完成。"),
            local_event("作业提交", ["S3"], summary="第一章作业预计周五前拍照上传课堂派。", deadline="周五前", uncertainty="预计周五前"),
            local_event("截止和成绩提醒", ["S4"], summary="这个作业截止时间之前提交，计入平时成绩。", consequence="计入平时成绩"),
        ]
        segments = {f"S{index}": {"text": "。".join(str(value) for value in event.values()), "start": index * 10, "end": index * 10 + 2}
                    for index, event in enumerate(events, 1)}
        published, _ = _resolve_canonical_events(events, segments)
        def synthesize(group):
            self.assertEqual(group["topic"], "第一章作业")
            self.assertEqual([item["title"] for item in group["canonical_events"]], [item["title"] for item in events])
            return {"title": "第一章作业", "summary": "完成练习册第一章全部内容（含测验卷），预计周五前拍照上传课堂派；计入平时成绩。"}
        result = _aggregate_related_events(published, self.coreferencer(("第一章作业", [0, 1, 2, 3])), synthesize)
        self.assertEqual(len(result), 1)
        summary = result[0]["summary"]
        self.assertEqual(summary.count("第一章全部内容"), 1)
        self.assertEqual(summary.count("测验卷"), 1)
        self.assertEqual(summary.count("周五前"), 1)
        self.assertNotIn("截止时间之前", summary)
        self.assertIn("计入平时成绩", summary)
        self.assertIn("预计", summary)
        self.assertEqual(result[0]["evidence_segment_ids"], ["S1", "S2", "S3", "S4"])
        self.assertEqual(result[0]["source_time"], {"start": 10, "end": 42})

    def test_generic_deadline_joins_only_the_assignment_established_by_context(self):
        events = [
            local_event("第一章作业", ["S1"], summary="完成练习册第一章（含测验卷），拍照提交。"),
            local_event("提交提醒", ["S2"], summary="这个作业需在周五前上传课堂派。", deadline="周五前"),
            local_event("实验报告", ["S3"], summary="实验报告下周一提交。", deadline="下周一"),
        ]
        result = self.display_events(events, ("第一章作业", [0, 1]), ("实验报告", [2]))
        self.assertEqual([item["title"] for item in result], ["第一章作业", "实验报告"])
        self.assertEqual(result[0]["evidence_segment_ids"], ["S1", "S2"])
        self.assertEqual(result[1]["deadline"], "下周一")

    def test_this_task_coreference_can_use_source_evidence_and_time(self):
        events = [
            local_event("第一章练习", ["S1"], summary="练习册第一章需要完成。"),
            local_event("这个要拍照上传", ["S2"], summary="这个要拍照上传。"),
            local_event("下周课程", ["S3"], summary="下周一继续上课。", category="notice"),
        ]
        segments = {
            "S1": {"text": "完成练习册第一章。", "start": 10, "end": 11},
            "S2": {"text": "这个第一章练习拍照上传。", "start": 12, "end": 13},
            "S3": {"text": "下周一继续上课。", "start": 80, "end": 81},
        }
        published, _ = _resolve_canonical_events(events, segments)
        observed = []
        def coreference(candidates):
            observed.extend(deepcopy(candidates))
            return self.coreferencer(("第一章练习", [0, 1]), ("下周课程", [2]))(candidates)
        result = _aggregate_related_events(published, coreference, self.join_summaries)
        self.assertEqual(len(result), 2)
        self.assertEqual(observed[1]["evidence"][0]["text"], segments["S2"]["text"])
        self.assertEqual(observed[1]["source_time"], {"start": 12, "end": 13})
        self.assertEqual(result[0]["source_time"], {"start": 10, "end": 13})
        self.assertEqual(result[0]["evidence_segment_ids"], ["S1", "S2"])

    def test_weak_relation_does_not_merge_events_just_because_they_share_a_channel(self):
        result = self.display_events([
            local_event("课程群", ["S1"], summary="课程群发布通知。", channel="微信群"),
            local_event("实验报告", ["S2"], summary="实验报告在课程群里提醒提交。", channel="微信群"),
            local_event("下一周课程", ["S3"], summary="下一周课程时间在群里通知。", channel="微信群", category="notice"),
        ])
        self.assertEqual([event["title"] for event in result], ["课程群", "实验报告", "下一周课程"])
        self.assertEqual([event["evidence_segment_ids"] for event in result], [["S1"], ["S2"], ["S3"]])

    def test_unrelated_report_deadline_is_not_attributed_to_chapter_assignment(self):
        events = [
            local_event("第一章作业", ["S1"], summary="完成第一章作业。"),
            local_event("实验报告作业", ["S2"], summary="实验报告作业下周提交。", deadline="下周"),
        ]
        self.assertEqual([event["title"] for event in self.display_events(events)], ["第一章作业", "实验报告作业"])

    def test_assignment_deadline_is_same_topic_but_next_class_schedule_is_not(self):
        events = [
            local_event("加入课程群", ["S1"], summary="扫码加入课程群。", channel="微信群"),
            local_event("第一章作业", ["S2"], summary="完成练习册第一章全部内容（含测验卷），拍照上传，并在节日时间之前提交。", deadline="节日时间之前"),
            local_event("作业提交截止提醒", ["S3"], summary="在截止时间之前上交作业，该作业计入平时成绩。", consequence="计入平时成绩"),
            local_event("下周一课程安排", ["S4"], summary="下周一先讲解作业，再学习第二章内容。", category="notice"),
        ]
        segments = {f"S{index}": {"text": "。".join(str(value) for value in event.values()) + (f"。{event['deadline']}{event['summary']}" if event.get("deadline") else ""), "start": index, "end": index + 1} for index, event in enumerate(events, 1)}
        published, _ = _resolve_canonical_events(events, segments)
        topics = []
        def synthesize(group):
            topics.append((group["topic"], [item["title"] for item in group["canonical_events"]]))
            return {"title": group["topic"], "summary": group["canonical_events"][0]["summary"]}
        _aggregate_related_events(published, self.coreferencer(("课程微信群", [0]), ("第一章作业", [1, 2]), ("课程安排", [3])), synthesize)
        self.assertEqual(topics, [
            ("加入课程群", ["加入课程群"]),
            ("第一章作业", ["第一章作业", "作业提交截止提醒"]),
            ("下周一课程安排", ["下周一课程安排"]),
        ])

    def test_identity_dedup_keeps_new_student_id_requirement(self):
        result = self.display_events([
            local_event("课堂派实名", ["S1"], summary="在课堂派填写真实姓名。", channel="课堂派"),
            local_event("加入课堂派", ["S2"], summary="加入课堂派，并在平台内填写真实姓名和学号。", channel="课堂派"),
        ], ("课堂派", [0, 1]))
        self.assertEqual(len(result), 1)
        self.assertIn("真实姓名和学号", result[0]["summary"])

    def test_final_synthesis_sees_all_canonical_events_once_and_preserves_provenance(self):
        segments = [
            {"text": "扫码进群，扫码加入课程群，昵称改为姓名+学号。", "start": 10, "end": 12},
            {"text": "第一章所有内容及测验卷作业周五前在课堂派提交，计入平时成绩。", "start": 14, "end": 17},
            {"text": "28号可能是最后一次课。", "start": 20, "end": 22},
        ]
        events = [
            local_event("扫码进群", ["S0001"], summary="扫码进群。", channel="微信群"),
            local_event("扫码加入课程群", ["S0001"], summary="扫码加入课程群；群昵称改为姓名+学号。", channel="微信群", constraint="姓名+学号"),
            local_event("第一章所有内容", ["S0002"], summary="第一章所有内容作业周五前在课堂派提交。", deadline="周五前", channel="课堂派"),
            local_event("第一章内容及测验卷", ["S0002"], summary="第一章内容及测验卷作业计入平时成绩。", consequence="计入平时成绩"),
            local_event("课程安排", ["S0003"], summary="28号可能是最后一次课。", uncertainty="可能是最后一次课", category="notice"),
        ]
        before = deepcopy(events)
        received = []
        debug = {}
        synthesized = [
            {"title": "课程微信群", "summary": "扫码加入课程群，昵称改为姓名+学号。"},
            {"title": "第一章作业", "summary": "第一章内容及测验卷周五前在课堂派提交，计入平时成绩。"},
            {"title": "课程安排", "summary": "28号可能是最后一次课。"},
        ]
        def synthesize(group):
            received.append(deepcopy(group))
            return synthesized[len(received) - 1]
        coreference_inputs = []
        def coreference(candidates):
            coreference_inputs.append(deepcopy(candidates))
            return self.coreferencer(("课程微信群", [0, 1]), ("第一章作业", [2, 3]), ("课程安排", [4]))(candidates)
        result = analyze_lecture(
            "\n".join(segment["text"] for segment in segments), segments,
            analyzer=lambda *_: {"local_events": events},
            notification_merger=lambda *_: {"canonical_events": events},
            notification_coreferencer=coreference,
            notification_synthesizer=synthesize,
            debug_hook=lambda name, payload: debug.update({name: payload}),
        )
        self.assertEqual(len(received), 3)
        self.assertEqual(len(coreference_inputs), 1)
        self.assertEqual([item["event_id"] for item in coreference_inputs[0]], [f"e{index}" for index in range(1, 6)])
        self.assertEqual([item["title"] for item in coreference_inputs[0]], [event["title"] for event in events])
        self.assertEqual(coreference_inputs[0][2]["evidence"], [{"segment_id": "S0002", **segments[1]}])
        self.assertEqual(coreference_inputs[0][2]["source_time"], {"start": 14, "end": 17})
        self.assertEqual(coreference_inputs[0][2]["deadline"], "周五前")
        self.assertEqual([group["topic"] for group in received], ["扫码进群", "第一章所有内容", "课程安排"])
        self.assertEqual([group["suggested_title"] for group in debug["notification_coreference"]["raw_result"]["groups"]], ["课程微信群", "第一章作业", "课程安排"])
        self.assertEqual([[event["title"] for event in group["canonical_events"]] for group in received], [
            ["扫码进群", "扫码加入课程群"], ["第一章所有内容", "第一章内容及测验卷"], ["课程安排"],
        ])
        self.assertEqual([event for group in received for event in group["canonical_events"]], debug["notification_global_output"]["published_events"])
        self.assertEqual(received[0]["canonical_events"][0]["evidence"], [{"segment_id": "S0001", **segments[0]}])
        self.assertEqual(received[1]["canonical_events"][0]["source_time"], {"start": 14, "end": 17})
        self.assertEqual(events, before)
        self.assertEqual(len(result["notifications"]), len(received))
        self.assertEqual(result["notifications"][0]["summary"].count("扫码"), 1)
        self.assertEqual(result["notifications"][1]["summary"].count("第一章"), 1)
        self.assertNotIn("截止时间之前", result["notifications"][1]["summary"])
        self.assertIn("周五前", result["notifications"][1]["summary"])
        self.assertIn("课堂派", result["notifications"][1]["summary"])
        self.assertIn("计入平时成绩", result["notifications"][1]["summary"])
        self.assertIn("可能", result["notifications"][2]["summary"])
        self.assertEqual(result["notifications"][0]["evidence_segment_ids"], ["S0001"])
        self.assertEqual(result["notifications"][1]["evidence"], [{"segment_id": "S0002", **segments[1]}])
        self.assertEqual(result["notifications"][1]["source_time"], {"start": 14, "end": 17})
        self.assertEqual(result["notifications"][1]["deadline"], "第一章所有内容：周五前")

    def test_nonempty_canonical_events_require_synthesizer(self):
        events = [local_event("课程微信群", ["S0001"], summary="扫码加入课程微信群。")]
        result = analyze_lecture(
            "扫码加入课程微信群。", [{"text": "扫码加入课程微信群。", "start": 1, "end": 2}],
            analyzer=lambda *_: {"local_events": events},
            notification_merger=lambda *_: {"canonical_events": events},
            notification_coreferencer=self.coreferencer(),
        )
        self.assertEqual(result.pop("failure")["code"], "LLM_RESPONSE_INVALID")
        self.assertEqual(result, {"notifications": [], "error": "模型服务请求失败"})

    def test_invalid_coreference_membership_fails_analysis_without_synthesis_or_fallback(self):
        events = [local_event("第一章作业", ["S0001"], summary="完成第一章作业。"),
                  local_event("实验报告", ["S0002"], summary="完成实验报告。")]
        group = lambda group_id, members, title: {"group_id": group_id, "member_ids": members, "suggested_title": title}
        invalid = [
            {"groups": [group("g1", ["e1"], "第一章作业")]},
            {"groups": [group("g1", ["e1", "e1", "e2"], "作业")]},
            {"groups": [group("g1", ["e1", "e9"], "作业"), group("g2", ["e2"], "报告")]},
            {"groups": [group("g1", ["e1"], "作业"), group("g1", ["e2"], "报告")]},
            {"groups": [group("g1", [], "作业"), group("g2", ["e1", "e2"], "报告")]},
            {"groups": [group("g1", ["e1"], " "), group("g2", ["e2"], "报告")]},
            {"groups": [group("g1", ["e1", "e2"], "作业")], "comment": "extra"},
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                result = analyze_lecture(
                    "完成第一章作业。完成实验报告。",
                    [{"text": "完成第一章作业。", "start": 1, "end": 2}, {"text": "完成实验报告。", "start": 3, "end": 4}],
                    analyzer=lambda *_: {"local_events": events},
                    notification_merger=lambda *_: {"canonical_events": events},
                    notification_coreferencer=lambda _candidates: payload,
                    notification_synthesizer=lambda _group: self.fail("invalid groups must not reach synthesis"),
                )
                self.assertEqual(result.pop("failure")["code"], "LLM_RESPONSE_INVALID")
                self.assertEqual(result, {"notifications": [], "error": "模型服务请求失败"})

    def test_false_title_hint_is_not_a_synthesis_fact_and_groups_follow_source_time(self):
        events = [
            {**local_event("下周课程继续上课", ["S1"], summary="下周课程继续上课。"),
             "evidence": [{"segment_id": "S1", "text": "下周课程继续上课。", "start": 10, "end": 12}], "source_time": {"start": 10, "end": 12}},
            {**local_event("期末考试", ["S2"], summary="期末考试闭卷。"),
             "evidence": [{"segment_id": "S2", "text": "期末考试闭卷。", "start": 20, "end": 22}], "source_time": {"start": 20, "end": 22}},
        ]
        observed = []
        def synthesize(group):
            observed.append(group["topic"])
            return {"title": group["topic"], "summary": group["canonical_events"][0]["summary"]}
        result = _aggregate_related_events(events, lambda _items: {"groups": [
            {"group_id": "g2", "member_ids": ["e2"], "suggested_title": "期末考试"},
            {"group_id": "g1", "member_ids": ["e1"], "suggested_title": "下周停课"},
        ]}, synthesize)
        self.assertEqual(observed, ["下周课程继续上课", "期末考试"])
        self.assertEqual([item["title"] for item in result], observed)
        self.assertEqual([item["source_time"]["start"] for item in result], [10, 20])

    def test_synthesis_discards_extra_model_keys_without_changing_notification_schema(self):
        event = {**local_event("课程群", ["S0001"], summary="加入课程群。"),
                 "evidence": [{"segment_id": "S0001", "text": "加入课程群。", "start": 10, "end": 11}],
                 "source_time": {"start": 10, "end": 11}}
        output = _aggregate_related_events([event], self.coreferencer(), lambda _group: {"title": "课程群", "summary": "加入课程群。", "summary_note": "不应保存", "topic": "extra"})
        self.assertEqual(output, [event])

    def test_invalid_synthesis_payload_fails_analysis(self):
        event = local_event("作业", ["S0001"], summary="周五前提交作业。", deadline="周五前")
        invalid = [None, {}, {"notifications": []}, {"title": "作业", "summary": " "}, {"title": 42, "summary": "提交作业。"}]
        for payload in invalid:
            with self.subTest(payload=payload):
                result = analyze_lecture(
                    "周五前提交作业。", [{"text": "周五前提交作业。", "start": 1, "end": 2}],
                    analyzer=lambda *_: {"local_events": [event]},
                    notification_merger=lambda *_: {"canonical_events": [event]},
                    notification_coreferencer=self.coreferencer(),
                    notification_synthesizer=lambda _groups: payload,
                )
                self.assertEqual(result.pop("failure")["code"], "LLM_RESPONSE_INVALID")
                self.assertEqual(result, {"notifications": [], "error": "模型服务请求失败"})

    def test_related_events_form_display_topics_without_changing_canonical_events(self):
        facts = [
            ("建立微信群", "课程微信群已经建立，后续通知群里发布。", {"channel": "微信群"}),
            ("微信群二维码", "微信群二维码稍后发群，群号5555。", {"channel": "微信群", "identifier": "5555"}),
            ("修改群昵称", "群昵称改为姓名+学号。", {"constraint": "姓名+学号"}),
            ("课堂派提交作业", "在课堂派提交作业。", {"channel": "课堂派", "action": "提交作业"}),
            ("课堂派实名", "课堂派使用真实姓名和学号，便于导出平时成绩。", {"channel": "课堂派", "constraint": "真实姓名和学号", "consequence": "导出平时成绩"}),
            ("作业要求", "课堂派作业在本周末完成第一章第3题。", {"channel": "课堂派", "deadline": "本周末", "constraint": "第一章第3题"}),
            ("课程日期", "10月9日上课。", {}),
            ("后续课程安排", "后续课程在周五上课。", {}),
            ("考勤签到", "本次课需要签到。", {}),
            ("期末考试", "期末考试闭卷。", {}),
            ("另一项考勤", "下次课点名。", {}),
            ("另一场考试", "下周进行小测。", {}),
        ]
        segments = [{"text": summary, "start": start, "end": start + 2} for start, (_, summary, _) in zip([2990, 3007, 3057, 3200, 3250, 3300, 3400, 3450, 3500, 3550, 3600, 3650], facts)]
        events = [local_event(title, [f"S{index:04d}"], summary=summary, **fields) for index, (title, summary, fields) in enumerate(facts, 1)]
        original = deepcopy(events)
        debug = {}
        display_titles = ["课程微信群", "课堂派", "作业要求", "课程安排", "考勤签到", "期末考试", "另一项考勤", "另一场考试"]
        synthesized = []
        def synthesize(group):
            synthesized.append(group)
            return {"title": display_titles[len(synthesized) - 1], "summary": self.join_summaries(group)["summary"]}
        result = analyze_lecture(
            "\n".join(item[1] for item in facts), segments,
            analyzer=lambda *_: {"local_events": events},
            notification_merger=lambda *_: {"canonical_events": events},
            notification_coreferencer=self.coreferencer(
                ("课程微信群", [0, 1, 2]), ("课堂派", [3, 4]), ("作业要求", [5]),
                ("课程安排", [6, 7]), ("考勤签到", [8]), ("期末考试", [9]),
                ("另一项考勤", [10]), ("另一场考试", [11]),
            ),
            notification_synthesizer=synthesize,
            debug_hook=lambda name, payload: debug.update({name: payload}),
        )
        notices = result["notifications"]
        self.assertEqual([notice["title"] for notice in notices], display_titles)
        self.assertEqual(events, original)
        self.assertEqual(len(debug["notification_global_output"]["published_events"]), len(events))
        self.assertEqual(notices[0]["evidence_segment_ids"], ["S0001", "S0002", "S0003"])
        self.assertEqual([item["start"] for item in notices[0]["evidence"]], [2990, 3007, 3057])
        self.assertEqual([item["text"] for notice in notices for item in notice["evidence"]], [item["text"] for item in segments])
        for label in ("身份设置：", "加入与访问：", "使用与通知："):
            self.assertNotIn(label, notices[0]["summary"])
        self.assertIn("姓名+学号", notices[0]["summary"])
        self.assertIn("导出平时成绩", notices[1]["summary"])
        self.assertNotIn("deadline", notices[0])
        self.assertEqual(notices[2]["deadline"], "本周末")

    def test_aggregation_keeps_conflicting_values_shared_evidence_and_unknown_topics(self):
        evidence = {"segment_id": "S0001", "text": "课程通知", "start": None, "end": None}
        events = [
            {**local_event("微信群加入", ["S0001"], channel="微信群", identifier="1111", deadline="周一", uncertainty="日期待确认"), "evidence": [evidence], "source_time": {"start": None, "end": None}},
            {**local_event("微信群二维码", ["S0001"], channel="微信群", identifier="2222", deadline="周二"), "evidence": [evidence], "source_time": {"start": None, "end": None}},
            {**local_event("平台通知", ["S0001"], summary="微信群和课堂派的关系尚不明确。"), "evidence": [evidence], "source_time": {"start": None, "end": None}},
        ]
        original = deepcopy(events)
        result = _aggregate_related_events(events, self.coreferencer(("课程微信群", [0, 1]), ("平台通知", [2])), self.join_summaries)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[1], events[2])
        self.assertEqual(result[0]["identifier"], "微信群加入：1111\n微信群二维码：2222")
        self.assertEqual(result[0]["deadline"], "微信群加入：周一\n微信群二维码：周二")
        self.assertEqual(result[0]["uncertainty"], "微信群加入：日期待确认")
        self.assertEqual(result[0]["evidence"], [evidence])
        self.assertEqual(events, original)

    def test_global_pass_merges_local_events_and_derives_source_from_segment_ids(self):
        segments = [
            {"text": "课程微信群已经建立。", "start": 100.0, "end": 104.0},
            {"text": "群号是5555，昵称改成真实姓名和学号。", "start": 105.0, "end": 110.0},
        ]
        received = {}

        def global_merger(events, evidence):
            received["events"], received["evidence"] = events, evidence
            return {"canonical_events": [local_event("课程微信群", ["S0001", "S0002"], channel="微信群", identifier="5555", constraint="昵称使用真实姓名和学号")]}

        result = analyze_lecture(
            "\n".join(item["text"] for item in segments), segments,
            analyzer=lambda _text, _segments: {"local_events": [local_event("建群", ["S0001"]), local_event("改昵称", ["S0002"])]},
            notification_merger=global_merger,
            notification_coreferencer=self.coreferencer(),
            notification_synthesizer=self.join_summaries,
        )

        self.assertEqual([item["segment_id"] for item in received["evidence"]], ["S0001", "S0002"])
        event = result["notifications"][0]
        self.assertEqual(event["source_time"], {"start": 100.0, "end": 110.0})
        self.assertEqual(event["evidence"][1]["text"], segments[1]["text"])
        self.assertNotIn("timestamp", event)

    def test_global_events_with_same_category_remain_separate_when_model_keeps_them_separate(self):
        segments = [{"text": "周五前交作业。", "start": 1, "end": 2}, {"text": "第十六周项目答辩。", "start": 3, "end": 4}]
        result = analyze_lecture(
            "\n".join(item["text"] for item in segments), segments,
            analyzer=lambda *_args: {"local_events": [local_event("周五作业", ["S0001"]), local_event("项目答辩", ["S0002"])]},
            notification_merger=lambda events, evidence: {"canonical_events": [local_event("周五作业", ["S0001"], deadline="周五前"), local_event("项目答辩", ["S0002"])]},
            notification_coreferencer=self.coreferencer(),
            notification_synthesizer=self.join_summaries,
        )
        self.assertEqual([item["title"] for item in result["notifications"]], ["周五作业", "项目答辩"])

    def test_rejects_foreign_evidence_id_then_uses_one_global_repair(self):
        repairs = []
        result = analyze_lecture(
            "作业下周一前交。", [{"text": "作业下周一前交。", "start": 1, "end": 2}],
            analyzer=lambda *_args: {"local_events": [local_event("作业", ["S0001"])]},
            notification_merger=lambda *_args: {"canonical_events": [local_event("作业", ["S9999"])]},
            notification_merger_repairer=lambda _raw, error, _events, _evidence: repairs.append(error) or {"canonical_events": [local_event("作业", ["S0001"], deadline="下周一前")]},
            notification_coreferencer=self.coreferencer(),
            notification_synthesizer=self.join_summaries,
        )
        self.assertEqual(len(repairs), 1)
        self.assertEqual(result["notifications"][0]["deadline"], "下周一前")

    def test_excludes_individual_global_events(self):
        result = analyze_lecture(
            "你补交作业。", [{"text": "你补交作业。", "start": 1, "end": 2}],
            analyzer=lambda *_args: {"local_events": [local_event("补交", ["S0001"], scope="individual")]},
            notification_merger=lambda *_args: {"canonical_events": [local_event("补交", ["S0001"], scope="individual")]},
            notification_coreferencer=lambda _events: self.fail("empty published events must not call coreference"),
            notification_synthesizer=lambda _groups: self.fail("empty published events must not call synthesis"),
        )
        self.assertEqual(result["notifications"], [])

    def test_overlap_retains_stable_segment_ids(self):
        segments = [{"text": "第一段内容", "start": 0, "end": 1}, {"text": "第二段通知", "start": 2, "end": 3}, {"text": "第三段内容", "start": 4, "end": 5}]
        observed = []
        with patch("services.lecture_analysis_service.MAX_CHUNK_CHARS", 10):
            analyze_lecture(
                "\n".join(item["text"] for item in segments), segments,
                analyzer=lambda _text, chunk: observed.append([item["segment_id"] for item in chunk]) or {"local_events": []},
            )
        self.assertGreaterEqual(len(observed), 2)
        self.assertEqual(observed[0][-1], observed[1][0])

    def test_analyzer_error_returns_safe_failure(self):
        result = analyze_lecture("课堂转写", analyzer=lambda *_args: (_ for _ in ()).throw(RuntimeError("unavailable")))
        self.assertEqual(result.pop("failure")["code"], "LLM_PROCESSING_FAILED")
        self.assertEqual(result, {"notifications": [], "error": "模型服务请求失败"})


if __name__ == "__main__":
    unittest.main()
