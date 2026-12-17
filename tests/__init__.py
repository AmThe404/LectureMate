"""Keep the test suite independent from the developer's JSON data files."""

import atexit
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path

from flask.testing import FlaskClient


if "utils.config" in sys.modules:
    raise RuntimeError("Load tests before application configuration to isolate runtime files.")

_workspace = tempfile.TemporaryDirectory()
os.environ["VOICE_NOTE_USE_APPDATA"] = "true"
os.environ["VOICE_NOTE_USER_DATA_DIR"] = _workspace.name
atexit.register(_workspace.cleanup)

from utils import config

_runtime_paths = (
    "DATA_ROOT", "USER_DATA_DIR", "DATA_FILE", "USERS_FILE", "FOLDERS_FILE",
    "TONGJI_ACCOUNTS_FILE", "LLM_SETTINGS_FILE", "PROCESSING_TASKS_FILE", "LOOK_FOLLOWS_FILE",
    "LOOK_CACHE_FOLDER", "UPLOAD_FOLDER", "AUDIO_OUTPUT_FOLDER", "EXPORTS_FOLDER",
)
_root = Path(_workspace.name).resolve()
_unsafe_paths = [name for name in _runtime_paths if not getattr(config, name).resolve().is_relative_to(_root)]
if _unsafe_paths:
    paths = ", ".join(_unsafe_paths)
    raise RuntimeError(f"Test runtime paths must stay under the temporary directory: {paths}")


_open = FlaskClient.open


def _open_with_csrf(self, *args, **kwargs):
    auto_csrf = kwargs.pop("auto_csrf", True)
    auto_revision = kwargs.pop("auto_revision", True)
    method = str(kwargs.get("method") or "GET").upper()
    path = str(args[0]) if args and isinstance(args[0], str) else str(kwargs.get("path", ""))
    payload = kwargs.get("json") or {}
    match = re.fullmatch(r"/api/notes/([A-Za-z0-9_-]+)(?:/(?:rewrite/replace|classify|analyze))?", path)
    note_id = (match.group(1) if match else None)
    if path == "/api/notes/rewrite" and isinstance(payload, dict):
        note_id = payload.get("note_id") or (payload.get("context") or {}).get("note_id")
    if auto_revision and method in {"POST", "PUT", "PATCH", "DELETE"} and note_id:
        headers = dict(kwargs.get("headers") or {})
        if not any(key.lower() == "if-match" for key in headers):
            response = self.get(f"/api/notes/{note_id}")
            if response.status_code == 200 and response.headers.get("ETag"):
                headers["If-Match"] = response.headers["ETag"]
        kwargs["headers"] = headers
    if auto_csrf:
        method = str(kwargs.get("method") or (args[0] if args and isinstance(args[0], str) else "GET")).upper()
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            headers = dict(kwargs.get("headers") or {})
            if "X-CSRF-Token" not in headers:
                with self.session_transaction() as session:
                    if session.get("user_id"):
                        token = session.setdefault("csrf_token", secrets.token_urlsafe(32))
                        headers["X-CSRF-Token"] = token
                kwargs["headers"] = headers
    return _open(self, *args, **kwargs)


FlaskClient.open = _open_with_csrf
