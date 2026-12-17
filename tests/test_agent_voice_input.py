import io
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from services.agent_voice_input_service import AgentAudioError, transcribe_agent_audio


class AgentVoiceInputTests(unittest.TestCase):
    def _audio(self, content=b"webm-data", filename="recording.webm"):
        from werkzeug.datastructures import FileStorage
        return FileStorage(stream=io.BytesIO(content), filename=filename)

    def test_temp_audio_and_artifacts_removed_after_success(self):
        paths = []
        class FakeAudio:
            def __init__(self, output_dir):
                self.output_dir = output_dir
            def process_local_file(self, source, destination):
                self_outer.assertNotEqual(Path(source), Path(destination))
                paths.extend([Path(source), Path(destination)])
                with wave.open(str(destination), "wb") as output:
                    output.setnchannels(1); output.setsampwidth(2); output.setframerate(16000)
                    output.writeframes(b"\0" * 32000)
                return destination
        class FakeASR:
            def transcribe_local_file(self, wav_path, output_dir):
                artifact = Path(output_dir) / "transcript.txt"
                artifact.write_text("识别内容", encoding="utf-8")
                paths.append(artifact)
                return SimpleNamespace(text="识别内容")
        self_outer = self
        with patch("services.agent_voice_input_service.AudioService", FakeAudio), \
             patch("services.agent_voice_input_service.BcutTranscriptionService", return_value=FakeASR()):
            self.assertEqual(transcribe_agent_audio(self._audio()), "识别内容")
            self.assertEqual(transcribe_agent_audio(self._audio(filename="recording.wav")), "识别内容")
        self.assertTrue(all(not path.exists() for path in paths))

    def test_rejects_empty_oversize_and_invalid_extension(self):
        for audio in (self._audio(b""), self._audio(b"a" * (20 * 1024 * 1024 + 1)), self._audio(b"a", "unsafe.txt")):
            with self.subTest(filename=audio.filename):
                with self.assertRaises(AgentAudioError):
                    transcribe_agent_audio(audio)

    def test_five_minute_recording_under_twenty_mib_returns_long_draft(self):
        draft = "这是一段较长的课堂讨论。" * 200
        with patch("services.agent_voice_input_service.AudioService") as audio_service, \
             patch("services.agent_voice_input_service.BcutTranscriptionService") as asr:
            def normalize(source, destination):
                self.assertGreater(source.stat().st_size, 4 * 1024 * 1024)
                with wave.open(str(destination), "wb") as output:
                    output.setnchannels(1)
                    output.setsampwidth(2)
                    output.setframerate(16000)
                    output.writeframes(b"\0" * 32000 * 300)
                return destination

            audio_service.return_value.process_local_file.side_effect = normalize
            asr.return_value.transcribe_local_file.return_value = SimpleNamespace(text=draft)
            self.assertEqual(transcribe_agent_audio(self._audio(b"a" * (5 * 1024 * 1024))), draft)

    def test_transcription_failure_also_removes_temp_audio(self):
        paths = []
        class FakeAudio:
            def __init__(self, output_dir):
                pass
            def process_local_file(self, source, destination):
                paths.extend([Path(source), Path(destination)])
                with wave.open(str(destination), "wb") as output:
                    output.setnchannels(1); output.setsampwidth(2); output.setframerate(16000)
                    output.writeframes(b"\0" * 32000)
                return destination
        class FailingASR:
            def __init__(self, message):
                self.message = message
            def transcribe_local_file(self, wav_path, output_dir):
                from services.bcut_asr_service import BcutASRError
                paths.append(Path(output_dir) / "temp")
                paths[-1].mkdir()
                raise BcutASRError(self.message)
        for message in ("识别失败", "BcutASR 任务等待超时"):
            with patch("services.agent_voice_input_service.AudioService", FakeAudio), \
                 patch("services.agent_voice_input_service.BcutTranscriptionService", return_value=FailingASR(message)):
                with self.assertRaisesRegex(RuntimeError, message):
                    transcribe_agent_audio(self._audio())
        self.assertTrue(all(not path.exists() for path in paths))

    def test_authenticated_endpoint_returns_only_transcript(self):
        from app import create_app
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-voice-test")
        client = app.test_client()
        self.assertEqual(client.post("/api/voice-agent/transcribe", data={"audio": (io.BytesIO(b"a"), "a.webm")}).status_code, 401)
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        with patch("routes.voice_agent_routes.transcribe_agent_audio", return_value="查找笔记") as transcriber:
            response = client.post("/api/voice-agent/transcribe", data={"audio": (io.BytesIO(b"a" * 20_000_000), "a.webm")})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], {"transcript": "查找笔记"})
        transcriber.assert_called_once()
        with patch("routes.voice_agent_routes.transcribe_agent_audio", side_effect=AgentAudioError("录音为空")):
            self.assertEqual(client.post("/api/voice-agent/transcribe", data={"audio": (io.BytesIO(b""), "a.webm")}).status_code, 400)

    def test_voice_text_and_followup_share_one_agent_conversation(self):
        from app import create_app
        from services.agent_conversation_service import ConversationStore
        app = create_app()
        app.config.update(TESTING=True, SECRET_KEY="agent-voice-dialogue")
        client = app.test_client()
        with client.session_transaction() as session:
            session.update(user_id="alice", username="alice")
        store = ConversationStore()
        def fake_agent(text, user, *, history, return_turn):
            return "已查询", [{"role": "user", "content": text}, {"role": "assistant", "content": "已查询"}]
        long_draft = "请结合矩阵笔记解释这个问题。" * 200
        with patch("routes.voice_agent_routes.conversation_store", store), \
             patch("routes.voice_agent_routes.transcribe_agent_audio", return_value=long_draft), \
             patch("routes.voice_agent_routes.run_voice_agent", side_effect=fake_agent) as agent:
            transcript = client.post("/api/voice-agent/transcribe", data={"audio": (io.BytesIO(b"a"), "a.webm")}).get_json()["data"]["transcript"]
            agent.assert_not_called()
            first = client.post("/api/voice-agent/query", json={"text": transcript}).get_json()["data"]
            identifier = first["conversation_id"]
            second = client.post("/api/voice-agent/query", json={"text": "阅读第二篇", "conversation_id": identifier}).get_json()["data"]
            self.assertEqual(second["conversation_id"], identifier)
            self.assertEqual(agent.call_args.kwargs["history"][0]["content"], long_draft)
            self.assertEqual(agent.call_count, 2)


if __name__ == "__main__":
    unittest.main()
