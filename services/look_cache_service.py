"""Disk-backed, non-sensitive cache for Look search terms and course metadata."""

import json
import logging
import shutil
from threading import RLock
from datetime import datetime, timezone
from pathlib import Path

from services.storage_service import write_json_object
from utils.config import LOOK_CACHE_FOLDER, LOOK_COURSE_CACHE_TTL


logger = logging.getLogger(__name__)


class LookCacheService:
    version = 7

    def __init__(self, root=None, ttl_seconds=None):
        self.root = Path(root or LOOK_CACHE_FOLDER)
        self.ttl_seconds = LOOK_COURSE_CACHE_TTL if ttl_seconds is None else int(ttl_seconds)
        self._lock = RLock()

    def _account_dir(self, owner_user_id, account_id):
        return self.root / str(owner_user_id) / str(account_id)

    def _courses_path(self, owner_user_id, account_id):
        return self._account_dir(owner_user_id, account_id) / "courses.json"

    def _lectures_path(self, owner_user_id, account_id, course_id):
        return self._account_dir(owner_user_id, account_id) / "lectures" / f"{course_id}.json"

    def get_courses_state(self, owner_user_id, account_id):
        return self._get_state(self._courses_path(owner_user_id, account_id), owner_user_id, account_id, "courses")

    def get_search_terms(self, owner_user_id, account_id):
        path = self._account_dir(owner_user_id, account_id) / "search_terms.json"
        state = self._get_state(path, owner_user_id, account_id, "terms")
        return None if state["cache"]["stale"] else state["terms"]

    def save_search_terms(self, owner_user_id, account_id, terms):
        path = self._account_dir(owner_user_id, account_id) / "search_terms.json"
        return self._save_state(path, owner_user_id, account_id, "terms", terms)

    def get_review_summary(self, owner_user_id, account_id, course_id):
        path = self._account_dir(owner_user_id, account_id) / "review" / f"{course_id}.json"
        return self._get_state(path, owner_user_id, account_id, "review", course_id, items_type=dict)["review"]

    def save_review_summary(self, owner_user_id, account_id, course_id, result):
        path = self._account_dir(owner_user_id, account_id) / "review" / f"{course_id}.json"
        summary = {
            "revision": result["revision"],
            "has_outline": result["outline"] is not None,
            "lectures": [
                {"lecture_id": item["lecture_id"], "state": item["state"], "source_state": item.get("source_state")}
                for item in result["lectures"]
            ],
        }
        self._save_state(path, owner_user_id, account_id, "review", summary, course_id)

    def get_lectures_state(self, owner_user_id, account_id, course_id):
        return self._get_state(
            self._lectures_path(owner_user_id, account_id, course_id), owner_user_id, account_id, "lectures", course_id,
        )

    def get_lecture_states(self, owner_user_id, account_id, course_id):
        state = self._get_state(
            self._lectures_path(owner_user_id, account_id, course_id), owner_user_id, account_id,
            "lectures", course_id,
        )
        if state["lectures"] is None:
            return {"states": None, "cache": state["cache"]}
        path = self._lectures_path(owner_user_id, account_id, course_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            states = data.get("states", {})
            return {"states": states if isinstance(states, dict) else {}, "cache": state["cache"]}
        except (OSError, ValueError, json.JSONDecodeError):
            return {"states": {}, "cache": state["cache"]}

    def _get_state(self, path, owner_user_id, account_id, item_key, course_id=None, *, items_type=list):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != self.version:
                raise ValueError("incompatible cache")
            if data.get("owner_user_id") != str(owner_user_id) or data.get("account_id") != str(account_id):
                raise ValueError("cache ownership mismatch")
            if course_id is not None and data.get("course_id") != str(course_id):
                raise ValueError("cache course mismatch")
            items = data.get(item_key)
            fetched_at = data.get("fetched_at")
            updated_at = data.get("updated_at")
            if not isinstance(items, items_type) or not isinstance(fetched_at, str) or not isinstance(updated_at, str):
                raise ValueError("invalid cache fields")
            fetched = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
            if fetched.tzinfo is None:
                raise ValueError("naive cache timestamp")
            stale = (datetime.now(timezone.utc) - fetched.astimezone(timezone.utc)).total_seconds() > self.ttl_seconds
            result = {item_key: items, "cache": {"hit": True, "stale": stale, "fetched_at": fetched_at, "updated_at": updated_at}}
            if item_key == "courses":
                result["semester_selection"] = str(data.get("semester_selection") or "")
            return result
        except FileNotFoundError:
            result = {item_key: None, "cache": {"hit": False, "stale": False, "fetched_at": None, "updated_at": None}}
            if item_key == "courses":
                result["semester_selection"] = ""
            return result
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("Ignoring invalid Look cache %s: %s", path, exc)
            result = {item_key: None, "cache": {"hit": False, "stale": False, "fetched_at": None, "updated_at": None}}
            if item_key == "courses":
                result["semester_selection"] = ""
            return result

    def save_courses(self, owner_user_id, account_id, courses):
        return self._save_state(
            self._courses_path(owner_user_id, account_id), owner_user_id, account_id, "courses", self._courses(courses),
        )

    def save_semester_selection(self, owner_user_id, account_id, selection):
        path = self._courses_path(owner_user_id, account_id)
        with self._lock:
            snapshot = self._read_snapshot(path)
            if (snapshot.get("version") != self.version or snapshot.get("owner_user_id") != str(owner_user_id)
                    or snapshot.get("account_id") != str(account_id) or not isinstance(snapshot.get("courses"), list)):
                return False
            snapshot["semester_selection"] = str(selection or "")
            snapshot["updated_at"] = datetime.now(timezone.utc).isoformat()
            write_json_object(path, snapshot)
            return True

    def save_lectures(self, owner_user_id, account_id, course_id, lectures):
        return self._save_state(
            self._lectures_path(owner_user_id, account_id, course_id), owner_user_id, account_id, "lectures",
            self._lectures(lectures), course_id,
        )

    def _save_state(self, path, owner_user_id, account_id, item_key, items, course_id=None):
        with self._lock:
            previous = self._read_snapshot(path)
            now = datetime.now(timezone.utc).isoformat()
            snapshot = {
                "version": self.version, "owner_user_id": str(owner_user_id), "account_id": str(account_id),
                "fetched_at": now, "updated_at": now, item_key: items,
                "states": previous.get("states", {}) if isinstance(previous, dict) else {},
            }
            if item_key == "courses" and isinstance(previous, dict) and previous.get("semester_selection"):
                snapshot["semester_selection"] = str(previous["semester_selection"])
            if course_id is not None:
                snapshot["course_id"] = str(course_id)
            write_json_object(path, snapshot)
            return now

    @staticmethod
    def _read_snapshot(path):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, json.JSONDecodeError):
            return {}

    def update_lecture_state(self, owner_user_id, account_id, course_id, lecture_id, state, *, revision=None, expected_run_id=None):
        """Atomically upsert a small, owner-scoped UI state projection."""
        path = self._lectures_path(owner_user_id, account_id, course_id)
        with self._lock:
            snapshot = self._read_snapshot(path)
            if (snapshot.get("version") != self.version or snapshot.get("owner_user_id") != str(owner_user_id)
                    or snapshot.get("account_id") != str(account_id) or snapshot.get("course_id") != str(course_id)):
                return False
            states = snapshot.get("states") if isinstance(snapshot.get("states"), dict) else {}
            key = str(lecture_id)
            current = states.get(key) if isinstance(states.get(key), dict) else {}
            current_run = (current.get("task") or {}).get("run_id")
            if expected_run_id is not None and current.get("task") and current_run != expected_run_id:
                return False
            if revision is not None and int(revision) <= int(current.get("revision", 0)):
                return False
            merged = {**current, **(state if isinstance(state, dict) else {})}
            if current and all(merged.get(key) == current.get(key) for key in merged if key not in {"revision", "updated_at"}):
                return False
            merged.update({"account_id": str(account_id), "course_id": str(course_id), "lecture_id": key,
                           "revision": int(revision) if revision is not None else int(current.get("revision", 0)) + 1,
                           "updated_at": datetime.now(timezone.utc).isoformat()})
            states[key] = merged
            snapshot["states"] = states
            snapshot["updated_at"] = merged["updated_at"]
            write_json_object(path, snapshot)
            return True

    def update_lecture_note_state(self, owner_user_id, account_id, course_id, lecture_id, *, note_status, note_id=""):
        return self.update_lecture_state(
            owner_user_id, account_id, course_id, lecture_id,
            {"note_status": str(note_status), "note_id": str(note_id or "")},
        )

    def invalidate_lecture_state(self, owner_user_id, account_id, course_id, lecture_id, *, expected_revision=None, expected_run_id=None):
        path = self._lectures_path(owner_user_id, account_id, course_id)
        with self._lock:
            snapshot = self._read_snapshot(path)
            states = snapshot.get("states") if isinstance(snapshot.get("states"), dict) else {}
            if str(lecture_id) not in states:
                return False
            current_task = states[str(lecture_id)].get("task") or {}
            if expected_run_id is not None and current_task and current_task.get("run_id") != expected_run_id:
                return False
            if expected_revision is not None and states[str(lecture_id)].get("revision", 0) != expected_revision:
                return False
            states.pop(str(lecture_id), None)
            snapshot["states"] = states
            snapshot["updated_at"] = datetime.now(timezone.utc).isoformat()
            write_json_object(path, snapshot)
            return True

    @staticmethod
    def _courses(courses):
        return [{
            "id": str(item.get("id") or ""), "name": str(item.get("name") or ""),
            "teacher": str(item.get("teacher") or ""),
            **({"semester": item["semester"]} if isinstance(item.get("semester"), dict) else {}),
        } for item in courses if isinstance(item, dict) and str(item.get("id") or "")]

    @staticmethod
    def _lectures(lectures):
        return [{
            "id": str(item.get("id") or ""), "title": str(item.get("title") or ""),
            "is_listed": item.get("is_listed") is not False,
            "period_label": str(item.get("period_label") or ""),
            "sequence_label": str(item.get("sequence_label") or ""), "date": str(item.get("date") or ""),
            "date_source": str(item.get("date_source") or ""),
            "start_time": str(item.get("start_time") or ""), "end_time": str(item.get("end_time") or ""),
            "teacher": str(item.get("teacher") or ""), "replay_status": str(item.get("replay_status") or ""),
            "has_replay": bool(item.get("has_replay")),
        } for item in lectures if isinstance(item, dict) and str(item.get("id") or "")]

    def clear_account(self, owner_user_id, account_id):
        shutil.rmtree(self._account_dir(owner_user_id, account_id), ignore_errors=True)


_look_cache_service = None


def get_look_cache_service():
    global _look_cache_service
    if _look_cache_service is None:
        _look_cache_service = LookCacheService()
    return _look_cache_service
