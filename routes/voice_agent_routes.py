import hmac
import json
import secrets
import uuid
from functools import wraps
from time import monotonic

from flask import Blueprint, g, make_response, redirect, request, session

from services.auth_service import current_user_id, login_required_api
from services.agent_conversation_service import ConversationError, conversation_store
from services.agent_action_service import ActionError, action_store
from services.agent_resource_links import links_from_turn
from services.agent_voice_input_service import AgentAudioError, transcribe_agent_audio
from services.agent_audio_service import AudioJobError
from services.agent_page_context import validate_page_context
from services.agent_feedback_service import error_presentation
from services.audio_service import AudioProcessingError
from services.bcut_asr_service import BcutASRError
from services.note_service import find_user_note, read_notes
from services.agent_note_service import NoteProcessingError, validate_note_context, _owned_note
from services.tongji_account_service import TongjiAccountError, get_tongji_account_service
from services.voice_agent_service import AgentError, _ID, _agent_diag, _diag_exception, _lecture_context, _owned_resources, run_voice_agent
from services.agent_course_discovery import (count_only_question, ended_by_other_resource,
                                             exact_follow_result, follow_answer, follow_intent,
                                             follow_target_required, note_delivery_line,
                                             next_context as next_course_context,
                                             present_course_candidates, pure_follow_question,
                                             selection_confirmation, unverified_follow_answer)
from services.look_service import LookError
from services.agent_rate_limiter import RateLimitExceeded, rate_limiter
from utils.config import MAX_AGENT_INPUT_CHARACTERS
from utils.response import api_response


voice_agent_bp = Blueprint("voice_agent", __name__, url_prefix="/api/voice-agent")


@voice_agent_bp.app_context_processor
def agent_runtime_context():
    return {"agent_runtime_id": conversation_store.runtime_id}


def _rate_limited(kind):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            try:
                lease = rate_limiter.acquire(kind, current_user_id(), request.remote_addr)
            except RateLimitExceeded as exc:
                response = make_response(api_response(False, str(exc), {"retry_after": exc.retry_after}, 429))
                response.headers["Retry-After"] = str(exc.retry_after)
                return response
            try:
                return view(*args, **kwargs)
            finally:
                lease.release()
        return wrapped
    return decorator


def _action_csrf():
    if "agent_action_csrf" not in session:
        session["agent_action_csrf"] = secrets.token_urlsafe(32)
    return session["agent_action_csrf"]


def _action_context(changing=False):
    conversation_id = request.headers.get("X-Agent-Conversation-ID", "")
    if not conversation_id or len(conversation_id) > 64 or not _ID.fullmatch(conversation_id):
        raise ActionError("对话标识无效", 404)
    if changing:
        if request.content_length not in (None, 0) or request.args:
            raise ActionError("确认和取消仅接受 action_id，不接受操作参数", 400)
        origin = request.headers.get("Origin")
        if origin and origin.rstrip("/") != request.host_url.rstrip("/"):
            raise ActionError("跨站请求被拒绝", 403)
        if request.headers.get("Sec-Fetch-Site") == "cross-site" or not hmac.compare_digest(
            request.headers.get("X-Agent-CSRF", ""), session.get("agent_action_csrf", "") or "invalid"
        ):
            raise ActionError("缺少有效的操作确认令牌", 403)
    return conversation_id


@voice_agent_bp.get("/actions/<action_id>")
@login_required_api
def action_status(action_id):
    try:
        if not _ID.fullmatch(action_id):
            raise ActionError("操作不存在或无权访问", 404)
        action = action_store.get(current_user_id(), _action_context(), action_id)
    except ActionError as exc:
        return api_response(False, error_presentation(exc)["message"], {"code": exc.code}, exc.status)
    return api_response(True, "操作状态", {"action": action, "action_csrf": _action_csrf()})


