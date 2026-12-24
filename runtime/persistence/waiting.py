"""读模型与履约操作共用的当前待办判定。过程和结果按 seq 升序传入。"""

from dataclasses import dataclass
from typing import Any, Literal

from runtime.persistence.statuses import BUILTIN_OP_ACCEPTANCE, BUILTIN_OP_FINALIZE


@dataclass(frozen=True)
class OrderAction:
    name: Literal["execute_order", "confirm_order_version", "submit_decision"]
    acceptance: dict[str, Any] | None = None
    result: dict[str, Any] | None = None


def current_action(
    order: dict[str, Any],
    processes: list[dict[str, Any]],
    results: list[dict[str, Any]],
) -> OrderAction | None:
    """只允许解除当前等待。证据缺失或多种待办同时存在时不允许推进。"""
    status = order["order_status"]
    if status not in ("pending", "running", "waiting_external"):
        return None
    ext = order.get("order_ext_json") or {}
    if not isinstance(ext, dict):
        return None
    check = ext.get("version_check")
    version_open = (
        isinstance(check, dict)
        and bool(check)
        and not check.get("confirmed_by")
        and not check.get("confirmed_at")
    )
    pending = ext.get("pending_external")
    active = [p for p in processes if not p.get("is_deleted")]
    waiting = [
        p
        for p in active
        if p["op_id"] == BUILTIN_OP_ACCEPTANCE and p["op_status"] == "waiting"
    ]
    if status in ("pending", "running"):
        if version_open or pending or waiting:
            return None
        return OrderAction("execute_order")
    if version_open:
        if pending or waiting:
            return None
        return OrderAction("confirm_order_version")

    if not isinstance(pending, dict) or pending.get("kind") != "acceptance_decision":
        return None
    if len(waiting) != 1 or waiting[0] is not active[-1]:
        return None
    acceptance = waiting[0]
    content = acceptance.get("input") or {}
    if not isinstance(content, dict) or content.get("escalated_to_human") is not True:
        return None
    # 只接受这次验收所针对的定案产物。同单还可能存在其他操作的输出。
    final = next(
        (p for p in reversed(active) if p["op_id"] == BUILTIN_OP_FINALIZE), None
    )
    if not final or final["op_status"] != "succeeded":
        return None
    artifacts = [
        r
        for r in results
        if not r.get("is_deleted")
        and r["process_record_id"] == final["process_record_id"]
        and r["result_type"] == "artifact"
    ]
    if len(artifacts) != 1:
        return None
    return OrderAction("submit_decision", acceptance, artifacts[0])
