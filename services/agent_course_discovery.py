"""Read-only school course discovery for the Voice Agent.

The Agent reuses the same Look session as the page, but each source returns a
different shape. This module owns the single Agent-facing course row
(``id/name/teacher/class_name/semester``), the one-semester rule, the bounded
candidate context used to resolve a user's follow-up selection, and the
not-enrolled filter. It never grants replay, note or processing access.
"""

import json
import re


_DISPLAY_PAGE_SIZE = 10
_SCAN_PER_PAGE = 50
_FOLLOWS_PAGE_SIZE = 10
_DISPLAY_LIMIT = 10
_MAX_CONTEXT_COURSES = 50
_TEXT_LIMIT = 120
_SHORT_LIMIT = 64
_SOURCE_CATALOG = "look_catalog"
_SOURCE_FOLLOWS = "follows"
_SOURCE_PERSONAL = "live_look"
_COURSE_TOOLS = {"search_courses", "search_school_courses", "list_followed_courses"}
# A different resource became the focus, so an earlier course list can no
# longer answer "the second one" without a new query.
_RESET_TOOLS = {
    "search_notes", "open_note", "get_note_detail", "process_note", "classify_notes", "audio_note",
    "list_tasks", "get_task_detail", "list_folders", "list_lectures", "list_lecture_note_statuses",
    "get_lecture_status", "get_lecture_overview", "get_lecture_notifications",
    "search_lecture_transcript", "read_lecture_transcript_window",
}
_SEASON_SUFFIX = {"秋": "1", "春": "2"}
_EXPLICIT_SEASON = re.compile(r"(20\d{2})\s*(?:年|学年)?\s*([春秋夏冬])\s*季?")
_YEAR_ONLY = re.compile(r"(20\d{2})\s*(?:年|学年)")
_RELATIVE_TERM = re.compile(r"上(?:一)?(?:个)?学期|下(?:一)?(?:个)?学期")
_CURRENT_TERM = re.compile(r"这(?:一)?(?:个)?学期|本(?:一)?(?:个)?学期|当前学期")
_COUNT_ONLY = re.compile(r"多少|几个|几位|数量|哪些(?:老师|教师)|哪位老师|谁教")
_LIST_VERB = re.compile(r"列出|显示|查看|看看|选择|打开|全部|所有|分别是|分别")
_ORDINAL = re.compile(r"第\s*([一二三四五六七八九十百\d]{1,3})\s*(?:个|门|条|项)")
_TEACHER = re.compile(r"([\u4e00-\u9fa5A-Za-z]{1,4})\s*(?:老师|教师)")


class CourseDiscoveryError(Exception):
    """A discovery request the server refuses to guess about."""

    def __init__(self, message, *, code, status=409):
        super().__init__(message)
        self.code = code
        self.status = status


def _text(value, limit=_TEXT_LIMIT):
    return str(value or "").strip()[:limit]


def _semester_label(value):
    if isinstance(value, dict):
        return _text(value.get("label") or value.get("id"), 64)
    return _text(value, 64)


def normalize_course(item):
    """One teaching class in the Agent-facing shape, or None when unusable."""
    if not isinstance(item, dict):
        return None
    identifier = _text(item.get("id") or item.get("course_id"), 128)
    name = _text(item.get("name"))
    if not identifier or not name:
        return None
    return {"id": identifier, "name": name, "teacher": _text(item.get("teacher")),
            "class_name": _text(item.get("class_name")), "semester": _semester_label(item.get("semester"))}


def normalize_follow(record):
    if not isinstance(record, dict):
        return None
    identifier = _text(record.get("course_id"), 128)
    if not identifier:
        return None
    return {"id": identifier, "name": _text(record.get("course_name"), _SHORT_LIMIT),
            "teacher": _text(record.get("teacher"), _SHORT_LIMIT), "class_name": "",
            "semester": _semester_label(record.get("semester"))}


def list_terms(manager, user_id, account_id):
    terms = manager.call(user_id, account_id, lambda look: look.get_search_terms())
    options = [{"id": str(item.get("id")), "label": _text(item.get("label"), 64),
                "code": _text(item.get("code") or item.get("label"), 64)}
               for item in terms if item.get("id")]
    if not options:
        raise CourseDiscoveryError("当前账号没有可搜索的学期", code="LOOK_SEARCH_TERM_REQUIRED")
    return {"account_id": account_id, "terms": options[:40], "total": len(options),
            "default_term": options[0], "truncated": len(options) > 40}


def _term_matches(term, value):
    return str(value) in {str(term.get("id")), str(term.get("code") or ""), str(term.get("label") or "")}


def _term_for_season(options, year, season):
    """Find one term for an explicit calendar year and season.

    Labels win when they name the season; otherwise the five-digit academic
    code is used (autumn starts the academic year, spring belongs to the
    previous one). No match stays a refusal instead of a guess.
    """
    labelled = [item for item in options if str(year) in item["label"] and season in item["label"]]
    if len(labelled) == 1:
        return labelled[0]
    if labelled:
        return None
    suffix = _SEASON_SUFFIX.get(season)
    if suffix is None:
        return None
    code_year = year if season == "秋" else year - 1
    codes = {f"{code_year}{suffix}", f"{code_year}-{code_year + 1}{suffix}"}
    matched = [item for item in options if item["code"] in codes or item["label"] in codes]
    return matched[0] if len(matched) == 1 else None


def resolve_term(value, options, instruction=""):
    """Pick exactly one semester, or refuse instead of widening the search."""
    options = [item for item in options if item.get("id")]
    if not options:
        raise CourseDiscoveryError("当前账号没有可搜索的学期", code="LOOK_SEARCH_TERM_REQUIRED")
    text = instruction or ""
    explicit = _EXPLICIT_SEASON.search(text)
    if explicit:
        term = _term_for_season(options, int(explicit.group(1)), explicit.group(2))
        if term is None:
            raise CourseDiscoveryError("用户指定的学期不在当前账号可用列表中，请先查询可用学期并说明。",
                                       code="LOOK_SEARCH_TERM_INVALID")
        if value and not _term_matches(term, value):
            raise CourseDiscoveryError("所选学期与用户要求的学年季节不一致，请按用户指定的学期重新搜索。",
                                       code="LOOK_SEARCH_TERM_INVALID")
        return term, False
    if _CURRENT_TERM.search(text):
        raise CourseDiscoveryError("无法确定“这学期”对应哪个 Look 学期，请说明学年和季节，或先查询可用学期。",
                                   code="LOOK_SEARCH_TERM_AMBIGUOUS")
    if _RELATIVE_TERM.search(text):
        raise CourseDiscoveryError("无法确定具体学期，请说明学年和季节，或先查询可用学期。",
                                   code="LOOK_SEARCH_TERM_AMBIGUOUS")
    year = _YEAR_ONLY.search(text)
    if year:
        # A natural year maps to autumn of that year and spring of the next
        # academic term, e.g. 2026 -> 20261 and 20252.
        calendar_year = int(year.group(1))
        codes = {f"{calendar_year}1", f"{calendar_year - 1}2"}
        matched = [item for item in options if item["code"] in codes or item["label"] in codes]
        if len(matched) == 1:
            if value and not _term_matches(matched[0], value):
                raise CourseDiscoveryError("所选学期与用户指定的学年不一致，请重新选择。",
                                           code="LOOK_SEARCH_TERM_INVALID")
            return matched[0], False
        if matched:
            raise CourseDiscoveryError("无法确定用户指的是哪个学期，请说明季节或先查询可用学期。",
                                       code="LOOK_SEARCH_TERM_AMBIGUOUS")
        raise CourseDiscoveryError("用户指定的学年不在当前账号可用列表中，请先查询可用学期。",
                                   code="LOOK_SEARCH_TERM_INVALID")
    value = str(value or "").strip()
    if not value:
        return options[0], True
    term = next((item for item in options if _term_matches(item, value)), None)
    if term is None:
        raise CourseDiscoveryError("所选学期不可用，请重新选择", code="LOOK_SEARCH_TERM_INVALID")
    return term, False


