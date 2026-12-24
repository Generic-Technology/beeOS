"""从履约历史中选取最近的窗口，计算盒子声明的指标。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.beebox import BeeBoxDefinition
from core.internal.metrics import Computer, declared

WINDOW = 20


def recent_records(
    records: list[dict[str, Any]], window: int = WINDOW
) -> list[dict[str, Any]]:
    """最近 window 条履约记录，按时间正序返回"""
    ordered = sorted(records, key=lambda r: r.get("created_at") or "", reverse=True)
    return list(reversed(ordered[:window]))


def measure(
    definition: BeeBoxDefinition,
    records: list[dict[str, Any]],
    computers: Mapping[str, Computer],
    *,
    window: int = WINDOW,
) -> list[dict[str, Any]]:
    """把声明的指标和历史实测合成看板可渲染的读数

    Returns:
        [{name, definition, target, unit, actual, sample_size, window, at}]
        actual 为 None 表示窗口内没有足够样本——这不是 0，
        是「还没测过」，看板上两者必须长得不一样。
    """
    sample = recent_records(records, window)
    readings: list[dict[str, Any]] = []

    for metric in declared(definition):
        computer = computers.get(metric.name)
        if computer is None:
            continue  # 不在读数里出现；由 unwired() 负责点名报错
        actual, sample_size = computer(sample)
        readings.append(
            {
                "name": metric.name,
                "definition": metric.definition,
                "target": metric.target,
                "unit": metric.unit,
                "direction": metric.direction,
                "actual": actual,
                "sample_size": sample_size,
                "window": window,
                "at": sample[-1].get("created_at") if sample else None,
            }
        )

    return readings
