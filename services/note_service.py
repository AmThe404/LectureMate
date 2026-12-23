import base64
import hashlib
import json
import re
import uuid
from contextlib import ExitStack
from contextlib import nullcontext
from pathlib import Path
from threading import RLock

from services.artifact_service import ArtifactAccessError, artifact_reference_for_path, owned_artifact_path
from services.audio_file_lock import audio_file_lock
from services.auth_service import current_user_id, current_username
from services.folder_service import find_user_folder, read_folders, validate_folder_id
from services.storage_service import atomic_write_json, read_json_list, write_json_list
from utils.config import AUDIO_OUTPUT_FOLDER, DATA_FILE, UPLOAD_FOLDER
from utils.file_utils import audio_filename_from_reference, audio_url_for, normalize_audio_filename, output_audio_url_for
from utils.time import now_text


_note_mutation_lock = RLock()
COURSE_REVIEW_NOTE = "course_review"
_LOOK_DISPLAY_SOURCE_KEYS = ("course_name", "lecture_name", "lecture_date", "lecture_date_source", "lecture_sequence_label")


class NoteConflictError(RuntimeError):
    def __init__(self, message="笔记已发生变化，请保留当前草稿并重新加载最新版本", status=409):
        super().__init__(message)
        self.status = status
        self.code = "NOTE_CONFLICT" if status == 409 else "NOTE_REVISION_REQUIRED"


