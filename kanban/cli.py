"""
kanban.cli - 履约盒子运行面板（CLI）

按 [beebox-design.md §4.2] 实现：
- 只读 + 运维操作
- 显示盒子、履约单、操作、异常与指标
- 实时性 + 历史回溯

数据源为 PostgreSQL 五张表的只读查询层（`RuntimeReadModel` + `build_dashboard`，
需要环境变量 `BEEOS_DATABASE_URL`）。

CLI 输出（终端友好的纯文本）：
  BeeOS Kanban — Operational Dashboard
  ====================================

  Boxes Registered
    - <box_id>
    （当前注册表为空，等新盒子登记）

  Status Counts
    completed:  10
    failed:      2

  Acceptance Outcomes
    accepted:                   8  (80.0%)
    rejected:                   2  (20.0%)

  Recent Fulfillment Orders (last 10)
    order_id        box                 status      acceptance    duration     ops
    --------------  ------------------  ----------  ------------  ----------  ----
    a1b2c3d4-e5f6   sample_box          completed   accepted           120ms     3
    ...

  Active Exceptions
    ⚠ order d4e5f6: status=failed, exceptions=1
"""

from __future__ import annotations

import argparse
import sys
from typing import Any


def render_dashboard(data: dict[str, Any]) -> str:
    """把看板载荷（`kanban.read_model.build_dashboard` 的返回）渲染为纯文本

    Args:
        data: 看板 JSON 载荷（box_filter 已由 `build_dashboard` 应用）
    """
    box_filter = data.get("box_filter")
    lines: list[str] = []
    title = "BeeOS Kanban — Operational Dashboard"
    if box_filter:
        title += f"  [filter: {box_filter}]"
    lines.append(title)
    lines.append("=" * len(title))

    # Boxes
    lines.append("")
    lines.append("  Boxes Registered")
    lines.append("  ----------------")
    boxes = list(data.get("boxes") or [])
    if boxes:
        for box in boxes:
            lines.append(f"  - {box}")
    elif box_filter:
        lines.append("  (no box matches filter)")
    else:
        lines.append("  (no boxes yet)")

    # Status counts
    lines.append("")
    lines.append("  Status Counts")
    lines.append("  -------------")
    status_counts = data.get("status_counts") or {}
    if status_counts:
        for status, count in sorted(status_counts.items()):
            lines.append(f"  {status:20s}  {count}")
    else:
        lines.append("  (no orders yet)")

    # Acceptance
    lines.append("")
    lines.append("  Acceptance Outcomes")
    lines.append("  -------------------")
    acc_counts = data.get("acceptance_counts") or {}
    if acc_counts:
        for status, count in sorted(acc_counts.items()):
            lines.append(f"  {status:20s}  {count}")
    else:
        lines.append("  (no acceptance results yet)")

    # Aggregate metrics
    lines.append("")
    lines.append("  Aggregate Metrics")
    lines.append("  -----------------")
    metrics = data.get("metrics") or {}
    for key, value in metrics.items():
        lines.append(f"  {key:20s}  {value}")

    # Recent orders
    lines.append("")
    lines.append("  Recent Fulfillment Orders (last 10)")
    lines.append("  -----------------------------------")
    recent = list(data.get("recent") or [])
    if recent:
        lines.append(
            f"  {'order_id':14s}  {'box':18s}  {'status':10s}  "
            f"{'acceptance':12s}  {'duration':10s}  {'ops':>4s}"
        )
        lines.append(
            f"  {'-' * 14}  {'-' * 18}  {'-' * 10}  "
            f"{'-' * 12}  {'-' * 10}  {'-' * 4}"
        )
        for r in recent:
            dur = r.get("duration_ms") or 0
            dur_str = f"{dur}ms" if dur > 0 else "<1ms"
            lines.append(
                f"  {str(r['order_id'])[:12]:14s}  "
                f"{r['box_id']!s:18s}  "
                f"{r['status']!s:10s}  "
                f"{(r.get('acceptance_status') or 'pending'):12s}  "
                f"{dur_str:>10s}   "
                f"{(r.get('op_count') or 0):>4d}"
            )
    else:
        lines.append("  (no orders yet)")

    # Active exceptions
    lines.append("")
    lines.append("  Active Exceptions (last 5)")
    lines.append("  --------------------------")
    exceptions = list(data.get("exceptions") or [])
    if exceptions:
        for r in exceptions:
            lines.append(
                f"  ⚠ order {str(r['order_id'])[:8]}: "
                f"box={r['box_id']}, status={r['status']}, "
                f"exceptions={r.get('exception_count') or 0}"
            )
    else:
        lines.append("  (no active exceptions)")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BeeOS Kanban CLI dashboard")
    parser.add_argument(
        "--box",
        default=None,
        help="Filter to a single beeBox (by box_id)",
    )
    args = parser.parse_args(argv)

    import os

    from access.contract import AccessError
    from access.identity import authenticate
    from access.service import AccessService
    from kanban.read_model import build_dashboard
    from runtime.persistence.errors import DatabaseUrlMissing

    try:
        token = os.environ.get("BEEOS_ACCESS_TOKEN")
        actor = authenticate(f"Bearer {token}" if token else None, local=True)
        data = AccessService(actor).view(build_dashboard, box_filter=args.box)
    except (DatabaseUrlMissing, AccessError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(render_dashboard(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
