import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from utils.file_utils import delete_output_artifacts


class ArtifactRouteAuthorizationTests(unittest.TestCase):
    def setUp(self):
        import app as app_module

        self.workspace = tempfile.TemporaryDirectory()
        self.output_root = Path(self.workspace.name) / "outputs"
        self.app = app_module.create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="artifact-route-test")

    def tearDown(self):
        self.workspace.cleanup()

    def authenticated_client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = user_id
            session["username"] = user_id
        return client

    def test_output_artifacts_are_only_served_to_the_owning_user(self):
        path = self.output_root / "users" / "owner" / "task" / "transcript.srt"
        path.parent.mkdir(parents=True)
        path.write_text("字幕", encoding="utf-8")

        with patch("routes.pages.AUDIO_OUTPUT_FOLDER", self.output_root):
            owner_response = self.authenticated_client("owner").get("/outputs/users/owner/task/transcript.srt")
            other_response = self.authenticated_client("other").get("/outputs/users/owner/task/transcript.srt")
            anonymous_response = self.app.test_client().get("/outputs/users/owner/task/transcript.srt")

        try:
            self.assertEqual(owner_response.status_code, 200)
            self.assertEqual(other_response.status_code, 403)
            self.assertEqual(anonymous_response.status_code, 401)
        finally:
            owner_response.close()
            other_response.close()
            anonymous_response.close()

    def test_output_cleanup_removes_only_referenced_artifact_files(self):
        task_dir = self.output_root / "users" / "owner" / "task"
        task_dir.mkdir(parents=True)
        for name in ("audio.wav", "transcript.txt", "transcript.srt"):
            (task_dir / name).write_text(name, encoding="utf-8")

        with patch("utils.file_utils.AUDIO_OUTPUT_FOLDER", self.output_root):
            deleted = delete_output_artifacts(
                "owner",
                "users/owner/task/audio.wav",
                "users/owner/task/transcript.txt",
                "users/owner/task/transcript.srt",
            )

        self.assertEqual(deleted, 3)
        self.assertFalse(any(task_dir.iterdir()))

    def test_owner_scoped_resolver_rejects_other_user_and_symlink_references(self):
        from services.artifact_service import ArtifactAccessError, owned_artifact_path

        owner_file = self.output_root / "users" / "owner" / "task" / "audio.wav"
        other_file = self.output_root / "users" / "other" / "task" / "audio.wav"
        owner_file.parent.mkdir(parents=True)
        other_file.parent.mkdir(parents=True)
        owner_file.write_bytes(b"owner")
        other_file.write_bytes(b"other")

        self.assertEqual(
            owned_artifact_path(self.output_root, "owner", "users/owner/task/audio.wav"),
            owner_file.resolve(),
        )
        for reference in (
            "users/other/task/audio.wav",
            "../users/owner/task/audio.wav",
            "%2e%2e/users/owner/task/audio.wav",
            "users\\other\\task\\audio.wav",
        ):
            with self.assertRaises(ArtifactAccessError):
                owned_artifact_path(self.output_root, "owner", reference)

        link = self.output_root / "users" / "owner" / "task" / "linked.wav"
        try:
            link.symlink_to(other_file)
        except OSError:
            self.skipTest("当前 Windows 环境不允许创建测试符号链接")
        with self.assertRaises(ArtifactAccessError):
            owned_artifact_path(self.output_root, "owner", "users/owner/task/linked.wav")


if __name__ == "__main__":
    unittest.main()
