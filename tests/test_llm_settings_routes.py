import json
import unittest
from unittest.mock import patch


class LLMSettingsRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import create_app
        cls.app = create_app()
        cls.app.config.update(TESTING=True, SECRET_KEY="llm-settings-route-test")

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = "student"
            session["username"] = "student"

    def test_get_and_save_never_return_api_key(self):
        class Settings:
            def get(self, _user):
                return {"provider": "deepseek", "base_url": "https://api.deepseek.com", "model": "deepseek-chat", "temperature": 0.2, "api_key_configured": True}
            def save(self, _user, _payload):
                return self.get(_user)

        with patch("routes.llm_settings_routes.get_llm_settings_service", return_value=Settings()):
            response = self.client.post("/api/settings/llm", json={"api_key": "secret"})

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("secret", response.get_data(as_text=True))
        self.assertTrue(response.get_json()["data"]["api_key_configured"])

    def test_connection_failure_is_sanitized(self):
        from services.llm.openai_compatible_provider import LLMProviderError

        class Settings:
            def test_connection(self, _user, _payload):
                raise LLMProviderError("provider api_key=secret", "LLM_AUTH_FAILED")

        with patch("routes.llm_settings_routes.get_llm_settings_service", return_value=Settings()):
            response = self.client.post("/api/settings/llm/test", json={"api_key": "secret"})

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json()["data"]["code"], "llm_connection_failed")
        self.assertEqual(response.get_json()["data"]["reason"], "LLM_AUTH_FAILED")
        self.assertIn("API Key", response.get_json()["message"])
        self.assertNotIn("secret", response.get_data(as_text=True))

    def test_chat_compatibility_through_actual_sdk_request_and_response_parsing(self):
        import httpx
        from services.llm_settings_service import LLMSettingsService

        settings = LLMSettingsService(credential_store=unittest.mock.Mock(get=lambda _key: None))
        payload = {"provider": "custom", "base_url": "https://gateway.example/v1", "model": "demo", "api_key": "test-key"}
        for body, status in [({"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}, 200),
                             ({"answer": "OK"}, 502)]:
            with self.subTest(status=status), patch("routes.llm_settings_routes.get_llm_settings_service", return_value=settings), \
                 patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]), \
                 patch.object(httpx.HTTPTransport, "handle_request", return_value=httpx.Response(200, json=body)) as send:
                response = self.client.post("/api/settings/llm/test", json=payload)
                self.assertEqual(response.status_code, status)
                self.assertIn("Chat Completions", response.get_json()["message"])
                data = response.get_json()["data"]
                if status == 200:
                    self.assertTrue(data["chat_completions_compatible"])
                else:
                    self.assertEqual(data["reason"], "LLM_RESPONSE_INVALID")
                self.assertNotIn("test-key", response.get_data(as_text=True))
                outbound = send.call_args.args[0]
                self.assertEqual(outbound.method, "POST")
                self.assertEqual(str(outbound.url), "https://gateway.example/v1/chat/completions")

    def test_tongji_auth_errors_distinguish_missing_and_unknown_keys(self):
        import httpx
        from services.llm_settings_service import LLMSettingsService

        settings = LLMSettingsService(credential_store=unittest.mock.Mock(get=lambda _key: None))
        payload = {"provider": "custom", "base_url": "https://agi.tongji.edu.cn/v1", "model": "deepseek-v4.1-flash", "api_key": "test-key"}
        for path, error, reason in (
            ("models", {"error": {"message": "API密钥不能为空"}}, "LLM_API_KEY_MISSING"),
            ("test", {"message": "API密钥不存在"}, "LLM_API_KEY_UNKNOWN"),
            ("test-tools", {"message": "test-key"}, "LLM_AUTH_FAILED"),
        ):
            with self.subTest(path=path), patch("routes.llm_settings_routes.get_llm_settings_service", return_value=settings), \
                 patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.67.0.251", 443))]), \
                 patch.object(httpx.HTTPTransport, "handle_request", return_value=httpx.Response(403, json=error)) as send:
                response = self.client.post(f"/api/settings/llm/{path}", json=payload)
                self.assertEqual(send.call_args.args[0].headers["authorization"], "Bearer test-key")
                self.assertEqual(response.status_code, 502)
                self.assertEqual(response.get_json()["data"]["reason"], reason)
                self.assertNotIn("test-key", response.get_data(as_text=True))

    def test_tool_calling_requires_invocation_and_reading_the_tool_result(self):
        import httpx
        from services.llm_settings_service import LLMSettingsService

        credentials = unittest.mock.Mock(get=lambda _key: None)
        settings = LLMSettingsService(credential_store=credentials)
        path = "/api/settings/llm/test-tools"
        payload = {"provider": "custom", "base_url": "https://gateway.example/v1", "model": "demo", "api_key": "test-key"}
        for outcome in ("success", "plain_text", "wrong_tool", "wrong_result"):
            def respond(outbound):
                self.assertEqual(outbound.method, "POST")
                self.assertEqual(str(outbound.url), "https://gateway.example/v1/chat/completions")
                self.assertEqual(outbound.headers["authorization"], "Bearer test-key")
                request = json.loads(outbound.content)
                self.assertEqual(request["model"], "demo")
                self.assertEqual(request["tool_choice"], "auto")
                self.assertEqual([tool["function"]["name"] for tool in request["tools"]], ["lecturemate_probe"])
                messages = request["messages"]
                call = {"id": "test-call", "type": "function", "function": {
                    "name": "unexpected_tool" if outcome == "wrong_tool" else "lecturemate_probe",
                    "arguments": '{"mode": "check"}',
                }}
                if len(messages) == 1:
                    if outcome == "plain_text":
                        message, finish = {"content": "OK"}, "stop"
                    else:
                        message, finish = {"content": None, "tool_calls": [call]}, "tool_calls"
                else:
                    self.assertEqual([message["role"] for message in messages], ["user", "assistant", "tool"])
                    self.assertEqual(messages[1]["tool_calls"], [call])
                    self.assertEqual(messages[2]["tool_call_id"], "test-call")
                    code = json.loads(messages[2]["content"])["code"]
                    self.assertNotIn(code, messages[0]["content"])
                    message, finish = {"content": code if outcome == "success" else "OK"}, "stop"
                return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": finish}]})

            with self.subTest(outcome=outcome), patch("routes.llm_settings_routes.get_llm_settings_service", return_value=settings), \
                 patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]), \
                 patch.object(httpx.HTTPTransport, "handle_request", side_effect=respond) as send:
                response = self.client.post(path, json=payload)
                data = response.get_json()["data"]
                if outcome == "success":
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(data, {"tool_calling_compatible": True})
                else:
                    reason = "LLM_TOOL_RESULT_MISMATCH" if outcome == "wrong_result" else "LLM_TOOL_CALL_MISMATCH"
                    self.assertEqual(response.status_code, 502)
                    self.assertEqual(data, {"code": "llm_tool_test_failed", "reason": reason})
                self.assertEqual(send.call_count, 1 if outcome in {"plain_text", "wrong_tool"} else 2)
                self.assertNotIn("test-key", response.get_data(as_text=True))
        credentials.set.assert_not_called()

    def test_tool_calling_requires_login_and_csrf(self):
        path = "/api/settings/llm/test-tools"
        with patch("routes.llm_settings_routes.get_llm_settings_service") as settings:
            self.assertEqual(self.app.test_client().post(path, json={}).status_code, 401)
            self.assertEqual(self.client.post(path, json={}, auto_csrf=False).status_code, 403)
            settings.assert_not_called()

    def test_models_requires_login_and_csrf_and_returns_only_model_ids(self):
        path = "/api/settings/llm/models"
        payload = {"base_url": "https://gateway.example/v1", "api_key": "test-key"}
        with patch("routes.llm_settings_routes.get_llm_settings_service") as settings:
            lookup = settings.return_value.list_models
            lookup.return_value = ["model-a"]
            self.assertEqual(self.app.test_client().post(path, json=payload).status_code, 401)
            self.assertEqual(self.client.post(path, json=payload, auto_csrf=False).status_code, 403)
            lookup.assert_not_called()
            response = self.client.post(path, json=payload)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["data"], {"models": ["model-a"]})
            self.assertNotIn("test-key", response.get_data(as_text=True))
            lookup.assert_called_once_with("student", payload)
