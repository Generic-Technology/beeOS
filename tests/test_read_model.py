"""tests.test_read_model - PostgreSQL 五张表的看板只读查询层

盯四件事：
1. 履约单 → 看板记录：状态、验收结论、产出、操作轨迹都从五张表还原；
2. 看板载荷（/api/data）：任务来自 `beeos_task`，每盒统计来自履约单，
   按任务 / 盒子过滤与骨架盒排除规则保持原口径；
3. 只读 HTTP 接口（/api/data、/api/orders/{order_id}/report、/api/boxes/{id}/artifacts）
   与体检台指标读数（/api/workshop）改从五张表读；
4. 没配数据库时明确 503，不静默退回旧 JSONL 或空看板。
"""

from __future__ import annotations

import json
import threading
import time
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from kanban.read_model import build_dashboard
from kanban.trigger import resolve_box_binding
from runtime.persistence import ContentAddressedStore, RuntimeReadModel
from runtime.service import RuntimeService
from tests.pg_support import clean_db, pg_database, requires_pg  # noqa: F401


pytestmark = [requires_pg, pytest.mark.usefixtures("trusted_local_access")]

BOX_ID = "sample_box"
BOX_TASK = "handle_sample_request"


@pytest.fixture(autouse=True)
def _isolate_box_registries(monkeypatch):
    """本模块只看夹具盒的统计，测试完成后自动还原默认注册表。"""
    from bootstrap import registry

    monkeypatch.setattr(registry, "_entries", {})


@pytest.fixture()
def service(clean_db, sample_box_registered, tmp_path):
    store = ContentAddressedStore(tmp_path / "cas")
    return RuntimeService(clean_db, resolve_box_binding, store)


@pytest.fixture()
def read_model(service):
    return RuntimeReadModel(service.database, service.artifact_store)


def _intake(
    service: RuntimeService,
    biz_id: str,
    *,
    sample_id: str = "S1",
    biz_type: str = "sample_batch",
    box_id: str = BOX_ID,
    task_name: str | None = None,
    execute: bool = True,
):
    from kanban.trigger import trigger_task_direct

    return trigger_task_direct(
        biz_source="human",
        biz_type=biz_type,
        biz_id=biz_id,
        task_type="sample_job",
        task_name=task_name or f"任务 {biz_id}",
        task_content="看板读层测试",
        box_id=box_id,
        box_task=BOX_TASK,
        payload={"sample_id": sample_id, "kind": "generic"},
        execute=execute,
        service=service,
    )


def _runner_with_notified(value: bool):
    from runtime.execution.runner import HandlerRunner
    from tests.fixtures.sample_box.runner import SAMPLE_HANDLERS

    def _notify(input_data):
        return {
            "sample_id": input_data.get("sample_id", "unknown"),
            "sample_state": input_data.get("sample_state", "resolved"),
            "notified": value,
            "steps": list(input_data.get("steps", [])) + ["notify"],
        }

    return HandlerRunner(
        {**SAMPLE_HANDLERS, "sample_notify": _notify}, owner="sample_box"
    )


def _rejected_intake(service: RuntimeService, monkeypatch, biz_id: str, sample_id: str):
    from dataclasses import replace

    from bootstrap import registry

    with monkeypatch.context() as patch:
        patch.setitem(
            registry._entries, BOX_ID, replace(registry[BOX_ID], runner=_runner_with_notified(False))
        )
        return _intake(service, biz_id, sample_id=sample_id)


def _run_ready_chain(service: RuntimeService, task_id, limit: int = 20):
    from runtime.service import to_jsonable

    for _ in range(limit):
        detail = to_jsonable(service.get_task_detail(task_id))
        pending = [
            o for o in detail["orders"] if o["order_status"] == "pending"
        ]
        if not pending:
            return detail
        for order in pending:
            service.execute_order(order["order_id"])
    raise AssertionError("就绪推进超过上限，疑似不收敛")


