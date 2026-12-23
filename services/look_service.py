"""Isolated Tongji Look authentication and course-discovery service.

The IAM selectors and Look endpoint shapes are adapted from
https://github.com/WALKERKILLER/Look-Tongji-Notes/tree/main/scripts/tongji_backend
without importing its CLI, transcription, PPT, or workspace code.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import base64
import hashlib
import json
import logging
import re
import time
from threading import RLock
from urllib.parse import unquote, urlparse
import uuid

import requests
from urllib3.exceptions import NewConnectionError, TimeoutError as Urllib3TimeoutError

from services.slide_service import valid_slide_time
from utils.config import config_value


logger = logging.getLogger(__name__)
LOOK_TIMEZONE = timezone(timedelta(hours=8))


def log_timing(stage, started_at):
    logger.info("[Look Timing] %-24s %.3fs", stage, time.perf_counter() - started_at)


class LookError(RuntimeError):
    """Base exception for safe, user-facing Look integration failures."""


class LookAuthError(LookError):
    pass


class LookBrowserUnavailableError(LookAuthError):
    pass


class LookRequestError(LookError):
    pass


class LookPermanentRequestError(LookRequestError):
    """A Look read failed with a non-retryable client response."""

    def __init__(self, message="", *, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class LookTimeoutError(LookRequestError):
    """A Look read ran out of time, so its caller may still keep earlier pages."""


def _raised_by_timeout(error):
    """Report whether ``error`` came from a read timeout anywhere in its chain.

    Requests reads the response body eagerly and wraps a stalled read as a
    ``ConnectionError``, so the chain is inspected instead of treating every
    connection error as a timeout. A refused connection or a failed name lookup
    is not a timeout even though urllib3 derives ``NewConnectionError`` from its
    own ``TimeoutError`` base, which is why those nodes are skipped first.
    """
    seen = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if not isinstance(current, NewConnectionError) and isinstance(
                current, (requests.Timeout, Urllib3TimeoutError)):
            return True
        current = current.__cause__ or current.__context__ or next(
            (item for item in getattr(current, "args", ()) if isinstance(item, BaseException)), None)
    return False


class LookProtocolError(LookError):
    pass


class LookReplayUnavailableError(LookError):
    pass


SEARCH_PAGE_SIZE = 16
SEARCH_MAX_LENGTH = 60
# Look serves HLS playlists under several MIME names. The media probe reads the
# response type so a playlist without an .m3u8 suffix is still recognised.
HLS_CONTENT_TYPES = frozenset({
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
    "application/mpegurl",
})
# One course's teaching classes can land on different upstream pages, so a
# bounded number of pages is read before returning one row per class. The caps
# keep one search from turning into an unbounded crawl of Look's catalog.
SEARCH_AGGREGATE_MAX_PAGES = 5
# The page cap alone still allows five slow upstream reads in one request, so
# the scan also stops at a wall-clock budget and reports itself as incomplete.
SEARCH_AGGREGATE_TIME_BUDGET = 20.0
SEARCH_CLASS_PAGE_SIZE = 10
# Opening one course group reads its classes in bounded pages; the page reports
# the remainder as "load more" instead of silently dropping those classes.
SEARCH_GROUP_CLASS_PAGE_SIZE = 8
# One catalog page reads its classes one after another, so the per-class request
# timeout alone would let a page of slow classes wait far past the search budget.
SEARCH_CATALOG_TIME_BUDGET = 20.0


class ReplayStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"
    PENDING = "PENDING"
    UNKNOWN = "UNKNOWN"


def visible_lectures(lectures):
    """Exclude only lectures explicitly hidden by Look from discovery lists."""
    return [item for item in lectures if item.get("is_listed") is not False]


@dataclass(frozen=True)
class LookServiceConfig:
    base_url: str = "https://look.tongji.edu.cn"
    tenant_code: str = "222"
    timeout_seconds: int = 30
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )


@dataclass(frozen=True)
class ReplayResource:
    """Internal-only data needed by a future AudioService to retrieve a replay."""

    url: str
    headers: dict
    cookies: dict
    # Filled by a range probe of the resolved media address. ``media_type`` is
    # ``mp4``, ``hls`` or ``unknown``; ``content_type`` is the upstream response
    # type when the probe reached the media server. ``probe_failed`` marks a
    # probe that did not confirm the format, so callers can tell a transient
    # failure from a format the player really cannot use.
    media_type: str = ""
    content_type: str = ""
    probe_failed: bool = False


def load_look_service_config():
    """Read non-secret Look settings through the existing config mechanism."""
    try:
        timeout = int(config_value("LOOK_TONGJI_TIMEOUT_SECONDS", "30"))
    except ValueError as exc:
        raise LookProtocolError("Look 超时配置必须是整数") from exc
    if timeout < 1 or timeout > 120:
        raise LookProtocolError("Look 超时配置必须在 1 到 120 秒之间")
    return LookServiceConfig(
        base_url=config_value("LOOK_TONGJI_BASE_URL", "https://look.tongji.edu.cn").rstrip("/"),
        tenant_code=config_value("LOOK_TONGJI_TENANT_CODE", "222").strip(),
        timeout_seconds=timeout,
        user_agent=config_value("LOOK_TONGJI_USER_AGENT", LookServiceConfig.user_agent),
    )


def unsafe_url_char(char):
    """Report whether ``char`` cannot appear in a media address we will use."""
    code = ord(char)
    return char.isspace() or code < 32 or code == 127 or 0x80 <= code <= 0x9F


def extract_jwt_from_token_cookie(cookie_value):
    """Extract the JWT from Look's plain or PHP-serialized ``_token`` cookie."""
    value = unquote(str(cookie_value or ""))
    match = re.search(r's:\d+:"(eyJ[^"]+)"', value)
    if match:
        return match.group(1)
    return value if value.startswith("eyJ") else None


