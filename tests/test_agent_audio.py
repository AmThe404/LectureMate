"""Isolated uploaded-audio jobs; ASR/LLM boundaries are mocked throughout."""

import io
import os
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, session

from routes.task_routes import task_bp
from services import agent_audio_service as audio
from services import note_service as notes
from services.agent_conversation_service import conversation_store
from services.storage_service import read_json_list, write_json_list
from utils.config import AUDIO_OUTPUT_FOLDER, DATA_FILE


class AgentAudioTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = audio.AgentAudioStore(Path(self.directory.name) / "jobs.json")
        self.app = Flask(__name__)
        self.app.secret_key = "isolated-audio-test"
        self.app.register_blueprint(task_bp)
        self.context = self.app.test_request_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        session.update(user_id="audio-owner", username="audio-owner")
        self.conversation = conversation_store.create("audio-owner")
        self.other_conversation = conversation_store.create("audio-owner")
        write_json_list(DATA_FILE, [])
        self.reference = f"users/audio-owner/{uuid.uuid4().hex}/audio.wav"
        self.audio_path = AUDIO_OUTPUT_FOLDER / self.reference
        self.audio_path.parent.mkdir(parents=True, exist_ok=True)
        self.audio_path.write_bytes(b"isolated mocked audio")
        self.upload_patch = patch("services.transcribe_service.save_uploaded_audio", return_value={"audio_filename": self.reference})
        self.upload = self.upload_patch.start()
        self.addCleanup(self.upload_patch.stop)
        self.service_patch = patch.object(audio, "get_llm_service", return_value=SimpleNamespace(
            provider="deepseek", base_url="https://api.deepseek.com", model="deepseek-chat",
            api_key="never-persist-test-secret", temperature=0.2))
        self.service_patch.start()
        self.addCleanup(self.service_patch.stop)
        self.store_patch = patch.object(audio, "audio_store", self.store)
        self.store_patch.start()
        self.addCleanup(self.store_patch.stop)
        self.transcription = {"transcript": "课堂转写正文", "audio_filename": self.reference, "artifacts": {}}

    def uploaded(self, name="lecture.wav"):
        # Seed historical uploaded-job data; the removed sidebar uploader is not an API.
        record = {"audio_id": uuid.uuid4().hex, "owner": "audio-owner", "conversation_id": self.conversation,
                  "filename": name, "audio_filename": self.reference, "status": "uploaded", "stage": "upload",
                  "attempts": 0, "created_at": "now", "updated_at": "now"}
        records = self.store._read()
        records.append(record)
        self.store._write(records)
        return self.store._public(record)

    def wait(self):
        with self.store._lock:
            workers = list(self.store._workers.values())
        for worker in workers:
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive(), "mock audio worker did not finish")

    def test_upload_is_opaque_bound_and_never_transcribes(self):
        with patch.object(audio, "transcribe_existing_audio") as transcribe:
            uploaded = self.uploaded()
        transcribe.assert_not_called()
        self.assertEqual(uploaded["status"], "uploaded")
        self.assertNotIn("audio_filename", uploaded)
        self.assertEqual(audio.protected_audio_references("audio-owner"), {self.reference})
        for owner, conversation in (("other", self.conversation), ("audio-owner", self.other_conversation)):
            self.assertEqual(self.store.list(owner, conversation), [])
            with self.assertRaises(audio.AudioJobError) as raised:
                self.store.start(owner, conversation, uploaded["audio_id"])
            self.assertEqual(raised.exception.status, 404)
        with self.assertRaises(audio.AudioJobError):
            self.store.start("audio-owner", self.conversation, "../../audio.wav")

    def test_missing_multiple_and_unknown_audio_never_guess_latest(self):
        with self.assertRaises(audio.AudioJobError) as missing:
            self.store.start("audio-owner", self.conversation)
        self.assertIn("上传", str(missing.exception))
        self.uploaded("one.wav")
        self.uploaded("two.wav")
        with self.assertRaises(audio.AudioJobError) as multiple:
            self.store.start("audio-owner", self.conversation)
        self.assertEqual(len(multiple.exception.candidates), 2)
        self.assertTrue(all(item["status"] == "uploaded" for item in self.store.list("audio-owner", self.conversation)))

    def test_background_save_is_idempotent_unclassified_and_has_safe_navigation(self):
        uploaded = self.uploaded()
        entered, release = threading.Event(), threading.Event()
        def transcribe(_reference, user_id=None):
            self.assertEqual(user_id, "audio-owner")
            self.assertEqual(session["user_id"], "audio-owner")
            entered.set()
            self.assertTrue(release.wait(4))
            return self.transcription
        with patch.object(audio, "transcribe_existing_audio", side_effect=transcribe) as mock_asr, \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "课堂", "tags": ["课程"]}, None)):
            task = self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
            self.assertTrue(entered.wait(2))
            # A second thread can acquire both locks during the ASR wait.
            self.assertTrue(self.store._lock.acquire(blocking=False))
            self.store._lock.release()
            self.assertTrue(notes._note_mutation_lock.acquire(blocking=False))
            notes._note_mutation_lock.release()
            again = self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
            self.assertEqual(task["task_id"], again["task_id"])
            # The initiating browser identity may change before completion;
            # the worker must retain the captured owner, not this session.
            session["user_id"] = "a-different-browser-user"
            release.set()
            self.wait()
            session["user_id"] = "audio-owner"
            completed = self.store.get("audio-owner", self.conversation, task["task_id"])
            self.assertEqual(completed["status"], "completed")
            self.assertEqual(self.store.start("audio-owner", self.conversation, uploaded["audio_id"])["note_id"], completed["note_id"])
            self.assertEqual(mock_asr.call_count, 1)
        saved = notes.read_notes()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["source_type"], "manual")
        self.assertEqual(saved[0]["user_id"], "audio-owner")
        self.assertEqual(saved[0]["folder_id"], "")
        self.assertEqual(saved[0]["content"], "课堂转写正文")
        self.assertEqual(saved[0]["tags"], ["课程"])
        self.assertEqual(completed["navigation"]["url"], f"/api/voice-agent/resources/note/{saved[0]['id']}")
        self.assertNotIn("never-persist-test-secret", self.store.path.read_text(encoding="utf-8"))

    def test_failed_asr_explicit_retry_reuses_same_task(self):
        uploaded = self.uploaded()
        with patch.object(audio, "transcribe_existing_audio", side_effect=RuntimeError("mock failure")):
            task = self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
            self.wait()
        failed = self.store.get("audio-owner", self.conversation, task["task_id"])
        self.assertEqual((failed["status"], failed["stage"]), ("failed", "transcription"))
        self.assertEqual(notes.read_notes(), [])
        with self.assertRaises(audio.AudioJobError):
            self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
        with patch.object(audio, "transcribe_existing_audio", return_value=self.transcription), \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "成功", "tags": []}, None)):
            retry = self.store.start("audio-owner", self.conversation, retry_task_id=task["task_id"])
            self.wait()
        self.assertEqual(retry["task_id"], task["task_id"])
        self.assertEqual(self.store.get("audio-owner", self.conversation, task["task_id"])["status"], "completed")
        self.assertEqual(len(notes.read_notes()), 1)

    def test_crash_after_note_creation_cannot_duplicate_note_on_retry(self):
        uploaded = self.uploaded()
        original_change = self.store._change
        failed_once = []
        def fail_completed_once(task_id, **changes):
            if changes.get("status") == "completed" and not failed_once:
                failed_once.append(True)
                raise OSError("mock journal crash after Note commit")
            return original_change(task_id, **changes)
        with patch.object(audio, "transcribe_existing_audio", return_value=self.transcription) as asr, \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "课程", "tags": []}, None)), \
                patch.object(self.store, "_change", side_effect=fail_completed_once):
            task = self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
            self.wait()
            self.assertEqual(len(notes.read_notes()), 1)
            note_id = notes.read_notes()[0]["id"]
            self.assertEqual(self.store.get("audio-owner", self.conversation, task["task_id"])["stage"], "save")
            self.store.start("audio-owner", self.conversation, retry_task_id=task["task_id"])
            self.wait()
            self.assertEqual(asr.call_count, 1)
        self.assertEqual([note["id"] for note in notes.read_notes()], [note_id])
        self.assertEqual(self.store.get("audio-owner", self.conversation, task["task_id"])["note_id"], note_id)

    def test_restart_marks_interrupted_and_status_remains_owner_bound(self):
        uploaded = self.uploaded()
        records = read_json_list(self.store.path, "test")
        records[0].update(status="transcribing", stage="transcription", task_id="persisted-task")
        write_json_list(self.store.path, records)
        restarted = audio.AgentAudioStore(self.store.path)
        status = restarted.get("audio-owner", self.conversation, "persisted-task")
        self.assertEqual(status["status"], "interrupted")
        with self.assertRaises(audio.AudioJobError):
            restarted.get("other", self.conversation, "persisted-task")
        self.assertEqual(status["audio_id"], uploaded["audio_id"])

    def test_api_rejects_foreign_files_and_exposes_real_persisted_job_status(self):
        client = self.app.test_client()
        with client.session_transaction() as value:
            value.update(user_id="audio-owner", username="audio-owner")
        self.assertEqual(client.post("/api/voice-agent/audio").status_code, 404)
        self.assertEqual(client.post("/api/voice-agent/audio/tasks").status_code, 404)
        uploaded = self.store.bind_existing("audio-owner", self.conversation, self.reference)
        with patch.object(audio, "transcribe_existing_audio", return_value=self.transcription), \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "API", "tags": []}, None)):
            task = self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
            self.wait()
        task_id = task["task_id"]
        result = client.get(f"/api/tasks/{task_id}")
        self.assertEqual(result.get_json()["data"]["status"], "completed")
        with client.session_transaction() as value:
            value.update(user_id="other", username="other")
        result = client.get(f"/api/tasks/{task_id}")
        self.assertEqual(result.status_code, 404)

    def test_reserved_creation_id_cannot_return_another_users_note(self):
        reserved = str(uuid.uuid4())
        write_json_list(DATA_FILE, [{"id": reserved, "user_id": "other", "title": "secret", "content": "secret"}])
        created, error = notes.create_note({"title": "mine", "content": "mine"}, creation_id=reserved)
        self.assertIsNone(created)
        self.assertTrue(error)
        self.assertEqual(notes.read_notes()[0]["user_id"], "other")

    def test_unavailable_connection_rejects_without_starting_or_changing_upload(self):
        uploaded = self.uploaded()
        before = self.store.path.read_bytes()
        with patch.object(audio, "get_llm_service", side_effect=RuntimeError("sensitive credential error")), \
                patch.object(audio, "transcribe_existing_audio") as asr:
            with self.assertRaises(audio.AudioJobError) as unavailable:
                self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
        self.assertEqual(unavailable.exception.status, 503)
        self.assertEqual(unavailable.exception.code, "AUDIO_MODEL_CONFIG_UNAVAILABLE")
        self.assertNotIn("sensitive", str(unavailable.exception))
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.store._workers, {})
        asr.assert_not_called()

    def test_missing_bound_audio_returns_actionable_error_without_starting(self):
        uploaded = self.uploaded()
        self.audio_path.unlink()
        with patch.object(audio, "transcribe_existing_audio") as asr:
            with self.assertRaises(audio.AudioJobError) as raised:
                self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
        self.assertEqual(raised.exception.code, "AUDIO_FILE_UNAVAILABLE")
        asr.assert_not_called()

    def test_invalid_upload_returns_conversion_error_without_creating_job(self):
        from utils.file_utils import AudioConversionError
        client = self.app.test_client()
        with client.session_transaction() as value:
            value.update(user_id="audio-owner", username="audio-owner")
        from routes.audio_routes import audio_bp
        self.app.register_blueprint(audio_bp)
        with patch("routes.audio_routes.save_uploaded_audio", side_effect=AudioConversionError("无法解码音频，请检查文件内容")):
            response = client.post("/api/audio/upload", data={"audio": (io.BytesIO(b"invalid"), "bad.m4a")})
        self.assertEqual(response.status_code, 500)
        self.assertIn("无法解码", response.get_json()["message"])
        self.assertEqual(self.store.list("audio-owner", self.conversation), [])
        self.assertEqual(notes.read_notes(), [])

    def test_unwritable_submission_starts_no_worker_and_can_be_retried(self):
        uploaded = self.uploaded()
        before = self.store.path.read_bytes()
        with patch.object(self.store, "_write", side_effect=OSError("mock permission error")), \
                patch.object(audio, "transcribe_existing_audio") as asr:
            with self.assertRaises(audio.AudioJobError) as failed:
                self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
        self.assertEqual(failed.exception.code, "AUDIO_TASK_SUBMIT_FAILED")
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(self.store._workers, {})
        asr.assert_not_called()
        with patch.object(audio, "transcribe_existing_audio", return_value=self.transcription), \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "重试", "tags": []}, None)):
            task = self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
            self.wait()
        self.assertEqual(self.store.get("audio-owner", self.conversation, task["task_id"])["status"], "completed")
        self.assertEqual(len(notes.read_notes()), 1)

    def test_unwritable_completion_and_failure_journal_recovers_without_duplicate(self):
        uploaded = self.uploaded()
        original_write = self.store._write
        def fail_final_states(records):
            if any(item.get("status") in {"completed", "failed"} for item in records):
                raise OSError("mock full journal disk after successful Note commit")
            return original_write(records)
        with patch.object(audio, "transcribe_existing_audio", return_value=self.transcription) as asr, \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "恢复", "tags": []}, None)):
            with patch.object(self.store, "_write", side_effect=fail_final_states):
                task = self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
                self.wait()
            self.assertEqual(len(notes.read_notes()), 1)
            self.assertEqual(self.store.get("audio-owner", self.conversation, task["task_id"])["status"], "interrupted")
            self.store.start("audio-owner", self.conversation, retry_task_id=task["task_id"])
            self.wait()
            self.assertEqual(asr.call_count, 1)
        self.assertEqual(len(notes.read_notes()), 1)
        self.assertEqual(self.store.get("audio-owner", self.conversation, task["task_id"])["status"], "completed")

    def test_cleanup_rechecks_bound_upload_after_stale_cleanup_preview(self):
        from routes.audio_routes import audio_bp
        from services.audio_cleanup_service import candidates
        from utils.config import UPLOAD_FOLDER
        self.app.register_blueprint(audio_bp)
        old_time = time.time() - 7200
        os.utime(self.audio_path, (old_time, old_time))
        empty_tasks = SimpleNamespace(list_owned=lambda _owner: [])
        with patch("services.audio_cleanup_service.get_processing_task_service", return_value=empty_tasks):
            before = candidates("audio-owner", UPLOAD_FOLDER, AUDIO_OUTPUT_FOLDER, DATA_FILE)
            approved = [item for item in before if item["path"] == self.reference]
            self.assertEqual(len(approved), 1)
            self.uploaded()
            after = candidates("audio-owner", UPLOAD_FOLDER, AUDIO_OUTPUT_FOLDER, DATA_FILE)
            self.assertNotIn(self.reference, [item["path"] for item in after])
            client = self.app.test_client()
            with client.session_transaction() as value:
                value.update(user_id="audio-owner", username="audio-owner")
            cleaned = client.post("/api/audio/cleanup-unused", json={"files": approved})
        self.assertEqual(cleaned.status_code, 200)
        self.assertEqual(cleaned.get_json()["data"]["deleted_count"], 0)
        self.assertTrue(self.audio_path.is_file())

    def test_metadata_failure_does_not_save_and_retry_reuses_transcription(self):
        uploaded = self.uploaded()
        with patch.object(audio, "transcribe_existing_audio", return_value=self.transcription), \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "未命名笔记", "tags": []}, "sensitive provider details")):
            task = self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
            self.wait()
        result = self.store.get("audio-owner", self.conversation, task["task_id"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "AUDIO_METADATA_FAILED")
        self.assertIn("标题和标签生成失败", result["error"])
        self.assertEqual(notes.read_notes(), [])
        self.assertNotIn("sensitive", self.store.path.read_text(encoding="utf-8"))
        with patch.object(audio, "transcribe_existing_audio") as asr, \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "恢复", "tags": ["课堂"]}, None)):
            self.store.start("audio-owner", self.conversation, retry_task_id=task["task_id"])
            self.wait()
        asr.assert_not_called()
        self.assertEqual(len(notes.read_notes()), 1)
        self.assertEqual(self.store.get("audio-owner", self.conversation, task["task_id"])["status"], "completed")

    def test_failed_note_write_reports_failure_and_retry_creates_only_one_note(self):
        uploaded = self.uploaded()
        with patch.object(audio, "transcribe_existing_audio", return_value=self.transcription), \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "课堂", "tags": []}, None)), \
                patch.object(notes, "write_notes", side_effect=OSError("private disk details")):
            task = self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
            self.wait()
        failed = self.store.get("audio-owner", self.conversation, task["task_id"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_code"], "AUDIO_SAVE_FAILED")
        self.assertIn("本地存储", failed["error"])
        self.assertNotIn("private", failed["error"])
        self.assertEqual(notes.read_notes(), [])
        with patch.object(audio, "transcribe_existing_audio") as asr, \
                patch("services.one_click_note_service.safe_metadata", return_value=({"title": "课堂", "tags": []}, None)):
            self.store.start("audio-owner", self.conversation, retry_task_id=task["task_id"])
            self.wait()
        asr.assert_not_called()
        self.assertEqual(len(notes.read_notes()), 1)

    def test_empty_transcription_and_safe_asr_errors_are_not_success(self):
        for transcript, error in (({"transcript": ""}, None), (None, audio.BcutASRError("转写服务请求超时"))):
            uploaded = self.uploaded()
            with patch.object(audio, "transcribe_existing_audio", return_value=transcript, side_effect=error):
                task = self.store.start("audio-owner", self.conversation, uploaded["audio_id"])
                self.wait()
            failed = self.store.get("audio-owner", self.conversation, task["task_id"])
            self.assertEqual(failed["status"], "failed")
            self.assertIn("超时" if error else "未识别", failed["error"])
        self.assertEqual(notes.read_notes(), [])

    def test_cleanup_cannot_miss_note_during_pending_to_completed_reference_handoff(self):
        from services.audio_cleanup_service import candidates
        from utils.config import UPLOAD_FOLDER
        self.uploaded()
        old_time = time.time() - 7200
        os.utime(self.audio_path, (old_time, old_time))
        def finish_between_snapshots(_owner):
            # candidates formerly read Notes, then task state, then pending
            # audio refs. Finish here to reproduce both independent snapshots
            # missing the reference during its handoff from job to Note.
            created, error = notes.create_note({
                "title": "并发完成", "content": "已保存的转写", "audio_filename": self.reference,
            })
            self.assertIsNone(error)
            with self.store._lock:
                records = self.store._read()
                records[0].update(status="completed", note_id=created["id"])
                self.store._write(records)
            return []
        tasks = SimpleNamespace(list_owned=finish_between_snapshots)
        with patch("services.audio_cleanup_service.get_processing_task_service", return_value=tasks):
            found = candidates("audio-owner", UPLOAD_FOLDER, AUDIO_OUTPUT_FOLDER, DATA_FILE)
        self.assertNotIn(self.reference, [item["path"] for item in found])
        self.assertTrue(self.audio_path.is_file())


if __name__ == "__main__":
    unittest.main()
