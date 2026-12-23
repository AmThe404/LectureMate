"""Atomic manifest lifecycle for one canonical Look lecture directory."""

from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import uuid

from services.storage_service import atomic_write_json
from services.processing_diagnostics import processing_error
from services.lecture_recovery_service import read_recovery_state


class ManifestValidationError(ValueError):
    pass


_STATUSES = {"processing", "partial", "completed", "failed", "interrupted"}
_STAGES = {"replay", "audio", "asr", "timeline", "slides", "notes", "analysis", "note_sync"}
_IDENTITY_KEYS = ("owner_user_id", "account_id", "course_id", "lecture_id")
OPERATIONS = {"process", "regenerate", "reprocess"}


def processing_operation(operation=None, *, force=False):
    value = operation if operation is not None else "reprocess" if force else "process"
    if value not in OPERATIONS:
        raise ValueError("Invalid lecture processing operation")
    return value


def _now():
    return datetime.now(timezone.utc).isoformat()


def _root(path):
    return Path(path)


def _manifest_path(root):
    return _root(root) / "manifest.json"


def _safe_run_id(run_id):
    value = str(run_id or "")
    if not value or any(character in value for character in "/\\") or value in {".", ".."}:
        raise ManifestValidationError("处理状态无效")
    return value


def _identity(identity):
    if not isinstance(identity, dict):
        raise ManifestValidationError("处理状态无效")
    normalized = {key: str(identity.get(key) or "") for key in _IDENTITY_KEYS}
    if not all(normalized.values()):
        raise ManifestValidationError("处理状态无效")
    return normalized


def _validate_display(display):
    if (not isinstance(display, dict)
            or not isinstance(display.get("title"), str)
            or not isinstance(display.get("title_origin"), str)
            or not isinstance(display.get("source"), dict)
            or any(not isinstance(key, str) or not isinstance(value, str)
                   for key, value in display["source"].items())):
        raise ManifestValidationError("处理状态无效")


def _validate_attempt(attempt):
    if not isinstance(attempt, dict):
        raise ManifestValidationError("处理状态无效")
    _safe_run_id(attempt.get("run_id"))
    if attempt.get("status") not in _STATUSES or attempt.get("stage") not in _STAGES:
        raise ManifestValidationError("处理状态无效")
    if attempt.get("operation") not in OPERATIONS:
        raise ManifestValidationError("处理状态无效")
    if not isinstance(attempt.get("artifacts", {}), dict):
        raise ManifestValidationError("处理状态无效")
    recovery = attempt.get("recovery")
    if recovery is not None:
        if not isinstance(recovery, dict) or recovery.get("schema_version") != 1:
            raise ManifestValidationError("处理状态无效")
        audio = recovery.get("audio")
        if audio is not None:
            if (not isinstance(audio, dict) or audio.get("path") != "temp/audio.mp3"
                    or not isinstance(audio.get("bytes"), int) or isinstance(audio.get("bytes"), bool)
                    or audio.get("bytes") < 1):
                raise ManifestValidationError("处理状态无效")
        remote = recovery.get("remote_task")
        if remote is not None and (not isinstance(remote, dict)
                                   or not isinstance(remote.get("task_id"), str) or not remote["task_id"].strip()):
            raise ManifestValidationError("处理状态无效")
        if recovery.get("submission") not in {None, "submitting", "submitted", "unknown"}:
            raise ManifestValidationError("处理状态无效")
    token = attempt.get("restore_deleted_token", "")
    if not isinstance(token, str) or token and (len(token) != 32 or any(char not in "0123456789abcdef" for char in token)):
        raise ManifestValidationError("处理状态无效")


def _validate_manifest(manifest, identity):
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ManifestValidationError("处理状态无效")
    if manifest.get("identity") != _identity(identity):
        raise ManifestValidationError("处理状态无效")
    latest = manifest.get("latest_attempt")
    if latest is not None:
        _validate_attempt(latest)
    active = manifest.get("active_result")
    if active is not None:
        if not isinstance(active, dict) or active.get("status") != "completed":
            raise ManifestValidationError("处理状态无效")
        _safe_run_id(active.get("run_id"))
        if not isinstance(active.get("artifacts", {}), dict):
            raise ManifestValidationError("处理状态无效")
        if active.get("display") is not None:
            _validate_display(active["display"])
    return manifest


