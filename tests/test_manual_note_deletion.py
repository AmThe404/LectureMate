import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.audio_file_lock import audio_file_lock
from services.note_service import ManualNoteDeleteError, delete_manual_note, recover_manual_note_deletions


class ManualNoteDeletionTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.root = Path(self.workspace.name)
        self.notes = self.root / "notes.json"
        self.notes.write_text("[]", encoding="utf-8")
        self.uploads = self.root / "uploads"
        self.outputs = self.root / "outputs"
        self.patches = patch.multiple(
            "services.note_service",
            DATA_FILE=self.notes,
            UPLOAD_FOLDER=self.uploads,
            AUDIO_OUTPUT_FOLDER=self.outputs,
        )
        self.patches.start()
        self.addCleanup(self.patches.stop)
        self.addCleanup(self.workspace.cleanup)

    def write_notes(self, notes):
        self.notes.write_text(json.dumps(notes, ensure_ascii=False), encoding="utf-8")

    def read_notes(self):
        return json.loads(self.notes.read_text(encoding="utf-8"))

    def make_audio(self, reference="users/alice/recording.wav"):
        path = self.outputs / reference
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"audio")
        return path

    def test_deletes_latest_note_without_dropping_unrelated_notes(self):
        audio = self.make_audio()
        self.write_notes([
            {"id": "target", "user_id": "alice", "source_type": "manual", "audio_filename": "users/alice/recording.wav"},
            {"id": "other", "user_id": "alice", "source_type": "manual", "content": "keep"},
        ])

        result = delete_manual_note("alice", "target")

        self.assertFalse(audio.exists())
        self.assertEqual([item["id"] for item in self.read_notes()], ["other"])
        self.assertFalse((self.root / "note_deletion_intents.json").exists())
        self.assertFalse(result["cleanup_pending"])

    def test_shared_audio_remains_until_last_note_is_deleted(self):
        audio = self.make_audio()
        shared = "users/alice/recording.wav"
        self.write_notes([
            {"id": "first", "user_id": "alice", "source_type": "manual", "audio_filename": shared},
            {"id": "second", "user_id": "alice", "source_type": "manual", "audio_filename": shared},
        ])

        delete_manual_note("alice", "first")
        self.assertTrue(audio.exists())
        delete_manual_note("alice", "second")
        self.assertFalse(audio.exists())

    def test_note_artifacts_are_cleaned_after_note_commit(self):
        transcript = self.make_audio("users/alice/task/transcript.txt")
        subtitles = self.make_audio("users/alice/task/transcript.srt")
        self.write_notes([{"id": "target", "user_id": "alice", "source_type": "manual",
                           "artifacts": {"transcript_txt": "users/alice/task/transcript.txt",
                                          "transcript_srt": "users/alice/task/transcript.srt"}}])

        delete_manual_note("alice", "target")

        self.assertFalse(transcript.exists())
        self.assertFalse(subtitles.exists())

    def test_json_write_failure_does_not_delete_files_or_note(self):
        audio = self.make_audio()
        self.write_notes([{"id": "target", "user_id": "alice", "source_type": "manual",
                           "audio_filename": "users/alice/recording.wav"}])
        original = __import__("services.note_service", fromlist=["write_json_list"]).write_json_list

        def fail_note_write(path, value):
            if Path(path) == self.notes:
                raise OSError("simulated notes write failure")
            return original(path, value)

        with patch("services.note_service.write_json_list", side_effect=fail_note_write):
            with self.assertRaises(OSError):
                delete_manual_note("alice", "target")

        self.assertTrue(audio.exists())
        self.assertEqual(self.read_notes()[0]["id"], "target")

    def test_transcription_lock_blocks_delete_without_changing_note(self):
        audio = self.make_audio()
        self.write_notes([{"id": "target", "user_id": "alice", "source_type": "manual",
                           "audio_filename": "users/alice/recording.wav"}])
        with audio_file_lock(audio):
            with self.assertRaisesRegex(ManualNoteDeleteError, "正在"):
                delete_manual_note("alice", "target")
        self.assertTrue(audio.exists())
        self.assertEqual(self.read_notes()[0]["id"], "target")

    def test_cleanup_failure_is_recoverable_after_note_commit(self):
        audio = self.make_audio()
        self.write_notes([{"id": "target", "user_id": "alice", "source_type": "manual",
                           "audio_filename": "users/alice/recording.wav"}])
        original_unlink = Path.unlink

        def fail_once(path, missing_ok=False):
            if path == audio:
                raise OSError("simulated cleanup failure")
            return original_unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", fail_once):
            result = delete_manual_note("alice", "target")
        self.assertTrue(result["cleanup_pending"])
        self.assertFalse(self.read_notes())
        self.assertTrue(audio.exists())
        self.assertTrue((self.root / "note_deletion_intents.json").exists())

        recover_manual_note_deletions()
        self.assertFalse(audio.exists())
        self.assertFalse((self.root / "note_deletion_intents.json").exists())

    def test_repeated_delete_returns_not_found_without_touching_other_notes(self):
        self.write_notes([{"id": "other", "user_id": "alice", "source_type": "manual"}])
        with self.assertRaisesRegex(ManualNoteDeleteError, "未找到"):
            delete_manual_note("alice", "missing")
        self.assertEqual(self.read_notes()[0]["id"], "other")


if __name__ == "__main__":
    unittest.main()
