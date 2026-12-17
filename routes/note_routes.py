import io
import json
import re
import zipfile

from flask import Blueprint, current_app, request, send_file

from services.ai_service import LLMServiceError, generate_metadata
from services.auth_service import current_user_id, login_required_api
from services.auto_classify_service import auto_classify_unclassified_notes, classify_note_to_folder
from services.export_service import (
    create_docx_export,
    create_pdf_export,
    create_txt_export,
    safe_export_filename,
    send_export_file,
    temporary_export_path,
)
from services.note_service import (
    delete_look_note,
    delete_manual_note,
    find_user_note,
    load_note_slides,
    load_note_timeline,
    load_note_transcript,
    normalize_note,
    notes_filtered_by_folder,
    read_legacy_note,
    read_note_summaries,
    read_notes,
    resolve_note_audio,
    serialize_note_summary,
    user_notes,
    _note_mutation_lock,
    ManualNoteDeleteError,
    LookNoteDeleteError,
    check_note_revision, commit_note_changes, create_note, note_revision, update_note,
)
from services.one_click_note_service import first_audio_filename, first_text, save_one_click_note
from services.lecture_analysis_service import analyze_lecture, build_class_overview
from services.llm.business import (
    cluster_lecture_notification_events,
    merge_lecture_notification_events,
    extract_lecture_notification_events,
    generate_class_overview,
    repair_class_overview,
    repair_local_notification_events,
    repair_merged_notification_events,
    synthesize_lecture_notifications,
)
from services.lecture_manifest_service import ManifestValidationError, generation_dir, read_manifest
from services.lecture_processing_service import LectureProcessingService
from routes.look_routes import new_account_output_dir
from services.rewrite_service import generate_rewrite, replace_note_content_with_rewrite
from services.search_service import search_notes_by_keyword
from services.transcribe_service import (
    AudioDurationError,
    save_uploaded_audio,
    transcribe_existing_audio,
    transcribe_uploaded_file,
)
from services.bcut_asr_service import BcutASRError
from utils.config import MAX_AUDIO_DURATION_SECONDS
from utils.file_utils import AudioConversionError, allowed_file, delete_audio_file, delete_output_artifacts
from utils.file_utils import output_audio_url_for
from utils.response import api_response


note_bp = Blueprint("notes", __name__, url_prefix="/api/notes")


@note_bp.after_request
def note_response_revision(response):
    """Expose revision metadata beside the canonical Note, not inside it."""
    body = response.get_json(silent=True) if response.is_json else None
    data = (body or {}).get("data")
    note = data.get("note") if isinstance(data, dict) and isinstance(data.get("note"), dict) else data
    if response.status_code < 300 and isinstance(note, dict) and note.get("id") and "content" in note:
        response.set_etag(note_revision(note))
    return response


def _course_export_name(note):
    source = note["source"]
    course = str(source.get("course_name") or "课程")
    lecture = str(source.get("lecture_name") or source.get("lecture_sequence_label") or source["lecture_id"])
    parts = []
    for value in (course, lecture):
        clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", value)
        parts.append(clean.strip(" ._")[:60].rstrip(" ._") or "课程")
    return "_".join(parts)


