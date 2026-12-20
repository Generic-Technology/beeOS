"""kanban.trigger - task 触发入口（trigger handler 的 kanban 侧实现）

看板侧的 task 触发入口：
任何履约盒子都通过接收 task 开始履约——本模块是这条链路的服务端：

  POST payload → 校验 box + task_type → create_task_run
  → BeelineExecutor.execute → evaluate_acceptance → store.append

PoC 取舍：同步执行（设计盒 7 op 毫秒级，POST 直接返回终态）。
真实 worker 接入后应异步化（POST 只落盘 triggered 状态）。
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

# beeline 住在盒子里（boxes/<box>/beeline.py）——它跟盒子是 1:1 且不可分割：
# 它引用的 schema id 全部来自本盒的 schemas.py，每个 op 的 handler 都在
# 本盒的 runner.py 里。顶层一个 beelines/ 目录会让人以为存在一种可复用的
# 跨盒路线，实际上一条都没有。
#
# 当前没有已注册的盒子（旧 WMS 7 只与小票盒已移除，等待 wxzm 新设计重建），
# 下面四张注册表因此都是空的；新盒子按 new_box 脚手架把自己登记进来。
from core import metrics as core_metrics
from core.beeline_models import Beeline
from core.fulfillment_scope import AssembledFulfillmentScope, assemble_fulfillment_scope
from core.models import BeeBoxDefinition, BoxFacts, FulfillmentScopeDeclaration, FieldDef, SchemaDef
from core.wiring import WiringView, wiring_of_scope
from fulfillment_scopes import (
    FULFILLMENT_SCOPE_REGISTRY,
    STANDALONE_BOXES,
    box_wiring,
    fulfillment_scope_display_name,
    fulfillment_scopes_of,
)
from core.beeline_models import Beeline
from runtime import BeelineExecutor, create_task_run, evaluate_acceptance
from runtime.acceptance import apply_acceptance_to_run
from runtime.contract import validate_payload
from runtime.handoff import HandoffError, assemble_handoff
from runtime.models import DECISION_HUMAN_REVIEW, TaskRunStatus
from core.plugins import PluginContext
from runtime.finalize import finalize_output
from runtime.plugins import (
    EXTENSION_ESCALATE,
    PluginFailure,
    abort_on_plugin_failure,
    call_plugins,
    record_plugin_execution,
)
from runtime.queen import default_escalation_decision
from runtime.runner import HandlerRunner
from runtime.store import TaskRunStore


# box_id → (definition 加载器, {beeline_id: beeline 加载器})
# 注册表为空 = 看板不显示、trigger 不接收。旧 WMS 7 只盒子与小票盒已移除，
# 新盒子（从 wxzm 起）按 new_box 脚手架登记进来。
BOX_REGISTRY: dict[
    str,
    tuple[Callable[[], BeeBoxDefinition], dict[str, Callable[[], Beeline]]],
] = {}

# box_id → 指标采集算法表。跟 BOX_REGISTRY 一一对应：
# 在这里注册一只盒子，就必须同时给出它的指标采集算法，
# 否则 definition.metrics 里声明的指标在看板上是拿不到的数字。
METRIC_COMPUTERS: dict[str, dict[str, core_metrics.Computer]] = {}

# box_id → 该盒自带的 op 实现。
# op 的执行代码住在 boxes/<box>/runner.py，不在 runtime/：
# 盒子必须带得走自己的实现，否则它只是个声明，不是可独立交付的单元。
# 内核（runtime/executor.py）只认分派协议，不认识任何一只盒子的 op。
RUNNER_REGISTRY: dict[str, HandlerRunner] = {}

#: box_id → 该盒装配时**冻结**的插件上下文（类型表 / 扩展点表 / 实现表的快照）
#:
#: **为什么每盒一份**：盒子可以在 import 时登记自己的业务插件类型，
#: 那张全局表对每只盒子不一定一样。
#: 运行时**只认装配结果**——装配期验过的那份，必须就是运行时跑的那份
#: （否则「装配时存在的实现」运行时不保证在，装配期的校验就白做了）。
PLUGIN_CONTEXT_REGISTRY: dict[str, PluginContext] = {}

# ~~Box 元信息（展示位）~~
#
# 原先这里有一张 BOX_META 表，写着每只盒子的 display_name / value_stream /
# role / feeds_into。展示位搬回了各盒自己的 definition；
# **接线（交接/反馈/归档）在 2026-11-06 又搬了一次**——
# 搬进了**协作边界声明**（`fulfillment_scopes/<边界>/`）。
#
# 为什么接线不跟着盒子走：接线是**协作边界**的事实，不是「这只盒子是什么」的一部分。
# 盒子自己那份只声明了 5 条交接，真实链路有 8 条——差的 3 条藏在编排脚本里。
# 照抄那份 = 协作边界声明号称是唯一事实源，而它其实不是。

def _decide_escalation_via_plugin(
    box_id: str,
    definition: BeeBoxDefinition,
    task_run: Any,
    failed_rules: list[dict[str, Any]],
) -> dict[str, Any]:
    """按**盒级插件**做一次升级决策

    规则住在**插件参数**里（`definition.plugins` 那个 `queen_escalation`），
    runtime 只做通用求值——runtime 不认识任何业务词。

    **返回完整决策对象**（理由 / 命中的规则 / 用不上的规则都在里面），
    不光一个词——「用不上的规则必须看得见」是 queen 自己的纪律。

    **插件失败 → 抛 `PluginFailure`**：宿主要据此中止履约（不降级）。
    """
    bindings = [
        b for b in definition.plugins if b.extension_point == EXTENSION_ESCALATE
    ]
    if not bindings:
        # **盒子没声明升级决策插件** → 按默认口径处理（交给人）
        return default_escalation_decision()

    context = PLUGIN_CONTEXT_REGISTRY.get(box_id)
    if context is None:
        # **fail closed**：声明了升级决策插件，却找不到装配快照 →
        # 声明的规则**根本没法求值**，静默走默认分支等于让读者
        # 以为「盒子没写规则」，而真因是「上下文丢了」。
        raise PluginFailure(
            bindings[0].id,
            EXTENSION_ESCALATE,
            RuntimeError(
                f"盒子声明了升级决策插件 {bindings[0].id!r}，"
                f"但找不到它的插件上下文（装配快照）——规则没法求值"
            ),
        )
    try:
        decisions = call_plugins(
            context,
            definition.plugins,
            extension_point=EXTENSION_ESCALATE,
            source={
                "result": task_run.result or {},
                "failed_rules": list(failed_rules),
            },
        )
    except PluginFailure as failure:
        # **插件自己坏了**（不是「它判了不用人看」）→ 留痕
        for b in bindings:
            record_plugin_execution(
                task_run,
                plugin_id=b.id,
                extension_point=EXTENSION_ESCALATE,
                status="failed",
                error=str(failure.cause),
                error_kind="plugin_error",
            )
        raise
    for b in bindings:
        record_plugin_execution(
            task_run,
            plugin_id=b.id,
            extension_point=EXTENSION_ESCALATE,
            status="completed",
        )
    if not decisions:
        # **没挂升级决策插件** → 按「升级 = 交给人」处理
        # （runtime 不许自己决定不升级）。
        return default_escalation_decision()
    return decisions[0]

def box_meta(box_id: str) -> dict[str, str]:
    """盒子的展示元信息（未注册盒子返回空 dict）

    **来源是盒子自己的 definition，不是看板**。
    展示位是业务知识，住在 `kanban/` 的话，换掉看板这只盒子
    就不知道自己是什么。
    看板读它，不拥有它。

    **接线不在这里**：接线是**协作边界**的事实（`box_wiring()`）。
    """
    entry = BOX_REGISTRY.get(box_id)
    if entry is None:
        return {}
    definition = entry[0]()
    return {
        "display_name": definition.display_name,
        "value_stream": definition.value_stream,
        "role": definition.role,
        # **归属哪个协作边界**——从协作边界声明派生，不是盒子自己写的。
        #
        # 以前前端读 `meta.domain`，而这里**从来没有这个字段**：
        # 于是详情面板那一行永远是空的——**静默失效**，
        # 没有任何一条报错说「这行该有值却没有」。
        "fulfillment_scope": (fulfillment_scopes_of(box_id) or [""])[0],
    }


def registered_box_ids() -> set[str]:
    """已注册（看板可见 / 可触发）的 box_id 集合"""
    return set(BOX_REGISTRY)


def box_maturity(box_id: str) -> str:
    """盒子的成熟度：live（能跑）| skeleton（判据已声明，腿还没实现）

    声明住在 `ResultDef.maturity`——**产出契约**的属性，不是看板属性。
    看板读它来标「未实现」，但不拥有它：一只盒子换到别的看板，
    「它还没实现」这个事实不会跟着丢。
    """
    entry = BOX_REGISTRY.get(box_id)
    if entry is None:
        return ""
    return entry[0]().result.maturity


def _load_beeline(box_id: str, beeline_id: str | None):
    """取这只盒子那次运行用的 beeline（取不到就 None）

    `beeline_id` 是那一次运行用的 beeline——优先按它取，
    因为一只盒子可能有多版 beeline，取错版本就说错了「应该跑哪几跳」。
    """
    entry = BOX_REGISTRY.get(box_id)
    if entry is None:
        return None
    loaders: dict[str, Callable[[], Beeline]] = entry[1]
    loader = None
    if beeline_id and beeline_id in loaders:
        loader = loaders[beeline_id]
    elif len(loaders) == 1:
        loader = next(iter(loaders.values()))
    if loader is None:
        return None
    try:
        return loader()
    except Exception:
        # 声明读不出来就返回空——看板照实说「读不到声明」，
        # 不用别处的版本凑一条「看起来对」的链。
        return None


def declared_beeline_components(
    box_id: str, beeline_id: str | None = None
) -> list[dict[str, Any]]:
    """这只盒子声明的**组件清单**（按 beeline 声明的顺序）

    **来源是盒子自己的 beeline，不是看板的一张表**。
    组件链是「这只盒子应该跑哪几块」的事实，住在盒子里；
    看板读它，不拥有它——换掉看板这只盒子照样知道自己该跑哪几块。

    为什么要单独给一份「声明」：落盘的 op_trace 是**实际跑过什么**，
    失败时会比声明短一截（停在 dev_code，后面的两跳没跑到）。
    只给轨迹，读者会把「少了两跳」误读成「这只盒子只有两跳」。

    **每一项是什么**：

    | 字段 | 答什么 | 为什么在这 |
    | --- | --- | --- |
    | `op_id` | 组件是哪一块 | 组件 = 一跳 → 组件 id 就是这一跳的 id |
    | `input` / `output` | 这一块**吃什么、吐什么**（schema id） | 接口契约——组件这一层**唯一多出来的信息** |
    | `leaves_artifact` | 这一块成功后会**留下东西**吗 | 声明事实（副作用落在哪一块，读者要看得见） |
    | `plugins` | 这一块**配了**哪些插件 | **声明面**——跟落盘的 `plugin_trace`（执行面）是两件事 |

    **声明面 ≠ 执行面**：这里说「配了」，`plugin_trace` 说「这次跑了」。
    两份事实都在看板手里，才能对出「**配了但没跑**」。
    """
    beeline = _load_beeline(box_id, beeline_id)
    if beeline is None:
        return []

    def node(op) -> dict[str, Any]:
        """一个组件节点（**递归**：复合组件带 children）"""
        item = {
            "op_id": op.op_id,
            "input": op.input,
            "output": op.output,
            "leaves_artifact": bool(op.leaves_artifact),
            "plugins": [
                {"id": b.id, "extension_point": b.extension_point}
                for b in op.plugins
            ],
            # **复合组件**（盒内的一段）：它自己是一层，
            # 里面的组件是它的 children（递归组合 M8）。
            "children": [node(c) for c in op.children],
            # 这一层是不是复合组件（界面要缩进它）
            "composite": bool(op.children),
        }
        return item

    return [node(op) for op in beeline.operations]


def declared_beeline_ops(box_id: str, beeline_id: str | None = None) -> list[str]:
    """这只盒子声明的 op 链（按 beeline 声明的顺序）

    **来源是盒子自己的 beeline，不是看板的一张表**。
    op 链是「这只盒子应该跑哪几跳」的事实，住在盒子里；
    看板读它，不拥有它——换掉看板这只盒子照样知道自己该跑哪几跳。

    为什么要单独给一份「声明」：落盘的 op_trace 是**实际跑过什么**，
    失败时会比声明短一截（停在 dev_code，后面的两跳没跑到）。
    只给轨迹，读者会把「少了两跳」误读成「这只盒子只有两跳」。

    `beeline_id` 是那一次运行用的 beeline——优先按它取，
    因为一只盒子可能有多版 beeline，取错版本就说错了「应该跑几跳」。
    """
    beeline = _load_beeline(box_id, beeline_id)
    if beeline is None:
        return []
    # **整棵树**（递归组合 M8）：复合组件的子节点也要算进来——
    # 「应该跑哪几跳」包括复合组件里的那些跳。
    return [op.op_id for op in beeline.all_operations()]


def box_fulfillment_scopes(box_ids: Iterable[str]) -> dict[str, list[str]]:
    """按协作边界分组盒子——**成员来自协作边界声明**（唯一事实源）

    协作边界成员住在 `fulfillment_scopes/<边界>/` 的声明里（`FulfillmentScopeDeclaration.boxes`）。
    **不再从各盒自己的声明派生**——
    协作边界归属也是协作边界声明的事实；盒子自己那份已经退休，两边并存必然漂。

    `""`（不在任何协作边界里）单独归到「未归范围」，不假装它属于某个协作边界。
    """
    wanted = set(box_ids)
    groups: dict[str, list[str]] = {}
    for domain_id, declaration in FULFILLMENT_SCOPE_REGISTRY.items():
        members = [b for b in declaration.boxes if b in wanted]
        if members:
            groups[domain_id] = members
    # 没进任何协作边界的盒子（包括显式独立的）归到「未归范围」
    unassigned = [b for b in box_ids if b not in _all_domain_members()]
    if unassigned:
        groups[""] = sorted(unassigned)
    return {k: groups[k] for k in sorted(groups)}


def _all_domain_members() -> set[str]:
    """全部协作边界声明里的盒子（并集）"""
    out: set[str] = set()
    for declaration in FULFILLMENT_SCOPE_REGISTRY.values():
        out.update(declaration.boxes)
    return out


def fulfillment_scope_names() -> dict[str, str]:
    """协作边界 id → **给人看的名字**（声明里的 `display_name`）

    id 是机器用的（URL、API、接线），名字是给人看的。界面上摆 id 有两个毛病：

    1. 协作边界的 id 看不出它是**协作边界**还是别的东西——
       盒子的 `value_stream` 可能正好也叫同一个名字，
       同一个词在同一页上指两件事；
    2. 协作边界自己已经声明了 `display_name`（如「WMS 仓储」），
       **声明了却没人读**——等于白写。

    所以接口把名字一起给出去：前端摆名字，id 只留在 URL 和接线里。
    没有名字的（`display_name` 空）不进来——前端会退回 id，不会显示空白。

    名字怎么来的只有一处说了算：`fulfillment_scopes` 里的
    `fulfillment_scope_display_name`（声明层）。这里只是把它摊平成一张表。
    """
    return {
        scope_id: fulfillment_scope_display_name(scope_id)
        for scope_id, declaration in FULFILLMENT_SCOPE_REGISTRY.items()
        if declaration.display_name
    }


def fulfillment_scope_layout(fulfillment_scope: str) -> dict[str, Any]:
    """一个**协作边界**的布局：谁在圆心、环上什么顺序、有哪两类边

    **全部从协作边界声明推导，没有表、没有写死的中心。**

    平铺的看板把接线扔了：读者看不出哪只是终点、哪两只之间有交接。
    这些信息服务端早就算出来了，画出来等于把已有的东西用上。

    规则（都跟「WMS」「system box」这些具体名字无关）：

    - **中心 = 唯一汇点**：边界内出度 0 且入度 > 0。恰好一个才成立；
      零个或多个都**不猜**，`center=None` 且 `reason` 说清楚，退回平铺。
      今天 WMS 协作边界推导出来恰好是 system box，但推导规则跟它无关——
      写死 `center = "wms_system_box"` 就等于在看板层声明了业务事实，
      跟 BOX_META 一模一样的病，只是换了张脸。
    - **两类边**：指向中心的边是**累积**（这次产出进档案），
      其余边界内边是**交接**（交出去让下一只验）。混成一条就看不出
      「流水线」和「记账」是两件事。
    - **环序**：交接边的拓扑序，同层按 box_id 字母序（稳定）。

    **依据是协作边界声明**——
    接线事实只有一份（`fulfillment_scopes/<边界>/`）。
    """
    return _layout_from_map(fulfillment_scope_wiring(fulfillment_scope))


# 「全部范围」哨兵，与前端 ALL_SCOPES 一致。
# 它**不是**一个协作边界：它没有成员表。
ALL_SCOPES = "__all__"


# ===== Map（BeeBox Map）=====
#
# Map是**派生**的：唯一事实源是**协作边界声明**（协作边界归属 + 接线），
# 这里把它推成一份**可复用的结构**，而不是看板内部的一种画法。
# 画布上的虚线边界只是它的一张照片。
#
# 「再手写一张协作边界接线表」= 第二份事实 = 必然漂，而且漂了不报错。
# 所以Map永远从协作边界声明推；想让Map变，就去改协作边界声明。


def box_facts() -> dict[str, BoxFacts]:
    """注册表里每只盒子的**事实**（协作边界装配器要的那些）

    **core 不认识注册表，也不认识任何一只盒子**——
    由这里把盒子抄成 `BoxFacts` 再交给协作边界装配器。
    """
    facts: dict[str, BoxFacts] = {}
    for bid in registered_box_ids():
        d = BOX_REGISTRY[bid][0]()
        facts[bid] = BoxFacts(
            box_id=bid,
            task_types=tuple(t.type for t in d.task),
            task_schemas={t.type: t.task_schema for t in d.task},
            result_schema=d.result.result_schema,
            schemas={s.id: s for s in d.schemas},
        )
    return facts


def fulfillment_scope_assemblies() -> dict[str, AssembledFulfillmentScope]:
    """把每个协作边界**装配一遍**——装配期就报错

    协作边界声明是手写的（成员 + 边 + 规则），手写就会写错；
    而协作边界声明错了的代价特别大：**看板照常渲染**，图看起来完全正常。
    所以这里当场拒。
    """
    facts = box_facts()
    return {
        domain_id: assemble_fulfillment_scope(declaration, facts)
        for domain_id, declaration in FULFILLMENT_SCOPE_REGISTRY.items()
    }


def fulfillment_scope_wiring(fulfillment_scope: str) -> WiringView:
    """一个**协作边界**的接线投影——**从协作边界声明派生**"""
    assemblies = fulfillment_scope_assemblies()
    assembled = assemblies.get(fulfillment_scope)
    if assembled is None:
        return WiringView(
            scope=fulfillment_scope,
            reason=f"没有这个协作边界：{fulfillment_scope}",
            reason_code="empty",
        )
    return assembled.wiring


def scope_wiring(scope: str) -> WiringView:
    """一个**范围**的接线投影。横跨多个协作边界 → 没有图，给一句能读懂的原因。"""
    if scope == ALL_SCOPES:
        assemblies = fulfillment_scope_assemblies()
        scopes = {
            scope_id: list(a.declaration.boxes)
            for scope_id, a in assemblies.items()
        }
        # 「未归范围」的独立盒子也是这个范围的一部分——把它们补进分组，
        # 否则「全部范围」会退化成只剩一个协作边界的形状（例如把独立盒丢掉）。
        unassigned = [
            b for b in registered_box_ids() if b not in _all_domain_members()
        ]
        if unassigned:
            scopes[""] = sorted(unassigned)
        wirings = {scope_id: a.wiring for scope_id, a in assemblies.items()}
        return wiring_of_scope(scope, scopes, wirings)
    return fulfillment_scope_wiring(scope)


def _layout_from_map(m: WiringView) -> dict[str, Any]:
    """Map → 看板的布局 dict（形状不变，只是多了一个来源）

    **`shape` 告诉前端这是哪种形状**：
    `"ring"` = 环（源盒在环上相邻，相邻即有交接），
    `"star"` = 放射（源盒之间没有交接，**不能**摆在环上相邻的位置）。
    前端按它选画法——画错了就是在暗示不存在的接线关系。
    """
    return {
        "scope": m.scope,
        "layout": "radial" if m.drawable else "flat",
        "reason": m.reason,
        "reason_code": m.reason_code,
        "shape": m.shape,
        "center": m.center,
        "ring": list(m.ring),
        "handoffs": [list(e) for e in m.handoffs],
        "feeds_center": list(m.feeds_center),
        "feedback": [list(e) for e in m.feedback],
        "boxes": list(m.boxes),
    }


def scope_layout(scope: str) -> dict[str, Any]:
    """一个**范围**（不一定是单个协作边界）的布局

    「视图」和「范围」是两个独立的轴：网格/拓扑由读者选，范围只决定看哪些盒子。
    所以这里必须能回答「全部范围」这种跨边界范围——以前没有这种情况，
    是因为点范围 chip 顺手把视图也换了，两个轴被焊死成一个。

    **跨边界范围一律不出环，而且这不是偷懒**：见 `_layout_for` 里
    multi_domain 那段，边界内唯一汇点的规则跨了几条互不相干的流水线之后
    就不成立了，硬凑一个中心等于替业务声明一条不存在的拓扑。
    """
    return _layout_from_map(scope_wiring(scope))


def order_boxes_by_flow(box_ids: Iterable[str]) -> list[str]:
    """按业务流向排盒子：产出方在前，消费方在后（需求捕获 → 业务建模）

    顺序从**协作边界声明的边**推导，不按 box_id 字母序也不按注册顺序。
    字母序会把 wms_design_box 排在 wms_requirement_box 前面，
    而实际流程正好相反；注册顺序则只是开发历史的偶然（谁先加谁在前）。

    稳定：同一层内保持传入顺序（Kahn 分层取出，不做字典序重排）。

    **只排 `handoff` 与 `archive`，不排 `feedback`**：闭环的边塞进线性列表就成环，
    而成环时本函数会**静默**收尾成任意顺序。这个列表答的是
    「按流水线顺序排一遍」，而流水线是线性的——闭环不在这个问题里。
    闭环由 `fulfillment_scope_layout` 单独处理：反馈边画成环上闭环，不参与排序。
    兜底：边声明成环时不抛错，剩下的按传入顺序收尾——看板不能白屏。

    **`archive` 边要算进来**：它是「这一环的产物进档案」——
    档案盒（协作边界的汇点）是这条流的**终点**，名册上它该排在最后。
    只算交接边的话，档案盒没有任何交接入边，会被排到第一层，
    名册就成了「档案盒、需求盒、设计盒……」——**顺序反了，而且没人会报错**。

    **入参先 sorted**：本函数的结果不该依赖调用方传进来的迭代顺序。
    `registered_box_ids()` 返回的是 set，而 Python 的字符串哈希按进程
    随机化——直接把 set 传进来，同层里哪只盒子排前面会随进程重启而变。
    后果是看板顺序随机抖动，而且**没有任何东西会报错**：页面照常渲染，
    只是盒子换了位置。排序收在这里，是为了让「传 set 还是传 list」不再
    是个调用方得记着的隐含约定。
    """
    ids = sorted(box_ids)
    # preds[b] = 哪些盒子把产出投给 b（b 的上游）
    #
    # **依据是协作边界声明的边**——
    # 协作边界声明是唯一事实源。而且它比盒子自己那份旧接线声明**多 3 条真实交接**
    # （需求→测试、设计→测试、开发→运维），所以这个顺序更接近真实流水线。
    preds: dict[str, set[str]] = {b: set() for b in ids}
    for declaration in FULFILLMENT_SCOPE_REGISTRY.values():
        for edge in declaration.edges:
            if edge.kind.value == "feedback":
                continue  # 闭环会把线性列表变成环
            if edge.from_box in preds and edge.to_box in preds:
                preds[edge.to_box].add(edge.from_box)

    ordered: list[str] = []
    placed: set[str] = set()
    remaining = list(ids)
    while remaining:
        ready = [b for b in remaining if preds[b] <= placed]
        if not ready:
            # 环：剩下的按原顺序收尾，不死循环
            ordered.extend(remaining)
            break
        for b in ready:
            ordered.append(b)
            placed.add(b)
        remaining = [b for b in remaining if b not in placed]
    return ordered


class TriggerError(ValueError):
    """task 触发校验失败（box 未知 / task_type 未注册 / beeline 不匹配）"""


# 一张 1x1 的 JPEG（示例投料里的「图片」就是它）
_TINY_JPEG_DATA_URL = (
    "data:image/jpeg;base64,"
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
    "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAA"
    "AAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AKp//2Q=="
)


def _sample_field(field: FieldDef, schemas: Any = None) -> Any:
    """按 FieldDef 生成示例值（payload 骨架）

    **`ref:` 字段要按目标形状生成整份对象**，不能给空 dict：
    空 dict 不满足 ref 的必填字段，契约校验会拒——
    于是看板给出的示例是一份**投不出去的东西**。
    用户照着示例投，得到的是一句看不懂的契约错误。
    """
    if field.media:
        # 媒体字段的示例值必须是一张**真的**图。
        #
        # 给个空串或占位符的话，示例投料就**投不出去**——
        # 契约闸会拒（media 字段的值必须是 data URL 或 http 直链），
        # 于是看板上的「填入示例」给的是一份投出去就报错的东西。
        # 1x1 的 JPEG：格式合法，够过契约闸；至于它读不出什么，
        # 由盒子的核对跳如实报错（那张图里本来就没有分数）。
        return _TINY_JPEG_DATA_URL
    if field.type == "string":
        # **空串不是示例值**（2026-11-05 改）
        #
        # 以前这里给空串，于是**兜底生成**的示例投料必被拒：
        # - 契约闸拒（必填字段不许空）
        # - 更早一步就拒：`subject_ref_field` 必须能取出**非空 id 串**，
        #   空串 = 「这次履约归不到任何工作单元」，intake 直接不收
        #
        # 当时没被发现，是因为**有手写示例的那几只盒子**（学习协作边界 3 只 +
        # 设计盒）都绕过了这一层；没手写示例的 4 只 WMS 盒
        # （analysis / development / ops / testing）全靠兜底生成，
        # 于是在看板上「填入示例」给的是一份**投出去就报错**的东西。
        #
        # 给一个非空、带字段名的值：至少**投得出去**，
        # 而且一眼看得出这是示例（`demo-xxx`）。
        # 内容合不合适是**业务**的事——那由手写的 `_EXAMPLE_PAYLOADS` 管，
        # 兜底生成只负责「不投不出去」。
        return f"demo-{field.name}"
    if field.type == "integer":
        return 0
    if field.type == "number":
        return 0.0
    if field.type == "boolean":
        return True
    if field.type == "enum":
        # **有取值表就给一个真值**：示例投料必须**投得出去**。
        # 占位符 "<enum>" 过不了契约校验（枚举值不在合法取值表里），
        # 于是看板上那份示例是一份投出去就被拒的东西。
        # 取值表没声明时（不约束取值）才退回占位符。
        if field.values:
            return field.values[0]
        return "<enum>"
    if field.type == "array":
        return [_sample_field(field.items, schemas)] if field.items else []
    if field.type == "object":
        return {p.name: _sample_field(p, schemas) for p in (field.properties or [])}
    if field.type.startswith("ref:"):
        target = _resolve_schema(field.type[len("ref:"):], schemas)
        if target is None:
            return {}
        return {f.name: _sample_field(f, schemas) for f in target.fields}
    return None


def _resolve_schema(schema_id: str, schemas: Any) -> Any:
    """按 id 找 schema（ref: 的目标只在本盒的 schemas 里）"""
    if not schemas:
        return None
    if isinstance(schemas, dict):
        found = schemas.get(schema_id)
        return found if isinstance(found, SchemaDef) else None
    for s in schemas:
        if isinstance(s, SchemaDef) and s.id == schema_id:
            return s
    return None


# 手写示例（演示效果优于 schema 骨架）；缺省回退到 schema 生成。
# 当前没有已注册的盒子，表为空；新盒子按 (box_id, task_type) 在这里登记示例。
_EXAMPLE_PAYLOADS: dict[tuple[str, str], dict[str, Any]] = {}


def _payload_kind(schema) -> str:
    """投料框形态：由 task_schema 的形状决定，不在前端硬编码

    - 有字段声明 media="image" → "media"（投料框是图片上传，不是文本框）
    - 必填字段里有 array / object / ref → "json"（嵌套结构，文本框会毁掉它）
    - 否则全是标量 → "text"（纯文本直接打字，别套一层 JSON 编辑器）

    media 优先于 json：小票那种「一张照片 + 一段备注」应该是 media，
    因为备注是可选的，真正的输入是图。
    """
    if schema is None:
        return "json"
    if any(f.media for f in schema.fields):
        return "media"
    has_complex = any(
        f.required and (f.type in ("array", "object") or f.type.startswith("ref:"))
        for f in schema.fields
    )
    return "json" if has_complex else "text"


def media_fields(schema) -> list:
    """schema 里声明为媒体的字段（投料口按它决定接收几张图）"""
    if schema is None:
        return []
    return [f for f in schema.fields if f.media]


def resolve_text_intake(
    box_id: Optional[str] = None,
    task_type: Optional[str] = None,
) -> tuple[str, str]:
    """解析「一段自然语言」该投给哪只盒子的哪个 task

    按**能力**解析（谁吃 text），不按 id 硬编码。以前这里是写死
    wms_requirement_box + capture_business_requirement 的——那等于让
    调用方知道某一只盒子的 task 类型名，盒子就不再是可插拔单元：
    加一只吃自然语言的新盒，这条路不会跟着它走。

    解析规则：
    - box_id 和 task_type 都给了 → 直接用（调用方明确指定）
    - 只给 box_id → 该盒第一个 payload_kind == "text" 的 task
    - 都没给 → 全注册表里吃 text 的 task；有且仅有一个就用它，
      有多个说明调用方必须指明（不猜——猜错会把业务表述投进错误的盒子）
    """
    if box_id is not None and task_type is not None:
        return box_id, task_type

    if box_id is None:
        candidates: list[tuple[str, str]] = []
        for bid in BOX_REGISTRY:
            candidates.extend(
                (bid, t.type) for t in _text_tasks(bid)
            )
        if not candidates:
            raise TriggerError(
                "no registered box accepts plain text input"
            )
        if len(candidates) > 1:
            raise TriggerError(
                "several registered boxes accept plain text "
                f"({['/'.join(c) for c in candidates]}); "
                "specify box_id and task_type"
            )
        return candidates[0]

    tasks = _text_tasks(box_id)
    if not tasks:
        raise TriggerError(
            f"box {box_id!r} has no task taking plain text input "
            f"(available: {[t.type for t in BOX_REGISTRY[box_id][0]().task]})"
        )
    return box_id, tasks[0].type


def _text_tasks(box_id: str):
    """该盒所有**显式声明**吃自然语言的 task（按声明顺序）

    这里读的是 `TaskDef.accepts_free_text`，不是 `_payload_kind`。
    `_payload_kind` 答的是「投料框渲染成文本框还是 JSON 编辑器」，
    形状上像文本框不等于业务上吃自然语言——详见 core.models.TaskDef。
    """
    entry = BOX_REGISTRY.get(box_id)
    if entry is None:
        raise TriggerError(f"unknown box_id: {box_id!r}")
    definition = entry[0]()
    return [t for t in definition.task if t.accepts_free_text]


def list_task_entries(box_id: str) -> list[dict[str, Any]]:
    """列出某 box 可接收的 task 入口（task_type + 触发说明 + 示例 payload + 内部工位）

    看板单盒视图用来渲染触发面板和盒子内部的 beeline 工位图。
    box 未注册返回空列表。
    """
    entry = BOX_REGISTRY.get(box_id)
    if entry is None:
        return []
    get_definition, beeline_loaders = entry
    definition = get_definition()
    entries = []
    for task in definition.task:
        schema = definition.get_schema(task.task_schema)
        sample = _EXAMPLE_PAYLOADS.get((box_id, task.type))
        if sample is None:
            sample = (
                {f.name: _sample_field(f, definition.schemas) for f in schema.fields}
                if schema is not None
                else {}
            )
        beeline_loader = beeline_loaders.get(task.beeline_id)
        beeline_ops = (
            [op.op_id for op in beeline_loader().operations]
            if beeline_loader is not None
            else []
        )
        entries.append({
            "task_type": task.type,
            "trigger": task.trigger,
            "sample_payload": sample,
            "beeline_ops": beeline_ops,
            "payload_kind": _payload_kind(schema),
            # **这个 task 吃不吃自然语言**——盒子自己声明的，不是推的
            # （跟 `box_manifest()` 里那个字段同源：一个声明，两处读）。
            #
            # 总览页的「任务描述」输入框靠它找得到投给谁：
            # 按**能力**找盒子，不按 id 硬编码（跟 resolve_text_intake 同一口径）。
            "accepts_free_text": bool(task.accepts_free_text),
            # media 形态时投料口要知道收哪个字段、要不要多张
            "media_fields": [
                {
                    "name": f.name,
                    "media": f.media,
                    # 投料口按它决定「能收什么格式」。前端不自己列清单——
                    # 换只盒子支持别的格式，看板一个字都不用改。
                    "accept": f.accepted_media_types(),
                }
                for f in media_fields(schema)
            ],
            # **投料口表单要用的字段清单**。
            #
            # 为什么 media 形态需要它：以前 media 投料口只交图片本身，
            # 图片之外的字段一个都投不进去——「拍一张作业照，再补一句备注」
            # 这种最自然的用法做不了。
            #
            # 字段形状归 schema 所有：前端照着这份清单渲染输入框，
            # **不自己猜字段叫什么、是什么类型**。猜一次就多一份会漂的真相。
            "fields": [
                {
                    "name": f.name,
                    "type": f.type,
                    "required": f.required,
                    "media": f.media,
                    "description": f.description or "",
                    "values": list(f.values) if f.values else None,
                    "item_type": (f.items.type if f.items else None),
                }
                for f in (schema.fields if schema else [])
            ],
        })
    return entries


def _hop(box_id: str) -> dict[str, str]:
    """价值流上的一跳：id + 显示名。显示名跟着 id 一起出，
    前端单盒过滤时手上只有一只盒的名字表，让它自己补下游名字会露出原始 id。"""
    return {"id": box_id, "name": box_meta(box_id).get("display_name", box_id)}


def box_manifest(box_id: str) -> dict[str, Any]:
    """盒子的完整自描述——它作为独立 API 单元时对外的全部契约

    五个组件在这里各自成形，正好是看板五栏的投影：
      task   → TASK IN 能接什么（类型 / schema / 必填 / 触发说明）
      beeline→ BEELINE 跑哪条程序（id + 版本 + op 清单）
      result → ARTIFACTS OUT 产出什么（形态 / schema / 字段 / 判据 / 例外）
      acceptance 在 result 里，不另起一节
      box_context（含 metrics）→ BOX CONTEXT 底座

    为什么要这么一份东西：要把 beeBox 当作可独立提供的 API 单元，
    调用方就得能在**不读源码、不看看板**的前提下知道这只盒子是什么、
    怎么调它、它会吐出什么。以前的声明散在 definition / 看板 /
    measure.py 三处，调用方要凑齐得先读完整个 kanban 包。

    records 传 None 表示「还没跑过」，metrics 里的 actual 会是 None。
    """
    entry = BOX_REGISTRY.get(box_id)
    if entry is None:
        return {}
    get_definition, beeline_loaders = entry
    definition = get_definition()
    result = definition.result

    tasks = []
    beelines = []
    for task in definition.task:
        schema = definition.get_schema(task.task_schema)
        tasks.append({
            "type": task.type,
            "schema": task.task_schema,
            "beeline_id": task.beeline_id,
            "beeline_version": task.beeline_version,
            "trigger": task.trigger,
            "payload_kind": _payload_kind(schema),
            # **投料能不能直接是一段自由文本**——盒子自己声明的，不是推的。
            # 以前调用方读到 manifest 不知道自己能不能直接 POST 一段自然
            # 语言进去——那个能力在 HTTP 层的 /api/structure 里，不在任何
            # 声明里。读不到就只能试一次，而试错会把业务表述投进错误的盒子
            # （resolve_text_intake 遇到多个候选时是拒绝而不是猜，但拒绝对
            # 调用方来说和「不支持」长得一模一样）。
            #
            # 报 task 的声明值，不报 `_payload_kind`：payload_kind 是投料框
            # **长什么样**，这里是**能不能直接喂人话**。wms_system_box 的
            # 投料全是非必填标量，形状上是文本框，但它不吃业务表述——
            # 报成 true 就等于告诉调用方「把需求描述发这儿」，然后我们
            # 去拿它当观测地址解析。
            "accepts_free_text": task.accepts_free_text,
            # write 这一步今天到底能不能单独做。**如实标注，别假装有三个动词**：
            # POST /api/trigger 是「投料 + 执行」一把梭，没有「只存不跑」——
            # 所以 write 的唯一合法实现就是 trigger。写清楚比留白强。
            "write_mode": "trigger_only",
            "media_fields": [
                {
                    "name": f.name,
                    "media": f.media,
                    # 投料口按它决定「能收什么格式」。前端不自己列清单——
                    # 换只盒子支持别的格式，看板一个字都不用改。
                    "accept": f.accepted_media_types(),
                }
                for f in media_fields(schema)
            ],
            "required": [
                {"name": f.name, "type": f.type, "media": f.media}
                for f in (schema.fields if schema else []) if f.required
            ],
        })
        loader = beeline_loaders.get(task.beeline_id)
        if loader is not None:
            beeline = loader()
            if beeline.id not in [b["id"] for b in beelines]:
                beelines.append({
                    "id": beeline.id,
                    "version": beeline.version,
                    "ops": [{"id": op.op_id, "type": op.type} for op in beeline.operations],
                })

    return {
        "box_id": definition.id,
        "version": definition.version,
        "description": definition.description,
        "display_name": box_meta(box_id).get("display_name", box_id),
        "value_stream": box_meta(box_id).get("value_stream", ""),
        # **这里没有接线**——接线住在协作边界声明里，
        # 由 `box_context` 的 handoffs / archive 两栏分别呈现。
        # 留一个空的接线键 = 声明了却拿不到。
        "tasks": tasks,
        "beelines": beelines,
        "produces": {
            "type": result.type,
            "view": result.view,
            "schema": result.result_schema,
            "fields": [
                f.name for f in (
                    definition.get_schema(result.result_schema).fields
                    if definition.get_schema(result.result_schema) else []
                )
            ],
        },
        "acceptance": [
            {"metric": r.metric, "op": r.op, "expected": r.value}
            for r in result.acceptance
        ],
        "exceptions": [
            {"condition": e.condition, "action": e.action}
            for e in result.exceptions
        ],
        "metrics": box_metrics_readings(box_id, []),
    }


def box_metrics_readings(
    box_id: str,
    records: list[dict[str, Any]],
    *,
    window: int = core_metrics.WINDOW,
) -> list[dict[str, Any]]:
    """盒子声明的指标 + 履约历史实测 → 看板可渲染的读数"""
    entry = BOX_REGISTRY.get(box_id)
    computers = METRIC_COMPUTERS.get(box_id)
    if entry is None or computers is None:
        return []
    return core_metrics.measure(entry[0](), records, computers, window=window)


def box_context(
    box_id: str,
    records: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """盒子的上下文——这只盒子是谁、跟谁接、边界在哪、跑得怎么样

    **为什么叫 box_context 而不是 domain_context / scope_context**：
    这两个词现在都有明确含义了——
    `domain` 指**领域知识**（`core` 的分层守卫把 `domain_service` /
    `domain_event` / `domain_metric` 列成业务词表（`tests/test_layering.py`），
    设计盒那边还有一个 `renderDddDesign`）；
    `scope` 指**查看范围**（看板当前看的是哪个协作边界）。
    叫 domain context 会跟 DDD 的 bounded context 撞车，
    叫 scope context 会跟「查看范围」撞车——
    而这里根本不是领域模型，也不是范围：它就是这只盒子自己的声明。
    邻居也全是 `box_*`（box_manifest / box_meta / box_metrics_readings），
    夹个别的词根在中间像个混血。

    跟 task run 无关。看板上那四栏（投料 / 流水线 / 验收 / 产出）讲的全是
    「这一次履约发生了什么」，这里讲的是「这只盒子是什么」：它在价值流的哪一段、
    上下游是谁、吃进去的契约长什么样、吐出来的契约长什么样、真实指标如何。

    所以它不能在四栏里当第五栏——上下文在履约之前就在那儿，不是跑出来的。
    它是盒子外面的一条 band。

    只回看板要渲染的字段。判据不在这里：声明值和实测值都在 ACCEPTANCE 栏，
    两处各留一份判据 = 两处都要跟着改。

    metrics 这一块是唯一带实测值的：definition.metrics 里写的是 target（承诺），
    这里补的是 actual（事实），两者并排才看得出盒子兑现了多少。
    records 传 None 表示「还没跑过」，读数里的 actual 会是 None 而不是 0.0。
    """
    entry = BOX_REGISTRY.get(box_id)
    if entry is None:
        return {}
    get_definition, _ = entry
    definition = get_definition()
    meta = box_meta(box_id)
    result = definition.result

    consumes = []
    for task in definition.task:
        schema = definition.get_schema(task.task_schema)
        consumes.append({
            "task_type": task.type,
            "task_schema": task.task_schema,
            "required": [
                {"name": f.name, "type": f.type}
                for f in (schema.fields if schema else [])
                if f.required
            ],
        })

    result_schema = definition.get_schema(result.result_schema)
    # **接线从协作边界声明读**（`fulfillment_scopes/<边界>/`）——不再从盒子自己的字段读。
    # 那份字段已经退休：照抄它会漏掉真实依赖，而两份事实并存必然漂。
    wiring = box_wiring(box_id)
    return {
        "value_stream": definition.value_stream,
        "role": definition.role,
        "self_name": definition.display_name or box_id,
        # 上游 = 协作边界声明里「投给我」的那几条交接边。
        # 「上游接着做」和「上一轮结论回到起点」是两件事，
        # 所以反馈单列，不并进 fed_by。
        "fed_by": [_hop(src) for src in wiring["handoff_from"]],
        "handoffs": [_hop(dst) for dst in wiring["handoffs"]],
        "feedback_from": [_hop(src) for src in wiring["feedback_from"]],
        "feedback": [_hop(dst) for dst in wiring["feedback"]],
        # 归档归属：产物进谁的档案。**它不是交接**——
        # 档案盒是去线上读的，不收上游产出，所以没有「上游」方向。
        "archive": [_hop(dst) for dst in wiring["archive"]],
        "consumes": consumes,
        "produces": {
            "type": result.type,
            "result_schema": result.result_schema,
            "fields": [
                f.name for f in (result_schema.fields if result_schema else [])
            ],
        },
        "metrics": box_metrics_readings(box_id, records or []),
    }


def check_intake(
    *,
    box_id: str,
    task_type: str,
    task: TaskDef,
    payload: dict[str, Any],
    schema: SchemaDef,
    definition: BeeBoxDefinition,
    handoff: Optional[dict[str, str]] = None,
    get_run: Optional[Callable[[str], Any]] = None,
) -> tuple[dict[str, Any], Optional[str], Optional[str]]:
    """投料进履约之前的**两道闸**：接力 + 结构契约 + 业务对象标识

    通过 → 返回 (接好力的投料, 业务对象标识, 业务对象种类)；
    不通过 → 抛 `TriggerError`，**不产生 TaskRun**。

    ## 为什么要抽成独立函数

    因为**守卫要用同一条路**验它。

    这条闸里有一条规矩**结构契约不管**：契约只查「字段齐不齐、类型对不对」，
    而「这次履约关于哪个业务对象」是**归档**的要求——
    取不到标识，这条履约记录归不到任何工作单元，等于凭空消失。
    于是曾经有个缝：
    - 守卫查的是**契约**（`example_submittable`）→ 全绿
    - 但 4 只盒子的示例投料其实被**标识那条**拒了
      （`requirement_ref: ""` → 「must yield an id string」）

    用户照着示例投，得到的是一句他看不懂、也不知道该改什么的报错。
    守卫自己抄一遍规则 = 两份实现 = 迟早漂——
    **让守卫调 intake 本人的函数**，这条缝就没了。
    """
    # ===== 盒间接力：先把上游盒子的产出接到投料上 =====
    #
    # 放在契约校验**之前**：handoff 填的字段（`ref:` 类型）通常是必填的，
    # 不先接上就会被判成「缺字段」，而那不是投料错，是还没接。
    try:
        payload = assemble_handoff(
            payload,
            handoff,
            task_schema=schema,
            schemas=definition.schemas,
            get_run=get_run,
        )
    except HandoffError as e:
        raise TriggerError(str(e)) from e

    contract_errors = validate_payload(payload, schema, schemas=definition.schemas)
    if contract_errors:
        raise TriggerError(
            f"payload violates task_schema {task.task_schema!r}: "
            + "; ".join(contract_errors)
        )

    # ===== 业务对象标识：按盒子的声明从投料抽取 =====
    # 声明了就必须真的给，缺 → 拒绝这次履约。
    # 不静默降级成空：一条「归不到任何工作单元」的履约在归档里等于凭空消失，
    # 而没人会注意到少了一条——那正是「算了却看不见」那一族病。
    subject_ref = None
    subject_kind = None
    if task.subject_ref_field:
        if task.subject_ref_field not in {f.name for f in schema.fields}:
            raise TriggerError(
                f"box {box_id!r} task {task_type!r} declares "
                f"subject_ref_field={task.subject_ref_field!r}, but that field "
                f"is not in task_schema {task.task_schema!r} "
                f"(fields: {[f.name for f in schema.fields]})"
            )
        raw = payload.get(task.subject_ref_field)
        if raw is None or (not isinstance(raw, str) and not isinstance(raw, dict)):
            raise TriggerError(
                f"box {box_id!r} task {task_type!r} requires "
                f"{task.subject_ref_field!r} in the payload — it identifies "
                f"which business object this fulfillment is about. "
                f"Got: {raw!r}. 缺它，这次履约在归档里就归不到任何工作单元"
            )

        # 标识可能**藏在对象里面**：`ref:` 字段装的是整份上游产出，
        # 「这次履约关于哪个需求」的答案在对象的某个键上（dev 盒看设计包的
        # set_id）。这时用 subject_ref_subfield 声明从哪儿取。
        #
        # 声明了就必须是对象：值不是 dict → 拒；对象里没这个键 → 拒。
        # 不静默降级——「算了却看不见」。
        if task.subject_ref_subfield:
            if not isinstance(raw, dict):
                raise TriggerError(
                    f"box {box_id!r} task {task_type!r}: "
                    f"{task.subject_ref_field!r} 声明了 "
                    f"subject_ref_subfield={task.subject_ref_subfield!r}，"
                    f"说明它装的是整份对象，但拿到的是 "
                    f"{type(raw).__name__}"
                )
            if task.subject_ref_subfield not in raw:
                raise TriggerError(
                    f"box {box_id!r} task {task_type!r}: "
                    f"{task.subject_ref_field!r} 里没有 "
                    f"{task.subject_ref_subfield!r} 这个键——"
                    f"标识取不到，这次履约在归档里就归不到任何工作单元。"
                    f"Got keys: {sorted(raw)}"
                )
            raw = raw[task.subject_ref_subfield]

        # 取出来的值必须是 **id 字符串**，不能是整份对象。
        # `ref:` 字段装整份对象是对的（那是它该装的），但**标识**是对象里
        # 那个 id 字符串；把整份对象当标识塞进归档，会出现
        # `{'package_id': ...}` 这种东西。
        if not isinstance(raw, str) or not raw.strip():
            raise TriggerError(
                f"box {box_id!r} task {task_type!r}: {task.subject_ref_field!r} "
                f"must yield an id string, got {type(raw).__name__}. "
                f"它标的是「这次履约关于哪个业务对象」，不是那份对象本身"
            )
        subject_ref = raw.strip()

    # 业务对象的**种类**同样由盒子声明。
    # 不声明就等于让运行时猜——猜错了没人会发现（归档里两类记录混在一起，
    # 看板上还是「一切正常」）。
    #
    # 「标识从产出里取」的盒子（需求盒造出需求集）也要声明 kind：
    # 产出里的那个键说的是哪一类业务对象，盒子说了算。
    if (task.subject_ref_field or task.subject_ref_from_result) and not task.subject_kind:
        raise TriggerError(
            f"box {box_id!r} task {task_type!r} 声明了 "
            f"subject_ref_field={task.subject_ref_field!r} / "
            f"subject_ref_from_result={task.subject_ref_from_result!r}，"
            f"却没声明 subject_kind——「它关于哪一类业务对象」不能靠猜"
        )
    subject_kind = task.subject_kind

    return payload, subject_ref, subject_kind


def trigger_task(
    box_id: str,
    task_type: str,
    payload: dict[str, Any],
    store: TaskRunStore,
    originator: str = "kanban.web",
    handoff: Optional[dict[str, str]] = None,
    chain_ref: Optional[str] = None,
    chain_kind: Optional[str] = None,
) -> dict[str, Any]:
    """触发 1 次履约：校验 → 执行 → 验收 → 落盘

    Args:
        box_id: beeBox id（必须在 BOX_REGISTRY 注册）
        task_type: task 类型（必须在 definition.task 注册）
        payload: task 输入（按 task_schema 形状）
        store: TaskRunStore（追加履约记录）
        originator: 触发源标识
        handoff: {投料字段名: 上游 task_run_id}——把上游盒子的产出接到
            投料的 `ref:` 字段上（盒间接力）。见 runtime/handoff.py。
        chain_ref / chain_kind: 这次履约**属于哪条链**（哪件活儿）。
            只有编排者知道哪几跳是一条链——盒子自己不知道。

    Returns:
        {task_run_id, box_id, task_type, status, acceptance_status, result}

    Raises:
        TriggerError: box / task_type / beeline 校验失败
    """
    entry = BOX_REGISTRY.get(box_id)
    if entry is None:
        raise TriggerError(
            f"unknown box_id: {box_id!r} (registered: {sorted(BOX_REGISTRY)})"
        )
    get_definition, beeline_loaders = entry
    definition = get_definition()

    task = definition.get_task(task_type)
    if task is None:
        available = [t.type for t in definition.task]
        raise TriggerError(
            f"box {box_id!r} does not accept task type {task_type!r} "
            f"(available: {available})"
        )

    beeline_loader = beeline_loaders.get(task.beeline_id)
    if beeline_loader is None:
        raise TriggerError(
            f"beeline {task.beeline_id!r} not registered for box {box_id!r}"
        )
    beeline = beeline_loader()
    if beeline.version != task.beeline_version:
        raise TriggerError(
            f"beeline version mismatch: definition pins "
            f"{task.beeline_id}@v{task.beeline_version}, "
            f"registry has v{beeline.version}"
        )

    # ===== 第一道闸：结构契约（投料前，不产生 TaskRun） =====
    # 形状不对（字段缺失 / 类型错 / 枚举值非法）在这里中断，
    # 不进入履约——看板上也看不到这次投料，因为它没开始过。
    # 注意：空需求集在结构上合法（0 条违规），会放行到 acceptance 由业务判据接管。
    schema = definition.get_schema(task.task_schema)
    if schema is None:
        raise TriggerError(
            f"task {task_type!r} pins task_schema {task.task_schema!r} "
            f"which is not declared in definition.schemas"
        )

    # ===== 投料进履约之前的两道闸（接力 + 契约 + 业务对象标识）=====
    # 抽成 `check_intake` 是为了**守卫能用同一条路**验它——
    # 守卫自己抄一遍规则 = 两份实现 = 迟早漂。
    payload, subject_ref, subject_kind = check_intake(
        box_id=box_id,
        task_type=task_type,
        task=task,
        payload=payload,
        schema=schema,
        definition=definition,
        handoff=handoff,
        get_run=store.get_run,
    )

    task_run = create_task_run(
        originator=originator,
        intent=task_type,
        contract_ref=definition.result.result_schema,
        release_id=f"{definition.id}@v{definition.version}",
        beeline_id=beeline.id,
        beeline_version=beeline.version,
        runtime_id="runtime_kanban",
        instance_id="instance_kanban",
        subject_ref=subject_ref,
        subject_kind=subject_kind,
        chain_ref=chain_ref,
        chain_kind=chain_kind,
    )
    runner = RUNNER_REGISTRY.get(box_id)
    if runner is None:
        raise TriggerError(
            f"box {box_id!r} has no runner registered in RUNNER_REGISTRY; "
            "a box must carry its own op implementations "
            "(boxes/<box>/runner.py) so it stays self-contained"
        )
    # **把插件上下文交给执行器**——
    # op 上的插件声明要有人执行，否则就是「声明了却一次都没跑过」。
    # 用的是该盒装配时冻结的快照 ✓（装配期验过的那份 = 运行时跑的那份）。
    #
    # **业务 schema 也一起给**——补丁合并后的产出要当场过形状闸，
    # 而形状闸要 schema。判不了形状就不许把未校验的产出往下游送
    # （补丁是唯一能改产出内容的东西，它必须先过闸）。
    executor = BeelineExecutor(
        runner,
        plugin_context=PLUGIN_CONTEXT_REGISTRY.get(box_id),
        schemas=definition.schemas,
    )
    task_run = executor.execute(task_run, beeline, payload)

    # ===== 产出定案后的统一收口（形状闸 + 盒级核验）=====
    #
    # **收口在 runtime**（`runtime/finalize.py`），编排层只负责调用——
    # 判「产出本身合不合格」是 runtime 的事（产出是 runtime 跑出来的）。
    # 放在编排层的话，换个入口跑履约，这两道闸就没了。
    #
    # **不合就中止，而且不跑验收**：
    # 验收读的正是产出里的字段，形状或内容都不对时，
    # 判据的结论只会是一串误导人的 n/a。
    gate_problems = finalize_output(
        task_run,
        definition,
        plugin_context=PLUGIN_CONTEXT_REGISTRY.get(box_id),
    )
    # **状态已经是终态就别再转一次**——
    # 「插件自己炸了」那条路，收口里已经转过了（原因也写在那儿）。
    # 再转一次就是 `failed → failed`，状态机会抛「illegal transition」。
    if gate_problems and task_run.status == TaskRunStatus.COMPLETED:
        task_run.transition_to(
            TaskRunStatus.FAILED,
            reason="产出没过收口：" + "；".join(gate_problems),
        )

    # ===== 产出认领：业务对象标识**从产出里**取 =====
    #
    # 有些盒子**产生**业务对象（需求盒产出需求集），它的 id 是这次履约的
    # **结果**，投料里根本没有（自由文本投料连字段都不存在）。
    #
    # 这种盒子的记录原本 subject_ref 是空的 → 它**造出来**的工作单元在归档里
    # 没有「谁造的」这一条：看板上那条需求任务就少了一只盒子。
    # （需求盒的 definition 里早就写着「靠产出的 set_id 认领」，
    #  但机制没实现——**声明了却拿不到**。）
    #
    # 所以这里在**执行之后、落盘之前**补上：
    # - 声明了就必须产出：产出里没这个键 → 拒绝这次履约，
    #   不静默降级成空（空 = 这条记录凭空消失）；
    # - 补的是 identity，不是事后另贴的标签：它在**写记录之前**就定下来了。
    claim_error: Optional[TriggerError] = None
    if task.subject_ref_from_result and task_run.identity.subject_ref is None:
        produced = task_run.result if isinstance(task_run.result, dict) else {}
        value = produced.get(task.subject_ref_from_result)
        if task_run.status != TaskRunStatus.COMPLETED:
            # **失败的履约没有产出**，也就没有可认领的工作单元：
            # 不认领，也**不报错**——这次失败的原因由 record 自己记着
            # （LLM 不可用 → 履约中止，报的应该是那个理由，
            #  而不是「产出里没有 set_id」这种不相干的错）。
            pass
        elif not isinstance(value, str) or not value.strip():
            # 跑完了却没产出声明的那个键 = **契约被破了**。
            # 错误**延后到落盘之后再抛**：先抛的话这次履约的记录
            # 就凭空消失了——而「记录消失」正是这条机制要防的那族病。
            claim_error = TriggerError(
                f"box {box_id!r} task {task_type!r} 声明了 "
                f"subject_ref_from_result={task.subject_ref_from_result!r}，"
                f"但产出里没有这个键（或不是 id 字符串）——"
                f"这次履约在归档里就归不到它自己造出来的那个工作单元。"
                f"Got: {value!r}"
            )
        else:
            task_run.identity.subject_ref = value.strip()

    acceptance_status = None
    rejection_class = None
    # observed：本次履约实测到的判据原值。落盘它是为了让盒子能聚合自己的指标——
    # 实测值原先只活在这次请求的响应体里，请求一关就没了，
    # definition.metrics 里的 target 就永远只是个目标。
    # 这里只搬运 definition 自己声明的判据名，不引入任何盒外词汇。
    observed: dict[str, Any] = {}
    # acceptance 明细：盒内要单列一道闸，看板得能逐条显示判据 / 实测 / 过没过，
    # 只给一个 accepted 徽章等于把"为什么不过"藏起来了。
    acceptance_detail = []
    acceptance_passed = []
    acceptance_not_applicable = []
    if task_run.status == TaskRunStatus.COMPLETED:
        # **Queen 的决策入口在这里**（2026-11-01 补上，2026-11-12 改成插件）：
        # 以前全系统**一次都没传过** `queen_decision_fn` →
        # escalate 永远落 rejected → **`waiting_external` 从没被走到过**。
        #
        # **现在决策走盒级插件**（`queen_escalation`）：
        # 规则住在**插件参数**里（`definition.plugins`），
        # runtime 只做通用求值——runtime 不认识任何业务词。
        queen_decisions: list[dict[str, Any]] = []
        plugin_failures: list[PluginFailure] = []

        def _queen_decision(tr: Any, failed: list[dict[str, Any]]) -> str:
            try:
                decision = _decide_escalation_via_plugin(box_id, definition, tr, failed)
            except PluginFailure as failure:
                # **插件失败 → 履约中止**（不降级）。
                # 这里只记下，状态与落盘在下面统一做——
                # 因为状态一旦成了终态，就不能再 apply 验收结论了。
                plugin_failures.append(failure)
                return DECISION_HUMAN_REVIEW
            queen_decisions.append(decision)
            return str(decision.get("decision") or "")

        evaluation = evaluate_acceptance(
            task_run, definition.result, queen_decision_fn=_queen_decision,
        )
        if plugin_failures:
            # **插件失败：履约中止**。状态按**阶段**落
            # （链走完之后 → `failed`；`completed → partially_completed`
            # 状态机不允许），失败落盘（事件流 + 状态 reason）。
            abort_on_plugin_failure(task_run, plugin_failures[0])
            # **不再 apply 验收结论**——状态已经是终态（failed），
            # 再 apply 会撞「illegal task run transition」。
            acceptance_status = "plugin_failure"
        else:
            if queen_decisions:
                # **决策落进 task run**（设计文档 §3.4.7：可追溯、可复盘）。
                task_run.policy_decision = queen_decisions[0]
            # **验收结论落到履约层**（2026-11-01）：
            # 不做这一步，一次「没交付」的履约在履约层写着 completed——
            # 判据在验收层、交付在履约层，两层各说各话。
            apply_acceptance_to_run(task_run, evaluation)
            acceptance_status = evaluation.status.value
        acceptance_passed = list(evaluation.passed_rules)
        acceptance_not_applicable = list(evaluation.not_applicable_rules)
        rejection_class = (
            evaluation.rejection_class.value if evaluation.rejection_class else None
        )
        failed_map = {f.get("metric"): f for f in evaluation.failed_rules}
        na_set = set(acceptance_not_applicable)
        acceptance_detail = [
            {
                "metric": rule.metric,
                "op": rule.op,
                "expected": rule.value,
                "actual": task_run.result.get(rule.metric),
                # 三态，不是一个 passed 布尔：把「用不上」算成 passed，
                # 看板就会显示「6/6 全过」，而实际只验了 5 条。
                "outcome": (
                    "not_applicable" if rule.metric in na_set
                    else ("failed" if rule.metric in failed_map else "passed")
                ),
                "passed": rule.metric not in failed_map and rule.metric not in na_set,
                "not_applicable": rule.metric in na_set,
            }
            for rule in definition.result.acceptance
        ]
        observed = {
            rule.metric: task_run.result[rule.metric]
            for rule in definition.result.acceptance
            if task_run.result.get(rule.metric) is not None
        }

    store.append(
        task_run,
        box_id=box_id,
        acceptance_status=acceptance_status,
        rejection_class=rejection_class,
        observed=observed,
        acceptance_detail=acceptance_detail,
    )

    # 契约破了也要**先落盘再报错**——记录不许凭空消失。
    if claim_error is not None:
        raise claim_error

    return {
        "task_run_id": task_run.identity.task_run_id,
        "box_id": box_id,
        "task_type": task_type,
        # 这次履约**关于哪个业务对象**（哪种、哪个号）。
        # 编排者拿它来认领「这条链」——链的身份就是链上第一跳认领的那个对象，
        # 不由编排者自己编一个 kind（编了就等于在编排层声明业务事实）。
        "subject_ref": task_run.identity.subject_ref,
        "subject_kind": task_run.identity.subject_kind,
        "status": task_run.status.value,
        "acceptance_status": acceptance_status,
        "acceptance_detail": acceptance_detail,
        "acceptance_passed": acceptance_passed,
        "acceptance_not_applicable": acceptance_not_applicable,
        "rejection_class": rejection_class,
        # **停在等判定时，等的是什么**（谁判、等什么、哪条判据没过）。
        # 只有状态没有内容 = 读者只看到「在等」，不知道该干什么。
        "pending_external": task_run.pending_external,
        # **Queen 这次做了什么决策**（可追溯、可复盘；设计文档 §3.4.7）
        "policy_decision": task_run.policy_decision,
        # 产出自描述：这只盒子声明的展示形态 + 结果类型。
        # 消费方（看板渲染器、将来的 API 调用方）据此知道该拿哪种视图，
        # 不需要去猜 result 里有没有某个字段。猜错会渲染成另一种形状还不报错。
        "artifact_view": definition.result.view,
        "artifact_type": definition.result.type,
        "result": task_run.result,
        # 真实执行轨迹（按执行顺序）——看板用来在盒子内部回放履约过程。
        # error 必须带上：降级删掉之后，LLM 不可用就是履约中止，
        # 看板得能显示「哪个 op 因为什么挂了」，而不是只看到一个 failed 标签。
        "op_trace": [
            {
                "op_id": rec.op_id,
                "status": rec.status,
                **({"error": rec.error} if rec.error else {}),
            }
            for rec in task_run.operations.values()
        ],
    }


# ============================================================
# 新 runtime 持久化入口的盒子解析桥接
# ============================================================
#
# runtime/service.py 只认识「(box_id, box_task) → 履约目标与版本」这个协议；
# 盒子的注册表住在看板侧（上面这几张表）。这里做两者之间的桥：
# 注册表、版本、装配快照仍只有一份事实源，不在 runtime 里再抄一份。

def resolve_box_binding(box_id: str, box_task: str):
    """按 (box_id, box_task) 解析履约目标与当前锁定版本

    解析不到 / 版本对不上 / 没注册 runner → 抛 BoxResolutionError（不猜测）。
    """
    from runtime.persistence.errors import BoxResolutionError
    from runtime.service import BoxBinding

    entry = BOX_REGISTRY.get(box_id)
    if entry is None:
        raise BoxResolutionError(
            f"unknown box_id: {box_id!r} (registered: {sorted(BOX_REGISTRY)})"
        )
    get_definition, beeline_loaders = entry
    definition = get_definition()
    task = definition.get_task(box_task)
    if task is None:
        available = [t.type for t in definition.task]
        raise BoxResolutionError(
            f"box {box_id!r} does not accept task type {box_task!r} "
            f"(available: {available})"
        )
    beeline_loader = beeline_loaders.get(task.beeline_id)
    if beeline_loader is None:
        raise BoxResolutionError(
            f"beeline {task.beeline_id!r} not registered for box {box_id!r}"
        )
    beeline = beeline_loader()
    if beeline.id != task.beeline_id:
        raise BoxResolutionError(
            f"beeline id mismatch: definition pins {task.beeline_id!r}, "
            f"registry has {beeline.id!r}"
        )
    if beeline.version != task.beeline_version:
        raise BoxResolutionError(
            f"beeline version mismatch: definition pins "
            f"{task.beeline_id}@v{task.beeline_version}, "
            f"registry has v{beeline.version}"
        )
    runner = RUNNER_REGISTRY.get(box_id)
    if runner is None:
        raise BoxResolutionError(
            f"box {box_id!r} has no runner registered in RUNNER_REGISTRY; "
            "a box must carry its own op implementations "
            "(boxes/<box>/runner.py) so it stays self-contained"
        )
    return BoxBinding(
        box_id=box_id,
        beebox_id=definition.id,
        beebox_version=definition.version,
        beeline_id=beeline.id,
        beeline_version=beeline.version,
        definition=definition,
        beeline=beeline,
        runner=runner,
        plugin_context=PLUGIN_CONTEXT_REGISTRY.get(box_id),
    )


def create_runtime_service(*, database=None, artifact_store=None):
    """按环境配置构造新的持久化 runtime 服务

    - 数据库连接串来自 `BEEOS_DATABASE_URL`；
    - 对象存储根目录来自 `BEEOS_ARTIFACT_DIR`（未配置时可选；
      只有超过内联阈值的内容需要它，缺了会显式报错）。
    """
    import os
    from pathlib import Path

    from runtime.persistence.cas import ARTIFACT_DIR_ENV, ContentAddressedStore
    from runtime.persistence.database import Database
    from runtime.service import RuntimeService

    db = database or Database.from_env()
    if artifact_store is None:
        root = os.environ.get(ARTIFACT_DIR_ENV, "").strip()
        if root:
            artifact_store = ContentAddressedStore(root=Path(root))
    return RuntimeService(db, resolve_box_binding, artifact_store)


def trigger_task_direct(
    *,
    biz_source: str,
    biz_type: str,
    biz_id: str,
    task_type: str,
    task_name: str,
    task_content: str,
    box_id: str,
    box_task: str,
    payload: Any,
    item_key: str = "default",
    item_type: Optional[str] = None,
    item_name: Optional[str] = None,
    item_desc: Optional[str] = None,
    expected_result: Any = None,
    beebox_version: Optional[int] = None,
    beeline_version: Optional[int] = None,
    execute: bool = True,
    service: Any = None,
) -> dict[str, Any]:
    """单盒直投入口：受理（幂等）→ 新受理的单立即执行 → 返回当前完整状态

    同一 `(biz_source, biz_type, biz_id)` 重投时返回已有单据的当前状态，
    **不新建也不重跑**（docs/runtime-persistence-model.md §4.1）。
    """
    from runtime.service import to_jsonable

    svc = service or create_runtime_service()
    intake = svc.intake_direct(
        biz_source=biz_source,
        biz_type=biz_type,
        biz_id=biz_id,
        task_type=task_type,
        task_name=task_name,
        task_content=task_content,
        box_id=box_id,
        box_task=box_task,
        payload=payload,
        item_key=item_key,
        item_type=item_type,
        item_name=item_name,
        item_desc=item_desc,
        expected_result=expected_result,
        beebox_version=beebox_version,
        beeline_version=beeline_version,
    )
    created = bool(intake.get("created"))
    order = intake.get("order")
    if created and execute and order is not None:
        state = svc.execute_order(order["order_id"])
    elif order is not None:
        state = svc.get_state(order["order_id"])
    else:
        state = {
            "task": intake.get("task"),
            "item": intake.get("item"),
            "order": None,
            "process_records": [],
            "result_records": [],
        }
    result = {"created": created}
    result.update(state)
    return to_jsonable(result)
