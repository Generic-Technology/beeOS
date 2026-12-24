"""在读取子项、产出和对象存储之前限定可见任务。"""

from dataclasses import dataclass
from typing import Any, Literal

from runtime.persistence.repository import as_uuid


@dataclass(frozen=True)
class TaskScope:
    """None 表示显式允许全部，空集合表示不可见。任务图整体授权。"""

    boxes: frozenset[str] | None = None
    request_scope: str | None = None
    organization: str | None = None
    historical: bool = False
    legacy: bool = False

    def predicate(self) -> tuple[str, list[Any]]:
        # 所有查询都以 t 作为任务表别名。统一使用绑定参数。
        terms: list[str] = []
        args: list[Any] = []
        owner = "(t.task_ext_json->>'request_scope')"
        if self.organization is not None:
            # 显式归属优先。只有旧令牌可以按旧的作用域读取尚未补录组织的任务。
            test = "t.organization_id = %s"
            args.append(self.organization)
            if self.legacy:
                old = f"split_part({owner}, ':', 1) = %s"
                args.append(self.organization)
                if self.historical:
                    old = f"({old} OR {owner} IS NULL)"
                test = f"({test} OR (t.organization_id IS NULL AND {old}))"
            terms.append(test)
        if self.request_scope is not None:
            terms.append(f"{owner} = %s")
            args.append(self.request_scope)
        if self.boxes is not None:
            if not self.boxes:
                return " AND FALSE ", []
            terms.append("""NOT EXISTS (
                SELECT 1 FROM beeos_task_item restricted
                WHERE restricted.task_id = t.task_id
                  AND NOT (restricted.beebox_id = ANY(%s))
            )""")
            args.append(sorted(self.boxes))
        return "".join(f" AND {term} " for term in terms), args

    def contains(
        self, database, resource: Literal["task", "order", "item"], key: str
    ) -> bool:
        joins = {
            "task": ("", "t.task_id"),
            "order": (
                "JOIN beeos_task_fulfillment_order o ON o.task_id=t.task_id AND NOT o.is_deleted",
                "o.order_id",
            ),
            "item": (
                "JOIN beeos_task_item i ON i.task_id=t.task_id AND NOT i.is_deleted",
                "i.task_item_id",
            ),
        }
        join, column = joins[resource]
        try:
            identifier = as_uuid(key)
        except (TypeError, ValueError, AttributeError):
            return False
        where, args = self.predicate()
        with database.transaction() as conn:
            row = conn.execute(
                f"SELECT 1 FROM beeos_task t {join} WHERE NOT t.is_deleted AND {column} = %s {where}",
                [identifier, *args],
            ).fetchone()
        return row is not None
