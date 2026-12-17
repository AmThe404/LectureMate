"""Conversation-bound reply references and thin adapters to confirmed note edits."""
import re

from flask import g

from services.agent_note_service import NoteProcessingError, _fingerprint, _ordinal, _owned_note, _rewrite_target, process_note
from services.note_explanation_service import ExplanationError, generate_note_explanation, infer_note_operation
from services.note_rewrite_target import TargetError, _blocks, resolve_target, validate_edit_replacement


def _store():
    from services.agent_conversation_service import conversation_store
    return getattr(g, 'agent_conversation_store', conversation_store)


def _positive(text):
    return re.sub(r'(?:不要|不用|先别|取消|不必)[^，。；,;]{0,12}(?:保存|写入|追加|覆盖|替换|插入|新增|新建|添加|补充)[^，。；,;]*', '', text)


def edit_mode(text):
    text = _positive(text)
    if re.search(r'替换|覆盖', text):
        return 'replace'
    if re.search(r'插入|(?:补充|加入|放|加|添)[^。；]{0,20}(?:之后|后面|段后|节后)|(?:之后|后面|段后|节后)[^。；]{0,10}(?:补充|加入|插入)', text):
        return 'insert'
    if re.search(r'追加|(?:笔记|正文|文末|末尾)[^。；]{0,8}(?:最后|末尾)|笔记最后|放到最后', text):
        return 'append'
    return None


def _has_write(text):
    return bool(re.search(r'替换|覆盖|插入|追加|保存|写入|添加|新增|新建.*[章节]|放进笔记|加入笔记|补充到|加到|放到.*笔记|放到最后', _positive(text)))


def _history_request(text):
    return bool(re.search(r'刚才|之前|上面|现在|你.*(?:讲|解释)|第[一二三四五六七八九十\d]+次|消息\s*[a-f0-9]{32}', text)
                and re.search(r'讲|解释|例子|回答|内容|版本|消息|那段', text))


def _choose_reply(user_id, text):
    references = _store().reply_references(user_id, g.agent_conversation_id)
    ids = re.findall(r'(?:消息|回答)\s*([a-f0-9]{32})', text)
    if ids:
        if len(ids) != 1:
            raise NoteProcessingError('请一次选择一条回答；如需合并，请先明确内容范围。')
        return _store().get_reply_reference(user_id, g.agent_conversation_id, ids[0])
    if re.search(r'连同|一起|合并', text):
        raise NoteProcessingError('需要保存哪一条完整讲解？请指定第几次讲解；不会自动拼接不同回答。')
    teaching_reference = bool(re.search(r'讲解|解释|讲的', text))
    if teaching_reference:
        explanations = [r for r in references if r.get('kind') == 'explain']
        references = explanations or [r for r in references if r.get('kind') == 'answer']
    if '例子' in text:
        examples = [r for r in references if re.search(r'例子|算例|举例', r.get('request', ''))]
        if examples:
            references = examples
    if not references:
        raise NoteProcessingError('当前会话没有可引用的完整回答，请先讲解或明确选择一条仍可访问的回答。', code='REPLY_REFERENCE_REQUIRED')
    match = re.search(r'第\s*([一二两三四五六七八九十\d]+)\s*次', text)
    if match:
        index = _ordinal(match[1])
        key = 'explanation_sequence' if teaching_reference else 'sequence'
        result = next((r for r in references if r.get(key) == index), None)
        if result is None:
            raise NoteProcessingError('指定的回答版本不存在，请确认第几次讲解。', code='REPLY_REFERENCE_REQUIRED')
        return result
    if re.search(r'刚才|最近|上面|现在|你.*讲的|这段代码|这个代码块', text) or len(references) == 1:
        return references[-1]
    raise NoteProcessingError('之前有多条完整回答，请指定第几次讲解，或选择最近一条。', code='REPLY_REFERENCE_REQUIRED')