def note_revision(note):
    """Runtime-only revision; never add a revision field to canonical Note JSON."""
    return hashlib.sha256(json.dumps(normalize_note(note), sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def check_note_revision(note, expected):
    expected = str(expected or "").strip().strip('"')
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise NoteConflictError("缺少笔记版本，请保留当前草稿并重新加载笔记", 428)
    if note_revision(note) != expected:
        raise NoteConflictError()


def commit_note_changes(note_id, expected, changes):
    """Commit only the target Note, from fresh data, after optimistic validation."""
    with _note_mutation_lock:
        notes = read_notes()
        note = find_user_note(notes, note_id)
        if note is None:
            raise NoteConflictError("笔记已删除或无权访问，未写入任何修改")
        check_note_revision(note, expected)
        updated = normalize_note({**note, **changes, "id": note["id"], "user_id": note["user_id"]})
        changed_content = updated["content"] != note["content"]
        if changed_content:
            versions = updated["rewrite_versions"]
            if note["content"].strip() and not any(v["rewritten_content"] == note["content"].strip() for v in versions):
                versions.insert(len(note["rewrite_versions"]), normalize_rewrite_version({"rewritten_content": note["content"]}))
            if updated["source_type"] == "look":
                updated["content_origin"] = "user_modified"
        updated["updated_at"] = now_text()
        # read_notes omits unavailable course projections; keep their raw records.
        persisted = read_json_list(DATA_FILE, "笔记数据读取失败")
        write_notes([updated if item.get("id") == note_id else item for item in persisted],
                    updated_note_ids=(note_id,))
        return updated


class LookNoteIdentityConflictError(RuntimeError):
    pass


class NoteMoveError(RuntimeError):
    pass


class LookNoteDeleteError(RuntimeError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class ManualNoteDeleteError(RuntimeError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def normalize_tags(raw_tags):
    if isinstance(raw_tags, list):
        tags = raw_tags
    elif isinstance(raw_tags, str):
        tags = raw_tags.replace("，", ",").split(",")
    else:
        tags = []
    return [str(tag).strip() for tag in tags if str(tag).strip()]


def normalize_rewrite_version(item):
    if not isinstance(item, dict):
        return None

    content = str(item.get("rewritten_content") or item.get("content") or "").strip()
    if not content:
        return None

    return {
        "id": str(item.get("id") or uuid.uuid4()),
        "rewritten_content": content,
        "created_at": str(item.get("created_at") or now_text()),
    }


def normalize_rewrite_versions(raw_items):
    if not isinstance(raw_items, list):
        return []

    versions = []
    seen = set()
    for item in raw_items:
        version = normalize_rewrite_version(item)
        if not version:
            continue
        duplicate_key = version["rewritten_content"]
        if duplicate_key in seen:
            continue
        seen.add(duplicate_key)
        versions.append(version)
    return versions


def normalize_transcript_segments(raw_segments):
    if not isinstance(raw_segments, list):
        return []

    segments = []
    for item in raw_segments:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        start, end = item.get("start"), item.get("end")
        if not text or isinstance(start, bool) or isinstance(end, bool):
            continue
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or start < 0 or end <= start:
            continue
        segments.append({"text": text, "start": float(start), "end": float(end)})
    return segments


def normalize_source_type(value):
    source_type = str(value or "manual").strip().lower()
    return source_type or "manual"


def normalize_source(source_type, raw_source):
    if source_type == "manual":
        return None
    if not isinstance(raw_source, dict):
        return None
    source = {}
    for key in ("course_id", "course_name", "lecture_id", "lecture_name", "lecture_date", "lecture_date_source", "lecture_sequence_label", "account_id"):
        value = str(raw_source.get(key) or "").strip()
        if value:
            source[key] = value
    return source or None


def normalize_artifacts(raw_artifacts):
    raw_artifacts = raw_artifacts if isinstance(raw_artifacts, dict) else {}
    return {
        key: normalize_audio_filename(raw_artifacts.get(key) or "")
        for key in ("transcript_txt", "transcript_srt", "transcript_json", "timeline", "slides_index")
    }


def normalize_analysis(raw_analysis, legacy_note=None):
    raw_analysis = raw_analysis if isinstance(raw_analysis, dict) else {}
    legacy_note = legacy_note if isinstance(legacy_note, dict) else {}
    class_analysis = raw_analysis.get("class_analysis")
    if not isinstance(class_analysis, dict):
        class_analysis = legacy_note.get("class_analysis")
    notifications = raw_analysis.get("notifications")
    if not isinstance(notifications, list):
        notifications = legacy_note.get("notifications")
    return {
        "class_analysis": dict(class_analysis or {}) if isinstance(class_analysis, dict) else {},
        "notifications": [_normalize_notification(item) for item in notifications or [] if isinstance(item, dict)],
    }


def _normalize_notification(item):
    """Pass canonical events through and adapt historical flat events for consumers."""
    if "title" in item and "source_time" in item and "evidence_segment_ids" in item:
        return dict(item)
    text = str(item.get("text") or "").strip()
    if not text:
        return dict(item)
    notice_type = str(item.get("type") or "").strip()
    labels = {"assignment": "作业", "attendance": "考勤", "exam": "考试", "schedule": "课程安排", "platform": "平台通知"}
    timestamp = item.get("timestamp")
    source_time = {"start": timestamp, "end": timestamp} if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool) else {"start": None, "end": None}
    evidence = item.get("evidence")
    return {
        "title": labels.get(notice_type, "课堂通知"), "summary": text, "deadline": item.get("deadline"),
        "category": "action" if notice_type in {"assignment", "attendance"} else "notice",
        "scope": str(item.get("scope") or "class"), "source_time": source_time,
        "evidence_segment_ids": [], "evidence": evidence if isinstance(evidence, list) else [],
        "legacy_type": notice_type, "legacy_evidence": str(evidence or "").strip(),
    }


def normalize_slides(raw_slides):
    if not isinstance(raw_slides, list):
        return []
    return [dict(item) for item in raw_slides if isinstance(item, dict) and str(item.get("filename") or "").strip()]


def resolve_note_audio(note):
    """Resolve legacy audio aliases against the storage location that actually holds the file."""
    note = note if isinstance(note, dict) else {}
    relative_path = ""
    for field in ("audio_filename", "source_audio", "audio_file", "audio_url", "source_audio_url"):
        relative_path = audio_filename_from_reference(note.get(field))
        if relative_path:
            break

    result = {
        "relative_path": relative_path,
        "url": "",
        "exists": False,
        "storage": "",
        "missing": bool(relative_path),
    }
    if not relative_path or relative_path == "browser_voice_input":
        return result

    owner_user_id = str(note.get("user_id") or "")
    if not owner_user_id:
        return result

    for storage, root, url_for in (
        ("outputs", AUDIO_OUTPUT_FOLDER, output_audio_url_for),
        ("uploads", UPLOAD_FOLDER, audio_url_for),
    ):
        try:
            owned_artifact_path(root, owner_user_id, relative_path)
        except ArtifactAccessError:
            continue
        return {
            "relative_path": relative_path,
            "url": url_for(relative_path),
            "exists": True,
            "storage": storage,
            "missing": False,
        }
    return result


def normalize_note(note):
    note = dict(note or {})
    content = str(note.get("content") or note.get("notes_markdown") or note.get("generated_content") or "")
    rewrite_versions = normalize_rewrite_versions(note.get("rewrite_versions", []))
    latest_rewritten_content = (
        str(note.get("rewritten_content") or "").strip()
        or (rewrite_versions[-1]["rewritten_content"] if rewrite_versions else "")
    )
    audio = resolve_note_audio(note)
    audio_filename = audio["relative_path"]
    audio_url = audio["url"]
    transcript_txt = normalize_audio_filename(note.get("transcript_txt") or "")
    transcript_srt = normalize_audio_filename(note.get("transcript_srt") or "")
    transcript_segments = normalize_transcript_segments(note.get("transcript_segments"))
    source_type = normalize_source_type(note.get("source_type"))
    source = normalize_source(source_type, note.get("source"))
    artifacts = normalize_artifacts(note.get("artifacts"))
    if not artifacts["transcript_txt"]:
        artifacts["transcript_txt"] = transcript_txt
    if not artifacts["transcript_srt"]:
        artifacts["transcript_srt"] = transcript_srt
    normalized = {
        "id": str(note.get("id") or ""),
        "note_state": "deleted" if note.get("note_state") == "deleted" else "active",
        "user_id": str(note.get("user_id") or ""),
        "username": str(note.get("username") or ""),
        "title": str(note.get("title") or ""),
        "title_origin": str(note.get("title_origin") or ""),
        "content": content,
        "content_origin": str(note.get("content_origin") or ""),
        "source_type": source_type,
        "source": source,
        "analysis": normalize_analysis(note.get("analysis"), note),
        "artifacts": artifacts,
        "audio_filename": audio_filename,
        "tags": normalize_tags(note.get("tags", [])),
        "rewritten_content": latest_rewritten_content,
        "rewrite_versions": rewrite_versions,
        "folder_id": str(note.get("folder_id") or ""),
        "created_at": str(note.get("created_at") or ""),
        "updated_at": str(note.get("updated_at") or ""),
    }
    if normalized["note_state"] == "deleted" and note.get("deletion_token"):
        normalized["deletion_token"] = str(note["deletion_token"])
    if note.get("_look_delete_revision"):
        normalized["_look_delete_revision"] = str(note["_look_delete_revision"])
    if note.get("_last_agent_move_action_id"):
        normalized["_last_agent_move_action_id"] = str(note["_last_agent_move_action_id"])
    return normalized


def _current_note_fields(note):
    """Keep only fields represented by the current Note model before a targeted raw update."""
    fields = normalize_note(note)
    return {key: value for key, value in note.items() if key in fields}


def read_notes():
    projected = [_active_look_projection(normalize_note(note))
                 for note in read_json_list(DATA_FILE, "笔记数据读取失败")
                 if not isinstance(note, dict) or note.get("source_type") != COURSE_REVIEW_NOTE]
    return [note for note in projected if note is not None]


def read_course_review_note(user_id, note_id):
    return next((note for note in read_json_list(DATA_FILE, "笔记数据读取失败")
                 if note.get("source_type") == COURSE_REVIEW_NOTE
                 and note.get("user_id") == user_id and note.get("id") == note_id), None)


def write_course_review_note(note, review):
    """Publish the generated note and its task receipt in one Note store write."""
    with _note_mutation_lock:
        notes = read_json_list(DATA_FILE, "笔记数据读取失败")
        previous = next((item for item in notes if item.get("id") == note["id"]), None)
        timestamp = now_text()
        published = normalize_note({**note, "created_at": previous["created_at"] if previous else timestamp,
                                    "updated_at": timestamp, "source_type": COURSE_REVIEW_NOTE})
        write_json_list(DATA_FILE, [item for item in notes if item is not previous] + [{**published, "review": review}])


def read_published_look_notes(user_id, account_id, course_id, lecture_ids):
    """Read active publications for the selected Look identity only."""
    notes = {}
    for raw_note in read_json_list(DATA_FILE, "笔记数据读取失败"):
        if not isinstance(raw_note, dict) or raw_note.get("source_type") != "look":
            continue
        if str(raw_note.get("user_id")) != str(user_id) or raw_note.get("note_state") == "deleted":
            continue
        source = raw_note.get("source")
        if not isinstance(source, dict) or (source.get("account_id"), source.get("course_id")) != (account_id, course_id):
            continue
        lecture_id = source.get("lecture_id")
        if not isinstance(lecture_id, str) or lecture_id not in lecture_ids:
            continue
        note = _active_look_projection(normalize_note(raw_note), require_publication=True)
        if note is not None:
            notes[lecture_id] = note
    return notes


def _note_summary_from_raw(note, preview_length=240):
    note = note if isinstance(note, dict) else {}
    source_type = normalize_source_type(note.get("source_type"))
    content = str(note.get("content") or note.get("notes_markdown") or note.get("generated_content") or "")
    source = normalize_source(source_type, note.get("source"))
    analysis = note.get("analysis") if isinstance(note.get("analysis"), dict) else {}
    class_analysis = analysis.get("class_analysis")
    notifications = analysis.get("notifications")
    if not isinstance(class_analysis, dict):
        class_analysis = note.get("class_analysis")
    if not isinstance(notifications, list):
        notifications = note.get("notifications")
    return {
        "id": str(note.get("id") or ""),
        "note_state": "deleted" if note.get("note_state") == "deleted" else "active",
        "user_id": str(note.get("user_id") or ""),
        "title": str(note.get("title") or ""),
        "source_type": source_type,
        "source": source,
        "folder_id": str(note.get("folder_id") or ""),
        "tags": normalize_tags(note.get("tags", [])),
        "created_at": str(note.get("created_at") or ""),
        "updated_at": str(note.get("updated_at") or ""),
        "preview": content[:preview_length],
        "has_analysis": bool(class_analysis),
        "has_notices": bool(notifications),
    }


def read_note_summaries():
    """Read only fields needed by list views and folder counts."""
    summaries = []
    for raw in read_json_list(DATA_FILE, "笔记数据读取失败"):
        if not isinstance(raw, dict):
            raw = {}
        if normalize_source_type(raw.get("source_type")) == "look" and raw.get("note_state") != "deleted":
            raw = _active_look_projection(raw)
            if raw is None:
                continue
        summary = _note_summary_from_raw(raw)
        if summary["note_state"] != "deleted" and summary["source_type"] != COURSE_REVIEW_NOTE:
            summaries.append(summary)
    return summaries


def _look_note_root(note):
    source = note.get("source") or {}

    def segment(value):
        return base64.urlsafe_b64encode(str(value).encode("utf-8")).decode("ascii").rstrip("=")

    return (AUDIO_OUTPUT_FOLDER / "users" / note["user_id"] / "look" / "accounts" / segment(source["account_id"])
            / "courses" / segment(source["course_id"]) / "lectures" / segment(source["lecture_id"]))


def _apply_active_display(note, display):
    projected = dict(note)
    if note.get("title_origin") != "user":
        if isinstance(display.get("title"), str):
            projected["title"] = display["title"]
        if isinstance(display.get("title_origin"), str):
            projected["title_origin"] = display["title_origin"]
    display_source = display.get("source") if isinstance(display.get("source"), dict) else {}
    source = dict(note.get("source")) if isinstance(note.get("source"), dict) else {}
    for key in _LOOK_DISPLAY_SOURCE_KEYS:
        value = display_source.get(key)
        if not isinstance(value, str):
            continue
        if value:
            source[key] = value
        else:
            source.pop(key, None)
    projected["source"] = source
    return projected


def _active_look_projection(note, *, require_publication=False, include_active_display=True):
    if normalize_source_type(note.get("source_type")) != "look" or note.get("note_state") == "deleted":
        return note
    source = note.get("source") if isinstance(note.get("source"), dict) else {}
    if not note.get("user_id") or not all(source.get(key) for key in ("account_id", "course_id", "lecture_id")):
        return note
    from services.lecture_manifest_service import ManifestValidationError, generation_dir, published_display, read_manifest
    from services.lecture_processing_service import LectureProcessingService

    identity = {"owner_user_id": note["user_id"], "account_id": source["account_id"],
                "course_id": source["course_id"], "lecture_id": source["lecture_id"]}
    root = _look_note_root(note)
    artifacts = note.get("artifacts") if isinstance(note.get("artifacts"), dict) else {}
    # A previously published generation is not visible without its manifest.
    if not (root / "manifest.json").is_file():
        return None if require_publication or any(isinstance(ref, str) and "/generations/" in ref for ref in artifacts.values()) else note
    try:
        manifest = read_manifest(root, identity) or {}
        active = manifest.get("active_result") or {}
        if active.get("note_id") != note["id"]:
            raise ValueError("Unpublished Look Note")
        generation = generation_dir(root, active["run_id"])
        filenames = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt",
                     "transcript_json": "transcript.json", "timeline": "timeline.txt", "slides_index": "slides/index.json",
                     "notes": "notes.md", "analysis": "lecture_analysis.json"}
        registered = active["artifacts"]
        if any(not isinstance(registered.get(key), dict) or registered[key].get("path") != filename for key, filename in filenames.items()
               if key != "slides_index" or key in registered):
            raise ValueError("Invalid lecture artifact metadata")
        LectureProcessingService._validate_artifacts(generation, identity, active["artifacts"])
        analysis = json.loads((generation / "lecture_analysis.json").read_text(encoding="utf-8"))
        if not isinstance(analysis, dict):
            raise ValueError("Invalid lecture analysis")
        artifacts = {key: _output_reference(generation, filename, note["user_id"])
                     if key in registered else "" for key, filename in filenames.items()
                     if key not in {"notes", "analysis"}}
        if not all(artifacts[key] for key in ("transcript_txt", "transcript_srt", "transcript_json", "timeline")):
            raise ValueError("Invalid lecture artifacts")
        projected = {**note, "artifacts": artifacts, "analysis": normalize_analysis(analysis)}
        if note.get("content_origin") != "user_modified":
            projected["content"] = (generation / "notes.md").read_text(encoding="utf-8").strip()
        if include_active_display:
            display = published_display(manifest)
            if display is not None:
                projected = _apply_active_display(projected, display)
        return projected
    except (ManifestValidationError, RuntimeError, ValueError, KeyError, OSError, UnicodeError, TypeError):
        return None


def write_notes(notes, *, restore_note_id="", delete_note_id="", updated_note_ids=()):
    updated_ids = {str(note_id) for note_id in updated_note_ids}
    with _note_mutation_lock:
        normalized = [normalize_note(note) for note in notes
                      if not isinstance(note, dict) or note.get("source_type") != COURSE_REVIEW_NOTE]
        normalized = [(_active_look_projection(note, include_active_display=False) or note) if note.get("note_state") != "deleted" else note for note in normalized]
        existing = {str(item.get("id") or ""): item for item in read_json_list(DATA_FILE, "笔记数据读取失败") if isinstance(item, dict)}
        deleted = {key: item for key, item in existing.items() if item.get("source_type") == "look" and item.get("note_state") == "deleted" and key != restore_note_id}
        persisted = []
        for note in normalized:
            previous = existing.get(note["id"])
            if previous and previous.get("_last_agent_move_action_id") != note.get("_last_agent_move_action_id") and previous.get("_last_agent_move_action_id"):
                # A writer holding an older Note snapshot must not undo a confirmed move.
                note = {**note, "folder_id": previous.get("folder_id") or "",
                        "_last_agent_move_action_id": previous["_last_agent_move_action_id"]}
            if previous and previous.get("_look_delete_revision") and not note.get("_look_delete_revision"):
                note = {**note, "_look_delete_revision": previous["_look_delete_revision"]}
            if previous and previous.get("source_type") == "look" and previous.get("note_state") != "deleted" and note.get("note_state") == "deleted" and note["id"] != delete_note_id:
                persisted.append(previous)
                continue
            source = note.get("source") or {}
            # Preserve both deletion state and its full snapshot against stale writers.
            tombstone = deleted.get(note["id"]) or find_note_by_source(
                list(deleted.values()), note["user_id"], note["source_type"],
                source.get("course_id"), source.get("lecture_id"), source.get("account_id"),
            )
            if tombstone:
                continue
            # Do not rewrite unchanged historical records just because another Note changed.
            persisted.append(previous if previous is not None and note["id"] not in updated_ids
                             and normalize_note(previous) == note else note)
        persisted.extend(deleted.values())
        persisted.extend(item for item in existing.values() if item.get("source_type") == COURSE_REVIEW_NOTE)
        write_json_list(DATA_FILE, persisted)


def _manual_delete_intents_path():
    return DATA_FILE.with_name("note_deletion_intents.json")


def _read_manual_delete_intents():
    path = _manual_delete_intents_path()
    if not path.exists():
        return []
    return read_json_list(path, "笔记删除意图数据读取失败")


def _write_manual_delete_intents(items):
    path = _manual_delete_intents_path()
    if not items:
        path.unlink(missing_ok=True)
        return
    write_json_list(path, items)


def _manual_note_file_references(note):
    references = []
    for field in ("audio_filename", "source_audio", "audio_file", "audio_url", "source_audio_url"):
        reference = audio_filename_from_reference(note.get(field))
        if reference:
            references.extend(("audio", reference, root) for root in (UPLOAD_FOLDER, AUDIO_OUTPUT_FOLDER))
    for value in (note.get("artifacts") or {}).values():
        reference = audio_filename_from_reference(value)
        if reference:
            references.append(("artifact", reference, AUDIO_OUTPUT_FOLDER))
    unique = {}
    for category, reference, root in references:
        unique[(str(root.resolve()), reference)] = (category, reference, root)
    return list(unique.values())


def _manual_delete_file_specs(note, remaining_notes):
    shared = {(str(root.resolve()), reference)
              for other in remaining_notes
              for _category, reference, root in _manual_note_file_references(other)}
    specs = []
    for category, reference, root in _manual_note_file_references(note):
        key = (str(root.resolve()), reference)
        if key in shared:
            continue
        try:
            path = owned_artifact_path(root, note.get("user_id"), reference)
        except ArtifactAccessError:
            continue
        specs.append({"path": str(path), "category": category, "reference": reference,
                      "root": str(root.resolve())})
    return sorted(specs, key=lambda item: item["path"])


def _file_identity(path):
    try:
        info = Path(path).stat()
    except OSError:
        return None
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "inode": getattr(info, "st_ino", 0)}


def _same_file_identity(path, expected):
    return expected == _file_identity(path)


def recover_manual_note_deletions():
    """Finish safe post-commit cleanup without touching a live Note reference."""
    with _note_mutation_lock:
        intents = _read_manual_delete_intents()
        if not intents:
            return
        notes = read_json_list(DATA_FILE, "笔记数据读取失败")
        remaining = []
        for intent in intents:
            if not isinstance(intent, dict) or not intent.get("owner_user_id") or not intent.get("note_id"):
                continue
            still_present = any(item.get("id") == intent["note_id"] and item.get("user_id") == intent["owner_user_id"]
                                for item in notes if isinstance(item, dict))
            if still_present:
                continue
            pending = False
            for spec in intent.get("files") or []:
                path = Path(str(spec.get("path") or ""))
                if not path.exists():
                    continue
                if not _same_file_identity(path, spec.get("identity")):
                    continue
                try:
                    with audio_file_lock(path, blocking=False) as locked:
                        if not locked:
                            pending = True
                            continue
                        if _same_file_identity(path, spec.get("identity")):
                            path.unlink(missing_ok=True)
                except OSError:
                    pending = True
            if pending:
                remaining.append(intent)
        if remaining != intents:
            _write_manual_delete_intents(remaining)


def delete_manual_note(owner_user_id, note_id, *, expected_revision=None):
    """Delete a manual Note atomically, then clean only unshared artifacts."""
    with _note_mutation_lock:
        recover_manual_note_deletions()
        notes = read_json_list(DATA_FILE, "笔记数据读取失败")
        target = next((item for item in notes if item.get("id") == note_id and item.get("user_id") == owner_user_id), None)
        if not target or target.get("source_type") == COURSE_REVIEW_NOTE:
            raise ManualNoteDeleteError("未找到该笔记", 404)
        if expected_revision is not None:
            check_note_revision(target, expected_revision)
        if target.get("source_type") == "look":
            raise ManualNoteDeleteError("课堂笔记不适用普通删除流程", 409)
        remaining_notes = [item for item in notes if item is not target]
        specs = _manual_delete_file_specs(target, remaining_notes)
        with ExitStack() as locks:
            for spec in specs:
                path = Path(spec["path"])
                if not path.exists():
                    spec["identity"] = None
                    continue
                try:
                    locked = locks.enter_context(audio_file_lock(path, blocking=False))
                except OSError as exc:
                    raise ManualNoteDeleteError("笔记音频正在使用，请稍后重试") from exc
                if not locked:
                    raise ManualNoteDeleteError("笔记音频正在转写，请稍后重试")
                spec["identity"] = _file_identity(path)

            intents = _read_manual_delete_intents()
            intent = {"owner_user_id": str(owner_user_id), "note_id": str(note_id), "files": specs}
            _write_manual_delete_intents([*intents, intent])
            try:
                write_json_list(DATA_FILE, remaining_notes)
            except Exception:
                # The intent is harmless while the Note still exists; recovery drops it.
                raise

            cleanup_pending = False
            for spec in specs:
                path = Path(spec["path"])
                if not path.exists() or not _same_file_identity(path, spec.get("identity")):
                    continue
                try:
                    path.unlink()
                except OSError:
                    cleanup_pending = True
            if cleanup_pending:
                return {"deleted": True, "cleanup_pending": True}
            _write_manual_delete_intents(intents)
            return {"deleted": True, "cleanup_pending": False}


def _move_fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _move_resources(user_id, note_id, folder_id):
    notes = read_json_list(DATA_FILE, "笔记数据读取失败")
    note = next((item for item in notes if item.get("id") == note_id and item.get("user_id") == user_id), None)
    if not note or note.get("note_state") == "deleted" or note.get("source_type") == COURSE_REVIEW_NOTE:
        raise NoteMoveError("笔记不存在或已删除")
    if note.get("source_type") == "look":
        if _active_look_projection(normalize_note(note)) is None:
            raise NoteMoveError("课堂笔记当前不可用")
        account_id = (note.get("source") or {}).get("account_id")
        if not account_id:
            raise NoteMoveError("课堂笔记缺少账号归属")
        from services.tongji_account_service import AccountNotFoundError, get_tongji_account_service
        try:
            get_tongji_account_service().get_owned_account(user_id, account_id)
        except AccountNotFoundError as exc:
            raise NoteMoveError("课堂账号已解绑或无权访问") from exc
    folders = read_folders()
    folder = find_user_folder(folders, folder_id)
    if not folder or folder.get("user_id") != user_id:
        raise NoteMoveError("目标文件夹不存在或无权访问")
    if note.get("folder_id") == folder_id:
        raise NoteMoveError("笔记已在目标文件夹")
    previous = find_user_folder(folders, note.get("folder_id"))
    return notes, note, folder, previous


def note_move_snapshot(user_id, note_id, folder_id):
    if not all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)
               for value in (user_id, note_id, folder_id)):
        raise NoteMoveError("资源 ID 不明确")
    with _note_mutation_lock:
        _notes, note, folder, previous = _move_resources(user_id, note_id, folder_id)
        return {"note_hash": _move_fingerprint(note), "folder_hash": _move_fingerprint(folder),
                "note_title": note.get("title") or note_id,
                "from_name": (previous or {}).get("name") or "未分类", "to_name": folder["name"],
                "from_id": note.get("folder_id") or ""}


