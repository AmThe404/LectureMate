import html
import json
import os
import re
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ReadTimeoutError

from services.look_cache_service import LookCacheService
from services.look_service import (
    SEARCH_AGGREGATE_TIME_BUDGET,
    SEARCH_CATALOG_TIME_BUDGET,
    LookAuthError,
    LookProtocolError,
    LookReplayUnavailableError,
    LookRequestError,
    LookService,
    LookServiceConfig,
    LookTimeoutError,
)
from services.look_group_snapshot_service import (
    GroupSnapshotExpired,
    LookGroupSnapshotService,
)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


class MediaResponse:
    """Minimal stand-in for the unauthenticated media probe response."""

    def __init__(self, content_type, status_code=206):
        self.headers = {"Content-Type": content_type}
        self.status_code = status_code
        self.closed = False

    def close(self):
        self.closed = True


class LookSearchServiceTests(unittest.TestCase):
    def setUp(self):
        self.service = LookService(LookServiceConfig(base_url="https://look.example.test", tenant_code="222"))
        self.service._authenticated = True
        self.service._jwt_token = "token"
        self.service._get_userinfo = Mock(return_value={"id": 7, "tenant_id": 1, "account": "22500001"})

    def test_search_normalizes_teaching_classes_and_drops_other_result_types(self):
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 4, "list": [
            {"c_type": "multi", "course_id": 79182, "title": "高铁工程示例",
             "subject_title": "2025-02-24第10-11节",
             "lecturer_name": "张老师", "term_id": 20242, "term_name": "20242", "kkxy_name": "铁道学院"},
            {"c_type": "multi", "course_id": 52000, "title": "线性代数B",
             "subject_title": "2026-09-15第3-4节",
             "lecturer_name": "张甲", "term_id": 20261, "term_name": "20261"},
            {"c_type": "lecture", "course_id": 1, "title": "单次讲座"},
            {"c_type": "multi", "course_id": "null", "title": "无课次"},
            {"c_type": "recommend", "course_id": 9, "title": "推荐"},
        ]}})

        result = self.service.search_courses("  高铁 ", " 张老师 ", "20242", 2)

        self.assertEqual([course["id"] for course in result["courses"]], ["79182", "52000"])
        # Look's real search rows carry the course name in ``title`` and the
        # matched lecture label in ``subject_title``; there is no class name.
        self.assertEqual(result["courses"][0], {
            "id": "79182", "name": "高铁工程示例", "class_name": "",
            "teacher": "张老师", "college": "铁道学院", "type": "multi",
            "semester": {"id": "20242", "label": "20242", "current": False},
        })
        self.assertEqual(result["courses"][1]["name"], "线性代数B")
        self.assertEqual(result["courses"][1]["class_name"], "")
        self.assertEqual(result["courses"][1]["semester"],
                         {"id": "20261", "label": "20261", "current": False})
        self.assertEqual((result["page"], result["per_page"], result["total"]), (2, 16, 4))
        path, params = self.service._get_json.call_args.args[:2]
        self.assertEqual(path, "/pptnote/v1/searchlist")
        self.assertEqual(params, {
            "tenant_id": 1, "user_id": 7, "user_name": "22500001", "page": 2, "per_page": 16,
            "title": "高铁", "realname": "张老师", "trans": "", "tenant_code": "222", "term": "20242",
        })

    def test_search_keeps_empty_results_and_omits_an_empty_term_filter(self):
        self.service._get_json = Mock(return_value={"code": 0, "total": {"list": None}})

        result = self.service.search_courses("线性代数B")

        self.assertEqual(result["courses"], [])
        self.assertEqual(result["total"], 0)
        self.assertNotIn("term", self.service._get_json.call_args.args[1])

    def test_search_rejects_blank_or_oversized_conditions(self):
        for kwargs in ({"title": "  "}, {"title": "课程", "term": "秋季"}, {"title": "课程", "page": 0},
                       {"title": "x" * 61}, {"title": "课程", "per_page": 51}):
            with self.subTest(kwargs=kwargs), self.assertRaises(LookProtocolError):
                self.service.search_courses(**kwargs)

    def test_search_terms_keep_only_identified_options_and_order_newest_first(self):
        self.service._get_json = Mock(return_value={"code": 0, "list": [
            {"id": 39, "term_name": "20252"}, {"id": "", "term_name": "缺 id"},
            {"term_name": "缺 id 和值"}, {"id": 40, "term_name": "20261"},
        ]})

        self.assertEqual(self.service.get_search_terms(), [
            {"id": "40", "label": "20261", "code": "20261"},
            {"id": "39", "label": "20252", "code": "20252"},
        ])
        path, params = self.service._get_json.call_args.args[:2]
        self.assertEqual(path, "/courseapi/index.php/v2/schedule/search-term")
        self.assertEqual(params, {"tenant": 1})

    @staticmethod
    def class_item(course_id, name, teacher, lecture_label="", term_id=20261, term_name="20261"):
        # The shape Look's search endpoint really returns: the course name is in
        # ``title`` and the matching lecture is in ``subject_title``.
        return {"c_type": "multi", "course_id": course_id, "title": name,
                "subject_title": lecture_label or "2026-09-15第1-2节", "lecturer_name": teacher,
                "term_id": term_id, "term_name": term_name}

    def search_classes(self, title, **kwargs):
        # Search is one-term scoped; keep the individual test cases focused on
        # search scoping and paging rather than repeating the same term argument.
        kwargs.setdefault("term", "20261")
        return self.service.search_teaching_classes(title, **kwargs)

    @staticmethod
    def snapshot_group(items):
        classes = [{
            "id": str(item["course_id"]),
            "class_name": item.get("subject_title") or "",
            "semester": {"id": "20261", "label": "20261"},
        } for item in items]
        return {"key": "g1", "name": "线性代数B", "teacher": "张甲",
                "class_count": len(classes), "classes": classes,
                "semesters": [{"id": "20261", "label": "20261"}]}

    def test_search_classes_deduplicate_across_upstream_pages(self):
        self.service._get_json = Mock(side_effect=[
            {"code": 0, "total": {"total": 18, "list": [
                self.class_item(52000, "线性代数B", "张甲", "01008"),
                self.class_item(53000, "线性代数B", "李四", "01009"),
            ]}},
            {"code": 0, "total": {"total": 18, "list": [
                self.class_item(52000, "线性代数B", "张甲", "01008"),
                self.class_item(52001, "线性代数B", "张甲", "01010"),
            ]}},
        ])

        result = self.search_classes("线性代数B")

        self.assertEqual([item["id"] for item in result["classes"]], ["52000", "53000", "52001"])
        self.assertEqual([(item["name"], item["teacher"]) for item in result["classes"]],
                         [("线性代数B", "张甲"), ("线性代数B", "李四"), ("线性代数B", "张甲")])
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["scanned_pages"], 2)
        self.assertFalse(result["truncated"])
        self.assertEqual(self.service._get_json.call_count, 2)

    def test_search_classes_keep_the_same_course_under_different_teachers_apart(self):
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 3, "list": [
            self.class_item(52000, "线性代数B", "张甲"),
            self.class_item(52001, "线性代数B", "李四"),
            self.class_item(52002, "线性代数B", ""),
        ]}})

        result = self.search_classes("线性代数B")

        self.assertEqual([item["teacher"] for item in result["classes"]], ["张甲", "李四", ""])
        self.assertEqual([item["id"] for item in result["classes"]], ["52000", "52001", "52002"])

    def test_search_classes_are_scoped_to_the_requested_term(self):
        items = [
            self.class_item(52000, "线性代数B", "张甲", term_id=20261, term_name="20261"),
            self.class_item(52001, "线性代数B", "张甲", term_id=20251, term_name="20251"),
            self.class_item(52002, "线性代数B", "张甲", term_id=20261, term_name="20261"),
        ]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 3, "list": items}})

        current = self.search_classes("线性代数B", term="39", term_code="20261")
        previous = self.search_classes("线性代数B", term="40", term_code="20251")

        self.assertEqual([item["id"] for item in current["classes"]], ["52000", "52002"])
        self.assertEqual([item["id"] for item in previous["classes"]], ["52001"])
        self.assertTrue(all(item["term"] == "20261" for item in current["classes"]))

    def test_search_classes_compare_the_semester_code_not_the_filter_id(self):
        items = [
            self.class_item(52000, "线性代数B", "张甲", term_id=39, term_name="20261"),
            self.class_item(52001, "线性代数B", "张甲", term_id=40, term_name="20252"),
        ]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 2, "list": items}})

        result = self.search_classes("线性代数B", term="39", term_code="20261")

        self.assertEqual([item["id"] for item in result["classes"]], ["52000"])
        self.assertEqual(result["total"], 1)

    def test_a_foreign_term_row_does_not_hide_the_same_course_in_the_requested_term(self):
        items = [
            self.class_item(52000, "线性代数B", "张甲", term_id=40, term_name="20252"),
            self.class_item(52000, "线性代数B", "张甲", term_id=39, term_name="20261"),
        ]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 2, "list": items}})

        result = self.search_classes("线性代数B", term="39", term_code="20261")

        self.assertEqual([item["id"] for item in result["classes"]], ["52000"])
        self.assertEqual(result["total"], 1)

    def test_search_classes_require_a_term(self):
        with self.assertRaises(LookProtocolError):
            self.service.search_teaching_classes("线性代数B")

    def test_search_classes_page_individual_classes(self):
        items = [self.class_item(50000 + index, f"课程{index}", "张老师") for index in range(12)]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 12, "list": items}})

        first = self.search_classes("课程", page=1, per_page=10)
        second = self.search_classes("课程", page=2, per_page=10)

        self.assertEqual((first["total"], len(first["classes"])), (12, 10))
        self.assertEqual(len(second["classes"]), 2)

    def test_search_classes_flag_a_bounded_scan(self):
        items = [self.class_item(50000 + index, f"课程{index}", "张老师") for index in range(16)]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 400, "list": items}})

        result = self.search_classes("课程")

        self.assertEqual(result["scanned_pages"], 5)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["upstream_total"], 400)
        self.assertEqual(self.service._get_json.call_count, 5)

    def test_search_classes_continue_past_a_page_with_no_eligible_rows(self):
        lecture_only = {"c_type": "single", "course_id": 90001, "title": "讲座",
                        "subject_title": "讲座", "lecturer_name": "王五"}
        self.service._get_json = Mock(side_effect=[
            {"code": 0, "total": {"total": 20, "list": [lecture_only]}},
            {"code": 0, "total": {"total": 20, "list": [self.class_item(52000, "线性代数B", "张甲")]}},
        ])

        result = self.search_classes("线性代数B")

        # The first page's rows were all ineligible, but Look still reports a
        # second page, so stopping there would hide the matching class.
        self.assertEqual([item["name"] for item in result["classes"]], ["线性代数B"])
        self.assertEqual(result["scanned_pages"], 2)
        self.assertFalse(result["truncated"])
        self.assertEqual(self.service._get_json.call_count, 2)

    def test_search_classes_keep_each_class_without_a_teacher_apart(self):
        items = [self.class_item(52000, "线性代数B", ""), self.class_item(52001, "线性代数B", "")]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 2, "list": items}})

        result = self.search_classes("线性代数B")

        self.assertEqual([item["id"] for item in result["classes"]], ["52000", "52001"])

    def test_search_classes_normalize_whitespace_in_course_and_teacher(self):
        items = [self.class_item(52000, "线性代数B", "张 磊"),
                 self.class_item(52001, "  线性代数B ", "张  磊")]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 2, "list": items}})

        result = self.search_classes("线性代数B")

        self.assertEqual(len(result["classes"]), 2)
        self.assertEqual({item["teacher"] for item in result["classes"]}, {"张 磊"})
        self.assertEqual({item["name"] for item in result["classes"]}, {"线性代数B"})

    def test_search_classes_stop_at_the_time_budget(self):
        items = [self.class_item(50000 + index, f"课程{index}", "张老师") for index in range(16)]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 400, "list": items}})

        # The scan sets its deadline, then each page spends four checks: the loop's
        # budget, the search deadline, and the budget left for the identity read
        # and the search read. Page three has none left, so it stops after two.
        clock = [0.0] * 9 + [10_000.0]
        with patch("services.look_service.time.monotonic", side_effect=clock):
            result = self.search_classes("课程")

        self.assertEqual(result["scanned_pages"], 2)
        self.assertTrue(result["truncated"])
        self.assertEqual(self.service._get_json.call_count, 2)
        # Each upstream read is bounded by what is left of the budget.
        timeout = self.service._get_json.call_args.kwargs["timeout"]
        self.assertLessEqual(timeout, SEARCH_AGGREGATE_TIME_BUDGET)

    def test_a_stalled_response_body_is_reported_as_a_timeout(self):
        first_page = {"code": 0, "total": {"total": 32, "list": [
            self.class_item(52000 + index, f"课程{index}", "张老师") for index in range(16)]}}
        stalled = requests.Response()
        stalled.raw = Mock()
        # Requests reads the body eagerly and re-raises a stalled read as a
        # ConnectionError, so the timeout has to be recognised from its cause.
        stalled.raw.stream.side_effect = ReadTimeoutError(None, "/pptnote/v1/searchlist", "body stalled")
        self.service._get_userinfo = Mock(return_value={})

        def read(*_args, **_kwargs):
            read.calls += 1
            return FakeResponse(first_page) if read.calls == 1 else stalled.content
        read.calls = 0
        self.service._session.get = Mock(side_effect=read)

        result = self.search_classes("课程")

        self.assertEqual(result["scanned_pages"], 1)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["classes"]), 10)

    def test_a_refused_connection_stays_a_request_failure(self):
        # urllib3 derives NewConnectionError from its own TimeoutError base, so a
        # refused connection must not be mistaken for a stalled read and reported as
        # a usable partial result.
        first_page = {"code": 0, "total": {"total": 32, "list": [
            self.class_item(52000 + index, f"课程{index}", "张老师") for index in range(16)]}}
        self.service._get_userinfo = Mock(return_value={})

        def read(*_args, **_kwargs):
            read.calls += 1
            if read.calls == 1:
                return FakeResponse(first_page)
            connection = NewConnectionError(None, "connection refused")
            retry = MaxRetryError(None, "/pptnote/v1/searchlist", connection)
            try:
                # urllib3 chains the exhausted retry to the connection error.
                raise retry from connection
            except MaxRetryError as exhausted:
                # Requests wraps an exhausted retry as a ConnectionError.
                raise requests.ConnectionError(exhausted) from exhausted

        read.calls = 0
        self.service._session.get = Mock(side_effect=read)

        with self.assertRaises(LookRequestError) as caught:
            self.search_classes("课程")

        self.assertNotIsInstance(caught.exception, LookTimeoutError)

    def test_the_identity_read_shares_the_search_budget(self):
        # Use the real identity read so it draws from the same budget as the search.
        self.service.__dict__.pop("_get_userinfo", None)
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 0, "list": []}})

        # The deadline is set, the identity read gets what is left, and the search
        # read is never started once that budget is gone.
        with patch("services.look_service.time.monotonic", side_effect=[0.0, 10.0, 25.0]):
            with self.assertRaises(LookTimeoutError):
                self.service.search_courses("课程", timeout=20)

        self.assertEqual(self.service._get_json.call_count, 1)
        self.assertEqual(self.service._get_json.call_args.kwargs["timeout"], 10.0)

    def test_search_classes_keep_the_pages_read_before_a_timeout(self):
        first_page = [self.class_item(52000 + index, f"课程{index}", "张老师") for index in range(16)]
        self.service._get_json = Mock(side_effect=[
            {"code": 0, "total": {"total": 400, "list": first_page}},
            LookTimeoutError("同济 Look 响应超时，请稍后重试"),
        ])

        result = self.search_classes("课程")

        # The rows already read stay usable; only the scan is marked incomplete.
        self.assertEqual(result["scanned_pages"], 1)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["total"], 16)
        self.assertEqual(len(result["classes"]), 10)

    def test_search_classes_report_a_first_page_timeout(self):
        self.service._get_json = Mock(side_effect=LookTimeoutError("同济 Look 响应超时，请稍后重试"))

        # With nothing read yet there is no partial result to show, so the caller
        # still gets a failure it can report.
        with self.assertRaises(LookTimeoutError):
            self.search_classes("课程")

    def test_read_group_classes_pages_a_fixed_snapshot(self):
        items = [self.class_item(52000 + index, "线性代数B", "张甲", f"01{index:03d}") for index in range(10)]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 10, "list": items}})
        group = self.snapshot_group(items)
        self.service.get_search_course = Mock(return_value={"course": {"id": "x"}, "lectures": []})

        first = self.service.read_group_classes(group)
        second = self.service.read_group_classes(group, offset=8)

        self.assertEqual(len(first["classes"]), 8)
        self.assertEqual((first["class_total"], first["offset"], first["has_more"]), (10, 0, True))
        self.assertEqual([item["id"] for item in second["classes"]], ["52008", "52009"])
        self.assertFalse(second["has_more"])
        self.assertEqual(self.service.get_search_course.call_count, 10)

    def test_read_group_classes_isolates_one_failing_class(self):
        items = [self.class_item(52000, "线性代数B", "张甲", "01008"),
                 self.class_item(52001, "线性代数B", "张甲", "01009")]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 2, "list": items}})
        group = self.snapshot_group(items)
        self.service.get_search_course = Mock(side_effect=[
            {"course": {"id": "52000"}, "lectures": [
                {"id": "9001001", "is_listed": True, "has_replay": True},
                {"id": "1133479", "is_listed": False, "has_replay": True},
            ]},
            LookRequestError("该教学班暂时不可用"),
        ])

        detail = self.service.read_group_classes(group)

        self.assertEqual([item["id"] for item in detail["classes"]], ["52000", "52001"])
        self.assertEqual([lecture["id"] for lecture in detail["classes"][0]["lectures"]], ["9001001"])
        self.assertEqual(detail["classes"][1]["error"], "该教学班暂时不可用")
        self.assertEqual(detail["group"]["class_count"], 2)
        self.assertFalse(detail["has_more"])

    def test_read_group_classes_propagates_an_expired_session(self):
        items = [self.class_item(52000, "线性代数B", "张甲")]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 1, "list": items}})
        group = self.snapshot_group(items)
        self.service.get_search_course = Mock(side_effect=LookAuthError("登录已失效"))

        with self.assertRaises(LookAuthError):
            self.service.read_group_classes(group)

    def test_read_group_classes_rejects_invalid_paging(self):
        group = {"key": "g1", "name": "线性代数B", "teacher": "张甲", "classes": []}

        with self.assertRaises(LookProtocolError):
            self.service.read_group_classes(group, offset=-1)

    def test_read_group_classes_stops_when_the_page_budget_is_spent(self):
        items = [self.class_item(52000 + index, "线性代数B", "张甲") for index in range(4)]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 4, "list": items}})
        group = self.snapshot_group(items)
        self.service.get_search_course = Mock(return_value={"course": {"id": "x"}, "lectures": []})

        # One class is read inside the budget; the next check finds it spent, so
        # the remaining classes stay behind ``has_more`` instead of being dropped.
        with patch("services.look_service.time.monotonic",
                   side_effect=[0.0, 0.0, SEARCH_CATALOG_TIME_BUDGET + 1]):
            detail = self.service.read_group_classes(group)

        self.assertEqual([item["id"] for item in detail["classes"]], ["52000"])
        self.assertEqual((detail["class_total"], detail["has_more"]), (4, True))
        self.assertEqual(self.service.get_search_course.call_count, 1)
        # Each class read is bounded by what is left of the page budget.
        self.assertLessEqual(
            self.service.get_search_course.call_args.kwargs["timeout"], SEARCH_CATALOG_TIME_BUDGET)

    def test_read_group_classes_stops_at_a_timed_out_class(self):
        items = [self.class_item(52000 + index, "线性代数B", "张甲") for index in range(3)]
        self.service._get_json = Mock(return_value={"code": 0, "total": {"total": 3, "list": items}})
        group = self.snapshot_group(items)
        self.service.get_search_course = Mock(side_effect=[
            {"course": {"id": "52000"}, "lectures": []},
            LookTimeoutError("同济 Look 响应超时，请稍后重试"),
            {"course": {"id": "52002"}, "lectures": []},
        ])

        detail = self.service.read_group_classes(group)

        # The timed-out class is reported, reading stops there, and the unread
        # class remains reachable through "load more" at the right offset.
        self.assertEqual([item["id"] for item in detail["classes"]], ["52000", "52001"])
        self.assertEqual(detail["classes"][1]["error"], "同济 Look 响应超时，请稍后重试")
        self.assertEqual((detail["class_total"], detail["has_more"]), (3, True))
        self.assertEqual(self.service.get_search_course.call_count, 2)

    def test_search_course_reads_the_lecture_catalog_without_membership(self):
        self.service._get_json = Mock(return_value={
            "code": 0,
            "data": {
                "title": "线性代数B", "lecturer_name": "张甲", "term_name": "20261",
                "course_code": "01008",
                "sub_list": {"2026": {"9": {"1": [
                    {"id": 9001001, "date": "2026-09-15", "sub_title": "2026-09-15第3-4节",
                     "playback_status": "1"},
                ]}}},
            },
        })

        detail = self.service.get_search_course("52000")

        self.assertEqual(detail["course"], {
            "id": "52000", "name": "线性代数B", "teacher": "张甲", "code": "01008",
            "semester": {"id": "20261", "label": "20261", "current": False},
        })
        self.assertEqual([(item["id"], item["period_label"], item["has_replay"]) for item in detail["lectures"]],
                         [("9001001", "3-4", True)])
        self.assertIn("9001001", self.service._lectures_by_id)

    def test_an_empty_payload_stays_unavailable(self):
        self.service._session.get = Mock(return_value=FakeResponse(
            {"code": 0, "data": {"msg": "请先申请选听后观看"}}, 200,
        ))

        with self.assertRaises(LookReplayUnavailableError):
            self.service.get_video_url("52000", "9001001")

    def test_fallback_media_requires_a_successful_business_response(self):
        self.service._session.get = Mock(side_effect=[
            FakeResponse({"code": 0, "data": {}}, 200),
            FakeResponse({"code": 500, "data": {"content": {"playback": {"url": "https://media.test/x.mp4"}}}}, 200),
        ])

        with self.assertRaises(LookReplayUnavailableError):
            self.service.get_video_url("52000", "9001001")

    @staticmethod
    def media_payload(url):
        return {"code": 0, "data": {"url": url}}

    def test_replay_media_type_combines_path_and_response_type(self):
        # A response type wins over a misleading .mp4 path.
        self.service._get_json = Mock(return_value=self.media_payload("https://look.example.test/replay.mp4"))
        with patch("services.look_service.requests.get",
                   return_value=MediaResponse("application/vnd.apple.mpegurl")):
            resource = self.service.get_replay_resource("52000", "9001001", classify_media=True)
        self.assertEqual((resource.media_type, resource.content_type, resource.probe_failed),
                         ("hls", "application/vnd.apple.mpegurl", False))

        # An unreachable media probe keeps the format implied by the path and is
        # reported as unconfirmed, so the caller can offer a retry.
        self.service._get_json = Mock(return_value=self.media_payload("https://look.example.test/replay.mp4"))
        with patch("services.look_service.requests.get", side_effect=requests.RequestException("offline")):
            resource = self.service.get_replay_resource("52000", "9001001", classify_media=True)
        self.assertEqual((resource.media_type, resource.probe_failed), ("mp4", True))

    def test_media_probe_skips_a_host_look_does_not_serve(self):
        self.service._get_json = Mock(return_value=self.media_payload("https://cdn.example.test/replay.mp4"))

        with patch("services.look_service.requests.get") as probe:
            resource = self.service.get_replay_resource("52000", "9001001", classify_media=True)

        probe.assert_not_called()
        self.assertEqual((resource.media_type, resource.probe_failed), ("mp4", False))

    def test_an_error_response_does_not_decide_the_media_type(self):
        self.service._get_json = Mock(return_value=self.media_payload("https://look.example.test/media/stream"))

        with patch("services.look_service.requests.get",
                   return_value=MediaResponse("text/html", status_code=503)):
            resource = self.service.get_replay_resource("52000", "9001001", classify_media=True)

        self.assertEqual((resource.media_type, resource.content_type, resource.probe_failed),
                         ("unknown", "text/html", True))

    def test_media_probe_stays_on_the_look_origin_and_does_not_follow_redirects(self):
        for url in ("https://media.look.example.test/replay.mp4",
                    "https://look.example.test:8443/replay.mp4"):
            with self.subTest(url=url):
                self.service._get_json = Mock(return_value=self.media_payload(url))
                with patch("services.look_service.requests.get") as probe:
                    resource = self.service.get_replay_resource("52000", "9001001", classify_media=True)
                probe.assert_not_called()
                self.assertEqual((resource.media_type, resource.probe_failed), ("mp4", False))

        self.service._get_json = Mock(return_value=self.media_payload("https://look.example.test/replay.mp4"))
        with patch("services.look_service.requests.get", return_value=MediaResponse("video/mp4")) as probe:
            self.service.get_replay_resource("52000", "9001001", classify_media=True)
        self.assertFalse(probe.call_args.kwargs["allow_redirects"])

    def test_a_suffixless_primary_address_yields_to_the_fallback_media_file(self):
        self.service._get_json = Mock(side_effect=[
            self.media_payload("https://look.example.test/media/stream"),
            {"code": 0, "data": {"content": {"playback": {"url": "https://look.example.test/replay.mp4"}}}},
        ])

        with patch("services.look_service.requests.get", return_value=MediaResponse("video/mp4")) as probe:
            resource = self.service.get_replay_resource("52000", "9001001", classify_media=True)

        # The address that names a media file beats the suffixless guess, so a
        # playable lecture cannot regress into an unsupported format.
        self.assertTrue(resource.url.startswith("https://look.example.test/replay.mp4"))
        self.assertEqual((resource.media_type, resource.probe_failed), ("mp4", False))
        probe.assert_called_once()

    def test_a_suffixless_media_address_is_only_used_by_the_search_replay(self):
        payload = self.media_payload("https://look.example.test/media/stream")
        self.service._get_json = Mock(return_value=payload)

        with patch("services.look_service.requests.get", return_value=MediaResponse("video/mp4")):
            resource = self.service.get_replay_resource("52000", "9001001", classify_media=True)
        self.assertEqual((resource.media_type, resource.content_type), ("mp4", "video/mp4"))

        # The account replay path keeps its contract: no media suffix, no replay.
        self.service._get_json = Mock(return_value=payload)
        with self.assertRaises(LookReplayUnavailableError):
            self.service.get_video_url("52000", "9001001")


class LookGroupSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.snapshots = LookGroupSnapshotService(ttl=60, max_entries=2)
        self.group = {"key": "g1", "name": "线性代数B", "teacher": "张甲", "classes": [{"id": "52000"}]}

    def test_a_stored_group_is_read_back_only_by_its_owner(self):
        token = self.snapshots.store("u1", "a1", [self.group])["g1"]

        loaded = self.snapshots.load(token, "u1", "a1")

        self.assertEqual(loaded["group"]["key"], "g1")
        self.assertFalse(loaded["truncated"])
        with self.assertRaises(GroupSnapshotExpired):
            self.snapshots.load(token, "u2", "a1")
        with self.assertRaises(GroupSnapshotExpired):
            self.snapshots.load(token, "u1", "a2")

    def test_expired_snapshots_are_dropped(self):
        with patch("services.look_group_snapshot_service.time.monotonic", return_value=0.0):
            token = self.snapshots.store("u1", "a1", [self.group])["g1"]

        with patch("services.look_group_snapshot_service.time.monotonic", return_value=61.0):
            with self.assertRaises(GroupSnapshotExpired):
                self.snapshots.load(token, "u1", "a1")

    def test_the_store_keeps_only_recent_searches(self):
        tokens = []
        for index in range(3):
            with patch("services.look_group_snapshot_service.time.monotonic", return_value=float(index)):
                group = dict(self.group, key=f"g{index}")
                tokens.append(self.snapshots.store("u1", "a1", [group])[f"g{index}"])

        with patch("services.look_group_snapshot_service.time.monotonic", return_value=2.0):
            with self.assertRaises(GroupSnapshotExpired):
                self.snapshots.load(tokens[0], "u1", "a1")
            self.assertEqual(self.snapshots.load(tokens[2], "u1", "a1")["group"]["key"], "g2")

    def test_a_whole_search_batch_never_pushes_the_store_past_its_limit(self):
        # A search registers every group of one page at once, so the limit has to
        # be enforced for the batch instead of only before inserting it.
        with patch("services.look_group_snapshot_service.time.monotonic", return_value=1.0):
            first = self.snapshots.store("u1", "a1", [
                dict(self.group, key="old1"), dict(self.group, key="old2"),
            ])
            second = self.snapshots.store("u1", "a1", [
                dict(self.group, key="new1"), dict(self.group, key="new2"),
            ])

            for key, token in second.items():
                self.assertEqual(self.snapshots.load(token, "u1", "a1")["group"]["key"], key)
            for token in first.values():
                with self.assertRaises(GroupSnapshotExpired):
                    self.snapshots.load(token, "u1", "a1")
        self.assertLessEqual(len(self.snapshots._entries), 2)

    def test_a_batch_larger_than_the_limit_is_refused_without_evicting(self):
        token = self.snapshots.store("u1", "a1", [self.group])["g1"]

        with self.assertRaises(ValueError):
            self.snapshots.store("u1", "a1", [dict(self.group, key=f"k{index}") for index in range(3)])

        # Refusing the batch leaves the earlier search's link working.
        self.assertEqual(self.snapshots.load(token, "u1", "a1")["group"]["key"], "g1")
        self.assertEqual(len(self.snapshots._entries), 1)


