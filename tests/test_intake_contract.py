"""tests.test_intake_contract - 投料契约闸 + rejected 归因

覆盖两类行为契约：

1. 结构契约闸（runtime.support.validation.validate_payload + RuntimeService 受理）
   - 形状非法在受理口抛 IntakeError，且不产生任务 / 履约单
   - 空需求集结构上合法（放行到 acceptance）
2. rejected 归因（RejectionClass）
   - 空输入 / 覆盖不足 / 规则矛盾 / 结构问题四类分流

旧 WMS 盒子已删，结构契约闸的样例 schema 在测试里自建（不依赖任何业务盒子）；
投料链路的端到端用例改用 `tests/fixtures/sample_box` 夹具盒。
"""

from __future__ import annotations

import pytest

from core.models import FieldDef, SchemaDef
from runtime.acceptance.exceptions import _classify_failure
from runtime.support.validation import validate_payload
from runtime.execution.context import RejectionClass
from runtime.persistence.errors import IntakeError
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)


# ============================================================
# 1. 结构契约闸
# ============================================================


def _requirement_set_schema() -> SchemaDef:
    """一份最小的需求集 schema（原来挂在 WMS 设计盒上，盒子删了，形状留下）"""
    return SchemaDef(
        id="schema_business_requirement_set",
        fields=[
            FieldDef(name="set_id", type="string"),
            FieldDef(name="business_goal", type="string"),
            FieldDef(
                name="requirements",
                type="array",
                items=FieldDef(
                    name="requirement",
                    type="object",
                    properties=[
                        FieldDef(name="requirement_id", type="string"),
                        FieldDef(name="description", type="string"),
                        FieldDef(
                            name="requirement_type",
                            type="enum",
                            values=["object", "process", "event", "rule", "metric"],
                        ),
                        FieldDef(
                            name="priority",
                            type="enum",
                            values=["must_have", "should_have", "nice_to_have"],
                        ),
                    ],
                ),
            ),
        ],
    )


def _valid_payload() -> dict:
    return {
        "set_id": "s1",
        "business_goal": "业务流程",
        "requirements": [
            {
                "requirement_id": "req_proc_1",
                "description": "入库流程",
                "requirement_type": "process",
                "priority": "must_have",
            }
        ],
    }


class TestContractGate:
    def test_valid_payload_passes(self):
        assert validate_payload(_valid_payload(), _requirement_set_schema()) == []

    def test_missing_required_field(self):
        schema = _requirement_set_schema()
        errors = validate_payload({"set_id": "s1", "requirements": []}, schema)
        assert any("business_goal" in e for e in errors)

    def test_wrong_type(self):
        schema = _requirement_set_schema()
        errors = validate_payload(
            {**_valid_payload(), "requirements": "not-a-list"}, schema
        )
        assert any("requirements" in e and "array" in e for e in errors)

    def test_illegal_enum_value(self):
        schema = _requirement_set_schema()
        bad = _valid_payload()
        bad["requirements"][0]["requirement_type"] = "NOT_A_TYPE"
        errors = validate_payload(bad, schema)
        assert any("NOT_A_TYPE" in e for e in errors)

    def test_nested_item_missing_field(self):
        schema = _requirement_set_schema()
        bad = _valid_payload()
        del bad["requirements"][0]["requirement_id"]
        errors = validate_payload(bad, schema)
        assert any("requirement_id" in e for e in errors)

    def test_optional_field_may_be_absent(self):
        schema = _requirement_set_schema()
        assert validate_payload(_valid_payload(), schema) == []

    def test_boolean_not_accepted_as_integer(self):
        """bool 是 int 子类，number/integer 校验必须排除 bool"""
        schema = SchemaDef(
            id="s",
            fields=[FieldDef(name="count", type="integer")],
        )
        assert validate_payload({"count": True}, schema)
        assert validate_payload({"count": 3}, schema) == []

    def test_enum_without_values_only_type_checked(self):
        """未声明取值表的 enum 只校验类型（向后兼容运营线盒子的既有声明）"""
        schema = SchemaDef(
            id="s",
            fields=[FieldDef(name="kind", type="enum")],
        )
        assert validate_payload({"kind": "anything"}, schema) == []
        assert validate_payload({"kind": 123}, schema)


def _intake(service, payload: dict, *, box_id: str = "sample_box", execute: bool = False):
    return service.intake_direct(
        biz_source="human",
        biz_type="sample_batch",
        biz_id=f"CONTRACT-{payload.get('sample_id', 'x')}",
        task_type="sample_job",
        task_name="契约闸测试",
        task_content="契约闸测试",
        box_id=box_id,
        box_task="handle_sample_request",
        payload=payload,
    )


