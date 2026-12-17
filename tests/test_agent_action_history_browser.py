"""Action feedback stays user-facing in live replies and restored conversations.

Real Chromium, Flask, ActionStore and isolated Note IO are used. Only model
responses and deliberate save failures are mocked; no user data is modified.
"""

import json
import unittest

from tests import test_agent_rewrite_apply_browser as support


@unittest.skipIf(support.sync_playwright is None, "Playwright is not installed")
class AgentActionHistoryBrowserTests(unittest.TestCase):
    # Reuse the isolated runtime harness without inheriting its test cases.
    setUp = support.AgentRewriteApplyBrowserTests.setUp
    _patch = support.AgentRewriteApplyBrowserTests._patch
    _model = staticmethod(support.AgentRewriteApplyBrowserTests._model)
    _note = support.AgentRewriteApplyBrowserTests._note
    _content = support.AgentRewriteApplyBrowserTests._content
    _page = support.AgentRewriteApplyBrowserTests._page
    _send = staticmethod(support.AgentRewriteApplyBrowserTests._send)

    success = "已成功将改写内容应用到《数据库》。"

    def _assert_no_execution_details(self, page, *extra):
        panel = page.locator("[data-agent-panel]")
        for text in ("保存处理结果", "目标：", "rewrite-note", "覆盖整篇正文", "执行前再次校验",
                     "执行成功", "服务端结果", '"mode"', '"note_id"', '"saved"', *extra):
            expect = support.expect
            expect(panel).not_to_contain_text(text)

    def _seed_applied_history(self):
        from flask import g, session
        from services.agent_action_service import action_store
        from services.agent_conversation_service import conversation_store
        from services.agent_note_service import process_note

        cid = conversation_store.create("rewrite-browser")
        with self.app.test_request_context():
            session.update(user_id="rewrite-browser", username="rewrite-browser")
            g.agent_conversation_id = cid
            g.agent_note_context = {"note_id": "rewrite-note"}
            g.agent_user_text = "改写当前笔记"
            result = process_note("rewrite-browser", {"operation": "rewrite"})
            action = action_store.apply_rewrite("rewrite-browser", cid, result["result_id"])
            conversation_store.finish("rewrite-browser", cid, visible_response=("改写当前笔记", result["text"]))
        return cid, action, action_store.path

    @staticmethod
    def _restore_seeded_conversation(page, cid):
        page.evaluate("cid => sessionStorage.setItem('lectureMateAgent:rewrite-browser', cid)", cid)
        page.reload()
        page.locator("[data-agent-open]").click()

    def test_rewrite_success_has_identical_readable_feedback_live_and_after_reload(self):
        expect = support.expect
        with self._page() as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "改写当前笔记")
            preview = page.locator("[data-rewrite-result-id]")
            expect(preview).to_contain_text("事务保持数据正确。")
            preview.get_by_role("button", name="应用", exact=True).click()
            expect(preview.get_by_role("button", name="已应用", exact=True)).to_be_disabled()
            messages = page.locator("[data-agent-messages]")
            expect(messages.get_by_text(self.success, exact=True)).to_have_count(1)
            expect(page.locator('[data-agent-panel]').get_by_text(self.success, exact=True)).to_have_count(1)
            self._assert_no_execution_details(page)
            page.locator("[data-agent-close]").click()
            page.locator("[data-agent-open]").click()
            expect(messages.get_by_text(self.success, exact=True)).to_have_count(1)
            self._assert_no_execution_details(page)
            page.reload()
            page.locator("[data-agent-open]").click()
            expect(messages.get_by_text(self.success, exact=True)).to_have_count(1)
            expect(messages).to_contain_text("事务保持数据正确。")
            expect(page.get_by_role("button", name="应用", exact=True)).to_have_count(0)
            self._assert_no_execution_details(page)
            self.assertEqual(self._content(), "事务保持数据正确。")
            self.assertEqual(len(self.applies), 1)

    def test_existing_internal_action_record_is_projected_without_rewriting_storage(self):
        expect = support.expect
        from utils.config import DATA_FILE

        with self._page() as page:
            cid, action, path = self._seed_applied_history()
            records = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(records[0]["title"], "保存处理结果：数据库")
            self.assertEqual(records[0]["result"], {"note_id": "rewrite-note", "mode": "replace", "saved": True})
            self.assertNotIn("presentation", records[0])
            actions_before, notes_before = path.read_bytes(), DATA_FILE.read_bytes()
            self._restore_seeded_conversation(page, cid)
            messages = page.locator("[data-agent-messages]")
            expect(messages.get_by_text(self.success, exact=True)).to_have_count(1)
            self._assert_no_execution_details(page, action["action_id"], cid)
            self.assertEqual(path.read_bytes(), actions_before)
            self.assertEqual(DATA_FILE.read_bytes(), notes_before)
            self.assertFalse(self.applies)

    def test_summary_save_uses_shared_readable_action_rendering_after_confirmation_and_reload(self):
        expect = support.expect

        def model(_provider, messages, _tools, **_kwargs):
            if messages[-1]["role"] == "user":
                name, args = "process_note", {"operation": "summarize"}
            else:
                result = json.loads(messages[-1]["content"])
                if not result.get("result_id"):
                    return {"content": "请确认是否保存概括。", "tool_calls": []}
                name, args = "save_note_result", {"result_id": result["result_id"], "mode": "append"}
            return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": args}]}

        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", new=model)
        with self._page() as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "概括当前笔记并保存结果")
            card = page.locator(".agent-panel__action-card").last
            expect(card).to_contain_text("概括事务和索引。")
            self._assert_no_execution_details(page)
            card.get_by_role("button", name="确认", exact=True).click()
            expect(card).to_contain_text("已")
            expect(page.locator("#manualNoteContent")).to_contain_text("概括事务和索引。")
            self._assert_no_execution_details(page)
            page.reload()
            page.locator("[data-agent-open]").click()
            expect(page.locator("[data-agent-messages]")).to_contain_text("概括事务和索引。")
            expect(page.get_by_role("button", name="确认", exact=True)).to_have_count(0)
            self._assert_no_execution_details(page)
            self.assertEqual(self._content().count("概括事务和索引。"), 1)

    def test_user_technical_json_is_preserved_in_live_and_restored_messages(self):
        expect = support.expect
        text = '请解释这段 JSON：{"mode":"replace","note_id":"example-id","saved":true}'
        self._patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools",
                    new=lambda *_args, **_kwargs: {"content": "这是一段技术示例。", "tool_calls": []})
        with self._page() as page:
            page.locator("[data-agent-open]").click()
            self._send(page, text)
            expect(page.locator(".agent-panel__message--user").last).to_have_text(text)
            expect(page.locator(".agent-panel__message--assistant").last).to_contain_text("这是一段技术示例。")
            page.reload()
            page.locator("[data-agent-open]").click()
            expect(page.locator(".agent-panel__message--user").last).to_have_text(text)
            expect(page.locator(".agent-panel__message--assistant").last).to_contain_text("这是一段技术示例。")
            self.assertEqual(self._content(), self.original)

    def test_save_failure_has_safe_feedback_and_history_has_no_stale_apply_control(self):
        expect = support.expect
        internal_error = "OSError(private=/notes/internal-secret.json, note_id=rewrite-note)"
        self._patch("services.note_service.commit_note_changes", side_effect=OSError(internal_error))
        with self._page() as page:
            page.locator("[data-agent-open]").click()
            self._send(page, "改写当前笔记")
            preview = page.locator("[data-rewrite-result-id]")
            preview.get_by_role("button", name="应用", exact=True).click()
            expect(preview.locator('.agent-panel__action-state')).to_contain_text("失败")
            expect(page.locator("[data-agent-status]")).to_be_hidden()
            expect(preview.get_by_role("button", name="应用", exact=True)).to_be_enabled()
            self._assert_no_execution_details(page, internal_error, "internal-secret")
            page.reload()
            page.locator("[data-agent-open]").click()
            expect(page.locator("[data-agent-messages]")).to_contain_text("事务保持数据正确。")
            expect(page.get_by_role("button", name="应用", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="确认", exact=True)).to_have_count(0)
            self._assert_no_execution_details(page, internal_error, "internal-secret")
            self.assertEqual(self._content(), self.original)
