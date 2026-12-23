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

    def publish(self, root, *, legacy_notes=False):
        attempt = create_attempt(root, self.identity)
        generation = root / "generations" / attempt["run_id"]
        (generation / "slides").mkdir(parents=True)
        for name in ("transcript.txt", "transcript.srt", "timeline.txt", "notes.md", "lecture_analysis.json"):
            (generation / name).write_text("old " + name, encoding="utf-8")
        transcript = {**self.identity, "utterances": [{"start_time": 0, "end_time": 10000, "transcript": "old"}],
                      **({"notes_status": "success"} if legacy_notes else {})}
        (generation / "transcript.json").write_text(json.dumps(transcript), encoding="utf-8")
        if not legacy_notes:
            (generation / "notes_status.json").write_text(json.dumps({"notes_status": "success"}), encoding="utf-8")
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

    def test_regenerate_from_legacy_completed_transcript_generates_new_notes(self):
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = self.publish(root, legacy_notes=True)
            calls = []
            pipeline = LecturePipeline(
                object(), object(),
                note_generator=lambda **values: calls.append(values) or "fresh notes",
                class_overview_generator=lambda _notes: {"topics": [{"title": "fresh analysis", "overview": "本节主题概述。"}]},
                lecture_analyzer=lambda *_args: {"local_events": []},
            )

            def run(stage, checkpoint, reporter):
                self.assertFalse((stage / "notes_status.json").exists())
                self.assertNotIn("notes_status", json.loads((stage / "transcript.json").read_text(encoding="utf-8")))
                return pipeline.process(object(), "course", "lecture", stage, operation="regenerate", resume_transcript=checkpoint, stage_reporter=reporter)

            manifest, started = service.process(
                root, self.identity, operation="regenerate", pipeline=run,
                sync_note=lambda _generation, note_id: {"id": note_id}, find_note=lambda *_args: None,
                artifact_builder=self.artifacts,
            )
            self.assertTrue(started)
            self.assertEqual(len(calls), 1)
            self.assertNotEqual(manifest["active_result"]["run_id"], original.name)
            published = root / "generations" / manifest["active_result"]["run_id"]
            self.assertEqual((published / "notes.md").read_text(encoding="utf-8").strip(), "fresh notes")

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
                (stage / "notes_status.json").write_text(json.dumps({"notes_status": "success"}), encoding="utf-8")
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

    def test_reprocess_retry_reuses_same_run_recovery_but_active_reprocess_starts_fresh(self):
        from services.lecture_recovery_service import read_recovery, write_recovery

        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = self.publish(root)

            def fail(stage, checkpoint, reporter):
                write_recovery(stage, {
                    "schema_version": 1, "identity": self.identity, "run_id": stage.name,
                    "audio": {"path": "temp/audio.mp3", "bytes": 1, "duration_seconds": 1.0},
                    "remote_task": {"task_id": "task"}, "submission": "submitted",
                })
                raise RuntimeError("ASR failed")

            arguments = dict(sync_note=lambda _generation, note_id: {"id": note_id},
                             find_note=lambda *_args: None, artifact_builder=self.artifacts)
            with self.assertRaisesRegex(RuntimeError, "ASR failed"):
                service.process(root, self.identity, operation="reprocess", pipeline=fail, **arguments)
            failed = read_manifest(root, self.identity)
            attempt = failed["latest_attempt"]
            self.assertEqual(failed["active_result"]["run_id"], original.name)
            self.assertEqual(attempt["status"], "failed")
            self.assertEqual(attempt["recovery"]["remote_task"]["task_id"], "task")

            retry_seen = {}

            def retry(stage, checkpoint, reporter):
                retry_seen["stage"] = stage.name
                retry_seen["recovery"] = read_recovery(stage, self.identity)
                raise RuntimeError("still failed")

            with self.assertRaisesRegex(RuntimeError, "still failed"):
                service.process(root, self.identity, operation="reprocess", retry_run_id=attempt["run_id"],
                                pipeline=retry, **arguments)
            self.assertEqual(retry_seen["stage"], attempt["run_id"])
            self.assertEqual(retry_seen["recovery"]["remote_task"]["task_id"], "task")
            self.assertEqual(read_manifest(root, self.identity)["active_result"]["run_id"], original.name)

            fresh_seen = {}

            def fresh(stage, checkpoint, reporter):
                fresh_seen["stage"] = stage.name
                fresh_seen["files"] = list(stage.iterdir())
                raise RuntimeError("fresh failed")

            with self.assertRaisesRegex(RuntimeError, "fresh failed"):
                service.process(root, self.identity, operation="reprocess", pipeline=fresh, **arguments)
            self.assertNotEqual(fresh_seen["stage"], attempt["run_id"])
            self.assertEqual(fresh_seen["files"], [])
            self.assertEqual(read_manifest(root, self.identity)["active_result"]["run_id"], original.name)

    def test_stale_artifact_cleanup_failure_keeps_published_result(self):
        service = LectureProcessingService(KeyedLockRegistry())
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = self.publish(root)
            before = read_manifest(root, self.identity)
            asr_calls = []

            class Transcriber:
                def transcribe_replay(self, *_args, **_kwargs):
                    asr_calls.append(True)
                    raise AssertionError("ASR must not run when stale artifacts cannot be removed")

            pipeline = LecturePipeline(
                Transcriber(), object(),
                note_generator=lambda **_kwargs: "new notes",
                class_overview_generator=lambda _notes: {"topics": [{"title": "new", "overview": "new analysis"}]},
                lecture_analyzer=lambda *_args: {"local_events": []},
            )

            def run(stage, checkpoint, reporter):
                (stage / "timeline.txt").write_text("stale timeline", encoding="utf-8")
                (stage / "notes.md").write_text("stale notes", encoding="utf-8")
                return pipeline.process(
                    object(), "course", "lecture", stage, metadata=self.identity,
                    resume_transcript=checkpoint, stage_reporter=reporter,
                    replay_provider=lambda: self.fail("replay must not be fetched"),
                )

            original_unlink = Path.unlink

            def deny_notes(path, *args, **kwargs):
                if path.name == "notes.md":
                    raise PermissionError("locked by another process")
                return original_unlink(path, *args, **kwargs)

            with patch.object(Path, "unlink", deny_notes):
                with self.assertRaises(PermissionError):
                    service.process(
                        root, self.identity, operation="reprocess", pipeline=run,
                        sync_note=lambda _generation, note_id: {"id": note_id}, find_note=lambda *_args: None,
                        artifact_builder=self.artifacts,
                    )
            current = read_manifest(root, self.identity)
            self.assertEqual(asr_calls, [])
            self.assertEqual(current["active_result"], before["active_result"])
            self.assertEqual(current["latest_attempt"]["status"], "failed")
            self.assertEqual([path.name for path in (root / "generations").iterdir()], [original.name])
            staged = root / ".staging" / current["latest_attempt"]["run_id"] / "notes.md"
            self.assertEqual(staged.read_text(encoding="utf-8"), "stale notes")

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
            for name in ("transcript.txt", "transcript.srt", "timeline.txt", "notes.md"):
                (generation / name).write_text("value", encoding="utf-8")
            (generation / "transcript.json").write_text(json.dumps(identity), encoding="utf-8")
            (generation / "notes_status.json").write_text(json.dumps({"notes_status": "success"}), encoding="utf-8")
            (generation / "lecture_analysis.json").write_text(json.dumps({
                "status": "success", "notifications": [],
                "class_analysis": {"groups": [{"category": "other", "points": ["value"]}]},
            }), encoding="utf-8")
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

    @staticmethod
    def _note_sync_artifacts(stage):
        names = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json",
                 "timeline": "timeline.txt", "notes": "notes.md", "analysis": "lecture_analysis.json",
                 "slides_index": "slides/index.json"}
        return {key: {"path": name, "bytes": (stage / name).stat().st_size}
                for key, name in names.items() if (stage / name).is_file()}

    @classmethod
    def _promoted_note_sync_attempt(cls, root, identity, transcript_text="课堂内容\n"):
        import hashlib
        from services.lecture_recovery_service import write_recovery

        attempt = create_attempt(root, identity, operation="reprocess")
        generation = root / "generations" / attempt["run_id"]
        generation.mkdir(parents=True)
        for name, text in (("transcript.txt", transcript_text),
                           ("transcript.srt", "1\n00:00:00,000 --> 00:00:10,000\n课堂内容\n"),
                           ("timeline.txt", "00:00:00-00:00:10：课堂内容"),
                           ("notes.md", "# 新笔记\n课堂内容")):
            (generation / name).write_text(text, encoding="utf-8")
        (generation / "transcript.json").write_text(json.dumps({
            **identity, "utterances": [{"start_time": 0, "end_time": 10000, "transcript": "课堂内容"}],
        }), encoding="utf-8")
        (generation / "notes_status.json").write_text(json.dumps({"notes_status": "success"}), encoding="utf-8")
        (generation / "lecture_analysis.json").write_text(json.dumps({
            "status": "success", "notifications": [],
            "class_analysis": {"groups": [{"category": "other", "points": ["课堂内容"]}]},
        }), encoding="utf-8")
        artifacts = cls._note_sync_artifacts(generation)
        transcript = {
            key: {"path": name, "bytes": (generation / name).stat().st_size,
                  "sha256": hashlib.sha256((generation / name).read_bytes()).hexdigest()}
            for key, name in (("transcript_txt", "transcript.txt"), ("transcript_srt", "transcript.srt"),
                              ("transcript_json", "transcript.json"))
        }
        recovery = {
            "schema_version": 1, "identity": identity, "run_id": attempt["run_id"], "transcript": transcript,
        }
        write_recovery(generation, recovery)
        update_attempt(root, identity, attempt, status="partial", stage="note_sync", artifacts=artifacts,
                       recovery=recovery)
        return attempt, generation, artifacts

    def test_note_sync_partial_rejects_damaged_promoted_generation_without_rerunning_pipeline(self):
        from services.processing_diagnostics import ProcessingFailure

        service = LectureProcessingService(KeyedLockRegistry())
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = create_attempt(root, identity)
            complete_attempt(root, original, {}, "old-note")
            before = read_manifest(root, identity)
            for case in ("equal_size", "truncated", "invalid_recovery", "missing_recovery",
                         "analysis_json", "analysis_utf8", "analysis_non_object",
                         "analysis_contract", "analysis_status_type", "blank_notes", "notes_utf8"):
                with self.subTest(case=case):
                    attempt, generation, _artifacts = self._promoted_note_sync_attempt(root, identity)

                    def replace_same_size(name, data):
                        path = generation / name
                        self.assertEqual(len(data), len(path.read_bytes()))
                        path.write_bytes(data)

                    if case == "equal_size":
                        (generation / "transcript.txt").write_text("XXXXXXXXXXXX\n", encoding="utf-8")
                    elif case == "truncated":
                        (generation / "transcript.txt").write_text("课堂", encoding="utf-8")
                    elif case == "invalid_recovery":
                        (generation / "recovery.json").write_text("{", encoding="utf-8")
                    elif case == "missing_recovery":
                        # The manifest keeps the run's verified digest after a
                        # note_sync failure, so a lost private record still fails.
                        (generation / "recovery.json").unlink()
                        (generation / "transcript.txt").write_text("XXXXXXXXXXXX\n", encoding="utf-8")
                    elif case == "analysis_json":
                        data = (generation / "lecture_analysis.json").read_bytes()
                        replace_same_size("lecture_analysis.json", b"X" + data[1:])
                    elif case == "analysis_utf8":
                        data = (generation / "lecture_analysis.json").read_bytes()
                        replace_same_size("lecture_analysis.json", b"\xff" + data[1:])
                    elif case == "analysis_non_object":
                        size = (generation / "lecture_analysis.json").stat().st_size
                        replace_same_size("lecture_analysis.json", b"[]" + b" " * (size - 2))
                    elif case == "analysis_contract":
                        size = (generation / "lecture_analysis.json").stat().st_size
                        payload = b'{"status": "success"}'
                        replace_same_size("lecture_analysis.json", payload + b" " * (size - len(payload)))
                    elif case == "analysis_status_type":
                        path = generation / "lecture_analysis.json"
                        payload = json.loads(path.read_text(encoding="utf-8"))
                        payload["status"] = []
                        data = json.dumps(payload).encode("utf-8")
                        size = path.stat().st_size
                        self.assertLessEqual(len(data), size)
                        replace_same_size("lecture_analysis.json", data + b" " * (size - len(data)))
                    elif case == "blank_notes":
                        size = (generation / "notes.md").stat().st_size
                        replace_same_size("notes.md", b" " * size)
                    else:
                        size = (generation / "notes.md").stat().st_size
                        replace_same_size("notes.md", b"\xff" * size)
                    pipeline_calls, synced = [], []

                    with self.assertRaises(ProcessingFailure) as caught:
                        service.process(
                            root, identity, operation="reprocess", retry_run_id=attempt["run_id"],
                            pipeline=lambda *_args: pipeline_calls.append(True),
                            sync_note=lambda _generation, note_id: synced.append(note_id) or {"id": note_id},
                            find_note=lambda *_args: None, artifact_builder=self._note_sync_artifacts,
                        )

                    self.assertEqual(caught.exception.task_error["code"], "GENERATION_ARTIFACTS_DAMAGED")
                    self.assertEqual(caught.exception.task_error["stage"], "note_sync")
                    self.assertEqual((pipeline_calls, synced), ([], []))
                    current = read_manifest(root, identity)
                    self.assertEqual(current["active_result"], before["active_result"])
                    self.assertEqual(current["active_result"]["run_id"], original["run_id"])
                    self.assertEqual((current["latest_attempt"]["status"], current["latest_attempt"]["stage"]),
                                     ("partial", "note_sync"))
                    self.assertEqual(current["latest_attempt"]["error"]["code"], "GENERATION_ARTIFACTS_DAMAGED")
                    self.assertTrue(generation.is_dir())
                    self.assertFalse((root / ".staging" / attempt["run_id"]).exists())

    def test_note_sync_partial_rejects_occupied_generation_path_without_rerunning_pipeline(self):
        from services.processing_diagnostics import ProcessingFailure

        service = LectureProcessingService(KeyedLockRegistry())
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = create_attempt(root, identity)
            complete_attempt(root, original, {}, "old-note")
            before = read_manifest(root, identity)
            attempt = create_attempt(root, identity, operation="reprocess")
            generation = root / "generations" / attempt["run_id"]
            generation.parent.mkdir(parents=True, exist_ok=True)
            generation.write_text("occupied", encoding="utf-8")
            update_attempt(root, identity, attempt, status="partial", stage="note_sync", artifacts={})
            pipeline_calls, synced = [], []

            with self.assertRaises(ProcessingFailure) as caught:
                service.process(
                    root, identity, operation="reprocess", retry_run_id=attempt["run_id"],
                    pipeline=lambda *_args: pipeline_calls.append(True),
                    sync_note=lambda _generation, note_id: synced.append(note_id) or {"id": note_id},
                    find_note=lambda *_args: None, artifact_builder=self._note_sync_artifacts,
                )

            self.assertEqual(caught.exception.task_error["code"], "GENERATION_ARTIFACTS_DAMAGED")
            self.assertEqual((pipeline_calls, synced), ([], []))
            current = read_manifest(root, identity)
            self.assertEqual(current["active_result"], before["active_result"])
            self.assertEqual(current["latest_attempt"]["error"]["code"], "GENERATION_ARTIFACTS_DAMAGED")
            self.assertEqual(generation.read_text(encoding="utf-8"), "occupied")
            self.assertFalse((root / ".staging" / attempt["run_id"]).exists())

    def test_note_sync_failure_keeps_transcript_digest_after_promoted_damage(self):
        import hashlib
        from services.lecture_recovery_service import write_recovery
        from services.processing_diagnostics import ProcessingFailure

        service = LectureProcessingService(KeyedLockRegistry())
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        for mode in ("transcript_bytes", "transcript_metadata", "private_recovery"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as workspace:
                root = Path(workspace)
                original = create_attempt(root, identity)
                complete_attempt(root, original, {}, "old-note")
                before = read_manifest(root, identity)
                recorded, corrupted = [], []

                def pipeline(stage, _checkpoint, report_stage):
                    for name, text in (("transcript.txt", "课堂内容\n"),
                                       ("transcript.srt", "1\n00:00:00,000 --> 00:00:10,000\n课堂内容\n"),
                                       ("timeline.txt", "00:00:00-00:00:10：课堂内容"),
                                       ("notes.md", "# 新笔记\n课堂内容")):
                        (stage / name).write_text(text, encoding="utf-8")
                    (stage / "transcript.json").write_text(json.dumps({
                        **identity, "utterances": [{"start_time": 0, "end_time": 10000, "transcript": "课堂内容"}],
                    }), encoding="utf-8")
                    (stage / "notes_status.json").write_text(json.dumps({"notes_status": "success"}), encoding="utf-8")
                    (stage / "lecture_analysis.json").write_text(json.dumps({
                        "status": "success", "notifications": [],
                        "class_analysis": {"groups": [{"category": "other", "points": ["课堂内容"]}]},
                    }), encoding="utf-8")
                    artifacts = self._note_sync_artifacts(stage)
                    recorded.append(artifacts)
                    recovery = {
                        "schema_version": 1, "identity": identity, "run_id": report_stage.run_id,
                        "transcript": {
                            key: {"path": artifacts[key]["path"], "bytes": artifacts[key]["bytes"],
                                  "sha256": hashlib.sha256((stage / artifacts[key]["path"]).read_bytes()).hexdigest()}
                            for key in ("transcript_txt", "transcript_srt", "transcript_json")
                        },
                    }
                    write_recovery(stage, recovery)
                    report_stage.record_recovery(recovery)

                def failing_sync(generation, _note_id):
                    # The promoted generation is already damaged when the note
                    # sync failure is recorded.
                    if mode == "transcript_metadata":
                        corrupted.append(b"{")
                        (generation / "transcript.json").write_bytes(corrupted[0])
                    else:
                        data = (generation / "transcript.txt").read_bytes()
                        corrupted.append(b"X" * (len(data) - 1) + b"\n")
                        (generation / "transcript.txt").write_bytes(corrupted[0])
                        if mode == "private_recovery":
                            (generation / "recovery.json").write_bytes(b"{")
                    raise RuntimeError("note store unavailable")

                with self.assertRaises(RuntimeError) as caught:
                    service.process(root, identity, operation="reprocess", pipeline=pipeline,
                                    sync_note=failing_sync, find_note=lambda *_args: None,
                                    artifact_builder=self._note_sync_artifacts)

                self.assertEqual(caught.exception.task_error["code"], "NOTE_SAVE_FAILED")
                attempt = read_manifest(root, identity)["latest_attempt"]
                generation = root / "generations" / attempt["run_id"]
                self.assertEqual((attempt["status"], attempt["stage"]), ("partial", "note_sync"))
                self.assertEqual(attempt["artifacts"], recorded[0])
                self.assertIn("transcript", attempt["recovery"])
                (generation / "recovery.json").unlink()

                calls = []
                with self.assertRaises(ProcessingFailure) as retried:
                    service.process(root, identity, operation="reprocess", retry_run_id=attempt["run_id"],
                                    pipeline=lambda *_args: calls.append("pipeline"),
                                    sync_note=lambda *_args: calls.append("sync"),
                                    find_note=lambda *_args: None, artifact_builder=self._note_sync_artifacts)

                self.assertEqual(retried.exception.task_error["code"], "GENERATION_ARTIFACTS_DAMAGED")
                self.assertEqual(calls, [])
                current = read_manifest(root, identity)
                self.assertEqual(current["active_result"], before["active_result"])
                damaged = generation / ("transcript.json" if mode == "transcript_metadata" else "transcript.txt")
                self.assertEqual(damaged.read_bytes(), corrupted[0])
                self.assertFalse((generation / "recovery.json").exists())
                self.assertFalse((root / ".staging" / attempt["run_id"]).exists())

    def test_note_sync_partial_publishes_promoted_generation_verified_by_transcript_summary(self):
        service = LectureProcessingService(KeyedLockRegistry())
        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            original = create_attempt(root, identity)
            complete_attempt(root, original, {}, "old-note")
            attempt, _generation, _artifacts = self._promoted_note_sync_attempt(root, identity)
            pipeline_calls, synced = [], []

            manifest, started = service.process(
                root, identity, operation="reprocess", retry_run_id=attempt["run_id"],
                pipeline=lambda *_args: pipeline_calls.append(True),
                sync_note=lambda _generation, note_id: synced.append(note_id) or {"id": note_id},
                find_note=lambda *_args: None, artifact_builder=self._note_sync_artifacts,
            )

        self.assertTrue(started)
        self.assertEqual(pipeline_calls, [])
        self.assertEqual(len(synced), 1)
        self.assertEqual(manifest["active_result"]["run_id"], attempt["run_id"])
        self.assertNotEqual(manifest["active_result"]["run_id"], original["run_id"])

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
            stage.joinpath("transcript.json").write_text(json.dumps({
                **identity, "utterances": [{"start_time": 0, "end_time": 1000, "transcript": "内容"}],
            }), encoding="utf-8")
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
                stage.joinpath("transcript.json").write_text(json.dumps({
                    **identity, "utterances": [{"start_time": 0, "end_time": 1000, "transcript": "内容"}],
                }), encoding="utf-8")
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
            (stage / "transcript.json").write_text(json.dumps({
                **identity, "utterances": [{"start_time": 0, "end_time": 1000, "transcript": "内容"}],
            }), encoding="utf-8")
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
