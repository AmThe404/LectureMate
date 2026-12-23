import json
import os
import secrets
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent.parent
APP_NAME = "VoiceNoteApp"
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR)).resolve()
APP_ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else BASE_DIR
IS_PACKAGED = getattr(sys, "frozen", False)


def default_user_data_dir():
    if sys.platform.startswith("win"):
        base = os.getenv("APPDATA") or Path.home()
    else:
        base = os.getenv("XDG_DATA_HOME") or Path.home()
    return Path(base) / APP_NAME


def should_use_user_data():
    value = os.getenv("VOICE_NOTE_USE_APPDATA")
    if value is not None:
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(IS_PACKAGED)


def load_json_config(path):
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}
    return {}


def bundled_config_candidates():
    return [
        APP_ROOT / "config.bundle.json",
        APP_ROOT.parent / "config.bundle.json",
        BASE_DIR / "runtime" / "config.bundle.json",
    ]


def bundled_config_file():
    for candidate in bundled_config_candidates():
        if candidate.exists():
            return candidate
    return None


def has_value(value):
    return value is not None and str(value).strip()


def merged_config(bundle_path, package_path, user_path):
    """Load defaults first so user-owned configuration is never overwritten."""
    return {
        **(load_json_config(bundle_path) if bundle_path else {}),
        **load_json_config(package_path),
        **load_json_config(user_path),
    }


load_dotenv(BASE_DIR / ".env")

USER_DATA_DIR = Path(os.getenv("VOICE_NOTE_USER_DATA_DIR") or default_user_data_dir()).resolve()
CONFIG_FILE = USER_DATA_DIR / "config.json"
PACKAGE_CONFIG_FILE = APP_ROOT / "config.json"
BUNDLE_CONFIG_FILE = bundled_config_file()
CONFIG = merged_config(BUNDLE_CONFIG_FILE, PACKAGE_CONFIG_FILE, CONFIG_FILE)

for key, value in CONFIG.items():
    if has_value(value):
        os.environ[key] = str(value)

DATA_ROOT = USER_DATA_DIR if should_use_user_data() else BASE_DIR
TEMPLATES_DIR = RESOURCE_DIR / "templates"
STATIC_DIR = RESOURCE_DIR / "static"


def config_value(name, default=""):
    return os.getenv(name, str(default))


def config_path(name, default, root=DATA_ROOT):
    value = Path(config_value(name, default))
    return value if value.is_absolute() else root / value


UPLOAD_FOLDER = config_path("UPLOAD_FOLDER", "uploads")
AUDIO_OUTPUT_FOLDER = config_path("AUDIO_OUTPUT_FOLDER", "outputs")
DATA_FILE = config_path("DATA_FILE", "data/notes.json")
USERS_FILE = config_path("USERS_FILE", "data/users.json")
TONGJI_ACCOUNTS_FILE = config_path("TONGJI_ACCOUNTS_FILE", "data/tongji_accounts.json")
LLM_SETTINGS_FILE = config_path("LLM_SETTINGS_FILE", "data/llm_settings.json")
FOLDERS_FILE = config_path("FOLDERS_FILE", "data/folders.json")
PROCESSING_TASKS_FILE = config_path("PROCESSING_TASKS_FILE", "data/processing_tasks.json")
LOOK_FOLLOWS_FILE = config_path("LOOK_FOLLOWS_FILE", "data/look_follows.json")
EXPORTS_FOLDER = config_path("EXPORTS_FOLDER", "exports")
LOOK_CACHE_FOLDER = config_path("LOOK_CACHE_FOLDER", "data/look_cache")
LOOK_COURSE_CACHE_TTL = int(config_value("LOOK_COURSE_CACHE_TTL", "900"))


