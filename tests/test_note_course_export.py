import io
import json
import os
import tempfile
import unittest
import zipfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch

from app import create_app


class NoteCourseExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.note = {
            "id": "note-1", "user_id": "student", "source_type": "look", "note_state": "active",
            "source": {"account_id": "account-1", "course_id": "course-1", "lecture_id": "lecture-1",
                       "course_name": 'AI:时代/软件?工程', "lecture_name": '第3*次课'},
        }
        self.identity = {"owner_user_id": "student", "account_id": "account-1", "course_id": "course-1", "lecture_id": "lecture-1"}
        self.generation = self.root / "generations" / "run-1"
        self.generation.mkdir(parents=True)
        self.files = {
            "transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt",
            "transcript_json": "transcript.json", "timeline": "timeline.txt",
            "notes": "notes.md", "analysis": "lecture_analysis.json",
        }
        for key, name in self.files.items():
            value = json.dumps(self.identity) if key == "transcript_json" else json.dumps({"status": "success"}) if key == "analysis" else "content " + name
            (self.generation / name).write_text(value, encoding="utf-8")
        (self.generation / "slides").mkdir()
        (self.generation / "slides" / "status.json").write_text('{"status":"completed","count":1}', encoding="utf-8")
        (self.generation / "slides" / "index.json").write_text('{"items":[{"filename":"slide.png"}]}', encoding="utf-8")
        (self.generation / "slides" / "slide.png").write_bytes(b"image")
        self.files["slides_index"] = "slides/index.json"
        self.write_manifest()
        self.app = create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="export-test")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = "student"
            session["username"] = "student"

    def write_manifest(self, *, note_id="note-1", identity=None, active=True):
        artifacts = {key: {"path": name, "bytes": (self.generation / name).stat().st_size} for key, name in self.files.items()}
        manifest = {"schema_version": 1, "identity": identity or self.identity, "latest_attempt": None,
                    "active_result": {"run_id": "run-1", "status": "completed", "note_id": note_id, "artifacts": artifacts} if active else None}
        (self.root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def export(self, note=None):
        expected_note = deepcopy(note or self.note)
        with patch("routes.note_routes.read_notes", return_value=[note or self.note]), patch(
            "routes.note_routes.new_account_output_dir", return_value=self.root
        ), patch("services.note_service.write_notes") as write_notes, patch(
            "services.lecture_pipeline.LecturePipeline.process", side_effect=AssertionError("pipeline invoked")
        ):
            before = (self.root / "manifest.json").read_bytes()
            response = self.client.get("/api/notes/note-1/export?format=zip")
            self.assertEqual((self.root / "manifest.json").read_bytes(), before)
            write_notes.assert_not_called()
            self.assertEqual(note or self.note, expected_note)
            return response

    def test_owned_note_exports_core_files_and_slides_without_persistent_zip(self):
        response = self.export()
        self.assertEqual(response.status_code, 200)
        self.assertIn(quote("AI_时代_软件_工程_第3_次课.zip"), response.headers["Content-Disposition"])
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            names = archive.namelist()
            for filename in [*self.files.values(), "slides/slide.png"]:
                self.assertIn("AI_时代_软件_工程_第3_次课/" + filename, names)
            for name in names:
                self.assertGreater(len(archive.read(name)), 0)
            for name in ("notes.md", "transcript.txt", "transcript.srt", "timeline.txt"):
                self.assertTrue(archive.read("AI_时代_软件_工程_第3_次课/" + name).decode("utf-8"))
            self.assertIsInstance(json.loads(archive.read("AI_时代_软件_工程_第3_次课/lecture_analysis.json")), dict)
        self.assertEqual(list(self.root.rglob("*.zip")), [])

    def test_missing_optional_slides_still_exports_core(self):
        del self.files["slides_index"]
        (self.generation / "slides" / "status.json").write_text('{"status":"skipped_no_slides","count":0}', encoding="utf-8")
        self.write_manifest()
        response = self.export()
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            self.assertFalse(any("slides/" in name for name in archive.namelist()))

    def test_missing_active_result_is_distinct_from_lost_artifacts(self):
        self.write_manifest(active=False)
        response = self.export()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["data"]["code"], "NO_ACTIVE_RESULT")
        self.write_manifest()
        (self.generation / "notes.md").unlink()
        response = self.export()
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.get_json()["data"]["code"], "ARTIFACT_MISSING")

    def test_missing_slide_image_or_transcript_identity_rejects_incomplete_export(self):
        (self.generation / "slides" / "slide.png").unlink()
        response = self.export()
        self.assertEqual(response.status_code, 410)
        (self.generation / "slides" / "slide.png").write_bytes(b"image")
        (self.generation / "transcript.json").write_text(json.dumps({**self.identity, "lecture_id": "other"}), encoding="utf-8")
        self.write_manifest()
        self.assertEqual(self.export().status_code, 410)

    def test_other_user_deleted_note_and_inconsistent_identity_are_rejected(self):
        self.assertEqual(self.export({**self.note, "user_id": "other"}).status_code, 404)
        self.assertEqual(self.export({**self.note, "note_state": "deleted"}).status_code, 404)
        self.write_manifest(note_id="other-note")
        self.assertNotEqual(self.export().status_code, 200)
        self.write_manifest(identity={**self.identity, "account_id": "other"})
        self.assertNotEqual(self.export().status_code, 200)
        self.write_manifest()
        self.assertNotEqual(self.export({**self.note, "source": {**self.note["source"], "lecture_id": "other"}}).status_code, 200)

    def test_anonymous_request_is_rejected(self):
        with self.client.session_transaction() as session:
            session.clear()
        self.assertIn(self.client.get("/api/notes/note-1/export?format=zip").status_code, (401, 403))


