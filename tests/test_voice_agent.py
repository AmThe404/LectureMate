import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from datetime import datetime
from zoneinfo import ZoneInfo

from services.voice_agent_service import AgentError, _execute, _lecture_time_queries, run_voice_agent


def tool(name, args, call_id="call_1"):
    return SimpleNamespace(type="function", id=call_id,
                           function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def reply(calls=None, content=None):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=calls, content=content))])


class FakeClient:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.messages = []
        self.tools = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        self.messages.append(kwargs["messages"][:])
        self.tools.append(kwargs.get("tools"))
        return next(self.replies)


class Accounts:
    def get_active_account(self, user):
        return {"id": "owned"}

    def get_owned_account(self, user, account):
        if user != "alice" or account != "owned":
            from services.tongji_account_service import AccountNotFoundError
            raise AccountNotFoundError()
        return {"id": account}

    def get_courses(self, user, account):
        self.get_owned_account(user, account)
        return [{"id": "course_1", "name": "软件工程", "teacher": "张老师"},
                {"id": "course_2", "name": "软件工程", "teacher": "李老师"}]

    def call(self, user, account, operation):
        self.get_owned_account(user, account)
        return operation(SimpleNamespace(
            get_lectures=lambda course: [
                {"id": "lecture_1", "title": "第一讲", "sequence_label": "2026-10-1",
                 "date": "2026-10-10", "start_time": "13:30:42", "end_time": "14:15:42"}],
            # The catalog has no such class, so the shared resolver refuses it the
            # same way the application does for an unreadable teaching class.
            get_search_course=lambda course_id, timeout=None: {}))


