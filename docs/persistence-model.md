# 持久化模型：任务与履约的数据形状

> **状态：设计稿（2026-12-03），未实现。**
> 配套： [agent-integration.md](./agent-integration.md)（M9 对外接入面）、
> [component-plugin-model.md](./component-plugin-model.md)（组件与插件）、
> [fulfillment-scope.md](./fulfillment-scope.md)（协作边界）。
>
> **这份稿子回答什么**：一次履约从**投料**到**观察轨迹**，中间落下来的东西
> 是什么形状、放在哪张表里、谁写谁读。
> **它不谈**：用不用 MySQL（那是存储选型；这份稿子先把**形状**定死，
> 存储就是照着这些表实现的东西 ✓）。

---

## 0. 一句话

**两块，两种性质**：

| 块 | 是什么 | 性质 |
| --- | --- | --- |
| **任务管理** | 一件**活儿**（用户明确提的那个诉求） | **事实** ✓ —— 它由用户的诉求创建，不是从履约记录反推出来的聚合 |
| **履约执行** | 一次履约发生了什么 | **事实** ✓ —— 只插不改的审计日志 |

**派生的只有两样**（不落盘，算出来）：
- 任务的状态（这活儿办完了吗 ✓）
- 看板那张卡（每只盒子在这件活儿里的最近一次 + 跑了 N 次 ✓）

**为什么分块**：履约是**事实**，任务是**对诉求的记账**。
一块的事实不能由另一块推导出来 —— 推导出来的是**视图**，不是事实 ✓。

---

## 1. 事实基础（写作时逐条查证过）

| 事实 | 出处 |
| --- | --- |
| 落盘记录 = **30 个键的裸 dict**，在一个函数里一个字一个字拼出来 | `runtime/store.py:72`（`task_run_to_record`） |
| 读侧到处 `.get("op_trace")` / `["subject_ref"]` —— **拼错键名不报错**，只拿到 `None` | `kanban/web.py`（40+ 处）、`kanban/cli.py` |
| **投料不落盘**：记录里只有 `subject_ref`（业务对象），没有投料本体 | `runtime/store.py:72` 的返回字典里没有 `input` |
| **事件流不落盘**：store 只在内存里读它算 `error_kind` / `error_reason` | `runtime/store.py:72`（`for event in reversed(task_run.event_log.entries)`） |
| **两个写入点**：履约（`kanban/trigger.py`，`store.append`）与人工作出（`runtime/resume.py:55`，`store.append_record`） | `runtime/store.py:303` / `:366` |
| 人工判定那条**加了一个不在 30 键里的字段**（`human_decision`）→ 形状有两处 | `runtime/resume.py:55` |
| 存储是**只追加的审计日志**：同一个 `task_run_id` 可以有多条，**后写的才是终态** | `runtime/store.py:366` 的 docstring |
| 「谁新谁老」今天靠**文件行号**：`created_at` 不可靠（人工判定那条沿用原 `created_at`） | `runtime/resume.py:55`（`new_record = dict(record)`）+ `scripts/_merge_run_history.py:71`（`key = (created_at, rank, idx)`） |
| **多机分叉**：本地与服务器各跑各的，实测 156 vs 149 条，**各有 100 多条对方没有** → 部署时必须合并 | `scripts/_merge_run_history.py` 的模块 docstring |
| 每次启动**全量读进内存** | `runtime/store.py:236`（`_load`） |
| 查询全是**扫全表 + Python 聚合** | `runtime/store.py:387/421/466`（`list_by_subject` / `list_artifacts` / `aggregate_metrics`） |
| 任务 = **从履约记录反推**出来的聚合（按 `subject_ref` 或 `chain_ref` 归组） | `kanban/web.py:106`（`_collect_tasks`） |
| 任务标题是**看板猜出来的**：先找 `artifact.document.title`，找不到退到 `artifact.business_goal` | `kanban/web.py:86`（`_task_label`） |
| 没有业务对象的履约**不进任务列表** | `kanban/web.py:106`（`if not ref: continue`） |
| **`external_system` 全仓零实例**：模型里定义了（`{id, interface}`），17 只盒子没有一只声明它 | `core/beeline_models.py:33`；`grep -rn "external_system=" boxes/` 无结果 |
| 投料入口与「谁投的料」**早就预留了**：`trigger_task(..., originator, handoff, chain_ref, chain_kind)` | `kanban/trigger.py:1718` |
| 发现面已有：`box_manifest()`（盒子的完整自描述 = 独立 API 单元的对外契约） | `kanban/trigger.py:1378` |

