"""Direct classification of unclassified manual notes with concurrency checks."""

import uuid

from services.auto_classify_service import clean_folder_name, classify_note_folder_name, is_unclassified_note
from services.auth_service import current_user_id, current_username
from services.folder_service import normalize_folder, read_folders, write_folders
from services.note_service import (
    NoteConflictError, NoteMoveError, _note_mutation_lock, move_note_to_folder,
    note_move_snapshot, note_revision, read_notes,
)
from utils.time import now_text


def _fail(message, status=409, code=None):
    from services.voice_agent_service import AgentError
    raise AgentError(message, status, code=code)


def _require_owner(user_id):
    if not user_id or current_user_id() != user_id:
        _fail("用户身份不匹配", 403)


def _eligible(note):
    return (note.get("source_type") == "manual" and note.get("note_state") != "deleted"
            and is_unclassified_note(note))


def _matching_folders(folders, name):
    return [folder for folder in folders if folder["name"].strip().casefold() == name.strip().casefold()]


def plan_classification(user_id, note_ids=None):
    """Build an owner-bound snapshot before recommending destinations.

    ``None`` selects every eligible note; an explicit list never broadens its scope.
    Target resolution (including ambiguous titles) belongs to the Agent gateway.
    """
    _require_owner(user_id)
    if note_ids is not None and (not isinstance(note_ids, (list, tuple)) or not note_ids
                                 or any(not isinstance(value, str) or not value for value in note_ids)):
        _fail("分类目标无效", 400)
    with _note_mutation_lock:
        notes = [note for note in read_notes() if note.get("user_id") == user_id]
        folders = [folder for folder in read_folders() if folder.get("user_id") == user_id]
        if note_ids is None:
            selected = [note for note in notes if _eligible(note)]
        else:
            selected = []
            for note_id in dict.fromkeys(note_ids):
                note = next((note for note in notes if note["id"] == note_id and note.get("note_state") != "deleted"), None)
                if note is None:
                    _fail("笔记不存在或无权访问", 404)
                if note.get("source_type") != "manual":
                    _fail("自动分类仅适用于普通笔记，课程笔记不参与分类", code="CLASSIFICATION_MANUAL_ONLY")
                if not is_unclassified_note(note):
                    _fail("该笔记已经分类，不会自动重新移动", code="NOTE_ALREADY_CLASSIFIED")
                selected.append(note)
    if not selected:
        _fail("没有可分类的未分类普通笔记", code="CLASSIFICATION_EMPTY")

    plan_id = uuid.uuid4().hex
    entries, destinations = [], {}
    for note in selected:
        # The recommendation may call DeepSeek. Never hold the note lock here.
        recommended, ai_error = classify_note_folder_name(note, folders)
        name = clean_folder_name(recommended)
        key = name.casefold()
        if key not in destinations:
            matches = _matching_folders(folders, name)
            if len(matches) > 1:
                _fail(f"存在多个同名文件夹「{name}」，请先明确文件夹", code="FOLDER_AMBIGUOUS")
            if matches:
                destination = {"create": False, "folder": matches[0]}
            else:
                # Share one destination identity across this batch. An interrupted
                # note write can safely reuse a folder that was already created.
                timestamp = now_text()
                destination = {"create": True, "folder": normalize_folder({
                    "id": str(uuid.uuid4()), "name": name, "user_id": user_id,
                    "username": current_username(), "created_at": timestamp, "updated_at": timestamp,
                })}
            destinations[key] = destination
        entries.append({"note_id": note["id"], "title": note["title"], "note_hash": note_revision(note),
                        "destination": destinations[key], "ai_fallback": ai_error is not None})
    return {"operation": "classification", "owner_user_id": user_id, "plan_id": plan_id,
            "entries": entries, "total": len(entries)}


def _result(rows, created_folders=None):
    counts = {status: sum(row["status"] == status for row in rows)
              for status in ("classified", "skipped", "conflict", "failed")}
    destinations = {}
    for row in rows:
        if row["status"] == "classified":
            destinations.setdefault(row["folder_name"], []).append(row["title"])
    parts = [f"已将《{titles[0]}》归类到「{name}」。" if len(rows) == 1 else
             f"已将 {len(titles)} 篇笔记归类到「{name}」。" for name, titles in destinations.items()]
    if created_folders:
        parts.append("已创建文件夹" + "、".join(f"「{folder['name']}」" for folder in created_folders) + "。")
    if counts["skipped"]:
        parts.append(f"{counts['skipped']} 篇笔记已分类或不再适用，已跳过。")
    if counts["conflict"]:
        parts.append(f"{counts['conflict']} 篇笔记或目标文件夹已变更，未完成分类，请检查后重试。")
    if counts["failed"]:
        parts.append(f"{counts['failed']} 篇笔记暂时无法分类，请稍后重试。")
    return {"total": len(rows), "classified_count": counts["classified"],
            "skipped_count": counts["skipped"], "conflict_count": counts["conflict"],
            "failed_count": counts["failed"], "results": rows,
            "created_folders": created_folders or [],
            "retry_remaining": bool(counts["conflict"] or counts["failed"]),
            "message": "".join(parts)}