class VoiceAgentTests(unittest.TestCase):
    def setUp(self):
        self.patches = [patch("services.voice_agent_service.get_tongji_account_service", return_value=Accounts()),
                        patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                            base_url="https://api.deepseek.com", api_key="mock", model="deepseek-chat"))]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_multistep_live_query_and_duplicate_names(self):
        client = FakeClient([reply([tool("search_courses", {"query": "软件工程"})]),
                             reply([tool("list_lectures", {"account_id": "owned", "course_id": "course_1"}, "call_2")]),
                             reply(content="有两门同名课程；请确认教师。课次顺序不能证明最近一节。")])
        answer = run_voice_agent("找软件工程最近一节", "alice", client)
        self.assertIn("请确认", answer)
        courses = json.loads(client.messages[1][-1]["content"])
        self.assertEqual(courses["total"], 2)
        self.assertEqual(courses["source"], "live_look")
        lectures = json.loads(client.messages[2][-1]["content"])
        self.assertEqual(lectures["temporal_queries"]["most_recent_past"]["date"], "2026-10-10")
        self.assertEqual(lectures["lectures"][0]["id"], "lecture_1")
        self.assertEqual(lectures["lectures"][0]["title"], "第一讲")
        self.assertEqual(lectures["lectures"][0]["date"], "2026-10-10")
        self.assertEqual(lectures["lectures"][0]["start_time"], "13:30:42")
        self.assertEqual(lectures["lectures"][0]["end_time"], "14:15:42")
        self.assertTrue(all(messages[0]["content"] == client.messages[0][0]["content"] for messages in client.messages))
        self.assertIn("当前时间（Asia/Shanghai）", client.messages[0][0]["content"])
        self.assertIn("用户要求不要表格时不用表格", client.messages[0][0]["content"])
        self.assertIn("内部资源 ID 用于工具定位，普通回答不主动展示", client.messages[0][0]["content"])

    def test_lecture_time_queries_sort_actual_starts_and_handle_boundaries(self):
        now = datetime.fromisoformat("2026-10-16T08:00:00+08:00")
        lectures = [
            {"id": "late-day", "title": "同日第二节", "date": "2026-10-16", "start_time": "10:00:00"},
            {"id": "future", "title": "未来课", "date": "2026-10-17", "start_time": "08:00:00"},
            {"id": "exact", "title": "恰好开始", "date": "2026-10-16", "start_time": "08:00:00"},
            {"id": "earlier", "title": "同日第一节", "date": "2026-10-16", "start_time": "07:00:00"},
        ]
        result = _lecture_time_queries(lectures, now)
        self.assertEqual(result["most_recent_past"]["title"], "恰好开始")
        self.assertEqual(result["next_upcoming"]["title"], "同日第二节")
        self.assertEqual(result["last_scheduled"]["title"], "未来课")

    def test_lecture_time_queries_all_past_all_future_and_invalid_times(self):
        now = datetime(2026, 10, 16, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
        all_past = _lecture_time_queries([
            {"title": "昨日上午", "date": "2026-10-15", "start_time": "09:00"},
            {"title": "昨日下午", "date": "2026-10-15", "start_time": "14:00"},
        ], now)
        self.assertEqual(all_past["most_recent_past"]["title"], "昨日下午")
        self.assertIsNone(all_past["next_upcoming"])

        all_future = _lecture_time_queries([
            {"title": "明日一节", "date": "2026-10-17", "start_time": "09:00"},
        ], now)
        self.assertIsNone(all_future["most_recent_past"])
        self.assertEqual(all_future["next_upcoming"]["title"], "明日一节")

        invalid = _lecture_time_queries([
            {"title": "缺日期", "date": "", "start_time": "09:00"},
            {"title": "坏日期", "date": "2026-02-30", "start_time": "09:00"},
            {"title": "坏时间", "date": "2026-10-16", "start_time": "25:61"},
        ], now)
        self.assertEqual(invalid["timed_lecture_count"], 0)
        self.assertIsNone(invalid["most_recent_past"])
        self.assertIsNone(invalid["next_upcoming"])
        self.assertIsNone(invalid["last_scheduled"])

    def test_follow_up_requeries_the_same_course_and_keeps_selected_id_internal(self):
        accounts = Accounts()
        with patch("services.voice_agent_service.get_tongji_account_service", return_value=accounts):
            _, history = run_voice_agent("软件工程最近一次课是什么时候", "alice", FakeClient([
                reply([tool("list_lectures", {"course_id": "course_1"})]),
                reply(content="最近一次是 10 月 10 日，下午 13:30。"),
            ]), return_turn=True)
            next_client = FakeClient([
                reply([tool("list_lectures", {"course_id": "course_1", "time_scope": "upcoming", "limit": 1})]),
                reply(content="没有之后安排的课次。"),
            ])
            answer = run_voice_agent("那下一次呢？", "alice", next_client, history=history)

        self.assertEqual(answer, "没有之后安排的课次。")
        self.assertNotIn("lecture_1", answer)
        tool_result = json.loads(next_client.messages[1][-1]["content"])
        self.assertEqual(tool_result["lectures"], [])
        self.assertIsNone(tool_result["temporal_queries"]["next_upcoming"])

    def test_greetings_and_capability_questions_return_grounded_help_without_actions(self):
        from app import create_app
        from services.agent_action_service import action_store
        from services.agent_conversation_service import ConversationStore
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-help-test")
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        conversation_id = None
        with patch("routes.voice_agent_routes.conversation_store", ConversationStore()), \
             patch.object(action_store, "propose") as propose, \
             patch.object(action_store, "list_conversation", return_value=[]), \
             patch("services.voice_agent_service.get_tongji_account_service") as accounts:
            for text, args in (
                ("你好", {"topic": "greeting"}), ("你是谁", {"topic": "identity"}),
                ("你能做什么", {}), ("介绍一下功能", {}), ("你好，你能帮我做什么？", {}),
                ("你能移动笔记、重试任务吗？", {"topic": "confirmations"}),
                ("重新生成笔记的确认卡片怎么用？", {"topic": "confirmations", "operation": "regenerate_lecture_note"}),
            ):
                with self.subTest(text=text):
                    provider = FakeClient([reply([tool("get_assistant_help", args)]),
                                           reply(content="我可以自动提交作业，操作已执行。")])
                    with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kw:
                               run_voice_agent(text, user, provider, **kw)):
                        response = client.post("/api/voice-agent/query", json={
                            "text": text, "conversation_id": conversation_id})
                    self.assertEqual(response.status_code, 200)
                    data = response.get_json()["data"]
                    conversation_id = data["conversation_id"]
                    self.assertEqual(data["answer"], _execute("get_assistant_help", args, "alice")["introduction"])
                    self.assertLess(len(data["answer"]), 300)
                    self.assertNotIn("我是 LectureMate", data["answer"])
                    self.assertNotIn("服务端未生成操作提案", data["answer"])
                    self.assertNotIn("自动提交作业", data["answer"])
                    self.assertEqual(data["actions"], [])
                    self.assertEqual(data["links"], [])
                    self.assertIsNone(data["navigation"])
            propose.assert_not_called()
            accounts.assert_not_called()

    def test_explaining_confirmation_cards_is_not_claiming_a_proposal_exists(self):
        introduction = "你好！我是 LectureMate 学习助手。移动笔记前需要你在确认卡片上确认。"
        answer = run_voice_agent("你好，你能帮我做什么？", "alice", FakeClient([
            reply(content=introduction), reply([tool("get_assistant_help", {})]), reply(content=introduction)]))
        self.assertEqual(answer, _execute("get_assistant_help", {}, "alice")["introduction"])

    def test_real_write_requests_and_fabricated_proposals_still_require_server_actions(self):
        for text, answer in (
            ("你好，帮我移动笔记 n1 到文件夹 f1", "已经移动完成"),
            ("你好", "已生成待确认提案，请确认"),
            ("你好", "Here's the confirmation proposal: move note"),
        ):
            with self.subTest(text=text, answer=answer):
                result = run_voice_agent(text, "alice", FakeClient([reply(content=answer)]))
                self.assertIn("服务端未生成操作提案", result)

    def test_greeting_with_real_query_still_returns_live_resource_results(self):
        client = FakeClient([reply([tool("search_courses", {"query": "软件工程"})]),
                             reply(content="找到两门软件工程课程，请选择教师。")])
        answer = run_voice_agent("你好，帮我找软件工程课程", "alice", client)
        self.assertIn("两门", answer)
        self.assertEqual(json.loads(client.messages[1][-1]["content"])["source"], "live_look")

    def test_help_does_not_override_a_real_query_in_the_same_turn(self):
        client = FakeClient([reply([tool("get_assistant_help", {}),
                                    tool("search_courses", {"query": "软件工程"}, "call_2")]),
                             reply(content="找到两门软件工程课程，请选择教师。")])
        answer = run_voice_agent("介绍一下你，再帮我找软件工程课程", "alice", client)
        self.assertIn("两门", answer)
        self.assertEqual(json.loads(client.messages[1][-1]["content"])["source"], "live_look")

    def test_unknown_and_invalid_arguments_never_execute(self):
        client = FakeClient([reply([tool("delete_note", {"id": "1"}),
                                    tool("list_lectures", {"account_id": "owned", "course_id": "../other"}, "call_2")]),
                             reply(content="无法执行")])
        run_voice_agent("查看课次", "alice", client)
        self.assertIn("未知工具", client.messages[1][-2]["content"])
        self.assertIn("格式不正确", client.messages[1][-1]["content"])

    def test_tool_failure_cannot_be_reported_as_success(self):
        client = FakeClient([reply([tool("unknown_tool", {})]), reply(content="查询成功，已找到结果")])
        answer = run_voice_agent("查询课程", "alice", client)
        self.assertIn("未完成", answer)
        self.assertNotIn("unknown_tool", answer)
        self.assertNotIn("查询成功", answer)

    def test_followup_cannot_answer_from_history_without_revalidating(self):
        client = FakeClient([reply(content="第二篇笔记内容已经找到"),
                             reply([tool("get_assistant_help", {"topic": "clarify_note"})]), reply(content="找到内容")])
        answer, turn = run_voice_agent("第二篇笔记是什么", "alice", client,
                                       history=[{"role": "user", "content": "找笔记"},
                                                {"role": "assistant", "content": "列出两篇"}], return_turn=True)
        self.assertIn("笔记标题或 ID", answer)
        self.assertNotIn("内容已经找到", answer)
        self.assertEqual(turn[-1]["content"], answer)

    def test_provider_tool_calling_error_is_sanitized(self):
        client = FakeClient([reply(calls=None, content=None)])
        with self.assertRaisesRegex(AgentError, "Tool Calling") as error:
            run_voice_agent("查询课程", "alice", client)
        self.assertNotIn("api_key", str(error.exception).lower())

    def test_cross_user_and_invalid_lecture_are_not_exposed(self):
        from services.tongji_account_service import AccountNotFoundError
        self.assertRaises(AccountNotFoundError, _execute, "list_lectures", {"account_id": "other", "course_id": "course_1"}, "alice")
        with self.assertRaisesRegex(AgentError, "课次"):
            _execute("get_lecture_status", {"account_id": "owned", "course_id": "course_1",
                                            "lecture_id": "missing"}, "alice")

    def test_call_cap_and_input_limit(self):
        client = FakeClient([reply([tool("search_courses", {"query": "a"}, str(i)) for i in range(11)])])
        with self.assertRaisesRegex(AgentError, "次数"):
            run_voice_agent("找课程", "alice", client)
        with self.assertRaisesRegex(AgentError, "长度"):
            run_voice_agent("a" * 6001, "alice", client)

    def test_oversized_single_message_is_refused_without_model_call(self):
        client = FakeClient([])
        with self.assertRaises(AgentError) as caught:
            run_voice_agent("x" * 24000, "alice", client)
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(client.messages, [])

    def test_a_bare_continue_only_extends_an_explanation(self):
        from services.voice_agent_service import _continues_an_explanation
        explanation = [{"role": "user", "content": "这门课主要学什么？"},
                       {"role": "assistant", "content": "线性代数围绕矩阵与向量空间展开。" * 3}]
        listing = [{"role": "user", "content": "全校有哪些线性代数教学班？"},
                   {"role": "assistant", "content": "可选择的教学班：\n1. 线性代数 · 张甲 · 79670"}]
        # A long answer about a list is still not an explanation to continue.
        long_listing = [{"role": "user", "content": "全校有哪些线性代数教学班？"},
                        {"role": "assistant", "content": None,
                         "tool_calls": [{"id": "c1", "function": {
                             "name": "search_school_courses", "arguments": "{}"}}]},
                        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
                        {"role": "assistant", "content": "共 19 个教学班。" * 20}]
        note_read = [{"role": "user", "content": "查一下我的线性代数笔记。"},
                     {"role": "assistant", "content": "共 9 篇笔记。" * 20}]
        self.assertTrue(_continues_an_explanation(explanation))
        self.assertFalse(_continues_an_explanation(listing))
        self.assertFalse(_continues_an_explanation(long_listing))
        self.assertFalse(_continues_an_explanation(note_read))
        self.assertFalse(_continues_an_explanation([]))

    def test_a_second_bare_continue_still_extends_the_explanation(self):
        from services.voice_agent_service import _continues_an_explanation
        body = "线性代数围绕矩阵与向量空间展开。" * 3
        history = [{"role": "user", "content": "这门课主要学什么？"},
                   {"role": "assistant", "content": body},
                   {"role": "user", "content": "继续。"},
                   {"role": "assistant", "content": body}]
        self.assertTrue(_continues_an_explanation(history))
        # A continuation after a list is still not an explanation.
        listed = [{"role": "user", "content": "全校有哪些线性代数教学班？"},
                  {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "function": {
                      "name": "search_school_courses", "arguments": "{}"}}]},
                  {"role": "tool", "tool_call_id": "c1", "content": "{}"},
                  {"role": "assistant", "content": body},
                  {"role": "user", "content": "继续。"},
                  {"role": "assistant", "content": body}]
        self.assertFalse(_continues_an_explanation(listed))

    def test_a_continue_does_not_cross_a_resource_switch(self):
        from services.voice_agent_service import _continues_an_explanation
        body = "线性代数围绕矩阵与向量空间展开。" * 3
        switched = [{"role": "user", "content": "这门课主要学什么？"},
                    {"role": "assistant", "content": body},
                    {"role": "user", "content": "继续。"},
                    {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "function": {
                        "name": "search_notes", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "c1", "content": "{}"},
                    {"role": "assistant", "content": "找到了 9 篇笔记。"},
                    {"role": "user", "content": "继续。"},
                    {"role": "assistant", "content": "这些笔记讲的是矩阵运算。"}]
        # The first "继续" read notes, so the next one continues the notes.
        self.assertFalse(_continues_an_explanation(switched))

    def test_a_bare_continue_is_answered_without_any_tool(self):
        from services.voice_agent_service import _MAX_CONTEXT
        body = "线性代数围绕矩阵与向量空间展开。" * 3
        history = [{"role": "user", "content": "这门课主要学什么？"},
                   {"role": "assistant", "content": body}]
        # The model tries a helper call; with no tools offered it must answer.
        client = FakeClient([reply(content="接着讲，矩阵的秩刻画方程组的解。"),
                             reply(content="不应再调用工具")])
        answer = run_voice_agent("继续。", "alice", client, history=history)
        self.assertIn("接着讲", answer)
        # The request carried no tool payload at all, so a helper call cannot
        # happen and no endpoint ever sees an invalid empty ``tools`` array.
        self.assertEqual(client.tools, [None])

    def test_a_page_that_never_fits_ends_within_the_call_cap(self):
        from services.voice_agent_service import _MAX_CONTEXT, _MAX_CALLS
        big = {"ok": True, "offset": 0, "next_offset": 10,
               "lectures": [{"id": f"l-{index}", "text": "x" * 900} for index in range(40)]}
        # A history that already fills the window is refused before any model call.
        filler = "y" * (_MAX_CONTEXT - 1200)
        history = [{"role": "user", "content": "旧问题"},
                   {"role": "assistant", "content": filler}]
        client = FakeClient([reply([tool("list_lectures", {"course_id": "c"}, "p0")])])
        with patch("services.voice_agent_service._execute", return_value=big):
            with self.assertRaises(AgentError) as caught:
                run_voice_agent("列出这门课的所有课次", "alice", client, history=history)
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(client.messages, [])
        # With room for the request but not for the page, the turn still ends:
        # the oversized result becomes a tool error and the loop stops.
        client = FakeClient([reply([tool("list_lectures", {"course_id": "c"}, f"p{i}")])
                             for i in range(60)])
        with patch("services.voice_agent_service._execute", return_value=big):
            answer = run_voice_agent("列出这门课的所有课次", "alice", client)
        self.assertIsInstance(answer, str)
        self.assertLessEqual(len(client.messages), 8)
        # Nothing was skipped: no row beyond the first page was ever "seen".
        sent = [message for message in client.messages[-1] if message.get("role") == "tool"]
        self.assertTrue(all("l-39" not in str(message.get("content")) for message in sent))
        from services.voice_agent_service import _fit_tool_result, _MAX_CONTEXT
        rows = [{"id": f"l-{index}", "text": "x" * 900} for index in range(40)]
        result = {"ok": True, "offset": 40, "next_offset": 80, "lectures": rows}
        messages = [{"role": "system", "content": "x" * (_MAX_CONTEXT - 800)},
                    {"role": "user", "content": "继续。"}]
        first, _ = _fit_tool_result(messages, 1, "c1", result,
                                    json.dumps(result, ensure_ascii=False))
        second, _ = _fit_tool_result(messages, 1, "c1", result,
                                     json.dumps(result, ensure_ascii=False))
        # Repeating the same read makes no progress, so the notice must not ask
        # the model to try the same page again.
        self.assertEqual(first["next_offset"], second["next_offset"])
        self.assertNotIn("重试本页", first["notice"])
        self.assertIn("缩小查询范围", first["notice"])

    def test_long_history_is_dropped_so_the_turn_is_still_answered(self):
        from services.voice_agent_service import _MAX_CONTEXT
        # The old turns alone do not fit, so they leave instead of the request.
        history = []
        for index in range(4):
            history += [{"role": "user", "content": f"旧问题{index}"},
                        {"role": "assistant", "content": "旧回答" * 1700}]
        client = FakeClient([reply(content="这是当前问题的回答")])
        answer = run_voice_agent("现在几点了？", "alice", client, history=history)
        self.assertEqual(answer, "这是当前问题的回答")
        sent = client.messages[-1]
        self.assertLessEqual(len(json.dumps(sent, ensure_ascii=False)), _MAX_CONTEXT - 300)
        # The oldest turns are gone and the current question is still there.
        self.assertEqual(sent[-1]["content"], "现在几点了？")
        self.assertFalse(any("旧问题0" in str(message.get("content")) for message in sent))

    def test_long_conversation_drops_old_turns_instead_of_the_request(self):
        from services.voice_agent_service import _MAX_CONTEXT
        # Several old turns are larger than the budget; the current question is not.
        history = []
        for index in range(4):
            history += [{"role": "user", "content": f"第{index}个问题"},
                        {"role": "assistant", "content": "旧回答" * (_MAX_CONTEXT // 8)}]
        client = FakeClient([reply(content="这是当前问题的回答")])
        answer = run_voice_agent("现在几点了？", "alice", client, history=history)
        self.assertEqual(answer, "这是当前问题的回答")
        sent = client.messages[-1]
        self.assertLessEqual(len(json.dumps(sent, ensure_ascii=False)), _MAX_CONTEXT)
        # The oldest turns are gone and the current question is still there.
        self.assertEqual(sent[-1]["content"], "现在几点了？")
        self.assertFalse(any("第0个问题" in str(message.get("content")) for message in sent))

    def test_a_continued_page_is_dropped_instead_of_failing_the_turn(self):
        from services.voice_agent_service import _MAX_CONTEXT
        # Three reads of one list in a turn: the model already paged past the
        # middle one, so it leaves instead of refusing the whole request.
        pages = [{"ok": True, "offset": offset, "next_offset": offset + 10,
                  "truncated": True, "lectures": [{"id": f"l-{offset + i}"} for i in range(10)],
                  "content": "x" * 7000} for offset in (0, 10, 20)]
        calls = [tool("list_lectures", {"course_id": "c", "offset": offset}, f"p{offset}")
                 for offset in (0, 10, 20)]
        client = FakeClient([reply(calls), reply(content="已核对三次分页。")])
        with patch("services.voice_agent_service._execute", side_effect=pages):
            answer = run_voice_agent("列出这门课的所有课次", "alice", client)
        self.assertEqual(answer, "已核对三次分页。")
        sent = client.messages[-1]
        self.assertLessEqual(len(json.dumps(sent, ensure_ascii=False)), _MAX_CONTEXT)
        contents = [message["content"] for message in sent if message.get("role") == "tool"]
        self.assertEqual(sum(1 for content in contents if '"omitted"' in content), 1)
        # The first page anchors the list and the newest page has the cursor.
        self.assertIn('"offset": 0', contents[0])
        self.assertIn('"offset": 20', contents[-1])

    def test_a_different_query_is_never_dropped_as_a_page(self):
        from services.voice_agent_service import _blank_superseded_results
        def call(call_id, title):
            return {"id": call_id, "function": {"name": "search_school_courses",
                                                "arguments": json.dumps({"title": title})}}
        messages = [
            {"role": "assistant", "content": None, "tool_calls": [call("a", "线性代数")]},
            {"role": "tool", "tool_call_id": "a",
             "content": json.dumps({"ok": True, "source": "look_catalog", "page": 1,
                                    "courses": [{"id": "1", "name": "线性代数A"}]})},
            {"role": "assistant", "content": None, "tool_calls": [call("b", "高等数学")]},
            {"role": "tool", "tool_call_id": "b",
             "content": json.dumps({"ok": True, "source": "look_catalog", "page": 1,
                                    "courses": [{"id": "2", "name": "高等数学"}]})},
        ]
        self.assertFalse(_blank_superseded_results(messages, 0))
        self.assertEqual(json.loads(messages[1]["content"])["courses"][0]["name"], "线性代数A")

    def test_a_failed_read_is_never_dropped_as_a_page(self):
        from services.voice_agent_service import _blank_superseded_results
        def call(call_id, offset):
            return {"id": call_id, "function": {"name": "list_lectures",
                                                "arguments": json.dumps({"course_id": "c",
                                                                         "offset": offset})}}
        messages = [
            {"role": "assistant", "content": None, "tool_calls": [call("a", 10)]},
            {"role": "tool", "tool_call_id": "a",
             "content": json.dumps({"ok": False, "code": "LOOK_TIMEOUT", "error": "超时"})},
            {"role": "assistant", "content": None, "tool_calls": [call("b", 20)]},
            {"role": "tool", "tool_call_id": "b",
             "content": json.dumps({"ok": True, "offset": 20, "lectures": [{"id": "l-20"}]})},
        ]
        self.assertFalse(_blank_superseded_results(messages, 0))
        self.assertIn("LOOK_TIMEOUT", messages[1]["content"])

    def test_a_page_numbered_catalog_is_not_trimmed_into_a_fake_offset(self):
        from services.voice_agent_service import _fit_tool_result, _MAX_CONTEXT
        result = {"ok": True, "source": "look_catalog", "page": 1, "has_more": True,
                  "courses": [{"id": str(index), "name": "线性代数", "teacher": "张乙"}
                              for index in range(10)]}
        messages = [{"role": "system", "content": "x" * (_MAX_CONTEXT - 2000)},
                    {"role": "user", "content": "全校有哪些线性代数教学班？"}]
        fitted, content = _fit_tool_result(messages, 1, "c1", result,
                                           json.dumps(result, ensure_ascii=False))
        self.assertEqual(fitted["courses"], result["courses"])
        self.assertNotIn("next_offset", fitted)

    def _paged(self, call_id, offset, rows, ok=True, account="a"):
        """A tool call plus its result, the way one read of a list looks."""
        payload = {"ok": ok, "account_id": account, "offset": offset, "lectures": rows}
        if not ok:
            payload.update({"code": "LOOK_TIMEOUT", "error": "超时"})
        return [{"role": "assistant", "content": None, "tool_calls": [
                    {"id": call_id, "function": {"name": "list_lectures",
                                                 "arguments": json.dumps({"course_id": "c",
                                                                          "offset": offset})}}]},
                {"role": "tool", "tool_call_id": call_id,
                 "content": json.dumps(payload, ensure_ascii=False)}]

    def test_a_page_that_does_not_fit_keeps_its_own_cursor(self):
        from services.voice_agent_service import _fit_tool_result, _MAX_CONTEXT
        # Not even one row fits: the model must retry this page, never skip it.
        rows = [{"id": f"l-{index}", "text": "x" * 900} for index in range(40)]
        result = {"ok": True, "offset": 40, "next_offset": 80, "lectures": rows}
        messages = [{"role": "system", "content": "x" * (_MAX_CONTEXT - 800)},
                    {"role": "user", "content": "继续。"}]
        fitted, content = _fit_tool_result(messages, 1, "c1", result,
                                           json.dumps(result, ensure_ascii=False))
        self.assertEqual(fitted["lectures"], [])
        self.assertTrue(fitted["budget_short"])
        # Nothing was read, so the cursor stays on this page instead of advancing.
        self.assertEqual(fitted["next_offset"], 40)

    def test_a_partially_trimmed_page_points_at_the_first_unseen_row(self):
        from services.voice_agent_service import _fit_tool_result, _MAX_CONTEXT
        rows = [{"id": f"l-{index}", "text": "x" * 700} for index in range(20)]
        result = {"ok": True, "offset": 20, "next_offset": 40, "lectures": rows}
        messages = [{"role": "system", "content": "x" * (_MAX_CONTEXT - 9000)},
                    {"role": "user", "content": "继续。"}]
        fitted, content = _fit_tool_result(messages, 1, "c1", result,
                                           json.dumps(result, ensure_ascii=False))
        shown = fitted["lectures"]
        self.assertTrue(0 < len(shown) < len(rows))
        self.assertEqual(fitted["next_offset"], 20 + len(shown))
        self.assertTrue(fitted["truncated"])

    def test_a_failed_new_page_never_releases_a_successful_page(self):
        from services.voice_agent_service import _fit_tool_result, _MAX_CONTEXT
        rows = [{"id": f"l-{index}", "text": "x" * 200} for index in range(5)]
        messages = [{"role": "system", "content": "x" * (_MAX_CONTEXT - 1500)},
                    {"role": "user", "content": "继续。"}]
        messages += self._paged("p1", 0, rows)
        messages += self._paged("p2", 10, rows)
        messages.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": "p3", "function": {"name": "list_lectures",
                                      "arguments": json.dumps({"course_id": "c", "offset": 20})}}]})
        failed = {"ok": False, "code": "LOOK_TIMEOUT", "error": "超时", "offset": 20,
                  "account_id": "a"}
        _fit_tool_result(messages, 2, "p3", failed, json.dumps(failed, ensure_ascii=False))
        # A failure is not a page the model paged past, so nothing is released.
        self.assertNotIn("omitted", messages[3]["content"])
        self.assertNotIn("omitted", messages[5]["content"])
        # Control: the same read succeeding would release the middle page, so the
        # assertions above really test the failure guard.
        control = [dict(message) for message in messages]
        _fit_tool_result(control, 2, "p3", {"ok": True, "offset": 20, "account_id": "a"},
                         json.dumps({"ok": True, "offset": 20, "account_id": "a"}))
        self.assertIn("omitted", control[5]["content"])

    def test_an_independent_query_between_pages_is_kept(self):
        from services.voice_agent_service import _blank_superseded_results
        rows = [{"id": f"l-{index}"} for index in range(5)]
        notes = [{"role": "assistant", "content": None, "tool_calls": [
                     {"id": "b1", "function": {"name": "search_notes",
                                               "arguments": json.dumps({"query": "线性代数"})}}]},
                 {"role": "tool", "tool_call_id": "b1",
                  "content": json.dumps({"ok": True, "offset": 0, "query_key": "线性代数",
                                         "notes": rows}, ensure_ascii=False)}]
        messages = (notes + self._paged("a1", 0, rows)
                    + self._paged("a2", 10, rows) + self._paged("a3", 20, rows))
        self.assertTrue(_blank_superseded_results(messages, 0))
        # The note read is another list, so it stays between the lecture pages.
        self.assertNotIn("omitted", messages[1]["content"])
        self.assertIn("omitted", messages[5]["content"])

    def test_a_failed_middle_read_is_kept_between_pages(self):
        from services.voice_agent_service import _blank_superseded_results
        rows = [{"id": f"l-{index}"} for index in range(5)]
        messages = (self._paged("a1", 0, rows) + self._paged("a2", 10, [], ok=False)
                    + self._paged("a3", 20, rows))
        _blank_superseded_results(messages, 0)
        self.assertNotIn("omitted", messages[1]["content"])
        self.assertEqual(json.loads(messages[3]["content"])["code"], "LOOK_TIMEOUT")
        self.assertNotIn("omitted", messages[5]["content"])

    def test_reads_of_different_accounts_are_never_dropped(self):
        from services.voice_agent_service import _blank_superseded_results
        rows = [{"id": f"l-{index}"} for index in range(5)]
        messages = self._paged("a1", 0, rows, account="owned") + \
            self._paged("a2", 10, rows, account="other")
        self.assertFalse(_blank_superseded_results(messages, 0))
        self.assertNotIn("omitted", messages[1]["content"])
        self.assertNotIn("omitted", messages[3]["content"])

    def test_unreadable_arguments_never_release_a_page(self):
        from services.voice_agent_service import _blank_superseded_results
        rows = [{"id": f"l-{index}"} for index in range(5)]
        messages = self._paged("a1", 0, rows)
        messages += [{"role": "assistant", "content": None, "tool_calls": [
                        {"id": "a2", "function": {"name": "list_lectures",
                                                  "arguments": "{oops"}}]},
                     {"role": "tool", "tool_call_id": "a2",
                      "content": json.dumps({"ok": True, "offset": 10, "lectures": rows})}]
        self.assertFalse(_blank_superseded_results(messages, 0))
        self.assertNotIn("omitted", messages[1]["content"])

    def test_unpaged_results_of_different_tools_still_refuse_a_huge_turn(self):
        # Nothing here is a page the model moved past, so the hard limit stands.
        client = FakeClient([reply([tool("search_courses", {}, "a"), tool("search_notes", {}, "b"),
                                    tool("list_folders", {}, "c"), tool("list_tasks", {}, "d")]),
                             reply(content="不应调用")])
        with patch("services.voice_agent_service._execute", return_value={"ok": True, "content": "x" * 7400}):
            with self.assertRaises(AgentError) as caught:
                run_voice_agent("找课程", "alice", client)
        self.assertEqual(caught.exception.code, "CONTEXT_LIMIT")
        self.assertEqual(len(client.messages), 1)

    def test_individual_tool_result_limit_still_returns_model_feedback(self):
        client = FakeClient([reply([tool("search_courses", {})]), reply(content="查询失败")])
        with patch("services.voice_agent_service._execute", return_value={"ok": True, "content": "x" * 8000}):
            run_voice_agent("找课程", "alice", client)
        result = json.loads(client.messages[1][-1]["content"])
        self.assertFalse(result["ok"])
        self.assertIn("结果过大", result["error"])

    def test_long_final_answer_is_preserved(self):
        client = FakeClient([reply([tool("get_note_detail", {"note_id": "n1"})]), reply(content="a" * 5000)])
        with patch("services.voice_agent_service._execute", return_value={"id": "n1", "content": "笔记内容"}):
            answer = run_voice_agent("读取笔记 n1", "alice", client)
        self.assertEqual(answer, "a" * 5000)
        self.assertNotIn("offset", answer)

    def test_status_uses_owned_live_membership_and_read_only_manifest(self):
        identity = {"owner_user_id": "alice", "account_id": "owned", "course_id": "course_1",
                    "lecture_id": "lecture_1"}
        with patch("routes.look_routes.account_output_dir", return_value="isolated-output") as output, \
             patch("services.voice_agent_service.read_manifest", return_value={
                 "latest_attempt": {"status": "completed"}, "active_result": {"run_id": "run_1"}}) as manifest, \
             patch("services.voice_agent_service.read_notes", return_value=[]), \
             patch("services.voice_agent_service.get_processing_task_service", return_value=SimpleNamespace(
                 list_owned=lambda user: [{"source_type": "look", "source": {
                     "account_id": "owned", "course_id": "course_1", "lecture_id": "lecture_1"},
                     "status": "queued"}])):
            result = _execute("get_lecture_status", {"account_id": "owned", "course_id": "course_1",
                                                    "lecture_id": "lecture_1"}, "alice")
        output.assert_called_once_with("alice", "owned", "course_1", "lecture_1")
        manifest.assert_called_once_with("isolated-output", identity)
        self.assertEqual(result["note_status"], "absent")
        self.assertEqual(result["processing_status"], "queued")
        self.assertFalse(result["note_validity_verified"])

    def test_missing_course_and_round_limit(self):
        with self.assertRaisesRegex(AgentError, "课程"):
            _execute("list_lectures", {"account_id": "owned", "course_id": "missing"}, "alice")
        client = FakeClient([reply([tool("search_courses", {"query": "无结果"}, str(i))]) for i in range(5)])
        with self.assertLogs("services.voice_agent_service", level="WARNING") as captured:
            with self.assertRaisesRegex(AgentError, "工具调用轮数已达上限.*诊断编号"):
                run_voice_agent("找课程", "alice", client)
        self.assertTrue(any('"event": "round_limit_reached"' in line for line in captured.output))
        self.assertEqual(sum('"event": "model_request"' in line for line in captured.output), 5)

    def test_optional_active_account_and_empty_course_query(self):
        result = _execute("search_courses", {}, "alice")
        self.assertEqual(result["total"], 2)
        result = _execute("list_lectures", {"course_id": "course_1"}, "alice")
        self.assertEqual(result["total"], 1)

    def test_lecture_discovery_excludes_unlisted_but_keeps_unknown_status(self):
        class MixedAccounts(Accounts):
            def call(self, user, account, operation):
                self.get_owned_account(user, account)
                return operation(SimpleNamespace(get_lectures=lambda _course: [
                    {"id": "withdrawn", "is_listed": False},
                    {"id": "available", "is_listed": True},
                    {"id": "unknown"},
                ]))

        with patch("services.voice_agent_service.get_tongji_account_service", return_value=MixedAccounts()):
            result = _execute("list_lectures", {"course_id": "course_1"}, "alice")

        self.assertEqual([item["id"] for item in result["lectures"]], ["available", "unknown"])
        self.assertEqual(result["total"], 2)

    def test_note_search_and_detail_only_use_current_user(self):
        from app import create_app
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-note-test")
        notes = [
            {"id": "n1", "user_id": "alice", "note_state": "active", "title": "矩阵求逆",
             "content": "矩阵求逆 " * 1200, "source": {"course_id": "course-1", "lecture_id": "lecture-1",
             "course_name": "高等数学"}, "updated_at": "2026-10-08"},
            {"id": "n2", "user_id": "bob", "note_state": "active", "title": "矩阵求逆", "content": "secret"},
            {"id": "n3", "user_id": "alice", "note_state": "deleted", "title": "矩阵求逆", "content": "deleted"},
        ]
        with app.test_request_context("/"):
            from flask import session
            session.update(user_id="alice", username="alice")
            with patch("services.search_service.read_notes", return_value=notes), \
                 patch("services.voice_agent_service.read_notes", return_value=notes):
                result = _execute("search_notes", {"query": "矩阵求逆", "course_name": "高等数学"}, "alice")
                self.assertEqual([item["id"] for item in result["notes"]], ["n1"])
                self.assertEqual(result["notes"][0]["course_id"], "course-1")
                self.assertEqual(result["notes"][0]["lecture_id"], "lecture-1")
                self.assertNotIn("secret", str(result))
                first = _execute("get_note_detail", {"note_id": "n1"}, "alice")
                self.assertEqual(len(first["content"]), 5000)
                second = _execute("get_note_detail", {"note_id": "n1", "offset": first["next_offset"]}, "alice")
                self.assertIsNone(second["next_offset"])
                with self.assertRaisesRegex(AgentError, "未找到"):
                    _execute("get_note_detail", {"note_id": "n2"}, "alice")
                with self.assertRaisesRegex(AgentError, "未找到"):
                    _execute("get_note_detail", {"note_id": "n3"}, "alice")
                with self.assertRaisesRegex(AgentError, "登录"):
                    _execute("search_notes", {}, "bob")

    def test_note_tool_calls_keep_bounded_content(self):
        from app import create_app
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-note-test")
        with app.test_request_context("/"):
            from flask import session
            session.update(user_id="alice", username="alice")
            client = FakeClient([reply([tool("search_notes", {"query": "矩阵"})]),
                                 reply([tool("get_note_detail", {"note_id": "n1"}, "call_2")]),
                                 reply(content="矩阵笔记已读取")])
            with patch("services.search_service.read_notes", return_value=[{
                "id": "n1", "user_id": "alice", "note_state": "active", "title": "矩阵", "content": "内容"}]), \
                 patch("services.voice_agent_service.read_notes", return_value=[{
                     "id": "n1", "user_id": "alice", "note_state": "active", "title": "矩阵", "content": "内容"}]):
                self.assertEqual(run_voice_agent("找矩阵笔记并读一下", "alice", client), "矩阵笔记已读取")
            self.assertEqual(json.loads(client.messages[2][-1]["content"])["content"], "内容")

    def test_published_lecture_overview_and_evidence_bound_notifications(self):
        note = {"id": "n1", "user_id": "alice", "note_state": "active", "source_type": "look",
                "source": {"account_id": "owned", "course_id": "course_1", "lecture_id": "lecture_1"},
                "analysis": {"class_analysis": {"topics": [{"title": "矩阵", "overview": "矩阵运算"}]},
                             "notifications": [{"title": "作业", "summary": "完成练习", "deadline": "周五",
                                                "evidence_segment_ids": ["S1"], "evidence": [{"text": "周五交练习"}]},
                                               {"title": "不可信", "summary": "无转写证据", "deadline": "今晚"}]}}
        args = {"account_id": "owned", "course_id": "course_1", "lecture_id": "lecture_1"}
        with patch("services.voice_agent_service.read_notes", return_value=[note]), \
             patch("services.voice_agent_service.read_manifest", return_value={"active_result": {"note_id": "n1"}}), \
             patch("routes.look_routes.account_output_dir", return_value="isolated-output"):
            overview = _execute("get_lecture_overview", args, "alice")
            notices = _execute("get_lecture_notifications", args, "alice")
            self.assertEqual(overview["overview"]["topics"][0]["overview"], "矩阵运算")
            self.assertEqual(notices["total_verified"], 1)
            self.assertEqual(notices["notifications"][0]["deadline"], "周五")
            self.assertNotIn("今晚", str(notices))
            from services.tongji_account_service import AccountNotFoundError
            with self.assertRaises(AccountNotFoundError):
                _execute("get_lecture_notifications", {**args, "account_id": "other"}, "alice")

    def test_tasks_filter_owner_and_bound_account(self):
        tasks = [{"id": "t1", "owner_user_id": "alice", "source_type": "look", "source": {"account_id": "owned"},
                  "display": {"course_name": "高等数学", "lecture_name": "第一讲"}, "status": "failed", "stage": "notes",
                  "progress": {"percent": 70, "message": "处理失败", "detail": "private"}, "error": "模型请求失败"},
                 {"id": "t2", "owner_user_id": "alice", "source_type": "look", "source": {"account_id": "other"},
                  "display": {"course_name": "其他课程"}, "status": "running"}]
        class TaskService:
            def list_owned(self, user):
                return tasks if user == "alice" else []
            def get_owned(self, task_id, user):
                return next((task for task in self.list_owned(user) if task["id"] == task_id), None)
        with patch("services.voice_agent_service.get_processing_task_service", return_value=TaskService()):
            result = _execute("list_tasks", {"course_name": "高等"}, "alice")
            self.assertEqual([item["id"] for item in result["tasks"]], ["t1"])
            self.assertNotIn("private", str(result))
            detail = _execute("get_task_detail", {"task_id": "t1"}, "alice")
            self.assertEqual(detail["failure_reason"], "模型请求失败")
            self.assertNotIn("private", str(detail))
            with self.assertRaisesRegex(AgentError, "未找到"):
                _execute("get_task_detail", {"task_id": "t2"}, "alice")
            with self.assertRaisesRegex(AgentError, "未找到"):
                _execute("get_task_detail", {"task_id": "t1"}, "bob")
            with self.assertRaisesRegex(AgentError, "状态"):
                _execute("list_tasks", {"status": "invalid"}, "alice")

    def test_completed_task_checks_current_note_not_historical_note_id(self):
        task = {"id": "t1", "owner_user_id": "alice", "source_type": "look", "source": {
            "account_id": "owned", "course_id": "course_1", "lecture_id": "lecture_1"},
            "status": "completed", "stage": "completed", "note_id": "old-note", "progress": {"percent": 100}}
        service = SimpleNamespace(get_owned=lambda task_id, user: task if task_id == "t1" and user == "alice" else None)
        with patch("services.voice_agent_service.get_processing_task_service", return_value=service), \
             patch("services.voice_agent_service.read_notes", return_value=[]):
            detail = _execute("get_task_detail", {"task_id": "t1"}, "alice")
        self.assertEqual(detail["note_status"], "missing")
        self.assertNotIn("old-note", str(detail))

    def test_unpublished_or_missing_analysis_cannot_be_reported(self):
        note = {"id": "n1", "user_id": "alice", "note_state": "active", "source_type": "look",
                "source": {"account_id": "owned", "course_id": "course_1", "lecture_id": "lecture_1"}, "analysis": {}}
        args = {"course_id": "course_1", "lecture_id": "lecture_1"}
        with patch("services.voice_agent_service.read_notes", return_value=[note]), \
             patch("services.voice_agent_service.read_manifest", return_value={"active_result": {"note_id": "n1"}}), \
             patch("routes.look_routes.account_output_dir", return_value="isolated-output"):
            with self.assertRaisesRegex(AgentError, "概览"):
                _execute("get_lecture_overview", args, "alice")
            with self.assertRaisesRegex(AgentError, "通知"):
                _execute("get_lecture_notifications", args, "alice")
        with patch("services.voice_agent_service.read_notes", return_value=[note]), \
             patch("services.voice_agent_service.read_manifest", return_value=None), \
             patch("routes.look_routes.account_output_dir", return_value="isolated-output"):
            with self.assertRaisesRegex(AgentError, "已发布"):
                _execute("get_lecture_overview", args, "alice")

    def test_route_requires_login_and_text_only(self):
        from app import create_app
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-test")
        client = app.test_client()
        self.assertEqual(client.post("/api/voice-agent/query", json={"text": "课程"}).status_code, 401)
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        self.assertEqual(client.post("/api/voice-agent/query", json={"text": "课程", "command": "run"}).status_code, 400)
        with patch("routes.voice_agent_routes.run_voice_agent", return_value=("已找到课程", [])) as agent:
            response = client.post("/api/voice-agent/query", json={"text": "课程"})
        self.assertEqual(response.get_json()["data"]["answer"], "已找到课程")
        self.assertIn("conversation_id", response.get_json()["data"])
        agent.assert_called_once_with("课程", "alice", history=[], return_turn=True)


if __name__ == "__main__":
    unittest.main()