---

## 2. 不变式

1. **形状只有一处定义** —— 加字段不许「写侧加了、读侧忘了」✗
2. **只插不改** —— 履约记录是审计日志；状态变了就**追加一条** ✓
3. **不抄两份** —— 产出本体不抄进 op 记录 ✓；投料不抄进产出 ✓
4. **两块分开** —— 任务的事实不能由履约推导（推导出来的是视图 ✓）；
   履约的事实不能由任务推导 ✓
5. **旧记录读得动** —— 加字段不许把历史记录读坏 ✓

### 2.1 谁做持久化：**runtime**

分层不变（跟今天一样 ✓）：

| 层 | 拥有什么 | 本稿新增的 |
| --- | --- | --- |
| **core** | 盒子**声明**的形状（Definition / Beeline / Operation / PluginBinding …） | **一概不碰持久化** ✓ —— core 不做 I/O ✓ |
| **runtime** | **运行事实**与它的持久化（TaskRun / OperationRecord / EventLog / TaskRunStore） | 表模型（`PersistedTaskRun` 等 ✓）+ 存储实现（今天 JSONL ✓ 将来 MySQL ✓） |
| **kanban/trigger.py**（编排层） | 选盒 → 执行 → 落盘 | 不变 ✓ |
| **kanban/web.py**（看板层） | 读记录 + **看板自己的聚合** | 不变 ✓ —— 任务列表是**读模型** ✓，不进 runtime ✓ |

**为什么读模型不进 runtime**：`count_by_status` / `aggregate_metrics` /
任务列表是「**看板要什么**」，不是「存储怎么存」✓ ——
放进 runtime 等于 runtime 开始知道看板要什么 ✗

**一条要守的纪律**：runtime **不许持有业务知识**
（`tests/test_layering.py` 守的就是这条 ✓：不许 import 盒子 ✓、
不许出现盒子的 op 名或业务词 ✓）。
所以持久化模型的列名只能是**通用词**
（`task_id` / `order_id` / `status` / `subject_ref` ✓）——
**不许出现**「小票」「需求集」「WMS」这类词 ✓（要配一条守卫 ✓）。

**迁移脚本放 `scripts/`** ✓（跟 `_merge_run_history.py` 同类 ✓）。

---

## 3. 表设计

### 3.1 `beeos_task`（任务表）

**是什么**：一件**活儿** —— 用户明确提的那个诉求 ✓

| 列 | 答什么 | 备注 |
| --- | --- | --- |
| `task_id` | 代理主键 | 外键好用 ✓（复合外键很笨 ✓） |
| `task_kind` | 这件活儿的身份**来源** | `chain` / `business_object` / `fulfillment`（见 §4） |
| `task_ref` | 那条链 / 那个业务对象 / 这次履约的标识 | `UNIQUE(task_kind, task_ref)` ✓ |
| `label` | 人读的一句话 | 「库区盘点」而不是 `req_set_nl_837737b2` ✓ |
| `created_at` / `updated_at` | 第一次 / 最近一次 | `updated_at` 是**派生**的（组内最新 order 的时间 ✓） |

**`label` 从哪来 —— 不许看板猜** ✓
今天看板在产出里找 `document.title` / `business_goal`（`kanban/web.py:86`）——
那是**看板知道需求盒的产出形状** ✗（业务知识漏进看板 ✗），
需求盒换个产出结构，标题就悄悄空了 ✗。

正解：**盒子声明**（跟 `subject_ref_field` 同一族的路 ✓）→ 落盘时带下来 ✓ → 看板直接读 ✓。

**状态不在这张表里** —— 它是**派生**的 ✓（组内有没有红的 ✓）。
落了就是第二份可能过期的副本 ✗。

### 3.2 `beeos_task_fulfill_order`（任务履约单）

**是什么**：一次履约 ✓（一次投料 → 一次执行 ✓）

