"""账号密码与浏览器会话。数据库只保存加盐的密码摘要和随机会话标识的摘要。"""

from __future__ import annotations

import hashlib
import re
import secrets
from threading import BoundedSemaphore

from runtime.persistence.database import Database

from .contract import AccessError

SESSION_SECONDS = 8 * 3600
_MAX_FAILURES = 5
# 固定开销，禁止用数据库中的参数任意扩大内存或 CPU 消耗。
_SCRYPT_PREFIX = "scrypt$32768$8$3$"
_HASH_SLOTS = BoundedSemaphore(2)
_USER = """
    SELECT u.user_id, u.username, u.role, u.organization_id, u.can_decide,
           u.must_change_password, o.name AS organization_name, o.boxes
"""
_ACTIVE = """
    FROM beeos_identity_user u JOIN beeos_identity_organization o ON o.organization_id = u.organization_id
    WHERE u.enabled AND o.enabled
"""


def _derive(password: str, salt: bytes) -> str:
    if not _HASH_SLOTS.acquire(timeout=2):
        raise AccessError(429, "busy", "登录请求较多，请稍后重试")
    try:
        return hashlib.scrypt(
            password.encode(),
            salt=salt,
            n=32768,
            r=8,
            p=3,
            dklen=32,
            maxmem=64 * 1024**2,
        ).hex()
    finally:
        _HASH_SLOTS.release()


def _valid(password: str) -> bool:
    return (
        isinstance(password, str)
        and 12 <= len(password) <= 128
        and bool(password.strip())
        and not re.search(r"[\ud800-\udfff]", password)
    )


def hash_password(password: str) -> str:
    if not _valid(password):
        raise AccessError(
            400, "invalid_password", "密码须为 12 至 128 个字符，不能全为空白"
        )
    salt = secrets.token_bytes(16)
    return f"{_SCRYPT_PREFIX}{salt.hex()}${_derive(password, salt)}"


def _matches(password: str, stored: str) -> bool:
    # 账号不存在、停用或已锁定时仍执行一次相同开销的校验。
    parts = re.fullmatch(
        re.escape(_SCRYPT_PREFIX) + r"([0-9a-f]{32})\$([0-9a-f]{64})", stored
    )
    salt = bytes.fromhex(parts[1]) if parts else bytes(16)
    valid = _valid(password)
    actual = _derive(password if valid else "", salt)
    return parts is not None and valid and secrets.compare_digest(parts[2], actual)


def _authenticate(
    conn, *, password: str, username: str | None = None, user_id: str | None = None
):
    """同一账号串行校验。失败时返回 None，由调用者在事务提交后再抛错。"""
    clause, key = (
        ("u.username", username) if username is not None else ("u.user_id", user_id)
    )
    user = conn.execute(
        _USER
        + """, u.password_hash, u.locked_until > clock_timestamp() AS locked,
               CASE WHEN u.locked_until IS NULL THEN u.failed_attempts ELSE 0 END AS failures"""
        + _ACTIVE
        + f" AND {clause} = %s FOR UPDATE OF u FOR SHARE OF o",
        (key,),
    ).fetchone()
    if not user or user.pop("locked"):
        _matches(password, "")
        return None

    failed = user.pop("failures")
    matched = _matches(password, user.pop("password_hash"))
    failures = 0 if matched else failed + 1
    conn.execute(
        """UPDATE beeos_identity_user SET failed_attempts = %s,
                  locked_until = CASE WHEN %s >= %s THEN clock_timestamp() + interval '15 minutes' END
           WHERE user_id = %s""",
        (failures, failures, _MAX_FAILURES, user["user_id"]),
    )
    return user if matched else None


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _with_csrf(user: dict, token: str) -> dict:
    return {**user, "csrf_token": _digest("beeos:csrf:" + token)}


def login(db: Database, username: str, password: str) -> tuple[str, dict]:
    name = username.strip() if isinstance(username, str) else ""
    name = name.lower() if re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", name) else ""
    with db.transaction() as conn:
        user = _authenticate(conn, username=name, password=password)
        if user:
            token = secrets.token_urlsafe(32)
            conn.execute("DELETE FROM beeos_identity_session WHERE expires_at <= now()")
            conn.execute(
                """INSERT INTO beeos_identity_session(token_hash, user_id, expires_at)
                   VALUES (%s, %s, now() + %s * interval '1 second')""",
                (_digest(token), user["user_id"], SESSION_SECONDS),
            )
            return token, _with_csrf(user, token)
    raise AccessError(
        401, "unauthorized", "账号或密码有误，连续输错 5 次后请等待 15 分钟再试"
    )


def session_user(db: Database, token: str) -> dict:
    """每次使用当前的账号、组织和授权范围，停用和权限修改即时生效。"""
    if token and re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        with db.transaction() as conn:
            user = conn.execute(
                _USER
                + _ACTIVE
                + """ AND u.user_id = (SELECT user_id FROM beeos_identity_session
                         WHERE token_hash = %s AND expires_at > now())""",
                (_digest(token),),
            ).fetchone()
        if user:
            return _with_csrf(user, token)
    raise AccessError(401, "unauthorized", "请重新登录")


def logout(db: Database, token: str) -> None:
    if token and re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        with db.transaction() as conn:
            conn.execute(
                "DELETE FROM beeos_identity_session WHERE token_hash = %s", (_digest(token),)
            )


def change_password(
    db: Database, user_id: str, current_password: str, new_password: str
) -> None:
    if new_password == current_password:
        raise AccessError(400, "invalid_password", "新密码不能与原密码相同")
    with db.transaction() as conn:
        user = _authenticate(conn, user_id=user_id, password=current_password)
        if user:
            conn.execute(
                """UPDATE beeos_identity_user SET password_hash = %s, must_change_password = FALSE,
                      updated_at = now() WHERE user_id = %s""",
                (hash_password(new_password), user_id),
            )
            conn.execute("DELETE FROM beeos_identity_session WHERE user_id = %s", (user_id,))
            return
    raise AccessError(400, "invalid_password", "原密码有误或账号已锁定")