def _course_export(note):
    source = note.get("source") or {}
    if note.get("source_type") != "look" or not all(source.get(key) for key in ("account_id", "course_id", "lecture_id")):
        return api_response(False, "当前笔记没有可导出的完整课程资料。", {"code": "NO_ACTIVE_RESULT"}, 409)
    identity = {"owner_user_id": str(note["user_id"]), "account_id": str(source["account_id"]),
                "course_id": str(source["course_id"]), "lecture_id": str(source["lecture_id"])}
    root = new_account_output_dir(note["user_id"], source["account_id"], source["course_id"], source["lecture_id"])
    try:
        manifest = read_manifest(root, identity)
    except ManifestValidationError:
        return api_response(False, "处理状态无效或身份不一致，无法导出课程资料。", {"code": "IDENTITY_MISMATCH"}, 409)
    active = (manifest or {}).get("active_result") or {}
    if not active:
        return api_response(False, "当前笔记没有可导出的完整课程资料。", {"code": "NO_ACTIVE_RESULT"}, 409)
    if active.get("note_id") != note["id"]:
        return api_response(False, "处理结果身份不一致，无法导出课程资料。", {"code": "IDENTITY_MISMATCH"}, 409)

    generation = generation_dir(root, active["run_id"])
    names = {"notes": "notes.md", "transcript_txt": "transcript.txt", "transcript_srt": "transcript.srt",
             "transcript_json": "transcript.json", "timeline": "timeline.txt", "analysis": "lecture_analysis.json"}
    artifacts = active.get("artifacts") or {}
    try:
        if any(not isinstance(artifacts.get(key), dict) or artifacts[key].get("path") != filename
               or not isinstance(artifacts[key].get("bytes"), int) or artifacts[key]["bytes"] <= 0
               for key, filename in names.items()):
            raise RuntimeError("Incomplete artifact metadata")
        if "slides_index" in artifacts and artifacts["slides_index"].get("path") != "slides/index.json":
            raise RuntimeError("Invalid slide index metadata")
        LectureProcessingService._validate_artifacts(generation, identity, artifacts)
        slide_paths = LectureProcessingService._regeneration_inputs(generation, identity, artifacts)
        if any(re.search(r'[\\:*?"<>|\x00-\x1f]', path) or path.endswith((".", " "))
               for path in slide_paths if path.startswith("slides/")):
            raise RuntimeError("Unsafe slide filename")
        json.loads((generation / "lecture_analysis.json").read_text(encoding="utf-8"))
        selected = [*names.values(), *(path for path in slide_paths if path.startswith("slides/") and path != "slides/status.json")]
        archive = io.BytesIO()
        folder = _course_export_name(note)
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zip_file:
            for relative in selected:
                zip_file.write(generation / relative, f"{folder}/{relative}")
        archive.seek(0)
    except (RuntimeError, ManifestValidationError, OSError, ValueError, TypeError, UnicodeError):
        return api_response(False, "部分课程资料已丢失，无法完成导出。", {"code": "ARTIFACT_MISSING"}, 410)
    return send_file(archive, mimetype="application/zip", as_attachment=True, download_name=f"{folder}.zip")


def note_detail_payload(note):
    payload = normalize_note(note)
    payload["audio"] = resolve_note_audio(note)
    legacy_note = read_legacy_note(note.get("id")) or note
    if note.get("source_type") == "look":
        payload["timeline"] = load_note_timeline(note, legacy_note)
        payload["slides"] = load_note_slides(note, legacy_note)
    return payload


@note_bp.route("/search")
@login_required_api
def search_notes():
    keyword = request.args.get("q", "").strip().lower()
    folder_id = request.args.get("folder_id")
    source_type = request.args.get("source_type", "").strip().lower()
    try:
        notes = user_notes(read_notes())
        notes, folder_error = notes_filtered_by_folder(notes, folder_id)
    except ValueError as exc:
        return api_response(False, str(exc), {}, 500)
    if folder_error:
        return api_response(False, folder_error, {}, 404)

    if not keyword:
        if source_type:
            notes = [note for note in notes if note.get("source_type", "manual") == source_type]
        return api_response(True, "搜索关键词为空，返回当前范围全部笔记", [serialize_note_summary(note) for note in notes])

    matched = search_notes_by_keyword(keyword, folder_id=folder_id)
    if source_type:
        matched = [note for note in matched if note.get("source_type", "manual") == source_type]
    message = "搜索成功" if matched else "未找到匹配笔记"
    return api_response(True, message, [serialize_note_summary(note) for note in matched])


