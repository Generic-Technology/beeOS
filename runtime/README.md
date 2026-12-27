# Runtime · 任务与履约

[`RuntimeService`](service.py) 是统一入口。它受理任务，为就绪的子项开立履约单，组织盒内执行与验收，并将结果写入 PostgreSQL。

**任务描述目标，子项指定由哪只 BeeBox 承接，履约单记录一次履约。**
`ExecutionContext` 只保存进程内执行状态。接管时可用同一个 `order_id` 重建上下文。针对同一子项重新履约时，系统另开一张单。

## 模块职责

| 模块 | 负责的问题 | 入口 |
|---|---|---|
| [任务管理](task/) | 任务包含哪些子项，各自依赖谁，如何交接和取消 | `intake_direct`、`intake_task`、`cancel_task` |
| [履约管理](fulfillment/) | 哪些子项可以开单，如何执行、接管、判定和重新履约 | `advance_task`、`execute_order`、`recover_running_orders`、`decide_order`、`open_refill_order` |
| [执行](execution/) | 一只盒子的履约路线如何推进，某一步调用哪个处理函数 | `create_execution_context`、`BeelineExecutor`、`HandlerRunner` |
| [验收](acceptance/) | 产出是否符合契约，哪些判据通过，命中哪些例外 | [产出核验](acceptance/finalize.py)、[评估](acceptance/evaluator.py)、[例外处理](acceptance/exceptions.py) |
| [插件](plugins/) | 如何调用扩展点，处理升级决策和超时 | [插件引擎](plugins/engine.py)、[Queen](plugins/queen.py)、[看门狗](plugins/watchdog.py) |
| [通用支持](support/) | 如何校验投料、检查盒子声明、处理图片和调用模型 | [契约校验](support/validation.py)、[体检](support/box_health.py)、[图片](support/images.py)、[模型调用](support/llm.py) |
| [企业资产](assets/) | 将验收后的履约结果投影为企业资产视图 | [资产投影](assets/projection.py) |
| [持久化](persistence/) | 如何保存和查询事实，如何保证同一张单互斥执行 | [数据库](persistence/database.py)、[仓储](persistence/repository.py)、[只读查询](persistence/read_model.py)、[对象存储](persistence/cas.py) |

## 注册与查询

[启动装配](../bootstrap.py) 加载已启用的业务包。[注册表](registry.py) 绑定契约、路线、插件快照、执行器与指标算法。[目录](catalog.py) 和 [度量](metrics.py) 向各入口提供同一份声明和实测。

[读取范围](persistence/visibility.py) 以整张任务图限定查询，先筛选可见任务，再加载过程、产出和大对象。[汇总](reporting.py) 保留任务状态并区分进行中、等待、失败、取消和完成。[当前待办](persistence/waiting.py) 与状态变更共用判定规则。Access 还会按调用方权限筛选可执行动作。

## 从受理到交付

```mermaid
flowchart TD
    Intake["受理任务和子项"] --> Ready["检查前置子项"]
    Ready -->|就绪| Order["开立履约单 pending"]
    Order -->|执行或接管| Context["创建执行上下文"]
    Context --> Execute["按 Beeline 执行操作"]
    Execute --> Verify["核验产出并评估验收判据"]
    Verify -->|通过| Done["履约单 completed"]
    Verify -->|需要人工判定| Wait["履约单 waiting_external"]
    Wait -->|批准| Done
    Wait -->|拒绝| Reject["履约单 rejected"]
    Verify -->|拒绝交付| Reject
    Execute -->|执行失败| Fail["履约单 failed"]
    Done --> All{"所有子项已完成？"}
    All -->|是| EndTask["完成任务"]
    All -->|否| Ready
```

