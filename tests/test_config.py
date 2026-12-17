import json
import tempfile
import unittest
from pathlib import Path

from utils.config import merged_config


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.root = Path(self.workspace.name)

    def tearDown(self):
        self.workspace.cleanup()

    def write_config(self, name, values):
        path = self.root / name
        path.write_text(json.dumps(values), encoding="utf-8")
        return path

    def test_user_configuration_overrides_packaged_defaults_without_mutation(self):
        bundle = self.write_config("bundle.json", {"LLM_MODEL": "deepseek-chat", "SHARED": "bundle"})
        package = self.write_config("package.json", {"SHARED": "package"})
        user = self.write_config("user.json", {"LLM_MODEL": "private-model", "SHARED": "user"})
        original_user_config = user.read_text(encoding="utf-8")

        config = merged_config(bundle, package, user)

        self.assertEqual(config, {"LLM_MODEL": "private-model", "SHARED": "user"})
        self.assertEqual(user.read_text(encoding="utf-8"), original_user_config)

    def test_missing_configuration_files_produce_an_empty_mapping(self):
        missing = self.root / "missing.json"

        self.assertEqual(merged_config(missing, missing, missing), {})


if __name__ == "__main__":
    unittest.main()
