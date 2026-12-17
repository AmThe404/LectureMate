"""Owner-scoped list of teaching classes the user follows outside the timetable.

A follow is only a navigation shortcut: it never grants replay or processing
access. The page rechecks the Look account and the teaching class on every
visit, so a removed class or a changed account cannot be reached through a
stale follow record.
"""

import re
from datetime import datetime, timezone
from threading import RLock

from services.storage_service import read_json_list, write_json_list
from utils.config import LOOK_FOLLOWS_FILE


_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_lock = RLock()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _text(value, limit=160):
    return str(value or "").strip()[:limit]


def _semester(value):
    if not isinstance(value, dict):
        return {}
    semester = {
        key: _text(value.get(key), 64)
        for key in ("id", "label")
        if str(value.get(key) or "").strip()
    }
    if "current" in value:
        semester["current"] = bool(value["current"])
    return semester


def _normalize(record):
    if not isinstance(record, dict):
        return None
    user_id = _text(record.get("user_id"), 128)
    account_id = _text(record.get("account_id"), 128)
    course_id = _text(record.get("course_id"), 128)
    if not all(_ID_PATTERN.fullmatch(value) for value in (user_id, account_id, course_id)):
        return None
    return {
        "user_id": user_id,
        "account_id": account_id,
        "course_id": course_id,
        "course_name": _text(record.get("course_name")),
        "teacher": _text(record.get("teacher")),
        "code": _text(record.get("code"), 64),
        "semester": _semester(record.get("semester")),
        "created_at": _text(record.get("created_at"), 64) or _now(),
    }


def _read():
    return [item for item in (_normalize(record) for record in read_json_list(
        LOOK_FOLLOWS_FILE, "关注课程数据读取失败")) if item]


def list_follows(user_id, account_id):
    """Return this account's follows, most recently added first."""
    user_id, account_id = str(user_id), str(account_id)
    return sorted(
        (item for item in _read()
         if item["user_id"] == user_id and item["account_id"] == account_id),
        key=lambda item: item["created_at"],
        reverse=True,
    )


def is_followed(user_id, account_id, course_id):
    return any(item["course_id"] == str(course_id) for item in list_follows(user_id, account_id))


def follow_course(user_id, account_id, course):
    """Add or refresh one teaching class; repeated follows keep the first date."""
    user_id, account_id = str(user_id), str(account_id)
    course = course or {}
    course_id = _text(course.get("id"), 128)
    if not all(_ID_PATTERN.fullmatch(value) for value in (user_id, account_id, course_id)):
        raise ValueError("关注课程的身份无效")
    record = {
        "user_id": user_id,
        "account_id": account_id,
        "course_id": course_id,
        "course_name": course.get("name") or "",
        "teacher": course.get("teacher") or "",
        "code": course.get("code") or "",
        "semester": course.get("semester") or {},
        "created_at": _now(),
    }
    with _lock:
        records = _read()
        existing = next(
            (item for item in records
             if item["user_id"] == user_id and item["account_id"] == account_id
             and item["course_id"] == course_id),
            None,
        )
        if existing:
            record["created_at"] = existing["created_at"]
            records = [record if item is existing else item for item in records]
        else:
            records.append(record)
        write_json_list(LOOK_FOLLOWS_FILE, records)
    return _normalize(record)


def unfollow_course(user_id, account_id, course_id):
    """Remove one follow; published Notes and course artifacts stay untouched."""
    user_id, account_id, course_id = str(user_id), str(account_id), str(course_id)
    with _lock:
        records = _read()
        kept = [
            item for item in records
            if not (item["user_id"] == user_id and item["account_id"] == account_id
                    and item["course_id"] == course_id)
        ]
        if len(kept) == len(records):
            return False
        write_json_list(LOOK_FOLLOWS_FILE, kept)
    return True
