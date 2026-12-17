import io
import os
import tempfile
import unittest
import wave


class StageZeroRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = tempfile.TemporaryDirectory()
        os.environ["VOICE_NOTE_USE_APPDATA"] = "true"
        os.environ["VOICE_NOTE_USER_DATA_DIR"] = cls.workspace.name

        from app import create_app

        cls.app = create_app()
        cls.app.config.update(TESTING=True, SECRET_KEY="stage-zero-test-key")

    @classmethod
    def tearDownClass(cls):
        cls.workspace.cleanup()

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = "stage-zero-test-user"
            session["username"] = "stage-zero-test-user"
            session["display_name"] = "Student"

    @staticmethod
    def wav_payload():
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b"\x00\x00" * 1600)
        buffer.seek(0)
        return buffer

    def test_existing_pages_and_note_crud_search_remain_available(self):
        for path in ("/", "/edit", "/notes", "/login", "/register", "/api/health"):
            self.assertEqual(self.client.get(path).status_code, 200)

        created = self.client.post("/api/notes", json={"title": "课堂笔记", "content": "今天学习 Flask", "tags": ["课程"]})
        self.assertEqual(created.status_code, 201)
        note_id = created.get_json()["data"]["id"]

        self.assertEqual(self.client.get("/api/notes/search?q=Flask").get_json()["data"][0]["id"], note_id)
        self.assertEqual(
            self.client.put(f"/api/notes/{note_id}", json={"title": "课堂笔记（已修改）", "content": "今天学习 Flask 路由"}).status_code,
            200,
        )
        self.assertEqual(self.client.delete(f"/api/notes/{note_id}").status_code, 200)

    def test_health_reports_the_serving_process_for_desktop_identity(self):
        payload = self.client.get("/api/health").get_json()["data"]
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["pid"], os.getpid())

    def test_local_audio_upload_is_available_and_transcribe_requires_audio(self):
        upload = self.client.post(
            "/api/audio/upload",
            data={"audio": (self.wav_payload(), "lesson.wav")},
            content_type="multipart/form-data",
        )
        self.assertEqual(upload.status_code, 201)
        self.assertTrue(upload.get_json()["data"]["audio_filename"])

        transcription = self.client.post("/api/transcribe")
        self.assertEqual(transcription.status_code, 400)
        self.assertEqual(transcription.get_json()["message"], "请上传音频文件")


if __name__ == "__main__":
    unittest.main()
