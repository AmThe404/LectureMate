"""Chromium + actual Flask audio jobs/Note writes, mocked ASR/LLM only."""

import re
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import patch

from werkzeug.serving import make_server

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class AgentAudioBrowserTests(unittest.TestCase):
    def test_audio_choice_failed_retry_background_poll_and_safe_navigation(self):
        from app import create_app
        from services.agent_audio_service import AgentAudioStore
        from services.agent_conversation_service import ConversationStore
        from services.agent_rate_limiter import AgentRateLimiter
        from services.note_service import read_notes
        from services.storage_service import write_json_list
        from utils.config import AUDIO_OUTPUT_FOLDER, DATA_FILE

        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="audio-browser-isolated")
        client = app.test_client()
        with client.session_transaction() as value:
            value.update(user_id="audio-browser", username="audio-browser")
        original = {"id": "audio-browser-draft", "user_id": "audio-browser", "title": "原笔记", "content": "服务端原文", "source_type": "manual"}
        write_json_list(DATA_FILE, [original])
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = AgentAudioStore(Path(directory.name) / "audio-jobs.json")
        conversations = ConversationStore()
        release = threading.Event()
        asr_entered = threading.Event()
        asr_calls, uploaded_references = [], []

        def save_upload(audio, user_id=None):
            reference = f"users/{user_id}/{uuid.uuid4().hex}/audio.wav"
            target = AUDIO_OUTPUT_FOLDER / reference
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"isolated mock waveform")
            uploaded_references.append(reference)
            return {"audio_filename": reference}

        def transcribe(reference, user_id=None):
            asr_calls.append(reference)
            if len(asr_calls) == 1:
                raise RuntimeError("mock first ASR failure")
            asr_entered.set()
            if not release.wait(15):
                raise RuntimeError("test did not release ASR")
            return {"transcript": "隔离测试音频的转写正文", "audio_filename": reference, "artifacts": {}}

        connection = SimpleNamespace(provider="deepseek", base_url="https://api.deepseek.com", model="deepseek-chat", api_key="mock", temperature=0.2)
        patches = [
            patch("routes.voice_agent_routes.rate_limiter", AgentRateLimiter()),
            patch("routes.task_routes.get_processing_task_service", return_value=SimpleNamespace(
                list_owned=lambda _owner: [{"id": "old-look", "source_type": "look", "owner_user_id": "audio-browser",
                                           "status": "queued", "created_at": "2000-01-01 00:00:00",
                                           "display": {"course_name": "旧课程", "lecture_name": "旧课次"}}])),
            patch("services.agent_audio_service.audio_store", store),
            patch("services.agent_audio_service.conversation_store", conversations),
            patch("services.agent_conversation_service.conversation_store", conversations),
            patch("routes.voice_agent_routes.conversation_store", conversations),
            patch("routes.audio_routes.save_uploaded_audio", side_effect=save_upload),
            patch("services.agent_audio_service.transcribe_existing_audio", side_effect=transcribe),
            patch("services.agent_audio_service.get_llm_service", return_value=connection),
            patch("services.voice_agent_service.get_llm_service", return_value=connection),
            patch("services.one_click_note_service.safe_metadata", return_value=({"title": "音频测试笔记", "tags": ["测试"]}, None)),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

        def stop_workers():
            release.set()
            with store._lock:
                workers = list(store._workers.values())
            for worker in workers:
                worker.join(timeout=5)
        self.addCleanup(stop_workers)

        def model(_self, messages, _tools, **_kwargs):
            if messages[-1]["role"] == "user":
                return {"content": "", "tool_calls": [{"id": "audio-start", "name": "audio_note", "arguments": {"operation": "start"}}]}
            return {"content": "已根据服务端音频任务状态处理，请查看音频状态。", "tool_calls": []}
        model_patch = patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools", model)
        model_patch.start()
        self.addCleanup(model_patch.stop)
        # Chromium does not re-run a page.route handler for every hop of a
        # redirect chain. Use an actual loopback Flask server for navigation,
        # rather than fulfilling a redirect toward an unresolvable fake host.
        server = make_server("127.0.0.1", 0, app)
        base_url = f"http://localhost:{server.server_port}"
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        def stop_server():
            server.shutdown()
            server_thread.join(timeout=5)
            server.server_close()
        self.addCleanup(stop_server)
        errors, queries, status_requests, document_responses = [], [], [], []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                page.context.add_cookies([{"name": "session", "value": client.get_cookie("session").value, "url": base_url}])
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("response", lambda response: document_responses.append({"url": response.url, "status": response.status})
                        if response.request.is_navigation_request() else None)

                def serve(route):
                    request, url = route.request, urlsplit(route.request.url)
                    if url.hostname != "localhost":
                        route.abort()
                        return
                    if url.path == "/api/voice-agent/query":
                        queries.append(request.post_data_json)
                    if url.path == "/api/tasks" and request.method == "GET":
                        status_requests.append(url.path)
                    route.continue_()

                page.route("**/*", serve)
                page.goto(f"{base_url}/")
                expect(page.locator("[data-agent-audio-file], [data-agent-audio-save], [data-agent-audio-select]")).to_have_count(0)
                expect(page.locator("#transcriptText")).to_have_count(1)
                page.locator("[data-agent-open]").click()

                def ask(text):
                    page.locator("[data-agent-input]").fill(text)
                    page.locator("[data-agent-send]").click()
                    expect(page.locator("[data-agent-send]")).to_be_enabled()

                ask("保存")
                expect(page.locator("[data-agent-messages]")).to_contain_text("请先在本地音频上传页面上传音频")
                self.assertEqual(asr_calls, [])
                page.locator("#audioInput").set_input_files({"name": "test.m4a", "mimeType": "audio/mp4", "buffer": b"mock audio"})
                expect(page.locator("#uploadMessage")).to_contain_text("音频已上传")
                ask("保存")
                self.assertEqual(queries[-1]["page_context"]["audio"]["reference"], uploaded_references[0])
                expect(page.locator("[data-agent-messages]")).to_contain_text("转写失败", timeout=7000)
                expect(page.locator("[data-audio-task-id]")).to_have_count(1)
                page.evaluate("window.TaskCenter.refresh()")
                page.evaluate("window.TaskCenter.refresh()")
                expect(page.locator("[data-audio-task-id]")).to_have_count(1)
                expect(page.locator("[data-agent-messages]")).not_to_contain_text("笔记已成功保存！")
                page.locator("[data-agent-close]").click()
                page.locator(".task-center-toggle").click()
                expect(page.locator("[data-task-list] strong").first).to_have_text("test.m4a")
                expect(page.locator("[data-task-list] strong").nth(1)).to_have_text("旧课程 · 旧课次")
                page.locator("[data-task-retry]").click()
                self.assertTrue(asr_entered.wait(3))
                page.locator("[data-agent-open]").click()
                expect(page.locator("[data-agent-send]")).to_be_enabled()
                expect(page.locator("#audioInput")).to_be_enabled()
                ask("保存这个音频")
                expect(page.locator("[data-audio-task-id]")).to_have_count(1)
                expect(page.locator("[data-audio-task-id]")).to_contain_text("正在处理音频「test.m4a」")
                expect(page.locator("[data-agent-messages]")).not_to_contain_text("笔记已成功保存！")
                self.assertEqual(len(asr_calls), 2)
                release.set()
                stop_workers()
                expect(page.locator("[data-audio-task-id]")).to_contain_text("笔记已成功保存！", timeout=7000)
                page.evaluate("window.TaskCenter.refresh()")
                page.evaluate("window.TaskCenter.refresh()")
                expect(page.locator("[data-audio-task-id]")).to_have_count(1)
                expect(page.locator("[data-agent-messages]")).not_to_contain_text("即将开始转写")
                with app.test_request_context():
                    saved = read_notes()
                self.assertEqual(len(saved), 2)
                created = next(note for note in saved if note["id"] != original["id"])
                self.assertEqual(created["folder_id"], "")
                self.assertEqual(created["source_type"], "manual")
                self.assertEqual(created["content"], "隔离测试音频的转写正文")
                self.assertEqual(created["audio_filename"], uploaded_references[0])
                page.locator("[data-agent-close]").click()
                page.locator(".task-center-toggle").click()
                expect(page.locator("[data-task-list] strong").first).to_have_text("音频测试笔记")

                # Reload restores the original page's real reference, without another upload.
                page.reload()
                expect(page.locator("[data-task-list] strong").first).to_have_text("音频测试笔记")
                page.locator("[data-agent-open]").click()
                ask("保存")
                self.assertEqual(len(uploaded_references), 1)
                expect(page.locator("[data-audio-task-id]")).to_have_count(1)
                expect(page.locator("[data-audio-task-id]")).to_contain_text("笔记已成功保存！")
                self.assertEqual(len(asr_calls), 2)
                self.assertEqual(queries[-1]["page_context"]["audio"]["reference"], uploaded_references[0])

                page.locator("#audioInput").set_input_files({"name": "new.m4a", "mimeType": "audio/mp4", "buffer": b"mock audio"})
                expect(page.locator("#uploadMessage")).to_contain_text("音频已上传")
                ask("把刚上传的音频保存下来")
                stop_workers()
                self.assertEqual(queries[-1]["page_context"]["audio"]["reference"], uploaded_references[1])
                with app.test_request_context():
                    saved = read_notes()
                self.assertEqual(len(saved), 3)
                created = next(note for note in saved if note.get("audio_filename") == uploaded_references[1])
                expect(page.locator(f"[data-agent-messages] a[href='/api/voice-agent/resources/note/{created['id']}']")).to_have_count(1, timeout=7000)
                self.assertEqual(created["title"], "音频测试笔记")
                self.assertEqual(created["tags"], ["测试"])
                self.assertEqual(next(note for note in saved if note["id"] == original["id"])["content"], original["content"])
                page.locator(f"[data-agent-messages] a[href='/api/voice-agent/resources/note/{created['id']}']").click()
                expect(page).to_have_url(f"{base_url}/notes/{created['id']}")
                expect(page.locator("#manualNoteContent")).to_contain_text(created["content"])
                page.locator("[data-agent-open]").click()
                ask("保存音频")
                expect(page.locator("[data-agent-messages]")).to_contain_text("请先进入本地音频上传页面")
                self.assertEqual(len(asr_calls), 3)
                page.goto(f"{base_url}/notes")
                expect(page.locator("#notesList .note-card")).to_have_count(3)
                with page.expect_response(lambda response: "/api/notes" in response.url and response.request.method == "GET"):
                    page.locator("#manualNotesButton").click()
                page.locator(f"#notesList a[href='/notes/{created['id']}']").click()
                expect(page).to_have_url(f"{base_url}/notes/{created['id']}")
                expect(page.locator("#manualNoteContent")).to_contain_text(created["content"])
                # A stale page reference is an object error, not an expired chat.
                (AUDIO_OUTPUT_FOLDER / uploaded_references[-1]).unlink()
                page.goto(f"{base_url}/")
                page.locator("[data-agent-open]").click()
                ask("保存")
                expect(page.locator("[data-event-id]").last).to_contain_text("当前音频信息已失效")
                previous_conversation = queries[-1]["conversation_id"]
                ask("保存这个")
                self.assertEqual(queries[-1]["conversation_id"], previous_conversation)
                self.assertFalse(errors, errors)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
