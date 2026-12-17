import os

from flask import Blueprint, abort, current_app, redirect, render_template, render_template_string, request, send_file, url_for

from services.auth_service import current_user_id
from utils.config import AUDIO_OUTPUT_FOLDER, TEMPLATES_DIR, UPLOAD_FOLDER
from services.artifact_service import ArtifactAccessError, owned_artifact_path
from utils.response import api_response
from utils.time import now_text


pages_bp = Blueprint("pages", __name__)

@pages_bp.before_request
def require_page_authentication():
    if request.path in {"/login", "/register"} or request.path.startswith(("/api/", "/uploads/", "/outputs/")):
        return None
    if request.path == "/" or request.path.startswith(("/edit", "/notes", "/look", "/settings/")):
        from services.auth_service import get_current_user
        if not get_current_user():
            return redirect(url_for("pages.login_page", next=request.full_path.rstrip("?")))
    return None


def render_optional_template(template_name, title, active_page=None):
    template_path = TEMPLATES_DIR / template_name
    if template_path.exists():
        return render_template(template_name, active_page=active_page)
    return render_template_string(
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<title>{{ title }}</title></head><body><h1>{{ title }}</h1>"
        "<p>页面模板不存在，请检查 templates 目录。</p></body></html>",
        title=title,
    )


def owned_user_artifact_path(root, filename):
    user_id = current_user_id()
    if not user_id:
        abort(401)

    try:
        return owned_artifact_path(root, user_id, filename)
    except ArtifactAccessError:
        abort(403)


@pages_bp.route("/")
def index_page():
    return render_template("index.html", active_page="index")


@pages_bp.route("/edit")
def edit_page():
    return render_template("edit.html", active_page="edit", create_mode=False)


@pages_bp.route("/notes/new")
def new_note_page():
    return render_template("edit.html", active_page="notes", create_mode=True)


@pages_bp.route("/notes")
def notes_page():
    return render_template("notes.html", active_page="notes")


@pages_bp.route("/notes/<note_id>")
def note_detail_page(note_id):
    return render_template("note_detail.html", active_page="notes", note_id=note_id)


@pages_bp.route("/look/accounts/<account_id>/courses/<course_id>/review-outline")
def course_review_page(account_id, course_id):
    return render_template(
        "note_detail.html", active_page="look",
        review_url=url_for("look.course_review_outline", account_id=account_id, course_id=course_id),
        course_url=url_for("pages.look_course_page", course_id=course_id),
    )


@pages_bp.route("/look")
def look_page():
    from services.agent_conversation_service import conversation_store
    from services.look_cache_service import get_look_cache_service
    from services.tongji_account_service import TongjiAccountError, get_tongji_account_service

    initial_search_terms = None
    user_id = current_user_id()
    try:
        account = get_tongji_account_service().get_active_account(user_id)
        if account.get("auth_status") != "reauth_required":
            account_id = account["id"]
            terms = get_look_cache_service().get_search_terms(user_id, account_id)
            if terms:
                initial_search_terms = {"account_id": account_id, "terms": terms}
    except TongjiAccountError:
        pass

    # The page keeps the last search for this tab; the runtime id lets it drop a
    # snapshot written by a previous backend run instead of restoring it.
    return render_template(
        "look.html", active_page="look", look_runtime_id=conversation_store.runtime_id,
        initial_search_terms=initial_search_terms,
    ), {"Cache-Control": "no-store"}


@pages_bp.route("/look/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/replay")
def lecture_replay_page(account_id, course_id, lecture_id):
    from routes.look_routes import look_official_replay_url

    return render_template(
        "look_replay.html", active_page="look",
        replay_url=url_for("look.account_replay", account_id=account_id, course_id=course_id, lecture_id=lecture_id),
        captions_url=url_for("look.account_replay_captions", account_id=account_id, course_id=course_id, lecture_id=lecture_id),
        notices_url=url_for("look.account_replay_notifications", account_id=account_id, course_id=course_id, lecture_id=lecture_id),
        slides_url=url_for("look.account_replay_slides", account_id=account_id, course_id=course_id, lecture_id=lecture_id),
        official_url=look_official_replay_url(course_id, lecture_id),
        course_url=url_for("pages.look_course_page", course_id=course_id),
    )


@pages_bp.route("/look/courses/<course_id>")
def look_course_page(course_id):
    initial_snapshot = {"account_id": "", "courses": [], "lectures": None, "states": {}}
    requested_account = (request.args.get("account") or "").strip()
    page_account_id = ""
    from services.look_cache_service import get_look_cache_service
    from services.look_service import visible_lectures
    from services.tongji_account_service import TongjiAccountError, get_tongji_account_service
    try:
        user_id = current_user_id()
        manager = get_tongji_account_service()
        if requested_account:
            # A note link pins its original Look account; never silently open
            # the same class under whichever account is active now.
            manager.get_owned_account(user_id, requested_account)
            account_id = requested_account
        else:
            account_id = str(manager.get_active_account(user_id)["id"])
        page_account_id = account_id
        cache = get_look_cache_service()
        courses_state = cache.get_courses_state(user_id, account_id)
        lectures_state = cache.get_lectures_state(user_id, account_id, course_id)
        cached_lectures = lectures_state.get("lectures")
        review = cache.get_review_summary(user_id, account_id, course_id)
        if review and review["has_outline"]:
            review["outline_url"] = url_for("pages.course_review_page", account_id=account_id, course_id=course_id)
        initial_snapshot = {
            "account_id": account_id,
            "courses": courses_state.get("courses") or [],
            "lectures": visible_lectures(cached_lectures) if cached_lectures is not None else None,
            "states": cache.get_lecture_states(user_id, account_id, course_id).get("states") or {},
            "review": review,
        }
    except TongjiAccountError:
        if requested_account:
            abort(403)
    except (OSError, ValueError, KeyError):
        pass
    return render_template(
        "look_course.html", active_page="look", course_id=course_id, initial_snapshot=initial_snapshot,
        page_account_id=page_account_id,
        # The shared page offers search-scoped replay only when the gate is open,
        # so a searched class never links to an API that will refuse it.
        search_replay_enabled=current_app.config.get("LOOK_SEARCH_REPLAY_ENABLED", False),
        search_processing_enabled=current_app.config.get("LOOK_SEARCH_PROCESSING_ENABLED", False),
    ), {"Cache-Control": "no-store"}