class LookSearchRouteTests(unittest.TestCase):
    def setUp(self):
        import app as app_module

        self.app = app_module.create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="look-search-route-test")
        # The deployment default is open; refusal cases pin the gate closed so
        # they do not depend on the operator's environment.
        self.app.config["LOOK_SEARCH_PROCESSING_ENABLED"] = False
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="search-user", username="search-user")
        self.account = {"id": "tongji_search_account", "username": "22500001", "is_default": True}
        self.look = Mock()
        self.look.get_search_terms.return_value = []
        self.manager = Mock()
        self.manager.get_active_account.return_value = self.account
        self.manager.get_owned_account.return_value = self.account
        self.manager.call.side_effect = lambda _user, _account, operation: operation(self.look)
        self.manager.get_courses.return_value = []
        patcher = patch("routes.look_routes.get_tongji_account_service", return_value=self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)

        cache_dir = tempfile.TemporaryDirectory()
        self.addCleanup(cache_dir.cleanup)
        self.term_cache = LookCacheService(cache_dir.name, ttl_seconds=900)
        patcher = patch("routes.look_routes.get_look_cache_service", return_value=self.term_cache)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def course_detail(has_replay=True):
        return {
            "course": {"id": "52000", "name": "线性代数B", "teacher": "张甲"},
            "lectures": [{
                "id": "9001001", "title": "2026-09-15第3-4节", "date": "2026-09-15", "period_label": "3-4",
                "has_replay": has_replay, "replay_status": "AVAILABLE" if has_replay else "UNAVAILABLE",
                "is_listed": True,
            }],
        }

    @staticmethod
    def search_payload(truncated=False):
        return {
            "classes": [{"id": "52000", "name": "线性代数B", "teacher": "张甲",
                         "class_name": "01008", "term": "20261",
                         "semester": {"id": "20261", "label": "20261"}}],
            "page": 1, "per_page": 10, "total": 1,
            "title": "线性代数B", "teacher": "", "term": "39", "term_code": "20261", "upstream_total": 1,
            "scanned_pages": 1, "truncated": truncated,
        }

    def search_group_with_snapshot(self, truncated=False):
        group = {
            "key": "g1", "name": "线性代数B", "teacher": "张甲", "class_count": 1,
            "classes": [{"id": "52000", "class_name": "01008", "semester": None}], "semesters": [],
        }
        snapshots = LookGroupSnapshotService()
        token = snapshots.store("search-user", "tongji_search_account", [group], truncated=truncated)["g1"]
        patcher = patch("routes.look_routes.get_look_group_snapshot_service", return_value=snapshots)
        patcher.start()
        self.addCleanup(patcher.stop)
        return {"key": "g1", "snapshot": token}

    def test_search_terms_are_available_before_the_course_search(self):
        self.look.get_search_terms.return_value = [
            {"id": "39", "label": "20261", "code": "20261"},
            {"id": "38", "label": "20252", "code": "20252"},
        ]

        response = self.client.get("/api/look/search/terms")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        data = response.get_json()["data"]
        self.assertEqual([term["code"] for term in data["terms"]], ["20261", "20252"])
        self.assertEqual(data["account_id"], "tongji_search_account")
        self.assertEqual(self.app.test_client().get("/api/look/search/terms").status_code, 401)

    def test_look_page_bootstraps_unexpired_terms_for_the_active_account_only(self):
        terms = [{"id": "39", "label": "20261", "code": "20261"}]
        self.look.get_search_terms.return_value = terms

        def initial_terms():
            markup = self.client.get("/look").get_data(as_text=True)
            return json.loads(re.search(r'id="lookInitialSearchTerms" type="application/json">(.*?)</script>', markup)[1])

        with patch("services.tongji_account_service.get_tongji_account_service", return_value=self.manager), \
             patch("services.look_cache_service.get_look_cache_service", return_value=self.term_cache):
            self.assertIsNone(initial_terms())
            self.assertEqual(self.client.get("/api/look/search/terms").status_code, 200)
            self.assertEqual(initial_terms(), {"account_id": self.account["id"], "terms": terms})
            self.manager.get_active_account.return_value = {**self.account, "id": "another-account"}
            self.assertIsNone(initial_terms())
            self.manager.get_active_account.return_value = self.account
            self.term_cache.ttl_seconds = -1
            self.assertIsNone(initial_terms())
        self.look.get_search_terms.assert_called_once()

    def test_search_returns_individual_classes_and_terms_for_the_active_account(self):
        self.look.search_teaching_classes.return_value = self.search_payload()
        self.look.get_search_terms.return_value = [
            {"id": "39", "label": "20261", "code": "20261"},
        ]

        response = self.client.get("/api/look/search/courses?title=线性代数B&teacher=张甲&term=39&page=1")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        data = response.get_json()["data"]
        self.assertEqual(data["classes"][0]["id"], "52000")
        self.assertEqual(data["classes"][0]["class_name"], "01008")
        self.assertNotIn("groups", data)
        self.assertNotIn("snapshot", data["classes"][0])
        self.assertEqual(data["terms"], [{"id": "39", "label": "20261", "code": "20261"}])
        self.assertEqual(data["account_id"], "tongji_search_account")
        self.assertEqual(self.look.search_teaching_classes.call_args.args, ("线性代数B", "张甲", "39", "1"))
        self.assertEqual(self.look.search_teaching_classes.call_args.kwargs["term_code"], "20261")
        self.assertEqual(self.app.test_client().get("/api/look/search/courses?title=x").status_code, 401)

    def test_search_does_not_store_group_snapshots(self):
        self.look.search_teaching_classes.return_value = self.search_payload()
        self.look.get_search_terms.return_value = [
            {"id": "39", "label": "20261", "code": "20261"},
        ]

        with patch("routes.look_routes.get_look_group_snapshot_service") as snapshots:
            response = self.client.get("/api/look/search/courses?title=线性代数B&term=39")

        self.assertEqual(response.status_code, 200)
        snapshots.assert_not_called()

    def test_search_requires_a_semester_before_reading_the_catalog(self):
        response = self.client.get("/api/look/search/courses?title=线性代数B")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_SEARCH_TERM_REQUIRED")
        self.look.search_teaching_classes.assert_not_called()

    def test_search_rejects_a_semester_the_account_no_longer_offers(self):
        self.look.get_search_terms.return_value = [
            {"id": "40", "label": "20262", "code": "20262"},
        ]

        response = self.client.get("/api/look/search/courses?title=线性代数B&term=39")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_SEARCH_TERM_INVALID")
        self.look.search_teaching_classes.assert_not_called()

    def test_search_reports_a_semester_list_failure(self):
        self.look.get_search_terms.side_effect = LookRequestError("学期列表不可用")

        response = self.client.get("/api/look/search/courses?title=x&term=39")

        self.assertEqual(response.status_code, 502)
        self.look.search_teaching_classes.assert_not_called()

    def test_search_group_reads_the_snapshot_instead_of_searching_again(self):
        group = self.search_group_with_snapshot()
        self.look.read_group_classes.return_value = {
            "group": {"key": "g1", "name": "线性代数B", "teacher": "张甲", "class_count": 1, "semesters": []},
            "classes": [{"id": "52000", "class_name": "01008", "semester": None, "error": "",
                         "lectures": [{"id": "9001001", "has_replay": True}]}],
            "class_total": 1, "offset": 0, "has_more": False,
        }
        self.look.search_teaching_classes.reset_mock()

        response = self.client.get(f"/api/look/search/groups/g1?snapshot={group['snapshot']}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        data = response.get_json()["data"]
        self.assertEqual(data["group"]["key"], "g1")
        self.assertEqual(data["classes"][0]["lectures"][0]["id"], "9001001")
        self.assertEqual(data["account_id"], "tongji_search_account")
        self.assertFalse(data["truncated"])
        self.assertEqual(self.look.read_group_classes.call_args.args[0]["key"], "g1")
        self.assertEqual(self.look.read_group_classes.call_args.args[1], "0")
        # Reading the catalog must not repeat the search behind the link.
        self.look.search_teaching_classes.assert_not_called()

    def test_search_group_passes_the_class_page_offset(self):
        group = self.search_group_with_snapshot(truncated=True)
        self.look.read_group_classes.return_value = {
            "group": {"key": "g1", "name": "线性代数B", "teacher": "张甲", "class_count": 9, "semesters": []},
            "classes": [], "class_total": 9, "offset": 8, "has_more": False,
        }

        response = self.client.get(
            f"/api/look/search/groups/g1?snapshot={group['snapshot']}&offset=8"
        )

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["offset"], 8)
        self.assertTrue(data["truncated"])
        self.assertEqual(self.look.read_group_classes.call_args.args[1], "8")

    def test_search_group_rejects_missing_expired_or_foreign_links(self):
        self.assertEqual(self.client.get("/api/look/search/groups/g1").status_code, 410)
        self.assertEqual(
            self.client.get("/api/look/search/groups/g1?snapshot=unknown-token").status_code, 410)

        group = self.search_group_with_snapshot()
        self.manager.get_active_account.return_value = {
            "id": "another_account", "username": "22500002", "is_default": True,
        }
        response = self.client.get(f"/api/look/search/groups/g1?snapshot={group['snapshot']}")
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_GROUP_EXPIRED")
        self.look.read_group_classes.assert_not_called()

    def test_search_group_rejects_a_snapshot_for_another_group(self):
        group = self.search_group_with_snapshot()

        response = self.client.get(f"/api/look/search/groups/g2?snapshot={group['snapshot']}")

        self.assertEqual(response.status_code, 410)
        self.look.read_group_classes.assert_not_called()

    def test_search_course_reads_live_lectures_without_owning_the_class(self):
        detail = self.course_detail()
        detail["lectures"].append({"id": "hidden", "title": "隐藏课次", "has_replay": True, "is_listed": False})
        self.look.get_search_course.return_value = detail

        response = self.client.get("/api/look/search/courses/52000")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual([item["id"] for item in data["lectures"]], ["9001001"])
        self.assertEqual(data["course"]["name"], "线性代数B")
        self.assertEqual(data["account_id"], "tongji_search_account")
        self.manager.get_courses.assert_not_called()

    def test_searched_class_opens_the_shared_course_page_and_lectures_api(self):
        self.look.get_search_course.return_value = self.course_detail()

        response = self.client.get("/api/look/courses/52000/lectures")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["source"], "search")
        self.assertEqual(data["course"]["name"], "线性代数B")
        self.assertEqual([item["id"] for item in data["lectures"]], ["9001001"])
        self.assertEqual(data["account_id"], "tongji_search_account")
        self.look.get_search_course.assert_called_with("52000")

        page = self.client.get("/look/courses/52000")
        self.assertEqual(page.status_code, 200)
        markup = page.get_data(as_text=True)
        self.assertNotIn('id="lookFollowToggle"', markup)
        self.assertIn('data-replay-enabled="true"', markup)

    def test_searched_class_processing_refuses_when_the_gate_is_closed(self):
        self.assertFalse(self.app.config["LOOK_SEARCH_PROCESSING_ENABLED"])
        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = True

        response = self.client.post("/api/look/courses/52000/lectures/9001001/process")

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_SEARCH_PROCESSING_DISABLED")
        # Processing must not even read the catalog when the gate is closed.
        self.look.get_search_course.assert_not_called()

    def test_searched_class_processing_gate_is_independent_of_replay(self):
        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = False
        self.app.config["LOOK_SEARCH_PROCESSING_ENABLED"] = True
        self.addCleanup(self.app.config.__setitem__, "LOOK_SEARCH_REPLAY_ENABLED", True)
        self.addCleanup(self.app.config.__setitem__, "LOOK_SEARCH_PROCESSING_ENABLED", False)
        self.look.get_search_course.return_value = self.course_detail()
        tasks = Mock()
        tasks.create_or_get_active.return_value = ({"id": "task", "status": "queued"}, True)
        with patch("routes.look_routes.get_processing_task_service", return_value=tasks), \
                patch("routes.look_routes.enqueue_processing_task") as enqueue:
            response = self.client.post("/api/look/courses/52000/lectures/9001001/process")

        self.assertEqual(response.status_code, 202)
        enqueue.assert_called_once_with("task")
        tasks.create_or_get_active.assert_called_once()

    def test_processing_gate_defaults_open(self):
        if os.getenv("LOOK_SEARCH_PROCESSING_ENABLED") is not None:
            self.skipTest("environment overrides the default")
        import app as app_module

        self.assertTrue(app_module.create_app().config["LOOK_SEARCH_PROCESSING_ENABLED"])

    def test_searched_class_processing_refuses_when_the_course_list_is_unreadable(self):
        self.manager.get_courses.side_effect = LookRequestError("课程列表不可用")

        response = self.client.post("/api/look/courses/52000/lectures/9001001/process")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_SEARCH_PROCESSING_UNAVAILABLE")
        self.look.get_search_course.assert_not_called()

    def test_retry_rejects_off_enrollment_processing_while_the_gate_is_closed(self):
        from services.lecture_processing_admission import LectureAdmissionError
        from services.processing_task_service import validate_retry_resources

        task = {
            "owner_user_id": "search-user", "source_type": "look",
            "task_type": "lecture_processing", "operation": "process",
            "source": {"account_id": "tongji_search_account", "course_id": "52000", "lecture_id": "9001001"},
        }

        with patch("utils.config.LOOK_SEARCH_PROCESSING_ENABLED", False), \
             patch("routes.look_routes.LOOK_SEARCH_PROCESSING_ENABLED", False), \
             patch("services.tongji_account_service.get_tongji_account_service", return_value=self.manager):
            with self.assertRaises(LectureAdmissionError) as raised:
                validate_retry_resources(task)

        self.assertEqual(raised.exception.code, "LOOK_SEARCH_PROCESSING_DISABLED")

    def test_worker_rechecks_off_enrollment_processing_before_running(self):
        from services.lecture_processing_admission import LectureAdmissionError, require_processing_access

        self.look.get_search_course.return_value = self.course_detail()

        with patch("utils.config.LOOK_SEARCH_PROCESSING_ENABLED", False), \
             patch("services.tongji_account_service.get_tongji_account_service", return_value=self.manager):
            with self.assertRaises(LectureAdmissionError) as raised:
                require_processing_access(
                    "search-user",
                    {"account_id": "tongji_search_account", "course_id": "52000", "lecture_id": "9001001"},
                )

        self.assertEqual(raised.exception.code, "LOOK_SEARCH_PROCESSING_DISABLED")

    def test_account_scoped_course_page_and_reads_pin_the_note_account(self):
        self.look.get_search_course.return_value = self.course_detail()

        with patch("services.tongji_account_service.get_tongji_account_service", return_value=self.manager):
            page = self.client.get("/look/courses/52000?account=tongji_search_account")
        self.assertEqual(page.status_code, 200)
        markup = page.get_data(as_text=True)
        self.assertIn('data-account-id="tongji_search_account"', markup)
        self.assertIn('data-processing-enabled="false"', markup)

        lectures = self.client.get(
            "/api/look/courses/52000/lectures?account_id=tongji_search_account"
        )
        self.assertEqual(lectures.status_code, 200)
        self.assertEqual(lectures.get_json()["data"]["source"], "search")
        self.assertEqual(lectures.get_json()["data"]["account_id"], "tongji_search_account")

        results = self.client.get(
            "/api/look/courses/52000/lecture-results?account_id=tongji_search_account"
        )
        self.assertEqual(results.status_code, 200)
        self.assertEqual(results.get_json()["data"]["account_id"], "tongji_search_account")

    def test_note_account_page_rejects_an_account_the_user_does_not_own(self):
        from services.tongji_account_service import AccountNotFoundError

        self.manager.get_owned_account.side_effect = AccountNotFoundError("账号不存在")

        response = self.client.get("/look/courses/52000?account=another_account")

        self.assertEqual(response.status_code, 403)

    def test_searched_class_replay_uses_the_shared_account_route(self):
        self.look.get_search_course.return_value = self.course_detail()
        self.look.get_video_url.return_value = "https://media.example.test/replay.mp4"

        response = self.client.get("/api/look/courses/52000/lectures/9001001/replay")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["url"], "https://media.example.test/replay.mp4")
        self.look.get_search_course.assert_called_with("52000")

        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = False
        self.addCleanup(self.app.config.__setitem__, "LOOK_SEARCH_REPLAY_ENABLED", True)
        closed = self.client.get("/api/look/courses/52000/lectures/9001001/replay")
        self.assertEqual(closed.status_code, 409)
        self.assertEqual(closed.get_json()["data"]["code"], "LOOK_SEARCH_REPLAY_DISABLED")

    def test_searched_class_review_reads_the_same_notes_scope(self):
        self.look.get_search_course.return_value = self.course_detail()

        response = self.client.get(
            "/api/look/accounts/tongji_search_account/courses/52000/review-outline"
        )

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["lectures"][0]["lecture_id"], "9001001")
        self.assertEqual(data["lectures"][0]["state"], "missing")
        self.look.get_search_course.assert_called_with("52000")
        with patch("services.tongji_account_service.get_tongji_account_service", return_value=self.manager), \
             patch("services.look_cache_service.get_look_cache_service", return_value=self.term_cache):
            page = self.client.get("/look/courses/52000")
            snapshot = json.loads(re.search(
                r'id="lookInitialSnapshot" type="application/json">(.*?)</script>', page.get_data(as_text=True),
            )[1])
            self.assertEqual(snapshot["review"], {
                "revision": 0, "has_outline": False,
                "lectures": [{"lecture_id": "9001001", "state": "missing", "source_state": None}],
            })
            self.assertIsNone(self.term_cache.get_review_summary("search-user", "other-account", "52000"))

    def test_searched_class_review_worker_can_resolve_its_lectures(self):
        from routes.look_routes import current_look_course_lectures

        self.look.get_search_course.return_value = self.course_detail()

        with patch("services.tongji_account_service.get_tongji_account_service", return_value=self.manager):
            course, lectures = current_look_course_lectures(
                self.manager, "search-user", "tongji_search_account", "52000"
            )

        self.assertEqual(course["name"], "线性代数B")
        self.assertEqual([lecture["id"] for lecture in lectures], ["9001001"])

    def test_follow_routes_resolve_metadata_and_remove_only_the_follow(self):
        self.look.get_search_course.return_value = self.course_detail()

        followed = self.client.post("/api/look/follows", json={"course_id": "52000"})
        self.assertEqual(followed.status_code, 200)
        self.assertEqual(followed.get_json()["data"]["course"]["course_name"], "线性代数B")

        listed = self.client.get("/api/look/follows").get_json()["data"]["courses"]
        self.assertEqual([item["course_id"] for item in listed], ["52000"])

        removed = self.client.delete("/api/look/follows/52000")
        self.assertEqual(removed.status_code, 200)
        self.assertTrue(removed.get_json()["data"]["removed"])
        self.assertEqual(self.client.get("/api/look/follows").get_json()["data"]["courses"], [])

    def test_follow_rejects_an_invalid_course_id(self):
        response = self.client.post("/api/look/follows", json={"course_id": "../bad"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_INVALID_DATA")

    def test_follow_rejects_a_non_object_json_body(self):
        response = self.client.post("/api/look/follows", json=["52000"])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_INVALID_DATA")

    def test_search_replay_can_still_be_closed_by_configuration(self):
        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = False
        self.addCleanup(self.app.config.pop, "LOOK_SEARCH_REPLAY_ENABLED", True)

        response = self.client.get("/api/look/search/courses/52000/lectures/9001001/replay")

        self.assertEqual(response.status_code, 409)
        body = response.get_json()
        self.assertEqual(body["data"]["code"], "LOOK_SEARCH_REPLAY_DISABLED")
        self.assertIn("livingroom?course_id=52000", body["data"]["official_url"])
        # Closed means closed: no catalog read and no media resolution.
        self.look.get_search_course.assert_not_called()
        self.look.get_replay_resource.assert_not_called()

    def test_search_replay_returns_the_resolved_https_mp4(self):
        from services.look_service import ReplayResource

        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = True
        self.look.get_search_course.return_value = self.course_detail()
        self.look.get_replay_resource.return_value = ReplayResource(
            url="https://media.example.test/replay.mp4?token=one", headers={}, cookies={},
            media_type="mp4", content_type="video/mp4",
        )

        response = self.client.get("/api/look/search/courses/52000/lectures/9001001/replay")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.get_json()["data"], {
            "url": "https://media.example.test/replay.mp4?token=one",
            "media_type": "mp4", "content_type": "video/mp4",
            "course_name": "线性代数B", "lecture_title": "2026-09-15第3-4节",
        })
        self.assertEqual(self.look.get_replay_resource.call_args.kwargs, {"classify_media": True})

    def test_search_replay_pins_the_account_from_the_player_page(self):
        from services.look_service import ReplayResource

        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = True
        self.look.get_search_course.return_value = self.course_detail()
        self.look.get_replay_resource.return_value = ReplayResource(
            url="https://media.example.test/replay.mp4?token=one", headers={}, cookies={},
            media_type="mp4", content_type="video/mp4",
        )
        accounts = []

        def call(user_id, account_id, operation):
            accounts.append(account_id)
            return operation(self.look)

        self.manager.call.side_effect = call

        response = self.client.get(
            "/api/look/search/courses/52000/lectures/9001001/replay"
            "?account=tongji_search_account"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(accounts, ["tongji_search_account", "tongji_search_account"])
        self.manager.get_owned_account.assert_called_with("search-user", "tongji_search_account")

    def test_search_replay_rejects_an_unowned_pinned_account(self):
        from services.tongji_account_service import AccountNotFoundError

        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = True
        self.manager.get_owned_account.side_effect = AccountNotFoundError("账号不存在")

        response = self.client.get(
            "/api/look/search/courses/52000/lectures/9001001/replay?account=another_account"
        )

        self.assertEqual(response.status_code, 404)
        self.look.get_search_course.assert_not_called()

    def test_search_replay_reports_an_unconfirmed_media_probe_as_retryable(self):
        from services.look_service import ReplayResource

        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = True
        self.look.get_search_course.return_value = self.course_detail()
        self.look.get_replay_resource.return_value = ReplayResource(
            url="https://media.example.test/replay", headers={}, cookies={},
            media_type="unknown", probe_failed=True,
        )

        response = self.client.get("/api/look/search/courses/52000/lectures/9001001/replay")

        # A probe that never reached the media server must not become a permanent
        # "unsupported format" answer, so the failure stays retryable.
        self.assertEqual(response.status_code, 409)
        payload = response.get_json()
        self.assertEqual(payload["data"]["code"], "LOOK_REPLAY_UNAVAILABLE")
        self.assertIn("重试", payload["message"])

    def test_search_replay_reports_unavailable_media_without_ownership_inference(self):
        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = True
        self.look.get_search_course.return_value = self.course_detail()
        self.look.get_replay_resource.side_effect = LookReplayUnavailableError("没有可用回放")

        with patch("routes.look_routes.cached_or_remote_courses") as courses:
            response = self.client.get("/api/look/search/courses/52000/lectures/9001001/replay")

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_REPLAY_UNAVAILABLE")
        courses.assert_not_called()

    def test_media_url_rejects_control_characters(self):
        from routes.look_routes import safe_https_media_url

        for url in ("https://media.test/a.mp4\x00", "https://media.test/a.mp4\x7f",
                    "https://media.test/a.mp4\x85"):
            with self.subTest(url=url):
                self.assertFalse(safe_https_media_url(url))
        self.assertTrue(safe_https_media_url("https://media.test/a.mp4"))

    def test_search_replay_rejects_unknown_or_unplayable_lectures(self):
        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = True
        self.look.get_search_course.return_value = self.course_detail(has_replay=False)

        self.assertEqual(self.client.get("/api/look/search/courses/52000/lectures/missing/replay").status_code, 404)
        response = self.client.get("/api/look/search/courses/52000/lectures/9001001/replay")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_REPLAY_UNAVAILABLE")
        self.look.get_replay_resource.assert_not_called()

    def test_search_pages_use_the_shared_layout_without_membership_controls(self):
        course_page = self.client.get("/look/search/courses/52000").get_data(as_text=True)
        self.assertIn('data-look-source="search"', course_page)
        self.assertIn("← 返回课程搜索", course_page)
        self.assertIn('class="look-review-controls" hidden', course_page)

        replay_page = self.client.get("/look/search/courses/52000/lectures/9001001/replay").get_data(as_text=True)
        self.assertIn('data-replay-url="/api/look/search/courses/52000/lectures/9001001/replay"', replay_page)
        self.assertNotIn("lookReplayCaptions", replay_page)
        self.assertNotIn("lookReplayNotices", replay_page)
        self.assertNotIn("lookReplaySlideStage", replay_page)
        self.assertIn('id="lookReplayOfficial"', replay_page)
        self.assertIn("livingroom?course_id=52000", replay_page)


    def test_search_course_page_reflects_the_replay_gate(self):
        opened = self.client.get("/look/search/courses/52000").get_data(as_text=True)
        self.assertIn('data-look-source="search"', opened)
        self.assertIn('data-replay-enabled="true"', opened)

        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = False
        self.addCleanup(self.app.config.__setitem__, "LOOK_SEARCH_REPLAY_ENABLED", True)
        closed = self.client.get("/look/search/courses/52000").get_data(as_text=True)
        self.assertIn('data-look-source="search"', closed)
        self.assertIn('data-replay-enabled="false"', closed)

        # 我的课程 keeps its own entry point; the search gate never applies there.
        membership = self.client.get("/look/courses/52000").get_data(as_text=True)
        self.assertIn('data-look-source=""', membership)

    def test_search_group_page_carries_the_filters_for_its_catalog(self):
        markup = self.client.get(
            "/look/search/groups/g1?title=线性代数B&teacher=张甲&term=20261&snapshot=token-1&page=2"
        ).get_data(as_text=True)

        self.assertIn('data-group-key="g1"', markup)
        self.assertIn('data-title="线性代数B"', markup)
        self.assertIn('data-teacher="张甲"', markup)
        self.assertIn('data-term="20261"', markup)
        self.assertIn('data-snapshot="token-1"', markup)
        self.assertIn('data-search-page="2"', markup)
        # Search replay is open by default now that Look's own permission check
        # runs before media resolution.
        self.assertIn('data-replay-enabled="true"', markup)
        self.assertIn("look_search_group.js", markup)
        self.assertIn("look_lecture_presentation.js", markup)
        self.assertIn('id="lookGroupMore"', markup)
        # Returning to the search restores the submitted filters and page.
        back = urlsplit(html.unescape(
            re.search(r'class="button look-course-back" href="([^"]+)"', markup).group(1)))
        self.assertEqual(back.path, "/look")
        self.assertEqual(parse_qs(back.query),
                         {"title": ["线性代数B"], "teacher": ["张甲"], "term": ["20261"], "page": ["2"]})
        self.assertNotIn("lookReviewGenerate", markup)

    def test_search_group_page_offers_replays_only_when_the_gate_is_open(self):
        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = False
        self.addCleanup(self.app.config.__setitem__, "LOOK_SEARCH_REPLAY_ENABLED", True)

        closed = self.client.get("/look/search/groups/g1?title=线性代数B").get_data(as_text=True)
        self.assertIn('data-replay-enabled="false"', closed)

        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = True
        opened = self.client.get("/look/search/groups/g1?title=线性代数B").get_data(as_text=True)
        self.assertIn('data-replay-enabled="true"', opened)

    def test_search_group_page_omits_empty_filter_parameters(self):
        markup = self.client.get("/look/search/groups/g1?title=线性代数B").get_data(as_text=True)

        back = urlsplit(html.unescape(
            re.search(r'class="button look-course-back" href="([^"]+)"', markup).group(1)))
        self.assertEqual(back.query, "title=%E7%BA%BF%E6%80%A7%E4%BB%A3%E6%95%B0B")

    def test_search_replay_page_returns_to_the_course_group(self):
        markup = self.client.get(
            "/look/search/courses/52000/lectures/9001001/replay"
            "?group=g1&title=线性代数B&teacher=张甲&term=20261&snapshot=token-1&page=2"
        ).get_data(as_text=True)

        self.assertIn('href="/look/search/groups/g1?', markup)
        self.assertIn("title=", markup)
        back = urlsplit(html.unescape(
            re.search(r'<a href="(/look/search/groups/g1\?[^"]+)">← 返回课程课次</a>', markup).group(1)))
        self.assertEqual(parse_qs(back.query), {
            "title": ["线性代数B"], "teacher": ["张甲"], "term": ["20261"],
            "snapshot": ["token-1"], "page": ["2"],
        })

        without_group = self.client.get(
            "/look/search/courses/52000/lectures/9001001/replay"
        ).get_data(as_text=True)
        self.assertIn('href="/look/courses/52000"', without_group)

        pinned = self.client.get(
            "/look/search/courses/52000/lectures/9001001/replay?account=tongji_search_account"
        ).get_data(as_text=True)
        self.assertIn('href="/look/courses/52000?account=tongji_search_account"', pinned)
        self.assertIn(
            'data-replay-url="/api/look/search/courses/52000/lectures/9001001/replay?account=tongji_search_account"',
            pinned,
        )


if __name__ == "__main__":
    unittest.main()
