"""Feature orchestration uses real routes/stores with isolated Notes and mocked LLMs."""
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from flask import g

from tests.test_agent_note_processing import AgentNoteTestCase
from services.storage_service import write_json_list
from utils.config import DATA_FILE


class AgentFeatureIntegrationTests(AgentNoteTestCase):
    def setUp(self):
        super().setUp()
        from services.agent_action_service import ActionStore, action_store
        self.client = self.app.test_client()
        with self.client.session_transaction() as state:
            state.update(user_id="alice", username="alice")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actions = ActionStore(Path(directory.name) / "actions.json", dict(action_store.handlers))
        self.addCleanup(self.actions.close)
        for target, value in (("routes.voice_agent_routes.conversation_store", self.conversations),
                              ("routes.voice_agent_routes.action_store", self.actions),
                              ("services.agent_action_service.action_store", self.actions)):
            item = patch(target, value)
            item.start()
            self.addCleanup(item.stop)

    from tests.test_agent_note_processing import AgentNoteCallingTests as _calling
    query = _calling.query
    call = staticmethod(_calling.call)

    def test_global_search_covers_both_types_and_filters(self):
        from services.voice_agent_service import _execute, _validate
        account = patch("services.tongji_account_service.get_tongji_account_service")
        account.start()
        self.addCleanup(account.stop)
        write_json_list(DATA_FILE, [self.note, {**self.note, "id": "course-note", "source_type": "look", "source": {"account_id": "account"}},
                                   {**self.note, "id": "foreign", "user_id": "bob"}])
        self.assertEqual(_validate("search_notes", {"source_type": "manual"})["source_type"], "manual")
        all_notes = _execute("search_notes", {"query": "事务"}, "alice")["notes"]
        self.assertEqual({note["source_type"] for note in all_notes}, {"manual", "look"})
        self.assertNotIn("foreign", [note["id"] for note in all_notes])
        for kind in ("manual", "look"):
            results = _execute("search_notes", {"query": "事务", "source_type": kind}, "alice")["notes"]
            self.assertEqual([note["source_type"] for note in results], [kind])



    def test_explicit_global_search_ignores_current_body_search_guess(self):
        write_json_list(DATA_FILE, [self.note, {**self.note, "id": "other-note", "title": "另一篇"}])
        def checked(messages):
            result = json.loads(messages[-1]["content"])
            self.assertEqual(result["total"], 2)
            return {"content": "找到 2 篇笔记：数据库课堂、另一篇", "tool_calls": []}
        result = self.query("在整个笔记库搜索事务", iter([
            self.call("process_note", {"operation": "search", "query": "事务"}), checked]), {"note_id": "note-one"})
        self.assertIn("2 篇", result["data"]["answer"])
        self.assertIn("数据库课堂", result["data"]["answer"])
        self.assertIn("另一篇", result["data"]["answer"])

    def test_audio_start_cannot_use_model_guess_to_disambiguate(self):
        from services.voice_agent_service import _execute
        g.agent_user_text = "保存上传的音频"
        g.agent_page_context = {"page_type": "local_audio", "audio": {"reference": "verified-reference", "ready": True}}
        with patch("services.agent_audio_service.audio_store.bind_existing", return_value={"audio_id": "page-audio"}) as bind, \
                patch("services.agent_audio_service.start_audio", return_value={"task_id": "task-one", "status": "queued"}) as start:
            _execute("audio_note", {"operation": "start", "audio_id": "model-guessed"}, "alice")
        bind.assert_called_once_with("alice", self.cid, "verified-reference", "", original_filename="")
        start.assert_called_once_with("alice", self.cid, "page-audio")

    def test_audio_retry_requires_unique_or_explicit_selection(self):
        from services.voice_agent_service import _execute, AgentError
        g.agent_user_text = "重试音频"
        g.agent_page_context = {}
        records = [{"audio_id": "a", "task_id": "task-a", "status": "failed"},
                   {"audio_id": "b", "task_id": "task-b", "status": "failed"}]
        with patch("services.agent_audio_service.list_audio", return_value=records), patch("services.agent_audio_service.retry_audio_task") as retry:
            with self.assertRaises(AgentError):
                _execute("audio_note", {"operation": "retry", "task_id": "task-a"}, "alice")
            retry.assert_not_called()

    def test_audio_context_is_checked_before_model(self):
        with patch("services.voice_agent_service.get_llm_service") as llm:
            response = self.client.post("/api/voice-agent/query", json={"text": "保存音频", "conversation_id": self.cid,
                "page_context": {"page_type": "local_audio", "audio": {"reference": "not-owned", "ready": True}}})
        self.assertEqual(response.status_code, 404)
        llm.assert_not_called()


    def test_mixed_type_request_and_quoted_title_do_not_narrow_global_search(self):
        with patch("services.tongji_account_service.get_tongji_account_service"):
            write_json_list(DATA_FILE, [self.note, {**self.note, "id": "course-note", "source_type": "look",
                                                  "source": {"account_id": "owned"}}])
            for text in ("搜索普通笔记和课程笔记中的事务", "搜索标题《普通笔记》中的事务"):
                def checked(messages):
                    self.assertEqual(json.loads(messages[-1]["content"])["total"], 2)
                    return {"content": "两类笔记", "tool_calls": []}
                result = self.query(text, iter([self.call("search_notes", {"query": "事务", "source_type": "manual"}), checked]))
                self.assertTrue(result["success"], result)

    def test_unbound_course_is_not_searchable_readable_or_navigable(self):
        from services.voice_agent_service import _execute, AgentError
        from services.tongji_account_service import AccountNotFoundError
        write_json_list(DATA_FILE, [self.note, {**self.note, "id": "course-note", "source_type": "look",
                                              "source": {"account_id": "revoked"}}])
        with patch("services.tongji_account_service.get_tongji_account_service") as manager:
            manager.return_value.get_owned_account.side_effect = AccountNotFoundError()
            self.assertEqual([note["id"] for note in _execute("search_notes", {"query": "事务"}, "alice")["notes"]], ["note-one"])
            with self.assertRaises(AgentError):
                _execute("get_note_detail", {"note_id": "course-note"}, "alice")
            self.assertEqual(self.client.get("/api/voice-agent/resources/note/course-note").status_code, 404)
