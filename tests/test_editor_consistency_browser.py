"""Real Chromium and real Flask routes; isolated synthetic Notes, no LLM/ASR."""
import unittest
from urllib.parse import urlsplit

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class EditorConsistencyBrowserTests(unittest.TestCase):
    def test_conflict_preserves_draft_reload_and_recovery_keep_version_check(self):
        from app import create_app
        from flask import session
        from services import note_service as notes
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE

        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="editor-consistency-browser")
        client = app.test_client()
        with client.session_transaction() as state:
            state.update(user_id="editor-user", username="editor-user")
        write_json_list(DATA_FILE, [{"id": "editor-note", "user_id": "editor-user", "title": "测试笔记",
                                    "content": "原正文", "source_type": "manual"}])
        errors, saves = [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))

                def serve(route):
                    request, url = route.request, urlsplit(route.request.url)
                    if url.hostname != "lecturemate.test":
                        route.abort()
                        return
                    response = client.open(url.path + ("?" + url.query if url.query else ""), method=request.method,
                                           data=request.post_data, auto_revision=False, auto_csrf=False,
                                           headers={k: v for k, v in request.headers.items()
                                                    if k.startswith("x-") or k in {"content-type", "if-match"}})
                    if request.method == "PUT" and url.path == "/api/notes/editor-note":
                        saves.append((request.headers.get("if-match"), response.status_code))
                    route.fulfill(status=response.status_code, headers={"Content-Type": response.content_type,
                                  **({"ETag": response.headers["ETag"]} if response.headers.get("ETag") else {})},
                                  body=response.get_data())
                    response.close()

                page.route("**/*", serve)
                page.goto("http://lecturemate.test/edit?id=editor-note")
                editor = page.locator("#noteEditor")
                expect(editor).to_have_text("原正文")
                editor.fill("尚未保存的草稿")
                with app.test_request_context():
                    session.update(user_id="editor-user", username="editor-user")
                    current = notes.read_notes()[0]
                    notes.commit_note_changes("editor-note", notes.note_revision(current), {"content": "Agent 新正文"})
                page.locator("#saveNoteButton").click()
                try:
                    expect(page.locator("#noteConflictRecovery")).to_be_visible()
                except AssertionError:
                    self.fail(f"saves={saves}, errors={errors}, message={page.locator('#noteMessage').text_content()}")
                expect(editor).to_have_text("尚未保存的草稿")
                self.assertEqual(saves[-1][1], 409)
                page.locator("#reloadLatestNote").click()
                expect(editor).to_have_text("Agent 新正文")
                drafts = page.evaluate("Object.entries(sessionStorage).filter(([key]) => key.startsWith('lectureMateConflictDraft:'))")
                self.assertTrue(drafts)
                self.assertIn("尚未保存的草稿", drafts[0][1])
                page.locator("#restoreConflictDraft").click()
                expect(editor).to_have_text("尚未保存的草稿")
                page.locator("#saveNoteButton").click()
                expect(page.locator("#noteMessage")).to_contain_text("笔记已发生变化")
                self.assertEqual(saves[-1][1], 409)
                page.locator("#reloadLatestNote").click()
                expect(editor).to_have_text("Agent 新正文")
                editor.fill("合并后的正文")
                page.locator("#saveNoteButton").click()
                expect(page.locator("#noteMessage")).to_contain_text("笔记更新成功")
                editor.fill("第二次保存")
                page.locator("#saveNoteButton").click()
                expect(page.locator("#noteMessage")).to_contain_text("笔记更新成功")
                self.assertEqual([status for _, status in saves], [409, 409, 200, 200])
                self.assertTrue(all(revision for revision, _ in saves))
                self.assertNotEqual(saves[-1][0], saves[-2][0])
                self.assertEqual(notes.read_notes()[0]["content"], "第二次保存")
                self.assertFalse(errors, errors)
            finally:
                browser.close()
