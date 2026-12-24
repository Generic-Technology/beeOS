"""取得履约单互斥锁，恢复执行现场，执行路线并定案产出。"""

from __future__ import annotations

from typing import Any, Optional

from runtime.acceptance.finalize import finalize_output
from runtime.execution.context import (
    ExecutionContext,
    ExecutionStatus,
    create_execution_context,
)
from runtime.execution.executor import BeelineExecutor
from runtime.execution.observer import ProcessRecordObserver
from runtime.fulfillment.order import locked_version_mismatch, wait_for_version_check
from runtime.fulfillment.outcome import run_acceptance
from runtime.persistence.errors import (
    BoxResolutionError,
    StateConflict,
)
from runtime.persistence.repository import as_uuid, utcnow
from runtime.persistence.statuses import (
    BUILTIN_OP_FINALIZE,
    ORDER_TERMINAL_STATUSES,
    TASK_TERMINAL_STATUSES,
)
from runtime.persistence.waiting import current_action
from runtime.support.resources import BoxBinding, RuntimeResources
from runtime.support.validation import validate_payload
from runtime.task.graph import unmet_predecessors
from runtime.task.handoff import (
    HandoffError,
    assemble_handoff,
)


def execute_order(resources: RuntimeResources, order_id: Any) -> dict[str, Any]:
    """执行一张待执行/执行中的履约单（同一履约单同一时刻只有一个执行者）"""
    normalized = str(as_uuid(order_id))
    with resources.database.order_lock(normalized):
        return execute_locked(resources, normalized)