def _decomposed_task(service: RuntimeService, biz_id: str, *, execute: bool = True):
    intake = service.intake_task(
        biz_source="human",
        biz_type="sample_graph",
        biz_id=biz_id,
        task_type="sample_graph",
        task_name=f"拆解任务 {biz_id}",
        task_content="先 up 后 down",
        items=[
            {
                "item_key": "up",
                "box_id": BOX_ID,
                "box_task": BOX_TASK,
                "payload": {"sample_id": "S1", "kind": "generic"},
            },
            {
                "item_key": "down",
                "box_id": BOX_ID,
                "box_task": BOX_TASK,
                "payload": {"sample_id": "S2", "kind": "generic"},
                "pre_item": ["up"],
            },
        ],
    )
    task_id = intake["task"]["task_id"]
    if execute:
        _run_ready_chain(service, task_id)
    return str(task_id)


# ============================================================
# 履约记录从五张表还原
# ============================================================


def test_order_record_is_reconstructed_from_the_five_tables(service, read_model):
    result = _intake(service, "RM-1", sample_id="S1")
    order_id = result["order"]["order_id"]

    record = read_model.get_order_record(order_id)
    assert record is not None
    assert record["order_id"] == str(order_id)
    assert record["box_id"] == BOX_ID
    assert record["status"] == "completed"
    assert record["acceptance_status"] == "accepted"
    assert record["intent"] == BOX_TASK
    assert record["originator"] == "human"
    assert record["subject_ref"] == "RM-1"
    assert record["subject_kind"] == "sample_batch"
    assert record["task_id"] == str(result["task"]["task_id"])
    assert record["item_key"] == "default"

    assert [op["op_id"] for op in record["op_trace"]] == [
        "sample_classify",
        "sample_resolve",
        "sample_notify",
    ]
    assert all(op["status"] == "succeeded" for op in record["op_trace"])
    assert record["op_count"] == 3
    # 3 次 beeline op 尝试 + @finalize_output + @acceptance
    assert record["process_count"] == 5
    assert record["attempt_count"] == 3
    assert record["exception_count"] == 0

    assert record["artifact"]["sample_id"] == "S1"
    assert record["artifact"]["sample_state"] == "resolved"
    assert record["artifact"]["notified"] is True
    assert record["artifact_truncated"] is False
    assert record["artifact_view"] == "generic"

    detail = {row["metric"]: row for row in record["acceptance_detail"]}
    assert set(detail) == {"sample_state", "notified"}
    assert all(row["passed"] for row in detail.values())
    assert record["observed"]["sample_state"] == "resolved"
    assert "plugin_trace" not in record, "五张表不记录插件轨迹——缺键表示未记录"


def test_rejected_order_keeps_rejection_evidence(service, read_model, monkeypatch):
    result = _rejected_intake(service, monkeypatch, "RM-REJ", "S-REJ")
    record = read_model.get_order_record(result["order"]["order_id"])
    assert record is not None
    assert record["status"] == "rejected"
    assert record["acceptance_status"] == "rejected"
    assert record["rejection_class"]
    assert record["error_kind"]
    assert "notified" in record["error_reason"]
    failed = {
        row["metric"]: row
        for row in record["acceptance_detail"]
        if not row["passed"]
    }
    assert "notified" in failed


def test_artifacts_listing_and_accepted_only(service, read_model, monkeypatch):
    accepted = _intake(service, "RM-A1", sample_id="S-A1")
    time.sleep(0.01)
    rejected = _rejected_intake(service, monkeypatch, "RM-A2", "S-A2")

    rows = read_model.list_artifacts(BOX_ID, limit=10)
    assert [r["order_id"] for r in rows] == [
        str(rejected["order"]["order_id"]),
        str(accepted["order"]["order_id"]),
    ], "最近的在前面"
    assert [r["acceptance_status"] for r in rows] == ["rejected", "accepted"]

    only_accepted = read_model.list_artifacts(BOX_ID, limit=10, accepted_only=True)
    assert [r["order_id"] for r in only_accepted] == [
        str(accepted["order"]["order_id"])
    ]
    assert len(read_model.list_artifacts(BOX_ID, limit=1)) == 1
    assert read_model.list_artifacts("no_such_box") == []


# ============================================================
# 看板载荷（原 /api/data 口径）
# ============================================================


