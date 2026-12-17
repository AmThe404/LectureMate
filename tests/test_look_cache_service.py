import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from services.look_cache_service import LookCacheService


class LookCacheServiceTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.service = LookCacheService(Path(self.workspace.name), ttl_seconds=600)

    def tearDown(self):
        self.workspace.cleanup()

    def test_saves_fresh_courses_and_isolates_accounts(self):
        self.service.save_courses("user-a", "account-a", [{"id": "a"}])
        self.service.save_courses("user-a", "account-b", [{"id": "b"}])
        self.service.save_courses("user-b", "account-a", [{"id": "other-user"}])

        first = self.service.get_courses_state("user-a", "account-a")
        second = self.service.get_courses_state("user-a", "account-b")
        other_user = self.service.get_courses_state("user-b", "account-a")

        self.assertEqual(first["courses"], [{"id": "a", "name": "", "teacher": ""}])
        self.assertFalse(first["cache"]["stale"])
        self.assertEqual(second["courses"], [{"id": "b", "name": "", "teacher": ""}])
        self.assertEqual(other_user["courses"], [{"id": "other-user", "name": "", "teacher": ""}])

    def test_persists_semester_selection_in_account_scoped_course_cache(self):
        self.service.save_courses("user-a", "account-a", [{"id": "a", "semester": {"id": "term-a"}}])
        self.assertTrue(self.service.save_semester_selection("user-a", "account-a", "term-a"))
        self.assertEqual(self.service.get_courses_state("user-a", "account-a")["semester_selection"], "term-a")
        self.assertEqual(self.service.get_courses_state("user-a", "account-b")["semester_selection"], "")

    def test_saves_lectures_by_course_without_signed_playback_urls(self):
        self.service.save_lectures("user-a", "account-a", "course-a", [{
            "id": "lecture-a", "title": "第一讲", "sequence_label": "2026-3-1",
            "has_replay": True, "playback_url": "https://media.example/a.mp4?signature=secret",
        }])
        self.service.save_lectures("user-a", "account-a", "course-b", [{"id": "lecture-b"}])

        first = self.service.get_lectures_state("user-a", "account-a", "course-a")
        second = self.service.get_lectures_state("user-a", "account-a", "course-b")

        self.assertEqual(first["lectures"], [{
            "id": "lecture-a", "title": "第一讲", "sequence_label": "2026-3-1",
            "is_listed": True, "period_label": "", "date": "", "date_source": "", "start_time": "", "end_time": "", "teacher": "", "replay_status": "", "has_replay": True,
        }])
        self.assertNotIn("playback_url", first["lectures"][0])
        self.assertEqual(second["lectures"], [{
            "id": "lecture-b", "title": "", "is_listed": True, "period_label": "", "sequence_label": "", "date": "",
            "date_source": "", "start_time": "", "end_time": "", "teacher": "", "replay_status": "", "has_replay": False,
        }])

    def test_expired_cache_remains_available_for_stale_while_revalidate(self):
        self.service.save_lectures("user-a", "account-a", "course-a", [{"id": "lecture-a"}])
        path = Path(self.workspace.name) / "user-a" / "account-a" / "lectures" / "course-a.json"
        snapshot = path.read_text(encoding="utf-8")
        expired = (datetime.now(timezone.utc) - timedelta(seconds=601)).isoformat()
        path.write_text(snapshot.replace('"fetched_at": "' + snapshot.split('"fetched_at": "', 1)[1].split('"', 1)[0], '"fetched_at": "' + expired), encoding="utf-8")

        state = self.service.get_lectures_state("user-a", "account-a", "course-a")

        self.assertEqual(state["lectures"][0]["id"], "lecture-a")
        self.assertTrue(state["cache"]["stale"])

    def test_invalid_cache_is_a_miss(self):
        path = Path(self.workspace.name) / "user-a" / "account-a" / "courses.json"
        path.parent.mkdir(parents=True)
        path.write_text("not json", encoding="utf-8")

        self.assertIsNone(self.service.get_courses_state("user-a", "account-a")["courses"])

    def test_old_lecture_metadata_cache_is_invalidated(self):
        self.service.save_lectures("user-a", "account-a", "course-a", [{"id": "lecture-a"}])
        path = Path(self.workspace.name) / "user-a" / "account-a" / "lectures" / "course-a.json"
        snapshot = path.read_text(encoding="utf-8").replace('"version": 7', '"version": 6')
        path.write_text(snapshot, encoding="utf-8")

        state = self.service.get_lectures_state("user-a", "account-a", "course-a")

        self.assertIsNone(state["lectures"])
        self.assertFalse(state["cache"]["hit"])

    def test_structured_time_survives_cache_and_remains_account_scoped(self):
        item = {"id": "lecture-a", "title": "2026-10-10第5-6节", "period_label": "5-6",
                "date": "2026-10-10",
                "date_source": "class_begin", "sequence_label": "2026-10-2",
                "start_time": "13:30:42", "end_time": "14:15:42"}
        self.service.save_lectures("user-a", "account-a", "course-a", [item])
        stored = self.service.get_lectures_state("user-a", "account-a", "course-a")["lectures"][0]
        self.assertEqual({key: stored[key] for key in item}, item)
        self.assertIsNone(self.service.get_lectures_state("user-a", "account-b", "course-a")["lectures"])
        self.assertIsNone(self.service.get_lectures_state("user-b", "account-a", "course-a")["lectures"])

    def test_unlisted_lecture_remains_in_owner_scoped_cache(self):
        self.service.save_lectures("user-a", "account-a", "course-a", [
            {"id": "withdrawn", "is_listed": False}, {"id": "available", "is_listed": True},
        ])
        stored = self.service.get_lectures_state("user-a", "account-a", "course-a")["lectures"]
        self.assertEqual([(item["id"], item["is_listed"]) for item in stored],
                         [("withdrawn", False), ("available", True)])

    def test_incremental_lecture_state_is_small_and_idempotent(self):
        self.service.save_lectures("user-a", "account-a", "course-a", [{"id": "lecture-a"}])
        state = {"status": "completed", "note_status": "active", "note_id": "note-a", "active_generation_id": "run-a"}
        self.assertTrue(self.service.update_lecture_state("user-a", "account-a", "course-a", "lecture-a", state))
        self.assertFalse(self.service.update_lecture_state("user-a", "account-a", "course-a", "lecture-a", state))
        stored = self.service.get_lecture_states("user-a", "account-a", "course-a")["states"]["lecture-a"]
        self.assertEqual(stored["note_status"], "active")
        self.assertEqual(stored["active_generation_id"], "run-a")
        self.assertNotIn("notes", stored)

    def test_newer_revision_cannot_be_overwritten_by_old_response(self):
        self.service.save_lectures("user-a", "account-a", "course-a", [{"id": "lecture-a"}])
        self.assertTrue(self.service.update_lecture_state(
            "user-a", "account-a", "course-a", "lecture-a", {"status": "running"}, revision=2,
        ))
        self.assertFalse(self.service.update_lecture_state(
            "user-a", "account-a", "course-a", "lecture-a", {"status": "queued"}, revision=1,
        ))
        self.assertEqual(
            self.service.get_lecture_states("user-a", "account-a", "course-a")["states"]["lecture-a"]["status"],
            "running",
        )

    def test_delayed_run_projection_cannot_overwrite_current_task(self):
        self.service.save_lectures("user-a", "account-a", "course-a", [{"id": "lecture-a"}])
        args = ("user-a", "account-a", "course-a", "lecture-a")
        self.service.update_lecture_state(*args, {"task": {"run_id": "new-run"}, "stage": "asr"})
        self.assertFalse(self.service.update_lecture_state(
            *args, {"stage": "analysis", "resume_available": True}, expected_run_id="old-run"))
        state = self.service.get_lecture_states(*args[:3])["states"]["lecture-a"]
        self.assertEqual(state["stage"], "asr")
        self.assertNotIn("resume_available", state)
        self.assertFalse(self.service.invalidate_lecture_state(*args, expected_revision=0))
        self.assertFalse(self.service.invalidate_lecture_state(*args, expected_run_id="old-run"))
        self.assertIn("lecture-a", self.service.get_lecture_states(*args[:3])["states"])
        self.service.update_lecture_state(*args, {"task": {"id": "new-task", "run_id": None, "status": "queued"}})
        self.assertFalse(self.service.update_lecture_state(*args, {"stage": "analysis"}, expected_run_id="old-run"))
