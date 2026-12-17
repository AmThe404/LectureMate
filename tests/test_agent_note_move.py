import unittest
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from services.agent_action_service import ActionError

from services.folder_service import read_folders, write_folders
from services.note_service import read_notes
from utils.config import DATA_FILE
from services.storage_service import read_json_list, write_json_list


class MoveNoteServiceTests(unittest.TestCase):
    def setUp(self):
        from app import create_app
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="move-note-test")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        self.context = self.app.test_request_context()
        self.context.push()
        from flask import session
        session.update(user_id="alice", username="alice")
        self.addCleanup(self.context.pop)
        self.before = {"id": "note-one", "user_id": "alice", "title": "课堂整理", "content": "原内容",
                       "tags": ["课程"], "folder_id": "folder-one", "source_type": "manual", "created_at": "2026-01-01"}
        write_json_list(DATA_FILE, [self.before])
        write_folders([{"id": "folder-one", "name": "原文件夹", "user_id": "alice"},
                       {"id": "folder-two", "name": "目标文件夹", "user_id": "alice"},
                       {"id": "foreign", "name": "其他用户", "user_id": "bob"}])

    def test_move_only_changes_folder_timestamp_and_receipt(self):
        from services.note_service import move_note_to_folder, note_move_snapshot
        snapshot = note_move_snapshot("alice", "note-one", "folder-two")
        self.assertEqual(snapshot["from_name"], "原文件夹")
        result = move_note_to_folder("alice", "note-one", "folder-two", snapshot, "a" * 32)
        self.assertEqual(result["folder_id"], "folder-two")
        after = read_json_list(DATA_FILE, "笔记读取失败")[0]
        self.assertEqual({key: value for key, value in after.items() if key not in {"folder_id", "updated_at", "_last_agent_move_action_id"}},
                         {key: value for key, value in self.before.items() if key != "folder_id"})
        self.assertEqual(after["_last_agent_move_action_id"], "a" * 32)
        self.assertEqual(read_notes()[0]["folder_id"], "folder-two")

    def test_stale_note_folder_duplicate_and_foreign_resources_refused(self):
        from services.note_service import NoteMoveError, move_note_to_folder, note_move_snapshot
        snapshot = note_move_snapshot("alice", "note-one", "folder-two")
        modified = read_json_list(DATA_FILE, "笔记读取失败")
        modified[0]["content"] = "同时编辑"
        write_json_list(DATA_FILE, modified)
        with self.assertRaises(NoteMoveError):
            move_note_to_folder("alice", "note-one", "folder-two", snapshot, "b" * 32)
        modified[0]["content"] = "原内容"
        write_json_list(DATA_FILE, modified)
        folders = read_folders()
        folders[1]["name"] = "已重命名"
        write_folders(folders)
        with self.assertRaises(NoteMoveError):
            move_note_to_folder("alice", "note-one", "folder-two", snapshot, "b" * 32)
        with self.assertRaises(NoteMoveError):
            note_move_snapshot("alice", "note-one", "foreign")
        with self.assertRaises(NoteMoveError):
            note_move_snapshot("bob", "note-one", "folder-two")
        with self.assertRaises(NoteMoveError):
            note_move_snapshot("alice", "note-one", "folder-one")

    def test_concurrent_edit_and_move_preserve_both_or_report_conflict(self):
        from flask import session
        from services.note_service import NoteMoveError, _note_mutation_lock, move_note_to_folder, note_move_snapshot, write_notes
        expected = note_move_snapshot("alice", "note-one", "folder-two")
        gate = threading.Barrier(3)
        outcomes = []
        def edit():
            with self.app.test_request_context():
                session.update(user_id="alice", username="alice")
                gate.wait()
                with _note_mutation_lock:
                    notes = read_notes()
                    notes[0]["content"] = "并发编辑"
                    write_notes(notes)
                outcomes.append("edit")
        def move():
            with self.app.test_request_context():
                session.update(user_id="alice", username="alice")
                gate.wait()
                try:
                    move_note_to_folder("alice", "note-one", "folder-two", expected, "c" * 32)
                    outcomes.append("moved")
                except NoteMoveError:
                    outcomes.append("conflict")
        threads = [threading.Thread(target=edit), threading.Thread(target=move)]
        for thread in threads:
            thread.start()
        gate.wait()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(len(outcomes), 2)
        note = read_json_list(DATA_FILE, "读取失败")[0]
        self.assertEqual(note["content"], "并发编辑")
        self.assertEqual(note["folder_id"], "folder-two" if "moved" in outcomes else "folder-one")

    def test_stale_non_folder_writer_cannot_undo_completed_move(self):
        from services.note_service import move_note_to_folder, note_move_snapshot, write_notes
        stale_notes = read_notes()
        snapshot = note_move_snapshot("alice", "note-one", "folder-two")
        move_note_to_folder("alice", "note-one", "folder-two", snapshot, "d" * 32)
        stale_notes[0]["tags"] = ["stale"]
        write_notes(stale_notes)
        note = read_json_list(DATA_FILE, "读取失败")[0]
        self.assertEqual(note["folder_id"], "folder-two")
        self.assertEqual(note["_last_agent_move_action_id"], "d" * 32)


