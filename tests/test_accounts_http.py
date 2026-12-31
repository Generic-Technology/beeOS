"""跨企业权限、浏览器登录及机器访问共用真实 HTTP 和隔离的 PostgreSQL。"""

import json
import secrets
from contextlib import closing

import httpx
import pytest

from access.provision import (
    Init,
    IssueKey,
    RevokeKey,
    initialize,
    issue_key,
    revoke_key,
)
from kanban.web import KanbanRequestHandler
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)
from tests.test_access import BODY, server

pytestmark = requires_pg
FIRST = "initial-password-1"
SECOND = "changed-password-2"


@pytest.fixture()
def portal(pg_service, restricted_box_registered, monkeypatch):  # noqa: F811
    monkeypatch.delenv("BEEOS_TRUSTED_LOCAL", raising=False)
    monkeypatch.delenv("BEEOS_ACCESS_PRINCIPALS", raising=False)
    monkeypatch.setenv("BEEOS_BOX_ORGANIZATIONS", json.dumps({restricted_box_registered: "org1"}))
    for org, roles in (
        ("org1", ["platform_admin", "org_admin", "member"]),
        ("org2", ["org_admin"]),
    ):
        initialize(
            pg_service.database,
            Init(
                organization_id=org,
                name=org,
                boxes=["sample_box"],
                users=[
                    {"username": org + "-" + role, "password": FIRST, "role": role}
                    for role in roles
                ],
            ),
        )
    with server(KanbanRequestHandler, pg_service) as api:
        api.headers.pop("authorization")
        yield api, pg_service.database


def session(api, username):
    client = httpx.Client(base_url=api.base_url, trust_env=False)
    r = client.post(
        "/api/v1/session/login", json={"username": username, "password": FIRST}
    )
    assert r.status_code == 200, r.text
    assert "HttpOnly" in r.headers["set-cookie"]
    assert r.json()["must_change_password"]
    assert client.get("/api/data").status_code == 403
    body = {"current_password": FIRST, "new_password": SECOND}
    assert client.post("/api/v1/session/password", json=body).status_code == 403
    client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    assert client.post("/api/v1/session/password", json=body).status_code == 200
    assert client.get("/api/v1/session").status_code == 401
    r = client.post(
        "/api/v1/session/login", json={"username": username, "password": SECOND}
    )
    assert not r.json()["must_change_password"]
    client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    return closing(client)


def test_same_number_across_enterprises_and_all_read_surfaces(portal):
    api, _ = portal
    with (
        session(api, "org1-member") as first,
        session(api, "org2-org_admin") as other,
        session(api, "org1-org_admin") as admin,
    ):
        assert (
            first.post(
                "/api/v1/tasks", json={**BODY, "organization_id": "org2"}
            ).status_code
            == 400
        )
        own = first.post("/api/v1/tasks", json=BODY).json()
        other_task = other.post("/api/v1/tasks", json=BODY).json()
        assert own["task_id"] != other_task["task_id"]
        oid = own["orders"][0]["order_id"]
        assert admin.get("/api/data").json()["tasks"][0]["creator_type"] == "user"
        assert (
            other.get("/api/data").json()["tasks"][0]["task_id"]
            == other_task["task_id"]
        )
        assert other.get("/api/v1/boxes/sample_box/artifacts").json()["count"] == 1
        for prefix in ("/api", "/api/v1"):
            assert other.get(prefix + "/tasks/" + own["task_id"]).status_code == 404
            assert other.get(prefix + f"/orders/{oid}/report").status_code == 404
            assert (
                other.post(prefix + f"/orders/{oid}/execute", json={}).status_code
                == 404
            )
        assert (
            admin.get(f"/api/v1/orders/{oid}/report").json()["organization_id"]
            == "org1"
        )
        assert (
            first.post(
                f"/api/v1/orders/{oid}/decision", json={"decision": "approve"}
            ).status_code
            == 403
        )
        assert admin.get("/api/workshop").status_code == 403
        assert admin.get("/api/v1/organizations").status_code == 403
        assert first.get("/api/v1/users").status_code == 403
        assert first.post("/api/v1/session/logout", json={}).status_code == 200
        assert first.get("/api/data").status_code == 401


