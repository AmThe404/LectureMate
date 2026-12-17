"""Transcript analysis boundary for traceable canonical notification events."""

from collections.abc import Mapping
from copy import deepcopy
from math import isfinite
from services.processing_diagnostics import log_processing_event, processing_error
import re
import unicodedata


NOTICE_SCOPES = {"class", "individual", "unclear"}
NOTICE_CATEGORIES = {"action", "notice", None}
EVENT_FIELDS = {
    "title", "summary", "action", "channel", "identifier", "deadline", "constraint",
    "consequence", "uncertainty", "category", "scope", "evidence_segment_ids",
}
REQUIRED_EVENT_FIELDS = {"title", "summary", "category", "scope", "evidence_segment_ids"}
OPTIONAL_EVENT_FIELDS = ("action", "channel", "identifier", "deadline", "constraint", "consequence", "uncertainty")
MAX_CLASS_ANALYSIS_LENGTH = 4_000
CLASS_ANALYSIS_CATEGORIES = frozenset({"review", "concept", "method", "property", "example", "summary", "other"})
CLASS_ANALYSIS_LABELS = ("回顾", "新概念", "方法", "重点性质", "例题", "小结", "其他")
MAX_CLASS_ANALYSIS_TOPICS = 8
MAX_NOTICE_TEXT_LENGTH = 1_000
MAX_DEADLINE_LENGTH = 200
MAX_CHUNK_CHARS = 12_000


class AnalysisSchemaError(ValueError):
    """Raised when an LLM response does not match the analysis contract."""


class AnalysisFormatError(AnalysisSchemaError):
    """Raised when the response root shape violates the strict format contract.

    Only format errors consume the single bounded recovery; quality failures
    (empty fields, duplicates, over-density, length) must not. ``reason`` holds
    a fixed diagnostic code that is safe to log without leaking model content.
    """

    def __init__(self, message, reason=None):
        super().__init__(message)
        self.reason = reason


class AnalyzerUnavailableError(RuntimeError):
    """Raised by the default seam until an LLM integration is configured."""


def default_analyzer(_transcript_text, _segments):
    raise AnalyzerUnavailableError("No lecture analyzer has been configured.")


def analyze_lecture(
    transcript_text,
    segments=None,
    analyzer=None,
    repairer=None,
    notification_merger=None,
    notification_merger_repairer=None,
    debug_hook=None,
    notification_coreferencer=None,
    notification_synthesizer=None,
):
    """Return only transcript-grounded notifications; overview comes from notes.md."""
    transcript = _text(transcript_text)
    normalized_segments = _segments_with_ids(segments, transcript)
    analysis_callable = analyzer or default_analyzer
    try:
        chunks = _analysis_chunks(transcript, normalized_segments)
        chunk_results = []
        for index, (chunk_text, chunk_segments) in enumerate(chunks, start=1):
            raw = analysis_callable(chunk_text, chunk_segments)
            result = _validated_local_result(raw, repairer, {segment["segment_id"] for segment in chunk_segments})
            chunk_results.append(result)
            _debug(debug_hook, "chunk", {
                "index": index, "transcript": chunk_text, "segments": chunk_segments,
                "raw_result": raw, "validated_result": result,
            })

        local_events = [event for result in chunk_results for event in result["local_events"]]
        _debug(debug_hook, "merge_input", {"chunks": chunk_results, "local_events": local_events})
        referenced_ids = _deduplicated_ids(local_events)
        segment_by_id = {segment["segment_id"]: segment for segment in normalized_segments}
        referenced_segments = [segment_by_id[segment_id] for segment_id in referenced_ids]
        global_input = {"local_events": local_events, "evidence": referenced_segments}
        _debug(debug_hook, "notification_global_input", global_input)
        if local_events and notification_merger is None:
            raise AnalysisSchemaError("Global notification merger is not configured.")
        raw_global = {"canonical_events": []} if not local_events else notification_merger(local_events, referenced_segments)
        canonical_events = _validated_global_result(
            raw_global, notification_merger_repairer, set(referenced_ids), local_events, referenced_segments
        )
        published, decisions = _resolve_canonical_events(canonical_events, segment_by_id)
        _debug(debug_hook, "notification_finalization", {"canonical_events": canonical_events, "decisions": decisions})
        _debug(debug_hook, "notification_global_output", {
            "input": global_input, "raw_result": raw_global, "canonical_events": canonical_events,
            "published_events": published, "decisions": decisions,
        })
        notifications = _aggregate_related_events(published, notification_coreferencer, notification_synthesizer, debug_hook)
        result = {"notifications": notifications}
        _debug(debug_hook, "merge_output", result)
        return result
    except Exception as error:
        log_processing_event("notification_analysis_exception", stage="analysis", error=error)
        _debug(debug_hook, "analysis_error", {"error_type": type(error).__name__})
        return {"notifications": [], "error": "模型服务请求失败", "failure": processing_error(error, "analysis")}


