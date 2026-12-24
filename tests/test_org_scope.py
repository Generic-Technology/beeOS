"""组织、创建人与历史数据的受理和查询边界。"""

import pytest

from runtime.persistence import IntakeError, RuntimeReadModel, StateConflict
from runtime.persistence.visibility import TaskScope
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)
from tests.test_intake_access import DIRECT, TASK

pytestmark = requires_pg

OWNER = {"organization_id": "A", "creator_type": "user", "creator_id": "alice"}
SCOPE = "A:alice:submit_task"


@pytest.fixture
def service(pg_service):  # noqa: F811
    with pg_service.database.transaction() as conn:
        conn.execute(
            "INSERT INTO beeos_organization (organization_id, name) VALUES ('A','甲'), ('B','乙')"
        )
    return pg_service


def _reader(service, **scope):
    return RuntimeReadModel(
        service.database, service.artifact_store, scope=TaskScope(**scope)
    )


@pytest.mark.parametrize("plan", [False, True])
def test_org_keys_and_order_reports(service, plan):
    submit = service.submit_task if plan else service.submit_direct
    fields = {"items": [{"item_key": "one", **DIRECT}]} if plan else DIRECT
    request = {
        **TASK,
        **fields,
        **OWNER,
        "request_scope": SCOPE,
        "idempotency_key": "shared",
        "execute": False,
    }
    first = submit(**request)
    assert first["created"]
    assert not submit(**request)["created"]
    # 即使请求作用域字符串相同，两个组织也必须各有一份任务和幂等记录。
    second = submit(**{**request, "organization_id": "B"})
    assert second["created"]
    assert first["task"]["idempotency_key"] and second["task"]["idempotency_key"]
    assert first["task"]["idempotency_key"] != second["task"]["idempotency_key"]
    for key, value in (("creator_id", "bob"), ("creator_type", "agent")):
        with pytest.raises(StateConflict):
            submit(**{**request, key: value})
    db = service.database
    assert len(_reader(service).list_tasks()) == 2
    reader = _reader(service, organization="A", request_scope=SCOPE)
    [task] = reader.list_tasks()
    assert task["task_id"] == str(first["task"]["task_id"])
    [order] = reader.list_order_records()
    assert order["task_id"] == task["task_id"]
    for row in (task, order, reader.get_order_record(order["order_id"])):
        assert OWNER.items() <= row.items()
    assert reader.scope.contains(db, "task", task["task_id"])
    assert reader.scope.contains(db, "item", order["task_item_id"])
    assert reader.scope.contains(db, "order", order["order_id"])
    assert not reader.scope.contains(db, "task", second["task"]["task_id"])
    for scope in (
        {"organization": "B", "legacy": True, "historical": True},
        {"organization": "A", "request_scope": "A:bob:submit_task"},
        {"organization": "A", "boxes": frozenset()},
    ):
        other = _reader(service, **scope)
        assert other.get_order_record(order["order_id"]) is None
        assert not other.scope.contains(db, "item", order["task_item_id"])
        assert not other.scope.contains(db, "order", order["order_id"])


def test_legacy_scope_requires_explicit_opt_in(service):
    bare = service.intake_direct(**TASK, **DIRECT)
    tagged = service.intake_direct(
        **{**TASK, **DIRECT, "biz_id": "T"}, request_scope=SCOPE
    )
    fresh = service.intake_direct(**TASK, **DIRECT, **OWNER, request_scope=SCOPE)
    assert bare["created"] and tagged["created"] and fresh["created"]
    assert len(_reader(service, organization="A", historical=True).list_tasks()) == 1
    assert not _reader(service, organization="B", legacy=True).list_tasks()
    assert len(_reader(service, organization="A", legacy=True).list_tasks()) == 2
    assert (
        len(
            _reader(
                service, organization="A", legacy=True, historical=True
            ).list_tasks()
        )
        == 3
    )
    assert not _reader(
        service,
        organization="A",
        request_scope="A:bob:submit_task",
        legacy=True,
        historical=True,
    ).list_tasks()
    repo = service.repository
    key = (TASK["biz_source"], TASK["biz_type"], TASK["biz_id"])
    assert repo.find_intake_bundle(*key)["task"] == bare["task"]
    assert repo.find_intake_bundle(*key, organization_id="A")["task"] == fresh["task"]
    assert repo.find_intake_bundle(*key, organization_id="B") is None


def test_retry_key_stays_bound_after_assigning_organization(service):
    request = {**TASK, **DIRECT, "request_scope": SCOPE, "idempotency_key": "first"}
    original = service.intake_direct(**request)
    with service.database.transaction() as conn:
        conn.execute(
            "UPDATE beeos_task SET organization_id='A', creator_type='user', creator_id='alice' "
            "WHERE task_id=%s",
            (original["task"]["task_id"],),
        )
    with pytest.raises(StateConflict):
        service.intake_direct(**{**request, **OWNER, "biz_id": "different"})
    retry = service.intake_direct(**request, **OWNER)
    assert not retry["created"]
    assert retry["task"]["task_id"] == original["task"]["task_id"]
    assert retry["task"]["idempotency_key"] == original["task"]["idempotency_key"]


def test_internal_call_cannot_replay_another_creator(service):
    service.intake_direct(**TASK, **DIRECT, **OWNER)
    with pytest.raises(StateConflict):
        service.intake_direct(**TASK, **DIRECT, organization_id="A")
    with pytest.raises(IntakeError):
        service.intake_direct(**TASK, **DIRECT, creator_type="invalid")
