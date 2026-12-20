"""tests.fixtures.sample_box.measure - 夹具盒的指标采集算法

**它是一只夹具，不是产品**：只为指标聚合机制的测试提供一份「声明的指标
↔ 采集算法」一一对应的样例。
"""

from __future__ import annotations

from typing import Any

from core import metrics as m


def _pass_rate(records: list[dict[str, Any]]) -> m.Measurement:
    """最近窗口内被验收通过的比例（百分数）"""
    return m.ratio_pct(records, lambda r: r.get("acceptance_status") == "accepted")


def _duration_s(records: list[dict[str, Any]]) -> m.Measurement:
    """最近窗口内已跑完的履约平均耗时（秒）

    `duration_ms == 0` 是「没测到时间」，不是零延迟——排除而不是当样本。
    """
    samples = [
        r["duration_ms"] / 1000.0
        for r in records
        if r.get("status") in ("completed", "rejected")
        and (r.get("duration_ms") or 0) > 0
    ]
    return m.mean(samples)


COMPUTERS: dict[str, m.Computer] = {
    "sample_pass_rate": _pass_rate,
    "sample_duration_ms": _duration_s,
}
