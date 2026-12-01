"""
core.beeline_models - beeline 顶层数据结构

按 [beebox-beeline-schema.md] 定义：
  beeline = 1 类任务的标准作业路线，本质是 1 张有向图
  operation 是节点，next 字段是节点之间的有向边（顺序 / 并发 / 分支）

beeline 独立维护（不归 beeBox definition 管）；
definition 通过 task[].beeline_id + beeline_version 引用。
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from core.plugins import PluginBinding


# ============================================================
# operation 内部资源
# ============================================================


class Bee(BaseModel):
    """operation 调用的 bee"""

    type: str = Field(description="bee 类型标识")
    params: dict[str, Any] = Field(default_factory=dict)


class ExternalSystem(BaseModel):
    """operation 调用的外部系统"""

    id: str = Field(description="外部系统标识")
    interface: str = Field(description="调用的接口 / 方法")


class Idempotency(BaseModel):
    """operation 幂等性配置

    required  —— 重复执行必须产生同结果（**承诺**：runtime 会按 key 去重；
                 但跨履约的去重台账**还没做**，所以这一档现在只是承诺）
    optional  —— 不强制幂等，runtime 允许重试（默认）
    forbidden —— 明确禁止重试（如提交代码、部署、造数据这类有副作用的 op；
                 重放会重复做事）

    **runtime 拿这一档决定要不要整跳重试**（2026-11-01）：
    传输类失败（网络/超时/5xx）会让这一跳重试——
    所以声明必须**逐 op 说真话**：
    有副作用的 op 必须声明 forbidden，否则一次网络抖动就会重放它
    （开发盒会提交出第二个 commit）。
    """

    mode: Literal["required", "optional", "forbidden"]
    key: Optional[str] = Field(default=None, description="幂等键路径（mode=required 时必填）")


# ============================================================
# operation 编排
# ============================================================


class NextRef(BaseModel):
    """operation 的下一跳引用"""

    op_id: str = Field(description="目标 operation 的 op_id")
    when: Optional[str] = Field(default=None, description="条件表达式（无 = 无条件顺序）")


class Operation(BaseModel):
    """beeline 内的单个 operation（节点）"""

    op_id: str = Field(description="operation 在该 beeline 内唯一")
    type: str = Field(description="operation 类型（业务化标识）")
    input_from: str = Field(description="数据来源：external = task 输入；或上一个 op_id")
    input: str = Field(description="input 数据结构引用（schema id）")
    output: str = Field(description="output 数据结构引用（schema id）")
    next: list[NextRef] = Field(default_factory=list)

    idempotency: Optional[Idempotency] = None
    bee: Optional[Bee] = None
    external_system: Optional[ExternalSystem] = None

    #: 这一跳**总共**最多花多久（秒，含它的所有尝试）。
    #:
    #: **它不是「打断」的闸，是「不再开新尝试」的闸**——
    #: 同进程杀不掉已经在跑的线程（§4.6.9）。
    #:
    #: **为什么留在组件字段**：超时要能在**两次尝试之间**止损，
    #: 而重试循环在执行器里；做成插件的话插件只能看到「整跳跑完了」。
    timeout_seconds: Optional[float] = Field(
        default=None,
        gt=0,
        description="这一跳的总时间预算（秒）；留空 = 不限",
    )

    #: 这一跳挂的**插件绑定**（装配器从声明层编译而来）。
    #:
    #: **这里只放可序列化的东西**：类型 id / 作用位置 / 参数 / 实现键。
    #: 实现本体不进这里——它跟 handler 一样走盒子给的表
    #: （`Operation` 要落盘、要导出 JSON 做差分比对）。
    plugins: list[PluginBinding] = Field(default_factory=list)

    #: **子组件**（递归组合，M8）。
    #:
    #: 非空 = 这一节点是**复合组件**（盒内的一段，里面还有节点）。
    #: 空 = 作业组件（一跳，自己有实现）。
    #:
    #: **两个角色结构性地互斥**（模型层就写不出矛盾）：
    #: 有实现（bee / external_system）**且**有子组件 = 不存在 ✓
    #: ——「既是叶子又是容器」在模型层就构造不出来。
    children: list["Operation"] = Field(
        default_factory=list,
        description="子组件（递归）。非空 = 这一节点是复合组件。",
    )

    #: 这一跳**成功之后会不会留下东西**（产物 / 副作用）。
    #:
    #: **为什么要有这个声明**（2026-11-01 实测撞出来的）：
    #: runtime 只知道「哪几跳跑完了」，**不知道哪几跳留下了东西**——
    #: 需求盒的第 1 跳（把句子切碎）也是「成功完成」，
    #: 可它什么都没留下（碎句只在内存里）；
    #: 开发盒的第 2 跳（提交代码）也是「成功完成」，
    #: 可它**留下了一个 commit 和一个分支**。
    #:
    #: 两者在 runtime 眼里一模一样，在读者眼里完全不是一回事：
    #: 后者意味着「现场有残留，要人看（将来的补偿动作处理的就是它）」，
    #: 前者意味着「什么都没发生，就是挂了」。
    #:
    #: **所以这个判断只能由盒子自己做**——它知道哪一跳动了真实世界。
    #: runtime 只负责照着声明判：链没走完 + 有跳留下了东西 → partially_completed，
    #: 否则 → failed。
    leaves_artifact: bool = Field(
        default=False,
        description=(
            "这一跳成功后会留下产物或副作用（提交、部署、落库、造数据…）。"
            "留了东西 → 链没走完时是「部分完成」；没留 → 是「失败」。"
        ),
    )

    @model_validator(mode="after")
    def validate_resource(self) -> "Operation":
        # **「有实现」与「有子组件」互斥**（M8）：
        # 有实现 = 这一跳自己跑；���子组件 = 这一跳是一段，里面跑的是子节点。
        # 两者同时有 = 自相矛盾（「既是叶子又是容器」）——
        # **在模型层就写不出来**，而不是等装配期去发现。
        has_impl = self.bee is not None or self.external_system is not None
        has_children = bool(self.children)
        if has_impl and has_children:
            raise ValueError(
                f"operation '{self.op_id}' 既有实现（bee / external_system）"
                "又有子组件——这两种角色互斥："
                "要么它自己跑，要么它是一段（里面跑子节点）"
            )
        if not has_impl and not has_children:
            raise ValueError(
                f"operation '{self.op_id}' must have at least one of "
                "bee / external_system / children"
            )
        if self.idempotency and self.idempotency.mode == "required" and not self.idempotency.key:
            raise ValueError(
                f"operation '{self.op_id}' has idempotency.mode=required but no key"
            )
        return self


# ============================================================
# beeline 顶层
# ============================================================


class Beeline(BaseModel):
    """beeline 顶层结构

    业务语义：
    - beeline = 1 类任务的标准作业路线（procedure 实现）
    - 通过 id + version 独立维护
    - 1 张有向图（operation 节点 + next 边）
    """

    id: str = Field(description="beeline 唯一标识")
    version: int = Field(description="beeline 版本（递增序列号）")
    description: str

    #: **根节点**（盒这个作用域的节点们）。
    #:
    #: 平的一条链（今天所有盒子）= 根节点就是全部的跳 ✓（形状不变）；
    #: 有复合组件时，复合节点在 `children` 里**递归**放着 ✓
    #: （递归组合 M8：盒子 → 复合组件 → 作业组件）。
    #:
    #: **一份事实**：链的结构只有这一处，
    #: 不另开一个「扁平索引」——那会让同一个结构有两份表示，迟早漂。
    operations: list[Operation] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_graph(self) -> "Beeline":
        # op_id **全树唯一**（M8）：递归之后子链里的 op_id 可能与外层撞，
        # 而 task_run.operations 是个平铺的 dict（按 op_id 索引）——
        # 撞了就有一份记录被覆盖。
        ids = [op.op_id for op in self.all_operations()]
        if len(ids) != len(set(ids)):
            dupes = sorted({i for i in ids if ids.count(i) > 1})
            raise ValueError(f"beeline '{self.id}' has duplicate op_id: {set(dupes)}")

        op_id_set = set(ids)

        # next.op_id 必须指向真实存在的 op
        for op in self.all_operations():
            for nxt in op.next:
                if nxt.op_id not in op_id_set:
                    raise ValueError(
                        f"operation '{op.op_id}' next references unknown op_id '{nxt.op_id}'"
                    )

            # input_from 合法
            if op.input_from != "external" and op.input_from not in op_id_set:
                raise ValueError(
                    f"operation '{op.op_id}' input_from='{op.input_from}' "
                    f"must be 'external' or a real op_id"
                )

        # 无环（DAG 校验：拓扑排序）——**每个作用域各判一次**
        for scope in self.scopes():
            self._check_acyclic(scope)

        return self

    def scopes(self) -> list[list["Operation"]]:
        """**每个作用域**的节点列表（盒是最外层那个作用域）

        复合组件的 children 是**另一个作用域**（它有自己的一跳链）✓
        """
        out = [list(self.operations)]
        for op in self.all_operations():
            if op.children:
                out.append(list(op.children))
        return out

    def all_operations(self) -> list["Operation"]:
        """整棵树的节点（**按深度优先、先序**）

        平的一条链 = 今天所有盒子的形状 ✓（顺序不变）
        """
        out: list[Operation] = []

        def walk(nodes: list[Operation]) -> None:
            for op in nodes:
                out.append(op)
                if op.children:
                    walk(list(op.children))

        walk(list(self.operations))
        return out

    def _check_acyclic(self, scope: list["Operation"]) -> None:
        """检测**一个作用域内**的有向图是否有环（DFS 三色标记）

        **每个作用域各判一次**：子链里的环跟外层的环是两回事，
        而子链的环同样会让运行时撞上「步数上限」。
        """
        WHITE, GRAY, BLACK = 0, 1, 2
        scope_ids = {op.op_id for op in scope}
        color: dict[str, int] = {op.op_id: WHITE for op in scope}

        def dfs(node: str, stack: list[str]) -> None:
            color[node] = GRAY
            stack.append(node)
            op = self.get_operation(node)
            assert op is not None
            for nxt in op.next:
                if nxt.op_id not in scope_ids:
                    # 跨作用域的 next 是**装配期**的错（作用域内判），
                    # 这里不重复判（同一份判定只放一处）。
                    continue
                if color[nxt.op_id] == GRAY:
                    cycle = " -> ".join(stack + [nxt.op_id])
                    raise ValueError(
                        f"beeline '{self.id}' has cycle: {cycle}"
                    )
                if color[nxt.op_id] == WHITE:
                    dfs(nxt.op_id, stack)
            color[node] = BLACK
            stack.pop()

        for op in scope:
            if color[op.op_id] == WHITE:
                dfs(op.op_id, [])

    def get_operation(self, op_id: str) -> Optional[Operation]:
        """按 op_id 查找 operation（**整棵树**找）

        op_id 全树唯一 ✓（上面查过了），所以一次递归就够。
        """
        for op in self.all_operations():
            if op.op_id == op_id:
                return op
        return None

    def get_start_operations(self) -> list[Operation]:
        """返回入口 operation（盒这个作用域里，没有任何 op 指向它的）

        **只看最外层作用域**：子链有自己的入口 ✓
        """
        targeted = {nxt.op_id for op in self.operations for nxt in op.next}
        return [op for op in self.operations if op.op_id not in targeted]


# 自引用（Operation.children: list[Operation]）需要 rebuild 一次
Operation.model_rebuild()
