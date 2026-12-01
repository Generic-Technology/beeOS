"""
runtime.store - TaskRun JSONL 持久化 + 查询

设计要点：
- JSONL 追加写（每行一个 task_run 序列化记录）
- 启动时从文件加载全部历史记录（in-memory cache）
- 写时同步落盘（保证持久性）
- 查询接口：list_recent / count_by_status / list_exceptions / aggregate_metrics

Record 形状（精简版，比完整 TaskRun 小）：
  task_run_id, box_id, beeline_id, status, acceptance_status,
  started_at, finished_at, op_count, exception_count, duration_ms,
  observed（本次实测到的判据原值）, error_kind（中止归因）,
  artifact（**产出本体**）, artifact_truncated（产出是否因超限被截断）

为什么要 observed：盒子在 definition.metrics 里声明了指标目标，
但目标不是事实。事实得从每次履约的实测值里聚合出来，而实测值原先只活在
当次请求的响应体里——请求一关就没了，声明就永远只是声明。
落盘这一份，盒子才能在任意时刻回答「我最近跑得怎么样」。

为什么要 artifact：产出以前也只活在当次响应体里。理由写的是「体积大且
能从重放得到」，但**「能重放得到」对 LLM 腿是错的**——那两只盒子都调
complete_json 带采样，重放出来的是另一个产出。落盘这一份，产出才可引用、
可对账、可追溯。体积大的那半仍然成立，所以设 ARTIFACT_MAX_BYTES 上限，
超了**显式标 truncated**，不静默丢。
"""

from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from runtime.models import TaskRun, TaskRunStatus, AcceptanceStatus

# 单条产出落盘上限。nodes / edges 的图能到几百 KB，而 task run 记录是
# JSONL 追加写、每次启动全量载入内存——不设上限的话看板会随产出图变大
# 一起变慢。超限不是静默丢，是 artifact_truncated=true + 一份说明。
ARTIFACT_MAX_BYTES = 256 * 1024


def _plugin_trace(task_run) -> list[dict[str, Any]]:
    """插件的执行事实（**平铺**，每条带 op_id）

    **为什么平铺、不内嵌在 op_trace 的每一项下面**：
    **准入闸拦下的那一跳压根没有 op 记录**——
    op 记录是在重试循环里创建的，而 per_call 的准入闸跑在循环**外面**。
    内嵌的形状会把最要紧的那条事实（「闸说不行」）
    连同那一跳一起丢掉——**恰恰是闸干活的证据没了**。

    平铺不丢事实，而「哪一跳上跑的」由 `op_id` 说清 ✓
    （`op_id` 为 null = 盒级插件，它不属于任何一跳）。
    """
    return [
        {
            "id": fact.id,
            "extension_point": fact.extension_point,
            "granularity": fact.granularity,
            "status": fact.status,
            "calls": fact.calls,
            "error": fact.error or "",
            "error_kind": fact.error_kind or "",
            "op_id": fact.op_id,
        }
        for fact in getattr(task_run, "plugin_trace", []) or []
    ]


