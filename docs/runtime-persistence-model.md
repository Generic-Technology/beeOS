# Runtime 持久化模型设计

> 任务、子项、履约单、过程记录、结果记录保存在 PostgreSQL 五张业务表中。辅助表 `beeos_intake_request` 保存显式幂等键与任务的关联。
> `RuntimeService` 提供统一入口，持久化层负责迁移、事务、互斥与查询。
> `ExecutionContext` 只在执行期间存在。接管同一张履约单时，Runtime 根据 `order_id` 和已持久化的记录恢复执行。
> `GET /api/orders/{order_id}` 返回原始状态与记录，`GET /api/orders/{order_id}/report` 返回聚合后的履约报告。
> [运行时说明](../runtime/README.md) 介绍各模块如何使用这些数据。

本稿与[Agent 接入设计](./agent-integration.md)、
[组件与插件](./component-plugin-model.md)配套阅读。

## 0. 设计目标

**运行进程随时可能退出。接手者只凭持久化事实，应能判断还有什么要交付、谁能继续执行、上一步做到了哪里，以及哪些操作必须先核对。**

用一次商品页面修改检验这个目标。假设平台已收到写入请求，BeeOS 在保存回执前退出。
重启后即使能找到一张“执行中”的履约单，仍然需要找到当时的目标、变更前基线、拟写内容和核对依据。
若证据不足，安全的处理是暂停该动作并请求核对。

| 需要回答的问题 | 主要事实来源 |
| --- | --- |
| 任务来自哪类来源、要做什么、哪些部分还没交付？ | 任务、子项及其完成条件 |
| 哪一次履约仍然有效，谁能推进？ | 履约单的当前状态、版本，以及存储层对同一履约单的互斥执行锁 |
| 能从哪里继续，下一步需要什么输入？ | 过程记录中的已完成操作和路由决定 |
| 已经产生了哪些资产，外部系统实际发生了什么？ | 结果记录及其关联的过程证据 |
| 看板应该统计多少次履约？ | 按履约单统计，单独展示过程记录数和操作尝试次数 |

五表提供恢复所需的事实。原子提交、并发控制、恢复调度和外部核对决定这些事实能否支撑稳定运行。
首轮验证范围为**单张履约单的受理、执行、等待、验收和故障恢复**。

### 0.1 实现基线（已定，2026-12-19）

| 项目 | 口径 |
| --- | --- |
| 数据库 | PostgreSQL 11.15（线上），语法只用 PostgreSQL 11 支持的子集（`ON CONFLICT`、`jsonb`、`timestamptz`、`uuid`；不用 `MERGE`、生成列等 PG12+ 特性）；本地测试可用 PostgreSQL 16。沿用「一产品一库一账号」，只授予 `beeos` 库权限 |
| 连接配置 | 连接串由环境变量 `BEEOS_DATABASE_URL` 提供，不写入代码仓库或日志 |
| 驱动与迁移 | `psycopg` 驱动；按版本编号的 SQL 迁移文件 + `schema_version` 表，迁移在单事务中执行；不引入 ORM |
| ID 与时间 | 主键由应用生成 UUID v4（存 PostgreSQL `uuid`）；所有时间字段用 `timestamptz`，存 UTC |
| 事务与并发 | 隔离级别 `READ COMMITTED`；一次状态变更与对应过程/结果记录在同一事务提交；任务、子项与履约单用 `version` 乐观锁做条件更新；同一履约单的互斥执行由 PostgreSQL 会话级 advisory lock 保证，不写入表字段（§3.3） |
| 与旧 runtime 的关系 | PostgreSQL 保存运行记录与受理幂等关联。旧 JSONL 代码路径已于 2026-12-21 删除，状态以本文枚举为准 |

## 1. 设计动因（迁移前旧路径的缺口）

> 旧 JSONL 路径已于 2026-12-21 整体删除。本节保留迁移前的缺口分析，作为五张表设计的依据。

| 迁移前的缺口 | 对恢复的影响 |
| --- | --- |
| 旧触发入口在内存中创建运行对象，执行和验收后才调用存储 | 进程提前退出，可能找不到已开始的履约 |
| [执行器](../runtime/execution/executor.py) 在内存中维护当前操作、尝试次数、事件和中间输出 | 下一步依赖上一步的实际输出，重新调用模型可能得到不同结果 |
| 旧存储追加 JSONL 摘要，未完整保留投料与事件流，超限产物只留截断说明 | 历史摘要可以展示，不能保证恢复和交接所需数据齐全 |
| 旧人工判定先查询等待状态，再追加同一运行号的新记录 | 并发判定缺少原子条件，按日志行统计会重复计算同一履约 |
| 旧看板依据链或业务对象归组并推断标题 | 没有业务对象编号的投料可能缺席，无法知道哪些子项尚未开始 |
| 旧本地缓存依据文件大小刷新，旧部署脚本合并多份历史 | 两个写入者可能暂时看不到彼此的记录，合并历史无法协调同一履约的在线执行互斥 |

## 2. E-R 关系与实体边界

下图按**已受理的新任务**推演。每个子项只属于一个任务，每张履约单只属于一个子项，每条过程或结果记录只属于一张履约单。

```text
Task  任务
  └─ 0..N  Task Item  任务子项
             └─ 0..N  Fulfillment Order  任务履约单
                        ├─ 0..N  Process Record  BeeBox 履约过程（按 op 记录）
                        └─ 0..N  Result Record   Asset 履约结果
```

任务刚创建时可以没有子项。进入「已拆解任务子项」时至少有一个子项。暂未调度的子项可以没有履约单。
建单时只创建履约单，不写过程记录；首个 op 尝试开始时写入第一条过程记录。
一次履约可以没有产物，也可能留下多个资产。每条新结果都关联同单的一条来源记录，一条记录可以产生多条结果。

### 2.1 子项如何划分

Task Item 必须由 Task 拆解派生。每个 Item 有自己的交付目标、状态机、调度条件和验收结论。
本轮提议一个 Item 绑定一只 BeeBox；版本与作业路线由履约单锁定。需要不同盒子独立履约、验收的工作拆成多个 Item，
通过 `pre_item` 表达依赖。BeeBox 内部的 Operation 仍记在过程层。

以“优化商品 A、B、C 的自然搜索落地页”为例。假设每个商品的诊断报告和页面改写分别由两只盒子交付并独立验收。

| 子项 | `pre_item` | 履约历史 | `item_status` |
| --- | --- | --- | --- |
| I1 诊断 A | `[]` | O1 交付诊断报告，子项验收通过 | `completed` 已完成 |
| I2 改写 A | `["I1"]` | O2 明确未写入，获授权后 O3 重新履约，子项验收通过 | `completed` 已完成 |
| I3 诊断 B | `[]` | O4 交付诊断报告，子项验收通过 | `completed` 已完成 |
| I4 改写 B | `["I3"]` | O5 等待履约单的人工判定 | `waiting_external` 等待外部处理 |
| I5 诊断 C | `[]` | 已具备调度条件，尚未开单 | `pending` 待履约 |
| I6 改写 C | `["I5"]` | 等待 I5 验收通过 | `pending` 待履约 |

此时有 **1 个任务、6 个子项、5 张履约单**。子项完成进度为 **3/6**，商品完整交付进度为 **1/3**。
O3 沿用 I2，保留 O2 的失败证据。I4 等待判定期间 I5 可以单独调度。若一只盒子在一条路线内完成诊断与改写且统一验收，每个商品也可只派生一个 Item。