@note_bp.route("", methods=["GET", "POST"])
@login_required_api
def notes_collection():
    if request.method == "GET":
        try:
            notes = read_note_summaries()
        except ValueError as exc:
            return api_response(False, str(exc), {}, 500)
        folder_id = request.args.get("folder_id")
        source_type = request.args.get("source_type", "").strip().lower()
        current_notes = user_notes(notes)
        try:
            filtered_notes, folder_error = notes_filtered_by_folder(current_notes, folder_id)
        except ValueError as exc:
            return api_response(False, str(exc), {}, 500)
        if folder_error:
            return api_response(False, folder_error, {}, 404)
        if source_type:
            filtered_notes = [note for note in filtered_notes if note.get("source_type", "manual") == source_type]
        return api_response(True, "获取笔记列表成功", [serialize_note_summary(note) for note in filtered_notes])

    try:
        notes = read_notes()
    except ValueError as exc:
        return api_response(False, str(exc), {}, 500)

    note, error = create_note(request.get_json(silent=True) or {})
    if error:
        return api_response(False, error, {}, 400)

    return api_response(True, "笔记创建成功", note, 201)


@note_bp.route("/generate-metadata", methods=["POST"])
@login_required_api
def generate_note_metadata_api():
    payload = request.get_json(silent=True) or {}
    content = str(payload.get("content") or "").strip()
    if not content:
        return api_response(False, "笔记正文不能为空", None, 400)

    try:
        metadata = generate_metadata(content)
    except LLMServiceError as exc:
        return api_response(False, str(exc), None, exc.status_code)

    return api_response(True, "标题和标签生成成功", metadata)


@note_bp.route("/<note_id>/analyze", methods=["POST"])
@login_required_api
def analyze_note_lecture(note_id):
    try:
        notes = read_notes()
    except ValueError as exc:
        return api_response(False, str(exc), {}, 500)

    note = find_user_note(notes, note_id)
    if not note:
        return api_response(False, "未找到该笔记", {}, 404)
    if note.get("source_type") == "look":
        return api_response(False, "课堂分析由当前处理结果提供，请重新生成课程笔记", {"code": "LOOK_ANALYSIS_GENERATED"}, 409)
    notes_markdown = note.get("content")
    if note.get("content_origin") != "generated" or not isinstance(notes_markdown, str) or not notes_markdown.strip():
        return api_response(False, "请先生成课堂笔记", {"code": "NOTES_REQUIRED"}, 409)

    transcript_data = load_note_transcript(note, read_legacy_note(note_id) or note)
    transcript = str(transcript_data["transcript"] or "").strip()
    if not transcript:
        return api_response(False, "课堂转写不能为空", {}, 400)

    existing_analysis = note.get("analysis") if isinstance(note.get("analysis"), dict) else {}
    try:
        class_analysis = build_class_overview(notes_markdown, generate_class_overview, repair_class_overview)
        overview_error = None
    except Exception:
        class_analysis = existing_analysis.get("class_analysis") if isinstance(existing_analysis.get("class_analysis"), dict) else {}
        overview_error = "模型服务请求失败"
    notifications = analyze_lecture(
        transcript,
        transcript_data["transcript_segments"],
        analyzer=extract_lecture_notification_events,
        repairer=repair_local_notification_events,
        notification_merger=merge_lecture_notification_events,
        notification_merger_repairer=repair_merged_notification_events,
        notification_coreferencer=cluster_lecture_notification_events,
        notification_synthesizer=synthesize_lecture_notifications,
    )
    notifications_error = "模型服务请求失败" if notifications.get("error") else None
    notification_values = notifications.get("notifications") if not notifications_error else existing_analysis.get("notifications")
    stored_analysis = {}
    if not overview_error or isinstance(existing_analysis.get("class_analysis"), dict):
        stored_analysis["class_analysis"] = class_analysis
    if not notifications_error or isinstance(existing_analysis.get("notifications"), list):
        stored_analysis["notifications"] = notification_values if isinstance(notification_values, list) else []
    analysis = {
        "class_analysis": stored_analysis.get("class_analysis"),
        "notifications": stored_analysis.get("notifications"),
    }
    updated_note = dict(note)
    if stored_analysis:
        updated_note = commit_note_changes(note_id, note_revision(note), {"analysis": stored_analysis})

    if overview_error or notifications_error:
        return api_response(False, "课堂分析部分失败", {
            "code": "ANALYSIS_PARTIAL" if not (overview_error and notifications_error) else "ANALYSIS_FAILED",
            "note": updated_note,
            **analysis,
            "overview_error": overview_error,
            "notifications_error": notifications_error,
        }, 502)
    return api_response(True, "课堂分析完成", {"note": updated_note, **analysis})


