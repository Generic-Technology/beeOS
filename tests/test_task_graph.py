"""tests.test_task_graph - 任务的 task_item 图：拆解受理、就绪开单与盒间接力

盯四件事：
1. 一次受理多个子项：`pre_item` 串依赖，只有无前置的子项随受理开单；
2. 依赖闸：`pre_item` 未全部验收通过的子项不许开单、也不许开跑；
3. 自动推进：上游验收通过后同事务把下游就绪子项开单，全部完成后任务才 completed；
4. 盒间接力：`handoff` 按目标盒子自己声明的 `ref:` 形状，把上游子项的已验收
   产出接进下游投料（新持久化路径里的 `assemble_handoff`）。
"""

from __future__ import annotations

import json

import pytest

from kanban.trigger import resolve_box_binding
from runtime.persistence import ContentAddressedStore, IntakeError, StateConflict
from runtime.service import RuntimeService
from tests.pg_support import clean_db, pg_database, requires_pg  # noqa: F401


pytestmark = [requires_pg, pytest.mark.usefixtures("trusted_local_access")]

BOX_ID = "sample_box"
BOX_TASK = "handle_sample_request"
SAMPLE_PAYLOAD = {"sample_id": "S1", "kind": "generic"}


@pytest.fixture()
def service(clean_db, sample_box_registered, tmp_path):
    store = ContentAddressedStore(tmp_path / "cas")
    return RuntimeService(clean_db, resolve_box_binding, store)


def _request(biz_id: str = "G1", **over):
    kwargs = dict(
        biz_source="human",
        biz_type="sample_graph",
        biz_id=biz_id,
        task_type="sample_graph",
        task_name="拆解样例任务",
        task_content="两项交付：先 up 后 down",
    )
    kwargs.update(over)
    return kwargs


def _items(*, handoff: bool = False, execute: bool = True):
    down = {
        "item_key": "down",
        "box_id": BOX_ID,
        "box_task": BOX_TASK,
        "payload": dict(SAMPLE_PAYLOAD),
        "pre_item": ["up"],
    }
    if handoff:
        down["handoff"] = {"prior": "up"}
    return [
        {
            "item_key": "up",
            "box_id": BOX_ID,
            "box_task": BOX_TASK,
            "payload": dict(SAMPLE_PAYLOAD),
        },
        down,
    ]


def _order_for(detail, item_key: str):
    item = next(i for i in detail["items"] if i["item_key"] == item_key)
    orders = [o for o in detail["orders"] if o["task_item_id"] == item["task_item_id"]]
    return item, orders


def _run_ready(service: RuntimeService, task_id, limit: int = 20) -> None:
    """把当前所有 pending 履约单依次执行完（模拟入口的自动推进）"""
    for _ in range(limit):
        detail = service.get_task_detail(task_id)
        pending = [o for o in detail["orders"] if o["order_status"] == "pending"]
        if not pending:
            return
        for order in pending:
            service.execute_order(order["order_id"])
    raise AssertionError("就绪推进超过上限，疑似不收敛")


# ============================================================
# 拆解受理
# ============================================================


def test_runtime_submission_advances_ready_items_and_does_not_replay(service):
    fields = _request("G-submit", items=_items(handoff=True))
    first = service.submit_task(**fields)
    assert first["created"] is True
    assert first["task"]["task_status"] == "completed"
    assert len(first["orders"]) == 2
    assert all(order["order_status"] == "completed" for order in first["orders"])

    duplicate = service.submit_task(**fields)
    assert duplicate["created"] is False
    assert duplicate["orders"] == first["orders"]

    pending = service.submit_task(**_request("G-deferred", items=_items()), execute=False)
    assert len(pending["orders"]) == 1
    assert pending["orders"][0]["order_status"] == "pending"


def test_decompose_creates_all_items_but_orders_only_ready_ones(service):
    intake = service.intake_task(**_request(), items=_items())
    assert intake["created"] is True
    task = intake["task"]
    assert task["task_status"] == "decomposed"
    assert len(intake["items"]) == 2
    assert len(intake["orders"]) == 1

    detail = service.get_task_detail(task["task_id"])
    up, up_orders = _order_for(detail, "up")
    down, down_orders = _order_for(detail, "down")
    assert up["item_status"] == "pending"
    assert up["pre_item"] == []
    assert down["pre_item"] == [up["task_item_id"]]
    assert len(up_orders) == 1 and up_orders[0]["order_status"] == "pending"
    assert down_orders == [], "前置未完成的子项不许随受理开单"