def move_note_to_folder(user_id, note_id, folder_id, expected, action_id):
    if not isinstance(action_id, str) or not re.fullmatch(r"[0-9a-f]{32}", action_id):
        raise NoteMoveError("操作 ID 无效")
    with _note_mutation_lock:
        raw_note = next((item for item in read_json_list(DATA_FILE, "笔记数据读取失败")
                         if item.get("id") == note_id and item.get("user_id") == user_id), None)
        if raw_note and raw_note.get("source_type") == "look":
            from services.tongji_account_service import get_tongji_account_service
            account_lock = get_tongji_account_service()._lock
        else:
            account_lock = nullcontext()
        with account_lock:
            current = note_move_snapshot(user_id, note_id, folder_id)
            if current != expected:
                raise NoteMoveError("笔记或文件夹已变化，请重新发起操作")
            notes, note, folder, _previous = _move_resources(user_id, note_id, folder_id)
            updated = {**_current_note_fields(note), "folder_id": folder_id, "updated_at": now_text(),
                       "_last_agent_move_action_id": action_id}
            write_json_list(DATA_FILE, [updated if item is note else item for item in notes])
            return {"note_id": note_id, "note_title": updated.get("title") or note_id,
                    "folder_id": folder_id, "folder_name": folder["name"]}