def _row(entry, status, **details):
    return {"note_id": entry["note_id"], "title": entry["title"], "status": status, **details}


def _receipt(note, folders, entry, action_id):
    if not note or note.get("_last_agent_move_action_id") != action_id:
        return None
    planned = entry["destination"]["folder"]
    folder = next((folder for folder in folders if folder["id"] == note.get("folder_id")
                   and folder["user_id"] == note.get("user_id")), None)
    if folder and folder["name"].strip().casefold() == planned["name"].strip().casefold():
        return _row(entry, "classified", folder_id=folder["id"], folder_name=folder["name"])
    return None


def execute_classification(user_id, snapshot):
    """Apply a server snapshot immediately; recheck every note under the write lock."""
    _require_owner(user_id)
    if snapshot.get("owner_user_id") != user_id:
        _fail("无法分类这些笔记", 403)
    action_id = snapshot["plan_id"]
    rows, created_folders = [], []
    for entry in snapshot["entries"]:
        try:
            with _note_mutation_lock:
                notes = read_notes()
                note = next((note for note in notes if note["id"] == entry["note_id"]
                             and note.get("user_id") == user_id and note.get("note_state") != "deleted"), None)
                destination = entry["destination"]
                planned = destination["folder"]
                if not note:
                    rows.append(_row(entry, "conflict", error="笔记已删除或无权访问"))
                    continue
                folders = read_folders()
                receipt = _receipt(note, folders, entry, action_id)
                if receipt:
                    rows.append(receipt)
                    continue
                if not _eligible(note):
                    rows.append(_row(entry, "skipped", error="笔记已分类或不再是普通笔记"))
                    continue
                if note_revision(note) != entry["note_hash"]:
                    rows.append(_row(entry, "conflict", error="笔记内容已更新，请重新分类"))
                    continue
                owned = [folder for folder in folders if folder["user_id"] == user_id]
                matches = _matching_folders(owned, planned["name"])
                existing = next((folder for folder in owned if folder["id"] == planned["id"]), None)
                if ((existing and (existing != planned or len(matches) != 1))
                        or (not existing and (not destination["create"] or len(matches) > 1))):
                    rows.append(_row(entry, "conflict", error="目标文件夹已变更或重名，请检查后重试"))
                    continue
                # A unique owner-bound folder with this exact recommended name
                # may have been created during recommendation. Safely reuse it rather than
                # adding a duplicate; pre-existing folder snapshots stay strict.
                folder = existing or (matches[0] if matches else None)
                if not folder:
                    if any(folder["id"] == planned["id"] for folder in folders):
                        rows.append(_row(entry, "conflict", error="目标文件夹无权访问"))
                        continue
                    write_folders([*folders, planned])
                    created_folders.append({"id": planned["id"], "name": planned["name"]})
                    folder = planned
                move_note_to_folder(user_id, note["id"], folder["id"],
                                    note_move_snapshot(user_id, note["id"], folder["id"]), action_id)
                rows.append(_row(entry, "classified", folder_id=folder["id"], folder_name=folder["name"],
                                 ai_fallback=entry["ai_fallback"]))
        except (NoteConflictError, NoteMoveError):
            rows.append(_row(entry, "conflict", error="笔记或文件夹已变更，请重新分类"))
        except Exception:
            # Never claim a failed write was completed. A new attempt only selects
            # still-unclassified notes, so partial completion is safe to retry.
            try:
                with _note_mutation_lock:
                    saved = next((note for note in read_notes() if note["id"] == entry["note_id"]
                                  and note.get("user_id") == user_id), None)
                    receipt = _receipt(saved, read_folders(), entry, action_id)
            except Exception:
                receipt = None
            rows.append(receipt or _row(entry, "failed", error="暂时无法保存分类，请稍后重试"))
    return _result(rows, created_folders)
