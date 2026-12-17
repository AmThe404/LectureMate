"""Agent keyboard/layout checks with isolated local Flask pages and Chromium."""
import json
import unittest

from tests import test_agent_reliability_browser as support
from tests import test_agent_learning_browser as rendering
from tests import test_agent_rewrite_apply_browser as browser

expect = getattr(browser, "expect", None)


class AgentBrowserFixture:
    setUp = support.AgentReliabilityBrowserTests.setUp
    _patch = support.AgentReliabilityBrowserTests._patch
    _model = staticmethod(support.AgentReliabilityBrowserTests._model)
    _note = support.AgentReliabilityBrowserTests._note
    _content = support.AgentReliabilityBrowserTests._content
    _page = support.AgentReliabilityBrowserTests._page
    _send = staticmethod(support.AgentReliabilityBrowserTests._send)


@unittest.skipIf(browser.sync_playwright is None, "Playwright is not installed")
class AgentAccessibilityBrowserTests(AgentBrowserFixture, unittest.TestCase):
    def test_nonmodal_desktop_panel_allows_keyboard_focus_back_to_page(self):
        with self._page() as page:
            page.set_viewport_size({"width": 1360, "height": 900})
            page.locator("[data-agent-open]").click()
            expect(page.locator("[data-agent-panel]")).to_have_attribute("aria-modal", "false")
            page.locator("[data-agent-send]").focus()
            page.keyboard.press("Tab")
            page.wait_for_function("!document.querySelector('[data-agent-panel]').contains(document.activeElement)", timeout=3000)
            expect(page.locator("main :focus")).to_have_count(1)
            expect(page.locator("main :focus")).to_be_visible()

    def test_busy_mobile_modal_traps_only_visible_enabled_controls(self):
        with self._page() as page:
            page.set_viewport_size({"width": 390, "height": 844})
            pending = []
            page.route("**/api/voice-agent/query", lambda route: pending.append(route))
            page.locator("[data-agent-open]").click()
            with page.expect_request("**/api/voice-agent/query"):
                self._send(page, "普通提问")
            expect(page.locator("[data-agent-send]")).to_be_disabled()
            page.wait_for_function("document.querySelector('[data-agent-messages]').getAttribute('aria-busy') === 'true'")
            close = page.locator("[data-agent-close]")
            close.focus()
            page.keyboard.press("Tab")
            expect(close).to_be_focused()
            page.keyboard.press("Shift+Tab")
            expect(close).to_be_focused()
            self.assertEqual(len(pending), 1)
            pending[0].fulfill(content_type="application/json", body=json.dumps({"success": True, "data": {
                "answer": "已完成", "actions": [], "links": [], "visible_revision": 1}}))
            expect(page.locator("[data-agent-send]")).to_be_enabled()

    def test_open_panel_updates_modal_and_backdrop_when_viewport_changes(self):
        with self._page() as page:
            page.set_viewport_size({"width": 1360, "height": 900})
            page.locator("[data-agent-open]").click()
            panel = page.locator("[data-agent-panel]")
            expect(panel).to_have_attribute("aria-modal", "false")
            page.set_viewport_size({"width": 390, "height": 844})
            expect(panel).to_have_attribute("aria-modal", "true")
            expect(page.locator("[data-agent-backdrop]")).to_be_visible()
            page.set_viewport_size({"width": 1360, "height": 900})
            expect(panel).to_have_attribute("aria-modal", "false")
            expect(page.locator("[data-agent-backdrop]")).to_be_hidden()


@unittest.skipIf(browser.sync_playwright is None, "Playwright is not installed")
class AgentLongContentBrowserTests(AgentBrowserFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Existing pinned assets only; an absent cache is an explicit skip.
        rendering.AgentLearningBrowserTests.setUpClass.__func__(cls)

    _enable_real_math = rendering.AgentLearningBrowserTests._enable_real_math

    def test_wide_table_and_long_reply_scroll_inside_panel_at_desktop_and_mobile(self):
        headers = [f"较长的课程字段{index}" for index in range(16)]
        table = "|" + "|".join(headers) + "|\n|" + "|".join(["---"] * 16) + "|\n"
        table += "\n".join("|" + "|".join([f"数据{row}-{column}" for column in range(16)]) + "|" for row in range(6))
        answer = "# 课程比较\n\n" + table + "\n\n" + "长文本连续讲解。" * 2000 + "\n\n回答结束标记。"
        with self._page() as page:
            self._enable_real_math(page)
            page.route("**/api/voice-agent/query", lambda route: route.fulfill(content_type="application/json", body=json.dumps({
                "success": True, "data": {"answer": answer, "actions": [], "links": [], "visible_revision": 1}})))
            for width in (1360, 390):
                with self.subTest(width=width):
                    page.set_viewport_size({"width": width, "height": 844})
                    page.locator("[data-agent-open]").click()
                    self._send(page, "展示课程比较")
                    reply = page.locator(".agent-panel__message--assistant .agent-panel__message-content").last
                    expect(reply.locator("table")).to_have_count(1)
                    expect(reply).to_contain_text("回答结束标记。")
                    self.assertEqual(reply.locator("th").count(), 16)
                    self.assertTrue(reply.locator("table").evaluate("element => element.scrollWidth > element.clientWidth"))
                    self.assertFalse(page.evaluate("document.documentElement.scrollWidth > innerWidth"))
                    page.locator("[data-agent-messages]").evaluate("element => { element.scrollTop = element.scrollHeight; }")
                    expect(page.locator("[data-agent-send]")).to_be_visible()
                    page.locator("[data-agent-close]").click()
