import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from routes import look_routes
from services import course_review_service, note_service
from services.lecture_manifest_service import complete_attempt, create_attempt
from services.llm.llm_service import LLMService, LLMServiceError
from services.look_cache_service import LookCacheService
from services.processing_task_service import ProcessingTaskService, ProcessingTaskWorker
from services.review_coordinate_units import add_coordinate_units
from services.tongji_account_service import AccountNotFoundError


class CoordinateUnitMatchingTests(unittest.TestCase):
    quote = "以厘米为单位的图像坐标系，坐标记为 $(M,N)$。"
    identity = {"course_id": "course", "lecture_id": "one", "note_id": "note", "note_revision": "v1"}

    def setUp(self):
        self.notes = {"one": {**self.identity, "content": f"转换\n{self.quote}\n公式原文"}}
        self.evidence = {
            "unit": {**self.identity, "source_quote": self.quote},
            "axis": {**self.identity, "formula": "M=A/s, N=B/t", "condition": "轴平行"},
            "skew": {**self.identity, "formula": "M=(A+B)/s, N=B/t", "condition": "轴倾斜"},
        }

    def match(self, *points):
        topics = [{"title": "坐标转换", "points": [
            {"summary": summary, "evidence_ids": references} for summary, references in points
        ]}]
        return add_coordinate_units(topics, self.evidence, self.notes, "course")[0]["points"]

    def test_first_matching_conversion_gets_an_independent_source(self):
        first, second = self.match(("轴平行时 $M=A/s$、$N=B/t$。", ["axis"]),
                                   ("M=(A+B)/s，N=B/t。", ["skew"]))
        self.assertEqual(first["evidence_ids"], ["axis"])
        self.assertEqual(first["summary"], "轴平行时 $M=A/s$、$N=B/t$。")
        self.assertEqual(first["coordinate_units"], [{"text": "(M,N) 以厘米为单位", "evidence_id": "unit", "line": 2}])
        self.assertNotIn("coordinate_units", second)

    def test_unproven_conversion_or_existing_unit_is_not_supplemented(self):
        for summary, refs in (
            ("轴平行时 M=A/s。", ["axis"]),
            ("M_X=A/s，N_X=B/t。", ["axis"]),
            ("M=A/s-1，N=B/t。", ["axis"]),
            ("M=A/s，N=B/t。", ["unit"]),
            ("M=A/s，N=B/t。(M,N) 均以厘米为单位。", ["axis"]),
        ):
            with self.subTest(summary=summary, refs=refs):
                self.assertNotIn("coordinate_units", self.match((summary, refs))[0])
        first, second = self.match(("M=A/s，N=B/t。", ["axis"]), ("M、N 均按厘米计。", ["axis"]))
        self.assertNotIn("coordinate_units", first)
        self.assertNotIn("coordinate_units", second)

    def test_checks_current_scope_and_exact_independent_original(self):
        item, note = self.evidence["unit"].copy(), self.notes["one"].copy()
        cases = (
            ({"note_revision": "v0"}, {}),
            ({"note_id": "other"}, {}),
            ({"course_id": "other"}, {}),
            ({"lecture_id": "two"}, {}),
            ({"source_quote": f"另一条定义\n{self.quote}"}, {}),
            ({}, {"content": "原文缺失"}),
            ({}, {"content": f"{self.quote}\n{self.quote}"}),
        )
        for evidence_changes, note_changes in cases:
            with self.subTest(evidence=evidence_changes, note=note_changes):
                self.evidence["unit"] = {**item, **evidence_changes}
                self.notes["one"] = {**note, **note_changes}
                self.assertNotIn("coordinate_units", self.match(("M=A/s，N=B/t。", ["axis"]))[0])
        self.evidence["unit"] = item
        self.notes["one"] = note
        self.notes["two"] = {**note, "lecture_id": "two", "note_id": "other"}
        self.evidence["axis"].update(lecture_id="two", note_id="other")
        self.assertNotIn("coordinate_units", self.match(("M=A/s，N=B/t。", ["axis"]))[0])