### 2.2 三种动作如何区分

| 动作 | 身份变化 | 约束 |
| --- | --- | --- |
| 操作重试 | 沿用履约单和操作实例，增加尝试号 | 操作允许重试，预算未耗尽。涉及外部写入时还须先核对结果，再决定是否重试 |
| 故障恢复 | 沿用履约单，接管时按存储层互斥锁取得执行互斥 | 校验版本和已完成操作，接管本身不消耗操作尝试次数 |
| 业务重新履约 | 同一子项下新建履约单 | 由新的业务决定发起，保留原单结论并检查遗留影响 |

## 3. 五张表的逻辑设计

各表按逻辑字段列出；物理类型在实现阶段按 PostgreSQL 落表（ID 用 `uuid`、时间用 `timestamptz`、扩展信息用 `jsonb`，见 §0.1）。下文用“履约单”“过程记录”“结果记录”简称后三张表。
**字段纪律**：五张表只为恢复与核验必需的核心事实加列；可选的、特定业务的或扩展信息优先放进各表的 `*_ext_json`，不随意新增字段。时间字段统一用 `created_at` / `updated_at` / `started_at` / `finished_at`。

### 3.1 `beeos_task`（任务表）

一行代表一次独立的业务诉求。**任务独立于 BeeBox 存在，有自己的管理状态机。**
Human、Agent 和 System 均可发起任务。创建时无需指定 BeeBox、作业路线或执行版本，后续开单时再确定承接方。

| 字段 | 中文名称 | 含义与约束 |
| --- | --- | --- |
| `task_id` | 任务 ID | 主键，跨重启、改派和重新履约保持不变 |
| `task_type` | 任务类型 | 描述要做什么，例如优化落地页 |
| `biz_source` | 业务来源 | `human`（用户）、`agent`（智能体）、`system`（系统定时或事件触发） |
| `biz_type` | 业务类型 | 任务关联的业务类型，例如商品优化批次、小票识别申请 |
| `biz_id` | 业务申请编号 | 标识一次独立的业务申请。同一申请重投沿用原编号，新申请使用新编号 |
| `idempotency_key` | 请求幂等键摘要 | 可空的 `text`，保存首次绑定的显式键摘要。非空值唯一，接入接口不返回该字段 |
| `task_name` | 任务名称 | 用于看板展示与检索 |
| `task_content` | 任务内容 | 记录原始诉求、任务范围、具体要求和预期交付物 |
| `task_status` | 任务状态 | 由任务自身的状态机维护，初始值为 `created`（单盒直投受理直接进入 `decomposed`，见 §4.1） |
| `version` | 任务版本号 | 乐观锁，初始值为 `0`，任务业务状态变更后递增 1 |
| `task_ext_json` | 任务扩展信息 | 可选 JSON 对象。通过 Access 受理时保存主体作用域 `request_scope` 与请求摘要 `request_hash`，用于判重和读取授权 |
| `organization_id` | 所属组织 | 引用 `beeos_organization.organization_id`。未核实归属的旧任务为空 |
| `creator_type` | 创建人类型 | `user`、`agent` 或 `system`，历史未知时为空 |
| `creator_id` | 创建人编号 | 由接入层根据登录身份填写。历史未知时为空 |
| `created_at` | 创建时间 | 任务受理时间 |
| `updated_at` | 更新时间 | 任务记录最近一次变更的时间，创建时与 `created_at` 相同 |
| `finished_at` | 结束时间 | 进入终态（`completed` / `cancelled`）时与任务状态一起写入，其他状态下为空 |
| `is_deleted` | 逻辑删除标记 | 布尔值，默认 `false`。标记为 `true` 后，常规查询隐藏该任务 |

**业务唯一性**

主键为 `task_id`。已归属的任务使用 `(organization_id, biz_source, biz_type, biz_id)` 联合唯一索引。未归属的任务由 `organization_id IS NULL` 的部分唯一索引保留原业务三元组的唯一性。任务表没有指向 BeeBox 或履约单的外键。
同一组合最多对应一个任务，即使 `task_type` 不同或原任务已完成、已取消、已逻辑删除。查询已有任务须校验访问权限。

三个业务字段均非空。对同一商品发起两次独立优化时分配两个申请号，商品编号可以相同。
一次申请覆盖多个商品时，任务保留一个申请号，子项通过输入引用定位相应的商品明细。

**任务状态枚举（首批 11 项，可扩展）**

| `task_status` | 中文含义 | 任务层的判断依据（已定，首批 11 项） |
| --- | --- | --- |
| `created` | 任务已创建 | 已保存任务，可等待拆解和选盒 |
| `decomposed` | 已拆解任务子项 | 本轮拆解已提交，至少有一个子项 |
| `fulfillment_in_progress` | 履约中 | 已启动履约，仍有交付目标待完成 |
| `fulfillment_paused` | 履约暂停 | 任务级暂停生效，保留进度，等待恢复 |
| `fulfillment_completed` | 履约完成 | 全部必需子项满足交付条件，且无影响交付的未决外部动作 |
| `fulfillment_failed` | 履约失败 | 整体交付条件未满足，当前履约方案已无法继续 |
| `evaluation_in_progress` | 履约评测中 | 已启动任务级履约评测，等待评测结论 |
| `evaluation_completed` | 履约评测完成 | 已产出评测结论，结论可以包含未达标项 |
| `evaluation_failed` | 履约评测失败 | 评测过程失败，未能产出有效结论 |
| `completed` | 任务已完成 | 满足任务最终完成条件，写入 `finished_at`，进入终态 |
| `cancelled` | 任务已取消 | 取消决定生效，停止后续调度，进入终态，写入 `finished_at` |

**状态流转（已定；评测路径的实现见 §4.3）**。常规路径为「任务已创建 → 已拆解任务子项 → 履约中 → 履约完成 → 履约评测中 → 履约评测完成 → 任务已完成」。
履约和评测各自完成时，`finished_at` 仍为空。失败后的重试、最终完成条件及评测是否必经，留待第二阶段评审。

**当前实现的任务流转**：不启用任务级评测，`evaluation_*` 三态保留但当前不进入。`decomposed` →（首张履约单开始执行）`fulfillment_in_progress` →（全部必需子项验收通过，同一事务复核）`fulfillment_completed` →（无未决外部动作）`completed` 并写入 `finished_at`；还有子项未完成时留在 `fulfillment_in_progress`（单盒直投只有一个子项，完成即等价于全部完成）；当前方案无法继续时进入 `fulfillment_failed`；取消进入 `cancelled`。第二阶段启用任务级评测后，`fulfillment_completed` 之后按常规路径转入评测两态，`evaluation_completed` 之后才进入 `completed`。

**并发更新与管理动作（已定）**

- **版本校验**。更新任务时同时核对 `task_id`、预期 `version`、允许的原状态和删除标记。成功时在同一事务内提交变更、递增版本并更新 `updated_at`。冲突时重读并重新判断，禁止覆盖已提交的决定。任务、子项与履约单版本各自独立。
- **暂停与恢复**。暂停期间停止新开单和新执行步骤，恢复后遵守原单的等待条件和已完成操作。单张履约单等待人工判定或一次操作失败，都不直接改变整个任务的状态。看板可同时显示「履约暂停」和「已完成 6/10」。
- **取消**。获授权者可以取消非终态任务。取消与完成并发时只有一方能提交，两个终态之间不可互转。取消后停止拆解、开单、履约推进和评测，保留已产生的资产与历史。已发出的外部动作仍须核对和留证，迟到回执不能重新激活任务。
- **逻辑删除**。仅允许对 `completed` 或 `cancelled` 任务执行。设置 `is_deleted=true` 时保留原状态、完成时间和关联记录。常规列表排除已删除任务，受理查重、授权审计与未决外部动作核对仍须识别这些记录。

