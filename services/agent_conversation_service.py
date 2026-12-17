"""Short-lived, owner-bound in-memory Agent conversations."""

import json
import threading
import time
import uuid
from copy import deepcopy


class ConversationError(RuntimeError):
    def __init__(self, message, status=400, *, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


_UNCHANGED = object()


class ConversationStore:
    ttl_seconds = 1800
    max_per_user = 10
    max_history_chars = 15000
    max_visible_messages = 100
    max_visible_chars = 100000

    def __init__(self):
        self.runtime_id = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._items = {}

    def _expire(self, now):
        for key, item in list(self._items.items()):
            if not item["busy"] and now - item["last_used"] >= self.ttl_seconds:
                del self._items[key]

    def create(self, user_id):
        with self._lock:
            now = time.monotonic()
            self._expire(now)
            owned = [(key, item) for key, item in self._items.items() if item["owner"] == user_id]
            if len(owned) >= self.max_per_user:
                available = [(key, item) for key, item in owned if not item["busy"]]
                if not available:
                    raise ConversationError("会话数量已达上限，请稍后重试", 409)
                oldest = min(available, key=lambda pair: pair[1]["last_used"])[0]
                del self._items[oldest]
            conversation_id = str(uuid.uuid4())
            self._items[conversation_id] = {"owner": user_id, "last_used": now, "busy": False,
                                            "turn_count": 0, "history_truncated": False,
                                            "turns": [], "visible": [], "visible_turn_sizes": [],
                                            "visible_truncated": False}
            return conversation_id

    def begin(self, user_id, conversation_id=None):
        with self._lock:
            self._expire(time.monotonic())
            if conversation_id is None:
                conversation_id = self.create(user_id)
            item = self._items.get(conversation_id)
            if item is None:
                raise ConversationError("对话已过期，请新建对话", 404)
            if item["owner"] != user_id:
                raise ConversationError("未找到该对话", 404)
            if item["busy"]:
                raise ConversationError("对话正在处理上一条消息", 409, code="CONVERSATION_BUSY")
            item["busy"] = True
            # Drop whole oldest turns to preserve assistant/tool call pairing.
            turns = list(item["turns"])
            omitted = item["history_truncated"]
            while turns and len(json.dumps([message for turn in turns for message in turn], ensure_ascii=False)) > self.max_history_chars:
                turns.pop(0)
                omitted = True
            history = [message for turn in turns for message in turn]
            if omitted:
                history.insert(0, {"role": "system", "content": "更早的对话已省略；不可猜测被省略的资源引用，请重新查询。"})
            return conversation_id, history

    def finish(self, user_id, conversation_id, turn=None, visible_response=None, visible_links=None,
               visible_audio_task_id=None, reply_reference=None, lecture_context=None, edit_result_ids=None,
               transcript_context=None, course_context=_UNCHANGED):
        with self._lock:
            item = self._items.get(conversation_id)
            if not item or item["owner"] != user_id:
                return
            if course_context is not _UNCHANGED:
                # Candidate identities only; permission and content are rechecked
                # by the tool that uses them. None is an explicit clear, so a
                # switched account cannot be resurrected from older turns.
                if course_context is None:
                    item.pop('course_context', None)
                else:
                    item['course_context'] = deepcopy(course_context)
            if transcript_context is not None:
                # A read position is a cursor into one published transcript; it
                # never carries transcript text into the conversation record.
                item['transcript_context'] = deepcopy(transcript_context)
            if lecture_context is not None:
                discovery, focus = lecture_context
                if discovery:
                    discovery = {**{key: discovery[key] for key in (
                        'account_id', 'course_id', 'query_key', 'offset', 'total', 'selection_total',
                        'truncated', 'next_offset', 'scope', 'history_truncated', 'collection_incomplete') if key in discovery},
                        'lectures': [{key: row[key] for key in ('id', 'title') if key in row}
                                     for row in discovery.get('lectures', [])]}
                    if len(discovery['lectures']) > 200 or len(json.dumps(discovery, ensure_ascii=False)) > 20000:
                        discovery = {'history_truncated': True}
                # IDs are a reference snapshot, never cached permission or note status.
                item['lecture_context'] = deepcopy((discovery, focus))
            if turn:
                visible = [
                    {"role": message["role"], "content": message["content"]}
                    for message in turn
                    if message["role"] == "user" or message["role"] == "assistant" and not message.get("tool_calls")
                ]
                if visible_links:
                    assistant = next((message for message in reversed(visible) if message["role"] == "assistant"), None)
                    if assistant is not None:
                        assistant["links"] = [dict(link) for link in visible_links]
                if visible_audio_task_id:
                    assistant = next((message for message in reversed(visible) if message["role"] == "assistant"), None)
                    if assistant is not None:
                        assistant["audio_task_id"] = visible_audio_task_id
                if reply_reference:
                    assistant = next((m for m in reversed(visible) if m['role'] == 'assistant'), None)
                    if assistant:
                        identifier = uuid.uuid4().hex
                        assistant['message_id'] = identifier
                        references = item.setdefault('reply_references', {})
                        item['reply_sequence'] = item.get('reply_sequence', 0) + 1
                        if reply_reference.get('kind') == 'explain':
                            item['explanation_sequence'] = item.get('explanation_sequence', 0) + 1
                        references[identifier] = {**deepcopy(reply_reference), 'message_id': identifier,
                                                  'text': reply_reference.get('text', assistant['content']), 'sequence': item['reply_sequence'],
                                                  'explanation_sequence': item.get('explanation_sequence') if reply_reference.get('kind') == 'explain' else None}
                        if item.get('pending_edit', {}).pop('bind_next_reply', False):
                            item['pending_edit']['source_id'] = identifier
                        while len(references) > 20 or sum(len(r['text']) for r in references.values()) > 100000:
                            del references[next(iter(references))]
                assistant = next((m for m in reversed(visible) if m['role'] == 'assistant'), None)
                if assistant is not None and edit_result_ids:
                    assistant['edit_result_ids'] = list(edit_result_ids)
                self._append_visible(item, visible)
                compact = []
                for message in turn:
                    if message["role"] != "tool":
                        compact.append(message)
                        continue
                    result = json.loads(message["content"])
                    summary = {key: result[key] for key in (
                        "ok", "id", "note_id", "result_id", "operation", "lecture_id", "course_id", "account_id",
                        "processing_status", "note_status", "note_validity_verified", "active_result_recorded",
                        "total", "truncated", "error", "query_grounded", "query_key", "offset", "next_offset",
                        "selection_total", "scope", "collection_query", "source", "page", "has_more",
                    ) if key in result}
                    # Only the execution layer may establish a selected lecture.
                    # A status lookup or the last row in a list is not a selection.
                    focus = result.get("focus_lecture")
                    focus_ids = ("account_id", "course_id", "lecture_id")
                    if (result.get("ok") and isinstance(focus, dict)
                            and focus.get("selection_basis") in {"unique_query", "explicit_selection"}
                            and all(isinstance(focus.get(key), str) and 0 < len(focus[key]) <= 128 for key in focus_ids)):
                        summary["focus_lecture"] = {key: focus[key] for key in (*focus_ids, "selection_basis")}
                    for key in ("notes", "courses", "lectures", "tasks"):
                        # A tool result is untrusted input: a malformed row must
                        # not break the turn that is being saved.
                        rows = result.get(key)
                        if not isinstance(rows, list):
                            continue
                        limit = 20 if key == "notes" else 50
                        fields = ("id", "name", "title", "account_id", "course_id", "lecture_id", "note_id",
                                  "course_name", "lecture_name")
                        if key == "notes":
                            fields += ("source_type", "lecture_date", "lecture_sequence_label")
                        elif key == "lectures":
                            fields += ("date", "start_time", "end_time")
                        summary[key] = [{field: entry[field] for field in fields if field in entry}
                                        for entry in rows[:limit] if isinstance(entry, dict)]
                        for entry in summary[key]:
                            for field, value in entry.items():
                                if isinstance(value, str) and field not in {
                                    "id", "name", "title", "account_id", "course_id", "lecture_id", "note_id",
                                }:
                                    entry[field] = value[:120]
                        summary["history_truncated"] = result.get("history_truncated", False) or len(rows) > limit
                    if not any(key in summary for key in ("notes", "courses", "lectures", "tasks")):
                        summary["history_truncated"] = True
                    compact.append({**message, "content": json.dumps(summary, ensure_ascii=False)})
                item["turns"].append(compact)
                item["turn_count"] += 1
                while (len(item["turns"]) > 1 and
                       len(json.dumps(item["turns"], ensure_ascii=False)) > self.max_history_chars):
                    item["turns"].pop(0)
                    item["history_truncated"] = True
                if len(json.dumps(item["turns"], ensure_ascii=False)) > self.max_history_chars:
                    item["turns"] = [[compact[0], {"role": "assistant", "content": compact[-1]["content"]}]]
                    item["history_truncated"] = True
            elif visible_response:
                text, answer = visible_response
                self._append_visible(item, [{"role": "user", "content": text},
                                            {"role": "assistant", "content": answer}])
                item["turn_count"] += 1
            item["last_used"] = time.monotonic()
            item["busy"] = False

    def _append_visible(self, item, messages):
        """Bound restoration payloads without cutting a reply or splitting a turn."""
        if not messages:
            return
        item["visible"].extend(messages)
        item["visible_turn_sizes"].append(len(messages))
        self._trim_visible(item)

    def _trim_visible(self, item):
        while item["visible_turn_sizes"] and (
            len(item["visible"]) > self.max_visible_messages
            or len(json.dumps(item["visible"], ensure_ascii=False)) > self.max_visible_chars
        ):
            count = item["visible_turn_sizes"].pop(0)
            del item["visible"][:count]
            item["visible_truncated"] = True

    def record_event(self, user_id, conversation_id, event_id, content, action_id=None, uncertain=False, query_revision=None):
        """UI receipts only: never add a model turn or advance query revision."""
        with self._lock:
            self.snapshot(user_id, conversation_id)
            item = self._items[conversation_id]
            event = {"role": "operation", "event_id": event_id, "content": content}
            if action_id:
                event["action_id"] = action_id
            if uncertain:
                event["uncertain"] = True
            if query_revision is not None:
                event["query_revision"] = query_revision
            existing = next((m for m in item["visible"] if m.get("event_id") == event_id), None)
            if existing is None:
                self._append_visible(item, [event])
            else:
                existing.clear()
                existing.update(event)
                self._trim_visible(item)
            return dict(event)

    def history_status(self, user_id, conversation_id):
        """Visible-history metadata is independent from model-history pruning."""
        with self._lock:
            self.snapshot(user_id, conversation_id)
            item = self._items[conversation_id]
            truncated = item["visible_truncated"]
            return {"visible_truncated": truncated, "visible_revision": item["turn_count"],
                    "visible_notice": "部分对话记录已超出保留范围，已从可见历史中省略。" if truncated else None}

    def reply_references(self, user_id, conversation_id):
        with self._lock:
            self.snapshot(user_id, conversation_id)
            return deepcopy(list(self._items[conversation_id].get('reply_references', {}).values()))

    def get_reply_reference(self, user_id, conversation_id, message_id):
        references = self.reply_references(user_id, conversation_id)
        result = next((r for r in references if r['message_id'] == message_id), None)
        if result is None:
            raise ConversationError('这条回答已失效或不属于当前会话，请重新选择内容。', 409,
                                    code='REPLY_REFERENCE_REQUIRED')
        return result

    def pending_edit(self, user_id, conversation_id, *, update=None, clear=False):
        """One bounded clarification per conversation; store IDs, never copied replies."""
        with self._lock:
            self.snapshot(user_id, conversation_id)
            item = self._items[conversation_id]
            if clear:
                item.pop('pending_edit', None)
                return None
            if update is not None:
                item['pending_edit'] = {**deepcopy(update), 'created_at': time.monotonic()}
            pending = item.get('pending_edit')
            if pending and time.monotonic() - pending['created_at'] > 600:
                item.pop('pending_edit', None)
                return {'expired': True}
            return deepcopy(pending)

    def delete(self, user_id, conversation_id):
        with self._lock:
            self._expire(time.monotonic())
            item = self._items.get(conversation_id)
            if item is None or item["owner"] != user_id:
                raise ConversationError("未找到该对话", 404)
            if item["busy"]:
                raise ConversationError("对话正在处理上一条消息", 409)
            del self._items[conversation_id]

    def put_note_result(self, user_id, conversation_id, result):
        """Keep temporary processing output in its owner-bound conversation."""
        with self._lock:
            self.snapshot(user_id, conversation_id)
            results = self._items[conversation_id].setdefault("note_results", {})
            result_id = uuid.uuid4().hex
            results[result_id] = dict(result)
            while len(results) > 10:
                del results[next(iter(results))]
            return result_id

    def get_note_result(self, user_id, conversation_id, result_id):
        with self._lock:
            self.snapshot(user_id, conversation_id)
            result = self._items[conversation_id].get("note_results", {}).get(result_id)
            if result is None:
                raise ConversationError("处理结果已过期，请重新处理笔记", 409)
            return dict(result)

    def visible_messages(self, user_id, conversation_id):
        return self.snapshot(user_id, conversation_id)[0]

    def lecture_context(self, user_id, conversation_id):
        with self._lock:
            self.snapshot(user_id, conversation_id)
            return deepcopy(self._items[conversation_id].get('lecture_context'))

    def course_context(self, user_id, conversation_id):
        with self._lock:
            self.snapshot(user_id, conversation_id)
            return deepcopy(self._items[conversation_id].get('course_context'))

    def transcript_context(self, user_id, conversation_id):
        with self._lock:
            self.snapshot(user_id, conversation_id)
            return deepcopy(self._items[conversation_id].get('transcript_context'))

    def snapshot(self, user_id, conversation_id):
        with self._lock:
            self._expire(time.monotonic())
            item = self._items.get(conversation_id)
            if item is None or item["owner"] != user_id:
                raise ConversationError("对话已过期或无权访问", 404)
            item["last_used"] = time.monotonic()
            return [dict(message) for message in item["visible"]], item["busy"]


conversation_store = ConversationStore()
