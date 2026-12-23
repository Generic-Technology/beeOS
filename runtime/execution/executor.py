"""
runtime.execution.executor - 进程内 beeline executor

按 [beebox-design.md §3.4.3 + §3.4.4] 实现：
- 起点 operation（input_from=external）
- 顺序 / 并发 / 分支推进
- when 条件评估
- 终态判断

PoC 2 范围：
- 顺序 + 分支（按 when 评估）
- 并发（fan-out）支持但不实现 fan-in（统一在终态或下一 op）
- 汇聚（fan-in）支持单输入情况
- COMPENSATING 状态下一轮（等反向 op 的设计定下来）

执行流程：
1. create_execution_context → status=triggered
2. executor.execute(execution, beeline, input) → 转移 status=running
3. 找 start op（input_from=external）
4. 循环：
   a. 执行 current_op（mock runner）
   b. 记录 op output
   c. 选 next op（按 when）
   d. 没 next → 退出循环
5. 转移 status=completed
"""

from __future__ import annotations

import copy
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from core.beeline import Beeline, NextRef, Operation
from runtime.support.validation import validate_payload
from runtime.support.llm import LLMError, LLMParseError
from core.beebox import PluginContext
from runtime.execution.context import OperationRecord, ExecutionContext, ExecutionStatus
from runtime.plugins.engine import (
    record_plugin_execution,
    EXTENSION_OP_AFTER,
    EXTENSION_OP_AROUND,
    EXTENSION_OP_BEFORE,
    PluginContractError,
    PluginFailure,
    PluginRejected,
    abort_on_plugin_failure,
    call_around_plugins,
    call_plugins,
    merge_patch,
    verdict_problems,
)
from runtime.execution.runner import HandlerRunner


#: 同一个 op 最多试几次（**含**第一次）
#:
#: **为什么是 3**：LLM 客户端自己已经做了 3 次传输级重试
#: （`runtime/support/llm.py` 的指数退避），能走到这里的已经是
#: 「传输层救不回来」的了。再给 2 次**整跳**的机会，是给
#: 「上游刚好在重启」这种长窗口故障留的余量。
#:
#: **上限必须有**：没有上限的重试 = 一条永远跑不完的履约，
#: 而且看板上看它一直停在「重试中」，人也不知道它到底还活着没有。
MAX_OP_ATTEMPTS = 3


def _succeeded_handlers(execution: ExecutionContext) -> list[OperationRecord]:
    """**handler 真的跑成了**的 op（与「这一跳的结论」分开）

    **为什么不能只看 status == "completed"**：
    handler 成功了、但**这一跳被外层拒了**（看门狗说太慢、补丁校验没过）
    → 结论是 `failed`，可 handler 已经写库了 → **现场有残留**。
    只数 completed 的话，那一跳从计数里消失 →
    履约落 `failed` 而不是 `partially_completed` ✗
    （读者以为什么都没留下，而库里已经多了一条）。
    """
    return [r for r in execution.operations.values() if r.handler_succeeded]


class _StepBudget:
    """步数预算（**整棵树**的节点数 × 每次尝试的次数）

    **为什么按整棵树算**：用外层的节点数算，内层的重试会被外层的上限判死
    ——**机制自己把机制掐了**（那条教训）。
    """

    def __init__(self, max_steps: int) -> None:
        self.max_steps = max_steps
        self.count = 0


def _child_deadline(
    parent_deadline: Optional[float],
    own_timeout: Optional[float],
    started_at: float,
) -> Optional[float]:
    """子作用域的截止时刻 = **同一个 deadline 往下传**

    | 规则 | 说明 |
    | --- | --- |
    | 一个截止时刻，一路往下传 | 父传子同一个 deadline（不是「子链自己的预算」） |
    | 子链自己声明的预算只能**更紧** | `child = min(父传下来的, 子链开始时刻 + 子链预算) |

    判据是「距截止时刻还剩多久」，不是「这一段自己花了多久」——
    这样父的预算才是**真约束**，而不是一个跟子链各自计时的数字
    （docs/component-plugin-model.md §14.3.2）。
    """
    own_deadline = started_at + own_timeout if own_timeout is not None else None
    if parent_deadline is None:
        return own_deadline
    if own_deadline is None:
        return parent_deadline
    return min(parent_deadline, own_deadline)


def _end_unfinished(
    execution: ExecutionContext, beeline: Beeline, reason: str,
) -> None:
    """链没走完 → **失败** 还是 **部分完成**？

    **「有东西留在现场」和「什么都没发生」必须分开**（PARTIALLY_COMPLETED）：
    开发盒的第 2 跳提交了代码、第 3 跳构建没过 → 这次履约**留下了东西**
    （一个 commit、一个分支）。只记 failed 的话，读者看到的是「跑挂了」，
    不会想到「仓里还躺着一个提交」——而那正是补偿动作要处理的现场。

    **判据不是「跑完了几跳」，是「哪几跳动了真实世界」**：
    需求盒的第 1 跳（把句子切碎）也是成功完成的，可它什么都没留下；
    开发盒的第 2 跳（提交代码）也是成功完成的，可它留下了一个提交。
    runtime 分不出这两者——**只有盒子知道**（`Operation.leaves_artifact`）。

    所以这里问的是：**有没有哪一跳声明了「我留下了东西」，而且它成功了**。

    **「成功了」按 handler 说，不按这一跳的结论说**——
    handler 跑成了（副作用已经发生），而这一跳后来被外层拒了
    （看门狗说太慢、补丁校验没过）→ 结论是 failed，
    可**现场确实有残留** ✓（见 `_succeeded_handlers`）。
    """
    left = [
        r for r in _succeeded_handlers(execution)
        if _leaves_artifact(beeline, r.op_id)
    ]
    if left:
        execution.transition_to(
            ExecutionStatus.PARTIALLY_COMPLETED,
            reason=(
                f"{reason}；但 {'、'.join(r.op_id for r in left)} "
                "已经留下了东西（现场有残留）"
            ),
        )
    else:
        execution.transition_to(ExecutionStatus.FAILED, reason=reason)


