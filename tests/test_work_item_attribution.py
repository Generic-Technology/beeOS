"""守卫：工作项的归属不能丢——谁造的、关于谁

两个真问题，一个族：
- 需要「造出工作项」的盒子**造出**需求集，但它的记录 subject_ref 是空的
  → 它造出来的工作单元没有「谁造的」这一条 → 看板上那条任务**少了一只盒子**。
- 所以要两样东西：**产出认领**（subject_ref_from_result）与
  **业务对象种类**（subject_kind，不能靠猜）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from kanban.trigger import trigger_task
from kanban.web import _collect_tasks
from core.models import TaskDef
from runtime.runner import HandlerRunner
from runtime.store import TaskRunStore
from tests.fixtures.sample_box import get_beeline as get_sample_beeline
from tests.fixtures.sample_box import get_definition as get_sample_definition
from tests.fixtures.sample_box.runner import RUNNER as SAMPLE_RUNNER


def _claiming_definition():
    """在夹具盒定义上复制一份：「产出里的 sample_id 就是它认领的工作项」"""
    base = get_sample_definition()
    task = base.task[0].model_copy(update={
        "subject_ref_from_result": "sample_id",
        "subject_kind": "requirement",
    })
    return base.model_copy(update={"task": [task]})


@pytest.fixture
def register_claiming_box(monkeypatch):
    from core.plugins import freeze_plugin_context
    from kanban import trigger as trigger_mod
    import runtime.queen  # noqa: F401

    def _register(runner=None):
        definition = _claiming_definition()
        monkeypatch.setitem(
            trigger_mod.BOX_REGISTRY, "claiming_box",
            (lambda: definition, {"beeline_sample_v1": get_sample_beeline}),
        )
        monkeypatch.setitem(
            trigger_mod.RUNNER_REGISTRY, "claiming_box", runner or SAMPLE_RUNNER
        )
        monkeypatch.setitem(
            trigger_mod.PLUGIN_CONTEXT_REGISTRY,
            "claiming_box", freeze_plugin_context(),
        )
        return "claiming_box"

    return _register


# ---------- 声明 ----------

def test_a_task_that_produces_the_work_item_must_declare_its_kind():
    """声明了「标识从产出里取」就必须声明种类——不能靠猜

    不声明就等于让运行时猜「产出里那个键说的是哪一类业务对象」，
    猜错了没人会发现（归档里两类记录混在一起，看板上还是「一切正常」）。
    """
    with pytest.raises(Exception):
        TaskDef(
            type="t",
            task_schema="s",
            beeline_id="b",
            beeline_version=1,
            subject_ref_from_result="set_id",
        )
    ok = TaskDef(
        type="t",
        task_schema="s",
        beeline_id="b",
        beeline_version=1,
        subject_ref_from_result="set_id",
        subject_kind="requirement",
    )
    assert ok.subject_kind == "requirement"


def test_a_box_can_declare_that_it_claims_what_it_produced():
    """「产出里的某个键就是它认领的工作项」的声明要真的在位"""
    task = _claiming_definition().get_task("handle_sample_request")
    assert task.subject_ref_from_result == "sample_id", (
        "它得声明「产出里的 sample_id 就是它认领的工作项」"
    )
    assert task.subject_kind == "requirement"


# ---------- 产出认领（真跑一次合成盒子） ----------

def test_the_run_that_created_the_work_item_claims_it(
    tmp_path: Path, register_claiming_box
):
    """盒子跑完之后，它的那条记录要认领自己造出来的工作项"""
    box_id = register_claiming_box()
    store = TaskRunStore(path=tmp_path / "x.jsonl")
    cap = trigger_task(
        box_id, "handle_sample_request",
        {"sample_id": "s_item_1", "kind": "generic"},
        store,
    )
    set_id = cap["result"]["sample_id"]
    record = store.list_recent()[0]
    assert record["subject_ref"] == set_id, (
        "盒子认领了自己造出来的工作项——它就是这条工作项的来处"
    )
    assert record["subject_kind"] == "requirement"
    # 触发结果里也带出来：编排者拿它认领「这条链」
    assert cap["subject_ref"] == set_id
    assert cap["subject_kind"] == "requirement"


def test_a_failed_run_is_not_blamed_on_the_claim_and_still_leaves_a_record(
    tmp_path: Path, register_claiming_box,
):
    """失败的履约：原因照旧，**记录不许消失**

    「产出认领」是给**跑完**的履约用的。失败的履约没有产出，
    也就没有可认领的工作单元——这时报「产出里没有 sample_id」是
    拿不相干的错盖掉真正的失败原因，而且记录一丢，这次失败就没人看得见了。
    """
    def _boom(input_data):
        raise RuntimeError("simulated outage")

    runner = HandlerRunner(
        {"sample_classify": _boom}, owner="claiming_box"
    )
    box_id = register_claiming_box(runner=runner)
    store = TaskRunStore(path=tmp_path / "y.jsonl")
    r = trigger_task(
        box_id, "handle_sample_request",
        {"sample_id": "s_item_2", "kind": "generic"}, store,
    )
    assert r["status"] == "failed"
    bad = [o for o in r["op_trace"] if o["status"] == "failed"]
    assert bad and "simulated outage" in bad[0]["error"], (
        "报的应该是真正的失败原因，不是「产出里没有 sample_id」"
    )
    records = store.list_recent()
    assert records, "这次失败的履约记录不见了——凭空消失 = 没人看得见它挂过"
    assert records[0]["status"] == "failed"
    assert records[0]["subject_ref"] is None, "没产出就没有可认领的工作单元"


# ---------- 归档归组：按业务对象（subject_kind + subject_ref） ----------

def _rec(box_id: str, subject_ref: str | None, subject_kind: str | None = "requirement",
         at: str = "2026-10-29T10:00:00+00:00") -> dict:
    return {
        "task_run_id": f"{box_id}-{subject_ref}-{at}",
        "box_id": box_id,
        "status": "completed",
        "acceptance_status": "accepted",
        "created_at": at,
        "subject_ref": subject_ref,
        "subject_kind": subject_kind if subject_ref else None,
        "op_trace": [],
    }


def test_runs_about_the_same_object_are_one_work_item():
    """同一个业务对象上的多次履约归成一件活儿（组内每只盒子取最近一次）"""
    records = [
        _rec("box_a", "req_1", "requirement"),
        _rec("box_b", "req_1", "requirement"),
        _rec("box_c", "req_1", "requirement"),
    ]
    tasks = _collect_tasks(records)
    assert len(tasks) == 1
    task = tasks[0]
    assert task["ref"] == "req_1"
    assert {b["box_id"] for b in task["boxes"]} == {"box_a", "box_b", "box_c"}


def test_a_different_object_kind_is_not_merged():
    """不同种类的业务对象即使 ref 相同也是两件活儿（撞号不能混在一起）"""
    records = [
        _rec("box_a", "X1", "requirement"),
        _rec("box_b", "X1", "ops_event"),
    ]
    tasks = _collect_tasks(records)
    assert len(tasks) == 2
    assert {(t["kind"], t["ref"]) for t in tasks} == {
        ("requirement", "X1"), ("ops_event", "X1"),
    }


def test_a_standalone_run_stays_its_own_work_item():
    """没有 subject_ref 的记录不进任务列表；不同对象各归各的"""
    records = [
        _rec("box_a", "ops_9", "ops_event"),
        _rec("box_a", "ops_8", "ops_event", at="2026-10-29T11:00:00+00:00"),
        _rec("box_b", None),
    ]
    tasks = _collect_tasks(records)
    assert {t["ref"] for t in tasks} == {"ops_9", "ops_8"}
