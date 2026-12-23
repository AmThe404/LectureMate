import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.agent_action_service import ActionError, ActionStore, RegenerateLectureNoteAction
from services.processing_task_service import ProcessingTaskService


class RegenerateActionTests(unittest.TestCase):
    def setUp(self):
        from app import create_app
        from services import note_service
        from services.lecture_manifest_service import complete_attempt, create_attempt
        from routes import look_routes

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        for name, value in (("services.note_service.DATA_FILE", root / "notes.json"),
                            ("routes.look_routes.DATA_FILE", root / "notes.json"),
                            ("services.note_service.AUDIO_OUTPUT_FOLDER", root / "outputs"),
                            ("routes.look_routes.AUDIO_OUTPUT_FOLDER", root / "outputs")):
            patcher = patch(name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (root / "notes.json").write_text("[]", encoding="utf-8")
        self.owner = "student"
        self.source = {"account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        self.identity = {"owner_user_id": self.owner, **self.source}
        self.output = look_routes.account_output_dir(self.owner, **self.source)
        attempt = create_attempt(self.output, self.identity)
        self.generation = self.output / "generations" / attempt["run_id"]
        (self.generation / "slides").mkdir(parents=True)
        files = {"notes.md": "generated text", "transcript.txt": "transcription", "transcript.srt": "srt",
                 "transcript.json": json.dumps(self.identity),
                 "notes_status.json": json.dumps({"notes_status": "success"}),
                 "timeline.txt": "timeline", "slides/status.json": '{"status":"skipped_no_slides","count":0}',
                 "slides/index.json": '{"items":[]}', "lecture_analysis.json": '{"status":"success"}'}
        for name, content in files.items():
            (self.generation / name).write_text(content, encoding="utf-8")
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="isolated-regeneration")
        with self.app.test_request_context():
            self.note = note_service.create_or_update_look_note(
                self.owner, "course", "lecture", self.generation, account_id="account", username="student")
        complete_attempt(self.output, attempt, look_routes._generation_artifacts(self.generation), self.note["id"])
        self.service = ProcessingTaskService(root / "tasks.json")
        self.store = ActionStore(root / "actions.json", {"regenerate_lecture_note": RegenerateLectureNoteAction()})
        self.addCleanup(self.store.close)
        self.enqueued = []
        self.bound = True
        self.course = True
        self.lecture = True

        def owned(_user, _account):
            if not self.bound:
                from services.tongji_account_service import AccountNotFoundError
                raise AccountNotFoundError("unbound")
            return {"id": "account"}

        def courses(_user, _account):
            return [{"id": "course", "name": "数据库"}] if self.course else []

        def lookup(_user, _account, fn):
            return fn(SimpleNamespace(get_lectures=lambda _course: [{"id": "lecture", "title": "第六讲"}] if self.lecture else []))

        self.manager = SimpleNamespace(_lock=threading.RLock(), get_owned_account=owned,
                                       get_active_account=lambda _owner: {"id": "account"},
                                       get_courses=courses, call=lookup)
        for name, replacement in (("routes.look_routes.get_tongji_account_service", lambda: self.manager),
                                  ("services.tongji_account_service.get_tongji_account_service", lambda: self.manager),
                                  ("services.processing_task_runtime.get_processing_task_service", lambda: self.service),
                                  ("routes.look_routes.get_processing_task_service", lambda: self.service),
                                  ("services.processing_task_runtime.enqueue_processing_task", self.enqueued.append),
                                  ("routes.look_routes.enqueue_processing_task", self.enqueued.append),
                                  ("routes.voice_agent_routes.action_store", self.store),
                                  ("services.agent_action_service.action_store", self.store)):
            patcher = patch(name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id=self.owner, username=self.owner)

    def conversation(self):
        return self.client.post("/api/voice-agent/conversations").get_json()["data"]["conversation_id"]

    def propose(self, conversation):
        return self.store.propose(self.owner, conversation, "regenerate_lecture_note", dict(self.source))

    def headers(self, conversation):
        data = self.client.get(f"/api/voice-agent/conversations/{conversation}").get_json()["data"]
        return {"X-Agent-Conversation-ID": conversation, "X-Agent-CSRF": data["action_csrf"]}

    def test_proposal_does_not_enqueue_and_confirm_reuses_original_worker(self):
        from services.storage_service import read_json_list
        from services.lecture_manifest_service import read_manifest
        from services import note_service
        conversation = self.conversation()
        action = self.propose(conversation)
        self.assertIn("数据库", action["title"])
        self.assertIn("LLM", action["impact"])
        self.assertEqual(action["resources"], self.source)
        self.assertEqual(self.service.list_owned(self.owner), [])
        self.assertEqual(self.enqueued, [])
        before = read_json_list(note_service.DATA_FILE, "笔记读取失败")
        response = self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers=self.headers(conversation))
        self.assertEqual(response.status_code, 200)
        result = response.get_json()["data"]["result"]
        self.assertEqual((result["status"], result["operation"]), ("queued", "regenerate"))
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers=self.headers(conversation)).get_json(), response.get_json())
        self.assertEqual(self.enqueued, [result["task_id"]])
        task = self.service.get(result["task_id"])
        self.assertEqual((task["regenerate_action_id"], task["regenerate_accepted"]), (action["action_id"], True))
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败"), before)
        self.assertEqual(read_manifest(self.output, self.identity)["active_result"]["run_id"], task["regenerate_source_run_id"])

    def test_expiry_cancel_cross_user_and_resource_changes_refuse_execution(self):
        from services import note_service
        conversation = self.conversation()
        action = self.propose(conversation)
        headers = self.headers(conversation)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{action['action_id']}/cancel", headers=headers).status_code, 200)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers=headers).status_code, 409)
        expires = self.propose(conversation)
        self.store.clock = lambda: expires["expires_at"] + 1
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{expires['action_id']}/confirm", headers=headers).status_code, 409)
        self.store.clock = time.time
        changed = self.propose(conversation)
        self.bound = False
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{changed['action_id']}/confirm", headers=headers).status_code, 409)
        self.bound = True
        self.course = False
        with self.assertRaises(Exception):
            self.propose(conversation)
        self.course = True
        self.lecture = False
        with self.assertRaises(Exception):
            self.propose(conversation)
        self.lecture = True
        self.client.delete(f'/api/notes/{self.note["id"]}')
        with self.assertRaises(Exception):
            self.propose(conversation)
        self.assertEqual(note_service.read_notes()[0]["note_state"], "deleted")
        self.assertEqual(self.enqueued, [])
        with self.client.session_transaction() as session:
            session.update(user_id="other", username="other")
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{changed['action_id']}/confirm", headers=headers).status_code, 404)

    def test_active_task_and_missing_input_prevent_proposal(self):
        conversation = self.conversation()
        self.service.create_or_get_active(self.owner, self.source, operation="process")
        with self.assertRaises(Exception):
            self.propose(conversation)
        self.assertEqual(self.enqueued, [])
        active = self.service.list_owned(self.owner)[0]
        self.service.transition(active["id"], "cancelled")
        (self.generation / "transcript.srt").unlink()
        with self.assertRaises(Exception):
            self.propose(conversation)

    def test_confirmation_refuses_changed_note_input_and_manifest(self):
        from services import note_service
        from services.storage_service import read_json_list, write_json_list
        conversation = self.conversation()
        headers = self.headers(conversation)
        changed_note = self.propose(conversation)
        notes = read_json_list(note_service.DATA_FILE, "笔记读取失败")
        notes[0]["content"] = "用户重新编辑内容"
        write_json_list(note_service.DATA_FILE, notes)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{changed_note['action_id']}/confirm", headers=headers).status_code, 409)
        missing_input = self.propose(conversation)
        (self.generation / "transcript.srt").unlink()
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{missing_input['action_id']}/confirm", headers=headers).status_code, 409)
        self.assertEqual(self.service.list_owned(self.owner), [])

    def test_deleted_note_and_corrupt_manifest_fail_closed(self):
        conversation = self.conversation()
        action = self.propose(conversation)
        self.assertEqual(self.client.delete(f'/api/notes/{self.note["id"]}').status_code, 200)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm",
                                          headers=self.headers(conversation)).status_code, 409)
        self.assertEqual(self.service.list_owned(self.owner), [])
        (self.output / "manifest.json").write_text('{"schema_version":999}', encoding="utf-8")
        with self.assertRaises(Exception):
            self.propose(conversation)

    def test_partial_generation_without_active_task_allows_fresh_generation_and_original_resume(self):
        from routes.look_routes import regeneration_preflight
        from services.lecture_manifest_service import create_attempt, update_attempt
        conversation = self.conversation()
        self.propose(conversation)
        partial = create_attempt(self.output, self.identity, operation="regenerate")
        update_attempt(self.output, self.identity, partial, status="partial", stage="note_sync")
        fresh = regeneration_preflight(self.owner, **self.source, require_active_note=True)
        recovery = regeneration_preflight(self.owner, **self.source, require_active_note=True, retry_run_id=partial["run_id"])
        original = self.store._read()[0]["snapshot"]
        self.assertEqual(recovery["snapshot"]["note"], original["note"])
        self.assertEqual(recovery["snapshot"]["inputs"], original["inputs"])
        self.assertNotEqual(recovery["snapshot"]["manifest"], original["manifest"])
        self.assertEqual(recovery["source_run_id"], self.generation.name)
        self.assertEqual(fresh, recovery)

    def test_failed_partial_task_does_not_permanently_block_new_regeneration(self):
        from routes.look_routes import enqueue_lecture_processing_task
        from services.lecture_manifest_service import create_attempt, read_manifest, update_attempt
        from services.note_service import read_notes

        failed, _ = self.service.create_or_get_active(self.owner, self.source, operation="regenerate")
        attempt = create_attempt(self.output, self.identity, operation="regenerate")
        self.service.transition(failed["id"], "running", run_id=attempt["run_id"], stage="generating_notes")
        update_attempt(self.output, self.identity, attempt, status="partial", stage="notes")
        self.service.transition(failed["id"], "failed", stage="generating_notes", error={"code": "LLM_PROCESSING_FAILED"})
        before_manifest = read_manifest(self.output, self.identity)
        before_notes = read_notes()

        queued, _ = enqueue_lecture_processing_task(self.owner, **self.source, operation="regenerate")

        self.assertEqual((queued["status"], queued["operation"]), ("queued", "regenerate"))
        self.assertNotEqual(queued["id"], failed["id"])
        self.assertEqual(self.enqueued, [queued["id"]])
        self.assertEqual(self.service.get(failed["id"])["status"], "failed")
        self.assertEqual(read_manifest(self.output, self.identity)["active_result"], before_manifest["active_result"])
        self.assertEqual(read_notes(), before_notes)
        self.assertTrue((self.generation / "notes.md").is_file())

    def test_original_failed_task_retry_resumes_its_partial_attempt(self):
        from routes.look_routes import regeneration_preflight
        from services.lecture_manifest_service import create_attempt, read_manifest, update_attempt
        from services import note_service

        task, _ = self.service.create_or_get_active(self.owner, self.source, operation="regenerate")
        attempt = create_attempt(self.output, self.identity, operation="regenerate")
        self.service.transition(task["id"], "running", run_id=attempt["run_id"], stage="saving")
        update_attempt(self.output, self.identity, attempt, status="partial", stage="note_sync")
        self.service.transition(task["id"], "failed", stage="saving")

        with patch("utils.config.DATA_FILE", note_service.DATA_FILE):
            queued = self.service.retry(task["id"], self.owner, enqueue=self.enqueued.append)
        recovery = regeneration_preflight(self.owner, **self.source, retry_run_id=queued["run_id"], task_id=queued["id"])

        self.assertEqual((queued["id"], queued["status"], queued["run_id"]), (task["id"], "queued", attempt["run_id"]))
        self.assertEqual(recovery["source_run_id"], self.generation.name)
        self.assertEqual(read_manifest(self.output, self.identity)["latest_attempt"]["run_id"], attempt["run_id"])
        self.assertEqual(self.enqueued, [task["id"]])

    def test_restart_stranded_processing_manifest_allows_fresh_regeneration(self):
        from routes.look_routes import enqueue_lecture_processing_task
        from services.lecture_manifest_service import create_attempt, read_manifest

        abandoned = create_attempt(self.output, self.identity, operation="regenerate")
        failed_file = self.output / "generations" / abandoned["run_id"] / "transcript.txt"
        failed_file.parent.mkdir(parents=True)
        failed_file.write_text("preserve interrupted attempt", encoding="utf-8")
        self.assertEqual(read_manifest(self.output, self.identity)["latest_attempt"]["status"], "processing")
        self.assertEqual(self.service.list_owned(self.owner), [])

        queued, _ = enqueue_lecture_processing_task(self.owner, **self.source, operation="regenerate")

        self.assertEqual(queued["status"], "queued")
        self.assertEqual(self.enqueued, [queued["id"]])
        self.assertEqual(read_manifest(self.output, self.identity)["active_result"]["run_id"], self.generation.name)
        self.assertEqual(failed_file.read_text(encoding="utf-8"), "preserve interrupted attempt")

    def test_restart_before_attempt_creation_retries_original_regeneration(self):
        from routes.look_routes import enqueue_lecture_processing_task, regeneration_preflight
        from services import note_service

        queued, _ = enqueue_lecture_processing_task(self.owner, **self.source, operation="regenerate")
        self.assertIsNone(queued["run_id"])
        self.service.recover_interrupted()
        with patch("utils.config.DATA_FILE", note_service.DATA_FILE):
            retried = self.service.retry(queued["id"], self.owner, enqueue=self.enqueued.append)
        current = regeneration_preflight(self.owner, **self.source, task_id=retried["id"])
        self.assertEqual(retried["id"], queued["id"])
        self.assertEqual(current["source_run_id"], self.generation.name)
        self.assertEqual(self.enqueued, [queued["id"], queued["id"]])

    def test_queued_and_running_regeneration_are_not_enqueued_twice(self):
        from routes.look_routes import enqueue_lecture_processing_task
        from services.lecture_manifest_service import create_attempt

        first, _ = enqueue_lecture_processing_task(self.owner, **self.source, operation="regenerate")
        queued_again, _ = enqueue_lecture_processing_task(self.owner, **self.source, operation="regenerate")
        attempt = create_attempt(self.output, self.identity, operation="regenerate")
        self.service.transition(first["id"], "running", run_id=attempt["run_id"])
        running_again, _ = enqueue_lecture_processing_task(self.owner, **self.source, operation="regenerate")

        self.assertEqual({first["id"], queued_again["id"], running_again["id"]}, {first["id"]})
        self.assertEqual(self.enqueued, [first["id"]])
        self.assertEqual(len(self.service.list_owned(self.owner)), 1)

    def test_old_failed_task_cannot_resume_after_new_generation_replaces_attempt(self):
        from routes.look_routes import enqueue_lecture_processing_task
        from services.lecture_manifest_service import create_attempt, update_attempt
        from services import note_service

        failed, _ = self.service.create_or_get_active(self.owner, self.source, operation="regenerate")
        original = create_attempt(self.output, self.identity, operation="regenerate")
        self.service.transition(failed["id"], "running", run_id=original["run_id"])
        update_attempt(self.output, self.identity, original, status="partial", stage="notes")
        self.service.transition(failed["id"], "failed")
        replacement, _ = enqueue_lecture_processing_task(self.owner, **self.source, operation="regenerate")
        latest = create_attempt(self.output, self.identity, operation="regenerate")
        self.service.transition(replacement["id"], "running", run_id=latest["run_id"])
        update_attempt(self.output, self.identity, latest, status="partial", stage="notes")
        self.service.transition(replacement["id"], "failed")

        with patch("utils.config.DATA_FILE", note_service.DATA_FILE):
            with self.assertRaisesRegex(ValueError, "批次已变化"):
                self.service.retry(failed["id"], self.owner, enqueue=self.enqueued.append)

        self.assertEqual(self.service.get(failed["id"])["status"], "failed")
        self.assertEqual(self.enqueued, [replacement["id"]])

    def test_action_result_write_failure_reconciles_accepted_task(self):
        conversation = self.conversation()
        action = self.propose(conversation)
        original = self.store._write
        failed = False
        def fail_result(items):
            nonlocal failed
            if items[0]["status"] == "succeeded" and not failed:
                failed = True
                raise OSError("simulated action result failure")
            return original(items)
        with patch.object(self.store, "_write", side_effect=fail_result):
            with self.assertRaises(ActionError) as caught:
                self.store.confirm(self.owner, conversation, action["action_id"])
            self.assertEqual(caught.exception.status, 503)
        result = self.store.get(self.owner, conversation, action["action_id"])
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["result"]["task_id"], self.enqueued[0])
        self.assertEqual(len(self.enqueued), 1)

    def test_concurrent_confirmation_and_action_receipt_recovery(self):
        conversation = self.conversation()
        action = self.propose(conversation)
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.store.confirm(self.owner, conversation, action["action_id"])))
                   for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.enqueued), 1)
        task = self.service.get(results[0]["result"]["task_id"])
        saved = self.store._read()
        saved[0]["status"], saved[0]["result"] = "executing", None
        self.store._write(saved)
        recovered = self.store.get(self.owner, conversation, action["action_id"])
        self.assertEqual(recovered["status"], "succeeded")
        self.assertEqual(recovered["result"]["task_id"], task["id"])
        self.assertEqual(len(self.enqueued), 1)

    def test_different_actions_for_one_lecture_cannot_queue_twice(self):
        conversation = self.conversation()
        first, second = self.propose(conversation), self.propose(conversation)
        headers = self.headers(conversation)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{first['action_id']}/confirm", headers=headers).status_code, 200)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{second['action_id']}/confirm", headers=headers).status_code, 409)
        self.assertEqual(len(self.enqueued), 1)
        self.assertEqual(len(self.service.list_owned(self.owner)), 1)

    def test_unaccepted_receipt_is_unknown_and_never_requeued(self):
        conversation = self.conversation()
        action = self.propose(conversation)
        original = self.service._write
        def fail_ack(tasks):
            if tasks[0].get("regenerate_accepted"):
                raise OSError("simulated crash after enqueue")
            return original(tasks)
        with patch.object(self.service, "_write", side_effect=fail_ack):
            with self.assertRaises(Exception):
                self.store.confirm(self.owner, conversation, action["action_id"])
        self.assertEqual(self.store.get(self.owner, conversation, action["action_id"])["status"], "unknown")
        self.assertEqual(len(self.enqueued), 1)
        with self.assertRaises(Exception):
            self.store.confirm(self.owner, conversation, action["action_id"])
        self.assertEqual(len(self.enqueued), 1)

    def test_failed_enqueue_rolls_back_without_an_agent_success_result(self):
        conversation = self.conversation()
        action = self.propose(conversation)
        with patch("services.processing_task_runtime.enqueue_processing_task", side_effect=RuntimeError("offline")):
            response = self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers=self.headers(conversation))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.store.get(self.owner, conversation, action["action_id"])["status"], "failed")
        self.assertEqual(self.service.list_owned(self.owner), [])
        self.assertEqual(self.enqueued, [])

    def test_model_tool_only_proposes_without_claiming_generation(self):
        from services.voice_agent_service import run_voice_agent
        from tests.test_voice_agent import FakeClient, reply, tool
        conversation = self.conversation()
        provider = FakeClient([reply([tool("regenerate_lecture_note", dict(self.source))]),
                               reply(content="课堂笔记已重新生成")])
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
            response = self.client.post("/api/voice-agent/query", json={"text": "请提议重新生成第六讲笔记", "conversation_id": conversation})
        self.assertEqual(response.status_code, 200)
        self.assertIn("尚未创建处理任务", response.get_json()["data"]["answer"])
        self.assertEqual(response.get_json()["data"]["actions"][0]["type"], "regenerate_lecture_note")
        self.assertEqual(self.enqueued, [])
        self.assertEqual(self.service.list_owned(self.owner), [])

    def test_model_cannot_fabricate_confirmation_card_without_action(self):
        from services.voice_agent_service import run_voice_agent
        from tests.test_voice_agent import FakeClient, reply
        conversation = self.conversation()
        provider = FakeClient([reply(content="Here's the confirmation proposal: 待确认提案：重新生成课堂笔记")])
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
            response = self.client.post("/api/voice-agent/query", json={"text": "重新生成数据库第六讲笔记", "conversation_id": conversation})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["actions"], [])
        self.assertIn("服务端未生成操作提案", response.get_json()["data"]["answer"])
        self.assertNotIn("Here's the confirmation proposal", response.get_json()["data"]["answer"])

    def test_model_cannot_report_generation_without_a_task(self):
        from services.voice_agent_service import run_voice_agent
        from tests.test_voice_agent import FakeClient, reply
        conversation = self.conversation()
        provider = FakeClient([reply(content="课堂笔记已重新生成成功，可以查看最新内容。")])
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
            response = self.client.post("/api/voice-agent/query", json={"text": "重新生成数据库第六讲的笔记", "conversation_id": conversation})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["actions"], [])
        self.assertIn("服务端未生成操作提案", response.get_json()["data"]["answer"])
        self.assertEqual(self.service.list_owned(self.owner), [])

    def test_chromium_desktop_mobile_confirmation_and_refresh(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest("Optional Chromium acceptance requires Playwright")
        from flask import redirect, session
        from werkzeug.serving import make_server
        from services.voice_agent_service import run_voice_agent
        from tests.test_voice_agent import FakeClient, reply, tool

        @self.app.get("/_regeneration_test_login")
        def login():
            session.update(user_id=self.owner, username=self.owner)
            return redirect("/notes")

        provider = FakeClient([reply([tool("regenerate_lecture_note", dict(self.source))]),
                               reply(content="笔记已经生成")])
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
                        page.goto(f"http://127.0.0.1:{server.server_port}/_regeneration_test_login")
                        page.get_by_role("button", name="学习助手").click()
                        page.locator("#agentInput").fill("重新生成数据库第六讲课堂笔记，先展示提案")
                        page.locator("[data-agent-send]").click()
                        card = page.locator("[data-action-id]").first
                        expect(card).to_contain_text("等待确认")
                        expect(card).to_contain_text("数据库")
                        expect(card).to_contain_text("使用现有课堂资料")
                        expect(card).to_contain_text("可能产生内容生成费用")
                        expect(card).to_contain_text("原笔记暂不改变")
                        for internal in ("Look 账号 ID", "account", "课程 ID", "课次 ID", '"task_id"'):
                            expect(card).not_to_contain_text(internal)
                        self.assertEqual(self.service.list_owned(self.owner), [])
                        card.get_by_role("button", name="确认").click()
                        expect(card).to_contain_text("重新生成任务已提交")
                        for internal in ("服务端结果", "执行成功", '"task_id"', '"operation"'):
                            expect(card).not_to_contain_text(internal)
                        self.assertEqual(self.service.list_owned(self.owner)[0]["status"], "queued")
                        page.set_viewport_size({"width": 375, "height": 800})
                        page.reload()
                        page.get_by_role("button", name="学习助手").click()
                        expect(page.locator("[data-action-id]").first).to_contain_text("重新生成任务已提交")
                        self.assertEqual(len(self.enqueued), 1)
                    finally:
                        browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)


