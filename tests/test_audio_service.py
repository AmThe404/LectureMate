import os
import subprocess
import tempfile
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from services.look_service import ReplayResource


class AudioServiceTests(unittest.TestCase):
    def setUp(self):
        from services.audio_service import AudioService

        self.workspace = tempfile.TemporaryDirectory()
        self.root = Path(self.workspace.name)
        self.service = AudioService(output_dir=self.root / "outputs")

    def tearDown(self):
        self.workspace.cleanup()

    def make_wav(self, name="source.wav", rate=8000, channels=2):
        path = self.root / name
        with wave.open(str(path), "wb") as audio:
            audio.setnchannels(channels)
            audio.setsampwidth(2)
            audio.setframerate(rate)
            audio.writeframes(b"\x00\x00" * (channels * rate // 10))
        return path

    def test_normalizes_local_wav_to_pcm_16khz_mono(self):
        output = self.service.process_local_file(self.make_wav())

        with wave.open(str(output), "rb") as audio:
            self.assertEqual(audio.getframerate(), 16000)
            self.assertEqual(audio.getnchannels(), 1)
            self.assertEqual(audio.getsampwidth(), 2)
            self.assertEqual(audio.getcomptype(), "NONE")

    def test_rejects_missing_local_input(self):
        from services.audio_service import AudioInputNotFoundError

        with self.assertRaisesRegex(AudioInputNotFoundError, "输入文件不存在"):
            self.service.process_local_file(self.root / "missing.mp3")

    def test_rejects_output_outside_configured_directory(self):
        from services.audio_service import AudioOutputPathError

        with self.assertRaisesRegex(AudioOutputPathError, "输出路径必须位于音频输出目录内"):
            self.service.process_local_file(self.make_wav(), self.root / "outside.wav")

    def test_replay_command_preserves_user_agent_and_cookies(self):
        resource = ReplayResource(
            url="https://media.example.test/lesson.mp4?clientUUID=one&t=signed",
            headers={"User-Agent": "Look Test Agent", "Referer": "https://look.tongji.edu.cn/"},
            cookies={"session": "value", "other": "two"},
        )
        command = self.service.build_replay_command(resource, self.root / "audio.wav")

        self.assertIn("-user_agent", command)
        self.assertIn("Look Test Agent", command)
        self.assertIn("-cookies", command)
        self.assertIn("session=value; path=/\nother=two; path=/", command)
        self.assertIn("Referer: https://look.tongji.edu.cn/\r\n", command)
        self.assertIn(resource.url, command)

    @patch("services.audio_service.subprocess.run")
    def test_sanitizes_ffmpeg_failure_without_revealing_source_url(self, run):
        from services.audio_service import AudioProcessingError

        source = self.make_wav()
        run.return_value = subprocess.CompletedProcess([], 1, "", "HTTP error for https://secret.example.test/token")
        with self.assertRaisesRegex(AudioProcessingError, "FFmpeg 音频转换失败") as error:
            self.service.process_local_file(source)
        self.assertNotIn("secret.example.test", str(error.exception))

    @patch("services.audio_service.subprocess.run", side_effect=FileNotFoundError())
    def test_reports_missing_ffmpeg_with_specific_error(self, _run):
        from services.audio_service import FFmpegNotFoundError

        with self.assertRaises(FFmpegNotFoundError):
            self.service.process_local_file(self.make_wav())

    @patch("services.audio_service.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 1))
    def test_removes_partial_output_when_ffmpeg_times_out(self, _run):
        from services.audio_service import AudioConversionTimeoutError

        source = self.make_wav()
        output = self.service.output_dir / "partial.wav"
        output.parent.mkdir(parents=True)
        output.write_bytes(b"partial")
        with self.assertRaisesRegex(AudioConversionTimeoutError, "超时"):
            self.service.process_local_file(source, output)
        self.assertEqual(output.read_bytes(), b"partial")

    @patch("services.audio_service.subprocess.run")
    def test_replay_authorization_failure_uses_expiry_error_and_removes_output(self, run):
        from services.audio_service import ReplayResourceExpiredError

        output = self.service.output_dir / "partial.wav"
        output.parent.mkdir(parents=True)
        output.write_bytes(b"partial")
        run.return_value = subprocess.CompletedProcess([], 1, "", "HTTP 403 Forbidden")
        resource = ReplayResource(url="https://media.example.test/lesson.mp4", headers={}, cookies={})

        with self.assertRaises(ReplayResourceExpiredError):
            self.service.process_replay(resource, output)
        self.assertEqual(output.read_bytes(), b"partial")

    @patch("services.audio_service.subprocess.run")
    def test_logs_missing_temporary_mp3_without_leaking_replay_url(self, run):
        from services.audio_service import AudioConversionFailedError

        resource = ReplayResource(
            url="https://media.example.test/lesson.mp4?clientUUID=secret&t=signature",
            headers={"Authorization": "Bearer secret"}, cookies={"session": "secret"},
        )
        run.return_value = subprocess.CompletedProcess([], 0, "", "input https://media.example.test/secret")
        with self.assertLogs("services.audio_service", level="WARNING") as logs:
            with self.assertRaisesRegex(AudioConversionFailedError, "未生成有效 MP3"):
                self.service.process_replay_mp3(resource, self.service.output_dir / "audio.mp3")

        output = "\n".join(logs.output)
        self.assertIn("validation': 'missing'", output)
        self.assertNotIn("clientUUID=secret", output)
        self.assertNotIn("Bearer secret", output)
        self.assertNotIn("session=secret", output)

    @patch("services.audio_service.subprocess.run")
    def test_logs_zero_size_temporary_mp3(self, run):
        from services.audio_service import AudioConversionFailedError

        def write_zero(command, **_kwargs):
            Path(command[-1]).parent.mkdir(parents=True, exist_ok=True)
            Path(command[-1]).write_bytes(b"")
            return subprocess.CompletedProcess([], 0, "", "")

        run.side_effect = write_zero
        with self.assertLogs("services.audio_service", level="WARNING") as logs:
            with self.assertRaisesRegex(AudioConversionFailedError, "未生成有效 MP3"):
                self.service.process_local_mp3(self.make_wav(), self.service.output_dir / "audio.mp3")

        self.assertIn("validation': 'zero_size'", "\n".join(logs.output))

    @patch("services.audio_service.subprocess.run")
    def test_logs_valid_temporary_mp3_and_promotes_it(self, run):
        def write_audio(command, **_kwargs):
            if "-v" in command:
                return subprocess.CompletedProcess([], 0, "", "")
            Path(command[-1]).parent.mkdir(parents=True, exist_ok=True)
            Path(command[-1]).write_bytes(b"nonzero media")
            return subprocess.CompletedProcess([], 0, "", "")

        run.side_effect = write_audio
        output = self.service.output_dir / "audio.mp3"
        with self.assertLogs("services.audio_service", level="WARNING") as logs:
            self.service.process_local_mp3(self.make_wav(), output)

        self.assertEqual(output.read_bytes(), b"nonzero media")
        diagnostic = "\n".join(logs.output)
        self.assertIn("validation': 'valid'", diagnostic)
        self.assertIn("event=replace_success", diagnostic)

    @patch("services.audio_service.subprocess.run")
    def test_logs_replace_os_error(self, run):
        from services.audio_service import AudioConversionFailedError

        def write_audio(command, **_kwargs):
            if "-v" in command:
                return subprocess.CompletedProcess([], 0, "", "")
            Path(command[-1]).parent.mkdir(parents=True, exist_ok=True)
            Path(command[-1]).write_bytes(b"nonzero media")
            return subprocess.CompletedProcess([], 0, "", "")

        run.side_effect = write_audio
        with patch("pathlib.Path.replace", side_effect=OSError(5, "access denied")), self.assertLogs("services.audio_service", level="WARNING") as logs:
            with self.assertRaises(AudioConversionFailedError):
                self.service.process_local_mp3(self.make_wav(), self.service.output_dir / "audio.mp3")

        self.assertIn("operation': 'temporary.replace'", "\n".join(logs.output))

    def test_logs_cleanup_os_error(self):
        path = self.root / "locked.mp3"
        path.write_bytes(b"content")
        with patch("pathlib.Path.unlink", side_effect=OSError(32, "sharing violation")), self.assertLogs("services.audio_service", level="WARNING") as logs:
            self.service._remove_partial_output(path)

        self.assertIn("operation': 'unlink'", "\n".join(logs.output))

    def test_short_mp3_temporary_name_stays_below_windows_work_path_limit(self):
        from services.audio_service import WINDOWS_WORK_PATH_LIMIT

        stage = Path(
            "C:/Users/ttqz/LectureMate/outputs/users/14d59f78-54a5-4b09-b532-e113c6d1357c/"
            "look/accounts/dG9uZ2ppXzNiOTMzOTI4MDQ0YzRhNzJhMzFhNDc3YmJhOWQyMjQ2/"
            "courses/OTg3MDI/lectures/MTk1OTA4NA/.staging/83911e7fdcec463dbff262950d2ceaff/temp"
        )
        destination = stage / "audio.mp3"
        old_temporary = destination.with_name(f".audio.{'a' * 32}.mp3")
        new_temporary = destination.with_name("audio.part.mp3")

        self.assertGreaterEqual(len(str(old_temporary)), 260)
        self.assertLess(len(str(new_temporary)), WINDOWS_WORK_PATH_LIMIT)
        self.assertLess(len(str(new_temporary)), len(str(old_temporary)))

    def test_short_temporary_names_are_isolated_by_attempt_directory(self):
        first = self.root / ".staging" / "first-run" / "temp" / "audio.part.mp3"
        second = self.root / ".staging" / "second-run" / "temp" / "audio.part.mp3"

        self.assertNotEqual(first, second)

    @unittest.skipUnless(os.name == "nt", "Windows work-path limit only applies on Windows")
    def test_rejects_windows_work_paths_before_running_ffmpeg(self):
        from services.audio_service import AudioOutputPathError

        path = self.service.output_dir / ("x" * 260) / "audio.part.mp3"
        with self.assertRaisesRegex(AudioOutputPathError, "工作路径过长"):
            self.service._validate_work_path(path, "ffmpeg_temporary")

    @unittest.skipIf(os.name == "nt", "Windows work-path limit does not apply on this platform")
    def test_allows_long_work_paths_on_non_windows(self):
        from services.audio_service import WINDOWS_WORK_PATH_LIMIT

        path = self.root
        for index in range(8):
            path /= f"segment-{index}-{'x' * 32}"
        path /= "audio.part.mp3"

        self.assertGreater(len(str(path.resolve())), WINDOWS_WORK_PATH_LIMIT)
        self.service._validate_work_path(path, "ffmpeg_temporary")

    def test_processes_replay_with_cookie_and_user_agent(self):
        source = self.make_wav("served.wav")
        payload = source.read_bytes()
        observed = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                observed["cookie"] = self.headers.get("Cookie", "")
                observed["user_agent"] = self.headers.get("User-Agent", "")
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, _format, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            resource = ReplayResource(
                url=f"http://127.0.0.1:{server.server_port}/lesson.wav",
                headers={"User-Agent": "AudioService Test"},
                cookies={"session": "cookie-value"},
            )
            output = self.service.process_replay(resource)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

        self.assertTrue(output.exists())
        self.assertIn("session=cookie-value", observed["cookie"])
        self.assertEqual(observed["user_agent"], "AudioService Test")

    def test_normalizes_mp3_and_video_inputs(self):
        source = self.make_wav()
        mp3 = self.root / "source.mp3"
        video = self.root / "source.mp4"
        subprocess.run([self.service.ffmpeg_binary, "-y", "-i", str(source), str(mp3)], check=True, capture_output=True)
        subprocess.run(
            [
                self.service.ffmpeg_binary, "-y", "-f", "lavfi", "-i", "color=c=black:s=16x16:d=0.1",
                "-i", str(source), "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(video),
            ],
            check=True,
            capture_output=True,
        )

        for input_path in (mp3, video):
            output = self.service.process_local_file(input_path)
            with wave.open(str(output), "rb") as audio:
                self.assertEqual((audio.getframerate(), audio.getnchannels(), audio.getsampwidth()), (16000, 1, 2))


if __name__ == "__main__":
    unittest.main()