def read_manifest(root, identity):
    path = _manifest_path(root)
    if not path.is_file():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestValidationError("处理状态无效") from exc
    return deepcopy(_validate_manifest(manifest, identity))


def published_display(manifest):
    """Return committed display metadata, including legacy interrupted snapshots."""
    if not isinstance(manifest, dict):
        return None
    active = manifest.get("active_result") if isinstance(manifest.get("active_result"), dict) else {}
    display = active.get("display")
    if isinstance(display, dict):
        return deepcopy(display)
    latest = manifest.get("latest_attempt") if isinstance(manifest.get("latest_attempt"), dict) else {}
    if latest.get("run_id") == active.get("run_id"):
        return None
    pending = latest.get("pending_display")
    if pending is None:
        return None
    _validate_display(pending)
    return deepcopy(pending)


def write_manifest(root, manifest):
    identity = manifest.get("identity") if isinstance(manifest, dict) else None
    _validate_manifest(manifest, identity)
    atomic_write_json(_manifest_path(root), manifest)


def create_attempt(root, identity, *, operation=None, retry_run_id=None, force=False, restore_deleted_token=""):
    operation = processing_operation(operation, force=force)
    normalized_identity = _identity(identity)
    manifest = read_manifest(root, normalized_identity)
    old_run_id = None
    if manifest is None:
        manifest = {"schema_version": 1, "identity": normalized_identity, "latest_attempt": None, "active_result": None}
    else:
        latest = manifest.get("latest_attempt") or {}
        old_run_id = latest.get("run_id")
        retry_statuses = {"processing", "partial", "interrupted", "failed"}
        same_run = bool(retry_run_id) and retry_run_id == latest.get("run_id") and latest.get("status") in retry_statuses
        # A process task may be bound to a run that started as an explicit
        # reprocess (for example after recovering its remote task). Retrying
        # that same task must keep resuming the same run even after a later
        # partial model failure, instead of extracting and submitting again.
        explicit_retry = same_run and (
            latest.get("operation") == operation
            or (operation == "process" and latest.get("operation") == "reprocess")
        )
        recovery = latest.get("recovery") if isinstance(latest.get("recovery"), dict) else {}
        pending_recovery = any(recovery.get(key) for key in ("audio", "remote_task", "submission", "transcript"))
        unresolved_submission = bool(recovery.get("remote_task")) or recovery.get("submission") in {"submitting", "unknown"}
        implicit_process = (operation == "process" and not retry_run_id and latest.get("operation") == "process"
                            and (latest.get("status") in {"partial", "processing", "interrupted", "completed"}
                                 or (latest.get("status") == "failed" and pending_recovery)))
        # An ordinary process must continue its own interrupted/partial run, a
        # failed run with unresolved recovery, or an interrupted reprocess
        # whose remote submission state is unknown; otherwise it would submit
        # a duplicate Bcut task. Other interrupted reprocess runs and every new
        # explicit reprocess start fresh.
        pending_process = (operation == "process" and (
            (latest.get("status") == "failed" and pending_recovery)
            or (latest.get("status") == "interrupted" and latest.get("operation") == "reprocess"
                and unresolved_submission)))
        if explicit_retry or implicit_process or pending_process:
            return deepcopy(latest)
        active = manifest.get("active_result")
        if isinstance(active, dict) and active.get("display") is None:
            pending = published_display(manifest)
            if pending is not None:
                active["display"] = pending
    now = _now()
    attempt = {
        "run_id": uuid.uuid4().hex,
        "operation": operation,
        "status": "processing",
        "stage": "replay",
        "artifacts": {},
        "restore_deleted_token": restore_deleted_token,
        "started_at": now,
        "updated_at": now,
    }
    manifest["latest_attempt"] = attempt
    write_manifest(root, manifest)
    if old_run_id and old_run_id != attempt["run_id"]:
        import shutil
        shutil.rmtree(staging_dir(root, old_run_id) / "temp", ignore_errors=True)
    return deepcopy(attempt)


