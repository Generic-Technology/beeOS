"""tests.test_box_verify_plugin - 盒级核验钩子 + 产出形状闸

**这个模块守两件事**：

1. **产出的形状闸**（通用）：产出必须符合自己声明的 `result_schema`。
   以前产出从不过闸 → 缺字段 → 判据判「用不上」→ **照样交付**。
2. **盒级核验钩子**（业务）：产出定案后、验收之前，
   盒子自己的核验插件跑一遍；它说有问题 → 履约中止。

旧 WMS 设计盒已删：驱动改用 `tests/fixtures/sample_box` 夹具盒，
核验插件/形状破坏都在测试里注入（不依赖任何业务盒子）。
"""

from __future__ import annotations

import itertools
from typing import Any

import pytest

from core.plugins import (
    ExtensionPoint,
    PluginBinding,
    PluginType,
    freeze_plugin_context,
)
from kanban import trigger as trig
from runtime.plugins.engine import EXTENSION_VERIFY
from tests.fixtures.sample_box import get_beeline as get_sample_beeline
from tests.fixtures.sample_box import get_definition as get_sample_definition
from tests.fixtures.sample_box.runner import RUNNER as SAMPLE_RUNNER
from tests.pg_support import (  # noqa: F401
    clean_db,
    pg_database,
    pg_service,
    requires_pg,
)


BOX_ID = "sample_box"
TASK_TYPE = "handle_sample_request"
PAYLOAD = {"sample_id": "s1", "kind": "generic"}


@pytest.fixture
def run_box(pg_service):
    """跑一次夹具盒的履约，返回 (当前状态, 读模型记录)"""
    from kanban.trigger import trigger_task_direct
    from runtime.persistence import RuntimeReadModel

    counter = itertools.count(1)

    def _run(payload: dict[str, Any] | None = None) -> tuple[dict, dict]:
        result = trigger_task_direct(
            biz_source="human",
            biz_type="sample_batch",
            biz_id=f"VERIFY-{next(counter)}",
            task_type="sample_job",
            task_name="核验插件测试",
            task_content="核验插件测试",
            box_id=BOX_ID,
            box_task=TASK_TYPE,
            payload=payload or dict(PAYLOAD),
            execute=True,
            service=pg_service,
        )
        read_model = RuntimeReadModel(
            pg_service.database, pg_service.artifact_store
        )
        record = read_model.get_order_record(result["order"]["order_id"])
        return result, record

    return _run


@pytest.fixture
def mount_verify_box(plugin_registry, monkeypatch, sample_box_registered):
    """登记一个业务侧核验插件类型 + 往夹具盒挂上它

    返回一个 `mount(impl)`：把指定的插件实现挂进冻结快照，返回定义。
    """
    import runtime.plugins.queen  # noqa: F401

    plugin_registry.register_plugin_type(
        PluginType(
            id="test_verify_check",
            allowed_hosts=("box",),
            extension_points=(EXTENSION_VERIFY,),
            implementation_key="test.verify",
        )
    )

    def _mount(impl):
        plugin_registry.register_implementation("test.verify", impl)
        base = get_sample_definition()
        definition = base.model_copy(update={"plugins": [
            *base.plugins,
            PluginBinding(
                id="test_verify_check",
                extension_point=EXTENSION_VERIFY,
                params={"truth_checks": ["sample_state"]},
                implementation_key="test.verify",
            ),
        ]})
        monkeypatch.setitem(
            trig.BOX_REGISTRY, BOX_ID,
            (lambda: definition, {"beeline_sample_v1": get_sample_beeline}),
        )
        monkeypatch.setitem(trig.RUNNER_REGISTRY, BOX_ID, SAMPLE_RUNNER)
        monkeypatch.setitem(
            trig.PLUGIN_CONTEXT_REGISTRY, BOX_ID, freeze_plugin_context()
        )
        return definition

    return _mount


# ============================================================
# 一、产出形状闸（通用）
# ============================================================


class TestOutputShapeGate:
    def test_a_conforming_output_goes_through(self, run_box):
        """产出符合契约 → 闸放行（这次履约按它本来的样子走完）"""
        out, record = run_box()
        assert record["status"] != "failed" or "产出不合产出契约" not in (
            record.get("error_reason") or ""
        )

    def test_a_broken_output_stops_the_fulfillment(self, monkeypatch, run_box):
        """**产出不合契约 → 履约中止**，不许悄悄交付"""
        real = dict(SAMPLE_RUNNER._handlers)

        def _broken_notify(input_data: dict[str, Any]) -> dict[str, Any]:
            out = dict(real["sample_notify"](input_data))
            # 把一个声明为 boolean 的字段写成字符串 → 形状不合
            out["notified"] = "不是布尔"
            return out

        monkeypatch.setitem(SAMPLE_RUNNER._handlers, "sample_notify", _broken_notify)
        out, record = run_box()

        assert record["status"] == "failed"
        reason = record.get("error_reason") or ""
        assert "产出不合产出契约" in reason, reason
        # 理由要说清**哪个字段、期望什么**——不然读者得自己去猜
        assert "notified" in reason, reason

    def test_the_failure_is_persisted_not_just_raised(
        self, monkeypatch, run_box
    ):
        """**不合契约也要先落盘再报错**——记录不许凭空消失"""
        real = dict(SAMPLE_RUNNER._handlers)

        def _broken_notify(input_data: dict[str, Any]) -> dict[str, Any]:
            out = dict(real["sample_notify"](input_data))
            out["notified"] = "不是布尔"
            return out

        monkeypatch.setitem(SAMPLE_RUNNER._handlers, "sample_notify", _broken_notify)
        out, record = run_box()

        # 记录在（落盘了），而且带着失败理由
        assert record["status"] == "failed"
        assert record.get("error_reason")


