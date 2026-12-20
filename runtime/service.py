"""runtime.service - runtime 持久化编排（第一阶段）

按 [docs/runtime-persistence-model.md](../docs/runtime-persistence-model.md) 实现：

- 拆解受理（`intake_task`）：一次事务写入任务 + 全部子项 + 已就绪子项的
  履约单；`pre_item` 串起依赖、`handoff` 声明按上游产出填 `ref:` 字段；
  同一业务申请号重投返回已有单据；单盒直投（`intake_direct`）是只有一个
  子项的特例；
- 就绪调度（`advance_task`）：`pre_item` 全部验收通过的子项才开单；
  上游完成时在同一事务里把下游就绪子项开单；
- 履约单执行（`execute_order`）：取得履约单执行互斥锁 → 版本核对 →
  过程记录（一行一次 op 尝试）→ 产出定案 `@finalize_output` →
  结果记录 → 验收 `@acceptance` → 履约单/子项/任务状态收口；
- 人工判定接回（`decide_order`）：写入 `@decision` 记录，同一事务内收口
  `@acceptance`、履约单、子项与任务；
- 故障接管（`recover_running_orders`）：扫描 `running` 履约单，取得锁后
  把遗留 `running` 过程记录置为中断，再从已成功输出继续；
- 任务取消（`cancel_task`）与失败子项重新履约开单（`open_refill_order`）。

本模块只写 PostgreSQL，不读写 JSONL；旧 JSONL 历史由
`runtime.persistence.legacy.LegacyJsonlView` 只读展示。
"""

from __future__ import annotations

import uuid as uuid_module
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from core.beeline_models import Beeline
from core.models import BeeBoxDefinition
from core.plugins import PluginContext
from runtime.acceptance import apply_acceptance_to_run, evaluate_acceptance
from runtime.contract import validate_payload
from runtime.executor import BeelineExecutor
from runtime.finalize import finalize_output
from runtime.handoff import (
    HandoffError,
    assemble_handoff,
    validate_handoff_declarations,
)
from runtime.models import (
    DECISION_HUMAN_REVIEW,
    AcceptanceStatus,
    TaskRun,
    TaskRunStatus,
    create_task_run,
)
from runtime.persistence.cas import (
    ContentAddressedStore,
    pack_json_value,
    unpack_json_value,
)
from runtime.persistence.database import Database, OrderLock
from runtime.persistence.errors import (
    BoxResolutionError,
    IntakeError,
    ItemNotFound,
    OrderLockBusy,
    StateConflict,
    TaskNotFound,
)
from runtime.persistence.repository import RuntimeRepository, as_uuid, utcnow
from runtime.persistence.statuses import (
    BIZ_SOURCES,
    BUILTIN_OP_ACCEPTANCE,
    BUILTIN_OP_DECISION,
    BUILTIN_OP_FINALIZE,
    ORDER_ACTIVE_STATUSES,
    ORDER_TERMINAL_STATUSES,
    TASK_STATUSES,
    TASK_TERMINAL_STATUSES,
)
from runtime.plugins import (
    EXTENSION_ESCALATE,
    PluginFailure,
    abort_on_plugin_failure,
    call_plugins,
    record_plugin_execution,
)
from runtime.queen import default_escalation_decision
from runtime.runner import HandlerRunner

HUMAN_DECISIONS = ("approve", "reject")

_TASK_NON_TERMINAL = tuple(s for s in TASK_STATUSES if s not in TASK_TERMINAL_STATUSES)


@dataclass(frozen=True)
class BoxBinding:
    """按 (box_id, box_task) 解析出的履约目标与锁定版本"""

    box_id: str
    beebox_id: str
    beebox_version: int
    beeline_id: str
    beeline_version: int
    definition: BeeBoxDefinition
    beeline: Beeline
    runner: HandlerRunner
    plugin_context: Optional[PluginContext] = None


BoxResolver = Callable[[str, str], BoxBinding]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _require_text(field: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IntakeError(f"{field} 必须是非空字符串")
    return value.strip()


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


def _decide_escalation(
    binding: BoxBinding,
    task_run: TaskRun,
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
                "result": task_run.result or {},
                "failed_rules": list(failed_rules),
            },
        )
    except PluginFailure as failure:
        for b in bindings:
            record_plugin_execution(
                task_run,
                plugin_id=b.id,
                extension_point=EXTENSION_ESCALATE,
                status="failed",
                error=str(failure.cause),
                error_kind="plugin_error",
            )
        raise
    for b in bindings:
        record_plugin_execution(
            task_run,
            plugin_id=b.id,
            extension_point=EXTENSION_ESCALATE,
            status="completed",
        )
    if not decisions:
        return default_escalation_decision()
    return decisions[0]


class _ProcessRecordObserver:
    """执行器尝试观察者：把每次 op 尝试落成一行过程记录"""

    def __init__(
        self,
        repository: RuntimeRepository,
        order_id: Any,
        artifact_store: Optional[ContentAddressedStore],
    ) -> None:
        self.repository = repository
        self.order_id = order_id
        self.artifact_store = artifact_store
        self.current: dict[str, Any] = {}

    def on_attempt_started(
        self, op_id: str, input_data: dict[str, Any], started_at: datetime
    ) -> None:
        packed = pack_json_value(input_data, self.artifact_store)
        row = self.repository.start_process_record(
            self.order_id,
            op_id,
            input=packed,
            started_at=started_at,
        )
        self.current[op_id] = row["process_record_id"]

    def on_attempt_finished(
        self,
        op_id: str,
        outcome: str,
        *,
        output: Any = None,
        error_code: Optional[str] = None,
        error_msg: Optional[str] = None,
        finished_at: Optional[datetime] = None,
    ) -> None:
        record_id = self.current.pop(op_id, None)
        if record_id is None:
            raise StateConflict(
                f"过程记录观察者收到 op {op_id!r} 的收口，但没有对应的开始记录"
            )
        status = "succeeded" if outcome == "succeeded" else "failed"
        ext_patch = None
        if output is not None:
            ext_patch = {"output": pack_json_value(output, self.artifact_store)}
        self.repository.finish_process_record(
            record_id,
            status=status,
            error_code=error_code,
            error_msg=error_msg,
            ext_patch=ext_patch,
            allowed_from=("running",),
            finished_at=finished_at,
        )


