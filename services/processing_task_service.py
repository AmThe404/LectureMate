"""Persistent task records and a shared worker for Look course jobs."""

from __future__ import annotations

import queue
import logging
import hashlib
import json
import re
import uuid
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from threading import Event, RLock, Thread

from services.storage_service import atomic_write_json, read_json_list
from services.lecture_manifest_service import ManifestValidationError, processing_operation
from services.processing_diagnostics import bind_processing_task, log_processing_event, unbind_processing_task
from utils.config import PROCESSING_TASKS_FILE
from utils.time import now_text


TASK_STATUSES = {"queued", "running", "completed", "failed", "interrupted", "cancelled"}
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
    if latest.get("status") == "completed" and not (recover_note_sync or unstarted_regeneration):
        raise ValueError("课次已有完成的处理结果，请检查任务与笔记状态")
    if operation == "process" and active and not recover_note_sync:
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


def _update_look_cache(task, refresh_retries=2):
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
        terminal = task.get("status") not in {"queued", "running"}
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
                payload = lecture_result_payload_for_output(output, args[0], args[2], args[3], args[1], recover_note=False)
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
             "status": "processing" if task.get("status") in {"queued", "running"} else task.get("status"),
             "processing_status": "processing" if task.get("status") in {"queued", "running"} else task.get("status"),
             "message": (task.get("error") or {}).get("message", ""),
             "is_running": task.get("status") in {"queued", "running"}})
        if task.get("stage") in {"queued", "preparing"}:
            state["stage"] = task["stage"]
        if not cache.update_lecture_state(*args, state, revision=revision + 1) and refresh_retries:
            latest = (cache.get_lecture_states(*args[:3]).get("states") or {}).get(args[3], {})
            if int(latest.get("revision", 0)) > revision:
                # Rebuild against the new snapshot rather than dropping the
                # terminal state after a concurrent Note/cache update.
                _update_look_cache(task, refresh_retries=refresh_retries - 1)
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
    "running": {"completed", "failed", "interrupted", "cancelled"},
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
                if task.get("owner_user_id") == owner and task.get("source") == source and task.get("status") in {"queued", "running"}:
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
                _update_look_cache(task)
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
            _update_look_cache(stored)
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
                        and task.get("status") in {"queued", "running"}):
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
            _update_look_cache(task)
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
            _update_look_cache(task)
            return self._public(task)

    def enqueue_course_review(self, owner, source, lecture_ids, revision, course_name, *, validate, enqueue):
        from services.course_review_service import ReviewOutlineError, review_batches

        with self._lock:
            tasks = self._read()
            active = next((task for task in tasks if task.get("task_type") == "course_review"
                           and task.get("owner_user_id") == owner and task.get("source") == source
                           and task.get("status") in {"queued", "running"}), None)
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
            if status in {"completed", "failed", "interrupted", "cancelled"}:
                task["finished_at"] = task["updated_at"]
            self._write(tasks)
            _update_look_cache(task)
            return self._public(task)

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
               and item.get("source") == source and item.get("status") in {"queued", "running"} for item in tasks):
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
                        last_retry_accepted=False)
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
            _update_look_cache(task)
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
            self._write([item for item in tasks if item.get("id") != task_id])
            return self._public(task)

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
                    _update_look_cache(task)
            return recovered

    @staticmethod
    def _progress(progress):
        progress = progress or {}
        percent = progress.get("percent")
        if percent is not None and (not isinstance(percent, int) or isinstance(percent, bool) or not 0 <= percent <= 100):
            raise ValueError("任务进度无效")
        return {"percent": percent, "message": str(progress.get("message") or ""), "detail": str(progress.get("detail") or "")}


class ProcessingTaskWorker:
    """One daemon thread that isolates each task failure and keeps draining the queue."""

    def __init__(self, task_service, processor):
        self.task_service = task_service
        self.processor = processor
        self._queue = queue.Queue()
        self._stop = Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(target=self._run, name="lecture-processing-worker", daemon=True)
        self._thread.start()

    def enqueue(self, task_id):
        self._queue.put(str(task_id))

    def join_idle(self, timeout=None):
        completed = Event()
        Thread(target=lambda: (self._queue.join(), completed.set()), daemon=True).start()
        return completed.wait(timeout)

    def stop(self):
        self._stop.set()
        self._queue.put(None)
        if self._thread:
            self._thread.join(timeout=1)

    def _run(self):
        while not self._stop.is_set():
            task_id = self._queue.get()
            diagnostic_token = None
            try:
                if task_id is None:
                    return
                diagnostic_token = bind_processing_task(task_id)
                task = self.task_service.get(task_id)
                if not task or task.get("status") != "queued":
                    continue
                log_processing_event("task_start", operation=task.get("operation", "process"))
                progress = task["progress"] if task.get("task_type") == "course_review" else {}
                task = self.task_service.transition(task_id, "running", stage="preparing", progress={**progress, "message": "正在准备处理"})

                def report(stage, progress=None, **references):
                    self.task_service.update_progress(task_id, stage, progress or {})
                    if references:
                        current = self.task_service.get(task_id)
                        self.task_service.transition(task_id, "running", stage=stage, run_id=references.get("run_id", current.get("run_id")), note_id=references.get("note_id", current.get("note_id")))

                result = self.processor(task, report) or {}
                progress = result.get("progress") or {"message": "处理完成", "detail": "", "percent": 100}
                self.task_service.transition(task_id, "completed", stage="completed", progress=progress,
                                             run_id=result.get("run_id"), note_id=result.get("note_id"))
                log_processing_event("task_completed")
            except Exception as exc:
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
            finally:
                if diagnostic_token is not None:
                    unbind_processing_task(diagnostic_token)
                self._queue.task_done()