1. **受理任务**。`submit_direct` 单盒直投生成一个子项，`submit_task` 接收任务图。两者默认受理并执行新任务，按同一业务申请号重投时返回原有记录。调用方通过 `items` 提交子项，Runtime 校验 `pre_item` 引用与环路。前置子项全部通过后才能开单。开单与执行是两个动作。
2. **执行履约单**。执行前取得互斥锁并检查版本。需要交接时，[盒间接力](task/handoff.py) 从上游已验收的产出组装投料。[契约校验](support/validation.py) 依据 [Core 的契约](../core/contract.py) 检查实际输入。
3. **推进盒内路线**。`BeelineExecutor` 根据 `next`、`when` 选择下一步，支持复合组件的子路线。`HandlerRunner` 按 `op.type` 查找盒子提供的处理函数。[执行观察者](execution/observer.py) 将每次尝试写入过程记录。业务实现和外部系统接入由盒子负责。
4. **核验与验收**。`@finalize_output` 检查产出结构与盒级核验结果，`@acceptance` 记录判据和例外决策。命中 `escalate` 时，`queen_escalation` 使用盒子声明的 `params.escalation_rules`，默认请求人工判定。此时记录等待原因，收到批准或拒绝后通过 `@decision` 记录决定。
5. **更新状态**。[履约结果处理](fulfillment/outcome.py) 在履约通过后完成子项，并为新就绪的下游子项开单。全部子项完成后，任务才能完成。

## 状态与故障接管

| 层次 | 状态含义 |
|---|---|
| `ExecutionStatus` | `triggered`、`running`、`retrying` 等描述执行进度。路线走完后可进入 `completed`，此时还要核验产出和验收。详见 [执行状态机](../docs/beebox-design.md#44-状态机与交付口径)。 |
| `AcceptanceStatus` | `awaiting_acceptance`、`accepted`、`rejected` 描述验收结论。补偿分支 `compensating_acceptance` 尚未实现。 |
| [履约单状态](persistence/statuses.py) | `pending`、`running`、`waiting_external` 为活动状态。`completed`、`rejected`、`failed`、`cancelled` 为终态。 |

进程中断后，接管方读取原单的过程与结果记录，可复用已经成功的操作产出。如果产出已定案而验收尚未完成，直接读取该次定案对应的结果继续验收，避免再次写入产出。遇到版本不一致的情况，需要先确认版本。
完整的内存事件流和插件轨迹没有写入五张表。可恢复的进度与对外报告以持久化记录为准，详见 [持久化模型](../docs/runtime-persistence-model.md)。

## 查询履约单

- `GET /api/v1/tasks/{task_id}` 获取任务、子项和履约单，定位具体的 `order_id`。
- `GET /api/v1/orders/{order_id}` 查看原始状态、过程记录与结果记录。
- `GET /api/v1/orders/{order_id}/report` 获取控制台使用的聚合报告，包含操作轨迹、产出与验收信息。

提交任务与人工判定见 [统一接入 API](../access/README.md)。

## 本地验证盒内执行和验收

在仓库根目录运行下例。测试夹具无需数据库或外部系统，直接调用执行器和验收器，未经过持久化服务。

```python
from tests.fixtures.sample_box import get_definition, get_beeline
from tests.fixtures.sample_box.runner import RUNNER
from runtime import (
    AcceptanceStatus, BeelineExecutor, ExecutionStatus,
    create_execution_context, evaluate_acceptance,
)

box = get_definition()
route = get_beeline()
context = create_execution_context(
    originator="sample.api",
    intent="handle_sample_request",
    contract_ref=box.result.result_schema,
    release_id=f"{box.id}@v{box.version}",
    beeline_id=route.id,
    beeline_version=route.version,
    runtime_id="runtime_dev",
    instance_id="instance_local",
)
payload = {"sample_id": "example", "kind": "generic", "amount": 10}
context = BeelineExecutor(RUNNER).execute(context, route, payload)
assert context.status == ExecutionStatus.COMPLETED
evaluation = evaluate_acceptance(context, box.result)
assert evaluation.status == AcceptanceStatus.ACCEPTED
```
