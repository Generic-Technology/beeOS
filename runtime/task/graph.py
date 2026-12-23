"""任务子项依赖的合法性、就绪判定与盒子任务标识。"""

from __future__ import annotations

from typing import Any, Optional

from runtime.persistence.errors import IntakeError


def check_item_graph(items: list[dict[str, Any]]) -> None:
    """核对拆解图：键唯一、前置存在、不自指、不成环"""
    keys = [item["item_key"] for item in items]
    if len(set(keys)) != len(keys):
        dup = sorted({k for k in keys if keys.count(k) > 1})
        raise IntakeError(f"item_key 在任务内必须唯一，重复：{dup}")
    known = set(keys)
    for item in items:
        pre = item.get("pre_item") or []
        if not isinstance(pre, (list, tuple)):
            raise IntakeError(f"子项 {item['item_key']!r} 的 pre_item 必须是列表")
        for key in pre:
            if key not in known:
                raise IntakeError(
                    f"子项 {item['item_key']!r} 的前置子项 {key!r} 不在本次拆解里"
                )
            if key == item["item_key"]:
                raise IntakeError(f"子项 {item['item_key']!r} 不能依赖自己")
        handoff = item.get("handoff") or {}
        if not isinstance(handoff, dict):
            raise IntakeError(
                f"子项 {item['item_key']!r} 的 handoff 必须是「字段 → 上游 item_key」的对象"
            )
        for field_name, source_key in handoff.items():
            if source_key not in pre:
                raise IntakeError(
                    f"子项 {item['item_key']!r} 的 handoff 字段 {field_name!r} "
                    f"指向 {source_key!r}，但 {source_key!r} 不在它的 pre_item 里——"
                    "交接来源必须是它明确依赖的前置子项"
                )

    # 成环检测（三色 DFS）
    graph = {item["item_key"]: list(item.get("pre_item") or []) for item in items}
    color: dict[str, int] = {}

    def _visit(node: str, trail: list[str]) -> None:
        color[node] = 1
        for dep in graph[node]:
            if color.get(dep) == 1:
                cycle = (
                    trail[trail.index(dep) :] + [dep] if dep in trail else [node, dep]
                )
                raise IntakeError("pre_item 依赖成环：" + " → ".join([*cycle]))
            if color.get(dep, 0) == 0:
                _visit(dep, trail + [dep])
        color[node] = 2

    for key in graph:
        if color.get(key, 0) == 0:
            _visit(key, [key])


def item_box_task(item: dict[str, Any], orders: list[dict[str, Any]]) -> Optional[str]:
    ext = item.get("item_ext_json") or {}
    if isinstance(ext, dict) and ext.get("box_task"):
        return str(ext["box_task"])
    for order in reversed(
        [o for o in orders if o["task_item_id"] == item["task_item_id"]]
    ):
        oext = order.get("order_ext_json") or {}
        if isinstance(oext, dict) and oext.get("box_task"):
            return str(oext["box_task"])
    return None


def unmet_predecessors(
    item: dict[str, Any], items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    by_id = {row["task_item_id"]: row for row in items}
    unmet: list[dict[str, Any]] = []
    for pre_id in item.get("pre_item") or []:
        upstream = by_id.get(pre_id)
        if upstream is None or upstream["item_status"] != "completed":
            unmet.append(upstream or {"task_item_id": pre_id, "item_status": "missing"})
    return unmet