def validate_local_notification_result(raw_result, allowed_segment_ids=None):
    """Validate a chunk-local notification response before deriving evidence."""
    if not isinstance(raw_result, Mapping) or set(raw_result) != {"local_events"}:
        raise AnalysisSchemaError("Notification result must contain only local_events.")
    events = raw_result.get("local_events")
    if not isinstance(events, list):
        raise AnalysisSchemaError("local_events must be an array.")
    return {"local_events": [
        _validated_event(event, allowed_segment_ids) for event in events
    ]}


def _canonicalize_class_analysis_groups(*analyses, max_length=MAX_CLASS_ANALYSIS_LENGTH):
    """Validate historical groups and guarantee one ordered group per category."""
    ordered = {}
    seen = {}
    for analysis in analyses:
        if not isinstance(analysis, Mapping) or set(analysis) != {"groups"} or not isinstance(analysis["groups"], list):
            raise AnalysisFormatError("class_analysis must contain only a groups array.")
        for group in analysis["groups"]:
            if not isinstance(group, Mapping) or set(group) != {"category", "points"}:
                raise AnalysisSchemaError("class_analysis group must contain category and points only.")
            category, points = group["category"], group["points"]
            if not isinstance(category, str) or category not in CLASS_ANALYSIS_CATEGORIES:
                raise AnalysisSchemaError("class_analysis category is invalid.")
            if not isinstance(points, list) or not points:
                raise AnalysisSchemaError("class_analysis points must be a non-empty array.")
            for point in points:
                if not isinstance(point, str):
                    raise AnalysisSchemaError("class_analysis point must be a string.")
                point = point.strip()
                if not point:
                    continue
                if re.search(r"[\r\n\u2028\u2029]", point) or re.match(r"^(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+)", point):
                    raise AnalysisSchemaError("class_analysis point must be one plain-text knowledge point.")
                if point.startswith(tuple(f"{label}{separator}" for label in CLASS_ANALYSIS_LABELS for separator in ("：", ":"))):
                    raise AnalysisSchemaError("class_analysis point must not repeat a category heading.")
                comparison = re.sub(r"\s+", "", point)
                if comparison not in seen.setdefault(category, set()):
                    ordered.setdefault(category, []).append(point)
                    seen[category].add(comparison)
    groups = [{"category": category, "points": points} for category, points in ordered.items()]
    if not groups or (max_length is not None and sum(len(point) for group in groups for point in group["points"]) > max_length):
        raise AnalysisSchemaError("class_analysis must contain supported knowledge points within the length limit.")
    return {"groups": groups}