def bundled_ffmpeg_path():
    configured = config_value("FFMPEG_BINARY", "")
    if configured:
        configured_path = Path(configured)
        if not configured_path.is_absolute() or configured_path.exists():
            return str(configured_path)

    if not sys.platform.startswith("win"):
        return "ffmpeg"

    candidates = [
        APP_ROOT / "ffmpeg" / "ffmpeg.exe",
        APP_ROOT.parent / "ffmpeg" / "ffmpeg.exe",
        BASE_DIR / "runtime" / "ffmpeg" / "ffmpeg.exe",
        BASE_DIR / "ffmpeg.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return "ffmpeg.exe"


FFMPEG_BINARY = bundled_ffmpeg_path()
FFMPEG_TIMEOUT = int(os.getenv("FFMPEG_TIMEOUT", "120"))
# Long classroom replays may need more than their playback duration to download
# and convert over the network. Keep this independent from local FFmpeg jobs.
AUDIO_FFMPEG_TIMEOUT = int(os.getenv("AUDIO_FFMPEG_TIMEOUT", "7200"))
BCUT_ASR_RETRIES = int(os.getenv("BCUT_ASR_RETRIES", "2"))
BCUT_ASR_POLL_INTERVAL_SECONDS = float(os.getenv("BCUT_ASR_POLL_INTERVAL_SECONDS", "20"))
BCUT_ASR_POLL_LIMIT = int(os.getenv("BCUT_ASR_POLL_LIMIT", "900"))
BCUT_ASR_REQUEST_TIMEOUT_SECONDS = float(os.getenv("BCUT_ASR_REQUEST_TIMEOUT_SECONDS", "30"))
BCUT_ASR_REQUEST_ATTEMPTS = int(os.getenv("BCUT_ASR_REQUEST_ATTEMPTS", "3"))
BCUT_ASR_RETRY_BACKOFF_SECONDS = float(os.getenv("BCUT_ASR_RETRY_BACKOFF_SECONDS", "1"))
BCUT_ASR_MAX_WAIT_SECONDS = float(os.getenv("BCUT_ASR_MAX_WAIT_SECONDS", "1800"))
# Normal result polling for a remote task still processing: 5s for the first
# 30s, 10s until 2 minutes, then 20s (never exceeding the base interval above).
BCUT_ASR_PROGRESSIVE_POLL_STEPS_SECONDS = ((30.0, 5.0), (120.0, 10.0), (float("inf"), 20.0))
# HTTP 412 (ASR_ACCESS_RESTRICTED) on the result query of an existing remote
# task: deferred recovery delays for the 1st, 2nd and 3rd automatic retry.
BCUT_ASR_ACCESS_RESTRICTED_RETRY_DELAYS_SECONDS = (10.0, 20.0, 30.0)
AUDIO_EXTRACT_RETRIES = int(os.getenv("AUDIO_EXTRACT_RETRIES", "2"))
AUDIO_EXTRACT_BACKOFF_SECONDS = float(os.getenv("AUDIO_EXTRACT_BACKOFF_SECONDS", "1"))
LECTURE_SLIDES_WAIT_SECONDS = float(os.getenv("LECTURE_SLIDES_WAIT_SECONDS", "60"))
LECTURE_MODEL_CONCURRENCY = int(os.getenv("LECTURE_MODEL_CONCURRENCY", "2"))
ALLOWED_EXTENSIONS = {"mp3", "wav", "m4a", "webm", "ogg", "mp4", "aac", "flac"}
MAX_AUDIO_SIZE = 20 * 1024 * 1024
MAX_AUDIO_DURATION_SECONDS = int(os.getenv("MAX_AUDIO_DURATION_SECONDS", "300"))
MAX_AGENT_INPUT_CHARACTERS = 6000

EXPORT_MIMETYPES = {
    "txt": "text/plain; charset=utf-8",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def flask_secret_key():
    configured = os.getenv("SECRET_KEY")
    if configured:
        return configured
    path = USER_DATA_DIR / "flask-secret.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".flask-secret-", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(secrets.token_hex(32))
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            Path(temporary).unlink(missing_ok=True)
    value = path.read_text(encoding="utf-8").strip()
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise RuntimeError("Flask session secret file is invalid")
    return value


def server_port():
    return int(os.getenv("APP_PORT") or os.getenv("PORT", "8000"))


def flask_debug():
    return env_bool("FLASK_DEBUG", False)


# Search-sourced replays are open by default. The switch remains available for
# deployments that want the searched catalog to stay metadata-only.
LOOK_SEARCH_REPLAY_ENABLED = env_bool("LOOK_SEARCH_REPLAY_ENABLED", True)
# Off-enrollment processing is open by default; set this to false to refuse
# processing classes that are visible only through search. Watching a replay and
# running the costly pipeline remain separate permissions: catalog visibility or
# playable media is not enough to grant processing.
LOOK_SEARCH_PROCESSING_ENABLED = env_bool("LOOK_SEARCH_PROCESSING_ENABLED", True)

