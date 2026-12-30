"""runtime.persistence.read_model - 五张表的看板只读查询层

从 `beeos_task` / `beeos_task_item` / `beeos_task_fulfillment_order` /
过程记录 / 结果记录按履约单汇总，供看板、评测与体检台共用。

- `order_id` 是履约单的唯一标识。
- `status` = 履约单的 `order_status`（pending / running / waiting_external /
  completed / rejected / failed / cancelled）；
- `acceptance_status` 从同单最后一条 `@acceptance` 过程记录推出：
  `succeeded` → `accepted`、`rejected` → `rejected`、其余 → `None`；
- `human_decision` / `rejection_class` / `observed` / `acceptance_detail` /
  `policy_decision` 都取自最后一条 `@acceptance` 记录的扩展字段；
- `artifact` = 人工验收当前待判定的定案产物，其他状态取最后一条 `result_type='artifact'` 的 `result_content`
  （CAS 引用按需还原，读出的内容不再有旧 JSONL 的截断）；
- `op_trace` = 非内置 op（`op_id` 不以 `@` 开头）按 op 取最新一次尝试；
- `plugin_trace` 不落这五张表，记录里没有这个键——「未记录」不是「没跑」。

只读：不写任何表，不改任何状态。路由与看板聚合在 `kanban/read_model.py`。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from runtime.persistence.cas import ContentAddressedStore, unpack_json_value
from runtime.persistence.database import Database
from runtime.persistence.repository import (
    RuntimeRepository,
    as_uuid,
)
from runtime.persistence.statuses import BUILTIN_OP_ACCEPTANCE
from runtime.persistence.visibility import TaskScope
from runtime.persistence.waiting import current_action
from runtime.assets.projection import project_result_asset
from runtime.assets.catalog import list_system_assets
from runtime.reporting import task_summary


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _order_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把同一任务的子项按依赖排成稳定顺序（前置先于下游，同层按 item_key）

    五张表不存「第几个子项」——同一事务写入的子项 `created_at` 相同，
    数据库返回顺序不稳定；按 `pre_item` 拓扑排序 + `item_key` 破平，
    同一次读取每次都给同一个顺序。
    """
    remaining = list(items)
    keys = {item["item_key"] for item in items}
    placed: set[str] = set()
    ordered: list[dict[str, Any]] = []
    while remaining:
        ready = [
            item for item in remaining
            if all(
                pre in placed or pre not in keys
                for pre in (item.get("pre_item") or [])
            )
        ]
        if not ready:
            ready = remaining
        ready.sort(key=lambda item: item["item_key"])
        pick = ready[0]
        ordered.append(pick)
        placed.add(pick["item_key"])
        remaining.remove(pick)
    return ordered


_ORDER_SELECT = """
SELECT o.order_id, o.task_item_id, o.task_id, o.beebox_id, o.beebox_version,
       o.beeline_id, o.beeline_version, o.order_status, o.order_ext_json,
       o.created_at AS order_created_at, o.updated_at AS order_updated_at,
       o.started_at AS order_started_at, o.finished_at AS order_finished_at,
       i.item_key, i.item_type, i.item_name, i.item_desc, i.item_status,
       i.pre_item, i.item_ext_json,
       t.task_type, t.task_name, t.task_content, t.task_status,
       t.organization_id, t.creator_type, t.creator_id,
       t.biz_source, t.biz_type, t.biz_id, t.task_ext_json
  FROM beeos_task_fulfillment_order o
  JOIN beeos_task_item i ON i.task_item_id = o.task_item_id AND NOT i.is_deleted
  JOIN beeos_task t ON t.task_id = o.task_id AND NOT t.is_deleted
 WHERE NOT o.is_deleted
"""

_PROCESS_TABLE = "beeos_task_fulfillment_order_process_record"
_RESULT_TABLE = "beeos_task_fulfillment_order_result_record"


