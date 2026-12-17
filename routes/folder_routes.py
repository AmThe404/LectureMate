from flask import Blueprint, request

from services.auth_service import current_user_id, login_required_api
from services.folder_service import build_folder, find_user_folder, read_folders, user_folders, write_folders
from services.note_service import _note_mutation_lock, normalize_note, read_note_summaries, user_notes, write_notes
from services.storage_service import read_json_list
from utils.config import DATA_FILE
from utils.response import api_response
from utils.time import now_text


folder_bp = Blueprint("folders", __name__, url_prefix="/api/folders")


@folder_bp.route("", methods=["GET", "POST"])
@login_required_api
def folders_collection():
    try:
        folders = read_folders()
        notes = user_notes(read_note_summaries())
    except ValueError as exc:
        return api_response(False, str(exc), {}, 500)

    if request.method == "GET":
        note_counts = {}
        for note in notes:
            folder_id = str(note.get("folder_id") or "")
            if folder_id:
                note_counts[folder_id] = note_counts.get(folder_id, 0) + 1

        folders_with_counts = []
        for folder in user_folders(folders):
            folder_data = dict(folder)
            folder_data["note_count"] = note_counts.get(folder.get("id"), 0)
            folders_with_counts.append(folder_data)
        return api_response(True, "获取文件夹列表成功", {"folders": folders_with_counts})

    with _note_mutation_lock:
        folders = read_folders()
        folder, error = build_folder(request.get_json(silent=True) or {})
        if error:
            return api_response(False, error, {}, 400)
        folders.append(folder)
        write_folders(folders)
    return api_response(True, "文件夹创建成功", folder, 201)


@folder_bp.route("/<folder_id>", methods=["PUT", "DELETE"])
@login_required_api
def folder_detail(folder_id):
    with _note_mutation_lock:
        return _folder_detail_locked(folder_id)


def _folder_detail_locked(folder_id):
    try:
        folders = read_folders()
    except ValueError as exc:
        return api_response(False, str(exc), {}, 500)

    folder = find_user_folder(folders, folder_id)
    if not folder:
        return api_response(False, "未找到该文件夹", {}, 404)

    if request.method == "PUT":
        updated_folder, error = build_folder(request.get_json(silent=True) or {}, existing_folder=folder)
        if error:
            return api_response(False, error, {}, 400)

        updated_folders = [
            updated_folder if item.get("id") == folder_id and item.get("user_id") == current_user_id() else item
            for item in folders
        ]
        write_folders(updated_folders)
        return api_response(True, "文件夹重命名成功", updated_folder)

    try:
        notes = [normalize_note(item) for item in read_json_list(DATA_FILE, "笔记数据读取失败")]
    except ValueError as exc:
        return api_response(False, str(exc), {}, 500)

    moved_notes_count = 0
    updated_notes = []
    moved_note_ids = []
    for note in notes:
        if note.get("user_id") == current_user_id() and str(note.get("folder_id") or "") == folder_id:
            note = dict(note)
            note["folder_id"] = ""
            note["updated_at"] = now_text()
            moved_notes_count += 1
            moved_note_ids.append(note["id"])
        updated_notes.append(note)

    updated_folders = [
        item
        for item in folders
        if not (item.get("id") == folder_id and item.get("user_id") == current_user_id())
    ]
    write_notes(updated_notes, updated_note_ids=moved_note_ids)
    write_folders(updated_folders)
    return api_response(
        True,
        "文件夹已删除，相关笔记已移动到未分类",
        {"deleted_folder_id": folder_id, "moved_notes_count": moved_notes_count},
    )

