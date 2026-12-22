"""kanban.trigger - 盒子注册表与持久化投料入口（看板侧）

看板侧的盒子注册表与两个持久化投料入口：

- `trigger_task_direct`：单盒直投（受理幂等 → 执行 → 返回当前完整状态）
- `trigger_task_plan`：拆解受理（`task_item` 图与就绪子项自动推进）

执行、验收与落盘由 `runtime/service.py`（PostgreSQL 五张表）负责；
本模块保留盒子声明读取（manifest / task 入口 / 指标读数）与注册表桥接。
"""

from __future__ import annotations

from typing import Any, Callable, Optional

# beeline 住在盒子里（boxes/<box>/beeline.py）——它跟盒子是 1:1 且不可分割：
# 它引用的 schema id 全部来自本盒的 schemas.py，每个 op 的 handler 都在
# 本盒的 runner.py 里。顶层一个 beelines/ 目录会让人以为存在一种可复用的
# 跨盒路线，实际上一条都没有。
#
# 当前没有已注册的盒子（旧盒已全部移除），
# 下面四张注册表因此都是空的；新盒子按 new_box 脚手架把自己登记进来。
from core import metrics as core_metrics
from core.beeline_models import Beeline
from core.models import BeeBoxDefinition, FieldDef, SchemaDef
from core.plugins import PluginContext
from runtime.runner import HandlerRunner
from boxes.project_archive import get_beeline as get_project_archive_beeline
from boxes.project_archive.measure import COMPUTERS as PROJECT_ARCHIVE_COMPUTERS
from boxes.project_archive.runner import RUNNER as PROJECT_ARCHIVE_RUNNER
from boxes.project_archive import get_definition as get_project_archive_definition
from boxes.project_archive import ASSEMBLED as PROJECT_ARCHIVE_ASSEMBLED


# box_id → (definition 加载器, {beeline_id: beeline 加载器})
# 注册表为空 = 看板不显示、trigger 不接收。旧盒子已全部移除，
# 新盒子按 new_box 脚手架登记进来。
BOX_REGISTRY: dict[
    str,
    tuple[Callable[[], BeeBoxDefinition], dict[str, Callable[[], Beeline]]],
] = {
    "project_archive_box": (
        get_project_archive_definition,
        {"beeline_project_archive_v1": get_project_archive_beeline},
    ),
}

# box_id → 指标采集算法表。跟 BOX_REGISTRY 一一对应：
# 在这里注册一只盒子，就必须同时给出它的指标采集算法，
# 否则 definition.metrics 里声明的指标在看板上是拿不到的数字。
METRIC_COMPUTERS: dict[str, dict[str, core_metrics.Computer]] = {
    "project_archive_box": PROJECT_ARCHIVE_COMPUTERS,
}

# box_id → 该盒自带的 op 实现。
# op 的执行代码住在 boxes/<box>/runner.py，不在 runtime/：
# 盒子必须带得走自己的实现，否则它只是个声明，不是可独立交付的单元。
# 内核（runtime/executor.py）只认分派协议，不认识任何一只盒子的 op。
RUNNER_REGISTRY: dict[str, HandlerRunner] = {
    "project_archive_box": PROJECT_ARCHIVE_RUNNER,
}

#: box_id → 该盒装配时**冻结**的插件上下文（类型表 / 扩展点表 / 实现表的快照）
#:
#: **为什么每盒一份**：盒子可以在 import 时登记自己的业务插件类型，
#: 那张全局表对每只盒子不一定一样。
#: 运行时**只认装配结果**——装配期验过的那份，必须就是运行时跑的那份
#: （否则「装配时存在的实现」运行时不保证在，装配期的校验就白做了）。
PLUGIN_CONTEXT_REGISTRY: dict[str, PluginContext] = {
    "project_archive_box": PROJECT_ARCHIVE_ASSEMBLED.plugin_context,
}

# ~~Box 元信息（展示位）~~
#
# 原先这里有一张 BOX_META 表，写着每只盒子的 display_name / value_stream /
# role。展示位搬回了各盒自己的 definition。
#
# **盒子之间没有固定接线表**：一次任务里的流转由该任务的 task_item 图决定
# （`beebox_id` / `pre_item` / `input`）。

