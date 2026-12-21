"""BeeOS Workshop 的只读数据。

体检台通过 GET /api/workshop 读取声明、作业路线、近期指标和体检结论。
前端在 frontend/src/Workshop.tsx，体检规则和守卫共用 runtime/box_health.py。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from kanban.catalog import box_inspection, catalog_inspections
from kanban.trigger import box_metrics_readings
from runtime.box_health import BoxInspection, inspect_box


def _box_payload(inspection: BoxInspection, records: list[dict[str, Any]]) -> dict[str, Any]:
    """一只盒子在工作台页面上的全部内容"""
    d = inspection.definition
    return {
        "box_id": inspection.box_id,
        "version": d.version,
        "description": d.description,
        "display_name": d.display_name or inspection.box_id,
        "value_stream": d.value_stream,
        "role": d.role,
        "maturity": d.result.maturity,
        "artifact_view": d.result.view,
        "tasks": [
            {
                "type": t.type,
                "schema": t.task_schema,
                "trigger": t.trigger or "",
                "beeline_id": t.beeline_id,
                "beeline_version": t.beeline_version,
            }
            for t in d.task
        ],
        "beelines": [
            {
                "id": bid,
                "version": b.version,
                "description": b.description,
                "ops": [
                    {"id": op.op_id, "type": op.type, "leaves_artifact": op.leaves_artifact}
                    for op in b.operations
                ],
            }
            for bid, b in inspection.beelines.items()
        ],
        "acceptance": [
            {"metric": r.metric, "op": r.op, "expected": r.value}
            for r in d.result.acceptance
        ],
        "exceptions": [
            {"condition": e.condition, "action": e.action, "reason": e.reason}
            for e in d.result.exceptions
        ],
        "metrics": box_metrics_readings(inspection.box_id, records),
        "health": inspect_box(inspection).to_dict(),
    }


def _recent_records(source: Any, box_id: str) -> list[dict[str, Any]]:
    """每只盒子最近 20 条履约记录（五张表只读层的 `list_run_records`）"""
    if source is None:
        return []
    if hasattr(source, "list_run_records"):
        return source.list_run_records(box_id=box_id, limit=20)
    return source.list_recent(limit=20, box_id=box_id)


def workshop_payload(source: Any = None) -> dict[str, Any]:
    """从同一次体检结果中提取逐盒明细和目录统计。

    `source` 是五张表只读查询层（`RuntimeReadModel`）；留空表示不读历史，
    指标读数停在「还没测过」（actual 为 None）。
    """
    inspections = catalog_inspections()
    boxes = []
    for inspection in inspections:
        records = _recent_records(source, inspection.box_id)
        boxes.append(_box_payload(inspection, records))

    verdicts = Counter(box["health"]["verdict"] for box in boxes)
    counts = {
        "boxes": len(boxes),
        "failed": verdicts["fail"],
        "unknown": verdicts["unknown"],
        "passed": verdicts["pass"],
    }
    return {
        "title": "BeeOS Workshop",
        "subtitle": "盒子体检台 · 只读",
        "counts": counts,
        "boxes": boxes,
    }


def health_summary(box_id: str) -> dict[str, Any] | None:
    """单只盒子的体检结论（给 API 用）"""
    inspection = box_inspection(box_id)
    return inspect_box(inspection).to_dict() if inspection is not None else None
