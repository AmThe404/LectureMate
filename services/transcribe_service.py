import wave

from services.artifact_service import ArtifactAccessError, artifact_reference_for_path, owned_artifact_path
from services.audio_file_lock import audio_file_lock

from services.audio_service import AudioProcessingError, AudioService
from services.bcut_asr_service import BcutTranscriptionService
from utils.config import AUDIO_OUTPUT_FOLDER, MAX_AUDIO_DURATION_SECONDS, UPLOAD_FOLDER
from utils.file_utils import (
    AudioConversionError,
    delete_audio_file,
    normalize_audio_filename,
    output_audio_url_for,
    safe_original_filename,
    unique_upload_filename,
    user_audio_filename,
)


class AudioDurationError(ValueError):
    pass


def ensure_audio_duration(audio_path):
    try:
        with wave.open(str(audio_path), "rb") as audio_file:
            frame_rate = audio_file.getframerate()
            duration = audio_file.getnframes() / frame_rate if frame_rate else 0
    except wave.Error as exc:
        raise AudioDurationError("音频文件格式异常，请重新上传") from exc

    if MAX_AUDIO_DURATION_SECONDS > 0 and duration > MAX_AUDIO_DURATION_SECONDS:
        raise AudioDurationError(f"仅支持时长在{MAX_AUDIO_DURATION_SECONDS}秒以内的音频")
    return duration


def transcription_payload(result, audio_filename):
    """Expose transcription artifacts without duplicating them into a Note."""
    audio_url = output_audio_url_for(audio_filename)
    txt_name = result.txt_path.resolve().relative_to(AUDIO_OUTPUT_FOLDER.resolve()).as_posix()
    srt_name = result.srt_path.resolve().relative_to(AUDIO_OUTPUT_FOLDER.resolve()).as_posix()
    json_path = getattr(result, "json_path", result.txt_path.parent / "transcript.json")
    json_name = json_path.resolve().relative_to(AUDIO_OUTPUT_FOLDER.resolve()).as_posix()
    return {
        "transcript": result.text,
        "audio_filename": audio_filename,
        "audio_url": audio_url,
        "provider": "bcut",
        "provider_name": "BcutASR",
        "artifacts": {"transcript_txt": txt_name, "transcript_srt": srt_name, "transcript_json": json_name,
                      "timeline": "", "slides_index": ""},
        "transcript_txt_url": output_audio_url_for(txt_name),
        "transcript_srt_url": output_audio_url_for(srt_name),
        "transcript_segments": [
            {"text": segment["transcript"], "start": segment["start_time"] / 1000, "end": segment["end_time"] / 1000}
            for segment in result.utterances
        ],
        "raw": None,
    }


def saved_audio_payload(audio_filename, audio_url=None):
    audio_url = audio_url or output_audio_url_for(audio_filename)
    return {
        "audio_filename": audio_filename,
        "audio_url": audio_url,
    }


def _save_uploaded_audio(audio, user_id=None):
    original_name = safe_original_filename(audio.filename)
    saved_name = user_audio_filename(unique_upload_filename(original_name), user_id=user_id)
    saved_path = UPLOAD_FOLDER / saved_name
    saved_path.parent.mkdir(parents=True, exist_ok=True)
    audio.save(saved_path)
    if not saved_path.exists() or saved_path.stat().st_size == 0:
        delete_audio_file(user_id, saved_name)
        raise ValueError("音频文件保存失败")

    output_root = AUDIO_OUTPUT_FOLDER / "users" / str(user_id or "anonymous")
    with audio_file_lock(saved_path):
        try:
            wav_path = AudioService(output_dir=output_root).process_local_file(saved_path)
        except AudioProcessingError as exc:
            delete_audio_file(user_id, saved_name)
            raise AudioConversionError(str(exc)) from exc
        delete_audio_file(user_id, saved_name)
    try:
        ensure_audio_duration(wav_path)
    except AudioDurationError:
        wav_path.unlink(missing_ok=True)
        raise
    wav_name = wav_path.relative_to(AUDIO_OUTPUT_FOLDER).as_posix()
    return saved_audio_payload(wav_name, audio_url=f"/outputs/{wav_name}"), wav_path


def save_uploaded_audio(audio, user_id=None):
    """Normalize and retain a local upload without initializing an ASR model."""
    saved_audio, _wav_path = _save_uploaded_audio(audio, user_id=user_id)
    return saved_audio


def transcription_service_for(output_root=None):
    return BcutTranscriptionService()


def transcribe_uploaded_file(audio, user_id=None, transcription_service=None):
    """Normalize an upload and transcribe the exact Stage 2 WAV returned."""
    saved_audio, wav_path = _save_uploaded_audio(audio, user_id=user_id)
    wav_name = saved_audio["audio_filename"]
    with audio_file_lock(wav_path):
        service = transcription_service or transcription_service_for()
        result = service.transcribe_local_file(wav_path, output_dir=wav_path.parent)
    return transcription_payload(result, wav_name)


def existing_audio_path(audio_filename, user_id):
    try:
        audio_path = owned_artifact_path(UPLOAD_FOLDER, user_id, audio_filename)
        return artifact_reference_for_path(UPLOAD_FOLDER, user_id, audio_path), audio_path
    except ArtifactAccessError as exc:
        raise ValueError("音频文件信息无效") from exc


def stage2_audio_filename(audio_filename):
    """Normalize an output reference without treating it as an upload reference."""
    filename = str(audio_filename or "").strip().replace("\\", "/")
    if filename.startswith("/outputs/"):
        filename = filename[len("/outputs/") :]
    return normalize_audio_filename(filename)


def transcribe_existing_audio(audio_filename, user_id=None, transcription_service=None):
    """Transcribe a retained Stage 2 WAV, or normalize a legacy upload first."""
    try:
        output_path = owned_artifact_path(AUDIO_OUTPUT_FOLDER, user_id, audio_filename)
    except ArtifactAccessError:
        output_path = None
    if output_path:
        wav_path = output_path
        wav_name = artifact_reference_for_path(AUDIO_OUTPUT_FOLDER, user_id, wav_path)
        with audio_file_lock(wav_path):
            ensure_audio_duration(wav_path)
            service = transcription_service or transcription_service_for()
            result = service.transcribe_local_file(wav_path, output_dir=wav_path.parent)
        return transcription_payload(result, wav_name)
    else:
        _normalized_name, audio_path = existing_audio_path(audio_filename, user_id)
        output_root = AUDIO_OUTPUT_FOLDER / "users" / str(user_id or "anonymous")
        with audio_file_lock(audio_path):
            try:
                wav_path = AudioService(output_dir=output_root).process_local_file(audio_path)
            except AudioProcessingError as exc:
                raise AudioConversionError(str(exc)) from exc
        wav_name = wav_path.relative_to(AUDIO_OUTPUT_FOLDER).as_posix()

    with audio_file_lock(wav_path):
        ensure_audio_duration(wav_path)
        service = transcription_service or transcription_service_for()
        result = service.transcribe_local_file(wav_path, output_dir=wav_path.parent)
    return transcription_payload(result, wav_name)
