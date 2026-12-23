import json
import tempfile
import unittest
from pathlib import Path

from services.lecture_pipeline import LecturePipeline, read_notes_status, render_notification_section
from services.slide_service import SlideServiceError


class LecturePipelineTests(unittest.TestCase):
    def test_analysis_timeout_keeps_request_failure_code(self):
        def analyzer(*_args):
            raise TimeoutError("private-request")
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            result = LecturePipeline(
                object(), type("Slides", (), {"download": lambda *_: None})(),
                note_generator=lambda **_: "# Notes",
                class_overview_generator=lambda _: {"topics": [{"title": "Topic", "overview": "Overview"}]},
                lecture_analyzer=analyzer,
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
        self.assertEqual(result.notes_status, "success")
        self.assertEqual(result.error["code"], "LLM_TIMEOUT")
        self.assertEqual(result.error["stage"], "analysis")

    def test_failure_distinguishes_invalid_response_and_note_write(self):
        from unittest.mock import patch
        for value, write_error, expected in (("", None, "LLM_RESPONSE_INVALID"), ("notes", PermissionError("private-path"), "NOTE_WRITE_FAILED")):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as workspace:
                output = self._write_transcript(Path(workspace) / "lecture")
                (output / "timeline.txt").write_text("timeline", encoding="utf-8")
                from services.storage_service import atomic_write_text
                def write(path, text):
                    if Path(path).name == "notes.md" and write_error:
                        raise write_error
                    return atomic_write_text(path, text)
                with patch("services.lecture_pipeline.atomic_write_text", side_effect=write):
                    result = LecturePipeline(object(), type("Slides", (), {"download": lambda *_: None})(),
                                             note_generator=lambda **_: value).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
                self.assertEqual(result.error["code"], expected)
                self.assertEqual(result.error["stage"], "notes")
                self.assertNotIn("private-path", str(result.error))

    def test_regenerate_never_falls_back_to_replay_or_slide_download(self):
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            (output / "timeline.txt").write_text("saved timeline", encoding="utf-8")
            result = LecturePipeline(
                object(), object(), note_generator=lambda **_kwargs: "fresh notes",
                class_overview_generator=lambda _notes: {"topics": [{"title": "fresh analysis", "overview": "本节主题概述。"}]},
                lecture_analyzer=lambda *_args: {"local_events": []},
            ).process(object(), "1", "2", output, operation="regenerate", resume_transcript=self._checkpoint(output))
            self.assertTrue(result.llm_completed)
            self.assertEqual(result.timeline_path.read_text(encoding="utf-8"), "saved timeline")
            with self.assertRaisesRegex(RuntimeError, "regenerate"):
                LecturePipeline(object(), object()).process(object(), "1", "2", output, operation="regenerate")

    def test_notification_markdown_section_is_idempotent_and_uses_canonical_fields(self):
        event = {
            "title": "课程微信群", "summary": "后续通知在群内发布。", "action": "加入课程群", "constraint": "昵称使用真实姓名和学号。",
            "uncertainty": "群二维码稍后发布。", "scope": "class", "source_time": {"start": 60.0, "end": 75.0},
        }
        first = render_notification_section("# 课堂笔记\n\n矩阵运算", [event])
        second = render_notification_section(first, [event])

        self.assertEqual(second.count("## 课堂通知与作业提醒"), 1)
        self.assertEqual(second, first)
        self.assertIn("要求：昵称使用真实姓名和学号。", second)
        self.assertIn("不确定性：群二维码稍后发布。", second)
        self.assertNotIn("来源：", second)
        self.assertNotIn("00:01:00", second)
        self.assertNotIn("00:01:15", second)

    def test_completes_notes_when_no_slides_are_found(self):
        class Slides:
            def download(self, _look, _course, _lecture, _output):
                return None

        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            result = LecturePipeline(
                transcription_service=object(), slide_service=Slides(),
                note_generator=lambda **_kwargs: "# 课堂笔记",
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
            self.assertEqual(result.notes_path.read_text(encoding="utf-8"), "# 课堂笔记\n")

        self.assertEqual(result.slide_status, "skipped_no_slides")
        self.assertEqual(result.slide_count, 0)

    def test_completes_transcript_only_notes_when_slide_download_fails(self):
        class Slides:
            def download(self, _look, _course, _lecture, _output):
                raise SlideServiceError("download failed")

        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            result = LecturePipeline(
                transcription_service=object(), slide_service=Slides(), note_generator=lambda **_kwargs: "# 课堂笔记",
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))

        self.assertEqual(result.slide_status, "failed")

    @staticmethod
    def _write_transcript(output):
        output.mkdir(parents=True)
        output.joinpath("transcript.txt").write_text("第一部分\n第二部分\n", encoding="utf-8")
        output.joinpath("transcript.srt").write_text("1\n00:00:00,000 --> 00:00:10,000\n第一部分\n", encoding="utf-8")
        output.joinpath("transcript.json").write_text(
            json.dumps({"utterances": [{"start_time": 0, "end_time": 10000, "transcript": "第一部分"}]}),
            encoding="utf-8",
        )
        return output

    @staticmethod
    def _checkpoint(output):
        return {
            key: {"path": filename, "bytes": (output / filename).stat().st_size}
            for key, filename in {
                "transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt", "transcript_json": "transcript.json",
            }.items()
        }

    def test_marks_notes_failed_without_writing_fallback_markdown(self):
        overview_calls, analyzer_calls = [], []
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")

            result = LecturePipeline(
                transcription_service=object(),
                slide_service=type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("api_key=secret")),
                class_overview_generator=lambda notes: overview_calls.append(notes),
                lecture_analyzer=lambda *args: analyzer_calls.append(args),
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
            notes_status = json.loads((output / "notes_status.json").read_text(encoding="utf-8"))

            self.assertFalse(result.notes_path.is_file())
            self.assertEqual(result.notes_status, "failed")
            self.assertEqual(notes_status["notes_status"], "failed")
            self.assertEqual(notes_status["notes_error"], "模型服务请求失败")
            self.assertEqual(result.analysis_status, "failed")
            self.assertTrue((output / "lecture_analysis.json").exists())
        self.assertEqual(overview_calls, [])
        self.assertEqual(len(analyzer_calls), 1)

    def test_note_failure_logs_exception_chain_and_stack_without_request_secrets(self):
        class ProviderFailure(RuntimeError):
            status_code = 429

        def failing_generator(**_kwargs):
            try:
                raise ProviderFailure("api_key=secret")
            except ProviderFailure as exc:
                raise RuntimeError("模型服务请求失败") from exc

        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            with self.assertLogs("lecturemate.processing", level="INFO") as captured:
                result = LecturePipeline(
                    transcription_service=object(),
                    slide_service=type("Slides", (), {"download": lambda *_args: None})(),
                    note_generator=failing_generator,
                ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))

        diagnostic = "\n".join(captured.output)
        self.assertEqual(result.notes_status, "failed")
        self.assertIn("ProviderFailure", diagnostic)
        self.assertIn("429", diagnostic)
        self.assertIn("failing_generator", diagnostic)
        self.assertIn("notes_generation_start", diagnostic)
        self.assertIn("pipeline_result notes_status=failed analysis_status=failed", diagnostic)
        self.assertNotIn("api_key=secret", diagnostic)

    def test_blank_note_generator_output_fails_notes_before_overview_or_notifications(self):
        overview_calls, notification_calls = [], []
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            result = LecturePipeline(
                transcription_service=object(),
                slide_service=type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: " \n ",
                class_overview_generator=lambda notes: overview_calls.append(notes),
                lecture_analyzer=lambda *args: notification_calls.append(args),
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
            self.assertEqual(result.notes_status, "failed")
            self.assertEqual(result.analysis_status, "failed")
            self.assertFalse((output / "notes.md").exists())
            payload = json.loads((output / "lecture_analysis.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["notifications_status"], "failed")
            self.assertEqual(payload["overview_status"], "not_started")
        self.assertEqual(overview_calls, [])
        self.assertEqual(len(notification_calls), 1)

    def test_whitespace_only_cached_notes_is_not_a_completed_notes_stage(self):
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            output.joinpath("notes.md").write_text(" \n ", encoding="utf-8")
            output.joinpath("notes_status.json").write_text('{"notes_status":"success"}', encoding="utf-8")
            self.assertFalse(LecturePipeline._notes_completed(output))

    def test_legacy_transcript_notes_status_reuses_notes_until_sidecar_overrides(self):
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            (output / "notes.md").write_text("legacy notes", encoding="utf-8")
            legacy_payload = {"notes_status": "success",
                              "utterances": [{"start_time": 0, "end_time": 10000, "transcript": "第一部分"}]}
            (output / "transcript.json").write_text(json.dumps(legacy_payload), encoding="utf-8")
            self.assertEqual(read_notes_status(output), {"notes_status": "success", "notes_error": ""})
            self.assertTrue(LecturePipeline._notes_completed(output))
            result = LecturePipeline(
                object(), type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: (_ for _ in ()).throw(AssertionError("legacy notes must be reused")),
                class_overview_generator=lambda _notes: {"topics": [{"title": "Topic", "overview": "Overview"}]},
                lecture_analyzer=lambda *_args: {"local_events": []},
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
            self.assertEqual(result.notes_status, "success")
            self.assertEqual((output / "notes.md").read_text(encoding="utf-8"), "legacy notes")
            self.assertEqual(json.loads((output / "transcript.json").read_text(encoding="utf-8")), legacy_payload)
            self.assertFalse((output / "notes_status.json").exists())

            (output / "notes_status.json").write_text(
                '{"notes_status": "failed", "notes_error": "sidecar failed"}', encoding="utf-8"
            )
            self.assertEqual(read_notes_status(output), {"notes_status": "failed", "notes_error": "sidecar failed"})
            self.assertFalse(LecturePipeline._notes_completed(output))
            for payload in ('{"notes_status": ["success"]}', '{"notes_status": {"value": "success"}}', '[]'):
                with self.subTest(payload=payload):
                    (output / "notes_status.json").write_text(payload, encoding="utf-8")
                    self.assertEqual(read_notes_status(output), {"notes_status": "not_started", "notes_error": ""})

    def test_creates_timeline_notes_and_reuses_existing_transcript(self):
        class Transcriber:
            def __init__(self):
                self.calls = 0

            def transcribe_replay(self, _resource, output_dir, metadata=None):
                self.calls += 1
                raise AssertionError("cached transcript must be reused")

        class Slides:
            def download(self, _look, _course, _lecture, _output):
                raise AssertionError("cached slides must be reused")

        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            slides = output / "slides"
            slides.mkdir(parents=True)
            (output / "transcript.txt").write_text("第一部分\n第二部分\n", encoding="utf-8")
            (output / "transcript.srt").write_text("1\n00:00:00,000 --> 00:00:10,000\n第一部分\n\n2\n00:00:10,000 --> 00:00:20,000\n第二部分\n", encoding="utf-8")
            (output / "transcript.json").write_text(
                json.dumps({"utterances": [{"start_time": 0, "end_time": 10000, "transcript": "第一部分"}]}),
                encoding="utf-8",
            )
            (slides / "index.json").write_text('{"items": []}', encoding="utf-8")

            result = LecturePipeline(Transcriber(), Slides(), note_generator=lambda **_kwargs: "# 课堂笔记\n\n内容").process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))

            self.assertEqual(result.output_dir, output)
            self.assertTrue(result.timeline_path.exists())
            self.assertIn("00:00", result.timeline_path.read_text(encoding="utf-8"))
            self.assertEqual(result.notes_path.read_text(encoding="utf-8"), "# 课堂笔记\n\n内容\n")

    def test_persists_structured_analysis_with_second_based_segments(self):
        received = {}

        def overview(notes):
            received["notes"] = notes
            return {"topics": [{"title": "链式法则", "overview": "讲解了链式法则。"}]}

        def analyzer(transcript, segments):
            received["transcript"] = transcript
            received["segments"] = segments
            return {
                "local_events": [{
                    "title": "完成作业", "summary": "完成作业", "scope": "class", "category": "action", "deadline": "下周五",
                    "evidence_segment_ids": ["S0001"],
                }],
            }

        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            output.joinpath("transcript.txt").write_text("作业下周五需要完成\n", encoding="utf-8")
            output.joinpath("transcript.json").write_text(
                '{"utterances": [{"start_time": 1500, "end_time": 4250, "transcript": "作业下周五需要完成"}]}',
                encoding="utf-8",
            )

            LecturePipeline(
                transcription_service=object(),
                slide_service=type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: "# 课堂笔记\n\n链式法则的完整推导。",
                class_overview_generator=overview,
                lecture_analyzer=analyzer,
                notification_merger=lambda events, _evidence: {"canonical_events": events},
                notification_coreferencer=lambda candidates: {"groups": [{"group_id": "g1", "member_ids": [candidates[0]["event_id"]], "suggested_title": "完成作业"}]},
                notification_synthesizer=lambda group: {"title": group["topic"], "summary": group["canonical_events"][0]["summary"]},
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
            payload = json.loads(output.joinpath("lecture_analysis.json").read_text(encoding="utf-8"))
            markdown = output.joinpath("notes.md").read_text(encoding="utf-8")

        self.assertEqual(received["transcript"], "作业下周五需要完成")
        self.assertEqual(received["notes"], "# 课堂笔记\n\n链式法则的完整推导。\n")
        self.assertNotIn("作业下周五需要完成", received["notes"])
        self.assertEqual(received["segments"], [{"text": "作业下周五需要完成", "start": 1.5, "end": 4.25, "segment_id": "S0001"}])
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["class_analysis"], {"topics": [{"title": "链式法则", "overview": "讲解了链式法则。"}]})
        self.assertEqual(payload["notifications"][0]["source_time"], {"start": 1.5, "end": 4.25})
        self.assertEqual(payload["notifications"][0]["deadline"], "下周五")
        self.assertEqual(payload["notifications"][0]["evidence_segment_ids"], ["S0001"])
        self.assertEqual(markdown, received["notes"])
        self.assertNotIn("课堂通知与作业提醒", markdown)
        self.assertNotIn("完成作业", markdown)

    def test_optional_analysis_debug_writes_chunk_and_merge_records(self):
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            output.joinpath("transcript.json").write_text(
                '{"utterances": [{"start_time": 0, "end_time": 1000, "transcript": "课堂内容"}]}',
                encoding="utf-8",
            )
            LecturePipeline(
                transcription_service=object(),
                slide_service=type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: "# 课堂笔记",
                class_overview_generator=lambda _notes: {"topics": [{"title": "课堂内容", "overview": "讲解课堂内容。"}]},
                lecture_analyzer=lambda _text, _segments: {"local_events": []},
                analysis_debug=True,
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))

            debug = output / "debug"
            self.assertTrue((debug / "analysis_chunk_001.json").is_file())
            self.assertTrue((debug / "analysis_merge_input.json").is_file())
            self.assertTrue((debug / "analysis_merge_output.json").is_file())
            self.assertTrue((debug / "analysis_notification_finalization.json").is_file())
            self.assertTrue((debug / "analysis_notification_global_input.json").is_file())
            self.assertTrue((debug / "analysis_notification_global_output.json").is_file())

    def test_notification_failure_preserves_successful_overview(self):
        calls = 0

        def analyzer(_transcript, _segments):
            nonlocal calls
            calls += 1
            raise RuntimeError("api_key=secret")

        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            pipeline = LecturePipeline(
                transcription_service=object(),
                slide_service=type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: "# 课堂笔记",
                class_overview_generator=lambda _notes: {"topics": [{"title": "课堂内容", "overview": "课堂内容概述。"}]},
                lecture_analyzer=analyzer,
            )
            result = pipeline.process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
            payload = json.loads(output.joinpath("lecture_analysis.json").read_text(encoding="utf-8"))

        self.assertEqual(calls, 1)
        self.assertEqual(result.analysis_status, "failed")
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(payload["overview_status"], "success")
        self.assertEqual(payload["notifications_status"], "failed")
        self.assertIn("class_analysis", payload)
        self.assertNotIn("notifications", payload)

    def test_both_analysis_branches_fail_without_fabricated_results(self):
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            result = LecturePipeline(
                transcription_service=object(),
                slide_service=type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: "# 课堂笔记",
                class_overview_generator=lambda _notes: {"topics": []},
                lecture_analyzer=lambda *_args: {"notifications": [], "error": "模型服务请求失败"},
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
            payload = json.loads((output / "lecture_analysis.json").read_text(encoding="utf-8"))
        self.assertEqual(result.analysis_status, "failed")
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["overview_status"], "failed")
        self.assertEqual(payload["notifications_status"], "failed")
        self.assertNotIn("class_analysis", payload)
        self.assertNotIn("notifications", payload)
        self.assertEqual(payload["error"], "模型服务请求失败")

    def test_overview_failure_continues_notifications(self):
        notification_calls = []
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            result = LecturePipeline(
                transcription_service=object(),
                slide_service=type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: "# 完整课堂笔记\n\n矩阵乘法的推导",
                class_overview_generator=lambda _notes: {"groups": [{"category": "invented", "points": ["矩阵乘法"]}]},
                class_overview_repairer=lambda _raw, _error: {"groups": [{"category": "invented", "points": ["矩阵乘法"]}]},
                lecture_analyzer=lambda *_args: notification_calls.append(True) or {"local_events": []},
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
            payload = json.loads((output / "lecture_analysis.json").read_text(encoding="utf-8"))

        self.assertEqual(result.notes_status, "success")
        self.assertEqual(result.analysis_status, "failed")
        self.assertEqual(payload["status"], "partial")
        self.assertEqual(payload["overview_status"], "failed")
        self.assertEqual(payload["notifications_status"], "success")
        self.assertEqual(payload["notifications"], [])
        self.assertEqual(notification_calls, [True])

    def test_overview_over_limit_preserves_notifications(self):
        notification_calls = []
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            result = LecturePipeline(
                transcription_service=object(),
                slide_service=type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: "# 完整课堂笔记\n\n关键内容",
                class_overview_generator=lambda _notes: {"topics": [{"title": f"独立主题{i}", "overview": f"独立主题{i}概述。"} for i in range(9)]},
                lecture_analyzer=lambda *_args: notification_calls.append(True) or {"local_events": []},
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))
            payload = json.loads((output / "lecture_analysis.json").read_text(encoding="utf-8"))
            self.assertEqual(result.notes_status, "success")
            self.assertEqual((output / "notes.md").read_text(encoding="utf-8"), "# 完整课堂笔记\n\n关键内容\n")
            self.assertEqual(result.analysis_status, "failed")
            self.assertEqual(payload["status"], "partial")
            self.assertEqual(payload["overview_status"], "failed")
            self.assertEqual(payload["notifications_status"], "success")
        self.assertEqual(notification_calls, [True])

    def test_debug_mode_persists_chunk_and_merge_analysis_traces(self):
        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            LecturePipeline(
                transcription_service=object(),
                slide_service=type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: "# 课堂笔记",
                class_overview_generator=lambda _notes: {"topics": [{"title": "矩阵运算", "overview": "矩阵运算规则。"}]},
                lecture_analyzer=lambda _text, _segments: {"local_events": []},
                analysis_debug=True,
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))

            debug = output / "debug"
            self.assertTrue((debug / "analysis_chunk_001.json").is_file())
            self.assertTrue((debug / "analysis_merge_input.json").is_file())
            self.assertTrue((debug / "analysis_merge_output.json").is_file())
            self.assertTrue((debug / "analysis_notification_finalization.json").is_file())
            self.assertTrue((debug / "analysis_notification_global_input.json").is_file())
            self.assertTrue((debug / "analysis_notification_global_output.json").is_file())

    def test_retries_only_failed_markdown_with_saved_transcript(self):
        calls = {"notes": 0, "overview": 0, "analysis": 0, "transcribe": 0, "slides": 0}

        class Transcriber:
            def transcribe_replay(self, *_args):
                calls["transcribe"] += 1
                raise AssertionError("ASR must not run during LLM retry")

        class Slides:
            def download(self, *_args):
                calls["slides"] += 1
                raise AssertionError("slides must not run during LLM retry")

        def notes(**_kwargs):
            calls["notes"] += 1
            if calls["notes"] == 1:
                raise RuntimeError("provider failed")
            return "# AI 笔记"

        def analysis(_transcript, _segments):
            calls["analysis"] += 1
            return {"local_events": []}

        def overview(_notes):
            calls["overview"] += 1
            return {"topics": [{"title": "分析完成", "overview": "本节分析已完成。"}]}

        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            pipeline = LecturePipeline(Transcriber(), Slides(), note_generator=notes, class_overview_generator=overview, lecture_analyzer=analysis)
            checkpoint = self._checkpoint(output)
            first = pipeline.process(object(), "1", "2", output, resume_transcript=checkpoint)
            second = pipeline.process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))

        self.assertEqual(first.notes_status, "failed")
        self.assertEqual(first.analysis_status, "failed")
        self.assertEqual(second.notes_status, "success")
        self.assertEqual(second.analysis_status, "success")
        self.assertEqual(calls, {"notes": 2, "overview": 1, "analysis": 1, "transcribe": 0, "slides": 1})

    def test_retries_only_failed_analysis_and_ignores_unmarked_notes_file(self):
        calls = {"notes": 0, "overview": 0, "analysis": 0}

        def notes(**_kwargs):
            calls["notes"] += 1
            return "# AI 笔记"

        def analysis(_transcript, _segments):
            calls["analysis"] += 1
            if calls["analysis"] == 1:
                raise RuntimeError("provider failed")
            return {"local_events": []}

        def overview(_notes):
            calls["overview"] += 1
            return {"topics": [{"title": "分析完成", "overview": "本节分析已完成。"}]}

        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            (output / "notes.md").write_text("旧文件不能跳过 LLM", encoding="utf-8")
            pipeline = LecturePipeline(object(), type("Slides", (), {"download": lambda *_args: None})(), note_generator=notes, class_overview_generator=overview, lecture_analyzer=analysis)
            checkpoint = self._checkpoint(output)
            first = pipeline.process(object(), "1", "2", output, resume_transcript=checkpoint)
            second = pipeline.process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))

        self.assertEqual(first.notes_status, "success")
        self.assertEqual(first.analysis_status, "failed")
        self.assertEqual(second.analysis_status, "success")
        self.assertEqual(calls, {"notes": 1, "overview": 1, "analysis": 2})

    def test_retries_historical_fallback_artifacts_as_unsuccessful_llm_results(self):
        calls = {"notes": 0, "overview": 0, "analysis": 0}

        def notes(**_kwargs):
            calls["notes"] += 1
            return "# AI 笔记"

        def analysis(_transcript, _segments):
            calls["analysis"] += 1
            return {"local_events": []}

        def overview(_notes):
            calls["overview"] += 1
            return {"topics": [{"title": "分析完成", "overview": "本节分析已完成。"}]}

        with tempfile.TemporaryDirectory() as workspace:
            output = self._write_transcript(Path(workspace) / "lecture")
            (output / "notes_status.json").write_text('{"notes_status": "fallback"}', encoding="utf-8")
            (output / "notes.md").write_text("旧 fallback", encoding="utf-8")
            (output / "lecture_analysis.json").write_text(
                '{"status": "fallback", "summary": {"source": "fallback"}}', encoding="utf-8"
            )
            result = LecturePipeline(
                object(), type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=notes, class_overview_generator=overview, lecture_analyzer=analysis,
            ).process(object(), "1", "2", output, resume_transcript=self._checkpoint(output))

        self.assertEqual(result.notes_status, "success")
        self.assertEqual(result.analysis_status, "success")
        self.assertEqual(calls, {"notes": 1, "overview": 1, "analysis": 1})


    def test_invalid_transcript_checkpoint_discards_stale_timeline_notes_and_analysis(self):
        import hashlib
        from services.bcut_asr_service import TranscriptArtifacts
        from services.lecture_recovery_service import write_recovery

        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        cases = ("corrupt_json", "foreign_identity", "missing_utterances", "content_replaced")
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as workspace:
                output = Path(workspace) / "lecture"
                output.mkdir(parents=True)
                old_utterances = [{"start_time": 0, "end_time": 5000, "transcript": "旧转写"}]
                old_payload = {**identity, "utterances": old_utterances}
                files = {
                    "transcript.txt": "旧转写",
                    "transcript.srt": "1\n00:00:00,000 --> 00:00:05,000\n旧转写\n",
                    "transcript.json": json.dumps(old_payload, ensure_ascii=False),
                }
                for name, content in files.items():
                    (output / name).write_text(content, encoding="utf-8")
                checkpoint = {
                    key: {"path": name, "bytes": (output / name).stat().st_size,
                          "sha256": hashlib.sha256((output / name).read_bytes()).hexdigest()}
                    for key, name in (("transcript_txt", "transcript.txt"), ("transcript_srt", "transcript.srt"),
                                      ("transcript_json", "transcript.json"))
                }
                write_recovery(output, {
                    "schema_version": 1, "identity": identity, "run_id": "run-1", "audio": None,
                    "remote_task": None, "submission": None, "transcript": checkpoint,
                }, identity, "run-1")
                (output / "timeline.txt").write_text("旧时间线", encoding="utf-8")
                (output / "notes.md").write_text("旧笔记", encoding="utf-8")
                (output / "notes_status.json").write_text('{"notes_status": "success"}', encoding="utf-8")
                (output / "lecture_analysis.json").write_text(json.dumps({
                    "status": "success", "notifications": [],
                    "class_analysis": {"topics": [{"title": "旧", "overview": "旧分析。"}]},
                }, ensure_ascii=False), encoding="utf-8")
                if case == "corrupt_json":
                    (output / "transcript.json").write_text("{bad", encoding="utf-8")
                elif case == "foreign_identity":
                    (output / "transcript.json").write_text(json.dumps({
                        **identity, "account_id": "foreign", "utterances": old_utterances,
                    }, ensure_ascii=False), encoding="utf-8")
                elif case == "missing_utterances":
                    (output / "transcript.json").write_text(json.dumps(identity), encoding="utf-8")
                else:
                    (output / "transcript.txt").write_text("新转写", encoding="utf-8")

                seen = {}
                new_utterances = [{"start_time": 0, "end_time": 6000, "transcript": "新转写"}]

                class Transcriber:
                    def transcribe_replay(self, _resource, output_dir, metadata=None, stage_reporter=None, **kwargs):
                        seen["called"] = True
                        target = Path(output_dir)
                        txt, srt, meta = (target / name for name in ("transcript.txt", "transcript.srt", "transcript.json"))
                        txt.write_text("新转写", encoding="utf-8")
                        srt.write_text("1\n00:00:00,000 --> 00:00:06,000\n新转写\n", encoding="utf-8")
                        meta.write_text(json.dumps({**identity, "utterances": new_utterances}, ensure_ascii=False),
                                        encoding="utf-8")
                        save = kwargs.get("save_recovery")
                        if callable(save):
                            transcript_recovery = {
                                key: {"path": name, "bytes": (target / name).stat().st_size,
                                      "sha256": hashlib.sha256((target / name).read_bytes()).hexdigest()}
                                for key, name in (("transcript_txt", "transcript.txt"),
                                                  ("transcript_srt", "transcript.srt"),
                                                  ("transcript_json", "transcript.json"))
                            }
                            save({**(kwargs.get("recovery") or {}), "transcript": transcript_recovery})
                        return TranscriptArtifacts("新转写", new_utterances, txt, srt, meta)

                notes_seen = []

                def notes(**kwargs):
                    notes_seen.append(kwargs)
                    return "# 新笔记"

                def reporter(_stage_name):
                    pass

                reporter.run_id = "run-1"
                look = type("Look", (), {"get_replay_resource": lambda self, *_args: object()})()
                result = LecturePipeline(
                    Transcriber(), type("Slides", (), {"download": lambda *_args: None})(),
                    note_generator=notes,
                    class_overview_generator=lambda _notes: {"topics": [{"title": "新", "overview": "新分析。"}]},
                    lecture_analyzer=lambda *_args: {"local_events": []}, analysis_debug=False,
                ).process(look, "course", "lecture", output, metadata=identity, stage_reporter=reporter)
                self.assertTrue(seen.get("called"))
                self.assertEqual(result.transcript.text, "新转写")
                self.assertEqual(notes_seen[0]["transcript"], "新转写")
                self.assertIn("新转写", notes_seen[0]["timeline"])
                self.assertNotIn("旧", notes_seen[0]["timeline"])
                self.assertEqual((output / "notes.md").read_text(encoding="utf-8"), "# 新笔记\n")
                self.assertIn("新分析", (output / "lecture_analysis.json").read_text(encoding="utf-8"))
                recovery = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
                self.assertEqual(recovery["transcript"]["transcript_json"]["sha256"],
                                 hashlib.sha256((output / "transcript.json").read_bytes()).hexdigest())


    def test_failed_private_transcript_checkpoint_never_falls_back_to_manifest_sizes(self):
        import hashlib
        from services.bcut_asr_service import TranscriptArtifacts
        from services.lecture_recovery_service import write_recovery

        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            output.mkdir(parents=True)
            utterances = [{"start_time": 0, "end_time": 5000, "transcript": "课堂内容"}]
            (output / "transcript.txt").write_text("课堂内容\n", encoding="utf-8")
            (output / "transcript.srt").write_text("1\n00:00:00,000 --> 00:00:05,000\n课堂内容\n", encoding="utf-8")
            (output / "transcript.json").write_text(
                json.dumps({**identity, "utterances": utterances}, ensure_ascii=False), encoding="utf-8")
            checkpoint = {
                key: {"path": name, "bytes": (output / name).stat().st_size,
                      "sha256": hashlib.sha256((output / name).read_bytes()).hexdigest()}
                for key, name in (("transcript_txt", "transcript.txt"), ("transcript_srt", "transcript.srt"),
                                  ("transcript_json", "transcript.json"))
            }
            write_recovery(output, {
                "schema_version": 1, "identity": identity, "run_id": "run-1", "audio": None,
                "remote_task": None, "submission": None, "transcript": checkpoint,
            }, identity, "run-1")
            (output / "transcript.txt").write_text("XXXXXXXXXXXX\n", encoding="utf-8")
            weak = {key: {"path": entry["path"], "bytes": entry["bytes"]} for key, entry in checkpoint.items()}
            self.assertEqual((output / "transcript.txt").stat().st_size, weak["transcript_txt"]["bytes"])
            (output / "timeline.txt").write_text("旧时间线", encoding="utf-8")
            (output / "notes.md").write_text("旧笔记", encoding="utf-8")
            (output / "notes_status.json").write_text('{"notes_status": "success"}', encoding="utf-8")
            (output / "lecture_analysis.json").write_text('{"status": "success"}', encoding="utf-8")
            seen, notes_seen = [], []
            new_utterances = [{"start_time": 0, "end_time": 6000, "transcript": "新转写"}]

            class Transcriber:
                def transcribe_replay(self, _resource, output_dir, metadata=None, stage_reporter=None, **_kwargs):
                    seen.append(True)
                    target = Path(output_dir)
                    txt, srt, meta = (target / name for name in ("transcript.txt", "transcript.srt", "transcript.json"))
                    txt.write_text("新转写\n", encoding="utf-8")
                    srt.write_text("1\n00:00:00,000 --> 00:00:06,000\n新转写\n", encoding="utf-8")
                    meta.write_text(json.dumps({**identity, "utterances": new_utterances}, ensure_ascii=False),
                                    encoding="utf-8")
                    return TranscriptArtifacts("新转写", new_utterances, txt, srt, meta)

            def notes(**kwargs):
                notes_seen.append(kwargs)
                return "# 新笔记"

            def reporter(_stage_name):
                pass

            reporter.run_id = "run-1"
            look = type("Look", (), {"get_replay_resource": lambda self, *_args: object()})()
            result = LecturePipeline(
                Transcriber(), type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=notes,
                class_overview_generator=lambda _notes: {"topics": [{"title": "新", "overview": "新分析。"}]},
                lecture_analyzer=lambda *_args: {"local_events": []}, analysis_debug=False,
            ).process(look, "course", "lecture", output, metadata=identity, resume_transcript=weak,
                      stage_reporter=reporter)
            self.assertEqual(seen, [True])
            self.assertEqual(result.transcript.text, "新转写")
            self.assertEqual(notes_seen[0]["transcript"], "新转写")
            self.assertNotIn("XXXXXXXXXXXX", notes_seen[0]["timeline"])
            self.assertNotIn("旧", notes_seen[0]["timeline"])
            self.assertEqual((output / "transcript.txt").read_text(encoding="utf-8"), "新转写\n")
            recovery = json.loads((output / "recovery.json").read_text(encoding="utf-8"))
            self.assertIsNone(recovery["transcript"])

    def test_stale_artifact_cleanup_failure_aborts_before_asr(self):
        from unittest.mock import patch

        identity = {"owner_user_id": "owner", "account_id": "account", "course_id": "course", "lecture_id": "lecture"}
        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace) / "lecture"
            output.mkdir(parents=True)
            (output / "timeline.txt").write_text("旧时间线", encoding="utf-8")
            (output / "notes.md").write_text("旧笔记", encoding="utf-8")
            (output / "notes_status.json").write_text('{"notes_status": "success"}', encoding="utf-8")
            (output / "lecture_analysis.json").write_text('{"status": "success"}', encoding="utf-8")
            called = []

            class Transcriber:
                def transcribe_replay(self, *_args, **_kwargs):
                    called.append(True)
                    raise AssertionError("ASR must not run after stale cleanup fails")

            original_unlink = Path.unlink

            def deny_notes(path, *args, **kwargs):
                if path.name == "notes.md":
                    raise PermissionError("locked")
                return original_unlink(path, *args, **kwargs)

            pipeline = LecturePipeline(
                Transcriber(), type("Slides", (), {"download": lambda *_args: None})(),
                note_generator=lambda **_kwargs: "# 新笔记", analysis_debug=False,
            )
            with patch.object(Path, "unlink", deny_notes):
                with self.assertRaises(PermissionError):
                    pipeline.process(object(), "course", "lecture", output, metadata=identity)
            self.assertEqual(called, [])
            self.assertTrue((output / "notes.md").is_file())
            self.assertEqual((output / "notes.md").read_text(encoding="utf-8"), "旧笔记")


if __name__ == "__main__":
    unittest.main()
