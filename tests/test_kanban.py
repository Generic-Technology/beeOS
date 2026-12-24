"""tests.test_kanban - 看板 CLI 渲染

看板数据来自 PostgreSQL 五张表的只读查询层
（`RuntimeReadModel` + `build_dashboard`，由 `tests/test_read_model.py` 覆盖）。

本文件只盯 CLI：
- `render_dashboard`：把看板载荷渲染为纯文本（空看板 / 有数据 / 过滤 / 异常）
- `kanban.cli.main`：未配 `BEEOS_DATABASE_URL` 时明确报错返回 2；
  配上后输出五张表里的真实看板
"""

from __future__ import annotations

from kanban.cli import main, render_dashboard
import pytest

from tests.pg_support import clean_db, pg_database, requires_pg  # noqa: F401


pytestmark = pytest.mark.usefixtures("trusted_local_access")


def _empty_dashboard() -> dict:
    """`build_dashboard` 在空库上的载荷形状"""
    return {
        "box_filter": None,
        "task_filter": None,
        "tasks": [],
        "boxes": [],
        "box_stats": [],
        "op_trails": [],
        "status_counts": {},
        "acceptance_counts": {},
        "metrics": {"total": 0},
        "excluded_skeleton_boxes": [],
        "recent": [],
        "exceptions": [],
    }


class TestKanbanRender:
    def test_empty_dashboard(self):
        out = render_dashboard(_empty_dashboard())
        assert "BeeOS Kanban" in out
        assert "(no boxes yet)" in out
        assert "(no orders yet)" in out
        assert "(no acceptance results yet)" in out
        assert "(no active exceptions)" in out

    def test_dashboard_with_data(self):
        data = _empty_dashboard()
        data.update(
            {
                "boxes": ["sample_box"],
                "status_counts": {"completed": 1},
                "acceptance_counts": {"accepted": 1},
                "metrics": {
                    "total": 1,
                    "completed": 1,
                    "accepted": 1,
                    "acceptance_rate": "100.0%",
                },
                "recent": [
                    {
                        "order_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
                        "box_id": "sample_box",
                        "status": "completed",
                        "acceptance_status": "accepted",
                        "duration_ms": 120,
                        "op_count": 3,
                    }
                ],
            }
        )
        out = render_dashboard(data)
        assert "BeeOS Kanban" in out
        assert "sample_box" in out
        assert "completed" in out
        assert "Boxes Registered" in out
        assert "Recent Fulfillment Orders" in out
        assert "order_id" in out
        assert "Aggregate Metrics" in out
        assert "a1b2c3d4-e5f" in out
        assert "120ms" in out
        assert "3" in out

    def test_dashboard_shows_acceptance_outcomes(self):
        data = _empty_dashboard()
        data.update({"acceptance_counts": {"accepted": 2, "rejected": 1}})
        out = render_dashboard(data)
        assert "Acceptance Outcomes" in out
        assert "accepted" in out
        assert "rejected" in out

    def test_sub_millisecond_duration_reads_as_lt_1ms(self):
        data = _empty_dashboard()
        data.update(
            {
                "recent": [
                    {
                        "order_id": "order-0001",
                        "box_id": "sample_box",
                        "status": "completed",
                        "acceptance_status": None,
                        "duration_ms": 0,
                        "op_count": 0,
                    }
                ]
            }
        )
        out = render_dashboard(data)
        assert "<1ms" in out
        assert "pending" in out, "还没验收的履约不能显示成 accepted"

    def test_filter_and_exceptions_are_rendered(self):
        data = _empty_dashboard()
        data.update(
            {
                "box_filter": "ghost_box",
                "exceptions": [
                    {
                        "order_id": "deadbeef-0000-0000-0000-000000000000",
                        "box_id": "sample_box",
                        "status": "failed",
                        "exception_count": 2,
                    }
                ],
            }
        )
        out = render_dashboard(data)
        assert "[filter: ghost_box]" in out
        assert "(no box matches filter)" in out
        assert "deadbeef" in out
        assert "exceptions=2" in out


class TestKanbanCli:
    def test_missing_database_url_fails_loudly(self, monkeypatch, capsys):
        monkeypatch.delenv("BEEOS_DATABASE_URL", raising=False)
        assert main([]) == 2
        captured = capsys.readouterr()
        assert "BEEOS_DATABASE_URL" in captured.err
        assert "BeeOS Kanban" not in captured.out

    @requires_pg
    def test_cli_renders_dashboard_from_postgres(
        self, clean_db, sample_box_registered, tmp_path, monkeypatch, capsys
    ):
        from kanban.trigger import resolve_box_binding, trigger_task_direct
        from runtime.persistence import ContentAddressedStore
        from runtime.service import RuntimeService

        service = RuntimeService(
            clean_db, resolve_box_binding, ContentAddressedStore(tmp_path / "cas")
        )
        trigger_task_direct(
            biz_source="human",
            biz_type="sample_batch",
            biz_id="CLI-1",
            task_type="sample_job",
            task_name="CLI 看板测试",
            task_content="CLI 看板测试",
            box_id="sample_box",
            box_task="handle_sample_request",
            payload={"sample_id": "s_cli", "kind": "generic"},
            execute=True,
            service=service,
        )
        monkeypatch.setattr(
            "bootstrap.create_runtime_service", lambda **kw: service
        )

        assert main([]) == 0
        out = capsys.readouterr().out
        assert "sample_box" in out
        assert "completed" in out
        assert "accepted" in out

        assert main(["--box", "sample_box"]) == 0
        filtered = capsys.readouterr().out
        assert "[filter: sample_box]" in filtered

        assert main(["--box", "ghost_box"]) == 0
        ghost = capsys.readouterr().out
        assert "(no box matches filter)" in ghost