def test_dashboard_tasks_and_box_stats_come_from_the_five_tables(
    service, read_model
):
    task_id = _decomposed_task(service, "RM-T1")
    _intake(service, "RM-T0", sample_id="S0", execute=False)

    tasks = read_model.list_tasks()
    by_biz = {t["biz_id"]: t for t in tasks}
    assert by_biz["RM-T1"]["task_status"] == "completed"
    assert [i["item_key"] for i in by_biz["RM-T1"]["items"]] == ["up", "down"]
    down = by_biz["RM-T1"]["items"][1]
    assert down["pre_item"] == ["up"]
    assert len(by_biz["RM-T1"]["orders"]) == 2

    data = build_dashboard(read_model)
    tasks_by_ref = {t["ref"]: t for t in data["tasks"]}
    assert set(tasks_by_ref) == {"RM-T1", "RM-T0"}
    decomposed = tasks_by_ref["RM-T1"]
    assert decomposed["task_id"] == task_id
    assert decomposed["kind"] == "sample_graph"
    assert decomposed["label"] == "拆解任务 RM-T1"
    assert decomposed["state"] == "done"
    assert decomposed["order_count"] == 2
    assert len(decomposed["boxes"]) == 1
    box_row = decomposed["boxes"][0]
    assert box_row["box_id"] == BOX_ID
    assert box_row["status"] == "completed"
    assert box_row["acceptance_status"] == "accepted"
    assert box_row["order_count"] == 2
    assert [i["item_key"] for i in decomposed["items"]] == ["up", "down"]

    latest = [i["latest_order"] for i in decomposed["items"]]
    assert [r["item_key"] for r in latest] == ["up", "down"]
    assert len({r["order_id"] for r in latest}) == 2
    assert all(r["order_count"] == 1 and r["acceptance_status"] == "accepted" for r in latest)

    pending = tasks_by_ref["RM-T0"]
    assert pending["state"] == "in_progress"
    assert pending["failed"] == 0
    assert pending["boxes"][0]["status"] == "pending"
    assert pending["boxes"][0]["acceptance_status"] is None

    stats = data["box_stats"]
    assert [s["box_id"] for s in stats] == [BOX_ID]
    sample = stats[0]
    assert sample["total"] == 3
    assert sample["accepted"] == 2
    assert sample["rejected"] == 0
    assert sample["acceptance_rate"] == "66.7%"
    assert sample["last_order_status"] == "pending"
    assert sample["last_order_id"] == pending["boxes"][0]["order_id"]
    assert sample["last_order_acceptance_status"] is None
    assert sample["last_order_at"] == pending["boxes"][0]["at"]
    assert sample["meta"]["display_name"] == "Sample Fixture Box"
    assert sample["task_entries"][0]["task_type"] == BOX_TASK

    assert data["status_counts"] == {"completed": 2, "pending": 1}
    assert data["acceptance_counts"] == {"accepted": 2, "pending": 1}
    assert data["metrics"]["total"] == 3
    assert data["metrics"]["completed"] == 2
    assert data["metrics"]["accepted"] == 2
    assert data["metrics"]["acceptance_rate"] == "66.7%"
    assert len(data["recent"]) == 3
    assert data["exceptions"] == []

    trails = data["op_trails"]
    assert len(trails) == 1
    trail = trails[0]
    assert trail["box_id"] == BOX_ID
    assert trail["has_trace"] is False, "最新一次还是待执行，没有轨迹"
    assert trail["has_plugin_trace"] is False
    assert trail["declared_ops"] == [
        "sample_classify",
        "sample_resolve",
        "sample_notify",
        "sample_escalate",
    ]

    metrics = {
        m["name"]: m for m in sample["box_context"]["metrics"]
    }
    assert metrics["sample_pass_rate"]["actual"] == pytest.approx(66.7)
    assert metrics["sample_pass_rate"]["sample_size"] == 3


def test_dashboard_latest_order_tracks_refill_without_counting_a_second_item(
    service, read_model, monkeypatch
):
    _rejected_intake(service, monkeypatch, "RM-REFILL", "S-REFILL")
    first = build_dashboard(read_model)["tasks"][0]["items"][0]
    assert first["latest_order"]["acceptance_status"] == "rejected"

    retry = service.open_refill_order(first["task_item_id"])["order"]
    pending = build_dashboard(read_model)["tasks"][0]["items"][0]["latest_order"]
    assert pending["order_id"] == str(retry["order_id"])
    assert pending["acceptance_status"] is None
    service.execute_order(retry["order_id"])

    [task] = build_dashboard(read_model)["tasks"]
    [item] = task["items"]
    assert item["latest_order"]["order_count"] == 2
    assert item["latest_order"]["acceptance_status"] == "accepted"
    assert task["state"] == "done"


