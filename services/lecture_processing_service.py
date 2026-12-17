"""In-process coordination primitives for canonical lecture processing."""

import json
import shutil
import uuid
from pathlib import Path, PurePosixPath
from threading import Lock, RLock
from services.storage_service import atomic_write_json
from services.processing_diagnostics import ProcessingFailure, log_processing_event, processing_error

from services.lecture_manifest_service import (
    ManifestValidationError,
    complete_attempt,
    create_attempt,
    generation_dir,
    interrupt_attempt,
    promote_staging_generation,
    processing_operation,
    read_manifest,
    staging_dir,
    update_attempt,
)


class _Lease:
    def __init__(self, registry, key, lock):
        self._registry = registry
        self._key = key
        self._lock = lock
        self._released = False

    def release(self):
        if self._released:
            return
        self._released = True
        self._lock.release()
        with self._registry._guard:
            if not self._lock.locked() and self._registry._locks.get(self._key) is self._lock:
                self._registry._locks.pop(self._key, None)

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback):
        self.release()


class KeyedLockRegistry:
    """A non-blocking per-lecture lock registry for one Flask process."""

    def __init__(self):
        self._guard = RLock()
        self._locks = {}

    @staticmethod
    def _key(value):
        if not isinstance(value, tuple) or len(value) != 4 or not all(str(item) for item in value):
            raise ValueError("课次处理标识无效")
        return tuple(str(item) for item in value)

    def try_acquire(self, value):
        key = self._key(value)
        with self._guard:
            lock = self._locks.setdefault(key, Lock())
            if not lock.acquire(blocking=False):
                return None
            return _Lease(self, key, lock)

    def is_locked(self, value):
        key = self._key(value)
        with self._guard:
            lock = self._locks.get(key)
            return bool(lock and lock.locked())


lecture_lock_registry = KeyedLockRegistry()


class LectureAlreadyProcessingError(RuntimeError):
    pass


