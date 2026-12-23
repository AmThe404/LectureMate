"""Minimal orchestration of Look replay artifacts into a lesson directory."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import time
from threading import BoundedSemaphore, Event, Lock, Thread
import uuid

from services.bcut_asr_service import BcutASRError, DeferredRetry, TranscriptArtifacts
from services.lecture_analysis_service import AnalysisSchemaError, analyze_lecture, build_class_overview, canonicalize_class_analysis
from services.lecture_manifest_service import processing_operation
from services.lecture_recovery_service import (
    RecoveryValidationError,
    normalize_identity,
    read_recovery_state,
    reconcile_recovery,
    restore_recovery,
    validate_transcript_payload,
    write_recovery,
)
from services.slide_service import SlideService
from services.storage_service import atomic_write_json, atomic_write_text
from services.processing_diagnostics import ProcessingFailure, log_processing_event, processing_error
from utils.config import LECTURE_MODEL_CONCURRENCY, LECTURE_SLIDES_WAIT_SECONDS


def read_notes_status(output):
    root = Path(output)
    try:
        raw = (root / "notes_status.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        try:
            raw = (root / "transcript.json").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raw = ""
    except (OSError, UnicodeDecodeError):
        raw = ""
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    status = payload.get("notes_status")
    if not isinstance(status, str) or status not in {"success", "failed"}:
        status = "not_started"
    return {
        "notes_status": status,
        "notes_error": str(payload.get("notes_error") or "") if status == "failed" else "",
    }


@dataclass(frozen=True)
class LecturePipelineResult:
    output_dir: Path
    transcript: TranscriptArtifacts
    slides_index_path: Path | None
    timeline_path: Path
    notes_path: Path
    slide_status: str = "skipped_no_slides"
    slide_count: int = 0
    notes_status: str = "not_started"
    analysis_status: str = "not_started"
    error: dict | None = None

    @property
    def llm_completed(self):
        return self.notes_status == "success" and self.analysis_status == "success"

    @property
    def failed_stage(self):
        return "notes" if self.notes_status != "success" else "analysis"


class LecturePipeline:
    def __init__(self, transcription_service, slide_service=None, note_generator=None, lecture_analyzer=None, lecture_analysis_repairer=None, notification_merger=None, notification_merger_repairer=None, analysis_debug=None, notification_synthesizer=None, notification_coreferencer=None, class_overview_generator=None, class_overview_repairer=None, slide_wait_seconds=LECTURE_SLIDES_WAIT_SECONDS, model_concurrency=LECTURE_MODEL_CONCURRENCY):
        self.transcription_service = transcription_service
        self.slide_service = slide_service or SlideService()
        self.note_generator = note_generator or generate_markdown_notes
        self.lecture_analyzer = lecture_analyzer or extract_structured_notification_events
        self.lecture_analysis_repairer = lecture_analysis_repairer or repair_local_notification_events
        self.class_overview_generator = class_overview_generator or generate_structured_class_overview
        self.class_overview_repairer = class_overview_repairer or repair_structured_class_overview
        self.notification_merger = notification_merger or merge_structured_notification_events
        self.notification_merger_repairer = notification_merger_repairer or repair_merged_notification_events
        self.notification_synthesizer = notification_synthesizer or synthesize_structured_notifications
        self.notification_coreferencer = notification_coreferencer or cluster_structured_notifications
        self.analysis_debug = _analysis_debug_enabled() if analysis_debug is None else bool(analysis_debug)
        self.slide_wait_seconds = max(0.0, float(slide_wait_seconds))
        self.model_concurrency = max(1, int(model_concurrency))

    def process(self, look_service, course_id, lecture_id, output_dir, metadata=None, resume_transcript=False,
                stage_reporter=None, operation="process", replay_provider=None, recovery_callback=None,
                on_deferred_retry=None, max_wait_seconds=None, poll_budget=None, on_poll_state=None,
                waiting_state=None):
        """Run one lecture attempt.

        ``on_deferred_retry`` (used by the persistent task worker) decides how
        a temporary Bcut access restriction (HTTP 412 on the result query of
        the existing remote task) is recovered. When it returns a waiting
        record the pipeline stops with ``DeferredRetry`` instead of failing;
        otherwise the 412 propagates as a terminal ``ASR_ACCESS_RESTRICTED``
        failure. Without the callback (non-task callers) the 412 fails as-is.

        ``poll_budget`` is the result-polling budget persisted by an earlier
        attempt (original deadline and queries already spent) and
        ``on_poll_state`` receives its latest value whenever it changes, so a
        deferred recovery, a re-queue or an ordinary pending response never
        restarts the polling budget.
        """
        operation = processing_operation(operation)
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        identity = normalize_identity(metadata)
        run_id = getattr(stage_reporter, "run_id", None) if stage_reporter else None
        report_stage = stage_reporter
        recovery, recovery_state = read_recovery_state(output, identity, run_id)
        summary = getattr(stage_reporter, "manifest_recovery", None) if stage_reporter else None

        def save_recovery(updated):
            if run_id:
                updated = {**updated, "run_id": str(run_id)}
            write_recovery(output, updated, identity, run_id)
            if recovery_callback:
                recovery_callback(updated)

        expected_remote_task = str((waiting_state or {}).get("remote_task_id") or "").strip()
        recorded_remote_task = str(((recovery.get("remote_task") or {}).get("task_id")) or "").strip()
        if expected_remote_task and recorded_remote_task and recorded_remote_task != expected_remote_task:
            # A resumed deferred attempt must query the remote task it was
            # parked on. A conflicting staging record fails closed before any
            # upload, task creation or new run.
            error = BcutASRError("恢复记录与等待中的远端任务不一致，已停止自动恢复", code="ASR_RECOVERY_CONFLICT",
                                 retryable=False, remote_task_id=expected_remote_task)
            error.task_error = {"code": "ASR_RECOVERY_CONFLICT", "message": "恢复记录与等待中的远端任务不一致，请重试该任务"}
            raise error
        checkpoint_discarded = False
        dependents_discarded = False
        if recovery_state != "ok":
            recovery = restore_recovery(output, summary, identity, run_id, state=recovery_state)
        else:
            # Only a checkpoint whose files still verify may take precedence over
            # a manifest summary that can identify the original remote task.
            checkpoint_discarded = bool(recovery.get("transcript")) and self._existing_transcript(
                output, recovery["transcript"], identity,
            ) is None
            if checkpoint_discarded:
                recovery = {**recovery, "transcript": None}
            reconciled = reconcile_recovery(recovery, summary, identity, run_id)
            if checkpoint_discarded:
                # Invalidate the damaged files before persisting the cleared
                # checkpoint so an interrupted retry cannot fall back to the
                # manifest's path/size record for the same files.
                self._discard_stale_transcript_dependents(output)
                dependents_discarded = True
            if checkpoint_discarded or reconciled != recovery:
                recovery = reconciled
                save_recovery(recovery)

        if checkpoint_discarded:
            # A private checkpoint that failed verification must never fall back
            # to the weaker manifest path/size record for the same files.
            transcript = None
        elif recovery.get("transcript"):
            transcript = self._existing_transcript(output, recovery["transcript"], identity)
            checkpoint_discarded = transcript is None
        else:
            transcript = self._existing_transcript(output, resume_transcript, identity)
        if transcript is None and operation != "regenerate":
            # The old transcript cannot be paired with any cached downstream
            # artifacts; drop them before ASR so a crash cannot revive them.
            if not dependents_discarded:
                self._discard_stale_transcript_dependents(output)
            if recovery.get("transcript"):
                recovery = {**recovery, "transcript": None}
                save_recovery(recovery)
        if operation == "regenerate" and transcript is None:
            raise RuntimeError("Cannot regenerate without a verified transcript checkpoint")
        slides_dir, slides_index = output / "slides", output / "slides" / "index.json"
        slides, slide_status = self._slides(slides_index)
        persisted_slide_status = self._persisted_slide_status(slides_dir)
        if persisted_slide_status:
            slide_status = persisted_slide_status
        slide_job = None

        def release_slide_job(*, keep):
            nonlocal slide_job
            job = slide_job
            if job is None:
                return
            if keep:
                job.detach()
                _detach_slide_job(slides_dir, run_id, job)
            else:
                job.cancel()
            slide_job = None

        def start_slides():
            nonlocal slide_job
            if operation == "regenerate" or slide_status == "completed" or slides_index.is_file():
                return
            if persisted_slide_status in {"skipped_no_slides", "failed", "timed_out"}:
                return
            if stage_reporter:
                stage_reporter("slides")
            # A deferred 412 recovery (same run_id, same staging directory)
            # reuses the slide branch already started by an earlier attempt:
            # the download kept running in the run's private work directory
            # and is only committed by the attempt that completes the wait.
            slide_job = _attach_slide_job(slides_dir, run_id)
            if slide_job is None:
                # Every download instance owns a private work directory that
                # only its own late cleanup can remove: a stale branch of an
                # earlier attempt can never delete the retry directory of the
                # same run.
                work_dir = slides_dir.parent.parent / ".slides_work" / f"{_run_slot(run_id)}_{_SLIDES_BRANCH_KEY}_{uuid.uuid4().hex}"
                slide_job = _SlideDownload(self.slide_service, look_service, course_id, lecture_id, slides_dir,
                                           work_dir=work_dir)
                slide_job.start()

        def drop_slide_branch():
            # A branch that was handed to the deferred registry (or still
            # attached) is cancelled and its private work directory removed;
            # nothing is committed to staging.
            release_slide_job(keep=False)
            _discard_slide_job(slides_dir, run_id)

        transcript_metadata = {"course_id": str(course_id), "lecture_id": str(lecture_id)}
        transcript_metadata.update({str(key): str(value) for key, value in (metadata or {}).items() if value is not None})
        resource = None
        needs_replay = not (recovery.get("remote_task") or recovery.get("audio")
                            or recovery.get("submission") in {"submitting", "unknown"})
        if transcript is None:
            if stage_reporter:
                stage_reporter("replay")
            if needs_replay:
                replay_started = time.perf_counter()
                resource = self._replay_resource(look_service, course_id, lecture_id)
                log_processing_event("stage_timing", stage="replay", elapsed_seconds=round(time.perf_counter() - replay_started, 3))
        start_slides()
        poll_state = {"latest": None}

        def record_poll_state(state):
            poll_state["latest"] = dict(state or {})
            if on_poll_state is not None:
                on_poll_state(dict(state or {}))

        try:
            if transcript is None:
                try:
                    transcript = self._transcribe_replay(
                        resource, output, transcript_metadata, report_stage,
                        replay_provider or (lambda: self._replay_resource(look_service, course_id, lecture_id)),
                        recovery, save_recovery, max_wait_seconds=max_wait_seconds,
                        poll_budget=poll_budget, on_poll_state=record_poll_state,
                    )
                except DeferredRetry:
                    # Temporary access restriction with automatic retries left:
                    # stop without failing, without discarding checkpoints and
                    # without touching any published result. The slide branch
                    # is detached (not cancelled) so the resumed attempt of
                    # this run reuses it instead of downloading again.
                    release_slide_job(keep=True)
                    raise
                except Exception as exc:
                    if getattr(exc, "code", None) == "ASR_ACCESS_RESTRICTED":
                        # Only an existing remote task can be deferred; every
                        # other 412 fails with its terminal error. The poll
                        # budget spent so far travels with the decision.
                        if poll_state["latest"]:
                            exc.poll_budget = dict(poll_state["latest"])
                        waiting = None
                        if on_deferred_retry is not None and getattr(exc, "remote_task_id", None):
                            waiting = on_deferred_retry(exc)
                        if waiting:
                            waiting = dict(waiting)
                            delivered = False
                            if report_stage is not None and getattr(report_stage, "on_waiting_retry_delivered", None):
                                # Persist the waiting record on the running task
                                # right now, while the run lock is still held:
                                # the worker only parks the task afterwards, so
                                # a lecture read can never observe a released
                                # lock with a running task that has no waiting
                                # record (which would write the attempt as
                                # interrupted).
                                report_stage.on_waiting_retry_delivered(waiting)
                                delivered = True
                            release_slide_job(keep=True)
                            raise DeferredRetry(waiting, delivered=delivered) from exc
                    # Terminal 412 (manual verification, exhausted budget or
                    # unconfirmed remote task): the detached slide branch is
                    # no longer resumable, cancel it and remove its private
                    # work directory so nothing is committed to staging.
                    drop_slide_branch()
                    raise
            timeline_path = output / "timeline.txt"
            if operation == "regenerate" and not timeline_path.is_file():
                raise RuntimeError("Cannot regenerate without a saved timeline")
            if not timeline_path.exists():
                if stage_reporter:
                    stage_reporter("timeline")
                atomic_write_text(timeline_path, generate_timeline(transcript.srt_path.read_text(encoding="utf-8")))
            notes_path, analysis_path = output / "notes.md", output / "lecture_analysis.json"
            notes_failure = self._run_model_stage(output, transcript, timeline_path, analysis_path, stage_reporter)
            if slide_job is not None:
                slide_started = time.perf_counter()
                slide_status = slide_job.wait(self.slide_wait_seconds)
                if slide_status == "completed":
                    slides, slide_status = self._slides(slides_index)
                    if not slides:
                        slide_status = "skipped_no_slides"
                else:
                    slides = []
                self._write_slide_status(slides_dir, slide_status, len(slides))
                log_processing_event("stage_timing", stage="slides", slide_status=slide_status,
                                     elapsed_seconds=round(time.perf_counter() - slide_started, 3))
            analysis_status = self._analysis_status(analysis_path)
            failure = notes_failure if notes_failure is not None else (self._analysis_failure(analysis_path) if analysis_status != "success" else None)
            result = LecturePipelineResult(
                output, transcript, slides_index if slides_index.is_file() else None, timeline_path, notes_path,
                slide_status, len(slides), self._notes_status(output), analysis_status, failure,
            )
            log_processing_event("pipeline_result", notes_status=result.notes_status, analysis_status=result.analysis_status)
            return result
        except BaseException as exc:
            # A deferral keeps the slide branch alive for the resumed attempt
            # of this run; every other exit cancels the attached branch and
            # any branch a previous deferred attempt of this run left running.
            if isinstance(exc, DeferredRetry):
                release_slide_job(keep=True)
            else:
                drop_slide_branch()
            raise

    def _transcribe_replay(self, resource, output, metadata, stage_reporter, replay_provider, recovery, save_recovery,
                           max_wait_seconds=None, poll_budget=None, on_poll_state=None):
        method = self.transcription_service.transcribe_replay
        kwargs = {
            "stage_reporter": stage_reporter, "replay_provider": replay_provider,
            "recovery": recovery, "save_recovery": save_recovery,
        }
        if max_wait_seconds is not None:
            kwargs["max_wait_seconds"] = max_wait_seconds
        if poll_budget is not None:
            kwargs["poll_budget"] = poll_budget
        if on_poll_state is not None:
            kwargs["on_poll_state"] = on_poll_state
        signature_target = getattr(method, "side_effect", None)
        if not callable(signature_target):
            signature_target = method
        try:
            parameters = inspect.signature(signature_target).parameters
        except (TypeError, ValueError):
            parameters = {}
        if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
            supported = kwargs
        else:
            supported = {key: value for key, value in kwargs.items() if key in parameters}
        try:
            return method(resource, output, metadata, **supported)
        except TypeError as exc:
            message = str(exc)
            if "unexpected keyword argument" in message and any(
                name in message for name in ("replay_provider", "recovery", "save_recovery")
            ):
                return method(resource, output, metadata, stage_reporter=stage_reporter)
            raise

    @staticmethod
    def _slides(index_path):
        if not index_path.is_file():
            return [], "skipped_no_slides"
        try:
            items = json.loads(index_path.read_text(encoding="utf-8")).get("items", [])
        except (OSError, json.JSONDecodeError, AttributeError):
            return [], "failed"
        items = [item for item in items if isinstance(item, dict) and item.get("filename")]
        return items, "completed" if items else "skipped_no_slides"

    def _run_model_stage(self, output, transcript, timeline_path, analysis_path, stage_reporter):
        previous = self._analysis_payload(analysis_path)
        overview_done = self._overview_completed(previous)
        notifications_done = self._notifications_completed(previous)
        semaphore = BoundedSemaphore(self.model_concurrency)
        analysis_lock = Lock()
        debug_hook = _analysis_debug_writer(output) if self.analysis_debug else None
        futures = {}
        notes_failure = None
        analysis_stage_reported = False
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="lecture-model") as executor:
            if not notifications_done:
                futures["notifications"] = executor.submit(
                    copy_context().run, self._notifications_branch, transcript, analysis_path, debug_hook, semaphore, analysis_lock,
                )
            if not self._notes_completed(output):
                try:
                    if stage_reporter:
                        stage_reporter("notes")
                    log_processing_event("notes_generation_start")
                    notes_started = time.perf_counter()
                    notes = self._call_model(
                        semaphore, self.note_generator,
                        transcript=transcript.text, timeline=timeline_path.read_text(encoding="utf-8"),
                    )
                    log_processing_event("notes_generation_returned")
                    log_processing_event("stage_timing", stage="notes_generation",
                                         elapsed_seconds=round(time.perf_counter() - notes_started, 3))
                    if not isinstance(notes, str) or not notes.strip():
                        raise ValueError("Notes generator returned empty Markdown")
                    atomic_write_text(output / "notes.md", notes.strip() + "\n")
                    self._write_notes_status(output, "success")
                except Exception as exc:
                    log_processing_event("notes_generation_exception", stage="notes", error=exc)
                    notes_failure = processing_error(exc, "notes")
                    self._write_notes_status(output, "failed", notes_failure["message"])
            if self._notes_completed(output):
                if not analysis_stage_reported and stage_reporter:
                    stage_reporter("analysis")
                    analysis_stage_reported = True
                if not overview_done:
                    futures["overview"] = executor.submit(
                        copy_context().run, self._overview_branch, (output / "notes.md").read_text(encoding="utf-8"),
                        analysis_path, semaphore, analysis_lock,
                    )
            for name, future in futures.items():
                try:
                    future.result()
                except Exception as exc:
                    log_processing_event("analysis_branch_exception", stage="analysis", branch=name, error=exc)
        return notes_failure

    @staticmethod
    def _call_model(semaphore, function, *args, **kwargs):
        with semaphore:
            return function(*args, **kwargs)

    def _notifications_branch(self, transcript, analysis_path, debug_hook, semaphore, lock):
        try:
            started = time.perf_counter()
            notification_result = self._call_model(
                semaphore, analyze_lecture,
                transcript.text,
                _analysis_segments(transcript.utterances),
                analyzer=self.lecture_analyzer,
                repairer=self.lecture_analysis_repairer,
                notification_merger=self.notification_merger,
                notification_merger_repairer=self.notification_merger_repairer,
                debug_hook=debug_hook,
                notification_coreferencer=self.notification_coreferencer,
                notification_synthesizer=self.notification_synthesizer,
            )
            if notification_result.get("error"):
                raise ProcessingFailure(notification_result["failure"])
            log_processing_event("stage_timing", stage="notifications_generation",
                                 elapsed_seconds=round(time.perf_counter() - started, 3))
            self._record_analysis_branch(analysis_path, lock, "notifications", True, notification_result["notifications"], None)
        except Exception as exc:
            log_processing_event("notifications_exception", stage="analysis", error=exc)
            self._record_analysis_branch(analysis_path, lock, "notifications", False, None, processing_error(exc, "analysis"))

    def _overview_branch(self, notes_markdown, analysis_path, semaphore, lock):
        try:
            started = time.perf_counter()
            class_analysis = self._call_model(
                semaphore, build_class_overview, notes_markdown,
                self.class_overview_generator, self.class_overview_repairer,
            )
            log_processing_event("stage_timing", stage="overview_generation",
                                 elapsed_seconds=round(time.perf_counter() - started, 3))
            self._record_analysis_branch(analysis_path, lock, "overview", True, class_analysis, None)
        except Exception as exc:
            log_processing_event("overview_exception", stage="analysis", error=exc)
            self._record_analysis_branch(analysis_path, lock, "overview", False, None, processing_error(exc, "analysis"))


    def _record_analysis_branch(self, analysis_path, lock, branch, success, value, failure):
        with lock:
            payload = self._analysis_payload(analysis_path)
            if branch == "overview":
                if success:
                    payload["overview_status"] = "success"
                    payload["class_analysis"] = value
                    payload.pop("overview_error", None)
                    payload.pop("overview_failure", None)
                else:
                    payload["overview_status"] = "failed"
                    payload.pop("class_analysis", None)
                    payload["overview_error"] = (failure or {}).get("message", "")
                    payload["overview_failure"] = failure
            else:
                if success:
                    payload["notifications_status"] = "success"
                    payload["notifications"] = value
                    payload.pop("notifications_error", None)
                    payload.pop("notifications_failure", None)
                else:
                    payload["notifications_status"] = "failed"
                    payload.pop("notifications", None)
                    payload["notifications_error"] = (failure or {}).get("message", "")
                    payload["notifications_failure"] = failure
            overview_ok = payload.get("overview_status") == "success"
            notifications_ok = payload.get("notifications_status") == "success"
            if overview_ok and notifications_ok:
                final = {"status": "success", "class_analysis": payload.get("class_analysis"),
                         "notifications": payload.get("notifications")}
            else:
                final = {
                    "status": "partial" if overview_ok or notifications_ok else "failed",
                    "overview_status": payload.get("overview_status") or "not_started",
                    "notifications_status": payload.get("notifications_status") or "not_started",
                }
                if overview_ok:
                    final["class_analysis"] = payload.get("class_analysis")
                if notifications_ok:
                    final["notifications"] = payload.get("notifications")
                for key in ("overview_error", "notifications_error"):
                    if payload.get(key):
                        final[key] = payload[key]
                for key in ("overview_failure", "notifications_failure"):
                    if payload.get(key):
                        final[key] = payload[key]
                branch_failure = (payload.get("overview_failure") if final["overview_status"] == "failed"
                                  else payload.get("notifications_failure"))
                if branch_failure:
                    final["failure"] = branch_failure
                final["error"] = "课堂分析部分失败" if final["status"] == "partial" else "模型服务请求失败"
            atomic_write_json(analysis_path, final)

    @staticmethod
    def _analysis_payload(analysis_path):
        try:
            payload = json.loads(Path(analysis_path).read_text(encoding="utf-8")) if Path(analysis_path).is_file() else {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
        return payload if isinstance(payload, dict) else {}

    @classmethod
    def _overview_completed(cls, payload):
        if payload.get("status") == "success" or payload.get("overview_status") == "success":
            try:
                canonicalize_class_analysis(payload.get("class_analysis"))
                return True
            except AnalysisSchemaError:
                return False
        return False

    @staticmethod
    def _notifications_completed(payload):
        return (payload.get("status") == "success" or payload.get("notifications_status") == "success") and isinstance(
            payload.get("notifications"), list
        )

    @classmethod
    def _analysis_failure(cls, path):
        payload = cls._analysis_payload(path)
        return payload.get("failure") or processing_error(stage="analysis", code="LLM_PROCESSING_FAILED")


    def _replay_resource(self, look_service, course_id, lecture_id):
        from services.look_service import LookPermanentRequestError, LookRequestError, LookTimeoutError
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                return look_service.get_replay_resource(course_id, lecture_id)
            except LookPermanentRequestError:
                raise
            except (LookTimeoutError, LookRequestError) as exc:
                log_processing_event("replay_fetch_retry", stage="replay", retry_attempt=attempt,
                                     retry_limit=attempts, error=exc)
                if attempt >= attempts:
                    raise
                time.sleep(min(1.0 * (2 ** (attempt - 1)), 4.0))
        raise RuntimeError("Replay fetch failed")

    @staticmethod
    def _write_slide_status(slides_dir, status, count):
        slides_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(slides_dir / "status.json", {"status": status, "count": count})

    @staticmethod
    def _persisted_slide_status(slides_dir):
        status_path = slides_dir / "status.json"
        if not status_path.is_file():
            return None
        try:
            status = json.loads(status_path.read_text(encoding="utf-8")).get("status")
        except (OSError, json.JSONDecodeError, AttributeError):
            return "failed"
        return status if status in {"skipped_no_slides", "failed", "timed_out"} else None

    @staticmethod
    def _discard_stale_transcript_dependents(output):
        root = Path(output)
        for name in ("transcript.txt", "transcript.srt", "transcript.json",
                     "timeline.txt", "notes.md", "notes_status.json", "lecture_analysis.json"):
            # Missing files are fine; any other failure (for example a locked
            # file on Windows) must abort before ASR so stale notes cannot be
            # paired with a new transcript.
            (root / name).unlink(missing_ok=True)

    @staticmethod
    def _existing_transcript(output, checkpoint=False, identity=None):
        if not isinstance(checkpoint, dict):
            return None
        txt, srt, metadata = output / "transcript.txt", output / "transcript.srt", output / "transcript.json"
        if not (txt.exists() and srt.exists() and metadata.exists()):
            return None
        expected = {
            "transcript_txt": txt,
            "transcript_srt": srt,
            "transcript_json": metadata,
        }
        for key, path in expected.items():
            entry = checkpoint.get(key)
            if not isinstance(entry, dict) or entry.get("path") != path.name:
                return None
            try:
                data = path.read_bytes()
            except OSError:
                return None
            if entry.get("bytes") != len(data):
                return None
            digest = entry.get("sha256")
            if digest is not None and digest != hashlib.sha256(data).hexdigest():
                return None
        try:
            payload = json.loads(metadata.read_text(encoding="utf-8"))
            validate_transcript_payload(payload, identity)
            text = txt.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecoveryValidationError):
            return None
        return TranscriptArtifacts(text, payload.get("utterances"), txt, srt, metadata)

    @staticmethod
    def _write_notes_status(output, status, error=""):
        payload = {"notes_status": status}
        if error:
            payload["notes_error"] = error
        atomic_write_json(Path(output) / "notes_status.json", payload)

    @staticmethod
    def _notes_status(output):
        return read_notes_status(output)["notes_status"]

    @classmethod
    def _notes_completed(cls, output):
        path = Path(output) / "notes.md"
        if cls._notes_status(output) != "success" or not path.is_file():
            return False
        try:
            return bool(path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError):
            return False

    @staticmethod
    def _analysis_status(path):
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return "not_started"
        if not isinstance(payload, dict):
            return "not_started"
        status = payload.get("status")
        if not isinstance(status, str):
            return "not_started"
        class_analysis = payload.get("class_analysis")
        try:
            canonicalize_class_analysis(class_analysis)
            valid_class_analysis = True
        except AnalysisSchemaError:
            valid_class_analysis = False
        if (
            status == "success"
            and valid_class_analysis
            and isinstance(payload.get("notifications"), list)
        ):
            return "success"
        return "failed" if status in {"partial", "failed"} else "not_started"

    @classmethod
    def _analysis_completed(cls, path):
        return cls._analysis_status(path) == "success"


class _SlideDownload:
    """Download slides into a private work directory; only commit before the wait budget ends.

    ``work_dir`` is the branch's own private directory (unique per download
    instance, shared only through the branch handed to the resumed attempt of
    the same run) so a deferred HTTP 412 recovery of the same run reuses the
    download that is already in flight instead of starting another one, and a
    stale branch's late cleanup never removes another instance's directory.
    The download keeps running while the task waits; its result is only
    committed to the run's staging ``slides`` directory by the attempt that
    completes the wait budget, so a late write never lands in a promoted
    generation.
    """

    def __init__(self, slide_service, look_service, course_id, lecture_id, slides_dir, work_dir=None):
        self.slide_service = slide_service
        self.look_service = look_service
        self.course_id = course_id
        self.lecture_id = lecture_id
        self.slides_dir = Path(slides_dir)
        # Keep the private work directory outside the run directory so a late
        # slide download never travels with generation promotion.
        self.work_dir = Path(work_dir) if work_dir is not None else (
            self.slides_dir.parent.parent / f".slides_work_{uuid.uuid4().hex}")
        self._lock = Lock()
        self._done = Event()
        self._cancelled = False
        self._finished = False
        self._result_index = None
        self._error = None
        self._committed = False
        self._detached = False
        self._thread = Thread(target=self._run, name="lecture-slides", daemon=True)

    def start(self):
        self._thread.start()

    def detach(self):
        """Release this attempt's reference to the branch (deferred recovery).

        The download thread keeps running in the shared work directory; the
        resumed attempt of the same run attaches to it via ``_attach_slide_job``
        and alone decides whether and when the result is committed.
        """
        self._detached = True

    def cancel(self):
        cleanup = False
        with self._lock:
            self._cancelled = True
            if self._finished and not self._committed:
                cleanup = True
        if cleanup:
            self._cleanup()

    def _cleanup(self):
        shutil.rmtree(self.work_dir, ignore_errors=True)

    def _run(self):
        cleanup = False
        try:
            index = self.slide_service.download(self.look_service, self.course_id, self.lecture_id, self.work_dir)
            with self._lock:
                if self._cancelled:
                    cleanup = True
                else:
                    self._result_index = Path(index) if index else None
                    self._finished = True
                    self._done.set()
        except Exception as exc:
            with self._lock:
                if self._cancelled:
                    cleanup = True
                else:
                    self._error = exc
                    self._finished = True
                    self._done.set()
        if cleanup:
            self._cleanup()

    def wait(self, timeout):
        self._done.wait(max(0.0, float(timeout)))
        cleanup = False
        with self._lock:
            if not self._finished:
                self._cancelled = True
                return "timed_out"
            if self._error is not None:
                cleanup = True
                status = "failed"
            elif self._result_index is None:
                cleanup = True
                status = "skipped_no_slides"
            else:
                if self.slides_dir.exists():
                    shutil.rmtree(self.slides_dir, ignore_errors=True)
                self.slides_dir.parent.mkdir(parents=True, exist_ok=True)
                os.replace(self.work_dir, self.slides_dir)
                self._committed = True
                status = "completed"
        if cleanup:
            self._cleanup()
        return status


# Live slide branches of runs that are deferred (waiting_retry) inside this
# process: (absolute staging directory, run slot) -> _SlideDownload. Only a
# branch that was started by an earlier attempt of the same run and detached on
# its deferral is kept here; it is removed on attach, cancel or commit. A
# different run (new run_id) never matches and therefore never reuses or
# commits a late write of another run.
_SLIDE_BRANCHES = {}
_SLIDE_BRANCHES_LOCK = Lock()
_SLIDES_BRANCH_KEY = "slides"


def _run_slot(run_id):
    """Stable work directory slot for one processing run (same run_id -> same slot)."""
    if run_id:
        return "".join(char for char in str(run_id) if char.isalnum() or char in "-_")[:80] or "run"
    return f"adhoc-{uuid.uuid4().hex}"


def _slide_branch_key(slides_dir, run_id):
    return (str(Path(slides_dir).resolve()), _run_slot(run_id), _SLIDES_BRANCH_KEY)


def _attach_slide_job(slides_dir, run_id):
    """Return (and forget) the slide branch an earlier attempt of this run left running."""
    with _SLIDE_BRANCHES_LOCK:
        return _SLIDE_BRANCHES.pop(_slide_branch_key(slides_dir, run_id), None)


def _detach_slide_job(slides_dir, run_id, job):
    """Keep a deferred attempt's slide branch alive for the resumed attempt of the same run."""
    with _SLIDE_BRANCHES_LOCK:
        _SLIDE_BRANCHES[_slide_branch_key(slides_dir, run_id)] = job


