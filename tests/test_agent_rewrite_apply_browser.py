"""Chromium rewrite controls with real Flask/storage and mocked LLM output."""

import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import patch

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class AgentRewriteApplyBrowserTests(unittest.TestCase):
    def setUp(self):
        from app import create_app
        from services.agent_action_service import ActionStore, SaveNoteResultAction
        from services.agent_conversation_service import ConversationStore
        from services.agent_rate_limiter import AgentRateLimiter
        from services.storage_service import write_json_list
        from utils.config import BASE_DIR, DATA_ROOT, DATA_FILE

        self.assertNotEqual(DATA_ROOT, BASE_DIR, "Run with isolated runtime storage")
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="rewrite-apply-browser")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="rewrite-browser", username="rewrite-browser", display_name="Browser")
        self.original = "事务保证一致性。索引用于加速查询。"
        write_json_list(DATA_FILE, [{"id": "rewrite-note", "user_id": "rewrite-browser", "title": "数据库",
                                    "source_type": "manual", "content": self.original}])
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        conversations = ConversationStore()
        actions = ActionStore(Path(directory.name) / "actions.json", {"save_note_result": SaveNoteResultAction()})
        self.addCleanup(actions.close)
        for target, value in (("services.agent_conversation_service.conversation_store", conversations),
                              ("routes.voice_agent_routes.conversation_store", conversations),
                              ("services.agent_action_service.action_store", actions),
                              ("routes.voice_agent_routes.action_store", actions),
                              ("routes.voice_agent_routes.rate_limiter", AgentRateLimiter())):
            self._patch(target, new=value)
        self._patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
            base_url="http://mock", api_key="mock", model="mock"))
        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", new=self._model)
        self._patch("services.ai_service.summarize_text", return_value={"summary": "概括事务和索引。"})
        self.rewrite = self._patch("services.ai_service.rewrite_text", return_value={"rewritten_content": "事务保持数据正确。"})
        self.queries, self.applies, self.errors = [], [], []
        self.note_reads, self.saves, self.conversation_reads = [], [], []
        self.drop_apply_response = False
        self.before_apply_response = None

    def _patch(self, target, **kwargs):
        item = patch(target, **kwargs)
        result = item.start()
        self.addCleanup(item.stop)
        return result

    @staticmethod
    def _model(_provider, messages, _tools, **_kwargs):
        if messages[-1]["role"] == "user":
            text = messages[-1]["content"]
            args = {"operation": "summarize" if "概括" in text else "rewrite"}
            if "选中" in text:
                args["scope"] = "selection"
            return {"content": "", "tool_calls": [{"id": "process", "name": "process_note", "arguments": args}]}
        return {"content": "处理完成。", "tool_calls": []}

    def _note(self):
        from flask import session
        from services.note_service import read_notes
        with self.app.test_request_context():
            session.update(user_id="rewrite-browser", username="rewrite-browser")
            return read_notes()[0]

    def _content(self):
        return self._note()["content"]

    @contextmanager
    def _page(self, path="/notes/rewrite-note"):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1100, "height": 800})
                page.on("pageerror", lambda error: self.errors.append(str(error)))

                def serve(route):
                    request, url = route.request, urlsplit(route.request.url)
                    if url.hostname != "lecturemate.test":
                        route.abort()
                        return
                    if url.path == "/api/voice-agent/query":
                        self.queries.append(request.post_data_json)
                    if request.method == "POST" and url.path.endswith("/apply"):
                        self.applies.append(url.path)
                    forwarded = {key: value for key, value in request.headers.items()
                                 if key.startswith("x-") or key in {"content-type", "if-match"}}
                    response = self.client.open(url.path + ("?" + url.query if url.query else ""),
                                                method=request.method, data=request.post_data, headers=forwarded,
                                                auto_csrf=False, auto_revision=False)
                    if request.method == "GET" and url.path == "/api/notes/rewrite-note":
                        self.note_reads.append(response.headers.get("ETag"))
                    if request.method == "PUT" and url.path == "/api/notes/rewrite-note":
                        self.saves.append((request.headers.get("if-match"), response.status_code))
                    if request.method == "GET" and url.path.startswith("/api/voice-agent/conversations/"):
                        self.conversation_reads.append(url.path)
                    if self.before_apply_response and request.method == "POST" and url.path.endswith("/apply"):
                        self.assertTrue(response.get_json()["success"])
                        callback, self.before_apply_response = self.before_apply_response, None
                        callback()
                    if self.drop_apply_response and request.method == "POST" and url.path.endswith("/apply"):
                        self.drop_apply_response = False
                        self.assertTrue(response.get_json()["success"])
                        response.close()
                        route.abort()
                        return
                    route.fulfill(status=response.status_code,
                                  headers={"Content-Type": response.content_type,
                                           **({"ETag": response.headers["ETag"]} if response.headers.get("ETag") else {})},
                                  body=response.get_data())
                    response.close()

                page.route("**/*", serve)
                page.goto("http://lecturemate.test" + path)
                if path.startswith("/edit"):
                    expect(page.locator("#noteEditor")).to_have_text(self.original)
                    page.wait_for_function("window.lectureMateAgentCanApplyNote?.('rewrite-note')")
                else:
                    expect(page.locator("#manualNoteContent")).to_have_text(self.original)
                yield page
                self.assertFalse(self.errors, self.errors)
            finally:
                browser.close()

    @staticmethod
    def _send(page, text):
        page.locator("[data-agent-input]").fill(text)
        page.locator("[data-agent-send]").click()

    def test_restart_discards_chat_without_restoring_old_session(self):
        from services.agent_conversation_service import ConversationStore

        storage_key = "lectureMateAgent:rewrite-browser"
        with self._page() as page:
            panel = page.locator("[data-agent-panel]")
            open_button = page.locator("[data-agent-open]")
            open_button.click()
            self._send(page, "概括这篇笔记")
            expect(panel.locator("[data-agent-messages]")).to_contain_text("概括事务和索引")
            panel.locator("[data-agent-input]").fill("上次运行的草稿")
            page.evaluate("""key => {
                sessionStorage.setItem(key + ':actions', '["old-action"]');
                sessionStorage.setItem('unrelated-draft', 'keep');
            }""", storage_key)
            old_id = self.queries[-1]["conversation_id"]

            empty_store = ConversationStore()
            self._patch("routes.voice_agent_routes.conversation_store", new=empty_store)
            self._patch("services.agent_conversation_service.conversation_store", new=empty_store)
            reads = len(self.conversation_reads)
            page.reload()
            open_button.click()
            expect(panel.locator("[data-agent-welcome]")).to_be_visible()
            expect(panel.locator("[data-agent-status]")).to_be_hidden()
            expect(panel.locator("[data-agent-input]")).to_have_value("")
            expect(panel.get_by_role("button", name="我来讲解", exact=True)).to_have_count(0)
            self.assertEqual(self.conversation_reads[reads:], [])
            self.assertEqual(page.evaluate("Object.keys(sessionStorage).filter(k => k.startsWith('lectureMateAgent:'))"), [])
            self.assertEqual(page.evaluate("sessionStorage.getItem('unrelated-draft')"), "keep")

            self._send(page, "概括这篇笔记")
            expect(panel.locator("[data-agent-messages]")).to_contain_text("概括事务和索引")
            self.assertNotEqual(self.queries[-1]["conversation_id"], old_id)

    def test_first_load_discards_legacy_agent_cache(self):
        with self._page() as page:
            page.evaluate("""() => {
                sessionStorage.removeItem('lectureMateAgentRuntime');
                for (const suffix of ['', ':actions', ':navigation']) {
                    sessionStorage.setItem('lectureMateAgent:rewrite-browser' + suffix, 'old-chat');
                }
                sessionStorage.setItem('lectureMateAgent:another-user', 'old-chat');
            }""")
            page.reload()
            panel = page.locator("[data-agent-panel]")
            expect(panel).to_be_hidden()
            page.locator("[data-agent-open]").click()
            expect(panel.locator("[data-agent-welcome]")).to_be_visible()
            expect(panel.locator("[data-agent-status]")).to_be_hidden()
            self.assertEqual(self.conversation_reads, [])
            self.assertEqual(page.evaluate("Object.keys(sessionStorage).filter(k => k.startsWith('lectureMateAgent:'))"), [])

    def test_current_chapter_example_teaching_has_no_edit_preview_or_write(self):
        original = '# 笔记\n\n## 一、起点\n\n内容。\n\n## 四、排序\n\n合并有序序列。\n\n### 子节\n\n使用双指针。\n\n## 五、结束\n\n其他章节。'
        self._set_content(original)
        answer = '```python\nprint(sorted([3, 1, 2]))\n```\n\n示例展示排序结果；有序序列的合并可以用双指针逐项比较。'
        explain = self._patch('services.agent_note_service.generate_note_explanation', return_value=answer)
        with self._page() as page:
            page.locator('[data-agent-open]').click()
            self._send(page, '请先阅读当前笔记的第四部分，根据这一部分的知识点，自行编写一段合适的示例代码，并进行详细讲解。先在对话中展示结果，不要直接修改笔记。')
            expect(page.locator('[data-agent-messages]')).to_contain_text('双指针逐项比较')
            self.assertEqual(self.queries[0]['note_context']['note_id'], 'rewrite-note')
            self.assertEqual(explain.call_args.args[0], '合并有序序列。\n\n### 子节\n\n使用双指针。')
            self.assertEqual(page.locator('[data-rewrite-result-id]').count(), 0)
            self.assertEqual(self.applies, [])
            self.assertEqual(self._content(), original)
            expect(page.locator('#manualNoteContent')).to_have_text(original)

    def test_edit_modes_share_one_preview_and_feedback_across_turns_and_reload(self):
        original = '## 一、起点\n\n原文。\n\n## 四、示例\n\n第四段。\n\n### 子节\n\n子节末尾。\n\n## 五、结束\n\n保留。'
        self._set_content(original)
        with self._page() as page:
            page.locator('[data-agent-open]').click()
            expected = original
            for request, marker in (
                ('在第四部分末尾插入以下内容：\n插入标识', '插入标识'),
                ('追加到笔记末尾以下内容：\n整篇追加标识', '整篇追加标识'),
                ('替换第四部分以下内容：\n替换标识', '替换标识'),
                ('改写当前笔记', '事务保持数据正确。'),
            ):
                self._send(page, request)
                preview = page.locator('[data-rewrite-result-id]').last
                expect(preview.get_by_role('button', name='应用', exact=True)).to_be_enabled()
                expect(preview).to_contain_text('数据库')
                self.assertEqual(self._content(), expected)
                preview.get_by_role('button', name='应用', exact=True).evaluate('(b) => { b.click(); b.click(); }')
                expect(preview.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
                expected = self._content()
                self.assertIn(marker, expected)
                if marker == '插入标识':
                    self.assertLess(expected.index(marker), expected.index('## 五、结束'))
                self.assertEqual(preview.locator('.agent-panel__action-state').count(), 1)
                expect(page.locator('[data-agent-status]')).to_have_text('')
                expect(page.locator('[data-agent-messages] > .agent-panel__action-card')).to_have_count(0)
            self.assertEqual(len(self.applies), 4)
            page.reload()
            page.locator('[data-agent-open]').click()
            expect(page.locator('[data-agent-messages] .agent-panel__action-state')).to_have_count(4)
            expect(page.locator('[data-agent-messages] > .agent-panel__action-card')).to_have_count(0)
            expect(page.get_by_role('button', name='应用', exact=True)).to_have_count(0)
            self.assertEqual(len(self.applies), 4)

    def test_cancel_preview_then_new_edit_does_not_reuse_old_state(self):
        with self._page() as page:
            page.locator('[data-agent-open]').click()
            self._send(page, '改写当前笔记')
            first = page.locator('[data-rewrite-result-id]').first
            first.get_by_role('button', name='取消', exact=True).click()
            expect(first).to_contain_text('已取消')
            expect(first.get_by_role('button', name='不可应用', exact=True)).to_be_disabled()
            self.assertEqual(self._content(), self.original)
            self._send(page, '改写当前笔记')
            second = page.locator('[data-rewrite-result-id]').last
            second.get_by_role('button', name='应用', exact=True).click()
            expect(second).to_contain_text('已成功')
            expect(first).to_contain_text('已取消')
            self.assertEqual(len(self.applies), 1)

    def test_explicit_save_uses_preview_controls_for_apply_and_cancel(self):
        import json

        def model(provider, messages, tools, **kwargs):
            if messages[-1]['role'] == 'user':
                return self._model(provider, messages, tools, **kwargs)
            result = json.loads(messages[-1]['content'])
            if result.get('result_id'):
                request = next(m['content'] for m in reversed(messages) if m['role'] == 'user')
                return {'content': '', 'tool_calls': [{'id': 'save', 'name': 'save_note_result',
                    'arguments': {'result_id': result['result_id'], 'mode': 'append' if '追加' in request else 'replace'}}]}
            return {'content': '请核对预览。', 'tool_calls': []}

        self._patch('services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools', new=model)
        with self._page('/edit?id=rewrite-note') as page:
            page.locator('[data-agent-open]').click()
            self._send(page, '改写当前笔记并保存替换原文')
            first = page.locator('[data-rewrite-result-id]').first
            expect(first.get_by_role('button', name='应用', exact=True)).to_be_enabled()
            expect(page.locator('[data-agent-messages] > .agent-panel__action-card')).to_have_count(0)
            first.get_by_role('button', name='取消', exact=True).click()
            expect(first).to_contain_text('取消')
            self.assertEqual(self._content(), self.original)
            self._send(page, '改写当前笔记并保存替换原文')
            second = page.locator('[data-rewrite-result-id]').last
            expect(second.get_by_role('button', name='应用', exact=True)).to_be_enabled()
            page.locator('[data-agent-close]').click()
            page.locator('#noteEditor').fill('尚未保存的草稿。')
            page.locator('[data-agent-open]').click()
            second.get_by_role('button', name='应用', exact=True).click()
            expect(page.locator('[data-agent-status]')).to_contain_text('未保存')
            self.assertEqual(self._content(), self.original)
            page.locator('[data-agent-close]').click()
            page.locator('#noteEditor').fill(self.original)
            page.locator('[data-agent-open]').click()
            second.get_by_role('button', name='应用', exact=True).click()
            expect(second.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
            expect(page.locator('[data-agent-panel]').get_by_text('已成功将改写内容应用到《数据库》。', exact=True)).to_have_count(1)
            self.assertEqual(self._content(), '事务保持数据正确。')
            self._send(page, '改写当前笔记并保存追加到笔记末尾')
            third = page.locator('[data-rewrite-result-id]').last
            expect(third).to_contain_text('末尾')
            self.assertEqual(self._content(), '事务保持数据正确。')
            third.get_by_role('button', name='应用', exact=True).evaluate('(b) => { b.click(); b.click(); }')
            expect(third.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
            self.assertEqual(self._content(), '事务保持数据正确。\n\n事务保持数据正确。')
            expect(page.locator('[data-agent-status]')).to_have_text('')

    def test_code_reference_appends_inside_section_only_after_apply(self):
        original = '# 笔记\n\n## 一、起点\n\n内容。\n\n## 四、代码\n\n原文。\n\n### 子节\n\n子节末尾。\n\n## 五、结束\n\n其他章节。'
        code = '```python\nif True:\n    print(1)\n```'
        self._set_content(original)

        def model(provider, messages, tools, **kwargs):
            if messages[-1]['role'] == 'user' and messages[-1]['content'] == '给出一个代码示例':
                return {'content': code, 'tool_calls': []}
            return self._model(provider, messages, tools, **kwargs)

        self._patch('services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools', new=model)
        with self._page() as page:
            page.locator('[data-agent-open]').click()
            self._send(page, '给出一个代码示例')
            expect(page.locator('[data-agent-send]')).to_be_enabled()
            self._send(page, '能否把这段代码部分写入笔记？')
            expect(page.locator('[data-agent-messages]')).to_contain_text('位置')
            expect(page.locator('[data-agent-send]')).to_be_enabled()
            self._send(page, '能否把这段代码部分追加写入到笔记的第四部分的最后？')
            preview = page.locator('[data-rewrite-result-id]')
            expect(preview).to_contain_text('内部末尾')
            expect(preview).to_contain_text('print(1)')
            self.assertEqual(self._content(), original)
            button = preview.get_by_role('button', name='应用', exact=True)
            button.evaluate('button => { button.click(); button.click(); }')
            expect(preview.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
            expected = original.replace('子节末尾。', '子节末尾。\n\n' + code)
            expect(page.locator('#manualNoteContent')).to_have_text(expected)
            self.assertEqual(self._content(), expected)
            self.assertEqual(len(self.applies), 1)

    def test_selection_apply_refreshes_note_and_duplicate_click_writes_once(self):
        with self._page() as page:
            page.locator("#manualNoteContent").evaluate("""element => {
                const range = document.createRange();
                range.setStart(element.firstChild, 0); range.setEnd(element.firstChild, 8);
                const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
            }""")
            page.wait_for_function("window.lectureMateAgentNoteContext()?.selection?.text")
            page.locator("[data-agent-open]").click()
            self._send(page, "改写选中内容，让它容易理解")
            preview = page.locator("[data-rewrite-result-id]")
            button = preview.get_by_role("button", name="应用", exact=True)
            expect(button).to_be_visible()
            expect(preview).to_contain_text("事务保持数据正确。")
            self.assertEqual(self._content(), self.original)
            self.assertEqual(self.queries[0]["note_context"]["selection"]["text"], self.original[:8])
            button.evaluate("button => { button.click(); button.click(); }")
            expect(preview.get_by_role("button", name="已应用", exact=True)).to_be_disabled()
            expect(page.locator("#manualNoteContent")).to_have_text("事务保持数据正确。" + self.original[8:])
            self.assertEqual(self._content(), "事务保持数据正确。" + self.original[8:])
            self.assertEqual(len(self.applies), 1)

    def _set_content(self, content):
        from flask import session
        from services.note_service import commit_note_changes, note_revision
        with self.app.test_request_context():
            session.update(user_id='rewrite-browser', username='rewrite-browser')
            note = self._note()
            commit_note_changes('rewrite-note', note_revision(note), {'content': content})
        self.original = content

    @staticmethod
    def _select(page, selector, start, end):
        page.locator(selector).evaluate('''(element, offsets) => {
            const range = document.createRange();
            range.setStart(element.firstChild, offsets[0]); range.setEnd(element.firstChild, offsets[1]);
            const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
            element.focus();
        }''', [start, end])
        page.wait_for_function('window.lectureMateAgentNoteContext()?.selection?.text')

    def test_second_paragraph_preview_apply_and_reload_preserve_every_other_character(self):
        original = '# 标题\n\n第一段。\n软换行。\n\n第二段。\n\n- 列表\n\n```py\nx=1\n```\n\n最后一段。\n'
        self._set_content(original)
        with self._page() as page:
            page.locator('[data-agent-open]').click()
            self._send(page, '帮我改写当前页面笔记的第二段')
            preview = page.locator('[data-rewrite-result-id]')
            expect(preview).to_contain_text('第 2 段')
            expect(preview).to_contain_text('原始内容')
            expect(preview).to_contain_text('第二段。')
            expect(preview).not_to_contain_text('第一段。')
            self.assertEqual(self.rewrite.call_args.args[0], '第二段。')
            self.assertEqual(self._content(), original)
            page.screenshot(path=str(Path(tempfile.gettempdir()) / 'lecturemate-local-rewrite-preview.png'), full_page=True)
            preview.get_by_role('button', name='应用', exact=True).click()
            expect(preview.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
            expected = original.replace('第二段。', '事务保持数据正确。')
            expect(page.locator('#manualNoteContent')).to_have_text(expected)
            self.assertEqual(self._content(), expected)
            page.reload()
            expect(page.locator('#manualNoteContent')).to_have_text(expected)
            page.locator('[data-agent-open]').click()
            expect(page.get_by_role('button', name='应用', exact=True)).to_have_count(0)
            expect(page.locator('[data-agent-messages]')).not_to_contain_text('note_hash')

    def test_duplicate_selection_uses_second_occurrence_in_detail_and_editor(self):
        for path, selector in [('/notes/rewrite-note', '#manualNoteContent'), ('/edit?id=rewrite-note', '#noteEditor')]:
            with self.subTest(path=path):
                self._set_content('😀重复文字。\n\n重复文字。')
                with self._page(path) as page:
                    # DOM offsets are UTF-16; the transport offsets are code points.
                    self._select(page, selector, 9, 14)
                    page.locator('[data-agent-open]').click()
                    self._send(page, '改写选中的内容')
                    preview = page.locator('[data-rewrite-result-id]')
                    expect(preview).to_contain_text('选中内容')
                    self.assertEqual(self.queries[-1]['note_context']['selection'], {'text': '重复文字。', 'start': 8, 'end': 13})
                    preview.get_by_role('button', name='应用', exact=True).click()
                    expect(preview.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
                    expect(page.locator(selector)).to_have_text('😀重复文字。\n\n事务保持数据正确。')
                    self.assertEqual(self._content(), '😀重复文字。\n\n事务保持数据正确。')

    def test_cross_paragraph_selection_in_editor_preserves_suffix(self):
        self._set_content('第一段。\n\n第二段。\n\n第三段。')
        with self._page('/edit?id=rewrite-note') as page:
            self._select(page, '#noteEditor', 0, 10)
            page.locator('[data-agent-open]').click()
            self._send(page, '精简我选中的文字')
            preview = page.locator('[data-rewrite-result-id]')
            expect(preview).to_contain_text('第二段。')
            preview.get_by_role('button', name='应用', exact=True).click()
            expect(preview.get_by_role('button', name='已应用', exact=True)).to_be_disabled()
            expect(page.locator('#noteEditor')).to_have_text('事务保持数据正确。\n\n第三段。')

    def test_unsaved_edit_invalidates_selection_before_generation(self):
        with self._page('/edit?id=rewrite-note') as page:
            self._select(page, '#noteEditor', 0, 8)
            page.locator('#noteEditor').fill('用户尚未保存的编辑。')
            page.locator('[data-agent-open]').click()
            self._send(page, '改写选中的内容')
            expect(page.locator('[data-agent-messages]')).to_contain_text('选')
            expect(page.locator('[data-rewrite-result-id]')).to_have_count(0)
            self.assertNotIn('selection', self.queries[-1]['note_context'])
            self.rewrite.assert_not_called()
            self.assertEqual(self._content(), self.original)

    def test_each_message_applies_its_own_result_and_older_preview_conflicts(self):
        self.rewrite.side_effect = [{"rewritten_content": "第一条预览。"}, {"rewritten_content": "第二条预览。"}]
        with self._page() as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "改写当前笔记，简短一些")
            expect(page.locator("[data-rewrite-result-id]")).to_have_count(1)
            self._send(page, "重新改写当前笔记，容易理解")
            previews = page.locator("[data-rewrite-result-id]")
            expect(previews).to_have_count(2)
            first_id, second_id = previews.nth(0).get_attribute("data-rewrite-result-id"), previews.nth(1).get_attribute("data-rewrite-result-id")
            self.assertNotEqual(first_id, second_id)
            previews.nth(1).get_by_role("button", name="应用", exact=True).click()
            expect(page.locator("#manualNoteContent")).to_have_text("第二条预览。")
            self.assertEqual(self.applies[0], f"/api/voice-agent/note-results/{second_id}/apply")
            previews.nth(0).get_by_role("button", name="应用", exact=True).click()
            expect(previews.nth(0).locator('.agent-panel__action-state')).to_contain_text("变化")
            self.assertEqual(self._content(), "第二条预览。")
            self.assertEqual(self.applies[-1], f"/api/voice-agent/note-results/{first_id}/apply")
            self.assertEqual(previews.nth(0).locator(".agent-panel__action-controls button:enabled").count(), 0)

    def test_failed_save_keeps_preview_and_allows_retry(self):
        from services.note_service import commit_note_changes

        attempts = [0]

        def fail_once(*args, **kwargs):
            attempts[0] += 1
            if attempts[0] == 1:
                raise OSError("temporary disk failure")
            return commit_note_changes(*args, **kwargs)

        self._patch("services.note_service.commit_note_changes", side_effect=fail_once)
        with self._page() as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "改写当前笔记")
            preview = page.locator("[data-rewrite-result-id]")
            button = preview.get_by_role("button", name="应用", exact=True)
            expect(button).to_be_visible()
            button.click()
            expect(preview.locator('.agent-panel__action-state')).to_contain_text("失败")
            expect(button).to_be_enabled()
            expect(preview).to_contain_text("事务保持数据正确。")
            self.assertEqual(self._content(), self.original)
            button.click()
            expect(preview.get_by_role("button", name="已应用", exact=True)).to_be_disabled()
            expect(page.locator("#manualNoteContent")).to_have_text("事务保持数据正确。")
            self.assertEqual(attempts[0], 2)

    def test_summary_has_no_apply_and_history_restore_drops_live_rewrite_control(self):
        with self._page() as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "概括当前笔记")
            expect(page.locator(".agent-panel__message--assistant").last).to_contain_text("概括事务和索引。")
            expect(page.get_by_role("button", name="应用", exact=True)).to_have_count(0)
            self._send(page, "改写当前笔记")
            expect(page.get_by_role("button", name="应用", exact=True)).to_be_visible()
            page.reload()
            page.locator("[data-agent-open]").click()
            expect(page.locator(".agent-panel__message--assistant").last).to_contain_text("事务保持数据正确。")
            expect(page.get_by_role("button", name="应用", exact=True)).to_have_count(0)
            self.assertEqual(self._content(), self.original)
            self.assertFalse(self.applies)

    def test_editor_refreshes_revision_after_apply_and_normal_save_still_works(self):
        with self._page("/edit?id=rewrite-note") as page:
            initial_revision = self.note_reads[-1]
            self.assertTrue(initial_revision)
            page.locator("[data-agent-open]").click()
            self._send(page, "改写当前笔记")
            preview = page.locator("[data-rewrite-result-id]")
            preview.get_by_role("button", name="应用", exact=True).click()
            expect(preview.get_by_role("button", name="已应用", exact=True)).to_be_disabled()
            editor = page.locator("#noteEditor")
            expect(editor).to_have_text("事务保持数据正确。")
            expect(page.locator("#noteMessage")).to_contain_text("正文已更新")
            applied_revision = self.note_reads[-1]
            self.assertNotEqual(initial_revision, applied_revision)
            self.assertEqual(self._content(), "事务保持数据正确。")
            page.locator("[data-agent-close]").click()
            editor.fill("应用改写后继续正常编辑。")
            page.locator("#saveNoteButton").click()
            expect(page.locator("#noteMessage")).to_contain_text("笔记更新成功")
            self.assertEqual(self.saves, [(applied_revision, 200)])
            self.assertEqual(self._content(), "应用改写后继续正常编辑。")

    def test_unsaved_editor_draft_blocks_apply_without_losing_content(self):
        with self._page("/edit?id=rewrite-note") as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "改写当前笔记")
            preview = page.locator("[data-rewrite-result-id]")
            expect(preview.get_by_role("button", name="应用", exact=True)).to_be_visible()
            page.locator("[data-agent-close]").click()
            editor = page.locator("#noteEditor")
            editor.fill("预览生成以后尚未保存的课堂补充。")
            page.locator("[data-agent-open]").click()
            preview.get_by_role("button", name="应用", exact=True).click()
            expect(page.locator("[data-agent-status]")).to_contain_text("未保存")
            expect(editor).to_have_text("预览生成以后尚未保存的课堂补充。")
            expect(preview).to_contain_text("事务保持数据正确。")
            expect(preview.get_by_role("button", name="应用", exact=True)).to_be_enabled()
            self.assertFalse(self.applies)
            self.assertEqual(self._content(), self.original)

    def test_lost_apply_response_checks_status_without_resubmitting_or_new_versions(self):
        with self._page() as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "改写当前笔记")
            preview = page.locator("[data-rewrite-result-id]")
            self.drop_apply_response = True
            preview.get_by_role("button", name="应用", exact=True).click()
            check_button = preview.get_by_role("button", name="查看状态", exact=True)
            expect(check_button).to_be_enabled()
            self.assertEqual(self._content(), "事务保持数据正确。")
            versions = self._note()["rewrite_versions"]
            self.assertTrue(versions)
            previous_reads = len(self.conversation_reads)
            check_button.click()
            expect(preview.get_by_role("button", name="已应用", exact=True)).to_be_disabled()
            expect(page.locator("#manualNoteContent")).to_have_text("事务保持数据正确。")
            self.assertGreater(len(self.conversation_reads), previous_reads)
            self.assertEqual(len(self.applies), 1)
            self.assertEqual(self._note()["rewrite_versions"], versions)

    def test_reload_after_save_failure_does_not_restore_executable_controls(self):
        self._patch("services.note_service.commit_note_changes", side_effect=OSError("temporary disk failure"))
        with self._page() as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "改写当前笔记")
            preview = page.locator("[data-rewrite-result-id]")
            preview.get_by_role("button", name="应用", exact=True).click()
            expect(preview.locator('.agent-panel__action-state')).to_contain_text("失败")
            expect(preview.get_by_role("button", name="应用", exact=True)).to_be_enabled()
            page.reload()
            page.locator("[data-agent-open]").click()
            expect(page.locator(".agent-panel__message--assistant").last).to_contain_text("事务保持数据正确。")
            expect(page.get_by_role("button", name="应用", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="确认", exact=True)).to_have_count(0)
            self.assertEqual(self._content(), self.original)
            self.assertEqual(len(self.applies), 1)

    def test_long_rewrite_previews_and_saves_the_complete_canonical_result(self):
        rewritten = "课堂改写内容。" * 650 + "完整预览末尾唯一标识 END-REWRITE-4500"
        self.assertGreater(len(rewritten), 4500)
        self.rewrite.return_value = {"rewritten_content": rewritten}
        with self._page() as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "改写当前笔记")
            preview = page.locator("[data-rewrite-result-id]")
            expect(preview).to_contain_text(rewritten)
            expect(preview).to_contain_text("完整预览末尾唯一标识 END-REWRITE-4500")
            self.assertEqual(self._content(), self.original)
            preview.get_by_role("button", name="应用", exact=True).click()
            expect(preview.get_by_role("button", name="已应用", exact=True)).to_be_disabled()
            expect(page.locator("#manualNoteContent")).to_have_text(rewritten)
            self.assertEqual(self._content(), rewritten)

    def test_editor_refreshes_concurrent_metadata_and_preserves_it_on_next_save(self):
        from flask import session
        from services.note_service import commit_note_changes, note_revision, read_notes

        def change_metadata_before_refresh():
            with self.app.test_request_context():
                session.update(user_id="rewrite-browser", username="rewrite-browser")
                current = read_notes()[0]
                commit_note_changes("rewrite-note", note_revision(current), {
                    "title": "其他页面更新的数据库标题", "tags": ["并发修改", "最新标签"]})

        with self._page("/edit?id=rewrite-note") as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "改写当前笔记")
            preview = page.locator("[data-rewrite-result-id]")
            apply_button = preview.get_by_role("button", name="应用", exact=True)
            expect(apply_button).to_be_visible()
            screenshot = Path(tempfile.gettempdir()) / "lecturemate-rewrite-preview.png"
            page.screenshot(path=str(screenshot), full_page=True)
            self.before_apply_response = change_metadata_before_refresh
            apply_button.click()
            expect(preview.get_by_role("button", name="已应用", exact=True)).to_be_disabled()
            editor = page.locator("#noteEditor")
            expect(editor).to_have_text("事务保持数据正确。")
            expect(page.locator("#noteTitle")).to_have_value("其他页面更新的数据库标题")
            expect(page.locator("#noteTags")).to_have_value("并发修改, 最新标签")
            page.locator("[data-agent-close]").click()
            editor.fill("保留最新元数据的后续编辑。")
            page.locator("#saveNoteButton").click()
            expect(page.locator("#noteMessage")).to_contain_text("笔记更新成功")
            saved = self._note()
            self.assertEqual(saved["title"], "其他页面更新的数据库标题")
            self.assertEqual(saved["tags"], ["并发修改", "最新标签"])
            self.assertEqual(saved["content"], "保留最新元数据的后续编辑。")
            self.assertEqual(self.saves[-1][1], 200)
