"""tests/test_subject_ref.py - 履约记录要能说清「这次是关于谁的」

归档要按「工作单元」分组变化。前提是履约记录里**有一个可索引的字段**
指向它处理的业务对象。

旧 JSONL 路径已删除：现在五张表里的履约记录，`subject_ref` 来自受理时的
`biz_id`、`subject_kind` 来自 `biz_type`（`runtime/persistence/read_model.py`）。
`TaskDef` 上的 `subject_ref_field` / `subject_ref_from_result` /
`subject_ref_subfield` / `subject_kind` 仍是盒子声明，由装配与体检守卫
（`core/internal/validation.py::check_subject_ref`、`runtime/support/box_health.py`）核对；
运行时不再从投料或产出里二次抽取。

这组守卫盯三件事：
1. 声明自洽：声明了字段就必须在 schema 里、声明了标识就必须声明种类
2. 落进记录：`subject_ref` / `subject_kind` 真的能从记录里读到
3. 归档门槛：只有 accepted 的才配进档案；不同种类撞号也能分开
"""

from __future__ import annotations

import pytest

from core.decl_checks import check_subject_ref
from core.models import TaskDef
from kanban.trigger import BOX_REGISTRY
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)


BOX_ID = "sample_box"
BOX_TASK = "handle_sample_request"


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
        task_content="subject_ref 测试",
        box_id=BOX_ID,
        box_task=BOX_TASK,
        payload={"sample_id": sample_id, "kind": "generic"},
        execute=True,
        service=service,
    )


def _read_model(service):
    from runtime.persistence import RuntimeReadModel

    return RuntimeReadModel(service.database, service.artifact_store)


def _unnotified_runner():
    """夹具盒的「没通知」变体：验收不通过 → rejected"""
    from runtime.execution.runner import HandlerRunner
    from tests.fixtures.sample_box.runner import SAMPLE_HANDLERS

    def _notify(input_data):
        return {
            "sample_id": input_data.get("sample_id", "unknown"),
            "sample_state": input_data.get("sample_state", "resolved"),
            "notified": False,
            "steps": list(input_data.get("steps", [])) + ["notify"],
        }

    return HandlerRunner(
        {**SAMPLE_HANDLERS, "sample_notify": _notify}, owner=BOX_ID
    )


class TestTheDeclarationIsReal:
    """声明了就不能是空话"""

    def test_the_declared_field_exists_in_the_task_schema(self):
        """声明的字段必须在 task_schema 里"""
        for bid, (loader, _) in BOX_REGISTRY.items():
            definition = loader()
            for task in definition.task:
                if not task.subject_ref_field:
                    continue
                schema = definition.get_schema(task.task_schema)
                assert schema is not None, f"{bid}: task_schema 不存在"
                names = {f.name for f in schema.fields}
                assert task.subject_ref_field in names, (
                    f"{bid}/{task.type}: subject_ref_field="
                    f"{task.subject_ref_field!r} 不在 task_schema "
                    f"{task.task_schema!r} 的字段里（{sorted(names)}）"
                )

    def test_a_valid_declaration_has_no_problems(self):
        problems = check_subject_ref(
            result_schema="schema_out",
            result_fields={"sample_id"},
            task_fields={"sample_id"},
            subject_ref_field="sample_id",
            subject_kind="requirement",
        )
        assert problems == []

    def test_the_declared_field_must_exist_in_the_task_schema(self):
        problems = check_subject_ref(
            result_schema="schema_out",
            result_fields={"sample_id"},
            task_fields={"kind"},
            subject_ref_field="sample_id",
            subject_kind="requirement",
        )
        assert any(
            "subject_ref_field" in p and "sample_id" in p for p in problems
        ), problems

    def test_a_result_claim_must_exist_in_the_result_schema(self):
        problems = check_subject_ref(
            result_schema="schema_out",
            result_fields={"kind"},
            task_fields={"sample_id"},
            subject_ref_from_result="sample_id",
            subject_kind="requirement",
        )
        assert any(
            "subject_ref_from_result" in p and "sample_id" in p for p in problems
        ), problems


class TestTheDeclarationChecksTheObjectShape:
    """`subject_ref_subfield` 声明：标识在对象里，必须先声明是哪个对象"""

    def test_a_subfield_without_a_field_is_rejected(self):
        problems = check_subject_ref(
            result_schema="schema_out",
            result_fields={"sample_id"},
            task_fields={"package_ref"},
            subject_ref_subfield="set_id",
            subject_kind="requirement",
        )
        assert any("subject_ref_subfield" in p for p in problems), problems

    def test_a_valid_subfield_declaration_has_no_problems(self):
        problems = check_subject_ref(
            result_schema="schema_out",
            result_fields={"sample_id"},
            task_fields={"package_ref"},
            subject_ref_field="package_ref",
            subject_ref_subfield="set_id",
            subject_kind="requirement",
        )
        assert problems == []


