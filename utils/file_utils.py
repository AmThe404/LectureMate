import subprocess
import uuid
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlparse

from flask import current_app
from werkzeug.utils import secure_filename

from services.artifact_service import delete_owned_artifact
from utils.config import ALLOWED_EXTENSIONS, AUDIO_OUTPUT_FOLDER, FFMPEG_BINARY, UPLOAD_FOLDER


class AudioConversionError(Exception):
    """Raised when FFmpeg cannot convert an uploaded audio file."""


def audio_url_for(filename):
    filename = str(filename or "").strip()
    if not filename:
        return ""
    return f"/uploads/{quote(filename, safe='/')}"


def output_audio_url_for(filename):
    filename = str(filename or "").strip()
    return f"/outputs/{quote(filename, safe='/')}" if filename else ""


def normalize_audio_filename(filename):
    filename = unquote(str(filename or "")).strip().replace("\\", "/")
    if filename.startswith("/uploads/"):
        filename = filename[len("/uploads/") :]
    if not filename or filename == "browser_voice_input":
        return filename

    path = PurePosixPath(filename)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        return ""
    return path.as_posix()


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def safe_original_filename(filename):
    safe_name = secure_filename(filename or "")
    return safe_name or "recording.webm"


def unique_upload_filename(original_name):
    return f"{uuid.uuid4().hex}_{safe_original_filename(original_name)}"


def wav_filename_for(source_name):
    source_path = Path(source_name)
    stem = secure_filename(source_path.stem) or "recording"
    return f"{uuid.uuid4().hex}_{stem}.wav"


def user_audio_filename(filename, user_id=None):
    if not user_id:
        return filename
    return (PurePosixPath("users") / user_id / filename).as_posix()


def ffmpeg_command():
    return FFMPEG_BINARY


def convert_audio_to_wav(source_path, wav_path):
    try:
        from services.audio_service import AudioProcessingError, AudioService

        AudioService(output_dir=Path(wav_path).parent).process_local_file(source_path, wav_path)
    except AudioProcessingError as exc:
        raise AudioConversionError(str(exc)) from exc


def delete_audio_file(owner_user_id, filename):
    return delete_owned_artifact(UPLOAD_FOLDER, owner_user_id, filename)


def delete_output_artifacts(owner_user_id, *filenames):
    return sum(delete_owned_artifact(AUDIO_OUTPUT_FOLDER, owner_user_id, filename) for filename in set(filenames) if filename)


def audio_filename_from_reference(value):
    text = str(value or "").strip()
    if not text or text == "browser_voice_input":
        return ""

    parsed = urlparse(text)
    path = unquote(parsed.path or text).replace("\\", "/")
    for prefix in ("/uploads/", "/outputs/"):
        if prefix in path:
            path = path.rsplit(prefix, 1)[1]
            break
    return normalize_audio_filename(path.lstrip("/"))


def upload_audio_files():
    if not UPLOAD_FOLDER.exists():
        return []
    return [item for item in UPLOAD_FOLDER.rglob("*") if item.is_file() and allowed_file(item.name)]
