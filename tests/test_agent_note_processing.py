import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import g, session

from services.agent_conversation_service import ConversationStore
from services.agent_action_service import ActionStore
from services.note_service import read_notes
from services.storage_service import write_json_list
from utils.config import DATA_FILE


class AgentNoteTestCase(unittest.TestCase):
    def setUp(self):
        from app import create_app
        from services.agent_rate_limiter import AgentRateLimiter
        limiter = patch('routes.voice_agent_routes.rate_limiter', AgentRateLimiter())
        limiter.start()
        self.addCleanup(limiter.stop)
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="note-processing-test")
        self.context = self.app.test_request_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        session.update(user_id="alice", username="alice")
        self.note = {"id": "note-one", "user_id": "alice", "title": "数据库课堂",
                     "content": "事务保证一致性。索引用于加速查询。", "source_type": "manual"}
        write_json_list(DATA_FILE, [self.note, {**self.note, "id": "foreign", "user_id": "bob"}])
        self.conversations = ConversationStore()
        self.cid = self.conversations.create("alice")
        g.agent_conversation_id = self.cid
        g.agent_user_text = "概括当前笔记并保存结果"
        g.agent_note_context = {"note_id": "note-one"}
        self.store_patch = patch("services.agent_conversation_service.conversation_store", self.conversations)
        self.store_patch.start()
        self.addCleanup(self.store_patch.stop)

    def process(self, operation="summarize", **kwargs):
        from services.agent_note_service import process_note
        return process_note("alice", {"operation": operation, **kwargs})