def one_click_payload():
    if request.is_json:
        payload = request.get_json(silent=True) or {}
    else:
        payload = request.form.to_dict()

    context = payload.get("context")
    if isinstance(context, dict):
        merged = dict(context)
        merged.update({key: value for key, value in payload.items() if key != "context"})
        return merged
    return payload


def one_click_audio_file():
    return (
        request.files.get("audio")
        or request.files.get("audio_file")
        or request.files.get("file")
    )


@note_bp.route("/one-click-save", methods=["POST"])
@login_required_api
def one_click_save_note():
    payload = one_click_payload()
    audio = one_click_audio_file()
    transcription = None

    try:
        if audio and audio.filename:
            if not allowed_file(audio.filename):
                return api_response(False, "仅支持 mp3、wav、m4a、webm、ogg、mp4、aac、flac 格式", {}, 400)
            if first_text(payload):
                transcription = save_uploaded_audio(audio, user_id=current_user_id())
            else:
                transcription = transcribe_uploaded_file(
                    audio,
                    user_id=current_user_id(),
                )
        elif not first_text(payload) and first_audio_filename(payload):
            transcription = transcribe_existing_audio(
                first_audio_filename(payload),
                user_id=current_user_id(),
            )
    except AudioDurationError as exc:
        return api_response(False, str(exc), {"code": "AUDIO_TOO_LONG", "max_duration": MAX_AUDIO_DURATION_SECONDS}, 400)
    except ValueError as exc:
        return api_response(False, str(exc), {}, 400)
    except AudioConversionError as exc:
        return api_response(False, str(exc), {}, 500)
    except BcutASRError as exc:
        return api_response(False, str(exc) or "转写服务暂不可用", {"code": "TRANSCRIPTION_UNAVAILABLE"}, 503)

    result = save_one_click_note(payload, transcription=transcription)
    return api_response(
        result["success"],
        result["message"],
        result.get("data", {}),
        result.get("status_code", 200 if result["success"] else 400),
    )


@note_bp.route("/auto-classify", methods=["POST"])
@login_required_api
def auto_classify_notes():
    try:
        data = auto_classify_unclassified_notes()
    except ValueError as exc:
        return api_response(False, str(exc), {}, 500)

    message = f"已完成 {data.get('classified_count', 0)} 条未分类笔记的自动分类"
    return api_response(True, message, data)


@note_bp.route("/<note_id>/classify", methods=["POST"])
@login_required_api
def classify_single_note(note_id):
    data, error = classify_note_to_folder(note_id, expected=request.headers.get("If-Match", ""))
    if error:
        return api_response(False, error, {}, 404)
    return api_response(True, data.get("toast") or "笔记分类完成", data)


@note_bp.route("/rewrite", methods=["POST"])
@login_required_api
def rewrite_note_content():
    payload = request.get_json(silent=True) or {}
    if payload.get("note_id"):
        payload["expected_revision"] = request.headers.get("If-Match", "")
    result = generate_rewrite(payload)
    return api_response(
        result["success"],
        result["message"],
        result.get("data", {}),
        result.get("status_code", 200 if result["success"] else 400),
    )


@note_bp.route("/<note_id>/rewrite/replace", methods=["POST"])
@login_required_api
def replace_rewrite_content(note_id):
    payload = request.get_json(silent=True) or {}
    result = replace_note_content_with_rewrite(note_id, payload.get("rewritten_content") or payload.get("content"),
                                               expected=request.headers.get("If-Match", ""))
    return api_response(
        result["success"],
        result["message"],
        result.get("data", {}),
        result.get("status_code", 200 if result["success"] else 400),
    )


