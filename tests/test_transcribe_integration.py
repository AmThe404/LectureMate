import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


class StageThreeTranscriptionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.root = Path(self.workspace.name)
        self.upload_root = self.root / "uploads"
        self.output_root = self.root / "outputs"

    def tearDown(self):
        self.workspace.cleanup()

    def test_upload_hands_exact_stage2_wav_to_injected_service_and_returns_artifacts(self):
        from services.transcribe_service import transcribe_uploaded_file
        from werkzeug.datastructures import FileStorage

        wav_path = self.output_root / "users" / "student" / "task" / "audio.wav"
        wav_path.parent.mkdir(parents=True)
        result = SimpleNamespace(
            text="第一句\n第二句",
            txt_path=wav_path.parent / "transcript.txt",
            srt_path=wav_path.parent / "transcript.srt",
            utterances=(),
        )
        service = Mock()
        service.transcribe_local_file.return_value = result
        upload = FileStorage(stream=io.BytesIO(b"media"), filename="lesson.mp4")

        with patch("services.transcribe_service.UPLOAD_FOLDER", self.upload_root), patch(
            "services.transcribe_service.AUDIO_OUTPUT_FOLDER", self.output_root
        ), patch("services.transcribe_service.AudioService") as audio_service, patch(
            "services.transcribe_service.ensure_audio_duration"
        ):
            audio_service.return_value.process_local_file.return_value = wav_path
            payload = transcribe_uploaded_file(upload, user_id="student", transcription_service=service)

        service.transcribe_local_file.assert_called_once_with(wav_path, output_dir=wav_path.parent)
        self.assertEqual(payload["audio_filename"], "users/student/task/audio.wav")
        self.assertEqual(payload["transcript"], "第一句\n第二句")
        self.assertEqual(payload["artifacts"]["transcript_txt"], "users/student/task/transcript.txt")
        self.assertEqual(payload["artifacts"]["transcript_srt"], "users/student/task/transcript.srt")
        self.assertEqual(payload["transcript_srt_url"], "/outputs/users/student/task/transcript.srt")
        self.assertEqual(payload["transcript_segments"], [])

    def test_uploaded_audio_enforces_the_configured_duration_limit(self):
        from services.transcribe_service import AudioDurationError, save_uploaded_audio
        from werkzeug.datastructures import FileStorage

        wav_path = self.output_root / "users" / "student" / "task" / "audio.wav"
        upload = FileStorage(stream=io.BytesIO(b"media"), filename="lesson.wav")

        with patch("services.transcribe_service.UPLOAD_FOLDER", self.upload_root), patch(
            "services.transcribe_service.AUDIO_OUTPUT_FOLDER", self.output_root
        ), patch("services.transcribe_service.AudioService") as audio_service, patch(
            "services.transcribe_service.ensure_audio_duration", side_effect=AudioDurationError("音频时长超过限制")
        ):
            audio_service.return_value.process_local_file.return_value = wav_path
            with self.assertRaises(AudioDurationError):
                save_uploaded_audio(upload, user_id="student")

    def test_local_audio_duration_accepts_five_minutes_and_rejects_longer_audio(self):
        import wave

        from services.transcribe_service import AudioDurationError, ensure_audio_duration

        wav_path = self.root / "recording.wav"
        for seconds in (300, 301):
            with wave.open(str(wav_path), "wb") as audio:
                audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                audio.writeframes(b"\0" * 32000 * seconds)
            if seconds == 300:
                self.assertEqual(ensure_audio_duration(wav_path), 300)
            else:
                with self.assertRaisesRegex(AudioDurationError, "300秒"):
                    ensure_audio_duration(wav_path)

    def test_transcribe_route_returns_safe_bcut_runtime_error(self):
        import app as app_module
        from services.bcut_asr_service import BcutASRError

        app = app_module.create_app()
        app.config.update(TESTING=True, SECRET_KEY="transcribe-route-test")
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = "student"
            session["username"] = "student"

        with patch(
            "routes.transcribe_routes.transcribe_uploaded_file",
            side_effect=BcutASRError("BcutASR 上传或建任务失败"),
        ):
            response = client.post(
                "/api/transcribe",
                data={"audio": (io.BytesIO(b"media"), "lesson.wav")},
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertFalse(body["success"])
        self.assertEqual(body["data"]["code"], "TRANSCRIPTION_UNAVAILABLE")
        self.assertIn("BcutASR", body["message"])

    def test_transcribe_route_returns_local_transcript_artifacts(self):
        import app as app_module

        app = app_module.create_app()
        app.config.update(TESTING=True, SECRET_KEY="transcribe-route-success-test")
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = "student"
            session["username"] = "student"
        transcribed = {
            "transcript": "课堂内容",
            "audio_filename": "users/student/task/audio.wav",
            "artifacts": {"transcript_txt": "users/student/task/transcript.txt", "transcript_srt": "users/student/task/transcript.srt", "transcript_json": "", "timeline": "", "slides_index": ""},
            "raw": None,
        }

        with patch("routes.transcribe_routes.transcribe_uploaded_file", return_value=transcribed):
            response = client.post(
                "/api/transcribe",
                data={"audio": (io.BytesIO(b"media"), "lesson.wav")},
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["transcript"], "课堂内容")
        self.assertEqual(data["artifacts"]["transcript_txt"], "users/student/task/transcript.txt")
        self.assertEqual(data["artifacts"]["transcript_srt"], "users/student/task/transcript.srt")
        self.assertNotIn("raw", data)

    def test_audio_only_transcription_and_retired_command_routes(self):
        import app as app_module

        app = app_module.create_app()
        app.config.update(TESTING=True, SECRET_KEY="command-transcribe-test")
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = "student"
            session["username"] = "student"

        with patch("routes.transcribe_routes.transcribe_uploaded_file", return_value={
            "transcript": "保存当前笔记", "audio_filename": "users/student/task/audio.wav",
        }) as transcribe:
            response = client.post(
                "/api/transcribe",
                data={"audio": (io.BytesIO(b"media"), "command.webm")},
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["transcript"], "保存当前笔记")
        transcribe.assert_called_once()
        self.assertEqual([rule.rule for rule in app.url_map.iter_rules()
                          if rule.rule.startswith("/api/commands/")], [])
        for path in ("/api/commands/parse", "/api/commands/execute", "/api/commands/transcribe-execute"):
            self.assertEqual(client.post(path, json={"command_text": "保存"}).status_code, 404)

    def test_existing_wav_route_transcribes_a_look_output_without_refetching_replay(self):
        import app as app_module

        app = app_module.create_app()
        app.config.update(TESTING=True, SECRET_KEY="existing-transcription-test")
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = "student"
            session["username"] = "student"

        transcribed = {"transcript": "课堂内容", "audio_filename": "users/student/look/task/audio.wav", "raw": None}
        with patch("routes.transcribe_routes.transcribe_existing_audio", return_value=transcribed) as transcribe:
            response = client.post("/api/transcribe/existing", json={"audio_filename": transcribed["audio_filename"]})

        self.assertEqual(response.status_code, 200)
        transcribe.assert_called_once_with(transcribed["audio_filename"], user_id="student")
        self.assertNotIn("raw", response.get_json()["data"])

    def test_existing_audio_rejects_another_users_output_without_transcribing(self):
        from services.transcribe_service import transcribe_existing_audio

        other_wav = self.output_root / "users" / "other" / "recording.wav"
        other_wav.parent.mkdir(parents=True)
        other_wav.write_bytes(b"audio")
        service = Mock()

        with patch("services.transcribe_service.AUDIO_OUTPUT_FOLDER", self.output_root), patch(
            "services.transcribe_service.UPLOAD_FOLDER", self.upload_root
        ):
            with self.assertRaisesRegex(ValueError, "音频文件信息无效"):
                transcribe_existing_audio("users/other/recording.wav", user_id="owner", transcription_service=service)

        service.transcribe_local_file.assert_not_called()


if __name__ == "__main__":
    unittest.main()
