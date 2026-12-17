"""Agent navigation/lifecycle regressions on real Chromium and isolated Flask IO.

Only model responses are scripted. Resource navigation keeps Flask's real
permission check and redirect; no external model or renderer is contacted.
"""
import unittest
import threading
from contextlib import contextmanager
from urllib.parse import urlsplit

from werkzeug.serving import make_server

from tests import test_agent_rewrite_apply_browser as support
from tests.test_agent_note_navigation import call, reply


@unittest.skipIf(support.sync_playwright is None, "Playwright is not installed")
class AgentReliabilityBrowserTests(unittest.TestCase):
    setUp = support.AgentRewriteApplyBrowserTests.setUp
    _patch = support.AgentRewriteApplyBrowserTests._patch
    _model = staticmethod(support.AgentRewriteApplyBrowserTests._model)
    _note = support.AgentRewriteApplyBrowserTests._note
    _content = support.AgentRewriteApplyBrowserTests._content
    _send = staticmethod(support.AgentRewriteApplyBrowserTests._send)

    @contextmanager
    def _page(self, path="/edit?id=rewrite-note"):
        # A real local HTTP server also handles redirect-chain requests. A
        # fulfilled synthetic 302 can leave Chromium's redirect destination
        # outside the route harness and only prove the URL, with an empty body.
        server = make_server("127.0.0.1", 0, self.app)
        self.base_url = f"http://127.0.0.1:{server.server_port}"
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with support.sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context(viewport={"width": 1100, "height": 800})
                    context.add_cookies([{"name": "session", "value": self.client.get_cookie("session").value,
                                          "url": self.base_url}])
                    page = context.new_page()
                    page.on("pageerror", lambda error: self.errors.append(str(error)))
                    page.route("**/*", lambda route: route.continue_()
                               if urlsplit(route.request.url).hostname == "127.0.0.1" else route.abort())
                    page.goto(self.base_url + path)
                    support.expect(page.locator("#noteEditor")).to_have_text(self.original)
                    page.wait_for_function("window.lectureMateAgentCanApplyNote?.('rewrite-note')")
                    yield page
                    self.assertFalse(self.errors, self.errors)
                finally:
                    browser.close()
        finally:
            server.shutdown()
            worker.join(timeout=5)
            server.server_close()

    def _open_model(self, target="rewrite-note"):
        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools",
                    new=lambda _provider, messages, *_args, **_kwargs:
                    reply(call("open_note", {"note_id": target})) if messages[-1]["role"] == "user"
                    else reply(content="正在打开笔记。"))

    def test_dirty_editor_blocks_automatic_navigation_until_saved(self):
        self._open_model()
        with self._page() as page:
            draft = "尚未保存的独立课堂补充。"
            page.locator("#noteEditor").fill(draft)
            page.locator("[data-agent-open]").click()
            self._send(page, "打开笔记 rewrite-note")
            support.expect(page.locator("[data-agent-status]")).to_contain_text("未保存")
            self.assertIn("/edit?", page.url)
            support.expect(page.locator("#noteEditor")).to_have_text(draft)
            self.assertEqual(self._content(), self.original)
            page.locator("[data-agent-close]").click()
            page.locator("#saveNoteButton").click()
            support.expect(page.locator("#noteMessage")).to_contain_text("笔记更新成功")
            page.locator("[data-agent-open]").click()
            self._send(page, "打开笔记 rewrite-note")
            support.expect(page).to_have_url(self.base_url + "/notes/rewrite-note")
            support.expect(page.locator("#manualNoteContent")).to_have_text(draft)

    def test_dirty_editor_blocks_other_note_candidate_link(self):
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE

        original = self._note()
        other = {**original, "id": "other-note", "title": "数据库复习"}
        write_json_list(DATA_FILE, [original, other])
        self._patch("services.voice_agent_service.search_notes_by_keyword", return_value=[original, other])
        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", side_effect=[
            reply(call("search_notes", {"query": "数据库"}),
                  call("open_note", {"note_id": "other-note"}, "second")), reply(),
        ])
        with self._page() as page:
            page.locator("#noteEditor").fill("保留候选导航前的未保存草稿。")
            page.locator("[data-agent-open]").click()
            self._send(page, "打开标题包含数据库的笔记")
            entries = page.locator(".agent-panel__resources a")
            support.expect(entries).to_have_count(2)
            page.locator(".agent-panel__resources a[href$='/other-note']").click()
            support.expect(page.locator("[data-agent-status]")).to_contain_text("未保存")
            self.assertIn("/edit?", page.url)
            support.expect(page.locator("#noteEditor")).to_have_text("保留候选导航前的未保存草稿。")
            self.assertEqual(self._content(), self.original)

    def test_new_unsaved_note_blocks_navigation_and_clean_editor_can_leave(self):
        self._open_model()
        with self._page() as page:
            loading = []
            def delay_folders(route):
                loading.append(route)
            page.route("**/api/folders", delay_folders)
            with page.expect_request("**/api/folders"):
                page.goto(self.base_url + "/notes/new")
            page.wait_for_function("typeof window.lectureMateAgentCanNavigate === 'function'")
            self.assertFalse(page.evaluate("window.lectureMateAgentCanNavigate()"))
            support.expect(page.locator("#noteEditor")).not_to_be_editable()
            loading[0].continue_()
            page.unroute("**/api/folders", delay_folders)
            page.wait_for_function("window.lectureMateAgentCanNavigate?.() === true")
            page.locator("#noteEditor").fill("尚未创建笔记的正文。")
            page.locator("[data-agent-open]").click()
            self._send(page, "打开笔记 rewrite-note")
            support.expect(page.locator("[data-agent-status]")).to_contain_text("未保存")
            self.assertEqual(page.url, self.base_url + "/notes/new")
            support.expect(page.locator("#noteEditor")).to_have_text("尚未创建笔记的正文。")
            self.assertEqual(self._content(), self.original)
            page.goto(self.base_url + "/edit?id=rewrite-note")
            support.expect(page.locator("#noteEditor")).to_have_text(self.original)
            page.locator("[data-agent-open]").click()
            self._send(page, "打开笔记 rewrite-note")
            support.expect(page).to_have_url(self.base_url + "/notes/rewrite-note")
            support.expect(page.locator("#manualNoteContent")).to_have_text(self.original)