class AgentNoteProcessingTests(AgentNoteTestCase):
    def test_summary_is_read_only(self):
        with patch("services.ai_service.summarize_text", return_value={"summary": "事务与索引", "main_points": ["一致性"]}):
            result = self.process()
        self.assertIn("事务与索引", result["text"])
        self.assertTrue(result["result_id"])
        self.assertEqual(read_notes()[0]["content"], self.note["content"])
        self.assertNotIn("key_sentences", read_notes()[0])

    def test_search_matches_only_current_note(self):
        result = self.process("search", query="事务")
        self.assertEqual(result["note_id"], "note-one")
        self.assertIn("事务保证一致性", result["text"])
        self.assertFalse(self.process("search", query="不存在")["matches"])

    def test_selection_and_missing_ambiguous_or_forged_selection(self):
        from services.agent_note_service import NoteProcessingError, validate_note_context
        g.agent_note_context = validate_note_context("alice", {
            "note_id": "note-one", "selection": {"text": "事务保证一致性。", "start": 0, "end": 8}})
        with patch("services.ai_service.rewrite_text", return_value={"rewritten_content": "事务保持数据正确。"}) as rewrite:
            result = self.process("rewrite", scope="selection", instructions="容易理解")
        self.assertEqual(rewrite.call_args.args[0], "事务保证一致性。")
        self.assertEqual(result["source_text"], "事务保证一致性。")
        for selection in (None, {"text": "客户端伪造内容"}):
            with self.assertRaises(NoteProcessingError):
                g.agent_note_context = validate_note_context("alice", {"note_id": "note-one", "selection": selection})
                self.process("rewrite", scope="selection")

    def test_access_and_missing_target(self):
        from services.agent_note_service import NoteProcessingError, validate_note_context
        for identifier in ("foreign", "missing"):
            with self.assertRaisesRegex(NoteProcessingError, "不存在或无权"):
                validate_note_context("alice", {"note_id": identifier})
        g.agent_note_context = {}
        with self.assertRaisesRegex(NoteProcessingError, "目标|哪篇"):
            self.process()

    def test_save_confirmation_cancel_stale_expiry_and_duplicate(self):
        from services.agent_action_service import SaveNoteResultAction
        from services.agent_action_service import ActionError
        with patch("services.ai_service.summarize_text", return_value={"summary": "事务与索引"}):
            result = self.process()
        args = {"note_id": "note-one", "result_id": result["result_id"], "mode": "append", "conversation_id": self.cid}
        with tempfile.TemporaryDirectory() as directory:
            clock = [100]
            actions = ActionStore(Path(directory) / "actions.json", {"save_note_result": SaveNoteResultAction()}, lambda: clock[0])
            self.addCleanup(actions.close)
            action = actions.propose("alice", self.cid, "save_note_result", args)
            self.assertEqual(read_notes()[0]["content"], self.note["content"])
            actions.cancel("alice", self.cid, action["action_id"])
            self.assertEqual(read_notes()[0]["content"], self.note["content"])
            action = actions.propose("alice", self.cid, "save_note_result", args)
            saved = actions.confirm("alice", self.cid, action["action_id"])
            self.assertEqual(saved, actions.confirm("alice", self.cid, action["action_id"]))
            self.assertEqual(read_notes()[0]["content"].count("事务与索引"), 1)
            self.assertTrue(any(v["rewritten_content"] == self.note["content"] for v in read_notes()[0]["rewrite_versions"]))
            with self.assertRaisesRegex(ActionError, "变化"):
                actions.propose("alice", self.cid, "save_note_result", args)
            with patch("services.ai_service.summarize_text", return_value={"summary": "新摘要"}):
                result2 = self.process()
            args["result_id"] = result2["result_id"]
            action = actions.propose("alice", self.cid, "save_note_result", args)
            clock[0] += 601
            with self.assertRaisesRegex(ActionError, "expired"):
                actions.confirm("alice", self.cid, action["action_id"])
            actions.close()

    def test_classification_reuses_folder_semantics_without_moving(self):
        from services.folder_service import write_folders
        write_folders([{"id": "database", "name": "数据库", "user_id": "alice"}])
        with patch("services.ai_service.classify_folder_name", return_value={"folder_name": "数据库"}):
            result = self.process("classify")
        self.assertEqual(result["folders"], [{"id": "database", "name": "数据库"}])
        self.assertEqual(read_notes()[0]["folder_id"], "")

    def test_replace_only_selection(self):
        from services.agent_action_service import SaveNoteResultAction
        from services.agent_note_service import validate_note_context
        g.agent_user_text = "改写选中内容并替换原文"
        g.agent_note_context = validate_note_context("alice", {"note_id": "note-one", "selection": {"text": "事务保证一致性。", "start": 0, "end": 8}})
        with patch("services.ai_service.rewrite_text", return_value={"rewritten_content": "事务保持正确。"}):
            draft = self.process("rewrite", scope="selection")
        handler = SaveNoteResultAction()
        args = {"note_id": "note-one", "result_id": draft["result_id"], "mode": "replace", "conversation_id": self.cid}
        proposal = handler.resolve("alice", args)
        handler.execute("alice", "note-one", args, proposal["snapshot"], "a" * 32)
        note = read_notes()[0]
        self.assertEqual(note["content"], "事务保持正确。索引用于加速查询。")
        self.assertEqual(note["rewrite_versions"][0]["rewritten_content"], self.note["content"])

    def test_concurrent_edit_after_proposal_is_rejected(self):
        from services.agent_action_service import SaveNoteResultAction, ActionError
        from services.note_service import write_notes
        with patch("services.ai_service.summarize_text", return_value={"summary": "摘要"}):
            draft = self.process()
        args = {"note_id": "note-one", "result_id": draft["result_id"], "mode": "replace", "conversation_id": self.cid}
        handler = SaveNoteResultAction()
        snapshot = handler.resolve("alice", args)["snapshot"]
        notes = read_notes()
        notes[0]["content"] = "其他编辑器修改的正文"
        write_notes(notes)
        with self.assertRaisesRegex(ActionError, "变化"):
            handler.execute("alice", "note-one", args, snapshot, "e" * 32)
        self.assertEqual(read_notes()[0]["content"], "其他编辑器修改的正文")

    def test_fragment_without_scope_cannot_rewrite_whole_note(self):
        from services.agent_note_service import NoteProcessingError
        g.agent_user_text = "把这段内容改得容易理解"
        with patch("services.ai_service.rewrite_text") as rewrite:
            with self.assertRaisesRegex(NoteProcessingError, "选中"):
                self.process("rewrite")
        rewrite.assert_not_called()


    def test_concurrent_confirmations_write_once_and_other_conversation_cannot_save(self):
        from concurrent.futures import ThreadPoolExecutor
        from services.agent_action_service import SaveNoteResultAction, ActionError
        with patch("services.ai_service.summarize_text", return_value={"summary": "并发摘要"}):
            draft = self.process()
        args = {"note_id": "note-one", "result_id": draft["result_id"], "mode": "append", "conversation_id": self.cid}
        other = self.conversations.create("alice")
        with self.assertRaises(ActionError):
            SaveNoteResultAction().resolve("alice", {**args, "conversation_id": other})
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        actions = ActionStore(Path(directory.name) / "actions.json", {"save_note_result": SaveNoteResultAction()})
        self.addCleanup(actions.close)
        action = actions.propose("alice", self.cid, "save_note_result", args)

        def confirm():
            with self.app.test_request_context():
                session.update(user_id="alice", username="alice")
                return actions.confirm("alice", self.cid, action["action_id"])

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _index: confirm(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(read_notes()[0]["content"].count("并发摘要"), 1)

    def test_shared_rewrite_prompt_respects_instructions_and_reports_failure(self):
        from services.ai_service import rewrite_text
        with patch("services.llm.business._llm_text_completion", return_value="简洁表达") as llm:
            result = rewrite_text("原文", instructions="用浅显的语言解释")
        self.assertEqual(result["rewritten_content"], "简洁表达")
        self.assertIn("用浅显的语言解释", llm.call_args.args[0])
        self.assertEqual(llm.call_args.args[1], "原文")
        with patch("services.ai_service.rewrite_note_content", side_effect=RuntimeError("mock failure")):
            with self.assertRaises(RuntimeError):
                rewrite_text("原文", instructions="用浅显的语言解释")


class AgentNoteCallingTests(AgentNoteTestCase):
    """Mock the model boundary, but run real routes, tools, proposal storage and Note IO."""

    def setUp(self):
        super().setUp()
        from services.agent_action_service import SaveNoteResultAction
        self.client = self.app.test_client()
        with self.client.session_transaction() as session_data:
            session_data.update(user_id="alice", username="alice")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actions = ActionStore(Path(directory.name) / "actions.json", {"save_note_result": SaveNoteResultAction()})
        self.addCleanup(self.actions.close)
        for target, value in (("routes.voice_agent_routes.conversation_store", self.conversations),
                              ("routes.voice_agent_routes.action_store", self.actions),
                              ("services.agent_action_service.action_store", self.actions)):
            item = patch(target, value)
            item.start()
            self.addCleanup(item.stop)

    def query(self, text, responses, context=None):
        def model(_self, messages, tools, **kwargs):
            response = next(responses)
            if callable(response):
                return response(messages)
            return response
        from types import SimpleNamespace
        with patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="http://mock", api_key="mock", model="mock")), \
                patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", model):
            return self.client.post("/api/voice-agent/query", json={"text": text, "conversation_id": self.cid,
                                    "note_context": context}).get_json()

    @staticmethod
    def call(name, args):
        return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": args}]}

    def test_summarize_then_save_through_real_query_and_confirmation(self):
        def save(messages):
            result = json.loads(messages[-1]["content"])
            return self.call("save_note_result", {"result_id": result["result_id"], "mode": "append"})
        with patch("services.ai_service.summarize_text", return_value={"summary": "事务与索引"}):
            result = self.query("概括当前笔记并保存结果", iter([
                self.call("process_note", {"operation": "summarize"}), save,
                {"content": "模型误称已保存", "tool_calls": []}]), {"note_id": "note-one"})
        self.assertTrue(result["success"], result)
        self.assertIn("事务与索引", result["data"]["answer"])
        self.assertIn("尚未修改", result["data"]["answer"])
        self.assertEqual(read_notes()[0]["content"], self.note["content"])
        action = result["data"]["actions"][0]
        self.assertEqual(action["preview"], "事务与索引")
        csrf = self.client.get(f"/api/voice-agent/conversations/{self.cid}").get_json()["data"]["action_csrf"]
        response = self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers={
            "X-Agent-Conversation-ID": self.cid, "X-Agent-CSRF": csrf})
        self.assertTrue(response.get_json()["success"], response.get_json())
        self.assertIn("事务与索引", read_notes()[0]["content"])

    def test_multi_turn_save_uses_server_result_and_current_target(self):
        with patch("services.ai_service.summarize_text", return_value={"summary": "前一轮摘要"}):
            result = self.query("帮我概括一下", iter([self.call("process_note", {"operation": "summarize"}),
                {"content": "摘要", "tool_calls": []}]), {"note_id": "note-one"})
        self.assertTrue(result["success"], result)
        _cid, history = self.conversations.begin("alice", self.cid)
        draft = next(json.loads(m["content"]) for m in history if m["role"] == "tool" and "result_id" in json.loads(m["content"]))
        self.conversations.finish("alice", self.cid)
        result = self.query("保存刚才的结果", iter([self.call("save_note_result", {"result_id": draft["result_id"], "mode": "append"}),
            {"content": "保存", "tool_calls": []}]))
        self.assertTrue(result["success"], result)
        self.assertEqual(result["data"]["actions"][0]["target"], "note-one")

    def test_latest_processed_note_takes_precedence_over_older_open(self):
        write_json_list(DATA_FILE, [self.note, {**self.note, "id": "note-two"}])
        self.conversations.finish("alice", self.cid, [
            {"role": "user", "content": "打开 note-one"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "old-open", "function": {"name": "open_note", "arguments": '{"note_id":"note-one"}'}}]},
            {"role": "tool", "tool_call_id": "old-open", "content": json.dumps({"ok": True, "id": "note-one"})},
            {"role": "assistant", "content": "已提供打开指令"}])
        with patch("services.ai_service.summarize_text", return_value={"summary": "第二篇摘要"}):
            first = self.query("概括 note-two", iter([self.call("process_note", {"operation": "summarize", "note_id": "note-two"}),
                {"content": "概括完成", "tool_calls": []}]))
        self.assertTrue(first["success"], first)
        def checked(messages):
            result = json.loads(messages[-1]["content"])
            self.assertEqual(result["note_id"], "note-two")
            return {"content": "搜索完成", "tool_calls": []}
        result = self.query("继续找一下事务", iter([self.call("process_note", {"operation": "search", "query": "事务"}), checked]))
        self.assertTrue(result["success"], result)

    def test_no_context_and_model_generated_id_cannot_select_target(self):
        result = self.query("帮我概括一下", iter([self.call("process_note", {"operation": "summarize", "note_id": "note-one"}),
            {"content": "已概括", "tool_calls": []}]))
        self.assertIn("目标笔记", result["data"]["answer"])

    def test_invalid_context_is_rejected_before_model_call(self):
        for context in ({"note_id": "foreign"}, {"note_id": "missing"}, {"note_id": "note-one", "content": "伪造正文"}):
            result = self.query("概括当前笔记", iter([]), context)
            self.assertFalse(result["success"])
            self.assertEqual(result["data"]["code"], "NOTE_CONTEXT_INVALID")

    def test_classification_executes_directly_through_process_note_tool(self):
        from services.folder_service import write_folders
        write_folders([{"id": "database", "name": "数据库", "user_id": "alice"}])
        with patch("services.ai_service.classify_folder_name", return_value={"folder_name": "数据库"}):
            result = self.query("分类当前笔记并移动到推荐文件夹", iter([
                self.call("process_note", {"operation": "classify"})]), {"note_id": "note-one"})
        self.assertTrue(result["success"], result)
        self.assertEqual(result["data"]["actions"], [])
        self.assertTrue(result["data"]["notes_changed"])
        self.assertIn("归类到「数据库」", result["data"]["answer"])
        self.assertEqual(result["data"]["links"], [])
        self.assertEqual(read_notes()[0]["folder_id"], "database")

    def test_current_note_overrides_model_guess_and_save_requires_intent(self):
        def save(messages):
            draft = json.loads(messages[-1]["content"])
            self.assertEqual(draft["note_id"], "note-one")
            return self.call("save_note_result", {"result_id": draft["result_id"], "mode": "replace"})
        with patch("services.ai_service.summarize_text", return_value={"summary": "只展示"}):
            result = self.query("概括当前笔记", iter([self.call("process_note", {"operation": "summarize", "note_id": "foreign"}),
                save, {"content": "错误宣称已覆盖", "tool_calls": []}]), {"note_id": "note-one"})
        self.assertIn("明确提出保存", result["data"]["answer"])
        self.assertEqual(read_notes()[0]["content"], self.note["content"])
        self.assertEqual(result["data"]["actions"], [])

    def test_explicit_unique_title_overrides_current_page_and_duplicate_requires_choice(self):
        write_json_list(DATA_FILE, [self.note, {**self.note, "id": "note-two", "title": "数据库基础"}])
        def checked(messages):
            self.assertEqual(json.loads(messages[-1]["content"])["note_id"], "note-two")
            return {"content": "已处理", "tool_calls": []}
        with patch("services.ai_service.summarize_text", return_value={"summary": "B 的摘要"}):
            result = self.query("概括一下《数据库基础》", iter([
                self.call("process_note", {"operation": "summarize", "note_id": "note-one"}), checked]), {"note_id": "note-one"})
        self.assertTrue(result["success"], result)
        write_json_list(DATA_FILE, [self.note, {**self.note, "id": "note-two", "title": "数据库基础"},
                                   {**self.note, "id": "note-three", "title": "数据库基础"}])
        with patch("services.ai_service.summarize_text") as summarize:
            result = self.query("概括一下《数据库基础》", iter([
                self.call("process_note", {"operation": "summarize", "note_id": "note-two"}),
                {"content": "请选择", "tool_calls": []}]), {"note_id": "note-one"})
        summarize.assert_not_called()
        self.assertIn("选择", result["data"]["answer"])

    def test_explicit_unavailable_note_never_falls_back_to_current_page(self):
        for text in ("概括笔记 ID foreign", "概括笔记 ID missing-note", "概括《不存在的笔记》"):
            with self.subTest(text=text), patch("services.ai_service.summarize_text") as summarize:
                result = self.query(text, iter([
                    self.call("process_note", {"operation": "summarize", "note_id": "note-one"}),
                    {"content": "无法访问", "tool_calls": []}]), {"note_id": "note-one"})
                summarize.assert_not_called()
                self.assertRegex(result["data"]["answer"], "不存在|无权访问")

    def test_save_without_overwrite_allows_append_but_denies_replace(self):
        from services.voice_agent_service import _execute, AgentError
        with patch("services.ai_service.summarize_text", return_value={"summary": "保留原文的摘要"}):
            draft = self.process()
        args = {"result_id": draft["result_id"], "mode": "append"}
        g.agent_user_text = "保存结果，不要覆盖原文"
        result = _execute("save_note_result", args, "alice")
        self.assertEqual(result["action"]["status"], "pending")
        with self.assertRaisesRegex(AgentError, "覆盖"):
            _execute("save_note_result", {**args, "mode": "replace"}, "alice")
        g.agent_user_text = "不要保存，只看看"
        with self.assertRaisesRegex(AgentError, "明确提出保存"):
            _execute("save_note_result", args, "alice")


if __name__ == "__main__":
    unittest.main()