def _read_model(service):
    from runtime.persistence import RuntimeReadModel

    return RuntimeReadModel(service.database, service.artifact_store)


@requires_pg
class TestIntakeRejectsBeforeFulfillment:
    """结构非法的投料在开出履约单之前就被拦——不产生任务 / 履约单"""

    def test_bad_payload_raises_and_creates_nothing(self, pg_service):
        with pytest.raises(IntakeError, match="不合结构契约") as exc:
            _intake(pg_service, {"kind": "k"})  # 缺 required 的 sample_id
        assert "sample_id" in str(exc.value), (
            f"报错没点名缺的是哪个字段：{exc.value}"
        )
        read_model = _read_model(pg_service)
        assert read_model.list_tasks() == []
        assert read_model.list_order_records() == []

    def test_unknown_box_raises(self, pg_service):
        with pytest.raises(IntakeError, match="unknown box_id"):
            _intake(pg_service, {"sample_id": "s1", "kind": "k"}, box_id="no_such_box")
        read_model = _read_model(pg_service)
        assert read_model.list_tasks() == []
        assert read_model.list_order_records() == []

    def test_a_valid_payload_passes_the_gate(self, pg_service):
        """形状合法 → 放行到履约 → 留下一条记录"""
        intake = _intake(pg_service, {"sample_id": "s1", "kind": "k"})
        order_id = intake["order"]["order_id"]
        pg_service.execute_order(order_id)
        record = _read_model(pg_service).get_order_record(order_id)
        assert record is not None
        assert record["acceptance_status"] == "accepted"
        assert len(_read_model(pg_service).list_order_records()) == 1


# ============================================================
# 2. rejected 归因
# ============================================================


class TestRejectionClassification:
    def test_zero_requirement_count_is_empty_input(self):
        assert _classify_failure(
            [{"metric": "requirement_coverage", "actual": None}],
            {"requirement_count": 0},
        ) == RejectionClass.EMPTY_INPUT

    def test_all_actuals_none_is_empty_input(self):
        assert _classify_failure(
            [{"metric": "requirement_coverage", "actual": None},
             {"metric": "metrics_defined", "actual": None}],
            {"requirement_count": 3},
        ) == RejectionClass.EMPTY_INPUT

    def test_rule_conflict_beats_coverage(self):
        """规则矛盾优先归因——先修规则，补覆盖率没意义"""
        assert _classify_failure(
            [{"metric": "rule_consistency", "actual": False},
             {"metric": "requirement_coverage", "actual": 80}],
            {"requirement_count": 3, "rule_consistency": False, "requirement_coverage": 80},
        ) == RejectionClass.CONFLICT

    def test_coverage_below_target(self):
        assert _classify_failure(
            [{"metric": "requirement_coverage", "actual": 80}],
            {"requirement_count": 3, "requirement_coverage": 80},
        ) == RejectionClass.INSUFFICIENT_COVERAGE

    def test_coverage_metric_name_is_not_hardcoded(self):
        """覆盖率判据换个盒子就叫别的名字——写死名字会把真原因归成 STRUCTURAL"""
        assert _classify_failure(
            [{"metric": "source_coverage", "actual": 80}],
            {"requirement_count": 3, "source_coverage": 80},
        ) == RejectionClass.INSUFFICIENT_COVERAGE

    def test_coverage_without_value_stays_structural(self):
        """名字像覆盖率但没取到值（None）→ 不算覆盖率不足，落到结构类"""
        assert _classify_failure(
            [{"metric": "source_coverage", "actual": None},
             {"metric": "trace_integrity", "actual": False}],
            {"requirement_count": 3},
        ) == RejectionClass.STRUCTURAL

    def test_remaining_metrics_are_structural(self):
        assert _classify_failure(
            [{"metric": "reference_integrity", "actual": False}],
            {"requirement_count": 3, "requirement_coverage": 100},
        ) == RejectionClass.STRUCTURAL


@requires_pg
class TestAcceptanceOutcomeCarriesReason:
    def test_accepted_has_no_rejection_class(self, pg_service):
        intake = _intake(pg_service, {"sample_id": "s1", "kind": "k"})
        order_id = intake["order"]["order_id"]
        pg_service.execute_order(order_id)
        record = _read_model(pg_service).get_order_record(order_id)
        assert record["acceptance_status"] == "accepted"
        assert record["rejection_class"] is None

    def test_acceptance_status_persisted_to_store(self, pg_service):
        intake = _intake(pg_service, {"sample_id": "s1", "kind": "k"})
        order_id = intake["order"]["order_id"]
        pg_service.execute_order(order_id)
        rec = _read_model(pg_service).get_order_record(order_id)
        assert rec["acceptance_status"] == "accepted"
        assert rec.get("rejection_class") is None
