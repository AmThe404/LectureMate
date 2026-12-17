"""Short-lived snapshots for legacy Look course-group links.

A group key is only the course name plus teacher, so a legacy group link needs a
snapshot to prove which search produced it. New searches return individual
teaching classes and no longer create these snapshots; this service keeps
already-issued group links readable while they remain in the process.
"""

import secrets
import threading
import time
from collections import OrderedDict

SNAPSHOT_TTL_SECONDS = 600
SNAPSHOT_MAX_ENTRIES = 200


class GroupSnapshotExpired(Exception):
    """The snapshot is unknown, expired, or owned by another user or account."""


class LookGroupSnapshotService:
    def __init__(self, ttl=SNAPSHOT_TTL_SECONDS, max_entries=SNAPSHOT_MAX_ENTRIES):
        self._ttl = ttl
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries = OrderedDict()

    def store(self, user_id, account_id, groups, *, truncated=False):
        """Return one token per group key for this user and Look account."""
        now = time.monotonic()
        groups = list(groups)
        if len(groups) > self._max_entries:
            # A single search cannot be trimmed without silently breaking some of
            # its own links, so an oversized batch is refused before anything is
            # evicted and the earlier snapshots stay readable.
            raise ValueError("一次搜索的课程组数量超出快照上限")
        tokens = {}
        with self._lock:
            self._prune(now)
            # One search registers all of its groups at once, so room is made for
            # the whole batch: trimming only down to the limit first would leave
            # the store above it once the batch was inserted.
            while self._entries and len(self._entries) + len(groups) > self._max_entries:
                self._entries.popitem(last=False)
            for group in groups:
                token = secrets.token_urlsafe(16)
                self._entries[token] = {
                    "user_id": str(user_id), "account_id": str(account_id),
                    "group": group, "truncated": bool(truncated), "stored_at": now,
                }
                tokens[group["key"]] = token
        return tokens

    def load(self, token, user_id, account_id):
        """Return the stored group and its scan status, or raise when unusable."""
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(token)
            if entry is None:
                raise GroupSnapshotExpired("该课程链接已失效，请返回重新搜索")
            if entry["user_id"] != str(user_id) or entry["account_id"] != str(account_id):
                raise GroupSnapshotExpired("该课程链接属于其他账号，请返回重新搜索")
            if now - entry["stored_at"] > self._ttl:
                self._entries.pop(token, None)
                raise GroupSnapshotExpired("该课程链接已过期，请返回重新搜索")
            self._entries.move_to_end(token)
            return {"group": entry["group"], "truncated": entry["truncated"]}

    def _prune(self, now):
        expired = [token for token, entry in self._entries.items()
                   if now - entry["stored_at"] > self._ttl]
        for token in expired:
            self._entries.pop(token, None)


_service = LookGroupSnapshotService()


def get_look_group_snapshot_service():
    return _service
