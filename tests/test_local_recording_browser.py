"""Production local-audio page in Chromium; microphone and HTTP ASR are simulated."""

import io
import unittest
import wave
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, render_template

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class LocalRecordingBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from utils.config import MAX_AUDIO_DURATION_SECONDS, MAX_AUDIO_SIZE

        cls.root = Path(__file__).resolve().parents[1]
        # Render the real composer without importing app or opening user storage.
        app = Flask("local-recording-test", template_folder=str(cls.root / "templates"),
                    static_folder=str(cls.root / "static"))
        app.secret_key = "isolated-render-only"
        with app.test_request_context("/"):
            cls.html = render_template(
                "index.html", audio_max_bytes=MAX_AUDIO_SIZE, audio_max_seconds=MAX_AUDIO_DURATION_SECONDS,
            )
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except Exception:
            cls.playwright.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.errors, self.posts, self.held = [], [], []
        self.hold_asr = False
        self.asr_status = 200
        self.text = "课堂转写正文"
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.route("**/*", self.serve)
        self.page.add_init_script("""
            window.micCalls = 0; window.trackStops = 0;
            window.permissionPending = false; window.permissionDenied = false;
            window.emptyRecording = false; window.startFails = false;
            Object.defineProperty(navigator, 'mediaDevices', {value: {getUserMedia: async () => {
              window.micCalls++;
              if (window.permissionPending) await new Promise(resolve => window.grantMic = resolve);
              if (window.permissionDenied) throw new DOMException('denied', 'NotAllowedError');
              return {getTracks: () => [{stop() {window.trackStops++}}]};
            }}});
            window.MediaRecorder = class {
              static isTypeSupported(type) {return type.includes('webm')}
              constructor(stream, options) {
                this.mimeType = options?.mimeType || 'audio/webm'; this.events = {};
                window.recorder = this;
              }
              addEventListener(name, fn) {this.events[name] = fn}
              start() {if (window.startFails) throw Error('start failed'); this.state = 'recording'}
              stop() {
                this.state = 'inactive';
                this.events.dataavailable({data: new Blob(window.emptyRecording ? [] : ['audio'], {type: this.mimeType})});
                setTimeout(() => this.events.stop(), 0);
              }
            };
        """)
        self.page.goto("http://localhost/")
        self.page.wait_for_function("typeof window.lectureMateAgentPageContext === 'function'")
        self.assertIsNone(self.page.query_selector("[data-voice-command-panel]"))

    def serve(self, route):
        request, url = route.request, urlsplit(route.request.url)
        if request.method == "POST":
            body = (request.post_data_buffer or b"").decode("utf-8", errors="replace")
            self.posts.append((url.path, body))
        if url.path == "/":
            route.fulfill(content_type="text/html", body=self.html)
        elif url.path.startswith("/static/"):
            target = self.root / url.path.lstrip("/")
            route.fulfill(content_type="text/css" if target.suffix == ".css" else "application/javascript",
                          body=target.read_bytes())
        elif url.path == "/api/auth/me":
            route.fulfill(json={"success": True, "data": {"id": "student", "username": "student"}})
        elif url.path == "/api/audio/upload":
            route.fulfill(json={"success": True, "data": {"audio_filename": "users/student/file/audio.wav"}})
        elif url.path in {"/api/transcribe", "/api/transcribe/existing"}:
            if self.hold_asr:
                self.held.append(route)
            else:
                self.finish_asr(route)
        else:
            route.abort()

    def finish_asr(self, route):
        route.fulfill(status=self.asr_status, json={"success": self.asr_status == 200,
            "message": "转写成功" if self.asr_status == 200 else "转写服务暂不可用",
            "data": {"transcript": self.text, "audio_filename": "users/student/result/audio.wav"}})

    def start_recording(self):
        self.page.click("#voiceButton")
        self.page.wait_for_function("document.querySelector('#voiceButton').getAttribute('aria-pressed') === 'true'")

    def stop_recording(self):
        self.page.click("#voiceButton")

    def test_selected_file_uses_wave_button_without_microphone(self):
        self.page.set_input_files("#audioInput", {"name": "lesson.wav", "mimeType": "audio/wav", "buffer": b"audio"})
        self.page.wait_for_function("document.querySelector('#uploadMessage').textContent.includes('已上传')")
        self.page.click("#voiceButton")
        self.page.wait_for_timeout(50)
        self.assertEqual(self.page.evaluate("micCalls"), 0)
        self.page.wait_for_function("document.querySelector('#transcriptText').value === '课堂转写正文'")
        self.assertEqual([url for url, _ in self.posts], ["/api/audio/upload", "/api/transcribe/existing"])

    def test_upload_duration_boundary_uses_rendered_limit(self):
        for seconds in (301, 300):
            media = io.BytesIO()
            with wave.open(media, "wb") as audio:
                audio.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
                audio.writeframes(b"\x80" * 8000 * seconds)
            self.page.set_input_files("#audioInput", {
                "name": f"{seconds}.wav", "mimeType": "audio/wav", "buffer": media.getvalue(),
            })
            if seconds > 300:
                self.page.wait_for_function("document.querySelector('#uploadMessage').textContent.includes('300秒')")
                self.assertEqual(self.posts, [])
            else:
                self.page.wait_for_function("document.querySelector('#uploadMessage').textContent.includes('已上传')")
                self.assertEqual([url for url, _ in self.posts], ["/api/audio/upload"])

    def test_black_wave_records_without_file_and_fills_editable_text(self):
        button = self.page.locator("#voiceButton")
        self.assertTrue(button.is_visible())
        self.assertEqual(button.get_attribute("type"), "button")
        self.assertEqual(button.locator(".wave-icon").count(), 1)
        self.assertEqual(button.evaluate("el => getComputedStyle(el).backgroundColor"), "rgb(0, 0, 0)")
        self.start_recording()
        self.assertEqual(self.page.evaluate("micCalls"), 1)
        self.assertIn("录音", button.get_attribute("aria-label"))
        self.assertEqual(self.page.locator("#transcribeButton").count(), 0)
        self.assertEqual(self.page.locator("#transcribeForm .composer-submit").count(), 1)
        self.assertFalse(button.is_disabled())
        self.assertTrue(self.page.locator("#audioInput").is_disabled())
        self.stop_recording()
        self.page.wait_for_function("document.querySelector('#transcriptText').value === '课堂转写正文'")
        self.assertEqual([url for url, _ in self.posts], ["/api/transcribe"])
        self.assertIn('name="audio"', self.posts[0][1])
        self.assertIn("browser-recording-", self.posts[0][1])
        self.assertEqual(self.page.evaluate("trackStops"), 1)
        self.page.fill("#transcriptText", "用户编辑的正文")
        self.assertFalse(self.page.locator("#goEditButton").is_disabled())
        self.assertEqual(self.errors, [])

    def test_permission_rejection_preserves_edits_and_allows_retry(self):
        self.page.fill("#transcriptText", "已有编辑")
        self.page.evaluate("permissionDenied = true")
        self.page.click("#voiceButton")
        self.page.wait_for_function("document.querySelector('#voiceMessage').textContent.includes('权限')")
        self.assertEqual(self.page.locator("#transcriptText").input_value(), "已有编辑")
        self.assertFalse(self.page.locator("#voiceButton").is_disabled())
        self.assertEqual(self.posts, [])
        self.page.evaluate("permissionDenied = false")
        self.start_recording()
        self.stop_recording()
        self.page.wait_for_function("document.querySelector('#transcriptText').value === '课堂转写正文'")

    def test_pending_permission_and_repeated_stop_submit_only_once(self):
        self.hold_asr = True
        self.page.evaluate("permissionPending = true")
        self.page.click("#voiceButton")
        self.page.evaluate("document.querySelector('#voiceButton').dispatchEvent(new MouseEvent('click'))")
        self.assertEqual(self.page.evaluate("micCalls"), 1)
        self.page.evaluate("grantMic()")
        self.page.wait_for_function("document.querySelector('#voiceButton').getAttribute('aria-pressed') === 'true'")
        self.page.evaluate("""() => {
            const button = document.querySelector('#voiceButton'); button.click(); button.click();
            document.querySelector('#transcribeForm').dispatchEvent(new Event('submit', {cancelable:true}));
        }""")
        self.page.wait_for_function("document.querySelector('#voiceMessage').textContent.includes('BcutASR')")
        self.page.wait_for_timeout(50)
        self.assertEqual(len(self.held), 1)
        self.assertTrue(self.page.locator("#transcriptText").evaluate("el => el.readOnly"))
        self.finish_asr(self.held.pop())
        self.page.wait_for_function("!document.querySelector('#voiceButton').disabled")
        self.assertEqual([url for url, _ in self.posts], ["/api/transcribe"])
        self.assertEqual(self.errors, [])

    def test_empty_failed_recording_and_asr_failure_keep_existing_text(self):
        self.page.fill("#transcriptText", "保留我的编辑")
        self.page.evaluate("startFails = true")
        self.page.click("#voiceButton")
        self.page.wait_for_function("document.querySelector('#voiceMessage').textContent.includes('失败')")
        self.assertEqual(self.page.evaluate("trackStops"), 1)
        self.page.evaluate("startFails = false; emptyRecording = true")
        self.start_recording()
        self.stop_recording()
        self.page.wait_for_function("document.querySelector('#voiceMessage').textContent.includes('为空')")
        self.assertEqual(self.posts, [])
        self.page.evaluate("emptyRecording = false")
        self.asr_status = 503
        self.start_recording()
        self.stop_recording()
        self.page.wait_for_function("document.querySelector('#voiceMessage').textContent.includes('暂不可用')")
        self.assertEqual(self.page.locator("#transcriptText").input_value(), "保留我的编辑")
        self.assertFalse(self.page.locator("#transcriptText").evaluate("el => el.readOnly"))
        self.assertFalse(self.page.locator("#goEditButton").is_disabled())
        self.assertEqual(self.errors, [])

    def test_file_upload_and_duplicate_submit_are_independent_of_microphone(self):
        self.page.set_input_files("#audioInput", {"name": "lesson.wav", "mimeType": "audio/wav", "buffer": b"audio"})
        self.page.wait_for_function("document.querySelector('#uploadMessage').textContent.includes('已上传')")
        self.hold_asr = True
        self.assertEqual(self.page.locator("#voiceButton").get_attribute("aria-label"), "转写文件")
        self.page.click("#voiceButton")
        self.page.evaluate("document.querySelector('#transcribeForm').dispatchEvent(new Event('submit', {cancelable:true}))")
        self.page.wait_for_timeout(50)
        self.assertEqual(len(self.held), 1)
        self.finish_asr(self.held.pop())
        self.page.wait_for_function("document.querySelector('#transcriptText').value === '课堂转写正文'")
        self.assertEqual([url for url, _ in self.posts], ["/api/audio/upload", "/api/transcribe/existing"])
        self.assertEqual(self.page.evaluate("micCalls"), 0)
        self.page.fill("#transcriptText", "编辑后正文")
        self.assertFalse(self.page.locator("#goEditButton").is_disabled())
        self.assertEqual(self.errors, [])

    def test_failed_file_retry_preserves_edits_and_existing_reference(self):
        self.page.set_input_files("#audioInput", {"name": "lesson.wav", "mimeType": "audio/wav", "buffer": b"audio"})
        self.page.wait_for_function("document.querySelector('#uploadMessage').textContent.includes('已上传')")
        self.page.fill("#transcriptText", "用户编辑的文字")
        self.asr_status = 503
        self.page.click("#voiceButton")
        self.page.wait_for_function("document.querySelector('#uploadMessage').textContent.includes('暂不可用')")
        self.assertEqual(self.page.locator("#transcriptText").input_value(), "用户编辑的文字")
        self.assertFalse(self.page.locator("#transcriptText").evaluate("el => el.readOnly"))
        self.asr_status = 200
        self.page.click("#voiceButton")
        self.page.wait_for_function("document.querySelector('#transcriptText').value === '课堂转写正文'")
        self.assertEqual([url for url, _ in self.posts], ["/api/audio/upload", "/api/transcribe/existing", "/api/transcribe/existing"])
        self.assertEqual(self.page.evaluate("micCalls"), 0)

    def test_device_error_and_stop_failure_release_microphone_without_asr(self):
        self.page.fill("#transcriptText", "保留编辑")
        self.start_recording()
        self.page.evaluate("recorder.events.error()")
        self.page.wait_for_function("!document.querySelector('#voiceButton').disabled")
        self.assertIn("录音失败", self.page.locator("#voiceMessage").inner_text())
        self.assertEqual(self.posts, [])
        self.assertEqual(self.page.evaluate("trackStops"), 1)
        self.start_recording()
        self.page.evaluate("() => {recorder.stop = () => {throw Error('stop failed')}}")
        self.stop_recording()
        self.assertIn("结束录音失败", self.page.locator("#voiceMessage").inner_text())
        self.assertEqual(self.page.evaluate("trackStops"), 2)
        self.assertFalse(self.page.locator("#voiceButton").is_disabled())
        self.assertEqual(self.page.locator("#transcriptText").input_value(), "保留编辑")
        self.assertEqual(self.errors, [])

    def test_leaving_during_permission_or_recording_does_not_submit(self):
        self.page.evaluate("permissionPending = true")
        self.page.click("#voiceButton")
        self.page.evaluate("window.dispatchEvent(new Event('pagehide')); grantMic()")
        self.page.wait_for_function("trackStops === 1")
        self.assertEqual(self.posts, [])
        self.page.evaluate("window.dispatchEvent(new Event('pageshow')); permissionPending = false")
        self.start_recording()
        self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.page.wait_for_function("trackStops === 2")
        self.page.wait_for_timeout(50)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.errors, [])

    def test_cancel_replacing_file_keeps_edited_text(self):
        self.page.fill("#transcriptText", "尚未保存的编辑")
        self.page.once("dialog", lambda dialog: dialog.dismiss())
        self.page.click(".composer-upload")
        self.assertEqual(self.page.locator("#transcriptText").input_value(), "尚未保存的编辑")
        self.assertEqual(self.posts, [])

    def test_empty_asr_result_keeps_edits_and_restores_composer(self):
        self.text = ""
        self.page.fill("#transcriptText", "保留原文")
        previous = self.page.locator("#fileName").inner_text()
        self.start_recording()
        self.stop_recording()
        self.page.wait_for_function("document.querySelector('#voiceMessage').textContent.includes('为空')")
        self.assertEqual(self.page.locator("#transcriptText").input_value(), "保留原文")
        self.assertEqual(self.page.locator("#fileName").inner_text(), previous)
        self.assertFalse(self.page.locator("#voiceButton").is_disabled())

    def test_mp4_recorder_uses_matching_filename_and_keyboard_controls(self):
        self.page.evaluate("() => {MediaRecorder.isTypeSupported = type => type === 'audio/mp4'}")
        self.page.focus("#voiceButton")
        self.page.keyboard.press("Space")
        self.page.wait_for_function("document.querySelector('#voiceButton').getAttribute('aria-pressed') === 'true'")
        self.page.focus("#voiceButton")
        self.page.keyboard.press("Space")
        self.page.wait_for_function("document.querySelector('#transcriptText').value === '课堂转写正文'")
        self.assertIn(".mp4", self.posts[0][1])
        self.assertEqual([url for url, _ in self.posts], ["/api/transcribe"])
        self.assertEqual(self.errors, [])

    def test_layout_at_narrow_and_desktop_widths(self):
        for width in [320, 768, 1024, 1440]:
            self.page.set_viewport_size({"width": width, "height": 900})
            self.assertTrue(self.page.locator("#voiceButton").is_visible())
            self.assertEqual(self.page.locator("#transcribeButton").count(), 0)
            self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)
            voice, form = (self.page.locator(selector).bounding_box() for selector in ["#voiceButton", "#transcribeForm"])
            self.assertAlmostEqual(voice["x"] + voice["width"], form["x"] + form["width"] - 11, delta=1)

    def test_clear_file_switches_same_button_back_to_recording(self):
        self.page.set_input_files("#audioInput", {"name": "lesson.wav", "mimeType": "audio/wav", "buffer": b"audio"})
        self.page.wait_for_function("document.querySelector('#uploadMessage').textContent.includes('已上传')")
        self.page.click("#voiceResetButton")
        self.assertEqual(self.page.locator("#audioInput").input_value(), "")
        self.assertEqual(self.page.locator("#voiceButton").get_attribute("aria-label"), "开始录音")
        self.start_recording()
        self.stop_recording()
        self.page.wait_for_function("document.querySelector('#transcriptText').value === '课堂转写正文'")
        self.assertEqual([url for url, _ in self.posts], ["/api/audio/upload", "/api/transcribe"])

    def test_recording_reference_does_not_make_next_click_a_file_transcription(self):
        self.start_recording()
        self.stop_recording()
        self.page.wait_for_function("document.querySelector('#transcriptText').value === '课堂转写正文'")
        self.start_recording()
        self.assertEqual(self.page.evaluate("micCalls"), 2)
        self.assertEqual([url for url, _ in self.posts], ["/api/transcribe"])
        self.stop_recording()
        self.page.wait_for_function("!document.querySelector('#voiceButton').disabled")
        self.assertEqual([url for url, _ in self.posts], ["/api/transcribe", "/api/transcribe"])
