"""Read-only note processing and saves through the existing ActionStore contract."""

import hashlib
import json
import re

from flask import g

from services import ai_service
from services.agent_action_service import ActionError
from services.auth_service import current_user_id
from services.note_service import find_user_note, read_notes
from services.note_rewrite_target import TargetError, _blocks, resolve_target, validate_replacement
from services.rewrite_limits import rewrite_limit_message, rewrite_source_too_long
from services.note_explanation_service import ExplanationError, generate_note_explanation


def _ordinal(value):
    value = str(value or '').strip()
    if value in {'last', '-1', '最后'}:
        return -1
    if value.isascii() and value.isdigit():
        return int(value)
    digits = dict(zip('零一二三四五六七八九', range(10)))
    value = value.replace('两', '二')
    if value in digits:
        return digits[value]
    match = re.fullmatch(r'([一二三四五六七八九]?)十([一二三四五六七八九]?)', value)
    if match:
        return digits.get(match[1], 1) * 10 + digits.get(match[2], 0)
    raise NoteProcessingError('范围编号不明确，请使用明确的段落或章节编号', 409, code='NOTE_SCOPE_REQUIRED')


def _rewrite_target(content, args, selection, request):
    """User-local wording is authoritative even if the agent asks for the whole note."""
    if args.get('operation') == 'explain':
        # "Do not rewrite the whole note" is a write prohibition, not a second
        # source to read. Keep the original request intact for generation.
        request = re.sub(r'(?:不要|不用|不必|先别)(?:直接)?(?:修改|改写|编辑|保存|写入|替换|覆盖)[^，。；,;\n]*', '', request)
    paragraphs = re.findall(r'第\s*([\d零一二两三四五六七八九十]+)\s*段', request)
    if re.search(r'最后(?:一)?段|末段', request):
        paragraphs.append('last')
    sections = re.findall(r'第\s*([\d零一二两三四五六七八九十]+)\s*(?:部分|[节章])', request)
    titles = re.findall(r'[“「《"\']([^”」》"\']+)[”」》"\']\s*(?:章节|一节|章|节|标题下)', request)
    titles += re.findall(r'笔记(?:中|里|的)?\s*[“「《"\']([^”」》"\']+)[”」》"\']', request)
    titles += [b['title'] for b in _blocks(content) if b['kind'] == 'heading'
               and b['title'] not in {'笔记', '正文', '内容'} and b['title'] in request]
    # Repeating the same target is not a request for multiple edits/reads.
    paragraphs = list(dict.fromkeys(_ordinal(value) for value in paragraphs))
    sections = list(dict.fromkeys(_ordinal(value) for value in sections))
    titles = list(dict.fromkeys(titles))
    whole = bool(re.search(r'全文|整篇|全部正文', request))
    # Deictic teaching language can refer back to an explicitly named chapter;
    # only an explicit editor selection is an independent competing range.
    selection_request = bool(re.search(r'选中|选区', request) or (
        re.search(r'这段|这一段', request) and not (
            args.get('operation') == 'explain' and (paragraphs or sections or titles or whole))))
    if (len(paragraphs) > 1 or len(sections) > 1 or len(titles) > 1
            or sum(bool(item) for item in (paragraphs, sections or titles, selection_request, whole)) > 1
            or re.search(r'倒数|第[^，。；]{0,8}到第', request)):
        raise NoteProcessingError('请一次指定一个明确的段落、章节或选区', 409, code='NOTE_SCOPE_REQUIRED')
    scope = args.get('scope', 'note')
    params = {}
    if paragraphs:
        scope, params = 'paragraph', {'paragraph_index': _ordinal(paragraphs[0])}
    elif titles:
        scope, params = 'section', {'section_title': titles[0]}
    elif sections:
        scope, params = 'section', {'section_index': _ordinal(sections[0])}
    elif selection_request:
        scope = 'selection'
    elif whole:
        scope = 'note'
    elif scope == 'paragraph':
        # For wording the deterministic recognizer does not understand, do not guess.
        raise NoteProcessingError('请明确指定第几段或最后一段', 409, code='NOTE_SCOPE_REQUIRED')
    elif scope == 'section' or re.search(r'章节|标题下|这[一]?节|这[一]?章', request):
        title = args.get('section_title')
        if not title or title not in request:
            raise NoteProcessingError('请提供唯一的章节标题或明确编号', 409, code='NOTE_SCOPE_REQUIRED')
        scope, params = 'section', {'section_title': title}
    elif re.search(r'(?:第|某|指定|这|那|最后)[^，。；]{0,10}(?:段|节|章)|局部|部分内容', request):
        raise NoteProcessingError('局部改写范围不明确，请指定段落、章节或选区', 409, code='NOTE_SCOPE_REQUIRED')
    try:
        target = resolve_target(content, scope, selection=selection, **params)
        if sections and titles:
            numbered = resolve_target(content, 'section', section_index=sections[0])
            if (target['start'], target['end']) != (numbered['start'], numbered['end']):
                raise NoteProcessingError('章节编号与标题指向不同范围，请明确要讲解或处理哪一节。', 409, code='NOTE_SCOPE_REQUIRED')
        return target
    except TargetError as exc:
        raise NoteProcessingError(str(exc), 409, code=exc.code) from exc


