import unittest
import json

from services.lecture_pipeline import render_notification_section


class NotificationDisplayTests(unittest.TestCase):
    def test_note_json_preserves_aggregated_notification_without_schema_changes(self):
        from services.note_service import normalize_note

        notice = {
            "title": "课程微信群", "scope": "class", "category": "action",
            "summary": "加入与访问：二维码。\n身份设置：姓名+学号。",
            "deadline": "周一\n周二", "uncertainty": "日期待确认",
            "evidence_segment_ids": ["S0001", "S0002"],
            "evidence": [{"segment_id": "S0001", "text": "二维码", "start": 2990, "end": 2992}, {"segment_id": "S0002", "text": "姓名+学号", "start": 3057, "end": 3060}],
            "source_time": {"start": 2990, "end": 3060},
        }
        stored = json.loads(json.dumps({"id": "display", "analysis": {"notifications": [notice]}}))
        self.assertEqual(normalize_note(stored)["analysis"]["notifications"], [notice])

    def test_markdown_hides_evidence_and_retains_business_facts(self):
        notice = {
            "title": "课程微信群", "scope": "class", "summary": "加入与访问：二维码。\n身份设置：姓名+学号。",
            "source_time": {"start": 2990, "end": 3060},
            "action": "扫码入群", "channel": "课程平台", "identifier": "课程群123",
            "deadline": "周一18:00", "constraint": "实名入群", "consequence": "接收课程通知", "uncertainty": "日期待确认",
            "evidence": [{"start": time, "end": time + 2, "text": "证据原文"} for time in [3057, 2990, 3007, 3007]],
        }
        before = json.dumps(notice)
        result = render_notification_section("正文", [notice])
        for field in ("title", "summary", "action", "channel", "identifier", "deadline", "constraint", "consequence", "uncertainty"):
            self.assertIn(notice[field], result)
        for hidden in ("来源：", "查看原文", "证据原文", "00:49:50", "00:50:07", "00:50:57", "00:51:00"):
            self.assertNotIn(hidden, result)
        self.assertEqual(json.dumps(notice), before)

    def test_markdown_hides_untimed_evidence_and_legacy_source_times(self):
        for metadata in (
            {"evidence": [{"start": None, "end": None, "text": "证据原文"}]},
            {"source_time": {"start": 2990, "end": 3060}},
            {"timestamp": 2990},
        ):
            with self.subTest(metadata=metadata):
                notice = {"title": "通知", "scope": "class", "summary": "提交作业", "deadline": "周一18:00", **metadata}
                result = render_notification_section("正文", [notice])
                self.assertIn("提交作业", result)
                self.assertIn("截止时间：周一18:00", result)
                for hidden in ("来源：", "查看原文", "证据原文", "00:49:50", "00:51:00", "未知"):
                    self.assertNotIn(hidden, result)
