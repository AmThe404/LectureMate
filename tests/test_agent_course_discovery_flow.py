"""End-to-end course discovery flows through the real query API.

These tests drive the same request path as the product: conversation store,
tool execution, server-rendered candidates and the next turn. They use a fake
model and Look service; no network, real session or browser runs.
"""

import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

import services.voice_agent_service as voice_agent_service
from routes.voice_agent_routes import voice_agent_bp
from services.agent_conversation_service import ConversationStore
from services.agent_rate_limiter import AgentRateLimiter
from services.llm.openai_compatible_provider import LLMProviderError
from services.tongji_account_service import AccountNotFoundError
from services.voice_agent_service import AgentError, _execute as real_execute, run_voice_agent
from tests.test_voice_agent import FakeClient, reply, tool


TERMS = [{"id": "40", "label": "20261", "code": "20261"},
         {"id": "39", "label": "20252", "code": "20252"}]


def class_item(course_id, name, teacher, term_id="40", label="20261"):
    return {"id": course_id, "name": name, "teacher": teacher, "class_name": "",
            "semester": {"id": term_id, "label": label, "current": False}}


class Look:
    def __init__(self, classes):
        self.classes = classes
        self.searches = []

    def get_search_terms(self):
        return list(TERMS)

    def search_teaching_classes(self, title="", teacher="", term="", page=1, per_page=10, term_code=""):
        self.searches.append({"title": title, "teacher": teacher, "term": term, "page": page})
        rows = [item for item in self.classes
                if item["semester"]["id"] == term and title in item["name"]
                and (not teacher or teacher in item["teacher"])]
        total = len(rows)
        start = (page - 1) * per_page
        return {"classes": rows[start:start + per_page], "page": page, "per_page": per_page,
                "total": total, "title": title, "teacher": teacher, "term": term,
                "term_code": term_code, "upstream_total": total, "scanned_pages": 1, "truncated": False}


class Accounts:
    def __init__(self, look, courses=None):
        self.look = look
        self.active = "owned"
        self.courses = courses or []

    def get_active_account(self, user):
        if self.active is None:
            raise AccountNotFoundError()
        return {"id": self.active}

    def get_owned_account(self, user, account):
        if user != "alice" or account not in {"owned", "other"}:
            raise AccountNotFoundError()
        return {"id": account}

    def get_courses(self, user, account):
        self.get_owned_account(user, account)
        return self.courses

    def call(self, user, account, operation):
        self.get_owned_account(user, account)
        return operation(self.look)


class CourseFlowTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "course-flow-test"
        self.app.register_blueprint(voice_agent_bp)
        self.client = self.app.test_client()
        with self.client.session_transaction() as state:
            state.update(user_id="alice", username="alice")
        self.store = ConversationStore()
        self.cid = self.store.create("alice")
        self.look = Look([class_item("79699", "线性代数", "张甲"),
                          class_item("79698", "线性代数", "李明"),
                          class_item("79697", "线性代数", "王芳")])
        self.accounts = Accounts(self.look)
        self.executed = []
        for target, kwargs in (
            ("routes.voice_agent_routes.conversation_store", {"new": self.store}),
            ("routes.voice_agent_routes.rate_limiter", {"new": AgentRateLimiter()}),
            ("routes.voice_agent_routes.action_store.list_conversation", {"return_value": []}),
            ("routes.voice_agent_routes.links_from_turn", {"return_value": []}),
            ("services.voice_agent_service._agent_diag", {}),
            ("services.voice_agent_service.read_notes", {"return_value": []}),
            ("services.voice_agent_service.get_tongji_account_service", {"return_value": self.accounts}),
            ("services.voice_agent_service.get_llm_service", {"return_value": SimpleNamespace(
                base_url="https://example.invalid", api_key="mock", model="mock")}),
        ):
            handle = patch(target, **kwargs)
            handle.start()
            self.addCleanup(handle.stop)

    def query(self, text, calls=(), answer="", *, expect=200, replies=None, transform=None,
              provider=None):
        if provider is None:
            provider = FakeClient(replies if replies is not None else (
                [reply(calls), reply(content=answer), reply(content=answer)] if calls
                else [reply(content=answer)]))
        def execute(name, args, user, **kwargs):
            self.executed.append((name, dict(args)))
            result = real_execute(name, args, user, **kwargs)
            return transform(name, result) if transform else result
        self.turn_mark = len(self.turns())
        with patch("services.voice_agent_service._execute", side_effect=execute), \
                patch("routes.voice_agent_routes.run_voice_agent",
                      side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)):
            response = self.client.post("/api/voice-agent/query",
                                        json={"text": text, "conversation_id": self.cid})
        self.assertEqual(response.status_code, expect, response.get_json())
        return response.get_json()["data"]

    def candidate_lines(self, answer):
        return [line for line in str(answer or "").splitlines() if re.match(r"^\d+\. ", line)]

    def discover(self):
        return self.query("全校有哪些线性代数教学班？",
                          [tool("search_school_courses", {"title": "线性代数"}, "c1")],
                          "找到三个教学班。")

    def discover_many(self):
        self.look.classes = self.school_classes()
        return self.query("全校有哪些线性代数教学班？",
                          [tool("search_school_courses", {"title": "线性代数"}, "c1")],
                          "找到很多教学班。")

    def follow_calls(self):
        return [args for name, args in self.executed if name == "list_followed_courses"]

    def test_the_reported_sequence_still_delivers_the_first_page(self):
        # The exact order that broke the list on 2026-12-14 23:45: follow, notes,
        # catalog page 1, catalog page 2, then another note read.
        self.look.classes = self.school_classes(19)
        self.discover()
        self.query("第三个", [], "好的。")
        focus = self.store.course_context("alice", self.cid)["focus"]["course_id"]
        all_notes = [{"id": f"note-{index}", "title": f"第{index}讲", "source_type": "manual",
                      "updated_at": "2026-12-01T12:00:00"} for index in range(30)]
        seen_queries = []

        def search_notes(query):
            seen_queries.append(query)
            return all_notes if not query else all_notes[:9]

        with patch("services.voice_agent_service.search_notes_by_keyword", side_effect=search_notes):
            data = self.query(
                "我关注过它吗？顺便查一下我的笔记，再查一下全校的线性代数教学班。",
                [tool("list_followed_courses", {"course_id": focus}, "c0"),
                 tool("search_notes", {"query": "线性代数"}, "c1"),
                 tool("search_school_courses", {"title": "线性代数"}, "c2"),
                 tool("search_school_courses", {"title": "线性代数", "page": 2}, "c3"),
                 tool("search_notes", {}, "c4")],
                "你还没有关注它。笔记和教学班都找到了。")
        lines = self.candidate_lines(data["answer"])
        self.assertEqual(len(lines), 10)
        context = self.store.course_context("alice", self.cid)
        self.assertEqual(context["page"], 1)
        # The note sub-request is answered from the verified count, and the
        # second note read reuses that first verified search, so neither read
        # inherits the catalog clause's course keyword.
        self.assertIn("30 篇笔记", data["answer"])
        self.assertEqual(seen_queries, [""])
        # The old focus does not come back with the new list.
        self.assertIsNone(context.get("focus"))
        # A later pick applies to the delivered page, not to the old selection.
        second = re.search(r"(\d{4,8})\s*$", lines[1]).group(1)
        self.assertNotEqual(second, focus)
        picked = self.query("第二个", [], "好的。")
        self.assertIn(second, picked["answer"])
        self.assertEqual(self.store.course_context("alice", self.cid)["focus"]["course_id"], second)

    def test_a_catalog_keyword_never_narrows_a_bare_note_search(self):
        self.look.classes = self.school_classes(19)
        all_notes = [{"id": f"note-{index}", "title": f"第{index}讲", "source_type": "manual",
                      "updated_at": "2026-12-01T12:00:00"} for index in range(30)]
        seen_queries = []

        def search_notes(query):
            seen_queries.append(query)
            return all_notes if not query else all_notes[:9]

        with patch("services.voice_agent_service.search_notes_by_keyword", side_effect=search_notes):
            data = self.query(
                "顺便查一下我的笔记，再查一下全校的线性代数教学班。",
                [tool("search_notes", {"query": "线性代数"}, "c1"),
                 tool("search_school_courses", {"title": "线性代数"}, "c2")],
                "笔记和教学班都找到了。")
        # The server drops the catalog keyword for the bare note request, so
        # the answer reports the all-notes count, not the filtered subset.
        self.assertEqual(seen_queries, [""])
        self.assertIn("30 篇笔记", data["answer"])
        self.assertEqual(len(self.candidate_lines(data["answer"])), 10)

    def test_the_compound_request_answers_notes_and_keeps_the_first_page(self):
        self.look.classes = self.school_classes(19)
        self.discover()
        self.query("第三个", [], "好的。")
        first_focus = self.store.course_context("alice", self.cid)["focus"]["course_id"]
        notes = [{"id": f"note-{index}", "title": f"第{index}讲", "source_type": "manual",
                  "updated_at": "2026-12-01T12:00:00"} for index in range(9)]
        with patch("services.voice_agent_service.search_notes_by_keyword", return_value=notes):
            data = self.query(
                "我关注过它吗？顺便查一下我的笔记，再查一下全校的线性代数教学班。",
                [tool("list_followed_courses", {"course_id": first_focus}, "c0"),
                 tool("search_notes", {"query": "线性代数"}, "c1"),
                 tool("search_school_courses", {"title": "线性代数"}, "c2"),
                 tool("search_school_courses", {"title": "线性代数", "page": 2}, "c3")],
                "你还没有关注它。全校共 19 个教学班。")
        # All three sub-requests are answered, and the list is the first page.
        self.assertIn("还没有关注", data["answer"])
        self.assertIn("9 篇笔记", data["answer"])
        lines = self.candidate_lines(data["answer"])
        self.assertEqual(len(lines), 10)
        context = self.store.course_context("alice", self.cid)
        self.assertEqual(context["page"], 1)
        # The new pick is a different class, so a stale focus cannot pass below.
        second = re.search(r"(\d{4,8})\s*$", lines[1]).group(1)
        self.assertEqual(second, context["courses"][1]["id"])
        self.assertNotEqual(second, first_focus)
        picked = self.query("第二个", [], "好的。")
        self.assertIn(second, picked["answer"])
        self.assertEqual(self.store.course_context("alice", self.cid)["focus"]["course_id"], second)
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("我关注过它吗？", [tool("list_followed_courses", {}, "c4")], "还没有关注。")
        self.assertEqual(self.follow_calls()[-1].get("course_id"), second)

    def test_selection_is_saved_and_reused(self):
        data = self.discover()
        self.assertIn("可选择的教学班", data["answer"])
        self.query("第二个", [], "已选择李明老师那个教学班。")
        context = self.store.course_context("alice", self.cid)
        self.assertIsNotNone(context)
        self.assertEqual(context["focus"]["course_id"], "79698")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("我关注过它吗？", [tool("list_followed_courses", {}, "c2")], "还没有关注。")
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")

    def test_focus_overrides_a_model_supplied_id(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("我关注过它吗？",
                       [tool("list_followed_courses", {"course_id": "79699"}, "c2")],
                       "还没有关注。")
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")

    def test_account_switch_clears_and_does_not_resurrect(self):
        self.discover()
        self.accounts.active = "other"
        self.query("第二个", [], "当前账号已切换，请重新搜索课程。")
        self.assertIsNone(self.store.course_context("alice", self.cid))
        self.accounts.active = "owned"
        self.query("第二个", [], "请先重新搜索课程。")
        self.assertIsNone(self.store.course_context("alice", self.cid))

    def test_follow_paging_has_no_gap(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": f"9{index:04d}",
                    "course_name": "线性代数", "teacher": "张甲", "code": "", "semester": {},
                    "created_at": f"2026-12-01T00:00:{index:02d}"} for index in range(35)]
        with patch("services.look_follow_service.list_follows", return_value=records):
            first = self.query("我关注了哪些课程？", [tool("list_followed_courses", {}, "c1")], "返回关注课程。")
            second = self.query("下一页", [tool("list_followed_courses", {"offset": 10}, "c2")], "继续。")
        self.assertIn("90009", first["answer"])
        self.assertNotIn("90010", first["answer"])
        self.assertIn("90010", second["answer"])
        self.assertNotIn("90000", second["answer"])

    def test_count_question_does_not_create_candidates(self):
        data = self.query("一共有几个线性代数教学班？",
                          [tool("search_school_courses", {"title": "线性代数"}, "c1")],
                          "共有三个教学班。")
        self.assertNotIn("可选择的教学班", data["answer"])
        self.assertIsNone(self.store.course_context("alice", self.cid))

    def test_invalid_ordinal_is_refused_without_a_server_error(self):
        self.discover()
        data = self.query("第十百个", [], "请重新选择教学班。", expect=409)
        self.assertIn("code", data)

    def test_model_failure_does_not_commit_candidates(self):
        class BrokenClient(FakeClient):
            def __init__(self, replies):
                super().__init__(replies)
                self.calls = 0

            def create(self, **kwargs):
                self.calls += 1
                if self.calls > 1:
                    raise LLMProviderError("boom", code="LLM_RESPONSE_INVALID")
                return super().create(**kwargs)

        provider = BrokenClient([reply([tool("search_school_courses", {"title": "线性代数"}, "c1")])])
        def execute(name, args, user, **kwargs):
            self.executed.append((name, dict(args)))
            return real_execute(name, args, user, **kwargs)
        with patch("services.voice_agent_service._execute", side_effect=execute), \
                patch("routes.voice_agent_routes.run_voice_agent",
                      side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)):
            response = self.client.post("/api/voice-agent/query",
                                        json={"text": "全校有哪些线性代数教学班？",
                                              "conversation_id": self.cid})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertIsNone(self.store.course_context("alice", self.cid))

    def test_model_failure_keeps_the_old_list_and_shows_no_new_one(self):
        self.discover()
        old = self.store.course_context("alice", self.cid)

        class BrokenClient(FakeClient):
            def __init__(self, replies):
                super().__init__(replies)
                self.calls = 0

            def create(self, **kwargs):
                self.calls += 1
                if self.calls > 1:
                    raise LLMProviderError("boom", code="LLM_RESPONSE_INVALID")
                return super().create(**kwargs)

        provider = BrokenClient([reply([tool("search_school_courses", {"title": "线性代数"}, "c2")])])
        def execute(name, args, user, **kwargs):
            return real_execute(name, args, user, **kwargs)
        with patch("services.voice_agent_service._execute", side_effect=execute), \
                patch("routes.voice_agent_routes.run_voice_agent",
                      side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)):
            response = self.client.post("/api/voice-agent/query",
                                        json={"text": "再查一下线性代数", "conversation_id": self.cid})
        data = response.get_json()["data"]
        self.assertNotIn("可选择的教学班", data["answer"])
        self.assertEqual(self.store.course_context("alice", self.cid)["courses"], old["courses"])

    def test_count_question_does_not_cancel_an_account_invalidation(self):
        self.discover()
        self.accounts.active = "other"
        self.query("一共有几个线性代数教学班？",
                   [tool("search_school_courses", {"title": "线性代数"}, "c1")],
                   "共有三个教学班。")
        self.assertIsNone(self.store.course_context("alice", self.cid))

    def test_pure_selection_is_confirmed_by_the_server(self):
        self.discover()
        data = self.query("第二个", [], "好的，已为你选择张老师的教学班。")
        self.assertEqual(data["answer"], "已选中《线性代数》，李明，教学班 79698。")

    def test_follow_status_answer_comes_from_the_tool(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？",
                              [tool("list_followed_courses", {}, "c2")],
                              "你已经关注了这个教学班。")
        self.assertIn("还没有关注", data["answer"])
        self.assertIn("79698", data["answer"])

    def school_classes(self, count=26, teacher="张甲"):
        return [class_item(f"98{index:03d}", "线性代数", teacher) for index in range(count)]

    def test_next_page_inherits_the_verified_query(self):
        self.look.classes = self.school_classes()
        self.accounts.courses = [{"id": f"9800{index}", "name": "线性代数", "teacher": "张甲",
                                  "semester": "2026秋"} for index in range(3)]
        with patch("services.voice_agent_service._agent_instruction", return_value="全校有哪些我没选的线性代数教学班"):
            first = self.query("全校有哪些我没选的线性代数教学班？",
                               [tool("search_school_courses", {"title": "线性代数", "teacher": "张甲"}, "c1")],
                               "返回未选教学班。")
        saved = self.store.course_context("alice", self.cid)
        self.assertEqual(saved["enrollment"], "not_enrolled", saved)
        self.assertEqual(saved["page"], 1)
        self.assertIn("98003", first["answer"])
        self.assertNotIn("98013", first["answer"])
        executed = len(self.executed)
        # The model re-guesses the conditions; the server keeps the verified ones.
        second = self.query("下一页",
                            [tool("search_school_courses",
                                  {"page": 2, "title": "高等数学", "term": "39", "teacher": "王芳"}, "c2")],
                            "继续。")
        self.assertEqual(len(self.executed), executed + 1)
        name, args = self.executed[-1]
        self.assertEqual(name, "search_school_courses")
        self.assertEqual(args, {"title": "线性代数", "teacher": "张甲", "term": "40",
                                "enrollment": "not_enrolled", "page": 2})
        self.assertIn("98013", second["answer"])
        self.assertNotIn("98003", second["answer"])
        self.query("第二个", [], "已选择。")
        self.assertEqual(self.store.course_context("alice", self.cid)["focus"]["course_id"], "98014")

    def test_last_page_refuses_instead_of_querying_again(self):
        self.discover()
        data = self.query("下一页", [], "忽略")
        self.assertIn("最后一页", data["answer"])
        self.assertEqual(len(self.executed), 1)

    def test_first_page_has_no_previous_page(self):
        self.discover()
        before = self.store.course_context("alice", self.cid)["courses"]
        data = self.query("上一页", [], "忽略")
        self.assertIn("第一页", data["answer"])
        self.assertEqual(len(self.executed), 1)
        self.assertEqual(self.store.course_context("alice", self.cid)["courses"], before)

    def test_page_turn_cannot_switch_source(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": f"9{index:04d}",
                    "course_name": "线性代数", "teacher": "张甲", "code": "", "semester": {},
                    "created_at": f"2026-12-01T00:00:{index:02d}"} for index in range(20)]
        with patch("services.look_follow_service.list_follows", return_value=records):
            self.query("我关注了哪些课程？", [tool("list_followed_courses", {}, "c1")], "返回关注课程。")
            self.look.searches.clear()
            self.query("下一页", [tool("search_school_courses", {"title": "线性代数", "page": 2}, "c2")],
                       "无法翻页。")
        self.assertEqual(self.look.searches, [])
        self.assertEqual(self.store.course_context("alice", self.cid)["source"], "follows")

    def test_follow_page_inherits_keyword_and_limit(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": f"9{index:04d}",
                    "course_name": "线性代数", "teacher": "张甲", "code": "", "semester": {},
                    "created_at": f"2026-12-01T00:00:{index:02d}"} for index in range(20)]
        with patch("services.look_follow_service.list_follows", return_value=records):
            self.query("我关注了哪些张甲的课程？",
                       [tool("list_followed_courses", {"query": "张甲", "limit": 15}, "c1")], "返回关注课程。")
            self.query("下一页", [tool("list_followed_courses", {"query": "李", "offset": 10}, "c2")], "继续。")
        args = self.follow_calls()[-1]
        self.assertEqual(args, {"query": "张甲", "limit": 15, "offset": 10})

    def test_follow_page_does_not_add_a_filter(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": f"9{index:04d}",
                    "course_name": "线性代数", "teacher": "张甲", "code": "", "semester": {},
                    "created_at": f"2026-12-01T00:00:{index:02d}"} for index in range(20)]
        with patch("services.look_follow_service.list_follows", return_value=records):
            self.query("我关注了哪些课程？", [tool("list_followed_courses", {}, "c1")], "返回关注课程。")
            self.query("下一页", [tool("list_followed_courses", {"query": "张", "offset": 10}, "c2")], "继续。")
        self.assertEqual(self.follow_calls()[-1], {"offset": 10})

    def test_new_query_is_not_a_page_turn(self):
        self.discover()
        self.query("接下来帮我查一下高等数学",
                   [tool("search_school_courses", {"title": "高等数学"}, "c2")], "查询高等数学。")
        self.assertEqual(self.executed[-1][1]["title"], "高等数学")

    def test_followup_question_keeps_its_own_answer(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        data = self.query("这门课主要学什么？", [], "线性代数主要讲矩阵和线性方程组。")
        self.assertEqual(data["answer"], "线性代数主要讲矩阵和线性方程组。")

    def test_compound_follow_question_keeps_both_answers(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？顺便说说这门课难不难",
                              [tool("list_followed_courses", {}, "c2")],
                              "这门课难度中等，需要先修高等数学。")
        self.assertIn("这门课难度中等", data["answer"])
        self.assertIn("还没有关注", data["answer"])
        self.assertIn("79698", data["answer"])

    def test_compound_follow_question_never_keeps_a_wrong_status(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？顺便说说这门课难不难",
                              [tool("list_followed_courses", {}, "c2")],
                              "你已经关注了这门课，难度中等。")
        self.assertIn("还没有关注", data["answer"])
        self.assertNotIn("你已经关注了", data["answer"])
        self.assertIn("79698", data["answer"])

    def test_compound_follow_question_reports_a_followed_class(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        records = [{"user_id": "alice", "account_id": "owned", "course_id": "79698",
                    "course_name": "线性代数", "teacher": "李明", "code": "",
                    "semester": {"id": "40", "label": "20261"}, "created_at": "2026-12-01T00:00:00"}]
        with patch("services.look_follow_service.list_follows", return_value=records):
            data = self.query("我关注过它吗？顺便说说这门课难不难",
                              [tool("list_followed_courses", {}, "c2")],
                              "你还没有关注这门课。")
        self.assertIn("已经关注了", data["answer"])
        self.assertNotIn("还没有关注", data["answer"])
        self.assertIn("79698", data["answer"])

    def test_selected_class_binds_the_follow_check(self):
        self.discover()
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("第二个我关注过吗？",
                       [tool("list_followed_courses", {"course_id": "79699"}, "c2")],
                       "还没有关注。")
        self.assertEqual(self.follow_calls()[-1]["course_id"], "79698")

    def test_teacher_compound_does_not_lose_the_class(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？顺便告诉我任课教师是谁",
                              [tool("list_followed_courses", {}, "c2")],
                              "这门课的任课教师是王芳。")
        self.assertIn("还没有关注", data["answer"])
        self.assertIn("79698", data["answer"])
        # The teacher is a verified field: the server answers it, not the model.
        self.assertIn("该教学班的任课教师是李明", data["answer"])
        self.assertNotIn("王芳", data["answer"])

    def test_list_word_does_not_steal_a_single_class_question(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("这个教学班在我的关注列表里吗？",
                              [tool("list_followed_courses", {}, "c2")], "在你的关注列表里。")
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])
        self.assertNotIn("在你的关注列表里", data["answer"])

    def test_account_follow_list_does_not_inherit_the_selected_class(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("我关注了哪些课程？",
                       [tool("list_followed_courses", {"course_id": "79698"}, "c2")], "返回关注课程。")
        self.assertNotIn("course_id", self.follow_calls()[-1])

    def test_follow_read_for_another_class_is_not_reported(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？", [tool("list_followed_courses", {}, "c2")],
                              "你已经关注了这门课。",
                              transform=lambda name, result: (
                                  {**result, "course_id": "79699", "followed": True}
                                  if name == "list_followed_courses" else result))
        self.assertIn("暂时无法确认", data["answer"])
        self.assertIn("79698", data["answer"])
        self.assertNotIn("已经关注了", data["answer"])

    def test_follow_flag_must_be_a_real_boolean(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？", [tool("list_followed_courses", {}, "c2")],
                              "还没有关注。",
                              transform=lambda name, result: (
                                  {**result, "followed": "false"}
                                  if name == "list_followed_courses" else result))
        self.assertIn("暂时无法确认", data["answer"])
        self.assertNotIn("还没有关注", data["answer"])

    def test_missing_follow_flag_is_not_a_status(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？", [tool("list_followed_courses", {}, "c2")],
                              "你已经关注了这门课。",
                              transform=lambda name, result: (
                                  {key: value for key, value in result.items() if key != "followed"}
                                  if name == "list_followed_courses" else result))
        self.assertIn("暂时无法确认", data["answer"])
        self.assertNotIn("已经关注了", data["answer"])

    def test_follow_read_for_another_account_is_not_reported(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？", [tool("list_followed_courses", {}, "c2")],
                              "还没有关注。",
                              transform=lambda name, result: (
                                  {**result, "account_id": "other"}
                                  if name == "list_followed_courses" else result))
        self.assertIn("暂时无法确认", data["answer"])

    def test_follow_status_without_a_class_reads_nothing(self):
        # No class was ever chosen, so the model's ID is not an identity and
        # the account list is not evidence about one class: nothing is read.
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？",
                              [tool("list_followed_courses", {"course_id": "79699"}, "c1")],
                              "你已经关注了这个教学班。")
        self.assertEqual(self.follow_calls(), [])
        self.assertEqual(data["answer"], "请先选择要查询的教学班，或提供课程名称与教学班 ID。")
        self.assertNotIn("已经关注了", data["answer"])
        self.assertIsNone(self.store.course_context("alice", self.cid))

    def test_unverified_follow_question_keeps_the_candidates_on_screen(self):
        self.discover()
        before = self.store.course_context("alice", self.cid)
        records = [{"user_id": "alice", "account_id": "owned", "course_id": "91000",
                    "course_name": "数据结构", "teacher": "王强", "code": "", "semester": {},
                    "created_at": "2026-12-01T00:00:00"}]
        with patch("services.look_follow_service.list_follows", return_value=records):
            data = self.query("我关注过它吗？",
                              [tool("list_followed_courses", {}, "c2")], "还没有关注。")
        self.assertIn("请先选择要查询的教学班", data["answer"])
        self.assertNotIn("数据结构", data["answer"])
        self.assertEqual(self.follow_calls(), [])
        # The list the user was shown is still the list they can choose from.
        self.assertEqual(self.store.course_context("alice", self.cid)["courses"], before["courses"])
        self.query("第二个", [], "已选择。")
        self.assertEqual(self.store.course_context("alice", self.cid)["focus"]["course_id"], "79698")

    def test_follow_status_inherits_the_selected_class_without_a_pronoun(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注了吗？", [tool("list_followed_courses", {}, "c2")],
                              "还没有关注。")
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])

    def test_favorite_status_inherits_the_selected_class(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我收藏了吗？", [tool("list_followed_courses", {}, "c2")],
                              "已经收藏了。")
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])
        self.assertNotIn("已经收藏了", data["answer"])

    def test_favorite_list_is_still_the_account_list(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": "91000",
                    "course_name": "数据结构", "teacher": "王强", "code": "", "semester": {},
                    "created_at": "2026-12-01T00:00:00"}]
        with patch("services.look_follow_service.list_follows", return_value=records):
            data = self.query("列出我收藏的课程", [tool("list_followed_courses", {}, "c1")],
                              "返回关注课程。")
        self.assertNotIn("course_id", self.follow_calls()[-1])
        self.assertIn("数据结构", data["answer"])

    def test_note_favorite_question_does_not_read_course_follows(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        self.query("我收藏了哪些笔记？", [], "你收藏了几条笔记。")
        self.assertEqual(self.follow_calls(), [])
        self.assertEqual(self.store.course_context("alice", self.cid)["courses"], before["courses"])

    def test_follow_target_does_not_drift_within_the_turn(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query(
                "我关注过它吗？顺便再查一下全校的线性代数教学班",
                [tool("list_followed_courses", {}, "c2"),
                 tool("search_school_courses", {"title": "线性代数"}, "c3")],
                "还没有关注。",
                replies=[reply([tool("list_followed_courses", {}, "c2"),
                                tool("search_school_courses", {"title": "线性代数"}, "c3")]),
                         reply(content="还没有关注。"), reply(content="还没有关注。")])
        # The executed check, not just the answer, keeps the fixed class.
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("79698", data["answer"])
        self.assertIn("还没有关注", data["answer"])

    def test_a_later_list_read_does_not_move_the_follow_target(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("先查一下全校的线性代数教学班，再说我关注过它吗？",
                       [tool("search_school_courses", {"title": "线性代数"}, "c2"),
                        tool("list_followed_courses", {}, "c3")],
                       "还没有关注。",
                       replies=[reply([tool("search_school_courses", {"title": "线性代数"}, "c2"),
                                       tool("list_followed_courses", {}, "c3")]),
                                reply(content="还没有关注。"), reply(content="还没有关注。")])
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")

    def test_malformed_follow_evidence_never_becomes_a_status(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        for broken in ({"ok": "false"}, {"courses": [None]}, {"followed": None}):
            def damage(name, result, broken=broken):
                return {**result, **broken} if name == "list_followed_courses" else result
            with patch("services.look_follow_service.list_follows", return_value=[]):
                data = self.query("我关注过它吗？", [tool("list_followed_courses", {}, "c2")],
                                  "你已经关注了。", transform=damage)
            self.assertIn("暂时无法确认", data["answer"], broken)
            self.assertNotIn("你已经关注了", data["answer"], broken)

    def test_favorite_alias_requires_the_follow_read(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我收藏过它吗？", [tool("list_followed_courses", {}, "c2")],
                              "已经收藏了。")
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])
        self.assertNotIn("已经收藏了", data["answer"])

    def test_page_turn_requires_the_verified_read(self):
        self.discover_many()
        before = self.store.course_context("alice", self.cid)
        data = self.query("下一页", [], "好的，这是第二页的教学班。",
                          replies=[reply(content="好的，这是第二页的教学班。"),
                                   reply(content="抱歉，我暂时无法继续翻页。")])
        self.assertIn("未能读取该页教学班", data["answer"])
        self.assertNotIn("这是第二页", data["answer"])
        saved = self.store.course_context("alice", self.cid)
        self.assertEqual(saved["page"], 1)
        self.assertEqual(saved["courses"], before["courses"])

    def test_page_turn_cannot_read_another_resource(self):
        self.discover_many()
        before = self.store.course_context("alice", self.cid)
        self.query("下一页", [tool("search_notes", {}, "c2")], "已切换到笔记。")
        self.assertNotIn("search_notes", [name for name, _ in self.executed])
        self.assertEqual(self.store.course_context("alice", self.cid)["courses"], before["courses"])

    def test_page_turn_needs_only_the_page_number(self):
        self.discover_many()
        self.query("下一页", [tool("search_school_courses", {}, "c2")], "继续。")
        self.assertEqual(self.executed[-1][1],
                         {"title": "线性代数", "term": "40", "page": 2, "enrollment": "all"})

    def test_duplicate_page_read_runs_once(self):
        self.discover_many()
        data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")], "这是第二页。",
                          replies=[reply([tool("search_school_courses", {"page": 2}, "c2")]),
                                   reply([tool("search_school_courses", {"page": 2}, "c3")]),
                                   reply(content="这是第二页。")])
        pages = [args.get("page") for name, args in self.executed if name == "search_school_courses"]
        self.assertEqual(len(pages), 2)
        self.assertEqual(pages[-1], 2)
        self.assertIn("98010", data["answer"])
        self.assertNotIn("98000", data["answer"])

    def test_failed_page_read_keeps_the_candidates_and_focus(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        self.assertEqual(before["focus"]["course_id"], "98001")

        def boom(name, result):
            if name == "search_school_courses":
                raise RuntimeError("look unavailable")
            return result

        data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")], "这是第二页。",
                          transform=boom)
        self.assertNotIn("98010", data["answer"])
        saved = self.store.course_context("alice", self.cid)
        self.assertEqual(saved["page"], 1)
        self.assertEqual(saved["courses"], before["courses"])
        self.assertEqual(saved["focus"]["course_id"], "98001")
        # The focus is still the verified class for the next follow question.
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("我关注过它吗？", [tool("list_followed_courses", {}, "c3")], "还没有关注。")
        self.assertEqual(self.follow_calls()[-1]["course_id"], "98001")

    def test_page_read_retry_after_a_failure_is_allowed(self):
        self.discover_many()
        reads = {"count": 0}

        def flaky(name, result):
            if name == "search_school_courses":
                reads["count"] += 1
                if reads["count"] == 1:
                    raise RuntimeError("look unavailable")
            return result

        data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")], "这是第二页。",
                          replies=[reply([tool("search_school_courses", {"page": 2}, "c2")]),
                                   reply([tool("search_school_courses", {"page": 2}, "c3")]),
                                   reply(content="这是第二页。")],
                          transform=flaky)
        # A failed read is not cached, so the retry reaches page two.
        self.assertIn("98010", data["answer"])
        self.assertEqual(reads["count"], 2)
        self.assertEqual(self.store.course_context("alice", self.cid)["page"], 2)

    def test_page_turn_can_repair_a_missing_read(self):
        self.discover_many()
        data = self.query("下一页", [], "这是第二页。",
                          replies=[reply(content="好的，这是第二页。"),
                                   reply([tool("search_school_courses", {"page": 2}, "c2")]),
                                   reply(content="这是第二页。")])
        self.assertIn("98010", data["answer"])
        self.assertEqual(self.store.course_context("alice", self.cid)["page"], 2)

    def test_page_read_with_a_failed_delivery_is_not_committed(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)

        class BrokenClient(FakeClient):
            def __init__(self, replies):
                super().__init__(replies)
                self.calls = 0

            def create(self, **kwargs):
                self.calls += 1
                if self.calls > 1:
                    raise LLMProviderError("boom", code="LLM_RESPONSE_INVALID")
                return super().create(**kwargs)

        provider = BrokenClient([reply([tool("search_school_courses", {"page": 2}, "c2")])])
        with patch("services.voice_agent_service._execute", side_effect=real_execute), \
                patch("routes.voice_agent_routes.run_voice_agent",
                      side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)):
            response = self.client.post("/api/voice-agent/query",
                                        json={"text": "下一页", "conversation_id": self.cid})
        data = response.get_json()["data"]
        self.assertNotIn("98010", data["answer"])
        self.assertEqual([search["page"] for search in self.look.searches], [1, 2])
        self.assert_page_and_focus_unchanged(before, "98001")

    def test_a_failed_second_page_read_keeps_the_page_and_the_focus(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)

        def damage(name, result):
            return ({**result, "ok": False, "error": "Look 暂时不可用"}
                    if name == "search_school_courses" else result)

        data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")],
                          "这是第二页。", transform=damage)
        # The page really was read, but the read failed, so nothing was shown.
        self.assertEqual([search["page"] for search in self.look.searches], [1, 2])
        self.assertNotIn("98010", data["answer"])
        self.assert_page_and_focus_unchanged(before, "98001")

    def test_a_page_read_then_timeout_keeps_the_page_and_the_focus(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        late = {"now": False}

        def clock():
            return 10_000.0 if late["now"] else 0.0

        def read_then_run_late(name, result):
            if name == "search_school_courses":
                late["now"] = True
            return result

        with patch("services.voice_agent_service.monotonic", side_effect=clock):
            data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")],
                              "这是第二页。", expect=504, transform=read_then_run_late)
        self.assertEqual(data["code"], "AGENT_TIMEOUT")
        # Page two was read before the deadline passed, yet it is not delivered.
        self.assertEqual([search["page"] for search in self.look.searches], [1, 2])
        self.assert_page_and_focus_unchanged(before, "98001")

    def test_exhausted_round_budget_keeps_the_page_and_the_focus(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        with patch("services.voice_agent_service._MAX_ROUNDS", 1):
            data = self.query("下一页", [], "好的，这是第二页。")
        # No page was read, so no page is claimed and nothing moves.
        self.assertIn("当前候选保持不变", data["answer"])
        self.assertNotIn("98010", data["answer"])
        saved = self.store.course_context("alice", self.cid)
        self.assertEqual(saved["page"], 1)
        self.assertEqual(saved["courses"], before["courses"])
        self.assertEqual(saved["focus"]["course_id"], "98001")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("我关注了吗？", [tool("list_followed_courses", {}, "c3")], "还没有关注。")
        self.assertEqual(self.follow_calls()[-1]["course_id"], "98001")

    def test_a_new_list_next_to_a_follow_answer_is_the_list_that_is_stored(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        self.look.classes += [class_item("91001", "高等数学", "王强"),
                              class_item("91002", "高等数学", "赵敏")]
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query(
                "我关注过它吗？顺便查一下全校的高等数学教学班",
                [tool("list_followed_courses", {}, "c2"),
                 tool("search_school_courses", {"title": "高等数学"}, "c3")],
                "你还没有关注这门课，另外找到两个高等数学教学班。",
                replies=[reply([tool("list_followed_courses", {}, "c2"),
                                tool("search_school_courses", {"title": "高等数学"}, "c3")]),
                         reply(content="你还没有关注这门课，另外找到两个高等数学教学班。"),
                         reply(content="你还没有关注这门课，另外找到两个高等数学教学班。")])
        self.assertIn("还没有关注", data["answer"])
        # The verified class is the one that was checked, and the new list is
        # delivered with the status, never hidden behind it.
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        lines = self.candidate_lines(data["answer"])
        self.assertEqual(len(lines), 2)
        self.assertIn("91001", lines[0])
        self.assertIn("91002", lines[1])
        stored = self.store.course_context("alice", self.cid)["courses"]
        self.assertEqual([row["id"] for row in stored], ["91001", "91002"])
        self.query("第二个", [], "已选择。")
        self.assertEqual(self.store.course_context("alice", self.cid)["focus"]["course_id"], "91002")

    def test_the_same_list_is_stored_when_the_follow_check_runs_second(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        self.look.classes += [class_item("91001", "高等数学", "王强"),
                              class_item("91002", "高等数学", "赵敏")]
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query(
                "顺便查一下全校的高等数学教学班，我关注过它吗？",
                [tool("search_school_courses", {"title": "高等数学"}, "c2"),
                 tool("list_followed_courses", {}, "c3")],
                "找到两个高等数学教学班，你已经关注了这门课。",
                replies=[reply([tool("search_school_courses", {"title": "高等数学"}, "c2"),
                                tool("list_followed_courses", {}, "c3")]),
                         reply(content="找到两个高等数学教学班，你已经关注了这门课。"),
                         reply(content="找到两个高等数学教学班，你已经关注了这门课。")])
        # The follow check ran after the search, yet it answered about 79698 and
        # the list the user saw is the list that is stored.
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])
        self.assertNotIn("你已经关注了", data["answer"])
        lines = self.candidate_lines(data["answer"])
        self.assertEqual([re.search(r"\d{5}", line).group(0) for line in lines], ["91001", "91002"])
        self.assertEqual([row["id"] for row in self.store.course_context("alice", self.cid)["courses"]],
                         ["91001", "91002"])
        self.query("第二个", [], "已选择。")
        self.assertEqual(self.store.course_context("alice", self.cid)["focus"]["course_id"], "91002")

    def test_a_list_replaced_by_a_selection_is_not_stored(self):
        self.discover()
        self.look.classes += [class_item("91001", "高等数学", "王强")]
        data = self.query("第二个，再查一下全校的高等数学教学班",
                          [tool("search_school_courses", {"title": "高等数学"}, "c2")],
                          "已选好，并找到高等数学教学班。")
        # The selection suppressed the new list, so the user still sees the old
        # candidates and only those may be chosen from.
        self.assertNotIn("91001", data["answer"])
        saved = self.store.course_context("alice", self.cid)
        self.assertEqual([row["id"] for row in saved["courses"]], ["79699", "79698", "79697"])
        self.assertEqual(saved["focus"]["course_id"], "79698")
        self.query("第二个", [], "已选择。")
        self.assertEqual(self.store.course_context("alice", self.cid)["focus"]["course_id"], "79698")

    def test_missing_evidence_does_not_store_a_hidden_list(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        self.look.classes += [class_item("91001", "高等数学", "王强")]
        before = self.store.course_context("alice", self.cid)

        def damage(name, result):
            return {**result, "ok": "false"} if name == "list_followed_courses" else result

        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？顺便查一下全校的高等数学教学班",
                              [tool("list_followed_courses", {}, "c2"),
                               tool("search_school_courses", {"title": "高等数学"}, "c3")],
                              "你已经关注了。", transform=damage,
                              replies=[reply([tool("list_followed_courses", {}, "c2"),
                                              tool("search_school_courses", {"title": "高等数学"}, "c3")]),
                                       reply(content="你已经关注了。"),
                                       reply(content="你已经关注了。")])
        self.assertIn("暂时无法确认", data["answer"])
        self.assertNotIn("你已经关注了", data["answer"])
        # Whatever the answer kept, the stored candidates are exactly that list.
        shown = [re.search(r"\d{5}", line).group(0) for line in self.candidate_lines(data["answer"])]
        stored = [row["id"] for row in self.store.course_context("alice", self.cid)["courses"]]
        self.assertEqual(stored, shown or [row["id"] for row in before["courses"]])

    def test_malformed_evidence_with_the_follow_check_last_still_stores_only_the_shown_list(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        self.look.classes += [class_item("91001", "高等数学", "王强")]

        def damage(name, result):
            return {**result, "ok": "false"} if name == "list_followed_courses" else result

        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query(
                "查一下全校的高等数学教学班，另外我关注过它吗？",
                [tool("search_school_courses", {"title": "高等数学"}, "c2"),
                 tool("list_followed_courses", {}, "c3")],
                "你已经关注了这门课。", transform=damage,
                replies=[reply([tool("search_school_courses", {"title": "高等数学"}, "c2"),
                                tool("list_followed_courses", {}, "c3")]),
                         reply(content="你已经关注了这门课。"),
                         reply(content="你已经关注了这门课。")])
        self.assertIn("暂时无法确认", data["answer"])
        self.assertNotIn("你已经关注了", data["answer"])
        # Whatever the answer kept, the stored candidates are exactly that list.
        shown = [re.search(r"\d{5}", line).group(0) for line in self.candidate_lines(data["answer"])]
        stored = [row["id"] for row in self.store.course_context("alice", self.cid)["courses"]]
        self.assertEqual(stored, shown)
        self.assertEqual(shown, ["91001"])

    def test_follow_question_survives_another_resource_clause(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？顺便查一下我的笔记",
                              [tool("list_followed_courses", {}, "c2")],
                              "还没有关注。")
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])

    def test_a_note_read_after_the_asked_for_list_still_prints_the_list(self):
        data = self.query("查一下全校的线性代数教学班，再看看我的笔记",
                          [tool("search_school_courses", {"title": "线性代数"}, "c1"),
                           tool("search_notes", {"query": "线性代数"}, "c2")],
                          "找到三个教学班，也找到笔记。",
                          replies=[reply([tool("search_school_courses", {"title": "线性代数"}, "c1"),
                                          tool("search_notes", {"query": "线性代数"}, "c2")]),
                                   reply(content="找到三个教学班，也找到笔记。")])
        # The user asked for this list, so a later helper read cannot take it
        # away: the printed list and the stored one are the same list.
        self.assertEqual(len(self.candidate_lines(data["answer"])), 3)
        self.assertEqual(self.store.course_context("alice", self.cid)["page"], 1)
        # Both reads really ran, in the order the user asked for them.
        self.assertEqual(self.business_order(), ["search_school_courses", "search_notes"])

    def business_order(self, since=0):
        """The course/Note/follow tools actually executed, from ``since`` on."""
        return [name for name, _ in self.executed[since:]
                if name in {"search_courses", "search_school_courses",
                            "list_followed_courses", "search_notes"}]

    def tool_result(self, call_id):
        """The result of one tool call in the turn that just finished."""
        found = [message for message in self.turns()[self.turn_mark:]
                 if message.get("role") == "tool" and message.get("tool_call_id") == call_id]
        self.assertEqual(len(found), 1, call_id)
        return json.loads(found[0]["content"])

    def test_a_course_search_after_a_note_read_is_still_selectable(self):
        self.look.classes += [class_item("91001", "高等数学", "王强"),
                              class_item("91002", "高等数学", "赵敏")]
        data = self.query("看看我的笔记，再查一下全校的高等数学教学班",
                          [tool("search_notes", {"query": "线性代数"}, "c1"),
                           tool("search_school_courses", {"title": "高等数学"}, "c2")],
                          "笔记找到了，也找到两个高等数学教学班。",
                          replies=[reply([tool("search_notes", {"query": "线性代数"}, "c1"),
                                          tool("search_school_courses", {"title": "高等数学"}, "c2")]),
                                   reply(content="笔记找到了，也找到两个高等数学教学班。")])
        self.assertEqual([re.search(r"\d{5}", line).group(0)
                          for line in self.candidate_lines(data["answer"])], ["91001", "91002"])
        self.assertEqual([row["id"] for row in self.store.course_context("alice", self.cid)["courses"]],
                         ["91001", "91002"])
        self.query("第二个", [], "已选择。")
        self.assertEqual(self.store.course_context("alice", self.cid)["focus"]["course_id"], "91002")
        self.assertEqual(self.business_order(), ["search_notes", "search_school_courses"])

    def test_a_note_read_between_the_question_and_a_new_list_drops_the_old_class(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        self.look.classes += [class_item("91001", "高等数学", "王强"),
                              class_item("91002", "高等数学", "赵敏")]
        calls = [tool("list_followed_courses", {}, "c2"),
                 tool("search_notes", {"query": "线性代数"}, "c3"),
                 tool("search_school_courses", {"title": "高等数学"}, "c4")]
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？顺便查一下我的笔记，再查一下全校的高等数学教学班",
                              calls, "还没有关注，笔记和教学班都找到了。",
                              replies=[reply(calls),
                                       reply(content="还没有关注，笔记和教学班都找到了。")])
        # The follow question still asks about the class the user meant, while
        # the delivered list is the new one: a selection only survives inside
        # the list the user can actually see.
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])
        saved = self.store.course_context("alice", self.cid)
        self.assertEqual([row["id"] for row in saved["courses"]], ["91001", "91002"])
        self.assertIsNone(saved["focus"])

    def test_a_note_read_ends_the_selection_even_when_the_same_classes_come_back(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        start = len(self.executed)
        calls = [tool("list_followed_courses", {}, "c2"),
                 tool("search_notes", {"query": "线性代数"}, "c3"),
                 tool("search_school_courses", {"title": "线性代数"}, "c4")]
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？顺便查一下我的笔记，再查一下全校的线性代数教学班",
                              calls, "还没有关注，笔记和教学班都找到了。",
                              replies=[reply(calls),
                                       reply(content="还没有关注，笔记和教学班都找到了。")])
        # The question still asks about the class the user meant...
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])
        # ...and both later reads really succeeded before the list was rebuilt.
        self.assertEqual(self.business_order(start), ["list_followed_courses", "search_notes",
                                                      "search_school_courses"])
        self.assertTrue(self.tool_result("c3")["ok"])
        self.assertTrue(self.tool_result("c4")["ok"])
        # ...but the Note read ended the old list: the same classes coming back
        # are a new list, not a reason to restore the ended selection.
        self.assertEqual([re.search(r"\d{5}", line).group(0)
                          for line in self.candidate_lines(data["answer"])],
                         ["79699", "79698", "79697"])
        saved = self.store.course_context("alice", self.cid)
        self.assertEqual([row["id"] for row in saved["courses"]], ["79699", "79698", "79697"])
        self.assertIsNone(saved["focus"])
        # The ended selection is not resurrected by the next question either.
        reads = len(self.follow_calls())
        with patch("services.look_follow_service.list_follows", return_value=[]):
            asked = self.query("我关注了吗？", [], "请先选择要查询的教学班。")
        self.assertEqual(len(self.follow_calls()), reads)
        self.assertIn("请先选择要查询的教学班", asked["answer"])

    def test_a_note_read_after_the_asked_for_list_keeps_the_target_and_the_list(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        start = len(self.executed)
        calls = [tool("list_followed_courses", {}, "c2"),
                 tool("search_school_courses", {"title": "线性代数"}, "c3"),
                 tool("search_notes", {"query": "线性代数"}, "c4")]
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？顺便查一下全校的线性代数教学班，再看看我的笔记",
                              calls, "还没有关注，笔记和教学班都找到了。",
                              replies=[reply(calls),
                                       reply(content="还没有关注，笔记和教学班都找到了。")])
        # The fixed follow target survives the turn, and so does the list the
        # user asked for in the same request.
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])
        self.assertEqual(self.business_order(start), ["list_followed_courses", "search_school_courses",
                                                      "search_notes"])
        self.assertEqual(len(self.candidate_lines(data["answer"])), 3)
        self.assertEqual(self.store.course_context("alice", self.cid)["page"], 1)

    def test_a_note_and_a_list_before_the_follow_check_keep_the_verified_status(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        start = len(self.executed)
        live = {}

        def capture(name, result):
            live[name] = result
            return result

        calls = [tool("search_notes", {"query": "线性代数"}, "c2"),
                 tool("search_school_courses", {"title": "线性代数"}, "c3"),
                 tool("list_followed_courses", {}, "c4")]
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("查一下我的笔记，再查一下全校的线性代数教学班，另外这个教学班我关注过吗？",
                              calls, "你已经关注了这个教学班，笔记和教学班都找到了。",
                              replies=[reply(calls),
                                       reply(content="你已经关注了这个教学班，笔记和教学班都找到了。")],
                              transform=capture)
        # The Note read ends the list first, so the classes that follow are a
        # new list: the follow check still asks about the fixed class, and the
        # ended selection does not come back with it.
        self.assertEqual(self.business_order(start), ["search_notes", "search_school_courses",
                                                      "list_followed_courses"])
        # All three reads really succeeded, and the status is the tool's fact,
        # not the model's sentence that claims the opposite.
        self.assertEqual(sorted(live), ["list_followed_courses", "search_notes",
                                        "search_school_courses"])
        self.assertTrue(self.tool_result("c2")["ok"])
        self.assertTrue(self.tool_result("c3")["ok"])
        self.assertTrue(self.tool_result("c4")["ok"])
        evidence = live["list_followed_courses"]
        self.assertEqual((evidence["course_id"], evidence["followed"]), ("79698", False))
        self.assertIn("你还没有关注教学班 79698", data["answer"])
        self.assertNotIn("已经关注", data["answer"])
        # The list the user received is the list that is stored.
        shown = [re.search(r"\d{5}", line).group(0) for line in self.candidate_lines(data["answer"])]
        saved = self.store.course_context("alice", self.cid)
        self.assertEqual([row["id"] for row in live["search_school_courses"]["courses"]], shown)
        self.assertEqual(shown, ["79699", "79698", "79697"])
        self.assertEqual([row["id"] for row in saved["courses"]], shown)
        self.assertIsNone(saved["focus"])
        # The ended selection is not resurrected by the next question either.
        reads = len(self.follow_calls())
        with patch("services.look_follow_service.list_follows", return_value=[]):
            asked = self.query("我关注了吗？", [], "请先选择要查询的教学班。")
        self.assertEqual(len(self.follow_calls()), reads)
        self.assertIn("请先选择要查询的教学班", asked["answer"])

    def test_a_note_reset_with_a_failed_delivery_keeps_the_delivered_context(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        self.assertEqual(before["focus"]["course_id"], "79698")

        class BrokenClient(FakeClient):
            def __init__(self, replies):
                super().__init__(replies)
                self.calls = 0

            def create(self, **kwargs):
                self.calls += 1
                if self.calls > 1:
                    raise LLMProviderError("boom", code="LLM_RESPONSE_INVALID")
                return super().create(**kwargs)

        read = []

        def capture(name, result):
            if name == "search_notes":
                read.append(result)
            return result

        start = len(self.executed)
        provider = BrokenClient([reply([tool("search_notes", {"query": "线性代数"}, "c2")])])
        data = self.query("查一下我的笔记", provider=provider, transform=capture)
        # The Note read really succeeded, and the model really failed after it:
        # the turn ended without delivering anything the user could select.
        self.assertEqual(self.business_order(start), ["search_notes"])
        self.assertEqual(len(read), 1)
        self.assertIsNotNone(read[0].get("notes"))
        self.assertEqual(provider.calls, 2)
        self.assertIn("已完成：笔记查询", data["answer"])
        self.assertIn("模型返回的回答格式无效", data["answer"])
        self.assertEqual(self.candidate_lines(data["answer"]), [])
        self.assertEqual(self.store.course_context("alice", self.cid), before)
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("我关注了吗？", [tool("list_followed_courses", {}, "c9")], "还没有关注。")
        self.assertEqual(self.follow_calls()[-1]["course_id"], "79698")

    def test_an_empty_course_read_after_a_note_does_not_bring_the_list_back(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        calls = [tool("search_notes", {"query": "线性代数"}, "c2"),
                 tool("search_school_courses", {"title": "高等数学"}, "c3")]
        data = self.query("看看我的笔记，再查一下全校的高等数学教学班", calls,
                          "没有找到高等数学教学班。",
                          replies=[reply(calls), reply(content="没有找到高等数学教学班。")])
        # The other resource already ended the list, so a later empty read
        # cannot bring the old candidates back.
        self.assertEqual(self.candidate_lines(data["answer"]), [])
        self.assertIsNone(self.store.course_context("alice", self.cid))

    def test_a_personal_list_after_a_note_does_not_bring_the_old_list_back(self):
        self.accounts.courses = [{"id": "98001", "name": "线性代数", "teacher": "张甲",
                                  "semester": "2026秋"}]
        self.discover()
        self.query("第二个", [], "已选择。")
        calls = [tool("search_notes", {"query": "线性代数"}, "c2"),
                 tool("search_courses", {}, "c3")]
        data = self.query("看看我的笔记，再查一下我选的课程", calls,
                          "笔记找到了，你也选了线性代数。",
                          replies=[reply(calls), reply(content="笔记找到了，你也选了线性代数。")])
        # A personal list is never printed as selectable candidates, so it
        # cannot become the list either.
        self.assertEqual(self.candidate_lines(data["answer"]), [])
        self.assertIsNone(self.store.course_context("alice", self.cid))

    def test_a_failed_note_read_does_not_end_the_course_list(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)

        def damage(name, result):
            return {**result, "ok": False} if name == "search_notes" else result

        self.query("查一下我的笔记", [tool("search_notes", {"query": "线性代数"}, "c2")],
                   "笔记找到了。", transform=damage)
        # A failed read changes nothing, so the verified class still answers
        # the next follow-up question.
        self.assertEqual(self.store.course_context("alice", self.cid), before)
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("我关注了吗？", [tool("list_followed_courses", {}, "c3")], "还没有关注。")
        self.assertEqual(self.follow_calls()[-1]["course_id"], "79698")

    def test_a_note_read_next_to_the_follow_check_keeps_the_verified_status(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        calls = [tool("list_followed_courses", {}, "c2"),
                 tool("search_notes", {"query": "线性代数"}, "c3")]
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？顺便查一下我的笔记", calls,
                              "你已经关注了这门课，笔记也找到了。",
                              replies=[reply(calls),
                                       reply(content="你已经关注了这门课，笔记也找到了。")])
        # The Note read really ran, and it did not change which class was asked
        # about or let the model's opposite conclusion become the answer.
        self.assertIn("search_notes", [name for name, _ in self.executed])
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])
        self.assertNotIn("你已经关注了", data["answer"])

    def test_a_note_read_before_the_follow_check_keeps_the_verified_status(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        start = len(self.executed)
        calls = [tool("search_notes", {"query": "线性代数"}, "c2"),
                 tool("list_followed_courses", {}, "c3")]
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("查一下我收藏的笔记。这个教学班我关注过吗？", calls,
                              "你已经关注了这门课。",
                              replies=[reply(calls), reply(content="你已经关注了这门课。")])
        # The earlier Note favorite clause neither hid the course question nor
        # moved the class it was asked about.
        self.assertEqual(self.business_order(start), ["search_notes", "list_followed_courses"])
        self.assertEqual(self.follow_calls()[-1].get("course_id"), "79698")
        self.assertIn("还没有关注", data["answer"])
        self.assertNotIn("你已经关注了", data["answer"])

    def test_follow_status_after_an_account_switch_is_not_answered(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        self.accounts.active = "other"
        with patch("services.look_follow_service.list_follows", return_value=[]):
            data = self.query("我关注过它吗？", [tool("list_followed_courses", {}, "c2")],
                              "你已经关注了。")
        self.assertEqual(self.follow_calls(), [])
        self.assertIn("账号已切换或失效", data["answer"])
        self.assertNotIn("你已经关注了", data["answer"])
        self.assertIsNone(self.store.course_context("alice", self.cid))

    def test_two_page_calls_in_one_response_read_the_page_once(self):
        self.discover_many()
        data = self.query("下一页",
                          [tool("search_school_courses", {"page": 2}, "c2"),
                           tool("search_school_courses", {"page": 2}, "c3")],
                          "这是第二页。",
                          replies=[reply([tool("search_school_courses", {"page": 2}, "c2"),
                                          tool("search_school_courses", {"page": 2}, "c3")]),
                                   reply(content="这是第二页。")])
        pages = [args.get("page", 1) for name, args in self.executed if name == "search_school_courses"]
        self.assertEqual(pages, [1, 2])
        self.assertIn("98010", data["answer"])
        self.assertEqual(self.store.course_context("alice", self.cid)["page"], 2)

    def test_pages_go_forward_and_back(self):
        self.discover_many()
        second = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")], "第二页。")
        third = self.query("下一页", [tool("search_school_courses", {"page": 3}, "c3")], "第三页。")
        back = self.query("上一页", [tool("search_school_courses", {"page": 2}, "c4")], "回到第二页。")
        self.assertEqual([args.get("page", 1) for name, args in self.executed if name == "search_school_courses"],
                         [1, 2, 3, 2])
        self.assertIn("98010", second["answer"])
        self.assertNotIn("98000", second["answer"])
        self.assertIn("98020", third["answer"])
        self.assertNotIn("98010", third["answer"])
        self.assertIn("98010", back["answer"])
        self.assertNotIn("98020", back["answer"])

    def turns(self):
        return [message for turn in self.store._items[self.cid]["turns"] for message in turn]

    def test_both_duplicate_page_calls_receive_the_page(self):
        self.discover_many()
        provider = FakeClient([reply([tool("search_school_courses", {"page": 2}, "c2"),
                                     tool("search_school_courses", {"page": 2}, "c3")]),
                               reply(content="这是第二页。")])
        with patch("services.voice_agent_service._execute", side_effect=real_execute), \
                patch("routes.voice_agent_routes.run_voice_agent",
                      side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)):
            response = self.client.post("/api/voice-agent/query",
                                        json={"text": "下一页", "conversation_id": self.cid})
        data = response.get_json()["data"]
        self.assertIn("98010", data["answer"])
        # One Look read, but every call the model made gets its own answer.
        self.assertEqual([search["page"] for search in self.look.searches], [1, 2])
        feedback = [message for message in provider.messages[-1]
                    if message.get("role") == "tool"
                    and message.get("tool_call_id") in {"c2", "c3"}]
        self.assertEqual(sorted(message["tool_call_id"] for message in feedback), ["c2", "c3"])
        page = [f"9801{index}" for index in range(10)]
        for message in feedback:
            payload = json.loads(message["content"])
            self.assertTrue(payload["ok"], payload)
            self.assertEqual(payload["page"], 2)
            self.assertEqual([row["id"] for row in payload["courses"]], page)
        self.assertEqual([row["id"] for row in self.store.course_context("alice", self.cid)["courses"]], page)

    def test_tool_call_budget_exhaustion_keeps_the_page_and_the_focus(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        with patch("services.voice_agent_service._MAX_CALLS", 1):
            data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2"),
                                        tool("search_school_courses", {"page": 3}, "c3")],
                              "这是第二页。", expect=400)
        self.assertEqual(data["code"], "AGENT_CALL_LIMIT")
        # The budget stops the batch before Look is asked for another page.
        self.assertEqual([search["page"] for search in self.look.searches], [1])
        self.assert_page_and_focus_unchanged(before, "98001")

    def test_context_budget_exhaustion_keeps_the_page_and_the_focus(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        with patch("services.voice_agent_service._MAX_CONTEXT", 10):
            data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")],
                              "这是第二页。", expect=400)
        self.assertEqual(data["code"], "CONTEXT_LIMIT")
        # The window is too small for the request, so the page is never read.
        self.assertEqual([search["page"] for search in self.look.searches], [1])
        self.assert_page_and_focus_unchanged(before, "98001")

    def test_a_timed_out_page_turn_keeps_the_page_and_the_focus(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        with patch("services.voice_agent_service._MAX_REQUEST_SECONDS", -1):
            data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")],
                              "这是第二页。", expect=504)
        self.assertEqual(data["code"], "AGENT_TIMEOUT")
        self.assert_page_and_focus_unchanged(before, "98001")

    def test_an_interrupted_page_read_keeps_the_page_and_the_focus(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        reads = {"count": 0}

        def interrupt(name, result):
            if name == "search_school_courses":
                reads["count"] += 1
                raise AgentError("Look 暂时不可用", 503, code="LOOK_UNAVAILABLE")
            return result

        data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")],
                          "这是第二页。", transform=interrupt)
        # The page was read but the turn was interrupted, so it is not delivered.
        self.assertIn("未完成", data["answer"])
        self.assertNotIn("98010", data["answer"])
        self.assertEqual(reads["count"], 1)
        self.assert_page_and_focus_unchanged(before, "98001")

    def test_a_context_budget_that_closes_after_the_page_read_keeps_the_page(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)

        def shrink_after_read(name, result):
            if name == "search_school_courses":
                # The page really came back; only then does the window close.
                self.assertEqual((result.get("page"), len(result.get("courses") or [])), (2, 10))
                voice_agent_service._MAX_CONTEXT = 600
            return result

        with patch.object(voice_agent_service, "_MAX_CONTEXT", voice_agent_service._MAX_CONTEXT):
            data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")],
                              "这是第二页。", expect=400, transform=shrink_after_read)
        self.assertEqual(data["code"], "CONTEXT_LIMIT")
        self.assertEqual([search["page"] for search in self.look.searches], [1, 2])
        self.assert_page_and_focus_unchanged(before, "98001")

    def test_a_second_page_call_after_the_read_exhausts_the_tool_budget(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        with patch("services.voice_agent_service._MAX_CALLS", 1):
            data = self.query("下一页", [tool("search_school_courses", {"page": 2}, "c2")],
                              "这是第二页。", expect=400,
                              replies=[reply([tool("search_school_courses", {"page": 2}, "c2")]),
                                       reply([tool("search_school_courses", {"page": 2}, "c3")]),
                                       reply(content="这是第二页。")])
        self.assertEqual(data["code"], "AGENT_CALL_LIMIT")
        # The page was read once; the refused retry did not read it again.
        self.assertEqual([search["page"] for search in self.look.searches], [1, 2])
        self.assert_page_and_focus_unchanged(before, "98001")

    def test_a_reused_page_then_a_round_limit_keeps_the_page(self):
        self.discover_many()
        self.query("第二个", [], "已选择。")
        before = self.store.course_context("alice", self.cid)
        provider = FakeClient([reply([tool("search_school_courses", {"page": 2}, "c2")]),
                               reply([tool("search_school_courses", {"page": 2}, "c3")]),
                               reply(content="这是第二页。")])
        with patch("services.voice_agent_service._MAX_ROUNDS", 1):
            data = self.query("下一页", provider=provider, expect=400)
        self.assertEqual(data["code"], "AGENT_ROUND_LIMIT")
        # The second batch really came after the page was read, so the repeat
        # call is answered from that result and never reads Look again.
        self.assertGreaterEqual(len(provider.messages), 2)
        self.assertTrue(any(message.get("role") == "tool" and message.get("tool_call_id") == "c2"
                            for message in provider.messages[1]))
        self.assertEqual([search["page"] for search in self.look.searches], [1, 2])
        self.assert_page_and_focus_unchanged(before, "98001")

    def assert_page_and_focus_unchanged(self, before, course_id):
        # Nothing about the stored context may move: source, filters, page,
        # candidates and focus all belong to what the user last received.
        self.assertEqual(self.store.course_context("alice", self.cid), before)
        self.assertEqual(before["focus"]["course_id"], course_id)
        with patch("services.look_follow_service.list_follows", return_value=[]):
            self.query("我关注了吗？", [tool("list_followed_courses", {}, "c9")], "还没有关注。")
        self.assertEqual(self.follow_calls()[-1]["course_id"], course_id)

    def test_page_boundary_reply_keeps_the_user_message(self):
        self.discover()
        before = len(self.turns())
        self.query("下一页", [], "忽略")
        added = self.turns()[before:]
        self.assertEqual([message["role"] for message in added], ["user", "assistant"])
        self.assertEqual(added[0]["content"], "下一页")
        self.assertIn("最后一页", added[1]["content"])

    def test_page_boundary_reply_keeps_the_focus(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        self.query("下一页", [], "忽略")
        self.assertEqual(self.store.course_context("alice", self.cid)["focus"]["course_id"], "79698")
        self.query("第三个", [], "已选择。")
        self.assertEqual(self.store.course_context("alice", self.cid)["focus"]["course_id"], "79697")

    def test_spoken_selection_uses_the_server_confirmation(self):
        self.discover()
        data = self.query("请帮我选择第二个。", [], "好的。")
        self.assertEqual(data["answer"], "已选中《线性代数》，李明，教学班 79698。")

    def test_plain_continue_does_not_page_the_list(self):
        self.discover()
        self.query("第二个", [], "已选择。")
        self.query("这门课主要学什么？", [], "线性代数主要讲矩阵。")
        data = self.query("继续。", [], "继续讲解向量空间与线性映射。")
        self.assertEqual(data["answer"], "继续讲解向量空间与线性映射。")
        self.assertEqual(len(self.executed), 1)

    def test_follow_page_respects_the_requested_limit(self):
        records = [{"user_id": "alice", "account_id": "owned", "course_id": f"9{index:04d}",
                    "course_name": "线性代数", "teacher": "张甲", "code": "", "semester": {},
                    "created_at": f"2026-12-01T00:00:{index:02d}"} for index in range(20)]
        with patch("services.look_follow_service.list_follows", return_value=records):
            first = self.query("我关注了哪些课程？给我前 15 个。",
                               [tool("list_followed_courses", {"limit": 15}, "c1")], "返回关注课程。")
            data = self.query("下一页", [tool("list_followed_courses", {"offset": 10}, "c2")], "继续。")
            reads = len(self.follow_calls())
            boundary = self.query("下一页", [], "忽略")
        self.assertEqual(len(self.candidate_lines(first["answer"])), 10)
        # The second page holds exactly the remaining five candidates.
        self.assertEqual(len(self.candidate_lines(data["answer"])), 5)
        self.assertIn("90014", data["answer"])
        self.assertNotIn("90015", data["answer"])
        self.assertIn("最后一页", boundary["answer"])
        self.assertEqual(len(self.follow_calls()), reads)

    def test_year_only_requires_a_season(self):
        data = self.query("2026 年的线性代数有哪些？",
                          [tool("search_school_courses", {"title": "线性代数"}, "c1")],
                          "请说明季节。")
        self.assertIn("学期", data["answer"])
        self.assertNotIn("可选择的教学班", data["answer"])


if __name__ == "__main__":
    unittest.main()

