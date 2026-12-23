import base64
import hashlib
import json
import logging
import re
import uuid
from pathlib import PurePosixPath
from urllib.parse import urlencode, urlsplit

from flask import Blueprint, Response, current_app, has_app_context, request, url_for

from services.audio_service import AudioProcessingError, AudioService, ReplayResourceExpiredError
from services.bcut_asr_service import BcutASRError, BcutTranscriptionService
from services.course_review_service import ReviewOutlineError, process_review_task, read_review_outline, validate_review_selection
from services.lecture_pipeline import LecturePipeline, read_notes_status
from services.lecture_analysis_service import AnalysisSchemaError, canonicalize_class_analysis
from services.lecture_manifest_service import ManifestValidationError, generation_dir, interrupt_attempt, read_manifest
from services.lecture_processing_admission import LectureAdmissionError
from services.lecture_processing_service import LectureAlreadyProcessingError, LectureProcessingService
from services.lecture_recovery_service import read_staging_recovery
from services.processing_task_runtime import enqueue_processing_task, get_processing_task_service
from services.processing_task_service import TaskRetryNotQueuedError
from services.note_service import (LookNoteIdentityConflictError, check_look_note_identity,
                                   create_or_update_look_note, find_note_by_source, load_note_transcript,
                                   load_note_slides, read_notes, read_published_look_notes, rollback_look_note_sync)
from services.replay_caption_service import transcript_webvtt
from services.slide_service import SlideServiceError, replay_slide_times
from services.auth_service import current_user_id, login_required_api, read_users
from services.look_service import (
    LookAuthError,
    LookError,
    LookProtocolError,
    LookReplayUnavailableError,
    LookRequestError,
    LookServiceConfig,
    LookTimeoutError,
    load_look_service_config,
    unsafe_url_char,
    visible_lectures,
)
from services.look_cache_service import get_look_cache_service
from services.look_follow_service import (
    follow_course as follow_look_course,
    list_follows as list_look_follows,
    unfollow_course as unfollow_look_course,
)
from services.look_group_snapshot_service import (
    GroupSnapshotExpired,
    get_look_group_snapshot_service,
)
from services.tongji_account_service import (
    AccountNotFoundError,
    AlreadyBoundError,
    BrowserUnavailableError,
    CredentialStoreUnavailableError,
    NoActiveAccountError,
    NoBoundAccountError,
    ReauthRequiredError,
    TongjiAccountError,
    get_tongji_account_service,
)
from utils.response import api_response
from utils.config import AUDIO_OUTPUT_FOLDER
from utils.config import DATA_FILE
from utils.config import LOOK_SEARCH_PROCESSING_ENABLED
from services.storage_service import read_json_list
from services.processing_diagnostics import ERROR_MESSAGES, log_processing_event, processing_error


look_bp = Blueprint("look", __name__, url_prefix="/api/look")
logger = logging.getLogger(__name__)
_RESOURCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_lecture_processing = LectureProcessingService()


def valid_resource_id(value, label):
    resource_id = str(value or "").strip()
    if not _RESOURCE_ID_PATTERN.fullmatch(resource_id):
        raise LookProtocolError(f"{label} 格式不正确")
    return resource_id


def look_error_response(error):
    if isinstance(error, LookAuthError):
        return api_response(False, str(error), {"code": "LOOK_AUTH_REQUIRED"}, 401)
    if isinstance(error, LookTimeoutError):
        # A stalled Look response is an upstream timeout, never the user's own
        # network, and it happens before any read result exists to retry.
        return api_response(False, "同济 Look 响应超时，这次没有读取到内容，请稍后重试。",
                            {"code": "LOOK_TIMEOUT"}, 504)
    if isinstance(error, LookReplayUnavailableError):
        return api_response(False, str(error), {"code": "LOOK_REPLAY_UNAVAILABLE"}, 409)
    if isinstance(error, LookProtocolError):
        return api_response(False, str(error), {"code": "LOOK_INVALID_DATA"}, 400)
    return api_response(False, "同济 Look 请求失败，请稍后重试", {"code": "LOOK_REQUEST_FAILED"}, 502)


def _path_segment(value):
    encoded = base64.urlsafe_b64encode(str(value).encode("utf-8")).decode("ascii").rstrip("=")
    return encoded or "empty"


def new_account_output_dir(user_id, account_id, course_id, lecture_id):
    return (
        AUDIO_OUTPUT_FOLDER / "users" / str(user_id) / "look" / "accounts" / _path_segment(account_id)
        / "courses" / _path_segment(course_id) / "lectures" / _path_segment(lecture_id)
    )


def cached_course_metadata(user_id, account_id, course_id):
    state = get_look_cache_service().get_courses_state(user_id, account_id)
    course = next((item for item in state.get("courses") or [] if str(item.get("id")) == str(course_id)), {})
    return {"course_name": str(course.get("name") or "")}


