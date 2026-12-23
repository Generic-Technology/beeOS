"""tests.test_recursive_composition - 递归组合（M8）：盒子 → 复合组件 → 作业组件 → 插件

**这一批做的**（docs/component-plugin-model.md §14）：

1. 盒内可以声明**嵌套的复合组件**（复合里装复合）
2. 插件可以挂在**任意节点**（作业组件 / 复合组件 / 盒子）
3. 装配期**递归校验**：入口、孤岛、环、形状、产出，全部按「作用域」递归判

**这一批不做的**（§2.2，各带着触发条件）：
跨盒引用 / 复合内部分叉汇聚 / 输出映射。

## 几条纪律（每条都有守卫）

- **同一份判定只放一处**：装配期的检查抽成「判一个作用域」，
  递归调用——不是每个作用域各写一遍。
- **两个角色结构性地互斥**：复合组件没有 `handler`，
  作业组件没有 `children` → 「既有实现又有子组件」在模型层写不出来。
- **父不能跟子给出两个答案**：`leaves_artifact` / `idempotency` /
  `timeout` 由子节点推导；父自己声明了又跟推导不一致 → 装配期报错。
- **状态只由最外层落**：子作用域失败一路往上抛，履约层落一次状态。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from core.beeline_models import Beeline, Idempotency, NextRef, Operation
from core.models import AcceptanceRule, FieldDef, SchemaDef
from core.scaffold import (
    AssemblyError,
    BoxDeclaration,
    Component,
    CompositeComponent,
    assemble,
)
from runtime.execution.executor import BeelineExecutor
from runtime.execution.context import ExecutionStatus, create_execution_context
from runtime.execution.runner import HandlerRunner


# ============================================================
# 夹具：一只带复合组件的盒子
#
# 形状：
#   demo_box
#   └── demo_stage          （复合组件）
#       ├── demo_work       （作业组件）
#       └── demo_inner      （复合组件，复合里装复合）
#           └── demo_finish （作业组件）
# ============================================================


SCHEMAS = [
    SchemaDef(id="s_in", fields=[FieldDef(name="text", type="string", required=True)]),
    SchemaDef(id="s_mid", fields=[FieldDef(name="ok", type="boolean")]),
    SchemaDef(id="s_out", fields=[
        FieldDef(name="ok", type="boolean"),
        FieldDef(name="count", type="number"),
    ]),
]


def _handler(input_data: dict) -> dict:
    return {"ok": True, "count": 1}


def _declaration(**overrides) -> BoxDeclaration:
    base = dict(
        id="demo_box",
        version=1,
        description="带复合组件的演示盒",
        task_type="run_demo",
        task_schema="s_in",
        result_type="demo_result",
        result_schema="s_out",
        acceptance=[AcceptanceRule(metric="ok", op="eq", value=True)],
        beeline_id="beeline_demo_v1",
        beeline_version=1,
    )
    base.update(overrides)
    return BoxDeclaration(**base)


def _nested_components() -> list[Component | CompositeComponent]:
    """盒 → 复合组件 → 作业组件 + 复合组件 → 作业组件"""
    inner = CompositeComponent(
        op_id="demo_inner",
        input_from="demo_work",
        input="s_mid",
        output="s_out",
        children=[
            Component(
                op_id="demo_finish",
                type="demo_finish",
                input_from="external",
                input="s_mid",
                output="s_out",
                handler=_handler,
            ),
        ],
    )
    stage = CompositeComponent(
        op_id="demo_stage",
        input_from="external",
        input="s_in",
        output="s_out",
        children=[
            Component(
                op_id="demo_work",
                type="demo_work",
                input_from="external",
                input="s_in",
                output="s_mid",
                next=["demo_inner"],
                handler=_handler,
            ),
            inner,
        ],
    )
    return [stage]


def _assemble(components=None, declaration=None, schemas=None):
    return assemble(
        declaration if declaration is not None else _declaration(),
        components if components is not None else _nested_components(),
        schemas=SCHEMAS if schemas is None else schemas,
    )


def _broken(**overrides) -> AssemblyError:
    with pytest.raises(AssemblyError) as excinfo:
        _assemble(**overrides)
    return excinfo.value


# ============================================================
# 一、声明层：两个角色结构性地互斥
# ============================================================


class TestTheTwoRolesCannotBeMixed:
    def test_a_component_cannot_hold_children(self):
        """作业组件**塞不了**子组件（模型层就写不出来）"""
        with pytest.raises(ValidationError):
            Component(
                op_id="x", type="x", input="s_in", output="s_out",
                children=[Component(op_id="y", type="y", input="s_in", output="s_out")],
            )

    def test_a_composite_cannot_have_a_handler(self):
        """复合组件**没有 handler 字段**——「既有实现又有子组件」写不出来"""
        with pytest.raises(ValidationError):
            CompositeComponent(
                op_id="x", input="s_in", output="s_out",
                children=[Component(op_id="y", type="y", input="s_in", output="s_out")],
                handler=_handler,
            )

    def test_a_composite_needs_at_least_one_child(self):
        """复合组件至少要有一个子组件（空的那段什么都不是）"""
        with pytest.raises(ValidationError):
            CompositeComponent(op_id="x", input="s_in", output="s_out", children=[])


# ============================================================
# 二、装配期：递归校验（每个作用域各判一次）
# ============================================================


class TestTheAssemblyChecksEveryScope:
    def test_a_nested_box_assembles(self):
        """盒 → 复合组件 → 作业组件 + 复合组件 → 作业组件：装得上"""
        box = _assemble()
        ops = box.beeline.all_operations()
        assert {op.op_id for op in ops} == {
            "demo_stage", "demo_work", "demo_inner", "demo_finish",
        }
        # 复合节点**没有 bee**（它的实现就是 children）
        stage = box.beeline.get_operation("demo_stage")
        assert stage is not None
        assert stage.bee is None
        assert [c.op_id for c in stage.children] == ["demo_work", "demo_inner"]

    def test_an_orphan_inside_a_child_scope_is_refused(self):
        """子链里的**孤岛**也要在装配期被拒（不能等跑起来才发现）"""
        inner = CompositeComponent(
            op_id="demo_inner",
            input_from="demo_work",
            input="s_mid",
            output="s_out",
            children=[
                Component(
                    op_id="demo_finish", type="demo_finish",
                    input_from="external", input="s_mid", output="s_out",
                    handler=_handler,
                ),
                Component(   # ← 孤岛：没人指向它
                    op_id="demo_lonely", type="demo_lonely",
                    input_from="external", input="s_mid", output="s_mid",
                    handler=_handler,
                ),
            ],
        )
        stage = CompositeComponent(
            op_id="demo_stage", input_from="external", input="s_in", output="s_out",
            children=[
                Component(
                    op_id="demo_work", type="demo_work",
                    input_from="external", input="s_in", output="s_mid",
                    next=["demo_inner"], handler=_handler,
                ),
                inner,
            ],
        )
        err = _broken(components=[stage])
        assert "走不到" in str(err) or "孤岛" in str(err), str(err)

    def test_a_cycle_inside_a_child_scope_is_refused(self):
        """子链里的**环**也要在装配期被拒"""
        inner = CompositeComponent(
            op_id="demo_inner",
            input_from="external",
            input="s_mid",
            output="s_mid",
            children=[
                Component(
                    op_id="a", type="a", input_from="external", input="s_mid",
                    output="s_mid", next=["b"], handler=_handler,
                ),
                Component(
                    op_id="b", type="b", input_from="a", input="s_mid",
                    output="s_mid", next=["a"], handler=_handler,
                ),
            ],
        )
        err = _broken(components=[inner])
        assert "环" in str(err), str(err)

    def test_a_shape_mismatch_inside_a_child_scope_is_refused(self):
        """子链里的**形状对不上**也要在装配期被拒"""
        inner = CompositeComponent(
            op_id="demo_inner",
            input_from="external",
            input="s_mid",
            output="s_mid",
            children=[
                Component(
                    op_id="a", type="a", input_from="external", input="s_in",
                    output="s_mid", handler=_handler,
                ),
            ],
        )
        err = _broken(components=[inner])
        assert "形状" in str(err) or "对不上" in str(err), str(err)

    def test_the_op_id_must_be_unique_in_the_whole_tree(self):
        """op_id **全树唯一**（子链里的 id 撞了外层 → 执行记录互相覆盖）"""
        inner = CompositeComponent(
            op_id="demo_inner",
            input_from="external",
            input="s_mid",
            output="s_out",
            children=[
                Component(
                    op_id="demo_work",   # ← 与外层的 demo_work 撞了
                    type="demo_work",
                    input_from="external", input="s_mid", output="s_out",
                    handler=_handler,
                ),
            ],
        )
        stage = CompositeComponent(
            op_id="demo_stage", input_from="external", input="s_in", output="s_out",
            children=[
                Component(
                    op_id="demo_work", type="demo_work",
                    input_from="external", input="s_in", output="s_mid",
                    handler=_handler,
                ),
                inner,
            ],
        )
        err = _broken(components=[stage])
        assert "重复" in str(err), str(err)


# ============================================================
# 三、三个「由子节点推导」的属性
# ============================================================


class TestTheParentFollowsItsChildren:
    def test_leaves_artifact_comes_from_the_children(self):
        """孩子在真实世界里留了东西 → 父不可能「没留」"""
        inner = CompositeComponent(
            op_id="demo_inner", input_from="demo_work", input="s_mid", output="s_out",
            children=[
                Component(
                    op_id="demo_finish", type="demo_finish",
                    input_from="external", input="s_mid", output="s_out",
                    handler=_handler, leaves_artifact=True,
                ),
            ],
        )
        stage = CompositeComponent(
            op_id="demo_stage", input_from="external", input="s_in", output="s_out",
            children=[
                Component(
                    op_id="demo_work", type="demo_work", next=["demo_inner"],
                    input_from="external", input="s_in", output="s_mid",
                    handler=_handler,
                ),
                inner,
            ],
        )
        box = _assemble(components=[stage])
        stage_op = box.beeline.get_operation("demo_stage")
        assert stage_op is not None
        assert stage_op.leaves_artifact is True, "父没跟着子节点走"

    def test_a_parent_that_contradicts_its_children_is_refused(self):
        """父声明了跟子节点不一样的值 → 装配期报错（两份事实）"""
        inner = CompositeComponent(
            op_id="demo_inner", input_from="demo_work", input="s_mid", output="s_out",
            children=[
                Component(
                    op_id="demo_finish", type="demo_finish",
                    input_from="external", input="s_mid", output="s_out",
                    handler=_handler, leaves_artifact=True,
                ),
            ],
        )
        stage = CompositeComponent(
            op_id="demo_stage", input_from="external", input="s_in", output="s_out",
            leaves_artifact=False,   # ← 与子节点矛盾
            children=[
                Component(
                    op_id="demo_work", type="demo_work", next=["demo_inner"],
                    input_from="external", input="s_in", output="s_mid",
                    handler=_handler,
                ),
                inner,
            ],
        )
        err = _broken(components=[stage])
        assert "leaves_artifact" in str(err), str(err)

    def test_the_parent_cannot_be_looser_than_its_children(self):
        """子节点 forbidden（不许重放）→ 父也得 forbidden"""
        inner = CompositeComponent(
            op_id="demo_inner", input_from="demo_work", input="s_mid", output="s_out",
            children=[
                Component(
                    op_id="demo_finish", type="demo_finish",
                    input_from="external", input="s_mid", output="s_out",
                    handler=_handler,
                    idempotency=Idempotency(mode="forbidden"),
                ),
            ],
        )
        stage = CompositeComponent(
            op_id="demo_stage", input_from="external", input="s_in", output="s_out",
            children=[
                Component(
                    op_id="demo_work", type="demo_work", next=["demo_inner"],
                    input_from="external", input="s_in", output="s_mid",
                    handler=_handler,
                ),
                inner,
            ],
        )
        box = _assemble(components=[stage])
        stage_op = box.beeline.get_operation("demo_stage")
        assert stage_op is not None
        assert stage_op.idempotency is not None
        assert stage_op.idempotency.mode == "forbidden", (
            "子节点声明了不许重放，父不能更宽松"
        )

    def test_the_parent_key_must_come_from_the_children(self):
        """孩子的幂等 key 不一样 → 装配期报错（不默默造假 key）"""
        inner = CompositeComponent(
            op_id="demo_inner", input_from="external", input="s_mid", output="s_out",
            children=[
                Component(
                    op_id="demo_finish", type="demo_finish",
                    input_from="external", input="s_mid", output="s_out",
                    handler=_handler,
                    idempotency=Idempotency(mode="required", key="k_a"),
                ),
                Component(
                    op_id="demo_finish2", type="demo_finish2",
                    input_from="external", input="s_mid", output="s_mid",
                    next=["demo_finish"], handler=_handler,
                    idempotency=Idempotency(mode="required", key="k_b"),
                ),
            ],
        )
        err = _broken(components=[inner])
        assert "key" in str(err), str(err)

    def test_a_child_budget_bigger_than_the_parent_is_refused(self):
        """子预算比父大 → 子预算**永远不触发**（声明了却没人执行）"""
        inner = CompositeComponent(
            op_id="demo_inner", input_from="external", input="s_mid", output="s_out",
            timeout_seconds=10,
            children=[
                Component(
                    op_id="demo_finish", type="demo_finish",
                    input_from="external", input="s_mid", output="s_out",
                    handler=_handler, timeout_seconds=30,   # ← 比父大
                ),
            ],
        )
        err = _broken(components=[inner])
        assert "预算" in str(err), str(err)


# ============================================================
# 四、运行期：递归执行
# ============================================================


def _beeline_with_composite() -> Beeline:
    """运行时形状：复合节点带 children"""
    return Beeline(
        id="beeline_recursive_v1",
        version=1,
        description="复合组件夹具",
        operations=[
            Operation(
                op_id="stage",
                type="stage",
                input_from="external",
                input="s_in",
                output="s_out",
                children=[
                    Operation(
                        op_id="work",
                        type="work",
                        input_from="external",
                        input="s_in",
                        output="s_mid",
                        next=[NextRef(op_id="inner")],
                        bee={"type": "worker"},
                    ),
                    Operation(
                        op_id="inner",
                        type="inner",
                        input_from="work",
                        input="s_mid",
                        output="s_out",
                        children=[
                            Operation(
                                op_id="finish",
                                type="finish",
                                input_from="external",
                                input="s_mid",
                                output="s_out",
                                bee={"type": "finisher"},
                            ),
                        ],
                    ),
                ],
            ),
        ],
    )


def _run(beeline: Beeline, *, fail_on: str = ""):
    calls: list[str] = []

    def make(kind: str):
        def handler(payload):
            calls.append(kind)
            if kind == fail_on:
                raise RuntimeError(f"{kind} 挂了")
            return {"ok": True, "count": 1}
        return handler

    runner = HandlerRunner(
        {"work": make("work"), "finish": make("finish")}, owner="t"
    )
    execution = create_execution_context("t", "i", "c", "r", "beeline_recursive_v1", 1, "rt", "in")
    BeelineExecutor(runner).execute(execution, beeline, {"text": "x"})
    return execution, calls


class TestTheExecutorRunsTheTree:
    def test_the_children_actually_run(self):
        """复合节点里的叶子**真的跑了**"""
        execution, calls = _run(_beeline_with_composite())
        assert calls == ["work", "finish"], calls
        assert execution.status == ExecutionStatus.COMPLETED, execution.status

    def test_the_composite_node_has_its_own_record(self):
        """复合节点**自己也有记录**（读者要看得见这一段）"""
        execution, _calls = _run(_beeline_with_composite())
        rec = execution.operations.get("stage")
        assert rec is not None, "复合节点没有记录"
        assert rec.status == "completed", rec
        assert rec.output is not None

    def test_the_event_log_shows_the_nesting(self):
        """事件流里能看到嵌套：op_start(stage) → op_start(work) → …"""
        execution, _calls = _run(_beeline_with_composite())
        events = [
            (e.event, e.op_id)
            for e in execution.event_log.entries
            if e.event in ("op_start", "op_finish")
        ]
        assert events[0] == ("op_start", "stage"), events
        assert ("op_start", "work") in events, events
        assert ("op_start", "inner") in events, events
        assert ("op_finish", "finish") in events, events
        # **内层先结束、外层后结束**（嵌套）
        assert events.index(("op_finish", "finish")) < events.index(("op_finish", "stage")), events

    def test_a_failing_child_fails_the_whole_run(self):
        """子链里任何一跳失败 → 履约失败（状态只由最外层落）"""
        execution, _calls = _run(_beeline_with_composite(), fail_on="finish")
        assert execution.status in (
            ExecutionStatus.FAILED, ExecutionStatus.PARTIALLY_COMPLETED,
        ), execution.status
        # 失败原因要带出是哪一跳
        reason = " ".join(
            e.detail.get("reason", "") for e in execution.event_log.entries
            if e.detail
        )
        assert "finish" in reason, reason


# ============================================================
# 五、插件可以挂在任意节点
# ============================================================


class TestAPluginCanHangOnAComposite:
    def test_the_watchdog_may_guards_a_composite(self):
        """看门狗可以挂在**复合组件**上（它盯的是「这一段花了多久」）"""
        from core.plugins import PLUGIN_TYPES
        from runtime.plugins.watchdog import WATCHDOG_TYPE_ID

        ptype = PLUGIN_TYPES.get(WATCHDOG_TYPE_ID)
        assert ptype is not None
        assert "composite" in ptype.allowed_hosts, (
            "看门狗不能挂在复合组件上——它盯的是整段，同样会超时"
        )

    def test_the_watchdog_actually_guards_a_composite(self):
        """复合组件超时 → 看门狗叫停 → 履约失败（端到端）

        看门狗挂在**复合组件**上时，它包住的是**这一整段** ✓
        """
        import time

        from core.plugins import PluginBinding, PluginContext, freeze_plugin_context
        from runtime.plugins.engine import EXTENSION_OP_AROUND
        from runtime.plugins.watchdog import (
            WATCHDOG_IMPLEMENTATION_KEY,
            WATCHDOG_TYPE_ID,
        )

        beeline = Beeline(
            id="beeline_watchdog_v1", version=1, description="复合组件上的看门狗",
            operations=[
                Operation(
                    op_id="stage", type="stage",
                    input_from="external", input="s_in", output="s_out",
                    plugins=[PluginBinding(
                        id=WATCHDOG_TYPE_ID, extension_point=EXTENSION_OP_AROUND,
                        params={"seconds": 0.01},
                        implementation_key=WATCHDOG_IMPLEMENTATION_KEY,
                    )],
                    children=[
                        Operation(
                            op_id="slow", type="slow",
                            input_from="external", input="s_in", output="s_out",
                            bee={"type": "slow"},
                        ),
                    ],
                ),
            ],
        )

        def slow(payload):
            time.sleep(0.2)
            return {"ok": True, "count": 1}

        runner = HandlerRunner({"slow": slow}, owner="t")
        execution = create_execution_context("t", "i", "c", "r", "beeline_watchdog_v1", 1, "rt", "in")
        ctx: PluginContext = freeze_plugin_context()
        BeelineExecutor(runner, plugin_context=ctx).execute(
            execution, beeline, {"text": "x"},
        )
        assert execution.status != ExecutionStatus.COMPLETED, (
            "复合组件超时了，履约却报完成——看门狗没看住这一段"
        )
        reason = " ".join(
            e.detail.get("reason", "") for e in execution.event_log.entries if e.detail
        )
        assert "stage" in reason or "超时" in reason, reason


class TestAttemptObserverOnComposite:
    """过程记录观察者也要覆盖复合组件（持久化层靠它记录每次 op 尝试）"""

    def test_observer_sees_composite_and_leaf_attempts(self):
        class Observer:
            def __init__(self):
                self.started = []
                self.finished = []

            def on_attempt_started(self, op_id, input_data, started_at):
                self.started.append(op_id)

            def on_attempt_finished(self, op_id, outcome, **kw):
                self.finished.append((op_id, outcome))

        observer = Observer()
        runner = HandlerRunner(
            {"work": _handler, "finish": _handler}, owner="t"
        )
        execution = create_execution_context(
            "t", "i", "c", "r", "beeline_recursive_v1", 1, "rt", "in"
        )
        BeelineExecutor(runner, attempt_observer=observer).execute(
            execution, _beeline_with_composite(), {"text": "x"}
        )
        assert execution.status == ExecutionStatus.COMPLETED
        assert observer.started[0] == "stage"
        assert set(observer.started) == {"stage", "inner", "work", "finish"}
        assert all(outcome == "succeeded" for _, outcome in observer.finished)
        assert observer.finished[-1][0] == "stage"

    def test_resumed_composite_is_skipped_without_a_new_attempt(self):
        class Observer:
            def __init__(self):
                self.started = []

            def on_attempt_started(self, op_id, input_data, started_at):
                self.started.append(op_id)

            def on_attempt_finished(self, op_id, outcome, **kw):
                pass

        observer = Observer()
        calls: list[str] = []

        def handler(payload):
            calls.append("called")
            return {"ok": True, "count": 1}

        runner = HandlerRunner({"work": handler, "finish": handler}, owner="t")
        execution = create_execution_context(
            "t", "i", "c", "r", "beeline_recursive_v1", 1, "rt", "in"
        )
        BeelineExecutor(runner, attempt_observer=observer).execute(
            execution,
            _beeline_with_composite(),
            {"text": "x"},
            resume_outputs={"stage": {"ok": True, "count": 1}},
        )
        assert execution.status == ExecutionStatus.COMPLETED
        assert calls == []
        assert observer.started == []
