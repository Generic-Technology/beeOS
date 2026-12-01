"""kanban.trigger - task 触发入口（trigger handler 的 kanban 侧实现）

按 [beebox-runtime-design.md §6] 的 "task run 触发" 接口落地到看板：
任何履约盒子都通过接收 task 开始履约——本模块是这条链路的服务端：

  POST payload → 校验 box + task_type → create_task_run
  → BeelineExecutor.execute → evaluate_acceptance → store.append

PoC 取舍：同步执行（设计盒 7 op 毫秒级，POST 直接返回终态）。
真实 worker 接入后应异步化（POST 只落盘 triggered 状态）。
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Callable, Iterable, Optional
from uuid import uuid4

# beeline 住在盒子里（boxes/<box>/beeline.py）——它跟盒子是 1:1 且不可分割：
# 它引用的 schema id 全部来自本盒的 schemas.py，每个 op 的 handler 都在
# 本盒的 runner.py 里。顶层一个 beelines/ 目录会让人以为存在一种可复用的
# 跨盒路线，实际上一条都没有。
from boxes.wms_design import get_beeline as get_design_beeline
from boxes.wms_analysis import get_beeline as get_wms_analysis_beeline
from boxes.wms_development import get_beeline as get_wms_development_beeline
from boxes.wms_ops import get_beeline as get_wms_ops_beeline
from boxes.wms_system import get_beeline as get_wms_system_beeline
from boxes.wms_testing import get_beeline as get_wms_testing_beeline
from boxes.receipt import get_beeline as get_receipt_capture_beeline
from boxes.wms_requirement import get_beeline as get_requirement_capture_beeline
from boxes.wms_analysis.measure import COMPUTERS as WMS_ANALYSIS_COMPUTERS
from boxes.wms_analysis.runner import RUNNER as WMS_ANALYSIS_RUNNER
from boxes.wms_development.measure import COMPUTERS as WMS_DEV_COMPUTERS
from boxes.wms_development.runner import RUNNER as WMS_DEV_RUNNER
from boxes.wms_ops.measure import COMPUTERS as WMS_OPS_COMPUTERS
from boxes.wms_ops.runner import RUNNER as WMS_OPS_RUNNER
from boxes.wms_system.measure import COMPUTERS as WMS_SYS_COMPUTERS
from boxes.wms_system.runner import RUNNER as WMS_SYS_RUNNER
from boxes.wms_testing.measure import COMPUTERS as WMS_TEST_COMPUTERS
from boxes.wms_testing.runner import RUNNER as WMS_TEST_RUNNER
from boxes.wms_design import get_definition as get_design_definition
from boxes.wms_design.measure import COMPUTERS as DESIGN_COMPUTERS
from boxes.wms_design.runner import RUNNER as DESIGN_RUNNER
from boxes.wms_analysis import get_definition as get_wms_analysis_definition
from boxes.wms_development import get_definition as get_wms_development_definition
from boxes.wms_ops import get_definition as get_wms_ops_definition
from boxes.wms_system import get_definition as get_wms_system_definition
from boxes.wms_testing import get_definition as get_wms_testing_definition
from boxes.receipt.runner import RUNNER as RECEIPT_RUNNER
from boxes.receipt import get_definition as get_receipt_definition
from boxes.receipt.measure import COMPUTERS as RECEIPT_COMPUTERS
from boxes.wms_requirement import get_definition as get_capture_definition
from boxes.wms_requirement.measure import COMPUTERS as CAPTURE_COMPUTERS
from boxes.wms_requirement.runner import RUNNER as CAPTURE_RUNNER
from boxes.learning_growth import get_beeline as get_learning_growth_beeline
from boxes.learning_growth.measure import COMPUTERS as LEARNING_GROWTH_COMPUTERS
from boxes.learning_growth.runner import RUNNER as LEARNING_GROWTH_RUNNER
from boxes.learning_growth import get_definition as get_learning_growth_definition
from boxes.learning_math import get_beeline as get_learning_math_beeline
from boxes.shopify_market_signal import (
    get_beeline as get_shopify_market_signal_beeline,
)
from boxes.shopify_market_signal import (
    get_definition as get_shopify_market_signal_definition,
)
from boxes.shopify_market_signal.runner import (
    RUNNER as SHOPIFY_MARKET_SIGNAL_RUNNER,
)
from boxes.shopify_market_signal import (
    ASSEMBLED as SHOPIFY_MARKET_SIGNAL_ASSEMBLED,
)
from boxes.shopify_snapshot import get_beeline as get_shopify_snapshot_beeline
from boxes.shopify_snapshot import get_definition as get_shopify_snapshot_definition
from boxes.shopify_snapshot.runner import RUNNER as SHOPIFY_SNAPSHOT_RUNNER
from boxes.shopify_snapshot import ASSEMBLED as SHOPIFY_SNAPSHOT_ASSEMBLED
from boxes.shopify_traffic_diagnosis import (
    get_beeline as get_shopify_traffic_diagnosis_beeline,
)
from boxes.shopify_traffic_diagnosis import (
    get_definition as get_shopify_traffic_diagnosis_definition,
)
from boxes.shopify_traffic_diagnosis.runner import (
    RUNNER as SHOPIFY_TRAFFIC_DIAGNOSIS_RUNNER,
)
from boxes.shopify_traffic_diagnosis import (
    ASSEMBLED as SHOPIFY_TRAFFIC_DIAGNOSIS_ASSEMBLED,
)
from boxes.shopify_acquisition_experiment import (
    get_beeline as get_shopify_acquisition_experiment_beeline,
)
from boxes.shopify_acquisition_experiment import (
    get_definition as get_shopify_acquisition_experiment_definition,
)
from boxes.shopify_acquisition_experiment.runner import (
    RUNNER as SHOPIFY_ACQUISITION_EXPERIMENT_RUNNER,
)
from boxes.shopify_acquisition_experiment import (
    ASSEMBLED as SHOPIFY_ACQUISITION_EXPERIMENT_ASSEMBLED,
)
from boxes.shopify_archive import get_beeline as get_shopify_archive_beeline
from boxes.shopify_archive import get_definition as get_shopify_archive_definition
from boxes.shopify_archive.runner import RUNNER as SHOPIFY_ARCHIVE_RUNNER
from boxes.shopify_archive import ASSEMBLED as SHOPIFY_ARCHIVE_ASSEMBLED
from boxes.learning_math.measure import COMPUTERS as LEARNING_MATH_COMPUTERS
from boxes.learning_math.runner import RUNNER as LEARNING_MATH_RUNNER
from boxes.learning_math import get_definition as get_learning_math_definition
from boxes.learning_chinese import get_beeline as get_learning_chinese_beeline
from boxes.learning_chinese.measure import COMPUTERS as LEARNING_CHINESE_COMPUTERS
from boxes.learning_chinese.runner import RUNNER as LEARNING_CHINESE_RUNNER
from boxes.learning_chinese import get_definition as get_learning_chinese_definition
from boxes.learning_english import get_beeline as get_learning_english_beeline
from boxes.learning_english.measure import COMPUTERS as LEARNING_ENGLISH_COMPUTERS
from boxes.learning_english.runner import RUNNER as LEARNING_ENGLISH_RUNNER
from boxes.learning_english import get_definition as get_learning_english_definition
from boxes.wms_requirement import ASSEMBLED as WMS_REQUIREMENT_ASSEMBLED
from boxes.wms_design import ASSEMBLED as WMS_DESIGN_ASSEMBLED
from boxes.wms_system import ASSEMBLED as WMS_SYSTEM_ASSEMBLED
from boxes.wms_development import ASSEMBLED as WMS_DEVELOPMENT_ASSEMBLED
from boxes.wms_testing import ASSEMBLED as WMS_TESTING_ASSEMBLED
from boxes.wms_ops import ASSEMBLED as WMS_OPS_ASSEMBLED
from boxes.wms_analysis import ASSEMBLED as WMS_ANALYSIS_ASSEMBLED
from boxes.receipt import ASSEMBLED as RECEIPT_ASSEMBLED
from boxes.learning_growth import ASSEMBLED as LEARNING_GROWTH_ASSEMBLED
from boxes.learning_math import ASSEMBLED as LEARNING_MATH_ASSEMBLED
from boxes.learning_chinese import ASSEMBLED as LEARNING_CHINESE_ASSEMBLED
from boxes.learning_english import ASSEMBLED as LEARNING_ENGLISH_ASSEMBLED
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
# 当前聚焦业务设计履约盒子；运营线盒子代码保留在仓库，但未注册 =
# 看板不显示、trigger 不接收（恢复时加回注册表即可）
BOX_REGISTRY: dict[
    str,
    tuple[Callable[[], BeeBoxDefinition], dict[str, Callable[[], Beeline]]],
] = {
    "wms_requirement_box": (
        get_capture_definition,
        {"beeline_wms_requirement_v1": get_requirement_capture_beeline},
    ),
    "wms_design_box": (
        get_design_definition,
        {"beeline_wms_design_v1": get_design_beeline},
    ),
    "wms_system_box": (
        get_wms_system_definition,
        {"beeline_wms_system_v2": get_wms_system_beeline},
    ),
    "wms_development_box": (
        get_wms_development_definition,
        {"beeline_wms_development_v1": get_wms_development_beeline},
    ),
    "wms_testing_box": (
        get_wms_testing_definition,
        {"beeline_wms_testing_v1": get_wms_testing_beeline},
    ),
    "wms_ops_box": (
        get_wms_ops_definition,
        {"beeline_wms_ops_v1": get_wms_ops_beeline},
    ),
    "wms_analysis_box": (
        get_wms_analysis_definition,
        {"beeline_wms_analysis_v1": get_wms_analysis_beeline},
    ),
    "receipt_capture_box": (
        get_receipt_definition,
        {"beeline_receipt_capture_v1": get_receipt_capture_beeline},
    ),
    "learning_growth_box": (
        get_learning_growth_definition,
        {"beeline_learning_growth_v1": get_learning_growth_beeline},
    ),
    "learning_math_box": (
        get_learning_math_definition,
        {"beeline_learning_math_v3": get_learning_math_beeline},
    ),
    "learning_chinese_box": (
        get_learning_chinese_definition,
        {"beeline_learning_chinese_v2": get_learning_chinese_beeline},
    ),
    "learning_english_box": (
        get_learning_english_definition,
        {"beeline_learning_english_v2": get_learning_english_beeline},
    ),
    "shopify_market_signal_box": (
        get_shopify_market_signal_definition,
        {"beeline_shopify_market_signal_v1": get_shopify_market_signal_beeline},
    ),
    "shopify_snapshot_box": (
        get_shopify_snapshot_definition,
        {"beeline_shopify_snapshot_v1": get_shopify_snapshot_beeline},
    ),
    "shopify_traffic_diagnosis_box": (
        get_shopify_traffic_diagnosis_definition,
        {"beeline_shopify_traffic_diagnosis_v1": get_shopify_traffic_diagnosis_beeline},
    ),
    "shopify_acquisition_experiment_box": (
        get_shopify_acquisition_experiment_definition,
        {"beeline_shopify_acquisition_experiment_v1": get_shopify_acquisition_experiment_beeline},
    ),
    "shopify_archive_box": (
        get_shopify_archive_definition,
        {"beeline_shopify_archive_v1": get_shopify_archive_beeline},
    ),
}

# box_id → 指标采集算法表。跟 BOX_REGISTRY 一一对应：
# 在这里注册一只盒子，就必须同时给出它的指标采集算法，
# 否则 definition.metrics 里声明的指标在看板上是拿不到的数字。
METRIC_COMPUTERS: dict[str, dict[str, core_metrics.Computer]] = {
    "wms_requirement_box": CAPTURE_COMPUTERS,
    "wms_design_box": DESIGN_COMPUTERS,
    "receipt_capture_box": RECEIPT_COMPUTERS,
    "wms_system_box": WMS_SYS_COMPUTERS,
    "wms_development_box": WMS_DEV_COMPUTERS,
    "wms_testing_box": WMS_TEST_COMPUTERS,
    "wms_ops_box": WMS_OPS_COMPUTERS,
    "wms_analysis_box": WMS_ANALYSIS_COMPUTERS,
    "learning_growth_box": LEARNING_GROWTH_COMPUTERS,
    "learning_math_box": LEARNING_MATH_COMPUTERS,
    "learning_chinese_box": LEARNING_CHINESE_COMPUTERS,
    "learning_english_box": LEARNING_ENGLISH_COMPUTERS,
    # **这四只盒子不声明指标**（skeleton + 指标是承诺不是事实），
    # 所以它们的采集器表是空的——但**必须在这里占一个位置**：
    # 「注册了盒子却不给采集器」和「没注册」在看板上是两件事。
    "shopify_market_signal_box": {},
    "shopify_snapshot_box": {},
    "shopify_traffic_diagnosis_box": {},
    "shopify_acquisition_experiment_box": {},
    "shopify_archive_box": {},
}

# box_id → 该盒自带的 op 实现。
# op 的执行代码住在 boxes/<box>/runner.py，不在 runtime/：
# 盒子必须带得走自己的实现，否则它只是个声明，不是可独立交付的单元。
# 内核（runtime/executor.py）只认分派协议，不认识任何一只盒子的 op。
RUNNER_REGISTRY: dict[str, HandlerRunner] = {
    "wms_requirement_box": CAPTURE_RUNNER,
    "wms_design_box": DESIGN_RUNNER,
    "receipt_capture_box": RECEIPT_RUNNER,
    "wms_system_box": WMS_SYS_RUNNER,
    "wms_development_box": WMS_DEV_RUNNER,
    "wms_testing_box": WMS_TEST_RUNNER,
    "wms_ops_box": WMS_OPS_RUNNER,
    "wms_analysis_box": WMS_ANALYSIS_RUNNER,
    "learning_growth_box": LEARNING_GROWTH_RUNNER,
    "learning_math_box": LEARNING_MATH_RUNNER,
    "learning_chinese_box": LEARNING_CHINESE_RUNNER,
    "learning_english_box": LEARNING_ENGLISH_RUNNER,
    "shopify_market_signal_box": SHOPIFY_MARKET_SIGNAL_RUNNER,
    "shopify_snapshot_box": SHOPIFY_SNAPSHOT_RUNNER,
    "shopify_traffic_diagnosis_box": SHOPIFY_TRAFFIC_DIAGNOSIS_RUNNER,
    "shopify_acquisition_experiment_box": SHOPIFY_ACQUISITION_EXPERIMENT_RUNNER,
    "shopify_archive_box": SHOPIFY_ARCHIVE_RUNNER,
}

#: box_id → 该盒装配时**冻结**的插件上下文（类型表 / 扩展点表 / 实现表的快照）
#:
#: **为什么每盒一份**：盒子可以在 import 时登记自己的业务插件类型，
#: 那张全局表对每只盒子不一定一样。
#: 运行时**只认装配结果**——装配期验过的那份，必须就是运行时跑的那份
#: （否则「装配时存在的实现」运行时不保证在，装配期的校验就白做了）。
PLUGIN_CONTEXT_REGISTRY: dict[str, PluginContext] = {
    "wms_requirement_box": WMS_REQUIREMENT_ASSEMBLED.plugin_context,
    "wms_design_box": WMS_DESIGN_ASSEMBLED.plugin_context,
    "wms_system_box": WMS_SYSTEM_ASSEMBLED.plugin_context,
    "wms_development_box": WMS_DEVELOPMENT_ASSEMBLED.plugin_context,
    "wms_testing_box": WMS_TESTING_ASSEMBLED.plugin_context,
    "wms_ops_box": WMS_OPS_ASSEMBLED.plugin_context,
    "wms_analysis_box": WMS_ANALYSIS_ASSEMBLED.plugin_context,
    "receipt_capture_box": RECEIPT_ASSEMBLED.plugin_context,
    "learning_growth_box": LEARNING_GROWTH_ASSEMBLED.plugin_context,
    "learning_math_box": LEARNING_MATH_ASSEMBLED.plugin_context,
    "learning_chinese_box": LEARNING_CHINESE_ASSEMBLED.plugin_context,
    "learning_english_box": LEARNING_ENGLISH_ASSEMBLED.plugin_context,
    "shopify_market_signal_box": SHOPIFY_MARKET_SIGNAL_ASSEMBLED.plugin_context,
    "shopify_snapshot_box": SHOPIFY_SNAPSHOT_ASSEMBLED.plugin_context,
    "shopify_traffic_diagnosis_box": SHOPIFY_TRAFFIC_DIAGNOSIS_ASSEMBLED.plugin_context,
    "shopify_acquisition_experiment_box": SHOPIFY_ACQUISITION_EXPERIMENT_ASSEMBLED.plugin_context,
    "shopify_archive_box": SHOPIFY_ARCHIVE_ASSEMBLED.plugin_context,
}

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

    1. `Learning` / `WMS` 看不出它是**协作边界**还是别的东西——
       学习协作边界那 4 只盒子的 `value_stream` 也正好叫 `Learning`，
       同一个词在同一页上指两件事；
    2. 协作边界自己已经声明了 `display_name`（「学习成长」/「WMS 仓储」），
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


# 手写示例（演示效果优于 schema 骨架）；缺省回退到 schema 生成
_EXAMPLE_PAYLOADS: dict[tuple[str, str], dict[str, Any]] = {
    ("learning_math_box", "run_math"): {
        # 示例里**没有 photo**：一张图没法用文字示例代替，
        # 照片那一栏得人自己拍。示例负责把「手填的那几栏」摆出来。
        "activity": "数学作业",
        "observed_at": "2026-11-01T16:30",
        "evidence": "作业本 P12",
        "source_kind": "observed",
        "score": 92,
        "total": 100,
    },
    ("learning_chinese_box", "run_chinese"): {
        "activity": "语文作业",
        "observed_at": "2026-11-01T16:30",
        "evidence": "作业本 P12",
        "source_kind": "observed",
        "reading_score": 18,
        "reading_total": 20,
    },
    ("learning_english_box", "run_english"): {
        "activity": "英语听写",
        "observed_at": "2026-11-01T16:30",
        "evidence": "听写本 P8",
        "source_kind": "observed",
        "dictation_score": 18,
        "dictation_total": 20,
    },
    # ---- 店铺经营协作边界 ----
    #
    # 示例投料**必须投得出去**：契约校验会按本盒声明的形状查，
    # 里面那份快照/诊断也得满足下游盒声明的形状。
    ("shopify_market_signal_box", "capture_market_signals"): {
        "round_id": "demo@2026-W47",
        "keywords": ["personalized christmas stocking", "pet memorial gift"],
        # **平台列表故意给空**：示例投料**不去任何地方**——
        # 否则单测会跟着开发者机器上的凭证跑，套件就变成看环境脸色了。
        # 真跑的时候把平台填上（或删掉这一行 → 默认全部）。
        "platforms": [],
        "window_days": 28,
    },
    ("shopify_snapshot_box", "capture_store_snapshot"): {
        "round_id": "giftsjourneyrebirth@2026-W47",
        "store_domain": "giftsjourneyrebirth.myshopify.com",
        "window_start": "2026-10-18",
        "window_end": "2026-11-14",
    },
    ("shopify_traffic_diagnosis_box", "diagnose_traffic"): {
        "snapshot_ref": {
            "round_id": "giftsjourneyrebirth@2026-W47",
            "observed_at": "2026-11-14T12:00:00+00:00",
            "window_start": "2026-10-18",
            "window_end": "2026-11-14",
            "store_domain": "giftsjourneyrebirth.myshopify.com",
            "api_version": "2026-01",
            "qualified_session_rule": "真人 session 且首个落地页不在排除清单里",
            "excluded_entry_paths": ["/account/"],
            "metrics": [],
            "data_present": False,
            "metric_status_complete": False,
            "source_present": False,
            "traffic_pools": [],
            "daily_trend": [],
            "market_signals": [],
            "market_page_signals": [],
            "site_search_terms": [],
            "search_funnel": {},
            "top_landing_pages": [],
            "landing_funnel": [],
            "top_sources": [],
            "top_search_terms": [],
        },
    },
    ("shopify_acquisition_experiment_box", "run_acquisition_experiment"): {
        "diagnosis_ref": {
            "round_id": "giftsjourneyrebirth@2026-W47",
            "observed_at": "2026-11-14T12:00:00+00:00",
            "snapshot_ref_present": True,
            "hypothesis_present": False,
            "evidence_validated": False,
        },
    },
    ("wms_design_box", "handle_design_request"): {
        # **需求集整个装在 ref: 字段里**——设计盒的投料走接力通道，
        # 形状由设计盒自己声明（schema_design_task_input）。
        # 看板的示例投料也得按这个形状给，否则示例一投就被契约拒。
        "requirement_set_ref": {
            "set_id": "req_set_demo",
            "business_goal": "设计订单退款流程",
            "requirements": [
                {"requirement_id": "req_obj_order", "description": "订单实体", "requirement_type": "object", "priority": "must_have"},
                {"requirement_id": "req_rule_7days", "description": "退款必须在 7 天内", "requirement_type": "rule", "priority": "must_have"},
                {"requirement_id": "req_proc_apply", "description": "退款申请流程", "requirement_type": "process", "priority": "must_have"},
                {"requirement_id": "req_evt_refunded", "description": "退款已完成", "requirement_type": "event", "priority": "should_have"},
                {"requirement_id": "req_met_sla", "description": "退款处理时长", "requirement_type": "metric", "priority": "should_have"},
            ],
        },
    },
    ("wms_requirement_box", "capture_business_requirement"): {
        "narrative": (
            "设计订单退款流程。\n"
            "订单是核心实体。\n"
            "退款必须在 7 天内完成。\n"
            "退款申请走主管审批流程。\n"
            "退款已完成要通知财务。\n"
            "退款处理时长要可度量。"
        ),
    },

    # ============================================================
    # WMS 协作边界（analysis / development / ops / testing）
    # ============================================================
    #
    # 下面四份示例讲的是**同一条仓储业务线**：
    # 「同一 SKU 同一库位不可重复占用」（req_unique_slot）。
    #
    # **为什么 id 要对得上**：四份示例孤立地看各自成立，
    # 但 id 互相对不上时，看的人会以为它们是四件互不相干的活儿；
    # 而实际上开发盒改的就是测试盒验的那份制品、
    # 分析盒复盘的就是运维盒上线的那条规则。
    # 示例之间能串起来，才看得出这条业务线长什么样。

    ("wms_analysis_box", "handle_effect_analysis_request"): {
        # **分析盒问的是「当初那条需求，线上满没满足」**——
        # 所以 `requirement_ref` 放的是**需求号本身**（不是需求集对象）。
        "analysis_id": "ana_demo_001",
        "requirement_ref": "req_unique_slot",
        # 预期：当初说「同一 SKU 同一库位不可重复占用」
        "expected_metrics": [
            {
                "expectation_id": "exp_unique_slot",
                "requirement_id": "req_unique_slot",
                "wms_kind": "unique_slot",
                "statement": "同一 SKU 同一库位不可被重复占用",
            },
        ],
        # 实测：线上跑出来的观测（整份装在 ref: 字段里）
        "observation_ref": {
            "observations": [
                {
                    "expectation_id": "exp_unique_slot",
                    "requirement_id": "req_unique_slot",
                    "wms_kind": "unique_slot",
                    "statement": "同一 SKU 同一库位不可被重复占用",
                    "evidence": "库存台账 2026-10-31 快照",
                    "outcome": "fail",
                    "summary": (
                        "快照里 SKU-8891 在库位 L-A-03 被占用了两次——"
                        "落差就是下一轮需求的种子"
                    ),
                },
            ],
        },
        "observed_window": "2026-10-01 ~ 2026-10-31",
    },

    ("wms_development_box", "handle_development_request"): {
        "dev_task_id": "dev_demo_001",
        # **设计包整份装在 ref: 字段里**（接力通道：开发盒不自己拼设计包）
        "design_package_ref": {
            "package_id": "pkg_demo_001",
            "set_id": "req_set_demo",
            "business_goal": "库位占用唯一",
            "requirement_count": 3,
            "design_elements": {
                "entities": [
                    {
                        "entity_id": "ent_sku_8891",
                        "name": "SKU-8891",
                        "pattern": "entity",
                        "wms_kind": "sku",
                        "trace_to": "req_obj_sku",
                    },
                ],
                "specifications": [
                    {
                        "rule_id": "rule_unique_slot",
                        "name": "库位占用唯一",
                        "condition": "同一 SKU 落在同一库位",
                        "action": "拒绝第二次占用",
                        "pattern": "specification",
                        "wms_constraint": "unique_slot",
                        "trace_to": "req_unique_slot",
                    },
                ],
            },
            "expectations": [
                {
                    "expectation_id": "exp_unique_slot",
                    "requirement_id": "req_unique_slot",
                    "wms_kind": "unique_slot",
                    "statement": "同一 SKU 同一库位不可被重复占用",
                    "evidence": "设计元素 rule_unique_slot",
                },
            ],
        },
        "commit_range": "beeos/dev-base..HEAD",
        "target_env": "staging",
    },

    ("wms_ops_box", "handle_ops_request"): {
        "ops_task_id": "ops_demo_001",
        "change_request": "上线库位占用唯一（需求 req_unique_slot）",
        "alerts": ["库位 L-A-03 的占用冲突告警 2 次"],
        "rollback_target": "release-2026-10-31",
        # 上游测试盒的验收报告（dev 盒的制品 → 测试盒 → 运维盒）
        "verification_ref": {
            "test_task_id": "test_demo_001",
            "case_pass_rate": 0.92,
            "open_defect_count": 1,
            "no_blocking_defect": True,
            "verification_determined": True,
            "artifact_identified": True,
            "observations": [
                {
                    "expectation_id": "exp_unique_slot",
                    "requirement_id": "req_unique_slot",
                    "wms_kind": "unique_slot",
                    "statement": "同一 SKU 同一库位不可被重复占用",
                    "evidence": "场景 scen_unique_slot 的实测记录",
                    "outcome": "pass",
                    "summary": "重复占用被拦下，落库只剩一条占用记录",
                },
            ],
        },
        "artifact_ref": {
            "commit_count": 3,
            "artifact_digest": "sha256:1f2e3d4c5b6a",
            "build_failed": False,
            "build_reproducibility": True,
            "unit_test_green": True,
            "review_coverage": True,
            "artifact_traceable": True,
            "commit_sha": "1f2e3d4c5b6a",
            "branch": "beeos/dev-demo",
            "artifact_path": "dist/",
        },
        "target_base_url": "https://wms.demo.internal",
        "target_mode": "readonly",
    },

    ("wms_testing_box", "handle_testing_request"): {
        "test_task_id": "test_demo_001",
        # 开发盒的制品（整份装在 ref: 字段里）
        "artifact_ref": {
            "commit_count": 3,
            "build_duration_s": 42.5,
            "unit_test_pass_rate": 0.98,
            "artifact_digest": "sha256:1f2e3d4c5b6a",
            "build_failed": False,
            "build_reproducibility": True,
            "unit_test_green": True,
            "review_coverage": True,
            "artifact_traceable": True,
            "frontend_expected": False,
        },
        # 被测的需求集
        "requirement_ref": {
            "set_id": "req_set_demo",
            "business_goal": "库位占用唯一",
            "requirement_count": 3,
            "requirements": [
                {
                    "requirement_id": "req_obj_sku",
                    "description": "SKU 实体",
                    "requirement_type": "object",
                },
                {
                    "requirement_id": "req_unique_slot",
                    "description": "同一 SKU 同一库位不可重复占用",
                    "requirement_type": "rule",
                },
                {
                    "requirement_id": "req_met_pick_accuracy",
                    "description": "拣货准确率可度量",
                    "requirement_type": "metric",
                },
            ],
        },
        # 可判定的预期（每条预期都要指回需求 + 说清 WMS 概念）
        "expectation_ref": {
            "expectations": [
                {
                    "expectation_id": "exp_unique_slot",
                    "requirement_id": "req_unique_slot",
                    "wms_kind": "unique_slot",
                    "statement": "同一 SKU 同一库位不可被重复占用",
                    "evidence": "重复占用被拒后，落库的占用记录仍只有一条",
                },
            ],
        },
        # **场景是场景 id 的列表**（不是对象）——测试盒按它逐个跑
        "scenarios": ["scen_unique_slot"],
    },

    ("wms_system_box", "sync_system_profile"): {
        # **只读的探测目标**：系统档案盒去观测「线上那套 WMS 长什么样」，
        # 它不写业务数据，只读这几个端点。
        "target_base_url": "https://wms.demo.internal",
        "timeout_seconds": 10,
        "readonly_endpoints": [
            "/api/v1/warehouses",
            "/api/v1/inventory/summary",
        ],
    },

    ("receipt_capture_box", "capture_receipt"): {
        # **照片用那张 1x1 的 JPEG**：它格式合法，够过契约闸；
        # 但它读不出任何内容——收银小票识别盒会**如实判红**
        # （「没读出任何商品行」），而不是假装认出来了。
        # 真正要看效果，得自己拍一张照。
        "photo": _TINY_JPEG_DATA_URL,
        "merchant_hint": "测试便利店（示例）",
    },

    ("learning_growth_box", "run_growth"): {
        # **成长记录**：孩子的一次表现，记进成长档案。
        # `mastery` 是掌握度（0~1），`source_kind` 说清这一条是
        # **看到的**（observed）还是**家里口述的**（reported）——
        # 两者在档案里不是一回事：混在一起，半年后分不清哪些是看见的、
        # 哪些是听说的（那是「分不清的档案 = 看着完整，其实不能当依据」）。
        "subject_result": {
            "record_id": "grw_demo_001",
            "subject": "小车",
            "activity": "口算练习 20 题",
            "observed_at": "2026-11-01T16:30",
            "mastery": 0.85,
            "evidence": "练习本 P12",
            "source_kind": "observed",
            "detail": "20 题对 17 题，错的都是两位数进位",
            "notes": "下周复习进位",
        },
    },
}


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
# 自然语言 → TASK IN 结构化表达（kanban 演示用）
# ============================================================
#
# 用户的业务表述是自然语言；履约需要的是结构化的 BusinessRequirementSet。
# 这里是确定性的关键词启发式——真实实现是 NLU / LLM 能力，
# PoC 只要保证映射规则显式、可测、可替换。

# 业务事件（已XX / 事件）→ event；业务规则（必须 / 不得 / 以内…）→ rule；
# 业务指标（时长 / 率 / 指标）→ metric；业务流程（流程 / 审批 / 步骤）→ process；
# 其余 → object
_EVENT_WORDS = ("已完成", "已提交", "已支付", "已退款", "已发货", "已取消", "已创建", "事件")
_RULE_WORDS = ("必须", "不得", "只能", "应当", "至少", "不超过", "以内", "天内")
_METRIC_WORDS = ("时长", "指标", "效率", "率", "SLA", "sla")
_PROCESS_WORDS = ("流程", "审批", "步骤")

_TYPE_PREFIX = {
    "object": "obj",
    "rule": "rule",
    "process": "proc",
    "metric": "met",
    "event": "evt",
}

# 句内枚举分隔符（顿号 + 中英文逗号）——中文枚举习惯用顿号
_ENUM_SEP = r"[、,，]"

# 存在性声明词：出现在枚举项之前时，其左侧是业务目标，右侧枚举项是业务需求
_EXIST_WORDS = ("有", "包含", "包括", "分为", "涵盖", "涉及")

# 枚举碎片最短长度——短于此的（顿号拆出的单字）视为切碎噪声丢弃
_ENUM_MIN_LEN = 2


def _classify_sentence(sentence: str) -> str:
    """单句业务表述 → 需求类型（event > rule > metric > process > object）"""
    if any(w in sentence for w in _EVENT_WORDS):
        return "event"
    if any(w in sentence for w in _RULE_WORDS):
        return "rule"
    if any(w in sentence for w in _METRIC_WORDS):
        return "metric"
    if any(w in sentence for w in _PROCESS_WORDS):
        return "process"
    return "object"


def _split_enum_phrase(phrase: str) -> tuple[str, list[str]]:
    """枚举短语 → (业务目标, 枚举出的业务事实)

    处理 "wms的流程有入库流程、出库流程、盘点流程" 这类句内枚举：
    存在性声明词（"有"）左侧是业务目标，右侧每项算 1 条业务需求。

    Returns:
        (goal, facts)；无枚举时 facts 为空（goal = 原短语）
    """
    parts = [p.strip() for p in re.split(_ENUM_SEP, phrase) if p.strip()]
    parts = [p for p in parts if len(p) >= _ENUM_MIN_LEN] or parts[:1]
    if len(parts) < 2:
        return phrase, []

    head, facts = parts[0], parts[1:]
    for w in _EXIST_WORDS:
        if w in head:
            goal = head.split(w)[0].strip()
            if goal:
                # 存在词右侧粘着首个枚举项（"有入库流程"），取回来一并算需求
                lead = head.split(w, 1)[1].strip()
                if lead and lead not in facts:
                    facts = [lead, *facts]
                return goal, facts
    return head, facts


def structure_business_text(text: str) -> dict[str, Any]:
    """自然语言业务表述 → BusinessRequirementSet（TASK IN 的结构化表达）

    分句约定：
    1. 按 。；！？\\n 切句
    2. 首句 = business_goal，其余每句 = 1 条业务需求
    3. 枚举兜底：首句含顿号枚举时，按"存在性声明"拆成 1 个目标 + N 条需求
       （否则整句会被当成目标，requirements 落空）
    """

    def _mk(goal: str, rest: list[str]) -> dict[str, Any]:
        counters: Counter[str] = Counter()
        requirements = []
        for s in rest:
            rtype = _classify_sentence(s)
            counters[rtype] += 1
            requirements.append({
                "requirement_id": f"req_{_TYPE_PREFIX[rtype]}_{counters[rtype]}",
                "description": s,
                "requirement_type": rtype,
                "priority": "must_have",
            })
        return {
            "set_id": f"req_set_nl_{uuid4().hex[:8]}",
            "business_goal": goal,
            "requirements": requirements,
        }

    sentences = [s.strip() for s in re.split(r"[。；;！!？?\n]+", text) if s.strip()]
    if not sentences:
        return _mk("", [])

    goal, rest = sentences[0], sentences[1:]
    # 首句若含顿号枚举也拆开（"wms的流程有入库流程、出库流程。后续句…"），
    # 枚举出的业务事实排在后续句之前，保持业务表述的原始顺序
    enum_goal, facts = _split_enum_phrase(goal)
    return _mk(enum_goal, facts + rest)


# ============================================================
# LLM 结构化（自然语言 → BusinessRequirementSet）
# ============================================================
#
# 规则版（structure_business_text）的能力上限已经被实测卡死：
# 类型分类只认词面，"出库要先进先出"→object、"盘点差异 3 个工作日内处理"→object
# 这类语义在词面之外的句子，10 条实测错 6 条。补词表是打地鼠。
#
# 但 LLM 不可信，所以它的输出**不能直接投料**——必须过三道机械检查：
#   1. 结构契约（validate_payload）—— 形状对不对
#   2. 幻觉检查（_no_hallucination）—— 有没有编造原文没有的需求
#   3. 降级兜底（_structure_business_text_rule）—— 上面任一不过就退回规则版
# 这正是结构契约闸在有 LLM 之后价值翻倍的原因：它从"锦上添花"变成"第一道防线"。

_CAPTURE_PROMPT = """把下面的中文业务表述，抽成结构化业务需求。只输出 JSON，不要任何解释文字。