def execute_locked(resources: RuntimeResources, order_id: str) -> dict[str, Any]:
    oid = as_uuid(order_id)
    state = resources.repository.get_state(oid)
    order = state["order"]
    item = state["item"]
    task = state["task"]

    if task["task_status"] in TASK_TERMINAL_STATUSES:
        return state
    if order["order_status"] in ORDER_TERMINAL_STATUSES:
        return state
    if order["order_status"] == "waiting_external":
        # 等待人工判定 / 版本核对；不自动推进
        return state
    action = current_action(order, state["process_records"], state["result_records"])
    if action is None or action.name != "execute_order":
        raise StateConflict("履约单状态或未处理的待办不允许执行")

    # 依赖闸：pre_item 未全部验收通过的子项不许开跑
    # （正常开单已拦一次；这里防的是手工/旧数据绕过开单路径的履约单）
    if item.get("pre_item"):
        all_items = resources.repository.list_items_by_task(item["task_id"])
        unmet = unmet_predecessors(item, all_items)
        if unmet:
            raise StateConflict(
                "前置子项尚未全部验收通过，不能执行："
                + "、".join(
                    f"{u.get('item_key') or u['task_item_id']}({u['item_status']})"
                    for u in unmet
                )
            )

    # 接管：上次执行者断开时遗留的 running 尝试先置为中断（保留现场）
    if order["order_status"] == "running":
        with resources.database.transaction() as conn:
            resources.repository.interrupt_running_records(oid, conn=conn)

    ext = order.get("order_ext_json") or {}
    box_task = ext.get("box_task") if isinstance(ext, dict) else None
    if not box_task:
        return wait_for_version_check(
            resources, order, item, "履约单缺少 box_task，无法解析锁定版本"
        )
    try:
        binding = resources.resolver(order["beebox_id"], box_task)
    except BoxResolutionError as exc:
        return wait_for_version_check(
            resources, order, item, f"当前无法解析履约目标：{exc}"
        )

    mismatch = locked_version_mismatch(order, binding)
    if mismatch:
        return wait_for_version_check(
            resources,
            order,
            item,
            mismatch,
            resolved={
                "beebox_id": binding.beebox_id,
                "beebox_version": binding.beebox_version,
                "beeline_id": binding.beeline_id,
                "beeline_version": binding.beeline_version,
            },
        )

    # 开始执行：履约单 pending→running、子项→in_progress、任务→履约中
    now = utcnow()
    with resources.database.transaction() as conn:
        if order["order_status"] == "pending":
            order = resources.repository.update_order_status(
                order["order_id"],
                expected_version=order["version"],
                from_statuses=("pending",),
                to_status="running",
                now=now,
                started_at=now,
                conn=conn,
            )
        if item["item_status"] in ("pending", "failed"):
            item = resources.repository.update_item_status(
                item["task_item_id"],
                expected_version=item["version"],
                from_statuses=("pending", "failed"),
                to_status="in_progress",
                now=now,
                conn=conn,
            )
        elif item["item_status"] != "in_progress":
            raise StateConflict(f"任务子项状态不允许执行：{item['item_status']!r}")
        if task["task_status"] in ("decomposed", "fulfillment_failed"):
            task = resources.repository.update_task_status(
                task["task_id"],
                expected_version=task["version"],
                from_statuses=("decomposed", "fulfillment_failed"),
                to_status="fulfillment_in_progress",
                now=now,
                conn=conn,
            )
        elif task["task_status"] != "fulfillment_in_progress":
            raise StateConflict(f"任务状态不允许执行：{task['task_status']!r}")

    contract = binding.definition.contract
    execution = create_execution_context(
        order_id=str(oid),
        originator=str(task["biz_source"]),
        intent=box_task,
        contract_ref=contract.result.result_schema,
        release_id=f"{binding.beebox_id}@v{binding.beebox_version}",
        beeline_id=binding.beeline_id,
        beeline_version=binding.beeline_version,
        runtime_id="runtime_pg",
        instance_id="instance_pg",
    )

    # 定案记录和产出在同一事务写入，验收在下一事务。接管时直接使用已定案的产出。
    if state["order"]["order_status"] == "running":
        result = _finalized_result(resources, state, binding)
        if result is not None:
            execution.transition_to(ExecutionStatus.RUNNING, reason="resume")
            execution.result = result
            execution.transition_to(ExecutionStatus.COMPLETED, reason="output_restored")
            return run_acceptance(resources, oid, binding, execution)

    # 子项输入（CAS 引用则还原；缺失/损坏显式报错，不当成空内容）
    if item.get("input") is None:
        return _fail_order(
            resources,
            oid,
            error_code="input_missing",
            error_msg="子项 input 为空，无法执行",
        )
    payload = resources.unpack(item["input"])
    if not isinstance(payload, dict):
        return _fail_order(
            resources,
            oid,
            error_code="input_invalid",
            error_msg=f"子项 input 不是对象：{type(payload).__name__}",
        )

    # 盒间接力：按目标盒子自己声明的 schema 把上游子项产出接到 ref 字段
    item_ext = item.get("item_ext_json") or {}
    handoff = item_ext.get("handoff") if isinstance(item_ext, dict) else None
    if handoff:
        task_def = contract.get_task(box_task)
        schema = (
            contract.get_schema(task_def.task_schema) if task_def is not None else None
        )
        if schema is None:
            return _fail_order(
                resources,
                oid,
                error_code="handoff_failed",
                error_msg=f"找不到投料 schema（box_task={box_task!r}）",
            )
        try:
            payload = _assemble_item_handoff(
                resources, item, payload, handoff, schema, binding
            )
        except HandoffError as exc:
            return _fail_order(
                resources, oid, error_code="handoff_failed", error_msg=str(exc)
            )
        errors = validate_payload(payload, schema, schemas=contract.schemas)
        if errors:
            return _fail_order(
                resources,
                oid,
                error_code="input_invalid",
                error_msg="接力后的投料不合结构契约：" + "；".join(errors),
            )

    # 恢复：复用已成功的 op 输出（过程记录里 op_status=succeeded）
    resume_outputs = _collect_resume_outputs(
        resources, resources.repository.list_process_records(oid)
    )

    observer = ProcessRecordObserver(
        resources.repository, oid, resources.artifact_store
    )
    executor = BeelineExecutor(
        binding.runner,
        plugin_context=binding.plugin_context,
        schemas=contract.schemas,
        attempt_observer=observer,
    )
    try:
        execution = executor.execute(
            execution, binding.beeline, payload, resume_outputs=resume_outputs
        )
    except Exception as exc:  # 兜底：任何异常都必须落成失败，不许记录蒸发
        return _fail_order(
            resources,
            oid,
            error_code="executor_error",
            error_msg=f"执行器异常：{type(exc).__name__}：{exc}",
        )

    if execution.status != ExecutionStatus.COMPLETED:
        error_code, error_msg = _execution_failure(execution)
        return _fail_order(resources, oid, error_code=error_code, error_msg=error_msg)

    # ---- 产出定案 @finalize_output ----
    gate_problems = finalize_output(
        execution,
        binding.definition,
        plugin_context=binding.plugin_context,
    )
    if gate_problems or execution.status != ExecutionStatus.COMPLETED:
        message = (
            "；".join(gate_problems)
            if gate_problems
            else _execution_failure(execution)[1]
        )
        at = utcnow()
        with resources.database.transaction() as conn:
            record = resources.repository.start_process_record(
                oid,
                BUILTIN_OP_FINALIZE,
                input={"result_schema": contract.result.result_schema},
                now=at,
                conn=conn,
            )
            resources.repository.finish_process_record(
                record["process_record_id"],
                status="failed",
                finished_at=at,
                error_code="finalize_failed",
                error_msg=message,
                allowed_from=("running",),
                conn=conn,
            )
        return _fail_order(
            resources, oid, error_code="finalize_failed", error_msg=message
        )

    packed_result = resources.pack(execution.result)
    at = utcnow()
    with resources.database.transaction() as conn:
        record = resources.repository.start_process_record(
            oid,
            BUILTIN_OP_FINALIZE,
            input={"result_schema": contract.result.result_schema},
            now=at,
            conn=conn,
        )
        resources.repository.finish_process_record(
            record["process_record_id"],
            status="succeeded",
            finished_at=at,
            ext_patch={"output": packed_result},
            allowed_from=("running",),
            conn=conn,
        )
        resources.repository.append_result_record(
            oid,
            record["process_record_id"],
            result_type="artifact",
            result_key=contract.result.type,
            result_content=packed_result,
            ext_json={
                "schema": contract.result.result_schema,
                "view": contract.result.view,
            },
            created_at=at,
            conn=conn,
        )

    # ---- 验收 @acceptance ----
    return run_acceptance(resources, oid, binding, execution)


