"""Conservative Markdown source ranges for confirmed note rewrites.

Paragraphs are top-level prose blocks, with soft line breaks kept together.
Containers and opaque blocks are deliberately excluded. Offsets use Unicode
code points, the same unit as Python slicing, never rendered-text matching.
"""

import re


class TargetError(ValueError):
    def __init__(self, message, code='NOTE_SCOPE_REQUIRED'):
        super().__init__(message)
        self.code = code


_ATX = re.compile(r'^ {0,3}(#{1,6})(?:[ \t]+|$)(.*)$')
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
_LIST = re.compile(r'^ {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]+')
_RULE = re.compile(r'^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$')
_SETEXT = re.compile(r'^ {0,3}(=+|-+)[ \t]*$')
_TABLE = re.compile(r'^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$')
_NUMBERED_TITLE = re.compile(r'^([零一二三四五六七八九十\d]+)[、．][ \t]*(\S[^。！？；\n]{0,79})$')


def _clean_title(title):
    title = title.strip()
    if title.startswith('**') and title.endswith('**'):
        title = title[2:-2].strip()
    return title


def _heading_number(title):
    match = _NUMBERED_TITLE.fullmatch(_clean_title(title))
    if not match:
        return None
    value = match[1]
    if value.isascii() and value.isdigit():
        return int(value)
    digits = dict(zip('零一二三四五六七八九', range(10)))
    if value in digits:
        return digits[value]
    match = re.fullmatch(r'([一二三四五六七八九]?)十([一二三四五六七八九]?)', value)
    if match:
        return digits.get(match[1], 1) * 10 + digits.get(match[2], 0)
    return None


def _blocks(content, *, require_closed=False):
    """Return prose and heading source spans; everything else stays opaque."""
    lines = content.splitlines(keepends=True)
    offsets, position = [], 0
    for line in lines:
        offsets.append(position)
        position += len(line)
    blocks, paragraph = [], []
    container = None
    blank = False
    fence = None
    math = None
    html = None
    table = False

    def span(first, last, kind, **extra):
        start, end = offsets[first], offsets[last] + len(lines[last])
        text = content[start:end]
        left, right = len(text) - len(text.lstrip()), len(text.rstrip())
        blocks.append({'start': start + left, 'end': start + right, 'kind': kind, **extra})

    def flush():
        if paragraph:
            span(paragraph[0], paragraph[-1], 'paragraph')
            paragraph.clear()

    for i, full in enumerate(lines):
        line = full.rstrip('\r\n')
        stripped = line.strip()
        if fence:
            if re.fullmatch(r' {0,3}' + re.escape(fence[0]) + '{' + str(fence[1]) + r',}[ \t]*', line):
                fence = None
            continue
        if math:
            if math in stripped:
                math = None
            continue
        if html:
            if html == 'blank':
                if not stripped:
                    html = None
            elif html in line.lower():
                html = None
            continue
        if not stripped:
            flush()
            blank = True
            table = False
            continue
        if container == 'list' and re.match(r'^ {2,}|^\t', line):
            # Nested headings/fences are list content, never top-level targets.
            blank = False
            continue
        match = _FENCE.match(line)
        if match:
            flush()
            fence = (match[1][0], len(match[1]))
            container = None
            continue
        if stripped.startswith(('$$', '\\[')):
            flush()
            close = '$$' if stripped.startswith('$$') else '\\]'
            if close not in stripped[2:]:
                math = close
            container = None
            continue
        if stripped.startswith('<'):
            flush()
            tag = re.match(r'<(script|pre|style|textarea)(?:\s|>|$)', stripped, re.I)
            close = ('</' + tag[1].lower() + '>' if tag else
                     ('-->' if stripped.startswith('<!--') else ('?>' if stripped.startswith('<?') else 'blank')))
            if close == 'blank' or close not in stripped:
                html = close
            container = None
            continue
        heading = _ATX.match(line)
        if heading:
            flush()
            title = _clean_title(re.sub(r'[ \t]+#+[ \t]*$', '', heading[2]))
            span(i, i, 'heading', level=len(heading[1]), title=title,
                 body_start=offsets[i] + len(full))
            container = None
            blank = False
            continue
        setext = _SETEXT.match(line)
        if setext and paragraph:
            first = paragraph[0]
            title = ' '.join(lines[j].strip() for j in paragraph)
            paragraph.clear()
            span(first, i, 'heading', level=1 if setext[1][0] == '=' else 2,
                 title=title, body_start=offsets[i] + len(full))
            blank = False
            continue
        if _RULE.match(line):
            flush()
            container = None
            continue
        if _LIST.match(line) or re.match(r'^ {0,3}>', line):
            flush()
            container = 'list' if _LIST.match(line) else 'quote'
            blank = False
            continue
        if re.match(r'^(?: {4}|\t)', line) or (container == 'list' and re.match(r'^ {2,}', line)):
            if paragraph and not container:
                paragraph.append(i)  # Indentation cannot interrupt an open prose paragraph.
                continue
            flush()
            container = container or 'indent'
            blank = False
            continue
        if container and not blank:
            continue  # Lazy continuation of a list/blockquote, not standalone prose.
        container = None
        # Only a standalone, short numbered title is a chapter. Opaque blocks,
        # list continuations and ordinary prose have already been excluded.
        title = _clean_title(stripped)
        if _NUMBERED_TITLE.fullmatch(title) and (i == 0 or not lines[i - 1].strip()):
            flush()
            span(i, i, 'heading', level=2, title=title, body_start=offsets[i] + len(full))
            blank = False
            continue
        if re.match(r'^ {0,3}\[[^\]]+\]:', line):
            flush()
            container = 'reference'
            blank = False
            continue
        if _TABLE.match(line) and paragraph:
            paragraph.clear()
            table = True
            continue
        if table:
            continue
        paragraph.append(i)
        blank = False
    flush()
    if require_closed and (fence or math or html not in (None, 'blank')):
        raise TargetError('改写结果含未闭合的 Markdown 块，请重新生成')
    return blocks