### 3.2 `beeos_task_item`（任务子项表）

**已定**（多子项拆解与就绪调度已实现，见 §4.1 / §4.3）。一行代表同一业务申请中一个可独立验收的交付目标。拆分时先问「哪一项交付可以单独算完成」。
例如一次申请优化三个商品的落地页，按商品分别验收就拆成三个子项。
一个子项绑定一只 BeeBox；版本与作业路线由履约单锁定，需要不同盒子独立履约、验收的工作拆成多个子项。
若商品 A 的中、英文页面分别验收，A 对应两个子项，两个子项可以关联同一个商品编号。

**字段**

| 字段 | 中文名称 | 含义与约束 |
| --- | --- | --- |
| `task_item_id` | 任务子项 ID | 主键。开单、改派、恢复和重新履约均沿用该 ID |
| `task_id` | 任务 ID | 必填外键，引用 `beeos_task.task_id`，每个子项只属于一个任务 |
| `item_key` | 子项标识 | 必填，任务内稳定且唯一。可由申请明细号和交付目标组成 |
| `item_type` | 子项类型 | 对交付目标分类，例如落地页优化、小票识别 |
| `item_name` | 子项名称 | 用于看板展示，例如「优化商品 A 的中文落地页」 |
| `item_desc` | 子项描述 | 可选，补充该项的范围和特殊要求 |
| `pre_item` | 前置子项 | 前置子项的 `task_item_id` 列表，同任务内取值；空数组表示无依赖，有前置时必须全部验收通过才可开单，且不得成环 |
| `beebox_id` | 承接盒子 | 绑定承接该子项履约的 BeeBox；盒子版本由履约单锁定（§4.2） |
| `input` | 子项输入 | 该子项的输入内容或引用，拆解时确定；可指向申请中的某条明细或上游子项的产物版本 |
| `expected_result` | 预期交付物 | 列明需要交付的产物类型、用途和数量，例如一份诊断报告和一份页面变更回执 |
| `item_status` | 子项状态 | 由子项自身的状态机维护，初始值为 `pending` |
| `version` | 子项版本号 | 乐观锁，初始值为 `0`，子项记录每次成功变更后递增 1 |
| `item_ext_json` | 子项扩展信息 | 可选的 JSON 对象：保存 `box_task`（承接入口，供开单时解析）与可选的 `handoff` 声明（`{目标投料字段: 上游 item_key}`，按目标 schema 的 `ref:` 类型校验） |
| `created_at` | 创建时间 | 子项随拆解结果提交的时间 |
| `updated_at` | 更新时间 | 子项记录最近一次变更的时间，创建时与 `created_at` 相同 |
| `finished_at` | 结束时间 | 进入 `completed` 时与 `item_status` 一起写入，其他状态下为空 |
| `is_deleted` | 逻辑删除标记 | 布尔值，默认 `false`。标记为 `true` 后常规查询隐藏该子项；保留原状态、完成时间和关联记录 |

**主外键与重复拆解**

- 建立联合唯一索引 `(task_id, item_key)`。主表的 `biz_id` 标识整笔申请，`item_key` 标识其中一项目标。例如申请 B1 的明细 L1 对应商品 A，两个语言版本可分别用 `L1-zh` 和 `L1-en`。明细排序改变时沿用原键。
- 以照片验收类业务为例：收到照片时还没有单据编号。一次申请提交十张照片，逐张验收时用十个稳定的上传明细号作为子项标识。识别后生成的产物编号保留在结果记录中，子项标识保持不变。
- 一次确定全部子项，均为必需交付项。拆解时按 §4.2 解析并锁定每个子项的 `beebox_id`（盒子版本由首张履约单在受理时锁定）。核对父任务版本和状态，在同一事务中提交完整拆解结果与任务的 `decomposed` 状态。单盒直投在受理时一次提交任务、子项和履约单。
- 如果在拆解前中断，恢复时须能通过原申请找回受理时的输入版本。若拆解已提交但响应丢失，直接读取已提交的子项集合。并发拆解只接受一份完整结果，出现不同集合或同键不同目标时报告冲突，禁止混合两份结果。
- **受控更新**。更新子项时同时核对 `task_item_id`、预期 `version`、允许的原状态和删除标记；成功时在同一事务内提交变更、递增版本并更新 `updated_at`。冲突时重读当前状态后重新判断，禁止覆盖已提交的决定。

**状态与生命周期（已定）**

子项有自己的状态机，`item_status` 随子项记录持久化，是任务汇总与看板共用的状态字段。状态变更由 Runtime 依据关联履约单和结果记录推进，并与相应履约单/结果记录在同一本地事务中提交；看板直接读取 `item_status`，不另行计算展示状态。拆解提交后固定子项定义（含绑定的 BeeBox）。状态按以下顺序判断：

| 状态 | 判断条件 |
| --- | --- |
| `completed` 已完成 | 规定的交付物均有有效版本，通过验收且满足交接条件，无影响交付的未决外部动作 |
| `pending` 待履约 | 尚未开始执行：尚未开单，或已随单盒直投开出待执行的履约单；`pre_item` 不为空且前置子项尚未满足时也保持此状态 |
| `in_progress` 履约中 | 已开单，仍有步骤在执行、可调度或可按策略重试 |
| `waiting_external` 等待外部处理 | 剩余步骤都因等待人工判定或外部核对而无法推进 |
| `failed` 履约失败 | 未达到交付条件，已有明确失败或拒绝结论，当前方案没有可继续的路径 |

**状态流转规则**

| 当前状态 | 触发 | 目标状态 |
| --- | --- | --- |
| （拆解提交） | 子项创建，初始状态 | `pending` |
| `pending` | `pre_item` 全部验收通过，且首张履约单（直投时已开出）开始执行 | `in_progress` |
| `in_progress` | 剩余步骤都因等待人工判定或外部核对而无法推进 | `waiting_external` |
| `waiting_external` | 等待解除，仍有步骤需要执行 | `in_progress` |
| `in_progress` / `waiting_external` | 规定交付物均有有效版本、通过验收、满足交接条件且无未决外部动作 | `completed` |
| `in_progress` / `waiting_external` | 明确失败或拒绝结论，当前方案没有可继续的路径 | `failed` |
| `failed` | 业务决定重新履约，在同一子项下新建履约单 | `in_progress` |

`completed` 为终态，不再开新单；`failed` 只保留到下一次业务重新履约开单为止，沿用同一 `task_item_id`，历史履约单和失败证据保留。判断时只采用已提交的事实，缺少判定所需的版本或证据时，标明待核对并停止自动推进。父任务的暂停、取消和逻辑删除按 §3.1 统一处理，保留子项已有的交付事实。
若将来允许单独暂停、撤销子项或调整验收条件，需另行评审子项状态、版本和变更历史。

**完成与计数**

