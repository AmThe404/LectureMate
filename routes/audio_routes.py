from flask import Blueprint, current_app, request

from services.auth_service import current_user_id, login_required_api
from services.audio_cleanup_service import _safe_file, candidates
from services.audio_file_lock import audio_file_lock
from services.transcribe_service import AudioDurationError, save_uploaded_audio
from utils.config import AUDIO_OUTPUT_FOLDER, DATA_FILE, MAX_AUDIO_DURATION_SECONDS, UPLOAD_FOLDER
from utils.file_utils import AudioConversionError, allowed_file
from utils.response import api_response


audio_bp = Blueprint("audio", __name__, url_prefix="/api/audio")


@audio_bp.route("/upload", methods=["POST"])
@login_required_api
def upload_audio():
    """Store a local recording without invoking any speech-recognition provider."""
    audio = request.files.get("audio") or request.files.get("file")
    if not audio or not audio.filename:
        return api_response(False, "请上传音频或视频文件", {}, 400)
    if not allowed_file(audio.filename):
        return api_response(False, "仅支持 mp3、wav、m4a、webm、ogg、mp4、aac、flac 格式", {}, 400)

    try:
        data = save_uploaded_audio(audio, user_id=current_user_id())
    except AudioDurationError as exc:
        return api_response(False, str(exc), {"code": "AUDIO_TOO_LONG", "max_duration": MAX_AUDIO_DURATION_SECONDS}, 400)
    except AudioConversionError as exc:
        return api_response(False, str(exc), {}, 500)
    except ValueError as exc:
        return api_response(False, str(exc), {}, 400)

    return api_response(True, "音频已上传，等待后续转写流程", data, 201)


@audio_bp.route("/cleanup-unused", methods=["GET", "POST"])
@login_required_api
def cleanup_unused_audio():
    user_id = str(current_user_id())
    try:
        available = candidates(user_id, UPLOAD_FOLDER, AUDIO_OUTPUT_FOLDER, DATA_FILE)
    except ValueError as exc:
        return api_response(False, str(exc), {}, 400)
    if request.method == "GET":
        categories = {}
        for item in available:
            group = categories.setdefault(item["category"], {"count": 0, "size": 0})
            group["count"] += 1
            group["size"] += item["size"]
        return api_response(True, "清理预览", {"files": available, "count": len(available), "size": sum(item["size"] for item in available), "categories": categories})

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list) or len(payload["files"]) > 10000:
        return api_response(False, "请先预览并确认清理文件", {}, 400)
    requested = payload["files"]
    if any(not isinstance(item, dict) for item in requested):
        return api_response(False, "清理文件无效", {}, 400)
    approved = {(item["category"], item["path"], item["size"], item["mtime_ns"], item["inode"])
                for item in requested if all(key in item for key in ("category", "path", "size", "mtime_ns", "inode"))
                and isinstance(item["category"], str) and isinstance(item["path"], str)
                and all(type(item[field]) is int for field in ("size", "mtime_ns", "inode"))}
    if len(approved) != len(requested):
        return api_response(False, "清理文件无效", {}, 400)
    deleted, failed = [], []
    for item in available:
        key = (item["category"], item["path"], item["size"], item["mtime_ns"], item["inode"])
        if key not in approved:
            continue
        root = UPLOAD_FOLDER if item["category"] == "upload" else AUDIO_OUTPUT_FOLDER
        path = root / item["path"]
        owner_root = root / "users" / user_id
        try:
            if _safe_file(path, owner_root) is None:
                continue
            with audio_file_lock(path, blocking=False) as idle:
                if not idle:
                    continue
                # Check references/task/manifest again while excluding readers.
                if item not in candidates(user_id, UPLOAD_FOLDER, AUDIO_OUTPUT_FOLDER, DATA_FILE):
                    continue
                info = _safe_file(path, owner_root)
                if info is None or (info.st_size, info.st_mtime_ns, info.st_ino) != (item["size"], item["mtime_ns"], item["inode"]):
                    continue
                path.unlink()
                deleted.append(item["path"])
        except (OSError, ValueError) as exc:
            failed.append(item["path"])
            current_app.logger.warning("Failed to clean unused audio file %s: %s", path, exc)
    data = {"cleanup_success": not failed, "deleted_count": len(deleted), "deleted_files": deleted, "skipped_count": len(requested) - len(deleted) - len(failed)}
    if failed:
        data["failed_files"] = failed
        return api_response(False, "部分未使用音频清理失败", data, 500)
    return api_response(True, f"已删除 {len(deleted)} 个未使用音频文件", data)
