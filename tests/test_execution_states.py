"""
tests.test_execution_states - ExecutionContext 9 个状态里那 4 个「转正」的守卫

**这四个状态以前是 placeholder**（`runtime/execution/context.py` 里写着
「本 PoC 不实现转移」）：RETRYING / PARTIALLY_COMPLETED /
WAITING_EXTERNAL / REJECTED。

它们不是「多几个枚举值」——**每个状态都要有一个真的触发器**，
否则就是「声明了却没人执行」那一族病。这份测试盯住的就是
「每个状态**真的会被走到**，且走到时说的话是实话」。

| 状态 | 触发器 |
|---|---|
| RETRYING | op 传输类失败（llm_call）+ op 声明可重试 + 次数没耗尽 |
| PARTIALLY_COMPLETED | 链没走完，且**有跳声明留下了东西**（`leaves_artifact`）且它成功了 |
| WAITING_EXTERNAL | 验收不通过 + 合同例外 escalate + queen 判 human_review |
| REJECTED | 验收不通过 + 合同例外 no_deliver（**明确的不交付**） |

另外两条：

- 履约层的终态要跟验收结果对齐（以前「没交付」的履约写着 completed）
- 人给判定之后的接回与留痕由 `runtime/service.py` 的判定路径覆盖（见 test_runtime_service）
"""

from __future__ import annotations

from typing import Any

import pytest

from core.beeline_models import Bee, Beeline, Idempotency, NextRef, Operation
from runtime.acceptance.evaluator import apply_acceptance
from runtime.execution.executor import MAX_OP_ATTEMPTS, BeelineExecutor
from runtime.support.llm import LLMError
from runtime.execution.context import (
    AcceptanceEvaluation,
    AcceptanceStatus,
    RejectionClass,
    ExecutionStatus,
    create_execution_context,
)


# ============================================================
# 工具：造一条最小 beeline + 一个会按剧本失败的 runner
# ============================================================


def _beeline(*, idempotency: Idempotency | None = None,
             leaves_artifact: bool = False) -> Beeline:
    return Beeline(
        id="b_states", version=1, description="states chain",
        operations=[
            Operation(
                op_id="op1", type="noop", input_from="external",
                input="s_in", output="s_out",
                next=[NextRef(op_id="op2")], bee=Bee(type="t"),
                leaves_artifact=leaves_artifact,
            ),
            Operation(
                # **声明挂在会失败的那一跳上**——runtime 问的是
                # 「这一跳能不能重放」，不是「这一条链能不能重放」
                op_id="op2", type="boom", input_from="op1",
                input="s_out", output="s_out2",
                bee=Bee(type="t"),
                idempotency=idempotency,
            ),
        ],
    )


class _ScriptedRunner:
    """按 op_id 剧本走：op1 成功，op2 抛指定的错"""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.calls: list[str] = []

    def run(self, op_type: str, op_input: dict[str, Any]) -> Any:
        self.calls.append(op_type)
        if op_type == "boom":
            raise self.exc
        return {"ok": True}


def _run(exc: Exception, **beeline_kw) -> tuple[Any, _ScriptedRunner]:
    runner = _ScriptedRunner(exc)
    execution = create_execution_context("o", "i", "c", "r", "b_states", 1, "rt", "in")
    result = BeelineExecutor(runner).execute(
        execution, _beeline(**beeline_kw), {},
    )
    return result, runner


# ============================================================
# 1) RETRYING：传输类失败会整跳重试
# ============================================================


class TestRetrying:
    def test_a_transport_failure_retries_the_op(self):
        """传输类失败 → 这一跳重试（不是把整条链判死）

        真跑链撞过：开发盒跑了 30 轮，模型正答着时网络抖了一下
        → 整轮当场归零，前面写的代码全成孤儿。
        """
        result, runner = _run(LLMError("SSL: UNEXPECTED_EOF_WHILE_READING"))
        assert "boom" in runner.calls, "没有重试"
        assert runner.calls.count("boom") > 1, f"只跑了一次：{runner.calls}"

    def test_the_retry_is_visible_in_the_run(self):
        """「在重试」必须在履约层看得见

        光在 op 里闷头重试，看板上看它一直停在 running，
        人不知道它是在动还是死了。
        """
        result, _runner = _run(LLMError("boom"))
        transitions = [
            (e.detail or {}).get("to")
            for e in result.event_log.entries if e.event == "status_change"
        ]
        assert "retrying" in transitions, f"没有经过 retrying：{transitions}"
        assert transitions.count("running") >= 2, (
            f"重试之后没回到 running：{transitions}"
        )

    def test_every_attempt_is_recorded(self):
        """每次尝试都要留下记录——「退了几次」是事实，不是推测"""
        result, _runner = _run(LLMError("boom"))
        record = result.operations["op2"]
        assert record.attempts > 1, f"尝试次数没记：{record.attempts}"
        retries = [e for e in result.event_log.entries if e.event == "op_retry"]
        assert len(retries) >= 1, "重试没进事件流"

    def test_the_retry_count_is_bounded(self):
        """**上限必须有**：没有上限的重试 = 一条永远跑不完的履约"""
        result, runner = _run(LLMError("boom"))
        assert runner.calls.count("boom") <= MAX_OP_ATTEMPTS, (
            f"重试没上限：{runner.calls.count('boom')}"
        )
        assert result.status in (ExecutionStatus.FAILED, ExecutionStatus.PARTIALLY_COMPLETED)

    def test_an_op_that_declares_forbidden_is_not_retried(self):
        """**有副作用的 op 不许重试**——重放会重复做事

        有副作用的 op（例如提交代码）：重放一次 = 两个 commit。
        所以它声明 forbidden，runtime 就不许重试它。
        """
        result, runner = _run(
            LLMError("boom"),
            idempotency=Idempotency(mode="forbidden"),
        )
        assert runner.calls.count("boom") == 1, (
            f"声明了不许重放却重试了：{runner.calls}"
        )

    def test_a_box_logic_error_is_not_retried(self):
        """盒子逻辑错（op_error）重试也修不好——不浪费轮次"""
        result, runner = _run(ValueError("盒子自己算错了"))
        assert runner.calls.count("boom") == 1, f"逻辑错也重试了：{runner.calls}"

    def test_a_parse_error_is_not_retried(self):
        """模型答了但格式不对 → 同一个 prompt 再问一次大概率还是那样

        盒子自己的循环会带着**反馈**重新问，那才有用。
        """
        from runtime.support.llm import LLMParseError

        result, runner = _run(LLMParseError("不是 JSON"))
        assert runner.calls.count("boom") == 1, f"解析错也重试了：{runner.calls}"