子项的目标和某一步操作的目标可能不同。具体投给某只盒子的输入在建单时确定，履约单须引用实际采用的上游产物版本。
按 §2.1 的例子，I1 已完成，I2 由 O2 的失败历史和 O3 的有效改写结果共同完成，I3 已完成；I4 等待判定，I5、I6 尚未开单，商品完整交付进度为 1/3。
同一子项重新履约只增加履约单，分母保持不变；`failed` 子项因重新履约开单回到 `in_progress`，`completed` 子项不再开新单。父任务进入 `fulfillment_completed` 时，在同一事务中复核全部必需子项和父任务版本，防止与重新开单并发冲突。
任务尚未拆解时显示「待拆解」，不能把零个子项判为全部完成。履约完成后按 §3.1 继续判断任务级评测和最终完成条件。

### 3.3 `beeos_task_fulfillment_order`（任务履约单表）

已定：一张履约单对应一只 BeeBox 对某个 `task_item` 的一次履约（同一子项可因业务重新履约产生多张履约单）。`order_id` 由应用生成 UUID v4，不复用任何旧运行号。
**一单一行，当前状态受控更新；历史事实由过程/结果记录只追加。** 每次状态变更与相应事件在同一本地事务中提交。

| 字段 | 中文名称 | 含义与约束 |
| --- | --- | --- |
| `order_id` | 履约单 ID | 主键，标识该 `task_item` 的一次履约；应用生成 UUID v4 |
| `task_item_id` | 任务子项 ID | 必填外键，引用 `beeos_task_item.task_item_id` |
| `task_id` | 任务 ID | 冗余存储所属任务，与所属子项的 `task_id` 保持一致，便于按任务查询 |
| `beebox_id` | 承接盒子 | 承接该履约单的 BeeBox |
| `beebox_version` | 盒子版本 | 锁定履约时该 BeeBox 的声明与实现版本，解析规则见 §4.2 |
| `beeline_id` | 作业路线 ID | 锁定该履约单使用的 Beeline |
| `beeline_version` | 作业路线版本 | 锁定该 Beeline 的版本，解析规则见 §4.2 |
| `order_status` | 履约状态 | 由履约单自身状态机维护，取值见下方枚举（已定，7 项） |
| `version` | 并发版本 | 乐观锁，受控更新时递增 |
| `order_ext_json` | 履约单扩展信息 | 可选的 JSON 对象，保存特定业务的补充属性，避免重复存储已有字段 |
| `created_at` | 创建时间 | 履约单受理时间 |
| `updated_at` | 更新时间 | 最近一次变更的时间，创建时与 `created_at` 相同 |
| `started_at` | 首次开始时间 | 首次进入执行的时间 |
| `finished_at` | 结束时间 | 进入终态（`completed` / `rejected` / `failed` / `cancelled`）时写入，其他状态下为空 |
| `is_deleted` | 逻辑删除标记 | 布尔值，默认 `false`。标记为 `true` 后常规查询隐藏该履约单；保留原状态、完成时间和关联记录 |

`beebox_version` / `beeline_version` 的解析与不一致处理见 §4.2。

**`order_status` 枚举（已定，7 项）**

| `order_status` | 中文含义 | 说明 |
| --- | --- | --- |
| `pending` | 待执行 | 已受理，尚未开始首跳 |
| `running` | 执行中 | 正在执行、操作重试中或故障待接管 |
| `waiting_external` | 等待外部处理 | 等待人工判定或外部核对；不持有执行互斥锁 |
| `completed` | 履约完成 | 终态：验收通过，产出可交付 |
| `rejected` | 验收拒绝 | 终态：业务验收拒绝，不交付 |
| `failed` | 履约失败 | 终态：执行、核验或恢复失败，无法形成有效交付 |
| `cancelled` | 已取消 | 终态：随任务取消终止，保留已有记录 |

**`order_status` 流转（已定）**

| 当前状态 | 触发 | 目标状态 |
| --- | --- | --- |
| （新单） | 受理，任务 + 子项 + 履约单同事务提交 | `pending` |
| `pending` | 开始首跳 | `running` |
| `running` | `@acceptance` 判为等待人工判定，或等待外部核对 | `waiting_external` |
| `waiting_external` | 等待解除，仍需继续执行 | `running` |
| `running` / `waiting_external` | 验收通过（`@acceptance` 通过或人工放行） | `completed` |
| `running` / `waiting_external` | 验收拒绝（含人工拒绝） | `rejected` |
| `running` / `waiting_external` | 执行失败、核验失败或恢复后无法继续 | `failed` |
| `pending` / `running` / `waiting_external` | 任务取消生效 | `cancelled` |
| 终态 | 无出边；重新履约在同一子项下新建履约单 | — |

**与验收的关系**：新模型不再单独保存一份「验收状态」列，避免两处状态漂移。
验收结论由 `@acceptance` 过程记录保存；履约单终态与之一致：验收通过 → `completed`，
验收拒绝 → `rejected`，待人工判定或外部核对 → `waiting_external`，执行/核验/恢复失败 → `failed`。
看板读履约单的 `order_status` 与子项的 `item_status`，不再自行推断。

**并发与恢复（已定）**

- **活跃单唯一**：同一 `task_item_id` 最多一张未结束的履约单（`order_status` 为 `pending` / `running` / `waiting_external`），由部分唯一索引保证（`WHERE order_status IN ('pending','running','waiting_external')`）。重新履约开单前先确认该子项没有活跃单，已有则返回已有单，不新建。
- **单写互斥**：同一履约单同一时刻只能有一个执行者推进。执行者在存储层按 `order_id` 获取 PostgreSQL 会话级 advisory lock；连接断开锁自动释放。锁必须绑定专用连接：会话级锁不会随连接归还连接池而释放，执行结束、进入 `waiting_external` 或终态时须显式解锁（或关闭该专用连接）。互斥状态不写入履约单字段。
- **受控更新**：状态或字段变更必须带 `order_id + version` 条件并递增 `version`；更新 0 行时重读当前状态再决定是否继续，禁止覆盖已提交事实。
- **故障接管**：恢复扫描器对 `running` 履约单尝试获取同一把 advisory lock；获取成功说明原执行连接已断开，先按 §3.4 处理遗留的 `running` 过程记录，再从最近 `succeeded` 的操作尝试继续；接管本身不消耗操作尝试次数。
- **操作重试**：沿用同一履约单，只在过程记录中新增 `retry_count` +1 的尝试行；`order_status` 仍为 `running`。

旧稿倾向同号多行。拆开当前状态与历史事件后，看板计数有唯一的履约单作为依据。

### 3.4 `beeos_task_fulfillment_order_process_record`（任务履约单过程记录表）

**已定**。一行代表履约单内一次操作（op）的一次尝试，过程记录只围绕 op：
履约单受理、开始、接管、等待和终态由履约单表的 `order_status`、`version` 与时间字段表达，不单独记过程行。
产出核验、验收与人工判定也视为操作，使用内置保留路径 `@finalize_output`、`@acceptance`、`@decision`，与普通 op 共用同一套字段。
同一 op 的多次尝试各占一行，按需从记录中汇总操作耗时与重试次数。

