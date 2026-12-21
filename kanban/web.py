"""
kanban.web - BeeOS HTTP 服务（JSON API 与静态文件）

按 [beebox-design.md §4.2] 实现的运行面板 Web 版。

启动：
  python -m kanban.web --port 8765
  python -m kanban.web --port 8765 --store logs/task_runs.jsonl

构建前端后打开 http://localhost:8765，构建命令见 kanban/README.md。

设计：
- 内置 http.server（无 web 框架依赖）
- 履约控制台与体检台统一由 frontend/ 构建，Python 仅托管构建产物
- API 返回 JSON 数据，前端渲染

URL：
  GET /             → HTML 页面
  GET /workshop     → 只读体检台
  GET /api/workshop → JSON（目录、声明、体检结论、指标与作业路线）
  GET /api/data     → JSON（boxes / status / acceptance / metrics / recent，读 PostgreSQL 五张表）
  GET /api/data?box=...  → JSON（过滤单个 box）
  POST /api/trigger → （旧 JSONL 路径，已废弃）触发 1 次履约
  POST /api/structure → （旧 JSONL 路径，已废弃）自然语言业务表述 → TASK IN 结构化表达
  POST /api/tasks → 受理并执行：单盒直投（box_id + box_task + payload）或
                    拆解任务（items 列表：item_key / pre_item / handoff）
  GET  /api/tasks/{task_id} → 任务 + 子项 + 履约单明细
  POST /api/tasks/{task_id}/advance → 把就绪子项（pre_item 全部通过）开单
  GET  /api/orders/{order_id} → 履约单当前状态（含过程记录与结果记录）
  POST /api/orders/{order_id}/execute → 执行/接管该履约单
  POST /api/orders/{order_id}/decision → 人工判定接回（approve / reject）
  POST /api/tasks/{task_id}/cancel → 取消非终态任务

`GET /api/data`、`GET /api/runs/{id}`、`GET /api/boxes/{id}/artifacts`、
`GET /api/workshop` 的读数来自 PostgreSQL 五张表的只读查询层
（`runtime/persistence/read_model.py` + `kanban/read_model.py`）。

控制台 Composer 的提交改走 `POST /api/tasks`（受理后按返回的 `order_id`
读 `GET /api/runs/{order_id}`），人工判定改走 `POST /api/orders/{order_id}/decision`。

`POST /api/trigger`、`POST /api/structure` 与 `POST /api/runs/{id}/decision`
仍走旧 JSONL 路径，已废弃，保留到清理旧代码时删除。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from kanban.catalog import catalog_health
from kanban.read_model import build_dashboard
from kanban.trigger import (
    BOX_REGISTRY,
    TriggerError,
    box_context,
    box_manifest,
    box_maturity,
    box_meta,
    declared_beeline_components,
    declared_beeline_ops,
    list_task_entries,
    registered_box_ids,
    resolve_text_intake,
    trigger_task,
)
from runtime.resume import ResumeError, ResumeNotFound, resume_waiting_run
from runtime.store import TaskRunStore
from workshop import health_summary, workshop_payload


def _single_text_field(schema) -> str:
    """schema 里唯一的必填标量字段名（自然语言投料口用）

    不写死 "narrative"：字段名归 schema 所有，调用方不该猜。
    """
    if schema is None:
        raise TriggerError("task_schema is not declared in definition.schemas")
    required = [f.name for f in schema.fields if f.required]
    if len(required) != 1:
        raise TriggerError(
            f"text intake expects a schema with exactly one required field, "
            f"got {required or 'none'} in {schema.id!r}"
        )
    return required[0]


# ============================================================
# JSON API 数据生成
# ============================================================


def _task_label(records: list[dict[str, Any]]) -> str:
    """从产出里找一句人读的话——任务列表不能只给一串 id

    产出本体住在记录里（artifact），需求盒的产出带 document.title，
    那是业务方自己写的那句话。拿它当任务的标题，读者扫一眼就知道
    「任务是干什么的」，而不是对着一串 req_set_nl_xxx 发呆。
    """
    for r in records:
        art = r.get("artifact")
        if not isinstance(art, dict):
            continue
        doc = art.get("document")
        title = doc.get("title") if isinstance(doc, dict) else None
        if not title:
            title = art.get("business_goal")
        if title:
            return str(title)
    return ""


def _collect_tasks(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把履约记录按「工作项」归拢成任务（活）

    **任务是工作项，不是一次履约**：同一个需求集在盒子里跳了几轮，
    都属于同一件任务（同一句需求、同一张需求集）。
    所以按 subject_ref 归组，组内每只盒子取**最近一次**。

    没有 subject_ref 的记录**不进任务列表**：它们是「某只盒子跑过什么」，
    不是「哪件任务」。硬归成一个「(无主题)」的假任务，等于凭空造一件
    读者没法核对的任务——那比不列更坏。
    """
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in records:
        ref = r.get("subject_ref")
        if not ref:
            continue
        key = (r.get("subject_kind") or "", str(ref))
        groups.setdefault(key, []).append(r)

    tasks: list[dict[str, Any]] = []
    for (kind, ref), recs in groups.items():
        latest_by_box: dict[str, dict[str, Any]] = {}
        for r in sorted(recs, key=lambda x: x.get("created_at") or ""):
            latest_by_box[r["box_id"]] = r
        boxes = []
        run_counts: dict[str, int] = {}
        for r in recs:
            run_counts[r["box_id"]] = run_counts.get(r["box_id"], 0) + 1
        for bid, r in latest_by_box.items():
            boxes.append({
                "box_id": bid,
                "display_name": (box_meta(bid) or {}).get("display_name") or bid,
                "status": r.get("status"),
                "acceptance_status": r.get("acceptance_status"),
                "at": r.get("created_at"),
                "task_run_id": r.get("task_run_id"),
                # 这件任务里这只盒子一共跑过几次——卡上要写「本任务 N 次」，
                # 而不是这只盒子全局跑了多少次（那是另一件任务的事）。
                "runs": run_counts.get(bid, 1),
            })
        boxes.sort(key=lambda b: b.get("at") or "")
        failed = sum(1 for b in boxes if b.get("status") != "completed")
        tasks.append({
            "ref": ref,
            "kind": kind,
            "label": _task_label(recs),
            "runs": len(recs),
            "boxes": boxes,
            "failed": failed,
            # 任务整体状态 = 组内**每只盒子最近一次**里有没有红的。
            # 不是「有没有失败过」——那会让一次修好的任务永远挂着红。
            "state": "failed" if failed else "done",
            "at": max((r.get("created_at") or "") for r in recs),
        })
    tasks.sort(key=lambda t: t.get("at") or "", reverse=True)
    return tasks