@pages_bp.route("/look/search/courses/<course_id>")
def look_search_course_page(course_id):
    """Render the same lecture list for a teaching class found through search."""
    return render_template(
        "look_course.html", active_page="look", course_id=course_id, look_source="search",
        initial_snapshot={"account_id": "", "courses": [], "lectures": None, "states": {}},
        page_account_id="",
        # Search-sourced replays are gated here too, so this entry point cannot
        # offer a player link the API will refuse.
        search_replay_enabled=current_app.config.get("LOOK_SEARCH_REPLAY_ENABLED", False),
        search_processing_enabled=current_app.config.get("LOOK_SEARCH_PROCESSING_ENABLED", False),
    )


@pages_bp.route("/look/search/groups/<group_key>")
def look_search_group_page(group_key):
    """Render one searched course's teaching classes and their lectures."""
    filters = {key: request.args.get(key, "") for key in ("title", "teacher", "term", "snapshot", "page")}
    return render_template(
        "look_search_group.html", active_page="look", group_key=group_key,
        search_filters=filters,
        # Returning to the search restores the submitted filters without
        # appending empty parameters or the snapshot binding of the group link.
        back_url=url_for("pages.look_page", **{
            key: value for key, value in filters.items() if value and key != "snapshot"
        }),
        # The catalog only offers replay links when LOOK_SEARCH_REPLAY_ENABLED
        # is on, so it does not offer links it cannot serve.
        search_replay_enabled=current_app.config.get("LOOK_SEARCH_REPLAY_ENABLED", False),
    )


@pages_bp.route("/look/search/courses/<course_id>/lectures/<lecture_id>/replay")
def look_search_replay_page(course_id, lecture_id):
    """Render the shared player for a searched teaching class without LectureMate notes."""
    from routes.look_routes import look_official_replay_url

    group_key = (request.args.get("group") or "").strip()
    # A class opened from the shared course page pins its Look account. Carry it
    # into the player request as well as the return link; otherwise a switch in
    # another tab would resolve the replay under a different account.
    account = (request.args.get("account") or "").strip()
    if group_key:
        # Returning to the course group keeps the search filters, page and
        # snapshot that produced this lecture instead of an unrelated page.
        params = {key: request.args.get(key, "") for key in ("title", "teacher", "term", "snapshot", "page")}
        course_url = url_for(
            "pages.look_search_group_page", group_key=group_key,
            **{key: value for key, value in params.items() if value},
        )
    else:
        # A searched class opened from the shared course page returns to that
        # page, not to the older search-only lecture view. Keep the pinned
        # account when the caller supplied one.
        course_url = url_for(
            "pages.look_course_page", course_id=course_id,
            **({"account": account} if account else {}),
        )

    replay_url = url_for(
        "look.search_lecture_replay", course_id=course_id, lecture_id=lecture_id,
        **({"account": account} if account else {}),
    )

    return render_template(
        "look_replay.html", active_page="look",
        replay_url=replay_url,
        captions_url="", notices_url="", slides_url="",
        official_url=look_official_replay_url(course_id, lecture_id),
        course_url=course_url,
    )


@pages_bp.route("/settings/tongji-accounts")
def tongji_accounts_page():
    return render_template("tongji_accounts.html", active_page="tongji_accounts")


@pages_bp.route("/settings/llm")
def llm_settings_page():
    return render_template("settings_llm.html", active_page="llm_settings")


@pages_bp.route("/login")
def login_page():
    return render_optional_template("login.html", "登录", active_page="login")


@pages_bp.route("/register")
def register_page():
    return render_optional_template("register.html", "注册", active_page="register")


@pages_bp.route("/uploads/<path:filename>")
def uploaded_audio(filename):
    return send_file(owned_user_artifact_path(UPLOAD_FOLDER, filename), conditional=True)


@pages_bp.route("/outputs/<path:filename>")
def processed_audio(filename):
    return send_file(owned_user_artifact_path(AUDIO_OUTPUT_FOLDER, filename), conditional=True)


@pages_bp.route("/api/health")
def health_check():
    # pid 让桌面端确认健康响应来自本次启动的后端，而不是端口上残留的其他实例。
    return api_response(True, "服务正常", {"status": "ok", "pid": os.getpid(), "time": now_text()})

