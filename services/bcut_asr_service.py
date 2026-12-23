"""BcutASR transcription for Look and local media entry points."""

from dataclasses import dataclass
import datetime
from email.utils import parsedate_to_datetime
import hashlib
import inspect
import json
import logging
import re
from pathlib import Path
import time

import requests

from services.audio_service import (
    AudioConversionFailedError,
    AudioConversionTimeoutError,
    AudioProcessingError,
    AudioService,
    ReplayResourceExpiredError,
)
from services.lecture_recovery_service import (
    normalize_identity,
    read_recovery,
    validated_audio_recovery,
    write_recovery,
)
from services.storage_service import atomic_write_json, atomic_write_text
from services.processing_diagnostics import http_status, log_processing_event
from utils.config import (
    AUDIO_EXTRACT_BACKOFF_SECONDS,
    AUDIO_EXTRACT_RETRIES,
    BCUT_ASR_ACCESS_RESTRICTED_RETRY_DELAYS_SECONDS,
    BCUT_ASR_MAX_WAIT_SECONDS,
    BCUT_ASR_POLL_INTERVAL_SECONDS,
    BCUT_ASR_POLL_LIMIT,
    BCUT_ASR_PROGRESSIVE_POLL_STEPS_SECONDS,
    BCUT_ASR_REQUEST_ATTEMPTS,
    BCUT_ASR_REQUEST_TIMEOUT_SECONDS,
    BCUT_ASR_RETRIES,
    BCUT_ASR_RETRY_BACKOFF_SECONDS,
)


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

    def __init__(self, message, *, code=None, retryable=True, remote_task_id=None, submission_unknown=False,
                 submission_rejected=False, remote_failed=False, retry_after_seconds=None):
        super().__init__(message)
        self.retryable = bool(retryable)
        self.remote_task_id = remote_task_id
        self.submission_unknown = bool(submission_unknown)
        self.submission_rejected = bool(submission_rejected)
        self.remote_failed = bool(remote_failed)
        # Explicit server wait for ASR_ACCESS_RESTRICTED (HTTP 412); None when unknown.
        self.retry_after_seconds = retry_after_seconds
        if code:
            self.code = code
            self.task_error = {"code": code}


class DeferredRetry(Exception):
    """Non-terminal signal: park the task and retry the same remote task later.

    Raised by the pipeline/processing service when a Bcut result query of an
    existing remote task returned HTTP 412 (ASR_ACCESS_RESTRICTED) and the
    persistent ProcessingTask still has automatic retries left. The worker
    records ``waiting`` (retry budget, next allowed time, remote task binding)
    on the task record and releases its thread.
    """

    def __init__(self, waiting, *, delivered=False):
        self.waiting = dict(waiting or {})
        # True when the waiting record was already persisted on the running
        # task record while the run lock was still held (first suspend).
        self.delivered = bool(delivered)
        super().__init__("转写服务暂时限制访问，等待自动恢复查询")


# HTTP 412 on the result query of an already created remote task is not part of
# the generic retry set: it has its own deferred recovery (ASR_ACCESS_RESTRICTED)
# only for Look lecture processing. Upload, task creation and Look/LLM requests
# never use it.
_ACCESS_RESTRICTED_STATUS = 412
_RETRYABLE_HTTP_STATUSES = {408, 425, 429, 500, 502, 503, 504}
_PERMANENT_REQUEST_NAMES = {"InvalidURL", "MissingSchema", "InvalidSchema", "URLRequired", "InvalidHeader"}
_MANUAL_VERIFICATION_MARKERS = (
    "captcha", "geetest", "verify", "verification", "human", "robot", "challenge", "turnstile", "recaptcha",
    "人机", "人工", "验证码", "滑块", "安全验证", "真人",
)
_RETRY_AFTER_MARKERS = ("retry-after", "retry_after", "retryafter", "wait", "冷却", "稍后", "等待", "seconds")


def _response_header(response, name):
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    try:
        items = headers.items()
    except AttributeError:
        return None
    for key, value in items:
        if str(key).strip().lower() == name:
            return value
    return None


def _retry_after_wall_clock():
    """Wall clock used to resolve an HTTP-date Retry-After (patchable in tests)."""
    return time.time()


