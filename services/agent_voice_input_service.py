"""Transcribe an Agent recording without retaining audio artifacts."""

import tempfile
from pathlib import Path

from services.audio_service import AudioService
from services.bcut_asr_service import BcutTranscriptionService
from services.transcribe_service import AudioDurationError, ensure_audio_duration
from utils.config import MAX_AGENT_INPUT_CHARACTERS, MAX_AUDIO_SIZE
from utils.file_utils import allowed_file


class AgentAudioError(ValueError):
    pass


def transcribe_agent_audio(audio):
    if not audio or not audio.filename or not allowed_file(audio.filename):
        raise AgentAudioError("请上传支持的录音格式")
    extension = Path(audio.filename).suffix.lower()
    with tempfile.TemporaryDirectory(prefix="lecture-agent-voice-") as directory:
        root = Path(directory)
        source = root / f"upload{extension}"
        content = audio.read(MAX_AUDIO_SIZE + 1)
        if not content or len(content) > MAX_AUDIO_SIZE:
            raise AgentAudioError(f"录音为空或超过 {MAX_AUDIO_SIZE // (1024 * 1024)} MiB")
        source.write_bytes(content)
        wav_path = AudioService(output_dir=root).process_local_file(source, root / "recording.wav")
        try:
            duration = ensure_audio_duration(wav_path)
        except AudioDurationError as exc:
            raise AgentAudioError(str(exc)) from exc
        except OSError as exc:
            raise AgentAudioError("录音格式无效") from exc
        if duration <= 0:
            raise AgentAudioError("录音为空")
        result = BcutTranscriptionService().transcribe_local_file(wav_path, output_dir=root)
        text = str(result.text or "").strip()
        if not text:
            raise AgentAudioError("识别结果为空，请重新录制")
        if len(text) > MAX_AGENT_INPUT_CHARACTERS:
            raise AgentAudioError(f"识别文字超过 {MAX_AGENT_INPUT_CHARACTERS} 字符，请缩短录音")
        return text
