"""Save-intent regressions through real routes/jobs with ASR and LLM doubles."""

import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from routes.voice_agent_routes import voice_agent_bp
from services import agent_audio_service as audio
from services import note_service as notes
from services.agent_action_service import ActionStore, SaveNoteResultAction
from services.agent_conversation_service import conversation_store
from services.agent_rate_limiter import AgentRateLimiter
from tests import test_agent_audio as audio_fixture
from utils.config import AUDIO_OUTPUT_FOLDER


class AgentAudioSaveIntentTests(unittest.TestCase):
    # Reuse the established isolated files/session/audio fixture without inheriting
    # its test methods and running the entire audio suite a second time.
    setUp_audio = audio_fixture.AgentAudioTests.setUp
    uploaded = audio_fixture.AgentAudioTests.uploaded
    wait = audio_fixture.AgentAudioTests.wait

    def setUp(self):
        self.setUp_audio()
        self.app.register_blueprint(voice_agent_bp)
        self.client = self.app.test_client()
        with self.client.session_transaction() as value:
            value.update(user_id="audio-owner", username="audio-owner")
        self.actions = ActionStore(Path(self.directory.name) / "actions.json", {
            "save_note_result": SaveNoteResultAction(),
        })
        self.addCleanup(self.actions.close)
        for target in ("routes.voice_agent_routes.action_store", "services.agent_action_service.action_store"):
            item = patch(target, self.actions)
            item.start()
            self.addCleanup(item.stop)
        limiter = patch("routes.voice_agent_routes.rate_limiter", AgentRateLimiter())
        limiter.start()
        self.addCleanup(limiter.stop)
        service = patch("services.voice_agent_service.get_llm_service", return_value=SimpleNamespace(
            base_url="http://mock", api_key="mock", model="mock"))
        service.start()
        self.addCleanup(service.stop)

    @staticmethod
    def call(name, arguments):
        return {"content": "", "tool_calls": [{"id": name, "name": name, "arguments": arguments}]}

    def page(self, reference=None, *, ready=True):
        return {"page_type": "local_audio", "audio": {
            "reference": reference or self.reference, "ready": ready,
        }}

    def staged_audio(self):
        reference = f"users/audio-owner/{uuid.uuid4().hex}/audio.wav"
        path = AUDIO_OUTPUT_FOLDER / reference
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"isolated mocked Stage2 audio")
        return reference

    def query(self, text, *, page_context=None, context=None, responses=None):
        # Reproduce the reported model mistake. A short, unambiguous save must
        # still reach the server's shared audio save capability.
        responses = iter(responses or [
            self.call("get_assistant_help", {"topic": "clarify_note"}),
            {"content": "你想查询哪篇笔记？", "tool_calls": []},
        ])
        payload = {"text": text, "conversation_id": self.conversation}
        if page_context is not None:
            payload["page_context"] = page_context
        if context:
            payload["note_context"] = context
        with patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools",
                   side_effect=lambda *_args, **_kwargs: next(responses)):
            response = self.client.post("/api/voice-agent/query", json=payload)
        self.assertEqual(response.status_code, 200, response.get_json())
        result = response.get_json()
        self.assertTrue(result["success"], result)
        return result["data"]

    def test_short_save_commands_create_ordinary_note_despite_wrong_model_clarification(self):
        for instruction in ("保存", "保存笔记", "存一下", "保存音频", "保存这个", "帮我保存成笔记", "把刚上传的音频保存下来"):
            with self.subTest(instruction=instruction):
                reference = self.staged_audio()
                before = len(notes.read_notes())
                with patch.object(audio, "transcribe_existing_audio", return_value={
                    **self.transcription, "audio_filename": reference,
                }), \
                        patch("services.one_click_note_service.safe_metadata", return_value=(
                            {"title": "线性代数课堂", "tags": ["矩阵", "课程"]}, None)):
                    page_context = self.page(reference)
                    page_context['audio']['original_filename'] = 'test.m4a'
                    result = self.query(instruction, page_context=page_context)
                    self.wait()
                self.assertNotIn("你想查询哪篇笔记", result["answer"])
                self.assertEqual(len(result["audio_tasks"]), 1)
                completed = self.store.get("audio-owner", self.conversation, result["audio_tasks"][0]["task_id"])
                self.assertEqual(completed["status"], "completed")
                self.assertEqual(self.store.task_record('audio-owner', completed['task_id'])['original_filename'], 'test.m4a')
                saved = notes.read_notes()
                self.assertEqual(len(saved), before + 1)
                note = next(note for note in saved if note["id"] == completed["note_id"])
                self.assertEqual(note["content"], "课堂转写正文")
                self.assertEqual(note["title"], "线性代数课堂")
                self.assertEqual(note["tags"], ["矩阵", "课程"])
                self.assertEqual(note["source_type"], "manual")
                self.assertEqual(note["folder_id"], "")
                self.assertEqual(note["audio_filename"], reference)
                opened = self.client.get(completed["navigation"]["url"])
                self.assertEqual(opened.status_code, 302)
                self.assertEqual(opened.location, f"/notes/{note['id']}")
        self.upload.assert_not_called()

    def test_audio_feedback_uses_real_status_in_both_execution_paths(self):
        page = self.page()
        page['audio']['original_filename'] = 'test.m4a'
        for text in ('帮我保存笔记', '请处理并保存这个音频'):
            for state, note_id, expected in (
                ('queued', None, '已获取到音频文件「test.m4a」，即将开始转写，完成后将自动生成并保存为普通笔记。'),
                ('transcribing', None, '正在处理音频「test.m4a」，完成后将自动保存为普通笔记。'),
                ('saving', None, '正在处理音频「test.m4a」，完成后将自动保存为普通笔记。'),
                ('completed', 'saved-note', '笔记已成功保存！'),
                ('failed', None, '转写服务请求超时'),
            ):
                with self.subTest(text=text, state=state), patch.object(audio, 'start_audio', return_value={
                    'audio_id': 'audio', 'task_id': 'task', 'status': state, 'note_id': note_id,
                    'original_filename': 'test.m4a', 'error': '转写服务请求超时' if state == 'failed' else None,
                }):
                    result = self.query(text, page_context=page, responses=[
                        self.call('audio_note', {'operation': 'start'}), {'content': '已完成', 'tool_calls': []},
                    ])
                    self.assertEqual(result['answer'], expected)
                    self.assertEqual(conversation_store.visible_messages('audio-owner', self.conversation)[-1]['audio_task_id'], 'task')

    def test_refresh_and_repeated_page_save_share_one_task_and_note(self):
        with patch.object(audio, "transcribe_existing_audio", return_value=self.transcription) as asr, \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "课堂", "tags": []}, None)):
            first = self.query("保存", page_context=self.page())
            self.wait()
            self.store.dismiss("audio-owner", first["audio_tasks"][0]["task_id"])
            # A new browser client reuses the server conversation and Stage2
            # reference after a refresh; it has no in-memory audio_id to send.
            self.client = self.app.test_client()
            with self.client.session_transaction() as value:
                value.update(user_id="audio-owner", username="audio-owner")
            second = self.query("保存这个", page_context=self.page())
            self.wait()
        task_ids = [first["audio_tasks"][0]["task_id"], second["audio_tasks"][0]["task_id"]]
        self.assertEqual(len(set(task_ids)), 1)
        self.assertEqual(second["links"][0]["href"], f"/api/voice-agent/resources/note/{notes.read_notes()[0]['id']}")
        self.assertEqual(asr.call_count, 1)
        self.assertEqual(len(notes.read_notes()), 1)
        self.upload.assert_not_called()

    def test_short_save_without_audio_requests_upload_instead_of_note_query(self):
        with patch.object(audio, "transcribe_existing_audio") as asr:
            result = self.query("保存", page_context={"page_type": "local_audio", "audio": None})
        self.assertIn("上传", result["answer"])
        self.assertNotIn("你想查询哪篇笔记", result["answer"])
        self.assertEqual(result["audio_tasks"], [])
        self.assertEqual(notes.read_notes(), [])
        asr.assert_not_called()

    def test_missing_page_context_never_chooses_historical_audio(self):
        self.uploaded("test.m4a")
        with patch.object(audio, "transcribe_existing_audio") as asr:
            result = self.query("保存")
        self.assertIn("本地音频上传页面", result["answer"])
        self.assertEqual(result["audio_tasks"], [])
        asr.assert_not_called()

    def test_existing_note_result_save_keeps_confirmation_instead_of_starting_audio(self):
        note, error = notes.create_note({"title": "现有笔记", "content": "原始正文"})
        self.assertIsNone(error)
        from services.agent_note_service import _fingerprint
        result_id = conversation_store.put_note_result("audio-owner", self.conversation, {
            "note_id": note["id"], "operation": "summarize", "text": "已生成摘要", "data": {},
            "source_text": note["content"], "selection": None, "note_hash": _fingerprint(note),
        })
        with patch.object(audio, "transcribe_existing_audio") as asr:
            result = self.query("保存刚才的结果", page_context=self.page(), context={"note_id": note["id"]}, responses=[
                self.call("save_note_result", {"result_id": result_id, "mode": "append"}),
                {"content": "保存完成", "tool_calls": []},
            ])
        self.assertEqual(result["audio_tasks"], [])
        self.assertEqual(len(result["actions"]), 1)
        self.assertEqual(result["actions"][0]["type"], "save_note_result")
        self.assertIn("尚未修改", result["answer"])
        self.assertEqual(notes.read_notes()[0]["content"], "原始正文")
        asr.assert_not_called()

    def test_negated_or_quoted_save_is_not_permission_to_start_audio(self):
        for text in ("不要保存", "先别保存笔记", "解释一下‘保存’是什么意思", "我刚才说的是“保存”，不是现在执行", "保存当前编辑内容"):
            with self.subTest(text=text), patch.object(audio, "transcribe_existing_audio") as asr:
                result = self.query(text, page_context=self.page())
                self.assertEqual(result["audio_tasks"], [])
                self.assertTrue(all(item["status"] == "uploaded" for item in self.store.list("audio-owner", self.conversation)))
                self.assertEqual(notes.read_notes(), [])
                asr.assert_not_called()

    def test_unready_page_audio_waits_without_starting_asr(self):
        with patch.object(audio, "transcribe_existing_audio") as asr:
            result = self.query("保存", page_context=self.page(ready=False))
        self.assertRegex(result["answer"], "处理中|上传中|转写中|等待|稍后")
        self.assertEqual(result["audio_tasks"], [])
        self.assertEqual(notes.read_notes(), [])
        asr.assert_not_called()

    def test_empty_page_audio_does_not_reuse_a_stale_conversation_upload(self):
        self.uploaded()
        with patch.object(audio, "transcribe_existing_audio") as asr:
            result = self.query("保存这个", page_context={"page_type": "local_audio", "audio": None})
        self.assertIn("上传", result["answer"])
        self.assertEqual(result["audio_tasks"], [])
        self.assertEqual(notes.read_notes(), [])
        asr.assert_not_called()

    def test_new_stage2_reference_creates_another_note_without_deleting_old_jobs(self):
        old = self.uploaded("old-test.m4a")
        reference = self.staged_audio()
        with patch.object(audio, "transcribe_existing_audio", side_effect=lambda value, **_kwargs: {
            **self.transcription, "audio_filename": value,
        }) as asr, patch("services.one_click_note_service.safe_metadata", return_value=({"title": "课堂", "tags": []}, None)):
            first = self.query("保存", page_context=self.page())
            self.wait()
            second = self.query("保存", page_context=self.page(reference))
            self.wait()
        self.assertNotEqual(first["audio_tasks"][0]["task_id"], second["audio_tasks"][0]["task_id"])
        self.assertEqual(asr.call_count, 2)
        self.assertEqual(len(notes.read_notes()), 2)
        jobs = self.store.list("audio-owner", self.conversation)
        self.assertTrue(any(item["audio_id"] == old["audio_id"] for item in jobs))

    def test_page_audio_rejects_foreign_missing_and_traversal_references(self):
        foreign = AUDIO_OUTPUT_FOLDER / "users/other-user/page-context/audio.wav"
        foreign.parent.mkdir(parents=True, exist_ok=True)
        foreign.write_bytes(b"another user's mocked Stage2 audio")
        for reference in ("users/other-user/page-context/audio.wav", "users/audio-owner/missing/audio.wav",
                          "users/audio-owner/../../other-user/page-context/audio.wav", "../audio.wav"):
            with self.subTest(reference=reference), patch.object(audio, "transcribe_existing_audio") as asr, \
                    patch("services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools") as provider:
                response = self.client.post("/api/voice-agent/query", json={
                    "text": "保存", "conversation_id": self.conversation, "page_context": self.page(reference),
                })
                self.assertIn(response.status_code, {400, 403, 404}, response.get_json())
                self.assertFalse(response.get_json()["success"])
                self.assertEqual(response.get_json()["data"]["code"], "PAGE_CONTEXT_INVALID")
                self.assertEqual(notes.read_notes(), [])
                asr.assert_not_called()
                provider.assert_not_called()

    def test_wrong_model_audio_tool_cannot_save_editing_content_or_quoted_instructions(self):
        for text in ("保存当前编辑内容", "“保存音频”是什么意思"):
            with self.subTest(text=text), patch.object(audio, "transcribe_existing_audio") as asr:
                result = self.query(text, page_context=self.page(), responses=[
                    self.call("audio_note", {"operation": "start", "audio_id": "invented"}),
                    {"content": "操作完成", "tool_calls": []},
                ])
                self.assertEqual(result["audio_tasks"], [])
                self.assertEqual(notes.read_notes(), [])
                asr.assert_not_called()


if __name__ == "__main__":
    unittest.main()
