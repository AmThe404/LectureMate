"""Persistent task records and a shared worker for Look course jobs."""

from __future__ import annotations

import queue
import logging
import hashlib
import json
import re
import shutil
import time
import uuid
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from threading import Condition, Event, Lock, RLock, Thread, current_thread

from services.storage_service import atomic_write_json, read_json_list
from services.lecture_manifest_service import ManifestValidationError, processing_operation
from services.processing_diagnostics import bind_processing_task, log_processing_event, unbind_processing_task
from utils.config import PROCESSING_TASKS_FILE
from utils.time import now_text


TASK_STATUSES = {"queued", "running", "waiting_retry", "completed", "failed", "interrupted", "cancelled"}
# Statuses that still own the lecture: deduplication, cleanup retention and
# recovery all treat a deferred (waiting_retry) task as active.
ACTIVE_TASK_STATUSES = {"queued", "running", "waiting_retry"}
TERMINAL_TASK_STATUSES = {"completed", "failed", "interrupted", "cancelled"}
WAITING_RETRY_MESSAGE = "等待转写服务恢复"
WAITING_RETRY_DETAIL = "进度已保存，无需重新上传音频"
logger = logging.getLogger(__name__)
TASK_STAGES = {
    "queued", "preparing", "downloading", "extracting_audio", "transcribing",
    "generating_slides", "generating_timeline", "generating_notes", "analyzing",
    "saving", "extracting_review", "synthesizing_review", "completed", "failed",
}


class TaskRetryNotQueuedError(RuntimeError):
    """Admission failed before any worker can act on this retry."""


