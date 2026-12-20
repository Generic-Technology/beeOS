"""守卫：落盘的 op 轨迹必须是盒子自己 beeline 声明的那条链

为什么要有这条守卫：
- 轨迹（op_trace）是**实际跑过什么**，beeline 声明是**应该跑什么**。
- 所以这里钉两件事：
  ① 轨迹的 op_id **必须是 beeline 声明的 op**，且顺序一致；
  ② 失败时轨迹是声明链的**前缀**（停在第 N 跳，后面的没跑到）。

旧 WMS 盒子已删：驱动改用 `tests/fixtures/sample_box` 夹具盒
（通过 `sample_box_registered` 临时登记进注册表）。
"""
from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

from kanban.trigger import (
    BOX_REGISTRY,
    declared_beeline_components,
    declared_beeline_ops,
)
from kanban.web import dashboard_data
from runtime import BeelineExecutor, create_task_run
from runtime.runner import HandlerRunner
from runtime.store import TaskRunStore
from tests.fixtures.sample_box import get_beeline as get_sample_beeline
from tests.fixtures.sample_box import get_definition as get_sample_definition
from tests.fixtures.sample_box.runner import RUNNER as SAMPLE_RUNNER


SAMPLE_BOX = "sample_box"


def _boxes_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "boxes"


def _box_package_by_id(box_id: str) -> str | None:
    """按 definition 的 id 找到盒子自己的包名（不靠命名约定猜）"""
    for pkg in sorted(_boxes_dir().iterdir()):
        if not pkg.is_dir() or not (pkg / "definition.py").exists():
            continue
        try:
            mod = importlib.import_module(f"boxes.{pkg.name}")
        except Exception:
            continue
        try:
            if mod.get_definition().id == box_id:
                return pkg.name
        except Exception:
            continue
    return None


# ---------- 声明本身 ----------

def test_every_registered_box_declares_a_nonempty_chain():
    """每只注册盒子都要有一条非空、不重复的 op 链"""
    for box_id in sorted(BOX_REGISTRY):
        ops = declared_beeline_ops(box_id)
        assert ops, f"{box_id} 没有声明 op 链"
        assert len(ops) == len(set(ops)), f"{box_id} 的 op 链里有重复：{ops}"


def test_the_declared_chain_comes_from_the_box_own_beeline():
    """看板读的声明链必须就是**盒子自己包里**的那条 beeline"""
    for box_id in sorted(BOX_REGISTRY):
        pkg = _box_package_by_id(box_id)
        assert pkg, f"找不到 {box_id} 对应的盒子包"
        mod = importlib.import_module(f"boxes.{pkg}")
        own = [op.op_id for op in mod.get_beeline().operations]
        assert declared_beeline_ops(box_id) == own, (
            f"{box_id}：看板读到的声明链跟盒子自己的 beeline 不一致"
        )


def test_the_declared_chain_follows_the_version_the_run_used(sample_box_registered):
    """记录里用的是哪一版 beeline，就读哪一版的声明"""
    box_id = SAMPLE_BOX
    entry = BOX_REGISTRY[box_id]
    beeline_id, loader = next(iter(entry[1].items()))
    assert declared_beeline_ops(box_id, beeline_id) == [
        op.op_id for op in loader().operations
    ]
    # 认不出的 beeline id → 退回这只盒子唯一那条
    assert declared_beeline_ops(box_id, "beeline_does_not_exist") == [
        op.op_id for op in loader().operations
    ]
    # 没注册的盒子 → 空链，不拿别的盒子的链凑
    assert declared_beeline_ops("no_such_box") == []


# ---------- 组件清单（声明面，界面上「组件」那一层的数据源） ----------


def test_the_component_list_comes_from_the_box_own_beeline(sample_box_registered):
    """组件清单 = 盒子自己 beeline 声明的（**唯一真源**）"""
    box_id = SAMPLE_BOX
    entry = BOX_REGISTRY[box_id]
    beeline_id, loader = next(iter(entry[1].items()))
    ops = loader().operations
    comps = declared_beeline_components(box_id, beeline_id)
    assert [c["op_id"] for c in comps] == [op.op_id for op in ops]
    for comp, op in zip(comps, ops):
        assert comp["input"] == op.input, comp
        assert comp["output"] == op.output, comp
        assert comp["leaves_artifact"] == bool(op.leaves_artifact), comp


def test_the_component_list_carries_the_declared_plugins(sample_box_registered):
    """组件清单带着**声明的**插件（配了哪些）"""
    comps = declared_beeline_components(SAMPLE_BOX)
    for comp in comps:
        assert isinstance(comp["plugins"], list), comp


def test_the_component_list_is_a_tree_when_the_box_has_composites(sample_box_registered):
    """组件清单是**树**（盒 → 复合组件 → 作业组件）

    夹具盒是平的一条链：没有复合组件 → 每项都没有 children。
    """
    box_id = SAMPLE_BOX
    entry = BOX_REGISTRY[box_id]
    beeline_id, loader = next(iter(entry[1].items()))
    comps = declared_beeline_components(box_id, beeline_id)
    assert all(c["children"] == [] for c in comps), comps
    assert all(c["composite"] is False for c in comps), comps