| 列 | 答什么 | 备注 |
| --- | --- | --- |
| `seq` | **日志序** | `AUTO_INCREMENT` ✓ ——「谁新谁老」靠它，不靠文件行号 ✓ |
| `order_id` | 履约单标识 | **同号可有多条**（等判定 → 人工放行 → 终态 ✓） |
| `task_id` | 属于哪件活儿 | **可空** ✓ ——没有业务对象的履约**不属于任何任务** ✓ |
| `box_id` / `beeline_id` / `beeline_version` | 哪只盒子、哪条作业路线 | |
| `intent` / `originator` | 什么意图、**谁投的料** | `originator` 早就预留了 ✓ |
| `status` | 9 状态机 | `triggered` = 已接受还没开跑 ✓ |
| `acceptance_status` / `rejection_class` | 验收结论 | |
| `error_kind` / `error_reason` | 挂在哪个设施上、为什么 | |
| `subject_ref` / `subject_kind` | 这次处理的是哪个业务对象 | **可空** ✓（小票盒就没有 ✓） |
| `chain_ref` / `chain_kind` | 这次是链上的一跳 | 链的身份由**编排者**声明 ✓ |
| `idempotency_key` | 幂等键 | **UNIQUE** ✓ ——见 §3.6 |
| `payload_digest` | 载荷摘要 | 同键不同载荷 → **拒绝** ✓（D4 第 2 条 ✓） |
| `started_at` / `finished_at` / `created_at` | | |
| `op_count` / `exception_count` / `duration_ms` | | |
| `input` | **投料本体** | JSON 列 ✓ ——**待拍板**：单独一张表还是一列 ✓（§5） |

**「一次履约 = 一行可更新」还是「每个版本一行」**
今天同号多条、只追加 ✓ —— 关系型里要么改成 UPDATE（丢掉「当时在等什么」✗），
要么保持追加（当前状态 = 取最新一条 ✓）—— **待拍板**（§5）✓
我倾向**每个版本一行** ✓：与今天的语义一致 ✓，而且「顺序」有了显式列 ✓。

### 3.3 `beeos_task_fulfill_order_process`（任务履约过程表）

**是什么**：一跳 ✓（**过程**上的一个节点 ✓）

| 列 | 答什么 |
| --- | --- |
| `(order_id, op_id)` | 一跳 |
| `status` / `error` / `error_kind` | 这一跳的结论 |
| `started_at` / `finished_at` | |
| `attempts` | **重试了几次** ✗ 今天没落（内存里有，落盘丢了 ✓） |
| `handler_succeeded` | **副作用的事实** ✗ 今天也没落 ✓ |
| `input_schema` / `output_schema` | 接口契约（吃什么吐什么 ✓） |
| `leaves_artifact` | 声明：这一跳会留东西吗 |
| `external_system` | **外层 Assets**：这一跳动的是哪个外部系统 ✓ |
| `plugins` | **这一跳上挂的插件**（声明面 ✓）：id / 扩展点 / 粒度 |

**插件为什么在这张表** —— 「哪个闸守哪一跳」是**跳的属性** ✓；
而「这次它跑了没有」是**执行事实** → 落 `..._trace` ✓（§3.5 ✓）。

**`external_system` 是外层 Assets 的落点** ✓ —— 但**今天零实例** ✗：
落表之前要先让盒子**声明**它 ✓（声明位已经在模型里 ✓，只是没人用 ✓）。

### 3.4 `beeos_task_fulfill_order_result`（任务履约结果表）

**是什么**：这次履约的**产出** ✓（内层 Assets 的**快照** ✓）

| 列 | 答什么 |
| --- | --- |
| `order_id` | 一对一 ✓ |
| `body` | 产出本体（JSON ✓） |
| `truncated` / `bytes` | 超上限就**显式截断并标出来** ✓（跟产出的老规矩一致 ✓） |
| `artifact_view` | 展示形态（盒子声明的 ✓） |

**为什么单独一张表**：产出**大**（现在 251 条记录占 3.9MB ✓，几乎全是产出 ✓）——
列表查询不该拖着它读 ✓。

### 3.5 `beeos_task_fulfill_trace`（任务履约记录表）

**是什么**：**过程** ✓（追加式 ✓）

| 列 | 答什么 |
| --- | --- |
| `id` / `order_id` | |
| `ts` / `event` / `op_id` | 事件（`op_start` / `op_finish` / `op_retry` / `status_change` / `plugin_failure` / `verification_failed` …） |
| `detail` | 事件的细节（JSON ✓） |
| `plugin_id` / `extension_point` | **插件执行事实**：跑了没有、跑成没跑成、调了几次 ✓ |
| `decision` / `decided_by` / `note` | **人工判定** ✓（`decided_by` 必须是**认证身份** ✓，不能来自请求体 ✓） |