def _leaves_artifact(beeline: Beeline, op_id: str) -> bool:
    """这一跳声明了「成功后会留下东西」吗"""
    op = beeline.get_operation(op_id)
    return bool(op is not None and op.leaves_artifact)


def _any_leaves_artifact(execution: ExecutionContext, beeline: Beeline) -> bool:
    """已经跑完的跳里，有没有哪一跳声明了「留下了东西」

    **判的是声明，不是事实**（与 `_end_unfinished` 同一口径），
    而且按 **handler 跑成了没有**判（不是按这一跳的结论）✓。
    """
    return any(
        _leaves_artifact(beeline, r.op_id) for r in _succeeded_handlers(execution)
    )


def _host_view(op: Operation) -> dict[str, Any]:
    """宿主那一跳的声明（递给 around 插件看的那一份）

    **为什么插件要看得见这个**：它得自己判断「这一跳有没有副作用」——
    「超时了就算失败」这种事，只在**没有副作用**时才成立。
    有副作用时说它「没成」是撒谎（下游重跑 → 副作用做两遍）。

    **只给与判断有关的几项**：不把整份声明倒出去。
    """
    return {
        "op_id": op.op_id,
        "type": op.type,
        "idempotency_mode": op.idempotency.mode if op.idempotency else None,
        "leaves_artifact": op.leaves_artifact,
        "timeout_seconds": op.timeout_seconds,
    }


def _budget_exhausted(deadline: Optional[float]) -> bool:
    """这一跳的时间预算用完了吗

    **用单调钟**（`time.monotonic`）：墙钟会被 NTP 校正跳一下，
    那种跳会让「还剩 3 秒」突然变成「还剩 -2 小时」。
    """
    if deadline is None:
        return False
    return time.monotonic() >= deadline


def _mark_op_failed(
    execution: ExecutionContext,
    op: Operation,
    error: str,
    *,
    error_kind: str = "op_error",
) -> None:
    """把某一跳的记录改成**失败**（并补一条 op_finish）

    **为什么需要**：handler 可能已经成功了（产出都出来了），
    但**这一跳**被外层拒绝了（看门狗说太慢、契约被违反）。
    那时记录若还写着 `completed`，读者看到的轨迹就跟履约的结论对不上：
    「履约说这一跳没成，记录说它成了」。
    """
    record = execution.operations.get(op.op_id)
    if record is None:
        return
    if record.status == "failed":
        return  # 已经记过了
    record.status = "failed"
    record.finished_at = datetime.now(timezone.utc)
    record.error = error
    record.error_kind = error_kind
    execution.event_log.append(
        event="op_finish",
        op_id=op.op_id,
        detail={"status": "failed", "error": error, "error_kind": error_kind},
    )


def _note_budget_exceeded(
    execution: ExecutionContext,
    op: Operation,
    call_started: float,
    deadline: Optional[float],
) -> None:
    """预算被突破、但这一跳**成功了** → 接受产出，但要**看得见**

    **为什么不判失败**：这一跳可能已经产生了副作用（提交、部署、落库）。
    说它「没成」而实际上它成了 → 下游重跑它 → **副作用做两遍**。
    「跑得比说的久」是**要看得见的事实**，不是「没成」的证据。
    """
    if deadline is None:
        return
    elapsed = time.monotonic() - call_started
    if elapsed <= (deadline - call_started):
        return
    execution.event_log.append(
        event="op_budget_exceeded",
        op_id=op.op_id,
        detail={
            "source": "op_budget",
            "budget_seconds": op.timeout_seconds,
            "elapsed_seconds": round(elapsed, 3),
        },
    )