@voice_agent_bp.post("/actions/<action_id>/confirm")
@login_required_api
def confirm_action(action_id):
    try:
        if not _ID.fullmatch(action_id):
            raise ActionError("操作不存在或无权访问", 404)
        conversation_id = _action_context(changing=True)
        action = action_store.confirm(current_user_id(), conversation_id, action_id)
    except ActionError as exc:
        return api_response(False, error_presentation(exc)["message"], {"code": exc.code}, exc.status)
    return api_response(True, "操作结果以服务端记录为准", action)


@voice_agent_bp.post("/actions/<action_id>/cancel")
@login_required_api
def cancel_action(action_id):
    try:
        if not _ID.fullmatch(action_id):
            raise ActionError("操作不存在或无权访问", 404)
        action = action_store.cancel(current_user_id(), _action_context(changing=True), action_id)
    except ActionError as exc:
        return api_response(False, error_presentation(exc)["message"], {"code": exc.code}, exc.status)
    return api_response(True, "操作已取消", action)


@voice_agent_bp.post("/note-results/<result_id>/apply")
@login_required_api
def apply_rewrite(result_id):
    try:
        if not _ID.fullmatch(result_id):
            raise ActionError("改写结果不存在或已过期", 404)
        conversation_id = _action_context(changing=True)
        action = action_store.apply_rewrite(current_user_id(), conversation_id, result_id)
    except (ActionError, ConversationError) as exc:
        return api_response(False, error_presentation(exc)["message"], {"code": exc.code}, exc.status)
    return api_response(True, "改写已应用", action)


