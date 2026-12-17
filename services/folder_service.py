import uuid

from services.auth_service import current_user_id, current_username
from services.storage_service import read_json_list, write_json_list
from utils.config import FOLDERS_FILE
from utils.time import now_text


def normalize_folder(folder):
    folder = dict(folder or {})
    return {
        "id": str(folder.get("id") or ""),
        "name": str(folder.get("name") or ""),
        "user_id": str(folder.get("user_id") or ""),
        "username": str(folder.get("username") or ""),
        "created_at": str(folder.get("created_at") or ""),
        "updated_at": str(folder.get("updated_at") or ""),
    }


def read_folders():
    return [
        normalize_folder(folder)
        for folder in read_json_list(FOLDERS_FILE, "文件夹数据读取失败")
    ]


def write_folders(folders):
    write_json_list(FOLDERS_FILE, [normalize_folder(folder) for folder in folders])


def user_folders(folders):
    user_id = current_user_id()
    return [folder for folder in folders if folder.get("user_id") == user_id]


def find_user_folder(folders, folder_id):
    folder_id = str(folder_id or "")
    if not folder_id:
        return None
    return next(
        (
            folder
            for folder in folders
            if folder.get("id") == folder_id and folder.get("user_id") == current_user_id()
        ),
        None,
    )


def folder_name_exists(folders, name, exclude_id=None):
    normalized_name = str(name or "").strip().lower()
    return any(
        folder.get("name", "").strip().lower() == normalized_name
        and folder.get("user_id") == current_user_id()
        and folder.get("id") != exclude_id
        for folder in folders
    )


def validate_folder_id(folder_id):
    folder_id = str(folder_id or "").strip()
    if not folder_id or folder_id == "uncategorized":
        return "", None

    folders = read_folders()
    if not find_user_folder(folders, folder_id):
        return None, "所属文件夹不存在"
    return folder_id, None


def build_folder(payload, existing_folder=None):
    name = str((payload or {}).get("name", "")).strip()

    if not name:
        return None, "文件夹名称不能为空"
    if len(name) > 30:
        return None, "文件夹名称不能超过30个字符"

    folders = read_folders()
    exclude_id = existing_folder.get("id") if existing_folder else None
    if folder_name_exists(folders, name, exclude_id=exclude_id):
        return None, "文件夹名称已存在"

    current_time = now_text()
    if existing_folder:
        folder = {
            "id": existing_folder.get("id", ""),
            "name": name,
            "user_id": existing_folder.get("user_id", ""),
            "username": existing_folder.get("username", ""),
            "created_at": existing_folder.get("created_at", ""),
            "updated_at": current_time,
        }
    else:
        folder = {
            "id": str(uuid.uuid4()),
            "name": name,
            "user_id": current_user_id(),
            "username": current_username(),
            "created_at": current_time,
            "updated_at": current_time,
        }
    return normalize_folder(folder), None
