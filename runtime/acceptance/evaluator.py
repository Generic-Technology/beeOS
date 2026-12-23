"""
runtime.acceptance.evaluator - Acceptance 阶段评估器

按 [beebox-design.md §3.4.6] 实现：
- execution COMPLETED → AWAITING_ACCEPTANCE
- 按 definition.result.acceptance 逐条判定 result 数据
- 全通过 → ACCEPTED
- 任一失败 → 按 contract.exceptions 决定：no_deliver / rollback / escalate
- rollback → COMPENSATING_ACCEPTANCE（执行反向 op 后回 AWAITING_ACCEPTANCE）
- escalate → 触发 queen 接管

本 PoC：
- 实现 ACCEPTED / REJECTED / COMPENSATING_ACCEPTANCE 三种判定
- escalate 走 queen hook（runtime/plugins/queen.py）
- rollback 暂不实现反向 op（标记 COMPENSATING_ACCEPTANCE，回 AWAITING_ACCEPTANCE）
"""

from __future__ import annotations

from typing import Any

from core.contract import AcceptanceRule, ResultDef, is_not_applicable
from runtime.acceptance.exceptions import (
    _classify_failure,
    _find_exception_rule,
)
from runtime.execution.context import (
    DECISION_HUMAN_REVIEW,
    AcceptanceEvaluation,
    AcceptanceStatus,
    ExecutionContext,
    ExecutionStatus,
)

# ============================================================
# 单条 acceptance rule 评估
# ============================================================


def _evaluate_rule(rule: AcceptanceRule, result: dict[str, Any]) -> bool | None:
    """评估单条 acceptance rule

    Args:
        rule: AcceptanceRule（metric + op + value）
        result: execution 业务结果 dict

    Returns:
        True = pass, False = fail, None = **不适用**

    None 不是「缺值」也不是「失败」，是「这条判据对这次产出用不上」。
    典型：票上没印单价，却要验「数量 × 单价 == 金额」——无从检验，
    不该说它过，也不该说它错。混进 pass 是撒谎，混进 fail 同样是撒谎。
    """
    actual = result.get(rule.metric)
    if is_not_applicable(actual):
        return None

    if rule.op == "eq":
        return actual == rule.value
    if rule.op == "gte":
        return actual is not None and actual >= rule.value
    if rule.op == "lte":
        return actual is not None and actual <= rule.value
    if rule.op == "in":
        return actual in rule.value
    if rule.op == "match":
        # 简单 substring 匹配
        return actual is not None and rule.value in str(actual)

    raise ValueError(f"unknown op: {rule.op}")


# ============================================================
# Acceptance 评估器
# ============================================================


def evaluate_acceptance(
    execution: ExecutionContext,
    contract: ResultDef,
    queen_decision_fn=None,
) -> AcceptanceEvaluation:
    """评估 execution 的 acceptance

    Args:
        execution: 已 COMPLETED 的 execution（必须 status=COMPLETED）
        contract: beeBox definition.result（含 acceptance + exceptions）
        queen_decision_fn: queen 决策函数（escalate 时调用，可选）

    Returns:
        AcceptanceEvaluation（含 status + 通过/失败规则 + 触发的 exception action）

    状态转移：
    - 无 fail（n/a 不算 fail）→ ACCEPTED
    - 有 fail + exception=rollback → COMPENSATING_ACCEPTANCE（PoC 不执行反向 op，直接回 AWAITING）
    - 有 fail + exception=escalate → REJECTED（queen 决策）
    - 有 fail + exception=no_deliver → REJECTED
    - 有 fail 无 exception → REJECTED（默认）

    n/a（判据对本次产出用不上）既不挡 ACCEPTED，也不进 passed_rules——
    它进 not_applicable_rules，由看板单独列出来。说成「通过」是撒谎。
    """
    if execution.status.value != "completed":
        raise ValueError(
            f"acceptance requires execution.status=completed, got {execution.status.value}"
        )

    result = execution.result or {}
    passed: list[str] = []
    failed: list[dict[str, Any]] = []
    not_applicable: list[str] = []

    for rule in contract.acceptance:
        error: str | None = None
        try:
            ok = _evaluate_rule(rule, result)
        except Exception as e:
            ok = False
            error = str(e)

        # 三态：None = 用不上，不进 failed 也不进 passed
        if ok is None:
            not_applicable.append(rule.metric)
            continue
        if ok:
            passed.append(rule.metric)
        else:
            entry = {
                "metric": rule.metric,
                "op": rule.op,
                "expected": rule.value,
                "actual": result.get(rule.metric),
            }
            if error is not None:
                entry["error"] = error
            failed.append(entry)

    # 全 pass（n/a 不算失败）
    if not failed:
        return AcceptanceEvaluation(
            status=AcceptanceStatus.ACCEPTED,
            passed_rules=passed,
            failed_rules=[],
            not_applicable_rules=not_applicable,
        )

    # 有 fail：找 exception 规则
    exception = _find_exception_rule(contract.exceptions, result)

    rejection_class = _classify_failure(
        failed, result, contract.empty_input_metric,
    )

    # 没匹配到 exception：默认 REJECTED
    if exception is None:
        return AcceptanceEvaluation(
            status=AcceptanceStatus.REJECTED,
            passed_rules=passed,
            failed_rules=failed,
            not_applicable_rules=not_applicable,
            rejection_class=rejection_class,
            exception_action=None,
        )

    if exception.action == "no_deliver":
        return AcceptanceEvaluation(
            status=AcceptanceStatus.REJECTED,
            passed_rules=passed,
            failed_rules=failed,
            not_applicable_rules=not_applicable,
            rejection_class=rejection_class,
            exception_action="no_deliver",
        )

    if exception.action == "rollback":
        # PoC 简化：标记 COMPENSATING_ACCEPTANCE（实际生产要执行反向 op）
        return AcceptanceEvaluation(
            status=AcceptanceStatus.COMPENSATING_ACCEPTANCE,
            passed_rules=passed,
            failed_rules=failed,
            not_applicable_rules=not_applicable,
            exception_action="rollback",
        )

    if exception.action == "escalate":
        # **默认交给人**（2026-11-01 改）：
        # 例外写 `action="escalate"`，而每一条 escalate 例外在盒子里的
        # 注释都是「升级人工」「送人」——**升级的意思就是交给人看**。
        #
        # 以前这里是 `queen_decision = "pending"`，然后不管判成什么
        # 验收一律 REJECTED → **决策没有牙齿**，而且没人接的拒绝
        # 比多问一句更糟。现在：没有 queen 决策函数也照样交给人。
        queen_decision = DECISION_HUMAN_REVIEW
        if queen_decision_fn is not None:
            queen_decision = queen_decision_fn(execution, failed)
        return AcceptanceEvaluation(
            status=AcceptanceStatus.REJECTED,  # 验收层：没过
            passed_rules=passed,
            failed_rules=failed,
            not_applicable_rules=not_applicable,
            rejection_class=rejection_class,
            exception_action="escalate",
            queen_decision=queen_decision,
        )

    raise ValueError(f"unknown exception action: {exception.action}")

