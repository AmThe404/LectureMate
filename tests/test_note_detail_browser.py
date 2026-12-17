import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from urllib.parse import urlsplit
from unittest.mock import patch

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


class NoteDetailBrowserTests(unittest.TestCase):
    @contextmanager
    def _note_client(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, VOICE_NOTE_USE_APPDATA="true", VOICE_NOTE_USER_DATA_DIR=directory,
            FLASK_DEBUG="true", WERKZEUG_RUN_MAIN="false",
        ):
            from app import create_app

            app = create_app()
            app.config.update(TESTING=True, SECRET_KEY="note-detail-browser-test")
            client = app.test_client()
            with client.session_transaction() as session:
                session["user_id"] = "browser-user"
                session["username"] = "browser-user"
                session["display_name"] = "Browser User"
            yield client

    @unittest.skipIf(sync_playwright is None, "Playwright is not installed")
    def test_slide_preview_navigation_errors_and_page_state(self):
        note = {
            "id": "browser-note", "source_type": "look", "title": "课件预览测试",
            "notes_markdown": "课堂笔记正文内容。 " * 800,
            "artifacts": {"slides_index": "course/slides/index.json"},
            "slides": [{"filename": name} for name in ("wide.svg", "", "missing.svg", "tall.svg")],
        }

        def serve(route):
            url = urlsplit(route.request.url)
            if url.hostname != "lecturemate.test":
                route.abort()
            elif url.path == "/api/notes/browser-note":
                route.fulfill(json={"success": True, "data": note})
            elif url.path in ("/outputs/course/slides/wide.svg", "/outputs/course/slides/tall.svg"):
                width, height = (1600, 900) if url.path.endswith("/wide.svg") else (900, 1600)
                route.fulfill(content_type="image/svg+xml", body=(
                    f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
                    f'<rect width="{width}" height="{height}" fill="teal"/></svg>'
                ))
            else:
                with client.get(url.path, query_string=url.query) as response:
                    route.fulfill(status=response.status_code, content_type=response.content_type,
                                  body=response.get_data())

        with self._note_client() as client, sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 800})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.route("**/*", serve)
                page.goto("http://lecturemate.test/notes/browser-note?from=course")
                grid = page.locator("#lookSlides")
                thumbnails = grid.get_by_role("button")
                expect(thumbnails).to_have_count(3, timeout=3000)
                self.assertEqual(grid.evaluate("el => getComputedStyle(el).display"), "grid")
                first = thumbnails.first
                expect(first.locator("img")).to_have_attribute("loading", "lazy")
                page.locator("#lookSlidesTitle").scroll_into_view_if_needed()
                first.scroll_into_view_if_needed()
                page.wait_for_function("""Array.from(document.querySelectorAll('#lookSlides img'))
                    .every(image => image.complete)""")
                before = page.evaluate("[scrollX, scrollY, location.href]")
                self.assertGreater(before[1], 0)
                markdown = page.locator("#lookMarkdown").inner_text()
                first.click()

                preview = page.get_by_role("dialog", name="课件截图预览")
                previous = preview.get_by_role("button", name="上一张")
                following = preview.get_by_role("button", name="下一张")
                close = preview.get_by_role("button", name="关闭预览")
                image = preview.locator("img")
                expect(preview.get_by_text("1 / 3", exact=True)).to_be_visible()
                expect(close).to_be_focused()
                expect(previous).to_be_disabled()
                page.keyboard.press("ArrowLeft")
                expect(preview.get_by_text("1 / 3", exact=True)).to_be_visible()
                expect(image).to_have_attribute("src", first.locator("img").get_attribute("src"))

                self._assert_preview_fits(image)
                self._assert_preview_zoom_and_drag(page, preview, image)
                following.click()
                expect(preview.get_by_text("2 / 3", exact=True)).to_be_visible()
                expect(preview.get_by_text("图片加载失败")).to_be_visible()
                expect(image).to_be_hidden()
                expect(preview.get_by_label("当前缩放比例")).to_have_text("100%")
                expect(preview.get_by_role("button", name="放大")).to_be_disabled()
                page.keyboard.press("ArrowRight")
                expect(preview.get_by_text("3 / 3", exact=True)).to_be_visible()
                expect(following).to_be_disabled()
                page.keyboard.press("ArrowRight")
                expect(preview.get_by_text("3 / 3", exact=True)).to_be_visible()
                self._assert_preview_fits(image)
                image.click()
                expect(preview).to_be_visible()
                page.keyboard.press("ArrowLeft")
                expect(preview.get_by_text("2 / 3", exact=True)).to_be_visible()
                page.keyboard.press("ArrowRight")
                expect(preview.get_by_text("3 / 3", exact=True)).to_be_visible()
                previous.click()
                page.keyboard.press("ArrowLeft")
                expect(preview.get_by_text("1 / 3", exact=True)).to_be_visible()
                expect(preview.get_by_text("图片加载失败")).to_be_hidden()
                preview.get_by_role("button", name="放大", exact=True).click()
                expect(preview.get_by_label("当前缩放比例")).to_have_text("125%")
                page.keyboard.press("Escape")
                expect(preview).to_be_hidden()
                expect(first).to_be_focused()
                self.assertEqual(page.evaluate("[scrollX, scrollY, location.href]"), before)
                self.assertEqual(page.locator("#lookMarkdown").inner_text(), markdown)

                thumbnails.nth(1).click()
                expect(preview.get_by_text("2 / 3", exact=True)).to_be_visible()
                stage = preview.locator(".slide-preview__stage").bounding_box()
                page.mouse.click(stage["x"] + 4, stage["y"] + 4)
                expect(preview).to_be_hidden()
                expect(thumbnails.nth(1)).to_be_focused()
                thumbnails.last.focus()
                page.keyboard.press("Enter")
                expect(preview.get_by_text("3 / 3", exact=True)).to_be_visible()
                for width in (320, 768, 1024):
                    page.set_viewport_size({"width": width, "height": 800})
                    self._assert_preview_fits(image)
                    for label in ("放大", "缩小", "重置缩放", "关闭预览", "上一张", "下一张"):
                        expect(preview.get_by_role("button", name=label, exact=True)).to_be_in_viewport(ratio=1)
                    page.keyboard.press("ArrowLeft")
                    page.keyboard.press("ArrowLeft")
                    self._assert_preview_fits(image)
                    page.keyboard.press("ArrowRight")
                    page.keyboard.press("ArrowRight")
                close.click()
                expect(preview).to_be_hidden()
                expect(thumbnails.last).to_be_focused()

                note["slides"] = [{"filename": "wide.svg"}]
                page.reload()
                page.locator("#lookSlidesTitle").scroll_into_view_if_needed()
                thumbnails.first.click()
                expect(preview.get_by_text("1 / 1", exact=True)).to_be_visible()
                expect(previous).to_be_disabled()
                expect(following).to_be_disabled()
                self.assertFalse(errors, errors)
            finally:
                browser.close()

    def _assert_preview_zoom_and_drag(self, page, preview, image):
        zoom = preview.get_by_label("当前缩放比例")
        zoom_in = preview.get_by_role("button", name="放大", exact=True)
        zoom_out = preview.get_by_role("button", name="缩小", exact=True)
        reset = preview.get_by_role("button", name="重置缩放")
        initial = image.bounding_box()
        expect(zoom).to_have_text("100%", timeout=3000)
        zoom_in.click()
        expect(zoom).to_have_text("125%")
        zoom_out.click()
        expect(zoom).to_have_text("100%")
        x = initial["x"] + initial["width"] * 0.6
        y = initial["y"] + initial["height"] * 0.6
        page.mouse.move(x, y)
        page.mouse.wheel(0, -260)
        expect(zoom).not_to_have_text("100%")
        enlarged = image.bounding_box()
        self.assertGreater(enlarged["width"], initial["width"])
        self.assertAlmostEqual(enlarged["x"] + enlarged["width"] * 0.6, x, delta=2)
        self.assertAlmostEqual(enlarged["y"] + enlarged["height"] * 0.6, y, delta=2)
        page.mouse.wheel(0, 260)
        expect(zoom).to_have_text("100%")

        image.dblclick()
        expect(zoom).to_have_text("200%")
        image.dblclick()
        expect(zoom).to_have_text("100%")
        image.dblclick()
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(4, 4, steps=8)
        page.mouse.up()
        expect(preview.get_by_text("1 / 3", exact=True)).to_be_visible()
        expect(zoom).to_have_text("200%")
        moved = image.bounding_box()
        stage = preview.locator(".slide-preview__stage").bounding_box()
        self.assertAlmostEqual(moved["x"] + moved["width"], stage["x"] + stage["width"], delta=1)
        self.assertAlmostEqual(moved["y"] + moved["height"], stage["y"] + stage["height"], delta=1)
        reset.click()
        expect(zoom).to_have_text("100%")
        self._assert_preview_fits(image)

        page.mouse.move(x, y)
        for _ in range(8):
            page.mouse.wheel(0, 250)
        expect(zoom).to_have_text("50%")
        expect(zoom_out).to_be_disabled()
        for _ in range(12):
            page.mouse.wheel(0, -250)
        expect(zoom).to_have_text("500%")
        expect(zoom_in).to_be_disabled()

    def _assert_preview_fits(self, image):
        expect(image).to_be_visible()
        # The viewport can change before ResizeObserver fits the image to the new stage size.
        image.page.wait_for_function("""image => {
            const stage = image.parentElement;
            const expectedWidth = Math.min(stage.clientWidth,
                stage.clientHeight * image.naturalWidth / image.naturalHeight);
            return Math.abs(image.getBoundingClientRect().width - expectedWidth) <= 1;
        }""", arg=image.element_handle(), timeout=3000)
        box = image.bounding_box()
        width = image.page.evaluate("document.documentElement.getBoundingClientRect().width")
        ratio = image.evaluate("image => image.naturalWidth / image.naturalHeight")
        self.assertAlmostEqual(box["width"] / box["height"], ratio, delta=0.01)
        self.assertAlmostEqual(box["x"] + box["width"] / 2, width / 2, delta=1)
        self.assertAlmostEqual(box["y"] + box["height"] / 2, 400, delta=1)
        self.assertGreaterEqual(min(box["x"], box["y"]), 0)
        self.assertLessEqual(box["x"] + box["width"], width)
        self.assertLessEqual(box["y"] + box["height"], 800)

    @unittest.skipIf(sync_playwright is None, "Playwright is not installed")
    def test_heading_actions_and_return_destinations_at_desktop_and_mobile_widths(self):
        with self._note_client() as client:
            note = {"id": "browser-note", "source_type": "look", "title": "2026-09-14第1-2节",
                    "source": {"course_id": "browser-course", "course_name": "线性代数B", "lecture_date": "2026-9-3"},
                    "analysis": {}, "notes_markdown": "课堂内容"}

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    for width in (1280, 390):
                        page = browser.new_page(viewport={"width": width, "height": 844})
                        errors = []
                        page.on("pageerror", lambda error: errors.append(str(error)))

                        def serve(route):
                            url = urlsplit(route.request.url)
                            if url.path == "/api/notes/browser-note":
                                route.fulfill(status=200, content_type="application/json",
                                              body=json.dumps({"success": True, "data": note}))
                            elif url.path == "/api/notes/browser-note/export":
                                route.fulfill(status=200, content_type="application/zip",
                                              headers={"Content-Disposition": "attachment; filename=course.zip"}, body=b"zip")
                            elif url.hostname == "lecturemate.test":
                                response = client.get(url.path + ("?" + url.query if url.query else ""))
                                route.fulfill(status=response.status_code,
                                              content_type=response.content_type,
                                              body=response.get_data())
                                response.close()
                            else:
                                route.abort()

                        page.route("**/*", serve)
                        for origin, expected in (("?from=course", "/look/courses/browser-course"),
                                                 ("", "/notes")):
                            page.goto("http://lecturemate.test/notes/browser-note" + origin)
                            page.locator("#lookNoteDetail").wait_for(state="visible")
                            expect(page.locator("#lookSlidesSection")).to_be_hidden()
                            actions = page.locator("#lookNoteDetail .note-detail-actions")
                            self.assertEqual(actions.locator("a, button").all_text_contents(), ["编辑", "导出", "返回"])
                            self.assertEqual(page.locator("#lookReturnLink").get_attribute("href"), expected)
                            self.assertEqual(page.locator("#lookEditLink").get_attribute("href"),
                                             "/edit?id=browser-note" + ("&from=course" if origin else ""))
                            self.assertEqual(page.locator("#lookExportButton").count(), 1)
                            self.assertFalse(page.evaluate("document.documentElement.scrollWidth > innerWidth"))
                            self.assertTrue(page.evaluate("Array.from(document.querySelectorAll('#lookNoteDetail .note-detail-actions > *')).every(el => { const r = el.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; })"))
                            self.assertFalse(errors, errors)
                            with page.expect_download() as download:
                                page.locator("#lookExportButton").click()
                            self.assertEqual(download.value.suggested_filename, "course.zip")
                        page.close()
                finally:
                    browser.close()


if __name__ == "__main__":
    unittest.main()
