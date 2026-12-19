"""tests.test_runtime_service - 单盒直投、履约单生命周期、人工判定与接管

使用小票盒做端到端验证（LLM 调用用桩替换，不花钱）。
"""

from __future__ import annotations

import base64
import dataclasses
import json
import uuid

import pytest

from boxes.receipt import runner as receipt_runner
from kanban.trigger import resolve_box_binding
from runtime.persistence import (
    ContentAddressedStore,
    IntakeError,
    StateConflict,
)
from runtime.service import RuntimeService
from tests.pg_support import clean_db, pg_database, requires_pg  # noqa: F401


pytestmark = requires_pg

BOX_ID = "receipt_capture_box"
BOX_TASK = "capture_receipt"
PHOTO = "data:image/jpeg;base64," + base64.b64encode(b"x").decode()


def _parsed(**over):
    base = {
        "merchant_name": "阳光超市",
        "receipt_no": "20261010-0847",
        "receipt_date": "2026-10-10",
        "receipt_time": "14:23",
        "items": [
            {"line_no": 1, "name": "可乐", "qty": 2, "unit_price": 3.5, "amount": 7.0},
            {"line_no": 2, "name": "面包", "qty": 1, "unit_price": 12.8, "amount": 12.8},
        ],
        "subtotal": 19.8,
        "tax": 1.19,
        "total": 20.99,
        "payment_method": "微信支付",
    }
    base.update(over)
    return base


def _broken_maths():
    return _parsed(
        items=[{"line_no": 1, "name": "可乐", "qty": 2, "unit_price": 3.5, "amount": 7.5}],
        subtotal=7.5,
        tax=0.0,
        total=8.5,
    )


@pytest.fixture()
def service(clean_db, tmp_path):
    store = ContentAddressedStore(tmp_path / "cas")
    return RuntimeService(clean_db, resolve_box_binding, store)


def _intake(service: RuntimeService, biz_id: str = "B1", **over):
    kwargs = dict(
        biz_source="human",
        biz_type="receipt_capture_request",
        biz_id=biz_id,
        task_type="receipt_capture",
        task_name="识别餐馆小票",
        task_content="提取餐品明细并核对实付金额",
        box_id=BOX_ID,
        box_task=BOX_TASK,
        payload={"photo": PHOTO},
    )
    kwargs.update(over)
    return service.intake_direct(**kwargs)


# ============================================================
# 受理
# ============================================================


def test_intake_rejects_bad_business_fields(service):
    for field in ("biz_source", "biz_type", "biz_id", "task_type",
                  "task_name", "task_content", "box_id", "box_task"):
        with pytest.raises(IntakeError):
            _intake(service, **{field: "   "})
    with pytest.raises(IntakeError):
        _intake(service, biz_source="robot")
    with pytest.raises(IntakeError):
        _intake(service, box_id="no_such_box")
    with pytest.raises(IntakeError):
        _intake(service, box_task="no_such_task")
    with pytest.raises(IntakeError):
        _intake(service, payload={})
    with pytest.raises(IntakeError):
        _intake(service, beebox_version=99)
    with pytest.raises(IntakeError):
        _intake(service, beeline_version=99)


def test_intake_is_idempotent_and_does_not_merge_different_biz_ids(service):
    first = _intake(service, "B1")
    assert first["created"] is True
    assert first["task"]["task_status"] == "decomposed"
    assert first["item"]["item_key"] == "default"
    assert first["order"]["order_ext_json"]["box_task"] == BOX_TASK

    duplicate = _intake(service, "B1", task_name="换了个名字也不修改")
    assert duplicate["created"] is False
    assert duplicate["task"]["task_id"] == first["task"]["task_id"]
    assert duplicate["task"]["task_name"] == "识别餐馆小票"
    assert duplicate["order"]["order_id"] == first["order"]["order_id"]

    other = _intake(service, "B2")
    assert other["created"] is True
    assert other["task"]["task_id"] != first["task"]["task_id"]


