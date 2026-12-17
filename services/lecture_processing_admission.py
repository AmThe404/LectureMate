"""Admission checks for explicitly confirmed, costly Look processing."""

import hashlib
import json


class LectureAdmissionError(ValueError):
    def __init__(self, message, code, status=409):
        super().__init__(message)
        self.code, self.status = code, status


def require_processing_access(user_id, source):
    """Recheck the current account, course and processing permission.

    The worker calls this after a task was admitted so a retry or a queued task
    cannot outlive a closed processing gate. Enrolled classes remain allowed;
    an off-enrollment class needs the separate processing switch.
    """
    from flask import current_app, has_app_context

    from routes.look_routes import current_look_lecture_access_detail
    from services.tongji_account_service import get_tongji_account_service
    from utils.config import LOOK_SEARCH_PROCESSING_ENABLED

    course, lecture, origin = current_look_lecture_access_detail(
        get_tongji_account_service(), user_id, **source,
    )
    enabled = (current_app.config.get("LOOK_SEARCH_PROCESSING_ENABLED", LOOK_SEARCH_PROCESSING_ENABLED)
               if has_app_context() else LOOK_SEARCH_PROCESSING_ENABLED)
    if origin == "search" and not enabled:
        raise LectureAdmissionError(
            "课外课堂处理尚未开放：需先确认 Look 的课次授权", "LOOK_SEARCH_PROCESSING_DISABLED", 409,
        )
    if lecture.get("replay_status") != "AVAILABLE":
        raise LectureAdmissionError("回放尚不可用", "LECTURE_REPLAY_UNAVAILABLE")
    if lecture.get("is_listed") is False:
        raise LectureAdmissionError("该课次当前不可用", "LECTURE_UNAVAILABLE")
    return course, lecture, origin


def processing_preflight(user_id, source, operation):
    from routes.look_routes import account_output_dir, _lecture_processing
    from services.processing_task_runtime import get_processing_task_service
    from services.lecture_manifest_service import read_manifest
    from services.note_service import read_notes, find_note_by_source

    course, lecture, _origin = require_processing_access(user_id, source)
    identity = {"owner_user_id": str(user_id), **source}
    manifest = read_manifest(account_output_dir(user_id, **source), identity) or {}
    tasks = [task for task in get_processing_task_service().list_owned(user_id) if task.get('source') == source]
    if any(task['status'] in {'queued', 'running'} for task in tasks) or _lecture_processing.is_processing(identity):
        raise LectureAdmissionError('该课次已有处理任务', 'LECTURE_TASK_ACTIVE')
    note = find_note_by_source(read_notes(), user_id, 'look', source['course_id'], source['lecture_id'], source['account_id'])
    if operation == 'process':
        if manifest.get('active_result') or note:
            raise LectureAdmissionError('课次已有笔记或发布结果', 'LECTURE_ALREADY_PROCESSED')
        if any(task['status'] in {'failed', 'interrupted'} for task in tasks):
            raise LectureAdmissionError('请先检查原失败任务是否可以重试', 'LECTURE_RETRY_REQUIRED')
    if note and note.get('note_state') == 'deleted':
        raise LectureAdmissionError('笔记已删除，请先明确恢复', 'LECTURE_NOTE_DELETED')
    snapshot = hashlib.sha256(json.dumps({'manifest': manifest, 'note': note, 'operation': operation},
                                       sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {'snapshot': {'state': snapshot}, 'display': {
        'course_name': str(course.get('name') or '未命名课程')[:48],
        'lecture_name': str(lecture.get('title') or lecture.get('date') or '未命名课次')[:48]}}