def _page_rows(rows, page, size=_DISPLAY_PAGE_SIZE):
    start = (max(1, int(page)) - 1) * size
    return rows[start:start + size]


def search(manager, user_id, account_id, *, title, teacher="", term_value=None, page=1,
           enrollment="all", instruction=""):
    """Search one semester of Look's catalog, one row per teaching class."""
    options = list_terms(manager, user_id, account_id)["terms"]
    term, defaulted = resolve_term(term_value, options, instruction)
    term_code = term.get("code") or term["label"]
    base = {"account_id": account_id, "source": _SOURCE_CATALOG, "term": term,
            "term_defaulted": defaulted, "title": title, "teacher": teacher,
            "page": page, "enrollment": enrollment}
    if enrollment != "not_enrolled":
        result = manager.call(user_id, account_id, lambda look: look.search_teaching_classes(
            title, teacher, term["id"], page, term_code=term_code))
        courses = [row for row in (normalize_course(item) for item in result.get("classes") or []) if row]
        per_page = result.get("per_page") or len(courses) or 1
        total = result.get("total") or 0
        return {**base, "courses": courses, "per_page": per_page, "matched_total": total,
                "upstream_total": result.get("upstream_total"), "scanned_pages": result.get("scanned_pages"),
                "has_more": page * per_page < total, "truncated": bool(result.get("truncated")),
                "filtered_incomplete": False}
    # The not-enrolled view is a set difference, so one aggregation must return
    # every match before paging: filtering a single upstream page would report
    # an empty page as "no such class". One read keeps Look's own aggregation
    # from running twice, and a larger match set is reported as incomplete.
    result = manager.call(user_id, account_id, lambda look: look.search_teaching_classes(
        title, teacher, term["id"], 1, per_page=_SCAN_PER_PAGE, term_code=term_code))
    enrolled = {str(item.get("id")) for item in manager.get_courses(user_id, account_id)}
    collected, seen = [], set()
    for item in result.get("classes") or []:
        row = normalize_course(item)
        if row and row["id"] not in seen:
            seen.add(row["id"])
            collected.append(row)
    matched = [row for row in collected if row["id"] not in enrolled]
    rows = _page_rows(matched, page)
    total = result.get("total") or 0
    complete = total <= _SCAN_PER_PAGE and not result.get("truncated")
    return {**base, "courses": rows, "per_page": _DISPLAY_PAGE_SIZE, "matched_total": len(matched),
            "upstream_total": total, "scanned_pages": 1,
            "has_more": page * _DISPLAY_PAGE_SIZE < len(matched), "truncated": bool(result.get("truncated")),
            "filtered_incomplete": not complete}


def followed(user_id, account_id, *, query="", course_id=None, limit=None, offset=0):
    """Read the account's followed classes, or check one teaching class."""
    from services.look_follow_service import list_follows
    rows = [row for row in (normalize_follow(item) for item in list_follows(user_id, account_id)) if row]
    if course_id:
        target = next((row for row in rows if row["id"] == str(course_id)), None)
        return {"account_id": account_id, "source": _SOURCE_FOLLOWS,
                "courses": [target] if target else [], "followed": bool(target),
                "course_id": str(course_id), "followed_total": len(rows),
                "matched_total": 1 if target else 0, "total": 1 if target else 0,
                "selection_total": 1 if target else 0, "offset": 0,
                "truncated": False, "next_offset": None}
    query = str(query or "").strip().casefold()
    matched = [row for row in rows
               if not query or query in row["name"].casefold() or query in row["teacher"].casefold()]
    selected = matched[:limit] if isinstance(limit, int) else matched
    rows_page = selected[offset:offset + _FOLLOWS_PAGE_SIZE]
    end = offset + len(rows_page)
    return {"account_id": account_id, "source": _SOURCE_FOLLOWS, "courses": rows_page,
            "query": query, "limit": limit,
            "followed_total": len(rows), "matched_total": len(matched), "total": len(matched),
            "selection_total": len(selected), "offset": offset,
            "has_more": end < len(selected),
            "truncated": end < len(selected), "next_offset": end if end < len(selected) else None}



def relative_term_expression(text):
    """Whether the request names a semester only relative to "now".

    "这学期/本学期/当前学期/上学期/下学期" cannot be mapped to a concrete Look
    term, so every course query has to ask for the academic year and season
    first instead of picking one on the user's behalf.
    """
    value = str(text or "")
    return bool(_CURRENT_TERM.search(value) or _RELATIVE_TERM.search(value))


def count_only_question(text):
    """A statistics or teacher question does not create selectable candidates."""
    text = str(text or "")
    return bool(_COUNT_ONLY.search(text)) and not _LIST_VERB.search(text)


# Only a turn that says nothing but "next/previous page" continues the list.
# "接下来帮我查一下高等数学" and "继续查看其他老师开的课程" are new queries, so
# every remaining word after the page word has to be filler.
_PAGE_WORDS = re.compile(r"下一页|下页|下一批|再下一页|上一页|上页|前一页|前页|翻页|翻一页|再翻一页|"
                         r"看一页|继续查看|接着看")
_PAGE_FILLER = re.compile(
    r"请|麻烦|帮我|帮忙|给我|我想|我要|能不能|可以|继续|接着|再|看看|看|显示|列出|查看|翻到|翻|"
    r"一页|一下|吧|呢|啊|谢谢|好吗|好的|的|了|就|那|个|这")


def _only_filler(text, pattern, filler):
    remaining = pattern.sub("", str(text or ""))
    remaining = filler.sub("", remaining)
    return not re.search(r"\w", remaining)


def pagination_intent(text):
    """A bare page request continues the verified query instead of guessing."""
    return bool(_PAGE_WORDS.search(str(text or ""))) and _only_filler(text, _PAGE_WORDS, _PAGE_FILLER)


def wants_previous_page(text):
    return bool(re.search(r"上一页|上页|前一页|前页|往回", str(text or "")))


