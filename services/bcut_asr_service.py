"""BcutASR transcription for Look and local media entry points."""

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import time

import requests

from services.audio_service import AudioService
from services.storage_service import atomic_write_json, atomic_write_text
from services.processing_diagnostics import http_status, log_processing_event
from utils.config import BCUT_ASR_POLL_INTERVAL_SECONDS, BCUT_ASR_POLL_LIMIT, BCUT_ASR_RETRIES


API_BASE_URL = "https://member.bilibili.com/x/bcut/rubick-interface"
API_REQ_UPLOAD = f"{API_BASE_URL}/resource/create"
API_COMMIT_UPLOAD = f"{API_BASE_URL}/resource/create/complete"
API_CREATE_TASK = f"{API_BASE_URL}/task"
API_QUERY_RESULT = f"{API_BASE_URL}/task/result"
# A recognition that ends far before the extracted audio ends is incomplete;
# short recordings stay exempt so legitimate brief clips are never rejected.
ASR_COVERAGE_MIN_AUDIO_SECONDS = 60.0
ASR_COVERAGE_MIN_RATIO = 0.5
logger = logging.getLogger(__name__)
BCUT_HEADERS = {
    "User-Agent": "Bilibili/1.0.0 (https://www.bilibili.com)",
    "Content-Type": "application/json",
}


class BcutASRError(RuntimeError):
    """A safe, actionable cloud ASR failure."""


@dataclass(frozen=True)
class BcutTranscriptionResult:
    text: str
    srt_content: str
    utterances: list


@dataclass(frozen=True)
class TranscriptArtifacts:
    text: str
    utterances: list
    txt_path: Path
    srt_path: Path
    json_path: Path


