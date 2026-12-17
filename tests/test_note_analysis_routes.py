import unittest
from unittest.mock import ANY, patch


class NoteAnalysisRouteTests(unittest.TestCase):
    @staticmethod
    def commit(note_id, expected, changes):
        from routes.note_routes import read_notes
        return {**next(note for note in read_notes() if note["id"] == note_id), **changes}

    def setUp(self):
        import app as app_module

        self.app = app_module.create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="note-analysis-test")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = "student"
            session["username"] = "student"

    def test_analysis_persists_a_validated_class_analysis_and_notifications_on_the_note(self):
        note = {
            "id": "note-1",
            "user_id": "student",
            "username": "student",
            "title": "课堂",
            "content": "# 本周课堂笔记\n\n复习了矩阵运算，并布置作业。",
            "content_origin": "generated",
            "transcript": "本周完成作业。",
            "transcript_segments": [{"text": "本周完成作业。", "start": 12.0, "end": 15.0}],
        }
        analysis = {
            "class_analysis": {"groups": [{"category": "other", "points": ["布置作业。"]}]},
            "notifications": [{"title": "作业", "summary": "完成作业", "scope": "class", "category": "action", "deadline": None, "evidence_segment_ids": ["S0001"], "source_time": {"start": 12.0, "end": 15.0}, "evidence": []}],
        }

        with patch("routes.note_routes.read_notes", return_value=[note]), patch(
            "routes.note_routes.commit_note_changes", side_effect=self.commit
        ) as write_notes, patch("routes.note_routes.build_class_overview", return_value=analysis["class_analysis"]) as overview, patch(
            "routes.note_routes.analyze_lecture", return_value={"notifications": analysis["notifications"]}
        ) as analyze:
            response = self.client.post("/api/notes/note-1/analyze")

        self.assertEqual(response.status_code, 200)
        overview.assert_called_once_with(note["content"], ANY, ANY)
        analyze.assert_called_once_with(
            note["transcript"], note["transcript_segments"], analyzer=ANY,
            repairer=ANY,
            notification_merger=ANY, notification_merger_repairer=ANY,
            notification_coreferencer=ANY,
            notification_synthesizer=ANY,
        )
        saved_note = write_notes.call_args.args[2]
        self.assertEqual(saved_note["analysis"], analysis)

    def test_analysis_rejects_empty_notes_without_calling_overview_or_notifications(self):
        note = {"id": "note-1", "user_id": "student", "content": "  \n  ", "transcript": "完整转写"}
        with patch("routes.note_routes.read_notes", return_value=[note]), patch(
            "routes.note_routes.commit_note_changes", side_effect=self.commit
        ) as write_notes, patch("routes.note_routes.build_class_overview") as overview, patch(
            "routes.note_routes.analyze_lecture"
        ) as analyze:
            response = self.client.post("/api/notes/note-1/analyze")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["data"]["code"], "NOTES_REQUIRED")
        write_notes.assert_not_called()
        overview.assert_not_called()
        analyze.assert_not_called()

    def test_analysis_rejects_unprocessed_note_prose_as_overview_input(self):
        note = {"id": "note-1", "user_id": "student", "content": "原始录音转写", "content_origin": "user_modified", "transcript": "原始录音转写"}
        with patch("routes.note_routes.read_notes", return_value=[note]), patch("routes.note_routes.commit_note_changes") as save, patch("routes.note_routes.build_class_overview") as overview:
            response = self.client.post("/api/notes/note-1/analyze")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["data"]["code"], "NOTES_REQUIRED")
        overview.assert_not_called()
        save.assert_not_called()

    def test_analysis_requires_independent_transcript_for_notifications(self):
        note = {"id": "note-1", "user_id": "student", "content": "# 已生成课堂笔记", "content_origin": "generated"}
        with patch("routes.note_routes.read_notes", return_value=[note]), patch("routes.note_routes.commit_note_changes") as save, patch("routes.note_routes.build_class_overview") as overview:
            response = self.client.post("/api/notes/note-1/analyze")
        self.assertEqual(response.status_code, 400)
        overview.assert_not_called()
        save.assert_not_called()

    def test_analysis_failure_does_not_write_fallback_data_to_note(self):
        note = {"id": "note-1", "user_id": "student", "title": "课堂", "content": "# 已生成笔记", "content_origin": "generated", "transcript": "转写"}
        with patch("routes.note_routes.read_notes", return_value=[note]), patch(
            "routes.note_routes.commit_note_changes", side_effect=self.commit
        ) as write_notes, patch("routes.note_routes.build_class_overview", return_value={"groups": [{"category": "other", "points": ["转写"]}]}), patch("routes.note_routes.analyze_lecture", return_value={"notifications": [], "error": "模型服务请求失败"}):
            response = self.client.post("/api/notes/note-1/analyze")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json()["data"]["code"], "ANALYSIS_PARTIAL")
        saved_note = write_notes.call_args.args[2]
        self.assertEqual(saved_note["analysis"]["class_analysis"], {"groups": [{"category": "other", "points": ["转写"]}]})
        self.assertNotIn("notifications", saved_note["analysis"])

    def test_overview_failure_still_persists_successful_notifications(self):
        note = {"id": "note-1", "user_id": "student", "title": "课堂", "content": "# 已生成笔记", "content_origin": "generated", "transcript": "转写"}
        notifications = [{"title": "作业", "summary": "完成作业"}]
        with patch("routes.note_routes.read_notes", return_value=[note]), patch("routes.note_routes.commit_note_changes", side_effect=self.commit) as write_notes, patch(
            "routes.note_routes.build_class_overview", side_effect=RuntimeError("overview failed")
        ), patch("routes.note_routes.analyze_lecture", return_value={"notifications": notifications}):
            response = self.client.post("/api/notes/note-1/analyze")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json()["data"]["code"], "ANALYSIS_PARTIAL")
        saved_note = write_notes.call_args.args[2]
        self.assertNotIn("class_analysis", saved_note["analysis"])
        self.assertEqual(saved_note["analysis"]["notifications"], notifications)

    def test_look_note_detail_omits_transcript_until_the_dedicated_endpoint_is_requested(self):
        note = {
            "id": "look-note-1",
            "user_id": "student",
            "username": "student",
            "title": "课堂",
            "content": "# 课堂笔记",
            "source_type": "look",
            "source": {"course_id": "course-1", "lecture_id": "lecture-1"},
            "transcript": "很长的原始转写",
            "transcript_segments": [{"text": "很长的原始转写", "start": 0, "end": 75}],
            "transcript_txt": "users/student/look/course-1_lecture-1/transcript.txt",
            "transcript_srt": "users/student/look/course-1_lecture-1/transcript.srt",
        }

        with patch("routes.note_routes.read_notes", return_value=[note]):
            detail = self.client.get("/api/notes/look-note-1")
            transcript = self.client.get("/api/notes/look-note-1/transcript")

        self.assertEqual(detail.status_code, 200)
        self.assertNotIn("transcript", detail.get_json()["data"])
        self.assertEqual(transcript.status_code, 200)
        self.assertEqual(transcript.get_json()["data"]["transcript"], "很长的原始转写")
        self.assertEqual(transcript.get_json()["data"]["duration_seconds"], 75.0)

    def test_manual_note_create_edit_delete_preserves_folder_and_canonical_schema(self):
        from services.note_service import read_notes
        from services.storage_service import write_json_list
        from utils.config import DATA_FILE
        write_json_list(DATA_FILE, [])
        with patch("services.note_service.validate_folder_id", return_value=("folder-1", None)):
            created = self.client.post("/api/notes", json={"title": "Manual", "content": "Body", "folder_id": "folder-1"})
            self.assertEqual(created.status_code, 201)
            note = created.get_json()["data"]
            expected_fields = {
                "id", "note_state", "user_id", "username", "title", "title_origin", "content", "content_origin",
                "source_type", "source", "analysis", "artifacts", "audio_filename", "tags",
                "rewritten_content", "rewrite_versions", "folder_id", "created_at", "updated_at",
            }
            self.assertEqual(set(note), expected_fields)
            self.assertEqual(note["source_type"], "manual")
            self.assertEqual(read_notes()[0]["folder_id"], "folder-1")
            edited = self.client.put(f"/api/notes/{note['id']}", json={"title": "Edited", "content": "Updated body"})
            self.assertEqual(edited.status_code, 200)
            self.assertEqual(set(edited.get_json()["data"]), expected_fields)
            self.assertEqual(read_notes()[0]["folder_id"], "folder-1")
            self.assertEqual(read_notes()[0]["content"], "Updated body")
            detail = self.client.get(f"/api/notes/{note['id']}")
            self.assertEqual(set(detail.get_json()["data"]), expected_fields | {"audio"})
            self.assertEqual(self.client.delete(f"/api/notes/{note['id']}").status_code, 200)
            self.assertEqual(read_notes(), [])

    def test_note_collection_filters_by_source_type(self):
        notes = [
            {"id": "manual", "user_id": "student", "title": "手动", "content": "内容", "source_type": "manual"},
            {"id": "look", "user_id": "student", "title": "课堂", "content": "内容", "source_type": "look", "source": {"course_id": "c", "lecture_id": "l"}},
        ]
        with patch("routes.note_routes.read_note_summaries", return_value=notes):
            response = self.client.get("/api/notes?source_type=look")

        self.assertEqual(response.status_code, 200)
        self.assertEqual([note["id"] for note in response.get_json()["data"]], ["look"])

    def test_list_and_search_return_summaries_with_combined_filters(self):
        notes = [
            {"id": "look", "user_id": "student", "title": "矩阵", "content": "很长的正文", "source_type": "look", "source": {"course_id": "c", "lecture_id": "l", "account_id": "a"}, "folder_id": "folder-1", "transcript": "不应返回", "transcript_segments": [{"text": "x", "start": 0, "end": 1}]},
            {"id": "manual", "user_id": "student", "title": "矩阵", "content": "手动", "source_type": "manual", "folder_id": "folder-1"},
            {"id": "other-folder", "user_id": "student", "title": "矩阵", "content": "正文", "source_type": "look", "folder_id": "folder-2"},
        ]
        with patch("routes.note_routes.read_note_summaries", return_value=notes), patch("routes.note_routes.read_notes", return_value=notes), patch("services.search_service.read_notes", return_value=notes), patch("services.note_service.validate_folder_id", return_value=("folder-1", None)):
            listed = self.client.get("/api/notes?source_type=look&folder_id=folder-1")
            searched = self.client.get("/api/notes/search?q=矩阵&source_type=look&folder_id=folder-1")
            empty_search = self.client.get("/api/notes/search?source_type=look&folder_id=folder-1")
        self.assertEqual([note["id"] for note in listed.get_json()["data"]], ["look"])
        self.assertEqual([note["id"] for note in searched.get_json()["data"]], ["look"])
        self.assertEqual(empty_search.get_json()["data"], listed.get_json()["data"])
        self.assertEqual(set(listed.get_json()["data"][0]), {
            "id", "title", "source_type", "source", "folder_id", "tags", "created_at", "updated_at",
            "preview", "has_analysis", "has_notices",
        })
        self.assertNotIn("transcript", listed.get_json()["data"][0])
        self.assertNotIn("transcript_segments", searched.get_json()["data"][0])


if __name__ == "__main__":
    unittest.main()