def validate_retry_resources(task):
    """Validate the current account and published attempt without running a pipeline."""
    from services.tongji_account_service import AccountNotFoundError, get_tongji_account_service
    if task.get("task_type") == "course_review":
        from services.course_review_service import ReviewOutlineError, validate_review_retry

        source = task.get("source") or {}
        try:
            get_tongji_account_service().get_owned_account(task["owner_user_id"], source.get("account_id"))
        except AccountNotFoundError as exc:
            raise ValueError("关联 Look 账号已解绑或无权访问") from exc
        try:
            validate_review_retry(task)
        except ReviewOutlineError as exc:
            if exc.status != 409:
                raise
            raise ValueError(str(exc)) from exc
        return None  # The worker rechecks live course membership before resuming.

    from routes.look_routes import account_output_dir
    from services.lecture_manifest_service import read_manifest

    source = ProcessingTaskService._source(task.get("source"))
    if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) for value in source.values()):
        raise ValueError("任务课程或课次 ID 无效")
    owner = task["owner_user_id"]
    operation = processing_operation(task.get("operation"))
    if task.get("source_type") != "look" or task.get("task_type") != "lecture_processing":
        raise ValueError("任务类型不支持重试")
    try:
        get_tongji_account_service().get_owned_account(owner, source["account_id"])
    except AccountNotFoundError as exc:
        raise ValueError("关联 Look 账号已解绑或无权访问") from exc
    if operation in {"process", "reprocess"}:
        # A queued task or retry must not outlive a closed off-enrollment
        # processing gate. The worker repeats this check before running.
        from routes.look_routes import require_search_processing_enabled
        require_search_processing_enabled(owner, source["account_id"], source["course_id"], manager=get_tongji_account_service())
    identity = {"owner_user_id": owner, **source}
    manifest = read_manifest(account_output_dir(owner, **source), identity)
    latest = (manifest or {}).get("latest_attempt") or {}
    active = (manifest or {}).get("active_result") or {}
    # A queued regeneration may be interrupted before it creates an attempt.
    # Its admission snapshot identifies the unchanged source state in that case.
    unstarted_regeneration = (not task.get("run_id") and operation == "regenerate"
                              and task.get("regenerate_source_run_id") == active.get("run_id")
                              and (task.get("regenerate_snapshot") or {}).get("manifest") == _retry_fingerprint(manifest))
    if not task.get("run_id") and latest and not unstarted_regeneration:
        raise ValueError("任务缺少可核对的处理批次，不能重试其他课次尝试")
    if task.get("run_id") and latest.get("run_id") != task["run_id"]:
        raise ValueError("任务对应的处理批次已变化，请检查当前课次")
    published_note = None
    if active.get("note_id"):
        from services.storage_service import read_json_list
        from utils.config import DATA_FILE
        notes = read_json_list(DATA_FILE, "笔记数据读取失败") if DATA_FILE.exists() else []
        published_note = next((note for note in notes if note.get("id") == active["note_id"]), None)
        if published_note:
            if (published_note.get("user_id") != owner or published_note.get("source_type") != "look"
                    or any((published_note.get("source") or {}).get(key) != value for key, value in source.items())):
                raise ValueError("已发布笔记身份与任务不一致，不能重试")
            if published_note.get("note_state") == "deleted":
                raise ValueError("关联笔记已删除，请先确认是否恢复笔记")
    recover_note_sync = (latest.get("status") == "completed" and active.get("run_id") == latest.get("run_id")
                         and active.get("note_id") and task.get("run_id") == latest.get("run_id")
                         and latest.get("operation") == operation and published_note is None)
    # A process task may be bound to an earlier explicit reprocess run (for
    # example after recovering its remote task). Retrying that same task must
    # keep resuming the same resumable run even when an older published result
    # still exists, instead of forcing a new extraction and Bcut submission.
    resumable_reprocess = (operation == "process" and bool(task.get("run_id"))
                           and task.get("run_id") == latest.get("run_id")
                           and latest.get("operation") == "reprocess"
                           and latest.get("status") in {"processing", "partial", "interrupted", "failed"})
    if latest.get("status") == "completed" and not (recover_note_sync or unstarted_regeneration):
        raise ValueError("课次已有完成的处理结果，请检查任务与笔记状态")
    if operation == "process" and active and not (recover_note_sync or resumable_reprocess):
        raise ValueError("课次已有发布结果，不能重复重试处理；请检查或恢复笔记")
    if operation == "regenerate":
        if not active.get("run_id"):
            raise ValueError("缺少已发布的可复用课堂产物，不能重试重新生成")
        from services.lecture_processing_service import LectureProcessingService
        from services.lecture_manifest_service import generation_dir
        try:
            LectureProcessingService._regeneration_inputs(
                generation_dir(account_output_dir(owner, **source), active["run_id"]), identity, active.get("artifacts", {})
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("已发布课堂产物不可复用，不能重试重新生成") from exc
    return manifest


def _retry_fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _update_look_cache(task, refresh_retries=2, task_service=None):
    if not isinstance(task, dict) or task.get("source_type") != "look":
        return
    source = task.get("source") or {}
    revision = None
    try:
        from services.look_cache_service import get_look_cache_service
        cache = get_look_cache_service()
        args = (task.get("owner_user_id"), source.get("account_id"), source.get("course_id"), source.get("lecture_id"))
        current = (cache.get_lecture_states(*args[:3]).get("states") or {}).get(args[3], {})
        revision = int(current.get("revision", 0))
        terminal = task.get("status") not in ACTIVE_TASK_STATUSES
        current_task = current.get("task") or {}
        # A delayed terminal callback must not replace another active task,
        # including a queued task that has not acquired its new run_id yet.
        if terminal and current_task.get("id") and current_task["id"] != task["id"]:
            return
        projection = {}
        if terminal and task.get("run_id"):
            from routes.look_routes import account_output_dir, lecture_result_payload_for_output, _lecture_cache_state
            from services.lecture_manifest_service import read_manifest
            output = account_output_dir(args[0], args[1], args[2], args[3])
            manifest = read_manifest(output, {"owner_user_id": args[0], **source})
            if manifest and (manifest.get("latest_attempt") or {}).get("run_id") != task["run_id"]:
                return
            if manifest:
                # Refresh against the service that owns the task table being
                # written: the runtime default service may point at another
                # file (e.g. a restarted instance in tests), and reading with
                # it would treat the interrupted task as an orphan and write
                # the manifest as interrupted before a task-center retry can
                # resume it.
                payload = lecture_result_payload_for_output(
                    output, args[0], args[2], args[3], args[1], recover_note=False,
                    task_service=task_service,
                )
                if (payload.get("latest_attempt") or {}).get("run_id") != task["run_id"]:
                    return
                projection = _lecture_cache_state(payload)
        state = {}
        if terminal or task.get("stage") in {"queued", "preparing"} or current_task.get("run_id") != task.get("run_id"):
            state.update(resume_available=False, retryable=task.get("status") in {"failed", "interrupted"},
                         can_resume=task.get("status") in {"failed", "interrupted"})
            for branch in ("notes", "analysis", "overview", "notifications"):
                state.update({branch + "_status": "not_started", branch + "_error": ""})
        state.update({"stage": {"downloading": "replay", "extracting_audio": "audio", "transcribing": "asr",
                                "generating_slides": "slides", "generating_timeline": "timeline", "generating_notes": "notes",
                                "analyzing": "analysis", "saving": "note_sync"}.get(task.get("stage"), task.get("stage")),
                      **projection,
                      "task": {"id": task["id"], "operation": task.get("operation"), "status": task.get("status"),
                       "stage": task.get("stage"), "run_id": task.get("run_id"), "updated_at": task.get("updated_at")},
             "task_status": task.get("status"), "task_stage": task.get("stage"),
             "status": "processing" if task.get("status") in ACTIVE_TASK_STATUSES else task.get("status"),
             "processing_status": "processing" if task.get("status") in ACTIVE_TASK_STATUSES else task.get("status"),
             "message": (task.get("error") or {}).get("message", ""),
             "is_running": task.get("status") in ACTIVE_TASK_STATUSES})
        if task.get("stage") in {"queued", "preparing"}:
            state["stage"] = task["stage"]
        if not cache.update_lecture_state(*args, state, revision=revision + 1) and refresh_retries:
            latest = (cache.get_lecture_states(*args[:3]).get("states") or {}).get(args[3], {})
            if int(latest.get("revision", 0)) > revision:
                # Rebuild against the new snapshot rather than dropping the
                # terminal state after a concurrent Note/cache update.
                _update_look_cache(task, refresh_retries=refresh_retries - 1, task_service=task_service)
    except (OSError, TypeError, ValueError) as error:
        log_processing_event("task_cache_sync_failed", stage=task.get("stage"), error=error)
        if revision is None:
            return
        try:
            from services.look_cache_service import get_look_cache_service
            get_look_cache_service().invalidate_lecture_state(
                task.get("owner_user_id"), source.get("account_id"), source.get("course_id"), source.get("lecture_id"),
                expected_revision=revision,
            )
        except (OSError, TypeError, ValueError):
            pass
_TRANSITIONS = {
    "queued": {"running", "cancelled"},
    "running": {"completed", "failed", "interrupted", "cancelled", "waiting_retry"},
    "waiting_retry": {"running", "cancelled"},
    "failed": {"queued"},
    "interrupted": {"queued"},
    "completed": set(),
    "cancelled": set(),
}


class ProcessingTaskService:
    """Owns task persistence, state transitions, and owner-scoped access."""

    def __init__(self, path=None, retry_validator=None):
        self.path = Path(path or PROCESSING_TASKS_FILE)
        self._lock = RLock()
        self._retry_validator = retry_validator or validate_retry_resources

    def _read(self):
        return read_json_list(self.path, "后台任务数据读取失败") if self.path.exists() else []

    def _write(self, tasks):
        atomic_write_json(self.path, tasks)

    @staticmethod
    def _source(source):
        normalized = {key: str((source or {}).get(key) or "").strip() for key in ("account_id", "course_id", "lecture_id")}
        if not all(normalized.values()):
            raise ValueError("课程任务来源无效")
        return normalized

    @staticmethod
    def _public(task):
        return deepcopy(task)

    def create_or_get_active(self, owner_user_id, source, *, operation="process", publish_cache=True):
        operation = processing_operation(operation)
        owner = str(owner_user_id or "").strip()
        source = self._source(source)
        if not owner:
            raise ValueError("任务所属用户无效")
        with self._lock:
            tasks = self._read()
            for task in tasks:
                if task.get("owner_user_id") == owner and task.get("source") == source and task.get("status") in ACTIVE_TASK_STATUSES:
                    return self._public(task), False
            task = {
                "id": str(uuid.uuid4()), "owner_user_id": owner, "task_type": "lecture_processing", "source_type": "look",
                "source": source, "status": "queued", "stage": "queued",
                "display": {"course_name": "", "lecture_name": ""},
                "operation": operation,
                "progress": {"percent": None, "message": "等待处理", "detail": ""},
                "run_id": None, "note_id": None, "created_at": now_text(), "updated_at": now_text(),
                "started_at": None, "finished_at": None, "error": None,
            }
            tasks.append(task)
            self._write(tasks)
            if publish_cache:
                _update_look_cache(task, task_service=self)
            return self._public(task), True

    def enqueue_lecture_action(self, owner, source, operation, *, validate, enqueue, expected, action_id):
        """Atomically recheck a confirmed costly action and admit one existing worker task."""
        from services.tongji_account_service import get_tongji_account_service
        from services.lecture_processing_admission import LectureAdmissionError
        with self._lock, get_tongji_account_service()._lock:
            if validate() != expected:
                raise LectureAdmissionError('课次状态已变化，请重新发起提案', 'LECTURE_STATE_CHANGED')
            task, created = self.create_or_get_active(owner, source, operation=operation, publish_cache=False)
            if not created:
                raise LectureAdmissionError('该课次已有处理任务', 'LECTURE_TASK_ACTIVE')
            tasks = self._read()
            stored = next(item for item in tasks if item['id'] == task['id'])
            stored.update(processing_action_id=action_id, processing_accepted=False,
                          display=expected['display'])
            try:
                self._write(tasks)
                enqueue(task['id'])
            except Exception as exc:
                # No consumer accepted the task: remove only our newly created record.
                self._write([item for item in tasks if item['id'] != task['id']])
                raise LectureAdmissionError('处理任务未能入队',
                    getattr(exc, 'code', 'LECTURE_TASK_CREATE_FAILED'), 503) from exc
            stored['processing_accepted'] = True
            try:
                self._write(tasks)
            except OSError as exc:
                raise LectureAdmissionError('任务已入队但回执未保存', 'LECTURE_TASK_RECEIPT_UNCERTAIN', 503) from exc
            _update_look_cache(stored, task_service=self)
            return self._public(stored), True

    def enqueue_regeneration(self, owner_user_id, source, *, validate, enqueue, expected=None, action_id=None):
        """Validate and admit one generation using the existing task store and queue."""
        owner = str(owner_user_id or "").strip()
        source = self._source(source)
        if not owner or not callable(validate) or not callable(enqueue):
            raise ValueError("重新生成任务参数无效")
        if action_id is not None and (not isinstance(action_id, str) or len(action_id) != 32
                                      or any(char not in "0123456789abcdef" for char in action_id)):
            raise ValueError("操作 ID 无效")
        from services.tongji_account_service import get_tongji_account_service
        with self._lock, get_tongji_account_service()._lock:
            tasks = self._read()
            for task in tasks:
                if (task.get("owner_user_id") == owner and task.get("source") == source
                        and task.get("status") in ACTIVE_TASK_STATUSES):
                    if action_id or task.get("operation") != "regenerate":
                        raise ValueError("该课次已有活跃任务，不能同时重新生成")
                    return self._public(task), False
            resolved = validate()
            if expected is not None and expected != resolved["snapshot"]:
                raise ValueError("课次、笔记或已保存输入已变化，请重新发起操作")
            now = now_text()
            task = {
                "id": str(uuid.uuid4()), "owner_user_id": owner, "task_type": "lecture_processing", "source_type": "look",
                "source": source, "status": "queued", "stage": "queued", "operation": "regenerate",
                "display": resolved["display"], "progress": {"percent": None, "message": "等待处理", "detail": ""},
                "run_id": None, "note_id": None, "created_at": now, "updated_at": now,
                "started_at": None, "finished_at": None, "error": None,
                "regenerate_source_run_id": resolved["source_run_id"],
                "regenerate_note_id": resolved["note_id"],
                "regenerate_restore_token": resolved["restore_deleted_token"],
                "regenerate_require_active_note": resolved.get("require_active_note", False),
                "regenerate_snapshot": resolved["snapshot"],
                "regenerate_action_id": action_id, "regenerate_accepted": False,
            }
            tasks.append(task)
            self._write(tasks)
            try:
                enqueue(task["id"])
            except Exception as exc:
                tasks.pop()
                try:
                    self._write(tasks)
                except Exception as rollback_error:
                    raise RuntimeError("任务未能入队且任务记录回滚失败，需要人工核对") from rollback_error
                raise TaskRetryNotQueuedError("任务未能入队，任务记录已恢复") from exc
            if action_id:
                task["regenerate_accepted"] = True
                try:
                    self._write(tasks)
                except OSError as exc:
                    raise RuntimeError("队列已接收任务但回执无法持久化，需要核对状态") from exc
            _update_look_cache(task, task_service=self)
            return self._public(task), True

    def update_display(self, task_id, display):
        values = display if isinstance(display, dict) else {}
        normalized = {key: str(values.get(key) or "").strip() for key in ("course_name", "lecture_name")}
        with self._lock:
            tasks = self._read()
            task = next((item for item in tasks if item.get("id") == str(task_id)), None)
            if task is None:
                raise KeyError("任务不存在")
            task["display"] = normalized
            task["updated_at"] = now_text()
            self._write(tasks)
            _update_look_cache(task, task_service=self)
            return self._public(task)

    def enqueue_course_review(self, owner, source, lecture_ids, revision, course_name, *, validate, enqueue):
        from services.course_review_service import ReviewOutlineError, review_batches

        with self._lock:
            tasks = self._read()
            active = next((task for task in tasks if task.get("task_type") == "course_review"
                           and task.get("owner_user_id") == owner and task.get("source") == source
                           and task.get("status") in ACTIVE_TASK_STATUSES), None)
            if active:
                if set(lecture_ids) == set(active["review_lecture_ids"]):
                    return self._public(active)
                raise ReviewOutlineError("该课程已有提纲任务，请等待任务结束。", "REVIEW_TASK_ACTIVE", 409)

            validate()
            now = datetime.now().isoformat(sep=" ", timespec="microseconds")
            batches = len(review_batches(lecture_ids))
            task = {
                "id": str(uuid.uuid4()), "owner_user_id": owner, "task_type": "course_review",
                "source_type": "course_review", "source": source, "status": "queued", "stage": "queued",
                "operation": "review_outline", "display": {"course_name": course_name},
                "review_lecture_ids": lecture_ids, "review_revision": revision,
                "progress": {"percent": 0, "message": "等待生成提纲", "detail": f"已完成 0/{batches} 批"},
                "created_at": now, "updated_at": now, "started_at": None, "finished_at": None, "error": None,
            }
            tasks.append(task)
            self._write(tasks)
            try:
                enqueue(task["id"])
            except Exception as exc:
                tasks.pop()
                try:
                    self._write(tasks)
                except OSError as rollback_error:
                    raise RuntimeError("提纲任务未能入队且无法回滚，请检查任务中心。") from rollback_error
                raise TaskRetryNotQueuedError("提纲任务未能入队，请重试。") from exc
            return self._public(task)

    def list_owned(self, owner_user_id):
        owner = str(owner_user_id or "")
        with self._lock:
            tasks = [task for task in self._read() if task.get("owner_user_id") == owner]
        return sorted((self._public(task) for task in tasks), key=lambda task: task.get("updated_at") or "", reverse=True)

    def get_owned(self, task_id, owner_user_id):
        owner, task_id = str(owner_user_id or ""), str(task_id or "")
        with self._lock:
            task = next((item for item in self._read() if item.get("id") == task_id and item.get("owner_user_id") == owner), None)
        return self._public(task) if task else None

    def get(self, task_id):
        with self._lock:
            task = next((item for item in self._read() if item.get("id") == str(task_id)), None)
        return self._public(task) if task else None

    def transition(self, task_id, status, *, stage=None, progress=None, run_id=None, note_id=None, error=None):
        if status not in TASK_STATUSES:
            raise ValueError("任务状态无效")
        if stage is not None and stage not in TASK_STAGES:
            raise ValueError("任务阶段无效")
        with self._lock:
            tasks = self._read()
            task = next((item for item in tasks if item.get("id") == str(task_id)), None)
            if task is None:
                raise KeyError("任务不存在")
            current = task.get("status")
            if status != current and status not in _TRANSITIONS.get(current, set()):
                raise ValueError(f"不允许从 {current} 转换为 {status}")
            task["status"] = status
            task["stage"] = stage or ("completed" if status == "completed" else "failed" if status == "failed" else task.get("stage") or "queued")
            if status in {"queued", "running"} and not task.get("claim_token"):
                # The claim token follows the record from admission through the
                # worker's execution; a resumed attempt compares it with the
                # token persisted by the worker's own claim.
                task["claim_token"] = uuid.uuid4().hex
            if status not in {"queued", "running"}:
                # A finished, failed or interrupted task holds no claim: a
                # later resume must not present a token of an earlier claim.
                task.pop("claim_token", None)
            if progress is not None:
                task["progress"] = self._progress(progress)
            if run_id is not None:
                task["run_id"] = run_id
            if note_id is not None:
                task["note_id"] = note_id
            task["error"] = error if status == "failed" else None
            task["updated_at"] = now_text()
            if status == "running" and not task.get("started_at"):
                task["started_at"] = task["updated_at"]
            if status in TERMINAL_TASK_STATUSES:
                task["finished_at"] = task["updated_at"]
            # Keep a rejected recovery's record for inspection and any later retry.
            recovery_conflict = (status == "failed" and isinstance(error, dict)
                                 and error.get("code") == "ASR_RECOVERY_CONFLICT")
            if status not in {"running", "waiting_retry"}:
                waiting_record = task.get("waiting_retry") if recovery_conflict else task.pop("waiting_retry", None)
                waiting_run = waiting_record.get("run_id") if isinstance(waiting_record, dict) else None
                if waiting_run and (not recovery_conflict or waiting_run == task.get("run_id")):
                    # Cancelled/failed without a resumed attempt: cancel and
                    # unregister the detached slide branch of that run so a late
                    # result is never committed to staging.
                    from services.lecture_pipeline import discard_slide_branches
                    discard_slide_branches(waiting_run)
            self._write(tasks)
            _update_look_cache(task, task_service=self)
            return self._public(task)

    def record_waiting_retry(self, task_id, waiting):
        """Park the running task as ``waiting_retry`` in one write under the run lock.

        Called by the pipeline while it still holds the lecture run lock: the
        complete waiting record (with its token, progress and status
        ``waiting_retry``) is persisted before the lock is released, so a
        lecture read can never observe a released lock with a running task
        that has no waiting record (which would write the attempt as
        interrupted). The worker only wakes its scheduler afterwards and never
        writes the waiting record again.
        """
        waiting = dict(waiting or {})
        with self._lock:
            tasks = self._read()
            task = next((item for item in tasks if item.get("id") == str(task_id)), None)
            if task is None:
                raise KeyError("任务不存在")
            if task.get("status") != "running":
                raise ValueError(f"不允许从 {task.get('status')} 记录等待恢复")
            if not waiting.get("next_at"):
                raise ValueError("缺少下次重试时间")
            if not waiting.get("token"):
                waiting["token"] = uuid.uuid4().hex
            stage = waiting.get("stage") or task.get("stage") or "transcribing"
            task["status"] = "waiting_retry"
            task["stage"] = stage
            task["waiting_retry"] = waiting
            task["progress"] = self._progress({
                "percent": None, "message": WAITING_RETRY_MESSAGE, "detail": WAITING_RETRY_DETAIL,
            })
            task["error"] = None
            task["updated_at"] = now_text()
            self._write(tasks)
            _update_look_cache(task, task_service=self)
            return self._public(task)

    def clear_waiting_retry(self, task_id):
        """End the remote wait of a running task once its checkpoint is persisted.

        The transcription checkpoint is the boundary: the remote task has been
        consumed and its result is on disk, so a residual ``waiting_retry``
        record (a claimed deferred recovery or the poll budget of the current
        round) must not park this task on that remote task again. Only a
        ``running`` task is touched; the status itself never changes.
        """
        with self._lock:
            tasks = self._read()
            task = next((item for item in tasks if item.get("id") == str(task_id)), None)
            if task is None or task.get("status") != "running":
                return self._public(task) if task else None
            if not isinstance(task.get("waiting_retry"), dict):
                return self._public(task)
            task.pop("waiting_retry", None)
            task["updated_at"] = now_text()
            self._write(tasks)
            return self._public(task)

    def defer_for_retry(self, task_id, waiting):
        """Park a running task as ``waiting_retry`` in one write.

        Used when the caller has no delivery hook to hand the waiting record
        over under the lecture run lock; the Look task worker persists it under
        the lock through ``record_waiting_retry`` instead.
        """
        waiting = dict(waiting or {})
        if not waiting.get("token"):
            waiting["token"] = uuid.uuid4().hex
        return self._park_task(task_id, waiting, allowed=("running",))

    def park_waiting_retry(self, task_id, waiting):
        """Park a running task with a waiting record already persisted.

        A no-op when the pipeline already parked the task under the lecture run
        lock (``record_waiting_retry``): the record, status and token are never
        written a second time.
        """
        return self._park_task(task_id, dict(waiting or {}), allowed=("running",), once=True)

    def _park_task(self, task_id, waiting, *, allowed, once=False):
        with self._lock:
            tasks = self._read()
            task = next((item for item in tasks if item.get("id") == str(task_id)), None)
            if task is None:
                raise KeyError("任务不存在")
            if once and task.get("status") == "waiting_retry" and task.get("waiting_retry"):
                # Already parked (under the run lock or by an earlier call):
                # never overwrite the persisted record or mint another token.
                return self._public(task)
            if task.get("status") not in allowed:
                raise ValueError(f"不允许从 {task.get('status')} 转换为 waiting_retry")
            if not waiting.get("next_at"):
                raise ValueError("缺少下次重试时间")
            stage = waiting.get("stage") or task.get("stage") or "transcribing"
            task["status"] = "waiting_retry"
            task["stage"] = stage
            task["waiting_retry"] = waiting
            task["progress"] = self._progress({
                "percent": None, "message": WAITING_RETRY_MESSAGE, "detail": WAITING_RETRY_DETAIL,
            })
            task["error"] = None
            task["updated_at"] = now_text()
            self._write(tasks)
            _update_look_cache(task, task_service=self)
            return self._public(task)

    def claim_waiting_retry(self, task_id, *, now=None, token=None):
        """Under the lock, resume one due deferred task; stale or duplicate callbacks are ignored."""
        with self._lock:
            tasks = self._read()
            task = next((item for item in tasks if item.get("id") == str(task_id)), None)
            if task is None or task.get("status") != "waiting_retry":
                return None
            waiting = task.get("waiting_retry")
            if not isinstance(waiting, dict) or not waiting.get("next_at"):
                return None
            if token is not None and waiting.get("token") != token:
                return None
            if now is not None and float(waiting["next_at"]) > float(now):
                return None
            task["status"] = "running"
            task["error"] = None
            # The worker's own claim: the token minted for this claim is
            # persisted with the record and carried in the claim snapshot, so
            # a resume must present the same token as the persisted record.
            task["claim_token"] = uuid.uuid4().hex
            # A claim of a task that was claimed before and interrupted by a
            # process exit (the task center retry of the interrupted claimed
            # task): the task moves from queued to running with its waiting
            # record already attached, so this is a resume of the same round.
            claimed_at = now_text()
            waiting = task.get("waiting_retry") if isinstance(task.get("waiting_retry"), dict) else {}
            if waiting:
                waiting = dict(waiting)
                waiting["claimed_at"] = claimed_at
                task["waiting_retry"] = waiting
            task["progress"] = self._progress({
                "percent": None, "message": "正在恢复转写查询", "detail": WAITING_RETRY_DETAIL,
            })
            task["updated_at"] = claimed_at
            self._write(tasks)
            _update_look_cache(task, task_service=self)
            return self._public(task)

    def record_poll_state(self, task_id, state):
        """Persist the result-polling budget (deadline + queries spent) on a running task.

        Written on every poll-state report (ordinary pending response, transient
        network error, 412) so the original deadline and consumed queries survive
        a process exit in the same automatic-recovery round. Only ``running``
        tasks are updated; a task that already moved to another state is left
        alone.
        """
        if not isinstance(state, dict):
            return None
        with self._lock:
            tasks = self._read()
            task = next((item for item in tasks if item.get("id") == str(task_id)), None)
            if task is None or task.get("status") != "running":
                return None
            existing = task.get("waiting_retry") if isinstance(task.get("waiting_retry"), dict) else None
            record = dict(existing or {})
            attempts = state.get("poll_attempts")
            attempts = int(attempts) if isinstance(attempts, (int, float)) and not isinstance(attempts, bool) else 0
            deadline_at = state.get("deadline_at")
            if not isinstance(deadline_at, (int, float)) or isinstance(deadline_at, bool):
                deadline_at = record.get("deadline_at")
            limit = state.get("poll_limit", record.get("poll_limit"))
            record.update({"deadline_at": deadline_at,
                           "poll_attempts": max(attempts, int(record.get("poll_attempts") or 0))})
            if limit is not None:
                record["poll_limit"] = limit
            started = state.get("poll_started_at")
            if isinstance(started, (int, float)) and not isinstance(started, bool):
                previous_started = record.get("poll_started_at")
                record["poll_started_at"] = min(float(started), float(previous_started)) if isinstance(
                    previous_started, (int, float)) and not isinstance(previous_started, bool) else float(started)
            # Mark that the task was already running a resumed round: a later
            # re-queue must not treat the next attempt as the first claim of
            # the round (the original deadline/attempts stay).
            record["claimed_at"] = now_text()
            if existing is not None and record == existing:
                return self._public(task)
            task["waiting_retry"] = record
            self._write(tasks)
            return self._public(task)

    def list_waiting_retry(self):
        """Deferred tasks (cheap pre-check for the worker's next wake-up time)."""
        with self._lock:
            tasks = self._read()
        return [{"id": task["id"], "waiting_retry": task.get("waiting_retry")} for task in tasks
                if task.get("status") == "waiting_retry" and isinstance(task.get("waiting_retry"), dict)
                and isinstance(task["waiting_retry"].get("next_at"), (int, float))]

    def due_waiting_retry(self, now=None):
        """Return active deferred tasks whose next attempt time has been reached."""
        now = time.time() if now is None else float(now)
        with self._lock:
            tasks = self._read()
        return [self._public(task) for task in tasks
                if task.get("status") == "waiting_retry"
                and isinstance(task.get("waiting_retry"), dict)
                and isinstance(task["waiting_retry"].get("next_at"), (int, float))
                and float(task["waiting_retry"]["next_at"]) <= now]

    def update_progress(self, task_id, stage, progress):
        return self.transition(task_id, "running", stage=stage, progress=progress)

    def _retry_candidate(self, tasks, task_id, owner_user_id):
        task = next((item for item in tasks if item.get("id") == str(task_id)
                     and item.get("owner_user_id") == str(owner_user_id)), None)
        if task is None:
            return None, None
        if task.get("status") not in {"failed", "interrupted"}:
            raise ValueError("当前任务不能重试")
        review = task.get("task_type") == "course_review"
        source = task["source"] if review else self._source(task.get("source"))
        if any(item is not task and item.get("owner_user_id") == task["owner_user_id"]
               and item.get("source") == source and item.get("status") in ACTIVE_TASK_STATUSES for item in tasks):
            raise ValueError("该课程已有提纲任务，不能同时重试" if review else "该课次已有活跃任务，不能同时重试")
        manifest = self._retry_validator(task)
        return task, {"task_hash": _retry_fingerprint(task), "manifest_hash": _retry_fingerprint(manifest)}

    def retry_preview(self, task_id, owner_user_id):
        with self._lock:
            task, snapshot = self._retry_candidate(self._read(), task_id, owner_user_id)
            return (self._public(task), snapshot) if task else (None, None)

    def retry(self, task_id, owner_user_id, *, enqueue, expected=None, action_id=None):
        if not callable(enqueue):
            raise ValueError("任务队列不可用")
        if action_id is not None and (not isinstance(action_id, str) or len(action_id) != 32
                                      or any(char not in "0123456789abcdef" for char in action_id)):
            raise ValueError("操作 ID 无效")
        from services.tongji_account_service import get_tongji_account_service
        account_lock = get_tongji_account_service()._lock if self._retry_validator is validate_retry_resources else nullcontext()
        with self._lock, account_lock:
            tasks = self._read()
            task, snapshot = self._retry_candidate(tasks, task_id, owner_user_id)
            if task is None:
                return None
            if expected is not None and expected != snapshot:
                raise ValueError("任务或课次状态已变化，请重新发起重试")
            original = deepcopy(task)
            progress = task["progress"] if task.get("task_type") == "course_review" else {}
            task.update(status="queued", stage="queued", progress=self._progress({**progress, "message": "等待重新处理"}),
                        error=None, updated_at=now_text(), finished_at=None, last_retry_action_id=action_id,
                        last_retry_accepted=False, claim_token=uuid.uuid4().hex)
            self._write(tasks)
            try:
                enqueue(task["id"])
            except Exception as exc:
                task.clear()
                task.update(original)
                try:
                    self._write(tasks)
                except Exception as rollback_error:
                    logger.exception("Unable to roll back failed enqueue for task %s", task_id)
                    raise RuntimeError("任务入队失败且无法恢复任务状态，请检查任务记录") from rollback_error
                raise TaskRetryNotQueuedError("任务未能入队，原任务状态已恢复") from exc
            if action_id:
                task["last_retry_accepted"] = True
                try:
                    self._write(tasks)
                except OSError as exc:
                    raise RuntimeError("任务已提交队列，但回执写入失败，需核对实际状态") from exc
            _update_look_cache(task, task_service=self)
            return self._public(task)

    def delete_terminal(self, task_id, owner_user_id):
        """Delete only one owned control-plane record after it reaches a terminal state."""
        owner, task_id = str(owner_user_id or ""), str(task_id or "")
        with self._lock:
            tasks = self._read()
            task = next((item for item in tasks if item.get("id") == task_id and item.get("owner_user_id") == owner), None)
            if task is None:
                return None
            if task.get("status") not in {"completed", "cancelled", "failed", "interrupted"}:
                raise ValueError("进行中的任务不能移除")
            remaining = [item for item in tasks if item.get("id") != task_id]
            self._write(remaining)
            if not self._run_is_referenced(task, remaining):
                self._cleanup_failed_staging_temp(task)
            return self._public(task)

    @staticmethod
    def _run_is_referenced(task, remaining):
        """Keep shared run audio while another task can still use or retry it."""
        owner = task.get("owner_user_id")
        source = task.get("source")
        run_id = task.get("run_id")
        for item in remaining:
            if item.get("owner_user_id") != owner or item.get("source") != source:
                continue
            if item.get("status") in ACTIVE_TASK_STATUSES:
                # An active task may not have registered its run_id yet, but it
                # can resume the same run before its first stage callback.
                return True
            if run_id and item.get("run_id") == run_id:
                return True
        return False

    @staticmethod
    def _cleanup_failed_staging_temp(task):
        """Remove only the private temp audio of a removed failed Look run."""
        if (task.get("status") not in {"failed", "interrupted"}
                or task.get("source_type") != "look"
                or task.get("task_type") != "lecture_processing"
                or not task.get("run_id")):
            return
        try:
            from routes.look_routes import account_output_dir
            from services.lecture_manifest_service import staging_dir
            source = ProcessingTaskService._source(task.get("source"))
            root = account_output_dir(task["owner_user_id"], source["account_id"], source["course_id"], source["lecture_id"])
            shutil.rmtree(staging_dir(root, task["run_id"]) / "temp", ignore_errors=True)
        except (ImportError, OSError, TypeError, ValueError):
            pass

    def clear_owned_completed_or_cancelled(self, owner_user_id):
        """Clear the safe terminal subset without affecting retryable task records."""
        owner = str(owner_user_id or "")
        with self._lock:
            tasks = self._read()
            retained = [item for item in tasks if not (item.get("owner_user_id") == owner and item.get("status") in {"completed", "cancelled"})]
            deleted_count = len(tasks) - len(retained)
            if deleted_count:
                self._write(retained)
            return deleted_count

    def recover_interrupted(self):
        from services.course_review_service import ReviewOutlineError, published_review_progress

        with self._lock:
            tasks = self._read()
            recovered = []
            for task in tasks:
                if task.get("status") in {"queued", "running"}:
                    task["status"] = "interrupted"
                    published_progress = None
                    if task.get("task_type") == "course_review":
                        try:
                            published_progress = published_review_progress(task)
                        except ReviewOutlineError:
                            logger.warning("Unable to read course review publication for task %s", task["id"])
                            published_progress = None
                        if published_progress is not None:
                            task.update(status="completed", stage="completed",
                                        progress=self._progress(published_progress))
                    if published_progress is None:
                        # 中断后保留已完成部分说明，但不要继续显示旧的“正在…”进度。
                        current_progress = task.get("progress") or {}
                        task["progress"] = self._progress({
                            "percent": None,
                            "message": "上次处理已中断，可重试",
                            "detail": current_progress.get("detail", ""),
                        })
                    task["finished_at"] = task["updated_at"] = now_text()
                    task["error"] = None
                    recovered.append(self._public(task))
            if recovered:
                self._write(tasks)
                for task in recovered:
                    _update_look_cache(task, task_service=self)
            return recovered

    @staticmethod
    def _progress(progress):
        progress = progress or {}
        percent = progress.get("percent")
        if percent is not None and (not isinstance(percent, int) or isinstance(percent, bool) or not 0 <= percent <= 100):
            raise ValueError("任务进度无效")
        return {"percent": percent, "message": str(progress.get("message") or ""), "detail": str(progress.get("detail") or "")}


class ProcessingTaskWorker:
    """One daemon thread that isolates each task failure and keeps draining the queue.

    A task that reports ``DeferredRetry`` (HTTP 412 on a Bcut result query) is
    parked as ``waiting_retry`` with a persisted ``next_at`` time instead of
    sleeping in the worker thread. The same thread waits on the queue with a
    timeout derived from the nearest ``next_at`` so other runnable tasks keep
    running; at start, after each task and before the next ordinary task is
    taken, a due deferred task is claimed and resumed with the same task
    record, run id and remote task id, so continuous ordinary traffic cannot
    starve it past its polling budget. A failed scan or claim is logged, backed
    off with a finite wait and never ends the thread.
    """

    WAIT_POLL_CAP_SECONDS = 0.5
    SCAN_BACKOFF_INITIAL_SECONDS = 0.5
    SCAN_BACKOFF_MAX_SECONDS = 30.0

    def __init__(self, task_service, processor, clock=time.time):
        self.task_service = task_service
        self.processor = processor
        self._clock = clock
        self._queue = queue.Queue()
        # One lock guards the stop flag, the wake condition and every
        # non-blocking dequeue, so a stop can never interleave with a dequeue
        # and leave an item taken (or enqueued) without its settlement.
        self._state_lock = Lock()
        self._state = Condition(self._state_lock)
        self._stopping = False
        self._waiting_idle = False
        self._thread = None
        self._scan_failures = 0
        self._backoff_until = None
        # Ordinary item already taken from the queue whose ``task_done`` is owed,
        # and the item held while a due retry is claimed ahead of it.
        self._queue_owner = None
        self._pending_task_id = None
        self._finishing_retry = False
        # Due deferred tasks found by the last scan that have not been claimed
        # yet: a held ordinary item waits until they are claimed or vanish.
        self._waiting_due = False

    def start(self):
        # Checking the existing thread, registering the new one and starting
        # it happen under the same state lock, so a concurrent ``stop`` can
        # never try to join a thread that has not been started yet, and a
        # concurrent ``start`` can never start a second worker. The join is
        # done by the caller outside this lock.
        with self._state_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stopping = False
            thread = Thread(target=self._run, name="lecture-processing-worker", daemon=True)
            self._thread = thread
            thread.start()

    def enqueue(self, task_id):
        with self._state_lock:
            self._queue.put(str(task_id))
            self._state.notify_all()

    def join_idle(self, timeout=None):
        completed = Event()
        Thread(target=lambda: (self._queue.join(), completed.set()), daemon=True).start()
        return completed.wait(timeout)

    def stop(self):
        # Stopping only sets the stop flag under the state lock and wakes the
        # finite queue wait; nothing is put on the queue (no sentinel), so
        # items still queued -- including ones enqueued after the stop request
        # but before the thread exits -- stay in FIFO order and unsettled for
        # the next start. Only the item the worker already took is settled by
        # the worker itself.
        with self._state_lock:
            self._stopping = True
            self._state.notify_all()
            thread = self._thread
        if thread and thread is not current_thread():
            thread.join(timeout=1)

    def _stopped(self):
        with self._state_lock:
            return self._stopping

    def _wake_waiters(self):
        with self._state_lock:
            self._state.notify_all()

    def _dequeue(self, timeout):
        """Take one ordinary item without blocking while holding the state lock.

        Returns ``None`` when stopping or when nothing arrived within the
        finite ``timeout``. While the queue is empty the condition wait
        releases the lock, so ``enqueue`` and ``stop`` can wake it; the wait is
        always finite so a due-retry scan still happens without new traffic.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        with self._state_lock:
            while True:
                if self._stopping:
                    return None
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._waiting_idle = True
                    self._state.wait(remaining)
                    self._waiting_idle = False
                    continue
                self._queue_owner = item
                self._pending_task_id = item
                return item

    def _wait_or_stop(self, timeout):
        with self._state_lock:
            if not self._stopping and timeout > 0:
                self._state.wait(timeout)
            return self._stopping

    def _run(self):
        # A due deferred retry persisted before start is claimed first, before
        # any ordinary queued task is taken. The scan is inside the loop's
        # guarded section so a storage failure backs off instead of ending
        # the only worker thread.
        self._resume_due()
        # The single ordinary queue item taken but not yet executed (or
        # confirmed not runnable). It is owned across iterations: its
        # ``task_done`` is owed only once it has actually run, and no further
        # ordinary item is taken while it is held.
        held = None
        while True:
            try:
                if self._stopped():
                    # Settle only the item already taken from the queue; items
                    # still queued are left untouched (order and pending
                    # ``task_done`` count) for a later start.
                    if held is not None:
                        self._release_queue_item()
                        held = None
                    return
                if held is None:
                    # Idle: wait on the queue until an ordinary item arrives or
                    # the next deferred scan is due. Dequeue and stop share the
                    # state lock, and the wait timeout is always finite, so a
                    # failed scan and a stop request wake it up while anything
                    # enqueued after the stop request stays queued.
                    item = self._dequeue(self._scan_timeout())
                    if item is None:
                        if self._stopped():
                            return
                        self._resume_due()
                        continue
                    held = item
                # Due retries are claimed before the held ordinary task runs.
                # A retry that ran, or a failed scan/claim, keeps the item
                # held for the next iteration; it is never dropped and no
                # other ordinary item is taken meanwhile.
                self._finishing_retry = False
                if self._resume_due(held=held):
                    # Yield the held item until the retry ran, the worker
                    # stops or the bounded backoff elapses; never spin. When
                    # stopping, the next iteration releases the held item.
                    if not self._stopped():
                        self._wait_or_stop(self._retry_wait_seconds())
                    continue
                self._execute_pending(held)
            except Exception as exc:
                # A storage read failure while scanning deferred tasks must not
                # end the only worker thread: log it and back off before the
                # next scan. The held item stays owned and runs on a later
                # iteration; once it has run (or is not runnable) it is
                # released here exactly once.
                self._scan_failed(exc)
                continue
            finally:
                # A held item whose ``task_done`` is still owed stays owned: it
                # has not been confirmed executed or not runnable yet.
                if held is not None and self._pending_task_id != held and self._queue_holds(held):
                    self._release_queue_item()
                    held = None

    def _execute_pending(self, task_id):
        diagnostic_token = None
        try:
            diagnostic_token = bind_processing_task(task_id)
            task = self.task_service.get(task_id)
            if not task or task.get("status") != "queued":
                # The queue item is confirmed not runnable (already finished or
                # gone): mark it resolved so its ``task_done`` is called once
                # and it never blocks later queued tasks.
                self._pending_task_id = None
                return
            self._pending_task_id = None
            log_processing_event("task_start", operation=task.get("operation", "process"))
            progress = task["progress"] if task.get("task_type") == "course_review" else {}
            task = self.task_service.transition(task_id, "running", stage="preparing", progress={**progress, "message": "正在准备处理"})
            self._execute(task, diagnostic_token)
            # The task is finished: claim a due deferred task right away so
            # sustained ordinary traffic cannot starve it past its budget.
            self._resume_due()
        except Exception as exc:
            if self._pending_task_id == task_id:
                # The task could not even be looked up or started: keep it
                # pending so the next iteration executes it again.
                self._scan_failed(exc)
            else:
                # A queued item that no longer exists or is no longer runnable
                # (e.g. a duplicate enqueue of a finished task) is done with:
                # it is released and never blocks later queued tasks.
                self._pending_task_id = None
                self._fail(task_id, *self._exc_info())
        finally:
            if diagnostic_token is not None:
                unbind_processing_task(diagnostic_token)

    def _queue_holds(self, item):
        """True when ``item`` was taken from the queue and its ``task_done`` is owed."""
        return self._queue_owner is not None and self._queue_owner is item

    def _release_queue_item(self, item=None):
        # ``item`` is passed as an identity check so a stale owner can never
        # call ``task_done`` for an item it does not hold.
        if item is not None and not self._queue_holds(item):
            return
        self._queue_owner = None
        self._queue.task_done()

    def _resume_due(self, held=None):
        """Claim and run deferred tasks whose next attempt time has been reached.

        Runs only on the worker thread (at start, after each task and on an
        idle wake-up), so a due retry never preempts the task being executed.
        ``held`` is the ordinary queue item already taken but not yet executed:
        it is kept as ``_pending_task_id`` so it runs, in order, as soon as the
        claimed retry has finished, and is never dropped when the scan or the
        claim fails and the worker backs off.
        Returns ``True`` when the held item must not be executed yet (a retry
        was claimed and ran, the scan failed or the worker is stopping),
        ``False`` otherwise.
        """
        if held is not None:
            self._pending_task_id = held
        if self._stopped():
            return held is not None
        if self._backoff_until is not None and self._clock() < self._backoff_until:
            # Still backing off after a failed scan/claim: the due state is
            # unknown, so a held ordinary item is kept (not executed and not
            # released) until the backoff elapses and the scan succeeds.
            return held is not None
        try:
            due = self.task_service.due_waiting_retry(self._clock())
        except Exception as exc:
            self._scan_failed(exc)
            # The scan failed: whether a retry is due is unknown, so the held
            # ordinary item must not be released as if none were due. Keep it
            # pending; the next iteration waits out the bounded backoff, then
            # rescans and claims the due retry ahead of it.
            return held is not None
        self._waiting_due = bool(due)
        resumed = False
        for waiting in due:
            if self._stopped():
                break
            task_id = waiting["id"]
            token = (waiting.get("waiting_retry") or {}).get("token")
            diagnostic_token = None
            try:
                claimed = self.task_service.claim_waiting_retry(task_id, now=self._clock(), token=token)
            except Exception as exc:
                # The task stays waiting_retry and is retried on a later scan;
                # the held ordinary item stays pending and is not lost.
                self._scan_failed(exc)
                return True
            if not claimed:
                # The deferred task vanished or was claimed by another path:
                # nothing due remains to wait for.
                self._waiting_due = False
                continue
            self._scan_failures = 0
            self._backoff_until = None
            resumed = True
            try:
                diagnostic_token = bind_processing_task(task_id)
                log_processing_event("task_resume", operation=claimed.get("operation", "process"))
                self._execute(claimed, diagnostic_token)
            except Exception:
                self._fail(task_id, *self._exc_info())
            finally:
                if diagnostic_token is not None:
                    unbind_processing_task(diagnostic_token)
                self._finishing_retry = True
        if held is not None:
            # Keep the held ordinary item pending when a retry ran, the worker
            # is stopping or the retry could not be claimed yet; otherwise it
            # is executed right now.
            return resumed or self._stopped() or bool(self._waiting_due)
        return resumed

    def _execute(self, task, diagnostic_token):
        from services.bcut_asr_service import DeferredRetry
        task_id = task["id"]

        def report(stage, progress=None, **references):
            self.task_service.update_progress(task_id, stage, progress or {})
            if references:
                current = self.task_service.get(task_id)
                self.task_service.transition(task_id, "running", stage=stage, run_id=references.get("run_id", current.get("run_id")), note_id=references.get("note_id", current.get("note_id")))

        try:
            result = self.processor(task, report) or {}
        except DeferredRetry as deferred:
            # The waiting record (token included) was persisted as the task's
            # ``waiting_retry`` status in a single write by the pipeline while
            # the run lock was still held. The worker never writes it again:
            # it only wakes the scheduler so a due retry is scanned.
            waiting = dict(deferred.waiting or {})
            stage = waiting.get("stage") or task.get("stage") or "transcribing"
            log_processing_event("task_deferred", stage=stage,
                                 retry_count=waiting.get("retry_count"), retry_limit=waiting.get("retry_limit"),
                                 delay_seconds=waiting.get("delay_seconds"))
            if not getattr(deferred, "delivered", False):
                # Only a caller that did not hand over the record under the run
                # lock (no delivery hook) parks the task here, in one write.
                waiting["token"] = uuid.uuid4().hex
                self.task_service.defer_for_retry(task_id, waiting)
            self._wake_waiters()
            return
        progress = result.get("progress") or {"message": "处理完成", "detail": "", "percent": 100}
        self.task_service.transition(task_id, "completed", stage="completed", progress=progress,
                                     run_id=result.get("run_id"), note_id=result.get("note_id"))
        log_processing_event("task_completed")

    @staticmethod
    def _exc_info():
        import sys
        return sys.exc_info()

    def _fail(self, task_id, exc_type, exc, _traceback):
        current = self.task_service.get(task_id) or {}
        stage = current.get("stage") or "preparing"
        review = current.get("task_type") == "course_review"
        if isinstance(exc, ManifestValidationError):
            error = {"code": "MANIFEST_VALIDATION_ERROR", "message": "历史处理记录格式无效"}
        else:
            error = getattr(exc, "task_error", None) or {
                "code": "UNEXPECTED_ERROR", "message": "课程提纲处理出现异常" if review else "课堂处理出现异常",
                "detail": "请稍后重试",
            }
        exc.task_error = error
        log_processing_event("task_failed", stage=stage, error=exc)
        progress = current.get("progress", {}) if review else {}
        self.task_service.transition(task_id, "failed", stage=stage, progress={**progress, "message": "处理失败"}, error=error)

    def _retry_wait_seconds(self):
        """Bounded wait before re-checking whether a waiting due retry can be
        claimed (the remaining scan backoff, capped like an idle poll)."""
        wait = self.WAIT_POLL_CAP_SECONDS
        if self._backoff_until is not None:
            wait = max(0.0, min(wait, self._backoff_until - self._clock()))
        return wait

    def _scan_timeout(self, cap=None):
        """Seconds until the next deferred-task scan; always finite so an
        idle worker wakes up again even after a failed scan. Does not read
        storage: the deferred scan happens only after the wait, or in
        ``_resume_due`` once an ordinary item has been dequeued."""
        cap = self.WAIT_POLL_CAP_SECONDS if cap is None else cap
        now = self._clock()
        if self._backoff_until is not None and now < self._backoff_until:
            # Bounded backoff after a failed scan: wait at most the remaining
            # backoff (and never more than the cap) before scanning again.
            return max(0.0, min(cap, self._backoff_until - now))
        return cap

    def _scan_failed(self, error):
        self._scan_failures += 1
        delay = min(self.SCAN_BACKOFF_MAX_SECONDS,
                    self.SCAN_BACKOFF_INITIAL_SECONDS * (2 ** (self._scan_failures - 1)))
        self._backoff_until = self._clock() + delay
        logger.warning("Deferred retry scan failed (%s); backing off %.1fs", type(error).__name__, delay)
        log_processing_event("task_scan_failed", error=error)