def test_large_payload_goes_to_cas_and_restores_before_execution(service, monkeypatch):
    large_photo = "data:image/jpeg;base64," + base64.b64encode(
        b"A" * (70 * 1024)
    ).decode()
    result = _intake(service, "B-cas", payload={"photo": large_photo})
    stored = result["item"]["input"]
    assert stored["kind"] == "cas"
    assert service._unpack(stored)["photo"] == large_photo

    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _parsed())
    state = service.execute_order(result["order"]["order_id"])
    assert state["order"]["order_status"] == "completed"


# ============================================================
# 执行与验收
# ============================================================


def test_successful_execution_records_process_and_result(service, monkeypatch):
    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _parsed())
    intake = _intake(service, "B-ok")
    state = service.execute_order(intake["order"]["order_id"])

    assert state["order"]["order_status"] == "completed"
    assert state["order"]["started_at"] is not None
    assert state["order"]["finished_at"] is not None
    assert state["item"]["item_status"] == "completed"
    assert state["item"]["finished_at"] is not None
    assert state["task"]["task_status"] == "completed"
    assert state["task"]["finished_at"] is not None

    ops = [(p["op_id"], p["op_status"]) for p in state["process_records"]]
    assert ops == [
        ("read_receipt", "succeeded"),
        ("verify_receipt", "succeeded"),
        ("package_receipt", "succeeded"),
        ("@finalize_output", "succeeded"),
        ("@acceptance", "succeeded"),
    ]
    finalize = next(
        p for p in state["process_records"] if p["op_id"] == "@finalize_output"
    )
    assert finalize["process_ext_json"]["output"]["merchant_name"] == "阳光超市"

    assert len(state["result_records"]) == 1
    result = state["result_records"][0]
    assert result["result_type"] == "artifact"
    assert result["result_key"] == "receipt_captured"
    assert result["result_content"]["merchant_name"] == "阳光超市"
    assert result["process_record_id"] == finalize["process_record_id"]

    acceptance = next(
        p for p in state["process_records"] if p["op_id"] == "@acceptance"
    )
    assert acceptance["input"]["conclusion"] == "accepted"
    assert acceptance["process_ext_json"]["passed_rules"]
    assert acceptance["process_ext_json"]["observed"]["totals_match"] is True

    # 已是终态的单再次执行不产生新记录
    again = service.execute_order(intake["order"]["order_id"])
    assert again["order"]["order_status"] == "completed"
    assert len(again["process_records"]) == len(state["process_records"])


def test_execution_failure_lands_on_order_item_task(service, monkeypatch):
    from runtime import llm

    def boom(*a, **kw):
        raise llm.LLMError("vision unavailable")

    monkeypatch.setattr(receipt_runner, "complete_json", boom)
    intake = _intake(service, "B-fail")
    state = service.execute_order(intake["order"]["order_id"])

    assert state["order"]["order_status"] == "failed"
    assert state["item"]["item_status"] == "failed"
    assert state["task"]["task_status"] == "fulfillment_failed"
    failed = [p for p in state["process_records"] if p["op_status"] == "failed"]
    assert failed and failed[0]["op_id"] == "read_receipt"
    assert failed[0]["error_code"] == "llm_call"
    assert state["result_records"] == []


def test_acceptance_escalation_waits_for_human_and_approve_completes(service, monkeypatch):
    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _broken_maths())
    intake = _intake(service, "B-wait")
    order_id = intake["order"]["order_id"]
    state = service.execute_order(order_id)

    assert state["order"]["order_status"] == "waiting_external"
    assert state["item"]["item_status"] == "waiting_external"
    assert state["task"]["task_status"] == "fulfillment_in_progress"
    assert state["task"]["finished_at"] is None
    assert state["order"]["order_ext_json"]["pending_external"]["kind"] == "acceptance_decision"
    acceptance = next(
        p for p in state["process_records"] if p["op_id"] == "@acceptance"
    )
    assert acceptance["op_status"] == "waiting"
    assert acceptance["input"]["conclusion"] == "waiting_human_review"
    assert acceptance["input"]["escalated_to_human"] is True
    failed = {f["metric"] for f in acceptance["input"]["failed_rules"]}
    assert "line_arithmetic" in failed
    assert len(state["result_records"]) == 1

    decided = service.decide_order(order_id, "approve", note="人工对账放行")
    assert decided["order"]["order_status"] == "completed"
    assert decided["item"]["item_status"] == "completed"
    assert decided["task"]["task_status"] == "completed"
    assert decided["task"]["finished_at"] is not None
    assert len(decided["result_records"]) == 1  # 判定不产生新结果、不改结果内容
    assert decided["result_records"][0]["result_content"]["total"] == 8.5

    ops = [(p["op_id"], p["op_status"]) for p in decided["process_records"]]
    assert ("@acceptance", "succeeded") in ops
    assert ("@decision", "succeeded") in ops
    decision = next(p for p in decided["process_records"] if p["op_id"] == "@decision")
    assert decision["input"]["decision"] == "approve"
    assert decision["input"]["decided_by"] == "human"
    assert decision["input"]["result_record_id"] == str(
        decided["result_records"][0]["result_record_id"]
    )