def _target(content, start, end, kind, label):
    # Preserve surrounding whitespace and line separators outside the replacement.
    source = content[start:end]
    left = len(source) - len(source.lstrip())
    end = start + len(source.rstrip())
    start += left
    if start >= end:
        raise TargetError('目标内容为空，请选择有正文的范围')
    return {'start': start, 'end': end, 'text': content[start:end], 'kind': kind, 'label': label}


def _index(value, count, label, *, last=False):
    if type(value) is not int or (value != -1 or not last) and not 1 <= value <= count:
        raise TargetError(f'{label}不存在，请确认笔记中的目标范围', 'NOTE_RANGE_NOT_FOUND')
    return count - 1 if value == -1 else value - 1


def section_bounds(content, *, section_title=None, section_index=None):
    """Resolve a chapter at its own hierarchy, including all child sections."""
    headings = [b for b in _blocks(content) if b['kind'] == 'heading']
    if not headings:
        raise TargetError('当前笔记没有章节标题', 'NOTE_RANGE_NOT_FOUND')
    if section_title:
        matches = [b for b in headings if b['title'] == _clean_title(section_title)]
    else:
        level = min(b['level'] for b in headings)
        if sum(b['level'] == level for b in headings) == 1 and headings[0]['level'] == level:
            level = min((b['level'] for b in headings if b['level'] > level), default=level)
        chapters = [b for b in headings if b['level'] == level]
        numbered = [b for b in chapters if _heading_number(b['title']) is not None]
        matches = ([b for b in numbered if _heading_number(b['title']) == section_index] if numbered
                   else [chapters[_index(section_index, len(chapters), '指定章节')]])
    if len(matches) != 1:
        raise TargetError('章节不存在或不唯一，请指定唯一章节标题',
                          'NOTE_SECTION_AMBIGUOUS' if matches else 'NOTE_RANGE_NOT_FOUND')
    heading = matches[0]
    end = next((b['start'] for b in headings if b['start'] > heading['start'] and b['level'] <= heading['level']), len(content))
    return {**heading, 'section_end': end}