class _OpCallFailed(Exception):
    """这一跳没成——**内部信号**，不是给插件看的

    **为什么需要它**：around 链把执行包起来之后，
    「这一跳失败」不能再用 `return` 表达了——
    `return` 会从 `execute()` 直接出去，把外层的包装绕过去。
    所以失败要**抛出来**，由最外层统一落状态。

    **插件看到的是它**：它的 `str()` 里带着原来的错误消息，
    而 `__cause__` 是原始异常（插件要分类错误时看那个）。
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _classify_error(exc: Exception) -> str:
    """这次失败是哪一类（llm_parse / llm_call / op_error）"""
    if isinstance(exc, LLMParseError):
        return "llm_parse"
    if isinstance(exc, LLMError):
        return "llm_call"
    return "op_error"


def _retryable(op: Operation, error_kind: str, attempts: int) -> bool:
    """这次失败该不该**重试整跳**

    **只有传输类失败才自动重试**（`llm_call`：网络 / 超时 / 5xx）：
    - `llm_parse`（模型不听话）：同一个 prompt 再问一次大概率还是那样
      → 不重试。盒子自己的循环会带着**反馈**重新问，那才有用。
    - `op_error`（盒子逻辑错）：重试修不好逻辑 bug → 不重试。

    **op 自己说了算**：声明了 `idempotency.mode=forbidden` 的 op 不许重试——
    它有副作用，重放会重复做事（开发盒的 `dev_code` 会再提交一个 commit，
    运维盒的部署会再放一次行）。这条声明以前是**摆设**
    （8 条 beeline 一个常量套到底），现在它**决定要不要重试**——
    所以它必须逐 op 说真话。

    **不做跨履约的去重**：`required` 的「重复执行产生同结果」是**盒子自己的承诺**，
    runtime 只管「能不能重试、重试几次、每次都落盘」。
    跨履约的幂等台账（按 key 查历史产出）还没做——
    做了再说，别先把声明写成 runtime 已经保证的样子。
    """
    if error_kind != "llm_call":
        return False
    if op.idempotency is not None and op.idempotency.mode == "forbidden":
        return False
    return attempts < MAX_OP_ATTEMPTS


# 解析 when 条件为可执行函数（极简版）
def _evaluate_when(when: Optional[str], op_output: dict[str, Any]) -> bool:
    """评估 when 条件

    支持：
    - None → True（无条件）
    - "resolution_type == fulfilled" → 等值
    - "resolution_type in [fulfilled, partial_fulfilled]" → in
    - "eta_acceptable == true" → 布尔
    """
    if when is None:
        return True

    cond = when.strip()

    # in [...] 语法
    if " in [" in cond:
        field = cond.split(" in ")[0].strip()
        values_str = cond.split(" in [")[1].rstrip("]")
        values = [v.strip().strip('"').strip("'") for v in values_str.split(",")]
        return op_output.get(field) in values

    # 单等值
    if "==" in cond:
        field, value = cond.split("==", 1)
        field = field.strip()
        value = value.strip()
        # 处理 true/false
        if value == "true":
            value = True
        elif value == "false":
            value = False
        elif value.isdigit():
            value = int(value)
        return op_output.get(field) == value

    raise ValueError(f"unsupported when clause: {when!r}")


def _pick_next(op: Operation, op_output: dict[str, Any]) -> Optional[NextRef]:
    """从 op.next 中选一个 next

    规则：
    - 多个 next 带 when：取第一个 when 匹配的（互斥）
    - 多个 next：取第一个 when=None 的（默认）
    - 单个 next：返回它
    """
    if not op.next:
        return None

    # 第一遍：找带 when 匹配的
    for nxt in op.next:
        if nxt.when is not None:
            if _evaluate_when(nxt.when, op_output):
                return nxt

    # 第二遍：找无条件默认
    for nxt in op.next:
        if nxt.when is None:
            return nxt

    # 没匹配上：返回 None（断路）
    return None


class BeelineExecutor:
    """进程内 beeline executor

    用法：
        # runner 由盒子自己提供（boxes/*/runner.py 里的 RUNNER）
        executor = BeelineExecutor(runner=some_box.RUNNER)
        execution = executor.execute(execution, beeline, input_data)

    runner 是**必填**且必须由调用方（编排层）按 box_id 取。
    内核不兜底一张「什么都认识」的表：以前它兜底过，那张表里塞了
    三只盒子的业务实现，于是内核比任何一只盒子都懂业务，
    加盒子必须改内核。兜底掉的代价是盒子带不走自己的实现。
    """

    def __init__(
        self,
        runner: HandlerRunner,
        plugin_context: Optional[PluginContext] = None,
        schemas: Optional[list[Any]] = None,
        attempt_observer: Optional[Any] = None,
    ) -> None:
        if runner is None:
            raise ValueError(
                "BeelineExecutor requires a runner from the box "
                "(boxes/*/runner.py RUNNER); the kernel no longer "
                "falls back to a shared handler table"
            )
        self.runner = runner
        # **插件上下文（装配时冻结的快照）**——
        # 没有它就等于没有插件：op 上的插件声明不会被调用。
        # 「装配期验过的那份 = 运行时跑的那份」✓
        self.plugin_context = plugin_context
        # **尝试观察者**（可选）：每次 op 尝试开始/收口时回调一次，
        # 由持久化层把「一行一次尝试」的过程记录落盘。
        # 默认 None：不改变既有执行路径与测试。
        self.attempt_observer = attempt_observer
        # 恢复时复用的已成功输出（op_id → output），由 execute(..., resume_outputs=...) 注入
        self._resume_outputs: dict[str, Any] = {}
        # **业务 schema（用来校验补丁合并后的产出）**——
        # 没有它，**有补丁的那一跳就 fail closed**：
        # 补丁是唯一能改产出内容的东西，它合并完必须重新过形状闸，
        # 而形状闸要 schema。判不了就不许把未校验的产出喂给下游 ✓
        # （「判不了就放过」= 坏补丁直达副作用那一跳）。
        self.schemas = list(schemas) if schemas is not None else None
        self._schema_by_id = (
            {s.id: s for s in self.schemas} if self.schemas is not None else {}
        )

    def _missing_plugin_context(self, op: Operation) -> bool:
        """这一跳声明了插件，却没有插件上下文 → **闸不会跑** → fail closed

        **为什么必须这样**：声明了准入闸却因为「没给上下文」而悄悄跳过，
        那是最坏的一种——链看起来是通的，而**守着它的那道闸一次都没跑过**
        （总稿 I14「能挂上去 ≠ 会被调用」的运行时版本）。
        """
        return bool(op.plugins) and self.plugin_context is None

    def _run_op_hooks(
        self,
        execution: ExecutionContext,
        op: Operation,
        point_id: str,
        view: dict[str, Any],
        *,
        granularity: str,
    ) -> list[Any]:
        """执行挂在某个 op 上的钩子插件

        **粒度对不上就不调**——钩子自己声明了它是 `per_call` 还是 `per_attempt` ✓
        （重试几次都只跑一遍 vs 每试一次都跑 ✓）。

        **verdict 类钩子有问题 = 拒绝** → 抛 `PluginRejected`，
        由调用方决定这一跳还跑不跑（准入拒绝 → 整跳中止 ✓）。
        """
        if self.plugin_context is None:
            return []
        point = self.plugin_context.extension_points.get(point_id)
        if point is None or point.granularity != granularity:
            return []
        bindings = [b for b in op.plugins if b.extension_point == point_id]
        if not bindings:
            return []
        try:
            results = call_plugins(
                self.plugin_context,
                bindings,
                extension_point=point_id,
                source=view,
            )
        except PluginFailure as failure:
            # **插件自己坏了** → 留痕（reader 要能分开「闸说不行」与「闸崩了」）
            for b in bindings:
                record_plugin_execution(
                    execution,
                    plugin_id=b.id,
                    extension_point=point_id,
                    granularity=point.granularity,
                    status="failed",
                    error=str(failure.cause),
                    error_kind="plugin_error",
                    op_id=op.op_id,
                )
            raise
        if point.return_contract == "verdict":
            problems = verdict_problems(results)
            if problems:
                # **闸说不行**（不是闸崩了）→ 留痕，状态 rejected
                for b in bindings:
                    record_plugin_execution(
                        execution,
                        plugin_id=b.id,
                        extension_point=point_id,
                        granularity=point.granularity,
                        status="rejected",
                        error="；".join(problems),
                        op_id=op.op_id,
                    )
                raise PluginRejected("；".join(problems))
        for b in bindings:
            record_plugin_execution(
                execution,
                plugin_id=b.id,
                extension_point=point_id,
                granularity=point.granularity,
                status="completed",
                op_id=op.op_id,
            )
        return results

    def _run_around(
        self,
        execution: ExecutionContext,
        op: Operation,
        source: dict[str, Any],
        execute: Callable[[], Any],
    ) -> Any:
        """把这一跳的执行包在 around 插件链里

        **没有 around 插件时**，直接执行——
        「没挂插件」不该让这一跳多走一层（那会让 op_trace 变样）。

        **包住的是整次调用**（含它内部的所有尝试）：
        包裹层看到的是「这一跳总共跑了多久」，不是「一次尝试多久」。

        **视图里的 `observe`**：包裹层用它把观测记进事件流
        （它不许改产出、不许改状态 → 观测总得有条回去的路）。
        """
        if self.plugin_context is None:
            return execute()
        bindings = [
            b for b in op.plugins if b.extension_point == EXTENSION_OP_AROUND
        ]
        if not bindings:
            return execute()

        def observe(event: str, detail: dict[str, Any]) -> None:
            """包裹层记一条观测（**只加事实，不改产出、不改状态**）

            **深拷贝**：观测记下之后，插件还能改它自己那份
            （浅拷贝的话，插件改一下列表，已记的事件也跟着变
            → **记录被追改了** → 「算过了却没见过证据」）。
            """
            execution.event_log.append(
                event=event,
                op_id=op.op_id,
                detail=copy.deepcopy(dict(detail or {})),
            )

        point = self.plugin_context.extension_points.get(EXTENSION_OP_AROUND)
        granularity = point.granularity if point else "per_call"
        try:
            result = call_around_plugins(
                self.plugin_context,
                bindings,
                extension_point=EXTENSION_OP_AROUND,
                source={**source, "op": _host_view(op), "observe": observe},
                execute=execute,
            )
        except PluginFailure as failure:
            # **包裹层坏了**（契约违反：改了产出 / 没调 call / 调了两次 / 把失败变成成功）
            for b in bindings:
                record_plugin_execution(
                    execution,
                    plugin_id=b.id,
                    extension_point=EXTENSION_OP_AROUND,
                    granularity=granularity,
                    status="failed",
                    error=str(failure.cause),
                    error_kind="plugin_error",
                    op_id=op.op_id,
                )
            raise
        except Exception as exc:
            # **包裹层自己抛了异常** → 它在说「这一跳不行」，
            # 那是对执行的**判断**，不是机制故障 → 状态 rejected
            # （跟「准入拒绝」同一族：机制在正常工作）。
            for b in bindings:
                record_plugin_execution(
                    execution,
                    plugin_id=b.id,
                    extension_point=EXTENSION_OP_AROUND,
                    granularity=granularity,
                    status="rejected",
                    error=str(exc),
                    op_id=op.op_id,
                )
            raise
        for b in bindings:
            record_plugin_execution(
                execution,
                plugin_id=b.id,
                extension_point=EXTENSION_OP_AROUND,
                granularity=granularity,
                status="completed",
                op_id=op.op_id,
            )
        return result

    def _apply_patches(
        self,
        op: Operation,
        output: dict[str, Any],
        results: list[Any],
    ) -> dict[str, Any]:
        """把「执行后」钩子返回的补丁合并进产出

        **只许往 list 尾部追加**（`runtime/plugins/engine.py::merge_patch` 守着 ✓），
        追加到哪些字段由**插件类型自己声明**（`append_targets` ✓）。

        **合并完必须重新过形状闸，而且要赶在下游之前**——
        补丁是唯一能改产出内容的东西；
        不校验就往下游送，等于让坏数据直达**有副作用的那一跳**。
        盒级形状闸（`runtime/acceptance/finalize.py`）在整条链跑完之后才验，
        那时副作用已经发生了 → 这里必须先验一道 ✓。

        **判不了就 fail closed**：没有 schema 就没法验，
        那就不许把未校验的产出往下游送（这一跳失败）。
        """
        if self.plugin_context is None or not results:
            return output
        bindings = [b for b in op.plugins if b.extension_point == EXTENSION_OP_AFTER]
        merged = output
        patched = False
        for binding, patch in zip(bindings, results):
            if not patch:
                # **插件没要改产出**（返回 None）→ 不合并、不校验。
                # 「results 非空」不等于「有补丁」——
                # 无条件校验会让「什么都没改」也要求 schema，
                # 于是没给 schema 的执行器白白中止 ✗
                continue
            ptype = self.plugin_context.types.get(binding.id)
            allowed = ptype.append_targets if ptype is not None else ()
            try:
                merged = merge_patch(merged, patch, allowed_targets=allowed)
            except PluginContractError as e:
                # **契约违反 = 插件坏了**（不是这一跳的业务问题）
                raise PluginFailure(binding.id, EXTENSION_OP_AFTER, e) from e
            patched = True
        if patched:
            # **只有真的合并了补丁才校验形状** ✓
            self._check_patched_output(op, merged)
        return merged

    def _check_patched_output(self, op: Operation, merged: dict[str, Any]) -> None:
        """补丁合并后的产出**还合不合这一跳声明的形状**

        **不合 = 契约违反**（插件往产出里塞了声明之外的东西）→ 插件失败。
        """
        if self.schemas is None:
            raise PluginFailure(
                "补丁",
                EXTENSION_OP_AFTER,
                RuntimeError(
                    f"op {op.op_id!r} 有补丁要合并，但没有业务 schema 可供校验——"
                    "判不了形状就不能把未校验的产出往下游送（fail closed）"
                ),
            )
        schema = self._schema_by_id.get(op.output)
        if schema is None:
            raise PluginFailure(
                "补丁",
                EXTENSION_OP_AFTER,
                RuntimeError(
                    f"op {op.op_id!r} 声明的产出 schema {op.output!r} 不在 schema 表里"
                    "——补丁合并后的产出没法校验"
                ),
            )
        problems = validate_payload(merged, schema, schemas=self.schemas)
        if problems:
            raise PluginFailure(
                "补丁",
                EXTENSION_OP_AFTER,
                RuntimeError(
                    f"补丁合并后的产出不合 op {op.op_id!r} 声明的形状 "
                    f"{op.output!r}：" + "；".join(problems)
                ),
            )

    def execute(
        self,
        execution: ExecutionContext,
        beeline: Beeline,
        input_data: dict[str, Any],
        *,
        resume_outputs: Optional[dict[str, Any]] = None,
    ) -> ExecutionContext:
        """执行 beeline；`resume_outputs` 给定时复用其中 op 的已成功输出（恢复用）"""
        self._resume_outputs = dict(resume_outputs or {})
        try:
            return self._execute_inner(execution, beeline, input_data)
        finally:
            self._resume_outputs = {}

    def _notify_attempt_started(
        self, op_id: str, input_data: dict[str, Any], started_at: datetime,
    ) -> None:
        observer = self.attempt_observer
        if observer is not None:
            observer.on_attempt_started(op_id, input_data, started_at)

    def _notify_attempt_finished(
        self,
        op_id: str,
        outcome: str,
        *,
        output: Any = None,
        error_code: Optional[str] = None,
        error_msg: Optional[str] = None,
        finished_at: Optional[datetime] = None,
    ) -> None:
        observer = self.attempt_observer
        if observer is None:
            return
        observer.on_attempt_finished(
            op_id,
            outcome,
            output=output,
            error_code=error_code,
            error_msg=error_msg,
            finished_at=finished_at or datetime.now(timezone.utc),
        )

    def _execute_inner(
        self,
        execution: ExecutionContext,
        beeline: Beeline,
        input_data: dict[str, Any],
    ) -> ExecutionContext:
        """执行 beeline（同步，进程内）

        **递归**：beeline 的根节点是**盒这个作用域**的节点；
        复合节点（`children` 非空）自己是一个**子作用域**，
        执行器递归跑它（docs/component-plugin-model.md §14.4）。

        **状态只由最外层落**（§14.4）：子作用域失败 → 一路往上抛 →
        履约层落一次状态。子作用域自己落状态会跟外层打架
        （内层落完、外层再落一次 → 非法转移）。

        Args:
            execution: 已创建的 execution（status=triggered）
            beeline: 要执行的 beeline
            input_data: task 输入（按 task_schema 形状）

        Returns:
            更新后的 execution（status=running → completed/failed）

        Raises:
            ValueError: beeline 完整性错误
            NotImplementedError: op type 未注册
        """
        # triggered -> running
        execution.transition_to(ExecutionStatus.RUNNING, reason="executor picked up")
        execution.started_at = datetime.now(timezone.utc)
        execution.current_op = None

        # 找起点 op（**最外层作用域**的入口）
        starts = beeline.get_start_operations()
        if not starts:
            execution.transition_to(ExecutionStatus.FAILED, reason="no start operation")
            return execution
        if len(starts) > 1:
            execution.transition_to(ExecutionStatus.FAILED, reason=f"multiple start ops: {[o.op_id for o in starts]}")
            return execution

        # 步数上限按**整棵树的节点数**算：
        # 用外层的节点数算，内层的重试会被外层的上限判死
        # （**机制自己把机制掐了**，那条教训）。
        steps = _StepBudget(
            max_steps=len(beeline.all_operations()) * (MAX_OP_ATTEMPTS + 1)
        )

        try:
            # 盒作用域：跑根节点们
            op_output = self._run_scope(
                execution, beeline, list(beeline.operations), dict(input_data),
                deadline=None, steps=steps,
            )
            # 终态：产出作为 execution result
            execution.result = op_output
            execution.current_op = None

            # running -> completed
            if execution.status == ExecutionStatus.RUNNING:
                execution.transition_to(ExecutionStatus.COMPLETED, reason="beeline finished")

        except PluginFailure as failure:
            # **插件坏了**（契约违反：改了产出 / 没调 call / 调了两次 /
            # 把失败变成成功）→ 按 §4.6.7 中止履约（不降级）。
            abort_on_plugin_failure(
                execution, failure,
                leaves_artifact=_any_leaves_artifact(execution, beeline),
            )
        except _OpCallFailed as e:
            _end_unfinished(execution, beeline, reason=e.reason)
        except Exception as e:
            # ============================================================
            # **兜底：任何异常路径都必须落成一条 failed 记录**
            # ============================================================
            #
            # **为什么需要这段**（2026-10-30 调研实测）：
            # 整条链上还有几处会抛：
            # - `_pick_next` 对不支持的 when 子句 raise ValueError
            # - `op_input = dict(op_output)` —— op 输出不是 dict 就 TypeError
            # - `transition_to` 非法转移
            # 这些异常若冒到调用方，**直接跳过落盘** →
            # **这次履约在看板里根本不存在**。
            #
            # 「失败但查无此事」是最贵的一种故障：连「它挂了」都看不到，
            # 事后无从判断是哪一环、为什么。
            #
            # **这不是降级**：状态照旧是 failed，结论照旧是红。
            # 变的只是「它现在能被查到了」。
            reason = f"履约异常中断（{type(e).__name__}）：{e}"
            rec = None
            current_op = execution.current_op
            if current_op is not None:
                rec = execution.operations.get(current_op)
            if rec is not None and rec.status == "running":
                # 挂在还在跑的那个 op 头上 —— 归因要落到具体环节
                rec.status = "failed"
                rec.finished_at = datetime.now(timezone.utc)
                rec.error = reason
                rec.error_kind = "op_error"
                execution.event_log.append(
                    event="op_finish",
                    op_id=rec.op_id,
                    detail={"status": "failed", "error": reason,
                            "error_kind": "op_error"},
                )
            try:
                _end_unfinished(execution, beeline, reason=reason)
            except Exception:
                # 连状态转移都非法（例：已经 terminal 了）→
                # 强行落状态 + 事件，绝不让记录蒸发
                execution.status = ExecutionStatus.FAILED
                execution.event_log.append(
                    event="status_change", detail={"reason": reason},
                )

        return execution

    # ============================================================
    # 递归执行：一个作用域 = 一条链
    # ============================================================

    def _run_scope(
        self,
        execution: ExecutionContext,
        beeline: Beeline,
        nodes: list[Operation],
        scope_input: dict[str, Any],
        *,
        deadline: Optional[float],
        steps: "_StepBudget",
    ) -> dict[str, Any]:
        """跑**一个作用域**（盒 or 复合组件）——返回末跳的产出

        失败 → **往上抛**（状态只由最外层落）✓
        """
        if not nodes:
            raise _OpCallFailed("作用域里一个节点都没有")
        current = nodes[0]
        node_input = dict(scope_input)
        while current is not None:
            if current.children:
                output = self._run_composite(
                    execution, beeline, current, node_input,
                    deadline=deadline, steps=steps,
                )
            else:
                output = self._run_leaf(
                    execution, beeline, current, node_input,
                    deadline=deadline, steps=steps,
                )
            # 选 next
            next_ref = _pick_next(current, output)
            if next_ref is None:
                return output
            next_op = beeline.get_operation(next_ref.op_id)
            if next_op is None:
                raise _OpCallFailed(f"next op '{next_ref.op_id}' not found")
            # 下个节点的 input = 当前节点的 output
            node_input = dict(output)
            current = next_op
        return scope_input

    def _run_leaf(
        self,
        execution: ExecutionContext,
        beeline: Beeline,
        op: Operation,
        op_input: dict[str, Any],
        *,
        deadline: Optional[float],
        steps: "_StepBudget",
    ) -> dict[str, Any]:
        """跑一个**作业组件**（一跳）

        这一段是原来 `execute()` 里那个大闭包的**原样搬家**：
        外面套的 around 链、准入闸、重试循环、收尾钩子，都在。
        """
        if op.op_id in self._resume_outputs:
            # 恢复：这一跳上次已成功，复用它的输出，不再开新尝试
            resumed_output = self._resume_outputs[op.op_id]
            resumed_at = datetime.now(timezone.utc)
            execution.operations[op.op_id] = OperationRecord(
                op_id=op.op_id,
                status="completed",
                started_at=resumed_at,
                finished_at=resumed_at,
                input=op_input,
                output=resumed_output,
                attempts=1,
                handler_succeeded=True,
            )
            execution.event_log.append(
                event="op_start", op_id=op.op_id, detail={"resumed": True}
            )
            execution.event_log.append(
                event="op_finish", op_id=op.op_id,
                detail={"status": "completed", "resumed": True},
            )
            return resumed_output

        # ---- 外层：around 链（包住这一整次调用）----
        call_started = time.monotonic()
        node_deadline = _child_deadline(deadline, op.timeout_seconds, call_started)
        record: Optional[OperationRecord] = None
        settled: set[int] = set()

        def _settle(
            outcome: str,
            *,
            output: Any = None,
            error_code: Optional[str] = None,
            error_msg: Optional[str] = None,
        ) -> None:
            if record is None or id(record) in settled:
                return
            settled.add(id(record))
            self._notify_attempt_finished(
                op.op_id, outcome, output=output, error_code=error_code,
                error_msg=error_msg, finished_at=datetime.now(timezone.utc),
            )

        def execute_call() -> dict[str, Any]:
            """这一跳的真正执行（around 链包住的就是它）"""
            nonlocal record
            # ---- 声明了插件却没有上下文 → fail closed ----
            #
            # **不许悄悄跳过那道闸**：声明了准入闸却因为「没给上下文」
            # 而不跑，链看起来是通的，而守着它的那道闸一次都没执行过。
            if self._missing_plugin_context(op):
                raise _OpCallFailed(
                    f"op '{op.op_id}' 声明了插件，但执行器没有插件上下文"
                    "（装配快照）——声明的闸不会跑，不静默跳过"
                )

            # ---- 执行前（准入）：不通过就别跑 ----
            try:
                self._run_op_hooks(
                    execution,
                    op,
                    EXTENSION_OP_BEFORE,
                    {"input": dict(op_input)},
                    granularity="per_call",
                )
            except PluginFailure:
                # **插件坏了**（崩了 / 契约违反）→ 走插件失败那条路，
                # 不许跟「准入拒绝」混成一条
                raise
            except Exception as e:
                # **准入没过 → 履约中止**（不进重试：
                # 准入拒绝不是「传输失败」，重试它只会再拒一次）
                raise _OpCallFailed(
                    f"op '{op.op_id}' 准入没过：{e}"
                ) from e

            while True:
                # **预算耗尽 → 不再开新尝试**（§4.6.9）
                if _budget_exhausted(node_deadline):
                    raise _OpCallFailed(
                        f"op '{op.op_id}' 的时间预算 "
                        f"{op.timeout_seconds}s 已耗尽，不再开新尝试"
                    )
                steps.count += 1
                if steps.count > steps.max_steps:
                    raise _OpCallFailed("step limit exceeded")

                execution.current_op = op.op_id
                execution.event_log.append(event="op_start", op_id=op.op_id)

                # 记录 op 启动（**重试时沿用上一条记录**，只加 attempts）
                previous = execution.operations.get(op.op_id)
                record = OperationRecord(
                    op_id=op.op_id,
                    status="running",
                    started_at=datetime.now(timezone.utc),
                    input=op_input,
                    attempts=(previous.attempts + 1) if previous is not None else 1,
                )
                execution.operations[op.op_id] = record
                self._notify_attempt_started(op.op_id, op_input, record.started_at)

                try:
                    self._run_op_hooks(
                        execution,
                        op,
                        EXTENSION_OP_BEFORE,
                        {"input": dict(op_input)},
                        granularity="per_attempt",
                    )
                    op_output = self.runner.run(op.type, op_input)
                except PluginFailure:
                    # **插件坏了**（崩了 / 契约违反）→ 走插件失败那条路。
                    # 与 per_call 同一条口径：**不许混进普通 op 失败**
                    # （读者要能分开「闸说不行」与「闸自己坏了」）✓
                    raise
                except Exception as e:
                    record.status = "failed"
                    record.finished_at = datetime.now(timezone.utc)
                    record.error = str(e)
                    # 中止归因：LLM 是基础设施设施，runtime 认得它；盒子据此统计
                    # 自己的调用失败率。判据不是业务知识，所以这层归类不算越界。
                    # **三态归因，别把两件事混成一个**：
                    # - llm_parse：模型答了但格式不对（提示词/约束的问题）
                    # - llm_call：网络/凭证/服务端挂了（基础设施的问题）
                    # - op_error：跟 LLM 无关，盒子的逻辑错了
                    # 混成一个的后果：盒子的 llm_call_failure_rate 指标
                    # 既反映不了网络稳定性，也反映不了模型服从度——
                    # 一个数同时坏在两个方向上。
                    error_kind = _classify_error(e)
                    record.error_kind = error_kind
                    execution.event_log.append(
                        event="op_finish",
                        op_id=op.op_id,
                        detail={"status": "failed", "error": str(e), "error_kind": error_kind},
                    )
                    _settle("failed", error_code=error_kind, error_msg=str(e))

                    # ---- 重试（RETRYING）----
                    #
                    # **重试的是同一条腿、同一个模型、同一份 prompt**——
                    # 不是降级（不换模型/不换数据/不跳过这一跳）。
                    #
                    # 走 RETRYING 再回 RUNNING，是为了让「这次在重试」
                    # 在履约层**看得见**：光在 op 里闷头重试，
                    # 看板上看它一直停在 running，人不知道它是在动还是死了。
                    if _retryable(op, error_kind, record.attempts):
                        # **预算耗尽 → 不再开新尝试**
                        # （预算的意义就在这儿：它止的是「再花一遍时间」）
                        if _budget_exhausted(node_deadline):
                            raise _OpCallFailed(
                                f"op '{op.op_id}' 传输失败"
                                f"（{error_kind}），且时间预算 "
                                f"{op.timeout_seconds}s 已耗尽，"
                                f"不再重试：{e}"
                            ) from e
                        execution.transition_to(
                            ExecutionStatus.RETRYING,
                            reason=(
                                f"op '{op.op_id}' 第 {record.attempts} 次"
                                f"传输失败（{error_kind}），准备重试"
                            ),
                        )
                        execution.event_log.append(
                            event="op_retry",
                            op_id=op.op_id,
                            detail={
                                "attempt": record.attempts + 1,
                                "error_kind": error_kind,
                                "error": str(e),
                                "max_attempts": MAX_OP_ATTEMPTS,
                            },
                        )
                        execution.transition_to(
                            ExecutionStatus.RUNNING,
                            reason=f"retry op '{op.op_id}'",
                        )
                        # **重跑同一个 op，input 不变**
                        continue

                    # ---- 走不下去：失败 / 部分完成 ----
                    raise _OpCallFailed(
                        f"op '{op.op_id}' failed: {e}"
                    ) from e
                break  # 这一跳成功了 → 退出「尝试」循环

            # op 成功
            # **handler 跑成了 —— 这个事实单独记着**
            # （后面这一跳可能被外层拒掉：看门狗说太慢、补丁校验没过。
            #  可 handler 已经动了真实世界 → 现场有残留 ✓）
            record.handler_succeeded = True
            record.status = "completed"
            record.finished_at = datetime.now(timezone.utc)
            record.output = op_output
            execution.event_log.append(
                event="op_finish",
                op_id=op.op_id,
                detail={"status": "completed"},
            )

            # **调用层的「执行后」钩子**（收尾：可以往产出里追加）
            call_patches = self._run_op_hooks(
                execution,
                op,
                EXTENSION_OP_AFTER,
                # **产出原样给插件**（不转 dict）——同上
                {"input": dict(op_input), "output": op_output},
                granularity="per_call",
            )
            op_output = self._apply_patches(op, op_output, call_patches)
            record.output = op_output
            return op_output

        try:
            op_output = self._run_around(
                execution,
                op,
                {"input": dict(op_input)},
                execute_call,
            )
        except PluginFailure as failure:
            # **插件坏了** → 往上抛（状态由最外层落）✓
            _settle("failed", error_code="plugin_error", error_msg=str(failure))
            raise
        except _OpCallFailed as call_failed:
            _settle("failed", error_code="op_failed", error_msg=str(call_failed))
            raise
        except Exception as e:
            # **包裹层自己抛了异常** → 这一跳不行。
            # （不是「插件坏了」：包裹层抛异常是在说「这一跳不行」，
            #  那是**对执行的判断**，不是机制故障。）
            #
            # **但这一跳的记录必须跟着改成失败**——
            # handler 明明成功了、记录却写着 completed，
            # 读者看到的轨迹会跟履约的结论对不上
            # （「哪一跳没成、为什么」必须能从记录里看出来）。
            _mark_op_failed(
                execution, op, str(e), error_kind=_classify_error(e)
            )
            _settle("failed", error_code=_classify_error(e), error_msg=str(e))
            raise _OpCallFailed(
                f"op '{op.op_id}' 的执行外层插件失败：{e}"
            ) from e

        _settle("succeeded", output=op_output)

        # **超预算但成功**：接受产出，但要**看得见**
        #
        # **在 around 链之后判**——包裹层自己花的时间也算这一跳的
        # （它在 `call()` 返回之后还要做事，那段时间是这一跳花的）。
        _note_budget_exceeded(execution, op, call_started, node_deadline)
        return op_output

    def _run_composite(
        self,
        execution: ExecutionContext,
        beeline: Beeline,
        node: Operation,
        node_input: dict[str, Any],
        *,
        deadline: Optional[float],
        steps: "_StepBudget",
    ) -> dict[str, Any]:
        """跑一个**复合组件**（盒内的一段）

        **它自己也有记录**（status / output = 子作用域的产出）✓
        事件流里能看到嵌套：
        `op_start(A) → op_start(B) → op_finish(B) → op_finish(A)` ✓

        **预算是一个截止时刻往下传**（§4.5.1）：
        父传子**同一个 deadline**，子链自己声明的预算只能**更紧**。
        判据是「距截止时刻还剩多久」，不是「这一段自己花了多久」——
        否则父的预算形同虚设（父 10s、两段各 8s → 总耗时能到 16s）。
        """
        if node.op_id in self._resume_outputs:
            # 恢复：整个复合组件上次已成功，复用它的输出，不再重跑其子树
            resumed_output = self._resume_outputs[node.op_id]
            resumed_at = datetime.now(timezone.utc)
            execution.operations[node.op_id] = OperationRecord(
                op_id=node.op_id,
                status="completed",
                started_at=resumed_at,
                finished_at=resumed_at,
                input=node_input,
                output=resumed_output,
                attempts=1,
                handler_succeeded=True,
            )
            execution.event_log.append(
                event="op_start", op_id=node.op_id, detail={"resumed": True}
            )
            execution.event_log.append(
                event="op_finish", op_id=node.op_id,
                detail={"status": "completed", "resumed": True},
            )
            return resumed_output

        call_started = time.monotonic()
        node_deadline = _child_deadline(deadline, node.timeout_seconds, call_started)

        # 复合节点自己的一条记录（与叶子同构）
        record = OperationRecord(
            op_id=node.op_id,
            status="running",
            started_at=datetime.now(timezone.utc),
            input=node_input,
        )
        execution.operations[node.op_id] = record
        execution.event_log.append(event="op_start", op_id=node.op_id)
        self._notify_attempt_started(node.op_id, node_input, record.started_at)

        settled = False

        def _settle(
            outcome: str,
            *,
            output: Any = None,
            error_code: Optional[str] = None,
            error_msg: Optional[str] = None,
        ) -> None:
            nonlocal settled
            if settled:
                return
            settled = True
            self._notify_attempt_finished(
                node.op_id, outcome, output=output, error_code=error_code,
                error_msg=error_msg, finished_at=datetime.now(timezone.utc),
            )

        def execute_call() -> dict[str, Any]:
            """跑子作用域（around 链包住的就是它）"""
            if self._missing_plugin_context(node):
                raise _OpCallFailed(
                    f"复合组件 '{node.op_id}' 声明了插件，但执行器没有插件上下文"
                    "（装配快照）——声明的闸不会跑，不静默跳过"
                )
            try:
                self._run_op_hooks(
                    execution, node, EXTENSION_OP_BEFORE,
                    {"input": dict(node_input)}, granularity="per_call",
                )
            except PluginFailure:
                raise
            except Exception as e:
                raise _OpCallFailed(
                    f"复合组件 '{node.op_id}' 准入没过：{e}"
                ) from e
            # **子作用域**：它的输入 = 父喂给它的东西
            output = self._run_scope(
                execution, beeline, list(node.children), dict(node_input),
                deadline=node_deadline, steps=steps,
            )
            # 收尾钩子（可以往产出里追加）
            call_patches = self._run_op_hooks(
                execution, node, EXTENSION_OP_AFTER,
                {"input": dict(node_input), "output": output},
                granularity="per_call",
            )
            return self._apply_patches(node, output, call_patches)

        try:
            output = self._run_around(
                execution, node, {"input": dict(node_input)}, execute_call,
            )
        except PluginFailure as failure:
            _settle("failed", error_code="plugin_error", error_msg=str(failure))
            raise
        except _OpCallFailed as call_failed:
            # 这一段失败 → 它的记录改成 failed，**再往上抛**
            # （状态只由最外层落：子作用域自己落状态会跟外层打架）
            _mark_op_failed(
                execution, node, "复合组件执行失败", error_kind="op_error"
            )
            _settle("failed", error_code="op_failed", error_msg=str(call_failed))
            raise
        except Exception as e:
            _mark_op_failed(
                execution, node, str(e), error_kind=_classify_error(e)
            )
            _settle("failed", error_code=_classify_error(e), error_msg=str(e))
            raise _OpCallFailed(
                f"复合组件 '{node.op_id}' 的执行外层插件失败：{e}"
            ) from e

        # 这一段跑完了
        record.handler_succeeded = True
        record.status = "completed"
        record.finished_at = datetime.now(timezone.utc)
        record.output = output
        execution.event_log.append(
            event="op_finish", op_id=node.op_id, detail={"status": "completed"},
        )
        _settle("succeeded", output=output)
        _note_budget_exceeded(execution, node, call_started, node_deadline)
        return output