class RuntimeReadModel:
    """五张表的只读查询入口（看板 / 评测 / 体检台共用）"""

    def __init__(
        self,
        database: Database,
        artifact_store: Optional[ContentAddressedStore] = None,
        *, scope: TaskScope = TaskScope(),
    ) -> None:
        self.scope = scope
        self.database = database
        self.artifact_store = artifact_store
        self.repository = RuntimeRepository(database)

    # ------------------------------------------------------------------
    # 履约记录
    # ------------------------------------------------------------------

    def list_order_records(
        self,
        *,
        box_id: Optional[str] = None,
        box_ids: Optional[set[str] | list[str]] = None,
        task_id: Optional[str] = None,
        accepted_only: bool = False,
        include_artifact: bool = True,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """按创建时间倒序返回履约记录（一次履约单 = 一条记录）

        `box_ids` 用于「只看已注册盒子」这类集合过滤；`box_id` 是单盒过滤。
        两个都给时取交集。`accepted_only` 按推出来的 `acceptance_status` 过滤；
        `limit` 在过滤之后截断。
        """
        predicate, params = self.scope.predicate()
        clauses = [predicate]
        if box_id is not None:
            clauses.append("AND o.beebox_id = %s")
            params.append(box_id)
        if box_ids is not None:
            ids = [str(value) for value in box_ids]
            if not ids:
                return []
            clauses.append("AND o.beebox_id = ANY(%s)")
            params.append(ids)
        if task_id is not None:
            clauses.append("AND o.task_id = %s")
            params.append(as_uuid(task_id))
        sql = _ORDER_SELECT + " ".join(clauses) + " ORDER BY o.created_at DESC, o.order_id DESC"
        if limit is not None and not accepted_only:
            # 指标仅需要最近的样本，先限制履约单，再读取关联记录与产物。
            sql += " LIMIT %s"
            params.append(max(0, int(limit)))
        with self.database.transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
            if not rows:
                return []
            by_order = self._load_children(conn, [row["order_id"] for row in rows])
        records = [
            self._build_record(
                row,
                by_order["process"].get(row["order_id"], []),
                by_order["result"].get(row["order_id"], []),
                include_artifact=include_artifact,
            )
            for row in rows
        ]
        if accepted_only:
            records = [r for r in records if r.get("acceptance_status") == "accepted"]
        if limit is not None:
            records = records[: max(0, int(limit))]
        return records

    def get_order_record(
        self,
        order_id: Any,
        *,
        include_artifact: bool = True,
    ) -> Optional[dict[str, Any]]:
        """按履约单号取一条履约记录；不存在或 id 不合法返回 None"""
        try:
            oid = as_uuid(order_id)
        except (ValueError, AttributeError, TypeError):
            return None
        where, params = self.scope.predicate()
        with self.database.transaction() as conn:
            row = conn.execute(
                _ORDER_SELECT + " AND o.order_id = %s" + where, [oid, *params]
            ).fetchone()
            if row is None:
                return None
            by_order = self._load_children(conn, [row["order_id"]])
        return self._build_record(
            row,
            by_order["process"].get(row["order_id"], []),
            by_order["result"].get(row["order_id"], []),
            include_artifact=include_artifact,
        )

    def list_artifacts(
        self,
        box_id: str,
        limit: int = 20,
        *,
        accepted_only: bool = False,
    ) -> list[dict[str, Any]]:
        """某只盒子产出过的履约记录（倒序，只含确有产出的履约单）"""
        records = self.list_order_records(box_id=box_id)
        rows = [
            r for r in records
            if r.get("artifact") is not None
            and (not accepted_only or r.get("acceptance_status") == "accepted")
        ]
        return rows[: max(0, int(limit))]

    def list_assets(
        self,
        *,
        asset_type: str | None = None,
        task_id: str | None = None,
        task_item_id: str | None = None,
        box_id: str | None = None,
        order_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        include_pending: bool = False,
    ) -> list[dict[str, Any]]:
        """从履约结果记录读取企业资产视图。

        这是首期资产目录的只读投影。结果记录仍是不可变事实来源，资产实体
        尚未落库。默认仅返回已验收结果，``include_pending`` 用于履约过程检查。
        """
        if asset_type is not None:
            asset_type = str(asset_type).strip().lower()
            if asset_type not in {"system", "document", "data"}:
                return []
        # Configured system links are organization-level directory entries. A
        # task/order filter means the caller is asking for fulfillment results,
        # so leave the static catalog out of that scoped query.
        include_catalog = asset_type in (None, "system") and not any(
            (task_id, task_item_id, box_id, order_id)
        )
        catalog_assets: list[dict[str, Any]] = []
        if include_catalog:
            catalog_assets = list_system_assets(self.scope.organization)
            if status is not None:
                catalog_assets = [
                    asset for asset in catalog_assets if asset["status"] == status
                ]
        predicate, params = self.scope.predicate()
        clauses = [predicate]
        if asset_type is not None:
            clauses.append(
                "AND (r.result_ext_json->'asset'->>'asset_type' = %s "
                "OR r.result_ext_json->'asset'->>'type' = %s "
                "OR (%s = 'document' AND r.result_type = 'artifact' "
                "AND NOT COALESCE(r.result_ext_json ? 'asset', FALSE)))"
            )
            params.extend([asset_type, asset_type, asset_type])
        if task_id is not None:
            try:
                task_id = as_uuid(task_id)
            except (ValueError, AttributeError, TypeError):
                return []
            clauses.append("AND t.task_id = %s")
            params.append(task_id)
        if task_item_id is not None:
            try:
                task_item_id = as_uuid(task_item_id)
            except (ValueError, AttributeError, TypeError):
                return []
            clauses.append("AND i.task_item_id = %s")
            params.append(task_item_id)
        if box_id is not None:
            clauses.append("AND o.beebox_id = %s")
            params.append(box_id)
        if order_id is not None:
            try:
                order_id = as_uuid(order_id)
            except (ValueError, AttributeError, TypeError):
                return []
            clauses.append("AND o.order_id = %s")
            params.append(order_id)
        if not include_pending:
            clauses.append("AND a.op_status = 'succeeded'")
            clauses.append("AND o.order_status = 'completed'")
        sql = """
            SELECT r.result_record_id, r.result_type, r.result_key,
                   r.result_content, r.result_ext_json, r.created_at, r.updated_at,
                   o.order_id, o.order_status, o.beebox_id,
                   i.task_item_id, t.task_id, t.organization_id,
                   a.op_status AS acceptance_op_status,
                   a.process_ext_json AS acceptance_ext_json
              FROM beeos_task_fulfillment_order_result_record r
              JOIN beeos_task_fulfillment_order o
                ON o.order_id = r.order_id AND NOT o.is_deleted
              JOIN beeos_task_item i
                ON i.task_item_id = o.task_item_id AND NOT i.is_deleted
              JOIN beeos_task t
                ON t.task_id = o.task_id AND NOT t.is_deleted
              LEFT JOIN LATERAL (
                    SELECT p.op_status, p.process_ext_json
                      FROM beeos_task_fulfillment_order_process_record p
                     WHERE p.order_id = o.order_id
                       AND p.op_id = '@acceptance'
                       AND NOT p.is_deleted
                     ORDER BY p.seq DESC
                     LIMIT 1
              ) a ON TRUE
             WHERE NOT r.is_deleted
        """ + " ".join(clauses) + " ORDER BY r.created_at DESC, r.result_record_id DESC LIMIT %s"
        params.append(max(1, min(200, int(limit))))
        with self.database.transaction() as conn:
            rows = conn.execute(sql, params).fetchall()

        assets: list[dict[str, Any]] = list(catalog_assets)
        for row in rows:
            acceptance_status = None
            if row.get("acceptance_op_status") == "succeeded":
                acceptance_status = "accepted"
            elif row.get("acceptance_op_status") == "rejected":
                acceptance_status = "rejected"
            source = {
                "result_record_id": str(row["result_record_id"]),
                "order_id": str(row["order_id"]),
                "task_id": str(row["task_id"]),
                "task_item_id": str(row["task_item_id"]),
                "box_id": row["beebox_id"],
            }
            content = unpack_json_value(row["result_content"], self.artifact_store)
            asset = project_result_asset(
                result=row,
                content=content,
                acceptance_status=acceptance_status,
                order_status=row["order_status"],
                source=source,
            )
            if asset is None:
                continue
            if status is not None and asset["status"] != status:
                continue
            asset["created_at"] = _iso(row["created_at"])
            asset["updated_at"] = _iso(row["updated_at"])
            assets.append(asset)
        return assets[: max(1, min(200, int(limit)))]

    def _load_children(
        self, conn: Any, order_ids: list[Any]
    ) -> dict[str, dict[Any, list[dict[str, Any]]]]:
        process = conn.execute(
            f"SELECT * FROM {_PROCESS_TABLE} "
            "WHERE order_id = ANY(%s) AND NOT is_deleted ORDER BY seq ASC",
            (list(order_ids),),
        ).fetchall()
        results = conn.execute(
            f"SELECT * FROM {_RESULT_TABLE} "
            "WHERE order_id = ANY(%s) AND NOT is_deleted ORDER BY seq ASC",
            (list(order_ids),),
        ).fetchall()
        by_order: dict[str, dict[Any, list[dict[str, Any]]]] = {
            "process": {},
            "result": {},
        }
        for row in process:
            by_order["process"].setdefault(row["order_id"], []).append(row)
        for row in results:
            by_order["result"].setdefault(row["order_id"], []).append(row)
        return by_order

    def _build_record(
        self,
        row: dict[str, Any],
        processes: list[dict[str, Any]],
        results: list[dict[str, Any]],
        *,
        include_artifact: bool = True,
    ) -> dict[str, Any]:
        order_ext = _as_dict(row.get("order_ext_json"))
        item_ext = _as_dict(row.get("item_ext_json"))
        box_task = order_ext.get("box_task") or item_ext.get("box_task")

        acceptance = None
        for record in processes:
            if record["op_id"] == BUILTIN_OP_ACCEPTANCE:
                acceptance = record
        acceptance_ext = (
            _as_dict(acceptance.get("process_ext_json")) if acceptance else {}
        )
        acceptance_status = None
        if acceptance is not None:
            if acceptance["op_status"] == "succeeded":
                acceptance_status = "accepted"
            elif acceptance["op_status"] == "rejected":
                acceptance_status = "rejected"

        action = current_action(row, processes, results)
        actions = []
        waiting_reason = None
        pending = None
        if action is not None and row["order_status"] != "running":
            actions.append(action.name)
            if action.name == "submit_decision":
                waiting_reason = "acceptance_decision"
                pending = order_ext["pending_external"]
            elif action.name == "confirm_order_version":
                waiting_reason = "version_check"
                pending = {
                    "kind": waiting_reason,
                    "reason": order_ext["version_check"].get("reason"),
                }
        detail = acceptance_ext.get("acceptance_detail") or []
        applicable = [rule for rule in detail if not rule.get("not_applicable")
                      and rule.get("outcome") != "not_applicable"]

        latest_by_op: dict[str, dict[str, Any]] = {}
        op_order: list[str] = []
        for record in processes:
            op_id = record["op_id"]
            if op_id.startswith("@"):
                continue
            if op_id not in latest_by_op:
                op_order.append(op_id)
            previous = latest_by_op.get(op_id)
            if previous is None or int(record["retry_count"]) >= int(previous["retry_count"]):
                latest_by_op[op_id] = record
        op_trace = [
            {
                "op_id": op_id,
                "status": latest_by_op[op_id]["op_status"],
                "error": latest_by_op[op_id]["error_msg"] or "",
                "error_kind": latest_by_op[op_id]["error_code"] or "",
                "started_at": _iso(latest_by_op[op_id]["started_at"]),
                "finished_at": _iso(latest_by_op[op_id]["finished_at"]),
            }
            for op_id in op_order
        ]

        failure = _as_dict(order_ext.get("failure"))
        if failure:
            error_kind = failure.get("code")
            error_reason = failure.get("message") or ""
        else:
            failed_records = [p for p in processes if p["op_status"] == "failed"]
            if failed_records:
                last_failed = failed_records[-1]
                error_kind = last_failed["error_code"] or "op_error"
                error_reason = last_failed["error_msg"] or ""
            elif acceptance is not None and (
                acceptance["error_code"] or acceptance["error_msg"]
            ):
                error_kind = acceptance["error_code"]
                error_reason = acceptance["error_msg"] or ""
            else:
                error_kind = None
                error_reason = ""

        artifact = None
        artifact_view = None
        artifact_results = [r for r in results if r["result_type"] == "artifact"]
        if artifact_results:
            latest_result = action.result if action and action.result else artifact_results[-1]
            if include_artifact:
                artifact = unpack_json_value(
                    latest_result["result_content"], self.artifact_store
                )
            result_ext = _as_dict(latest_result.get("result_ext_json"))
            artifact_view = result_ext.get("view")

        duration_ms = 0
        if row["order_started_at"] and row["order_finished_at"]:
            duration_ms = max(
                0,
                int(
                    (
                        row["order_finished_at"] - row["order_started_at"]
                    ).total_seconds()
                    * 1000
                ),
            )

        return {
            "order_id": str(row["order_id"]),
            "task_id": str(row["task_id"]),
            "task_item_id": str(row["task_item_id"]),
            "item_key": row["item_key"],
            "box_id": row["beebox_id"],
            "beebox_version": row["beebox_version"],
            "beeline_id": row["beeline_id"],
            "beeline_version": row["beeline_version"],
            "intent": box_task,
            "organization_id": row["organization_id"],
            "creator_type": row["creator_type"],
            "creator_id": row["creator_id"],
            "originator": row["biz_source"],
            "subject_ref": row["biz_id"],
            "subject_kind": row["biz_type"],
            "status": row["order_status"],
            "acceptance_status": acceptance_status,
            "rejection_class": acceptance_ext.get("rejection_class"),
            "rule_applied": None,
            "artifact": artifact,
            "artifact_truncated": False,
            "artifact_view": artifact_view,
            "observed": acceptance_ext.get("observed") or {},
            "acceptance_detail": detail,
            "acceptance_summary": {
                "applicable": len(applicable),
                "passed": sum(rule.get("passed") is True for rule in applicable),
            },
            "waiting_reason": waiting_reason,
            "allowed_actions": actions,
            "pending_external": pending,
            "policy_decision": acceptance_ext.get("policy_decision"),
            "human_decision": acceptance_ext.get("human_decision"),
            "error_kind": error_kind,
            "error_reason": error_reason,
            "op_trace": op_trace,
            "op_count": len(op_trace),
            "process_count": len(processes),
            "attempt_count": sum(
                1 for record in processes if not record["op_id"].startswith("@")
            ),
            "exception_count": sum(
                1 for record in processes if record["op_status"] == "failed"
            ),
            "started_at": _iso(row["order_started_at"]),
            "finished_at": _iso(row["order_finished_at"]),
            "created_at": _iso(row["order_created_at"]),
            "duration_ms": duration_ms,
        }

    # ------------------------------------------------------------------
    # 任务总览（任务 + 子项 + 履约单）
    # ------------------------------------------------------------------

    def list_tasks(self) -> list[dict[str, Any]]:
        """全部未删除任务及其子项、履约单（JSON 就绪）"""
        where, params = self.scope.predicate()
        with self.database.transaction() as conn:
            tasks = conn.execute(
                "SELECT task_id, task_type, biz_source, biz_type, biz_id, "
                "organization_id, creator_type, creator_id, "
                "task_name, task_content, task_status, task_ext_json, "
                "created_at, updated_at, finished_at "
                "FROM beeos_task t WHERE NOT is_deleted " + where +
                " ORDER BY created_at DESC, task_id DESC", params
            ).fetchall()
            if not tasks:
                return []
            task_ids = [task["task_id"] for task in tasks]
            items = conn.execute(
                "SELECT task_item_id, task_id, item_key, item_type, item_name, "
                "item_desc, pre_item, beebox_id, item_status, item_ext_json, "
                "created_at, updated_at, finished_at "
                "FROM beeos_task_item WHERE NOT is_deleted AND task_id = ANY(%s) "
                "ORDER BY created_at ASC, task_item_id ASC", (task_ids,)
            ).fetchall()
            orders = conn.execute(
                "SELECT order_id, task_item_id, task_id, beebox_id, "
                "beebox_version, beeline_id, beeline_version, order_status, "
                "order_ext_json, created_at, updated_at, started_at, finished_at "
                "FROM beeos_task_fulfillment_order WHERE NOT is_deleted AND task_id = ANY(%s) "
                "ORDER BY created_at ASC, order_id ASC", (task_ids,)
            ).fetchall()

        items_by_task: dict[Any, list[dict[str, Any]]] = {}
        item_key_by_id: dict[Any, str] = {}
        for item in items:
            item_ext = _as_dict(item.get("item_ext_json"))
            item_key_by_id[item["task_item_id"]] = item["item_key"]
            items_by_task.setdefault(item["task_id"], []).append(item)

        orders_by_task: dict[Any, list[dict[str, Any]]] = {}
        for order in orders:
            orders_by_task.setdefault(order["task_id"], []).append(order)

        def pre_item_keys(item: dict[str, Any]) -> list[str]:
            return [
                item_key_by_id.get(pid) or str(pid)
                for pid in (item.get("pre_item") or [])
            ]

        result: list[dict[str, Any]] = []
        for task in tasks:
            raw_items = [
                {
                    "task_item_id": str(item["task_item_id"]),
                    "item_key": item["item_key"],
                    "item_type": item["item_type"],
                    "item_name": item["item_name"],
                    "item_desc": item["item_desc"],
                    "pre_item": pre_item_keys(item),
                    "beebox_id": item["beebox_id"],
                    "item_status": item["item_status"],
                    "handoff": _as_dict(item.get("item_ext_json")).get("handoff"),
                    "created_at": _iso(item["created_at"]),
                    "updated_at": _iso(item["updated_at"]),
                    "finished_at": _iso(item["finished_at"]),
                }
                for item in items_by_task.get(task["task_id"], [])
            ]
            task_items = _order_items(raw_items)
            task_orders = [
                {
                    "order_id": str(order["order_id"]),
                    "task_item_id": str(order["task_item_id"]),
                    "beebox_id": order["beebox_id"],
                    "beebox_version": order["beebox_version"],
                    "beeline_id": order["beeline_id"],
                    "beeline_version": order["beeline_version"],
                    "order_status": order["order_status"],
                    "box_task": _as_dict(order.get("order_ext_json")).get("box_task"),
                    "created_at": _iso(order["created_at"]),
                    "started_at": _iso(order["started_at"]),
                    "finished_at": _iso(order["finished_at"]),
                }
                for order in orders_by_task.get(task["task_id"], [])
            ]
            result.append(
                {
                    "task_id": str(task["task_id"]),
                    "task_type": task["task_type"],
                    "organization_id": task["organization_id"],
                    "creator_type": task["creator_type"],
                    "creator_id": task["creator_id"],
                    "biz_source": task["biz_source"],
                    "biz_type": task["biz_type"],
                    "biz_id": task["biz_id"],
                    "task_name": task["task_name"],
                    "task_content": task["task_content"],
                    "task_status": task["task_status"],
                    "created_at": _iso(task["created_at"]),
                    "updated_at": _iso(task["updated_at"]),
                    "finished_at": _iso(task["finished_at"]),
                    "summary": task_summary(task, task_items, task_orders),
                    "items": task_items,
                    "orders": task_orders,
                }
            )
        return result
