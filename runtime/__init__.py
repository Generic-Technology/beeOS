"""BeeOS 运行时。履约单由数据库持久化，执行上下文仅在进程内使用。"""

from runtime.execution.context import (
    ALLOWED_TRANSITIONS,
    AcceptanceEvaluation,
    AcceptanceStatus,
    EventLog,
    EventLogEntry,
    OperationRecord,
    ExecutionContext,
    ExecutionStatus,
    create_execution_context,
)
from runtime.execution.executor import BeelineExecutor
from runtime.execution.runner import HandlerRunner
from runtime.acceptance.evaluator import evaluate_acceptance
from runtime.plugins.engine import EXTENSION_ESCALATE

# **导入即登记**：`runtime/plugins/queen.py` 在被 import 时登记「升级决策」这个插件类型
# 和它的实现。盒子在 import 时就装配，所以登记必须早于装配——
# 否则盒子的插件声明会撞上「类型没登记」。
from runtime.plugins.queen import QUEEN_ESCALATION_IMPL, QUEEN_ESCALATION_PLUGIN

__all__ = [
    # execution
    "ALLOWED_TRANSITIONS",
    "AcceptanceEvaluation",
    "AcceptanceStatus",
    "EventLog",
    "EventLogEntry",
    "OperationRecord",
    "ExecutionContext",
    "ExecutionStatus",
    "create_execution_context",
    # executor
    "BeelineExecutor",
    # runner
    "HandlerRunner",
    # acceptance
    "evaluate_acceptance",
    # plugins
    "EXTENSION_ESCALATE",
    "QUEEN_ESCALATION_PLUGIN",
    "QUEEN_ESCALATION_IMPL",
]
