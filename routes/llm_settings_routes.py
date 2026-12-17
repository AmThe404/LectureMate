from flask import Blueprint, request

from services.auth_service import current_user_id, login_required_api
from services.llm.openai_compatible_provider import LLMProviderError, TONGJI_LLM_HOST
from services.llm_settings_service import LLMSettingsError, get_llm_settings_service
from services.processing_diagnostics import processing_error
from utils.response import api_response


llm_settings_bp = Blueprint("llm_settings", __name__, url_prefix="/api/settings/llm")

CONNECTION_HINTS = {
    "LLM_AUTH_FAILED": "服务拒绝认证，请检查 API Key 和模型访问权限。",
    "LLM_API_KEY_MISSING": "同济平台未收到 API Key，请填写平台签发的完整密钥。",
    "LLM_API_KEY_UNKNOWN": "同济平台找不到这个 API Key，请核对或重新复制平台签发的完整密钥。",
    "LLM_RATE_LIMITED": "服务限制了请求，请检查额度或稍后重试。",
    "LLM_ADDRESS_BLOCKED": "服务地址被安全检查拦截，请检查 API Base URL。",
    "LLM_CONNECTION_FAILED": "无法连接服务，请检查地址、网络或代理。",
    "LLM_TIMEOUT": "请求超时，请检查网络或稍后重试。",
}
CHAT_TEST_HINTS = {
    **CONNECTION_HINTS,
    "LLM_RESPONSE_INVALID": "服务未返回有效的 Chat Completions 文本回复。",
    "LLM_RESPONSE_INCOMPLETE": "服务返回的文本回复不完整。",
}


def _connection_reason(error, hints):
    upstream = error.__cause__
    response = getattr(upstream, "response", None)
    if response is not None and response.status_code in {401, 403} and response.request.url.host == TONGJI_LLM_HOST:
        body = getattr(upstream, "body", None)
        if isinstance(body, dict):
            body = body.get("error", body)
        if isinstance(body, dict):
            message = body.get("message")
            if message == "API密钥不能为空":
                return "LLM_API_KEY_MISSING"
            if message == "API密钥不存在":
                return "LLM_API_KEY_UNKNOWN"
    return error.code if error.code in hints else processing_error(upstream or error, "notes")["code"]
TOOL_TEST_HINTS = {
    **CHAT_TEST_HINTS,
    "LLM_RESPONSE_INVALID": "服务未返回有效的函数调用或最终回复。",
    "LLM_TOOL_CALL_MISMATCH": "模型未返回预期的函数调用。",
    "LLM_TOOL_RESULT_MISMATCH": "模型未按预期读取测试函数的返回值。",
}


def _settings_error(error):
    return api_response(False, str(error), {"code": error.code}, 503 if error.code == "credential_store_unavailable" else 400)


@llm_settings_bp.route("", methods=["GET", "POST"])
@login_required_api
def settings():
    service = get_llm_settings_service()
    try:
        if request.method == "GET":
            return api_response(True, "已获取模型设置", service.get(current_user_id()))
        return api_response(True, "模型设置已保存", service.save(current_user_id(), request.get_json(silent=True) or {}))
    except LLMSettingsError as exc:
        return _settings_error(exc)


@llm_settings_bp.route("/test", methods=["POST"])
@login_required_api
def test_connection():
    values = request.get_json(silent=True)
    if values is not None and not isinstance(values, dict):
        return _settings_error(LLMSettingsError("请提交模型连接配置"))
    try:
        data = get_llm_settings_service().test_connection(current_user_id(), values)
    except LLMSettingsError as exc:
        return _settings_error(exc)
    except LLMProviderError as exc:
        reason = _connection_reason(exc, CHAT_TEST_HINTS)
        hint = CHAT_TEST_HINTS.get(reason, "请检查此地址是否提供 /chat/completions，以及模型 ID 是否可用。")
        return api_response(False, f"未能验证 Chat Completions 兼容性。{hint}",
                            {"code": "llm_connection_failed", "reason": reason}, 502)
    return api_response(True, "已验证 OpenAI 兼容的 Chat Completions，可生成文本。", data)


@llm_settings_bp.route("/test-tools", methods=["POST"])
@login_required_api
def test_tool_calling():
    values = request.get_json(silent=True)
    if values is not None and not isinstance(values, dict):
        return _settings_error(LLMSettingsError("请提交模型连接配置"))
    try:
        data = get_llm_settings_service().test_tool_calling(current_user_id(), values)
    except LLMSettingsError as exc:
        return _settings_error(exc)
    except LLMProviderError as exc:
        reason = _connection_reason(exc, TOOL_TEST_HINTS)
        hint = TOOL_TEST_HINTS.get(reason, "请检查当前服务和模型是否支持 OpenAI 兼容的 Tool Calling。")
        return api_response(False, f"未能验证函数调用。{hint}",
                            {"code": "llm_tool_test_failed", "reason": reason}, 502)
    return api_response(True, "已验证函数调用，模型可发起调用并读取返回值。", data)


@llm_settings_bp.route("/models", methods=["POST"])
@login_required_api
def list_models():
    values = request.get_json(silent=True)
    if not isinstance(values, dict):
        return _settings_error(LLMSettingsError("请提交模型服务地址"))
    try:
        models = get_llm_settings_service().list_models(current_user_id(), values)
    except LLMSettingsError as exc:
        return _settings_error(exc)
    except LLMProviderError as exc:
        reason = _connection_reason(exc, CONNECTION_HINTS)
        message = CONNECTION_HINTS.get(reason, str(exc))
        return api_response(False, message, {"code": "llm_model_list_failed", "reason": reason}, 502)
    return api_response(True, "已获取模型列表", {"models": models})


@llm_settings_bp.route("/api-key", methods=["DELETE"])
@login_required_api
def delete_api_key():
    try:
        return api_response(True, "API Key 已清除", get_llm_settings_service().delete_key(current_user_id()))
    except LLMSettingsError as exc:
        return _settings_error(exc)