def box_meta(box_id: str) -> dict[str, str]:
    """盒子的展示元信息（未注册盒子返回空 dict）

    **来源是盒子自己的 definition，不是看板**。
    展示位是业务知识，住在 `kanban/` 的话，换掉看板这只盒子
    就不知道自己是什么。
    看板读它，不拥有它。
    """
    entry = BOX_REGISTRY.get(box_id)
    if entry is None:
        return {}
    definition = entry[0]()
    return {
        "display_name": definition.display_name,
        "value_stream": definition.value_stream,
        "role": definition.role,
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
        # 当时没被发现，是因为**有手写示例的盒子**绕过了这一层；
        # 没手写示例的盒子全靠兜底生成，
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

    media 优先于 json：「一张照片 + 一段备注」的投料应该是 media，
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
            # 按**能力**找盒子，不按 id 硬编码。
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
            # 调用方读到 manifest 就知道能不能直接 POST 一段自然语言进去，
            # 不需要试错把业务表述投进错误的盒子。
            #
            # 报 task 的声明值，不报 `_payload_kind`：payload_kind 是投料框
            # **长什么样**，这里是**能不能直接喂人话**。某只盒子的
            # 投料全是非必填标量，形状上是文本框，但它不吃业务表述——
            # 报成 true 就等于告诉调用方「把需求描述发这儿」，然后我们
            # 去拿它当观测地址解析。
            "accepts_free_text": task.accepts_free_text,
            # write 这一步今天到底能不能单独做。**如实标注，别假装有三个动词**：
            # POST /api/tasks 是「投料 + 执行」一把梭，没有「只存不跑」——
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
    """盒子的上下文——这只盒子是谁、吃什么、吐什么、跑得怎么样

    **为什么叫 box_context 而不是 domain_context / scope_context**：
    `domain` 指**领域知识**（DDD 的 bounded context），
    `scope` 与组件/作用域概念也容易混淆——
    而这里根本不是领域模型，也不是作用域：它就是这只盒子自己的声明。
    邻居也全是 `box_*`（box_manifest / box_meta / box_metrics_readings），
    夹个别的词根在中间像个混血。

    跟 task run 无关。看板上那四栏（投料 / 流水线 / 验收 / 产出）讲的全是
    「这一次履约发生了什么」，这里讲的是「这只盒子是什么」：它在价值流的哪一段、
    吃进去的契约长什么样、吐出来的契约长什么样、真实指标如何。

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
    return {
        "value_stream": definition.value_stream,
        "role": definition.role,
        "self_name": definition.display_name or box_id,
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


def trigger_task_plan(
    *,
    biz_source: str,
    biz_type: str,
    biz_id: str,
    task_type: str,
    task_name: str,
    task_content: str,
    items: list[dict[str, Any]],
    execute: bool = True,
    service: Any = None,
) -> dict[str, Any]:
    """拆解受理入口：一次提交多个子项（任务的 `task_item` 图）→ 就绪子项自动执行

    - 子项用 `item_key` 标识，`pre_item` 串起依赖，`handoff` 声明
      `{目标投料字段: 上游 item_key}` 按目标盒子自己声明的 schema 接力；
    - 只有没有未完成前置的子项会开出履约单；`execute=True` 时沿就绪链
      逐项执行（上游验收通过后下游才开单，同一任务内串行推进）；
    - 同一 `(biz_source, biz_type, biz_id)` 重投返回已有任务当前明细，
      不新建也不重跑。
    """
    from runtime.service import to_jsonable

    svc = service or create_runtime_service()
    intake = svc.intake_task(
        biz_source=biz_source,
        biz_type=biz_type,
        biz_id=biz_id,
        task_type=task_type,
        task_name=task_name,
        task_content=task_content,
        items=items,
    )
    created = bool(intake.get("created"))
    task_id = intake["task"]["task_id"]
    if created and execute:
        for _ in range(1000):
            detail = svc.advance_task(task_id)
            pending = [
                o for o in detail["orders"] if o["order_status"] == "pending"
            ]
            if not pending:
                break
            for order in pending:
                svc.execute_order(order["order_id"])
    detail = svc.get_task_detail(task_id)
    result = {"created": created}
    result.update(detail)
    return to_jsonable(result)
