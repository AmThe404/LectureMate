import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from routes import look_routes, pages
from services import note_service
from services.lecture_manifest_service import complete_attempt, create_attempt
from services.look_service import LookError
from services.tongji_account_service import AccountNotFoundError


class ReplayPublicationTests(unittest.TestCase):
    endpoint = "/api/look/accounts/account/courses/course/lectures/lecture/captions.vtt"

    def setUp(self):
        from app import app

        self.app = app
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="student", username="student")
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root = Path(workspace.name)
        self.notes = root / "notes.json"
        self.notes.write_text("[]", encoding="utf-8")
        for module, name, value in (
            (note_service, "DATA_FILE", self.notes),
            (note_service, "AUDIO_OUTPUT_FOLDER", root / "outputs"),
            (look_routes, "AUDIO_OUTPUT_FOLDER", root / "outputs"),
            (pages, "AUDIO_OUTPUT_FOLDER", root / "outputs"),
        ):
            self.start_patch(patch.object(module, name, value))
        self.manager = self.start_patch(patch.object(look_routes, "get_tongji_account_service")).return_value
        self.look = Mock()
        self.look.get_lectures.return_value = [{"id": "lecture", "has_replay": True}]
        self.manager.get_courses.return_value = [{"id": "course"}]
        self.manager.call.side_effect = lambda _user, _account, operation: operation(self.look)

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def publish(self, utterances, *, account="account", published=True, notifications=(), slides=None):
        scope = {"owner_user_id": "student", "account_id": account, "course_id": "course", "lecture_id": "lecture"}
        root = look_routes.account_output_dir("student", account, "course", "lecture")
        attempt = create_attempt(root, scope, operation="regenerate")
        generation = root / "generations" / attempt["run_id"]
        generation.mkdir(parents=True)
        for name, content in {
            "notes.md": "note", "transcript.txt": "raw text without timings", "transcript.srt": "srt",
            "transcript.json": json.dumps({**scope, "utterances": utterances}), "timeline.txt": "timeline",
            "lecture_analysis.json": json.dumps({"class_analysis": {}, "notifications": list(notifications)}),
        }.items():
            (generation / name).write_text(content, encoding="utf-8")
        if slides is not None:
            directory = generation / "slides"
            directory.mkdir()
            for slide in slides:
                (directory / slide["filename"]).write_bytes(b"fixture")
            (directory / "index.json").write_text(json.dumps({"course_id": "course", "lecture_id": "lecture", "items": slides}), encoding="utf-8")
        note = note_service.create_or_update_look_note(
            "student", "course", "lecture", generation, account_id=account, username="student",
        )
        if published:
            complete_attempt(root, attempt, look_routes._generation_artifacts(generation), note["id"])
        return note["id"]

    def test_replay_captions_encode_published_zero_start_and_hour_cues(self):
        self.publish([
            {"start_time": 3661456, "end_time": 3662000, "transcript": "后段"},
            {"start_time": 0, "end_time": 1234, "transcript": "开头 <b> &\n\n--> 文本"},
        ])
        response = self.client.get(self.endpoint)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content_type, "text/vtt; charset=utf-8")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.get_data(as_text=True), "WEBVTT\n\n"
                         "00:00:00.000 --> 00:00:01.234\n开头 &lt;b&gt; &amp; --&gt; 文本\n\n"
                         "01:01:01.456 --> 01:01:02.000\n后段\n\n")
        self.look.get_video_url.assert_not_called()

    def test_replay_captions_empty_with_no_segments_or_no_publication(self):
        self.assertEqual(self.client.get(self.endpoint).data, b"WEBVTT\n\n")
        self.publish([], published=True)
        self.assertEqual(self.client.get(self.endpoint).data, b"WEBVTT\n\n")
        self.publish([{"start_time": 0, "end_time": 1000, "transcript": "staged"}], account="draft", published=False)
        self.assertEqual(self.client.get(self.endpoint.replace("/account/", "/draft/")).data, b"WEBVTT\n\n")

    def test_replay_captions_do_not_leak_across_accounts_courses_or_users(self):
        self.publish([{"start_time": 0, "end_time": 1000, "transcript": "private caption"}])
        self.assertEqual(self.app.test_client().get(self.endpoint).status_code, 401)
        self.assertEqual(self.client.get(self.endpoint.replace("/account/", "/second/")).data, b"WEBVTT\n\n")
        self.assertEqual(self.client.get(self.endpoint.replace("/course/", "/other/")).status_code, 403)
        self.assertEqual(self.client.get(self.endpoint.replace("/lecture/", "/other/")).status_code, 409)
        with self.client.session_transaction() as session:
            session.update(user_id="other", username="other")
        self.manager.get_owned_account.side_effect = AccountNotFoundError
        before = self.manager.get_courses.call_count
        denied = self.client.get(self.endpoint)
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(self.manager.get_courses.call_count, before)
        self.assertNotIn(b"private caption", denied.data)

    def test_notifications_use_same_publication_as_note_detail_and_keep_zero(self):
        notices = [
            {"title": "作业", "summary": "提交练习", "category": "action", "deadline": "周五",
             "source_time": {"start": 0, "end": 2}, "evidence_segment_ids": ["S0001"]},
            {"title": "安排", "summary": "下周照常", "category": "notice",
             "source_time": {"start": None, "end": None}, "evidence_segment_ids": []},
            {"text": "历史通知继续展示", "timestamp": 8},
        ]
        note_id = self.publish([], notifications=notices)
        endpoint = self.endpoint.replace("captions.vtt", "notifications")
        response = self.client.get(endpoint)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        detail = self.client.get(f"/api/notes/{note_id}").get_json()["data"]
        actual = response.get_json()["data"]["notifications"]
        expected = detail["analysis"]["notifications"]
        for card, from_note in zip(actual, expected, strict=True):
            expected_start = None if "legacy_type" in from_note else from_note["source_time"]["start"]
            self.assertEqual(card["source_time"]["start"], expected_start)
            for field in ("title", "summary", "category", "deadline"):
                self.assertEqual(card[field], from_note.get(field))
            self.assertNotIn("evidence_segment_ids", card)
        self.assertEqual(actual[0]["source_time"]["start"], 0)
        self.assertIsNone(actual[1]["source_time"]["start"])
        self.assertIsNone(actual[2]["source_time"]["start"])
        self.assertEqual(self.client.get(endpoint.replace("/account/", "/second/")).get_json()["data"]["notifications"], [])
        self.assertEqual(self.client.get(endpoint.replace("/course/", "/other/")).status_code, 403)
        self.assertEqual(self.client.get(endpoint.replace("/lecture/", "/other/")).status_code, 409)
        self.manager.get_owned_account.side_effect = AccountNotFoundError
        self.assertEqual(self.client.get(endpoint).status_code, 404)
        self.assertEqual(self.app.test_client().get(endpoint).status_code, 401)

    def test_notifications_empty_or_read_error_do_not_block_playback(self):
        endpoint = self.endpoint.replace("captions.vtt", "notifications")
        self.assertEqual(self.client.get(endpoint).get_json()["data"]["notifications"], [])
        self.publish([], published=False)
        self.assertEqual(self.client.get(endpoint).get_json()["data"]["notifications"], [])
        self.publish([])
        self.assertEqual(self.client.get(endpoint).get_json()["data"]["notifications"], [])
        with patch.object(look_routes, "read_published_look_notes", side_effect=OSError):
            self.assertEqual(self.client.get(endpoint).status_code, 503)
            self.look.get_video_url.return_value = "https://example.test/video.mp4"
            self.assertEqual(self.client.get(endpoint.replace("notifications", "replay")).status_code, 200)

    def test_slides_require_publication_and_distinguish_empty_and_untimed(self):
        endpoint = self.endpoint.replace("captions.vtt", "slides")
        expected = {"state": "empty", "slides": []}
        self.assertEqual(self.client.get(endpoint).get_json()["data"], expected)
        self.publish([], published=False, slides=[{"filename": "fake.jpg", "timestamp": 20}])
        self.assertEqual(self.client.get(endpoint).get_json()["data"], expected)
        self.publish([], slides=[{"filename": "missing.jpg"}, {"filename": "invalid.jpg", "timestamp": -3}])
        result = self.client.get(endpoint).get_json()["data"]
        self.assertEqual(result["state"], "untimed")
        self.assertEqual([(row["sequence"], row["time"]) for row in result["slides"]], [(1, None), (2, None)])

    def test_slides_confirm_legacy_zero_and_serve_only_owner_scoped_images(self):
        endpoint = self.endpoint.replace("captions.vtt", "slides")
        self.publish([], slides=[
            {"filename": "late.jpg", "timestamp": 25},
            {"filename": "unconfirmed.jpg", "timestamp": 0, "image_url": "https://test.invalid/unconfirmed.jpg"},
            {"filename": "confirmed.jpg", "timestamp": 0, "image_url": "https://test.invalid/confirmed.jpg"},
            {"filename": "earlier.jpg", "timestamp": 10},
        ])
        self.look.get_ppt_snapshots.return_value = [
            {"created_sec": None, "image_url": "https://test.invalid/unconfirmed.jpg"},
            {"created_sec": 0, "image_url": "https://test.invalid/confirmed.jpg"},
        ]
        response = self.client.get(endpoint)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        result = response.get_json()["data"]
        self.assertEqual(result["state"], "ready")
        self.assertEqual([(row["sequence"], row["time"]) for row in result["slides"]],
                         [(1, 25), (2, None), (3, 0), (4, 10)])
        image = result["slides"][1]["url"]
        self.assertTrue(image.startswith("/outputs/users/student/"))
        with self.client.get(image) as content:
            self.assertEqual(content.status_code, 200)
            self.assertEqual(content.data, b"fixture")
        self.assertEqual(self.app.test_client().get(image).status_code, 401)
        self.look.get_ppt_snapshots.side_effect = LookError("upstream failed")
        fallback = self.client.get(endpoint).get_json()["data"]["slides"]
        self.assertEqual([row["time"] for row in fallback], [25, None, None, 10])
        self.assertEqual(self.client.get(endpoint.replace("/account/", "/second/")).get_json()["data"]["state"], "empty")
        self.assertEqual(self.client.get(endpoint.replace("/course/", "/other/")).status_code, 403)
        with self.client.session_transaction() as session:
            session.update(user_id="other", username="other")
        self.assertEqual(self.client.get(image).status_code, 403)
