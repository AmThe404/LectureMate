"""Retired annotations are not part of the Note model, API, or write paths."""
import tempfile
from pathlib import Path
from unittest.mock import patch

from services import note_service as notes
from services.storage_service import read_json_list, write_json_list
from tests.test_agent_note_processing import AgentNoteTestCase
from utils.config import DATA_FILE


class HighlightRetirementTests(AgentNoteTestCase):
    def setUp(self):
        super().setUp()
        from services.agent_action_service import ActionStore, SaveNoteResultAction
        from services.agent_rate_limiter import AgentRateLimiter
        self.marks = [{"id": "historical", "text": "历史标注内容。", "start": 0,
                       "end": 7, "created_at": "2026-01-01 12:00:00"}]
        write_json_list(DATA_FILE, [{**self.note, "key_sentences": self.marks}])
        self.client = self.app.test_client()
        with self.client.session_transaction() as state:
            state.update(user_id="alice", username="alice")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actions = ActionStore(Path(directory.name) / "actions.json", {"save_note_result": SaveNoteResultAction()})
        self.addCleanup(self.actions.close)
        for target, value in (("routes.voice_agent_routes.conversation_store", self.conversations),
                              ("routes.voice_agent_routes.action_store", self.actions),
                              ("services.agent_action_service.action_store", self.actions),
                              ("routes.voice_agent_routes.rate_limiter", AgentRateLimiter())):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def query(self, text, responses, context=None):
        from types import SimpleNamespace
        def model(_self, messages, tools, **kwargs):
            response = next(responses)
            return response(messages) if callable(response) else response
        with patch("services.voice_agent_service.get_llm_service",
                   return_value=SimpleNamespace(base_url="http://mock", api_key="mock", model="mock")), \
                patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", model):
            return self.client.post("/api/voice-agent/query", json={
                "text": text, "conversation_id": self.cid, "note_context": context}).get_json()

    @staticmethod
    def call(name, args):
        return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": args}]}

    def stored_note(self, note_id="note-one"):
        return next(item for item in read_json_list(DATA_FILE, "读取失败") if item.get("id") == note_id)

    def test_old_annotation_routes_are_absent(self):
        before = self.stored_note()
        for method, suffix in [("GET", ""), ("POST", ""), ("PUT", ""), ("DELETE", "/historical")]:
            response = self.client.open("/api/notes/note-one/key-sentences" + suffix,
                                        method=method, json={"text": "事务", "key_sentences": []})
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.stored_note(), before)
        self.assertNotIn("key_sentences", notes.read_notes()[0])

    def test_editor_save_and_rewrite_drop_legacy_field_ignore_client_annotations(self):
        for content in ("完全不同的正文", "事务保证一致性。事务保证一致性。"):
            response = self.client.put("/api/notes/note-one", json={
                "title": "编辑后", "content": content, "key_sentences": self.marks})
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertNotIn("key_sentences", response.get_json()["data"])
            self.assertNotIn("key_sentences", self.stored_note())
            self.assertNotIn("key_sentences", notes.read_notes()[0])
        response = self.client.post("/api/notes/note-one/rewrite/replace", json={"rewritten_content": "改写正文"})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertNotIn("key_sentences", response.get_json()["data"]["note"])
        self.assertNotIn("key_sentences", self.stored_note())
        self.assertNotIn("key_sentences", notes.read_notes()[0])
        self.assertIn(self.note["content"], [v["rewritten_content"] for v in notes.read_notes()[0]["rewrite_versions"]])

    def test_tools_and_modes_are_absent(self):
        from services.voice_agent_service import TOOLS, _validate, AgentError
        from services.agent_action_service import action_store
        from services.agent_note_service import NoteProcessingError
        self.assertNotIn("remove_note_highlights", action_store.handlers)
        self.assertNotIn("remove_note_highlights", [t["function"]["name"] for t in TOOLS])
        for name, args in [("process_note", {"operation": "highlights"}),
                           ("save_note_result", {"result_id": "old", "mode": "highlights"}),
                           ("remove_note_highlights", {"note_id": "note-one", "sentence_id": "all"})]:
            with self.assertRaises(AgentError):
                _validate(name, args)
        with self.assertRaises(NoteProcessingError):
            self.process("highlights")

    def test_noop_update_drops_legacy_field_even_when_normalized_note_is_unchanged(self):
        raw = self.stored_note()
        raw["updated_at"] = "2026-01-01 12:00:00"
        write_json_list(DATA_FILE, [raw])
        with patch("services.note_service.now_text", return_value="2026-01-01 12:00:00"):
            response = self.client.put("/api/notes/note-one", json={
                "title": self.note["title"], "content": self.note["content"], "key_sentences": self.marks})
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertNotIn("key_sentences", self.stored_note())

    def test_legacy_field_does_not_affect_revision_and_version_conflicts_still_apply(self):
        from services.note_service import note_revision
        revision = note_revision(notes.read_notes()[0])
        raw = self.stored_note()
        raw["key_sentences"] = [{"id": "different", "text": "另一条历史标注。", "start": 99,
                                 "end": 105, "created_at": "2026-02-01 00:00:00"}]
        write_json_list(DATA_FILE, [raw])
        self.assertEqual(note_revision(notes.read_notes()[0]), revision)
        notes.commit_note_changes("note-one", revision, {"content": "版本校验正文"})
        self.assertNotIn("key_sentences", self.stored_note())
        with self.assertRaises(notes.NoteConflictError):
            notes.commit_note_changes("note-one", revision, {"content": "旧版本覆盖"})
        self.assertEqual(notes.read_notes()[0]["content"], "版本校验正文")

    def test_look_rollback_ignores_legacy_annotation_difference_and_drops_field(self):
        write_json_list(DATA_FILE, [{**self.note, "id": "look-note", "source_type": "look",
                                     "key_sentences": self.marks}])
        current = notes.read_notes()[0]
        previous = {**current, "title": "旧标题", "updated_at": "2026-01-01 00:00:00",
                    "key_sentences": self.marks}
        expected = {**current, "key_sentences": [{"id": "other", "text": "不同标注。",
                                                   "start": 5, "end": 9}]}
        self.assertTrue(notes.rollback_look_note_sync("alice", "look-note", previous, expected))
        restored = notes.read_notes()[0]
        self.assertEqual(restored["title"], "旧标题")
        self.assertNotIn("key_sentences", restored)
        self.assertNotIn("key_sentences", self.stored_note("look-note"))

    def test_highlight_request_cannot_be_reinterpreted_as_a_write(self):
        from services.voice_agent_service import run_voice_agent
        before = self.stored_note()
        for instruction in ("把这段标黄", "保存并标记重点"):
            with patch("services.voice_agent_service.get_llm_service") as llm:
                answer = run_voice_agent(instruction, "alice")
                self.assertIn("下线", answer)
                llm.assert_not_called()
        self.assertEqual(self.stored_note(), before)
        self.assertEqual(notes.read_notes()[0]["content"], self.note["content"])
        self.assertNotIn("key_sentences", notes.read_notes()[0])

    def test_create_and_reads_do_not_expose_or_introduce_annotations(self):
        response = self.client.post("/api/notes", json={"title": "新笔记", "content": "正文",
                                                        "key_sentences": self.marks})
        self.assertEqual(response.status_code, 201)
        created = response.get_json()["data"]
        self.assertNotIn("key_sentences", created)
        self.assertNotIn("key_sentences", self.stored_note(created["id"]))
        detail = self.client.get("/api/notes/note-one").get_json()["data"]
        self.assertNotIn("key_sentences", detail)
        listed = self.client.get("/api/notes").get_json()["data"]
        self.assertTrue(listed)
        for summary in listed:
            self.assertNotIn("key_sentences", summary)
        from services.voice_agent_service import _execute
        agent_detail = _execute("get_note_detail", {"note_id": "note-one"}, "alice")
        self.assertNotIn("key_sentences", agent_detail)
        from services.export_service import create_txt_export
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "note.txt"
            old_note = next(item for item in notes.read_notes() if item["id"] == "note-one")
            create_txt_export(old_note, path)
            exported = path.read_text(encoding="utf-8")
            self.assertNotIn("关键句：", exported)
            self.assertNotIn("历史标注内容。", exported)

    def test_historical_results_and_pending_proposals_cannot_execute_or_reappear(self):
        from services.agent_action_service import ActionStore, ActionError, SaveNoteResultAction
        from services.agent_note_service import _fingerprint
        before = self.stored_note()
        result = {"note_id": "note-one", "operation": "highlights", "text": "事务保证一致性。",
                  "data": {"highlights": self.marks}, "selection": None,
                  "note_hash": _fingerprint(notes.read_notes()[0])}
        rid = self.conversations.put_note_result("alice", self.cid, result)
        for mode in ("highlights", "append", "replace", "version"):
            with self.assertRaises(ActionError):
                SaveNoteResultAction().resolve("alice", {"note_id": "note-one", "result_id": rid,
                    "conversation_id": self.cid, "mode": mode})
        with tempfile.TemporaryDirectory() as directory:
            store = ActionStore(Path(directory) / "actions.json", {"save_note_result": SaveNoteResultAction()}, lambda: 100)
            self.addCleanup(store.close)
            base = {"owner_user_id": "alice", "conversation_id": self.cid, "title": "历史提案",
                    "target": "note-one", "impact": "旧高亮", "snapshot": result,
                    "created_at": 10, "expires_at": 500, "retain_until": 1000,
                    "status": "pending", "result": None, "error": None}
            proposals = [{**base, "action_id": "remove", "type": "remove_note_highlights",
                          "params": {"note_id": "note-one", "sentence_id": "all"}},
                         {**base, "action_id": "save", "type": "save_note_result",
                          "params": {"note_id": "note-one", "result_id": rid,
                                     "conversation_id": self.cid, "mode": "highlights"}}]
            store._write(proposals)
            self.assertEqual(store.list_conversation("alice", self.cid), [])
            for item in proposals:
                with self.assertRaises(ActionError):
                    store.confirm("alice", self.cid, item["action_id"])
                with self.assertRaises(ActionError):
                    store.get("alice", self.cid, item["action_id"])
            store.close()
        self.assertEqual(self.stored_note(), before)
        self.assertEqual(notes.read_notes()[0]["content"], self.note["content"])
        self.assertNotIn("key_sentences", notes.read_notes()[0])

    def test_course_edit_and_regeneration_drop_historical_annotations(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "notes.md"
            source.write_text(self.note["content"], encoding="utf-8")
            course = notes.create_or_update_look_note("alice", "course", "lecture", Path(directory), account_id="account")
            course_id = course["id"]
            records = read_json_list(DATA_FILE, "读取失败")
            for record in records:
                if record["id"] == course_id:
                    record["key_sentences"] = self.marks
            write_json_list(DATA_FILE, records)
            with patch("services.tongji_account_service.get_tongji_account_service"):
                response = self.client.put("/api/notes/" + course_id, json={
                    "title": "课程", "content": "# 编辑正文", "key_sentences": self.marks})
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertNotIn("key_sentences", response.get_json()["data"])
            self.assertNotIn("key_sentences", self.stored_note(course_id))
            self.assertEqual(source.read_text(encoding="utf-8"), self.note["content"])
            records = read_json_list(DATA_FILE, "读取失败")
            for record in records:
                if record["id"] == course_id:
                    record["key_sentences"] = self.marks
                    record["content_origin"] = "generated"
            write_json_list(DATA_FILE, records)
            source.write_text("# 新生成正文", encoding="utf-8")
            regenerated = notes.create_or_update_look_note(
                "alice", "course", "lecture", Path(directory), account_id="account")
            self.assertNotIn("key_sentences", regenerated)
            self.assertNotIn("key_sentences", notes.normalize_note(regenerated))
            self.assertNotIn("key_sentences", self.stored_note(course_id))

    def test_retired_command_rejected_but_summary_and_selection_explanation_remain(self):
        from services.voice_agent_service import is_retired_annotation_request
        for instruction in ("把这段标黄", "高亮这段", "把正文高亮", "标黄这句话", "划重点并保存",
                            "highlight this note", "remove all highlights"):
            self.assertTrue(is_retired_annotation_request(instruction), instruction)
        for question in ("概括这篇笔记的重点", "讲解我选中的内容", "概括这篇笔记的教学重点",
                         "解释代码语法高亮", "What is syntax highlighting?"):
            self.assertFalse(is_retired_annotation_request(question), question)
        self.cid = self.conversations.create("alice")
        with patch("services.ai_service.summarize_text", return_value={"summary": "知识重点"}) as summarize:
            result = self.query("概括这篇笔记的重点", iter([
                self.call("process_note", {"operation": "summarize"}),
                {"content": "已概括重点", "tool_calls": []}]), {"note_id": "note-one"})
        self.assertTrue(result["success"], result)
        self.assertIn("知识重点", result["data"]["answer"])
        summarize.assert_called_once()
        self.cid = self.conversations.create("alice")
        context = {"note_id": "note-one", "selection": {"text": "事务保证一致性。", "start": 0, "end": 8}}
        with patch("services.agent_note_service.generate_note_explanation", return_value="选区讲解") as explain:
            result = self.query("讲解我选中的内容", iter([
                self.call("process_note", {"operation": "explain", "scope": "selection"}),
                {"content": "选区讲解", "tool_calls": []}]), context)
        self.assertTrue(result["success"], result)
        self.assertEqual(explain.call_args.args[0], "事务保证一致性。")
        self.assertIn("选区讲解", result["data"]["answer"])
