import tempfile
import unittest
from pathlib import Path

from services.lecture_manifest_service import (
    ManifestValidationError,
    complete_attempt,
    create_attempt,
    promote_staging_generation,
    read_manifest,
    write_manifest,
)


IDENTITY = {
    "owner_user_id": "owner",
    "account_id": "account",
    "course_id": "course",
    "lecture_id": "lecture",
}


class LectureManifestServiceTests(unittest.TestCase):
    def test_explicit_regeneration_is_fresh_but_matching_retry_reuses_attempt(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            first = create_attempt(root, IDENTITY, operation="regenerate")
            retry = create_attempt(root, IDENTITY, operation="regenerate", retry_run_id=first["run_id"])
            fresh = create_attempt(root, IDENTITY, operation="regenerate")
            reprocess = create_attempt(root, IDENTITY, operation="reprocess", retry_run_id=fresh["run_id"])
        self.assertEqual(retry["run_id"], first["run_id"])
        self.assertEqual(retry["operation"], "regenerate")
        self.assertNotEqual(fresh["run_id"], first["run_id"])
        self.assertNotEqual(reprocess["run_id"], fresh["run_id"])

    def test_force_attempt_failure_keeps_the_previous_active_result(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"
            first = create_attempt(root, IDENTITY)
            complete_attempt(root, first, {"transcript_txt": {"path": "transcript.txt", "bytes": 1}}, "note-1")
            force = create_attempt(root, IDENTITY, force=True)
            force["status"] = "failed"
            force["error"] = {"code": "PROCESSING_FAILED", "message": "处理失败，请重试"}
            write_manifest(root, {**read_manifest(root, IDENTITY), "latest_attempt": force})

            manifest = read_manifest(root, IDENTITY)

        self.assertEqual(manifest["latest_attempt"]["status"], "failed")
        self.assertEqual(manifest["active_result"]["run_id"], first["run_id"])
        self.assertEqual(manifest["active_result"]["note_id"], "note-1")

    def test_promote_staging_only_accepts_the_matching_run_id(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"
            attempt = create_attempt(root, IDENTITY)
            staging = root / ".staging" / attempt["run_id"]
            staging.mkdir(parents=True)
            staging.joinpath("transcript.txt").write_text("内容", encoding="utf-8")

            generation = promote_staging_generation(root, attempt["run_id"])

            self.assertEqual(generation, root / "generations" / attempt["run_id"])
            self.assertTrue(generation.joinpath("transcript.txt").is_file())
            self.assertFalse(staging.exists())
            with self.assertRaises(ManifestValidationError):
                promote_staging_generation(root, "other-run")

    def test_rejects_manifest_for_a_different_identity(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"
            create_attempt(root, IDENTITY)
            with self.assertRaises(ManifestValidationError):
                read_manifest(root, {**IDENTITY, "account_id": "other"})


if __name__ == "__main__":
    unittest.main()
