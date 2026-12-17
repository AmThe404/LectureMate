from flask import Blueprint

from services.auth_service import current_user_id, login_required_api
from services.note_service import find_note_by_source, read_notes
from services.processing_task_runtime import enqueue_processing_task, get_processing_task_service
from services import agent_audio_service as audio
from utils.response import api_response


task_bp = Blueprint("tasks", __name__, url_prefix="/api/tasks")


def task_with_note_status(task, notes):
    if task.get("source_type") == "local_audio":
        note = next((note for note in notes if note.get("id") == task.get("note_id")
                     and note.get("user_id") == task["owner_user_id"]), None)
        active = note and note.get("note_state", "active") != "deleted"
        title = str(note.get("title") or "").strip() if active and task.get("status") == "completed" else ""
        return {**task, "note_status": "active" if active else "missing",
                "display": {**task.get("display", {}), "title": title or task.get("display", {}).get("title") or "本地音频笔记"},
                "current_note_id": note["id"] if active else ""}
    if task.get("status") != "completed" or task.get("source_type") != "look":
        return task
    source = task.get("source") or {}
    note = find_note_by_source(
        notes, task["owner_user_id"], "look", source.get("course_id"),
        source.get("lecture_id"), source.get("account_id"),
    )
    status = note["note_state"] if note else "missing"
    # Keep the historical Task note_id separate from the currently visible Note.
    return {**task, "note_status": status, "current_note_id": note["id"] if status == "active" else ""}


@task_bp.route("", methods=["GET"])
@login_required_api
def list_tasks():
    tasks = get_processing_task_service().list_owned(current_user_id())
    tasks.extend(audio.audio_store.center_tasks(current_user_id()))
    tasks.sort(key=lambda task: (str(task.get("created_at") or ""), str(task.get("id") or "")), reverse=True)
    notes = read_notes() if any(task.get("status") == "completed" and task.get("source_type") in {"look", "local_audio"}
                                for task in tasks) else []
    return api_response(True, "已获取后台任务", {"tasks": [task_with_note_status(task, notes) for task in tasks]})


@task_bp.route("", methods=["DELETE"])
@login_required_api
def clear_finished_tasks():
    deleted_count = get_processing_task_service().clear_owned_completed_or_cancelled(current_user_id())
    deleted_count += audio.audio_store.dismiss(current_user_id())
    return api_response(True, "已清除已结束任务", {"deleted_count": deleted_count})


@task_bp.route("/<task_id>", methods=["GET"])
@login_required_api
def get_task(task_id):
    task = get_processing_task_service().get_owned(task_id, current_user_id())
    if task is None:
        record = audio.audio_store.task_record(current_user_id(), task_id)
        task = audio.audio_store.task_view(record) if record else None
    if task is None:
        return api_response(False, "任务不存在", {"code": "TASK_NOT_FOUND"}, 404)
    notes = read_notes() if task.get("status") == "completed" and task.get("source_type") in {"look", "local_audio"} else []
    return api_response(True, "已获取后台任务", task_with_note_status(task, notes))


@task_bp.route("/<task_id>", methods=["DELETE"])
@login_required_api
def delete_task(task_id):
    if audio.audio_store.task_record(current_user_id(), task_id):
        try:
            audio.audio_store.dismiss(current_user_id(), task_id)
        except audio.AudioJobError as exc:
            return api_response(False, str(exc), {}, exc.status)
        return api_response(True, "任务已移除", {"id": task_id})
    try:
        task = get_processing_task_service().delete_terminal(task_id, current_user_id())
    except ValueError as exc:
        return api_response(False, str(exc), {"code": "TASK_NOT_DELETABLE"}, 409)
    if task is None:
        return api_response(False, "任务不存在", {"code": "TASK_NOT_FOUND"}, 404)
    return api_response(True, "任务已移除", {"id": task["id"]})


@task_bp.route("/<task_id>/retry", methods=["POST"])
@login_required_api
def retry_task(task_id):
    record = audio.audio_store.task_record(current_user_id(), task_id)
    if record:
        try:
            audio.retry_audio_task(current_user_id(), record["conversation_id"], task_id)
        except audio.AudioJobError as exc:
            return api_response(False, str(exc), {}, exc.status)
        return api_response(True, "任务已重新进入队列", audio.audio_store.task_view(
            audio.audio_store.task_record(current_user_id(), task_id)), 202)
    try:
        task = get_processing_task_service().retry(task_id, current_user_id(), enqueue=enqueue_processing_task)
    except ValueError as exc:
        return api_response(False, str(exc), {"code": "TASK_NOT_RETRYABLE"}, 409)
    except (RuntimeError, OSError) as exc:
        return api_response(False, str(exc), {"code": "TASK_ENQUEUE_FAILED"}, 503)
    if task is None:
        return api_response(False, "任务不存在", {"code": "TASK_NOT_FOUND"}, 404)
    return api_response(True, "任务已重新进入队列", task, 202)
