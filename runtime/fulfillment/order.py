"""履约单版本锁定、确认和重新开单。"""

from __future__ import annotations

import uuid as uuid_module
from typing import Any, Optional

from runtime.persistence.errors import (
    BoxResolutionError,
    ItemNotFound,
    StateConflict,
)
from runtime.persistence.repository import as_uuid, utcnow
from runtime.persistence.statuses import TASK_TERMINAL_STATUSES
from runtime.persistence.waiting import current_action
from runtime.support.resources import BoxBinding, RuntimeResources
from runtime.task.graph import item_box_task, unmet_predecessors


def new_order(
    task_id: Any,
    item_id: Any,
    binding: BoxBinding,
    box_task: str,
) -> dict[str, Any]:
    """首次受理、依赖就绪和重新履约都在开单时锁定盒子及路线版本。"""
    return {
        "order_id": uuid_module.uuid4(),
        "task_id": task_id,
        "task_item_id": item_id,
        "beebox_id": binding.beebox_id,
        "beebox_version": binding.beebox_version,
        "beeline_id": binding.beeline_id,
        "beeline_version": binding.beeline_version,
        "order_ext_json": {"box_task": box_task},
    }


def locked_version_mismatch(
    order: dict[str, Any], binding: BoxBinding
) -> Optional[str]:
    problems: list[str] = []
    if binding.beebox_id != order["beebox_id"]:
        problems.append(
            f"beebox_id 锁定了 {order['beebox_id']}，当前解析到 {binding.beebox_id}"
        )
    if binding.beebox_version != order["beebox_version"]:
        problems.append(
            f"beebox_version 锁定了 v{order['beebox_version']}，"
            f"当前解析到 v{binding.beebox_version}"
        )
    if binding.beeline_id != order["beeline_id"]:
        problems.append(
            f"beeline_id 锁定了 {order['beeline_id']}，当前解析到 {binding.beeline_id}"
        )
    if binding.beeline_version != order["beeline_version"]:
        problems.append(
            f"beeline_version 锁定了 v{order['beeline_version']}，"
            f"当前解析到 v{binding.beeline_version}"
        )
    return "；".join(problems) if problems else None