# ============================================================
# 二、盒级核验钩子（业务插件）
# ============================================================


class TestBoxVerifyHook:
    def test_the_hook_is_registered_and_only_fires_on_a_box(self):
        from core.plugins import EXTENSION_POINTS

        point = EXTENSION_POINTS[EXTENSION_VERIFY]
        assert point.host_kinds == ("box",)
        assert point.view_keys == ("result",)
        assert point.return_contract == "verdict"

    def test_a_box_mounts_its_own_business_plugin(self, mount_verify_box):
        """**业务侧贡献的类型 + 参数 + 实现**，core 不沾手"""
        definition = mount_verify_box(lambda view, params: None)
        binding = next(
            p for p in definition.plugins if p.id == "test_verify_check"
        )
        assert binding.extension_point == EXTENSION_VERIFY
        assert binding.params["truth_checks"], "业务插件必须声明它要核对的规矩"

    def test_the_plugin_type_can_be_registered_by_the_business_side(
        self, mount_verify_box
    ):
        """插件类型由业务侧开放注册，不进 core"""
        from core.plugins import PLUGIN_TYPES

        mount_verify_box(lambda view, params: None)
        ptype = PLUGIN_TYPES["test_verify_check"]
        assert ptype.allowed_hosts == ("box",)
        assert ptype.extension_points == (EXTENSION_VERIFY,)

    def test_a_failed_check_stops_the_fulfillment(self, mount_verify_box, run_box):
        """**核验没通过 → 履约中止**，而且问题清单要落盘"""
        mount_verify_box(
            lambda view, params: {"problems": ["注入的核验问题"]}
        )
        out, record = run_box()

        assert record["status"] == "failed"
        reason = record.get("error_reason") or ""
        assert "注入的核验问题" in reason, reason

    def test_a_broken_plugin_and_a_failed_check_are_different(self, mount_verify_box, run_box):
        """**插件自己坏了** ≠ **核验没通过**——读者要能分开看见"""
        def _boom(view, params):
            raise RuntimeError("插件自己炸了")

        mount_verify_box(_boom)
        out, record = run_box()

        assert record["status"] == "failed"
        reason = record.get("error_reason") or ""
        assert "插件自己炸了" in reason, reason
        # **核验没通过时那句话在**——两种失败的原因不一样
        assert "没通过" not in reason, reason

    def test_the_hook_is_really_called(self, mount_verify_box, run_box):
        """**到达约定扩展点时确实执行**——不许「声明了却一次都没跑过」"""
        calls: list[int] = []

        def _counting(view, params):
            calls.append(1)
            return None

        mount_verify_box(_counting)
        run_box()
        assert calls, "核验钩子一次都没被调用——它挂在那儿是摆设"


# ============================================================
# 三、verdict 契约
# ============================================================


class TestVerdictContract:
    def test_a_verdict_must_be_none_or_a_problems_dict(self, plugin_registry):
        from runtime.plugins.engine import PluginContractError, check_return

        point = ExtensionPoint(
            id="v", host_kinds=("box",), return_contract="verdict"
        )
        assert check_return(point, None) is None
        assert check_return(point, {"problems": ["x"]}) == {"problems": ["x"]}
        with pytest.raises(PluginContractError):
            check_return(point, "我不该返回字符串")
        with pytest.raises(PluginContractError):
            check_return(point, {"不是 problems": []})


# ============================================================
# 四、业务侧能自己登记新类型（不改 core）
# ============================================================


class TestBusinessCanRegisterItsOwnPlugin:
    def test_a_new_business_type_needs_no_core_change(self, plugin_registry):
        """**新增一种业务插件不用改 core**——这就是「开放注册」的意义"""
        from core.scaffold import Component, assemble
        from core.plugins import PluginSpec

        plugin_registry.register_extension_point(
            ExtensionPoint(id="biz.point", host_kinds=("op", "box"))
        )
        plugin_registry.register_plugin_type(
            PluginType(
                id="biz_owned_type",
                allowed_hosts=("op", "box"),
                extension_points=("biz.point",),
                implementation_key="biz.impl",
            )
        )
        plugin_registry.register_implementation("biz.impl", lambda view, params: None)

        from tests.test_scaffold import SCHEMAS, _declaration

        box = assemble(
            _declaration(),
            [
                Component(
                    op_id="demo_work",
                    type="demo_work",
                    input_from="external",
                    input="s_in",
                    output="s_out",
                    plugins=[
                        PluginSpec(id="biz_owned_type", extension_point="biz.point")
                    ],
                )
            ],
            schemas=SCHEMAS,
            handlers={"demo_work": lambda payload: {"ok": True}},
        )
        assert box.beeline.operations[0].plugins[0].id == "biz_owned_type"


