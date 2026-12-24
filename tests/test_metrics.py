"""tests.test_metrics - 盒子声明的指标是不是真在跑

这条链要成立，四个环节都得通：
    definition.metrics 声明 → 每次履约落盘实测信号 → 按窗口聚合 → 看板和体检台 API

旧 WMS 盒子已删，驱动聚合的样例改成 `tests/fixtures/sample_box` 夹具盒：
指标算法在 `tests/fixtures/sample_box/measure.py`，声明在 definition 里。
两头都不漏的守卫方向不变：
「声明了却没人采集」和「采集了却没声明」是同一族病，两个方向都测。

聚合算法用构造记录验证真实数值——只测「有没有接上」的话，
把 actual 写死成 0.0 也能过。
"""

from __future__ import annotations

import pytest

from core import metrics as m
from kanban.trigger import box_metrics_readings
from runtime.metrics import WINDOW
from tests.fixtures.sample_box import get_definition as get_sample_definition
from tests.fixtures.sample_box.measure import COMPUTERS as SAMPLE_COMPUTERS
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)
from workshop import workshop_payload


SAMPLE = "sample_box"


def _rec(created_at, *, status="completed", acc="accepted", observed=None, error_kind=None, ms=3000):
    return {
        "created_at": created_at,
        "status": status,
        "acceptance_status": acc,
        "observed": observed or {},
        "error_kind": error_kind,
        "duration_ms": ms,
    }


def _run_sample(service, biz_id: str, sample_id: str = "s1"):
    """走持久化投料入口跑一次夹具盒履约"""
    from kanban.trigger import trigger_task_direct

    return trigger_task_direct(
        biz_source="human",
        biz_type="sample_batch",
        biz_id=biz_id,
        task_type="sample_job",
        task_name="指标测试",
        task_content="指标测试",
        box_id=SAMPLE,
        box_task="handle_sample_request",
        payload={"sample_id": sample_id, "kind": "k"},
        execute=True,
        service=service,
    )


def _read_model(service):
    from runtime.persistence import RuntimeReadModel

    return RuntimeReadModel(service.database, service.artifact_store)


# ============================================================
# 两头都不漏：声明 ↔ 采集算法 一一对应
# ============================================================


class TestWiring:
    def test_no_metric_is_declared_without_a_collector(self):
        assert m.unwired(get_sample_definition(), SAMPLE_COMPUTERS) == []

    def test_no_collector_is_missing_from_the_declaration(self):
        """反向：算法表里躺着的名字，definition 忘了写就永远上不了看板"""
        assert m.orphan_computers(get_sample_definition(), SAMPLE_COMPUTERS) == []

    def test_every_registered_box_has_computers(self):
        from kanban.trigger import BOX_REGISTRY, METRIC_COMPUTERS

        assert set(BOX_REGISTRY) == set(METRIC_COMPUTERS)

    def test_a_declared_metric_without_a_collector_is_named(self):
        """漏了采集算法的指标会被点出来（不是被悄悄跳过）"""
        broken = {k: v for k, v in SAMPLE_COMPUTERS.items() if k != "sample_pass_rate"}
        assert m.unwired(get_sample_definition(), broken) == ["sample_pass_rate"]

    def test_an_undeclared_collector_is_named(self):
        extra = {**SAMPLE_COMPUTERS, "ghost_metric": lambda records: (None, 0)}
        assert m.orphan_computers(get_sample_definition(), extra) == ["ghost_metric"]

    def test_queen_observed_metrics_are_declared(self):
        """queen.observe 引用一个没声明的指标，等于让它盯一个不存在的数"""
        d = get_sample_definition()
        observed = d.queen.rules.continuous_improvement["monitor_metrics"]
        assert observed
        assert set(observed) <= {x.name for x in m.declared(d)}


# ============================================================
# 聚合算得对不对
# ============================================================


