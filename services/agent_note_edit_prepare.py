"""Prepare content edits; sources and destinations are resolved independently."""
import re

from flask import g

from services.agent_note_service import NoteProcessingError, _ordinal, _owned_note
from services.note_rewrite_target import TargetError, _blocks, resolve_target, section_bounds


def code_blocks(text):
    """Copy complete fenced blocks byte-for-character, including their line endings."""
    lines = text.splitlines(keepends=True)
    blocks, offset, opening, start = [], 0, None, 0
    for line in lines:
        if opening is None:
            match = re.match(r'^ {0,3}(`{3,}|~{3,})[^\r\n]*', line)
            if match:
                opening, start = match[1], offset
        elif re.fullmatch(r' {0,3}' + re.escape(opening[0]) + '{' + str(len(opening)) + r',}[ \t]*\r?\n?', line):
            blocks.append(text[start:offset + len(line)])
            opening = None
        offset += len(line)
    if opening:
        raise NoteProcessingError('引用代码的围栏尚未闭合，请选择一段完整代码。', code='NOTE_EDIT_INVALID')
    return blocks


def edit_location(content, request, args, selection=None):
    """Return a replace range or a zero-width insert anchor, never guessed offsets."""
    request = re.sub(r'第\s*[\d零一二两三四五六七八九十]+\s*(?:个|段)?代码(?:块)?', '代码来源', request)
    scope, mode = args.get('scope', 'note'), args['mode']
    position = args.get('position')
    params = {k: args[k] for k in ('section_title', 'section_index', 'paragraph_index') if k in args}
    number_matches = list(re.finditer(r'第\s*([\d零一二两三四五六七八九十]+)\s*(部分|章|节|段)', request))
    numbers = [m.groups() for m in number_matches]
    titles = re.findall(r'[“「《"]([^”」》"]+)[”」》"]', request)
    titles = [t for t in titles if t in request and any(b['kind'] == 'heading' and b['title'] == t for b in _blocks(content))]
    if not titles:
        titles = list(dict.fromkeys(b['title'] for b in _blocks(content) if b['kind'] == 'heading'
                                   and b['title'] not in {'笔记', '正文', '内容'} and b['title'] in request))
    if len(numbers) > 1 or len(titles) > 1:
        raise NoteProcessingError('目标位置不唯一，请一次指定一个章节或段落。', code='NOTE_EDIT_POSITION_REQUIRED')
    if numbers:
        number, unit = numbers[0]
        scope = 'paragraph' if unit == '段' else 'section'
        params = {'paragraph_index' if scope == 'paragraph' else 'section_index': _ordinal(number)}
    elif titles:
        scope, params = 'section', {'section_title': titles[0]}
    elif re.search(r'选中|选区', request):
        scope, params = 'selection', {}
    elif params:
        raise NoteProcessingError('请在指令中明确目标章节或段落，不能由模型猜测编号。', code='NOTE_EDIT_POSITION_REQUIRED')
    elif re.search(r'章节|标题|第.*(?:[章节段]|部分)|某(?:部分|[章节段])|指定部分|(?:到|在|替换)\s*[“「《"]', request) and not params:
        raise NoteProcessingError('请提供存在且唯一的章节标题或编号。', code='NOTE_EDIT_POSITION_REQUIRED')
    location = request[number_matches[0].end():] if number_matches else request
    if titles:
        location = request[request.index(titles[0]) + len(titles[0]):]
    if position and not re.search(r'前|后|开头|起始|开始处|末尾|最后|结尾', location):
        raise NoteProcessingError('请在指令中明确插入位置。', code='NOTE_EDIT_POSITION_REQUIRED')
    if re.search(r'之前|前面|前插入|前新增|^\s*的?前(?:写入|添加|补充|[。；，]|$)', location):
        position = 'before'
    elif re.search(r'之后|后面|后插入|后新增|^\s*的?后(?:写入|添加|补充|[。；，]|$)', location):
        position = 'after'
    elif re.search(r'开头|起始|开始处', location):
        position = 'start'
    elif re.search(r'末尾|最后|结尾', location):
        position = 'end'
    if mode == 'replace':
        if scope == 'note' and not re.search(r'全文|整篇|全部正文|覆盖.*笔记', request):
            raise NoteProcessingError('请明确要替换的章节、段落或选区；整篇覆盖需要明确说明。', code='NOTE_EDIT_POSITION_REQUIRED')
        return mode, resolve_target(content, scope, selection=selection, **params)
    if scope == 'note':
        if mode != 'append' and position not in {'start', 'end'}:
            raise NoteProcessingError('请明确写入位置：章节/段落前后、章节开头/末尾，或整篇笔记末尾。', code='NOTE_EDIT_POSITION_REQUIRED')
        if mode == 'append' and position not in {None, 'end'}:
            raise NoteProcessingError('整篇追加仅写到笔记末尾；其他位置请使用插入。', code='NOTE_EDIT_POSITION_REQUIRED')
        if position != 'start':
            return 'append', None
        return 'insert', {'start': 0, 'end': 0, 'text': '', 'kind': 'insertion', 'label': '整篇笔记开头'}
    if mode == 'append':
        position = position or 'end'
    if position not in {'before', 'after', 'start', 'end'}:
        raise NoteProcessingError('请明确插入位置：目标之前、之后、开头还是末尾。', code='NOTE_EDIT_POSITION_REQUIRED')
    if scope == 'section':
        section = section_bounds(content, **params)
        at = {'before': section['start'], 'after': section['section_end'],
              'start': section['body_start'], 'end': section['section_end']}[position]
        # End of chapter body precedes its following separator; preserve that separator.
        if position == 'end':
            at = len(content[:at].rstrip())
        level = section['level'] - (position in {'before', 'after'})
        label = f'“{section["title"]}”章节' + {'before': '之前', 'after': '之后', 'start': '内部开头', 'end': '内部末尾'}[position]
    else:
        target = resolve_target(content, scope, selection=selection, **params)
        at = target['start'] if position in {'before', 'start'} else target['end']
        level, label = target.get('heading_level'), target['label'] + ('之前' if position in {'before', 'start'} else '之后')
    anchor = {'start': at, 'end': at, 'text': '', 'kind': 'insertion', 'label': label}
    if level is not None:
        anchor['heading_level'] = level
    return 'insert', anchor


