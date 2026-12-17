import os
import threading
import atexit
from pathlib import Path


class SingleProcessConflict(RuntimeError):
    pass


_lock = threading.RLock()
_held = {}


def _release_all():
    with _lock:
        for item in list(_held.values()):
            try:
                _unlock(item["handle"])
            finally:
                item["handle"].close()
        _held.clear()


def _try_lock(handle):
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle):
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def acquire_single_process_lock(data_root):
    path = (Path(data_root) / ".lecturemate.single-process.lock").resolve()
    with _lock:
        existing = _held.get(path)
        if existing:
            existing["references"] += 1
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        try:
            _try_lock(handle)
        except (OSError, IOError) as exc:
            handle.close()
            raise SingleProcessConflict(
                f"业务数据目录已被其他 LectureMate 后端进程占用：{path}"
            ) from exc
        _held[path] = {"handle": handle, "references": 1}
        return path


def release_single_process_lock(data_root):
    path = (Path(data_root) / ".lecturemate.single-process.lock").resolve()
    with _lock:
        existing = _held.get(path)
        if not existing:
            return
        existing["references"] -= 1
        if existing["references"] > 0:
            return
        _held.pop(path, None)
        try:
            _unlock(existing["handle"])
        finally:
            existing["handle"].close()


atexit.register(_release_all)
