"""Joint Chromium acceptance with production Agent UI, Flask and persistence.

Only LLM boundaries are mocked. External CDN requests are blocked; these manual
Note scenarios do not depend on the Markdown renderer, ASR, or live DeepSeek.
"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import patch

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class AgentFeaturesBrowserTests(unittest.TestCase):
    def setUp(self):
        from app import create_app
        from services.agent_action_service import ActionStore, SaveNoteResultAction
        from services.agent_rate_limiter import AgentRateLimiter
        from services.agent_conversation_service import ConversationStore
        from services.folder_service import write_folders
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE

        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="agent-features-browser")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="feature-browser-user", username="feature-browser-user", display_name="Browser")
        write_json_list(DATA_FILE, [])
        write_folders([])
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        conversations = ConversationStore()
        actions = ActionStore(Path(directory.name) / "actions.json", {
            "save_note_result": SaveNoteResultAction(),
        })
        self.addCleanup(actions.close)
        for item in [patch("services.agent_conversation_service.conversation_store", conversations),
                     patch("routes.voice_agent_routes.rate_limiter", AgentRateLimiter()),
                     patch("routes.voice_agent_routes.conversation_store", conversations),
                     patch("services.agent_action_service.action_store", actions),
                     patch("routes.voice_agent_routes.action_store", actions),
                     patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                         base_url="http://mock", api_key="mock", model="mock"))]:
            item.start()
            self.addCleanup(item.stop)
        self.queries, self.confirmations, self.errors = [], [], []

    def _patch(self, target, **kwargs):
        item = patch(target, **kwargs)
        result = item.start()
        self.addCleanup(item.stop)
        return result

    @staticmethod
    def _call(name, args):
        return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": args}]}

    def _serve(self, page):
        # These business-flow tests block CDN access; real rendering and failure
        # states are exercised separately by test_markdown_math_browser.py.
        page.add_init_script("""window.LectureMateMarkdownMath = {render: async (target, source) => {
          target.textContent = source; return true;
        }};
        window.__delayFolders = false;
        window.__releaseFolderFetch = null;
        window.__folderBodyDone = 0;
        const originalFetch = window.fetch.bind(window);
        window.fetch = async (...args) => {
          const url = typeof args[0] === 'string' ? args[0] : args[0].url;
          if (window.__delayFolders && url.includes('/api/folders')) {
            await new Promise(resolve => {
              window.__releaseFolderFetch = () => { window.__releaseFolderFetch = null; resolve(); };
            });
          }
          return originalFetch(...args);
        };
        const originalText = Response.prototype.text;
        Response.prototype.text = async function(...args) {
          const result = await originalText.apply(this, args);
          if (this.url.includes('/api/folders')) window.__folderBodyDone += 1;
          return result;
        };""")
        page.on("pageerror", lambda error: self.errors.append(str(error)))

        def serve(route):
            request, url = route.request, urlsplit(route.request.url)
            if url.hostname != "lecturemate.test":
                route.abort()
                return
            if url.path == "/api/voice-agent/query":
                self.queries.append(request.post_data_json)
            forwarded = {key: value for key, value in request.headers.items()
                         if key.startswith("x-") or key in {"content-type", "if-match"}}
            response = self.client.open(url.path + ("?" + url.query if url.query else ""),
                                        method=request.method, data=request.post_data, headers=forwarded,
                                        auto_csrf=False, auto_revision=False)
            if request.method == "POST" and url.path.endswith("/confirm"):
                self.confirmations.append({"path": url.path, "headers": forwarded,
                                           "status": response.status_code, "body": response.get_json()})
            route.fulfill(status=response.status_code,
                          headers={"Content-Type": response.content_type,
                                   **({"ETag": response.headers["ETag"]} if response.headers.get("ETag") else {})},
                          body=response.get_data())
            response.close()

        page.route("**/*", serve)

    @staticmethod
    def _send(page, text):
        page.locator("[data-agent-input]").fill(text)
        page.locator("[data-agent-send]").click()


    def test_list_classification_executes_without_cards_and_refreshes_counts(self):
        from services.folder_service import read_folders
        from services.note_service import read_notes
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE

        write_json_list(DATA_FILE, [{"id": "browser-feature-one", "user_id": "feature-browser-user",
                                    "title": "数据库基础", "source_type": "manual", "content": "事务与索引"},
                                   {"id": "browser-feature-two", "user_id": "feature-browser-user",
                                    "title": "线性代数", "source_type": "manual", "content": "矩阵与行列式"}])
        classifier = self._patch("services.ai_service.classify_folder_name", return_value={"folder_name": "学习资料"})

        def model(_self, messages, _tools, **_kwargs):
            if messages[-1]["role"] == "user":
                return self._call("classify_notes", {})
            raise AssertionError("分类执行后应直接返回结果，不再请求模型回复")

        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", new=model)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1360, "height": 900})
                self._serve(page)
                page.goto("http://lecturemate.test/notes")
                expect(page.locator("[data-folder-filter='uncategorized'] .folder-count")).to_have_text("2 条")
                expect(page.locator("[data-voice-command-launcher], [data-voice-command-panel]")).to_have_count(0)
                page.locator("[data-agent-open]").click()
                self._send(page, "请分类所有未分类普通笔记")
                expect(page.locator(".agent-panel__message--assistant").last).to_contain_text("已将 2 篇笔记归类到「学习资料」")
                expect(page.locator(".agent-panel__action-card")).to_have_count(0)
                expect(page.locator(".agent-panel__action-controls")).to_have_count(0)
                folders, notes = read_folders(), read_notes()
                self.assertEqual(len(folders), 1)
                self.assertEqual(folders[0]["name"], "学习资料")
                self.assertEqual({note["folder_id"] for note in notes}, {folders[0]["id"]})
                self.assertEqual([note["content"] for note in notes], ["事务与索引", "矩阵与行列式"])
                expect(page.locator(f"[data-folder-filter='{folders[0]['id']}'] .folder-count")).to_have_text("2 条")
                expect(page.locator("[data-folder-filter='uncategorized'] .folder-count")).to_have_text("0 条")
                self.assertEqual(classifier.call_count, 2)
                self.assertEqual(self.confirmations, [])
                page.set_viewport_size({"width": 390, "height": 844})
                page.reload()
                page.locator("[data-agent-open]").click()
                expect(page.locator(".agent-panel__message--assistant").last).to_contain_text("归类到「学习资料」")
                expect(page.locator(".agent-panel__action-card")).to_have_count(0)
                expect(page.locator("[data-agent-messages]")).not_to_contain_text("等待确认")
                self.assertEqual(read_folders(), folders)
                self.assertEqual(read_notes(), notes)
                self.assertFalse(self.errors, self.errors)
            finally:
                browser.close()

    def test_editor_draft_survives_agent_classification_and_folder_persists(self):
        from services.folder_service import read_folders
        from services.note_service import read_notes
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE

        write_json_list(DATA_FILE, [{"id": "browser-edit", "user_id": "feature-browser-user",
                                     "title": "数据库基础", "source_type": "manual", "content": "原正文"}])
        self._patch("services.ai_service.classify_folder_name", return_value={"folder_name": "学习资料"})
        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools",
                    new=lambda _self, *_args, **_kwargs: self._call("classify_notes", {}))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1360, "height": 900})
                self._serve(page)
                page.goto("http://lecturemate.test/edit?id=browser-edit")
                editor = page.locator("#noteEditor")
                expect(editor).to_have_text("原正文")
                editor.fill("尚未保存的草稿")
                page.locator("[data-agent-open]").click()
                self._send(page, "分类当前笔记")
                expect(page.locator(".agent-panel__message--assistant .agent-panel__message-content").last) \
                    .to_contain_text("归类到「学习资料」")
                expect(editor).to_have_text("尚未保存的草稿")
                expect(page.locator("#noteFolder option:checked")).to_have_text("学习资料")
                page.locator("#saveNoteButton").click()
                expect(page.locator("#noteMessage")).to_contain_text("笔记更新成功")
                saved, folder = read_notes()[0], read_folders()[0]
                self.assertEqual(saved["content"], "尚未保存的草稿")
                self.assertEqual(saved["folder_id"], folder["id"])
                self.assertFalse(self.errors, self.errors)
            finally:
                browser.close()

    def test_editor_manual_folder_choice_is_not_overwritten_by_agent_classification(self):
        from services.folder_service import read_folders, write_folders
        from services.note_service import read_notes
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE

        write_json_list(DATA_FILE, [{"id": "browser-edit", "user_id": "feature-browser-user",
                                     "title": "数据库基础", "source_type": "manual", "content": "原正文"}])
        write_folders([{"id": "local-folder", "name": "本地文件夹", "user_id": "feature-browser-user"}])
        self._patch("services.ai_service.classify_folder_name", return_value={"folder_name": "学习资料"})
        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools",
                    new=lambda _self, *_args, **_kwargs: self._call("classify_notes", {}))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1360, "height": 900})
                self._serve(page)
                page.goto("http://lecturemate.test/edit?id=browser-edit")
                editor = page.locator("#noteEditor")
                expect(editor).to_have_text("原正文")
                editor.fill("尚未保存的草稿")
                page.locator("#noteFolder").select_option("local-folder")
                page.locator("[data-agent-open]").click()
                self._send(page, "分类当前笔记")
                expect(page.locator(".agent-panel__message--assistant .agent-panel__message-content").last) \
                    .to_contain_text("归类到「学习资料」")
                expect(editor).to_have_text("尚未保存的草稿")
                expect(page.locator("#noteFolder option:checked")).to_have_text("本地文件夹")
                page.locator("#saveNoteButton").click()
                expect(page.locator("#noteConflictRecovery")).to_be_visible()
                expect(editor).to_have_text("尚未保存的草稿")
                saved = read_notes()[0]
                self.assertEqual(saved["content"], "原正文")
                self.assertNotEqual(saved["folder_id"], "local-folder")
                self.assertIn("学习资料", [folder["name"] for folder in read_folders()])
                self.assertFalse(self.errors, self.errors)
            finally:
                browser.close()

    def test_editor_folder_choice_during_agent_folder_refresh_is_not_overwritten(self):
        from services.folder_service import write_folders
        from services.note_service import read_notes
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE

        write_json_list(DATA_FILE, [{"id": "browser-edit", "user_id": "feature-browser-user",
                                     "title": "数据库基础", "source_type": "manual", "content": "原正文"}])
        write_folders([{"id": "local-folder", "name": "本地文件夹", "user_id": "feature-browser-user"}])
        self._patch("services.ai_service.classify_folder_name", return_value={"folder_name": "学习资料"})
        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools",
                    new=lambda _self, *_args, **_kwargs: self._call("classify_notes", {}))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1360, "height": 900})
                self._serve(page)
                page.goto("http://lecturemate.test/edit?id=browser-edit")
                editor = page.locator("#noteEditor")
                expect(editor).to_have_text("原正文")
                editor.fill("尚未保存的草稿")
                initial_folder_body = page.evaluate("window.__folderBodyDone")
                page.evaluate("window.__delayFolders = true")
                page.locator("[data-agent-open]").click()
                self._send(page, "分类当前笔记")
                expect(page.locator(".agent-panel__message--assistant .agent-panel__message-content").last) \
                    .to_contain_text("归类到「学习资料」")
                page.wait_for_function("typeof window.__releaseFolderFetch === 'function'")
                page.locator("#noteFolder").select_option("local-folder")
                page.evaluate("window.__releaseFolderFetch(); window.__delayFolders = false")
                page.wait_for_function(f"window.__folderBodyDone > {initial_folder_body}")
                expect(editor).to_have_text("尚未保存的草稿")
                expect(page.locator("#noteFolder option:checked")).to_have_text("本地文件夹")
                self.assertEqual(read_notes()[0]["content"], "原正文")
                self.assertFalse(self.errors, self.errors)
            finally:
                browser.close()

    def test_editor_missing_refreshed_folder_does_not_advance_revision(self):
        from services.folder_service import read_folders, write_folders
        from services.note_service import read_notes
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE

        write_json_list(DATA_FILE, [{"id": "browser-edit", "user_id": "feature-browser-user",
                                     "title": "数据库基础", "source_type": "manual", "content": "原正文"}])
        write_folders([{"id": "local-folder", "name": "本地文件夹", "user_id": "feature-browser-user"}])
        self._patch("services.ai_service.classify_folder_name", return_value={"folder_name": "学习资料"})
        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools",
                    new=lambda _self, *_args, **_kwargs: self._call("classify_notes", {}))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1360, "height": 900})
                self._serve(page)
                page.goto("http://lecturemate.test/edit?id=browser-edit")
                editor = page.locator("#noteEditor")
                expect(editor).to_have_text("原正文")
                editor.fill("尚未保存的草稿")
                initial_folder_body = page.evaluate("window.__folderBodyDone")
                page.evaluate("window.__delayFolders = true")
                page.locator("[data-agent-open]").click()
                self._send(page, "分类当前笔记")
                expect(page.locator(".agent-panel__message--assistant .agent-panel__message-content").last) \
                    .to_contain_text("归类到「学习资料」")
                page.wait_for_function("typeof window.__releaseFolderFetch === 'function'")
                target_folder_id = read_notes()[0]["folder_id"]
                self.assertTrue(target_folder_id)
                self.assertNotEqual(target_folder_id, "local-folder")
                write_folders([folder for folder in read_folders() if folder["id"] == "local-folder"])
                page.evaluate("window.__releaseFolderFetch(); window.__delayFolders = false")
                page.wait_for_function(f"window.__folderBodyDone > {initial_folder_body}")
                expect(editor).to_have_text("尚未保存的草稿")
                expect(page.locator("#noteFolder option:checked")).to_have_text("未分类")
                page.locator("#saveNoteButton").click()
                expect(page.locator("#noteConflictRecovery")).to_be_visible()
                expect(editor).to_have_text("尚未保存的草稿")
                saved = read_notes()[0]
                self.assertEqual(saved["content"], "原正文")
                self.assertEqual(saved["folder_id"], target_folder_id)
                self.assertFalse(self.errors, self.errors)
            finally:
                browser.close()

    def test_detail_classification_success_and_failure_have_no_confirmation_controls(self):
        from services.folder_service import write_folders
        from services.note_service import read_notes
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE

        notes = [{"id": "browser-single", "user_id": "feature-browser-user", "title": "数据库基础",
                  "source_type": "manual", "content": "保留全部正文", "folder_id": ""},
                 {"id": "browser-other", "user_id": "feature-browser-user", "title": "另一篇笔记",
                  "source_type": "manual", "content": "保持不动", "folder_id": ""}]
        write_json_list(DATA_FILE, notes)
        write_folders([{"id": "study", "name": "学习资料", "user_id": "feature-browser-user"}])
        self._patch("services.ai_service.classify_folder_name", return_value={"folder_name": "学习资料"})
        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools",
                    new=lambda _self, *_args, **_kwargs: self._call("classify_notes", {}))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                self._serve(page)
                page.goto("http://lecturemate.test/notes/browser-single")
                expect(page.locator("#manualNoteTitle")).to_have_text("数据库基础")
                expect(page.locator("[data-voice-command-launcher], [data-voice-command-panel]")).to_have_count(0)
                page.locator("[data-agent-open]").click()
                self._send(page, "分类当前笔记")
                reply = page.locator(".agent-panel__message--assistant .agent-panel__message-content").last
                expect(reply).to_have_text("已将《数据库基础》归类到「学习资料」。")
                expect(page.locator(".agent-panel__action-card")).to_have_count(0)
                self.assertEqual([note["folder_id"] for note in read_notes()], ["study", ""])
                self.assertEqual([note["content"] for note in read_notes()], ["保留全部正文", "保持不动"])

                page.reload()
                page.locator("[data-agent-open]").click()
                expect(page.locator(".agent-panel__message--assistant .agent-panel__message-content").last).to_have_text("已将《数据库基础》归类到「学习资料」。")
                write_json_list(DATA_FILE, notes)
                with patch("services.agent_classification_service.move_note_to_folder", side_effect=OSError("private disk error")):
                    self._send(page, "分类当前笔记")
                    expect(page.locator(".agent-panel__message--assistant .agent-panel__message-content").last).to_have_text("1 篇笔记暂时无法分类，请稍后重试。")
                expect(page.locator(".agent-panel__action-controls")).to_have_count(0)
                expect(page.locator("[data-agent-messages]")).not_to_contain_text("等待确认")
                expect(page.locator("[data-agent-messages]")).not_to_contain_text("private disk error")
                self.assertEqual([note["folder_id"] for note in read_notes()], ["", ""])
                self.assertEqual(self.confirmations, [])
                self.assertFalse(self.errors, self.errors)
            finally:
                browser.close()