def canonicalize_topic_overview(analysis, max_length=MAX_CLASS_ANALYSIS_LENGTH):
    """Validate the strict topic overview produced by the current generator."""
    if not isinstance(analysis, Mapping):
        raise AnalysisFormatError("class_analysis must be a JSON object.", reason="not_object")
    if set(analysis) != {"topics"}:
        raise AnalysisFormatError("class_analysis must contain only a topics array.", reason="unexpected_root_fields")
    if not isinstance(analysis["topics"], list):
        raise AnalysisFormatError("class_analysis topics must be an array.", reason="topics_wrong_type")
    if not analysis["topics"]:
        raise AnalysisFormatError("class_analysis must contain a non-empty topics array.", reason="topics_empty")
    topics = []
    seen_titles = set()
    for topic in analysis["topics"]:
        if not isinstance(topic, Mapping) or set(topic) != {"title", "overview"}:
            raise AnalysisFormatError("class_analysis topic must contain only title and overview.", reason="invalid_topic_fields")
        title = topic["title"].strip() if isinstance(topic["title"], str) else ""
        overview = topic["overview"].strip() if isinstance(topic["overview"], str) else ""
        if not title or not overview:
            raise AnalysisSchemaError("class_analysis topic title and overview must be non-empty strings.")
        title_key = re.sub(r"\s+", "", title).casefold()
        if title_key in seen_titles:
            raise AnalysisSchemaError("class_analysis topic titles must be unique.")
        seen_titles.add(title_key)
        topics.append({"title": title, "overview": overview})
    if len(topics) > MAX_CLASS_ANALYSIS_TOPICS:
        raise AnalysisSchemaError("class_analysis must contain at most 8 topics.")
    if max_length is not None and sum(len(topic["title"]) + len(topic["overview"]) for topic in topics) > max_length:
        raise AnalysisSchemaError("class_analysis must contain supported topics within the length limit.")
    return {"topics": topics}


def canonicalize_class_analysis(*analyses, max_length=MAX_CLASS_ANALYSIS_LENGTH):
    """Validate current topics and historical groups without converting either shape."""
    normalized = []
    for analysis in analyses:
        if isinstance(analysis, Mapping) and "topics" in analysis:
            normalized.append(canonicalize_topic_overview(analysis, max_length=max_length))
        else:
            normalized.append(_canonicalize_class_analysis_groups(analysis, max_length=max_length))
    if not normalized:
        raise AnalysisSchemaError("class_analysis is required.")
    first_shape = next(iter(normalized[0]))
    if any(next(iter(item)) != first_shape for item in normalized):
        raise AnalysisSchemaError("class_analysis formats cannot be mixed.")
    return normalized[0] if len(normalized) == 1 else normalized[-1]


def _without_overview_summary(draft):
    """Deterministically drop the one known redundant root field, nothing else."""
    if isinstance(draft, Mapping) and set(draft) == {"topics", "summary"}:
        return {"topics": draft["topics"]}
    return draft


def _overview_recovery_action(draft):
    """Choose one bounded recovery: reformat existing content or regenerate.

    Reformatting is only attempted when the draft itself carries recoverable
    content; empty drafts are regenerated from notes so no call can invent
    facts without a grounding source.
    """
    if isinstance(draft, Mapping):
        extra = set(draft) - {"topics"}
        if extra and any(draft[field] for field in extra):
            return "repair"
        return "repair" if draft.get("topics") else "regenerate"
    if isinstance(draft, str):
        return "regenerate" if not draft.strip() else "repair"
    if isinstance(draft, list):
        return "repair" if draft else "regenerate"
    return "regenerate"


def build_class_overview(notes_markdown, generator, repairer=None):
    """Validate one strict topic overview grounded exclusively in completed notes.md."""
    if not isinstance(notes_markdown, str) or not notes_markdown.strip():
        raise AnalysisSchemaError("Completed lecture notes are required for class overview.")
    if generator is None:
        raise AnalyzerUnavailableError("Class overview generator is not configured.")
    draft = _without_overview_summary(generator(notes_markdown))
    try:
        return canonicalize_topic_overview(draft)
    except AnalysisFormatError as error:
        if repairer is None:
            raise
        action = _overview_recovery_action(draft)
        log_processing_event("overview_format_recovery", stage="analysis", reason=error.reason, action=action)
        recovered = generator(notes_markdown) if action == "regenerate" else repairer(draft, str(error))
        try:
            overview = canonicalize_topic_overview(_without_overview_summary(recovered))
        except AnalysisSchemaError as failure:
            log_processing_event(
                "overview_recovery_failed", stage="analysis",
                reason=getattr(failure, "reason", None), action=action,
            )
            raise
        log_processing_event("overview_recovery_succeeded", stage="analysis", reason=error.reason, action=action)
        return overview


