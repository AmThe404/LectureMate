import unittest
from unittest.mock import patch


class OpenAICompatibleProviderTests(unittest.TestCase):
    def test_lecture_notes_extend_only_the_model_read_timeout(self):
        import json

        import httpx

        from services.llm.business import generate_lecture_notes, rewrite_note_content
        from services.llm.llm_service import background_llm_connection

        connection = {
            "provider": "deepseek", "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash", "api_key": "test-key", "temperature": 0.2,
        }
        response = httpx.Response(200, json={"choices": [
            {"finish_reason": "stop", "message": {"role": "assistant", "content": "# 矩阵"}},
        ]})
        with background_llm_connection(connection), \
             patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]), \
             patch.object(httpx.HTTPTransport, "handle_request", return_value=response) as send:
            self.assertEqual(generate_lecture_notes("矩阵转写", "课堂时间线"), "# 矩阵")
            self.assertEqual(rewrite_note_content("矩阵笔记"), "# 矩阵")

        lecture_request, rewrite_request = [call.args[0] for call in send.call_args_list]
        self.assertEqual(lecture_request.extensions["timeout"], {
            "connect": 30, "read": 75, "write": 30, "pool": 30,
        })
        self.assertEqual(rewrite_request.extensions["timeout"]["read"], 30)
        payload = json.loads(lecture_request.content)
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertNotIn("thinking", payload)
        self.assertNotIn("reasoning_effort", payload)

    def test_lists_model_ids_from_configured_base_url_without_a_selected_model(self):
        import httpx
        from services.llm.openai_compatible_provider import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider("https://gateway.example/v1", "test-key", "", max_retries=0)
        response = httpx.Response(200, json={"object": "list", "data": [
            {"id": "model-b"}, {"id": "model-a"}, {"id": "model-b"}, {"id": ""}, {"id": "x" * 201},
        ]})
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]), \
             patch.object(httpx.HTTPTransport, "handle_request", return_value=response) as send:
            self.assertEqual(provider.list_models(), ["model-a", "model-b"])
        request = send.call_args.args[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(str(request.url), "https://gateway.example/v1/models")
        self.assertEqual(request.headers["authorization"], "Bearer test-key")

    def test_truncated_or_filtered_text_is_never_returned_as_complete(self):
        from types import SimpleNamespace
        from services.llm.openai_compatible_provider import LLMProviderError, OpenAICompatibleProvider
        for reason in ['length', 'content_filter']:
            completion = SimpleNamespace(choices=[SimpleNamespace(
                finish_reason=reason, message=SimpleNamespace(content='不完整的正文'))])
            client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_: completion)))
            provider = OpenAICompatibleProvider('https://api.example/v1', 'test', 'model', client_factory=lambda **_: client)
            with self.subTest(reason=reason), self.assertRaises(LLMProviderError) as caught:
                provider.generate('改写', '正文')
            self.assertEqual(caught.exception.code, 'LLM_RESPONSE_INCOMPLETE')

    def test_official_https_endpoint_accepts_proxy_fake_ip_only(self):
        import httpx
        from services.llm.openai_compatible_provider import OpenAICompatibleProvider

        for host, address, allowed in (
            ("api.deepseek.com", "198.18.0.93", True),
            ("api.deepseek.com", "127.0.0.1", False),
            ("api.deepseek.com", "10.0.0.1", False),
            ("api.deepseek.com", "169.254.169.254", False),
            ("custom.example", "198.18.0.93", False),
            ("api.deepseek.com.attacker.example", "198.18.0.93", False),
            ("api.deepseek.com:8443", "198.18.0.93", False),
        ):
            with self.subTest(host=host, address=address):
                client = OpenAICompatibleProvider(f"https://{host}", "secret", "model")._client()
                with client, patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", (address, 443))]), \
                     patch.object(httpx.HTTPTransport, "handle_request", return_value=httpx.Response(200)) as send:
                    if allowed:
                        self.assertEqual(client._client.get(f"https://{host}/v1").status_code, 200)
                        send.assert_called_once()
                    else:
                        with self.assertRaises(httpx.InvalidURL):
                            client._client.get(f"https://{host}/v1")
                        send.assert_not_called()

    def test_official_endpoint_fake_ip_does_not_allow_mixed_private_dns_records(self):
        import httpx
        from services.llm.openai_compatible_provider import OpenAICompatibleProvider
        client = OpenAICompatibleProvider("https://api.deepseek.com", "secret", "model")._client()
        with client, patch("socket.getaddrinfo", return_value=[
                (2, 1, 6, "", ("198.18.0.93", 443)), (2, 1, 6, "", ("10.0.0.1", 443))]), \
                patch.object(httpx.HTTPTransport, "handle_request") as send:
            with self.assertRaises(httpx.InvalidURL):
                client._client.get("https://api.deepseek.com/v1")
            send.assert_not_called()

    def test_tongji_gateway_only_allows_its_exact_https_host_and_known_private_addresses(self):
        import httpx
        from services.llm.openai_compatible_provider import OpenAICompatibleProvider

        for base_url, addresses, allowed in (
            ("https://agi.tongji.edu.cn", ("10.67.0.251", "10.67.0.252"), True),
            ("https://agi.tongji.edu.cn:443", ("10.67.0.252",), True),
            ("https://agi.tongji.edu.cn", ("10.67.0.251", "10.67.0.253"), False),
            ("https://agi.tongji.edu.cn", ("127.0.0.1",), False),
            ("https://agi.tongji.edu.cn.example.com", ("10.67.0.251",), False),
            ("https://gateway.example", ("10.67.0.251",), False),
            ("https://agi.tongji.edu.cn:8443", ("10.67.0.251",), False),
            ("http://agi.tongji.edu.cn", ("10.67.0.251",), False),
            ("https://10.67.0.251", ("10.67.0.251",), False),
        ):
            with self.subTest(base_url=base_url, addresses=addresses):
                client = OpenAICompatibleProvider(base_url, "test-key", "model")._client()
                dns = [(2, 1, 6, "", (address, 443)) for address in addresses]
                with client, patch("socket.getaddrinfo", return_value=dns), \
                     patch.object(httpx.HTTPTransport, "handle_request", return_value=httpx.Response(200)) as send:
                    if allowed:
                        self.assertEqual(client._client.get(f"{base_url}/v1/models").status_code, 200)
                        send.assert_called_once()
                    else:
                        with self.assertRaises(httpx.InvalidURL):
                            client._client.get(f"{base_url}/v1/models")
                        send.assert_not_called()

    def test_default_client_does_not_follow_redirects(self):
        from services.llm.openai_compatible_provider import OpenAICompatibleProvider

        captured = {}
        class FakeOpenAI:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        with patch("openai.OpenAI", FakeOpenAI):
            OpenAICompatibleProvider("https://api.example/v1", "secret", "model")._client()
        self.assertFalse(captured["http_client"].follow_redirects)
        self.assertEqual(captured["http_client"]._transport.__class__.__name__, "SafeHTTPTransport")

    def test_tool_calling_normalizes_function_calls(self):
        from services.llm.openai_compatible_provider import OpenAICompatibleProvider

        class Completions:
            def create(self, **kwargs):
                return type("Completion", (), {"choices": [type("Choice", (), {
                    "message": type("Message", (), {"content": "", "tool_calls": [type("Call", (), {
                        "id": "call-1", "type": "function", "function": type("Function", (), {
                            "name": "search_courses", "arguments": '{"query":"矩阵"}'
                        })()
                    })()]})()
                })()]})()

        provider = OpenAICompatibleProvider("https://api.example/v1", "secret", "model",
                                            client_factory=lambda **_: type("Client", (), {
                                                "chat": type("Chat", (), {"completions": Completions()})()
                                            })())
        result = provider.generate_with_tools([], [], temperature=0)
        self.assertEqual(result["tool_calls"][0]["name"], "search_courses")
        self.assertEqual(result["tool_calls"][0]["arguments"], {"query": "矩阵"})

    def test_tool_calling_rejects_malformed_response_and_duplicate_ids(self):
        from services.llm.openai_compatible_provider import LLMProviderError, OpenAICompatibleProvider

        responses = [
            type("Completion", (), {"choices": []})(),
            type("Completion", (), {"choices": [type("Choice", (), {"message": None})()]})(),
            type("Completion", (), {"choices": [type("Choice", (), {"message": type("Message", (), {
                "content": "", "tool_calls": [type("Call", (), {"id": "same", "type": "function", "function": type("Function", (), {"name": "a", "arguments": "{}"})()})(),
                                                       type("Call", (), {"id": "same", "type": "function", "function": type("Function", (), {"name": "b", "arguments": "{}"})()})()]
            })()})()]})(),
        ]
        for response in responses:
            class Completions:
                def create(self, **kwargs):
                    return response
            provider = OpenAICompatibleProvider("https://api.example/v1", "secret", "model",
                                                client_factory=lambda **_: type("Client", (), {
                                                    "chat": type("Chat", (), {"completions": Completions()})()
                                                })())
            with self.assertRaisesRegex(LLMProviderError, "Tool Calling"):
                provider.generate_with_tools([], [])
    def test_background_connection_config_is_used_without_a_request_context(self):
        from services.llm.llm_service import background_llm_connection, get_llm_service

        with background_llm_connection({
            "provider": "custom", "base_url": "https://api.example/v1", "model": "worker-model", "api_key": "worker-key", "temperature": 0.4,
        }):
            service = get_llm_service()

        self.assertEqual(service.base_url, "https://api.example/v1")
        self.assertEqual(service.model, "worker-model")
        self.assertEqual(service.api_key, "worker-key")
        self.assertEqual(service.temperature, 0.4)

    def test_uses_configured_connection_and_returns_text(self):
        from services.llm.openai_compatible_provider import OpenAICompatibleProvider

        received = {}

        class Completions:
            def create(self, **kwargs):
                received.update(kwargs)
                return type("Completion", (), {"choices": [type("Choice", (), {"message": type("Message", (), {"content": "模型结果"})()})()]})()

        class Client:
            chat = type("Chat", (), {"completions": Completions()})()

        provider = OpenAICompatibleProvider(
            base_url="https://api.example/v1",
            api_key="secret",
            model="test-model",
            client_factory=lambda **kwargs: received.update(client=kwargs) or Client(),
        )

        with self.assertLogs("lecturemate.processing", level="INFO") as logs:
            result = provider.generate("system", "user", temperature=0.3)

        self.assertEqual(result, "模型结果")
        self.assertIn("llm_request_start", "\n".join(logs.output))
        self.assertIn("llm_request_returned", "\n".join(logs.output))
        self.assertIn("llm_response_ready", "\n".join(logs.output))
        self.assertEqual(received["client"], {"api_key": "secret", "base_url": "https://api.example/v1", "timeout": 30})
        self.assertEqual(received["model"], "test-model")
        self.assertEqual(received["temperature"], 0.3)

    def test_masks_provider_failures_and_rejects_empty_responses(self):
        from services.llm.openai_compatible_provider import LLMProviderError, OpenAICompatibleProvider

        class FailingClient:
            chat = type("Chat", (), {"completions": type("Completions", (), {"create": lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("api_key=secret"))})()})()

        provider = OpenAICompatibleProvider("https://api.example/v1", "secret", "model", client_factory=lambda **_kwargs: FailingClient())

        with self.assertRaisesRegex(LLMProviderError, "模型服务请求失败") as context:
            provider.generate("system", "user")

        self.assertNotIn("secret", str(context.exception))