class LookDeleteServiceTests(unittest.TestCase):
    def setUp(self):
        RegenerateActionTests.setUp(self)

    def test_controlled_delete_persists_receipt_and_preserves_generation(self):
        from services.note_service import delete_look_note_controlled, look_note_delete_snapshot, reconcile_look_note_delete
        from services.storage_service import read_json_list
        from services import note_service
        from services.lecture_manifest_service import read_manifest
        manifest_before = read_manifest(self.output, self.identity)
        raw_before = read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]
        snapshot = look_note_delete_snapshot(self.owner, self.note["id"])
        result = delete_look_note_controlled(self.owner, self.note["id"], snapshot, "a" * 32)
        raw_after = read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]
        self.assertEqual(raw_after["note_state"], "deleted")
        self.assertEqual(raw_after["_last_agent_delete_action_id"], "a" * 32)
        self.assertEqual(raw_after["content"], raw_before["content"])
        self.assertEqual(result["deletion_token"], raw_after["deletion_token"])
        self.assertEqual(reconcile_look_note_delete(self.owner, self.note["id"], "a" * 32)["deletion_token"], result["deletion_token"])
        self.assertEqual(delete_look_note_controlled(self.owner, self.note["id"], snapshot, "a" * 32)["deletion_token"], result["deletion_token"])
        self.assertEqual(read_manifest(self.output, self.identity), manifest_before)
        self.assertTrue(self.generation.joinpath("transcript.srt").exists())
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)

    def test_account_owner_task_and_lecture_lease_boundaries(self):
        from services.note_service import LookNoteDeleteError, look_note_delete_snapshot
        from routes.look_routes import _lecture_processing
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 200)
        with self.assertRaises(LookNoteDeleteError):
            look_note_delete_snapshot("other", self.note["id"])
        self.bound = False
        with self.assertRaises(LookNoteDeleteError):
            look_note_delete_snapshot(self.owner, self.note["id"])
        self.bound = True
        self.course = False
        with self.assertRaises(LookNoteDeleteError):
            look_note_delete_snapshot(self.owner, self.note["id"])
        self.course = True
        self.lecture = False
        with self.assertRaises(LookNoteDeleteError):
            look_note_delete_snapshot(self.owner, self.note["id"])
        self.lecture = True
        task, _created = self.service.create_or_get_active(self.owner, self.source)
        with self.assertRaises(LookNoteDeleteError):
            look_note_delete_snapshot(self.owner, self.note["id"])
        self.service.transition(task["id"], "cancelled")
        lease = _lecture_processing.registry.try_acquire(_lecture_processing.key(self.identity))
        self.assertIsNotNone(lease)
        try:
            with self.assertRaises(LookNoteDeleteError):
                look_note_delete_snapshot(self.owner, self.note["id"])
        finally:
            lease.release()

    def test_look_reauthentication_does_not_hold_account_lock(self):
        from services.note_service import delete_look_note_controlled, look_note_delete_snapshot
        snapshot = look_note_delete_snapshot(self.owner, self.note["id"])
        login_lock = threading.Lock()
        login_held = threading.Event()
        call_started = threading.Event()
        account_acquired = threading.Event()
        original_call = self.manager.call

        def busy_login():
            with login_lock:
                login_held.set()
                if call_started.wait(timeout=3):
                    with self.manager._lock:
                        account_acquired.set()

        def call_after_login(owner, account, callback):
            call_started.set()
            if not login_lock.acquire(timeout=2):
                raise RuntimeError("lock order prevents reauthentication")
            try:
                return original_call(owner, account, callback)
            finally:
                login_lock.release()

        thread = threading.Thread(target=busy_login)
        thread.start()
        self.assertTrue(login_held.wait(timeout=2))
        with patch.object(self.manager, "call", side_effect=call_after_login):
            try:
                result = delete_look_note_controlled(self.owner, self.note["id"], snapshot, "f" * 32)
            finally:
                thread.join(timeout=5)
        self.assertTrue(account_acquired.is_set())
        self.assertEqual(result["note_state"], "deleted")

    def test_uncertain_task_status_and_processing_manifest_fail_closed(self):
        from services.note_service import LookNoteDeleteError, look_note_delete_snapshot
        from services.storage_service import read_json_list, write_json_list
        self.service.create_or_get_active(self.owner, self.source)
        tasks = read_json_list(self.service.path, "任务读取失败")
        tasks[0]["status"] = "unrecognized"
        write_json_list(self.service.path, tasks)
        with self.assertRaises(LookNoteDeleteError):
            look_note_delete_snapshot(self.owner, self.note["id"])
        tasks[0]["status"] = "cancelled"
        write_json_list(self.service.path, tasks)
        manifest_file = self.output / "manifest.json"
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest["latest_attempt"] = {**manifest["latest_attempt"], "status": "processing"}
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(LookNoteDeleteError):
            look_note_delete_snapshot(self.owner, self.note["id"])

    def test_stale_note_and_invalid_manifest_never_delete(self):
        from services.note_service import LookNoteDeleteError, delete_look_note_controlled, look_note_delete_snapshot
        from services import note_service
        from services.storage_service import read_json_list, write_json_list
        snapshot = look_note_delete_snapshot(self.owner, self.note["id"])
        notes = read_json_list(note_service.DATA_FILE, "笔记读取失败")
        notes[0]["content"] = "用户新编辑"
        write_json_list(note_service.DATA_FILE, notes)
        with self.assertRaises(LookNoteDeleteError):
            delete_look_note_controlled(self.owner, self.note["id"], snapshot, "b" * 32)
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["note_state"], "active")
        (self.output / "manifest.json").write_text('{"schema_version":999}', encoding="utf-8")
        with self.assertRaises(LookNoteDeleteError):
            look_note_delete_snapshot(self.owner, self.note["id"])

    def test_note_write_and_cache_failures_are_distinguished(self):
        from services.note_service import delete_look_note_controlled, look_note_delete_snapshot
        from services import note_service
        from services.storage_service import read_json_list
        snapshot = look_note_delete_snapshot(self.owner, self.note["id"])
        with patch("services.note_service.write_json_list", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                delete_look_note_controlled(self.owner, self.note["id"], snapshot, "c" * 32)
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["note_state"], "active")
        cache = SimpleNamespace(update_lecture_note_state=lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("cache failed")),
                                invalidate_lecture_state=lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("cache failed")))
        with patch("services.look_cache_service.get_look_cache_service", return_value=cache):
            result = delete_look_note_controlled(self.owner, self.note["id"], snapshot, "c" * 32)
        self.assertIn("cache_warning", result)
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["note_state"], "deleted")

    def test_deletion_restoration_and_redeletion_use_distinct_tokens(self):
        from services.note_service import (LookNoteDeleteError, delete_look_note_controlled,
                                           look_note_delete_snapshot, reconcile_look_note_delete, restore_look_note)
        first = look_note_delete_snapshot(self.owner, self.note["id"])
        deleted = delete_look_note_controlled(self.owner, self.note["id"], first, "d" * 32)
        restored = restore_look_note(self.owner, self.note["id"])
        self.assertEqual(restored["note_state"], "active")
        with self.assertRaises(LookNoteDeleteError):
            delete_look_note_controlled(self.owner, self.note["id"], first, "d" * 32)
        second = look_note_delete_snapshot(self.owner, self.note["id"])
        again = delete_look_note_controlled(self.owner, self.note["id"], second, "e" * 32)
        self.assertNotEqual(deleted["deletion_token"], again["deletion_token"])
        self.assertIsNone(reconcile_look_note_delete(self.owner, self.note["id"], "d" * 32))


