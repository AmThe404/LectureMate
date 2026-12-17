import io
import logging
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from services import processing_diagnostics as diagnostics
from services.processing_diagnostics import log_processing_event, processing_error
from services.llm.openai_compatible_provider import OpenAICompatibleProvider
from services.processing_task_service import ProcessingTaskService, ProcessingTaskWorker


class ProcessingDiagnosticsTests(unittest.TestCase):
    def test_worker_thread_writes_task_scoped_sdk_failure_to_file_and_stderr(self):
        class FailingClient:
            chat = type("Chat", (), {"completions": type("Completions", (), {
                "create": lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("api_key=secret")),
            })()})()

        def processor(_task, _report):
            OpenAICompatibleProvider("https://example.org", "secret", "model",
                                     client_factory=lambda **_kwargs: FailingClient()).generate("prompt", "private body")

        with tempfile.TemporaryDirectory() as workspace:
            log_path = Path(workspace) / "lecture-processing.log"
            service = ProcessingTaskService(Path(workspace) / "tasks.json")
            task, _ = service.create_or_get_active("owner", {"account_id": "account", "course_id": "course", "lecture_id": "lecture"})
            worker = ProcessingTaskWorker(service, processor)
            stderr = io.StringIO()
            try:
                with patch.object(diagnostics, "LOG_PATH", log_path), patch.object(sys, "stderr", stderr):
                    diagnostics.configure_processing_diagnostics()
                    self.assertEqual(diagnostics._logger.level, logging.INFO)
                    self.assertFalse(diagnostics._logger.propagate)
                    self.assertEqual(len(diagnostics._logger.handlers), 2)
                    worker.start()
                    worker.enqueue(task["id"])
                    self.assertTrue(worker.join_idle(timeout=3))
                    text = log_path.read_text(encoding="utf-8")
            finally:
                worker.stop()
                for logger_ in (diagnostics._logger, logging.getLogger("services.audio_service")):
                    for handler in logger_.handlers[:]:
                        logger_.removeHandler(handler)
                        handler.close()

            self.assertEqual(service.get(task["id"])["status"], "failed")
            self.assertIn(f"task_id={task['id']} task_start", text)
            self.assertIn(f"task_id={task['id']} llm_request_start", text)
            self.assertIn(f"task_id={task['id']} llm_request_exception", text)
            self.assertIn(f"task_id={task['id']} task_failed", text)
            self.assertIn("RuntimeError", text)
            self.assertIn(f"task_id={task['id']} llm_request_exception", stderr.getvalue())
            self.assertNotIn("api_key=secret", text)
            self.assertNotIn("private body", text)

    def test_python_app_py_startup_exposes_diagnostic_path_in_file_and_terminal(self):
        with tempfile.TemporaryDirectory() as workspace:
            env = os.environ.copy()
            env.update({"VOICE_NOTE_USER_DATA_DIR": workspace, "VOICE_NOTE_USE_APPDATA": "1",
                        "APP_PORT": "0", "FLASK_DEBUG": "0"})
            process = subprocess.Popen([sys.executable, "app.py"], cwd=Path(__file__).resolve().parents[1],
                                       env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            log_path = Path(workspace) / "logs" / "lecture-processing.log"
            try:
                for _ in range(100):
                    if log_path.is_file() and "diagnostics_ready" in log_path.read_text(encoding="utf-8"):
                        break
                    if process.poll() is not None:
                        self.fail("python app.py exited before diagnostics were configured")
                    time.sleep(0.1)
                else:
                    self.fail("python app.py did not create the diagnostic log")
                self.assertIsNone(process.poll())
            finally:
                process.terminate()
                _stdout, stderr = process.communicate(timeout=10)

            self.assertIn("diagnostics_ready", stderr)
            startup_log = log_path.read_text(encoding="utf-8")
            self.assertIn("diagnostics_ready", startup_log)
            self.assertRegex(startup_log, r"diagnostics_ready pid=\d+")
            self.assertIn("processing_diagnostics.py", startup_log)

    def test_run_backend_startup_configures_diagnostic_log_for_packaged_entry(self):
        with tempfile.TemporaryDirectory() as workspace:
            env = os.environ.copy()
            env.update({"VOICE_NOTE_USER_DATA_DIR": workspace, "VOICE_NOTE_USE_APPDATA": "1",
                        "APP_PORT": "0", "FLASK_DEBUG": "0"})
            process = subprocess.Popen([sys.executable, "run_backend.py"], cwd=Path(__file__).resolve().parents[1],
                                       env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            log_path = Path(workspace) / "logs" / "lecture-processing.log"
            try:
                for _ in range(100):
                    if log_path.is_file() and "diagnostics_ready" in log_path.read_text(encoding="utf-8"):
                        break
                    if process.poll() is not None:
                        self.fail("run_backend.py exited before diagnostics were configured")
                    time.sleep(0.1)
                else:
                    self.fail("run_backend.py did not create the diagnostic log")
                self.assertIsNone(process.poll())
            finally:
                process.terminate()
                process.communicate(timeout=10)

            self.assertIn("diagnostics_ready", log_path.read_text(encoding="utf-8"))

    def test_unwritable_diagnostic_log_falls_back_to_terminal(self):
        with tempfile.TemporaryDirectory() as workspace:
            log_path = Path(workspace) / "logs" / "lecture-processing.log"
            stderr = io.StringIO()
            try:
                with patch.object(diagnostics, "LOG_PATH", log_path), \
                     patch.object(diagnostics, "RotatingFileHandler", side_effect=OSError("denied")), \
                     patch.object(sys, "stderr", stderr):
                    diagnostics.configure_processing_diagnostics()
                    self.assertEqual(len(diagnostics._logger.handlers), 1)
                    self.assertIn("diagnostics_ready", stderr.getvalue())
                    self.assertFalse(log_path.exists())
            finally:
                for logger_ in (diagnostics._logger, logging.getLogger("services.audio_service")):
                    for handler in logger_.handlers[:]:
                        logger_.removeHandler(handler)
                        handler.close()


class SafeTracebackTests(unittest.TestCase):
    def test_asr_transport_and_file_errors_are_classified_without_messages(self):
        import requests
        from services.bcut_asr_service import BcutASRError
        cases = [(requests.ConnectionError("secret"), "ASR_CONNECTION_FAILED"),
                 (requests.Timeout("secret"), "ASR_TIMEOUT"),
                 (requests.HTTPError("secret"), "ASR_HTTP_FAILED"),
                 (PermissionError("secret"), "FILE_OPERATION_FAILED")]
        for status, expected in ((401, "ASR_AUTH_FAILED"), (429, "ASR_RATE_LIMITED"), (503, "ASR_HTTP_FAILED")):
            response = requests.Response()
            response.status_code = status
            cases.append((requests.HTTPError("secret", response=response), expected))
        for cause, expected in cases:
            with self.subTest(expected=expected):
                error = BcutASRError("secret")
                error.__cause__ = cause
                self.assertEqual(processing_error(error, "asr")["code"], expected)
                with self.assertLogs("lecturemate.processing", level="ERROR") as captured:
                    log_processing_event("asr_failure", stage="asr", error=error)
                text = "\n".join(captured.output)
                self.assertNotIn("secret", text)
                self.assertIn("error_code=" + expected, text)
                if isinstance(cause, requests.HTTPError) and cause.response is not None:
                    self.assertIn("HTTPError(status=" + str(cause.response.status_code) + ")", text)

    def test_known_boundary_codes_survive_nested_wrappers(self):
        for code in ("ASR_FAILED", "AUDIO_FAILED", "DOWNLOAD_FAILED", "SLIDES_FAILED"):
            error = RuntimeError("private")
            error.task_error = {"code": code}
            error.__cause__ = OSError("private")
            self.assertEqual(processing_error(error)["code"], code)

    def test_expired_look_login_is_reported_as_reauth_action(self):
        from services.look_service import LookAuthError
        from services.tongji_account_service import ReauthRequiredError
        for error in (LookAuthError("session expired"), ReauthRequiredError()):
            with self.subTest(error=type(error).__name__):
                details = processing_error(error, "preparing")
                self.assertEqual(details["code"], "LOOK_AUTH_REQUIRED")
                self.assertIn("重新登录", details["message"])
                self.assertNotIn("expired", details["message"])

    def test_non_asr_transport_and_note_file_classification_remains_correct(self):
        import httpx
        import requests
        cases = [(requests.ConnectionError("secret"), "replay", "NETWORK_CONNECTION_FAILED"),
                 (requests.HTTPError("secret"), "replay", "HTTP_REQUEST_FAILED"),
                 (httpx.ConnectError("secret"), "", "LLM_CONNECTION_FAILED"),
                 (PermissionError("secret"), "notes", "NOTE_WRITE_FAILED"),
                 (OSError("secret"), "note_sync", "NOTE_SAVE_FAILED")]
        for error, stage, code in cases:
            with self.subTest(code=code):
                self.assertEqual(processing_error(error, stage)["code"], code)

    def test_notification_analysis_catch_retains_original_exception_stack(self):
        from services.lecture_analysis_service import analyze_lecture
        def analyzer(*_args):
            raise TimeoutError("Authorization: Bearer hidden-credential")
        with self.assertLogs("lecturemate.processing", level="ERROR") as logs:
            result = analyze_lecture("lecture content", analyzer=analyzer)
        text = "\n".join(logs.output)
        self.assertIn("error", result)
        self.assertEqual(result["failure"]["code"], "LLM_TIMEOUT")
        self.assertIn("notification_analysis_exception stage=analysis", text)
        self.assertIn("TimeoutError", text)
        self.assertIn("in analyzer", text)
        self.assertNotIn("hidden-credential", text)

    def test_complete_stack_and_chain_omit_untrusted_messages_and_source(self):
        def recurse(depth):
            if depth:
                return recurse(depth - 1)
            raise ValueError("Authorization: Bearer secret Cookie=session token=secret")

        try:
            try:
                recurse(12)
            except ValueError as cause:
                raise RuntimeError("api_key=secret") from cause
        except RuntimeError as error:
            with self.assertLogs("lecturemate.processing", level="ERROR") as captured:
                log_processing_event("failure", stage="notes", error=error)
        text = "\n".join(captured.output)
        self.assertEqual(text.count("in recurse"), 13)
        self.assertIn("ValueError", text)
        self.assertIn("RuntimeError", text)
        self.assertIn("Caused by:", text)
        for sensitive in ("secret", "Authorization", "Cookie", "token=", "api_key="):
            self.assertNotIn(sensitive, text)

    def test_request_failure_codes_follow_nested_causes(self):
        import httpx
        for cause, expected in ((httpx.InvalidURL("secret"), "LLM_ADDRESS_BLOCKED"),
                                (httpx.ReadTimeout("secret"), "LLM_TIMEOUT"),
                                (httpx.ConnectError("secret"), "LLM_CONNECTION_FAILED")):
            with self.subTest(expected=expected):
                try:
                    raise RuntimeError("secret") from cause
                except RuntimeError as error:
                    details = processing_error(error, "notes")
                self.assertEqual(details["code"], expected)
                self.assertNotIn("secret", str(details))