def _catalog_page(context, text):
    title = context.get("title")
    term = (context.get("term") or {}).get("id")
    if not title or not term:
        return {"refusal": "无法确认上一轮的课程查询条件，请重新搜索课程。"}
    page = int(context.get("page") or 1)
    if wants_previous_page(text):
        if page <= 1:
            return {"refusal": "已经是第一页了，没有更早的教学班。"}
        target = page - 1
    else:
        if not context.get("has_more"):
            if context.get("truncated"):
                return {"refusal": "已经到当前可展示的最后一页，结果可能不完整。"}
            return {"refusal": "已经是最后一页了，没有更多教学班。"}
        target = page + 1
    args = {"title": title, "term": str(term), "page": target,
            "enrollment": context.get("enrollment") or "all"}
    if context.get("teacher"):
        args["teacher"] = context["teacher"]
    return {"tool": "search_school_courses", "args": args}


def _follows_page(context, text):
    offset = int(context.get("offset") or 0)
    if wants_previous_page(text):
        if offset <= 0:
            return {"refusal": "已经是第一页了，没有更早的关注课程。"}
        target = max(0, offset - _FOLLOWS_PAGE_SIZE)
    else:
        if context.get("next_offset") is None:
            return {"refusal": "已经是最后一页了，没有更多关注的课程。"}
        target = int(context["next_offset"])
    args = {"offset": target}
    # An empty keyword is a verified condition too: a page turn must not add
    # a filter the user never asked for.
    if context.get("query"):
        args["query"] = context["query"]
    if isinstance(context.get("limit"), int):
        args["limit"] = context["limit"]
    return {"tool": "list_followed_courses", "args": args}


def page_request(context, text):
    """The one tool and argument set a bare page request may use.

    Returns None when this is not a bare page request (the personal course list
    keeps its model-driven paging), a plan for the list the user is actually
    looking at, or a refusal when that list has no such page. The model never
    re-decides the source, semester, filter or position behind the list.
    """
    if not context or not pagination_intent(text):
        return None
    if context.get("source") == _SOURCE_CATALOG:
        return _catalog_page(context, text)
    if context.get("source") == _SOURCE_FOLLOWS:
        return _follows_page(context, text)
    return None


def selection_confirmation(focus):
    """The one sentence a pure selection turn may answer with."""
    teacher = focus.get("teacher") or "教师未提供"
    return (f"已选中《{focus.get('name') or '未命名课程'}》，{teacher}，"
            f"教学班 {focus.get('course_id')}。")


def follow_status_answer(result):
    """Report the followed flag the tool actually returned, never a guess."""
    rows = result.get("courses") if isinstance(result.get("courses"), list) else []
    row = rows[0] if rows else {}
    course_id = result.get("course_id")
    name = row.get("name")
    if not name:
        # The account has no such followed class, so there is no name to quote.
        return (f"你还没有关注教学班 {course_id}。" if not result.get("followed")
                else f"你已经关注了教学班 {course_id}。")
    teacher = row.get("teacher")
    label = f"《{name}》" + (f"（{teacher}）" if teacher else "")
    if result.get("followed"):
        return f"你已经关注了{label}，教学班 {course_id}。"
    return f"你还没有关注{label}，教学班 {course_id}。"


def unverified_follow_answer(course_id):
    """The reply when a read did not prove this class's follow state."""
    target = f"教学班 {course_id} 的" if course_id else "该教学班的"
    return f"暂时无法确认{target}关注状态，请稍后再试。"


# Any of these makes a model sentence unsafe to keep next to the verified flag:
# the wording may contradict the flag even when it never repeats our phrasing.
_FOLLOW_WORDS = re.compile(r"关注|收藏|订阅")
# A number is only an identity claim next to a teaching-class noun. A bare
# quantity ("10000 阶矩阵", "50000 条数据") is not another teaching class.
_CLASS_ID_MENTION = re.compile(
    r"(?:教学班|课程)\s*(?:ID|id|编号|号)?\s*[:：]?\s*(\d{4,8})|(\d{4,8})\s*号?\s*(?:教学班|课程)")


_FACT_WORDS = re.compile(r"任课教师|授课教师|老师教|教师是|教师为|课叫|课程名称|课程名为|课程名是")

# A one-word verdict carries no knowledge of its own, so next to the verified
# conclusion it can only contradict it ("不在。" after "你还没有关注…").
_BARE_VERDICT = re.compile(r"^\s*(?:在的?|不在|是的|对的?|有的|没有|嗯+|已关注|未关注|已收藏|未收藏)"
                           r"[。！!，,、]?\s*$")


def _unsafe_follow_text(answer, result):
    """Whether a model sentence could contradict a verified fact.

    This is a wording guard, not a semantic check: it drops a sentence that
    restates the follow fact, answers with a bare yes/no, names another teaching
    class, or asserts a course name/teacher the server did not verify, and it
    keeps the rest, so a plain knowledge answer is never lost to a bare number.
    """
    text = str(answer or "")
    if _BARE_VERDICT.match(text):
        return True
    if _FOLLOW_WORDS.search(text):
        return True
    if _FACT_WORDS.search(text):
        # The server owns verified name/teacher facts; the model must not restate
        # or invent them inside a follow answer.
        return True
    target = str(result.get("course_id") or "")
    return any((match.group(1) or match.group(2)) != target
               for match in _CLASS_ID_MENTION.finditer(text))


def _verified_follow_facts(result, focus, text):
    """Facts the server already verified for this class, in answer form.

    A field the user asked for is always answered here, including when the
    verified record has no value: a missing value is stated, never guessed.
    """
    text = str(text or "")
    row = next((item for item in result.get("courses") or [] if isinstance(item, dict)), {})
    verified = {**(focus or {}), **{key: value for key, value in row.items() if value}}
    facts = []
    if re.search(r"老师|教师|谁教|授课|任教", text):
        teacher = verified.get("teacher")
        facts.append(f"该教学班的任课教师是{teacher}。" if teacher
                     else "该教学班未提供可核验的任课教师信息。")
    if re.search(r"课程名|哪门课|叫什么", text):
        name = verified.get("name")
        facts.append(f"该教学班是《{name}》。" if name else "当前没有可核验的课程名称。")
    return facts


def _follow_extra(answer, result):
    """Split the model's text into what may stay and what restated the fact.

    A sentence that restates or contradicts the verified follow fact, or names
    another teaching class, is dropped on its own; the rest of the answer (for
    example a course-knowledge explanation) is kept.
    """
    kept, dropped = [], []
    for part in re.split(r"(?<=[。！？!?\n])", str(answer or "")):
        if not part.strip():
            continue
        if not _unsafe_follow_text(part, result):
            kept.append(part)
            continue
        # A sentence that mixes the follow fact with an explanation is split at
        # the contrast, so the knowledge part survives and only the fact goes.
        tail = _knowledge_tail(part, result)
        if tail:
            kept.append(tail)
        dropped.append(part)
    return _drop_orphan_brackets("".join(kept).strip()), "".join(dropped).strip()