def test_dashboard_scopes_by_selected_task_and_box(service, read_model):
    _decomposed_task(service, "RM-S1")
    _intake(service, "RM-S2", sample_id="S9")

    scoped = build_dashboard(read_model, task_ref="RM-S1")
    assert scoped["task_filter"] == "RM-S1"
    assert {t["ref"] for t in scoped["tasks"]} == {"RM-S1", "RM-S2"}
    assert [s["box_id"] for s in scoped["box_stats"]] == [BOX_ID]
    order = scoped["box_stats"][0]["order"]
    assert order is not None and order["status"] == "completed"
    assert order["order_count"] == 2
    trail = scoped["op_trails"][0]
    assert trail["order_id"] == order["order_id"]
    assert [op["op_id"] for op in trail["ops"]] == [
        "sample_classify",
        "sample_resolve",
        "sample_notify",
    ]
    assert trail["has_trace"] is True
    assert trail["subject_ref"] == "RM-S1"

    by_box = build_dashboard(read_model, box_filter=BOX_ID)
    assert by_box["box_filter"] == BOX_ID
    assert by_box["boxes"] == [BOX_ID]
    assert sorted(t["ref"] for t in by_box["tasks"]) == ["RM-S1", "RM-S2"]
    assert by_box["metrics"]["total"] == 3

    ghost = build_dashboard(read_model, box_filter="not_a_registered_box")
    assert ghost["boxes"] == ghost["box_stats"] == ghost["op_trails"] == []
    assert ghost["metrics"]["total"] == 0
    assert ghost["recent"] == []

    unrelated = build_dashboard(read_model, box_filter=BOX_ID, task_ref="RM-NOPE")
    assert unrelated["task_filter"] is None


def test_skeleton_exclusion_and_unregistered_boxes_are_hidden(
    service, read_model, monkeypatch
):
    from dataclasses import replace

    from bootstrap import registry
    from tests.fixtures.sample_box import get_definition

    skeleton = get_definition().model_copy(
        update={
            "id": "sample_skeleton_box",
            "display_name": "Skeleton Fixture Box",
            "result": get_definition().result.model_copy(
                update={"maturity": "skeleton"}
            ),
        }
    )
    monkeypatch.setitem(
        registry._entries, "sample_skeleton_box", replace(registry[BOX_ID], definition=skeleton)
    )

    _intake(service, "RM-LIVE", sample_id="S1")
    _intake(
        service, "RM-SKEL", sample_id="S2", box_id="sample_skeleton_box"
    )

    data = build_dashboard(read_model)
    assert data["excluded_skeleton_boxes"] == ["sample_skeleton_box"]
    assert sorted(data["boxes"]) == [BOX_ID, "sample_skeleton_box"]
    assert data["metrics"]["total"] == 1, "骨架盒的记录不计入顶层聚合"
    stats = {s["box_id"]: s for s in data["box_stats"]}
    assert stats["sample_skeleton_box"]["total"] == 1
    assert {t["ref"] for t in data["tasks"]} == {"RM-LIVE", "RM-SKEL"}

    # 取消注册后，它的履约记录不再进看板（名单来自注册表）
    monkeypatch.delitem(registry._entries, "sample_skeleton_box")
    hidden = build_dashboard(read_model)
    assert hidden["boxes"] == [BOX_ID]
    assert {t["ref"] for t in hidden["tasks"]} == {"RM-LIVE"}
    assert [r["box_id"] for r in hidden["recent"]] == [BOX_ID]

    monkeypatch.delitem(registry._entries, BOX_ID)
    empty = build_dashboard(read_model)
    for key in ("boxes", "tasks", "recent", "exceptions", "box_stats", "op_trails"):
        assert empty[key] == []
    assert empty["metrics"] == {"total": 0}
    assert read_model.list_order_records()  # 下线不改变历史数据


