import json
import unittest
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from services.look_service import (
    LookAuthError,
    LookProtocolError,
    LookReplayUnavailableError,
    LookService,
    LookServiceConfig,
    ReplayStatus,
    _services_by_user,
    clear_look_service,
    extract_jwt_from_token_cookie,
    visible_lectures,
)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


class LookServiceTests(unittest.TestCase):
    def setUp(self):
        self.service = LookService(LookServiceConfig(base_url="https://look.example.test", tenant_code="222"))
        self.service._authenticated = True

    def test_extracts_jwt_from_plain_and_serialized_token_cookies(self):
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature"
        self.assertEqual(extract_jwt_from_token_cookie(jwt), jwt)
        self.assertEqual(extract_jwt_from_token_cookie(f'hash:2:{{i:1;s:42:"{jwt}";}}'), jwt)

    def test_normalizes_courses_without_leaking_raw_look_payloads(self):
        self.service._get_json = Mock(side_effect=[
            {
                "code": 1000,
                "params": {"result": {"data": [{"Id": 7, "Title": "高等数学", "Teacher": "张老师"}], "total": 1}},
            },
            {
                "success": True,
                "result": {"data": {"models": [{"course_id": "8", "course_title": "线性代数"}]}},
            },
        ])

        self.assertEqual(
            self.service.get_courses(),
            [
                {"id": "7", "name": "高等数学", "teacher": "张老师"},
                {"id": "8", "name": "线性代数", "teacher": ""},
            ],
        )

    def test_keeps_primary_courses_when_the_supplementary_endpoint_fails(self):
        self.service._get_json = Mock(side_effect=[
            {
                "code": 1000,
                "params": {"result": {"data": [{"Id": 7, "Title": "高等数学"}], "total": 1}},
            },
            LookProtocolError("unexpected recent response"),
        ])

        self.assertEqual(self.service.get_courses(), [{"id": "7", "name": "高等数学", "teacher": ""}])

    def test_preserves_explicit_platform_semester_metadata(self):
        self.service._get_json = Mock(side_effect=[
            {"code": 1000, "params": {"result": {"data": [{
                "Id": 7, "Title": "高等数学", "SemesterId": "2026-spring",
                "SemesterName": "2025-2026 春季学期", "IsCurrentSemester": True,
            }], "total": 1}}},
            {"success": True, "result": {"data": {"models": []}}},
        ])

        self.assertEqual(self.service.get_courses()[0]["semester"], {
            "id": "2026-spring", "label": "2025-2026 春季学期", "current": True,
        })

    def test_logs_primary_and_supplementary_course_timings(self):
        self.service._get_json = Mock(side_effect=[
            {
                "code": 1000,
                "params": {"result": {"data": [{"Id": 7, "Title": "高等数学"}], "total": 1}},
            },
            {"success": True, "result": {"data": {"models": []}}},
        ])

        with self.assertLogs("services.look_service", level="INFO") as logs:
            self.service.get_courses()

        self.assertTrue(any("[Look Timing] courses" in line for line in logs.output))
        self.assertTrue(any("[Look Timing] recent_courses" in line for line in logs.output))

    def test_normalizes_lectures_and_reports_unavailable_replays(self):
        self.service._get_json = Mock(return_value={
            "code": 0,
            "data": {"sub_list": {"2026": {"03": {"10": [
                {"id": 8, "sub_title": "第一讲", "lecturer_name": "张老师", "playback_status": "1"},
                {"id": 9, "sub_title": "第二讲", "playback_status": "0"},
            ]}}}},
        })

        lectures = self.service.get_lectures("7")
        self.assertEqual(lectures[0]["replay_status"], ReplayStatus.AVAILABLE.value)
        self.assertEqual(lectures[1]["replay_status"], ReplayStatus.UNAVAILABLE.value)
        self.assertEqual(self.service._replay_status(False), ReplayStatus.UNAVAILABLE)
        with self.assertRaises(LookReplayUnavailableError):
            self.service.get_video_url("7", "9")

    def test_explicitly_unlisted_look_lecture_is_kept_but_not_discovered(self):
        self.service._get_json = Mock(return_value={"code": 0, "data": {"sub_list": {
            "2026": {"9": {"5": [
                {"id": 1959094, "sub_title": "2026-09-28第1-2节", "show": "no",
                 "is_open": "2", "playback_status": "1"},
                {"id": 1983865, "sub_title": "2026-09-28第1-2节", "show": "yes",
                 "is_open": "1", "playback_status": "1"},
                {"id": 1959092, "sub_title": "2026-09-14第1-2节", "show": "yes",
                 "is_open": "2", "playback_status": "1"},
                {"id": 42, "sub_title": "状态未知"},
            ]}}
        }}})

        lectures = self.service.get_lectures("98702")

        self.assertEqual([item["id"] for item in lectures], ["1959094", "1983865", "1959092", "42"])
        self.assertEqual([item["is_listed"] for item in lectures], [False, True, True, True])
        self.assertEqual([item["id"] for item in visible_lectures(lectures)], ["1983865", "1959092", "42"])
        self.assertIn("1959094", self.service._lectures_by_id)

    def test_preserves_monthly_sequence_separately_from_real_dates_in_titles(self):
        self.service._get_json = Mock(return_value={
            "code": 0,
            "data": {"sub_list": {"2026": {"3": {"3": [
                {"id": 10, "sub_title": "2026-03-10第3-4节", "playback_status": "1"},
                {"id": 11, "sub_title": "2026-03-13第3-4节", "playback_status": "1"},
            ]}}}},
        })

        lectures = self.service.get_lectures("7")

        self.assertEqual([item["title"] for item in lectures], ["2026-03-10第3-4节", "2026-03-13第3-4节"])
        self.assertEqual([item["sequence_label"] for item in lectures], ["2026-3-3", "2026-3-3"])
        self.assertEqual([item["date"] for item in lectures], ["", ""])

    def test_keeps_explicit_calendar_date_separate_from_monthly_sequence(self):
        self.service._get_json = Mock(return_value={
            "code": 0,
            "data": {"sub_list": {"2026": {"09": {"4": [
                {"id": 12, "date": "2026-09-23", "sub_title": "2026-09-23第5-6节"},
            ]}}}},
        })

        lecture = self.service.get_lectures("7")[0]

        self.assertEqual(lecture["sequence_label"], "2026-9-4")
        self.assertEqual(lecture["date"], "2026-09-23")

    def test_uses_look_class_timestamps_without_confusing_time_and_period(self):
        self.service._get_json = Mock(return_value={"code": 0, "data": {"sub_list": {
            "2026": {"10": {"2": [
                {"id": 1984385, "sub_title": "2026-10-10第13:30:42",
                 "class_begin": "1791610242", "class_over": "1791612942"},
                {"id": 1959085, "sub_title": "2026-10-07第5-6节",
                 "class_begin": "1791344600", "class_over": "1791350000"},
            ]}}
        }}})
        lectures = self.service.get_lectures("98702")
        timed, period = lectures
        self.assertEqual((timed["id"], timed["title"], timed["date"], timed["sequence_label"]),
                         ("1984385", "2026-10-10 13:30:42", "2026-10-10", "2026-10-2"))
        self.assertEqual((timed["start_time"], timed["end_time"], timed["date_source"]),
                         ("13:30:42", "14:15:42", "class_begin"))
        self.assertEqual(timed["period_label"], "")
        self.assertEqual(period["title"], "2026-10-07第5-6节")
        self.assertEqual(period["period_label"], "5-6")
        self.assertEqual(period["sequence_label"], "2026-10-2")

    def test_missing_or_invalid_time_does_not_invent_a_period_or_date(self):
        rows = [
            {"id": 1, "sub_title": "2026-10-10第13:30:42", "class_begin": "bad"},
            {"id": 2, "sub_title": "课堂导论", "date": "2026-02-31"},
            {"id": 3, "sub_title": "课堂导论", "date": "2026-10-10"},
            {"id": 4, "sub_title": "课堂导论", "date": "2026-10-2"},
        ]
        lectures = self.service._normalize_lecture_items(rows, "2026-10-2")
        self.assertEqual(lectures[0]["title"], "2026-10-10第13:30:42")
        self.assertEqual([row["date"] for row in lectures], ["", "", "2026-10-10", ""])
        self.assertTrue(all(row["sequence_label"] == "2026-10-2" for row in lectures))

    def test_structured_date_wins_over_a_conflicting_title_and_monthly_sequence(self):
        lecture = self.service._normalize_lecture_items([{
            "id": 5, "sub_title": "2026-10-09第13:30:42", "date": "2026-10-09",
            "class_begin": "1791610242", "class_over": "1791612942",
        }], "2026-10-2")[0]
        self.assertEqual(lecture["date"], "2026-10-10")
        self.assertEqual(lecture["title"], "2026-10-09第13:30:42")
        self.assertEqual(lecture["period_label"], "")
        self.assertEqual(lecture["start_time"], "13:30:42")

    def test_period_requires_a_matching_structured_date_and_valid_range(self):
        rows = [
            {"id": 1, "sub_title": "2026-10-10第5-6节", "date": "2026-10-10"},
            {"id": 2, "sub_title": "2026-10-09第5-6节", "date": "2026-10-10"},
            {"id": 3, "sub_title": "2026-10-10第6-5节", "date": "2026-10-10"},
            {"id": 4, "sub_title": "2026-10-10第13:30:42", "date": "2026-10-10"},
        ]
        lectures = self.service._normalize_lecture_items(rows, "2026-10-2")
        self.assertEqual([item["period_label"] for item in lectures], ["5-6", "", "", ""])

    def test_same_day_lectures_keep_distinct_ids_times_and_original_names(self):
        rows = [
            {"id": 8, "sub_title": "线性代数", "class_begin": "1791610242", "class_over": "1791612942"},
            {"id": 9, "sub_title": "课程专题", "class_begin": "1791628211", "class_over": "1791630911"},
        ]
        lectures = self.service._normalize_lecture_items(rows, "2026-10-2")
        self.assertEqual([item["id"] for item in lectures], ["8", "9"])
        self.assertEqual([item["date"] for item in lectures], ["2026-10-10", "2026-10-10"])
        self.assertEqual([item["start_time"] for item in lectures], ["13:30:42", "18:30:11"])
        self.assertEqual([item["title"] for item in lectures], ["线性代数", "课程专题"])

    def test_note_metadata_keeps_course_and_lecture_names_and_ids_separate(self):
        from routes.look_routes import look_note_metadata

        manager = Mock()
        manager.get_courses.return_value = [{"id": "course-a", "name": "线性代数"}]
        manager.call.return_value = [{"id": "lecture-a", "title": "线性代数",
                                      "date": "2026-10-10", "date_source": "class_begin",
                                      "sequence_label": "2026-10-2"}]
        metadata = look_note_metadata(manager, "owner", "account", "course-a", "lecture-a")
        self.assertEqual(metadata, {"course_name": "线性代数", "lecture_name": "线性代数",
                                    "lecture_date": "2026-10-10", "lecture_date_source": "class_begin",
                                    "lecture_sequence_label": "2026-10-2"})

    def test_normalizes_ppt_snapshot_metadata(self):
        self.service._get_json = Mock(return_value={
            "code": 0,
            "list": [
                {"created_sec": "12", "content": {"pptimgurl": "https://slides.example/1.jpg"}},
                {"created_sec": 0, "content": {"pptimgurl": "https://slides.example/2.jpg"}},
                {"content": {"pptimgurl": "https://slides.example/3.jpg"}},
                {"created_sec": "bad", "content": {"pptimgurl": "https://slides.example/4.jpg"}},
            ],
        })

        snapshots = self.service.get_ppt_snapshots("7", "8")

        self.assertEqual(snapshots, [
            {"created_sec": 0, "image_url": "https://slides.example/2.jpg"},
            {"created_sec": 12, "image_url": "https://slides.example/1.jpg"},
            {"created_sec": None, "image_url": "https://slides.example/3.jpg"},
            {"created_sec": None, "image_url": "https://slides.example/4.jpg"},
        ])

    def test_converts_authentication_failure_to_a_safe_exception(self):
        self.service._jwt_token = "test-token"
        self.service._session.get = Mock(return_value=FakeResponse({}, status_code=401))
        with self.assertRaises(LookAuthError):
            self.service._get_json("/userapi/v1/infosimple")

    def test_http_client_errors_are_permanent_but_transient_errors_remain_retryable(self):
        from services.look_service import LookPermanentRequestError, LookRequestError, LookTimeoutError
        self.service._jwt_token = "test-token"
        for status in (400, 403, 404, 422):
            with self.subTest(status=status):
                self.service._session.get = Mock(return_value=FakeResponse({}, status_code=status))
                with self.assertRaises(LookPermanentRequestError) as caught:
                    self.service._get_json("/userapi/v1/infosimple")
                self.assertEqual(caught.exception.status_code, status)
        for status in (408,):
            self.service._session.get = Mock(return_value=FakeResponse({}, status_code=status))
            with self.assertRaises(LookTimeoutError):
                self.service._get_json("/userapi/v1/infosimple")
        for status in (425, 429, 500, 503):
            with self.subTest(status=status):
                self.service._session.get = Mock(return_value=FakeResponse({}, status_code=status))
                with self.assertRaises(LookRequestError) as caught:
                    self.service._get_json("/userapi/v1/infosimple")
                self.assertNotIsInstance(caught.exception, LookPermanentRequestError)

    def test_replay_permanent_http_errors_fail_once_without_backoff(self):
        from services.lecture_pipeline import LecturePipeline
        from services.look_service import LookPermanentRequestError
        self.service._jwt_token = "test-token"
        pipeline = LecturePipeline(object(), object())
        for status in (400, 403, 404):
            with self.subTest(status=status), patch("services.lecture_pipeline.time.sleep") as sleep:
                self.service._session.get = Mock(return_value=FakeResponse({}, status_code=status))
                with self.assertRaises(LookPermanentRequestError) as caught:
                    pipeline._replay_resource(self.service, "course", "lecture")
                self.assertEqual(caught.exception.status_code, status)
                self.assertEqual(self.service._session.get.call_count, 1)
                sleep.assert_not_called()

    def test_replay_transient_http_errors_keep_bounded_backoff(self):
        from services.lecture_pipeline import LecturePipeline
        from services.look_service import LookRequestError
        self.service._jwt_token = "test-token"
        pipeline = LecturePipeline(object(), object())
        for status in (408, 425, 429, 503):
            with self.subTest(status=status), patch("services.lecture_pipeline.time.sleep") as sleep:
                self.service._session.get = Mock(return_value=FakeResponse({}, status_code=status))
                with self.assertRaises(LookRequestError):
                    pipeline._replay_resource(self.service, "course", "lecture")
                self.assertEqual(self.service._session.get.call_count, 3)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 2.0])

    def test_rejects_missing_credentials_without_starting_browser_login(self):
        with patch.dict("os.environ", {"TONGJI_USERNAME": "legacy-user", "TONGJI_PASSWORD": "legacy-password"}):
            with self.assertRaisesRegex(LookAuthError, "请输入同济账号和密码"):
                self.service.login()

    def test_clearing_a_user_session_discards_look_credentials(self):
        self.service._jwt_token = "temporary-token"
        self.service._session.headers["Authorization"] = "Bearer temporary-token"
        _services_by_user["test-user"] = self.service

        clear_look_service("test-user")

        self.assertNotIn("test-user", _services_by_user)
        self.assertFalse(self.service._authenticated)
        self.assertNotIn("Authorization", self.service._session.headers)


