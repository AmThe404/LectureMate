"""Convert local media and freshly-resolved Look replay resources."""

import subprocess
import uuid
import wave
import logging
import os
import re
from pathlib import Path

from services.look_service import ReplayResource
from utils.config import AUDIO_FFMPEG_TIMEOUT, FFMPEG_BINARY


logger = logging.getLogger(__name__)
WINDOWS_WORK_PATH_LIMIT = 248


class AudioProcessingError(RuntimeError):
    """A safe error that never includes URLs, cookies, or FFmpeg command details."""


class AudioInputNotFoundError(AudioProcessingError):
    """The local media source does not exist or is not a regular file."""


class AudioOutputPathError(AudioProcessingError):
    """The requested output is outside this service's configured output root."""


class FFmpegNotFoundError(AudioProcessingError):
    """FFmpeg could not be started."""


class AudioConversionTimeoutError(AudioProcessingError):
    """FFmpeg did not finish within the configured timeout."""


class AudioConversionFailedError(AudioProcessingError):
    """FFmpeg did not produce a usable normalized WAV."""


class ReplayResourceExpiredError(AudioProcessingError):
    """The freshly obtained signed replay URL was rejected by the media server."""


class AudioService:
    """The sole media-to-WAV boundary; ASR consumes only its returned WAV paths."""

    def __init__(self, output_dir, ffmpeg_binary=FFMPEG_BINARY, timeout_seconds=AUDIO_FFMPEG_TIMEOUT):
        self.output_dir = Path(output_dir)
        self.ffmpeg_binary = str(ffmpeg_binary)
        self.timeout_seconds = int(timeout_seconds)

    def output_path(self, label="audio"):
        return self.output_dir / uuid.uuid4().hex / f"{label}.wav"

    def process_local_file(self, input_path, output_path=None):
        source = Path(input_path)
        if not source.exists() or not source.is_file():
            raise AudioInputNotFoundError("输入文件不存在")
        destination = self._contained_output_path(output_path) if output_path else self.output_path("audio")
        self._convert(self.build_local_command(source, destination), destination)
        return destination

    def process_local_mp3(self, input_path, output_path):
        """Extract Bcut-compatible audio from a local media file."""
        source = Path(input_path)
        if not source.exists() or not source.is_file():
            raise AudioInputNotFoundError("输入文件不存在")
        destination = self._contained_output_path(output_path)
        if destination.suffix.lower() != ".mp3":
            raise AudioOutputPathError("Bcut 临时音频必须为 MP3 文件")
        self._convert(
            self._base_command() + ["-i", str(source)] + self._mp3_output_options(destination), destination,
            temporary_name="audio.part.mp3",
        )
        return destination

    def process_replay(self, replay_resource, output_path=None):
        if not isinstance(replay_resource, ReplayResource) or not replay_resource.url:
            raise AudioProcessingError("回放资源无效")
        destination = self._contained_output_path(output_path) if output_path else self.output_path("audio")
        self._convert(self.build_replay_command(replay_resource, destination), destination, replay=True)
        return destination

    def process_replay_mp3(self, replay_resource, output_path):
        """Extract Bcut's required 16 kHz mono MP3 from a fresh replay URL."""
        if not isinstance(replay_resource, ReplayResource) or not replay_resource.url:
            raise AudioProcessingError("回放资源无效")
        destination = self._contained_output_path(output_path)
        if destination.suffix.lower() != ".mp3":
            raise AudioOutputPathError("Bcut 临时音频必须为 MP3 文件")
        self._convert(self.build_replay_mp3_command(replay_resource, destination), destination, replay=True,
                      temporary_name="audio.part.mp3")
        return destination

    def _contained_output_path(self, output_path):
        """Resolve an explicit destination without allowing output-root escape."""
        destination = Path(output_path)
        output_root = self.output_dir.resolve()
        resolved_destination = destination.resolve()
        try:
            resolved_destination.relative_to(output_root)
        except ValueError as exc:
            raise AudioOutputPathError("输出路径必须位于音频输出目录内") from exc
        return destination

    def build_local_command(self, source, destination):
        return self._base_command() + ["-i", str(source)] + self._output_options(destination)

    def build_replay_command(self, replay_resource, destination):
        return self._build_replay_command(replay_resource, destination, self._output_options(destination))

    def build_replay_mp3_command(self, replay_resource, destination):
        return self._build_replay_command(replay_resource, destination, self._mp3_output_options(destination))

    def _build_replay_command(self, replay_resource, destination, output_options):
        command = self._base_command()
        headers = {str(key): str(value) for key, value in (replay_resource.headers or {}).items()}
        user_agent = headers.pop("User-Agent", "")
        if user_agent:
            command.extend(["-user_agent", self._header_value(user_agent)])
        cookies = self._cookie_value(replay_resource.cookies or {})
        if cookies:
            command.extend(["-cookies", cookies])
        extra_headers = "".join(
            f"{key}: {self._header_value(value)}\r\n"
            for key, value in headers.items()
            if key and "\r" not in key and "\n" not in key
        )
        if extra_headers:
            command.extend(["-headers", extra_headers])
        return command + ["-i", replay_resource.url] + output_options

    def _base_command(self):
        return [self.ffmpeg_binary, "-y", "-hide_banner", "-loglevel", "error"]

    @staticmethod
    def _output_options(destination):
        return ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav", str(destination)]

    @staticmethod
    def _mp3_output_options(destination):
        return ["-vn", "-ac", "1", "-ar", "16000", "-acodec", "libmp3lame", "-q:a", "4", str(destination)]

    @staticmethod
    def _header_value(value):
        return str(value).replace("\r", "").replace("\n", "")

    def _cookie_value(self, cookies):
        if not isinstance(cookies, dict):
            return ""
        return "\n".join(
            f"{self._header_value(name)}={self._header_value(value)}; path=/"
            for name, value in cookies.items()
            if name
        )

    def _convert(self, command, destination, replay=False, temporary_name=None):
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(temporary_name) if temporary_name else destination.with_name(
            f".{destination.stem}.{uuid.uuid4().hex}{destination.suffix}"
        )
        self._validate_work_path(destination, "ffmpeg_destination")
        self._validate_work_path(temporary, "ffmpeg_temporary")
        command = [str(temporary) if str(value) == str(destination) else value for value in command]
        self._log_diagnostic("run_start", destination=destination, temporary=temporary, command=command)
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=self.timeout_seconds, check=False)
        except FileNotFoundError as exc:
            self._log_os_error("run_start", "subprocess", temporary, exc)
            self._remove_partial_output(temporary)
            raise FFmpegNotFoundError("未找到 FFmpeg，请安装 FFmpeg 或配置 FFMPEG_BINARY") from exc
        except OSError as exc:
            self._log_os_error("run_start", "subprocess", temporary, exc)
            self._remove_partial_output(temporary)
            raise AudioConversionFailedError("FFmpeg 无法启动") from exc
        except subprocess.TimeoutExpired as exc:
            self._log_diagnostic("run_timeout", destination=destination, temporary=temporary)
            self._remove_partial_output(temporary)
            raise AudioConversionTimeoutError("FFmpeg 音频转换超时") from exc
        self._log_diagnostic(
            "run_return", destination=destination, temporary=temporary, command=command,
            returncode=result.returncode, stderr=self._stderr_summary(result.stderr),
        )
        if result.returncode != 0:
            self._remove_partial_output(temporary)
            error_text = f"{result.stderr or ''}\n{result.stdout or ''}".lower()
            if replay and any(
                marker in error_text
                for marker in (
                    "401", "403", "forbidden", "unauthorized", "access denied",
                    "authentication failed", "expired", "expiration",
                )
            ):
                raise ReplayResourceExpiredError("回放资源已失效或无权访问，请重新获取回放后重试")
            raise AudioConversionFailedError("FFmpeg 音频转换失败")
        try:
            self._log_diagnostic("before_validation", destination=destination, temporary=temporary)
            self.inspect_wav(temporary) if destination.suffix.lower() == ".wav" else self.inspect_mp3(temporary)
        except AudioProcessingError:
            self._remove_partial_output(temporary)
            raise
        try:
            self._log_diagnostic("before_replace", destination=destination, temporary=temporary)
            temporary.replace(destination)
        except OSError as exc:
            self._log_os_error("replace", "temporary.replace", temporary, exc, destination=destination)
            self._remove_partial_output(temporary)
            raise AudioConversionFailedError("FFmpeg 音频转换失败") from exc
        self._log_diagnostic("replace_success", destination=destination, temporary=temporary)

    def _remove_partial_output(self, destination):
        try:
            Path(destination).unlink(missing_ok=True)
        except OSError as exc:
            self._log_os_error("cleanup", "unlink", destination, exc)
        else:
            self._log_diagnostic("cleanup", destination=destination)

    @staticmethod
    def inspect_wav(path):
        output = Path(path)
        if not output.exists() or output.stat().st_size == 0:
            raise AudioConversionFailedError("FFmpeg 音频转换失败：未生成有效 WAV 文件")
        try:
            with wave.open(str(output), "rb") as audio:
                details = {
                    "codec": "pcm_s16le" if audio.getsampwidth() == 2 and audio.getcomptype() == "NONE" else "unknown",
                    "sample_rate": audio.getframerate(),
                    "channels": audio.getnchannels(),
                    "duration_seconds": audio.getnframes() / audio.getframerate() if audio.getframerate() else 0,
                }
        except (OSError, EOFError, wave.Error) as exc:
            raise AudioConversionFailedError("FFmpeg 音频转换失败：输出不是有效 WAV 文件") from exc
        if details["codec"] != "pcm_s16le" or details["sample_rate"] != 16000 or details["channels"] != 1:
            raise AudioConversionFailedError("FFmpeg 音频转换失败：输出格式不符合 16 kHz 单声道 PCM WAV")
        return details

    def inspect_mp3(self, path):
        output = Path(path)
        state = self._file_state(output, "mp3_validation")
        if not state["exists"]:
            self._log_diagnostic("mp3_validation", temporary=output, validation="missing")
            raise AudioConversionFailedError("FFmpeg 音频转换失败：未生成有效 MP3 文件")
        if state["size"] == 0:
            self._log_diagnostic("mp3_validation", temporary=output, validation="zero_size")
            raise AudioConversionFailedError("FFmpeg 音频转换失败：未生成有效 MP3 文件")
        try:
            probe = subprocess.run(
                [self.ffmpeg_binary, "-v", "error", "-i", str(output), "-t", "0.1", "-f", "null", "-"],
                capture_output=True, text=True, timeout=min(self.timeout_seconds, 30), check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._log_os_error("mp3_validation", "media_probe", output, exc)
            raise AudioConversionFailedError("FFmpeg 音频转换失败：MP3 媒体校验失败") from exc
        if probe.returncode != 0:
            self._log_diagnostic("mp3_validation", temporary=output, validation="media_probe_failed", returncode=probe.returncode, stderr=self._stderr_summary(probe.stderr))
            raise AudioConversionFailedError("FFmpeg 音频转换失败：MP3 媒体校验失败")
        self._log_diagnostic("mp3_validation", temporary=output, validation="valid")
        return {"format": "mp3"}

    def probe_media_duration(self, path):
        """Return the container duration in seconds, or None when undetectable.

        ASR coverage checks need an independent media duration; the last
        recognized utterance is not a duration source. Probing only reads the
        container header, so long recordings stay cheap to inspect.
        """
        output = Path(path)
        state = self._file_state(output, "media_duration_probe")
        if not state["exists"] or not state["size"]:
            return None
        try:
            result = subprocess.run(
                [self.ffmpeg_binary, "-hide_banner", "-i", str(output)],
                capture_output=True, text=True, timeout=min(self.timeout_seconds, 30), check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._log_os_error("media_duration_probe", "subprocess", output, exc)
            return None
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr or "")
        if not match:
            self._log_diagnostic("media_duration_unavailable", temporary=output)
            return None
        hours, minutes, seconds = (float(part) for part in match.groups())
        duration = hours * 3600 + minutes * 60 + seconds
        self._log_diagnostic("media_duration", temporary=output, duration_seconds=round(duration, 3))
        return duration

    @staticmethod
    def _stderr_summary(value):
        text = str(value or "")[-4096:]
        text = re.sub(r"https?://[^\s'\"]+", "<redacted-url>", text)
        return re.sub(r"(?im)^.*(?:authorization|cookie)\s*[:=].*$", "<redacted-header>", text)

    def _file_state(self, path, operation):
        output = Path(path)
        try:
            details = output.stat()
        except FileNotFoundError as exc:
            logger.warning(
                "ffmpeg_diagnostic event=%s details=%s", operation,
                {"operation": "stat", "path": str(output), "exception": type(exc).__name__,
                 "errno": getattr(exc, "errno", None), "winerror": getattr(exc, "winerror", None)},
            )
            return {"exists": False, "is_file": False, "size": None}
        except OSError as exc:
            logger.warning(
                "ffmpeg_diagnostic event=%s details=%s", operation,
                {"operation": "stat", "path": str(output), "exception": type(exc).__name__,
                 "errno": getattr(exc, "errno", None), "winerror": getattr(exc, "winerror", None)},
            )
            return {"exists": False, "is_file": False, "size": None}
        return {"exists": True, "is_file": output.is_file(), "size": details.st_size}

    def _log_diagnostic(self, event, *, destination=None, temporary=None, command=None, **details):
        paths = {}
        for name, value in (("destination", destination), ("temporary", temporary)):
            if value is None:
                continue
            path = Path(value)
            paths[name] = str(path)
            paths[f"{name}_resolved"] = str(path.resolve())
            paths[f"{name}_path_length"] = len(paths[f"{name}_resolved"])
            paths[f"{name}_state"] = self._file_state(path, event)
        if temporary is not None:
            parent = Path(temporary).parent
            paths["temporary_parent"] = str(parent)
            paths["temporary_parent_exists"] = parent.exists()
        if command:
            def option_value(option):
                return command[command.index(option) + 1] if option in command and command.index(option) + 1 < len(command) else ""
            details["command_summary"] = {
                "executable": str(command[0]), "audio_codec": option_value("-acodec"),
                "sample_rate": option_value("-ar"), "channels": option_value("-ac"),
            }
        logger.warning("ffmpeg_diagnostic event=%s details=%s", event, {**paths, **details})

    def _log_os_error(self, event, operation, path, exc, *, destination=None):
        self._log_diagnostic(
            event, destination=destination, temporary=path,
            operation=operation, exception=type(exc).__name__, errno=getattr(exc, "errno", None),
            winerror=getattr(exc, "winerror", None),
        )

    def _validate_work_path(self, path, operation):
        resolved = str(Path(path).resolve())
        if os.name == "nt" and len(resolved) >= WINDOWS_WORK_PATH_LIMIT:
            self._log_diagnostic("work_path_too_long", temporary=path, operation=operation, stage="audio")
            raise AudioOutputPathError("处理工作路径过长，请缩短数据存储位置后重试")
