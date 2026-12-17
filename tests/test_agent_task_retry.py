import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.agent_action_service import ActionError, ActionStore, RetryFailedTaskAction
from services.processing_task_service import ProcessingTaskService, ProcessingTaskWorker


class RetryActionTests(unittest.TestCase):
    def setUp(self):
        from app import create_app
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.service = ProcessingTaskService(Path(self.temp.name) / "tasks.json", retry_validator=lambda _task: {"version": 1})
        self.store = ActionStore(Path(self.temp.name) / "actions.json", {"retry_failed_task": RetryFailedTaskAction()})
        self.addCleanup(self.store.close)
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="retry-agent-test")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        self.enqueued = []
        self.patches = [patch("services.processing_task_runtime.get_processing_task_service", return_value=self.service),
                        patch("services.processing_task_runtime.enqueue_processing_task", side_effect=self.enqueued.append),
                        patch("routes.voice_agent_routes.action_store", self.store),
                        patch("services.agent_action_service.action_store", self.store),
                        patch("routes.task_routes.get_processing_task_service", return_value=self.service)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.task, _ = self.service.create_or_get_active(
            "alice", {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}, operation="reprocess")
        self.service.update_display(self.task["id"], {"course_name": "数据库", "lecture_name": "第六讲"})
        self.service.transition(self.task["id"], "running", run_id="run-1")
        self.service.transition(self.task["id"], "failed", error={"code": "ASR_FAILED"})

    def conversation(self):
        return self.client.post("/api/voice-agent/conversations").get_json()["data"]["conversation_id"]

    def proposal(self, conversation):
        return self.store.propose("alice", conversation, "retry_failed_task", {"task_id": self.task["id"]})

    def headers(self, conversation):
        data = self.client.get(f"/api/voice-agent/conversations/{conversation}").get_json()["data"]
        return {"X-Agent-Conversation-ID": conversation, "X-Agent-CSRF": data["action_csrf"]}

    def test_confirmation_requeues_original_task_only_once(self):
        conversation = self.conversation()
        proposal = self.proposal(conversation)
        self.assertIn("数据库", proposal["title"])
        self.assertIn("ASR", proposal["impact"])
        self.assertEqual(self.service.get(self.task["id"])["status"], "failed")
        url = f"/api/voice-agent/actions/{proposal['action_id']}/confirm"
        headers = self.headers(conversation)
        response = self.client.post(url, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["result"],
                         {"task_id": self.task["id"], "status": "queued", "operation": "reprocess"})
        self.assertEqual(self.client.post(url, headers=headers).get_json(), response.get_json())
        self.assertEqual(self.enqueued, [self.task["id"]])
        task = self.service.get(self.task["id"])
        self.assertEqual((task["operation"], task["run_id"]), ("reprocess", "run-1"))
        self.assertEqual(task["last_retry_action_id"], proposal["action_id"])
        self.assertTrue(task["last_retry_accepted"])

    def test_expired_cancelled_cross_user_and_changed_task_do_not_enqueue(self):
        conversation = self.conversation()
        first = self.proposal(conversation)
        headers = self.headers(conversation)
        url = f"/api/voice-agent/actions/{first['action_id']}"
        self.assertEqual(self.client.post(url + "/cancel", headers=headers).status_code, 200)
        self.assertEqual(self.client.post(url + "/confirm", headers=headers).status_code, 409)
        second = self.proposal(conversation)
        with self.client.session_transaction() as session:
            session.update(user_id="bob", username="bob")
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{second['action_id']}/confirm", headers=headers).status_code, 404)
        with self.client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        self.service.transition(self.task["id"], "failed", error={"code": "NEW_ERROR"})
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{second['action_id']}/confirm", headers=headers).status_code, 409)
        self.assertEqual(self.enqueued, [])

    def test_expiry_cross_conversation_account_loss_and_active_conflict(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        other = self.conversation()
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers=self.headers(other)).status_code, 404)
        headers = self.headers(conversation)
        self.store.clock = lambda: action["expires_at"] + 1
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers=headers).status_code, 409)
        self.store.clock = time.time
        lost = self.proposal(conversation)
        self.service._retry_validator = lambda _task: (_ for _ in ()).throw(ValueError("关联 Look 账号已解绑"))
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{lost['action_id']}/confirm", headers=headers).status_code, 409)
        self.service._retry_validator = lambda _task: {"version": 1}
        conflict = self.proposal(conversation)
        self.service.create_or_get_active("alice", self.task["source"], operation="regenerate")
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{conflict['action_id']}/confirm", headers=headers).status_code, 409)
        self.assertEqual(self.enqueued, [])

    def test_worker_failure_keeps_task_failed_without_note_success_claim(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        worker = ProcessingTaskWorker(self.service, lambda _task, _report: (_ for _ in ()).throw(RuntimeError("mock failure")))
        with patch("services.processing_task_runtime.enqueue_processing_task", side_effect=worker.enqueue), \
             patch("services.processing_task_service.logger.exception"):
            worker.start()
            try:
                response = self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers=self.headers(conversation))
                self.assertEqual(response.status_code, 200)
                self.assertTrue(worker.join_idle(timeout=2))
            finally:
                worker.stop()
        self.assertEqual(self.service.get(self.task["id"])["status"], "failed")
        self.assertEqual(response.get_json()["data"]["status"], "succeeded")
        self.assertIn(response.get_json()["data"]["result"]["status"], {"queued", "running", "failed"})

    def test_two_concurrent_confirmations_share_one_result(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        gate = threading.Barrier(3)
        results = []
        def confirm():
            gate.wait()
            results.append(self.store.confirm("alice", conversation, action["action_id"]))
        threads = [threading.Thread(target=confirm) for _ in range(2)]
        for thread in threads:
            thread.start()
        gate.wait()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.enqueued, [self.task["id"]])

    def test_action_result_failure_reconciles_only_accepted_queue_receipt(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        original = self.store._write
        def fail_result(items):
            if items[0]["status"] == "succeeded":
                raise OSError("simulated action result write failure")
            return original(items)
        with patch.object(self.store, "_write", side_effect=fail_result):
            with self.assertRaises(ActionError) as caught:
                self.store.confirm("alice", conversation, action["action_id"])
            self.assertEqual(caught.exception.status, 503)
            self.assertNotIn('simulated', str(caught.exception))
        recovered = self.store.get("alice", conversation, action["action_id"])
        self.assertEqual(recovered["status"], "succeeded")
        self.assertEqual(recovered["result"]["task_id"], self.task["id"])
        self.assertEqual(self.enqueued, [self.task["id"]])

    def test_missing_queue_receipt_is_unknown_and_never_reenqueued(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        original = self.service._write
        def fail_receipt(tasks):
            if tasks[0].get("last_retry_accepted"):
                raise OSError("simulated crash after enqueue")
            return original(tasks)
        with patch.object(self.service, "_write", side_effect=fail_receipt):
            with self.assertRaises(Exception):
                self.store.confirm("alice", conversation, action["action_id"])
        self.assertEqual(self.store.get("alice", conversation, action["action_id"])["status"], "unknown")
        self.assertFalse(self.service.get(self.task["id"])["last_retry_accepted"])
        self.assertEqual(self.enqueued, [self.task["id"]])
        with self.assertRaises(Exception):
            self.store.confirm("alice", conversation, action["action_id"])
        self.assertEqual(self.enqueued, [self.task["id"]])

    def test_model_only_proposes_and_does_not_claim_note_generated(self):
        from services.voice_agent_service import run_voice_agent
        from tests.test_voice_agent import FakeClient, reply, tool
        conversation = self.conversation()
        provider = FakeClient([reply([tool("retry_failed_task", {"task_id": self.task["id"]})]),
                               reply(content="笔记已经生成")])
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
            response = self.client.post("/api/voice-agent/query", json={"text": "重试失败任务", "conversation_id": conversation})
        self.assertEqual(response.status_code, 200)
        self.assertIn("尚未入队", response.get_json()["data"]["answer"])
        self.assertNotIn("笔记已经生成", response.get_json()["data"]["answer"])
        self.assertEqual(self.service.get(self.task["id"])["status"], "failed")
        with patch("routes.voice_agent_routes.run_voice_agent", return_value=("我确认", None)):
            self.client.post("/api/voice-agent/query", json={"text": "我确认", "conversation_id": conversation})
        self.assertEqual(self.enqueued, [])

    def test_chromium_desktop_mobile_task_confirmation_in_isolated_data(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest("Optional Chromium browser test requires Playwright")
        from flask import redirect, session
        from werkzeug.serving import make_server
        from services.voice_agent_service import run_voice_agent
        from tests.test_voice_agent import FakeClient, reply, tool

        @self.app.get("/_retry_test_login")
        def login():
            session.update(user_id="alice", username="alice")
            return redirect("/notes")

        provider = FakeClient([reply([tool("retry_failed_task", {"task_id": self.task["id"]})]),
                               reply(content="笔记已经重新生成")])
        server = make_server("127.0.0.1", 0, self.app, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)), \
                 patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        page = browser.new_page(viewport={"width": 1280, "height": 800})
                        page.goto(f"http://127.0.0.1:{server.server_port}/_retry_test_login")
                        page.get_by_role("button", name="学习助手").click()
                        page.locator("#agentInput").fill(f"重试任务 {self.task['id']}")
                        page.locator("[data-agent-send]").click()
                        card = page.locator("[data-action-id]").first
                        expect(card).to_contain_text("等待确认")
                        expect(card).to_contain_text("数据库")
                        expect(card).to_contain_text("ASR")
                        self.assertEqual(self.service.get(self.task["id"])["status"], "failed")
                        card.get_by_role("button", name="确认").click()
                        expect(card).to_contain_text("重试已提交，请在任务中心查看处理结果。")
                        self.assertEqual(self.service.get(self.task["id"])["status"], "queued")
                        page.set_viewport_size({"width": 375, "height": 800})
                        page.reload()
                        page.get_by_role("button", name="学习助手").click()
                        expect(page.locator("[data-action-id]").first).to_contain_text("重试已提交，请在任务中心查看处理结果。")
                        self.assertEqual(self.enqueued, [self.task["id"]])
                    finally:
                        browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
