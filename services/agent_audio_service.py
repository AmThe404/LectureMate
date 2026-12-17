"""Owner/conversation-bound uploaded audio jobs, separate from Look tasks.

The journal contains references and resumable transcription, never credentials.
The application already excludes multiple writer processes for its data root.
"""

import re
import threading
import uuid
from pathlib import Path

from flask import current_app, session

from services.agent_conversation_service import conversation_store
from services.artifact_service import ArtifactAccessError, owned_artifact_path
from services.auth_service import current_username
from services.bcut_asr_service import BcutASRError
from services.llm.llm_service import background_llm_connection, get_llm_service
from services.one_click_note_service import save_one_click_note
from services.storage_service import read_json_list, write_json_list
from services.transcribe_service import transcribe_existing_audio
from utils.config import AUDIO_OUTPUT_FOLDER, DATA_FILE
from utils.time import now_text


_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_ACTIVE = {"queued", "transcribing", "saving"}


def audio_task_feedback(task):
    """Presentation only: completion requires the worker's persisted Note result."""
    name = task.get("original_filename") or "当前音频"
    state = task.get("status")
    if state == "queued":
        return f"已获取到音频文件「{name}」，即将开始转写，完成后将自动生成并保存为普通笔记。"
    if state in {"running", "transcribing", "saving"}:
        return f"正在处理音频「{name}」，完成后将自动保存为普通笔记。"
    if state == "completed":
        return "笔记已成功保存！" if task.get("note_id") else "保存结果暂不可确认，请在任务中心查看。"
    if state in {"failed", "interrupted"}:
        return task.get("error") or "音频处理未完成，请在任务中心查看并重试。"
    return "音频尚未开始处理，请发送保存指令。"


class AudioJobError(RuntimeError):
    def __init__(self, message, status=400, *, candidates=None, code="AUDIO_JOB_ERROR"):
        super().__init__(message)
        self.status = status
        self.candidates = candidates or []
        self.code = code