| 字段 | 中&#8288;文&#8288;名&#8288;称 | 含义与约束 |
| --- | --- | --- |
| `process_record_id` | 过&#8288;程&#8288;记&#8288;录&nbsp;ID | 主键 |
| `order_id` | 履&#8288;约&#8288;单&nbsp;ID | 必填外键，引用 `beeos_task_fulfillment_order.order_id` |
| `op_id` | 操&#8288;作&nbsp;ID | 必填；beeline 内操作使用 `Operation.op_id`（整棵 beeline 内唯一）；内置操作使用保留值 `@finalize_output`、`@acceptance`、`@decision` |
| `retry_count` | 重试次数 | 必填整数，同一 `order_id` + `op_id` 内首次尝试为 `0`，每次重试 +1；与这两列联合唯一 |
| `op_status` | 操&#8288;作&#8288;状&#8288;态 | 取值见下方枚举（已定，7 项） |
| `input` | 输&#8288;入 | 本次操作尝试的输入内容或引用 |
| `expected_result` | 预&#8288;期&#8288;交&#8288;付&#8288;物 | 本次操作期望产出的内容或结构 |
| `error_code` | 失败归因代码 | `failed` / `rejected` / `cancelled` 时的机器可读归因，由 runtime 与盒子约定 |
| `error_msg` | 失败说明 | 人可读的失败或拒绝原因；成功时为空 |
| `started_at` | 开&#8288;始&#8288;时&#8288;间 | 本次尝试开始时间 |
| `finished_at` | 结&#8288;束&#8288;时&#8288;间 | 本次尝试结束时间；`running` 时为空 |
| `process_ext_json` | 过&#8288;程&#8288;扩&#8288;展&#8288;信&#8288;息 | 可选的 JSON 对象：保存特定业务的补充属性和本次尝试的扩展信息（如中间产出 `output`，内容或引用见 §7.1）；能放进 `*_ext_json` 的扩展不新增列 |
| `created_at` | 创&#8288;建&#8288;时&#8288;间 | 记录写入时间 |
| `updated_at` | 更&#8288;新&#8288;时&#8288;间 | 记录最近一次变更时间，创建时与 `created_at` 相同 |
| `is_deleted` | 逻&#8288;辑&#8288;删&#8288;除&#8288;标&#8288;记 | 布尔值，默认 `false`；标记为 `true` 后常规查询隐藏该记录，保留原状态与关联数据 |

同一履约单内 `(order_id, process_record_id)` 建立唯一约束，供结果记录的复合外键引用。

**`op_status` 枚举（已定，7 项）**

| `op_status` | 含义 |
| --- | --- |
| `running` | 本次尝试进行中 |
| `succeeded` | 本次尝试成功完成；恢复时从该尝试之后继续 |
| `failed` | 执行失败或恢复中止 |
| `skipped` | 未执行（分支未选中、前置条件未满足等） |
| `waiting` | 等待人工判定或外部核对 |
| `rejected` | 被契约闸或插件闸拒绝，未通过准入 |
| `cancelled` | 因取消未完成 |

**写入与流转**

- 每次尝试开始时插入一行（`op_status=running`，`retry_count` 首次为 0、每次重试 +1），结束时受控更新同一行的完成字段（`op_status`、`finished_at`、`process_ext_json`、`error_code`、`error_msg`）；终态记录不再修改，重试另起一行，沿用同一履约单。
- **接管遗留尝试**：接管者取得履约单的执行互斥锁后，先把遗留的 `op_status=running` 记录置为 `failed`（`error_code=interrupted`，`finished_at` 记接管时间）；涉及外部写入的尝试须先核对结果，不能直接重试。随后从最近 `succeeded` 的操作尝试继续，新尝试以 `retry_count` +1 建新行。
- `@acceptance` 等待人工判定时以 `op_status=waiting` 记录；人工决定作为一条新的 `@decision` 操作记录写入：`input` 保存判定结论（`approve` / `reject`）、判定人、理由与所依据的 `result_record_id`，`process_ext_json` 保存判定后采用的结果引用。`@decision` 不修改结果内容，也不产生新的结果记录。同一事务内把对应的 `@acceptance` 行从 `waiting` 收口为 `succeeded`（放行）或 `rejected`（拒绝），并同步履约单 `order_status`（`completed` / `rejected`）。
- **取消收口**：任务取消生效时，在同一事务内把该任务下所有未收口的过程记录（`op_status=running` 或 `waiting`）改为 `cancelled`（`finished_at` 记取消时间），并把未结束的履约单转 `cancelled`。
- `@finalize_output` 核对产出后才把结果写入结果记录表（§3.5）。

**恢复继续的规则**：一次 op 尝试的 `op_status=succeeded` 表示该步已完成，恢复时从它之后继续；
`failed` / `rejected` / `cancelled` 的尝试不可跳过。外部变更是否确认由结果记录表证明，
不能仅凭 `op_status=succeeded` 推断外部写入成功。

### 3.5 `beeos_task_fulfillment_order_result_record`（任务履约单结果记录表）

一行代表履约单产生的一项有证据的结果（内部产物或外部变更），按事实发生追加，失败、拒绝或补偿都保留已经产生的结果。

| 字段 | 中&#8288;文&#8288;名&#8288;称 | 含义与约束 |
| --- | --- | --- |
| `result_record_id` | 结&#8288;果&#8288;记&#8288;录&nbsp;ID | 主键 |
| `order_id` | 履&#8288;约&#8288;单&nbsp;ID | 必填外键，引用 `beeos_task_fulfillment_order.order_id` |
| `process_record_id` | 过&#8288;程&#8288;记&#8288;录&nbsp;ID | 必填；与 `order_id` 组成复合外键，引用过程记录的 `(order_id, process_record_id)`，保证与本结果同属一张履约单 |
| `result_type` | 结&#8288;果&#8288;类&#8288;型 | `artifact`（内部产物）/ `external_change`（外部变更） |
| `result_key` | 结&#8288;果&#8288;标&#8288;识 | 必填；同一履约单内标识同一逻辑结果，用于区分多项结果及幂等 |
| `result_content` | 结&#8288;果&#8288;内&#8288;容 | 结果内容或引用：内部产物保存内容/引用，外部变更保存前后快照与回执 |
| `result_ext_json` | 结&#8288;果&#8288;扩&#8288;展&#8288;信&#8288;息 | 可选的 JSON 对象，保存特定业务的补充属性，避免重复存储已有字段 |
| `created_at` | 创&#8288;建&#8288;时&#8288;间 | 记录写入时间 |
| `updated_at` | 更&#8288;新&#8288;时&#8288;间 | 记录最近一次变更时间，创建时与 `created_at` 相同 |
| `is_deleted` | 逻&#8288;辑&#8288;删&#8288;除&#8288;标&#8288;记 | 布尔值，默认 `false`；标记为 `true` 后常规查询隐藏该记录，保留原状态与关联数据 |

同一逻辑结果被多条过程记录修改时，结果表追加多行：每行关联产生该结果的过程记录（一次 op 尝试一行），历史产出不覆盖，无需另设版本号。

结构化小票属于内部产物，商品页面变更属于外部变更事实，证据只支持它所证明的范围。
拟写内容与写入意图随过程记录保存，结果未知时不能记为写入成功。履约单验收通过后，才按交接契约选择可交付的结果。
供恢复使用的普通中间输出保留在过程记录的 `process_ext_json.output`，无须全部提升为业务结果。

**写入规则（已定）**

