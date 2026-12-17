"""Real Chromium + isolated Flask; model and deliberate failures are controlled."""
import json
import tempfile
import unittest
from pathlib import Path

from tests import test_agent_rewrite_apply_browser as support


@unittest.skipIf(support.sync_playwright is None, "Playwright is not installed")
class StatusDisplayBrowserTests(unittest.TestCase):
    setUp = support.AgentRewriteApplyBrowserTests.setUp
    _patch = support.AgentRewriteApplyBrowserTests._patch
    _model = staticmethod(support.AgentRewriteApplyBrowserTests._model)
    _page = support.AgentRewriteApplyBrowserTests._page
    _send = staticmethod(support.AgentRewriteApplyBrowserTests._send)

    def test_failed_query_is_one_receipt_after_reload_and_next_dialogue_still_works(self):
        with self._page() as page:
            def reject(route):
                route.fulfill(status=400, content_type="application/json", body=json.dumps({"success": False, "message": "本次请求未完成，请重试。"}))
            page.route("**/api/voice-agent/query", reject)
            page.locator('[data-agent-open]').click()
            welcome = page.locator('[data-agent-welcome]')
            support.expect(welcome.get_by_role('heading')).to_have_text('想查什么？')
            support.expect(welcome.locator('p')).to_have_text('例如，帮我找一下最近的课堂笔记。')
            support.expect(welcome.locator('.agent-panel__welcome-icon')).to_be_visible()
            support.expect(page.locator('[data-agent-panel]').get_by_text('数据与隐私', exact=True)).to_have_count(0)
            with page.expect_response(lambda response: response.url.endswith('/events')) as saved:
                self._send(page, '读取笔记')
            self.assertEqual(saved.value.status, 200)
            log = page.locator('[data-agent-messages]')
            support.expect(log.locator('[data-event-id]')).to_have_count(1)
            support.expect(log).to_contain_text('本次请求未完成')
            support.expect(page.locator('[data-agent-status]')).to_be_hidden()
            page.reload()
            page.locator('[data-agent-open]').click()
            support.expect(log.locator('[data-event-id]')).to_have_count(1)
            page.unroute('**/api/voice-agent/query', reject)
            self._send(page, '改写当前笔记')
            support.expect(log.locator('[data-rewrite-result-id]')).to_have_count(1)
            support.expect(log.locator('[data-event-id]')).to_have_count(1)
            self.assertNotIn('本次请求未完成', self.queries[-1]['text'])

    def test_local_preview_cancel_remains_readable_after_reload_without_writing_note(self):
        from services.note_service import read_notes
        with self._page() as page:
            page.locator('[data-agent-open]').click()
            self._send(page, '改写当前笔记')
            preview = page.locator('[data-rewrite-result-id]')
            with page.expect_response(lambda response: response.url.endswith('/events')):
                preview.get_by_role('button', name='取消', exact=True).click()
            support.expect(page.locator('[data-agent-messages]').get_by_text('已取消编辑，笔记未修改。', exact=True)).to_have_count(1)
            page.reload()
            page.locator('[data-agent-open]').click()
            support.expect(page.locator('[data-agent-messages]').get_by_text('已取消编辑，笔记未修改。', exact=True)).to_have_count(1)
            self.assertEqual(self.applies, [])
            self.assertEqual(read_notes()[0]['content'], self.original)

    def test_desktop_mobile_layout_scrolling_and_plain_text_receipts(self):
        from routes.voice_agent_routes import conversation_store
        cid = conversation_store.create('rewrite-browser')
        for index in range(30):
            conversation_store.begin('rewrite-browser', cid)
            conversation_store.finish('rewrite-browser', cid, visible_response=(f'问题 {index}', '回答内容。' * 20))
        conversation_store.record_event('rewrite-browser', cid, 'layout-event', '<img src=x onerror=alert(1)>操作失败' + '长文本' * 80)
        with self._page() as page:
            page.evaluate("cid => sessionStorage.setItem('lectureMateAgent:rewrite-browser', cid)", cid)
            page.reload()
            page.locator('[data-agent-open]').click()
            support.expect(page.locator('[data-event-id]')).to_have_count(1)
            for width, height in ((1440, 900), (390, 844)):
                page.set_viewport_size({'width': width, 'height': height})
                panel = page.locator('[data-agent-panel]')
                log = page.locator('[data-agent-messages]')
                self.assertTrue(log.evaluate('(e) => e.scrollHeight > e.clientHeight'))
                self.assertTrue(panel.evaluate('(e) => e.scrollWidth <= e.clientWidth + 1'))
                box = page.locator('[data-agent-form]').bounding_box()
                self.assertGreaterEqual(box['x'], 0)
                self.assertLessEqual(box['x'] + box['width'], width + 1)
                self.assertLessEqual(box['y'] + box['height'], height + 1)
                button_shape = '(element) => { const css = getComputedStyle(element); return [css.width, css.height, css.borderRadius]; }'
                send_shape = panel.locator('[data-agent-send]').evaluate(button_shape)
                self.assertEqual(send_shape, panel.locator('[data-agent-record]').evaluate(button_shape))
                self.assertEqual(send_shape, ['38px', '38px', '50%'] if width == 1440 else ['36px', '36px', '50%'])
                support.expect(page.locator('[data-agent-status]')).to_be_hidden()
                support.expect(log.locator('[data-event-id] img')).to_have_count(0)
                log.evaluate('(e) => e.scrollTop = 0')
                page.locator('[data-agent-close]').click()
                page.locator('[data-agent-open]').click()
                self.assertEqual(log.evaluate('(e) => e.scrollTop'), 0)
                # Screenshot is a temporary QA artifact, not repository/runtime data.
                log.evaluate('(e) => e.scrollTop = e.scrollHeight')
                page.screenshot(path=str(Path(tempfile.gettempdir()) / f'lecturemate-status-{width}.png'))
