import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar

from services.llm.openai_compatible_provider import LLMProviderError, OpenAICompatibleProvider


_background_connection = ContextVar("background_llm_connection", default=None)


@contextmanager
def background_llm_connection(connection):
    """Bind one user's decrypted LLM connection to the current worker thread only."""
    token = _background_connection.set(dict(connection or {}))
    try:
        yield
    finally:
        _background_connection.reset(token)


class LLMServiceError(RuntimeError):
    def __init__(self, message, status_code=502, *, code=None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


PROVIDER_DEFAULTS = {
    "deepseek": {"base_url": "https://api.deepseek.com", "model": "deepseek-chat"},
    "qwen": {"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus"},
    "tongji": {"base_url": "https://agi.tongji.edu.cn/v1", "model": ""},
    "openai": {"base_url": "https://api.openai.com/v1", "model": ""},
    "custom": {"base_url": "", "model": ""},
}
DEEPSEEK_OFFICIAL_BASE_URLS = frozenset({"https://api.deepseek.com", "https://api.deepseek.com/v1"})


def _environment_config():
    provider = os.getenv("LLM_PROVIDER", "deepseek").strip().lower()
    if provider not in PROVIDER_DEFAULTS:
        provider = "deepseek"
    defaults = PROVIDER_DEFAULTS[provider]
    return {
        "provider": provider,
        "base_url": os.getenv("LLM_BASE_URL") or defaults["base_url"],
        "model": os.getenv("LLM_MODEL") or defaults["model"],
        "api_key": os.getenv("LLM_API_KEY"),
        "temperature": float(os.getenv("LLM_TEMPERATURE", "0.2")),
    }


def get_llm_service(config=None):
    if config is not None:
        return LLMService(**{**_environment_config(), **config})
    worker_connection = _background_connection.get()
    if worker_connection is not None:
        return LLMService(**{key: worker_connection[key] for key in ("provider", "base_url", "model", "api_key", "temperature")})
    from flask import has_request_context
    from services.auth_service import current_user_id
    if has_request_context() and current_user_id():
        try:
            from services.llm_settings_service import get_llm_settings_service
            user_config = get_llm_settings_service().connection_config(current_user_id())
            return LLMService(**{key: user_config[key] for key in ("provider", "base_url", "model", "api_key", "temperature")})
        except Exception as exc:
            raise LLMServiceError("无法读取模型配置，请检查模型设置后重试。", 503,
                                  code="LLM_CONFIG_UNAVAILABLE") from exc
    return LLMService(**_environment_config())


class LLMService:
    def __init__(self, provider="deepseek", base_url="", model="", api_key="", temperature=0.2, client_factory=None):
        provider = str(provider or "deepseek").strip().lower()
        if provider not in PROVIDER_DEFAULTS:
            raise LLMServiceError("不支持的模型服务商", 400)
        defaults = PROVIDER_DEFAULTS[provider]
        self.provider = provider
        self.base_url = str(base_url or defaults["base_url"]).strip()
        self.model = str(model or defaults["model"]).strip()
        self.api_key = str(api_key or "").strip()
        self.temperature = float(temperature)
        self.client_factory = client_factory

    def generate_text(self, system_prompt, user_content, temperature=None, *, max_tokens=None, extra_body=None, read_timeout=None):
        try:
            options = {"max_tokens": max_tokens} if max_tokens is not None else {}
            if extra_body is not None:
                options["extra_body"] = extra_body
            if read_timeout is not None:
                options["read_timeout"] = read_timeout
            return OpenAICompatibleProvider(
                self.base_url, self.api_key, self.model, client_factory=self.client_factory
            ).generate(system_prompt, user_content, self.temperature if temperature is None else temperature, **options)
        except LLMProviderError as exc:
            raise LLMServiceError(str(exc), 502) from exc

    def generate_json(self, system_prompt, user_content, temperature=0.1, *, max_tokens=None, disable_thinking=False):
        options = {"max_tokens": max_tokens} if max_tokens is not None else {}
        if (disable_thinking and self.provider == "deepseek" and self.model == "deepseek-flash"
                and self.base_url.rstrip("/") in DEEPSEEK_OFFICIAL_BASE_URLS):
            options["extra_body"] = {"thinking": {"type": "disabled"}}
        text = self.generate_text(system_prompt, user_content, temperature, **options)
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
            text = re.sub(r"\s*```$", "", text)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", text, flags=re.S)
            if not match:
                raise LLMServiceError("模型返回内容不是合法 JSON")
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError as exc:
                raise LLMServiceError("模型返回内容不是合法 JSON") from exc
