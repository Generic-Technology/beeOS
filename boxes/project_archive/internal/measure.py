"""boxes.project_archive.internal.measure - 项目档案盒 的实测指标采集

`definition.metrics` 里写的是 target（目标）。目标是承诺，不是事实。
这一层负责从履约历史里把 actual 算出来，让看板显示的每个数字都有出处。

声明的指标（两个）：
- `project_archive_pass_rate` — 最近窗口内验收通过的比例（按 acceptance 算，不按「跑完了」算）
- `project_archive_duration_s` — 最近窗口内跑完的履约平均耗时（秒）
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
    "project_archive_pass_rate": _pass_rate,
    "project_archive_duration_s": _duration_s,
}
