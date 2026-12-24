"""人工判定接回，将决定和验收记录在同一事务中收口。"""

from __future__ import annotations

from typing import Any, Optional

from runtime.fulfillment.scheduler import open_ready_orders
from runtime.persistence.errors import StateConflict
from runtime.persistence.repository import as_uuid, utcnow
from runtime.persistence.statuses import BUILTIN_OP_DECISION
from runtime.persistence.waiting import current_action
from runtime.support.resources import RuntimeResources
from runtime.task.lifecycle import apply_item_outcome

HUMAN_DECISIONS = ("approve", "reject")


def decide_order(
    resources: RuntimeResources,
    order_id: Any,
    decision: str,
    *,
    note: str = "",
    decided_by: str = "human",
    result_record_id: Optional[Any] = None,
) -> dict[str, Any]:
    """把 waiting_external 的履约单按人工判定接回（approve / reject）"""
    decision = (decision or "").strip().lower()
    if decision not in HUMAN_DECISIONS:
        raise ValueError(
            f"判定不认识：{decision!r}（只认 {'、'.join(HUMAN_DECISIONS)}）"
        )
    normalized = str(as_uuid(order_id))
    with resources.database.order_lock(normalized):
        return _decide_locked(
            resources,
            normalized,
            decision,
            note=note,
            decided_by=decided_by,
            result_record_id=result_record_id,
        )


def _decide_locked(
    resources: RuntimeResources,
    order_id: str,
    decision: str,
    *,
    note: str,
    decided_by: str,
    result_record_id: Optional[Any],
) -> dict[str, Any]:
    oid = as_uuid(order_id)
    state = resources.repository.get_state(oid)
    order = state["order"]
    if order["order_status"] != "waiting_external":
        raise StateConflict(
            f"履约单不在等待外部处理（order_status={order['order_status']!r}）"
        )
    action = current_action(order, state["process_records"], state["result_records"])
    if (
        action is None
        or action.name != "submit_decision"
        or action.acceptance is None
        or action.result is None
    ):
        raise StateConflict("当前没有可判定的人工验收待办")
    acceptance_record = action.acceptance
    chosen_result_id = str(action.result["result_record_id"])
    if result_record_id is not None and str(as_uuid(result_record_id)) != chosen_result_id:
        raise StateConflict("指定的结果不属于当前验收待办")

    approved = decision == "approve"
    now = utcnow()
    decision_input = {
        "decision": decision,
        "decided_by": decided_by,
        "note": note,
        "result_record_id": chosen_result_id,
        "acceptance_process_record_id": str(acceptance_record["process_record_id"]),
    }
    with resources.database.transaction() as conn:
        current_order = resources.repository.get_order(oid, conn=conn)
        current_item = resources.repository.get_item(
            current_order["task_item_id"], conn=conn
        )
        current_task = resources.repository.get_task(
            current_order["task_id"], conn=conn
        )

        # @decision：人工决定本身作为一条新的操作记录写入
        decision_record = resources.repository.start_process_record(
            oid,
            BUILTIN_OP_DECISION,
            input=decision_input,
            now=now,
            conn=conn,
        )
        resources.repository.finish_process_record(
            decision_record["process_record_id"],
            status="succeeded",
            finished_at=now,
            allowed_from=("running",),
            conn=conn,
        )

        # 同一事务内把对应的 @acceptance 从 waiting 收口
        resources.repository.finish_process_record(
            acceptance_record["process_record_id"],
            status="succeeded" if approved else "rejected",
            finished_at=now,
            error_code=None if approved else "human_rejected",
            error_msg=None if approved else (note or "人工判定拒绝"),
            ext_patch={
                "human_decision": {
                    "decision": decision,
                    "decided_by": decided_by,
                    "note": note,
                    "decision_record_id": str(decision_record["process_record_id"]),
                    "result_record_id": chosen_result_id,
                }
            },
            allowed_from=("waiting",),
            conn=conn,
        )

        resources.repository.update_order_status(
            oid,
            expected_version=current_order["version"],
            from_statuses=("waiting_external",),
            to_status="completed" if approved else "rejected",
            now=now,
            ext_patch={"pending_external": None},
            conn=conn,
        )
        resources.repository.update_item_status(
            current_item["task_item_id"],
            expected_version=current_item["version"],
            from_statuses=("waiting_external",),
            to_status="completed" if approved else "failed",
            now=now,
            conn=conn,
        )
        apply_item_outcome(
            resources,
            current_task,
            "completed" if approved else "failed",
            now=now,
            conn=conn,
            manual=True,
        )
        if approved:
            open_ready_orders(resources, current_task["task_id"], now=now, conn=conn)
    return resources.repository.get_state(order_id)
