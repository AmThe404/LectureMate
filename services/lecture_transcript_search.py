"""Find time-aligned evidence in saved classroom transcription segments."""

from bisect import bisect_right
from math import floor
import json
import re


_MAX_WINDOW_SECONDS = 600
_MAX_WINDOW_CHARACTERS = 6000
_DEFAULT_WINDOW_SECONDS = 300


def _segment_row(segment):
    return {"start_seconds": round(segment["start"], 1),
            "end_seconds": round(segment["end"], 1), "text": segment["text"]}


def _next_start(segments, unread, end, duration):
    """Whole second that resumes at the first unread segment, never past it."""
    if unread:
        return floor(segments[unread[0]]["start"])
    return int(end) if end < duration else None


def _window_payload(segments, indices, returned, *, start, end, duration, window_capped, resumed):
    rows = [_segment_row(segments[index]) for index in indices[:returned]]
    unread = indices[returned:]
    covered_end = rows[-1]["end_seconds"] if rows else start
    payload = {
        "start_seconds": round(start, 1),
        "end_seconds": round(end, 1),
        "covered_until_seconds": round(covered_end, 1),
        "duration_seconds": round(duration, 1),
        "segments": rows,
        "text_characters": sum(len(row["text"]) + 1 for row in rows),
        "truncated": bool(unread),
        "window_capped": window_capped,
        "next_start_seconds": _next_start(segments, unread, end, duration),
        "next_cursor": unread[0] if unread else None,
    }
    if resumed:
        payload["resumed_from_seconds"] = round(segments[indices[0]]["start"], 1) if indices else None
    if unread and not rows:
        # One segment alone exceeds the budget. Name it so the caller reports
        # the gap instead of pretending the window was covered.
        payload["unread_segment"] = {"start_seconds": round(segments[unread[0]]["start"], 1),
                                     "end_seconds": round(segments[unread[0]]["end"], 1),
                                     "text_characters": len(segments[unread[0]]["text"])}
    return payload


def transcript_window(segments, start_seconds=0, end_seconds=None, result_limit=None, cursor=None):
    """Return the transcript segments overlapping one bounded playback window.

    The window never exceeds the saved transcript, the per-call character
    budget or the maximum window length, so callers continue from
    ``next_start_seconds`` instead of pretending an unbounded transcript was
    read in full. ``cursor`` resumes a saved read at the index of the first
    segment that was not returned, so a resumed page neither repeats nor skips
    a segment; ``next_cursor`` carries the same index forward. When
    ``result_limit`` is given it bounds the serialized window, timestamps and
    JSON overhead included, and drops whole trailing segments instead of
    letting the caller reject the whole window.
    """
    duration = max((segment["end"] for segment in segments), default=0.0)
    start = max(0.0, float(start_seconds or 0))
    if end_seconds is None:
        end = min(start + _DEFAULT_WINDOW_SECONDS, duration)
    else:
        end = float(end_seconds)
        if end < start:
            raise ValueError("结束时间不能早于开始时间")
        end = min(end, duration)
    end = max(start, end)
    window_capped = end - start > _MAX_WINDOW_SECONDS
    if window_capped:
        end = start + _MAX_WINDOW_SECONDS
    if cursor is None:
        first = 0
    elif type(cursor) is not int or cursor < 0 or cursor > len(segments):
        raise ValueError("续读位置无效")
    else:
        first = cursor
    indices = [index for index in range(first, len(segments))
               if segments[index]["end"] > start and segments[index]["start"] < end]
    returned = 0
    characters = 0
    for index in indices:
        if returned and characters + len(segments[index]["text"]) + 1 > _MAX_WINDOW_CHARACTERS:
            break
        returned += 1
        characters += len(segments[index]["text"]) + 1
    payload = _window_payload(segments, indices, returned, start=start, end=end,
                              duration=duration, window_capped=window_capped,
                              resumed=cursor is not None)
    if result_limit:
        while returned and len(json.dumps(payload, ensure_ascii=False)) > result_limit:
            returned -= 1
            payload = _window_payload(segments, indices, returned, start=start, end=end,
                                      duration=duration, window_capped=window_capped,
                                      resumed=cursor is not None)
    return payload



def search_transcript_segments(segments, query):
    # Match across ASR segment breaks, whitespace, and punctuation while
    # keeping the original spelling and punctuation in the returned excerpt.
    pattern = re.compile(r"[\W_]{0,4}".join(re.escape(char) for char in query if char.isalnum()), re.IGNORECASE)
    starts = []
    offset = 0
    for segment in segments:
        starts.append(offset)
        offset += len(segment["text"]) + 1
    transcript = "\n".join(segment["text"] for segment in segments)
    matches = []
    seen = set()
    for hit in pattern.finditer(transcript):
        first = bisect_right(starts, hit.start()) - 1
        last = bisect_right(starts, hit.end() - 1) - 1
        if (first, last) in seen:
            continue
        if len(matches) == 8:
            return matches, True
        seen.add((first, last))
        start = max(starts[first], hit.start() - 100)
        end = min(starts[last] + len(segments[last]["text"]), hit.end() + 100, start + 320)
        matches.append({
            "start_seconds": segments[first]["start"],
            "end_seconds": segments[last]["end"],
            "text": transcript[start:end],
        })
    return matches, False