def _target(content, text, selection=None):
    # A complete, exact heading in the instruction is authoritative. Never use
    # similarity matching or global text replacement to locate a chapter.
    headings = [b for b in _blocks(content) if b['kind'] == 'heading']
    matches = [b['title'] for b in headings if b['title'] in text]
    if matches:
        if len(matches) != 1:
            raise NoteProcessingError('章节标题不唯一，请指定唯一标题或编号。', code='NOTE_SECTION_AMBIGUOUS')
        return resolve_target(content, 'section', section_title=matches[0])
    if not re.search(r'第[^，。；]{0,12}[段章节]|最后.*段|末段|选中|选区|这段|这一段|全文|整篇|全部正文|[“「《\"\']', text):
        raise NoteProcessingError('请指定要替换或插入的段落编号、唯一章节标题或选区。', code='NOTE_SCOPE_REQUIRED')
    return _rewrite_target(content, {}, selection, text)


def _mentions_target(content, text):
    return bool(re.search(r'第[^，。；]{0,12}(?:[段章节]|部分)|最后.*段|末段|选区|选中|这段|这一段|全文|整篇|全部正文|[“「《\"\']', text)
                or any(b['kind'] == 'heading' and b['title'] in text for b in _blocks(content)))


def prepare_edit(user_id, note_id, text, mode, selection, *, source_id=None):
    note = _owned_note(user_id, note_id)
    if not isinstance(text, str) or not text.strip() or len(text) > 20000:
        raise NoteProcessingError('待写入内容为空或超过 20000 字符，请选择较短的完整回答。')
    validate_edit_replacement(selection, text, mode)
    result = {'note_id': note_id, 'operation': 'edit', 'text': text, 'data': {},
              'selection': selection, 'source_text': selection['text'] if selection else note['content'],
              'note_hash': _fingerprint(note), 'edit_mode': mode, 'source_message_id': source_id}
    if source_id:
        source = _store().get_reply_reference(user_id, g.agent_conversation_id, source_id)
        if source.get('note_id'):
            origin = _owned_note(user_id, source['note_id'])
            if (origin.get('source_type') == note.get('source_type') == 'look'
                    and origin['source']['account_id'] != note['source']['account_id']):
                raise NoteProcessingError('讲解来源与目标属于不同课堂账号，请重新选择当前账号的内容。')
    result_id = _store().put_note_result(user_id, g.agent_conversation_id, result)
    label = selection['label'] if selection else ('笔记末尾' if mode == 'append' else '整篇笔记')
    g.agent_rewrite_previews.append({'result_id': result_id, 'note_id': note_id, 'text': text,
                                    'note_title': note['title'],
                                    'source_text': result['source_text'] if mode == 'replace' else '',
                                    'target_label': label, 'edit_mode': mode})
    return '已准备编辑预览，请核对内容和位置后点击“应用”。'


def _reference_metadata(result, request):
    return {key: result[key] for key in ('note_id', 'selection', 'source_text', 'note_hash') if key in result} | {
        'kind': result.get('operation', 'explain'), 'request': request}


def present_explanation(user_id, draft, request):
    g.agent_reply_reference = {**_reference_metadata(draft, request), 'text': draft['text']}
    try:
        if _has_write(request):
            mode = edit_mode(request)
            if not mode:
                _store().pending_edit(user_id, g.agent_conversation_id, update={
                    'note_id': draft['note_id'], 'note_hash': draft['note_hash'],
                    'selection': draft['selection'], 'bind_next_reply': True})
                return draft['text'] + '\n\n希望替换原文、插入某段之后，还是追加到笔记末尾？'
            target = draft['selection']
            if mode == 'append':
                from services.agent_note_edit_prepare import edit_location
                note = _owned_note(user_id, draft['note_id'])
                mode, target = edit_location(note['content'], request, {'mode': mode})
            prepare_edit(user_id, draft['note_id'], draft['text'], mode, target)
        return draft['text']
    except (NoteProcessingError, TargetError) as exc:
        g.agent_reply_reference = None
        return str(exc)