def prepare_note_edit(user_id, args):
    from services.agent_note_edit_service import _choose_reply, _has_write, _store, prepare_edit
    from services.voice_agent_service import _explicit_note_target
    request = getattr(g, 'agent_user_text', '')
    authorization = request.replace(args.get('text', ''), '', 1) if args.get('source') == 'input' and args.get('text') else request
    authorization = re.sub(r'```[\s\S]*?```|~~~[\s\S]*?~~~', '', authorization)
    consultation = re.search(r'怎么|如何|哪些|是否支持|功能介绍|你能|你会', authorization) and not re.search(r'把|将', authorization)
    if not _has_write(authorization) or consultation:
        raise NoteProcessingError('请明确提出插入、追加或替换内容的要求。', code='SAVE_INTENT_REQUIRED')
    if args['mode'] == 'replace' and not re.search(r'替换|覆盖', request):
        raise NoteProcessingError('替换原文需要明确提出替换要求。', code='REPLACE_INTENT_REQUIRED')
    explicit = _explicit_note_target(request, user_id)
    current = getattr(g, 'agent_note_context', {}).get('note_id')
    note_id = explicit or current or getattr(g, 'agent_note_target', None)
    if args.get('note_id'):
        if args['note_id'] != note_id and not re.search(r'(?<![\w-])' + re.escape(args['note_id']) + r'(?![\w-])', request):
            raise NoteProcessingError('请明确指定目标笔记，不能将内容写入另一篇笔记。', code='NOTE_TARGET_REQUIRED')
        note_id = args['note_id']
    if not note_id:
        raise NoteProcessingError('请先打开目标笔记或指定唯一标题。', code='NOTE_TARGET_REQUIRED')
    note = _owned_note(user_id, note_id)
    source_id = None
    if args['source'] == 'input':
        text = args.get('text')
        if not isinstance(text, str) or not text.strip() or text not in request:
            raise NoteProcessingError('请在当前消息中提供要写入的原文；不会自行编造引用内容。', code='REPLY_REFERENCE_REQUIRED')
        instruction = request.replace(text, '', 1)
    else:
        source = _choose_reply(user_id, request)
        if args.get('message_id') and args['message_id'] != source['message_id']:
            # Check ownership as well, without treating a model-chosen ID as user selection.
            _store().get_reply_reference(user_id, g.agent_conversation_id, args['message_id'])
            raise NoteProcessingError('回答引用与用户选择不一致，请明确哪条回答。', code='REPLY_REFERENCE_REQUIRED')
        text, source_id = source['text'], source['message_id']
        args['message_id'] = source_id
        instruction = request
        if args['source'] == 'code' or re.search(r'这段代码|代码块|刚才.*代码', request):
            blocks = code_blocks(text)
            index = args.get('code_index')
            match = re.search(r'第\s*([\d一二两三四五六七八九十]+)\s*(?:个|段)?代码(?:块)?', request)
            if match:
                index = _ordinal(match[1])
            if not blocks:
                raise NoteProcessingError('所引用回答没有完整代码块，请提供代码或指定另一条回答。', code='NOTE_CODE_BLOCK_MISSING')
            if len(blocks) != 1 and not match:
                raise NoteProcessingError(f'所引用回答包含 {len(blocks)} 个代码块，请选择第几个代码块。', code='NOTE_CODE_BLOCK_REQUIRED')
            index = 1 if index is None else index
            if type(index) is not int or not 1 <= index <= len(blocks):
                raise NoteProcessingError('指定代码块不存在，请确认代码块编号。', code='NOTE_CODE_BLOCK_REQUIRED')
            text = blocks[index - 1]
    selection = getattr(g, 'agent_note_context', {}).get('selection') if current == note_id else None
    try:
        from services.agent_note_edit_service import edit_mode
        requested_mode = edit_mode(instruction)
        location_args = {**args, 'mode': requested_mode or args['mode']}
        mode, target = edit_location(note['content'], instruction, location_args, selection)
        message = prepare_edit(user_id, note_id, text, mode, target, source_id=source_id)
    except TargetError as exc:
        raise NoteProcessingError(str(exc), code=exc.code) from exc
    preview = g.agent_rewrite_previews[-1]
    return {'result_id': preview['result_id'], 'note_id': note_id, 'text': text,
            'edit_mode': mode, 'target_label': preview['target_label'], 'saved': False, 'message': message}


