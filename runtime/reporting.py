"""面向各入口的履约汇总。原始任务状态保留在 task_status。"""

from collections import Counter
from typing import Any


def task_state(status: str, orders: list[dict[str, Any]]) -> str:
    if status == "completed":
        return "done"
    if status == "cancelled":
        return "cancelled"
    if status in {"fulfillment_failed", "evaluation_failed"}:
        return "failed"
    if status == "fulfillment_paused" or any(
        row["order_status"] == "waiting_external" for row in orders
    ):
        return "waiting"
    return "in_progress"


def task_summary(task: dict, items: list[dict], orders: list[dict]) -> dict:
    """子项可以重新开单，各自的状态计数不可相互替代。"""
    return {
        "state": task_state(task["task_status"], orders),
        "item_counts": dict(Counter(item["item_status"] for item in items)),
        "order_counts": dict(Counter(order["order_status"] for order in orders)),
    }


def aggregate_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """看板顶层聚合统计（总数 / 通过率 / 平均时长）"""
    total = len(records)
    if total == 0:
        return {"total": 0}

    completed = [r for r in records if r.get("status") == "completed"]
    failed = [r for r in records if r.get("status") == "failed"]
    accepted = [r for r in records if r.get("acceptance_status") == "accepted"]
    rejected = [r for r in records if r.get("acceptance_status") == "rejected"]
    durations = [
        r.get("duration_ms") or 0 for r in completed if (r.get("duration_ms") or 0) > 0
    ]
    avg_duration = sum(durations) / len(durations) if durations else 0

    return {
        "total": total,
        "completed": len(completed),
        "failed": len(failed),
        "accepted": len(accepted),
        "rejected": len(rejected),
        "acceptance_rate": len(accepted) / total,
        "failure_rate": len(failed) / total,
        "avg_duration_ms": int(avg_duration),
    }