def _llm_result_status(output, attempt):
    run_id = str((attempt or {}).get("run_id") or "")
    if not run_id:
        return {"notes_status": "not_started", "notes_error": "", "analysis_status": "not_started", "analysis_error": ""}
    generation = output / "generations" / run_id
    stage = generation if generation.is_dir() else output / ".staging" / run_id
    notes = read_notes_status(stage)
    notes_status = notes["notes_status"]
    try:
        analysis = json.loads((stage / "lecture_analysis.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        analysis = {}
    if not isinstance(analysis, dict):
        analysis = {}
    class_analysis = analysis.get("class_analysis") if isinstance(analysis, dict) else None
    try:
        canonicalize_class_analysis(class_analysis)
        valid_class_analysis = True
    except AnalysisSchemaError:
        valid_class_analysis = False
    overview_status = analysis.get("overview_status")
    if "overview_status" in analysis and not isinstance(overview_status, str):
        overview_status = "not_started"
    elif overview_status not in {"success", "failed"}:
        overview_status = "success" if valid_class_analysis else "not_started"
    notifications_status = analysis.get("notifications_status")
    if "notifications_status" in analysis and not isinstance(notifications_status, str):
        notifications_status = "not_started"
    elif notifications_status not in {"success", "failed"}:
        notifications_status = "success" if isinstance(analysis.get("notifications"), list) else "not_started"
    analysis_state = analysis.get("status")
    if not isinstance(analysis_state, str):
        analysis_state = ""
    if (
        analysis_state == "success"
        and valid_class_analysis
        and isinstance(analysis.get("notifications"), list)
    ):
        analysis_status, analysis_error = "success", ""
    elif analysis_state in {"partial", "failed", "fallback"}:
        analysis_status, analysis_error = "failed", str(analysis.get("error") or "模型服务请求失败")
    else:
        analysis_status, analysis_error = "not_started", ""
    return {
        "notes_status": notes_status,
        "notes_error": notes["notes_error"],
        "analysis_status": analysis_status,
        "analysis_error": analysis_error,
        "overview_status": overview_status,
        "overview_error": str(analysis.get("overview_error") or "") if overview_status == "failed" else "",
        "notifications_status": notifications_status,
        "notifications_error": str(analysis.get("notifications_error") or "") if notifications_status == "failed" else "",
    }


def restorable_generation(output, identity, manifest):
    active = (manifest or {}).get("active_result") or {}
    if active.get("status") != "completed" or not active.get("run_id"):
        raise RuntimeError("没有可恢复的完整处理结果，请重新处理")
    generation = generation_dir(output, active["run_id"])
    try:
        LectureProcessingService._validate_artifacts(generation, identity, active.get("artifacts", {}))
    except UnicodeDecodeError as exc:
        raise RuntimeError("课堂处理产物不完整") from exc
    llm_status = _llm_result_status(output, active)
    if llm_status["notes_status"] != "success" or llm_status["analysis_status"] != "success":
        raise RuntimeError("已有 AI 处理结果不完整，请重新处理")
    return generation


def lecture_result_payload_for_output(output, user_id="", course_id="", lecture_id="", account_id="", recover_note=True, metadata=None, *, lease_owner=False, task_service=None):
    note = find_note_by_source(read_notes(), user_id, "look", course_id, lecture_id, account_id) if user_id and account_id and course_id and lecture_id else None
    note_status = "deleted" if note and note.get("note_state") == "deleted" else "active" if note else "not_created"
    note_fields = {
        "note_status": note_status, "note_id": note["id"] if note_status == "active" else "",
        "note_title": note.get("title", "") if note_status == "active" else "",
        "note_restore_available": False, "note_regenerate_available": False,
        "restore_reason": "没有可恢复的完整处理结果，请重新处理课程。" if note_status == "deleted" else "当前没有可恢复的已删除笔记。",
        "regenerate_reason": "当前没有可复用的转写结果，请先处理课程。",
        "has_processing_history": bool(note) or (output / "manifest.json").is_file()
        or (output / "generations").is_dir() or (output / ".staging").is_dir(),
        "has_completed_generation": False,
    }
    if user_id and course_id and lecture_id and account_id:
        identity = {
            "owner_user_id": str(user_id), "account_id": str(account_id),
            "course_id": str(course_id), "lecture_id": str(lecture_id),
        }
        try:
            manifest = read_manifest(output, identity)
        except ManifestValidationError:
            note_fields["restore_reason"] = "历史处理状态无效，无法验证旧结果；请重新处理课程。"
            note_fields["regenerate_reason"] = "历史处理状态无效，无法验证可复用转写；请重新处理课程。"
            return {"status": "failed", "processing_status": "failed", **note_fields, "stage": "", "is_running": False, "retryable": True,
                    "resume_available": False, "latest_attempt": {"status": "failed"}, "active_result": None,
                    "active_result_available": False, "stale": False, "can_resume": True,
                    "can_force": True, "message": "处理状态无法读取，请重新处理"}
        if manifest is None:
            return {"status": "not_started", "processing_status": "not_started", **note_fields, "stage": "", "is_running": False, "retryable": True,
                    "resume_available": False, "latest_attempt": None, "active_result": None,
                    "active_result_available": False, "stale": False, "can_resume": True, "can_force": True,
                    "artifacts": {}, **_llm_result_status(output, None)}
        latest = manifest.get("latest_attempt") or {}
        active = manifest.get("active_result")
        active_available = bool(active and active.get("run_id"))
        note_fields["has_completed_generation"] = active_available and generation_dir(output, active["run_id"]).is_dir()
        if not note and active_available:
            note_fields["note_status"] = "missing"
        if active:
            active = {**active, "note_status": note_fields["note_status"], "note_id": note_fields["note_id"]}
        locked = not lease_owner and _lecture_processing.is_processing(identity)
        # A deferred (waiting_retry) task released its lease while waiting for
        # the Bcut result query, and a task that was claimed by the worker and
        # then interrupted by a process exit keeps its waiting record: both own
        # the lecture even without the physical run lease. The first deferral is
        # persisted as the waiting_retry status (record with token) while the
        # run lock is still held, so no window exists with a released lock and
        # a task that does not show as waiting.
        task_owner = False
        if not locked:
            try:
                source = {"account_id": str(account_id), "course_id": str(course_id), "lecture_id": str(lecture_id)}
                service = task_service if task_service is not None else get_processing_task_service()
                owned = service.list_owned(user_id)
            except (OSError, TypeError, ValueError):
                # The task list could not be read: ownership is unknown. Never
                # write the attempt as interrupted on a failed read; only a
                # confirmed active task keeps the lecture as running.
                task_owner = None
                locked = False
            else:
                # ``any()`` is False when the table was read and no task owns
                # the lecture; it must stay a bool so a successful empty read
                # is not confused with the ``None`` used for a failed read.
                task_owner = bool(any(
                    task.get("source") == source
                    and (task.get("status") in {"queued", "running", "waiting_retry"}
                         or (task.get("status") == "interrupted" and isinstance(task.get("waiting_retry"), dict)))
                    for task in owned
                ))
                locked = task_owner
        # ``task_owner is False`` only when the task list was read and no task
        # owns the lecture; ``None`` (read failed) must never be treated as
        # "nobody owns it".
        interrupted = latest.get("status") == "processing" and not locked and task_owner is False
        if interrupted:
            latest = interrupt_attempt(output, identity) or {}
            manifest = read_manifest(output, identity) or manifest
        status = "processing" if locked else latest.get("status", "not_started")
        if locked:
            note_fields["restore_reason"] = note_fields["regenerate_reason"] = "当前已有课堂处理任务正在运行，请等待完成后再操作。"
        if active_available and not locked:
            try:
                restorable_generation(output, identity, manifest)
            except (RuntimeError, ManifestValidationError) as exc:
                note_fields["restore_reason"] = str(exc)
            except OSError:
                note_fields["restore_reason"] = "课堂处理产物无法读取，请重新处理课程。"
            else:
                note_fields["note_restore_available"] = note_fields["note_status"] in {"deleted", "missing"}
                if note_fields["note_restore_available"]:
                    note_fields["restore_reason"] = ""
            try:
                LectureProcessingService._regeneration_inputs(generation_dir(output, active["run_id"]), identity, active.get("artifacts", {}))
            except (RuntimeError, ManifestValidationError, OSError):
                note_fields["regenerate_reason"] = "已有转写或课件产物不完整，无法重新生成笔记。"
            else:
                if note_fields["note_status"] == "missing":
                    note_fields["regenerate_reason"] = (
                        "笔记记录缺失，请先恢复笔记。"
                        if note_fields["note_restore_available"] else note_fields["restore_reason"]
                    )
                else:
                    note_fields["note_regenerate_available"] = True
                    note_fields["regenerate_reason"] = ""
        checkpoint_root = output / "generations" / str(latest.get("run_id") or "")
        if not checkpoint_root.is_dir():
            checkpoint_root = output / ".staging" / str(latest.get("run_id") or "")
        resume_available = bool(LectureProcessingService._verified_transcript_checkpoint(
            checkpoint_root, identity, latest.get("artifacts", {}),
        ))
        retryable = not locked and status in {"partial", "failed", "interrupted"}
        payload = {
            "status": status, "processing_status": status, **note_fields,
            "stage": latest.get("stage", ""), "is_running": locked, "retryable": retryable,
            "resume_available": resume_available, "latest_attempt": latest or None,
            "active_result": active, "active_result_available": active_available,
            "stale": False, "can_resume": retryable,
            "can_force": active_available, "artifacts": (active or {}).get("artifacts", {}),
        }
        payload.update(_llm_result_status(output, latest))
        if status in {"failed", "partial", "interrupted"}:
            payload["message"] = (latest.get("error") or {}).get("message") or "课堂处理未完成，请重试原任务或重新发起处理"
            if active_available:
                payload["message"] += "；之前的结果仍可使用"
        if active_available:
            generation = output / "generations" / active["run_id"]
            relative = generation.relative_to(AUDIO_OUTPUT_FOLDER).as_posix()
            for key, response_key, filename in (
                ("transcript_txt", "transcript_url", "transcript.txt"),
                ("transcript_srt", "srt_url", "transcript.srt"),
                ("transcript_json", "transcript_json_url", "transcript.json"),
                ("timeline", "timeline_url", "timeline.txt"),
                ("notes", "notes_url", "notes.md"),
                ("analysis", "analysis_url", "lecture_analysis.json"),
            ):
                if (generation / filename).is_file():
                    payload[response_key] = f"/outputs/{relative}/{filename}"
            if (generation / "slides" / "index.json").is_file():
                payload["slides_index_url"] = f"/outputs/{relative}/slides/index.json"
        return payload
        checkpoint_root = output / "generations" / str(latest.get("run_id") or "")
        if not checkpoint_root.is_dir():
            checkpoint_root = output / ".staging" / str(latest.get("run_id") or "")
        resume_available = bool(LectureProcessingService._verified_transcript_checkpoint(
            checkpoint_root, identity, latest.get("artifacts", {}),
        ))
        retryable = not locked and status in {"partial", "failed", "interrupted"}
        payload = {
            "status": status, "processing_status": status, **note_fields,
            "stage": latest.get("stage", ""), "is_running": locked, "retryable": retryable,
            "resume_available": resume_available, "latest_attempt": latest or None,
            "active_result": active, "active_result_available": active_available,
            "stale": False, "can_resume": retryable,
            "can_force": active_available, "artifacts": (active or {}).get("artifacts", {}),
        }
        payload.update(_llm_result_status(output, latest))
        if status in {"failed", "partial", "interrupted"}:
            payload["message"] = (latest.get("error") or {}).get("message") or "课堂处理未完成，请重试原任务或重新发起处理"
            if active_available:
                payload["message"] += "；之前的结果仍可使用"
        if active_available:
            generation = output / "generations" / active["run_id"]
            relative = generation.relative_to(AUDIO_OUTPUT_FOLDER).as_posix()
            for key, response_key, filename in (
                ("transcript_txt", "transcript_url", "transcript.txt"),
                ("transcript_srt", "srt_url", "transcript.srt"),
                ("transcript_json", "transcript_json_url", "transcript.json"),
                ("timeline", "timeline_url", "timeline.txt"),
                ("notes", "notes_url", "notes.md"),
                ("analysis", "analysis_url", "lecture_analysis.json"),
            ):
                if (generation / filename).is_file():
                    payload[response_key] = f"/outputs/{relative}/{filename}"
            if (generation / "slides" / "index.json").is_file():
                payload["slides_index_url"] = f"/outputs/{relative}/slides/index.json"
        return payload
    return {"status": "not_started", "processing_status": "not_started", **note_fields, "stage": "", "is_running": False, "retryable": True,
            "resume_available": False, "latest_attempt": None, "active_result": None,
            "active_result_available": False, "stale": False, "can_resume": True, "can_force": False,
            "artifacts": {}, **_llm_result_status(output, None)}


def course_result_payloads(user_id, account_id, course_id):
    metadata = cached_course_metadata(user_id, account_id, course_id)
    cache_service = get_look_cache_service()
    cached_states = cache_service.get_lecture_states(user_id, account_id, course_id).get("states") or {}
    cached_lectures = cache_service.get_lectures_state(user_id, account_id, course_id).get("lectures") or []
    cached_lecture_ids = {str(item.get("id")) for item in cached_lectures if isinstance(item, dict) and item.get("id")}
    root = AUDIO_OUTPUT_FOLDER / "users" / str(user_id) / "look" / "accounts" / _path_segment(account_id) / "courses" / _path_segment(course_id) / "lectures"
    results = {}
    for lecture_id, cached in cached_states.items():
        if str(lecture_id) not in cached_lecture_ids:
            continue
        if isinstance(cached, dict) and cached.get("lecture_id") == str(lecture_id):
            results[str(lecture_id)] = {key: value for key, value in cached.items() if key not in {"lecture_id", "course_id", "account_id", "revision", "updated_at"}}
    if root.is_dir():
        for output in root.iterdir():
            if output.is_dir():
                # The directory key is reversible only for valid UTF-8 IDs, which are
                # still validated before a route can use them.
                try:
                    lecture_id = base64.urlsafe_b64decode(output.name + "=" * (-len(output.name) % 4)).decode("utf-8")
                except (ValueError, UnicodeDecodeError):
                    continue
                if _RESOURCE_ID_PATTERN.fullmatch(lecture_id):
                    if lecture_id not in results:
                        payload = lecture_result_payload_for_output(output, user_id, course_id, lecture_id, account_id, metadata=metadata)
                        cache_service.update_lecture_state(user_id, account_id, course_id, lecture_id, payload)
                        results[lecture_id] = payload
    # Notes can preserve a tombstone after its generation directory is removed, but
    # only consider notes under the current nested output layout.
    if not root.parent.is_dir():
        return results
    for note in read_notes():
        source = note.get("source") or {}
        if (note.get("user_id") != str(user_id) or note.get("source_type") != "look" or not isinstance(source, dict)
                or source.get("account_id") != str(account_id) or source.get("course_id") != str(course_id)):
            continue
        lecture_id = str(source.get("lecture_id") or "")
        if lecture_id not in results and _RESOURCE_ID_PATTERN.fullmatch(lecture_id):
            output = new_account_output_dir(user_id, account_id, course_id, lecture_id)
            if lecture_id not in results:
                payload = lecture_result_payload_for_output(output, user_id, course_id, lecture_id, account_id, metadata=metadata)
                cache_service.update_lecture_state(user_id, account_id, course_id, lecture_id, payload)
                results[lecture_id] = payload
    return results


def _lecture_cache_state(payload):
    fields = (
        "status", "processing_status", "note_status", "note_id", "note_title", "note_restore_available",
        "note_regenerate_available", "restore_reason", "regenerate_reason", "has_processing_history",
        "has_completed_generation", "stage", "is_running", "retryable", "resume_available",
        "active_result_available", "stale", "can_resume", "can_force", "notes_status", "notes_error",
        "analysis_status", "analysis_error", "overview_status", "overview_error", "notifications_status",
        "notifications_error", "message",
    )
    state = {key: payload[key] for key in fields if key in payload}
    state["message"] = payload.get("message", "")
    active = payload.get("active_result") or {}
    if isinstance(active, dict) and active.get("run_id"):
        state["active_generation_id"] = str(active["run_id"])
    return state


def cache_lecture_result(user_id, account_id, course_id, lecture_id, payload):
    if not isinstance(payload, dict):
        return False
    state = _lecture_cache_state(payload)
    try:
        get_look_cache_service().update_lecture_state(
            user_id, account_id, course_id, lecture_id, state,
            expected_run_id=(payload.get("latest_attempt") or {}).get("run_id"),
        )
    except (OSError, TypeError, ValueError):
        # The business mutation already succeeded; the next cache miss can rebuild this projection.
        try:
            get_look_cache_service().invalidate_lecture_state(
                user_id, account_id, course_id, lecture_id,
                expected_run_id=(payload.get("latest_attempt") or {}).get("run_id"),
            )
        except (OSError, TypeError, ValueError):
            pass
        return False
    return True


def account_error_response(error):
    if isinstance(error, NoBoundAccountError):
        return api_response(False, error.message, {"code": error.code}, 409)
    if isinstance(error, NoActiveAccountError):
        return api_response(False, error.message, {"code": error.code}, 409)
    if isinstance(error, AccountNotFoundError):
        return api_response(False, error.message, {"code": error.code}, 404)
    if isinstance(error, AlreadyBoundError):
        return api_response(False, error.message, {"code": error.code}, 409)
    if isinstance(error, (BrowserUnavailableError, CredentialStoreUnavailableError)):
        return api_response(False, error.message, {"code": error.code}, 503)
    if isinstance(error, ReauthRequiredError):
        return api_response(False, error.message, {"code": error.code}, 401)
    if error.code == "permission_denied":
        return api_response(False, error.message, {"code": error.code}, 403)
    return api_response(False, error.message, {"code": error.code}, 400)


def current_account_id():
    return get_tongji_account_service().get_active_account(current_user_id())["id"]


def cached_or_remote_courses(user_id, account_id, *, force=False, manager=None):
    cache_service = get_look_cache_service()
    cached = cache_service.get_courses_state(user_id, account_id)
    if cached["courses"] is not None and not force:
        return cached
    courses = (manager or get_tongji_account_service()).get_courses(user_id, account_id)
    try:
        updated_at = cache_service.save_courses(user_id, account_id, courses)
    except OSError:
        updated_at = None
    return {
        "courses": courses,
        "cache": {"hit": False, "stale": False, "fetched_at": updated_at, "updated_at": updated_at},
    }


def courses_with_semesters(state, requested=""):
    courses = state.get("courses") or []
    terms = {}
    current = ""
    for course in courses:
        semester = course.get("semester") if isinstance(course, dict) else None
        semester_id = str((semester or {}).get("id") or "")
        label = str((semester or {}).get("label") or "")
        if not semester_id:
            semester_id, label = "__unknown__", "未识别学期"
        terms.setdefault(semester_id, {"id": semester_id, "label": label, "current": False})
        if semester and semester.get("current"):
            terms[semester_id]["current"] = True
            current = semester_id
    def term_sort_key(item):
        numbers = [int(value) for value in re.findall(r"\d+", item["label"] or item["id"])]
        return tuple(numbers + [0, 0])[:3]
    platform_current = bool(current)
    if not current and terms:
        current = max(terms.values(), key=term_sort_key)["id"]
        terms[current]["current"] = True
    options = sorted(terms.values(), key=term_sort_key, reverse=True)
    selected = str(requested or state.get("semester_selection") or current or "")
    known_ids = {item["id"] for item in options}
    if selected not in known_ids and selected != "":
        selected = current or ""
    visible = courses if not selected else [
        item for item in courses
        if str(((item.get("semester") or {}).get("id")) or "__unknown__") == selected
    ]
    return {
        "courses": visible,
        "semesters": options,
        "selected_semester": selected,
        "current_semester": current,
        "semester_detection": "platform" if platform_current else "fallback",
        "semester_notice": "Look 未返回当前学期标识，已按课程学期标签选择最新学期；未识别课程仍可从下拉入口访问。" if current and not platform_current else "",
        "cache": state.get("cache", {}),
    }


def cached_or_remote_lectures(user_id, account_id, course_id, *, force=False, manager=None):
    cache_service = get_look_cache_service()
    cached = cache_service.get_lectures_state(user_id, account_id, course_id)
    if cached["lectures"] is not None and not force:
        return {**cached, "lectures": visible_lectures(cached["lectures"])}
    lectures = (manager or get_tongji_account_service()).call(
        user_id, account_id, lambda service: service.get_lectures(course_id),
    )
    try:
        updated_at = cache_service.save_lectures(user_id, account_id, course_id, lectures)
    except OSError:
        updated_at = None
    return {
        "lectures": visible_lectures(lectures),
        "cache": {"hit": False, "stale": False, "fetched_at": updated_at, "updated_at": updated_at},
    }


def account_output_dir(user_id, account_id, course_id, lecture_id):
    return new_account_output_dir(user_id, account_id, course_id, lecture_id)


def course_lectures_payload(user_id, account_id, course_id, *, force=False):
    """Read one teaching class's lectures for the shared course page.

    Enrolled classes keep the account-scoped course and lecture cache. A class
    that is only reachable through Look's catalog (选课外) is read with the
    search detail endpoint and reported as ``source: search``. Search access
    supports replay and review of notes that already belong to this account;
    replay still has its own gate and new processing has a separate one.
    """
    manager = get_tongji_account_service()
    state = cached_or_remote_courses(user_id, account_id, force=force)
    courses = state.get("courses")
    if not isinstance(courses, list):
        # The course list is unreadable, so the page cannot claim the class is
        # enrolled. Keep the lecture rows readable but mark the source
        # unverified; the page hides review and processing for this state.
        data = cached_or_remote_lectures(user_id, account_id, course_id, force=force)
        return {**data, "course": {}, "source": "unverified", "account_id": account_id}
    course = next(
        (item for item in courses if str(item.get("id")) == str(course_id)),
        None,
    )
    if course is not None:
        data = cached_or_remote_lectures(user_id, account_id, course_id, force=force)
        return {**data, "course": course, "source": "enrolled", "account_id": account_id}
    detail = manager.call(
        user_id, account_id, lambda service: service.get_search_course(course_id),
    )
    if not isinstance(detail, dict) or not isinstance(detail.get("course"), dict) \
            or not isinstance(detail.get("lectures"), list):
        # A malformed search read must not turn into a fake enrolled class.
        raise LookProtocolError("无法确认该教学班的来源")
    cache_service = get_look_cache_service()
    try:
        updated_at = cache_service.save_lectures(user_id, account_id, course_id, detail["lectures"])
    except OSError:
        updated_at = None
    return {
        "lectures": visible_lectures(detail["lectures"]),
        "course": detail["course"],
        "source": "search",
        "cache": {"hit": False, "stale": False, "fetched_at": updated_at, "updated_at": updated_at},
        "account_id": account_id,
    }


def _read_search_course(manager, user_id, account_id, course_id):
    """Read a teaching class that is visible only through Look's catalog."""
    detail = manager.call(
        user_id, account_id, lambda service: service.get_search_course(course_id),
    )
    if not isinstance(detail, dict) or not isinstance(detail.get("course"), dict) \
            or not isinstance(detail.get("lectures"), list):
        raise LectureAdmissionError("当前账号无权访问该课程", 'LECTURE_ACCESS_DENIED', 403)
    return detail["course"], visible_lectures(detail["lectures"])


def resolve_look_course_access(manager, user_id, account_id, course_id):
    """Return ``(course, lectures, source)`` for an owned Look account.

    An enrolled class is read from the account's live course list. A teaching
    class that is only visible through Look's catalog is read with the search
    detail endpoint, which uses the same Look session but no membership list.
    Search access may read notes and build an outline for that account, while
    replay and new processing keep their separate gates.
    """
    user_id = str(user_id)
    account_id = valid_resource_id(account_id, "账号 ID")
    course_id = valid_resource_id(course_id, "课程 ID")
    manager.get_owned_account(user_id, account_id)
    courses = manager.get_courses(user_id, account_id)
    if not isinstance(courses, list):
        courses = []
    course = next((item for item in courses if str(item.get("id")) == course_id), None)
    if course is not None:
        lectures = manager.call(user_id, account_id, lambda service: service.get_lectures(course_id))
        return course, list(lectures), "enrolled"
    course, lectures = _read_search_course(manager, user_id, account_id, course_id)
    return course, lectures, "search"


def require_search_processing_enabled(user_id, account_id, course_id, manager=None):
    """Refuse off-enrollment processing until that permission is confirmed.

    Watching a replay and running the processing pipeline are separate
    permissions. The replay gate does not prove that Look allows downloading the
    media or generating derived artifacts, so this check defaults closed. When
    the course list cannot be read, refuse instead of guessing that the class is
    enrolled. Enrolled classes keep working regardless of the search gates.
    """
    if has_app_context():
        enabled = current_app.config.get("LOOK_SEARCH_PROCESSING_ENABLED", LOOK_SEARCH_PROCESSING_ENABLED)
    else:
        # Retry admission and the background worker may run outside a request
        # context; the environment switch is still authoritative.
        enabled = LOOK_SEARCH_PROCESSING_ENABLED
    if enabled:
        return
    manager = manager or get_tongji_account_service()
    try:
        manager.get_owned_account(user_id, account_id)
        courses = manager.get_courses(user_id, account_id)
    except (TongjiAccountError, LookError) as exc:
        raise LectureAdmissionError(
            "无法确认课外处理权限，请稍后重试", "LOOK_SEARCH_PROCESSING_UNAVAILABLE", 503,
        ) from exc
    if not isinstance(courses, list):
        raise LectureAdmissionError(
            "无法确认课外处理权限，请稍后重试", "LOOK_SEARCH_PROCESSING_UNAVAILABLE", 503,
        )
    if any(str(item.get("id")) == str(course_id) for item in courses):
        return
    raise LectureAdmissionError(
        "课外课堂处理尚未开放：需先确认 Look 的课次授权", "LOOK_SEARCH_PROCESSING_DISABLED", 409,
    )


def look_note_metadata(manager, user_id, account_id, course_id, lecture_id):
    """Resolve display-only metadata without using it for Note identity."""
    try:
        course, lectures, _source = resolve_look_course_access(manager, user_id, account_id, course_id)
    except (LookError, TongjiAccountError, LectureAdmissionError):
        return {}
    lecture = next((item for item in lectures if str(item.get("id")) == str(lecture_id)), {})
    return {
        "course_name": str(course.get("name") or ""),
        "lecture_name": str(lecture.get("title") or ""),
        "lecture_sequence_label": str(lecture.get("sequence_label") or ""),
        "lecture_date": str(lecture.get("date") or ""),
        "lecture_date_source": str(lecture.get("date_source") or ""),
    }


def cached_look_note_metadata(manager, user_id, account_id, course_id, lecture_id):
    """Read fresh, owner-scoped lecture metadata without requiring a Look login."""
    try:
        manager.get_owned_account(user_id, account_id)
        cache = get_look_cache_service()
        courses = cache.get_courses_state(user_id, account_id)
        lectures = cache.get_lectures_state(user_id, account_id, course_id)
    except TongjiAccountError:
        return {}
    course = next((item for item in courses.get("courses") or []
                   if str(item.get("id")) == str(course_id)), None)
    lecture = next((item for item in lectures.get("lectures") or []
                    if str(item.get("id")) == str(lecture_id)), None)
    if (not course or not lecture or courses.get("cache", {}).get("stale") or
            lectures.get("cache", {}).get("stale")):
        return {}
    return {
        "course_name": str(course.get("name") or ""),
        "lecture_name": str(lecture.get("title") or ""),
        "lecture_sequence_label": str(lecture.get("sequence_label") or ""),
        "lecture_date": str(lecture.get("date") or ""),
        "lecture_date_source": str(lecture.get("date_source") or ""),
    }


def account_processing_failure_response(error, status_code, code, output, user_id="", course_id="", lecture_id="", account_id=""):
    payload = lecture_result_payload_for_output(output, user_id, course_id, lecture_id, account_id)
    payload["code"] = code
    payload["processing_failed"] = True
    return api_response(False, str(error), payload, status_code)


def _generation_artifacts(output):
    names = {
        "transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json",
        "timeline": "timeline.txt", "notes": "notes.md", "analysis": "lecture_analysis.json", "slides_index": "slides/index.json",
    }
    return {
        key: {"path": filename, "bytes": (output / filename).stat().st_size}
        for key, filename in names.items() if (output / filename).is_file()
    }


def process_manifest_lecture(manager, user_id, account_id, course_id, lecture_id, *, operation="process", retry_run_id=None, on_stage_change=None, on_metadata=None, username="", restore_deleted_token_override=None, on_deferred_retry=None, max_wait_seconds=None, poll_budget=None, on_poll_state=None, waiting_state=None, allow_waiting_resume=None, verify_task_claim=None, task_retry=False):
    output = account_output_dir(user_id, account_id, course_id, lecture_id)
    identity = {"owner_user_id": str(user_id), "account_id": str(account_id), "course_id": str(course_id), "lecture_id": str(lecture_id)}
    original_note = find_note_by_source(read_notes(), user_id, "look", course_id, lecture_id, account_id)
    current_manifest = read_manifest(output, identity) or {}
    active_note_id = (current_manifest.get("active_result") or {}).get("note_id")
    if active_note_id:
        check_look_note_identity(user_id, account_id, course_id, lecture_id, active_note_id)
    restore_deleted_token = (((original_note or {}).get("deletion_token") or "") if operation in {"regenerate", "reprocess"} else "") if restore_deleted_token_override is None else restore_deleted_token_override
    # Regeneration reuses local artifacts; prefer fresh owner-scoped cache data
    # so stale sequence labels do not get copied back into Note lecture_date.
    if operation == "regenerate":
        metadata = cached_look_note_metadata(manager, user_id, account_id, course_id, lecture_id)
        metadata = metadata or (original_note or {}).get("source", {})
    else:
        metadata = look_note_metadata(manager, user_id, account_id, course_id, lecture_id)
    metadata = {key: metadata[key] for key in ("course_name", "lecture_name", "lecture_sequence_label", "lecture_date", "lecture_date_source") if key in metadata}
    if on_metadata:
        on_metadata(metadata)
    def run_pipeline(stage, checkpoint, report_stage, on_deferred_retry=None, max_wait_seconds=None,
                     poll_budget=None, on_poll_state=None, waiting_state=None):
        def run(service):
            pipeline = LecturePipeline(BcutTranscriptionService())

            def replay_provider():
                return manager.call(user_id, account_id, lambda current: current.get_replay_resource(course_id, lecture_id))

            return pipeline.process(
                service, course_id, lecture_id, stage, metadata=identity, resume_transcript=checkpoint,
                stage_reporter=report_stage, operation=operation, replay_provider=replay_provider,
                recovery_callback=getattr(report_stage, "record_recovery", None),
                on_deferred_retry=on_deferred_retry, max_wait_seconds=max_wait_seconds,
                poll_budget=poll_budget, on_poll_state=on_poll_state, waiting_state=waiting_state,
            )
        return run(None) if operation == "regenerate" else manager.call(user_id, account_id, run)

    def sync_note(generation, note_id):
        token = ((read_manifest(output, identity) or {}).get("latest_attempt") or {}).get("restore_deleted_token") or ""
        return create_or_update_look_note(
            user_id, course_id, lecture_id, generation, account_id=account_id, username=username,
            restore_deleted=bool(token), expected_deleted_token=token,
            note_id=note_id, **metadata,
        )

    def find_note(note_id):
        note = find_note_by_source(read_notes(), user_id, "look", course_id, lecture_id, account_id)
        return note

    def rollback_note(note_id, previous_note, expected_note):
        return rollback_look_note_sync(user_id, note_id, previous_note, expected_note)

    manifest, started = _lecture_processing.process(
        output, identity, pipeline=run_pipeline, sync_note=sync_note, find_note=find_note, artifact_builder=_generation_artifacts,
        on_stage_change=on_stage_change, operation=operation, retry_run_id=retry_run_id,
        restore_deleted_token=restore_deleted_token, rollback_note=rollback_note,
        before_publish=(lambda: current_look_lecture_access(manager, user_id, account_id, course_id, lecture_id)) if operation == "regenerate" else None,
        on_deferred_retry=on_deferred_retry, max_wait_seconds=max_wait_seconds,
        poll_budget=poll_budget, on_poll_state=on_poll_state, waiting_state=waiting_state,
        allow_waiting_resume=allow_waiting_resume, verify_task_claim=verify_task_claim, task_retry=task_retry,
    )
    payload = lecture_result_payload_for_output(output, user_id, course_id, lecture_id, account_id, recover_note=False, metadata=metadata)
    return payload, started


_TASK_STAGE_DETAILS = {
    "replay": ("downloading", "正在获取课程回放"),
    "audio": ("extracting_audio", "正在提取音频"),
    "asr": ("transcribing", "正在进行语音转写"),
    "slides": ("generating_slides", "正在生成课件索引"),
    "timeline": ("generating_timeline", "正在生成课堂时间线"),
    "notes": ("generating_notes", "正在生成课堂笔记"),
    "analysis": ("analyzing", "正在分析课堂内容"),
    "note_sync": ("saving", "正在保存课堂笔记"),
}


class ProcessingTaskExecutionError(RuntimeError):
    def __init__(self, code, message, detail=""):
        super().__init__(message)
        self.task_error = {"code": code, "message": message, "detail": detail}


_ASR_RESTRICTED_WAIT_DETAIL = "进度已保存，无需重新上传音频"


def _defer_access_restricted(task, exc, *, record_recovery=None, run_id=None):
    """Decide whether an HTTP 412 on the existing Bcut task waits or fails.

    Only a Look task that already persisted a remote task id can wait. Manual
    verification stops immediately; the 10/20/30 second retry budget, the
    next allowed time and the remote task binding live on the task record so
    they survive requeues, restarts and normal responses. Returns the waiting
    record (the worker parks the task) or ``None`` (the 412 fails as-is).
    """
    from services.bcut_asr_service import poll_budget_snapshot
    import time as _time
    from utils.config import (BCUT_ASR_ACCESS_RESTRICTED_RETRY_DELAYS_SECONDS, BCUT_ASR_MAX_WAIT_SECONDS,
                              BCUT_ASR_POLL_LIMIT)

    remote_task_id = str(getattr(exc, "remote_task_id", "") or "")
    if not remote_task_id:
        return None
    code = "ASR_ACCESS_RESTRICTED"
    if getattr(exc, "manual_verification_required", False):
        # Manual verification stops automatic retry. The dedicated code and
        # prompt must survive the whole chain (processing_error reads
        # ``exc.code`` first), so both are set on the exception.
        exc.code = "ASR_ACCESS_RESTRICTED_VERIFICATION"
        exc.task_error = {"code": "ASR_ACCESS_RESTRICTED_VERIFICATION",
                          "message": ERROR_MESSAGES["ASR_ACCESS_RESTRICTED_VERIFICATION"]}
        return None
    task_id = task.get("id")
    current = get_processing_task_service().get(task_id) or task
    if current.get("status") != "running":
        return None
    source = current.get("source") or {}
    output = account_output_dir(current.get("owner_user_id"), source.get("account_id"),
                                source.get("course_id"), source.get("lecture_id"))
    identity = {"owner_user_id": str(current.get("owner_user_id")), "account_id": str(source.get("account_id")),
                "course_id": str(source.get("course_id")), "lecture_id": str(source.get("lecture_id"))}
    manifest = read_manifest(output, identity) or {}
    latest = manifest.get("latest_attempt") or {}
    active = manifest.get("active_result") or {}
    bound_run_id = current.get("run_id") or run_id or latest.get("run_id") or ""
    if not bound_run_id or latest.get("run_id") != bound_run_id:
        # The run changed (or was never created): the remote task cannot be
        # confirmed for this attempt, so fail instead of guessing.
        return None
    if (active.get("run_id") or "") == bound_run_id and latest.get("status") == "completed":
        return None
    manifest_recovery = latest.get("recovery") or {}
    manifest_remote = str(((manifest_recovery.get("remote_task") or {}).get("task_id")) or "")
    if manifest_remote and manifest_remote != remote_task_id:
        return None
    # The private recovery record lives in the run's staging directory, not in
    # the lecture root. The same standard reader as the deferred resume checks
    # identity, run id and submission state; a missing, damaged or conflicting
    # record refuses automatic recovery instead of falling back to a new upload.
    private_recovery, private_state = read_staging_recovery(output, identity, bound_run_id)
    if private_state == "missing":
        return None
    if private_state != "ok":
        # A damaged private record cannot confirm the remote task: fail
        # closed instead of falling back to a new upload.
        return None
    private_remote = str(((private_recovery.get("remote_task") or {}).get("task_id")) or "")
    if private_remote != remote_task_id:
        return None

    now = _time.time()
    previous = current.get("waiting_retry") if isinstance(current.get("waiting_retry"), dict) else {}
    same_binding = (
        previous.get("remote_task_id") == remote_task_id
        and previous.get("run_id") == bound_run_id
        and previous.get("task_id") == current.get("id")
    )
    delays = tuple(float(value) for value in BCUT_ASR_ACCESS_RESTRICTED_RETRY_DELAYS_SECONDS)
    retry_count = int(previous.get("retry_count") or 0) if same_binding else 0
    first_restricted_at = previous.get("first_restricted_at") if same_binding else now
    if not isinstance(first_restricted_at, (int, float)):
        first_restricted_at = now
    poll_started_at = previous.get("poll_started_at") if same_binding else None
    if not isinstance(poll_started_at, (int, float)) or isinstance(poll_started_at, bool):
        poll_started_at = None
    # The result-polling budget (original absolute deadline, original polling
    # start and queries already spent) is owned by the task: it survives
    # deferral, re-queue, transient network errors and ordinary pending
    # responses. The latest value reported by the poller travels on the
    # exception; older records are the fallback.
    reported = getattr(exc, "poll_budget", None)
    reported_budget = poll_budget_snapshot(state=reported) if isinstance(reported, dict) and reported else {}
    reported_deadline = reported_budget.get("deadline_at")
    reported_started = reported_budget.get("poll_started_at")
    previous_deadline = previous.get("deadline_at") if same_binding else None
    deadlines = [float(value) for value in (reported_deadline, previous_deadline)
                 if isinstance(value, (int, float)) and not isinstance(value, bool)]
    started_candidates = [float(value) for value in (poll_started_at, reported_started)
                          if isinstance(value, (int, float)) and not isinstance(value, bool)]
    if deadlines:
        # Never later than the original deadline: a recovery cannot regain a
        # fresh polling budget.
        deadline = min(deadlines)
        if started_candidates:
            poll_started_at = min(started_candidates)
        else:
            poll_started_at = deadline - float(BCUT_ASR_MAX_WAIT_SECONDS or 0)
    else:
        # No poll budget recorded yet (first restriction before any poll state
        # was persisted): the budget starts now with the configured total wait.
        poll_started_at = min(started_candidates) if started_candidates else now
        deadline = now + float(BCUT_ASR_MAX_WAIT_SECONDS or 0)
    reported_attempts = int(reported_budget.get("poll_attempts") or 0)
    previous_attempts = int(previous.get("poll_attempts") or 0) if same_binding else 0
    poll_attempts = max(reported_attempts, previous_attempts)
    reported_limit = reported.get("poll_limit") if isinstance(reported, dict) else None
    previous_limit = previous.get("poll_limit") if same_binding else None
    poll_limit = next((int(value) for value in (reported_limit, previous_limit)
                       if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 1),
                      int(BCUT_ASR_POLL_LIMIT or 0))
    if poll_limit and poll_attempts >= poll_limit:
        # No result query may be sent any more: a deferred resume would be
        # refused by the cumulative poll quota and only end as ASR_TIMEOUT, so
        # the restriction stays the terminal ASR_ACCESS_RESTRICTED failure.
        exc.task_error = {"code": code, "message": ERROR_MESSAGES.get(code, "转写服务暂时限制访问，自动恢复未成功，请稍后重试原任务")}
        return None
    if retry_count >= len(delays):
        exc.task_error = {"code": code, "message": ERROR_MESSAGES.get(code, "转写服务暂时限制访问，自动恢复未成功，请稍后重试原任务")}
        return None
    delay = delays[retry_count]
    server_wait = getattr(exc, "retry_after_seconds", None)
    if isinstance(server_wait, (int, float)) and server_wait > delay:
        delay = float(server_wait)
    next_at = now + delay
    if next_at > deadline:
        exc.task_error = {"code": code, "message": ERROR_MESSAGES.get(code, "转写服务暂时限制访问，自动恢复未成功，请稍后重试原任务")}
        return None
    retry_count += 1
    waiting = {
        "task_id": current.get("id"),
        "run_id": bound_run_id,
        # The run's own operation: a deferred resume continues this run even
        # when the task is an ordinary process resuming a failed reprocess.
        # Prefer the attempt's recorded operation; the task's operation is the
        # same in every other case and is the only value when the attempt does
        # not record one.
        "operation": str(latest.get("operation") or current.get("operation") or "process"),
        "remote_task_id": remote_task_id,
        "retry_count": retry_count,
        "retry_limit": len(delays),
        "delay_seconds": round(delay, 3),
        "requested_at": now,
        "next_at": next_at,
        "first_restricted_at": first_restricted_at,
        "poll_started_at": poll_started_at,
        "poll_attempts": poll_attempts,
        "poll_limit": poll_limit,
        "deadline_at": deadline,
        "stage": current.get("stage") or "transcribing",
    }
    log_processing_event("bcut_access_restricted_deferred", stage=waiting["stage"], run_id=bound_run_id,
                         retry_count=retry_count, retry_limit=len(delays), delay_seconds=round(delay, 3),
                         next_at=next_at)
    return waiting


def process_processing_task(task, report):
    """Worker entry point. It delegates all artifact and resume decisions to existing services."""
    source = task["source"]
    user_id = task["owner_user_id"]
    if task.get("task_type") == "course_review":
        from services.lecture_processing_admission import LectureAdmissionError
        try:
            _, lectures = current_look_course_lectures(
                get_tongji_account_service(), user_id, source["account_id"], source["course_id"],
            )
            return process_review_task(task, review_lecture_titles(lectures), report)
        except ReviewOutlineError as exc:
            error = ProcessingTaskExecutionError(exc.code, str(exc))
            if exc.lecture_ids:
                error.task_error["lecture_ids"] = exc.lecture_ids
            raise error from exc
        except (TongjiAccountError, LectureAdmissionError) as exc:
            raise ProcessingTaskExecutionError(exc.code, str(exc)) from exc
        except LookAuthError as exc:
            raise ProcessingTaskExecutionError("LOOK_AUTH_REQUIRED", "同济 Look 登录已失效，请重新登录后重试。") from exc
        except LookError as exc:
            raise ProcessingTaskExecutionError("LOOK_REQUEST_FAILED", "无法核对 Look 课次，请稍后重试。") from exc

    username = next((str(user.get("username") or "") for user in read_users() if user.get("id") == user_id), "")

    def on_metadata(metadata):
        get_processing_task_service().update_display(task["id"], metadata)

    waiting_delivered = {"record": None}

    def deliver_waiting_retry(waiting):
        # Called from the pipeline while it still holds the lecture run lock:
        # the complete waiting record (with its token) is persisted as the
        # task's ``waiting_retry`` status in one write before the lock is
        # released, so a lecture read can never observe a running task without
        # it (which would write the attempt as interrupted). The worker only
        # wakes its scheduler afterwards and never writes the record again.
        if waiting_delivered["record"] is None:
            record = dict(waiting)
            if task.get("waiting_retry") is None and not record.get("claimed_at"):
                # The task-center retry moved the interrupted claimed task to
                # running without its waiting record; this attempt resumes the
                # same round, so mark it as already claimed (the original
                # deadline and queries spent stay).
                from services.processing_task_service import now_text
                record["claimed_at"] = now_text()
            # Keep the poll budget already persisted on the running task (for
            # example by record_poll_state after an ordinary pending response)
            # together with the deferral decision.
            persisted = task.get("waiting_retry") if isinstance(task.get("waiting_retry"), dict) else {}
            if persisted.get("deadline_at") is not None:
                if record.get("deadline_at") is None:
                    record["deadline_at"] = persisted.get("deadline_at")
                elif isinstance(record.get("deadline_at"), (int, float)) and isinstance(persisted.get("deadline_at"), (int, float)):
                    record["deadline_at"] = min(record["deadline_at"], persisted["deadline_at"])
            if persisted.get("poll_started_at") is not None and record.get("poll_started_at") is None:
                record["poll_started_at"] = persisted.get("poll_started_at")
            if persisted.get("poll_limit") is not None and record.get("poll_limit") is None:
                record["poll_limit"] = persisted.get("poll_limit")
            if persisted.get("token") and not record.get("token"):
                record["token"] = persisted.get("token")
            record["poll_attempts"] = max(int(record.get("poll_attempts") or 0), int(persisted.get("poll_attempts") or 0))
            # The token is minted here, under the run lock, and persisted with
            # the record: the worker's due claim and any later resume use this
            # same record.
            record["token"] = uuid.uuid4().hex
            get_processing_task_service().record_waiting_retry(task["id"], record)
            task["waiting_retry"] = record
            waiting_delivered["record"] = record
            waiting["token"] = record["token"]

    def on_stage_change(stage, attempt):
        task_stage, message = _TASK_STAGE_DETAILS.get(stage, ("preparing", "正在准备处理"))
        report(task_stage, {"percent": None, "message": message, "detail": ""}, run_id=attempt.get("run_id"))

    def clear_waiting_retry_record():
        # The transcription checkpoint is persisted: the remote task has been
        # consumed and its result is on disk. The residual waiting record (a
        # claimed deferred recovery or this round's poll budget) must not park
        # the task on that remote task again; the run continues from the local
        # checkpoint. An exit before this hook runs is covered by the
        # recovery-point check of the resumed attempt. Only a record that
        # actually parked the task on a deferred remote wait (it carries the
        # minted token; a bare poll-budget record does not) ends the remote
        # wait, so the run keeps the evidence that it must recover from the
        # local checkpoint from now on.
        record = task.get("waiting_retry")
        if not isinstance(record, dict):
            return False
        deferred_wait = bool(record.get("token"))
        get_processing_task_service().clear_waiting_retry(task["id"])
        task["waiting_retry"] = None
        return deferred_wait

    on_stage_change.on_waiting_retry_cleared = clear_waiting_retry_record

    def pending_waiting_retry():
        # Whether the task currently carries a deferred wait (a parked record
        # with its token). The service persists the run's checkpoint commitment
        # BEFORE ``clear_waiting_retry`` ends the wait, so an exit between the
        # two writes still leaves the claimed waiting record in place and the
        # restart resumes the same deferred recovery under the lecture lock
        # instead of starting a fresh remote round.
        record = task.get("waiting_retry")
        return isinstance(record, dict) and bool(record.get("token"))

    on_stage_change.on_waiting_retry_pending = pending_waiting_retry

    def on_deferred_retry(exc):
        # HTTP 412 on the result query of the already persisted Bcut task:
        # decide whether this Look task waits (10/20/30s, max 3 retries) or
        # fails. Only the original remote task is resumed, never re-uploaded.
        run_id = (task.get("run_id") or None)
        waiting = _defer_access_restricted(task, exc, run_id=run_id)
        if waiting:
            task["run_id"] = waiting.get("run_id") or task.get("run_id")
            record = task.get("waiting_retry") if isinstance(task.get("waiting_retry"), dict) else {}
            merged = {**waiting, **{
                "deadline_at": waiting.get("deadline_at", record.get("deadline_at")),
                "poll_attempts": max(int(waiting.get("poll_attempts") or 0), int(record.get("poll_attempts") or 0)),
            }}
            if record.get("token") and not merged.get("token"):
                # Keep the token already persisted under the run lock so the
                # worker's park and the later due claim use the same record.
                merged["token"] = record["token"]
            task["waiting_retry"] = merged
        return waiting

    on_stage_change.on_waiting_retry_delivered = deliver_waiting_retry

    waiting = task.get("waiting_retry") if isinstance(task.get("waiting_retry"), dict) else {}

    def claim_holds(current, run_id):
        bound_source = current.get("source") if isinstance(current.get("source"), dict) else {}
        return (bool(run_id) and current.get("status") == "running"
                and current.get("owner_user_id") == str(user_id)
                and all(str(bound_source.get(key) or "") == str(source.get(key) or "")
                        for key in ("account_id", "course_id", "lecture_id"))
                and current.get("operation") == task.get("operation")
                and current.get("run_id") == run_id
                and bool(task.get("claim_token"))
                and current.get("claim_token") == task["claim_token"])

    def _may_resume_waiting_task(run_id):
        current = get_processing_task_service().get(task["id"]) or {}
        record = current.get("waiting_retry") if isinstance(current.get("waiting_retry"), dict) else {}
        return (claim_holds(current, run_id)
                and all(record.get(key) == waiting.get(key)
                        for key in ("token", "run_id", "operation", "remote_task_id")))

    def _may_continue_claimed_task(run_id):
        return claim_holds(get_processing_task_service().get(task["id"]) or {}, run_id)

    def resume_wait_budget():
        # The 412 deferred recovery must not grant a fresh 30 minute poll
        # budget on every resume: the remaining time to the original absolute
        # deadline is inherited from the task's waiting record.
        import time as _time
        deadline_at = waiting.get("deadline_at")
        if not isinstance(deadline_at, (int, float)) or isinstance(deadline_at, bool):
            return None
        return max(0.0, float(deadline_at) - _time.time())

    def resume_poll_budget():
        # Full persisted poll budget (deadline + attempts already spent +
        # original polling start) for the resumed run; None on the first attempt
        # of a task. A task-center retry of a claimed task that was interrupted
        # by a process exit also resumes the original round: the deadline and
        # the queries already spent must not restart.
        from utils.config import BCUT_ASR_MAX_WAIT_SECONDS
        if not isinstance(waiting.get("deadline_at"), (int, float)) or isinstance(waiting.get("deadline_at"), bool):
            return None
        budget = {
            "deadline_at": float(waiting["deadline_at"]),
            "poll_attempts": int(waiting.get("poll_attempts") or 0),
            "max_wait_seconds": float(BCUT_ASR_MAX_WAIT_SECONDS or 0),
        }
        started = waiting.get("poll_started_at")
        if isinstance(started, (int, float)) and not isinstance(started, bool):
            budget["poll_started_at"] = float(started)
        return budget

    def on_poll_state(state):
        # Persist the latest poll budget (original deadline and queries already
        # spent) on the running task record, not only in memory: an ordinary
        # pending response or a transient network error followed by a process
        # exit must not lose the consumed queries or restart the deadline in
        # the same automatic-recovery round.
        if not isinstance(state, dict):
            return
        try:
            get_processing_task_service().record_poll_state(task["id"], state)
        except (OSError, ValueError, TypeError):
            logger.warning("Unable to persist poll state for task %s", task.get("id"))
        record = task.get("waiting_retry") if isinstance(task.get("waiting_retry"), dict) else {}
        task["waiting_retry"] = {**record, **{
            "deadline_at": state.get("deadline_at", record.get("deadline_at")),
            "poll_attempts": max(int(state.get("poll_attempts") or 0), int(record.get("poll_attempts") or 0)),
            "poll_limit": state.get("poll_limit", record.get("poll_limit")),
            "poll_started_at": state.get("poll_started_at", record.get("poll_started_at")),
        }}

    try:
        if task.get("operation") in {"process", "reprocess"}:
            from services.lecture_processing_admission import LectureAdmissionError, require_processing_access
            try:
                require_processing_access(user_id, source)
            except LectureAdmissionError as exc:
                raise ProcessingTaskExecutionError(exc.code, str(exc)) from exc
            except (LookAuthError, ReauthRequiredError) as exc:
                raise ProcessingTaskExecutionError("LOOK_AUTH_REQUIRED", "同济 Look 登录已失效，请重新登录后重试。") from exc
            except TongjiAccountError as exc:
                # 未绑定、未选择或账号不可用时保留原始可执行提示。
                raise ProcessingTaskExecutionError(exc.code, str(exc)) from exc
            except LookError as exc:
                raise ProcessingTaskExecutionError("LOOK_REQUEST_FAILED", "无法核对 Look 课次，请稍后重试。") from exc
        if task.get("operation") == "regenerate" and task.get("regenerate_snapshot") is not None:
            try:
                current = regeneration_preflight(user_id, source["account_id"], source["course_id"], source["lecture_id"],
                                                 require_active_note=bool(task.get("regenerate_require_active_note")),
                                                 retry_run_id=task.get("run_id"), task_id=task["id"])
            except (LookAuthError, ReauthRequiredError) as exc:
                raise ProcessingTaskExecutionError("LOOK_AUTH_REQUIRED", "同济 Look 登录已失效，请重新登录后重试。") from exc
            except (LookError, TongjiAccountError, ValueError, ManifestValidationError, OSError, RuntimeError) as exc:
                raise ProcessingTaskExecutionError("REGENERATION_STALE", "重新生成的权限、输入或笔记状态已变化") from exc
            original = task["regenerate_snapshot"]
            if (current["source_run_id"] != task.get("regenerate_source_run_id") or
                    any(current["snapshot"][key] != original[key] for key in ("note", "inputs")) or
                    (not task.get("run_id") and current["snapshot"]["manifest"] != original["manifest"])):
                raise ProcessingTaskExecutionError("REGENERATION_STALE", "重新生成的权限、输入或笔记状态已变化")
        from services.llm.llm_service import background_llm_connection
        from services.llm_settings_service import get_llm_settings_service

        connection = get_llm_settings_service().connection_config(user_id)
        with background_llm_connection(connection):
            result, _started = process_manifest_lecture(
                get_tongji_account_service(), user_id, source["account_id"], source["course_id"], source["lecture_id"],
                operation=task.get("operation", "process"), retry_run_id=task.get("run_id"), on_stage_change=on_stage_change, on_metadata=on_metadata, username=username,
                restore_deleted_token_override=task.get("regenerate_restore_token") if task.get("operation") == "regenerate" else None,
                on_deferred_retry=on_deferred_retry, max_wait_seconds=resume_wait_budget(),
                poll_budget=resume_poll_budget(), on_poll_state=on_poll_state,
                waiting_state=task.get("waiting_retry") if isinstance(task.get("waiting_retry"), dict) else None,
                allow_waiting_resume=_may_resume_waiting_task,
                verify_task_claim=_may_continue_claimed_task, task_retry="last_retry_accepted" in task,
            )
        cache_lecture_result(user_id, source["account_id"], source["course_id"], source["lecture_id"], result)
    except (RuntimeError, OSError, ValueError) as exc:
        if isinstance(exc, ProcessingTaskExecutionError):
            raise
        details = getattr(exc, "task_error", None) or processing_error(exc)
        raise ProcessingTaskExecutionError(details["code"], details["message"]) from exc
    latest = (result.get("latest_attempt") or {})
    return {"run_id": latest.get("run_id"), "note_id": result.get("note_id") or ""}


def current_look_course_lectures(manager, user_id, account_id, course_id, *, cached=False):
    """Return the current course and lectures for an owned Look account.

    Course review only reads notes that already belong to this account and
    course, so a teaching class found through Look's catalog can use the same
    flow as an enrolled class. A read-only outline view may use the account's
    cached course list and lectures; submitting an outline and the background
    worker stay live so the selection is checked against the current catalog.
    An unreadable course list is refused instead of guessing the source.
    """
    user_id = str(user_id)
    account_id = valid_resource_id(account_id, "账号 ID")
    course_id = valid_resource_id(course_id, "课程 ID")
    manager.get_owned_account(user_id, account_id)
    if cached:
        courses = cached_or_remote_courses(user_id, account_id, manager=manager).get("courses")
    else:
        courses = manager.get_courses(user_id, account_id)
    if not isinstance(courses, list):
        raise LectureAdmissionError("无法确认该课程，请稍后重试", 'LECTURE_ACCESS_DENIED', 403)
    course = next((item for item in courses if str(item.get("id")) == course_id), None)
    if course is not None:
        if cached:
            lectures = cached_or_remote_lectures(
                user_id, account_id, course_id, manager=manager,
            )["lectures"]
        else:
            lectures = manager.call(user_id, account_id, lambda service: service.get_lectures(course_id))
        return course, list(lectures)
    return _read_search_course(manager, user_id, account_id, course_id)


def current_look_lecture_access(manager, user_id, account_id, course_id, lecture_id):
    """Return the current course and lecture for an owned Look account."""
    course, lecture, _source = current_look_lecture_access_detail(
        manager, user_id, account_id, course_id, lecture_id,
    )
    return course, lecture


def current_look_lecture_access_detail(manager, user_id, account_id, course_id, lecture_id):
    """Return the course, lecture and whether it came from enrollment or search."""
    user_id = str(user_id)
    lecture_id = valid_resource_id(lecture_id, "课次 ID")
    course, current_lectures, source = resolve_look_course_access(
        manager, user_id, account_id, course_id,
    )
    lecture = next((item for item in current_lectures if str(item.get("id")) == lecture_id), None)
    if lecture is None:
        from services.lecture_processing_admission import LectureAdmissionError
        raise LectureAdmissionError("当前课程不包含该课次", 'LECTURE_UNAVAILABLE')
    return course, lecture, source


def regeneration_preflight(user_id, account_id, course_id, lecture_id, *, require_active_note=False, retry_run_id=None, task_id=None):
    """Load the current course, lecture and saved inputs for regeneration."""
    course, lecture = current_look_lecture_access(
        get_tongji_account_service(), user_id, account_id, course_id, lecture_id,
    )
    user_id, account_id, course_id, lecture_id = map(str, (user_id, account_id, course_id, lecture_id))
    output = account_output_dir(user_id, account_id, course_id, lecture_id)
    identity = {"owner_user_id": user_id, "account_id": account_id, "course_id": course_id, "lecture_id": lecture_id}
    manifest = read_manifest(output, identity) or {}
    active = (manifest.get("active_result") or {})
    if not active.get("run_id") or not active.get("note_id"):
        from services.lecture_processing_admission import LectureAdmissionError
        raise LectureAdmissionError("没有已发布的课堂笔记和可复用输入", 'LECTURE_NOT_PROCESSED')
    latest = manifest.get("latest_attempt") or {}
    # partial retains a checkpoint, not a running executor. Only a live lease or
    # an admitted Task can block a new operation; retries exclude their own Task.
    source = {"account_id": account_id, "course_id": course_id, "lecture_id": lecture_id}
    if retry_run_id and latest.get("run_id") != retry_run_id:
        raise ValueError("任务对应的处理批次已变化，请检查当前课次")
    active_tasks = [task for task in get_processing_task_service().list_owned(user_id)
                    if task.get("source") == source and task.get("status") in {"queued", "running", "waiting_retry"}
                    and task.get("id") != task_id]
    if active_tasks or _lecture_processing.is_processing(identity):
        from services.lecture_processing_admission import LectureAdmissionError
        raise LectureAdmissionError("该课次已有活跃任务，请等待完成后重试", 'LECTURE_TASK_ACTIVE')
    note = next((item for item in read_json_list(DATA_FILE, "笔记数据读取失败")
                 if item.get("id") == active["note_id"]), None)
    if (not note or note.get("user_id") != user_id or note.get("source_type") != "look"
            or any((note.get("source") or {}).get(key) != value for key, value in
                   {"account_id": account_id, "course_id": course_id, "lecture_id": lecture_id}.items())):
        raise ValueError("已发布笔记不存在或资源归属不一致")
    check_look_note_identity(user_id, account_id, course_id, lecture_id, active["note_id"])
    if require_active_note and note.get("note_state") == "deleted":
        raise ValueError("笔记已删除，请先明确恢复笔记")
    source_root = generation_dir(output, active["run_id"])
    try:
        inputs = LectureProcessingService._regeneration_inputs(source_root, identity, active.get("artifacts", {}))
    except (ValueError, RuntimeError, OSError) as exc:
        from services.lecture_processing_admission import LectureAdmissionError
        raise LectureAdmissionError('没有有效的已发布可复用输入', 'LECTURE_INPUTS_UNAVAILABLE') from exc
    input_state = [(relative, (source_root / relative).stat().st_size, (source_root / relative).stat().st_mtime_ns)
                   for relative in sorted(inputs)]
    fingerprint = lambda value: hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    return {"snapshot": {"manifest": fingerprint(manifest), "note": fingerprint(note), "inputs": fingerprint(input_state)},
            "display": {"course_name": str(course.get("name") or course_id), "lecture_name": str(lecture.get("title") or lecture_id)},
            "source_run_id": active["run_id"], "note_id": note["id"],
            "require_active_note": bool(require_active_note),
            "restore_deleted_token": note.get("deletion_token") or ""}


def enqueue_lecture_processing_task(user_id, account_id, course_id, lecture_id, *, operation="process",
                                    action_id=None, expected=None, validate=None):
    if operation in {"process", "reprocess"}:
        require_search_processing_enabled(user_id, account_id, course_id)
    if action_id is not None and operation in {'process', 'reprocess'}:
        task, _ = get_processing_task_service().enqueue_lecture_action(
            user_id, {'account_id': account_id, 'course_id': course_id, 'lecture_id': lecture_id}, operation,
            validate=validate, enqueue=enqueue_processing_task, expected=expected, action_id=action_id)
        return task, None
    if operation == "regenerate":
        task, _created = get_processing_task_service().enqueue_regeneration(
            user_id, {"account_id": account_id, "course_id": course_id, "lecture_id": lecture_id},
            validate=lambda: regeneration_preflight(user_id, account_id, course_id, lecture_id),
            enqueue=enqueue_processing_task,
        )
        return task, None
    output = account_output_dir(user_id, account_id, course_id, lecture_id)
    identity = {"owner_user_id": str(user_id), "account_id": str(account_id), "course_id": str(course_id), "lecture_id": str(lecture_id)}
    manifest = read_manifest(output, identity) or {}
    active_note_id = (manifest.get("active_result") or {}).get("note_id")
    if active_note_id:
        check_look_note_identity(user_id, account_id, course_id, lecture_id, active_note_id)
    existing = lecture_result_payload_for_output(output, user_id, course_id, lecture_id, account_id)
    if existing.get("status") == "completed" and existing.get("note_status") in {"active", "deleted"} and operation == "process":
        return None, existing
    task, created = get_processing_task_service().create_or_get_active(
        user_id, {"account_id": account_id, "course_id": course_id, "lecture_id": lecture_id}, operation=operation,
    )
    if not created and task.get("operation", "process") != operation:
        raise LectureAlreadyProcessingError("该课次已有不同操作正在处理中，请等待完成")
    if created:
        enqueue_processing_task(task["id"])
    return task, None


@look_bp.route("/accounts", methods=["GET"])
@login_required_api
def accounts():
    return api_response(True, "已获取绑定的同济账号", {"accounts": get_tongji_account_service().list_accounts(current_user_id())})


@look_bp.route("/accounts", methods=["POST"])
@login_required_api
def bind_account():
    payload = request.get_json(silent=True) or {}
    try:
        account = get_tongji_account_service().bind(current_user_id(), payload.get("username"), payload.get("password"))
    except TongjiAccountError as exc:
        return account_error_response(exc)
    return api_response(True, "同济账号绑定成功", account, 201)


@look_bp.route("/accounts/<account_id>", methods=["DELETE"])
@login_required_api
def delete_account(account_id):
    try:
        get_tongji_account_service().delete(current_user_id(), valid_resource_id(account_id, "账号 ID"))
    except (TongjiAccountError, LookProtocolError) as exc:
        return account_error_response(exc) if isinstance(exc, TongjiAccountError) else look_error_response(exc)
    return api_response(True, "同济账号已解绑", {})


@look_bp.route("/accounts/<account_id>/reauth", methods=["POST"])
@login_required_api
def reauthenticate_account(account_id):
    payload = request.get_json(silent=True) or {}
    try:
        account = get_tongji_account_service().reauthenticate(
            current_user_id(), valid_resource_id(account_id, "账号 ID"), payload.get("password")
        )
    except (TongjiAccountError, LookProtocolError) as exc:
        return account_error_response(exc) if isinstance(exc, TongjiAccountError) else look_error_response(exc)
    return api_response(True, "同济账号认证成功", account)


@look_bp.route("/accounts/<account_id>/default", methods=["POST"])
@login_required_api
def set_default_account(account_id):
    try:
        account = get_tongji_account_service().set_default(current_user_id(), valid_resource_id(account_id, "账号 ID"))
    except (TongjiAccountError, LookProtocolError) as exc:
        return account_error_response(exc) if isinstance(exc, TongjiAccountError) else look_error_response(exc)
    return api_response(True, "已设置当前同济账号", account)


@look_bp.route("/active-account")
@login_required_api
def active_account():
    try:
        return api_response(True, "已获取当前同济账号", {"account": get_tongji_account_service().get_active_account(current_user_id())})
    except TongjiAccountError as exc:
        return account_error_response(exc)


def account_call(account_id, operation):
    try:
        return operation(get_tongji_account_service(), valid_resource_id(account_id, "账号 ID"))
    except (TongjiAccountError, LookProtocolError) as exc:
        return account_error_response(exc) if isinstance(exc, TongjiAccountError) else look_error_response(exc)


@look_bp.route("/accounts/<account_id>/courses")
@login_required_api
def account_courses(account_id):
    return account_call(account_id, lambda manager, normalized: api_response(
        True, "获取同济 Look 课程成功", manager.get_courses(current_user_id(), normalized)
    ))


@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures")
@login_required_api
def account_lectures(account_id, course_id):
    return account_call(account_id, lambda manager, normalized: api_response(
        True, "获取课次成功", visible_lectures(manager.call(
            current_user_id(), normalized,
            lambda service: service.get_lectures(valid_resource_id(course_id, "课程 ID")),
        ))
    ))


def review_lecture_titles(lectures):
    # Look's response order may put newer lectures first. Keep the original order for undated lectures.
    ordered = sorted(visible_lectures(lectures), key=lambda item: (
        not bool(item.get("date")), item.get("date") or "", item.get("start_time") or "",
    ))
    return {str(item["id"]): str(item.get("title") or item.get("date") or item["id"])
            for item in ordered if item.get("id")}


@look_bp.route("/accounts/<account_id>/courses/<course_id>/review-outline", methods=["GET", "POST"])
@login_required_api
def course_review_outline(account_id, course_id):
    from services.lecture_processing_admission import LectureAdmissionError

    updating = request.method == "POST"
    if updating:
        payload = request.get_json(silent=True)
        selected = payload.get("lecture_ids") if isinstance(payload, dict) else None
        revision = payload.get("revision") if isinstance(payload, dict) else None
        if (not isinstance(selected, list) or not selected
                or any(not isinstance(item, str) or not _RESOURCE_ID_PATTERN.fullmatch(item) for item in selected)
                or len(set(selected)) != len(selected)):
            return api_response(False, "请选择至少一个课次，每个课次只能选一次。", {"code": "REVIEW_SELECTION_INVALID"}, 400)
        if type(revision) is not int or revision < 0:
            return api_response(False, "请先读取课程提纲版本。", {"code": "REVIEW_REVISION_REQUIRED"}, 400)

    try:
        user_id = str(current_user_id())
        account_id = valid_resource_id(account_id, "账号 ID")
        course_id = valid_resource_id(course_id, "课程 ID")
        manager = get_tongji_account_service()
        # A read-only outline can use the account-scoped cache; submitting an
        # outline below re-resolves the current catalog through the task
        # validator. Both search and enrolled classes only read existing notes.
        course, current_lectures = current_look_course_lectures(
            manager, user_id, account_id, course_id, cached=not updating,
        )
        titles = review_lecture_titles(current_lectures)
        if updating:
            selected_ids = set(selected)
            if not selected_ids.issubset(titles):
                return api_response(False, "所选课次不属于当前课程或已不可选。", {"code": "REVIEW_LECTURE_NOT_FOUND"}, 404)
            ordered = [lecture_id for lecture_id in titles if lecture_id in selected_ids]
            task = get_processing_task_service().enqueue_course_review(
                user_id, {"account_id": account_id, "course_id": course_id}, ordered, revision,
                str(course.get("name") or course_id),
                validate=lambda: validate_review_selection(user_id, account_id, course_id, ordered, revision),
                enqueue=enqueue_processing_task,
            )
            return api_response(True, "课程提纲任务已进入队列", {"task": task}, 202)
        result = read_review_outline(user_id, account_id, course_id, titles)
        try:
            get_look_cache_service().save_review_summary(user_id, account_id, course_id, result)
        except OSError:
            pass
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    except LectureAdmissionError as exc:
        return api_response(False, str(exc), {"code": exc.code}, exc.status)
    except ReviewOutlineError as exc:
        return api_response(False, str(exc), {"code": exc.code}, exc.status)
    except (OSError, RuntimeError, ValueError):
        return api_response(False, "暂时无法提交或读取提纲任务，请检查任务中心后重试。", {"code": "REVIEW_TASK_UNAVAILABLE"}, 503)
    for lecture in result["lectures"]:
        if "note_id" in lecture:
            lecture["note_url"] = url_for("pages.note_detail_page", note_id=lecture.pop("note_id"), **{"from": "course"})
    if result["outline"] is not None:
        result["outline"]["course_name"] = str(course.get("name") or "")
        result["outline_url"] = url_for("pages.course_review_page", account_id=account_id, course_id=course_id)
    response, status = api_response(True, "已读取课程提纲", result)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/replay")
@login_required_api
def account_replay(account_id, course_id, lecture_id):
    return look_replay_response(account_id, course_id, lecture_id)


def playable_look_lecture(manager, user_id, account_id, course_id, lecture_id):
    course, lecture, source = current_look_lecture_access_detail(
        manager, user_id, account_id, course_id, lecture_id,
    )
    if source == "search" and not current_app.config.get("LOOK_SEARCH_REPLAY_ENABLED", False):
        from services.lecture_processing_admission import LectureAdmissionError
        raise LectureAdmissionError(
            "搜索回放尚未开放：需先确认 Look 的课次授权", "LOOK_SEARCH_REPLAY_DISABLED", 409,
        )
    if lecture.get("is_listed") is False or not lecture.get("has_replay"):
        raise LookReplayUnavailableError("该课次当前没有可用回放")
    return course, lecture


def safe_https_media_url(url):
    """Accept only a plain HTTPS media address that the browser can load."""
    try:
        media = urlsplit(url)
        return (media.scheme == "https" and bool(media.hostname) and media.username is None
                and media.password is None and "\\" not in url
                and not any(unsafe_url_char(char) for char in url))
    except ValueError:
        return False


def look_official_replay_url(course_id, lecture_id):
    """Build Look's own playback page for one lecture."""
    try:
        config = load_look_service_config()
    except LookError:
        config = LookServiceConfig()
    query = urlencode({"course_id": course_id, "sub_id": lecture_id, "tenant_code": config.tenant_code})
    return f"{config.base_url}/livingroom?{query}"


def look_replay_response(account_id, course_id, lecture_id):
    from services.lecture_processing_admission import LectureAdmissionError

    account_id, course_id, lecture_id = account_id.strip(), course_id.strip(), lecture_id.strip()
    user_id = current_user_id()
    manager = get_tongji_account_service()
    try:
        course, lecture = playable_look_lecture(manager, user_id, account_id, course_id, lecture_id)
        url = manager.call(user_id, account_id, lambda service: service.get_video_url(course_id, lecture_id))
        if not safe_https_media_url(url):
            raise LookReplayUnavailableError("该回放地址无法在应用中使用")
        response, status = api_response(True, "已获取回放 URL", {
            "url": url,
            "course_name": course.get("name") or "",
            "lecture_title": lecture.get("title") or "",
        })
    except TongjiAccountError as exc:
        response, status = account_error_response(exc)
    except LookError as exc:
        response, status = look_error_response(exc)
    except LectureAdmissionError as exc:
        response, status = api_response(False, str(exc), {"code": exc.code}, exc.status)
    response.headers["Cache-Control"] = "no-store"
    return response, status


def _replay_publication(user_id, account_id, course_id, lecture_id):
    playable_look_lecture(get_tongji_account_service(), user_id, account_id, course_id, lecture_id)
    return read_published_look_notes(user_id, account_id, course_id, {lecture_id}).get(lecture_id)


def read_search_terms(manager, user_id, account_id):
    terms = manager.call(user_id, account_id, lambda service: service.get_search_terms())
    try:
        get_look_cache_service().save_search_terms(user_id, account_id, terms)
    except OSError:
        pass
    return terms


@look_bp.route("/search/terms")
@login_required_api
def search_terms():
    """List the semesters available to the active Look account."""
    try:
        account_id = current_account_id()
        terms = read_search_terms(get_tongji_account_service(), current_user_id(), account_id)
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    response, status = api_response(True, "已读取同济 Look 学期", {
        "terms": terms, "account_id": account_id,
    })
    response.headers["Cache-Control"] = "no-store"
    return response, status


@look_bp.route("/search/courses")
@login_required_api
def search_courses():
    """Search one semester of Look's catalog and list each teaching class."""
    try:
        account_id = current_account_id()
        user_id = current_user_id()
        manager = get_tongji_account_service()
        terms = read_search_terms(manager, user_id, account_id)
        term = (request.args.get("term") or "").strip()
        if not term:
            return api_response(False, "请选择学期后再搜索课程", {
                "code": "LOOK_SEARCH_TERM_REQUIRED",
            }, 400)
        term_option = next((item for item in terms if str(item.get("id")) == term), None)
        if term_option is None:
            return api_response(False, "所选学期不可用，请重新选择", {
                "code": "LOOK_SEARCH_TERM_INVALID",
            }, 400)
        term_code = term_option.get("code") or term_option.get("label") or term
        result = manager.call(
            user_id, account_id,
            lambda service: service.search_teaching_classes(
                request.args.get("title", ""), request.args.get("teacher", ""),
                term, request.args.get("page", 1), term_code=term_code,
            ),
        )
        # Reuse the list already read for validation; the page keeps its
        # semester options in sync without another Look request.
        result["terms"] = terms
        # Identify which bound account produced this response so the page can
        # reset semester options when another tab switches the default account.
        result["account_id"] = account_id
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    response, status = api_response(True, "已搜索同济 Look 教学班", result)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@look_bp.route("/search/groups/<group_key>")
@login_required_api
def search_group(group_key):
    """Read one searched course's classes from the search snapshot behind its link."""
    try:
        normalized_key = valid_resource_id(group_key, "课程分组 ID")
        token = (request.args.get("snapshot") or "").strip()
        if not _RESOURCE_ID_PATTERN.fullmatch(token):
            raise GroupSnapshotExpired("该课程链接已失效，请返回重新搜索")
        user_id = current_user_id()
        account_id = current_account_id()
        snapshot = get_look_group_snapshot_service().load(token, user_id, account_id)
        group = snapshot["group"]
        if group.get("key") != normalized_key:
            raise GroupSnapshotExpired("该课程链接已失效，请返回重新搜索")
        detail = get_tongji_account_service().call(
            user_id, account_id,
            lambda service: service.read_group_classes(group, request.args.get("offset", "0")),
        )
    except GroupSnapshotExpired as exc:
        return api_response(False, str(exc), {"code": "LOOK_GROUP_EXPIRED"}, 410)
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    response, status = api_response(True, "已读取课程课次", {
        "account_id": account_id, **detail, "truncated": snapshot["truncated"],
    })
    response.headers["Cache-Control"] = "no-store"
    return response, status


@look_bp.route("/search/courses/<course_id>")
@login_required_api
def search_course(course_id):
    """Read one search result's lecture catalog through the current Look session."""
    try:
        normalized_course = valid_resource_id(course_id, "课程 ID")
        account_id = current_account_id()
        detail = get_tongji_account_service().call(
            current_user_id(), account_id, lambda service: service.get_search_course(normalized_course),
        )
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    response, status = api_response(True, "已读取教学班课次", {
        "account_id": account_id,
        "course": detail["course"],
        "lectures": visible_lectures(detail["lectures"]),
    })
    response.headers["Cache-Control"] = "no-store"
    return response, status


@look_bp.route("/search/courses/<course_id>/lectures/<lecture_id>/replay")
@login_required_api
def search_lecture_replay(course_id, lecture_id):
    """Resolve a replay for a searched teaching class."""
    try:
        course_id = valid_resource_id(course_id, "课程 ID")
        lecture_id = valid_resource_id(lecture_id, "课次 ID")
        # Search-sourced replay stays behind LOOK_SEARCH_REPLAY_ENABLED. The
        # catalog above stays metadata-only, and this gate keeps the API closed
        # rather than relying on the player hiding a button.
        if not current_app.config.get("LOOK_SEARCH_REPLAY_ENABLED", False):
            return api_response(False, "搜索回放尚未开放：需先确认 Look 的课次授权", {
                "code": "LOOK_SEARCH_REPLAY_DISABLED",
                "official_url": look_official_replay_url(course_id, lecture_id),
            }, 409)
        user_id = current_user_id()
        manager = get_tongji_account_service()
        requested_account = (request.args.get("account") or "").strip()
        if requested_account:
            # The shared course page pins the account that produced the search
            # result. Do not silently fall back to whichever account is active
            # in another tab, and do not trust an account the user does not own.
            account_id = valid_resource_id(requested_account, "账号 ID")
            manager.get_owned_account(user_id, account_id)
        else:
            account_id = current_account_id()
        detail = manager.call(user_id, account_id, lambda service: service.get_search_course(course_id))
        lecture = next((item for item in detail["lectures"] if str(item.get("id")) == lecture_id), None)
        if lecture is None:
            return api_response(False, "该教学班不包含此课次", {"code": "LECTURE_UNAVAILABLE"}, 404)
        if lecture.get("is_listed") is False or not lecture.get("has_replay"):
            response, status = api_response(False, "该课次当前没有可用回放", {"code": "LOOK_REPLAY_UNAVAILABLE"}, 409)
        else:
            resource = manager.call(
                user_id, account_id,
                lambda service: service.get_replay_resource(course_id, lecture_id, classify_media=True),
            )
            if not safe_https_media_url(resource.url):
                response, status = api_response(False, "该回放地址无法在应用中使用", {"code": "LOOK_REPLAY_UNAVAILABLE"}, 409)
            elif resource.media_type == "unknown" and resource.probe_failed:
                # The probe never reached the media server, so the format is still
                # unknown; report a retryable failure instead of a permanent
                # "unsupported" answer the player cannot recover from.
                response, status = api_response(False, "暂时无法确认回放格式，请重试", {"code": "LOOK_REPLAY_UNAVAILABLE"}, 409)
            else:
                response, status = api_response(True, "已获取回放 URL", {
                    "url": resource.url,
                    # The player uses the response type as well as the URL path
                    # to tell MP4 from HLS before it loads anything.
                    "media_type": resource.media_type,
                    "content_type": resource.content_type,
                    "course_name": detail["course"].get("name") or "",
                    "lecture_title": lecture.get("title") or "",
                })
    except TongjiAccountError as exc:
        response, status = account_error_response(exc)
    except LookReplayUnavailableError as exc:
        # Look would not resolve a replay; report it as unavailable.
        response, status = look_error_response(exc)
    except LookError as exc:
        response, status = look_error_response(exc)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/notifications")
@login_required_api
def account_replay_notifications(account_id, course_id, lecture_id):
    from services.lecture_processing_admission import LectureAdmissionError

    account_id, course_id, lecture_id = account_id.strip(), course_id.strip(), lecture_id.strip()
    user_id = current_user_id()
    try:
        note = _replay_publication(user_id, account_id, course_id, lecture_id)
        notifications = note["analysis"]["notifications"] if note else []
        items = []
        for notice in notifications:
            source_time = notice.get("source_time")
            start = source_time.get("start") if isinstance(source_time, dict) else None
            valid_start = type(start) in (int, float) and 0 <= start < float("inf") and "legacy_type" not in notice
            items.append({
                "title": notice.get("title"),
                "summary": notice.get("summary"),
                "category": notice.get("category"),
                "deadline": notice.get("deadline"),
                "source_time": {"start": start if valid_start else None},
            })
        response, status = api_response(True, "已读取课堂通知", {"notifications": items})
    except TongjiAccountError as exc:
        response, status = account_error_response(exc)
    except LookError as exc:
        response, status = look_error_response(exc)
    except LectureAdmissionError as exc:
        response, status = api_response(False, str(exc), {"code": exc.code}, exc.status)
    except (OSError, ValueError):
        response, status = api_response(False, "暂时无法读取课堂通知", {"code": "LOOK_NOTIFICATIONS_UNAVAILABLE"}, 503)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/slides")
@login_required_api
def account_replay_slides(account_id, course_id, lecture_id):
    from services.lecture_processing_admission import LectureAdmissionError

    account_id, course_id, lecture_id = account_id.strip(), course_id.strip(), lecture_id.strip()
    user_id = current_user_id()
    try:
        note = _replay_publication(user_id, account_id, course_id, lecture_id)
        index = (note.get("artifacts") or {}).get("slides_index") if note else None
        slides = load_note_slides(note) if index else []
        confirmed_zero = set()
        if any(type(slide.get("timestamp")) in (int, float) and slide["timestamp"] == 0
               and "timestamp_valid" not in slide for slide in slides):
            try:
                live = get_tongji_account_service().call(
                    user_id, account_id, lambda service: service.get_ppt_snapshots(course_id, lecture_id),
                )
                confirmed_zero = {item["image_url"] for item in live if item["created_sec"] == 0}
            except (LookError, TongjiAccountError):
                pass  # An unconfirmed zero does not block other recorded times.
        times = {sequence: timestamp for sequence, _, timestamp in replay_slide_times(slides, confirmed_zero)}
        items = []
        for sequence, slide in enumerate(slides, 1):
            filename = PurePosixPath(index).parent / slide["filename"]
            items.append({"sequence": sequence, "time": times.get(sequence),
                          "url": url_for("pages.processed_audio", filename=filename.as_posix())})
        state = "ready" if times else "untimed" if items else "empty"
        response, status = api_response(True, "已读取回放课件", {"state": state, "slides": items})
    except TongjiAccountError as exc:
        response, status = account_error_response(exc)
    except LookError as exc:
        response, status = look_error_response(exc)
    except LectureAdmissionError as exc:
        response, status = api_response(False, str(exc), {"code": exc.code}, exc.status)
    except (OSError, ValueError):
        response, status = api_response(False, "暂时无法读取回放课件", {"code": "LOOK_SLIDES_UNAVAILABLE"}, 503)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/captions.vtt")
@login_required_api
def account_replay_captions(account_id, course_id, lecture_id):
    from services.lecture_processing_admission import LectureAdmissionError

    account_id, course_id, lecture_id = account_id.strip(), course_id.strip(), lecture_id.strip()
    user_id = current_user_id()
    try:
        note = _replay_publication(user_id, account_id, course_id, lecture_id)
        segments = load_note_transcript(note)["transcript_segments"] if note else []
        response, status = Response(transcript_webvtt(segments), content_type="text/vtt; charset=utf-8"), 200
    except TongjiAccountError as exc:
        response, status = account_error_response(exc)
    except LookError as exc:
        response, status = look_error_response(exc)
    except LectureAdmissionError as exc:
        response, status = api_response(False, str(exc), {"code": exc.code}, exc.status)
    except (OSError, ValueError, TypeError, OverflowError):
        response, status = api_response(False, "暂时无法读取课堂字幕", {"code": "LOOK_CAPTIONS_UNAVAILABLE"}, 503)
    response.headers["Cache-Control"] = "no-store"
    return response, status


@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/audio", methods=["POST"])
@login_required_api
def process_account_replay_audio(account_id, course_id, lecture_id):
    def process(manager, normalized):
        course, lecture = valid_resource_id(course_id, "课程 ID"), valid_resource_id(lecture_id, "课次 ID")
        try:
            require_search_processing_enabled(current_user_id(), normalized, course)
            resource = manager.call(current_user_id(), normalized, lambda service: service.get_replay_resource(course, lecture))
            output_root = AUDIO_OUTPUT_FOLDER / "users" / str(current_user_id()) / "look" / normalized
            wav_path = AudioService(output_dir=output_root).process_replay(resource)
        except TongjiAccountError as exc:
            return account_error_response(exc)
        except LectureAdmissionError as exc:
            return api_response(False, str(exc), {"code": exc.code}, exc.status)
        except ReplayResourceExpiredError as exc:
            return api_response(False, str(exc), {"code": "LOOK_REPLAY_EXPIRED"}, 409)
        except AudioProcessingError as exc:
            return api_response(False, str(exc), {"code": "AUDIO_PROCESSING_FAILED"}, 502)
        relative = wav_path.relative_to(AUDIO_OUTPUT_FOLDER).as_posix()
        return api_response(True, "回放已转换为标准 WAV", {"status": "completed", "audio_url": f"/outputs/{relative}"}, 201)
    return account_call(account_id, process)


@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/result")
@login_required_api
def account_lecture_result(account_id, course_id, lecture_id):
    return account_call(account_id, lambda manager, normalized: (
        manager.get_owned_account(current_user_id(), normalized),
        api_response(True, "已读取课程处理结果", lecture_result_payload_for_output(
            account_output_dir(current_user_id(), normalized, valid_resource_id(course_id, "课程 ID"), valid_resource_id(lecture_id, "课次 ID")),
            current_user_id(), course_id, lecture_id, normalized, metadata=cached_course_metadata(current_user_id(), normalized, course_id),
        )),
    )[1])


@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/process", methods=["POST"])
@login_required_api
def process_account_lecture(account_id, course_id, lecture_id):
    def process(manager, normalized):
        course, lecture, user_id = valid_resource_id(course_id, "课程 ID"), valid_resource_id(lecture_id, "课次 ID"), str(current_user_id())
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict) or "force" in payload and not isinstance(payload["force"], bool):
            return api_response(False, "force 必须是布尔值", {"code": "LOOK_INVALID_DATA"}, 400)
        try:
            if payload.get("force"):
                return api_response(False, "请使用重新处理课程入口", {"code": "LOOK_INVALID_DATA"}, 400)
            manager.get_owned_account(user_id, normalized)
            task, completed = enqueue_lecture_processing_task(user_id, normalized, course, lecture)
        except (LookError, TongjiAccountError) as exc:
            return account_error_response(exc) if isinstance(exc, TongjiAccountError) else look_error_response(exc)
        except LectureAlreadyProcessingError as exc:
            return api_response(False, str(exc), {"code": "LECTURE_PROCESSING"}, 409)
        except LectureAdmissionError as exc:
            return api_response(False, str(exc), {"code": exc.code}, exc.status)
        except LookNoteIdentityConflictError as exc:
            return api_response(False, str(exc), {"code": "NOTE_IDENTITY_CONFLICT"}, 409)
        if completed is not None:
            return api_response(True, "课堂已处理完成", completed)
        return api_response(True, "课堂任务已进入队列", {"task_id": task["id"], "status": task["status"]}, 202)
    return account_call(account_id, process)


def requested_look_account(payload=None):
    """Resolve an explicitly pinned account, or fall back to the active one."""
    requested = str((payload or {}).get("account_id") or request.args.get("account_id") or "").strip()
    if not requested:
        requested = current_account_id()
    requested = valid_resource_id(requested, "账号 ID")
    get_tongji_account_service().get_owned_account(current_user_id(), requested)
    return requested


@look_bp.route("/follows")
@login_required_api
def followed_courses():
    """List the active account's followed teaching classes."""
    try:
        account_id = requested_look_account()
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    courses = [
        {key: value for key, value in item.items() if key != "user_id"}
        for item in list_look_follows(current_user_id(), account_id)
    ]
    return api_response(True, "已读取关注课程", {
        "account_id": account_id,
        "courses": courses,
    })


@look_bp.route("/follows", methods=["POST"])
@login_required_api
def follow_course():
    """Follow one teaching class; its metadata is resolved server-side."""
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return api_response(False, "请求内容必须是对象", {"code": "LOOK_INVALID_DATA"}, 400)
    try:
        course_id = valid_resource_id(payload.get("course_id"), "课程 ID")
        account_id = requested_look_account(payload)
        user_id = current_user_id()
        manager = get_tongji_account_service()
        state = cached_or_remote_courses(user_id, account_id)
        course = next(
            (item for item in state.get("courses") or [] if str(item.get("id")) == course_id),
            None,
        )
        if course is None:
            detail = manager.call(
                user_id, account_id, lambda service: service.get_search_course(course_id),
            )
            if not isinstance(detail, dict) or not isinstance(detail.get("course"), dict):
                raise LookProtocolError("该教学班暂不可用")
            course = detail["course"]
        followed = follow_look_course(user_id, account_id, course)
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    except ValueError as exc:
        return api_response(False, str(exc), {"code": "LOOK_FOLLOW_INVALID"}, 400)
    return api_response(True, "已关注课程", {
        "course": {key: value for key, value in followed.items() if key != "user_id"},
    })


@look_bp.route("/follows/<course_id>", methods=["DELETE"])
@login_required_api
def unfollow_course(course_id):
    """Remove a follow without touching Notes or course artifacts."""
    try:
        normalized_course = valid_resource_id(course_id, "课程 ID")
        account_id = requested_look_account()
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    removed = unfollow_look_course(current_user_id(), account_id, normalized_course)
    return api_response(True, "已取消关注" if removed else "该课程不在关注列表中", {"removed": removed})


@look_bp.route("/courses")
@login_required_api
def courses():
    try:
        account_id = current_account_id()
        state = cached_or_remote_courses(current_user_id(), account_id)
        data = courses_with_semesters(state, request.args.get("semester", ""))
        return api_response(True, "已读取同济 Look 课程缓存" if state["cache"]["hit"] else "获取同济 Look 课程成功", data)
    except TongjiAccountError as exc:
        return account_error_response(exc)


@look_bp.route("/courses/semester", methods=["POST"])
@login_required_api
def save_course_semester():
    payload = request.get_json(silent=True) or {}
    selection = str(payload.get("semester") or "")
    try:
        account_id = current_account_id()
        state = cached_or_remote_courses(current_user_id(), account_id)
        available = {item["id"] for item in courses_with_semesters(state)["semesters"]}
        if selection and selection not in available:
            return api_response(False, "学期选项无效", {"code": "LOOK_INVALID_DATA"}, 400)
        if not get_look_cache_service().save_semester_selection(current_user_id(), account_id, selection):
            return api_response(False, "课程缓存尚未准备好", {"code": "LOOK_CACHE_MISS"}, 409)
        return api_response(True, "已保存学期选择", {"selected_semester": selection})
    except TongjiAccountError as exc:
        return account_error_response(exc)


@look_bp.route("/courses/refresh", methods=["POST"])
@login_required_api
def refresh_courses():
    try:
        account_id = current_account_id()
        state = cached_or_remote_courses(current_user_id(), account_id, force=True)
        return api_response(True, "已刷新同济 Look 课程", courses_with_semesters(state))
    except TongjiAccountError as exc:
        return account_error_response(exc)


@look_bp.route("/courses/<course_id>/lectures")
@login_required_api
def lectures(course_id):
    try:
        normalized_course = valid_resource_id(course_id, "课程 ID")
        account_id = requested_look_account()
        data = course_lectures_payload(current_user_id(), account_id, normalized_course)
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    return api_response(True, "已读取课次缓存" if data["cache"]["hit"] else "获取课次成功", data)


@look_bp.route("/courses/<course_id>/lectures/refresh", methods=["POST"])
@login_required_api
def refresh_lectures(course_id):
    try:
        normalized_course = valid_resource_id(course_id, "课程 ID")
        account_id = requested_look_account()
        data = course_lectures_payload(current_user_id(), account_id, normalized_course, force=True)
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    return api_response(True, "已刷新课次", data)


@look_bp.route("/courses/<course_id>/lecture-results")
@login_required_api
def lecture_results(course_id):
    try:
        normalized_course = valid_resource_id(course_id, "课程 ID")
        account_id = requested_look_account()
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    return api_response(True, "已批量读取课程处理结果", {
        "account_id": account_id,
        "results": course_result_payloads(current_user_id(), account_id, normalized_course),
    })


@look_bp.route("/courses/<course_id>/lectures/<lecture_id>/replay")
@login_required_api
def replay(course_id, lecture_id):
    try:
        account_id = current_account_id()
    except TongjiAccountError as exc:
        return account_error_response(exc)
    return look_replay_response(account_id, course_id, lecture_id)


@look_bp.route("/courses/<course_id>/lectures/<lecture_id>/audio", methods=["POST"])
@login_required_api
def process_replay_audio(course_id, lecture_id):
    """Resolve a fresh signed resource and immediately convert it; never persist its URL."""
    try:
        normalized_course = valid_resource_id(course_id, "课程 ID")
        normalized_lecture = valid_resource_id(lecture_id, "课次 ID")
        account_id = current_account_id()
        require_search_processing_enabled(current_user_id(), account_id, normalized_course)
        resource = get_tongji_account_service().call(
            current_user_id(), account_id,
            lambda service: service.get_replay_resource(normalized_course, normalized_lecture),
        )
        output_root = AUDIO_OUTPUT_FOLDER / "users" / str(current_user_id()) / "look" / account_id
        wav_path = AudioService(output_dir=output_root).process_replay(resource)
        relative_name = wav_path.relative_to(AUDIO_OUTPUT_FOLDER).as_posix()
    except ReplayResourceExpiredError as exc:
        return api_response(False, str(exc), {"status": "failed", "code": "LOOK_REPLAY_EXPIRED"}, 409)
    except AudioProcessingError as exc:
        return api_response(False, str(exc), {"status": "failed", "code": "AUDIO_PROCESSING_FAILED"}, 502)
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LectureAdmissionError as exc:
        return api_response(False, str(exc), {"code": exc.code}, exc.status)
    except LookError as exc:
        return look_error_response(exc)
    return api_response(
        True,
        "回放已转换为标准 WAV",
        {"status": "completed", "audio_filename": relative_name, "audio_url": f"/outputs/{relative_name}"},
        201,
    )


@look_bp.route("/courses/<course_id>/lectures/<lecture_id>/result")
@login_required_api
def lecture_result(course_id, lecture_id):
    try:
        normalized_course = valid_resource_id(course_id, "课程 ID")
        normalized_lecture = valid_resource_id(lecture_id, "课次 ID")
        account_id = current_account_id()
        get_tongji_account_service().get_owned_account(current_user_id(), account_id)
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    return api_response(
        True,
        "已读取课程处理结果",
        lecture_result_payload_for_output(
            account_output_dir(current_user_id(), account_id, normalized_course, normalized_lecture),
            current_user_id(), normalized_course, normalized_lecture, account_id, metadata=cached_course_metadata(current_user_id(), account_id, normalized_course),
        ),
    )


@look_bp.route("/courses/<course_id>/lectures/<lecture_id>/note/restore", methods=["POST"])
@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/note/restore", methods=["POST"])
@login_required_api
def restore_lecture_note(course_id, lecture_id, account_id=None):
    user_id = current_user_id()
    try:
        course_id = valid_resource_id(course_id, "课程 ID")
        lecture_id = valid_resource_id(lecture_id, "课次 ID")
        account_id = account_id or current_account_id()
        get_tongji_account_service().get_owned_account(user_id, account_id)
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    identity = {"owner_user_id": str(user_id), "account_id": str(account_id), "course_id": course_id, "lecture_id": lecture_id}
    output = account_output_dir(user_id, account_id, course_id, lecture_id)
    lease = _lecture_processing.registry.try_acquire(_lecture_processing.key(identity))
    if lease is None:
        return api_response(False, "该课次正在处理中", {"code": "LECTURE_PROCESSING"}, 409)
    try:
        manifest = read_manifest(output, identity)
        generation = restorable_generation(output, identity, manifest)
        check_look_note_identity(user_id, account_id, course_id, lecture_id, manifest["active_result"]["note_id"])
        existing = find_note_by_source(read_notes(), user_id, "look", course_id, lecture_id, account_id)
        if existing:
            note = create_or_update_look_note(
                user_id, course_id, lecture_id, generation, account_id=account_id,
                restore_deleted=existing.get("note_state") == "deleted", expected_deleted_note=existing,
                note_id=(manifest["active_result"] or {}).get("note_id") or "",
                **{key: value for key, value in (existing.get("source") or {}).items() if key in {"course_name", "lecture_name", "lecture_date", "lecture_date_source", "lecture_sequence_label"}},
            )
        else:
            note = create_or_update_look_note(
                user_id, course_id, lecture_id, generation, account_id=account_id,
                note_id=(manifest["active_result"] or {}).get("note_id") or "",
                **cached_course_metadata(user_id, account_id, course_id),
            )
        if not note:
            raise RuntimeError("没有可恢复的课堂笔记")
        payload = lecture_result_payload_for_output(output, user_id, course_id, lecture_id, account_id, lease_owner=True)
        cache_lecture_result(user_id, account_id, course_id, lecture_id, payload)
        return api_response(True, "笔记已恢复", payload)
    except (RuntimeError, ManifestValidationError, OSError) as exc:
        return api_response(False, str(exc), {"code": "NOTE_RESTORE_UNAVAILABLE"}, 409)
    finally:
        lease.release()


@look_bp.route("/courses/<course_id>/lectures/<lecture_id>/regenerate", methods=["POST"])
@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/regenerate", methods=["POST"])
@login_required_api
def regenerate_lecture(course_id, lecture_id, account_id=None):
    return queue_explicit_lecture_operation(course_id, lecture_id, account_id, "regenerate")


@look_bp.route("/courses/<course_id>/lectures/<lecture_id>/reprocess", methods=["POST"])
@look_bp.route("/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/reprocess", methods=["POST"])
@login_required_api
def reprocess_lecture(course_id, lecture_id, account_id=None):
    return queue_explicit_lecture_operation(course_id, lecture_id, account_id, "reprocess")


def queue_explicit_lecture_operation(course_id, lecture_id, account_id, operation):
    try:
        course_id = valid_resource_id(course_id, "课程 ID")
        lecture_id = valid_resource_id(lecture_id, "课次 ID")
        account_id = valid_resource_id(account_id or current_account_id(), "账号 ID")
        get_tongji_account_service().get_owned_account(current_user_id(), account_id)
        task, _completed = enqueue_lecture_processing_task(str(current_user_id()), account_id, course_id, lecture_id, operation=operation)
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        return look_error_response(exc)
    except TaskRetryNotQueuedError as exc:
        return api_response(False, str(exc), {"code": "TASK_ENQUEUE_FAILED"}, 503)
    except LectureAdmissionError as exc:
        return api_response(False, str(exc), {"code": exc.code}, exc.status)
    except ValueError as exc:
        return api_response(False, str(exc), {"code": "NOTE_REGENERATE_UNAVAILABLE"}, 409)
    except (RuntimeError, ManifestValidationError, OSError) as exc:
        return api_response(False, str(exc), {"code": "LECTURE_PROCESSING" if isinstance(exc, LectureAlreadyProcessingError) else "NOTE_REGENERATE_UNAVAILABLE"}, 409)
    return api_response(True, "课堂任务已进入队列", {"task_id": task["id"], "status": task["status"], "operation": operation}, 202)


@look_bp.route("/courses/<course_id>/lectures/<lecture_id>/process", methods=["POST"])
@login_required_api
def process_lecture(course_id, lecture_id):
    """Queue the baseline Look-to-notes pipeline and return immediately."""
    user_id = str(current_user_id())
    normalized_course = normalized_lecture = None
    output = None
    try:
        normalized_course = valid_resource_id(course_id, "课程 ID")
        normalized_lecture = valid_resource_id(lecture_id, "课次 ID")
        account_id = current_account_id()
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict) or "force" in body and not isinstance(body["force"], bool):
            return api_response(False, "force 必须是布尔值", {"code": "LOOK_INVALID_DATA"}, 400)
        if body.get("force"):
            return api_response(False, "请使用重新处理课程入口", {"code": "LOOK_INVALID_DATA"}, 400)
        get_tongji_account_service().get_owned_account(user_id, account_id)
        task, completed = enqueue_lecture_processing_task(user_id, account_id, normalized_course, normalized_lecture)
        if completed is not None:
            return api_response(True, "课堂已处理完成", completed)
        return api_response(True, "课堂任务已进入队列", {"task_id": task["id"], "status": task["status"]}, 202)
    except TongjiAccountError as exc:
        return account_error_response(exc)
    except LookError as exc:
        if normalized_course is None or normalized_lecture is None:
            return look_error_response(exc)
        return account_processing_failure_response(exc, 502, "LECTURE_PROCESSING_FAILED", output, user_id, normalized_course, normalized_lecture, account_id)
    except LectureAlreadyProcessingError as exc:
        return api_response(False, str(exc), {"code": "LECTURE_PROCESSING"}, 409)
    except LectureAdmissionError as exc:
        return api_response(False, str(exc), {"code": exc.code}, exc.status)
    except LookNoteIdentityConflictError as exc:
        return api_response(False, str(exc), {"code": "NOTE_IDENTITY_CONFLICT"}, 409)
