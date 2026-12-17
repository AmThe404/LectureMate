"""Real Chromium UI with isolated Flask/Note storage and mocked LLM boundaries."""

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
class AgentNoteProcessingBrowserTests(unittest.TestCase):
    def test_selection_preview_cancel_and_confirm_on_current_note(self):
        from app import create_app
        from services.agent_action_service import ActionStore, SaveNoteResultAction
        from services.agent_conversation_service import ConversationStore
        from services.agent_rate_limiter import AgentRateLimiter
        from services.note_service import read_notes
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE

        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="note-processing-browser")
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id="browser-user", username="browser-user", display_name="Browser")
        original = "事务保证一致性。索引用于加速查询。"
        write_json_list(DATA_FILE, [{"id": "browser-note", "user_id": "browser-user", "title": "数据库",
                                    "source_type": "manual", "content": original}])
        conversations = ConversationStore()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        actions = ActionStore(Path(directory.name) / "actions.json", {"save_note_result": SaveNoteResultAction()})
        self.addCleanup(actions.close)
        # This browser scenario shares localhost with the full suite; preserve
        # production limits while isolating its request budget from other tests.
        patches = [patch("routes.voice_agent_routes.rate_limiter", AgentRateLimiter()),
                   patch("services.agent_conversation_service.conversation_store", conversations),
                   patch("routes.voice_agent_routes.conversation_store", conversations),
                   patch("services.agent_action_service.action_store", actions),
                   patch("routes.voice_agent_routes.action_store", actions),
                   patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="http://mock", api_key="mock", model="mock")),
                   patch("services.ai_service.rewrite_text", return_value={"rewritten_content": "事务让数据保持正确。"})]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

        def call(name, args):
            return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": args}]}

        def model(_self, messages, _tools, **_kwargs):
            if messages[-1]["role"] == "user":
                return call("process_note", {"operation": "rewrite", "scope": "selection", "instructions": "容易理解"})
            result = json.loads(messages[-1]["content"])
            if result.get("result_id"):
                return call("save_note_result", {"result_id": result["result_id"], "mode": "replace"})
            return {"content": "请确认", "tool_calls": []}

        model_patch = patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", model)
        model_patch.start()
        self.addCleanup(model_patch.stop)
        queries, errors = [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1100, "height": 800})
                page.on("pageerror", lambda error: errors.append(str(error)))

                def serve(route):
                    request, url = route.request, urlsplit(route.request.url)
                    if url.hostname != "lecturemate.test":
                        route.abort()
                        return
                    if url.path == "/api/voice-agent/query":
                        queries.append(request.post_data_json)
                    response = client.open(url.path + ("?" + url.query if url.query else ""), method=request.method,
                                           data=request.post_data, headers={("X-CSRF-Token" if k == "x-csrf-token" else k): v for k, v in request.headers.items()
                                                                         if k.startswith("x-") or k == "content-type"})
                    route.fulfill(status=response.status_code, content_type=response.content_type, body=response.get_data())
                    response.close()

                page.route("**/*", serve)
                page.goto("http://lecturemate.test/notes/browser-note")
                expect(page.locator("#manualNoteContent")).to_have_text(original)
                page.locator("#manualNoteContent").evaluate("""element => {
                    const range = document.createRange();
                    range.setStart(element.firstChild, 0); range.setEnd(element.firstChild, 8);
                    const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
                }""")
                page.wait_for_function("window.lectureMateAgentNoteContext()?.selection?.text")
                page.locator("[data-agent-open]").click()
                page.locator("[data-agent-input]").fill("把选中内容改得容易理解，并替换原文")
                page.locator("[data-agent-send]").click()
                card = page.locator("[data-rewrite-result-id]").last
                expect(card).to_contain_text("将改写内容应用到《数据库》的选区，保留其余正文。")
                for internal in ("保存处理结果", "browser-note", "执行前再次校验", '"note_id"'):
                    expect(card).not_to_contain_text(internal)
                card.get_by_role('button', name='纯文本', exact=True).click()
                expect(card.locator('.agent-rewrite-diff__text').last).to_have_text("事务让数据保持正确。")
                self.assertEqual(queries[0]["note_context"], {"note_id": "browser-note", "selection": {"text": original[:8], "start": 0, "end": 8}})
                page.get_by_role("button", name="取消", exact=True).click()
                expect(card).to_contain_text("已取消")
                with app.test_request_context():
                    self.assertEqual(read_notes()[0]["content"], original)
                page.locator("[data-agent-input]").fill("把选中内容改得容易理解，并替换原文")
                page.locator("[data-agent-send]").click()
                card = page.locator("[data-rewrite-result-id]").last
                expect(card.get_by_role("button", name="应用", exact=True)).to_be_visible()
                card.get_by_role("button", name="应用", exact=True).click()
                expect(card).to_contain_text("已成功将改写内容应用到《数据库》。")
                for internal in ("服务端结果", "执行成功", "browser-note", '"saved"', '"mode"'):
                    expect(card).not_to_contain_text(internal)
                with app.test_request_context():
                    self.assertEqual(read_notes()[0]["content"], "事务让数据保持正确。" + original[8:])
                write_json_list(DATA_FILE, [])
                page.locator("[data-agent-input]").fill("概括当前笔记")
                page.locator("[data-agent-send]").click()
                expect(page.locator("[data-event-id]").last).to_contain_text("不存在或无权访问")
                self.assertEqual(queries[-1]["conversation_id"], queries[0]["conversation_id"])
                self.assertFalse(errors, errors)
            finally:
                browser.close()
