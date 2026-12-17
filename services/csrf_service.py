import hmac
import secrets

from flask import request, session


CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
PUBLIC_STATE_ENDPOINTS = frozenset({"auth.login", "auth.register"})


def csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def validate_csrf_request():
    if request.method in SAFE_METHODS or request.endpoint in PUBLIC_STATE_ENDPOINTS or not session.get("user_id"):
        return None
    origin = request.headers.get("Origin")
    if origin and origin.rstrip("/") != request.host_url.rstrip("/"):
        return "跨站请求被拒绝"
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return "跨站请求被拒绝"
    supplied = request.headers.get(CSRF_HEADER, "")
    if not hmac.compare_digest(supplied, session.get("csrf_token", "") or "invalid"):
        return "缺少有效的 CSRF 令牌"
    return None
