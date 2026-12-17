from flask import Blueprint, request, session

from services.auth_service import get_current_user, login_user, register_user
from services.look_service import clear_look_service
from utils.response import api_response


auth_bp = Blueprint("auth", __name__, url_prefix="/api/auth")


@auth_bp.route("/register", methods=["POST"])
def register():
    payload = request.get_json(silent=True) or {}
    user, error = register_user(
        payload.get("username"),
        payload.get("password"),
        payload.get("display_name"),
    )
    if error:
        return api_response(False, error, {}, 400)
    return api_response(True, "注册成功", user, 201)


@auth_bp.route("/login", methods=["POST"])
def login():
    payload = request.get_json(silent=True) or {}
    user, error = login_user(payload.get("username"), payload.get("password"))
    if error:
        return api_response(False, error, {}, 401)
    return api_response(True, "登录成功", user)


@auth_bp.route("/me")
def me():
    user = get_current_user()
    if not user:
        return api_response(False, "请先登录", {}, 401)
    return api_response(True, "获取当前用户成功", user)


@auth_bp.route("/logout", methods=["POST"])
def logout():
    user = get_current_user()
    if user:
        clear_look_service(user.get("id"))
    session.clear()
    return api_response(True, "退出登录成功", {})

