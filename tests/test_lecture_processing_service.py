import threading
import tempfile
import unittest
from pathlib import Path
import json
from unittest.mock import patch

from services.lecture_manifest_service import complete_attempt, create_attempt, read_manifest, update_attempt
from services.lecture_processing_service import KeyedLockRegistry, LectureAlreadyProcessingError, LectureProcessingService
from services.lecture_pipeline import LecturePipeline


class LectureOperationTests(unittest.TestCase):
    identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
    names = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json", "timeline": "timeline.txt", "notes": "notes.md", "analysis": "lecture_analysis.json", "slides_index": "slides/index.json"}

    def artifacts(self, stage):
        return {key: {"path": name, "bytes": (stage / name).stat().st_size} for key, name in self.names.items() if (stage / name).is_file()}

    def publish(self, root):
        attempt = create_attempt(root, self.identity)
        generation = root / "generations" / attempt["run_id"]
        (generation / "slides").mkdir(parents=True)
        for name in ("transcript.txt", "transcript.srt", "timeline.txt", "notes.md", "lecture_analysis.json"):
            (generation / name).write_text("old " + name, encoding="utf-8")
        (generation / "transcript.json").write_text(json.dumps({**self.identity, "notes_status": "success"}), encoding="utf-8")
        (generation / "slides/index.json").write_text(json.dumps({"items": [{"filename": "slide.jpg"}]}), encoding="utf-8")
        (generation / "slides/status.json").write_text('{"status": "completed", "count": 1}', encoding="utf-8")
        (generation / "slides/slide.jpg").write_bytes(b"image")
        (generation / "audio.mp3").write_bytes(b"audio")
        complete_attempt(root, attempt, self.artifacts(generation), "old-note")
        return generation

    def test_regenerate_seeds_only_inputs_runs_llm_and_preserves_old_generation(self):
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = self.publish(root)
            before = {str(path.relative_to(original)): path.read_bytes() for path in original.rglob("*") if path.is_file()}
            received = []
            pipeline = LecturePipeline(object(), object(), note_generator=lambda **values: received.append(values) or "fresh notes", class_overview_generator=lambda _notes: {"topics": [{"title": "fresh analysis", "overview": "本节主题概述。"}]}, lecture_analyzer=lambda *_args: {"local_events": []})

            def run(stage, checkpoint, reporter):
                self.assertFalse((stage / "audio.mp3").exists())
                self.assertFalse((stage / "notes.md").exists())
                self.assertFalse((stage / "lecture_analysis.json").exists())
                self.assertEqual((stage / "slides/slide.jpg").read_bytes(), b"image")
                self.assertEqual(json.loads((stage / "slides/status.json").read_text())["status"], "completed")
                return pipeline.process(object(), "course", "lecture", stage, operation="regenerate", resume_transcript=checkpoint, stage_reporter=reporter)

            manifest, started = service.process(root, self.identity, operation="regenerate", pipeline=run, sync_note=lambda _generation, note_id: {"id": note_id}, find_note=lambda *_args: None, artifact_builder=self.artifacts)
            self.assertTrue(started)
            self.assertNotEqual(manifest["active_result"]["run_id"], original.name)
            self.assertEqual(manifest["latest_attempt"]["operation"], "regenerate")
            self.assertEqual(received, [{"transcript": "old transcript.txt", "timeline": "old timeline.txt"}])
            published = root / "generations" / manifest["active_result"]["run_id"]
            self.assertEqual((published / "slides/slide.jpg").read_bytes(), b"image")
            self.assertIn("slides_index", manifest["active_result"]["artifacts"])
            self.assertEqual(before, {str(path.relative_to(original)): path.read_bytes() for path in original.rglob("*") if path.is_file()})

    def test_failed_regeneration_retry_reuses_only_its_verified_staging(self):
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = self.publish(root)

            def fail(stage, checkpoint, reporter):
                self.assertTrue(checkpoint)
                reporter("notes")
                raise RuntimeError("LLM failed")

            arguments = dict(sync_note=lambda _generation, note_id: {"id": note_id}, find_note=lambda *_args: None, artifact_builder=self.artifacts)
            with self.assertRaisesRegex(RuntimeError, "LLM failed"):
                service.process(root, self.identity, operation="regenerate", pipeline=fail, **arguments)
            partial = read_manifest(root, self.identity)
            self.assertEqual(partial["active_result"]["run_id"], original.name)
            attempt = partial["latest_attempt"]

            def retry(stage, checkpoint, reporter):
                self.assertEqual(stage.name, attempt["run_id"])
                self.assertTrue(checkpoint)
                (stage / "notes.md").write_text("new notes", encoding="utf-8")
                (stage / "lecture_analysis.json").write_text("new analysis", encoding="utf-8")

            completed, _ = service.process(root, self.identity, operation="regenerate", retry_run_id=attempt["run_id"], pipeline=retry, **arguments)
            self.assertEqual(completed["active_result"]["run_id"], attempt["run_id"])

    def test_interrupted_regeneration_retry_keeps_attempt_after_notes_metadata_changes(self):
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = self.publish(root)

            def interrupt(stage, checkpoint, reporter):
                self.assertTrue(checkpoint)
                (stage / "notes.md").write_text("new notes", encoding="utf-8")
                transcript = json.loads((stage / "transcript.json").read_text(encoding="utf-8"))
                transcript["notes_status"] = "success"
                (stage / "transcript.json").write_text(json.dumps(transcript), encoding="utf-8")
                raise KeyboardInterrupt("simulated worker termination before analysis")

            callbacks = dict(sync_note=lambda _generation, note_id: {"id": note_id}, find_note=lambda *_args: None, artifact_builder=self.artifacts)
            with self.assertRaises(KeyboardInterrupt):
                service.process(root, self.identity, operation="regenerate", pipeline=interrupt, **callbacks)
            interrupted = read_manifest(root, self.identity)["latest_attempt"]
            self.assertEqual(interrupted["status"], "processing")
            self.assertEqual(read_manifest(root, self.identity)["active_result"]["run_id"], original.name)

            def resume(stage, checkpoint, reporter):
                self.assertEqual(stage.name, interrupted["run_id"])
                self.assertTrue(checkpoint)
                self.assertEqual((stage / "notes.md").read_text(encoding="utf-8"), "new notes")
                (stage / "lecture_analysis.json").write_text("new analysis", encoding="utf-8")

            finished, _ = service.process(root, self.identity, operation="regenerate", retry_run_id=interrupted["run_id"], pipeline=resume, **callbacks)
            self.assertEqual(finished["active_result"]["run_id"], interrupted["run_id"])

    def test_interrupted_regeneration_does_not_trust_modified_transcript(self):
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            self.publish(root)

            def interrupt(stage, checkpoint, reporter):
                (stage / "transcript.txt").write_text("modified transcript", encoding="utf-8")
                raise KeyboardInterrupt("simulated crash")

            callbacks = dict(sync_note=lambda _generation, note_id: {"id": note_id}, find_note=lambda *_args: None, artifact_builder=self.artifacts)
            with self.assertRaises(KeyboardInterrupt):
                service.process(root, self.identity, operation="regenerate", pipeline=interrupt, **callbacks)
            old_run = read_manifest(root, self.identity)["latest_attempt"]["run_id"]

            def retry(stage, checkpoint, reporter):
                self.assertNotEqual(stage.name, old_run)
                self.assertNotEqual((stage / "transcript.txt").read_text(encoding="utf-8"), "modified transcript")
                (stage / "notes.md").write_text("regenerated", encoding="utf-8")
                (stage / "lecture_analysis.json").write_text("new analysis", encoding="utf-8")

            completed, _ = service.process(root, self.identity, operation="regenerate", retry_run_id=old_run, pipeline=retry, **callbacks)
            self.assertNotEqual(completed["active_result"]["run_id"], old_run)

    def test_invalid_regeneration_inputs_fail_without_running_pipeline(self):
        for invalid in ("identity", "missing_image", "escape", "missing_timeline", "slide_status"):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as workspace:
                root = Path(workspace)
                original = self.publish(root)
                if invalid == "identity":
                    (original / "transcript.json").write_text(json.dumps({**self.identity, "account_id": "wrong"}), encoding="utf-8")
                elif invalid == "missing_image":
                    (original / "slides/slide.jpg").unlink()
                elif invalid == "missing_timeline":
                    (original / "timeline.txt").unlink()
                elif invalid == "slide_status":
                    (original / "slides/status.json").write_text('{"status": "completed", "count": 0}', encoding="utf-8")
                else:
                    (original / "slides/index.json").write_text('{"items": [{"filename": "../audio.mp3"}]}', encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    LectureProcessingService().process(root, self.identity, operation="regenerate", pipeline=lambda *_args: self.fail("invalid source ran pipeline"), sync_note=lambda *_args: None, find_note=lambda *_args: None, artifact_builder=self.artifacts)
                self.assertEqual(read_manifest(root, self.identity)["active_result"]["run_id"], original.name)

    def test_regenerate_preserves_failed_and_empty_slide_status_without_downloading(self):
        for status in ("failed", "skipped_no_slides"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as workspace:
                root = Path(workspace)
                generation = self.publish(root)
                (generation / "slides/index.json").unlink()
                (generation / "slides/status.json").write_text(json.dumps({"status": status, "count": 0}), encoding="utf-8")
                manifest = read_manifest(root, self.identity)
                complete_attempt(root, manifest["latest_attempt"], self.artifacts(generation), "old-note")
                pipeline = LecturePipeline(object(), object(), note_generator=lambda **_kwargs: "new notes", class_overview_generator=lambda _notes: {"topics": [{"title": "new analysis", "overview": "本节主题概述。"}]}, lecture_analyzer=lambda *_args: {"local_events": []})
                results = []
                def run(stage, checkpoint, reporter):
                    self.assertFalse((stage / "slides/slide.jpg").exists())
                    result = pipeline.process(object(), "course", "lecture", stage, operation="regenerate", resume_transcript=checkpoint)
                    results.append(result)
                    return result
                LectureProcessingService().process(root, self.identity, operation="regenerate", pipeline=run, sync_note=lambda _generation, note_id: {"id": note_id}, find_note=lambda *_args: None, artifact_builder=self.artifacts)
                self.assertTrue(results[0].llm_completed)
                self.assertEqual(results[0].slide_status, status)

    def test_regenerate_without_active_generation_fails_closed(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            with self.assertRaisesRegex(RuntimeError, "active generation"):
                LectureProcessingService().process(root, self.identity, operation="regenerate", pipeline=lambda *_args: self.fail("pipeline must not run"), sync_note=lambda *_args: None, find_note=lambda *_args: None, artifact_builder=self.artifacts)
            self.assertEqual(read_manifest(root, self.identity)["latest_attempt"]["status"], "failed")

    def test_reprocess_is_fresh_even_when_retry_references_existing_attempt(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            old = self.publish(root)
            def run(stage, checkpoint, reporter):
                self.assertNotEqual(stage.name, old.name)
                self.assertFalse(checkpoint)
                self.assertEqual(list(stage.iterdir()), [])
                raise RuntimeError("fresh full process")
            with self.assertRaisesRegex(RuntimeError, "fresh full process"):
                LectureProcessingService().process(root, self.identity, operation="reprocess", retry_run_id=old.name, pipeline=run, sync_note=lambda *_args: None, find_note=lambda *_args: None, artifact_builder=self.artifacts)

    def test_publication_failure_does_not_sync_note(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = self.publish(root)
            synced = []
            def run(stage, checkpoint, reporter):
                (stage / "notes.md").write_text("new notes", encoding="utf-8")
                (stage / "lecture_analysis.json").write_text("new analysis", encoding="utf-8")
            with patch("services.lecture_processing_service.complete_attempt", side_effect=OSError("publication failed")):
                with self.assertRaises(OSError):
                    LectureProcessingService().process(root, self.identity, operation="regenerate", pipeline=run,
                        sync_note=lambda _generation, note_id: synced.append(True) or {"id": note_id}, find_note=lambda *_args: None,
                        artifact_builder=self.artifacts)
            self.assertEqual(synced, [True])
            self.assertEqual(read_manifest(root, self.identity)["active_result"]["run_id"], original.name)

    def test_manifest_failure_rolls_back_unchanged_synced_note(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = self.publish(root)
            previous = {"id": "old-note", "note_state": "active", "content": "old"}
            rolled_back = []

            def rollback(note_id, previous_note, expected_note):
                rolled_back.append((note_id, previous_note, expected_note))
                return True

            def run(stage, _checkpoint, _reporter):
                (stage / "notes.md").write_text("new notes", encoding="utf-8")
                (stage / "lecture_analysis.json").write_text("new analysis", encoding="utf-8")

            with patch("services.lecture_processing_service.complete_attempt", side_effect=OSError("publication failed")):
                with self.assertRaises(OSError):
                    LectureProcessingService().process(
                        root, self.identity, operation="regenerate", pipeline=run,
                        sync_note=lambda _generation, note_id: {"id": note_id, "note_state": "active", "content": "new"},
                        find_note=lambda _note_id: previous, artifact_builder=self.artifacts, rollback_note=rollback,
                    )
            self.assertEqual(read_manifest(root, self.identity)["active_result"]["run_id"], original.name)
            self.assertEqual(rolled_back[0][0], rolled_back[0][2]["id"])
            self.assertEqual(rolled_back[0][1], previous)

    def test_deleted_note_result_is_not_published_as_completed(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = self.publish(root)

            def run(stage, _checkpoint, _reporter):
                (stage / "notes.md").write_text("new notes", encoding="utf-8")
                (stage / "lecture_analysis.json").write_text("new analysis", encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "同步失败"):
                LectureProcessingService().process(
                    root, self.identity, operation="regenerate", pipeline=run,
                    sync_note=lambda _generation, note_id: {"id": note_id, "note_state": "deleted"},
                    find_note=lambda _note_id: {"id": "old-note", "note_state": "deleted"},
                    artifact_builder=self.artifacts,
                )
            manifest = read_manifest(root, self.identity)
            self.assertEqual(manifest["active_result"]["run_id"], original.name)
            self.assertEqual(manifest["latest_attempt"]["status"], "partial")

    def test_publication_rejects_broken_slide_references_without_replacing_active(self):
        for broken in ("missing", "empty", "escape"):
            with self.subTest(broken=broken), tempfile.TemporaryDirectory() as workspace:
                root = Path(workspace)
                original = self.publish(root)
                synced = []

                def run(stage, _checkpoint, _reporter):
                    (stage / "slides").mkdir()
                    for name in ("transcript.txt", "transcript.srt", "timeline.txt", "notes.md", "lecture_analysis.json"):
                        (stage / name).write_text("new " + name, encoding="utf-8")
                    (stage / "transcript.json").write_text(json.dumps(self.identity), encoding="utf-8")
                    filename = "../audio.mp3" if broken == "escape" else "slide.jpg"
                    (stage / "slides/index.json").write_text(json.dumps({"items": [{"filename": filename}]}), encoding="utf-8")
                    if broken == "empty":
                        (stage / "slides/slide.jpg").write_bytes(b"")
                    if broken == "escape":
                        (stage / "audio.mp3").write_bytes(b"audio")

                with self.assertRaises(RuntimeError):
                    LectureProcessingService(KeyedLockRegistry()).process(
                        root, self.identity, operation="reprocess", pipeline=run,
                        sync_note=lambda *_args: synced.append(True), find_note=lambda *_args: None,
                        artifact_builder=self.artifacts,
                    )
                manifest = read_manifest(root, self.identity)
                self.assertEqual(manifest["active_result"]["run_id"], original.name)
                self.assertNotEqual(manifest["latest_attempt"]["status"], "completed")
                self.assertEqual(synced, [])

    def test_initial_publication_rejects_missing_slide_image(self):
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)

            def run(stage, _checkpoint, _reporter):
                (stage / "slides").mkdir()
                for name in ("transcript.txt", "transcript.srt", "timeline.txt", "notes.md", "lecture_analysis.json"):
                    (stage / name).write_text("value", encoding="utf-8")
                (stage / "transcript.json").write_text(json.dumps(self.identity), encoding="utf-8")
                (stage / "slides/index.json").write_text('{"items": [{"filename": "missing.jpg"}]}', encoding="utf-8")

            with self.assertRaises(RuntimeError):
                LectureProcessingService(KeyedLockRegistry()).process(
                    root, self.identity, pipeline=run, sync_note=lambda *_args: self.fail("invalid result synced"),
                    find_note=lambda *_args: None, artifact_builder=self.artifacts,
                )
            self.assertIsNone(read_manifest(root, self.identity)["active_result"])


class LectureProcessingLockTests(unittest.TestCase):
    def test_same_key_only_allows_one_nonblocking_acquire(self):
        registry = KeyedLockRegistry()
        first = registry.try_acquire(("owner", "account", "course", "lecture"))
        second = registry.try_acquire(("owner", "account", "course", "lecture"))

        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertTrue(registry.is_locked(("owner", "account", "course", "lecture")))
        first.release()
        self.assertFalse(registry.is_locked(("owner", "account", "course", "lecture")))

    def test_different_keys_do_not_block_each_other(self):
        registry = KeyedLockRegistry()
        first = registry.try_acquire(("owner", "first", "course", "lecture"))
        second = registry.try_acquire(("owner", "second", "course", "lecture"))
        try:
            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
        finally:
            first.release()
            second.release()

    def test_force_failure_keeps_published_generation_available(self):
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"

            manifest, started = service.process(
                root, identity, operation="process",
                pipeline=lambda stage, _checkpoint, _report_stage: [stage.joinpath(name).write_text(
                    json.dumps(identity) if name == "transcript.json" else "first",
                    encoding="utf-8",
                ) for name in ("transcript.txt", "transcript.srt", "transcript.json", "timeline.txt", "notes.md", "lecture_analysis.json")],
                sync_note=lambda _generation, note_id: {"id": note_id},
                find_note=lambda _note_id: None,
                artifact_builder=lambda _stage: {
                    "transcript_txt": {"path": "transcript.txt", "bytes": 5}, "transcript_srt": {"path": "transcript.srt", "bytes": 5},
                    "transcript_json": {"path": "transcript.json", "bytes": len(json.dumps(identity).encode("utf-8"))}, "timeline": {"path": "timeline.txt", "bytes": 5},
                    "notes": {"path": "notes.md", "bytes": 5}, "analysis": {"path": "lecture_analysis.json", "bytes": 5},
                },
            )
            self.assertTrue(started)
            old_run = manifest["active_result"]["run_id"]

            with self.assertRaisesRegex(RuntimeError, "failed"):
                service.process(
                    root, identity, operation="reprocess",
                    pipeline=lambda _stage, _checkpoint, _report_stage: (_ for _ in ()).throw(RuntimeError("failed")),
                    sync_note=lambda _generation, note_id: {"id": note_id},
                    find_note=lambda _note_id: None,
                    artifact_builder=lambda _stage: {},
                )

            from services.lecture_manifest_service import read_manifest
            current = read_manifest(root, identity)

        self.assertEqual(current["latest_attempt"]["status"], "failed")
        self.assertEqual(current["active_result"]["run_id"], old_run)

    def test_completed_existing_note_reprojects_without_pipeline(self):
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"
            sync_calls = []
            attempt = create_attempt(root, identity)
            complete_attempt(root, attempt, {}, "note-1")
            pipeline_calls = []
            note_calls = []
            manifest, started = service.process(
                root, identity, operation="process",
                pipeline=lambda *_args: pipeline_calls.append(True),
                sync_note=lambda _generation, note_id: note_calls.append(True) or {"id": note_id},
                find_note=lambda note_id: {"id": note_id},
                artifact_builder=lambda _stage: {},
            )

        self.assertFalse(started)
        self.assertEqual(manifest["active_result"]["note_id"], "note-1")
        self.assertEqual(pipeline_calls, [])
        self.assertEqual(note_calls, [True])

    def test_note_sync_partial_reuses_promoted_generation_without_rerunning_pipeline(self):
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"
            attempt = create_attempt(root, identity)
            generation = root / "generations" / attempt["run_id"]
            generation.mkdir(parents=True)
            for name in ("transcript.txt", "transcript.srt", "timeline.txt", "notes.md", "lecture_analysis.json"):
                (generation / name).write_text("value", encoding="utf-8")
            (generation / "transcript.json").write_text(json.dumps(identity), encoding="utf-8")
            names = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json", "timeline": "timeline.txt", "notes": "notes.md", "analysis": "lecture_analysis.json"}
            artifacts = {key: {"path": name, "bytes": (generation / name).stat().st_size} for key, name in names.items()}
            update_attempt(root, identity, attempt, status="partial", stage="note_sync", artifacts=artifacts)
            pipeline_calls = []

            manifest, started = service.process(
                root, identity, operation="process", pipeline=lambda *_args: pipeline_calls.append(True),
                sync_note=lambda _generation, note_id: {"id": note_id}, find_note=lambda _note_id: None,
                artifact_builder=lambda _stage: artifacts,
            )

        self.assertTrue(started)
        self.assertTrue(manifest["active_result"]["note_id"])
        self.assertEqual(pipeline_calls, [])

    def test_completed_missing_note_only_syncs_active_generation(self):
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"
            attempt = create_attempt(root, identity)
            complete_attempt(root, attempt, {}, "note-1")
            pipeline_calls = []
            synced = []
            _manifest, started = service.process(
                root, identity, operation="process",
                pipeline=lambda *_args: pipeline_calls.append(True),
                sync_note=lambda generation, _note_id: synced.append(generation) or {"id": "note-1"},
                find_note=lambda _note_id: None,
                artifact_builder=lambda _stage: {},
            )

        self.assertFalse(started)
        self.assertEqual(pipeline_calls, [])
        self.assertEqual(len(synced), 1)

    def test_manifest_completion_failure_keeps_note_unchanged(self):
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"
            original = create_attempt(root, identity)
            complete_attempt(root, original, {}, "note-1")
            old_generation = root / "generations" / original["run_id"]
            old_generation.mkdir(parents=True)
            synced = []

            def pipeline(stage, _checkpoint, _report_stage):
                for name in ("transcript.txt", "transcript.srt", "timeline.txt", "notes.md", "lecture_analysis.json"):
                    stage.joinpath(name).write_text("value", encoding="utf-8")
                stage.joinpath("transcript.json").write_text(json.dumps(identity), encoding="utf-8")

            def artifacts(stage):
                names = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json", "timeline": "timeline.txt", "notes": "notes.md", "analysis": "lecture_analysis.json"}
                return {key: {"path": name, "bytes": (stage / name).stat().st_size} for key, name in names.items()}

            with patch("services.lecture_processing_service.complete_attempt", side_effect=OSError("manifest write failed")):
                with self.assertRaises(OSError):
                    service.process(
                        root, identity, operation="reprocess", pipeline=pipeline,
                        sync_note=lambda generation, _note_id: synced.append(generation) or {"id": "note-1"},
                        find_note=lambda _note_id: {"id": "note-1"}, artifact_builder=artifacts,
                    )
            manifest = read_manifest(root, identity)

        self.assertEqual(manifest["active_result"]["run_id"], original["run_id"])
        self.assertEqual(len(synced), 1)
        self.assertNotEqual(synced[0], old_generation)

    def test_checkpoint_requires_manifest_registered_verified_artifacts(self):
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        with tempfile.TemporaryDirectory() as workspace:
            stage = Path(workspace)
            stage.joinpath("transcript.txt").write_text("text", encoding="utf-8")
            stage.joinpath("transcript.srt").write_text("srt", encoding="utf-8")
            stage.joinpath("transcript.json").write_text(json.dumps(identity), encoding="utf-8")
            artifacts = {
                key: {"path": filename, "bytes": (stage / filename).stat().st_size}
                for key, filename in {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json"}.items()
            }
            self.assertFalse(LectureProcessingService._verified_transcript_checkpoint(stage, identity, {}))
            self.assertEqual(LectureProcessingService._verified_transcript_checkpoint(stage, identity, artifacts), artifacts)

    def test_partial_llm_failure_preserves_transcript_checkpoint_for_resume(self):
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        service = LectureProcessingService(KeyedLockRegistry())

        class PipelineResult:
            llm_completed = False
            failed_stage = "notes"

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"
            sync_calls = []

            def artifacts(stage):
                names = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json"}
                return {key: {"path": filename, "bytes": (stage / filename).stat().st_size} for key, filename in names.items()}

            def failed_pipeline(stage, checkpoint, _report_stage):
                self.assertFalse(checkpoint)
                stage.joinpath("transcript.txt").write_text("text", encoding="utf-8")
                stage.joinpath("transcript.srt").write_text("srt", encoding="utf-8")
                stage.joinpath("transcript.json").write_text(json.dumps(identity), encoding="utf-8")
                return PipelineResult()

            with self.assertRaises(RuntimeError) as failure:
                service.process(root, identity, operation="process", pipeline=failed_pipeline, sync_note=lambda *_args: sync_calls.append(True), find_note=lambda *_args: None, artifact_builder=artifacts)
            self.assertEqual(failure.exception.task_error["code"], "LLM_PROCESSING_FAILED")
            partial = read_manifest(root, identity)["latest_attempt"]
            self.assertEqual(partial["status"], "partial")
            self.assertTrue({"transcript_txt", "transcript_srt", "transcript_json"}.issubset(partial["artifacts"]))

            checkpoint_seen = []

            def resumed_pipeline(stage, checkpoint, _report_stage):
                checkpoint_seen.append(checkpoint)
                stage.joinpath("timeline.txt").write_text("timeline", encoding="utf-8")
                stage.joinpath("notes.md").write_text("notes", encoding="utf-8")
                stage.joinpath("lecture_analysis.json").write_text("{}", encoding="utf-8")

            def completed_artifacts(stage):
                names = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json", "timeline": "timeline.txt", "notes": "notes.md", "analysis": "lecture_analysis.json"}
                return {key: {"path": filename, "bytes": (stage / filename).stat().st_size} for key, filename in names.items()}

            service.process(root, identity, operation="process", pipeline=resumed_pipeline, sync_note=lambda _generation, note_id: {"id": note_id}, find_note=lambda *_args: None, artifact_builder=completed_artifacts)

        self.assertTrue(checkpoint_seen[0])
        self.assertEqual(sync_calls, [])

    def test_temp_audio_without_verified_transcript_is_failed(self):
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"

            def failed_pipeline(stage, _checkpoint, _report_stage):
                temporary = stage / "temp" / ".audio.partial.mp3"
                temporary.parent.mkdir(parents=True)
                temporary.write_bytes(b"partial audio")
                raise RuntimeError("audio failed")

            with self.assertRaisesRegex(RuntimeError, "audio failed"):
                service.process(root, identity, operation="process", pipeline=failed_pipeline,
                                sync_note=lambda *_args: None, find_note=lambda *_args: None,
                                artifact_builder=lambda _stage: {})
            manifest = read_manifest(root, identity)

        self.assertEqual(manifest["latest_attempt"]["status"], "failed")
        self.assertEqual(manifest["latest_attempt"]["artifacts"], {})

    def test_partial_retry_is_persisted_as_processing_while_lock_is_held(self):
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace) / "lecture"
            attempt = create_attempt(root, identity)
            stage = root / ".staging" / attempt["run_id"]
            stage.mkdir(parents=True)
            for name in ("transcript.txt", "transcript.srt"):
                (stage / name).write_text("text", encoding="utf-8")
            (stage / "transcript.json").write_text(json.dumps(identity), encoding="utf-8")
            checkpoint = {
                key: {"path": filename, "bytes": (stage / filename).stat().st_size}
                for key, filename in {
                    "transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json",
                }.items()
            }
            update_attempt(root, identity, attempt, status="partial", stage="notes", artifacts=checkpoint,
                           error={"code": "LLM_PROCESSING_FAILED"})
            entered, release = threading.Event(), threading.Event()

            class CompleteResult:
                llm_completed = True

            def retry_pipeline(current_stage, resume_checkpoint, report_stage):
                self.assertTrue(resume_checkpoint)
                report_stage("notes")
                entered.set()
                release.wait(timeout=5)
                for name in ("timeline.txt", "notes.md", "lecture_analysis.json"):
                    (current_stage / name).write_text("value", encoding="utf-8")
                return CompleteResult()

            artifacts = lambda current_stage: {
                key: {"path": filename, "bytes": (current_stage / filename).stat().st_size}
                for key, filename in {
                    "transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json",
                    "timeline": "timeline.txt", "notes": "notes.md", "analysis": "lecture_analysis.json",
                }.items()
            }
            worker = threading.Thread(target=lambda: service.process(
                root, identity, operation="process", pipeline=retry_pipeline, sync_note=lambda _generation, note_id: {"id": note_id},
                find_note=lambda *_args: None, artifact_builder=artifacts,
            ))
            worker.start()
            self.assertTrue(entered.wait(timeout=5))
            current = read_manifest(root, identity)
            self.assertEqual(current["latest_attempt"]["status"], "processing")
            self.assertEqual(current["latest_attempt"]["stage"], "notes")
            with self.assertRaises(LectureAlreadyProcessingError):
                service.process(root, identity, operation="process", pipeline=retry_pipeline,
                                sync_note=lambda *_args: None, find_note=lambda *_args: None, artifact_builder=artifacts)
            release.set()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