def _drop_orphan_brackets(text):
    """Drop a leading fragment whose opening bracket belonged to a dropped clause.

    When the guard removes "你还没有关注它（教学班 79672）。" the closing bracket can
    survive at the start of the next sentence, which reads as a broken answer.
    Only a short leading fragment that names a class is removed: a normal
    numbered line such as "1）矩阵初等变换" is the user's content, not debris.
    """
    match = _ORPHAN_PREFIX.match(text)
    if not match or not re.search(r"教学班|课程|\d{4,8}", match.group(0)):
        return text
    return text[match.end():].lstrip("。．.，, \t")


_CONTRAST = re.compile(r"但是|但|不过|然而|；|;|，")
# A short leading fragment ending in a closing bracket, e.g. "教学班 79672）".
_ORPHAN_PREFIX = re.compile(r"^[^（(。！？!?\n]{1,24}[）)]")
# Resource state (permissions, replays, notes) belongs to the server, not to a
# sentence the model wrote next to a verified follow fact.
_RESOURCE_CLAIM = re.compile(r"回放|权限|笔记|作业|任务|已选|关注|收藏|访问")


def _safe_knowledge(text, result):
    """Whether a clause may stand as a course explanation."""
    if len(text) < 6:
        return False
    if _FOLLOW_WORDS.search(text) or _FACT_WORDS.search(text) or _RESOURCE_CLAIM.search(text):
        return False
    target = str(result.get("course_id") or "")
    return not any((match.group(1) or match.group(2)) != target
                   for match in _CLASS_ID_MENTION.finditer(text))


def _knowledge_tail(sentence, result):
    """The explanation clauses that follow a contrast, if they carry no claim.

    Every trailing clause that is safe is kept, not just the last one, so a
    two-part explanation survives. The run stops at the first unsafe clause,
    because dropping a middle clause would change what the sentence says.
    """
    pieces = [piece.strip() for piece in _CONTRAST.split(str(sentence or ""))]
    kept = []
    for piece in reversed(pieces[1:]):
        if not _safe_knowledge(piece, result):
            break
        kept.append(piece)
    if not kept:
        return ""
    text = "，".join(reversed(kept))
    return text if text.endswith(("。", "！", "？", "!", "?")) else text + "。"


# The user asked for more than the follow state, so the split needs a pointer.
_COMPOUND_ASK = re.compile(r"什么|怎么|为什么|哪些|多少|几个|难不难|如何|介绍|讲讲")


def follow_answer(answer, result, *, pure, clarified=False, focus=None, text=""):
    """The answer for a turn that read one teaching class's follow state.

    The followed flag and the teaching-class ID always come from the tool. The
    verified status leads. A field the server can verify (teacher, name) is
    answered from verified data instead of the model's sentence; other content
    the user asked for is kept unless that sentence itself restates the fact or
    names another class, so a course-knowledge answer survives a compound
    question.
    """
    status = follow_status_answer(result)
    if pure:
        return status
    facts = _verified_follow_facts(result, focus, text)
    extra, dropped = ("", "") if clarified else _follow_extra(answer, result)
    parts = [status, *([extra] if extra else []), *facts]
    if len(parts) == 1 and dropped and _COMPOUND_ASK.search(str(text or "")):
        parts.append("这个问题还包含其他内容，请单独再问一次。")
    return "\n\n".join(parts)


# One class or the whole account is a different query. A class reference wins
# over a list word ("这个教学班在我的关注列表里吗"), but a plural "它们" is the
# list the user is already talking about, not one class.
_CLASS_REFERENCE = re.compile(
    r"它(?!们)|这门|这个教学班|这个班|该教学班|该课程|这课|刚才(?:选|选中)|选的|"
    r"第[一二三四五六七八九十\d]{1,3}(?:个|门|条)")
_FOLLOW_LIST = re.compile(
    r"哪些|哪几|什么课|列表|清单|全部|所有|列出|都有|我的关注")
# The Agent is read-only: a follow or unfollow request is not a status
# question, and answering it with a status would look like the write happened.
_FOLLOW_WRITE = re.compile(r"取消关注|取消收藏|不再关注|别关注|关注一下|帮我关注|帮我收藏")
# A Note's 收藏 belongs to another resource, never to a course's follow state.
# The scope is the clause that carries the follow word, so a compound request
# such as "我关注过它吗？顺便查一下笔记" still asks about one class.
_FOLLOW_OTHER_RESOURCE = re.compile(r"笔记|任务|文件夹|通知|音频|转写")
_CLAUSE_BREAK = re.compile(r"[，。；,;？！?!\n]")


def references_current_class(text):
    """Whether the turn points at one teaching class the user already has."""
    return bool(_CLASS_REFERENCE.search(str(text or "")))


def follow_intent(text):
    """Which follow question this is: one class, the account list, or neither.

    Each clause that carries a follow word is judged on its own, so a Note
    favorite or an unfollow request in one clause can neither turn a course
    follow question into a non-question nor hide it behind an earlier clause.
    """
    for clause in _CLAUSE_BREAK.split(str(text or "")):
        if not _FOLLOW_QUESTION.search(clause):
            continue
        if _FOLLOW_WRITE.search(clause) or _FOLLOW_OTHER_RESOURCE.search(clause):
            continue
        if references_current_class(clause):
            return "status"
        if _FOLLOW_LIST.search(clause):
            return "list"
        if pure_follow_question(clause):
            # "我关注了吗" asks about the class on screen, never about a list.
            return "status"
    return None


_FOLLOW_QUESTION = re.compile(r"关注|收藏")
_FOLLOW_FILLER = re.compile(
    r"我|你|它|这门|这个教学班|这个班|这个课程|课程|教学班|课|的|了吗|吗|呢|了|没有|有没有|是否|是不是|"
    r"已经|过|请|帮我|查一下|查|看看|看一下|看|一下|吧|啊|谢谢|还|也|现在|当前|这|个|有")


def pure_follow_question(text):
    """A turn that only asks whether the current class is followed."""
    text = str(text or "")
    if not _FOLLOW_QUESTION.search(text):
        return False
    return _only_filler(text, _FOLLOW_QUESTION, _FOLLOW_FILLER)


def follow_target_required():
    """The reply when a single-class follow question has no verified class."""
    return "请先选择要查询的教学班，或提供课程名称与教学班 ID。"


def account_changed_answer():
    """The reply when the verified Look account is no longer the active one."""
    return "当前 Look 账号已切换或失效，请重新选择要查询的教学班。"