**事件流今天不落盘** ✗ → 「重试了几次 / 状态怎么转的 / 闸什么时候拒绝的 /
核验发现了什么」全查不到 ✓ —— 而这正是「观察轨迹」这条链上最缺的一段 ✓。

### 3.6 索引与约束

| 表 | 索引 |
| --- | --- |
| `beeos_task` | `UNIQUE(task_kind, task_ref)` ✓ / `INDEX(label)` ✓ |
| `..._order` | `INDEX(task_id)` ✓ / `INDEX(box_id)` ✓ / `INDEX(subject_ref)` ✓ / `INDEX(chain_ref)` ✓ / `INDEX(created_at)` ✓ / `INDEX(status)` ✓ |
| `..._order` | **`UNIQUE(idempotency_key)`** ✓ ← **幂等台账不是一张新表** ✓ |
| `..._process` | `PRIMARY KEY(order_id, op_id)` ✓ |
| `..._result` | `PRIMARY KEY(order_id)` ✓ |
| `..._trace` | `INDEX(order_id, ts)` ✓ / `INDEX(plugin_id)` ✓ |

**幂等台账 = order 表上的一个 UNIQUE 键 + 一个载荷摘要列** ✓
（D4 的四件事：原子性 ← UNIQUE ✓｜冲突拒绝 ← 摘要比对 ✓｜
先持久化再执行 ← 插 order 行（`status=triggered` ✓）｜可核对 ← order + result ✓）

---

## 4. `task` 的身份规则（三条）

一件活儿是哪条记录？—— **看履约单上的两个字段** ✓：

| 情况 | 身份 | 例 |
| --- | --- | --- |
| 有 `chain_ref` ✓ | **链** ✓（诉求是链的头 ✓） | 需求集 →（运维盒）→ 运维事件：同一件活儿 ✓ |
| 无链、有 `subject_ref` ✓ | **业务对象** ✓ | 需求集 `req_set_nl_837737b2` ✓ |
| 无链、无 `subject_ref` ✓ | **这次履约本身** ✓（或：不属于任何 task ✓ ——**待拍板** ✓） | 小票盒 ✓（不声明 `subject_ref_field` ✓） |

**为什么链优先**（今天 `_collect_tasks` 的规矩 ✓）：
链上那一跳处理的业务对象是**运维事件**，不是需求集 ——
不归组就断成两件不相干的活儿 ✗，
而它们明明是同一件活儿的前后半段 ✓。

**小票盒为什么重要**：它把第三条规则**逼出来了** ✓ ——
它**不声明 `subject_ref_field`**（`boxes/receipt/definition.py:168`：
「小票没有预存 id——它的标识是这次履约**产出**的」✓），
所以它的履约单**没有业务对象** ✓ → 「不是所有履约都有对应的活儿」✓
→ 这正是 `order.task_id` **可空**的原因 ✓

---

## 5. 决策记录

### 已拍板

| # | 决定 | 为什么 |
| --- | --- | --- |
| 1 | **分两块**：任务管理 / 履约执行 | 事实与视图分开 ✓ |
| 2 | **`beeos_task` 是事实**（用户明确提的诉求 ✓），不是反推的聚合 | 你纠正的 ✓ ——「诉求」是用户说的 ✓ |
| 3 | **只派生两样**：任务状态 ✓ + 看板那张卡 ✓ | 派生的是视图，不是事实 ✓ |
| 4 | **表结构按关系型设计**，存储选型另议 | 形状先定死 ✓（MySQL 的收益在多机并发与查询 ✓，不在「形状明确」✓） |
| 5 | **Assets 分两层**：内层=业务资产（沉淀物 ✓）/ 外层=接入的资源 ✓ | 两种**断言精度** ✓：内层能断言「里面是什么」✓，外层只能断言「我动了它」✓ |
| 6 | **AHA = M9 稿的「三层系统级视图」改名** | `docs/agent-integration.md` §1.2 已经写了「三层视图也是对的」✓ |
| 7 | **试点盒 = 小票盒**（`receipt_capture_box` ✓） | 三跳 ✓ 跑得快 ✓、产出语义干净 ✓、有真实的闸 ✓、有真实的例外路径 ✓、未归协作边界 ✓ |
| 8 | **`decided_by` 只从认证身份来** ✓（今天来自请求体 ✗） | 已在 M9 稿的 D3 定案 ✓ —— 否则 dsh 能自称「人」放行 ✓ |

### 待拍板

