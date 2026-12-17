"""Display receipts use the existing bounded conversation, never model turns."""
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from app import app
from services.agent_conversation_service import ConversationStore
from services.agent_action_service import ActionStore


class StatusEventRouteTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, SECRET_KEY="status-test")
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        self.store = ConversationStore()
        self.cid = self.store.create("alice")
        patcher = patch("routes.voice_agent_routes.conversation_store", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        actions = ActionStore(Path(directory.name) / "actions.json")
        self.addCleanup(actions.close)
        patcher = patch("routes.voice_agent_routes.action_store", actions)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.url = f"/api/voice-agent/conversations/{self.cid}/events"

    def test_receipt_upsert_restore_and_model_isolation(self):
        for text in ("请求失败", "已核对，没有重复提交"):
            response = self.client.post(self.url, json={"event_id": "request-1", "content": text})
            self.assertEqual(response.status_code, 200)
        payload = self.client.get(f"/api/voice-agent/conversations/{self.cid}").get_json()["data"]
        self.assertEqual(payload["messages"], [{"role": "operation", "event_id": "request-1", "content": "已核对，没有重复提交"}])
        self.assertEqual(payload["visible_revision"], 0)
        _, history = self.store.begin("alice", self.cid)
        self.assertEqual(history, [])
        self.store.finish("alice", self.cid)

    def test_invalid_payload_owner_and_csrf_are_rejected(self):
        base = {"event_id": "event-1", "content": "结果"}
        for change in ({"content": "x" * 4001}, {"event_id": "../bad"}, {"event_id": "x" * 101},
                       {"content": None}, {"role": "assistant"}, {"uncertain": "true"}):
            self.assertEqual(self.client.post(self.url, json={**base, **change}).status_code, 400)
        self.assertEqual(self.client.post(self.url, json=base, auto_csrf=False).status_code, 403)
        self.assertEqual(self.client.post(self.url, json=base, headers={"Origin": "https://other.test"}).status_code, 403)
        other = self.store.create("bob")
        self.assertEqual(self.client.post(f"/api/voice-agent/conversations/{other}/events", json=base).status_code, 404)
        self.assertEqual(self.client.post(self.url, json={**base, "action_id": "missing"}).status_code, 404)
        self.assertEqual(self.store.visible_messages("alice", self.cid), [])

    def test_receipt_does_not_complete_a_busy_query(self):
        self.store.begin("alice", self.cid)
        self.client.post(self.url, json={"event_id": "pending", "content": "结果未知"})
        self.assertTrue(self.store.snapshot("alice", self.cid)[1])
        self.store.finish("alice", self.cid)
