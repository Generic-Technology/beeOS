"""密码校验、会话生命周期和账号锁定。"""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from access.contract import AccessError
from access.sessions import (
    SESSION_SECONDS,
    change_password,
    hash_password,
    login,
    logout,
    session_user,
)
from tests.pg_support import clean_db, pg_database  # noqa: F401

PASSWORD = "用于验证企业用户会话的初始密码"
NEW = "用于验证企业用户的新登录密码"


@pytest.fixture
def accounts(clean_db):  # noqa: F811
    with clean_db.transaction() as conn:
        conn.execute("""INSERT INTO beeos_identity_organization (organization_id, name, boxes)
                        VALUES ('test', '测试企业', ARRAY['sample_box'])""")
        conn.execute(
            """INSERT INTO beeos_identity_user
                           (user_id, organization_id, username, password_hash, role, must_change_password)
                         VALUES ('u1','test','alice',%s,'member',true)""",
            (hash_password(PASSWORD),),
        )
    return clean_db


@pytest.mark.parametrize(
    "bad", ["", "a" * 11, " " * 12, "a" * 129, "a" * 11 + "\ud800"]
)
def test_invalid_password_rejected(bad):
    with pytest.raises(AccessError) as error:
        hash_password(bad)
    assert error.value.status == 400


def test_password_hash_uses_per_account_salt():
    first = hash_password(PASSWORD)
    assert first != hash_password(PASSWORD)
    assert PASSWORD not in first


def test_session_rotates_on_login_only_hash_persisted(accounts):
    token, user = login(accounts, " Alice ", PASSWORD)
    other, again = login(accounts, "alice", PASSWORD)
    assert user == {
        "username": "alice",
        "user_id": "u1",
        "organization_name": "测试企业",
        "organization_id": "test",
        "role": "member",
        "can_decide": False,
        "must_change_password": True,
        "boxes": ["sample_box"],
        "csrf_token": user["csrf_token"],
    }
    assert token != other and user["csrf_token"] != again["csrf_token"]
    assert user == session_user(accounts, token)
    with accounts.transaction() as conn:
        rows = conn.execute("SELECT * FROM beeos_identity_session").fetchall()
    assert {row["token_hash"] for row in rows} == {
        hashlib.sha256(t.encode()).hexdigest() for t in (token, other)
    }
    assert all(
        row["expires_at"] - row["created_at"] == timedelta(hours=8) for row in rows
    )
    assert SESSION_SECONDS == 8 * 3600
    logout(accounts, token)
    logout(accounts, token)
    for invalid in (token, user["csrf_token"], "", other + "x"):
        with pytest.raises(AccessError) as error:
            session_user(accounts, invalid)
        assert error.value.status == 401
    assert session_user(accounts, other) == again
    with accounts.transaction() as conn:
        conn.execute("UPDATE beeos_identity_session SET expires_at=now()-interval '1 second'")
    with pytest.raises(AccessError):
        session_user(accounts, other)


def test_authority_is_read_fresh_and_disabled_accounts_are_denied(accounts):
    token, _ = login(accounts, "alice", PASSWORD)
    with accounts.transaction() as conn:
        conn.execute("UPDATE beeos_identity_user SET can_decide=true")
        conn.execute("UPDATE beeos_identity_organization SET boxes='{}'")
    user = session_user(accounts, token)
    assert user["can_decide"] and not user["boxes"]
    for table in ("beeos_identity_organization", "beeos_identity_user"):
        with accounts.transaction() as conn:
            conn.execute(f"UPDATE {table} SET enabled=false")
        with pytest.raises(AccessError):
            session_user(accounts, token)
        with pytest.raises(AccessError) as error:
            login(accounts, "alice", PASSWORD)
        assert error.value.status == 401
        with accounts.transaction() as conn:
            conn.execute(f"UPDATE {table} SET enabled=true")


def test_change_password_checks_previous_and_revokes_all(accounts):
    first, _ = login(accounts, "alice", PASSWORD)
    second, _ = login(accounts, "alice", PASSWORD)
    for old, new in [(PASSWORD, "invalid"), (PASSWORD, PASSWORD), (NEW, PASSWORD)]:
        with pytest.raises(AccessError):
            change_password(accounts, "u1", old, new)
    assert session_user(accounts, first)["must_change_password"]
    change_password(accounts, "u1", PASSWORD, NEW)
    for token in (first, second):
        with pytest.raises(AccessError):
            session_user(accounts, token)
    with pytest.raises(AccessError):
        login(accounts, "alice", PASSWORD)
    assert not login(accounts, "alice", NEW)[1]["must_change_password"]


def test_concurrent_failures_counted_and_lock_expires(accounts):
    def rejected(username, password):
        with pytest.raises(AccessError) as error:
            login(accounts, username, password)
        return error.value.status, error.value.code, str(error.value)

    expected = rejected("unknown", NEW)
    with ThreadPoolExecutor(max_workers=3) as pool:
        attempts = list(pool.map(lambda _: rejected("alice", NEW), range(5)))
    assert attempts == [expected] * 5
    assert rejected("alice", PASSWORD) == expected
    with accounts.transaction() as conn:
        attempt = conn.execute(
            "SELECT failed_attempts, locked_until > now() AS locked FROM beeos_identity_user"
        ).fetchone()
        assert attempt == {"failed_attempts": 5, "locked": True}
        conn.execute("UPDATE beeos_identity_user SET locked_until=now()-interval '1 minute'")
    assert rejected("alice", NEW) == expected
    assert login(accounts, "alice", PASSWORD)[1]["user_id"] == "u1"
    with accounts.transaction() as conn:
        assert conn.execute(
            "SELECT failed_attempts, locked_until FROM beeos_identity_user"
        ).fetchone() == {"failed_attempts": 0, "locked_until": None}
