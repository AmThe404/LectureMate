import json
import os
import time
from copy import deepcopy
import tempfile
import unittest
from pathlib import Path
from threading import RLock
from unittest.mock import patch

from services.note_service import (
    build_note,
    create_or_update_look_note,
    delete_look_note,
    find_note_by_source,
    normalize_note,
    read_note_summaries,
    read_notes,
    resolve_note_audio,
    restore_look_note,
    rollback_look_note,
    serialize_note_summary,
    write_notes,
)


class NoteArtifactTests(unittest.TestCase):
    def test_editor_draft_audio_reference_is_preserved_and_excluded_from_cleanup(self):
        from services.audio_cleanup_service import candidates

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            output = root / "outputs"
            wav = output / "users" / "student" / ("a" * 32) / "audio.wav"
            wav.parent.mkdir(parents=True)
            wav.write_bytes(b"wav")
            old = time.time() - 7200
            os.utime(wav, (old, old))
            reference = wav.relative_to(output).as_posix()
            with patch("services.note_service.AUDIO_OUTPUT_FOLDER", output), patch(
                "services.note_service.current_user_id", return_value="student"
            ), patch("services.note_service.current_username", return_value="student"):
                note, error = build_note({"title": "课堂", "content": "转写内容", "source_audio": reference})
            self.assertIsNone(error)
            self.assertEqual(note["audio_filename"], reference)
            notes_file = root / "notes.json"
            notes_file.write_text(json.dumps([note]), encoding="utf-8")
            with patch("services.audio_cleanup_service.get_processing_task_service") as tasks:
                tasks.return_value.list_owned.return_value = []
                self.assertEqual(candidates("student", root / "uploads", output, notes_file), [])

    def test_note_summaries_only_include_list_fields(self):
        with tempfile.TemporaryDirectory() as workspace:
            note_file = Path(workspace) / "notes.json"
            note_file.write_text(json.dumps([{
                "id": "summary", "user_id": "owner", "title": "列表笔记",
                "content": "正文" * 200, "tags": ["重点"], "source_type": "manual",
                "folder_id": "folder", "created_at": "created", "updated_at": "updated",
            }]), encoding="utf-8")
            with patch("services.note_service.DATA_FILE", note_file), patch(
                "services.note_service.current_user_id", return_value="owner"
            ):
                summaries = read_note_summaries()

        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["preview"], "正文" * 120)
        self.assertNotIn("content", summaries[0])
        self.assertEqual(summaries[0]["folder_id"], "folder")

    def test_normalize_note_outputs_only_canonical_v2_fields(self):
        note = normalize_note({
            "id": "legacy", "user_id": "student", "username": "student", "title": "旧笔记",
            "content": "", "notes_markdown": "旧 Markdown", "generated_content": "旧生成正文",
            "source_audio": "users/student/legacy.wav", "audio_file": "users/student/legacy.wav",
            "transcript": "旧转写", "transcript_txt": "users/student/task/transcript.txt",
            "transcript_srt": "users/student/task/transcript.srt", "transcript_segments": [{"text": "旧转写", "start": 0, "end": 1}],
            "timeline": "旧时间线", "slides": [{"filename": "001.jpg"}],
            "class_analysis": {"text": "旧分析"}, "notifications": [{"text": "旧通知"}],
        })

        self.assertEqual(set(note), {
            "id", "note_state", "user_id", "username", "title", "title_origin", "content", "content_origin",
            "source_type", "source", "analysis", "artifacts", "audio_filename", "tags",
            "rewritten_content", "rewrite_versions", "folder_id", "created_at", "updated_at",
        })
        self.assertEqual(note["content"], "旧 Markdown")
        self.assertEqual(note["analysis"]["class_analysis"], {"text": "旧分析"})
        self.assertEqual(note["analysis"]["notifications"][0]["summary"], "旧通知")
        self.assertEqual(note["analysis"]["notifications"][0]["title"], "课堂通知")
        self.assertEqual(note["artifacts"]["transcript_txt"], "users/student/task/transcript.txt")

    def test_normalize_note_preserves_canonical_notification_fields(self):
        event = {"title": "作业", "summary": "完成第三章", "scope": "class", "category": "action", "source_time": {"start": 10, "end": 20}, "evidence_segment_ids": ["S0001"], "evidence": []}
        groups = {"groups": [{"category": "method", "points": ["矩阵乘法"]}]}
        note = normalize_note({"id": "v2", "title": "课堂", "content": "内容", "analysis": {"class_analysis": groups, "notifications": [event]}})
        self.assertEqual(note["analysis"]["class_analysis"], groups)
        self.assertEqual(note["analysis"]["notifications"], [event])

    def test_normalizes_stage_three_artifacts_as_output_references(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            audio_path = output_root / "users" / "student" / "task" / "audio.wav"
            audio_path.parent.mkdir(parents=True)
            audio_path.write_bytes(b"audio")
            note = normalize_note(
                {
                    "id": "note-1",
                    "user_id": "student",
                    "title": "课堂",
                    "content": "课堂内容",
                    "audio_filename": "users/student/task/audio.wav",
                    "transcript": "课堂内容",
                    "transcript_txt": "users/student/task/transcript.txt",
                    "transcript_srt": "users/student/task/transcript.srt",
                }
            )
            with patch("services.note_service.AUDIO_OUTPUT_FOLDER", output_root):
                note = normalize_note(note)

        self.assertEqual(note["audio_filename"], "users/student/task/audio.wav")
        self.assertEqual(note["artifacts"]["transcript_txt"], "users/student/task/transcript.txt")
        self.assertEqual(note["artifacts"]["transcript_srt"], "users/student/task/transcript.srt")

    def test_note_keeps_explicit_origin_fields_without_inference(self):
        note = normalize_note({"id": "legacy", "title": "旧笔记", "content": "内容"})

        self.assertEqual(note["source_type"], "manual")
        self.assertIsNone(note["source"])
        self.assertEqual(note["title_origin"], "")
        self.assertEqual(note["content_origin"], "")

    def test_find_note_by_source_is_owner_scoped_and_ignores_titles(self):
        notes = [
            normalize_note({
                "id": "owner-note",
                "title": "同名课次",
                "content": "内容",
                "user_id": "owner",
                "source_type": "look",
                "source": {"course_id": "course-1", "lecture_id": "lecture-1", "account_id": "account-1"},
            }),
            normalize_note({
                "id": "other-note",
                "title": "同名课次",
                "content": "内容",
                "user_id": "other",
                "source_type": "look",
                "source": {"course_id": "course-1", "lecture_id": "lecture-1", "account_id": "account-2"},
            }),
        ]

        found = find_note_by_source(notes, "owner", "look", "course-1", "lecture-1", "account-1")

        self.assertEqual(found["id"], "owner-note")

    def test_look_note_upsert_reuses_note_and_keeps_user_organization(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            note_file = Path(workspace) / "notes.json"
            note_file.write_text("[]", encoding="utf-8")
            output = output_root / "users" / "owner" / "look" / "account" / "course-1_lecture-1"
            (output / "slides").mkdir(parents=True)
            (output / "notes.md").write_text("# 课堂笔记\n\n内容", encoding="utf-8")
            (output / "transcript.txt").write_text("原始转写", encoding="utf-8")
            (output / "transcript.srt").write_text("字幕", encoding="utf-8")
            (output / "timeline.txt").write_text("00:00:00-00:05:00：课程开始", encoding="utf-8")
            (output / "transcript.json").write_text(json.dumps({"utterances": [{"transcript": "第一段", "start_time": 0, "end_time": 1500}]}), encoding="utf-8")
            (output / "lecture_analysis.json").write_text(json.dumps({"class_analysis": {"groups": [{"category": "other", "points": ["矩阵分析"]}]}, "notifications": [{"text": "作业"}]}), encoding="utf-8")
            (output / "slides" / "index.json").write_text(json.dumps({"items": [{"filename": "001.jpg"}]}), encoding="utf-8")

            with patch("services.note_service.DATA_FILE", note_file), patch("services.note_service.AUDIO_OUTPUT_FOLDER", output_root):
                created = create_or_update_look_note(
                    "owner", "course-1", "lecture-1", output,
                    course_name="线性代数", lecture_name="矩阵运算", lecture_date="2026-09-28", lecture_date_source="class_begin", lecture_sequence_label="2026-9-4", username="owner", account_id="account-1",
                )
                created["title"] = "我的课程标题"
                created["title_origin"] = "user"
                created["folder_id"] = "folder-1"
                created["tags"] = ["重点"]
                from services.note_service import write_notes
                write_notes([created])
                updated = create_or_update_look_note(
                    "owner", "course-1", "lecture-1", output,
                    course_name="线性代数", lecture_name="矩阵运算", lecture_date="2026-09-28", username="owner", account_id="account-1",
                )

                self.assertEqual(updated["id"], created["id"])
                self.assertEqual(updated["title"], "我的课程标题")
                self.assertEqual(updated["folder_id"], "folder-1")
                self.assertEqual(updated["tags"], ["重点"])
                self.assertEqual(updated["source_type"], "look")
                self.assertEqual(updated["source"]["course_id"], "course-1")
                self.assertEqual(updated["source"]["lecture_sequence_label"], "2026-9-4")
                self.assertEqual(updated["source"]["lecture_date_source"], "class_begin")
                self.assertEqual(updated["content"], "# 课堂笔记\n\n内容")
                self.assertEqual(set(updated), {
                    "id", "note_state", "user_id", "username", "title", "title_origin", "content", "content_origin",
                    "source_type", "source", "analysis", "artifacts", "audio_filename", "tags",
                    "rewritten_content", "rewrite_versions", "folder_id", "created_at", "updated_at",
                })
                self.assertEqual(updated["analysis"]["class_analysis"], {"groups": [{"category": "other", "points": ["矩阵分析"]}]})
                self.assertEqual(updated["analysis"]["notifications"][0]["summary"], "作业")
                self.assertEqual(updated["artifacts"]["transcript_txt"], "users/owner/look/account/course-1_lecture-1/transcript.txt")
                self.assertNotIn("slides", updated)
                self.assertEqual(read_notes()[0]["id"], created["id"])

    def test_look_sync_preserves_user_content_but_updates_generated_fields(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root, note_file = Path(workspace) / "outputs", Path(workspace) / "notes.json"
            note_file.write_text("[]", encoding="utf-8")
            output = output_root / "users" / "owner" / "look" / "account" / "lesson"
            output.mkdir(parents=True)
            for name, value in {"notes.md": "第一版", "transcript.txt": "转写一", "timeline.txt": "时间线一"}.items():
                (output / name).write_text(value, encoding="utf-8")
            (output / "lecture_analysis.json").write_text('{"class_analysis":{"groups":[{"category":"other","points":["一"]}]},"notifications":[]}', encoding="utf-8")
            with patch("services.note_service.DATA_FILE", note_file), patch("services.note_service.AUDIO_OUTPUT_FOLDER", output_root):
                created = create_or_update_look_note("owner", "c", "l", output, account_id="a", username="owner")
                created["content"] = "我的正文"
                created["content_origin"] = "user_modified"
                from services.note_service import write_notes
                write_notes([created])
                (output / "notes.md").write_text("第二版", encoding="utf-8")
                (output / "lecture_analysis.json").write_text('{"class_analysis":{"groups":[{"category":"other","points":["二"]}]},"notifications":[{"text":"通知"}]}', encoding="utf-8")
                updated = create_or_update_look_note("owner", "c", "l", output, account_id="a", username="owner")
            self.assertEqual(updated["content"], "我的正文")
            self.assertEqual(updated["content"], "我的正文")
            self.assertEqual(updated["analysis"]["class_analysis"], {"groups": [{"category": "other", "points": ["二"]}]})
            self.assertEqual(updated["analysis"]["notifications"][0]["summary"], "通知")

    def test_same_lecture_in_two_accounts_creates_two_notes(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root, note_file = Path(workspace) / "outputs", Path(workspace) / "notes.json"
            note_file.write_text("[]", encoding="utf-8")
            with patch("services.note_service.DATA_FILE", note_file), patch("services.note_service.AUDIO_OUTPUT_FOLDER", output_root):
                first = create_or_update_look_note("owner", "c", "l", output_root / "users" / "owner" / "a", account_id="a", username="owner")
                second = create_or_update_look_note("owner", "c", "l", output_root / "users" / "owner" / "b", account_id="b", username="owner")
            self.assertNotEqual(first["id"], second["id"])

    def test_ownerless_note_is_not_visible_to_any_user(self):
        from services.note_service import user_notes
        with patch("services.note_service.current_user_id", return_value="user-a"):
            self.assertEqual(user_notes([normalize_note({"id": "legacy", "title": "旧", "content": "内容"})]), [])

    def test_manual_note_rejects_another_users_artifact_reference(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            other = output_root / "users" / "other" / "recording.wav"
            other.parent.mkdir(parents=True)
            other.write_bytes(b"audio")
            with patch("services.note_service.AUDIO_OUTPUT_FOLDER", output_root), patch(
                "services.note_service.current_user_id", return_value="owner"
            ), patch("services.note_service.current_username", return_value="owner"):
                note, error = build_note({
                    "title": "笔记", "content": "正文", "audio_filename": "users/other/recording.wav",
                })

        self.assertIsNone(note)
        self.assertEqual(error, "音频文件信息无效")

    def test_note_summaries_use_preview_for_manual_and_look_content(self):
        manual = serialize_note_summary(normalize_note({"id": "manual", "title": "手动", "content": "手动正文"}))
        look = serialize_note_summary(normalize_note({"id": "look", "title": "课程", "content": "课程正文", "generated_content": "生成正文", "source_type": "look"}))
        self.assertEqual(manual["preview"], "手动正文")
        self.assertEqual(look["preview"], "课程正文")
        self.assertNotIn("content", manual)
        self.assertNotIn("generated_content", look)

    def test_generated_title_is_corrected_but_user_title_is_preserved(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root, note_file = Path(workspace) / "outputs", Path(workspace) / "notes.json"
            note_file.write_text("[]", encoding="utf-8")
            output = output_root / "users" / "owner" / "lesson"
            output.mkdir(parents=True)
            with patch("services.note_service.DATA_FILE", note_file), patch("services.note_service.AUDIO_OUTPUT_FOLDER", output_root):
                created = create_or_update_look_note("owner", "c", "lecture-id", output, account_id="a", username="owner")
                corrected = create_or_update_look_note("owner", "c", "lecture-id", output, account_id="a", username="owner", lecture_name="可靠课次名")
                corrected_title = corrected["title"]
                corrected["title"] = "我的标题"
                corrected["title_origin"] = "user"
                from services.note_service import write_notes
                write_notes([corrected])
                preserved = create_or_update_look_note("owner", "c", "lecture-id", output, account_id="a", username="owner", lecture_name="新课次名")
            self.assertEqual(created["title"], "lecture-id")
            self.assertEqual(corrected_title, "可靠课次名")
            self.assertEqual(preserved["title"], "我的标题")

    def test_look_note_sync_does_not_infer_title_origin_from_legacy_title(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root, note_file = Path(workspace) / "outputs", Path(workspace) / "notes.json"
            output = output_root / "users" / "owner" / "lesson"
            output.mkdir(parents=True)
            legacy = [
                {"id": "generated", "user_id": "owner", "title": "lecture-id", "source_type": "look", "source": {"course_id": "c1", "lecture_id": "lecture-id", "account_id": "a"}},
                {"id": "user", "user_id": "owner", "title": "历史手动标题", "source_type": "look", "source": {"course_id": "c2", "lecture_id": "lecture-id", "account_id": "a"}},
            ]
            note_file.write_text(json.dumps(legacy), encoding="utf-8")
            with patch("services.note_service.DATA_FILE", note_file), patch("services.note_service.AUDIO_OUTPUT_FOLDER", output_root):
                corrected = create_or_update_look_note("owner", "c1", "lecture-id", output, account_id="a", lecture_name="真实课次名", username="owner")
                preserved = create_or_update_look_note("owner", "c2", "lecture-id", output, account_id="a", lecture_name="真实课次名", username="owner")
            self.assertEqual(corrected["title"], "真实课次名")
            self.assertEqual(preserved["title"], "真实课次名")


class LookNoteRestorationTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.note_file = Path(workspace.name) / "notes.json"
        self.note_file.write_text("[]", encoding="utf-8")
        self.output_root = Path(workspace.name) / "outputs"
        self.output = self.output_root / "users" / "owner" / "lesson"
        self.output.mkdir(parents=True)
        for target, value in (
            ("DATA_FILE", self.note_file), ("AUDIO_OUTPUT_FOLDER", self.output_root),
        ):
            patcher = patch(f"services.note_service.{target}", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.original = normalize_note({
            "id": "look-note", "user_id": "owner", "username": "original-owner",
            "title": "My custom title", "title_origin": "user",
            "content": "My edited content", "content_origin": "user_modified",
            "source_type": "look", "source": {
                "course_id": "c", "lecture_id": "l", "account_id": "a",
                "course_name": "Course", "lecture_name": "Lecture", "lecture_date": "2026-09-28",
                "lecture_sequence_label": "2026-9-4",
            },
            "analysis": {"class_analysis": {"text": "Original analysis"}, "notifications": [{
                "title": "Homework", "summary": "Read chapter one", "source_time": {"start": 1, "end": 2},
                "evidence_segment_ids": ["S1"], "evidence": [],
            }]},
            "artifacts": {key: f"users/owner/lesson/{key}" for key in (
                "transcript_txt", "transcript_srt", "transcript_json", "timeline", "slides_index",
            )},
            "audio_filename": "users/owner/lesson/audio.wav", "tags": ["custom", "important"],
            "folder_id": "folder-1", "rewritten_content": "My rewrite", "rewrite_versions": [{
                "id": "rewrite-1", "rewritten_content": "My rewrite", "created_at": "rewrite-time",
            }], "created_at": "creation-time", "updated_at": "edit-time",
        })
        write_notes([self.original])
        def delete_resources(owner_user_id, note_id, *, check_tasks=True, verify_access=True):
            notes = json.loads(self.note_file.read_text(encoding="utf-8"))
            note = next(item for item in notes if item.get("id") == note_id and item.get("user_id") == owner_user_id)
            if note.get("note_state") == "deleted":
                from services.note_service import LookNoteDeleteError
                raise LookNoteDeleteError("笔记已删除，请重新查询状态")
            source = note["source"]
            identity = {"owner_user_id": owner_user_id, "account_id": source["account_id"],
                        "course_id": source["course_id"], "lecture_id": source["lecture_id"]}
            snapshot = {"note_hash": "note", "manifest_hash": "manifest", "source": {
                "account_id": source["account_id"], "course_id": source["course_id"], "lecture_id": source["lecture_id"]},
                "title": note.get("title") or note_id, "course_name": "Course", "lecture_name": "Lecture"}
            return notes, note, identity, snapshot

        manager = type("Manager", (), {"_lock": RLock(), "get_owned_account": lambda self, _owner, _account: {"id": "a"}})()
        task_service = type("TaskService", (), {"_lock": RLock(), "list_owned": lambda self, _owner: []})()
        cache = type("Cache", (), {
            "update_lecture_note_state": lambda self, *_args, **_kwargs: None,
            "invalidate_lecture_state": lambda self, *_args, **_kwargs: None,
        })()
        patcher = patch("services.note_service._look_delete_resources", side_effect=delete_resources)
        patcher.start()
        self.addCleanup(patcher.stop)
        for target, value in (
            ("services.tongji_account_service.get_tongji_account_service", lambda: manager),
            ("services.processing_task_runtime.get_processing_task_service", lambda: task_service),
            ("services.look_cache_service.get_look_cache_service", lambda: cache),
        ):
            patcher = patch(target, new=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_delete_and_restore_preserve_every_normalized_field_without_artifacts(self):
        with patch("services.note_service.now_text", return_value="deletion-time"):
            delete_look_note("owner", self.original["id"])
        token = read_notes()[0]["deletion_token"]
        self.assertEqual(len(token), 32)
        revision = read_notes()[0]["_look_delete_revision"]
        self.assertNotEqual(revision, token)
        expected_deleted = {**self.original, "note_state": "deleted", "updated_at": "deletion-time",
                            "deletion_token": token, "_look_delete_revision": revision}
        self.assertEqual(read_notes(), [expected_deleted])
        self.assertEqual(normalize_note(expected_deleted), expected_deleted)
        with patch("services.note_service.now_text", return_value="restoration-time"), patch(
            "services.note_service._read_text", side_effect=AssertionError("Restoration must not read artifacts")
        ), patch("services.note_service._read_json", side_effect=AssertionError("Restoration must not read artifacts")):
            restored = restore_look_note("owner", self.original["id"])
        expected_restored = {**self.original, "updated_at": "restoration-time", "_look_delete_revision": revision}
        self.assertEqual(restored, expected_restored)
        self.assertEqual(read_notes(), [expected_restored])

    def test_stale_writers_cannot_replace_discard_or_mutate_deleted_snapshot(self):
        stale = deepcopy(self.original)
        delete_look_note("owner", stale["id"])
        snapshot = read_notes()[0]
        replacement = {**stale, "id": "replacement", "content": "New generation"}
        corrupt_deleted = {**snapshot, "content": "Overwritten snapshot", "tags": []}
        for candidate in ([stale], [replacement], [corrupt_deleted], []):
            with self.subTest(candidate=candidate):
                write_notes(candidate)
                self.assertEqual(read_notes(), [snapshot])
        synced = create_or_update_look_note("owner", "c", "l", self.output, account_id="a")
        self.assertEqual(synced, snapshot)
        self.assertEqual(read_notes(), [snapshot])

    def test_restore_is_owner_scoped_look_only_and_idempotent(self):
        manual = normalize_note({"id": "manual", "user_id": "owner", "content": "Manual"})
        write_notes([self.original, manual])
        delete_look_note("owner", self.original["id"])
        before = read_notes()
        for owner, note_id in (("other", "look-note"), ("owner", "missing"), ("owner", "manual")):
            self.assertIsNone(restore_look_note(owner, note_id))
            self.assertEqual(read_notes(), before)
        restored = restore_look_note("owner", "look-note")
        with patch("services.note_service.now_text", return_value="later-time"):
            self.assertEqual(restore_look_note("owner", "look-note"), restored)
        self.assertCountEqual(read_notes(), [manual, restored])

    def test_repeated_delete_does_not_change_snapshot_or_deletion_time(self):
        delete_look_note("owner", "look-note")
        snapshot = read_notes()
        with patch("services.note_service.now_text", return_value="later-time"):
            delete_look_note("owner", "look-note")
        self.assertEqual(read_notes(), snapshot)

    def test_intentional_regeneration_restores_and_updates_ai_preserving_user_edits(self):
        (self.output / "notes.md").write_text("Regenerated AI content", encoding="utf-8")
        (self.output / "transcript.txt").write_text("New transcript", encoding="utf-8")
        (self.output / "lecture_analysis.json").write_text(
            json.dumps({"class_analysis": {"groups": [{"category": "other", "points": ["New analysis"]}]}, "notifications": []}), encoding="utf-8",
        )
        delete_look_note("owner", "look-note")
        regenerated = create_or_update_look_note(
            "owner", "c", "l", self.output, account_id="a", restore_deleted=True,
        )
        self.assertEqual(regenerated["note_state"], "active")
        for field in (
            "id", "user_id", "username", "title", "title_origin", "content", "content_origin",
            "tags", "folder_id", "rewritten_content", "rewrite_versions", "created_at", "source",
        ):
            self.assertEqual(regenerated[field], self.original[field], field)
        self.assertEqual(regenerated["analysis"], {"class_analysis": {"groups": [{"category": "other", "points": ["New analysis"]}]}, "notifications": []})
        self.assertEqual(regenerated["artifacts"]["transcript_txt"], "users/owner/lesson/transcript.txt")
        self.assertEqual(read_notes(), [regenerated])

    def test_intentional_regeneration_updates_generated_content_after_deletion(self):
        generated = {**self.original, "title_origin": "generated", "content_origin": "generated"}
        write_notes([generated])
        delete_look_note("owner", "look-note")
        (self.output / "notes.md").write_text("New generated content", encoding="utf-8")
        regenerated = create_or_update_look_note(
            "owner", "c", "l", self.output, account_id="a", lecture_name="New generated title", restore_deleted=True,
        )
        self.assertEqual(regenerated["title"], "New generated title")
        self.assertEqual(regenerated["content"], "New generated content")
        self.assertEqual(regenerated["tags"], self.original["tags"])
        self.assertEqual(regenerated["folder_id"], self.original["folder_id"])
        self.assertEqual(read_notes(), [regenerated])

    def test_regeneration_does_not_restore_a_changed_deletion_snapshot(self):
        delete_look_note("owner", "look-note")
        first_deletion = read_notes()[0]
        restore_look_note("owner", "look-note")
        with patch("services.note_service.now_text", return_value="second-deletion-time"):
            delete_look_note("owner", "look-note")
        second_deletion = read_notes()[0]
        result = create_or_update_look_note(
            "owner", "c", "l", self.output, account_id="a", restore_deleted=True,
            expected_deleted_note=first_deletion,
        )
        self.assertEqual(result, second_deletion)
        self.assertEqual(read_notes(), [second_deletion])

    def test_regeneration_restores_an_unchanged_expected_deletion(self):
        delete_look_note("owner", "look-note")
        snapshot = read_notes()[0]
        result = create_or_update_look_note(
            "owner", "c", "l", self.output, account_id="a", restore_deleted=True,
            expected_deleted_note=snapshot,
        )
        self.assertEqual(result["note_state"], "active")
        self.assertEqual(read_notes(), [result])

    def test_rollback_restores_exact_active_or_deleted_snapshot(self):
        for deleted in (False, True):
            with self.subTest(deleted=deleted):
                if deleted:
                    delete_look_note("owner", "look-note")
                snapshot = read_notes()[0]
                published = create_or_update_look_note(
                    "owner", "c", "l", self.output, account_id="a", restore_deleted=True,
                )
                self.assertTrue(rollback_look_note(snapshot, published))
                self.assertEqual(read_notes(), [snapshot])

    def test_rollback_does_not_overwrite_concurrent_edit_or_deletion(self):
        for deleted in (False, True):
            with self.subTest(deleted=deleted):
                restore_look_note("owner", "look-note")
                snapshot = read_notes()[0]
                published = create_or_update_look_note("owner", "c", "l", self.output, account_id="a")
                if deleted:
                    delete_look_note("owner", "look-note")
                else:
                    write_notes([{**published, "content": "Concurrent edit"}])
                current = read_notes()
                self.assertFalse(rollback_look_note(snapshot, published))
                self.assertEqual(read_notes(), current)

    def test_rollback_removes_newly_created_note_without_snapshot(self):
        published = create_or_update_look_note("owner", "c2", "l2", self.output, account_id="a", username="owner")
        self.assertTrue(rollback_look_note(None, published))
        self.assertEqual(read_notes(), [self.original])

    def test_rollback_of_skipped_sync_does_not_restore_concurrent_deletion(self):
        delete_look_note("owner", "look-note")
        skipped = create_or_update_look_note("owner", "c", "l", self.output, account_id="a")
        self.assertFalse(rollback_look_note(self.original, skipped))
        self.assertEqual(read_notes(), [skipped])


class NoteAudioResolverTests(unittest.TestCase):
    def test_legacy_upload_audio_resolves_to_the_owned_upload_url(self):
        with tempfile.TemporaryDirectory() as workspace:
            upload_root, output_root = Path(workspace) / "uploads", Path(workspace) / "outputs"
            relative_path = "users/student/legacy.wav"
            path = upload_root / relative_path
            path.parent.mkdir(parents=True)
            path.write_bytes(b"audio")
            with patch("services.note_service.UPLOAD_FOLDER", upload_root), patch("services.note_service.AUDIO_OUTPUT_FOLDER", output_root):
                audio = resolve_note_audio({"user_id": "student", "source_audio": relative_path})

        self.assertEqual(audio, {
            "relative_path": relative_path,
            "url": f"/uploads/{relative_path}",
            "exists": True,
            "storage": "uploads",
            "missing": False,
        })

    def test_output_audio_is_preferred_when_both_compatible_locations_exist(self):
        with tempfile.TemporaryDirectory() as workspace:
            upload_root, output_root = Path(workspace) / "uploads", Path(workspace) / "outputs"
            relative_path = "users/student/recording.wav"
            for root in (upload_root, output_root):
                path = root / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"audio")
            with patch("services.note_service.UPLOAD_FOLDER", upload_root), patch("services.note_service.AUDIO_OUTPUT_FOLDER", output_root):
                audio = resolve_note_audio({"user_id": "student", "audio_filename": relative_path})

        self.assertTrue(audio["exists"])
        self.assertEqual(audio["storage"], "outputs")
        self.assertEqual(audio["url"], f"/outputs/{relative_path}")

    def test_missing_audio_keeps_reference_without_a_playable_url(self):
        with tempfile.TemporaryDirectory() as workspace:
            upload_root, output_root = Path(workspace) / "uploads", Path(workspace) / "outputs"
            relative_path = "users/student/missing.wav"
            with patch("services.note_service.UPLOAD_FOLDER", upload_root), patch("services.note_service.AUDIO_OUTPUT_FOLDER", output_root):
                audio = resolve_note_audio({"audio_url": f"/outputs/{relative_path}"})

        self.assertEqual(audio["relative_path"], relative_path)
        self.assertFalse(audio["exists"])
        self.assertTrue(audio["missing"])
        self.assertEqual(audio["url"], "")

    def test_update_without_audio_fields_preserves_existing_audio(self):
        existing = normalize_note({
            "id": "note-1", "user_id": "student", "username": "student", "created_at": "2026-01-01",
            "title": "旧标题", "content": "旧正文", "source_audio": "users/student/recording.wav",
        })

        updated, error = build_note({"title": "新标题", "content": "新正文"}, existing_note=existing)

        self.assertIsNone(error)
        self.assertEqual(updated["audio_filename"], "users/student/recording.wav")


if __name__ == "__main__":
    unittest.main()
