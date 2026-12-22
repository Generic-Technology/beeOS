"""kanban.read_model - 看板只读视图：把五张表的履约记录聚合成 /api/data 的载荷

数据源只有 `runtime.persistence.read_model.RuntimeReadModel`（PostgreSQL 五张表）。
这里只做「盒子目录 + 记录」的聚合：

- 盒子名单来自注册表，不来自运行记录（没跑过的盒子也在看板上，只是计数为 0）；
- 任务列表来自 `beeos_task`（任务名称、状态、子项图），每只盒子只取最近一次履约；
- 每盒统计、最近履约与异常来自履约单记录；
- 顶层聚合排除骨架盒，并把排除名单显式返回。
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Optional

from kanban.trigger import (
    box_context,
    box_meta,
    box_maturity,
    declared_beeline_components,
    declared_beeline_ops,
    list_task_entries,
    registered_box_ids,
)


def _aggregate_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """看板顶层聚合统计（总数 / 通过率 / 平均时长）"""
    total = len(records)
    if total == 0:
        return {"total": 0}

    completed = [r for r in records if r.get("status") == "completed"]
    failed = [r for r in records if r.get("status") == "failed"]
    accepted = [r for r in records if r.get("acceptance_status") == "accepted"]
    rejected = [r for r in records if r.get("acceptance_status") == "rejected"]
    durations = [
        r.get("duration_ms") or 0
        for r in completed
        if (r.get("duration_ms") or 0) > 0
    ]
    avg_duration = sum(durations) / len(durations) if durations else 0

    return {
        "total": total,
        "completed": len(completed),
        "failed": len(failed),
        "accepted": len(accepted),
        "rejected": len(rejected),
        "acceptance_rate": f"{len(accepted) / total * 100:.1f}%",
        "failure_rate": f"{len(failed) / total * 100:.1f}%",
        "avg_duration_ms": int(avg_duration),
    }


def _task_payload(
    task: dict[str, Any],
    records: list[dict[str, Any]],
    registered: set[str],
) -> Optional[dict[str, Any]]:
    """一件任务 → 看板任务卡（盒子清单按履约单归出，每只盒子只取最近一次）"""
    task_id = task.get("task_id")
    task_records = [r for r in records if r.get("task_id") == task_id]
    if not task_records:
        return None

    latest_by_box: dict[str, dict[str, Any]] = {}
    run_counts: dict[str, int] = {}
    for record in task_records:
        run_counts[record["box_id"]] = run_counts.get(record["box_id"], 0) + 1
    for record in sorted(task_records, key=lambda r: r.get("created_at") or ""):
        latest_by_box[record["box_id"]] = record

    boxes = []
    for bid, record in latest_by_box.items():
        boxes.append(
            {
                "box_id": bid,
                "display_name": (box_meta(bid) or {}).get("display_name") or bid,
                "status": record.get("status"),
                "acceptance_status": record.get("acceptance_status"),
                "at": record.get("created_at"),
                "task_run_id": record.get("task_run_id"),
                "task_item_id": record.get("task_item_id"),
                "item_key": record.get("item_key"),
                "runs": run_counts.get(bid, 1),
            }
        )
    boxes.sort(key=lambda b: b.get("at") or "")
    failed = sum(1 for b in boxes if b.get("status") != "completed")
    at = max(
        [r.get("created_at") or "" for r in task_records]
        + [task.get("created_at") or ""]
    )
    items = [
        item for item in (task.get("items") or [])
        if item.get("beebox_id") in registered
    ]
    return {
        "ref": task["biz_id"],
        "kind": task["biz_type"],
        "task_id": task_id,
        "task_type": task.get("task_type"),
        "task_status": task.get("task_status"),
        "label": task.get("task_name") or task["biz_id"],
        "runs": len(task_records),
        "boxes": boxes,
        "items": items,
        "failed": failed,
        # 任务整体状态以任务自己的状态为准：全部子项完成 → done，
        # 其余（进行中 / 失败 / 取消）都归「未完成」。
        "state": "done" if task.get("task_status") == "completed" else "failed",
        "at": at,
    }


def build_dashboard(
    read_model: Any,
    box_filter: Optional[str] = None,
    task_ref: Optional[str] = None,
) -> dict[str, Any]:
    """生成看板 JSON 数据（五张表只读查询层）

    返回 `/api/data` 的载荷形状；只展示已注册
    盒子（BOX_REGISTRY），未注册盒子的历史履约不进入看板。
    `task_ref` = 选中某件任务时的口径：中间只摆这件任务涉及的盒子，
    右栏只给这件任务的轨迹。
    """
    all_boxes = sorted(registered_box_ids())
    registered = set(all_boxes)
    all_records = read_model.list_run_records(box_ids=registered)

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
            r for r in scope_records
            if (r.get("exception_count") or 0) > 0 or r.get("status") == "failed"
        ],
        key=lambda r: r.get("created_at") or "",
        reverse=True,
    )[:5]

    boxes = [b for b in all_boxes if b == box_filter] if box_filter else all_boxes

    tasks: list[dict[str, Any]] = []
    for task in read_model.list_tasks():
        payload = _task_payload(task, all_records, registered)
        if payload is not None:
            tasks.append(payload)
    if box_filter:
        tasks = [
            t for t in tasks
            if any(b["box_id"] == box_filter for b in t["boxes"])
        ]
    tasks.sort(key=lambda t: t.get("at") or "", reverse=True)
    task_map = {t["ref"]: t for t in tasks}
    selected_task = task_map.get(task_ref) if task_ref else None

    box_stats: list[dict[str, Any]] = []
    if box_filter:
        target_boxes = [box_filter]
    elif selected_task:
        target_boxes = [
            b["box_id"] for b in selected_task["boxes"]
            if b["box_id"] in registered
        ]
    else:
        target_boxes = all_boxes
    task_box_runs = {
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
        tr = task_box_runs.get(b)
        box_stats.append(
            {
                "box_id": b,
                "meta": box_meta(b),
                "maturity": box_maturity(b),
                "total": b_total,
                "accepted": b_accepted,
                "rejected": b_rejected,
                "acceptance_rate": b_rate,
                "last_run_at": latest.get("created_at") if latest else None,
                "last_run_status": (
                    latest.get("acceptance_status") if latest else None
                ),
                "last_run_state": latest.get("status") if latest else None,
                "last_run_id": latest.get("task_run_id") if latest else None,
                "task_run": (
                    {
                        "task_run_id": tr.get("task_run_id"),
                        "status": tr.get("status"),
                        "acceptance_status": tr.get("acceptance_status"),
                        "at": tr.get("at"),
                        "runs": tr.get("runs"),
                    }
                    if tr
                    else None
                ),
                "task_entries": list_task_entries(b),
                "box_context": box_context(b, b_records),
            }
        )

    skeleton_boxes = sorted(
        b for b in all_boxes if box_maturity(b) == "skeleton"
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
            tr = task_box_runs.get(b)
            if tr and tr.get("task_run_id"):
                latest = next(
                    (
                        r for r in all_records
                        if r.get("task_run_id") == tr["task_run_id"]
                    ),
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
                "display_name": (box_meta(b) or {}).get("display_name") or b,
                "task_run_id": latest.get("task_run_id"),
                "status": latest.get("status"),
                "acceptance_status": latest.get("acceptance_status"),
                "at": latest.get("created_at"),
                "ops": ops,
                "declared_ops": declared_beeline_ops(
                    b, latest.get("beeline_id")
                ),
                "components": declared_beeline_components(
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
        "metrics": _aggregate_metrics(metrics_records),
        "excluded_skeleton_boxes": excluded,
        "recent": recent_all,
        "exceptions": exceptions,
    }