def handle_note_request(user_id, text, history):
    """Return a safe reply only for an explicit supported edit/teaching request.

    Runs after conversation.begin and normal context validation. A deterministic
    history edit does not ask a model to reproduce content or choose offsets.
    """
    from services.agent_conversation_service import ConversationError
    from services.voice_agent_service import _explicit_note_target
    from services.note_explanation_service import provided_learning_material
    material = provided_learning_material(text)
    if material and not _has_write(material[0]):
        # The input owns this fragment, even when a Note happens to be open.
        # Let the ordinary model turn explain it without touching the Note.
        return None
    store, cid = _store(), g.agent_conversation_id
    pending = store.pending_edit(user_id, cid)
    # A new teaching request owns this turn, including when it explicitly says
    # not to modify the note. Do not let a pending edit consume it as cancellation
    # or a location/source clarification.
    if pending and infer_note_operation(text, has_explanation_context=True) and not _has_write(text):
        store.pending_edit(user_id, cid, clear=True)
        pending = None
    from services.agent_note_edit_prepare import handle_prepared_edit
    prepared = handle_prepared_edit(user_id, text)
    if prepared is not None:
        return prepared
    if pending and re.search(r'取消|算了|先不(?:改|保存|写)', text):
        store.pending_edit(user_id, cid, clear=True)
        return '已取消待处理编辑，笔记未修改。'
    if pending and re.search(r'(?:不要|不用|先别|不必)[^，。；]{0,12}(?:保存|写入|替换|覆盖|插入|追加)', text) and not _has_write(text):
        store.pending_edit(user_id, cid, clear=True)
        pending = None
    continuing = bool(pending and re.search(r'替换|追加|插入|第[^，。；]{0,12}[段章节次]|讲解|解释|版本|标题|消息|整篇|全文', text))
    if pending and not continuing:
        continuing = _explicit_note_target(text, user_id) is not None
    if pending and pending.get('note_id') and not continuing:
        try:
            current_note = _owned_note(user_id, pending['note_id'])
            continuing = any(b['kind'] == 'heading' and b['title'] in text for b in _blocks(current_note['content']))
        except NoteProcessingError:
            store.pending_edit(user_id, cid, clear=True)
            return '目标笔记已不可访问，待处理编辑已失效。'
    historical = _has_write(text) and _history_request(text)
    if historical or continuing:
        if pending and pending.get('expired'):
            return '待处理编辑已过期，请重新指定回答和目标位置。'
        state = dict(pending or {})
        try:
            explicit = _explicit_note_target(text, user_id)
            current = getattr(g, 'agent_note_context', {}).get('note_id')
            note_id = explicit or state.get('note_id') or current or getattr(g, 'agent_note_target', None)
            if state.get('note_id') and current and current != state['note_id'] and not explicit:
                store.pending_edit(user_id, cid, clear=True)
                return '当前笔记已切换，待处理编辑已失效，请重新指定。'
            mode = edit_mode(text) or state.get('mode')
            state['mode'] = mode
            if note_id:
                note = _owned_note(user_id, note_id)
                if state.get('note_id') and state['note_id'] != note_id:
                    state.pop('selection', None)
                fingerprint = _fingerprint(note)
                if state.get('note_hash') and state.get('note_id') == note_id and state['note_hash'] != fingerprint:
                    store.pending_edit(user_id, cid, clear=True)
                    return '笔记内容已变化，待处理编辑已失效，请重新指定目标。'
                state.update(note_id=note_id, note_hash=fingerprint)
                if _mentions_target(note['content'], text) or edit_mode(text):
                    state['location_request'] = text
                if mode in {'replace', 'insert'}:
                    if _mentions_target(note['content'], text):
                        state.pop('selection', None)
                    try:
                        state['selection'] = _target(note['content'], text, getattr(g, 'agent_note_context', {}).get('selection'))
                    except (NoteProcessingError, TargetError):
                        pass  # Ask after resolving the independently supplied source.
            if _history_request(text) or not state.get('source_id'):
                state.pop('source_id', None)
                source = _choose_reply(user_id, text)
                state['source_id'] = source['message_id']
            else:
                source = store.get_reply_reference(user_id, cid, state['source_id'])
            if source.get('note_id'):
                _owned_note(user_id, source['note_id'])  # Re-check source Look account too.
            if not note_id:
                store.pending_edit(user_id, cid, update=state)
                return '要写入哪篇笔记？请先打开目标笔记，或提供唯一标题。'
            if not mode:
                store.pending_edit(user_id, cid, update=state)
                return '希望替换原文、插入某段之后，还是追加到笔记末尾？'
            if mode == 'append':
                from services.agent_note_edit_prepare import edit_location
                mode, selection = edit_location(note['content'], state.get('location_request', text), {'mode': mode})
            else:
                try:
                    selection = _target(note['content'], text, getattr(g, 'agent_note_context', {}).get('selection'))
                    state['selection'] = selection
                except (NoteProcessingError, TargetError) as exc:
                    if state.get('selection') and not _mentions_target(note['content'], text):
                        selection = state['selection']
                    else:
                        store.pending_edit(user_id, cid, update=state)
                        return str(exc)
            answer = prepare_edit(user_id, note_id, source['text'], mode, selection, source_id=source['message_id'])
            store.pending_edit(user_id, cid, clear=True)
            return answer
        except (NoteProcessingError, TargetError, ConversationError) as exc:
            store.pending_edit(user_id, cid, update=state)
            return str(exc)

    references = store.reply_references(user_id, cid)
    explanations = [r for r in references if r.get('kind') == 'explain']
    previous = explanations[-1] if explanations else None
    operation = infer_note_operation(text, has_explanation_context=bool(previous))
    scoped = bool(re.search(r'第[^，。；]{0,12}[段章节]|选中|选区|这段|这一段|全文|整篇|当前笔记|这篇笔记', text))
    followup = bool(previous and re.search(r'再|继续|进一步|这个版本|刚才', text) and operation == 'explain')
    note_id = getattr(g, 'agent_note_target', None)
    # Lesson-referencing questions ("按这节课的讲法解释一下") must be answered
    # from the actual lecture material, not by explaining the question text.
    general_question = not re.search(
        r'笔记|课程|课次|老师|通知|任务|音频|文件夹|搜索|读取|保存|替换|写入|'
        r'这节课|这堂课|本节|课堂|课上', text)
    if operation == 'explain' and not scoped and general_question and (not previous or not previous.get('note_id')):
        try:
            source = previous.get('source_text', previous.get('request', text)) if followup else text
            answer = generate_note_explanation(source, instructions=text, previous_text=previous['text'] if followup else '')
            g.agent_reply_reference = {'kind': 'explain', 'request': text, 'source_text': source}
            return answer
        except ExplanationError as exc:
            from services.agent_feedback_service import error_presentation
            return error_presentation(exc)['message']
    if operation != 'explain' or not (scoped or followup) or not note_id:
        return None
    try:
        if followup and not scoped:
            if previous.get('note_id') and previous['note_id'] != note_id:
                return '当前笔记与上一讲解不同，请明确新的讲解范围。'
            if not previous.get('note_id'):
                return None  # General knowledge follow-up stays in normal chat.
            g.agent_explanation_context = previous
        result = process_note(user_id, {'operation': 'explain', 'note_id': note_id, 'instructions': text})
        draft = g.agent_note_last_result
        return present_explanation(user_id, draft, text)
    except (NoteProcessingError, TargetError) as exc:
        g.agent_reply_reference = None
        return str(exc)
