"""Durable, owner-bound confirmation intents with explicit business handlers."""

import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

from services.storage_service import atomic_write_json
from utils.config import DATA_ROOT


_lock = threading.RLock()
_leases = {}
_execution_condition = threading.Condition(_lock)
_executing = set()


class ActionError(RuntimeError):
    def __init__(self, message, status=409, *, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


class RetryableActionError(ActionError):
    """A note save failed with authoritative evidence that nothing was written."""


class MoveNoteAction:
    allowed_params = frozenset({"note_id", "folder_id"})

    def resolve(self, user_id, args):
        from services.note_service import NoteMoveError, note_move_snapshot
        try:
            snapshot = note_move_snapshot(user_id, args["note_id"], args["folder_id"])
        except NoteMoveError as exc:
            raise ActionError(str(exc), 409) from exc
        return {"title": "移动笔记：" + snapshot["note_title"][:90], "target": args["note_id"],
                "params": dict(args), "snapshot": snapshot,
                "impact": (f"从「{snapshot['from_name'][:20]}」移动至「{snapshot['to_name'][:20]}」"
                           f"（目标文件夹 ID：{args['folder_id']}）；不修改笔记内容。")}

    def execute(self, user_id, target, params, snapshot, action_id):
        from services.note_service import NoteMoveError, move_note_to_folder
        try:
            return move_note_to_folder(user_id, target, params["folder_id"], snapshot, action_id)
        except NoteMoveError as exc:
            raise ActionError(str(exc), 409) from exc

    def reconcile(self, item):
        from services.note_service import reconcile_note_move
        return reconcile_note_move(item["owner_user_id"], item["target"], item["params"]["folder_id"],
                                   item["action_id"], item["snapshot"])


class RetryFailedTaskAction:
    allowed_params = frozenset({"task_id"})

    def resolve(self, user_id, args):
        from services.processing_task_runtime import get_processing_task_service
        try:
            task, snapshot = get_processing_task_service().retry_preview(args["task_id"], user_id)
        except ValueError as exc:
            raise ActionError(str(exc), getattr(exc, 'status', 409), code=getattr(exc, 'code', None)) from exc
        if task is None:
            raise ActionError("任务不存在或无权访问", 404)
        display = task.get("display") or {}
        source = task["source"]
        course = str(display.get("course_name") or source["course_id"])
        review = task.get("task_type") == "course_review"
        lecture_id = source.get("lecture_id")
        lecture = "复习提纲" if review else str(display.get("lecture_name") or lecture_id or "")
        cost = "可能重新消耗下载、ASR 和 LLM 计算" if task["operation"] in {"process", "reprocess"} else "可能重新消耗 LLM 生成计算"
        labels = {"course_name": "" if course == source["course_id"] else course,
                  "lecture_name": "" if lecture == lecture_id else lecture,
                  "operation": task["operation"]}
        impact = ("重新排队原任务，复用版本仍匹配的课次证据，再归纳课程提纲。"
                  if review else f"原操作 {task['operation']}，状态 {task['status']}；{cost}。只重新排队原任务，不保证笔记生成成功。")
        return {"title": f"重试任务：{course[:48]} / {lecture[:48]}", "target": task["id"],
                "params": {"task_id": task["id"]}, "snapshot": {**snapshot, "display": labels},
                "impact": impact}

    def execute(self, user_id, target, params, snapshot, action_id):
        from services.processing_task_runtime import enqueue_processing_task, get_processing_task_service
        from services.processing_task_service import TaskRetryNotQueuedError
        service = get_processing_task_service()
        try:
            expected = {key: snapshot[key] for key in ("task_hash", "manifest_hash")}
            task = service.retry(target, user_id, enqueue=enqueue_processing_task, expected=expected, action_id=action_id)
        except ValueError as exc:
            raise ActionError(str(exc), getattr(exc, 'status', 409), code=getattr(exc, 'code', None)) from exc
        except TaskRetryNotQueuedError as exc:
            raise ActionError(str(exc), 503, code=getattr(exc.__cause__, 'code', 'LECTURE_TASK_CREATE_FAILED')) from exc
        if task is None:
            raise ActionError("任务不存在或无权访问", 404)
        current = service.get_owned(target, user_id) or task
        return {"task_id": target, "status": current["status"], "operation": current["operation"]}

    def reconcile(self, item):
        from services.processing_task_runtime import get_processing_task_service
        task = get_processing_task_service().get_owned(item["target"], item["owner_user_id"])
        if not task or task.get("last_retry_action_id") != item["action_id"] or not task.get("last_retry_accepted"):
            return None
        return {"task_id": task["id"], "status": task["status"], "operation": task["operation"]}


class ProcessLectureAction:
    allowed_params = frozenset({"account_id", "course_id", "lecture_id"})

    def __init__(self, operation="process"):
        self.operation = operation

    def resolve(self, user_id, args):
        from services.lecture_processing_admission import processing_preflight
        try:
            details = processing_preflight(user_id, args, self.operation)
        except (ValueError, RuntimeError) as exc:
            from services.tongji_account_service import TongjiAccountError
            from services.agent_feedback_service import error_presentation
            status = 403 if isinstance(exc, TongjiAccountError) else getattr(exc, 'status', 409)
            code = getattr(exc, 'code', None) or 'LECTURE_STATUS_UNAVAILABLE'
            raise ActionError(error_presentation(exc, fallback_code=code)['message'], status, code=code) from exc
        label = '开始处理课堂回放' if self.operation == 'process' else '从头重新处理课堂回放'
        display = details['display']
        return {'title': f"{label}：{display['course_name']} / {display['lecture_name']}",
                'target': args['lecture_id'], 'params': dict(args),
                'snapshot': {**details['snapshot'], 'display': display},
                'impact': '获取课程回放、提取音频、执行 ASR 并生成笔记；可能耗时较长并产生 API 调用开销。'}

    def execute(self, user_id, target, params, snapshot, action_id):
        from routes.look_routes import enqueue_lecture_processing_task
        try:
            task, _ = enqueue_lecture_processing_task(user_id, **params, operation=self.operation,
                action_id=action_id, expected=snapshot,
                validate=lambda: self.resolve(user_id, params)['snapshot'])
        except (ValueError, RuntimeError, OSError) as exc:
            from services.agent_feedback_service import error_presentation
            code = getattr(exc, 'code', None) or 'LECTURE_TASK_CREATE_FAILED'
            raise ActionError(error_presentation(exc, fallback_code=code)['message'],
                              getattr(exc, 'status', 503), code=code) from exc
        return {'task_id': task['id'], 'status': task['status'], 'operation': task['operation']}

    def reconcile(self, item):
        from services.processing_task_runtime import get_processing_task_service
        for task in get_processing_task_service().list_owned(item['owner_user_id']):
            if task.get('processing_action_id') == item['action_id'] and task.get('processing_accepted'):
                return {'task_id': task['id'], 'status': task['status'], 'operation': task['operation']}
        return None


class RegenerateLectureNoteAction:
    allowed_params = frozenset({"account_id", "course_id", "lecture_id"})

    def resolve(self, user_id, args):
        from routes.look_routes import regeneration_preflight
        from services.processing_task_runtime import get_processing_task_service
        try:
            details = regeneration_preflight(user_id, args["account_id"], args["course_id"], args["lecture_id"], require_active_note=True)
            source = dict(args)
            if any(task.get("source") == source and task.get("status") in {"queued", "running"}
                   for task in get_processing_task_service().list_owned(user_id)):
                raise ActionError("该课次已有活跃任务，不能同时重新生成")
        except (ValueError, RuntimeError) as exc:
            if isinstance(exc, ActionError):
                raise
            raise ActionError(str(exc), getattr(exc, 'status', 409), code=getattr(exc, 'code', None)) from exc
        display = details["display"]
        return {"title": f"重新生成课堂笔记：{display['course_name'][:48]} / {display['lecture_name'][:48]}",
                "target": args["lecture_id"], "params": source, "snapshot": details["snapshot"],
                "impact": "使用已保存转写与课件重新运行 LLM，可能产生计算费用；不重新转写音频，不立即改变原笔记。"}

    def execute(self, user_id, target, params, snapshot, action_id):
        from routes.look_routes import regeneration_preflight
        from services.processing_task_runtime import enqueue_processing_task, get_processing_task_service
        from services.processing_task_service import TaskRetryNotQueuedError
        try:
            task, _created = get_processing_task_service().enqueue_regeneration(
                user_id, params,
                validate=lambda: regeneration_preflight(user_id, params["account_id"], params["course_id"], target, require_active_note=True),
                enqueue=enqueue_processing_task, expected=snapshot, action_id=action_id,
            )
        except ValueError as exc:
            raise ActionError(str(exc), getattr(exc, 'status', 409), code=getattr(exc, 'code', None)) from exc
        except TaskRetryNotQueuedError as exc:
            raise ActionError(str(exc), 503, code=getattr(exc.__cause__, 'code', 'LECTURE_TASK_CREATE_FAILED')) from exc
        current = get_processing_task_service().get_owned(task["id"], user_id) or task
        return {"task_id": task["id"], "status": current["status"], "operation": current["operation"]}

    def reconcile(self, item):
        from services.processing_task_runtime import get_processing_task_service
        source = item["params"]
        for task in get_processing_task_service().list_owned(item["owner_user_id"]):
            if task.get("regenerate_action_id") == item["action_id"] and task.get("source") == source and task.get("regenerate_accepted"):
                return {"task_id": task["id"], "status": task["status"], "operation": task["operation"]}
        return None


class DeleteLookNoteAction:
    allowed_params = frozenset({"note_id"})

    def resolve(self, user_id, args):
        from services.note_service import LookNoteDeleteError, look_note_delete_snapshot
        try:
            snapshot = look_note_delete_snapshot(user_id, args["note_id"])
        except LookNoteDeleteError as exc:
            raise ActionError(str(exc), exc.status) from exc
        return {"title": "逻辑删除课堂笔记：" + snapshot["title"][:90], "target": args["note_id"],
                "params": {"note_id": args["note_id"]}, "snapshot": snapshot,
                "impact": "从笔记列表和详情隐藏；不清理课堂原始产物，不代表文件已彻底销毁，既有产物链接仍可能访问。"
                          "恢复取决于 Look 账号权限及完整有效的课堂产物，不保证随时可撤销。"}

    def execute(self, user_id, target, params, snapshot, action_id):
        from services.note_service import LookNoteDeleteError, delete_look_note_controlled
        try:
            result = delete_look_note_controlled(user_id, target, snapshot, action_id)
        except LookNoteDeleteError as exc:
            raise ActionError(str(exc), exc.status) from exc
        return {key: value for key, value in result.items() if key != "deletion_token"}

    def reconcile(self, item):
        from services.note_service import reconcile_look_note_delete
        result = reconcile_look_note_delete(item["owner_user_id"], item["target"], item["action_id"])
        return {key: value for key, value in result.items() if key != "deletion_token"} if result else None


class SaveNoteResultAction:
    allowed_params = frozenset({"note_id", "result_id", "mode", "conversation_id"})
    modes = frozenset({"append", "insert", "replace", "version"})
    operations = frozenset({"summarize", "rewrite", "edit", "explain"})

    def resolve(self, user_id, args):
        from services.agent_note_service import _owned_note, _fingerprint
        from services.agent_conversation_service import ConversationError, conversation_store
        try:
            result = conversation_store.get_note_result(user_id, args["conversation_id"], args["result_id"])
        except ConversationError as exc:
            raise ActionError(str(exc), exc.status) from exc
        if result["operation"] not in self.operations:
            raise ActionError("该处理结果已不可保存，请重新处理笔记", 400)
        note = _owned_note(user_id, args["note_id"])
        if result.get('source_message_id'):
            reference = conversation_store.get_reply_reference(user_id, args['conversation_id'], result['source_message_id'])
            if reference.get('note_id'):
                origin = _owned_note(user_id, reference['note_id'])
                if (origin.get('source_type') == note.get('source_type') == 'look'
                        and origin['source']['account_id'] != note['source']['account_id']):
                    raise ActionError('讲解来源与目标账号不一致，请重新选择内容', 409)
        if result["note_id"] != note["id"] or result["note_hash"] != _fingerprint(note):
            raise ActionError("笔记或权限已变化，请重新处理并发起保存", 409, code="NOTE_CONFLICT")
        selection = result.get('selection')
        if selection and note['content'][selection['start']:selection['end']] != result['source_text']:
            raise ActionError('目标内容已变化，请重新生成改写预览', 409, code='NOTE_CONFLICT')
        mode = args["mode"]
        if mode not in self.modes:
            raise ActionError("保存位置无效", 400)
        if result['operation'] in {'edit', 'explain'}:
            from services.note_rewrite_target import TargetError, validate_edit_replacement
            if mode != result.get('edit_mode', 'replace'):
                raise ActionError('编辑方式与预览不一致，请重新生成提案', 409)
            try:
                validate_edit_replacement(selection, result['text'], mode)
            except TargetError as exc:
                raise ActionError(str(exc), 409, code='NOTE_EDIT_INVALID') from exc
        if mode == 'insert' and not selection:
            raise ActionError('插入位置不明确，请指定段落或章节', 409)
        if mode == "version" and result["operation"] != "rewrite":
            raise ActionError("该结果不支持所选保存位置", 400)
        labels = {"append": "追加到正文末尾", "insert": '插入到' + (selection.get('label', '选区') if selection else '指定位置') + '之后',
                  "replace": '替换' + selection.get('label', '选区') if selection else "覆盖整篇正文",
                  "version": "保存为改写版本（正文不变）"}
        return {"title": f"保存处理结果：{note['title'][:70]}", "target": note["id"], "params": dict(args),
                "snapshot": result, "impact": labels[mode] + "；执行前再次校验笔记，保留原文版本，确认后才写入。"}

    def execute(self, user_id, target, params, snapshot, action_id):
        from services.agent_note_service import _fingerprint
        from services.note_service import (_note_mutation_lock, append_note_rewrite_version, find_user_note,
                                           read_notes, commit_note_changes,
                                           note_revision, NoteConflictError)
        from utils.time import now_text
        with _note_mutation_lock:
            # Same lock as the editor and replacement service; reject edits after proposal creation.
            self.resolve(user_id, params)
            notes = read_notes()
            note = find_user_note(notes, target)
            if not note or _fingerprint(note) != snapshot["note_hash"]:
                raise ActionError("笔记已变化，请重新处理", 409, code="NOTE_CONFLICT")
            original = note["content"]
            mode, text = params["mode"], snapshot["text"]
            if mode in {"append", "insert", "replace"}:
                append_note_rewrite_version(notes, target, original)
                selection = snapshot["selection"]
                if mode == "append":
                    content = self._insert(original, len(original), text)
                elif mode == 'insert':
                    content = self._insert(original, selection['end'], text)
                elif selection:
                    content = original[:selection["start"]] + text + original[selection["end"]:]
                else:
                    content = text
            else:
                content = original
            updated, _version = append_note_rewrite_version(notes, target, text)
            updated["rewrite_versions"][-1]["id"] = action_id
            updated["content"] = content
            if mode in {"append", "insert", "replace"} and updated.get("source_type") == "look":
                updated["content_origin"] = "user_modified"
            updated["updated_at"] = now_text()
            try:
                commit_note_changes(target, note_revision(note), next(item for item in notes if item["id"] == target))
            except NoteConflictError as exc:
                raise ActionError(str(exc), exc.status, code="NOTE_CONFLICT") from exc
            except OSError as exc:
                # A write may have completed before an I/O error was reported.
                # Only offer retry when the authoritative note is still unchanged.
                current = find_user_note(read_notes(), target)
                if current and _fingerprint(current) == snapshot["note_hash"]:
                    raise RetryableActionError("保存失败，原笔记未修改，请重试", 503, code="NOTE_SAVE_RETRYABLE") from exc
                raise
            return {"note_id": target, "mode": mode, "saved": True}

    @staticmethod
    def _insert(original, position, text):
        """Add a prose block without changing any existing character or line ending."""
        newline = '\r\n' if '\r\n' in original else '\n'
        left, right = original[:position], original[position:]
        before = '' if not left or left.endswith(newline * 2) else newline if left.endswith(newline) else newline * 2
        after = '' if not right or right.startswith(newline * 2) else newline if right.startswith(newline) else newline * 2
        return left + before + text + after + right

    def reconcile(self, item):
        from services.agent_note_service import _owned_note
        note = _owned_note(item["owner_user_id"], item["target"])
        if any(v["id"] == item["action_id"] for v in note["rewrite_versions"]):
            return {"note_id": item["target"], "mode": item["params"]["mode"], "saved": True}
        return None


def _process_lease(path):
    """Hold an OS lock for this process's lifetime; other worker processes fail closed."""
    path = str(path.resolve())
    with _lock:
        if path in _leases:
            return _leases[path]
        lock_file = Path(path + ".lock")
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_file, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                if not handle.read(1):
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            handle.close()
            return False
        _leases[path] = handle
        return handle


class ActionStore:
    ttl_seconds = 600
    result_seconds = 86400
    max_pending = 5

    def __init__(self, path=None, handlers=None, clock=None):
        self.path = Path(path or DATA_ROOT / "data" / "agent_actions.json")
        # Handlers must be explicitly registered; no dynamic function lookup.
        self.handlers = handlers or {}
        self.clock = clock or time.time
        self._lease = None

    def _ensure_lease(self):
        if self._lease is None:
            self._lease = _process_lease(self.path)
        if not self._lease:
            raise ActionError("多进程部署不支持 Agent 操作确认", 503)

    def close(self):
        """Release the process lease when shutting down a test store."""
        with _lock:
            handle = _leases.pop(str(self.path.resolve()), None)
            if handle:
                handle.close()
            self._lease = None

    def _read(self):
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ActionError("操作记录无效", 503)
        return data

    def _write(self, items):
        atomic_write_json(self.path, items)

    def _refresh(self, items):
        now = self.clock()
        changed = False
        for item in items:
            if self._execution_key(item["action_id"]) in _executing:
                # A status reader must not reconcile work still running in this
                # process as though the executor had been interrupted.
                continue
            if item["status"] == "pending" and now >= item["expires_at"]:
                item["status"] = "expired"
                changed = True
            elif item["status"] in {"executing", "unknown"} and self.handlers.get(item["type"]):
                handler = self.handlers.get(item["type"])
                try:
                    result = handler.reconcile(item) if handler and hasattr(handler, "reconcile") else None
                except Exception:
                    result = None
                old_status = item["status"]
                item["status"] = "succeeded" if isinstance(result, dict) else "unknown"
                item["result"] = result if isinstance(result, dict) else None
                item["error"] = None if result else "执行被中断，业务效果待核对；不会自动重试"
                if result:
                    item["retain_until"] = max(item["retain_until"], now + self.result_seconds)
                changed = changed or old_status != item["status"] or bool(result)
            elif item["status"] == "executing":
                item["status"] = "unknown"
                item["error"] = "执行被中断，业务效果待核对；不会自动重试"
                changed = True
        retained = [item for item in items if item.get("retain_until", 0) > now
                    or self._execution_key(item["action_id"]) in _executing]
        if changed or len(retained) != len(items):
            self._write(retained)
        return retained

    @staticmethod
    def _public(item):
        from services.agent_feedback_service import action_presentation
        visible = {key: item[key] for key in (
            "action_id", "conversation_id", "type", "title", "target", "impact",
            "created_at", "expires_at", "status", "result", "error"
        )}
        visible["presentation"] = action_presentation(item)
        if item["type"] in {"regenerate_lecture_note", "process_lecture", "reprocess_lecture"}:
            visible["resources"] = {key: item["params"][key] for key in ("account_id", "course_id", "lecture_id")}
        elif item["type"] == "delete_look_note":
            visible["resources"] = item["snapshot"]["source"]
            visible["note_title"] = item["snapshot"]["title"]
            visible["course_name"] = item["snapshot"]["course_name"]
            visible["lecture_name"] = item["snapshot"]["lecture_name"]
        elif item["type"] == "save_note_result":
            visible["preview"] = item["snapshot"]["text"]
            visible["result_id"] = item["params"]["result_id"]
            visible["mode"] = item["params"]["mode"]
            visible["operation"] = item["snapshot"]["operation"]
            visible["note_title"] = item["title"].removeprefix("保存处理结果：")
        return visible

    def _available(self, item):
        return item["type"] in self.handlers and (
            item["type"] != "save_note_result" or (
                item["params"].get("mode") in SaveNoteResultAction.modes
                and item["snapshot"].get("operation") in SaveNoteResultAction.operations))

    def _owned(self, items, user_id, conversation_id, action_id):
        item = next((entry for entry in items if entry["action_id"] == action_id
                     and entry["owner_user_id"] == user_id
                     and entry["conversation_id"] == conversation_id), None)
        if item is None or not self._available(item):
            raise ActionError("操作不存在或无权访问", 404)
        return item

    def propose(self, user_id, conversation_id, action_type, args):
        self._ensure_lease()
        handler = self.handlers.get(action_type)
        if (not handler or not isinstance(args, dict) or not user_id or not conversation_id
                or not getattr(handler, "allowed_params", None) or set(args) != set(handler.allowed_params)
                or any(not isinstance(value, str) or not value.strip() or len(value) > 128 for value in args.values())):
            raise ActionError("操作类型或参数无效", 400)
        # Resolver is server code, not model output; it must return exact resource IDs.
        proposal = handler.resolve(user_id, args)
        if set(proposal) != {"title", "target", "params", "snapshot", "impact"} or not all(
            isinstance(proposal[key], str) and proposal[key].strip() and len(proposal[key]) <= 200
            for key in ("title", "target", "impact")
        ) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", proposal["target"]) or not isinstance(proposal["params"], dict) or not isinstance(proposal["snapshot"], dict):
            raise ActionError("操作目标不明确", 400)
        with _lock:
            items = self._refresh(self._read())
            if sum(entry["owner_user_id"] == user_id and entry["status"] == "pending" for entry in items) >= self.max_pending:
                raise ActionError("待确认操作已达上限")
            now = self.clock()
            item = {"action_id": uuid.uuid4().hex, "owner_user_id": user_id,
                    "conversation_id": conversation_id, "type": action_type, **proposal,
                    "created_at": now, "expires_at": now + self.ttl_seconds,
                    "retain_until": now + self.ttl_seconds + self.result_seconds,
                    "status": "pending", "result": None, "error": None}
            items.append(item)
            self._write(items)
            return self._public(item)

    def get(self, user_id, conversation_id, action_id):
        self._ensure_lease()
        with _lock:
            return self._public(self._owned(self._refresh(self._read()), user_id, conversation_id, action_id))

    def list_conversation(self, user_id, conversation_id):
        if not self.path.exists():
            return []
        self._ensure_lease()
        with _lock:
            return [self._public(item) for item in self._refresh(self._read())
                    if item["owner_user_id"] == user_id and item["conversation_id"] == conversation_id and self._available(item)]

    def cancel(self, user_id, conversation_id, action_id):
        self._ensure_lease()
        with _lock:
            items = self._refresh(self._read())
            item = self._owned(items, user_id, conversation_id, action_id)
            if item["status"] == "pending":
                item["status"] = "cancelled"
                self._write(items)
            elif item["status"] != "cancelled":
                raise ActionError("操作已开始或结束，无法取消")
            return self._public(item)

    def cancel_conversation(self, user_id, conversation_id):
        if not self.path.exists():
            return
        self._ensure_lease()
        with _lock:
            items = self._refresh(self._read())
            for item in items:
                if item["owner_user_id"] == user_id and item["conversation_id"] == conversation_id and item["status"] == "pending":
                    item["status"] = "cancelled"
            self._write(items)

    def confirm(self, user_id, conversation_id, action_id):
        self._ensure_lease()
        key = self._execution_key(action_id)
        with _execution_condition:
            while True:
                items = self._refresh(self._read())
                item = self._owned(items, user_id, conversation_id, action_id)
                if key not in _executing:
                    break
                # Duplicate confirmations wait for this action, releasing the
                # journal lock so unrelated users can read and act normally.
                _execution_condition.wait()
            if item["status"] == "succeeded":
                return self._public(item)
            if item["status"] != "pending":
                raise ActionError(f"操作已处于 {item['status']} 状态，不能重复执行",
                                  code='ACTION_EXPIRED' if item['status'] == 'expired' else 'ACTION_NOT_PENDING')
            handler = self.handlers.get(item["type"])
            if handler is None:
                raise ActionError("操作执行器不可用", 503)
            item["status"] = "executing"
            try:
                self._write(items)
            except Exception as exc:
                raise ActionError("操作记录无法提交，请检查操作状态后重试", 503) from exc
            _executing.add(key)
        try:
            try:
                current = handler.resolve(user_id, item["params"])
                if current != {key: item[key] for key in ("title", "target", "params", "snapshot", "impact")}:
                    raise ActionError("资源或权限已变化，请重新发起操作",
                                      code="LECTURE_STATE_CHANGED" if item["type"] in {"process_lecture", "reprocess_lecture"} else None)
            except ActionError as exc:
                self._record_outcome(user_id, conversation_id, action_id, "failed", error=str(exc))
                raise
            except Exception as exc:
                message = "操作目标暂时无法核对，请检查后重新发起"
                self._record_outcome(user_id, conversation_id, action_id, "failed", error=message)
                raise ActionError(message, 503) from exc
            try:
                result = handler.execute(user_id, item["target"], item["params"], item["snapshot"], action_id)
                if not isinstance(result, dict):
                    raise ValueError("执行结果无效")
            except ActionError as exc:
                self._record_outcome(user_id, conversation_id, action_id,
                                     "pending" if isinstance(exc, RetryableActionError) else "failed", error=str(exc))
                raise
            except Exception:
                try:
                    verified = handler.reconcile(item) if hasattr(handler, "reconcile") else None
                except Exception:
                    verified = None
                succeeded = isinstance(verified, dict)
                message = None if succeeded else "执行结果无法确认，已禁止自动重试"
                recorded = self._record_outcome(user_id, conversation_id, action_id,
                                                "succeeded" if succeeded else "unknown",
                                                result=verified if succeeded else None, error=message)
                if succeeded:
                    return recorded
                raise ActionError(message, 503)
            return self._record_outcome(user_id, conversation_id, action_id, "succeeded", result=result)
        finally:
            with _execution_condition:
                _executing.discard(key)
                _execution_condition.notify_all()

    def _execution_key(self, action_id):
        return str(self.path.resolve()), action_id

    def _record_outcome(self, user_id, conversation_id, action_id, status, *, result=None, error=None):
        with _lock:
            # Other actions may have committed while this business handler ran.
            # Merge into fresh records rather than overwriting their receipts.
            items = self._read()
            item = self._owned(items, user_id, conversation_id, action_id)
            item.update(status=status, result=result, error=error)
            if status == "succeeded":
                item["retain_until"] = max(item["retain_until"], self.clock() + self.result_seconds)
            try:
                self._write(items)
            except Exception as exc:
                raise ActionError("操作回执暂时无法保存，请先核对状态，避免重复操作", 503) from exc
            return self._public(item)

    def apply_rewrite(self, user_id, conversation_id, result_id):
        """Treat the result-bound click as confirmation of the existing replace action."""
        from services.agent_conversation_service import conversation_store
        # The durable success receipt outlives the temporary preview. Returning
        # it must not require a live conversation or permit another execution.
        self._ensure_lease()
        with _lock:
            completed = next((item for item in self._refresh(self._read())
                              if item["owner_user_id"] == user_id and item["conversation_id"] == conversation_id
                              and item["type"] == "save_note_result" and item["params"]["result_id"] == result_id
                              and item["status"] == "succeeded" and item["params"]["mode"] in {"replace", "insert", "append"}
                              and item["snapshot"].get("operation") in {"rewrite", "edit", "explain"}), None)
            if completed:
                return self._public(completed)
        draft = conversation_store.get_note_result(user_id, conversation_id, result_id)
        if draft["operation"] not in {"rewrite", "edit", "explain"}:
            raise ActionError("只有改写预览可以应用到原文", 400)
        mode = draft.get('edit_mode', 'replace')
        if mode not in {'replace', 'insert', 'append'}:
            raise ActionError('编辑方式无效，请重新生成预览', 400)
        self._ensure_lease()
        with _lock:
            # Serialize lookup and proposal so double clicks share one action.
            existing = next((item for item in self._refresh(self._read())
                             if item["owner_user_id"] == user_id and item["conversation_id"] == conversation_id
                             and item["type"] == "save_note_result" and item["params"]["result_id"] == result_id
                             and item["params"]["mode"] == mode), None)
            action_id = existing["action_id"] if existing else self.propose(
                user_id, conversation_id, "save_note_result", {"note_id": draft["note_id"],
                "result_id": result_id, "mode": mode, "conversation_id": conversation_id})["action_id"]
        return self.confirm(user_id, conversation_id, action_id)


action_store = ActionStore(handlers={"save_note_result": SaveNoteResultAction(), "move_note_to_folder": MoveNoteAction(), "retry_failed_task": RetryFailedTaskAction(),
                             "process_lecture": ProcessLectureAction(), "reprocess_lecture": ProcessLectureAction('reprocess'),
                             "regenerate_lecture_note": RegenerateLectureNoteAction(), "delete_look_note": DeleteLookNoteAction()})
