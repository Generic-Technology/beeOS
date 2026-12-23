"""执行上下文、执行状态机及验收结果。持久化和恢复以履约单及过程记录为准。"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


# ============================================================
# 状态机枚举
# ============================================================


#: **Queen 决策词表**（唯一的真源）
#:
#: 只有三个词，**两层共用**（2026-11-01）：
#: - `human_review`：交给人看 → 履约停在 `waiting_external`
#: - `auto_resolve`：自己解决 → 不交付
#: - `observe_only`：只观察
#:
#: **为什么要放在这儿**：以前有三套词各说各话——
#: 盒子说 `escalate_to_human`、runtime 说 `queen.escalate_to_human`、
#: 验收层认 `human_review`。三套词对不上，决策就传不到履约层，
#: **`waiting_external` 一次都没被走到过**。
#:
#: 盒子那套词（`escalate_to_human`）是**盒子的话**，
#: 由 runtime 映射过来（见 runtime/plugins/queen.py 的 BOX_ACTION_TO_DECISION）；
#: runtime 自己这套词是**履约层的话**，两层必须同源。
DECISION_HUMAN_REVIEW = "human_review"
DECISION_AUTO_RESOLVE = "auto_resolve"
DECISION_OBSERVE_ONLY = "observe_only"

#: 全部合法决策（守卫用）
ALL_DECISIONS = (
    DECISION_HUMAN_REVIEW,
    DECISION_AUTO_RESOLVE,
    DECISION_OBSERVE_ONLY,
)


class ExecutionStatus(str, Enum):
    """ExecutionContext 9 状态（履约层）

    全部 9 个都是**真状态**（COMPENSATING 除外——它的前置是反向 op，
    那套设计还没定，见 `docs/beebox-design.md` §3.4.4）：

    - triggered / running / COMPLETED / FAILED：一跳走完或走挂
    - RETRYING：这一跳传输类失败，正在重试（有限次，有记录）
    - PARTIALLY_COMPLETED：链没走完，但**已经有 op 成功产出了东西**
      （东西留在现场——读者要知道「有残留」，不能只看到一个 failed）
    - WAITING_EXTERNAL：等外部给个说法（人的判定、外部系统的回调）
    - REJECTED：合同例外触发，决定不交付
    - COMPENSATING：触发补偿动作（**尚未实现**，等反向 op 的设计定下来）

    **为什么履约层要区分「失败」和「拒绝」**（2026-11-01 实测）：
    线上那条被判红的开发盒，记录里是 `status=completed` +
    `acceptance_status=rejected`——一次**没交付**的履约，
    履约层却写着「跑完了」。判据在验收层，交付却在履约层，
    两层各说各话 → 读者只能自己去猜「跑完了到底是成了还是没成」。
    现在履约层的终态跟验收结果对齐。
    """

    TRIGGERED = "triggered"
    RUNNING = "running"
    RETRYING = "retrying"
    PARTIALLY_COMPLETED = "partially_completed"
    WAITING_EXTERNAL = "waiting_external"
    COMPENSATING = "compensating"  # 等反向 op 的设计定下来（见 docs）
    REJECTED = "rejected"
    COMPLETED = "completed"
    FAILED = "failed"


# 本 PoC 支持的状态转移白名单
ALLOWED_TRANSITIONS: dict[ExecutionStatus, set[ExecutionStatus]] = {
    ExecutionStatus.TRIGGERED: {ExecutionStatus.RUNNING, ExecutionStatus.FAILED},
    ExecutionStatus.RUNNING: {
        ExecutionStatus.COMPLETED,
        ExecutionStatus.FAILED,
        ExecutionStatus.RETRYING,
        ExecutionStatus.WAITING_EXTERNAL,
        ExecutionStatus.PARTIALLY_COMPLETED,
        ExecutionStatus.REJECTED,
    },
    # 重试：回到 running 重跑同一跳；次数耗尽 → failed（或部分完成）
    ExecutionStatus.RETRYING: {
        ExecutionStatus.RUNNING,
        ExecutionStatus.FAILED,
        ExecutionStatus.PARTIALLY_COMPLETED,
    },
    # 等外部：外部给了说法 → 继续跑（running）/ 判通过（completed）/ 判拒绝（rejected）
    ExecutionStatus.WAITING_EXTERNAL: {
        ExecutionStatus.RUNNING,
        ExecutionStatus.COMPLETED,
        ExecutionStatus.REJECTED,
        ExecutionStatus.FAILED,
    },
    ExecutionStatus.PARTIALLY_COMPLETED: set(),  # 终态
    ExecutionStatus.REJECTED: set(),  # 终态
    # COMPLETED → {FAILED, REJECTED}：**验收后的调整**。
    # COMPLETED 是「beeline 走完了」，不是「交付了」——
    # 交付由验收决定。验收判红且无补偿 → 履约层改成 failed；
    # 合同例外 no_deliver → rejected。
    ExecutionStatus.COMPLETED: {
        ExecutionStatus.FAILED,
        ExecutionStatus.REJECTED,
        ExecutionStatus.WAITING_EXTERNAL,
    },
    ExecutionStatus.FAILED: set(),  # 终态
}

#: 终态集合（履约层不再前进）
TERMINAL_STATUSES: frozenset[ExecutionStatus] = frozenset({
    ExecutionStatus.COMPLETED,
    ExecutionStatus.FAILED,
    ExecutionStatus.REJECTED,
    ExecutionStatus.PARTIALLY_COMPLETED,
})


class AcceptanceStatus(str, Enum):
    """Acceptance 4 状态（独立阶段）

    完整支持：
    - AWAITING_ACCEPTANCE：execution COMPLETED 后进入，等验收判定
    - ACCEPTED：业务履约成功
    - REJECTED：业务履约失败（contract 被违反）
    - COMPENSATING_ACCEPTANCE：验收触发补偿（执行反向 op 后回 AWAITING_ACCEPTANCE）
    """

    AWAITING_ACCEPTANCE = "awaiting_acceptance"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    COMPENSATING_ACCEPTANCE = "compensating_acceptance"


class RejectionClass(str, Enum):
    """REJECTED 的失败归因（不改变 4 状态机，只给 rejected 加原因分类）

    为什么需要：rejected 只说明"没过"，不说明"为什么没"。
    业务方看到 rejected 无法判断该补投料、该改需求、还是该找模型 bug。
    归因分四类，边界在"投料之前 / 设计之中 / 规则之间"：

    - EMPTY_INPUT：投料里没有可设计的业务需求，无从设计
      （注意：结构上合法的空集能过第一道闸，在这里被拦）
    - INSUFFICIENT_COVERAGE：有需求，但设计元素没覆盖全
    - CONFLICT：规则之间自相矛盾
    - STRUCTURAL：引用 / 结构 / 指标等其余结构性判据不达标
    """

    EMPTY_INPUT = "empty_input"
    INSUFFICIENT_COVERAGE = "insufficient_coverage"
    CONFLICT = "conflict"
    STRUCTURAL = "structural"


# ============================================================
# Event log（durable）
# ============================================================


class EventLogEntry(BaseModel):
    """execution event log 单条记录"""

    timestamp: datetime
    event: str  # task_triggered / op_start / op_finish / status_change / acceptance_*
    op_id: Optional[str] = None
    detail: Optional[dict[str, Any]] = None


class EventLog(BaseModel):
    """execution 持久化 event log"""

    entries: list[EventLogEntry] = Field(default_factory=list)

    def append(self, event: str, op_id: Optional[str] = None, detail: Optional[dict[str, Any]] = None) -> None:
        self.entries.append(
            EventLogEntry(
                timestamp=datetime.now(timezone.utc),
                event=event,
                op_id=op_id,
                detail=detail or {},
            )
        )


# ============================================================
# Operation 执行记录（durable）
# ============================================================


class OperationRecord(BaseModel):
    """单个 operation 在 execution 内的执行记录"""

    op_id: str
    status: Literal["pending", "running", "completed", "failed", "skipped"] = "pending"
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    input: Optional[dict[str, Any]] = None
    output: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    # 中止归因：error 只说"报了什么错"，error_kind 说"是哪一类设施挂了"。
    # 盒子要统计自己的 llm_call_failure_rate 就靠它——没有它只能去匹配错误字符串，
    # 而字符串匹配是假信号的一种。取值由 runtime 分类，不含业务语义。
    error_kind: Optional[str] = None
    # 第几次尝试（1 = 一次过；>1 = 重试过）。
    #
    # **为什么要有**：重试过的 op 和一次过的 op 不是一回事——
    # 「这一跳传输失败重试了 2 次才成功」和「这一跳顺利跑完」，
    # 对读指标的人是完全不同的两件事。次数记在这里，看板直接能读。
    attempts: int = 1
    # **handler 是不是真的成功执行过**（与 `status` 分开记）。
    #
    # **为什么两个事实要分开**：`status` 说的是**这一跳的结论**
    # （completed / failed）；而「handler 跑成了没有」是**副作用的事实**。
    # 两者会分开：handler 成功了，但**这一跳被外层拒了**
    # （看门狗说太慢、补丁校验没过）→ 结论是 failed，
    # 可 handler 已经写库了 → **现场有残留**。
    #
    # **为什么必须单独留着**：残留判断只数「completed 的跳」的话，
    # 那一跳被改成 failed 就从计数里消失了 →
    # 「已经写库了」这个事实被结论覆盖掉 →
    # 履约落 `failed` 而不是 `partially_completed` ✗
    # （读者以为什么都没留下，而库里已经多了一条）。
    handler_succeeded: bool = False


class AcceptanceEvaluation(BaseModel):
    """Acceptance 判定结果（execution.acceptance 字段）"""

    status: AcceptanceStatus
    evaluated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    passed_rules: list[str] = Field(default_factory=list)
    failed_rules: list[dict[str, Any]] = Field(default_factory=list)
    # 判据里明确「对这次产出用不上」的（如票上没印单价，却要验数量×单价）。
    # 不算失败，所以不挡 ACCEPTED；但也不算通过——看板要把它们单独列出来，
    # 不能混进 passed 让人以为「全都验过了」。
    not_applicable_rules: list[str] = Field(default_factory=list)
    # rejected 归因（ACCEPTED / AWAITING 时为 None）——让看板能说清"为什么没通过"
    rejection_class: Optional[RejectionClass] = None
    exception_action: Optional[str] = None  # no_deliver / rollback / escalate
    queen_decision: Optional[str] = None  # queen 决策（escalate 时）


class Evidence(BaseModel):
    """execution 执行的证据包"""

    event_log: EventLog
    operations: dict[str, OperationRecord]  # 按 op_id 索引
    total_cost: float = 0.0
    total_latency_ms: int = 0


class PluginExecution(BaseModel):
    """一次履约里，某个插件的**执行事实**

    **只记事实，不记产出**：插件返回的补丁 / 裁决结果不进这里——
    那是产出本体的事，在这里再存一份就是两份事实。

    **记的是「类型 id」**（`watchdog`、`queen_escalation`），不是实现键——
    类型 id 跨盒子可比，实现键是盒子内部的细节。

    **`status` 是三态**（不是两态）：

    | status | 什么时候 | 读者要知道的 |
    | --- | --- | --- |
    | `completed` | 插件跑成了 | 它守住了（或只是路过） |
    | `rejected` | 插件/闸**说不行** | 链停在这里是**它**的决定 |
    | `failed` | 插件**自己坏了**（崩了 / 契约违反） | 链停在这里是机制故障 |

    合成一个 `failed` 的话，读的人就得靠猜「是它不让跑，还是它自己坏了」。

    **一跳一个插件一条**：`calls` 记调了几次（`per_attempt` 的插件会调多次），
    同一跳同一插件的多次调用合并成一条，`status` 取**最坏的那次**。
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="插件类型 id（跨盒子可比）")
    extension_point: str = Field(description="作用在哪个钩子上")
    granularity: str = Field(default="per_call", description="per_call / per_attempt")
    status: Literal["completed", "rejected", "failed"] = "completed"
    calls: int = 1
    error: Optional[str] = None
    #: 插件坏在哪一类设施上（`plugin_error`）。
    #: 与 op 级的 `llm_call` / `llm_parse` / `op_error` **不是一类东西**——
    #: 插件是独立的设施类别。
    error_kind: Optional[str] = None
    #: 这一跳的 op_id；**None = 盒级插件**（它不属于任何一跳）。
    op_id: Optional[str] = None