def dashboard_data(
    store: TaskRunStore,
    box_filter: str | None = None,
    task_ref: str | None = None,
) -> dict[str, Any]:
    """生成看板 JSON 数据

    与 CLI render_dashboard 共用同一份数据源（TaskRunStore）。
    只展示已注册盒子（BOX_REGISTRY）——未注册盒子的历史记录留在
    审计日志里，看板不显示。

    `task_ref` = 选中某件任务时的口径：**中间只摆这件任务涉及的盒子，
    右栏只给这件任务的轨迹**。不选时是全量口径。
    """
    store = store.view(registered_box_ids())
    records = store._cache
    if box_filter:
        records = [r for r in records if r["box_id"] == box_filter]

    status_counts = dict(Counter(r["status"] for r in records))
    acc_counts = dict(Counter(r["acceptance_status"] or "pending" for r in records))

    # Recent task runs（按 box 过滤）
    recent_all = store.list_recent(limit=10, box_id=box_filter)

    # Exceptions
    if box_filter:
        exceptions = [
            r for r in store._cache
            if r["box_id"] == box_filter and (r["exception_count"] > 0 or r["status"] == "failed")
        ]
        exceptions = sorted(exceptions, key=lambda r: r["created_at"], reverse=True)[:5]
    else:
        exceptions = store.list_exceptions(limit=5)

    # Boxes（按 filter）
    #
    # **名单来自注册表，不来自运行记录**。以前是 `store.list_boxes()`，
    # 那个函数返回「跑过过的盒子」——于是一只还没跑过的盒子在看板上
    # 根本不存在。清一次 RUNS 就能让整个看板变空：不是「0 次运行」，
    # 是「没有盒子」。前者是诚实的读数，后者是谎报。
    #
    # 看板要回答的问题是「有哪些盒子可以跑」，那由注册表说了算；
    # 「跑得怎么样」才是运行记录的事。
    all_boxes = sorted(registered_box_ids())
    if box_filter:
        boxes = [b for b in all_boxes if b == box_filter]
    else:
        boxes = all_boxes

    # ---- 任务（活）----
    #
    # 左边那栏回答「现在有哪些任务在飞」，中间那栏回答「有哪些盒子可跑」。
    # 两件事不是一回事：盒子的清单在中间已经全画出来了，左边再列一遍
    # 是同一份信息的第二遍——读者要滚动两处才能拼出一个全貌。
    #
    # **单盒视图时，这一栏只列这只盒子参与过的任务**。
    # 盒子页的读者在问「这只盒子干过哪些活儿」，给他一份全平台的清单
    # 是在答非所问——右栏的 op 轨迹早就按同一条原则跟着选中的任务走了。
    #
    # 口径是「**参与过**」：这件任务牵过的盒子里有它（任务里的盒子清单
    # 本来就是按履约记录归出来的，见 _collect_tasks）。
    # 不按「上下游相关」算——跨盒子的产出→消费溯源没有落盘字段，
    # 算不出来的东西不能编成一条关系摆给读者。
    tasks = _collect_tasks(store._cache)
    if box_filter:
        tasks = [
            t for t in tasks
            if any(b["box_id"] == box_filter for b in t["boxes"])
        ]
    # 任务表按过滤后的口径建：URL 里塞一个跟这只盒子无关的 task 参数，
    # 服务端就当**没选**（task_filter=null），前端据此把选中态清掉——
    # 留着它就等于在高亮一件服务端没认下的事。
    task_map = {t["ref"]: t for t in tasks}
    selected_task = task_map.get(task_ref) if task_ref else None

    # Per-box stats（每只 beeBox 的聚合数据，给盒子渲染用）
    # 单盒视图时：只过滤出当前盒；多盒视图时：所有盒
    #
    # 选了某件任务时，中间只摆**这件任务涉及**的盒子——它是「这件任务
    # 走到哪了」的答案，多摆没参与过的盒子只会稀释它。
    box_stats = []
    if box_filter:
        target_boxes = [box_filter]
    elif selected_task:
        target_boxes = [b["box_id"] for b in selected_task["boxes"]
                        if b["box_id"] in all_boxes]
    else:
        target_boxes = all_boxes
    task_box_runs = {b["box_id"]: b for b in (selected_task["boxes"] if selected_task else [])}
    for b in target_boxes:
        b_records = [r for r in store._cache if r["box_id"] == b]
        b_total = len(b_records)
        b_accepted = sum(1 for r in b_records if r["acceptance_status"] == "accepted")
        b_rejected = sum(1 for r in b_records if r["acceptance_status"] == "rejected")
        b_rate = f"{b_accepted / b_total * 100:.1f}%" if b_total > 0 else "0.0%"
        # 额外：最近一次 task_run + 该盒的 beeline / intent
        latest = next(
            (r for r in sorted(b_records, key=lambda x: x["created_at"], reverse=True)),
            None,
        )
        # 这件任务下这只盒子最近一次跑成什么样（选了任务时才给）
        tr = task_box_runs.get(b)
        box_stats.append({
            "box_id": b,
            "meta": box_meta(b),
            "maturity": box_maturity(b),
            "total": b_total,
            "accepted": b_accepted,
            "rejected": b_rejected,
            "acceptance_rate": b_rate,
            "last_run_at": latest["created_at"] if latest else None,
            "last_run_status": latest["acceptance_status"] if latest else None,
            # 「这次跑完了没有」——跟验收结论是**两件事**：
            # 跑完了但判据没过（rejected），跟跑一半挂了（failed），
            # 卡上得能分开说，别都叫「失败」。
            "last_run_state": latest["status"] if latest else None,
            # 最近那次的 run id——「等判定」的按钮要用它
            "last_run_id": latest.get("task_run_id") if latest else None,
            "task_run": ({
                "task_run_id": tr.get("task_run_id"),
                "status": tr.get("status"),
                "acceptance_status": tr.get("acceptance_status"),
                "at": tr.get("at"),
                "runs": tr.get("runs"),
            } if tr else None),
            "task_entries": list_task_entries(b),
            "box_context": box_context(b, b_records),
        })

    # ---- 顶层聚合：排除骨架盒，但**必须说清楚排除了谁** ----
    #
    # 骨架盒的判据是真声明的、腿还没实现，所以它跑出来一定是 REJECTED。
    # 把这些记录算进整体验收率，等于用「本来就不该过」的运行去拉低一个
    # 真信号——看板上会显示「验收率 60%」，读的人以为只只盒子都在跑、
    # 其中四成没过。实际是跑了的那几只里有没过，其余的压根没写。
    #
    # 更要紧的是**不能静默**：把骨架盒的记录悄悄丢掉，聚合数字就变成
    # 「说不清来源的数」了。所以排除名单一起返回，前端照实显示。
    skeleton_boxes = sorted(b for b in all_boxes if box_maturity(b) == "skeleton")
    live_box_ids = [b for b in all_boxes if b not in set(skeleton_boxes)]

    if box_filter:
        # 单盒视图：这只盒子自己就是全部口径，不该拿全局骨架名单去说事。
        # 单盒视图的聚合**要按这只盒子过滤**——不过滤的话，点开一只盒子
        # 看到的「运行数」是全平台的数，跟卡片上显示的对不上。
        excluded: list[str] = []
        metrics_store = store.view({box_filter}) if box_filter in all_boxes else store.view(set())
    else:
        excluded = skeleton_boxes
        # 复用 store 已有的聚合口径（view + aggregate_metrics），
        # 不在这里另写一遍——复制聚合逻辑等于埋一个「两处口径迟早漂」的雷
        metrics_store = store.view(set(live_box_ids))

    # ---- 每只盒子最近一次的 op 轨迹（右侧「操作记录」面板用）----
    #
    # 口径在**服务端**算，不在前端从 recent 里刨：
    # recent 只有 10 条，翻不到每只盒子的最新一次；
    # 「每只盒子最近一次」这个口径在前端再写一遍 = 第二份口径，
    # 迟早跟看板对不上。
    #
    # 轨迹本身来自落盘（runtime/store.py 的 op_trace）。加落盘之前跑的
    # 记录没有轨迹——那就**照实显示「没有轨迹」**，不拿别的数来凑。
    #
    # 选了某件任务时，轨迹取**这件任务里**那次运行：读者在问
    # 「这件任务走到哪了」，给他看另一件任务的轨迹等于答非所问。
    op_trails = []
    for b in target_boxes:
        if selected_task:
            tr = task_box_runs.get(b)
            latest = None
            if tr and tr.get("task_run_id"):
                latest = next(
                    (r for r in store._cache
                     if r.get("task_run_id") == tr["task_run_id"]),
                    None,
                )
        else:
            b_records = [r for r in store._cache if r["box_id"] == b]
            latest = next(
                (r for r in sorted(b_records, key=lambda x: x["created_at"], reverse=True)),
                None,
            )
        if latest is None:
            continue
        ops = latest.get("op_trace") or []
        op_trails.append({
            "box_id": b,
            "display_name": (box_meta(b) or {}).get("display_name") or b,
            "task_run_id": latest.get("task_run_id"),
            "status": latest.get("status"),
            "acceptance_status": latest.get("acceptance_status"),
            "at": latest.get("created_at"),
            "ops": ops,
            # 「这次应该跑几跳」——从盒子的 beeline 声明里读出来，
            # 不从落盘的轨迹里反推（轨迹是**实际跑过什么**，
            # 失败时会比声明短一截）。两者一起给，前端才能说清
            # 「这次跑完了」还是「这次停在第 N 跳」。
            "declared_ops": declared_beeline_ops(b, latest.get("beeline_id")),
            # **组件清单**（声明面）：这一盒子**应该跑哪几块**、
            # 每块的接口契约（吃什么吐什么）、每块**配了**哪些插件。
            # 跟落盘的 `plugin_trace`（执行面：这次跑了哪些）是**两件事**——
            # 两份事实都在，才能对出「配了但没跑」。
            "components": declared_beeline_components(b, latest.get("beeline_id")),
            # **插件的执行事实**（这次真的跑了哪些、跑成没跑成）。
            # 平铺在顶层，每条带 `op_id`（null = 盒级）。
            "plugins": latest.get("plugin_trace") or [],
            # **这次运行有没有插件执行记录**——跟 `has_trace` 同一族纪律：
            # 加落盘之前跑的记录压根没有这个字段。
            # **缺它 ≠ 没跑**：那是「不知道」，不能写成「未调用」。
            "has_plugin_trace": "plugin_trace" in latest,
            # 「这次有没有轨迹」跟「这次跑了几跳」是两件事：
            # 加落盘之前跑的记录压根没有轨迹字段；跑完的记录有轨迹。
            # 前端据此决定**画不画**声明链——没轨迹时画一串灰色
            # 「未执行」等于编造那次运行。
            "has_trace": bool(ops),
            # **本次履约处理的业务对象**（同一份事实，不另算一遍）：
            # 归档按 (subject_kind, subject_ref) 把履约归到工作单元 ✓
            # （「某只盒子跑过什么」不算——它没有归属对象）。
            # 右侧那张卡（主谓宾）里的**宾语**读的就是这两个字段。
            "subject_ref": latest.get("subject_ref"),
            "subject_kind": latest.get("subject_kind"),
        })

    return {
        "box_filter": box_filter,
        "task_filter": selected_task["ref"] if selected_task else None,
        "tasks": tasks,
        "boxes": boxes,
        "box_stats": box_stats,
        "op_trails": op_trails,
        "status_counts": status_counts,
        "acceptance_counts": acc_counts,
        "metrics": metrics_store.aggregate_metrics(),
        # 骨架盒自己的运行记录仍在 recent / exceptions / 各自的 box_stats 里，
        # 只是不参与顶层聚合。名单显式返回，不让人猜。
        "excluded_skeleton_boxes": excluded,
        "recent": recent_all,
        "exceptions": exceptions,
    }


