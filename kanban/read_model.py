"""kanban.read_model - 看板只读视图：把五张表的履约记录聚合成 /api/data 的载荷

数据源只有 `runtime.persistence.read_model.RuntimeReadModel`（PostgreSQL 五张表）。
这里只做「盒子目录 + 记录」的聚合：

- 盒子名单来自注册表，不来自运行记录（没跑过的盒子也在看板上，只是计数为 0）；
- 任务列表来自 `beeos_task`（任务名称、状态、子项图），分别保留每只盒子、每个子项最近一次履约；
- 每盒统计、最近履约与异常来自履约单记录；
- 顶层聚合排除骨架盒，并把排除名单显式返回。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from runtime.reporting import aggregate_metrics, task_state


def _display_metrics(records):
    metrics = aggregate_metrics(records)
    for field in ("acceptance_rate", "failure_rate"):
        if field in metrics:
            metrics[field] = f"{metrics[field]:.1%}"
    return metrics


def _task_payload(
    task: dict[str, Any],
    task_records: list[dict[str, Any]],
    registered: set[str],
    catalog,
) -> dict[str, Any] | None:
    """一件任务 → 看板任务卡（流程图按盒子聚合，验收按子项保留最新交付）"""
    task_id = task.get("task_id")
    if not task_records:
        return None

    latest_by_box: dict[str, dict[str, Any]] = {}
    latest_by_item: dict[str, dict[str, Any]] = {}
    order_counts = Counter(record["box_id"] for record in task_records)
    item_counts = Counter(record.get("task_item_id") for record in task_records)
    # list_order_records 按创建时间和单号降序，首条即最近一次。
    for record in task_records:
        bid = record["box_id"]
        item_id = record.get("task_item_id")
        if bid in latest_by_box and (not item_id or item_id in latest_by_item):
            continue
        order = {
            "box_id": bid,
            "display_name": (catalog.box_meta(bid) or {}).get("display_name") or bid,
            "status": record.get("status"),
            "acceptance_status": record.get("acceptance_status"),
            "at": record.get("created_at"),
            "order_id": record.get("order_id"),
            "task_item_id": item_id,
            "item_key": record.get("item_key"),
            "order_count": order_counts[bid],
            "has_exception": bool(record.get("exception_count") or record.get("rejection_class")),
        }
        latest_by_box.setdefault(bid, order)
        if item_id:
            latest_by_item.setdefault(item_id, {**order, "order_count": item_counts[item_id]})

    boxes = list(latest_by_box.values())
    boxes.sort(key=lambda b: b.get("at") or "")
    failed = sum(1 for b in boxes if b.get("status") in ("failed", "rejected"))
    at = max(
        [r.get("created_at") or "" for r in task_records]
        + [task.get("created_at") or ""]
    )
    items = [
        {**item, "latest_order": latest_by_item.get(item.get("task_item_id"))}
        for item in (task.get("items") or [])
        if item.get("beebox_id") in registered
    ]
    summary = task.get("summary") or {
        "state": task_state(task.get("task_status"), task.get("orders") or [])
    }
    return {
        "ref": task["biz_id"],
        "kind": task["biz_type"],
        "task_id": task_id,
        "organization_id": task.get("organization_id"),
        "creator_type": task.get("creator_type"),
        "creator_id": task.get("creator_id"),
        "task_type": task.get("task_type"),
        "task_status": task.get("task_status"),
        "label": task.get("task_name") or task["biz_id"],
        "order_count": len(task_records),
        "boxes": boxes,
        "items": items,
        "failed": failed,
        **summary,
        "at": at,
    }


def build_dashboard(
    read_model: Any,
    box_filter: str | None = None,
    task_ref: str | None = None,
    *,
    catalog=None,
    task_id=None,
    task_kind=None,
) -> dict[str, Any]:
    """生成看板 JSON 数据（五张表只读查询层）

    返回 `/api/data` 的载荷形状；只展示已注册
    盒子（BOX_REGISTRY），未注册盒子的历史履约不进入看板。
    `task_ref` = 选中某件任务时的口径：中间只摆这件任务涉及的盒子，
    右栏只给这件任务的轨迹。
    """
    if catalog is None:
        from bootstrap import catalog
    all_boxes = sorted(catalog.registered_box_ids())
    registered = set(all_boxes)
    all_records = read_model.list_order_records(box_ids=registered) if registered else []

    scope_records = (
        [r for r in all_records if r["box_id"] == box_filter]
        if box_filter
        else all_records
    )

    status_counts = dict(Counter(r["status"] for r in scope_records))
    acceptance_counts = dict(
        Counter(r.get("acceptance_status") or "pending" for r in scope_records)
    )

    recent_all = scope_records[:10]

    exceptions = sorted(
        [
            r
            for r in scope_records
            if (r.get("exception_count") or 0) > 0 or r.get("status") == "failed"
        ],
        key=lambda r: r.get("created_at") or "",
        reverse=True,
    )[:5]

    boxes = [b for b in all_boxes if b == box_filter] if box_filter else all_boxes

    by_task = defaultdict(list)
    for record in all_records:
        by_task[record.get("task_id")].append(record)
    tasks: list[dict[str, Any]] = []
    for task in read_model.list_tasks() if all_records else []:
        payload = _task_payload(task, by_task.get(task["task_id"], []), registered, catalog)
        if payload is not None:
            tasks.append(payload)
    if box_filter:
        tasks = [t for t in tasks if any(b["box_id"] == box_filter for b in t["boxes"])]
    tasks.sort(key=lambda t: t.get("at") or "", reverse=True)
    if task_id:
        matches = [t for t in tasks if t["task_id"] == task_id]
    else:
        matches = [
            t
            for t in tasks
            if t["ref"] == task_ref and (not task_kind or t["kind"] == task_kind)
        ]
    selected_task = matches[0] if len(matches) == 1 else None

    box_stats: list[dict[str, Any]] = []
    if box_filter:
        target_boxes = boxes
    elif selected_task:
        target_boxes = [
            b["box_id"] for b in selected_task["boxes"] if b["box_id"] in registered
        ]
    else:
        target_boxes = all_boxes
    task_box_orders = {
        b["box_id"]: b for b in (selected_task["boxes"] if selected_task else [])
    }
    for b in target_boxes:
        b_records = [r for r in all_records if r["box_id"] == b]
        b_total = len(b_records)
        b_accepted = sum(
            1 for r in b_records if r.get("acceptance_status") == "accepted"
        )
        b_rejected = sum(
            1 for r in b_records if r.get("acceptance_status") == "rejected"
        )
        b_rate = f"{b_accepted / b_total * 100:.1f}%" if b_total > 0 else "0.0%"
        latest = b_records[0] if b_records else None
        order = task_box_orders.get(b)
        box_stats.append(
            {
                "box_id": b,
                "meta": catalog.box_meta(b),
                "maturity": catalog.box_maturity(b),
                "total": b_total,
                "accepted": b_accepted,
                "rejected": b_rejected,
                "acceptance_rate": b_rate,
                "last_order_at": latest.get("created_at") if latest else None,
                "last_order_status": latest.get("status") if latest else None,
                "last_order_acceptance_status": (
                    latest.get("acceptance_status") if latest else None
                ),
                "last_order_id": latest.get("order_id") if latest else None,
                "order": (
                    {
                        "order_id": order.get("order_id"),
                        "status": order.get("status"),
                        "acceptance_status": order.get("acceptance_status"),
                        "at": order.get("at"),
                        "order_count": order.get("order_count"),
                    }
                    if order
                    else None
                ),
                "task_entries": catalog.list_task_entries(b),
                "box_context": catalog.box_context(b, b_records),
            }
        )

    skeleton_boxes = sorted(
        b for b in all_boxes if catalog.box_maturity(b) == "skeleton"
    )
    live_box_ids = [b for b in all_boxes if b not in set(skeleton_boxes)]
    if box_filter:
        excluded: list[str] = []
        metrics_records = scope_records if box_filter in registered else []
    else:
        excluded = skeleton_boxes
        live = set(live_box_ids)
        metrics_records = [r for r in all_records if r["box_id"] in live]

    op_trails: list[dict[str, Any]] = []
    for b in target_boxes:
        latest = None
        if selected_task:
            order = task_box_orders.get(b)
            if order and order.get("order_id"):
                latest = next(
                    (r for r in all_records if r.get("order_id") == order["order_id"]),
                    None,
                )
        else:
            b_records = [r for r in all_records if r["box_id"] == b]
            latest = b_records[0] if b_records else None
        if latest is None:
            continue
        ops = latest.get("op_trace") or []
        op_trails.append(
            {
                "box_id": b,
                "display_name": (catalog.box_meta(b) or {}).get("display_name") or b,
                "order_id": latest.get("order_id"),
                "status": latest.get("status"),
                "acceptance_status": latest.get("acceptance_status"),
                "at": latest.get("created_at"),
                "ops": ops,
                "declared_ops": catalog.declared_beeline_ops(
                    b, latest.get("beeline_id")
                ),
                "components": catalog.declared_beeline_components(
                    b, latest.get("beeline_id")
                ),
                "plugins": latest.get("plugin_trace") or [],
                "has_plugin_trace": "plugin_trace" in latest,
                "has_trace": bool(ops),
                "subject_ref": latest.get("subject_ref"),
                "subject_kind": latest.get("subject_kind"),
            }
        )

    return {
        "box_filter": box_filter,
        "task_filter": selected_task["ref"] if selected_task else None,
        "tasks": tasks,
        "boxes": boxes,
        "box_stats": box_stats,
        "op_trails": op_trails,
        "status_counts": status_counts,
        "acceptance_counts": acceptance_counts,
        "metrics": _display_metrics(metrics_records),
        "excluded_skeleton_boxes": excluded,
        "recent": recent_all,
        "exceptions": exceptions,
    }
