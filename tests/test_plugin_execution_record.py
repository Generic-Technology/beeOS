"""tests.test_plugin_execution_record - 插件的**执行事实**记进 execution

**为什么要有这一批**：插件的**声明**早就落盘了
（`Operation.plugins` 随作业路线走），但**执行**一条痕迹都没有——
读者在记录里看不到「这一跳上那个闸到底跑了没有、跑成没跑成」。

旧 JSONL 路径已删除；PostgreSQL 五张表不记录插件轨迹——读模型记录里
**没有 `plugin_trace` 键**（`has_plugin_trace` 恒为 False，「未记录」不是「没跑」）。
执行事实留在 `ExecutionContext.plugin_trace`（运行期对象）：

- 按 `op_id` 归属；`op_id = None` 表示盒级插件（不在任何一跳上）；
- **三态**：`completed`（跑成了）/ `rejected`（闸说不行）/ `failed`（闸自己坏了）。

**为什么 `rejected` 和 `failed` 必须分开**：「闸说不行」是**机制在正常工作**，
「闸崩了」是**机制坏了**——两者的处置完全不同（前者改业务，后者查代码）。
合成一个 `failed`，读的人只能靠猜。
"""

from __future__ import annotations

from core.beeline_models import Bee, Beeline, NextRef, Operation
from core.plugins import (
    PluginBinding,
    PluginContext,
    PluginType,
    register_implementation,
    register_plugin_type,
)
from runtime.execution.executor import BeelineExecutor
from runtime.execution.context import ExecutionContext, ExecutionStatus, create_execution_context
from runtime.plugins.engine import (
    EXTENSION_ESCALATE,
    EXTENSION_OP_AFTER,
    EXTENSION_OP_BEFORE,
    record_plugin_execution,
)
from runtime.execution.runner import HandlerRunner
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)


# ============================================================
# 工具：一只最小的盒子 + 一套 op 级钩子
# ============================================================


def _beeline(*, plugins=None) -> Beeline:
    """两只跳的最小盒子；`plugins` 挂在**第一跳**上"""
    return Beeline(
        id="b_rec", version=1, description="插件执行事实用",
        operations=[
            Operation(
                op_id="op1", type="w", input_from="external",
                input="s_in", output="s_out",
                next=[NextRef(op_id="op2")], bee=Bee(type="t"),
                plugins=list(plugins or []),
            ),
            Operation(
                op_id="op2", type="w", input_from="op1",
                input="s_out", output="s_out",
                next=[], bee=Bee(type="t"),
            ),
        ],
    )


def _binding(point_id: str, plugin_id: str = "gate") -> PluginBinding:
    """**编译后的绑定**（运行时认的是这个，不是 `PluginSpec`）"""
    return PluginBinding(
        id=plugin_id,
        extension_point=point_id,
        params={},
        implementation_key="gate.impl",
    )


def _execution():
    return create_execution_context("t", "i", "c", "r", "b_rec", 1, "rt", "in")


def _context(*, impl) -> PluginContext:
    """登记一个插件类型 + 实现，返回冻结的上下文

    **不重登记扩展点**：runtime 那三个钩子在 import 时就登记好了
    （视图键、返回契约、粒度都是**真契约**），
    这里另写一份就等于造了第二个口径。
    """
    from core import plugins as plugins_mod

    saved_types = dict(plugins_mod.PLUGIN_TYPES)
    saved_impls = dict(plugins_mod.IMPLEMENTATIONS)
    try:
        register_plugin_type(
            PluginType(
                id="gate",
                allowed_hosts=("op",),
                extension_points=(EXTENSION_OP_BEFORE, EXTENSION_OP_AFTER),
                implementation_key="gate.impl",
            )
        )
        register_implementation("gate.impl", impl)
        return plugins_mod.freeze_plugin_context()
    finally:
        plugins_mod.PLUGIN_TYPES.clear()
        plugins_mod.PLUGIN_TYPES.update(saved_types)
        plugins_mod.IMPLEMENTATIONS.clear()
        plugins_mod.IMPLEMENTATIONS.update(saved_impls)


def _run(*, impl, plugins=None) -> ExecutionContext:
    """跑一次履约，返回 execution（执行事实挂在 `execution.plugin_trace` 上）"""
    ctx = _context(impl=impl)
    runner = HandlerRunner({"w": lambda payload: {"ok": True}}, owner="t")
    execution = _execution()
    BeelineExecutor(runner, plugin_context=ctx).execute(
        execution,
        _beeline(plugins=plugins),
        {"x": 1},
    )
    return execution