- **`@finalize_output`**：产出结构校验与盒级核验通过后，在同一事务中写结果记录（该过程记录以 `op_status=succeeded` 与 `process_ext_json.output` 记录本次产出）。每项逻辑结果一行；`result_key` 取盒子声明中结果字段或逻辑产物的稳定标识（同一履约单内稳定）；`result_content` 保存内容或对象引用（§7.1）。同一 `result_key` 再次产生时追加新行，不覆盖旧行。
- **`@acceptance`**：不写结果记录。把判据结论、失败判据明细、是否转人工写入自身过程记录的 `input` / `process_ext_json`，并同步履约单 `order_status`。
- **`@decision`**：不写结果记录，不修改已有 `result_content`。放行时引用所采用的结果记录；拒绝时保留结果供追溯。人工更正数值必须作为新的过程尝试与新结果记录写入，不能改写旧行。
- **`external_change`**：仅在外部系统确认后写入，内容保存变更前后快照与回执摘要，并关联本次尝试的 `process_record_id`。仅有写入意图或结果未知时只保存在过程记录中（不能记为成功），不产生 `external_change` 结果记录。
- **可交付性**：`artifact` 只有在所属履约单验收通过后才可作为交接来源；交接只读取验收通过履约单上的有效结果记录。
- 普通中间输出若只用于恢复，留在过程记录的 `process_ext_json.output`，不提升为结果记录。

### 3.6 约束与查询路径

| 实体 | 唯一性与引用约束 | 主要查询 |
| --- | --- | --- |
| 任务 | 主键 `task_id`，非空的 `idempotency_key` 唯一，组织内的业务唯一性覆盖逻辑删除记录 | 幂等键摘要、业务申请编号、业务类型、来源、任务类型、任务状态、创建时间 |
| 子项 | 所属任务与 `item_key` 组合唯一；受控更新以 `task_item_id + version` 为条件 | 任务下全部子项，含未开单子项 |
| 履约单 | 主键 `order_id` 唯一，关联有效子项；受控更新以 `order_id + version` 为条件；同一子项最多一张活跃履约单（部分唯一索引，覆盖 `pending` / `running` / `waiting_external`） | 子项历史、状态、盒子、待恢复扫描（`order_status=running`） |
| 过程记录 | `(order_id, op_id, retry_count)` 组合唯一；`(order_id, process_record_id)` 唯一（供结果记录复合外键引用）；每条记录归属一张履约单 | 按 `op_id`、操作状态查询过程 |
| 结果记录 | 同单同一 `result_key` 可有多条记录，按 `process_record_id` 区分；`(process_record_id, result_key)` 组合唯一；`(order_id, process_record_id)` 复合外键引用过程记录，保证同属一张履约单 | 单据产物、结果类型与产出记录 |

排序与判重：过程尝试按 `(order_id, op_id, retry_count)` 排序；结果记录同一 `result_key` 的多行按写入顺序排序，需要稳定分页时在实现阶段为过程/结果记录加表内自增序号（不属于对外业务字段），UUID 主键不承担排序。重复请求仍按业务动作标识判重。

## 4. 受理入口契约与版本锁定

受理支持两种形态，共用同一套表与幂等规则：
- **单盒直投**：调用方提交一次业务申请，运行时在一个事务内创建任务 + 一个子项 + 一张履约单；
- **拆解受理**：一次提交多个子项（`items`），`pre_item` 串起依赖；只有无前置的子项随受理开出履约单，上游验收通过后下游才开单（就绪调度，见 §4.1）。
任务级评测与子项改派留待第二阶段；相关字段和状态枚举现在预留。

### 4.1 受理字段、唯一性与幂等

`RuntimeService.submit_direct` 和 `submit_task` 共用以下任务字段。通过 Access 提交时，接入层根据已认证身份填写 `biz_source` 和 `request_scope`。账号和机器身份还会提供 `organization_id`、`creator_type` 与 `creator_id`。

| 字段 | 约束 |
| --- | --- |
| `biz_source` | `human` / `agent` / `system` |
| `biz_type` | 非空，业务类型（如 `receipt_capture_request`） |
| `biz_id` | 非空，业务申请号；同一 `(biz_source, biz_type, biz_id)` 在组织内唯一，含逻辑删除任务 |
| `task_type` | 非空，任务类型（描述要做什么，与旧的「盒内任务入口」不是同一字段） |
| `task_name` | 非空，看板展示名 |
| `task_content` | 非空，原始诉求与预期交付说明 |

履约目标与投料：

| 字段 | 约束 |
| --- | --- |
| `box_id` | 必填，承接该单盒直投的 BeeBox |
| `box_task` | 必填，盒子声明的任务入口（用于解析 `beeline_id`；旧请求里的 `task_type` 在此更名，避免与任务表的 `task_type` 同名两义） |
| `payload` | 盒子投料；受理时过投料结构契约闸 |
| `beebox_version` / `beeline_version` | 可选；未提供时在受理时锁定当前解析到的版本（见 §4.2） |

**受理规则**

- **一次事务**：同一事务内插入任务（`task_status=decomposed`；跳过 `created`）、全部子项（直投是一个子项，`item_key` 缺省 `"default"`；`item_status=pending`）与已就绪子项的履约单（`order_status=pending`，`order_id` 由应用生成 UUID v4）。任务在首张履约单开始执行时转 `fulfillment_in_progress`。拆解受理时 `items` 为必填非空列表，每项给出 `item_key` / `box_id` / `box_task` / `payload` 与可选的 `pre_item` / `handoff`；`pre_item` 必须指向本次拆解内的子项，自指、悬空前置、成环均整份拒绝。
- **纯预检** 由 `RuntimeService.check_intake` 校验任务字段、依赖图、交接声明、盒子版本和投料契约。预检不查受理台账、不占用业务申请号或幂等键、不写 CAS，也不发起履约。
- **业务申请号** 在组织内按 `(biz_source, biz_type, biz_id)` 判重，包括逻辑删除的任务。不同组织可以使用相同申请号。同一组织的不同创建人提交同一申请号时返回冲突。未指定组织和作用域的内部调用仍可重投同类未归属任务。
- **接入请求** 由 Access 提供 `request_scope`，包含组织、主体和提交动作。直投和计划提交共享作用域。任务字段和规范化的子项列表共同生成 `request_hash`，其中包括投料、依赖、交接、目标盒子和显式指定的版本。未指定的版本不随盒子升级改变请求摘要。`execute` 仅控制首次受理后的执行，重投不会重新执行。
- **重投判定** 先查业务申请号和可选的显式幂等键。作用域和请求摘要均匹配时，返回原任务与当前履约状态。内容不同、主体不同、任务已逻辑删除或历史任务缺少可验证的归属时，接入请求返回 `StateConflict`。
- **显式幂等键** 仅用于提交。未提供时由业务申请号判重。提供 `Idempotency-Key` 时，Runtime 对组织、作用域和键的组合计算 SHA-256 摘要。无组织调用沿用原先的作用域与键摘要。补录组织后的重试会在该组织内兼查旧摘要。同一作用域内，每个键只能关联一个任务。同一请求可以绑定多个重试键。
- **保存与查询** `beeos_task.idempotency_key` 保留首次绑定的摘要，`beeos_intake_request` 保留全部键与任务的对应关系。查询同时核对业务编号、任务表中的摘要和关联表中的重试键。首次提交未带键时，字段留空。后续请求通过身份和内容校验后可以补绑首个键，不改变任务状态、版本或更新时间。之后的键只追加关联，不覆盖首键。
- **并发受理** 通过业务唯一索引、任务幂等键唯一索引和关联表主键共同约束。任务、关联、子项与初始履约单在同一数据库事务中提交。并发请求若认领同一幂等键却指向不同任务，后一个事务整体回滚。只有新建成功的一方可以触发执行。
- **就绪开单**：`pre_item` 全部验收通过前不开单，也不许执行（执行入口有依赖闸兜底）；上游子项验收通过后的同一事务里，把下游就绪子项开出待执行单；`POST /api/tasks/{id}/advance` 可手工触发同一次幂等开单。
- **盒间接力**：子项 `item_ext_json.handoff = {目标投料字段: 上游 item_key}`，来源必须是它的 `pre_item`，目标字段必须是投料 schema 里的 `ref:` 类型；执行时按目标盒子自己声明的 schema 校验上游子项的已验收产出再接入，缺来源/形状不对/手填与接力同字段冲突都让该履约单失败（`handoff_failed`），不把缺字段的投料往下送。