def test_task_intake_is_idempotent_by_business_key(service):
    first = service.intake_task(**_request("G-dup"), items=_items())
    second = service.intake_task(
        **_request("G-dup", task_name="换了个名字也不修改"), items=_items(handoff=True)
    )
    assert second["created"] is False
    assert second["task"]["task_id"] == first["task"]["task_id"]
    assert second["task"]["task_name"] == "拆解样例任务"
    assert len(second["items"]) == 2
    assert len(second["orders"]) == 1


def test_graph_rejects_unknown_predecessor_self_reference_and_cycles(service):
    base = {
        "box_id": BOX_ID,
        "box_task": BOX_TASK,
        "payload": dict(SAMPLE_PAYLOAD),
    }
    with pytest.raises(IntakeError) as exc:
        service.intake_task(**_request(), items=[{
            "item_key": "a", **base, "pre_item": ["ghost"],
        }])
    assert "ghost" in str(exc.value)

    with pytest.raises(IntakeError):
        service.intake_task(**_request(), items=[{
            "item_key": "a", **base, "pre_item": ["a"],
        }])

    with pytest.raises(IntakeError) as exc:
        service.intake_task(**_request(), items=[
            {"item_key": "a", **base, "pre_item": ["b"]},
            {"item_key": "b", **base, "pre_item": ["a"]},
        ])
    assert "环" in str(exc.value)

    with pytest.raises(IntakeError):
        service.intake_task(**_request(), items=[
            {"item_key": "a", **base},
            {"item_key": "a", **base},
        ])


def test_graph_rejects_a_bad_item_key_or_empty_items(service):
    with pytest.raises(IntakeError):
        service.intake_task(**_request(), items=[])
    with pytest.raises(IntakeError):
        service.intake_task(**_request(), items=[
            {"item_key": "  ", "box_id": BOX_ID, "box_task": BOX_TASK,
             "payload": dict(SAMPLE_PAYLOAD)},
        ])


# ============================================================
# 就绪判定与自动推进
# ============================================================


def test_downstream_opens_only_after_upstream_is_accepted_and_task_completes_last(service):
    intake = service.intake_task(**_request("G-chain"), items=_items())
    task_id = intake["task"]["task_id"]
    _, up_orders = _order_for(service.get_task_detail(task_id), "up")

    state = service.execute_order(up_orders[0]["order_id"])
    assert state["item"]["item_status"] == "completed"
    assert state["order"]["order_status"] == "completed"
    # 还有子项没完成 → 任务不许提前 completion
    assert state["task"]["task_status"] == "fulfillment_in_progress"

    detail = service.get_task_detail(task_id)
    _, down_orders = _order_for(detail, "down")
    assert len(down_orders) == 1
    assert down_orders[0]["order_status"] == "pending", "上游通过后下游同事务开单"

    state = service.execute_order(down_orders[0]["order_id"])
    assert state["task"]["task_status"] == "completed"
    assert state["task"]["finished_at"] is not None


def test_advance_task_is_idempotent_and_never_duplicates_active_orders(service):
    intake = service.intake_task(**_request("G-adv"), items=_items())
    task_id = intake["task"]["task_id"]
    first = service.advance_task(task_id)
    second = service.advance_task(task_id)
    assert len(first["orders"]) == 1
    assert [o["order_id"] for o in second["orders"]] == [
        o["order_id"] for o in first["orders"]
    ]


def test_an_order_for_an_unready_item_cannot_execute(service):
    intake = service.intake_task(**_request("G-guard"), items=_items())
    task_id = intake["task"]["task_id"]
    detail = service.get_task_detail(task_id)
    down, _ = _order_for(detail, "down")
    # 绕开开单路径，直接给未就绪子项插一张履约单
    order = service.repository.insert_order({
        "order_id": __import__("uuid").uuid4(),
        "task_item_id": down["task_item_id"],
        "task_id": task_id,
        "beebox_id": BOX_ID,
        "beebox_version": 1,
        "beeline_id": "beeline_sample_v1",
        "beeline_version": 1,
        "order_ext_json": {"box_task": BOX_TASK},
    })
    with pytest.raises(StateConflict) as exc:
        service.execute_order(order["order_id"])
    assert "前置子项" in str(exc.value)