def test_human_reject_keeps_result_for_trace(service, monkeypatch):
    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _broken_maths())
    intake = _intake(service, "B-reject")
    order_id = intake["order"]["order_id"]
    service.execute_order(order_id)
    decided = service.decide_order(order_id, "reject", note="照片糊了，重拍")

    assert decided["order"]["order_status"] == "rejected"
    assert decided["item"]["item_status"] == "failed"
    assert decided["task"]["task_status"] == "fulfillment_failed"
    assert len(decided["result_records"]) == 1
    acceptance = next(
        p for p in decided["process_records"] if p["op_id"] == "@acceptance"
    )
    assert acceptance["op_status"] == "rejected"
    assert acceptance["error_code"] == "human_rejected"
    assert acceptance["process_ext_json"]["human_decision"]["decision"] == "reject"


def test_decision_rejects_wrong_state_and_unknown_choice(service, monkeypatch):
    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _parsed())
    a = _intake(service, "B-a")
    b = _intake(service, "B-b")
    service.execute_order(a["order"]["order_id"])
    service.execute_order(b["order"]["order_id"])

    with pytest.raises(StateConflict):
        service.decide_order(a["order"]["order_id"], "approve")
    with pytest.raises(ValueError):
        service.decide_order(a["order"]["order_id"], "maybe")

    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _broken_maths())
    w = _intake(service, "B-c")
    service.execute_order(w["order"]["order_id"])
    with pytest.raises(StateConflict):
        service.decide_order(
            w["order"]["order_id"],
            "approve",
            result_record_id=a["order"]["order_id"],
        )


# ============================================================
# 版本锁定与待核对
# ============================================================


def test_version_mismatch_waits_and_explicit_confirmation_upgrades(clean_db, tmp_path):
    store = ContentAddressedStore(tmp_path / "cas")
    state = {"beebox_version": 1}

    def resolver(box_id: str, box_task: str):
        base = resolve_box_binding(box_id, box_task)
        if state["beebox_version"] != 1:
            return dataclasses.replace(base, beebox_version=state["beebox_version"])
        return base

    service = RuntimeService(clean_db, resolver, store)
    intake = _intake(service, "B-ver")
    order_id = intake["order"]["order_id"]

    state["beebox_version"] = 2
    waited = service.execute_order(order_id)
    assert waited["order"]["order_status"] == "waiting_external"
    assert waited["item"]["item_status"] == "waiting_external"
    assert waited["task"]["task_status"] == "decomposed"
    check = waited["order"]["order_ext_json"]["version_check"]
    assert "beebox_version" in check["reason"]
    assert check["locked"]["beebox_version"] == 1
    assert check["resolved"]["beebox_version"] == 2
    assert waited["process_records"] == []

    with pytest.raises(StateConflict):
        service.decide_order(order_id, "approve")

    confirmed = service.confirm_order_version(order_id, confirmed_by="ops", note="确认升级")
    assert confirmed["order"]["order_status"] == "pending"
    assert confirmed["order"]["beebox_version"] == 2
    assert confirmed["item"]["item_status"] == "pending"
    check_after = confirmed["order"]["order_ext_json"]["version_check"]
    assert check_after["confirmed_by"] == "ops"

    receipt_runner.complete_json = lambda *a, **kw: _parsed()
    done = service.execute_order(order_id)
    assert done["order"]["order_status"] == "completed"


# ============================================================
# 接管（故障恢复）
# ============================================================


