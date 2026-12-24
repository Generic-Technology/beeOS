"""外部接入复用 Runtime 的预检、受理与幂等规则。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from bootstrap import resolve_box_binding
from runtime.persistence import Database, IntakeError, StateConflict
from runtime.service import RuntimeService
from runtime.support.resources import RuntimeResources
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)

SCOPE = "default:bot:submit_task"
TASK = {
    "biz_source": "agent",
    "biz_type": "sample_case",
    "biz_id": "API1",
    "task_type": "sample_case",
    "task_name": "接入测试",
    "task_content": "处理样例请求",
}
DIRECT = {
    "box_id": "sample_box",
    "box_task": "handle_sample_request",
    "payload": {"sample_id": "S1", "kind": "generic"},
}


def _unexpected(*args, **kwargs):
    pytest.fail("预检或重投时发生了意外操作")


@pytest.fixture()
def offline_service(sample_box_registered, monkeypatch):
    monkeypatch.setattr(Database, "connect", _unexpected)
    monkeypatch.setattr(RuntimeResources, "pack", _unexpected)
    monkeypatch.setattr(RuntimeService, "execute_order", _unexpected)
    return RuntimeService(Database("unused"), resolve_box_binding)


def test_check_intake_no_db_cas_or_execution(offline_service):
    direct = {**DIRECT, "payload": {"sample_id": "x" * 70000, "kind": "generic"}}
    summary = offline_service.check_intake(**TASK, **direct)
    assert summary["valid"] is True
    assert summary["items"][0]["item_key"] == "default"
    assert summary["items"][0]["beebox_version"] == 1
    assert "sample_id" not in json.dumps(summary)
    items = [
        {**DIRECT, "item_key": "up"},
        {**DIRECT, "item_key": "down", "pre_item": ["up"], "handoff": {"prior": "up"}},
    ]
    plan = offline_service.check_intake(**TASK, items=items)
    assert [i["ready"] for i in plan["items"]] == [True, False]
    items[0]["pre_item"] = ["down"]
    for call in (offline_service.check_intake, offline_service.intake_task):
        with pytest.raises(IntakeError, match="环"):
            call(**TASK, items=items)


@pytest.mark.parametrize(
    "changes",
    [
        {"payload": {}},
        {"beeline_version": 99},
        {"beebox_version": True},
        {"expected_result": {"kind": "cas", "sha256": "a" * 64}},
    ],
)
def test_preflight_and_actual_intake_use_same_validation(offline_service, changes):
    request = {**TASK, **DIRECT, **changes}
    with pytest.raises(IntakeError) as checked:
        offline_service.check_intake(**request)
    with pytest.raises(IntakeError) as submitted:
        offline_service.intake_direct(**request)
    assert checked.value.args == submitted.value.args


@requires_pg
def test_replay_after_box_change_never_runs_again(pg_service, monkeypatch):  # noqa: F811
    request = {**TASK, **DIRECT, "request_scope": SCOPE, "idempotency_key": "first"}
    first = pg_service.submit_direct(**request)
    assert first["created"]
    assert first["task"]["task_ext_json"]["request_scope"] == SCOPE
    digest = first["task"]["idempotency_key"]
    assert len(digest) == 64 and digest != request["idempotency_key"]
    monkeypatch.setattr(RuntimeResources, "pack", _unexpected)
    monkeypatch.setattr(RuntimeService, "execute_order", _unexpected)
    retry = RuntimeService(pg_service.database, _unexpected)
    replay = retry.submit_direct(
        **{**request, "payload": {"kind": "generic", "sample_id": "S1"}}
    )
    assert not replay["created"]
    assert replay["order"]["order_id"] == first["order"]["order_id"]
    same = retry.submit_task(
        **TASK,
        items=[{**DIRECT, "item_key": "default"}],
        request_scope=SCOPE,
        idempotency_key="alias",
    )
    assert not same["created"]
    assert same["task"]["task_id"] == first["task"]["task_id"]
    assert same["task"]["idempotency_key"] == digest
    with pg_service.database.transaction() as conn:
        keys = conn.execute(
            "SELECT key_digest FROM beeos_intake_request WHERE task_id = %s",
            (first["task"]["task_id"],),
        ).fetchall()
        assert len(keys) == 2 and {"key_digest": digest} in keys
    for change in (
        {"biz_id": "API2"},
        {"biz_id": "API2", "idempotency_key": "alias"},
        {"box_id": "another_box"},
        {"box_task": "another_task"},
        {"beebox_version": 1},
        {"beeline_version": 7},
        {"payload": {"sample_id": "OTHER", "kind": "generic"}},
    ):
        with pytest.raises(StateConflict):
            retry.submit_direct(**{**request, **change})


@requires_pg
def test_first_explicit_key_on_retry_is_kept(pg_service):  # noqa: F811
    request = {**TASK, **DIRECT, "request_scope": SCOPE}
    first = pg_service.intake_direct(**request)["task"]
    assert first["idempotency_key"] is None
    retry = pg_service.intake_direct(**request, idempotency_key="first")
    assert not retry["created"] and retry["task"]["idempotency_key"]
    later = pg_service.intake_direct(**request, idempotency_key="other")
    assert later["task"] == retry["task"]
    assert {**first, "idempotency_key": retry["task"]["idempotency_key"]} == retry["task"]


@requires_pg
def test_concurrent_first_keys_do_not_overwrite_one_another(pg_service, monkeypatch):  # noqa: F811
    request = {**TASK, "items": [{**DIRECT, "item_key": "default"}], "request_scope": SCOPE}
    first = pg_service.intake_task(**request)["task"]
    barrier = Barrier(2)
    replay = pg_service.repository._replay_intake

    def replay_together(*args):
        barrier.wait(timeout=10)
        return replay(*args)

    monkeypatch.setattr(pg_service.repository, "_replay_intake", replay_together)

    def retry(key):
        return pg_service.intake_task(**request, idempotency_key=key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(retry, ["key-1", "key-2"]))
    saved = pg_service.repository.get_task(first["task_id"])
    assert saved["idempotency_key"]
    assert all(not result["created"] and result["task"] == saved for result in results)
    with pg_service.database.transaction() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM beeos_intake_request WHERE task_id = %s",
            (first["task_id"],),
        ).fetchone()["n"] == 2


@requires_pg
def test_concurrent_new_task_and_first_key_on_retry(pg_service, monkeypatch):  # noqa: F811
    # 两个请求在首次查询时都看不到幂等键，一边补绑已有任务，一边创建另一笔任务。
    request = {**TASK, **DIRECT, "request_scope": SCOPE}
    pg_service.intake_direct(**request)
    barrier = Barrier(2)
    repo = pg_service.repository
    replay, accept = repo._replay_intake, repo.accept_task

    def replay_after_lookup(*args):
        barrier.wait(timeout=10)
        return replay(*args)

    def accept_after_lookup(**kwargs):
        barrier.wait(timeout=10)
        return accept(**kwargs)

    monkeypatch.setattr(repo, "_replay_intake", replay_after_lookup)
    monkeypatch.setattr(repo, "accept_task", accept_after_lookup)

    def submit(biz_id):
        try:
            return pg_service.intake_direct(
                **{**request, "biz_id": biz_id}, idempotency_key="race"
            )["task"]["task_id"]
        except StateConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ["API1", "API2"]))
    [winner] = [task_id for task_id in results if task_id is not None]
    with pg_service.database.transaction() as conn:
        assert conn.execute(
            "SELECT t.task_id FROM beeos_task t JOIN beeos_intake_request r USING (task_id) "
            "WHERE t.idempotency_key = r.key_digest"
        ).fetchall() == [{"task_id": winner}]


@requires_pg
def test_task_key_alone_detects_conflict_before_box_lookup(pg_service):  # noqa: F811
    request = {**TASK, **DIRECT, "request_scope": SCOPE, "idempotency_key": "first"}
    first = pg_service.intake_direct(**request)["task"]
    with pg_service.database.transaction() as conn:
        conn.execute("DELETE FROM beeos_intake_request WHERE task_id = %s", (first["task_id"],))
    retry = RuntimeService(pg_service.database, _unexpected)
    with pytest.raises(StateConflict):
        retry.intake_direct(**{**request, "biz_id": "API2"})
    assert not retry.intake_direct(**request)["created"]


@requires_pg
def test_default_business_key_and_unknown_owner(pg_service):  # noqa: F811
    request = {**TASK, **DIRECT, "request_scope": SCOPE}
    assert pg_service.intake_direct(**request)["created"]
    assert not pg_service.intake_direct(**request)["created"]
    for change in (
        {"task_content": "变更"},
        {"request_scope": "default:other:submit_task"},
    ):
        with pytest.raises(StateConflict):
            pg_service.intake_direct(**{**request, **change})
    legacy = {**TASK, **DIRECT, "biz_id": "legacy"}
    assert pg_service.intake_direct(**legacy)["created"]
    assert not pg_service.intake_direct(**{**legacy, "task_name": "内部重投"})[
        "created"
    ]
    with pytest.raises(StateConflict):
        pg_service.intake_direct(**legacy, request_scope=SCOPE)
    with pytest.raises(IntakeError):
        pg_service.intake_direct(**legacy, idempotency_key="unscoped")


@requires_pg
def test_explicit_key_is_local_to_scope(pg_service):  # noqa: F811
    request = {**TASK, **DIRECT, "idempotency_key": "shared"}
    assert pg_service.intake_direct(**request, request_scope=SCOPE)["created"]
    other = {**request, "request_scope": "default:other:submit_task"}
    with pytest.raises(StateConflict):
        pg_service.intake_direct(**other)
    other["biz_id"] = "API2"
    assert pg_service.intake_direct(**other)["created"]


@requires_pg
@pytest.mark.parametrize("second_id", ["API1", "API2"])
def test_concurrent_claim_creates_one_task_and_one_order(
    pg_service, monkeypatch, second_id  # noqa: F811
):
    # 两次首查都未命中，强制走事务中的唯一约束和冲突分支。
    barrier = Barrier(2)
    lookup = pg_service.repository.replay_intake

    def replay(*args, **kwargs):
        result = lookup(*args, **kwargs)
        barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(pg_service.repository, "replay_intake", replay)
    executions = []
    execute = pg_service.execute_order

    def execute_once(order_id):
        executions.append(order_id)
        return execute(order_id)

    monkeypatch.setattr(pg_service, "execute_order", execute_once)

    def submit(biz_id):
        request = {**TASK, **DIRECT, "biz_id": biz_id}
        try:
            return pg_service.submit_direct(
                **request, request_scope=SCOPE, idempotency_key="race"
            )
        except StateConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ["API1", second_id]))
    assert len(executions) == 1
    assert sum(r is not None and r["created"] for r in results) == 1
    if second_id == "API1":
        assert results[0]["order"]["order_id"] == results[1]["order"]["order_id"]
    else:
        assert results.count(None) == 1
    with pg_service.database.transaction() as conn:
        for table in (
            "beeos_task",
            "beeos_task_item",
            "beeos_task_fulfillment_order",
            "beeos_intake_request",
        ):
            assert (
                conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] == 1
            )