def handle_prepared_edit(user_id, text):
    """Deterministic copies do not ask an LLM to retype code or invent a position."""
    from services.agent_note_edit_service import _has_write, _history_request, _store, edit_mode
    from services.agent_conversation_service import ConversationError
    store, cid = _store(), g.agent_conversation_id
    # Read once here so an expired clarification cannot be reused by another path.
    pending = store.pending_edit(user_id, cid) or {}
    if pending.get('expired'):
        return '待处理编辑已过期，请重新指定内容和位置。'
    args = dict(pending.get('prepared_args', {}))
    if args and re.search(r'取消|算了|不要|不用|先别', text):
        store.pending_edit(user_id, cid, clear=True)
        return '已取消待处理编辑，笔记未修改。'
    if args and not _has_write(text) and not re.search(r'第|开头|末尾|最后|之前|之后|标题|消息|代码块|整篇|全文', text):
        current_note = getattr(g, 'agent_note_context', {}).get('note_id')
        if not current_note or not any(b['kind'] == 'heading' and b['title'] in text
                                       for b in _blocks(_owned_note(user_id, current_note)['content'])):
            return None
    literal = re.search(r'(?:以下内容|以下原文|下面内容)[:：]\s*', text)
    code = bool(re.search(r'这段代码|刚才.*代码|上面.*代码|代码块', text))
    positional = bool(re.search(r'第[^，。；]{0,8}部分|开头|[章节段”》」](?:之前|前面)|新增.*[章节]|[章节]后新增', text))
    if not args and re.search(r'怎么|如何|哪些|是否支持|功能介绍|你能|你会', text) and not re.search(r'把|将', text):
        return None
    if not args and not (_has_write(text) and (code or literal or '```' in text or _history_request(text) and positional)):
        return None
    current = getattr(g, 'agent_note_context', {}).get('note_id')
    if args and pending.get('note_id') and current and current != pending['note_id']:
        store.pending_edit(user_id, cid, clear=True)
        return '当前笔记已切换，待处理编辑已失效，请重新指定。'
    if current and pending.get('note_hash'):
        from services.agent_note_service import _fingerprint
        if _fingerprint(_owned_note(user_id, current)) != pending['note_hash']:
            store.pending_edit(user_id, cid, clear=True)
            return '笔记内容已变化，待处理编辑已失效，请重新指定。'
    if not args:
        args = {'source': 'code' if code else 'reply', 'mode': 'insert'}
    if literal:
        args.update(source='input', text=text[literal.end():])
    elif '```' in text:
        blocks = code_blocks(text)
        if len(blocks) == 1:
            args.update(source='input', text=blocks[0])
    args['mode'] = edit_mode(text) or args['mode']
    original_request = g.agent_user_text
    if not _has_write(text):
        g.agent_user_text = pending.get('request', '写入笔记') + '\n' + text
    try:
        result = prepare_note_edit(user_id, args)
        store.pending_edit(user_id, cid, clear=True)
        return result['message']
    except (NoteProcessingError, TargetError, ConversationError) as exc:
        from services.agent_note_service import _fingerprint
        note = _owned_note(user_id, current) if current else None
        store.pending_edit(user_id, cid, update={'prepared_args': args, 'note_id': current,
                                                'request': g.agent_user_text,
                                                'note_hash': _fingerprint(note) if note else None})
        return str(exc)
    finally:
        g.agent_user_text = original_request