def task_run_to_record(
    task_run: TaskRun,
    box_id: str,
    acceptance_status: Optional[str] = None,
    rejection_class: Optional[str] = None,
    observed: Optional[dict[str, Any]] = None,
    acceptance_detail: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """TaskRun → 精简持久化 record"""
    duration_ms = 0
    if task_run.identity.started_at and task_run.identity.finished_at:
        duration_ms = int((task_run.identity.finished_at - task_run.identity.started_at).total_seconds() * 1000)

    exception_count = sum(
        1 for e in task_run.event_log.entries
        if e.event == "op_finish" and (e.detail or {}).get("status") == "failed"
    )

    # 规则介入记录：哪些环节没走模型必须事后可查。
    # 原字段叫 degradation —— 降级删掉后它已经不指降级了，改名免得误导。
    # 现在的两种情况：捕获盒恒为 None（只有 LLM 一条腿）；
    # 设计盒可能带 note（business_goal 取规则版、id 重编号）。
    rule_applied = None
    if task_run.result:
        note = task_run.result.get("_extractor_note") or ""
        if note:
            rule_applied = {"note": note}

    # **产出本体落盘**（以前不落盘）。
    #
    # 当初不落的理由是「体积大且能从重放得到」——**后半句对 LLM 腿是错的**：
    # receipt_capture_box / requirement_capture_box 都调 complete_json 带采样，
    # 重放拿到的是**另一个**产出，不是这一个。也就是说不落盘 = 产出永久丢失，
    # 只有 trigger 那一瞬间的 HTTP 响应里存在过。
    #
    # 「体积大」那半句仍然成立（nodes / edges 的图），所以这里设上限：
    # 超了**显式截断并标 artifact_truncated=true**，不做静默丢弃——
    # 静默丢字段和「算了却看不见」是同一族病，读的人无从知道自己拿到的是全的。
    artifact = None
    artifact_truncated = False
    if task_run.result is not None:
        encoded = json.dumps(task_run.result, ensure_ascii=False, default=str)
        if len(encoded) <= ARTIFACT_MAX_BYTES:
            artifact = task_run.result
        else:
            artifact_truncated = True
            artifact = {
                "_truncated": True,
                "_full_bytes": len(encoded),
                "_note": (
                    f"产出 {len(encoded)} 字节，超过上限 {ARTIFACT_MAX_BYTES}，"
                    "这里只保留了元信息——不是产出本身"
                ),
            }

    # 中止归因：整轮跑挂在哪个设施上（llm_call / op_error / 没挂）。
    error_kind = None
    error_reason = ""
    for op in task_run.operations.values():
        if op.status == "failed":
            error_kind = op.error_kind or "op_error"
            error_reason = op.error or ""
            break
    if not error_reason:
        # op 没留下错误，但状态机记了转移原因（例：起点 op 缺失、步数超限）——
        # 那是同样重要的失败信息，不能因为「没有 op 错误」就丢。
        for event in reversed(task_run.event_log.entries):
            if event.event == "status_change":
                error_reason = str((event.detail or {}).get("reason") or "")
                break

    return {
        "task_run_id": task_run.identity.task_run_id,
        "box_id": box_id,
        "beeline_id": task_run.identity.beeline_id,
        "beeline_version": task_run.identity.beeline_version,
        "intent": task_run.identity.intent,
        "originator": task_run.identity.originator,
        # 每个 op 的执行轨迹（按执行顺序）。
        #
        # **以前不落盘**：op_trace 只活在 trigger 那一瞬间的 HTTP 响应里，
        # 请求一关就没了——于是「这只盒子刚才跑了哪几步、哪一步挂了、
        # 挂在什么设施上」这件事，刷新一下页面就再也问不出来。
        # 跟产出本体不落盘是同一族病（那边已有注释说明为什么必须落盘）。
        #
        # 只存**事实**（op_id / 状态 / 错误 / 时间），不存 output——
        # output 的体积在产出本体里已经有了，这里再存一份就是抄两份。
        "op_trace": [
            {
                "op_id": rec.op_id,
                "status": rec.status,
                "error": rec.error or "",
                "error_kind": rec.error_kind or "",
                "started_at": rec.started_at.isoformat() if rec.started_at else None,
                "finished_at": rec.finished_at.isoformat() if rec.finished_at else None,
            }
            for rec in task_run.operations.values()
        ],
        # **插件的执行事实**（平铺，每条带 op_id；op_id 为 null = 盒级）。
        #
        # 为什么不平铺在 op_trace 的每一项里：见 _plugin_trace 的说明——
        # **准入闸拦下的那一跳没有 op 记录**，内嵌会把它一起丢掉。
        "plugin_trace": _plugin_trace(task_run),
        # 业务对象标识：归档按它把履约归到工作单元（需求 / 运维任务）。
        # 索引字段——它在 payload 里刨不出来，所以必须是记录的一等公民。
        "subject_ref": task_run.identity.subject_ref,
        # 这条链的标识（哪条链上的一跳）。链的编排方声明，盒子自己不知道。
        "chain_ref": task_run.identity.chain_ref,
        "chain_kind": task_run.identity.chain_kind,
        # 业务对象的种类：只有 ref 不够——需求号和运维事件号可能撞号，
        # 撞了分不出「这条需求的一次运维」和「一个运维事件」。
        "subject_kind": task_run.identity.subject_kind,
        "status": task_run.status.value,
        "acceptance_status": acceptance_status,
        "rejection_class": rejection_class,
        "rule_applied": rule_applied,
        "artifact": artifact,
        "artifact_truncated": artifact_truncated,
        "observed": observed or {},
        # **逐条判据的明细也落盘**（2026-11-01 补）：
        # 以前它只活在 trigger 那一瞬间的 HTTP 响应里 → 历史记录里
        # 查不到「哪条判据没过、实测值是多少」，
        # 看板的验收栏对旧记录是空的（又一处「算了却看不见」）。
        # 人要判「这次要不要放行」的时候，更需要它。
        "acceptance_detail": acceptance_detail or [],
        # **在等什么**：停在 waiting_external 时，这里是「等谁判、等什么、哪条判据没过」。
        # 只有状态没有内容 = 读者只看到「在等」，不知道该干什么。
        "pending_external": task_run.pending_external,
        # **Queen 这次做了什么决策**（设计文档 §3.4.7：决策可追溯、可复盘）。
        # 有值时，读者能分清「合同说「不交付」」和「queen 判了不用人看」。
        "policy_decision": task_run.policy_decision,
        "error_kind": error_kind,
        "error_reason": error_reason,
        "started_at": task_run.identity.started_at.isoformat() if task_run.identity.started_at else None,
        "finished_at": task_run.identity.finished_at.isoformat() if task_run.identity.finished_at else None,
        "created_at": task_run.identity.created_at.isoformat(),
        "op_count": len(task_run.operations),
        "exception_count": exception_count,
        "duration_ms": duration_ms,
    }


class TaskRunStore:
    """TaskRun JSONL 持久化 + 查询

    用法：
        store = TaskRunStore(path="logs/task_runs.jsonl")
        store.append(task_run, box_id="wms_design_box", acceptance_status="accepted")
        recent = store.list_recent(limit=10)
    """

    def __init__(self, path: str | Path = "logs/task_runs.jsonl") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._cache: list[dict[str, Any]] = []
        #: 读到坏行计数（**不是静默吞掉**）
        self.corrupt_lines = 0
        #: 上次同步时文件的大小/行数（用来判断要不要重读）
        self._loaded_size = 0
        self._loaded_lines = 0
        #: 是不是「视图」（过滤后的内存快照）——视图不做磁盘重读
        self._is_view = False
        self._load()

    def _load(self) -> None:
        """从文件加载（**全量**）

        **原子替换**：先读进新列表，最后一次性换掉 `self._cache`。
        读的过程中别的线程看到的仍是**旧的完整列表**——
        边读边 clear 的话，会有人读到半成品（看板列表突然空一下）。
        """
        new_cache: list[dict[str, Any]] = []
        corrupt = 0
        loaded_lines = 0
        size = 0
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    loaded_lines += 1
                    try:
                        new_cache.append(json.loads(line))
                    except json.JSONDecodeError:
                        # **坏行要计数，不能静默吞掉**——
                        # 静默吞掉的代价是「少了一条记录，没人知道」。
                        corrupt += 1
                        continue
            try:
                size = self.path.stat().st_size
            except OSError:
                size = 0
        self._cache = new_cache
        self.corrupt_lines = corrupt
        self._loaded_size = size
        self._loaded_lines = loaded_lines

    def refresh(self) -> int:
        """把外部写入的记录同步进内存（**返回新增条数**）

        **为什么需要它**（2026-10-30 调研实测）：
        store 在**构造时**全量载入一次，之后只读内存缓存。
        于是：
        - 看板服务常驻 → 它的缓存停在启动那一刻，
          别的进程（链脚本）新写的记录它**看不见**；
        - 反过来，web 侧 `get_run` 找不到链脚本写的上游 run
          → 报「上游履约找不到」这种**假失败**。

        **症状看起来像「同步没成功」**，其实只是进程缓存过期。
        （这条已踩过一次：改了 jsonl 不重启服务 → 看板还是旧的。）

        **怎么判要不要重读**：看文件大小有没有变。
        变了就重读——这个文件是「一次追加一行」的形态，
        全量重读代价可以接受（几千行以内毫秒级）。
        """
        # **视图是快照，不做磁盘重读**——
        # 视图装的是「过滤后的子集」，重读会把全量数据灌回去，
        # 过滤就失效了（看板会显示未注册盒子的历史记录）。
        if getattr(self, "_is_view", False):
            return 0
        try:
            size = self.path.stat().st_size
        except OSError:
            return 0
        if size == self._loaded_size:
            return 0
        before = len(self._cache)
        self._load()
        return len(self._cache) - before

    def append(
        self,
        task_run: TaskRun,
        box_id: str,
        acceptance_status: Optional[str] = None,
        rejection_class: Optional[str] = None,
        observed: Optional[dict[str, Any]] = None,
        acceptance_detail: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """追加一条 task run 记录（同步落盘）"""
        record = task_run_to_record(
            task_run, box_id, acceptance_status, rejection_class, observed,
            acceptance_detail,
        )
        self._cache.append(record)
        # **一次 write 写完整行 + flush + fsync**：
        # - 一次 write：避免分多次 write 时并发写把行交错（JSONL 损坏）
        # - flush + fsync：模块头承诺「写时同步落盘（保证持久性）」，
        #   光 close() 只是交给页缓存，断电就丢最近若干条——
        #   **承诺必须兑现**，否则维护者会误判可靠性。
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        try:
            self._loaded_size = self.path.stat().st_size
        except OSError:
            pass
        return record

    def list_recent(self, limit: int = 20, box_id: Optional[str] = None) -> list[dict[str, Any]]:
        """最近的 task run（倒序）

        **先 refresh**：别的进程写的记录要看得见（见 refresh 的说明）。
        """
        self.refresh()
        records = self._cache
        if box_id is not None:
            records = [r for r in records if r["box_id"] == box_id]
        # 按 created_at 倒序
        return sorted(records, key=lambda r: r["created_at"], reverse=True)[:limit]

    def get_run(self, task_run_id: str) -> Optional[dict[str, Any]]:
        """按 task_run_id 取这次履约的**当前**记录（含产出本体）

        找不到返回 None —— 调用方据此回 404。
        这是「引用一次产出」的最小单位：拿到 run_id 就能把当时的产出、
        判据实测值、中止归因一并取回来，不必重放（LLM 腿重放也不等于原来那次）。

        **取最新那条**（2026-11-01 改）：store 是**只追加**的日志，
        同一个 task_run_id 可能有多条记录——
        典型的是「停在等判定」之后，人给了判定又追加一条终态。
        追加式日志里「最新」才是「当前状态」；
        取第一条的话，被人判完的那次履约还是一副「在等」的样子。
        """
        self.refresh()
        found = None
        for r in self._cache:
            if r.get("task_run_id") == task_run_id:
                found = r
        return found

    def append_record(self, record: dict[str, Any]) -> dict[str, Any]:
        """追加一条**已经是 record 形状**的记录（同步落盘）

        **什么时候用**：同一次履约的状态被更新了（人被判定 → 追加终态）。
        store 是只追加的审计日志，所以更新 = 追加一条新的，
        旧的那条留在日志里当历史（当时在等什么，那也是事实）。

        **落盘方式跟 `append` 完全一致**：一次 write 写完整行 + flush + fsync。
        """
        self._cache.append(record)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        try:
            self._loaded_size = self.path.stat().st_size
        except OSError:
            pass
        return record

    def list_by_subject(
        self,
        subject_ref: str,
        limit: int = 200,
        *,
        box_id: Optional[str] = None,
        accepted_only: bool = False,
        subject_kind: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """某个业务对象关联的所有履约（倒序）

        归档按「工作单元」分组变化时用这个：一个需求集（set_id），
        一路串起设计、开发、测试、分析那几次履约。

        `accepted_only=True` 是归档写回的门槛：**只有验过的才进档案**。
        不验就写回去，等于把「说过的东西」当成「事实」记下来——
        档案是下一个需求的地面，地面上的错会一路传下去。

        `subject_kind` 用来把「同号不同类」分开：ops 盒子的运维事件号
        和其它盒子的需求号可能撞上，只按 ref 过滤会把两类记录混在一起。
        不传 = 不按种类过滤（老记录没有这个字段时也走这条路）。
        """
        records = [
            r for r in self._cache
            if r.get("subject_ref") == subject_ref
        ]
        if subject_kind is not None:
            records = [r for r in records if r.get("subject_kind") == subject_kind]
        if box_id is not None:
            records = [r for r in records if r["box_id"] == box_id]
        if accepted_only:
            records = [r for r in records if r.get("acceptance_status") == "accepted"]
        return sorted(records, key=lambda r: r["created_at"], reverse=True)[:limit]

    def list_artifacts(
        self,
        box_id: str,
        limit: int = 20,
        *,
        accepted_only: bool = False,
    ) -> list[dict[str, Any]]:
        """某只盒子产出过的产物（倒序）

        **只收录真正产出东西的那次**：failed 的轮次没有产出，accepted/rejected
        才有产出可读——rejected 的产出照样能读，判它不通过和读它产出了什么
        是两件事，要看「为什么被判红」就不能把 rejected 过滤掉。

        形状是「产出 + 出自哪一次」两层：产出本体给人/程序用，
        run_id / 时间戳 / 判据结论给它可追溯性。没有后面那层，
        一份孤立的产出没法回答「这是什么时候、哪一次跑出来的」。
        """
        rows = [
            r
            for r in self._cache
            if r["box_id"] == box_id and r.get("artifact") is not None
            and (not accepted_only or r.get("acceptance_status") == "accepted")
        ]
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return rows[:limit]

    def count_by_status(self) -> dict[str, int]:
        """按 status 统计"""
        return dict(Counter(r["status"] for r in self._cache))

    def count_by_acceptance(self) -> dict[str, int]:
        """按 acceptance status 统计"""
        return dict(Counter(
            r["acceptance_status"] or "pending"
            for r in self._cache
        ))

    def list_exceptions(self, limit: int = 10) -> list[dict[str, Any]]:
        """含异常的 task run"""
        return sorted(
            [r for r in self._cache if r["exception_count"] > 0 or r["status"] == "failed"],
            key=lambda r: r["created_at"],
            reverse=True,
        )[:limit]

    def aggregate_metrics(self, box_id: Optional[str] = None) -> dict[str, Any]:
        """聚合统计

        Args:
            box_id: 可选，按 box_id 过滤
        """
        records = self._cache
        if box_id is not None:
            records = [r for r in records if r["box_id"] == box_id]

        total = len(records)
        if total == 0:
            return {"total": 0}

        completed = [r for r in records if r["status"] == "completed"]
        failed = [r for r in records if r["status"] == "failed"]
        accepted = [r for r in records if r["acceptance_status"] == "accepted"]
        rejected = [r for r in records if r["acceptance_status"] == "rejected"]

        durations = [r["duration_ms"] for r in completed if r["duration_ms"] > 0]
        avg_duration = sum(durations) / len(durations) if durations else 0

        return {
            "total": total,
            "completed": len(completed),
            "failed": len(failed),
            "accepted": len(accepted),
            "rejected": len(rejected),
            "acceptance_rate": f"{len(accepted) / total * 100:.1f}%" if total > 0 else "0.0%",
            "failure_rate": f"{len(failed) / total * 100:.1f}%" if total > 0 else "0.0%",
            "avg_duration_ms": int(avg_duration),
        }

    def list_boxes(self) -> list[str]:
        """所有出现过的 box_id"""
        return sorted({r["box_id"] for r in self._cache})

    def view(self, box_ids: set[str]) -> "TaskRunStore":
        """只含指定 box 记录的内存视图（不写文件、不影响原 store）

        用于看板只展示已注册盒子——未注册盒子的历史记录保留在 JSONL
        审计日志里，只是不显示。
        """
        # **先把源 store 刷到最新**，再切快照——
        # 否则视图装的是源 store 刷新前的旧数据。
        self.refresh()
        v = TaskRunStore.__new__(TaskRunStore)
        v.path = self.path
        v._cache = [r for r in self._cache if r["box_id"] in box_ids]
        # **视图自己的状态字段也要有**：
        # 它是用 __new__ 造的（不走 __init__），
        # 少一个字段就是一个「读的时候才炸」的暗雷——
        # 实测：refresh 被挪进读路径后，view() 出来的对象
        # 一调 list_recent 就 AttributeError，看板整个请求 500。
        v.corrupt_lines = self.corrupt_lines
        v._loaded_size = self._loaded_size
        v._loaded_lines = self._loaded_lines
        v._is_view = True
        return v