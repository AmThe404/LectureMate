"""Safe, task-scoped diagnostics for background lecture processing."""

import logging
import os
import sys
import traceback
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests

from utils.config import DATA_ROOT


_task_id = ContextVar("lecture_processing_task_id", default="")
_logger = logging.getLogger("lecturemate.processing")
LOG_PATH = DATA_ROOT / "logs" / "lecture-processing.log"

# Only these summaries cross the logging/API boundary. Exception messages may
# contain request headers, URLs with credentials, or arbitrary model output.
ERROR_MESSAGES = {
    "ASR_FAILED": "语音转写失败",
    "ASR_AUTH_FAILED": "转写服务拒绝访问，请根据任务编号检查后台诊断",
    "ASR_RATE_LIMITED": "转写服务请求受限，请稍后重试",
    "ASR_HTTP_FAILED": "转写服务返回 HTTP 错误，请根据任务编号检查后台诊断",
    "ASR_CONNECTION_FAILED": "无法连接转写服务，请检查网络",
    "ASR_TIMEOUT": "转写服务请求或处理超时",
    "ASR_RESPONSE_INVALID": "转写服务响应缺失或格式无效",
    "ASR_COVERAGE_INCOMPLETE": "转写结果远短于音频时长，请重试转写",
    "ASR_TASK_SUBMISSION_UNKNOWN": "转写任务提交结果未知，请先核对原任务，不要重复创建",
    "ASR_REMOTE_FAILED": "转写服务远端任务处理失败，请重试或重新处理课次",
    "ASR_ACCESS_RESTRICTED": "转写服务暂时限制访问，自动恢复未成功，请稍后重试原任务",
    "ASR_ACCESS_RESTRICTED_VERIFICATION": "转写服务要求人工验证后才能继续查询原任务，请完成验证后重试原任务",
    "ASR_RECOVERY_CONFLICT": "恢复记录与等待中的远端任务不一致，请重试该任务",
    "RECOVERY_RECORD_INVALID": "恢复记录损坏或与当前课次不匹配，请重新处理课次",
    "GENERATION_ARTIFACTS_DAMAGED": "本次处理产物已损坏或校验失败，请重新处理课次",
    "AUDIO_FAILED": "音频处理失败",
    "DOWNLOAD_FAILED": "课程下载失败",
    "LOOK_AUTH_REQUIRED": "同济 Look 登录已失效，请重新登录后重试",
    "SLIDES_FAILED": "课件生成失败",
    "HTTP_REQUEST_FAILED": "外部服务返回 HTTP 错误",
    "NETWORK_CONNECTION_FAILED": "无法连接外部服务",
    "NETWORK_TIMEOUT": "外部服务请求超时",
    "FILE_OPERATION_FAILED": "本地文件操作失败，请检查文件和目录权限",
    "MANIFEST_VALIDATION_ERROR": "历史处理记录格式无效",
    "UNEXPECTED_ERROR": "课堂处理出现异常",
    "REGENERATION_STALE": "重新生成的权限、输入或笔记状态已变化",
    "LLM_ADDRESS_BLOCKED": "模型服务地址被安全检查拦截，请检查 API 地址和本机 DNS/代理设置",
    "LLM_TIMEOUT": "模型请求超时，请稍后重试",
    "LLM_CONNECTION_FAILED": "无法连接模型服务，请检查网络和代理设置",
    "LLM_AUTH_FAILED": "模型服务认证失败，请检查 API Key",
    "LLM_RATE_LIMITED": "模型服务额度不足或请求受限，请检查额度后重试",
    "LLM_RESPONSE_INVALID": "模型返回内容为空或格式无效，请重试生成",
    "REVIEW_RESPONSE_INVALID": "模型返回的提纲或来源无效，请重试。",
    "LLM_PROCESSING_FAILED": "模型服务请求失败",
    "NOTE_WRITE_FAILED": "笔记文件写入失败，请检查磁盘空间和目录权限",
    "NOTE_SAVE_FAILED": "笔记保存或发布失败，之前的成功笔记仍可使用，请重试原任务",
    "LECTURE_PROCESSING_FAILED": "课堂处理失败，请重试并根据任务编号查看后台日志",
}


