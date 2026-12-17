"""Learning -> historical edit through real Flask, isolated storage and Chromium.

Only generation is mocked. Pinned browser libraries come from an existing
temporary asset cache; these tests never download dependencies or call a model.
"""
import os
import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from tests import test_agent_rewrite_apply_browser as support


CDN = 'https://cdn.jsdelivr.net/npm/'
EXPLANATION = (
    '范德蒙德行列式的每一列对应一个变量，行依次使用零次幂、一次幂和更高次幂。\n\n'
    r'$$D_n=\prod_{1\le j<i\le n}(x_i-x_j)$$' + '\n\n'
    '### 二阶计算\n\n'
    r'$$\begin{vmatrix}1&1\\x_1&x_2\end{vmatrix}=x_2-x_1$$' + '\n\n'
    '先用主对角线乘积减去副对角线乘积。变量相等时，两列相同，所以行列式为零。'
)
SECOND_EXPLANATION = (
    '先明确符号：$x_1$ 和 $x_2$ 是两个数，而行列式给出一个数值。\n\n'
    r'$$\begin{vmatrix}1&1\\x_1&x_2\end{vmatrix}=1\cdot x_2-1\cdot x_1=x_2-x_1$$' + '\n\n'
    '这里没有省略步骤：先乘两条对角线，再相减。讲解第一版结束。'
)
EXAMPLE = (
    '具体例子：令 $x_1=2$、$x_2=5$。\n\n'
    r'$$\begin{vmatrix}1&1\\2&5\end{vmatrix}=1\times5-1\times2=3$$' + '\n\n'
    '先算两个乘积，再计算差值，结果为三。算例第二版结束。'
)


