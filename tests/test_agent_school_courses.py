"""Voice Agent school catalog discovery: tools, context, routing and turns.

The catalog tools reuse the same Look session as the page, so these tests use
synthetic accounts and a fake Look service; no network or real session runs.
"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, g, session

from services.agent_conversation_service import ConversationStore
from services.agent_course_discovery import (CourseDiscoveryError, context_from_history, context_from_result,
                                             exact_follow_result, follow_answer, follow_intent,
                                             next_context, note_delivery_line, note_query_scope,
                                             page_position,
                                             page_request, pagination_intent,
                                             present_course_candidates, pure_follow_question,
                                             pure_selection_request, references_current_class,
                                             selected_course, unverified_follow_answer, with_focus)
from services.agent_course_discovery import _drop_orphan_brackets, _starts_earlier
from services.tongji_account_service import AccountNotFoundError
from services.voice_agent_service import (AgentError, _PROPOSAL_TOOLS, TOOLS, _execute, _read_tool_groups,
                                          _validate, run_voice_agent)
from tests.test_voice_agent import FakeClient, reply, tool


TERMS = [{"id": "40", "label": "20261", "code": "20261"},
         {"id": "39", "label": "20252", "code": "20252"}]


def class_item(course_id, name, teacher, term_id="40", label="20261"):
    return {"id": course_id, "name": name, "teacher": teacher, "class_name": "",
            "semester": {"id": term_id, "label": label, "current": False}}


class CatalogLook:
    def __init__(self, terms, classes, truncated=False):
        self.terms, self.classes, self.truncated = list(terms), list(classes), truncated
        self.total_override = None
        self.searches = []
        self.search_course_calls = []

    def get_search_course(self, course_id, timeout=None):
        """A catalog-only teaching class, readable without a membership list."""
        self.search_course_calls.append(str(course_id))
        return {"course": {"id": str(course_id), "name": "软件工程"},
                "lectures": [{"id": "L1", "title": "第 1 次课", "is_listed": True}]}

    def get_search_terms(self):
        return list(self.terms)

    def search_teaching_classes(self, title="", teacher="", term="", page=1, per_page=10, term_code=""):
        self.searches.append({"title": title, "teacher": teacher, "term": term,
                              "page": page, "per_page": per_page, "term_code": term_code})
        rows = [item for item in self.classes
                if item["semester"]["id"] == term and title in item["name"]
                and (not teacher or teacher in item["teacher"])]
        total = len(rows) if self.total_override is None else self.total_override
        start = (page - 1) * per_page
        return {"classes": rows[start:start + per_page], "page": page, "per_page": per_page,
                "total": total, "title": title, "teacher": teacher, "term": term,
                "term_code": term_code, "upstream_total": total, "scanned_pages": 1,
                "truncated": self.truncated}


class CatalogAccounts:
    def __init__(self, look, courses=None):
        self.look = look
        self.courses = courses if courses is not None else [
            {"id": "linear", "name": "线性代数", "teacher": "教师甲", "semester": "2026秋"}]

    def get_active_account(self, user):
        self.get_owned_account(user, "owned")
        return {"id": "owned"}

    def get_owned_account(self, user, account):
        if user != "alice" or account != "owned":
            raise AccountNotFoundError()
        return {"id": account}

    def get_courses(self, user, account):
        self.get_owned_account(user, account)
        return self.courses

    def call(self, user, account, operation):
        self.get_owned_account(user, account)
        return operation(self.look)


def catalog_classes():
    rows = [class_item("79699", "线性代数", "张甲"), class_item("79698", "线性代数", "张甲"),
            class_item("79697", "线性代数", "李明"),
            class_item("79182", "线性代数", "张甲", term_id="39", label="20252")]
    rows += [class_item(f"70{i:03d}", "高等数学", "王芳") for i in range(12)]
    return rows



class SchoolCourseToolTests(unittest.TestCase):
    def setUp(self):
        self.look = CatalogLook(TERMS, catalog_classes())
        self.accounts = CatalogAccounts(self.look)
        for item in (
            patch("services.voice_agent_service.get_tongji_account_service", return_value=self.accounts),
            patch("services.voice_agent_service._agent_diag"),
        ):
            item.start()
            self.addCleanup(item.stop)

    def execute(self, name, args, user="alice"):
        return _execute(name, args, user)

    def test_validation_accepts_chinese_conditions_and_requires_a_title(self):
        args = _validate("search_school_courses", {"title": "线性代数", "teacher": "张甲", "term": "40",
                                                   "page": 2, "enrollment": "not_enrolled"})
        self.assertEqual(args["teacher"], "张甲")
        with self.assertRaises(AgentError) as ctx:
            _validate("search_school_courses", {"title": "！！"})
        self.assertEqual(ctx.exception.code, "SCHOOL_COURSE_TITLE_REQUIRED")
        with self.assertRaises(AgentError):
            _validate("search_school_courses", {"title": "线性代数", "enrollment": "some"})

    def test_terms_list_defaults_to_latest_available(self):
        result = self.execute("list_course_terms", {})
        self.assertEqual([item["id"] for item in result["terms"]], ["40", "39"])
        self.assertEqual(result["default_term"], {"id": "40", "label": "20261", "code": "20261"})
        self.assertEqual(result["account_id"], "owned")

    def test_school_search_uses_latest_term_when_omitted(self):
        result = self.execute("search_school_courses", {"title": "线性代数"})
        self.assertTrue(result["term_defaulted"])
        self.assertEqual(result["term"]["id"], "40")
        self.assertEqual(result["source"], "look_catalog")
        self.assertEqual([row["id"] for row in result["courses"]], ["79699", "79698", "79697"])
        self.assertEqual(self.look.searches[-1]["term_code"], "20261")
        self.assertFalse(result["truncated"])
        self.assertFalse(result["has_more"])

    def test_explicit_term_accepts_id_or_code_and_rejects_unknown(self):
        by_code = self.execute("search_school_courses", {"title": "线性代数", "term": "20252"})
        self.assertFalse(by_code["term_defaulted"])
        self.assertEqual(by_code["term"]["id"], "39")
        self.assertEqual([row["id"] for row in by_code["courses"]], ["79182"])
        with self.assertRaises(AgentError) as ctx:
            self.execute("search_school_courses", {"title": "线性代数", "term": "1999"})
        self.assertEqual(ctx.exception.code, "LOOK_SEARCH_TERM_INVALID")

    def test_explicit_semester_in_text_overrides_the_model_choice(self):
        with patch("services.voice_agent_service._agent_instruction", return_value="查2026年春季的线性代数"):
            result = self.execute("search_school_courses", {"title": "线性代数"})
        self.assertEqual(result["term"]["id"], "39")
        with patch("services.voice_agent_service._agent_instruction", return_value="查2026年春季的线性代数"):
            with self.assertRaises(AgentError) as ctx:
                self.execute("search_school_courses", {"title": "线性代数", "term": "40"})
        self.assertEqual(ctx.exception.code, "LOOK_SEARCH_TERM_INVALID")
        with patch("services.voice_agent_service._agent_instruction", return_value="查上学期的线性代数"):
            with self.assertRaises(AgentError) as ctx:
                self.execute("search_school_courses", {"title": "线性代数"})

    def test_same_teacher_classes_stay_separate_and_teacher_filters(self):
        result = self.execute("search_school_courses", {"title": "线性代数", "teacher": "张甲"})
        self.assertEqual([row["id"] for row in result["courses"]], ["79699", "79698"])
        self.assertEqual(result["teacher"], "张甲")

    def test_paging_reports_more_without_claiming_completeness(self):
        first = self.execute("search_school_courses", {"title": "高等数学", "page": 1})
        self.assertEqual(len(first["courses"]), 10)
        self.assertEqual(first["matched_total"], 12)
        self.assertTrue(first["has_more"])
        second = self.execute("search_school_courses", {"title": "高等数学", "page": 2})
        self.assertEqual(len(second["courses"]), 2)
        self.assertFalse(second["has_more"])

    def test_upstream_truncation_is_reported(self):
        self.look.truncated = True
        result = self.execute("search_school_courses", {"title": "线性代数"})
        self.assertTrue(result["truncated"])

    def test_not_enrolled_excludes_selected_classes(self):
        self.accounts.courses = [{"id": "79699", "name": "线性代数", "teacher": "张甲", "semester": "2026秋"}]
        result = self.execute("search_school_courses", {"title": "线性代数", "enrollment": "not_enrolled"})
        self.assertEqual([row["id"] for row in result["courses"]], ["79698", "79697"])
        self.assertEqual(result["matched_total"], 2)
        self.assertFalse(result["filtered_incomplete"])

    def test_not_enrolled_reports_an_incomplete_scan(self):
        self.look.total_override = 900
        result = self.execute("search_school_courses", {"title": "线性代数", "enrollment": "not_enrolled"})
        self.assertTrue(result["filtered_incomplete"])

    def test_not_enrolled_is_enforced_from_the_request_text(self):
        self.accounts.courses = [{"id": "79699", "name": "线性代数", "teacher": "张甲", "semester": "2026秋"}]
        with patch("services.voice_agent_service._agent_instruction",
                   return_value="全校有哪些我没选的线性代数教学班"):
            result = self.execute("search_school_courses", {"title": "线性代数", "enrollment": "all"})
        self.assertEqual(result["enrollment"], "not_enrolled")
        self.assertEqual([row["id"] for row in result["courses"]], ["79698", "79697"])
        self.assertEqual(len(self.look.searches), 1)

    def test_followed_course_id_exact_check(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": "79699",
                    "course_name": "线性代数", "teacher": "张甲", "code": "", "semester": {},
                    "created_at": "2026-12-01T00:00:00"}]
        with patch("services.look_follow_service.list_follows", return_value=records):
            hit = self.execute("list_followed_courses", {"course_id": "79699"})
            miss = self.execute("list_followed_courses", {"course_id": "12345"})
        self.assertTrue(hit["followed"])
        self.assertEqual(hit["courses"][0]["id"], "79699")
        self.assertFalse(miss["followed"])
        self.assertEqual(miss["courses"], [])

    def test_current_term_requires_clarification(self):
        with patch("services.voice_agent_service._agent_instruction", return_value="这学期的线性代数"):
            with self.assertRaises(AgentError) as ctx:
                self.execute("search_school_courses", {"title": "线性代数"})
        self.assertEqual(ctx.exception.code, "LOOK_SEARCH_TERM_AMBIGUOUS")
        # The ambiguity is decided before any upstream teaching-class read.
        self.assertEqual(self.look.searches, [])

    def test_catalog_class_is_read_through_the_shared_resolver(self):
        # A class visible only through Look's catalog stays readable: VoiceAgent
        # reuses the application resolver instead of adding its own gate.
        accounts = CatalogAccounts(self.look, courses=[])
        with patch("services.voice_agent_service.get_tongji_account_service",
                   return_value=accounts):
            result = self.execute("list_lectures", {"course_id": "97307"})
        self.assertEqual([item["id"] for item in result["lectures"]], ["L1"])
        self.assertEqual(self.look.search_course_calls, ["97307"])

    def test_current_term_ignores_a_model_chosen_term(self):
        # A model may still propose a concrete term id for "这学期"; the server
        # must keep refusing rather than searching the term it was handed.
        with patch("services.voice_agent_service._agent_instruction", return_value="这学期的线性代数"):
            with self.assertRaises(AgentError) as ctx:
                self.execute("search_school_courses", {"title": "线性代数", "term": "40"})
        self.assertEqual(ctx.exception.code, "LOOK_SEARCH_TERM_AMBIGUOUS")
        self.assertEqual(self.look.searches, [])

    def test_current_term_is_refused_for_my_courses_too(self):
        # "这学期" cannot pick a Look term for the personal list either.
        with patch("services.voice_agent_service._agent_instruction", return_value="这学期的线性代数"):
            with self.assertRaises(AgentError) as ctx:
                self.execute("search_courses", {"query": "线性代数"})
        self.assertEqual(ctx.exception.code, "LOOK_SEARCH_TERM_AMBIGUOUS")

    def test_followed_page_size_matches_the_display(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": f"9{index:04d}",
                    "course_name": "线性代数", "teacher": "张甲", "code": "", "semester": {},
                    "created_at": f"2026-12-01T00:00:{index:02d}"} for index in range(35)]
        with patch("services.look_follow_service.list_follows", return_value=records):
            first = self.execute("list_followed_courses", {})
            second = self.execute("list_followed_courses", {"offset": 10})
        self.assertEqual(len(first["courses"]), 10)
        self.assertEqual(first["next_offset"], 10)
        self.assertEqual(second["courses"][0]["id"], "90010")

    def test_missing_terms_fails_instead_of_widening_scope(self):
        accounts = CatalogAccounts(CatalogLook([], catalog_classes()))
        with patch("services.voice_agent_service.get_tongji_account_service", return_value=accounts):
            with self.assertRaises(AgentError) as ctx:
                self.execute("list_course_terms", {})
            self.assertEqual(ctx.exception.code, "LOOK_SEARCH_TERM_REQUIRED")
            with self.assertRaises(AgentError) as ctx:
                self.execute("search_school_courses", {"title": "线性代数"})
            self.assertEqual(ctx.exception.code, "LOOK_SEARCH_TERM_REQUIRED")

    def test_followed_courses_are_read_only_and_account_scoped(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": "79699",
                    "course_name": "线性代数", "teacher": "张甲", "code": "",
                    "semester": {"id": "40", "label": "20261"}, "created_at": "2026-12-01T00:00:00"}]
        with patch("services.look_follow_service.list_follows", return_value=records) as follows:
            result = self.execute("list_followed_courses", {"query": "张"})
        follows.assert_called_once_with("alice", "owned")
        self.assertEqual(result["source"], "follows")
        self.assertEqual([row["id"] for row in result["courses"]], ["79699"])
        self.assertEqual(result["courses"][0]["semester"], "20261")

    def test_followed_courses_separate_empty_list_from_no_match(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": "79699",
                    "course_name": "线性代数", "teacher": "张甲", "code": "", "semester": {},
                    "created_at": "2026-12-01T00:00:00"}]
        with patch("services.look_follow_service.list_follows", return_value=records):
            result = self.execute("list_followed_courses", {"query": "高等数学"})
        self.assertEqual(result["courses"], [])
        self.assertEqual(result["matched_total"], 0)
        self.assertEqual(result["followed_total"], 1)
        with patch("services.look_follow_service.list_follows", return_value=[]):
            empty = self.execute("list_followed_courses", {})
        self.assertEqual(empty["followed_total"], 0)

    def test_personal_course_search_keeps_its_own_scope(self):
        result = self.execute("search_courses", {"query": "线性"})
        self.assertEqual([row["id"] for row in result["courses"]], ["linear"])
        self.assertEqual(result["source"], "live_look")

    def test_all_course_sources_share_one_row_shape(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": "79699",
                    "course_name": "线性代数", "teacher": "张甲", "code": "", "semester": {},
                    "created_at": "2026-12-01T00:00:00"}]
        with patch("services.look_follow_service.list_follows", return_value=records):
            followed = self.execute("list_followed_courses", {})["courses"][0]
        school = self.execute("search_school_courses", {"title": "线性代数"})["courses"][0]
        personal = self.execute("search_courses", {"query": "线性"})["courses"][0]
        for row in (followed, school, personal):
            self.assertTrue({"id", "name", "teacher"} <= set(row))
            self.assertNotIn("course_id", row)

    def test_new_tools_are_read_only(self):
        names = {tool["function"]["name"] for tool in TOOLS}
        self.assertTrue({"list_course_terms", "search_school_courses", "list_followed_courses"} <= names)
        self.assertFalse({"list_course_terms", "search_school_courses", "list_followed_courses"}
                         & _PROPOSAL_TOOLS)


class CourseContextTests(unittest.TestCase):
    def context(self):
        return {"account_id": "owned", "source": "look_catalog", "term": {"id": "40", "label": "20261"},
                "title": "线性代数", "teacher": "", "page": 1, "has_more": False, "truncated": False,
                "courses": [{"id": "79699", "name": "线性代数", "teacher": "张甲", "class_name": "", "semester": "20261"},
                            {"id": "79698", "name": "线性代数", "teacher": "李明", "class_name": "", "semester": "20261"}],
                "focus": None}

    def test_ordinal_teacher_and_id_selection(self):
        context = self.context()
        self.assertEqual(selected_course("第二个", context)["course_id"], "79698")
        self.assertEqual(selected_course("第一个", context)["course_id"], "79699")
        self.assertEqual(selected_course("张老师的", context)["course_id"], "79699")
        self.assertEqual(selected_course("79698", context)["course_id"], "79698")

    def test_ordinal_out_of_range_is_refused(self):
        with self.assertRaises(CourseDiscoveryError) as ctx:
            selected_course("第五个", self.context())
        self.assertEqual(ctx.exception.code, "COURSE_SELECTION_RANGE")

    def test_personal_list_keeps_model_driven_selection(self):
        context = {**self.context(), "source": "live_look"}
        self.assertIsNone(selected_course("第二个", context))

    def test_teacher_unique_requires_a_complete_page(self):
        self.assertIsNone(selected_course("张老师的", {**self.context(), "has_more": True}))

    def test_selection_rejects_negation_and_other_resources(self):
        context = self.context()
        self.assertIsNone(selected_course("不要第二个", context))
        self.assertIsNone(selected_course("第二个笔记", context))
        self.assertIsNone(selected_course("第二个任务", context))

    def test_multiple_ordinals_are_ambiguous(self):
        with self.assertRaises(CourseDiscoveryError) as ctx:
            selected_course("第一个和第二个", self.context())
        self.assertEqual(ctx.exception.code, "COURSE_SELECTION_AMBIGUOUS")

    def test_unparsable_ordinal_is_refused_not_crashed(self):
        with self.assertRaises(CourseDiscoveryError) as ctx:
            selected_course("第十百个", self.context())
        self.assertEqual(ctx.exception.code, "COURSE_SELECTION_AMBIGUOUS")

    def test_teacher_prefix_is_stripped(self):
        self.assertEqual(selected_course("只看张老师的", self.context())["course_id"], "79699")

    def test_focus_survives_only_while_the_class_is_listed(self):
        context = self.context()
        focus = selected_course("第二个", context)
        self.assertEqual(with_focus(context, focus)["focus"]["course_id"], "79698")
        smaller = {**context, "courses": context["courses"][:1]}
        self.assertIsNone(with_focus(smaller, focus)["focus"])

    def test_context_rebuilds_from_tool_results_and_resets_on_other_resources(self):
        school = {"ok": True, "source": "look_catalog", "account_id": "owned",
                  "term": {"id": "40", "label": "20261"}, "title": "线性代数", "page": 1,
                  "has_more": False, "truncated": False,
                  "courses": [{"id": "79699", "name": "线性代数", "teacher": "张甲"}]}
        history = [
            {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "search_school_courses"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": json.dumps(school, ensure_ascii=False)},
        ]
        rebuilt = context_from_history(history)
        self.assertEqual([row["id"] for row in rebuilt["courses"]], ["79699"])
        history += [
            {"role": "assistant", "tool_calls": [{"id": "c2", "function": {"name": "search_notes"}}]},
            {"role": "tool", "tool_call_id": "c2", "content": json.dumps({"ok": True, "notes": []})},
        ]
        self.assertIsNone(context_from_history(history))

    def test_context_from_result_requires_a_successful_course_read(self):
        self.assertIsNone(context_from_result({"ok": False, "courses": []}))
        self.assertIsNone(context_from_result({"ok": True, "source": "look_catalog", "courses": "x"}))


class CoursePagingTests(unittest.TestCase):
    def catalog(self, **overrides):
        context = {"account_id": "owned", "source": "look_catalog",
                   "term": {"id": "40", "label": "20261"}, "title": "线性代数", "teacher": "张甲",
                   "enrollment": "not_enrolled", "page": 1, "offset": 0, "next_offset": None,
                   "has_more": True, "truncated": False, "courses": [], "focus": None}
        return {**context, **overrides}

    def follows(self, **overrides):
        context = {"account_id": "owned", "source": "follows", "term": None, "title": "", "query": "张",
                   "teacher": "", "enrollment": "follows", "page": 1, "offset": 0, "limit": 15,
                   "next_offset": 10, "has_more": True, "truncated": False, "courses": [], "focus": None}
        return {**context, **overrides}

    def test_only_a_bare_page_request_continues_the_list(self):
        for text in ("下一页", "帮我看看下一页", "上一页", "再看一页", "继续查看"):
            self.assertTrue(pagination_intent(text), text)
        for text in ("接下来帮我查一下高等数学", "继续查看其他老师开的课程", "不要翻页了",
                     "下一页之前，先帮我查一下另一门课", "线性代数有哪些教学班"):
            self.assertFalse(pagination_intent(text), text)

    def test_catalog_page_keeps_the_verified_conditions(self):
        plan = page_request(self.catalog(), "下一页")
        self.assertEqual(plan["tool"], "search_school_courses")
        self.assertEqual(plan["args"], {"title": "线性代数", "teacher": "张甲", "term": "40",
                                        "page": 2, "enrollment": "not_enrolled"})

    def test_catalog_page_boundaries_are_refusals(self):
        self.assertIn("第一页", page_request(self.catalog(), "上一页")["refusal"])
        self.assertIn("最后一页", page_request(self.catalog(page=3, has_more=False), "下一页")["refusal"])
        self.assertIn("不完整", page_request(self.catalog(page=3, has_more=False, truncated=True),
                                            "下一页")["refusal"])

    def test_catalog_page_refuses_without_verified_conditions(self):
        self.assertIn("重新搜索", page_request(self.catalog(title=""), "下一页")["refusal"])
        self.assertIn("重新搜索", page_request(self.catalog(term=None), "下一页")["refusal"])

    def test_follows_page_keeps_query_and_limit(self):
        plan = page_request(self.follows(), "下一页")
        self.assertEqual(plan["tool"], "list_followed_courses")
        self.assertEqual(plan["args"], {"offset": 10, "query": "张", "limit": 15})

    def test_follows_page_does_not_add_a_filter_or_cross_the_limit(self):
        self.assertEqual(page_request(self.follows(query="", limit=None), "下一页")["args"], {"offset": 10})
        self.assertEqual(page_request(self.follows(offset=10, next_offset=None, has_more=False),
                                      "上一页")["args"], {"offset": 0, "query": "张", "limit": 15})

    def test_follows_page_boundaries_are_refusals(self):
        self.assertIn("第一页", page_request(self.follows(offset=0), "上一页")["refusal"])
        self.assertIn("最后一页", page_request(self.follows(next_offset=None), "下一页")["refusal"])

    def test_personal_list_and_plain_questions_keep_model_paging(self):
        self.assertIsNone(page_request({**self.catalog(), "source": "live_look"}, "下一页"))
        self.assertIsNone(page_request(None, "下一页"))
        self.assertIsNone(page_request(self.catalog(), "线性代数有哪些教学班"))

    def test_pure_selection_requires_nothing_else(self):
        focus = {"course_id": "79698", "name": "线性代数", "teacher": "李明"}
        self.assertTrue(pure_selection_request("第二个", focus))
        self.assertTrue(pure_selection_request("就选第二个吧", focus))
        self.assertTrue(pure_selection_request("请帮我选择第二个。", focus))
        self.assertTrue(pure_selection_request("选择李明老师的", focus))
        self.assertFalse(pure_selection_request("第二个，顺便介绍一下这门课", focus))
        self.assertFalse(pure_selection_request("第二个，这门课难不难", focus))

    def test_pure_follow_question_requires_nothing_else(self):
        self.assertTrue(pure_follow_question("我关注过它吗？"))
        self.assertTrue(pure_follow_question("这个教学班关注了吗"))
        self.assertFalse(pure_follow_question("我关注过它吗？顺便告诉我任课教师是谁"))
        self.assertFalse(pure_follow_question("关注和选课有什么区别"))

    def test_a_bare_continue_is_not_a_page_request(self):
        self.assertFalse(pagination_intent("继续"))
        self.assertFalse(pagination_intent("继续讲解向量空间"))
        self.assertTrue(pagination_intent("继续查看"))

    def test_follow_answer_never_reports_a_guessed_status(self):
        result = {"course_id": "79698", "followed": False, "courses": [
            {"id": "79698", "name": "线性代数", "teacher": "李明"}]}
        self.assertEqual(follow_answer("随便", result, pure=True),
                         "你还没有关注《线性代数》（李明），教学班 79698。")
        unsafe = follow_answer("你已经关注了这门课，难度中等。", result, pure=False)
        self.assertIn("还没有关注", unsafe)
        self.assertNotIn("你已经关注了", unsafe)
        # Any follow wording is unsafe, even when it avoids our own phrasing.
        for claim in ("它已经在你的关注列表中了。", "这门课在你的关注里。", "你已将该课程加入收藏。"):
            answer = follow_answer(claim, result, pure=False)
            self.assertIn("还没有关注", answer)
            self.assertNotIn("关注列表", answer)
            self.assertNotIn("收藏", answer)
        clarified = follow_answer("请告诉我课程名称。", result, pure=False, clarified=True)
        self.assertIn("还没有关注", clarified)
        self.assertNotIn("请告诉我课程名称", clarified)
        self.assertEqual(follow_answer("这门课难度中等。", result, pure=False),
                         "你还没有关注《线性代数》（李明），教学班 79698。\n\n这门课难度中等。")

    def test_follow_answer_never_keeps_another_class_id(self):
        result = {"course_id": "79698", "followed": False, "courses": [
            {"id": "79698", "name": "线性代数", "teacher": "李明"}]}
        answer = follow_answer("教学班 79699 的课程难度中等。", result, pure=False)
        self.assertNotIn("79699", answer)
        self.assertIn("79698", answer)
        # The verified ID itself is not a contradiction.
        self.assertIn("79698", follow_answer("教学班 79698 难度中等。", result, pure=False))

    def test_follow_answer_uses_verified_fields_instead_of_the_model_sentence(self):
        result = {"course_id": "79698", "followed": False, "courses": [
            {"id": "79698", "name": "线性代数", "teacher": "李明"}]}
        answer = follow_answer("这门课的任课教师是王芳。", result, pure=False,
                               focus={"course_id": "79698", "name": "线性代数", "teacher": "李明"},
                               text="我关注过它吗？顺便告诉我任课教师是谁")
        self.assertIn("该教学班的任课教师是李明", answer)
        self.assertNotIn("王芳", answer)
        # A verified record without the field states that, never a guess.
        bare = {"course_id": "79698", "followed": False,
                "courses": [{"id": "79698", "name": "线性代数"}]}
        missing = follow_answer("这门课的任课教师是王芳。", bare, pure=False,
                                focus={"course_id": "79698", "name": "线性代数"},
                                text="我关注过它吗？顺便告诉我任课教师是谁")
        self.assertIn("未提供可核验的任课教师信息", missing)
        self.assertNotIn("王芳", missing)
        # Without a verified field the model sentence is kept when it is safe.
        self.assertIn("难度中等", follow_answer("这门课难度中等。", result, pure=False,
                                                text="我关注过它吗？这门课难不难"))

    def test_follow_answer_states_a_missing_course_name(self):
        bare = {"course_id": "79698", "followed": False,
                "courses": [{"id": "79698", "teacher": "李明"}]}
        answer = follow_answer("这门课叫高等数学。", bare, pure=False,
                               focus={"course_id": "79698"}, text="我关注过它吗？这门课叫什么名字？")
        self.assertIn("当前没有可核验的课程名称", answer)
        self.assertNotIn("高等数学", answer)

    def test_compound_follow_question_keeps_the_knowledge_answer(self):
        result = {"course_id": "79698", "followed": False, "courses": []}
        answer = follow_answer(
            "你还没有关注这门课。\n\n线性代数主要学习矩阵、向量空间与特征值。",
            result, pure=False, text="我关注过它吗？这门课主要学什么？")
        # The verified conclusion leads and the knowledge sentence survives.
        self.assertTrue(answer.startswith("你还没有关注"))
        self.assertIn("线性代数主要学习矩阵", answer)
        self.assertNotIn("请单独再问一次", answer)

    def test_a_mixed_sentence_keeps_the_explanation(self):
        # "你没有关注它，但这门课主要讲矩阵" must keep the knowledge half.
        result = {"course_id": "79698", "followed": False, "courses": []}
        answer = follow_answer("你还没有关注它，但这门课主要讲矩阵、向量空间和特征值。", result,
                               pure=False, text="我关注过它吗？这门课主要学什么？")
        self.assertTrue(answer.startswith("你还没有关注"))
        self.assertIn("矩阵、向量空间和特征值", answer)
        self.assertNotIn("请单独再问", answer)

    def test_a_bare_yes_or_no_never_rides_along_with_the_verified_flag(self):
        result = {"course_id": "79698", "followed": False, "courses": []}
        # A one-word verdict could contradict the verified conclusion.
        for verdict in ("在的。", "没有。"):
            answer = follow_answer(f"你还没有关注教学班 79698。{verdict}", result,
                                   pure=False, text="我关注过它吗？这门课主要学什么？")
            self.assertTrue(answer.startswith("你还没有关注教学班 79698。"))
            self.assertNotIn(verdict, answer)

    def test_single_follow_question_gets_no_split_hint(self):
        result = {"course_id": "79698", "followed": False, "courses": []}
        answer = follow_answer("你还没有关注教学班 79698。", result, pure=False,
                               text="这个教学班在我的关注列表里吗？")
        self.assertEqual(answer, "你还没有关注教学班 79698。")

    def test_follow_answer_keeps_a_quantity_but_drops_another_class(self):
        result = {"course_id": "79698", "followed": False, "courses": []}
        # A bare number is a quantity, not a teaching-class identity.
        self.assertIn("10000", follow_answer("一个10000阶矩阵需要较大的存储空间。", result, pure=False,
                                             text="我关注过它吗？这门课难不难"))
        # A number next to a teaching-class noun is an identity claim.
        self.assertNotIn("79697", follow_answer("教学班 79697 也值得看看。", result, pure=False,
                                                text="我关注过它吗？这门课难不难"))

    def test_follow_intent_separates_one_class_from_the_account_list(self):
        self.assertEqual(follow_intent("我关注了哪些课程？"), "list")
        self.assertEqual(follow_intent("列出我关注的所有课程"), "list")
        self.assertEqual(follow_intent("我的关注列表里有什么"), "list")
        # A list pronoun refers to the list itself, not one class.
        self.assertEqual(follow_intent("我关注了哪些课程？它们分别是谁教的？"), "list")
        # A list word does not turn a question about one class into a list query.
        self.assertEqual(follow_intent("这个教学班在我的关注列表里吗？"), "status")
        self.assertEqual(follow_intent("我关注过它吗？这门课有哪些知识点？"), "status")
        self.assertEqual(follow_intent("第二个我关注过吗？它都有哪些内容？"), "status")
        self.assertEqual(follow_intent("我收藏过它吗？"), "status")
        self.assertEqual(follow_intent("我关注了吗？"), "status")
        # A Note favorite clause in front neither hides the class question nor
        # makes it a list query, even without a redundant pronoun.
        self.assertEqual(follow_intent("查一下我收藏的笔记。这个教学班我关注过吗？"), "status")
        self.assertIsNone(follow_intent("这门课主要学什么？"))
        self.assertIsNone(follow_intent("关注和选课有什么区别"))
        # The Agent is read-only: a write request is not a status question.
        self.assertIsNone(follow_intent("取消关注这个教学班"))
        self.assertIsNone(follow_intent("帮我关注这门课"))
        # A Note's 收藏 belongs to another resource.
        self.assertIsNone(follow_intent("我收藏了哪些笔记？"))
        self.assertIsNone(follow_intent("这门课的笔记怎么收藏？"))
        # Another resource clause cannot hide the course question, either order.
        self.assertEqual(follow_intent("我关注过它吗？顺便查一下我的笔记"), "status")
        self.assertEqual(follow_intent("我关注了吗，同时帮我看看最近的任务"), "status")
        self.assertEqual(follow_intent("我关注了哪些课程？再列出最近的笔记"), "list")
        self.assertEqual(follow_intent("查一下我的笔记。我关注过它吗？"), "status")
        self.assertEqual(follow_intent("我收藏了哪些笔记？我关注了哪些课程？"), "list")
        # A write clause stays out of scope even next to a read question.
        self.assertIsNone(follow_intent("帮我关注这个教学班。"))
        self.assertIsNone(follow_intent("取消关注这个教学班。"))

    def test_class_reference_covers_the_same_expressions(self):
        for text in ("它呢", "这门课", "这个教学班", "该教学班", "刚才选的那个", "第二个"):
            self.assertTrue(references_current_class(text), text)
        # A plural pronoun refers to the list, not to one class.
        self.assertFalse(references_current_class("它们分别是谁教的"))

    def test_exact_follow_result_requires_a_verified_target(self):
        def turn(result, name="list_followed_courses"):
            return [{"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": name}}]},
                    {"role": "tool", "tool_call_id": "c1",
                     "content": json.dumps(result, ensure_ascii=False)}]

        verified = {"ok": True, "account_id": "owned", "course_id": "79698",
                    "followed": False, "courses": []}
        self.assertEqual(exact_follow_result(turn(verified), "79698", "owned")["followed"], False)
        # Without a verified target there is no class evidence at all.
        self.assertIsNone(exact_follow_result(turn(verified)))
        self.assertIsNone(exact_follow_result(turn({**verified, "course_id": "79699"}), "79698"))
        self.assertIsNone(exact_follow_result(turn({**verified, "followed": "false"}), "79698"))
        self.assertIsNone(exact_follow_result(turn({**verified, "ok": "false"}), "79698"))
        self.assertIsNone(exact_follow_result(turn({**verified, "account_id": "other"}), "79698", "owned"))
        self.assertIsNone(exact_follow_result(turn({**verified, "courses": [{"id": "79699"}]}), "79698"))
        self.assertIsNone(exact_follow_result(turn({**verified, "courses": [None]}), "79698"))
        self.assertIsNone(exact_follow_result(turn({key: value for key, value in verified.items()
                                                    if key != "followed"}), "79698"))
        # A plain followed-course list is not evidence about one class.
        listed = {"ok": True, "account_id": "owned", "courses": [], "offset": 0}
        self.assertIsNone(exact_follow_result(turn(listed), "79698", "owned"))

    def test_unverified_answer_names_the_verified_class(self):
        self.assertIn("79698", unverified_follow_answer("79698"))
        self.assertIn("关注状态", unverified_follow_answer(""))
        self.assertNotIn("还没有关注", unverified_follow_answer("79698"))


class SchoolCourseRoutingTests(unittest.TestCase):
    def test_school_question_requires_the_catalog_tool(self):
        self.assertEqual(_read_tool_groups("全校有哪些线性代数教学班？", False, False),
                         [{"search_school_courses"}])

    def test_follow_question_requires_the_follow_list(self):
        self.assertEqual(_read_tool_groups("我关注了哪些课程？", False, False), [{"list_followed_courses"}])

    def test_term_question_requires_the_term_list(self):
        self.assertEqual(_read_tool_groups("可以搜索哪些学期？", False, False), [{"list_course_terms"}])

    def test_not_enrolled_requires_only_the_catalog_tool(self):
        groups = _read_tool_groups("全校有哪些我没选的线性代数教学班？", False, False)
        self.assertEqual(groups, [{"search_school_courses"}])

    def test_personal_teacher_question_keeps_personal_scope(self):
        self.assertEqual(_read_tool_groups("我的线性代数是谁教的？", False, True), [{"search_courses"}])

    def test_processing_wording_is_not_catalog_discovery(self):
        groups = _read_tool_groups("帮我处理这门课外课程的课堂笔记", False, False)
        self.assertFalse(any("search_school_courses" in group for group in groups))


class SchoolCourseTurnTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "school-course-turn-test"
        self.look = CatalogLook(TERMS, catalog_classes())
        self.accounts = CatalogAccounts(self.look)
        for item in (
            patch("services.voice_agent_service.get_tongji_account_service", return_value=self.accounts),
            patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                base_url="https://example.invalid", api_key="mock", model="mock")),
            patch("services.voice_agent_service._agent_diag"),
        ):
            item.start()
            self.addCleanup(item.stop)

    def ask(self, text, replies, *, history=None, context=None):
        client = FakeClient(replies)
        with self.app.test_request_context("/"):
            session.update(user_id="alice", username="alice")
            g.agent_user_text = text
            g.agent_course_focus = None
            if context is not None:
                g.agent_course_context = context
            answer = run_voice_agent(text, "alice", client, history=history)
            return answer, {"focus": getattr(g, "agent_course_focus", None),
                            "context": getattr(g, "agent_course_context", None)}

    def context(self, account_id="owned", source="look_catalog"):
        return {"account_id": account_id, "source": source, "term": {"id": "40", "label": "20261"},
                "title": "线性代数", "teacher": "", "page": 1, "has_more": False, "truncated": False,
                "courses": [{"id": "79699", "name": "线性代数", "teacher": "张甲", "class_name": "", "semester": "20261"},
                            {"id": "79698", "name": "线性代数", "teacher": "李明", "class_name": "", "semester": "20261"}],
                "focus": None}

    def test_follow_list_follow_up_does_not_break_the_next_turn(self):
        history = [
            {"role": "user", "content": "我关注了哪些课程？"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "f1", "type": "function",
                                                                   "function": {"name": "list_followed_courses",
                                                                                "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "f1", "content": json.dumps({
                "ok": True, "source": "follows", "account_id": "owned", "total": 2,
                "courses": [{"id": "79699", "name": "线性代数", "teacher": "张甲"},
                            {"id": "79698", "name": "高等数学", "teacher": "李明"}]}, ensure_ascii=False)},
            {"role": "assistant", "content": "你关注了两门课程。"},
        ]
        context = {"account_id": "owned", "source": "follows", "focus": None,
                   "has_more": False, "truncated": False,
                   "courses": [{"id": "79699", "name": "线性代数", "teacher": "张甲"},
                               {"id": "79698", "name": "高等数学", "teacher": "李明"}]}
        answer, state = self.ask("第二个", [reply(content="第二门是高等数学，李明老师。")],
                                 history=history, context=context)
        self.assertEqual(answer, "第二门是高等数学，李明老师。")
        self.assertEqual(state["focus"]["course_id"], "79698")

    def test_wrong_course_tool_cannot_ground_a_school_answer(self):
        answer, state = self.ask("全校有哪些线性代数教学班？", [
            reply([tool("search_courses", {"query": "线性代数"}, "c1")]),
            reply(content="只有一门。"),
            reply([tool("search_school_courses", {"title": "线性代数"}, "c2")]),
            reply(content="全校本学期有 3 个线性代数教学班。"),
        ])
        self.assertEqual(answer, "全校本学期有 3 个线性代数教学班。")
        self.assertEqual([row["id"] for row in state["context"]["courses"]], ["79699", "79698", "79697"])
        self.assertEqual(self.look.searches[-1]["title"], "线性代数")

    def test_follow_up_is_dropped_when_the_look_account_changes(self):
        answer, state = self.ask("第二个", [reply(content="当前账号已切换，请重新搜索课程。")],
                                 context=self.context(account_id="other"))
        self.assertEqual(answer, "当前账号已切换，请重新搜索课程。")
        self.assertIsNone(state["focus"])

    def test_out_of_range_selection_is_refused_before_the_model(self):
        with self.assertRaises(AgentError) as ctx:
            self.ask("第五个", [reply(content="不应到达模型")], context=self.context())
        self.assertEqual(ctx.exception.code, "COURSE_SELECTION_RANGE")

    def test_bare_ordinal_without_course_context_is_not_refused(self):
        answer, state = self.ask("第二个", [reply(content="你指的是哪一条？")])
        self.assertEqual(answer, "你指的是哪一条？")
        self.assertIsNone(state["focus"])

    def test_follow_check_uses_the_selected_teaching_class(self):
        calls = {}

        def fake_followed(user_id, account_id, **kwargs):
            calls.update(kwargs)
            return {"account_id": account_id, "source": "follows", "courses": [],
                    "followed": False, "course_id": kwargs.get("course_id"),
                    "followed_total": 0, "matched_total": 0, "total": 0,
                    "selection_total": 0, "offset": 0, "truncated": False, "next_offset": None}

        context = {**self.context(), "focus": {"account_id": "owned", "course_id": "79698",
                                               "name": "线性代数", "teacher": "李明",
                                               "selection_basis": "explicit_selection"}}
        with patch("services.voice_agent_service.course_discovery.followed", side_effect=fake_followed):
            answer, _ = self.ask("我关注过它吗？", [
                reply([tool("list_followed_courses", {}, "c1")]),
                reply(content="这个教学班还没有关注。"),
            ], context=context)
        self.assertEqual(calls.get("course_id"), "79698")
        self.assertEqual(answer, "这个教学班还没有关注。")


class CourseDisplayTests(unittest.TestCase):
    def turn(self, courses, **extra):
        result = {"ok": True, "source": "look_catalog", "account_id": "owned",
                  "term": {"id": "40", "label": "20261"}, "courses": courses, **extra}
        return [
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "c1", "function": {"name": "search_school_courses", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": json.dumps(result, ensure_ascii=False)},
            {"role": "assistant", "content": "找到相关教学班。"},
        ]

    def test_numbered_list_matches_the_stored_candidates(self):
        courses = [{"id": "1", "name": "线性代数", "teacher": "张甲"},
                   {"id": "2", "name": "线性代数", "teacher": "李明"},
                   {"id": "3", "name": "高等数学", "teacher": "王芳"}]
        answer, shown, state = present_course_candidates("找到三个。", self.turn(courses))
        self.assertIn("1. 线性代数 · 张甲 · 1", answer)
        self.assertIn("3. 高等数学 · 王芳 · 3", answer)
        self.assertIn("20261", answer)
        self.assertEqual([row["id"] for row in shown], ["1", "2", "3"])

    def test_display_is_limited_and_reports_more(self):
        courses = [{"id": str(index), "name": "线性代数", "teacher": "张甲"} for index in range(1, 13)]
        answer, shown, state = present_course_candidates("找到十二个。", self.turn(courses, has_more=True))
        self.assertEqual(len(shown), 10)
        self.assertNotIn("11.", answer)
        self.assertIn("还有更多教学班", answer)

    def two_page_turn(self, first, second):
        """One turn that reads page 1 and page 2 of the same catalog query."""
        def page(courses, more, call_id, number):
            return {"role": "tool", "tool_call_id": call_id,
                    "content": json.dumps({"ok": True, "source": "look_catalog",
                                           "account_id": "owned", "title": "线性代数",
                                           "enrollment": "all", "page": number,
                                           "term": {"id": "40", "label": "20261"},
                                           "courses": courses, "has_more": more},
                                          ensure_ascii=False)}
        return [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "function": {"name": "search_school_courses", "arguments": "{}"}}]},
            page(first, True, "c1", 1),
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "function": {"name": "search_school_courses",
                                          "arguments": json.dumps({"page": 2})}}]},
            page(second, False, "c2", 2),
            {"role": "assistant", "content": "共 19 个。"},
        ]

    def test_multi_page_turn_shows_the_first_page(self):
        first = [{"id": str(index), "name": "线性代数", "teacher": "张甲"} for index in range(1, 11)]
        second = [{"id": str(index), "name": "线性代数", "teacher": "张甲"} for index in range(11, 20)]
        answer, shown, state = present_course_candidates("共 19 个。", self.two_page_turn(first, second))
        self.assertEqual([row["id"] for row in shown], [str(index) for index in range(1, 11)])
        self.assertIn("1. 线性代数 · 张甲 · 1", answer)
        self.assertNotIn("11. 线性代数", answer)
        self.assertIn("还有更多教学班", answer)

    def test_model_written_list_is_replaced_by_the_server_one(self):
        courses = [{"id": "1", "name": "线性代数", "teacher": "张甲"},
                   {"id": "2", "name": "线性代数", "teacher": "李明"}]
        prose = ("共 2 个。\n\n可选择的教学班（按此顺序）：\n"
                 "1. 线性代数 · 张甲 · 1\n2. 线性代数 · 李明 · 2")
        answer, shown, state = present_course_candidates(prose, self.turn(courses))
        self.assertEqual(answer.count("可选择的教学班"), 1)
        self.assertEqual(answer.count("1. 线性代数 · 张甲 · 1"), 1)
        self.assertEqual([row["id"] for row in shown], ["1", "2"])

    def test_multi_page_turn_stores_the_shown_page(self):
        first = [{"id": str(index), "name": "线性代数", "teacher": "张甲"} for index in range(1, 11)]
        second = [{"id": str(index), "name": "线性代数", "teacher": "张甲"} for index in range(11, 20)]
        _, shown, state = present_course_candidates("共 19 个。", self.two_page_turn(first, second))
        self.assertEqual(state["page"], 1)
        self.assertTrue(state["has_more"])
        self.assertEqual([row["id"] for row in state["courses"]],
                         [str(index) for index in range(1, 11)])
        stored = next_context(None, changed=True,
                              state={"page": 2, "has_more": False},
                              focus=None, delivered=shown, delivered_state=state)
        self.assertEqual(stored["page"], 1)
        self.assertTrue(stored["has_more"])
        self.assertEqual(stored["title"], "线性代数")

    def test_a_different_query_starts_its_own_first_page(self):
        linear = [{"id": "a1", "name": "线性代数", "teacher": "张甲"}]
        math = [{"id": "b1", "name": "高等数学", "teacher": "王芳"},
                {"id": "b2", "name": "高等数学", "teacher": "李四"}]
        turn = [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "function": {"name": "search_school_courses",
                                          "arguments": json.dumps({"title": "线性代数"})}}]},
            {"role": "tool", "tool_call_id": "c1",
             "content": json.dumps({"ok": True, "source": "look_catalog", "title": "线性代数",
                                    "account_id": "owned", "page": 1, "has_more": True,
                                    "term": {"id": "40", "label": "20261"},
                                    "courses": linear}, ensure_ascii=False)},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "function": {"name": "search_school_courses",
                                          "arguments": json.dumps({"title": "高等数学"})}}]},
            {"role": "tool", "tool_call_id": "c2",
             "content": json.dumps({"ok": True, "source": "look_catalog", "title": "高等数学",
                                    "account_id": "owned", "page": 1, "has_more": False,
                                    "term": {"id": "40", "label": "20261"},
                                    "courses": math}, ensure_ascii=False)},
            {"role": "assistant", "content": "高等数学有 2 个教学班。"},
        ]
        answer, shown, state = present_course_candidates("高等数学有 2 个教学班。", turn)
        self.assertEqual([row["id"] for row in shown], ["b1", "b2"])
        self.assertEqual(state["title"], "高等数学")
        self.assertFalse(state["has_more"])

    def auxiliary_turn(self, follow_courses):
        """A catalog list the user asked for, then a follow-list read."""
        courses = [{"id": "1", "name": "线性代数", "teacher": "张甲"},
                   {"id": "2", "name": "线性代数", "teacher": "李明"}]
        return [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "function": {"name": "search_school_courses",
                                          "arguments": json.dumps({"title": "线性代数"})}}]},
            {"role": "tool", "tool_call_id": "c1",
             "content": json.dumps({"ok": True, "source": "look_catalog", "account_id": "owned",
                                    "title": "线性代数", "page": 1, "has_more": False,
                                    "term": {"id": "40", "label": "20261"},
                                    "courses": courses}, ensure_ascii=False)},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "function": {"name": "list_followed_courses",
                                          "arguments": json.dumps({"query": "线性代数"})}}]},
            {"role": "tool", "tool_call_id": "c2",
             "content": json.dumps({"ok": True, "source": "follows", "account_id": "owned",
                                    "query": "线性代数", "offset": 0, "has_more": False,
                                    "courses": follow_courses}, ensure_ascii=False)},
            {"role": "assistant", "content": "全校有 2 个线性代数教学班，你的关注里没有。"},
        ]

    def test_an_empty_auxiliary_read_keeps_the_requested_list(self):
        answer, shown, state = present_course_candidates(
            "全校有 2 个线性代数教学班，你的关注里没有。", self.auxiliary_turn([]),
            text="全校有哪些线性代数教学班？")
        # The user asked for the school list; a trailing read that found nothing
        # must not erase it, and what is printed is what gets stored.
        self.assertEqual([row["id"] for row in shown], ["1", "2"])
        self.assertEqual(state["source"], "look_catalog")
        self.assertEqual([row["id"] for row in state["courses"]], ["1", "2"])

    def test_an_auxiliary_read_with_rows_keeps_the_requested_list(self):
        # The same query, but the helper read did find a followed class: the
        # school list the user asked for still wins.
        answer, shown, state = present_course_candidates(
            "全校有 2 个线性代数教学班。",
            self.auxiliary_turn([{"id": "9", "name": "线性代数", "teacher": "王芳"}]),
            text="全校有哪些线性代数教学班？")
        self.assertEqual([row["id"] for row in shown], ["1", "2"])
        self.assertEqual(state["source"], "look_catalog")

    def test_a_follow_list_question_delivers_the_follow_list(self):
        # Reverse order: the model searches the catalog first, then lists follows.
        courses = [{"id": "1", "name": "线性代数", "teacher": "张甲"}]
        followed = [{"id": "9", "name": "软件工程", "teacher": "杜庆峰"}]
        turn = [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "function": {"name": "search_school_courses",
                                          "arguments": json.dumps({"title": "线性代数"})}}]},
            {"role": "tool", "tool_call_id": "c1",
             "content": json.dumps({"ok": True, "source": "look_catalog", "account_id": "owned",
                                    "title": "线性代数", "page": 1, "has_more": False,
                                    "term": {"id": "40", "label": "20261"}, "courses": courses},
                                   ensure_ascii=False)},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "function": {"name": "list_followed_courses", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c2",
             "content": json.dumps({"ok": True, "source": "follows", "account_id": "owned",
                                    "offset": 0, "has_more": False, "courses": followed},
                                   ensure_ascii=False)},
            {"role": "assistant", "content": "你关注了 1 门课程。"},
        ]
        answer, shown, state = present_course_candidates(
            "你关注了 1 门课程。", turn, text="我关注了哪些课程？")
        self.assertEqual([row["id"] for row in shown], ["9"])
        self.assertEqual(state["source"], "follows")

    def test_a_new_query_that_found_nothing_does_not_reuse_the_old_list(self):
        # The last query of the asked-for source is the one that counts, even when
        # it is empty: an earlier list must not stand in for it.
        first = [{"id": "1", "name": "线性代数", "teacher": "张甲"}]
        turn = [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "function": {"name": "search_school_courses",
                                          "arguments": json.dumps({"title": "线性代数"})}}]},
            {"role": "tool", "tool_call_id": "c1",
             "content": json.dumps({"ok": True, "source": "look_catalog", "account_id": "owned",
                                    "title": "线性代数", "page": 1, "has_more": False,
                                    "term": {"id": "40", "label": "20261"}, "courses": first},
                                   ensure_ascii=False)},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "function": {"name": "search_school_courses",
                                          "arguments": json.dumps({"title": "量子拓扑学"})}}]},
            {"role": "tool", "tool_call_id": "c2",
             "content": json.dumps({"ok": True, "source": "look_catalog", "account_id": "owned",
                                    "title": "量子拓扑学", "page": 1, "has_more": False,
                                    "term": {"id": "40", "label": "20261"}, "courses": []},
                                   ensure_ascii=False)},
            {"role": "assistant", "content": "没有找到量子拓扑学的教学班。"},
        ]
        self.assertEqual(present_course_candidates("没有找到量子拓扑学的教学班。", turn,
                                                   text="全校有哪些量子拓扑学教学班？"),
                         ("没有找到量子拓扑学的教学班。", None, None))

    def test_a_lone_empty_query_shows_no_list(self):
        turn = [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "function": {"name": "search_school_courses",
                                          "arguments": json.dumps({"title": "量子拓扑学"})}}]},
            {"role": "tool", "tool_call_id": "c1",
             "content": json.dumps({"ok": True, "source": "look_catalog", "account_id": "owned",
                                    "title": "量子拓扑学", "page": 1, "has_more": False,
                                    "term": {"id": "40", "label": "20261"}, "courses": []},
                                   ensure_ascii=False)},
            {"role": "assistant", "content": "没有找到相关教学班。"},
        ]
        self.assertEqual(present_course_candidates("没有找到相关教学班。", turn),
                         ("没有找到相关教学班。", None, None))

    def test_a_model_course_table_does_not_compete_with_the_server_list(self):
        # X-08 showed the same classes twice: a model Markdown table with 19 rows
        # plus the server's numbered list of 10. Only one list may be selectable.
        courses = [{"id": str(index), "name": "线性代数A" if index < 4 else "线性代数B",
                    "teacher": "张乙"} for index in range(1, 11)]
        table = ("全校共 10 个教学班：\n\n| # | 课程 | 教师 |\n|---|---|---|\n"
                 + "\n".join(f"| {index} | 线性代数A | 张乙 |" for index in range(1, 11)))
        answer, shown, state = present_course_candidates(
            table + "\n\n你的笔记里没有相关记录。", self.turn(courses),
            text="全校有哪些线性代数教学班？")
        self.assertEqual(answer.count("| 线性代数A |"), 0)
        self.assertIn("1. 线性代数A · 张乙 · 1", answer)
        self.assertIn("你的笔记里没有相关记录。", answer)
        self.assertEqual(len(shown), 10)

    def test_an_unrelated_table_survives_the_server_list(self):
        courses = [{"id": "1", "name": "线性代数A", "teacher": "张乙"}]
        prose = ("| 概念 | 作用 |\n|---|---|\n| 行列式 | 判断可逆 |\n| 秩 | 判断解的结构 |")
        answer, shown, state = present_course_candidates(prose, self.turn(courses),
                                                        text="全校有哪些线性代数教学班？")
        self.assertIn("| 行列式 | 判断可逆 |", answer)
        self.assertIn("1. 线性代数A · 张乙 · 1", answer)

    def test_a_fresh_query_delivers_the_first_page_even_if_page_two_was_read(self):
        # I02: later pages are evidence for the answer, never the delivered list.
        first = [{"id": f"1{index}", "name": "线性代数A", "teacher": "张乙"} for index in range(10)]
        second = [{"id": f"2{index}", "name": "线性代数B", "teacher": "张乙"} for index in range(9)]
        turn = self.two_page_turn(first, second)
        answer, shown, state = present_course_candidates(
            "共 19 个。", turn, text="我关注过它吗？顺便查一下我的笔记，再查一下全校的线性代数教学班。")
        self.assertEqual([row["id"] for row in shown], [row["id"] for row in first])
        self.assertEqual(state["page"], 1)
        self.assertTrue(state["has_more"])

    def test_a_fresh_query_shows_nothing_when_only_a_later_page_was_read(self):
        # Nothing was printed for page 1, so a later page must not stand in for it.
        second = [{"id": f"2{index}", "name": "线性代数B", "teacher": "张乙"} for index in range(9)]
        turn = [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "function": {"name": "search_school_courses",
                                          "arguments": json.dumps({"title": "线性代数", "page": 2})}}]},
            {"role": "tool", "tool_call_id": "c2",
             "content": json.dumps({"ok": True, "source": "look_catalog", "account_id": "owned",
                                    "title": "线性代数", "page": 2, "has_more": False,
                                    "term": {"id": "40", "label": "20261"},
                                    "courses": second}, ensure_ascii=False)},
            {"role": "assistant", "content": "共 19 个。"},
        ]
        self.assertEqual(present_course_candidates("共 19 个。", turn,
                                                   text="全校有哪些线性代数教学班？"),
                         ("共 19 个。", None, None))

    def test_the_x08_turn_delivers_the_first_page_ids(self):
        # The real X-08 turn: an exact follow check, a note search, then page 1
        # and page 2 of the same catalog query. Only page 1 may be delivered.
        first = [{"id": f"1{index}", "name": "线性代数A", "teacher": "张乙"} for index in range(10)]
        second = [{"id": f"2{index}", "name": "线性代数B", "teacher": "张乙"} for index in range(9)]
        turn = [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "f1", "function": {"name": "list_followed_courses",
                                          "arguments": json.dumps({"course_id": "79672"})}}]},
            {"role": "tool", "tool_call_id": "f1", "content": json.dumps(
                {"ok": True, "source": "follows", "course_id": "79672", "followed": False,
                 "courses": [], "total": 0}, ensure_ascii=False)},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "n1", "function": {"name": "search_notes",
                                          "arguments": json.dumps({"query": "线性代数"})}}]},
            {"role": "tool", "tool_call_id": "n1", "content": json.dumps(
                {"ok": True, "total": 9, "offset": 0, "notes": [{"id": "n1", "title": "第1-2节"}]},
                ensure_ascii=False)},
        ]
        turn += self.two_page_turn(first, second)
        text = "我关注过它吗？顺便查一下我的笔记，再查一下全校的线性代数教学班。"
        answer, shown, state = present_course_candidates("共 19 个。", turn, text=text)
        self.assertEqual([row["id"] for row in shown], [row["id"] for row in first])
        # What the user saw, what is stored, and what "第二个" selects agree.
        self.assertEqual([row["id"] for row in state["courses"]],
                         [row["id"] for row in first])
        self.assertEqual(state["courses"][1]["id"], first[1]["id"])

    def test_page_one_wins_even_when_it_was_read_after_page_two(self):
        first = [{"id": f"1{index}", "name": "线性代数A", "teacher": "张乙"} for index in range(10)]
        second = [{"id": f"2{index}", "name": "线性代数B", "teacher": "张乙"} for index in range(9)]
        page_one = self.two_page_turn(first, second)[:2]
        page_two = self.two_page_turn(first, second)[2:]
        answer, shown, state = present_course_candidates(
            "共 19 个。", page_two + page_one, text="全校有哪些线性代数教学班？")
        self.assertEqual([row["id"] for row in shown], [row["id"] for row in first])
        self.assertEqual(state["page"], 1)

    def test_a_blanked_first_page_never_lets_page_two_stand_in(self):
        # If the budget removed page 1, page 2 must not become the delivered list.
        second = [{"id": f"2{index}", "name": "线性代数B", "teacher": "张乙"} for index in range(9)]
        turn = self.two_page_turn([], second)
        turn[1]["content"] = json.dumps({"ok": True, "omitted": "本轮较早的页已省略"},
                                        ensure_ascii=False)
        self.assertEqual(present_course_candidates("共 19 个。", turn,
                                                   text="全校有哪些线性代数教学班？"),
                         ("共 19 个。", None, None))

    def test_a_mixed_sentence_never_keeps_an_unverified_resource_claim(self):
        result = {"course_id": "79698", "followed": False, "courses": []}
        answer = follow_answer("你还没有关注它，但你已经拥有全部课程回放和笔记权限。", result,
                               pure=False, text="我关注过它吗？")
        self.assertTrue(answer.startswith("你还没有关注"))
        self.assertNotIn("回放", answer)
        self.assertNotIn("权限", answer)

    def test_a_mixed_sentence_keeps_every_safe_explanation_clause(self):
        result = {"course_id": "79698", "followed": False, "courses": []}
        answer = follow_answer("你还没有关注它，但这门课主要讲矩阵和向量空间，后面还会涉及特征值和二次型。",
                               result, pure=False, text="我关注过它吗？这门课主要学什么？")
        self.assertIn("矩阵和向量空间", answer)
        self.assertIn("特征值和二次型", answer)

    def test_a_dropped_sentence_never_leaves_a_broken_fragment(self):
        result = {"course_id": "79672", "followed": False, "courses": []}
        answer = follow_answer("1. **关注状态**：你还没有关注它（教学班 79672）。"
                               "**2. 笔记**：按关键词搜索到 9 篇笔记。", result,
                               pure=False, text="我关注过它吗？顺便查一下我的笔记。")
        self.assertIn("**2. 笔记**", answer)
        self.assertNotIn("）。", answer)

    def test_a_note_answer_is_never_lost_when_the_model_omits_it(self):
        # The model answered the follow and the list but forgot the notes.
        turn = self.note_turn({"ok": True, "query_key": "a83f19c027bd", "matched_total": 9,
                               "notes": [{"id": "n1"}]}, query="线性代数")
        answer = note_delivery_line("你还没有关注教学班 79672。", turn,
                                    "我关注过它吗？顺便查一下我的笔记，再查一下全校的线性代数教学班。")
        # A bare note request searches everything, so the label never borrows
        # the catalog clause's keyword, and the internal fingerprint stays hidden.
        self.assertIn("本次搜索到 9 篇笔记", answer)
        self.assertNotIn("a83f19c027bd", answer)
        # An answer that already states the count is left alone, and the call is
        # idempotent so it can be re-applied after later cleanup.
        stated = "**2. 笔记**：本次共找到 9 篇笔记。"
        self.assertEqual(note_delivery_line(stated, turn, "查一下笔记"), stated)
        once = note_delivery_line("你还没有关注教学班 79672。", turn, "查一下笔记")
        self.assertEqual(note_delivery_line(once, turn, "查一下笔记"), once)
        # No note request in this turn: nothing is added.
        self.assertEqual(note_delivery_line("你还没有关注教学班 79672。", turn, "我关注过它吗？"),
                         "你还没有关注教学班 79672。")

    def test_a_number_elsewhere_does_not_count_as_the_note_answer(self):
        turn = self.note_turn({"ok": True, "matched_total": 9, "notes": [{"id": "n1"}]},
                              query="线性代数")
        # 79672 and 19 are numbers too, but neither states the note count.
        answer = note_delivery_line("你还没有关注教学班 79672。全校共 19 个教学班。",
                                    turn, "顺便查一下我的笔记")
        self.assertIn("搜索到 9 篇笔记", answer)
        # A wrong count is corrected by stating the verified one.
        wrong = note_delivery_line("笔记共 19 篇。", turn, "查一下笔记")
        self.assertIn("搜索到 9 篇笔记", wrong)

    def test_a_failed_note_read_is_reported_not_as_no_notes(self):
        turn = self.note_turn({"ok": False, "code": "NOTE_READ_FAILED"})
        answer = note_delivery_line("你还没有关注教学班 79672。", turn, "顺便查一下我的笔记")
        self.assertIn("笔记查询没有完成", answer)
        self.assertNotIn("没有找到匹配的笔记", answer)

    def test_an_empty_note_result_says_so(self):
        turn = self.note_turn({"ok": True, "matched_total": 0, "notes": []}, query="拓扑")
        answer = note_delivery_line("你还没有关注教学班 79672。", turn, "查一下拓扑的笔记")
        self.assertIn("没有找到匹配的笔记", answer)

    def test_an_unproven_note_count_adds_nothing(self):
        # A shortened page cannot prove the total, so the server stays silent.
        for payload in ({"ok": True, "truncated": True, "notes": [{"id": "n1"}]},
                        {"ok": True, "omitted": "本轮较早的页已省略"},
                        {"ok": True, "budget_short": True, "notes": []}):
            with self.subTest(payload=payload):
                turn = self.note_turn(payload, query="线性代数")
                self.assertEqual(note_delivery_line("你还没有关注教学班 79672。", turn,
                                                    "查一下笔记"),
                                 "你还没有关注教学班 79672。")

    def test_a_contradicting_note_count_is_replaced_not_duplicated(self):
        turn = self.note_turn({"ok": True, "matched_total": 9, "notes": [{"id": "n1"}]},
                              query="线性代数")
        wrong = note_delivery_line("笔记共 19 篇。", turn, "查一下笔记")
        self.assertNotIn("19 篇", wrong)
        self.assertIn("搜索到 9 篇笔记", wrong)
        # A search that found notes cannot be reported as finding none.
        empty = note_delivery_line("没有找到匹配的笔记。", turn, "查一下笔记")
        self.assertNotIn("没有找到匹配的笔记", empty)
        self.assertIn("搜索到 9 篇笔记", empty)
        # The right total and the shown subset both stay.
        partial = "笔记共 9 篇，先列出 3 篇。"
        self.assertEqual(note_delivery_line(partial, turn, "查一下笔记"), partial)

    def test_a_wrong_total_next_to_the_right_one_leaves_one_answer(self):
        turn = self.note_turn({"ok": True, "matched_total": 9, "notes": [{"id": "n1"}]},
                              query="线性代数")
        answer = note_delivery_line("笔记共 19 篇，实际共找到 9 篇笔记。", turn, "查一下笔记")
        self.assertNotIn("19", answer)
        self.assertIn("本次搜索到 9 篇笔记", answer)

    def test_a_class_total_is_never_read_as_a_note_total(self):
        turn = self.note_turn({"ok": True, "matched_total": 9, "notes": [{"id": "n1"}]},
                              query="线性代数")
        answer = note_delivery_line("全校共 19 个教学班，共 9 篇笔记。", turn, "查一下笔记")
        self.assertEqual(answer, "全校共 19 个教学班，共 9 篇笔记。")

    def test_a_failed_search_drops_the_claimed_note_answer(self):
        turn = self.note_turn({"ok": False, "code": "NOTE_READ_FAILED"})
        answer = note_delivery_line("没有找到匹配的笔记。", turn, "查一下笔记")
        self.assertNotIn("没有找到匹配的笔记", answer)
        self.assertIn("笔记查询没有完成", answer)
        # A failure already reported for the notes is kept unchanged.
        reported = "笔记查询失败，请稍后再试。"
        self.assertEqual(note_delivery_line(reported, turn, "查一下笔记"), reported)
        # Other resources keep their sentences; only the note claim goes.
        mixed = note_delivery_line("全校课程查询失败。笔记共 9 篇。", turn, "查一下笔记")
        self.assertIn("全校课程查询失败", mixed)
        self.assertNotIn("9 篇", mixed)
        self.assertIn("笔记查询没有完成", mixed)

    def test_note_query_scope_keeps_only_user_attached_keywords(self):
        compound = "我关注过它吗？顺便查一下我的笔记，再查一下全校的线性代数教学班。"
        # A keyword from the catalog clause never qualifies a bare note request.
        self.assertEqual(note_query_scope("线性代数", compound), "")
        self.assertEqual(note_query_scope("线性代数", "查一下我的线性代数笔记。"), "线性代数")
        self.assertEqual(note_query_scope("微分方程", "查一下笔记里关于微分方程的部分。"), "微分方程")
        # A course deixis resolves through the conversation, so the keyword stays.
        self.assertEqual(note_query_scope("线性代数", "查找这门课的笔记。"), "线性代数")

    def test_a_false_note_count_is_dropped_when_nothing_was_found(self):
        turn = self.note_turn({"ok": True, "matched_total": 0, "notes": []}, query="拓扑")
        answer = note_delivery_line("找到 9 篇笔记。", turn, "查一下拓扑的笔记")
        self.assertNotIn("9 篇", answer)
        self.assertIn("没有找到匹配的笔记", answer)

    def test_a_note_detail_table_survives_the_count_check(self):
        turn = self.note_turn({"ok": True, "matched_total": 9, "notes": [{"id": "n1"}]},
                              query="线性代数")
        answer = ("**2. 笔记（共 9 篇）**\n| 标题 | 日期 |\n|---|---|\n"
                  "| 2026-11-02第1-2节 | 2026-11-02 |")
        self.assertEqual(note_delivery_line(answer, turn, "查一下笔记"), answer)

    def note_turn(self, result, query=None):
        arguments = {"query": query} if query else {}
        return [{"role": "assistant", "content": None, "tool_calls": [
                    {"id": "n1", "function": {"name": "search_notes",
                                              "arguments": json.dumps(arguments)}}]},
                {"role": "tool", "tool_call_id": "n1",
                 "content": json.dumps(result, ensure_ascii=False)}]

    def test_an_orphan_fragment_is_not_a_numbered_list(self):
        # "1）矩阵初等变换" is the user's content, not debris from a dropped clause.
        self.assertEqual(_drop_orphan_brackets("1）矩阵初等变换\n2）向量空间"),
                         "1）矩阵初等变换\n2）向量空间")
        self.assertEqual(_drop_orphan_brackets("本次共找到 9 篇笔记。\n1）矩阵初等变换"),
                         "本次共找到 9 篇笔记。\n1）矩阵初等变换")
        # A class reference left by a dropped clause is still cleaned.
        self.assertEqual(_drop_orphan_brackets("教学班 79672）。**2. 笔记**：共 9 篇。"),
                         "**2. 笔记**：共 9 篇。")

    def test_the_first_page_of_an_offset_list_is_recognized(self):
        # offset=0 is a real start position, not "unknown".
        self.assertEqual(page_position({"offset": 0}), (None, 0))
        self.assertEqual(page_position({"offset": "0"}), (None, 0))
        self.assertEqual(page_position({"page": 1, "offset": 0}), (1, 0))
        self.assertEqual(page_position({"page": "x", "offset": None}), (None, None))
        self.assertTrue(_starts_earlier({"offset": 0}, {"offset": 10}))
        self.assertFalse(_starts_earlier({"offset": 10}, {"offset": 0}))
        self.assertFalse(_starts_earlier({"offset": 20}, {"offset": 10}))

    def test_a_follows_list_read_backwards_delivers_the_first_page(self):
        rows = [{"id": f"f{index}", "name": "线性代数A", "teacher": "张乙"} for index in range(10)]
        later = {"ok": True, "source": "follows", "account_id": "owned", "offset": 10,
                 "has_more": True, "courses": rows[10:] or rows[:2]}
        first = {"ok": True, "source": "follows", "account_id": "owned", "offset": 0,
                 "has_more": True, "courses": rows}
        def turn_for(result, call_id):
            return [{"role": "assistant", "content": None, "tool_calls": [
                        {"id": call_id, "function": {
                            "name": "list_followed_courses", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": call_id,
                     "content": json.dumps(result, ensure_ascii=False)}]
        turn = turn_for(later, "a") + turn_for(first, "b") + \
            [{"role": "assistant", "content": "共 10 门。"}]
        answer, shown, state = present_course_candidates("共 10 门。", turn, text="我关注了哪些课程？")
        self.assertEqual([row["id"] for row in shown], [row["id"] for row in rows])
        self.assertEqual(state["offset"], 0)

    def test_a_helper_read_after_the_asked_for_list_does_not_take_it_away(self):
        # The model read the notes again after the catalog page; the user asked
        # for the catalog, so the list still has to be delivered.
        first = [{"id": f"1{index}", "name": "线性代数A", "teacher": "张乙"} for index in range(3)]
        turn = self.two_page_turn(first, [])[:2]
        turn += [{"role": "assistant", "content": None, "tool_calls": [
                     {"id": "n2", "function": {"name": "search_notes",
                                               "arguments": json.dumps({})}}]},
                 {"role": "tool", "tool_call_id": "n2",
                  "content": json.dumps({"ok": True, "total": 30, "notes": [{"id": "n"}]},
                                        ensure_ascii=False)}]
        answer, shown, state = present_course_candidates(
            "共 3 个。", turn, text="我关注过它吗？顺便查一下我的笔记，再查一下全校的线性代数教学班。")
        self.assertEqual([row["id"] for row in shown], [row["id"] for row in first])
        self.assertEqual(state["page"], 1)
        # Without a list request, a later note read still ends the list.
        self.assertEqual(present_course_candidates("共 3 个。", turn, text="查一下我的笔记"),
                         ("共 3 个。", None, None))

    def test_selection_and_exact_follow_do_not_add_a_list(self):
        courses = [{"id": "1", "name": "线性代数", "teacher": "张甲"}]
        self.assertEqual(present_course_candidates("x", self.turn(courses), selection_resolved=True),
                         ("x", None, None))
        self.assertEqual(present_course_candidates("x", self.turn(courses, course_id="1", followed=True)),
                         ("x", None, None))

    def compound_turn(self, order):
        """One turn with an exact follow check and a catalog list, in ``order``."""
        calls = {
            "follow": {"id": "c1", "function": {
                "name": "list_followed_courses", "arguments": json.dumps({"course_id": "79698"})}},
            "list": {"id": "c2", "function": {
                "name": "search_school_courses", "arguments": json.dumps({"title": "高等数学"})}},
        }
        results = {
            "c1": {"ok": True, "account_id": "owned", "course_id": "79698", "followed": False,
                   "courses": [{"id": "79698", "name": "线性代数", "teacher": "李明"}]},
            "c2": {"ok": True, "source": "look_catalog", "account_id": "owned",
                   "term": {"id": "40", "label": "20261"},
                   "courses": [{"id": "91001", "name": "高等数学", "teacher": "王强"}]},
        }
        order_ids = ["c1", "c2"] if order == "follow_first" else ["c2", "c1"]
        return [{"role": "assistant", "content": None,
                 "tool_calls": [calls["follow"], calls["list"]]},
                *[{"role": "tool", "tool_call_id": call_id,
                   "content": json.dumps(results[call_id], ensure_ascii=False)} for call_id in order_ids],
                {"role": "assistant", "content": "你还没有关注这门课。"}]

    def test_an_exact_follow_check_never_hides_the_list_it_runs_next_to(self):
        # The tool order the model picked must not change what the user sees.
        for order in ("follow_first", "list_first"):
            answer, shown, state = present_course_candidates("你还没有关注这门课。", self.compound_turn(order))
            self.assertEqual([row["id"] for row in shown], ["91001"], order)
            self.assertIn("91001", answer, order)

    def test_another_resource_ends_the_list_in_both_places(self):
        # A Note read is the topic now, so no stale course list is printed...
        courses = [{"id": "1", "name": "线性代数", "teacher": "张甲"}]
        turn = [*self.turn(courses)[:2],
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c2", "function": {"name": "search_notes", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c2",
                 "content": json.dumps({"ok": True, "notes": []}, ensure_ascii=False)},
                {"role": "assistant", "content": "找到相关笔记。"}]
        self.assertEqual(present_course_candidates("找到相关笔记。", turn), ("找到相关笔记。", None, None))
        # ...while a failed Note read leaves the course list alone.
        failed = [*turn[:2], turn[2],
                  {"role": "tool", "tool_call_id": "c2",
                   "content": json.dumps({"ok": False, "error": "boom"}, ensure_ascii=False)},
                  {"role": "assistant", "content": "笔记读取失败。"}]
        answer, shown, state = present_course_candidates("笔记读取失败。", failed)
        self.assertEqual([row["id"] for row in shown], ["1"])
        self.assertIn("1. 线性代数", answer)

    def test_personal_course_list_is_not_rendered_as_candidates(self):
        turn = self.turn([{"id": "linear", "name": "线性代数", "teacher": "张甲"}], source="live_look")
        self.assertEqual(present_course_candidates("教师为张老师。", turn), ("教师为张老师。", None, None))

    def test_count_only_question_skips_the_list(self):
        courses = [{"id": "1", "name": "线性代数", "teacher": "张甲"},
                   {"id": "2", "name": "线性代数", "teacher": "李明"}]
        self.assertEqual(present_course_candidates("共有两个。", self.turn(courses), count_only=True),
                         ("共有两个。", None, None))


class CourseContextLifecycleTests(unittest.TestCase):
    def context(self):
        return {"account_id": "owned", "source": "look_catalog",
                "courses": [{"id": "1", "name": "线性代数", "teacher": "张甲"}],
                "focus": None, "has_more": False, "truncated": False}

    def test_store_keeps_replaces_and_clears(self):
        store = ConversationStore()
        cid = store.create("alice")
        store.finish("alice", cid, course_context=self.context())
        self.assertEqual(store.course_context("alice", cid)["account_id"], "owned")
        store.finish("alice", cid)
        self.assertEqual(store.course_context("alice", cid)["account_id"], "owned")
        store.finish("alice", cid, course_context=None)
        self.assertIsNone(store.course_context("alice", cid))
        store.finish("alice", cid)
        self.assertIsNone(store.course_context("alice", cid))

    def test_account_switch_clear_is_not_resurrected(self):
        previous = self.context()
        cleared = next_context(previous, changed=True, state=None, focus=None)
        self.assertIsNone(cleared)
        store = ConversationStore()
        cid = store.create("alice")
        store.finish("alice", cid, course_context=previous)
        store.finish("alice", cid, course_context=cleared)
        self.assertIsNone(store.course_context("alice", cid))
        self.assertIsNone(next_context(None, changed=False, state=None, focus=None))

    def test_failed_turn_keeps_the_delivered_candidates(self):
        previous = self.context()
        self.assertEqual(next_context(previous, changed=False, state=None, focus=None), previous)

    def test_replacement_applies_the_recorded_selection(self):
        focus = {"account_id": "owned", "course_id": "1", "name": "线性代数",
                 "teacher": "张甲", "selection_basis": "explicit_selection"}
        # A pick is an event of its own: it applies to the list on screen even
        # when this turn printed nothing new.
        updated = next_context(self.context(), changed=True, state=self.context(),
                               focus=focus, selected=True)
        self.assertEqual(updated["focus"]["course_id"], "1")

    def test_a_list_the_user_never_saw_cannot_replace_the_candidates(self):
        previous = self.context()
        pending = {**previous, "page": 2,
                   "courses": [{"id": "2", "name": "高等数学", "teacher": "王强"}]}
        # A follow answer or a selection replaced the list on screen, so the
        # list that was read but never printed is not stored.
        self.assertEqual(next_context(previous, changed=True, state=pending, focus=None)["courses"],
                         previous["courses"])
        # The first list of a session is only stored when it was delivered.
        self.assertIsNone(next_context(None, changed=True, state=pending, focus=None))
        # A delivered list is stored exactly as printed.
        stored = next_context(previous, changed=True, state=pending, focus=None,
                              delivered=pending["courses"])
        self.assertEqual([row["id"] for row in stored["courses"]], ["2"])
        self.assertEqual(stored["page"], 2)

    def test_an_unprinted_read_keeps_every_part_of_the_stored_context(self):
        courses = [{"id": "1", "name": "线性代数", "teacher": "张甲"},
                   {"id": "2", "name": "线性代数", "teacher": "李明"}]
        previous = {**self.context(), "title": "线性代数", "page": 1, "offset": 0,
                    "limit": None, "next_offset": 10, "has_more": True,
                    "courses": courses,
                    "focus": {"account_id": "owned", "course_id": "2", "name": "线性代数",
                              "teacher": "李明", "selection_basis": "explicit_selection"}}
        # The same classes may come back from another source, page, filter or
        # with changed course details; only what was printed may move the
        # context the user is picking from.
        for changed_fields in ({"source": "follows", "offset": 10},
                               {"page": 3},
                               {"teacher": "王强", "title": "高等数学"},
                               {"limit": 15, "next_offset": None},
                               {"courses": [{"id": "1", "name": "线性代数", "teacher": "王强"},
                                            {"id": "2", "name": "线性代数", "teacher": "赵敏"}]}):
            pending = {**previous, **changed_fields}
            self.assertEqual(next_context(previous, changed=True, state=pending, focus=None),
                             previous, changed_fields)
        # An explicit pick may only move the focus, never the list.
        focus = {"account_id": "owned", "course_id": "1", "name": "线性代数",
                 "teacher": "张甲", "selection_basis": "explicit_selection"}
        pending = {**previous, "source": "follows", "offset": 10, "page": 2}
        picked = next_context(previous, changed=True, state=pending, focus=focus, selected=True)
        self.assertEqual(picked, {**previous, "focus": focus})

    def test_an_explicit_pick_cannot_create_candidates_nobody_saw(self):
        # A pick applies to the list on screen; without one there is nothing to
        # pick from, so a read that was never printed cannot become the next
        # list just because the turn also resolved a selection.
        pending = {**self.context(), "source": "follows", "page": 2}
        focus = {"account_id": "owned", "course_id": "1", "name": "线性代数",
                 "teacher": "张甲", "selection_basis": "explicit_selection"}
        self.assertIsNone(next_context(None, changed=True, state=pending, focus=focus,
                                       selected=True))

    def test_a_list_ended_by_another_resource_stays_ended(self):
        previous = {**self.context(), "focus": {"account_id": "owned", "course_id": "1",
                                               "name": "线性代数", "teacher": "张甲",
                                               "selection_basis": "explicit_selection"}}
        # A later empty or undelivered read cannot bring the old list back.
        for state in ({**previous, "courses": [], "page": 2}, previous):
            self.assertIsNone(next_context(previous, changed=True, state=state,
                                           focus=None, ended=True))
        # A list that really was printed replaces it, without the old pick.
        delivered = [{"id": "9", "name": "高等数学", "teacher": "王强"}]
        replaced = next_context(previous, changed=True,
                                state={**self.context(), "courses": delivered},
                                focus=None, delivered=delivered, ended=True)
        self.assertEqual([row["id"] for row in replaced["courses"]], ["9"])
        self.assertIsNone(replaced["focus"])



if __name__ == "__main__":
    unittest.main()
