"""Per-run recovery points for Look lecture processing.

The manifest owns published state. This module only owns the private staging
recovery file used to resume the same run after a network failure or restart.
It never stores signed media URLs, cookies, or credentials.
"""

import json
from pathlib import Path
from threading import RLock

from services.storage_service import atomic_write_json


RECOVERY_FILENAME = "recovery.json"
_IDENTITY_KEYS = ("owner_user_id", "account_id", "course_id", "lecture_id")
_TRANSCRIPT_FILES = {
    "transcript_txt": "transcript.txt",
    "transcript_srt": "transcript.srt",
    "transcript_json": "transcript.json",
}
_MISSING = object()
_lock = RLock()


class RecoveryValidationError(ValueError):
    """The private recovery point is malformed or belongs to another lecture."""

    code = "RECOVERY_RECORD_INVALID"


def recovery_path(output):
    return Path(output) / RECOVERY_FILENAME


def staging_recovery_dir(root, run_id):
    """The private staging directory holding one run's recovery record."""
    return Path(root) / ".staging" / str(run_id)


def read_staging_recovery(root, identity=None, run_id=None):
    """Read the validated recovery record of one run from its staging directory.

    Returns ``(recovery, state)`` where state is ``ok``, ``missing`` or
    ``invalid`` (damaged or bound to another lecture/run). The lecture root
    never holds the private recovery record.
    """
    if not run_id:
        return _empty_recovery(identity), "missing"
    return read_recovery_state(staging_recovery_dir(root, run_id), identity, run_id)


def normalize_identity(identity):
    if not isinstance(identity, dict):
        return {}
    return {key: str(identity.get(key) or "") for key in _IDENTITY_KEYS if identity.get(key) is not None}


def _empty_recovery(identity=None):
    return {"schema_version": 1, "identity": normalize_identity(identity), "run_id": None, "audio": None,
            "remote_task": None, "submission": None, "transcript": None}


def _validate_identity(identity, expected):
    normalized = normalize_identity(identity)
    expected = normalize_identity(expected)
    if expected and any(normalized.get(key) != value for key, value in expected.items()):
        raise RecoveryValidationError("Recovery identity does not match the lecture")
    if normalized and not all(normalized.get(key) for key in _IDENTITY_KEYS):
        raise RecoveryValidationError("Recovery identity is incomplete")
    return normalized


def validate_transcript_payload(payload, identity=None):
    """Reject a transcript that cannot safely serve as a recovery point."""
    if not isinstance(payload, dict):
        raise RecoveryValidationError("Invalid transcript payload")
    expected = normalize_identity(identity)
    if expected and any(str(payload.get(key) or "") != value for key, value in expected.items()):
        raise RecoveryValidationError("Transcript identity does not match the lecture")
    utterances = payload.get("utterances")
    if not isinstance(utterances, list) or not utterances:
        raise RecoveryValidationError("Invalid transcript utterances")
    for item in utterances:
        if not isinstance(item, dict):
            continue
        text = str(item.get("transcript") or "").strip()
        try:
            start, end = float(item.get("start_time")), float(item.get("end_time"))
        except (TypeError, ValueError):
            continue
        if text and start >= 0 and end >= start:
            return payload
    raise RecoveryValidationError("Invalid transcript utterances")


def _validate_recovery(payload, expected_identity=None, expected_run_id=None):
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise RecoveryValidationError("Invalid recovery record")
    identity = _validate_identity(payload.get("identity"), expected_identity)
    run_id = payload.get("run_id")
    if run_id is not None:
        if (not isinstance(run_id, str) or not run_id.strip()
                or any(character in run_id for character in "/\\") or run_id in {".", ".."}):
            raise RecoveryValidationError("Invalid recovery run id")
    if expected_run_id is not None and str(run_id or "") != str(expected_run_id):
        raise RecoveryValidationError("Recovery run id does not match")
    audio = payload.get("audio")
    if audio is not None:
        if not isinstance(audio, dict):
            raise RecoveryValidationError("Invalid audio recovery")
        relative = str(audio.get("path") or "")
        if relative != "temp/audio.mp3":
            raise RecoveryValidationError("Invalid audio recovery path")
        size = audio.get("bytes")
        if not isinstance(size, int) or isinstance(size, bool) or size < 1:
            raise RecoveryValidationError("Invalid audio recovery size")
        duration = audio.get("duration_seconds")
        if duration is not None and (not isinstance(duration, (int, float)) or isinstance(duration, bool) or duration < 0):
            raise RecoveryValidationError("Invalid audio recovery duration")
    remote = payload.get("remote_task")
    if remote is not None:
        if not isinstance(remote, dict) or not isinstance(remote.get("task_id"), str) or not remote["task_id"].strip():
            raise RecoveryValidationError("Invalid remote task recovery")
    submission = payload.get("submission")
    if submission not in {None, "submitting", "submitted", "unknown"}:
        raise RecoveryValidationError("Invalid submission state")
    if submission == "submitted" and remote is None:
        raise RecoveryValidationError("Submitted recovery is missing its remote task")
    if remote is not None and submission != "submitted":
        raise RecoveryValidationError("Remote task recovery has an inconsistent submission state")
    transcript = payload.get("transcript")
    if transcript is not None:
        if not isinstance(transcript, dict):
            raise RecoveryValidationError("Invalid transcript recovery")
        normalized_transcript = {}
        for key, filename in _TRANSCRIPT_FILES.items():
            artifact = transcript.get(key)
            if not isinstance(artifact, dict) or artifact.get("path") != filename:
                raise RecoveryValidationError("Invalid transcript recovery path")
            size = artifact.get("bytes")
            if not isinstance(size, int) or isinstance(size, bool) or size < 1:
                raise RecoveryValidationError("Invalid transcript recovery size")
            digest = artifact.get("sha256")
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(character not in "0123456789abcdef" for character in digest)):
                raise RecoveryValidationError("Invalid transcript recovery digest")
            normalized_transcript[key] = {"path": filename, "bytes": size, "sha256": digest}
        transcript = normalized_transcript
    return {"schema_version": 1, "identity": identity, "run_id": run_id, "audio": audio, "remote_task": remote,
            "submission": submission, "transcript": transcript}


