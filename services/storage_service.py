import json
import os
import tempfile
from pathlib import Path
from threading import RLock

from utils.config import AUDIO_OUTPUT_FOLDER, DATA_FILE, EXPORTS_FOLDER, FOLDERS_FILE, LOOK_FOLLOWS_FILE, PROCESSING_TASKS_FILE, TONGJI_ACCOUNTS_FILE, UPLOAD_FOLDER, USERS_FILE


_json_lock = RLock()


def ensure_storage(create_data_file=True):
    UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)
    (UPLOAD_FOLDER / "users").mkdir(parents=True, exist_ok=True)
    AUDIO_OUTPUT_FOLDER.mkdir(parents=True, exist_ok=True)
    (AUDIO_OUTPUT_FOLDER / "users").mkdir(parents=True, exist_ok=True)
    EXPORTS_FOLDER.mkdir(parents=True, exist_ok=True)
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    USERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    TONGJI_ACCOUNTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    FOLDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROCESSING_TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOOK_FOLLOWS_FILE.parent.mkdir(parents=True, exist_ok=True)


    if create_data_file and not DATA_FILE.exists():
        DATA_FILE.write_text("[]", encoding="utf-8")
    if not USERS_FILE.exists():
        USERS_FILE.write_text("[]", encoding="utf-8")
    if not FOLDERS_FILE.exists():
        FOLDERS_FILE.write_text("[]", encoding="utf-8")
    if not LOOK_FOLLOWS_FILE.exists():
        LOOK_FOLLOWS_FILE.write_text("[]", encoding="utf-8")


def _read_json(path, expected_type, error_message, *, empty=None):
    # Serialise reads with the atomic write's ``os.replace``: on Windows a
    # reader holding the file open makes the replace fail with PermissionError.
    with _json_lock:
        try:
            content = path.read_text(encoding="utf-8").strip()
            if not content and empty is not None:
                return empty
            value = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError(error_message) from exc

    if not isinstance(value, expected_type):
        raise ValueError(error_message)
    return value


def read_json_list(path, error_message):
    ensure_storage()
    return _read_json(path, list, error_message, empty=[])


def read_json_object(path, error_message):
    return _read_json(path, dict, error_message)


def atomic_write_bytes(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _json_lock:
        descriptor, temporary = tempfile.mkstemp(prefix=".w-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(bytes(value))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def atomic_write_text(path, value):
    atomic_write_bytes(path, str(value).encode("utf-8"))


def atomic_write_json(path, value):
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def write_json_list(path, items):
    ensure_storage()
    atomic_write_json(path, items)


def write_json_object(path, value):
    atomic_write_json(path, value)