def _finalized_result(
    resources: RuntimeResources, state: dict[str, Any], binding: BoxBinding
) -> dict[str, Any] | None:
    finalized = next(
        (
            step
            for step in reversed(state["process_records"])
            if step["op_id"] == BUILTIN_OP_FINALIZE and step["op_status"] == "succeeded"
        ),
        None,
    )
    if finalized is None:
        return None
    contract = binding.definition.contract.result
    for row in state["result_records"]:
        if (
            row["process_record_id"] == finalized["process_record_id"]
            and row["result_type"] == "artifact"
            and row["result_key"] == contract.type
            and (row["result_ext_json"] or {}).get("schema") == contract.result_schema
        ):
            artifact = resources.unpack(row["result_content"])
            if isinstance(artifact, dict):
                return artifact
    raise StateConflict("已定案的履约单缺少匹配的结果记录，无法恢复验收")


def _assemble_item_handoff(
    resources: RuntimeResources,
    item: dict[str, Any],
    payload: dict[str, Any],
    handoff: dict[str, str],
    schema: Any,
    binding: BoxBinding,
) -> dict[str, Any]:
    """按 pre_item 上游子项的已验收产出组装交接字段"""
    items = resources.repository.list_items_by_task(item["task_id"])
    by_key = {row["item_key"]: row for row in items}

    def get_record(source_key: str) -> Optional[dict[str, Any]]:
        source = by_key.get(source_key)
        if source is None:
            return None
        status = str(source["item_status"] or "")
        if status != "completed":
            return {"status": status, "artifact": None}
        for order in reversed(
            resources.repository.list_orders_by_item(source["task_item_id"])
        ):
            if order["order_status"] != "completed":
                continue
            results = [
                r
                for r in resources.repository.list_result_records(order["order_id"])
                if r["result_type"] == "artifact"
            ]
            if not results:
                continue
            return {
                "status": "completed",
                "artifact": resources.unpack(results[-1]["result_content"]),
            }
        return {"status": status, "artifact": None}

    return assemble_handoff(
        payload,
        handoff,
        task_schema=schema,
        schemas=binding.definition.schemas,
        get_output=get_record,
    )


def _collect_resume_outputs(
    resources: RuntimeResources, process_records: list[dict[str, Any]]
) -> dict[str, Any]:
    outputs: dict[str, Any] = {}
    for record in process_records:
        op_id = record["op_id"]
        if op_id.startswith("@"):
            continue
        if record["op_status"] != "succeeded":
            continue
        ext = record.get("process_ext_json") or {}
        if isinstance(ext, dict) and "output" in ext:
            outputs[op_id] = resources.unpack(ext["output"])
    return outputs


def _execution_failure(execution: ExecutionContext) -> tuple[str, str]:
    failed = [
        rec
        for rec in execution.operations.values()
        if rec.status == "failed" and rec.error
    ]
    if failed:
        rec = failed[-1]
        return (rec.error_kind or "execution_failed", rec.error)
    for entry in reversed(execution.event_log.entries):
        if entry.event == "status_change":
            reason = (entry.detail or {}).get("reason")
            if reason:
                return ("execution_failed", str(reason))
    return ("execution_failed", "履约执行失败")


def _fail_order(
    resources: RuntimeResources,
    order_id: Any,
    *,
    error_code: str,
    error_msg: str,
) -> dict[str, Any]:
    """执行/定案/收口失败：同一事务把履约单、子项、任务落到失败态"""
    at = utcnow()
    oid = as_uuid(order_id)
    with resources.database.transaction() as conn:
        order = resources.repository.get_order(oid, conn=conn)
        if order["order_status"] in ORDER_TERMINAL_STATUSES:
            return resources.repository.get_state(oid, conn=conn)
        item = resources.repository.get_item(order["task_item_id"], conn=conn)
        task = resources.repository.get_task(order["task_id"], conn=conn)

        resources.repository.update_order_status(
            oid,
            expected_version=order["version"],
            from_statuses=("pending", "running"),
            to_status="failed",
            now=at,
            ext_patch={"failure": {"code": error_code, "message": error_msg}},
            conn=conn,
        )
        if item["item_status"] in ("pending", "in_progress"):
            resources.repository.update_item_status(
                item["task_item_id"],
                expected_version=item["version"],
                from_statuses=("pending", "in_progress"),
                to_status="failed",
                now=at,
                conn=conn,
            )
        if task["task_status"] in ("decomposed", "fulfillment_in_progress"):
            resources.repository.update_task_status(
                task["task_id"],
                expected_version=task["version"],
                from_statuses=("decomposed", "fulfillment_in_progress"),
                to_status="fulfillment_failed",
                now=at,
                conn=conn,
            )
    return resources.repository.get_state(oid)