输出格式：
{{"set_id": "req_set_xxx", "business_goal": "第一句的业务目标", "requirements": [{{"requirement_id": "req_xxx_1", "description": "一条业务事实", "requirement_type": "object|rule|process|metric|goal|event", "priority": "must_have"}}]}}

requirement_type 取值含义：
- object：业务实体/对象（订单、库位、批次）
- rule：业务规则或约束（必须/不得/只有…才 / 阈值限制）
- process：业务流程或步骤（有先后顺序的动作）
- metric：业务指标（时长、数量、比率，需要被度量）
- event：已经发生或应该发出的业务事件（已XX / 通知 / 触发）
- goal：业务目标本身

硬性要求：
1. 只抽取原文里真实存在的内容，绝对不要补充、推断或编造原文没有的需求
2. 中文顿号「、」和逗号连接并列项时，每一项单独成一条
3. requirement_type 必填且只能是上面 6 个值之一
4. description 必须是原文中出现过的片段（可截取，可去掉主语），不要改写
5. 如果原文里没有可抽取的业务事实，requirements 返回空数组

业务表述：
{text}"""


def _no_hallucination(payload: dict[str, Any], text: str) -> list[str]:
    """幻觉检查：每条需求的 description 必须在原文里找得到

    不是语义判断，是字面子串匹配——模型改写会漏掉这项检查，
    但"凭空多出原文没有的需求"这类最常见的幻觉能拦住。
    """
    errors: list[str] = []
    haystack = re.sub(r"\s+", "", text)
    for r in payload.get("requirements", []):
        desc = re.sub(r"\s+", "", r.get("description", ""))
        if desc and desc not in haystack:
            errors.append(
                f"requirement {r.get('requirement_id')!r} description "
                f"{r.get('description')!r} not found in source text (possible hallucination)"
            )
    return errors


def _normalize_requirement_ids(payload: dict[str, Any]) -> list[str]:
    """按 requirement_type 分组重编 requirement_id —— 机械规范化，不涉及语义

    LLM 输出的 id 格式不稳（实测出现过 req_001_1 / req_proc_1 混用，
    同一批里前缀不一致），而 id 是 acceptance 里 trace_to 的锚点，
    格式必须统一。这里只重编号，不改 description / type。
    """
    counters: Counter[str] = Counter()
    changed: list[str] = []
    for r in payload.get("requirements", []):
        rtype = r.get("requirement_type") or "object"
        counters[rtype] += 1
        want = f"req_{_TYPE_PREFIX.get(rtype, 'obj')}_{counters[rtype]}"
        if r.get("requirement_id") != want:
            changed.append(f"{r.get('requirement_id')}→{want}")
            r["requirement_id"] = want
    return changed


def _structure_business_text_llm(text: str) -> dict[str, Any]:
    """LLM 结构化：调模型 → 机械检查 → 有一道不过就抛，不降级规则版

    返回里带 _extractor_note 的，是「模型参与了、只是某些机械环节按规则走」
    （id 重编号、business_goal 取规则版）——那是"LLM 只做语义、机械做校验"
    的正确应用，不是降级。真正没模型参与的情况现在不存在了。

    Returns:
        {"set_id", "business_goal", "requirements", "_extractor", "_extractor_note"}
    """
    from runtime import llm

    # 不关 thinking：这条腿要判断 requirement_type（哪句是规则、哪句是指标、
    # 哪句是流程），那是真语义判断，不是照抄。抽取腿关 think 是因为它只做
    # 结构化搬运；这里不能一刀切。
    raw = llm.complete_json(
        _CAPTURE_PROMPT.format(text=text), max_tokens=8000
    )

    if not isinstance(raw, dict):
        raise llm.LLMError(
            f"llm returned {type(raw).__name__}, expected object"
        )

    # 补齐可选字段，避免下游因缺 context/traceable_to 报错
    raw.setdefault("context", "")

    # 第 1 道：结构契约
    from boxes.wms_design import get_definition
    schema = get_definition().get_schema("schema_business_requirement_set")
    errors = validate_payload(raw, schema)
    if errors:
        raise llm.LLMError(
            "llm output violates task_schema: " + "; ".join(errors[:3])
        )

    # set_id 是系统内部标识，必须由系统生成——LLM 编的（实测 req_set_001）
    # 既不保证唯一也不保证前缀，重复投料会撞 id
    raw["set_id"] = f"req_set_nl_{uuid4().hex[:8]}"

    # 第 2 道：幻觉
    errors = _no_hallucination(raw, text)
    if errors:
        raise llm.LLMError(
            "hallucination check failed: " + "; ".join(errors[:3])
        )

    # 第 3 道：空需求不算成功（模型说"抽不出来"就是它没履约）
    if not raw.get("requirements"):
        raise llm.LLMError("llm returned 0 requirements")

    raw["_extractor"] = "llm"
    # 第 4 道：id 规范化（机械、不涉及语义，固定锚点格式）
    renumbered = _normalize_requirement_ids(raw)
    if renumbered:
        raw["_extractor_note"] = "id renormalized: " + ", ".join(renumbered[:4])

    # 第 5 道：business_goal 一律取规则版结果，不采信 LLM
    # 实测同一句跑 3 次，LLM 的 goal 给出 3 个不同版本，且会**改写**原文
    # （"wms的流程有…" → "WMS包含…等流程"，原文没有"包含/等"）。
    # 目标抽取不需要语义理解（首句 + 存在性声明词已足够），
    # 规则版严格截取原文、零幻觉、可复现；需求抽取才需要 LLM。
    rule_goal = _structure_business_text_rule(text)["business_goal"]
    if raw.get("business_goal") != rule_goal:
        raw["_extractor_note"] = (
            (raw.get("_extractor_note") + "; ") if raw.get("_extractor_note") else ""
        ) + "business_goal 取规则版（LLM 会改写原文）"
        raw["business_goal"] = rule_goal
    return raw


# 规则版仍被用，但只剩一处：business_goal 一律取它（LLM 会改写原文）。
# 它不再是「LLM 挂掉时的兜底」——那条路已经删了。
_structure_business_text_rule = structure_business_text


def structure_business_text_with_llm(text: str, *, model: str = "minimax/MiniMax-M3") -> dict[str, Any]:
    """投料口入口：只有 LLM 一条路

    产出保证满足 schema_business_requirement_set 的结构契约——
    不满足就抛（LLMError），不退回规则版。
    """
    return _structure_business_text_llm(text)