def _validated_local_result(raw_result, repairer, allowed_segment_ids):
    try:
        return validate_local_notification_result(raw_result, allowed_segment_ids)
    except AnalysisSchemaError as error:
        if repairer is None:
            raise
        return validate_local_notification_result(repairer(raw_result, str(error)), allowed_segment_ids)


def _validated_global_result(raw_result, repairer, allowed_segment_ids, local_events, evidence):
    def validate(value):
        if not isinstance(value, Mapping) or set(value) != {"canonical_events"}:
            raise AnalysisSchemaError("Global notification result must contain only canonical_events.")
        events = value.get("canonical_events")
        if not isinstance(events, list):
            raise AnalysisSchemaError("canonical_events must be an array.")
        return [_validated_event(event, allowed_segment_ids) for event in events]

    try:
        return validate(raw_result)
    except AnalysisSchemaError as error:
        if repairer is None:
            raise
        return validate(repairer(raw_result, str(error), local_events, evidence))


def _validated_event(event, allowed_segment_ids):
    if not isinstance(event, Mapping) or not REQUIRED_EVENT_FIELDS.issubset(event) or set(event) - EVENT_FIELDS:
        raise AnalysisSchemaError("notification event has unexpected or missing fields.")
    title, summary = _limit(_text(event.get("title")), MAX_NOTICE_TEXT_LENGTH), _limit(_text(event.get("summary")), MAX_NOTICE_TEXT_LENGTH)
    if not title or not summary:
        raise AnalysisSchemaError("notification title and summary must be non-empty.")
    if event.get("scope") not in NOTICE_SCOPES:
        raise AnalysisSchemaError("notification.scope is invalid.")
    if event.get("category") not in NOTICE_CATEGORIES:
        raise AnalysisSchemaError("notification.category is invalid.")
    evidence_ids = event.get("evidence_segment_ids")
    if not isinstance(evidence_ids, list) or not evidence_ids or any(not isinstance(value, str) or not value.strip() for value in evidence_ids):
        raise AnalysisSchemaError("evidence_segment_ids must be a non-empty string array.")
    evidence_ids = _deduplicated_ids([{ "evidence_segment_ids": evidence_ids }])
    if allowed_segment_ids is not None and any(segment_id not in allowed_segment_ids for segment_id in evidence_ids):
        raise AnalysisSchemaError("evidence_segment_ids contains an unknown segment.")
    result = {"title": title, "summary": summary, "scope": event["scope"], "category": event.get("category"), "evidence_segment_ids": evidence_ids}
    for field in OPTIONAL_EVENT_FIELDS:
        value = event.get(field)
        if value is not None and not isinstance(value, str):
            raise AnalysisSchemaError(f"notification.{field} must be string or null.")
        if value is not None:
            result[field] = _limit(_text(value), MAX_DEADLINE_LENGTH if field == "deadline" else MAX_NOTICE_TEXT_LENGTH) or None
    return result


def _segments_with_ids(raw_segments, transcript):
    segments = []
    for item in raw_segments or []:
        content = _text(_field(item, "text"))
        if content:
            segments.append({"text": content, "start": _number(_field(item, "start")), "end": _number(_field(item, "end"))})
    if not segments and transcript:
        segments = [{"text": chunk, "start": None, "end": None} for chunk in _text_chunks(transcript)]
    return [{**segment, "segment_id": f"S{index:04d}"} for index, segment in enumerate(segments, start=1)]


