"""账号初始化命令的事务、跨组织保护和机器凭证生命周期。"""

import hashlib
import io
import json
import sys

import pytest

from access.contract import AccessError
from access.identity import machine_actor
from access.provision import main
from access.sessions import change_password, login
from tests.pg_support import clean_db, pg_database, pg_service  # noqa: F401

PASSWORD = "测试初始化使用密码-123"
NEW = "新密码-修改后不允许覆盖"
INIT = {
    "organization_id": "demo",
    "name": "示例",
    "boxes": ["sample_box"],
    "users": [
        {"username": "alice", "role": "org_admin", "password": PASSWORD},
        {"username": "operator", "role": "platform_admin", "password": PASSWORD},
    ],
}
KEY = {
    "organization_id": "demo",
    "name": "只读查询",
    "source": "agent",
    "boxes": ["sample_box"],
    "permissions": ["discover", "read"],
}


@pytest.fixture
def run(clean_db, monkeypatch, capsys, sample_box_registered):  # noqa: F811
    monkeypatch.setenv("BEEOS_DATABASE_URL", clean_db.url)
    monkeypatch.delenv("BEEOS_BOX_ORGANIZATIONS", raising=False)

    def invoke(command, request, *, ok=True):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
        code = main([command])
        out, err = capsys.readouterr()
        assert PASSWORD not in out + err and NEW not in out + err
        if ok:
            assert code == 0, err
            return json.loads(out)
        assert code == 2 and not out and err
        return None

    return invoke


@pytest.fixture
def tasks(pg_service):  # noqa: F811
    results = []
    for i, source in enumerate(("human", "agent", "system")):
        state = pg_service.submit_direct(
            biz_source=source,
            biz_type="sample_case",
            biz_id=f"demo-{i}",
            task_type="sample_case",
            task_name="验收",
            task_content="验收",
            box_id="sample_box",
            box_task="handle_sample_request",
            payload={"sample_id": "S1", "kind": "generic"},
        )
        results.append(
            {"task_id": str(state["task"]["task_id"]), "biz_id": f"demo-{i}"}
        )
    return results


def test_init_without_boxes_creates_admin_but_cannot_issue_key(run, clean_db, monkeypatch):  # noqa: F811
    from bootstrap import registry

    monkeypatch.setattr(registry, "_entries", {})
    result = run("init", {**INIT, "boxes": []})
    assert result["created_users"] == ["alice", "operator"]
    assert login(clean_db, "operator", PASSWORD)[1]["role"] == "platform_admin"
    with clean_db.transaction() as conn:
        org = conn.execute("SELECT boxes FROM beeos_identity_organization").fetchone()
        assert org["boxes"] == []
    run("issue-key", {**KEY, "boxes": []}, ok=False)
    run("issue-key", KEY, ok=False)


def test_init_exact_tasks_no_overwrite(run, tasks, clean_db):  # noqa: F811
    config = {**INIT, "tasks": tasks[:2]}
    first = run("init", config)
    assert first["created_users"] == ["alice", "operator"]
    assert sorted(first["assigned_tasks"]) == sorted(t["task_id"] for t in tasks[:2])
    assert login(clean_db, "alice", PASSWORD)[1]["must_change_password"]
    _, admin = login(clean_db, "operator", PASSWORD)
    assert admin["must_change_password"] and admin["role"] == "platform_admin"
    change_password(clean_db, admin["user_id"], PASSWORD, NEW)
    assert run("init", config) == {
        "organization_id": "demo",
        "created_users": [],
        "assigned_tasks": [],
    }
    assert not login(clean_db, "operator", NEW)[1]["must_change_password"]
    with clean_db.transaction() as conn:
        rows = conn.execute("SELECT * FROM beeos_task ORDER BY biz_id").fetchall()
        assert [
            (t["organization_id"], t["biz_source"], t["creator_type"], t["creator_id"])
            for t in rows
        ] == [
            ("demo", "human", "user", None),
            ("demo", "agent", "agent", None),
            (None, "system", None, None),
        ]
        assert all(t["task_status"] == "completed" for t in rows)
        assert (
            conn.execute(
                "SELECT count(*) FROM beeos_task_fulfillment_order"
            ).fetchone()["count"]
            == 3
        )
    run("init", {**config, "users": [{**INIT["users"][0], "role": "member"}]}, ok=False)


def test_conflict_rolls_back_accounts_and_assignments(run, tasks, clean_db):  # noqa: F811
    run(
        "init",
        {**INIT, "tasks": [tasks[0], {**tasks[1], "biz_id": "mismatch"}]},
        ok=False,
    )
    run(
        "init",
        {
            **INIT,
            "tasks": tasks,
            "users": [INIT["users"][0], {**INIT["users"][1], "password": "weak"}],
        },
        ok=False,
    )
    with clean_db.transaction() as conn:
        assert not conn.execute(
            "SELECT 1 FROM beeos_task WHERE organization_id IS NOT NULL"
        ).fetchone()
        assert not conn.execute("SELECT 1 FROM beeos_identity_user").fetchone()
        assert not conn.execute("SELECT 1 FROM beeos_identity_organization").fetchone()
        conn.execute(
            "UPDATE beeos_task_item SET beebox_id='other' WHERE task_id=%s",
            (tasks[1]["task_id"],),
        )
    run("init", {**INIT, "tasks": tasks}, ok=False)
    run("init", {**INIT, "tasks": [tasks[0]]})
    run(
        "init",
        {
            **INIT,
            "organization_id": "another",
            "tasks": [tasks[0]],
            "users": [{**INIT["users"][0], "username": "third"}],
        },
        ok=False,
    )
    run("init", {**INIT, "users": [{**INIT["users"][0], "role": PASSWORD}]}, ok=False)


def test_machine_key_scope_and_revocation(
    run, clean_db, restricted_box_registered, monkeypatch  # noqa: F811
):
    monkeypatch.setenv("BEEOS_BOX_ORGANIZATIONS", '{"sample_box":"other"}')
    run("init", INIT, ok=False)
    monkeypatch.setenv("BEEOS_BOX_ORGANIZATIONS", '{"sample_box":"demo"}')
    run("init", INIT)
    for invalid in (
        {"permissions": ["inspect"]},
        {"permissions": ["decide"]},
        {"boxes": ["*"]},
        {"boxes": [restricted_box_registered]},
        {"boxes": []},
        {"organization_id": "other"},
    ):
        run("issue-key", {**KEY, **invalid}, ok=False)
    issued = run("issue-key", KEY)
    assert issued["token"].startswith("bee_")
    with clean_db.transaction() as conn:
        row = conn.execute("SELECT * FROM beeos_identity_api_key").fetchone()
        assert (
            row["token_sha256"] == hashlib.sha256(issued["token"].encode()).hexdigest()
        )
    principal = machine_actor(clean_db, issued["token"])
    assert principal.boxes == {"sample_box"} and principal.organization == "demo"
    revoke = {"organization_id": "demo", "key_id": issued["key_id"]}
    run("revoke-key", {**revoke, "organization_id": "other"}, ok=False)
    assert machine_actor(clean_db, issued["token"]) == principal
    assert run("revoke-key", revoke)["revoked"]
    with pytest.raises(AccessError):
        machine_actor(clean_db, issued["token"])
