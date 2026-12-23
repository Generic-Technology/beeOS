"""守卫：工作项的归属不能丢——谁造的、关于谁

两个真问题，一个族：
- 需要「造出工作项」的盒子**造出**需求集，但它的记录 subject_ref 是空的
  → 它造出来的工作单元没有「谁造的」这一条 → 看板上那条任务**少了一只盒子**。
- 所以要两样东西：**产出认领**（subject_ref_from_result）与
  **业务对象种类**（subject_kind，不能靠猜）。

旧 JSONL 投料路径已删除：
- 声明侧（`subject_ref_from_result` / `subject_kind`）由 `TaskDef` 与
  `core/internal/validation.py::check_subject_ref` / 体检台核对；
- 记录侧（履约记录归到哪件任务）由受理时的 `biz_source` / `biz_type` /
  `biz_id` 决定，看板任务卡按 `(subject_kind, subject_ref)` 分组。
"""
from __future__ import annotations

import pytest

from core.models import TaskDef
from tests.fixtures.sample_box import get_definition as get_sample_definition
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)


BOX_ID = "sample_box"
BOX_TASK = "handle_sample_request"


def _claiming_definition():
    """在夹具盒定义上复制一份：「产出里的 sample_id 就是它认领的工作项」"""
    base = get_sample_definition()
    task = base.task[0].model_copy(update={
        "subject_ref_from_result": "sample_id",
        "subject_kind": "requirement",
    })
    return base.model_copy(update={"task": [task]})


def _intake(
    service,
    biz_id: str,
    *,
    biz_type: str = "requirement",
    sample_id: str = "s_001",
):
    from kanban.trigger import trigger_task_direct

    return trigger_task_direct(
        biz_source="human",
        biz_type=biz_type,
        biz_id=biz_id,
        task_type="sample_job",
        task_name=f"任务 {biz_id}",
        task_content="归属测试",
        box_id=BOX_ID,
        box_task=BOX_TASK,
        payload={"sample_id": sample_id, "kind": "generic"},
        execute=True,
        service=service,
    )


def _read_model(service):
    from runtime.persistence import RuntimeReadModel

    return RuntimeReadModel(service.database, service.artifact_store)


@pytest.fixture
def register_boxes(monkeypatch):
    """把 sample_box 的定义以不同 box_id 登记成多只盒子（用于多盒任务）"""
    from core.plugins import freeze_plugin_context
    from kanban import trigger as trigger_mod
    from tests.fixtures.sample_box import get_beeline as get_sample_beeline
    from tests.fixtures.sample_box.measure import COMPUTERS as SAMPLE_COMPUTERS
    from tests.fixtures.sample_box.runner import RUNNER as SAMPLE_RUNNER
    import runtime.plugins.queen  # noqa: F401

    def _register(*box_ids: str):
        for bid in box_ids:
            definition = get_sample_definition().model_copy(update={"id": bid})
            monkeypatch.setitem(
                trigger_mod.BOX_REGISTRY,
                bid,
                (lambda d=definition: d, {"beeline_sample_v1": get_sample_beeline}),
            )
            monkeypatch.setitem(trigger_mod.RUNNER_REGISTRY, bid, SAMPLE_RUNNER)
            monkeypatch.setitem(
                trigger_mod.METRIC_COMPUTERS, bid, SAMPLE_COMPUTERS
            )
            monkeypatch.setitem(
                trigger_mod.PLUGIN_CONTEXT_REGISTRY, bid, freeze_plugin_context()
            )
        return list(box_ids)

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


def test_a_claim_must_name_a_field_the_result_schema_carries():
    """声明了产出里的某个键就必须真有那个键——声明了却拿不到 = 跑一次废一次"""
    from core.decl_checks import check_subject_ref

    problems = check_subject_ref(
        result_schema="schema_out",
        result_fields={"kind"},
        task_fields={"sample_id"},
        subject_ref_from_result="sample_id",
        subject_kind="requirement",
    )
    assert any("sample_id" in p for p in problems), problems


# ---------- 履约记录认领工作项（真跑一次） ----------

@requires_pg
def test_the_order_that_created_the_work_item_claims_it(pg_service):
    """盒子跑完之后，它的那条记录要认领自己处理的工作项"""
    result = _intake(pg_service, "ITEM-1", sample_id="s_item_1")
    record = _read_model(pg_service).get_order_record(result["order"]["order_id"])
    assert record["subject_ref"] == "ITEM-1", (
        "记录要认领受理时给的工作项号——归档靠它分组"
    )
    assert record["subject_kind"] == "requirement"
    assert record["artifact"]["sample_id"] == "s_item_1"