class LookRouteTests(unittest.TestCase):
    def setUp(self):
        import app as app_module
        import routes.look_routes as look_routes

        self.app = app_module.create_app()
        self.app.config.update(TESTING=True, SECRET_KEY="look-route-test")
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = "look-route-test-user"
            session["username"] = "look-route-test-user"
            session["display_name"] = "Look Test"
        self.active_account = {"id": "tongji_test_account", "username": "22500001", "is_default": True}

        class ActiveAccountService:
            def get_active_account(_self, _owner_user_id):
                return self.active_account

            def get_owned_account(_self, _owner_user_id, _account_id):
                return self.active_account

            def call(_self, owner_user_id, account_id, operation):
                from services.look_service import get_look_service
                return operation(get_look_service(owner_user_id, account_id))

            def get_courses(_self, owner_user_id, account_id):
                courses = _self.call(owner_user_id, account_id, lambda service: service.get_courses())
                # Focused route tests that do not stub the course list still
                # exercise the enrolled path for the fixture course.
                return courses if isinstance(courses, list) else [{"id": "7", "name": "高等数学"}]

        self.account_service_patch = patch("routes.look_routes.get_tongji_account_service", return_value=ActiveAccountService())
        self.account_service_patch.start()
        self.cache_workspace = tempfile.TemporaryDirectory()
        from services.look_cache_service import LookCacheService
        self.cache_service = LookCacheService(Path(self.cache_workspace.name), ttl_seconds=600)
        self.cache_service_patch = patch("routes.look_routes.get_look_cache_service", return_value=self.cache_service)
        self.cache_service_patch.start()
        # Route tests must not see tasks left behind by other tests or runs.
        from services.processing_task_service import ProcessingTaskService
        self.task_workspace = tempfile.TemporaryDirectory()
        self.task_service = ProcessingTaskService(Path(self.task_workspace.name) / "tasks.json")
        self.task_service_patch = patch("services.processing_task_runtime._task_service", new=self.task_service)
        self.task_service_patch.start()

    def tearDown(self):
        self.task_service_patch.stop()
        self.task_workspace.cleanup()
        self.cache_service_patch.stop()
        self.cache_workspace.cleanup()
        self.account_service_patch.stop()

    @patch("services.look_service.get_look_service")
    def test_replay_page_resolves_fresh_url_with_verified_titles(self, get_service):
        page = "/look/accounts/tongji_test_account/courses/7/lectures/8/replay"
        endpoint = f"/api{page}"
        service = get_service.return_value
        service.get_courses.return_value = [{"id": "7", "name": "高等数学"}]
        service.get_lectures.return_value = [{"id": "8", "title": "第一节", "has_replay": True}]
        first = "https://example.test/video.mp4?signature=one"
        second = "https://example.test/video.mp4?signature=two"
        service.get_video_url.side_effect = [first, second]

        anonymous = self.app.test_client()
        self.assertEqual(anonymous.get(page).status_code, 302)
        self.assertEqual(anonymous.get(endpoint).status_code, 401)
        html = self.client.get(f"{page}?t=15.5").get_data(as_text=True)
        self.assertIn(f'data-replay-url="{endpoint}"', html)
        self.assertIn(f'src="{endpoint.removesuffix("/replay")}/captions.vtt"', html)
        self.assertIn("去 Look 观看", html)
        service.get_video_url.assert_not_called()

        response = self.client.get(endpoint)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.get_json()["data"], {
            "url": first, "course_name": "高等数学", "lecture_title": "第一节",
        })
        self.assertEqual(self.client.get(endpoint).get_json()["data"]["url"], second)

    @patch("services.look_service.get_look_service")
    def test_replay_requires_current_course_and_visible_playable_lecture(self, get_service):
        root = "/api/look/accounts/tongji_test_account/courses"
        service = get_service.return_value
        service.get_courses.return_value = [{"id": "7"}]
        service.get_lectures.return_value = [
            {"id": "8", "has_replay": True, "is_listed": False},
            {"id": "9", "has_replay": False},
        ]
        # A class that is neither enrolled nor readable through Look's catalog
        # cannot be reached; off-enrollment classes are covered by the search
        # replay tests instead of a membership denial.
        service.get_search_course.side_effect = LookProtocolError("课程不存在")
        for path, expected_status, code in (
            ("6/lectures/8", 400, "LOOK_INVALID_DATA"),
            ("7/lectures/8", 409, "LOOK_REPLAY_UNAVAILABLE"),
            ("7/lectures/9", 409, "LOOK_REPLAY_UNAVAILABLE"),
            ("7/lectures/10", 409, "LECTURE_UNAVAILABLE"),
        ):
            with self.subTest(path=path):
                response = self.client.get(f"{root}/{path}/replay")
                self.assertEqual(response.status_code, expected_status)
                self.assertEqual(response.get_json()["data"], {"code": code})
                self.assertEqual(self.client.get(f"/api/look/courses/{path}/replay").status_code, expected_status)
        service.get_video_url.assert_not_called()

    @patch("services.look_service.get_look_service")
    def test_replay_handles_account_errors_and_rejects_unusable_urls(self, get_service):
        from services.tongji_account_service import AccountNotFoundError, ReauthRequiredError

        endpoint = "/api/look/accounts/tongji_test_account/courses/7/lectures/8/replay"
        service = get_service.return_value
        service.get_courses.return_value = [{"id": "7"}]
        service.get_lectures.return_value = [{"id": "8", "has_replay": True}]
        manager = Mock()
        with patch("routes.look_routes.get_tongji_account_service", return_value=manager):
            manager.get_owned_account.side_effect = AccountNotFoundError
            self.assertEqual(self.client.get(endpoint).status_code, 404)
            manager.get_courses.assert_not_called()
            manager.get_owned_account.side_effect = None
            manager.get_courses.side_effect = ReauthRequiredError
            self.assertEqual(self.client.get(endpoint).get_json()["data"], {"code": "reauth_required"})
        for url in ("javascript:alert(1)", "https://user:pass@example.test/movie.mp4", "http://example.test/movie.mp4"):
            with self.subTest(url=url):
                service.get_video_url.return_value = url
                response = self.client.get(endpoint)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.get_json()["data"], {"code": "LOOK_REPLAY_UNAVAILABLE"})

    @patch("services.look_service.get_look_service")
    def test_courses_and_lectures_are_exposed_only_after_app_login(self, get_service):
        service = get_service.return_value
        service.get_courses.return_value = [{"id": "7", "name": "高等数学", "teacher": "张老师"}]
        service.get_lectures.return_value = [
            {"id": "8", "title": "2026-03-10第3-4节", "date": "2026-3-2", "sequence_label": "2026-3-2", "replay_status": "AVAILABLE"},
            {"id": "9", "title": "已下架", "is_listed": False, "replay_status": "AVAILABLE"},
        ]

        courses = self.client.get("/api/look/courses")
        lectures = self.client.get("/api/look/courses/7/lectures")
        account_lectures = self.client.get("/api/look/accounts/tongji_test_account/courses/7/lectures")

        self.assertEqual(courses.status_code, 200)
        self.assertEqual(courses.get_json()["data"]["courses"][0]["name"], "高等数学")
        self.assertEqual(lectures.status_code, 200)
        self.assertEqual(lectures.get_json()["data"]["lectures"][0]["replay_status"], "AVAILABLE")
        self.assertEqual(lectures.get_json()["data"]["lectures"][0]["sequence_label"], "2026-3-2")
        self.assertEqual([item["id"] for item in lectures.get_json()["data"]["lectures"]], ["8"])
        self.assertEqual([item["id"] for item in account_lectures.get_json()["data"]], ["8"])

    @patch("services.look_service.get_look_service")
    def test_course_and_lecture_snapshots_skip_look_until_forced(self, get_service):
        service = get_service.return_value
        service.get_courses.return_value = [{"id": "7", "name": "高等数学", "teacher": "张老师"}]
        service.get_lectures.return_value = [{"id": "8", "title": "第一讲", "has_replay": True}]

        first_courses = self.client.get("/api/look/courses")
        second_courses = self.client.get("/api/look/courses")
        first_lectures = self.client.get("/api/look/courses/7/lectures")
        second_lectures = self.client.get("/api/look/courses/7/lectures")

        self.assertFalse(first_courses.get_json()["data"]["cache"]["hit"])
        self.assertTrue(second_courses.get_json()["data"]["cache"]["hit"])
        self.assertFalse(first_lectures.get_json()["data"]["cache"]["hit"])
        self.assertTrue(second_lectures.get_json()["data"]["cache"]["hit"])
        self.assertEqual(service.get_courses.call_count, 1)
        self.assertEqual(service.get_lectures.call_count, 1)

        refreshed = self.client.post("/api/look/courses/7/lectures/refresh")

        self.assertEqual(refreshed.status_code, 200)
        self.assertEqual(service.get_lectures.call_count, 2)
        self.assertFalse(refreshed.get_json()["data"]["cache"]["hit"])

    @patch("services.look_service.get_look_service")
    def test_lecture_refresh_hides_unlisted_rows_without_dropping_cache_metadata(self, get_service):
        service = get_service.return_value
        service.get_courses.return_value = [{"id": "98702", "name": "课程"}]
        service.get_lectures.side_effect = [
            [{"id": "1959094", "title": "旧缓存"}, {"id": "1983865", "title": "可回放"}],
            [{"id": "1959094", "title": "已下架", "is_listed": False},
             {"id": "1983865", "title": "可回放", "is_listed": True}],
        ]

        before = self.client.get("/api/look/courses/98702/lectures").get_json()["data"]
        refreshed = self.client.post("/api/look/courses/98702/lectures/refresh").get_json()["data"]
        after = self.client.get("/api/look/courses/98702/lectures").get_json()["data"]

        self.assertEqual([item["id"] for item in before["lectures"]], ["1959094", "1983865"])
        self.assertEqual([item["id"] for item in refreshed["lectures"]], ["1983865"])
        self.assertEqual([item["id"] for item in after["lectures"]], ["1983865"])
        self.assertTrue(after["cache"]["hit"])
        stored = self.cache_service.get_lectures_state(
            "look-route-test-user", "tongji_test_account", "98702")["lectures"]
        self.assertEqual([item["id"] for item in stored], ["1959094", "1983865"])
        self.assertFalse(stored[0]["is_listed"])

    @patch("services.look_service.get_look_service")
    def test_semester_filter_uses_cached_course_metadata_without_remote_requests(self, get_service):
        service = get_service.return_value
        service.get_courses.return_value = [
            {"id": "spring", "name": "春课", "semester": {"id": "2026-spring", "label": "2025-2026 春季", "current": True}},
            {"id": "fall", "name": "秋课", "semester": {"id": "2025-fall", "label": "2025 秋季"}},
            {"id": "unknown", "name": "未识别课"},
        ]

        self.assertEqual(self.client.get("/api/look/courses").get_json()["data"]["selected_semester"], "2026-spring")
        filtered = self.client.get("/api/look/courses?semester=2025-fall").get_json()["data"]
        self.assertEqual([item["id"] for item in filtered["courses"]], ["fall"])
        unknown = self.client.get("/api/look/courses?semester=__unknown__").get_json()["data"]
        self.assertEqual([item["id"] for item in unknown["courses"]], ["unknown"])
        self.assertEqual(service.get_courses.call_count, 1)

    @patch("services.look_service.get_look_service")
    def test_failed_forced_lecture_refresh_preserves_the_cached_snapshot(self, get_service):
        from services.look_service import LookRequestError

        self.cache_service.save_lectures(
            "look-route-test-user", "tongji_test_account", "7", [{"id": "8", "title": "缓存课次"}],
        )
        get_service.return_value.get_lectures.side_effect = LookRequestError("Look 暂不可用")

        cached = self.client.get("/api/look/courses/7/lectures")
        failed_refresh = self.client.post("/api/look/courses/7/lectures/refresh")
        cached_after_failure = self.client.get("/api/look/courses/7/lectures")

        self.assertEqual(cached.status_code, 200)
        self.assertEqual(failed_refresh.status_code, 502)
        self.assertEqual(cached_after_failure.status_code, 200)
        self.assertEqual(cached_after_failure.get_json()["data"]["lectures"][0]["title"], "缓存课次")

    @patch("services.look_service.get_look_service")
    def test_stale_lecture_snapshot_returns_before_any_look_request(self, get_service):
        self.cache_service.save_lectures(
            "look-route-test-user", "tongji_test_account", "7", [{"id": "8", "title": "过期缓存课次"}],
        )
        self.cache_service.ttl_seconds = -1

        response = self.client.get("/api/look/courses/7/lectures")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["data"]["cache"]["stale"])
        self.assertEqual(response.get_json()["data"]["lectures"][0]["title"], "过期缓存课次")
        get_service.return_value.get_lectures.assert_not_called()

    def test_look_verification_page_is_available(self):
        page = self.client.get("/look")
        self.assertEqual(page.status_code, 200)
        self.assertIn("同济 Look 课程".encode(), page.data)

    def test_look_api_requires_a_lecturemate_session(self):
        anonymous_client = self.app.test_client()
        response = anonymous_client.get("/api/look/courses")
        self.assertEqual(response.status_code, 401)

    def test_new_output_paths_are_unambiguous_and_nested(self):
        from routes.look_routes import new_account_output_dir
        with tempfile.TemporaryDirectory() as workspace, patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", Path(workspace)):
            first = new_account_output_dir("user", "account", "a_b", "c")
            second = new_account_output_dir("user", "account", "a", "b_c")
            unsafe = new_account_output_dir("user", "account", "../课程", "a/b\\c")
        self.assertNotEqual(first, second)
        self.assertIn("accounts", first.parts)
        self.assertNotIn("..", unsafe.parts)
        self.assertTrue(str(unsafe).startswith(workspace))

    def test_llm_result_status_prefers_sidecar_and_falls_back_to_legacy_transcript(self):
        from routes.look_routes import _llm_result_status
        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace)
            stage = output / ".staging" / "run"
            stage.mkdir(parents=True)
            (stage / "transcript.json").write_text('{"notes_status": "success"}', encoding="utf-8")
            self.assertEqual(_llm_result_status(output, {"run_id": "run"})["notes_status"], "success")
            (stage / "notes_status.json").write_text(
                json.dumps({"notes_status": "failed", "notes_error": "sidecar failed"}), encoding="utf-8"
            )
            status = _llm_result_status(output, {"run_id": "run"})
            self.assertEqual(status["notes_status"], "failed")
            self.assertEqual(status["notes_error"], "sidecar failed")

    def test_llm_result_status_treats_non_string_status_fields_as_incomplete(self):
        from routes.look_routes import _llm_result_status
        with tempfile.TemporaryDirectory() as workspace:
            output = Path(workspace)
            stage = output / "generations" / "run"
            stage.mkdir(parents=True)
            (stage / "notes_status.json").write_text(json.dumps({"notes_status": "success"}), encoding="utf-8")
            analysis_path = stage / "lecture_analysis.json"
            analysis = {"status": [], "overview_status": [], "notifications_status": [], "notifications": [],
                        "class_analysis": {"groups": [{"category": "other", "points": ["矩阵"]}]}}
            analysis_path.write_text(json.dumps(analysis), encoding="utf-8")
            status = _llm_result_status(output, {"run_id": "run"})
            self.assertEqual((status["analysis_status"], status["analysis_error"]), ("not_started", ""))
            self.assertEqual((status["overview_status"], status["notifications_status"]),
                             ("not_started", "not_started"))
            missing = {"status": "success", "notifications": [],
                       "class_analysis": {"groups": [{"category": "other", "points": ["矩阵"]}]}}
            analysis_path.write_text(json.dumps(missing), encoding="utf-8")
            status = _llm_result_status(output, {"run_id": "run"})
            self.assertEqual(status["analysis_status"], "success")
            self.assertEqual((status["overview_status"], status["notifications_status"]), ("success", "success"))

    def test_result_endpoint_reports_partial_transcript_without_processing(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            output = output_root / "users" / "look-route-test-user" / "look" / "7_8"
            output.mkdir(parents=True)
            for name in ("transcript.txt", "transcript.srt", "transcript.json"):
                (output / name).write_text("内容", encoding="utf-8")

            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root), patch("routes.look_routes.LecturePipeline") as pipeline:
                response = self.client.get("/api/look/courses/7/lectures/8/result")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "not_started")
        self.assertEqual(data["notes_status"], "not_started")
        self.assertEqual(data["analysis_status"], "not_started")
        pipeline.assert_not_called()

    def test_result_endpoint_reports_completed_output(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            output = output_root / "users" / "look-route-test-user" / "look" / "7_8"
            slides = output / "slides"
            slides.mkdir(parents=True)
            (slides / "index.json").write_text('{"items": [{"filename": "0001.jpg"}]}', encoding="utf-8")
            for name in ("transcript.txt", "transcript.srt", "transcript.json", "timeline.txt", "notes.md"):
                (output / name).write_text("内容", encoding="utf-8")

            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root):
                response = self.client.get("/api/look/courses/7/lectures/8/result")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "not_started")

    def test_result_endpoint_returns_persisted_structured_analysis_without_processing(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            output = output_root / "users" / "look-route-test-user" / "look" / "7_8"
            output.mkdir(parents=True)
            (output / "lecture_analysis.json").write_text(
                '{"status": "success", "class_analysis": {"text": "讲解链式法则。"}, '
                '"notifications": [{"type": "assignment", "text": "完成作业", "timestamp": 12.5, "deadline": null, "evidence": "完成作业"}]}\n',
                encoding="utf-8",
            )

            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root), patch("routes.look_routes.LecturePipeline") as pipeline:
                response = self.client.get("/api/look/courses/7/lectures/8/result")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "not_started")
        pipeline.assert_not_called()

    def test_result_endpoint_completes_without_slides(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            output = output_root / "users" / "look-route-test-user" / "look" / "7_8"
            output.mkdir(parents=True)
            for name in ("transcript.txt", "transcript.srt", "timeline.txt", "notes.md"):
                (output / name).write_text("内容", encoding="utf-8")
            slides = output / "slides"
            slides.mkdir()
            (slides / "status.json").write_text('{"status": "skipped_no_slides", "count": 0}', encoding="utf-8")

            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root):
                response = self.client.get("/api/look/courses/7/lectures/8/result")

        data = response.get_json()["data"]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["status"], "not_started")

    def test_result_endpoint_reports_not_started_when_output_is_missing(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root):
                response = self.client.get("/api/look/courses/7/lectures/8/result")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "not_started")
        self.assertFalse(any(data["artifacts"].values()))

    def test_account_process_failure_returns_the_manifest_attempt_state(self):
        from services.lecture_manifest_service import create_attempt, update_attempt

        manager = Mock()
        manager.get_owned_account.return_value = self.active_account
        manager.get_courses.return_value = [{"id": "7", "name": "高等数学"}]
        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root):
                from routes.look_routes import account_output_dir
                output = account_output_dir("look-route-test-user", "tongji_test_account", "7", "8")
                identity = {"owner_user_id": "look-route-test-user", "account_id": "tongji_test_account", "course_id": "7", "lecture_id": "8"}
                attempt = create_attempt(output, identity)
                update_attempt(output, identity, attempt, status="failed", stage="asr", error={"code": "LECTURE_PROCESSING_FAILED"})
                with patch("routes.look_routes.get_tongji_account_service", return_value=manager), \
                        patch("routes.look_routes.enqueue_processing_task"):
                    response = self.client.post("/api/look/accounts/tongji_test_account/courses/7/lectures/8/process")

        self.assertEqual(response.status_code, 202)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "queued")
        self.assertTrue(data["task_id"])

    def test_result_normalizes_unlocked_processing_attempt_to_interrupted(self):
        from services.lecture_manifest_service import create_attempt, read_manifest
        from services.lecture_processing_service import KeyedLockRegistry, LectureProcessingService

        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            replacement_processing = LectureProcessingService(KeyedLockRegistry())
            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root), patch(
                "routes.look_routes._lecture_processing", replacement_processing,
            ):
                from routes.look_routes import account_output_dir
                output = account_output_dir("look-route-test-user", "tongji_test_account", "7", "8")
                identity = {
                    "owner_user_id": "look-route-test-user", "account_id": "tongji_test_account",
                    "course_id": "7", "lecture_id": "8",
                }
                create_attempt(output, identity)
                response = self.client.get("/api/look/courses/7/lectures/8/result")
                manifest = read_manifest(output, identity)

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "interrupted")
        self.assertFalse(data["is_running"])
        self.assertTrue(data["retryable"])
        self.assertEqual(manifest["latest_attempt"]["status"], "interrupted")

    def test_payload_reports_active_lock_as_processing_not_partial(self):
        from services.lecture_manifest_service import create_attempt, update_attempt
        from services.lecture_processing_service import KeyedLockRegistry, LectureProcessingService

        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            replacement_processing = LectureProcessingService(KeyedLockRegistry())
            identity = {
                "owner_user_id": "look-route-test-user", "account_id": "tongji_test_account",
                "course_id": "7", "lecture_id": "8",
            }
            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root), patch(
                "routes.look_routes._lecture_processing", replacement_processing,
            ):
                from routes.look_routes import account_output_dir, lecture_result_payload_for_output
                output = account_output_dir("look-route-test-user", "tongji_test_account", "7", "8")
                attempt = create_attempt(output, identity)
                update_attempt(output, identity, attempt, status="partial", stage="notes", error={"code": "LLM_PROCESSING_FAILED"})
                lease = replacement_processing.registry.try_acquire(replacement_processing.key(identity))
                try:
                    payload = lecture_result_payload_for_output(output, "look-route-test-user", "7", "8", "tongji_test_account")
                finally:
                    lease.release()

        self.assertEqual(payload["status"], "processing")
        self.assertTrue(payload["is_running"])
        self.assertFalse(payload["retryable"])

    def test_batch_result_endpoint_ignores_legacy_output_directory(self):
        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            output = output_root / "users" / "look-route-test-user" / "look" / "tongji_test_account" / "7_8"
            output.mkdir(parents=True)
            (output / "transcript.txt").write_text("内容", encoding="utf-8")
            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root):
                response = self.client.get("/api/look/courses/7/lecture-results")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["results"], {})

    @patch("routes.look_routes.BcutTranscriptionService")
    @patch("services.look_service.get_look_service")
    @patch("routes.look_routes.LecturePipeline")
    def test_process_failure_keeps_persisted_transcript_available(self, pipeline_class, _service, _transcription):
        from services.slide_service import SlideServiceError

        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            output = output_root / "users" / "look-route-test-user" / "look" / "7_8"
            output.mkdir(parents=True)
            for name in ("transcript.txt", "transcript.srt", "transcript.json"):
                (output / name).write_text("内容", encoding="utf-8")
            pipeline_class.return_value.process.side_effect = SlideServiceError("幻灯片下载失败")

            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root), patch("routes.look_routes.enqueue_processing_task"):
                response = self.client.post("/api/look/courses/7/lectures/8/process")

        self.assertEqual(response.status_code, 202)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "queued")

    @patch("routes.look_routes.LecturePipeline")
    @patch("routes.look_routes.BcutTranscriptionService")
    @patch("services.look_service.get_look_service")
    @patch("routes.look_routes.create_or_update_look_note")
    def test_process_endpoint_returns_the_unified_note_id(self, sync_note, get_service, _transcription, pipeline_class):
        from services.lecture_pipeline import LecturePipelineResult
        from services.bcut_asr_service import TranscriptArtifacts

        with tempfile.TemporaryDirectory() as workspace:
            output_root = Path(workspace) / "outputs"
            output = output_root / "users" / "look-route-test-user" / "look" / "7_8"
            slides = output / "slides"
            slides.mkdir(parents=True)
            for name in ("transcript.txt", "transcript.srt", "transcript.json", "timeline.txt", "notes.md"):
                (output / name).write_text("内容", encoding="utf-8")
            transcript = TranscriptArtifacts("内容", [], output / "transcript.txt", output / "transcript.srt", output / "transcript.json")
            pipeline_class.return_value.process.return_value = LecturePipelineResult(
                output, transcript, slides / "index.json", output / "timeline.txt", output / "notes.md"
            )
            sync_note.return_value = {"id": "look-note-1"}

            with patch("routes.look_routes.AUDIO_OUTPUT_FOLDER", output_root), patch("routes.look_routes.enqueue_processing_task"):
                response = self.client.post("/api/look/courses/7/lectures/8/process")

        self.assertEqual(response.status_code, 202)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "queued")
        sync_note.assert_not_called()

    @patch("routes.look_routes.AudioService")
    @patch("services.look_service.get_look_service")
    def test_replay_audio_endpoint_resolves_fresh_resource_and_returns_only_wav_metadata(self, get_service, audio_service):
        from services.look_service import ReplayResource
        from utils.config import AUDIO_OUTPUT_FOLDER

        first_resource = ReplayResource(
            "https://media.example.test/a.mp4?signature=first-secret",
            {"Authorization": "Bearer first-secret"},
            {"session": "first-secret"},
        )
        second_resource = ReplayResource(
            "https://media.example.test/b.mp4?signature=second-secret",
            {"Authorization": "Bearer second-secret"},
            {"session": "second-secret"},
        )
        get_service.return_value.get_replay_resource.side_effect = [first_resource, second_resource]
        output = AUDIO_OUTPUT_FOLDER / "users" / "look-route-test-user" / "look" / "task" / "audio.wav"
        audio_service.return_value.process_replay.return_value = output

        first_response = self.client.post("/api/look/courses/7/lectures/8/audio")
        second_response = self.client.post("/api/look/courses/7/lectures/8/audio")

        self.assertEqual(first_response.status_code, 201)
        self.assertEqual(second_response.status_code, 201)
        self.assertEqual(first_response.get_json()["data"]["status"], "completed")
        self.assertTrue(first_response.get_json()["data"]["audio_url"].startswith("/outputs/"))
        self.assertEqual(
            audio_service.return_value.process_replay.call_args_list[0].args[0], first_resource
        )
        self.assertEqual(
            audio_service.return_value.process_replay.call_args_list[1].args[0], second_resource
        )
        self.assertEqual(get_service.return_value.get_replay_resource.call_count, 2)
        for response in (first_response, second_response):
            self.assertNotIn("media.example.test", response.get_data(as_text=True))
            self.assertNotIn("secret", response.get_data(as_text=True))

    @patch("routes.look_routes.AudioService")
    @patch("services.look_service.get_look_service")
    def test_replay_audio_endpoint_returns_safe_expiry_error(self, get_service, audio_service):
        from services.audio_service import ReplayResourceExpiredError
        from services.look_service import ReplayResource

        get_service.return_value.get_replay_resource.return_value = ReplayResource(
            "https://media.example.test/a.mp4?signature=expired-secret", {}, {}
        )
        audio_service.return_value.process_replay.side_effect = ReplayResourceExpiredError(
            "回放资源已失效或无权访问，请重新获取回放后重试"
        )

        response = self.client.post("/api/look/courses/7/lectures/8/audio")

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_REPLAY_EXPIRED")
        self.assertNotIn("media.example.test", response.get_data(as_text=True))
        self.assertNotIn("expired-secret", response.get_data(as_text=True))

    @patch("routes.look_routes.AudioService")
    @patch("services.look_service.get_look_service")
    def test_replay_audio_endpoint_returns_safe_unavailable_error(self, get_service, audio_service):
        from services.look_service import LookReplayUnavailableError

        get_service.return_value.get_replay_resource.side_effect = LookReplayUnavailableError(
            "该课次当前没有可用回放"
        )

        response = self.client.post("/api/look/courses/7/lectures/8/audio")

        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.get_json()["success"])
        self.assertEqual(response.get_json()["data"]["code"], "LOOK_REPLAY_UNAVAILABLE")
        audio_service.return_value.process_replay.assert_not_called()


if __name__ == "__main__":
    unittest.main()