def reconcile_note_move(user_id, note_id, folder_id, action_id, expected):
    with _note_mutation_lock:
        note = next((item for item in read_json_list(DATA_FILE, "笔记数据读取失败")
                     if item.get("id") == note_id and item.get("user_id") == user_id), None)
        if (not note or note.get("_last_agent_move_action_id") != action_id
                or note.get("folder_id") != folder_id):
            return None
        return {"note_id": note_id, "note_title": note.get("title") or note_id,
                "folder_id": folder_id, "folder_name": expected["to_name"]}


def read_legacy_note(note_id):
    return next(
        (item for item in read_json_list(DATA_FILE, "笔记数据读取失败")
         if isinstance(item, dict) and str(item.get("id") or "") == str(note_id)),
        None,
    )


def check_look_note_identity(user_id, account_id, course_id, lecture_id, note_id):
    """Reject a raw Note with this source but a different published identity."""
    notes = [normalize_note(item) for item in read_json_list(DATA_FILE, "笔记数据读取失败")]
    existing = find_note_by_source(notes, user_id, "look", course_id, lecture_id, account_id)
    if existing and existing["id"] != note_id:
        raise LookNoteIdentityConflictError("课堂笔记与已发布结果身份不一致")


def user_notes(notes):
    user_id = current_user_id()
    return [
        note
        for note in notes
        if note.get("user_id") == user_id
        and note.get("note_state") != "deleted"
    ]


