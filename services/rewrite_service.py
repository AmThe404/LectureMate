from services import ai_service
from services.note_service import find_user_note, read_notes
from services.note_service import (check_note_revision, commit_note_changes, note_revision, normalize_rewrite_version)
from services.rewrite_limits import rewrite_limit_message, rewrite_source_too_long


EMPTY_REWRITE_MESSAGE = "暂无可改写的笔记内容"
REWRITE_FAILED_MESSAGE = "改写失败，请稍后重试"


def bool_payload(value):
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "save"}


def content_from_payload(payload, note=None):
    payload = payload or {}
    for key in ("content", "original_content", "current_text", "transcript", "recognized_text", "text"):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    if note:
        return str(note.get("content") or "").strip()
    return ""


def rewrite_payload_data(note_id, original_content, rewritten_content, saved=False, rewrite_version=None, note=None):
    data = {
        "note_id": note_id or "",
        "original_content": original_content,
        "rewritten_content": rewritten_content,
        "saved": saved,
        "next_action": "show_rewrite_result",
        "toast": "改写版本已保存" if saved else "改写完成",
    }
    if rewrite_version:
        data["rewrite_version"] = rewrite_version
    if note:
        data["note"] = note
    return data


def generate_rewrite(payload=None, save=False):
    payload = payload or {}
    note_id = str(payload.get("note_id") or "").strip()
    notes = None
    note = None

    if note_id:
        notes = read_notes()
        note = find_user_note(notes, note_id)
        if not note:
            return {"success": False, "message": "未找到该笔记", "data": {}, "status_code": 404}
        if payload.get("expected_revision") is not None:
            check_note_revision(note, payload["expected_revision"])

    original_content = content_from_payload(payload, note=note)
    if not original_content:
        return {
            "success": False,
            "message": EMPTY_REWRITE_MESSAGE,
            "data": {"note_id": note_id},
            "status_code": 400,
        }

    rewritten_content = str(payload.get("rewritten_content") or "").strip()
    if not rewritten_content:
        if rewrite_source_too_long(original_content):
            return {"success": False, "message": rewrite_limit_message(),
                    "data": {"note_id": note_id, "code": "NOTE_REWRITE_TOO_LONG"}, "status_code": 400}
        try:
            result = ai_service.rewrite_text(original_content)
            rewritten_content = str(result.get("rewritten_content") or "").strip()
        except Exception:
            return {
                "success": False,
                "message": REWRITE_FAILED_MESSAGE,
                "data": {"note_id": note_id, "original_content": original_content},
                "status_code": 502,
            }

    if not rewritten_content:
        return {
            "success": False,
            "message": REWRITE_FAILED_MESSAGE,
            "data": {"note_id": note_id, "original_content": original_content},
            "status_code": 502,
        }

    should_save = bool_payload(save or payload.get("save"))
    if should_save and note_id:
        rewrite_version = normalize_rewrite_version({"rewritten_content": rewritten_content})
        updated_note = commit_note_changes(note_id, note_revision(note), {
            "rewrite_versions": [*note["rewrite_versions"], rewrite_version], "rewritten_content": rewritten_content})
        return {
            "success": True,
            "message": "改写版本已保存",
            "data": rewrite_payload_data(
                note_id,
                original_content,
                rewritten_content,
                saved=True,
                rewrite_version=rewrite_version,
                note=updated_note,
            ),
            "status_code": 200,
        }

    response = {
        "success": True,
        "message": "改写完成",
        "data": rewrite_payload_data(note_id, original_content, rewritten_content),
        "status_code": 200,
    }
    if note:
        response["data"]["revision"] = note_revision(note)
    return response


def replace_note_content_with_rewrite(note_id, rewritten_content, *, expected=None):
    note_id = str(note_id or "").strip()
    rewritten_content = str(rewritten_content or "").strip()
    if not rewritten_content:
        return {"success": False, "message": "改写内容不能为空", "data": {}, "status_code": 400}

    note = find_user_note(read_notes(), note_id)
    if not note:
        return {"success": False, "message": "未找到该笔记", "data": {}, "status_code": 404}
    if expected is not None:
        check_note_revision(note, expected)
    rewrite_version = normalize_rewrite_version({"rewritten_content": rewritten_content})
    updated_note = commit_note_changes(note_id, note_revision(note), {
        "content": rewritten_content, "rewritten_content": rewritten_content,
        "rewrite_versions": [*note["rewrite_versions"], rewrite_version]})
    return {
        "success": True,
        "message": "已用改写版本替换原文",
        "data": {
            "note": updated_note,
            "rewrite_version": rewrite_version,
            "next_action": "show_rewrite_result",
            "toast": "已用改写版本替换原文",
        },
        "status_code": 200,
    }