class NoteFileExportTests(unittest.TestCase):
    def test_same_title_same_second_exports_are_isolated_across_users(self):
        with tempfile.TemporaryDirectory() as workspace:
            export_root = Path(workspace) / "exports"
            export_root.mkdir()
            unrelated = export_root / "old-export.txt"
            unrelated.write_text("do not delete", encoding="utf-8")
            os.utime(unrelated, (datetime(2020, 1, 1).timestamp(),) * 2)
            app = create_app()
            app.config.update(TESTING=True, SECRET_KEY="export-test")
            notes = [
                {"id": "note-a", "user_id": "user-a", "title": "Shared title", "content": "private A"},
                {"id": "note-b", "user_id": "user-b", "title": "Shared title", "content": "private B"},
            ]
            clients = [app.test_client(), app.test_client()]
            for client, user_id in zip(clients, ("user-a", "user-b")):
                with client.session_transaction() as session:
                    session["user_id"] = user_id
                    session["username"] = user_id

            def fake_document(note, path):
                Path(path).write_bytes(note["content"].encode("utf-8"))

            with patch("routes.note_routes.read_notes", return_value=notes), patch(
                "services.export_service.EXPORTS_FOLDER", export_root
            ), patch("services.export_service.datetime") as clock, patch(
                "routes.note_routes.create_pdf_export", side_effect=fake_document
            ), patch("routes.note_routes.create_docx_export", side_effect=fake_document):
                clock.now.return_value = datetime(2026, 10, 5, 12, 0, 0)
                for extension in ("txt", "pdf", "docx"):
                    with self.subTest(extension=extension):
                        first = clients[0].get(f"/api/notes/note-a/export?format={extension}", buffered=False)
                        try:
                            second = clients[1].get(f"/api/notes/note-b/export?format={extension}", buffered=False)
                            try:
                                self.assertEqual((first.status_code, second.status_code), (200, 200))
                                filename = f"Shared_title_20261005_120000.{extension}"
                                self.assertIn(filename, first.headers["Content-Disposition"])
                                self.assertIn(filename, second.headers["Content-Disposition"])
                                paths = list(export_root.glob(f"*.{extension}"))
                                self.assertEqual(len([path for path in paths if path != unrelated]), 2)
                                self.assertTrue(unrelated.exists())
                                self.assertEqual(first.data.count(b"private A"), 1)
                                self.assertNotIn(b"private B", first.data)
                                self.assertEqual(second.data.count(b"private B"), 1)
                                self.assertNotIn(b"private A", second.data)
                            finally:
                                second.close()
                        finally:
                            first.close()
                        self.assertTrue(unrelated.exists())
                        self.assertFalse(any(path.exists() for path in paths if path != unrelated))


if __name__ == "__main__":
    unittest.main()