class TestAggregation:
    def _reading(self, records, name):
        out = box_metrics_readings(SAMPLE, records)
        return next(r for r in out if r["name"] == name)

    def test_pass_rate_counts_accepted_runs(self, sample_box_registered):
        records = [
            _rec("2026-10-01T00:00:00", acc="accepted"),
            _rec("2026-10-02T00:00:00", acc="rejected"),
            _rec("2026-10-03T00:00:00", acc="accepted"),
        ]
        r = self._reading(records, "sample_pass_rate")
        assert r["actual"] == pytest.approx(66.7, abs=0.1)
        assert r["sample_size"] == 3
        assert r["unit"] == "pct"

    def test_pass_rate_uses_acceptance_not_completion(self, sample_box_registered):
        """跑完了但被验收闸打回的，算没通过——不能按 status 算"""
        records = [
            _rec("2026-10-01T00:00:00", acc="accepted"),
            _rec("2026-10-02T00:00:00", acc="rejected"),
        ]
        assert self._reading(records, "sample_pass_rate")["actual"] == pytest.approx(50.0)

    def test_latency_only_counts_finished_runs(self, sample_box_registered):
        records = [
            _rec("2026-10-01T00:00:00", ms=3000),
            _rec("2026-10-02T00:00:00", ms=5000),
            _rec("2026-10-03T00:00:00", status="failed", acc=None, ms=0),
        ]
        r = self._reading(records, "sample_duration_ms")
        assert r["actual"] == pytest.approx(4.0)
        assert r["sample_size"] == 2
        assert r["unit"] == "s"

    def test_window_keeps_the_most_recent_runs(self, sample_box_registered):
        records = [{**_rec(f"2026-10-0{i}T00:00:00"), "duration_ms": i * 1000}
                   for i in range(1, 9)]
        r = self._reading(records, "sample_duration_ms")
        # 窗口 20 > 样本 8，全取；均值 1..8 = 4.5 秒
        assert r["actual"] == pytest.approx(4.5)
        assert r["window"] == WINDOW

    def test_window_drops_older_runs(self, sample_box_registered):
        """窗口只取最近 N 条——最早的几条不该混进均值"""
        records = [
            _rec("2026-10-01T00:00:00", ms=10000),   # 最早的一条，会被窗口切掉
            _rec("2026-10-02T00:00:00", ms=2000),
            _rec("2026-10-03T00:00:00", ms=4000),
        ]
        out = box_metrics_readings(SAMPLE, records, window=2)
        r = next(x for x in out if x["name"] == "sample_duration_ms")
        assert r["actual"] == pytest.approx(3.0)
        assert r["sample_size"] == 2
        assert r["window"] == 2

    def test_percentile_interpolates(self):
        samples = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
        p95, n = m.percentile(samples, 0.95)
        assert p95 == pytest.approx(95.5, abs=0.5)
        assert n == 10

    def test_unmeasured_is_none_not_zero(self, sample_box_registered):
        """还没测过和测出来是 0 是两回事，看板上必须长得不一样"""
        out = box_metrics_readings(SAMPLE, [])
        assert out, "声明了的指标即使没数据也该出现在读数里（actual=None）"
        assert all(r["actual"] is None for r in out)
        assert all(r["sample_size"] == 0 for r in out)

    def test_one_run_can_feed_some_metrics_and_not_others(self, sample_box_registered):
        """同一次履约可以喂饱判据类指标却喂不饱延迟类指标

        duration_ms 是毫秒取整：跑得比 1ms 还快的履约会落成 0。
        0 不是「零延迟」，是「没测到时间」，该被排除而不是当样本算进去。
        """
        rec = _rec("2026-10-01T00:00:00", acc="accepted", ms=0)
        by_name = {r["name"]: r for r in box_metrics_readings(SAMPLE, [rec])}
        assert by_name["sample_pass_rate"]["actual"] == pytest.approx(100.0)
        assert by_name["sample_duration_ms"]["actual"] is None
        assert by_name["sample_duration_ms"]["sample_size"] == 0


# ============================================================
# 端到端：履约 → 五张表落盘 → 聚合
# ============================================================


class TestEndToEnd:
    @requires_pg
    def test_a_real_run_persists_measured_values(self, pg_service):
        """真跑一次：判据实测值必须落进记录，否则指标永远没数据源"""
        _run_sample(pg_service, "MET-1")
        read_model = _read_model(pg_service)

        rec = read_model.list_order_records(box_id=SAMPLE, limit=1)[0]
        assert rec["observed"], "observed 没落盘"
        assert rec["observed"]["sample_state"] == "resolved"
        assert rec["observed"]["notified"] is True
        assert rec["error_kind"] is None
        assert rec["duration_ms"] >= 0

        records = read_model.list_order_records(box_id=SAMPLE)
        r = next(x for x in box_metrics_readings(SAMPLE, records)
                 if x["name"] == "sample_pass_rate")
        assert r["actual"] == pytest.approx(100.0)
        assert r["sample_size"] == 1

    @requires_pg
    def test_two_runs_aggregate_over_both(self, pg_service):
        for i in range(2):
            _run_sample(pg_service, f"MET-{i}")
        read_model = _read_model(pg_service)
        records = read_model.list_order_records(box_id=SAMPLE)
        r = next(x for x in box_metrics_readings(SAMPLE, records)
                 if x["name"] == "sample_pass_rate")
        assert r["sample_size"] == 2
        assert r["actual"] == pytest.approx(100.0)


class TestDirection:
    """达标方向是声明，不是从 unit 猜出来的"""

    def test_pass_rate_is_higher_is_better(self, sample_box_registered):
        readings = {r["name"]: r for r in box_metrics_readings(SAMPLE, [])}
        assert readings["sample_pass_rate"]["direction"] == "higher_is_better"

    def test_latency_metric_declares_lower_is_better(self, sample_box_registered):
        for r in box_metrics_readings(SAMPLE, []):
            if r["unit"] == "s":
                assert r["direction"] == "lower_is_better", r["name"]


class TestMetricPayloads:
    @requires_pg
    def test_dashboard_and_workshop_preserve_units_targets_and_missing_values(
        self, pg_service, sample_box_registered
    ):
        """尚未观测和实测为零是两种不同的读数。"""
        from kanban.read_model import build_dashboard

        read_model = _read_model(pg_service)
        data = build_dashboard(read_model)
        dashboard = {b["box_id"]: b["box_context"]["metrics"] for b in data["box_stats"]}
        workshop = {b["box_id"]: b["metrics"] for b in workshop_payload(read_model)["boxes"]}
        readings = box_metrics_readings(sample_box_registered, [])
        assert readings
        assert dashboard[sample_box_registered] == readings
        assert workshop[sample_box_registered] == readings
        for reading in readings:
            assert reading["actual"] is None
            assert reading["unit"] and reading["target"] is not None
            assert reading["direction"] in {"lower_is_better", "higher_is_better"}
