"""tests.test_intake_contract - 投料契约闸 + rejected 归因

覆盖两类行为契约：

1. 结构契约闸（runtime.contract.validate_payload + trigger_task）
   - 形状非法在投料口抛 TriggerError，且不产生 TaskRun
   - 空需求集结构上合法（放行到 acceptance）
2. rejected 归因（RejectionClass）
   - 空输入 / 覆盖不足 / 规则矛盾 / 结构问题四类分流

旧 WMS 盒子已删，结构契约闸的样例 schema 在测试里自建（不依赖任何业务盒子）；
投料链路的端到端用例改用 `tests/fixtures/sample_box` 夹具盒。
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from core.models import FieldDef, SchemaDef
from kanban.trigger import TriggerError, trigger_task
from runtime.acceptance import _classify_failure
from runtime.contract import validate_payload
from runtime.models import RejectionClass
from runtime.store import TaskRunStore


# ============================================================
# 1. 结构契约闸
# ============================================================


@pytest.fixture
def store() -> TaskRunStore:
    return TaskRunStore(Path(tempfile.mktemp(suffix=".jsonl")))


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


class TestIntakeRejectsBeforeFulfillment:
    """结构非法的投料在 create_task_run 之前就被拦——不产生 TaskRun"""

    def test_bad_payload_raises_and_creates_nothing(
        self, store: TaskRunStore, sample_box_registered
    ):
        with pytest.raises(TriggerError, match="violates task_schema"):
            trigger_task(
                sample_box_registered, "handle_sample_request",
                {"kind": "k"}, store,   # 缺 required 的 sample_id
            )
        assert store.list_recent() == []

    def test_unknown_box_raises(self, store: TaskRunStore):
        with pytest.raises(TriggerError, match="unknown box_id"):
            trigger_task("no_such_box", "handle_sample_request", {}, store)
        assert store.list_recent() == []

    def test_a_valid_payload_passes_the_gate(self, store: TaskRunStore, sample_box_registered):
        """形状合法 → 放行到履约 → 留下一条记录"""
        r = trigger_task(
            sample_box_registered, "handle_sample_request",
            {"sample_id": "s1", "kind": "k"}, store,
        )
        assert r["acceptance_status"] == "accepted"
        assert len(store.list_recent()) == 1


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


class TestAcceptanceOutcomeCarriesReason:
    def test_accepted_has_no_rejection_class(
        self, store: TaskRunStore, sample_box_registered
    ):
        r = trigger_task(
            sample_box_registered, "handle_sample_request",
            {"sample_id": "s1", "kind": "k"}, store,
        )
        assert r["acceptance_status"] == "accepted"
        assert r["rejection_class"] is None

    def test_acceptance_status_persisted_to_store(
        self, store: TaskRunStore, sample_box_registered
    ):
        trigger_task(
            sample_box_registered, "handle_sample_request",
            {"sample_id": "s1", "kind": "k"}, store,
        )
        rec = store.list_recent()[0]
        assert rec["acceptance_status"] == "accepted"
        assert rec.get("rejection_class") is None