class ExecutionContext(BaseModel):
    """一次执行的进程内状态。恢复时从同一履约单的成功步骤重建。"""

    # 独立执行器可以脱离数据库运行，此时没有履约单，不能另行生成业务编号。
    order_id: str | None = None
    originator: str  # 请求方
    intent: str  # task type
    contract_ref: str  # 引用 result_schema id
    release_id: str  # 绑定的 release
    beeline_id: str
    beeline_version: int
    runtime_id: str
    instance_id: str

    subject_ref: Optional[str] = None
    subject_kind: Optional[str] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    status: ExecutionStatus = ExecutionStatus.TRIGGERED
    current_op: Optional[str] = None
    operations: dict[str, OperationRecord] = Field(default_factory=dict)
    event_log: EventLog = Field(default_factory=EventLog)
    result: Optional[dict[str, Any]] = None
    acceptance: Optional[AcceptanceEvaluation] = None
    # **等外部时，等的是什么**（WAITING_EXTERNAL 期间有值）。
    #
    # 只有状态没有内容 = 读者只看到「在等」，不知道等谁、等什么、
    # 谁能来答。所以「等的对象」必须落进记录：
    # - kind：等的是什么（acceptance_decision = 等人给判定）
    # - question：给人看的问题
    # - failed_rules：为什么需要人判（哪条判据没过）
    # - decidable_by：谁能判（现在只有 human）
    pending_external: Optional[dict[str, Any]] = None
    # **Queen 这次做了什么决策**（可追溯、可复盘）
    #
    # 设计文档 §5.5 要求：「Queen 每次决策都记录到 execution.policy_decision
    # 字段，决策可追溯、可复盘」。
    #
    # 为什么必须落盘：决策会**改变这次履约的走向**
    # （human_review → 停在等判定；auto_resolve → 直接拒）。
    # 不记的话，读者看到「这次没交付」，根本分不清是
    # 「合同说「不交付」」还是「queen 判了不用人看」。
    # 有值 = 有 QueenDecision.to_dict() 的形状：
    # decision / reason / triggered_rule / unusable_rules。
    policy_decision: Optional[dict[str, Any]] = None
    evidence: Evidence = Field(default_factory=lambda: Evidence(
        event_log=EventLog(),
        operations={},
    ))
    # **插件的执行事实**（这一趟履约里哪些插件真的跑了、跑成没跑成）。
    #
    # 为什么单独一份、而不是塞进 operations：
    # 跳级插件在**跳的记录生成之前**就可能被调（准入闸在重试循环外），
    # 那时这一跳的 OperationRecord 还不存在。
    # 执行事实挂在 ExecutionContext 上；PostgreSQL 五张表不记录插件轨迹——
    # 读模型的记录里没有 `plugin_trace` 键（「未记录」不是「没跑」）。
    plugin_trace: list[PluginExecution] = Field(default_factory=list)

    def transition_to(self, new_status: ExecutionStatus, reason: Optional[str] = None) -> None:
        """状态机转移（白名单校验）"""
        allowed = ALLOWED_TRANSITIONS.get(self.status, set())
        if new_status not in allowed:
            raise ValueError(
                f"illegal execution transition: {self.status.value} -> {new_status.value}"
            )
        old_status = self.status
        self.status = new_status
        # 进入 running 时记录 started_at
        if new_status == ExecutionStatus.RUNNING and self.started_at is None:
            self.started_at = datetime.now(timezone.utc)
        # 进入终态时记录 finished_at
        if new_status in TERMINAL_STATUSES:
            self.finished_at = datetime.now(timezone.utc)
        self.event_log.append(
            event="status_change",
            detail={"from": old_status.value, "to": new_status.value, "reason": reason},
        )

    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


def create_execution_context(
    originator: str,
    intent: str,
    contract_ref: str,
    release_id: str,
    beeline_id: str,
    beeline_version: int,
    runtime_id: str,
    instance_id: str,
    subject_ref: Optional[str] = None,
    subject_kind: Optional[str] = None,
    *,
    order_id: str | None = None,
) -> ExecutionContext:
    """工厂函数：创建一个 execution（status=triggered）"""
    return ExecutionContext(
        order_id=order_id,
        originator=originator,
        intent=intent,
        contract_ref=contract_ref,
        release_id=release_id,
        beeline_id=beeline_id,
        beeline_version=beeline_version,
        runtime_id=runtime_id,
        instance_id=instance_id,
        subject_ref=subject_ref,
        subject_kind=subject_kind,
    )
