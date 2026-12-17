import re

from services.note_service import read_notes, user_notes


def normalize_search_text(value):
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def split_search_terms(keyword):
    keyword = normalize_search_text(keyword)
    if not keyword:
        return []

    terms = [keyword]
    if re.search(r"\s", keyword):
        terms.extend(part for part in keyword.split(" ") if part)
    return list(dict.fromkeys(terms))


def note_time_key(note):
    updated_at = str(note.get("updated_at") or "").strip()
    created_at = str(note.get("created_at") or "").strip()
    return (updated_at or created_at, created_at)


def sort_notes_by_time(notes):
    return sorted(notes, key=note_time_key, reverse=True)


def _note_tags(note):
    tags = note.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    return [normalize_search_text(tag) for tag in tags if normalize_search_text(tag)]


def score_note(note, keyword, terms):
    title = normalize_search_text(note.get("title"))
    content = normalize_search_text(note.get("content"))
    course_name = normalize_search_text((note.get("source") or {}).get("course_name"))
    tags = _note_tags(note)
    score = 0
    reasons = []

    if title == keyword:
        score += 150
        reasons.append("标题匹配")
    elif keyword in title:
        score += 100
        reasons.append("标题匹配")

    if keyword in tags:
        score += 120
        reasons.append("标签匹配")
    elif any(keyword in tag for tag in tags):
        score += 80
        reasons.append("标签匹配")

    if keyword in content:
        score += 50
        reasons.append("正文匹配")

    if keyword in course_name:
        score += 100
        reasons.append("课程匹配")

    for term in (term for term in terms if term != keyword):
        if term in title:
            score += 30
            reasons.append("标题部分匹配")
        if any(term in tag for tag in tags):
            score += 20
            reasons.append("标签部分匹配")
        if term in content:
            score += 10
            reasons.append("正文部分匹配")

    return score, "，".join(dict.fromkeys(reasons))


def search_notes_by_keyword(keyword, folder_id=None):
    keyword = normalize_search_text(keyword)
    notes = user_notes(read_notes())

    if folder_id:
        notes = [note for note in notes if str(note.get("folder_id") or "") == str(folder_id)]

    if not keyword:
        return sort_notes_by_time([dict(note) for note in notes])

    terms = split_search_terms(keyword)
    matched = []
    for note in notes:
        match_score, match_reason = score_note(note, keyword, terms)
        if match_score > 0:
            result = dict(note)
            result["match_score"] = match_score
            result["match_reason"] = match_reason
            matched.append(result)
    return sorted(matched, key=lambda note: (note["match_score"], *note_time_key(note)), reverse=True)