def _trace_query(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        request_id, started = uuid.uuid4().hex[:12], monotonic()
        g.agent_request_id = request_id
        _agent_diag(request_id, 'api_request_started')
        try:
            response = make_response(view(*args, **kwargs))
        except Exception as exc:
            _agent_diag(request_id, 'api_request_failed', code='AGENT_REQUEST_FAILED',
                        error_type=type(exc).__name__, exception_chain=_diag_exception(exc))
            response = make_response(api_response(False, error_presentation(
                exc, fallback_code='AGENT_REQUEST_FAILED')['message'], {'code': 'AGENT_REQUEST_FAILED'}, 500))
        payload = response.get_json(silent=True)
        if isinstance(payload, dict) and isinstance(payload.get('data'), dict):
            payload['data']['request_id'] = request_id
            response.set_data(json.dumps(payload, ensure_ascii=False))
        response.headers['X-Agent-Request-ID'] = request_id
        _agent_diag(request_id, 'api_request_finished', status=response.status_code,
                    code=(payload or {}).get('data', {}).get('code'),
                    elapsed_ms=round((monotonic() - started) * 1000))
        return response
    return wrapped


@voice_agent_bp.post("/query")
@_trace_query
@login_required_api
@_rate_limited("agent")
def query():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or "text" not in payload or set(payload) - {"text", "conversation_id", "note_context", "page_context"}:
        return api_response(False, "仅接受 text、conversation_id、note_context 和 page_context", {}, 400)
    if not isinstance(payload["text"], str) or not payload["text"].strip() or len(payload["text"]) > MAX_AGENT_INPUT_CHARACTERS:
        return api_response(False, f"指令长度必须在 1 到 {MAX_AGENT_INPUT_CHARACTERS} 字符之间", {}, 400)
    conversation_id = payload.get("conversation_id")
    if conversation_id is not None and (not isinstance(conversation_id, str) or len(conversation_id) > 64):
        return api_response(False, "conversation_id 格式不正确", {}, 400)
    try:
        user_id = current_user_id()
        g.agent_note_context = validate_note_context(user_id, payload.get("note_context"))
        g.agent_page_context = validate_page_context(user_id, payload.get("page_context"))
        g.agent_audio_tasks = []
        g.agent_rewrite_previews = []
        conversation_id, history = conversation_store.begin(user_id, conversation_id)
        reference = conversation_store.lecture_context(user_id, conversation_id) or _lecture_context(history)
        g.agent_lecture_context = reference
        course_reference = conversation_store.course_context(user_id, conversation_id)
        g.agent_course_context = course_reference
        g.agent_course_focus = (course_reference or {}).get('focus')
        g.agent_follow_target = None
        g.agent_course_context_changed = False
        g.agent_course_selection_resolved = False
        g.agent_course_pure_selection = False
        g.agent_public_clarification = False
        g.agent_course_delivery_failed = False
        g.agent_course_account_invalid = False
        g.agent_transcript_context = conversation_store.transcript_context(user_id, conversation_id)
        g.agent_transcript_context_at_entry = conversation_store.transcript_context(user_id, conversation_id)
        g.agent_conversation_store = conversation_store
        g.agent_conversation_id = conversation_id
        g.agent_user_text = payload["text"].strip()
        g.agent_navigation = None
        g.agent_notes_changed = False
        g.agent_candidate_note_ids = []
        turn = None
        answer = None
        displayed = None
        displayed_state = None
        links = []
        completed = False
        count_only = False
        try:
            answer, turn = run_voice_agent(payload["text"], user_id, history=history, return_turn=True)
            count_only = count_only_question(payload["text"])
            invalidated = bool(getattr(g, "agent_course_account_invalid", False)
                               or getattr(g, "agent_course_delivery_failed", False))
            target = getattr(g, "agent_follow_target", None)
            if follow_intent(payload["text"]) == "status" and not invalidated:
                # One verified class is the only identity this answer may use;
                # without it, or without evidence for it, no status is reported.
                # This is settled before any candidate list is printed, so the
                # list the user receives is exactly the list that is stored.
                evidence = exact_follow_result(turn, (target or {}).get("course_id"),
                                               (target or {}).get("account_id"))
                if not target:
                    answer = follow_target_required()
                elif evidence is None:
                    answer = unverified_follow_answer(target["course_id"])
                else:
                    answer = follow_answer(answer, evidence,
                                           pure=pure_follow_question(payload["text"]),
                                           clarified=bool(getattr(g, "agent_public_clarification", False)),
                                           focus=target, text=payload["text"])
            elif (getattr(g, "agent_course_pure_selection", False)
                  and getattr(g, "agent_course_focus", None)):
                # A bare pick is answered by the server with the class it just
                # verified, even if the model also called an unrelated helper.
                answer = selection_confirmation(g.agent_course_focus)
            if not invalidated:
                # A sub-request the tool answered must not vanish because the
                # model left it out or the follow guard dropped its sentence.
                answer = note_delivery_line(answer, turn, payload["text"])
            answer, displayed, displayed_state = present_course_candidates(
                answer, turn,
                selection_resolved=bool(getattr(g, "agent_course_selection_resolved", False)),
                count_only=count_only, suppress=invalidated, text=payload["text"])
            if not invalidated:
                # Printing the list can still remove text; the call is idempotent,
                # so a note answer that was lost comes back with the final answer.
                answer = note_delivery_line(answer, turn, payload["text"])
            for message in reversed(turn or []):
                if message.get("role") == "assistant" and not message.get("tool_calls"):
                    message["content"] = answer
                    break
            links = links_from_turn(turn, user_id, candidate_note_ids=g.agent_candidate_note_ids)
            completed = True
        finally:
            reference = (getattr(g, "agent_lecture_context", None)
                         or _lecture_context(turn or [], initial=reference))
            # State priority: an invalidated account always wins; a failed,
            # interrupted or statistics turn keeps the list the user saw.
            if getattr(g, "agent_course_account_invalid", False):
                course_reference = None
            elif (completed and not getattr(g, "agent_course_delivery_failed", False)
                  and not count_only and getattr(g, "agent_course_context_changed", False)):
                course_reference = next_course_context(
                    course_reference, changed=True,
                    state=getattr(g, "agent_course_context", None),
                    focus=getattr(g, "agent_course_focus", None),
                    delivered=displayed,
                    delivered_state=displayed_state,
                    selected=bool(getattr(g, "agent_course_selection_resolved", False)),
                    ended=ended_by_other_resource(turn or []))
            conversation_store.finish(user_id, conversation_id, turn,
                                      visible_response=(payload["text"].strip(), answer) if answer is not None and turn is None else None,
                                      visible_links=links,
                                      visible_audio_task_id=g.agent_audio_tasks[-1]["task_id"] if g.agent_audio_tasks else None,
                                      reply_reference=getattr(g, 'agent_reply_reference', None),
                                      edit_result_ids=[p['result_id'] for p in g.agent_rewrite_previews],
                                      lecture_context=reference,
                                      course_context=course_reference,
                                      # Only a delivered reply may move the saved read position;
                                      # a failed turn keeps the page the user actually saw.
                                      transcript_context=(getattr(g, 'agent_transcript_context', None) if completed else
                                                          getattr(g, 'agent_transcript_context_at_entry', None) or {}))
    except (AgentError, ConversationError, NoteProcessingError, AudioJobError) as exc:
        # A rejected request keeps the read position the user actually saw.
        g.agent_transcript_context = getattr(g, 'agent_transcript_context_at_entry', None)
        code = ("NOTE_CONTEXT_INVALID" if isinstance(exc, NoteProcessingError) else
                "PAGE_CONTEXT_INVALID" if isinstance(exc, AudioJobError) else getattr(exc, "code", None))
        _agent_diag(g.agent_request_id, 'api_query_rejected', code=code, status=exc.status,
                    error_type=type(exc).__name__, exception_chain=_diag_exception(exc))
        return api_response(False, error_presentation(exc, fallback_code=code)["message"],
                            {"code": code} if code else {}, exc.status)
    except (LookError, TongjiAccountError) as exc:
        # An upstream Look or account failure is not the user's own network, and
        # it arrives before this turn delivered anything: say so and let them retry.
        g.agent_transcript_context = getattr(g, 'agent_transcript_context_at_entry', None)
        from routes.look_routes import account_error_response, look_error_response
        response, status = (look_error_response(exc) if isinstance(exc, LookError)
                            else account_error_response(exc))
        code = ((response.get_json(silent=True) or {}).get('data') or {}).get('code')
        _agent_diag(g.agent_request_id, 'api_query_rejected', code=code, status=status,
                    error_type=type(exc).__name__, exception_chain=_diag_exception(exc))
        return response, status
    return api_response(True, "查询完成", {"conversation_id": conversation_id, "answer": answer,
                                         "links": links, "navigation": g.agent_navigation,
                                         "audio_tasks": g.agent_audio_tasks,
                                         "notes_changed": g.agent_notes_changed,
                                         "rewrite_previews": g.agent_rewrite_previews,
                                         **conversation_store.history_status(user_id, conversation_id),
                                         "action_csrf": _action_csrf(),
                                         "actions": action_store.list_conversation(user_id, conversation_id)})


@voice_agent_bp.delete("/conversations/<conversation_id>")
@login_required_api
def delete_conversation(conversation_id):
    try:
        _messages, processing = conversation_store.snapshot(current_user_id(), conversation_id)
        if processing:
            raise ConversationError("对话正在处理上一条消息", 409)
        action_store.cancel_conversation(current_user_id(), conversation_id)
        conversation_store.delete(current_user_id(), conversation_id)
    except (ConversationError, ActionError) as exc:
        return api_response(False, str(exc), {}, exc.status)
    return api_response(True, "对话已删除")


@voice_agent_bp.post("/conversations")
@login_required_api
def create_conversation():
    try:
        conversation_id = conversation_store.create(current_user_id())
    except ConversationError as exc:
        return api_response(False, str(exc), {}, exc.status)
    return api_response(True, "对话已创建", {"conversation_id": conversation_id})


@voice_agent_bp.get("/conversations/<conversation_id>")
@login_required_api
def conversation_messages(conversation_id):
    try:
        messages, processing = conversation_store.snapshot(current_user_id(), conversation_id)
        actions = action_store.list_conversation(current_user_id(), conversation_id)
    except (ConversationError, ActionError) as exc:
        return api_response(False, str(exc), {}, exc.status)
    return api_response(True, "对话记录", {"conversation_id": conversation_id,
                                         "messages": messages, "processing": processing,
                                         **conversation_store.history_status(current_user_id(), conversation_id),
                                         "actions": actions,
                                         "action_csrf": _action_csrf()})


@voice_agent_bp.post("/conversations/<conversation_id>/events")
@login_required_api
def record_display_event(conversation_id):
    # Uses the application's global same-origin/CSRF guard. This endpoint cannot
    # invoke tools or add content to model history.
    payload = request.get_json(silent=True)
    if (not isinstance(payload, dict) or set(payload) - {"event_id", "content", "action_id", "uncertain", "query_revision"}
            or not isinstance(payload.get("uncertain", False), bool)
            or ("query_revision" in payload and (type(payload["query_revision"]) is not int or payload["query_revision"] < 0))
            or not isinstance(payload.get("event_id"), str) or not 1 <= len(payload["event_id"]) <= 100
            or not _ID.fullmatch(payload["event_id"])
            or not isinstance(payload.get("content"), str) or len(payload["content"]) > 4000
            or (payload.get("action_id") is not None and (
                not isinstance(payload["action_id"], str) or not _ID.fullmatch(payload["action_id"])))):
        return api_response(False, "操作结果格式无效", {}, 400)
    try:
        if payload.get("action_id"):
            action_store.get(current_user_id(), conversation_id, payload["action_id"])
        event = conversation_store.record_event(current_user_id(), conversation_id,
            payload["event_id"], payload["content"], payload.get("action_id"), payload.get("uncertain", False), payload.get("query_revision"))
    except (ConversationError, ActionError) as exc:
        return api_response(False, str(exc), {}, exc.status)
    return api_response(True, "操作结果已记录", event)


@voice_agent_bp.post("/transcribe")
@login_required_api
@_rate_limited("asr")
def transcribe_recording():
    try:
        transcript = transcribe_agent_audio(request.files.get("audio"))
    except AgentAudioError as exc:
        return api_response(False, str(exc), {}, 400)
    except ValueError:
        return api_response(False, "录音无有效语音，请重试", {}, 400)
    except (AudioProcessingError, BcutASRError):
        return api_response(False, "语音识别暂不可用，请重试或输入文字", {}, 503)
    return api_response(True, "识别完成，请确认文字后再发送", {"transcript": transcript})


@voice_agent_bp.get("/resources/note/<note_id>")
@login_required_api
def open_note(note_id):
    note = find_user_note(read_notes(), note_id) if _ID.fullmatch(note_id) else None
    if not note:
        return api_response(False, "资源不存在或无权访问", {}, 404)
    try:
        _owned_note(current_user_id(), note_id, resolved_note=note)
    except NoteProcessingError as exc:
        return api_response(False, str(exc), {}, exc.status)
    return redirect(f"/notes/{note_id}")


@voice_agent_bp.get("/resources/course/<course_id>")
@login_required_api
def open_course(course_id):
    account_id = request.args.get("account_id", "")
    lecture_id = request.args.get("lecture_id")
    if (not _ID.fullmatch(course_id) or not _ID.fullmatch(account_id)
            or lecture_id is not None and not _ID.fullmatch(lecture_id)):
        return api_response(False, "资源不存在或无权访问", {}, 404)
    try:
        manager = get_tongji_account_service()
        if manager.get_active_account(current_user_id())["id"] != account_id:
            raise ValueError("not active")
        _owned_resources(current_user_id(), account_id, course_id, lecture_id)
    except Exception:
        return api_response(False, "资源不存在或无权访问", {}, 404)
    return redirect(f"/look/courses/{course_id}")