def exact_follow_result(turn, course_id=None, account_id=None):
    """The verified follow evidence for one teaching class, or None.

    Only a successful exact check whose returned class, account and boolean flag
    all match the verified target is evidence. Without a verified target there
    is no class evidence at all, so a model-supplied ID can never become a
    business fact.
    """
    target = str(course_id or "")
    if not target:
        return None
    calls, evidence = {}, None
    for message in turn or []:
        for call in message.get("tool_calls", []):
            calls[call.get("id")] = call.get("function", {}).get("name")
        if message.get("role") != "tool":
            continue
        if calls.get(message.get("tool_call_id")) != "list_followed_courses":
            continue
        try:
            result = json.loads(message.get("content") or "")
        except (TypeError, ValueError):
            continue
        if not isinstance(result, dict) or result.get("ok") is not True:
            continue
        if str(result.get("course_id") or "") != target:
            continue
        if not isinstance(result.get("followed"), bool):
            continue
        if account_id is not None and str(result.get("account_id") or "") != str(account_id):
            continue
        rows = result.get("courses")
        if not isinstance(rows, list) or any(
                not isinstance(row, dict) or str(row.get("id") or "") != target
                for row in rows):
            continue
        evidence = result
    return evidence


def resets_course_context(tool_name):
    """A successful read of another resource ends the course candidate list."""
    return tool_name in _RESET_TOOLS


def context_from_result(result):
    """Bounded candidate context for one successful course read, or None."""
    if not isinstance(result, dict) or not result.get("ok") or not isinstance(result.get("courses"), list):
        return None
    source = result.get("source")
    if source not in {_SOURCE_CATALOG, _SOURCE_FOLLOWS, _SOURCE_PERSONAL}:
        return None
    courses = [row for row in (normalize_course(item) for item in result["courses"][:_MAX_CONTEXT_COURSES])
               if row]
    term = result.get("term")
    return {"account_id": _text(result.get("account_id"), 128), "source": source,
            "title": _text(result.get("title")), "query": _text(result.get("query")),
            "teacher": _text(result.get("teacher")),
            "term": term if isinstance(term, dict) else None,
            "enrollment": result.get("enrollment") or ("follows" if source == _SOURCE_FOLLOWS else "all"),
            "page": result.get("page") or 1, "offset": result.get("offset") or 0,
            "limit": result.get("limit") if isinstance(result.get("limit"), int) else None,
            "next_offset": result.get("next_offset"),
            "has_more": bool(result.get("has_more") or result.get("next_offset") is not None),
            "truncated": bool(result.get("truncated") or result.get("filtered_incomplete")),
            "courses": courses, "focus": None}


def context_from_history(history, initial=None):
    """Rebuild the candidate context from tool results, newest discovery wins."""
    calls, context = {}, initial
    for message in history or []:
        for call in message.get("tool_calls", []):
            calls[call.get("id")] = call.get("function", {}).get("name")
        if message.get("role") != "tool":
            continue
        name = calls.get(message.get("tool_call_id"))
        try:
            result = json.loads(message.get("content") or "")
        except (TypeError, ValueError):
            continue
        if not isinstance(result, dict):
            continue
        if name in _COURSE_TOOLS:
            if result.get("ok"):
                context = context_from_result(result) or context
        elif name in _RESET_TOOLS and result.get("ok"):
            context = None
    return context


def _ordinal_value(token):
    if token.isdigit():
        return int(token)
    digits = "零一二三四五六七八九"
    if token == "十":
        return 10
    if "十" in token:
        head, _, tail = token.partition("十")
        if head and head not in digits or tail and tail not in digits:
            return None
        return (digits.index(head) if head else 1) * 10 + (digits.index(tail) if tail else 0)
    return digits.index(token) if token in digits else None


def _focus(row, context):
    return {"account_id": context.get("account_id"), "course_id": row["id"], "name": row["name"],
            "teacher": row["teacher"], "selection_basis": "explicit_selection"}


_OTHER_RESOURCE = re.compile(r"笔记|任务|文件夹|通知|音频|转写")
_COURSE_NOUN = re.compile(r"教学班|课程|课")
_NEGATIVE_SELECTION = re.compile(r"不要|不用|不是|不选|除了|排除|以外|另一|其它|其他|或者?|还是|分别")
_TEACHER_PREFIX = re.compile(r"^(?:只看|看看|看|查一下|查询|查|找|搜|搜索|由|是|给|让|问|选择|选|要|想看|想要|我想|想)+")


def selected_course(text, context):
    """Resolve a user's explicit teaching-class choice against what was shown.

    Only catalog and followed lists take part; the personal course list keeps
    its existing model-driven behaviour. An ordinal outside the displayed
    candidates is refused so the model can never substitute another class.
    """
    if not context or context.get("source") not in {_SOURCE_CATALOG, _SOURCE_FOLLOWS}:
        return None
    courses = context.get("courses") or []
    instruction = str(text or "")
    # "第二个笔记" is a note follow-up, not a teaching-class choice.
    if _OTHER_RESOURCE.search(instruction) and not _COURSE_NOUN.search(instruction):
        return None
    if _NEGATIVE_SELECTION.search(instruction):
        return None
    ordinals = list(_ORDINAL.finditer(instruction))
    if len(ordinals) > 1:
        raise CourseDiscoveryError("请只指定一个教学班序号，例如「第二个」。", code="COURSE_SELECTION_AMBIGUOUS")
    if ordinals:
        index = _ordinal_value(ordinals[0].group(1))
        if not index:
            raise CourseDiscoveryError("无法识别教学班序号，请使用「第二个」这样的表达。",
                                       code="COURSE_SELECTION_AMBIGUOUS")
        if index < 1 or index > len(courses):
            raise CourseDiscoveryError(
                f"指定序号超出候选范围：当前共有 {len(courses)} 个教学班，请重新选择。",
                code="COURSE_SELECTION_RANGE")
        return _focus(courses[index - 1], context)
    exact = [row for row in courses
             if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(row['id'])}(?![A-Za-z0-9_-])", instruction)]
    if len(exact) == 1:
        return _focus(exact[0], context)
    named = [row for row in courses if row["name"] and row["name"] in instruction]
    if len(named) == 1:
        return _focus(named[0], context)
    teacher = _TEACHER.search(instruction)
    if teacher:
        name = _TEACHER_PREFIX.sub("", teacher.group(1)) or teacher.group(1)
        matched = [row for row in courses if name in row["teacher"]]
        # A unique teacher on one page is not a unique teacher in the catalog.
        if len(matched) == 1 and not context.get("has_more") and not context.get("truncated"):
            return _focus(matched[0], context)
    return None


_SELECTION_FILLER = re.compile(
    r"请|麻烦|帮我|帮忙|给我|我要|我想|我|就|选择|选|要|这个|那个|这门|那门|个|教学班|班级|课程|课|"
    r"吧|呢|啊|谢谢|好的|好|可以|那|嗯|了|的|一下|老师|教师")


def pure_selection_request(text, focus):
    """A turn that only picks one class, with no other request attached.

    "第二个" is a pure selection; "第二个，顺便介绍一下这门课" is not, so the
    server must not replace the model's answer with a selection confirmation.
    """
    remaining = str(text or "")
    for value in ((focus or {}).get("course_id"), (focus or {}).get("name"), (focus or {}).get("teacher")):
        if value:
            remaining = remaining.replace(str(value), "")
    remaining = _ORDINAL.sub("", remaining)
    # "张老师的" names the same class through the teacher, not a second request.
    remaining = _TEACHER.sub("", remaining)
    remaining = _SELECTION_FILLER.sub("", remaining)
    return not re.search(r"\w", remaining)