def find_user_note(notes, note_id):
    user_id = current_user_id()
    return next(
        (
            note
            for note in notes
            if note.get("id") == note_id
            and note.get("user_id") == user_id
            and note.get("note_state") != "deleted"
        ),
        None,
    )


def audio_filename_from_payload(payload, existing_note=None):
    payload = payload or {}
    has_audio_field = any(
        key
        in payload
        for key in ("source_audio", "audio_filename", "audio_file", "audio_file_name", "filename")
    )
    if has_audio_field:
        filename = (
            payload.get("audio_filename")
            or payload.get("source_audio")
            or payload.get("audio_file")
            or payload.get("audio_file_name")
            or payload.get("filename")
            or ""
        )
        return normalize_audio_filename(filename)

    if existing_note:
        return normalize_audio_filename(
            existing_note.get("audio_filename")
            or existing_note.get("source_audio")
            or existing_note.get("audio_file")
            or ""
        )
    return ""


def append_note_rewrite_version(notes, note_id, rewritten_content):
    rewritten_content = str(rewritten_content or "").strip()
    if not rewritten_content:
        return None

    for index, note in enumerate(notes):
        if note.get("id") == note_id and (not note.get("user_id") or note.get("user_id") == current_user_id()):
            updated_note = dict(note)
            rewrite_versions = normalize_rewrite_versions(updated_note.get("rewrite_versions", []))
            rewrite_version = normalize_rewrite_version({"rewritten_content": rewritten_content})
            rewrite_versions.append(rewrite_version)
            updated_note["rewrite_versions"] = rewrite_versions
            updated_note["rewritten_content"] = rewritten_content
            updated_note["updated_at"] = now_text()
            notes[index] = normalize_note(updated_note)
            return notes[index], rewrite_version
    return None, None


def build_note(payload, existing_note=None):
    payload = payload or {}
    title = str(payload.get("title", "")).strip()
    content = str(payload.get("content", "")).strip()

    if not title:
        return None, "笔记标题不能为空"
    if not content:
        return None, "笔记内容不能为空"

    if "folder_id" in payload:
        folder_id, folder_error = validate_folder_id(payload.get("folder_id"))
        if folder_error:
            return None, folder_error
    elif existing_note:
        folder_id = str(existing_note.get("folder_id") or "")
    else:
        folder_id = ""

    current_time = now_text()
    audio_filename = audio_filename_from_payload(payload, existing_note)

    if "rewrite_versions" in payload:
        if not isinstance(payload.get("rewrite_versions"), list):
            return None, "改写版本列表格式错误"
        rewrite_versions = normalize_rewrite_versions(payload.get("rewrite_versions"))
    elif existing_note:
        rewrite_versions = normalize_rewrite_versions(existing_note.get("rewrite_versions", []))
    else:
        rewrite_versions = []

    rewritten_content = (
        str(payload.get("rewritten_content") or "").strip()
        or (rewrite_versions[-1]["rewritten_content"] if rewrite_versions else "")
    )

    note = {
        "id": existing_note["id"] if existing_note else str(uuid.uuid4()),
        "user_id": existing_note.get("user_id") if existing_note else current_user_id(),
        "username": existing_note.get("username") if existing_note else current_username(),
        "title": title,
        "title_origin": "user" if (existing_note or {}).get("source_type") == "look" and "title" in payload and title != (existing_note or {}).get("title") else (existing_note or {}).get("title_origin", "user"),
        "content": content,
        "content_origin": "user_modified" if (existing_note or {}).get("source_type") == "look" and "content" in payload else (existing_note or {}).get("content_origin", "user_modified"),
        "source_type": (existing_note or {}).get("source_type", "manual"),
        "source": (existing_note or {}).get("source"),
        "analysis": (existing_note or {}).get("analysis", {}),
        "artifacts": (existing_note or {}).get("artifacts", {}) if (existing_note or {}).get("source_type") == "look" else payload.get("artifacts") if isinstance(payload.get("artifacts"), dict) else (existing_note or {}).get("artifacts", {}),
        "audio_filename": audio_filename,
        "tags": normalize_tags(payload.get("tags", [])),
        "rewritten_content": rewritten_content,
        "rewrite_versions": rewrite_versions,
        "folder_id": folder_id,
        "created_at": existing_note["created_at"] if existing_note else current_time,
        "updated_at": current_time,
    }
    if existing_note and existing_note.get("_last_agent_move_action_id"):
        note["_last_agent_move_action_id"] = existing_note["_last_agent_move_action_id"]
    validation_error = validate_client_artifact_references(payload, note["user_id"])
    if validation_error:
        return None, validation_error
    return normalize_note(note), None


def validate_client_artifact_references(payload, owner_user_id):
    """Reject client references that do not resolve inside the current user's roots."""
    payload = payload or {}
    fields = {
        "audio_filename": ("audio_filename", "source_audio", "audio_file", "audio_file_name", "filename"),
        "transcript_txt": ("transcript_txt",),
        "transcript_srt": ("transcript_srt",),
    }
    for kind, aliases in fields.items():
        if not any(alias in payload for alias in aliases):
            continue
        value = next((payload.get(alias) for alias in aliases if payload.get(alias)), "")
        if not value or value == "browser_voice_input":
            continue
        roots = (AUDIO_OUTPUT_FOLDER, UPLOAD_FOLDER) if kind == "audio_filename" else (AUDIO_OUTPUT_FOLDER,)
        try:
            for root in roots:
                try:
                    owned_artifact_path(root, owner_user_id, value)
                    break
                except ArtifactAccessError:
                    continue
            else:
                return "音频文件信息无效"
        except (TypeError, ValueError):
            return "音频文件信息无效"
    return None


def find_note_by_source(notes, owner_user_id, source_type, course_id, lecture_id, account_id=None):
    source_type = normalize_source_type(source_type)
    course_id, lecture_id = str(course_id or ""), str(lecture_id or "")
    return next(
        (
            note for note in notes
            if note.get("user_id") == str(owner_user_id)
            and note.get("source_type") == source_type
            and isinstance(note.get("source"), dict)
            and note["source"].get("course_id") == course_id
            and note["source"].get("lecture_id") == lecture_id
            and (source_type != "look" or account_id is not None and note["source"].get("account_id") == str(account_id))
        ),
        None,
    )


