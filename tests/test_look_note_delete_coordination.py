import json
import tempfile
import unittest
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from unittest.mock import patch

from services.note_service import LookNoteDeleteError, delete_look_note


class _Lease:
    def __init__(self):
        self.released = False

    def release(self):
        self.released = True


class _Registry:
    def __init__(self, occupied=False):
        self.occupied = occupied
        self.lease = _Lease()

    def try_acquire(self, _key):
        return None if self.occupied else self.lease

    def key(self, identity):
        return tuple(identity[key] for key in ("owner_user_id", "account_id", "course_id", "lecture_id"))


class LookNoteDeleteCoordinationTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.root = Path(self.workspace.name)
        self.notes_file = self.root / "notes.json"
        self.note = {
            "id": "look-note", "user_id": "alice", "note_state": "active", "source_type": "look",
            "title": "Lecture", "source": {"account_id": "account", "course_id": "course", "lecture_id": "lecture"},
        }
        self.notes_file.write_text(json.dumps([self.note]), encoding="utf-8")
        self.manager = SimpleNamespace(_lock=RLock(), get_owned_account=lambda _owner, account: {"id": account})
        self.tasks = SimpleNamespace(_lock=RLock(), list_owned=lambda _owner: [])
        self.cache = SimpleNamespace(
            update_lecture_note_state=lambda *_args, **_kwargs: None,
            invalidate_lecture_state=lambda *_args, **_kwargs: None,
        )
        self.registry = _Registry()
        self.look_processing = SimpleNamespace(registry=self.registry, key=self.registry.key)
        self.resources = patch("services.note_service._look_delete_resources", side_effect=self._resources)
        self.resources.start()
        self.addCleanup(self.resources.stop)
        self.patches = [
            patch("services.note_service.DATA_FILE", self.notes_file),
            patch("services.tongji_account_service.get_tongji_account_service", new=lambda: self.manager),
            patch("services.processing_task_runtime.get_processing_task_service", new=lambda: self.tasks),
            patch("services.look_cache_service.get_look_cache_service", new=lambda: self.cache),
            patch("routes.look_routes._lecture_processing", self.look_processing),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _resources(self, owner_user_id, note_id, *, check_tasks=True, verify_access=True):
        notes = json.loads(self.notes_file.read_text(encoding="utf-8"))
        note = next(item for item in notes if item["id"] == note_id and item["user_id"] == owner_user_id)
        if note.get("note_state") == "deleted":
            raise LookNoteDeleteError("笔记已删除，请重新查询状态")
        identity = {"owner_user_id": owner_user_id, **note["source"]}
        snapshot = {"note_hash": "note", "manifest_hash": "manifest", "source": dict(note["source"]),
                    "title": note["title"], "course_name": "course", "lecture_name": "lecture"}
        return notes, note, identity, snapshot

    def test_live_permission_check_does_not_hold_note_lock(self):
        import threading
        from services.note_service import _note_mutation_lock
        def resources(*args, **kwargs):
            if kwargs.get("verify_access", True):
                acquired = threading.Event()
                def enter():
                    with _note_mutation_lock:
                        acquired.set()
                worker = threading.Thread(target=enter)
                worker.start()
                try:
                    self.assertTrue(acquired.wait(timeout=2), "Look permission request held Note lock")
                finally:
                    worker.join(timeout=3)
            return self._resources(*args, **kwargs)
        with patch("services.note_service._look_delete_resources", side_effect=resources):
            self.assertEqual(delete_look_note("alice", "look-note")["note_state"], "deleted")

    def read_notes(self):
        return json.loads(self.notes_file.read_text(encoding="utf-8"))

    def test_idle_lecture_deletes_once_and_keeps_tombstone(self):
        result = delete_look_note("alice", "look-note")
        self.assertEqual(result["note_state"], "deleted")
        self.assertEqual(self.read_notes()[0]["note_state"], "deleted")
        self.assertTrue(self.registry.lease.released)

    def test_queued_task_rejects_delete_before_note_write(self):
        self.tasks.list_owned = lambda _owner: [{"source": self.note["source"], "status": "queued"}]
        with self.assertRaisesRegex(LookNoteDeleteError, "活跃任务"):
            delete_look_note("alice", "look-note")
        self.assertEqual(self.read_notes(), [self.note])

    def test_running_task_rejects_delete_before_note_write(self):
        self.tasks.list_owned = lambda _owner: [{"source": self.note["source"], "status": "running"}]
        with self.assertRaisesRegex(LookNoteDeleteError, "活跃任务"):
            delete_look_note("alice", "look-note")
        self.assertEqual(self.read_notes(), [self.note])

    def test_occupied_lecture_lease_rejects_delete(self):
        self.registry.occupied = True
        with self.assertRaisesRegex(LookNoteDeleteError, "正在处理"):
            delete_look_note("alice", "look-note")
        self.assertEqual(self.read_notes(), [self.note])

    def test_note_write_failure_does_not_report_success_or_create_tombstone(self):
        with patch("services.note_service.write_json_list", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                delete_look_note("alice", "look-note")
        self.assertEqual(self.read_notes(), [self.note])

    def test_cache_failure_returns_warning_after_authoritative_tombstone(self):
        self.cache.update_lecture_note_state = lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("cache down"))
        self.cache.invalidate_lecture_state = lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("cache down"))
        result = delete_look_note("alice", "look-note")
        self.assertIn("cache_warning", result)
        self.assertEqual(self.read_notes()[0]["note_state"], "deleted")

    def test_repeated_delete_is_idempotent_without_new_tombstone(self):
        first = delete_look_note("alice", "look-note")
        snapshot = self.read_notes()
        self.assertIsNone(delete_look_note("alice", "look-note"))
        self.assertEqual(self.read_notes(), snapshot)
        self.assertEqual(first["deletion_token"], snapshot[0]["deletion_token"])


if __name__ == "__main__":
    unittest.main()