# ============================================================
# 一、跑过的插件要留痕
# ============================================================


class TestThePluginThatRanLeavesAFact:
    def test_a_plugin_that_ran_is_recorded(self):
        """跑过的插件要在 execution 上看得见（跑成没跑成、调了几次）"""
        execution = _run(
            impl=lambda view, params: None,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert len(execution.plugin_trace) == 1, execution.plugin_trace
        fact = execution.plugin_trace[0]
        assert fact.id == "gate"
        assert fact.extension_point == EXTENSION_OP_BEFORE
        assert fact.status == "completed"
        assert fact.calls == 1
        assert fact.op_id == "op1"

    def test_the_fact_carries_the_hop_it_happened_on(self):
        """插件事实带着**它发生在哪一跳**（`op_id`）"""
        execution = _run(
            impl=lambda view, params: None,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert len(execution.plugin_trace) == 1, execution.plugin_trace
        fact = execution.plugin_trace[0]
        assert fact.id == "gate"
        assert fact.status == "completed"
        assert fact.op_id == "op1"

    def test_a_gate_that_blocks_the_hop_does_not_lose_its_fact(self):
        """**准入闸拦下的那一跳没有 op 记录** —— 事实不能跟着一起丢

        要是把插件事实内嵌在 op_trace 每一项里：
        闸拦下这一跳 → 这一跳压根没开始 → 没有 op 记录 →
        「闸说不行」**跟着一起没了**——**恰恰是闸干活的证据没了**。
        所以事实单独挂在 execution 上，靠 `op_id` 说清它属于哪一跳。
        """
        def refuse(view, params):
            return {"problems": ["输入不合法"]}

        execution = _run(
            impl=refuse,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        # 这一跳确实没有 op 记录
        assert "op1" not in execution.operations, execution.operations
        # **但事实还在**
        assert len(execution.plugin_trace) == 1, execution.plugin_trace
        fact = execution.plugin_trace[0]
        assert fact.status == "rejected", fact
        assert fact.op_id == "op1", fact

    def test_the_same_plugin_called_many_times_is_one_fact(self):
        """同一个插件调多次 → **一条**事实，`calls` 累加

        逐次记的话，看板上会出现一串同名重复行；
        而「跑了几次」「有没有失败」这两个问题，聚合就能答完。
        """
        execution = _execution()
        record_plugin_execution(
            execution, plugin_id="gate", extension_point=EXTENSION_OP_BEFORE,
            status="completed", op_id="op1",
        )
        record_plugin_execution(
            execution, plugin_id="gate", extension_point=EXTENSION_OP_BEFORE,
            status="completed", op_id="op1",
        )
        assert len(execution.plugin_trace) == 1, execution.plugin_trace
        assert execution.plugin_trace[0].calls == 2

    def test_the_worst_outcome_wins_when_merging(self):
        """同一跳同一插件：有一次失败，整条就是失败

        保守取最坏：读者看到的「这一跳上的闸跑成了」必须是**真的**跑成了。
        """
        execution = _execution()
        record_plugin_execution(
            execution, plugin_id="gate", extension_point=EXTENSION_OP_BEFORE,
            status="completed", op_id="op1",
        )
        record_plugin_execution(
            execution, plugin_id="gate", extension_point=EXTENSION_OP_BEFORE,
            status="failed", error="炸了", error_kind="plugin_error", op_id="op1",
        )
        assert len(execution.plugin_trace) == 1
        fact = execution.plugin_trace[0]
        assert fact.status == "failed"
        assert fact.calls == 2
        assert fact.error == "炸了"


# ============================================================
# 二、坏掉的闸和说「不行」的闸，要分得开
# ============================================================


class TestTheBrokenGateIsNotTheGateThatSaidNo:
    def test_a_broken_plugin_is_failed(self):
        """插件自己崩了 → `failed` + `plugin_error`"""
        def boom(view, params):
            raise RuntimeError("闸炸了")

        execution = _run(
            impl=boom,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert execution.plugin_trace, "插件炸了却一条痕迹都没有"
        fact = execution.plugin_trace[0]
        assert fact.status == "failed", fact
        assert fact.error_kind == "plugin_error", fact
        assert "闸炸了" in (fact.error or ""), fact

    def test_a_rejected_verdict_is_rejected_not_failed(self):
        """闸**说不行** → `rejected`（机制在正常工作），不是 `failed`"""
        def refuse(view, params):
            return {"problems": ["输入不合法"]}

        execution = _run(
            impl=refuse,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert execution.plugin_trace, "准入拒绝却一条痕迹都没有"
        fact = execution.plugin_trace[0]
        assert fact.status == "rejected", fact
        assert fact.error_kind is None, "说不行不是机制故障，不该带 error_kind"

    def test_the_two_outcomes_are_readable_apart(self):
        """两种结局要分得开"""
        def boom(view, params):
            raise RuntimeError("炸")

        def refuse(view, params):
            return {"problems": ["输入不合法"]}

        failed = _run(impl=boom, plugins=[_binding(EXTENSION_OP_BEFORE)])
        rejected = _run(impl=refuse, plugins=[_binding(EXTENSION_OP_BEFORE)])
        assert failed.plugin_trace[0].status == "failed"
        assert failed.plugin_trace[0].error_kind == "plugin_error"
        assert rejected.plugin_trace[0].status == "rejected"
        assert rejected.plugin_trace[0].error_kind is None


# ============================================================
# 三、盒级插件不属于任何一跳
# ============================================================


class TestTheBoxLevelPluginHangsOnNoHop:
    def test_a_box_level_plugin_is_kept_apart(self):
        """盒级插件（box.escalate / box.verify）**不在任何一跳上**

        硬塞进某一跳就是撒谎——它发生在盒子这一层
        （一个在验收失败之后，一个在产出定案之后）。
        """
        execution = _execution()
        record_plugin_execution(
            execution, plugin_id="queen_escalation",
            extension_point=EXTENSION_ESCALATE, status="completed",
        )
        assert execution.plugin_trace[0].op_id is None

    def test_the_box_level_fact_has_no_op_id(self):
        """盒级插件挂在 execution 上时没有 `op_id`"""
        execution = _execution()
        execution.plugin_trace.append(
            __import__("runtime.execution.context", fromlist=["PluginExecution"]).PluginExecution(
                id="queen_escalation", extension_point=EXTENSION_ESCALATE,
                status="completed", op_id=None,
            )
        )
        assert len(execution.plugin_trace) == 1
        assert execution.plugin_trace[0].id == "queen_escalation"
        assert execution.plugin_trace[0].op_id is None


# ============================================================
# 四、五张表不记录插件轨迹（读模型里没有这个键）
# ============================================================


class TestTheReadModelDoesNotRecordPluginTrace:
    @requires_pg
    def test_a_read_model_record_has_no_plugin_trace_key(self, pg_service):
        """五张表不记录插件轨迹：读模型的记录里没有 `plugin_trace` 键

        「未记录」不是「没跑」——看板据此显示「未记录」，不编造一条空轨迹。
        """
        from kanban.read_model import build_dashboard
        from kanban.trigger import trigger_task_direct
        from runtime.persistence import RuntimeReadModel

        result = trigger_task_direct(
            biz_source="human",
            biz_type="sample_batch",
            biz_id="PLUGIN-1",
            task_type="sample_job",
            task_name="插件轨迹读模型",
            task_content="插件轨迹读模型",
            box_id="sample_box",
            box_task="handle_sample_request",
            payload={"sample_id": "s1", "kind": "generic"},
            execute=True,
            service=pg_service,
        )
        read_model = RuntimeReadModel(pg_service.database, pg_service.artifact_store)
        record = read_model.get_order_record(result["order"]["order_id"])
        assert record is not None
        assert "plugin_trace" not in record, "五张表不记录插件轨迹——缺键表示未记录"

        trail = build_dashboard(read_model)["op_trails"][0]
        assert trail["has_plugin_trace"] is False
        assert trail["plugins"] == []

    def test_the_runtime_object_always_has_a_plugin_trace_list(self):
        """ExecutionContext 上的 `plugin_trace` 恒为列表（形状固定，不是可选字段）"""
        execution = _execution()
        assert execution.plugin_trace == []
        ran = _run(
            impl=lambda view, params: None,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert isinstance(ran.plugin_trace, list)
        assert len(ran.plugin_trace) == 1


# ============================================================
# 五、状态与履约结论要对得上
# ============================================================


class TestTheFactAgreesWithTheRun:
    def test_a_rejected_gate_stops_the_run(self):
        """闸说不行 → 履约中止，而 execution 上那条事实是 `rejected`"""
        def refuse(view, params):
            return {"problems": ["输入不合法"]}

        execution = _run(
            impl=refuse,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert execution.status in (
            ExecutionStatus.FAILED, ExecutionStatus.PARTIALLY_COMPLETED,
            ExecutionStatus.WAITING_EXTERNAL,
        ), execution.status
        fact = execution.plugin_trace[0]
        assert fact.status == "rejected"
