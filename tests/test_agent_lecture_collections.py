"""Course collection follow-ups through the API with isolated persisted fixtures."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, session

# Select the test package's temporary runtime root before loading services.
from tests.test_agent_query_intent import QueryAccounts, lesson
from tests.test_voice_agent import FakeClient, reply, tool
from routes.voice_agent_routes import voice_agent_bp
from services.agent_conversation_service import ConversationStore
from services.agent_rate_limiter import AgentRateLimiter
from services.lecture_manifest_service import write_manifest
from services.storage_service import write_json_list
from services.tongji_account_service import AccountNotFoundError
from services.voice_agent_service import AgentError, _execute, _query_page, _validate, run_voice_agent


class LectureCollectionTests(unittest.TestCase):
    def setUp(self):
        # Importing this module through the tests package selects its temporary
        # data root before any application services are loaded. Do not import app:
        # its module-level create_app starts the real processing worker.
        self.app = Flask(__name__)
        self.app.secret_key = "lecture-collections-test"
        self.app.config["TESTING"] = True
        self.app.register_blueprint(voice_agent_bp)
        self.client = self.app.test_client()
        with self.client.session_transaction() as state:
            state.update(user_id="alice", username="alice")
        self.store = ConversationStore()
        self.cid = self.store.create("alice")
        self.accounts = QueryAccounts([
            lesson("older", "2026-10-10", "08:00:00", "第一讲"),
            lesson("latest", "2026-10-23", "14:00:00", "第二讲"),
        ])
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.manifests = Path(self.directory.name)
        self.notes_path = self.manifests / "notes.json"
        self.patch("services.note_service.DATA_FILE", self.notes_path)
        self.patch("services.storage_service.DATA_FILE", self.notes_path)
        self.notes = [{"id": "published-note", "user_id": "alice", "title": "第二讲笔记",
                       "content": "真实持久化的课堂笔记正文。", "source_type": "look",
                       "source": {"account_id": "owned", "course_id": "linear",
                                  "lecture_id": "latest", "course_name": "线性代数"}}]
        write_json_list(self.notes_path, self.notes)
        self.persist_manifest("latest", note_id="published-note", status="completed")
        self.task_rows = []
        self.tasks = SimpleNamespace(list_owned=lambda user: self.task_rows)
        for target, value in (
            ("routes.voice_agent_routes.conversation_store", self.store),
            ("services.agent_conversation_service.conversation_store", self.store),
            ("routes.voice_agent_routes.rate_limiter", AgentRateLimiter()),
        ):
            self.patch(target, value)
        for target, value in (
            ("services.voice_agent_service.get_tongji_account_service", self.accounts),
            ("services.tongji_account_service.get_tongji_account_service", self.accounts),
            ("services.agent_resource_links.get_tongji_account_service", self.accounts),
            ("services.voice_agent_service.get_processing_task_service", self.tasks),
            ("services.voice_agent_service.get_llm_service", SimpleNamespace(
                base_url="https://example.invalid", api_key="mock", model="mock")),
        ):
            self.patch(target, return_value=value)
        self.patch("routes.voice_agent_routes.action_store.list_conversation", return_value=[])
        self.patch("routes.look_routes.account_output_dir", side_effect=self.output_dir)
        self.patch("services.voice_agent_service._agent_diag")

    def patch(self, target, *args, **kwargs):
        handle = patch(target, *args, **kwargs)
        value = handle.start()
        self.addCleanup(handle.stop)
        return value

    def output_dir(self, user, account, course, lecture):
        return self.manifests / user / account / course / lecture

    def persist_manifest(self, lecture, *, note_id=None, status="completed"):
        identity = {"owner_user_id": "alice", "account_id": "owned",
                    "course_id": "linear", "lecture_id": lecture}
        attempt = {"run_id": "fixture-run", "operation": "process", "status": status,
                   "stage": "note_sync", "artifacts": {}}
        active = ({"run_id": "fixture-run", "status": "completed", "note_id": note_id,
                   "artifacts": {}} if note_id else None)
        write_manifest(self.output_dir("alice", "owned", "linear", lecture), {
            "schema_version": 1, "identity": identity,
            "latest_attempt": attempt, "active_result": active,
        })

    def query(self, text, responses):
        provider = FakeClient(responses)
        with patch("routes.voice_agent_routes.run_voice_agent", side_effect=lambda text, user, **kw:
                   run_voice_agent(text, user, provider, **kw)):
            response = self.client.post("/api/voice-agent/query", json={
                "text": text, "conversation_id": self.cid})
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["data"], provider

    def discover(self):
        return self.query("列出这门课的所有课次", [
            reply([tool("list_lectures", {"course_id": "linear"}, "discover")]),
            reply(content="1. 第一讲\n2. 第二讲"),
        ])

    def test_explicit_multiple_ordinals_and_ranges_query_the_full_selection(self):
        self.discover()
        for text in ('其中第一节和第二节哪些有笔记？', '第一节和第二节哪些有笔记？',
                     '其中第1、2节哪些有笔记？', '其中第一到第二节哪些有笔记？',
                     '其中第1-2节哪些有笔记？', '其中第一节至第二节哪些有笔记？',
                     '其中第一节和“第二讲”哪些有笔记？', '第一节和第二讲哪些有笔记？'):
            with self.subTest(text=text):
                data, provider = self.query(text, [reply([tool('list_lecture_note_statuses',
                    {'course_id': 'linear'}, 'selection')]), reply(content='第二讲有笔记。')])
                result = self.results(provider, 'selection')[-1]
                self.assertTrue(result['ok'], result)
                self.assertEqual([row['id'] for row in result['lectures']], ['older', 'latest'])
                self.assertEqual(result['scope_total'], 2)
                self.assertTrue(result['lectures'][1]['has_content'])
                self.assertEqual(data['answer'], '第二讲有笔记。')

    def test_repeated_ordinals_are_deduplicated_in_requested_order(self):
        self.discover()
        _, provider = self.query('其中第二节、第一节和第二节哪些有笔记？', [
            reply([tool('list_lecture_note_statuses', {'course_id': 'linear'}, 'dedup')]),
            reply(content='第二讲有笔记。')])
        result = self.results(provider, 'dedup')[0]
        self.assertEqual([row['id'] for row in result['lectures']], ['latest', 'older'])
        self.assertEqual(result['scope_total'], 2)

    def test_invalid_or_unsupported_selection_never_reads_a_guessed_subset(self):
        self.discover()
        for expression in ('第一节和第三节', '第0节和第1节', '第二节到第一节',
                           '第1至999999999节', '前两节', '除了第一节', '第1/2节',
                           '第十一节', '第1节到最后一节', '第一节或第二节',
                           '不是第一节，是第二节', '1、2节', '序号1和2', '第1节到'):
            with self.subTest(expression=expression):
                from services.voice_agent_service import _execute as execute
                with patch('services.voice_agent_service._execute', wraps=execute) as execution:
                    data, provider = self.query('其中' + expression + '哪些有笔记？', [
                        reply([tool('list_lecture_note_statuses', {'course_id': 'linear'}, 'invalid-selection')]),
                        reply(content='已查询全部所选课次。')])
                result = self.results(provider, 'invalid-selection')[-1]
                self.assertFalse(result['ok'], result)
                self.assertEqual(result['code'], 'LECTURE_SELECTION_INVALID')
                self.assertNotIn('已查询全部', data['answer'])
                self.assertIn('请', data['answer'])
                self.assertFalse(any(call.args[0] == 'list_lecture_note_statuses'
                                     for call in execution.call_args_list))

    def test_chinese_double_digit_ordinals_are_not_silently_treated_as_all(self):
        self.accounts.lectures = [lesson(f'l-{i}', '2026-10-10', '08:00:00', f'课次{i}') for i in range(12)]
        self.discover()
        _, provider = self.query('其中第十一节到第十二节哪些有笔记？', [
            reply([tool('list_lecture_note_statuses', {'course_id': 'linear'}, 'chinese-range')]),
            reply(content='这两节没有笔记。')])
        result = self.results(provider, 'chinese-range')[0]
        self.assertEqual([row['id'] for row in result['lectures']], ['l-10', 'l-11'])
        self.assertEqual(result['scope_total'], 2)

    def test_model_subset_cannot_claim_explicit_multi_selection_is_complete(self):
        self.discover()
        data, provider = self.query('其中第一节和第二节哪些有笔记？', [
            reply([tool('list_lecture_note_statuses', {'course_id': 'linear', 'lecture_ids': ['older']}, 'subset')]),
            reply(content='所选课次全部没有笔记。')])
        self.assertEqual(self.results(provider, 'subset')[0]['scope_total'], 2)
        self.assertIn('尚未查询', data['answer'])
        self.assertNotIn('所选课次全部没有笔记', data['answer'])

    def test_multiple_lecture_selection_never_authorizes_single_note_navigation(self):
        self.discover()
        for text in ('打开第一节和第二节的笔记', '打开第一节和第二讲的笔记'):
            with self.subTest(text=text):
                data, provider = self.query(text, [reply([tool('open_note',
                    {'note_id': 'published-note'}, 'multi-open')]), reply(content='已打开。')])
                self.assertFalse(self.results(provider, 'multi-open')[-1]['ok'])
                self.assertIsNone(data['navigation'])

    def test_batch_tool_cannot_broaden_a_single_explicit_ordinal(self):
        self.discover()
        _, provider = self.query('第二节有笔记吗？', [reply([tool('list_lecture_note_statuses',
            {'course_id': 'linear'}, 'single-batch')]), reply(content='第二讲有笔记。')])
        result = self.results(provider, 'single-batch')[0]
        self.assertEqual([row['id'] for row in result['lectures']], ['latest'])
        data, provider = self.query('第三节有笔记吗？', [reply([tool('list_lecture_note_statuses',
            {'course_id': 'linear'}, 'outside-batch')]), reply(content='已查完。')])
        self.assertEqual(self.results(provider, 'outside-batch')[0]['code'], 'LECTURE_SELECTION_INVALID')
        self.assertNotIn('已查完', data['answer'])

    @staticmethod
    def results(provider, prefix):
        return [json.loads(message["content"]) for message in provider.messages[-1]
                if message.get("role") == "tool"
                and message.get("tool_call_id", "").startswith(prefix)]

    def status_calls(self):
        return [tool("get_lecture_status", {"account_id": "owned", "course_id": "linear",
                                             "lecture_id": identifier}, f"status-{index}")
                for index, identifier in enumerate(("older", "latest"))]

    def execute_batch(self, **kwargs):
        args = _validate("list_lecture_note_statuses", {"course_id": "linear", **kwargs})
        with self.app.test_request_context("/"):
            session.update(user_id="alice", username="alice")
            return _execute("list_lecture_note_statuses", args, "alice")

    def persist_note(self, lecture, *, content="正文", state="active"):
        identifier = "note-" + lecture
        self.notes.append({"id": identifier, "user_id": "alice", "title": lecture + "笔记",
                           "content": content, "source_type": "look", "note_state": state,
                           "source": {"account_id": "owned", "course_id": "linear",
                                      "lecture_id": lecture, "course_name": "线性代数"}})
        write_json_list(self.notes_path, self.notes)
        self.persist_manifest(lecture, note_id=identifier)
        return identifier

    def test_collection_followup_can_read_each_authorized_candidate(self):
        self.discover()
        data, provider = self.query("其中哪些课次有笔记内容？", [
            reply(self.status_calls()), reply(content="第二讲有笔记，第一讲暂无笔记。")])
        results = self.results(provider, "status-")
        self.assertEqual([row.get("lecture_id") for row in results], ["older", "latest"])
        self.assertTrue(all(row.get("ok") for row in results), results)
        self.assertEqual([row["note_status"] for row in results], ["absent", "present"])
        self.assertIsNone(data["navigation"])

    def test_collection_query_does_not_rewrite_every_target_to_single_focus(self):
        self.discover()
        self.query("第二节课有笔记吗？", [reply([tool("get_lecture_status", {
            "course_id": "linear", "lecture_id": "latest"}, "select-second")]),
            reply(content="第二讲有笔记。")])
        _, provider = self.query("这些课次哪些已经完成笔记生成？", [
            reply(self.status_calls()), reply(content="第二讲已完成，第一讲尚未处理。")])
        results = self.results(provider, "status-")
        self.assertEqual([row.get("lecture_id") for row in results], ["older", "latest"])
        self.assertEqual([row["processing_status"] for row in results], ["not_started", "completed"])

    def test_first_page_selection_survives_contiguous_lecture_pages(self):
        # Exercise true contiguous transport pages with a deliberately small
        # page capacity, without filling the conversation with fifty fixtures.
        with patch("services.voice_agent_service._query_page", side_effect=lambda key, rows, args, size, **meta:
                   _query_page(key, rows, args, 1, **meta)):
            self.query("列出这门课的所有课次", [
                reply([tool("list_lectures", {"course_id": "linear", "offset": 0}, "page-0")]),
                reply([tool("list_lectures", {"course_id": "linear", "offset": 1}, "page-1")]),
                reply(content="1. 第一讲\n2. 第二讲"),
            ])
        _, provider = self.query("第一节课有笔记吗？", [
            reply([tool("get_lecture_status", {"course_id": "linear", "lecture_id": "older"}, "status-first")]),
            reply(content="第一讲暂无笔记。"),
        ])
        results = self.results(provider, "status-first")
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["ok"], results)
        self.assertEqual(results[0]["lecture_id"], "older")

    def test_batch_answers_twenty_five_candidates_with_one_status_call(self):
        self.accounts.lectures = [lesson(f"lecture-{i}", "2026-10-10", "08:00:00", f"第{i + 1}讲")
                                  for i in range(25)]
        self.notes = []
        self.persist_note("lecture-0", content="第一讲的实际持久化正文")
        self.persist_note("lecture-24", content="第二十五讲的实际持久化正文")
        self.discover()
        data, provider = self.query("刚才列出的课次中哪些有笔记内容？", [
            reply([tool("list_lecture_note_statuses", {"course_id": "linear"}, "batch")]),
            reply(content="第一讲和第二十五讲有笔记，其余暂无笔记。"),
        ])
        result = self.results(provider, "batch")[0]
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["scope"], "previous")
        self.assertEqual(result["total"], 25)
        self.assertIsNone(result["next_offset"])
        self.assertEqual([row["id"] for row in result["lectures"] if row["has_content"]],
                         ["lecture-0", "lecture-24"])
        self.assertEqual(len(provider.messages), 2)
        self.assertIsNone(data["navigation"])

    def test_explicit_batch_selection_ignores_prior_single_focus(self):
        self.discover()
        self.query("第二节课有笔记吗？", [reply([tool("get_lecture_status", {
            "course_id": "linear", "lecture_id": "latest"}, "select-second")]),
            reply(content="第二讲有笔记。")])
        _, provider = self.query("这些课次哪些已经完成笔记生成？", [
            reply([tool("list_lecture_note_statuses", {"course_id": "linear", "scope": "previous",
                        "lecture_ids": ["older", "latest"]}, "batch-focus")]),
            reply(content="第二讲已完成，第一讲尚未处理。"),
        ])
        result = self.results(provider, "batch-focus")[0]
        self.assertTrue(result["ok"], result)
        self.assertEqual([row["id"] for row in result["lectures"]], ["older", "latest"])
        self.assertEqual([row["note_status"] for row in result["lectures"]], ["absent", "present"])

    def test_batch_uses_persisted_notes_and_does_not_infer_note_from_completed_task(self):
        identifiers = ["published", "completed-only", "running", "failed", "empty", "deleted"]
        self.accounts.lectures = [lesson(i, "2026-10-10", "08:00:00") for i in identifiers]
        self.notes = []
        self.persist_note("published")
        self.persist_note("empty", content="   ")
        self.persist_note("deleted", state="deleted")
        self.persist_manifest("completed-only", status="completed")
        self.persist_manifest("failed", status="failed")
        self.task_rows = [{"id": "running-task", "owner_user_id": "alice", "source_type": "look",
                           "source": {"account_id": "owned", "course_id": "linear", "lecture_id": "running"},
                           "status": "running"}]
        result = self.execute_batch(scope="course")
        rows = {row["id"]: row for row in result["lectures"]}
        self.assertEqual(set(rows), set(identifiers))
        self.assertEqual(rows["published"]["note_status"], "present")
        self.assertTrue(rows["published"]["has_content"])
        self.assertTrue(rows["published"]["note_validity_verified"])
        self.assertEqual(rows["completed-only"]["processing_status"], "completed")
        self.assertEqual(rows["completed-only"]["note_status"], "absent")
        self.assertFalse(rows["completed-only"]["has_content"])
        self.assertEqual(rows["running"]["processing_status"], "running")
        self.assertEqual(rows["failed"]["processing_status"], "failed")
        self.assertFalse(rows["empty"]["has_content"])
        self.assertEqual(rows["deleted"]["note_status"], "deleted")
        self.assertFalse(rows["deleted"]["has_content"])

    def test_batch_empty_explicit_selection_is_not_broadened_to_course(self):
        result = self.execute_batch(scope="course", lecture_ids=[])
        self.assertEqual(result["lectures"], [])
        self.assertEqual(result["total"], 0)
        self.assertIsNone(result["next_offset"])

    def test_batch_single_explicit_selection_only_returns_that_lecture(self):
        result = self.execute_batch(scope="course", lecture_ids=["latest"])
        self.assertEqual([row["id"] for row in result["lectures"]], ["latest"])
        self.assertTrue(result["lectures"][0]["has_content"])

    def test_batch_pagination_keeps_every_lecture_and_queries_only_one_page(self):
        self.accounts.lectures = [lesson(f"lecture-{i}", "2026-10-10", "08:00:00") for i in range(81)]
        expected = [row["id"] for row in self.accounts.lectures]
        received = []
        offset = 0
        while True:
            result = self.execute_batch(scope="course", offset=offset)
            self.assertEqual(result["total"], len(expected))
            self.assertLessEqual(len(result["lectures"]), 50)
            self.assertLessEqual(len(json.dumps({"ok": True, **result}, ensure_ascii=False)), 8000)
            received.extend(row["id"] for row in result["lectures"])
            if result["next_offset"] is None:
                break
            self.assertGreater(result["next_offset"], offset)
            offset = result["next_offset"]
        self.assertEqual(received, expected)
        self.assertEqual(len(set(received)), 81)

    def test_batch_rejects_invalid_lecture_and_other_account(self):
        for kwargs in ({"lecture_ids": ["not-a-course-member"]}, {"account_id": "foreign"}):
            with self.subTest(kwargs=kwargs), self.assertRaises((AgentError, AccountNotFoundError)):
                self.execute_batch(scope="course", **kwargs)
        with self.assertRaises(AgentError):
            _validate("list_lecture_note_statuses", {"course_id": "linear", "lecture_ids": ["../forged"]})

    def test_batch_manifest_failure_is_unknown_not_absent(self):
        root = self.output_dir("alice", "owned", "linear", "older")
        root.mkdir(parents=True, exist_ok=True)
        (root / "manifest.json").write_text("not-json", encoding="utf-8")
        result = self.execute_batch(scope="course")
        rows = {row["id"]: row for row in result["lectures"]}
        self.assertEqual(rows["older"]["query_status"], "failed")
        self.assertEqual(rows["older"]["note_status"], "unknown")
        self.assertEqual(rows["older"]["processing_status"], "unknown")
        self.assertIsNone(rows["older"]["has_content"])
        self.assertTrue(rows["older"]["error_code"])
        self.assertTrue(rows["latest"]["has_content"])

    def test_all_previously_listed_lectures_does_not_expand_filtered_collection(self):
        self.accounts.lectures.append(lesson("not-listed", "2026-10-24", "14:00:00", "第三讲"))
        self.query("先列出这门课前两次课次", [
            reply([tool("list_lectures", {"course_id": "linear", "limit": 2}, "subset")]),
            reply(content="1. 第一讲\n2. 第二讲"),
        ])
        _, provider = self.query("刚才列出的所有课次中哪些有笔记？", [
            reply([tool("list_lecture_note_statuses", {"course_id": "linear", "scope": "previous"}, "subset-status")]),
            reply(content="刚才的两次课中，第二讲有笔记。"),
        ])
        result = self.results(provider, "subset-status")[0]
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["scope"], "previous")
        self.assertEqual(result["total"], 2)
        self.assertEqual([row["id"] for row in result["lectures"]], ["older", "latest"])

    def test_partial_status_page_does_not_replace_original_collection_next_turn(self):
        self.accounts.lectures = [lesson(f"lecture-{i}", "2026-10-10", "08:00:00") for i in range(81)]
        with patch("services.voice_agent_service._query_page", side_effect=lambda key, rows, args, size, **meta:
                   _query_page(key, rows, args, 30, **meta)):
            self.query("列出这门课的所有课次", [
                reply([tool("list_lectures", {"course_id": "linear", "offset": 0}, "all-0")]),
                reply([tool("list_lectures", {"course_id": "linear", "offset": 30}, "all-30")]),
                reply([tool("list_lectures", {"course_id": "linear", "offset": 60}, "all-60")]),
                reply(content="已按顺序列出81次课次。"),
            ])
        with patch("services.voice_agent_service._query_page", side_effect=lambda key, rows, args, size, **meta:
                   _query_page(key, rows, args, 10, **meta)):
            _, provider = self.query("其中哪些课次有笔记？", [
                reply([tool("list_lecture_note_statuses", {"course_id": "linear"}, "status-page-0")]),
                reply(content="只完成了前10次状态查询，剩余课次尚未确认。"),
            ])
            first = self.results(provider, "status-page-0")[0]
            self.assertEqual(first["total"], 81)
            self.assertEqual(first["next_offset"], 10)
            _, provider = self.query("继续查询这些课次的笔记情况", [
                reply([tool("list_lecture_note_statuses", {"course_id": "linear", "scope": "previous",
                            "offset": 10}, "status-page-10")]),
                reply(content="又确认了后续10次，其他未查询课次仍未知。"),
            ])
        result = self.results(provider, "status-page-10")[0]
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["total"], 81)
        self.assertEqual([row["id"] for row in result["lectures"]], [f"lecture-{i}" for i in range(10, 20)])
        self.assertEqual(result["next_offset"], 20)

    def test_previous_collection_rejects_ids_not_displayed_and_account_injection(self):
        self.accounts.lectures.append(lesson("not-listed", "2026-10-24", "14:00:00"))
        self.query("列出前两次课次", [
            reply([tool("list_lectures", {"course_id": "linear", "limit": 2}, "subset")]),
            reply(content="1. 第一讲\n2. 第二讲"),
        ])
        for index, arguments in enumerate((
            {"course_id": "linear", "lecture_ids": ["not-listed"]},
            {"course_id": "linear", "account_id": "foreign"},
        )):
            call_id = f"injected-{index}"
            with self.subTest(arguments=arguments):
                data, provider = self.query("其中哪些课次有笔记？", [
                    reply([tool("list_lecture_note_statuses", arguments, call_id)]),
                    reply(content="不应当采信这份回答。"),
                ])
                self.assertFalse(self.results(provider, call_id)[0]["ok"])
                self.assertIsNone(data["navigation"])

    def test_incomplete_page_cannot_be_presented_as_all_lectures_without_notes(self):
        self.discover()
        with patch('services.voice_agent_service._query_page', side_effect=lambda key, rows, args, size, **meta:
                   _query_page(key, rows, args, 1, **meta)):
            data, _ = self.query('其中哪些课次有笔记？', [
                reply([tool('list_lecture_note_statuses', {'course_id': 'linear'}, 'partial')]),
                reply(content='全部课次都没有笔记。'),
            ])
        self.assertNotIn('全部课次都没有笔记', data['answer'])
        self.assertIn('尚未查询', data['answer'])
        self.assertIn('1', data['answer'])

    def test_collection_status_wording_is_not_mistaken_for_reading_note_body(self):
        self.discover()
        expected = '第二讲有有效笔记内容，第一讲没有。'
        data, _ = self.query('查看这些课次的笔记内容情况', [
            reply([tool('list_lecture_note_statuses', {'course_id': 'linear'}, 'status-wording')]),
            reply(content=expected),
        ])
        self.assertEqual(data['answer'], expected)

    def test_other_user_cannot_reuse_collection_conversation(self):
        self.discover()
        with self.client.session_transaction() as state:
            state.update(user_id="bob", username="bob")
        with patch("routes.voice_agent_routes.run_voice_agent") as run:
            response = self.client.post("/api/voice-agent/query", json={
                "text": "其中哪些课次有笔记？", "conversation_id": self.cid})
        self.assertEqual(response.status_code, 404)
        run.assert_not_called()

    def test_model_subset_or_limit_cannot_hide_unqueried_original_candidates(self):
        self.discover()
        for index, arguments in enumerate(({'course_id': 'linear', 'lecture_ids': ['older']},
                                           {'course_id': 'linear', 'limit': 1})):
            with self.subTest(arguments=arguments):
                call_id = f'narrow-{index}'
                data, provider = self.query('其中哪些课次有笔记？', [
                    reply([tool('list_lecture_note_statuses', arguments, call_id)]),
                    reply(content='所有课次都没有笔记。'),
                ])
                result = self.results(provider, call_id)[0]
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['scope_total'], 2)
                self.assertIn('尚未查询', data['answer'])
                self.assertNotIn('所有课次都没有笔记', data['answer'])

    def test_single_status_call_for_collection_cannot_hide_unqueried_candidates(self):
        self.discover()
        data, _ = self.query('其中哪些课次有笔记？', [
            reply([tool('get_lecture_status', {'course_id': 'linear', 'lecture_id': 'older'}, 'one-status')]),
            reply(content='所有课次都没有笔记。'),
        ])
        self.assertIn('尚未查询', data['answer'])
        self.assertNotIn('所有课次都没有笔记', data['answer'])

    def test_this_course_reference_does_not_accept_another_accessible_course(self):
        self.discover()
        with patch.object(self.accounts, 'get_courses', return_value=[{'id': 'linear'}, {'id': 'another'}]):
            _, provider = self.query('这门课所有课次的笔记情况如何？', [
                reply([tool('list_lecture_note_statuses', {'course_id': 'another'}, 'wrong-course')]),
                reply(content='所有状态已查询。'),
            ])
        result = self.results(provider, 'wrong-course')[0]
        self.assertFalse(result['ok'])

    def test_partial_batch_followed_by_round_exhaustion_keeps_unqueried_range(self):
        self.discover()
        from services.voice_agent_service import _execute as execute
        def execute_then_fail(name, args, owner, **kwargs):
            if name == 'get_lecture_status':
                raise ConnectionError('synthetic-private-endpoint')
            return execute(name, args, owner, **kwargs)
        with patch('services.voice_agent_service._MAX_ROUNDS', 2), \
                patch('services.voice_agent_service._execute', side_effect=execute_then_fail), \
                patch('services.voice_agent_service._query_page', side_effect=lambda key, rows, args, size, **meta:
                      _query_page(key, rows, args, 1, **meta)):
            data, _ = self.query('其中哪些课次有笔记？', [
                reply([tool('list_lecture_note_statuses', {'course_id': 'linear'}, 'partial')]),
                reply([tool('get_lecture_status', {'course_id': 'linear', 'lecture_id': 'latest'}, 'failed')]),
            ])
        self.assertIn('尚未查询', data['answer'])
        self.assertIn('网络', data['answer'])

    def test_partial_batch_followed_by_call_budget_failure_keeps_unqueried_range(self):
        self.discover()
        with patch('services.voice_agent_service._query_page', side_effect=lambda key, rows, args, size, **meta:
                   _query_page(key, rows, args, 1, **meta)):
            data, _ = self.query('其中哪些课次有笔记？', [
                reply([tool('list_lecture_note_statuses', {'course_id': 'linear'}, 'partial')]),
                reply([tool('get_lecture_status', {'course_id': 'linear', 'lecture_id': 'latest'}, str(i)) for i in range(10)]),
            ])
        self.assertIn('调用次数', data['answer'])
        self.assertIn('尚未查询', data['answer'])

    def test_browser_collection_followup_uses_real_panel_and_query_route(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest('Playwright is not installed')
        from flask import render_template_string
        from jinja2 import FileSystemLoader
        from urllib.parse import urlsplit

        root = Path(__file__).resolve().parent.parent
        self.app.jinja_loader = FileSystemLoader(str(root / 'templates'))
        self.app.static_folder = str(root / 'static')
        self.app.context_processor(lambda: {'csrf_token': lambda: 'fixture-csrf'})
        self.app.add_url_rule('/_collection_test', 'collection_test', lambda: render_template_string(
            '<!doctype html><html><body>{% include "components/navbar.html" %}</body></html>'))
        provider = FakeClient([
            reply([tool('list_lectures', {'course_id': 'linear'}, 'browser-list')]),
            reply(content='1. 第一讲\n2. 第二讲'),
            reply([tool('list_lecture_note_statuses', {'course_id': 'linear'}, 'browser-batch')]),
            reply(content='第二讲有有效笔记内容，第一讲暂无笔记。'),
        ])
        requests, errors = [], []
        def serve(route):
            url = urlsplit(route.request.url)
            if url.hostname != 'collections.test':
                route.abort()
                return
            if url.path.startswith('/api/') and not url.path.startswith('/api/voice-agent/'):
                route.fulfill(json={'success': True, 'data': []})
                return
            if route.request.method == 'POST':
                if url.path.endswith('/query'):
                    requests.append(route.request.post_data_json)
                response = self.client.post(url.path, json=route.request.post_data_json)
            else:
                response = self.client.get(url.path)
            route.fulfill(status=response.status_code, content_type=response.content_type, body=response.get_data())
            response.close()

        with patch('routes.voice_agent_routes.run_voice_agent', side_effect=lambda text, user, **kwargs:
                   run_voice_agent(text, user, provider, **kwargs)), sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.add_init_script('window.LectureMateMarkdownMath = {render: async (target, source) => {target.textContent=source; return true;}};')
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.route('**/*', serve)
                page.goto('http://collections.test/_collection_test')
                page.locator('[data-agent-open]').click()
                for text, expected in (('列出这门课所有课次', '第一讲'),
                                       ('其中哪些课次有笔记内容？', '第二讲有有效笔记内容')):
                    page.locator('[data-agent-input]').fill(text)
                    page.locator('[data-agent-send]').click()
                    expect(page.locator('[data-agent-messages]')).to_contain_text(expected)
                    expect(page.locator('[data-agent-send]')).to_be_enabled()
                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[0]['conversation_id'], requests[1]['conversation_id'])
                self.assertTrue(self.results(provider, 'browser-batch')[0]['ok'])
                self.assertFalse(errors, errors)
            finally:
                browser.close()

    def test_empty_course_returns_a_complete_empty_collection(self):
        self.accounts.lectures = []
        result = self.execute_batch(scope='course')
        self.assertEqual(result['lectures'], [])
        self.assertEqual(result['total'], 0)
        self.assertIsNone(result['next_offset'])

    def test_course_query_follows_pages_to_include_last_of_eighty_one_lectures(self):
        self.accounts.lectures = [lesson(f'l-{i}', '2026-10-10', '08:00:00', f'课次{i}') for i in range(81)]
        self.notes = []
        self.persist_note('l-80', content='最后一次课的真实正文')
        checked, offsets = [], []
        def model(_provider, messages, _tools, **kwargs):
            offset = 0
            if messages[-1]['role'] == 'tool':
                result = json.loads(messages[-1]['content'])
                self.assertTrue(result['ok'], result)
                checked.extend(result['lectures'])
                offset = result['next_offset']
                if offset is None:
                    return {'content': '已核对全部81课次，最后一次课有笔记内容。', 'tool_calls': []}
            offsets.append(offset)
            return {'content': '', 'tool_calls': [{'id': f'page-{offset}', 'name': 'list_lecture_note_statuses',
                     'arguments': {'course_id': 'linear', 'scope': 'course', 'offset': offset}}]}
        with patch('services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools', new=model):
            data, _ = self.query('这门课所有课次的笔记情况如何？', [])
        self.assertEqual([row['id'] for row in checked], [f'l-{i}' for i in range(81)])
        self.assertTrue(checked[-1]['has_content'])
        self.assertGreater(len(offsets), 1)
        self.assertLessEqual(len(offsets), 10)
        self.assertIn('全部81', data['answer'])

    def test_cached_collection_identity_never_caches_note_state(self):
        self.discover()
        self.query('其中哪些课次有笔记？', [
            reply([tool('list_lecture_note_statuses', {'course_id': 'linear'}, 'before-delete')]),
            reply(content='第二讲有笔记。'),
        ])
        write_json_list(self.notes_path, [{**self.notes[0], 'note_state': 'deleted'}])
        _, provider = self.query('这些课次现在的笔记情况如何？', [
            reply([tool('list_lecture_note_statuses', {'course_id': 'linear'}, 'after-delete')]),
            reply(content='第二讲笔记已经删除。'),
        ])
        row = self.results(provider, 'after-delete')[0]['lectures'][1]
        self.assertEqual(row['note_status'], 'deleted')
        self.assertFalse(row['has_content'])

    def test_model_failure_after_partial_page_preserves_known_and_unknown_range(self):
        from services.llm.openai_compatible_provider import LLMProviderError
        self.discover()
        responses = iter([
            {'content': '', 'tool_calls': [{'id': 'partial-model', 'name': 'list_lecture_note_statuses',
                                          'arguments': {'course_id': 'linear'}}]},
            LLMProviderError('synthetic-private-error', 'LLM_TIMEOUT'),
        ])
        def model(*args, **kwargs):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result
        with patch('services.voice_agent_service._query_page', side_effect=lambda key, rows, args, size, **meta:
                   _query_page(key, rows, args, 1, **meta)), \
                patch('services.voice_agent_service.OpenAICompatibleProvider.generate_with_tools', side_effect=model):
            data, _ = self.query('其中哪些课次有笔记？', [])
        self.assertIn('模型回复超时', data['answer'])
        self.assertIn('尚未查询', data['answer'])
        self.assertNotIn('synthetic-private-error', data['answer'])


if __name__ == "__main__":
    unittest.main()