#### 受理台账迁移

部署前通过 `Database.apply_migrations()` 依次应用 [002 受理键](../runtime/persistence/migrations/002_intake_request.sql)、[003 账号与组织](../runtime/persistence/migrations/003_accounts.sql) 和 [004 任务归属](../runtime/persistence/migrations/004_task_organization.sql)。已执行的迁移文件保持原样。004 保留历史任务及所有重试键，归属字段默认留空。

[006 任务幂等键](../runtime/persistence/migrations/006_task_idempotency_key.sql) 从关联表回填每个任务最早的键摘要。创建时间相同时，取按 `key_digest` 升序排列的第一条。没有关联的历史任务保持 `NULL`。

任务列表和单据报告都返回任务的三个归属字段。查询先在数据库中核对组织和整张任务图的盒子范围，再读取子项、凭证和产物。指定 `request_scope` 时还须匹配当前主体。平台管理员可使用 `organization=None` 查询全部组织。只有旧令牌显式启用 `legacy=True` 才会按旧作用域匹配无组织任务，读取连作用域也没有的历史任务还需要 `historical=True` 和跨主体权限。已明确归属的任务始终以组织列为准。

| `beeos_intake_request` 字段 | 约束与用途 |
| --- | --- |
| `key_digest` | `text` 主键，保存作用域与显式幂等键的组合摘要 |
| `task_id` | `uuid` 外键，引用 `beeos_task.task_id`，带索引。物理删除任务时级联删除关联 |
| `created_at` | `timestamptz`，默认当前事务时间 |

### 4.2 版本锁定与解析

- 受理时按 `box_id` + `box_task` 解析当前装配出的 `beebox_id` / `beebox_version` / `beeline_id` / `beeline_version`；写入履约单，作为该单的锁定版本（子项只记录承接盒子 `beebox_id`；同一子项重新履约的新履约单重新解析并锁定当时的版本，可不同于原单）。调用方显式提供的版本必须能在当前注册表解析，否则拒绝受理。
- 开始执行、恢复或等待解除时，重新解析对应版本：与锁定值一致才继续；**不一致或不可解析时不静默升级**，履约单进入 `waiting_external`（待核对）并记录原因，等待人工确认或终止。
- 版本确认、人工判定和读模型共用 [current_action](../runtime/persistence/waiting.py)。版本核对确认后保留历史记录。后续若进入人工验收，唯一可提交的操作是对当前等待中的 `@acceptance` 作判定，依据为该次 `@finalize_output` 定案的产物。重复确认版本不能恢复执行。存在未结待办的异常 `pending` 单也不能直接执行。
- 第一阶段不建历史版本仓库：版本号记录为事实，无法解析的旧版本不能被自动重放；历史版本快照留待后续发布体系解决。

### 4.3 实施分期

| 阶段 | 范围 |
| --- | --- |
| 第一阶段（已实现） | PostgreSQL 迁移与仓储层（事务、乐观锁、advisory lock 互斥接管）、单盒直投与多子项拆解受理（任务+子项+履约单、按业务申请号幂等受理）、`task_item` 图就绪调度与盒间接力、履约单生命周期、过程/结果记录、人工判定接回、取消与重新履约、对象存储（§7.1）、看板只读查询层（`/api/data`、`/api/orders/{order_id}/report`、`/api/boxes/{id}/artifacts`、`/api/workshop` 指标读数改读五张表）、控制台投料与人工判定接线（Composer → `POST /api/tasks`，判定 → `POST /api/orders/{order_id}/decision`）；旧 JSONL 路径与旧接口已于第 3 步删除 |
| 第二阶段（待实现） | 任务暂停/恢复、任务级评测流程、子项改派、逻辑删除保留策略、旧 JSONL 数据导入 |

### 4.4 第一阶段实现落点

| 能力 | 实现 | 测试 |
| --- | --- | --- |
| 业务表与受理台账迁移、仓储、并发判重 | [runtime/persistence/](../runtime/persistence/) | [test_runtime_persistence.py](../tests/test_runtime_persistence.py)、[test_intake_access.py](../tests/test_intake_access.py) |
| 单盒直投、履约单生命周期、过程/结果记录、人工判定接回、接管恢复、取消与重新履约 | [服务入口](../runtime/service.py)、[任务管理](../runtime/task/)、[履约管理](../runtime/fulfillment/)、[执行](../runtime/execution/)、[验收](../runtime/acceptance/) | [tests/test_runtime_service.py](../tests/test_runtime_service.py) |
| `task_item` 图：拆解受理、就绪开单与依赖闸、上游完成后自动开下游单、盒间接力（`handoff` → `assemble_handoff()`） | [依赖图](../runtime/task/graph.py)、[就绪调度](../runtime/fulfillment/scheduler.py)、[盒间接力](../runtime/task/handoff.py) | [tests/test_task_graph.py](../tests/test_task_graph.py) |
| 入口接线（看板 HTTP：`POST /api/tasks`（直投或 `items` 拆解）、`GET /api/tasks/{id}`、`POST /api/tasks/{id}/advance`、`GET /api/orders/{id}`、`POST /api/orders/{id}/execute`、`POST /api/orders/{id}/decision`、`POST /api/tasks/{id}/cancel`） | [kanban/trigger.py](../kanban/trigger.py)、[kanban/web.py](../kanban/web.py) | [tests/test_runtime_service.py](../tests/test_runtime_service.py)、[tests/test_task_graph.py](../tests/test_task_graph.py) |
| 看板只读查询层（履约记录 / 任务总览 / 盒子产出）与只读接口切换（`/api/data`、`/api/orders/{order_id}/report`、`/api/boxes/{id}/artifacts`、`/api/workshop` 指标读数） | [runtime/persistence/read_model.py](../runtime/persistence/read_model.py)、[kanban/read_model.py](../kanban/read_model.py)、[kanban/web.py](../kanban/web.py)、[workshop/views.py](../workshop/views.py) | [tests/test_read_model.py](../tests/test_read_model.py)、[tests/test_web_kanban.py](../tests/test_web_kanban.py)、[tests/test_workshop.py](../tests/test_workshop.py) |
| 控制台投料与人工判定接线（Composer → `POST /api/tasks` → `GET /api/orders/{order_id}/report`；人工判定 → `POST /api/orders/{order_id}/decision`） | [frontend/src/Composer.tsx](../frontend/src/Composer.tsx)、[frontend/src/Evaluation.tsx](../frontend/src/Evaluation.tsx) | 浏览器测试 `artifacts.spec.ts`、`evaluation.spec.ts`（`frontend` 目录）；[tests/test_runtime_service.py](../tests/test_runtime_service.py) |

