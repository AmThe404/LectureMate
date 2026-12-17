from flask import Blueprint, request

from services.auth_service import current_user_id, login_required_api
from services.transcribe_service import (
    AudioDurationError,
    transcribe_existing_audio,
    transcribe_uploaded_file,
)
from services.bcut_asr_service import BcutASRError
from utils.config import MAX_AUDIO_DURATION_SECONDS
from utils.file_utils import AudioConversionError, allowed_file
from utils.response import api_response


transcribe_bp = Blueprint("transcribe", __name__, url_prefix="/api")


@transcribe_bp.route("/transcribe", methods=["POST"])
@login_required_api
def transcribe_audio():
    audio = request.files.get("audio")
    if not audio or not audio.filename:
        return api_response(False, "请上传音频文件", {}, 400)

    if not allowed_file(audio.filename):
        return api_response(False, "仅支持 mp3、wav、m4a、webm、ogg、mp4、aac、flac 格式", {}, 400)

    try:
        data = transcribe_uploaded_file(audio, user_id=current_user_id())
    except AudioDurationError as exc:
        return api_response(False, str(exc), {"code": "AUDIO_TOO_LONG", "max_duration": MAX_AUDIO_DURATION_SECONDS}, 400)
    except ValueError as exc:
        return api_response(False, str(exc), {}, 400)
    except AudioConversionError as exc:
        return api_response(False, str(exc), {}, 500)
    except BcutASRError as exc:
        return api_response(False, str(exc) or "转写服务暂不可用", {"code": "TRANSCRIPTION_UNAVAILABLE"}, 503)

    data.pop("raw", None)
    return api_response(True, "转写成功", data)


@transcribe_bp.route("/transcribe/existing", methods=["POST"])
@login_required_api
def transcribe_existing():
    payload = request.get_json(silent=True) or {}
    audio_filename = payload.get("audio_filename") or payload.get("audio_file")
    if not audio_filename:
        return api_response(False, "请提供标准 WAV 文件", {}, 400)

    try:
        data = transcribe_existing_audio(audio_filename, user_id=current_user_id())
    except AudioDurationError as exc:
        return api_response(False, str(exc), {"code": "AUDIO_TOO_LONG", "max_duration": MAX_AUDIO_DURATION_SECONDS}, 400)
    except ValueError as exc:
        return api_response(False, str(exc), {}, 400)
    except AudioConversionError as exc:
        return api_response(False, str(exc), {}, 500)
    except BcutASRError as exc:
        return api_response(False, str(exc) or "转写服务暂不可用", {"code": "TRANSCRIPTION_UNAVAILABLE"}, 503)

    data.pop("raw", None)
    return api_response(True, "转写成功", data)