def test_admin_permissions_and_revocation(portal, restricted_box_registered):
    api, _ = portal
    with (
        session(api, "org1-platform_admin") as platform,
        session(api, "org1-org_admin") as admin,
        session(api, "org1-member") as member,
    ):
        assert platform.get("/api/workshop").status_code == 200
        assert (
            platform.post(
                "/api/v1/organizations/org2", json={"boxes": [restricted_box_registered]}
            ).status_code
            == 400
        )
        create = {
            "organization_id": "org1",
            "username": "new-member",
            "role": "member",
            "password": FIRST,
        }
        assert (
            admin.post(
                "/api/v1/users", json={**create, "organization_id": "org2"}
            ).status_code
            == 403
        )
        assert (
            admin.post(
                "/api/v1/users", json={**create, "role": "org_admin"}
            ).status_code
            == 403
        )
        assert admin.post("/api/v1/users", json=create).status_code == 200
        rows = admin.get("/api/v1/users").json()["users"]
        assert len(rows) == 3 and all(
            u["organization_id"] == "org1" and "password_hash" not in u for u in rows
        )
        uid = member.get("/api/v1/session").json()["user_id"]
        path = "/api/v1/users/" + uid
        assert admin.post(path, json={"can_decide": True}).status_code == 200
        assert "submit_decision" in member.get("/api/data").json()["allowed_actions"]
        assert (
            admin.post(path, json={"password": "reset-password-3"}).status_code == 200
        )
        assert member.get("/api/data").status_code == 401
        assert (
            platform.post(
                "/api/v1/organizations/org1", json={"enabled": False}
            ).status_code
            == 409
        )
        assert (
            platform.post(
                "/api/v1/organizations/org2", json={"enabled": False}
            ).status_code
            == 200
        )
        assert (
            api.post(
                "/api/v1/session/login",
                json={"username": "org2-org_admin", "password": FIRST},
            ).status_code
            == 401
        )


def test_origin_cookie_and_anti_forgery(portal, monkeypatch):
    api, _ = portal
    monkeypatch.setenv("BEEOS_PUBLIC_ORIGIN", "https://example.test")
    headers = {
        "Host": "example.test",
        "X-Forwarded-Proto": "https",
        "Origin": "https://example.test",
    }
    request = {"username": "org1-member", "password": FIRST}
    path = "/api/v1/session/login"
    assert (
        api.post(
            path, headers={**headers, "Origin": "https://other.test"}, json=request
        ).status_code
        == 403
    )
    assert api.post(path, headers=headers, content="{}").status_code == 415
    cookie = api.post(path, headers=headers, json=request).headers["set-cookie"]
    assert all(
        part in cookie
        for part in (
            "__Host-beeos=",
            "HttpOnly",
            "Secure",
            "SameSite=Lax",
            "Max-Age=28800",
        )
    )


def test_api_key_scoped_to_one_organization(portal):
    api, db = portal
    key = issue_key(
        db,
        IssueKey(
            organization_id="org1",
            name=secrets.token_hex(6),
            source="agent",
            permissions=["read", "discover", "submit"],
            boxes=["sample_box"],
        ),
    )
    api.headers["Authorization"] = "Bearer " + key["token"]
    task = api.post("/api/v1/tasks", json={**BODY, "execute": False}).json()
    row = api.get("/api/v1/tasks/" + task["task_id"]).json()["task"]
    assert (row["organization_id"], row["creator_type"], row["creator_id"]) == (
        "org1",
        "agent",
        key["key_id"],
    )
    assert api.get("/api/v1/users").status_code == 403
    assert api.get("/api/workshop").status_code == 403
    revoke_key(db, RevokeKey(organization_id="org1", key_id=key["key_id"]))
    assert api.get("/api/v1/boxes").status_code == 401
