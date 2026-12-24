"""对外提供任务与履约操作。看板、命令行和接入层共用同一套推进规则。"""

from __future__ import annotations

import uuid as uuid_module
from datetime import datetime
from typing import Any, Optional

from runtime.fulfillment import decision as decisions
from runtime.fulfillment import lifecycle, order, recovery, scheduler
from runtime.persistence.cas import ContentAddressedStore
from runtime.persistence.database import Database
from runtime.persistence.repository import RuntimeRepository
from runtime.support.resources import BoxBinding, BoxResolver, RuntimeResources
from runtime.task import intake
from runtime.task import lifecycle as tasks

__all__ = ["RuntimeService", "BoxBinding", "BoxResolver", "to_jsonable"]


def to_jsonable(value: Any) -> Any:
    """把行记录（UUID / datetime / 嵌套）转成可 JSON 序列化的值"""
    if isinstance(value, uuid_module.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    return value


class RuntimeService:
    """受理任务，协调履约，读取持久化的任务与履约单。"""

    def __init__(
        self,
        database: Database,
        resolver: BoxResolver,
        artifact_store: Optional[ContentAddressedStore] = None,
    ) -> None:
        self._resources = RuntimeResources(database, resolver, artifact_store)

    @property
    def database(self) -> Database:
        return self._resources.database

    @property
    def repository(self) -> RuntimeRepository:
        return self._resources.repository

    @property
    def artifact_store(self) -> Optional[ContentAddressedStore]:
        return self._resources.artifact_store

    @property
    def resolver(self) -> BoxResolver:
        return self._resources.resolver

    def get_state(self, order_id: Any) -> dict[str, Any]:
        return self._resources.get_state(order_id)

    def get_task_detail(self, task_id: Any) -> dict[str, Any]:
        return self._resources.get_task_detail(task_id)

    def check_intake(self, **fields: Any) -> dict[str, Any]:
        """只预检单盒投料或任务图，无数据库、对象存储和业务写入。"""
        return intake.check_intake(self._resources, **fields)

    def intake_direct(
        self,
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
        organization_id: str | None = None,
        creator_type: str | None = None,
        creator_id: str | None = None,
        request_scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return intake.intake_direct(
            self._resources,
            biz_source=biz_source,
            biz_type=biz_type,
            biz_id=biz_id,
            task_type=task_type,
            task_name=task_name,
            task_content=task_content,
            organization_id=organization_id,
            creator_type=creator_type,
            creator_id=creator_id,
            request_scope=request_scope,
            idempotency_key=idempotency_key,
            box_id=box_id,
            box_task=box_task,
            payload=payload,
            item_key=item_key,
            item_type=item_type,
            item_name=item_name,
            item_desc=item_desc,
            expected_result=expected_result,
            beebox_version=beebox_version,
            beeline_version=beeline_version,
        )

    def intake_task(
        self,
        *,
        biz_source: str,
        biz_type: str,
        biz_id: str,
        task_type: str,
        task_name: str,
        task_content: str,
        items: list[dict[str, Any]],
        organization_id: str | None = None,
        creator_type: str | None = None,
        creator_id: str | None = None,
        request_scope: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return intake.intake_task(
            self._resources,
            biz_source=biz_source,
            biz_type=biz_type,
            biz_id=biz_id,
            task_type=task_type,
            task_name=task_name,
            task_content=task_content,
            organization_id=organization_id,
            creator_type=creator_type,
            creator_id=creator_id,
            request_scope=request_scope,
            idempotency_key=idempotency_key,
            items=items,
        )

    def advance_task(self, task_id: Any) -> dict[str, Any]:
        return scheduler.advance_task(self._resources, task_id=task_id)

    def execute_order(self, order_id: Any) -> dict[str, Any]:
        return lifecycle.execute_order(self._resources, order_id=order_id)

    def decide_order(
        self,
        order_id: Any,
        decision: str,
        *,
        note: str = "",
        decided_by: str = "human",
        result_record_id: Optional[Any] = None,
    ) -> dict[str, Any]:
        return decisions.decide_order(
            self._resources,
            order_id=order_id,
            decision=decision,
            note=note,
            decided_by=decided_by,
            result_record_id=result_record_id,
        )

    def confirm_order_version(
        self,
        order_id: Any,
        *,
        confirmed_by: str = "human",
        note: str = "",
    ) -> dict[str, Any]:
        return order.confirm_order_version(
            self._resources, order_id=order_id, confirmed_by=confirmed_by, note=note
        )

    def recover_running_orders(self, limit: int = 20) -> list[dict[str, Any]]:
        return recovery.recover_running_orders(self._resources, limit=limit)

    def open_refill_order(
        self,
        task_item_id: Any,
        *,
        box_task: Optional[str] = None,
        beebox_version: Optional[int] = None,
        beeline_version: Optional[int] = None,
    ) -> dict[str, Any]:
        return order.open_refill_order(
            self._resources,
            task_item_id=task_item_id,
            box_task=box_task,
            beebox_version=beebox_version,
            beeline_version=beeline_version,
        )

    def cancel_task(
        self,
        task_id: Any,
        *,
        reason: str = "",
        cancelled_by: str = "human",
    ) -> dict[str, Any]:
        return tasks.cancel_task(
            self._resources, task_id=task_id, reason=reason, cancelled_by=cancelled_by
        )

    def submit_direct(
        self,
        *,
        execute: bool = True,
        organization_id: str | None = None,
        creator_type: str | None = None,
        creator_id: str | None = None,
        request_scope: str | None = None,
        idempotency_key: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """单盒直投，重投时只读原履约单。"""
        intake = self.intake_direct(
            organization_id=organization_id,
            creator_type=creator_type,
            creator_id=creator_id,
            request_scope=request_scope,
            idempotency_key=idempotency_key,
            **fields,
        )
        created = bool(intake.get("created"))
        order = intake.get("order")
        if created and execute and order is not None:
            state = self.execute_order(order["order_id"])
        elif order is not None:
            state = self.get_state(order["order_id"])
        else:
            state = {
                "task": intake.get("task"),
                "item": intake.get("item"),
                "order": None,
                "process_records": [],
                "result_records": [],
            }
        return {"created": created, **state}

    def submit_task(
        self,
        *,
        execute: bool = True,
        organization_id: str | None = None,
        creator_type: str | None = None,
        creator_id: str | None = None,
        request_scope: str | None = None,
        idempotency_key: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """受理任务，仅对新任务沿依赖图执行已就绪的履约单。"""
        intake = self.intake_task(
            organization_id=organization_id,
            creator_type=creator_type,
            creator_id=creator_id,
            request_scope=request_scope,
            idempotency_key=idempotency_key,
            **fields,
        )
        created = bool(intake.get("created"))
        task_id = intake["task"]["task_id"]
        if created and execute:
            for _ in range(1000):
                detail = self.advance_task(task_id)
                pending = [
                    o for o in detail["orders"] if o["order_status"] == "pending"
                ]
                if not pending:
                    break
                for order in pending:
                    self.execute_order(order["order_id"])
        detail = self.get_task_detail(task_id)
        return {"created": created, **detail}