class RuntimeService:
    """runtime 持久化服务：受理、执行、验收、人工判定、接管与取消"""

    def __init__(
        self,
        database: Database,
        resolver: BoxResolver,
        artifact_store: Optional[ContentAddressedStore] = None,
    ) -> None:
        self.database = database
        self.repository = RuntimeRepository(database)
        self.resolver = resolver
        self.artifact_store = artifact_store

    # ------------------------------------------------------------------
    # 打包/还原（超过 64 KiB 的内容走 CAS）
    # ------------------------------------------------------------------

    def _pack(self, value: Any) -> Any:
        return pack_json_value(value, self.artifact_store)

    def _unpack(self, value: Any) -> Any:
        return unpack_json_value(value, self.artifact_store)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def get_state(self, order_id: Any) -> dict[str, Any]:
        return self.repository.get_state(order_id)

    def get_task_detail(self, task_id: Any) -> dict[str, Any]:
        detail = self.repository.get_task_detail(task_id)
        if detail is None:
            raise TaskNotFound(f"找不到任务：{task_id}")
        return detail

    # ------------------------------------------------------------------
    # 单盒直投受理
    # ------------------------------------------------------------------

    def _validate_task_fields(
        self,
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

    @staticmethod
    def _check_item_graph(items: list[dict[str, Any]]) -> None:
        """核对拆解图：键唯一、前置存在、不自指、不成环"""
        keys = [item["item_key"] for item in items]
        if len(set(keys)) != len(keys):
            dup = sorted({k for k in keys if keys.count(k) > 1})
            raise IntakeError(f"item_key 在任务内必须唯一，重复：{dup}")
        known = set(keys)
        for item in items:
            pre = item.get("pre_item") or []
            if not isinstance(pre, (list, tuple)):
                raise IntakeError(
                    f"子项 {item['item_key']!r} 的 pre_item 必须是列表"
                )
            for key in pre:
                if key not in known:
                    raise IntakeError(
                        f"子项 {item['item_key']!r} 的前置子项 {key!r} 不在本次拆解里"
                    )
                if key == item["item_key"]:
                    raise IntakeError(f"子项 {item['item_key']!r} 不能依赖自己")
            handoff = item.get("handoff") or {}
            if not isinstance(handoff, dict):
                raise IntakeError(
                    f"子项 {item['item_key']!r} 的 handoff 必须是「字段 → 上游 item_key」的对象"
                )
            for field_name, source_key in handoff.items():
                if source_key not in pre:
                    raise IntakeError(
                        f"子项 {item['item_key']!r} 的 handoff 字段 {field_name!r} "
                        f"指向 {source_key!r}，但 {source_key!r} 不在它的 pre_item 里——"
                        "交接来源必须是它明确依赖的前置子项"
                    )

        # 成环检测（三色 DFS）
        graph = {
            item["item_key"]: list(item.get("pre_item") or []) for item in items
        }
        color: dict[str, int] = {}

        def _visit(node: str, trail: list[str]) -> None:
            color[node] = 1
            for dep in graph[node]:
                if color.get(dep) == 1:
                    cycle = trail[trail.index(dep):] + [dep] if dep in trail else [node, dep]
                    raise IntakeError(
                        "pre_item 依赖成环：" + " → ".join([*cycle])
                    )
                if color.get(dep, 0) == 0:
                    _visit(dep, trail + [dep])
            color[node] = 2

        for key in graph:
            if color.get(key, 0) == 0:
                _visit(key, [key])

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
        fields = self._validate_task_fields(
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
        self._check_item_graph(normalized)

        item_ids = {item["item_key"]: uuid_module.uuid4() for item in normalized}
        item_rows: list[dict[str, Any]] = []
        order_rows: list[dict[str, Any]] = []
        for item in normalized:
            item_key = item["item_key"]
            binding = self._resolve_binding(
                item["box_id"], item["box_task"],
                beebox_version=item.get("beebox_version"),
                beeline_version=item.get("beeline_version"),
            )
            task_def = binding.definition.get_task(item["box_task"])
            if task_def is None:
                raise IntakeError(
                    f"box {item['box_id']!r} 不接受 box_task={item['box_task']!r}"
                )
            schema = binding.definition.get_schema(task_def.task_schema)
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
                schemas=binding.definition.schemas,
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
                    "input": self._pack(payload),
                    "expected_result": (
                        self._pack(item["expected_result"])
                        if item["expected_result"] is not None
                        else None
                    ),
                    "item_ext_json": item_ext,
                    "_order": {
                        "order_id": uuid_module.uuid4(),
                        "task_item_id": item_ids[item_key],
                        "beebox_id": binding.beebox_id,
                        "beebox_version": binding.beebox_version,
                        "beeline_id": binding.beeline_id,
                        "beeline_version": binding.beeline_version,
                        "order_ext_json": {"box_task": item["box_task"]},
                    },
                }
            )

        task = {
            "task_id": uuid_module.uuid4(),
            "task_type": fields["task_type"],
            "biz_source": fields["biz_source"],
            "biz_type": fields["biz_type"],
            "biz_id": fields["biz_id"],
            "task_name": fields["task_name"],
            "task_content": fields["task_content"],
            "task_ext_json": None,
        }
        # 只有没有前置的子项随受理开出待执行履约单（就绪 = 前置全部验收通过）
        for row in item_rows:
            if row["pre_item"]:
                continue
            order_rows.append(row.pop("_order"))
        for row in item_rows:
            row.pop("_order", None)
        result = self.repository.accept_task(
            task=task, items=item_rows, orders=order_rows
        )
        return result

    def _resolve_binding(
        self,
        box_id: str,
        box_task: str,
        *,
        beebox_version: Optional[int] = None,
        beeline_version: Optional[int] = None,
    ) -> BoxBinding:
        try:
            binding = self.resolver(box_id, box_task)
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
    ) -> dict[str, Any]:
        """单盒直投：只有一个子项、没有前置的拆解受理

        返回 `{created, task, item, order}`；重投返回已有任务的第一个子项
        与该子项最新一张履约单。
        """
        result = self.intake_task(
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
        bundle = self.repository.get_intake_bundle(result["task"]["task_id"])
        return {"created": False, **bundle}

    # ------------------------------------------------------------------
    # 就绪判定与开单
    # ------------------------------------------------------------------

    @staticmethod
    def _item_box_task(
        item: dict[str, Any], orders: list[dict[str, Any]]
    ) -> Optional[str]:
        ext = item.get("item_ext_json") or {}
        if isinstance(ext, dict) and ext.get("box_task"):
            return str(ext["box_task"])
        for order in reversed(
            [o for o in orders if o["task_item_id"] == item["task_item_id"]]
        ):
            oext = order.get("order_ext_json") or {}
            if isinstance(oext, dict) and oext.get("box_task"):
                return str(oext["box_task"])
        return None

    def _unmet_predecessors(
        self, item: dict[str, Any], items: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        by_id = {row["task_item_id"]: row for row in items}
        unmet: list[dict[str, Any]] = []
        for pre_id in item.get("pre_item") or []:
            upstream = by_id.get(pre_id)
            if upstream is None or upstream["item_status"] != "completed":
                unmet.append(upstream or {"task_item_id": pre_id, "item_status": "missing"})
        return unmet

    def advance_task(self, task_id: Any) -> dict[str, Any]:
        """把就绪子项开出履约单（`pre_item` 全部验收通过才开单）

        幂等：已有活跃单的子项跳过；任务终态时不做任何事。
        返回任务当前明细（任务 + 全部子项 + 全部履约单）。
        """
        tid = as_uuid(task_id)
        detail = self.repository.get_task_detail(tid)
        if detail is None:
            raise TaskNotFound(f"找不到任务：{task_id}")
        if detail["task"]["task_status"] in TASK_TERMINAL_STATUSES:
            return detail
        now = utcnow()
        with self.database.transaction() as conn:
            self._open_ready_orders(tid, now=now, conn=conn)
        return self.repository.get_task_detail(tid)

    def _open_ready_orders(
        self,
        task_id: Any,
        *,
        now: datetime,
        conn: Any,
    ) -> list[dict[str, Any]]:
        """为就绪子项开单（调用方负责事务）；前置未完成的永不在这里开单"""
        items = self.repository.list_items_by_task(task_id, conn=conn)
        orders = self.repository.list_orders_by_task(task_id, conn=conn)
        active = {
            o["task_item_id"]
            for o in orders
            if o["order_status"] in ORDER_ACTIVE_STATUSES
        }
        task = self.repository.get_task(task_id, conn=conn)
        if task is None or task["task_status"] in TASK_TERMINAL_STATUSES:
            return []
        opened: list[dict[str, Any]] = []
        for item in items:
            if item["item_status"] != "pending":
                continue
            if item["task_item_id"] in active:
                continue
            if self._unmet_predecessors(item, items):
                continue
            box_task = self._item_box_task(item, orders)
            if not box_task:
                continue
            try:
                binding = self.resolver(item["beebox_id"], box_task)
            except BoxResolutionError:
                continue
            order = self.repository.insert_order(
                {
                    "order_id": uuid_module.uuid4(),
                    "task_item_id": item["task_item_id"],
                    "task_id": item["task_id"],
                    "beebox_id": binding.beebox_id,
                    "beebox_version": binding.beebox_version,
                    "beeline_id": binding.beeline_id,
                    "beeline_version": binding.beeline_version,
                    "order_ext_json": {"box_task": box_task},
                },
                now=now,
                conn=conn,
            )
            opened.append(order)
            active.add(item["task_item_id"])
        return opened

    # ------------------------------------------------------------------
    # 履约单执行
    # ------------------------------------------------------------------

    def execute_order(self, order_id: Any) -> dict[str, Any]:
        """执行一张待执行/执行中的履约单（同一履约单同一时刻只有一个执行者）"""
        normalized = str(as_uuid(order_id))
        with self.database.order_lock(normalized):
            return self._execute_locked(normalized)

    def _execute_locked(self, order_id: str) -> dict[str, Any]:
        oid = as_uuid(order_id)
        state = self.repository.get_state(oid)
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
        if order["order_status"] not in ("pending", "running"):
            raise StateConflict(f"履约单状态不允许执行：{order['order_status']!r}")

        # 依赖闸：pre_item 未全部验收通过的子项不许开跑
        # （正常开单已拦一次；这里防的是手工/旧数据绕过开单路径的履约单）
        if item.get("pre_item"):
            all_items = self.repository.list_items_by_task(item["task_id"])
            unmet = self._unmet_predecessors(item, all_items)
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
            with self.database.transaction() as conn:
                self.repository.interrupt_running_records(oid, conn=conn)

        ext = order.get("order_ext_json") or {}
        box_task = ext.get("box_task") if isinstance(ext, dict) else None
        if not box_task:
            return self._wait_for_version_check(
                order, item, "履约单缺少 box_task，无法解析锁定版本"
            )
        try:
            binding = self.resolver(order["beebox_id"], box_task)
        except BoxResolutionError as exc:
            return self._wait_for_version_check(
                order, item, f"当前无法解析履约目标：{exc}"
            )

        mismatch = self._locked_version_mismatch(order, binding)
        if mismatch:
            return self._wait_for_version_check(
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
        with self.database.transaction() as conn:
            if order["order_status"] == "pending":
                order = self.repository.update_order_status(
                    order["order_id"],
                    expected_version=order["version"],
                    from_statuses=("pending",),
                    to_status="running",
                    now=now,
                    started_at=now,
                    conn=conn,
                )
            if item["item_status"] in ("pending", "failed"):
                item = self.repository.update_item_status(
                    item["task_item_id"],
                    expected_version=item["version"],
                    from_statuses=("pending", "failed"),
                    to_status="in_progress",
                    now=now,
                    conn=conn,
                )
            elif item["item_status"] != "in_progress":
                raise StateConflict(
                    f"任务子项状态不允许执行：{item['item_status']!r}"
                )
            if task["task_status"] in ("decomposed", "fulfillment_failed"):
                task = self.repository.update_task_status(
                    task["task_id"],
                    expected_version=task["version"],
                    from_statuses=("decomposed", "fulfillment_failed"),
                    to_status="fulfillment_in_progress",
                    now=now,
                    conn=conn,
                )
            elif task["task_status"] != "fulfillment_in_progress":
                raise StateConflict(
                    f"任务状态不允许执行：{task['task_status']!r}"
                )

        # 子项输入（CAS 引用则还原；缺失/损坏显式报错，不当成空内容）
        if item.get("input") is None:
            return self._fail_order(
                oid, error_code="input_missing", error_msg="子项 input 为空，无法执行"
            )
        payload = self._unpack(item["input"])
        if not isinstance(payload, dict):
            return self._fail_order(
                oid,
                error_code="input_invalid",
                error_msg=f"子项 input 不是对象：{type(payload).__name__}",
            )

        # 盒间接力：按目标盒子自己声明的 schema 把上游子项产出接到 ref 字段
        item_ext = item.get("item_ext_json") or {}
        handoff = item_ext.get("handoff") if isinstance(item_ext, dict) else None
        if handoff:
            task_def = binding.definition.get_task(box_task)
            schema = (
                binding.definition.get_schema(task_def.task_schema)
                if task_def is not None
                else None
            )
            if schema is None:
                return self._fail_order(
                    oid,
                    error_code="handoff_failed",
                    error_msg=f"找不到投料 schema（box_task={box_task!r}）",
                )
            try:
                payload = self._assemble_item_handoff(
                    item, payload, handoff, schema, binding
                )
            except HandoffError as exc:
                return self._fail_order(
                    oid, error_code="handoff_failed", error_msg=str(exc)
                )
            errors = validate_payload(
                payload, schema, schemas=binding.definition.schemas
            )
            if errors:
                return self._fail_order(
                    oid,
                    error_code="input_invalid",
                    error_msg="接力后的投料不合结构契约："
                    + "；".join(errors),
                )

        # 恢复：复用已成功的 op 输出（过程记录里 op_status=succeeded）
        resume_outputs = self._collect_resume_outputs(
            self.repository.list_process_records(oid)
        )

        task_run = create_task_run(
            originator=str(task["biz_source"]),
            intent=box_task,
            contract_ref=binding.definition.result.result_schema,
            release_id=f"{binding.beebox_id}@v{binding.beebox_version}",
            beeline_id=binding.beeline_id,
            beeline_version=binding.beeline_version,
            runtime_id="runtime_pg",
            instance_id="instance_pg",
        )
        observer = _ProcessRecordObserver(self.repository, oid, self.artifact_store)
        executor = BeelineExecutor(
            binding.runner,
            plugin_context=binding.plugin_context,
            schemas=binding.definition.schemas,
            attempt_observer=observer,
        )
        try:
            task_run = executor.execute(
                task_run, binding.beeline, payload, resume_outputs=resume_outputs
            )
        except Exception as exc:  # 兜底：任何异常都必须落成失败，不许记录蒸发
            return self._fail_order(
                oid,
                error_code="executor_error",
                error_msg=f"执行器异常：{type(exc).__name__}：{exc}",
            )

        if task_run.status != TaskRunStatus.COMPLETED:
            error_code, error_msg = self._execution_failure(task_run)
            return self._fail_order(oid, error_code=error_code, error_msg=error_msg)

        # ---- 产出定案 @finalize_output ----
        gate_problems = finalize_output(
            task_run,
            binding.definition,
            plugin_context=binding.plugin_context,
        )
        if gate_problems or task_run.status != TaskRunStatus.COMPLETED:
            message = (
                "；".join(gate_problems)
                if gate_problems
                else self._execution_failure(task_run)[1]
            )
            at = utcnow()
            with self.database.transaction() as conn:
                record = self.repository.start_process_record(
                    oid,
                    BUILTIN_OP_FINALIZE,
                    input={"result_schema": binding.definition.result.result_schema},
                    now=at,
                    conn=conn,
                )
                self.repository.finish_process_record(
                    record["process_record_id"],
                    status="failed",
                    finished_at=at,
                    error_code="finalize_failed",
                    error_msg=message,
                    allowed_from=("running",),
                    conn=conn,
                )
            return self._fail_order(
                oid, error_code="finalize_failed", error_msg=message
            )

        packed_result = self._pack(task_run.result)
        at = utcnow()
        with self.database.transaction() as conn:
            record = self.repository.start_process_record(
                oid,
                BUILTIN_OP_FINALIZE,
                input={"result_schema": binding.definition.result.result_schema},
                now=at,
                conn=conn,
            )
            self.repository.finish_process_record(
                record["process_record_id"],
                status="succeeded",
                finished_at=at,
                ext_patch={"output": packed_result},
                allowed_from=("running",),
                conn=conn,
            )
            self.repository.append_result_record(
                oid,
                record["process_record_id"],
                result_type="artifact",
                result_key=binding.definition.result.type,
                result_content=packed_result,
                ext_json={
                    "schema": binding.definition.result.result_schema,
                    "view": binding.definition.result.view,
                },
                created_at=at,
                conn=conn,
            )

        # ---- 验收 @acceptance ----
        return self._run_acceptance(oid, binding, task_run)

    def _assemble_item_handoff(
        self,
        item: dict[str, Any],
        payload: dict[str, Any],
        handoff: dict[str, str],
        schema: Any,
        binding: BoxBinding,
    ) -> dict[str, Any]:
        """按 pre_item 上游子项的已验收产出组装交接字段"""
        items = self.repository.list_items_by_task(item["task_id"])
        by_key = {row["item_key"]: row for row in items}

        def get_record(source_key: str) -> Optional[dict[str, Any]]:
            source = by_key.get(source_key)
            if source is None:
                return None
            status = str(source["item_status"] or "")
            if status != "completed":
                return {"status": status, "artifact": None}
            for order in reversed(
                self.repository.list_orders_by_item(source["task_item_id"])
            ):
                if order["order_status"] != "completed":
                    continue
                results = [
                    r
                    for r in self.repository.list_result_records(order["order_id"])
                    if r["result_type"] == "artifact"
                ]
                if not results:
                    continue
                return {
                    "status": "completed",
                    "artifact": self._unpack(results[-1]["result_content"]),
                }
            return {"status": status, "artifact": None}

        return assemble_handoff(
            payload,
            handoff,
            task_schema=schema,
            schemas=binding.definition.schemas,
            get_run=get_record,
        )

    def _locked_version_mismatch(
        self, order: dict[str, Any], binding: BoxBinding
    ) -> Optional[str]:
        problems: list[str] = []
        if binding.beebox_id != order["beebox_id"]:
            problems.append(
                f"beebox_id 锁定了 {order['beebox_id']}，当前解析到 {binding.beebox_id}"
            )
        if binding.beebox_version != order["beebox_version"]:
            problems.append(
                f"beebox_version 锁定了 v{order['beebox_version']}，"
                f"当前解析到 v{binding.beebox_version}"
            )
        if binding.beeline_id != order["beeline_id"]:
            problems.append(
                f"beeline_id 锁定了 {order['beeline_id']}，当前解析到 {binding.beeline_id}"
            )
        if binding.beeline_version != order["beeline_version"]:
            problems.append(
                f"beeline_version 锁定了 v{order['beeline_version']}，"
                f"当前解析到 v{binding.beeline_version}"
            )
        return "；".join(problems) if problems else None

    def _wait_for_version_check(
        self,
        order: dict[str, Any],
        item: dict[str, Any],
        reason: str,
        *,
        resolved: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """版本不一致/不可解析：不静默升级，履约单进入待核对并记录原因"""
        now = utcnow()
        check = {
            "reason": reason,
            "checked_at": now.isoformat(),
            "locked": {
                "beebox_id": order["beebox_id"],
                "beebox_version": order["beebox_version"],
                "beeline_id": order["beeline_id"],
                "beeline_version": order["beeline_version"],
            },
            "resolved": resolved,
            "previous": {
                "order_status": order["order_status"],
                "item_status": item["item_status"],
            },
        }
        with self.database.transaction() as conn:
            self.repository.update_order_status(
                order["order_id"],
                expected_version=order["version"],
                from_statuses=("pending", "running"),
                to_status="waiting_external",
                now=now,
                ext_patch={"version_check": check},
                conn=conn,
            )
            if item["item_status"] in ("pending", "in_progress", "failed"):
                self.repository.update_item_status(
                    item["task_item_id"],
                    expected_version=item["version"],
                    from_statuses=("pending", "in_progress", "failed"),
                    to_status="waiting_external",
                    now=now,
                    conn=conn,
                )
        return self.repository.get_state(order["order_id"])

    def _collect_resume_outputs(
        self, process_records: list[dict[str, Any]]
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
                outputs[op_id] = self._unpack(ext["output"])
        return outputs

    @staticmethod
    def _execution_failure(task_run: TaskRun) -> tuple[str, str]:
        failed = [
            rec for rec in task_run.operations.values()
            if rec.status == "failed" and rec.error
        ]
        if failed:
            rec = failed[-1]
            return (rec.error_kind or "execution_failed", rec.error)
        for entry in reversed(task_run.event_log.entries):
            if entry.event == "status_change":
                reason = (entry.detail or {}).get("reason")
                if reason:
                    return ("execution_failed", str(reason))
        return ("execution_failed", "履约执行失败")

    def _run_acceptance(
        self,
        order_id: Any,
        binding: BoxBinding,
        task_run: TaskRun,
    ) -> dict[str, Any]:
        definition = binding.definition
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
            task_run,
            definition.result,
            queen_decision_fn=_queen_decision,
        )

        at = utcnow()
        if plugin_failure is not None:
            abort_on_plugin_failure(task_run, plugin_failure)
            input_payload = {
                "conclusion": "plugin_failure",
                "failed_rules": list(evaluation.failed_rules),
                "escalated_to_human": False,
            }
            ext_payload = {
                "error": str(plugin_failure),
                "failed_rules": list(evaluation.failed_rules),
            }
            return self._conclude(
                order_id,
                binding,
                task_run,
                input_payload=input_payload,
                ext_payload=ext_payload,
                process_status="failed",
                error_code="plugin_error",
                error_msg=str(plugin_failure),
                order_to="failed",
                item_to="failed",
                task_targets=[("fulfillment_failed", ("fulfillment_in_progress",))],
            )

        if queen_decisions:
            task_run.policy_decision = queen_decisions[0]
        apply_acceptance_to_run(task_run, evaluation)

        failed_map = {f.get("metric"): f for f in evaluation.failed_rules}
        not_applicable = set(evaluation.not_applicable_rules)
        detail = [
            {
                "metric": rule.metric,
                "op": rule.op,
                "expected": rule.value,
                "actual": (task_run.result or {}).get(rule.metric),
                "outcome": (
                    "not_applicable" if rule.metric in not_applicable
                    else ("failed" if rule.metric in failed_map else "passed")
                ),
                "passed": (
                    rule.metric not in failed_map and rule.metric not in not_applicable
                ),
                "not_applicable": rule.metric in not_applicable,
            }
            for rule in definition.result.acceptance
        ]
        observed = {
            rule.metric: (task_run.result or {})[rule.metric]
            for rule in definition.result.acceptance
            if (task_run.result or {}).get(rule.metric) is not None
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
            "policy_decision": task_run.policy_decision,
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
            return self._conclude(
                order_id,
                binding,
                task_run,
                input_payload=input_payload,
                ext_payload=ext_payload,
                process_status="succeeded",
                order_to="completed",
                item_to="completed",
                task_targets=[
                    ("fulfillment_completed", ("fulfillment_in_progress",)),
                    ("completed", ("fulfillment_completed",)),
                ],
            )

        waiting_human = (
            task_run.status == TaskRunStatus.WAITING_EXTERNAL
            or (
                evaluation.status == AcceptanceStatus.REJECTED
                and evaluation.exception_action == "escalate"
                and evaluation.queen_decision == DECISION_HUMAN_REVIEW
            )
        )
        if waiting_human:
            input_payload = {
                "conclusion": "waiting_human_review",
                "failed_rules": list(evaluation.failed_rules),
                "escalated_to_human": True,
            }
            return self._conclude(
                order_id,
                binding,
                task_run,
                input_payload=input_payload,
                ext_payload=ext_payload,
                process_status="waiting",
                order_to="waiting_external",
                item_to="waiting_external",
                task_targets=[],
                order_ext_patch={
                    "pending_external": task_run.pending_external,
                },
            )

        # 验收拒绝（含 no_deliver / 非人工决策的 escalate / rollback 未实现）
        failed_metrics = [f.get("metric") for f in evaluation.failed_rules]
        input_payload = {
            "conclusion": "rejected",
            "failed_rules": list(evaluation.failed_rules),
            "escalated_to_human": False,
        }
        return self._conclude(
            order_id,
            binding,
            task_run,
            input_payload=input_payload,
            ext_payload=ext_payload,
            process_status="rejected",
            error_code=rejection_class or "acceptance_rejected",
            error_msg=f"验收未通过：{', '.join(str(m) for m in failed_metrics)}",
            order_to="rejected",
            item_to="failed",
            task_targets=[("fulfillment_failed", ("fulfillment_in_progress",))],
        )

    def _all_items_completed(self, task_id: Any, *, conn: Any = None) -> bool:
        rows = self.repository.list_items_by_task(task_id, conn=conn)
        return bool(rows) and all(r["item_status"] == "completed" for r in rows)

    def _conclude(
        self,
        order_id: Any,
        binding: BoxBinding,
        task_run: TaskRun,
        *,
        input_payload: dict[str, Any],
        ext_payload: dict[str, Any],
        process_status: str,
        error_code: Optional[str] = None,
        error_msg: Optional[str] = None,
        order_to: str,
        item_to: str,
        task_targets: list[tuple[str, tuple[str, ...]]],
        order_ext_patch: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """同一事务内写 @acceptance 记录并收口履约单 / 子项 / 任务"""
        at = utcnow()
        oid = as_uuid(order_id)
        with self.database.transaction() as conn:
            current_order = self.repository.get_order(oid, conn=conn)
            current_item = self.repository.get_item(current_order["task_item_id"], conn=conn)
            current_task = self.repository.get_task(current_order["task_id"], conn=conn)

            record = self.repository.start_process_record(
                oid,
                BUILTIN_OP_ACCEPTANCE,
                input=input_payload,
                now=at,
                conn=conn,
            )
            self.repository.finish_process_record(
                record["process_record_id"],
                status=process_status,
                finished_at=at,
                error_code=error_code,
                error_msg=error_msg,
                ext_patch=ext_payload,
                allowed_from=("running",),
                conn=conn,
            )

            self.repository.update_order_status(
                oid,
                expected_version=current_order["version"],
                from_statuses=("running",),
                to_status=order_to,
                now=at,
                ext_patch=order_ext_patch,
                conn=conn,
            )
            if item_to != current_item["item_status"]:
                self.repository.update_item_status(
                    current_item["task_item_id"],
                    expected_version=current_item["version"],
                    from_statuses=(current_item["item_status"],),
                    to_status=item_to,
                    now=at,
                    conn=conn,
                )
            task_row = current_task
            if item_to == "completed":
                # 任务级完成看**全部子项**：还有未完成的子项就留在履约中
                task_targets = (
                    [
                        ("fulfillment_completed", ("fulfillment_in_progress",)),
                        ("completed", ("fulfillment_completed",)),
                    ]
                    if self._all_items_completed(current_order["task_id"], conn=conn)
                    else []
                )
            for to_status, from_statuses in task_targets:
                task_row = self.repository.update_task_status(
                    task_row["task_id"],
                    expected_version=task_row["version"],
                    from_statuses=from_statuses,
                    to_status=to_status,
                    now=at,
                    conn=conn,
                )
            if item_to == "completed":
                # 上游验收通过 → 同事务把下游就绪子项开单
                self._open_ready_orders(current_order["task_id"], now=at, conn=conn)
        return self.repository.get_state(order_id)

    def _fail_order(
        self,
        order_id: Any,
        *,
        error_code: str,
        error_msg: str,
    ) -> dict[str, Any]:
        """执行/定案/收口失败：同一事务把履约单、子项、任务落到失败态"""
        at = utcnow()
        oid = as_uuid(order_id)
        with self.database.transaction() as conn:
            order = self.repository.get_order(oid, conn=conn)
            if order["order_status"] in ORDER_TERMINAL_STATUSES:
                return self.repository.get_state(oid, conn=conn)
            item = self.repository.get_item(order["task_item_id"], conn=conn)
            task = self.repository.get_task(order["task_id"], conn=conn)

            self.repository.update_order_status(
                oid,
                expected_version=order["version"],
                from_statuses=("pending", "running"),
                to_status="failed",
                now=at,
                ext_patch={"failure": {"code": error_code, "message": error_msg}},
                conn=conn,
            )
            if item["item_status"] in ("pending", "in_progress"):
                self.repository.update_item_status(
                    item["task_item_id"],
                    expected_version=item["version"],
                    from_statuses=("pending", "in_progress"),
                    to_status="failed",
                    now=at,
                    conn=conn,
                )
            if task["task_status"] in ("decomposed", "fulfillment_in_progress"):
                self.repository.update_task_status(
                    task["task_id"],
                    expected_version=task["version"],
                    from_statuses=("decomposed", "fulfillment_in_progress"),
                    to_status="fulfillment_failed",
                    now=at,
                    conn=conn,
                )
        return self.repository.get_state(oid)

    # ------------------------------------------------------------------
    # 接管：恢复扫描 running 履约单
    # ------------------------------------------------------------------

    def recover_running_orders(self, limit: int = 20) -> list[dict[str, Any]]:
        """扫描 running 履约单并尝试接管

        - 获取不到该单的 advisory lock → 说明仍有执行者在推进，跳过；
        - 获取成功 → 说明原执行连接已断开；从已成功输出继续执行；
        - 单个失败不影响其他单，结果里逐条带回 status / error。
        """
        orders = self.repository.list_orders_by_status("running", limit=limit)
        results: list[dict[str, Any]] = []
        for order in orders:
            order_id = str(order["order_id"])
            lock = OrderLock.acquire(self.database, order_id)
            if lock is None:
                results.append({"order_id": order_id, "status": "locked"})
                continue
            try:
                state = self._execute_locked(order_id)
                results.append(
                    {
                        "order_id": order_id,
                        "status": "recovered",
                        "order_status": state["order"]["order_status"],
                    }
                )
            except Exception as exc:  # 单张失败不吞掉其他单
                results.append(
                    {
                        "order_id": order_id,
                        "status": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
            finally:
                lock.release()
        return results

    # ------------------------------------------------------------------
    # 人工判定接回
    # ------------------------------------------------------------------

    def decide_order(
        self,
        order_id: Any,
        decision: str,
        *,
        note: str = "",
        decided_by: str = "human",
        result_record_id: Optional[Any] = None,
    ) -> dict[str, Any]:
        """把 waiting_external 的履约单按人工判定接回（approve / reject）"""
        decision = (decision or "").strip().lower()
        if decision not in HUMAN_DECISIONS:
            raise ValueError(
                f"判定不认识：{decision!r}（只认 {'、'.join(HUMAN_DECISIONS)}）"
            )
        normalized = str(as_uuid(order_id))
        with self.database.order_lock(normalized):
            return self._decide_locked(
                normalized,
                decision,
                note=note,
                decided_by=decided_by,
                result_record_id=result_record_id,
            )

    def _decide_locked(
        self,
        order_id: str,
        decision: str,
        *,
        note: str,
        decided_by: str,
        result_record_id: Optional[Any],
    ) -> dict[str, Any]:
        oid = as_uuid(order_id)
        state = self.repository.get_state(oid)
        order = state["order"]
        item = state["item"]
        task = state["task"]
        if order["order_status"] != "waiting_external":
            raise StateConflict(
                f"履约单不在等待外部处理（order_status={order['order_status']!r}）"
            )
        ext = order.get("order_ext_json") or {}
        if isinstance(ext, dict) and ext.get("version_check") and not any(
            r["op_id"] == BUILTIN_OP_ACCEPTANCE and r["op_status"] == "waiting"
            for r in state["process_records"]
        ):
            raise StateConflict("当前等待的是版本核对，不能按验收判定接回")

        waiting = [
            r for r in state["process_records"]
            if r["op_id"] == BUILTIN_OP_ACCEPTANCE and r["op_status"] == "waiting"
        ]
        if not waiting:
            raise StateConflict("找不到等待中的 @acceptance 过程记录")
        acceptance_record = waiting[-1]

        result_records = list(state["result_records"])
        chosen_result_id: Optional[str] = None
        if result_record_id is not None:
            wanted = str(as_uuid(result_record_id))
            match = next(
                (r for r in result_records if str(r["result_record_id"]) == wanted),
                None,
            )
            if match is None:
                raise StateConflict(
                    f"result_record_id={result_record_id} 不属于履约单 {order_id}"
                )
            chosen_result_id = wanted
        elif result_records:
            chosen_result_id = str(result_records[-1]["result_record_id"])

        approved = decision == "approve"
        now = utcnow()
        decision_input = {
            "decision": decision,
            "decided_by": decided_by,
            "note": note,
            "result_record_id": chosen_result_id,
            "acceptance_process_record_id": str(acceptance_record["process_record_id"]),
        }
        with self.database.transaction() as conn:
            current_order = self.repository.get_order(oid, conn=conn)
            current_item = self.repository.get_item(current_order["task_item_id"], conn=conn)
            current_task = self.repository.get_task(current_order["task_id"], conn=conn)

            # @decision：人工决定本身作为一条新的操作记录写入
            decision_record = self.repository.start_process_record(
                oid,
                BUILTIN_OP_DECISION,
                input=decision_input,
                now=now,
                conn=conn,
            )
            self.repository.finish_process_record(
                decision_record["process_record_id"],
                status="succeeded",
                finished_at=now,
                allowed_from=("running",),
                conn=conn,
            )

            # 同一事务内把对应的 @acceptance 从 waiting 收口
            self.repository.finish_process_record(
                acceptance_record["process_record_id"],
                status="succeeded" if approved else "rejected",
                finished_at=now,
                error_code=None if approved else "human_rejected",
                error_msg=None if approved else (note or "人工判定拒绝"),
                ext_patch={
                    "human_decision": {
                        "decision": decision,
                        "decided_by": decided_by,
                        "note": note,
                        "decision_record_id": str(decision_record["process_record_id"]),
                        "result_record_id": chosen_result_id,
                    }
                },
                allowed_from=("waiting",),
                conn=conn,
            )

            self.repository.update_order_status(
                oid,
                expected_version=current_order["version"],
                from_statuses=("waiting_external",),
                to_status="completed" if approved else "rejected",
                now=now,
                ext_patch={"pending_external": None},
                conn=conn,
            )
            self.repository.update_item_status(
                current_item["task_item_id"],
                expected_version=current_item["version"],
                from_statuses=("waiting_external",),
                to_status="completed" if approved else "failed",
                now=now,
                conn=conn,
            )
            _unfinished_task_states = ("fulfillment_in_progress", "fulfillment_failed")
            if approved:
                task_row = current_task
                if self._all_items_completed(current_task["task_id"], conn=conn):
                    task_row = self.repository.update_task_status(
                        current_task["task_id"],
                        expected_version=current_task["version"],
                        from_statuses=_unfinished_task_states,
                        to_status="fulfillment_completed",
                        now=now,
                        conn=conn,
                    )
                    self.repository.update_task_status(
                        task_row["task_id"],
                        expected_version=task_row["version"],
                        from_statuses=("fulfillment_completed",),
                        to_status="completed",
                        now=now,
                        conn=conn,
                    )
                elif current_task["task_status"] == "fulfillment_failed":
                    self.repository.update_task_status(
                        current_task["task_id"],
                        expected_version=current_task["version"],
                        from_statuses=("fulfillment_failed",),
                        to_status="fulfillment_in_progress",
                        now=now,
                        conn=conn,
                    )
                self._open_ready_orders(current_task["task_id"], now=now, conn=conn)
            else:
                self.repository.update_task_status(
                    current_task["task_id"],
                    expected_version=current_task["version"],
                    from_statuses=_unfinished_task_states,
                    to_status="fulfillment_failed",
                    now=now,
                    conn=conn,
                )
        return self.repository.get_state(order_id)

    # ------------------------------------------------------------------
    # 版本核对确认
    # ------------------------------------------------------------------

    def confirm_order_version(
        self,
        order_id: Any,
        *,
        confirmed_by: str = "human",
        note: str = "",
    ) -> dict[str, Any]:
        """人工确认版本核对：采用当前解析到的版本并让履约单回到待执行"""
        normalized = str(as_uuid(order_id))
        with self.database.order_lock(normalized):
            oid = as_uuid(order_id)
            state = self.repository.get_state(oid)
            order = state["order"]
            item = state["item"]
            if order["order_status"] != "waiting_external":
                raise StateConflict(
                    f"履约单不在待核对状态（order_status={order['order_status']!r}）"
                )
            ext = order.get("order_ext_json") or {}
            check = ext.get("version_check") if isinstance(ext, dict) else None
            if not check:
                raise StateConflict("当前等待的不是版本核对")
            box_task = ext.get("box_task") if isinstance(ext, dict) else None
            if not box_task:
                raise StateConflict("履约单缺少 box_task，无法解析版本")
            try:
                binding = self.resolver(order["beebox_id"], box_task)
            except BoxResolutionError as exc:
                raise StateConflict(f"当前仍无法解析履约目标：{exc}") from exc

            previous = check.get("previous") or {}
            previous_item_status = previous.get("item_status")
            restore_item = previous_item_status if previous_item_status in (
                "pending", "in_progress", "failed"
            ) else "pending"
            now = utcnow()
            with self.database.transaction() as conn:
                current_order = self.repository.get_order(oid, conn=conn)
                current_item = self.repository.get_item(current_order["task_item_id"], conn=conn)
                self.repository.update_order_versions(
                    oid,
                    expected_version=current_order["version"],
                    beebox_version=binding.beebox_version,
                    beeline_id=binding.beeline_id,
                    beeline_version=binding.beeline_version,
                    to_status="pending",
                    ext_patch={
                        "version_check": {
                            **check,
                            "confirmed_by": confirmed_by,
                            "confirmed_note": note,
                            "confirmed_at": now.isoformat(),
                            "confirmed_versions": {
                                "beebox_id": binding.beebox_id,
                                "beebox_version": binding.beebox_version,
                                "beeline_id": binding.beeline_id,
                                "beeline_version": binding.beeline_version,
                            },
                        }
                    },
                    now=now,
                    conn=conn,
                )
                if current_item["item_status"] == "waiting_external":
                    self.repository.update_item_status(
                        current_item["task_item_id"],
                        expected_version=current_item["version"],
                        from_statuses=("waiting_external",),
                        to_status=restore_item,
                        now=now,
                        conn=conn,
                    )
        return self.repository.get_state(order_id)

    # ------------------------------------------------------------------
    # 任务取消
    # ------------------------------------------------------------------

    def cancel_task(
        self,
        task_id: Any,
        *,
        reason: str = "",
        cancelled_by: str = "human",
    ) -> dict[str, Any]:
        """取消非终态任务：停后续调度，未结束履约单与未收口过程记录同事务置 cancelled"""
        tid = as_uuid(task_id)
        detail = self.repository.get_task_detail(tid)
        if detail is None:
            raise TaskNotFound(f"找不到任务：{task_id}")
        task = detail["task"]
        if task["task_status"] in TASK_TERMINAL_STATUSES:
            raise StateConflict(
                f"任务已是终态（{task['task_status']}），不能取消"
            )
        active_orders = [
            o for o in detail["orders"] if o["order_status"] in ORDER_ACTIVE_STATUSES
        ]
        locks: list[OrderLock] = []
        try:
            for order in sorted(active_orders, key=lambda o: str(o["order_id"])):
                lock = OrderLock.acquire(self.database, str(order["order_id"]))
                if lock is None:
                    raise OrderLockBusy(
                        f"履约单 {order['order_id']} 正在执行，无法取消任务"
                    )
                locks.append(lock)

            now = utcnow()
            with self.database.transaction() as conn:
                current_task = self.repository.get_task(tid, conn=conn)
                if current_task["task_status"] in TASK_TERMINAL_STATUSES:
                    raise StateConflict(
                        f"任务已是终态（{current_task['task_status']}），不能取消"
                    )
                self.repository.update_task_status(
                    tid,
                    expected_version=current_task["version"],
                    from_statuses=_TASK_NON_TERMINAL,
                    to_status="cancelled",
                    now=now,
                    ext_patch={
                        "cancel": {
                            "reason": reason,
                            "cancelled_by": cancelled_by,
                        }
                    },
                    conn=conn,
                )
                for order in active_orders:
                    current_order = self.repository.get_order(
                        order["order_id"], conn=conn
                    )
                    if current_order["order_status"] not in ORDER_ACTIVE_STATUSES:
                        continue
                    self.repository.update_order_status(
                        current_order["order_id"],
                        expected_version=current_order["version"],
                        from_statuses=tuple(ORDER_ACTIVE_STATUSES),
                        to_status="cancelled",
                        now=now,
                        conn=conn,
                    )
                self.repository.cancel_open_process_records_for_task(
                    tid,
                    at=now,
                    error_msg=reason or "任务已取消",
                    conn=conn,
                )
        finally:
            for lock in reversed(locks):
                lock.release()
        return self.get_task_detail(tid)

    # ------------------------------------------------------------------
    # 业务重新履约：失败子项新建履约单
    # ------------------------------------------------------------------

    def open_refill_order(
        self,
        task_item_id: Any,
        *,
        box_task: Optional[str] = None,
        beebox_version: Optional[int] = None,
        beeline_version: Optional[int] = None,
    ) -> dict[str, Any]:
        """在同一子项下新建重新履约的履约单（重新解析并锁定当前版本）"""
        item_id = as_uuid(task_item_id)
        item = self.repository.get_item(item_id)
        if item is None:
            raise ItemNotFound(f"找不到任务子项：{task_item_id}")
        task = self.repository.get_task(item["task_id"])
        if task["task_status"] in TASK_TERMINAL_STATUSES:
            raise StateConflict(
                f"任务已是终态（{task['task_status']}），不能重新履约开单"
            )
        if item.get("pre_item"):
            unmet = self._unmet_predecessors(
                item, self.repository.list_items_by_task(item["task_id"])
            )
            if unmet:
                raise StateConflict(
                    "前置子项尚未全部验收通过，不能重新履约开单："
                    + "、".join(
                        f"{u.get('item_key') or u['task_item_id']}({u['item_status']})"
                        for u in unmet
                    )
                )
        existing = self.repository.get_active_order_for_item(item_id)
        if existing is not None:
            return {
                "created": False,
                "order": existing,
                "item": item,
                "task": task,
            }
        if item["item_status"] != "failed":
            raise StateConflict(
                f"只有 failed 子项可以重新履约开单（当前 {item['item_status']!r}）"
            )
        previous_orders = self.repository.list_orders_by_item(item_id)
        if box_task is None:
            ext = item.get("item_ext_json") or {}
            if isinstance(ext, dict) and ext.get("box_task"):
                box_task = ext["box_task"]
        if box_task is None:
            for previous in reversed(previous_orders):
                ext = previous.get("order_ext_json") or {}
                if isinstance(ext, dict) and ext.get("box_task"):
                    box_task = ext["box_task"]
                    break
        if not box_task:
            raise StateConflict("找不到该子项的 box_task，必须显式给出")
        try:
            binding = self.resolver(item["beebox_id"], box_task)
        except BoxResolutionError as exc:
            raise StateConflict(f"无法解析履约目标：{exc}") from exc
        if beebox_version is not None and int(beebox_version) != binding.beebox_version:
            raise StateConflict(
                f"beebox_version 不一致：要求 v{beebox_version}，"
                f"当前解析到 v{binding.beebox_version}"
            )
        if beeline_version is not None and int(beeline_version) != binding.beeline_version:
            raise StateConflict(
                f"beeline_version 不一致：要求 v{beeline_version}，"
                f"当前解析到 v{binding.beeline_version}"
            )

        now = utcnow()
        with self.database.transaction() as conn:
            current_item = self.repository.get_item(item_id, conn=conn)
            if current_item["item_status"] != "failed":
                raise StateConflict(
                    f"子项状态已变化（{current_item['item_status']!r}），不能重新履约开单"
                )
            existing_now = self.repository.get_active_order_for_item(item_id, conn=conn)
            if existing_now is not None:
                return {
                    "created": False,
                    "order": existing_now,
                    "item": current_item,
                    "task": self.repository.get_task(item["task_id"], conn=conn),
                }
            new_order = self.repository.insert_order(
                {
                    "order_id": uuid_module.uuid4(),
                    "task_item_id": item_id,
                    "task_id": item["task_id"],
                    "beebox_id": binding.beebox_id,
                    "beebox_version": binding.beebox_version,
                    "beeline_id": binding.beeline_id,
                    "beeline_version": binding.beeline_version,
                    "order_ext_json": {"box_task": box_task},
                },
                now=now,
                conn=conn,
            )
            updated_item = self.repository.update_item_status(
                item_id,
                expected_version=current_item["version"],
                from_statuses=("failed",),
                to_status="in_progress",
                now=now,
                conn=conn,
            )
            current_task = self.repository.get_task(item["task_id"], conn=conn)
            if current_task["task_status"] == "fulfillment_failed":
                self.repository.update_task_status(
                    current_task["task_id"],
                    expected_version=current_task["version"],
                    from_statuses=("fulfillment_failed",),
                    to_status="fulfillment_in_progress",
                    now=now,
                    conn=conn,
                )
        return {
            "created": True,
            "order": new_order,
            "item": updated_item,
            "task": self.repository.get_task(item["task_id"]),
        }
