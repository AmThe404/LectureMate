"""Controlled tests for bounded lecture-internal concurrency and slide timeout handling."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from services.bcut_asr_service import TranscriptArtifacts
from services.lecture_pipeline import LecturePipeline
from services.storage_service import atomic_write_json, atomic_write_text


class LecturePipelineParallelTests(unittest.TestCase):
    def _transcript_files(self, output):
        output.mkdir(parents=True, exist_ok=True)
        srt, txt, meta = output / "transcript.srt", output / "transcript.txt", output / "transcript.json"
        atomic_write_text(srt, "1\n00:00:00,000 --> 00:00:10,000\n课堂内容\n")
        atomic_write_text(txt, "课堂内容\n")
        atomic_write_text(meta, json.dumps({"utterances": [{"start_time": 0, "end_time": 10000, "transcript": "课堂内容"}]}))
        return TranscriptArtifacts("课堂内容", [{"start_time": 0, "end_time": 10000, "transcript": "课堂内容"}], txt, srt, meta)

    def _checkpoint(self, output):
        return {key: {"path": (output / name).name, "bytes": (output / name).stat().st_size}
                for key, name in (("transcript_txt", "transcript.txt"), ("transcript_srt", "transcript.srt"),
                                  ("transcript_json", "transcript.json"))}

    def test_slides_overlap_transcription_and_timeout_never_commits_late_slides(self):
        slide_started, slide_finished, transcribe_started, note_started = (threading.Event() for _ in range(4))
        state = {"overlapped": False, "note_during_slides": False}

        class Look:
            def get_replay_resource(self, *_args):
                return object()

        class Transcriber:
            def transcribe_replay(self, _resource, output, metadata=None, stage_reporter=None, **kwargs):
                transcribe_started.set()
                time.sleep(0.12)
                return LecturePipelineParallelTests()._transcript_files(Path(output))

        class SlowSlides:
            def download(self, _look, _course, _lecture, output_dir):
                slide_started.set()
                state["overlapped"] = transcribe_started.wait(1.0)
                time.sleep(0.35)
                target = Path(output_dir)
                target.mkdir(parents=True, exist_ok=True)
                (target / "slide.jpg").write_bytes(b"slide")
                index = target / "index.json"
                atomic_write_json(index, {"items": [{"filename": "slide.jpg"}]})
                slide_finished.set()
                return index

        def notes(**_kwargs):
            note_started.set()
            state["note_during_slides"] = not slide_finished.is_set()
            return "# 课堂笔记\n内容"

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            result = LecturePipeline(
                Transcriber(), SlowSlides(), note_generator=notes,
                class_overview_generator=lambda _notes: {"topics": [{"title": "内容", "overview": "课堂概览。"}]},
                lecture_analyzer=lambda *_args: {"local_events": []},
                analysis_debug=False, slide_wait_seconds=0.05,
            ).process(Look(), "course", "lecture", output)
            self.assertTrue(slide_started.is_set())
            self.assertTrue(state["overlapped"])
            self.assertTrue(note_started.is_set())
            self.assertTrue(state["note_during_slides"])
            self.assertEqual(result.slide_status, "timed_out")
            self.assertEqual(result.notes_status, "success")
            self.assertEqual(result.analysis_status, "success")
            self.assertIsNone(result.slides_index_path)
            self.assertFalse((output / "slides" / "index.json").exists())
            self.assertTrue(slide_finished.wait(1.0))
            deadline = time.monotonic() + 1.0
            while list(output.parent.glob(".slides_work_*")) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(list(output.parent.glob(".slides_work_*")), [])

    def test_notifications_run_parallel_with_notes_and_overview_waits_for_notes(self):
        notification_started = threading.Event()
        note_done = threading.Event()
        overview_after_notes = []

        def notes(**_kwargs):
            self.assertTrue(notification_started.wait(2.0), "notifications did not start in parallel with notes")
            note_done.set()
            return "# 课堂笔记\n内容"

        def analyzer(*_args):
            notification_started.set()
            return {"local_events": []}

        def overview(_notes):
            overview_after_notes.append(note_done.is_set())
            return {"topics": [{"title": "内容", "overview": "课堂概览。"}]}

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            self._transcript_files(output)
            result = LecturePipeline(
                object(), type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=notes, lecture_analyzer=analyzer, class_overview_generator=overview,
                analysis_debug=False,
            ).process(object(), "course", "lecture", output, resume_transcript=self._checkpoint(output))
        self.assertEqual(result.notes_status, "success")
        self.assertEqual(result.analysis_status, "success")
        self.assertEqual(overview_after_notes, [True])

    def test_slides_complete_before_budget_and_publish_index(self):
        class Slides:
            def download(self, _look, _course, _lecture, output_dir):
                target = Path(output_dir)
                target.mkdir(parents=True, exist_ok=True)
                (target / "slide.jpg").write_bytes(b"slide")
                index = target / "index.json"
                atomic_write_json(index, {"items": [{"filename": "slide.jpg"}]})
                return index

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            self._transcript_files(output)
            result = LecturePipeline(
                object(), Slides(), note_generator=lambda **_kwargs: "# 课堂笔记\n内容",
                class_overview_generator=lambda _notes: {"topics": [{"title": "内容", "overview": "课堂概览。"}]},
                lecture_analyzer=lambda *_args: {"local_events": []},
                analysis_debug=False, slide_wait_seconds=1.0,
            ).process(object(), "course", "lecture", output, resume_transcript=self._checkpoint(output))
            self.assertEqual(result.slide_status, "completed")
            self.assertEqual(result.slide_count, 1)
            self.assertTrue(result.slides_index_path.is_file())
            status = json.loads((output / "slides" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status, {"status": "completed", "count": 1})
            self.assertEqual(list(output.parent.glob(".slides_work_*")), [])

    def test_slides_timeout_work_dir_is_not_published_by_generation_promotion(self):
        from services.lecture_manifest_service import promote_staging_generation

        started, release, finished = (threading.Event() for _ in range(3))

        class Look:
            def get_replay_resource(self, *_args):
                return object()

        class BlockingSlides:
            def download(self, _look, _course, _lecture, output_dir):
                target = Path(output_dir)
                target.mkdir(parents=True, exist_ok=True)
                (target / "partial").write_bytes(b"partial")
                started.set()
                self_assert = release.wait(5.0)
                if not self_assert:
                    raise AssertionError("slide thread was never released")
                (target / "slide.jpg").write_bytes(b"slide")
                index = target / "index.json"
                atomic_write_json(index, {"items": [{"filename": "slide.jpg"}]})
                finished.set()
                return index

        class Transcriber:
            def transcribe_replay(self, _resource, output, metadata=None, stage_reporter=None, **kwargs):
                return LecturePipelineParallelTests()._transcript_files(Path(output))

        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            run_id = "run-slides"
            stage = root / ".staging" / run_id
            stage.mkdir(parents=True)
            result = LecturePipeline(
                Transcriber(), BlockingSlides(), note_generator=lambda **_kwargs: "# 课堂笔记\n内容",
                class_overview_generator=lambda _notes: {"topics": [{"title": "内容", "overview": "课堂概览。"}]},
                lecture_analyzer=lambda *_args: {"local_events": []},
                analysis_debug=False, slide_wait_seconds=0.05,
            ).process(Look(), "course", "lecture", stage)
            self.assertTrue(started.is_set())
            self.assertEqual(result.slide_status, "timed_out")

            generation = promote_staging_generation(root, run_id)
            release.set()
            self.assertTrue(finished.wait(1.0))
            deadline = time.monotonic() + 2.0
            while list((root / ".staging").glob(".slides_work_*")) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(list((root / ".staging").glob(".slides_work_*")), [])
            self.assertEqual(list(generation.rglob(".slides_work_*")), [])
            self.assertEqual(list(generation.rglob("partial")), [])
            self.assertFalse((generation / "slides" / "index.json").exists())
            self.assertFalse((generation / "slides" / "slide.jpg").exists())


if __name__ == "__main__":
    unittest.main()