def wait_for_version_check(
    resources: RuntimeResources,
    order: dict[str, Any],
    item: dict[str, Any],
    reason: str,
    *,
    resolved: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """版本不一致/不可解析：不静默升级，履约单进入待核对并记录原因"""
    now = utcnow()
    check = {
        "reason": reason,
        "checked_at": now.isoformat(),
        "locked": {
            "beebox_id": order["beebox_id"],
            "beebox_version": order["beebox_version"],
            "beeline_id": order["beeline_id"],
            "beeline_version": order["beeline_version"],
        },
        "resolved": resolved,
        "previous": {
            "order_status": order["order_status"],
            "item_status": item["item_status"],
        },
    }
    with resources.database.transaction() as conn:
        resources.repository.update_order_status(
            order["order_id"],
            expected_version=order["version"],
            from_statuses=("pending", "running"),
            to_status="waiting_external",
            now=now,
            ext_patch={"version_check": check},
            conn=conn,
        )
        if item["item_status"] in ("pending", "in_progress", "failed"):
            resources.repository.update_item_status(
                item["task_item_id"],
                expected_version=item["version"],
                from_statuses=("pending", "in_progress", "failed"),
                to_status="waiting_external",
                now=now,
                conn=conn,
            )
    return resources.repository.get_state(order["order_id"])


def confirm_order_version(
    resources: RuntimeResources,
    order_id: Any,
    *,
    confirmed_by: str = "human",
    note: str = "",
) -> dict[str, Any]:
    """人工确认版本核对：采用当前解析到的版本并让履约单回到待执行"""
    normalized = str(as_uuid(order_id))
    with resources.database.order_lock(normalized):
        oid = as_uuid(order_id)
        state = resources.repository.get_state(oid)
        order = state["order"]
        if order["order_status"] != "waiting_external":
            raise StateConflict(
                f"履约单不在待核对状态（order_status={order['order_status']!r}）"
            )
        action = current_action(order, state["process_records"], state["result_records"])
        if action is None or action.name != "confirm_order_version":
            raise StateConflict("当前没有待确认的版本核对")
        ext = order["order_ext_json"]
        check = ext["version_check"]
        box_task = ext.get("box_task")
        if not box_task:
            raise StateConflict("履约单缺少 box_task，无法解析版本")
        try:
            binding = resources.resolver(order["beebox_id"], box_task)
        except BoxResolutionError as exc:
            raise StateConflict(f"当前仍无法解析履约目标：{exc}") from exc

        previous = check.get("previous") or {}
        previous_item_status = previous.get("item_status")
        restore_item = (
            previous_item_status
            if previous_item_status in ("pending", "in_progress", "failed")
            else "pending"
        )
        now = utcnow()
        with resources.database.transaction() as conn:
            current_order = resources.repository.get_order(oid, conn=conn)
            current_item = resources.repository.get_item(
                current_order["task_item_id"], conn=conn
            )
            resources.repository.update_order_versions(
                oid,
                expected_version=current_order["version"],
                beebox_version=binding.beebox_version,
                beeline_id=binding.beeline_id,
                beeline_version=binding.beeline_version,
                to_status="pending",
                ext_patch={
                    "version_check": {
                        **check,
                        "confirmed_by": confirmed_by,
                        "confirmed_note": note,
                        "confirmed_at": now.isoformat(),
                        "confirmed_versions": {
                            "beebox_id": binding.beebox_id,
                            "beebox_version": binding.beebox_version,
                            "beeline_id": binding.beeline_id,
                            "beeline_version": binding.beeline_version,
                        },
                    }
                },
                now=now,
                conn=conn,
            )
            if current_item["item_status"] == "waiting_external":
                resources.repository.update_item_status(
                    current_item["task_item_id"],
                    expected_version=current_item["version"],
                    from_statuses=("waiting_external",),
                    to_status=restore_item,
                    now=now,
                    conn=conn,
                )
    return resources.repository.get_state(order_id)


def open_refill_order(
    resources: RuntimeResources,
    task_item_id: Any,
    *,
    box_task: Optional[str] = None,
    beebox_version: Optional[int] = None,
    beeline_version: Optional[int] = None,
) -> dict[str, Any]:
    """在同一子项下新建重新履约的履约单（重新解析并锁定当前版本）"""
    item_id = as_uuid(task_item_id)
    item = resources.repository.get_item(item_id)
    if item is None:
        raise ItemNotFound(f"找不到任务子项：{task_item_id}")
    task = resources.repository.get_task(item["task_id"])
    if task["task_status"] in TASK_TERMINAL_STATUSES:
        raise StateConflict(f"任务已是终态（{task['task_status']}），不能重新履约开单")
    if item.get("pre_item"):
        unmet = unmet_predecessors(
            item, resources.repository.list_items_by_task(item["task_id"])
        )
        if unmet:
            raise StateConflict(
                "前置子项尚未全部验收通过，不能重新履约开单："
                + "、".join(
                    f"{u.get('item_key') or u['task_item_id']}({u['item_status']})"
                    for u in unmet
                )
            )
    existing = resources.repository.get_active_order_for_item(item_id)
    if existing is not None:
        return {
            "created": False,
            "order": existing,
            "item": item,
            "task": task,
        }
    if item["item_status"] != "failed":
        raise StateConflict(
            f"只有 failed 子项可以重新履约开单（当前 {item['item_status']!r}）"
        )
    if box_task is None:
        box_task = item_box_task(
            item, resources.repository.list_orders_by_item(item_id)
        )
    if not box_task:
        raise StateConflict("找不到该子项的 box_task，必须显式给出")
    try:
        binding = resources.resolver(item["beebox_id"], box_task)
    except BoxResolutionError as exc:
        raise StateConflict(f"无法解析履约目标：{exc}") from exc
    if beebox_version is not None and int(beebox_version) != binding.beebox_version:
        raise StateConflict(
            f"beebox_version 不一致：要求 v{beebox_version}，"
            f"当前解析到 v{binding.beebox_version}"
        )
    if beeline_version is not None and int(beeline_version) != binding.beeline_version:
        raise StateConflict(
            f"beeline_version 不一致：要求 v{beeline_version}，"
            f"当前解析到 v{binding.beeline_version}"
        )

    now = utcnow()
    with resources.database.transaction() as conn:
        current_item = resources.repository.get_item(item_id, conn=conn)
        if current_item["item_status"] != "failed":
            raise StateConflict(
                f"子项状态已变化（{current_item['item_status']!r}），不能重新履约开单"
            )
        existing_now = resources.repository.get_active_order_for_item(
            item_id, conn=conn
        )
        if existing_now is not None:
            return {
                "created": False,
                "order": existing_now,
                "item": current_item,
                "task": resources.repository.get_task(item["task_id"], conn=conn),
            }
        replacement = resources.repository.insert_order(
            new_order(item["task_id"], item_id, binding, box_task),
            now=now,
            conn=conn,
        )
        updated_item = resources.repository.update_item_status(
            item_id,
            expected_version=current_item["version"],
            from_statuses=("failed",),
            to_status="in_progress",
            now=now,
            conn=conn,
        )
        current_task = resources.repository.get_task(item["task_id"], conn=conn)
        if current_task["task_status"] == "fulfillment_failed":
            resources.repository.update_task_status(
                current_task["task_id"],
                expected_version=current_task["version"],
                from_statuses=("fulfillment_failed",),
                to_status="fulfillment_in_progress",
                now=now,
                conn=conn,
            )
    return {
        "created": True,
        "order": replacement,
        "item": updated_item,
        "task": resources.repository.get_task(item["task_id"]),
    }