# ============================================================
# 盒间接力
# ============================================================


def test_handoff_fills_the_ref_field_from_the_upstream_item_artifact(service):
    intake = service.intake_task(
        **_request("G-handoff"), items=_items(handoff=True)
    )
    task_id = intake["task"]["task_id"]
    _run_ready(service, task_id)

    detail = service.get_task_detail(task_id)
    assert detail["task"]["task_status"] == "completed"
    up, up_orders = _order_for(detail, "up")
    down, down_orders = _order_for(detail, "down")
    assert up["item_status"] == "completed"
    assert down["item_status"] == "completed"
    assert down_orders[0]["order_status"] == "completed"

    upstream_results = service.repository.list_result_records(up_orders[0]["order_id"])
    artifact = next(r["result_content"] for r in upstream_results if r["result_type"] == "artifact")

    records = service.repository.list_process_records(down_orders[0]["order_id"])
    first_op = next(r for r in records if not r["op_id"].startswith("@"))
    assert first_op["input"].get("prior") == artifact, (
        "下游投料的 ref: 字段应该被上游子项的已验收产出填上"
    )


def test_handoff_declaration_must_be_a_ref_field_of_a_predecessor(service):
    items = _items()
    items[1]["handoff"] = {"sample_id": "up"}  # 不是 ref: 字段
    with pytest.raises(IntakeError):
        service.intake_task(**_request("G-h1"), items=items)

    items = _items(handoff=True)
    items[1]["pre_item"] = []  # 来源不再是前置子项
    with pytest.raises(IntakeError) as exc:
        service.intake_task(**_request("G-h2"), items=items)
    assert "pre_item" in str(exc.value)

    items = _items()
    items[1]["handoff"] = {"no_such_field": "up"}
    with pytest.raises(IntakeError):
        service.intake_task(**_request("G-h3"), items=items)


def test_a_manual_value_and_a_handoff_on_the_same_field_fails_the_order(service):
    items = _items(handoff=True)
    items[1]["payload"] = {
        "sample_id": "S1",
        "kind": "generic",
        "prior": {
            "sample_id": "S1",
            "sample_state": "resolved",
            "notified": True,
        },
    }
    intake = service.intake_task(**_request("G-conflict"), items=items)
    task_id = intake["task"]["task_id"]
    _run_ready(service, task_id)
    detail = service.get_task_detail(task_id)
    down, down_orders = _order_for(detail, "down")
    assert down["item_status"] == "failed"
    assert down_orders[0]["order_status"] == "failed"
    failure = down_orders[0]["order_ext_json"]["failure"]
    assert failure["code"] == "handoff_failed"


# ============================================================
# HTTP 入口
# ============================================================


def test_http_tasks_route_accepts_items_and_advance(
    clean_db, sample_box_registered, tmp_path, monkeypatch
):
    import socket
    import threading
    from http.client import HTTPConnection
    from http.server import ThreadingHTTPServer

    from kanban.web import KanbanRequestHandler
    service = RuntimeService(
        clean_db, resolve_box_binding, ContentAddressedStore(tmp_path / "cas")
    )
    monkeypatch.setattr(KanbanRequestHandler, "runtime_service", service, raising=False)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = ThreadingHTTPServer(("127.0.0.1", port), KanbanRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        body = json.dumps({
            "biz_source": "human",
            "biz_type": "sample_graph",
            "biz_id": "G-http",
            "task_type": "sample_graph",
            "task_name": "拆解样例任务",
            "task_content": "先 up 后 down",
            "items": _items(handoff=True),
        })
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST", "/api/tasks", body=body,
            headers={"Content-Type": "application/json"},
        )
        response = conn.getresponse()
        result = json.loads(response.read())
        assert response.status == 200
        assert result["created"] is True
        assert len(result["items"]) == 2
        assert result["task"]["task_status"] == "completed"
        assert {i["item_status"] for i in result["items"]} == {"completed"}

        task_id = result["task"]["task_id"]
        conn.request(
            "POST", f"/api/tasks/{task_id}/advance", body="{}",
            headers={"Content-Type": "application/json"},
        )
        response = conn.getresponse()
        advanced = json.loads(response.read())
        assert response.status == 200
        assert advanced["task"]["task_id"] == task_id
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