def _analysis_chunks(transcript, segments):
    if not segments:
        return [(transcript, [])]
    if len(transcript) <= MAX_CHUNK_CHARS:
        return [(transcript, segments)]
    chunks, current, current_length = [], [], 0
    for segment in segments:
        segment_length = len(segment["text"]) + (1 if current else 0)
        if current and current_length + segment_length > MAX_CHUNK_CHARS:
            chunks.append(current)
            current, current_length = [current[-1]], len(current[-1]["text"])
        current.append(segment)
        current_length += len(segment["text"]) + (1 if len(current) > 1 else 0)
    if current:
        chunks.append(current)
    return [("\n".join(segment["text"] for segment in chunk), chunk) for chunk in chunks]


def _text_chunks(transcript):
    chunks, remaining = [], transcript
    while len(remaining) > MAX_CHUNK_CHARS:
        boundary = max(remaining.rfind(marker, 0, MAX_CHUNK_CHARS) for marker in ("\n", "。", "！", "？"))
        boundary = boundary + 1 if boundary >= 0 else MAX_CHUNK_CHARS
        chunks.append(remaining[:boundary].strip())
        remaining = remaining[boundary:].strip()
    return chunks + ([remaining] if remaining else [])


def _resolve_canonical_events(events, segment_by_id):
    transcript_context = "\n".join(segment["text"] for segment in segment_by_id.values())
    unique = {}
    for event in events:
        signature = tuple(event.get(field) for field in sorted(EVENT_FIELDS - {"evidence_segment_ids"}))
        if signature in unique:
            unique[signature]["evidence_segment_ids"] = _deduplicated_ids([unique[signature], event])
        else:
            unique[signature] = {**event, "evidence_segment_ids": list(event["evidence_segment_ids"])}
    published, decisions = [], []
    # Ground exact duplicates once against their complete evidence union.
    for event in unique.values():
        evidence_ids = event["evidence_segment_ids"]
        evidence = [{"segment_id": segment_id, "text": segment_by_id[segment_id]["text"], "start": segment_by_id[segment_id]["start"], "end": segment_by_id[segment_id]["end"]} for segment_id in evidence_ids]
        starts = [item["start"] for item in evidence if item["start"] is not None]
        ends = [item["end"] for item in evidence if item["end"] is not None]
        source_time = {"start": min(starts) if starts else None, "end": max(ends) if ends else None}
        evidence_text = "\n".join(item["text"] for item in evidence)
        core = {field: event[field] for field in ("title", "summary", "scope", "category", "evidence_segment_ids")}
        reason = "non_class" if event["scope"] != "class" else None
        if reason is None and _has_unsupported_facts(core, evidence_text, transcript_context):
            reason = "unsupported_facts"
        sanitized = dict(event)
        removed_fields = []
        field_reasons = {}
        if reason is None:
            for field in OPTIONAL_EVENT_FIELDS:
                if sanitized.get(field) and _has_unsupported_facts({**core, field: sanitized[field]}, evidence_text, transcript_context):
                    removed_fields.append(field)
                    field_reasons[field] = "unsupported_deadline" if field == "deadline" else "unsupported_facts"
                    del sanitized[field]
            if _has_unsupported_facts(sanitized, evidence_text, transcript_context):
                reason = "unsupported_facts"
        decision = {"title": event["title"], "evidence_segment_ids": evidence_ids, "source_time": source_time,
                    "accepted": reason is None, "reason": reason or ("accepted_with_field_sanitization" if removed_fields else None)}
        if removed_fields:
            decision.update({"removed_fields": removed_fields, "field_reasons": field_reasons})
        decisions.append(decision)
        if reason is not None:
            continue
        published.append({**sanitized, "source_time": source_time, "evidence": evidence})
    return published, decisions