def with_focus(context, focus):
    """Keep a recorded selection only while it is still in the shown candidates."""
    if not context:
        return context
    if focus and any(row["id"] == focus.get("course_id") for row in context.get("courses") or []):
        return {**context, "focus": dict(focus)}
    return {**context, "focus": None}


def next_context(previous, *, changed, state, focus, delivered=None, selected=False,
                 ended=False, delivered_state=None):
    """Decide the stored candidate context after one delivered turn.

    ``changed`` means this turn read a course list (``state`` is the pending
    context) or ended the list (``state`` is None). ``delivered`` is the
    numbered list the user actually received and ``delivered_state`` is the same
    page's full context, ``selected`` means the user picked a class in this
    turn, and ``ended`` means a successful read of another resource ended the
    list earlier in the same turn.

    Only what the user received may become the list they pick from next: a
    read that was never printed leaves the previous context untouched instead
    of silently moving its source, filters or page. When the delivered page is
    known, its own page/offset/has_more travel with the rows, so a later "下一页"
    never starts from a page the model read but the user never saw. Ending the
    list and an explicit pick are events of their own and are kept; a pick needs
    a list the user still sees, so it cannot create candidates out of a read
    nobody saw, and a later read cannot undo the end of a list the user already
    left. A failed turn is handled by the caller and never reaches here.
    """
    if not changed:
        return previous
    if delivered and delivered_state:
        # The printed page carries its own page, filters and flags. It is what the
        # user received, so it becomes their list even when a helper read of
        # another resource cleared the in-flight state during this turn.
        context = {**delivered_state, "courses": delivered}
    elif state is None:
        return None
    elif ended and not delivered:
        # Another resource is still the topic: nothing this turn was printed.
        return None
    elif delivered:
        context = {**state, "courses": delivered}
    elif selected and previous:
        # The pick applies to the list the user still sees.
        context = previous
    else:
        return previous
    return with_focus(context, focus) if focus else context


def _turn_reads(turn, tools=None):
    """Yield ``(function, result)`` for each read of ``tools`` (or the course ones).

    ``tools`` widens the selection to another resource and also yields failed
    reads, because a failure is a result the answer may have to report.
    """
    calls = {}
    for message in turn or []:
        for call in message.get("tool_calls", []):
            calls[call.get("id")] = call.get("function", {})
        if message.get("role") != "tool":
            continue
        function = calls.get(message.get("tool_call_id")) or {}
        name = function.get("name")
        if tools is None:
            if name not in _COURSE_TOOLS and name not in _RESET_TOOLS:
                continue
        elif name not in tools:
            continue
        try:
            result = json.loads(message.get("content") or "")
        except (TypeError, ValueError):
            continue
        if not isinstance(result, dict):
            continue
        if tools is None and not result.get("ok"):
            continue
        yield function, result


def ended_by_other_resource(turn):
    """Whether a successful read of another resource ended the list this turn.

    Both the printed list and the stored one use this: an empty or undelivered
    read afterwards must not bring back candidates the user already left.
    """
    return any(function.get("name") in _RESET_TOOLS for function, _ in _turn_reads(turn))


def _query_identity(result):
    """What makes two reads the same list: source, term, filters and account."""
    term = result.get("term")
    return (result.get("source"),
            _semester_label(term) if isinstance(term, dict) else "",
            str(result.get("title") or ""), str(result.get("teacher") or ""),
            str(result.get("enrollment") or ""), str(result.get("query") or ""),
            result.get("limit"), str(result.get("account_id") or ""))


def candidates_from_turn(turn, requested=None):
    """The list the user asked for, in tool order.

    ``requested`` is the list source the user's own words ask for
    (``look_catalog`` or ``follows``). When it is known, only that source takes
    part, so a helper read of the other list can never take the delivery over —
    whatever order the model used, and whether or not the helper found classes.
    A new query of the asked-for source replaces the list even when it found
    nothing, because an earlier list must not stand in for it.

    Without ``requested`` the first page of the query the turn ended on is what
    the user can select from; further pages of that same query are evidence for
    the answer (counts, totals) and must not silently replace it, and a later
    read that found nothing never takes the list away. An exact one-class follow
    check answers a question instead of listing classes, so it never takes part
    in the candidate competition. A successful read of another resource ends the
    list, exactly as it ends the stored candidates.
    """
    first = None
    for function, result in _turn_reads(turn):
        if function.get("name") in _RESET_TOOLS:
            # The other resource is the topic now, so no stale list is printed —
            # unless the user's own words asked for this list, in which case a
            # helper read of another resource cannot take it away.
            if requested is None:
                first = None
            continue
        if _exact_follow_call(function):
            continue
        courses = [row for row in (normalize_course(item) for item in result.get("courses") or []) if row]
        term = result.get("term")
        entry = {"courses": courses, "source": result.get("source"),
                 "term": _semester_label(term) if isinstance(term, dict) else "",
                 "has_more": bool(result.get("has_more")),
                 "truncated": bool(result.get("truncated") or result.get("filtered_incomplete")),
                 # An exact followed-class check is an answer, not a list to pick from.
                 "exact_follow": bool(result.get("course_id")) and "followed" in result,
                 # The raw result keeps the page, filters and term shape the
                 # stored context needs; the label above is only for printing.
                 "result": result, "identity": _query_identity(result)}
        if requested and entry["source"] != requested:
            # A read of another list is not what the user asked for.
            continue
        if first is None:
            first = entry
        elif entry["identity"] != first["identity"]:
            # A different query of the asked-for source is the list now; without
            # a request, only a query that found classes starts a new list.
            if requested or entry["courses"] or not first["courses"]:
                first = entry
        else:
            # Same query, another page: keep the shown page, widen the warnings.
            # The first page is what the user can pick from, so it wins even when
            # the model happened to read it after a later page.
            merged = {**first, "has_more": first["has_more"] or entry["has_more"],
                      "truncated": first["truncated"] or entry["truncated"]}
            if _starts_earlier(entry["result"], first["result"]):
                merged.update({key: value for key, value in entry.items()
                               if key not in {"has_more", "truncated"}})
                merged["has_more"] = first["has_more"] or entry["has_more"]
                merged["truncated"] = first["truncated"] or entry["truncated"]
            first = merged
    return first


def page_position(result):
    """Where a read sits in its list: ``(page, offset)``, either may be absent.

    ``0`` is a real start position, so it must not be confused with "unknown";
    a value that is not a number is unknown rather than zero.
    """
    def number(value):
        if isinstance(value, bool) or value is None:
            return None
        text = str(value).strip()
        return int(text) if text.isdigit() else None

    return number(result.get("page")), number(result.get("offset"))


def _starts_earlier(candidate, current):
    """Whether ``candidate`` begins before ``current`` in the same list."""
    page, offset = page_position(candidate)
    current_page, current_offset = page_position(current)
    if page is not None and current_page is not None:
        return page < current_page
    if offset is not None and current_offset is not None:
        return offset < current_offset
    return False


