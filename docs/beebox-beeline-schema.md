# BeeBox beeline schema

> 本文描述**当前实现**的数据形状，代码真源是 [`core/beeline_models.py`](../core/beeline_models.py) 与 [`core/scaffold.py`](../core/scaffold.py)。
> beeline **住在盒子里**（`boxes/<box>/beeline.py`），与盒子 1:1；盒子在 `definition.py` 里通过
> `task[].beeline_id` + `beeline_version` 引用它。当前实现没有独立 beeline 仓库，也不跨盒共享。

---

## 1. 两份形状：声明用的 `Component` 与运行时的 `Operation`

| 层 | 类 | 文件 | 用途 |
|---|---|---|---|
| 盒子声明 | `Component` / `CompositeComponent` | `core/scaffold.py` | 盒子只写「这一跳/这一段是什么」|
| 装配产物 | `Operation` / `Beeline` | `core/beeline_models.py` | 装配器编译出的可序列化作业路线，运行时与落盘使用 |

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

---

## 2. 顶层结构（`Beeline`）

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

### 2.1 声明层 `Component` 形状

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

---

## 3. 编排关系

beeline 是一张**有向图**——operation 是节点，`next` 是边：

| 编排 | next 怎么写 |
|---|---|
| **顺序** | 1 个 `next` 元素，无 `when` |
| **并发（fan-out）** | 多个 `next` 元素，无 `when` |
| **分支** | 多个 `next` 元素，各自带 `when`（互斥）|
| **汇聚（fan-in）** | 多个 op 的 `next` 指向同一 op |

**当前已注册盒子**的 beeline 均为线性链（无分支、无复合组件）；分支与递归组合由模型与执行器支持，
复合组件的装配与执行细则见 [`component-plugin-model.md`](./component-plugin-model.md) §14。

### 3.1 复合组件（递归）

- 复合组件是一段独立作用域：它有自己的输入/输出与内部入口、末跳。
- `op_id` 在**整棵树**内唯一（运行时执行记录按 `op_id` 平铺索引，撞名会互相覆盖）。
- 每个作用域单独做无环校验；跨作用域的 `next` 由装配期拒绝。
- 复合组件的 `leaves_artifact` / `idempotency` / `timeout_seconds` 由子节点推导：
  - `leaves_artifact`：任一叶子声明了就是；
  - `idempotency`：任一叶子 `forbidden` → `forbidden`；全部 `required` → `required`；否则 `optional`；
  - `timeout_seconds`：父声明的预算不得小于任一子节点的预算（子预算大于父 = 永远不会触发）。

---

## 4. 字段约束

- **模型 `extra="forbid"`**：不认识的字段当场报错。
- **必填字段**：`id` / `version` / `description` / `operations`；`operations` 至少 1 条。
- **op_id 全树唯一**：整棵 beeline 树内不能重复。
- **资源互斥**：每个 `Operation` 必须有 `bee` / `external_system` / `children` 之一；有实现与有子组件互斥。
- **next 引用存在**：每个 `next.op_id` 必须指向树内真实存在的 op。
- **无环**：每个作用域内的 `next` 不能成环（DAG）。
- **input_from 合法**：`external` 或树内真实存在的 `op_id`。
- **idempotency 合法**：`mode` 只能是 `required` / `optional` / `forbidden`；
  `mode=required` 时必填 `key`。
- **timeout 合法**：`timeout_seconds` 必须大于 0，留空表示不限。
- **插件合法**：`plugins[].id` 必须是已登记的插件类型，且允许挂在当前宿主与扩展点上。

### 4.1 两个运行时读取的 op 级声明

| 声明 | runtime 如何使用 |
|---|---|
| `idempotency.mode` | 决定这一跳传输类失败后能否重放：`forbidden` 不许重试；`optional` / `required` 可重试（有上限）。有副作用的 op 必须声明 `forbidden` |
| `leaves_artifact` | 链没走完时决定落 `partially_completed`（现场有残留）还是 `failed`（什么都没留下）|

`idempotency.mode=required` 现有 5 只盒子声明（`learning_math` / `learning_chinese` / `learning_english` / `learning_growth` 用 `key="task_id"`，`shopify_archive` 用 `key="round_id"`），均带 `key`；但跨履约去重台账尚未实现——当前 `required` 只强制声明必须带 `key`，runtime 尚未按 key 跨履约去重。

---

## 5. 入口校验摘要（代码位置）

- `Operation.validate_resource`：资源互斥与必需性、`required` 必须有 `key`。
- `Beeline.validate_graph`：`op_id` 唯一、`next` 与 `input_from` 引用存在、每个作用域无环。
- `core/scaffold.py::assemble`：装配期检查（C1–C12，含形状兼容、判据可达、例外可触发、业务对象标识可得）。
- 运行时入口：`BeelineExecutor` 从入口 op 开始执行；handler 由盒子 `runner.py` 提供，
  runtime 只按 `op.type` 分派，不含业务知识。
