import uuid
from functools import wraps

from flask import session
from werkzeug.security import check_password_hash, generate_password_hash

from services.storage_service import read_json_list, write_json_list
from utils.config import USERS_FILE
from utils.response import api_response
from utils.time import now_text


def read_users():
    return read_json_list(USERS_FILE, "用户数据读取失败")


def write_users(users):
    write_json_list(USERS_FILE, users)


def public_user(user):
    return {
        "id": user.get("id"),
        "username": user.get("username"),
        "display_name": user.get("display_name") or user.get("username"),
    }


def find_user_by_username(username):
    normalized = (username or "").strip().lower()
    if not normalized:
        return None
    return next(
        (
            user
            for user in read_users()
            if str(user.get("username", "")).lower() == normalized
        ),
        None,
    )


def get_current_user():
    user_id = session.get("user_id")
    username = session.get("username")
    if not user_id or not username:
        return None
    return {
        "id": user_id,
        "username": username,
        "display_name": session.get("display_name") or username,
    }


def current_user_id():
    return session.get("user_id")


def current_username():
    return session.get("username")


def login_required_api(view_func):
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if not get_current_user():
            return api_response(False, "请先登录后继续使用", {}, 401)
        return view_func(*args, **kwargs)

    return wrapped


def register_user(username, password, display_name=None):
    username = str(username or "").strip()
    password = str(password or "")
    display_name = str(display_name or "").strip() or username

    if not username:
        return None, "用户名不能为空"
    if not password:
        return None, "密码不能为空"
    if len(password) < 6:
        return None, "密码长度不能少于6位"
    if find_user_by_username(username):
        return None, "用户名已存在"

    users = read_users()
    user = {
        "id": str(uuid.uuid4()),
        "username": username,
        "display_name": display_name,
        "password_hash": generate_password_hash(password),
        "created_at": now_text(),
    }
    users.append(user)
    write_users(users)
    return public_user(user), None


def login_user(username, password):
    user = find_user_by_username(str(username or "").strip())
    if not user or not check_password_hash(user.get("password_hash", ""), str(password or "")):
        return None, "用户名或密码错误"

    session["user_id"] = user["id"]
    session["username"] = user["username"]
    session["display_name"] = user.get("display_name") or user["username"]
    return public_user(user), None