测试库通过环境变量 `BEEOS_TEST_DATABASE_URL` 指定；未配置时 PostgreSQL 相关测试整组 skip。
对象存储根目录通过 `BEEOS_ARTIFACT_DIR` 指定。

## 5. 小票识别示例如何落到五张表（历史样例）

> 2026-12-20 已删除旧小票盒及其测试；下面的餐馆样例与盒子名只作为字段推演的历史例子保留，
> 不对应仓库里现有的盒子。

沿用小票识别测试里的餐馆样例。两行金额为 58 元和 4 元，票上没有单价栏，小计 62 元。
取测试中将实付改成 99 元的变体，假设识别结束时仍保留这组数值。按当时的小票盒声明，
这张票有商品行，合计不符会触发人工判定。以下推演假定产出结构检查和盒级核验通过。

以用户首次直投单盒为例，调用方携带申请号 B1，提交目标为 `receipt_capture_box` 的 `capture_receipt`（`box_task=capture_receipt`）。
先按 §7.1 保存照片原始字节的不可变引用和摘要。
受理按 `(human, receipt_capture_request, B1)` 判重；调用方未指定版本时，相同申请重投沿用首次受理时锁定的版本。不能仅凭照片相同合并两次独立提交（不同申请号必须各建任务）。

| 表（沿用 §3 的简称） | 本例保存的事实 | 等待判定时的行数 |
| --- | --- | --- |
| 任务 | T1 的 `task_name` 为「识别餐馆小票」，`task_content` 为「提取餐品明细并核对实付金额」。假设联合唯一索引取值为 `(human, receipt_capture_request, B1)`，其中 B1 是申请号。等待人工判定时任务仍为 `fulfillment_in_progress`，`finished_at` 为空 | 1 |
| 子项 | I1 属于 T1，`input` 引用照片，`expected_result` 为一份验收通过的结构化小票 | 1 |
| 履约单 | O1 属于 I1，`order_id` 为新生成 UUID，状态为 `waiting_external`，版本为当前提交版本 | 1 |
| 过程记录 | O1 的各 op 尝试，以及 `@finalize_output`、`@acceptance`、`@decision` 等内置操作记录 | 按 op 尝试逐条写入 |
| 结果记录 | R1 关联 O1 的 `@finalize_output` 过程记录，`result_type=artifact`，`result_key` 标识该逻辑结果，`result_content` 保存结构化小票内容 | 1 |

T1、I1、O1 一次提交，首个 op 开始时写入第一条过程记录。调用方重投时复用申请号 B1，无需事先知道 T1 或 I1。
R1 可供有权限的判定人查看，O1 放行前不允许交接。放行复用 R1，拒绝保留 R1 供追溯。若要更改金额，需另存更正依据和新版本，人工放行本身不修改数字。

## 6. 与旧稿的衔接（旧 JSONL 路径已删除）

| 初稿实体 | 本轮去向 |
| --- | --- |
| `beeos_task` | 保留任务事实，新增 `beeos_task_item` 承接独立交付目标 |
| `beeos_task_fulfill_order` | 履约单改用 `fulfillment_order` 命名，当前状态与版本保存在履约单行内 |
| `beeos_task_fulfill_order_process`、`beeos_task_fulfill_trace` | 合入过程记录，按 op 尝试与内置操作区分操作、核验与判定 |
| `beeos_task_fulfill_order_result` | 从单份产物扩展为多条有来源的资产结果 |

**边界（已定）**：新 runtime **只写 PostgreSQL**，不再写 JSONL；旧 JSONL 代码路径与只读历史视图已删除（2026-12-21），遗留文件不再被读取或同步，不反向约束新表结构与新状态机。不做双写，旧运行记录不会自动重放。

若后续需要把旧 JSONL 导入新库（可选，不属于当前阶段），遵守以下条件：

1. 旧 JSONL 按旧运行号归并同一次历史履约，导入时映射到新的 `order_id`。单文件内按追加顺序保留等待与判定历史，原 `created_at` 相同时也能识别后续判定。多份历史发生冲突时保留来源并标记待核对。
2. 历史归组沿用链优先、其次业务对象、再按运行号单独展示的候选规则。标记推断来源，避免把推测出的标题、拆项和交付要求当作用户原始诉求。
3. 缺少原输入、版本、已完成操作证据或完整产物的记录仅用于历史查询。保留截断标记和原始证据，不补造事件，不自动重放。
4. 新旧读模型对照任务归属、唯一履约单数、验收结论、人工记录及资产可读性。导入期间需明确唯一写入方，避免多个存储分别领取同一工作。

## 7. 内容保存与核对

- **完整性**。输入、中间结果和最终产物各有明确的保留用途。大对象先可靠保存并校验摘要，再提交引用。引用提交失败时，未关联对象需可识别和清理。
- **可恢复性**。在恢复、核对或交接仍需使用某份数据期间保留其可读版本。已经过期、损坏或权限失效的引用必须显式报告。
- **最小留存**。事件只记录必要证据，凭证不进入事件、产物和看板。小票照片等敏感输入限制读取范围；第一阶段不自动清理，保留和清理策略待评审（§7.1）。
- **可核对性**。按单检查当前版本、事件顺序、已完成操作归属及结果来源。发现状态和证据不一致时停止自动推进并保留现场。

### 7.1 对象存储与引用形状（已定）

- **存哪里**：二进制对象（小票照片、附件等）及大于 64 KiB 的内容写入内容寻址存储（CAS）；根目录由环境变量 `BEEOS_ARTIFACT_DIR` 指定。生产环境必须位于发布目录之外的持久盘，避免部署同步误删。数据库只保存引用与摘要。
- **引用形状**：`input` / `process_ext_json`（如 `output`）/ `result_content` 中的大对象统一写成：

```json
{"kind":"cas","sha256":"<64 位十六进制>","size":12345,"media_type":"image/jpeg"}
```

  存储路径由 `sha256` 派生（可分层存放），同一内容只存一份。

- **写入顺序**：先写临时文件 → 计算并校验 SHA-256 → 原子重命名进 CAS → 数据库事务提交引用。数据库提交失败留下的孤儿对象按摘要可识别、可清理。
- **读取校验**：读取时核对摘要与大小；缺失或损坏必须显式报错，并停止依赖它的自动推进，不能把缺失当空内容。
- **内联阈值**：不超过 64 KiB 且结构化的内容直接存入 `input` / `process_ext_json` / `result_content` 的 JSONB，不落 CAS。
- **敏感输入**：小票照片等限制为运行用户可读；第一阶段不自动清理，待保留与清理策略评审后再加清理任务。
- **凭证**：凭证/token 不进入对象存储、过程记录、结果记录与看板。

## 旧版 M1 表清理

[005 迁移](../runtime/persistence/migrations/005_retire_m1_tables.sql) 删除早期 ORM 创建的 `audit_log`、`box_manifests`、`credentials`、`jobs`、`pollen` 和 `users`。现用账号保存在 `beeos_user`。清理后保留 10 张 BeeOS 业务表和 `schema_version`。

迁移前备份数据库，在独立库验证恢复并核对历史数据。六张旧表都不存在时直接跳过。旧表不全、字段不匹配、仍有账号、凭证、盒子声明或未完成作业时，迁移会停止。删除使用 `RESTRICT`，若其他表的外键或视图依赖旧表，事务会回滚。

如需找回旧数据，将备份恢复到独立数据库，避免覆盖新业务数据。