def update_attempt(root, identity, attempt, *, status=None, stage=None, artifacts=None, error=None, clear_error=False, recovery=None, clear_recovery=False, checkpoint_commitment=False):
    manifest = read_manifest(root, identity)
    if not manifest or manifest.get("latest_attempt", {}).get("run_id") != attempt.get("run_id"):
        raise ManifestValidationError("处理状态无效")
    latest = manifest["latest_attempt"]
    if status is not None:
        latest["status"] = status
    if stage is not None:
        latest["stage"] = stage
    if artifacts is not None:
        latest["artifacts"] = deepcopy(artifacts)
    if checkpoint_commitment:
        latest["checkpoint_commitment"] = True
    if clear_recovery:
        latest.pop("recovery", None)
    if recovery is not None:
        if not isinstance(recovery, dict):
            raise ManifestValidationError("处理状态无效")
        recovery_identity = recovery.get("identity")
        if isinstance(recovery_identity, dict) and recovery_identity:
            if any(str(recovery_identity.get(key) or "") != str(manifest["identity"].get(key) or "") for key in _IDENTITY_KEYS):
                raise ManifestValidationError("处理状态无效")
        latest["recovery"] = deepcopy(recovery)
    if error is not None:
        latest["error"] = processing_error(stage=latest["stage"], code=str(error.get("code") or "PROCESSING_FAILED"))
    elif clear_error:
        latest.pop("error", None)
    latest["updated_at"] = _now()
    _validate_attempt(latest)
    write_manifest(root, manifest)
    return deepcopy(latest)


def interrupt_attempt(root, identity):
    """Persist a processing attempt whose in-process executor no longer exists."""
    manifest = read_manifest(root, identity)
    latest = (manifest or {}).get("latest_attempt") or {}
    if latest.get("status") != "processing":
        return deepcopy(latest) if latest else None
    return update_attempt(
        root, identity, latest, status="interrupted", stage=latest.get("stage", "replay"),
        error={"code": "PROCESSING_INTERRUPTED"},
    )


def attempt_remote_task(root, identity, run_id):
    """Return the Bcut task id recorded for one run, or ``None`` when absent/conflicting.

    The staging recovery record (read through the standard recovery reader, so
    its identity, run id and submission state are validated) is the authority.
    A missing, damaged or foreign record returns ``None`` even when the
    manifest summary still names a task: the resume then fails closed instead
    of accepting a summary-only value. When the record names a task, the
    manifest summary must agree with it.
    """
    run_id = str(run_id or "")
    if not run_id:
        return None
    manifest = read_manifest(root, identity) or {}
    latest = manifest.get("latest_attempt") or {}
    if latest.get("run_id") != run_id:
        return None
    private_recovery, private_state = read_recovery_state(staging_dir(root, run_id), identity, run_id)
    if private_state != "ok":
        return None
    private_task = str(((private_recovery.get("remote_task") or {}).get("task_id")) or "").strip()
    if not private_task:
        return None
    summary = latest.get("recovery") if isinstance(latest.get("recovery"), dict) else {}
    summary_task = str(((summary.get("remote_task") or {}).get("task_id")) or "").strip()
    if summary_task and summary_task != private_task:
        return None
    return private_task


def staging_dir(root, run_id):
    return _root(root) / ".staging" / _safe_run_id(run_id)


def generation_dir(root, run_id):
    return _root(root) / "generations" / _safe_run_id(run_id)


def promote_staging_generation(root, run_id):
    source = staging_dir(root, run_id)
    target = generation_dir(root, run_id)
    if not source.is_dir() or target.exists():
        raise ManifestValidationError("处理状态无效")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(source, target)
    except OSError as exc:
        raise ManifestValidationError("处理状态无效") from exc
    import shutil
    shutil.rmtree(target / "temp", ignore_errors=True)
    return target


def complete_attempt(root, attempt, artifacts, note_id, *, display=None):
    manifest = read_manifest(root, attempt.get("identity") or _identity_from_manifest(root))
    if not manifest or manifest.get("latest_attempt", {}).get("run_id") != attempt.get("run_id"):
        raise ManifestValidationError("处理状态无效")
    now = _now()
    latest = manifest["latest_attempt"]
    latest.update({"status": "completed", "stage": "note_sync", "artifacts": deepcopy(artifacts), "updated_at": now, "completed_at": now})
    latest.pop("error", None)
    latest.pop("recovery", None)
    active = {"run_id": latest["run_id"], "status": "completed", "artifacts": deepcopy(artifacts), "note_id": str(note_id or ""), "completed_at": now}
    if display is not None:
        _validate_display(display)
        active["display"] = deepcopy(display)
    manifest["active_result"] = active
    write_manifest(root, manifest)
    return deepcopy(manifest)


def _identity_from_manifest(root):
    try:
        manifest = json.loads(_manifest_path(root).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestValidationError("处理状态无效") from exc
    return _identity(manifest.get("identity"))