def _fact_text(value):
    """Normalize spelling only, without inferring calendar dates or deadlines."""
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", _text(value))).replace("星期", "周").replace("礼拜", "周")
    digits = dict(zip("零〇一二三四五六七八九两", "001234567892"))

    def numeral(match):
        chars = match.group()
        if all(char in digits for char in chars):
            return "".join(digits[char] for char in chars)
        total, current = 0, 0
        for char in chars:
            if char in digits:
                current = int(digits[char])
            else:
                total += (current or 1) * {"十": 10, "百": 100, "千": 1000}[char]
                current = 0
        return str(total + current)

    text = re.sub(r"(?<![另同每某])[零〇一二三四五六七八九十百千两]+(?=[年月日号点时分秒周题章页次个份道项张组节])", numeral, text)
    text = re.sub(r"周([一二三四五六日天])", lambda match: "周" + digits.get(match[1], "7"), text)
    return re.sub(r"(?<=\d)号", "日", text)


def _has_unsupported_facts(event, evidence_text, transcript_context=None):
    """One deterministic publication check; no semantic verifier or model repair."""
    return _unsupported_fact_reason(event, evidence_text, transcript_context) is not None


def _unsupported_fact_reason(event, evidence_text, transcript_context=None):
    """Describe the existing rejection rule without changing its predicate."""
    source = _fact_text(transcript_context or evidence_text)
    content = "；".join(_fact_text(event.get(field)) for field in ("title", "summary", *OPTIONAL_EVENT_FIELDS))
    normalize_number = lambda value: value.rstrip("0").rstrip(".") if "." in value else value.lstrip("0") or "0"
    source_numbers = {normalize_number(value) for value in re.findall(r"\d+(?:\.\d+)?", source)}
    if any(normalize_number(value) not in source_numbers for value in re.findall(r"\d+(?:\.\d+)?", content)):
        return "UNSUPPORTED_NUMBER"
    anchors = re.findall(r"(?:\d+年)?\d+月\d+日|\d+点\d+分|\d+:\d+(?::\d+)?|\d+(?:年|月|日|点|时|分)|(?:下|本|这|上)?周[1-7]|(?:下|本|这|上)周(?:末)?|月底|月末|明天|后天|今天|节前|节后|课前|课后", content)
    if any(anchor not in source for anchor in anchors):
        return "UNSUPPORTED_TIME"
    # A cutoff asserted in visible prose must be grounded even if the optional deadline is removed.
    temporal = r"(?:\d+月\d+日|\d+日|(?:下|本|这|上)?周(?:[1-7]|末)|[一-龥]{1,2}时间|明天|后天)"
    cutoff = rf"({temporal}(?:之)?(?:前|内))(?=[^。；]{{0,20}}(?:提交|完成|上交|做完|交作业|上传))"
    submits = rf"({temporal})(?=[^。；]{{0,12}}(?:提交|完成|上交|做完|交作业|交报告|上传))"
    claim = "。".join(_fact_text(event.get(field)) for field in ("title", "summary", "action", "constraint", "consequence"))
    for match in (*re.finditer(cutoff, claim), *re.finditer(submits, claim)):
        if _deadline_supported(match[1], claim) and not _deadline_supported(match[1], evidence_text):
            return "UNSUPPORTED_DEADLINE"
    # Do not turn a discussion *about* homework into an instruction to complete it.
    if re.search(r"(?:完成|做完)[^。；]{0,12}作业", _fact_text(event.get("summary"))):
        cited = _fact_text(evidence_text)
        if not re.search(r"(?:完成|做|交|提交|上传|写)[^。；]{0,20}作业|作业[^。；]{0,20}(?:完成|做|交|提交|上传|写)", cited):
            return "UNSUPPORTED_HOMEWORK_ACTION"
    identifier = _fact_text(event.get("identifier"))
    if identifier and identifier not in _fact_text(evidence_text):
        return "UNSUPPORTED_IDENTIFIER"
    deadline = _fact_text(event.get("deadline"))
    if deadline:
        if not _deadline_supported(deadline, evidence_text):
            return "UNSUPPORTED_DEADLINE"
    return None


