"""浏览器专用会话和账号管理，保持机器调用协议独立。"""

import os
import re
from hmac import compare_digest
from http.cookies import SimpleCookie

from . import accounts, sessions
from .contract import AccessError
from .identity import account_actor

_ROUTES = {
    ("GET", "/api/v1/session"): "session",
    ("POST", "/api/v1/session/login"): "login",
    ("POST", "/api/v1/session/logout"): "logout",
    ("POST", "/api/v1/session/password"): "change_password",
    ("GET", "/api/v1/users"): "list_users",
    ("POST", "/api/v1/users"): "create_user",
    ("GET", "/api/v1/organizations"): "list_organizations",
    ("POST", "/api/v1/organizations"): "create_organization",
}


def route(method, path):
    if action := _ROUTES.get((method, path)):
        return action, ""
    if method == "POST" and (
        match := re.fullmatch(r"/api/v1/(users|organizations)/([A-Za-z0-9_.-]+)", path)
    ):
        return ("edit_user" if match[1] == "users" else "edit_organization"), match[2]
    return None


def session_cookie(local, token):
    attributes = "Path=/; HttpOnly; SameSite=Lax"
    if not local:
        attributes += "; Secure"
    name = "beeos_local" if local else "__Host-beeos"
    return f"{name}={token}; {attributes}; Max-Age={sessions.SESSION_SECONDS if token else 0}"


def cookie_token(headers, local):
    cookies = SimpleCookie()
    cookies.load(headers.get("Cookie", ""))
    value = cookies.get("beeos_local" if local else "__Host-beeos")
    return value.value if value else ""


def verify_post(headers, local, user=None):
    host = headers.get("Host", "")
    expected = ("http://" if local else "https://") + host
    origins = os.getenv("BEEOS_PUBLIC_ORIGIN", "").split()
    if (
        not local
        and origins
        and expected not in origins
        or headers.get("Origin", expected) != expected
        or headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none")
    ):
        raise AccessError(403, "origin", "请求来源无效")
    if headers.get_content_type() != "application/json":
        raise AccessError(415, "invalid_media_type", "请提交 JSON 对象")
    if user is not None and not compare_digest(
        user["csrf_token"].encode(), headers.get("X-CSRF-Token", "").encode()
    ):
        raise AccessError(403, "csrf", "登录状态已改变，请刷新页面")


def public_user(user):
    user = {**user, "can_decide": user["role"] != "member" or user["can_decide"]}
    return {
        k: user[k]
        for k in (
            "username",
            "user_id",
            "organization_id",
            "organization_name",
            "can_decide",
            "role",
            "csrf_token",
            "must_change_password",
        )
    }


def browser_action(action, key, db, body, user, token, registry):
    if action == "session":
        return public_user(user)
    if action == "logout":
        sessions.logout(db, token)
    elif action == "change_password":
        request = accounts.Password.model_validate(body)
        sessions.change_password(
            db, user["user_id"], request.current_password, request.new_password
        )
    else:
        return accounts.manage(db, account_actor(user), action, key, body, registry)
    return {"ok": True}