def srt_timestamp(milliseconds):
    value = int(milliseconds)
    hours, value = divmod(max(0, value), 3_600_000)
    minutes, value = divmod(value, 60_000)
    seconds, millis = divmod(value, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


class BcutASRClient:
    """Small client adapted from Look-Tongji-Notes' verified Bcut workflow."""

    def __init__(self, session=None, poll_interval_seconds=BCUT_ASR_POLL_INTERVAL_SECONDS, poll_limit=BCUT_ASR_POLL_LIMIT):
        self.session = session or requests.Session()
        self.session.headers.update(BCUT_HEADERS)
        self.poll_interval_seconds = max(0, float(poll_interval_seconds))
        self.poll_limit = max(1, int(poll_limit))

    def transcribe_file(self, audio_path):
        path = Path(audio_path)
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise BcutASRError("无法读取临时转写音频") from exc
        if not payload:
            raise BcutASRError("临时转写音频为空")

        try:
            upload = self._data(self.session.post(
                API_REQ_UPLOAD,
                data=json.dumps({"type": 2, "name": "audio.mp3", "size": len(payload), "ResourceFileType": "mp3", "model_id": "8"}),
                timeout=30,
            ))
            upload_urls = upload.get("upload_urls") or []
            per_size = int(upload.get("per_size") or 0)
            if not upload_urls or per_size < 1:
                raise ValueError("missing upload parts")
            etags = []
            for index, upload_url in enumerate(upload_urls):
                response = self.session.put(str(upload_url), data=payload[index * per_size:(index + 1) * per_size], timeout=120)
                response.raise_for_status()
                if response.headers.get("Etag"):
                    etags.append(response.headers["Etag"])

            committed = self._data(self.session.post(
                API_COMMIT_UPLOAD,
                data=json.dumps({
                    "InBossKey": upload["in_boss_key"], "ResourceId": upload["resource_id"],
                    "Etags": ",".join(etags), "UploadId": upload["upload_id"], "model_id": "8",
                }),
                timeout=30,
            ))
            task = self._data(self.session.post(
                API_CREATE_TASK, json={"resource": committed["download_url"], "model_id": "8"}, timeout=30,
            ))
            task_id = task["task_id"]
        except (KeyError, TypeError, ValueError, requests.RequestException) as exc:
            raise BcutASRError("BcutASR 上传或建任务失败") from exc

        for poll_attempt in range(1, self.poll_limit + 1):
            poll_response = None
            try:
                poll_response = self.session.get(
                    API_QUERY_RESULT, params={"model_id": 7, "task_id": task_id}, timeout=30,
                )
                status = self._data(poll_response)
                state = int(status.get("state"))
            except (TypeError, ValueError, requests.RequestException) as exc:
                api_code = None
                data_type = None
                if poll_response is None:
                    poll_response = getattr(exc, "response", None)
                if poll_response is not None:
                    try:
                        body = poll_response.json()
                        if isinstance(body, dict):
                            code = body.get("code")
                            api_code = code if isinstance(code, int) and not isinstance(code, bool) else None
                            data_type = type(body.get("data")).__name__
                    except (TypeError, ValueError, requests.RequestException):
                        pass
                metadata = {"request_stage": "poll_result", "http_status": http_status(poll_response) if poll_response is not None else http_status(exc),
                            "api_code": api_code, "data_type": data_type, "poll_attempt": poll_attempt,
                            "poll_limit": self.poll_limit, "error_type": type(exc).__name__}
                # Keep the module warning for local callers; persist the same safe
                # metadata and exception chain in the task-scoped diagnostics too.
                logger.warning("bcut_poll_failed %s", " ".join(f"{key}={value}" for key, value in metadata.items()))
                log_processing_event("bcut_poll_failed", stage="asr", error=exc, **metadata)
                raise BcutASRError("BcutASR 查询任务失败") from exc
            if state == 4:
                return self._parse_result(status.get("result"))
            if state in {-1, 5}:
                error = BcutASRError("BcutASR 任务处理失败")
                log_processing_event("bcut_poll_failed", stage="asr", request_stage="poll_result",
                                     http_status=http_status(poll_response), remote_state=state,
                                     poll_attempt=poll_attempt, poll_limit=self.poll_limit, error=error)
                raise error
            time.sleep(self.poll_interval_seconds)
        error = BcutASRError("BcutASR 任务等待超时")
        error.task_error = {"code": "ASR_TIMEOUT"}
        log_processing_event("bcut_poll_exhausted", stage="asr", request_stage="poll_result",
                             poll_attempt=self.poll_limit, poll_limit=self.poll_limit, error=error)
        raise error

    @staticmethod
    def _data(response):
        if response is None:
            raise ValueError("missing API response")
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
            raise ValueError("invalid API response")
        return data["data"]

    @staticmethod
    def _parse_result(raw_result):
        try:
            data = json.loads(raw_result) if isinstance(raw_result, str) else raw_result
        except json.JSONDecodeError as exc:
            raise BcutASRError("BcutASR 返回的字幕格式无效") from exc
        utterances = data.get("utterances") if isinstance(data, dict) else None
        if not isinstance(utterances, list):
            raise BcutASRError("BcutASR 未返回字幕片段")
        normalized = []
        for item in utterances:
            if not isinstance(item, dict):
                continue
            text = str(item.get("transcript") or "").strip()
            try:
                start, end = int(item.get("start_time")), int(item.get("end_time"))
            except (TypeError, ValueError):
                continue
            if text and start >= 0 and end > start:
                normalized.append({"start_time": start, "end_time": end, "transcript": text})
        normalized.sort(key=lambda item: (item["start_time"], item["end_time"]))
        if not normalized:
            raise BcutASRError("BcutASR 未返回有效字幕")
        srt = "\n\n".join(
            f"{index}\n{srt_timestamp(item['start_time'])} --> {srt_timestamp(item['end_time'])}\n{item['transcript']}"
            for index, item in enumerate(normalized, 1)
        ) + "\n"
        return BcutTranscriptionResult("\n".join(item["transcript"] for item in normalized), srt, normalized)


class BcutTranscriptionService:
    """Replay-to-artifacts orchestrator with one bounded Bcut retry loop."""

    def __init__(self, audio_service=None, asr_client=None, retries=BCUT_ASR_RETRIES):
        self.audio_service = audio_service or AudioService
        self.asr_client = asr_client or BcutASRClient()
        self.retries = max(1, int(retries))

    def transcribe_replay(self, replay_resource, output_dir, metadata=None, stage_reporter=None):
        output = Path(output_dir)
        temp_path = output / "temp" / "audio.mp3"
        output.mkdir(parents=True, exist_ok=True)
        try:
            if isinstance(self.audio_service, type):
                audio_service = self.audio_service(output_dir=output)
            else:
                audio_service = self.audio_service
            if stage_reporter:
                stage_reporter("audio")
            audio_service.process_replay_mp3(replay_resource, temp_path)
            audio_duration = audio_service.probe_media_duration(temp_path)
            last_error = None
            for attempt in range(self.retries):
                try:
                    if stage_reporter:
                        stage_reporter("asr")
                    result = self.asr_client.transcribe_file(temp_path)
                    return self._write_artifacts(output, self._validated_result(result, audio_duration), metadata, audio_duration)
                except BcutASRError as exc:
                    last_error = exc
                    log_processing_event("bcut_attempt_failed", stage="asr", request_stage="transcribe_file",
                                         retry_attempt=attempt + 1, retry_limit=self.retries, error=exc)
                    if attempt + 1 < self.retries:
                        time.sleep(2 ** attempt)
            raise last_error
        finally:
            temp_path.unlink(missing_ok=True)
            try:
                temp_path.parent.rmdir()
            except OSError:
                pass

    def transcribe_local_file(self, input_path, output_dir, metadata=None):
        """Convert retained local media once, then reuse the verified Bcut flow."""
        output = Path(output_dir)
        temp_path = output / "temp" / "audio.mp3"
        output.mkdir(parents=True, exist_ok=True)
        try:
            audio_service = self.audio_service(output_dir=output) if isinstance(self.audio_service, type) else self.audio_service
            audio_service.process_local_mp3(input_path, temp_path)
            audio_duration = audio_service.probe_media_duration(temp_path)
            last_error = None
            for attempt in range(self.retries):
                try:
                    return self._write_artifacts(
                        output, self._validated_result(self.asr_client.transcribe_file(temp_path), audio_duration),
                        metadata, audio_duration,
                    )
                except BcutASRError as exc:
                    last_error = exc
                    log_processing_event("bcut_attempt_failed", stage="asr", request_stage="transcribe_file",
                                         retry_attempt=attempt + 1, retry_limit=self.retries, error=exc)
                    if attempt + 1 < self.retries:
                        time.sleep(2 ** attempt)
            raise last_error
        finally:
            temp_path.unlink(missing_ok=True)
            try:
                temp_path.parent.rmdir()
            except OSError:
                pass

    @staticmethod
    def _validated_result(result, audio_duration):
        """Reject a recognition that ends far before the extracted audio ends.

        ``duration`` in the transcript metadata is the last recognized end
        time, not media length, so coverage needs the independently probed
        audio duration. Short recordings are exempt from the ratio check.
        """
        if audio_duration is None or audio_duration < ASR_COVERAGE_MIN_AUDIO_SECONDS:
            return result
        recognized_end = max((item["end_time"] for item in result.utterances), default=0) / 1000
        if recognized_end >= audio_duration * ASR_COVERAGE_MIN_RATIO:
            return result
        error = BcutASRError("转写结果远短于音频时长，请重试转写")
        error.task_error = {"code": "ASR_COVERAGE_INCOMPLETE"}
        log_processing_event(
            "asr_coverage_rejected", stage="asr", request_stage="transcribe_file",
            audio_duration_seconds=round(audio_duration, 3),
            recognized_until_seconds=round(recognized_end, 3),
            utterance_count=len(result.utterances), error=error,
        )
        raise error

    @staticmethod
    def _write_artifacts(output, result, metadata, audio_duration=None):
        txt_path, srt_path, json_path = output / "transcript.txt", output / "transcript.srt", output / "transcript.json"
        atomic_write_text(txt_path, result.text.strip() + "\n")
        atomic_write_text(srt_path, result.srt_content)
        payload = dict(metadata or {})
        payload.update({"duration": max(item["end_time"] for item in result.utterances), "utterances": result.utterances})
        if audio_duration is not None:
            payload["audio_duration_seconds"] = round(float(audio_duration), 3)
        atomic_write_json(json_path, payload)
        log_processing_event(
            "asr_artifacts_ready", stage="asr",
            duration=payload["duration"],
            audio_duration_seconds=payload.get("audio_duration_seconds"),
            utterance_count=len(result.utterances),
        )
        return TranscriptArtifacts(result.text, result.utterances, txt_path, srt_path, json_path)
