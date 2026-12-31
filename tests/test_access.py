"""统一入口的真实 HTTP 请求，隔离数据库仅使用测试盒。"""

import asyncio
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from threading import Thread

import httpx
import pytest

from access.cli import main
from access.contract import ENDPOINTS, PERMISSIONS
from access.http import AccessRequestHandler
from access.identity import authenticate
from access.service import AccessService
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)

TOKEN = "test-token-owner"
BODY = {
    "biz_type": "sample_case",
    "biz_id": "case-01",
    "task_type": "sample_case",
    "task_name": "验收测试",
    "task_content": "测试任务",
    "box_id": "sample_box",
    "box_task": "handle_sample_request",
    "payload": {"sample_id": "S1", "kind": "generic"},
}


def credential(subject, perms=PERMISSIONS, **opts):
    return dict(
        subject=subject,
        source="agent",
        permissions=sorted(perms),
        boxes=["sample_box"],
        token_sha256=hashlib.sha256(("test-token-" + subject).encode()).hexdigest(),
        **opts,
    )


@pytest.fixture
def config(monkeypatch):
    rows = [
        credential("owner"),
        credential("other"),
        credential("read", ["read", "discover"], all_tasks=True),
        credential("post", ["submit", "read"]),
        credential("admin", all_tasks=True, historical=True),
        {**credential("hidden", all_tasks=True, historical=True), "boxes": []},
    ]
    monkeypatch.setenv("BEEOS_ACCESS_PRINCIPALS", json.dumps(rows))
    monkeypatch.setenv("BEEOS_ORGANIZATION", "test")
    monkeypatch.setenv("BEEOS_ACCESS_TOKEN", TOKEN)
    monkeypatch.delenv("BEEOS_TRUSTED_LOCAL", raising=False)


def headers(user):
    return {"Authorization": "Bearer test-token-" + user}


@contextmanager
def server(handler=AccessRequestHandler, service=None):
    class Handler(handler):
        runtime_service = service

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{httpd.server_port}",
                trust_env=False,
                headers=headers("owner"),
            ) as client:
                yield client
        finally:
            httpd.shutdown()
            thread.join()


def test_local_is_explicit_and_never_fallback_for_proxy_or_invalid_token(monkeypatch):
    monkeypatch.delenv("BEEOS_ACCESS_PRINCIPALS", raising=False)
    monkeypatch.delenv("BEEOS_TRUSTED_LOCAL", raising=False)
    with server() as api:
        api.headers.clear()
        url = "/api/v1/boxes"
        assert api.get(url).status_code == 401
        monkeypatch.setenv("BEEOS_TRUSTED_LOCAL", "1")
        assert api.get(url).status_code == 200
        for extra in [
            headers("bad"),
            {"X-Forwarded-For": "127.0.0.1"},
            {"Host": "example.org"},
            {"Origin": "https://example.org"},
        ]:
            assert api.get(url, headers=extra).status_code == 401


def test_cli_and_http_share_visibility_without_database(
    config, restricted_box_registered, monkeypatch, capsys
):
    monkeypatch.delenv("BEEOS_DATABASE_URL", raising=False)
    with server() as api:
        monkeypatch.setenv("BEEOS_API_URL", str(api.base_url))
        expected = api.get("/api/v1/boxes").json()
        assert len(expected["boxes"]) == 1
        assert api.get("/api/boxes").json() == expected
        assert api.get("/api/v1/boxes/health").status_code == 200
        assert api.get(f"/api/v1/boxes/{restricted_box_registered}").status_code == 404
        assert api.get("/api/v1/boxes", headers=headers("hidden")).json() == {
            "boxes": []
        }
        assert api.get("/api/data").status_code == 404
        assert main(["list_boxes"]) == 0
        assert json.loads(capsys.readouterr().out) == expected
        for path in ("/api/tasks", "/api/v1/tasks"):
            response = api.post(path, headers=headers("read"), json=BODY)
            assert response.status_code == 403
            assert response.headers["X-Request-ID"] == response.json()["request_id"]
            assert api.post(path, headers=headers("post"), json=BODY).status_code == 403
        assert (
            api.post("/api/v1/tasks", json={**BODY, "biz_source": "human"}).status_code
            == 400
        )
        assert api.post("/api/v1/tasks", json=[]).status_code == 400
        monkeypatch.setenv("BEEOS_ACCESS_PRINCIPALS", "broken")
        assert api.get("/api/v1/boxes").status_code == 503
        assert TOKEN not in capsys.readouterr().err


