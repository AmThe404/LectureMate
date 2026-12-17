import json
import os
import threading
import unittest
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import patch

from werkzeug.serving import make_server

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class AgentNoteNavigationBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.environment = patch.dict(os.environ, {
            "FLASK_DEBUG": "true",
            "WERKZEUG_RUN_MAIN": "false",
        })
        cls.environment.start()
        cls.addClassCleanup(cls.environment.stop)
        from app import create_app

        with patch("app.should_start_processing_task_worker", return_value=False), \
                patch("app.acquire_single_process_lock"):
            cls.app = create_app()
        cls.app.config.update(TESTING=True, SECRET_KEY="agent-navigation-browser-test")
        cls.server = make_server("127.0.0.1", 0, cls.app)
        cls.base_url = f"http://localhost:{cls.server.server_port}"
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        cls.server.shutdown()
        cls.server_thread.join(timeout=5)
        cls.server.server_close()

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="navigation-browser-user", username="browser",
                           display_name="Browser User")
        self.note = {"id": "browser-note_1", "user_id": "navigation-browser-user",
                     "source_type": "look", "title": "Browser target note", "source": {"account_id": "owned"},
                     "analysis": {}, "notes_markdown": "Target note content"}
        self.notes_patch = patch("routes.voice_agent_routes.read_notes", return_value=[self.note])
        self.notes_patch.start()
        self.addCleanup(self.notes_patch.stop)
        # Navigation fixtures also provide the current course-account authorization.
        account = patch("services.tongji_account_service.get_tongji_account_service")
        account.start()
        self.addCleanup(account.stop)
        self.context = self.browser.new_context(viewport={"width": 1280, "height": 844})
        self.context.add_cookies([{"name": "session", "value": self.client.get_cookie("session").value,
                                  "url": self.base_url}])
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.queries = []
        self.documents = []
        self.restores = []
        self.history = []
        self.navigation = None
        self.query_status = 200
        self.query_success = True
        self.real_agent = False
        self.storage_key = "lectureMateAgent:navigation-browser-user"
        self.page.on("request", lambda request: self.documents.append(urlsplit(request.url).path)
                     if request.is_navigation_request() else None)
        self.page.route("**/*", self.serve)

    def fulfill_json(self, route, data, status=200):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(data))

    def serve(self, route):
        request = route.request
        url = urlsplit(request.url)
        path = url.path
        if url.hostname != "localhost":
            route.abort()
            return
        if self.real_agent and path.startswith("/api/voice-agent/") and not path.startswith("/api/voice-agent/resources/"):
            if request.method == "POST":
                response = self.client.post(path, json=request.post_data_json)
                if path.endswith("/query"):
                    self.queries.append(request.post_data_json)
            else:
                response = self.client.get(path)
                if "/conversations/" in path:
                    self.restores.append(path)
            route.fulfill(status=response.status_code, content_type=response.content_type,
                          body=response.get_data())
            response.close()
            return
        if path == "/api/voice-agent/conversations" and request.method == "POST":
            self.fulfill_json(route, {"success": True, "data": {"conversation_id": "browser-conversation"}})
        elif path == "/api/voice-agent/query":
            body = request.post_data_json
            self.queries.append(body)
            # The successful query persists its turn before returning navigation.
            self.history.extend([{"role": "user", "content": body["text"]},
                                 {"role": "assistant", "content": "Navigation answer", "links": []}])
            self.fulfill_json(route, {"success": self.query_success, "data": {
                "answer": "Navigation answer", "links": [], "actions": [],
                "navigation": self.navigation}}, self.query_status)
        elif path == "/api/voice-agent/conversations/browser-conversation":
            self.restores.append(path)
            self.fulfill_json(route, {"success": True, "data": {
                "messages": self.history, "actions": [], "processing": False,
                "navigation": self.valid_navigation()}})
        elif path == "/api/voice-agent/transcribe":
            self.fulfill_json(route, {"success": True, "data": {"transcript": "Open target note"}})
        elif path == "/api/notes/browser-note_1":
            self.fulfill_json(route, {"success": True, "data": self.note})
        elif path.startswith("/api/") and not path.startswith("/api/voice-agent/resources/"):
            self.fulfill_json(route, {"success": True, "data": []})
        else:
            response = self.client.get(path + ("?" + url.query if url.query else ""))
            headers = {"Location": response.headers["Location"]} if "Location" in response.headers else {}
            route.fulfill(status=response.status_code, headers=headers,
                          content_type=response.content_type, body=response.get_data())
            response.close()

    @staticmethod
    def valid_navigation():
        return {"type": "note", "note_id": "browser-note_1",
                "href": "/api/voice-agent/resources/note/browser-note_1"}

    def open_panel(self):
        self.page.goto(self.base_url + "/notes")
        self.page.locator("[data-agent-open]").click()
        expect(self.page.locator("[data-agent-panel]")).to_be_visible()

    def submit(self, text):
        self.page.locator("[data-agent-input]").fill(text)
        self.page.locator("[data-agent-send]").click()

    def assert_stayed(self, text):
        expect(self.page.locator("[data-agent-status]")).to_be_hidden()
        self.assertEqual(self.page.url, self.base_url + "/notes")
        self.assertEqual(self.documents, ["/notes"])
        expect(self.page.locator(".agent-panel__message--user").last).to_contain_text(text)
        expect(self.page.locator(".agent-panel__message--assistant").last).to_contain_text("Navigation answer")
        self.assertFalse(self.errors, self.errors)

    def test_navigates_through_permission_route_and_restores_only_once(self):
        self.navigation = self.valid_navigation()
        self.open_panel()
        self.submit("Open target note")
        self.page.wait_for_url(self.base_url + "/notes/browser-note_1")
        expect(self.page.locator("#lookNoteDetail")).to_be_visible()
        expect(self.page.locator("[data-agent-panel]")).to_be_visible()
        expect(self.page.locator(".agent-panel__message--assistant")).to_contain_text("Navigation answer")
        expect(self.page.locator(".agent-panel__message--user")).to_contain_text("Open target note")
        self.assertEqual(self.documents, ["/notes", self.navigation["href"], "/notes/browser-note_1"])
        self.assertEqual(len(self.restores), 1)
        self.assertEqual(self.page.evaluate("key => sessionStorage.getItem(key)", self.storage_key),
                         "browser-conversation")
        self.page.reload()
        expect(self.page.locator("[data-agent-panel]")).to_be_hidden()
        self.page.locator("[data-agent-open]").click()
        expect(self.page.locator(".agent-panel__message--assistant")).to_contain_text("Navigation answer")
        self.assertEqual(self.documents.count(self.navigation["href"]), 1)
        self.assertEqual(len(self.queries), 1)
        self.navigation = None
        self.submit("Summarize this note")
        expect(self.page.locator("[data-agent-status]")).to_be_hidden()
        self.assertEqual(self.queries[-1]["conversation_id"], "browser-conversation")
        self.assertFalse(self.errors, self.errors)

    def test_search_summary_multiple_and_missing_without_navigation_stay_on_page(self):
        self.open_panel()
        for text in ("Search notes", "Summarize note", "Open multiple matching notes", "Open missing note"):
            with self.subTest(text=text):
                self.submit(text)
                self.assert_stayed(text)
        self.assertEqual(len(self.queries), 4)

    def test_untrusted_navigation_urls_and_ids_are_rejected(self):
        self.open_panel()
        invalid = [None, {}, "bad", {**self.valid_navigation(), "type": "course"}]
        invalid.extend({**self.valid_navigation(), "href": href} for href in (
            "https://evil.test/", "//evil.test/", "javascript:alert(1)",
            "http://localhost/api/voice-agent/resources/note/browser-note_1",
            "/notes/browser-note_1", "/api/voice-agent/resources/note/other-note",
            "/api/voice-agent/resources/note/browser-note_1?next=https://evil.test",
            "/api/voice-agent/resources/note/browser-note_1#fragment",
            "/api/voice-agent/resources/note/browser-note_1/",
            "/api/voice-agent/resources/note/%62rowser-note_1"))
        invalid.extend({"type": "note", "note_id": note_id,
                        "href": f"/api/voice-agent/resources/note/{note_id}"}
                       for note_id in ("", "..", "../notes", "a/b", "a\\b", "%2f", "a b",
                                       "a\n", "中文", "a" * 129, 123, None))
        for index, navigation in enumerate(invalid):
            with self.subTest(navigation=navigation):
                self.navigation = navigation
                text = f"Invalid navigation {index}"
                self.submit(text)
                self.assert_stayed(text)

    def test_unsuccessful_query_cannot_navigate(self):
        self.navigation = self.valid_navigation()
        self.open_panel()
        for status, success in ((200, False), (503, True)):
            with self.subTest(status=status, success=success):
                # Each rejection is independent of the previous request's
                # unknown-outcome reconciliation and restored mock history.
                self.page.reload()
                self.page.locator("[data-agent-open]").click()
                documents_before_query = list(self.documents)
                self.query_status = status
                self.query_success = success
                self.submit("Open target note")
                expect(self.page.locator("[data-event-id]").last).to_be_visible()
                expect(self.page.locator("[data-agent-status]")).to_be_hidden()
                self.assertEqual(self.documents, documents_before_query)
                self.assertEqual(self.page.url, self.base_url + "/notes")

    def test_real_api_network_failure_uses_friendly_message_without_navigation(self):
        from services.voice_agent_service import AgentError

        self.real_agent = True
        error = AgentError("Tool Calling request failed: private endpoint", 502)
        error.__cause__ = ConnectionError("private host")
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=error), \
             patch("routes.voice_agent_routes.rate_limiter.acquire"):
            self.open_panel()
            self.submit("查找笔记")
            status = self.page.locator("[data-event-id]").last
            expect(status).to_contain_text("当前网络连接异常，请稍后重试。")
            expect(status).not_to_contain_text("Tool Calling")
            expect(status).not_to_contain_text("模型")
            self.assertEqual(self.page.url, self.base_url + "/notes")
            self.assertFalse(self.errors, self.errors)

    def test_manual_history_restore_never_replays_navigation(self):
        self.history = [{"role": "user", "content": "Open target note"},
                        {"role": "assistant", "content": "Navigation answer"}]
        self.page.goto(self.base_url + "/notes")
        self.page.evaluate("key => sessionStorage.setItem(key, 'browser-conversation')", self.storage_key)
        self.documents.clear()
        self.open_panel()
        expect(self.page.locator(".agent-panel__message--assistant")).to_contain_text("Navigation answer")
        self.assertEqual(self.documents, ["/notes"])
        self.assertEqual(self.queries, [])

    def test_capacity_and_nonbusy_conflict_allow_next_submit_without_reconciliation(self):
        self.open_panel()
        for status, code in ((400, "CONTEXT_LIMIT"), (409, "OTHER_CONFLICT")):
            with self.subTest(code=code):
                def reject(route):
                    self.fulfill_json(route, {"success": False, "message": "请求被拒绝",
                                             "data": {"code": code}}, status)
                self.page.route("**/api/voice-agent/query", reject)
                self.submit("Rejected query")
                expected = "当前对话内容过长，请新建对话后继续。" if code == "CONTEXT_LIMIT" else "请求被拒绝"
                expect(self.page.locator("[data-event-id]").last).to_contain_text(expected)
                expect(self.page.locator("[data-agent-input]")).to_have_value("Rejected query")
                expect(self.page.locator(".agent-panel__message--thinking")).to_have_count(0)
                self.page.unroute("**/api/voice-agent/query", reject)
                self.submit("Continue query")
                expect(self.page.locator("[data-agent-status]")).to_be_hidden()
                self.assertEqual(self.restores, [])
                self.assertEqual(self.queries[-1]["text"], "Continue query")
        self.assertFalse(self.errors, self.errors)

    def test_busy_conflict_still_reconciles_before_resending(self):
        self.open_panel()
        def reject(route):
            self.fulfill_json(route, {"success": False, "message": "对话正在处理上一条消息",
                                     "data": {"code": "CONVERSATION_BUSY"}}, 409)
        self.page.route("**/api/voice-agent/query", reject)
        self.submit("Busy query")
        expect(self.page.locator("[data-event-id]").last).to_contain_text("对话正在处理上一条消息")
        self.page.unroute("**/api/voice-agent/query", reject)
        self.submit("Busy query")
        expect(self.page.locator("[data-event-id]").last).to_contain_text("未发现上一条请求结果")
        self.assertEqual(len(self.restores), 1)
        self.assertEqual(self.queries, [])

    def test_loading_and_user_labels_and_disabled_duplicate_send(self):
        self.open_panel()
        fulfill = self.fulfill_json
        observed = []

        def inspect_pending(route, data, status=200):
            if route.request.url.endswith("/api/voice-agent/query"):
                pending = self.page.locator(".agent-panel__message--thinking")
                expect(pending.locator(".agent-panel__message-label")).to_have_text("学习助手")
                expect(pending.locator(".agent-panel__message-content")).to_have_text("思考中...")
                expect(self.page.locator(".agent-panel__message--user .agent-panel__message-label")).to_have_count(0)
                expect(self.page.locator("[data-agent-send]")).to_be_disabled()
                expect(self.page.locator("[data-agent-new]")).to_be_disabled()
                observed.append(True)
            fulfill(route, data, status)

        self.fulfill_json = inspect_pending
        self.submit("Check loading state")
        expect(self.page.locator("[data-agent-send]")).to_be_enabled()
        self.assertEqual(observed, [True])
        self.assertEqual(len(self.queries), 1)
        self.assertFalse(self.errors, self.errors)

    def test_permission_route_rechecks_deleted_and_other_users_notes(self):
        self.navigation = self.valid_navigation()
        for changes in ({"note_state": "deleted"}, {"user_id": "other-user"}):
            with self.subTest(changes=changes):
                self.note.pop("note_state", None)
                self.note["user_id"] = "navigation-browser-user"
                self.note.update(changes)
                self.open_panel()
                with self.page.expect_response(lambda response: urlsplit(response.url).path == self.navigation["href"]) as permission:
                    self.submit("Open target note")
                self.page.wait_for_url(self.base_url + self.navigation["href"])
                self.assertEqual(permission.value.status, 404)
                self.assertNotIn("Target note content", permission.value.text())
                self.assertNotIn("Browser target note", permission.value.text())
                self.assertNotIn("/notes/browser-note_1", self.documents)

    def test_voice_transcript_is_editable_and_never_auto_sends_or_navigates(self):
        self.navigation = self.valid_navigation()
        self.page.add_init_script("""
            navigator.mediaDevices.getUserMedia = async () => ({getTracks: () => [{stop() {}}]});
            window.MediaRecorder = class {
                static isTypeSupported() { return true; }
                constructor() { this.mimeType = 'audio/webm'; this.state = 'inactive'; }
                start() { this.state = 'recording'; }
                stop() {
                    this.state = 'inactive';
                    this.ondataavailable({data: new Blob(['mock audio'], {type: this.mimeType})});
                    this.onstop();
                }
            };
        """)
        self.open_panel()
        self.page.clock.install()
        voice = self.page.locator("[data-agent-record]")
        send = self.page.locator("[data-agent-send]")
        composer_input = self.page.locator("[data-agent-input]")
        cancel = self.page.locator("[data-agent-voice-row] [data-agent-cancel]")
        duration = self.page.locator("[data-agent-voice-duration]")
        expect(composer_input).to_have_attribute("maxlength", "6000")
        bounds = {}
        for width in (1280, 390):
            self.page.set_viewport_size({"width": width, "height": 844})
            bounds[width] = [control.bounding_box() for control in (composer_input, voice, send)]
        background = voice.evaluate("element => getComputedStyle(element).backgroundColor")
        voice.click()
        expect(voice).to_have_accessible_name("停止录音")
        expect(voice.locator(".agent-panel__stop-icon")).to_be_visible()
        expect(cancel).to_be_visible()
        expect(send).to_be_disabled()
        for width in (1280, 390):
            self.page.set_viewport_size({"width": width, "height": 844})
            self.assertEqual([control.bounding_box() for control in (composer_input, voice, send)], bounds[width])
        self.assertEqual(voice.evaluate("element => getComputedStyle(element).backgroundColor"), background)
        self.page.clock.fast_forward(2_000)
        expect(duration).to_have_text("00:02")
        self.page.clock.fast_forward(292_000)
        expect(voice).to_have_accessible_name("停止录音")
        self.page.clock.fast_forward(1_000)
        expect(self.page.locator("[data-agent-input]")).to_have_value("Open target note")
        expect(self.page.locator("[data-agent-send]")).to_be_enabled()
        self.page.locator("[data-agent-input]").fill("Edited voice text")
        self.assertEqual(self.queries, [])
        self.assertEqual(self.documents, ["/notes"])
        self.assertEqual(self.page.locator(".agent-panel__message--user, .agent-panel__message--assistant").count(), 0)
        expect(self.page.locator('[data-event-id]')).to_have_count(1)
        voice.click()
        expect(voice).to_have_accessible_name("停止录音")
        voice.click()
        expect(composer_input).to_have_value("Open target note")
        expect(voice).to_have_accessible_name("开始录音")
        expect(cancel).to_be_hidden()
        self.assertFalse(self.errors, self.errors)

    def test_real_agent_query_search_open_and_cross_page_history(self):
        from tests.test_agent_note_navigation import call, reply

        self.real_agent = True
        with patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                base_url="https://example.invalid", api_key="mock", model="mock")), \
             patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.note]), \
             patch("services.voice_agent_service.read_notes", return_value=[self.note]), \
             patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", side_effect=[
                 reply(call("search_notes", {"query": "Browser target note"})),
                 reply(call("open_note", {"note_id": self.note["id"]})), reply()]):
            self.open_panel()
            self.submit("打开 Browser target note 笔记")
            self.page.wait_for_url(self.base_url + "/notes/browser-note_1")
            expect(self.page.locator("#lookNoteDetail")).to_be_visible()
            expect(self.page.locator("[data-agent-panel]")).to_be_visible()
            expect(self.page.locator(".agent-panel__message--user")).to_contain_text("Browser target note")
            expect(self.page.locator(".agent-panel__message--assistant")).to_contain_text("正在打开")
            self.assertEqual(len(self.queries), 1)
            self.assertEqual(len(self.restores), 1)
            self.assertFalse(self.errors, self.errors)

    def test_two_turn_unique_search_reference_navigates_and_restore_does_not_repeat(self):
        from tests.test_agent_note_navigation import call, reply

        self.real_agent = True
        with patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                base_url="https://example.invalid", api_key="mock", model="mock")), \
             patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.note]), \
             patch("services.voice_agent_service.read_notes", return_value=[self.note]), \
             patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", side_effect=[
                 reply(call("search_notes", {"query": "Browser"})), reply(content="找到 1 篇：Browser target note"),
                 reply(call("open_note", {"note_id": self.note["id"]})), reply()]):
            self.open_panel()
            self.submit("查找 Browser 的笔记")
            expect(self.page.locator("[data-agent-send]")).to_be_enabled()
            self.assertEqual(self.page.url, self.base_url + "/notes")
            expect(self.page.locator(".agent-panel__message--assistant").last).to_contain_text("1 篇")
            self.submit("帮我打开这篇笔记")
            self.page.wait_for_url(self.base_url + "/notes/browser-note_1")
            expect(self.page.locator("#lookNoteDetail")).to_be_visible()
            expect(self.page.locator(".agent-panel__message--assistant").last).to_contain_text("正在打开")
            self.assertEqual(len(self.queries), 2)
            self.assertEqual(self.queries[0]["conversation_id"], self.queries[1]["conversation_id"])
            self.page.reload()
            expect(self.page.locator("#lookNoteDetail")).to_be_visible()
            self.assertEqual(self.documents.count("/api/voice-agent/resources/note/browser-note_1"), 1)
            self.assertEqual(len(self.queries), 2)
            self.assertFalse(self.errors, self.errors)

    def test_resource_policy_lists_details_and_history_in_browser(self):
        from tests.test_agent_note_navigation import call, reply

        self.real_agent = True
        cases = [
            ("查询前5门课程", "search_courses", {}, {"courses": [
                {"id": f"course_{i}", "name": f"课程{i}"} for i in range(12)], "total": 12},
             "\n".join(f"{i + 1}. 课程{i}" for i in range(5)), 0),
            ("列出课次", "list_lectures", {"course_id": "course_1"},
             {"lectures": [{"id": "lecture_1", "title": "第一讲"}]}, "第一讲", 0),
            ("列出笔记", "search_notes", {}, {"notes": [
                {"id": self.note["id"], "title": self.note["title"]}], "total": 1}, "Browser target note", 0),
            ("列出任务", "list_tasks", {}, {"tasks": [{"id": "task_1"}]}, "任务一", 0),
            ("读取笔记 browser-note_1", "get_note_detail", {"note_id": self.note["id"]},
             {"id": self.note["id"], "title": self.note["title"], "content": "详情正文"}, "详情正文", 1),
            ("列出笔记", "search_notes", {}, {"notes": [
                {"id": self.note["id"], "title": self.note["title"]}], "total": 1}, "Browser target note", 0),
        ]
        with patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                base_url="https://example.invalid", api_key="mock", model="mock")):
            self.open_panel()
            for text, name, args, result, answer, count in cases:
                with self.subTest(name=name, text=text), \
                     patch("services.voice_agent_service._execute", return_value=result), \
                     patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", side_effect=[
                         reply(call(name, args)), reply(content=answer)]):
                    self.submit(text)
                    message = self.page.locator(".agent-panel__message--assistant").last
                    expect(message).to_contain_text(answer.split("\n")[0])
                    expect(message.locator(".agent-panel__resources a")).to_have_count(count)
                    expect(self.page.locator("[data-agent-send]")).to_be_enabled()
            expect(self.page.locator(".agent-panel__resources a")).to_have_count(1)
            self.page.reload()
            self.page.locator("[data-agent-open]").click()
            expect(self.page.locator(".agent-panel__message--assistant")).to_have_count(6)
            expect(self.page.locator(".agent-panel__resources a")).to_have_count(1)
            expect(self.page.locator(".agent-panel__message--assistant").last.locator("a")).to_have_count(0)
            self.assertFalse(self.errors, self.errors)

    def test_real_disambiguation_candidates_can_be_clicked(self):
        from tests.test_agent_note_navigation import call, reply

        self.real_agent = True
        other = {**self.note, "id": "browser-note_2", "title": "Browser alternative"}
        with patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                base_url="https://example.invalid", api_key="mock", model="mock")), \
             patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.note, other]), \
             patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", side_effect=[
                 reply(call("search_notes", {"query": "Browser"}),
                       call("open_note", {"note_id": self.note["id"]}, "call-2")), reply()]):
            self.open_panel()
            self.submit("打开标题包含“Browser”的笔记")
            entries = self.page.locator(".agent-panel__resources a")
            expect(entries).to_have_count(2)
            answer = self.page.locator(".agent-panel__message--assistant")
            expect(answer).to_contain_text("更准确的标题")
            expect(answer).not_to_contain_text("open_note")
            expect(answer).not_to_contain_text("模型")
            self.assertEqual(self.page.url, self.base_url + "/notes")
            entries.first.click()
            self.page.wait_for_url(self.base_url + "/notes/browser-note_1")
            expect(self.page.locator("#lookNoteDetail")).to_be_visible()
            self.assertFalse(self.errors, self.errors)

    def test_explicit_course_date_disambiguates_and_restores_conversation(self):
        from tests.test_agent_note_navigation import call, reply

        self.real_agent = True
        self.note.update(title="2026-09-23第5-6节", source={
            "course_name": "线性代数 B", "lecture_date": "2026-09-23", "lecture_sequence_label": "第5-6节", "account_id": "owned"})
        with patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                base_url="https://example.invalid", api_key="mock", model="mock")), \
             patch("services.voice_agent_service.search_notes_by_keyword", return_value=[self.note]), \
             patch("services.voice_agent_service.read_notes", return_value=[self.note]), \
             patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", side_effect=[
                 reply(call("search_notes", {"query": "线性代数", "course_name": "线性代数 B"})),
                 reply(call("open_note", {"note_id": self.note["id"]})), reply()]):
            self.open_panel()
            self.submit("打开 9 月 23 日线性代数 B 的笔记")
            self.page.wait_for_url(self.base_url + "/notes/browser-note_1")
            expect(self.page.locator("#lookNoteDetail")).to_be_visible()
            expect(self.page.locator("[data-agent-panel]")).to_be_visible()
            expect(self.page.locator(".agent-panel__message--assistant")).to_contain_text("正在打开")
            self.assertEqual(len(self.queries), 1)
            self.assertEqual(len(self.restores), 1)
            self.assertFalse(self.errors, self.errors)


if __name__ == "__main__":
    unittest.main()