def _read_text(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _read_json(path, default):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default
    return value if isinstance(value, type(default)) else default


def artifact_path(note, key):
    """Return an owned output artifact path without expanding it into Note storage."""
    reference = (note.get("artifacts") or {}).get(key) if isinstance(note, dict) else ""
    try:
        return owned_artifact_path(AUDIO_OUTPUT_FOLDER, str((note or {}).get("user_id") or ""), reference)
    except (ArtifactAccessError, TypeError, ValueError):
        return None


def load_note_transcript(note, legacy_note=None):
    transcript = _read_json(artifact_path(note, "transcript_json"), {}) if artifact_path(note, "transcript_json") else {}
    utterances = transcript.get("utterances") if isinstance(transcript, dict) else []
    utterances = utterances if isinstance(utterances, list) else []
    segments = normalize_transcript_segments([
        {"text": item.get("transcript"), "start": item.get("start_time", 0) / 1000, "end": item.get("end_time", 0) / 1000}
        for item in utterances if isinstance(item, dict)
    ])
    text = str(transcript.get("text") or "") if isinstance(transcript, dict) else ""
    if not text:
        txt_path = artifact_path(note, "transcript_txt")
        text = _read_text(txt_path) if txt_path else ""
    legacy_note = legacy_note if isinstance(legacy_note, dict) else {}
    return {
        "transcript": text or str(legacy_note.get("transcript") or ""),
        "transcript_segments": segments or normalize_transcript_segments(legacy_note.get("transcript_segments")),
    }


def load_note_timeline(note, legacy_note=None):
    path = artifact_path(note, "timeline")
    return _read_text(path) if path else str((legacy_note or {}).get("timeline") or "")


def load_note_slides(note, legacy_note=None):
    path = artifact_path(note, "slides_index")
    if path:
        return normalize_slides(_read_json(path, {}).get("items", []))
    return normalize_slides((legacy_note or {}).get("slides"))


def _look_transcript_segments(output):
    utterances = _read_json(output / "transcript.json", {}).get("utterances", [])
    segments = []
    for item in utterances if isinstance(utterances, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            segments.append({
                "text": str(item.get("transcript") or "").strip(),
                "start": float(item.get("start_time")) / 1000,
                "end": float(item.get("end_time")) / 1000,
            })
        except (TypeError, ValueError):
            continue
    return normalize_transcript_segments(segments)


def _output_reference(output, filename, owner_user_id):
    path = output / filename
    if not path.is_file():
        return ""
    try:
        return artifact_reference_for_path(AUDIO_OUTPUT_FOLDER, owner_user_id, path)
    except ArtifactAccessError:
        return ""


def read_look_display(output):
    path = Path(output) / "lecture_display.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (not isinstance(payload, dict)
            or not isinstance(payload.get("title"), str)
            or not isinstance(payload.get("title_origin"), str)
            or not isinstance(payload.get("source"), dict)
            or any(not isinstance(key, str) or not isinstance(value, str)
                   for key, value in payload["source"].items())):
        return None
    return payload


def create_or_update_look_note(user_id, course_id, lecture_id, output_dir, *, course_name="", lecture_name="", lecture_date="", lecture_date_source="", lecture_sequence_label="", account_id="", username="", restore_deleted=False, expected_deleted_note=None, expected_deleted_token=None, before_sync=None, note_id=""):
    """Persist one user-scoped Note for a processed Look lecture without rerunning ASR."""
    with _note_mutation_lock:
        output = Path(output_dir)
        notes = [normalize_note(item) for item in read_json_list(DATA_FILE, "笔记数据读取失败")]
        if not account_id:
            raise ValueError("Look Note 同步必须提供 account_id")
        existing = find_note_by_source(notes, user_id, "look", course_id, lecture_id, account_id)
        # Deletion and synchronization share a lock so in-flight processing cannot revive a Note.
        if existing and existing.get("note_state") == "deleted":
            if (not restore_deleted or (expected_deleted_note is not None and existing != expected_deleted_note)
                    or (expected_deleted_token is not None and (not expected_deleted_token or existing.get("deletion_token") != expected_deleted_token))):
                return existing
        if before_sync:
            before_sync(existing)
        existing_source = (existing or {}).get("source") or {}
        if not lecture_date_source and lecture_date and lecture_date == existing_source.get("lecture_date"):
            lecture_date_source = existing_source.get("lecture_date_source", "")
        if restore_deleted:
            course_name = course_name or existing_source.get("course_name", "")
            lecture_name = lecture_name or existing_source.get("lecture_name", "")
            lecture_date = lecture_date or existing_source.get("lecture_date", "")
            lecture_date_source = lecture_date_source or existing_source.get("lecture_date_source", "")
        lecture_sequence_label = lecture_sequence_label or existing_source.get("lecture_sequence_label", "")
        analysis = _read_json(output / "lecture_analysis.json", {})
        artifacts = {key: _output_reference(output, filename, user_id) for key, filename in {
            "transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json",
            "timeline": "timeline.txt", "slides_index": "slides/index.json",
        }.items()}
        generated_content = _read_text(output / "notes.md")
        keep_user_content = bool(existing and existing.get("content_origin") == "user_modified")
        display_title = str(lecture_name or (existing or {}).get("title") or lecture_id)
        display_title_origin = "generated"
        source = {"course_id": str(course_id), "lecture_id": str(lecture_id), "course_name": course_name,
                  "lecture_name": lecture_name, "lecture_date": lecture_date, "lecture_date_source": lecture_date_source,
                  "lecture_sequence_label": lecture_sequence_label, "account_id": account_id}
        manifest = None
        manifest_failed = False
        active_generation = False
        committed_display = None
        if output.parent.name == "generations":
            try:
                from services.lecture_manifest_service import published_display, read_manifest

                manifest = read_manifest(output.parent.parent, {
                    "owner_user_id": str(user_id), "account_id": account_id,
                    "course_id": str(course_id), "lecture_id": str(lecture_id),
                })
                active = manifest.get("active_result") if isinstance(manifest, dict) else None
                active_generation = isinstance(active, dict) and active.get("run_id") == output.name
                if active_generation:
                    committed_display = published_display(manifest)
            except Exception:
                manifest_failed = True
        active = manifest.get("active_result") if isinstance(manifest, dict) else None
        if active_generation:
            display_source = committed_display.get("source") if isinstance(committed_display, dict) else existing_source
            display_title = str((committed_display or {}).get("title") or (existing or {}).get("title") or lecture_id)
            display_title_origin = str((committed_display or {}).get("title_origin") or "generated")
            for key in _LOOK_DISPLAY_SOURCE_KEYS:
                source[key] = str((display_source or {}).get(key) or "")
        display = {
            "title": display_title,
            "title_origin": display_title_origin,
            "source": {key: str(source.get(key) or "") for key in _LOOK_DISPLAY_SOURCE_KEYS},
        }
        if not active_generation and not manifest_failed:
            atomic_write_json(output / "lecture_display.json", display)
        preserve_existing_display = bool(existing) and (
            manifest_failed or (
                isinstance(active, dict) and active.get("display") is None
                and not (active_generation and committed_display is not None)))
        if existing and existing.get("title_origin") == "user":
            title, title_origin = existing.get("title") or display_title, "user"
        elif existing and preserve_existing_display:
            title, title_origin = existing.get("title") or display_title, existing.get("title_origin") or "generated"
        else:
            title, title_origin = display_title, display_title_origin
        if existing and preserve_existing_display:
            source = {**source, **{key: existing_source.get(key, "") for key in _LOOK_DISPLAY_SOURCE_KEYS}}
        if existing and note_id and existing["id"] != note_id:
            raise LookNoteIdentityConflictError("课堂笔记与已发布结果身份不一致")
        note = {**(existing or {}), "id": (existing or {}).get("id") or note_id or str(uuid.uuid4()), "title": title,
                "note_state": "active",
                "title_origin": title_origin, "content": (existing or {}).get("content") if keep_user_content else generated_content,
                "content_origin": "user_modified" if keep_user_content else "generated",
                "analysis": {"class_analysis": analysis.get("class_analysis") if isinstance(analysis.get("class_analysis"), dict) else {},
                             "notifications": analysis.get("notifications") if isinstance(analysis.get("notifications"), list) else []},
                "artifacts": artifacts,
                "source_type": "look", "source": source, "user_id": str(user_id),
                "username": (existing or {}).get("username") or username or current_username(),
                "created_at": (existing or {}).get("created_at") or now_text(), "updated_at": now_text()}
        normalized = normalize_note(note)
        if existing:
            notes = [normalized if item.get("id") == existing["id"] else item for item in notes]
        else:
            notes.append(normalized)
        write_notes(notes, restore_note_id=existing["id"] if existing and restore_deleted else "",
                    updated_note_ids=(existing["id"],) if existing else ())
        return normalized


def rollback_look_note_sync(owner_user_id, note_id, previous_note, expected_note):
    """Undo a failed publication only when the sync result is still untouched."""
    with _note_mutation_lock:
        notes = [normalize_note(item) for item in read_json_list(DATA_FILE, "笔记数据读取失败")]
        current = next((item for item in notes if item.get("id") == note_id and item.get("user_id") == owner_user_id), None)
        def comparable(note):
            value = normalize_note(note) or {}
            return {key: value.get(key) for key in (
                "id", "user_id", "source_type", "source", "title", "title_origin", "content", "content_origin",
                "analysis", "artifacts", "tags", "rewritten_content", "rewrite_versions",
                "folder_id", "audio_filename",
            )}
        deleted_snapshot = isinstance(previous_note, dict) and previous_note.get("note_state") == "deleted"
        generated_projection = current and current.get("content_origin") == "generated" and current.get("title_origin") != "user"
        if comparable(current) != comparable(expected_note) and not (deleted_snapshot and generated_projection):
            # Keep user edits when the generated projection no longer matches.
            return False
        if previous_note is None:
            notes = [item for item in notes if item is not current]
        else:
            restored = normalize_note(previous_note)
            notes = [restored if item is current else item for item in notes]
        write_notes(notes, restore_note_id=note_id if deleted_snapshot else "",
                    delete_note_id=note_id if deleted_snapshot else "", updated_note_ids=(note_id,))
        return True


def delete_look_note(owner_user_id, note_id, *, expected_revision=None):
    """Keep the complete normalized Note as a tombstone; never remove artifacts."""
    from routes.look_routes import _lecture_processing
    from services.processing_task_runtime import get_processing_task_service

    with _note_mutation_lock:
        notes = read_json_list(DATA_FILE, "笔记数据读取失败")
        current = next((item for item in notes if item.get("id") == note_id and item.get("user_id") == owner_user_id), None)
        if not current or current.get("source_type") != "look":
            raise LookNoteDeleteError("笔记不存在或无权访问", 404)
        if current.get("note_state") == "deleted":
            return None
        if expected_revision is not None:
            check_note_revision(_active_look_projection(normalize_note(current)) or current, expected_revision)
        source = current.get("source") or {}
        identity = {"owner_user_id": owner_user_id,
                    **{key: source.get(key) for key in ("account_id", "course_id", "lecture_id")}}
        if not all(isinstance(identity.get(key), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identity[key])
                   for key in ("account_id", "course_id", "lecture_id")):
            raise LookNoteDeleteError("课堂笔记来源身份无效")
    lease = _lecture_processing.registry.try_acquire(_lecture_processing.key(identity))
    if lease is None:
        raise LookNoteDeleteError("该课次正在处理或恢复中")
    try:
        # Live Look membership may require network I/O; never hold the JSON lock here.
        _notes, _note, verified_identity, verified = _look_delete_resources(owner_user_id, note_id, check_tasks=False)
        if verified_identity != identity:
            raise LookNoteDeleteError("课堂笔记身份已变化，请重新查询")
        service = get_processing_task_service()
        with service._lock, _note_mutation_lock:
            if expected_revision is not None:
                latest = next((n for n in read_notes() if n["id"] == note_id and n["user_id"] == owner_user_id), None)
                if not latest:
                    raise NoteConflictError()
                check_note_revision(latest, expected_revision)
            _check_look_delete_tasks(owner_user_id, {key: identity[key] for key in ("account_id", "course_id", "lecture_id")})
            return _delete_look_note_locked(owner_user_id, note_id, expected=verified, expected_identity=identity)
    finally:
        lease.release()


def _check_look_delete_tasks(owner_user_id, source):
    from services.processing_task_runtime import get_processing_task_service

    for task in get_processing_task_service().list_owned(owner_user_id):
        if not isinstance(task.get("source"), dict):
            raise LookNoteDeleteError("课次任务状态无法核验")
        if task["source"] == source and task.get("status") not in {"completed", "failed", "interrupted", "cancelled"}:
            raise LookNoteDeleteError("该课次已有活跃任务或任务状态无法核验")


def _look_delete_resources(owner_user_id, note_id, *, check_tasks=True, verify_access=True):
    from routes.look_routes import _lecture_processing, account_output_dir, current_look_lecture_access
    from services.lecture_manifest_service import read_manifest
    from services.tongji_account_service import TongjiAccountError, get_tongji_account_service

    notes = read_json_list(DATA_FILE, "笔记数据读取失败")
    matches = [note for note in notes if note.get("id") == note_id and note.get("user_id") == owner_user_id]
    if len(matches) != 1 or matches[0].get("source_type") != "look":
        raise LookNoteDeleteError("笔记不存在或无权访问", 404)
    note = matches[0]
    if note.get("note_state") == "deleted":
        raise LookNoteDeleteError("笔记已删除，请重新查询状态")
    source = note.get("source") or {}
    if not isinstance(source, dict):
        raise LookNoteDeleteError("课堂笔记来源身份无效")
    if not all(isinstance(source.get(key), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", source[key])
               for key in ("account_id", "course_id", "lecture_id")):
        raise LookNoteDeleteError("课堂笔记来源身份无效")
    identity = {"owner_user_id": owner_user_id, **{key: source[key] for key in ("account_id", "course_id", "lecture_id")}}
    if check_tasks:
        if _lecture_processing.registry.is_locked(_lecture_processing.key(identity)):
            raise LookNoteDeleteError("该课次正在处理或恢复中")
        _check_look_delete_tasks(owner_user_id, {key: identity[key] for key in ("account_id", "course_id", "lecture_id")})
    try:
        manager = get_tongji_account_service()
        if verify_access:
            current_look_lecture_access(manager, owner_user_id, source["account_id"], source["course_id"], source["lecture_id"])
        else:
            manager.get_owned_account(owner_user_id, source["account_id"])
        output = account_output_dir(owner_user_id, source["account_id"], source["course_id"], source["lecture_id"])
        manifest = read_manifest(output, identity)
        active = (manifest or {}).get("active_result") or {}
        latest = (manifest or {}).get("latest_attempt") or {}
        if (latest.get("status") == "processing" or
                latest.get("operation") == "regenerate" and latest.get("status") in {"partial", "interrupted"}):
            raise LookNoteDeleteError("该课次存在未完成的处理尝试")
        if active.get("status") != "completed" or not active.get("run_id") or active.get("note_id") != note_id:
            raise LookNoteDeleteError("课次已发布笔记身份与目标不一致")
        if _active_look_projection(normalize_note(note)) is None:
            raise LookNoteDeleteError("课堂笔记当前不可用")
    except TongjiAccountError as exc:
        raise LookNoteDeleteError("Look 账号已解绑或无权访问") from exc
    except Exception as exc:
        if isinstance(exc, LookNoteDeleteError):
            raise
        raise LookNoteDeleteError("Look 课次权限或已发布产物无法核验") from exc
    return notes, note, identity, {"note_hash": _move_fingerprint(note), "manifest_hash": _move_fingerprint(manifest),
                                   "source": {key: identity[key] for key in ("account_id", "course_id", "lecture_id")},
                                   "title": str(note.get("title") or note_id),
                                   "course_name": str(source.get("course_name") or source["course_id"]),
                                   "lecture_name": str(source.get("lecture_name") or source["lecture_id"])}


def _delete_look_note_locked(owner_user_id, note_id, *, expected=None, expected_identity=None, action_id=""):
    """Apply one checked tombstone transition while task and Note locks are held."""
    from services.look_cache_service import get_look_cache_service
    from services.tongji_account_service import get_tongji_account_service

    notes, note, identity, snapshot = _look_delete_resources(owner_user_id, note_id, check_tasks=False, verify_access=False)
    if ((expected is not None and snapshot != expected)
            or (expected_identity is not None and identity != expected_identity)):
        raise LookNoteDeleteError("笔记或已发布结果已变化，请重新创建提案")
    account_service = get_tongji_account_service()
    with account_service._lock:
        account_service.get_owned_account(owner_user_id, identity["account_id"])
        deleted = {**_current_note_fields(note), "note_state": "deleted", "deletion_token": uuid.uuid4().hex,
                   "updated_at": now_text(), "_look_delete_revision": uuid.uuid4().hex}
        if action_id:
            deleted["_last_agent_delete_action_id"] = action_id
        write_json_list(DATA_FILE, [deleted if item is note else item for item in notes])

    result = {"note_id": note_id, "note_state": "deleted", "deletion_token": deleted["deletion_token"]}
    source = (identity["account_id"], identity["course_id"], identity["lecture_id"])
    cache = get_look_cache_service()
    try:
        cache.update_lecture_note_state(owner_user_id, *source, note_status="deleted", note_id=note_id)
    except Exception:
        try:
            cache.invalidate_lecture_state(owner_user_id, *source)
        except Exception:
            result["cache_warning"] = "课次缓存无法更新，请刷新页面以读取笔记权威状态"
    return result


def look_note_delete_snapshot(owner_user_id, note_id):
    if not isinstance(note_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", note_id):
        raise LookNoteDeleteError("笔记 ID 无效", 400)
    _notes, _note, _identity, snapshot = _look_delete_resources(owner_user_id, note_id)
    return snapshot


def reconcile_look_note_delete(owner_user_id, note_id, action_id):
    with _note_mutation_lock:
        note = next((item for item in read_json_list(DATA_FILE, "笔记数据读取失败")
                     if item.get("id") == note_id and item.get("user_id") == owner_user_id), None)
        if (not note or note.get("source_type") != "look" or note.get("note_state") != "deleted"
                or note.get("_last_agent_delete_action_id") != action_id or not note.get("deletion_token")):
            return None
        return {"note_id": note_id, "note_state": "deleted", "deletion_token": note["deletion_token"]}


def delete_look_note_controlled(owner_user_id, note_id, expected, action_id):
    """Delete one active Look Note without touching the classroom's persisted artifacts."""
    if not isinstance(action_id, str) or not re.fullmatch(r"[0-9a-f]{32}", action_id):
        raise LookNoteDeleteError("操作 ID 无效", 400)
    from routes.look_routes import _lecture_processing
    from services.processing_task_runtime import get_processing_task_service

    source = expected.get("source") if isinstance(expected, dict) else None
    if not isinstance(source, dict) or set(source) != {"account_id", "course_id", "lecture_id"}:
        raise LookNoteDeleteError("删除目标快照无效", 400)
    identity = {"owner_user_id": owner_user_id, **source}
    lease = _lecture_processing.registry.try_acquire(_lecture_processing.key(identity))
    if lease is None:
        raise LookNoteDeleteError("该课次正在处理或恢复中")
    try:
        existing = reconcile_look_note_delete(owner_user_id, note_id, action_id)
        if existing:
            return existing
        _notes, _note, verified_identity, verified = _look_delete_resources(owner_user_id, note_id, check_tasks=False)
        if verified_identity != identity or verified != expected:
            raise LookNoteDeleteError("笔记或已发布结果已变化，请重新创建提案")
        service = get_processing_task_service()
        with service._lock, _note_mutation_lock:
            existing = reconcile_look_note_delete(owner_user_id, note_id, action_id)
            if existing:
                return existing
            _check_look_delete_tasks(owner_user_id, source)
            _notes, _note, current_identity, snapshot = _look_delete_resources(owner_user_id, note_id, check_tasks=False, verify_access=False)
            if current_identity != identity or snapshot != expected:
                raise LookNoteDeleteError("笔记或已发布结果已变化，请重新创建提案")
            return _delete_look_note_locked(owner_user_id, note_id, expected=expected, action_id=action_id)
    finally:
        lease.release()


def restore_look_note(owner_user_id, note_id):
    """Restore the owned Look snapshot without generation; return None if not found."""
    with _note_mutation_lock:
        notes = read_notes()
        for index, note in enumerate(notes):
            if note.get("id") == note_id and note.get("user_id") == owner_user_id and note.get("source_type") == "look":
                if note.get("note_state") != "deleted":
                    return note
                restored = {key: value for key, value in note.items() if key != "deletion_token"}
                restored.update(note_state="active", updated_at=now_text())
                notes[index] = restored
                write_notes(notes, restore_note_id=note_id, updated_note_ids=(note_id,))
                return restored
        return None


def rollback_look_note(snapshot, expected_note):
    """Undo publication only if the owned Look Note has not changed since sync."""
    if not expected_note or expected_note.get("note_state") != "active":
        return False
    with _note_mutation_lock:
        notes = read_notes()
        for index, note in enumerate(notes):
            if note.get("id") != expected_note.get("id") or note != expected_note or note.get("source_type") != "look":
                continue
            if snapshot is None:
                notes.pop(index)
            else:
                if snapshot.get("id") != note["id"] or snapshot.get("user_id") != note["user_id"] or snapshot.get("source_type") != "look":
                    return False
                notes[index] = snapshot
            write_notes(notes, restore_note_id=note["id"],
                        delete_note_id=note["id"] if snapshot and snapshot.get("note_state") == "deleted" else "",
                        updated_note_ids=(note["id"],))
            return True
        return False


def serialize_note_summary(note, preview_length=240):
    content = str(note.get("content") or note.get("preview") or "")
    return {
        "id": note.get("id", ""),
        "title": note.get("title", ""),
        "source_type": note.get("source_type", "manual"),
        "source": note.get("source"),
        "folder_id": note.get("folder_id", ""),
        "tags": note.get("tags", []),
        "created_at": note.get("created_at", ""),
        "updated_at": note.get("updated_at", ""),
        "preview": content[:preview_length],
        "has_analysis": bool((note.get("analysis") or {}).get("class_analysis")),
        "has_notices": bool((note.get("analysis") or {}).get("notifications")),
    }


def notes_filtered_by_folder(notes, folder_id):
    folder_id = str(folder_id or "").strip()
    if not folder_id:
        return notes, None

    valid_folder_id, error = validate_folder_id(folder_id)
    if error:
        return None, error
    return [note for note in notes if str(note.get("folder_id") or "") == valid_folder_id], None


def create_note(payload, *, creation_id=None):
    with _note_mutation_lock:
        notes = read_json_list(DATA_FILE, "笔记数据读取失败")
        if creation_id is not None:
            # Only trusted background jobs reserve creation IDs; payload IDs
            # remain ignored. This closes the Note/job journal crash window.
            creation_id = str(uuid.UUID(str(creation_id)))
            existing = next((item for item in notes if item.get("id") == creation_id), None)
            if existing is not None:
                if (existing.get("user_id") != current_user_id()
                        or existing.get("source_type", "manual") != "manual"
                        or str(existing.get("audio_filename") or "") != str((payload or {}).get("audio_filename") or "")):
                    return None, "笔记创建标识已不可用"
                return normalize_note(existing), None
        note, error = build_note(payload)
        if error:
            return None, error
        if creation_id is not None:
            note["id"] = creation_id
        notes.append(note)
        write_notes(notes)
        return note, None


def update_note(note_id, payload, expected=None):
    with _note_mutation_lock:
        note = find_user_note(read_notes(), note_id)
        if not note:
            return None, "未找到该笔记"
        if expected is not None:
            check_note_revision(note, expected)
        updated, error = build_note(payload, existing_note=note)
        if error:
            return None, error
        return commit_note_changes(note_id, note_revision(note), updated), None
