import json
import os
import re
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch


class NavigationTemplateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = tempfile.TemporaryDirectory()
        os.environ["VOICE_NOTE_USE_APPDATA"] = "true"
        os.environ["VOICE_NOTE_USER_DATA_DIR"] = cls.workspace.name

        with patch.dict(os.environ, {"FLASK_DEBUG": "true", "WERKZEUG_RUN_MAIN": "false"}):
            from app import create_app

            with patch("app.acquire_single_process_lock"), patch("app.should_start_processing_task_worker", return_value=False):
                cls.app = create_app()
        cls.app.config.update(TESTING=True, SECRET_KEY="navigation-template-test-key")

    @classmethod
    def tearDownClass(cls):
        cls.workspace.cleanup()

    def setUp(self):
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = "navigation-test-user"
            session["username"] = "zxc"
            session["display_name"] = "zxc"

    @staticmethod
    def header_markup(markup):
        match = re.search(r'<header class="app-navbar"[^>]*>.*?</header>', markup, re.DOTALL)
        return match.group(0) if match else ""

    def test_main_pages_render_the_same_complete_navigation_structure(self):
        pages = {
            "/": "/",
            "/look": "/look",
            "/edit": None,
            "/notes": "/notes",
            "/notes/new": "/notes",
            "/login": None,
            "/register": None,
        }
        normalized_headers = []

        for path, active_href in pages.items():
            response = self.client.get(path)
            markup = response.get_data(as_text=True)
            header = self.header_markup(markup)

            self.assertEqual(response.status_code, 200)
            self.assertIn('class="app-navbar__brand"', header)
            self.assertIn('class="app-navbar__menu"', header)
            self.assertIn('class="app-navbar__right"', header)
            self.assertNotIn('settings-toggle', header)
            self.assertIn('data-auth-nav', header)
            self.assertIn('data-current-user', header)
            if active_href:
                self.assertRegex(header, rf'class="[^"]*app-navbar__link--active[^"]*" href="{re.escape(active_href)}"')
            else:
                self.assertNotIn('app-navbar__link--active', header)
            self.assertNotIn('href="/edit"', header)
            self.assertEqual(header.count('href="/notes"'), 1)
            if path not in {"/login", "/register"}:
                normalized_headers.append(header.replace(' app-navbar__link--active', ''))

        self.assertTrue(all(header == normalized_headers[0] for header in normalized_headers))

    def test_navbar_styles_are_scoped_and_active_state_does_not_change_metrics(self):
        from pathlib import Path

        styles = (Path(__file__).parents[1] / "static" / "css" / "style.css").read_text(encoding="utf-8")
        active_rule = re.search(
            r"\.app-navbar__link--active,\s*\.app-navbar__link:hover\s*\{([^}]*)\}", styles
        )

        self.assertIsNotNone(active_rule)
        self.assertNotRegex(styles, r"(?m)^\s*\.nav-link(?:\s|[.:,{])")
        for forbidden in ("font-size", "font-weight", "line-height", "padding", "height", "transform", "letter-spacing"):
            self.assertNotIn(forbidden, active_rule.group(1))

    def test_shared_navbar_has_narrow_screen_wrapping_on_every_page(self):
        from pathlib import Path

        styles = (Path(__file__).parents[1] / "static" / "css" / "style.css").read_text(encoding="utf-8")
        narrow = styles[styles.index("@media (max-width: 720px) {", styles.index(".detail-panel.full-page-detail")):]
        for selector in (".app-navbar", ".app-navbar__brand", ".app-navbar__menu", ".app-navbar__right"):
            with self.subTest(selector=selector):
                self.assertRegex(narrow, rf"(?m)^\s*{re.escape(selector)}\s*\{{")

    def test_all_shared_navbar_pages_load_the_same_settings_and_auth_bootstrap(self):
        for path in ["/", "/look", "/look/courses/course-1", "/notes", "/notes/note-1", "/login", "/register"]:
            with self.subTest(path=path):
                markup = self.client.get(path).get_data(as_text=True)
                self.assertIn('class="app-navbar"', markup)
                self.assertIn("js/main.js", markup)

    def test_logged_in_pages_share_agent_drawer_without_a_new_page(self):
        for path in ["/", "/look", "/notes", "/notes/note-1"]:
            with self.subTest(path=path):
                markup = self.client.get(path).get_data(as_text=True)
                self.assertIn('data-agent-open', markup)
                self.assertIn('data-agent-panel', markup)
                self.assertIn('data-agent-form', markup)
                self.assertIn('js/agent_panel.js', markup)

    def test_audio_composer_does_not_advertise_or_accept_video_files(self):
        markup = self.client.get("/").get_data(as_text=True)

        self.assertIn("选择要上传的本地音频文件", markup)
        self.assertNotIn("视频文件", markup)
        self.assertIn('accept=".mp3,.wav,.m4a,.webm,.ogg,.aac,.flac,audio/*"', markup)
        self.assertNotIn(".mp4", markup)

    def test_notes_page_has_a_create_note_action_and_new_route_opens_editor(self):
        notes_before = self.client.get("/api/notes").get_json()["data"]
        notes_markup = self.client.get("/notes").get_data(as_text=True)
        new_markup = self.client.get("/notes/new").get_data(as_text=True)
        notes_after = self.client.get("/api/notes").get_json()["data"]

        self.assertIn('class="page-heading notes-page-heading"', notes_markup)
        self.assertIn("<h1>我的笔记</h1>", notes_markup)
        self.assertNotIn("保存、搜索、查看、编辑、删除", notes_markup)
        self.assertNotIn("按标题、标签或正文关键词检索", notes_markup)
        self.assertIn('class="button primary" href="/notes/new">', notes_markup)
        self.assertIn('id="foldersToggleButton" class="collection-tab active"', notes_markup)
        self.assertIn('>文件夹</button>', notes_markup)
        self.assertEqual(notes_markup.count('class="collection-tab'), 4)
        self.assertIn('id="noteForm"', new_markup)
        self.assertIn('id="noteEditor"', new_markup)
        self.assertNotIn('data-note-id=', new_markup)
        self.assertEqual(len(notes_after), len(notes_before))

    def test_look_search_renders_results_in_the_current_page(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")

        payload = {"success": True, "message": "已搜索同济 Look 教学班", "data": {
            "account_id": "tongji_search_account",
            "classes": [
                {"id": "79182", "name": "高铁工程示例", "teacher": "张老师",
                 "class_name": "", "term": "20242",
                 "semester": {"id": "20242", "label": "2024-2025 第二学期"}},
                {"id": "52000", "name": "线性代数B", "teacher": "张甲",
                 "class_name": "01008", "term": "20261",
                 "semester": {"id": "20261", "label": "2026 年秋季学期"}},
            ],
            "page": 1, "per_page": 10, "total": 2,
            "upstream_total": 3, "scanned_pages": 1, "truncated": False,
            "terms": [{"id": "39", "label": "20261", "code": "20261"}],
        }}

        search_requests = []

        def serve(route):
            url = urlsplit(route.request.url)
            if url.path == "/api/look/search/terms":
                route.fulfill(body=json.dumps({"success": True, "data": {
                    "account_id": "tongji_search_account",
                    "terms": [{"id": "39", "label": "20261", "code": "20261"}],
                }}), content_type="application/json")
            elif url.path == "/api/look/search/courses":
                search_requests.append(url)
                route.fulfill(body=json.dumps(payload), content_type="application/json")
            elif url.path == "/api/look/follows":
                if route.request.method == "POST":
                    self.assertEqual(route.request.post_data_json, {
                        "course_id": "52000", "account_id": "tongji_search_account",
                    })
                    data = {"course": {"course_id": "52000", "course_name": "线性代数B",
                                       "teacher": "张甲", "semester": {"label": "20261"}}}
                else:
                    data = {"courses": []}
                route.fulfill(json={"success": True, "data": data})
            elif url.path == "/api/look/follows/52000":
                self.assertEqual(route.request.method, "DELETE")
                self.assertEqual(parse_qs(url.query)["account_id"], ["tongji_search_account"])
                route.fulfill(json={"success": True, "data": {"removed": True}})
            else:
                with self.client.get(url.path) as response:
                    route.fulfill(status=response.status_code, body=response.data, content_type=response.content_type)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 390, "height": 800})
            context.set_default_timeout(5000)
            context.route("**/*", serve)
            page = context.new_page()
            page.goto("http://lecturemate.test/look")
            course_name = page.get_by_role("searchbox", name="课程名")
            teacher = page.get_by_role("searchbox", name="授课教师")
            submit = page.get_by_role("button", name="搜索课程")
            course_name.fill("   ")
            submit.click()
            self.assertFalse(course_name.evaluate("(input) => input.validity.valid"))
            self.assertEqual(page.url, "http://lecturemate.test/look")
            self.assertEqual(search_requests, [])

            course_name.fill("线性代数B")
            teacher.fill("张甲")
            submit.click()
            results = page.locator("#lookSearchResults .look-search-result")
            expect(results).to_have_count(2)
            self.assertEqual(page.url, "http://lecturemate.test/look")
            self.assertEqual(len(search_requests), 1)
            query = parse_qs(search_requests[0].query)
            self.assertEqual(query["title"], ["线性代数B"])
            self.assertEqual(query["teacher"], ["张甲"])
            self.assertEqual(query["term"], ["39"])
            self.assertEqual(query["page"], ["1"])
            self.assertIn("张老师", results.nth(0).inner_text())
            self.assertIn("79182", results.nth(0).inner_text())
            self.assertIn("张甲", results.nth(1).inner_text())
            self.assertIn("52000", results.nth(1).inner_text())
            expect(page.locator("#lookSearchCount")).to_have_text("搜索结果 · 2 个教学班")
            expect(page.locator("#lookSearchSemester")).to_have_count(0)
            expect(page.locator("[data-look-capture]")).to_have_count(0)
            href = results.nth(1).get_by_role("link", name="查看课次").get_attribute("href")
            self.assertEqual(href, "/look/courses/52000?account=tongji_search_account")
            official = urlsplit(page.get_by_role("link", name="Look 官网").get_attribute("href"))
            self.assertEqual((official.scheme, official.netloc, official.path),
                             ("https", "look.tongji.edu.cn", "/searchContent"))
            self.assertEqual(parse_qs(official.query, keep_blank_values=True)["realname"], ["张甲"])
            follow = results.nth(1).get_by_role("button")
            follow_width = follow.bounding_box()["width"]
            follow.click()
            expect(follow).to_have_text("取消关注")
            self.assertEqual(follow.bounding_box()["width"], follow_width)
            expect(page.locator("#lookFollowsHeading")).to_have_text("关注课程（1）")
            expect(page.locator("#lookFollows")).to_contain_text("2026 秋季 · 52000")
            for width in (320, 768, 1024, 1440):
                page.set_viewport_size({"width": width, "height": 800})
                for selector in ("#lookSearch", "#lookSearchResults", "#lookFollows"):
                    self.assertTrue(page.locator(selector).evaluate("el => el.scrollWidth <= el.clientWidth"))
                if width >= 768:
                    self.assertAlmostEqual(course_name.bounding_box()["y"], submit.bounding_box()["y"], delta=1)
            self.assertEqual(results.nth(1).locator("h3").evaluate("el => getComputedStyle(el).fontSize"), "17px")
            self.assertEqual(follow.evaluate("el => getComputedStyle(el).minHeight"), "42px")
            self.assertIn("张甲 · 52000", results.nth(1).inner_text())
            page.locator("#lookFollows").get_by_role("button", name="取消关注").click()
            expect(follow).to_have_text("关注")
            expect(page.locator("#lookFollowsPanel")).to_be_hidden()
            course_name.fill("")
            expect(page.locator("#lookSearchSummary")).to_be_hidden()
            browser.close()

    def test_look_search_group_page_lists_classes_without_loading_replays(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")

        # Replay links are offered by default, but opening the catalog must still
        # read metadata only; the media request waits for a click.
        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = True
        self.addCleanup(self.app.config.__setitem__, "LOOK_SEARCH_REPLAY_ENABLED", True)

        payload = {"success": True, "message": "已读取课程课次", "data": {
            "account_id": "tongji_search_account",
            "group": {"key": "g1", "name": "线性代数B", "teacher": "张甲", "class_count": 2,
                      "semesters": [{"id": "20261", "label": "2026 年秋季学期"}]},
            "classes": [
                {"id": "52000", "class_name": "01008",
                 "semester": {"id": "20261", "label": "2026 年秋季学期"}, "error": "", "lectures": [
                     {"id": "9001001", "date": "2026-09-15", "period_label": "3-4",
                      "has_replay": True, "replay_status": "AVAILABLE"},
                     {"id": "1133479", "date": "2026-09-22", "period_label": "3-4",
                      "has_replay": False, "replay_status": "UNAVAILABLE"},
                 ]},
                {"id": "52001", "class_name": "01009",
                 "semester": {"id": "20262", "label": "2027 年春季学期"}, "error": "", "lectures": [
                     {"id": "1133500", "date": "2027-03-01", "period_label": "1-2",
                      "has_replay": True, "replay_status": "AVAILABLE"},
                 ]},
            ],
            "title": "线性代数B", "teacher": "张甲", "term": "20261", "truncated": False,
            "class_total": 2, "offset": 0, "has_more": False,
        }}
        catalog_requests, replay_requests = [], []

        def serve(route):
            url = urlsplit(route.request.url)
            if url.path.startswith("/api/look/search/groups/"):
                catalog_requests.append(url)
                route.fulfill(body=json.dumps(payload), content_type="application/json")
            elif "/replay" in url.path:
                replay_requests.append(url)
                route.fulfill(status=500, body="{}", content_type="application/json")
            else:
                query = f"?{url.query}" if url.query else ""
                with self.client.get(url.path + query) as response:
                    route.fulfill(status=response.status_code, body=response.data, content_type=response.content_type)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 390, "height": 800})
            context.set_default_timeout(5000)
            context.route("**/*", serve)
            page = context.new_page()
            page.goto("http://lecturemate.test/look/search/groups/g1"
                      "?title=线性代数B&teacher=张甲&term=20261&snapshot=s1&page=2")
            expect(page.locator("#lookGroupName")).to_have_text("线性代数B")
            semesters = page.locator("#lookGroupClasses .look-semester-group")
            expect(semesters).to_have_count(2)
            self.assertIn("教学班 52000 · 01008", semesters.nth(0).inner_text())
            self.assertIn("2026-09-15 · 第 3-4 节", semesters.nth(0).inner_text())
            self.assertIn("暂未提供录像", semesters.nth(0).inner_text())
            # Opening the catalog must not request any replay resource.
            self.assertEqual(replay_requests, [])
            self.assertEqual(len(catalog_requests), 1)
            query = parse_qs(catalog_requests[0].query)
            self.assertEqual(query["title"], ["线性代数B"])
            self.assertEqual(query["teacher"], ["张甲"])
            self.assertEqual(query["term"], ["20261"])
            self.assertEqual(query["snapshot"], ["s1"])
            self.assertNotIn("offset", query)
            self.assertEqual(page.locator("#lookGroupMore").is_hidden(), True)
            # The catalog only renders replay links; it must not request media.
            self.assertEqual(page.get_by_role("link", name="观看回放").count(), 2)
            self.assertNotIn("搜索回放待授权开放", page.locator("#lookGroupMeta").inner_text())
            browser.close()

    def test_an_expired_catalog_returns_to_the_filtered_search(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")

        first = {"success": True, "message": "已读取课程课次", "data": {
            "account_id": "tongji_search_account",
            "group": {"key": "g1", "name": "线性代数B", "teacher": "张甲", "class_count": 2,
                      "semesters": [{"id": "20261", "label": "2026 年秋季学期"}]},
            "classes": [{"id": "52000", "class_name": "01008",
                         "semester": {"id": "20261", "label": "2026 年秋季学期"}, "error": "", "lectures": [
                             {"id": "9001001", "date": "2026-09-15", "period_label": "3-4",
                              "has_replay": False, "replay_status": "UNAVAILABLE"}]}],
            "title": "线性代数B", "teacher": "张甲", "term": "20261", "truncated": False,
            "class_total": 2, "offset": 0, "has_more": True,
        }}
        expired = {"success": False, "message": "该课程链接已过期，请返回重新搜索",
                   "data": {"code": "LOOK_GROUP_EXPIRED"}}
        search_payload = {"success": True, "message": "已搜索同济 Look 教学班", "data": {
            "account_id": "tongji_search_account",
            "classes": [{"id": "52000", "name": "线性代数B", "teacher": "张甲",
                         "class_name": "01008", "term": "20261",
                         "semester": {"id": "20261", "label": "2026 年秋季学期"}}],
            "page": 2, "per_page": 10, "total": 12,
            "upstream_total": 12, "scanned_pages": 1, "truncated": False,
            "terms": [{"id": "39", "label": "20261", "code": "20261"}],
        }}
        catalog_requests, search_requests = [], []

        def serve(route):
            url = urlsplit(route.request.url)
            if url.path == "/api/look/search/terms":
                route.fulfill(body=json.dumps({"success": True, "data": {
                    "account_id": "tongji_search_account",
                    "terms": [{"id": "39", "label": "20261", "code": "20261"}],
                }}), content_type="application/json")
            elif url.path.startswith("/api/look/search/groups/"):
                query = parse_qs(url.query)
                catalog_requests.append(query)
                if "offset" in query:
                    route.fulfill(status=410, body=json.dumps(expired), content_type="application/json")
                else:
                    route.fulfill(body=json.dumps(first), content_type="application/json")
            elif url.path == "/api/look/search/courses":
                search_requests.append(url)
                route.fulfill(body=json.dumps(search_payload), content_type="application/json")
            elif url.path == "/api/look/active-account":
                route.fulfill(body=json.dumps({"success": True, "data": {
                    "account": {"id": "tongji_search_account", "username": "22500001"}}}),
                    content_type="application/json")
            elif url.path == "/api/look/courses":
                route.fulfill(body=json.dumps({"success": True, "data": {
                    "courses": [], "semesters": [], "semester": ""}}), content_type="application/json")
            else:
                query = f"?{url.query}" if url.query else ""
                with self.client.get(url.path + query) as response:
                    route.fulfill(status=response.status_code, body=response.data,
                                  content_type=response.content_type)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 390, "height": 800})
            context.set_default_timeout(5000)
            context.route("**/*", serve)
            page = context.new_page()
            page.goto("http://lecturemate.test/look/search/groups/g1"
                      "?title=线性代数B&teacher=张甲&term=20261&snapshot=s1&page=2")
            expect(page.locator("#lookGroupClasses .look-semester-group")).to_have_count(1)
            page.locator("#lookGroupMore").click()

            # The token cannot be retried, so the classes are dropped and the only
            # remaining destination is the search this catalog was opened from.
            expect(page.locator("#lookGroupClasses .look-semester-group")).to_have_count(0)
            expect(page.locator("#lookGroupMore")).to_be_hidden()
            self.assertTrue(page.locator("#lookGroupRefresh").is_disabled())
            back = page.locator("#lookGroupState a", has_text="返回重新搜索")
            self.assertEqual(parse_qs(urlsplit(back.get_attribute("href")).query), {
                "title": ["线性代数B"], "teacher": ["张甲"], "term": ["20261"], "page": ["2"],
            })
            back.click()
            page.wait_for_url("**/look?*")
            restored = urlsplit(page.url)
            self.assertEqual(restored.path, "/look")
            self.assertEqual(parse_qs(restored.query), {
                "title": ["线性代数B"], "teacher": ["张甲"], "term": ["20261"], "page": ["2"],
            })
            # The search must actually run again with the submitted conditions, so
            # the page is not merely a restored form.
            expect(page.locator("#lookSearchResults .look-search-result")).to_have_count(1)
            expect(page.locator("#lookSearchPage")).to_contain_text("第 2 / 2 页")
            self.assertEqual(len(search_requests), 1)
            restored_search = parse_qs(search_requests[0].query)
            self.assertEqual(restored_search["title"], ["线性代数B"])
            self.assertEqual(restored_search["teacher"], ["张甲"])
            self.assertEqual(restored_search["term"], ["39"])
            self.assertEqual(restored_search["page"], ["2"])
            # The dead token must not travel back into the new search.
            self.assertNotIn("snapshot", restored_search)
            # Leaving the catalog must not retry the expired token.
            self.assertEqual([query.get("offset") for query in catalog_requests], [None, ["1"]])
            browser.close()

    def test_clicking_a_lecture_requests_only_that_replay(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")

        # Simulate the gate being opened after Look's authorization is verified.
        self.app.config["LOOK_SEARCH_REPLAY_ENABLED"] = True
        self.addCleanup(self.app.config.__setitem__, "LOOK_SEARCH_REPLAY_ENABLED", True)
        payload = {"success": True, "message": "已读取课程课次", "data": {
            "account_id": "tongji_search_account",
            "group": {"key": "g1", "name": "线性代数B", "teacher": "张甲", "class_count": 1,
                      "semesters": [{"id": "20261", "label": "2026 年秋季学期"}]},
            "classes": [
                {"id": "52000", "class_name": "01008",
                 "semester": {"id": "20261", "label": "2026 年秋季学期"}, "error": "", "lectures": [
                     {"id": "9001001", "date": "2026-09-15", "period_label": "3-4",
                      "has_replay": True, "replay_status": "AVAILABLE"},
                 ]},
            ],
            "title": "线性代数B", "teacher": "张甲", "term": "20261", "truncated": False,
            "class_total": 1, "offset": 0, "has_more": False,
        }}
        replay_requests, catalog_requests = [], []
        search_requests = []

        def serve(route):
            url = urlsplit(route.request.url)
            if url.path == "/api/look/search/terms":
                route.fulfill(body=json.dumps({"success": True, "data": {
                    "account_id": "tongji_search_account",
                    "terms": [{"id": "39", "label": "20261", "code": "20261"}],
                }}), content_type="application/json")
            elif url.path.startswith("/api/look/search/groups/"):
                catalog_requests.append(url)
                route.fulfill(body=json.dumps(payload), content_type="application/json")
            elif url.path == "/api/look/search/courses/52000/lectures/9001001/replay":
                replay_requests.append(url)
                route.fulfill(body=json.dumps({"success": True, "message": "已获取回放 URL", "data": {
                    "url": "https://media.example.test/lesson.mp4",
                    "course_name": "线性代数B", "lecture_title": "2026-09-15第3-4节",
                }}), content_type="application/json")
            elif url.path == "/api/look/active-account":
                route.fulfill(body=json.dumps({"success": True, "data": {
                    "account": {"id": "tongji_search_account", "username": "22500001"},
                }}), content_type="application/json")
            elif url.path == "/api/look/courses":
                route.fulfill(body=json.dumps({"success": True, "data": {
                    "courses": [], "semesters": [], "semester": "",
                }}), content_type="application/json")
            elif url.path == "/api/look/search/courses":
                search_requests.append(url)
                route.fulfill(body=json.dumps({"success": True, "message": "已搜索同济 Look 教学班", "data": {
                    "account_id": "tongji_search_account",
                    "classes": [{"id": "52000", "name": "线性代数B", "teacher": "张甲",
                                 "class_name": "01008", "term": "20261",
                                 "semester": {"id": "20261", "label": "2026 年秋季学期"}}],
                    "page": 2, "per_page": 10, "total": 12,
                    "upstream_total": 12, "scanned_pages": 1, "truncated": False,
                    "terms": [{"id": "39", "label": "20261", "code": "20261"}],
                }}), content_type="application/json")
            elif url.path.startswith("/api/"):
                route.fulfill(body=json.dumps({"success": True, "data": {}}), content_type="application/json")
            else:
                query = f"?{url.query}" if url.query else ""
                with self.client.get(url.path + query) as response:
                    route.fulfill(status=response.status_code, body=response.data, content_type=response.content_type)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 390, "height": 800})
            context.set_default_timeout(5000)
            context.route("**/*", serve)
            page = context.new_page()
            page.goto("http://lecturemate.test/look/search/groups/g1"
                      "?title=线性代数B&teacher=张甲&term=20261&snapshot=s1&page=2")
            expect(page.get_by_role("link", name="观看回放")).to_have_count(1)
            self.assertEqual(replay_requests, [])

            with page.expect_request(
                lambda request: urlsplit(request.url).path
                == "/api/look/search/courses/52000/lectures/9001001/replay"
                and parse_qs(urlsplit(request.url).query).get("account") == ["tongji_search_account"]
            ) as request_info:
                page.get_by_role("link", name="观看回放").click()
            self.assertEqual(urlsplit(request_info.value.url).path,
                             "/api/look/search/courses/52000/lectures/9001001/replay")
            # The player page returns to the same group, snapshot and search page.
            back = page.get_by_role("link", name="← 返回课程课次").get_attribute("href")
            back_query = parse_qs(urlsplit(back).query)
            self.assertEqual(back_query["snapshot"], ["s1"])
            self.assertEqual(back_query["page"], ["2"])
            self.assertEqual(len(catalog_requests), 1)

            # Following the return link must re-read the same snapshot rather than
            # starting a new search, and a reload must keep working.
            page.get_by_role("link", name="← 返回课程课次").click()
            expect(page.locator("#lookGroupName")).to_have_text("线性代数B")
            self.assertEqual(len(catalog_requests), 2)
            reloaded = parse_qs(catalog_requests[1].query)
            self.assertEqual(reloaded["snapshot"], ["s1"])
            self.assertEqual(reloaded["title"], ["线性代数B"])
            self.assertNotIn("offset", reloaded)
            page.reload()
            expect(page.locator("#lookGroupName")).to_have_text("线性代数B")
            self.assertEqual(len(catalog_requests), 3)
            # Navigating back and reloading reads metadata only, never media.
            self.assertEqual(len(replay_requests), 1)

            # The group's own return link restores the submitted search.
            page.get_by_role("link", name="← 返回课程搜索").click()
            expect(page.locator("#lookSearchResults .look-search-result")).to_have_count(1)
            expect(page.locator("#lookSearchPage")).to_contain_text("第 2 / 2 页")
            self.assertEqual(len(search_requests), 1)
            restored = parse_qs(search_requests[0].query)
            self.assertEqual(restored["title"], ["线性代数B"])
            self.assertEqual(restored["teacher"], ["张甲"])
            self.assertEqual(restored["term"], ["39"])
            self.assertEqual(restored["page"], ["2"])
            self.assertEqual(page.locator("#lookSearchTerm").input_value(), "39")
            # A search result opens the teaching class directly and never links
            # back to the old group page.
            view = page.get_by_role("link", name="查看课次")
            self.assertEqual(view.count(), 1)
            self.assertEqual(view.get_attribute("href"),
                             "/look/courses/52000?account=tongji_search_account")
            self.assertNotIn("请重新搜索", page.locator("#lookSearchResults").inner_text())
            browser.close()

    def test_look_course_page_is_a_separate_lecture_view(self):
        response = self.client.get("/look/courses/course-1")
        markup = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-course-id="course-1"', markup)
        self.assertIn('js/look_course.js', markup)
        self.assertNotIn('id="lookResultPanel"', markup)
        self.assertNotIn('<a class="back-link" href="/look">返回课程列表</a>', markup)
        self.assertIn('<a class="button look-course-back" href="/look">← 返回课程列表</a>', markup)

    def test_look_bootstrap_reads_only_metadata_cache_not_dynamic_snapshots(self):
        from services.look_cache_service import get_look_cache_service
        from services.tongji_account_service import get_tongji_account_service

        cache = get_look_cache_service()
        manager = get_tongji_account_service()
        with patch.object(manager, "get_active_account", return_value={"id": "account-a"}), \
             patch.object(cache, "get_courses_state", return_value={"courses": [{"id": "course-1", "name": "线性代数B", "teacher": "张老师"}]}), \
             patch.object(cache, "get_lectures_state", return_value={"lectures": [{"id": "lecture-a", "title": "第一讲", "has_replay": True}]}), \
             patch("routes.look_routes.course_result_payloads", side_effect=AssertionError("expensive result read")), \
             patch("services.processing_task_runtime.get_processing_task_service", side_effect=AssertionError("expensive task read")):
            markup = self.client.get("/look/courses/course-1").get_data(as_text=True)
        self.assertIn('<h1 id="lookCourseName">线性代数B</h1>', markup)
        self.assertIn('授课教师：张老师', markup)
        self.assertIn('lecture-a', markup)
        self.assertNotIn('"results":', markup)

    def test_look_bootstrap_cache_miss_does_not_need_dynamic_state(self):
        from services.look_cache_service import get_look_cache_service
        from services.tongji_account_service import get_tongji_account_service

        with patch.object(get_tongji_account_service(), "get_active_account", return_value={"id": "account-a"}), \
             patch.object(get_look_cache_service(), "get_courses_state", return_value={"courses": None}), \
             patch.object(get_look_cache_service(), "get_lectures_state", return_value={"lectures": None}):
            markup = self.client.get("/look/courses/course-1").get_data(as_text=True)
        self.assertIn('"lectures": null', markup)

    def test_look_course_cache_hit_and_miss_render_in_desktop_and_mobile_browser(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")
        from services.look_cache_service import get_look_cache_service
        from services.tongji_account_service import get_tongji_account_service

        lecture_items = [{"id": str(index), "title": f"Lecture {index}", "has_replay": True} for index in range(24)]
        lecture_items[0].update(title="2026-10-07第5-6节", date="2026-10-07", period_label="5-6", start_time="13:30:00")
        lecture_items[1].update(title="2026-10-10 13:30:42", date="2026-10-10", period_label="", start_time="13:30:42")
        lecture_items[2].update(title="课堂导论", date="2026-10-12", period_label="", start_time="", has_replay=False)
        cached_lecture_items = lecture_items + [{"id": "withdrawn", "title": "已下架", "is_listed": False}]
        lecture_results = {"0": {
            "note_status": "active", "note_id": "note-0",
            "note_regenerate_available": True, "has_processing_history": True,
        }}
        with patch.object(get_tongji_account_service(), "get_active_account", return_value={"id": "account-a"}), \
             patch.object(get_look_cache_service(), "get_courses_state", return_value={"courses": [{"id": "course-1", "name": "线性代数B", "teacher": "张老师"}]}), \
             patch.object(get_look_cache_service(), "get_lectures_state", side_effect=[{"lectures": cached_lecture_items}, {"lectures": None}]):
            cached_html = self.client.get("/look/courses/course-1").get_data(as_text=True)
            uncached_html = self.client.get("/look/courses/course-1").get_data(as_text=True)

        def serve(route):
            path = urlsplit(route.request.url).path
            if path == "/look/courses/course-1":
                route.fulfill(body=cached_html if "cached=1" in route.request.url else uncached_html, content_type="text/html")
            elif path.startswith("/static/"):
                with self.client.get(path) as response:
                    route.fulfill(body=response.data, content_type=response.content_type)
            else:
                data = {"tasks": []} if path == "/api/tasks" else {"account": {"id": "account-a"}} if path == "/api/look/active-account" \
                    else {"courses": [{"id": "course-1", "name": "线性代数B", "teacher": "张老师"}]} if path == "/api/look/courses" \
                    else {"lectures": lecture_items, "account_id": "account-a"} if path.endswith("/lectures") \
                    else {"results": lecture_results}
                route.fulfill(body=json.dumps({"success": True, "data": data}), content_type="application/json")

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                for width in (1280, 390):
                    page = browser.new_page(viewport={"width": width, "height": 800})
                    page.route("**/*", serve)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    for cache_hit in (True, False):
                        for _ in range(5):
                            page.goto(f"http://look.test/look/courses/course-1?cached={int(cache_hit)}")
                            page.locator("#lookLectures article").last.wait_for()
                            self.assertEqual(page.locator("#lookCourseName").inner_text(), "线性代数B")
                            self.assertEqual(page.locator("#lookLectures article").count(), 24)
                            self.assertEqual(page.locator("#lookLectures article h3").all_inner_texts()[:3], [
                                "2026-10-07 · 13:30", "2026-10-10 · 13:30", "2026-10-12",
                            ])
                    actions = page.locator("#lookLectures article").first.locator(".card-actions")
                    reprocess = actions.get_by_role("button", name="重新处理")
                    reprocess.wait_for()
                    buttons = actions.locator(".button:visible")
                    self.assertEqual(buttons.all_inner_texts(), ["观看回放", "查看笔记", "删除笔记", "重新生成笔记", "重新处理"])
                    unavailable_actions = page.locator("#lookLectures article").nth(2).locator(".card-actions")
                    unavailable_replay = unavailable_actions.get_by_role("button", name="观看回放")
                    self.assertTrue(unavailable_replay.is_visible())
                    self.assertTrue(unavailable_replay.is_disabled())
                    self.assertEqual(unavailable_actions.locator(".button:visible").first.inner_text(), "观看回放")
                    self.assertEqual(len(set(buttons.evaluate_all(
                        "(buttons) => buttons.map(button => button.getBoundingClientRect().top)"
                    ))), 1)
                    self.assertEqual(actions.evaluate("(actions) => actions.scrollWidth > actions.clientWidth"), width == 390)
                    if width == 390:
                        reprocess.focus()
                        self.assertGreater(actions.evaluate("(actions) => actions.scrollLeft"), 0)
                    self.assertEqual(errors, [])
                    page.close()
            finally:
                browser.close()

    def test_task_center_initialization_matches_existing_session_authentication(self):
        for path in ["/", "/look", "/look/courses/course-1"]:
            with self.subTest(path=path, authenticated=True):
                markup = self.client.get(path).get_data(as_text=True)
                self.assertIn('data-task-center data-authenticated="true"', markup)

        anonymous = self.app.test_client()
        for path in ["/", "/look", "/look/courses/course-1"]:
            with self.subTest(path=path, authenticated=False):
                response = anonymous.get(path)
                self.assertEqual(response.status_code, 302)

        with anonymous.session_transaction() as session:
            session["user_id"] = "incomplete-session"
        self.assertEqual(anonymous.get("/look").status_code, 302)

    def test_login_and_register_share_the_navbar_and_task_center_structure(self):
        anonymous = self.app.test_client()
        for path in ["/login", "/register"]:
            with self.subTest(path=path):
                markup = anonymous.get(path).get_data(as_text=True)
                header = self.header_markup(markup)
                self.assertTrue(header)
                self.assertNotIn("data-task-center", header)
                self.assertNotIn("js/task_center.js", markup)

    def test_guest_navbar_contains_only_the_logo(self):
        anonymous = self.app.test_client()
        for path in ["/login", "/register"]:
            header = self.header_markup(anonymous.get(path).get_data(as_text=True))
            self.assertIn("LectureMate", header)
            self.assertNotIn("本地音频上传", header)
            self.assertNotIn("同济 Look", header)
            self.assertNotIn("我的笔记", header)
            self.assertNotIn("登录", header)
            self.assertNotIn("注册", header)

    def test_account_dropdown_restores_historical_action_controls(self):
        header = self.header_markup(self.client.get("/").get_data(as_text=True))
        self.assertNotIn("auth-switch-button", header)
        self.assertIn('class="account-menu-item auth-cleanup-button"', header)
        self.assertIn('data-idle-text="清理未使用音频"', header)
        self.assertIn('data-loading-text="清理中..."', header)
        self.assertIn('class="account-menu-item auth-logout-button"', header)
        self.assertIn("退出登录", header)

    def test_note_detail_path_preserves_the_note_identifier(self):
        response = self.client.get("/notes/note-1")

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-note-id="note-1"', response.get_data(as_text=True))

    def test_note_detail_includes_audio_status_elements(self):
        response = self.client.get("/notes/note-1")

        markup = response.get_data(as_text=True)
        self.assertIn('id="noteAudioSection"', markup)
        self.assertIn('id="noteAudioPlayer"', markup)
        self.assertIn('id="noteAudioMissing"', markup)

    def test_look_note_uses_the_three_fixed_result_sections(self):
        response = self.client.get("/notes/note-1")
        markup = response.get_data(as_text=True)

        self.assertIn('<h2>课堂分析</h2>', markup)
        self.assertIn('<h2>重要通知</h2>', markup)
        self.assertIn('<h2>课堂笔记</h2>', markup)

    def test_note_list_renders_summary_preview_not_full_content(self):
        from pathlib import Path
        script = (Path(__file__).parents[1] / "static" / "js" / "main.js").read_text(encoding="utf-8")
        self.assertIn("const preview = note.preview || \"\";", script)
        self.assertNotIn("const content = note.content || \"\";", script)


if __name__ == "__main__":
    unittest.main()