@requires_pg
def test_a_failed_order_is_not_blamed_on_the_claim_and_still_leaves_a_record(
    pg_service, monkeypatch,
):
    """失败的履约：原因照旧，**记录不许消失**

    失败的履约没有产出，但受理时的工作项号仍在——记录照旧归到那件工作项下，
    报的原因必须是真正的失败原因，不能被「认领不到」盖掉。
    """
    from kanban import trigger as trigger_mod
    from runtime.execution.runner import HandlerRunner
    from tests.fixtures.sample_box.runner import RUNNER

    def _boom(input_data):
        raise RuntimeError("simulated outage")

    monkeypatch.setitem(
        trigger_mod.RUNNER_REGISTRY,
        BOX_ID,
        HandlerRunner({"sample_classify": _boom}, owner=BOX_ID),
    )
    try:
        result = _intake(pg_service, "ITEM-2", sample_id="s_item_2")
    finally:
        monkeypatch.setitem(trigger_mod.RUNNER_REGISTRY, BOX_ID, RUNNER)

    read_model = _read_model(pg_service)
    record = read_model.get_order_record(result["order"]["order_id"])
    assert record["status"] == "failed"
    bad = [o for o in record["op_trace"] if o["status"] == "failed"]
    assert bad and "simulated outage" in bad[0]["error"], (
        "报的应该是真正的失败原因，不是「认领不到工作单元」"
    )
    assert "simulated outage" in (record.get("error_reason") or "")
    assert "产出里没有" not in (record.get("error_reason") or "")
    assert read_model.list_order_records(box_id=BOX_ID), (
        "这次失败的履约记录不见了——凭空消失 = 没人看得见它挂过"
    )
    assert record["subject_ref"] == "ITEM-2"


# ---------- 归档归组：按业务对象（subject_kind + subject_ref） ----------

@requires_pg
def test_orders_about_the_same_object_are_one_work_item(pg_service, register_boxes):
    """同一个业务对象上的多次履约归成一件活儿（组内每只盒子各一条）"""
    from kanban.read_model import build_dashboard
    from kanban.trigger import trigger_task_plan

    register_boxes("box_a", "box_b")
    trigger_task_plan(
        biz_source="human",
        biz_type="requirement",
        biz_id="req_1",
        task_type="sample_graph",
        task_name="同一对象",
        task_content="同一对象",
        items=[
            {
                "item_key": "a",
                "box_id": "box_a",
                "box_task": BOX_TASK,
                "payload": {"sample_id": "s_a", "kind": "generic"},
            },
            {
                "item_key": "b",
                "box_id": "box_b",
                "box_task": BOX_TASK,
                "payload": {"sample_id": "s_b", "kind": "generic"},
            },
        ],
        execute=True,
        service=pg_service,
    )
    tasks = build_dashboard(_read_model(pg_service))["tasks"]
    assert len(tasks) == 1
    task = tasks[0]
    assert task["ref"] == "req_1"
    assert {b["box_id"] for b in task["boxes"]} == {"box_a", "box_b"}


@requires_pg
def test_a_different_object_kind_is_not_merged(pg_service):
    """不同种类的业务对象即使 ref 相同也是两件活儿（撞号不能混在一起）"""
    from kanban.read_model import build_dashboard

    _intake(pg_service, "X1", biz_type="requirement", sample_id="s_req")
    _intake(pg_service, "X1", biz_type="ops_event", sample_id="s_ops")
    tasks = build_dashboard(_read_model(pg_service))["tasks"]
    assert len(tasks) == 2
    assert {(t["kind"], t["ref"]) for t in tasks} == {
        ("requirement", "X1"), ("ops_event", "X1"),
    }


@requires_pg
def test_a_standalone_order_stays_its_own_work_item(pg_service):
    """不同对象各归各的"""
    from kanban.read_model import build_dashboard

    _intake(pg_service, "ops_9", biz_type="ops_event", sample_id="s_9")
    _intake(pg_service, "ops_8", biz_type="ops_event", sample_id="s_8")
    tasks = build_dashboard(_read_model(pg_service))["tasks"]
    assert {t["ref"] for t in tasks} == {"ops_9", "ops_8"}
