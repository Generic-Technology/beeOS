# BeeOS / beeBox 设计

> **本文是 BeeBox 的设计总稿**：把架构定位、Definition 声明形状、beeline 与内部组件编排、
> 装配校验、执行语义与实现边界放在一份文档里（原 `beebox-definition-schema.md`、
> `beebox-beeline-schema.md`、`beeline.md` 已并入本文）。
>
> 从 `core` 可直接导入 `BeeBox`、`Contract`、`Beeline` 和 `assemble`。盒子、契约和作业路线的定义分别见
> [`core/beebox.py`](../core/beebox.py)、[`core/contract.py`](../core/contract.py) 和
> [`core/beeline.py`](../core/beeline.py)。旧导入路径继续兼容，Queen 的升级决策行为保持不变。
> 机制层详述（组件与插件模型、递归组合）见 [`component-plugin-model.md`](./component-plugin-model.md)；
> 运行时细节见 [`runtime/README.md`](../runtime/README.md)；持久化见 [`runtime-persistence-model.md`](./runtime-persistence-model.md)；
> 仓库现状（盒子清单、实现边界）见 [README](../README.md)。

---

## 0. 架构宣言

BeeOS is a Business Fulfillment Operating System.

Its fundamental unit is the beeBox: a bounded Business Fulfillment Unit.

A Business Fulfillment fulfills a business intent under an explicit contract and policy, producing a verifiable business result.

> **beeBox 不是 workflow 容器**——而是 1 个有明确业务责任边界的履约单元；
> beeline / operation / runtime / queen 都是为了让这个履约单元成立而存在的**机制**，不是核心概念。
>
> **fulfill vs execute**：履约单元的核心语义是「业务目标是否被实现」（fulfill），
> 不是「怎么执行」（execute）；beeBox 围绕 fulfill 设计，不是围绕 execute 设计。

---

## 1. 产品定位和领域模型

### 1.1 第一性定义

> **beeBox 是 1 个 bounded Business Fulfillment Unit——一个有明确业务责任边界的履约单元。**

bounded 的含义是业务责任边界：

- **bounded business responsibility**——1 个 beeBox 负责 1 类业务履约，职责清晰
- **bounded contract**——1 个 beeBox 有 1 份明确的履约合同（业务结果 + 验收标准 + 例外条款）
- **bounded capabilities**——1 个 beeBox 自带履约所需的 schemas / beeline / 插件声明
- **bounded policies**——1 个 beeBox 有 1 份 queen 授权策略
- **bounded metrics**——1 个 beeBox 有 1 份自己的度量（质量 / 时效 / 成本）
- **bounded ownership**——1 个 beeBox 由 1 个 owner 负责运营

多个 beeBox 经任务编排串联 = 企业价值流（流转由任务的 `task_item` 图决定）。

### 1.2 核心层与机制层

| 层 | 概念 | 说明 |
|---|---|---|
| **核心层** | Business Fulfillment | 1 次业务履约：在合同 + 政策约束下执行 1 个业务意图，交付 1 个可验证的业务结果 |
| **核心层** | beeBox | 1 个 bounded 履约单元，承载一类业务责任 |
| **核心层** | 企业价值流 | 1...N 个 beeBox 在任务编排下形成的业务流 |
| **机制层** | definition | 盒子的声明：接收什么 task、交付什么 result、用什么策略与度量 |
| **机制层** | beeline | 1 类任务的标准作业路线，procedure 的步骤定义（有向图） |
| **机制层** | operation | 履约中的一步：声明 input / output / type |
| **机制层** | component / 插件 | 声明与装配层面：组件是节点，插件是挂在宿主上的横切扩展（`op.before` / `op.after` / `op.around` / `box.escalate` 等）|
| **机制层** | runtime | 执行器、状态机、验收、插件执行与持久化记录 |
| **机制层** | task run | 1 次履约的持久化执行实例（durable object）|
| **机制层** | queen | 盒子的自治决策配置（升级规则挂在盒级插件 `queen_escalation` 上）|
| **机制层** | schema | 盒子自带的数据形状定义 |

### 1.3 当前实现的形态