def _discard_slide_job(slides_dir, run_id):
    """Cancel a detached slide branch of this run (terminal exit, no resume)."""
    with _SLIDE_BRANCHES_LOCK:
        job = _SLIDE_BRANCHES.pop(_slide_branch_key(slides_dir, run_id), None)
    if job is not None:
        job.cancel()


def discard_slide_branches(run_id):
    """Cancel and unregister every detached slide branch left by one run.

    Used when a deferred (waiting_retry) task is cancelled or otherwise ends
    without a resumed attempt: the branch is cancelled (its private work
    directory removed, nothing committed to staging) and its registry entry
    is dropped so a stale callback can never attach to it again.
    """
    slot = _run_slot(run_id) if run_id else None
    if not slot:
        return 0
    with _SLIDE_BRANCHES_LOCK:
        keys = [key for key in _SLIDE_BRANCHES if key[1] == slot]
        jobs = [_SLIDE_BRANCHES.pop(key) for key in keys]
    for job in jobs:
        job.cancel()
    return len(jobs)


def generate_timeline(srt_content, interval_seconds=300):
    blocks = re.split(r"\n\s*\n", srt_content.strip())
    rows = []
    for block in blocks:
        lines = block.splitlines()
        if len(lines) < 3 or " --> " not in lines[1]:
            continue
        match = re.fullmatch(r"(\d\d):(\d\d):(\d\d),\d{3} --> (\d\d):(\d\d):(\d\d),\d{3}", lines[1].strip())
        if not match:
            continue
        values = [int(value) for value in match.groups()]
        start = values[0] * 3600 + values[1] * 60 + values[2]
        end = values[3] * 3600 + values[4] * 60 + values[5]
        text = " ".join(line.strip() for line in lines[2:] if line.strip())
        if text and end > start:
            rows.append((start, end, text))
    if not rows:
        return ""
    start, final_end = 0, rows[-1][1]
    timeline = []
    while start < final_end:
        end = min(final_end, start + interval_seconds)
        excerpt = next((text for row_start, _row_end, text in rows if row_start >= start and row_start < end), rows[-1][2])
        rows_in_window = [text for row_start, _row_end, text in rows if row_start >= start and row_start < end]
        description = " ".join(rows_in_window)[:80] or excerpt[:80]
        timeline.append((start, end, description))
        start = end
    return "\n".join(f"{_clock(start)}-{_clock(end)}：{text}" for start, end, text in timeline) + "\n"


