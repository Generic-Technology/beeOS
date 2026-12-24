"""runtime.persistence.repository - 履约记录与受理幂等关联的仓储层

字段、约束与状态枚举见 docs/runtime-persistence-model.md §3。

只做数据访问与事务内的一致性检查：
- 每次受控更新都带 `version` 乐观锁条件并递增版本；
- 状态更新必须显式声明允许的原状态（`from_statuses`）；
- 调用方可以传入 `conn` 把多个更新放进同一个事务；
- 时间一律存 UTC（`timestamptz`）。
"""

from __future__ import annotations

import uuid as uuid_module
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from runtime.persistence.database import Database
from runtime.persistence.errors import OrderNotFound, StateConflict
from runtime.persistence.statuses import (
    ITEM_STATUSES,
    OP_STATUSES,
    ORDER_STATUSES,
    ORDER_TERMINAL_STATUSES,
    RESULT_TYPES,
    TASK_STATUSES,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_uuid(value: Any) -> uuid_module.UUID:
    if isinstance(value, uuid_module.UUID):
        return value
    return uuid_module.UUID(str(value))


def _jsonb(value: Any) -> Optional[Jsonb]:
    return None if value is None else Jsonb(value)


_PROCESS_TABLE = "beeos_task_fulfillment_order_process_record"
_RESULT_TABLE = "beeos_task_fulfillment_order_result_record"
_ORDER_TABLE = "beeos_task_fulfillment_order"
_ITEM_TABLE = "beeos_task_item"
_TASK_TABLE = "beeos_task"


class RuntimeRepository:
    """任务 / 子项 / 履约单 / 过程记录 / 结果记录的读写入口"""

    def __init__(self, database: Database) -> None:
        self.database = database

    # ------------------------------------------------------------------
    # 连接 / 事务
    # ------------------------------------------------------------------

    @contextmanager
    def _conn(self, conn: Optional[Any] = None) -> Iterator[Any]:
        if conn is not None:
            yield conn
        else:
            with self.database.transaction() as c:
                yield c

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------

    def get_task(self, task_id: Any, *, conn: Optional[Any] = None) -> Optional[dict[str, Any]]:
        with self._conn(conn) as c:
            return c.execute(
                f"SELECT * FROM {_TASK_TABLE} WHERE task_id = %s", (as_uuid(task_id),)
            ).fetchone()

    def get_item(self, task_item_id: Any, *, conn: Optional[Any] = None) -> Optional[dict[str, Any]]:
        with self._conn(conn) as c:
            return c.execute(
                f"SELECT * FROM {_ITEM_TABLE} WHERE task_item_id = %s",
                (as_uuid(task_item_id),),
            ).fetchone()

    def get_order(self, order_id: Any, *, conn: Optional[Any] = None) -> Optional[dict[str, Any]]:
        with self._conn(conn) as c:
            return c.execute(
                f"SELECT * FROM {_ORDER_TABLE} WHERE order_id = %s", (as_uuid(order_id),)
            ).fetchone()

    def list_process_records(
        self, order_id: Any, *, conn: Optional[Any] = None
    ) -> list[dict[str, Any]]:
        with self._conn(conn) as c:
            return c.execute(
                f"SELECT * FROM {_PROCESS_TABLE} WHERE order_id = %s "
                "ORDER BY seq ASC",
                (as_uuid(order_id),),
            ).fetchall()

    def list_result_records(
        self, order_id: Any, *, conn: Optional[Any] = None
    ) -> list[dict[str, Any]]:
        with self._conn(conn) as c:
            return c.execute(
                f"SELECT * FROM {_RESULT_TABLE} WHERE order_id = %s "
                "ORDER BY seq ASC",
                (as_uuid(order_id),),
            ).fetchall()

    def list_orders_by_status(
        self, order_status: str, *, limit: Optional[int] = None, conn: Optional[Any] = None
    ) -> list[dict[str, Any]]:
        if order_status not in ORDER_STATUSES:
            raise ValueError(f"unknown order_status: {order_status!r}")
        sql = (
            f"SELECT * FROM {_ORDER_TABLE} "
            "WHERE order_status = %s AND NOT is_deleted ORDER BY created_at ASC, order_id ASC"
        )
        params: list[Any] = [order_status]
        if limit is not None:
            sql += " LIMIT %s"
            params.append(int(limit))
        with self._conn(conn) as c:
            return c.execute(sql, params).fetchall()

    def get_intake_bundle(
        self, task_id: Any, *, conn: Optional[Any] = None
    ) -> Optional[dict[str, Any]]:
        """单盒直投的受理查重返回：任务 + 首个子项 + 该子项最新一张履约单"""
        with self._conn(conn) as c:
            task = self.get_task(task_id, conn=c)
            if task is None:
                return None
            item = c.execute(
                f"SELECT * FROM {_ITEM_TABLE} WHERE task_id = %s AND NOT is_deleted "
                "ORDER BY created_at ASC, task_item_id ASC LIMIT 1",
                (task["task_id"],),
            ).fetchone()
            order = None
            if item is not None:
                order = c.execute(
                    f"SELECT * FROM {_ORDER_TABLE} WHERE task_item_id = %s AND NOT is_deleted "
                    "ORDER BY created_at DESC, order_id DESC LIMIT 1",
                    (item["task_item_id"],),
                ).fetchone()
            return {"task": task, "item": item, "order": order}

    def find_intake_bundle(
        self,
        biz_source: str,
        biz_type: str,
        biz_id: str,
        *,
        organization_id: str | None = None,
        conn: Optional[Any] = None,
    ) -> Optional[dict[str, Any]]:
        """按组织和业务唯一键 (biz_source, biz_type, biz_id) 找已受理任务（含逻辑删除）"""
        with self._conn(conn) as c:
            task = c.execute(
                f"SELECT * FROM {_TASK_TABLE} "
                "WHERE organization_id IS NOT DISTINCT FROM %s "
                "AND biz_source = %s AND biz_type = %s AND biz_id = %s",
                (organization_id, biz_source, biz_type, biz_id),
            ).fetchone()
            if task is None:
                return None
            return self.get_intake_bundle(task["task_id"], conn=c)

    def get_state(self, order_id: Any, *, conn: Optional[Any] = None) -> dict[str, Any]:
        """一张履约单的完整当前状态（任务、子项、履约单、过程记录、结果记录）"""
        with self._conn(conn) as c:
            order = self.get_order(order_id, conn=c)
            if order is None:
                raise OrderNotFound(f"找不到履约单：{order_id}")
            item = self.get_item(order["task_item_id"], conn=c)
            task = self.get_task(order["task_id"], conn=c)
            process = self.list_process_records(order["order_id"], conn=c)
            results = self.list_result_records(order["order_id"], conn=c)
        return {
            "task": task,
            "item": item,
            "order": order,
            "process_records": process,
            "result_records": results,
        }

    # ------------------------------------------------------------------
    # 受理：一次事务写入任务 + 子项 + 履约单
    # ------------------------------------------------------------------

    @staticmethod
    def _bind_request(conn: Any, key_digest: str | None, task_id: uuid_module.UUID) -> None:
        """首个事务认领幂等键。竞争失败且任务不同，回滚整个受理事务。"""
        if key_digest is None:
            return
        inserted = conn.execute(
            "INSERT INTO beeos_intake_request (key_digest, task_id) VALUES (%s, %s) "
            "ON CONFLICT (key_digest) DO NOTHING RETURNING task_id",
            (key_digest, task_id),
        ).fetchone()
        if inserted is None:
            # 独立语句可读到 ON CONFLICT 所等待的并发事务提交的行。
            existing = conn.execute(
                "SELECT task_id FROM beeos_intake_request WHERE key_digest = %s",
                (key_digest,),
            ).fetchone()
            if existing is None or existing["task_id"] != task_id:
                raise StateConflict("幂等键已绑定其他任务")

    def _replay_intake(
        self,
        conn: Any,
        existing: dict[str, Any],
        task: dict[str, Any],
        key_digest: str | None,
    ) -> dict[str, Any]:
        # 创建人不进入业务唯一索引。不同创建人提交同一申请号时必须冲突。
        if any(
            existing.get(k) != task.get(k)
            for k in ("organization_id", "creator_type", "creator_id")
        ):
            raise StateConflict("业务申请号或幂等键与既有请求冲突")
        requested = task.get("task_ext_json") or {}
        stored = existing.get("task_ext_json") or {}
        if requested.get("request_scope") or (isinstance(stored, dict) and stored.get("request_scope")):
            if (
                existing["is_deleted"]
                or not isinstance(stored, dict)
                or stored.get("request_scope") != requested.get("request_scope")
                or stored.get("request_hash") != requested["request_hash"]
            ):
                # 旧记录没有可验证的主体和摘要，不能由重新提交来推定归属。
                raise StateConflict("业务申请号或幂等键与既有请求冲突")
        tid = existing["task_id"]
        if key_digest is not None and existing["idempotency_key"] is None:
            # 和新建任务保持相同的加锁顺序，先写任务再绑定关联表，避免并发抢键时死锁。
            try:
                updated = conn.execute(
                    f"UPDATE {_TASK_TABLE} SET idempotency_key = %s "
                    "WHERE task_id = %s AND idempotency_key IS NULL RETURNING *",
                    (key_digest, tid),
                ).fetchone()
            except UniqueViolation as exc:
                if exc.diag.constraint_name != "uq_beeos_task_idempotency_key":
                    raise
                raise StateConflict("幂等键已绑定其他任务") from None
            existing = updated or self.get_task(tid, conn=conn)
        self._bind_request(conn, key_digest, tid)
        return {
            "created": False,
            "task": existing,
            "items": self.list_items_by_task(tid, conn=conn),
            "orders": self.list_orders_by_task(tid, conn=conn),
        }

    def replay_intake(
        self, task: dict[str, Any], key_digest: str | None, legacy_digest: str | None = None
    ) -> dict[str, Any] | None:
        """在解析当前盒子版本、写入对象存储之前查找已受理的外部请求。"""
        with self.database.transaction() as conn:
            existing = conn.execute(
                f"SELECT * FROM {_TASK_TABLE} "
                "WHERE organization_id IS NOT DISTINCT FROM %(organization_id)s "
                "AND ((biz_source = %(biz_source)s AND biz_type = %(biz_type)s AND biz_id = %(biz_id)s) "
                "OR idempotency_key IN (%(key)s, %(legacy)s) "
                "OR task_id IN (SELECT task_id FROM beeos_intake_request "
                "WHERE key_digest IN (%(key)s, %(legacy)s)))",
                {
                    "organization_id": task.get("organization_id"),
                    "biz_source": task["biz_source"],
                    "biz_type": task["biz_type"],
                    "biz_id": task["biz_id"],
                    "key": key_digest,
                    "legacy": legacy_digest,
                },
            ).fetchall()
            if not existing:
                return None
            if len(existing) != 1:
                raise StateConflict("幂等键已绑定其他任务")
            return self._replay_intake(conn, existing[0], task, key_digest)

    def accept_task(
        self,
        *,
        task: dict[str, Any],
        items: list[dict[str, Any]],
        orders: list[dict[str, Any]],
        key_digest: str | None = None,
        now: Optional[datetime] = None,
        conn: Optional[Any] = None,
    ) -> dict[str, Any]:
        """一次事务写入任务 + 全部子项 + 已就绪子项的履约单

        - `(biz_source, biz_type, biz_id)` 在组织内唯一：已存在（含并发受理）时
          仅补绑显式重试键，返回已有任务、全部子项与全部履约单的当前状态；
        - 新建时任务直接为 `decomposed`（跳过 `created`），子项 `pending`，
          随受理一起开出的履约单 `pending`，全部行在同一事务提交；
        - `items` 里的 `pre_item` 必须是**本次受理的子项 id**（调用方先分配 id）。
        """
        now = now or utcnow()
        task_id = as_uuid(task["task_id"])
        organization_id = task.get("organization_id")
        with self._conn(conn) as c:
            # 业务唯一键和请求幂等键都可能并发冲突。只有同一业务才能重投。
            inserted_task = c.execute(
                f"""
                INSERT INTO {_TASK_TABLE} (
                    task_id, task_type, biz_source, biz_type, biz_id, idempotency_key,
                    organization_id, creator_type, creator_id,
                    task_name, task_content, task_status, version,
                    task_ext_json, created_at, updated_at, finished_at, is_deleted
                ) VALUES (
                    %(task_id)s, %(task_type)s, %(biz_source)s, %(biz_type)s, %(biz_id)s, %(key_digest)s,
                    %(organization_id)s, %(creator_type)s, %(creator_id)s,
                    %(task_name)s, %(task_content)s, 'decomposed', 0,
                    %(task_ext_json)s, %(now)s, %(now)s, NULL, false
                )
                ON CONFLICT DO NOTHING
                RETURNING *
                """,
                {
                    "task_id": task_id,
                    "key_digest": key_digest,
                    "organization_id": organization_id,
                    "creator_type": task.get("creator_type"),
                    "creator_id": task.get("creator_id"),
                    "task_type": task["task_type"],
                    "biz_source": task["biz_source"],
                    "biz_type": task["biz_type"],
                    "biz_id": task["biz_id"],
                    "task_name": task["task_name"],
                    "task_content": task["task_content"],
                    "task_ext_json": _jsonb(task.get("task_ext_json")),
                    "now": now,
                },
            ).fetchone()
            if inserted_task is None:
                existing_task = c.execute(
                    f"SELECT * FROM {_TASK_TABLE} "
                    "WHERE organization_id IS NOT DISTINCT FROM %s "
                    "AND biz_source = %s AND biz_type = %s AND biz_id = %s",
                    (organization_id, task["biz_source"], task["biz_type"], task["biz_id"]),
                ).fetchone()
                if existing_task is None:
                    raise StateConflict("业务申请号或幂等键与既有请求冲突")
                return self._replay_intake(c, existing_task, task, key_digest)

            self._bind_request(c, key_digest, task_id)
            item_rows: list[dict[str, Any]] = []
            for item in items:
                item_rows.append(
                    c.execute(
                        f"""
                        INSERT INTO {_ITEM_TABLE} (
                            task_item_id, task_id, item_key, item_type, item_name, item_desc,
                            pre_item, beebox_id, input, expected_result, item_status, version,
                            item_ext_json, created_at, updated_at, finished_at, is_deleted
                        ) VALUES (
                            %(task_item_id)s, %(task_id)s, %(item_key)s, %(item_type)s,
                            %(item_name)s, %(item_desc)s, %(pre_item)s::uuid[], %(beebox_id)s,
                            %(input)s, %(expected_result)s, 'pending', 0, %(item_ext_json)s,
                            %(now)s, %(now)s, NULL, false
                        )
                        RETURNING *
                        """,
                        {
                            "task_item_id": as_uuid(item["task_item_id"]),
                            "task_id": task_id,
                            "item_key": item["item_key"],
                            "item_type": item["item_type"],
                            "item_name": item["item_name"],
                            "item_desc": item.get("item_desc"),
                            "pre_item": [as_uuid(v) for v in (item.get("pre_item") or [])],
                            "beebox_id": item["beebox_id"],
                            "input": _jsonb(item.get("input")),
                            "expected_result": _jsonb(item.get("expected_result")),
                            "item_ext_json": _jsonb(item.get("item_ext_json")),
                            "now": now,
                        },
                    ).fetchone()
                )

            order_rows: list[dict[str, Any]] = []
            for order in orders:
                order_rows.append(
                    c.execute(
                        f"""
                        INSERT INTO {_ORDER_TABLE} (
                            order_id, task_item_id, task_id, beebox_id, beebox_version,
                            beeline_id, beeline_version, order_status, version,
                            order_ext_json, created_at, updated_at, started_at, finished_at, is_deleted
                        ) VALUES (
                            %(order_id)s, %(task_item_id)s, %(task_id)s, %(beebox_id)s,
                            %(beebox_version)s, %(beeline_id)s, %(beeline_version)s, 'pending', 0,
                            %(order_ext_json)s, %(now)s, %(now)s, NULL, NULL, false
                        )
                        RETURNING *
                        """,
                        {
                            "order_id": as_uuid(order["order_id"]),
                            "task_item_id": as_uuid(order["task_item_id"]),
                            "task_id": task_id,
                            "beebox_id": order["beebox_id"],
                            "beebox_version": int(order["beebox_version"]),
                            "beeline_id": order["beeline_id"],
                            "beeline_version": int(order["beeline_version"]),
                            "order_ext_json": _jsonb(order.get("order_ext_json")),
                            "now": now,
                        },
                    ).fetchone()
                )

            return {
                "created": True,
                "task": inserted_task,
                "items": item_rows,
                "orders": order_rows,
            }

    def accept_direct(
        self,
        *,
        task: dict[str, Any],
        item: dict[str, Any],
        order: dict[str, Any],
        now: Optional[datetime] = None,
        conn: Optional[Any] = None,
    ) -> dict[str, Any]:
        """单盒直投受理：任务 + 唯一子项 + 一张履约单，同事务提交

        返回 `{created, task, item, order}`；重投时按组织和业务唯一键返回已有单据
        （已有任务可能被拆成多个子项，这里仍返回首个子项与该子项最新一张履约单）。
        """
        order = {**order, "task_item_id": order.get("task_item_id", item["task_item_id"])}
        result = self.accept_task(
            task=task, items=[item], orders=[order], now=now, conn=conn
        )
        if result["created"]:
            return {
                "created": True,
                "task": result["task"],
                "item": result["items"][0],
                "order": result["orders"][0],
            }
        bundle = self.get_intake_bundle(result["task"]["task_id"], conn=conn)
        return {"created": False, **bundle}

    # ------------------------------------------------------------------
    # 受控更新（乐观锁 + 允许的原状态）
    # ------------------------------------------------------------------

    def update_order_status(
        self,
        order_id: Any,
        *,
        expected_version: int,
        from_statuses: tuple[str, ...] | list[str],
        to_status: str,
        now: Optional[datetime] = None,
        started_at: Optional[datetime] = None,
        ext_patch: Optional[dict[str, Any]] = None,
        conn: Optional[Any] = None,
    ) -> dict[str, Any]:
        if to_status not in ORDER_STATUSES:
            raise ValueError(f"unknown order_status: {to_status!r}")
        now = now or utcnow()
        finished_at = now if to_status in ORDER_TERMINAL_STATUSES else None
        oid = as_uuid(order_id)
        with self._conn(conn) as c:
            row = c.execute(
                f"""
                UPDATE {_ORDER_TABLE}
                   SET order_status = %(to)s,
                       version = version + 1,
                       updated_at = %(now)s,
                       started_at = COALESCE(started_at, %(started_at)s),
                       finished_at = %(finished_at)s,
                       order_ext_json = CASE WHEN %(has_patch)s
                           THEN COALESCE(order_ext_json, '{{}}'::jsonb) || %(patch)s
                           ELSE order_ext_json END
                 WHERE order_id = %(order_id)s
                   AND version = %(expected_version)s
                   AND order_status = ANY(%(from_statuses)s::text[])
                   AND NOT is_deleted
                RETURNING *
                """,
                {
                    "to": to_status,
                    "now": now,
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "has_patch": ext_patch is not None,
                    "patch": Jsonb(ext_patch or {}),
                    "order_id": oid,
                    "expected_version": int(expected_version),
                    "from_statuses": list(from_statuses),
                },
            ).fetchone()
            if row is None:
                current = c.execute(
                    f"SELECT order_id, order_status, version FROM {_ORDER_TABLE} WHERE order_id = %s",
                    (oid,),
                ).fetchone()
                if current is None:
                    raise OrderNotFound(f"找不到履约单：{order_id}")
                raise StateConflict(
                    f"履约单 {order_id} 更新冲突：期望 version={expected_version}、"
                    f"状态在 {list(from_statuses)}，实际 version={current['version']}、"
                    f"状态 {current['order_status']}"
                )
            return row

    def update_item_status(
        self,
        task_item_id: Any,
        *,
        expected_version: int,
        from_statuses: tuple[str, ...] | list[str],
        to_status: str,
        now: Optional[datetime] = None,
        conn: Optional[Any] = None,
    ) -> dict[str, Any]:
        if to_status not in ITEM_STATUSES:
            raise ValueError(f"unknown item_status: {to_status!r}")
        now = now or utcnow()
        item_id = as_uuid(task_item_id)
        with self._conn(conn) as c:
            row = c.execute(
                f"""
                UPDATE {_ITEM_TABLE}
                   SET item_status = %(to)s,
                       version = version + 1,
                       updated_at = %(now)s,
                       finished_at = CASE WHEN %(to)s = 'completed' THEN %(now)s ELSE NULL END
                 WHERE task_item_id = %(item_id)s
                   AND version = %(expected_version)s
                   AND item_status = ANY(%(from_statuses)s::text[])
                   AND NOT is_deleted
                RETURNING *
                """,
                {
                    "to": to_status,
                    "now": now,
                    "item_id": item_id,
                    "expected_version": int(expected_version),
                    "from_statuses": list(from_statuses),
                },
            ).fetchone()
            if row is None:
                current = c.execute(
                    f"SELECT task_item_id, item_status, version FROM {_ITEM_TABLE} WHERE task_item_id = %s",
                    (item_id,),
                ).fetchone()
                if current is None:
                    raise StateConflict(f"找不到任务子项：{task_item_id}")
                raise StateConflict(
                    f"任务子项 {task_item_id} 更新冲突：期望 version={expected_version}、"
                    f"状态在 {list(from_statuses)}，实际 version={current['version']}、"
                    f"状态 {current['item_status']}"
                )
            return row

    def update_task_status(
        self,
        task_id: Any,
        *,
        expected_version: int,
        from_statuses: tuple[str, ...] | list[str],
        to_status: str,
        now: Optional[datetime] = None,
        ext_patch: Optional[dict[str, Any]] = None,
        conn: Optional[Any] = None,
    ) -> dict[str, Any]:
        if to_status not in TASK_STATUSES:
            raise ValueError(f"unknown task_status: {to_status!r}")
        now = now or utcnow()
        tid = as_uuid(task_id)
        with self._conn(conn) as c:
            row = c.execute(
                f"""
                UPDATE {_TASK_TABLE}
                   SET task_status = %(to)s,
                       version = version + 1,
                       updated_at = %(now)s,
                       finished_at = CASE WHEN %(to)s IN ('completed', 'cancelled')
                                          THEN %(now)s ELSE NULL END,
                       task_ext_json = CASE WHEN %(has_patch)s
                           THEN COALESCE(task_ext_json, '{{}}'::jsonb) || %(patch)s
                           ELSE task_ext_json END
                 WHERE task_id = %(task_id)s
                   AND version = %(expected_version)s
                   AND task_status = ANY(%(from_statuses)s::text[])
                   AND NOT is_deleted
                RETURNING *
                """,
                {
                    "to": to_status,
                    "now": now,
                    "has_patch": ext_patch is not None,
                    "patch": Jsonb(ext_patch or {}),
                    "task_id": tid,
                    "expected_version": int(expected_version),
                    "from_statuses": list(from_statuses),
                },
            ).fetchone()
            if row is None:
                current = c.execute(
                    f"SELECT task_id, task_status, version FROM {_TASK_TABLE} WHERE task_id = %s",
                    (tid,),
                ).fetchone()
                if current is None:
                    raise StateConflict(f"找不到任务：{task_id}")
                raise StateConflict(
                    f"任务 {task_id} 更新冲突：期望 version={expected_version}、"
                    f"状态在 {list(from_statuses)}，实际 version={current['version']}、"
                    f"状态 {current['task_status']}"
                )
            return row

    # ------------------------------------------------------------------
    # 过程记录（一行 = 一次 op 尝试）
    # ------------------------------------------------------------------

    def start_process_record(
        self,
        order_id: Any,
        op_id: str,
        *,
        input: Any = None,
        expected_result: Any = None,
        retry_count: Optional[int] = None,
        started_at: Optional[datetime] = None,
        ext_json: Optional[dict[str, Any]] = None,
        now: Optional[datetime] = None,
        conn: Optional[Any] = None,
    ) -> dict[str, Any]:
        """插入一次 op 尝试（`op_status=running`，`finished_at` 为空）"""
        oid = as_uuid(order_id)
        now = now or utcnow()
        started = started_at or now
        with self._conn(conn) as c:
            if retry_count is None:
                row = c.execute(
                    f"SELECT COALESCE(MAX(retry_count) + 1, 0) AS next_retry "
                    f"FROM {_PROCESS_TABLE} WHERE order_id = %s AND op_id = %s",
                    (oid, op_id),
                ).fetchone()
                retry_count = int(row["next_retry"])
            return c.execute(
                f"""
                INSERT INTO {_PROCESS_TABLE} (
                    process_record_id, order_id, op_id, retry_count, op_status,
                    input, expected_result, error_code, error_msg,
                    started_at, finished_at, process_ext_json,
                    created_at, updated_at, is_deleted
                ) VALUES (
                    %(rid)s, %(order_id)s, %(op_id)s, %(retry_count)s, 'running',
                    %(input)s, %(expected_result)s, NULL, NULL,
                    %(started_at)s, NULL, %(ext_json)s,
                    %(now)s, %(now)s, false
                )
                RETURNING *
                """,
                {
                    "rid": uuid_module.uuid4(),
                    "order_id": oid,
                    "op_id": op_id,
                    "retry_count": int(retry_count),
                    "input": _jsonb(input),
                    "expected_result": _jsonb(expected_result),
                    "started_at": started,
                    "ext_json": _jsonb(ext_json),
                    "now": now,
                },
            ).fetchone()

    def finish_process_record(
        self,
        process_record_id: Any,
        *,
        status: str,
        finished_at: Optional[datetime] = None,
        error_code: Optional[str] = None,
        error_msg: Optional[str] = None,
        ext_patch: Optional[dict[str, Any]] = None,
        allowed_from: tuple[str, ...] | list[str] = ("running", "waiting"),
        conn: Optional[Any] = None,
    ) -> dict[str, Any]:
        """收口一次 op 尝试；终态记录不再修改（只允许从仍未收口的状态进入）"""
        if status not in OP_STATUSES or status == "running":
            raise ValueError(f"不能把过程记录收口为 {status!r}")
        at = finished_at or utcnow()
        rid = as_uuid(process_record_id)
        with self._conn(conn) as c:
            row = c.execute(
                f"""
                UPDATE {_PROCESS_TABLE}
                   SET op_status = %(status)s,
                       finished_at = %(at)s,
                       error_code = %(error_code)s,
                       error_msg = %(error_msg)s,
                       process_ext_json = CASE WHEN %(has_patch)s
                           THEN COALESCE(process_ext_json, '{{}}'::jsonb) || %(patch)s
                           ELSE process_ext_json END,
                       updated_at = %(at)s
                 WHERE process_record_id = %(rid)s
                   AND op_status = ANY(%(allowed_from)s::text[])
                RETURNING *
                """,
                {
                    "status": status,
                    "at": at,
                    "error_code": error_code,
                    "error_msg": error_msg,
                    "has_patch": ext_patch is not None,
                    "patch": Jsonb(ext_patch or {}),
                    "rid": rid,
                    "allowed_from": list(allowed_from),
                },
            ).fetchone()
            if row is None:
                current = c.execute(
                    f"SELECT process_record_id, op_status FROM {_PROCESS_TABLE} WHERE process_record_id = %s",
                    (rid,),
                ).fetchone()
                if current is None:
                    raise StateConflict(f"找不到过程记录：{process_record_id}")
                raise StateConflict(
                    f"过程记录 {process_record_id} 当前状态 {current['op_status']} "
                    f"不在允许收口的集合 {list(allowed_from)} 中"
                )
            return row

    def interrupt_running_records(
        self, order_id: Any, *, at: Optional[datetime] = None, conn: Optional[Any] = None
    ) -> list[dict[str, Any]]:
        """接管时把遗留的 running 过程记录置为 failed（error_code=interrupted）"""
        at = at or utcnow()
        with self._conn(conn) as c:
            return c.execute(
                f"""
                UPDATE {_PROCESS_TABLE}
                   SET op_status = 'failed',
                       error_code = 'interrupted',
                       error_msg = %(msg)s,
                       finished_at = %(at)s,
                       updated_at = %(at)s
                 WHERE order_id = %(order_id)s AND op_status = 'running'
                RETURNING *
                """,
                {
                    "msg": "执行者退出，接管时把遗留尝试置为中断",
                    "at": at,
                    "order_id": as_uuid(order_id),
                },
            ).fetchall()

    def close_waiting_process_record(
        self,
        order_id: Any,
        *,
        op_id: str,
        status: str,
        finished_at: Optional[datetime] = None,
        ext_patch: Optional[dict[str, Any]] = None,
        conn: Optional[Any] = None,
    ) -> Optional[dict[str, Any]]:
        """收口该履约单最近一条 waiting 的过程记录（人工判定接回时用）"""
        oid = as_uuid(order_id)
        with self._conn(conn) as c:
            row = c.execute(
                f"SELECT process_record_id FROM {_PROCESS_TABLE} "
                "WHERE order_id = %s AND op_id = %s AND op_status = 'waiting' AND NOT is_deleted "
                "ORDER BY seq DESC LIMIT 1 FOR UPDATE",
                (oid, op_id),
            ).fetchone()
            if row is None:
                return None
            return self.finish_process_record(
                row["process_record_id"],
                status=status,
                finished_at=finished_at,
                ext_patch=ext_patch,
                allowed_from=("waiting",),
                conn=c,
            )

    # ------------------------------------------------------------------
    # 结果记录（按事实发生追加）
    # ------------------------------------------------------------------

    def append_result_record(
        self,
        order_id: Any,
        process_record_id: Any,
        *,
        result_type: str,
        result_key: str,
        result_content: Any,
        ext_json: Optional[dict[str, Any]] = None,
        created_at: Optional[datetime] = None,
        conn: Optional[Any] = None,
    ) -> dict[str, Any]:
        if result_type not in RESULT_TYPES:
            raise ValueError(f"unknown result_type: {result_type!r}")
        at = created_at or utcnow()
        with self._conn(conn) as c:
            return c.execute(
                f"""
                INSERT INTO {_RESULT_TABLE} (
                    result_record_id, order_id, process_record_id, result_type,
                    result_key, result_content, result_ext_json,
                    created_at, updated_at, is_deleted
                ) VALUES (
                    %(rid)s, %(order_id)s, %(process_record_id)s, %(result_type)s,
                    %(result_key)s, %(result_content)s, %(ext_json)s,
                    %(at)s, %(at)s, false
                )
                RETURNING *
                """,
                {
                    "rid": uuid_module.uuid4(),
                    "order_id": as_uuid(order_id),
                    "process_record_id": as_uuid(process_record_id),
                    "result_type": result_type,
                    "result_key": result_key,
                    "result_content": Jsonb(result_content),
                    "ext_json": _jsonb(ext_json),
                    "at": at,
                },
            ).fetchone()

    # ------------------------------------------------------------------
    # 任务 / 子项 / 履约单查询与补充受控更新
    # ------------------------------------------------------------------

    def list_items_by_task(
        self, task_id: Any, *, conn: Optional[Any] = None
    ) -> list[dict[str, Any]]:
        with self._conn(conn) as c:
            return c.execute(
                f"SELECT * FROM {_ITEM_TABLE} WHERE task_id = %s AND NOT is_deleted "
                "ORDER BY created_at ASC, task_item_id ASC",
                (as_uuid(task_id),),
            ).fetchall()

    def list_orders_by_task(
        self, task_id: Any, *, conn: Optional[Any] = None
    ) -> list[dict[str, Any]]:
        with self._conn(conn) as c:
            return c.execute(
                f"SELECT * FROM {_ORDER_TABLE} WHERE task_id = %s AND NOT is_deleted "
                "ORDER BY created_at ASC, order_id ASC",
                (as_uuid(task_id),),
            ).fetchall()

    def list_orders_by_item(
        self, task_item_id: Any, *, conn: Optional[Any] = None
    ) -> list[dict[str, Any]]:
        with self._conn(conn) as c:
            return c.execute(
                f"SELECT * FROM {_ORDER_TABLE} WHERE task_item_id = %s AND NOT is_deleted "
                "ORDER BY created_at ASC, order_id ASC",
                (as_uuid(task_item_id),),
            ).fetchall()

    def get_active_order_for_item(
        self, task_item_id: Any, *, conn: Optional[Any] = None
    ) -> Optional[dict[str, Any]]:
        """该子项当前唯一的活跃履约单（部分唯一索引保证至多一张）"""
        with self._conn(conn) as c:
            return c.execute(
                f"SELECT * FROM {_ORDER_TABLE} "
                "WHERE task_item_id = %s AND NOT is_deleted "
                "AND order_status IN ('pending', 'running', 'waiting_external') "
                "ORDER BY created_at ASC LIMIT 1",
                (as_uuid(task_item_id),),
            ).fetchone()

    def get_task_detail(
        self, task_id: Any, *, conn: Optional[Any] = None
    ) -> Optional[dict[str, Any]]:
        """一个任务的完整明细：任务 + 全部子项 + 全部履约单"""
        with self._conn(conn) as c:
            task = self.get_task(task_id, conn=c)
            if task is None:
                return None
            items = self.list_items_by_task(task_id, conn=c)
            orders = self.list_orders_by_task(task_id, conn=c)
        return {"task": task, "items": items, "orders": orders}

    def insert_order(
        self, order: dict[str, Any], *, now: Optional[datetime] = None, conn: Optional[Any] = None
    ) -> dict[str, Any]:
        """插入一张新的履约单（用于同一子项的重新履约开单）"""
        now = now or utcnow()
        with self._conn(conn) as c:
            return c.execute(
                f"""
                INSERT INTO {_ORDER_TABLE} (
                    order_id, task_item_id, task_id, beebox_id, beebox_version,
                    beeline_id, beeline_version, order_status, version,
                    order_ext_json, created_at, updated_at, started_at, finished_at, is_deleted
                ) VALUES (
                    %(order_id)s, %(task_item_id)s, %(task_id)s, %(beebox_id)s, %(beebox_version)s,
                    %(beeline_id)s, %(beeline_version)s, 'pending', 0,
                    %(order_ext_json)s, %(now)s, %(now)s, NULL, NULL, false
                )
                RETURNING *
                """,
                {
                    "order_id": as_uuid(order["order_id"]),
                    "task_item_id": as_uuid(order["task_item_id"]),
                    "task_id": as_uuid(order["task_id"]),
                    "beebox_id": order["beebox_id"],
                    "beebox_version": int(order["beebox_version"]),
                    "beeline_id": order["beeline_id"],
                    "beeline_version": int(order["beeline_version"]),
                    "order_ext_json": _jsonb(order.get("order_ext_json")),
                    "now": now,
                },
            ).fetchone()

    def update_order_versions(
        self,
        order_id: Any,
        *,
        expected_version: int,
        beebox_version: int,
        beeline_id: str,
        beeline_version: int,
        to_status: str = "pending",
        ext_patch: Optional[dict[str, Any]] = None,
        now: Optional[datetime] = None,
        conn: Optional[Any] = None,
    ) -> dict[str, Any]:
        """人工确认版本核对后：更新锁定的版本并让履约单回到待执行"""
        if to_status not in ORDER_STATUSES:
            raise ValueError(f"unknown order_status: {to_status!r}")
        if to_status in ORDER_TERMINAL_STATUSES:
            raise ValueError("update_order_versions 不能直接进入终态")
        now = now or utcnow()
        oid = as_uuid(order_id)
        with self._conn(conn) as c:
            row = c.execute(
                f"""
                UPDATE {_ORDER_TABLE}
                   SET beebox_version = %(beebox_version)s,
                       beeline_id = %(beeline_id)s,
                       beeline_version = %(beeline_version)s,
                       order_status = %(to)s,
                       version = version + 1,
                       updated_at = %(now)s,
                       finished_at = NULL,
                       order_ext_json = CASE WHEN %(has_patch)s
                           THEN COALESCE(order_ext_json, '{{}}'::jsonb) || %(patch)s
                           ELSE order_ext_json END
                 WHERE order_id = %(order_id)s
                   AND version = %(expected_version)s
                   AND order_status = 'waiting_external'
                   AND NOT is_deleted
                RETURNING *
                """,
                {
                    "beebox_version": int(beebox_version),
                    "beeline_id": beeline_id,
                    "beeline_version": int(beeline_version),
                    "to": to_status,
                    "now": now,
                    "has_patch": ext_patch is not None,
                    "patch": Jsonb(ext_patch or {}),
                    "order_id": oid,
                    "expected_version": int(expected_version),
                },
            ).fetchone()
            if row is None:
                current = c.execute(
                    f"SELECT order_id, order_status, version FROM {_ORDER_TABLE} WHERE order_id = %s",
                    (oid,),
                ).fetchone()
                if current is None:
                    raise OrderNotFound(f"找不到履约单：{order_id}")
                raise StateConflict(
                    f"履约单 {order_id} 版本核对确认冲突：期望 version={expected_version}、"
                    f"状态 waiting_external，实际 version={current['version']}、"
                    f"状态 {current['order_status']}"
                )
            return row

    def cancel_open_process_records_for_task(
        self,
        task_id: Any,
        *,
        at: Optional[datetime] = None,
        error_msg: Optional[str] = None,
        conn: Optional[Any] = None,
    ) -> list[dict[str, Any]]:
        """任务取消时把该任务下所有未收口的过程记录置为 cancelled"""
        at = at or utcnow()
        with self._conn(conn) as c:
            return c.execute(
                f"""
                UPDATE {_PROCESS_TABLE} p
                   SET op_status = 'cancelled',
                       error_code = 'task_cancelled',
                       error_msg = %(error_msg)s,
                       finished_at = %(at)s,
                       updated_at = %(at)s
                  FROM {_ORDER_TABLE} o
                 WHERE p.order_id = o.order_id
                   AND o.task_id = %(task_id)s
                   AND p.op_status IN ('running', 'waiting')
                RETURNING p.*
                """,
                {
                    "at": at,
                    "error_msg": error_msg or "任务已取消",
                    "task_id": as_uuid(task_id),
                },
            ).fetchall()
