"""Look slide snapshot download for one lecture output directory."""

import json
from pathlib import Path
from urllib.parse import urlparse

from services.storage_service import atomic_write_bytes, atomic_write_json


class SlideServiceError(RuntimeError):
    pass


def _timestamp(seconds):
    seconds = max(0, int(seconds))
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02d}-{minutes:02d}-{seconds:02d}"


def valid_slide_time(value):
    """Keep missing or invalid times unknown instead of inventing a zero."""
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    return value if type(value) in (int, float) and 0 <= value < float("inf") else None


def replay_slide_times(slides, confirmed_zero):
    """Keep original preview indices while sorting video-relative times."""
    timed = []
    for sequence, slide in enumerate(slides, 1):
        timestamp = slide.get("timestamp")
        if type(timestamp) not in (int, float) or valid_slide_time(timestamp) is None:
            continue
        if slide.get("timestamp_valid") is False:
            continue
        if timestamp == 0 and not (slide.get("timestamp_valid") is True or
                                   ("timestamp_valid" not in slide and slide.get("image_url") in confirmed_zero)):
            continue
        timed.append((sequence, slide, timestamp))
    return sorted(timed, key=lambda item: item[2])


class SlideService:
    def download(self, look_service, course_id, lecture_id, output_dir):
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        snapshots = look_service.get_ppt_snapshots(course_id, lecture_id)
        if not snapshots:
            return None
        items = []
        for index, snapshot in enumerate(snapshots, 1):
            image_url = str(snapshot.get("image_url") or "").strip()
            if not image_url:
                continue
            created_sec = valid_slide_time(snapshot.get("created_sec"))
            extension = Path(urlparse(image_url).path).suffix.lower()
            if extension not in {".jpg", ".jpeg", ".png", ".webp"}:
                extension = ".jpg"
            time_label = _timestamp(created_sec) if created_sec is not None else "unknown"
            filename = f"{index:04d}_t{time_label}{extension}"
            target = output / filename
            if not target.exists() or not target.stat().st_size:
                content = look_service.download_snapshot(image_url)
                if not content:
                    raise SlideServiceError("Look 幻灯片快照下载失败")
                atomic_write_bytes(target, content)
            items.append({"timestamp": created_sec, "timestamp_valid": created_sec is not None,
                          "image_url": image_url, "filename": filename})
        if not items:
            return None
        index_path = output / "index.json"
        atomic_write_json(index_path, {"course_id": str(course_id), "lecture_id": str(lecture_id), "items": items})
        return index_path
