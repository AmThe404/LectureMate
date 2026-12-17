import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from services.agent_resource_links import links_from_turn


def turn(name, arguments, result):
    return [{"role": "user", "content": "查看资源"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "call-1", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)}}]},
            {"role": "tool", "tool_call_id": "call-1", "content": json.dumps(result)},
            {"role": "assistant", "content": "模型写了 /notes/forged"}]


class AgentResourceLinkTests(unittest.TestCase):
    def test_only_successful_tool_results_create_links(self):
        found = links_from_turn(turn("search_notes", {}, {"ok": True, "notes": [
            {"id": "n1", "title": "第一篇"}, {"id": "n1", "title": "第一篇"},
            {"id": "n2", "title": "第二篇"}]}), "alice",
            candidate_note_ids=["n1", "n2", "forged"])
        self.assertEqual([link["href"] for link in found], [
            "/api/voice-agent/resources/note/n1", "/api/voice-agent/resources/note/n2"])
        self.assertEqual(links_from_turn(turn("search_notes", {}, {"ok": False, "notes": [
            {"id": "forged", "title": "伪造"}]}), "alice", candidate_note_ids=["forged"]), [])
        self.assertEqual(links_from_turn([{"role": "assistant", "content": "[伪造](/notes/forged)"}], "alice"), [])

    def test_lists_do_not_append_links(self):
        for name, args, result in [
            ("search_courses", {}, {"courses": [{"id": f"c{i}", "name": "课程"} for i in range(12)]}),
            ("search_notes", {}, {"notes": [{"id": "n1", "title": "笔记"}]}),
            ("list_lectures", {"course_id": "c1"}, {"lectures": [{"id": "l1"}]}),
            ("list_tasks", {}, {"tasks": [{"id": "t1"}]}),
        ]:
            with self.subTest(name=name):
                self.assertEqual(links_from_turn(turn(name, args, {"ok": True, **result}), "alice"), [])

    def test_detail_prefers_one_note_entry(self):
        found = links_from_turn(turn("get_lecture_status", {
            "course_id": "c1", "lecture_id": "l1", "account_id": "owned"
        }, {"ok": True, "note_id": "n1"}), "alice")
        self.assertEqual([link["href"] for link in found], ["/api/voice-agent/resources/note/n1"])

    def test_transcript_window_points_back_to_its_verified_note(self):
        found = links_from_turn(turn("read_lecture_transcript_window", {"start_seconds": 74},
                                     {"ok": True, "note_id": "n1", "segments": []}), "alice")
        self.assertEqual([link["href"] for link in found], ["/api/voice-agent/resources/note/n1"])

    def test_only_latest_user_turn_can_supply_links(self):
        historical = turn("open_note", {"note_id": "old"}, {"ok": True, "id": "old"})
        current = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "你好"}]
        self.assertEqual(links_from_turn(historical + current, "alice"), [])

    def test_intermediate_search_and_detail_do_not_leak_into_final_list(self):
        detail = turn("get_note_detail", {}, {"ok": True, "id": "n1"})
        listing = turn("search_notes", {}, {"ok": True, "notes": [{"id": "n2"}]})
        self.assertEqual(links_from_turn(detail[:-1] + listing[1:], "alice"), [])

    def test_verified_course_and_lecture_links(self):
        with patch("services.agent_resource_links.get_tongji_account_service") as manager:
            manager.return_value.get_active_account.return_value = {"id": "owned"}
            found = links_from_turn(turn("get_lecture_status", {"course_id": "course_1", "lecture_id": "lecture_1"},
                {"ok": True}), "alice")
        self.assertEqual(found[0]["href"],
                         "/api/voice-agent/resources/course/course_1?account_id=owned&lecture_id=lecture_1")

    def test_query_and_restore_keep_ids_without_promoting_history_links(self):
        from app import create_app
        from services.agent_conversation_service import ConversationStore
        from tests.test_agent_note_navigation import call, reply

        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="resource-policy-test")
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        store = ConversationStore()
        note = {"id": "n1", "title": "矩阵", "user_id": "alice", "content": "正文"}
        with patch("routes.voice_agent_routes.conversation_store", store), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                 base_url="https://example.invalid", api_key="mock", model="mock")), \
             patch("services.voice_agent_service.search_notes_by_keyword", return_value=[note]), \
             patch("services.voice_agent_service.read_notes", return_value=[note]), \
             patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", side_effect=[
                 reply(call("search_notes", {})), reply(content="1. 矩阵"),
                 reply(call("open_note", {"note_id": "n1"})), reply(),
                 reply(call("get_assistant_help", {"topic": "capabilities"})), reply()]):
            first = client.post("/api/voice-agent/query", json={"text": "列出笔记"}).get_json()["data"]
            identifier = first["conversation_id"]
            self.assertEqual(first["links"], [])
            self.assertIn('"id": "n1"', store._items[identifier]["turns"][0][2]["content"])
            opened = client.post("/api/voice-agent/query", json={
                "text": "打开第1篇笔记", "conversation_id": identifier}).get_json()["data"]
            self.assertEqual(opened["navigation"]["note_id"], "n1")
            self.assertEqual(len(opened["links"]), 1)
            help_reply = client.post("/api/voice-agent/query", json={
                "text": "你能做什么", "conversation_id": identifier}).get_json()["data"]
            self.assertEqual(help_reply["links"], [])
            self.assertIsNone(help_reply["navigation"])
            restored = client.get(f"/api/voice-agent/conversations/{identifier}").get_json()["data"]["messages"]
            self.assertNotIn("links", restored[1])
            self.assertEqual(restored[3]["links"], opened["links"])
            self.assertNotIn("links", restored[-1])

    def test_server_disambiguation_offers_only_current_matching_candidates(self):
        from flask import Flask, g, session
        from services.voice_agent_service import run_voice_agent
        from tests.test_agent_note_navigation import call, reply

        app = Flask(__name__)
        app.secret_key = "candidate-test"
        notes = [{"id": "n1", "title": "矩阵一", "user_id": "alice"},
                 {"id": "n2", "title": "矩阵二", "user_id": "alice"}]
        for attempt_open in (False, True):
            responses = [reply(call("search_notes", {"query": "矩阵"}))]
            if attempt_open:
                responses.append(reply(call("open_note", {"note_id": "n1"})))
            responses.append(reply())
            with self.subTest(attempt_open=attempt_open), app.test_request_context("/"), \
                 patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
                     base_url="https://example.invalid", api_key="mock", model="mock")), \
                 patch("services.voice_agent_service.search_notes_by_keyword", return_value=notes), \
                 patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", side_effect=responses):
                session.update(user_id="alice", username="alice")
                _, current = run_voice_agent("打开标题包含“矩阵”的笔记", "alice", return_turn=True)
                self.assertIsNone(g.agent_navigation)
                links = links_from_turn(current, "alice", candidate_note_ids=g.agent_candidate_note_ids)
                self.assertEqual([item["label"] for item in links], ["矩阵一", "矩阵二"])

    def test_redirect_rechecks_current_user_and_resource(self):
        from app import create_app
        from tests.test_voice_agent import Accounts
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-link-test")
        client = app.test_client()
        note = {"id": "n1", "user_id": "alice", "note_state": "active"}
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        with patch("routes.voice_agent_routes.read_notes", return_value=[note]), \
             patch("routes.voice_agent_routes.get_tongji_account_service", return_value=Accounts()), \
             patch("services.voice_agent_service.get_tongji_account_service", return_value=Accounts()):
            self.assertEqual(client.get("/api/voice-agent/resources/note/n1").headers["Location"], "/notes/n1")
            self.assertEqual(client.get("/api/voice-agent/resources/course/course_1?account_id=owned&lecture_id=lecture_1").status_code, 302)
            self.assertEqual(client.get("/api/voice-agent/resources/course/course_1?account_id=owned&lecture_id=missing").status_code, 404)
            self.assertEqual(client.get("/api/voice-agent/resources/course/course_1?account_id=other").status_code, 404)
            with client.session_transaction() as session:
                session.update(user_id="bob", username="bob")
            self.assertEqual(client.get("/api/voice-agent/resources/note/n1").status_code, 404)
            self.assertEqual(client.get("/api/voice-agent/resources/course/course_1?account_id=owned").status_code, 404)


if __name__ == "__main__":
    unittest.main()