class LectureProcessingService:
    """Coordinates one complete processing attempt without exposing staging results."""

    def __init__(self, registry=None):
        self.registry = registry or lecture_lock_registry

    @staticmethod
    def key(identity):
        return tuple(str(identity.get(name) or "") for name in ("owner_user_id", "account_id", "course_id", "lecture_id"))

    def is_processing(self, identity):
        return self.registry.is_locked(self.key(identity))

    @staticmethod
    def _validate_artifacts(stage, identity, artifacts, required=None):
        required = required or {"transcript_txt", "transcript_srt", "transcript_json", "timeline", "notes", "analysis"}
        if not isinstance(artifacts, dict) or not required.issubset(artifacts):
            raise RuntimeError("课堂处理产物不完整")
        root = Path(stage).resolve()
        for artifact in artifacts.values():
            if not isinstance(artifact, dict):
                raise RuntimeError("课堂处理产物不完整")
            relative = PurePosixPath(str(artifact.get("path") or ""))
            if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
                raise RuntimeError("课堂处理产物不完整")
            path = (root / relative).resolve()
            try:
                path.relative_to(root)
            except ValueError as exc:
                raise RuntimeError("课堂处理产物不完整") from exc
            if not path.is_file() or path.stat().st_size != artifact.get("bytes"):
                raise RuntimeError("课堂处理产物不完整")
        try:
            transcript = json.loads((root / artifacts["transcript_json"]["path"]).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
            raise RuntimeError("课堂处理产物不完整") from exc
        if not isinstance(transcript, dict) or any(str(transcript.get(key) or "") != str(identity[key]) for key in ("owner_user_id", "account_id", "course_id", "lecture_id")):
            raise RuntimeError("课堂处理产物身份不匹配")
        if "slides_index" in artifacts:
            return LectureProcessingService._validate_slide_images(root, identity, artifacts["slides_index"])
        return []

    @staticmethod
    def _validate_slide_images(root, identity, index_artifact):
        if index_artifact.get("path") != "slides/index.json":
            raise RuntimeError("Invalid slide index")
        try:
            index = json.loads((root / "slides/index.json").read_text(encoding="utf-8"))
            if not isinstance(index, dict) or not isinstance(index.get("items"), list):
                raise ValueError("Invalid slide index")
            if any(key in index and str(index[key]) != str(identity[key]) for key in ("course_id", "lecture_id")):
                raise ValueError("Invalid slide index identity")
            paths = []
            for item in index["items"]:
                filename = item.get("filename") if isinstance(item, dict) else None
                if not isinstance(filename, str) or not filename or filename in {".", "..", "index.json", "status.json"} or any(character in filename for character in "/\\:"):
                    raise ValueError("Invalid slide filename")
                image = (root / "slides" / filename).resolve()
                image.relative_to(root / "slides")
                if not image.is_file() or not image.stat().st_size:
                    raise ValueError("Missing slide image")
                paths.append("slides/" + filename)
            return paths
        except (OSError, ValueError, TypeError, UnicodeError) as exc:
            raise RuntimeError("Invalid saved slides") from exc

    def process(self, root, identity, *, operation="process", retry_run_id=None, pipeline, sync_note, find_note, artifact_builder, on_stage_change=None, restore_deleted_token="", before_publish=None, rollback_note=None):
        """Promote artifacts, synchronize a valid Note, then publish the Manifest."""
        operation = processing_operation(operation)
        key = self.key(identity)
        lease = self.registry.try_acquire(key)
        if lease is None:
            raise LectureAlreadyProcessingError("该课次正在处理中")
        try:
            def sync_and_publish(generation, attempt, artifacts, note_id):
                try:
                    previous_note = find_note(note_id)
                    note = sync_note(generation, note_id)
                    if not isinstance(note, dict) or note.get("id") != note_id or note.get("note_state") == "deleted":
                        raise RuntimeError("课堂笔记同步失败")
                    try:
                        published = complete_attempt(root, attempt, artifacts, note_id)
                    except Exception:
                        if rollback_note:
                            rollback_note(note_id, previous_note, note)
                        raise
                except Exception as exc:
                    # This helper is also used when retrying a promoted generation,
                    # outside the staging pipeline's failure handler.
                    details = processing_error(exc, "note_sync")
                    exc.task_error = details
                    log_processing_event("note_publish_failed", stage="note_sync", run_id=attempt["run_id"], error=exc)
                    update_attempt(root, identity, attempt, status="partial", stage="note_sync", artifacts=artifacts, error=details)
                    raise
                return published

            manifest = read_manifest(root, identity)
            if (manifest or {}).get("latest_attempt", {}).get("status") == "processing":
                interrupt_attempt(root, identity)
                manifest = read_manifest(root, identity)
            active = (manifest or {}).get("active_result") or {}
            latest = (manifest or {}).get("latest_attempt") or {}
            if (latest.get("operation") == operation and
                    (retry_run_id and retry_run_id == latest.get("run_id") or
                     retry_run_id is None and latest.get("status") in {"processing", "interrupted", "partial"})):
                restore_deleted_token = latest.get("restore_deleted_token", "")
            if latest.get("status") == "completed" and active.get("run_id") and (operation == "process" or latest.get("operation") == operation and retry_run_id == latest.get("run_id")):
                generation = generation_dir(root, active["run_id"])
                note = find_note(active.get("note_id") or "")
                if not note or note.get("note_state") != "deleted":
                    if before_publish:
                        before_publish()
                    note = sync_note(generation, active.get("note_id") or "")
                    if not isinstance(note, dict) or note.get("id") != active.get("note_id") or note.get("note_state") == "deleted":
                        raise RuntimeError("课堂笔记同步失败")
                return read_manifest(root, identity), False

            # A failure after promotion but before Manifest completion has all
            # artifacts in generations/<run_id>; do not restart its pipeline.
            retrying = latest.get("operation") == operation and (operation == "process" or retry_run_id == latest.get("run_id"))
            if operation != "reprocess" and retrying and latest.get("status") == "partial" and latest.get("stage") == "note_sync":
                generation = generation_dir(root, latest.get("run_id") or "")
                try:
                    self._validate_artifacts(generation, identity, latest.get("artifacts", {}))
                except RuntimeError:
                    pass
                else:
                    note_id = (find_note("") or {}).get("id") or uuid.uuid4().hex
                    if before_publish:
                        before_publish()
                    sync_and_publish(generation, latest, latest["artifacts"], note_id)
                    return read_manifest(root, identity), True

            if operation == "regenerate" and retrying:
                try:
                    retry_stage = staging_dir(root, latest["run_id"])
                    retry_artifacts = artifact_builder(retry_stage)
                    self._regeneration_inputs(retry_stage, identity, retry_artifacts)
                    for key in ("transcript_txt", "transcript_srt", "timeline", "slides_index"):
                        if retry_artifacts.get(key) != latest.get("artifacts", {}).get(key):
                            raise RuntimeError("Regeneration input changed after staging")
                    source_metadata = json.loads((generation_dir(root, active["run_id"]) / "transcript.json").read_text(encoding="utf-8"))
                    retry_metadata = json.loads((retry_stage / "transcript.json").read_text(encoding="utf-8"))
                    for metadata in (source_metadata, retry_metadata):
                        metadata.pop("notes_status", None)
                        metadata.pop("notes_error", None)
                    if retry_metadata != source_metadata:
                        raise RuntimeError("Regeneration transcript metadata changed after staging")
                    # Notes status is written into transcript.json after staging is seeded.
                    latest = update_attempt(root, identity, latest, artifacts=retry_artifacts)
                except RuntimeError:
                    retry_run_id = None
            attempt = create_attempt(root, identity, operation=operation, retry_run_id=retry_run_id,
                                     restore_deleted_token=restore_deleted_token)
            stage = staging_dir(root, attempt["run_id"])
            stage.mkdir(parents=True, exist_ok=True)
            first_stage = "notes" if operation == "regenerate" else "replay"
            attempt = update_attempt(root, identity, attempt, status="processing", stage=first_stage, clear_error=True)
            if on_stage_change:
                on_stage_change(first_stage, attempt)

            def report_stage(current_stage):
                update_attempt(root, identity, attempt, status="processing", stage=current_stage)
                if on_stage_change:
                    on_stage_change(current_stage, attempt)

            try:
                if operation == "regenerate" and not attempt.get("artifacts"):
                    if not active.get("run_id"):
                        raise RuntimeError("Cannot regenerate without an active generation")
                    source = generation_dir(root, active["run_id"])
                    inputs = self._regeneration_inputs(source, identity, active.get("artifacts", {}))
                    for relative in inputs:
                        target = stage / relative
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source / relative, target)
                    metadata_path = stage / "transcript.json"
                    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                    metadata.pop("notes_status", None)
                    metadata.pop("notes_error", None)
                    atomic_write_json(metadata_path, metadata)
                    attempt = update_attempt(root, identity, attempt, artifacts=artifact_builder(stage))
                pipeline_result = pipeline(
                    stage, False if operation == "reprocess" else self._verified_transcript_checkpoint(stage, identity, attempt.get("artifacts", {})), report_stage,
                )
                artifacts = artifact_builder(stage)
                if not getattr(pipeline_result, "llm_completed", True):
                    update_attempt(
                        root, identity, attempt, status="partial",
                        stage=getattr(pipeline_result, "failed_stage", "notes"), artifacts=artifacts,
                        error={"code": "LLM_PROCESSING_FAILED"},
                    )
                    raise ProcessingFailure(getattr(pipeline_result, "error", None) or
                                            processing_error(stage=getattr(pipeline_result, "failed_stage", "notes")))
                self._validate_artifacts(stage, identity, artifacts)
                update_attempt(root, identity, attempt, status="partial", stage="note_sync", artifacts=artifacts)
                if on_stage_change:
                    on_stage_change("note_sync", attempt)
                if before_publish:
                    before_publish()
                generation = promote_staging_generation(root, attempt["run_id"])
                note_id = (find_note("") or {}).get("id") or uuid.uuid4().hex
                sync_and_publish(generation, attempt, artifacts, note_id)
            except Exception as exc:
                current = read_manifest(root, identity) or {}
                if (current.get("active_result") or {}).get("run_id") == attempt["run_id"]:
                    raise
                latest = current.get("latest_attempt") or attempt
                checkpoint_root = stage if stage.is_dir() else generation_dir(root, attempt["run_id"])
                try:
                    checkpoint_artifacts = artifact_builder(checkpoint_root)
                except Exception:
                    checkpoint_artifacts = {}
                checkpoint = self._verified_transcript_checkpoint(checkpoint_root, identity, checkpoint_artifacts)
                status = "partial" if checkpoint else "failed"
                error_stage = latest.get("stage", "replay")
                details = getattr(exc, "task_error", None) or processing_error(exc, error_stage)
                log_processing_event("lecture_attempt_failed", stage=error_stage, run_id=attempt["run_id"], error=exc)
                try:
                    update_attempt(
                        root, identity, attempt, status=status, stage=latest.get("stage", "replay"),
                        artifacts=checkpoint_artifacts if checkpoint else {}, error=details,
                    )
                except ManifestValidationError:
                    pass
                exc.task_error = details
                raise
            return read_manifest(root, identity), True
        finally:
            lease.release()

    @staticmethod
    def _regeneration_inputs(source, identity, artifacts):
        required = {"transcript_txt", "transcript_srt", "transcript_json", "timeline"}
        names = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json", "timeline": "timeline.txt"}
        if not isinstance(artifacts, dict) or not required.issubset(artifacts):
            raise RuntimeError("Cannot regenerate without saved inputs")
        selected = {key: artifacts[key] for key in required}
        if any(not isinstance(selected[key], dict) or selected[key].get("path") != name for key, name in names.items()):
            raise RuntimeError("Invalid regeneration input paths")
        LectureProcessingService._validate_artifacts(source, identity, selected, required)
        root = Path(source).resolve()
        paths = list(names.values())
        try:
            status_path = (root / "slides/status.json").resolve()
            status_path.relative_to(root)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            if not isinstance(status, dict) or status.get("status") not in {"completed", "skipped_no_slides", "failed"}:
                raise ValueError("Invalid slide status")
            if not isinstance(status.get("count"), int) or isinstance(status["count"], bool) or status["count"] < 0:
                raise ValueError("Invalid slide count")
            paths.append("slides/status.json")
            index_artifact = artifacts.get("slides_index")
            if index_artifact is not None:
                image_paths = LectureProcessingService._validate_artifacts(source, identity, {**selected, "slides_index": index_artifact}, required)
                index = json.loads((root / "slides/index.json").read_text(encoding="utf-8"))
                if status["count"] != len(index["items"]):
                    raise ValueError("Invalid slide index count")
                paths.append("slides/index.json")
                paths.extend(image_paths)
            elif status["status"] == "completed" or status["count"] != 0:
                raise ValueError("Missing slide index")
        except (OSError, ValueError, TypeError) as exc:
            raise RuntimeError("Invalid saved slides for regeneration") from exc
        return paths

    @staticmethod
    def _verified_transcript_checkpoint(stage, identity, artifacts):
        required = {"transcript_txt", "transcript_srt", "transcript_json"}
        if not isinstance(artifacts, dict) or not required.issubset(artifacts):
            return False
        try:
            LectureProcessingService._validate_artifacts(stage, identity, {
                key: artifacts[key] for key in required
            }, required)
        except RuntimeError:
            return False
        return {key: artifacts[key] for key in required}
