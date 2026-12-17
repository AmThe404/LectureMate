import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


class LocalUploadAudioServiceIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.root = Path(self.workspace.name)

    def tearDown(self):
        self.workspace.cleanup()

    def test_upload_stores_local_source_then_returns_only_wav_reference(self):
        from services.transcribe_service import save_uploaded_audio

        upload_root = self.root / "uploads"
        output_root = self.root / "outputs"
        generated_wav = output_root / "users" / "test-user" / "task" / "audio.wav"
        source_existed_during_conversion = []

        def process_local_file(source):
            source_existed_during_conversion.append(Path(source).is_file())
            return generated_wav

        with patch("services.transcribe_service.AudioService") as audio_service, patch(
            "services.transcribe_service.UPLOAD_FOLDER", upload_root
        ), patch("services.transcribe_service.AUDIO_OUTPUT_FOLDER", output_root):
            audio_service.return_value.process_local_file.side_effect = process_local_file
            with self._app_context(), patch("services.transcribe_service.ensure_audio_duration"):
                upload = self._upload("lesson.mp4", b"local-media")
                result = save_uploaded_audio(upload, user_id="test-user")

        stored_source = audio_service.return_value.process_local_file.call_args.args[0]
        self.assertIsInstance(stored_source, Path)
        self.assertTrue(str(stored_source).startswith(str(upload_root)))
        self.assertEqual(source_existed_during_conversion, [True])
        self.assertEqual(result["audio_filename"], "users/test-user/task/audio.wav")
        self.assertEqual(result["audio_url"], "/outputs/users/test-user/task/audio.wav")
        self.assertEqual(set(result), {"audio_filename", "audio_url"})
        self.assertNotIn("lesson.mp4", " ".join(result.values()))

    @staticmethod
    def _upload(filename, payload):
        from werkzeug.datastructures import FileStorage

        return FileStorage(stream=io.BytesIO(payload), filename=filename)

    @staticmethod
    def _app_context():
        from flask import Flask

        return Flask(__name__).app_context()


