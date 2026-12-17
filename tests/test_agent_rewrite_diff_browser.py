"""Real Chromium/Flask/Note IO; no remote CDN, model, or user data."""
import tempfile
import unittest
from pathlib import Path

from tests import test_agent_rewrite_apply_browser as support


@unittest.skipIf(support.sync_playwright is None, 'Playwright is not installed')
class RewriteDiffBrowserTests(unittest.TestCase):
    setUp = support.AgentRewriteApplyBrowserTests.setUp
    _patch = support.AgentRewriteApplyBrowserTests._patch
    _model = staticmethod(support.AgentRewriteApplyBrowserTests._model)
    _note = support.AgentRewriteApplyBrowserTests._note
    _content = support.AgentRewriteApplyBrowserTests._content
    _page = support.AgentRewriteApplyBrowserTests._page
    _send = staticmethod(support.AgentRewriteApplyBrowserTests._send)
    _set_content = support.AgentRewriteApplyBrowserTests._set_content

    def test_exact_highlights_for_add_delete_replace_and_identical_chinese(self):
        expect = support.expect
        for before, after, deleted, added in [
            ('课堂内容。', '课堂新内容。', '', '新'),
            ('课堂多余内容。', '课堂内容。', '多余', ''),
            ('事务保证一致性。', '事务保持正确。', '证一致性', '持正确'),
            ('完全相同。', '完全相同。', '', ''),
        ]:
            with self.subTest(before=before):
                self._set_content(before)
                self.rewrite.return_value = {'rewritten_content': after}
                with self._page() as page:
                    page.locator('[data-agent-open]').click()
                    self._send(page, '改写全文')
                    preview = page.locator('[data-rewrite-result-id]')
                    expect(preview.locator('[data-rewrite-mode="diff"]')).to_have_attribute('aria-pressed', 'true')
                    self.assertEqual(preview.locator('[data-rewrite-text="original"]').text_content(), before)
                    self.assertEqual(preview.locator('[data-rewrite-text="rewritten"]').text_content(), after)
                    self.assertEqual(''.join(preview.locator('del').all_text_contents()), deleted)
                    self.assertEqual(''.join(preview.locator('ins').all_text_contents()), added)
                    if deleted:
                        expect(preview.locator('del').first).to_have_css('text-decoration-line', 'line-through')
                        expect(preview.locator('del').first).to_have_css('color', 'rgb(220, 38, 38)')
                    if added:
                        expect(preview.locator('ins').first).to_have_css('color', 'rgb(21, 128, 61)')
                    if deleted and added:
                        page.locator('html').evaluate("el => { el.dataset.theme = 'dark'; }")
                        expect(preview.locator('del').first).to_have_css('color', 'rgb(249, 112, 102)')
                        expect(preview.locator('ins').first).to_have_css('color', 'rgb(108, 233, 166)')
                    self.assertEqual(self._content(), before)

    def test_second_paragraph_toggle_is_cached_and_applies_only_canonical_text(self):
        expect = support.expect
        original = '第一段。\n\n事务保证一致性。\n\n最后一段。'
        self._set_content(original)
        self.rewrite.return_value = {'rewritten_content': '事务保持正确。'}
        with self._page() as page:
            page.evaluate('''() => {
                window.diffCalls = 0;
                const diffArrays = window.Diff.diffArrays;
                window.Diff.diffArrays = (...args) => { window.diffCalls++; return diffArrays(...args); };
            }''')
            page.locator('[data-agent-open]').click()
            self._send(page, '改写第二段')
            preview = page.locator('[data-rewrite-result-id]')
            expect(preview).to_contain_text('第 2 段')
            expect(preview).not_to_contain_text('第一段。')
            expect(preview.locator('del')).to_have_text('证一致性')
            expect(preview.locator('ins')).to_have_text('持正确')
            calls = page.evaluate('window.diffCalls')
            self.assertEqual(calls, 1)
            for _ in range(3):
                preview.get_by_role('button', name='纯文本', exact=True).click()
                expect(preview.locator('del, ins')).to_have_count(0)
                self.assertEqual(preview.locator('[data-rewrite-text="original"]').text_content(), '事务保证一致性。')
                self.assertEqual(preview.locator('[data-rewrite-text="rewritten"]').text_content(), '事务保持正确。')
                preview.get_by_role('button', name='差异对比', exact=True).click()
                expect(preview.locator('ins')).to_have_text('持正确')
            self.assertEqual(page.evaluate('window.diffCalls'), calls)
            self.assertEqual(self.rewrite.call_count, 1)
            self.assertEqual(len(self.queries), 1)
            page.screenshot(path=str(Path(tempfile.gettempdir()) / 'lecturemate-rewrite-diff.png'), full_page=True)
            page.set_viewport_size({'width': 390, 'height': 844})
            self.assertFalse(preview.evaluate('el => el.scrollWidth > el.clientWidth'))
            preview.get_by_role('button', name='纯文本', exact=True).click()
            preview.get_by_role('button', name='应用', exact=True).click()
            expect(preview.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
            expected = original.replace('事务保证一致性。', '事务保持正确。')
            expect(page.locator('#manualNoteContent')).to_have_text(expected)
            self.assertEqual(self._content(), expected)
            self.assertEqual(len(self.applies), 1)
            page.reload()
            page.locator('[data-agent-open]').click()
            for internal in ['"added"', '"removed"', 'note_hash', 'result_id']:
                expect(page.locator('[data-agent-messages]')).not_to_contain_text(internal)
            expect(page.locator('[data-rewrite-mode]')).to_have_count(0)

    def test_raw_markdown_xss_whitespace_and_formula_preview_stays_literal(self):
        expect = support.expect
        original = '# 标题\n\n$$x=1$$\n\n```js\nconst x = "<img src=x onerror=alert(1)>";\n```\n\n[链接](https://a.test) ![图](a.png)\n\n</pre><script>window.diffXss = true</script>\n\n空格  保留。'
        rewritten = original.replace('x=1', 'x=2').replace('a.test', 'b.test').replace('空格  ', '空格 ')
        self._set_content(original)
        self.rewrite.return_value = {'rewritten_content': rewritten}
        with self._page() as page:
            page.locator('[data-agent-open]').click()
            self._send(page, '改写整篇笔记')
            preview = page.locator('[data-rewrite-result-id]')
            expect(preview.locator('[data-rewrite-text="rewritten"]')).to_be_visible()
            for mode in ['差异对比', '纯文本']:
                preview.get_by_role('button', name=mode, exact=True).click()
                self.assertEqual(preview.locator('[data-rewrite-text="original"]').text_content(), original)
                self.assertEqual(preview.locator('[data-rewrite-text="rewritten"]').text_content(), rewritten)
                expect(preview.locator('img, script, a, iframe, .katex')).to_have_count(0)
                self.assertIsNone(page.evaluate('window.diffXss'))
            preview.get_by_role('button', name='应用', exact=True).click()
            expect(preview.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
            self.assertEqual(self._content(), rewritten)

    def test_high_complexity_diff_falls_back_and_remains_applicable(self):
        expect = support.expect
        self._set_content('甲' * 5000)
        rewritten = '乙' * 5000
        self.rewrite.return_value = {'rewritten_content': rewritten}
        with self._page() as page:
            page.locator('[data-agent-open]').click()
            self._send(page, '改写全文')
            preview = page.locator('[data-rewrite-result-id]')
            expect(preview).to_contain_text('已使用纯文本展示')
            expect(preview.get_by_role('button', name='差异对比', exact=True)).to_be_disabled()
            expect(preview.get_by_role('button', name='纯文本', exact=True)).to_have_attribute('aria-pressed', 'true')
            self.assertEqual(preview.locator('[data-rewrite-text="rewritten"]').text_content(), rewritten)
            preview.get_by_role('button', name='应用', exact=True).click()
            expect(preview.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
            self.assertEqual(self._content(), rewritten)

    def test_over_limit_target_is_rejected_before_model_without_preview_or_write(self):
        expect = support.expect
        self._set_content('😀' * 5001)
        with self._page() as page:
            page.locator('[data-agent-open]').click()
            self._send(page, '改写全文')
            expect(page.locator('[data-agent-messages]')).to_contain_text('不超过 5000 字符')
            expect(page.locator('[data-rewrite-result-id]')).to_have_count(0)
            self.rewrite.assert_not_called()
            self.assertFalse(self.applies)
            self.assertEqual(self._content(), self.original)
