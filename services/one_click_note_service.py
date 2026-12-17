from services import ai_service
from services.note_service import create_note, normalize_tags


DEFAULT_NOTE_TITLE = "未命名笔记"
EMPTY_NOTE_MESSAGE = "暂无可保存的笔记内容"


TEXT_KEYS = ("content", "transcript", "current_text", "recognized_text", "text")
AUDIO_KEYS = (
    "audio_file",
    "audio_filename",
    "source_audio",
    "audio_file_name",
    "filename",
)


def first_text(payload, transcription=None):
    payload = payload or {}
    for key in TEXT_KEYS:
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    if transcription:
        return str(transcription.get("transcript") or "").strip()
    return ""


def first_audio_filename(payload, transcription=None):
    payload = payload or {}
    for key in AUDIO_KEYS:
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    if transcription:
        return str(
            transcription.get("audio_file")
            or transcription.get("audio_filename")
            or transcription.get("source_audio")
            or ""
        ).strip()
    return ""


def transcription_value(payload, transcription, key, default=""):
    if transcription and key in transcription:
        return transcription.get(key)
    return (payload or {}).get(key, default)


def safe_metadata(content):
    try:
        metadata = ai_service.generate_metadata(content)
    except Exception as exc:
        return {"title": DEFAULT_NOTE_TITLE, "tags": []}, str(exc)

    title = str(metadata.get("title") or "").strip() or DEFAULT_NOTE_TITLE
    tags = normalize_tags(metadata.get("tags", []))
    return {"title": title, "tags": tags}, None


def response_data(note, parsed_command=None, transcription=None, metadata_error=None):
    data = {
        "note_id": note.get("id"),
        "id": note.get("id"),
        "note": note,
        "title": note.get("title"),
        "tags": note.get("tags", []),
        "audio_file": note.get("audio_filename") or "",
        "created_at": note.get("created_at"),
        "next_action": "open_note_detail",
        "redirect_url": f"/notes?view={note.get('id')}",
        "detail_url": f"/notes?view={note.get('id')}",
        "toast": "笔记保存成功",
        "metadata_generated": metadata_error is None,
    }
    if parsed_command:
        data["parsed_command"] = parsed_command
    if transcription:
        data["transcription"] = {key: value for key, value in transcription.items() if key != "raw"}
    if metadata_error:
        data["metadata_error"] = metadata_error
    return data


def save_one_click_note(payload=None, parsed_command=None, transcription=None, *, creation_id=None,
                        require_metadata=False):
    payload = payload or {}
    content = first_text(payload, transcription=transcription)
    if not content:
        data = {}
        if parsed_command:
            data["parsed_command"] = parsed_command
        return {
            "success": False,
            "message": EMPTY_NOTE_MESSAGE,
            "data": data,
            "status_code": 400,
        }

    metadata, metadata_error = safe_metadata(content)
    if metadata_error and require_metadata:
        return {"success": False, "message": "标题和标签生成失败，请检查模型连接后重试；转写结果已保留",
                "data": {"code": "AUDIO_METADATA_FAILED"}, "status_code": 502}
    audio_filename = first_audio_filename(payload, transcription=transcription)
    create_options = {"creation_id": creation_id} if creation_id is not None else {}
    note, error = create_note(
        {
            "title": metadata["title"],
            "content": content,
            "tags": metadata["tags"],
            "audio_filename": audio_filename,
            "artifacts": transcription_value(payload, transcription, "artifacts", {}),
            "folder_id": payload.get("folder_id") or "",
        },
        **create_options,
    )
    if error:
        data = {}
        if parsed_command:
            data["parsed_command"] = parsed_command
        return {"success": False, "message": error, "data": data, "status_code": 400}

    return {
        "success": True,
        "message": "笔记保存成功",
        "data": response_data(
            note,
            parsed_command=parsed_command,
            transcription=transcription,
            metadata_error=metadata_error,
        ),
        "status_code": 201,
    }
