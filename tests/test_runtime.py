"""tests.test_runtime - Runtime + ExecutionContext + Executor + Acceptance

覆盖范围：
- ExecutionContext 状态机（白名单转移）
- HandlerRunner：op 分派机制；各盒子的 op 实现由盒子自带
- BeelineExecutor：起点查找 + 分支推进 + 终态判定
- Acceptance：rule 评估 + 4 状态转移 + exception action
- 端到端：definition + beeline + executor + acceptance
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tests.fixtures.sample_box import get_definition
from tests.fixtures.sample_box.runner import RUNNER as SAMPLE_RUNNER
from tests.fixtures.sample_box.beeline import get_beeline as get_sample_beeline
from core.beeline_models import Beeline, Bee, NextRef, Operation
from core.models import AcceptanceRule, ExceptionRule, ResultDef
from runtime import (
    BeelineExecutor,
    HandlerRunner,
    ExecutionStatus,
    AcceptanceStatus,
    create_execution_context,
    evaluate_acceptance,
)
from runtime.execution.context import ALLOWED_TRANSITIONS


# ============================================================
# ExecutionContext 状态机
# ============================================================


class TestExecutionContextStateMachine:
    def test_create_execution_context_default_triggered(self):
        t = create_execution_context(
            originator="orders.api",
            intent="handle_x",
            contract_ref="schema_x",
            release_id="box@v1",
            beeline_id="beeline_x",
            beeline_version=1,
            runtime_id="r1",
            instance_id="i1",
        )
        assert t.status == ExecutionStatus.TRIGGERED
        assert t.order_id is None
        assert "identity" not in t.model_dump()

    def test_legal_transition_triggered_to_running(self):
        t = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        t.transition_to(ExecutionStatus.RUNNING, reason="start")
        assert t.status == ExecutionStatus.RUNNING
        assert t.started_at is not None

    def test_legal_transition_running_to_completed(self):
        t = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        t.transition_to(ExecutionStatus.RUNNING)
        t.transition_to(ExecutionStatus.COMPLETED, reason="done")
        assert t.status == ExecutionStatus.COMPLETED
        assert t.finished_at is not None

    def test_illegal_transition_blocked(self):
        t = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        # 不能从 triggered 直接跳 completed
        with pytest.raises(ValueError, match="illegal execution transition"):
            t.transition_to(ExecutionStatus.COMPLETED)

    def test_terminal_states_cannot_transition(self):
        t = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        t.transition_to(ExecutionStatus.RUNNING)
        t.transition_to(ExecutionStatus.COMPLETED)
        with pytest.raises(ValueError, match="illegal"):
            t.transition_to(ExecutionStatus.RUNNING)

    def test_event_log_records_status_changes(self):
        t = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        t.transition_to(ExecutionStatus.RUNNING, reason="start")
        t.transition_to(ExecutionStatus.COMPLETED, reason="done")
        status_changes = [e for e in t.event_log.entries if e.event == "status_change"]
        assert len(status_changes) == 2
        assert status_changes[0].detail["to"] == "running"
        assert status_changes[1].detail["to"] == "completed"

    def test_is_terminal(self):
        t = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        assert not t.is_terminal()
        t.transition_to(ExecutionStatus.RUNNING)
        t.transition_to(ExecutionStatus.COMPLETED)
        assert t.is_terminal()


# ============================================================
# HandlerRunner + 库存不足盒的 runner
# ============================================================


class TestHandlerRunner:
    def test_supports_known_op_types(self):
        runner = SAMPLE_RUNNER
        for op_type in [
            "sample_classify",
            "sample_resolve",
            "sample_notify",
            "sample_escalate",
        ]:
            assert runner.supports(op_type), f"missing {op_type}"

    def test_classify_returns_classification(self):
        runner = SAMPLE_RUNNER
        out = runner.run("sample_classify", {
            "sample_id": "s1",
            "kind": "demo",
            "amount": 100,
        })
        assert out["sample_id"] == "s1"
        assert out["kind"] == "demo"
        assert out["amount"] == 100

    def test_resolve_returns_resolved(self):
        runner = SAMPLE_RUNNER
        out = runner.run("sample_resolve", {"sample_id": "s1"})
        assert out["sample_state"] == "resolved"
        assert out["notified"] is False  # 未通知，等 sample_notify

    def test_notify_marks_notified(self):
        runner = SAMPLE_RUNNER
        out = runner.run("sample_notify", {
            "sample_state": "resolved",
            "steps": ["resolve"],
        })
        assert out["notified"] is True

    def test_unknown_op_type_raises(self):
        runner = SAMPLE_RUNNER
        with pytest.raises(NotImplementedError):
            runner.run("nonexistent_op_type", {})


# ============================================================
# BeelineExecutor
# ============================================================

def _queen_decision_word(execution, rules: list[dict]) -> str:
    """按**盒级插件**做一次升级决策，取决策词

    升级决策已收编成盒级插件（`queen_escalation`），
    插件实现返回**完整决策对象**——这里只取其中的决策词。
    """
    from runtime.plugins.queen import queen_escalation_plugin

    decision = queen_escalation_plugin(
        {"result": execution.result or {}, "failed_rules": []},
        {"escalation_rules": rules},
    )
    return decision["decision"]

def _make_simple_beeline() -> Beeline:
    """简单 beeline：a → b → c（终态）"""
    return Beeline(
        id="b_simple",
        version=1,
        description="simple linear chain",
        operations=[
            Operation(
                op_id="a",
                type="sample_classify",  # 夹具盒的 runner 认得
                input_from="external",
                input="schema_in",
                output="schema_a_out",
                next=[NextRef(op_id="b")],
                bee=Bee(type="t"),
            ),
            Operation(
                op_id="b",
                type="sample_notify",  # 夹具盒的 runner 认得
                input_from="a",
                input="schema_a_out",
                output="schema_b_out",
                next=[NextRef(op_id="c")],
                bee=Bee(type="t"),
            ),
            Operation(
                op_id="c",
                type="sample_escalate",  # 夹具盒的 runner 认得
                input_from="b",
                input="schema_b_out",
                output="schema_c_out",
                next=[],
                bee=Bee(type="t"),
            ),
        ],
    )


def _make_branched_beeline() -> Beeline:
    """分支 beeline：a → b (when ok) | c (fallback)"""
    return Beeline(
        id="b_branch",
        version=1,
        description="branched chain",
        operations=[
            Operation(
                op_id="a",
                type="sample_resolve",  # 输出 sample_state=resolved
                input_from="external",
                input="s",
                output="s",
                next=[
                    NextRef(op_id="b", when="sample_state == resolved"),
                    NextRef(op_id="c"),
                ],
                bee=Bee(type="t"),
            ),
            Operation(
                op_id="b",
                type="sample_notify",
                input_from="a",
                input="s",
                output="s",
                next=[],
                bee=Bee(type="t"),
            ),
            Operation(
                op_id="c",
                type="sample_escalate",
                input_from="a",
                input="s",
                output="s",
                next=[],
                bee=Bee(type="t"),
            ),
        ],
    )


class TestBeelineExecutor:
    def test_executor_runs_linear_chain(self):
        beeline = _make_simple_beeline()
        execution = create_execution_context("o", "i", "c", "r", beeline.id, 1, "rt", "in")

        executor = BeelineExecutor(SAMPLE_RUNNER)
        result = executor.execute(execution, beeline, {})

        assert result.status == ExecutionStatus.COMPLETED
        assert set(result.operations.keys()) == {"a", "b", "c"}
        assert all(op.status == "completed" for op in result.operations.values())

    def test_executor_picks_branched_path(self):
        # sample_resolve 总是返回 sample_state=resolved
        beeline = _make_branched_beeline()
        execution = create_execution_context("o", "i", "c", "r", beeline.id, 1, "rt", "in")

        executor = BeelineExecutor(SAMPLE_RUNNER)
        result = executor.execute(execution, beeline, {})

        assert result.status == ExecutionStatus.COMPLETED
        # 走了 b 分支（没走 c）
        assert "a" in result.operations
        assert "b" in result.operations
        assert "c" not in result.operations

    def test_executor_fails_on_multiple_starts(self):
        # beeline 有 2 个 start op（model 不禁止这个，executor 必须处理）
        beeline = Beeline(
            id="b_multi_start",
            version=1,
            description="x",
            operations=[
                Operation(
                    op_id="a",
                    type="sample_classify",
                    input_from="external",
                    input="s",
                    output="s",
                    next=[],
                    bee=Bee(type="t"),
                ),
                Operation(
                    op_id="b",
                    type="sample_notify",
                    input_from="external",
                    input="s",
                    output="s",
                    next=[],
                    bee=Bee(type="t"),
                ),
            ],
        )
        execution = create_execution_context("o", "i", "c", "r", beeline.id, 1, "rt", "in")
        executor = BeelineExecutor(SAMPLE_RUNNER)
        result = executor.execute(execution, beeline, {})
        assert result.status == ExecutionStatus.FAILED
        assert "multiple start ops" in (result.event_log.entries[-1].detail or {}).get("reason", "")

    def test_executor_records_event_log(self):
        beeline = _make_simple_beeline()
        execution = create_execution_context("o", "i", "c", "r", beeline.id, 1, "rt", "in")

        executor = BeelineExecutor(SAMPLE_RUNNER)
        result = executor.execute(execution, beeline, {})

        events = [e.event for e in result.event_log.entries]
        # 应该包含：status_change (triggered→running) + 3×(op_start + op_finish) + status_change (running→completed)
        assert "status_change" in events
        assert "op_start" in events
        assert "op_finish" in events
        assert events.count("op_start") == 3
        assert events.count("op_finish") == 3

    def test_executor_handles_unknown_op_type(self):
        beeline = Beeline(
            id="b_bad_op",
            version=1,
            description="x",
            operations=[
                Operation(
                    op_id="bad",
                    type="nonexistent_op_type",
                    input_from="external",
                    input="s",
                    output="s",
                    next=[],
                    bee=Bee(type="t"),
                ),
            ],
        )
        execution = create_execution_context("o", "i", "c", "r", beeline.id, 1, "rt", "in")
        executor = BeelineExecutor(SAMPLE_RUNNER)
        result = executor.execute(execution, beeline, {})
        assert result.status == ExecutionStatus.FAILED
        assert "bad" in result.operations
        assert result.operations["bad"].status == "failed"


# ============================================================
# Acceptance 评估
# ============================================================


def _make_contract_with_acceptance(rules: list[AcceptanceRule]) -> ResultDef:
    return ResultDef(
        type="x_resolved",
        result_schema="schema_x",
        acceptance=rules,
        exceptions=[],
    )


class TestAcceptance:
    def test_all_pass_returns_accepted(self):
        contract = _make_contract_with_acceptance([
            AcceptanceRule(metric="ok", op="eq", value=True),
            AcceptanceRule(metric="count", op="gte", value=5),
        ])
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        execution.transition_to(ExecutionStatus.RUNNING)
        execution.transition_to(ExecutionStatus.COMPLETED)
        execution.result = {"ok": True, "count": 10}

        eval_result = evaluate_acceptance(execution, contract)
        assert eval_result.status == AcceptanceStatus.ACCEPTED
        assert eval_result.passed_rules == ["ok", "count"]
        assert eval_result.failed_rules == []

    def test_any_fail_returns_rejected_default(self):
        contract = _make_contract_with_acceptance([
            AcceptanceRule(metric="ok", op="eq", value=True),
        ])
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        execution.transition_to(ExecutionStatus.RUNNING)
        execution.transition_to(ExecutionStatus.COMPLETED)
        execution.result = {"ok": False}

        eval_result = evaluate_acceptance(execution, contract)
        assert eval_result.status == AcceptanceStatus.REJECTED
        assert eval_result.passed_rules == []
        assert len(eval_result.failed_rules) == 1

    def test_failure_with_no_deliver_exception(self):
        contract = ResultDef(
            type="x_resolved",
            result_schema="schema_x",
            acceptance=[AcceptanceRule(metric="ok", op="eq", value=True)],
            exceptions=[ExceptionRule(condition="ok == false", action="no_deliver")],
        )
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        execution.transition_to(ExecutionStatus.RUNNING)
        execution.transition_to(ExecutionStatus.COMPLETED)
        execution.result = {"ok": False}

        eval_result = evaluate_acceptance(execution, contract)
        assert eval_result.status == AcceptanceStatus.REJECTED
        assert eval_result.exception_action == "no_deliver"

    def test_failure_with_rollback_exception(self):
        contract = ResultDef(
            type="x_resolved",
            result_schema="schema_x",
            acceptance=[AcceptanceRule(metric="ok", op="eq", value=True)],
            exceptions=[ExceptionRule(condition="ok == false", action="rollback")],
        )
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        execution.transition_to(ExecutionStatus.RUNNING)
        execution.transition_to(ExecutionStatus.COMPLETED)
        execution.result = {"ok": False}

        eval_result = evaluate_acceptance(execution, contract)
        assert eval_result.status == AcceptanceStatus.COMPENSATING_ACCEPTANCE
        assert eval_result.exception_action == "rollback"

    def test_failure_with_escalate_calls_queen(self):
        queen_called = []

        def queen_fn(execution, failed):
            queen_called.append(True)
            return "human_review"

        contract = ResultDef(
            type="x_resolved",
            result_schema="schema_x",
            acceptance=[AcceptanceRule(metric="ok", op="eq", value=True)],
            exceptions=[ExceptionRule(condition="ok == false", action="escalate")],
        )
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        execution.transition_to(ExecutionStatus.RUNNING)
        execution.transition_to(ExecutionStatus.COMPLETED)
        execution.result = {"ok": False}

        eval_result = evaluate_acceptance(execution, contract, queen_decision_fn=queen_fn)
        assert queen_called == [True]
        assert eval_result.queen_decision == "human_review"
        assert eval_result.exception_action == "escalate"

    def test_acceptance_requires_completed_status(self):
        contract = _make_contract_with_acceptance([])
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        # status 还是 triggered
        with pytest.raises(ValueError, match="requires execution.status=completed"):
            evaluate_acceptance(execution, contract)


# ============================================================
# 端到端：definition + beeline + executor + acceptance
# ============================================================


class TestEndToEnd:
    def test_sample_box_full_flow(self):
        box = get_definition()
        beeline = get_sample_beeline()

        input_data = {
            "sample_id": "s_001",
            "kind": "demo",
            "amount": 350.0,
        }

        execution = create_execution_context(
            originator="orders.api",
            intent="handle_sample_request",
            contract_ref=box.result.result_schema,
            release_id=f"{box.id}@v{box.version}",
            beeline_id=beeline.id,
            beeline_version=beeline.version,
            runtime_id="runtime_dev_local",
            instance_id="instance_local_001",
        )

        executor = BeelineExecutor(SAMPLE_RUNNER)
        execution = executor.execute(execution, beeline, input_data)

        # execution 必须 COMPLETED
        assert execution.status == ExecutionStatus.COMPLETED
        # beeline 必须至少跑了 sample_classify
        assert "sample_classify" in execution.operations
        # 所有 op 都 completed（没有失败）
        for rec in execution.operations.values():
            assert rec.status == "completed", f"op {rec.op_id} failed"

        # acceptance 跑得通（即使 REJECTED 是合法结果）
        eval_result = evaluate_acceptance(
            execution,
            box.result,
            queen_decision_fn=lambda tr, failed: _queen_decision_word(
                tr, box.plugins[0].params.get("escalation_rules", []),
            ),
        )
        assert eval_result.status in (
            AcceptanceStatus.ACCEPTED,
            AcceptanceStatus.REJECTED,
            AcceptanceStatus.COMPENSATING_ACCEPTANCE,
        )
        # event_log 至少 1 条
        assert len(execution.event_log.entries) > 0

    def test_sample_box_event_log_trail(self):
        box = get_definition()
        beeline = get_sample_beeline()
        execution = create_execution_context(
            "o", "handle_sample_request", box.result.result_schema,
            f"{box.id}@v{box.version}", beeline.id, beeline.version,
            "rt", "in",
        )
        BeelineExecutor(SAMPLE_RUNNER).execute(execution, beeline, {"sample_id": "s_001"})

        events = [e.event for e in execution.event_log.entries]
        # 必须含 status_change + op_start + op_finish
        assert "status_change" in events
        assert "op_start" in events
        assert "op_finish" in events
        # 必须出现 triggered → running → completed 两次状态变化
        status_changes = [e.detail["to"] for e in execution.event_log.entries if e.event == "status_change"]
        assert "running" in status_changes
        assert "completed" in status_changes

    def test_queen_escalation_handler_basic(self):
        """盒子说「升级给人看」→ runtime 的决策词必须是 `human_review`

        **为什么改（2026-11-01）**：以前这里断言的是 `queen.escalate_to_human`。
        那个词**验收层不认识**——验收层认 `human_review`，
        两套词各说各话，于是 escalate 永远落 `rejected`，
        **`waiting_external` 一次都没被走到过**。

        决策词表现在只有三个（human_review / auto_resolve / observe_only），
        盒子的 action（`escalate_to_human`）由 runtime 映射过来。
        """
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        # 字段名是**盒子自己的**——runtime 不认识它，只管求值。
        execution.result = {"amount": 600}

        rules = [
            {"trigger": "amount > 500", "action": "escalate_to_human"},
        ]
        decision = _queen_decision_word(execution, rules)
        assert decision == "human_review"

    def test_queen_escalation_no_rule_match(self):
        """没命中任何升级规则 → **仍然交给人看**

        **为什么改了（2026-11-01）**：以前这里断言 `auto_resolve`
        ——「没规则 = 不升级 = 直接拒掉」。

        可盒子的例外写的是 `action="escalate"`，而每一条 escalate 例外
        在盒子里的注释都是「升级人工」「送人」——**升级的意思就是交给人看**。
        按旧口径，一次 escalate 会变成**没人看的拒绝**：
        读者看到「没交付」，却没人被叫来。

        现在：Queen 只能**按盒子明说的**降级（`auto_resolve` / `observe_only`），
        自己不许决定「这事不用人看」。
        """
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        execution.result = {"amount": 100}

        rules = [
            {"trigger": "amount > 500", "action": "escalate_to_human"},
        ]
        decision = _queen_decision_word(execution, rules)
        assert decision == "human_review"

    def test_the_queen_may_downgrade_only_when_the_box_says_so(self):
        """**盒子明说「这个我自动解决」→ 才不升级**

        这是 Queen 唯一的降级权：它不能自己决定不升级，
        但盒子可以把某条情况声明成 `auto_resolve`。
        """
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        execution.result = {"amount": 100}

        rules = [
            {"trigger": "amount < 200", "action": "auto_resolve"},
        ]
        decision = _queen_decision_word(execution, rules)
        assert decision == "auto_resolve"
