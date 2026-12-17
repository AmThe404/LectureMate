import unittest
from unittest.mock import patch

from services.agent_conversation_service import ConversationError, ConversationStore


class ConversationStoreTests(unittest.TestCase):
    def test_switching_existing_conversations_preserves_separate_references(self):
        store = ConversationStore()
        identifiers = []
        for title in ("合成笔记甲", "合成笔记乙"):
            identifier, history = store.begin("alice")
            self.assertEqual(history, [])
            store.finish("alice", identifier, [{"role": "user", "content": title},
                                              {"role": "assistant", "content": title}])
            identifiers.append(identifier)
        for identifier, title in zip(identifiers, ("合成笔记甲", "合成笔记乙")):
            _, history = store.begin("alice", identifier)
            self.assertEqual([message["content"] for message in history], [title, title])
            store.finish("alice", identifier)
        fresh, history = store.begin("alice")
        self.assertNotIn(fresh, identifiers)
        self.assertEqual(history, [])

    def test_owner_busy_and_delete(self):
        store = ConversationStore()
        identifier, history = store.begin("alice")
        self.assertEqual(history, [])
        self.assertEqual(store.snapshot("alice", identifier), ([], True))
        with self.assertRaisesRegex(ConversationError, "正在处理"):
            store.begin("alice", identifier)
        store.finish("alice", identifier, [{"role": "user", "content": "第一篇笔记"},
                                           {"role": "assistant", "content": "笔记 A"}])
        self.assertFalse(store.snapshot("alice", identifier)[1])
        with self.assertRaisesRegex(ConversationError, "未找到"):
            store.begin("bob", identifier)
        self.assertEqual(store.begin("alice", identifier)[1][0]["content"], "第一篇笔记")
        store.finish("alice", identifier)
        store.delete("alice", identifier)
        with self.assertRaisesRegex(ConversationError, "已过期"):
            store.begin("alice", identifier)

    def test_expires_and_caps_sessions(self):
        store = ConversationStore()
        with patch("services.agent_conversation_service.time.monotonic", return_value=100):
            identifier, _ = store.begin("alice")
            store.finish("alice", identifier)
        with patch("services.agent_conversation_service.time.monotonic", return_value=1901):
            with self.assertRaisesRegex(ConversationError, "已过期"):
                store.begin("alice", identifier)
        for _ in range(10):
            identifier, _ = store.begin("alice")
            store.finish("alice", identifier)
        self.assertEqual(len(store._items), 10)
        new_identifier, _ = store.begin("alice")
        self.assertEqual(len(store._items), 10)
        store.finish("alice", new_identifier)

    def test_thirty_turns_continue_after_pruning_with_tool_pairs_intact(self):
        import json
        store = ConversationStore()
        identifier = store.create("alice")
        for index in range(30):
            _, history = store.begin("alice", identifier)
            calls = {call["id"] for message in history for call in message.get("tool_calls", [])}
            results = {message["tool_call_id"] for message in history if message["role"] == "tool"}
            self.assertEqual(calls, results)
            self.assertLessEqual(len(json.dumps(history, ensure_ascii=False)), 15100)
            call_id = str(index)
            store.finish("alice", identifier, [
                {"role": "user", "content": str(index) + "x" * 900},
                {"role": "assistant", "content": "", "tool_calls": [{"id": call_id,
                 "type": "function", "function": {"name": "search_notes", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": call_id, "content": '{"ok":true,"notes":[]}'},
                {"role": "assistant", "content": "回答"},
            ])
        _, history = store.begin("alice", identifier)
        self.assertIn("已省略", history[0]["content"])
        self.assertEqual(store._items[identifier]["turn_count"], 30)
        self.assertEqual(len(store.visible_messages("alice", identifier)), 60)
        store.finish("alice", identifier)

    def test_compacts_tool_payload_and_keeps_reference_pair(self):
        store = ConversationStore()
        identifier, _ = store.begin("alice")
        store.finish("alice", identifier, [
            {"role": "user", "content": "找笔记"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "one", "type": "function", "function": {"name": "search_notes", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "one", "content": '{"ok":true,"notes":[{"id":"n1","title":"第一篇"},{"id":"n2","title":"第二篇"}],"total":2}'},
            {"role": "assistant", "content": "共两篇"},
        ])
        _, history = store.begin("alice", identifier)
        self.assertEqual(history[1]["tool_calls"][0]["id"], history[2]["tool_call_id"])
        self.assertIn('"id": "n2"', history[2]["content"])
        self.assertEqual(store.visible_messages("alice", identifier), [
            {"role": "user", "content": "找笔记"}, {"role": "assistant", "content": "共两篇"}])
        with self.assertRaisesRegex(ConversationError, "无权访问"):
            store.visible_messages("bob", identifier)

    def test_visible_snapshot_preserves_authorized_resource_links(self):
        store = ConversationStore()
        identifier, _ = store.begin("alice")
        turn = [
            {"role": "user", "content": "找笔记"},
            {"role": "assistant", "content": "找到笔记"},
        ]
        links = [{"type": "note", "label": "合成笔记", "href": "/api/voice-agent/resources/note/n1"}]

        store.finish("alice", identifier, turn, visible_links=links)

        visible = store.visible_messages("alice", identifier)
        self.assertNotIn("links", visible[0])
        self.assertEqual(visible[1]["links"], links)

    def test_history_prunes_whole_turns_without_resetting_turn_count(self):
        store = ConversationStore()
        store.max_history_chars = 160
        identifier, _ = store.begin("alice")
        for index in range(3):
            store.finish("alice", identifier, [{"role": "user", "content": str(index) * 60},
                                               {"role": "assistant", "content": "回答"}])
            if index < 2:
                store.begin("alice", identifier)
        _, history = store.begin("alice", identifier)
        self.assertEqual(history[0]["role"], "system")
        self.assertIn("已省略", history[0]["content"])
        self.assertEqual([message["content"] for message in store.visible_messages("alice", identifier)
                          if message["role"] == "user"], ["0" * 60, "1" * 60, "2" * 60])
        self.assertEqual(store._items[identifier]["turn_count"], 3)
        store.finish("alice", identifier)


class ConversationRouteTests(unittest.TestCase):
    def test_thirty_queries_and_capacity_failure_release_conversation(self):
        from app import create_app
        from services.voice_agent_service import AgentError
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-capacity-test")
        client = app.test_client()
        store = ConversationStore()
        def agent(text, user, *, history, return_turn):
            if text == "超限":
                raise AgentError("当前对话内容过长，请新建对话后继续。", code="CONTEXT_LIMIT")
            return "回答", [{"role": "user", "content": text}, {"role": "assistant", "content": "回答"}]
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        with patch("routes.voice_agent_routes.conversation_store", store), \
             patch("routes.voice_agent_routes.run_voice_agent", side_effect=agent), \
             patch("routes.voice_agent_routes.rate_limiter.acquire"):
            identifier = client.post("/api/voice-agent/conversations").get_json()["data"]["conversation_id"]
            for index in range(30):
                response = client.post("/api/voice-agent/query", json={"text": str(index), "conversation_id": identifier})
                self.assertEqual(response.status_code, 200)
            failed = client.post("/api/voice-agent/query", json={"text": "超限", "conversation_id": identifier})
            self.assertEqual(failed.status_code, 400)
            self.assertEqual(failed.get_json()["data"]["code"], "CONTEXT_LIMIT")
            snapshot = client.get(f"/api/voice-agent/conversations/{identifier}").get_json()["data"]
            self.assertFalse(snapshot["processing"])
            self.assertEqual(len(snapshot["messages"]), 60)
            self.assertEqual(store._items[identifier]["turn_count"], 30)
            self.assertEqual(client.post("/api/voice-agent/query", json={"text": "继续", "conversation_id": identifier}).status_code, 200)
            store.begin("alice", identifier)
            busy = client.post("/api/voice-agent/query", json={"text": "等待", "conversation_id": identifier})
            self.assertEqual(busy.status_code, 409)
            self.assertEqual(busy.get_json()["data"]["code"], "CONVERSATION_BUSY")
            store.finish("alice", identifier)

    def test_cross_request_history_owner_and_failure_isolation(self):
        from app import create_app
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-conversation-test")
        client = app.test_client()
        store = ConversationStore()
        def agent(text, user, *, history, return_turn):
            if text == "失败":
                from services.voice_agent_service import AgentError
                raise AgentError("模型服务不可用", 502)
            return "回答", [{"role": "user", "content": text}, {"role": "assistant", "content": "回答"}]
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        with patch("routes.voice_agent_routes.conversation_store", store), \
             patch("routes.voice_agent_routes.run_voice_agent", side_effect=agent) as mocked:
            first = client.post("/api/voice-agent/query", json={"text": "第一篇"}).get_json()["data"]
            identifier = first["conversation_id"]
            client.post("/api/voice-agent/query", json={"text": "第二篇", "conversation_id": identifier})
            self.assertEqual(mocked.call_args.kwargs["history"][0]["content"], "第一篇")
            visible = client.get(f"/api/voice-agent/conversations/{identifier}").get_json()["data"]["messages"]
            self.assertEqual([message["content"] for message in visible], ["第一篇", "回答", "第二篇", "回答"])
            self.assertEqual(client.post("/api/voice-agent/query", json={"text": "失败", "conversation_id": identifier}).status_code, 502)
            self.assertEqual(len(store._items[identifier]["turns"]), 2)
            with client.session_transaction() as session:
                session.update(user_id="bob", username="bob")
            denied = client.post("/api/voice-agent/query", json={"text": "窃取", "conversation_id": identifier})
            self.assertEqual(denied.status_code, 404)
            self.assertEqual(client.get(f"/api/voice-agent/conversations/{identifier}").status_code, 404)

    def test_precreated_conversation_has_same_auth_and_busy_rules(self):
        from app import create_app
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-precreate-test")
        client = app.test_client()
        store = ConversationStore()
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        with patch("routes.voice_agent_routes.conversation_store", store):
            response = client.post("/api/voice-agent/conversations")
            identifier = response.get_json()["data"]["conversation_id"]
            self.assertEqual(response.status_code, 200)
            self.assertEqual(client.get(f"/api/voice-agent/conversations/{identifier}").get_json()["data"]["processing"], False)
            store.begin("alice", identifier)
            self.assertTrue(client.get(f"/api/voice-agent/conversations/{identifier}").get_json()["data"]["processing"])
            store.finish("alice", identifier)
            with client.session_transaction() as session:
                session.update(user_id="bob", username="bob")
            self.assertEqual(client.get(f"/api/voice-agent/conversations/{identifier}").status_code, 404)

    def test_advisory_response_restores_without_injecting_model_history(self):
        from app import create_app
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-advisory-test")
        client = app.test_client()
        store = ConversationStore()
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        with patch("routes.voice_agent_routes.conversation_store", store), \
             patch("routes.voice_agent_routes.run_voice_agent", return_value=("部分查询失败", None)):
            identifier = client.post("/api/voice-agent/query", json={"text": "找笔记"}).get_json()["data"]["conversation_id"]
            visible = client.get(f"/api/voice-agent/conversations/{identifier}").get_json()["data"]["messages"]
            self.assertEqual([message["content"] for message in visible], ["找笔记", "部分查询失败"])
            self.assertEqual(store.begin("alice", identifier)[1], [])
            store.finish("alice", identifier)
            with client.session_transaction() as session:
                session.update(user_id="alice", username="alice")
            self.assertEqual(client.delete(f"/api/voice-agent/conversations/{identifier}").status_code, 200)
            self.assertEqual(client.get(f"/api/voice-agent/conversations/{identifier}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
