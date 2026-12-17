import json
import multiprocessing
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def _transcribe_in_child(output_root, upload_root, entered, release, result):
    from services.transcribe_service import transcribe_existing_audio

    class BlockingService:
        def transcribe_local_file(self, wav, output_dir):
            entered.set()
            if not release.wait(15):
                raise TimeoutError("transcription test barrier timed out")
            return SimpleNamespace(text="ok", txt_path=wav.parent / "transcript.txt",
                                   srt_path=wav.parent / "transcript.srt", utterances=[])

    try:
        with patch("services.transcribe_service.AUDIO_OUTPUT_FOLDER", Path(output_root)), patch(
            "services.transcribe_service.UPLOAD_FOLDER", Path(upload_root)
        ), patch("services.transcribe_service.ensure_audio_duration"):
            transcribe_existing_audio("users/student/" + "a" * 32 + "/audio.wav", "student", BlockingService())
        result.put(None)
    except Exception as exc:
        result.put(repr(exc))


class AudioCleanupConcurrencyTests(unittest.TestCase):
    def setUp(self):
        import app

        self.workspace = tempfile.TemporaryDirectory()
        self.root = Path(self.workspace.name)
        self.upload_root = self.root / "uploads"
        self.output_root = self.root / "outputs"
        self.wav = self.output_root / "users" / "student" / ("a" * 32) / "audio.wav"
        self.wav.parent.mkdir(parents=True)
        self.wav.write_bytes(b"wav")
        os.utime(self.wav, (time.time() - 7200,) * 2)
        self.notes = self.root / "notes.json"
        self.notes.write_text("[]", encoding="utf-8")
        self.app = app.create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="cleanup-lock-test")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = "student"
            session["username"] = "student"

    def tearDown(self):
        self.workspace.cleanup()

    def _routes(self):
        from routes import audio_routes

        return patch.multiple(audio_routes, UPLOAD_FOLDER=self.upload_root,
                              AUDIO_OUTPUT_FOLDER=self.output_root, DATA_FILE=self.notes)

    def test_cross_process_transcription_blocks_deletion_then_file_becomes_eligible(self):
        context = multiprocessing.get_context("spawn")
        entered, release, result = context.Event(), context.Event(), context.Queue()
        process = context.Process(target=_transcribe_in_child, args=(str(self.output_root), str(self.upload_root), entered, release, result))
        with self._routes(), patch("services.audio_cleanup_service.get_processing_task_service") as tasks:
            tasks.return_value.list_owned.return_value = []
            preview = self.client.get("/api/audio/cleanup-unused").get_json()["data"]["files"]
            self.assertEqual(len(preview), 1)
            process.start()
            try:
                self.assertTrue(entered.wait(10), "child did not enter transcription")
                pending = self.client.post("/api/audio/cleanup-unused", json={"files": preview}).get_json()["data"]
                self.assertEqual(pending["deleted_count"], 0)
                self.assertTrue(self.wav.exists())
            finally:
                release.set()
                process.join(10)
                if process.is_alive():
                    process.terminate()
                    process.join()
            self.assertEqual(process.exitcode, 0)
            self.assertIsNone(result.get(timeout=5))
            refreshed = self.client.get("/api/audio/cleanup-unused").get_json()["data"]["files"]
            self.assertEqual(len(refreshed), 1)
            self.assertEqual(self.client.post("/api/audio/cleanup-unused", json={"files": refreshed}).get_json()["data"]["deleted_count"], 1)

    def test_same_process_transcription_blocks_deletion_and_changed_preview_is_skipped(self):
        from services.transcribe_service import transcribe_existing_audio

        entered, release = threading.Event(), threading.Event()
        errors = []

        class BlockingService:
            def transcribe_local_file(self, wav, output_dir):
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("transcription test barrier timed out")
                return SimpleNamespace(text="ok", txt_path=wav.parent / "transcript.txt",
                                       srt_path=wav.parent / "transcript.srt", utterances=[])

        def transcribe():
            try:
                transcribe_existing_audio("users/student/" + "a" * 32 + "/audio.wav", "student", BlockingService())
            except Exception as exc:
                errors.append(exc)

        with self._routes(), patch("services.audio_cleanup_service.get_processing_task_service") as tasks, patch(
            "services.transcribe_service.AUDIO_OUTPUT_FOLDER", self.output_root
        ), patch("services.transcribe_service.ensure_audio_duration"):
            tasks.return_value.list_owned.return_value = []
            preview = self.client.get("/api/audio/cleanup-unused").get_json()["data"]["files"]
            thread = threading.Thread(target=transcribe)
            thread.start()
            try:
                self.assertTrue(entered.wait(10))
                self.assertEqual(self.client.post("/api/audio/cleanup-unused", json={"files": preview}).get_json()["data"]["deleted_count"], 0)
            finally:
                release.set()
                thread.join(10)
            self.assertFalse(errors)
            self.assertTrue(self.wav.exists())
            self.notes.write_text(json.dumps([{"user_id": "student", "source_audio": preview[0]["path"]}]), encoding="utf-8")
            self.assertEqual(self.client.post("/api/audio/cleanup-unused", json={"files": preview}).get_json()["data"]["deleted_count"], 0)
            self.assertTrue(self.wav.exists())

    def test_existing_upload_source_is_protected_during_conversion(self):
        from services.transcribe_service import transcribe_existing_audio

        source = self.upload_root / "users" / "student" / "recording.mp3"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"input")
        os.utime(source, (time.time() - 7200,) * 2)
        entered, release = threading.Event(), threading.Event()
        errors = []

        def convert(path):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("conversion test barrier timed out")
            return self.wav

        def transcribe():
            try:
                transcribe_existing_audio("users/student/recording.mp3", "student", service)
            except Exception as exc:
                errors.append(exc)

        service = type("Service", (), {"transcribe_local_file": lambda self, wav, output_dir: SimpleNamespace(
            text="ok", txt_path=wav.parent / "transcript.txt", srt_path=wav.parent / "transcript.srt", utterances=[])})()
        with self._routes(), patch("services.audio_cleanup_service.get_processing_task_service") as tasks, patch(
            "services.transcribe_service.AUDIO_OUTPUT_FOLDER", self.output_root
        ), patch("services.transcribe_service.UPLOAD_FOLDER", self.upload_root), patch(
            "services.transcribe_service.AudioService"
        ) as audio_service, patch("services.transcribe_service.ensure_audio_duration"):
            tasks.return_value.list_owned.return_value = []
            audio_service.return_value.process_local_file.side_effect = convert
            preview = self.client.get("/api/audio/cleanup-unused").get_json()["data"]["files"]
            self.assertEqual({item["category"] for item in preview}, {"upload", "unused_wav"})
            upload = next(item for item in preview if item["category"] == "upload")
            thread = threading.Thread(target=transcribe)
            thread.start()
            try:
                self.assertTrue(entered.wait(10))
                response = self.client.post("/api/audio/cleanup-unused", json={"files": [upload]}).get_json()["data"]
                self.assertEqual(response["deleted_count"], 0)
                self.assertTrue(source.exists())
            finally:
                release.set()
                thread.join(10)
            self.assertFalse(errors)
            self.assertEqual(self.client.get("/api/audio/cleanup-unused").get_json()["data"]["count"], 2)