@requires_pg
def test_task_graph_and_legacy_aliases_scope_every_projection(config, pg_service):  # noqa: F811
    from kanban.web import KanbanRequestHandler

    with server(KanbanRequestHandler, pg_service) as api:
        args = {"json": BODY, "headers": {"Idempotency-Key": "case-01"}}
        assert api.post("/api/v1/tasks/check", json=BODY).json()["valid"]
        assert api.get("/api/data").json()["tasks"] == []
        first = api.post("/api/v1/tasks", **args)
        assert first.status_code == 200, first.text
        task = first.json()
        assert task["created"] and task["task_status"] == "completed"
        tid, oid = task["task_id"], task["orders"][0]["order_id"]
        assert task["items"][0]["task_item_id"] == task["orders"][0]["task_item_id"]
        assert api.post("/api/v1/tasks", **args).json() == {**task, "created": False}
        replay = api.post("/api/tasks", json={**BODY, "biz_source": "system"}).json()
        assert replay["task"]["biz_source"] == "agent"
        assert replay["order"]["order_id"] == oid
        assert "task_ext_json" not in replay["task"]
        assert "idempotency_key" not in replay["task"]
        assert "idempotency_key" not in api.get(f"/api/v1/orders/{oid}").json()["task"]
        assert (
            api.post(
                "/api/v1/tasks",
                headers=args["headers"],
                json={**BODY, "biz_id": "different"},
            ).status_code
            == 409
        )
        detail = api.get(f"/api/v1/tasks/{tid}").json()
        assert "idempotency_key" not in detail["task"]
        summary = detail["summary"]
        assert summary == {
            "state": "done",
            "item_counts": {"completed": 1},
            "order_counts": {"completed": 1},
        }
        report = api.get(f"/api/v1/orders/{oid}/report").json()
        assert report["acceptance_status"] == "accepted"
        assert report["allowed_actions"] == []
        assert report["acceptance_summary"]["applicable"] > 0
        assert report == api.get(f"/api/orders/{oid}/report").json()
        for actor in ("other", "hidden"):
            h = headers(actor)
            for path in (f"tasks/{tid}", f"orders/{oid}", f"orders/{oid}/report"):
                assert api.get("/api/v1/" + path, headers=h).status_code == 404
                assert api.get("/api/" + path, headers=h).status_code == 404
            assert (
                api.post(f"/api/tasks/{tid}/cancel", headers=h, json={}).status_code
                == 404
            )
            assert api.get("/api/data", headers=h).json()["tasks"] == []
        assert (
            api.get(
                "/api/v1/boxes/sample_box/artifacts", headers=headers("other")
            ).json()["count"]
            == 0
        )
        assert api.get("/api/v1/boxes/sample_box/artifacts").json()["count"] == 1
        assert api.get("/api/v1/boxes/sample_box/metrics").json()["metrics"]
        assert api.get("/api/workshop", headers=headers("read")).status_code == 403
        assert (
            api.get(f"/api/data?task_id={tid}").json()["task_filter"] == BODY["biz_id"]
        )


@requires_pg
def test_separate_submit_execution_and_history(config, pg_service):  # noqa: F811
    legacy = pg_service.submit_direct(**BODY, biz_source="human", execute=False)
    old_id = legacy["task"]["task_id"]
    with server(service=pg_service) as api:
        assert (
            api.get(f"/api/v1/tasks/{old_id}", headers=headers("read")).status_code
            == 404
        )
        assert (
            api.get(f"/api/v1/tasks/{old_id}", headers=headers("admin")).status_code
            == 200
        )
        req = {**BODY, "execute": False}
        task = api.post("/api/v1/tasks", headers=headers("post"), json=req).json()
        oid = task["orders"][0]["order_id"]
        assert task["orders"][0]["order_status"] == "pending"
        path = f"/api/v1/orders/{oid}"
        assert not api.get(path + "/report", headers=headers("post")).json()[
            "allowed_actions"
        ]
        assert api.post(path + "/execute", headers=headers("post")).status_code == 403
        assert api.post(path + "/execute", headers=headers("admin")).status_code == 200
        assert (
            api.get(path + "/report", headers=headers("post")).json()["status"]
            == "completed"
        )


@requires_pg
def test_mixed_graph_restricted_by_every_item_and_biz_id_is_not_unique(
    config, pg_service  # noqa: F811
):
    from kanban.read_model import build_dashboard

    owner = AccessService(authenticate("Bearer " + TOKEN), service=pg_service)
    item = {k: BODY[k] for k in ("box_id", "box_task", "payload")}
    request = {k: v for k, v in BODY.items() if k not in item}
    request.update(
        items=[{**item, "item_key": "a"}, {**item, "item_key": "b", "pre_item": ["a"]}],
        execute=False,
    )
    assert owner.call("check_intake", body=request)["valid"]
    task = owner.call("submit_task", body=request)
    assert len(task["items"]) == 2
    owner.call("submit_task", body={**BODY, "biz_type": "case_two"})
    assert owner.view(build_dashboard, task_ref="case-01")["task_filter"] is None
    resolved = owner.view(build_dashboard, task_ref="case-01", task_kind="case_two")
    assert resolved["task_filter"] == "case-01"
    with pg_service.database.transaction() as conn:
        conn.execute(
            "UPDATE beeos_task_item SET beebox_id = 'restricted' "
            "WHERE task_id = %s AND item_key = 'b'",
            (task["task_id"],),
        )
    assert owner.reader.get_order_record(task["orders"][0]["order_id"]) is None
    assert len(owner.reader.list_tasks()) == 1


def test_stdio_agent_calls_same_authenticated_http(config, sample_box_registered):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def exercise(root, expected):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "access.mcp"],
            env={
                "BEEOS_API_URL": root,
                "BEEOS_ACCESS_TOKEN": TOKEN,
                "PYTHONPATH": os.getenv("PYTHONPATH", ""),
            },
        )
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            assert {t.name for t in (await session.list_tools()).tools} == set(
                ENDPOINTS
            )
            result = await session.call_tool("list_boxes", {})
            assert not result.isError
            assert result.structuredContent == expected

    with server() as api:
        asyncio.run(exercise(str(api.base_url), api.get("/api/v1/boxes").json()))
