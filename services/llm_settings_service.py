import ipaddress
import json
import os
import secrets
import threading
from pathlib import Path
from urllib.parse import urlsplit

from services.llm.llm_service import PROVIDER_DEFAULTS
from services.llm.openai_compatible_provider import LLMProviderError, OpenAICompatibleProvider
from services.storage_service import read_json_list, write_json_list
from services.tongji_account_service import KeyringCredentialStore
from utils.config import LLM_SETTINGS_FILE
from utils.time import now_text


class LLMSettingsError(RuntimeError):
    code = "llm_settings_error"
    message = "模型设置保存失败"

    def __str__(self):
        return super().__str__() if self.args else self.message


class LLMSettingsCredentialError(LLMSettingsError):
    code = "credential_store_unavailable"
    message = "系统凭据库不可用，无法安全保存 API Key"


class LLMKeyringStore(KeyringCredentialStore):
    service_name = "LectureMate-LLM"


def validate_llm_base_url(value):
    parsed = urlsplit(str(value or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise LLMSettingsError("API Base URL 必须是无凭据的 HTTP(S) 地址")
    if parsed.fragment or parsed.query:
        raise LLMSettingsError("API Base URL 不允许携带查询参数或片段")
    hostname = parsed.hostname.rstrip(".").lower()
    blocked_names = {"localhost", "metadata.google.internal", "metadata.google.com"}
    if hostname in blocked_names or hostname.endswith((".localhost", ".local", ".internal")):
        raise LLMSettingsError("API Base URL 不允许指向本机或内部地址")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address and (address.is_private or address.is_loopback or address.is_link_local or address.is_reserved or address.is_unspecified):
        raise LLMSettingsError("API Base URL 不允许指向本机或内部地址")
    if parsed.scheme == "http" and os.getenv("LLM_ALLOW_INSECURE_HTTP", "").lower() not in {"1", "true", "yes"}:
        raise LLMSettingsError("自定义模型地址必须使用 HTTPS")
    return parsed.geturl().rstrip("/")


class LLMSettingsService:
    def __init__(self, settings_file=None, credential_store=None):
        self.settings_file = Path(settings_file or LLM_SETTINGS_FILE)
        self.credential_store = credential_store or LLMKeyringStore()
        self._lock = threading.RLock()

    @staticmethod
    def _credential_key(owner_user_id):
        return f"{owner_user_id}:api_key"

    def _read(self):
        if not self.settings_file.exists():
            return []
        return read_json_list(self.settings_file, "模型设置读取失败")

    def _write(self, records):
        write_json_list(self.settings_file, records)

    def _read_key(self, owner_user_id):
        try:
            return self.credential_store.get(self._credential_key(owner_user_id)) or ""
        except Exception as exc:
            raise LLMSettingsCredentialError() from exc

    def _public(self, owner_user_id, record=None):
        record = record or {}
        provider = str(record.get("provider") or "deepseek").lower()
        defaults = PROVIDER_DEFAULTS[provider]
        return {
            "provider": provider,
            "base_url": str(record.get("base_url") or defaults["base_url"]),
            "model": str(record.get("model") or defaults["model"]),
            "temperature": float(record.get("temperature", 0.2)),
            "api_key_configured": bool(self._read_key(owner_user_id)),
        }

    def get(self, owner_user_id):
        owner_user_id = str(owner_user_id)
        with self._lock:
            record = next((item for item in self._read() if item.get("owner_user_id") == owner_user_id), None)
            return self._public(owner_user_id, record)

    def save(self, owner_user_id, values):
        owner_user_id = str(owner_user_id)
        provider = str(values.get("provider") or "deepseek").strip().lower()
        if provider not in PROVIDER_DEFAULTS:
            raise LLMSettingsError("不支持的模型服务商")
        defaults = PROVIDER_DEFAULTS[provider]
        base_url = validate_llm_base_url(values.get("base_url") or defaults["base_url"])
        model = str(values.get("model") or defaults["model"]).strip()
        if not base_url or len(base_url) > 500 or not base_url.startswith(("https://", "http://")):
            raise LLMSettingsError("API Base URL 格式不正确")
        if not model or len(model) > 200:
            raise LLMSettingsError("模型名称格式不正确")
        try:
            temperature = float(values.get("temperature", 0.2))
        except (TypeError, ValueError) as exc:
            raise LLMSettingsError("temperature 格式不正确") from exc
        if not 0 <= temperature <= 2:
            raise LLMSettingsError("temperature 必须在 0 到 2 之间")
        api_key = values.get("api_key")
        if api_key is not None:
            api_key = str(api_key).strip()
            if len(api_key) > 500:
                raise LLMSettingsError("API Key 格式不正确")
        record = {"owner_user_id": owner_user_id, "provider": provider, "base_url": base_url, "model": model, "temperature": temperature, "updated_at": now_text()}
        with self._lock:
            records = [item for item in self._read() if item.get("owner_user_id") != owner_user_id]
            records.append(record)
            if api_key:
                try:
                    self.credential_store.set(self._credential_key(owner_user_id), api_key)
                except Exception as exc:
                    raise LLMSettingsCredentialError() from exc
            self._write(records)
            return self._public(owner_user_id, record)

    def delete_key(self, owner_user_id):
        with self._lock:
            try:
                self.credential_store.delete(self._credential_key(str(owner_user_id)))
            except Exception as exc:
                raise LLMSettingsCredentialError() from exc
            return self.get(owner_user_id)

    def connection_config(self, owner_user_id, values=None):
        result = self.get(owner_user_id) if values is None else self._public(owner_user_id, {**self.get(owner_user_id), **values})
        validate_llm_base_url(result["base_url"])
        api_key = self._read_key(owner_user_id)
        pending_key = str((values or {}).get("api_key") or "").strip()
        return {**result, "api_key": pending_key or api_key}

    @staticmethod
    def _request_base_url(raw_url):
        if not isinstance(raw_url, str) or not raw_url.strip() or len(raw_url) > 500:
            raise LLMSettingsError("请填写有效的 API Base URL")
        try:
            return validate_llm_base_url(raw_url)
        except ValueError as exc:
            raise LLMSettingsError("API Base URL 格式不正确") from exc

    def _request_api_key(self, owner_user_id, base_url, pending_key):
        if not isinstance(pending_key, str) or len(pending_key) > 500:
            raise LLMSettingsError("API Key 格式不正确")
        api_key = pending_key.strip()
        if not api_key:
            with self._lock:
                if base_url == self.get(owner_user_id)["base_url"].rstrip("/"):
                    api_key = self._read_key(owner_user_id)
        if not api_key:
            raise LLMSettingsError("请填写此地址的 API Key")
        return api_key

    def list_models(self, owner_user_id, values):
        base_url = self._request_base_url(values.get("base_url"))
        api_key = self._request_api_key(owner_user_id, base_url, values.get("api_key", ""))
        return OpenAICompatibleProvider(base_url, api_key, model="", timeout=10, max_retries=0).list_models()

    def _test_client(self, owner_user_id, values):
        values = values or {}
        saved = self.get(owner_user_id)
        provider = values.get("provider", saved["provider"])
        if not isinstance(provider, str) or provider not in PROVIDER_DEFAULTS:
            raise LLMSettingsError("不支持的模型服务商")
        base_url = self._request_base_url(values.get("base_url", saved["base_url"]))
        model = values.get("model", saved["model"])
        if not isinstance(model, str) or not model.strip() or len(model) > 200:
            raise LLMSettingsError("请先选择或填写模型 ID")
        model = model.strip()
        api_key = self._request_api_key(owner_user_id, base_url, values.get("api_key", ""))
        client = OpenAICompatibleProvider(base_url, api_key, model, timeout=10, max_retries=0)
        return client, {**saved, "provider": provider, "base_url": base_url, "model": model}

    def test_connection(self, owner_user_id, values=None):
        client, config = self._test_client(owner_user_id, values)
        client.generate("Reply with OK.", "connection test", temperature=0)
        return {**config, "chat_completions_compatible": True}

    def test_tool_calling(self, owner_user_id, values=None):
        client, _ = self._test_client(owner_user_id, values)
        tool_name = "lecturemate_probe"
        expected_arguments = {"mode": "check"}
        tools = [{"type": "function", "function": {
            "name": tool_name,
            "description": "Returns a synthetic verification code for a tool-calling test.",
            "parameters": {
                "type": "object", "properties": {"mode": {"type": "string", "enum": ["check"]}},
                "required": ["mode"], "additionalProperties": False,
            },
        }}]
        prompt = f'Call {tool_name} once with mode "check". After receiving the tool result, copy its code into your final text reply.'
        messages = [{"role": "user", "content": prompt}]
        first = client.generate_with_tools(messages, tools, temperature=0)
        calls = first["tool_calls"]
        if len(calls) != 1 or calls[0]["name"] != tool_name or calls[0]["arguments"] != expected_arguments:
            raise LLMProviderError("模型未返回预期的函数调用。", "LLM_TOOL_CALL_MISMATCH")

        call = calls[0]
        code = f"probe-{secrets.token_hex(6)}"
        final = client.generate_with_tools([
            *messages,
            {"role": "assistant", "content": first["content"], "tool_calls": [{
                "id": call["id"], "type": "function", "function": {
                    "name": call["name"], "arguments": json.dumps(call["arguments"]),
                },
            }]},
            {"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"code": code})},
        ], tools, temperature=0)
        if final["tool_calls"] or code not in final["content"]:
            raise LLMProviderError("模型未按预期读取测试函数的返回值。", "LLM_TOOL_RESULT_MISMATCH")
        return {"tool_calling_compatible": True}


_settings_service = None


def get_llm_settings_service():
    global _settings_service
    if _settings_service is None:
        _settings_service = LLMSettingsService()
    return _settings_service