class LookDeleteActionTests(unittest.TestCase):
    def setUp(self):
        RegenerateActionTests.setUp(self)
        from services.agent_action_service import DeleteLookNoteAction
        from services import note_service
        from services.storage_service import read_json_list, write_json_list
        notes = read_json_list(note_service.DATA_FILE, "笔记读取失败")
        notes[0]["title"] = "第六讲课堂笔记"
        notes[0]["source"].update(course_name="数据库", lecture_name="第六讲")
        write_json_list(note_service.DATA_FILE, notes)
        self.note = notes[0]
        self.store.handlers["delete_look_note"] = DeleteLookNoteAction()

    def conversation(self):
        return RegenerateActionTests.conversation(self)

    def headers(self, conversation):
        return RegenerateActionTests.headers(self, conversation)

    def propose(self, conversation):
        return self.store.propose(self.owner, conversation, "delete_look_note", {"note_id": self.note["id"]})

    def test_confirm_hides_note_and_preserves_all_classroom_artifacts(self):
        from services import note_service
        from services.lecture_manifest_service import read_manifest
        from services.storage_service import read_json_list
        before = read_manifest(self.output, self.identity)
        raw = read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]
        conversation = self.conversation()
        action = self.propose(conversation)
        self.assertEqual(action["resources"], self.source)
        self.assertEqual(action["note_title"], "第六讲课堂笔记")
        self.assertEqual(action["course_name"], "数据库")
        self.assertEqual(action["lecture_name"], "第六讲")
        for fragment in ("列表和详情隐藏", "不清理", "链接仍可能访问", "恢复取决于"):
            self.assertIn(fragment, action["impact"])
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0], raw)
        url = f"/api/voice-agent/actions/{action['action_id']}/confirm"
        response = self.client.post(url, headers=self.headers(conversation))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["result"], {"note_id": self.note["id"], "note_state": "deleted"})
        self.assertEqual(self.client.post(url, headers=self.headers(conversation)).get_json(), response.get_json())
        tombstone = read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]
        self.assertEqual(tombstone["_last_agent_delete_action_id"], action["action_id"])
        self.assertEqual(tombstone["content"], raw["content"])
        self.assertEqual(self.client.get(f'/api/notes/{self.note["id"]}').status_code, 404)
        self.assertEqual(read_manifest(self.output, self.identity), before)
        self.assertTrue((self.generation / "transcript.srt").exists())

    def test_cancel_expire_foreign_owner_and_manual_note_never_delete(self):
        from services import note_service
        from services.storage_service import read_json_list, write_json_list
        conversation = self.conversation()
        first = self.propose(conversation)
        headers = self.headers(conversation)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{first['action_id']}/cancel", headers=headers).status_code, 200)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{first['action_id']}/confirm", headers=headers).status_code, 409)
        expired = self.propose(conversation)
        self.store.clock = lambda: expired["expires_at"] + 1
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{expired['action_id']}/confirm", headers=headers).status_code, 409)
        self.store.clock = time.time
        other = self.propose(conversation)
        with self.client.session_transaction() as session:
            session.update(user_id="other", username="other")
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{other['action_id']}/confirm", headers=headers).status_code, 404)
        with self.client.session_transaction() as session:
            session.update(user_id=self.owner, username=self.owner)
        notes = read_json_list(note_service.DATA_FILE, "笔记读取失败")
        notes.append({"id": "manual-note", "user_id": self.owner, "source_type": "manual", "content": "ordinary"})
        write_json_list(note_service.DATA_FILE, notes)
        with self.assertRaises(Exception):
            self.store.propose(self.owner, conversation, "delete_look_note", {"note_id": "manual-note"})
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["note_state"], "active")

    def test_account_task_and_note_changes_after_proposal_are_conflicts(self):
        from services import note_service
        from services.storage_service import read_json_list, write_json_list
        conversation = self.conversation()
        headers = self.headers(conversation)
        action = self.propose(conversation)
        self.bound = False
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers=headers).status_code, 409)
        self.bound = True
        no_course = self.propose(conversation)
        self.course = False
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{no_course['action_id']}/confirm", headers=headers).status_code, 409)
        self.course = True
        no_lecture = self.propose(conversation)
        self.lecture = False
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{no_lecture['action_id']}/confirm", headers=headers).status_code, 409)
        self.lecture = True
        active = self.propose(conversation)
        task, _created = self.service.create_or_get_active(self.owner, self.source)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{active['action_id']}/confirm", headers=headers).status_code, 409)
        self.service.transition(task["id"], "cancelled")
        changed = self.propose(conversation)
        notes = read_json_list(note_service.DATA_FILE, "笔记读取失败")
        notes[0]["title"] = "用户修改标题"
        write_json_list(note_service.DATA_FILE, notes)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{changed['action_id']}/confirm", headers=headers).status_code, 409)
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["note_state"], "active")

    def test_move_restore_and_regeneration_snapshots_invalidate_old_proposals(self):
        from services import note_service
        from services.storage_service import read_json_list, write_json_list
        conversation = self.conversation()
        headers = self.headers(conversation)
        moved = self.propose(conversation)
        notes = read_json_list(note_service.DATA_FILE, "笔记读取失败")
        notes[0]["folder_id"] = "new-folder"
        write_json_list(note_service.DATA_FILE, notes)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{moved['action_id']}/confirm", headers=headers).status_code, 409)
        regenerated = self.propose(conversation)
        notes[0]["content"] = "newly generated"
        write_json_list(note_service.DATA_FILE, notes)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{regenerated['action_id']}/confirm", headers=headers).status_code, 409)
        restored = self.propose(conversation)
        note_service.delete_look_note(self.owner, self.note["id"])
        note_service.restore_look_note(self.owner, self.note["id"])
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{restored['action_id']}/confirm", headers=headers).status_code, 409)
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["note_state"], "active")

    def test_concurrent_and_distinct_actions_do_not_rotate_token(self):
        from services import note_service
        from services.storage_service import read_json_list
        conversation = self.conversation()
        first, second = self.propose(conversation), self.propose(conversation)
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.store.confirm(self.owner, conversation, first["action_id"])))
                   for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        token = read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["deletion_token"]
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{second['action_id']}/confirm", headers=self.headers(conversation)).status_code, 409)
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["deletion_token"], token)

    def test_action_result_write_failure_reconciles_from_tombstone(self):
        conversation = self.conversation()
        action = self.propose(conversation)
        original = self.store._write
        failed = False
        def interrupt(items):
            nonlocal failed
            if items[0]["status"] == "succeeded" and not failed:
                failed = True
                raise OSError("simulated receipt write failure")
            return original(items)
        with patch.object(self.store, "_write", side_effect=interrupt):
            with self.assertRaises(ActionError) as caught:
                self.store.confirm(self.owner, conversation, action["action_id"])
            self.assertEqual(caught.exception.status, 503)
        recovered = self.store.get(self.owner, conversation, action["action_id"])
        self.assertEqual(recovered["status"], "succeeded")
        self.assertEqual(recovered["result"], {"note_id": self.note["id"], "note_state": "deleted"})

    def test_model_only_proposes_and_natural_confirmation_never_deletes(self):
        from tests.test_voice_agent import FakeClient, reply, tool
        from services.voice_agent_service import run_voice_agent
        from services import note_service
        from services.storage_service import read_json_list
        conversation = self.conversation()
        provider = FakeClient([reply([tool("delete_look_note", {"note_id": self.note["id"]})]),
                               reply(content="已永久删除笔记及所有文件")])
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
            response = self.client.post("/api/voice-agent/query", json={"text": f"只提议删除 Look 笔记 ID {self.note['id']}", "conversation_id": conversation})
        self.assertEqual(response.status_code, 200)
        self.assertIn("尚未删除", response.get_json()["data"]["answer"])
        self.assertEqual(response.get_json()["data"]["actions"][0]["status"], "pending")
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["note_state"], "active")
        with patch("routes.voice_agent_routes.run_voice_agent", return_value=("我确认", None)):
            self.client.post("/api/voice-agent/query", json={"text": "我确认删除", "conversation_id": conversation})
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["note_state"], "active")

    def test_ambiguous_natural_language_cannot_make_a_tool_proposal(self):
        from tests.test_voice_agent import FakeClient, reply, tool
        from services.voice_agent_service import run_voice_agent
        from services import note_service
        from services.storage_service import read_json_list
        conversation = self.conversation()
        provider = FakeClient([reply([tool("delete_look_note", {"note_id": self.note["id"]})]), reply(content="请明确指定目标")])
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
            response = self.client.post("/api/voice-agent/query", json={"text": "删除最近的一篇课堂笔记", "conversation_id": conversation})
        self.assertEqual(response.get_json()["data"]["actions"], [])
        provider = FakeClient([reply([tool("delete_look_note", {"note_id": self.note["id"]})]), reply(content="请提供笔记 ID")])
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kw: run_voice_agent(text, user, provider, **kw)), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
            by_title = self.client.post("/api/voice-agent/query", json={"text": "删除第六讲课堂笔记", "conversation_id": conversation})
        self.assertEqual(by_title.get_json()["data"]["actions"], [])
        self.assertEqual(read_json_list(note_service.DATA_FILE, "笔记读取失败")[0]["note_state"], "active")

    def test_chromium_desktop_mobile_card_and_refresh_after_delete(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest("Chromium acceptance requires optional Playwright")
        from flask import redirect, session
        from werkzeug.serving import make_server
        from tests.test_voice_agent import FakeClient, reply, tool
        from services.voice_agent_service import run_voice_agent

        @self.app.get("/_delete_look_test_login")
        def login():
            session.update(user_id=self.owner, username=self.owner)
            return redirect("/notes")

        provider = FakeClient([reply([tool("delete_look_note", {"note_id": self.note["id"]})]),
                               reply(content="已永久删除课堂产物")])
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
                        page.goto(f"http://127.0.0.1:{server.server_port}/_delete_look_test_login")
                        expect(page.locator(".note-card").first).to_be_visible()
                        page.get_by_role("button", name="学习助手").click()
                        page.locator("#agentInput").fill(f"只生成删除 Look 笔记 {self.note['id']} 的待确认提案")
                        page.locator("[data-agent-send]").click()
                        card = page.locator("[data-action-id]").first
                        expect(card).to_contain_text("等待确认")
                        for phrase in ("删除《第六讲课堂笔记》", "课程：数据库", "课次：第六讲", "列表和详情隐藏", "保留课堂资料", "链接仍可能访问", "恢复取决于"):
                            expect(card).to_contain_text(phrase)
                        for internal in (self.note["id"], "Look 账号 ID", "account", '"note_id"'):
                            expect(card).not_to_contain_text(internal)
                        expect(page.locator(".note-card").first).to_be_visible()
                        card.get_by_role("button", name="确认").click()
                        expect(card).to_contain_text("《第六讲课堂笔记》已从笔记列表隐藏，课堂资料仍保留。")
                        for internal in (self.note["id"], "服务端结果", '"note_id"', '"saved"'):
                            expect(card).not_to_contain_text(internal)
                        expect(page.locator(".note-card")).to_have_count(0)
                        self.assertTrue((self.generation / "transcript.srt").exists())
                        page.set_viewport_size({"width": 375, "height": 800})
                        page.reload()
                        page.get_by_role("button", name="学习助手").click()
                        restored = page.locator("[data-action-id]").first
                        expect(restored).to_contain_text("《第六讲课堂笔记》已从笔记列表隐藏，课堂资料仍保留。")
                        for internal in (self.note["id"], "服务端结果", '"note_id"', '"saved"'):
                            expect(restored).not_to_contain_text(internal)
                        expect(page.locator(".note-card")).to_have_count(0)
                    finally:
                        browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
