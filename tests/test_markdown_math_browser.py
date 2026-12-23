"""Chromium acceptance on isolated Flask pages; no model or user data access.

Pinned production CDN assets are downloaded into memory once. No packages or
models are installed. Offline environments explicitly skip this browser suite.
"""
import json
import os
import re
import unittest
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen
from unittest.mock import patch

from tests.latex_fixtures import DISPLAY_MATRIX, MULTILINE_INLINE, VANDERMONDE

try:
    from playwright.sync_api import sync_playwright, expect
except ImportError:
    sync_playwright = None

CDN = "https://cdn.jsdelivr.net/npm/"
MATH = [r"$x_i$", r"$x_i^2$", r"\(x_i^2\)", r"\[x_i^2\]",
        r"$$\prod_{1\le j<i\le n}(x_i-x_j)$$", r"$\{x_i\}$", r"$a*b*c$",
        r"$$\begin{matrix}1&2\\3&4\end{matrix}$$",
        r"$$\int_0^1\frac{x_i^2}{\sqrt{1+x}}\,dx$$",
        r"$$\begin{pmatrix}\frac{1}{x}&2\\3&\frac{4}{y}\end{pmatrix}$$"]
NUMERIC_RANGES = "概率与损失可用 0~1 之间的数值表示，也可用 0~100 表示。"
SELECTION_SOURCE = (
    "# 标题\n\n**矩阵的秩**\n\n😀重点和重点\n\n**定义**及后文\n\n"
    "公式 $x_i$ 见例。\n\n- 列表内容\n\n正文结束"
)
SOURCE = ("# 标题\n\n**粗体** 与 *斜体*\n\n- 第一项\n- 第二项\n\n"
          + "\n\n".join("中文 mixed " + item for item in MATH)
          + "\n\n`$code$`\n\n```latex\n$$code$$\n\\(code\\)\n```\n\n"
          + r"$$" + "+".join(["x_i"] * 100) + r"$$")


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class MarkdownMathBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.assets = {}
        def download(url):
            # Optional caller-provided cache of these exact pinned CDN paths.
            # Useful in offline CI and avoids repeated downloads during debugging.
            cache = os.environ.get("LECTUREMATE_RENDER_ASSETS")
            if cache:
                return (Path(cache) / url.removeprefix(CDN)).read_bytes()
            for attempt in range(3):
                try:
                    return urlopen(url, timeout=20).read()
                except OSError:
                    if attempt == 2:
                        raise
        try:
            for name in ["marked@15.0.12/lib/marked.umd.js", "dompurify@3.2.4/dist/purify.min.js",
                         "katex@0.16.22/dist/katex.min.js",
                         "katex@0.16.22/dist/katex.min.css"]:
                cls.assets[CDN + name] = download(CDN + name)
            # Fetch fonts before Playwright starts, so a CDN outage is a clear
            # environment skip rather than an exception inside a route handler.
            css = cls.assets[CDN + "katex@0.16.22/dist/katex.min.css"].decode()
            for font in re.findall(r"url\((fonts/[^)]+\.woff2)\)", css):
                url = CDN + "katex@0.16.22/dist/" + font
                cls.assets[url] = download(url)
        except OSError as exc:
            raise unittest.SkipTest("Pinned rendering CDN unavailable") from exc
        from app import create_app
        with patch("app.should_start_processing_task_worker", return_value=False), patch("app.acquire_single_process_lock"):
            cls.app = create_app()
        cls.app.config.update(TESTING=True, SECRET_KEY="math-browser-isolated")
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch(headless=True)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="math-browser", username="math-browser")
        self.history, self.errors, self.console_errors = [], [], []
        self.blocked_asset = None
        self.note_query = None
        self.context = self.browser.new_context(viewport={"width": 1280, "height": 900})
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.on("console", lambda msg: self.console_errors.append(msg.text) if msg.type == "error" else None)
        self.page.route("**/*", self.serve)

    def serve(self, route):
        req, url = route.request, urlsplit(route.request.url)
        if req.url.startswith(CDN):
            if self.blocked_asset and self.blocked_asset in req.url:
                route.abort()
                return
            if req.url in self.assets:
                mime = "text/css" if url.path.endswith(".css") else "font/woff2" if "/fonts/" in url.path else "text/javascript"
                route.fulfill(body=self.assets[req.url], content_type=mime, headers={"Access-Control-Allow-Origin": "*"})
                return
        if url.hostname != "lecturemate.test":
            route.abort()
            return
        path = url.path
        data = None
        if path == "/api/voice-agent/query":
            self.note_query = req.post_data_json
            self.history = [{"role": "user", "content": req.post_data_json["text"]}, {"role": "assistant", "content": SOURCE}]
            data = {"answer": SOURCE, "conversation_id": "math-session", "actions": [], "links": []}
        elif path == "/api/voice-agent/conversations":
            data = {"conversation_id": "math-session", "action_csrf": "test"}
        elif path.startswith("/api/voice-agent/conversations/"):
            data = {"messages": self.history, "processing": False, "actions": [], "action_csrf": "test"}
        elif path == "/api/notes/math-note":
            data = {"id": "math-note", "source_type": "look", "title": "Math", "source": {}, "analysis": {},
                    "notes_markdown": SOURCE + "\n\n" + r"$$\iddots$$" + f"\n\n{NUMERIC_RANGES}\n\n~~删除线~~"}
        elif path == "/api/notes/selection-note":
            data = {"id": "selection-note", "source_type": "look", "content": SELECTION_SOURCE}
        elif path == "/api/notes/plain-note":
            data = {"id": "plain-note", "source_type": "manual", "title": "Plain", "content": SOURCE}
        elif path.startswith("/api/"):
            data = {"notes": [], "folders": [], "tasks": [], "total": 0}
        if data is not None:
            route.fulfill(content_type="application/json", body=json.dumps({"success": True, "data": data}))
            return
        response = self.client.get(path + ("?" + url.query if url.query else ""))
        route.fulfill(status=response.status_code, content_type=response.content_type, body=response.get_data())
        response.close()

    def send(self):
        self.page.goto("http://lecturemate.test/notes")
        self.page.locator("[data-agent-open]").click()
        self.page.locator("[data-agent-input]").fill("解释数学")
        self.page.locator("[data-agent-send]").click()

    def assert_rendered(self, selector, count):
        el = self.page.locator(selector)
        expect(el.locator(".katex")).to_have_count(count)
        expect(el.locator("strong")).to_have_text("粗体")
        expect(el.locator("em")).to_have_text("斜体")
        expect(el.locator("li")).to_have_count(2)
        expect(el.locator("h1")).to_have_text("标题")
        expect(el.locator("code .katex")).to_have_count(0)
        self.assertEqual(el.locator("code").first.text_content(), "$code$")
        self.page.evaluate("document.fonts.ready")
        dimensions = el.evaluate("""root => [...root.querySelectorAll('.katex,.katex-display')].map(n => {
          const c=getComputedStyle(n);return {display:n.classList.contains('katex-display'), x:c.overflowX,y:c.overflowY,
            w:n.clientWidth,sw:n.scrollWidth,h:n.clientHeight,sh:n.scrollHeight};})""")
        for n in dimensions:
            if n["display"]:
                self.assertLessEqual(n["sh"], n["h"] + 1, n)
                self.assertEqual(n["x"], "auto")
            else:
                self.assertEqual((n["x"], n["y"]), ("visible", "visible"), n)
        ink = el.evaluate("""root=>[...root.querySelectorAll('.katex-display')].map(n=>{
          const box=n.getBoundingClientRect(); const glyphs=[...n.querySelectorAll('.katex-html span, .katex-html svg')]
            .filter(e=>!e.children.length && e.textContent.trim() || e.tagName.toLowerCase()==='svg')
            .map(e=>e.getBoundingClientRect()).filter(r=>r.width>0 && r.height>0);
          return {top:box.top,bottom:box.bottom,inkTop:Math.min(...glyphs.map(r=>r.top)),
            inkBottom:Math.max(...glyphs.map(r=>r.bottom))};})""")
        for n in ink:
            self.assertGreaterEqual(n["inkTop"], n["top"] - 1, n)
            self.assertLessEqual(n["inkBottom"], n["bottom"] + 1, n)
        self.assertEqual(sum(n["display"] and n["sw"] > n["w"] + 1 for n in dimensions), 1)
        annotations = el.locator("annotation").all_text_contents()
        for item in [r"\{x_i\}", "a*b*c", r"\begin{matrix}1&2\\3&4\end{matrix}"]:
            self.assertIn(item, annotations)
        self.assertEqual(self.errors, [])
        self.assertEqual(self.console_errors, [])
        return el.inner_html()

    def test_assistant_generation_and_refresh(self):
        self.send()
        selector = ".agent-panel__message--assistant .agent-panel__message-content"
        before = self.assert_rendered(selector, 11)
        self.page.reload()
        self.page.locator("[data-agent-open]").click()
        after = self.assert_rendered(selector, 11)
        self.assertEqual(before, after)
        self.assertEqual(len(self.history), 2)

    def test_look_and_plain_notes(self):
        self.page.goto("http://lecturemate.test/notes/math-note")
        self.assert_rendered("#lookMarkdown", 12)
        expect(self.page.locator("#lookMarkdown p").filter(has_text="概率与损失")).to_have_text(NUMERIC_RANGES)
        deletions = self.page.locator("#lookMarkdown del")
        expect(deletions).to_have_count(1)
        expect(deletions).to_have_text("删除线")
        self.page.reload()
        self.assert_rendered("#lookMarkdown", 12)
        self.page.goto("http://lecturemate.test/notes/plain-note")
        expect(self.page.locator("#manualNoteContent")).to_have_text(SOURCE)
        expect(self.page.locator("#manualNoteContent .katex")).to_have_count(0)

    def test_detail_selection_targets_saved_markdown_by_position(self):
        self.page.goto("http://lecturemate.test/notes/selection-note")
        prose = self.page.locator("#lookMarkdown > p")
        expect(prose).to_have_count(5)
        position = SELECTION_SOURCE.index("重点", SELECTION_SOURCE.index("重点") + 1)
        expected = {"text": "重点", "start": position, "end": position + 2}

        def select(locator, offsets=None):
            locator.evaluate("""(node, offsets) => {
              const range = document.createRange();
              if (offsets) {
                range.setStart(node.firstChild, offsets[0]);
                range.setEnd(node.firstChild, offsets[1]);
              } else {
                range.selectNodeContents(node);
              }
              const selection = getSelection();
              selection.removeAllRanges();
              selection.addRange(range);
            }""", offsets)

        def expect_selection(value):
            self.page.wait_for_function(
                """expected => JSON.stringify(window.lectureMateAgentNoteContext()?.selection ?? null)
                       === JSON.stringify(expected)""", arg=value,
            )

        select(prose.nth(0).locator("strong"))
        bold = SELECTION_SOURCE.index("**矩阵")
        expect_selection({"text": "**矩阵的秩**", "start": bold, "end": bold + len("**矩阵的秩**")})
        prose.nth(0).evaluate("""first => getSelection().setBaseAndExtent(
            first.querySelector('strong').firstChild, 0, first.nextElementSibling.firstChild, 7)""")
        expect_selection({"text": SELECTION_SOURCE[bold:position + 2], "start": bold, "end": position + 2})
        select(prose.nth(2).locator("strong"))
        expect(self.page.locator("#noteDetailState")).to_contain_text("完整段落")
        expect_selection(None)
        select(prose.nth(3))
        formula = "公式 $x_i$ 见例。"
        start = SELECTION_SOURCE.index(formula)
        expect_selection({"text": formula, "start": start, "end": start + len(formula)})
        select(self.page.locator("#lookMarkdown li"))
        expect(self.page.locator("#noteDetailState")).to_contain_text("无法安全映射")
        expect_selection(None)
        prose.nth(3).evaluate("""first => getSelection().setBaseAndExtent(
            first.firstChild, 0, first.nextElementSibling.nextElementSibling.firstChild, 4)""")
        expect(self.page.locator("#noteDetailState")).to_contain_text("无法安全映射")
        expect_selection(None)

        select(prose.nth(1), [5, 7])
        expect_selection(expected)
        expect(self.page.locator("#noteDetailState")).to_be_hidden()
        self.page.locator("[data-agent-open]").click()
        self.page.locator("[data-agent-input]").fill("只讲解我选中的文字")
        with self.page.expect_request("**/api/voice-agent/query"):
            self.page.locator("[data-agent-send]").click()
        expect(self.page.locator(".agent-panel__message--assistant")).to_be_visible()
        self.assertEqual(self.note_query["note_context"], {"note_id": "selection-note", "selection": expected})
        self.assertEqual(self.errors, [])
        self.assertEqual(self.console_errors, [])

    def test_mobile_formulas(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.send()
        self.assert_rendered(".agent-panel__message--assistant .agent-panel__message-content", 11)
        self.page.goto("http://lecturemate.test/notes/math-note")
        self.assert_rendered("#lookMarkdown", 12)

    def test_css_baseline_without_renderer(self):
        # Direct KaTeX isolates layout from Markdown so a CSS regression is clear.
        self.page.goto("http://lecturemate.test/notes/math-note")
        self.page.wait_for_function("typeof katex === 'object'")
        actual = self.page.evaluate("""()=>{let n=document.createElement('div');n.className='agent-panel__message-content';
          document.body.append(n);katex.render('x_i^2',n);let c=getComputedStyle(n.querySelector('.katex'));
          return [c.overflowX,c.overflowY,c.display,c.verticalAlign]}""")
        self.assertEqual(actual, ["visible", "visible", "inline", "baseline"])

    def test_safe_fallback_when_markdown_dependency_fails(self):
        for asset in ("marked@", "dompurify@", "katex.min.js"):
            with self.subTest(dependency=asset):
                self.blocked_asset = asset
                self.history = []
                self.send()
                el = self.page.locator(".agent-panel__message--assistant .agent-panel__message-content")
                expect(el).to_contain_text(SOURCE)
                expect(el).to_contain_text("格式渲染暂不可用")
                expect(el.locator(".katex")).to_have_count(0)
                expect(self.page.locator("[data-agent-send]")).to_be_enabled()
                self.assertEqual(self.errors, [])
        self.blocked_asset = None
        self.console_errors.clear()  # The preceding resource failures were intentional.
        self.page.reload()
        self.page.locator("[data-agent-open]").click()
        self.assert_rendered(".agent-panel__message--assistant .agent-panel__message-content", 11)

    def test_invalid_math_code_and_xss_remain_safe(self):
        self.page.goto("http://lecturemate.test/notes/math-note")
        self.page.wait_for_function("typeof LectureMateMarkdownMath === 'object'")
        result = self.page.evaluate(r"""async()=>{const n=document.getElementById('lookMarkdown');
          const source='$unclosed\n\n$$\\notARealCommand{x}$$\n\n'+
            '<img src=x onerror="window.pwned=1"><script>window.pwned=2</script>'+
            '\n\n$\\href{javascript:alert(1)}{bad}$\n\n`$code$`';
          await LectureMateMarkdownMath.render(n,source);
          const first=n.innerHTML;await LectureMateMarkdownMath.render(n,source);
          return {same:first===n.innerHTML,pwned:window.pwned||0,script:n.querySelectorAll('script,[onerror]').length,
            js:[...n.querySelectorAll('a')].some(a=>a.getAttribute('href')?.startsWith('javascript:')),
            text:n.textContent,codeMath:n.querySelectorAll('code .katex').length};}""")
        self.assertTrue(result["same"])
        self.assertEqual((result["pwned"], result["script"], result["codeMath"]), (0, 0, 0))
        self.assertFalse(result["js"])
        self.assertIn("$unclosed", result["text"])
        self.assertIn(r"\notARealCommand", result["text"])
        self.assertEqual(self.errors, [])

    def test_unmatched_delimiters_are_not_reinterpreted(self):
        self.page.goto("http://lecturemate.test/notes/math-note")
        self.page.wait_for_function("typeof LectureMateMarkdownMath === 'object'")
        for source in (r"$$x_i$", r"$$x_i", r"$x_i$$", r"\(x_i$", r"\[bad"):
            with self.subTest(source=source):
                result = self.page.evaluate("""async source=>{const el=document.getElementById('lookMarkdown');
                  await LectureMateMarkdownMath.render(el,source);return {text:el.textContent.trim(),count:el.querySelectorAll('.katex').length};}""", source)
                self.assertEqual(result, {"text": source, "count": 0})

    def test_standalone_equals_inside_display_math_is_not_a_heading(self):
        self.page.goto("http://lecturemate.test/notes/math-note")
        root = self.page.locator("#lookMarkdown")
        expect(root).to_have_class("markdown-content is-rendered")
        for opening, closing in ((r"\[", r"\]"), ("$$", "$$")):
            with self.subTest(opening=opening):
                source = f"前文\n{opening}\na\n=\nb\n{closing}\n后文\n\n真正的标题\n==="
                result = root.evaluate("""async (node, source) => {
                    await LectureMateMarkdownMath.render(node, source, {trackParagraphs: true});
                    const first = node.querySelector('p');
                    return {
                        headings: [...node.querySelectorAll('h1')].map(item => item.textContent),
                        formula: node.querySelector('.katex-display annotation')?.textContent.trim(),
                        paragraphs: [...node.querySelectorAll('p')].map(item => item.textContent),
                        firstRange: LectureMateMarkdownMath.paragraphs(node, source)?.get(first),
                    };
                }""", source)
                self.assertEqual(result, {
                    "headings": ["真正的标题"], "formula": "a\n=\nb",
                    "paragraphs": ["前文", "后文"], "firstRange": {"start": 0, "end": 2},
                })

    def test_complex_determinants_preserve_tex_before_markdown(self):
        self.page.goto('http://lecturemate.test/notes/math-note')
        self.page.wait_for_function("typeof katex === 'object'")
        for left, right in [('$', '$'), ('$$', '$$'), (r'\(', r'\)'), (r'\[', r'\]')]:
            with self.subTest(delimiter=left):
                result = self.page.evaluate("""async ({left,right,formula})=>{
                  const n=document.getElementById('lookMarkdown');
                  const source='**Before** '+left+formula+right+' after';
                  katex.renderToString(formula); // Verify the fixture itself is valid.
                  await LectureMateMarkdownMath.render(n,source);
                  return {math:n.querySelectorAll('.katex').length,errors:n.querySelectorAll('.math-render-error').length,
                    annotation:n.querySelector('annotation')?.textContent,strong:n.querySelector('strong')?.textContent};
                }""", {'left': left, 'right': right, 'formula': VANDERMONDE})
                self.assertEqual(result, {'math': 1, 'errors': 0, 'annotation': VANDERMONDE, 'strong': 'Before'})

    def test_incremental_matrix_updates_and_async_last_render_wins(self):
        self.page.goto('http://lecturemate.test/notes/math-note')
        self.page.wait_for_function("typeof katex === 'object'")
        result = self.page.evaluate("""async source=>{
          const n=document.getElementById('lookMarkdown');
          const cuts=[1,12,source.indexOf('cdots')+3,source.indexOf('end{')+3,source.length-1,source.length];
          for(const end of cuts) await LectureMateMarkdownMath.render(n,source.slice(0,end));
          await Promise.all([LectureMateMarkdownMath.render(n,source.slice(0,12)),LectureMateMarkdownMath.render(n,source)]);
          return {math:n.querySelectorAll('.katex').length,errors:n.querySelectorAll('.math-render-error').length,
            annotation:n.querySelector('annotation')?.textContent};
        }""", MULTILINE_INLINE)
        self.assertEqual(result, {'math': 1, 'errors': 0, 'annotation': VANDERMONDE})

    def test_wide_determinant_scrolls_only_in_display_wrapper(self):
        self.page.goto('http://lecturemate.test/notes/math-note')
        self.page.wait_for_function("typeof katex === 'object'")
        rows = [' & '.join(f'x_{{{row},{column}}}' for column in range(18)) for row in range(4)]
        source = '$x_i$ $x_i^2$\n\n$$' + r'\begin{vmatrix}' + r'\\'.join(rows) + r'\end{vmatrix}' + '$$'
        for width in (1280, 390):
            with self.subTest(viewport=width):
                self.page.set_viewport_size({'width': width, 'height': 844})
                result = self.page.evaluate("""async source=>{
                  const n=document.getElementById('lookMarkdown');n.className='agent-panel__message-content';n.style.width='350px';
                  await LectureMateMarkdownMath.render(n,source);await document.fonts.ready;
                  const display=n.querySelector('.katex-display'),html=display.querySelector('.katex-html');
                  const box=display.getBoundingClientRect(),ink=html.getBoundingClientRect();display.scrollLeft=display.scrollWidth;
                  return {count:n.querySelectorAll('.katex').length,wide:display.scrollWidth>display.clientWidth,
                    scrollable:display.scrollLeft>0,vertical:display.scrollHeight>display.clientHeight+1,
                    clipped:ink.top<box.top-1 || ink.bottom>box.bottom+1,
                    inner:[...n.querySelectorAll('.katex')].map(e=>[getComputedStyle(e).overflowX,getComputedStyle(e).overflowY])};
                }""", source)
                self.assertEqual(result, {'count': 3, 'wide': True, 'scrollable': True, 'vertical': False,
                                          'clipped': False, 'inner': [['visible', 'visible']] * 3})

    def test_invalid_matrix_is_not_repaired_and_code_stays_literal(self):
        self.page.goto('http://lecturemate.test/notes/math-note')
        self.page.wait_for_function("typeof katex === 'object'")
        for source in [r'$$\begin{vmatrix}1&2\\3&4\end{pmatrix}$$',
                       r'$$\begin{vmatrix}1&2\\3&4$$', r'$$\begin{vmatrix}1&\badRowCommand\end{vmatrix}$$']:
            with self.subTest(source=source):
                result = self.page.evaluate("""async source=>{const n=document.getElementById('lookMarkdown');
                  await LectureMateMarkdownMath.render(n,'**Before** '+source+' after $x_i$');
                  return {raw:n.querySelector('.math-render-error')?.textContent,math:n.querySelectorAll('.katex').length,
                    strong:n.querySelector('strong')?.textContent};}""", source)
                self.assertEqual(result, {'raw': source, 'math': 1, 'strong': 'Before'})
        result = self.page.evaluate("""async source=>{const n=document.getElementById('lookMarkdown');
          await LectureMateMarkdownMath.render(n,'```latex\\n'+source+'\\n```');
          return {text:n.querySelector('code')?.textContent.trim(),math:n.querySelectorAll('.katex').length};}""", DISPLAY_MATRIX)
        self.assertEqual(result, {'text': DISPLAY_MATRIX, 'math': 0})
