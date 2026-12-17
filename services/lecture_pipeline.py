"""Minimal orchestration of Look replay artifacts into a lesson directory."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

from services.bcut_asr_service import TranscriptArtifacts
from services.lecture_analysis_service import AnalysisSchemaError, analyze_lecture, build_class_overview, canonicalize_class_analysis
from services.lecture_manifest_service import processing_operation
from services.slide_service import SlideService
from services.storage_service import atomic_write_json, atomic_write_text
from services.processing_diagnostics import ProcessingFailure, log_processing_event, processing_error


@dataclass(frozen=True)
class LecturePipelineResult:
    output_dir: Path
    transcript: TranscriptArtifacts
    slides_index_path: Path | None
    timeline_path: Path
    notes_path: Path
    slide_status: str = "skipped_no_slides"
    slide_count: int = 0
    notes_status: str = "not_started"
    analysis_status: str = "not_started"
    error: dict | None = None

    @property
    def llm_completed(self):
        return self.notes_status == "success" and self.analysis_status == "success"

    @property
    def failed_stage(self):
        return "notes" if self.notes_status != "success" else "analysis"


class LecturePipeline:
    def __init__(self, transcription_service, slide_service=None, note_generator=None, lecture_analyzer=None, lecture_analysis_repairer=None, notification_merger=None, notification_merger_repairer=None, analysis_debug=None, notification_synthesizer=None, notification_coreferencer=None, class_overview_generator=None, class_overview_repairer=None):
        self.transcription_service = transcription_service
        self.slide_service = slide_service or SlideService()
        self.note_generator = note_generator or generate_markdown_notes
        self.lecture_analyzer = lecture_analyzer or extract_structured_notification_events
        self.lecture_analysis_repairer = lecture_analysis_repairer or repair_local_notification_events
        self.class_overview_generator = class_overview_generator or generate_structured_class_overview
        self.class_overview_repairer = class_overview_repairer or repair_structured_class_overview
        self.notification_merger = notification_merger or merge_structured_notification_events
        self.notification_merger_repairer = notification_merger_repairer or repair_merged_notification_events
        self.notification_synthesizer = notification_synthesizer or synthesize_structured_notifications
        self.notification_coreferencer = notification_coreferencer or cluster_structured_notifications
        self.analysis_debug = _analysis_debug_enabled() if analysis_debug is None else bool(analysis_debug)

    def process(self, look_service, course_id, lecture_id, output_dir, metadata=None, resume_transcript=False, stage_reporter=None, operation="process"):
        operation = processing_operation(operation)
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        transcript = self._existing_transcript(output, False if operation == "reprocess" else resume_transcript)
        if operation == "regenerate" and transcript is None:
            raise RuntimeError("Cannot regenerate without a verified transcript checkpoint")
        if transcript is None:
            if stage_reporter:
                stage_reporter("replay")
            resource = look_service.get_replay_resource(course_id, lecture_id)
            transcript_metadata = {"course_id": str(course_id), "lecture_id": str(lecture_id)}
            transcript_metadata.update({str(key): str(value) for key, value in (metadata or {}).items() if value is not None})
            transcript = self.transcription_service.transcribe_replay(resource, output, transcript_metadata, stage_reporter=stage_reporter)
        timeline_path = output / "timeline.txt"
        if operation == "regenerate" and not timeline_path.is_file():
            raise RuntimeError("Cannot regenerate without a saved timeline")
        if not timeline_path.exists():
            if stage_reporter:
                stage_reporter("timeline")
            atomic_write_text(timeline_path, generate_timeline(transcript.srt_path.read_text(encoding="utf-8")))
        slides_dir = output / "slides"
        slides_index = slides_dir / "index.json"
        slides, slide_status = self._slides(slides_index)
        persisted_slide_status = self._persisted_slide_status(slides_dir)
        if persisted_slide_status:
            slide_status = persisted_slide_status
        if operation != "regenerate" and slide_status != "completed" and not slides_index.is_file() and persisted_slide_status not in {"skipped_no_slides", "failed"}:
            try:
                if stage_reporter:
                    stage_reporter("slides")
                downloaded_index = self.slide_service.download(look_service, course_id, lecture_id, slides_dir)
                slides_index = Path(downloaded_index) if downloaded_index else slides_index
                slides, slide_status = self._slides(slides_index)
                if not slides:
                    slide_status = "skipped_no_slides"
            except Exception:
                slides, slide_status = [], "failed"
            self._write_slide_status(slides_dir, slide_status, len(slides))
        notes_path = output / "notes.md"
        failure = None
        if not self._notes_completed(output):
            try:
                if stage_reporter:
                    stage_reporter("notes")
                log_processing_event("notes_generation_start")
                notes = self.note_generator(transcript=transcript.text, timeline=timeline_path.read_text(encoding="utf-8"))
                log_processing_event("notes_generation_returned")
                if not isinstance(notes, str) or not notes.strip():
                    raise ValueError("Notes generator returned empty Markdown")
                atomic_write_text(notes_path, notes.strip() + "\n")
                self._write_notes_status(output, "success")
            except Exception as exc:
                log_processing_event("notes_generation_exception", stage="notes", error=exc)
                failure = processing_error(exc, "notes")
                self._write_notes_status(output, "failed", failure["message"])
        analysis_path = output / "lecture_analysis.json"
        if self._notes_completed(output) and not self._analysis_completed(analysis_path):
            if stage_reporter:
                stage_reporter("analysis")
            analysis_payload = self._run_analysis(
                notes_path.read_text(encoding="utf-8"), transcript,
                analysis_path,
                debug_hook=_analysis_debug_writer(output) if self.analysis_debug else None,
            )
            atomic_write_json(analysis_path, analysis_payload)
            failure = analysis_payload.get("failure")
        result = LecturePipelineResult(
            output, transcript, slides_index if slides_index.is_file() else None, timeline_path, notes_path,
            slide_status, len(slides), self._notes_status(output), self._analysis_status(analysis_path), failure,
        )
        log_processing_event("pipeline_result", notes_status=result.notes_status, analysis_status=result.analysis_status)
        return result

    @staticmethod
    def _slides(index_path):
        if not index_path.is_file():
            return [], "skipped_no_slides"
        try:
            items = json.loads(index_path.read_text(encoding="utf-8")).get("items", [])
        except (OSError, json.JSONDecodeError, AttributeError):
            return [], "failed"
        items = [item for item in items if isinstance(item, dict) and item.get("filename")]
        return items, "completed" if items else "skipped_no_slides"

    def _run_analysis(self, notes_markdown, transcript, analysis_path, debug_hook=None):
        """Run independent analysis branches and retain successful branch results for retry."""
        try:
            previous = json.loads(analysis_path.read_text(encoding="utf-8")) if analysis_path.is_file() else {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            previous = {}
        overview_status = previous.get("overview_status")
        notifications_status = previous.get("notifications_status")
        class_analysis = previous.get("class_analysis") if overview_status == "success" else None
        notifications = previous.get("notifications") if notifications_status == "success" else None
        overview_error = previous.get("overview_error") if overview_status == "failed" else None
        notifications_error = previous.get("notifications_error") if notifications_status == "failed" else None
        failure = None

        if overview_status != "success":
            try:
                class_analysis = build_class_overview(notes_markdown, self.class_overview_generator, self.class_overview_repairer)
                overview_status, overview_error = "success", None
            except Exception as exc:
                log_processing_event("overview_exception", stage="analysis", error=exc)
                failure = processing_error(exc, "analysis")
                class_analysis, overview_status, overview_error = None, "failed", failure["message"]
        if notifications_status != "success":
            try:
                notification_result = analyze_lecture(
                    transcript.text,
                    _analysis_segments(transcript.utterances),
                    analyzer=self.lecture_analyzer,
                    repairer=self.lecture_analysis_repairer,
                    notification_merger=self.notification_merger,
                    notification_merger_repairer=self.notification_merger_repairer,
                    debug_hook=debug_hook,
                    notification_coreferencer=self.notification_coreferencer,
                    notification_synthesizer=self.notification_synthesizer,
                )
                if notification_result.get("error"):
                    raise ProcessingFailure(notification_result["failure"])
                notifications, notifications_status, notifications_error = notification_result["notifications"], "success", None
            except Exception as exc:
                log_processing_event("notifications_exception", stage="analysis", error=exc)
                failure = processing_error(exc, "analysis")
                notifications, notifications_status, notifications_error = None, "failed", failure["message"]

        successful = overview_status == "success" and notifications_status == "success"
        if successful:
            return {"status": "success", "class_analysis": class_analysis, "notifications": notifications}
        payload = {
            "status": "partial" if overview_status == "success" or notifications_status == "success" else "failed",
            "overview_status": overview_status,
            "notifications_status": notifications_status,
        }
        if class_analysis is not None:
            payload["class_analysis"] = class_analysis
        if notifications is not None:
            payload["notifications"] = notifications
        if overview_error:
            payload["overview_error"] = overview_error
        if notifications_error:
            payload["notifications_error"] = notifications_error
        if not successful:
            payload["error"] = "课堂分析部分失败" if payload["status"] == "partial" else "模型服务请求失败"
            payload["failure"] = failure
        return payload

    @staticmethod
    def _write_slide_status(slides_dir, status, count):
        slides_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(slides_dir / "status.json", {"status": status, "count": count})

    @staticmethod
    def _persisted_slide_status(slides_dir):
        status_path = slides_dir / "status.json"
        if not status_path.is_file():
            return None
        try:
            status = json.loads(status_path.read_text(encoding="utf-8")).get("status")
        except (OSError, json.JSONDecodeError, AttributeError):
            return "failed"
        return status if status in {"skipped_no_slides", "failed"} else None

    @staticmethod
    def _existing_transcript(output, checkpoint=False):
        if checkpoint is False:
            return None
        txt, srt, metadata = output / "transcript.txt", output / "transcript.srt", output / "transcript.json"
        if not (txt.exists() and srt.exists() and metadata.exists()):
            return None
        expected = {
            "transcript_txt": txt,
            "transcript_srt": srt,
            "transcript_json": metadata,
        }
        if any(
            not isinstance(checkpoint.get(key), dict)
            or checkpoint[key].get("path") != path.name
            or checkpoint[key].get("bytes") != path.stat().st_size
            for key, path in expected.items()
        ):
            return None
        try:
            payload = json.loads(metadata.read_text(encoding="utf-8"))
            utterances = payload.get("utterances") or []
        except (OSError, json.JSONDecodeError):
            utterances = []
        return TranscriptArtifacts(txt.read_text(encoding="utf-8").strip(), utterances, txt, srt, metadata)

    @staticmethod
    def _write_notes_status(output, status, error=""):
        metadata_path = Path(output) / "transcript.json"
        try:
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        payload["notes_status"] = status
        if error:
            payload["notes_error"] = error
        else:
            payload.pop("notes_error", None)
        atomic_write_json(metadata_path, payload)

    @staticmethod
    def _notes_status(output):
        metadata_path = Path(output) / "transcript.json"
        try:
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return "not_started"
        return payload.get("notes_status") if payload.get("notes_status") in {"success", "failed"} else "not_started"

    @classmethod
    def _notes_completed(cls, output):
        path = Path(output) / "notes.md"
        if cls._notes_status(output) != "success" or not path.is_file():
            return False
        try:
            return bool(path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError):
            return False

    @staticmethod
    def _analysis_status(path):
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return "not_started"
        class_analysis = payload.get("class_analysis") if isinstance(payload, dict) else None
        try:
            canonicalize_class_analysis(class_analysis)
            valid_class_analysis = True
        except AnalysisSchemaError:
            valid_class_analysis = False
        if (
            payload.get("status") == "success"
            and valid_class_analysis
            and isinstance(payload.get("notifications"), list)
        ):
            return "success"
        return "failed" if isinstance(payload, dict) and payload.get("status") in {"partial", "failed"} else "not_started"

    @classmethod
    def _analysis_completed(cls, path):
        return cls._analysis_status(path) == "success"


def generate_timeline(srt_content, interval_seconds=300):
    blocks = re.split(r"\n\s*\n", srt_content.strip())
    rows = []
    for block in blocks:
        lines = block.splitlines()
        if len(lines) < 3 or " --> " not in lines[1]:
            continue
        match = re.fullmatch(r"(\d\d):(\d\d):(\d\d),\d{3} --> (\d\d):(\d\d):(\d\d),\d{3}", lines[1].strip())
        if not match:
            continue
        values = [int(value) for value in match.groups()]
        start = values[0] * 3600 + values[1] * 60 + values[2]
        end = values[3] * 3600 + values[4] * 60 + values[5]
        text = " ".join(line.strip() for line in lines[2:] if line.strip())
        if text and end > start:
            rows.append((start, end, text))
    if not rows:
        return ""
    start, final_end = 0, rows[-1][1]
    timeline = []
    while start < final_end:
        end = min(final_end, start + interval_seconds)
        excerpt = next((text for row_start, _row_end, text in rows if row_start >= start and row_start < end), rows[-1][2])
        rows_in_window = [text for row_start, _row_end, text in rows if row_start >= start and row_start < end]
        description = " ".join(rows_in_window)[:80] or excerpt[:80]
        timeline.append((start, end, description))
        start = end
    return "\n".join(f"{_clock(start)}-{_clock(end)}：{text}" for start, end, text in timeline) + "\n"


def _clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def generate_markdown_notes(*, transcript, timeline):
    """Generate notes through the configured LLM service."""
    from services.llm.business import generate_lecture_notes
    return generate_lecture_notes(transcript, timeline)


def _analysis_segments(utterances):
    segments = []
    for utterance in utterances or []:
        if not isinstance(utterance, dict):
            continue
        text = str(utterance.get("transcript") or "").strip()
        try:
            start = float(utterance.get("start_time")) / 1000
            end = float(utterance.get("end_time")) / 1000
        except (TypeError, ValueError):
            continue
        if text and end >= start:
            segments.append({"text": text, "start": start, "end": end})
    return segments


def extract_structured_notification_events(transcript, segments):
    from services.llm.business import extract_lecture_notification_events
    return extract_lecture_notification_events(transcript, segments)


def repair_local_notification_events(raw_result, error):
    from services.llm.business import repair_local_notification_events as repair
    return repair(raw_result, error)


def generate_structured_class_overview(notes_markdown):
    from services.llm.business import generate_class_overview
    return generate_class_overview(notes_markdown)


def repair_structured_class_overview(raw_result, error):
    from services.llm.business import repair_class_overview
    return repair_class_overview(raw_result, error)


def merge_structured_notification_events(local_events, evidence):
    from services.llm.business import merge_lecture_notification_events
    return merge_lecture_notification_events(local_events, evidence)


def repair_merged_notification_events(raw_result, error, local_events, evidence):
    from services.llm.business import repair_merged_notification_events
    return repair_merged_notification_events(raw_result, error, local_events, evidence)


def synthesize_structured_notifications(groups):
    from services.llm.business import synthesize_lecture_notifications
    return synthesize_lecture_notifications(groups)


def cluster_structured_notifications(events):
    from services.llm.business import cluster_lecture_notification_events
    return cluster_lecture_notification_events(events)


NOTIFICATION_SECTION_START = "<!-- lecturemate:notifications:start -->"
NOTIFICATION_SECTION_END = "<!-- lecturemate:notifications:end -->"


def render_notification_section(markdown, notifications):
    """Replace only the generated marker range; never touch user-authored headings."""
    base = str(markdown or "").rstrip()
    start, end = base.find(NOTIFICATION_SECTION_START), base.find(NOTIFICATION_SECTION_END)
    if start >= 0 and end >= start:
        base = (base[:start] + base[end + len(NOTIFICATION_SECTION_END):]).rstrip()
    events = [item for item in notifications if isinstance(item, dict) and item.get("scope") == "class" and item.get("title")]
    if not events:
        return base + "\n"
    lines = [NOTIFICATION_SECTION_START, "## 课堂通知与作业提醒", ""]
    labels = (("summary", ""), ("action", "需要你做："), ("channel", "渠道："), ("identifier", "标识："), ("deadline", "截止时间："), ("constraint", "要求："), ("consequence", "说明："), ("uncertainty", "不确定性："))
    for event in events:
        lines.append(f"### {event['title']}")
        for field, label in labels:
            value = str(event.get(field) or "").strip()
            if value:
                lines.append(f"{label}{value}")
        lines.append("")
    lines.append(NOTIFICATION_SECTION_END)
    return base + "\n\n" + "\n".join(lines) + "\n"


def _analysis_debug_enabled():
    return os.getenv("LECTURE_ANALYSIS_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}


def _analysis_debug_writer(output):
    debug_dir = Path(output) / "debug"

    def write(event, payload):
        debug_dir.mkdir(parents=True, exist_ok=True)
        if event == "chunk":
            filename = f"analysis_chunk_{int(payload['index']):03d}.json"
        elif event == "merge_input":
            filename = "analysis_merge_input.json"
        elif event == "notification_finalization":
            filename = "analysis_notification_finalization.json"
        elif event == "notification_global_input":
            filename = "analysis_notification_global_input.json"
        elif event == "notification_global_output":
            filename = "analysis_notification_global_output.json"
        else:
            filename = "analysis_merge_output.json"
        atomic_write_json(debug_dir / filename, payload)

    return write
