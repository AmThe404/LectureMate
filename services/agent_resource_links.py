"""Visible entries selected independently of the tools' internal resource data.

Lists are data, not navigation requests. Only the final successful tool result
can supply a detail entry; disambiguation must explicitly opt in to candidates.
"""

import json
from urllib.parse import quote

from services.tongji_account_service import get_tongji_account_service


def links_from_turn(turn, user_id, *, candidate_note_ids=()):
    if not turn:
        return []
    calls = {}
    links = []
    seen = set()
    results = []

    def add(kind, identifier, label, account_id="", lecture_id=""):
        if not isinstance(identifier, str) or not identifier or len(links) >= 8:
            return
        key = (kind, identifier, account_id, lecture_id)
        if key in seen:
            return
        seen.add(key)
        encoded = quote(identifier, safe="")
        if kind == "note":
            href = f"/api/voice-agent/resources/note/{encoded}"
        else:
            href = f"/api/voice-agent/resources/course/{encoded}?account_id={quote(account_id, safe='')}"
            if lecture_id:
                href += f"&lecture_id={quote(lecture_id, safe='')}"
        links.append({"type": kind, "label": str(label or identifier)[:100], "href": href})

    for message in turn:
        if message["role"] == "user":
            # Never promote historical references into the current response.
            calls.clear()
            results.clear()
        elif message["role"] == "assistant" and message.get("tool_calls"):
            for call in message["tool_calls"]:
                calls[call["id"]] = call["function"]
        elif message["role"] == "tool":
            function = calls.get(message["tool_call_id"])
            if not function:
                continue
            try:
                result = json.loads(message["content"])
                args = json.loads(function["arguments"])
            except (TypeError, ValueError, KeyError):
                continue
            if not isinstance(result, dict) or not isinstance(args, dict):
                continue
            if not result.get("ok"):
                continue
            results.append((function["name"], args, result))
    if not results:
        return []
    if candidate_note_ids:
        # IDs are selected by the server's ambiguity handling, then intersected
        # with this turn's verified search result (never with history or prose).
        search = next((result for name, _, result in reversed(results) if name == "search_notes"), {})
        for note in search.get("notes", []):
            if note.get("id") in candidate_note_ids:
                add("note", note.get("id"), note.get("title"))
        return links
    name, args, result = results[-1]
    if name in {"get_note_detail", "open_note"}:
        add("note", result.get("id"), result.get("title"))
    elif name == "audio_note" and (result.get("task") or {}).get("status") == "completed":
        add("note", result["task"].get("note_id"), "打开音频笔记")
    elif name in {"get_lecture_status", "get_lecture_overview", "get_lecture_notifications",
                  "search_lecture_transcript", "read_lecture_transcript_window"}:
        if result.get("note_id"):
            add("note", result["note_id"], "查看课堂笔记")
        else:
            account_id = args.get("account_id") or get_tongji_account_service().get_active_account(user_id)["id"]
            add("course", args.get("course_id"), f"课次 {args.get('lecture_id')}", account_id, args.get("lecture_id", ""))
    return links