class _CrashOnVerifyRunner:
    def __init__(self, inner):
        self.inner = inner
        self.crashed = False
        self.calls: list[str] = []

    def run(self, op_type, input_data=None):
        self.calls.append(op_type)
        if op_type == "verify_receipt" and not self.crashed:
            self.crashed = True
            raise KeyboardInterrupt("worker died")
        return self.inner.run(op_type, input_data)


def test_recover_running_order_interrupts_leftover_and_resumes(clean_db, tmp_path, monkeypatch):
    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _parsed())
    crash_runner = _CrashOnVerifyRunner(receipt_runner.RUNNER)

    def crashing_resolver(box_id: str, box_task: str):
        base = resolve_box_binding(box_id, box_task)
        return dataclasses.replace(base, runner=crash_runner)

    service = RuntimeService(clean_db, crashing_resolver, ContentAddressedStore(tmp_path / "cas"))
    intake = _intake(service, "B-crash")
    order_id = intake["order"]["order_id"]

    with pytest.raises(KeyboardInterrupt):
        service.execute_order(order_id)

    running = service.get_state(order_id)
    assert running["order"]["order_status"] == "running"
    assert running["item"]["item_status"] == "in_progress"
    assert running["task"]["task_status"] == "fulfillment_in_progress"
    assert [(p["op_id"], p["op_status"], p["retry_count"]) for p in running["process_records"]] == [
        ("read_receipt", "succeeded", 0),
        ("verify_receipt", "running", 0),
    ]

    healthy = RuntimeService(
        clean_db, resolve_box_binding, ContentAddressedStore(tmp_path / "cas")
    )
    results = healthy.recover_running_orders()
    assert results == [
        {"order_id": str(order_id), "status": "recovered", "order_status": "completed"}
    ]
    recovered = healthy.get_state(order_id)
    assert recovered["order"]["order_status"] == "completed"
    records = [
        (p["op_id"], p["op_status"], p["retry_count"], p["error_code"])
        for p in recovered["process_records"]
    ]
    assert records[:4] == [
        ("read_receipt", "succeeded", 0, None),
        ("verify_receipt", "failed", 0, "interrupted"),
        ("verify_receipt", "succeeded", 1, None),
        ("package_receipt", "succeeded", 0, None),
    ]
    # 恢复复用 read_receipt 的已成功输出，不再重跑第一跳
    assert crash_runner.calls.count("read_receipt") == 1


def test_recover_skips_orders_held_by_another_executor(service, monkeypatch):
    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _parsed())
    intake = _intake(service, "B-held")
    order_id = intake["order"]["order_id"]
    # 人工把单置为 running，模拟已有一张运行中的单
    from runtime.persistence.repository import RuntimeRepository

    repo = RuntimeRepository(service.database)
    repo.update_order_status(
        order_id,
        expected_version=0,
        from_statuses=("pending",),
        to_status="running",
    )
    with service.database.order_lock(str(order_id)):
        assert service.recover_running_orders() == [
            {"order_id": str(order_id), "status": "locked"}
        ]


# ============================================================
# 取消与重新履约
# ============================================================


def test_cancel_task_closes_active_order_and_open_process_records(service, monkeypatch):
    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _broken_maths())
    intake = _intake(service, "B-cancel")
    service.execute_order(intake["order"]["order_id"])
    detail = service.cancel_task(
        intake["task"]["task_id"], reason="用户撤回", cancelled_by="human"
    )
    assert detail["task"]["task_status"] == "cancelled"
    assert detail["task"]["finished_at"] is not None
    assert detail["orders"][0]["order_status"] == "cancelled"
    assert detail["orders"][0]["finished_at"] is not None
    assert detail["items"][0]["item_status"] == "waiting_external"

    state = service.get_state(intake["order"]["order_id"])
    open_records = [
        p for p in state["process_records"]
        if p["op_id"] == "@acceptance"
    ]
    assert open_records[-1]["op_status"] == "cancelled"
    assert open_records[-1]["error_code"] == "task_cancelled"

    with pytest.raises(StateConflict):
        service.cancel_task(intake["task"]["task_id"])