class AgentAudioStore:
    def __init__(self, path=None):
        self.path = Path(path) if path else DATA_FILE.parent / "agent_audio_jobs.json"
        self._lock = threading.RLock()
        self._workers = {}
        # Audio/ASR is expensive; queue workers share a bounded execution slot.
        self._execution = threading.Semaphore(1)

    def _read(self):
        if not self.path.exists():
            return []
        return read_json_list(self.path, "音频任务记录读取失败")

    def _write(self, records):
        write_json_list(self.path, records)

    @staticmethod
    def _context(owner, conversation_id):
        if not owner or not isinstance(conversation_id, str) or not _ID.fullmatch(conversation_id):
            raise AudioJobError("音频会话标识无效", 404)

    @staticmethod
    def _public(record):
        result = {key: record.get(key) for key in (
            "audio_id", "task_id", "filename", "original_filename", "status", "stage", "attempts",
            "created_at", "updated_at", "error", "error_code", "note_id", "metadata_generated", "warning",
        ) if record.get(key) is not None}
        if record.get("status") == "completed" and record.get("note_id"):
            result["navigation"] = {
                "type": "note", "note_id": record["note_id"],
                "url": f"/api/voice-agent/resources/note/{record['note_id']}",
            }
        return result

    def _owned(self, records, owner, conversation_id, value, field):
        self._context(owner, conversation_id)
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise AudioJobError("音频任务不存在或无权访问", 404)
        record = next((item for item in records if item.get(field) == value
                       and item.get("owner") == str(owner)
                       and item.get("conversation_id") == conversation_id), None)
        if record is None:
            raise AudioJobError("音频任务不存在或无权访问", 404)
        return record

    def _recover(self, records):
        changed = False
        for record in records:
            if record.get("status") in _ACTIVE and record.get("task_id") not in self._workers:
                record.update(status="interrupted", error="音频任务已中断，可安全重试",
                              error_code="AUDIO_TASK_INTERRUPTED", updated_at=now_text())
                changed = True
        if changed:
            self._write(records)

    def bind_existing(self, owner, conversation_id, reference, content="", *, original_filename=""):
        self._context(owner, conversation_id)
        conversation_store.snapshot(owner, conversation_id)
        try:
            path = owned_artifact_path(AUDIO_OUTPUT_FOLDER, owner, reference)
        except ArtifactAccessError as exc:
            raise AudioJobError("关联音频文件不存在或不可访问，请重新上传", 404) from exc
        record = {
            "audio_id": uuid.uuid4().hex, "owner": str(owner),
            "conversation_id": conversation_id,
            "filename": path.name,
            "original_filename": original_filename,
            "audio_filename": reference, "status": "uploaded",
            "stage": "upload", "attempts": 0,
            "created_at": now_text(), "updated_at": now_text(),
        }
        with self._lock:
            records = self._read()
            existing = next((item for item in records if item.get("owner") == str(owner)
                             and item.get("conversation_id") == conversation_id
                             and item.get("audio_filename") == reference), None)
            if existing:
                if original_filename and not existing.get("original_filename"):
                    existing["original_filename"] = original_filename
                    self._write(records)
                if existing["status"] == "uploaded" and content.strip() and not existing.get("transcription"):
                    existing["transcription"] = {"transcript": content, "audio_filename": reference}
                    self._write(records)
                return self._public(existing)
            # The old voice-control save accepts the page's existing transcript.
            if content.strip():
                record["transcription"] = {"transcript": content, "audio_filename": reference}
            records.append(record)
            self._write(records)
        return self._public(record)

    def list(self, owner, conversation_id):
        self._context(owner, conversation_id)
        with self._lock:
            records = self._read()
            self._recover(records)
            return [self._public(item) for item in records if item.get("owner") == str(owner)
                    and item.get("conversation_id") == conversation_id]

    def get(self, owner, conversation_id, task_id):
        with self._lock:
            records = self._read()
            self._recover(records)
            return self._public(self._owned(records, owner, conversation_id, task_id, "task_id"))

    def task_record(self, owner, task_id):
        with self._lock:
            records = self._read()
            self._recover(records)
            return next((dict(item) for item in records if item.get("owner") == str(owner)
                         and item.get("task_id") == task_id), None)

    @staticmethod
    def task_view(record):
        status = record["status"]
        return {"id": record["task_id"], "source_type": "local_audio", "owner_user_id": record["owner"],
                "conversation_id": record["conversation_id"], "note_id": record.get("note_id"),
                "created_at": record.get("created_at"),
                "feedback": audio_task_feedback(record),
                "status": "running" if status in {"transcribing", "saving"} else status,
                "stage": "transcribing" if status == "transcribing" else record.get("stage"),
                "display": {"title": record.get("original_filename") or "本地音频笔记"},
                "progress": {"message": {"transcribing": "正在转写", "saving": "正在生成标题标签并保存"}.get(status, "")},
                "error": {"message": record.get("error") or ""}}

    def center_tasks(self, owner):
        with self._lock:
            records = self._read()
            self._recover(records)
            return [self.task_view(item) for item in records if item.get("owner") == str(owner)
                    and item.get("task_id") and not item.get("dismissed")]

    def dismiss(self, owner, task_id=None):
        with self._lock:
            records = self._read()
            count = 0
            for record in records:
                if record.get("owner") != str(owner) or record.get("dismissed") or not record.get("task_id"):
                    continue
                if task_id is not None and record["task_id"] != task_id:
                    continue
                if record["status"] in _ACTIVE:
                    if task_id is not None:
                        raise AudioJobError("任务仍在处理中，不能移除", 409)
                    continue
                if task_id is None and record["status"] != "completed":
                    continue
                # Keep the idempotency journal and audio checkpoint after dismissal.
                record["dismissed"] = True
                count += 1
            if count:
                self._write(records)
            return count

    @staticmethod
    def _connection():
        # Resolve the current user's config while the initiating request exists.
        # Keep the decrypted connection only in the worker closure, not on disk.
        try:
            service = get_llm_service()
            connection = {key: getattr(service, key) for key in ("provider", "base_url", "model", "api_key", "temperature")}
            if not all(str(connection[key] or "").strip() for key in ("provider", "base_url", "model", "api_key")):
                raise ValueError("incomplete connection")
            return connection
        except Exception as exc:
            raise AudioJobError("无法读取可用的模型连接，请先检查模型设置后重试", 503,
                                code="AUDIO_MODEL_CONFIG_UNAVAILABLE") from exc

    def start(self, owner, conversation_id, audio_id=None, *, retry_task_id=None):
        self._context(owner, conversation_id)
        app = current_app._get_current_object()
        username = current_username() or str(owner)
        with self._lock:
            records = self._read()
            self._recover(records)
            if retry_task_id:
                record = self._owned(records, owner, conversation_id, retry_task_id, "task_id")
            elif audio_id:
                record = self._owned(records, owner, conversation_id, audio_id, "audio_id")
            else:
                candidates = [item for item in records if item.get("owner") == str(owner)
                              and item.get("conversation_id") == conversation_id]
                if len(candidates) != 1:
                    raise AudioJobError("请先上传音频" if not candidates else "有多个音频，请选择要保存的音频",
                                        409, candidates=[self._public(item) for item in candidates])
                record = candidates[0]
            if record["status"] == "completed" or record["status"] in _ACTIVE:
                return self._public(record)
            if record["status"] in {"failed", "interrupted"} and not retry_task_id:
                raise AudioJobError("音频处理失败或中断，请明确重试该任务", 409)
            selected_id = record["audio_id"]
        # Configuration lookup may touch a credential store; keep it outside
        # the journal lock, and don't require a connection just to deduplicate.
        connection = self._connection()
        with self._lock:
            records = self._read()
            self._recover(records)
            record = self._owned(records, owner, conversation_id, selected_id, "audio_id")
            if record["status"] == "completed" or record["status"] in _ACTIVE:
                return self._public(record)
            if record["status"] in {"failed", "interrupted"} and not retry_task_id:
                raise AudioJobError("音频处理失败或中断，请明确重试该任务", 409)
            if sum(item.get("owner") == str(owner) and item.get("status") in _ACTIVE for item in records) >= 2:
                raise AudioJobError("已有音频任务在处理，请等待完成后重试", 409)
            try:
                owned_artifact_path(AUDIO_OUTPUT_FOLDER, owner, record["audio_filename"])
            except ArtifactAccessError as exc:
                raise AudioJobError("关联音频文件不存在或不可访问，请重新上传", 404,
                                    code="AUDIO_FILE_UNAVAILABLE") from exc
            record.update(task_id=record.get("task_id") or uuid.uuid4().hex,
                          reserved_note_id=record.get("reserved_note_id") or str(uuid.uuid4()),
                          status="queued", stage="transcription" if not record.get("transcription") else "save",
                          attempts=record.get("attempts", 0) + 1, error=None, error_code=None, updated_at=now_text())
            task_id = record["task_id"]
            worker = threading.Thread(target=self._work, args=(app, str(owner), username, connection, task_id),
                                      name=f"agent-audio-{task_id[:8]}", daemon=True)
            self._workers[task_id] = worker
            try:
                self._write(records)
                worker.start()
            except Exception as exc:
                self._workers.pop(task_id, None)
                raise AudioJobError("音频任务记录无法提交，请检查本地存储后重试", 503,
                                    code="AUDIO_TASK_SUBMIT_FAILED") from exc
            return self._public(record)

    def _change(self, task_id, **changes):
        with self._lock:
            records = self._read()
            record = next(item for item in records if item.get("task_id") == task_id)
            record.update(changes, updated_at=now_text())
            self._write(records)
            return dict(record)

    def _work(self, app, owner, username, connection, task_id):
        # A fresh worker context uses captured identity/config; it never copies
        # or retains the original request and its cookie/session object.
        failure_stage = "transcription"
        try:
            with self._execution, app.test_request_context("/internal/agent-audio"):
                session.update(user_id=owner, username=username)
                with background_llm_connection(connection):
                    record = self._change(task_id)
                    transcription = record.get("transcription")
                    if not transcription:
                        self._change(task_id, status="transcribing", stage="transcription")
                        transcription = transcribe_existing_audio(record["audio_filename"], user_id=owner)
                        if not str(transcription.get("transcript") or "").strip():
                            raise AudioJobError("未识别到可保存的音频正文")
                        self._change(task_id, transcription={key: value for key, value in transcription.items() if key != "raw"})
                    failure_stage = "save"
                    self._change(task_id, status="saving", stage="save")
                    result = save_one_click_note({}, transcription=transcription,
                                                 creation_id=record["reserved_note_id"], require_metadata=True)
                    if not result.get("success"):
                        raise AudioJobError(result.get("message") or "笔记创建失败",
                                            code=result.get("data", {}).get("code") or "AUDIO_SAVE_FAILED")
                    data = result["data"]
                    self._change(task_id, status="completed", stage="completed", note_id=data["note_id"],
                                 metadata_generated=data.get("metadata_generated", True), error=None,
                                 error_code=None,
                                 warning=None,
                                 # Once saved, the Note owns the artifact references.
                                 transcription=None)
        except Exception as exc:
            app.logger.warning("Agent uploaded audio task failed (%s): %s", task_id, type(exc).__name__)
            try:
                self._change(task_id, status="failed", stage=failure_stage,
                             error=(str(exc) if isinstance(exc, (AudioJobError, BcutASRError)) else
                                    "音频转写失败，可安全重试" if failure_stage == "transcription" else
                                    "笔记保存未完成，请检查本地存储后安全重试；已完成的转写将复用"),
                             error_code=(exc.code if isinstance(exc, AudioJobError) else
                                         "AUDIO_TRANSCRIPTION_FAILED" if failure_stage == "transcription" else "AUDIO_SAVE_FAILED"))
            except Exception:
                app.logger.exception("Unable to persist failed audio job %s", task_id)
        finally:
            with self._lock:
                self._workers.pop(task_id, None)


audio_store = AgentAudioStore()


def list_audio(user_id, conversation_id):
    return audio_store.list(user_id, conversation_id)


def start_audio(user_id, conversation_id, audio_id=None):
    return audio_store.start(user_id, conversation_id, audio_id)


def get_audio_task(user_id, conversation_id, task_id):
    return audio_store.get(user_id, conversation_id, task_id)


def retry_audio_task(user_id, conversation_id, task_id):
    return audio_store.start(user_id, conversation_id, retry_task_id=task_id)


def protected_audio_references(user_id):
    """References waiting for a Note must not be reclaimed as unused audio."""
    with audio_store._lock:
        return {item["audio_filename"] for item in audio_store._read()
                if item.get("owner") == str(user_id) and item.get("status") != "completed"}