class MoveNoteRouteTests(unittest.TestCase):
    def setUp(self):
        MoveNoteServiceTests.setUp(self)
        from services.agent_action_service import ActionStore, MoveNoteAction
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = ActionStore(Path(self.temp.name) / "actions.json", {"move_note_to_folder": MoveNoteAction()})
        self.addCleanup(self.store.close)
        self.action_patches = [patch("routes.voice_agent_routes.action_store", self.store),
                               patch("services.agent_action_service.action_store", self.store)]
        for item in self.action_patches:
            item.start()
            self.addCleanup(item.stop)

    def conversation(self):
        return self.client.post("/api/voice-agent/conversations").get_json()["data"]["conversation_id"]

    def proposal(self, conversation_id):
        return self.store.propose("alice", conversation_id, "move_note_to_folder",
                                  {"note_id": "note-one", "folder_id": "folder-two"})

    def headers(self, conversation_id):
        response = self.client.get(f"/api/voice-agent/conversations/{conversation_id}").get_json()["data"]
        return {"X-Agent-Conversation-ID": conversation_id, "X-Agent-CSRF": response["action_csrf"]}

    def test_confirm_real_move_replay_and_folder_listing(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        endpoint = f"/api/voice-agent/actions/{action['action_id']}/confirm"
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")
        headers = self.headers(conversation)
        result = self.client.post(endpoint, headers=headers)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json()["data"]["result"]["folder_name"], "目标文件夹")
        updated = read_json_list(DATA_FILE, "读取失败")[0]
        self.assertEqual(updated["folder_id"], "folder-two")
        self.assertEqual(self.client.post(endpoint, headers=headers).get_json(), result.get_json())
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0], updated)
        listed = self.client.get("/api/notes?folder_id=folder-two").get_json()["data"]
        self.assertTrue(any(note["id"] == "note-one" and note["folder_id"] == "folder-two" for note in listed))

    def test_cancel_and_stale_note_folder_and_cross_conversation(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        headers = self.headers(conversation)
        url = f"/api/voice-agent/actions/{action['action_id']}"
        foreign_conversation = self.conversation()
        foreign_headers = self.headers(foreign_conversation)
        self.assertEqual(self.client.post(url + "/confirm", headers=foreign_headers).status_code, 404)
        self.assertEqual(self.client.post(url + "/cancel", headers=headers).status_code, 200)
        self.assertEqual(self.client.post(url + "/confirm", headers=headers).status_code, 409)
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")
        stale = self.proposal(conversation)
        notes = read_json_list(DATA_FILE, "读取失败")
        notes[0]["tags"] = ["新标签"]
        write_json_list(DATA_FILE, notes)
        refused = self.client.post(f"/api/voice-agent/actions/{stale['action_id']}/confirm", headers=headers)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self.store.get("alice", conversation, stale["action_id"])["status"], "failed")
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")

    def test_other_user_cannot_confirm_real_move(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        headers = self.headers(conversation)
        with self.client.session_transaction() as session:
            session.update(user_id="bob", username="bob")
        response = self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers=headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")

    def test_deleted_note_and_folder_after_proposal_conflict(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        notes = read_json_list(DATA_FILE, "读取失败")
        notes[0]["note_state"] = "deleted"
        write_json_list(DATA_FILE, notes)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm",
                                          headers=self.headers(conversation)).status_code, 409)
        notes[0]["note_state"] = "active"
        write_json_list(DATA_FILE, notes)
        again = self.proposal(conversation)
        folders = [folder for folder in read_folders() if folder["id"] != "folder-two"]
        write_folders(folders)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{again['action_id']}/confirm",
                                          headers=self.headers(conversation)).status_code, 409)
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")

    def test_two_proposals_for_same_note_only_first_can_move(self):
        conversation = self.conversation()
        first, second = self.proposal(conversation), self.proposal(conversation)
        headers = self.headers(conversation)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{first['action_id']}/confirm", headers=headers).status_code, 200)
        self.assertEqual(self.client.post(f"/api/voice-agent/actions/{second['action_id']}/confirm", headers=headers).status_code, 409)
        note = read_json_list(DATA_FILE, "读取失败")[0]
        self.assertEqual(note["folder_id"], "folder-two")
        self.assertEqual(note["_last_agent_move_action_id"], first["action_id"])

    def test_failed_folder_delete_keeps_target_folder_available(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        self.store.confirm("alice", conversation, action["action_id"])
        with patch("routes.folder_routes.write_notes", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.client.delete("/api/folders/folder-two")
        self.assertTrue(any(folder["id"] == "folder-two" for folder in read_folders()))
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-two")

    def test_result_write_failure_reconciles_from_note_receipt(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        original = self.store._write
        failed = False
        def interrupted(items):
            nonlocal failed
            if items[0]["status"] == "succeeded" and not failed:
                failed = True
                raise OSError("simulated crash after note write")
            return original(items)
        with patch.object(self.store, "_write", side_effect=interrupted):
            with self.assertRaises(ActionError) as caught:
                self.store.confirm("alice", conversation, action["action_id"])
            self.assertEqual(caught.exception.status, 503)
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-two")
        restarted = self.store.get("alice", conversation, action["action_id"])
        self.assertEqual(restarted["status"], "succeeded")
        self.assertEqual(restarted["result"]["folder_id"], "folder-two")
        self.assertEqual(self.store.confirm("alice", conversation, action["action_id"]), restarted)

    def test_transient_receipt_read_failure_does_not_prevent_later_reconciliation(self):
        conversation = self.conversation()
        action = self.proposal(conversation)
        self.store.confirm("alice", conversation, action["action_id"])
        items = self.store._read()
        items[0]["status"], items[0]["result"] = "executing", None
        self.store._write(items)
        handler = self.store.handlers["move_note_to_folder"]
        with patch.object(handler, "reconcile", side_effect=OSError("temporary read failure")):
            self.assertEqual(self.store.get("alice", conversation, action["action_id"])["status"], "unknown")
        recovered = self.store.get("alice", conversation, action["action_id"])
        self.assertEqual(recovered["status"], "succeeded")
        self.assertEqual(recovered["result"]["folder_id"], "folder-two")

    def test_account_unbinding_after_proposal_blocks_confirmation(self):
        from services.tongji_account_service import AccountNotFoundError
        note = read_json_list(DATA_FILE, "读取失败")[0]
        note.update(source_type="look", source={"account_id": "look-one", "course_id": "course-one", "lecture_id": "lecture-one"})
        write_json_list(DATA_FILE, [note])
        bound = True
        def owned(_user, _account):
            if not bound:
                raise AccountNotFoundError()
            return {"id": "look-one"}
        with patch("services.tongji_account_service.get_tongji_account_service", return_value=SimpleNamespace(get_owned_account=owned, _lock=threading.RLock())):
            conversation = self.conversation()
            action = self.proposal(conversation)
            bound = False
            response = self.client.post(f"/api/voice-agent/actions/{action['action_id']}/confirm", headers=self.headers(conversation))
            self.assertEqual(response.status_code, 409)
            self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")

    def test_model_tool_only_proposes_and_natural_confirmation_does_not_move(self):
        from tests.test_voice_agent import FakeClient, reply, tool
        from services.voice_agent_service import run_voice_agent
        conversation = self.conversation()
        provider = FakeClient([reply([tool("get_assistant_help", {}, "help_call"),
                                      tool("move_note_to_folder", {"note_id": "note-one", "folder_id": "folder-two"})]),
                               reply(content="已移动成功")])
        def agent(text, user, **kwargs):
            return run_voice_agent(text, user, provider, **kwargs)
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=agent), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
            proposed = self.client.post("/api/voice-agent/query", json={"text": "你好，介绍一下功能，再移动这篇笔记", "conversation_id": conversation})
        self.assertEqual(proposed.status_code, 200)
        self.assertIn("尚未修改", proposed.get_json()["data"]["answer"])
        self.assertEqual(len(proposed.get_json()["data"]["actions"]), 1)
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")
        with patch("routes.voice_agent_routes.run_voice_agent", return_value=("我确认，已完成移动", None)):
            self.client.post("/api/voice-agent/query", json={"text": "我确认", "conversation_id": conversation})
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")

    def test_proposal_rejects_fuzzy_folder_and_foreign_user(self):
        from tests.test_voice_agent import FakeClient, reply, tool
        from services.voice_agent_service import run_voice_agent
        conversation = self.conversation()
        provider = FakeClient([reply([tool("move_note_to_folder", {"note_id": "note-one", "folder_id": "最近的文件夹"})]),
                               reply(content="移动完成")])
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kwargs: run_voice_agent(text, user, provider, **kwargs)), \
             patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
            response = self.client.post("/api/voice-agent/query", json={"text": "移动到最近的文件夹", "conversation_id": conversation})
        self.assertEqual(response.get_json()["data"]["actions"], [])
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")
        with self.client.session_transaction() as session:
            session.update(user_id="bob", username="bob")
        self.assertEqual(self.client.post("/api/voice-agent/query", json={"text": "移动", "conversation_id": conversation}).status_code, 404)

    def test_folder_discovery_is_owned_and_read_only(self):
        from services.voice_agent_service import _execute
        folders = _execute("list_folders", {}, "alice")
        self.assertEqual({item["id"] for item in folders["folders"]}, {"folder-one", "folder-two"})
        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")
        with self.assertRaises(Exception):
            _execute("list_folders", {}, "bob")

    def test_chromium_real_move_on_isolated_note(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest("Optional Chromium browser test requires Playwright")
        from flask import redirect, session
        from werkzeug.serving import make_server
        from tests.test_voice_agent import FakeClient, reply, tool
        from services.voice_agent_service import run_voice_agent

        @self.app.get("/_agent_move_test_login")
        def test_login():
            session.update(user_id="alice", username="alice")
            return redirect("/notes")

        provider = FakeClient([reply([tool("move_note_to_folder", {"note_id": "note-one", "folder_id": "folder-two"})]),
                               reply(content="移动完成")])
        def agent(text, user, **kwargs):
            return run_voice_agent(text, user, provider, **kwargs)
        server = make_server("127.0.0.1", 0, self.app, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch("routes.voice_agent_routes.run_voice_agent", side_effect=agent), \
                 patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(base_url="https://example.test", api_key="fake", model="fake")):
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        page = browser.new_page(viewport={"width": 1280, "height": 800})
                        page.goto(f"http://127.0.0.1:{server.server_port}/_agent_move_test_login")
                        expect(page.locator(".note-card").first).to_contain_text("文件夹：原文件夹")
                        page.get_by_role("button", name="学习助手").click()
                        page.locator("#agentInput").fill("移动 note-one 到 folder-two")
                        page.locator("[data-agent-send]").click()
                        card = page.locator("[data-action-id]").first
                        expect(card).to_contain_text("等待确认")
                        expect(card).to_contain_text("目标文件夹")
                        for internal in ("note-one", "folder-two", "目标：", "目标文件夹 ID", '"note_id"'):
                            expect(card).not_to_contain_text(internal)
                        self.assertEqual(read_json_list(DATA_FILE, "读取失败")[0]["folder_id"], "folder-one")
                        card.get_by_role("button", name="确认").click()
                        expect(card).to_contain_text("已将《课堂整理》移动到「目标文件夹」。")
                        for internal in ("服务端结果", "执行成功", "note-one", "folder-two", '"note_id"'):
                            expect(card).not_to_contain_text(internal)
                        expect(page.locator(".note-card").first).to_contain_text("文件夹：目标文件夹")
                        page.set_viewport_size({"width": 375, "height": 800})
                        page.reload()
                        page.get_by_role("button", name="学习助手").click()
                        restored = page.locator("[data-action-id]").first
                        expect(restored).to_contain_text("已将《课堂整理》移动到「目标文件夹」。")
                        for internal in ("服务端结果", "执行成功", "note-one", "folder-two", '"note_id"'):
                            expect(restored).not_to_contain_text(internal)
                        expect(page.locator(".note-card").first).to_contain_text("文件夹：目标文件夹")
                    finally:
                        browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