class LocalUploadRouteTests(unittest.TestCase):
    def setUp(self):
        import app as app_module

        self.app = app_module.create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="audio-route-test")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = "audio-route-test-user"
            session["username"] = "audio-route-test-user"

    @patch("routes.audio_routes.save_uploaded_audio")
    def test_upload_route_returns_only_normalized_wav_reference(self, save_uploaded):
        save_uploaded.return_value = {
            "source_audio": "users/audio-route-test-user/task/audio.wav",
            "audio_filename": "users/audio-route-test-user/task/audio.wav",
            "audio_file": "users/audio-route-test-user/task/audio.wav",
            "audio_url": "/outputs/users/audio-route-test-user/task/audio.wav",
            "source_audio_url": "/outputs/users/audio-route-test-user/task/audio.wav",
        }

        response = self.client.post(
            "/api/audio/upload",
            data={"audio": (io.BytesIO(b"local-media"), "lesson.mp4")},
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(save_uploaded.call_args.kwargs["user_id"], "audio-route-test-user")
        data = response.get_json()["data"]
        self.assertEqual(data, save_uploaded.return_value)
        self.assertNotIn("lesson.mp4", response.get_data(as_text=True))
        self.assertNotIn("local-media", response.get_data(as_text=True))

    @patch("routes.audio_routes.save_uploaded_audio")
    def test_upload_route_returns_safe_conversion_error(self, save_uploaded):
        from utils.file_utils import AudioConversionError

        save_uploaded.side_effect = AudioConversionError("FFmpeg 音频转换失败")

        response = self.client.post(
            "/api/audio/upload",
            data={"audio": (io.BytesIO(b"local-media"), "lesson.mp4")},
        )

        self.assertEqual(response.status_code, 500)
        self.assertFalse(response.get_json()["success"])
        self.assertNotIn("lesson.mp4", response.get_data(as_text=True))
        self.assertNotIn("local-media", response.get_data(as_text=True))

    def test_cleanup_keeps_audio_referenced_by_the_current_users_note(self):
        from routes import audio_routes

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            upload_root = root / "uploads"
            relative_path = "users/audio-route-test-user/recording.wav"
            audio_file = upload_root / relative_path
            audio_file.parent.mkdir(parents=True)
            audio_file.write_bytes(b"audio")
            data_file = root / "notes.json"
            data_file.write_text(json.dumps([{"user_id": "audio-route-test-user", "source_audio": relative_path}]), encoding="utf-8")
            with patch.object(audio_routes, "UPLOAD_FOLDER", upload_root), patch.object(audio_routes, "AUDIO_OUTPUT_FOLDER", root / "outputs"), patch.object(audio_routes, "DATA_FILE", data_file), patch("services.audio_cleanup_service.get_processing_task_service") as tasks:
                tasks.return_value.list_owned.return_value = []
                response = self.client.get("/api/audio/cleanup-unused")
            kept = audio_file.exists()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(kept)

    def test_cleanup_never_deletes_a_symlink_that_resolves_outside_current_user_directory(self):
        from routes import audio_routes

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            upload_root = root / "uploads"
            other_audio = upload_root / "users" / "other-user" / "recording.wav"
            link = upload_root / "users" / "audio-route-test-user" / "linked.wav"
            other_audio.parent.mkdir(parents=True)
            link.parent.mkdir(parents=True)
            other_audio.write_bytes(b"audio")
            try:
                link.symlink_to(other_audio)
            except OSError:
                self.skipTest("当前 Windows 环境不允许创建测试符号链接")
            data_file = root / "notes.json"
            data_file.write_text("[]", encoding="utf-8")
            with patch.object(audio_routes, "UPLOAD_FOLDER", upload_root), patch.object(audio_routes, "AUDIO_OUTPUT_FOLDER", root / "outputs"), patch.object(audio_routes, "DATA_FILE", data_file), patch("services.audio_cleanup_service.get_processing_task_service") as tasks:
                tasks.return_value.list_owned.return_value = []
                response = self.client.get("/api/audio/cleanup-unused")
            kept = other_audio.exists()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(kept)

    def test_cleanup_preview_confirmation_rechecks_references_and_is_idempotent(self):
        from routes import audio_routes

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            upload = root / "uploads" / "users" / "audio-route-test-user" / "orphan.mp3"
            output = root / "outputs" / "users" / "audio-route-test-user" / ("a" * 32) / "audio.wav"
            other = root / "uploads" / "users" / "other-user" / "keep.mp3"
            for path in (upload, output, other):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"audio")
                old = time.time() - 7200
                os.utime(path, (old, old))
            notes = root / "notes.json"
            notes.write_text("[]", encoding="utf-8")
            with patch.object(audio_routes, "UPLOAD_FOLDER", root / "uploads"), patch.object(audio_routes, "AUDIO_OUTPUT_FOLDER", root / "outputs"), patch.object(audio_routes, "DATA_FILE", notes), patch("services.audio_cleanup_service.get_processing_task_service") as tasks:
                tasks.return_value.list_owned.return_value = []
                preview = self.client.get("/api/audio/cleanup-unused").get_json()["data"]
                self.assertEqual(preview["count"], 2)
                self.assertEqual(preview["size"], 10)
                self.assertEqual({item["category"] for item in preview["files"]}, {"upload", "unused_wav"})
                self.assertEqual(self.client.post("/api/audio/cleanup-unused").status_code, 400)
                notes.write_text(json.dumps([{"user_id": "audio-route-test-user", "source_audio": "users/audio-route-test-user/" + "a" * 32 + "/audio.wav"}]), encoding="utf-8")
                result = self.client.post("/api/audio/cleanup-unused", json={"files": preview["files"]}).get_json()["data"]
                self.assertEqual(result["deleted_count"], 1)
                self.assertEqual(result["skipped_count"], 1)
                self.assertFalse(upload.exists())
                self.assertTrue(output.exists())
                self.assertTrue(other.exists())
                repeated = self.client.post("/api/audio/cleanup-unused", json={"files": preview["files"]}).get_json()["data"]
                self.assertEqual(repeated["deleted_count"], 0)

    def test_cleanup_preserves_files_while_task_active_and_rejects_foreign_preview(self):
        from routes import audio_routes

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            own = root / "uploads" / "users" / "audio-route-test-user" / "own.mp3"
            foreign = root / "uploads" / "users" / "other-user" / "foreign.mp3"
            for path in (own, foreign):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"audio")
                os.utime(path, (time.time() - 7200,) * 2)
            notes = root / "notes.json"
            notes.write_text("[]", encoding="utf-8")
            with patch.object(audio_routes, "UPLOAD_FOLDER", root / "uploads"), patch.object(audio_routes, "AUDIO_OUTPUT_FOLDER", root / "outputs"), patch.object(audio_routes, "DATA_FILE", notes), patch("services.audio_cleanup_service.get_processing_task_service") as tasks:
                tasks.return_value.list_owned.return_value = []
                preview = self.client.get("/api/audio/cleanup-unused").get_json()["data"]
                tasks.return_value.list_owned.return_value = [{"status": "running"}]
                self.assertEqual(self.client.post("/api/audio/cleanup-unused", json={"files": preview["files"]}).get_json()["data"]["deleted_count"], 0)
                self.assertTrue(own.exists())
                tasks.return_value.list_owned.return_value = []
                forged = {**preview["files"][0], "path": "users/other-user/foreign.mp3"}
                self.assertEqual(self.client.post("/api/audio/cleanup-unused", json={"files": [forged]}).get_json()["data"]["deleted_count"], 0)
                self.assertTrue(foreign.exists())

    def test_cleanup_only_old_superseded_look_temp_and_preserves_retry_checkpoint(self):
        from routes import audio_routes
        from services.lecture_manifest_service import write_manifest

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            lecture = root / "outputs" / "users" / "audio-route-test-user" / "look" / "accounts" / "YQ" / "courses" / "Yw" / "lectures" / "bA"
            old = lecture / ".staging" / "old" / "temp" / "audio.part.mp3"
            latest = lecture / ".staging" / "latest" / "temp" / "audio.mp3"
            checkpoint = lecture / ".staging" / "old" / "transcript.json"
            for path in (old, latest, checkpoint):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"audio")
                os.utime(path, (time.time() - 7200,) * 2)
            identity = {"owner_user_id": "audio-route-test-user", "account_id": "a", "course_id": "c", "lecture_id": "l"}
            write_manifest(lecture, {"schema_version": 1, "identity": identity, "latest_attempt": {
                "run_id": "latest", "status": "partial", "operation": "process", "stage": "asr", "artifacts": {}
            }, "active_result": None})
            notes = root / "notes.json"
            notes.write_text("[]", encoding="utf-8")
            with patch.object(audio_routes, "UPLOAD_FOLDER", root / "uploads"), patch.object(audio_routes, "AUDIO_OUTPUT_FOLDER", root / "outputs"), patch.object(audio_routes, "DATA_FILE", notes), patch("services.audio_cleanup_service.get_processing_task_service") as tasks:
                tasks.return_value.list_owned.return_value = [{"status": "failed", "run_id": "latest"}]
                preview = self.client.get("/api/audio/cleanup-unused").get_json()["data"]
                self.assertEqual(preview["count"], 1)
                self.assertEqual(preview["files"][0]["category"], "look_temp")
                self.client.post("/api/audio/cleanup-unused", json={"files": preview["files"]})
            self.assertFalse(old.exists())
            self.assertTrue(latest.exists())
            self.assertTrue(checkpoint.exists())

    def test_cleanup_skips_symlink_to_file_inside_own_directory(self):
        from routes import audio_routes

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            target = root / "uploads" / "users" / "audio-route-test-user" / "target.mp3"
            link = target.with_name("link.mp3")
            target.parent.mkdir(parents=True)
            target.write_bytes(b"audio")
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("当前 Windows 环境不允许创建测试符号链接")
            os.utime(target, (time.time() - 7200,) * 2)
            notes = root / "notes.json"
            notes.write_text(json.dumps([{"user_id": "audio-route-test-user", "source_audio": "users/audio-route-test-user/target.mp3"}]), encoding="utf-8")
            with patch.object(audio_routes, "UPLOAD_FOLDER", root / "uploads"), patch.object(audio_routes, "AUDIO_OUTPUT_FOLDER", root / "outputs"), patch.object(audio_routes, "DATA_FILE", notes), patch("services.audio_cleanup_service.get_processing_task_service") as tasks:
                tasks.return_value.list_owned.return_value = []
                self.assertEqual(self.client.get("/api/audio/cleanup-unused").get_json()["data"]["count"], 0)
            self.assertTrue(target.exists())

    def test_cleanup_fails_closed_on_invalid_notes_and_skips_recent_audio(self):
        from routes import audio_routes

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            audio = root / "uploads" / "users" / "audio-route-test-user" / "recent.mp3"
            audio.parent.mkdir(parents=True)
            audio.write_bytes(b"audio")
            notes = root / "notes.json"
            with patch.object(audio_routes, "UPLOAD_FOLDER", root / "uploads"), patch.object(audio_routes, "AUDIO_OUTPUT_FOLDER", root / "outputs"), patch.object(audio_routes, "DATA_FILE", notes), patch("services.audio_cleanup_service.get_processing_task_service") as tasks:
                tasks.return_value.list_owned.return_value = []
                notes.write_text("[]", encoding="utf-8")
                self.assertEqual(self.client.get("/api/audio/cleanup-unused").get_json()["data"]["count"], 0)
                os.utime(audio, (time.time() - 7200,) * 2)
                notes.write_text('[{"user_id": "audio-route-test-user"}, 3]', encoding="utf-8")
                self.assertEqual(self.client.get("/api/audio/cleanup-unused").status_code, 400)
                self.assertTrue(audio.exists())

    def test_note_detail_api_returns_resolved_audio_status(self):
        from routes import note_routes
        from services.note_service import normalize_note

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            upload_root = root / "uploads"
            relative_path = "users/audio-route-test-user/recording.wav"
            audio_file = upload_root / relative_path
            audio_file.parent.mkdir(parents=True)
            audio_file.write_bytes(b"audio")
            with patch("services.note_service.UPLOAD_FOLDER", upload_root), patch("services.note_service.AUDIO_OUTPUT_FOLDER", root / "outputs"):
                note = normalize_note({
                    "id": "note-1", "user_id": "audio-route-test-user", "title": "笔记", "content": "正文",
                    "source_audio": relative_path,
                })
                with patch.object(note_routes, "read_notes", return_value=[note]):
                    response = self.client.get("/api/notes/note-1")

        self.assertEqual(response.status_code, 200)
        audio = response.get_json()["data"]["audio"]
        self.assertTrue(audio["exists"])
        self.assertEqual(audio["storage"], "uploads")
        self.assertEqual(audio["url"], f"/uploads/{relative_path}")

    def test_upload_audio_route_forbids_other_users_and_path_traversal(self):
        from routes import pages

        with tempfile.TemporaryDirectory() as workspace:
            upload_root = Path(workspace) / "uploads"
            own_file = upload_root / "users" / "audio-route-test-user" / "own.wav"
            other_file = upload_root / "users" / "other-user" / "other.wav"
            own_file.parent.mkdir(parents=True)
            other_file.parent.mkdir(parents=True)
            own_file.write_bytes(b"own")
            other_file.write_bytes(b"other")
            with patch.object(pages, "UPLOAD_FOLDER", upload_root):
                own = self.client.get("/uploads/users/audio-route-test-user/own.wav")
                other = self.client.get("/uploads/users/other-user/other.wav")
                traversal = self.client.get("/uploads/users/audio-route-test-user/../other-user/other.wav")
                own.close()
                other.close()
                traversal.close()

        self.assertEqual(own.status_code, 200)
        self.assertEqual(other.status_code, 403)
        self.assertIn(traversal.status_code, {403, 404})


if __name__ == "__main__":
    unittest.main()
