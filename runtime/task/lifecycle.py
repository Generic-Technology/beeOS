"""任务完成判定、状态推进和取消。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from runtime.persistence.database import OrderLock
from runtime.persistence.errors import (
    OrderLockBusy,
    StateConflict,
    TaskNotFound,
)
from runtime.persistence.repository import as_uuid, utcnow
from runtime.persistence.statuses import (
    ORDER_ACTIVE_STATUSES,
    TASK_STATUSES,
    TASK_TERMINAL_STATUSES,
)
from runtime.support.resources import RuntimeResources

_TASK_NON_TERMINAL = tuple(s for s in TASK_STATUSES if s not in TASK_TERMINAL_STATUSES)


def apply_item_outcome(
    resources: RuntimeResources,
    task: dict[str, Any],
    item_status: str,
    *,
    now: datetime,
    conn: Any,
    manual: bool = False,
) -> None:
    """写入子项状态后，在同一事务中汇总任务。人工判定可接回此前失败的任务。"""
    allowed = (
        ("fulfillment_in_progress", "fulfillment_failed")
        if manual
        else ("fulfillment_in_progress",)
    )
    repo = resources.repository

    def transition(
        row: dict[str, Any], target: str, sources: tuple[str, ...]
    ) -> dict[str, Any]:
        return repo.update_task_status(
            row["task_id"],
            expected_version=row["version"],
            from_statuses=sources,
            to_status=target,
            now=now,
            conn=conn,
        )

    if item_status == "failed":
        transition(task, "fulfillment_failed", allowed)
    elif item_status == "completed":
        items = repo.list_items_by_task(task["task_id"], conn=conn)
        if items and all(item["item_status"] == "completed" for item in items):
            updated = transition(task, "fulfillment_completed", allowed)
            transition(updated, "completed", ("fulfillment_completed",))
        elif manual and task["task_status"] == "fulfillment_failed":
            transition(task, "fulfillment_in_progress", ("fulfillment_failed",))


def cancel_task(
    resources: RuntimeResources,
    task_id: Any,
    *,
    reason: str = "",
    cancelled_by: str = "human",
) -> dict[str, Any]:
    """取消非终态任务：停后续调度，未结束履约单与未收口过程记录同事务置 cancelled"""
    tid = as_uuid(task_id)
    detail = resources.repository.get_task_detail(tid)
    if detail is None:
        raise TaskNotFound(f"找不到任务：{task_id}")
    task = detail["task"]
    if task["task_status"] in TASK_TERMINAL_STATUSES:
        raise StateConflict(f"任务已是终态（{task['task_status']}），不能取消")
    active_orders = [
        o for o in detail["orders"] if o["order_status"] in ORDER_ACTIVE_STATUSES
    ]
    locks: list[OrderLock] = []
    try:
        for order in sorted(active_orders, key=lambda o: str(o["order_id"])):
            lock = OrderLock.acquire(resources.database, str(order["order_id"]))
            if lock is None:
                raise OrderLockBusy(
                    f"履约单 {order['order_id']} 正在执行，无法取消任务"
                )
            locks.append(lock)

        now = utcnow()
        with resources.database.transaction() as conn:
            current_task = resources.repository.get_task(tid, conn=conn)
            if current_task["task_status"] in TASK_TERMINAL_STATUSES:
                raise StateConflict(
                    f"任务已是终态（{current_task['task_status']}），不能取消"
                )
            resources.repository.update_task_status(
                tid,
                expected_version=current_task["version"],
                from_statuses=_TASK_NON_TERMINAL,
                to_status="cancelled",
                now=now,
                ext_patch={
                    "cancel": {
                        "reason": reason,
                        "cancelled_by": cancelled_by,
                    }
                },
                conn=conn,
            )
            for order in active_orders:
                current_order = resources.repository.get_order(
                    order["order_id"], conn=conn
                )
                if current_order["order_status"] not in ORDER_ACTIVE_STATUSES:
                    continue
                resources.repository.update_order_status(
                    current_order["order_id"],
                    expected_version=current_order["version"],
                    from_statuses=tuple(ORDER_ACTIVE_STATUSES),
                    to_status="cancelled",
                    now=now,
                    conn=conn,
                )
            resources.repository.cancel_open_process_records_for_task(
                tid,
                at=now,
                error_msg=reason or "任务已取消",
                conn=conn,
            )
    finally:
        for lock in reversed(locks):
            lock.release()
    return resources.get_task_detail(tid)