def test_failed_item_can_refill_with_new_order_and_fresh_versions(service, monkeypatch):
    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _broken_maths())
    intake = _intake(service, "B-refill")
    order_id = intake["order"]["order_id"]
    service.execute_order(order_id)
    service.decide_order(order_id, "reject", note="重拍")
    assert service.get_state(order_id)["task"]["task_status"] == "fulfillment_failed"

    refill = service.open_refill_order(intake["item"]["task_item_id"])
    assert refill["created"] is True
    new_order = refill["order"]
    assert new_order["order_id"] != order_id
    assert new_order["order_status"] == "pending"
    assert new_order["beebox_version"] == 1
    assert refill["item"]["item_status"] == "in_progress"
    assert refill["task"]["task_status"] == "fulfillment_in_progress"

    again = service.open_refill_order(intake["item"]["task_item_id"])
    assert again["created"] is False
    assert again["order"]["order_id"] == new_order["order_id"]

    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _parsed())
    done = service.execute_order(new_order["order_id"])
    assert done["order"]["order_status"] == "completed"
    assert done["task"]["task_status"] == "completed"
    # 同一子项两张履约单（历史失败单保留证据）
    detail = service.get_task_detail(intake["task"]["task_id"])
    assert len(detail["orders"]) == 2
    assert {o["order_status"] for o in detail["orders"]} == {"rejected", "completed"}


# ============================================================
# 入口接线：trigger_task_direct 与 HTTP 路由
# ============================================================


def test_trigger_task_direct_is_idempotent_and_does_not_rerun(service, monkeypatch):
    from kanban.trigger import trigger_task_direct

    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _parsed())
    request = dict(
        biz_source="human",
        biz_type="receipt_capture_request",
        biz_id="B-wrapper",
        task_type="receipt_capture",
        task_name="识别餐馆小票",
        task_content="核对实付金额",
        box_id=BOX_ID,
        box_task=BOX_TASK,
        payload={"photo": PHOTO},
    )
    first = trigger_task_direct(**request, service=service)
    assert first["created"] is True
    assert first["order"]["order_status"] == "completed"

    second = trigger_task_direct(**request, service=service)
    assert second["created"] is False
    assert second["order"]["order_id"] == first["order"]["order_id"]
    assert len(second["process_records"]) == len(first["process_records"])


def test_http_tasks_and_decision_routes(service, clean_db, tmp_path, monkeypatch):
    import socket
    import threading
    import time
    from http.client import HTTPConnection
    from http.server import ThreadingHTTPServer

    from kanban.web import KanbanRequestHandler
    from runtime.store import TaskRunStore

    monkeypatch.setattr(receipt_runner, "complete_json", lambda *a, **kw: _broken_maths())
    monkeypatch.setattr(KanbanRequestHandler, "runtime_service", service, raising=False)
    monkeypatch.setattr(
        KanbanRequestHandler,
        "store",
        TaskRunStore(path=tmp_path / "legacy.jsonl"),
        raising=False,
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = ThreadingHTTPServer(("127.0.0.1", port), KanbanRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        body = json.dumps({
            "biz_source": "human",
            "biz_type": "receipt_capture_request",
            "biz_id": "B-http",
            "task_type": "receipt_capture",
            "task_name": "识别餐馆小票",
            "task_content": "核对实付金额",
            "box_id": BOX_ID,
            "box_task": BOX_TASK,
            "payload": {"photo": PHOTO},
        })
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/tasks", body=body, headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        intake = json.loads(response.read())
        assert response.status == 200
        assert intake["created"] is True
        assert intake["order"]["order_status"] == "waiting_external"
        order_id = intake["order"]["order_id"]

        conn.request("GET", f"/api/orders/{order_id}")
        response = conn.getresponse()
        state = json.loads(response.read())
        assert response.status == 200
        assert state["order"]["order_status"] == "waiting_external"

        decision = json.dumps({"decision": "approve", "note": "放行"})
        conn.request(
            "POST",
            f"/api/orders/{order_id}/decision",
            body=decision,
            headers={"Content-Type": "application/json"},
        )
        response = conn.getresponse()
        decided = json.loads(response.read())
        assert response.status == 200
        assert decided["order"]["order_status"] == "completed"
        assert decided["task"]["task_status"] == "completed"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