# ============================================================
# HTTP 只读接口
# ============================================================


def _start_server(monkeypatch, service):
    from kanban.web import KanbanRequestHandler

    monkeypatch.setattr(KanbanRequestHandler, "runtime_service", service, raising=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), KanbanRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _get(server, path: str):
    host, port = server.server_address
    conn = HTTPConnection(host, port, timeout=10)
    conn.request("GET", path)
    resp = conn.getresponse()
    body = json.loads(resp.read() or b"{}")
    conn.close()
    return resp.status, body


def test_http_read_endpoints_use_postgres(service, monkeypatch):
    accepted1 = _intake(service, "RM-H1", sample_id="S-H1")
    time.sleep(0.01)
    accepted2 = _intake(service, "RM-H2", sample_id="S-H2")
    time.sleep(0.01)
    rejected = _rejected_intake(service, monkeypatch, "RM-H3", "S-H3")

    server, thread = _start_server(monkeypatch, service)
    try:
        status, data = _get(server, "/api/data")
        assert status == 200
        assert data["metrics"]["total"] == 3
        assert data["metrics"]["accepted"] == 2
        assert data["metrics"]["rejected"] == 1
        assert data["boxes"] == [BOX_ID]
        assert data["box_stats"][0]["last_order_status"] == "rejected"
        assert data["box_stats"][0]["last_order_acceptance_status"] == "rejected"
        assert {t["ref"] for t in data["tasks"]} == {"RM-H1", "RM-H2", "RM-H3"}

        status, data = _get(server, "/api/data?box=" + BOX_ID)
        assert status == 200 and data["box_filter"] == BOX_ID
        assert data["metrics"]["total"] == 3

        order_id = str(accepted1["order"]["order_id"])
        status, raw = _get(server, f"/api/orders/{order_id}")
        assert status == 200, raw
        assert raw["order"]["order_id"] == order_id
        assert raw["process_records"] and raw["result_records"]

        status, record = _get(server, f"/api/orders/{order_id}/report")
        assert status == 200, record
        assert record["order_id"] == order_id
        assert "task_run_id" not in record
        assert record["artifact"]["sample_id"] == "S-H1"

        status, missing = _get(server, "/api/orders/does-not-exist/report")
        assert status == 404 and missing["code"] == "not_found"

        status, row = _get(server, f"/api/boxes/{BOX_ID}/artifacts")
        assert status == 200, row
        assert row["count"] == 3
        assert [a["acceptance_status"] for a in row["artifacts"]] == [
            "rejected",
            "accepted",
            "accepted",
        ]
        assert row["artifacts"][0]["order_id"] == str(
            rejected["order"]["order_id"]
        )
        assert row["artifacts"][0]["rejection_class"]

        status, only_accepted = _get(
            server, f"/api/boxes/{BOX_ID}/artifacts?accepted_only=1"
        )
        assert status == 200 and only_accepted["count"] == 2
        assert all(
            a["acceptance_status"] == "accepted"
            for a in only_accepted["artifacts"]
        )

        status, limited = _get(server, f"/api/boxes/{BOX_ID}/artifacts?limit=1")
        assert status == 200 and limited["count"] == 1
        assert limited["artifacts"][0]["order_id"] == str(
            rejected["order"]["order_id"]
        )

        status, workshop = _get(server, "/api/workshop")
        assert status == 200, workshop
        box = next(b for b in workshop["boxes"] if b["box_id"] == BOX_ID)
        readings = {m["name"]: m for m in box["metrics"]}
        assert readings["sample_pass_rate"]["actual"] == pytest.approx(66.7)
        assert readings["sample_pass_rate"]["sample_size"] == 3
        assert "sample_duration_ms" in readings
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_read_endpoints_fail_loudly_without_database(monkeypatch):
    from kanban.web import KanbanRequestHandler

    monkeypatch.setattr(KanbanRequestHandler, "runtime_service", None, raising=False)
    monkeypatch.delenv("BEEOS_DATABASE_URL", raising=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), KanbanRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for path in ("/api/data", "/api/orders/whatever/report", "/api/workshop"):
            status, body = _get(server, path)
            assert status == 503, (path, status, body)
            assert body["code"] == "unavailable"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