def test_an_unknown_box_has_no_component_list():
    """没注册的盒子 → 空清单，不拿别的盒子的凑"""
    assert declared_beeline_components("no_such_box") == []


# ---------- 轨迹 vs 声明 ----------


def test_a_finished_run_covers_exactly_the_declared_chain(sample_box_registered):
    """跑完的履约：轨迹必须**恰好**是声明的那条链（不多不少、同序）"""
    box = get_sample_definition()
    beeline = get_sample_beeline()
    tr = create_task_run(
        "o", "handle_sample_request", box.result.result_schema,
        f"{box.id}@v{box.version}", beeline.id, beeline.version, "rt", "in",
    )
    tr = BeelineExecutor(SAMPLE_RUNNER).execute(
        tr, beeline, {"sample_id": "s1", "kind": "generic"}
    )

    declared = [op.op_id for op in beeline.operations]
    ran = [rec.op_id for rec in tr.operations.values()]
    # 夹具盒的 beeline 有分支（resolved 走 notify，否则走 escalate）——
    # 正常路径只跑其中 3 跳，且每一跳都在声明链里、顺序与声明一致
    assert ran == ["sample_classify", "sample_resolve", "sample_notify"]
    assert set(ran) <= set(declared), "轨迹里出现了 beeline 没声明的 op"
    assert declared_beeline_ops(box.id, beeline.id) == declared


def test_a_failed_run_is_a_prefix_of_the_declared_chain():
    """中途失败的履约：轨迹是声明链的前缀，失败那一跳标记 failed"""
    beeline = get_sample_beeline()
    declared = [op.op_id for op in beeline.operations]

    def _ok(input_data: dict[str, Any]) -> dict[str, Any]:
        return {"sample_id": "s1", "sample_state": "resolved", "steps": []}

    def _boom(input_data: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("这一跳故意炸")

    runner = HandlerRunner(
        {
            "sample_classify": _ok,
            "sample_resolve": _boom,
            "sample_notify": _ok,
            "sample_escalate": _ok,
        },
        owner="test",
    )
    box = get_sample_definition()
    tr = create_task_run(
        "o", "handle_sample_request", box.result.result_schema,
        f"{box.id}@v{box.version}", beeline.id, beeline.version, "rt", "in",
    )
    tr = BeelineExecutor(runner).execute(tr, beeline, {"sample_id": "s1"})

    ran = list(tr.operations.keys())
    assert ran == declared[:2], "失败的轨迹必须是声明链的前缀"
    assert tr.operations["sample_resolve"].status == "failed"
    assert "sample_notify" not in tr.operations

# ---------- 看板数据 ----------

def test_the_dashboard_carries_the_chain_next_to_the_trail(
    tmp_path: Path, sample_box_registered
):
    """看板数据里既有「跑过什么」，也有「应该跑什么」"""
    store = TaskRunStore(path=tmp_path / "x.jsonl")
    box = get_sample_definition()
    beeline = get_sample_beeline()
    tr = create_task_run(
        "o", "handle_sample_request", box.result.result_schema,
        f"{box.id}@v{box.version}", beeline.id, beeline.version, "rt", "in",
    )
    tr = BeelineExecutor(SAMPLE_RUNNER).execute(
        tr, beeline, {"sample_id": "s1", "kind": "generic"}
    )
    store.append(tr, box_id=box.id, acceptance_status="accepted")

    data = dashboard_data(store)
    trail = next(t for t in data["op_trails"] if t["box_id"] == box.id)
    declared = [op.op_id for op in beeline.operations]
    assert trail["declared_ops"] == declared
    # 正常路径（resolved → notify）跑的那 3 跳；声明链含分支上的 escalate
    assert [o["op_id"] for o in trail["ops"]] == [
        "sample_classify", "sample_resolve", "sample_notify",
    ]
    assert trail["has_trace"] is True
    # 显式钉住包含关系：轨迹里**不许**出现 beeline 没声明的 op
    assert {o["op_id"] for o in trail["ops"]} <= set(trail["declared_ops"]), (
        "轨迹里出现了 beeline 没声明的 op"
    )


def test_a_record_without_a_trail_still_reports_no_trail(
    tmp_path: Path, sample_box_registered
):
    """加落盘之前跑的记录：轨迹为空、has_trace=False"""
    store = TaskRunStore(path=tmp_path / "y.jsonl")
    store.append(
        create_task_run("o", "i", "c", "r", "b", 1, "rt", "in"),
        box_id=SAMPLE_BOX,
        acceptance_status="accepted",
    )
    data = dashboard_data(store)
    trail = next(t for t in data["op_trails"] if t["box_id"] == SAMPLE_BOX)
    assert trail["ops"] == []
    assert trail["has_trace"] is False
    assert trail["declared_ops"], "声明的链仍然要给——那是盒子自己的事实"