class LookService:
    """Owns IAM, JWT, cookies, API URLs, headers, and response normalization."""

    def __init__(self, config=None):
        self.config = config or load_look_service_config()
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": self.config.user_agent})
        self._request_lock = RLock()
        self._authenticated = False
        self._jwt_token = None
        self._userinfo = None
        self._lectures_by_id = {}

    def login(self, username=None, password=None):
        """Complete the verified IAM browser flow and retain credentials in memory only."""
        started_at = time.perf_counter()
        username = str(username or "").strip()
        password = str(password or "")
        if not username or not password:
            raise LookAuthError("请输入同济账号和密码")

        try:
            from playwright.sync_api import (
                Error as PlaywrightError,
                TimeoutError as PlaywrightTimeoutError,
                sync_playwright,
            )
        except ImportError as exc:
            raise LookBrowserUnavailableError() from exc

        sso_url = (
            f"{self.config.base_url}/casapi/index.php?r=auth/login&auType="
            f"&tenant_code={self.config.tenant_code}&forward={self.config.base_url}/validate"
        )
        try:
            playwright_started_at = time.perf_counter()
            with sync_playwright() as playwright:
                try:
                    browser = playwright.chromium.launch(headless=True)
                except PlaywrightError as exc:
                    raise LookBrowserUnavailableError() from exc
                log_timing("playwright_start", playwright_started_at)
                context = browser.new_context()
                page = context.new_page()
                try:
                    # IAM keeps background requests open, so networkidle can time
                    # out even when the login form is already ready.
                    page.goto(sso_url, wait_until="domcontentloaded", timeout=30000)
                    username_input = page.locator("#j_username")
                    password_input = page.locator("#j_password")
                    if username_input.count() == 0 or password_input.count() == 0:
                        raise LookAuthError("未找到同济 IAM 登录表单，平台页面可能已变更")
                    username_input.fill(username)
                    password_input.fill(password)
                    iam_login_started_at = time.perf_counter()
                    login_button = page.locator("#loginButton")
                    login_button.click() if login_button.count() else password_input.press("Enter")
                    look_login_started_at = time.perf_counter()
                    try:
                        page.wait_for_url(f"{self.config.base_url}/**", wait_until="domcontentloaded", timeout=30000)
                    except PlaywrightTimeoutError:
                        # Some IAM responses keep the current URL while setting
                        # the token cookie; the cookie check below is authoritative.
                        pass
                    page.wait_for_timeout(2000)
                    cookies = context.cookies()
                    log_timing("look_login", look_login_started_at)
                    log_timing("iam_login", iam_login_started_at)
                finally:
                    context.close()
                    browser.close()
        except LookAuthError:
            raise
        except Exception as exc:
            raise LookAuthError("同济 IAM 登录未完成，请检查账号、网络或增强认证") from exc

        token_cookie = next((item.get("value") for item in cookies if item.get("name") == "_token"), None)
        token = extract_jwt_from_token_cookie(token_cookie)
        if not token:
            raise LookAuthError("登录完成但未取得 Look 访问令牌")

        with self._request_lock:
            for cookie in cookies:
                name, value = cookie.get("name"), cookie.get("value")
                if name and value:
                    self._session.cookies.set(name, value, domain=cookie.get("domain"), path=cookie.get("path") or "/")
            self._session.headers.update({"Authorization": f"Bearer {token}", "accept-language": "zh_cn"})
        self._jwt_token = token
        self._authenticated = True
        self._userinfo = None
        self._lectures_by_id.clear()
        log_timing("full_login", started_at)
        return {"authenticated": True}

    def _ensure_authenticated(self):
        if not self._authenticated or not self._jwt_token:
            raise LookAuthError("同济 Look 尚未登录或登录状态已失效")

    def _get_json(self, path, params=None, *, timeout=None):
        self._ensure_authenticated()
        try:
            with self._request_lock:
                response = self._session.get(
                    f"{self.config.base_url}{path}", params=params,
                    timeout=timeout if timeout is not None else self.config.timeout_seconds,
                )
        except requests.RequestException as exc:
            # A stalled response body arrives wrapped as a connection error, so the
            # chain decides whether this read can be retried as a timeout.
            if _raised_by_timeout(exc):
                raise LookTimeoutError("同济 Look 响应超时，请稍后重试") from exc
            raise LookRequestError("请求同济 Look 失败，请检查网络后重试") from exc
        if response.status_code == 401:
            self._authenticated = False
            raise LookAuthError("同济 Look 登录状态已失效，请重新登录")
        if response.status_code != 200:
            if response.status_code == 408:
                raise LookTimeoutError("同济 Look 响应超时，请稍后重试")
            if 400 <= response.status_code < 500 and response.status_code not in {425, 429}:
                raise LookPermanentRequestError(
                    "同济 Look 请求无效或无权访问", status_code=response.status_code,
                )
            raise LookRequestError("同济 Look 服务暂时不可用")
        try:
            data = response.json()
        except ValueError as exc:
            raise LookProtocolError("同济 Look 返回了无法解析的数据") from exc
        if not isinstance(data, dict):
            raise LookProtocolError("同济 Look 返回的数据格式不正确")
        if data.get("code") in (401, "401"):
            self._authenticated = False
            raise LookAuthError("同济 Look 登录状态已失效，请重新登录")
        return data

    @staticmethod
    def _success(data):
        return data.get("code") in (0, 200, 1000, "0", "200", "1000") or data.get("success") is True

    @staticmethod
    def _remaining_timeout(deadline):
        """Return the time left before ``deadline``, or ``None`` when unbounded.

        A spent budget raises instead of starting a read that cannot finish,
        which keeps one deadline valid across several upstream reads.
        """
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LookTimeoutError("同济 Look 响应超时，请稍后重试")
        return remaining

    @staticmethod
    def _semester_metadata(item):
        """Keep only explicit term metadata when Look exposes it."""
        if not isinstance(item, dict):
            return {}
        normalized = {re.sub(r"[^a-z0-9]", "", str(key).lower()): value for key, value in item.items()}
        id_keys = ("semesterid", "termid", "schooltermid", "academictermid")
        label_keys = ("semestername", "termname", "schoolterm", "academicterm", "semester", "term")
        current_keys = ("iscurrentsemester", "iscurrentterm", "currentsemester", "currentterm")
        semester_id = next((str(normalized[key]).strip() for key in id_keys if normalized.get(key) not in (None, "")), "")
        label = next((str(normalized[key]).strip() for key in label_keys if normalized.get(key) not in (None, "")), "")
        current = next((normalized[key] for key in current_keys if key in normalized), None)
        if not semester_id and not label and current is None:
            return {}
        return {
            "id": semester_id or label,
            "label": label or semester_id or "未识别学期",
            "current": current is True or str(current).lower() in {"1", "true", "yes"},
        }

    def get_courses(self):
        """Return all normalized courses from Look's primary and supplementary APIs."""
        courses, seen = [], set()

        def add_course(course_id, name, teacher="", raw=None):
            course_id = str(course_id or "").strip()
            if course_id and course_id not in seen:
                seen.add(course_id)
                course = {
                    "id": course_id,
                    "name": str(name or "").strip(),
                    "teacher": str(teacher or "").strip(),
                }
                semester = self._semester_metadata(raw)
                if semester:
                    course["semester"] = semester
                courses.append(course)

        primary_started_at = time.perf_counter()
        try:
            page = 1
            while True:
                data = self._get_json(
                    "/personal/courseapi/vlabpassportapi/v1/account-profile/course",
                    {"nowpage": page, "per-page": 100},
                )
                if not self._success(data):
                    raise LookRequestError("无法获取同济 Look 课程")
                result = ((data.get("params") or {}).get("result") or {})
                items = result.get("data") or []
                if not isinstance(items, list):
                    raise LookProtocolError("同济 Look 课程数据格式不正确")
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    add_course(
                        item.get("Id") or item.get("course_id"),
                        item.get("Title") or item.get("course_title"),
                        item.get("Teacher") or item.get("realname"),
                        item,
                    )
                try:
                    total = int(result.get("total") or 0)
                except (TypeError, ValueError) as exc:
                    raise LookProtocolError("同济 Look 课程总数格式不正确") from exc
                if not items or page * 100 >= total:
                    break
                page += 1
        finally:
            log_timing("courses", primary_started_at)

        # Upstream also supplements the primary "我的课程" response with recently
        # learned courses, which can expose an otherwise omitted historical course.
        recent_started_at = time.perf_counter()
        try:
            try:
                recent = self._get_json("/courseapi/v3/o-course/recent-learning", {"page": 1, "per-page": 200})
            except (LookRequestError, LookProtocolError):
                # A supplementary source must not hide a valid primary course list.
                recent = None
        finally:
            log_timing("recent_courses", recent_started_at)
        if recent is None:
            return courses
        recent_result = recent.get("result") or {}
        if self._success(recent) or recent_result.get("err") in (0, 200, "0", "200"):
            recent_data = recent_result.get("data") or {}
            models = (recent_data.get("models") or []) if isinstance(recent_data, dict) else []
            if not isinstance(models, list):
                raise LookProtocolError("同济 Look 最近学习课程数据格式不正确")
            for item in models:
                if isinstance(item, dict):
                    add_course(item.get("course_id"), item.get("course_title"), item.get("teacher") or item.get("realname"), item)
        return courses

    @staticmethod
    def _replay_status(raw_status):
        if raw_status is True:
            return ReplayStatus.AVAILABLE
        if raw_status is False:
            return ReplayStatus.UNAVAILABLE
        value = str(raw_status or "").strip().lower()
        if value == "1" or value in {"available", "ready"}:
            return ReplayStatus.AVAILABLE
        if value in {"0", "-1", "none", "unavailable"}:
            return ReplayStatus.UNAVAILABLE
        if value in {"pending", "processing", "generating"}:
            return ReplayStatus.PENDING
        return ReplayStatus.UNKNOWN

    def _fetch_course_payload(self, course_id, timeout=None):
        """Read Look's course-detail payload that carries the teaching-class catalog."""
        course_id = str(course_id or "").strip()
        if not course_id:
            raise LookProtocolError("课程 ID 不能为空")
        started_at = time.perf_counter()
        try:
            data = self._get_json(
                "/courseapi/v3/multi-search/get-course-detail",
                {"course_id": course_id, "tenant_code": self.config.tenant_code},
                timeout=timeout,
            )
        finally:
            log_timing("lectures", started_at)
        if not self._success(data):
            raise LookRequestError("无法获取该课程的课次")
        course = data.get("data") or {}
        if not isinstance(course, dict):
            raise LookProtocolError("同济 Look 课次数据格式不正确")
        return course

    def _normalize_course_lectures(self, course):
        lectures = []
        sub_list = course.get("sub_list")
        if isinstance(sub_list, dict):
            for year, months in sub_list.items():
                if not isinstance(months, dict):
                    continue
                for month, sequences in months.items():
                    if not isinstance(sequences, dict):
                        continue
                    for sequence, items in sequences.items():
                        lectures.extend(self._normalize_lecture_items(items, f"{year}-{month}-{sequence}"))
        elif isinstance(sub_list, list):
            lectures.extend(self._normalize_lecture_items(sub_list, ""))
        if not lectures:
            lectures.extend(self._normalize_lecture_items(course.get("list") or course.get("lectures") or [], ""))
        self._lectures_by_id = {item["id"]: item for item in lectures}
        return lectures

    def get_lectures(self, course_id):
        """Return normalized lectures and explicit replay status for a course."""
        return self._normalize_course_lectures(self._fetch_course_payload(course_id))

    def get_search_course(self, course_id, timeout=None):
        """Read one teaching class and its lectures from Look without membership checks."""
        course_id = str(course_id or "").strip()
        course = self._fetch_course_payload(course_id, timeout=timeout)
        lectures = self._normalize_course_lectures(course)
        semester = self._semester_metadata(course)
        teacher = str(
            course.get("lecturer_name") or course.get("teacher") or course.get("realname") or ""
        ).strip()
        if not teacher and isinstance(course.get("teachers"), list):
            teacher = ", ".join(
                str(item.get("realname") or "").strip()
                for item in course["teachers"] if isinstance(item, dict) and item.get("realname")
            )
        summary = {
            "id": course_id,
            "name": str(course.get("title") or course.get("course_title") or course.get("subject_title") or "").strip(),
            "teacher": teacher,
            # The human teaching-class code (for example "01008") is only on the
            # detail payload, not on search rows.
            "code": str(course.get("course_code") or "").strip(),
        }
        if semester:
            summary["semester"] = semester
        return {"course": summary, "lectures": lectures}

    def get_course_detail(self, course_id):
        """Return the normalized course detail used by the lecture pipeline."""
        courses = {item["id"]: item for item in self.get_courses()}
        course = courses.get(str(course_id), {"id": str(course_id), "name": "", "teacher": ""})
        return {**course, "lectures": self.get_lectures(course_id)}

    def search_courses(self, title="", teacher="", term="", page=1, per_page=SEARCH_PAGE_SIZE, timeout=None):
        """Search Look's catalog and normalize the teaching classes it returns.

        Look's search page calls ``/pptnote/v1/searchlist`` with the signed-in
        user's identity plus the ``title``/``realname``/``term`` filters. Only
        class-like entries (``multi`` or untyped, both of which open the course
        detail page) are returned here; single-resource results have no lecture
        catalog to browse.
        """
        title, teacher, term = self._validate_search_conditions(title, teacher, term)
        page, per_page = self._validate_search_paging(page, per_page)
        # One budget covers every read this search needs, so a slow identity read
        # cannot spend time the caller counted on for the search itself.
        deadline = time.monotonic() + timeout if timeout is not None else None

        user = self._get_userinfo(timeout=self._remaining_timeout(deadline))
        params = {
            "tenant_id": user.get("tenant_id", self.config.tenant_code),
            "user_id": user.get("id", ""),
            "user_name": user.get("account", ""),
            "page": page,
            "per_page": per_page,
            "title": title,
            "realname": teacher,
            "trans": "",
            "tenant_code": self.config.tenant_code,
        }
        if term:
            params["term"] = term
        started_at = time.perf_counter()
        try:
            data = self._get_json("/pptnote/v1/searchlist", params,
                                  timeout=self._remaining_timeout(deadline))
        finally:
            log_timing("course_search", started_at)
        if not self._success(data):
            raise LookRequestError("无法搜索同济 Look 课程")
        result = data.get("total")
        if result is None:
            result = {}
        if not isinstance(result, dict):
            raise LookProtocolError("同济 Look 搜索结果格式不正确")
        items = result.get("list") or []
        if not isinstance(items, list):
            raise LookProtocolError("同济 Look 搜索结果格式不正确")
        courses = [course for course in (self._normalize_search_item(item) for item in items) if course]
        try:
            total = int(result.get("total"))
        except (TypeError, ValueError):
            total = len(courses)
        return {
            "courses": courses, "page": page, "per_page": per_page, "total": total,
            # The number of rows Look returned before filtering. Grouping needs it
            # to tell a page that ended the catalog from a page whose rows were all
            # ineligible, so a filtered-out page cannot stop the scan early.
            "raw_count": len(items),
            "title": title, "teacher": teacher, "term": term,
        }

    @staticmethod
    def _validate_search_conditions(title, teacher, term):
        title, teacher, term = str(title or "").strip(), str(teacher or "").strip(), str(term or "").strip()
        if not title:
            raise LookProtocolError("请输入课程名")
        if len(title) > SEARCH_MAX_LENGTH or len(teacher) > SEARCH_MAX_LENGTH:
            raise LookProtocolError(f"搜索条件不能超过 {SEARCH_MAX_LENGTH} 个字符")
        if term and not term.isdigit():
            raise LookProtocolError("学期筛选格式不正确")
        return title, teacher, term

    @staticmethod
    def _validate_search_paging(page, per_page):
        try:
            page, per_page = int(page), int(per_page)
        except (TypeError, ValueError) as exc:
            raise LookProtocolError("分页参数格式不正确") from exc
        if page < 1 or not 1 <= per_page <= 50:
            raise LookProtocolError("分页参数超出范围")
        return page, per_page

    def search_teaching_classes(self, title="", teacher="", term="", page=1, per_page=SEARCH_CLASS_PAGE_SIZE,
                                term_code=""):
        """Search one semester and return one row per teaching class.

        ``term`` is the search-term row id Look's filter expects; ``term_code``
        is the human/search-result term code (for example 20261) used to keep
        classes in the requested semester. ``course_id`` is the teaching-class
        identity: different sections of the same course and teacher stay
        separate, while a repeated upstream row is emitted only once.
        """
        title, teacher, term = self._validate_search_conditions(title, teacher, term)
        if not term:
            raise LookProtocolError("请选择学期后再搜索课程")
        term_code = str(term_code or term).strip()
        page, per_page = self._validate_search_paging(page, per_page)
        classes, upstream = self._collect_search_classes(title, teacher, term, term_code)
        start = (page - 1) * per_page
        return {
            "classes": classes[start:start + per_page],
            "page": page, "per_page": per_page, "total": len(classes),
            "title": title, "teacher": teacher, "term": term, "term_code": term_code,
            "upstream_total": upstream["total"], "scanned_pages": upstream["pages"],
            "truncated": upstream["truncated"],
        }

    def read_group_classes(self, group, offset=0, limit=SEARCH_GROUP_CLASS_PAGE_SIZE):
        """Read the lectures of one snapshot group, one bounded page at a time.

        ``group`` comes from a stored search snapshot, so its member classes and
        their order are fixed for this link instead of being re-derived from a
        new search. One class failing to load keeps the others usable, and the
        page stops reading once ``SEARCH_CATALOG_TIME_BUDGET`` is spent so a slow
        class cannot hold the whole page; the unread classes stay reachable
        through ``has_more``.
        """
        offset, limit = self._validate_class_paging(offset, limit)
        members = list(group.get("classes") or [])
        page = members[offset:offset + limit]
        deadline = time.monotonic() + SEARCH_CATALOG_TIME_BUDGET
        classes = []
        for member in page:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            entry = {
                "id": member["id"], "class_name": member.get("class_name") or "",
                "code": "", "semester": member.get("semester"), "lectures": [], "error": "",
            }
            try:
                detail = self.get_search_course(member["id"], timeout=remaining)
            except LookAuthError:
                raise
            except LookTimeoutError as exc:
                # Keep the class as failed and stop: the rest of the page would
                # only spend more of a budget that is already gone.
                entry["error"] = str(exc)
                classes.append(entry)
                break
            except LookError as exc:
                entry["error"] = str(exc)
            else:
                entry["code"] = detail["course"].get("code") or ""
                entry["lectures"] = visible_lectures(detail["lectures"])
            classes.append(entry)
        return {
            "group": {key: value for key, value in group.items() if key != "classes"},
            "classes": classes,
            "class_total": len(members), "offset": offset,
            "has_more": offset + len(classes) < len(members),
        }

    @staticmethod
    def _validate_class_paging(offset, limit):
        try:
            offset, limit = int(offset), int(limit)
        except (TypeError, ValueError) as exc:
            raise LookProtocolError("分页参数格式不正确") from exc
        if offset < 0 or not 1 <= limit <= 50:
            raise LookProtocolError("分页参数超出范围")
        return offset, limit

    def _collect_search_classes(self, title, teacher, term, term_code):
        classes, seen = [], set()
        scanned, upstream_total, truncated = 0, 0, False
        deadline = time.monotonic() + SEARCH_AGGREGATE_TIME_BUDGET
        for upstream_page in range(1, SEARCH_AGGREGATE_MAX_PAGES + 1):
            # The budget also bounds each upstream read, so one slow page cannot
            # overshoot the whole scan by a full request timeout.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                truncated = True
                break
            try:
                result = self.search_courses(title, teacher, term, upstream_page, timeout=remaining)
            except LookTimeoutError:
                # Pages already read are still usable results; only the first
                # page has nothing to show, so that case stays a failure.
                if not scanned:
                    raise
                truncated = True
                break
            scanned = upstream_page
            upstream_total = max(upstream_total, result["total"])
            for course in result["courses"]:
                # Filter before de-duplicating by course id: if Look returns the
                # same id with a foreign term first, it must not hide the valid
                # row that follows.
                if not self._course_matches_search_term(course, term_code):
                    continue
                if course["id"] in seen:
                    continue
                seen.add(course["id"])
                classes.append(course)
            page_size = result["per_page"] or len(result["courses"]) or 1
            upstream_pages = max(1, -(-upstream_total // page_size))
            # Only Look's own paging decides where the scan ends. A page whose
            # rows were all ineligible still consumed a page of the catalog.
            if upstream_page >= upstream_pages or not result.get("raw_count"):
                break
            if upstream_page == SEARCH_AGGREGATE_MAX_PAGES:
                truncated = True
                break
        return self._normalize_search_classes(classes, term_code), {
            "total": upstream_total, "pages": scanned, "truncated": truncated,
        }

    @staticmethod
    def _normalize_search_text(value):
        # Collapse runs of whitespace so "线性代数  B" and "线性代数 B" share a
        # group instead of splitting one search result in two.
        return " ".join(str(value or "").split())

    @staticmethod
    def _search_term_code_from_semester(semester):
        """Return the term code carried by a search row, if it has one.

        Look's search rows can expose both ``term_id`` (the row id used by the
        filter, such as 39) and ``term_name`` (the code used by results, such as
        20261). Only the code may be compared with ``term_code``.
        """
        if not isinstance(semester, dict):
            return ""
        for key in ("code", "label", "id"):
            value = str(semester.get(key) or "").strip()
            code = re.fullmatch(r"(20\d{2})([12])", value)
            if code:
                return value
            readable = re.match(r"(20\d{2})\D*(春|秋)", value)
            if readable:
                year = int(readable.group(1))
                if readable.group(2) == "春":
                    # Look's spring code belongs to the academic year that
                    # started in the previous calendar year (2027 spring = 20262).
                    year -= 1
                    suffix = "2"
                else:
                    suffix = "1"
                return f"{year}{suffix}"
        return ""

    @classmethod
    def _course_matches_search_term(cls, course, term_code):
        code = cls._search_term_code_from_semester(course.get("semester"))
        # Rows without a recognisable term code cannot be proven to belong to
        # another semester; keep the requested-term fallback documented in the
        # search contract.
        return not code or code == term_code

    def _normalize_search_classes(self, classes, term_code):
        result = []
        for course in classes:
            semester = course.get("semester") or {}
            if not isinstance(semester, dict):
                semester = {}
            semester_code = self._search_term_code_from_semester(semester) or term_code
            # A single-term search must not mix in a row Look labelled with a
            # different term, even if the upstream filter is imprecise.
            if semester_code != term_code:
                continue
            if not semester:
                semester = {"id": term_code, "label": term_code}
            result.append({
                "id": course["id"],
                "name": self._normalize_search_text(course.get("name")),
                "teacher": self._normalize_search_text(course.get("teacher")),
                "class_name": course.get("class_name") or "",
                "semester": semester,
                "term": term_code,
            })
        return result

    @staticmethod
    def _search_term_sort_key(term):
        """Sort readable term labels newest first without trusting Look's id."""
        value = str(term.get("code") or term.get("label") or "").strip()
        code = re.fullmatch(r"(20\d{2})([12])", value)
        if code:
            return int(code.group(1)), int(code.group(2))
        readable = re.match(r"(20\d{2})\D*(春|秋|夏|冬)", value)
        if readable:
            return int(readable.group(1)), {"秋": 1, "冬": 2, "春": 2, "夏": 3}[readable.group(2)]
        return -1, -1

    def get_search_terms(self):
        """Return the semester filter options used by Look's search page."""
        user = self._get_userinfo()
        data = self._get_json(
            "/courseapi/index.php/v2/schedule/search-term",
            {"tenant": user.get("tenant_id", self.config.tenant_code)},
        )
        if not self._success(data):
            raise LookRequestError("无法获取同济 Look 学期列表")
        items = data.get("list") or []
        if not isinstance(items, list):
            raise LookProtocolError("同济 Look 学期列表格式不正确")
        terms = []
        for item in items:
            if not isinstance(item, dict):
                continue
            term_id = str(item.get("id") or "").strip()
            label = str(item.get("term_name") or "").strip()
            if term_id and label:
                # ``term_name`` (for example 20261) is the code carried by search
                # results; the list's ``id`` is the value searchlist expects.
                terms.append({"id": term_id, "label": label, "code": label})
        # Keep unknown labels in Look's order, but put recognisable term codes
        # newest first so the page can select the latest semester by default.
        indexed = list(enumerate(terms))
        indexed.sort(key=lambda pair: (self._search_term_sort_key(pair[1]), -pair[0]), reverse=True)
        return [term for _, term in indexed]

    def _normalize_search_item(self, item):
        if not isinstance(item, dict):
            return None
        course_id = str(item.get("course_id") or "").strip()
        if not course_id or course_id.lower() in {"null", "none"}:
            return None
        course_type = str(item.get("c_type") or "").strip()
        if course_type not in ("", "multi"):
            return None
        # Look's real search rows put the course name in ``title`` and the
        # matching lecture label (for example "2026-09-15第3-4节") in
        # ``subject_title``. The teaching class is identified by ``course_id``;
        # there is no section name on this endpoint.
        name = str(item.get("title") or item.get("subject_title") or "").strip()
        if not name:
            return None
        class_name = str(item.get("class_name") or "").strip()
        course = {
            "id": course_id,
            "name": name,
            "class_name": "" if class_name == name else class_name,
            "teacher": str(item.get("lecturer_name") or item.get("teacher") or item.get("sponsor") or "").strip(),
            "college": str(item.get("kkxy_name") or "").strip(),
            "type": course_type or "multi",
        }
        semester = self._semester_metadata(item)
        if semester:
            course["semester"] = semester
        return course

    def _normalize_lecture_items(self, items, default_sequence_label):
        result = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            lecture_id = str(item.get("id") or item.get("sub_id") or "").strip()
            if not lecture_id:
                continue
            status = self._replay_status(item.get("playback_status", item.get("has_playback")))
            raw_date = str(item.get("date") or "").strip()
            # The third sub_list key is a monthly sequence, never a day of month.
            sequence_label = str(default_sequence_label or "").strip()
            sequence_match = re.fullmatch(r"(\d{4})-0?(\d{1,2})-0?(\d{1,2})", sequence_label)
            if sequence_match:
                sequence_label = "{}-{}-{}".format(*(int(part) for part in sequence_match.groups()))
            def class_time(value):
                try:
                    stamp = int(value)
                    return datetime.fromtimestamp(stamp, LOOK_TIMEZONE) if 946684800 <= stamp < 4102444800 else None
                except (TypeError, ValueError, OverflowError, OSError):
                    return None

            begin = class_time(item.get("class_begin"))
            end = class_time(item.get("class_over"))
            date = begin.date().isoformat() if begin else ""
            date_source = "class_begin" if begin else ""
            if not date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
                try:
                    date = datetime.strptime(raw_date, "%Y-%m-%d").date().isoformat()
                    date_source = "date"
                except ValueError:
                    pass
            title = str(item.get("sub_title") or item.get("title") or "").strip()
            period_match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})第([1-9]\d?)(?:[-–—]([1-9]\d?))?节", title)
            period_label = ""
            if period_match and period_match.group(1) == date:
                first, last = period_match.group(2), period_match.group(3)
                if not last or int(last) >= int(first):
                    period_label = f"{first}-{last}" if last else first
            misplaced_time = re.fullmatch(r"(\d{4}-\d{2}-\d{2})第(\d{2}:\d{2}:\d{2})", title)
            if begin and misplaced_time and (misplaced_time.group(1), misplaced_time.group(2)) == (
                    begin.date().isoformat(), begin.time().isoformat()):
                title = f"{date} {begin.time().isoformat()}"
            result.append({
                "id": lecture_id,
                "title": title,
                # Look returns show=no for withdrawn lessons even when playback_status=1.
                "is_listed": str(item.get("show") or "").strip().lower() != "no",
                "period_label": period_label,
                "sequence_label": sequence_label,
                "date": date,
                "date_source": date_source,
                "start_time": begin.time().isoformat() if begin else "",
                "end_time": end.time().isoformat() if end and begin and end > begin else "",
                "teacher": str(item.get("lecturer_name") or item.get("teacher") or "").strip(),
                "replay_status": status.value,
                "has_replay": status is ReplayStatus.AVAILABLE,
            })
        return result

    def get_video_url(self, course_id, lecture_id):
        return self.get_replay_resource(course_id, lecture_id).url

    def _configured_origin(self):
        """Return the ``(host, port)`` Look itself is served from, or ``None``."""
        parsed = urlparse(self.config.base_url)
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            return None
        return host, port

    def _probe_target_allowed(self, url):
        """Report whether the media probe may request ``url`` at all.

        Look's payload decides this address, so the probe is limited to the exact
        HTTPS origin Look is served from: the same host and port, no subdomains.
        Anything else is left unprobed and the path still decides the format.
        """
        origin = self._configured_origin()
        if origin is None:
            return False
        try:
            parsed = urlparse(str(url or ""))
            host = (parsed.hostname or "").lower()
            port = parsed.port or 443
        except ValueError:
            return False
        return (parsed.scheme == "https" and bool(host) and parsed.username is None
                and parsed.password is None and "\\" not in url
                and not any(unsafe_url_char(char) for char in url)
                and (host, port) == origin)

    def _classify_media(self, url):
        """Identify the replay format from the URL path and the response type.

        The range request is deliberately unauthenticated: it also confirms that
        the signed media address does not need the Look session. It never follows
        a redirect, and only a successful response decides the format, so an
        error page's type cannot masquerade as a media type. A probe that did not
        confirm the format reports ``probe_failed`` and keeps the format implied
        by the path, so a transient media-server error does not turn a known MP4
        into an unknown format.
        """
        path = urlparse(str(url or "")).path.lower()
        kind = "hls" if path.endswith(".m3u8") else "mp4" if path.endswith(".mp4") else "unknown"
        if not self._probe_target_allowed(url):
            return kind, "", False
        try:
            response = requests.get(
                url,
                headers={"User-Agent": self.config.user_agent, "Range": "bytes=0-0"},
                timeout=min(10, self.config.timeout_seconds),
                stream=True,
                allow_redirects=False,
            )
        except requests.RequestException:
            return kind, "", True
        try:
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            reached_media = 200 <= response.status_code < 300
        finally:
            response.close()
        if not reached_media:
            return kind, content_type, True
        if content_type in HLS_CONTENT_TYPES:
            kind = "hls"
        elif content_type in ("video/mp4", "application/mp4"):
            kind = "mp4"
        return kind, content_type, False

    @staticmethod
    def _has_media_suffix(url):
        """Report whether the address itself names an MP4 or HLS file."""
        return urlparse(str(url or "")).path.lower().endswith((".mp4", ".m3u8"))

    def _fallback_media_url(self, params):
        """Read the secondary endpoint that names the same lecture's playback."""
        fallback = self._get_json("/courseapi/v3/multi-search/get-sub-detail", params)
        playback = (
            (((fallback.get("data") or {}).get("content") or {}).get("playback") or {})
            if self._success(fallback) else {}
        )
        return str(playback.get("url") or "").strip() if isinstance(playback, dict) else ""

    def get_replay_resource(self, course_id, lecture_id, *, classify_media=False):
        """Resolve an authenticated replay resource without downloading it."""
        course_id, lecture_id = str(course_id or "").strip(), str(lecture_id or "").strip()
        if not course_id or not lecture_id:
            raise LookProtocolError("课程 ID 和课次 ID 不能为空")
        known = self._lectures_by_id.get(lecture_id)
        if known and not known["has_replay"]:
            raise LookReplayUnavailableError("该课次当前没有可用回放")
        params = {"course_id": course_id, "sub_id": lecture_id, "tenant_code": self.config.tenant_code}
        started_at = time.perf_counter()
        try:
            data = self._get_json(
                "/courseapi/v3/portal-home-setting/get-sub-info", params,
            )
            url = self._extract_video_url(
                (data.get("data") or {}) if self._success(data) else {},
                # A signed media endpoint may carry no file extension; the search
                # path probes it instead of discarding an address Look returned.
                allow_suffixless=classify_media,
            )
            if not self._has_media_suffix(url):
                # A suffixless primary address is a guess, not a confirmed media
                # file, so the secondary endpoint is still read; an address that
                # names a media file there wins over the guess.
                fallback_url = self._fallback_media_url(params)
                if fallback_url and (not url or self._has_media_suffix(fallback_url)):
                    url = fallback_url
        finally:
            log_timing("playback_info", started_at)
        if not url:
            raise LookReplayUnavailableError("该课次当前没有可用回放")
        # Only the search path needs the format classification; account replays
        # already go through the same player and would pay for an extra probe.
        media_type, content_type, probe_failed = (
            self._classify_media(url) if classify_media else ("", "", False)
        )
        with self._request_lock:
            cookies = self._session.cookies.get_dict()
        return ReplayResource(
            url=url,
            headers={"User-Agent": self.config.user_agent},
            cookies=cookies,
            media_type=media_type,
            content_type=content_type,
            probe_failed=probe_failed,
        )

    def get_stream_params(self, video_url):
        """Return the active replay URL and FFmpeg-compatible request headers."""
        self._ensure_authenticated()
        with self._request_lock:
            cookies = "; ".join(f"{key}={value}" for key, value in self._session.cookies.get_dict().items())
        return str(video_url), f"Cookie: {cookies}\r\nUser-Agent: {self.config.user_agent}\r\n"

    def get_ppt_snapshots(self, course_id, lecture_id, per_page=100, max_pages=20):
        snapshots, seen = [], set()
        for page in range(1, max(1, int(max_pages)) + 1):
            data = self._get_json(
                "/pptnote/v1/schedule/search-ppt",
                {"course_id": str(course_id), "sub_id": str(lecture_id), "page": page, "per_page": max(1, int(per_page))},
            )
            if not self._success(data):
                raise LookRequestError("无法获取 Look 幻灯片快照")
            raw_items = data.get("list") or []
            if not isinstance(raw_items, list):
                raise LookProtocolError("Look 幻灯片快照数据格式不正确")
            added = 0
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                content = item.get("content")
                if isinstance(content, str):
                    try:
                        content = json.loads(content)
                    except json.JSONDecodeError:
                        content = {}
                content = content if isinstance(content, dict) else {}
                image_url = str(content.get("pptimgurl") or content.get("pptthumb") or "").strip()
                created_sec = valid_slide_time(item.get("created_sec", content.get("created")))
                key = (created_sec, image_url)
                if image_url and key not in seen:
                    seen.add(key)
                    snapshots.append({"created_sec": created_sec, "image_url": image_url})
                    added += 1
            if not added or len(raw_items) < per_page:
                break
        return sorted(snapshots, key=lambda item: (item["created_sec"] is None, item["created_sec"] or 0, item["image_url"]))

    def download_snapshot(self, image_url):
        try:
            with self._request_lock:
                response = self._session.get(str(image_url), timeout=self.config.timeout_seconds)
            if response.status_code == 200 and response.content:
                return response.content
        except requests.RequestException as exc:
            raise LookRequestError("下载 Look 幻灯片快照失败") from exc
        raise LookRequestError("下载 Look 幻灯片快照失败")

    @staticmethod
    def _suffixless_media_url(url):
        """Report whether ``url`` is a signed media endpoint without an extension.

        Look signs some media addresses without ``.mp4``/``.m3u8``; the media
        probe then reads the response type. A path ending in another extension
        (a preview image, for example) is not a media candidate.
        """
        parsed = urlparse(str(url or ""))
        return (parsed.scheme == "https" and bool(parsed.hostname) and parsed.username is None
                and parsed.password is None
                and "." not in parsed.path.rpartition("/")[2])

    def _extract_video_url(self, info, *, allow_suffixless=False):
        if not isinstance(info, dict):
            return ""
        candidates = []
        video_list = info.get("video_list") or {}
        if isinstance(video_list, dict):
            candidates.extend(item.get("preview_url") for item in video_list.values() if isinstance(item, dict))
        playurl = info.get("playurl") or {}
        if isinstance(playurl, dict):
            candidates.extend(value for key, value in playurl.items() if key != "now")
        candidates.extend([info.get("url"), info.get("video_url"), info.get("play_url")])
        suffixless = ""
        for value in candidates:
            url = str(value or "").strip()
            if self._has_media_suffix(url):
                return self._sign_video_url(url, info.get("now")) if "clientUUID" not in url else url
            if allow_suffixless and not suffixless and self._suffixless_media_url(url):
                suffixless = url
        if not suffixless:
            return ""
        return self._sign_video_url(suffixless, info.get("now")) if "clientUUID" not in suffixless else suffixless

    def _get_userinfo(self, timeout=None):
        if self._userinfo is not None:
            return self._userinfo
        data = self._get_json("/userapi/v1/infosimple", timeout=timeout)
        self._userinfo = (data.get("params") or data.get("data") or {}) if self._success(data) else {}
        return self._userinfo if isinstance(self._userinfo, dict) else {}

    def _sign_video_url(self, url, now):
        user = self._get_userinfo()
        if not user:
            return url
        timestamp = int(now) if str(now or "").isdigit() else int(time.time())
        pathname = urlparse(url).path
        value = f"{pathname}{user.get('id', '')}{user.get('tenant_id', '')}{str(user.get('phone', ''))[::-1]}{timestamp}"
        signature = hashlib.md5(value.encode()).hexdigest()
        separator = "&" if "?" in url else "?"
        return f"{url}{separator}clientUUID={uuid.uuid4()}&t={user.get('id', '')}-{timestamp}-{signature}"

    def close(self):
        """Discard an in-memory Look session when its LectureMate user logs out."""
        with self._request_lock:
            self._session.headers.pop("Authorization", None)
            self._session.cookies.clear()
        self._authenticated = False
        self._jwt_token = None
        self._userinfo = None
        self._lectures_by_id.clear()


_services_by_user = {}


def get_look_service(user_id, account_id=None):
    """Return an isolated in-memory Look session for one app user and account."""
    if not user_id:
        raise LookAuthError("请先登录 LectureMate")
    key = str(user_id) if account_id is None else f"{user_id}:{account_id}"
    return _services_by_user.setdefault(key, LookService())


def clear_look_service(user_id, account_id=None):
    """Remove one account session, or all transient sessions for a user."""
    user_key = str(user_id)
    keys = [f"{user_key}:{account_id}"] if account_id is not None else [
        key for key in _services_by_user if key == user_key or key.startswith(f"{user_key}:")
    ]
    for key in keys:
        service = _services_by_user.pop(key, None)
        if service:
            service.close()