class CourseReviewOutlineTests(unittest.TestCase):
    endpoint = "/api/look/accounts/account/courses/course/review-outline"
    lectures = [
        {"id": "one", "title": "行化简"},
        {"id": "two", "title": "秩与方程组"},
        {"id": "three", "title": "线性空间"},
        {"id": "four", "title": "特征值"},
    ]
    example = "求矩阵 [[1, 2], [2, 4]] 的秩，并判断对应齐次方程组解的情况。"

    def setUp(self):
        from app import app

        self.app = app
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user_id="student", username="student")
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.notes_file = Path(workspace.name) / "notes.json"
        self.notes_file.write_text("[]", encoding="utf-8")
        self.start_patch(patch.object(course_review_service, "COURSE_REVIEW_DIR", Path(workspace.name) / "reviews"))
        cache = LookCacheService(Path(workspace.name) / "look-cache")
        self.cache = cache
        self.start_patch(patch.object(look_routes, "get_look_cache_service", return_value=cache))
        self.start_patch(patch("services.look_cache_service.get_look_cache_service", return_value=cache))
        for module in (look_routes, note_service):
            self.start_patch(patch.object(module, "AUDIO_OUTPUT_FOLDER", Path(workspace.name) / "outputs"))
            self.start_patch(patch.object(module, "DATA_FILE", self.notes_file))
        self.manager = Mock()
        self.manager._lock = threading.RLock()
        self.manager.get_courses.return_value = [{"id": "course", "name": "线性代数"}]
        self.manager.get_active_account.return_value = {"id": "account"}
        self.manager.call.return_value = self.lectures
        self.start_patch(patch.object(look_routes, "get_tongji_account_service", return_value=self.manager))
        self.start_patch(patch("services.tongji_account_service.get_tongji_account_service", return_value=self.manager))
        settings = self.start_patch(patch("services.llm_settings_service.get_llm_settings_service")).return_value
        settings.connection_config.return_value = {}
        self.settings = settings
        self.task_service = ProcessingTaskService(Path(workspace.name) / "tasks.json")
        self.worker = ProcessingTaskWorker(self.task_service, look_routes.process_processing_task)
        for module in ("routes.look_routes", "routes.task_routes"):
            self.start_patch(patch(f"{module}.get_processing_task_service", return_value=self.task_service))
            self.start_patch(patch(f"{module}.enqueue_processing_task", self.worker.enqueue))
        self.worker.start()
        self.addCleanup(self.worker.stop)

    def start_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def publish(self, lecture_id, content, *, account_id="account", published=True):
        identity = {"owner_user_id": "student", "account_id": account_id,
                    "course_id": "course", "lecture_id": lecture_id}
        root = look_routes.account_output_dir("student", account_id, "course", lecture_id)
        attempt = create_attempt(root, identity, operation="regenerate")
        generation = root / "generations" / attempt["run_id"]
        generation.mkdir(parents=True)
        for name, text in {
            "notes.md": content, "transcript.txt": "original transcript", "transcript.srt": "srt",
            "transcript.json": json.dumps(identity), "timeline.txt": "timeline",
            "lecture_analysis.json": json.dumps({
                "class_analysis": {"topics": [{"title": "复习重点", "overview": "检查主元个数"}]},
                "notifications": [],
            }, ensure_ascii=False),
        }.items():
            (generation / name).write_text(text, encoding="utf-8")
        note = note_service.create_or_update_look_note(
            "student", "course", lecture_id, generation, account_id=account_id, username="student",
        )
        if published:
            complete_attempt(root, attempt, look_routes._generation_artifacts(generation), note["id"])
        return note["id"]

    def model(self):
        llm = self.start_patch(patch("services.course_review_service.get_llm_service")).return_value
        llm.generate_json.side_effect = self.generate
        return llm

    def generate(self, _prompt, payload, **_options):
        data = json.loads(payload)
        if "note" in data:
            source_id, text = next(iter(data["note"].items()))
            example_id = next((key for key, passage in data["note"].items() if self.example in passage), "")
            return {"evidence": [{
                "knowledge_point": text.splitlines()[0], "source_id": source_id, "example_id": example_id,
            }]}
        return self.summarize(self.synthesis_evidence(data))

    @staticmethod
    def synthesis_evidence(data):
        return [dict(zip(data["fields"], row + [""] * (len(data["fields"]) - len(row)), strict=True))
                for row in data["evidence"]]

    @staticmethod
    def summarize(evidence):
        return {"topics": [{
            "title": "从行化简到方程组",
            "points": [{"evidence_ids": [item["id"]], "summary": item["knowledge_point"].rstrip("。")[:32]} for item in evidence],
        }]}

    def update(self, ids, revision=0):
        return self.client.post(self.endpoint, json={"lecture_ids": ids, "revision": revision})

    def finish(self, response, status="completed"):
        self.assertEqual(response.status_code, 202, response.get_json())
        data = response.get_json()["data"]
        task = data.get("task", data)
        self.assertTrue(self.worker.join_idle(5))
        current = self.client.get(f"/api/tasks/{task['id']}").get_json()["data"]
        self.assertEqual(current["status"], status, current)
        return current

    def outline(self):
        response = self.client.get(self.endpoint)
        self.assertEqual(response.status_code, 200)
        return response.get_json()["data"]

    def test_read_only_outline_uses_cached_catalog_when_look_is_unavailable(self):
        self.cache.save_courses("student", "account", [{"id": "course", "name": "线性代数"}])
        self.cache.save_lectures("student", "account", "course", self.lectures)
        self.manager.get_courses.side_effect = AssertionError("cache hit must not read live courses")
        self.manager.call.side_effect = AssertionError("cache hit must not read live lectures")

        data = self.outline()

        self.assertEqual([item["lecture_id"] for item in data["lectures"]],
                         ["one", "two", "three", "four"])

    def test_read_only_outline_refuses_an_unreadable_course_list(self):
        self.manager.get_courses.return_value = {"unexpected": True}

        response = self.client.get(self.endpoint)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["data"]["code"], "LECTURE_ACCESS_DENIED")

    def test_published_outline_has_a_read_only_note_and_independent_reader(self):
        original = self.publish("one", f"按行列展开\n\n{self.example}")
        self.model()
        self.finish(self.update(["one"]))
        data = self.outline()
        self.assertEqual(data["outline"]["content"], "## 从行化简到方程组\n\n- 按行列展开〔1〕")
        published = [note for note in json.loads(self.notes_file.read_bytes()) if note["id"] != original]
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["content"], data["outline"]["content"])
        self.assertNotIn(published[0]["id"], {note["id"] for note in note_service.read_note_summaries()})
        self.assertEqual(self.client.get(f"/api/notes/{published[0]['id']}").status_code, 404)
        reader = self.client.get(data["outline_url"])
        self.assertEqual(reader.status_code, 200)
        self.assertIn(b'data-review-url=', reader.data)
        self.assertEqual(self.app.test_client().get(data["outline_url"]).status_code, 302)
        self.assertEqual(self.app.test_client().get(self.endpoint).status_code, 401)
        with patch.object(self.manager, "get_owned_account", side_effect=AccountNotFoundError()):
            self.assertEqual(self.client.get(self.endpoint).status_code, 404)
        self.publish("two", "另一节原笔记")
        self.assertEqual(self.outline()["outline"], data["outline"])

    def test_outline_uses_published_material_and_links_to_notes(self):
        note_one = self.publish("one", "行化简得到主元。")
        note_two = self.publish("two", f"秩与自由变量。\n\n{self.example}")
        self.publish("three", "未发布的草稿", published=False)
        self.publish("three", "另一个账号的内容", account_id="other")
        model = self.model()
        before = json.loads(self.notes_file.read_bytes())
        self.finish(self.update(["one", "two", "three"]))
        data = self.outline()
        self.assertEqual([item["state"] for item in data["lectures"]], ["included", "included", "missing", "missing"])
        points = data["topics"][0]["points"]
        evidence = [data["evidence"][point["evidence_ids"][0]] for point in points]
        self.assertEqual([item["lecture_id"] for item in evidence], ["one", "two"])
        self.assertEqual([item["note_id"] for item in evidence], [note_one, note_two])
        self.assertEqual(evidence[1]["example"], self.example)
        self.assertEqual(evidence[1]["formula"], "")
        for lecture, note_id in zip(data["lectures"], (note_one, note_two)):
            self.assertEqual(lecture["note_url"], f"/notes/{note_id}?from=course")
            self.assertEqual(self.client.get(lecture["note_url"]).status_code, 200)
            self.assertEqual(self.client.get(f"/api/notes/{note_id}").status_code, 200)
        materials = "\n".join(call.args[1] for call in model.generate_json.call_args_list)
        self.assertIn("检查主元个数", materials)
        self.assertNotIn("未发布的草稿", materials)
        self.assertNotIn("另一个账号的内容", materials)
        self.assertNotIn("original transcript", materials)
        self.assertEqual(before, [note for note in json.loads(self.notes_file.read_bytes())
                                  if note["source_type"] != note_service.COURSE_REVIEW_NOTE])
        self.settings.connection_config.assert_called_once_with("student")

    def test_synthesis_uses_names_and_conditions_without_projecting_examples_or_formulas(self):
        general = "- **通用方法**：一般系统先比较系数矩阵和增广矩阵的秩。本题取 a=2 后继续计算。"
        square_example = "- **方阵例题**：方阵时可用行列式。例如行列式为 6 时有唯一解。"
        self.publish("one", f"{general}\n{square_example}")
        model = self.model()

        def generate(prompt, payload, **_options):
            data = json.loads(payload)
            if "note" in data:
                first, second = data["note"]
                self.assertEqual(data["example_passage_ids"], [second])
                self.assertIn("通用判据和有附加前提的特例或快捷算法分条提取", prompt)
                return {"evidence": [
                    {"knowledge_point": "按秩判解", "condition": "一般非齐次系统",
                     "formula": "r(A)=r([A|b])=n 时有唯一解", "steps": "取 a=2 后继续计算", "source_id": first},
                    {"knowledge_point": "用行列式判解", "condition": "系数矩阵为方阵",
                     "formula": "det(A)≠0 时有唯一解", "steps": "求行列式", "source_id": second},
                ]}

            regular, shortcut = self.synthesis_evidence(data)
            self.assertEqual(regular["condition"], "一般非齐次系统")
            self.assertEqual(shortcut["condition"], "系数矩阵为方阵")
            self.assertNotIn(general, payload)
            self.assertNotIn(square_example, payload)
            self.assertEqual(data["fields"], ["id", "knowledge_point", "condition"])
            self.assertIn("行列式主题的条目示例：基本性质、按行列展开、行列变换", prompt)
            return self.summarize([regular, shortcut])

        model.generate_json.side_effect = generate
        self.finish(self.update(["one"]))
        saved = self.outline()
        refs = [point["evidence_ids"][0] for point in saved["topics"][0]["points"]]
        self.assertEqual(len(set(refs)), 2)
        self.assertTrue(all(len(ref) == 32 for ref in refs))
        self.assertEqual(saved["evidence"][refs[1]]["source_quote"], square_example)

    def test_extracted_passages_preserve_markdown_and_reject_rewritten_or_foreign_quotes(self):
        original = "**系数行列式**非零时，方程组有唯一解。"
        other = "相同笔记文字。"
        self.publish("one", original)
        self.publish("two", other)
        model = self.model()

        self.finish(self.update(["one"]))
        published = self.outline()
        self.assertEqual(next(iter(published["evidence"].values()))["source_quote"], original)
        first_passages = json.loads(model.generate_json.call_args_list[0].args[1])["note"]
        foreign_id = next(iter(first_passages))

        for invalid in ({"source_quote": "系数行列式非零时，方程组有唯一解。"},
                        {"source_id": foreign_id}, {"example_id": "unknown-passage"}):
            with self.subTest(invalid=invalid):
                def generate(prompt, payload, **options):
                    result = self.generate(prompt, payload, **options)
                    result["evidence"][0].update(invalid)
                    return result

                model.generate_json.side_effect = generate
                task = self.finish(self.update(["two"], revision=1), "failed")
                self.assertEqual(task["error"]["code"], "REVIEW_EXTRACTION_FAILED")
                self.assertEqual(self.outline(), published)

    def test_extraction_keeps_unique_unit_without_model_selection_and_reuses_checkpoint(self):
        quote = "4. **输出坐标**：以厘米为单位的图像坐标系，坐标记为 $(M,N)$。"
        example = "例题：先取 A=8 和 B=9。\n再除以 s=2 和 t=3。\n最后得到 M=4 和 N=3。"
        formula = "M=A/s, N=B/t"
        block = f"1. 输入坐标\n2. 比例系数\n3. 轴平行时 {formula}。\n{quote}"
        note_id = self.publish("one", f"{block}\n\n{example}")
        model = self.model()

        def generate(_prompt, payload, **_options):
            data = json.loads(payload)
            if "note" in data:
                passages = {text: ref for ref, text in data["note"].items()}
                self.assertIn(quote, passages)
                self.assertIn(block, passages)
                self.assertIn(passages[example], data["example_passage_ids"])
                return {"evidence": [{
                    "knowledge_point": "轴平行时换算两轴", "condition": "轴平行",
                    "formula": formula, "source_id": passages[block], "example_id": passages[example],
                }]}
            return {"topics": []}

        model.generate_json.side_effect = generate
        failed = self.finish(self.update(["one"]), "failed")
        path = course_review_service._record_path("student", "account", "course").with_suffix(".extractions.json")
        checkpoint = json.loads(path.read_text(encoding="utf-8"))["one"]
        ordinary, unit = checkpoint["evidence"]
        self.assertEqual(ordinary["source_quote"], block)
        self.assertEqual(ordinary["example"], example)
        self.assertEqual(ordinary["formula"], formula)
        self.assertEqual(unit["source_quote"], quote)
        self.assertEqual(unit["knowledge_point"], "(M,N) 以厘米为单位")
        self.assertEqual((unit["course_id"], unit["lecture_id"], unit["note_id"], unit["note_revision"]),
                         ("course", "one", note_id, checkpoint["note_revision"]))
        self.assertEqual(model.generate_json.call_count, 2)
        model.generate_json.side_effect = None
        model.generate_json.return_value = {"topics": [{"title": "坐标", "points": [
            {"summary": "轴平行时的坐标换算", "evidence_ids": ["1"]},
        ]}]}
        self.finish(self.client.post(f"/api/tasks/{failed['id']}/retry"))
        self.assertEqual(model.generate_json.call_count, 3)
        self.assertEqual(self.synthesis_evidence(json.loads(model.generate_json.call_args.args[1]))[-1]["knowledge_point"],
                         unit["knowledge_point"])
        self.assertEqual(self.outline()["evidence"][unit["id"]], unit)
        self.assertIn("轴平行时的坐标换算", self.outline()["outline"]["content"])
        self.assertNotIn(formula, self.outline()["outline"]["content"])

    def test_extraction_deduplicates_unit_definitions_and_skips_ambiguous_locations(self):
        repeated = "以厘米为单位的图像坐标系，坐标记为 $(M,N)$。"
        alternate = "1. **坐标定义**：" + repeated
        # Use distinct source wording to test deduplication independently of exact-position ambiguity.
        first = "1. **图像坐标**：以厘米为单位的成像坐标系，坐标记为 $(M,N)$。"
        ambiguous = "以米为单位的世界坐标系，坐标记为 $(A,B)$。"
        self.publish("one", f"概览\n{first}\n{alternate}\n{ambiguous}\n{ambiguous}")
        model = self.model()

        def generate(prompt, payload, **options):
            data = json.loads(payload)
            if "note" not in data:
                return self.generate(prompt, payload, **options)
            passages = {text: ref for ref, text in data["note"].items()}
            self.assertIn(first, passages)
            self.assertNotIn(alternate, passages)
            self.assertNotIn(ambiguous, passages)
            return {"evidence": [{"knowledge_point": "坐标按厘米计", "source_id": passages[first]}]}

        model.generate_json.side_effect = generate
        self.finish(self.update(["one"]))
        saved = list(self.outline()["evidence"].values())
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["source_quote"], first)
        self.assertEqual(saved[0]["knowledge_point"], "(M,N) 以厘米为单位")

    def test_flash_thinking_option_is_limited_to_official_review_requests(self):
        import httpx
        from openai import OpenAI
        from services.llm.openai_compatible_provider import OpenAICompatibleProvider

        scope = ("student", "account", "course")
        self.publish("one", "源笔记。")
        note = note_service.read_published_look_notes(*scope, ["one"])["one"]
        version = course_review_service._note_version(note)

        for provider, base_url, model, expected in (
            ("deepseek", "https://api.deepseek.com", "deepseek-flash", {"type": "disabled"}),
            ("deepseek", "https://api.deepseek.com/v1/", "deepseek-flash", {"type": "disabled"}),
            ("deepseek", "https://gateway.example/v1", "deepseek-flash", None),
            ("deepseek", "https://api.deepseek.com/beta", "deepseek-flash", None),
            ("custom", "https://api.deepseek.com", "deepseek-flash", None),
            ("qwen", "https://dashscope.aliyuncs.com/compatible-mode/v1", "deepseek-flash", None),
            ("deepseek", "https://api.deepseek.com", "deepseek-chat", None),
        ):
            with self.subTest(provider=provider, base_url=base_url, model=model):
                requests = []

                def send(request):
                    body = json.loads(request.content)
                    requests.append(body)
                    prompt, content = (message["content"] for message in body["messages"])
                    if content == "普通问答":
                        result = "普通回复"
                    elif prompt == "独立结构化请求":
                        result = content
                    else:
                        result = json.dumps(self.generate(prompt, content))
                    return httpx.Response(200, json={"choices": [
                        {"finish_reason": "stop", "message": {"role": "assistant", "content": result}},
                    ]})

                with OpenAI(api_key="test", base_url=base_url,
                            http_client=httpx.Client(transport=httpx.MockTransport(send))) as client:
                    llm = LLMService(provider, base_url, model, api_key="test", client_factory=lambda **_: client)
                    source = course_review_service._extract(scope, "one", "课次", note, version, lambda: llm)
                    course_review_service._synthesize({item["id"]: item for item in source["evidence"]}, lambda: llm)
                    self.assertEqual(llm.generate_text("答疑", "普通问答"), "普通回复")
                    self.assertEqual(llm.generate_json("独立结构化请求", '{"evidence": []}'), {"evidence": []})
                    tool_provider = OpenAICompatibleProvider(base_url, "test", model, client_factory=lambda **_: client)
                    tools = [{"type": "function", "function": {"name": "lookup"}}]
                    messages = [{"role": "system", "content": "答疑"}, {"role": "user", "content": "普通问答"}]
                    tool_provider.generate_with_tools(messages, tools)
                extract, synthesize, question, ordinary_json, tool_request = requests
                for request in (extract, synthesize):
                    if expected is None:
                        self.assertNotIn("thinking", request)
                    else:
                        self.assertEqual(request["thinking"], expected)
                self.assertEqual(extract["max_tokens"], 4_096)
                self.assertEqual(synthesize["max_tokens"], 8_192)
                self.assertNotIn("thinking", question)
                self.assertNotIn("thinking", ordinary_json)
                self.assertNotIn("thinking", tool_request)
                self.assertEqual(tool_request["tools"], tools)

    def test_truncated_completion_keeps_checkpoints_and_published_outline(self):
        self.publish("one", "行化简得到主元。")
        self.publish("two", "第二节笔记。")
        with patch.object(course_review_service, "get_llm_service") as factory:
            factory.return_value.generate_json.side_effect = self.generate
            self.finish(self.update(["one"]))
        published = self.outline()
        checkpoint = course_review_service._record_path("student", "account", "course").with_suffix(".extractions.json")
        saved_checkpoint = checkpoint.read_bytes()
        # A parseable prefix must not be accepted when the server marks it incomplete.
        completion = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="length", message=SimpleNamespace(content='{"evidence": []}'),
        )])
        create = Mock(return_value=completion)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        llm = LLMService(model="deepseek-flash", api_key="test", client_factory=lambda **_: client)
        with patch.object(course_review_service, "get_llm_service", return_value=llm):
            task = self.finish(self.update(["two"], revision=1), "failed")

        self.assertEqual(task["error"]["code"], "REVIEW_EXTRACTION_FAILED")
        self.assertEqual(task["progress"]["detail"], "已完成 0/1 批")
        self.assertEqual(checkpoint.read_bytes(), saved_checkpoint)
        self.assertEqual(self.outline(), published)
        self.assertEqual(create.call_args.kwargs["max_tokens"], course_review_service.EXTRACTION_OUTPUT_TOKENS)
        self.assertEqual(create.call_args.kwargs["extra_body"], {"thinking": {"type": "disabled"}})

        def finish_extraction_only(**options):
            prompt, payload = (message["content"] for message in options["messages"])
            extracted = "note" in json.loads(payload)
            return SimpleNamespace(choices=[SimpleNamespace(
                finish_reason="stop" if extracted else "length",
                message=SimpleNamespace(content=json.dumps(self.generate(prompt, payload))),
            )])

        create.side_effect = finish_extraction_only
        with patch.object(course_review_service, "get_llm_service", return_value=llm):
            task = self.finish(self.update(["two"], revision=1), "failed")

        self.assertEqual(task["error"]["code"], "REVIEW_MODEL_FAILED")
        self.assertEqual(task["progress"]["detail"], "已完成 1/1 批")
        pending = json.loads(checkpoint.read_text(encoding="utf-8"))
        self.assertEqual(pending["one"], json.loads(saved_checkpoint)["one"])
        self.assertTrue(pending["two"]["evidence"])
        self.assertEqual(self.outline(), published)
        self.assertEqual(create.call_args.kwargs["max_tokens"], course_review_service.SYNTHESIS_OUTPUT_TOKENS)
        self.assertEqual(create.call_args.kwargs["extra_body"], {"thinking": {"type": "disabled"}})

    def test_empty_selection_material_skips_the_model(self):
        model = self.model()
        response = self.update(["three", "four"])
        self.assertEqual(response.status_code, 422)
        data = response.get_json()["data"]
        self.assertEqual(data["code"], "REVIEW_NO_MATERIALS")
        self.assertEqual(self.outline()["revision"], 0)
        model.generate_json.assert_not_called()

    def test_enqueue_failure_leaves_no_review_task_or_outline(self):
        self.publish("one", "行化简得到主元。")
        model = self.model()
        with patch.object(look_routes, "enqueue_processing_task", side_effect=RuntimeError("queue unavailable")):
            response = self.update(["one"])
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.task_service.list_owned("student"), [])
        self.assertEqual(self.outline()["revision"], 0)
        model.generate_json.assert_not_called()

    def test_invalid_requests_and_cross_course_are_rejected_before_reading_notes(self):
        with patch("services.course_review_service.read_published_look_notes") as read:
            for ids in ([], ["one", "one"], ["one", 2], ["one"] * 6):
                self.assertEqual(self.update(ids).status_code, 400)
            self.assertEqual(self.update(["one"], revision=True).status_code, 400)
            response = self.update(["one", "foreign"])
            self.assertEqual(response.status_code, 404)
            response = self.client.post(self.endpoint.replace("/course/", "/foreign/"),
                                        json={"lecture_ids": ["one", "two"], "revision": 0})
            self.assertEqual(response.status_code, 403)
            self.manager.get_owned_account.side_effect = AccountNotFoundError()
            response = self.update(["one", "two"])
            self.assertEqual(response.status_code, 404)
            self.assertEqual(self.client.get(self.endpoint).status_code, 404)
            read.assert_not_called()

    def test_authentication_and_csrf_are_required(self):
        ids = {"lecture_ids": ["one", "two"], "revision": 0}
        self.assertEqual(self.app.test_client().post(self.endpoint, json=ids).status_code, 401)
        self.assertEqual(self.client.post(self.endpoint, json=ids, auto_csrf=False).status_code, 403)

    def test_synthesis_publishes_catalog_labels_and_merges_duplicate_references(self):
        self.publish("one", "转置前后的行列式相等。")
        self.publish("two", "转置不改变行列式。")
        self.publish("three", "同阶方阵乘积的行列式等于行列式的乘积。")
        self.publish("four", "同阶且均可逆的方阵相乘时，求逆反序。")
        model = self.model()

        def generate(prompt, payload, **options):
            data = json.loads(payload)
            if "note" in data:
                return self.generate(prompt, payload, **options)
            self.assertIn("先全课归并", prompt)
            first, second, product, inverse = self.synthesis_evidence(data)
            return {"topics": [
                {"title": "行列式", "points": [
                    {"summary": "基本性质", "evidence_ids": [first["id"], product["id"]]},
                    {"summary": "基本性质", "evidence_ids": [second["id"], first["id"]]},
                ]},
                {"title": "矩阵", "points": [{"summary": "乘积求逆", "evidence_ids": [inverse["id"]]}]},
            ]}

        model.generate_json.side_effect = generate
        self.finish(self.update(["four", "two", "three", "one"]))
        outline = self.outline()
        points = outline["topics"][0]["points"]
        self.assertEqual(len(points), 1)
        self.assertEqual([outline["evidence"][key]["lecture_id"] for key in points[0]["evidence_ids"]],
                         ["one", "three", "two"])
        self.assertEqual(outline["outline"]["content"], "## 行列式\n\n- 基本性质〔1、2、3〕\n\n## 矩阵\n\n- 乘积求逆〔4〕")
        self.assertEqual(model.generate_json.call_count, 5)

    def test_synthesis_rejects_formula_and_multiline_entries(self):
        model = Mock()
        evidence = {"source": {"knowledge_point": "行列式", "condition": ""}}
        for label in ("方阵可逆当 det(A)≠0。", "行列式 $ad-bc$", "行变换\n按行展开", "定义" * 17):
            with self.subTest(label=label):
                model.generate_json.return_value = {"topics": [{"title": "行列式", "points": [
                    {"summary": label, "evidence_ids": ["1"]},
                ]}]}
                with self.assertRaises(course_review_service.ReviewOutlineError) as error:
                    course_review_service._synthesize(evidence, lambda: model)
                self.assertEqual(error.exception.code, "REVIEW_RESPONSE_INVALID")

    def test_invalid_references_preserve_the_previous_outline(self):
        self.publish("one", "转置不改变行列式。")
        self.publish("two", "方阵乘积的行列式。")
        model = self.model()
        self.finish(self.update(["one"]))
        previous = self.outline()

        for refs in ([], ["foreign-id"]):
            with self.subTest(refs=refs):
                def generate(prompt, payload, **options):
                    if "note" in json.loads(payload):
                        return self.generate(prompt, payload, **options)
                    return {"topics": [{"title": "行列式", "points": [
                        {"summary": "支持来源无效", "evidence_ids": refs},
                    ]}]}

                model.generate_json.side_effect = generate
                task = self.finish(self.update(["two"], revision=1), "failed")
                self.assertEqual(task["error"]["code"], "REVIEW_RESPONSE_INVALID")
                self.assertEqual(self.outline(), previous)

    def test_empty_extraction_retracts_old_evidence_and_reuses_other_sources(self):
        self.publish("one", "行化简得到主元。")
        self.publish("two", f"秩与自由变量。\n\n{self.example}")
        model = self.model()
        self.finish(self.update(["one", "two"]))
        first = self.outline()
        old_id = first["topics"][0]["points"][0]["evidence_ids"][0]
        kept_id = first["topics"][0]["points"][1]["evidence_ids"][0]
        self.publish("one", "新版没有可复习内容。")
        self.assertEqual(self.outline()["lectures"][0]["source_state"], "changed")

        def generate(prompt, payload, **options):
            data = json.loads(payload)
            if "note" in data:
                self.assertEqual(data["lecture_id"], "one")
                return {"evidence": []}
            self.assertEqual([item["knowledge_point"] for item in self.synthesis_evidence(data)], ["秩与自由变量。"])
            return self.generate(prompt, payload, **options)

        model.generate_json.reset_mock()
        model.generate_json.side_effect = generate
        self.finish(self.update(["one", "two"], revision=1))
        revised = self.outline()
        self.assertEqual(revised["revision"], 2)
        self.assertEqual(revised["lectures"][0]["state"], "empty")
        self.assertNotIn(old_id, revised["evidence"])
        self.assertEqual(revised["topics"][0]["points"][0]["evidence_ids"], [kept_id])
        self.assertEqual(model.generate_json.call_count, 2)

    def test_model_failure_keeps_previous_publication_and_retry_reuses_extraction(self):
        self.publish("one", "行化简得到主元。")
        model = self.model()
        self.finish(self.update(["one"]))
        self.publish("one", "新版行化简得到主元。")
        previous = self.outline()

        def extraction_failure(*_args, **_options):
            return {"evidence": None}

        model.generate_json.side_effect = extraction_failure
        failed = self.finish(self.update(["one"], revision=1), "failed")
        self.assertEqual(failed["error"]["code"], "REVIEW_EXTRACTION_FAILED")
        self.assertEqual(self.outline(), previous)

        def synthesis_failure(prompt, payload, **options):
            if "evidence" in json.loads(payload):
                raise LLMServiceError("temporary model failure", 503)
            return self.generate(prompt, payload, **options)

        model.generate_json.side_effect = synthesis_failure
        failed = self.finish(self.update(["one"], revision=1), "failed")
        self.assertEqual(self.outline(), previous)
        model.generate_json.reset_mock()
        model.generate_json.side_effect = self.generate
        self.finish(self.client.post(f"/api/tasks/{failed['id']}/retry"))
        model.generate_json.assert_called_once()
        self.assertEqual(self.outline()["revision"], 2)
        self.assertEqual(self.outline()["topics"][0]["points"][0]["summary"], "新版行化简得到主元")

    def test_stale_unselected_source_is_excluded_from_synthesis(self):
        self.publish("one", "行化简得到主元。")
        self.publish("two", "秩与自由变量。")
        model = self.model()
        self.finish(self.update(["one"]))
        old_id = next(iter(self.outline()["evidence"]))
        self.publish("one", "新版笔记。")

        def generate(prompt, payload, **options):
            if "evidence" in json.loads(payload):
                return {"topics": [{"title": "行化简", "points": [
                    {"summary": "旧提纲结论", "evidence_ids": [old_id]},
                ]}]}
            return self.generate(prompt, payload, **options)

        model.generate_json.side_effect = generate
        task = self.finish(self.update(["two"], revision=1), "failed")
        self.assertEqual(task["error"]["code"], "REVIEW_RESPONSE_INVALID")
        self.assertEqual(self.outline()["lectures"][0]["source_state"], "changed")
        model.generate_json.side_effect = self.generate
        self.finish(self.update(["two"], revision=1))
        self.assertEqual(self.outline()["lectures"][0]["state"], "available")
        self.assertNotIn(old_id, self.outline()["evidence"])

    def test_changed_note_invalidates_only_its_checkpoint_and_retries_empty_withdrawal(self):
        ids = self.publish_seven_lectures()
        model = self.model()
        self.finish(self.update([ids[0]]))
        old_id = next(iter(self.outline()["evidence"]))
        self.publish(ids[0], "新版只有通知。")
        previous = self.outline()

        def change_note(prompt, payload, **options):
            data = json.loads(payload)
            if data.get("lecture_id") == ids[0]:
                return {"evidence": []}
            if "evidence" in data:
                self.publish(ids[0], "更新了一条通知。")
            return self.generate(prompt, payload, **options)

        model.generate_json.reset_mock()
        model.generate_json.side_effect = change_note
        task = self.finish(self.update(ids, revision=1), "failed")
        self.assertEqual(task["error"]["code"], "REVIEW_SOURCE_CHANGED")
        self.assertEqual(task["error"]["lecture_ids"], [ids[0]])
        self.assertIn("第 1 节", task["error"]["message"])
        self.assertEqual(self.model_steps(model), ids + ["synthesis"])
        self.assertEqual(self.outline(), previous)

        def extract_empty(prompt, payload, **options):
            if json.loads(payload).get("lecture_id") == ids[0]:
                return {"evidence": []}
            return self.generate(prompt, payload, **options)

        model.generate_json.reset_mock()
        model.generate_json.side_effect = extract_empty
        self.finish(self.client.post(f"/api/tasks/{task['id']}/retry"))
        self.assertEqual(self.model_steps(model), [ids[0], "synthesis"])
        revised = self.outline()
        self.assertEqual(revised["revision"], 2)
        self.assertEqual(revised["lectures"][0]["state"], "empty")
        self.assertNotIn(old_id, revised["evidence"])
        self.assertEqual(len(revised["evidence"]), 6)

    def test_empty_extraction_can_publish_an_empty_outline(self):
        self.publish("one", "转置不改变行列式。")
        model = self.model()
        self.finish(self.update(["one"]))
        self.publish("one", "新版仅有课堂通知。")
        model.generate_json.reset_mock()
        model.generate_json.side_effect = None
        model.generate_json.return_value = {"evidence": []}

        self.finish(self.update(["one"], revision=1))

        saved = self.outline()
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(saved["lectures"][0]["state"], "empty")
        self.assertEqual(saved["evidence"], {})
        self.assertEqual(saved["topics"], [])
        model.generate_json.assert_called_once()
        self.assertEqual(self.update(["one"], revision=2).status_code, 409)

    def test_concurrent_outline_revision_is_preserved(self):
        self.publish("one", "行化简得到主元。")
        self.publish("two", "秩与自由变量。")
        model = self.model()
        self.finish(self.update(["one"]))
        scope = ("student", "account", "course")
        def generate(prompt, payload, **options):
            if "evidence" in json.loads(payload):
                note_id = course_review_service._review_note_id(scope)
                note = note_service.read_course_review_note(scope[0], note_id)
                note_service.write_course_review_note(note, {**note["review"], "revision": 2})
            return self.generate(prompt, payload, **options)

        model.generate_json.side_effect = generate
        task = self.finish(self.update(["two"], revision=1), "failed")
        self.assertEqual(task["error"]["code"], "REVIEW_CONFLICT")
        self.assertEqual(task["error"]["lecture_ids"], ["two"])
        self.assertIn("秩与方程组", task["error"]["message"])
        self.assertEqual(self.outline()["revision"], 2)
        self.assertEqual(self.outline()["topics"][0]["points"][0]["summary"], "行化简得到主元")

    def test_legacy_test_outline_is_rebuilt_from_published_notes(self):
        self.publish("one", "当前已发布笔记。")
        path = course_review_service._record_path("student", "account", "course")
        course_review_service.write_json_object(path, {"revision": 7, "topics": [{"title": "旧稿"}], "sources": {}})
        self.model()

        self.assertEqual(self.outline()["revision"], 0)
        self.finish(self.update(["one"]))
        saved = self.outline()
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(saved["topics"][0]["points"][0]["summary"], "当前已发布笔记")

    def test_duplicate_submission_reuses_the_active_task_and_other_selection_is_blocked(self):
        self.publish("one", "行化简得到主元。")
        self.publish("two", "秩与方程组。")
        model = self.model()

        entered, release = threading.Event(), threading.Event()

        def paused_update(prompt, payload, **options):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test did not release fake model")
            return self.generate(prompt, payload, **options)

        model.generate_json.side_effect = paused_update
        response = self.update(["one"])
        try:
            self.assertEqual(response.status_code, 202)
            self.assertTrue(entered.wait(5))
            duplicate = self.update(["one"])
            self.assertEqual(duplicate.status_code, 202)
            self.assertEqual(duplicate.get_json()["data"]["task"]["id"], response.get_json()["data"]["task"]["id"])
            other = self.update(["two"])
            self.assertEqual(other.status_code, 409)
            self.assertEqual(other.get_json()["data"]["code"], "REVIEW_TASK_ACTIVE")
        finally:
            release.set()
        self.finish(response)
        self.assertEqual(model.generate_json.call_count, 2)

    def publish_seven_lectures(self):
        ids = [f"week-{number}" for number in range(1, 8)]
        self.manager.call.return_value = [
            {"id": lecture_id, "title": f"第 {number} 节", "date": f"2026-09-{number:02d}"}
            for number, lecture_id in reversed(list(enumerate(ids, 1)))
        ]
        for lecture_id in ids:
            self.publish(lecture_id, f"{lecture_id} 的笔记")
        return ids

    @staticmethod
    def model_steps(model):
        return [json.loads(call.args[1]).get("lecture_id", "synthesis")
                for call in model.generate_json.call_args_list]

    def queue_without_worker(self, ids, revision=0):
        with patch.object(look_routes, "enqueue_processing_task"):
            response = self.update(ids, revision=revision)
        self.assertEqual(response.status_code, 202, response.get_json())
        task = response.get_json()["data"]["task"]
        return self.task_service.transition(task["id"], "running")

    def test_interrupted_second_batch_resumes_from_first_batch_checkpoint(self):
        ids = self.publish_seven_lectures()
        model = self.model()
        self.finish(self.update([ids[0]]))
        self.publish(ids[0], f"{ids[0]} 的新版笔记")
        previous = self.outline()
        model.generate_json.reset_mock()
        task = self.queue_without_worker(list(reversed(ids)), revision=1)
        self.assertEqual(task["progress"]["detail"], "已完成 0/2 批")
        reports = []

        def report(stage, progress):
            reports.append(progress)
            self.task_service.update_progress(task["id"], stage, progress)

        def interrupt(prompt, payload, **options):
            if json.loads(payload).get("lecture_id") == ids[-1]:
                self.assertEqual(self.outline(), previous)
                raise InterruptedError("simulated process exit during second batch")
            return self.generate(prompt, payload, **options)

        model.generate_json.side_effect = interrupt
        with patch.object(course_review_service, "_publish", wraps=course_review_service._publish) as publish:
            with self.assertRaises(InterruptedError):
                look_routes.process_processing_task(task, report)
            self.assertEqual(self.model_steps(model), ids)
            self.assertEqual(reports[-1]["detail"], "已完成 1/2 批")
            self.assertEqual(self.outline(), previous)
            self.assertEqual(publish.call_count, 0)

            reopened = ProcessingTaskService(self.task_service.path)
            self.assertEqual(reopened.recover_interrupted()[0]["status"], "interrupted")
            model.generate_json.reset_mock()
            model.generate_json.side_effect = self.generate
            done = self.finish(self.client.post(f"/api/tasks/{task['id']}/retry"))
            self.assertEqual(done["id"], task["id"])
            self.assertEqual(done["progress"]["detail"], "已完成 2/2 批")
            self.assertEqual(self.model_steps(model), ids[5:] + ["synthesis"])
            publish.assert_called_once()

        saved = self.outline()
        self.assertEqual(saved["revision"], 2)
        self.assertEqual([item["state"] for item in saved["lectures"]], ["included"] * 7)
        self.assertEqual([point["summary"] for point in saved["topics"][0]["points"]],
                         [f"{ids[0]} 的新版笔记", *(f"{lecture_id} 的笔记" for lecture_id in ids[1:])])

    def test_queued_review_keeps_previous_outline_if_selected_notes_disappear(self):
        self.publish("one", "行化简得到主元。")
        self.publish("two", "秩与自由变量。")
        model = self.model()
        self.finish(self.update(["one"]))
        previous = self.outline()
        model.generate_json.reset_mock()
        with patch.object(look_routes, "enqueue_processing_task"):
            response = self.update(["two"], revision=1)
        self.assertEqual(response.status_code, 202)
        task = response.get_json()["data"]["task"]
        notes = json.loads(self.notes_file.read_text(encoding="utf-8"))
        for note in notes:
            if note["source"].get("lecture_id") == "two":
                note["note_state"] = "deleted"
        self.notes_file.write_text(json.dumps(notes), encoding="utf-8")

        self.worker.enqueue(task["id"])
        failed = self.finish(response, "failed")
        self.assertEqual(failed["error"]["code"], "REVIEW_NO_MATERIALS")
        self.assertEqual(failed["error"]["lecture_ids"], ["two"])
        self.assertEqual(self.outline()["revision"], previous["revision"])
        self.assertEqual(self.outline()["topics"], previous["topics"])
        model.generate_json.assert_not_called()

    def test_checkpoint_write_failure_does_not_report_batch_complete(self):
        ids = self.publish_seven_lectures()
        model = self.model()
        save = course_review_service.write_json_object

        def fail_second_checkpoint(path, record):
            if path.name.endswith(".extractions.json") and ids[-1] in record:
                raise OSError("checkpoint write failed")
            save(path, record)

        with patch.object(course_review_service, "write_json_object", side_effect=fail_second_checkpoint):
            task = self.finish(self.update(ids), "failed")
        self.assertEqual(task["error"]["code"], "REVIEW_STORAGE_UNAVAILABLE")
        self.assertEqual(task["progress"]["detail"], "已完成 1/2 批")
        self.assertEqual(self.model_steps(model), ids)
        self.assertEqual(self.outline()["revision"], 0)

        model.generate_json.reset_mock()
        self.finish(self.client.post(f"/api/tasks/{task['id']}/retry"))
        self.assertEqual(self.model_steps(model), ids[5:] + ["synthesis"])
        self.assertEqual(self.outline()["revision"], 1)

    def test_failed_synthesis_keeps_two_batches_for_retry(self):
        ids = self.publish_seven_lectures()
        model = self.model()
        self.finish(self.update([ids[0]]))
        previous = self.outline()

        def fail_synthesis(prompt, payload, **options):
            if "evidence" in json.loads(payload):
                raise LLMServiceError("temporary model failure")
            return self.generate(prompt, payload, **options)

        model.generate_json.reset_mock()
        model.generate_json.side_effect = fail_synthesis
        with patch.object(course_review_service, "_publish", wraps=course_review_service._publish) as publish:
            task = self.finish(self.update(ids[1:], revision=1), "failed")
            self.assertEqual(self.model_steps(model), ids[1:] + ["synthesis"])
            self.assertEqual(task["progress"]["detail"], "已完成 2/2 批")
            self.assertEqual(self.outline(), previous)
            publish.assert_not_called()

            model.generate_json.reset_mock()
            model.generate_json.side_effect = self.generate
            with patch.object(self.task_service, "update_progress", wraps=self.task_service.update_progress) as report:
                self.finish(self.client.post(f"/api/tasks/{task['id']}/retry"))
            report.assert_called_once_with(task["id"], "synthesizing_review", {
                "percent": 90, "message": "归纳整门课", "detail": "已完成 2/2 批",
            })
            self.assertEqual(self.model_steps(model), ["synthesis"])
            publish.assert_called_once()
        self.assertEqual(self.outline()["revision"], 2)
        self.assertEqual(len(self.outline()["evidence"]), 7)

    def test_restart_completes_task_whose_outline_was_published(self):
        ids = self.publish_seven_lectures()
        model = self.model()
        task = self.queue_without_worker(ids)
        with patch.object(course_review_service, "_publish", wraps=course_review_service._publish) as publish:
            def report(stage, progress):
                self.task_service.update_progress(task["id"], stage, progress)

            outcome = look_routes.process_processing_task(task, report)
            self.assertEqual(self.model_steps(model), ids + ["synthesis"])
            self.assertEqual(self.task_service.get(task["id"])["status"], "running")
            published = self.outline()
            self.assertEqual(published["revision"], 1)

            reopened = ProcessingTaskService(self.task_service.path)
            recovered, = reopened.recover_interrupted()
            self.assertEqual(recovered["status"], "completed")
            self.assertEqual(recovered["progress"], outcome["progress"])
            self.assertEqual(reopened.recover_interrupted(), [])
            stale_worker_report = Mock()
            self.assertEqual(look_routes.process_processing_task(task, stale_worker_report), outcome)
            stale_worker_report.assert_not_called()
            self.assertEqual(self.outline(), published)
            self.assertEqual(self.model_steps(model), ids + ["synthesis"])
            publish.assert_called_once()

    def test_larger_synthesis_input_budget_is_limited_to_official_deepseek(self):
        for base_url, extended in (("https://api.deepseek.com", True), ("https://custom.example/v1", False)):
            with self.subTest(base_url=base_url):
                llm = SimpleNamespace(provider="deepseek", model="deepseek-chat", base_url=base_url,
                                      generate_json=Mock(return_value={"topics": []}))

                def generate():
                    return course_review_service._generate(
                        lambda: llm, "x" * 25_000, {"evidence": []},
                        course_review_service.SYNTHESIS_OUTPUT_TOKENS, "归纳", "REVIEW_MODEL_FAILED",
                        course_synthesis=True,
                    )

                if extended:
                    self.assertEqual(generate(), {"topics": []})
                    self.assertEqual(llm.generate_json.call_args.kwargs["max_tokens"],
                                     course_review_service.SYNTHESIS_OUTPUT_TOKENS)
                else:
                    with self.assertRaises(course_review_service.ReviewOutlineError) as error:
                        generate()
                    self.assertEqual(error.exception.code, "REVIEW_INPUT_TOO_LARGE")
                    llm.generate_json.assert_not_called()

    def test_synthesis_input_budget_keeps_previous_version(self):
        self.publish("one", "行化简得到主元。")
        self.publish("two", "秩与自由变量。")
        model = self.model()
        self.finish(self.update(["one"]))
        previous = self.outline()
        model.generate_json.reset_mock()
        with patch.object(course_review_service, "REVIEW_CONTEXT_TOKENS", 9_000):
            task = self.finish(self.update(["two"], revision=1), "failed")
        self.assertEqual(task["error"]["code"], "REVIEW_INPUT_TOO_LARGE")
        model.generate_json.assert_called_once()
        self.assertIn("note", json.loads(model.generate_json.call_args.args[1]))
        self.assertEqual(self.outline(), previous)
        model.generate_json.reset_mock()
        self.finish(self.client.post(f"/api/tasks/{task['id']}/retry"))
        self.assertEqual(self.model_steps(model), ["synthesis"])
        self.assertEqual(self.outline()["revision"], 2)

    def test_browser_reads_outline_and_recovers_cross_batch_generation(self):
        from playwright.sync_api import expect, sync_playwright
        from werkzeug.serving import make_server

        ids = self.publish_seven_lectures() + ["week-8"]
        self.manager.call.return_value += [
            {"id": ids[-1], "title": "第 8 节", "date": "2026-09-08"},
            {"id": "missing", "title": "未发布的课次", "date": "2026-09-09", "start_time": "08:29:00"},
        ]
        self.publish(ids[-1], "第八节知识点。")
        first_example = "例一：先找主元。"
        first_pitfall = "提醒一：检查自由变量。"
        old_example = "例二：原始矩阵。"
        new_example = "例二：新版矩阵。"
        second_pitfall = "提醒二：留意增广列。"
        self.publish(ids[0], f"第一节原文。\n\n{first_example}\n\n{first_pitfall}")
        second_note = self.publish(ids[1], f"第二节原文。\n\n{old_example}\n\n{second_pitfall}")
        model = self.model()
        second_batch, allow_extraction = threading.Event(), threading.Event()
        synthesis, allow_failure = threading.Event(), threading.Event()
        fail_next_synthesis = False

        def generate(prompt, payload, **options):
            nonlocal fail_next_synthesis
            data = json.loads(payload)
            if data.get("lecture_id") == ids[6] and fail_next_synthesis:
                second_batch.set()
                if not allow_extraction.wait(20):
                    raise RuntimeError("test did not release extraction")
            if "note" in data:
                result = self.generate(prompt, payload, **options)
                if data["lecture_id"] in ids[:2]:
                    _, example_id, pitfall_id = data["note"]
                    result["evidence"][0].update(example_id=example_id, pitfall_id=pitfall_id)
                return result
            if fail_next_synthesis:
                synthesis.set()
                if not allow_failure.wait(20):
                    raise RuntimeError("test did not release synthesis")
                fail_next_synthesis = False
                return {"topics": {}}
            first, second, *remaining = self.synthesis_evidence(data)
            result = self.summarize([first, *remaining])
            result["topics"][0]["points"][0] = {
                "summary": "新版归纳目录" if remaining else "上一版归纳目录",
                "evidence_ids": [first["id"], second["id"]],
            }
            return result

        model.generate_json.side_effect = generate
        self.finish(self.update(ids[:2]))
        self.publish(ids[1], f"第二节新版原文。\n\n{new_example}\n\n{second_pitfall}")
        model.generate_json.reset_mock()
        fail_next_synthesis = True
        server = make_server("127.0.0.1", 0, self.app, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.context.route("**/*", lambda route: route.continue_()
                                   if route.request.url.startswith(origin + "/") else route.abort())
                page.context.add_cookies([{
                    "name": "session", "value": self.client.get_cookie("session").value, "url": origin,
                }])
                page.goto(f"{origin}/look/courses/course")
                open_outline = page.get_by_role("link", name="查看提纲")
                topics = page.locator("#lookMarkdown")
                progress = page.locator("#lookReviewProgress")
                coverage = page.locator("#lookReviewCoverage")
                original_course = f"{origin}/look/courses/course"
                return_to_course = page.get_by_role("link", name="返回", exact=True)
                expect(open_outline).to_be_visible()
                expect(coverage).to_be_visible()
                controls = page.locator(".look-lecture-toolbar").locator(
                    "#lookReviewGenerate, #lookReviewLink, #lookReviewCoverage, #lookRefreshLectures"
                )
                expect(controls).to_have_count(4)
                boxes = [control.bounding_box() for control in controls.all()]
                for left, right in zip(boxes, boxes[1:]):
                    self.assertLess(left["x"] + left["width"], right["x"])
                    self.assertAlmostEqual(left["y"] + left["height"] / 2, right["y"] + right["height"] / 2, delta=1)
                for width in (768, 390, 320):
                    page.set_viewport_size({"width": width, "height": 800})
                    overflow = page.locator(".look-lecture-toolbar").evaluate("node => node.scrollWidth - node.clientWidth")
                    self.assertLessEqual(overflow, 0, f"Toolbar overflows at {width}px")
                page.set_viewport_size({"width": 390, "height": 800})
                expect(page.get_by_text("上一版归纳目录")).to_have_count(0)
                open_outline.focus()
                open_outline.press("Enter")
                expect(page).to_have_url(f"{origin}/look/accounts/account/courses/course/review-outline")
                expect(topics).to_contain_text("上一版归纳目录")
                expect(topics).not_to_contain_text(first_example)
                expect(topics).not_to_contain_text(first_pitfall)
                sources = page.locator("#noteReviewReferences")
                expect(sources).to_contain_text("需重新纳入")
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
                export_outline = page.get_by_role("button", name="导出", exact=True)
                with page.expect_download() as exported:
                    export_outline.click()
                download = exported.value
                self.assertEqual(download.suggested_filename, "线性代数 - 课程复习提纲.md")
                markdown = download.path().read_text(encoding="utf-8")
                self.assertTrue(markdown.startswith("# 课程复习提纲\n\n线性代数\n"))
                self.assertIn(self.outline()["outline"]["content"], markdown)
                self.assertIn("## 来源笔记", markdown)
                self.assertIn("来源已更新，需重新纳入", markdown)

                page.route(f"**{self.endpoint}", lambda route: route.fulfill(
                    json={"success": True, "data": {"outline": None, "lectures": []}},
                ), times=1)
                page.reload()
                expect(page.get_by_text("暂无已发布的提纲。")).to_be_visible()
                expect(export_outline).to_be_disabled()
                page.reload()
                expect(topics).to_contain_text("上一版归纳目录")
                return_to_course.click()
                expect(page).to_have_url(original_course)

                missing = page.locator("article").filter(has_text="2026-09-09 · 08:29")
                expect(missing.get_by_role("checkbox")).to_be_disabled()
                page.get_by_role("button", name="全选", exact=True).click()
                page.get_by_role("checkbox", name="来源已更新 · 需重新纳入：2026-09-02").check()
                page.get_by_role("button", name="更新课程提纲").click()
                self.assertTrue(second_batch.wait(5))
                expect(progress).to_have_text("提取课次要点 · 已完成 1/2 批")
                expect(coverage).to_contain_text("已纳入 2 节")
                page.locator(".task-center-toggle").click()
                task_items = page.locator("#taskCenterPanel .task-center-item")
                expect(task_items.filter(has_text="提取课次要点")).to_contain_text("已完成 1/2 批")

                allow_extraction.set()
                self.assertTrue(synthesis.wait(5))
                expect(progress).to_have_text("归纳整门课 · 已完成 2/2 批")
                expect(task_items.filter(has_text="归纳整门课")).to_contain_text("处理中")
                page.reload()
                expect(progress).to_have_text("归纳整门课 · 已完成 2/2 批")
                open_outline.click()
                expect(topics).to_contain_text("上一版归纳目录")
                return_to_course.click()
                expect(coverage).to_contain_text("已纳入 2 节")

                allow_failure.set()
                expect(progress).to_contain_text("提纲任务失败 · 归纳整门课")
                expect(open_outline).to_be_visible()
                retry = page.get_by_role("button", name="重试提纲任务")
                with patch("routes.task_routes.enqueue_processing_task") as enqueue:
                    with page.expect_response(lambda response: response.url.endswith("/retry")) as retry_response:
                        retry.click()
                    self.assertEqual(retry_response.value.status, 202)
                    enqueue.assert_called_once()
                interrupted, = self.task_service.recover_interrupted()
                self.assertEqual(interrupted["status"], "interrupted")
                page.reload()
                expect(progress).to_contain_text("提纲任务已中断")
                expect(open_outline).to_be_visible()
                retry.click()
                # 自 c566620 起课程页在提纲任务完成后隐藏进度条，完成结果以提纲和覆盖节数体现。
                expect(progress).to_have_text("")
                expect(coverage).to_contain_text("已纳入 8 节")
                page.reload()
                open_outline.click()
                expect(topics).to_contain_text("新版归纳目录")
                self.assertEqual(self.model_steps(model), ids[1:] + ["synthesis", "synthesis"])

                second_source = sources.locator("li").nth(1)
                expect(second_source).not_to_contain_text("需重新纳入")
                source_link = second_source.get_by_role("link")
                expect(source_link).to_have_attribute("href", f"/notes/{second_note}?from=course")
                source_link.click()
                expect(page).to_have_url(f"{origin}/notes/{second_note}?from=course")
                expect(topics).to_contain_text(new_example)
                page.go_back()
                expect(topics).to_contain_text("新版归纳目录")

                notes = json.loads(self.notes_file.read_bytes())
                for note in notes:
                    if note["source"].get("lecture_id") == ids[0]:
                        note["note_state"] = "deleted"
                self.notes_file.write_text(json.dumps(notes), encoding="utf-8")
                page.reload()
                first_source = sources.locator("li").first
                expect(first_source).to_contain_text("来源不可用")
                expect(first_source.get_by_role("link")).to_have_count(0)
                self.assertEqual(errors, [])
            finally:
                allow_extraction.set()
                allow_failure.set()
                browser.close()
