"""BeeBox 的履约契约，涵盖任务入口、输入结构、交付结果、验收判据和例外条款。

声明间的结构兼容性在这里判定。运行中的实际数据由 runtime.support.validation 校验。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


@dataclass(frozen=True, slots=True)
class Contract:
    """整只盒子的履约承诺。引用已有字段，保留原有定义的序列化格式。"""

    task: list[TaskDef]
    schemas: list[SchemaDef]
    result: ResultDef

    def get_schema(self, schema_id: str) -> Optional[SchemaDef]:
        """按 id 查找 schema"""
        for s in self.schemas:
            if s.id == schema_id:
                return s
        return None

    def get_task(self, task_type: str) -> Optional[TaskDef]:
        """按 type 查找 task"""
        for t in self.task:
            if t.type == task_type:
                return t
        return None


_FORBID_EXTRA = ConfigDict(extra="forbid")

# 媒体字段默认接受的 MIME 类型。
#
# 取交集：浏览器能解码出预览 ∩ 视觉接口接受 data URL。
# HEIC / AVIF 不在其中——Chrome 解不了 HEIC（预览直接是破图），
# 接口也拒（实测 400 invalid param: image data url media type
# ["image/heic"] not supported）。两头都不认的东西，放进来只会晚失败。
DEFAULT_MEDIA_ACCEPT: list[str] = [
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
]

# 判据的「不适用」哨兵。
#
# 为什么不能拿 None 顶：null 在这套系统里已经有一个明确的含义了——
# **模型没读到这一格**（某个数没抽出来就是 null，而且这是
# 个真问题，判据该红）。要是再用 null 表示「这份投料压根没有这一栏」，
# 两个意思完全相反的状态就挤进同一个值里，谁也分不清。
#
# 实测踩坑（连续两轮，都是同一个病根——把某一类投料的形状当成所有投料的形状）：
#   1. 含税价投料没有税额栏 → 「小计+税=实付」判据恒红
#   2. 只印「品项/数量/金额」的投料没有单价栏 → 「数量×单价=金额」恒红
# 两次都是判据适用性问题，不是产出有问题。伪装成「通过」是撒谎（盖住症状），
# 硬判成「失败」也是撒谎（把用不上说成做错了）。所以给它第三个状态。
NOT_APPLICABLE = "n/a"


def is_not_applicable(value: Any) -> bool:
    """这个判据值是不是「不适用」"""
    return value == NOT_APPLICABLE

# ============================================================
# 数据形状：Schema 定义（definition 自带）
# ============================================================


class FieldDef(BaseModel):
    """字段定义（递归支持 object / array）"""

    model_config = _FORBID_EXTRA
    name: str
    type: str  # string / number / boolean / integer / object / array / enum / ref:<schema_id>
    required: bool = True
    description: Optional[str] = None
    # object 类型用 properties 嵌套
    properties: Optional[list["FieldDef"]] = None
    # array 类型用 items 描述元素
    items: Optional["FieldDef"] = None
    # enum 类型的合法取值表；不声明表示"暂不约束取值"（只校验类型）
    values: Optional[list[Any]] = None
    # 非空 = 这是个媒体字段，取值是 data URL / http URL。
    # 声明式，不靠字段名猜（photo / image / picture …）——
    # 按名字猜等于把业务约定写进内核，换个盒子就失效。
    # 投料口据此把文本框换成图片上传。
    media: Optional[Literal["image"]] = None
    # 媒体字段接受哪些 MIME 类型。不声明就用 DEFAULT_MEDIA_ACCEPT。
    #
    # 为什么要显式收窄：`image/*` 是个**浏览器**的说法，不是「能解码、
    # 能发出去」的说法。iPhone 拍的 .HEIC 在浏览器里 MIME 是 image/heic，
    # 放行 `image/*` 就一路带到 API 才被 400 拒（invalid param: image data
    # url media type ["image/heic"] not supported），用户等一轮才看到一句
    # 读不懂的 JSON。收窄在投料口拦，才对得起「投进来之前就说清楚」。
    media_accept: Optional[list[str]] = None

    def accepted_media_types(self) -> list[str]:
        """这个媒体字段实际接受的 MIME 类型（没声明就用平台默认集）"""
        return self.media_accept or DEFAULT_MEDIA_ACCEPT

    @model_validator(mode="after")
    def validate_type_structure(self) -> "FieldDef":
        if self.type == "object" and not self.properties:
            raise ValueError(f"object type field '{self.name}' must have properties")
        if self.type == "array" and not self.items:
            raise ValueError(f"array type field '{self.name}' must have items")
        return self


class SchemaDef(BaseModel):
    """业务 schema 定义（definition 内唯一）"""

    model_config = _FORBID_EXTRA
    id: str = Field(description="schema 唯一标识（definition 内唯一）")
    description: Optional[str] = None
    fields: list[FieldDef]


# ============================================================
# Fulfillment 维度 - Intent / Contract / Policy
# ============================================================


class TaskDef(BaseModel):
    """履约意图（Intent）：beeBox 接收什么 task"""

    model_config = _FORBID_EXTRA
    type: str = Field(description="task 类型标识")
    task_schema: str = Field(description="引用 schemas 块内的 schema id")
    beeline_id: str = Field(description="1:1 绑定的 beeline（履约程序 Procedure 实现）")
    beeline_version: int = Field(description="绑定的 beeline 具体 version")
    trigger: Optional[str] = Field(default=None, description="触发条件描述（业务化）")

    # 这只盒子吃不吃**业务自然语言**——「我要记一笔差旅」那种，
    # 而不是「target_base_url=http://…」那种。
    #
    # **为什么必须声明，不能从 schema 形状推**：
    # `kanban.trigger._payload_kind` 按「必填字段里有没有 array/object/ref」
    # 判断投料框该渲染成文本框还是 JSON 编辑器。那答的是**长什么样**，
    # 不是**接不接自然语言**——两件事。
    #
    # 推断错过一次：某只盒子的投料三个字段全是可选标量，
    # 形状上就是「一个文本框」，于是它被算成了吃自然语言的盒子，
    # 一句业务表述会被投料口默认路由进那只盒子——
    # 而那只盒子的活不是解析人话。
    #
    # 形状推断还有一个更隐蔽的失败：给一个本来吃文本的盒子加一个
    # 可选的对象字段，推断结果不变；反过来给不吃文本的盒子去掉
    # 一个必填字段，它就突然开始吃文本了。**谁接自然语言是业务属性，
    # 改字段不该改这件事。**
    accepts_free_text: bool = Field(
        default=False,
        description="是否接收业务自然语言输入。默认否——猜错会让无关业务表述被路由进这只盒子",
    )

    # 投料里哪个字段是「本次履约处理的业务对象」的稳定标识。
    #
    # **为什么要有这个**：归档要按「工作单元」（一个需求 / 一次运维）分组变化，
    # 而履约记录里原本**没有任何字段能把一次履约关联到它处理的业务对象**：
    # `intent` 是 task type，`originator` 是触发源，业务标识只活在 artifact
    # payload 里、没被索引。分组只能靠事后从 payload 里刨——那不是索引，是碰运气。
    #
    # **为什么由盒子声明、而不是运行时按字段名猜**：
    # 「这个盒子拿哪个字段当业务对象」是业务约定，不是机制约定。
    # 靠名字猜（找 set_id / requirement_ref / xxx_id）等于把业务约定写进内核，
    # 加一只盒子就得改内核，而盒子带不走自己的约定。
    #
    # 声明了就必须真的给：投料缺这个字段 → 拒绝这次履约，不静默降级成空。
    # 否则会出现「履约跑了，但归档时归不到任何单元」——那条记录等于凭空消失。
    subject_ref_field: Optional[str] = Field(
        default=None,
        description=(
            "task_schema 里承载业务对象标识的字段名。留空表示这只盒子的履约"
            "不针对某个特定业务对象"
        ),
    )

    # 业务对象标识取自**产出**里的哪个键。
    #
    # **为什么要有这个**：有些盒子**产生**业务对象（需求盒产出需求集），
    # 而不是消费它——它的 id 是这次履约的**结果**，投料里根本没有
    # （自由文本投料连字段名都不存在）。
    #
    # 于是这类盒子的履约记录归不到任何工作单元：工作单元是它**造出来**的，
    # 记录却不属于它。看板上就少了一只盒子——「需求集是需求盒产出的，
    # 可需求盒不在这个需求集的任务里」。这不是显示问题，是**归属丢了**。
    #
    # 之前需求盒的 definition 里就写着「靠产出的 set_id 认领」，
    # 但机制没实现——**声明了却拿不到**，所以那条记录 subject_ref 是空的。
    #
    # 声明了就必须真的产出：产出里没这个键 → 拒绝这次履约，
    # 不静默降级成空（那等于这条记录凭空消失）。
    subject_ref_from_result: Optional[str] = Field(
        default=None,
        description=(
            "产出（result）里哪个键是这只盒子**产生**的业务对象标识。"
            "留空表示业务对象标识不从产出里取"
        ),
    )

    # 标识藏在**对象里面**时，从对象的哪个键取。
    #
    # **为什么要有这个**：`ref:` 类型的字段装的是**整份对象**（上游盒子的产出），
    # 不是 id 字符串。于是「dev 盒子的 subject_ref 应该是哪个需求」，
    # 答案在设计包对象的 `set_id` 里，而不是在设计包本身。
    #
    # 之前只有一个 `subject_ref_field`，它只能指向「直接就是 id」的字段——
    # 于是 dev / testing 这两只「收对象」的盒子要么拿不到 subject_ref（归档里
    # 归不到任何工作单元），要么被迫把整份对象塞进去（subject_ref 变成
    # 一份对象的 repr）。两条都是「声明了却拿不到」。
    #
    # 声明了就必须是**对象**：字段值不是 dict → 拒绝；对象里没这个键 → 拒绝。
    # 不静默降级成空——「算了却看不见」。
    subject_ref_subfield: Optional[str] = Field(
        default=None,
        description=(
            "从 subject_ref_field 指向的对象里取哪个键当业务对象标识。"
            "留空表示该字段本身就是 id 字符串。声明了它，"
            "该字段的值就必须是对象，且对象里必须有这个键"
        ),
    )

    # 本次履约处理的业务对象是**哪一类**。
    #
    # **为什么不能只靠 subject_ref 的字符串判**：ops 盒子的 subject 是
    # 运维事件号（ops_task_id），其余盒子的是需求号（set_id）。两者可能
    # 撞字符串（`OPS-1` 和 `OPS-1`），不区分就分不出归档里这条记录
    # 是「这条需求的一次运维」还是「一个运维事件」。
    #
    # **由盒子声明，不从字符串前缀猜**：前缀猜等于把业务约定写进内核。
    # 声明了 subject_ref_field 就必须声明 subject_kind——否则「它关于谁」
    # 是靠猜的，而猜错时没人会发现。
    subject_kind: Optional[str] = Field(
        default=None,
        description=(
            "业务对象的种类（如 requirement / ops_event）。"
            "声明了 subject_ref_field 就必须声明它——"
            "不声明就等于让运行时去猜"
        ),
    )

    # 上面那条约束也适用于 subject_ref_from_result：
    # 「它关于哪一类业务对象」不能靠猜——产出里那个键的种类由盒子说了算。
    @model_validator(mode="after")
    def _subject_kind_required(self) -> "TaskDef":
        if (self.subject_ref_field or self.subject_ref_from_result) and not self.subject_kind:
            raise ValueError(
                "声明了 subject_ref_field / subject_ref_from_result 就必须声明 "
                "subject_kind——「它关于哪一类业务对象」不能靠猜"
            )
        return self


class AcceptanceRule(BaseModel):
    """履约合同（Contract）：验收标准（单次判据）

    metric 的取值可以是 bool，也可以是 NOT_APPLICABLE（"n/a"）表示
    **这条判据对本次产出用不上**——比如票上根本没印单价，却要求验
    「数量×单价=金额」。n/a 不算失败，但也**不算通过**：看板会把两者
    分开显示，免得「5 条过 + 1 条用不上」被读成「6 条全过」。
    """

    model_config = _FORBID_EXTRA
    metric: str
    op: Literal["gte", "lte", "eq", "in", "match"]
    value: Any


class ExceptionRule(BaseModel):
    """履约合同（Contract）：例外条款

    **为什么有 `reason`**（2026-11-04 补）：
    以前有盒子在这里写了 `reason="没读出任何商品行——照片太糊 / 看不清，别硬编"`，
    而**这个字段当时并不存在**——pydantic 默认
    **静默丢弃**不认识的参数。于是例外触发时，**没人看得到为什么**。

    例外条款是「这份合同说了什么情况下不交付」，
    而 `reason` 是「为什么是这个情况、该怎么办」——
    后者才是**人能拿去行动的东西**。丢了它，
    例外就只剩一个动作名（escalate / no_deliver / rollback），
    收到的人还得自己去猜。

    同一个根：`extra="forbid"`（见本文件末尾 `_FORBID_EXTRA`）
    让「写了却没存」当场变成报错。
    """

    model_config = _FORBID_EXTRA
    condition: str
    action: Literal["no_deliver", "rollback", "escalate"]
    reason: str = Field(
        default="",
        description="这条例外为什么会发生、收到的人该怎么做（人话）",
    )


class ResultDef(BaseModel):
    """履约合同（Contract）：业务结果定义

    **为什么有 `description`**（2026-11-04 补）：
    以前有盒子在这里写了 `description=...`（例如「结构化结果 + 验收证据」），
    而**这个字段当时并不存在**——pydantic 默认**静默丢弃**不认识的参数。
    于是作者写的那句话去哪了？**没去哪**：它从来没被存下来。

    这是「声明了却拿不到」那族病的典型形态：代码看着像写了，
    读的人以为产出有这句说明，实际上产出里一个字都没有。

    现在这个字段真的存在了，那两句说明也真的被带上了。
    而且**不许再静默吞**：`extra="forbid"` 让不认识的参数当场报错，
    而不是悄悄消失（见本文件末尾 `_FORBID_EXTRA`）。
    """

    model_config = _FORBID_EXTRA
    type: str = Field(description="业务结果类型标识")
    result_schema: str = Field(description="引用 schemas 块内的 schema id")
    description: str = Field(
        default="",
        description="这个产出是什么（人话一句）。给读产出的人看",
    )
    acceptance: list[AcceptanceRule]
    exceptions: list[ExceptionRule]

    # 这只盒子的腿实现到哪一步了。
    #
    # **为什么要有这个**：`evaluate_acceptance` 里是 `if not failed: ACCEPTED`。
    # 所以一只**零条判据**的盒子会被判成「全过」——那就是
    # 「看起来成功，其实什么也没验」的谎。加骨架盒时最容易踩这个坑。
    #
    # 于是骨架盒的做法反过来：**真声明判据**（它将来要验的东西），
    # 产出**不带**这些 metric → 全部判红 → REJECTED。
    # 「交不出东西」本身就是诚实的信号。
    #
    # 但「未实现」和「实现了但不达标」在看板上必须分得开，而且
    # 骨架盒**不该拖低整体验收率**——那跟拿开发期调试记录算验收率
    # 是同一个病。所以成熟度写在盒子上，由看板和聚合读它。
    maturity: Literal["live", "skeleton"] = Field(
        default="live",
        description=(
            "live = 腿已实现，acceptance 的读数有意义；"
            "skeleton = 结构已立、判据已声明、腿还没实现，"
            "读数不代表能力，不计入验收率"
        ),
    )

    # 产出的展示形态。盒子自己声明它的产出长什么样，而不是让看板去猜
    # （以前靠「result 里有没有 nodes 字段」猜，猜错就把一只盒子的产出
    #  渲染成另一只盒子的形状，看起来像渲染成功，其实是彻底错读）。
    # generic = 声明成通用 JSON 视图：没注册渲染器的产出落到这里，
    # 至少如实呈现，而不是掉进某个不相关的专用视图里。
    view: str = "generic"

    # **我这盒子的「投料条数」叫什么**（可空 = 不声明）
    #
    # **为什么要有它**（2026-11-01 实测撞出来的）：
    # runtime 的失败归因里有一条「投料是空的 → EMPTY_INPUT」，
    # 以前它是**写死一个业务字段名**的：`result.get("requirement_count") == 0`。
    # 一个**盒子专属的字段名**躺在 runtime 里 = 业务知识漏进内核：
    # runtime 不该知道哪只盒子管「需求」还是管「单据」。
    #
    # 现在由**盒子自己声明**：合同里写清「我的投料条数是哪个 metric」，
    # runtime 只按名字去读。**知识在盒子里，runtime 只按合同办事。**
    #
    # 不声明 = 不参与这条归因（runtime 会用另一条通用口径：
    # 所有判据的实测值都是空 → 也是「投料没东西」）。
    empty_input_metric: Optional[str] = Field(
        default=None,
        description="投料条数指标的名字（空 = 不声明）",
    )


# ============================================================
# 结果类型
# ============================================================

COMPATIBLE = "compatible"
INCOMPATIBLE = "incompatible"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class Compatibility:
    """一次声明层兼容判定的结果

    **`unknown` 不是失败，也不是通过**——它是「判不了」。
    把它当 `compatible` = 用猜测换证明；把它当 `incompatible` = 冤枉人。
    """

    status: str
    reason: str = ""
    # 判不出来的**具体位置**（字段路径），让人知道该去改哪份声明
    path: str = ""

    @property
    def ok(self) -> bool:
        return self.status == COMPATIBLE

    def __bool__(self) -> bool:  # pragma: no cover - 只是好用
        return self.ok


def _ok(reason: str = "") -> Compatibility:
    return Compatibility(COMPATIBLE, reason)


def _bad(reason: str, path: str = "") -> Compatibility:
    return Compatibility(INCOMPATIBLE, reason, path)


def _unknown(reason: str, path: str = "") -> Compatibility:
    return Compatibility(UNKNOWN, reason, path)


# ============================================================
# 类型规则（声明层与产物层共用）
# ============================================================

# 类型的「族」：跨族一定不兼容。
_FAMILY = {
    "string": "text",
    "enum": "text",
    "boolean": "bool",
    "boolean_or_na": "bool",
    "number": "num",
    "number_or_na": "num",
    "integer": "num",
}

# 「n/a」字面量：三态类型带的那一档。
_NA = "n/a"

# 下游要求 number 时，上游哪些类型**一定**给得出数
_NUM_OK = {"number", "integer", "number_or_na"}
# 下游要求 integer 时，上游哪些类型**一定**给得出整数
_INT_OK = {"integer"}
# 下游要求 boolean 时，上游哪些类型**一定**给得出布尔
_BOOL_OK = {"boolean"}


def scalar_compatibility(up: FieldDef, down: FieldDef, path: str = "") -> Compatibility:
    """标量类型之间的兼容判定（`enum` 单独处理）

    **判据是「上游可能产出的值集合 ⊆ 下游收下的值集合」**——
    所以带 `or_na` 的上游喂给不带的下游是**不兼容**（上游可能产 `"n/a"`），
    而上游 `integer` 喂给下游 `number` 是**兼容**（整数是数）。

    方向很重要：`up` 是**产出方**，而 `down` 是**接料方**。
    """
    up_t, down_t = up.type, down.type

    if up_t.startswith("ref:") or down_t.startswith("ref:"):
        # ref 的兼容要看被引用的那份声明，交给调用方递归处理
        return _unknown("ref: 的兼容要看被引用的声明", path)

    if down_t == "enum":
        return _enum_compatibility(up, down, path)

    up_fam = _FAMILY.get(up_t)
    down_fam = _FAMILY.get(down_t)
    if up_fam is None or down_fam is None:
        return _unknown(f"不认识的类型：上游 {up_t!r} / 下游 {down_t!r}", path)
    if up_fam != down_fam:
        return _bad(f"类型族不同：上游 {up_t!r}、下游 {down_t!r}", path)

    # 同族之内，细化
    if down_fam == "num":
        if down_t == "number":
            if up_t in _NUM_OK and up_t != "number_or_na":
                return _ok()
            if up_t == "number_or_na":
                return _bad(
                    f"上游是 {up_t!r}，可能产出 {_NA!r}——下游只收 number", path
                )
            return _bad(f"上游 {up_t!r} 喂不了下游 number", path)
        if down_t == "integer":
            if up_t in _INT_OK:
                return _ok()
            if up_t == "number":
                return _bad("上游是 number，可能产出小数——下游只收 integer", path)
            if up_t == "number_or_na":
                return _bad(
                    f"上游是 number_or_na，可能产出 {_NA!r} 或小数——下游只收 integer", path
                )
            return _bad(f"上游 {up_t!r} 喂不了下游 integer", path)
        # down == number_or_na：数、整数、三态数都收得下
        return _ok()

    if down_fam == "bool":
        if down_t == "boolean":
            if up_t in _BOOL_OK:
                return _ok()
            if up_t == "boolean_or_na":
                return _bad(
                    f"上游是 {up_t!r}，可能产出 {_NA!r}——下游只收 boolean", path
                )
            return _bad(f"上游 {up_t!r} 喂不了下游 boolean", path)
        # down == boolean_or_na
        return _ok()

    # text 族
    if down_t == "string":
        return _ok()
    return _unknown(f"下游 {down_t!r} 的兼容判不了", path)


def _enum_compatibility(up: FieldDef, down: FieldDef, path: str) -> Compatibility:
    """下游要 enum，上游能不能保证只产那几个值"""
    down_values = frozenset(str(v) for v in (down.values or []))
    if not down_values:
        return _unknown("下游 enum 没声明值集", path)

    if up.type == "enum":
        up_values = frozenset(str(v) for v in (up.values or []))
        if not up_values:
            return _unknown(
                "上游 enum 没声明值集——判不出它会不会产出下游不接的值", path
            )
        extra = up_values - down_values
        if extra:
            return _bad(
                "上游 enum 的值集不是下游的子集，多出："
                + "、".join(sorted(extra)),
                path,
            )
        return _ok()

    if up.type == "string":
        return _unknown(
            "上游是 plain string——判不出它会不会产出下游 enum 之外的值", path
        )
    if up.type in ("boolean", "boolean_or_na"):
        return _bad(f"上游 {up.type!r} 产布尔，下游要 enum 字符串", path)
    return _unknown(f"上游 {up.type!r} 喂不了下游 enum", path)


# ============================================================
# 声明层：两份 schema 的兼容判定
# ============================================================

def _resolve(schema_id: str, schemas: Any) -> Optional[SchemaDef]:
    """按 id 找 schema（schemas 可以是列表或 id→SchemaDef 映射）"""
    if not schemas:
        return None
    if isinstance(schemas, dict):
        found = schemas.get(schema_id)
        return found if isinstance(found, SchemaDef) else None
    for s in schemas:
        if isinstance(s, SchemaDef) and s.id == schema_id:
            return s
    return None


def _fields_of(schema: SchemaDef) -> dict[str, FieldDef]:
    """字段名 → 字段定义

    **不叫 `_field_map`**：那个名字属于已经退休的 `core/field_map.py`
    （它派生的是盒子间关系图）。同名会让人以为这里也在做那件事。
    """
    return {f.name: f for f in schema.fields}


def check_schema_compatibility(
    upstream: SchemaDef,
    downstream: SchemaDef,
    *,
    upstream_schemas: Any = None,
    downstream_schemas: Any = None,
    path: str = "",
) -> Compatibility:
    """下游的接料形状，能不能被上游的产出形状**保证**满足

    判的是**声明之间的包含关系**，不是拿某一份产物去试。

    Args:
        upstream: 上游声明的产出形状
        downstream: 下游声明的接料形状
        upstream_schemas: 解析上游 `ref:` 用的 schema 集（上游自己的）
        downstream_schemas: 解析下游 `ref:` 用的 schema 集（下游自己的）

    Returns:
        `compatible` / `incompatible` / **`unknown`**
    """
    up_schemas = upstream_schemas if upstream_schemas is not None else [upstream]
    down_schemas = downstream_schemas if downstream_schemas is not None else [downstream]

    up_fields = _fields_of(upstream)
    down_fields = _fields_of(downstream)

    # 下游必填的字段，上游必须**有**
    for name, dfield in down_fields.items():
        here = f"{path}.{name}" if path else name
        ufield = up_fields.get(name)
        if ufield is None:
            if dfield.required:
                return _bad(
                    f"下游必填字段 {name!r}，上游产出形状里没有这个字段", here
                )
            continue
        # 上游把它声明成**可选** → 上游可能不产出它 →
        # 下游的必填要求就**保证不了**。
        #
        # **为什么不能当 compatible**：这个函数问的是
        # 「下游的接料形状能不能被上游的产出形状**保证**满足」。
        # 上游说「这个字段我可能不给」= 它明确说了自己会给不全，
        # 这不是「推不出来」（unknown），是**能推出来**——
        # 推出来的是「不保证」。
        #
        # **该修的是上游的声明**（把它标成 required），不是放宽这条判定：
        # 放宽 = 装配期放行一份保证不了的形状对接，
        # 后果是运行时才缺字段（那时看板已经照常渲染了）。
        if dfield.required and not ufield.required:
            return _bad(
                f"下游必填字段 {name!r}，上游把它声明成可选——"
                f"上游可能不产出它，交接会缺字段"
                f"（该把上游的声明标成必填）",
                here,
            )
        res = _field_compatibility(
            ufield, dfield, up_schemas, down_schemas, here
        )
        if res.status != COMPATIBLE:
            return res
    return _ok()


def _field_compatibility(
    up: FieldDef,
    down: FieldDef,
    up_schemas: Any,
    down_schemas: Any,
    path: str,
) -> Compatibility:
    """一对字段的兼容判定（含 object / array / ref 的递归）"""
    up_t, down_t = up.type, down.type

    # ---- ref: 递归到被引用的那份声明 ----
    if up_t.startswith("ref:"):
        target = _resolve(up_t[4:], up_schemas)
        if target is None:
            return _unknown(f"上游的 {up_t!r} 解析不到", path)
        up_resolved = target
    else:
        up_resolved = None

    if down_t.startswith("ref:"):
        target = _resolve(down_t[4:], down_schemas)
        if target is None:
            return _unknown(f"下游的 {down_t!r} 解析不到", path)
        # 上游也是 ref → 比两份被引用的声明
        if up_resolved is not None:
            return check_schema_compatibility(
                up_resolved,
                target,
                upstream_schemas=up_schemas,
                downstream_schemas=down_schemas,
                path=path,
            )
        # 上游不是 ref → 上游的产出得**长得像**下游引用的那份声明
        return check_schema_compatibility(
            SchemaDef(id=f"{up.name}_shape", fields=up.properties or []),
            target,
            upstream_schemas=up_schemas,
            downstream_schemas=down_schemas,
            path=path,
        )

    if up_resolved is not None:
        # 上游是 ref、下游不是 → 下游要的那份形状，得被上游引用的那份声明满足
        return check_schema_compatibility(
            up_resolved,
            SchemaDef(id=f"{down.name}_shape", fields=down.properties or []),
            upstream_schemas=up_schemas,
            downstream_schemas=down_schemas,
            path=path,
        )

    # ---- object：递归进 properties ----
    if up_t == "object" and down_t == "object":
        up_props = {p.name: p for p in (up.properties or [])}
        for p in (down.properties or []):
            here = f"{path}.{p.name}" if path else p.name
            u = up_props.get(p.name)
            if u is None:
                if p.required:
                    return _bad(
                        f"下游 object 必填子字段 {p.name!r}，上游没有", here
                    )
                continue
            # 跟顶层同一个道理：上游说「这个子字段我可能不给」
            if p.required and not u.required:
                return _bad(
                    f"下游 object 必填子字段 {p.name!r}，上游把它声明成可选——"
                    f"上游可能不产出它，交接会缺字段",
                    here,
                )
            res = _field_compatibility(u, p, up_schemas, down_schemas, here)
            if res.status != COMPATIBLE:
                return res
        return _ok()

    # ---- array：递归进 items ----
    if up_t == "array" and down_t == "array":
        if up.items is None or down.items is None:
            return _ok()  # 没声明 items → 没有更细的要求
        return _field_compatibility(
            up.items, down.items, up_schemas, down_schemas, f"{path}[]"
        )

    # ---- 标量 / enum ----
    return scalar_compatibility(up, down, path)