def http_status(error):
    """Read both SDK and requests status without testing Response truthiness."""
    status = getattr(error, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(error, "response", None), "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def processing_error(error=None, stage="", *, code=None):
    chain, seen = [], set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        chain.append(error)
        error = error.__cause__ or error.__context__
    names = {cls.__name__ for exc in chain for cls in type(exc).__mro__}
    statuses = {http_status(exc) for exc in chain}
    asr = "BcutASRError" in names or stage in {"asr", "transcribing"}
    llm = stage in {"notes", "analysis", "generating_notes", "analyzing"} or bool(names & {
        "APIError", "LLMProviderError", "LLMServiceError", "ConnectError", "TimeoutException", "HTTPStatusError"})
    if code is None:
        for exc in chain:
            candidate = getattr(exc, "code", None) or (getattr(exc, "task_error", None) or {}).get("code")
            if candidate in ERROR_MESSAGES:
                code = candidate
                break
    if code is None:
        if "InvalidURL" in names and not asr:
            code = "LLM_ADDRESS_BLOCKED"
        elif names & {"APITimeoutError", "TimeoutException", "Timeout", "ReadTimeout", "ConnectTimeout", "TimeoutError"}:
            code = "ASR_TIMEOUT" if asr else "LLM_TIMEOUT" if llm else "NETWORK_TIMEOUT"
        elif 401 in statuses or 403 in statuses:
            code = "ASR_AUTH_FAILED" if asr else "LLM_AUTH_FAILED" if llm else "HTTP_REQUEST_FAILED"
        elif 429 in statuses:
            code = "ASR_RATE_LIMITED" if asr else "LLM_RATE_LIMITED" if llm else "HTTP_REQUEST_FAILED"
        elif names & {"APIConnectionError", "ConnectError", "ConnectionError", "gaierror"}:
            code = "ASR_CONNECTION_FAILED" if asr else "LLM_CONNECTION_FAILED" if llm else "NETWORK_CONNECTION_FAILED"
        elif "HTTPError" in names or any(status is not None and status >= 400 for status in statuses):
            code = "ASR_HTTP_FAILED" if asr else "LLM_PROCESSING_FAILED" if llm else "HTTP_REQUEST_FAILED"
        elif any(isinstance(exc, OSError) and not isinstance(exc, requests.RequestException) for exc in chain):
            code = "NOTE_SAVE_FAILED" if stage == "note_sync" else "NOTE_WRITE_FAILED" if stage in {"notes", "generating_notes"} else "FILE_OPERATION_FAILED"
        elif "ReplayResourceExpiredError" in names:
            code = "DOWNLOAD_FAILED"
        elif names & {"LookAuthError", "ReauthRequiredError"}:
            code = "LOOK_AUTH_REQUIRED"
        elif "LookError" in names:
            code = "DOWNLOAD_FAILED"
        elif "AudioProcessingError" in names:
            code = "AUDIO_FAILED"
        elif "SlideServiceError" in names:
            code = "SLIDES_FAILED"
        elif stage == "note_sync":
            code = "NOTE_SAVE_FAILED"
        elif names & {"ValueError", "JSONDecodeError", "AnalysisSchemaError", "IndexError", "TypeError", "AttributeError"}:
            code = "ASR_RESPONSE_INVALID" if asr else "LLM_RESPONSE_INVALID"
        elif asr:
            code = "ASR_FAILED"
        else:
            code = "LLM_PROCESSING_FAILED" if stage in {"notes", "analysis"} else "LECTURE_PROCESSING_FAILED"
    return {"code": code, "message": ERROR_MESSAGES.get(code, "处理失败，请重试"), "stage": stage}


class ProcessingFailure(RuntimeError):
    def __init__(self, details):
        self.task_error = processing_error(stage=details.get("stage", ""), code=details.get("code"))
        super().__init__(self.task_error["message"])


def configure_processing_diagnostics():
    """Send diagnostics to the app terminal and a persistent local file."""
    audio_logger = logging.getLogger("services.audio_service")
    if not _logger.handlers:
        formatter = logging.Formatter("%(asctime)s %(levelname)s task_id=%(task_id)s %(message)s")
        handlers = [logging.StreamHandler(sys.stderr)]
        try:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=2, encoding="utf-8"))
        except OSError:
            # 日志目录不可写时仍保留终端诊断，避免仅因日志初始化失败而无法启动。
            handlers = handlers[:1]
        for logger_ in (_logger, audio_logger):
            for handler in handlers:
                handler.setFormatter(formatter)
                logger_.addHandler(handler)
    for logger_ in (_logger, audio_logger):
        logger_.setLevel(logging.INFO)
        logger_.propagate = False
    log_processing_event("diagnostics_ready", pid=os.getpid(), source=__file__, log_path=LOG_PATH)


def bind_processing_task(task_id):
    return _task_id.set(str(task_id))


def unbind_processing_task(token):
    _task_id.reset(token)


def _exception_chain(error):
    causes = []
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        status = http_status(error)
        frames = traceback.extract_tb(error.__traceback__)
        location = "\n".join(f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}' for frame in frames)
        causes.append(f"Traceback (most recent call last):\n{location}\n{type(error).__name__}(status={status if isinstance(status, int) else 'unknown'})")
        error = error.__cause__ or error.__context__
    return "\nCaused by:\n".join(causes)


def log_processing_event(event, *, error=None, **fields):
    details = " ".join(f"{name}={value}" for name, value in fields.items())
    if error is not None:
        details = f"{details} error_code={processing_error(error, fields.get('stage', ''))['code']} cause={_exception_chain(error)}".strip()
    message = f"{event} {details}".strip()
    _logger.log(logging.ERROR if error is not None else logging.INFO, message,
                extra={"task_id": _task_id.get() or "-"})