def _exact_follow_call(function):
    """Whether this call checked one verified class instead of reading a list."""
    if str(function.get("name") or "") != "list_followed_courses":
        return False
    try:
        args = json.loads(function.get("arguments") or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(args, dict) and bool(str(args.get("course_id") or "").strip())


MODEL_LIST_HEADER = re.compile(r"^\s*可选择的教学班")
MODEL_LIST_LINE = re.compile(r"^\s*\d+\.\s+\S.*·.*·\s*\S+\s*$")


def strip_model_candidate_list(answer):
    """Drop a numbered class list the model wrote itself.

    The server appends the one authoritative list and stores exactly that list,
    so a model-written copy would either duplicate the ordinals or disagree with
    what a later "第二个" actually selects.
    """
    kept = []
    for line in str(answer or "").splitlines():
        if MODEL_LIST_HEADER.match(line) or MODEL_LIST_LINE.match(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


_CATALOG_ASK = re.compile(r"全校|开设|开课|未选|没选|选课外|教学班|教学班列表")
# A list request phrased without the word 全校, e.g. "有哪些线性代数教学班".
_LIST_ASK = re.compile(r"列出|显示|查看|看看|选择|打开|全部|所有|分别是|分别|有哪些|哪些|几门|几个")


def requested_list_source(text):
    """Which selectable list the user's own words ask for, or ``None``.

    "全校有哪些线性代数教学班" asks for the catalog and "我关注了哪些课程" asks
    for the account's follow list; a follow *status* question or a note request
    asks for no list at all, so a helper read cannot decide what is delivered.
    Clauses are judged in the order the user said them, so the first list they
    named is the one that counts.
    """
    for clause in _CLAUSE_BREAK.split(str(text or "")):
        if follow_intent(clause) == "list":
            return _SOURCE_FOLLOWS
        if _CATALOG_ASK.search(clause) or (_LIST_ASK.search(clause) and _COURSE_NOUN.search(clause)):
            if not _OTHER_RESOURCE.search(clause):
                return _SOURCE_CATALOG
    return None


_TABLE_ROW = re.compile(r"^\s*\|")


def strip_model_course_table(answer, courses):
    """Drop a model-written table that copies the classes listed here.

    A model may summarise the same classes in a Markdown table with its own
    numbering; printed next to the server list that would give the user two
    answers to "第十五个". Only a table that actually names the delivered classes
    is removed, so knowledge and note tables survive.
    """
    names = {str(row.get("name") or "") for row in courses if row.get("name")}
    identifiers = {str(row.get("id") or "") for row in courses if row.get("id")}
    lines = str(answer or "").splitlines()
    kept, block = [], []

    def matches(line):
        if any(name and name in line for name in names):
            return True
        return any(re.search(rf"(?<![A-Za-z0-9_-]){re.escape(item)}(?![A-Za-z0-9_-])", line)
                   for item in identifiers)

    def flush():
        if not block:
            return
        if sum(1 for line in block if matches(line)) >= 2:
            block.clear()
            return
        kept.extend(block)
        block.clear()

    for line in lines:
        if _TABLE_ROW.match(line):
            block.append(line)
            continue
        flush()
        kept.append(line)
    flush()
    return "\n".join(kept).strip()


# Only a keyword search has a count the server can state on its own; a note's
# content belongs to the model's answer, never to a server-written summary.
_NOTE_TOOLS = ("search_notes",)
_NOTE_ASK = re.compile(r"笔记")
# A note count the answer already states: "9 篇笔记", "笔记共 9 条".
_NOTE_COUNT_AFTER = re.compile(r"笔记[^。；\n]{0,16}?(\d+)\s*[篇条个]")
_NOTE_COUNT_BEFORE = re.compile(r"(\d+)\s*[篇条个][^。；\n]{0,12}?笔记")
# A total the answer claims: "笔记共 9 条", "共找到 9 篇笔记". The gap must not
# cross another total marker, so "共 19 个教学班，共 9 篇笔记" reports only the
# note total, never the class total.
_NOTE_TOTAL_AFTER = re.compile(r"笔记[^。；\n]{0,16}?(?:共|总共|一共|总计)\s*(\d+)\s*[篇条个]")
_NOTE_TOTAL_BEFORE = re.compile(
    r"(?:共|总共|一共|总计|找到|搜到|查到|检索到)了?\s*(\d+)\s*[篇条个]"
    r"(?:(?!共|总共|一共|总计|找到|搜到|查到|检索到)[^。；\n]){0,12}?笔记")
_NOTE_EMPTY = re.compile(r"(没有找到|未找到|没有匹配|未匹配|没有相关|没有)\s*(任何)?\s*"
                         r"(匹配的|相关的)?\s*笔记")
# A course deixis ("这门课的笔记") resolves through the conversation, so the
# keyword that names that course is the user's own scope, not pollution.
_COURSE_REFERENCE = re.compile(r"(?:这门课|这门课程|本课程|当前课|该课程|此课程)[^。；，,\n]{0,8}笔记")


def note_delivery_line(answer, turn, text):
    """Make sure a note request that succeeded is actually answered.

    The follow guard can drop the model's note sentence (it may mention a follow
    word), the model can simply omit it, or an earlier cleanup can remove it, yet
    the tool result is verified. When the user asked about notes and the final
    answer does not state that count, the server states it instead of losing the
    sub-request. Nothing is invented: an unknown count adds nothing, and a failed
    read is reported as not completed, never as "no notes". The call is
    idempotent, so it can also be re-applied after later cleanup.
    """
    if not _NOTE_ASK.search(str(text or "")):
        return answer
    found = _note_result(turn, text)
    if found is None:
        return answer
    result, query = found
    if result.get("omitted") or result.get("budget_short"):
        return answer
    if result.get("ok") is False:
        if _note_failure_reported(answer):
            return answer
        # A failed read proves nothing: a claimed empty result or a stated
        # count would contradict the failure line that follows.
        answer = _drop_unverified_note_claims(answer)
        line = f"笔记查询没有完成（{result.get('code') or '未知原因'}），不能据此判断没有笔记。"
        return f"{answer}\n\n{line}" if answer else line
    count = _note_count(result)
    if count is None:
        # No trustworthy total: say nothing rather than invent a number.
        return answer
    answer = _drop_contradicting_note_sentences(answer, count)
    if _answer_states_note_count(answer, count):
        return answer
    scope = f"按「{query}」" if query else "本次"
    line = (f"{scope}搜索到 {count} 篇笔记。" if count
            else f"{scope}没有找到匹配的笔记。")
    return f"{answer}\n\n{line}" if answer else line


def _note_count(result):
    """The verified number of matching notes, or ``None`` when unproven.

    Only a total the search reported counts as proof: the length of a page is not
    a total, so a missing or shortened total yields nothing to state.
    """
    for key in ("matched_total", "total"):
        value = result.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _answer_states_note_count(answer, count):
    """Whether the answer itself already states this note count."""
    text = str(answer or "")
    if not _NOTE_ASK.search(text):
        return False
    if count == 0:
        return bool(_NOTE_EMPTY.search(text))
    totals = _note_totals(text)
    if totals:
        # A stated total must be the verified one; a shown subset is not a total.
        return totals == {str(count)}
    return str(count) in _stated_note_counts(text)


def _stated_note_counts(text):
    """Every note count the text states, as strings."""
    stated = {match.group(1) for match in _NOTE_COUNT_AFTER.finditer(text)}
    stated |= {match.group(1) for match in _NOTE_COUNT_BEFORE.finditer(text)}
    return stated


def _note_totals(text):
    """The note totals the text claims, as strings."""
    totals = {match.group(1) for match in _NOTE_TOTAL_AFTER.finditer(text)}
    totals |= {match.group(1) for match in _NOTE_TOTAL_BEFORE.finditer(text)}
    return totals


def note_query_scope(query, text):
    """Keep a note keyword only when the user's own words attach it to notes.

    One turn can name several resources: "顺便查一下我的笔记，再查一下全校的
    线性代数教学班" asks for every note plus the catalog, so a keyword taken
    from the catalog clause would silently narrow the note search. A keyword
    stays when it sits next to 笔记 in the user's text, or when the user points
    at one course through deixis ("这门课的笔记") and the keyword names that
    course; otherwise the search covers all of the user's notes and the answer
    states that scope.
    """
    query = str(query or "").strip()
    text = str(text or "")
    if not query or not text or not _NOTE_ASK.search(text):
        return query
    attached = (re.search(re.escape(query) + r"[^。；，,\n]{0,8}笔记", text)
                or re.search(r"笔记[^。；，,\n]{0,8}" + re.escape(query), text)
                or _COURSE_REFERENCE.search(text))
    return query if attached else ""


def _contradicts_note_count(sentence, count):
    """Whether this sentence states a note count that the tool contradicts."""
    if not _NOTE_ASK.search(sentence):
        return False
    if count == 0:
        # A search that found nothing cannot be reported as having found notes.
        return bool(_stated_note_counts(sentence))
    if _NOTE_EMPTY.search(sentence):
        return True
    totals = _note_totals(sentence)
    if totals:
        # Every total in the sentence must be the verified one: a wrong total
        # next to the right one still leaves the user with two answers.
        return totals != {str(count)}
    stated = _stated_note_counts(sentence)
    return bool(stated) and str(count) not in stated


def _drop_contradicting_note_sentences(answer, count):
    """Remove sentences whose note count the verified result contradicts.

    A wrong total next to the correct one would leave the user with two answers,
    so the wrong sentence goes and the verified summary takes its place. Sentences
    about other things, and the note details themselves, are kept.
    """
    kept = []
    parts = re.split(r"(?<=[。！？!?\n])", str(answer or ""))
    for part in parts:
        if part.strip() and _contradicts_note_count(part, count):
            continue
        kept.append(part)
    if len(kept) == len(parts):
        # Nothing contradicted: the text stays byte for byte.
        return answer
    return "".join(kept).strip()


def _note_failure_reported(answer):
    """Whether a sentence already reports the note read as incomplete."""
    return any("笔记" in part and ("没有完成" in part or "失败" in part)
               for part in re.split(r"[。！？!?\n]", str(answer or "")))


def _drop_unverified_note_claims(answer):
    """Drop empty-result or count claims a failed search cannot support.

    A failed read proves nothing about the notes, so a claimed "没有找到笔记"
    or a stated count would contradict the failure line that follows. Sentences
    about other resources are kept.
    """
    kept = []
    parts = re.split(r"(?<=[。！？!?\n])", str(answer or ""))
    for part in parts:
        if part.strip() and _NOTE_ASK.search(part) and (
                _NOTE_EMPTY.search(part) or _stated_note_counts(part)):
            continue
        kept.append(part)
    if len(kept) == len(parts):
        return answer
    return "".join(kept).strip()


def _note_result(turn, text=""):
    """The last note search of this turn and the keyword it actually searched.

    The keyword comes from the tool call's own arguments: ``query_key`` in the
    result is an internal fingerprint, not something to show a user. The same
    scope rule the executor applies decides the keyword, so the label matches
    what was really searched even when the call arguments named another
    resource's course.
    """
    found = None
    for function, result in _turn_reads(turn, tools=_NOTE_TOOLS):
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except (TypeError, ValueError):
            arguments = {}
        query = arguments.get("query") if isinstance(arguments, dict) else None
        found = (result, note_query_scope(query, text))
    return found


def _is_first_page(result):
    """Whether this read is the start of its list, not a later page of it."""
    page, offset = page_position(result)
    return page in (None, 1) and offset in (None, 0)


def present_course_candidates(answer, turn, *, selection_resolved=False, count_only=False,
                              suppress=False, text=""):
    """Append the numbered list the user can select from.

    Returns ``(answer, shown, delivered_state)``. ``shown`` is exactly the rows
    printed here and ``delivered_state`` carries the same page, filters and
    flags, so a later "第二个" or "下一页" works from the list the user actually
    saw instead of from whatever page the model read last. ``text`` is the user's
    request: the list it names decides which read is delivered, so a helper read
    of another list cannot take over. A statistics or teacher question never
    creates an invisible candidate list, and a failed or invalidated turn shows
    no list at all.
    """
    if selection_resolved or count_only or suppress:
        return answer, None, None
    requested = requested_list_source(text)
    found = candidates_from_turn(turn, requested)
    if not found:
        return answer, None, None
    if requested and not _is_first_page(found["result"]):
        # A fresh request starts at its first page; a later page the model read is
        # evidence for the answer (counts, totals), never the delivered list.
        return answer, None, None
    if not found["courses"]:
        if found["truncated"]:
            return f"{answer}\n\n搜索结果可能不完整，当前没有可展示的教学班。", None, None
        return answer, None, None
    # Only catalog and followed lists are selectable by ordinal; the personal
    # course list keeps its existing answer-only behaviour.
    if (found["exact_follow"] or found["source"] not in {_SOURCE_CATALOG, _SOURCE_FOLLOWS}):
        return answer, None, None
    # The server owns the numbered list, so a model-written copy of the same
    # classes is dropped when it would compete with the list appended here.
    shown = found["courses"][:_DISPLAY_LIMIT]
    answer = strip_model_course_table(strip_model_candidate_list(answer), shown)
    lines = [f"{index}. {row['name']} · {row['teacher'] or '教师未提供'} · {row['id']}"
             for index, row in enumerate(shown, 1)]
    term_label = f"，{found['term']}" if found["term"] else ""
    header = f"\n\n可选择的教学班（按此顺序{term_label}）："
    tail = ""
    if found["has_more"]:
        tail += "\n\n还有更多教学班，可以说「下一页」继续查看。"
    if found["truncated"]:
        tail += "\n\n搜索结果可能不完整。"
    base = context_from_result({**found["result"], "ok": True}) or {}
    return (f"{answer}{header}\n" + "\n".join(lines) + tail, shown,
            {**base, "courses": shown})


