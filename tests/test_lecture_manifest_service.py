import tempfile
import unittest
from pathlib import Path

from services.lecture_manifest_service import (
    ManifestValidationError,
    complete_attempt,
    create_attempt,
    promote_staging_generation,
    read_manifest,
    update_attempt,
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


    def test_ordinary_process_reuses_failed_attempt_with_pending_recovery(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            first = create_attempt(root, IDENTITY)
            update_attempt(root, IDENTITY, first, status="failed", stage="asr",
                           recovery={"schema_version": 1, "identity": IDENTITY, "submission": "unknown"})
            reused = create_attempt(root, IDENTITY)
            fresh = create_attempt(root, IDENTITY, operation="reprocess")
            self.assertEqual(reused["run_id"], first["run_id"])
            self.assertEqual(reused["status"], "failed")
            self.assertNotEqual(fresh["run_id"], first["run_id"])

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"
            attempt = create_attempt(root, IDENTITY)
            update_attempt(root, IDENTITY, attempt, status="failed", stage="asr")
            replacement = create_attempt(root, IDENTITY)
            self.assertNotEqual(replacement["run_id"], attempt["run_id"])

    def test_ordinary_process_reuses_failed_reprocess_run_with_pending_recovery(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            reprocess = create_attempt(root, IDENTITY, operation="reprocess")
            update_attempt(root, IDENTITY, reprocess, status="failed", stage="asr",
                           recovery={"schema_version": 1, "identity": IDENTITY, "run_id": reprocess["run_id"],
                                     "submission": "unknown"})
            reused = create_attempt(root, IDENTITY)
            retried = create_attempt(root, IDENTITY, retry_run_id=reprocess["run_id"])
            fresh = create_attempt(root, IDENTITY, operation="reprocess")
            self.assertEqual((reused["run_id"], reused["operation"]), (reprocess["run_id"], "reprocess"))
            self.assertEqual(retried["run_id"], reprocess["run_id"])
            self.assertNotEqual(fresh["run_id"], reprocess["run_id"])

    def test_ordinary_process_task_retry_continues_reprocess_run_after_partial(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            reprocess = create_attempt(root, IDENTITY, operation="reprocess")
            update_attempt(root, IDENTITY, reprocess, status="partial", stage="notes")
            retried = create_attempt(root, IDENTITY, operation="process", retry_run_id=reprocess["run_id"])
            fresh = create_attempt(root, IDENTITY, operation="reprocess")
            self.assertEqual((retried["run_id"], retried["operation"]),
                             (reprocess["run_id"], "reprocess"))
            self.assertNotEqual(fresh["run_id"], reprocess["run_id"])

    def test_ordinary_process_reuses_interrupted_reprocess_submission(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            interrupted = create_attempt(root, IDENTITY, operation="reprocess")
            update_attempt(root, IDENTITY, interrupted, status="interrupted", stage="asr",
                           recovery={"schema_version": 1, "identity": IDENTITY, "run_id": interrupted["run_id"],
                                     "submission": "submitting"})
            reused = create_attempt(root, IDENTITY)
            retried = create_attempt(root, IDENTITY, retry_run_id=interrupted["run_id"])
            fresh = create_attempt(root, IDENTITY, operation="reprocess")
            self.assertEqual((reused["run_id"], reused["operation"]), (interrupted["run_id"], "reprocess"))
            self.assertEqual(retried["run_id"], interrupted["run_id"])
            self.assertNotEqual(fresh["run_id"], interrupted["run_id"])

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            audio_only = create_attempt(root, IDENTITY, operation="reprocess")
            update_attempt(root, IDENTITY, audio_only, status="interrupted", stage="asr",
                           recovery={"schema_version": 1, "identity": IDENTITY, "run_id": audio_only["run_id"],
                                     "audio": {"path": "temp/audio.mp3", "bytes": 1024}})
            restarted = create_attempt(root, IDENTITY)
            self.assertNotEqual(restarted["run_id"], audio_only["run_id"])
            self.assertEqual(restarted["operation"], "process")


if __name__ == "__main__":
    unittest.main()
