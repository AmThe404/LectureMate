import json
import ipaddress
import socket

import httpx

from services.processing_diagnostics import log_processing_event


MAX_TOOL_REPLY_CHARS = 100_000
# Tongji campus DNS returns private endpoints for its official HTTPS API.
TONGJI_LLM_HOST = "agi.tongji.edu.cn"
TONGJI_LLM_ADDRESSES = frozenset({ipaddress.ip_address("10.67.0.251"), ipaddress.ip_address("10.67.0.252")})


class LLMProviderError(RuntimeError):
    """Safe error suitable for API responses and persisted status."""

    def __init__(self, message, code="LLM_PROCESSING_FAILED"):
        super().__init__(message)
        self.code = code


class OpenAICompatibleProvider:
    def __init__(self, base_url, api_key, model, timeout=30, client_factory=None, max_retries=None):
        self.base_url = str(base_url or "").strip()
        self.api_key = str(api_key or "").strip()
        self.model = str(model or "").strip()
        self.timeout = max(1, int(timeout))
        self.client_factory = client_factory
        self.max_retries = max_retries

    def _client(self, *, require_model=True):
        if not self.api_key:
            raise LLMProviderError("未配置模型 API Key")
        if not self.base_url or (require_model and not self.model):
            raise LLMProviderError("模型配置不完整")
        if self.client_factory:
            return self.client_factory(api_key=self.api_key, base_url=self.base_url, timeout=self.timeout)
        try:
            from openai import DefaultHttpxClient, OpenAI
        except ImportError as exc:
            raise LLMProviderError("openai 依赖未安装") from exc
        class SafeHTTPTransport(httpx.HTTPTransport):
            def handle_request(self, request):
                addresses = socket.getaddrinfo(request.url.host, request.url.port or 443, type=socket.SOCK_STREAM)
                for address in addresses:
                    target = ipaddress.ip_address(address[4][0])
                    standard_https = request.url.scheme == "https" and request.url.port in {None, 443}
                    if standard_https and request.url.host == TONGJI_LLM_HOST and target in TONGJI_LLM_ADDRESSES:
                        continue
                    # Local DNS proxies can map public provider names to the
                    # benchmarking range. Trust only exact built-in HTTPS hosts;
                    # custom hosts, other private ranges and redirects stay blocked.
                    if (target.version == 4 and target in ipaddress.ip_network("198.18.0.0/15")
                            and standard_https
                            and request.url.host in {"api.deepseek.com", "api.openai.com", "dashscope.aliyuncs.com"}):
                        continue
                    if target.is_private or target.is_loopback or target.is_link_local or target.is_reserved or target.is_unspecified:
                        raise httpx.InvalidURL("模型服务地址解析到不安全的内部地址")
                return super().handle_request(request)

        return OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout,
            **({"max_retries": self.max_retries} if self.max_retries is not None else {}),
            http_client=DefaultHttpxClient(follow_redirects=False, transport=SafeHTTPTransport()),
        )

    def list_models(self):
        try:
            with self._client(require_model=False) as client:
                models = self._value(client.models.list(), "data")
            if not isinstance(models, list):
                raise ValueError("Invalid model list")
            model_ids = (self._value(model, "id") for model in models)
            return sorted({model_id for model_id in model_ids
                           if isinstance(model_id, str) and model_id == model_id.strip() and 0 < len(model_id) <= 200})
        except Exception as exc:
            raise LLMProviderError("无法获取模型列表，请检查地址和 API Key，也可以手动填写模型 ID") from exc

    def generate(self, system_prompt, user_content, temperature=0.2, *, max_tokens=None, extra_body=None, read_timeout=None):
        try:
            timeout_options = {"timeout": httpx.Timeout(self.timeout, read=read_timeout)} if read_timeout is not None else {}
            log_processing_event("llm_request_start")
            completion = self._client().chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": str(system_prompt)},
                    {"role": "user", "content": str(user_content)},
                ],
                temperature=temperature,
                **({"max_tokens": max_tokens} if max_tokens is not None else {}),
                **({"extra_body": extra_body} if extra_body is not None else {}),
                **timeout_options,
            )
            log_processing_event("llm_request_returned")
            if self._value(completion.choices[0], 'finish_reason') not in (None, 'stop'):
                raise LLMProviderError('模型未完整生成内容，请缩小范围后重试', 'LLM_RESPONSE_INCOMPLETE')
            content = completion.choices[0].message.content
            if content is not None and not isinstance(content, str):
                raise ValueError("Invalid model response content")
        except LLMProviderError as exc:
            log_processing_event("llm_request_exception", error=exc)
            raise
        except Exception as exc:
            log_processing_event("llm_request_exception", error=exc)
            from services.processing_diagnostics import processing_error
            details = processing_error(exc, "notes")
            raise LLMProviderError(details["message"], details["code"]) from exc
        text = str(content or "").strip()
        if not text:
            log_processing_event("llm_response_empty")
            raise LLMProviderError("模型返回内容为空", "LLM_RESPONSE_INVALID")
        log_processing_event("llm_response_ready")
        return text

    @staticmethod
    def _value(item, key, default=None):
        if isinstance(item, dict):
            return item.get(key, default)
        return getattr(item, key, default)

    def generate_with_tools(self, messages, tools, *, tool_choice="auto", temperature=0.2):
        """Execute one OpenAI-compatible Tool Calling turn and normalize its response."""
        try:
            params = {"model": self.model, "messages": messages, "temperature": temperature}
            if tools:
                # An empty tool payload is not a valid request on every
                # OpenAI-compatible endpoint; omit it instead of sending [].
                params["tools"] = tools
                params["tool_choice"] = tool_choice
            response = self._client().chat.completions.create(**params)
            choices = self._value(response, "choices")
            if not isinstance(choices, list) or not choices:
                raise ValueError("empty choices")
            finish_reason = self._value(choices[0], "finish_reason")
            # Some compatible providers omit this field; preserve that existing
            # protocol, but never accept an explicit incomplete finish.
            if finish_reason not in (None, "stop", "tool_calls"):
                raise LLMProviderError("模型未完整生成回答，请缩小范围后重试", "LLM_RESPONSE_INCOMPLETE")
            message = self._value(choices[0], "message")
            if message is None:
                raise ValueError("missing message")
            content = self._value(message, "content", "")
            if content is None:
                content = ""
            if not isinstance(content, str):
                raise ValueError("invalid message content")
            if len(content) > MAX_TOOL_REPLY_CHARS:
                raise LLMProviderError("模型回答过长，请缩小提问范围后重试", "LLM_RESPONSE_TOO_LARGE")
            raw_calls = self._value(message, "tool_calls", [])
            if raw_calls is None:
                raw_calls = []
            if not isinstance(raw_calls, list):
                raise ValueError("invalid tool_calls")
            calls = []
            call_ids = set()
            for raw_call in raw_calls:
                if self._value(raw_call, "type") != "function":
                    raise ValueError("invalid tool call type")
                call_id = self._value(raw_call, "id")
                function = self._value(raw_call, "function")
                name = self._value(function, "name") if function is not None else None
                raw_arguments = self._value(function, "arguments") if function is not None else None
                if (not isinstance(call_id, str) or not call_id.strip() or call_id in call_ids
                        or not isinstance(name, str) or not name.strip()
                        or not isinstance(raw_arguments, str) or not raw_arguments.strip()):
                    raise ValueError("invalid tool call fields")
                try:
                    arguments = json.loads(raw_arguments)
                except (TypeError, ValueError) as exc:
                    raise ValueError("invalid tool arguments") from exc
                if not isinstance(arguments, dict):
                    raise ValueError("tool arguments must be an object")
                call_ids.add(call_id)
                calls.append({"id": call_id, "name": name.strip(), "arguments": arguments})
            if ((finish_reason == "tool_calls" and not calls)
                    or (finish_reason == "stop" and calls)):
                raise LLMProviderError("模型返回的完成状态无效，请重试", "LLM_RESPONSE_INVALID")
            if not calls and not content.strip():
                raise ValueError("empty assistant response")
            return {"content": content, "tool_calls": calls}
        except LLMProviderError:
            raise
        except Exception as exc:
            from services.processing_diagnostics import processing_error
            details = processing_error(exc, 'notes')
            raise LLMProviderError("模型不支持 Tool Calling 或 Tool Calling 请求失败", details['code']) from exc