def _clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def generate_markdown_notes(*, transcript, timeline):
    """Generate notes through the configured LLM service."""
    from services.llm.business import generate_lecture_notes
    return generate_lecture_notes(transcript, timeline)


def _analysis_segments(utterances):
    segments = []
    for utterance in utterances or []:
        if not isinstance(utterance, dict):
            continue
        text = str(utterance.get("transcript") or "").strip()
        try:
            start = float(utterance.get("start_time")) / 1000
            end = float(utterance.get("end_time")) / 1000
        except (TypeError, ValueError):
            continue
        if text and end >= start:
            segments.append({"text": text, "start": start, "end": end})
    return segments


def extract_structured_notification_events(transcript, segments):
    from services.llm.business import extract_lecture_notification_events
    return extract_lecture_notification_events(transcript, segments)


def repair_local_notification_events(raw_result, error):
    from services.llm.business import repair_local_notification_events as repair
    return repair(raw_result, error)


def generate_structured_class_overview(notes_markdown):
    from services.llm.business import generate_class_overview
    return generate_class_overview(notes_markdown)


def repair_structured_class_overview(raw_result, error):
    from services.llm.business import repair_class_overview
    return repair_class_overview(raw_result, error)


def merge_structured_notification_events(local_events, evidence):
    from services.llm.business import merge_lecture_notification_events
    return merge_lecture_notification_events(local_events, evidence)


