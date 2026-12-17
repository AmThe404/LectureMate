import re

from services.llm.business import (
    LLMServiceError,
    classify_note_folder,
    generate_note_metadata,
    generate_note_summary,
    rewrite_note_content,
)


def generate_metadata(content):
    return generate_note_metadata(content)


def classify_folder_name(title, content, existing_folder_names=None):
    return classify_note_folder(title, content, existing_folder_names=existing_folder_names)


def _empty_summary():
    return {"summary": "", "main_points": [], "todos": [], "keywords": []}


def _short_text(value, max_length):
    return re.sub(r"\s+", " ", str(value or "").strip())[:max_length]


def _normalize_summary_items(value, max_items=6, max_length=80):
    if not isinstance(value, list):
        return []

    items = []
    seen = set()
    for item in value:
        text = _short_text(item, max_length)
        if not text or text in seen:
            continue
        seen.add(text)
        items.append(text)
        if len(items) >= max_items:
            break
    return items


def _normalize_summary_keywords(value):
    if not isinstance(value, list):
        return []

    keywords = []
    seen = set()
    for item in value:
        text = _short_text(str(item or "").replace("#", ""), 12)
        if not text or text in seen:
            continue
        seen.add(text)
        keywords.append(text)
        if len(keywords) >= 6:
            break
    return keywords


def _fallback_summary_text(text):
    summary = _short_text(text, 160)
    return summary + ("..." if len(_short_text(text, 10000)) > 160 else "")


def _fallback_sentences(text):
    sentences = [
        _short_text(item, 80)
        for item in re.split(r"(?<=[。！？!?；;])|\n+", str(text or ""))
        if _short_text(item, 80)
    ]
    meaningful = [sentence for sentence in sentences if len(sentence) >= 4]
    return (meaningful or sentences)[:5]


def fallback_summary(text):
    main_points = _fallback_sentences(text)
    todo_words = ("待办", "任务", "完成", "截止", "提交", "安排", "需要", "记得")
    todos = [
        sentence
        for sentence in main_points
        if any(word in sentence for word in todo_words)
    ][:5]
    return {
        "summary": _fallback_summary_text(text),
        "main_points": main_points,
        "todos": todos,
        "keywords": [],
    }


def normalize_summary_result(result, text):
    if not isinstance(result, dict) or not str(result.get('summary') or '').strip():
        raise LLMServiceError('概括结果格式无效，请重试', 502)
    summary = _short_text(result['summary'], 300)
    main_points = _normalize_summary_items(result.get("main_points"))
    todos = _normalize_summary_items(result.get("todos"))
    keywords = _normalize_summary_keywords(result.get("keywords"))
    return {
        "summary": summary,
        "main_points": main_points,
        "todos": todos,
        "keywords": keywords,
    }


def summarize_text(content):
    text = str(content or "").strip()
    if not text:
        return _empty_summary()
    try:
        return normalize_summary_result(generate_note_summary(text), text)
    except Exception as exc:
        raise LLMServiceError('概括未能完成，请稍后重试', 502) from exc


def fallback_rewrite(text):
    cleaned_text = re.sub(r"\s+", " ", str(text or "").strip())
    if not cleaned_text:
        return ""
    return re.sub(r"([。！？!?])\s*", r"\1\n", cleaned_text).strip()


def rewrite_text(content, style="formal", *, instructions=""):
    text = str(content or "").strip()
    if not text:
        return {"style": style, "rewritten_content": ""}
    try:
        rewritten_content = str((rewrite_note_content(text, instructions=instructions) if instructions else rewrite_note_content(text)) or "").strip()
    except Exception:
        if instructions:
            # A punctuation fallback cannot fulfill a requested change of style.
            raise
        rewritten_content = fallback_rewrite(text)
    if not rewritten_content:
        rewritten_content = fallback_rewrite(text)
    return {"style": style, "rewritten_content": rewritten_content}


__all__ = [
    "LLMServiceError",
    "classify_folder_name",
    "generate_metadata",
    "rewrite_text",
    "summarize_text",
]