def _deadline_supported(deadline, evidence_text):
    normalize_bound = lambda value: re.sub(r"之前|以前", "前", re.sub(r"之内|以内", "内", value))
    value = normalize_bound(_fact_text(deadline))
    # Consecutive utterances can split a time phrase from its completing action.
    clauses = [normalize_bound(_fact_text(clause)) for clause in re.split(r"[。；;，,！？]", evidence_text)]
    next_time = r"(?:\d+月\d+日|\d+日|(?:下|本|这|上)?周(?:[1-7]|末)|[一-龥]{1,2}时间|明天|后天)"
    for clause in clauses:
        for match in re.finditer(re.escape(value), clause):
            suffix = clause[match.end():]
            boundary = re.search(next_time, suffix)
            if boundary:
                suffix = suffix[:boundary.start()]
            prefix = clause[max(0, match.start() - 12):match.start()]
            if re.search(r"截止|截至|最晚|最后期限|提交时间", prefix) or re.search(r"截止|截至|最晚|提交|完成|做完|上交|上传|交", suffix[:16]):
                return True
    return False


def _deduplicated_ids(events):
    result = []
    for event in events:
        for value in event.get("evidence_segment_ids", []):
            if value not in result:
                result.append(value)
    return result


def _aggregate_related_events(events, coreferencer=None, synthesizer=None, debug_hook=None):
    """Cluster one lecture globally, then synthesize one reminder per validated group."""
    if not events:
        return []
    if coreferencer is None or synthesizer is None:
        raise AnalysisSchemaError("Notification coreferencer and synthesizer must be configured.")
    indexed = [{"event_id": f"e{index}", **deepcopy(event)} for index, event in enumerate(events, start=1)]
    raw = coreferencer(deepcopy(indexed))
    if not isinstance(raw, Mapping) or set(raw) != {"groups"} or not isinstance(raw["groups"], list) or not raw["groups"]:
        raise AnalysisSchemaError("Notification coreference groups are invalid.")
    by_id = {item["event_id"]: item for item in indexed}
    seen_ids, group_ids, groups = set(), set(), []
    for group in raw["groups"]:
        if not isinstance(group, Mapping) or set(group) != {"group_id", "member_ids", "suggested_title"}:
            raise AnalysisSchemaError("Notification coreference group has invalid fields.")
        group_id, member_ids, title = group["group_id"], group["member_ids"], group["suggested_title"]
        if not isinstance(group_id, str) or not group_id.strip() or group_id in group_ids:
            raise AnalysisSchemaError("Notification coreference group_id is invalid or duplicated.")
        if not isinstance(title, str) or not title.strip() or len(title) > MAX_NOTICE_TEXT_LENGTH:
            raise AnalysisSchemaError("Notification coreference title is invalid.")
        if not isinstance(member_ids, list) or not member_ids or any(not isinstance(member, str) or member not in by_id or member in seen_ids for member in member_ids) or len(set(member_ids)) != len(member_ids):
            raise AnalysisSchemaError("Notification coreference member_ids are invalid or duplicated.")
        group_ids.add(group_id)
        seen_ids.update(member_ids)
        related = [by_id[member] for member in member_ids]
        related.sort(key=lambda event: (event["source_time"]["start"] is None, event["source_time"]["start"] or 0, int(event["event_id"][1:])))
        groups.append((title.strip(), [{key: value for key, value in event.items() if key != "event_id"} for event in related],
                       min(int(member[1:]) for member in member_ids)))
    if seen_ids != set(by_id):
        raise AnalysisSchemaError("Notification coreference omitted canonical events.")
    groups.sort(key=lambda group: (group[1][0]["source_time"]["start"] is None,
                                   group[1][0]["source_time"]["start"] or 0, group[2]))
    _debug(debug_hook, "notification_coreference", {"input": indexed, "raw_result": raw})
    notifications = []
    for group_index, (label, related, _) in enumerate(groups, start=1):
        # The suggested title is only a naming hint; a canonical title is grounded input.
        text = synthesizer({"topic": related[0]["title"], "canonical_events": deepcopy(related)})
        if not isinstance(text, Mapping) or not isinstance(text.get("title"), str) or not isinstance(text.get("summary"), str):
            raise AnalysisSchemaError("Final synthesis must return a title and summary for this topic.")
        title, summary = _text(text["title"]), _text(text["summary"])
        if not title or not summary or len(title) > MAX_NOTICE_TEXT_LENGTH or len(summary) > MAX_NOTICE_TEXT_LENGTH:
            raise AnalysisSchemaError("Final synthesis title or summary is invalid.")
        evidence_by_id = {item["segment_id"]: item for event in related for item in event["evidence"]}
        evidence_ids = _deduplicated_ids(related)
        evidence = [dict(evidence_by_id[segment_id]) for segment_id in evidence_ids]
        source_text = "\n".join([*(item["text"] for item in evidence), *(str(event.get(field) or "") for event in related for field in ("title", "summary", "action", "channel", "identifier", "deadline", "constraint", "consequence", "uncertainty"))])
        reason = _unsupported_fact_reason({"title": title, "summary": summary}, source_text, source_text)
        if reason:
            fields = [field for field, value in (("title", title), ("summary", summary))
                      if _has_unsupported_facts({field: value}, source_text, source_text)]
            missing = not evidence or not any(_text(item.get("text")) for item in evidence)
            details = {
                "reason_code": "MISSING_EVIDENCE" if missing else reason,
                "rule_code": reason, "field_type": "_and_".join(fields) or "title_and_summary",
                "group_index": group_index, "event_count": len(related),
                "evidence_ids": ",".join(segment_id for segment_id in evidence_ids[:64]
                                         if re.fullmatch(r"S[0-9]{1,8}", segment_id)) or "none",
                "evidence_count": len(evidence_ids),
                # These are triage hints, not a semantic finding about the model.
                "assessment": "missing_evidence" if missing else "model_added_candidate" if reason == "UNSUPPORTED_NUMBER" else "rule_review_required",
            }
            error = AnalysisSchemaError("Final synthesis introduced unsupported facts.")
            error.validation_details = details
            log_processing_event("notification_validation_rejected", stage="analysis", error=error, **details)
            _debug(debug_hook, "notification_validation_rejected", details)
            raise error
        if len(related) == 1:
            notifications.append({**related[0], "title": title, "summary": summary})
            continue
        starts = [item["start"] for item in evidence if item["start"] is not None]
        ends = [item["end"] for item in evidence if item["end"] is not None]
        notification = {
            "title": title, "summary": summary,
            "scope": "class", "category": "action" if any(event.get("category") == "action" for event in related) else "notice",
            "evidence_segment_ids": evidence_ids, "evidence": evidence,
            "source_time": {"start": min(starts) if starts else None, "end": max(ends) if ends else None},
        }
        # Keep every distinct structured fact, including conflicting or uncertain values.
        for field in ("action", "channel", "identifier", "deadline", "constraint", "consequence", "uncertainty"):
            values = list(dict.fromkeys(event[field] for event in related if event.get(field)))
            if values:
                if field == "channel" or len(values) == 1 and all(event.get(field) == values[0] for event in related):
                    notification[field] = "\n".join(values)
                else:
                    notification[field] = "\n".join(dict.fromkeys(f"{event['title']}：{event[field]}" for event in related if event.get(field)))
        notifications.append(notification)
    return notifications


def _debug(hook, event, payload):
    if hook is not None:
        hook(event, payload)


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) else None


def _field(value, field_name):
    return value.get(field_name) if isinstance(value, Mapping) else getattr(value, field_name, None)


def _text(value):
    return str(value or "").strip()


def _limit(value, maximum):
    return value[:maximum]