# ============================================================
# 五、快照冻结与 fail-closed
# ============================================================


class TestSnapshotIsReallyFrozen:
    def test_the_snapshot_cannot_be_mutated(self):
        """**装配后的快照改不动**——那才是「冻结」"""
        import runtime.plugins.queen  # noqa: F401  # 登记 queen.escalation 实现

        ctx = freeze_plugin_context()
        with pytest.raises(TypeError):
            ctx.implementations["queen.escalation"] = lambda *a: None
        with pytest.raises(TypeError):
            ctx.types["x"] = None
        with pytest.raises(TypeError):
            ctx.extension_points["x"] = None
        # 读还是读得到
        assert "queen.escalation" in ctx.implementations


class TestFailClosed:
    def test_a_verify_plugin_without_a_context_stops_the_fulfillment(
        self, monkeypatch, mount_verify_box, run_box
    ):
        """**声明了核验插件却找不到装配快照 → 履约中止**，不静默跳过"""
        mount_verify_box(lambda view, params: None)
        monkeypatch.delitem(trig.PLUGIN_CONTEXT_REGISTRY, BOX_ID, raising=False)
        out, record = run_box()

        assert record["status"] == "failed"
        reason = record.get("error_reason") or ""
        assert "插件上下文" in reason, reason
        assert "不静默跳过" in reason or "核验不会执行" in reason, reason

    def test_a_box_without_a_verify_plugin_is_not_affected(
        self, run_box
    ):
        """没挂核验插件的盒子 → 不跑核验，也**不**因此中止"""
        definition = get_sample_definition()
        assert not [
            p for p in definition.plugins if p.extension_point == EXTENSION_VERIFY
        ], "这只盒子不该挂核验插件"
        out, record = run_box()
        assert record["status"] != "failed" or "插件上下文" not in (
            record.get("error_reason") or ""
        )


class TestVerdictContractIsStrict:
    def test_non_string_problems_are_refused(self):
        """`problems` 的元素必须是**能直接读懂的字符串**"""
        from runtime.plugins.engine import PluginContractError, check_return

        point = ExtensionPoint(
            id="v", host_kinds=("box",), return_contract="verdict"
        )
        with pytest.raises(PluginContractError):
            check_return(point, {"problems": [{"detail": "x"}]})
        with pytest.raises(PluginContractError):
            check_return(point, {"problems": [""]})

    def test_extra_keys_are_refused(self):
        """**不许有多余的键**（仓里「未知字段当场报错」那条纪律）"""
        from runtime.plugins.engine import PluginContractError, check_return

        point = ExtensionPoint(
            id="v", host_kinds=("box",), return_contract="verdict"
        )
        with pytest.raises(PluginContractError):
            check_return(point, {"problems": [], "还有别的": 1})


# ============================================================
# 六、失败的履约不跑核验
# ============================================================


class TestFailedRunDoesNotVerify:
    """**失败的履约不跑核验**——核验是「产出定案之后」的事"""

    def test_a_failed_run_never_calls_the_verify_plugin(self, monkeypatch, mount_verify_box, run_box):
        calls: list[int] = []

        def _counting(view, params):
            calls.append(1)
            return None

        mount_verify_box(_counting)

        def _boom(input_data):
            raise RuntimeError("第一跳故意失败")

        monkeypatch.setitem(SAMPLE_RUNNER._handlers, "sample_classify", _boom)
        out, record = run_box()

        assert record["status"] == "failed"
        assert not calls, "失败的履约仍然执行了核验插件"

    def test_the_shape_gate_also_skips_a_failed_run(self, monkeypatch, mount_verify_box, run_box):
        """形状闸同样只判「定案的产出」"""
        mount_verify_box(lambda view, params: None)

        def _boom(input_data):
            raise RuntimeError("第一跳故意失败")

        monkeypatch.setitem(SAMPLE_RUNNER._handlers, "sample_classify", _boom)
        out, record = run_box()
        reason = record.get("error_reason") or ""
        assert "产出不合产出契约" not in reason, reason


class TestAnEmptyVerdictIsNotAPass:
    """**空清单不许冒充「通过」**——通过只有一种写法：返回 None"""

    def test_an_empty_problem_list_is_refused(self):
        from runtime.plugins.engine import PluginContractError, check_return
        from core.plugins import ExtensionPoint

        point = ExtensionPoint(
            id="v", host_kinds=("box",), return_contract="verdict"
        )
        with pytest.raises(PluginContractError) as e:
            check_return(point, {"problems": []})
        assert "通过请返回 None" in str(e.value)