def resolve_target(content, scope, *, paragraph_index=None, section_title=None, section_index=None, selection=None):
    if scope == 'note':
        return None
    blocks = _blocks(content)
    paragraphs = [block for block in blocks if block['kind'] == 'paragraph']
    if scope == 'paragraph':
        index = _index(paragraph_index, len(paragraphs), '指定段落', last=True)
        if not paragraphs:
            raise TargetError('笔记中没有可改写的普通正文段落')
        block = paragraphs[index]
        target = _target(content, block['start'], block['end'], scope, f'第 {index + 1} 段')
        preceding = [item for item in blocks if item['kind'] == 'heading' and item['start'] < block['start']]
        if preceding:
            target['heading_level'] = preceding[-1]['level']
        return target
    if scope == 'section':
        heading = section_bounds(content, section_title=section_title, section_index=section_index)
        end = heading['section_end']
        target = _target(content, heading['body_start'], end, scope, f'“{heading["title"]}”章节')
        target['heading_level'] = heading['level']
        return target
    if scope == 'selection':
        if not isinstance(selection, dict):
            raise TargetError('请先在笔记编辑器中选中要改写的文字')
        start, end, text = (selection.get(key) for key in ('start', 'end', 'text'))
        if (type(start) is not int or type(end) is not int or not isinstance(text, str)
                or not 0 <= start < end <= len(content) or content[start:end] != text):
            raise TargetError('选区已变化，请重新选择并生成改写')
        covered = [block for block in paragraphs if block['start'] < end and block['end'] > start]
        if not covered or start < covered[0]['start'] or end > covered[-1]['end']:
            raise TargetError('该选区涉及复杂 Markdown，请只选择普通正文段落', 'NOTE_SELECTION_UNSUPPORTED')
        for left, right in zip(covered, covered[1:]):
            if content[left['end']:right['start']].strip():
                raise TargetError('该选区跨越 Markdown 结构，请只选择普通正文段落', 'NOTE_SELECTION_UNSUPPORTED')
        # Partial inline syntax selections cannot be safely rewritten as prose.
        for block in covered:
            prose = content[block['start']:block['end']]
            if re.search(r'[`*_\[\]<>$\\]', prose) and (start > block['start'] or end < block['end']):
                raise TargetError('选区含部分 Markdown 标记，请选择完整段落或纯文本', 'NOTE_SELECTION_UNSUPPORTED')
        target = {'start': start, 'end': end, 'text': text, 'kind': scope, 'label': '选中内容',
                  'plain_only': start > covered[0]['start'] or end < covered[-1]['end']}
        preceding = [item for item in blocks if item['kind'] == 'heading' and item['start'] < start]
        if preceding:
            target['heading_level'] = preceding[-1]['level']
        return target
    raise TargetError('改写范围不明确，请指定段落、选区、章节或整篇笔记')


def validate_replacement(target, new_text):
    if not isinstance(new_text, str) or not new_text.strip():
        raise TargetError('改写结果为空，请重新生成')
    if target is None:
        return
    before, after = _blocks(target['text']), _blocks(new_text, require_closed=True)
    if target.get('plain_only') and re.search(r'[`*_\[\]<>$\\]', new_text):
        raise TargetError('局部文字改写含 Markdown 标记，请重新生成纯文本')
    if target['kind'] == 'section':
        headings = lambda blocks: [(block['level'], block['title']) for block in blocks if block['kind'] == 'heading']
        if headings(before) != headings(after):
            raise TargetError('改写结果改变了章节标题结构，请重新生成')
    else:
        if any(block['kind'] != 'paragraph' for block in after) or not after:
            raise TargetError('改写结果改变了 Markdown 结构，请重新生成')
        # Entire result must consist of prose and whitespace, without opaque blocks.
        cursor = 0
        for block in after:
            if new_text[cursor:block['start']].strip():
                raise TargetError('改写结果含额外 Markdown 结构，请重新生成')
            cursor = block['end']
        if new_text[cursor:].strip() or (target['kind'] == 'paragraph' and len(after) != 1):
            raise TargetError('改写结果超出了目标段落，请重新生成')


def validate_content_structure(text):
    """Reject incomplete delimiters without repairing or interpreting mathematics."""
    _blocks(text, require_closed=True)
    fence = None
    code = None
    math = None
    for line in text.splitlines(keepends=True):
        match = _FENCE.match(line.rstrip('\r\n'))
        if match and not math and not code:
            marker = match[1]
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            continue
        if fence:
            continue
        for token in re.finditer(r'`+|\\[()\[\]]|\\.|\$\$|\$', line):
            value = token[0]
            if code:
                if value == code:
                    code = None
                continue
            if value.startswith('`') and not math:
                code = value
            elif math:
                if value == math:
                    math = None
            elif value in {'$', '$$', r'\(', r'\['}:
                math = {r'\(': r'\)', r'\[': r'\]'}.get(value, value)
            elif value in {r'\)', r'\]'}:
                raise TargetError('内容含未配对的公式分隔符，请重新生成完整讲解。', 'NOTE_EDIT_INVALID')
    if math or code:
        raise TargetError('内容含未闭合的公式或代码，请重新生成完整讲解。', 'NOTE_EDIT_INVALID')


def validate_edit_replacement(target, new_text, edit_mode='replace'):
    """Allow an explanation to expand, while keeping it inside its parent chapter."""
    if not isinstance(new_text, str) or not new_text.strip():
        raise TargetError('编辑内容为空，请重新选择内容')
    if edit_mode not in {'replace', 'insert', 'append'}:
        raise TargetError('编辑方式无效')
    validate_content_structure(new_text)
    blocks = _blocks(new_text)
    if edit_mode == 'append' or target is None:
        return
    if target.get('plain_only'):
        validate_replacement(target, new_text)
        return
    level = target.get('heading_level')
    if target['kind'] == 'section' or level is not None:
        if not isinstance(level, int) or any(block['kind'] == 'heading' and block['level'] <= level for block in blocks):
            raise TargetError('编辑内容含越出目标章节的标题，请调整标题层级')