class TestTheRefIsRecordedAndFindable:
    """受理时给的业务对象标识必须真的落进记录、能查得到"""

    def test_the_model_level_type_is_what_actually_holds_the_line(self):
        """`subject_ref` 在模型层就声明成 `Optional[str]`——那是真正的防线"""
        import typing

        from runtime.execution.context import ExecutionContext

        ann = ExecutionContext.model_fields["subject_ref"].annotation
        assert ann == typing.Optional[str], (
            f"ExecutionContext.subject_ref 的注解是 {ann}，"
            f"应该是 Optional[str]——放宽它，整份对象就能进记录了"
        )

    @requires_pg
    def test_the_ref_lands_in_the_record(self, pg_service):
        result = _intake(pg_service, "REQ-2026-003")
        run = _read_model(pg_service).get_order_record(result["order"]["order_id"])
        assert run["subject_ref"] == "REQ-2026-003", (
            f"记录里的 subject_ref 是 {run['subject_ref']!r}"
        )
        assert run["subject_kind"] == "requirement"

    @requires_pg
    def test_one_work_unit_pulls_up_all_its_runs(self, pg_service):
        """一个工作单元串起的那几次履约，要能被一次查出来"""
        from kanban.trigger import trigger_task_plan

        trigger_task_plan(
            biz_source="human",
            biz_type="requirement",
            biz_id="REQ-2026-003",
            task_type="sample_graph",
            task_name="同一工作单元",
            task_content="同一工作单元",
            items=[
                {
                    "item_key": "a",
                    "box_id": BOX_ID,
                    "box_task": BOX_TASK,
                    "payload": {"sample_id": "S-a", "kind": "generic"},
                },
                {
                    "item_key": "b",
                    "box_id": BOX_ID,
                    "box_task": BOX_TASK,
                    "payload": {"sample_id": "S-b", "kind": "generic"},
                },
            ],
            execute=True,
            service=pg_service,
        )
        _intake(pg_service, "REQ-2026-999", sample_id="S-other")

        records = _read_model(pg_service).list_order_records()
        mine = [r for r in records if r["subject_ref"] == "REQ-2026-003"]
        assert len(mine) == 2, f"同单元的履约只查到 {len(mine)} 条"
        assert all(r["subject_ref"] == "REQ-2026-003" for r in mine)
        assert all(r["subject_kind"] == "requirement" for r in mine)

        # 别人的单元不串进来
        others = [r for r in records if r["subject_ref"] == "REQ-2026-999"]
        assert len(others) == 1
        assert [r for r in records if r["subject_ref"] == "REQ-不存在"] == []

    @requires_pg
    def test_accepted_only_gates_what_may_enter_the_archive(
        self, pg_service, monkeypatch
    ):
        """归档门槛：accepted_only 只收验过的"""
        from kanban import trigger as trigger_mod
        from tests.fixtures.sample_box.runner import RUNNER

        _intake(pg_service, "REQ-X", sample_id="S-ok")
        monkeypatch.setitem(
            trigger_mod.RUNNER_REGISTRY, BOX_ID, _unnotified_runner()
        )
        try:
            _intake(pg_service, "REQ-Y", sample_id="S-bad")
        finally:
            monkeypatch.setitem(trigger_mod.RUNNER_REGISTRY, BOX_ID, RUNNER)

        read_model = _read_model(pg_service)
        everything = read_model.list_order_records(box_id=BOX_ID)
        gated = read_model.list_order_records(box_id=BOX_ID, accepted_only=True)
        assert everything, "连不带过滤的都查不到——subject_ref 索引本身坏了"
        assert {r["order_id"] for r in gated} <= {
            r["order_id"] for r in everything
        }, "加了过滤反而多出了记录"
        assert all(r["acceptance_status"] == "accepted" for r in gated), (
            f"过滤后混进了没验过的：{[r['acceptance_status'] for r in gated]}"
        )


class TestTheKindIsDeclared:
    """「它关于哪一类业务对象」要显式声明，不许运行时猜"""

    def test_declaring_the_field_without_the_kind_is_rejected(self):
        """声明了 subject_ref_field 却没声明 subject_kind → 模型直接拒"""
        with pytest.raises(Exception) as exc:
            TaskDef(
                type="t",
                task_schema="s",
                beeline_id="b",
                beeline_version=1,
                subject_ref_field="sample_id",
                subject_kind=None,
            )
        assert "subject_kind" in str(exc.value)

    @requires_pg
    def test_the_kind_lands_in_the_record(self, pg_service):
        result = _intake(pg_service, "REQ-1", biz_type="requirement")
        run = _read_model(pg_service).get_order_record(result["order"]["order_id"])
        assert run["subject_kind"] == "requirement", (
            f"记录里的 subject_kind 是 {run['subject_kind']!r}"
        )

    @requires_pg
    def test_same_ref_different_kinds_can_be_told_apart(self, pg_service):
        """不同种类的业务对象即使 id 撞号也要能分开"""
        from kanban.read_model import build_dashboard

        _intake(pg_service, "OPS-1", biz_type="requirement", sample_id="S-req")
        _intake(pg_service, "OPS-1", biz_type="ops_event", sample_id="S-ops")

        read_model = _read_model(pg_service)
        records = read_model.list_order_records(box_id=BOX_ID)
        assert len(records) == 2
        assert sorted(r["subject_kind"] for r in records) == [
            "ops_event",
            "requirement",
        ]

        tasks = build_dashboard(read_model)["tasks"]
        assert len(tasks) == 2
        assert {(t["kind"], t["ref"]) for t in tasks} == {
            ("requirement", "OPS-1"),
            ("ops_event", "OPS-1"),
        }
