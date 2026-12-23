"""BeeBox 的声明、定义和装配入口。

BoxDeclaration 描述业务盒子，assemble 校验并装配成 BeeBox。
通过 box.contract 查看履约承诺，通过 box.beeline 查看作业路线。
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.beeline import Beeline, Component, CompositeComponent, Handler

# 旧 core.models 的调用方也会从此模块取得这些契约类型。
from core.contract import (  # noqa: F401
    DEFAULT_MEDIA_ACCEPT,
    NOT_APPLICABLE,
    AcceptanceRule,
    Contract,
    ExceptionRule,
    FieldDef,
    ResultDef,
    SchemaDef,
    TaskDef,
    is_not_applicable,
)
from core.internal.plugins import (
    PluginBinding,
    PluginContext,
    PluginSpec,
    freeze_plugin_context,
)

_FORBID_EXTRA = ConfigDict(extra="forbid")


class QueenAuthorization(BaseModel):
    """履约政策（Policy）：queen 自治授权档位"""

    model_config = _FORBID_EXTRA
    task_routing: Literal["allow", "observe_only", "off"] = "allow"
    exception_handling: Literal["allow", "observe_only", "off"] = "allow"
    continuous_improvement: Literal["allow", "observe_only", "off"] = "observe_only"


class QueenRules(BaseModel):
    """履约政策（Policy）：queen 自治规则（业务化规则，可选）"""

    model_config = _FORBID_EXTRA
    task_routing: Optional[dict[str, Any]] = None
    exception_handling: Optional[dict[str, Any]] = None
    continuous_improvement: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def _escalation_rules_retired(self) -> "QueenRules":
        """**升级规则退休了**（2026-11-12）——它搬去盒级插件了

        升级决策已收编成盒级插件 `queen_escalation`，
        规则的唯一真源是**插件参数**
        （`BoxDeclaration.plugins` 里那个插件的 `params.escalation_rules`）。

        这里（`exception_handling`）留着的是**别的**东西：
        各盒自己的无条件策略声明，
        **runtime 不消费它们**——它们描述的是这只盒子自己的行为。

        **为什么退休要报错而不是静默忽略**：写在这儿的话，
        规则永远不会被求值（runtime 只读插件参数），
        读者却以为它在守着——「声明了却没人执行」比不声明更坏。
        """
        handling = self.exception_handling or {}
        if "escalation_rules" in handling:
            raise ValueError(
                "queen.rules.exception_handling 里的 'escalation_rules' 退休了——"
                "升级规则改挂成盒级插件（queen_escalation）："
                "写进 BoxDeclaration.plugins 里那个插件的 params.escalation_rules"
            )
        return self


class QueenDef(BaseModel):
    """履约政策（Policy）：beeBox queen 自治配置"""

    model_config = _FORBID_EXTRA
    authorization: QueenAuthorization
    rules: QueenRules


# ============================================================
# 履约度量（Metrics）
# ============================================================


class MetricDef(BaseModel):
    """度量定义（持续统计）"""

    model_config = _FORBID_EXTRA
    name: str
    definition: str
    target: float
    # 单位是声明的一部分，不是渲染时的约定：target 和实测 actual 共用同一个 unit，
    # 看板就不可能把「98.0%」和「98.0 秒」画成一样的东西。
    # pct = 百分数（0~100），s = 秒，count = 次。
    unit: Literal["pct", "s", "count"] = "pct"
    # 方向也是声明，不能从 unit 反推：同样是 pct，达成率越高越好，
    # 失败率越低越好。从单位猜方向会让「失败率 0%」被误判成没达标。
    direction: Literal["higher_is_better", "lower_is_better"] = "higher_is_better"


class MetricsDef(BaseModel):
    model_config = _FORBID_EXTRA
    quality: list[MetricDef] = Field(default_factory=list)
    latency: list[MetricDef] = Field(default_factory=list)
    cost: list[MetricDef] = Field(default_factory=list)


# **盒子之间不声明固定依赖**
#
# beeBox 在任务编排层面是原子履约单元；一次任务里盒子之间怎么流转，
# 由该任务的 task_item 图决定（`beebox_id` / `pre_item` / `input`）。
# 盒子自己只声明 task / schema / result / beeline / 插件与度量，
# 不声明「接谁、投给谁」。`PlacementDef` 等旧接线字段已退休。


# ============================================================
# 顶层：BeeBox Definition
# ============================================================


class BeeBoxDefinition(BaseModel):
    """beeBox definition 顶层结构

    按 Fulfillment 5 维度 + 度量组织：
    - 基础元信息（id / version / description）
    - 数据形状（schemas）
    - 履约意图 Intent（task 列表）
    - 履约合同 Contract（result）
    - 履约政策 Policy（queen）
    - 履约度量 Metrics
    - 展示位（display_name / value_stream / role）

    机制层独立：
    - task[].beeline_id + version（不作为顶层独立字段）

    **盒子不声明固定依赖**：任务内的流转由 task_item 图决定。
    """

    model_config = _FORBID_EXTRA
    id: str = Field(description="definition 唯一标识")
    version: int = Field(description="definition 版本（递增序列号）")
    description: str

    schemas: list[SchemaDef] = Field(default_factory=list)
    task: list[TaskDef]
    result: ResultDef
    queen: QueenDef
    metrics: MetricsDef
    #: 挂在**整盒**上的插件绑定（装配器从 `BoxDeclaration.plugins` 编译而来）。
    #:
    #: **可序列化**：实现本体不进这里（走盒子给的实现表），
    #: 这里只放类型 id / 作用位置 / 参数 / 实现键。
    plugins: list[PluginBinding] = Field(default_factory=list)
    # ---- 展示位（原来住在 placement 里，退休后摊平到顶层）----
    display_name: str = Field(default="", description="给人看的名字")
    value_stream: str = Field(default="", description="所属企业价值流")
    role: str = Field(default="", description="业务责任单元的职责")

    @property
    def contract(self) -> Contract:
        return Contract(task=self.task, schemas=self.schemas, result=self.result)

    def get_schema(self, schema_id: str) -> Optional[SchemaDef]:
        return self.contract.get_schema(schema_id)

    def get_task(self, task_type: str) -> Optional[TaskDef]:
        return self.contract.get_task(task_type)


class BoxDeclaration(BaseModel):
    """这只盒子是什么

    只装**声明**（事实与承诺），不装实现。实现是 `Component.handler` 和
    盒子的 handler 表。
    """

    # **不许静默吞字段**（2026-11-04 补）
    #
    # 以前这里是 pydantic 的默认行为：**不认识的参数照单全收，然后丢掉**。
    # 于是 `trigger=(...)`（写错了，应该是 `task_trigger`）会**安静地**
    # 变成「没声明触发条件」——新协议最大的卖点是「装配期就报错」，
    # 结果它自己在第一道门上就把拼错的字段吞了。
    #
    # 这不是假设：迁移一只旧盒子的声明时它真的发生过一次——
    # 旧文件里 `trigger=(` 顶格写歪了，转换时认不出来，
    # 结果**触发条件整段消失**，差分比对当场抓到（触发条件 null）。
    # 如果差分没跑，那就是一只「看起来装好了、其实少了半截」的盒子。
    #
    # `extra="forbid"` = 拼错当场报错，报错里写清「你写的不是这个字段」。
    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="盒子唯一标识")
    version: int = Field(default=1, description="盒子版本（递增序列号）")
    description: str = Field(default="", description="这只盒子在做什么")

    # ---- 展示位（这只盒子在企业里站在哪）----
    display_name: str = Field(default="", description="给人看的名字")
    value_stream: str = Field(default="", description="所属企业价值流")
    role: str = Field(default="", description="业务责任单元的职责")
    #
    # **这里没有盒子间固定依赖字段**。
    # 盒子在任务编排层面是原子履约单元：一次任务里的流转由 task_item 图决定
    # （`beebox_id` / `pre_item` / `input`），不由盒子自己声明「接谁、投给谁」。

    # ---- 投料入口（Intent）----
    task_type: str = Field(description="task 类型标识")
    task_schema: str = Field(description="投料的 schema id")
    task_trigger: Optional[str] = Field(default=None, description="触发条件描述")
    accepts_free_text: bool = Field(
        default=False,
        description="是否接收业务自然语言输入。默认否——猜错会让无关业务表述被路由进这只盒子",
    )
    subject_ref_field: Optional[str] = Field(
        default=None,
        description="投料里哪个字段是本次履约处理的业务对象的稳定标识",
    )
    subject_ref_from_result: Optional[str] = Field(
        default=None,
        description="产出里哪个键是这只盒子产生的业务对象标识",
    )
    subject_ref_subfield: Optional[str] = Field(
        default=None,
        description="从 subject_ref_field 指向的对象里取哪个键当业务对象标识",
    )
    subject_kind: Optional[str] = Field(
        default=None,
        description="业务对象的种类（requirement / ops_event …）",
    )

    # ---- 产出契约（Contract）----
    result_type: str = Field(description="业务结果类型标识")
    result_schema: str = Field(description="产出的 schema id")
    result_description: str = Field(
        default="",
        description="这个产出是什么（人话一句）。给读产出的人看",
    )
    acceptance: list[AcceptanceRule] = Field(default_factory=list)
    exceptions: list[ExceptionRule] = Field(default_factory=list)
    maturity: Literal["live", "skeleton"] = Field(
        default="live",
        description="live = 腿已实现，判据读数有意义；skeleton = 结构已立、腿还没实现",
    )
    artifact_view: str = Field(
        default="generic",
        description="产出的展示形态（盒子自己声明，看板不猜）",
    )
    empty_input_metric: Optional[str] = Field(
        default=None,
        description="投料条数指标的名字（空 = 不声明）",
    )

    # ---- 作业路线（Procedure）----
    beeline_id: str = Field(description="绑定的 beeline 标识")
    beeline_version: int = Field(default=1, description="绑定的 beeline 版本")
    beeline_description: str = Field(default="", description="这条作业路线在做什么")

    # ---- 政策（Policy）与度量（Metrics）----
    queen: QueenDef = Field(
        default_factory=lambda: QueenDef(
            authorization=QueenAuthorization(),
            rules=QueenRules(),
        )
    )
    metrics: MetricsDef = Field(default_factory=MetricsDef)

    # ---- 插件（盒级）----
    #
    #: 挂在**整盒**上的插件声明（横切能力：升级决策、审计、限流…）。
    #:
    #: 跟作业组件的 `plugins` 分开，是因为宿主不同：
    #: 这里的宿主是「整盒」，运行时在**盒级扩展点**上调用它。
    plugins: list[PluginSpec] = Field(default_factory=list)
    #: 整盒**必需**的插件类型 id。缺了装配期就报错。
    requires_plugins: list[str] = Field(default_factory=list)


class AssemblyReport(BaseModel):
    """装配报告——装配过了什么、验过什么"""

    # **不许静默吞字段**（2026-11-04 补）：报告是给人看的，
    # 报告里少一项 = 有人以为验过了而其实没验。
    model_config = ConfigDict(extra="forbid")

    box_id: str
    op_count: int = 0
    schema_count: int = 0
    checks: list[str] = Field(default_factory=list)

    def summary(self) -> str:
        return (
            f"{self.box_id} 装配通过：{self.op_count} 跳 / "
            f"{self.schema_count} 个 schema / 验了 {len(self.checks)} 条"
        )


class BeeBox(BaseModel):
    """已装配的业务履约单元。执行器由 Runtime 提供。"""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    definition: BeeBoxDefinition
    beeline: Beeline
    handlers: dict[str, Handler] = Field(
        default_factory=dict,
        description="op.type → 实现。执行器按这个表分派",
    )
    #: 装配时**冻结**的插件上下文（类型表 / 扩展点表 / 实现表的快照）。
    #:
    #: **运行时唯一认的东西**：它不重新查全局注册表——
    #: 那样装配期的校验就形同虚设（装配时存在的实现，运行时不保证在），
    #: 而且那是**第二份事实**。
    plugin_context: PluginContext = Field(
        default_factory=freeze_plugin_context,
        description="插件类型 / 扩展点 / 实现的冻结快照",
    )
    report: AssemblyReport

    @property
    def contract(self) -> Contract:
        return self.definition.contract


# 旧装配类型与 BeeBox 指向同一个对象，避免两套模型分化。
AssembledBox = BeeBox


class AssemblyError(Exception):
    """装配没过。

    **每一条问题都带能修它的材料**：是哪个 op、哪个 schema、现在是什么、
    应该是什么。装配器不负责修，但它负责让人知道该修哪儿。
    """

    def __init__(self, box_id: str, problems: list[str]) -> None:
        self.box_id = box_id
        self.problems = list(problems)
        body = "\n".join(f"  - {p}" for p in self.problems)
        super().__init__(
            f"{box_id} 装配没过（{len(self.problems)} 条）：\n{body}"
        )


def assemble(
    declaration: BoxDeclaration,
    components: list[Component | CompositeComponent],
    *,
    schemas: list[SchemaDef],
    handlers: Optional[dict[str, Handler]] = None,
) -> BeeBox:
    """校验声明、契约和作业路线，返回可交给 Runtime 的整只盒子。"""
    from core.internal.assembly import assemble as assemble_box

    return assemble_box(declaration, components, schemas=schemas, handlers=handlers)
