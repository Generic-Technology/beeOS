"""BeeOS Workshop 的只读数据。

体检台通过 GET /api/workshop 读取声明、接线、近期指标和体检结论。
前端在 frontend/src/Workshop.tsx，体检规则和守卫共用 runtime/box_health.py。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from fulfillment_scopes import (
    box_wiring,
    fulfillment_scope_display_name,
    fulfillment_scopes_of,
)
from kanban.catalog import box_inspection, catalog_inspections
from kanban.trigger import box_metrics_readings
from runtime.box_health import BoxInspection, inspect_box


def _box_payload(inspection: BoxInspection, records: list[dict[str, Any]]) -> dict[str, Any]:
    """一只盒子在工作台页面上的全部内容"""
    d = inspection.definition
    # **接线从协作边界声明读**（`fulfillment_scopes/<边界>/`）——不再从盒子自己的字段读。
    # 那份字段已经退休：照抄它会漏掉真实依赖，而两份事实并存必然漂。
    wiring = box_wiring(inspection.box_id)
    box_fulfillment_scopes = fulfillment_scopes_of(inspection.box_id)
    return {
        "box_id": inspection.box_id,
        "version": d.version,
        "description": d.description,
        "display_name": d.display_name or inspection.box_id,
        "value_stream": d.value_stream,
        "role": d.role,
        "fulfillment_scope": fulfillment_scope_display_name(
            box_fulfillment_scopes[0] if box_fulfillment_scopes else ""
        ),
        "maturity": d.result.maturity,
        "artifact_view": d.result.view,
        "handoffs": list(wiring["handoffs"]),
        "feedback": list(wiring["feedback"]),
        "archive": list(wiring["archive"]),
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


def workshop_payload(store: Any = None) -> dict[str, Any]:
    """从同一次体检结果中提取逐盒明细和目录统计。"""
    inspections = catalog_inspections()
    boxes = []
    for inspection in inspections:
        records = (
            store.list_recent(limit=20, box_id=inspection.box_id)
            if store is not None else []
        )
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
