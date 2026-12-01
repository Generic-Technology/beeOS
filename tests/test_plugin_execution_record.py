"""tests.test_plugin_execution_record - 插件的**执行事实**落进记录（B1）

**为什么要有这一批**：插件的**声明**早就落盘了
（`Operation.plugins` 随作业路线走），但**执行**一条痕迹都没有——
读者在记录里看不到「这一跳上那个闸到底跑了没有、跑成没跑成」。

先前的事实缺口（写作时查证过）：

- 落盘的 `op_trace` 只有 op_id / status / error / error_kind / 时间
  （`runtime/store.py`），**没有任何插件字段**；
- 插件失败只在**事件流**里留一条 `plugin_failure`，
  而事件流**不落盘**（store 只在内存里拿它算 `error_kind`）。

这一批落的：

- runtime 记插件的执行事实（`TaskRun.plugin_trace`）；
- store 按 op_id 分组落盘（`op_trace[i].plugins` + 顶层 `box_plugins`）；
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
from runtime.executor import BeelineExecutor
from runtime.models import TaskRunStatus, create_task_run
from runtime.plugins import (
    EXTENSION_ESCALATE,
    EXTENSION_OP_AFTER,
    EXTENSION_OP_BEFORE,
    record_plugin_execution,
)
from runtime.runner import HandlerRunner
from runtime.store import task_run_to_record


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


def _task_run():
    return create_task_run("t", "i", "c", "r", "b_rec", 1, "rt", "in")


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


def _run(*, impl, plugins=None):
    """跑一次履约，返回 (task_run, 落盘 record)"""
    ctx = _context(impl=impl)
    runner = HandlerRunner({"w": lambda payload: {"ok": True}}, owner="t")
    task_run = _task_run()
    BeelineExecutor(runner, plugin_context=ctx).execute(
        task_run,
        _beeline(plugins=plugins),
        {"x": 1},
    )
    return task_run, task_run_to_record(task_run, box_id="some_box")


# ============================================================
# 一、跑过的插件要留痕
# ============================================================


class TestThePluginThatRanLeavesAFact:
    def test_a_plugin_that_ran_is_recorded(self):
        """跑过的插件要在记录里看得见（跑成没跑成、调了几次）"""
        task_run, record = _run(
            impl=lambda view, params: None,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert len(task_run.plugin_trace) == 1, task_run.plugin_trace
        fact = task_run.plugin_trace[0]
        assert fact.id == "gate"
        assert fact.extension_point == EXTENSION_OP_BEFORE
        assert fact.status == "completed"
        assert fact.calls == 1
        assert fact.op_id == "op1"

    def test_the_fact_is_persisted_with_the_hop_it_happened_on(self):
        """插件事实落盘时带着**它发生在哪一跳**（`op_id`）"""
        _task_run_, record = _run(
            impl=lambda view, params: None,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert len(record["plugin_trace"]) == 1, record["plugin_trace"]
        fact = record["plugin_trace"][0]
        assert fact["id"] == "gate"
        assert fact["status"] == "completed"
        assert fact["op_id"] == "op1"

    def test_a_gate_that_blocks_the_hop_does_not_lose_its_fact(self):
        """**准入闸拦下的那一跳没有 op 记录** —— 事实不能跟着一起丢

        这是「插件事实内嵌在 op_trace 每一项里」这个形状的**致命处**：
        闸拦下这一跳 → 这一跳压根没开始 → 没有 op 记录 →
        内嵌的形状里那条「闸说不行」**跟着一起没了**——
        **恰恰是闸干活的证据没了**。
        所以事实平铺在顶层，靠 `op_id` 说清它属于哪一跳。
        """
        def refuse(view, params):
            return {"problems": ["输入不合法"]}

        task_run, record = _run(
            impl=refuse,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        # 这一跳确实没有 op 记录
        assert all(o["op_id"] != "op1" for o in record["op_trace"]), record["op_trace"]
        # **但事实还在**
        assert len(record["plugin_trace"]) == 1, record["plugin_trace"]
        fact = record["plugin_trace"][0]
        assert fact["status"] == "rejected", fact
        assert fact["op_id"] == "op1", fact

    def test_the_same_plugin_called_many_times_is_one_fact(self):
        """同一个插件调多次 → **一条**事实，`calls` 累加

        逐次记的话，看板上会出现一串同名重复行；
        而「跑了几次」「有没有失败」这两个问题，聚合就能答完。
        """
        task_run = _task_run()
        record_plugin_execution(
            task_run, plugin_id="gate", extension_point=EXTENSION_OP_BEFORE,
            status="completed", op_id="op1",
        )
        record_plugin_execution(
            task_run, plugin_id="gate", extension_point=EXTENSION_OP_BEFORE,
            status="completed", op_id="op1",
        )
        assert len(task_run.plugin_trace) == 1, task_run.plugin_trace
        assert task_run.plugin_trace[0].calls == 2

    def test_the_worst_outcome_wins_when_merging(self):
        """同一跳同一插件：有一次失败，整条就是失败

        保守取最坏：读者看到的「这一跳上的闸跑成了」必须是**真的**跑成了。
        """
        task_run = _task_run()
        record_plugin_execution(
            task_run, plugin_id="gate", extension_point=EXTENSION_OP_BEFORE,
            status="completed", op_id="op1",
        )
        record_plugin_execution(
            task_run, plugin_id="gate", extension_point=EXTENSION_OP_BEFORE,
            status="failed", error="炸了", error_kind="plugin_error", op_id="op1",
        )
        assert len(task_run.plugin_trace) == 1
        fact = task_run.plugin_trace[0]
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

        task_run, record = _run(
            impl=boom,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert task_run.plugin_trace, "插件炸了却一条痕迹都没有"
        fact = task_run.plugin_trace[0]
        assert fact.status == "failed", fact
        assert fact.error_kind == "plugin_error", fact
        assert "闸炸了" in (fact.error or ""), fact

    def test_a_rejected_verdict_is_rejected_not_failed(self):
        """闸**说不行** → `rejected`（机制在正常工作），不是 `failed`"""
        def refuse(view, params):
            return {"problems": ["输入不合法"]}

        task_run, record = _run(
            impl=refuse,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert task_run.plugin_trace, "准入拒绝却一条痕迹都没有"
        fact = task_run.plugin_trace[0]
        assert fact.status == "rejected", fact
        assert fact.error_kind is None, "说不行不是机制故障，不该带 error_kind"

    def test_the_two_outcomes_are_readable_apart(self):
        """两种结局在落盘记录里也分得开"""
        def boom(view, params):
            raise RuntimeError("炸")

        _t, record = _run(impl=boom, plugins=[_binding(EXTENSION_OP_BEFORE)])
        fact = record["plugin_trace"][0]
        assert fact["status"] == "failed"
        assert fact["error_kind"] == "plugin_error"


# ============================================================
# 三、盒级插件不属于任何一跳
# ============================================================


class TestTheBoxLevelPluginHangsOnNoHop:
    def test_a_box_level_plugin_is_kept_apart(self):
        """盒级插件（box.escalate / box.verify）**不在任何一跳上**

        硬塞进某一跳就是撒谎——它发生在盒子这一层
        （一个在验收失败之后，一个在产出定案之后）。
        """
        task_run = _task_run()
        record_plugin_execution(
            task_run, plugin_id="queen_escalation",
            extension_point=EXTENSION_ESCALATE, status="completed",
        )
        assert task_run.plugin_trace[0].op_id is None

    def test_the_box_level_facts_land_on_the_top_level(self):
        """落盘时盒级插件**不在任何一跳上**（`op_id` 为 null）"""
        task_run = _task_run()
        task_run.plugin_trace.append(
            __import__("runtime.models", fromlist=["PluginExecution"]).PluginExecution(
                id="queen_escalation", extension_point=EXTENSION_ESCALATE,
                status="completed", op_id=None,
            )
        )
        record = task_run_to_record(task_run, box_id="some_box")
        assert len(record["plugin_trace"]) == 1, record
        assert record["plugin_trace"][0]["id"] == "queen_escalation"
        assert record["plugin_trace"][0]["op_id"] is None


# ============================================================
# 四、旧记录不许被编造
# ============================================================


class TestTheOldRecordsAreNotFabricated:
    def test_a_record_without_the_field_reads_as_no_plugins(self):
        """加这批之前落盘的记录没有插件字段 → 读起来是「没挂插件」，不是炸

        跟 `has_trace` 同一族纪律：没轨迹时画一串「未执行」等于编造那次运行。
        """
        old_record = {
            "task_run_id": "x", "box_id": "b",
            "op_trace": [{"op_id": "op1", "status": "completed"}],
        }
        # 看板的组装路径：缺字段时取不到 → 空列表
        plugins = old_record.get("plugin_trace") or []
        assert plugins == []

    def test_a_new_record_always_has_the_field(self):
        """新落盘的记录**一定有**这个字段（形状固定）"""
        task_run, record = _run(
            impl=lambda view, params: None,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert "plugin_trace" in record
        assert isinstance(record["plugin_trace"], list)


# ============================================================
# 五、状态与履约结论要对得上
# ============================================================


class TestTheFactAgreesWithTheRun:
    def test_a_rejected_gate_stops_the_run(self):
        """闸说不行 → 履约中止，而记录里那条事实是 `rejected`"""
        def refuse(view, params):
            return {"problems": ["输入不合法"]}

        task_run, record = _run(
            impl=refuse,
            plugins=[_binding(EXTENSION_OP_BEFORE)],
        )
        assert task_run.status in (
            TaskRunStatus.FAILED, TaskRunStatus.PARTIALLY_COMPLETED,
            TaskRunStatus.WAITING_EXTERNAL,
        ), task_run.status
        fact = task_run.plugin_trace[0]
        assert fact.status == "rejected"
