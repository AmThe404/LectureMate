"""Find independently sourced coordinate units for a published review point."""

import re


_SYMBOL = r"[A-Z](?:_[A-Za-z0-9]+)?"
_DEFINITION = re.compile(
    rf"以(?P<unit>[A-Za-z\u4e00-\u9fff]{{1,10}})为单位的[^。；\n]{{0,32}}坐标系[，,]"
    rf"坐标记为\s*\$?\(\s*(?P<first>{_SYMBOL})\s*[,，、与]\s*(?P<second>{_SYMBOL})\s*\)\$?"
)
_ASSIGNMENTS = re.compile(
    rf"\s*({_SYMBOL})\s*=\s*([^，,；;。\n]+)[，,]\s*({_SYMBOL})\s*=\s*([^，,；;。\n]+)"
)


def coordinate_unit_definition(quote, content):
    """Return the coordinate pair, unit and source line for a uniquely located definition."""
    if "\n" in quote or "\r" in quote or (definition := _DEFINITION.search(quote)) is None:
        return None
    offset = content.find(quote)
    if offset < 0 or content.find(quote, offset + 1) >= 0:
        return None
    return (definition["first"], definition["second"]), definition["unit"], content.count("\n", 0, offset) + 1


def coordinate_unit_text(pair, unit):
    return f"({','.join(pair)}) 以{unit}为单位"


def _explicit_unit(summary, pair, unit):
    first, second = map(re.escape, pair)
    coordinates = rf"(?<![A-Za-z0-9_])[（(]?\s*{first}\s*[,，、和与]\s*{second}(?![A-Za-z0-9_])\s*[）)]?"
    aliases = r"(?:像素|px|pixels?)" if unit == "像素" else re.escape(unit)
    return re.search(
        rf"{coordinates}\s*(?:的坐标)?\s*(?:均|都)?\s*"
        rf"(?:的?单位(?:是|为)\s*{aliases}|以\s*{aliases}\s*为单位|(?:用|按)\s*{aliases}\s*(?:计量|计|表示))"
        rf"|{coordinates}\s*[（(]\s*(?:单位[：:]?\s*)?{aliases}\s*[）)]"
        rf"|以{aliases}为单位[^。；\n]{{0,30}}(?:坐标记为|坐标为|坐标)\s*{coordinates}",
        summary.replace("$", "").replace("**", ""), re.I,
    )


def _math(text):
    return re.sub(r"\\(?:left|right)\b|[\s$]", "", text)


def _matches_formula(summary, formula, pair):
    scalar_form = re.split(r"[；;。\n]", formula, maxsplit=1)[0]
    match = _ASSIGNMENTS.fullmatch(scalar_form.strip())
    if not match or (match[1], match[3]) != pair:
        return False
    return all(
        re.search(r"(?<![A-Za-z0-9_\\])" + re.escape(_math(expression))
                  + r"(?![A-Za-z0-9_+*/^=−⋅·-]|\.\d|\\(?:cdot|times|frac)\b)", summary)
        for expression in (f"{match[1]}={match[2]}", f"{match[3]}={match[4]}")
    )


def add_coordinate_units(topics, evidence, current_notes, course_id):
    """Return display-only additions for exact, same-note formula and unit evidence."""
    facts = {}
    origins = {}
    for evidence_id, item in evidence.items():
        lecture_id = item.get("lecture_id")
        note = current_notes.get(lecture_id)
        if (note is None or item.get("course_id") != course_id
                or any(item.get(key) != note[key] for key in ("note_id", "note_revision"))):
            continue
        origins[evidence_id] = lecture_id
        definition = coordinate_unit_definition(item.get("source_quote", ""), note["content"])
        if not definition:
            continue
        pair, unit, line = definition
        facts.setdefault((lecture_id, pair, unit), {
            "evidence_id": evidence_id, "line": line, "text": coordinate_unit_text(pair, unit),
        })

    additions = {}
    explicit = set()
    for topic_index, topic in enumerate(topics):
        for point_index, point in enumerate(topic["points"]):
            references = [ref for ref in point["evidence_ids"] if ref in origins]
            if not references:
                continue
            summary = point["summary"]
            math = _math(summary)
            for key in facts:
                lecture_id, pair, unit = key
                same_note = [evidence[ref] for ref in references if origins[ref] == lecture_id]
                if not same_note:
                    continue
                if _explicit_unit(summary, pair, unit):
                    explicit.add(key)
                if key not in additions and any(
                    item.get("condition") and _matches_formula(math, item.get("formula", ""), pair)
                    for item in same_note
                ):
                    additions[key] = topic_index, point_index

    if not additions.keys() - explicit:
        return topics
    result = [{**topic, "points": [dict(point) for point in topic["points"]]} for topic in topics]
    for key, (topic_index, point_index) in additions.items():
        if key not in explicit:
            point = result[topic_index]["points"][point_index]
            point.setdefault("coordinate_units", []).append(facts[key])
    return result
