"""根据验收结论同步记录履约单、子项和任务的状态。"""

from __future__ import annotations

from typing import Any, Optional

from runtime.acceptance.evaluator import apply_acceptance, evaluate_acceptance
from runtime.execution.context import (
    DECISION_HUMAN_REVIEW,
    AcceptanceStatus,
    ExecutionContext,
    ExecutionStatus,
)
from runtime.fulfillment.scheduler import open_ready_orders
from runtime.persistence.repository import as_uuid, utcnow
from runtime.persistence.statuses import BUILTIN_OP_ACCEPTANCE
from runtime.plugins.engine import (
    EXTENSION_ESCALATE,
    PluginFailure,
    abort_on_plugin_failure,
    call_plugins,
    record_plugin_execution,
)
from runtime.plugins.queen import default_escalation_decision
from runtime.support.resources import BoxBinding, RuntimeResources
from runtime.task.lifecycle import apply_item_outcome


def _decide_escalation(
    binding: BoxBinding,
    execution: ExecutionContext,
    failed_rules: list[dict[str, Any]],
) -> dict[str, Any]:
    """按盒级插件做一次升级决策（规则住在插件参数里，runtime 只做通用求值）"""
    definition = binding.definition
    bindings = [
        b for b in definition.plugins if b.extension_point == EXTENSION_ESCALATE
    ]
    if not bindings:
        return default_escalation_decision()

    context = binding.plugin_context
    if context is None:
        # fail closed：声明了升级决策插件却找不到装配快照 → 规则没法求值
        raise PluginFailure(
            bindings[0].id,
            EXTENSION_ESCALATE,
            RuntimeError(
                f"盒子声明了升级决策插件 {bindings[0].id!r}，"
                "但找不到它的插件上下文（装配快照）——规则没法求值"
            ),
        )
    try:
        decisions = call_plugins(
            context,
            definition.plugins,
            extension_point=EXTENSION_ESCALATE,
            source={
                "result": execution.result or {},
                "failed_rules": list(failed_rules),
            },
        )
    except PluginFailure as failure:
        for b in bindings:
            record_plugin_execution(
                execution,
                plugin_id=b.id,
                extension_point=EXTENSION_ESCALATE,
                status="failed",
                error=str(failure.cause),
                error_kind="plugin_error",
            )
        raise
    for b in bindings:
        record_plugin_execution(
            execution,
            plugin_id=b.id,
            extension_point=EXTENSION_ESCALATE,
            status="completed",
        )
    if not decisions:
        return default_escalation_decision()
    return decisions[0]


