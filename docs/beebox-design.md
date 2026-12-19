# BeeOS / beeBox 设计

> **本文按 2026-12-19 的当前实现重写**：保留仍然成立的概念与契约，删除早期设计稿里尚未实现的独立
> release / instance / runtime 平台对象与面板设想。
> 数据形状以 [`beebox-definition-schema.md`](./beebox-definition-schema.md)、
> [`beebox-beeline-schema.md`](./beebox-beeline-schema.md) 为准；运行时细节见 [`runtime/README.md`](../runtime/README.md)。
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

多个 beeBox 通过协作边界声明串联 = 企业价值流。

### 1.2 核心层与机制层

| 层 | 概念 | 说明 |
|---|---|---|
| **核心层** | Business Fulfillment | 1 次业务履约：在合同 + 政策约束下执行 1 个业务意图，交付 1 个可验证的业务结果 |
| **核心层** | beeBox | 1 个 bounded 履约单元，承载一类业务责任 |
| **核心层** | 企业价值流 | 1...N 个 beeBox 在协作边界声明下形成的业务流 |
| **机制层** | definition | 盒子的声明：接收什么 task、交付什么 result、用什么策略与度量 |
| **机制层** | beeline | 1 类任务的标准作业路线，procedure 的步骤定义（有向图） |
| **机制层** | operation | 履约中的一步：声明 input / output / type |
| **机制层** | component / 插件 | 声明与装配层面：组件是节点，插件是挂在宿主上的横切扩展（`op.before` / `op.after` / `op.around` / `box.escalate` 等）|
| **机制层** | runtime | 执行器、状态机、验收、插件执行与持久化记录 |
| **机制层** | task run | 1 次履约的持久化执行实例（durable object）|
| **机制层** | queen | 盒子的自治决策配置（升级规则挂在盒级插件 `queen_escalation` 上）|
| **机制层** | schema | 盒子自带的数据形状定义 |

### 1.3 当前实现的形态

- **盒子住在 `boxes/<box>/`**：`definition.py`（`BoxDeclaration`）、`beeline.py`（`Component` 列表）、
  `schemas.py`、`runner.py`、`measure.py`、`README.md`；`__init__.py` 调用 `assemble(...)` 完成装配。
- **beeline 与盒子 1:1，住在盒子里**；definition 通过 `task[].beeline_id` + `beeline_version` 引用它。
- **盒子之间怎么连**由协作边界声明决定（`fulfillment_scopes/<边界>/`），不写在盒子声明里；
  详见 [`fulfillment-scope.md`](./fulfillment-scope.md)。
- **没有独立的 release / instance / runtime 平台实体**：`version` 是 definition / beeline 的递增整数；
  `TaskRunIdentity` 里的 `release_id` / `runtime_id` / `instance_id` 是记录用的字符串标签
  （当前分别为 `box_id@vN`、`runtime_kanban`、`instance_kanban`）。
- **执行在进程内完成**：`kanban/trigger.py` 校验投料 → `runtime/executor.py` 按 beeline 执行 →
  `runtime/acceptance.py` 验收 → `runtime/store.py` 追加 JSONL 记录。

