"""tests.conftest - 跨测试文件共用的桩

为什么抽出 stub_compliant_llm：编排类测试需要一份"一定合规"的 LLM 产出。
各写各的必然漂移——一份 stub 改了格式，另一份还按老格式造，
最后挂掉的是没人改过的那组测试。

它按 prompt 里给出的原文句子现造，不赌 LLM 语义质量：
真实模型的产物质量由 TestMechanicalGates 真测（那组不 stub）。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

#: 我们是不是在**仓库里**（而不是装好的 site-packages 里）
#:
#: 仓里有一批守卫验的是「**仓库本身**」：根 README 的清单跟磁盘对不对、
#: 脚手架会不会写进真仓、打包清单长什么样。
#: 这些在装好的环境里**本来就不成立**（没有根 README、没有真仓可写）。
#:
#: **为什么不给它们一律 skip 了事**：装出来的 wheel 里带着 `tests`，
#: 人家在装好的环境里跑一遍 pytest，看到一片红，
#: 只会以为这个包坏了。所以它们得**明说自己不适用**，
#: 而不是红着装作「这里有 21 个问题」。
IN_CHECKOUT = (Path(__file__).resolve().parents[1] / "pyproject.toml").exists()

#: 装好的环境里跳过「只对仓库成立」的守卫
requires_checkout = pytest.mark.skipif(
    not IN_CHECKOUT,
    reason="这条守卫验的是仓库本身（根 README / 真仓 / 打包清单），装好的环境里不适用",
)

#: 有没有配 LLM 凭证
#:
#: 有一条测试**故意不 stub LLM**（它要验真模型那条路）。
#: 没配凭证时那条路走不通——那是环境问题，不是产品坏了。
HAS_LLM_CREDENTIALS = bool(
    os.environ.get("BEEOS_LLM_API_KEY")
    or (Path(__file__).resolve().parents[1] / ".env").exists()
)
requires_llm = pytest.mark.skipif(
    not HAS_LLM_CREDENTIALS,
    reason="这条测试要真 LLM（没 stub），没配凭证跑不了——环境问题，不是产品坏了",
)


def stub_compliant_llm(prompt: str, **kw) -> dict:
    """按 prompt 里的句子造一份逐句覆盖的"合规图"。

    edges 留空——_clean_graph 会按原文明写顺序自动补成链。
    node_id / trace_to / writes / reads / measures 这些字段名跟抽取腿的
    产物契约一一对应，写错就会被 _clean_graph 判成幻觉剔光。

    **每条内容句（[goal] / [fact]）都要有节点指向它**——
    覆盖率的分母就是这批句子，漏一句就判红。[title] 是名字，不抽节点。

    **roles 也要给**：句子的角色由模型判（机械层只守下限），
    缺了 roles 的输出会被抽取腿判成「模型没按要求履约」→ 中止。
    这里原样回抄 prompt 里的机械初判——测试关心的是机械层的行为。
    """
    nodes, goal, title = [], "", ""
    roles: dict[str, str] = {}
    tail = prompt.split("原文句子：")[-1]
    for line in tail.strip().split("\n"):
        m = re.match(r"(\S+)\s+\[(\w+)\]\s+(.*)", line.strip())
        if not m:
            continue
        sid, role, text = m.group(1), m.group(2), m.group(3)
        roles[sid] = role
        if role == "goal":
            goal = text
        elif role == "title":
            # [title] 是「这次要设计的东西的名字」，不是需求，不抽节点
            title = text
            continue
        nodes.append({
            "node_id": f"node_{len(nodes) + 1}", "action": text,
            "guard": "", "writes": [], "reads": [], "measures": [],
            "trace_to": sid,
        })
    return {"roles": roles, "goal": goal or title, "nodes": nodes, "edges": []}


def auto_roles(prompt: str) -> dict[str, str]:
    """从 prompt 的「原文句子：」段落里取出机械初判的角色

    测试桩默认不判角色（它只关心机械层的行为），所以这里原样回抄。
    **要测角色的语义判断，就在桩里显式给 roles。**
    """
    roles: dict[str, str] = {}
    tail = prompt.split("原文句子：")[-1]
    for line in tail.strip().split("\n"):
        m = re.match(r"(\S+)\s+\[(\w+)\]\s+(.*)", line.strip())
        if m:
            roles[m.group(1)] = m.group(2)
    return roles


# ============================================================
# LLM 桩：显式申请，不做 autouse
# ============================================================

def stub_llm_dispatch(prompt: str, **kw) -> dict:
    """兼容旧名字：当前仓里只剩一条桩（`stub_compliant_llm`）。

    旧 WMS 盒子已删，不再按 prompt 标记分流多条腿。
    """
    return stub_compliant_llm(prompt, **kw)


@pytest.fixture
def stub_llm(monkeypatch):
    """装上合规 LLM 桩（**显式**申请，不做 autouse）

    为什么不做 autouse：autouse 的执行顺序在 conftest 与模块之间并不可靠，
    而本仓有两组测试对 LLM 的要求正好相反——
    编排测试要桩，客户端重试测试要**真的** complete_json。
    靠顺序决定谁生效，迟早会静默错掉一边。
    """
    from runtime.support import llm

    monkeypatch.setattr(llm, "complete_json", stub_compliant_llm)
    return stub_compliant_llm




@pytest.fixture
def sample_package():
    """按业务盒子的接口装配测试夹具，不依赖当前启用的业务包。"""
    from types import SimpleNamespace

    from core.beebox import AssemblyReport, BeeBox
    from tests.fixtures.sample_box import SAMPLE_BEELINE, SAMPLE_BOX
    from tests.fixtures.sample_box.measure import COMPUTERS
    from tests.fixtures.sample_box.runner import SAMPLE_HANDLERS

    box = BeeBox(
        definition=SAMPLE_BOX,
        beeline=SAMPLE_BEELINE,
        handlers=SAMPLE_HANDLERS,
        report=AssemblyReport(box_id=SAMPLE_BOX.id),
    )
    return SimpleNamespace(BOX=box, COMPUTERS=COMPUTERS)


@pytest.fixture
def sample_box_registered(monkeypatch):
    """把夹具盒作为完整记录临时登记，测试完成时自动恢复。"""
    from bootstrap import registry
    from core.plugins import freeze_plugin_context
    from runtime.registry import RegisteredBox
    from tests.fixtures.sample_box import get_beeline, get_definition
    from tests.fixtures.sample_box.measure import COMPUTERS
    from tests.fixtures.sample_box.runner import RUNNER

    monkeypatch.setitem(
        registry._entries,
        "sample_box",
        RegisteredBox(
            definition=get_definition(),
            beeline=get_beeline(),
            runner=RUNNER,
            computers=COMPUTERS,
            plugin_context=freeze_plugin_context(),
        ),
    )
    return "sample_box"


@pytest.fixture
def restricted_box_registered(monkeypatch, sample_box_registered):
    """已注册但测试用户无权访问的盒子，区分越权和盒子不存在。"""
    from dataclasses import replace

    from bootstrap import registry

    entry = registry[sample_box_registered]
    definition = entry.definition.model_copy(update={"id": "restricted_box"})
    monkeypatch.setitem(registry._entries, definition.id, replace(entry, definition=definition))
    return definition.id


@pytest.fixture
def plugin_registry():
    """登记表是全局的——测试要把它恢复原样，否则互相污染"""
    from core import plugins as plugins_mod

    saved = (
        dict(plugins_mod.PLUGIN_TYPES),
        dict(plugins_mod.EXTENSION_POINTS),
        dict(plugins_mod.IMPLEMENTATIONS),
    )
    try:
        yield plugins_mod
    finally:
        plugins_mod.PLUGIN_TYPES.clear()
        plugins_mod.PLUGIN_TYPES.update(saved[0])
        plugins_mod.EXTENSION_POINTS.clear()
        plugins_mod.EXTENSION_POINTS.update(saved[1])
        plugins_mod.IMPLEMENTATIONS.clear()
        plugins_mod.IMPLEMENTATIONS.update(saved[2])


@pytest.fixture
def trusted_local_access(monkeypatch):
    monkeypatch.delenv("BEEOS_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("BEEOS_TRUSTED_LOCAL", "1")
    monkeypatch.delenv("BEEOS_ACCESS_PRINCIPALS", raising=False)