class NoteProcessingError(ActionError):
    def __init__(self, message, status=409, *, code=None):
        super().__init__(message, status)
        self.code = code


def _owned_note(user_id, note_id, *, resolved_note=None):
    if current_user_id() != user_id:
        raise NoteProcessingError("请先登录", 401)
    note = find_user_note([resolved_note] if resolved_note is not None else read_notes(), note_id)
    if not note:
        raise NoteProcessingError("笔记不存在或无权访问", 404, code="NOTE_NOT_FOUND")
    if note.get("source_type") == "look":
        from services.tongji_account_service import AccountNotFoundError, get_tongji_account_service
        try:
            get_tongji_account_service().get_owned_account(user_id, note["source"]["account_id"])
        except (AccountNotFoundError, KeyError, TypeError) as exc:
            raise NoteProcessingError("课堂账号不存在或无权访问", 404, code="NOTE_NOT_FOUND") from exc
    return note


def _fingerprint(note):
    return hashlib.sha256(json.dumps(note, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def validate_note_context(user_id, context):
    if context is None:
        return {}
    if (not isinstance(context, dict) or set(context) - {"note_id", "selection"}
            or not isinstance(context.get("note_id"), str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", context["note_id"])):
        raise NoteProcessingError("当前笔记上下文格式不正确", 400)
    note = _owned_note(user_id, context["note_id"])
    verified = {"note_id": note["id"]}
    selection = context.get("selection")
    if selection is not None:
        if (not isinstance(selection, dict) or set(selection) != {"text", "start", "end"}
                or not isinstance(selection["text"], str) or not selection["text"]):
            raise NoteProcessingError("选区格式不正确", 400)
        start, end = selection['start'], selection['end']
        if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(note['content'])
                or note['content'][start:end] != selection['text']):
            raise NoteProcessingError('选区已失效，请重新选择正文', 409, code='NOTE_SELECTION_REQUIRED')
        verified["selection"] = dict(selection)
    return verified


def process_note(user_id, args):
    context = getattr(g, "agent_note_context", {})
    previous = getattr(g, "agent_explanation_context", None) or {}
    note_id = args.get("note_id") or context.get("note_id") or getattr(g, "agent_note_target", None) or previous.get("note_id")
    if not note_id:
        raise NoteProcessingError("请指定目标笔记或先打开要处理的笔记", 409, code="NOTE_TARGET_REQUIRED")
    note = _owned_note(user_id, note_id)
    content = note["content"]
    operation = args["operation"]
    scope = args.get("scope", "note")
    selection = context.get("selection") if context.get("note_id") == note_id else None
    # A deictic fragment must never silently become a whole-note rewrite.
    fragment = re.search(r"这段|这一段|选中|选区", getattr(g, "agent_user_text", ""))
    previous_text = ""
    request = getattr(g, 'agent_user_text', '')
    explicit_range = args.get('scope') in {'selection', 'paragraph', 'section'} or re.search(
        r'第[^，。；]{0,12}(?:[段章节]|部分)|选中|选区|全文|整篇|全部正文|章节|标题下', request)
    explicit_range = explicit_range or (fragment and selection)
    if operation == 'explain' and previous.get('note_id') == note_id and not explicit_range:
        selection = previous.get('selection')
        source = previous.get('source_text')
        if selection:
            start, end = selection.get('start'), selection.get('end')
            valid = (type(start) is int and type(end) is int and 0 <= start < end <= len(content)
                     and content[start:end] == source == selection.get('text'))
        else:
            valid = source == content
        if not valid:
            raise NoteProcessingError('讲解对应的原文已变化，请重新指定范围。', 409, code='NOTE_CONFLICT')
        previous_text = previous.get('text', '')
    elif operation in {'rewrite', 'explain', 'summarize'}:
        selection = _rewrite_target(content, args, selection, getattr(g, 'agent_user_text', ''))
        source = selection['text'] if selection else content
    elif scope == "selection" or fragment:
        if not selection or content[selection["start"]:selection["end"]] != selection["text"]:
            raise NoteProcessingError("请先在笔记正文中明确选中这段内容", 409, code="NOTE_SELECTION_REQUIRED")
        source = selection["text"]
    else:
        selection, source = None, content
    if not source.strip():
        raise NoteProcessingError("暂无可处理的笔记内容", 400, code="NOTE_EMPTY")
    data = {}
    if operation == "search":
        query = args.get("query", "").strip()
        if not query:
            raise NoteProcessingError("请提供要在当前笔记中搜索的内容", 400, code="NOTE_QUERY_REQUIRED")
        matches = [{"start": m.start(), "end": m.end(), "excerpt": source[max(0, m.start()-60):m.end()+100]}
                   for m in re.finditer(re.escape(query), source, re.I)]
        return {"note_id": note_id, "matches": matches[:20], "total": len(matches),
                "text": "\n".join(m["excerpt"] for m in matches[:20]) or "当前笔记中未找到匹配内容"}
    if operation == "explain":
        try:
            text = generate_note_explanation(source, instructions=str(args.get('instructions') or request),
                                             previous_text=previous_text)
        except ExplanationError as exc:
            raise NoteProcessingError(str(exc), exc.status, code=exc.code) from exc
    elif operation == "summarize":
        data = ai_service.summarize_text(source)
        text = "\n".join([data.get("summary", ""), *["- " + str(p) for p in data.get("main_points", [])],
                           *["待办：" + str(p) for p in data.get("todos", [])]])
    elif operation == "rewrite":
        if rewrite_source_too_long(source):
            raise NoteProcessingError(rewrite_limit_message(), 409, code='NOTE_REWRITE_TOO_LONG')
        contract = ('仅改写提供的目标原文，只输出该范围的新内容，不输出整篇笔记或解释。'
                    '保留原有 Markdown 结构，章节中的子标题原文及层级必须完全保留。'
                    '单段保持单段，部分选区只输出可直接替换的片段。')
        data = ai_service.rewrite_text(source, instructions=contract + '\n用户要求：' + str(args.get('instructions') or getattr(g, 'agent_user_text', ''))[:300])
        text = data["rewritten_content"]
        try:
            validate_replacement(selection, text)
        except TargetError as exc:
            raise NoteProcessingError(str(exc), 502, code='NOTE_REWRITE_INVALID') from exc
    elif operation == "classify":
        from services.auto_classify_service import classify_note_folder_name
        from services.folder_service import read_folders, user_folders
        folders = user_folders(read_folders())
        name, error = classify_note_folder_name({**note, "content": source}, folders)
        data = {"folder_name": name, "folders": [{"id": f["id"], "name": f["name"]} for f in folders if f["name"] == name],
                "fallback_used": error is not None}
        coverage = "依据标题和前 3000 字符推荐。" if len(source) > 3000 else ""
        return {"note_id": note_id, "operation": operation, **data,
                "text": f"建议归入文件夹：{name}。{coverage}尚未移动；请选定已有文件夹后确认移动提案。新文件夹请先在笔记管理中创建。"}
    else:
        raise NoteProcessingError("不支持该笔记处理操作", 400)
    text = str(text).strip()
    if not text or len(text) > (20000 if operation == 'explain' else 6000):
        raise NoteProcessingError("处理结果为空或过长，请缩小范围后重试", 502)
    from services.agent_conversation_service import conversation_store
    result = {"note_id": note_id, "operation": operation, "text": text, "data": data,
              "source_text": source, "selection": selection, "note_hash": _fingerprint(note)}
    result_id = conversation_store.put_note_result(user_id, g.agent_conversation_id, result)
    g.agent_note_last_result = {**result, 'result_id': result_id}
    if operation == "rewrite":
        previews = getattr(g, "agent_rewrite_previews", None)
        if previews is not None:
            previews.append({"result_id": result_id, "note_id": note_id, "text": text,
                             'note_title': note['title'],
                             'source_text': source,
                             'target_label': selection['label'] if selection else '整篇笔记'})
    return {"note_id": note_id, "operation": operation, "result_id": result_id, "text": text,
            "source_text": source if selection else "", "saved": False}