# ============================================================
# 验收结论 → 履约层状态
# ============================================================


def apply_acceptance(
    execution: ExecutionContext,
    evaluation: AcceptanceEvaluation,
) -> None:
    """把验收结论落到**履约层**状态上

    **为什么要有这一步**（2026-11-01 实测出来的）：
    线上那条被判红的开发盒，记录里是
    `status=completed` + `acceptance_status=rejected`——
    一次**没交付**的履约，履约层却写着「跑完了」。

    两层各说各话，读者只能自己猜「跑完了到底是成了还是没成」。
    判据在验收层、交付在履约层，那**履约层的终态就该说「交付了没有」**。

    口径（一句话一条，理由在括号里）：

    | 验收结果 | 履约层 | 为什么 |
    |---|---|---|
    | 通过 | `completed` | 交付了 |
    | 不通过 + 例外 `no_deliver` | `rejected` | 合同说「不交付」，这是**明确的不交付**，不是「跑挂了」 |
    | 不通过 + 例外 `escalate`，queen 判 `human_review` | `waiting_external` | 要**等人给个说法**（见下） |
    | 不通过 + 例外 `escalate`，其它决策 | `rejected` | queen 接管了，但这次不交付 |
    | 不通过 + 例外 `rollback` | 不动（保持 `completed`） | 补偿还没做（反向 op 的设计还没定）；等那边定下来再改成 `compensating` |
    | 不通过 + 没匹配到例外 | `failed` | 没成，且没人接 |

    **「等外部」为什么是真的在等**：
    queen 的 escalate 决策今天只被**记成一个字符串**
    （`human_review` / `auto_resolve` / `observe_only`），
    然后不管判成什么，验收一律返回 REJECTED——
    **决策没有牙齿**：queen 说「要人看」，系统还是直接拒了。

    现在 `human_review` 会让这次履约**停在 `waiting_external`**，
    并把「等什么、为什么等、谁能答」记进 `pending_external`——
    不然读者只看到「在等」，不知道在等谁。
    """
    if evaluation.status == AcceptanceStatus.ACCEPTED:
        # 交付了 → 履约层保持 completed
        return

    if evaluation.status == AcceptanceStatus.COMPENSATING_ACCEPTANCE:
        # 补偿还没实现：履约层先不动（见函数说明）
        return

    if evaluation.status == AcceptanceStatus.REJECTED:
        if (
            evaluation.exception_action == "escalate"
            and evaluation.queen_decision == DECISION_HUMAN_REVIEW
        ):
            execution.pending_external = {
                "kind": "acceptance_decision",
                "question": (
                    "验收没过，且合同要求升级给人判定——"
                    "这次交付要不要放行？"
                ),
                "failed_rules": evaluation.failed_rules,
                "rejection_class": (
                    evaluation.rejection_class.value
                    if evaluation.rejection_class else ""
                ),
                "decidable_by": "human",
                "queen_decision": evaluation.queen_decision,
            }
            execution.transition_to(
                ExecutionStatus.WAITING_EXTERNAL,
                reason=(
                    "验收不通过，合同要求升级；queen 判 human_review"
                    "——这次履约在等人给判定"
                ),
            )
            return

        action = evaluation.exception_action
        if action is None:
            # **没人接**：判据没过，又没有合同例外说「不交付」
            # → 就是没成（failed），不是「明确拒绝」。
            # 这两者的区别是「有人决定了不交付」和「没人管」。
            execution.transition_to(
                ExecutionStatus.FAILED,
                reason="验收不通过，且没有匹配的合同例外——这次没成",
            )
            return
        execution.transition_to(
            ExecutionStatus.REJECTED,
            reason=f"验收不通过（{action}）——决定不交付",
        )
        return

    # 理论上到不了这里（REJECTED / ACCEPTED / COMPENSATING 三种都覆盖了）
    execution.transition_to(
        ExecutionStatus.FAILED,
        reason=f"验收结论不认识：{evaluation.status.value}",
    )
