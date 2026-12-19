"""runtime.persistence.statuses - 五张表的枚举与内置操作标识

对应 docs/runtime-persistence-model.md §3 的枚举定义（已定）。
SQL 侧的 CHECK 约束与这里的元组必须一致。
"""

from __future__ import annotations

BIZ_SOURCES: tuple[str, ...] = ("human", "agent", "system")

TASK_STATUSES: tuple[str, ...] = (
    "created",
    "decomposed",
    "fulfillment_in_progress",
    "fulfillment_paused",
    "fulfillment_completed",
    "fulfillment_failed",
    "evaluation_in_progress",
    "evaluation_completed",
    "evaluation_failed",
    "completed",
    "cancelled",
)
TASK_TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "cancelled"})

ITEM_STATUSES: tuple[str, ...] = (
    "completed",
    "pending",
    "in_progress",
    "waiting_external",
    "failed",
)

ORDER_STATUSES: tuple[str, ...] = (
    "pending",
    "running",
    "waiting_external",
    "completed",
    "rejected",
    "failed",
    "cancelled",
)
ORDER_ACTIVE_STATUSES: frozenset[str] = frozenset({"pending", "running", "waiting_external"})
ORDER_TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "rejected", "failed", "cancelled"})

OP_STATUSES: tuple[str, ...] = (
    "running",
    "succeeded",
    "failed",
    "skipped",
    "waiting",
    "rejected",
    "cancelled",
)
OP_OPEN_STATUSES: frozenset[str] = frozenset({"running", "waiting"})

RESULT_TYPES: tuple[str, ...] = ("artifact", "external_change")

BUILTIN_OP_FINALIZE = "@finalize_output"
BUILTIN_OP_ACCEPTANCE = "@acceptance"
BUILTIN_OP_DECISION = "@decision"
BUILTIN_OP_IDS: frozenset[str] = frozenset(
    {BUILTIN_OP_FINALIZE, BUILTIN_OP_ACCEPTANCE, BUILTIN_OP_DECISION}
)
