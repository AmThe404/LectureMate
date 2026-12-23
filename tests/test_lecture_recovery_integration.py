"""End-to-end recovery checks for the canonical Look lecture pipeline."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from services.bcut_asr_service import BcutASRClient, BcutASRError, BcutTranscriptionService
from services.lecture_manifest_service import read_manifest
from services.lecture_pipeline import LecturePipeline
from services.lecture_processing_service import KeyedLockRegistry, LectureProcessingService


class FakeResponse:
    def __init__(self, payload=None, *, headers=None):
        self.payload = payload or {}
        self.headers = headers or {}

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FailingPollSession:
    def __init__(self):
        self.headers = {}
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("post", url, kwargs))
        if url.endswith("/resource/create"):
            return FakeResponse({"data": {"in_boss_key": "key", "resource_id": "resource", "upload_id": "upload",
                                          "upload_urls": ["https://upload.example/1"], "per_size": 10}})
        if url.endswith("/resource/create/complete"):
            return FakeResponse({"data": {"download_url": "https://download.example/audio"}})
        return FakeResponse({"data": {"task_id": "task"}})

    def put(self, url, **kwargs):
        self.calls.append(("put", url, kwargs))
        return FakeResponse(headers={"Etag": "etag-1"})

    def get(self, url, **kwargs):
        self.calls.append(("get", url, kwargs))
        raise requests.ConnectionError("temporary network failure")


class ResumePollSession:
    def __init__(self):
        self.headers = {}
        self.calls = []

    def post(self, url, **kwargs):
        raise AssertionError("restart must not upload or create another task")

    def put(self, url, **kwargs):
        raise AssertionError("restart must not upload another part")

    def get(self, url, **kwargs):
        self.calls.append(("get", url, kwargs))
        return FakeResponse({"data": {"state": 4, "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}'}})


class SuccessSession(FailingPollSession):
    def get(self, url, **kwargs):
        self.calls.append(("get", url, kwargs))
        return FakeResponse({"data": {"state": 4, "result": '{"utterances": [{"start_time": 0, "end_time": 1250, "transcript": "课堂内容"}]}'}})


class CreateTaskTimeoutSession(FailingPollSession):
    def __init__(self):
        super().__init__()
        self.task_posts = 0

    def post(self, url, **kwargs):
        if url.endswith("/task"):
            self.calls.append(("post", url, kwargs))
            self.task_posts += 1
            raise requests.Timeout("temporary network failure")
        return super().post(url, **kwargs)


class Audio:
    def __init__(self):
        self.extractions = 0

    def process_replay_mp3(self, _resource, output):
        self.extractions += 1
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_bytes(b"mp3")

    def inspect_mp3(self, _path):
        return {"format": "mp3"}

    def probe_media_duration(self, _path):
        return 2.0


class NoSlides:
    def download(self, *_args):
        return None


class Look:
    def __init__(self, fail=False):
        self.fail = fail

    def get_replay_resource(self, *_args):
        if self.fail:
            raise AssertionError("restart with a saved remote task must not fetch replay again")
        return object()


class RecoveryIntegrationTests(unittest.TestCase):
    identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
    names = {"transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt",
             "transcript_json": "transcript.json", "timeline": "timeline.txt", "notes": "notes.md",
             "analysis": "lecture_analysis.json"}

    def _artifacts(self, stage):
        return {key: {"path": name, "bytes": (stage / name).stat().st_size}
                for key, name in self.names.items() if (stage / name).is_file()}

    def _pipeline(self, audio, session, note_generator=None):
        return LecturePipeline(
            BcutTranscriptionService(
                audio_service=audio,
                asr_client=BcutASRClient(session=session, poll_interval_seconds=0, poll_limit=1, retry_backoff_seconds=0),
                retries=1, audio_backoff_seconds=0,
            ),
            NoSlides(),
            note_generator=note_generator or (lambda **_kwargs: "# 课堂笔记\n内容"),
            class_overview_generator=lambda _notes: {"topics": [{"title": "内容", "overview": "课堂概览。"}]},
            lecture_analyzer=lambda *_args: {"local_events": []},
            analysis_debug=False, slide_wait_seconds=0.1,
        )

    def test_restart_after_saved_task_id_resumes_same_run_without_reupload(self):
        notes = {}

        def find_note(note_id):
            if note_id:
                return notes.get(note_id)
            return next(iter(notes.values()), None)

        def sync_note(_generation, note_id):
            notes[note_id] = {"id": note_id, "note_state": "active"}
            return notes[note_id]

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            audio, first_session = Audio(), FailingPollSession()
            pipeline = self._pipeline(audio, first_session)

            def run(stage, checkpoint, report_stage):
                return pipeline.process(
                    Look(), "course", "lecture", stage, metadata=self.identity, resume_transcript=checkpoint,
                    stage_reporter=report_stage,
                    replay_provider=lambda: Look().get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )

            arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
            with self.assertRaises(BcutASRError):
                LectureProcessingService(KeyedLockRegistry()).process(
                    root, self.identity, operation="process", pipeline=run, **arguments,
                )
            failed = read_manifest(root, self.identity)
            attempt = failed["latest_attempt"]
            self.assertEqual(attempt["status"], "failed")
            self.assertEqual(attempt["recovery"]["remote_task"]["task_id"], "task")
            self.assertTrue(attempt["recovery"]["audio"])
            self.assertEqual(audio.extractions, 1)
            self.assertEqual(notes, {})

            restarted_audio, restarted_session = Audio(), ResumePollSession()
            restarted_audio.process_replay_mp3 = lambda *_args: (_ for _ in ()).throw(AssertionError("FFmpeg must not rerun"))
            restarted_pipeline = self._pipeline(restarted_audio, restarted_session)

            def retry_run(stage, checkpoint, report_stage):
                return restarted_pipeline.process(
                    Look(fail=True), "course", "lecture", stage, metadata=self.identity, resume_transcript=checkpoint,
                    stage_reporter=report_stage, replay_provider=lambda: Look(fail=True).get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )

            completed, started = LectureProcessingService(KeyedLockRegistry()).process(
                root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                pipeline=retry_run, **arguments,
            )
            self.assertTrue(started)
            self.assertEqual(completed["latest_attempt"]["status"], "completed")
            self.assertEqual(completed["active_result"]["run_id"], attempt["run_id"])
            self.assertEqual(completed["active_result"]["note_id"], next(iter(notes)))
            self.assertEqual(len(notes), 1)
            self.assertEqual(restarted_audio.extractions, 0)
            self.assertEqual(restarted_session.calls[0][2]["params"]["task_id"], "task")
            self.assertFalse((root / ".staging" / attempt["run_id"] / "temp" / "audio.mp3").exists())

    def test_restart_after_transcript_checkpoint_before_manifest_reuses_transcript(self):
        from services.lecture_recovery_service import read_recovery

        notes = {}

        def find_note(note_id):
            if note_id:
                return notes.get(note_id)
            return next(iter(notes.values()), None)

        def sync_note(_generation, note_id):
            notes[note_id] = {"id": note_id, "note_state": "active"}
            return notes[note_id]

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            audio, session = Audio(), SuccessSession()
            pipeline = self._pipeline(audio, session)
            crashed_pipeline = LecturePipeline(
                pipeline.transcription_service,
                NoSlides(),
                note_generator=lambda **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt("crash after transcript")),
                class_overview_generator=pipeline.class_overview_generator,
                lecture_analyzer=pipeline.lecture_analyzer,
                analysis_debug=False, slide_wait_seconds=0.1,
            )

            def crash_run(stage, checkpoint, report_stage):
                return crashed_pipeline.process(
                    Look(), "course", "lecture", stage, metadata=self.identity, resume_transcript=checkpoint,
                    stage_reporter=report_stage,
                    replay_provider=lambda: Look().get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )

            arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
            with self.assertRaises(KeyboardInterrupt):
                LectureProcessingService(KeyedLockRegistry()).process(
                    root, self.identity, operation="process", pipeline=crash_run, **arguments,
                )
            crashed = read_manifest(root, self.identity)
            attempt = crashed["latest_attempt"]
            stage = root / ".staging" / attempt["run_id"]
            self.assertEqual(attempt["status"], "processing")
            self.assertEqual(attempt["artifacts"], {})
            recovery = read_recovery(stage, self.identity)
            self.assertTrue(recovery["transcript"])
            self.assertIsNone(recovery["audio"])
            self.assertIsNone(recovery["remote_task"])
            self.assertTrue((stage / "transcript.txt").is_file())
            self.assertFalse((stage / "temp" / "audio.mp3").exists())
            self.assertEqual(audio.extractions, 1)

            restarted_audio, restarted_session = Audio(), ResumePollSession()
            restarted_audio.process_replay_mp3 = lambda *_args: (_ for _ in ()).throw(AssertionError("FFmpeg must not rerun"))
            restarted_pipeline = self._pipeline(restarted_audio, restarted_session)

            def retry_run(stage_dir, checkpoint, report_stage):
                return restarted_pipeline.process(
                    Look(fail=True), "course", "lecture", stage_dir, metadata=self.identity, resume_transcript=checkpoint,
                    stage_reporter=report_stage, replay_provider=lambda: Look(fail=True).get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )

            completed, started = LectureProcessingService(KeyedLockRegistry()).process(
                root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                pipeline=retry_run, **arguments,
            )
            self.assertTrue(started)
            self.assertEqual(completed["latest_attempt"]["status"], "completed")
            self.assertEqual(completed["active_result"]["run_id"], attempt["run_id"])
            self.assertEqual(restarted_audio.extractions, 0)
            self.assertEqual(restarted_session.calls, [])
            self.assertEqual(len(notes), 1)

    def test_restart_after_notes_status_before_manifest_reuses_transcript(self):
        from services.lecture_recovery_service import read_recovery

        notes = {}

        def find_note(note_id):
            if note_id:
                return notes.get(note_id)
            return next(iter(notes.values()), None)

        def sync_note(_generation, note_id):
            notes[note_id] = {"id": note_id, "note_state": "active"}
            return notes[note_id]

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            audio, session = Audio(), SuccessSession()
            pipeline = self._pipeline(audio, session)
            original_write_status = LecturePipeline._write_notes_status

            def crash_after_notes_status(output, status, error=""):
                original_write_status(output, status, error)
                raise KeyboardInterrupt("crash after notes status")

            def crash_run(stage, checkpoint, report_stage):
                with patch.object(LecturePipeline, "_write_notes_status", side_effect=crash_after_notes_status):
                    return pipeline.process(
                        Look(), "course", "lecture", stage, metadata=self.identity, resume_transcript=checkpoint,
                        stage_reporter=report_stage,
                        replay_provider=lambda: Look().get_replay_resource("course", "lecture"),
                        recovery_callback=getattr(report_stage, "record_recovery", None),
                    )

            arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
            with self.assertRaises(KeyboardInterrupt):
                LectureProcessingService(KeyedLockRegistry()).process(
                    root, self.identity, operation="process", pipeline=crash_run, **arguments,
                )
            crashed = read_manifest(root, self.identity)
            attempt = crashed["latest_attempt"]
            stage = root / ".staging" / attempt["run_id"]
            self.assertEqual(attempt["status"], "processing")
            self.assertEqual(attempt["artifacts"], {})
            recovery = read_recovery(stage, self.identity)
            self.assertEqual(recovery["transcript"]["transcript_json"]["bytes"],
                             (stage / "transcript.json").stat().st_size)
            self.assertEqual(json.loads((stage / "notes_status.json").read_text(encoding="utf-8"))["notes_status"], "success")
            self.assertTrue((stage / "notes.md").is_file())
            self.assertFalse((stage / "temp" / "audio.mp3").exists())
            self.assertEqual(audio.extractions, 1)

            restarted_audio, restarted_session = Audio(), ResumePollSession()
            restarted_audio.process_replay_mp3 = lambda *_args: (_ for _ in ()).throw(AssertionError("FFmpeg must not rerun"))
            restarted_pipeline = self._pipeline(restarted_audio, restarted_session)
            restarted_pipeline.note_generator = lambda **_kwargs: (_ for _ in ()).throw(
                AssertionError("completed notes must be reused")
            )

            def retry_run(stage_dir, checkpoint, report_stage):
                return restarted_pipeline.process(
                    Look(fail=True), "course", "lecture", stage_dir, metadata=self.identity, resume_transcript=checkpoint,
                    stage_reporter=report_stage, replay_provider=lambda: Look(fail=True).get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )

            completed, started = LectureProcessingService(KeyedLockRegistry()).process(
                root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                pipeline=retry_run, **arguments,
            )
            self.assertTrue(started)
            self.assertEqual(completed["latest_attempt"]["status"], "completed")
            self.assertEqual(completed["active_result"]["run_id"], attempt["run_id"])
            self.assertEqual(restarted_audio.extractions, 0)
            self.assertEqual(restarted_session.calls, [])
            self.assertEqual(len(notes), 1)


    def test_ordinary_process_after_unknown_submission_reuses_failed_run_without_new_task(self):
        notes = {}

        def find_note(note_id):
            if note_id:
                return notes.get(note_id)
            return next(iter(notes.values()), None)

        def sync_note(_generation, note_id):
            notes[note_id] = {"id": note_id, "note_state": "active"}
            return notes[note_id]

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            audio, session = Audio(), CreateTaskTimeoutSession()
            pipeline = self._pipeline(audio, session)

            def run(stage, checkpoint, report_stage):
                return pipeline.process(
                    Look(), "course", "lecture", stage, metadata=self.identity, resume_transcript=checkpoint,
                    stage_reporter=report_stage,
                    replay_provider=lambda: Look().get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )

            arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
            with self.assertRaises(BcutASRError) as first:
                LectureProcessingService(KeyedLockRegistry()).process(
                    root, self.identity, operation="process", pipeline=run, **arguments,
                )
            self.assertEqual(first.exception.code, "ASR_TASK_SUBMISSION_UNKNOWN")
            attempt = read_manifest(root, self.identity)["latest_attempt"]
            self.assertEqual(attempt["status"], "failed")
            self.assertEqual(attempt["recovery"]["submission"], "unknown")
            self.assertEqual(session.task_posts, 1)
            self.assertEqual(audio.extractions, 1)

            restarted_session = ResumePollSession()
            restarted_pipeline = self._pipeline(Audio(), restarted_session)

            def ordinary_run(stage_dir, checkpoint, report_stage):
                return restarted_pipeline.process(
                    Look(fail=True), "course", "lecture", stage_dir, metadata=self.identity, resume_transcript=checkpoint,
                    stage_reporter=report_stage,
                    replay_provider=lambda: Look(fail=True).get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )

            with self.assertRaises(BcutASRError) as second:
                LectureProcessingService(KeyedLockRegistry()).process(
                    root, self.identity, operation="process", pipeline=ordinary_run, **arguments,
                )
            self.assertEqual(second.exception.code, "ASR_TASK_SUBMISSION_UNKNOWN")
            current = read_manifest(root, self.identity)
            self.assertEqual(current["latest_attempt"]["run_id"], attempt["run_id"])
            self.assertEqual(current["latest_attempt"]["recovery"]["submission"], "unknown")
            self.assertEqual(restarted_session.calls, [])
            self.assertEqual(session.task_posts, 1)


    def test_retry_with_missing_or_damaged_recovery_uses_manifest_summary_without_new_task(self):
        notes = {}

        def find_note(note_id):
            if note_id:
                return notes.get(note_id)
            return next(iter(notes.values()), None)

        def sync_note(_generation, note_id):
            notes[note_id] = {"id": note_id, "note_state": "active"}
            return notes[note_id]

        for damage in ("missing", "corrupt"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as workspace:
                root = Path(workspace)
                audio, session = Audio(), CreateTaskTimeoutSession()
                pipeline = self._pipeline(audio, session)

                def run(stage, checkpoint, report_stage):
                    return pipeline.process(
                        Look(), "course", "lecture", stage, metadata=self.identity, resume_transcript=checkpoint,
                        stage_reporter=report_stage,
                        replay_provider=lambda: Look().get_replay_resource("course", "lecture"),
                        recovery_callback=getattr(report_stage, "record_recovery", None),
                    )

                arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
                with self.assertRaises(BcutASRError) as first:
                    LectureProcessingService(KeyedLockRegistry()).process(
                        root, self.identity, operation="process", pipeline=run, **arguments,
                    )
                self.assertEqual(first.exception.code, "ASR_TASK_SUBMISSION_UNKNOWN")
                attempt = read_manifest(root, self.identity)["latest_attempt"]
                self.assertEqual(attempt["recovery"]["submission"], "unknown")
                recovery_path = root / ".staging" / attempt["run_id"] / "recovery.json"
                self.assertTrue(recovery_path.is_file())
                if damage == "missing":
                    recovery_path.unlink()
                else:
                    recovery_path.write_text("{broken", encoding="utf-8")

                restarted_session = ResumePollSession()
                restarted_pipeline = self._pipeline(Audio(), restarted_session)

                def retry_run(stage_dir, checkpoint, report_stage):
                    return restarted_pipeline.process(
                        Look(fail=True), "course", "lecture", stage_dir, metadata=self.identity, resume_transcript=checkpoint,
                        stage_reporter=report_stage,
                        replay_provider=lambda: Look(fail=True).get_replay_resource("course", "lecture"),
                        recovery_callback=getattr(report_stage, "record_recovery", None),
                    )

                with self.assertRaises(BcutASRError) as second:
                    LectureProcessingService(KeyedLockRegistry()).process(
                        root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                        pipeline=retry_run, **arguments,
                    )
                self.assertEqual(second.exception.code, "ASR_TASK_SUBMISSION_UNKNOWN")
                self.assertEqual(restarted_session.calls, [])
                self.assertEqual(session.task_posts, 1)
                self.assertEqual(read_manifest(root, self.identity)["latest_attempt"]["run_id"], attempt["run_id"])
                self.assertTrue(recovery_path.is_file())
                restored = json.loads(recovery_path.read_text(encoding="utf-8"))
                self.assertEqual(restored["submission"], "unknown")
                self.assertTrue(restored["audio"])


    def test_retry_with_damaged_recovery_after_task_created_polls_original_task(self):
        notes = {}

        def find_note(note_id):
            if note_id:
                return notes.get(note_id)
            return next(iter(notes.values()), None)

        def sync_note(_generation, note_id):
            notes[note_id] = {"id": note_id, "note_state": "active"}
            return notes[note_id]

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            audio, first_session = Audio(), FailingPollSession()
            pipeline = self._pipeline(audio, first_session)

            def run(stage, checkpoint, report_stage):
                return pipeline.process(
                    Look(), "course", "lecture", stage, metadata=self.identity, resume_transcript=checkpoint,
                    stage_reporter=report_stage,
                    replay_provider=lambda: Look().get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )

            arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
            with self.assertRaises(BcutASRError):
                LectureProcessingService(KeyedLockRegistry()).process(
                    root, self.identity, operation="process", pipeline=run, **arguments,
                )
            attempt = read_manifest(root, self.identity)["latest_attempt"]
            self.assertEqual(attempt["recovery"]["remote_task"]["task_id"], "task")
            recovery_path = root / ".staging" / attempt["run_id"] / "recovery.json"
            recovery_path.write_text("{broken", encoding="utf-8")

            restarted_audio, restarted_session = Audio(), ResumePollSession()
            restarted_audio.process_replay_mp3 = lambda *_args: (_ for _ in ()).throw(
                AssertionError("FFmpeg must not rerun")
            )
            restarted_pipeline = self._pipeline(restarted_audio, restarted_session)

            def retry_run(stage_dir, checkpoint, report_stage):
                return restarted_pipeline.process(
                    Look(fail=True), "course", "lecture", stage_dir, metadata=self.identity, resume_transcript=checkpoint,
                    stage_reporter=report_stage,
                    replay_provider=lambda: Look(fail=True).get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )

            completed, started = LectureProcessingService(KeyedLockRegistry()).process(
                root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                pipeline=retry_run, **arguments,
            )
            self.assertTrue(started)
            self.assertEqual(completed["active_result"]["run_id"], attempt["run_id"])
            self.assertEqual(restarted_audio.extractions, 0)
            self.assertEqual(restarted_session.calls[0][2]["params"]["task_id"], "task")


    def test_missing_recovery_with_manifest_summary_missing_run_id_fails_closed(self):
        from services.lecture_manifest_service import create_attempt, update_attempt
        from services.lecture_recovery_service import RecoveryValidationError, recovery_path

        for case in ("missing_run_id", "wrong_run_id"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as workspace:
                root = Path(workspace)
                attempt = create_attempt(root, self.identity)
                summary = {
                    "schema_version": 1, "identity": self.identity,
                    "audio": {"path": "temp/audio.mp3", "bytes": 1, "duration_seconds": 1.0},
                    "remote_task": None, "submission": "unknown", "transcript": None,
                }
                if case == "wrong_run_id":
                    summary["run_id"] = "other-run"
                update_attempt(root, self.identity, attempt, status="failed", recovery=summary)
                stage = root / ".staging" / attempt["run_id"]
                stage.mkdir(parents=True)
                self.assertFalse(recovery_path(stage).exists())

                audio, session = Audio(), ResumePollSession()
                pipeline = self._pipeline(audio, session)

                def run(stage_dir, checkpoint, report_stage):
                    return pipeline.process(
                        Look(fail=True), "course", "lecture", stage_dir, metadata=self.identity,
                        resume_transcript=checkpoint, stage_reporter=report_stage,
                        replay_provider=lambda: Look(fail=True).get_replay_resource("course", "lecture"),
                        recovery_callback=getattr(report_stage, "record_recovery", None),
                    )

                arguments = dict(sync_note=lambda *_args: None, find_note=lambda *_args: None,
                                 artifact_builder=self._artifacts)
                with self.assertRaises(RecoveryValidationError) as caught:
                    LectureProcessingService(KeyedLockRegistry()).process(
                        root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                        pipeline=run, **arguments,
                    )
                self.assertEqual(caught.exception.task_error["code"], "RECOVERY_RECORD_INVALID")
                self.assertEqual(session.calls, [])
                self.assertEqual(audio.extractions, 0)
                current = read_manifest(root, self.identity)["latest_attempt"]
                self.assertEqual(current["run_id"], attempt["run_id"])
                self.assertEqual(current["status"], "failed")
                self.assertFalse(recovery_path(stage).exists())

    def test_damaged_recovery_without_manifest_summary_fails_closed(self):
        from services.lecture_recovery_service import RecoveryValidationError, recovery_path, write_recovery

        def reporter(_stage_name):
            pass

        reporter.run_id = "run-1"
        for case in ("corrupt_file", "wrong_run_id"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as workspace:
                stage = Path(workspace) / ".staging" / "run-1"
                stage.mkdir(parents=True)
                record = {
                    "schema_version": 1, "identity": self.identity, "run_id": "run-1",
                    "audio": {"path": "temp/audio.mp3", "bytes": 1, "duration_seconds": 1.0},
                    "remote_task": None, "submission": "unknown",
                }
                if case == "wrong_run_id":
                    record["run_id"] = "other-run"
                write_recovery(stage, record, self.identity)
                if case == "corrupt_file":
                    recovery_path(stage).write_text("{broken", encoding="utf-8")
                with self.assertRaises(RecoveryValidationError):
                    self._pipeline(Audio(), ResumePollSession()).process(
                        Look(fail=True), "course", "lecture", stage, metadata=self.identity,
                        stage_reporter=reporter,
                        replay_provider=lambda: Look(fail=True).get_replay_resource("course", "lecture"),
                    )


    def test_cross_operation_recovery_then_llm_failure_retry_reuses_run_without_asr(self):
        notes = {}

        def find_note(note_id):
            if note_id:
                return notes.get(note_id)
            return next(iter(notes.values()), None)

        def sync_note(_generation, note_id):
            notes[note_id] = {"id": note_id, "note_state": "active"}
            return notes[note_id]

        def runner(pipeline):
            def run(stage, checkpoint, report_stage):
                return pipeline.process(
                    Look(), "course", "lecture", stage, metadata=self.identity, resume_transcript=checkpoint,
                    stage_reporter=report_stage,
                    replay_provider=lambda: Look().get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )
            return run

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
            service = LectureProcessingService(KeyedLockRegistry())
            first_audio, first_session = Audio(), FailingPollSession()
            with self.assertRaises(BcutASRError):
                service.process(root, self.identity, operation="reprocess",
                                pipeline=runner(self._pipeline(first_audio, first_session)), **arguments)
            attempt = read_manifest(root, self.identity)["latest_attempt"]
            self.assertEqual(attempt["status"], "failed")
            self.assertEqual(attempt["operation"], "reprocess")
            self.assertEqual(attempt["recovery"]["remote_task"]["task_id"], "task")
            self.assertEqual(first_audio.extractions, 1)

            second_audio, second_session = Audio(), SuccessSession()

            def failing_notes(**_kwargs):
                raise RuntimeError("model down")

            with self.assertRaises(RuntimeError) as second:
                service.process(
                    root, self.identity, operation="process",
                    pipeline=runner(self._pipeline(second_audio, second_session, note_generator=failing_notes)),
                    **arguments,
                )
            self.assertEqual(second.exception.task_error["code"], "LLM_PROCESSING_FAILED")
            partial = read_manifest(root, self.identity)["latest_attempt"]
            self.assertEqual((partial["run_id"], partial["status"], partial["operation"]),
                             (attempt["run_id"], "partial", "reprocess"))
            self.assertEqual(second_audio.extractions, 0)

            third_audio, third_session = Audio(), ResumePollSession()
            manifest, started = service.process(
                root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                pipeline=runner(self._pipeline(third_audio, third_session)), **arguments,
            )
            self.assertTrue(started)
            self.assertEqual(manifest["latest_attempt"]["status"], "completed")
            self.assertEqual(manifest["active_result"]["run_id"], attempt["run_id"])
            self.assertEqual(third_audio.extractions, 0)
            self.assertEqual(third_session.calls, [])
            task_posts = sum(
                1 for session in (first_session, second_session, third_session)
                for call in session.calls if call[0] == "post" and call[1].endswith("/task")
            )
            self.assertEqual(task_posts, 1)

    def test_partial_recovery_records_fail_closed_or_confirm_original_task(self):
        notes = {}

        def find_note(note_id):
            if note_id:
                return notes.get(note_id)
            return next(iter(notes.values()), None)

        def sync_note(_generation, note_id):
            notes[note_id] = {"id": note_id, "note_state": "active"}
            return notes[note_id]

        def runner(pipeline, look=None):
            look = look or Look()

            def run(stage, checkpoint, report_stage):
                return pipeline.process(
                    look, "course", "lecture", stage, metadata=self.identity,
                    resume_transcript=checkpoint, stage_reporter=report_stage,
                    replay_provider=lambda: look.get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )
            return run

        arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
        service = LectureProcessingService(KeyedLockRegistry())
        cases = (
            ("submitted_missing_remote_task", "submitted_with_manifest_task"),
            ("unknown_missing_submission", "unknown_conflict"),
            ("conflicting_remote_task", "task_conflict"),
        )
        for case, expected in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as workspace:
                root = Path(workspace)
                session = (FailingPollSession() if expected in {"submitted_with_manifest_task", "task_conflict"}
                           else CreateTaskTimeoutSession())
                audio = Audio()
                with self.assertRaises(BcutASRError):
                    service.process(root, self.identity, operation="process",
                                    pipeline=runner(self._pipeline(audio, session)), **arguments)
                attempt = read_manifest(root, self.identity)["latest_attempt"]
                recovery_path = root / ".staging" / attempt["run_id"] / "recovery.json"
                private = json.loads(recovery_path.read_text(encoding="utf-8"))
                if case == "submitted_missing_remote_task":
                    private.pop("remote_task", None)
                elif case == "unknown_missing_submission":
                    private.pop("submission", None)
                else:
                    private["remote_task"]["task_id"] = "other-task"
                recovery_path.write_text(json.dumps(private), encoding="utf-8")

                retry_audio = Audio()
                retry_session = SuccessSession() if expected == "submitted_with_manifest_task" else ResumePollSession()
                if expected == "submitted_with_manifest_task":
                    manifest, started = service.process(
                        root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                        pipeline=runner(self._pipeline(retry_audio, retry_session), Look(fail=True)), **arguments,
                    )
                    self.assertTrue(started)
                    self.assertEqual(manifest["active_result"]["run_id"], attempt["run_id"])
                    self.assertEqual(retry_audio.extractions, 0)
                    polls = [call for call in retry_session.calls if call[0] == "get"]
                    self.assertEqual(len(polls), 1)
                    self.assertEqual(polls[0][2]["params"]["task_id"], "task")
                    self.assertFalse([call for call in retry_session.calls if call[0] in {"post", "put"}])
                else:
                    with self.assertRaises(ValueError) as caught:
                        service.process(
                            root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                            pipeline=runner(self._pipeline(retry_audio, retry_session), Look(fail=True)), **arguments,
                        )
                    self.assertEqual(caught.exception.task_error["code"], "RECOVERY_RECORD_INVALID")
                    self.assertEqual(retry_session.calls, [])
                    self.assertEqual(retry_audio.extractions, 0)
                    current = read_manifest(root, self.identity)["latest_attempt"]
                    self.assertEqual((current["run_id"], current["status"]), (attempt["run_id"], "failed"))
                    if case == "unknown_missing_submission":
                        self.assertEqual(current["recovery"]["submission"], "unknown")
                    else:
                        self.assertEqual(current["recovery"]["remote_task"]["task_id"], "task")
                        self.assertEqual(current["recovery"]["submission"], "submitted")

    def test_private_transcript_checkpoint_wins_over_older_manifest_remote_summary(self):
        from services.lecture_manifest_service import update_attempt

        notes = {}

        def find_note(note_id):
            if note_id:
                return notes.get(note_id)
            return next(iter(notes.values()), None)

        def sync_note(_generation, note_id):
            notes[note_id] = {"id": note_id, "note_state": "active"}
            return notes[note_id]

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            audio, session = Audio(), SuccessSession()
            pipeline = self._pipeline(audio, session)
            crashed = LecturePipeline(
                pipeline.transcription_service, NoSlides(),
                note_generator=lambda **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt("crash after transcript")),
                class_overview_generator=pipeline.class_overview_generator,
                lecture_analyzer=pipeline.lecture_analyzer, analysis_debug=False, slide_wait_seconds=0.1,
            )

            def run_with(current_pipeline, look=None):
                look = look or Look()

                def run(stage, checkpoint, report_stage):
                    return current_pipeline.process(
                        look, "course", "lecture", stage, metadata=self.identity,
                        resume_transcript=checkpoint, stage_reporter=report_stage,
                        replay_provider=lambda: look.get_replay_resource("course", "lecture"),
                        recovery_callback=getattr(report_stage, "record_recovery", None),
                    )
                return run

            arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
            service = LectureProcessingService(KeyedLockRegistry())
            with self.assertRaises(KeyboardInterrupt):
                service.process(root, self.identity, operation="process",
                                pipeline=run_with(crashed), **arguments)
            attempt = read_manifest(root, self.identity)["latest_attempt"]
            self.assertEqual(audio.extractions, 1)
            update_attempt(root, self.identity, attempt, recovery={
                "schema_version": 1, "identity": self.identity, "run_id": attempt["run_id"],
                "audio": {"path": "temp/audio.mp3", "bytes": 1, "duration_seconds": 2.0},
                "remote_task": {"task_id": "old-task"}, "submission": "submitted",
            })

            restarted_audio, restarted_session = Audio(), ResumePollSession()
            manifest, started = service.process(
                root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                pipeline=run_with(self._pipeline(restarted_audio, restarted_session), Look(fail=True)), **arguments,
            )
            self.assertTrue(started)
            self.assertEqual(manifest["active_result"]["run_id"], attempt["run_id"])
            self.assertEqual(restarted_audio.extractions, 0)
            self.assertEqual(restarted_session.calls, [])

    def test_invalid_private_transcript_keeps_manifest_remote_task(self):
        from services.lecture_manifest_service import update_attempt

        notes = {}

        def find_note(note_id):
            if note_id:
                return notes.get(note_id)
            return next(iter(notes.values()), None)

        def sync_note(_generation, note_id):
            notes[note_id] = {"id": note_id, "note_state": "active"}
            return notes[note_id]

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            audio, session = Audio(), SuccessSession()
            pipeline = self._pipeline(audio, session)
            crashed = LecturePipeline(
                pipeline.transcription_service, NoSlides(),
                note_generator=lambda **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt("crash after transcript")),
                class_overview_generator=pipeline.class_overview_generator,
                lecture_analyzer=pipeline.lecture_analyzer, analysis_debug=False, slide_wait_seconds=0.1,
            )

            def run_with(current_pipeline, look=None):
                look = look or Look()

                def run(stage, checkpoint, report_stage):
                    return current_pipeline.process(
                        look, "course", "lecture", stage, metadata=self.identity,
                        resume_transcript=checkpoint, stage_reporter=report_stage,
                        replay_provider=lambda: look.get_replay_resource("course", "lecture"),
                        recovery_callback=getattr(report_stage, "record_recovery", None),
                    )
                return run

            arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
            service = LectureProcessingService(KeyedLockRegistry())
            with self.assertRaises(KeyboardInterrupt):
                service.process(root, self.identity, operation="process",
                                pipeline=run_with(crashed), **arguments)
            attempt = read_manifest(root, self.identity)["latest_attempt"]
            stage = root / ".staging" / attempt["run_id"]
            (stage / "transcript.txt").unlink()
            update_attempt(root, self.identity, attempt, recovery={
                "schema_version": 1, "identity": self.identity, "run_id": attempt["run_id"],
                "audio": {"path": "temp/audio.mp3", "bytes": 1, "duration_seconds": 2.0},
                "remote_task": {"task_id": "old-task"}, "submission": "submitted",
            })

            restarted_audio, restarted_session = Audio(), ResumePollSession()
            manifest, started = service.process(
                root, self.identity, operation="process", retry_run_id=attempt["run_id"],
                pipeline=run_with(self._pipeline(restarted_audio, restarted_session), Look(fail=True)), **arguments,
            )
            self.assertTrue(started)
            self.assertEqual(manifest["latest_attempt"]["status"], "completed")
            self.assertEqual(manifest["active_result"]["run_id"], attempt["run_id"])
            self.assertEqual(restarted_audio.extractions, 0)
            self.assertEqual(len(restarted_session.calls), 1)
            self.assertEqual(restarted_session.calls[0][0], "get")
            self.assertEqual(restarted_session.calls[0][2]["params"]["task_id"], "old-task")

    def test_ordinary_process_reuses_interrupted_reprocess_remote_submission(self):
        from services.lecture_manifest_service import create_attempt, update_attempt

        def interrupted_run(root, recovery):
            # Leave the attempt in ``processing`` so the next processing service
            # performs the real shutdown recovery into ``interrupted``.
            attempt = create_attempt(root, self.identity, operation="reprocess")
            update_attempt(root, self.identity, attempt, status="processing", stage="asr", recovery={
                "schema_version": 1, "identity": self.identity, "run_id": attempt["run_id"], **recovery,
            })
            return attempt

        for case in ("submission_unknown", "submitting", "remote_task"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as workspace:
                root = Path(workspace)
                notes = {}

                def find_note(note_id):
                    if note_id:
                        return notes.get(note_id)
                    return next(iter(notes.values()), None)

                def sync_note(_generation, note_id):
                    notes[note_id] = {"id": note_id, "note_state": "active"}
                    return notes[note_id]

                recovery = {"submission": "unknown"} if case == "submission_unknown" else (
                    {"submission": "submitting"} if case == "submitting" else
                    {"remote_task": {"task_id": "task-1"}, "submission": "submitted"}
                )
                attempt = interrupted_run(root, recovery)
                audio = Audio()
                session = SuccessSession() if case == "remote_task" else ResumePollSession()
                pipeline = self._pipeline(audio, session)

                def run(stage_dir, checkpoint, report_stage):
                    return pipeline.process(
                        Look(fail=True), "course", "lecture", stage_dir, metadata=self.identity,
                        resume_transcript=checkpoint, stage_reporter=report_stage,
                        replay_provider=lambda: Look(fail=True).get_replay_resource("course", "lecture"),
                        recovery_callback=getattr(report_stage, "record_recovery", None),
                    )

                arguments = dict(sync_note=sync_note, find_note=find_note, artifact_builder=self._artifacts)
                if case == "remote_task":
                    manifest, started = LectureProcessingService(KeyedLockRegistry()).process(
                        root, self.identity, operation="process", pipeline=run, **arguments,
                    )
                    self.assertTrue(started)
                    self.assertEqual(manifest["active_result"]["run_id"], attempt["run_id"])
                    self.assertEqual(manifest["latest_attempt"]["operation"], "reprocess")
                    self.assertEqual(audio.extractions, 0)
                    polls = [call for call in session.calls if call[0] == "get"]
                    self.assertEqual(len(polls), 1)
                    self.assertEqual(polls[0][2]["params"]["task_id"], "task-1")
                    self.assertFalse([call for call in session.calls if call[0] in {"post", "put"}])
                else:
                    with self.assertRaises(BcutASRError) as caught:
                        LectureProcessingService(KeyedLockRegistry()).process(
                            root, self.identity, operation="process", pipeline=run, **arguments,
                        )
                    self.assertEqual(caught.exception.task_error["code"], "ASR_TASK_SUBMISSION_UNKNOWN")
                    self.assertEqual(session.calls, [])
                    self.assertEqual(audio.extractions, 0)
                    current = read_manifest(root, self.identity)["latest_attempt"]
                    self.assertEqual((current["run_id"], current["operation"]), (attempt["run_id"], "reprocess"))
                    self.assertEqual(current["recovery"]["submission"], "unknown")

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            attempt = interrupted_run(root, {"submission": "unknown"})
            audio, session = Audio(), SuccessSession()
            pipeline = self._pipeline(audio, session)

            def fresh_run(stage_dir, checkpoint, report_stage):
                return pipeline.process(
                    Look(), "course", "lecture", stage_dir, metadata=self.identity,
                    resume_transcript=checkpoint, stage_reporter=report_stage,
                    replay_provider=lambda: Look().get_replay_resource("course", "lecture"),
                    recovery_callback=getattr(report_stage, "record_recovery", None),
                )

            manifest, started = LectureProcessingService(KeyedLockRegistry()).process(
                root, self.identity, operation="reprocess", pipeline=fresh_run,
                sync_note=lambda _generation, note_id: {"id": note_id}, find_note=lambda *_args: None,
                artifact_builder=self._artifacts,
            )
            self.assertTrue(started)
            self.assertNotEqual(manifest["active_result"]["run_id"], attempt["run_id"])
            self.assertEqual(manifest["latest_attempt"]["operation"], "reprocess")
            self.assertEqual(audio.extractions, 1)
            task_posts = [call for call in session.calls if call[0] == "post" and call[1].endswith("/task")]
            self.assertEqual(len(task_posts), 1)


if __name__ == "__main__":
    unittest.main()
