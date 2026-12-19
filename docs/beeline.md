# beeline - 履约作业路线（procedure 实现）

> beeline 是 1 类任务的标准作业路线，本质是 1 张有向图——节点是 operation，
> `next` 字段是节点之间的有向边（支持顺序 / 并发 / 分支）。

## 与 boxes/ 的关系

- **boxes/** — 业务履约盒子（contract + intent + queen policy + 作业路线）

beeline **住在盒子里**：`boxes/<box>/beeline.py`。

理由不是「整齐」，是事实：beeline 与盒子是 **1:1 且不可分割** 的——
它引用的 schema id 全部来自本盒的 `schemas.py`，每个 op 的 handler
都在本盒的 `runner.py` 里。每只盒子一条 beeline，没有一条被两只盒子
共享，没有一条引用过别的盒子的 schema。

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

## 布局（节选两例）

```
boxes/
  wms_requirement/
    beeline.py               # 需求盒的作业路线（split → extract → build → verify → package）
    definition.py
    runner.py
    schemas.py
  wms_system/
    beeline.py               # WMS System Box 的作业路线（system_intake → probe → packager）
    definition.py
    runner.py
    schemas.py
    baseline/                # 盒子自带的基线资产
```

其余盒子同构：每只一个 `beeline.py`，目录清单见仓库根 README 的盒子表。

## 举例：beeline_wms_requirement_v1 (v1)

需求盒的作业路线——把一段自然语言业务表述变成可机械验证的需求集：

```mermaid
flowchart TB
    Start[split_source_sentences]
    Start --> Extract[extract_requirements]
    Extract --> Build[build_requirement_set]
    Build --> Verify[verify_graph_fidelity]
    Verify --> Package[package_requirement_set]
    Package --> End1[terminal]
```

5 个 operation / 1 个入口 / 1 个终态 / 线性链。

> **当前已注册的盒子，beeline 全是线性链。**
> runtime 支持分支（`next` 带 `when` 条件）与 fan-in，
> 但产品侧暂时没有用到——「声明了分支能力」和「产品真有分支」是两件事，
> 这里只说前者。

## 幂等性策略

| operation | mode | key | 原因 |
|---|---|---|---|
| `split_source_sentences` | optional | — | 未声明跨履约去重；当前允许按重试策略重放 |
| `extract_requirements` | optional | — | LLM 抽取有采样，不能声称重复执行必同结果 |
| `build_requirement_set` | optional | — | 同上 |
| `verify_graph_fidelity` | optional | — | 同上 |
| `package_requirement_set` | optional | — | 同上 |

> `mode=required` 的语义是 runtime 按 key 跨履约去重；去重台账尚未实现。
> 当前有 5 只盒子声明了 `required` 且带 `key`（4 只 learning 盒用 `key="task_id"`，
> `shopify_archive` 用 `key="round_id"`）；`wms_requirement` 仍全部是 `optional`。
> 见 `boxes/wms_requirement/beeline.py` 与 `boxes/learning_math/beeline.py`。

**`forbidden` 的用法**：不可重复的动作（发通知、扣库存）声明成
`mode=forbidden`，而不是 `required`——两者语义不同：
`required` 是「重复执行要幂等」，`forbidden` 是「根本不该执行第二次」。

## 加载

```python
from boxes.wms_requirement import get_beeline

b = get_beeline()                                # beeline_wms_requirement_v1 v1
b.get_operation("extract_requirements")          # 查 operation
b.get_start_operations()                         # 入口 ops
```

## 入口校验

`Beeline` 与 `Operation` 的 model_validator 强制：
- `op_id` 在整棵 beeline 树内唯一（复合组件的子节点也计入）
- `next.op_id` 引用必须真实存在
- `input_from` 必须 `external` 或真实 op_id
- 每 op 至少有 1 个 `bee` / `external_system`，或作为复合组件有 `children`；两者互斥
- 每个作用域独立做有向无环（DAG）校验
- `idempotency.mode=required` 时必须给出 `key`；`timeout_seconds` 若给出必须大于 0

op 还可声明 `plugins`（插件绑定）、`children`（子组件）、`leaves_artifact`（是否留下产物/副作用）与 `timeout_seconds`（整跳预算）。

完整数据形状参考 [`docs/beebox-beeline-schema.md`](../docs/beebox-beeline-schema.md)。