```mermaid
flowchart LR
    Box["beeBox definition\n(BoxDeclaration + Component)"] -->|assemble| Def["BeeBoxDefinition + Beeline"]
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

## 2. 核心契约与执行语义

### 2.1 履约合同

每个 beeBox 的 `result` 块是一份履约合同：

- **业务结果定义**：`result.type`、`result.result_schema`、`result.description`
- **验收标准**：`result.acceptance`——`AcceptanceRule(metric, op, value)`，`op` 取
  `gte` / `lte` / `eq` / `in` / `match`；判据的 `metric` 必须能从产出读得到
- **例外条款**：`result.exceptions`——`ExceptionRule(condition, action, reason)`，`action` 取
  `no_deliver`（明确不交付）/ `rollback`（补偿，尚未实现）/ `escalate`（升级）
- **度量**：`metrics.quality` / `latency` / `cost`，每条 `MetricDef(name, definition, target, unit, direction)`

验收结论有三态：通过、不通过、不适用（`n/a` 哨兵，表示该判据对本次产出用不上，不算通过也不算失败）。

### 2.2 task run 履约

**核心关系**：beeBox 定义 1 类业务履约；task run 是 1 次履约事实的运行记录（durable object）。

`TaskRun` 顶层字段：

| 字段 | 含义 |
|---|---|
| `identity` | 创建瞬间固化的身份：`task_run_id` / `originator` / `intent` / `contract_ref` / `release_id` / `beeline_id` / `beeline_version` / `runtime_id` / `instance_id` / `subject_ref` / `subject_kind` / `chain_ref` / `chain_kind` / 时间戳 |
| `status` | 履约状态（9 状态机，见 §2.4）|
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
执行器按 beeline 执行 → 验收 → `runtime/store.py` 追加落盘。当前同步执行。

### 2.3 版本引用

- `definition.version` 与 `beeline.version` 是整数版本；task 块通过 `beeline_id` + `beeline_version` 引用。
- task run 创建时把 `contract_ref`（result schema id）、`release_id`（`box_id@vN`）、
  `beeline_id` + `beeline_version` 固化在 `identity` 里，后续记录以此为准。
- 当前没有独立的 release / instance 实体与切流机制；升级即代码与声明版本更新，
  已落盘的 task run 记录保持自身事实不变。

### 2.4 状态机与交付口径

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

## 3. 实现设计

### 3.1 definition 与装配

- 盒子在 `boxes/<box>/definition.py` 声明 `BoxDeclaration`，在 `boxes/<box>/beeline.py` 声明
  `Component` / `CompositeComponent` 列表。
- `assemble(declaration, components, *, schemas, handlers)` 在 `boxes/<box>/__init__.py` 导入时运行，
  校验声明自洽并编译出 `BeeBoxDefinition` 与 `Beeline`；发现问题一次报齐并抛 `AssemblyError`。
- 装配校验覆盖：每跳有实现、数据来源自洽、入口与末跳形状、无环无孤岛、schema 引用、判据可达、
  例外可触发、业务对象标识可得等（见 `core/scaffold.py`）。
- 所有模型 `extra="forbid"`：写错字段当场报错，不静默丢弃。

### 3.2 组件与插件

- **组件**：`Component`（作业组件，一跳，有 handler）与 `CompositeComponent`（复合组件，含 `children`，
  无 handler）；递归组合把盒子变成最外层作用域。详见 [`component-plugin-model.md`](./component-plugin-model.md) §14。
- **插件**：宿主是作业组件 / 复合组件 / 盒子三种；插件类型须在 `core/plugins.py` 登记，声明包含类型 id、
  扩展点与参数，装配后编译成可序列化的 `PluginBinding`。详见 [`component-plugin-model.md`](./component-plugin-model.md)。
- 当前内置插件类型包括 `queen_escalation`（盒级升级决策）与 `watchdog`（op 级超时看门狗）。

### 3.3 执行器与作业路线

- `runtime/executor.py::BeelineExecutor`：按 `next` 推进、按 `when` 条件选分支、递归执行复合组件；
  重试与尝试次数计入 `OperationRecord.attempts`。
- `runtime/runner.py::HandlerRunner`：按 `op.type` 找 handler；handler 来自各盒子 `runner.py`，
  runtime 不含业务知识。
- `idempotency.mode` 决定传输类失败后能否重放；`leaves_artifact` 决定失败时落
  `partially_completed` 还是 `failed`；`timeout_seconds` 是整跳时间预算，到期不再开新尝试。
- 其他机制模块：`runtime/contract.py`（投料结构契约闸）、`runtime/handoff.py`（盒间接力）、
  `runtime/finalize.py`（产出定案：形状闸 + 盒级核验）、`runtime/plugins.py`（插件执行机制）、
  `runtime/resume.py`（等待恢复）、`runtime/store.py`（JSONL 持久化）。

### 3.4 验收与人工等待

- `runtime/acceptance.py` 评估 `result.acceptance`，不适用项记入 `not_applicable_rules`，不当作失败。
- 失败且命中 `escalate` 时由 queen 决策；`human_review` 使履约停在 `waiting_external`，
  `pending_external` 记录等待内容。
- 人工判定通过 `POST /api/runs/{id}/decision` 进入 `runtime/resume.py::resume_waiting_run`，
  记录决定并继续/结束履约。外部系统回调分支尚未实现。
- `rollback` 与补偿动作尚未实现。

### 3.5 Queen 的自治边界

- **什么时候升级由盒子决定**：例外里写 `action="escalate"`。
- **升级之后怎么办由盒级插件 `queen_escalation` 决定**：规则住在该插件参数
  `params.escalation_rules` 里（`queen.rules.exception_handling.escalation_rules` 已退休，
  写入会在模型校验时报错）。
- **决策词由 runtime 定义**：`human_review` / `auto_resolve` / `observe_only`；
  没命中规则时默认 `human_review`（交给人，不擅自拒掉）。
- 决策记入 `task_run.policy_decision`，可追溯；runtime 不出现业务词。

### 3.6 看板与体检台

| 页面 | 位置 | 面向 | 能力 |
|---|---|---|---|
| **看板** | CLI（`python -m kanban.cli`）+ Web 控制台（`/`）| 运行观察 | 任务、履约拓扑、评测与 Agent Access；只读展示与投料，不改声明 |
| **体检台** | Workshop（`/workshop`）| 盒子声明检查 | 只读展示声明体检结论（三态：通过 / 有问题 / 没验到）|

两者由同一个 Python 服务（`kanban/web.py`）托管，前端源码在 `frontend/`（React + TypeScript + Vite）。
体检结论的判定住在 `runtime/box_health.py`，守卫与页面共用同一份判定。

---

## 4. 尚未实现（边界）

以下能力在设计稿里出现过，但当前代码**没有实现**，不作为现状：

- 独立的 release / instance / runtime 平台对象与切流、回滚
- 补偿（反向 op）与 `compensating` / `compensating_acceptance` 分支
- 外部系统回调式的等待与恢复
- 跨履约幂等台账；`idempotency.mode=required` 目前无盒子声明
- 对外接入面实现（`access/` 目前是骨架，见 [`agent-integration.md`](./agent-integration.md)）
