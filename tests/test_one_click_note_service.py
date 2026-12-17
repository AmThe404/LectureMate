import unittest
from unittest.mock import patch

from services.one_click_note_service import save_one_click_note


class OneClickNoteArtifactTests(unittest.TestCase):
    def test_strict_metadata_failure_stops_before_persistence(self):
        with patch("services.one_click_note_service.ai_service.generate_metadata", side_effect=RuntimeError("private provider details")), \
                patch("services.one_click_note_service.create_note") as create:
            result = save_one_click_note({"content": "课堂正文"}, require_metadata=True)
        self.assertFalse(result["success"])
        self.assertEqual(result["data"]["code"], "AUDIO_METADATA_FAILED")
        self.assertNotIn("private", str(result))
        create.assert_not_called()

    def test_ordinary_save_keeps_existing_metadata_degradation_contract(self):
        created = {"id": "note-1", "title": "未命名笔记", "tags": []}
        with patch("services.one_click_note_service.ai_service.generate_metadata", side_effect=RuntimeError("unavailable")), \
                patch("services.one_click_note_service.create_note", return_value=(created, None)):
            result = save_one_click_note({"content": "课堂正文"})
        self.assertTrue(result["success"])
        self.assertFalse(result["data"]["metadata_generated"])

    def test_persists_artifacts_supplied_by_an_existing_transcription(self):
        payload = {
            "content": "课堂内容",
            "audio_filename": "users/student/look/task/audio.wav",
            "artifacts": {"transcript_txt": "users/student/look/task/transcript.txt", "transcript_srt": "users/student/look/task/transcript.srt", "transcript_json": "users/student/look/task/transcript.json", "timeline": "", "slides_index": ""},
        }
        created = {"id": "note-1", "title": "课堂", "tags": [], "created_at": "now"}

        with patch("services.one_click_note_service.safe_metadata", return_value=({"title": "课堂", "tags": []}, None)), patch(
            "services.one_click_note_service.create_note", return_value=(created, None)
        ) as create_note:
            result = save_one_click_note(payload)

        self.assertTrue(result["success"])
        saved = create_note.call_args.args[0]
        self.assertEqual(saved["artifacts"], payload["artifacts"])
        self.assertNotIn("transcript", saved)


if __name__ == "__main__":
    unittest.main()