def run_acceptance(
    resources: RuntimeResources,
    order_id: Any,
    binding: BoxBinding,
    execution: ExecutionContext,
) -> dict[str, Any]:
    contract = binding.definition.contract
    queen_decisions: list[dict[str, Any]] = []
    plugin_failure: Optional[PluginFailure] = None

    def _queen_decision(tr: Any, failed: list[dict[str, Any]]) -> str:
        nonlocal plugin_failure
        try:
            decision = _decide_escalation(binding, tr, failed)
        except PluginFailure as failure:
            plugin_failure = failure
            return DECISION_HUMAN_REVIEW
        queen_decisions.append(decision)
        return str(decision.get("decision") or "")

    evaluation = evaluate_acceptance(
        execution,
        contract.result,
        queen_decision_fn=_queen_decision,
    )

    at = utcnow()
    if plugin_failure is not None:
        abort_on_plugin_failure(execution, plugin_failure)
        input_payload = {
            "conclusion": "plugin_failure",
            "failed_rules": list(evaluation.failed_rules),
            "escalated_to_human": False,
        }
        ext_payload = {
            "error": str(plugin_failure),
            "failed_rules": list(evaluation.failed_rules),
        }
        return _conclude(
            resources,
            order_id,
            input_payload=input_payload,
            ext_payload=ext_payload,
            process_status="failed",
            error_code="plugin_error",
            error_msg=str(plugin_failure),
            order_to="failed",
            item_to="failed",
        )

    if queen_decisions:
        execution.policy_decision = queen_decisions[0]
    apply_acceptance(execution, evaluation)

    failed_map = {f.get("metric"): f for f in evaluation.failed_rules}
    not_applicable = set(evaluation.not_applicable_rules)
    detail = [
        {
            "metric": rule.metric,
            "op": rule.op,
            "expected": rule.value,
            "actual": (execution.result or {}).get(rule.metric),
            "outcome": (
                "not_applicable"
                if rule.metric in not_applicable
                else ("failed" if rule.metric in failed_map else "passed")
            ),
            "passed": (
                rule.metric not in failed_map and rule.metric not in not_applicable
            ),
            "not_applicable": rule.metric in not_applicable,
        }
        for rule in contract.result.acceptance
    ]
    observed = {
        rule.metric: (execution.result or {})[rule.metric]
        for rule in contract.result.acceptance
        if (execution.result or {}).get(rule.metric) is not None
    }
    rejection_class = (
        evaluation.rejection_class.value if evaluation.rejection_class else None
    )
    ext_payload = {
        "passed_rules": list(evaluation.passed_rules),
        "failed_rules": list(evaluation.failed_rules),
        "not_applicable_rules": list(evaluation.not_applicable_rules),
        "exception_action": evaluation.exception_action,
        "queen_decision": evaluation.queen_decision,
        "policy_decision": execution.policy_decision,
        "rejection_class": rejection_class,
        "observed": observed,
        "acceptance_detail": detail,
    }

    if evaluation.status == AcceptanceStatus.ACCEPTED:
        input_payload = {
            "conclusion": "accepted",
            "failed_rules": [],
            "escalated_to_human": False,
        }
        return _conclude(
            resources,
            order_id,
            input_payload=input_payload,
            ext_payload=ext_payload,
            process_status="succeeded",
            order_to="completed",
            item_to="completed",
        )

    waiting_human = execution.status == ExecutionStatus.WAITING_EXTERNAL or (
        evaluation.status == AcceptanceStatus.REJECTED
        and evaluation.exception_action == "escalate"
        and evaluation.queen_decision == DECISION_HUMAN_REVIEW
    )
    if waiting_human:
        input_payload = {
            "conclusion": "waiting_human_review",
            "failed_rules": list(evaluation.failed_rules),
            "escalated_to_human": True,
        }
        return _conclude(
            resources,
            order_id,
            input_payload=input_payload,
            ext_payload=ext_payload,
            process_status="waiting",
            order_to="waiting_external",
            item_to="waiting_external",
            order_ext_patch={
                "pending_external": execution.pending_external,
            },
        )

    # 验收拒绝（含 no_deliver / 非人工决策的 escalate / rollback 未实现）
    failed_metrics = [f.get("metric") for f in evaluation.failed_rules]
    input_payload = {
        "conclusion": "rejected",
        "failed_rules": list(evaluation.failed_rules),
        "escalated_to_human": False,
    }
    return _conclude(
        resources,
        order_id,
        input_payload=input_payload,
        ext_payload=ext_payload,
        process_status="rejected",
        error_code=rejection_class or "acceptance_rejected",
        error_msg=f"验收未通过：{', '.join(str(m) for m in failed_metrics)}",
        order_to="rejected",
        item_to="failed",
    )


def _conclude(
    resources: RuntimeResources,
    order_id: Any,
    *,
    input_payload: dict[str, Any],
    ext_payload: dict[str, Any],
    process_status: str,
    error_code: Optional[str] = None,
    error_msg: Optional[str] = None,
    order_to: str,
    item_to: str,
    order_ext_patch: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """同一事务内写 @acceptance 记录并收口履约单 / 子项 / 任务"""
    at = utcnow()
    oid = as_uuid(order_id)
    with resources.database.transaction() as conn:
        current_order = resources.repository.get_order(oid, conn=conn)
        current_item = resources.repository.get_item(
            current_order["task_item_id"], conn=conn
        )
        current_task = resources.repository.get_task(
            current_order["task_id"], conn=conn
        )

        record = resources.repository.start_process_record(
            oid,
            BUILTIN_OP_ACCEPTANCE,
            input=input_payload,
            now=at,
            conn=conn,
        )
        resources.repository.finish_process_record(
            record["process_record_id"],
            status=process_status,
            finished_at=at,
            error_code=error_code,
            error_msg=error_msg,
            ext_patch=ext_payload,
            allowed_from=("running",),
            conn=conn,
        )

        resources.repository.update_order_status(
            oid,
            expected_version=current_order["version"],
            from_statuses=("running",),
            to_status=order_to,
            now=at,
            ext_patch=order_ext_patch,
            conn=conn,
        )
        if item_to != current_item["item_status"]:
            resources.repository.update_item_status(
                current_item["task_item_id"],
                expected_version=current_item["version"],
                from_statuses=(current_item["item_status"],),
                to_status=item_to,
                now=at,
                conn=conn,
            )
        apply_item_outcome(resources, current_task, item_to, now=at, conn=conn)
        if item_to == "completed":
            # 上游验收通过 → 同事务把下游就绪子项开单
            open_ready_orders(resources, current_order["task_id"], now=at, conn=conn)
    return resources.repository.get_state(order_id)