def validate_recovery(payload, identity=None, run_id=None):
    """Validate a recovery record or manifest summary without writing it."""
    return _validate_recovery(payload, identity, run_id)


def _unresolved_summary(summary):
    return bool(summary.get("remote_task")) or summary.get("submission") in {"submitting", "unknown", "submitted"}


def reconcile_recovery(recovery, summary, identity=None, run_id=None):
    """Cross-check a valid private recovery point with the manifest summary.

    The private file is written before the manifest summary, so it may be newer
    (for example a task id or transcript checkpoint not yet copied to the
    manifest). It must never be weaker than a pending submission recorded by the
    manifest: in that case the original remote task is reused when the summary
    names it, otherwise the run fails closed instead of creating another task.
    """
    recovery = _validate_recovery(recovery, identity, run_id)
    if not isinstance(summary, dict):
        return recovery
    try:
        normalized = _validate_recovery(summary, identity, run_id)
    except RecoveryValidationError:
        if not _unresolved_summary(summary):
            return recovery
        raw_remote = summary.get("remote_task") if isinstance(summary.get("remote_task"), dict) else {}
        raw_task = str(raw_remote.get("task_id") or "").strip()
        private_task = str((recovery.get("remote_task") or {}).get("task_id") or "").strip()
        if raw_task and private_task and raw_task != private_task:
            raise RecoveryValidationError("Recovery remote task conflicts with the manifest")
        if recovery.get("transcript") or private_task:
            return recovery
        raise RecoveryValidationError("Recovery conflicts with the manifest submission state")
    private_task = str((recovery.get("remote_task") or {}).get("task_id") or "").strip()
    summary_task = str((normalized.get("remote_task") or {}).get("task_id") or "").strip()
    if summary_task and private_task and summary_task != private_task:
        raise RecoveryValidationError("Recovery remote task conflicts with the manifest")
    if recovery.get("transcript"):
        return recovery
    if private_task:
        return recovery
    if summary_task:
        return {**recovery, "remote_task": {"task_id": summary_task}, "submission": "submitted"}
    if _unresolved_summary(normalized):
        if recovery.get("submission") in {"submitting", "unknown"}:
            return recovery
        raise RecoveryValidationError("Recovery conflicts with the manifest submission state")
    return recovery


def read_recovery_state(output, identity=None, run_id=None):
    """Return (recovery, state) where state distinguishes missing from damaged records."""
    path = recovery_path(output)
    if not path.is_file():
        return _empty_recovery(identity), "missing"
    try:
        with _lock:
            payload = json.loads(path.read_text(encoding="utf-8"))
        return _validate_recovery(payload, identity, run_id), "ok"
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecoveryValidationError):
        return _empty_recovery(identity), "invalid"


def read_recovery(output, identity=None, run_id=None):
    return read_recovery_state(output, identity, run_id)[0]


def restore_recovery(output, summary, identity=None, run_id=None, *, state="missing"):
    """Restore a missing or damaged private record from the manifest summary.

    A damaged private record without a trusted summary is rejected so the run
    cannot silently fall back to uploading and creating another remote task.
    """
    if isinstance(summary, dict):
        try:
            restored = _validate_recovery(summary, identity, run_id)
        except RecoveryValidationError:
            if any(summary.get(key) for key in ("audio", "remote_task", "submission", "transcript")):
                raise
            restored = None
        if restored is not None and any(
            restored.get(key) for key in ("audio", "remote_task", "submission", "transcript")
        ):
            if state != "invalid" or _unresolved_summary(restored) or restored.get("transcript"):
                write_recovery(output, restored, identity, run_id)
                return restored
    if state == "invalid":
        raise RecoveryValidationError("Recovery record is damaged and cannot be verified")
    return _empty_recovery(identity)


def write_recovery(output, recovery, identity=None, run_id=None):
    normalized = _validate_recovery(recovery, identity, run_id)
    with _lock:
        atomic_write_json(recovery_path(output), normalized)
    return normalized


def update_recovery(output, identity=None, *, run_id=None, audio=_MISSING, remote_task=_MISSING,
                    submission=_MISSING, transcript=_MISSING):
    current = read_recovery(output, identity, run_id)
    if audio is not _MISSING:
        current["audio"] = audio
    if remote_task is not _MISSING:
        current["remote_task"] = remote_task
    if submission is not _MISSING:
        current["submission"] = submission
    if transcript is not _MISSING:
        current["transcript"] = transcript
    return write_recovery(output, current, identity, run_id)


def audio_recovery_path(output, recovery):
    audio = (recovery or {}).get("audio")
    if not isinstance(audio, dict) or audio.get("path") != "temp/audio.mp3":
        return None
    root = Path(output).resolve()
    path = (root / audio["path"]).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path


def validated_audio_recovery(output, identity, audio_service, recovery):
    """Return the verified temp audio path for this run, or None."""
    audio = (recovery or {}).get("audio")
    path = audio_recovery_path(output, recovery)
    if path is None or not path.is_file() or path.stat().st_size != audio.get("bytes"):
        return None
    try:
        audio_service.inspect_mp3(path)
    except Exception:
        return None
    duration = audio_service.probe_media_duration(path)
    recorded = audio.get("duration_seconds")
    if recorded is not None and (duration is None or abs(float(duration) - float(recorded)) > 0.5):
        return None
    return path
