"""In-process coordination primitives for canonical lecture processing."""

import inspect
import json
import shutil
import time
import uuid
from pathlib import Path, PurePosixPath
from threading import Lock, RLock
from services.bcut_asr_service import DeferredRetry
from services.storage_service import atomic_write_json
from services.processing_diagnostics import ProcessingFailure, log_processing_event, processing_error

from services.lecture_recovery_service import RecoveryValidationError
from services.lecture_manifest_service import (
    ManifestValidationError,
    attempt_remote_task,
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


_DISPLAY_SOURCE_KEYS = ("course_name", "lecture_name", "lecture_date", "lecture_date_source", "lecture_sequence_label")


def _note_display_snapshot(note):
    if not isinstance(note, dict):
        return None
    source = note.get("source") if isinstance(note.get("source"), dict) else {}
    return {
        "title": str(note.get("title") or ""),
        "title_origin": str(note.get("title_origin") or ""),
        "source": {key: str(source.get(key) or "") for key in _DISPLAY_SOURCE_KEYS},
    }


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

    def process(self, root, identity, *, operation="process", retry_run_id=None, pipeline, sync_note, find_note, artifact_builder, on_stage_change=None, restore_deleted_token="", before_publish=None, rollback_note=None, on_deferred_retry=None, max_wait_seconds=None, poll_budget=None, on_poll_state=None, waiting_state=None, allow_waiting_resume=None, verify_task_claim=None, task_retry=False):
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
                    from services.note_service import read_look_display

                    display = read_look_display(generation) or _note_display_snapshot(note)
                    if not display.get("title") and not any(display.get("source", {}).values()):
                        display = None
                    try:
                        published = complete_attempt(root, attempt, artifacts, note_id, display=display)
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

            def reject_claim(run_id):
                # The persisted task record no longer holds the claim for this
                # run (cancelled, completed or rebound): the run must not
                # continue or publish, and the old result stays untouched.
                details = {"code": "ASR_RECOVERY_CONFLICT",
                           "message": "处理任务认领已失效，不能继续该次处理，请重新开始处理"}
                exc = ProcessingFailure(details)
                exc.task_error = details
                log_processing_event("lecture_resume_rejected", stage="asr", run_id=run_id, error=exc)
                raise exc

            def reject_binding(run_id):
                # The task is bound to a run or operation that no longer
                # matches the recorded attempt: the retry must not create a
                # new run (which would fetch, extract, upload and submit
                # again), call the remote service or publish.
                details = {"code": "ASR_RECOVERY_CONFLICT",
                           "message": "处理任务与当前处理批次不一致，不能继续该次处理，请重新开始处理"}
                exc = ProcessingFailure(details)
                exc.task_error = details
                log_processing_event("lecture_resume_rejected", stage="asr", run_id=run_id, error=exc)
                raise exc

            def reject_resume(run_id):
                details = {"code": "ASR_RECOVERY_CONFLICT",
                           "message": "恢复记录与等待中的远端任务不一致，请重试该任务"}
                exc = ProcessingFailure(details)
                exc.task_error = details
                log_processing_event("lecture_resume_rejected", stage="asr", run_id=run_id, error=exc)
                raise exc

            bound_run = str(retry_run_id or "").strip()
            waiting = waiting_state if isinstance(waiting_state, dict) else {}
            waiting_run = str(waiting.get("run_id") or "").strip()
            parked = any(key in waiting for key in ("token", "next_at", "remote_task_id", "operation"))
            manifest = read_manifest(root, identity)
            latest = (manifest or {}).get("latest_attempt") or {}
            recovery_point = None
            if parked:
                expected_remote = str(waiting.get("remote_task_id") or "").strip()
                expected_operation = str(waiting.get("operation") or "").strip()
                if (not waiting_run or waiting_run != bound_run or not expected_remote or not expected_operation
                        or not str(waiting.get("token") or "").strip()
                        or latest.get("run_id") != waiting_run or latest.get("operation") != expected_operation
                        or latest.get("status") not in {"processing", "partial", "interrupted"}):
                    reject_resume(waiting_run)
                if allow_waiting_resume is not None and not allow_waiting_resume(waiting_run):
                    reject_resume(waiting_run)
                if attempt_remote_task(root, identity, waiting_run) != expected_remote:
                    recovery_point = self._waiting_recovery_point(
                        root, identity, waiting_run, latest, expected_operation)
                    if recovery_point is None:
                        reject_resume(waiting_run)
                operation = expected_operation
                resumed_run = waiting_run
                if recovery_point is not None:
                    # A verified local recovery point has consumed the remote
                    # result. The task must still hold the claim for this run
                    # before anything is persisted or cleared: an invalid
                    # claim must not touch the manifest, the residual wait or
                    # publish the promoted generation.
                    if verify_task_claim and not verify_task_claim(resumed_run):
                        reject_claim(resumed_run)
                    # End the residual wait under the run lock, after
                    # validating the claim and before resuming or publishing.
                    clear_waiting = getattr(on_stage_change, "on_waiting_retry_cleared", None)
                    pending = getattr(on_stage_change, "on_waiting_retry_pending", None)
                    if pending is not None and pending() is True:
                        # Persist the checkpoint commitment BEFORE the residual
                        # wait is cleared: an exit between the two writes still
                        # leaves the claimed waiting record in place, so the
                        # restart resumes the same deferred recovery under the
                        # lock instead of starting a fresh remote round.
                        update_attempt(root, identity, latest, checkpoint_commitment=True)
                    if clear_waiting and clear_waiting():
                        # A residual waiting record was actually cleared: keep
                        # the evidence that this run must recover from the
                        # local checkpoint, never from a fresh remote round
                        # (idempotent when the pending hook already wrote it).
                        update_attempt(root, identity, latest, checkpoint_commitment=True)
                    kind, generation = recovery_point
                    if kind == "promoted":
                        if verify_task_claim and not verify_task_claim(resumed_run):
                            # The generation is promoted and the wait is over,
                            # but the task no longer holds the claim for this
                            # run: it must not publish the promoted result.
                            reject_claim(resumed_run)
                        note_id = (find_note("") or {}).get("id") or uuid.uuid4().hex
                        if before_publish:
                            before_publish()
                        sync_and_publish(generation, latest, latest.get("artifacts", {}), note_id)
                        return read_manifest(root, identity), True
                attempt = latest
                active = manifest.get("active_result") or {}
            else:
                status = latest.get("status")
                committed = bool(latest.get("checkpoint_commitment")) and status in {
                    "processing", "partial", "interrupted", "failed",
                }
                if (waiting_run and waiting_run != bound_run
                        or not bound_run and (retry_run_id is not None or task_retry and committed)
                        or bound_run and latest.get("run_id") != bound_run):
                    reject_binding(bound_run)
                if bound_run and status in {"processing", "partial", "interrupted", "failed"}:
                    continues = (latest.get("operation") == operation
                                 or (operation == "process" and latest.get("operation") == "reprocess"))
                    if not continues:
                        reject_binding(bound_run)
                    if verify_task_claim and not verify_task_claim(bound_run):
                        reject_claim(bound_run)
                    if committed and self._waiting_recovery_point(root, identity, bound_run, latest) is None:
                        reject_resume(bound_run)
                if latest.get("status") == "processing":
                    interrupt_attempt(root, identity)
                    manifest = read_manifest(root, identity)
                active = (manifest or {}).get("active_result") or {}
                latest = (manifest or {}).get("latest_attempt") or {}
                if (latest.get("operation") == operation and
                        (retry_run_id and retry_run_id == latest.get("run_id") or
                         retry_run_id is None and latest.get("status") in {"processing", "interrupted", "partial"})):
                    restore_deleted_token = latest.get("restore_deleted_token", "")
            attempt = latest
            if not parked:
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
                same_run = bool(latest.get("run_id")) and retry_run_id == latest.get("run_id")
                retrying = ((operation == "process" and (latest.get("operation") == "process" or same_run))
                            or (latest.get("operation") == operation and same_run))
                if retrying and latest.get("status") == "partial" and latest.get("stage") == "note_sync":
                    generation = generation_dir(root, latest.get("run_id") or "")
                    if generation.exists():
                        if verify_task_claim and not verify_task_claim(latest.get("run_id")):
                            # The promoted generation can only be published by
                            # the task that still holds the claim for this run.
                            reject_claim(latest.get("run_id"))
                        try:
                            if not generation.is_dir():
                                raise RuntimeError("课堂处理产物目录无效")
                            self._validate_artifacts(generation, identity, latest.get("artifacts", {}))
                            self._validate_generation_transcript(
                                generation, identity, latest.get("run_id"), latest.get("recovery"),
                            )
                            self._validate_generation_content(generation)
                        except RuntimeError as exc:
                            # This run already owns a generation directory. Falling
                            # through would run ASR into staging that cannot replace
                            # it, so stop here and keep the previous published result.
                            details = processing_error(exc, "note_sync", code="GENERATION_ARTIFACTS_DAMAGED")
                            log_processing_event("note_publish_failed", stage="note_sync",
                                                 run_id=latest.get("run_id"), error=exc)
                            update_attempt(root, identity, latest, status="partial", stage="note_sync", error=details)
                            raise ProcessingFailure(details) from exc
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
                        # Notes status is written into notes_status.json after staging is seeded.
                        latest = update_attempt(root, identity, latest, artifacts=retry_artifacts)
                    except RuntimeError:
                        retry_run_id = None
                attempt = create_attempt(root, identity, operation=operation, retry_run_id=retry_run_id,
                                         restore_deleted_token=restore_deleted_token)
                if (not bound_run and committed and attempt["run_id"] == latest.get("run_id")):
                    # An ordinary process can implicitly continue its previous run.
                    if verify_task_claim and not verify_task_claim(attempt["run_id"]):
                        reject_claim(attempt["run_id"])
                    if self._waiting_recovery_point(root, identity, attempt["run_id"], latest) is None:
                        reject_resume(attempt["run_id"])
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

            report_stage.run_id = attempt["run_id"]
            report_stage.identity = identity
            report_stage.manifest_recovery = attempt.get("recovery")
            if getattr(on_stage_change, "on_waiting_retry_delivered", None):
                # The caller's hand-over hook (used by the persistent task
                # worker to persist the waiting record under the run lock).
                report_stage.on_waiting_retry_delivered = on_stage_change.on_waiting_retry_delivered
            if getattr(on_stage_change, "on_waiting_retry_cleared", None):
                # The caller's hook for ending the remote wait once the
                # transcription checkpoint is persisted (see record_recovery).
                report_stage.on_waiting_retry_cleared = on_stage_change.on_waiting_retry_cleared
            if getattr(on_stage_change, "on_waiting_retry_pending", None):
                # The caller's hook that reports whether the task still carries
                # a deferred wait: the commitment is persisted before the wait
                # is cleared (see record_recovery).
                report_stage.on_waiting_retry_pending = on_stage_change.on_waiting_retry_pending

            def record_recovery(recovery):
                updated = update_attempt(root, identity, attempt, recovery=recovery)
                attempt["recovery"] = updated.get("recovery")
                report_stage.manifest_recovery = attempt["recovery"]
                # The transcription checkpoint is the end-of-remote-wait
                # boundary: the result is on disk and the remote task is
                # consumed, so a residual waiting record must not park the
                # task on that remote task again (an exit before this hook
                # runs is covered by the recovery-point check on resume).
                transcript = recovery.get("transcript") if isinstance(recovery, dict) else None
                remote_task = recovery.get("remote_task") if isinstance(recovery, dict) else None
                recorded_task = str((remote_task or {}).get("task_id") or "").strip() if isinstance(remote_task, dict) else ""
                if transcript and not recorded_task:
                    pending = getattr(report_stage, "on_waiting_retry_pending", None)
                    if pending is not None and pending() is True:
                        # Persist the checkpoint commitment BEFORE the residual
                        # wait is cleared: an exit between the two writes still
                        # leaves the claimed waiting record in place, so the
                        # restart resumes the same deferred recovery under the
                        # lock instead of starting a fresh remote round.
                        update_attempt(root, identity, attempt, checkpoint_commitment=True)
                    clear_waiting = getattr(report_stage, "on_waiting_retry_cleared", None)
                    if clear_waiting and clear_waiting():
                        # A residual waiting record was actually cleared: keep
                        # the evidence that this run must recover from the
                        # local checkpoint (never from a fresh remote round) on
                        # later same-run retries without a waiting record
                        # (idempotent when the pending hook already wrote it).
                        update_attempt(root, identity, attempt, checkpoint_commitment=True)
                return updated

            report_stage.record_recovery = record_recovery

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
                pipeline_result = self._call_pipeline(
                    pipeline, stage, self._verified_transcript_checkpoint(stage, identity, attempt.get("artifacts", {})),
                    report_stage, on_deferred_retry=on_deferred_retry, max_wait_seconds=max_wait_seconds,
                    poll_budget=poll_budget, on_poll_state=on_poll_state, waiting_state=waiting if parked else None,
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
                publish_started = time.perf_counter()
                if before_publish:
                    before_publish()
                generation = promote_staging_generation(root, attempt["run_id"])
                note_id = (find_note("") or {}).get("id") or uuid.uuid4().hex
                sync_and_publish(generation, attempt, artifacts, note_id)
                log_processing_event("stage_timing", stage="publish",
                                     elapsed_seconds=round(time.perf_counter() - publish_started, 3))
            except Exception as exc:
                if isinstance(exc, DeferredRetry):
                    # Deferred (waiting_retry) is not a failure: keep the run's
                    # status, checkpoints and any published result untouched.
                    # The waiting record was already persisted on the running
                    # task by the pipeline while the run lock was still held.
                    raise
                current = read_manifest(root, identity) or {}
                if (current.get("active_result") or {}).get("run_id") == attempt["run_id"]:
                    raise
                latest = current.get("latest_attempt") or attempt
                generation = generation_dir(root, attempt["run_id"])
                # A generation that was already promoted cannot fall back to
                # staging: keep the run at the publish stage so retries go
                # through the promoted-generation checks and fail closed.
                promoted = not stage.is_dir() and generation.is_dir()
                checkpoint_root = generation if promoted else stage
                try:
                    checkpoint_artifacts = artifact_builder(checkpoint_root)
                except Exception:
                    checkpoint_artifacts = {}
                checkpoint = not promoted and self._verified_transcript_checkpoint(
                    checkpoint_root, identity, checkpoint_artifacts)
                status = "partial" if promoted or checkpoint else "failed"
                error_stage = latest.get("stage", "replay")
                explicit = getattr(exc, "task_error", None)
                details = processing_error(exc, error_stage)
                if isinstance(explicit, dict) and explicit.get("code") == details["code"]:
                    details.update({key: value for key, value in explicit.items() if value})
                log_processing_event("lecture_attempt_failed", stage=error_stage, run_id=attempt["run_id"], error=exc)
                recovery_update = None
                clear_recovery = False
                if promoted or checkpoint:
                    # A promoted generation cannot fall back to ASR. Keep the
                    # recorded transcript digest even when its files no longer
                    # match, so a retry still fails closed instead of weakening
                    # to path/size checks once the private record is gone.
                    recovery_update = self._verified_transcript_recovery(
                        checkpoint_root, identity, attempt.get("run_id"),
                        latest.get("recovery") or attempt.get("recovery"),
                        require_match=not promoted,
                    )
                    # A promoted run keeps whatever digest the manifest already
                    # holds even when it cannot be re-verified here (for example
                    # an unreadable private record); clearing it would let a
                    # later retry weaken to path/size checks.
                    clear_recovery = not promoted and recovery_update is None
                elif details.get("code") != "RECOVERY_RECORD_INVALID":
                    try:
                        recovery_update = self._verified_recovery(checkpoint_root, identity)
                    except RecoveryValidationError:
                        recovery_update = None
                try:
                    update_attempt(
                        root, identity, attempt, status=status,
                        stage="note_sync" if promoted else latest.get("stage", "replay"),
                        artifacts=(latest.get("artifacts", {}) if promoted
                                   else checkpoint_artifacts if checkpoint else {}),
                        error=details, recovery=recovery_update,
                        clear_recovery=clear_recovery,
                    )
                except ManifestValidationError:
                    pass
                exc.task_error = details
                raise
            return read_manifest(root, identity), True
        finally:
            lease.release()

    @staticmethod
    def _call_pipeline(pipeline, stage, checkpoint, report_stage, *, on_deferred_retry=None, max_wait_seconds=None,
                       poll_budget=None, on_poll_state=None, waiting_state=None):
        """Call the pipeline closure, passing only the optional kwargs it accepts."""
        kwargs = {"on_deferred_retry": on_deferred_retry, "max_wait_seconds": max_wait_seconds,
                  "poll_budget": poll_budget, "on_poll_state": on_poll_state, "waiting_state": waiting_state}
        target = pipeline
        try:
            parameters = inspect.signature(target).parameters
        except (TypeError, ValueError):
            parameters = {}
        if not any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
            kwargs = {key: value for key, value in kwargs.items() if key in parameters}
        return pipeline(stage, checkpoint, report_stage, **kwargs)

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
            if not isinstance(status, dict) or status.get("status") not in {"completed", "skipped_no_slides", "failed", "timed_out"}:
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
        from services.lecture_recovery_service import RecoveryValidationError, validate_transcript_payload
        required = {"transcript_txt", "transcript_srt", "transcript_json"}
        if not isinstance(artifacts, dict) or not required.issubset(artifacts):
            return False
        try:
            LectureProcessingService._validate_artifacts(stage, identity, {
                key: artifacts[key] for key in required
            }, required)
            payload = json.loads(
                (Path(stage) / artifacts["transcript_json"]["path"]).read_text(encoding="utf-8")
            )
            validate_transcript_payload(payload, identity)
        except (RuntimeError, OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError,
                RecoveryValidationError):
            return False
        return {key: artifacts[key] for key in required}

    @staticmethod
    def _verified_transcript_summary(root, identity, run_id, summary=None):
        """Return the run's verified transcript summary from the private record or manifest."""
        from services.lecture_recovery_service import read_recovery_state, validate_recovery
        recovery, state = read_recovery_state(root, identity, run_id)
        if state == "invalid":
            raise RecoveryValidationError("Recovery record is damaged")
        transcript = recovery.get("transcript") if state == "ok" else None
        if not transcript and isinstance(summary, dict) and summary.get("transcript"):
            transcript = validate_recovery(summary, identity, run_id).get("transcript")
        return transcript

    @staticmethod
    def _waiting_recovery_point(root, identity, run_id, latest, expected_operation=""):
        """Return the local recovery point that ends one waiting run's remote wait.

        A resumed waiting attempt whose staged remote task no longer matches
        the waiting record may still continue when the run owns a verified
        recovery point: the transcription checkpoint in its staging directory
        (``("transcript", staging)``) or its already promoted generation
        (``("promoted", generation)``). Both are bound to the same identity
        and run id, so a missing, damaged or foreign recovery point returns
        ``None`` and the caller fails closed.
        """
        from services.lecture_pipeline import LecturePipeline
        from services.lecture_recovery_service import read_recovery_state

        latest = latest if isinstance(latest, dict) else {}
        if (latest.get("run_id") != run_id
                or latest.get("status") not in {"processing", "partial", "interrupted"}):
            return None
        if expected_operation and latest.get("operation") != expected_operation:
            return None
        stage, generation = staging_dir(root, run_id), generation_dir(root, run_id)
        if generation.is_dir() and not stage.is_dir():
            try:
                LectureProcessingService._validate_artifacts(generation, identity, latest.get("artifacts", {}))
                LectureProcessingService._validate_generation_transcript(
                    generation, identity, run_id, latest.get("recovery"))
                LectureProcessingService._validate_generation_content(generation)
            except RuntimeError:
                return None
            return ("promoted", generation)
        if not stage.is_dir():
            return None
        # The private staging record is the authority: a transcription
        # checkpoint whose files still verify continues from the transcript
        # stage without any remote query.
        recovery, state = read_recovery_state(stage, identity, run_id)
        if state != "ok" or not isinstance(recovery.get("transcript"), dict):
            return None
        if LecturePipeline._existing_transcript(stage, recovery["transcript"], identity) is None:
            return None
        return ("transcript", stage)

    @staticmethod
    def _validate_generation_transcript(generation, identity, run_id, summary=None):
        """Verify a promoted generation against its recorded transcript summary.

        A promoted generation cannot fall back to ASR, so a transcript that no
        longer matches the recorded digest must fail closed instead of being
        published. Runs without a transcript summary (for example regeneration
        copies) only rely on the artifact path/size checks.
        """
        from services.lecture_pipeline import LecturePipeline
        try:
            transcript = LectureProcessingService._verified_transcript_summary(generation, identity, run_id, summary)
        except RecoveryValidationError as exc:
            raise RuntimeError("课堂处理恢复记录无效") from exc
        if transcript and LecturePipeline._existing_transcript(Path(generation), transcript, identity) is None:
            raise RuntimeError("课堂处理转写内容与校验记录不一致")

    @staticmethod
    def _validate_generation_content(generation):
        """Require the promoted notes and analysis to pass the publish contract."""
        from services.lecture_pipeline import LecturePipeline
        generation = Path(generation)
        if (not LecturePipeline._notes_completed(generation)
                or not LecturePipeline._analysis_completed(generation / "lecture_analysis.json")):
            raise RuntimeError("课堂处理产物不完整")

    @staticmethod
    def _verified_transcript_recovery(root, identity, run_id, summary=None, require_match=True):
        """Return the run's validated transcript digest to keep on the attempt."""
        from services.lecture_pipeline import LecturePipeline
        from services.lecture_recovery_service import validate_recovery
        try:
            transcript = LectureProcessingService._verified_transcript_summary(root, identity, run_id, summary)
        except RecoveryValidationError:
            return None
        if not transcript:
            return None
        if require_match and LecturePipeline._existing_transcript(Path(root), transcript, identity) is None:
            return None
        return validate_recovery({
            "schema_version": 1, "identity": identity, "run_id": run_id, "transcript": transcript,
        }, identity, run_id)

    @staticmethod
    def _verified_recovery(stage, identity):
        from services.lecture_recovery_service import read_recovery, recovery_path
        if not recovery_path(stage).is_file():
            return None
        recovery = read_recovery(stage, identity, Path(stage).name)
        if recovery.get("audio") or recovery.get("remote_task") or recovery.get("submission"):
            return recovery
        return None
