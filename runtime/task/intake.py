"""按业务申请号幂等受理任务和全部子项。"""

from __future__ import annotations

import uuid as uuid_module
from typing import Any, Optional

from runtime.fulfillment.order import new_order
from runtime.persistence.errors import (
    BoxResolutionError,
    IntakeError,
)
from runtime.persistence.statuses import BIZ_SOURCES
from runtime.support.resources import BoxBinding, RuntimeResources
from runtime.support.validation import validate_payload
from runtime.task.graph import check_item_graph
from runtime.task.handoff import (
    HandoffError,
    validate_handoff_declarations,
)


def _require_text(field: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntakeError(f"{field} 必须是非空字符串")
    return value.strip()


def _validate_task_fields(
    *,
    biz_source: Any,
    biz_type: Any,
    biz_id: Any,
    task_type: Any,
    task_name: Any,
    task_content: Any,
) -> dict[str, str]:
    biz_source = _require_text("biz_source", biz_source)
    if biz_source not in BIZ_SOURCES:
        raise IntakeError(
            f"biz_source 只能是 {' / '.join(BIZ_SOURCES)}，收到 {biz_source!r}"
        )
    return {
        "biz_source": biz_source,
        "biz_type": _require_text("biz_type", biz_type),
        "biz_id": _require_text("biz_id", biz_id),
        "task_type": _require_text("task_type", task_type),
        "task_name": _require_text("task_name", task_name),
        "task_content": _require_text("task_content", task_content),
    }


def _resolve_binding(
    resources: RuntimeResources,
    box_id: str,
    box_task: str,
    *,
    beebox_version: Optional[int] = None,
    beeline_version: Optional[int] = None,
) -> BoxBinding:
    try:
        binding = resources.resolver(box_id, box_task)
    except BoxResolutionError as exc:
        raise IntakeError(str(exc)) from exc
    if beebox_version is not None and int(beebox_version) != binding.beebox_version:
        raise IntakeError(
            f"beebox_version 不一致：调用方要求 v{beebox_version}，"
            f"当前解析到 {binding.beebox_id}@v{binding.beebox_version}"
        )
    if beeline_version is not None and int(beeline_version) != binding.beeline_version:
        raise IntakeError(
            f"beeline_version 不一致：调用方要求 v{beeline_version}，"
            f"当前解析到 {binding.beeline_id}@v{binding.beeline_version}"
        )
    return binding


def intake_task(
    resources: RuntimeResources,
    *,
    biz_source: str,
    biz_type: str,
    biz_id: str,
    task_type: str,
    task_name: str,
    task_content: str,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    """拆解受理：校验每个子项的入口契约与投料 → 一次事务写入
    任务 + 全部子项 + 已就绪子项的履约单

    每个 item 必须给出 `item_key` / `box_id` / `box_task` / `payload`，
    可选 `pre_item`（前置子项的 item_key 列表）、`handoff`
    （`{目标投料字段: 上游 item_key}`，来源必须在 pre_item 里）、
    `item_type` / `item_name` / `item_desc` / `expected_result` /
    `beebox_version` / `beeline_version`。

    - `(biz_source, biz_type, biz_id)` 全局唯一（含逻辑删除）：
      重投返回已有任务的当前状态，不新建不重跑；
    - `pre_item` 全部验收通过前不开单（没有前置的子项随受理开出待执行单）；
    - 投料先过结构契约闸（交接字段由后续接力补齐，此处不算缺）；
    - 成环、悬空前置、交接来源不是前置子项 → 整份拆解拒绝。
    """
    fields = _validate_task_fields(
        biz_source=biz_source,
        biz_type=biz_type,
        biz_id=biz_id,
        task_type=task_type,
        task_name=task_name,
        task_content=task_content,
    )
    if not isinstance(items, list) or not items:
        raise IntakeError("items 必须是非空列表（至少一个子项）")

    normalized: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            raise IntakeError("items 里每一项必须是对象")
        item_key = _require_text("item_key", raw.get("item_key"))
        box_id = _require_text("box_id", raw.get("box_id"))
        box_task = _require_text("box_task", raw.get("box_task"))
        pre = raw.get("pre_item") or []
        if not isinstance(pre, (list, tuple)):
            raise IntakeError(f"子项 {item_key!r} 的 pre_item 必须是列表")
        pre = [_require_text("pre_item", key) for key in pre]
        handoff = raw.get("handoff") or {}
        normalized.append(
            {
                "item_key": item_key,
                "box_id": box_id,
                "box_task": box_task,
                "payload": raw.get("payload"),
                "pre_item": list(pre),
                "handoff": dict(handoff) if isinstance(handoff, dict) else handoff,
                "item_type": raw.get("item_type"),
                "item_name": raw.get("item_name"),
                "item_desc": raw.get("item_desc"),
                "expected_result": raw.get("expected_result"),
                "beebox_version": raw.get("beebox_version"),
                "beeline_version": raw.get("beeline_version"),
            }
        )
    check_item_graph(normalized)

    task_id = uuid_module.uuid4()
    item_ids = {item["item_key"]: uuid_module.uuid4() for item in normalized}
    item_rows: list[dict[str, Any]] = []
    order_rows: list[dict[str, Any]] = []
    for item in normalized:
        item_key = item["item_key"]
        binding = _resolve_binding(
            resources,
            item["box_id"],
            item["box_task"],
            beebox_version=item.get("beebox_version"),
            beeline_version=item.get("beeline_version"),
        )
        contract = binding.definition.contract
        task_def = contract.get_task(item["box_task"])
        if task_def is None:
            raise IntakeError(
                f"box {item['box_id']!r} 不接受 box_task={item['box_task']!r}"
            )
        schema = contract.get_schema(task_def.task_schema)
        if schema is None:
            raise IntakeError(
                f"box {item['box_id']!r} 的 box_task={item['box_task']!r} "
                f"引用了不存在的投料 schema {task_def.task_schema!r}"
            )
        payload = item["payload"]
        if not isinstance(payload, dict):
            raise IntakeError(
                f"子项 {item_key!r} 的 payload 必须是对象，收到 {type(payload).__name__}"
            )
        handoff = item.get("handoff") or {}
        if handoff:
            try:
                validate_handoff_declarations(handoff, schema)
            except HandoffError as exc:
                raise IntakeError(f"子项 {item_key!r}：{exc}") from exc
        errors = validate_payload(
            payload,
            schema,
            schemas=contract.schemas,
            deferred_fields=list(handoff.keys()),
        )
        if errors:
            raise IntakeError(
                f"子项 {item_key!r} 的投料不合结构契约 {schema.id!r}："
                + "；".join(errors)
            )

        item_ext = {"box_task": item["box_task"]}
        if handoff:
            item_ext["handoff"] = dict(handoff)
        item_rows.append(
            {
                "task_item_id": item_ids[item_key],
                "item_key": item_key,
                "item_type": item["item_type"] or item["box_task"],
                "item_name": item["item_name"] or fields["task_name"],
                "item_desc": item["item_desc"],
                "pre_item": [item_ids[key] for key in item["pre_item"]],
                "beebox_id": binding.beebox_id,
                "input": resources.pack(payload),
                "expected_result": (
                    resources.pack(item["expected_result"])
                    if item["expected_result"] is not None
                    else None
                ),
                "item_ext_json": item_ext,
            }
        )
        if not item["pre_item"]:
            order_rows.append(
                new_order(task_id, item_ids[item_key], binding, item["box_task"])
            )

    task = {
        "task_id": task_id,
        "task_type": fields["task_type"],
        "biz_source": fields["biz_source"],
        "biz_type": fields["biz_type"],
        "biz_id": fields["biz_id"],
        "task_name": fields["task_name"],
        "task_content": fields["task_content"],
        "task_ext_json": None,
    }
    return resources.repository.accept_task(
        task=task, items=item_rows, orders=order_rows
    )


def intake_direct(
    resources: RuntimeResources,
    *,
    biz_source: str,
    biz_type: str,
    biz_id: str,
    task_type: str,
    task_name: str,
    task_content: str,
    box_id: str,
    box_task: str,
    payload: Any,
    item_key: str = "default",
    item_type: Optional[str] = None,
    item_name: Optional[str] = None,
    item_desc: Optional[str] = None,
    expected_result: Any = None,
    beebox_version: Optional[int] = None,
    beeline_version: Optional[int] = None,
) -> dict[str, Any]:
    """单盒直投：只有一个子项、没有前置的拆解受理

    返回 `{created, task, item, order}`；重投返回已有任务的第一个子项
    与该子项最新一张履约单。
    """
    result = intake_task(
        resources,
        biz_source=biz_source,
        biz_type=biz_type,
        biz_id=biz_id,
        task_type=task_type,
        task_name=task_name,
        task_content=task_content,
        items=[
            {
                "item_key": _require_text("item_key", item_key),
                "box_id": box_id,
                "box_task": box_task,
                "payload": payload,
                "item_type": item_type,
                "item_name": item_name,
                "item_desc": item_desc,
                "expected_result": expected_result,
                "beebox_version": beebox_version,
                "beeline_version": beeline_version,
            }
        ],
    )
    if result["created"]:
        return {
            "created": True,
            "task": result["task"],
            "item": result["items"][0],
            "order": result["orders"][0],
        }
    bundle = resources.repository.get_intake_bundle(result["task"]["task_id"])
    return {"created": False, **bundle}
