"""Real Chromium, production frontend/Flask/storage, isolated synthetic Notes.

External Markdown libraries use a rendered-DOM fixture; no LLM/Look/ASR calls.
"""
import unittest
from urllib.parse import urlsplit

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class HighlightRetirementBrowserTests(unittest.TestCase):
    def test_both_details_editor_and_legacy_controls_without_annotations(self):
        from app import create_app
        from services.note_service import read_notes
        from services.storage_service import read_json_list, write_json_list
        from utils.config import DATA_FILE

        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="retirement-browser")
        client = app.test_client()
        with client.session_transaction() as state:
            state.update(user_id="retirement-user", username="retirement-user")
        marks = [{"id": "historical", "text": "课程重点", "start": 1, "end": 5,
                  "created_at": "2026-01-01 12:00:00"}]
        errors, requests = [], []

        def serve(route):
            request, url = route.request, urlsplit(route.request.url)
            if url.hostname != "lecturemate.test":
                route.abort()
                return
            requests.append(url.path)
            response = client.open(url.path + ("?" + url.query if url.query else ""),
                                   method=request.method, data=request.post_data,
                                   auto_revision=False, auto_csrf=False,
                                   headers={key: value for key, value in request.headers.items()
                                            if key.startswith("x-") or key in {"content-type", "if-match"}})
            route.fulfill(status=response.status_code, body=response.get_data(),
                          headers={"Content-Type": response.content_type,
                                   **({"ETag": response.headers["ETag"]} if response.headers.get("ETag") else {})})
            response.close()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                for kind in ("manual", "look"):
                    content = "😀课程重点。普通正文。" if kind == "manual" else "# 标题\n\n😀课程重点。**粗体**\n\n`代码`"
                    write_json_list(DATA_FILE, [{"id": "retirement-note", "user_id": "retirement-user",
                        "title": "历史笔记", "source_type": kind, "content": content, "key_sentences": marks,
                        **({"source": {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}}
                           if kind == "look" else {})}])
                    for width in (1280, 390):
                        page = browser.new_page(viewport={"width": width, "height": 900})
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        # This suite tests retired controls, not Markdown parsing.
                        # Rendering itself is covered with real libraries in
                        # test_markdown_math_browser.py.
                        page.add_init_script("""window.LectureMateMarkdownMath = {render: async target => {
                          target.innerHTML = '<h1>标题</h1><p>😀课程重点。<strong>粗体</strong></p><p><code>代码</code></p>';
                          return true;
                        }};""")
                        page.route("**/*", serve)
                        page.goto("http://lecturemate.test/notes/retirement-note")
                        root = "#manualNoteContent" if kind == "manual" else "#lookMarkdown"
                        expect(page.locator(root)).to_contain_text("课程重点")
                        expect(page.locator("#noteHighlightControls, #addNoteHighlight, #noteHighlightList, mark[data-highlight-id], .key-sentence-mark")).to_have_count(0)
                        if kind == "look":
                            expect(page.locator(root + " h1")).to_have_text("标题")
                            expect(page.locator(root + " strong")).to_have_text("粗体")
                            expect(page.locator(root + " code")).to_have_text("代码")
                        # Native selection remains available. Rendered Markdown
                        # deliberately rejects mapping visual offsets to source.
                        page.locator(root + (" p" if kind == "look" else "")).first.evaluate("""element => {
                            const node = element.firstChild, start = node.textContent.indexOf('课程重点');
                            const range = document.createRange(); range.setStart(node, start); range.setEnd(node, start + 4);
                            getSelection().removeAllRanges(); getSelection().addRange(range);
                            document.dispatchEvent(new Event('selectionchange'));
                        }""")
                        if kind == "look":
                            self.assertFalse(page.evaluate("Boolean(window.lectureMateAgentNoteContext().selection)"))
                            expect(page.locator("#noteDetailState")).to_contain_text("无法安全映射到原文")
                        else:
                            self.assertEqual(page.evaluate("window.lectureMateAgentNoteContext().selection.text"), "课程重点")
                        expect(page.locator("mark")).to_have_count(0)
                        page.reload()
                        expect(page.locator(root)).to_contain_text("课程重点")
                        expect(page.locator("mark")).to_have_count(0)
                        self.assertNotIn("key_sentences", read_notes()[0])
                        page.close()
                    page = browser.new_page()
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.route("**/*", serve)
                    page.goto("http://lecturemate.test/edit?id=retirement-note")
                    expect(page.locator("#noteEditor")).to_have_text(content)
                    expect(page.locator("#markKeySentenceButton, #keySentenceList, #keySentenceCount, mark")).to_have_count(0)
                    self.assertNotIn("标记重点", page.locator("body").inner_text())
                    expect(page.locator("[data-voice-command-launcher], [data-voice-command-panel]")).to_have_count(0)
                    page.locator("#noteEditor").fill("编辑后的正文")
                    page.locator("#saveNoteButton").click()
                    expect(page.locator("#noteMessage")).to_contain_text("更新成功")
                    self.assertEqual(read_notes()[0]["content"], "编辑后的正文")
                    self.assertNotIn("key_sentences", read_notes()[0])
                    self.assertNotIn("key_sentences", read_json_list(DATA_FILE, "读取失败")[0])
                    page.close()
                page = browser.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.route("**/*", serve)
                page.goto("http://lecturemate.test/")
                self.assertNotIn("标记重点", page.locator("body").inner_text())
                self.assertFalse(any("key-sentences" in path for path in requests), requests)
                self.assertFalse(errors, errors)
                page.close()
            finally:
                browser.close()
