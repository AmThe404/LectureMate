import uuid

from services import ai_service
from services.auth_service import current_user_id, current_username
from services.folder_service import normalize_folder, read_folders, user_folders, write_folders
from services.note_service import find_user_note, read_notes, user_notes
from services.note_service import _note_mutation_lock, check_note_revision, commit_note_changes, note_revision
from utils.time import now_text


DEFAULT_FOLDER_NAME = "其他"
RECOMMENDED_FOLDERS = [
    "课程笔记",
    "会议记录",
    "学习资料",
    "项目讨论",
    "实验报告",
    "生活备忘",
    "待办事项",
    DEFAULT_FOLDER_NAME,
]


FOLDER_KEYWORDS = [
    ("会议记录", ("会议", "开会", "纪要", "议题", "参会", "讨论结果", "会议记录")),
    ("课程笔记", ("课程", "课堂", "老师", "上课", "作业", "考试", "知识点", "课件")),
    ("学习资料", ("学习", "复习", "资料", "阅读", "知识", "概念", "教程", "笔记")),
    ("项目讨论", ("项目", "需求", "开发", "接口", "产品", "迭代", "排期", "方案")),
    ("实验报告", ("实验", "报告", "数据", "样本", "观察", "结论", "步骤", "结果分析")),
    ("待办事项", ("待办", "任务", "todo", "计划", "安排", "提醒", "截止", "完成")),
    ("生活备忘", ("生活", "购物", "吃饭", "天气", "旅行", "家庭", "备忘", "日常")),
]


def is_unclassified_note(note, valid_folder_ids=None):
    folder_id = str((note or {}).get("folder_id") or "").strip()
    if not folder_id or folder_id == "uncategorized":
        return True
    if valid_folder_ids is not None and folder_id not in valid_folder_ids:
        return True
    return False


def clean_folder_name(folder_name):
    name = str(folder_name or "").strip()
    if not name or name in {"未分类", "未分类整理"}:
        return DEFAULT_FOLDER_NAME
    if len(name) > 30:
        name = name[:30].strip()
    return name or DEFAULT_FOLDER_NAME


def folder_name_map(folders):
    return {
        str(folder.get("name") or "").strip().lower(): folder
        for folder in folders
        if str(folder.get("name") or "").strip()
    }


def existing_folder_match(folder_name, folders):
    return folder_name_map(folders).get(clean_folder_name(folder_name).lower())


def choose_existing_or_recommended(name, folders):
    cleaned = clean_folder_name(name)
    existing = existing_folder_match(cleaned, folders)
    if existing:
        return existing.get("name")

    normalized = cleaned.lower()
    for folder in folders:
        folder_name = str(folder.get("name") or "").strip()
        if folder_name and (folder_name.lower() in normalized or normalized in folder_name.lower()):
            return folder_name

    for recommended in RECOMMENDED_FOLDERS:
        if recommended in cleaned or cleaned in recommended:
            return recommended
    return cleaned


def fallback_folder_name(note, folders):
    text = f"{note.get('title', '')}\n{note.get('content', '')}".lower()

    for folder in folders:
        name = str(folder.get("name") or "").strip()
        if name and name.lower() in text:
            return name

    for folder_name, keywords in FOLDER_KEYWORDS:
        if any(keyword.lower() in text for keyword in keywords):
            return folder_name

    return DEFAULT_FOLDER_NAME


def classify_note_folder_name(note, folders):
    existing_names = [folder.get("name") for folder in folders]
    try:
        result = ai_service.classify_folder_name(
            note.get("title"),
            note.get("content"),
            existing_folder_names=existing_names,
        )
        folder_name = choose_existing_or_recommended(result.get("folder_name"), folders)
        return folder_name, None
    except Exception as exc:
        return fallback_folder_name(note, folders), str(exc)


def get_or_create_folder(folder_name, folders, current_folders):
    folder_name = clean_folder_name(folder_name)
    existing = existing_folder_match(folder_name, current_folders)
    if existing:
        return existing, False

    current_time = now_text()
    folder = normalize_folder(
        {
            "id": str(uuid.uuid4()),
            "name": folder_name,
            "user_id": current_user_id(),
            "username": current_username(),
            "created_at": current_time,
            "updated_at": current_time,
        }
    )
    folders.append(folder)
    return folder, True


def auto_classify_unclassified_notes():
    notes = read_notes()
    folders = read_folders()
    current_folders = user_folders(folders)
    valid_folder_ids = {folder.get("id") for folder in current_folders}
    current_notes = user_notes(notes)
    unclassified_notes = [
        note for note in current_notes if is_unclassified_note(note, valid_folder_ids=valid_folder_ids)
    ]

    results = []
    classified_count = 0
    failed_count = 0
    created_folders = []

    for note in unclassified_notes:
        try:
            folder_name, ai_error = classify_note_folder_name(note, current_folders)
            with _note_mutation_lock:
                latest = find_user_note(read_notes(), note["id"])
                if not latest:
                    raise ValueError("笔记已删除或无权访问")
                check_note_revision(latest, note_revision(note))
                fresh_folders = read_folders()
                folder, created = get_or_create_folder(folder_name, fresh_folders, user_folders(fresh_folders))
                if created:
                    write_folders(fresh_folders)
                commit_note_changes(note["id"], note_revision(note), {"folder_id": folder["id"]})
            if created:
                current_folders.append(folder)
                created_folders.append(folder)

            classified_count += 1
            results.append(
                {
                    "note_id": note.get("id"),
                    "title": note.get("title") or "未命名笔记",
                    "folder_id": folder.get("id"),
                    "folder_name": folder.get("name"),
                    "status": "success",
                    "created_folder": created,
                    "ai_fallback": ai_error is not None,
                }
            )
        except Exception as exc:
            failed_count += 1
            results.append(
                {
                    "note_id": note.get("id"),
                    "title": note.get("title") or "未命名笔记",
                    "folder_name": "",
                    "status": "failed",
                    "error": str(exc),
                }
            )

    return {
        "total_unclassified": len(unclassified_notes),
        "classified_count": classified_count,
        "failed_count": failed_count,
        "created_folders": created_folders,
        "results": results,
        "toast": f"已完成 {classified_count} 条未分类笔记的自动分类",
    }


def classify_note_to_folder(note_id, *, expected=None):
    notes = read_notes()
    note = find_user_note(notes, note_id)
    if not note:
        return None, "未找到该笔记"
    if expected is not None:
        check_note_revision(note, expected)

    folders = read_folders()
    current_folders = user_folders(folders)
    folder_name, ai_error = classify_note_folder_name(note, current_folders)
    with _note_mutation_lock:
        latest = find_user_note(read_notes(), note_id)
        if not latest:
            return None, "笔记已删除或无权访问"
        check_note_revision(latest, note_revision(note))
        folders = read_folders()
        folder, created = get_or_create_folder(folder_name, folders, user_folders(folders))
        if created:
            write_folders(folders)
        updated_note = commit_note_changes(note_id, note_revision(note), {"folder_id": folder["id"]})
    return {
        "note": updated_note,
        "note_id": note_id,
        "title": updated_note.get("title") or "未命名笔记",
        "folder_id": folder.get("id"),
        "folder_name": folder.get("name"),
        "created_folder": created,
        "ai_fallback": ai_error is not None,
        "next_action": "show_classify_result",
        "toast": f"已分类到{folder.get('name')}文件夹",
    }, None