# ============================================================
# HTTP handler
# ============================================================


CONSOLE_DIR = Path(__file__).resolve().parent / "dist"


class KanbanRequestHandler(BaseHTTPRequestHandler):
    """Kanban HTTP handler

    GET /             → HTML page
    GET /api/data     → JSON dashboard data
    GET /console-assets/* → Vite 构建的 JS 和 CSS
    POST /api/tasks   → 受理并执行（单盒直投或 items 拆解）
    """

    # 注入 store 实例（在 main 时设置）
    store: TaskRunStore = None  # type: ignore[assignment]
    # 注入新持久化 runtime 服务（测试或进程启动时设置；空则按环境变量构造）
    runtime_service: Any = None

    def _runtime_service(self):
        service = type(self).runtime_service
        if service is None:
            from kanban.trigger import create_runtime_service

            service = create_runtime_service()
        return service

    def _read_model(self):
        """五张表的只读查询层（与 runtime 服务共用连接串与对象存储）"""
        from runtime.persistence.read_model import RuntimeReadModel

        service = self._runtime_service()
        return RuntimeReadModel(
            service.database, getattr(service, "artifact_store", None)
        )

    def _send_runtime_error(self, exc: Exception) -> None:
        from runtime.persistence.errors import (
            ArtifactStoreError,
            DatabaseUrlMissing,
            IntakeError,
            ItemNotFound,
            OrderLockBusy,
            OrderNotFound,
            StateConflict,
            TaskNotFound,
        )

        if isinstance(exc, (OrderNotFound, TaskNotFound, ItemNotFound)):
            self._send_json(404, {"error": str(exc)})
        elif isinstance(exc, (StateConflict, OrderLockBusy)):
            self._send_json(409, {"error": str(exc)})
        elif isinstance(exc, IntakeError):
            self._send_json(400, {"error": str(exc), "stage": "intake"})
        elif isinstance(exc, DatabaseUrlMissing):
            self._send_json(503, {"error": str(exc)})
        elif isinstance(exc, ArtifactStoreError):
            self._send_json(503, {"error": str(exc)})
        elif isinstance(exc, ValueError):
            self._send_json(400, {"error": str(exc)})
        else:
            self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)

        if parsed.path == "/" or parsed.path == "/index.html":
            self._serve_html("index.html")
        elif parsed.path.startswith("/console-assets/"):
            self._serve_console_asset(parsed.path.removeprefix("/console-assets/"))
        elif parsed.path in ("/workshop", "/workshop/"):
            self._serve_html("workshop.html")
        elif parsed.path == "/api/workshop":
            try:
                payload = workshop_payload(self._read_model())
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, payload)
        elif parsed.path == "/api/data":
            box_filter = (qs.get("box") or [None])[0] or None
            self._serve_json(box_filter, (qs.get("task") or [None])[0] or None)
        elif parsed.path == "/api/boxes":
            # 目录：所有已注册盒子 + 各自的 API 面
            self._send_json(200, {
                "boxes": [
                    box_manifest(b) for b in sorted(registered_box_ids())
                ]
            })
        elif parsed.path.startswith("/api/orders/"):
            from runtime.service import to_jsonable

            order_id = unquote(parsed.path[len("/api/orders/"):])
            try:
                state = self._runtime_service().get_state(order_id)
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, to_jsonable(state))
        elif parsed.path.startswith("/api/tasks/"):
            from runtime.service import to_jsonable

            task_id = unquote(parsed.path[len("/api/tasks/"):])
            try:
                detail = self._runtime_service().get_task_detail(task_id)
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, to_jsonable(detail))
        elif parsed.path.startswith("/api/runs/"):
            # 单次履约的完整记录（含产出本体）——「引用一次产出」的最小单位。
            # 读数来自 PostgreSQL 五张表（一次履约单 = 一条记录，task_run_id 即 order_id）。
            run_id = unquote(parsed.path[len("/api/runs/"):])
            try:
                record = self._read_model().get_run_record(run_id)
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            if record is None:
                self._send_json(404, {
                    "error": f"unknown task_run_id: {run_id!r}",
                })
                return
            self._send_json(200, record)
        elif parsed.path == "/api/boxes/health":
            # 整个目录的体检结论。带声明与指标的体检台数据在 /api/workshop。
            #
            # 为什么接口在看板这边、工作台在另一个目录：
            # 盒子是**看板这一层的资源**（注册表、作业路线、执行器都在这），
            # 工作台只是它的一个视图。视图不该拥有资源。
            self._send_json(200, catalog_health().to_dict())
        elif parsed.path.startswith("/api/boxes/") and \
                parsed.path.endswith("/health"):
            # 单只盒子的体检结论
            bid = unquote(parsed.path[len("/api/boxes/"):-len("/health")])
            health = health_summary(bid)
            if health is None:
                self._send_json(404, {
                    "error": f"unknown box: {bid!r}",
                    "registered": sorted(BOX_REGISTRY),
                })
                return
            self._send_json(200, health)
        elif parsed.path.startswith("/api/boxes/") and \
                parsed.path.endswith("/artifacts"):
            # **产出的读取接口**——盒子作为独立 API 单元的另一半。
            # `GET /api/boxes/{id}` 答的是「它是什么」，这个答「它产出过什么」。
            # 以前后者唯一入口是 `GET /api/data?box=`，那是**看板渲染载荷**
            # （box_stats / op_trails 都只为渲染存在），
            # 程序要用产出只能整个吞下去再刨——渲染接口不能当查询接口用。
            # 这里单独开一个：形状由 result_schema 决定，与渲染无关。
            bid = unquote(parsed.path[len("/api/boxes/"):-len("/artifacts")])
            manifest = box_manifest(bid)
            if not manifest:
                self._send_json(404, {
                    "error": f"unknown box: {bid!r}",
                    "registered": sorted(BOX_REGISTRY),
                })
                return
            limit = _int_param(qs, "limit", 20, maximum=200)
            accepted_only = (qs.get("accepted_only") or [""])[0] == "1"
            try:
                rows = self._read_model().list_artifacts(
                    bid, limit, accepted_only=accepted_only
                )
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, {
                "box_id": bid,
                "result_schema": manifest["produces"]["schema"],
                "fields": manifest["produces"]["fields"],
                "count": len(rows),
                "artifacts": [
                    {
                        "task_run_id": r["task_run_id"],
                        "created_at": r["created_at"],
                        "status": r["status"],
                        "acceptance_status": r["acceptance_status"],
                        "rejection_class": r["rejection_class"],
                        "artifact_truncated": r.get("artifact_truncated", False),
                        "artifact": r["artifact"],
                    }
                    for r in rows
                ],
            })
        elif parsed.path.startswith("/api/boxes/"):
            # 单盒自描述：调用方不读源码就能知道它是什么、怎么调、吐什么
            bid = unquote(parsed.path[len("/api/boxes/"):])
            manifest = box_manifest(bid)
            if not manifest:
                self._send_json(404, {
                    "error": f"unknown box: {bid!r}",
                    "registered": sorted(BOX_REGISTRY),
                })
                return
            self._send_json(200, manifest)
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path not in ("/api/trigger", "/api/structure", "/api/tasks") and not (
            parsed.path.startswith("/api/runs/") and parsed.path.endswith("/decision")
        ) and not (
            parsed.path.startswith("/api/orders/") or parsed.path.startswith("/api/tasks/")
        ):
            self.send_error(404)
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._send_json(400, {"error": "invalid JSON body"})
            return

        if parsed.path == "/api/tasks" and "items" in body:
            # 拆解受理：一次提交多个子项（task_item 图），上游通过后自动推进下游
            required = (
                "biz_source", "biz_type", "biz_id", "task_type",
                "task_name", "task_content", "items",
            )
            missing = [k for k in required if k not in body]
            if missing:
                self._send_json(400, {
                    "error": f"body missing required fields: {missing}",
                    "stage": "intake",
                })
                return
            try:
                from kanban.trigger import trigger_task_plan

                result = trigger_task_plan(
                    biz_source=body.get("biz_source"),
                    biz_type=body.get("biz_type"),
                    biz_id=body.get("biz_id"),
                    task_type=body.get("task_type"),
                    task_name=body.get("task_name"),
                    task_content=body.get("task_content"),
                    items=body.get("items"),
                    execute=bool(body.get("execute", True)),
                    service=self._runtime_service(),
                )
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, result)
            return

        if parsed.path == "/api/tasks":
            required = (
                "biz_source", "biz_type", "biz_id", "task_type",
                "task_name", "task_content", "box_id", "box_task", "payload",
            )
            missing = [k for k in required if k not in body]
            if missing:
                self._send_json(400, {
                    "error": f"body missing required fields: {missing}",
                    "stage": "intake",
                })
                return
            try:
                from kanban.trigger import trigger_task_direct

                result = trigger_task_direct(
                    biz_source=body.get("biz_source"),
                    biz_type=body.get("biz_type"),
                    biz_id=body.get("biz_id"),
                    task_type=body.get("task_type"),
                    task_name=body.get("task_name"),
                    task_content=body.get("task_content"),
                    box_id=body.get("box_id"),
                    box_task=body.get("box_task"),
                    payload=body.get("payload"),
                    item_key=body.get("item_key") or "default",
                    item_type=body.get("item_type"),
                    item_name=body.get("item_name"),
                    item_desc=body.get("item_desc"),
                    expected_result=body.get("expected_result"),
                    beebox_version=body.get("beebox_version"),
                    beeline_version=body.get("beeline_version"),
                    execute=bool(body.get("execute", True)),
                    service=self._runtime_service(),
                )
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, result)
            return

        if parsed.path.startswith("/api/orders/"):
            import runtime.service as runtime_service_module

            rest = parsed.path[len("/api/orders/"):]
            try:
                if rest.endswith("/decision"):
                    order_id = unquote(rest[: -len("/decision")])
                    state = self._runtime_service().decide_order(
                        order_id,
                        str(body.get("decision") or "").strip().lower(),
                        note=str(body.get("note") or ""),
                        decided_by=str(body.get("decided_by") or "human"),
                        result_record_id=body.get("result_record_id"),
                    )
                elif rest.endswith("/execute"):
                    order_id = unquote(rest[: -len("/execute")])
                    state = self._runtime_service().execute_order(order_id)
                else:
                    self.send_error(404)
                    return
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, runtime_service_module.to_jsonable(state))
            return

        if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/advance"):
            from runtime.service import to_jsonable

            task_id = unquote(parsed.path[len("/api/tasks/"): -len("/advance")])
            try:
                detail = self._runtime_service().advance_task(task_id)
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, to_jsonable(detail))
            return

        if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/cancel"):
            from runtime.service import to_jsonable

            task_id = unquote(parsed.path[len("/api/tasks/"): -len("/cancel")])
            try:
                detail = self._runtime_service().cancel_task(
                    task_id,
                    reason=str(body.get("reason") or ""),
                    cancelled_by=str(body.get("cancelled_by") or "human"),
                )
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, to_jsonable(detail))
            return

        if parsed.path.startswith("/api/runs/") and parsed.path.endswith("/decision"):
            # **人在等一次判定时，给他一个能回答的口子**（2026-11-01）
            #
            # 为什么要有这个：queen 的 escalate 决策说「要人看」的时候，
            # 这次履约会停在 `waiting_external`——**停在半路等人**。
            # 没有这个口子，它就永远停着（比直接拒绝还糟：
            # 读者看到一个永远不动的任务）。
            #
            # **判定要留痕**：`approve`（放行）不会把没过的那条判据抹掉——
            # 记录里写清「这条是人工放行的、谁放的、为什么」。
            # 「人放行了」和「判据过了」是两件事。
            task_run_id = parsed.path[len("/api/runs/"):-len("/decision")]
            decision = str(body.get("decision") or "").strip().lower()
            note = str(body.get("note") or "").strip()
            try:
                record = resume_waiting_run(
                    self.store, task_run_id, decision, note,
                    decided_by=str(body.get("decided_by") or "human"),
                )
            except ResumeNotFound as e:
                # **没有这次履约**（404）跟「有，但此刻不接受回答」（409）
                # 是两回事——前者是 id 写错了，后者是时机不对。
                self._send_json(404, {"error": str(e)})
                return
            except ResumeError as e:
                self._send_json(409, {"error": str(e)})
                return
            self._send_json(200, {
                "task_run_id": task_run_id,
                "status": record.get("status"),
                "acceptance_status": record.get("acceptance_status"),
                "human_decision": record.get("human_decision"),
            })
            return

        if parsed.path == "/api/structure":
            # 自然语言业务表述 → 结构化表达
            # 走**盒子的 task**（不再是影子函数）——每一次抽取都产生 TaskRun、
            # 都过 4 条 acceptance、失败有 rejection_class 归因。
            # box_id / task_type 可以显式指定；不给时按「谁吃自然语言」解析。
            # 以前这里是写死某一只具体盒子的——那让看板服务器
            # 知道了某一只盒子的 task 类型，盒子就不再是可插拔单元。
            text = body.get("text")
            if not isinstance(text, str) or not text.strip():
                self._send_json(400, {"error": "body must include text (non-empty string)"})
                return
            try:
                box_id, task_type = resolve_text_intake(
                    body.get("box_id"), body.get("task_type")
                )
                # 投料字段名由 task_schema 决定（目前是 narrative），
                # 不在这里写死——写死就是又一处跨盒硬编码
                task = BOX_REGISTRY[box_id][0]().get_task(task_type)
                schema = BOX_REGISTRY[box_id][0]().get_schema(task.task_schema)
                field = _single_text_field(schema)
                result = trigger_task(
                    box_id, task_type, {field: text}, self.store,
                )
            except TriggerError as e:
                self._send_json(400, {
                    "error": str(e), "stage": "intake", "task_run_created": False,
                })
                return
            except Exception as e:
                self._send_json(500, {"error": f"capture failed: {e}"})
                return

            pkg = result.get("result") or {}
            # **这里原来硬编码着某只盒子的产出字段**。投料路径早就修好了——
            # 按能力解析、不写死 box_id——但响应形状还留着，等于看板服务器
            # 仍然知道某一只盒子的产出长什么样：换个盒子这条路就撒谎。
            #
            # 产出是**盒子自己的契约**（result_schema），调用方能从
            # GET /api/boxes/{id} 查到。这里只给产出本体 + 这次履约的结论。
            self._send_json(200, {
                "task_run_id": result.get("task_run_id"),
                "box_id": box_id,
                "task_type": task_type,
                "status": result.get("status"),
                "acceptance_status": result.get("acceptance_status"),
                "acceptance_detail": result.get("acceptance_detail") or [],
                "rejection_class": result.get("rejection_class"),
                "artifact_view": result.get("artifact_view"),
                "artifact_type": result.get("artifact_type"),
                "op_trace": result.get("op_trace"),
                "payload": pkg,
            })
            return

        box_id = body.get("box_id")
        task_type = body.get("task_type")
        payload = body.get("payload")
        if not box_id or not task_type or not isinstance(payload, dict):
            self._send_json(400, {
                "error": "body must include box_id, task_type, and payload (object)",
            })
            return

        # 盒间接力：{投料字段名: 上游 task_run_id}
        #
        # 以前盒子之间**没有数据通道**——看板上只有箭头，
        # 投料要人手工把上游产出 copy 进下游的 payload。
        # 现在它是一个声明：目标字段必须是 `ref:` 类型，
        # 交接通道按**目标盒自己声明的形状**校验上游产出再接上。
        handoff = body.get("handoff")
        if handoff is not None and not isinstance(handoff, dict):
            self._send_json(400, {
                "error": "handoff must be an object mapping payload field -> upstream task_run_id",
                "stage": "intake",
                "task_run_created": False,
            })
            return

        try:
            result = trigger_task(box_id, task_type, payload, self.store, handoff=handoff)
        except TriggerError as e:
            # TriggerError = 投料被拒（box/task/beeline 未注册，或结构契约没过）。
            # 这些都发生在 create_task_run 之前——本次投料不产生 TaskRun，
            # 看板 / store 里不会留下记录。用 stage 字段让前端能区分归因。
            self._send_json(400, {
                "error": str(e),
                "stage": "intake",
                "task_run_created": False,
            })
            return
        except Exception as e:
            self._send_json(500, {"error": f"fulfillment failed: {e}"})
            return

        self._send_json(200, result)

    def _serve_console_asset(self, name: str) -> None:
        directory = CONSOLE_DIR / "console-assets"
        target = (directory / name).resolve()
        mime = {".js": "text/javascript", ".css": "text/css"}.get(target.suffix)
        if not mime or target.parent != directory or not target.is_file():
            self.send_error(404)
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", f"{mime}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_html(self, filename: str) -> None:
        entry = CONSOLE_DIR / filename
        if not entry.is_file():
            self.send_error(
                503, "BeeOS frontend is not built",
                "Run npm --prefix frontend ci and npm --prefix frontend run build.",
            )
            return
        body = entry.read_bytes()
        self.send_response(200)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_json(self, box_filter: str | None, task_ref: str | None = None) -> None:
        try:
            data = build_dashboard(
                self._read_model(), box_filter=box_filter, task_ref=task_ref
            )
        except Exception as exc:
            self._send_runtime_error(exc)
            return
        self._send_json(200, data)

    def _send_json(self, status: int, obj: Any) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _int_param(
    qs: dict[str, list[str]], name: str, default: int, *, maximum: int = 1000
) -> int:
    """查询串里的整数参数——夹在 [1, maximum] 之间。

    不夹上限的话 `?limit=999999` 会把整份 store 序列化出去；而
    `int()` 直接抛异常会把一个普通的坏参数变成 500。
    """
    raw = (qs.get(name) or [""])[0]
    if not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(1, min(value, maximum))

    def log_message(self, format: str, *args: Any) -> None:
        # 简化日志输出
        print(f"[kanban] {self.address_string()} - {format % args}")


# ============================================================
# Server 启动
# ============================================================


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BeeOS Kanban Web dashboard")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host (default 127.0.0.1, use 0.0.0.0 for external access)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Bind port (default 8765)",
    )
    parser.add_argument(
        "--store",
        default="logs/task_runs.jsonl",
        help="TaskRun JSONL store path",
    )
    args = parser.parse_args(argv)

    store = TaskRunStore(path=args.store)
    KanbanRequestHandler.store = store

    server = ThreadingHTTPServer((args.host, args.port), KanbanRequestHandler)
    print(f"BeeOS Kanban Web running at http://{args.host}:{args.port}")
    print(f"  store: {args.store}")
    print(f"  press Ctrl+C to stop")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down...")
        server.shutdown()
        return 0


if __name__ == "__main__":
    sys.exit(main())
