"""在同一事务内为就绪子项开单。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from runtime.fulfillment.order import new_order
from runtime.persistence.errors import (
    BoxResolutionError,
    TaskNotFound,
)
from runtime.persistence.repository import as_uuid, utcnow
from runtime.persistence.statuses import (
    ORDER_ACTIVE_STATUSES,
    TASK_TERMINAL_STATUSES,
)
from runtime.support.resources import RuntimeResources
from runtime.task.graph import item_box_task, unmet_predecessors


def advance_task(resources: RuntimeResources, task_id: Any) -> dict[str, Any]:
    """把就绪子项开出履约单（`pre_item` 全部验收通过才开单）

    幂等：已有活跃单的子项跳过；任务终态时不做任何事。
    返回任务当前明细（任务 + 全部子项 + 全部履约单）。
    """
    tid = as_uuid(task_id)
    detail = resources.repository.get_task_detail(tid)
    if detail is None:
        raise TaskNotFound(f"找不到任务：{task_id}")
    if detail["task"]["task_status"] in TASK_TERMINAL_STATUSES:
        return detail
    now = utcnow()
    with resources.database.transaction() as conn:
        open_ready_orders(resources, tid, now=now, conn=conn)
    return resources.repository.get_task_detail(tid)


def open_ready_orders(
    resources: RuntimeResources,
    task_id: Any,
    *,
    now: datetime,
    conn: Any,
) -> list[dict[str, Any]]:
    """为就绪子项开单（调用方负责事务）；前置未完成的永不在这里开单"""
    items = resources.repository.list_items_by_task(task_id, conn=conn)
    orders = resources.repository.list_orders_by_task(task_id, conn=conn)
    active = {
        o["task_item_id"] for o in orders if o["order_status"] in ORDER_ACTIVE_STATUSES
    }
    task = resources.repository.get_task(task_id, conn=conn)
    if task is None or task["task_status"] in TASK_TERMINAL_STATUSES:
        return []
    opened: list[dict[str, Any]] = []
    for item in items:
        if item["item_status"] != "pending":
            continue
        if item["task_item_id"] in active:
            continue
        if unmet_predecessors(item, items):
            continue
        box_task = item_box_task(item, orders)
        if not box_task:
            continue
        try:
            binding = resources.resolver(item["beebox_id"], box_task)
        except BoxResolutionError:
            continue
        order = resources.repository.insert_order(
            new_order(item["task_id"], item["task_item_id"], binding, box_task),
            now=now,
            conn=conn,
        )
        opened.append(order)
        active.add(item["task_item_id"])
    return opened
