from html import escape
from math import isfinite


def _timestamp(milliseconds):
    seconds, ms = divmod(milliseconds, 1000)
    minutes, sec = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours:02d}:{minute:02d}:{sec:02d}.{ms:03d}"


def transcript_webvtt(segments):
    """Encode normalized, video-relative transcript segments as plain WebVTT cues."""
    cues = []
    for segment in segments:
        start, end = segment["start"] * 1000, segment["end"] * 1000
        if not (isfinite(start) and isfinite(end)):
            continue
        start, end = round(start), round(end)
        text = " ".join(line.strip() for line in segment["text"].splitlines() if line.strip())
        if 0 <= start < end and text:
            cues.append((start, end, escape(text, quote=False)))
    cues.sort(key=lambda cue: cue[0])
    return "WEBVTT\n\n" + "".join(
        f"{_timestamp(start)} --> {_timestamp(end)}\n{text}\n\n" for start, end, text in cues
    )