def _parse_retry_after(value, now=None):
    """Parse a Retry-After style value: delta-seconds or an HTTP-date.

    An HTTP-date (RFC 7231 / RFC 9110) is converted into the wait in seconds
    relative to ``now`` (default: the current wall clock); a date already in
    the past means no extra wait. Returns None when the value is unusable.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        if seconds != seconds or seconds in (float("inf"), float("-inf")):
            return None
        return max(0.0, seconds)
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    current = _retry_after_wall_clock() if now is None else float(now)
    try:
        return max(0.0, parsed.timestamp() - current)
    except (OverflowError, OSError, ValueError):
        return None


def _response_body(response, error):
    """Return the parsed JSON body or raw text of a failed response, safely."""
    candidates = []
    for candidate in (response, getattr(error, "response", None)):
        if candidate is None or not hasattr(candidate, "json") or any(candidate is item for item in candidates):
            continue
        candidates.append(candidate)
    for candidate in candidates:
        try:
            body = candidate.json()
        except (TypeError, ValueError, requests.RequestException):
            body = None
        if isinstance(body, dict):
            return body
        try:
            text = candidate.text
        except Exception:  # noqa: BLE001 - metadata parsing must never mask the real error
            text = None
        if isinstance(text, str) and text.strip():
            return text
    return None


def _body_signals(body):
    """Return (manual_verification_required, retry_after_seconds) from a 412 body."""
    if isinstance(body, str):
        lowered = body.lower()
        manual = any(marker in lowered for marker in _MANUAL_VERIFICATION_MARKERS)
        if not manual:
            try:
                parsed = json.loads(body)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                return _body_signals(parsed)
        retry_after = None
        if not manual:
            match = re.search(r"(?:retry[-_ ]?after|wait|冷却|稍后|等待)[^0-9]{0,8}(\d+(?:\.\d+)?)", lowered)
            if match:
                retry_after = _parse_retry_after(match.group(1))
        return manual, retry_after
    if not isinstance(body, dict):
        return False, None
    texts = []
    manual = False
    for key, value in body.items():
        lowered_key = str(key).lower()
        key_is_marker = any(marker in lowered_key for marker in _MANUAL_VERIFICATION_MARKERS)
        if isinstance(value, bool):
            # An explicit boolean flag (for example ``captcha_required=true``)
            # requires manual verification only when it is true.
            if value and key_is_marker:
                manual = True
            continue
        if isinstance(value, str):
            texts.append((lowered_key, value))
            if value.strip() and key_is_marker:
                manual = True
        elif isinstance(value, (int, float)):
            texts.append((lowered_key, str(value)))
            if value and key_is_marker:
                manual = True
        elif isinstance(value, (dict, list)):
            nested_manual, _nested_retry = _body_signals(value if isinstance(value, dict) else
                                                         {str(index): item for index, item in enumerate(value)})
            if nested_manual:
                manual = True
        if key_is_marker and isinstance(value, str) and any(marker in value.lower() for marker in _MANUAL_VERIFICATION_MARKERS):
            manual = True
    manual = manual or any(
        any(marker in text.lower() for marker in _MANUAL_VERIFICATION_MARKERS) for _key, text in texts
    )
    retry_after = None
    if not manual:
        for key, text in texts:
            if any(marker in key for marker in _RETRY_AFTER_MARKERS):
                retry_after = _parse_retry_after(text)
                if retry_after is not None:
                    break
    return manual, retry_after


def _access_restricted_details(response, error):
    """Classify an HTTP 412 poll response without echoing upstream text.

    Returns ``(manual_verification_required, retry_after_seconds)``.
    """
    retry_after = None
    for candidate in (response, getattr(error, "response", None)):
        if candidate is not None:
            retry_after = _parse_retry_after(_response_header(candidate, "retry-after"))
            if retry_after is not None:
                break
    manual, body_retry_after = _body_signals(_response_body(response, error))
    if retry_after is None:
        retry_after = body_retry_after
    elif body_retry_after is not None:
        # Honour the stricter explicit server wait.
        retry_after = max(retry_after, body_retry_after)
    return manual, retry_after


def progressive_poll_interval(base_interval, elapsed_seconds):
    """Normal result polling: 5s for the first 30s, 10s until 2 minutes, then 20s.

    The configured base interval is never exceeded, so short-lived overrides
    (for example tests using ``poll_interval_seconds=0``) keep their behaviour.
    """
    base = max(0.0, float(base_interval))
    elapsed = max(0.0, float(elapsed_seconds))
    step = 20.0
    for threshold, seconds in BCUT_ASR_PROGRESSIVE_POLL_STEPS_SECONDS:
        if elapsed < float(threshold):
            step = float(seconds)
            break
    return min(base, step)


def poll_budget_snapshot(max_wait_seconds=None, *, state=None):
    """Start (or continue) a result-polling budget.

    ``state`` is the budget persisted on the ProcessingTask by an earlier
    attempt (or earlier call in the same attempt). When present, the original
    absolute deadline and the queries already spent are reused, so a deferred
    recovery, a re-queue or an ordinary pending response never grants a fresh
    poll budget. The deadline is kept even when it is already reached: an
    exhausted budget stays exhausted.
    """
    previous = state if isinstance(state, dict) else {}
    deadline_at = previous.get("deadline_at")
    if not isinstance(deadline_at, (int, float)) or isinstance(deadline_at, bool):
        deadline_at = None
    attempts = previous.get("poll_attempts")
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0:
        attempts = 0
    started_at = previous.get("poll_started_at")
    if not isinstance(started_at, (int, float)) or isinstance(started_at, bool):
        started_at = None
    budget = previous.get("max_wait_seconds")
    if max_wait_seconds is not None:
        budget = max(0.0, float(max_wait_seconds))
    elif not isinstance(budget, (int, float)) or isinstance(budget, bool):
        budget = None
    else:
        budget = max(0.0, float(budget))
    return {"deadline_at": deadline_at, "poll_attempts": attempts, "max_wait_seconds": budget,
            "poll_started_at": started_at}


def poll_budget_from_recovery(recovery):
    """Read the persisted poll budget (if any) from a recovery record."""
    if not isinstance(recovery, dict):
        return {}
    raw = recovery.get("poll_budget")
    if not isinstance(raw, dict):
        return {}
    snapshot = poll_budget_snapshot(state=raw)
    return {key: value for key, value in snapshot.items() if value is not None}


def _poll_backoff(interval, attempt, cap=30.0):
    if interval <= 0:
        return 0.0
    return min(interval * (2 ** max(0, attempt - 1)), cap)


def _retryable_request_error(error):
    status = http_status(error)
    if status is not None:
        return status in _RETRYABLE_HTTP_STATUSES
    if isinstance(error, requests.RequestException):
        if type(error).__name__ in _PERMANENT_REQUEST_NAMES:
            return False
        return isinstance(error, (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError))
    return False


def _safe_request_metadata(response, error, stage, attempt, limit):
    api_code = None
    data_type = None
    if response is None and error is not None:
        response = getattr(error, "response", None)
    if response is not None:
        try:
            body = response.json()
            if isinstance(body, dict):
                code = body.get("code")
                api_code = code if isinstance(code, int) and not isinstance(code, bool) else None
                data_type = type(body.get("data")).__name__
        except (TypeError, ValueError, requests.RequestException):
            pass
    return {
        "request_stage": stage,
        "http_status": http_status(response) if response is not None else (http_status(error) if error is not None else None),
        "api_code": api_code,
        "data_type": data_type,
        "poll_attempt": attempt,
        "poll_limit": limit,
        "error_type": type(error).__name__ if error is not None else None,
    }


def _elapsed(started_at):
    return round(max(0.0, time.perf_counter() - started_at), 3)


def cleanup_temp_audio(output):
    """Remove the verified temporary audio once it is no longer a recovery point."""
    temp_path = Path(output) / "temp" / "audio.mp3"
    try:
        temp_path.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        temp_path.parent.rmdir()
    except OSError:
        pass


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

    def __init__(self, session=None, poll_interval_seconds=BCUT_ASR_POLL_INTERVAL_SECONDS, poll_limit=BCUT_ASR_POLL_LIMIT,
                 request_timeout_seconds=BCUT_ASR_REQUEST_TIMEOUT_SECONDS, request_attempts=BCUT_ASR_REQUEST_ATTEMPTS,
                 retry_backoff_seconds=BCUT_ASR_RETRY_BACKOFF_SECONDS, max_wait_seconds=BCUT_ASR_MAX_WAIT_SECONDS,
                 progressive_poll=True):
        self.session = session or requests.Session()
        self.session.headers.update(BCUT_HEADERS)
        self.poll_interval_seconds = max(0, float(poll_interval_seconds))
        self.poll_limit = max(1, int(poll_limit))
        self.request_timeout_seconds = max(0.1, float(request_timeout_seconds))
        self.request_attempts = max(1, int(request_attempts))
        self.retry_backoff_seconds = max(0, float(retry_backoff_seconds))
        self.max_wait_seconds = max(0, float(max_wait_seconds))
        self.progressive_poll = bool(progressive_poll)

    def transcribe_file(self, audio_path, *, task_id=None, on_submission_started=None, on_task_created=None,
                        max_wait_seconds=None, poll_budget=None, on_poll_state=None):
        if task_id is None:
            task_id = self._upload_and_create_task(audio_path, on_submission_started, on_task_created)
        else:
            log_processing_event("bcut_task_resume", stage="asr", request_stage="poll_result")
        return self._poll_task(str(task_id), max_wait_seconds=max_wait_seconds, budget=poll_budget,
                               on_poll_state=on_poll_state)

    def query_task(self, task_id, timeout=None, *, poll_attempt=1):
        """Run one normal result query for an existing remote task.

        Returns ``(result, None)`` when the remote task finished, or
        ``(None, None)`` while it is still processing. Raises ``BcutASRError``
        for permanent failures and ``ASR_ACCESS_RESTRICTED`` (HTTP 412) only
        for this result query; the HTTP status is never part of the generic
        retry set.
        """
        task_id = str(task_id)
        timeout = self.request_timeout_seconds if timeout is None else max(0.1, float(timeout))
        poll_response = None
        try:
            poll_response = self.session.get(
                API_QUERY_RESULT, params={"model_id": 7, "task_id": task_id}, timeout=timeout,
            )
            status = self._data(poll_response)
            state = int(status.get("state"))
        except (TypeError, ValueError, requests.RequestException) as exc:
            if http_status(exc) == _ACCESS_RESTRICTED_STATUS:
                manual, retry_after = _access_restricted_details(poll_response, exc)
                error = BcutASRError(
                    "转写服务暂时限制访问，需要人工验证后才能继续" if manual else "转写服务暂时限制访问，稍后自动恢复查询",
                    code="ASR_ACCESS_RESTRICTED", retryable=False, remote_task_id=task_id,
                    retry_after_seconds=retry_after,
                )
                error.manual_verification_required = bool(manual)
                log_processing_event("bcut_poll_restricted", stage="asr", request_stage="poll_result",
                                     http_status=_ACCESS_RESTRICTED_STATUS, manual_verification=bool(manual),
                                     retry_after_seconds=retry_after, error=error)
                raise error from exc
            retryable = isinstance(exc, requests.RequestException) and _retryable_request_error(exc)
            metadata = _safe_request_metadata(poll_response, exc, "poll_result", poll_attempt, self.poll_limit)
            metadata["retryable"] = retryable
            logger.warning("bcut_poll_failed %s", " ".join(f"{key}={value}" for key, value in metadata.items()))
            log_processing_event("bcut_poll_failed", stage="asr", error=exc, **metadata)
            error = BcutASRError("BcutASR 查询任务失败", retryable=False, remote_task_id=task_id)
            error._poll_retryable = retryable
            raise error from exc
        if state == 4:
            try:
                return self._parse_result(status.get("result")), None
            except BcutASRError as exc:
                # The remote task already exists: a damaged result must not
                # send the caller back to uploading and creating another task.
                exc.remote_task_id = task_id
                exc.retryable = False
                log_processing_event("bcut_parse_failed", stage="asr", request_stage="poll_result",
                                     http_status=http_status(poll_response), remote_state=state,
                                     poll_attempt=poll_attempt, poll_limit=self.poll_limit, error=exc)
                raise
        if state in {-1, 5}:
            error = BcutASRError("BcutASR 远端任务处理失败，请重试或重新处理课次", code="ASR_REMOTE_FAILED",
                                 retryable=False, remote_task_id=task_id, remote_failed=True)
            log_processing_event("bcut_poll_failed", stage="asr", request_stage="poll_result",
                                 http_status=http_status(poll_response), remote_state=state,
                                 poll_attempt=poll_attempt, poll_limit=self.poll_limit, error=error)
            raise error
        return None, None

    def _upload_and_create_task(self, audio_path, on_submission_started, on_task_created):
        path = Path(audio_path)
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise BcutASRError("无法读取临时转写音频", retryable=False) from exc
        if not payload:
            raise BcutASRError("临时转写音频为空", retryable=False)
        committed = self._upload_session_and_commit(payload)
        return self._create_task(committed, on_submission_started, on_task_created)

    def _upload_session_and_commit(self, payload):
        upload_started = time.perf_counter()
        try:
            upload = self._data(self._request(
                "post", API_REQ_UPLOAD, stage="create_upload",
                data=json.dumps({"type": 2, "name": "audio.mp3", "size": len(payload), "ResourceFileType": "mp3", "model_id": "8"}),
            ))
            upload_urls = upload.get("upload_urls") or []
            per_size = int(upload.get("per_size") or 0)
            if not upload_urls or per_size < 1:
                raise ValueError("missing upload parts")
            etags = []
            for index, upload_url in enumerate(upload_urls):
                try:
                    response = self.session.put(
                        str(upload_url), data=payload[index * per_size:(index + 1) * per_size],
                        timeout=max(120.0, self.request_timeout_seconds),
                    )
                    response.raise_for_status()
                except requests.RequestException as exc:
                    # The part protocol has not been confirmed as idempotent;
                    # do not retry one part in place. A bounded outer attempt may
                    # restart the whole upload with a fresh session.
                    log_processing_event("bcut_upload_part_failed", stage="asr", request_stage="upload_part",
                                         part_index=index + 1, part_count=len(upload_urls), error=exc)
                    raise BcutASRError("BcutASR 上传分片失败", retryable=_retryable_request_error(exc)) from exc
                if response.headers.get("Etag"):
                    etags.append(response.headers["Etag"])
            # Commit is deliberately not retried in place: a failed commit can
            # be followed by a fresh bounded upload instead of guessing whether
            # the upload session already accepted the commit.
            committed = self._data(self._request(
                "post", API_COMMIT_UPLOAD, stage="commit_upload", attempts=1,
                data=json.dumps({
                    "InBossKey": upload["in_boss_key"], "ResourceId": upload["resource_id"],
                    "Etags": ",".join(etags), "UploadId": upload["upload_id"], "model_id": "8",
                }),
            ))
            log_processing_event("stage_timing", stage="bcut_upload", elapsed_seconds=_elapsed(upload_started))
            return committed
        except BcutASRError:
            raise
        except (KeyError, TypeError, ValueError, requests.RequestException) as exc:
            retryable = _retryable_request_error(exc) if isinstance(exc, requests.RequestException) else False
            log_processing_event("bcut_upload_failed", stage="asr", request_stage="upload", error=exc)
            raise BcutASRError("BcutASR 上传或建任务失败", retryable=retryable) from exc

    def _create_task(self, committed, on_submission_started, on_task_created):
        if on_submission_started:
            on_submission_started()
        create_started = time.perf_counter()
        try:
            response = self.session.post(
                API_CREATE_TASK, json={"resource": committed["download_url"], "model_id": "8"},
                timeout=self.request_timeout_seconds,
            )
            task = self._data(response)
            created_task_id = task["task_id"]
            if not isinstance(created_task_id, str) or not created_task_id.strip():
                raise ValueError("missing task_id")
        except (KeyError, TypeError, ValueError, requests.RequestException) as exc:
            status = http_status(exc)
            if status in {400, 401, 403, 404, 422}:
                log_processing_event("bcut_create_task_failed", stage="asr", request_stage="create_task", error=exc)
                raise BcutASRError("BcutASR 建任务失败", retryable=False, submission_rejected=True) from exc
            if status == 429:
                log_processing_event("bcut_create_task_failed", stage="asr", request_stage="create_task", error=exc)
                raise BcutASRError("BcutASR 建任务失败", retryable=True, submission_rejected=True) from exc
            error = BcutASRError(
                "BcutASR 建任务结果未知，请先核对原任务，不能自动重复创建",
                code="ASR_TASK_SUBMISSION_UNKNOWN", retryable=False, submission_unknown=True,
            )
            log_processing_event("bcut_create_task_unknown", stage="asr", request_stage="create_task",
                                 http_status=http_status(exc), error=error)
            raise error from exc
        log_processing_event("stage_timing", stage="bcut_create_task", elapsed_seconds=_elapsed(create_started))
        if on_task_created:
            on_task_created(created_task_id)
        return created_task_id


    def _request(self, method, url, *, stage, timeout=None, attempts=None, **kwargs):
        attempts = max(1, int(attempts or self.request_attempts))
        timeout = self.request_timeout_seconds if timeout is None else timeout
        for attempt in range(1, attempts + 1):
            try:
                response = getattr(self.session, method)(url, timeout=timeout, **kwargs)
                response.raise_for_status()
                return response
            except requests.RequestException as exc:
                if not _retryable_request_error(exc) or attempt >= attempts:
                    raise
                log_processing_event("bcut_request_retry", stage="asr", request_stage=stage,
                                     retry_attempt=attempt, retry_limit=attempts, error=exc)
                if self.retry_backoff_seconds:
                    time.sleep(self.retry_backoff_seconds * (2 ** (attempt - 1)))
        raise BcutASRError("BcutASR 请求失败")

    def _poll_task(self, task_id, max_wait_seconds=None, *, budget=None, on_poll_state=None):
        """Poll one existing remote task within a persisted budget.

        ``budget`` (from :func:`poll_budget_snapshot`) carries the original
        absolute deadline and the queries already spent; without it a new
        budget starts from ``max_wait_seconds``. ``on_poll_state`` receives
        the updated budget after every query so the caller can persist it.
        A zero-second budget is an exhausted budget, not "no deadline".
        """
        snapshot = poll_budget_snapshot(max_wait_seconds, state=budget)
        now_wall = _retry_after_wall_clock()
        if snapshot["deadline_at"] is None:
            wait_budget = self.max_wait_seconds if snapshot["max_wait_seconds"] is None else snapshot["max_wait_seconds"]
            deadline = time.perf_counter() + max(0.0, float(wait_budget))
            poll_started_wall = now_wall
        else:
            # Persisted wall-clock deadline: never later than "now + remaining
            # budget" even if the wall clock moved backwards.
            wait_budget = self.max_wait_seconds if snapshot["max_wait_seconds"] is None else snapshot["max_wait_seconds"]
            deadline_wall = min(float(snapshot["deadline_at"]), now_wall + max(0.0, float(wait_budget)))
            deadline = time.perf_counter() + max(0.0, deadline_wall - now_wall)
            # The progressive poll step is chosen from the original polling
            # start, so a deferred recovery continues at 10s/20s instead of
            # restarting at the 5s step.
            poll_started_wall = snapshot["poll_started_at"]
            if poll_started_wall is None:
                poll_started_wall = float(snapshot["deadline_at"]) - max(0.0, float(wait_budget))
        started_at = time.perf_counter()
        used_attempts = int(snapshot["poll_attempts"])

        def persist_state():
            if on_poll_state is not None:
                # The persisted deadline is wall-clock (time.time based, like
                # the task's waiting_retry.next_at); convert the monotonic
                # deadline to the same time base.
                remaining = max(0.0, deadline - time.perf_counter())
                on_poll_state({
                    "deadline_at": _retry_after_wall_clock() + remaining,
                    "poll_attempts": used_attempts,
                    "poll_limit": self.poll_limit,
                    "max_wait_seconds": snapshot["max_wait_seconds"],
                    "poll_started_at": poll_started_wall,
                })

        poll_attempt = 0
        while True:
            # Cumulative budget: the queries already spent by earlier attempts
            # (deferred recovery, re-queue) count toward poll_limit, and the
            # original deadline is never extended. Both are checked before
            # every query, including ordinary pending responses.
            if used_attempts >= self.poll_limit:
                break
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            timeout = max(0.1, min(self.request_timeout_seconds, remaining))
            used_attempts += 1
            poll_attempt = used_attempts
            try:
                result, _pending = self.query_task(task_id, timeout=timeout, poll_attempt=used_attempts)
                if result is not None:
                    persist_state()
                    log_processing_event("stage_timing", stage="bcut_remote_wait", elapsed_seconds=_elapsed(started_at))
                    return result
            except BcutASRError as exc:
                if getattr(exc, "code", None) == "ASR_ACCESS_RESTRICTED":
                    # Not retried here: Look lecture processing schedules its
                    # own deferred recovery (ASR_ACCESS_RESTRICTED) with the
                    # original remote task; other callers fail normally.
                    # The query spent is persisted so the recovery keeps the
                    # original count and deadline.
                    persist_state()
                    raise
                if not self._poll_error_retryable(exc) or used_attempts >= self.poll_limit \
                        or time.perf_counter() >= deadline:
                    persist_state()
                    raise
                persist_state()
                backoff = _poll_backoff(self.poll_interval_seconds, used_attempts)
                backoff = min(backoff, max(0.0, deadline - time.perf_counter()))
                if backoff:
                    time.sleep(backoff)
                continue
            persist_state()
            if used_attempts >= self.poll_limit:
                # Last allowed query returned pending: the budget is spent,
                # so end now instead of waiting for a query that cannot run.
                break
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                continue
            if self.progressive_poll:
                # Step chosen from the original polling start (persisted across
                # a deferred recovery), not from this call's start.
                elapsed = max(0.0, _retry_after_wall_clock() - float(poll_started_wall))
                interval = progressive_poll_interval(self.poll_interval_seconds, elapsed)
            else:
                interval = self.poll_interval_seconds
            delay = min(interval, max(0.0, remaining))
            if delay:
                time.sleep(delay)
        persist_state()
        error = BcutASRError("BcutASR 任务等待超时", code="ASR_TIMEOUT", retryable=False, remote_task_id=task_id)
        log_processing_event("bcut_poll_exhausted", stage="asr", request_stage="poll_result",
                             poll_attempt=min(used_attempts, self.poll_limit), poll_limit=self.poll_limit, error=error)
        raise error

    @staticmethod
    def _poll_error_retryable(error):
        cause = error.__cause__
        return bool(getattr(error, "_poll_retryable", False)
                    or isinstance(cause, requests.RequestException) and _retryable_request_error(cause))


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
    """Replay-to-artifacts orchestrator with bounded stage retries and recovery."""

    def __init__(self, audio_service=None, asr_client=None, retries=BCUT_ASR_RETRIES,
                 audio_retries=AUDIO_EXTRACT_RETRIES, audio_backoff_seconds=AUDIO_EXTRACT_BACKOFF_SECONDS):
        self.audio_service = audio_service or AudioService
        self.asr_client = asr_client or BcutASRClient()
        self.retries = max(1, int(retries))
        self.audio_retries = max(1, int(audio_retries))
        self.audio_backoff_seconds = max(0, float(audio_backoff_seconds))

    def transcribe_replay(self, replay_resource, output_dir, metadata=None, stage_reporter=None,
                          replay_provider=None, recovery=None, save_recovery=None, max_wait_seconds=None,
                          poll_budget=None, on_poll_state=None):
        output = Path(output_dir)
        temp_path = output / "temp" / "audio.mp3"
        output.mkdir(parents=True, exist_ok=True)
        identity = normalize_identity(metadata)
        recovery = recovery if isinstance(recovery, dict) else read_recovery(output, identity)
        if save_recovery is None:
            def save_recovery(updated):
                return write_recovery(output, updated, identity)

        def persist(**updates):
            nonlocal recovery
            recovery = {**recovery, **updates}
            save_recovery(recovery)

        def record_poll_state(state):
            # The poll budget is owned by the persistent ProcessingTask (Look
            # path); the recovery schema stays unchanged.
            if on_poll_state is not None:
                on_poll_state(dict(state))

        if isinstance(self.audio_service, type):
            audio_service = self.audio_service(output_dir=output)
        else:
            audio_service = self.audio_service
        task_id = str(((recovery.get("remote_task") or {}).get("task_id")) or "").strip()
        submission = recovery.get("submission")
        if not task_id and submission in {"unknown", "submitting"}:
            if submission == "submitting":
                # A persisted submission intent without a task id may have
                # reached the upstream service before the process stopped.
                persist(submission="unknown")
            raise BcutASRError(
                "BcutASR 建任务结果未知，请先核对原任务，不能自动重复创建",
                code="ASR_TASK_SUBMISSION_UNKNOWN", retryable=False, submission_unknown=True,
            )
        if task_id:
            # An existing remote task resumes its persisted poll budget: the
            # deadline and queries already spent survive deferral, re-queue and
            # ordinary pending responses; they are never restarted here.
            persisted = poll_budget if isinstance(poll_budget, dict) and poll_budget else poll_budget_from_recovery(recovery)
            budget = poll_budget_snapshot(max_wait_seconds, state=persisted)
            poll_limit = int(getattr(self.asr_client, "poll_limit", BCUT_ASR_POLL_LIMIT) or BCUT_ASR_POLL_LIMIT)

            if budget.get("deadline_at") is not None and float(budget["deadline_at"]) <= _retry_after_wall_clock():
                # Budget already exhausted (for example while waiting for the
                # deferred recovery): do not send another result query.
                raise self._poll_budget_exhausted(task_id, budget, poll_limit)
        audio_duration = None
        audio_path = validated_audio_recovery(output, identity, audio_service, recovery) if recovery.get("audio") else None
        if recovery.get("audio") and audio_path is None:
            cleanup_temp_audio(output)
            persist(audio=None)
        if audio_path is not None:
            audio_duration = audio_service.probe_media_duration(audio_path)
            log_processing_event("asr_recovery_audio_reused", stage="audio")
        if task_id:
            log_processing_event("asr_recovery_task_resume", stage="asr", request_stage="poll_result")
        else:
            if audio_path is None:
                audio_duration = self._extract_replay_audio(
                    audio_service, replay_resource, temp_path, replay_provider, stage_reporter,
                )
                persist(
                    audio={"path": "temp/audio.mp3", "bytes": temp_path.stat().st_size,
                            "duration_seconds": round(float(audio_duration), 3) if audio_duration is not None else None},
                    remote_task=None, submission=None,
                )
        if task_id:
            # Resuming an existing remote task: every call resumes the same
            # task_id within the persisted poll budget (deadline and queries
            # already spent). A 412 is raised unchanged (ASR_ACCESS_RESTRICTED)
            # so the caller can defer it; the budget spent so far has been
            # persisted through ``record_poll_state``.
            if stage_reporter:
                # The slide branch is restarted in parallel on a deferred
                # resume; report the transcription stage again so the task
                # does not stay on "generating_slides" while querying the
                # existing remote task (and a further 412 is recorded as a
                # transcription wait, like the first attempt).
                stage_reporter("asr")
            resume_kwargs = {}
            try:
                parameters = inspect.signature(self.asr_client.transcribe_file).parameters
            except (TypeError, ValueError):
                parameters = {}
            if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
                parameters = {"poll_budget": None, "on_poll_state": None}
            if "poll_budget" in parameters:
                resume_kwargs["poll_budget"] = budget
            if "on_poll_state" in parameters:
                resume_kwargs["on_poll_state"] = record_poll_state
            try:
                result = self._call_asr(None, task_id=task_id, max_wait_seconds=max_wait_seconds,
                                        **resume_kwargs)
            except BcutASRError as exc:
                if getattr(exc, "remote_failed", False):
                    # The remote task reached a permanent failed state; clear
                    # it so an explicit retry can create a new task from the
                    # retained audio instead of polling the dead task forever.
                    # Never clear it for a temporary restriction (412) or a
                    # network error: those keep the original remote task.
                    persist(remote_task=None, submission=None)
                raise
        else:
            result = self._transcribe_with_upload_retries(
                temp_path, persist, stage_reporter, recovery,
                poll_budget=poll_budget_snapshot(max_wait_seconds), on_poll_state=record_poll_state,
            )
        artifacts = self._write_artifacts(output, self._validated_result(result, audio_duration), metadata, audio_duration)
        persist(
            transcript=self._transcript_recovery(artifacts),
            audio=None, remote_task=None, submission=None,
        )
        cleanup_temp_audio(output)
        return artifacts

    @staticmethod
    def _poll_budget_exhausted(task_id, budget, poll_limit):
        """Terminal timeout without sending another query: the persisted budget is spent."""
        error = BcutASRError("BcutASR 任务等待超时", code="ASR_TIMEOUT", retryable=False, remote_task_id=task_id)
        log_processing_event("bcut_poll_exhausted", stage="asr", request_stage="poll_result",
                             poll_attempt=min(int(budget.get("poll_attempts") or 0), poll_limit),
                             poll_limit=poll_limit, error=error)
        return error

    @staticmethod
    def _transcript_recovery(artifacts):
        def entry(path):
            data = path.read_bytes()
            return {"path": path.name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        return {
            "transcript_txt": entry(artifacts.txt_path),
            "transcript_srt": entry(artifacts.srt_path),
            "transcript_json": entry(artifacts.json_path),
        }

    def _extract_replay_audio(self, audio_service, replay_resource, temp_path, replay_provider, stage_reporter):
        current_resource = replay_resource
        if current_resource is None:
            if replay_provider is None:
                raise AudioProcessingError("缺少可重新获取的回放地址")
            if stage_reporter:
                stage_reporter("replay")
            replay_started = time.perf_counter()
            current_resource = self._refresh_replay(replay_provider, 0)
            log_processing_event("stage_timing", stage="replay", elapsed_seconds=_elapsed(replay_started))
        last_error = None
        for attempt in range(1, self.audio_retries + 1):
            try:
                if stage_reporter:
                    stage_reporter("audio")
                started_at = time.perf_counter()
                audio_service.process_replay_mp3(current_resource, temp_path)
                duration = audio_service.probe_media_duration(temp_path)
                log_processing_event("stage_timing", stage="audio_extract", elapsed_seconds=_elapsed(started_at))
                return duration
            except ReplayResourceExpiredError as exc:
                last_error = exc
                log_processing_event("replay_resource_expired", stage="audio", retry_attempt=attempt,
                                     retry_limit=self.audio_retries, error=exc)
                if replay_provider and attempt < self.audio_retries:
                    current_resource = self._refresh_replay(replay_provider, attempt)
                    continue
                raise
            except (AudioConversionTimeoutError, AudioConversionFailedError) as exc:
                last_error = exc
                log_processing_event("audio_extract_retry", stage="audio", retry_attempt=attempt,
                                     retry_limit=self.audio_retries, error=exc)
                if attempt < self.audio_retries:
                    if self.audio_backoff_seconds:
                        time.sleep(self.audio_backoff_seconds * (2 ** (attempt - 1)))
                    continue
                raise
        raise last_error

    def _refresh_replay(self, replay_provider, attempt):
        from services.look_service import LookPermanentRequestError, LookRequestError, LookTimeoutError
        for refresh_attempt in range(1, self.audio_retries + 1):
            try:
                return replay_provider()
            except LookPermanentRequestError:
                raise
            except (LookRequestError, LookTimeoutError) as exc:
                log_processing_event("replay_refresh_retry", stage="replay", retry_attempt=refresh_attempt,
                                     retry_limit=self.audio_retries, error=exc)
                if refresh_attempt >= self.audio_retries:
                    raise
                if self.audio_backoff_seconds:
                    time.sleep(self.audio_backoff_seconds * (2 ** max(0, attempt + refresh_attempt - 2)))
        raise RuntimeError("Replay refresh failed")

    def _transcribe_with_upload_retries(self, temp_path, persist, stage_reporter, recovery, poll_budget=None,
                                        on_poll_state=None):
        last_error = None
        for attempt in range(1, self.retries + 1):
            try:
                if stage_reporter:
                    stage_reporter("asr")
                poll_kwargs = {}
                try:
                    parameters = inspect.signature(self.asr_client.transcribe_file).parameters
                except (TypeError, ValueError):
                    parameters = {}
                if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
                    parameters = {"poll_budget": None, "on_poll_state": None}
                if "poll_budget" in parameters and poll_budget is not None:
                    poll_kwargs["poll_budget"] = poll_budget
                if "on_poll_state" in parameters and on_poll_state is not None:
                    poll_kwargs["on_poll_state"] = on_poll_state
                return self._call_asr(
                    temp_path, task_id=None,
                    on_submission_started=lambda: persist(submission="submitting"),
                    on_task_created=lambda task_id: persist(remote_task={"task_id": task_id}, submission="submitted"),
                    **poll_kwargs,
                )
            except BcutASRError as exc:
                last_error = exc
                if exc.submission_unknown:
                    persist(submission="unknown")
                    log_processing_event("bcut_attempt_failed", stage="asr", request_stage="create_task",
                                         retry_attempt=attempt, retry_limit=self.retries, error=exc)
                    raise
                if exc.submission_rejected:
                    # The service explicitly refused task creation: nothing was
                    # submitted, so the next attempt (or user retry) may submit.
                    persist(remote_task=None, submission=None)
                    log_processing_event("bcut_attempt_failed", stage="asr", request_stage="create_task",
                                         retry_attempt=attempt, retry_limit=self.retries, error=exc)
                    if not exc.retryable or attempt >= self.retries:
                        raise
                    if self.audio_backoff_seconds:
                        time.sleep(self.audio_backoff_seconds * (2 ** (attempt - 1)))
                    continue
                if exc.remote_task_id:
                    # The remote task exists now: persist its id before
                    # re-raising so a retry resumes it instead of creating a
                    # new one. The caller decides how to recover (for example
                    # a deferred retry for ASR_ACCESS_RESTRICTED).
                    if getattr(exc, "remote_failed", False):
                        persist(remote_task=None, submission=None)
                    elif not ((recovery.get("remote_task") or {}).get("task_id")):
                        persist(remote_task={"task_id": exc.remote_task_id}, submission="submitted")
                    log_processing_event("bcut_attempt_failed", stage="asr", request_stage="poll_result",
                                         retry_attempt=attempt, retry_limit=self.retries, error=exc)
                    raise
                log_processing_event("bcut_attempt_failed", stage="asr", request_stage="transcribe_file",
                                     retry_attempt=attempt, retry_limit=self.retries, error=exc)
                if not exc.retryable or attempt >= self.retries:
                    raise
                if self.audio_backoff_seconds:
                    time.sleep(self.audio_backoff_seconds * (2 ** (attempt - 1)))
        raise last_error

    def _call_asr(self, path, **kwargs):
        method = self.asr_client.transcribe_file
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_kwargs = any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())
        if accepts_kwargs:
            return method(path, **kwargs)
        if "task_id" in kwargs and kwargs.get("task_id") and "task_id" not in parameters:
            raise BcutASRError("BcutASR 客户端不支持恢复远端任务", retryable=False)
        supported = {key: value for key, value in kwargs.items() if key in parameters}
        return method(path, **supported)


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
                        output, self._validated_result(self._call_asr(temp_path), audio_duration),
                        metadata, audio_duration,
                    )
                except BcutASRError as exc:
                    last_error = exc
                    log_processing_event("bcut_attempt_failed", stage="asr", request_stage="transcribe_file",
                                         retry_attempt=attempt + 1, retry_limit=self.retries, error=exc)
                    if exc.remote_task_id or exc.submission_unknown or not exc.retryable or attempt + 1 >= self.retries:
                        raise
                    if self.audio_backoff_seconds:
                        time.sleep(self.audio_backoff_seconds * (2 ** attempt))
            raise last_error
        finally:
            cleanup_temp_audio(output)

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
