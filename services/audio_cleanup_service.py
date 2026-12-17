"""Conservative, owner-scoped candidates for unused audio cleanup."""

import base64
import json
import stat
import time
from pathlib import Path

from services.lecture_manifest_service import ManifestValidationError, read_manifest
from services.processing_task_runtime import get_processing_task_service
from services.note_service import _note_mutation_lock
from utils.file_utils import allowed_file, audio_filename_from_reference


# A freshly returned WAV may still be waiting for its Note to be saved. This
# also keeps in-flight conversions and recent interrupted downloads out of scope.
MIN_IDLE_SECONDS = 3600
NOTE_AUDIO_FIELDS = ("audio_filename", "source_audio", "audio_file", "audio_url", "source_audio_url")
TEMP_AUDIO_NAMES = {"audio.mp3", "audio.part.mp3"}


def _safe_file(path, owner_root):
    """Reject symlinks at every level, including the configured storage root."""
    path, owner_root = Path(path).absolute(), Path(owner_root).absolute()
    try:
        path.relative_to(owner_root)
    except ValueError:
        return None
    for part in (path, *path.parents):
        if part.is_symlink():
            return None
    try:
        info = path.lstat()
    except OSError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def _segment(value):
    return base64.urlsafe_b64encode(str(value).encode("utf-8")).decode("ascii").rstrip("=") or "empty"


def candidates(user_id, upload_root, output_root, notes_file):
    user_id = str(user_id)
    upload_root, output_root = Path(upload_root).absolute(), Path(output_root).absolute()
    upload_user = upload_root / "users" / user_id
    output_user = output_root / "users" / user_id
    try:
        tasks = get_processing_task_service().list_owned(user_id)
        from services.agent_audio_service import protected_audio_references
        with _note_mutation_lock:
            notes = json.loads(Path(notes_file).read_text(encoding="utf-8"))
            referenced = set(protected_audio_references(user_id))
        if not isinstance(notes, list) or any(not isinstance(note, dict) for note in notes):
            raise ValueError("笔记数据格式错误")
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError("音频引用数据读取失败") from exc
    for note in notes:
        if str(note.get("user_id") or "") == user_id:
            for field in NOTE_AUDIO_FIELDS:
                ref = audio_filename_from_reference(note.get(field))
                if ref:
                    referenced.add(ref)
    active = any(task.get("status") in {"queued", "running"} for task in tasks)
    now = time.time()
    found = []

    def add(path, root, owner_root, category):
        info = _safe_file(path, owner_root)
        if not info or now - info.st_mtime < MIN_IDLE_SECONDS:
            return
        ref = path.relative_to(root).as_posix()
        if ref in referenced:
            return
        found.append({"path": ref, "category": category, "size": info.st_size,
                      "mtime_ns": info.st_mtime_ns, "inode": info.st_ino})

    # Upload sources are normally removed after conversion; only stranded
    # original uploads with recognized audio extensions can be reclaimed.
    if upload_user.is_dir() and not active:
        for path in upload_user.rglob("*"):
            if allowed_file(path.name):
                add(path, upload_root, upload_user, "upload")

    if output_user.is_dir() and not active:
        for path in output_user.glob("*/audio.wav"):
            if len(path.parent.name) == 32 and all(c in "0123456789abcdef" for c in path.parent.name):
                add(path, output_root, output_user, "unused_wav")

        # A staging run can contain resumable transcripts, slides and notes.
        # Only download/conversion MP3s from superseded runs are candidates.
        for path in output_user.glob("look/accounts/*/courses/*/lectures/*/.staging/*/temp/*"):
            if path.name not in TEMP_AUDIO_NAMES:
                continue
            lecture = path.parents[3]
            try:
                raw = json.loads((lecture / "manifest.json").read_text(encoding="utf-8"))
                identity = raw.get("identity", {})
                expected = output_user / "look" / "accounts" / _segment(identity["account_id"]) / "courses" / _segment(identity["course_id"]) / "lectures" / _segment(identity["lecture_id"])
                if identity.get("owner_user_id") != user_id or lecture != expected:
                    continue
                manifest = read_manifest(lecture, identity)
            except (OSError, ValueError, KeyError, TypeError, ManifestValidationError):
                continue
            run_id = path.parents[1].name
            if run_id in {str((manifest.get("latest_attempt") or {}).get("run_id")), str((manifest.get("active_result") or {}).get("run_id"))}:
                continue
            if any(task.get("run_id") == run_id and task.get("status") in {"failed", "interrupted"} for task in tasks):
                continue
            add(path, output_root, output_user, "look_temp")
    return sorted(found, key=lambda item: (item["category"], item["path"]))
