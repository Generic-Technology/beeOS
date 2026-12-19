# BeeBox definition schema

> 本文描述**当前实现**的数据形状，代码真源是 [`core/models.py`](../core/models.py) 与 [`core/scaffold.py`](../core/scaffold.py)。
> 盒子在 `boxes/<box>/definition.py` 里用 `BoxDeclaration` 声明，在 `boxes/<box>/beeline.py` 里用 `Component` 列表声明作业路线，
> 由 `boxes/<box>/__init__.py` 的 `assemble(...)` 校验并编译出运行时的 `BeeBoxDefinition` 与 `Beeline`。
> 字段与约束以代码为准；文档与代码不一致时改文档。

---

## 1. 顶层结构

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

**机制层**：`task[].beeline_id` + `beeline_version` 引用本盒的作业路线。
当前实现里 beeline **住在盒子里**（`boxes/<box>/beeline.py`），与盒子 1:1，不跨盒共享。
`schema` / `queen` / `metrics` 都是 definition 自身内容，不引用外部对象。

**盒子之间怎么连不在 definition 里**：关系归协作边界声明（`fulfillment_scopes/<边界>/`），
由 [`fulfillment-scope.md`](./fulfillment-scope.md) 描述。

---

## 2. 声明源：`BoxDeclaration` + `Component`

盒子的声明源是 `BoxDeclaration`（`core/scaffold.py`），不是手写 `BeeBoxDefinition`。

| 字段组 | 字段 | 含义 |
|---|---|---|
| 基础 | `id` / `version` / `description` | 盒子标识、版本（默认 1）、说明 |
| 展示 | `display_name` / `value_stream` / `role` | 显示名、所属企业价值流、业务职责 |
| 投料入口 | `task_type` / `task_schema` / `task_trigger` | task 类型、输入 schema id、触发条件描述 |
| 投料属性 | `accepts_free_text` | 是否接收业务自然语言输入（默认 `false`）|
| 业务对象 | `subject_ref_field` / `subject_ref_from_result` / `subject_ref_subfield` / `subject_kind` | 本次履约处理或产生的业务对象标识及其种类 |
| 产出契约 | `result_type` / `result_schema` / `result_description` | 结果类型、产出 schema id、产出说明 |
| 验收与例外 | `acceptance` / `exceptions` | 判据列表与例外条款列表（见 §3.4）|
| 契约属性 | `maturity` / `artifact_view` / `empty_input_metric` | 成熟度（`live` / `skeleton`）、展示形态、投料条数指标名 |
| 作业路线 | `beeline_id` / `beeline_version` / `beeline_description` | 绑定的作业路线标识与版本 |
| 政策与度量 | `queen` / `metrics` | 自治配置与度量定义 |
| 插件 | `plugins` / `requires_plugins` | 盒级插件声明与必需插件类型 id 列表 |

`Component`（作业组件 = 一跳）与 `CompositeComponent`（复合组件，含 `children`）的字段见
[`beebox-beeline-schema.md`](./beebox-beeline-schema.md)。

**装配**：`assemble(declaration, components, *, schemas, handlers)` 返回 `AssembledBox`
（`definition` / `beeline` / `handlers` / `plugin_context` / `report`）。
执行器（`HandlerRunner`）由盒子的 `runner.py` 接到 runtime 上，不在 core 里。
声明自相矛盾时一次报齐所有问题并抛 `AssemblyError`。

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

C9 的条件语法用**被验者自己的解析器**（`core/conditions.py`，`runtime/acceptance.py` 从那里取并继续导出，一处定义多处引用），不另写一份。

> 边界级校验（`D1–D15`）由协作边界装配器执行，见 [fulfillment-scope.md](./fulfillment-scope.md) §5；
> 盒子装配器的实现见 `core/scaffold.py`，声明自洽判定的共享实现见 `core/decl_checks.py`。

---

## 3. 数据形状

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
          type: string        # 取值见 §3.1
          required: boolean   # 默认 true
          description: string # 可选
          # object / array / enum / media 字段的属性见 §3.1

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

### 3.1 字段类型（`FieldDef`）

`FieldDef.type` 的取值：

| 类型 | 写法 | 附加字段 |
|---|---|---|
| **基础类型** | `string` / `number` / `boolean` / `integer` | — |
| **对象类型** | `object` | 必填 `properties`（嵌套 `FieldDef` 列表）|
| **数组类型** | `array` | 必填 `items`（元素 `FieldDef`）|
| **枚举类型** | `enum` | `values` 声明合法取值表 |
| **schema 引用** | `ref:<schema_id>` | 引用本 definition `schemas` 块内的 schema id |
| **媒体字段** | 任意基础类型 + `media: image` | 可选 `media_accept`（接受的 MIME 类型列表，未声明用默认集）|

`object` 缺 `properties` 或 `array` 缺 `items` 时在模型校验阶段报错。

### 3.2 task / result / metrics 的取值约束

- `acceptance[].op` 只能是 `gte` / `lte` / `eq` / `in` / `match`；
  判据的 `metric` 必须是结果 schema 能读到的字段。
- `exceptions[].action` 只能是 `no_deliver` / `rollback` / `escalate`；
  `condition` 是能对产出求值的条件表达式（语法真源在 [`core/conditions.py`](../core/conditions.py)）。
- `maturity="skeleton"` 表示结构已立、判据已声明、实现腿未完成；看板不把它的读数计入验收率。
- `MetricDef`：`name` / `definition` / `target` / `unit`（`pct` / `s` / `count`，默认 `pct`）/
  `direction`（`higher_is_better` / `lower_is_better`，默认 `higher_is_better`）。

### 3.3 queen 配置

- `authorization` 三档与 `rules` 三项均为声明；runtime **不消费** `rules` 里的升级规则。
- **升级规则（`escalation_rules`）已退休，不再放在 `queen.rules.exception_handling`**：
  写入该键会在模型校验时报错。升级决策已收编成盒级插件 `queen_escalation`，
  规则的唯一真源是 `BoxDeclaration.plugins` 里该插件的 `params.escalation_rules`。
  详见 [`component-plugin-model.md`](./component-plugin-model.md)。

---

## 4. 引用机制

| 引用类型 | 必填字段 | 说明 |
|---|---|---|
| **beeline 引用** | `beeline_id` + `beeline_version` | 位于 task 块内；指向本盒的作业路线（1:1）|
| **schema 引用** | `task_schema` / `result_schema` / `ref:<schema_id>` | 必须指向本 definition `schemas` 块内真实存在的 schema id |
| **插件类型** | `plugins[].id` | 必须是已在 `core/plugins.py` 登记实现的插件类型；装配期校验宿主与扩展点 |

`queen` / `schemas` / `metrics` 是 definition 自身内容，不引用外部对象。

---

## 5. 字段约束

- **模型一律 `extra="forbid"`**：写了不认识的字段当场报错，不静默丢弃。
- **必填字段**：`id` / `version` / `task` / `result` / `queen` / `metrics` 不可省略（`schemas` 可为空）。
- **schemas id 唯一**：definition 内 `schemas` 列表的 `id` 唯一。
- **schema 引用存在**：所有 schema 引用必须指向本 definition 的真实 schema id。
- **task 必填 beeline**：每条 task 必填 `beeline_id` + `beeline_version`。
- **业务对象标识**：声明了 `subject_ref_field` 或 `subject_ref_from_result` 就必须声明 `subject_kind`。
- **authorization 合法**：每类授权只能是 `allow` / `observe_only` / `off` 之一。
- **version 演进**：`version` 为递增序列号；当前实现没有独立的 release / instance 实体。