- **每个 BeeBox 是一个独立的业务包**。`beebox.py` 装配履约单元，`contract.py` 定义履约契约，
  `beeline.py` 编排履约路线。`internal/` 提供内部实现，`integrations/` 按需对接外部系统。
  包入口导出 `BOX` 和 `COMPUTERS`，目录和接入步骤见 [§3.6.2](#362-盒子目录布局)。
- **beeline 与盒子 1:1，住在盒子里**；definition 通过 `task[].beeline_id` + `beeline_version` 引用它。
- **盒子之间不声明固定依赖**：盒子在任务编排层面是原子履约单元，由谁承接、先后顺序
  由任务的 `task_item` 图（`task_item.beebox_id` / `pre_item`）决定，不写在盒子声明里。
- **没有独立的 release / instance / runtime 平台实体**：`version` 是 definition / beeline 的递增整数；
  `TaskRunIdentity` 里的 `release_id` / `runtime_id` / `instance_id` 是记录用的字符串标签
  （当前分别为 `box_id@vN`、`runtime_kanban`、`instance_kanban`）。
- **执行在进程内完成**：`kanban/trigger.py` 校验投料 → `runtime/executor.py` 按 beeline 执行 →
  `runtime/acceptance.py` 验收 → `runtime/service.py` 写入 PostgreSQL 五张表。

```mermaid
flowchart LR
    Box["盒子声明与组件\n(BoxDeclaration + Component)"] -->|assemble| Def["BeeBox\n(BeeBoxDefinition + Beeline)"]
    Def --> Task["task run\n(runtime executor)"]
    Task --> Result["result\n业务结果"]
    Result --> Acc{"acceptance"}
    Acc -->|通过| Done["completed\n交付"]
    Acc -->|不通过 + 例外| Out["rejected / failed / waiting_external"]
    Acc -->|escalate| Queen["queen 决策"]
    Queen -->|human_review| Wait["waiting_external\n等人给判定"]
    Queen -->|auto_resolve / observe_only| Out
```

### 1.4 边界关系

- **beeline 是机制层**：它描述履约**怎么走**，不定义履约**是什么**。
- **业务对象**：`task` 声明业务对象标识从哪个字段取（`subject_ref_field`）或从产出哪个键取
  （`subject_ref_from_result`），并声明 `subject_kind`；归档与看板按 `(subject_kind, subject_ref)` 分组。
- **度量与成熟度**：`result.maturity` 区分 `live`（实现腿已完成，读数有意义）与 `skeleton`
  （结构已立、判据已声明、腿未实现）；`skeleton` 不计入验收率。

---

## 2. Definition 声明与装配

### 2.1 顶层结构

`BeeBoxDefinition` 按 **Fulfillment 5 维度 + 度量 + 展示位 + 插件绑定** 组织：

| 块 | 维度 | 含义 | 字段 |
|---|---|---|---|
| **基础元信息** | — | 盒子基础标识 | `id` / `version` / `description` |
| **展示位** | — | 给人看的定位 | `display_name` / `value_stream` / `role` |
| **数据形状** | — | definition 自带的 schema 列表 | `schemas` |
| **履约意图** | Intent | 盒子接收什么 task | `task` |
| **履约合同** | Contract | 盒子交付什么业务结果（业务定义 + 验收标准 + 例外条款）| `result` |
| **履约政策** | Policy | 盒子的 queen 自治配置 | `queen` |
| **履约度量** | Metrics | 质量 / 时效 / 成本度量方式 + 目标值 | `metrics` |
| **插件** | — | 挂在整盒上的横切插件绑定 | `plugins` |

`definition.contract` 和装配后的 `box.contract` 都提供 `Contract` 视图。
视图中的 `task`、`schemas`、`result` 直接引用定义中对应的数据，序列化时仍保留原有字段结构。

**机制层**：`task[].beeline_id` + `beeline_version` 引用本盒的作业路线。
当前实现里 beeline **住在盒子里**（`boxes/<box>/beeline.py`），与盒子 1:1，不跨盒共享。
`schema` / `queen` / `metrics` 都是 definition 自身内容，不引用外部对象。

**盒子之间怎么连不在 definition 里**：由谁承接、先后顺序由任务的 `task_item` 图
（`beebox_id` 指定承接盒子、`pre_item` 串起依赖）决定。

### 2.2 声明源：`BoxDeclaration`

业务盒的 `contract.py` 用 `CONTRACT_FIELDS` 声明任务输入、产出、验收和例外规则。
`beebox.py` 把这些字段与身份、路线引用、政策和度量一起传给 `BoxDeclaration`。
Core 在装配时生成 `BeeBoxDefinition`，通过 `BOX.contract` 提供任务、数据结构和结果的统一视图。

| 字段组 | 字段 | 含义 |
|---|---|---|
| 基础 | `id` / `version` / `description` | 盒子标识、版本（默认 1）、说明 |
| 展示 | `display_name` / `value_stream` / `role` | 显示名、所属企业价值流、业务职责 |
| 投料入口 | `task_type` / `task_schema` / `task_trigger` | task 类型、输入 schema id、触发条件描述 |
| 投料属性 | `accepts_free_text` | 是否接收业务自然语言输入（默认 `false`）|
| 业务对象 | `subject_ref_field` / `subject_ref_from_result` / `subject_ref_subfield` / `subject_kind` | 本次履约处理或产生的业务对象标识及其种类 |
| 产出契约 | `result_type` / `result_schema` / `result_description` | 结果类型、产出 schema id、产出说明 |
| 验收与例外 | `acceptance` / `exceptions` | 判据列表与例外条款列表（见 §2.4）|
| 契约属性 | `maturity` / `artifact_view` / `empty_input_metric` | 成熟度（`live` / `skeleton`）、展示形态、投料条数指标名 |
| 作业路线 | `beeline_id` / `beeline_version` / `beeline_description` | 绑定的作业路线标识与版本 |
| 政策与度量 | `queen` / `metrics` | 自治配置与度量定义 |
| 插件 | `plugins` / `requires_plugins` | 盒级插件声明与必需插件类型 id 列表 |

作业路线里的 `Component`（作业组件 = 一跳）与 `CompositeComponent`（复合组件，含 `children`）
见 §3。

### 2.3 数据形状

```yaml
beeBox_definition:
  # ---- 基础元信息 ----
  id: string
  version: integer
  description: string

  # ---- 展示位 ----
  display_name: string
  value_stream: string
  role: string

  # ---- 数据形状：盒子自带的 schema 列表 ----
  schemas:                  # 0...N 个 schema（按 id 定位，无 version）
    - id: string
      description: string    # 可选
      fields:                # 1...N 个字段
        - name: string
          type: string        # 取值见下表
          required: boolean   # 默认 true
          description: string # 可选
          # object / array / enum / media 字段的属性见下表

  # ---- 履约意图（Intent）----
  task:                      # 1...N 类 task
    - type: string
      task_schema: string
      beeline_id: string
      beeline_version: integer
      trigger: string        # 可选
      accepts_free_text: boolean        # 默认 false
      subject_ref_field: string         # 可选
      subject_ref_from_result: string   # 可选
      subject_ref_subfield: string      # 可选
      subject_kind: string              # 声明前两项任一时必须声明

  # ---- 履约合同（Contract）----
  result:
    type: string
    result_schema: string
    description: string                  # 默认空串
    acceptance:
      - metric: string
        op: enum                         # gte / lte / eq / in / match
        value: any
    exceptions:
      - condition: string
        action: enum                     # no_deliver / rollback / escalate
        reason: string                   # 默认空串
    maturity: enum                       # live / skeleton（默认 live）
    view: string                         # 默认 generic
    empty_input_metric: string           # 可选

  # ---- 履约度量（Metrics）----
  metrics:
    quality: [MetricDef, ...]
    latency: [MetricDef, ...]
    cost: [MetricDef, ...]
  # MetricDef: name / definition / target / unit / direction

  # ---- 履约政策（Policy）----
  queen:
    authorization:
      task_routing: enum                 # allow / observe_only / off（默认 allow）
      exception_handling: enum           # allow / observe_only / off（默认 allow）
      continuous_improvement: enum       # allow / observe_only / off（默认 observe_only）
    rules:                               # 各项均为可选对象
      task_routing: object
      exception_handling: object
      continuous_improvement: object

  # ---- 盒级插件绑定（由 BoxDeclaration.plugins 编译而来）----
  plugins:
    - id: string                         # 插件类型 id
      extension_point: string            # 作用钩子，如 box.escalate
      params: object
      implementation_key: string         # 实现在哪张表里（装配产物）
```

**字段类型（`FieldDef`）**：

| 类型 | 写法 | 附加字段 |
|---|---|---|
| **基础类型** | `string` / `number` / `boolean` / `integer` | — |
| **对象类型** | `object` | 必填 `properties`（嵌套 `FieldDef` 列表）|
| **数组类型** | `array` | 必填 `items`（元素 `FieldDef`）|
| **枚举类型** | `enum` | `values` 声明合法取值表 |
| **schema 引用** | `ref:<schema_id>` | 引用本 definition `schemas` 块内的 schema id |
| **媒体字段** | 任意基础类型 + `media: image` | 可选 `media_accept`（接受的 MIME 类型列表，未声明用默认集）|

`object` 缺 `properties` 或 `array` 缺 `items` 时在模型校验阶段报错。

### 2.4 task / result / metrics / queen 的取值约束

- `acceptance[].op` 只能是 `gte` / `lte` / `eq` / `in` / `match`；
  判据的 `metric` 必须是结果 schema 能读到的字段。
- `exceptions[].action` 只能是 `no_deliver` / `rollback` / `escalate`；
  `condition` 是能对产出求值的条件表达式（语法真源在 [`core/internal/conditions.py`](../core/internal/conditions.py)）。
- `maturity="skeleton"` 表示结构已立、判据已声明、实现腿未完成；看板不把它的读数计入验收率。
- `MetricDef`：`name` / `definition` / `target` / `unit`（`pct` / `s` / `count`，默认 `pct`）/
  `direction`（`higher_is_better` / `lower_is_better`，默认 `higher_is_better`）。
- `queen.authorization` 三档与 `rules` 三项均为声明；runtime **不消费** `rules` 里的升级规则。
- **升级规则（`escalation_rules`）已退休，不再放在 `queen.rules.exception_handling`**：
  写入该键会在模型校验时报错。升级决策已收编成盒级插件 `queen_escalation`，
  规则的唯一真源是 `BoxDeclaration.plugins` 里该插件的 `params.escalation_rules`。
  详见 [`component-plugin-model.md`](./component-plugin-model.md)。

### 2.5 字段约束与引用机制

- **模型一律 `extra="forbid"`**：写了不认识的字段当场报错，不静默丢弃。
- **必填字段**：`id` / `version` / `task` / `result` / `queen` / `metrics` 不可省略（`schemas` 可为空）。
- **schemas id 唯一**：definition 内 `schemas` 列表的 `id` 唯一。
- **schema 引用存在**：所有 schema 引用必须指向本 definition 的真实 schema id。
- **task 必填 beeline**：每条 task 必填 `beeline_id` + `beeline_version`。
- **业务对象标识**：声明了 `subject_ref_field` 或 `subject_ref_from_result` 就必须声明 `subject_kind`。
- **authorization 合法**：每类授权只能是 `allow` / `observe_only` / `off` 之一。
- **version 演进**：`version` 为递增序列号；当前实现没有独立的 release / instance 实体。

| 引用类型 | 必填字段 | 说明 |
|---|---|---|
| **beeline 引用** | `beeline_id` + `beeline_version` | 位于 task 块内；指向本盒的作业路线（1:1）|
| **schema 引用** | `task_schema` / `result_schema` / `ref:<schema_id>` | 必须指向本 definition `schemas` 块内真实存在的 schema id |
| **插件类型** | `plugins[].id` | 必须是已在 `core/internal/plugins.py` 登记实现的插件类型；装配期校验宿主与扩展点 |

`queen` / `schemas` / `metrics` 是 definition 自身内容，不引用外部对象。

### 2.6 装配与校验

`assemble(declaration, components, *, schemas, handlers)` 返回 `BeeBox`，其中包含
`definition`、`beeline`、`handlers`、`plugin_context` 和 `report`。旧名称 `AssembledBox` 是同一类型的别名。
声明自相矛盾时装配器会汇总问题并抛出 `AssemblyError`。
接入层在 `kanban/trigger.py` 注册盒子时，使用 `BOX.handlers` 创建 `HandlerRunner`。

**装配校验（C1–C12，全部在装配期执行，由 `tests/test_scaffold.py` 常驻守卫）**：

| # | 校验 | 不这么做会怎样 |
|---|---|---|
| C1 | 每个 op 有 handler | 履约跑到那一跳才炸（`no handler for op_type`） |
| C2 | `input_from` 指向的 op 存在，且其 `output` 与本 op 的 `input` 形状兼容（允许上游多字段 / 必填性覆盖） | 声明的数据来源落空，产出形状对不上 |
| C3 | 恰好一个入口 op（`input_from="external"`），且 `task_schema` 与它的 `input` 形状兼容 | 投料的形状跟第一跳期待的形状不是一回事 |
| C4 | `next` 边指向真实 op，且目标 `input` 与本 op `output` 形状兼容 | runtime 沿 `next` 喂数据，喂的形状不是下一跳声明的形状 |
| C5 | op 图无环、且没有孤岛 op（都能从入口走到） | 链断在某处，那一跳永远不跑，也不报错 |
| C6 | op 的 `input`/`output` 都是本盒声明过的 schema | 引用一个不存在的 schema id，没有任何校验会响 |
| C7 | `task_schema` / `result_schema` 都存在 | 引用落空 |
| C8 | 每条判据的 metric 都在产出 schema 的字段里 | 判据永远读不到值 → 恒过（假绿灯）或恒红 |
| C9 | 每条例外条件是 `field op value` 三段式、字段在产出 schema 里 | 规则写在那里，**永远不触发**（安静地没做） |
| C10 | 末跳（无 `next` 的 op）的 `output` == `result_schema` | 产出的形状跟声明的产出契约不是一回事 |
| C11 | `maturity="live"` 的盒子至少有一条判据 | 零判据被判成「全过」——「看起来成功，其实什么也没验」的谎 |
| C12 | `subject_ref_field` 在投料 schema 里；`subject_ref_field` / `subject_ref_from_result` 必配 `subject_kind` | **声明了却拿不到** → 归档时这条履约记录归不到任何工作单元 |

C9 的条件语法用**被验者自己的解析器**（`core/internal/conditions.py`，`runtime/acceptance.py` 从那里取并继续导出，一处定义多处引用），不另写一份。

> 装配算法见 `core/internal/assembly.py`，装配器与体检台共用的声明校验见 `core/internal/validation.py`。

---

## 3. beeline 与内部组件

> beeline 是 1 类任务的标准作业路线，本质是 1 张有向图——节点是 operation，
> `next` 字段是节点之间的有向边（支持顺序 / 并发 / 分支）。
> 路线与组件定义见 [`core/beeline.py`](../core/beeline.py)，装配算法见 [`core/internal/assembly.py`](../core/internal/assembly.py)。

### 3.1 beeline 住在盒子里

beeline **住在盒子里**（`boxes/<box>/beeline.py`），目前不独立成文、不跨盒共享。

每只盒子有一条履约路线。路线引用的数据结构来自本盒的 `internal/schemas.py`，
各步骤的处理函数由 `internal/handlers.py` 提供。装配器将组件声明编译为 `Operation`，
Runtime 按 `op.type` 从处理函数表中找到具体实现。

放在仓库顶层一个单独的目录，只会让人以为存在一种「可复用的跨盒作业路线」，
而实际上一条都没有。

**但「不归 definition 管」这一点仍然成立**：definition 不内嵌路线，
它通过 `task[].beeline_id + beeline_version` **引用**它。
位置和引用方式是两件事。

将来如果真出现跨盒流程（一条发版路线串起 dev → test → ops），
那应该另立一层（比如 `flows/`），而不是把顶层那个独立目录留着等它长大——
而且跨盒 beeline 需要先有模型支持：`Operation.input_from` 现在只接受
`"external"` 或同一条 beeline 内的 op_id。

```mermaid
flowchart LR
    Box[beeBox definition] -->|task.beeline_id + version| Beeline[beeline]
    Box -. contract / policy .-> Beeline
    Beeline --> Op1[operation]
    Beeline --> Op2[operation]
    Beeline --> OpN[operation]
```

### 3.2 两份形状：声明用的 `Component` 与运行时的 `Operation`

| 层 | 类 | 文件 | 用途 |
|---|---|---|---|
| 盒子声明 | `Component` / `CompositeComponent` | `core/beeline.py` | 盒子只写「这一跳/这一段是什么」|
| 装配产物 | `Operation` / `Beeline` | `core/beeline.py` | 装配器编译出的可序列化作业路线，运行时与落盘使用 |

`assemble()` 把 `Component` 列表编译成 `Operation` 树：

| 声明（`Component`） | 编译后（`Operation`） |
|---|---|
| `op_id` | `op_id` |
| `type`（留空用 `op_id`） | `type` |
| `input_from` / `input` / `output` | 同名字段 |
| `next: list[str]` | `next: list[NextRef]`（无条件边）|
| `bee_type`（留空用 `op_id`） | `bee: Bee(type=...)` |
| `external_system` | `external_system` |
| `idempotency` | `idempotency` |
| `leaves_artifact` | `leaves_artifact` |
| `timeout_seconds` | `timeout_seconds` |
| `plugins` / `requires_plugins` | `plugins`（`PluginBinding` 列表）|
| `handler` | 不进 `Operation`（实现走盒子的 handler 表）|
| `CompositeComponent.children` | `Operation.children`（递归）|

`CompositeComponent` 没有 `handler` 字段，`Component` 没有 `children` 字段——
「既有实现又有子组件」在声明层就写不出来。装配后 `Operation.children` 非空即复合组件。

### 3.3 声明形状示例

```python
Component(
    op_id="read_receipt",
    type="read_receipt",
    input_from="external",
    input="schema_receipt_input",
    output="schema_receipt_parsed",
    next=["verify_receipt"],
    idempotency=Idempotency(mode="optional"),
    leaves_artifact=False,
    timeout_seconds=60.0,
    plugins=[PluginSpec(id="...", extension_point="op.after", params={})],
)
```

`CompositeComponent` 与 `Component` 的字段基本相同，但**必须有 `children`（至少 1 个）**，
没有 `handler`；`idempotency` / `leaves_artifact` 可留空，由子节点推导，声明了就必须与推导一致。

### 3.4 `Beeline` 顶层结构

```yaml
beeline:
  id: string                 # beeline 唯一标识
  version: integer           # 递增序列号
  description: string        # 人类可读说明
  operations:                # 1...N 个根节点（最小 1）
    - op_id: string
      type: string
      input_from: string     # external = task 输入；或某个 op_id
      input: string          # 输入态 schema id
      output: string         # 输出态 schema id
      next:
        - op_id: string
          when: string       # 条件表达式（可选；无条件边为 None）
      idempotency:           # 可选
        mode: enum           # required / optional / forbidden
        key: string          # mode=required 时必填
      bee:                   # 叶子节点必有其一（bee 或 external_system）
        type: string
        params: object
      external_system:       # 可选
        id: string
        interface: string
      timeout_seconds: number # 可选，> 0；这一跳的总时间预算
      plugins:               # 装配后的插件绑定
        - id: string
          extension_point: string
          params: object
          implementation_key: string
      children:              # 非空 = 复合组件（递归的 Operation 集合）
        - ...                # 同上结构
      leaves_artifact: boolean  # 默认 false
```

### 3.5 编排关系

beeline 是一张**有向图**——operation 是节点，`next` 是边：

| 编排 | next 怎么写 |
|---|---|
| **顺序** | 1 个 `next` 元素，无 `when` |
| **并发（fan-out）** | 多个 `next` 元素，无 `when` |
| **分支** | 多个 `next` 元素，各自带 `when`（互斥）|
| **汇聚（fan-in）** | 多个 op 的 `next` 指向同一 op |

**当前已注册盒子**的 beeline 均为线性链（无分支、无复合组件）；分支与递归组合由模型与执行器支持，
复合组件的装配与执行细则见 [`component-plugin-model.md`](./component-plugin-model.md) §14。

#### 3.5.1 复合组件（递归）

- 复合组件是一段独立作用域：它有自己的输入/输出与内部入口、末跳。
- `op_id` 在**整棵树**内唯一（运行时执行记录按 `op_id` 平铺索引，撞名会互相覆盖）。
- 每个作用域单独做无环校验；跨作用域的 `next` 由装配期拒绝。
- 复合组件的 `leaves_artifact` / `idempotency` / `timeout_seconds` 由子节点推导：
  - `leaves_artifact`：任一叶子声明了就是；
  - `idempotency`：任一叶子 `forbidden` → `forbidden`；全部 `required` → `required`；否则 `optional`；
  - `timeout_seconds`：父声明的预算不得小于任一子节点的预算（子预算大于父 = 永远不会触发）。

### 3.6 举例与布局

#### 3.6.1 项目档案盒的履约路线

`beeline_project_archive_v1` 从输入校验开始，经过内网录入和官网发布，最后汇总交付结果。

```mermaid
flowchart TB
    Intake[project_archive_intake] --> Record[project_archive_record]
    Record --> Publish[project_archive_publish]
    Publish --> Packager[project_archive_packager]
```

路线包含 4 个步骤。输入校验未通过时，录入步骤跳过内网调用。
当 `recorded` 为假时，发布步骤跳过官网调用。最后一步把错误信息和两项验收指标写入产出。

#### 3.6.2 盒子目录布局

以[项目档案盒](../boxes/project_archive/README.md)为例，包内文件按以下职责组织。

```text
boxes/project_archive/
  README.md                  # 业务说明、配置和验收口径
  __init__.py                # 对外导出 BOX 和 COMPUTERS
  beebox.py                  # 履约单元，构造 DECLARATION 并装配 BOX
  contract.py                # 履约契约，提供 CONTRACT_FIELDS
  beeline.py                 # 履约路线，声明 COMPONENTS
  internal/
    __init__.py
    handlers.py              # op.type 到处理函数的映射 HANDLERS
    schemas.py               # 数据结构 ALL_SCHEMAS
    measure.py               # 度量计算表 COMPUTERS
  integrations/              # 可选，按外部系统组织
    __init__.py
    intranet.py              # 内网档案 API
    publish.py               # 官网发布和上线回读
```

例如，内网回读时由 `integrations/intranet.py` 请求项目详情，
`internal/handlers.py` 逐字段比较并设置 `recorded`，
`contract.py` 声明 `recorded` 必须为真。更换内网接口时可以保留原有验收标准。

在仓库根目录执行以下命令即可生成一只带外部集成目录的示例盒子并注册。

```bash
python scripts/new_box.py picking_box --display-name 拣货盒 --integrations --apply
```

不需要外部集成时省略 `--integrations`。`--apply` 会更新 `kanban/trigger.py`、
根 README 的盒子清单及 `pyproject.toml` 的打包清单。生成的盒子处于 `skeleton` 阶段，
还需要补齐业务处理、验收标准和测试。

以项目档案盒为例，`kanban/trigger.py` 中每个业务包只登记一次。

```python
from boxes import project_archive

register_box(project_archive)
```

`register_box` 从 `BOX` 取得定义、路线、处理函数和装配时冻结的插件上下文，从 `COMPUTERS` 取得度量算法。
注册时会检查盒子 ID 是否重复，以及度量算法是否与声明一一对应。
接入层统一构造执行器并填充注册表，Runtime 通过 `BoxBinding` 获取履约所需的对象。

### 3.7 加载与字段约束

#### 3.7.1 加载

```python
from boxes.project_archive import BOX

BOX.contract.result.acceptance                   # 验收规则
BOX.beeline.get_operation("project_archive_record")  # 内网录入步骤
BOX.beeline.get_start_operations()               # 入口步骤
print(BOX.report.summary())                      # 装配报告
```

#### 3.7.2 字段约束与入口校验

- **模型 `extra="forbid"`**：不认识的字段当场报错。
- **必填字段**：`id` / `version` / `description` / `operations`；`operations` 至少 1 条。
- **op_id 全树唯一**：整棵 beeline 树内不能重复（复合组件的子节点也计入）。
- **资源互斥**：每个 `Operation` 必须有 `bee` / `external_system` / `children` 之一；有实现与有子组件互斥。
- **next 引用存在**：每个 `next.op_id` 必须指向树内真实存在的 op。
- **无环**：每个作用域内的 `next` 不能成环（DAG）；跨作用域的 `next` 由装配期拒绝。
- **input_from 合法**：`external` 或树内真实存在的 `op_id`。
- **idempotency 合法**：`mode` 只能是 `required` / `optional` / `forbidden`；
  `mode=required` 时必填 `key`。
- **timeout 合法**：`timeout_seconds` 必须大于 0，留空表示不限。
- **插件合法**：`plugins[].id` 必须是已登记的插件类型，且允许挂在当前宿主与扩展点上。

入口校验的代码位置：

| 位置 | 校验内容 |
|---|---|
| `Operation.validate_resource` | 资源互斥与必需性、`required` 必须有 `key` |
| `Beeline.validate_graph` | `op_id` 唯一、`next` 与 `input_from` 引用存在、每个作用域无环 |
| `core/beebox.py::assemble` | 装配期检查（C1–C12，含形状兼容、判据可达、例外可触发、业务对象标识可得，见 §2.6）|
| `runtime/executor.py::BeelineExecutor` | 从入口 op 开始执行，按 `op.type` 分派给盒子 `internal/handlers.py` 提供的处理函数 |

### 3.8 运行时读取的 op 级声明

| 声明 | runtime 如何使用 |
|---|---|
| `idempotency.mode` | 决定传输类失败后能否重放。`forbidden` 禁止重试，`optional` 和 `required` 允许有限次重试。不可重复执行的动作应使用 `forbidden` |
| `leaves_artifact` | 链没走完时决定落 `partially_completed`（现场有残留）还是 `failed`（什么都没留下）|

项目档案盒声明 `idempotency.mode=required`，键为 `task_id`。
装配时会校验声明是否包含键，Runtime 尚未实现跨履约的按键去重。

**`forbidden` 的用法**：不可重复的动作（发通知、扣库存）声明成
`mode=forbidden`，而不是 `required`——两者语义不同：
`required` 是「重复执行要幂等」，`forbidden` 是「根本不该执行第二次」。

**幂等性策略举例（`wms_requirement`）**：

| operation | mode | key | 原因 |
|---|---|---|---|
| `split_source_sentences` | optional | — | 未声明跨履约去重；当前允许按重试策略重放 |
| `extract_requirements` | optional | — | LLM 抽取有采样，不能声称重复执行必同结果 |
| `build_requirement_set` | optional | — | 同上 |
| `verify_graph_fidelity` | optional | — | 同上 |
| `package_requirement_set` | optional | — | 同上 |

> 上面这张表是当时 `wms_requirement` 盒子的例子（盒子已删）；`required` 仅在
> `tests/fixtures/sample_box/beeline.py` 中演示。

---

## 4. 核心契约与执行语义

### 4.1 履约合同

每个 beeBox 的 `result` 块是一份履约合同：

- **业务结果定义**：`result.type`、`result.result_schema`、`result.description`
- **验收标准**：`result.acceptance`——`AcceptanceRule(metric, op, value)`，`op` 取
  `gte` / `lte` / `eq` / `in` / `match`；判据的 `metric` 必须能从产出读得到
- **例外条款**：`result.exceptions`——`ExceptionRule(condition, action, reason)`，`action` 取
  `no_deliver`（明确不交付）/ `rollback`（补偿，尚未实现）/ `escalate`（升级）
- **度量**：`metrics.quality` / `latency` / `cost`，每条 `MetricDef(name, definition, target, unit, direction)`

验收结论有三态：通过、不通过、不适用（`n/a` 哨兵，表示该判据对本次产出用不上，不算通过也不算失败）。

### 4.2 task run 履约

**核心关系**：beeBox 定义 1 类业务履约；task run 是 1 次履约事实的运行记录（durable object）。

`TaskRun` 顶层字段：

| 字段 | 含义 |
|---|---|
| `identity` | 创建瞬间固化的身份：`task_run_id` / `originator` / `intent` / `contract_ref` / `release_id` / `beeline_id` / `beeline_version` / `runtime_id` / `instance_id` / `subject_ref` / `subject_kind` / 时间戳 |
| `status` | 履约状态（9 状态机，见 §4.4）|
| `current_op` | 当前执行的 op |
| `operations` | 按 `op_id` 索引的 `OperationRecord`：`status` / `input` / `output` / `error` / `error_kind` / `attempts` / `handler_succeeded` / 时间戳 |
| `event_log` | 持久化事件流（`task_triggered` / `op_start` / `op_finish` / `status_change` / `acceptance_*` 等）|
| `result` | 业务结果数据（引用 `result_schema`）|
| `acceptance` | 验收判定：`status` / `passed_rules` / `failed_rules` / `not_applicable_rules` / `rejection_class` / `exception_action` / `queen_decision` |
| `pending_external` | 等待外部时的内容：`kind` / `question` / `failed_rules` / `decidable_by` |
| `policy_decision` | Queen 决策记录：`decision` / `reason` / `triggered_rule` / `unusable_rules` |
| `evidence` | 证据包：`event_log` + `operations` + 成本与耗时 |
| `plugin_trace` | 插件执行事实（三态 `completed` / `rejected` / `failed`，按 `op_id` 或盒级）|

**触发流程**：`kanban/trigger.py` 校验 box / task_type / 投料形状 → `create_task_run`（`triggered`）→
执行器按 beeline 执行 → 验收 → `runtime/service.py` 写入 PostgreSQL 五张表。当前同步执行。

### 4.3 版本引用

- `definition.version` 与 `beeline.version` 是整数版本；task 块通过 `beeline_id` + `beeline_version` 引用。
- task run 创建时把 `contract_ref`（result schema id）、`release_id`（`box_id@vN`）、
  `beeline_id` + `beeline_version` 固化在 `identity` 里，后续记录以此为准。
- 当前没有独立的 release / instance 实体与切流机制；升级即代码与声明版本更新，
  已落盘的 task run 记录保持自身事实不变。

### 4.4 状态机与交付口径

**TaskRun 9 状态**（转移白名单在 `runtime/models.py::ALLOWED_TRANSITIONS`）：

| 状态 | 含义 |
|---|---|
| `triggered` | task run 已创建，等待执行 |
| `running` | 正在按 beeline 执行 operation |
| `retrying` | 这一跳传输类失败，正在重试（仅传输类失败；受 `idempotency.mode` 约束；有上限）|
| `partially_completed` | 链没走完，但已有 op 声明留下了产物/副作用（终态）|
| `waiting_external` | 等外部给说法（当前落地为等人给判定）|
| `compensating` | 触发补偿（未实现，反向 op 设计未定）|
| `rejected` | 合同例外触发，明确不交付（终态）|
| `completed` | beeline 走完且验收通过 = 交付了 |
| `failed` | 没成且没人接：判据没过且无匹配例外 / 重试耗尽 / op 失败且无残留 |

**验收结论改写履约层状态**：

| 验收结果 | 履约层落到 |
|---|---|
| 通过 | `completed` |
| 不通过 + 例外 `no_deliver` | `rejected` |
| 不通过 + 例外 `escalate` + queen 判 `human_review` | `waiting_external` |
| 不通过 + 例外 `escalate` + 其它决策 | `rejected` |
| 不通过 + 例外 `rollback` | 状态不变（补偿未实现）|
| 不通过 + 没匹配到例外 | `failed` |

**Acceptance 4 状态**（独立阶段）：`awaiting_acceptance` → `accepted` / `rejected`；
`compensating_acceptance` 为补偿分支（尚未实现）。

---

## 5. 实现设计

### 5.1 definition 与装配

导入盒子包时，`beebox.py` 构造 `BoxDeclaration` 并调用 Core 的装配入口。
输入依次来自盒子声明、路线组件、数据结构和处理函数表。

```python
BOX = assemble(DECLARATION, COMPONENTS, schemas=ALL_SCHEMAS, handlers=HANDLERS)
```

- `BOX.definition` 和 `BOX.beeline` 分别为编译生成的 `BeeBoxDefinition` 和 `Beeline`。
- 装配校验覆盖：每跳有实现、数据来源自洽、入口与末跳形状、无环无孤岛、schema 引用、判据可达、
  例外可触发、业务对象标识可得等（C1–C12，见 §2.6）。
- 所有模型 `extra="forbid"`：写错字段当场报错，不静默丢弃。

### 5.2 组件与插件

- **组件**：`Component`（作业组件，一跳，有 handler）与 `CompositeComponent`（复合组件，含 `children`，
  无 handler）；递归组合把盒子变成最外层作用域。详见 [`component-plugin-model.md`](./component-plugin-model.md) §14。
- **插件**：宿主是作业组件 / 复合组件 / 盒子三种；插件类型须在 `core/internal/plugins.py` 登记，声明包含类型 id、
  扩展点与参数，装配后编译成可序列化的 `PluginBinding`。详见 [`component-plugin-model.md`](./component-plugin-model.md)。
- 当前内置插件类型只有 `queen_escalation`（盒级升级决策，runtime 级）与 `op_watchdog`
  （op 级 / 复合组件级超时看门狗，`watchdog_spec`）；旧盒子自带的业务插件已随盒子一起删除。

### 5.3 执行器与作业路线

- `runtime/executor.py::BeelineExecutor`：按 `next` 推进、按 `when` 条件选分支、递归执行复合组件；
  重试与尝试次数计入 `OperationRecord.attempts`。
- `runtime/runner.py::HandlerRunner` 按 `op.type` 分派，具体业务逻辑来自各盒子的 `internal/handlers.py`。
- `idempotency.mode` 决定传输类失败后能否重放；`leaves_artifact` 决定失败时落
  `partially_completed` 还是 `failed`；`timeout_seconds` 是整跳时间预算，到期不再开新尝试。
- 其他机制模块：`runtime/contract.py`（投料结构契约闸）、`runtime/handoff.py`（盒间接力）、
  `runtime/finalize.py`（产出定案：形状闸 + 盒级核验）、`runtime/plugins.py`（插件执行机制）、
  `runtime/service.py`（持久化受理 / 执行 / 判定 / 接管）。

### 5.4 验收与人工等待

- `runtime/acceptance.py` 评估 `result.acceptance`，不适用项记入 `not_applicable_rules`，不当作失败。
- 失败且命中 `escalate` 时由 queen 决策；`human_review` 使履约停在 `waiting_external`，
  `pending_external` 记录等待内容。
- 人工判定通过 `POST /api/orders/{order_id}/decision` 进入 `runtime/service.py::decide_order`，
  记录决定并继续/结束履约（旧 `/api/runs/{id}/decision` 与 `runtime/resume.py` 已删除）。外部系统回调分支尚未实现。
- `rollback` 与补偿动作尚未实现。

### 5.5 Queen 的自治边界

- **什么时候升级由盒子决定**：例外里写 `action="escalate"`。
- **升级之后怎么办由盒级插件 `queen_escalation` 决定**：规则住在该插件参数
  `params.escalation_rules` 里（`queen.rules.exception_handling.escalation_rules` 已退休，
  写入会在模型校验时报错）。
- **决策词由 runtime 定义**：`human_review` / `auto_resolve` / `observe_only`；
  没命中规则时默认 `human_review`（交给人，不擅自拒掉）。
- 决策记入 `task_run.policy_decision`，可追溯；runtime 不出现业务词。

### 5.6 看板与体检台

| 页面 | 位置 | 面向 | 能力 |
|---|---|---|---|
| **看板** | CLI（`python -m kanban.cli`）+ Web 控制台（`/`）| 运行观察 | 任务、盒子目录、履约评测与 Agent Access；只读展示与投料，不改声明 |
| **体检台** | Workshop（`/workshop`）| 盒子声明检查 | 只读展示声明体检结论（三态：通过 / 有问题 / 没验到）|

两者由同一个 Python 服务（`kanban/web.py`）托管，前端源码在 `frontend/`（React + TypeScript + Vite）。
体检结论的判定住在 `runtime/box_health.py`，守卫与页面共用同一份判定。

---

## 6. 尚未实现（边界）

以下能力在设计稿里出现过，但当前代码**没有实现**，不作为现状：

- 独立的 release / instance / runtime 平台对象与切流、回滚
- 补偿（反向 op）与 `compensating` / `compensating_acceptance` 分支
- 外部系统回调式的等待与恢复
- 跨履约幂等台账。项目档案盒已声明幂等键，跨履约去重的实现边界见 §3.8。
- 对外接入面实现（`access/` 目前是骨架，见 [`agent-integration.md`](./agent-integration.md)）