# ============================================================
# 2) PARTIALLY_COMPLETED：有东西留在现场 ≠ 什么都没发生
# ============================================================


class TestPartiallyCompleted:
    def test_a_leftover_artifact_is_reported_as_partial(self):
        """链没走完，但**有东西留在现场** → 部分完成

        开发盒：第 2 跳提交了代码、第 3 跳构建没过 →
        仓里躺着一个提交和一个分支。读者必须能知道这件事。
        """
        result, _runner = _run(
            ValueError("build failed"),
            leaves_artifact=True,
        )
        assert result.status == ExecutionStatus.PARTIALLY_COMPLETED, (
            f"有残留却只记了失败：{result.status}"
        )

    def test_nothing_left_behind_is_a_plain_failure(self):
        """没留下任何东西 → 就是失败

        需求盒的第 1 跳（把句子切碎）也是「成功完成」，
        可它什么都没留下（碎句只在内存里）——
        runtime 分不出这两者，**只有盒子知道**（leaves_artifact）。
        """
        result, _runner = _run(ValueError("boom"))
        assert result.status == ExecutionStatus.FAILED, (
            f"什么都没留下却记成部分完成：{result.status}"
        )

    def test_the_reason_names_what_was_left(self):
        """理由要指名是哪一跳留下了东西——读者才知道去哪儿找"""
        result, _runner = _run(
            ValueError("boom"), leaves_artifact=True,
        )
        reasons = [
            str((e.detail or {}).get("reason") or "")
            for e in result.event_log.entries if e.event == "status_change"
        ]
        assert any("op1" in r for r in reasons), (
            f"理由没指名留下的那一跳：{reasons}"
        )


# ============================================================
# 3) REJECTED：明确的不交付，不是「跑挂了」
# ============================================================


def _evaluation(
    *, action: str | None = "no_deliver",
    queen_decision: str | None = None,
) -> AcceptanceEvaluation:
    return AcceptanceEvaluation(
        status=AcceptanceStatus.REJECTED,
        passed_rules=[],
        failed_rules=[{"metric": "review_coverage", "actual": False}],
        not_applicable_rules=[],
        rejection_class=RejectionClass.STRUCTURAL,
        exception_action=action,
        queen_decision=queen_decision,
    )


class TestRejected:
    def test_no_deliver_means_the_run_says_rejected(self):
        """合同说「不交付」→ 履约层说「没交付」

        以前履约层写的是 completed —— 一次没交付的履约写着「跑完了」。
        """
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        execution.transition_to(ExecutionStatus.RUNNING, reason="x")
        execution.transition_to(ExecutionStatus.COMPLETED, reason="x")
        apply_acceptance(execution, _evaluation(action="no_deliver"))
        assert execution.status == ExecutionStatus.REJECTED

    def test_a_failure_without_an_exception_rule_is_failed(self):
        """验收不通过、又没人接 → 就是失败"""
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        execution.transition_to(ExecutionStatus.RUNNING, reason="x")
        execution.transition_to(ExecutionStatus.COMPLETED, reason="x")
        apply_acceptance(execution, _evaluation(action=None))
        assert execution.status == ExecutionStatus.FAILED


# ============================================================
# 4) WAITING_EXTERNAL：等外部，且能接回去
# ============================================================


class TestWaitingExternal:
    def _parked_run(self) -> Any:
        execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
        execution.transition_to(ExecutionStatus.RUNNING, reason="x")
        execution.transition_to(ExecutionStatus.COMPLETED, reason="x")
        apply_acceptance(
            execution, _evaluation(action="escalate", queen_decision="human_review"),
        )
        return execution

    def test_human_review_parks_the_run(self):
        """queen 说「要人看」→ 这次履约**停在等判定**

        以前这个决策只被记成一个字符串，然后不管判成什么一律 REJECTED——
        **决策没有牙齿**。
        """
        execution = self._parked_run()
        assert execution.status == ExecutionStatus.WAITING_EXTERNAL
        assert execution.pending_external, "没记「在等什么」"
        assert execution.pending_external["kind"] == "acceptance_decision"
        assert execution.pending_external["failed_rules"], (
            "没记「为什么需要人判」——判的人不知道该看什么"
        )

    def test_other_queen_decisions_do_not_park(self):
        """auto_resolve / observe_only 不等人 → 直接拒"""
        for decision in ("auto_resolve", "observe_only"):
            execution = create_execution_context("o", "i", "c", "r", "b", 1, "rt", "in")
            execution.transition_to(ExecutionStatus.RUNNING, reason="x")
            execution.transition_to(ExecutionStatus.COMPLETED, reason="x")
            apply_acceptance(
                execution, _evaluation(action="escalate", queen_decision=decision),
            )
            assert execution.status == ExecutionStatus.REJECTED, decision
