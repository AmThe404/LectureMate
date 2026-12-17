import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from utils import config


class FlaskSecretKeyTests(unittest.TestCase):
    def test_generated_key_survives_process_restart(self):
        with tempfile.TemporaryDirectory() as workspace:
            env = os.environ.copy()
            env.update({"VOICE_NOTE_USER_DATA_DIR": workspace, "SECRET_KEY": ""})
            command = [sys.executable, "-c", "from utils.config import flask_secret_key; print(flask_secret_key())"]
            first = subprocess.check_output(command, cwd=Path(__file__).resolve().parents[1], env=env, text=True).strip()
            second = subprocess.check_output(command, cwd=Path(__file__).resolve().parents[1], env=env, text=True).strip()
            self.assertEqual(first, second)

    def test_generated_key_survives_subsequent_calls(self):
        with tempfile.TemporaryDirectory() as workspace:
            with patch.object(config, "USER_DATA_DIR", Path(workspace)), patch.dict(os.environ, {"SECRET_KEY": ""}):
                first = config.flask_secret_key()
                second = config.flask_secret_key()
                self.assertEqual(first, second)
                self.assertEqual(len(first), 64)
                self.assertEqual((Path(workspace) / "flask-secret.key").read_text(encoding="utf-8"), first)

    def test_explicit_key_takes_precedence(self):
        with tempfile.TemporaryDirectory() as workspace:
            with patch.object(config, "USER_DATA_DIR", Path(workspace)), patch.dict(os.environ, {"SECRET_KEY": "configured-key"}):
                self.assertEqual(config.flask_secret_key(), "configured-key")
                self.assertFalse((Path(workspace) / "flask-secret.key").exists())
