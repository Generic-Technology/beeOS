"""tests.test_runtime_service - 单盒直投、履约单生命周期、人工判定与接管

端到端驱动改用 `tests/fixtures/sample_box` 夹具盒（旧小票盒已删）：
正常路线 classify → resolve → notify → accepted；
把 resolve 换成「给出 escalated」的表即可走
「验收不通过 → 例外 escalate → queen 判人工复核 → waiting_external」那条路。
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from kanban.trigger import resolve_box_binding
from runtime.persistence import (
    ContentAddressedStore,
    IntakeError,
    StateConflict,
)
from runtime.persistence.cas import unpack_json_value
from runtime.persistence.read_model import RuntimeReadModel
from runtime.service import RuntimeService
from tests.pg_support import clean_db, pg_database, requires_pg  # noqa: F401


pytestmark = [requires_pg, pytest.mark.usefixtures("trusted_local_access")]

BOX_ID = "sample_box"
BOX_TASK = "handle_sample_request"
SAMPLE_PAYLOAD = {"sample_id": "S1", "kind": "generic"}


# ============================================================
# 夹具：夹具盒的几种 runner / resolver
# ============================================================


def _runner_with(overrides: dict[str, object]):
    from runtime.execution.runner import HandlerRunner
    from tests.fixtures.sample_box.runner import SAMPLE_HANDLERS

    return HandlerRunner({**SAMPLE_HANDLERS, **overrides}, owner="sample_box")


def _escalating_resolver():
    """让 resolve 给出 escalated → 走 sample_escalate → 验收不通过 → 等人工复核"""
    def _resolve_escalated(input_data):
        return {
            "sample_id": input_data.get("sample_id", "unknown"),
            "sample_state": "escalated",
            "notified": False,
            "steps": ["resolve"],
        }

    runner = _runner_with({"sample_resolve": _resolve_escalated})

    def resolver(box_id: str, box_task: str):
        return dataclasses.replace(resolve_box_binding(box_id, box_task), runner=runner)

    return resolver


def _failing_resolver():
    """第一跳就抛 LLMError → 履约失败、不得有产出的那条路"""
    from runtime.support import llm

    def _boom(input_data):
        raise llm.LLMError("executor unavailable")

    runner = _runner_with({"sample_classify": _boom})

    def resolver(box_id: str, box_task: str):
        return dataclasses.replace(resolve_box_binding(box_id, box_task), runner=runner)

    return resolver


@pytest.fixture()
def service(clean_db, sample_box_registered, tmp_path):
    store = ContentAddressedStore(tmp_path / "cas")
    return RuntimeService(clean_db, resolve_box_binding, store)


def _intake(service: RuntimeService, biz_id: str = "B1", **over):
    kwargs = dict(
        biz_source="human",
        biz_type="sample_request",
        biz_id=biz_id,
        task_type="sample_request",
        task_name="处理样例请求",
        task_content="处理一次样例请求并核对状态",
        box_id=BOX_ID,
        box_task=BOX_TASK,
        payload=dict(SAMPLE_PAYLOAD),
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
    assert duplicate["task"]["task_name"] == "处理样例请求"
    assert duplicate["order"]["order_id"] == first["order"]["order_id"]

    other = _intake(service, "B2")
    assert other["created"] is True
    assert other["task"]["task_id"] != first["task"]["task_id"]


def test_large_payload_goes_to_cas_and_restores_before_execution(service):
    large_value = "A" * (70 * 1024)
    result = _intake(
        service, "B-cas",
        payload={"sample_id": large_value, "kind": "generic"},
    )
    stored = result["item"]["input"]
    assert stored["kind"] == "cas"
    assert unpack_json_value(stored, service.artifact_store)["sample_id"] == large_value

    state = service.execute_order(result["order"]["order_id"])
    assert state["order"]["order_status"] == "completed"


# ============================================================
# 执行与验收
# ============================================================


def test_successful_execution_records_process_and_result(service):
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
        ("sample_classify", "succeeded"),
        ("sample_resolve", "succeeded"),
        ("sample_notify", "succeeded"),
        ("@finalize_output", "succeeded"),
        ("@acceptance", "succeeded"),
    ]
    finalize = next(
        p for p in state["process_records"] if p["op_id"] == "@finalize_output"
    )
    assert finalize["process_ext_json"]["output"]["sample_id"] == "S1"

    assert len(state["result_records"]) == 1
    result = state["result_records"][0]
    assert result["result_type"] == "artifact"
    assert result["result_key"] == "sample_resolved"
    assert result["result_content"]["sample_id"] == "S1"
    assert result["process_record_id"] == finalize["process_record_id"]

    acceptance = next(
        p for p in state["process_records"] if p["op_id"] == "@acceptance"
    )
    assert acceptance["input"]["conclusion"] == "accepted"
    assert acceptance["process_ext_json"]["passed_rules"]
    assert acceptance["process_ext_json"]["observed"]["sample_state"] == "resolved"
    assert acceptance["process_ext_json"]["observed"]["notified"] is True

    # 已是终态的单再次执行不产生新记录
    again = service.execute_order(intake["order"]["order_id"])
    assert again["order"]["order_status"] == "completed"
    assert len(again["process_records"]) == len(state["process_records"])


def test_execution_failure_lands_on_order_item_task(clean_db, sample_box_registered, tmp_path):
    service = RuntimeService(
        clean_db, _failing_resolver(), ContentAddressedStore(tmp_path / "cas")
    )
    intake = _intake(service, "B-fail")
    state = service.execute_order(intake["order"]["order_id"])

    assert state["order"]["order_status"] == "failed"
    assert state["item"]["item_status"] == "failed"
    assert state["task"]["task_status"] == "fulfillment_failed"
    failed = [p for p in state["process_records"] if p["op_status"] == "failed"]
    assert failed and failed[0]["op_id"] == "sample_classify"
    assert failed[0]["error_code"] == "llm_call"
    assert state["result_records"] == []


def test_acceptance_escalation_waits_for_human_and_approve_completes(
    clean_db, sample_box_registered, tmp_path
):
    service = RuntimeService(
        clean_db, _escalating_resolver(), ContentAddressedStore(tmp_path / "cas")
    )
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
    assert {"sample_state", "notified"} <= failed
    assert len(state["result_records"]) == 1

    decided = service.decide_order(order_id, "approve", note="人工复核放行")
    assert decided["order"]["order_status"] == "completed"
    assert decided["item"]["item_status"] == "completed"
    assert decided["task"]["task_status"] == "completed"
    assert decided["task"]["finished_at"] is not None
    assert len(decided["result_records"]) == 1  # 判定不产生新结果、不改结果内容
    assert decided["result_records"][0]["result_content"]["sample_state"] == "escalated"

    ops = [(p["op_id"], p["op_status"]) for p in decided["process_records"]]
    assert ("@acceptance", "succeeded") in ops
    assert ("@decision", "succeeded") in ops
    decision = next(p for p in decided["process_records"] if p["op_id"] == "@decision")
    assert decision["input"]["decision"] == "approve"
    assert decision["input"]["decided_by"] == "human"
    assert decision["input"]["result_record_id"] == str(
        decided["result_records"][0]["result_record_id"]
    )


def test_human_reject_keeps_result_for_trace(clean_db, sample_box_registered, tmp_path):
    service = RuntimeService(
        clean_db, _escalating_resolver(), ContentAddressedStore(tmp_path / "cas")
    )
    intake = _intake(service, "B-reject")
    order_id = intake["order"]["order_id"]
    service.execute_order(order_id)
    decided = service.decide_order(order_id, "reject", note="样例不对，重新投料")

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


def test_decision_rejects_wrong_state_and_unknown_choice(service, clean_db, tmp_path):
    a = _intake(service, "B-a")
    b = _intake(service, "B-b")
    service.execute_order(a["order"]["order_id"])
    service.execute_order(b["order"]["order_id"])

    with pytest.raises(StateConflict):
        service.decide_order(a["order"]["order_id"], "approve")
    with pytest.raises(ValueError):
        service.decide_order(a["order"]["order_id"], "maybe")

    escalating = RuntimeService(
        clean_db, _escalating_resolver(), ContentAddressedStore(tmp_path / "cas")
    )
    w = _intake(escalating, "B-c")
    escalating.execute_order(w["order"]["order_id"])
    with pytest.raises(StateConflict):
        escalating.decide_order(
            w["order"]["order_id"],
            "approve",
            result_record_id=a["order"]["order_id"],
        )


# ============================================================
# 版本锁定与待核对
# ============================================================


def test_version_mismatch_waits_and_explicit_confirmation_upgrades(
    clean_db, sample_box_registered, tmp_path
):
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

    done = service.execute_order(order_id)
    assert done["order"]["order_status"] == "completed"


def test_confirmed_version_cannot_bypass_a_later_human_review(
    clean_db, sample_box_registered, tmp_path
):
    resolve = _escalating_resolver()
    version = 1

    def resolver(box_id, box_task):
        return dataclasses.replace(resolve(box_id, box_task), beebox_version=version)

    store = ContentAddressedStore(tmp_path / "cas")
    service = RuntimeService(clean_db, resolver, store)
    reader = RuntimeReadModel(clean_db, store)
    oid = _intake(service, "B-version-human")["order"]["order_id"]
    version = 2
    service.execute_order(oid)
    assert reader.get_order_record(oid)["allowed_actions"] == ["confirm_order_version"]
    service.confirm_order_version(oid, confirmed_by="ops")
    waiting = service.execute_order(oid)
    record = reader.get_order_record(oid)
    assert record["waiting_reason"] == "acceptance_decision"
    assert record["allowed_actions"] == ["submit_decision"]
    with pytest.raises(StateConflict):
        service.confirm_order_version(oid)
    assert service.execute_order(oid) == waiting

    # 同单其他操作产生的记录不能充当人工判定依据。
    unrelated = service.repository.append_result_record(
        oid,
        waiting["process_records"][0]["process_record_id"],
        result_type="external_change",
        result_key="external",
        result_content={"event": "example"},
    )
    with pytest.raises(StateConflict):
        service.decide_order(oid, "approve", result_record_id=unrelated["result_record_id"])
    completed = service.decide_order(oid, "approve")
    assert completed["order"]["order_status"] == "completed"
    decision = completed["process_records"][-1]
    assert decision["input"]["result_record_id"] == str(
        waiting["result_records"][0]["result_record_id"]
    )
    assert reader.get_order_record(oid)["allowed_actions"] == []


def test_stale_pending_order_cannot_execute_while_acceptance_waits(
    clean_db, sample_box_registered, tmp_path
):
    store = ContentAddressedStore(tmp_path / "cas")
    service = RuntimeService(clean_db, _escalating_resolver(), store)
    oid = _intake(service, "B-stale-pending")["order"]["order_id"]
    waiting = service.execute_order(oid)
    # 模拟历史数据中被重复版本确认错误恢复到 pending 的履约单。
    with clean_db.transaction() as conn:
        conn.execute(
            "UPDATE beeos_task_fulfillment_order SET order_status='pending' WHERE order_id=%s",
            (oid,),
        )
    assert RuntimeReadModel(clean_db, store).get_order_record(oid)["allowed_actions"] == []
    with pytest.raises(StateConflict):
        service.execute_order(oid)
    assert service.get_state(oid)["process_records"] == waiting["process_records"]


# ============================================================
# 接管（故障恢复）
# ============================================================


class _CrashOnResolveRunner:
    def __init__(self, inner):
        self.inner = inner
        self.crashed = False
        self.calls: list[str] = []

    def run(self, op_type, input_data=None):
        self.calls.append(op_type)
        if op_type == "sample_resolve" and not self.crashed:
            self.crashed = True
            raise KeyboardInterrupt("worker died")
        return self.inner.run(op_type, input_data)


def test_recover_running_order_interrupts_leftover_and_resumes(
    clean_db, sample_box_registered, tmp_path, monkeypatch
):
    from runtime import BeelineExecutor
    from tests.fixtures.sample_box.runner import RUNNER as SAMPLE_RUNNER

    contexts = []
    execute = BeelineExecutor.execute

    def capture_execution(self, execution, *args, **kwargs):
        contexts.append(execution)
        return execute(self, execution, *args, **kwargs)

    monkeypatch.setattr(BeelineExecutor, "execute", capture_execution)
    crash_runner = _CrashOnResolveRunner(SAMPLE_RUNNER)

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
        ("sample_classify", "succeeded", 0),
        ("sample_resolve", "running", 0),
    ]

    healthy = RuntimeService(
        clean_db, resolve_box_binding, ContentAddressedStore(tmp_path / "cas")
    )
    results = healthy.recover_running_orders()
    assert results == [
        {"order_id": str(order_id), "status": "recovered", "order_status": "completed"}
    ]
    # 接管时重建内存现场，但沿用原履约单，避免重复创建业务记录。
    assert [context.order_id for context in contexts] == [str(order_id)] * 2
    assert contexts[0] is not contexts[1]
    recovered = healthy.get_state(order_id)
    assert recovered["order"]["order_status"] == "completed"
    records = [
        (p["op_id"], p["op_status"], p["retry_count"], p["error_code"])
        for p in recovered["process_records"]
    ]
    assert records[:4] == [
        ("sample_classify", "succeeded", 0, None),
        ("sample_resolve", "failed", 0, "interrupted"),
        ("sample_resolve", "succeeded", 1, None),
        ("sample_notify", "succeeded", 0, None),
    ]
    # 恢复复用 sample_classify 的已成功输出，不再重跑第一跳
    assert crash_runner.calls.count("sample_classify") == 1


def test_recover_after_output_commit_only_resumes_acceptance(service, monkeypatch):
    from runtime.fulfillment import lifecycle

    order_id = _intake(service, "B-before-acceptance")["order"]["order_id"]

    def crash(*args, **kwargs):
        raise KeyboardInterrupt("worker stopped before acceptance")

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "run_acceptance", crash)
        with pytest.raises(KeyboardInterrupt):
            service.execute_order(order_id)

    before = service.get_state(order_id)
    assert before["order"]["order_status"] == "running"
    assert len(before["result_records"]) == 1
    assert before["process_records"][-1]["op_id"] == "@finalize_output"

    assert service.recover_running_orders() == [
        {"order_id": str(order_id), "status": "recovered", "order_status": "completed"}
    ]
    after = service.get_state(order_id)
    assert after["result_records"] == before["result_records"]
    assert after["process_records"][:-1] == before["process_records"]
    assert after["process_records"][-1]["op_id"] == "@acceptance"
    assert after["process_records"][-1]["op_status"] == "succeeded"
    assert service.recover_running_orders() == []


def test_recover_skips_orders_held_by_another_executor(service):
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


def test_cancel_task_closes_active_order_and_open_process_records(
    clean_db, sample_box_registered, tmp_path
):
    service = RuntimeService(
        clean_db, _escalating_resolver(), ContentAddressedStore(tmp_path / "cas")
    )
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


def test_failed_item_can_refill_with_new_order_and_fresh_versions(
    clean_db, sample_box_registered, tmp_path
):
    escalating = RuntimeService(
        clean_db, _escalating_resolver(), ContentAddressedStore(tmp_path / "cas")
    )
    intake = _intake(escalating, "B-refill")
    order_id = intake["order"]["order_id"]
    escalating.execute_order(order_id)
    escalating.decide_order(order_id, "reject", note="重新投料")
    assert escalating.get_state(order_id)["task"]["task_status"] == "fulfillment_failed"

    refill = escalating.open_refill_order(intake["item"]["task_item_id"])
    assert refill["created"] is True
    new_order = refill["order"]
    assert new_order["order_id"] != order_id
    assert new_order["order_status"] == "pending"
    assert new_order["beebox_version"] == 1
    assert refill["item"]["item_status"] == "in_progress"
    assert refill["task"]["task_status"] == "fulfillment_in_progress"

    again = escalating.open_refill_order(intake["item"]["task_item_id"])
    assert again["created"] is False
    assert again["order"]["order_id"] == new_order["order_id"]

    healthy = RuntimeService(
        clean_db, resolve_box_binding, ContentAddressedStore(tmp_path / "cas")
    )
    done = healthy.execute_order(new_order["order_id"])
    assert done["order"]["order_status"] == "completed"
    assert done["task"]["task_status"] == "completed"
    # 同一子项两张履约单（历史失败单保留证据）
    detail = healthy.get_task_detail(intake["task"]["task_id"])
    assert len(detail["orders"]) == 2
    assert {o["order_status"] for o in detail["orders"]} == {"rejected", "completed"}


# ============================================================
# 入口接线：trigger_task_direct 与 HTTP 路由
# ============================================================


def test_trigger_task_direct_is_idempotent_and_does_not_rerun(service):
    from kanban.trigger import trigger_task_direct

    request = dict(
        biz_source="human",
        biz_type="sample_request",
        biz_id="B-wrapper",
        task_type="sample_request",
        task_name="处理样例请求",
        task_content="处理一次样例请求",
        box_id=BOX_ID,
        box_task=BOX_TASK,
        payload=dict(SAMPLE_PAYLOAD),
    )
    first = trigger_task_direct(**request, service=service)
    assert first["created"] is True
    assert first["order"]["order_status"] == "completed"

    second = trigger_task_direct(**request, service=service)
    assert second["created"] is False
    assert second["order"]["order_id"] == first["order"]["order_id"]
    assert len(second["process_records"]) == len(first["process_records"])


def test_http_tasks_and_decision_routes(
    clean_db, sample_box_registered, tmp_path, monkeypatch
):
    import socket
    import threading
    from http.client import HTTPConnection
    from http.server import ThreadingHTTPServer

    from kanban.web import KanbanRequestHandler
    service = RuntimeService(
        clean_db, _escalating_resolver(), ContentAddressedStore(tmp_path / "cas")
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
            "biz_type": "sample_request",
            "biz_id": "B-http",
            "task_type": "sample_request",
            "task_name": "处理样例请求",
            "task_content": "处理一次样例请求",
            "box_id": BOX_ID,
            "box_task": BOX_TASK,
            "payload": dict(SAMPLE_PAYLOAD),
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

        # 控制台提交任务后按 order_id 回读完整记录（Composer 的同一路径）
        conn.request("GET", f"/api/orders/{order_id}/report")
        response = conn.getresponse()
        record = json.loads(response.read())
        assert response.status == 200
        assert record["order_id"] == order_id
        assert record["box_id"] == BOX_ID
        assert record["subject_ref"] == "B-http"
        assert record["subject_kind"] == "sample_request"
        assert record["intent"] == BOX_TASK
        assert record["status"] == "waiting_external"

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

        conn.request("GET", f"/api/orders/{order_id}/report")
        response = conn.getresponse()
        record = json.loads(response.read())
        assert response.status == 200
        assert record["status"] == "completed"
        assert record["human_decision"]["decision"] == "approve"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
