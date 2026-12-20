"""任务聚合、履约状态与按任务或盒子过滤的看板 API。

任务选择、筛选和 URL 的界面行为见 frontend/tests/navigation.spec.ts。

旧 WMS 盒子已删：记录里的 box_id 改用登记进注册表的夹具盒
（`sample_box` + 它的第二只合成副本 `sample_box_b`）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from kanban.web import dashboard_data
from runtime.store import TaskRunStore


BOX_A = "sample_box"
BOX_B = "sample_box_b"


@pytest.fixture
def two_boxes(sample_box_registered, monkeypatch):
    """登记第二只合成盒子（只用于看板聚合测试，不需要 runner）"""
    from kanban import trigger as trig
    from tests.fixtures.sample_box import get_beeline, get_definition
    from tests.fixtures.sample_box.measure import COMPUTERS

    def _second_def():
        return get_definition().model_copy(update={
            "id": BOX_B, "display_name": "Sample Fixture Box B",
        })

    monkeypatch.setitem(
        trig.BOX_REGISTRY, BOX_B,
        (_second_def, {"beeline_sample_v1": get_beeline}),
    )
    monkeypatch.setitem(trig.METRIC_COMPUTERS, BOX_B, COMPUTERS)
    return BOX_A, BOX_B


def _record(box_id: str, subject_ref: str | None, *, status: str = "completed",
            acceptance: str = "accepted", at: str = "2026-10-28T10:00:00+00:00",
            subject_kind: str = "requirement", **extra: Any) -> dict[str, Any]:
    rec = {
        "task_run_id": f"{box_id}-{subject_ref}-{at}",
        "box_id": box_id,
        "beeline_id": "beeline_sample_v1",
        "beeline_version": 1,
        "intent": "handle_sample_request",
        "originator": "test",
        "status": status,
        "acceptance_status": acceptance,
        "created_at": at,
        "started_at": at,
        "finished_at": at,
        "duration_ms": 1,
        "op_count": 1,
        "exception_count": 0,
        "error_kind": None,
        "error_reason": None,
        "observed": {},
        "rule_applied": None,
        "rejection_class": None,
        "subject_ref": subject_ref,
        "subject_kind": subject_kind if subject_ref else None,
        "op_trace": [],
        "artifact": None,
    }
    rec.update(extra)
    return rec


def _store(tmp_path: Path, records: list[dict[str, Any]]) -> TaskRunStore:
    store = TaskRunStore(path=tmp_path / "x.jsonl")
    with store.path.open("w", encoding="utf-8") as f:
        import json
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    store._load()
    return store


# ---------- 任务是怎么归出来的 ----------

def test_the_same_work_item_is_one_task(tmp_path: Path, two_boxes):
    """同一个工作项号 = 一件任务，多轮履约都算它的"""
    store = _store(tmp_path, [
        _record(BOX_A, "req_1", at="2026-10-28T10:00:00+00:00"),
        _record(BOX_B, "req_1", at="2026-10-28T10:01:00+00:00"),
        _record(BOX_B, "req_1", at="2026-10-28T11:01:00+00:00"),
        _record(BOX_A, "req_2", at="2026-10-28T12:00:00+00:00"),
    ])
    data = dashboard_data(store)
    tasks = {t["ref"]: t for t in data["tasks"]}
    assert set(tasks) == {"req_1", "req_2"}
    assert tasks["req_1"]["runs"] == 3, "三轮履约还是一件任务"
    assert len(tasks["req_1"]["boxes"]) == 2, "每只盒子只占一行"


def test_a_box_shows_its_latest_run_inside_the_task(tmp_path: Path, two_boxes):
    """任务里每只盒子只取**最近一次**——修好的任务不该永远挂着红"""
    store = _store(tmp_path, [
        _record(BOX_B, "req_1", status="failed",
                acceptance="rejected", at="2026-10-28T10:00:00+00:00"),
        _record(BOX_B, "req_1", status="completed",
                acceptance="accepted", at="2026-10-28T11:00:00+00:00"),
    ])
    data = dashboard_data(store)
    task = next(t for t in data["tasks"] if t["ref"] == "req_1")
    assert task["state"] == "done", "最近一次已经跑通，不该还标成有失败"
    box = task["boxes"][0]
    assert box["status"] == "completed"
    assert box["at"] == "2026-10-28T11:00:00+00:00"


def test_a_failed_box_makes_the_task_red(tmp_path: Path, two_boxes):
    """有一只盒子最近一次是挂了 → 这件任务标红"""
    store = _store(tmp_path, [
        _record(BOX_A, "req_1"),
        _record(BOX_B, "req_1", status="failed",
                acceptance="rejected", at="2026-10-28T11:00:00+00:00"),
    ])
    data = dashboard_data(store)
    task = next(t for t in data["tasks"] if t["ref"] == "req_1")
    assert task["state"] == "failed"
    assert task["failed"] == 1


def test_runs_without_a_work_item_are_not_tasks(tmp_path: Path, two_boxes):
    """没有工作项号的运行**不进**任务列表"""
    store = _store(tmp_path, [
        _record(BOX_A, None, at="2026-10-18T10:00:00+00:00"),
        _record(BOX_B, None, at="2026-10-18T11:00:00+00:00"),
        _record(BOX_A, "req_1"),
    ])
    data = dashboard_data(store)
    assert [t["ref"] for t in data["tasks"]] == ["req_1"]


def test_the_task_carries_a_human_readable_title(tmp_path: Path, two_boxes):
    """任务列表要能一眼看出「这任务是干什么的」"""
    store = _store(tmp_path, [
        _record(BOX_A, "req_1", artifact={
            "document": {"title": "增加库区管理功能：库区是仓库下的分区"},
        }),
    ])
    data = dashboard_data(store)
    task = next(t for t in data["tasks"] if t["ref"] == "req_1")
    assert task["label"] == "增加库区管理功能：库区是仓库下的分区"


# ---------- 选了任务以后，中间和右栏的口径 ----------

def test_selecting_a_task_limits_the_middle_to_its_boxes(tmp_path: Path, two_boxes):
    """选中任务 → 中间只摆这件任务牵过的盒子"""
    store = _store(tmp_path, [
        _record(BOX_A, "req_1"),
        _record(BOX_B, "req_1"),
        _record(BOX_A, "req_2"),
        _record(BOX_B, None, at="2026-10-27T10:00:00+00:00"),
    ])
    data = dashboard_data(store, task_ref="req_1")
    assert data["task_filter"] == "req_1"
    assert sorted(b["box_id"] for b in data["box_stats"]) == [
        BOX_A, BOX_B,
    ]


def test_selecting_a_task_scopes_the_trail_to_that_run(tmp_path: Path, two_boxes):
    """选中任务 → 右栏给的是**这件任务里**那次运行的轨迹"""
    store = _store(tmp_path, [
        _record(BOX_A, "req_1",
                at="2026-10-28T10:00:00+00:00",
                op_trace=[{"op_id": "sample_classify", "status": "completed",
                           "error": "", "error_kind": "",
                           "started_at": None, "finished_at": None}]),
        _record(BOX_A, "req_2",
                at="2026-10-28T12:00:00+00:00",
                op_trace=[{"op_id": "other_run", "status": "completed",
                           "error": "", "error_kind": "",
                           "started_at": None, "finished_at": None}]),
    ])
    scoped = dashboard_data(store, task_ref="req_1")
    trail = next(t for t in scoped["op_trails"] if t["box_id"] == BOX_A)
    assert [o["op_id"] for o in trail["ops"]] == ["sample_classify"]

    unscoped = dashboard_data(store)
    trail2 = next(t for t in unscoped["op_trails"] if t["box_id"] == BOX_A)
    assert [o["op_id"] for o in trail2["ops"]] == ["other_run"], (
        "不选任务时，右栏给的是这只盒子最近一次"
    )


def test_the_box_carries_its_status_for_the_current_scope(tmp_path: Path, two_boxes):
    """盒子上要能画出状态，且**三种状态分开**"""
    store = _store(tmp_path, [
        _record(BOX_A, "req_1", status="failed", acceptance="rejected"),
    ])
    data = dashboard_data(store, task_ref="req_1")
    box = next(b for b in data["box_stats"] if b["box_id"] == BOX_A)
    assert box["task_run"]["status"] == "failed"
    assert box["task_run"]["acceptance_status"] == "rejected"
    # 不选任务时，同一只盒子用的是它**全局**最近一次
    box2 = next(b for b in dashboard_data(store)["box_stats"]
                 if b["box_id"] == BOX_A)
    assert box2["last_run_state"] == "failed"
    assert box2["task_run"] is None


# ---------- 盒子页的任务列表：只列这只盒子参与过的 ----------

def test_a_box_page_lists_only_the_tasks_that_box_joined(tmp_path: Path, two_boxes):
    """盒子页的左栏只列**这只盒子参与过**的任务"""
    store = _store(tmp_path, [
        _record(BOX_A, "req_1"),
        _record(BOX_B, "req_1"),
        _record(BOX_B, "req_2"),
    ])
    data = dashboard_data(store, box_filter=BOX_A)
    assert [t["ref"] for t in data["tasks"]] == ["req_1"], (
        "盒子页的任务列表混进了跟这只盒子无关的任务"
    )
    # 总览页不受影响：那里问的是「平台上有哪些任务在飞」
    all_tasks = dashboard_data(store)["tasks"]
    assert sorted(t["ref"] for t in all_tasks) == ["req_1", "req_2"]


def test_a_task_that_does_not_belong_to_the_box_is_not_selected(tmp_path: Path, two_boxes):
    """URL 里塞一个跟这只盒子无关的任务 → 服务端当**没选**"""
    store = _store(tmp_path, [
        _record(BOX_A, "req_1"),
        _record(BOX_B, "req_2"),
    ])
    data = dashboard_data(store, box_filter=BOX_A,
                          task_ref="req_2")
    assert data["task_filter"] is None, "认下了不属于这只盒子的任务"
    # 跟这只盒子有关的任务照常能选
    ok = dashboard_data(store, box_filter=BOX_A,
                        task_ref="req_1")
    assert ok["task_filter"] == "req_1"