| # | 问题 | 我的建议 |
| --- | --- | --- |
| A | **履约单**：一次一行可更新 ✓，还是每个版本一行（追加 ✓）？ | **每个版本一行** ✓ —— 与今天的只追加语义一致 ✓，且「顺序」有显式列 ✓ |
| B | **投料**放 order 的一列（带上限 ✓），还是单独一张 `..._input` 表？ | **一列** ✓ —— 投料不是「要读回的资产」✓（产出才是 ✓）；而票据照片可能很大 → **带上限 + 截断标记** ✓ |
| C | **无业务对象的履约**（小票盒 ✓）在任务列表里出不出？ | **出** ✓（身份 = 这次履约 ✓）—— 人该看得见「刚才录了张票」✓；今天它不出现 ✓ |
| E | **JSONL 的行形状**：改成分段形 ✓（`{"order":…, "process":[…]}` ✓），还是保持今天的 30 键扁平形 ✓？ | **分段形** ✓ —— 迁关系型时按段拆表不用猜 ✓；代价是读侧要同时认两种形状 ✓（守在 §8-2 ✓） |

---

## 6. 与 AHA 的对应

```
Agent（dsh）──→ Harness（BeeOS / BeeBox）──→ Assets
                    │  准入闸（op.before）✓  身份从认证来 ✓
                    │  幂等（UNIQUE idempotency_key）✓
                    ▼
              履约单 / 过程 / 结果 / 记录
                    │
                    ├─ 内层 Assets：业务资产（需求集 ✓ / 小票 ✓）→ task + result ✓
                    └─ 外层 Assets：接入的资源（Shopify API ✓ / WMS ✓）→ process.external_system ✓
```

**小票盒在这条链上的位置**：
`dsh` 投一张票 → 蜂箱 harness 跑三跳（watchdog 守着 ✓）→
产出「结构化小票」✓ → dsh 读回 ✓；
金额对不上时 **escalate → 等人工** ✓ → 人工判定从**认证身份**来 ✓（不是请求体 ✓）。

---

## 7. 落到今天的存储

**今天仍然用 JSONL**（零运维 ✓）—— 但**每行的内容按上面的表分段**：

```json
{"order": {...}, "process": [...], "result": {...}, "trace": [...],
 "task": {...}}
```

→ 将来迁到关系型 = **按段拆表** ✓（不用猜哪个字段归哪张表 ✓）

**代价**：JSONL 的形状变了 ✗（历史记录读得动 ✓，但新记录是分段形 ✗ → 读侧要同时认两种 ✗）
→ 或者：形状不动（今天的 30 键 ✓），迁移时靠字段名映射 ✓（靠人记 ✗）
→ **待拍板** ✓

**合并脚本**：今天按 `(created_at, rank, idx)` 定「谁新」✗（`created_at` 不可靠 ✓）
→ 迁到关系型后 = `ORDER BY seq DESC` ✓（显式 ✓）

---

## 8. 守卫（实现时必须同时补）

1. **形状只有一处定义** —— 落盘的键集合与模型**逐字相等** ✓
   （写一份「键清单」的比对守卫 ✓ —— 抄两份的形状必然漂 ✓）
2. **旧记录读得动** —— 加字段后，已落盘的历史记录仍能读出同样的事实 ✓
3. **order 的幂等** —— 同键并发只有一条 ✓；同键不同载荷 → 拒绝 ✓
4. **只插不改** —— 状态变了是**追加一条**，不是 UPDATE ✓
5. **task 的身份规则** —— 三条各有守卫 ✓（链优先 ✓ / 业务对象 ✓ / 无身份 ✓）
6. **标签不猜** —— 看板读的是**声明位**，不是产出形状 ✓
7. **runtime 不带业务知识** —— 持久化模型的列名里不许出现
   盒子名 / op 名 / 业务词 ✓（跟 `tests/test_layering.py` 同一族纪律 ✓）

---

## 9. 不做的事

- **不用 MySQL 的决定**（那是存储选型 ✓ —— 这份稿子只定形状 ✓）
- **不落链的编排状态**（每步 task_run_id / 等待条件 / 推进责任 ✓）——
  那是 M9 的机制三处之一 ✓，另开一批 ✓
- **不落外层 Assets 的实例** —— 今天没有盒子声明 `external_system` ✓
- **不把看板的聚合搬进存储层** ✓ —— `count_by_status` / `aggregate_metrics`
  是**看板要什么** ✓，不是「存储怎么存」✓
- **不改只追加的语义** ✓
