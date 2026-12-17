import os

from flask import Flask, request, session

from routes.audio_routes import audio_bp
from routes.auth_routes import auth_bp
from routes.voice_agent_routes import voice_agent_bp
from routes.folder_routes import folder_bp
from routes.look_routes import look_bp
from routes.llm_settings_routes import llm_settings_bp
from routes.note_routes import note_bp
from routes.task_routes import task_bp
from routes.pages import pages_bp
from routes.transcribe_routes import transcribe_bp
from services.storage_service import ensure_storage
from services.note_service import recover_manual_note_deletions
from services.processing_task_runtime import should_start_processing_task_worker, start_processing_task_worker
from services.processing_diagnostics import configure_processing_diagnostics
from services.csrf_service import csrf_token, validate_csrf_request
from services.process_guard import acquire_single_process_lock
from routes.look_routes import process_processing_task
from utils.config import (
    MAX_AGENT_INPUT_CHARACTERS,
    MAX_AUDIO_DURATION_SECONDS,
    MAX_AUDIO_SIZE,
    STATIC_DIR,
    TEMPLATES_DIR,
    UPLOAD_FOLDER,
    DATA_ROOT,
    LOOK_SEARCH_PROCESSING_ENABLED,
    LOOK_SEARCH_REPLAY_ENABLED,
    flask_debug,
    flask_secret_key,
    server_port,
)
from utils.response import api_response


def create_app():
    app = Flask(
        __name__,
        template_folder=str(TEMPLATES_DIR),
        static_folder=str(STATIC_DIR),
    )
    app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
    app.config["MAX_CONTENT_LENGTH"] = MAX_AUDIO_SIZE
    # Open by default. Set LOOK_SEARCH_REPLAY_ENABLED=false to keep the searched
    # catalog metadata-only.
    app.config["LOOK_SEARCH_REPLAY_ENABLED"] = LOOK_SEARCH_REPLAY_ENABLED
    # Off-enrollment processing is closed by default until Look's lecture
    # permission is confirmed independently of catalog visibility.
    app.config["LOOK_SEARCH_PROCESSING_ENABLED"] = LOOK_SEARCH_PROCESSING_ENABLED
    app.secret_key = flask_secret_key()
    app.context_processor(lambda: {
        "csrf_token": csrf_token,
        "audio_max_bytes": MAX_AUDIO_SIZE,
        "audio_max_seconds": MAX_AUDIO_DURATION_SECONDS,
        "agent_max_input_characters": MAX_AGENT_INPUT_CHARACTERS,
    })
    if not flask_debug() or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        acquire_single_process_lock(DATA_ROOT)

    app.register_blueprint(pages_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(audio_bp)
    app.register_blueprint(transcribe_bp)
    app.register_blueprint(folder_bp)
    app.register_blueprint(look_bp)
    app.register_blueprint(llm_settings_bp)
    app.register_blueprint(note_bp)
    app.register_blueprint(voice_agent_bp)
    app.register_blueprint(task_bp)
    from services.note_service import NoteConflictError

    @app.errorhandler(NoteConflictError)
    def note_conflict(error):
        return api_response(False, str(error), {"code": error.code}, error.status)
    if should_start_processing_task_worker(flask_debug()):
        start_processing_task_worker(process_processing_task)

    @app.before_request
    def prepare_storage():
        csrf_error = validate_csrf_request()
        if csrf_error:
            return api_response(False, csrf_error, {}, 403)
        ensure_storage(create_data_file=request.endpoint != "audio.cleanup_unused_audio")
        try:
            recover_manual_note_deletions()
        except (OSError, TypeError, ValueError):
            app.logger.exception("Unable to recover pending manual Note deletions")

    @app.errorhandler(413)
    def file_too_large(_error):
        return api_response(False, "上传文件过大", {}, 413)

    @app.errorhandler(404)
    def page_not_found(_error):
        return api_response(False, "接口或页面不存在", {}, 404)

    return app


app = create_app()


if __name__ == "__main__":
    if should_start_processing_task_worker(flask_debug()):
        configure_processing_diagnostics()
    ensure_storage()
    app.run(host="127.0.0.1", port=server_port(), debug=flask_debug())