@unittest.skipIf(support.sync_playwright is None, 'Playwright is not installed')
class AgentLearningBrowserTests(unittest.TestCase):
    # Borrow fixture helpers without inheriting or re-running its old tests.
    setUp = support.AgentRewriteApplyBrowserTests.setUp
    _patch = support.AgentRewriteApplyBrowserTests._patch
    _model = staticmethod(support.AgentRewriteApplyBrowserTests._model)
    _note = support.AgentRewriteApplyBrowserTests._note
    _content = support.AgentRewriteApplyBrowserTests._content
    _page = support.AgentRewriteApplyBrowserTests._page
    _send = staticmethod(support.AgentRewriteApplyBrowserTests._send)
    _set_content = support.AgentRewriteApplyBrowserTests._set_content

    @classmethod
    def setUpClass(cls):
        cache = Path(os.environ.get('LECTUREMATE_RENDER_ASSETS',
                                    str(Path(tempfile.gettempdir()) / 'lecturemate-render-assets')))
        names = ['marked@15.0.12/lib/marked.umd.js', 'dompurify@3.2.4/dist/purify.min.js',
                 'katex@0.16.22/dist/katex.min.js', 'katex@0.16.22/dist/katex.min.css']
        try:
            cls.assets = {CDN + name: (cache / name).read_bytes() for name in names}
            css = cls.assets[CDN + names[-1]].decode()
            for font in re.findall(r'url\((fonts/[^)]+\.woff2)\)', css):
                name = 'katex@0.16.22/dist/' + font
                cls.assets[CDN + name] = (cache / name).read_bytes()
        except OSError as exc:
            raise unittest.SkipTest('Pinned rendering asset cache is unavailable') from exc

    def _enable_real_math(self, page):
        def asset(route):
            body = self.assets.get(route.request.url)
            if body is None:
                route.abort()
                return
            path = urlsplit(route.request.url).path
            mime = 'text/css' if path.endswith('.css') else 'font/woff2' if path.endswith('.woff2') else 'text/javascript'
            route.fulfill(body=body, content_type=mime, headers={'Access-Control-Allow-Origin': '*'})
        # New routes precede the fixture's all-requests Flask interceptor.
        page.route(CDN + '**', asset)
        page.add_style_tag(url=CDN + 'katex@0.16.22/dist/katex.min.css')

    def _assert_restored(self, page, expected, explanation_marker):
        expect = support.expect
        page.reload()
        expect(page.locator('#manualNoteContent')).to_have_text(expected)
        page.locator('[data-agent-open]').click()
        messages = page.locator('[data-agent-messages]')
        expect(messages).to_contain_text(explanation_marker)
        expect(messages.locator('.katex-display')).not_to_have_count(0)
        expect(page.locator('[data-rewrite-result-id]')).to_have_count(0)
        expect(messages.get_by_role('button', name='应用', exact=True)).to_have_count(0)
        expect(messages).not_to_contain_text('note_hash')
        expect(messages).not_to_contain_text('source_message_id')
        self.assertEqual(self._content(), expected)

    def test_general_explanation_then_replace_sixth_section_and_restore(self):
        expect = support.expect
        prefix = '# 线性代数\n\n一、基础\n\n保留的基础内容。\n\n六、范德蒙德行列式\n\n'
        suffix = '\n\n七、应用\n\n保留的后续内容。\n'
        original = prefix + '旧的简略讲解。' + suffix
        self._set_content(original)
        generator = self._patch('services.agent_note_edit_service.generate_note_explanation', return_value=EXPLANATION)
        with self._page() as page:
            self._enable_real_math(page)
            page.locator('[data-agent-open]').click()
            self._send(page, '详细讲解范德蒙德行列式')
            reply = page.locator('.agent-panel__message--assistant .agent-panel__message-content').last
            expect(reply).to_contain_text('变量相等时，两列相同')
            expect(reply.locator('.katex-display')).to_have_count(2)
            expect(reply.locator('.math-render-error')).to_have_count(0)
            expect(page.locator('[data-rewrite-result-id]')).to_have_count(0)
            self.assertEqual(self._content(), original)
            self._send(page, '把你刚才讲的内容替换笔记中的六、范德蒙德行列式部分')
            preview = page.locator('[data-rewrite-result-id]')
            expect(preview).to_have_attribute('data-edit-mode', 'replace')
            expect(preview).to_contain_text('六、范德蒙德行列式')
            self.assertEqual(preview.locator('[data-rewrite-text="original"]').text_content(), '旧的简略讲解。')
            self.assertEqual(preview.locator('[data-rewrite-text="rewritten"]').text_content(), EXPLANATION)
            expect(preview.locator('del')).not_to_have_count(0)
            expect(preview.locator('ins')).not_to_have_count(0)
            self.assertEqual(generator.call_count, 1)
            self.rewrite.assert_not_called()
            self.assertEqual(self._content(), original)
            preview.get_by_role('button', name='应用', exact=True).evaluate('button => { button.click(); button.click(); }')
            expect(preview.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
            expected = prefix + EXPLANATION + suffix
            expect(page.locator('#manualNoteContent')).to_have_text(expected)
            self.assertEqual(self._content(), expected)
            self.assertEqual(len(self.applies), 1)
            self.assertEqual(len(self.queries), 2)
            self._assert_restored(page, expected, '变量相等时，两列相同')
            self.assertEqual(generator.call_count, 1)

    def test_second_paragraph_followup_example_then_append_only_latest_reply(self):
        expect = support.expect
        original = '第一段：课堂背景。\n\n第二段：二阶行列式等于两个对角线乘积之差。\n\n第三段：保留内容。'
        self._set_content(original)
        generator = self._patch('services.agent_note_service.generate_note_explanation',
                                side_effect=[SECOND_EXPLANATION, EXAMPLE])
        with self._page() as page:
            self._enable_real_math(page)
            page.locator('[data-agent-open]').click()
            self._send(page, '笔记第二段我没看懂，请详细讲解，不要跳步')
            replies = page.locator('.agent-panel__message--assistant .agent-panel__message-content')
            expect(replies.last).to_contain_text('讲解第一版结束')
            expect(replies.last.locator('.katex-display')).to_have_count(1)
            self.assertEqual(generator.call_args.args[0], '第二段：二阶行列式等于两个对角线乘积之差。')
            self.assertEqual(self._content(), original)
            expect(page.locator('[data-rewrite-result-id]')).to_have_count(0)
            self._send(page, '再补充一个具体例子')
            expect(replies.last).to_contain_text('算例第二版结束')
            expect(replies.last.locator('.katex-display')).to_have_count(1)
            self.assertEqual(generator.call_count, 2)
            self.assertEqual(generator.call_args.kwargs['previous_text'], SECOND_EXPLANATION)
            self.assertEqual(self._content(), original)
            expect(page.locator('[data-rewrite-result-id]')).to_have_count(0)
            self._send(page, '把现在这段讲解追加到笔记最后')
            preview = page.locator('[data-rewrite-result-id]')
            expect(preview).to_have_attribute('data-edit-mode', 'append')
            expect(preview).to_contain_text('笔记末尾')
            self.assertEqual(preview.locator('[data-rewrite-text="original"]').text_content(), '')
            self.assertEqual(preview.locator('[data-rewrite-text="rewritten"]').text_content(), EXAMPLE)
            expect(preview.locator('del')).to_have_count(0)
            self.assertEqual(''.join(preview.locator('ins').all_text_contents()), EXAMPLE)
            self.assertEqual(generator.call_count, 2)
            self.rewrite.assert_not_called()
            self.assertEqual(self._content(), original)
            preview.get_by_role('button', name='应用', exact=True).evaluate('button => { button.click(); button.click(); }')
            expect(preview.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
            expected = original + '\n\n' + EXAMPLE
            expect(page.locator('#manualNoteContent')).to_have_text(expected)
            self.assertEqual(self._content(), expected)
            self.assertNotIn(SECOND_EXPLANATION, self._content())
            self.assertEqual(self._content().count('算例第二版结束'), 1)
            self.assertEqual(len(self.applies), 1)
            self.assertEqual(len(self.queries), 3)
            self._assert_restored(page, expected, '算例第二版结束')
            self.assertEqual(generator.call_count, 2)
