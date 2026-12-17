import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class LLMSettingsServiceTests(unittest.TestCase):
    def test_settings_are_isolated_and_never_expose_api_key(self):
        from services.llm_settings_service import LLMSettingsService

        class Credentials:
            def __init__(self): self.values = {}
            def set(self, key, value): self.values[key] = value
            def get(self, key): return self.values.get(key)
            def delete(self, key): self.values.pop(key, None)

        with tempfile.TemporaryDirectory() as workspace:
            path = Path(workspace) / "llm_settings.json"
            credentials = Credentials()
            service = LLMSettingsService(settings_file=path, credential_store=credentials)

            saved = service.save("user-a", {"provider": "qwen", "base_url": "https://example/v1", "model": "qwen-plus", "api_key": "secret"})
            other = service.get("user-b")

            self.assertTrue(saved["api_key_configured"])
            self.assertNotIn("api_key", saved)
            self.assertEqual(other["provider"], "deepseek")
            self.assertNotIn("secret", path.read_text(encoding="utf-8"))
            self.assertEqual(credentials.values["user-a:api_key"], "secret")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))[0]["owner_user_id"], "user-a")

    def test_connection_uses_pending_key_without_saving_it(self):
        from services.llm_settings_service import LLMSettingsService

        class Credentials:
            def get(self, _key): return None
            def set(self, _key, _value): raise AssertionError("connection test must not save")
            def delete(self, _key): pass

        with tempfile.TemporaryDirectory() as workspace:
            service = LLMSettingsService(settings_file=Path(workspace) / "settings.json", credential_store=Credentials())
            with patch("services.llm_settings_service.OpenAICompatibleProvider") as factory:
                factory.return_value.generate.return_value = "OK"
                result = service.test_connection("user-a", {"provider": "custom", "base_url": "https://example/v1", "model": "model", "api_key": "pending-key"})

        self.assertFalse(result["api_key_configured"])
        self.assertTrue(result["chat_completions_compatible"])
        self.assertEqual(factory.call_args.args, ("https://example/v1", "pending-key", "model"))
        factory.return_value.generate.assert_called_once_with("Reply with OK.", "connection test", temperature=0)
        self.assertNotIn("api_key", result)

    def test_custom_base_url_rejects_credentials_private_hosts_and_http(self):
        from services.llm_settings_service import LLMSettingsError, LLMSettingsService

        class Credentials:
            def set(self, _key, _value): pass
            def get(self, _key): return None
            def delete(self, _key): pass

        with tempfile.TemporaryDirectory() as workspace:
            service = LLMSettingsService(settings_file=Path(workspace) / "settings.json", credential_store=Credentials())
            for base_url in ("https://user:pass@example.com/v1", "https://127.0.0.1/v1", "https://metadata.google.internal/"):
                with self.assertRaises(LLMSettingsError):
                    service.save("user-a", {"provider": "custom", "base_url": base_url, "model": "model"})
            with self.assertRaises(LLMSettingsError):
                service.save("user-a", {"provider": "custom", "base_url": "http://example.com/v1", "model": "model"})

    def test_list_models_uses_temporary_key_or_key_for_saved_url_only(self):
        from services.llm_settings_service import LLMSettingsError, LLMSettingsService

        saved_url = "https://saved.example/v1"
        new_url = "https://gateway.example/v1"
        with tempfile.TemporaryDirectory() as workspace:
            path = Path(workspace) / "settings.json"
            credentials = unittest.mock.Mock()
            credentials.get.return_value = "saved-key"
            service = LLMSettingsService(settings_file=path, credential_store=credentials)
            service.save("user-a", {"provider": "custom", "base_url": saved_url, "model": "original"})
            with patch("services.llm_settings_service.OpenAICompatibleProvider") as provider:
                provider.return_value.list_models.return_value = ["model-a"]
                with self.assertRaisesRegex(LLMSettingsError, "填写此地址的 API Key"):
                    service.list_models("user-a", {"base_url": new_url})
                with self.assertRaisesRegex(LLMSettingsError, "填写此地址的 API Key"):
                    service.test_connection("user-a", {"base_url": new_url, "model": "model-a"})
                with self.assertRaises(LLMSettingsError):
                    service.list_models("user-a", {"base_url": "https://127.0.0.1/v1", "api_key": "pending-key"})
                provider.assert_not_called()
                self.assertEqual(service.list_models("user-a", {"base_url": saved_url + "/"}), ["model-a"])
                self.assertEqual(provider.call_args.args, (saved_url, "saved-key"))
                self.assertEqual(service.list_models("user-a", {"base_url": new_url, "api_key": "pending-key"}), ["model-a"])
                self.assertEqual(provider.call_args.args, (new_url, "pending-key"))
            credentials.set.assert_not_called()
            self.assertEqual(service.get("user-a")["model"], "original")