@note_bp.route("/<note_id>/export")
@login_required_api
def export_note(note_id):
    export_format = request.args.get("format", "txt").strip().lower()
    if export_format == "word":
        export_format = "docx"
    if export_format not in {"txt", "pdf", "docx", "zip"}:
        return api_response(False, "不支持的导出格式，仅支持 txt、pdf、docx、zip", {}, 400)

    try:
        notes = read_notes()
    except ValueError as exc:
        return api_response(False, str(exc), {}, 500)

    note = find_user_note(notes, note_id)
    if not note:
        return api_response(False, "未找到该笔记", {}, 404)

    if export_format == "zip":
        return _course_export(note)

    download_name = safe_export_filename(note.get("title"), export_format)
    output_path = temporary_export_path(export_format)

    try:
        if export_format == "txt":
            create_txt_export(note, output_path)
        elif export_format == "pdf":
            create_pdf_export(note, output_path)
        else:
            create_docx_export(note, output_path)
    except RuntimeError as exc:
        output_path.unlink(missing_ok=True)
        current_app.logger.exception("Export dependency error for note %s", note_id)
        return api_response(False, str(exc), {}, 500)
    except Exception:
        output_path.unlink(missing_ok=True)
        current_app.logger.exception("Failed to export note %s as %s", note_id, export_format)
        return api_response(False, "导出失败，请稍后重试", {}, 500)

    return send_export_file(output_path, download_name)


@note_bp.route("/<note_id>", methods=["GET", "PUT", "DELETE"])
@login_required_api
def note_detail(note_id):
    try:
        notes = read_notes()
    except ValueError as exc:
        return api_response(False, str(exc), {}, 500)

    note = find_user_note(notes, note_id)
    if not note:
        return api_response(False, "未找到该笔记", {}, 404)

    if request.method == "GET":
        return api_response(True, "获取笔记详情成功", note_detail_payload(note))

    check_note_revision(note, request.headers.get("If-Match"))

    if request.method == "DELETE":
        if note.get("source_type") == "look":
            try:
                result = delete_look_note(current_user_id(), note_id, expected_revision=request.headers.get("If-Match"))
            except LookNoteDeleteError as exc:
                return api_response(False, str(exc), {}, exc.status)
            return api_response(True, "笔记删除成功", result or {})
        if note.get("source_type") != "look":
            try:
                delete_manual_note(current_user_id(), note_id, expected_revision=request.headers.get("If-Match"))
            except ManualNoteDeleteError as exc:
                return api_response(False, str(exc), {}, exc.status)
            return api_response(True, "笔记删除成功", {})

    with _note_mutation_lock:
        notes = read_notes()
        note = find_user_note(notes, note_id)
        if not note:
            return api_response(False, "未找到该笔记", {}, 404)
        check_note_revision(note, request.headers.get("If-Match"))
        updated_note, error = update_note(note_id, request.get_json(silent=True) or {}, request.headers.get("If-Match"))
        if error:
            return api_response(False, error, {}, 400)

        return api_response(True, "笔记更新成功", updated_note)


@note_bp.route("/<note_id>/transcript")
@login_required_api
def note_transcript(note_id):
    try:
        note = find_user_note(read_notes(), note_id)
    except ValueError as exc:
        return api_response(False, str(exc), {}, 500)
    if not note:
        return api_response(False, "未找到该笔记", {}, 404)
    if note.get("source_type") != "look":
        return api_response(False, "该笔记没有延迟加载的课堂转写", {}, 404)

    transcript_data = load_note_transcript(note, read_legacy_note(note_id) or note)
    segments = transcript_data["transcript_segments"]
    legacy_note = read_legacy_note(note_id) or note
    artifacts = note.get("artifacts") or {}
    duration = max((float(segment.get("end") or 0) for segment in segments if isinstance(segment, dict)), default=0)
    return api_response(True, "获取原始转写成功", {
        "transcript": transcript_data["transcript"],
        "duration_seconds": duration,
        "segment_count": len(segments),
        "transcript_txt_url": output_audio_url_for(artifacts.get("transcript_txt") or legacy_note.get("transcript_txt") or ""),
        "transcript_srt_url": output_audio_url_for(artifacts.get("transcript_srt") or legacy_note.get("transcript_srt") or ""),
    })