def repair_merged_notification_events(raw_result, error, local_events, evidence):
    from services.llm.business import repair_merged_notification_events
    return repair_merged_notification_events(raw_result, error, local_events, evidence)


def synthesize_structured_notifications(groups):
    from services.llm.business import synthesize_lecture_notifications
    return synthesize_lecture_notifications(groups)


def cluster_structured_notifications(events):
    from services.llm.business import cluster_lecture_notification_events
    return cluster_lecture_notification_events(events)


NOTIFICATION_SECTION_START = "<!-- lecturemate:notifications:start -->"
NOTIFICATION_SECTION_END = "<!-- lecturemate:notifications:end -->"


def render_notification_section(markdown, notifications):
    """Replace only the generated marker range; never touch user-authored headings."""
    base = str(markdown or "").rstrip()
    start, end = base.find(NOTIFICATION_SECTION_START), base.find(NOTIFICATION_SECTION_END)
    if start >= 0 and end >= start:
        base = (base[:start] + base[end + len(NOTIFICATION_SECTION_END):]).rstrip()
    events = [item for item in notifications if isinstance(item, dict) and item.get("scope") == "class" and item.get("title")]
    if not events:
        return base + "\n"
    lines = [NOTIFICATION_SECTION_START, "## 课堂通知与作业提醒", ""]
    labels = (("summary", ""), ("action", "需要你做："), ("channel", "渠道："), ("identifier", "标识："), ("deadline", "截止时间："), ("constraint", "要求："), ("consequence", "说明："), ("uncertainty", "不确定性："))
    for event in events:
        lines.append(f"### {event['title']}")
        for field, label in labels:
            value = str(event.get(field) or "").strip()
            if value:
                lines.append(f"{label}{value}")
        lines.append("")
    lines.append(NOTIFICATION_SECTION_END)
    return base + "\n\n" + "\n".join(lines) + "\n"


def _analysis_debug_enabled():
    return os.getenv("LECTURE_ANALYSIS_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}


def _analysis_debug_writer(output):
    debug_dir = Path(output) / "debug"

    def write(event, payload):
        debug_dir.mkdir(parents=True, exist_ok=True)
        if event == "chunk":
            filename = f"analysis_chunk_{int(payload['index']):03d}.json"
        elif event == "merge_input":
            filename = "analysis_merge_input.json"
        elif event == "notification_finalization":
            filename = "analysis_notification_finalization.json"
        elif event == "notification_global_input":
            filename = "analysis_notification_global_input.json"
        elif event == "notification_global_output":
            filename = "analysis_notification_global_output.json"
        else:
            filename = "analysis_merge_output.json"
        atomic_write_json(debug_dir / filename, payload)

    return write
