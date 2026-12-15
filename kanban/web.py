"""
kanban.web - Kanban Web 版（HTML + JSON API + 自动刷新）

按 [beebox-design.md §4.2] 实现的运行面板 Web 版。

启动：
  python -m kanban.web --port 8765
  python -m kanban.web --port 8765 --store logs/task_runs.jsonl

然后浏览器打开 http://localhost:8765

设计：
- 内置 http.server（无 web 框架依赖）
- 单文件实现（HTML + CSS + JS 嵌入）
- JS 每 2 秒 fetch /api/data 更新内容（无 full reload）
- API 返回 JSON 数据，前端渲染

URL：
  GET /             → HTML 页面
  GET /api/data     → JSON（boxes / status / acceptance / metrics / recent）
  GET /api/data?box=...  → JSON（过滤单个 box）
  POST /api/trigger → 触发 1 次履约（box_id + task_type + payload）
  POST /api/structure → 自然语言业务表述 → TASK IN 结构化表达（text → payload）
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
from kanban.trigger import (
    ALL_SCOPES,
    BOX_REGISTRY,
    TriggerError,
    box_context,
    box_fulfillment_scopes,
    box_manifest,
    box_maturity,
    box_meta,
    declared_beeline_components,
    declared_beeline_ops,
    fulfillment_scope_names,
    fulfillment_scope_wiring,
    list_task_entries,
    order_boxes_by_flow,
    registered_box_ids,
    resolve_text_intake,
    scope_wiring,
    scope_layout,
    structure_business_text_with_llm,
    trigger_task,
)
from runtime.resume import ResumeError, ResumeNotFound, resume_waiting_run
from runtime.store import TaskRunStore
from workshop import health_summary, workshop_page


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
        # **链上的记录按链归组**，其余按业务对象归组。
        #
        # 链上那一跳（运维）处理的业务对象是**运维事件**，不是需求集——
        # 它挂在自己的事件号上。于是「一条需求走完 6 只盒子」在归档里
        # 断成两件活儿：需求集那条少了运维那一跳，运维事件那条只有一只盒子。
        # 看着像两件不相干的事，而它们明明是同一件活儿的前后半段。
        #
        # 链的身份（chain_ref/chain_kind）由**编排者**声明——只有它知道
        # 哪几跳是一条链。
        if r.get("chain_ref"):
            key = (r.get("chain_kind") or "", str(r["chain_ref"]))
        else:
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


def wirings_payload() -> dict[str, Any]:
    """各协作边界的 **接线投影**（结构化，可被程序调用，不只是画布上的一张图）

    接线投影是从**协作边界声明**派生的（见 `core/wiring.py`）——
    盒子之间关系的唯一事实源住在 `fulfillment_scopes/<边界>/`，这里只是它的一张照片。
    这里给的是它的结构化形状：哪些盒子在这个协作边界里、边是什么类型、谁是汇点。

    「全部范围」也给一条结论：跨边界**没有接线图**，附带一句能读懂的原因——
    不给的话，读者会以为「全部范围」那张图缺了。
    """
    scopes = box_fulfillment_scopes(registered_box_ids())
    return {
        "maps": {
            scope_id: fulfillment_scope_wiring(scope_id).to_dict()
            for scope_id in sorted(scopes)
        },
        "scope_all": scope_wiring(ALL_SCOPES).to_dict(),
    }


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
    # 排序按业务流向（协作边界声明的边），不是字母序也不是注册序
    #
    # **名单来自注册表，不来自运行记录**。以前是 `store.list_boxes()`，
    # 那个函数返回「跑过过的盒子」——于是一只还没跑过的盒子在看板上
    # 根本不存在。清一次 RUNS 就能让整个看板变空：不是「0 次运行」，
    # 是「没有盒子」。前者是诚实的读数，后者是谎报。
    #
    # 看板要回答的问题是「有哪些盒子可以跑」，那由注册表说了算；
    # 「跑得怎么样」才是运行记录的事。
    all_boxes = order_boxes_by_flow(registered_box_ids())
    if box_filter:
        boxes = [b for b in all_boxes if b == box_filter]
    else:
        boxes = all_boxes

    # ---- 任务（活）----
    #
    # 左边那栏回答「现在有哪些任务在飞」，中间那栏回答「这个协作边界的 Map 里有哪些盒子」。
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
    # 真信号——看板上会显示「验收率 60%」，读的人以为实现了 6 只盒子、
    # 其中 4 只没过。实际是 3 只里有 1 只没过，另外 4 只压根没写。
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
        "fulfillment_scopes": box_fulfillment_scopes(all_boxes),
        # 协作边界**给人看的名字**（id → display_name）。
        # id 是机器用的（URL、API、接线），界面上摆的是名字——
        # `Learning` 这样的 id 摆出来，读者分不出它是协作边界还是价值流
        # （学习协作边界那 4 只盒子的 value_stream 也正好叫 Learning）。
        "fulfillment_scope_names": fulfillment_scope_names(),
        # 键是**范围**，不是协作边界：除了每个真协作边界，还带一条「全部范围」。
        # 以前只有真协作边界，所以「全部范围」在布局表里查不到，前端只能据此
        # 自行退回平铺——视图于是被协作边界隐式决定了。视图/范围两个轴拆开后，
        # 「全部范围」也得有一份诚实的布局：它推不出环，原因是跨边界。
        "scope_layouts": {
            d: scope_layout(d)
            for d in [ALL_SCOPES, *box_fulfillment_scopes(all_boxes)]
        },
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
# HTML 页面
# ============================================================


HTML_PAGE = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<!-- 抬头写的是**产品**的名字：BeeOS 的两个页面（看板 / 工作台）
     都是同一个服务里的页面，页头该写产品名，不该写子对象名。
     写成「BeeBox …」是把容器名放在产品的位置上——
     而且跟工作台撞脸：两个面板都叫 BeeBox X，
     读者分不清自己看的是盒子还是平台。

     **盒子的名字一个字不动**：图上那张是「BeeBox Map」（盒子和它们的接线）——
     那是一个**东西**的名字，不是页面名。

     **界面上两个产品名一样大写**（BeeOS / BeeBox）：同一个词两种写法
     （BeeOS 跟 BeeBox Map 并排）看着就像两样东西。
     文档和代码散文里的小写不算数——那里的「beeBox」说的是
     「一只盒子」这个概念（core.models - beeBox Definition 顶层数据结构），
     不是产品名。 -->
<title>BeeOS Fulfillment Center</title>
<style>
  /* hidden 属性必须真的藏起来。UA 的 `[hidden] {{display:none}}` 来自
     用户代理样式表，任何作者样式都能压过它——.media-preview 的
     `display: flex` 就是这么把一个空 <img> 变成常驻破图的。
     放最前面统一兜住，省得每加一个用 hidden 切换的面板再踩一次。 */
  [hidden] {{ display: none !important; }}
  /* `box-sizing: border-box` 不是顺手加的。body 的 min-height:100vh
     量的是**内容盒**，而 padding:32px 是加在它**外面**的——于是页面总高
     恒等于 100vh + 64px，内容再短也多出 64px 可滚，右侧永远挂一条
     -scrollbar，而读者根本没东西可滚。（早先只有单盒视图设了
     border-box，总览页一直漏着。） */
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    margin: 0; padding: 28px;
    box-sizing: border-box;
    background: #eef2f7;
    color: #0f172a; min-height: 100vh;
  }}
  h1 {{ margin: 0 0 8px 0; font-size: 26px; font-weight: 700; }}
  /* ===== 三块分区 =====
     头部 / 左侧导航 / 右侧内容以前全糊在同一块渐变底上，只靠空白分隔，
     看着像一整张浮在灰雾里的画布——「哪些是导航、哪些是内容」分不出来。
     现在三块各有各的表面：白底 + 描边的卡片压在浅灰底上。 */
  .page-head {{
    display: flex; justify-content: space-between; align-items: center;
    gap: 24px; margin-bottom: 20px;
    padding: 14px 20px;
    background: #fff; border: 1px solid #dbe3ec; border-radius: 12px;
    /* **固定在视口顶部**：往下滚时不跟着走。
       以前它是普通流里的第一块，一滚就滚出视野——而它恰好是
       「这是 BeeOS 看板 / 上次刷新是什么时候」这两句话唯一的位置。
       读者往拓扑图下面翻的时候，看板还开着，但那两句话没了。
       z-index 要高于内容与两侧栏：它们都可能在 header 下面滑动。 */
    position: sticky; top: 0; z-index: 40;
    box-shadow: 0 6px 18px rgba(15, 23, 42, 0.08);
  }}
  .head-right {{
    display: flex; flex-direction: column; align-items: flex-end; gap: 8px;
    padding-top: 6px;
  }}
  .head-left {{ display: flex; flex-direction: column; gap: 6px; }}
  .refresh-tag {{ color: #94a3b8; font-size: 11px; }}

  /* ===== 返回总览 =====
     标签写的是**要回去的那一屏**，不是笼统的「返回首页」：
     URL 里已经记着 domain 和 view，从 WMS 的拓扑点进一只盒，回去就该
     落在 WMS 的拓扑上。写「返回首页」会许诺一个回去之后并不存在的落点。 */
  .back-link {{
    display: inline-flex; align-items: center; gap: 6px;
    align-self: flex-start;
    padding: 4px 11px; border-radius: 999px;
    background: #eef2f7; color: #475569;
    font-size: 12px; text-decoration: none; border: 1px solid #e2e8f0;
  }}
  .back-link:hover {{ background: #e2e8f0; color: #0f172a; }}
  .back-link:focus-visible {{ outline: 2px solid #0f766e; outline-offset: 2px; }}

  /* ===== 侧边栏 =====
     「视图」和「范围」是两个独立的轴：视图决定盒子怎么摆（网格/拓扑），
     范围决定摆哪些盒子（全部范围/某个协作边界）。以前这两件事焊在一起——
     点范围 chip 顺手把整页换成环形，读者以为在筛选，实际在换页面，
     而 URL 里只有 domain 没有 view，切换这件事根本看不见。
     拆开之后，「WMS 的网格」和「WMS 的拓扑」才都能拿到。 */
  .page-body {{ display: flex; gap: 20px; align-items: flex-start; }}
  .sidebar {{
    flex: 0 0 232px; position: sticky;
    /* 侧栏的吸顶位置要让开固定的头部——否则它会滑到 header 底下，
       两个固定元素叠在一起，头部盖住侧栏顶部那一条。 */
    top: calc(var(--head-h, 64px) + 14px);
    display: flex; flex-direction: column; gap: 18px;
    padding: 14px;
    background: #fff; border: 1px solid #dbe3ec; border-radius: 12px;
  }}
  /* ===== 右侧「操作管理」面板 =====
     跟左栏同一个角色：一个常驻的、跟主画面并排的读数区。
     左栏回答「现在有哪些任务在飞」，右栏回答「它们刚才跑了哪几步」。

     **栏的标题住在 Tab 条上**（.panel-tab），这里不再另写一遍——
     同一个名字一屏出现两次就是噪音。

     高度上限跟着视口走：面板自己内部滚动，不把整页撑长。 */
  .rail {{
    flex: 0 0 280px; position: sticky;
    top: calc(var(--head-h, 64px) + 14px);
    max-height: calc(100vh - var(--head-h, 64px) - 42px);
    display: flex; flex-direction: column; gap: 10px;
    padding: 14px;
    background: #fff; border: 1px solid #dbe3ec; border-radius: 12px;
    overflow: hidden;
  }}
  .rail-list {{
    display: flex; flex-direction: column; gap: 10px;
    flex: 1 1 auto; min-height: 0;
    overflow-y: auto; padding-right: 2px;
  }}
  .rail-box {{
    border: 1px solid #e2e8f0; border-radius: 9px; padding: 8px 9px;
  }}
  .rail-box-head {{
    display: flex; align-items: center; gap: 6px; margin-bottom: 6px;
  }}
  .rail-box-name {{
    font-size: 12px; font-weight: 600; color: #0f172a;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }}
  .rail-box-time {{
    margin-left: auto; font-size: 10px; color: #94a3b8;
    font-variant-numeric: tabular-nums;
  }}
  .rail-ops {{ display: flex; flex-direction: column; gap: 2px; }}
  /* ===== 右栏那张卡的三层：盒子 → 组件 → 插件 =====
     组件行用 <details>：插件层**默认收起**——
     一屏塞不下（17 只盒子 × 5 块 × 每块 1–2 个插件，全展开是几百行），
     而默认要回答的是「谁对什么做了什么」，插件是细节。
     没有插件的行**不套 details**：不能展开的行不该假装能展开。 */
  .rail-comp {{ margin: 0; }}
  .rail-comp > summary {{
    list-style: none; cursor: pointer;
    display: flex; flex-direction: column; gap: 1px;
  }}
  .rail-comp > summary::-webkit-details-marker {{ display: none; }}
  .rail-comp > summary:hover .rail-op-id {{ color: #0f172a; }}
  /* 接口契约（吃什么 → 吐什么）：组件这一层**唯一多出来的信息**，
     所以它缩进一行、小字、灰——它是注脚，不是标题。 */
  .rail-op-io {{
    padding-left: 16px;
    font-size: 10.5px; color: #94a3b8; line-height: 1.45;
    overflow-wrap: anywhere;
  }}
  .rail-op-plugins {{
    margin-left: auto; flex: 0 0 auto;
    font-size: 10.5px; color: #64748b;
  }}
  .rail-op-box .rail-op-id {{ font-family: inherit; color: #64748b; }}
  .rail-plugin-list {{
    display: flex; flex-direction: column; gap: 2px;
    padding: 2px 0 4px 16px;
  }}
  .rail-plugin {{
    display: flex; align-items: baseline; gap: 6px; flex-wrap: wrap;
    font-size: 10.5px; color: #64748b; line-height: 1.45;
  }}
  .rail-plugin-mark {{ flex: 0 0 auto; font-weight: 700; }}
  .rail-plugin.ok .rail-plugin-mark {{ color: #16a34a; }}
  .rail-plugin.warn .rail-plugin-mark {{ color: #b45309; }}
  .rail-plugin.bad .rail-plugin-mark {{ color: #dc2626; }}
  .rail-plugin.skip .rail-plugin-mark {{ color: #94a3b8; }}
  .rail-plugin-id {{
    font-family: ui-monospace, ui-monospace, SFMono-Regular, Menlo, monospace;
  }}
  .rail-plugin-point {{ color: #94a3b8; }}
  .rail-plugin-calls {{ color: #94a3b8; }}
  .rail-plugin-err {{ color: #b91c1c; overflow-wrap: anywhere; }}
  .rail-op {{
    display: flex; align-items: baseline; gap: 6px;
    font-size: 11px; color: #475569; line-height: 1.5;
  }}
  .rail-op-id {{
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }}
  .rail-op-status {{ flex: 0 0 auto; font-weight: 700; }}
  .rail-op.ok .rail-op-status {{ color: #16a34a; }}
  .rail-op.bad .rail-op-status {{ color: #dc2626; }}
  .rail-op.wait .rail-op-status {{ color: #94a3b8; }}
  /* 「声明了这一跳、这次没跑到」：灰掉，但**必须画出来**——
     藏掉它，读者就会把「跑了两跳」当成「这只盒子只有两跳」。 */
  .rail-op.skip {{ opacity: .55; }}
  .rail-op.skip .rail-op-status {{ color: #94a3b8; }}
  .rail-op.skip .rail-op-id {{ text-decoration: line-through; }}
  .rail-op-tag {{
    font-size: 9px; color: #94a3b8; border: 1px solid #e2e8f0;
    border-radius: 4px; padding: 0 4px; flex: 0 0 auto;
  }}
  .rail-note {{
    font-size: 10px; color: #b45309; margin-top: 2px;
  }}
  .rail-op-err {{
    color: #b91c1c; font-size: 10px; overflow-wrap: anywhere;
  }}
  .rail-empty {{
    font-size: 12px; color: #94a3b8; line-height: 1.6;
  }}
  /* 那张卡里的宾语：对象类别 + 对象标识（归档按它分组） */
  .rail-object {{
    display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap;
    margin-top: 3px;
  }}
  .rail-object-kind {{
    font-size: 10px; color: #94a3b8; letter-spacing: 0.04em;
  }}
  .rail-object-id {{
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px; color: #0f172a; overflow-wrap: anywhere;
  }}
  .rail-object-empty {{
    font-size: 11px; color: #94a3b8; margin-top: 3px; line-height: 1.5;
  }}
  /* 单盒详情页是「一屏四栏」的密排布局，右栏放不下也不该抢位置 */
  body.single-box .rail {{ display: none; }}
  /* 右侧内容区：第三块。**只给总览页加卡片**——单盒详情页是
     `height:100vh; overflow:hidden` 的整屏 flex 四栏，外面再套一层卡片
     会凭空多吃掉 32px padding，矮屏上把四栏挤破。 */
  body:not(.single-box) #content {{
    flex: 1 1 auto; min-width: 0;
    padding: 20px 22px 24px;
    background: #fff; border: 1px solid #dbe3ec; border-radius: 12px;
  }}
  /* ===== 两栏的 Tab（一套机制，两栏共用）=====
     左栏 = 任务管理，右栏 = 操作管理。两条栏长得一样不是巧合，
     是**同一段代码**渲出来的：样式、切换逻辑、状态机各一份。
     （两处各写一套 → 改一处忘一处，右栏就慢慢长得不一样了。）

     为什么是 Tab，而不是再往下加一段标题：栏会越来越长，
     读者得滚到最下面才知道这栏还有什么。Tab 把「这一栏有哪些功能」
     摆在一行里，而且**那行位置不动**（切 Tab 时它一直在）。 */
  .panel-tabs {{
    display: flex; gap: 2px; flex: 0 0 auto;
    border-bottom: 1px solid #e6ecf3;
  }}
  .panel-tab {{
    appearance: none; border: 0; background: transparent; cursor: pointer;
    font-family: inherit; font-size: 12px; font-weight: 600; color: #64748b;
    padding: 6px 10px 7px; margin-bottom: -1px;
    border-bottom: 2px solid transparent;
  }}
  .panel-tab:hover {{ color: #0f172a; }}
  .panel-tab.is-active {{ color: #0f766e; border-bottom-color: #0f766e; }}
  .panel-tab:focus-visible {{ outline: 2px solid #0f766e; outline-offset: -2px; }}
  /* 面板：一次只露一个。没选中的那个 display:none——
     它还在 DOM 里（切回来不用重新拉数据），
     但**看不见也读不到**（读屏软件也读不到它）。 */
  .panel-panels {{ flex: 1 1 auto; min-height: 0; display: flex; }}
  .panel-panel {{
    display: none; flex: 1 1 auto; min-height: 0; flex-direction: column;
  }}
  .panel-panel.is-active {{ display: flex; }}
  /* Tab 下面那行小字：这一栏在**当前口径**下回答什么。
     盒子页的左栏只列这只盒子参与过的任务——不说清楚，
     读者会以为这就是全平台的任务清单。

     **它跟 Tab 条之间留一段空**：紧贴着 Tab 条，它就成了 Tab 的副标题，
     而它其实说的是**下面那份内容**的口径。 */
  .panel-note {{
    font-size: 10px; color: #64748b; margin: 10px 0 8px; line-height: 1.5;
  }}
  .side-list {{ display: flex; flex-direction: column; gap: 2px; }}
  .side-item {{
    display: flex; align-items: center; gap: 8px;
    padding: 6px 9px; border-radius: 7px;
    color: #475569; font-size: 13px; text-decoration: none;
  }}
  .side-item:hover {{ background: rgba(148, 163, 184, 0.16); }}
  .side-item.active {{
    background: #0f766e; color: white; font-weight: 600;
  }}
  .side-item .count {{
    margin-left: auto; font-size: 11px; opacity: 0.65;
    font-variant-numeric: tabular-nums;
  }}
  .side-item.disabled {{
    color: #94a3b8; cursor: not-allowed; opacity: 0.72;
  }}
  .side-item.disabled:hover {{ background: rgba(148, 163, 184, 0.08); }}
  .side-box-dot {{
    width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto;
  }}
  .side-box-name {{
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }}
  .side-box-id {{
    display: block; font-size: 10px; color: #94a3b8;
    font-weight: 400; letter-spacing: 0;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }}
  .side-item.active .side-box-id {{ color: rgba(255, 255, 255, 0.8); }}
  /* ===== 任务（任务）行 =====
     一行三件事：人读的标题、编号/规模/时间、每只盒子一个点。
     标题允许占两行——需求标题往往是一整句话，截成一行就看不出是啥任务。 */
  .side-task-body {{
    display: flex; flex-direction: column; gap: 1px;
    min-width: 0; flex: 1 1 auto;
  }}
  .side-task-label {{
    font-size: 12px; line-height: 1.35;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
    overflow: hidden;
  }}
  .side-task-meta {{
    font-size: 10px; color: #94a3b8; font-weight: 400;
    /* **换行，不截断**：这行是「谁 · 哪个编号 · 几只盒子 · 什么时候」——
       截掉哪一段都是信息。而 nowrap 更糟：它的最小宽度会一路传到栏宽上，
       整条左栏被撑宽（260 → 375），中栏被挤瘦。
       换行：栏宽守住设计值，信息也全在。 */
    line-height: 1.45;
  }}
  .side-task-dots {{ display: flex; gap: 3px; margin-top: 2px; }}
  .side-task-dot {{
    width: 6px; height: 6px; border-radius: 50%;
  }}
  /* 当前这只盒子的那个点**加一圈**：一件任务牵了几只盒子，
     读者要能一眼认出「哪几个是我现在这只」。 */
  .side-task-dot.is-me {{
    box-shadow: 0 0 0 2px #0f766e;
  }}
  .side-item.active .side-task-meta {{ color: rgba(255, 255, 255, 0.8); }}
  .side-clear {{
    display: inline-block; margin-top: 8px; font-size: 11px;
    color: #0f766e; text-decoration: none;
  }}
  .side-clear:hover {{ text-decoration: underline; }}
  /* 只列最近一批时的说明：**写清楚还剩多少**，不静默截断 */
  .side-more {{
    font-size: 10px; color: #94a3b8; padding: 6px 9px; line-height: 1.5;
  }}
  /* 窄屏侧边栏让位给内容。断点取 760：216px 侧边栏 + 内容在 800px 上
     还能看，再窄就挤了，堆叠比横向压缩清楚。 */
  @media (max-width: 760px) {{
    .page-body {{ flex-direction: column; }}
    .sidebar {{ position: static; flex: 1 1 auto; width: 100%; }}
    /* 窄屏整页滚：浮窗不能挂在栏的底部（那在屏幕外），
       改成钉在视口底下——像手机上的输入条。 */
    .composer-pop {{
      position: fixed; left: 12px; right: 12px; bottom: 12px;
      width: auto; max-width: none;
    }}
  }}

  /* 顶栏的 filter-bar / domain-bar 已经退役（连同 renderFilters、
     renderDomainBar、ensureDomainBar）。它们把 11 个 chip 挤成两行、
     随时换行，是整页最扎眼的东西而它纯粹是导航；而且范围 chip 顺手把
     视图也换了。导航现在住在侧边栏的「盒子」段，范围是独立的「范围」段。 */

  /* ===== 骨架盒 =====
     「未实现」和「实现了但不达标」必须看起来不一样。
     不做视觉区分的话，一只从没跑过的盒子会跟一只跑挂的盒子长得一样。 */
  .cube-scene.is-skeleton {{ opacity: 0.55; filter: grayscale(0.75); }}
  .cube-scene.is-skeleton:hover {{ opacity: 0.9; }}
  .skeleton-badge {{
    display: inline-block; margin-left: 6px; padding: 1px 7px;
    font-size: 10px; font-weight: 700; letter-spacing: 0.04em;
    color: #92400e; background: #fef3c7; border: 1px solid #fcd34d;
    border-radius: 9px; vertical-align: middle;
  }}
  .skeleton-note {{
    font-size: 12px; color: #92400e; background: #fffbeb;
    border: 1px solid #fde68a; border-radius: 8px;
    padding: 7px 12px; margin: 0 0 14px 0;
  }}

  /* 每张盒子卡片定宽：flex 换行靠的是**子项宽度**，不定宽的话
     flex item 会撑到 max-content，7 只盒子就竖成一条七屏长的页。
     一屏能扫完「有哪些盒子」才是看板的用处。 */
  /* 卡片是链接（<a>），不是 div + click：cmd/中键打开、复制链接、
     键盘 Tab 过去全都自动可用。用 click 模拟出来的「可点」卡片，
     一旦被人用键盘试一次就露馅——它压根不是链接。 */
  .box-card {{
    flex: 0 0 240px; max-width: 240px;
    text-decoration: none; color: inherit; cursor: pointer;
    border-radius: 10px;
  }}
  .box-card .spec-row .v {{ overflow-wrap: anywhere; }}
  /* hover **不铺底色**。早先给整张 204×170 的卡铺 10% 的灰，在浅底上
     就是一块阴影板：盖住立方体和铭牌之间的空白，还把「悬停」读成
     「这张卡有毛病」。只留一圈贴着卡片边缘的 1px 描边，hover 才是
     「这张能点」而不是「这底下垫着东西」。
     不碰 transform：环形视图里卡片的连线端点是渲染时量一次 rect
     写死的，卡一平移，线就跟盒子脱开了。 */
  .box-card:hover {{
    outline: 1px solid rgba(15, 23, 42, 0.18);
    outline-offset: -1px;
  }}
  .box-card:focus-visible {{
    outline: 2px solid #0f766e; outline-offset: 3px;
  }}

  /* ===== 环形视图 ===== */
  .radial {{ position: relative; margin: 0 auto; }}
  /* 画布宿主：宽度不够时**横向滚动**，而不是把画布裁掉。
     拓扑画布的宽度是算出来的（固定 px），容器一变窄它不会自己缩——
     缩放交给 fitRadial（见 JS），这里只负责兜住「缩到下限还塞不下」的情况。
     它是舞台里的弹性列：宽度由**旁边那栏**（标题 + 图例）让出来。 */
  /* 图 + 图注那一列（竖着）：图在上，图注（小字）在下沿 */
  .radial-main {{
    flex: 1 1 auto; min-width: 0;
    display: flex; flex-direction: column; gap: 4px;
    /* 图注的定位基准（它按框底实测摆位置） */
    position: relative;
  }}
  .radial-host {{ flex: 1 1 auto; min-width: 0; overflow-x: auto; overflow-y: hidden; }}
  /* 缩放层：**布局盒跟视觉尺寸一致**。
     只写 transform: scale() 的话，视觉缩了但布局盒没缩——
     宿主按未缩放的宽度裁切，于是画布右边被切掉一截（而缩放看着是对的）。
     所以这里由 JS 把这一层的宽高设成 W*k / H*k，视觉与占位始终一致。
     overflow:hidden 把未缩放的原画布关在这一层里。
     **transform 加在画布上，不加在这一层上**（加错层 = 缩两次 + 裁切）。
     下外边距留 0：图的高度是按**可视高度**算出来的，
     再加一段外边距，整张图就比可视区高出一截 → 读者得再滚一下
     才看得全整个环（看一半的图比看小图更糟）。 */
  .radial-scale {{ overflow: hidden; margin: 0 auto; }}
  .radial-edges {{ position: absolute; inset: 0; pointer-events: none; }}
  .radial .box-card {{
    position: absolute; width: 204px; height: 170px; overflow: visible;
  }}
  .radial .cube-caption {{ margin-top: 10px; }}
  .radial .cube-caption .name {{ font-size: 13px; line-height: 1.35; }}
  .compact-stats {{ font-size: 10px; color: #64748b; margin-top: 3px; }}
  /* ===== 盒子卡上的状态徽标 =====
     三个状态分开：跑挂了 / 跑完但判红 / 跑完且通过。
     合成一个「失败」就分不出「代码写不出来」和「写出来了但不对」。 */
  .box-state {{
    display: inline-flex; align-items: baseline; gap: 4px;
    font-size: 10px; font-weight: 600; white-space: nowrap;
  }}
  .box-state.ok {{ color: #16a34a; }}
  .box-state.bad {{ color: #dc2626; }}
  .box-state.warn {{ color: #b45309; }}
  .box-state.none {{ color: #94a3b8; font-weight: 400; }}
  /* 等判定时的回答口子（2026-11-01） */
  .box-state-decide {{ display: inline-flex; gap: 4px; margin-left: 4px; }}
  .box-state-decide button {{
    font-size: 10px; padding: 1px 6px; cursor: pointer;
    border: 1px solid #cbd5e1; border-radius: 4px;
    background: #fff; color: #334155;
  }}
  .box-state-decide button:hover {{ background: #f1f5f9; }}
  .box-state-at {{
    color: #94a3b8; font-weight: 400; font-variant-numeric: tabular-nums;
  }}
  .compact-state {{ margin-top: 3px; }}
  /* 圆心那只：比环上的大一圈，免得读成「环上的一只」 */
  .radial .radial-center {{ z-index: 2; }}
  .radial .radial-center .cube-scene {{ transform: scale(1.14); }}
  .radial .radial-center .cube-caption .name {{ font-size: 14px; }}
  /* 汇点标签走文档流，不绝对定位：绝对定位 + top:-26px 会压在后面那张卡上，
     「汇点」两个字正好落在别人的铭牌里。挂在卡下方、做成实底小胶囊，
     才不会跟卡片边框和那条向心虚线叠在一起糊成一团。 */
  .center-tag {{
    text-align: center; font-size: 10px; color: #0f766e;
    letter-spacing: 0.05em; margin: 8px auto 0;
    background: #ccfbf1; border-radius: 999px; padding: 3px 10px;
    display: table;
  }}
  .radial .radial-center .cube-caption {{ margin-top: 2px; }}
  /* 图例 = **Scope 虚线框正下方的一行小字**（像论文的图注）。
     它不跟读图入口（筛选条）抢位置，也不横在图上面占竖向空间。
     **位置是量出来的**：框底在哪，图注就在哪下面 6px——
     框的形状随协作范围变（环 / 星），写死像素会错位。 */
  .radial-foot {{
    position: absolute; left: 0; top: 0;
    display: flex; flex-direction: row; flex-wrap: wrap;
    gap: 2px 16px; align-items: center;
    padding: 0 2px;
    font-size: 11px; line-height: 1.5; color: #64748b;
  }}
  .radial-foot span {{ display: inline-flex; align-items: center; gap: 6px; }}
  .radial-foot .muted {{ color: #94a3b8; }}
  /* ===== 拓扑图的「边上」那一栏 =====
     标题 + 图例原来横在图**上面**一整行。那一行占的是**竖向**空间，
     而竖向才是这张图的瓶颈（图的宽高接近 1，装它的容器却是宽扁的）：
     图例吃掉一行，图就得缩一截才塞得下——缩小的图看不清接线，
     而「看不完的图」比「小图」更容易让人以为「就这些了」。

     挪到图**左边**：那一片本来就是空的（地图居中，左右各空一块），
     竖向一寸都不让，图就能吃满整屏高度。
     窄屏放不下就回到图上面一行（图例横排、允许换行）——
     宁可挤，也别把图压扁。

     **按容器宽度分，不按视口宽度分**：三栏布局下中栏的实际宽度
     跟视口宽度不是一回事（视口 1280 时中栏只有 450px 左右），
     按视口判会以为放得下、实际把图挤成一条。 */
  .radial-wrap {{ container-type: inline-size; }}
  .radial-stage {{ display: flex; flex-direction: column; gap: 12px; }}
  /* 网格视图的舞台：一片卡片 */
  .grid-wrap {{ container-type: inline-size; }}
  .grid-stage {{ display: flex; flex-direction: column; gap: 12px; }}
  .grid-main {{ min-width: 0; }}
  /* 拓扑这一段不留段后距：图的高度是按可视高度算的，
     再加一段外边距，整张图就比可视区高出一截 → 读者得再滚一下。
     （写两个类是为了压过 .section 的权重——两处都在同一张样式表里，
     谁在后面谁说了算。） */
  .section.section-topology {{ margin-bottom: 0; }}
  /* 筛选条不在画面里——它是**中栏左边缘的浮层**（.filter-layer），
     图因此可以**居中**：图原来紧贴左边那条，是为了图例离图近；
     图例搬到图下沿之后，这条理由没了，居中反而更稳。 */
  /* 两类边必须一眼分得开：实线粗一点走环，虚线细一点走向心。
     反馈边是第三类：琥珀色点线，跟累积的青色虚线也不同——
     三条线里有两条是虚线，只靠颜色相近就分不出来。 */
  .edge-handoff {{ stroke: #64748b; stroke-width: 2; fill: none; }}
  /* 跨位的交接不画线，写在盒子上（见 splitHandoffs）。
     「也交给 X」这句是**额外**的一条交接——主链之外的补充，
     写成字比画成横穿全图的线更准，也更安静。

     **贴在卡片的右下角，往侧边探出去**，不吊在卡片下面中央：
     吊在下面中央时，它会横在「往下一只盒子」的那条连线上面
     （线被它盖掉一截，读起来像线断了），而且看着像飘在盒子外面的东西。

     名字**分两行**（「也交给」一行、目标盒名一行）：
     一行的话整条 ≈146px，横在卡片中间就会压到那条竖线；
     两行只要 ≈90px，右下角这一块恰好没有连线经过。 */
  .box-extra {{
    position: absolute; right: -8px; bottom: 4px;
    display: flex; flex-direction: column; align-items: flex-end;
    padding: 2px 8px; border-radius: 8px;
    background: #eef2f7; color: #64748b;
    font-size: 10px; line-height: 1.35;
  }}
  .box-extra-lead {{ color: #94a3b8; }}
  /* 累积边（辐条）：**退到背景**。
     它们是「产出并进档案」这条关系——真实，但次要：
     主链的交接才是这张图要回答的事。辐条抢眼的时候，
     中心那一块就成了一团星芒，什么都读不出来。 */
  .edge-feed {{ stroke: #6ec9bd; stroke-width: 1.3; stroke-dasharray: 5 5; fill: none; }}
  .edge-feedback {{
    stroke: #b45309; stroke-width: 2; stroke-dasharray: 2 5;
    stroke-linecap: round; fill: none;
  }}
  .radial-foot .edge {{ stroke-width: 2; }}
  /* ===== BeeBox Map 的边界 =====
     虚线框 = 这个协作边界的 Map 的边界：里面是这个协作边界的全部盒子和接线。
     画得比连线更淡——它是**范围**，连线才是**内容**，
     两者抢同一个视觉重量时，看的人会以为框线也是一条业务流。 */
  .edge-field {{
    stroke: #cbd5e1; stroke-width: 1.5; stroke-dasharray: 7 6; fill: none;
  }}
  .field-label {{
    font-size: 11px; fill: #94a3b8; letter-spacing: 0.05em;
  }}

  /* ===== 3D cube beeBox（CSS 3D 盒） =====
     尺寸收小：280×190×130 → 176×118×80。
     280 宽的盒子并排三个时，「盒子」会读成「广告位」。beeBox 是容器，
     不是版面——小一点反而更像容器。

     立体感不靠尺寸，靠三样东西堆：
       1. **六个面明暗分层**。以前六个面共用一条近乎全白的渐变，
          所以立方体看起来是一块玻璃砖而不是六个面。现在按受光分档：
          顶最亮 → 前面 → 左 → 右（背光）→ 后面/底最暗。
       2. **实边**。1.4px 饱和边线 + 内阴影，边和面分开才立得住。
       3. **构造线**（前脸两道缝 + 顶面蜂窝纹）。没有缝的立方体是
          几何体，有缝的才是「盒子」。蜂窝顺带带一个 bee 的意思。 */
  /* 左对齐而不是居中：卡片数除不尽列数时（8 只盒子排 6 列），
     居中会让最后一排孤零零两只浮在正中间，看着像漏排了。
     左对齐下每一排都从同一条竖线起，网格能按列扫。 */
  .boxes-scene {{
    display: flex; flex-wrap: wrap; gap: 24px;
    margin-bottom: 24px; padding: 32px 16px 20px;
    justify-content: flex-start;
  }}
  .cube-scene {{
    perspective: 1000px;
    width: var(--cw); height: var(--ch);
    position: relative; flex: 0 0 auto;
  }}
  .cube-float {{
    width: 100%; height: 100%;
    transform-style: preserve-3d;
    animation: cube-float 5s ease-in-out infinite;
  }}
  @keyframes cube-float {{
    0%, 100% {{ transform: translateY(0); }}
    50% {{ transform: translateY(-5px); }}
  }}
  .cube {{
    position: relative; width: 100%; height: 100%;
    transform-style: preserve-3d;
    transition: transform 0.25s ease-out;
  }}
  .cube-face {{
    position: absolute; box-sizing: border-box;
    border: 1.4px solid rgba(var(--edge-rgb), 0.88);
    /* 内阴影给面一点厚度；没有它，面就是一张纸 */
    box-shadow: inset 0 -7px 18px rgba(15, 23, 42, 0.10), inset 0 1px 0 rgba(255,255,255,0.6);
  }}
  .cube-front {{
    width: var(--cw); height: var(--ch); left: 0; top: 0;
    transform: translateZ(calc(var(--cd) / 2));
    /* **底下垫一层近乎不透明的白**：以前六个面全是低透明度的色渐变，
       于是能透过前脸看见后面三条边线——那是玻璃砖，不是盒子。
       盒子要读成实心的，面就不能透。 */
    background:
      linear-gradient(160deg, rgba(255, 255, 255, 0.97), rgba(255, 255, 255, 0.90)),
      /* 颜色是这一页的**语义通道**（紫=软件交付 / 青=费用报销），
         前脸压到近白会把价值流身份洗掉。所以面做到不透明，但主题色
         留在上面——「实」不等于「白」。 */
      linear-gradient(160deg,
        rgba(var(--core-rgb), 0.62), rgba(var(--core-rgb), 0.44) 62%,
        rgba(var(--core-rgb), 0.54));
  }}
  /* 前脸只留**一道横缝**：那是箱盖的合口。
     原来横竖各一道，交叉之后读成窗棂——像玻璃温室，不像货箱。
     缝的作用是让立方体从「几何体」变成「容器」，一道就够，两道反而画蛇添足。 */
  .cube-front::before {{
    content: ''; position: absolute; left: 0; right: 0; top: 24%;
    height: 1px; background: rgba(var(--edge-rgb), 0.5); pointer-events: none;
  }}
  .cube-front::after {{
    content: ''; position: absolute; inset: 0; pointer-events: none;
    background: linear-gradient(118deg, transparent 34%,
      rgba(255, 255, 255, 0.42) 46%, transparent 58%);
  }}
  .cube-back {{
    width: var(--cw); height: var(--ch); left: 0; top: 0;
    transform: rotateY(180deg) translateZ(calc(var(--cd) / 2));
    background:
      linear-gradient(135deg, rgba(255,255,255,0.35), rgba(255,255,255,0.2)),
      linear-gradient(135deg,
        rgba(var(--edge-rgb), 0.55), rgba(var(--edge-rgb), 0.78));
  }}
  .cube-left {{
    width: var(--cd); height: var(--ch);
    left: calc((var(--cw) - var(--cd)) / 2); top: 0;
    transform: rotateY(-90deg) translateZ(calc(var(--cw) / 2));
    background:
      linear-gradient(135deg, rgba(255,255,255,0.45), rgba(255,255,255,0.26)),
      linear-gradient(135deg,
        rgba(var(--core-rgb), 0.50), rgba(var(--core-rgb), 0.64));
  }}
  .cube-right {{
    width: var(--cd); height: var(--ch);
    left: calc((var(--cw) - var(--cd)) / 2); top: 0;
    transform: rotateY(90deg) translateZ(calc(var(--cw) / 2));
    background:
      linear-gradient(135deg, rgba(255,255,255,0.28), rgba(255,255,255,0.14)),
      linear-gradient(135deg,
        rgba(var(--edge-rgb), 0.58), rgba(var(--edge-rgb), 0.76));
  }}
  /* 顶面最亮（光从上来），再叠一层极淡的蜂窝纹——
     bee 就在这个纹路里，不用画只蜜蜂。 */
  .cube-top {{
    width: var(--cw); height: var(--cd);
    left: 0; top: calc((var(--ch) - var(--cd)) / 2);
    transform: rotateX(90deg) translateZ(calc(var(--ch) / 2));
    background:
      radial-gradient(circle at 25% 25%, rgba(var(--core-rgb), 0.30) 1.4px, transparent 1.7px),
      radial-gradient(circle at 75% 75%, rgba(var(--core-rgb), 0.30) 1.4px, transparent 1.7px),
      linear-gradient(135deg, rgba(255, 255, 255, 0.94), rgba(255, 255, 255, 0.74)),
      linear-gradient(135deg, rgba(var(--core-rgb), 0.30), rgba(var(--core-rgb), 0.16));
    background-size: 20px 17px, 20px 17px, 100% 100%, 100% 100%;
  }}
  .cube-bottom {{
    width: var(--cw); height: var(--cd);
    left: 0; top: calc((var(--ch) - var(--cd)) / 2);
    transform: rotateX(-90deg) translateZ(calc(var(--ch) / 2));
    background:
      linear-gradient(135deg, rgba(255,255,255,0.12), transparent),
      linear-gradient(135deg,
        rgba(var(--edge-rgb), 0.66), rgba(var(--edge-rgb), 0.88));
  }}
  /* 接地阴影：盒子小了就跟着收窄，不然影子比盒子还宽 */
  .cube-shadow {{
    position: absolute; left: 12%; right: 12%; bottom: -20px; height: 20px;
    background: radial-gradient(ellipse at center, rgba(15,23,42,0.26), transparent 72%);
    filter: blur(3px); pointer-events: none;
  }}
  /* 2D 履约盒舞台 */
  #box2d-stage {{
    width: 100%; min-width: 0; flex: 1 1 auto;
    display: flex; align-items: center; justify-content: center;
  }}
  #box2d-stage svg {{ display: block; max-width: 100%; height: auto; }}
  /* 立方体**居中**，铭牌文字**左对齐**——这是两件独立的事。
     以前是整张卡 text-align:center：立方体居中是对的，文字跟着一起居中
     就错了。名字长短不一于是每张卡的首行都从不同 x 起步，ROLE 那行折行后
     第二行还是居中的，卡片底部参差不齐（这是长期挂着的已知问题）。
     拆开：.cube-scene 自己居中，.cube-caption 管自己的文字。 */
  .cube-scene {{ margin-left: auto; margin-right: auto; }}
  .cube-caption {{ text-align: left; margin-top: 26px; }}
  .cube-caption .name, .beebox-nameplate .name {{ font-size: 15px; font-weight: 700; color: #0f172a; }}
  /* box_id 独占一行。早先它是**行内**跟着名字走的，于是名字一长就折行，
     box_id 被挤到第二行、还贴着名字，8 张卡片的规格区起始位置参差不齐。
     名字长短不一本来就免不了，但 box_id 的位置可以钉死。 */
  .cube-caption .name .bid, .beebox-nameplate .name .bid {{
    color: #94a3b8; font-weight: 400; font-size: 11px;
    display: block; margin-left: 0; margin-top: 2px;
  }}
  /* 规格区**占满整卡宽**，不能是 inline-block。
     inline-block 的宽度由该卡片最长的一行决定，8 张卡片就得到 8 个不同宽度，
     再被 text-align:center 各自居中——协作边界 / 价值流 / 角色 三行的
     左边缘全部错开，整片网格读起来像散沙。占满整卡宽之后，.k 的定宽右对齐
     让每一行的分界线落在同一个 x 上，纵向能当表扫。 */
  .cube-caption .spec {{ display: block; width: 100%; margin-top: 8px; }}
  .spec-row {{ display: flex; font-size: 10px; line-height: 1.8; }}
  /* 键列定宽 104px，标签**左对齐**。
     早先这里是右对齐（33a29c4 为了让两列的分界线落在同一个 x 上）。
     改成左对齐后，两列各自有一条齐整的左边缘：8 张卡片的 协作边界 / 价值流 /
     角色 / RUNS / ACCEPTANCE 全部从同一个 x 起步，横着扫过去也
     对得上——纵向当表扫的能力没有丢，反而多了一条对齐线。 */
  .spec-row .k {{
    width: 104px; text-align: left; color: #94a3b8;
    letter-spacing: 0.8px; padding-right: 10px;
  }}
  .spec-row .v {{ color: #334155; font-weight: 600; }}
  .health-dot {{
    display: inline-block; width: 8px; height: 8px; border-radius: 50%;
    margin-right: 6px; vertical-align: 1px;
  }}

  /* ===== Section titles + tables ===== */
  .section {{ margin-bottom: 32px; }}
  .section-title {{
    font-size: 12px; font-weight: 600; color: #64748b;
    text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 12px;
  }}
  /* 任务标题里的补充说明（编号 + 牵了几只盒子）：
     **不跟着大写**——标题是需求原文，大写会把它变成噪音。 */
  .section-sub {{
    text-transform: none; letter-spacing: 0; font-weight: 400;
    color: #94a3b8; margin-left: 8px; font-size: 11px;
  }}
  /* 品牌名**不许被大写**：`text-transform: uppercase` 会把 BeeBox Map
     变成 BEEBOX MAP——产品的名字被改写了，就不是那个名字了。
     （标题全大写是为了排版，不是为了改词。） */
  .section-title .brand-case {{ text-transform: none; letter-spacing: 0.02em; }}

  /* ===== 顶部筛选条 =====
     「视图」和「范围」两块并排，贴在它俩所控制的画面正上方。
     两个是独立的选择器，不是把范围藏进视图的下拉——「WMS 的网格」和
     「WMS 的拓扑」得同时一眼可见，才知道它们是能拼在一起的。 */
  .filter-bar {{
    display: flex; flex-wrap: wrap; align-items: flex-start;
    gap: 14px 26px; margin-bottom: 20px;
    padding-bottom: 16px; border-bottom: 1px solid #e6ecf3;
  }}
  /* 折叠态：一行摘要 + 开关。
     拓扑视图里筛选条原来横在画面上面一整行（97px），而图是按可视高度
     卡满的（k = 可视高度 / 画布高度）——那 97px 拿掉，图就大 21%。
     折叠成一行摘要：范围和视图仍然一眼可见，点开才展开芯片。 */
  .filter-summary {{ display: flex; gap: 8px; }}
  .filter-toggle {{
    appearance: none; cursor: pointer; font-family: inherit;
    display: inline-flex; align-items: center; gap: 6px;
    padding: 5px 10px; border-radius: 8px;
    border: 1px solid #dbe3ec; background: #f8fafc;
    font-size: 12px; font-weight: 600; color: #475569;
  }}
  .filter-toggle:hover {{ background: #eef2f7; color: #0f172a; }}
  .filter-toggle:focus-visible {{ outline: 2px solid #0f766e; outline-offset: 1px; }}
  .filter-caret {{ color: #94a3b8; font-size: 10px; }}
  /* ===== 筛选条 = 左边缘的抽屉（默认收起）=====
     它是**浮层**：中栏左边缘一条窄标签（竖着写 `beebox`），
     点开才滑出一整块芯片面板。面板浮在画面**上面**，不推挤画面——
     推挤 = 读者正看图的时候，图被挤走一截。
     为什么不做成常驻的一列：那一列会一直占着中栏的宽度，
     而图是按**可视高度**卡满的（宽度用不上），
     常驻一列只是让图和筛选条抢地方。 */
  .filter-layer {{
    position: absolute; inset: 0;
    /* 只有把手和面板接得住鼠标，其余让给画面 */
    pointer-events: none;
    z-index: 20;
  }}
  .filter-layer > * {{ pointer-events: auto; }}
  .filter-tab {{
    position: absolute; left: 6px; top: 12px;
    width: 26px;
    display: flex; flex-direction: column; align-items: center; gap: 10px;
    padding: 12px 4px 10px; cursor: pointer; font-family: inherit;
    background: #fff; border: 1px solid #dbe3ec; border-left: none;
    border-radius: 0 10px 10px 0;
    box-shadow: 0 4px 14px rgba(15,23,42,0.10);
    color: #475569;
  }}
  .filter-tab-text {{
    /* **竖着写**：窄标签只有一条车道，横排写不下范围名 */
    writing-mode: vertical-rl;
    font-size: 12px; letter-spacing: 2px; line-height: 1.2;
    max-height: 420px; overflow: hidden;
  }}
  .filter-tab-caret {{ color: #94a3b8; font-size: 11px; }}
  .filter-tab:hover {{ background: #f8fafc; }}
  .filter-tab:focus-visible {{ outline: 2px solid #0f766e; outline-offset: 2px; }}
  .filter-drawer {{
    position: absolute; left: 36px; top: 12px; width: 196px;
    padding: 10px; background: #fff;
    border: 1px solid #dbe3ec; border-radius: 10px;
    box-shadow: 0 12px 32px rgba(15,23,42,0.18);
    opacity: 0; visibility: hidden; transform: translateX(-12px);
    transition: opacity 0.16s ease, transform 0.16s ease, visibility 0.16s;
  }}
  .filter-drawer.is-open {{
    opacity: 1; visibility: visible; transform: none;
  }}
  /* 抽屉里的筛选条：竖着排（面板窄），芯片窄了就换行。 */
  .filter-drawer .filter-bar {{
    flex-direction: column; gap: 10px; align-items: flex-start;
    margin: 0; padding: 0; border: 0;
  }}
  .filter-drawer .filter-group {{ gap: 4px; width: 100%; }}
  .filter-drawer .seg {{ flex-wrap: wrap; }}
  .filter-drawer .seg-item {{ padding: 5px 10px; font-size: 12px; }}
  .filter-drawer .filter-toggle {{ width: 100%; justify-content: center; }}
  /* ===== 中栏右边缘：资产（与左边那条对称）=====
     左边那条是这一层的名字（`beebox`），当前「视图 · 范围」在它的悬停提示里，
     右边这条答「**这些盒子动的是哪些业务对象**」——
     看图的时候这两个都在眼前，不必跑到右栏去找。
     同样默认收起、同样是浮层（浮在画面上面，不推挤画面）。 */
  .object-layer {{
    position: absolute; inset: 0;
    pointer-events: none;
    z-index: 20;
  }}
  .object-layer > * {{ pointer-events: auto; }}
  .obj-tab {{
    position: absolute; right: 6px; top: 12px;
    width: 26px;
    display: flex; flex-direction: column; align-items: center; gap: 10px;
    padding: 12px 4px 10px; cursor: pointer; font-family: inherit;
    background: #fff; border: 1px solid #dbe3ec; border-right: none;
    border-radius: 10px 0 0 10px;
    box-shadow: 0 4px 14px rgba(15,23,42,0.10);
    color: #475569;
  }}
  .obj-tab-text {{
    writing-mode: vertical-rl;
    font-size: 12px; letter-spacing: 2px; line-height: 1.2;
    max-height: 420px; overflow: hidden;
  }}
  .obj-tab-caret {{ color: #94a3b8; font-size: 11px; }}
  .obj-tab:hover {{ background: #f8fafc; }}
  .obj-tab:focus-visible {{ outline: 2px solid #0f766e; outline-offset: 2px; }}
  .obj-drawer {{
    position: absolute; right: 36px; top: 12px; width: 210px;
    padding: 10px; background: #fff;
    border: 1px solid #dbe3ec; border-radius: 10px;
    box-shadow: 0 12px 32px rgba(15,23,42,0.18);
    opacity: 0; visibility: hidden; transform: translateX(12px);
    transition: opacity 0.16s ease, transform 0.16s ease, visibility 0.16s;
  }}
  .obj-drawer.is-open {{
    opacity: 1; visibility: visible; transform: none;
  }}
  .obj-list {{ display: flex; flex-direction: column; gap: 8px; }}
  .obj-item {{ border-bottom: 1px solid #eef2f7; padding-bottom: 7px; }}
  .obj-item:last-child {{ border-bottom: none; padding-bottom: 0; }}
  .obj-item-head {{
    display: flex; align-items: baseline; justify-content: space-between; gap: 8px;
    font-size: 11.5px; font-weight: 600; color: #0f172a;
  }}
  .obj-item-box {{
    font-weight: 400; color: #64748b; font-size: 11px;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }}
  .obj-item-time {{ flex: 0 0 auto; color: #94a3b8; font-size: 10.5px; font-weight: 400; }}
  .obj-item-target {{
    margin-top: 2px; display: flex; align-items: baseline; gap: 6px; flex-wrap: wrap;
    font-size: 11px; color: #475569;
  }}
  .obj-item-kind {{ color: #94a3b8; font-size: 10px; }}
  .obj-item-ref {{
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    overflow-wrap: anywhere;
  }}
  .obj-item-empty {{ margin-top: 2px; font-size: 10.5px; color: #94a3b8; }}
  .filter-group {{ display: flex; flex-direction: column; gap: 6px; }}
  .filter-label {{
    font-size: 10px; color: #94a3b8; letter-spacing: 0.1em;
    text-transform: uppercase;
  }}
  .seg {{
    display: inline-flex; gap: 4px; padding: 4px;
    background: #eef2f7; border-radius: 10px;
  }}
  .seg-item {{
    display: inline-flex; align-items: center; gap: 8px;
    padding: 7px 18px; border-radius: 7px;
    font-size: 13px; color: #475569; text-decoration: none;
    border: none; background: transparent; cursor: pointer;
    font-family: inherit;
  }}
  .seg-item:hover {{ background: rgba(255, 255, 255, 0.75); }}
  .seg-item.active {{
    background: #0f766e; color: white; font-weight: 600;
  }}
  .seg-item.disabled {{ color: #94a3b8; cursor: not-allowed; }}
  .seg-item.disabled:hover {{ background: transparent; }}
  .seg-flag {{ font-size: 10px; opacity: 0.7; }}
  .seg-count {{
    font-size: 11px; opacity: 0.65; font-variant-numeric: tabular-nums;
    padding: 1px 6px; border-radius: 999px; background: rgba(148, 163, 184, 0.22);
  }}
  .seg-item.active .seg-count {{
    background: rgba(255, 255, 255, 0.22);
  }}
  .filter-note {{
    font-size: 11px; line-height: 1.55; color: #64748b;
    padding: 7px 9px; max-width: 640px;
    background: #eef2f7; border-radius: 7px;
  }}

  /* ===== 总览页：整页不滚，三栏各自滚 =====
     以前总览页让**整页**滚：中栏的地图很长，滚一次就到底。
     但整页一滚，左栏的任务列表和右栏的轨迹跟着一起动——
     读者想盯着某只盒子的轨迹看 op 顺序，一滚就没了。
     改成：**整页锁高**，左栏 / 中栏 / 右栏各自内部滚。

     跟单盒详情页是同一套结构（那边早就这么做了）：
     body 锁成一屏 → .page-body 填满剩下的高度 → 三栏等高 → 各栏自己滚。

     **宽屏才这么做**：窄屏（≤760px）三栏叠成一行，
     再锁高就变成三个小滚动条挤在一屏，手机上没法用。
  */
  @media (min-width: 761px) {{
    body:not(.single-box) {{
      height: 100vh; overflow: hidden;
      display: flex; flex-direction: column;
    }}
    /* 头部占它自己那份，剩下的高度全给 .page-body */
    body:not(.single-box) .page-body {{
      flex: 1 1 auto; min-height: 0;
      align-items: stretch;
      /* **两侧栏 = 中栏的 1/3**（1fr : 3fr : 1fr）。
         为什么是这个比：两侧栏是**读数**（有哪些任务在飞 / 刚才跑了哪几步），
         中栏是**画面**。以前两侧栏是写死的 232 / 280px，
         视口一变它们跟中栏的比例就乱跳——宽屏上中栏越拉越宽，
         两侧栏却纹丝不动，于是「图旁边两堵窄墙」。
         按比例分，三栏在任何视口下都是同一个关系：
         画面占 3 份，两侧读数各占 1 份。 */
      display: grid;
      grid-template-columns: 1fr 3fr 1fr;
      gap: 20px;
    }}
    /* 网格列默认 min-width:auto（不许比内容窄）——
       任务标题那种长文本会把侧栏顶宽，整页就被撑出横向滚动。
       三列都放开 min-width，才真的按 1:3:1 分。 */
    body:not(.single-box) .sidebar,
    body:not(.single-box) #content,
    body:not(.single-box) .rail {{ min-width: 0; }}
    /* 两侧栏：跟中栏一样高，三栏才是一屏。
       页面不滚了，吸顶就没有意义——留着 sticky 只会让偏移量
       在某些浏览器里把栏拉下来一点。 */
    body:not(.single-box) .sidebar,
    body:not(.single-box) .rail {{
      max-height: 100%;
      min-height: 0;
    }}
    /* 左栏要是**定位基准**——浮窗（.composer-pop）挂在它的底部。
       sticky 在这里没有意义（页面不滚），换成 relative 更干净。
       但 **top 必须一起清掉**：relative 也认 top，
       留着 sticky 那句 top: calc(头高 + 14px) 会把整条栏往下推
       ——底部那枚浮钮就被推出视口了。 */
    body:not(.single-box) .sidebar {{ position: relative; top: auto; }}
    body:not(.single-box) .rail {{ position: static; }}
    /* 左栏：上面的任务列表 + 底部的浮钮；列表自己滚 */
    body:not(.single-box) .sidebar {{
      gap: 10px;
    }}
    body:not(.single-box) .sidebar-body {{
      display: flex; flex-direction: column;
      flex: 1 1 auto; min-height: 0;
    }}
    body:not(.single-box) .sidebar-foot {{
      flex: 0 0 auto;
      display: flex; justify-content: flex-end;
      padding-top: 2px;
    }}
    body:not(.single-box) .side-group {{
      display: flex; flex-direction: column;
      flex: 1 1 auto; min-height: 0;
    }}
    body:not(.single-box) .side-list {{
      flex: 1 1 auto; min-height: 0;
      overflow-y: auto; padding-right: 2px;
    }}
    /* 中栏 = 一段可滚画面（筛选条在画面左边的条里，输入框在左栏底部的浮钮里） */
    body:not(.single-box) #content {{
      display: flex; flex-direction: column;
      overflow: hidden; min-height: 0;
      /* 筛选抽屉的定位基准：它浮在中栏左边缘，不跟着画面走 */
      position: relative;
    }}
    body:not(.single-box) .content-scroll {{
      flex: 1 1 auto; min-height: 0;
      overflow-y: auto; padding-right: 4px;
    }}
  }}

  /* ===== 提交任务（左栏底部的浮钮 + 浮窗）=====
     它是总览页的**自然语言投料口**：写一句业务需求，
     投给当前范围里「吃自然语言」的那只盒。

     **为什么在左栏**：左栏是**任务管理**那栏——「提交任务」是任务管理的一个
     动作，挂在地图那栏底下是名不副实。搬过来还顺带把中栏的 105px 让给图
     （图是按可视高度卡满的，让出去就大一圈）。

     **为什么在底部、是浮窗**：
     - 放在**顶上**像「一个空输入框占着栏头」——栏头该回答的是
       「这一栏是什么」，不是一个按钮；
     - 放在**底部**才是「随时可以提一件事」的位置（跟聊天窗口一样）；
     - 交互区是**浮窗**（盖在任务列表上），不是把列表推下去：
       推下去 = 列表少一屏，而且输入时读者看不到自己写的字。
     浮窗开着的时候**不挤任何东西**：中栏的 105px 照样让给图。
  */
  .composer-fab {{
    display: inline-flex; align-items: center; gap: 6px;
    appearance: none; cursor: pointer; font-family: inherit;
    padding: 7px 13px; border-radius: 999px;
    border: 1px solid #0f766e; background: #0f766e; color: #fff;
    font-size: 12.5px; font-weight: 600; line-height: 1.2;
    box-shadow: 0 2px 10px rgba(15,118,110,0.22);
  }}
  .composer-fab:hover {{ background: #115e59; }}
  .composer-fab:focus-visible {{ outline: 2px solid #0f766e; outline-offset: 2px; }}
  .composer-fab .composer-fab-icon {{ font-size: 14px; line-height: 1; }}
  /* 浮窗：定位在左栏底部（浮钮的正上方），盖住任务列表的一角。
     故意让它**探出左栏右边**一点——232px 宽的栏里塞一个对话框太挤。 */
  .composer-pop {{
    position: absolute; left: 14px; bottom: 52px;
    width: 300px; max-width: calc(100vw - 48px);
    z-index: 30;
    padding: 12px;
    background: #fff; border: 1px solid #dbe3ec; border-radius: 12px;
    box-shadow: 0 14px 34px rgba(15,23,42,0.20);
    opacity: 0; visibility: hidden; transform: translateY(6px);
    transition: opacity 0.16s ease, transform 0.16s ease, visibility 0.16s;
  }}
  .composer-pop.is-open {{
    opacity: 1; visibility: visible; transform: none;
  }}
  .composer-head {{
    display: flex; flex-direction: column; gap: 2px;
    margin-bottom: 8px;
  }}
  .composer-label {{
    font-size: 10px; color: #94a3b8; letter-spacing: 0.1em;
    text-transform: uppercase; font-weight: 600;
  }}
  .composer-target {{ font-size: 12px; color: #475569; }}
  .composer-target-sub {{ color: #94a3b8; font-size: 11px; }}
  /* 窄栏里上下排：输入框一行、投递按钮一行 */
  .composer-row {{ display: flex; flex-direction: column; gap: 8px; }}
  .composer-text {{
    width: 100%; min-width: 0; box-sizing: border-box;
    font-family: inherit; font-size: 13px; line-height: 1.6;
    color: #0f172a;
    padding: 8px 10px; border: 1px solid #dbe3ec; border-radius: 8px;
    background: #fff; resize: vertical;
  }}
  .composer-text:focus {{ outline: 2px solid #0f766e; outline-offset: 1px; }}
  .composer-text:disabled {{ background: #f8fafc; color: #94a3b8; }}
  .composer-send {{
    align-self: stretch;
    font-family: inherit; font-size: 13px; font-weight: 600;
    padding: 8px 18px; border-radius: 8px; cursor: pointer;
    border: 1px solid #0f766e; background: #0f766e; color: #fff;
  }}
  .composer-send:hover:enabled {{ background: #115e59; }}
  .composer-send:disabled {{ opacity: 0.45; cursor: not-allowed; }}
  .composer-note {{
    margin-top: 7px; font-size: 11.5px; line-height: 1.55; color: #64748b;
  }}
  .composer-note.ok {{ color: #15803d; }}
  .composer-note.err {{ color: #b91c1c; }}
  .composer-note.warn {{ color: #b45309; }}

  /* ===== Tables ===== */
  table {{
    width: 100%; border-collapse: collapse; background: white;
    border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden;
    box-shadow: 0 2px 8px rgba(0,0,0,0.04);
  }}
  th, td {{ padding: 8px 12px; text-align: left; font-size: 13px; border-bottom: 1px solid #f1f5f9; }}
  th {{ background: #f1f5f9; font-weight: 600; color: #475569; }}
  tr:last-child td {{ border-bottom: none; }}
  .status-completed {{ color: #2563eb; }}
  .status-failed {{ color: #dc2626; }}
  .acc-accepted {{ color: #16a34a; font-weight: 600; }}
  .acc-rejected {{ color: #dc2626; font-weight: 600; }}
  .acc-pending {{ color: #64748b; }}
  .empty {{
    color: #94a3b8; font-style: italic; padding: 16px;
    background: white; border: 1px solid #e2e8f0; border-radius: 8px;
    text-align: center;
  }}

  /* ===== BeeBox 边界（中间整块区域就是履约盒子） ===== */
  .beebox-frame {{
    border: 2px solid #475569; border-radius: 16px;
    background: rgba(255,255,255,0.45);
    box-shadow: 0 4px 16px rgba(15,23,42,0.06);
  }}
  .beebox-nameplate {{
    display: flex; align-items: baseline; gap: 20px; flex-wrap: wrap;
    padding: 12px 20px; border-bottom: 1.5px solid #64748b;
  }}
  .beebox-nameplate .name {{ font-size: 16px; }}
  .beebox-nameplate .spec {{ display: flex; gap: 18px; margin-top: 0; flex-wrap: wrap; }}
  .beebox-nameplate .spec-row {{ display: flex; gap: 6px; font-size: 10px; line-height: 1.8; }}
  .beebox-nameplate .spec-row .k {{ width: auto; text-align: left; padding-right: 0; }}
  /* 接线一行：这只盒子在流程里的位置（上游 → 本盒 → 下游）。
     本盒自己那截加粗加重——读者要能一眼找到「我这一只」。 */
  .spec-row .v.wire {{ font-weight: 400; }}
  .spec-row .wire-me {{ color: #b45309; font-weight: 700; }}
  /* ===== 单盒视图：允许整页纵向滚动 =====
     以前这里是 `height:100vh; overflow:hidden` 的整页锁高，理由是
     「四栏 + 底座一屏看完」。现在底座换成**盒子目录卡**（消费契约 /
     产出契约 / 实测指标三段），内容一多，硬锁就把底座压扁——挤成一团、
     字段名被裁，读不出「它吃什么、吐什么」。
     所以改成正常文档流：页面可滚，四栏保底高度不变，
     目录卡整块落在四栏下面，不跟四栏抢高度。

     四栏本身仍然自己内部滚动（产出可能很长），页面不动的是**栏**不是页。 */
  @media (min-width: 1461px) {{
    body.single-box {{
      height: auto; min-height: 100vh; overflow: visible;
      display: block;
      padding: 16px 28px; box-sizing: border-box;
    }}
    /* 单盒详情页的头部卡片要**比总览页更薄**：padding 从 14px 收到 8px、
       圆角描边还在，省下的高度直接给下面那四栏。 */
    body.single-box .page-head {{
      margin-bottom: 10px; padding: 8px 14px;
    }}
    body.single-box h1 {{ font-size: 22px; margin-bottom: 3px; }}
    body.single-box #content {{ display: block; }}
    body.single-box #content > .section {{ display: block; margin-bottom: 0; }}
    body.single-box .beebox-frame {{ display: block; }}
    body.single-box .beebox-nameplate {{ padding: 8px 20px; }}
    /* 四栏要一个**明确的高度**：产出内容再多也不把栏撑长，
       超出部分各自内部滚动。 */
    body.single-box .beebox-body {{
      height: clamp(420px, 62vh, 620px); padding: 12px 14px 10px;
    }}
    /* 四栏要能被压扁。grid item 默认不许缩到内容高度以下，不给 min-height:0
       的话矮屏上内容直接溢出、压到目录卡上。
       溢出内容由各栏自己收：投料框 / 判据区 / 产出槽本来就是内部滚动。 */
    body.single-box .beebox-body > * {{ min-height: 0; }}
    body.single-box .port, body.single-box .lane, body.single-box .lane-acc {{
      overflow: hidden;
    }}
    body.single-box .lane-title, body.single-box .lane-ops {{
      flex: 0 0 auto;
    }}
    /* 工位图吃掉 BEELINE 栏剩下的高度，不撑高整栏。
       svg 是 width:100% + height:auto，max-height 让它按比例缩，
       preserveAspectRatio="xMidYMid meet" 居中留白。 */
    body.single-box #box2d-stage {{ flex: 1 1 auto; min-height: 0; }}
    body.single-box #box2d-stage svg {{ max-height: 100%; }}
    body.single-box #acc-stage {{ flex: 0 0 auto; }}
    body.single-box #acc-stage svg {{ max-height: 16vh; }}
  }}
  /* ===== BOX CONTEXT：盒子目录卡 =====
     这张卡是这只盒子的**索引条目**：它吃什么、吐什么、跑得怎么样——
     像图书馆目录卡那样一条条对着看。

     它跟四栏不是先后关系，是依赖关系——四栏同时引用它，
     没有哪一栏排在它前面或后面。所以它不是第五栏：
     摆成第五个并列项，等于谎称「投料 → 算 → 判 → 出 → 目录卡」这条链
     里目录卡排在最后一步，可它根本不在这条链上。

     定位（协作边界 / 价值流 / 角色 / 接线）在**门牌**上，不在这儿——
     同一份信息两处各留一份，迟早对不上。 */
  .ctx-band {{
    /* 一张白底描边的卡：跟四栏的端口同一种表面，读成「这只盒子的档案」 */
    margin: 0 16px 16px; padding: 13px 20px 15px;
    background: #fff; border: 1px solid #dbe3ec; border-radius: 12px;
    box-shadow: 0 2px 10px rgba(15,23,42,0.05);
  }}
  .ctx-head {{
    font-size: 9px; font-weight: 700; color: #64748b;
    letter-spacing: 0.9px; margin-bottom: 10px;
  }}
  .ctx-cols {{ display: grid; grid-template-columns: 1fr 1.35fr; gap: 22px; }}
  @media (max-width: 1080px) {{ .ctx-cols {{ grid-template-columns: 1fr; gap: 9px; }} }}
  /* 一栏一节：左边一条竖线当分隔，像目录卡的条目栏 */
  .ctx-sec {{ border-left: 2px solid #e2e8f0; padding-left: 12px; }}
  .ctx-line {{ margin-bottom: 6px; }}
  .ctx-line:last-child {{ margin-bottom: 0; }}
  /* 履约度量：声明（target）跟实测（actual）并排。
     排版原则：actual 是 None 时画成「未测」，绝不能画成 0——
     0 是差，「还没测过」是没有，两回事。 */
  .ctx-metrics {{
    margin-top: 11px; padding-top: 9px;
    border-top: 1px dashed #cbd5e1;
  }}
  .ctx-metrics-k {{ margin-bottom: 6px; }}
  .ctx-metric-row {{ display: flex; flex-wrap: wrap; gap: 7px; }}
  .ctx-metric {{
    display: flex; align-items: baseline; gap: 6px;
    padding: 3px 8px; border-radius: 5px;
    background: rgba(255,255,255,0.62); border: 1px solid #dbe2ea;
  }}
  .ctx-metric .ctx-mk {{ font-size: 10px; color: #475569; }}
  .ctx-metric .ctx-ma {{
    font-size: 12px; font-weight: 700; color: #0f172a;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }}
  .ctx-metric .ctx-mt {{ font-size: 9px; color: #94a3b8; }}
  .ctx-metric.off .ctx-ma {{ color: #b45309; }}
  .ctx-metric.untested .ctx-ma {{ color: #b45309; font-weight: 500; }}
  .ctx-k {{ font-size: 9px; color: #94a3b8; letter-spacing: 0.5px; margin-bottom: 3px; }}
  .ctx-v {{
    font-size: 11px; color: #0f172a; line-height: 1.65;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    word-break: break-word;
  }}
  .ctx-note {{ font-size: 10px; color: #64748b; }}
  /* 四栏：TASK IN · BEELINE · ARTIFACTS OUT · ACCEPTANCE。
     产出口排在验收前面：先明确产物，再判它过不过，交付受控。
     验收是终点判定（菱形在最后），不是中途关卡——因为它确实没在拦：
     REJECTED 的产出照样渲染在产出口，被禁用的是验收栏里的接力口。 */
  .beebox-body {{
    display: grid;
    /* 四栏各自回答一个问题，互不重叠：投什么 / 怎么算 / 算出什么 / 过没过、能不能交。
       验收栏最后一道也承担接力口（判完才谈交付），比产出口窄一点就够。 */
    grid-template-columns:
      minmax(186px, 0.95fr) minmax(300px, 1.65fr)
      minmax(196px, 1.00fr) minmax(186px, 0.88fr);
    gap: 12px;
    align-items: stretch; padding: 16px;
    /* 固定盒高：产出内容再多也不把盒子撑长，超出部分各自内部滚动。
       clamp 让矮屏不至于溢出。 */
    height: clamp(380px, 62vh, 560px);
  }}
  .beebox-body > * {{ min-width: 0; }}
  @media (max-width: 1460px) {{
    /* 四栏并排在笔记本屏上会把 BEELINE 的 560 画布压扁 → 2x2 换行。
       盒高放开，否则两行端口撑破格。 */
    .beebox-body {{ grid-template-columns: 1fr 1fr; height: auto; row-gap: 12px; }}
    #box2d-stage, #acc-stage {{ max-width: 600px; margin: 0 auto; }}
  }}
  @media (max-width: 1080px) {{
    /* 单列堆叠时不能沿用固定盒高：三个端口会挤在一格里并溢到盒外 */
    .beebox-body {{ grid-template-columns: 1fr; height: auto; }}
    #task-payload {{ min-height: 200px; max-height: 320px; }}
    .lane {{ padding-bottom: 8px; }}
    /* 单列时整栏通宽，闸跟着撑大会白占掉半屏；钉死成一颗菱形的尺寸 */
    #acc-stage {{ max-width: 240px; }}
  }}
  .port {{
    background: white; border: 1px solid #e2e8f0;
    border-radius: 10px; padding: 14px; align-self: stretch;
    display: flex; flex-direction: column;
    box-shadow: 0 2px 8px rgba(0,0,0,0.05);
  }}
  /* 中间 BEELINE 流水线框：跟两侧端口对齐，视觉上把盒内工位围起来 */
  .lane {{
    border: 1px dashed #7c93ad; border-radius: 10px; padding: 10px 10px 4px;
    background: rgba(255,255,255,0.55);
    display: flex; flex-direction: column; align-self: stretch;
  }}
  .lane-title {{
    font-size: 11px; font-weight: 700; color: #64748b;
    letter-spacing: 0.8px; margin-bottom: 6px; text-align: center;
  }}
  .lane-ops {{
    font-size: 10px; color: #94a3b8; text-align: center;
    margin-top: 4px; word-break: break-word; line-height: 1.6;
  }}
  /* ACCEPTANCE 栏：跟 BEELINE 同级，但形态刻意不同——边界是实线不是虚线。
     虚线框读起来是「流水线的一段」，而它不是：它是对整条流水线下结论的
     一个判定面，判完了产出才准出 OUT。 */
  .lane-acc {{
    border: 1px solid #d8a23a; border-radius: 10px; padding: 10px 10px 8px;
    background: rgba(255,251,235,0.55);
    display: flex; flex-direction: column; align-self: stretch;
  }}
  .lane-acc .lane-title {{ color: #b45309; }}
  /* 交接方向不靠尖角交代。栏从左到右 IN → BEELINE → OUT → ACCEPTANCE
     本身就在讲顺序，再挂一个指着左边的三角形只是把同一件事说第二遍，
     而且换行布局下它指空、宽屏下它像块渲染毛刺。 */
  .acc-detail {{ flex: 1; min-height: 0; overflow-y: auto; }}
  .acc-hint {{ font-size: 10px; color: #a16207; line-height: 1.7; }}
  .acc-hint code {{
    background: #fef3c7; padding: 0 3px; border-radius: 3px;
    font-size: 9px; color: #92400e;
  }}
  .port-title {{
    font-size: 11px; font-weight: 700; color: #64748b;
    letter-spacing: 0.8px; margin-bottom: 10px;
  }}
  /* 只命中投料口那个 task_type 下拉；产出口里的 type 下拉在更深层，
     被这里 width:100% 命中会把整行撑满、把需求描述挤没。 */
  .port > select {{
    flex: 1 1 auto; min-width: 0; box-sizing: border-box; padding: 6px 8px; margin-bottom: 8px;
    border: 1px solid #cbd5e1; border-radius: 6px; font-size: 13px; background: white;
  }}
  /* 任务类型这一行：label 在左，控件在右。
     只有一个 task 时不画下拉——一个没有第二个选项的 select 是纯装饰，
     还会让人以为能选。改成静态文本，隐藏 input 保住 #task-type 的取值。 */
  .task-type-row {{
    display: flex; align-items: center; gap: 8px; margin-bottom: 8px;
  }}
  .task-type-label {{
    font-size: 11px; color: #64748b; white-space: nowrap; flex: 0 0 auto;
  }}
  .task-type-static {{
    flex: 1 1 auto; min-width: 0; font-size: 13px; color: #334155;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    padding: 6px 8px; background: #f8fafc;
    border: 1px dashed #cbd5e1; border-radius: 6px;
  }}
  /* ===== media 投料口：图片，不是文字 =====
     后端按 schema 里 media="image" 的字段声明切成这个形态。
     前端只负责收图 → data URL，不解释这张图是什么（那是盒子的事）。 */
  /* media-intake 的 margin-bottom 不是可有可无的：投料口里每个可伸展的
     块都自带 8px 下边距（#task-payload、.task-type-row、.port > select），
     .port 自己是 flex column 但没设 gap，间距全靠各块自己让。
     唯独这里忘了给，按钮行就贴着虚线框底边——一个大的点击目标和一个
     动作按钮挨在一起，会被读成同一个控件。 */
  /* **图片区按内容高度，不被下面的表单挤扁**（2026-11-02 修）。
     以前这里是 `flex: 1 1 auto; min-height: 0`——意思是「有多余空间就撑满，
     不够就缩到 0」。加上表单之后高度不够了：图片区被压扁，
     而它里面的字（标题、拍照按钮、格式提示）照着原样画出来，
     于是**溢出压住了下面的表单**——两个控件叠在一起，谁也点不着。
     缩到 0 还得靠 `min-height: 0` 才做得到，所以这不是溢出被裁掉，
     是溢出**画在了别人身上**。
     现在：图片区 `flex: 0 0 auto`（按内容高度，谁也不许压它），
     表单区 `flex: 1 1 auto` + 自己内部滚动（空间让给它，不够就滚）。 */
  .media-intake {{ flex: 0 0 auto; display: flex; flex-direction: column; gap: 8px; margin-bottom: 8px; }}
  .media-drop {{
    flex: 0 0 auto; display: flex; flex-direction: column; align-items: center;
    justify-content: center; gap: 8px; text-align: center;
    border: 1.5px dashed #cbd5e1; border-radius: 8px;
    background: #f8fafc; padding: 18px; cursor: pointer;
  }}
  .media-drop.hot {{ border-color: #2563eb; background: #eff6ff; }}
  .media-drop.filled {{ display: none; }}
  .media-drop-title {{ font-size: 13px; color: #334155; font-weight: 600; }}
  .media-drop-hint {{ font-size: 12px; color: #64748b; }}
  .media-drop-limit {{ font-size: 11px; color: #94a3b8; }}
  .media-drop kbd {{
    font-size: 11px; padding: 1px 5px; border-radius: 4px;
    background: #fff; border: 1px solid #cbd5e1;
  }}
  /* 「拍照」是手机上最常用的那条路（作业本就在桌上），
     拖拽和 ⌘V 粘贴是桌面那条路——两条都得摆出来，
     只摆一条就等于把另一半用户赶到「先去相册存一张再传」去。 */
  .media-actions {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
  .media-cam-btn {{
    font-size: 13px; font-weight: 600; cursor: pointer;
    padding: 6px 14px; border-radius: 8px;
    border: 1px solid #2563eb; background: #eff6ff; color: #1d4ed8;
  }}
  .media-cam-btn:hover {{ background: #dbeafe; }}
  .media-cam-note {{ font-size: 11px; color: #94a3b8; }}
  /* 照片之外的事实：表单。放在图片控件下面——
     「拍一张 + 补一句」是一条动作，分成两屏就断了。 */
  /* 表单区吃掉剩下的高度，自己内部滚动。
     滚动的是**这一块**，不是整栏——「履约」按钮要一直看得见、按得到。 */
  .media-fields {{
    flex: 1 1 auto; min-height: 0; overflow-y: auto;
    display: flex; flex-direction: column; gap: 8px; margin-bottom: 8px;
    padding-right: 2px;
  }}
  .media-fields[hidden] {{ display: none; }}
  .mf-title {{ font-size: 11px; color: #64748b; }}
  /* 「只拍一张」是主路径：照片之外的那些格子**默认收起来**。
     摊开十行输入框，投料口看着就像一张表——而它不是表，
     它是「拍一张照」的第一步。 */
  .mf-more {{ border-top: 1px dashed #e2e8f0; padding-top: 6px; }}
  .mf-more > summary {{
    font-size: 11px; color: #64748b; cursor: pointer; list-style: none;
  }}
  .mf-more > summary::before {{ content: '＋ '; color: #94a3b8; }}
  .mf-more[open] > summary::before {{ content: '－ '; }}
  .mf-more > summary::-webkit-details-marker {{ display: none; }}
  .mf-rows {{ display: flex; flex-direction: column; gap: 8px; margin-top: 8px; }}
  .mf-row {{
    display: grid; grid-template-columns: 96px 1fr; gap: 6px 8px;
    align-items: center;
  }}
  .mf-label {{ font-size: 12px; color: #334155; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .mf-input {{
    font-size: 12px; padding: 5px 8px; border-radius: 6px;
    border: 1px solid #cbd5e1; background: #fff; color: #0f172a;
    width: 100%; box-sizing: border-box;
  }}
  .mf-area {{ resize: vertical; min-height: 34px; }}
  .mf-flag {{ font-size: 10px; color: #94a3b8; grid-column: 2; }}
  .mf-flag.req {{ color: #b45309; }}
  /* 描述**占满整行**：挤在输入框那一列的话，窄栏里它只剩三四个字宽，
     一句话要竖着排七八行——那不是提示，是噪声。 */
  .mf-desc {{ font-size: 10px; color: #94a3b8; grid-column: 1 / -1; }}
  /* ===== receipt 视图：小票 =====
     金额区用等宽右对齐——对账时要看的是小数点在哪一位。 */
  .rc-head {{ display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 6px; }}
  .rc-meta-item {{ font-size: 11px; color: #475569; }}
  .rc-meta-item b {{ color: #94a3b8; font-weight: 400; margin-right: 4px; }}
  .rc-lowconf {{
    font-size: 11px; color: #b45309; background: #fffbeb;
    border: 1px solid #fde68a; border-radius: 6px; padding: 4px 8px; margin-bottom: 8px;
  }}
  .rc-table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
  .rc-table th {{
    text-align: left; font-weight: 600; color: #64748b; font-size: 10px;
    border-bottom: 1px solid #e2e8f0; padding: 3px 6px;
  }}
  .rc-table td {{ padding: 3px 6px; border-bottom: 1px solid #f1f5f9; }}
  .rc-no {{ color: #94a3b8; width: 26px; }}
  .rc-num {{ text-align: right; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  /* 折扣：暖色 + 略小。冷灰会和「没读出来」的 — 长得像，
     绿又会跟「这条判据过了」撞色——它是「这行打过折」，
     不是任何一种判定结果。 */
  .rc-disc {{ color: #b45309; font-size: 10px; white-space: nowrap; }}
  .rc-disc:empty {{ background: transparent; }}
  /* 「优惠 2.60（含在合计里）」——不标出来的话，用户拿 39.70 减 2.60
     算出 37.10，跟实付对不上，以为盒子算错了。 */
  .rc-incl {{ font-style: normal; font-size: 9px; color: #b45309; margin-left: 4px; }}
  .rc-empty {{ text-align: center; color: #94a3b8; padding: 10px; }}
  .rc-sum {{
    margin-top: 8px; display: flex; flex-direction: column; align-items: flex-end;
    gap: 2px; font-size: 12px;
  }}
  .rc-sum > div {{ display: flex; gap: 10px; color: #475569; }}
  .rc-sum b {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; min-width: 72px; text-align: right; }}
  .rc-total {{ color: #0f172a; font-weight: 700; border-top: 1px solid #e2e8f0; padding-top: 3px; }}
  /* ===== math_review 视图：错题训练卡 =====
     这张卡是给家长看的，只有两个问题：**错在哪**、**接下来练什么**。
     所以顺序固定：错题清单 → 训练方案。得分率只是附注——
     读不出来就写「没有得分率」，不摆一个 0.00 装成算过。 */
  .mr-head {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; margin-bottom: 6px; }}
  .mr-count {{ font-size: 14px; font-weight: 700; color: #0f172a; }}
  .mr-chip {{
    font-size: 10px; color: #475569; background: #f1f5f9;
    border: 1px solid #e2e8f0; border-radius: 999px; padding: 1px 8px;
  }}
  .mr-summary {{ font-size: 12px; color: #334155; margin: 2px 0 8px; }}
  .mr-note {{
    font-size: 11px; color: #b45309; background: #fffbeb;
    border: 1px solid #fde68a; border-radius: 6px; padding: 4px 8px; margin-bottom: 8px;
  }}
  .mr-sec {{ font-size: 12px; font-weight: 600; color: #0f172a; margin: 10px 0 4px; }}
  .mr-table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
  .mr-table th {{
    text-align: left; font-weight: 600; color: #64748b; font-size: 10px;
    border-bottom: 1px solid #e2e8f0; padding: 3px 6px;
  }}
  .mr-table td {{ padding: 4px 6px; border-bottom: 1px solid #f1f5f9; vertical-align: top; }}
  .mr-no {{ color: #94a3b8; width: 26px; }}
  .mr-q {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: #0f172a; }}
  .mr-wrong {{ color: #b91c1c; }}
  .mr-right {{ color: #15803d; }}
  .mr-src {{ color: #94a3b8; font-size: 10px; }}
  .mr-note-inline {{ color: #64748b; font-size: 10px; margin-top: 2px; }}
  .mr-tag {{
    font-size: 10px; color: #475569; background: #f1f5f9;
    border-radius: 4px; padding: 1px 6px; white-space: nowrap;
  }}
  .mr-plan {{
    border: 1px solid #e2e8f0; border-radius: 8px; padding: 8px 10px;
    margin-bottom: 8px; background: #f8fafc;
  }}
  .mr-plan-focus {{ font-size: 12px; font-weight: 600; color: #0f172a; }}
  .mr-plan-how {{ font-size: 11px; color: #475569; margin-top: 3px; }}
  .mr-drills {{ margin: 5px 0 0; padding-left: 18px; font-size: 11px; color: #334155; }}
  .mr-min {{ font-size: 10px; color: #94a3b8; margin-left: 6px; }}
  .mr-empty {{ font-size: 11px; color: #94a3b8; padding: 8px 0; }}
  .mr-foot {{ margin-top: 8px; border-top: 1px dashed #e2e8f0; padding-top: 6px; }}
  .link-btn {{
    background: none; border: none; padding: 0; cursor: pointer;
    color: #2563eb; font-size: inherit; text-decoration: underline;
  }}
  /* 预览图**有上限高**：图片区现在是 `flex: 0 0 auto`（按内容高度），
     不给上限的话一张 1400px 高的原图会把整栏撑开。
     object-fit: contain 保证整张图看得见，不裁。 */
  .media-preview {{ flex: 0 0 auto; max-height: 240px; display: flex; flex-direction: column; gap: 6px; }}
  .media-preview img {{
    flex: 0 0 auto; max-height: 200px; width: 100%; object-fit: contain;
    background: #f1f5f9; border: 1px solid #e2e8f0; border-radius: 8px;
  }}
  /* 浏览器画不出的格式（HEIC / AVIF）摆一块说明牌，不要摆一张破图。
     破图会被读成「载了张图但坏了」，实际是「压根没坏，是这个格式
     浏览器解不了」——这两件事得让用户分得清。 */
  .media-nopreview {{
    flex: 0 0 auto; display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 6px; text-align: center;
    background: #f8fafc; border: 1px dashed #cbd5e1; border-radius: 8px;
    padding: 16px; font-size: 12px; color: #64748b;
  }}
  .media-nopreview b {{ color: #334155; font-size: 13px; }}
  .media-meta {{
    display: flex; align-items: center; justify-content: space-between;
    font-size: 11px; color: #64748b;
  }}
  .media-error {{ font-size: 12px; color: #b91c1c; }}
  /* 投料框不给人拖动改大小：盒高固定后，拖一把就破版 */
  #task-payload {{ flex: 1 1 auto; min-height: 0; resize: none; }}
  #artifact-slot {{ flex: 1 1 auto; min-height: 0; overflow: auto; }}
  .trigger-row {{
    display: flex; align-items: center; justify-content: center; gap: 10px;
  }}
  .trigger-btn {{
    min-width: 128px; padding: 7px 22px;
    border: none; border-radius: 6px; font-size: 12px;
    background: linear-gradient(135deg, #2563eb, #1d4ed8);
    color: white; cursor: pointer; font-weight: 600;
  }}
  .ghost-btn {{
    padding: 7px 12px; border: 1px dashed #cbd5e1; border-radius: 6px;
    font-size: 11px; background: transparent; color: #64748b; cursor: pointer;
  }}
  .ghost-btn:hover {{ border-color: #94a3b8; color: #334155; }}
  /* 会连用户自己写的字一起清掉的状态——看着就该多点一下鼠标 */
  .ghost-btn.warn {{ border-color: #fca5a5; color: #b91c1c; }}
  .ghost-btn.warn:hover {{ border-color: #ef4444; color: #991b1b; background: #fef2f2; }}
  .trigger-btn:hover {{ opacity: 0.9; }}
  .trigger-btn:disabled {{ opacity: 0.5; cursor: default; }}
  #task-payload {{
    width: 100%; box-sizing: border-box; padding: 8px; margin-bottom: 8px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 11px; border: 1px solid #cbd5e1; border-radius: 6px;
  }}
  .trigger-result {{ margin-top: 8px; font-size: 12px; color: #475569; min-height: 16px; word-break: break-all; }}
  .trigger-result.ok {{ color: #16a34a; font-weight: 600; }}
  .trigger-result.err {{ color: #dc2626; font-weight: 600; }}

  /* 盒子内部：2D 流水线（矩形工位 + 状态灯 + 方向箭头 + task 令牌） */
  .port-2d {{ fill: #0f172a; stroke-width: 4; }}
  .port-in-2d {{ stroke: #f59e0b; }}
  .port-out-2d {{ stroke: #14b8a6; }}
  .port-label {{ font-size: 9px; fill: #94a3b8; text-anchor: middle; letter-spacing: 1px; }}
  .op-node .station {{ fill: #ffffff; stroke: #94a3b8; stroke-width: 1.4; transition: all 0.25s; }}
  .op-node .lamp {{ fill: #cbd5e1; transition: fill 0.25s; }}
  .op-node text {{ fill: #64748b; transition: fill 0.25s; }}
  .op-node.active .station {{ fill: #dbeafe; stroke: #2563eb; stroke-width: 2; }}
  .op-node.active .lamp {{ fill: #2563eb; }}
  .op-node.active text {{ fill: #1d4ed8; font-weight: 700; }}
  .op-node.done .station {{ fill: #dcfce7; stroke: #16a34a; }}
  .op-node.done .lamp {{ fill: #16a34a; }}
  .op-node.done text {{ fill: #15803d; }}
  .op-node.failed .station {{ fill: #fee2e2; stroke: #dc2626; stroke-width: 2; }}
  .op-node.failed .lamp {{ fill: #dc2626; }}
  .op-node.failed text {{ fill: #b91c1c; font-weight: 700; }}
  .op-link {{ stroke: #cbd5e1; stroke-width: 1.5; }}
  .op-label {{ font-size: 10px; text-anchor: middle; }}
  .token-2d {{ transition: transform 0.32s ease; }}
  .token-2d rect {{
    fill: #f59e0b; stroke: #ffffff; stroke-width: 1.5;
    filter: drop-shadow(0 0 5px rgba(245,158,11,0.8));
  }}

  /* artifacts 出口卡片 */
  .artifact-card {{
    border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 12px;
    font-size: 12px; background: #f8fafc;
  }}
  .artifact-badge {{
    display: inline-block; padding: 2px 10px; border-radius: 10px;
    font-size: 11px; font-weight: 700; letter-spacing: 0.5px; margin-bottom: 6px;
  }}
  .badge-accepted {{ background: #dcfce7; color: #15803d; }}
  .badge-rejected {{ background: #fee2e2; color: #b91c1c; }}
  .rej-why {{
    font-size: 11px; color: #b91c1c; background: #fff7ed;
    border: 1px solid #fed7aa; border-radius: 6px;
    padding: 5px 8px; margin: 6px 0; line-height: 1.6;
  }}
  /* 需求集（捕获盒产出）+ type 人工确认 */
  .rs-pack {{ margin-top: 8px; border-top: 1px dashed #e2e8f0; padding-top: 8px; }}
  .rs-head {{ font-size: 12px; color: #0f172a; font-weight: 600; margin-bottom: 6px; }}
  .rs-checks {{ display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 6px; }}
  .rs-check {{
    font-size: 10px; padding: 2px 6px; border-radius: 4px; border: 1px solid;
  }}
  .rs-check.ok {{ background: #f0fdf4; color: #15803d; border-color: #bbf7d0; }}
  .rs-check.bad {{ background: #fef2f2; color: #b91c1c; border-color: #fecaca; }}
  .rs-check.by {{ background: #f1f5f9; color: #64748b; border-color: #e2e8f0; }}
  .rs-check.warn {{ background: #fffbeb; color: #b45309; border-color: #fde68a; }}
  .rs-degrade {{
    background: #fffbeb; border: 1px solid #fcd34d; color: #92400e;
    padding: 5px 8px; border-radius: 5px; font-size: 11px;
    margin-bottom: 6px; line-height: 1.5;
  }}
  .rs-hint {{ font-size: 10px; color: #94a3b8; margin-bottom: 8px; font-style: italic; }}
  /* 需求文档：给业务方看的那一份（需求集的另一种投影，不是第二份事实） */
  .rd-doc {{ margin-top: 10px; }}
  .rd-doc > summary {{
    cursor: pointer; font-size: 11px; color: #334155; font-weight: 600;
    padding: 5px 8px; border: 1px solid #e2e8f0; border-radius: 6px;
    background: #f8fafc; list-style: none;
  }}
  .rd-doc > summary::-webkit-details-marker {{ display: none; }}
  .rd-doc > summary::before {{ content: '▸ '; color: #94a3b8; }}
  .rd-doc[open] > summary::before {{ content: '▾ '; }}
  .rd-item {{
    margin-top: 6px; padding: 6px 8px; border: 1px solid #e2e8f0;
    border-radius: 6px; background: #ffffff; font-size: 11px; line-height: 1.6;
  }}
  .rd-id {{ font-weight: 700; color: #0f172a; }}
  .rd-type {{
    font-size: 10px; padding: 1px 5px; border-radius: 4px;
    background: #eef2ff; color: #4338ca; margin-left: 4px;
  }}
  .rd-meta {{ color: #64748b; font-size: 10px; margin-top: 2px; }}
  .rd-quote {{ color: #475569; font-size: 10px; margin-top: 2px; }}
  .rd-matrix {{ margin-top: 8px; font-size: 10px; color: #475569; }}
  .rd-matrix table {{ width: 100%; border-collapse: collapse; }}
  .rd-matrix td, .rd-matrix th {{
    border: 1px solid #e2e8f0; padding: 3px 5px; text-align: left; vertical-align: top;
  }}
  .rd-matrix th {{ background: #f8fafc; color: #334155; }}
  /* 流程图：节点 + 边 + 守卫。竖排单链——看板列窄，横排会被挤断 */
  .fg {{ display: flex; flex-direction: column; align-items: stretch; }}
  .fg-node {{
    display: flex; align-items: baseline; gap: 6px; flex-wrap: wrap;
    padding: 5px 8px; border-radius: 6px; font-size: 12px; line-height: 1.5;
    background: #f0fdf4; border: 1px solid #bbf7d0;
  }}
  .fg-node:hover {{ background: #dcfce7; }}
  .fg-seq {{
    flex: 0 0 auto; min-width: 16px; height: 16px; border-radius: 50%;
    background: #16a34a; color: white; font-size: 10px; font-weight: 700;
    display: inline-flex; align-items: center; justify-content: center;
  }}
  .fg-action {{ color: #0f172a; flex: 1 1 140px; min-width: 0; }}
  .fg-tag {{
    flex: 0 0 auto; font-size: 10px; padding: 1px 5px; border-radius: 3px;
    border: 1px solid transparent; line-height: 1.6;
  }}
  .fg-metric {{ background: #eff6ff; border-color: #bfdbfe; color: #1e40af; }}
  .fg-obj {{ background: #faf5ff; border-color: #e9d5ff; color: #6b21a8; }}
  .fg-edge {{ display: flex; align-items: center; gap: 6px; padding-left: 15px; min-height: 18px; }}
  .fg-line {{ width: 2px; height: 18px; background: #86efac; flex: 0 0 auto; }}
  .fg-guard {{
    font-size: 10px; color: #15803d; background: #f0fdf4;
    border: 1px dashed #86efac; border-radius: 3px; padding: 1px 5px; line-height: 1.6;
  }}
  .fg-dangling .fg-line {{ background: repeating-linear-gradient(
    to bottom, #cbd5e1 0 3px, transparent 3px 6px); }}
  .fg-orphan {{ background: #fef2f2; border-color: #fecaca; }}
  .fg-empty {{ font-size: 11px; color: #94a3b8; font-style: italic; }}
  /* ===== ACCEPTANCE 判据区 =====
     判据条改成竖排：验收栏只有 ~200px 宽，横排四段会折成乱麻，
     折行后「哪条没过」反而读不出来。 */
  .ac-summary {{ font-size: 11px; font-weight: 600; margin-bottom: 6px; }}
  .ac-summary.ok {{ color: #15803d; }}
  .ac-summary.bad {{ color: #b91c1c; }}
  .ac-summary.ac-unknown {{ color: #64748b; font-weight: 400; font-style: italic; }}
  .ac-row {{
    display: grid; grid-template-columns: 10px 1fr; gap: 2px 6px;
    padding: 5px 6px; margin-bottom: 4px; border-radius: 5px;
    background: #fff; border: 1px solid #e2e8f0;
    font-size: 11px; line-height: 1.55;
  }}
  .ac-row.ok {{ border-color: #bbf7d0; }}
  .ac-row.bad {{ border-color: #fecaca; background: #fef2f2; }}
  /* n/a 用虚线边 + 全灰：它既没过（不红）也没验（不绿）。
     给它任何一种状态色都会变成在替它表态——「用不上」不等于「没问题」。 */
  .ac-row.na {{ border-color: #e2e8f0; border-style: dashed; }}
  .ac-mark {{ font-weight: 700; }}
  .ac-row.ok .ac-mark {{ color: #16a34a; }}
  .ac-row.bad .ac-mark {{ color: #dc2626; }}
  .ac-row.na .ac-mark {{ color: #94a3b8; }}
  .ac-metric {{
    grid-column: 2; color: #0f172a; font-weight: 600;
    font-family: ui-monospace, monospace; font-size: 10px; word-break: break-all;
  }}
  .ac-rule {{
    grid-column: 2; font-size: 10px; color: #64748b; word-break: break-all;
  }}
  .ac-rule::before {{ content: '判据 '; color: #94a3b8; }}
  .ac-actual {{ grid-column: 2; font-size: 10px; color: #475569; word-break: break-all; }}
  .ac-row.bad .ac-actual {{ color: #b91c1c; font-weight: 600; }}
  /* 「这次用不上」的那几条折起来：它们在照片路径上永远是灰的，
     摊开三行只会让人以为漏验了什么。 */
  .ac-na {{ margin-top: 2px; }}
  .ac-na > summary {{
    font-size: 10px; color: #94a3b8; cursor: pointer; list-style: none;
  }}
  .ac-na > summary::-webkit-details-marker {{ display: none; }}
  .ac-na > summary::before {{ content: '－ '; }}
  .ac-na[open] > summary::before {{ content: '＋ '; }}
  .ac-row.na .ac-actual {{ color: #94a3b8; font-style: italic; }}
  /* 验收闸：菱形，颜色随判定结果走 */
  /* 菱形不挂状态灯：填充色本身就是状态（待机米 / 判定中黄 / 通过绿 / 没过红），
     再塞一个灯就是同一格两套编码，而且令牌 hold 时停在正中，灯躲不开。 */
  .acc-gate .acc-station {{ fill: #fef3c7; stroke: #f59e0b; stroke-width: 1.4; }}
  .acc-gate.done .acc-station {{ fill: #dcfce7; stroke: #16a34a; }}
  .acc-gate.failed .acc-station {{ fill: #fee2e2; stroke: #dc2626; }}
  .acc-gate.active .acc-station {{ fill: #fef9c3; stroke: #eab308; }}
  .acc-gate text.op-label {{ font-size: 8px; font-weight: 700; fill: #92400e; }}
  .acc-gate.done text.op-label {{ fill: #15803d; }}
  .acc-gate.failed text.op-label {{ fill: #b91c1c; }}
  .rs-trace {{ font-size: 10px; color: #94a3b8; font-family: monospace; flex: 0 0 auto; }}
  /* 纯文本投料框（task_schema 全是标量时）——等宽换成正常字体，读着像在写话 */
  #task-payload.payload-text {{
    font-family: inherit; font-size: 13px; line-height: 1.8; color: #0f172a;
  }}
  /* 接力：把本盒产出投给下游盒，避免手工复制粘贴投错方向。
     住在验收栏底部 sticky：判据表再长，放行口也不该被滚出视野。 */
  .relay-bar {{
    display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
    margin-top: 8px; padding-top: 8px; border-top: 1px dashed #e2e8f0;
    position: sticky; bottom: 0; background: rgba(255,251,235,0.96);
  }}
  .relay-btn {{
    font-size: 11px; padding: 5px 10px; border-radius: 6px; cursor: pointer;
    border: 1px solid #2563eb; background: #eff6ff; color: #1d4ed8;
    font-weight: 600;
  }}
  .relay-btn:hover {{ background: #dbeafe; }}
  .relay-btn:disabled {{ opacity: 0.5; cursor: default; }}
  .relay-note {{ font-size: 10px; color: #64748b; }}
  .badge-failed {{ background: #fee2e2; color: #b91c1c; }}
  .artifact-card .tid {{ color: #94a3b8; font-size: 10px; word-break: break-all; }}
  .artifact-card details {{ margin-top: 6px; }}
  .artifact-card summary {{ cursor: pointer; color: #64748b; font-size: 11px; }}
  .artifact-card pre {{
    font-size: 10px; background: white; border: 1px solid #e2e8f0;
    border-radius: 6px; padding: 6px; overflow-x: auto; max-height: 180px;
  }}

  /* DDD 战术设计视图（业务设计盒的产出物 = 业务模型） */
  .ddd-design {{ margin-top: 8px; border-top: 1px dashed #e2e8f0; padding-top: 8px; }}
  .ddd-goal {{ font-size: 11px; color: #475569; font-style: italic; margin-bottom: 8px; }}
  .ddd-group {{ margin-bottom: 8px; }}
  .ddd-pattern {{
    display: inline-block; font-size: 9px; font-weight: 700; letter-spacing: 0.8px;
    padding: 1px 7px; border-radius: 8px; margin-bottom: 4px;
  }}
  .pat-entity {{ background: #dbeafe; color: #1d4ed8; }}
  .pat-specification {{ background: #ede9fe; color: #6d28d9; }}
  .pat-domain_service {{ background: #ccfbf1; color: #0f766e; }}
  .pat-domain_event {{ background: #fef9c3; color: #a16207; }}
  .pat-domain_metric {{ background: #f1f5f9; color: #475569; }}
  .ddd-el {{
    display: flex; justify-content: space-between; align-items: baseline;
    font-size: 11px; padding: 2px 0 2px 4px;
  }}
  .ddd-name {{ color: #0f172a; font-weight: 600; }}
  .ddd-trace {{
    color: #94a3b8; font-size: 10px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }}
</style>
</head>
<body>
  <div class="page-head">
    <div class="head-left">
      <!-- 返回总览：**只有单盒详情页才出现**（render() 按 isSingle 显隐）。
           浏览器的前进/后退能回，但那条路看不见——从网格点进一只盒，
           页面整个换掉，读者不知道「刚才那张网格」还在。 -->
      <a id="back-link" class="back-link" href="/" hidden></a>
      <!-- 抬头 = 平台名（BeeOS）+ 这块画面的角色（Fulfillment Center）。
           不带 "— beeOS Kanban" 后缀：页面上已经写着 BeeOS，
           再在标题里重复一遍，读者只会当成两样东西。 -->
      <h1>BeeOS Fulfillment Center</h1>
    </div>
    <div class="head-right">
      <span class="refresh-tag" id="last-refresh">never</span>
    </div>
  </div>

  <div class="page-body">
    <aside class="sidebar" id="sidebar">
      <!-- 内容区（任务列表）：每轮会重建。
           提交任务的浮钮和浮窗住在**栏的底部**（静态 HTML，不重建）——
           读者正在写的那半句话不能被列表刷新冲掉。 -->
      <div class="sidebar-body" id="sidebar-body"></div>
      <div class="sidebar-foot" id="sidebar-foot">
        <button type="button" class="composer-fab" id="composer-fab"
                data-composer-toggle aria-expanded="false" title="提交任务">
          <span class="composer-fab-icon" aria-hidden="true">＋</span>提交任务
        </button>
      </div>
      <!-- 浮窗：盖在任务列表上，不挤布局 -->
      <div class="composer-pop" id="composer-pop"></div>
    </aside>
    <div id="content">Loading...</div>
    <aside class="rail" id="rail"></aside>
  </div>

<script>
const API = '/api/data';

async function fetchData() {{
  const box = new URLSearchParams(location.search).get('box') || '';
  const task = new URLSearchParams(location.search).get('task') || '';
  const params = [];
  if (box) params.push('box=' + encodeURIComponent(box));
  if (task) params.push('task=' + encodeURIComponent(task));
  const url = params.length ? `${{API}}?${{params.join('&')}}` : API;
  const resp = await fetch(url);
  return await resp.json();
}}

// ===== Domain 视图切换 =====
//
// **协作边界成员是服务端算好的**（box_fulfillment_scopes 从**协作边界声明**的成员表派生）。
// 前端不再自己判断「哪只盒子算 WMS」——那种判断写在 JS 里就是第二份
// 业务知识，改了盒子忘了改 JS，看板就会把一只盒子归错协作边界，而且不报错。
//
// 空串（没声明 domain）显示成「未归范围」：不假装它属于任何真协作边界。
const UNASSIGNED_SCOPE = '（未归范围）';
// 「全部范围」的哨兵值。**不能用 ''**——'' 同时是「未归范围」那组的 key，
// 于是两个 chip 会一起亮成 active，看起来像「同时选中了全部范围和未归范围」。
const ALL_SCOPES = '__all__';

// 协作边界**给人看的名字**（id → display_name），服务端算好放进 /api/data。
// 界面上摆名字，id 只留在 URL / API / 接线里——
// `Learning` 这样的 id 摆出来，读者分不出它是协作边界还是价值流
// （学习协作边界那 4 只盒子的 value_stream 也正好叫 Learning）。
//
// 拿不到名字就退回 id：宁可显示 id，也不要显示空白。
let _scopeNames = {{}};

function scopeLabel(d) {{
  if (d === '') return UNASSIGNED_SCOPE;
  // `typeof` 是为「把本函数抠到 node 里单独跑」的场合准备的（测试就这么干的）——
  // 那一段没有这个全局变量，直接读会 ReferenceError，
  // 守卫就会因为一个跟被测行为无关的缺失而红。
  const names = typeof _scopeNames === 'undefined' ? null : _scopeNames;
  return (names && names[d]) || d;
}}

// 当前范围（协作边界）从 URL 读。以前只活在内存里，刷新一下就没了——
// 一旦盒子变得可点（点进去就是详情页），这就从「小别扭」变成
// 「路找不回来了」：进详情、退回来，范围没了。
const _params = new URLSearchParams(location.search);
// 判的是**参数在不在**，不是取到的值真不真。
//
// 以前写的是 `_params.get('domain') || ALL_SCOPES`：未归范围的 domain 是
// 空串，链接里写成 `domain=`，读回来是 `''`——而 `''` 是 falsy，于是被
// 当成「没写这个参数」，静默退回全部范围。点「未归范围」看见的是全部 8 只盒，
// 侧边栏高亮也回不到它身上，同样一条错都不报。
//
// 空串是一个**合法的取值**，不能和「没给」混为一谈，所以只能用 has()。
let _scopeFilter = _params.has('scope')
  ? _params.get('scope')
  // **兼容旧链接**：以前这个参数叫 `domain`（值仍是协作边界 id，
  // 语义没变）。只读不写——写链接一律用新的 `scope`，
  // 于是旧链接点一下就自己升级了。
  : (_params.has('domain') ? _params.get('domain') : ALL_SCOPES);

// 视图是**独立的第二个轴**，也进 URL。以前根本没有这个概念：
// 点范围 chip 顺手就把整页换成环形，读者以为在筛选，实际在换页面，
// 而地址栏里只有 domain 没有 view —— 换了视图根本看不出来。
// 两个轴都进 URL，「WMS 的网格」和「WMS 的拓扑」才都能拿到、都能分享。
const VIEW_GRID = 'grid';
const VIEW_TOPOLOGY = 'topology';
let _view = _params.get('view') === VIEW_TOPOLOGY
  ? VIEW_TOPOLOGY : VIEW_GRID;

// 选中的任务（任务）。**第三个轴**，跟范围、视图一样进 URL：
// 「WMS 协作边界 + 拓扑视图 + 库区那件任务」是一份能分享、能后退的状态。
let _task = _params.get('task') || '';

// ===== 筛选条的折叠 =====
//
// 筛选条住在**中栏左边那一条**（两个视图同一个位置），默认收起成一行摘要
// （点一下展开成芯片）——固定头整个取消，那 97px 让给图，
// 图就大 21%（图是按可视高度卡满的：k = 可视高度 / 画布高度）。
let _filtersOpen = false;

// 提交任务的开合开关（委托在左栏容器上）。
//
// 为什么用委托：左栏的**内容区**会被整体重建（任务列表在动），
// 绑在按钮上的监听器会跟着节点一起没了——于是「按下去没反应」，
// 而且**不报错**。绑在容器上，容器不换，监听器就一直在 ✓。
function initComposerToggle() {{
  const el = document.getElementById('sidebar');
  if (!el) return;
  el.addEventListener('click', (ev) => {{
    if (!clickWasInside(ev, '[data-composer-toggle]')) return;
    if (!_lastData) return;   // 数据还没到，先别开（开了也渲染不出投给谁）
    _composerOpen = !_composerOpen;
    renderComposer(_lastData);
  }});
  // 浮窗是**浮层**：点它外面就该收起来（浮窗还开着、
  // 读者却以为它在别处 = 一块挡路的白板）。
  // Esc 也收。
  document.addEventListener('click', (ev) => {{
    if (!_composerOpen) return;
    if (clickWasInside(ev, '#composer-pop')
        || clickWasInside(ev, '[data-composer-toggle]')) return;
    _composerOpen = false;
    renderComposer(_lastData);
  }});
  document.addEventListener('keydown', (ev) => {{
    if (ev.key !== 'Escape' || !_composerOpen) return;
    _composerOpen = false;
    renderComposer(_lastData);
  }});
}}

// 抽屉开关（委托在 document 上：把手和抽屉里的「收起」都在这一层）
function initFilterToggle() {{
  document.addEventListener('click', (ev) => {{
    if (!clickWasInside(ev, '[data-filter-toggle]')) return;
    toggleFilters();
  }});
  // 浮层的常规行为：**点它外面就收起来**（Esc 也收）。
  // 抽屉开着、读者却以为它在别处 = 一块挡路的白板。
  document.addEventListener('click', (ev) => {{
    if (!_filtersOpen) return;
    if (clickWasInside(ev, '.filter-layer')) return;
    _filtersOpen = false;
    renderFilterLayer(_lastData);
  }});
  document.addEventListener('keydown', (ev) => {{
    if (ev.key !== 'Escape' || !_filtersOpen) return;
    _filtersOpen = false;
    renderFilterLayer(_lastData);
  }});
}}

// 右边那条（资产）的开关——跟左边同一套行为：
// 委托在 document 上、点别处收起、Esc 收起。
function initObjectToggle() {{
  document.addEventListener('click', (ev) => {{
    if (!clickWasInside(ev, '[data-object-toggle]')) return;
    if (!_lastData) return;
    _objectsOpen = !_objectsOpen;
    renderObjectLayer(_lastData);
  }});
  document.addEventListener('click', (ev) => {{
    if (!_objectsOpen) return;
    if (clickWasInside(ev, '.object-layer')) return;
    _objectsOpen = false;
    renderObjectLayer(_lastData);
  }});
  document.addEventListener('keydown', (ev) => {{
    if (ev.key !== 'Escape' || !_objectsOpen) return;
    _objectsOpen = false;
    renderObjectLayer(_lastData);
  }});
}}

// 右边那条（资产）的开合状态。
//
// 左边答「我现在看的是哪一批盒子」，右边答「这些盒子动的是哪些业务对象」——
// 看图的时候这两个都在眼前，不必跑到右栏去找。
let _objectsOpen = false;

// 点击**发生在哪**：用 `composedPath()` 判，**不用 `ev.target.closest()`**。
//
// **为什么**（一个真实的 bug，2026-12-02 实测撞出来的）：
// 事件分发时**路径就固定了**，哪怕那个节点后来被**替换掉**，路径里它还在。
//
// 用 `ev.target.closest()` 的话会这样：点的是把手里的**文字** →
// toggle 把把手的内容重建（换掉那个文字节点）→ 被点的节点**脱离 DOM** →
// 紧接着跑的「点外面就收起」那个处理器再算 `target.closest('.filter-layer')`
// —— **找不到祖先**（它已经不在文档里了）→ 认定「点在浮层外面」→ 立刻收回去。
//
// 于是：**点文字没反应、点按钮空白处才有反应**——
// 「点击不灵敏」的根因不是命中区域小，是**自己把自己关掉了**。
//
// 四个处理器（左右两层的开关 + 收起）都用这一个判断 ✓
function clickWasInside(ev, selector) {{
  const path = (typeof ev.composedPath === 'function') ? ev.composedPath() : [];
  for (const el of path) {{
    if (el && el.matches && el.matches(selector)) return true;
  }}
  // 退化路径（没有 composedPath 的环境）：退回 target 的祖先链
  const t = ev.target;
  return !!(t && t.closest && t.closest(selector));
}}


// 从**事件路径**里找出带某个属性的那个元素（`ev.target` 可能在事件之后
// 就被换掉了——它的祖先链断了，`closest` 找不到东西）。
function clickTargetWith(ev, attr) {{
  const path = (typeof ev.composedPath === 'function') ? ev.composedPath() : [];
  for (const el of path) {{
    if (el && el.getAttribute && el.getAttribute(attr) !== null) return el;
  }}
  const t = ev.target;
  return (t && t.closest) ? t.closest('[' + attr + ']') : null;
}}


// 筛选条现在住在**中栏左边缘的抽屉**里（两个视图同一个位置），
// 所以展开/收起**只改一个 class**——
// 不重画整页：重画会把读者正看着的图和滚动位置都重置一遍。
function toggleFilters() {{
  _filtersOpen = !_filtersOpen;
  const data = _lastData;
  if (!data) return;
  renderFilterLayer(data);
}}

// ===== 筛选条：左边缘的抽屉（默认收起）=====
//
// 中栏左边缘一条窄标签（竖着写 `beebox`——这一层是什么），
// 点开才滑出一整块芯片面板。面板**浮在画面上面**，不推挤画面。
//
// **默认收起**：一眼要看的是图，不是筛选器。
// 当前选择（视图 · 范围）**不写在把手上**，但在**悬停提示**里写着
// （范围名只在筛选条和地址栏里出现过，图上只有一只只盒子）——
// 收起态也不是「什么都没有」，把手上写着这一层是什么。
//
// 两个视图**共用这一层**（它在 #content 里，不在某个视图的 HTML 里）——
// 「筛选条在哪儿」只有一个答案。
function renderFilterLayer(data) {{
  const tab = document.getElementById('filter-tab');
  const drawer = document.getElementById('filter-drawer');
  if (!tab || !drawer) return;
  const scopeName = _scopeFilter === ALL_SCOPES ? '全部范围' : scopeLabel(_scopeFilter);
  const viewLabel = (FILTER_VIEWS.find(v => v[0] === _view) || [null, _view])[1];
  // 把手：固定的 `beebox`，竖着写在这条窄标签上
  // （文字跟展开态用的是**同一份真源**：renderFilters 的折叠态）。
  // 当前选择写在下面的 title 里（悬停就看得见）。
  const tabHtml = renderFilters(data, {{ collapsed: true, open: _filtersOpen }});
  if (tab.dataset.sig !== tabHtml) {{
    tab.innerHTML = tabHtml;
    tab.dataset.sig = tabHtml;
  }}
  tab.setAttribute('aria-expanded', _filtersOpen ? 'true' : 'false');
  tab.setAttribute('title', '视图：' + viewLabel + ' · 范围：' + scopeName
    + (_filtersOpen ? '（点击收起）' : '（点击展开筛选）'));
  // 抽屉：芯片。**内容没变就不重建**（重建会闪一下）。
  const panel = renderFilters(data, {{ collapsible: true }});
  if (drawer.dataset.sig !== panel) {{
    drawer.innerHTML = panel;
    drawer.dataset.sig = panel;
  }}
  drawer.classList.toggle('is-open', _filtersOpen);
}}

// ===== 中栏右边缘：资产 =====
//
// **每只盒子这次动的是哪个业务对象**（类别 + 标识）。
//
// 数据来自**同一份事实**：落盘记录里的 `subject_ref` / `subject_kind`
//（盒子自己声明的，归档和左栏的任务列表用的也是它 ✓）——
// 这里不新算一遍。
//
// **没有归属对象的盒子照实说没有**（小票捕获、档案同步这类盒子
// 本来就不针对某个特定对象）——不拿别的数来凑。
function objectScopeTrails(data) {{
  // **范围过滤**（跟右栏同一口径）：范围换了「看哪些盒子」，
  // 这一层就得跟着换——Learning 的地图旁边挂着 WMS 的对象，两件事对不上。
  const scope = scopeBoxIds(data);
  return (data.op_trails || []).filter(t => !scope || scope.has(t.box_id));
}}


function objectLayerHtml(trails) {{
  // 抽屉里的内容（**纯函数**：不碰 DOM，好测）
  if (!trails.length) {{
    return '<div class="rail-empty">这个范围里还没有运行记录，'
      + '所以也还没有资产。</div>';
  }}
  let html = '<div class="obj-list">';
  for (const t of trails) {{
    html += '<div class="obj-item">'
      + '<div class="obj-item-head">'
      + '<span class="obj-item-box">' + esc(t.display_name || t.box_id) + '</span>'
      + '<span class="obj-item-time">' + esc(fmtClock(t.at)) + '</span>'
      + '</div>';
    if (t.subject_ref) {{
      html += '<div class="obj-item-target">'
        + '<span class="obj-item-kind">' + esc(t.subject_kind || '业务对象') + '</span>'
        + '<span class="obj-item-ref">' + esc(t.subject_ref) + '</span>'
        + '</div>';
    }} else {{
      html += '<div class="obj-item-empty">'
        + '这次运行没有归属对象——这只盒子不针对某个特定业务对象</div>';
    }}
    html += '</div>';
  }}
  html += '</div>';
  return html;
}}


function renderObjectLayer(data) {{
  const tab = document.getElementById('obj-tab');
  const drawer = document.getElementById('obj-drawer');
  if (!tab || !drawer) return;
  const trails = objectScopeTrails(data);
  // 把手上的数字 = **不同对象的个数**（不是盒子数）：
  // 「这几只盒子一共在处理几个对象」才是这条边要答的问题。
  const objCount = new Set(
    trails.map(t => t.subject_ref).filter(Boolean)).size;
  const tabHtml = '<span class="obj-tab-text">资产</span>'
    + '<span class="obj-tab-caret">' + (_objectsOpen ? '›' : '‹') + '</span>';
  if (tab.dataset.sig !== tabHtml) {{
    tab.innerHTML = tabHtml;
    tab.dataset.sig = tabHtml;
  }}
  tab.setAttribute('aria-expanded', _objectsOpen ? 'true' : 'false');
  tab.setAttribute('title', '这个范围里 ' + trails.length + ' 只盒子、'
    + objCount + ' 个资产（点击展开）');
  const html = objectLayerHtml(trails);
  // 内容没变就不重建（重建会闪一下）
  if (drawer.dataset.sig !== html) {{
    drawer.innerHTML = html;
    drawer.dataset.sig = html;
  }}
  drawer.classList.toggle('is-open', _objectsOpen);
}}


// ===== 链接拼装 =====
//
// 三个 href 共用同一段查询串逻辑，且**查询串自己带上前导 '?'**。
//
// 这里踩过一次很贵的坑：早先写成 `return '/' + v + d`，两段各自以 '&'
// 开头，谁也不负责写 '?'，拼出来是 `/&domain=WMS`。那不是查询串，是一条
// **路径**：浏览器跳过去，服务端当未知路由返 404，nginx 的兜底又把首页原样
// 吐回来。于是点「WMS」看着毫无反应——页面纹丝不动、高亮还留在「全部范围」、
// 盒子一只没少，**而且不报任何错**。
//
// 更巧的是「全部范围 + 网格」时两段都空，拼出来正好是能用的 `/`：只有默认
// 页是好的，第一眼看不出坏了。而且盒子的链接是好的，因为 boxHref 自己先写了
// `/?box=`——所以「能点的进得去、导航点不动」，像功能分模块坏了。
//
// 所以拆成 scopeQuery()（只拼查询串，形状最容易验）+ 两个 href 函数，
// 由 tests 里 TestScopeAndViewLinksAreRealQueryUrls 用 node 真跑一遍。
//
// 未归范围（domain 是空串）必须**显式**写出 `domain=`：URL 里空协作边界名跟
// 「不写这个参数」长得一模一样，于是未归范围和全部范围会生成同一个 href，
// 侧边栏里两项一起亮成 active——看着像「同时选中了两个范围」。
// 所以这里判的是「是不是全部范围这个哨兵」，而不是「协作边界名是不是空」。
function scopeQuery(view, scope) {{
  const parts = [];
  if (scope !== ALL_SCOPES) {{
    parts.push('scope=' + encodeURIComponent(scope));
  }}
  if (view && view !== VIEW_GRID) {{
    parts.push('view=' + encodeURIComponent(view));
  }}
  return parts.join('&');
}}

// 总览链接：范围和视图**都**带上。
function overviewHref(view, scope) {{
  const q = scopeQuery(view, scope);
  return q ? '/?' + q : '/';
}}

// 盒子的详情页链接。**带上当前范围和视图**：点进去、再退回总览时，
// 原来的「范围 + 视图」还在。
function boxHref(boxId, scope, view) {{
  const q = scopeQuery(view, scope);
  return '/?box=' + encodeURIComponent(boxId) + (q ? '&' + q : '');
}}

// 任务（任务）的链接。**范围带着**，视图**不带着**：
// 「看这件任务」= 平铺它牵过的那些盒子。拓扑画的是**协作边界的接线**（一个环），
// 拿它去画一件任务牵的 4 只盒子，环上就缺了好几段——那不是拓扑，
// 是一张断了的环。选任务就换平铺，别假装。
function taskHref(ref, scope, view) {{
  const q = scopeQuery(VIEW_GRID, scope);
  return '/?task=' + encodeURIComponent(ref) + (q ? '&' + q : '');
}}

// ===== 顶部筛选条 =====
//
// 「视图」和「范围」现在住在同一块：**内容区顶部的筛选条**。
//
// 它俩都是**下面这块画面**的属性——视图决定画面怎么摆，范围决定画面里
// 有哪些盒子。摆在那条左侧窄栏里，读者得先把视线拉到页面最左边选完，
// 再拉回来才知道右边长什么样。筛选是内容的属性，导航才是栏的属性。
//
// 侧边栏于是只剩一段：**盒子**（直达详情），那才是导航。
//
// 两个都进 URL（?view= & ?domain=），所以「WMS 的网格」和「WMS 的拓扑」
// 都能拿到、都能分享、能用前进后退。两个是**独立**的轴：以前它们焊死
// 在一起，点范围顺手把整页换成环形，读者以为在筛选、实际在换页面。
//
// 推不出环时「拓扑」渲染成真 <button disabled> 并写明原因，不静默退回网格
//（不是一个没有 href 的 <a>：后者在无障碍树里退化成 role=generic，
//  还会把 title 当成可访问名，读屏念出来的是那句原因而不是「拓扑」）。
const FILTER_VIEWS = [
  [VIEW_GRID, '网格', '把范围内的盒子平铺，不画接线'],
  [VIEW_TOPOLOGY, '拓扑', '按接线画成环：谁交给谁、谁汇进中心'],
];

function renderFilters(data, opts) {{
  const {{ lay, canRadial }} = currentScopeLayout(data.scope_layouts);
  const scopeMembers = data.fulfillment_scopes || {{}};
  const o = opts || {{}};

  // **折叠态**：中栏左边缘那条窄标签上的内容（竖着写）。
  //
  // 为什么要有这个形态：筛选条原来横在画面**上面**一整行（97px），
  // 而图是按可视高度卡满的（k = 可视高度 / 画布高度）——
  // 这 97px 拿掉，图就大 21%。
  //
  // 把手上的字是**固定的 `beebox`**：它答的是「这一层是什么」
  // （跟右边那条「资产」对称），不随当前选择变。
  // 当前选择（视图 · 范围）**不写在这儿**——它在悬停提示
  // （renderFilterLayer 写的 title）、地址栏和展开态的芯片里。
  if (o.collapsed) {{
    return '<span class="filter-tab-text">beebox</span>'
      + '<span class="filter-tab-caret">' + (o.open ? '‹' : '›') + '</span>';
  }}

  let html = '<div class="filter-bar">';

  // —— 视图 ——
  html += '<div class="filter-group"><span class="filter-label">视图</span>'
    + '<div class="seg" role="tablist">';
  for (const [v, label, hint] of FILTER_VIEWS) {{
    // 选了任务时拓扑**不可用**：拓扑画的是协作边界的接线（一个环），
    // 这件任务只牵了其中几只盒子——环上缺段还叫拓扑，那是骗人。
    // 不静默退回平铺，把原因写在 chip 上。
    const taskBlock = _task && v === VIEW_TOPOLOGY;
    const blocked = (v === VIEW_TOPOLOGY) && !canRadial;
    const active = (_view === v) && !blocked && !taskBlock;
    if (taskBlock) {{
      html += '<span class="seg-item disabled" aria-disabled="true"'
        + ' title="选了任务：拓扑画的是协作范围的接线，不是这件任务走过的路">'
        + esc(label) + '<span class="seg-flag">不适用</span></span>';
      continue;
    }}
    if (blocked) {{
      const why = (lay && lay.reason) || '这个范围推不出环';
      html += '<button type="button" class="seg-item disabled" disabled'
        + ' title="' + esc(why) + '">' + esc(label)
        + '<span class="seg-flag">不可用</span></button>';
      continue;
    }}
    html += '<a class="seg-item' + (active ? ' active' : '') + '"'
      + ' role="tab" aria-selected="' + (active ? 'true' : 'false') + '"'
      + ' href="' + esc(overviewHref(v, _scopeFilter)) + '"'
      + ' title="' + esc(hint) + '">' + esc(label) + '</a>';
  }}
  html += '</div>';
  // 选了拓扑但当前范围推不出环时，把原因摆在明面上，不静默退回网格。
  if (_view === VIEW_TOPOLOGY && !canRadial) {{
    html += '<div class="filter-note">这个范围画不出拓扑：'
      + esc((lay && lay.reason) || '服务端没给出该范围的布局') + '</div>';
  }}
  html += '</div>';

  // —— 范围 ——
  // 用 role="group" 而不是 role="tablist"：视图是「同一份数据的两种看法」
  // 才是 tab，范围是**筛掉一部分数据**，语义上不是 tab。
  html += '<div class="filter-group"><span class="filter-label">范围</span>'
    + '<div class="seg" role="group" aria-label="范围">';
  const scopeChips = [[ALL_SCOPES, '全部范围', null]];
  for (const d of Object.keys(scopeMembers)) {{
    scopeChips.push([d, scopeLabel(d), (scopeMembers[d] || []).length]);
  }}
  for (const [key, label, count] of scopeChips) {{
    const active = _scopeFilter === key;
    html += '<a class="seg-item' + (active ? ' active' : '') + '"'
      + ' aria-current="' + (active ? 'true' : 'false') + '"'
      + ' href="' + esc(overviewHref(_view, key)) + '">' + esc(label)
      + (count == null ? ''
        : '<span class="seg-count">' + count + '</span>')
      + '</a>';
  }}
  html += '</div></div>';

  // 收起开关：展开态里也留着「收起」——收起是为了让位，
  // 不是把选择藏起来（展开时必须能再收回去）。
  if (o.collapsible) {{
    html += '<button type="button" class="filter-toggle" data-filter-toggle'
      + ' aria-expanded="true" title="收起筛选，把高度让给图">'
      + '收起<span class="filter-caret">▴</span></button>';
  }}

  html += '</div>';
  return html;
}}

// 提交任务的开合：**默认收起**，点了左栏底部的浮钮才弹出浮窗。
// 浮窗是**盖**在任务列表上的，不推挤任何东西 ——
// 推挤 = 读者写需求的时候，列表少了一屏，自己写的字也被挤到看不见的地方。
let _composerOpen = false;

// ===== 侧边栏 =====
//
// 只剩一段：**盒子**（直达详情）。这是唯一真正的导航——
// 「视图」和「范围」都搬进内容区顶部的筛选条了，见上面的 renderFilters。

// 当前范围的服务端布局。推不出环时返回 null + 原因。
function currentScopeLayout(scopeLayouts) {{
  const all = scopeLayouts || {{}};
  const lay = all[_scopeFilter] || null;
  return {{ lay: lay, canRadial: !!(lay && lay.layout === 'radial') }};
}}

// ===== 范围 = 显示过滤，三块画面一起跟着 =====
//
// 「范围」这个轴控制的是「**看哪些盒子**」。以前它只管中间的地图：
// 选 Learning 协作边界，地图只剩 Learning 的盒子，左栏的任务列表和右栏的
// 右栏的操作记录照旧列全平台——
// 于是读者在「Learning 的地图」旁边读「WMS 的任务」「WMS 的轨迹」，
// 两件事对不上，而且**没有任何东西提示他口径变了**。
//
// **协作边界成员从服务端 payload 的 `domains` 取**——那份数据是从各盒自己的
// **协作边界声明**派生的，前端不自己列名单（自己列 = 第二份真相）。
//
// 返回 null = 不筛（全部范围）。筛选是**显示**口径：顶部的验收率分母
// 仍是全平台的（见 applyScopeFilter 那段注释）。
function scopeBoxIds(data) {{
  if (_scopeFilter === ALL_SCOPES) return null;
  const scopeMembers = (data && data.fulfillment_scopes) || {{}};
  return new Set(scopeMembers[_scopeFilter] || []);
}}

// **当前范围的名字**（给「这一栏是哪个范围」的说明用）
//
// 以前这个函数也叫 `domainLabel`，跟上面那个「id → 标签」的是**同名**
// （一个有参一个无参）——JS 允许，但同名就是坑：
// 改名的正则把无参版的函数体也改了，于是它调自己 → 无限递归。
// 现在拆开：带参的 `scopeLabel(id)` 查标签，不带参的
// `currentScopeLabel()` 回答「当前看的是哪个范围」。
function currentScopeLabel() {{
  return _scopeFilter === ALL_SCOPES ? '全部范围' : scopeLabel(_scopeFilter);
}}

// ===== 两栏的 Tab：一套机制，两张注册表 =====
//
// 左栏 = **任务管理**（SIDE_TABS），右栏 = **操作管理**（RAIL_TABS）。
// 两条栏长得一样不是巧合，是**同一段代码**渲出来的——
// 样式、切换逻辑、状态机各一份；两处各写一套，
// 改一处忘一处，右栏就慢慢长得跟左栏不一样了。
//
// 每一栏的 Tab 条**固定在栏的顶上**（切 Tab 时那行不动）：它回答
// 「这一栏有哪些功能」——这个答案埋在内容下面就答不了了。
//
// 加一个功能 = **在对应那张表里加一行**（id + 标签 + 渲染函数），
// 骨架、样式、切换逻辑都不用动。
function renderTabColumn(tabs, activeId, data) {{
  let html = '<div class="panel-tabs" role="tablist">';
  for (const tab of tabs) {{
    const on = tab.id === activeId;
    html += '<button type="button" class="panel-tab' + (on ? ' is-active' : '')
      + '" role="tab" aria-selected="' + (on ? 'true' : 'false')
      + '" data-panel-tab="' + esc(tab.id) + '">'
      + esc(tab.label) + '</button>';
  }}
  html += '</div><div class="panel-panels">';
  for (const tab of tabs) {{
    const on = tab.id === activeId;
    // 面板**全都渲染**，没选中的用 CSS 藏起来：切回来时不用重新拉数据。
    html += '<div class="panel-panel' + (on ? ' is-active' : '')
      + '" role="tabpanel" data-panel-for="' + esc(tab.id) + '">'
      + tab.render(data) + '</div>';
  }}
  html += '</div>';
  return html;
}}

// 切 Tab：把这一栏的 Tab / 面板的选中态对到 id 上。
function applyPanelTab(el, id) {{
  for (const b of el.querySelectorAll('[data-panel-tab]')) {{
    const on = (b.getAttribute('data-panel-tab') || '') === id;
    b.classList.toggle('is-active', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  }}
  for (const p of el.querySelectorAll('[data-panel-for]')) {{
    p.classList.toggle('is-active',
      (p.getAttribute('data-panel-for') || '') === id);
  }}
}}

// 切 Tab 的点击：**事件委托**绑在栏的容器上。
//
// 为什么不给每个按钮单独绑：栏的内容可能被整体重建（ensureSidebar /
// ensureRail），绑在按钮上的监听器会跟着那个节点一起没了——
// 于是「按下去没反应」，而且**不报错**：按钮还在、样式还在，
// 只是没人接它的点击。绑在容器上，容器不换，监听器就一直在。
function bindPanelTabs(el, getActive, setActive) {{
  if (!el) return;
  el.addEventListener('click', (ev) => {{
    // **按事件路径判**（不是 ev.target.closest）：切 Tab 会重建整栏，
    // 被点的那个按钮随即脱离文档——用 target 判的话，
    // 它的祖先链已经断了（`closest` 找不到东西）。
    const btn = clickTargetWith(ev, 'data-panel-tab');
    if (!btn) return;
    const id = btn.getAttribute('data-panel-tab');
    if (!id || id === getActive()) return;
    setActive(id);
    // 立刻切，不等下一轮刷新——等 2 秒再切，按下去像没按
    applyPanelTab(el, id);
  }});
}}

function initColumnTabs() {{
  bindPanelTabs(
    document.getElementById('sidebar'),
    () => _sideTab,
    (id) => {{ _sideTab = id; }}
  );
  bindPanelTabs(
    document.getElementById('rail'),
    () => _railTab,
    (id) => {{ _railTab = id; }}
  );
}}

// ===== 左栏 = 任务管理 =====
//
// 整条左栏都是**任务管理**的事。现在只有「任务列表」一个 Tab；
// 以后加功能 = **在这张表里加一行**（id + 标签 + 渲染函数），
// 骨架、样式、切换逻辑都不用动——不重排左栏，不往列表下面再堆一段。
const SIDE_TABS = [
  {{ id: 'tasks', label: '任务列表', render: renderTaskList }},
];

// 当前在哪个 Tab。
// **不进 URL**：现在只有一个 Tab，没有第二个状态值得存；
// 等真有第二个 Tab、读者开始要「把这一页发给同事看同一个 Tab」时再加。
let _sideTab = 'tasks';

// 左栏拼装：Tab 条 + 各个面板。
function renderSidebar(data) {{
  return renderTabColumn(SIDE_TABS, _sideTab, data);
}}

// ===== 左栏 = 任务（任务）=====
//
// 左栏回答「现在有哪些任务在飞」，中间的 BeeBox Map 回答「盒子和接线长什么样」。
// 两件事不是一回事：盒子的清单在中间已经全画出来了，左栏再列一遍
// 是同一份信息的第二遍——读者得在两处来回拼，才能拼出一个全貌。
//
// 所以左栏搬成「任务」：每件任务一句人读的标题 + 它牵过哪些盒子 +
// 每只盒子跑成什么样（那几个小点）。点一件任务，中间只摆这件任务
// 涉及的盒子，右栏给这件任务的轨迹。
//
// **状态从左栏搬到中间的盒子上**：状态是盒子的属性（这只盒子现在
// 怎么样），放在任务列表里就变成了「任务旁边一列盒子的状态」——
// 同一个信息放在两个地方，迟早不一致。
function renderTaskList(data) {{
  const allTasks = data.tasks || [];
  // **单盒视图：只列这只盒子参与过的任务**（服务端已经按这个口径过滤了）。
  // 盒子页的读者在问「这只盒子干过哪些活儿」——给他全平台的清单是在答非所问。
  const boxFilter = data.box_filter || '';
  // **范围也过滤**：选中 Learning 协作边界，左栏就该只列 Learning 的任务。
  // 以前范围只管中间的地图，左栏照旧列全平台——
  // 读者在「Learning 的地图」旁边读「WMS 的任务」，两件事对不上。
  //
  // 任务跟协作边界的关系是「**这件任务牵过的盒子里有没有这个协作边界的**」：
  // 一件任务可以牵跨边界的盒子，它只要沾到这个协作边界的盒子，就归这个协作边界看。
  const scope = scopeBoxIds(data);
  const tasks = scope
    ? allTasks.filter(t => (t.boxes || []).some(b => scope.has(b.box_id)))
    : allTasks;
  // 列表长了页面就长：只列最近的一批，**并写清楚还剩多少**。
  // 静默截断 = 读者以为就这些任务；写清楚「还有 N 件没列」才是诚实。
  const LIMIT = 12;
  let html = '';
  html += '<div class="side-group">';
  // 「任务列表」这个标题**住在上面的 Tab 条上**，这里不重复写一遍
  // （同一个名字在一屏里出现两次，就是噪音）。
  //
  // 这里只留**口径**：这一栏在当前过滤下回答什么——
  // 而且**只在别处没说过的时候才留**：
  //
  // - **范围**：写在中栏的「范围」chip 上（右栏的小标题还写着一遍）。
  //   左栏再说一遍就是**同一份信息的第二遍**——两份事实迟早不一致，
  //   而且读者要把同一句话读两遍。所以这里**不写**。
  // - **盒子**：页面上**没有任何地方**说明「这一栏被这只盒子过滤过」
  //   （盒子页的中栏是这只盒子的详情，不是清单）→ 这行必须留着。
  //
  // 留着的那行还必须是**一句完整的话**：原来它是段标题的副句
  // （「任务列表 / ……参与过的」），标题搬进 Tab 之后就成了
  // **没有主语的悬空定语**。「只列 X」把主语补回来：谁在只列，列的是什么。
  const qualifier = boxFilter
    ? '只列这只盒子参与过的任务'
    : '';
  if (qualifier) {{
    html += '<div class="panel-note">' + esc(qualifier) + '</div>';
  }}
  html += '<div class="side-list">';
  if (!tasks.length) {{
    if (boxFilter) {{
      html += '<div class="rail-empty">这只盒子还没参与过任何任务。'
        + '只有带工作项号的运行才算任务——没带工作项号的运行是'
        + '「这只盒子跑过什么」，不归成任务。</div>';
    }} else if (scope) {{
      html += '<div class="rail-empty">' + esc(currentScopeLabel())
        + ' 协作范围里还没有带工作项号的运行记录。'
        + '没有工作项的运行（某只盒子自己跑过什么）不进这一栏——'
        + '那是「盒子跑过什么」，不是「哪件任务」。</div>';
    }} else {{
      html += '<div class="rail-empty">还没有带工作项号的运行记录。'
        + '没有工作项的运行（某只盒子自己跑过什么）不进这一栏——'
        + '那是「盒子跑过什么」，不是「哪件任务」。</div>';
    }}
  }}
  const shown = tasks.slice(0, LIMIT);
  for (const t of shown) {{
    const active = _task === t.ref;
    const color = t.state === 'failed' ? '#dc2626' : '#16a34a';
    let dots = '';
    for (const b of (t.boxes || [])) {{
      const c = b.status === 'completed' ? '#16a34a' : '#dc2626';
      // 当前这只盒子在任务里的那个点**加个圈**——
      // 这件任务牵了几只盒子，读者一眼要能认出「哪只是我现在这只」。
      const me = b.box_id === boxFilter;
      dots += '<span class="side-task-dot' + (me ? ' is-me' : '') + '"'
        + ' style="background:' + c + '"'
        + ' title="' + esc(b.display_name + (me ? '（当前盒子）' : '')
        + '：' + runStateLabel(b.status, b.acceptance_status)) + '"></span>';
    }}
    const kindLabel = t.kind === 'ops_event' ? '运维' : (t.kind === 'requirement' ? '需求' : '');
    html += '<a class="side-item task-item' + (active ? ' active' : '') + '"'
      + ' data-task-ref="' + esc(t.ref) + '"'
      + ' href="' + esc(taskHref(t.ref, _scopeFilter, _view)) + '">'
      + '<span class="side-box-dot" style="background:' + color + '"></span>'
      + '<span class="side-task-body">'
      + '<span class="side-task-label">' + esc(t.label || t.ref) + '</span>'
      + '<span class="side-task-meta">'
      + (kindLabel ? kindLabel + ' · ' : '')
      + esc(t.ref)
      + ' · ' + (t.boxes || []).length + ' 只盒子'
      + (t.failed ? ' · ' + t.failed + ' 只挂了' : '')
      + ' · ' + esc(fmtClock(t.at)) + '</span>'
      + '<span class="side-task-dots">' + dots + '</span>'
      + '</span></a>';
  }}
  if (tasks.length > LIMIT) {{
    html += '<div class="side-more">还有 ' + (tasks.length - LIMIT)
      + ' 件更早的任务没列（这里只列最近 ' + LIMIT + ' 件）</div>';
  }}
  html += '</div>';
  // 选中的话给一条「回到全部任务」——不然读者不知道怎么取消选择。
  if (_task) {{
    html += '<a class="side-clear" href="' + esc(overviewHref(_view, _scopeFilter)) + '">'
      + '← 看全部任务</a>';
  }}
  html += '</div>';

  return html;
}}

// **侧边栏不能每 2 秒重建一次**。
//
// 看板每 2s 拉一次数据重绘，重绘时如果连侧边栏一起 innerHTML 重建，
// 链接上的 click 监听器就跟着没了——于是每次点击都落在「刚被换掉、
// 还没绑上监听」的那一瞬。真人也点不准，而且它不会报错：看着好好的，
// 就是按下去没反应。所以**结构没变就不重建**，只同步 active 态。
function ensureSidebar(el, data, current) {{
  // 内容区（任务列表）会重建；**顶部区（提交任务的入口 + 交互区）不重建**
  // ——读者正在写的那半句话不能被冲掉。
  const body = document.getElementById('sidebar-body') || el;
  const sig = [
    (data.tasks || []).map(
      t => t.ref + ':' + (t.at || '') + ':' + t.state + ':' + t.runs).join(','),
    _task,
    _sideTab,   // 换了 Tab = 结构变了 = 该重建
  ].join('#');
  if (body.dataset.sig !== sig) {{
    body.innerHTML = renderSidebar(data);
    body.dataset.sig = sig;
  }}
  // 顶部的提交区：只有开合状态或投递目标变了才重画 ✓
  renderComposer(data);
  // active 态每轮**先清后加**：只 add 不 remove 的话，上一轮选中的那件
  // 任务会一直亮着——两件同时显示为当前选择。
  for (const a of body.querySelectorAll('.side-item')) {{
    a.classList.toggle('active', (a.getAttribute('data-task-ref') || '') === _task);
  }}
}}

// ===== 固定头部的吸顶位置 =====
//
// 侧栏 / 右栏都要让开固定的头部。它们吸顶的偏移量取一个 CSS 变量
// `--head-h`——**在 JS 里量**，不写死一个数：头部高度会变
// （单盒详情页多一行返回链接），写死的偏移会让侧栏滑到 header 底下，
// 两层叠在一起，谁也盖不住谁。
function syncHeadHeight() {{
  const head = document.querySelector('.page-head');
  if (!head) return;
  document.documentElement.style.setProperty('--head-h', head.offsetHeight + 'px');
}}

// ===== 右侧「操作记录」面板 =====
//
// 数据来自服务端给的 op_trails：**每只盒子最近一次履约的 op 执行顺序**。
//
// 为什么不自己从 recent 里刨：recent 只有 10 条，翻不到每只盒子的最新一次；
// 而且「每只盒子最近一次」这个口径本来就该服务端算——
// 前端再算一遍就是第二份口径，迟早跟看板对不上。
//
// **轨迹来自落盘**（runtime/store.py 的 op_trace）。以前它只活在 trigger
// 那一瞬间的 HTTP 响应里：请求一关就没了，刷新一下页面就再也问不出
// 「这只盒子刚才跑了哪几步」。
// ===== 旧 op id 别名表 =====
//
// op id 逐次落在 op_trace 里——那是**历史运行的事实**，不是可以随手改的显示文案。
// 这只盒子的 op id 从「model」改成了「design」（建模 → 设计的统一改名），
// 于是老记录里的 trace 还是旧名，声明链已经是新名。
// 匹配时先认旧名：不然老记录会显示成「这次一跳都没跑到」——真相是它跑完了。
//
// 键 = 现在的 op id，值 = 改名前的 op id。
// （beeline 的 7 个 op 里只有这 2 个改过名；其余 5 个本来就跟「建模」无关。）
const LEGACY_OP_IDS = {{
  generate_design_elements: 'generate_model_elements',
  package_design: 'package_model',
}};

// ===== 右栏 = 操作管理 =====
//
// 整条右栏都是**操作管理**的事。以前是两个 Tab（操作对象 / 操作轨迹），
// 现在合成**一张卡**——理由见 renderRailRecords 的注释。
// 以后要加别的操作视图 = **在这张表里加一行**（id + 标签 + 渲染函数），
// 跟左栏一模一样的加法——两栏共用同一套 Tab 机制。
const RAIL_TABS = [
  {{ id: 'records', label: '操作记录', render: renderRailRecords }},
];

// 当前在哪个 Tab（不进 URL，理由同左栏）。
// 默认落在**第一个**（跟左栏一致 ✓）。
let _railTab = 'records';

// 右栏拼装：Tab 条 + 各个面板。
function renderRailColumn(data) {{
  return renderTabColumn(RAIL_TABS, _railTab, data);
}}

// ===== 右栏：操作记录（一张卡 = 主谓宾）=====
//
// **主语** = 哪只盒子、**谓语** = 它跑了哪几步、**宾语** = 它动的是哪个业务对象。
//
// 以前这是**两个 Tab**：「操作轨迹」（盒子 + op 序列）和「操作对象」
// （盒子 + 业务对象）。但它们打的是**同一份列表**
// （`data.op_trails`：每只盒子最近一次履约），只是各显示其中一部分：
// 轨迹有主语 + 谓语、没有宾语；对象有主语 + 宾语、没有谓语。
// 于是**主语出现两次**，而读者为了读完整一句
// （「谁，对什么，做了什么」）得来回切 Tab。
//
// 合成一张卡：**一份事实**（同一次履约的记录），主谓宾一次读完。
// 地图答「谁跟谁有关系」，右栏接着答「谁对什么做了什么」——合起来是一句完整的话。
//
// **对象不新算**：每条履约记录都带着 `subject_ref`（对象标识）
// 和 `subject_kind`（对象是哪一类），那是**盒子自己声明的**
// （core/models.py 的 subject_ref_* 三个字段）。
// 归档按 (subject_kind, subject_ref) 把履约归到工作单元，
// 左栏的任务列表也是按它分组的 ✓——这里读的是**同一份事实**。
//
// **没有归属对象的盒子照实说没有**（小票捕获、档案同步这类盒子
// 本来就不针对某个特定对象）——不拿别的数来凑。
// 插件事实的一行：**执行过的** + **配了但没调用的**
//
// 两种放在一起，因为它们回答的是同一个问题：
// 「这一跳上挂的闸，到底有几个真的跑了？」
// 分开两处（一个在执行记录里、一个在声明里）的话，
// 读者要自己对号——而「配了但没跑」正是最该被看见的那种。
function renderRailPluginFacts(executed, notRun) {{
  let html = '';
  for (const f of executed) {{
    const st = f.status || 'completed';
    // **三态**：跑成了 / 闸说不行 / 闸崩了——分开看。
    const mark = st === 'completed' ? '✓' : (st === 'rejected' ? '⊘' : '✕');
    const cls = st === 'completed' ? 'ok' : (st === 'rejected' ? 'warn' : 'bad');
    const times = f.calls > 1 ? (' ×' + f.calls) : '';
    html += '<div class="rail-plugin ' + cls + '">'
      + '<span class="rail-plugin-mark">' + mark + '</span>'
      + '<span class="rail-plugin-id">' + esc(f.id) + '</span>'
      + '<span class="rail-plugin-point">' + esc(f.extension_point) + '</span>'
      + '<span class="rail-plugin-calls">' + esc(times) + '</span>'
      + (f.error ? ('<span class="rail-plugin-err">' + esc(f.error) + '</span>') : '')
      + '</div>';
  }}
  for (const d of notRun) {{
    html += '<div class="rail-plugin skip">'
      + '<span class="rail-plugin-mark">○</span>'
      + '<span class="rail-plugin-id">' + esc(d.id) + '</span>'
      + '<span class="rail-plugin-point">' + esc(d.extension_point) + '</span>'
      + '<span class="rail-plugin-calls">未调用</span>'
      + '</div>';
  }}
  return html;
}}


function renderRailRecords(data) {{
  const allTrails = data.op_trails || [];
  // **范围也过滤**（跟以前同一口径）：范围换了「看哪些盒子」，
  // 这一栏就该跟着换——范围换了挂着别的范围的盒子，两件事对不上。
  const scope = scopeBoxIds(data);
  const trails = scope
    ? allTrails.filter(t => scope.has(t.box_id))
    : allTrails;
  let html = '';
  // **一般视图不写这行**：每张卡又是「盒子名 + 时间 + 对象 + op 列表」，
  // 而每只盒子**只列一条**——列出来的那条就是它最近一次。
  // 「每只盒子最近一次履约的 op 执行顺序」是把眼前就有的东西又说一遍。
  //
  // **但选了任务时必须写**：那时给的是**这件任务里那次运行**的记录，
  // 不是盒子最近一次（盒子后来又跑过别的任务）。
  // 这一句改的是**事实**，不是补充说明——所以它不能省，
  // 但也不能照抄一般视图那句（「最近一次」在任务视图里是另一回事）。
  if (_task) {{
    html += '<div class="panel-note">这件任务里每只盒子对谁做了什么</div>';
  }}
  if (!trails.length) {{
    html += '<div class="rail-empty">'
      + (scope ? esc(currentScopeLabel()) + ' 里' : '')
      + '还没有运行记录。触发一次履约，'
      + '这里就会列出每个 op 的执行痕迹。</div>';
    return html;
  }}
  html += '<div class="rail-list">';
  for (const t of trails) {{
    const name = t.display_name || t.box_id;
    html += '<div class="rail-box">';
    html += '<div class="rail-box-head">'
      + '<span class="rail-box-name">' + esc(name) + '</span>'
      + '<span class="rail-box-time">' + esc(fmtClock(t.at)) + '</span>'
      + '</div>';
    // **宾语**：这次运行动的是哪个业务对象。
    // 跟 op 列表同属**这一条记录**（同一次履约），
    // 不是另找的一份事实——所以它就在这张卡里，不另开一个 Tab。
    if (t.subject_ref) {{
      html += '<div class="rail-object">'
        + '<span class="rail-object-kind">' + esc(t.subject_kind || '业务对象') + '</span>'
        + '<span class="rail-object-id">' + esc(t.subject_ref) + '</span>'
        + '</div>';
    }} else {{
      html += '<div class="rail-object-empty">'
        + '这次运行没有归属对象——这只盒子不针对某个特定业务对象</div>';
    }}
    if (!t.ops || !t.ops.length) {{
      // **旧记录没有轨迹就说没有**——不拿别的数来凑。
      // 「加落盘之前跑的」+ 上面的日期：读者一眼能看出这是**哪一次**运行
      // 没有轨迹，而不是「这只盒子没跑过」。
      //
      // 注意这里**不画声明的 op 链**：没有轨迹 ≠ 一跳没跑。
      // 那条记录是「加落盘之前跑的」，我们压根不知道它跑过什么，
      // 画一串灰色「未执行」等于**编造**它没跑。
      html += '<div class="rail-empty">这次运行没有 op 轨迹（加落盘之前跑的）。</div>';
    }} else {{
      // **声明的链 + 实际跑的，两边一起画**。
      // 只画跑过的：失败那次跑了两跳，读者会把「只跑了两跳」
      // 误读成「这只盒子只有两跳」。
      // 跑过但没跑到的跳，画成灰色「未执行」，并说明这次停在哪。
      const ran = {{}};
      for (const op of (t.ops || [])) ran[op.op_id] = op;
      const declared = (t.declared_ops && t.declared_ops.length)
        ? t.declared_ops : (t.ops || []).map(o => o.op_id);
      // **旧 op id 别名表**：op id 逐次落在 op_trace 里——那是历史运行的事实。
      // 改名之后，老记录的 trace 里仍是旧名，声明链里已是新名。
      // 不认一下，老记录会显示成「这次一跳都没跑到」——真相是它跑完了。
      const ranOp = (id) => ran[id]
        || (LEGACY_OP_IDS[id] ? ran[LEGACY_OP_IDS[id]] : null);
      const missing = declared.filter(id => !ranOp(id));
      // **组件清单**（声明面）：这一盒子应该跑哪几块、每块的接口契约、
      // 每块**配了**哪些插件。
      //
      // **递归**（M8）：盒子 → 复合组件 → 作业组件。
      // 复合组件的子组件**缩进**显示——它是一层，不是一跳。
      // 旧记录没有它 → 退回到只有 op id 的平铺列表。
      const comps = {{}};
      const compFlat = [];
      const walkComps = (nodes, depth) => {{
        for (const c of nodes || []) {{
          comps[c.op_id] = c;
          compFlat.push({{ c: c, depth: depth }});
          if (c.children && c.children.length) walkComps(c.children, depth + 1);
        }}
      }};
      walkComps(t.components || [], 0);
      const rows = compFlat.length
        ? compFlat.map(x => x.c.op_id)
        : declared;
      // **插件的执行事实**（这次真的跑了哪些、跑成没跑成）。
      // `op_id` 为空的那些是**盒级**插件（不属于任何一跳）。
      const execByOp = {{}};
      const boxPlugins = [];
      for (const f of (t.plugins || [])) {{
        if (!f.op_id) {{ boxPlugins.push(f); continue; }}
        (execByOp[f.op_id] = execByOp[f.op_id] || []).push(f);
      }}
      html += '<div class="rail-ops">';
      for (const opId of rows) {{
        const op = ranOp(opId);
        const depth = compFlat.length
          ? (compFlat.find(x => x.c.op_id === opId) || {{ depth: 0 }}).depth
          : 0;
        const comp = comps[opId];
        const executed = execByOp[opId] || [];
        // **「配了但没调用」只在有执行记录时才算**：
        // 加落盘之前跑的记录压根没有插件事实——
        // 那不是「没调用」，是**不知道**（写成「未调用」就是编造）。
        const declaredPlugins = (t.has_plugin_trace && comp && comp.plugins) || [];
        // 「闸没跑」是最危险的一种（链看起来是通的，
        // 而守着它的那道闸一次都没跑过）——所以它得看得见。
        const notRun = declaredPlugins.filter(d =>
          !executed.some(e => e.id === d.id && e.extension_point === d.extension_point));
        const pluginFacts = renderRailPluginFacts(executed, notRun);
        const badge = (executed.length + notRun.length)
          ? ('<span class="rail-op-plugins" title="这一块上挂了 '
              + (executed.length + notRun.length) + ' 个插件（点开看）">⚙ '
              + (executed.length + notRun.length) + '</span>')
          : '';
        const io = (comp && comp.input && comp.output)
          ? ('<span class="rail-op-io"' + (depth ? ' style="padding-left:' + (depth * 14 + 16) + 'px"' : '')
             + '>' + esc(comp.input) + ' → ' + esc(comp.output) + '</span>')
          : '';
        // 认旧名跑的那一跳：正文用**当前**的 op 名，鼠标悬停能看到
        // 那次运行里记的旧名。名字换了，但那次运行的事实一个字没改。
        const legacy = (op && op.op_id !== opId)
          ? ` title="这次运行里记的旧 op id：${{esc(op.op_id)}}"` : '';
        const head = (op
          ? ((op.status === 'completed')
              ? '<span class="rail-op-status">✓</span>'
              : ((op.status === 'failed')
                  ? '<span class="rail-op-status">✕</span>'
                  : '<span class="rail-op-status">·</span>'))
          : '<span class="rail-op-status">○</span>');
        const tag = (op ? '' : '<span class="rail-op-tag">未执行</span>');
        const cls = (!op ? 'skip' : (op.status === 'completed' ? 'ok' : (op.status === 'failed' ? 'bad' : 'wait')));
        const indent = depth ? ' style="padding-left:' + (depth * 14) + 'px"' : '';
        const compMark = (comp && comp.composite)
          ? '<span class="rail-op-tag">段</span>' : '';
        const row = '<span class="rail-op ' + cls + '"' + legacy + indent + '>'
          + head
          + '<span class="rail-op-id">' + esc(opId) + '</span>'
          + compMark
          + tag
          + badge
          + '</span>'
          + io;
        if (pluginFacts) {{
          // **有插件才做成可展开的**：没有插件的行不该假装能展开。
          html += '<details class="rail-comp"><summary>' + row + '</summary>'
            + '<div class="rail-plugin-list">' + pluginFacts + '</div>'
            + '</details>';
        }} else {{
          html += '<div class="rail-comp">' + row + '</div>';
        }}
        if (op && op.error) {{
          html += '<div class="rail-op-err">' + esc(op.error) + '</div>';
        }}
      }}
      html += '</div>';
      if (!t.has_plugin_trace) {{
        // **旧记录没有插件执行记录**——照实说没有，不写成「未调用」
        // （跟「这次运行没有 op 轨迹」同一族纪律）。
        html += '<div class="rail-object-empty">'
          + '这次运行没有插件执行记录（加落盘之前跑的）。</div>';
      }}
      // **盒级插件**（box.escalate / box.verify）：它不属于任何一跳，
      // 所以挂在**盒子**这一层（跟宾语那一行同层）。
      if (boxPlugins.length) {{
        const boxFacts = renderRailPluginFacts(boxPlugins, []);
        html += '<details class="rail-comp rail-comp-box"><summary>'
          + '<span class="rail-op rail-op-box">'
          + '<span class="rail-op-id">盒级插件</span>'
          + '<span class="rail-op-plugins">⚙ ' + boxPlugins.length + '</span>'
          + '</span></summary>'
          + '<div class="rail-plugin-list">' + boxFacts + '</div>'
          + '</details>';
      }}
      if (missing.length) {{
        html += '<div class="rail-note">这次有 ' + missing.length + ' 跳未执行：'
          + esc(missing.join(' · ')) + '</div>';
      }}
    }}
    html += '</div>';
  }}
  html += '</div>';
  return html;
}}

function fmtClock(iso) {{
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso).slice(5, 16).replace('T', ' ');
  const t = d.toLocaleTimeString();
  // **不是今天的就显示日期**。
  // 只显示时间的话，6 天前的那次运行会显示成「08:40:15」——
  // 看着就像刚刚跑的，而这个面板答的恰恰是「**刚才**发生了什么」。
  // 读的人（和看板自己）都会把它当成当前状态。
  const now = new Date();
  if (d.toDateString() === now.toDateString()) return t;
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return mm + '-' + dd + ' ' + t;
}}

// 轨迹面板每 2 秒跟着数据走，但**结构没变就不重建**：
// 重建会把滚动位置弹回顶部，读者正在看的那条 op 会跳走。
function ensureRail(el, data) {{
  const sig = JSON.stringify([
    (data.op_trails || []).map(t => [
      t.box_id, t.task_run_id, (t.ops || []).map(o => o.op_id + ':' + o.status).join(','),
    ]),
    _railTab,   // 换了 Tab = 结构变了 = 该重建
  ]);
  if (el.dataset.sig !== sig) {{
    el.innerHTML = renderRailColumn(data);
    el.dataset.sig = sig;
  }}
}}

// ===== 总览页中栏：一段可滚画面 =====
//
// 中栏自己滚，不整页滚。
//
// **曾经是三段**：固定头（视图 / 范围的选择器）+ 可滚画面 + 固定底（输入框）。
// 现在只剩**一段**：
//   - 固定底没了 —— 输入框搬去左栏底部的浮钮了（那 105px 让给图）；
//   - 固定头也没了 —— **筛选条搬去中栏左边那一条**（跟拓扑视图一个位置）。
//     固定头那一行是竖向空间，而图是按可视高度卡满的：
//     顶上横着 97px 的芯片，图就永远小一截。
//
// **中间那段要自己记住滚动位置**：页面每 2 秒重画一次
// （setInterval(tick, 2000) → render → innerHTML = html），
// 重建会把 scrollTop 弹回 0——读者正翻到一半的拓扑图，两秒后被拉回顶部。
// 轨迹面板早就有同样的毛病，用「结构没变就不重建」治（ensureRail）；
// 中栏的画面每轮都在变（RUNS / ACCEPTANCE 数字一直在动），那个办法用不上，
// 所以这里**记下位置再放回去**。
function ensureContentShell() {{
  let scroll = document.getElementById('content-scroll');
  if (!scroll) {{
    const content = document.getElementById('content');
    // 中栏 = 一段可滚画面 + 一层**浮在左边缘的筛选抽屉**。
    // **既没有固定头，也没有固定底**：
    // 筛选条在抽屉里（两个视图同一个位置，默认收起），
    // 输入框在左栏底部的浮钮里。
    content.innerHTML = '<div id="content-scroll" class="content-scroll"></div>'
      + '<div class="filter-layer">'
      + '  <button type="button" class="filter-tab" id="filter-tab"'
      + '          data-filter-toggle aria-expanded="false"></button>'
      + '  <div class="filter-drawer" id="filter-drawer"></div>'
      + '</div>'
      // 右边缘那层：资产（与左边对称）
      + '<div class="object-layer">'
      + '  <button type="button" class="obj-tab" id="obj-tab"'
      + '          data-object-toggle aria-expanded="false"></button>'
      + '  <div class="obj-drawer" id="obj-drawer"></div>'
      + '</div>';
    scroll = document.getElementById('content-scroll');
  }}
  return scroll;
}}

// ===== 任务描述输入框 =====
//
// 它是总览页的**自然语言投料口**：写一句业务需求，投给当前范围里
// 「吃自然语言」的那只盒——**按能力找，不按 id 硬编码**
// （跟服务端 resolve_text_intake 同一口径）。
//
// 当前范围里没有这种盒子时，**框灰掉并写明原因**：
// 一个灰掉的框配一句「这个范围里没有能接自然语言的盒子」，
// 比一个能写却不知道会投去哪的框强。
function composerTargets(data) {{
  const scope = scopeBoxIds(data);
  const out = [];
  for (const b of (data.box_stats || [])) {{
    if (scope && !scope.has(b.box_id)) continue;
    for (const e of (b.task_entries || [])) {{
      if (!e.accepts_free_text) continue;
      out.push({{
        box_id: b.box_id,
        task_type: e.task_type,
        name: (b.meta && b.meta.display_name) || b.box_id,
      }});
    }}
  }}
  return out;
}}

function composerNote(text, kind) {{
  const el = document.getElementById('composer-note');
  if (!el) return;
  el.textContent = text || '';
  el.className = 'composer-note' + (kind ? ' ' + kind : '');
}}

function renderComposer(data) {{
  const fab = document.getElementById('composer-fab');
  const pop = document.getElementById('composer-pop');
  if (!fab || !pop) return;
  const targets = composerTargets(data);

  // **浮钮常驻在左栏底部**：它是「随时可以提一件事」的入口，
  // 不占任务列表的位置（浮窗才占，而且浮窗是盖着的）。
  fab.setAttribute('aria-expanded', _composerOpen ? 'true' : 'false');
  fab.title = _composerOpen ? '收起' : '提交任务';

  // **浮窗的开合只改 class，不重建**——
  // 重建会清掉读者已经写下的那半句话（页面每 2 秒重画一次）。
  pop.classList.toggle('is-open', _composerOpen);

  // 内容结构没变就不重建（见上）；变了才重画（换了范围 → 投料目标变了）。
  const sig = JSON.stringify(targets);
  if (pop.dataset.sig === sig) return;
  pop.dataset.sig = sig;

  const none = targets.length === 0;
  const many = targets.length > 1;
  let head;
  if (none) {{
    head = '这个范围里没有能接自然语言的盒子'
      + '（每只盒的投料口在它自己的详情页里）';
  }} else if (many) {{
    head = '投给：<select id="composer-box">'
      + targets.map(t => '<option value="' + esc(t.box_id + '|' + t.task_type) + '">'
          + esc(t.name) + '</option>').join('')
      + '</select>';
  }} else {{
    head = '投给：<b>' + esc(targets[0].name) + '</b>'
      + '<span class="composer-target-sub">（' + esc(targets[0].task_type) + '）</span>';
  }}

  pop.innerHTML = '<div class="composer-head">'
    + '<span class="composer-label">任务描述</span>'
    + '<span class="composer-target">' + head + '</span>'
    + '</div>'
    + '<div class="composer-row">'
    + '<textarea id="composer-text" class="composer-text" rows="3"'
    + (none ? ' disabled' : '')
    + ' placeholder="' + (none
        ? '当前范围里没有能接自然语言的盒子'
        : '写一句业务需求……（Enter 投递，Shift+Enter 换行）')
    + '"></textarea>'
    + '<button type="button" id="composer-send" class="composer-send"'
    + (none ? ' disabled' : '') + '>投递</button>'
    + '</div>'
    + '<div class="composer-note" id="composer-note"></div>';

  const ta = document.getElementById('composer-text');
  const btn = document.getElementById('composer-send');
  if (btn) btn.addEventListener('click', composerSubmit);
  if (ta) {{
    ta.addEventListener('keydown', (ev) => {{
      if (ev.key === 'Enter' && !ev.shiftKey) {{
        ev.preventDefault();
        composerSubmit();
      }}
    }});
  }}
}}

async function composerSubmit() {{
  const ta = document.getElementById('composer-text');
  if (!ta) return;
  const text = (ta.value || '').trim();
  if (!text) {{
    composerNote('先写一句再投递。', 'warn');
    return;
  }}
  const targets = composerTargets(_lastData);
  if (!targets.length) {{
    composerNote('这个范围里没有能接自然语言的盒子——投不了。', 'err');
    return;
  }}
  let target = targets[0];
  const sel = document.getElementById('composer-box');
  if (sel && sel.selectedIndex >= 0) {{
    const parts = String(sel.value || '').split('|');
    const hit = targets.find(t => t.box_id === parts[0] && t.task_type === parts[1]);
    if (hit) target = hit;
  }}
  composerNote('投递中……');
  try {{
    const resp = await fetch('/api/structure', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{
        text: text,
        box_id: target.box_id,
        task_type: target.task_type,
      }}),
    }});
    const data = await resp.json();
    if (!resp.ok) {{
      composerNote('没投进去：' + (data.error || resp.status), 'err');
      return;
    }}
    ta.value = '';
    const note = document.getElementById('composer-note');
    if (note) {{
      note.className = 'composer-note ok';
      note.innerHTML = '已投给 <b>' + esc(target.name) + '</b>：'
        + esc(data.status || '') + ' · 验收 '
        + esc(data.acceptance_status || '')
        + ' · <a href="' + esc(boxHref(target.box_id)) + '">看产出</a>';
    }}
    tick();   // 让左栏立刻出现这件任务
  }} catch (e) {{
    composerNote('投递失败：' + (e && e.message ? e.message : e), 'err');
  }}
}}

function esc(s) {{
  return String(s).replace(/[&<>"]/g, c => (
    {{ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }}[c]));
}}

// ===== 拓扑画布缩放适配 =====
//
// 拓扑画布的宽度是**算出来的固定像素**（环半径 + 卡片宽度）。
// 右边加了一条轨迹栏之后，内容列变窄了，画布不会自己缩——
// 它会从右边溢出，把轨迹栏挤出屏幕（页面多出一条横向滚动条）。
//
// 缩放不能只写 `transform: scale()`：**transform 不改布局盒**——
// 视觉缩了，占位还是原来那么宽，宿主按原宽度裁切，
// 于是画布右边被切掉一截（而缩放本身看着是对的，最难查）。
// 所以这里把整张画布放进一个「缩放层」，并把这一层的宽高设成 W*k / H*k：
// 视觉尺寸与占位始终一致。
//
// 下限 0.6：再小就读不清了。那种情况下宁可让宿主**横向滚动**
// （.radial-host 的 overflow-x），也不把拓扑压成看不清的一团。
function fitRadial() {{
  const radial = document.querySelector('.radial');
  if (!radial) return;
  const scaler = radial.parentElement;
  const host = radial.closest('.radial-host');
  if (!scaler || !host) return;
  const W = parseFloat(radial.style.width) || 0;
  const H = parseFloat(radial.style.height) || 0;
  if (!W || !H) return;
  const avail = host.clientWidth;
  // **高度也要照顾**：只按宽度缩的话，画布比一屏高 →
  // 图看不全，读者得滚。高度从**滚动容器**取（它的高度由外层 flex 布局定，
  // 不由内容定，所以不是循环依赖）：`.content-scroll` 在总览页是
  // `flex:1 1 auto; min-height:0`，高度 = 外层分给它的那份，跟画布多高无关。
  const box = radial.closest('.content-scroll');
  let availH = box ? box.clientHeight : 0;
  // 缩放层自己的上下外边距也占地方：不算进去，图就比可视区高出一截，
  // 读者得再滚一下才看得全整个环——**看一半的图比看小图更糟**。
  if (availH > 0) {{
    const cs = getComputedStyle(scaler);
    availH -= (parseFloat(cs.marginTop) || 0) + (parseFloat(cs.marginBottom) || 0);
  }}
  // 图注（三种线型）**不在流里**（绝对定位，贴在 Scope 虚线框正下方），
  // 所以它不占高度——图能吃满整屏高度。
  let k = Math.max(0.6, Math.min(1, avail / W));
  // 高度那条的下限 0.45：**再小就读不清了**。
  // 低于这个比例时，宁可让读者滚一下（图的上面那段还在画面里），
  // 也不把整张环缩成一团——缩到 0.3 就没人读得动接线了。
  //
  // 正常窗口下这条用不上：视口够高就能一屏看全（k = 可视高度 / 画布高度）。
  // **图的大小是按视口高度定的**——窗口矮 100px，图就小一截，
  // 所以验收时的视口高度要跟用户浏览器里的**实际视口**一样（浏览器边框
  // 不算页面高度），否则拿无头浏览器的整屏截图去比，量到的是另一张图。
  if (availH > 0) k = Math.max(0.45, Math.min(k, availH / H));
  if (k < 1) {{
    // **缩放加在画布上，不是加在这一层上**。
    // 这一层已经按 W*k / H*k 收窄了，再对它做 scale 就等于缩两次：
    // 视觉宽度变成 W*k*k，而它的 overflow:hidden 仍在 W*k 处裁切
    // ——画布右边于是被切掉一截（缩放看着是对的，最难查）。
    scaler.style.width = (W * k) + 'px';
    scaler.style.height = (H * k) + 'px';
    radial.style.transform = 'scale(' + k + ')';
    radial.style.transformOrigin = 'top left';
  }} else {{
    scaler.style.width = '';
    scaler.style.height = '';
    radial.style.transform = '';
    radial.style.transformOrigin = '';
  }}
  // **图注摆在 Scope 虚线框的正下方**。
  //
  // 位置**量出来**，不写死像素：框的形状随协作范围变（环 / 星），
  // 框底在哪儿，图注就在它下面 6px——
  // 它解释的是这张图，而虚线框就是这张图的边界，紧挨着才说得清。
  //
  // **必须量缩放之后的位置**（框是画布里的 SVG，跟着一起缩），
  // 所以这段放在设置 transform 之后。
  const main = radial.closest('.radial-main');
  const foot = main ? main.querySelector('.radial-foot') : null;
  const field = radial.querySelector('.edge-field');
  if (foot && field && main) {{
    const fb = field.getBoundingClientRect();
    const mb = main.getBoundingClientRect();
    foot.style.left = Math.round(fb.left - mb.left) + 'px';
    foot.style.top = Math.round(fb.bottom - mb.top + 6) + 'px';
    foot.style.width = Math.round(fb.width) + 'px';
  }}
}}

// 范围切换：纯显示过滤，不改服务端口径。
// 换范围只该换「看哪些盒子」，不该悄悄换掉验收率的算法——
// 所以顶部分母一直是服务端给的那个数。
function applyScopeFilter() {{
  const cards = document.querySelectorAll('[data-box-scope]');
  let shown = 0;
  for (const el of cards) {{
    const match = _scopeFilter === ALL_SCOPES
      || el.getAttribute('data-box-scope') === _scopeFilter;
    el.style.display = match ? '' : 'none';
    if (match) shown += 1;
  }}
  const note = document.getElementById('scope-empty');
  if (note) note.style.display = shown === 0 ? '' : 'none';
  // 这里原来还同步一个 `#box-count`（就是被删掉的「beeBoxes in Flight (N)」
  // 标题里的那个数）。元素没了，代码也跟着走——留着它就是一条查不到
  // 元素的死分支，读代码的人会以为那个计数还在页面上。
}}

// 价值流 → 配色（归属数据来自服务端 box.meta，声明式，不再按 box_id 关键词猜测）
// 两条 rgb，不是四条 rgba：面和面之间的明暗差要能**算**出来，
// 不然六个面共用一个透明度，立方体就读成一块玻璃砖而不是六个面。
// core = 主题色（受光面），edge = 同色系更深一档（背光面 + 边线）。
const VS_PALETTE = {{
  'Software Delivery': {{ core: '124,58,237', edge: '91,33,182' }},
  'Order Fulfillment': {{ core: '59,130,246', edge: '30,64,175' }},
  // WMS 走琥珀色：跟紫（软件交付）、青（费用报销）都不撞，
  // 三条价值流在一屏上分得开
  'Warehouse Management': {{ core: '217,119,6', edge: '180,83,9' }},
  'Expense Reimbursement': {{ core: '13,148,136', edge: '15,118,110' }},
  // 学习线走玫红：跟上面四条都不撞，一屏上分得开是它的老问题
  'Learning': {{ core: '219,39,119', edge: '190,24,93' }},
  // 店铺经营线走石板蓝：跟紫、青、琥珀、玫红都不撞
  'Shopify Store': {{ core: '71,85,105', edge: '51,65,85' }},
}};

function vsPalette(box) {{
  return VS_PALETTE[(box.meta || {{}}).value_stream] || VS_PALETTE['Order Fulfillment'];
}}

function healthOf(box) {{
  if (!box || box.total === 0) return 'none';
  const rate = box.acceptance_rate;
  const n = parseFloat(rate);
  if (n >= 80) return 'good';
  if (n >= 50) return 'warn';
  return 'bad';
}}

// 成熟度 → 铭牌怎么显示。**两个值都显式写出来**，不留「默认=live」的隐式
// else——ResultDef.maturity 是封闭两值，这里也该是封闭两值。
// 多一个合法值而这里没跟上，那只盒子就会落进 else，看起来跟 live 没区别。
const MATURITY_DISPLAY = {{
  live: {{ badge: '', acceptance: null }},
  // 骨架盒的判据是真声明的、腿还没实现，跑出来必然全红。
  // 显示成红色的 0.0% 等于说「实现了但一个都没过」——两件事完全不同。
  skeleton: {{ badge: '<span class="skeleton-badge">未实现</span>', acceptance: '未实现' }},
}};

// 盒子铭牌：Line 是价值流，Box 是业务责任单元
// 盒子卡上的状态徽标：**当前口径**下这只盒子最近一次跑成什么样。
//
// 口径跟着「选中的任务」走：选了任务就看这件任务里的那次运行，
// 没选就看这只盒子最近一次。不选时右栏给的是「每只盒子最近一次」，
// 卡上却写着别的运行 —— 两处口径不一致，读者会以为矛盾。
//
// 三个状态分开说，不合并成一个「失败」：
//   跑挂了（failed）      → 链路中途断了
//   跑完了但判红（rejected）→ 跑完了，判据没过
//   跑完了且通过（accepted）→ 跑完了，判据也过了
// 前两个合成一个「失败」，就分不出「代码写不出来」和「写出来了但不对」。
// **履约层状态的文案**（2026-11-01：状态从 4 个变成 9 个）
// 「跑完了」和「交付了」是两件事——所以文案分开说，
// 不把它们合成一个「失败」。
function runStateLabel(s, acc) {{
  if (s === 'completed') return (acc === 'accepted') ? '交付了' : '跑完';
  if (s === 'failed') return (acc === 'rejected') ? '没交付·没人管' : '跑挂了';
  if (s === 'rejected') return '没交付';
  if (s === 'partially_completed') return '跑了一半·有残留';
  if (s === 'waiting_external') return '等判定';
  if (s === 'retrying') return '重试中';
  return s || '—';
}}

function boxStatePill(box) {{
  const tr = box.task_run;
  const state = tr ? tr.status : box.last_run_state;
  const acc = tr ? tr.acceptance_status : box.last_run_status;
  const at = tr ? tr.at : box.last_run_at;
  let cls = 'none', mark = '—', label = '未跑过';
  if (state === 'failed') {{
    // **failed 现在有两个来源**（2026-11-01 口径改了之后）：
    // - op 跑挂了（没成）
    // - 判据没过、又没有合同例外说怎么办（**没人管**）
    //
    // 两种都写「跑挂了」的话，读者会去查代码，
    // 而真相是「合同里没人接这一件」——查代码查不出来。
    if (acc === 'rejected') {{
      cls = 'warn'; mark = '!'; label = '没交付·没人管';
    }} else {{
      cls = 'bad'; mark = '✕'; label = '跑挂了';
    }}
  }} else if (state === 'rejected') {{
    // 履约层说「没交付」——判据没过，合同决定不交付（2026-11-01 起
    // 履约层的终态 = 交付了没有，不再跟验收层各说各话）
    cls = 'warn'; mark = '!'; label = '没交付';
  }} else if (state === 'partially_completed') {{
    // 链没走完，但**有东西留在现场**（提交 / 部署 / 造的数据）
    cls = 'warn'; mark = '◐'; label = '跑了一半·有残留';
  }} else if (state === 'waiting_external') {{
    // 停在等人判定——得给一个能回答的口子
    cls = 'warn'; mark = '⏸'; label = '等判定';
  }} else if (state === 'retrying') {{
    cls = 'warn'; mark = '↻'; label = '重试中';
  }} else if (state === 'completed') {{
    if (acc === 'rejected') {{
      // 旧记录（判红发生在「验收不改写履约层」的那段时间）
      cls = 'warn'; mark = '!'; label = '跑完·判红';
    }} else if (acc === 'accepted') {{
      cls = 'ok'; mark = '✓'; label = '交付了';
    }} else {{
      cls = 'none'; mark = '·'; label = '跑完·未判定';
    }}
  }}
  const pill = '<span class="box-state ' + cls + '">' + mark + ' ' + label
    + (at ? '<span class="box-state-at">' + esc(fmtClock(at)) + '</span>' : '')
    + '</span>';
  // **等人判定时，给一个能回答的口子**：
  // 停在 waiting_external 的履约，没有这个口子就永远停着。
  if (state === 'waiting_external') {{
    const runId = (tr && tr.task_run_id) || box.last_run_id || '';
    if (runId) {{
      return pill + '<span class="box-state-decide">'
        + `<button onclick="decideRun('${{esc(runId)}}','approve')">放行</button>`
        + `<button onclick="decideRun('${{esc(runId)}}','reject')">不放行</button>`
        + '</span>';
    }}
  }}
  return pill;
}}

// **人在等一次判定时的回答口子**（2026-11-01）
// 放行**不会**把没过的那条判据抹掉——记录里写清「这条是人工放行的、谁放的」。
function decideRun(runId, decision) {{
  const note = window.prompt('判定说明（会记进这次履约的档案）', '');
  if (note === null) return;
  fetch('/api/runs/' + encodeURIComponent(runId) + '/decision', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{decision: decision, note: note}}),
  }}).then(r => r.json()).then(d => {{
    if (d && d.error) {{ window.alert('判定没生效：' + d.error); return; }}
    location.reload();
  }}).catch(e => window.alert('判定没生效：' + e));
}}

// ===== 门牌上的接线一行 =====
//
// 这只盒子在流程里的位置：上游是谁、交给谁、谁把结论反馈回来。
//
// 它在**门牌**上，不在盒子目录卡里——定位是门牌的事（协作边界 / 价值流 / 角色
// 都在那儿），卡只讲接口和表现。同一份信息两处各留一份，迟早对不上。
//
// 上游是**反推**来的（协作边界声明里有「投给我」的那条边），显示名随 id 一起
// 由后端给（box_context 的 _hop）——前端只有当前这一只盒的名字表，
// 自己补会露出原始 id。
function wiringRows(box) {{
  const ctx = box.box_context || {{}};
  const self = ctx.self_name || box.box_id;
  const nm = (h) => esc(h.name || h.id);
  const up = (ctx.fed_by || []).map(nm);
  const down = (ctx.handoffs || []).map(nm);
  const fbIn = (ctx.feedback_from || []).map(nm);
  const fbOut = (ctx.feedback || []).map(nm);
  const arch = (ctx.archive || []).map(nm);
  const chain = (up.length ? up.join(' → ') + ' → ' : '')
    + `<span class="wire-me">${{esc(self)}}</span>`
    + (down.length ? ' → ' + down.join(' → ') : '');
  let rows = `<div class="spec-row"><span class="k">接线</span>`
    + `<span class="v wire">${{chain}}</span></div>`;
  if (fbIn.length || fbOut.length) {{
    const fb = [];
    if (fbIn.length) fb.push('来自 ' + fbIn.join('、'));
    if (fbOut.length) fb.push('回到 ' + fbOut.join('、'));
    rows += `<div class="spec-row"><span class="k">反馈</span>`
      + `<span class="v wire">${{esc(fb.join('；'))}}</span></div>`;
  }}
  // **归档单列**：产物进档案 ≠ 交给下游验。
  // 混进「接线」那一行，读者会以为档案盒接了这份产出——
  // 它根本不接（档案盒是去线上读的，0 个 ref 通道）。
  if (arch.length) {{
    rows += `<div class="spec-row"><span class="k">归档</span>`
      + `<span class="v wire">产物进 ${{esc(arch.join('、'))}}</span></div>`;
  }}
  return rows;
}}

function captionHtml(box, opts) {{
  const meta = box.meta || {{}};
  const maturity = MATURITY_DISPLAY[box.maturity] || MATURITY_DISPLAY.live;
  const isSkeleton = box.maturity === 'skeleton';
  const healthColor = {{ good: '#16a34a', warn: '#f59e0b', bad: '#dc2626', none: '#cbd5e1' }}[healthOf(box)];
  const row = (k, v) => `<div class="spec-row"><span class="k">${{k}}</span><span class="v">${{v ?? '—'}}</span></div>`;
  const rate = maturity.acceptance ?? box.acceptance_rate;
  // 选了任务时，卡上的数字**全部换成这件任务的口径**：
  // RUNS 写「本任务 N 次」，全局的验收率**藏起来**——
  // 它是这只盒子有史以来的验收率，跟这件任务没关系，
  // 跟旁边的状态（这件任务里的那次）摆在一张卡上就是两件事混着说。
  const tr = box.task_run;
  const runsRow = tr
    ? row('本任务 RUNS', (tr.runs != null ? tr.runs : 1) + ' 次')
    : row('RUNS', box.total);
  const accRow = tr ? '' : row('ACCEPTANCE', rate);
  // 接线那一行**只在单盒门牌上**给：总览的卡片挤在一张环里，
  // 接线由画布上的线说，不该再在每张卡上抄一遍。
  const wiring = (opts && opts.wiring) ? wiringRows(box) : '';
  // 规格区的前三行是**这只盒子属于哪个维度**——读者第一眼要认的就是它们，
  // 所以**用概念自己的中文名**，不摆英文。
  //
  // 以前写 `COLLABORATION` / `VALUE STREAM` / `ROLE`，两个毛病：
  // 1. `COLLABORATION` **只说了「协作」，丢了「边界」**——
  //    而「边界」正是关键：它说的是这组盒子在哪一段协作、到哪儿为止。
  //    丢掉它，读者看到的就是一个没有范围的词（读的人直接卡住：
  //    「COLLABORATION 啥意思？」）；
  // 2. **同一行里语言是混的**：这三个键是英文，
  //    紧跟着的「状态」「接线」是中文，一行之内换了语言。
  //
  // **不能改叫 `SCOPE`**：看板里 `scope` 已经指「当前查看的范围」
  // （URL `?scope=`），那是三层命名里的第二层——协作边界不能抢它。
  //
  // `RUNS` / `ACCEPTANCE` 保持英文：它们是**度量**不是维度，
  // 而且紧凑卡（`RUNS 8 · ACCEPTANCE 100.0%`）和工作台用的是同一对词，
  // 改一边就变成两套说法。
  return `<div class="name"><span class="health-dot" style="background:${{isSkeleton ? '#cbd5e1' : healthColor}}"></span>${{meta.display_name || box.box_id}}${{maturity.badge}}<span class="bid">${{box.box_id}}</span></div>
    <div class="spec">
      ${{row('协作边界', scopeLabel(meta.fulfillment_scope || ''))}}
      ${{row('价值流', meta.value_stream)}}
      ${{row('角色', meta.role)}}
      ${{runsRow}}
      ${{accRow}}
      <div class="spec-row"><span class="k">状态</span><span class="v">${{boxStatePill(box)}}</span></div>
      ${{wiring}}
    </div>`;
}}

// ===== 履约盒子空间状态（跨 2s 刷新保持） =====
let _boxState = {{ opStates: {{}}, token: null, artifact: null, running: false, tilt: null }};
// 最近一次拿到的数据：折叠开关要**立刻**重画（不等下一轮 2 秒的刷新），
// 而重画要数据。
let _lastData = null;

function layout2D(ops) {{
  // Z 字折行：每排都左→右，IN 在最左、OUT 在最右（画布 560 宽）。
  //
  // 以前是蛇形——第二排右→左。后果是逻辑上最后一个 op 被甩到最左边，
  // OUT 只能跟着掉到左下角，而读图的人认的尽头在右边：
  // 一眼看过去「链条怎么在这儿往回走」。用户圈出来说 OUT 该在右边，是对的。
  //
  // 折行处走 Z 字回绕：从上排末尾垂直下到中间道，水平回到下排开头，
  // 方向感不丢，也不横穿任何工位框。
  // IN 在左、OUT 在右还顺带对上了栏：IN 紧邻 TASK IN 投料口，
  // OUT 紧邻 ARTIFACTS OUT 产出口，两头各归各的邻居。
  const n = ops.length;
  if (n === 0) return {{ pos: {{}}, height: 160, midY: 96 }};

  const pos = {{}};
  const perRow = n <= 3 ? n : Math.ceil(n / 2);
  const x0 = 100, x1 = 460;
  const spread = (count) => {{
    if (count === 1) return [Math.round((x0 + x1) / 2)];
    const arr = [];
    for (let i = 0; i < count; i++) arr.push(Math.round(x0 + ((x1 - x0) / (count - 1)) * i));
    return arr;
  }};
  const xs1 = spread(perRow);
  for (let i = 0; i < perRow; i++) pos[ops[i]] = {{ x: xs1[i], y: 96 }};

  const rest = ops.slice(perRow);
  const height = rest.length ? 300 : 160;
  const midY = rest.length ? 172 : 96;
  if (rest.length) {{
    const xs2 = spread(rest.length);
    for (let i = 0; i < rest.length; i++) pos[rest[i]] = {{ x: xs2[i], y: 248 }};
  }}

  pos._in = {{ x: 34, y: 96 }};
  pos._out = {{ x: 526, y: rest.length ? 248 : 96 }};
  return {{ pos, height, midY }};
}}

function initBox2D(container, ops) {{
  // BEELINE 栏内部：IN → op1 → ... → opN → OUT，两端左右分居。
  // 验收闸不在这里——它是同级的第四栏（见 initAccGate）。
  // 正交布线：同排横平、折行走 Z 字回绕，无交叉；
  // 令牌沿折线轨道走
  // 盒子边界由外层 .beebox-frame 承担（这里不再画内框）
  // 对外 api：setOpState / moveToken / reset
  const {{ pos, height, midY }} = layout2D(ops);
  let s = `<svg viewBox="0 0 560 ${{height}}" style="width:100%;height:auto;display:block" preserveAspectRatio="xMidYMid meet">
    <defs>
      <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
        <path d="M 0 1.5 L 8 5 L 0 8.5" fill="none" stroke="#94a3b8" stroke-width="1.6"/>
      </marker>
    </defs>`;

  const chain = ['_in', ...ops, '_out'];
  // 端口与工位同 x 时 L 形会退化成连续重复点，去掉，否则令牌多走一格空动画
  const tidy = (pts) => pts.filter((p, i) =>
    i === 0 || p[0] !== pts[i - 1][0] || p[1] !== pts[i - 1][1]);
  const pathTo = {{}};   // key → 到达该节点的折线途径点（不含终点）
  for (let i = 0; i < chain.length - 1; i++) {{
    const a = pos[chain[i]], b = pos[chain[i + 1]];
    // 同排 = 一条横线；跨排 = Z 字回绕（下到中间道 → 横移 → 下到目标行）
    const pts = a.y === b.y
      ? [[a.x, a.y], [b.x, b.y]]
      : [[a.x, a.y], [a.x, midY], [b.x, midY], [b.x, b.y]];
    const clean = tidy(pts);
    s += `<polyline points="${{clean.map(p => p.join(',')).join(' ')}}" class="op-link" fill="none" marker-end="url(#arrow)" />`;
    if (chain[i + 1] === '_out') pathTo._out = clean.slice(1, -1);
  }}

  // IN / OUT 端口：标签放点的上方，跟工位标签（下方）区分开
  s += `<circle cx="${{pos._in.x}}" cy="${{pos._in.y}}" r="13" class="port-2d port-in-2d" />
    <text x="${{pos._in.x}}" y="${{pos._in.y - 22}}" class="port-label">IN</text>
    <circle cx="${{pos._out.x}}" cy="${{pos._out.y}}" r="13" class="port-2d port-out-2d" />
    <text x="${{pos._out.x}}" y="${{pos._out.y - 22}}" class="port-label">OUT</text>`;

  // 工位：矩形机器 + 右上角状态灯 + 下方标签
  for (const op of ops) {{
    const p = pos[op];
    s += `<g class="op-node" id="op-${{op}}">
      <rect class="station" x="${{p.x - 34}}" y="${{p.y - 17}}" width="68" height="34" rx="8" />
      <circle class="lamp" cx="${{p.x + 26}}" cy="${{p.y - 9}}" r="4" />
      <text x="${{p.x}}" y="${{p.y + 34}}" class="op-label">${{op}}</text>
    </g>`;
  }}

  // task 令牌（包裹）
  s += `<g id="task-token" class="token-2d" style="display:none"><rect x="-9" y="-7" width="18" height="14" rx="3" /></g>`;
  s += '</svg>';
  container.innerHTML = s;

  const token = container.querySelector('#task-token');
  let hideWhenDone = false;
  // 沿折线逐段移动（CSS transition 提供段内平滑）
  const runLegs = (pts, i) => {{
    token.style.transform = `translate(${{pts[i][0]}}px, ${{pts[i][1]}}px)`;
    if (i + 1 < pts.length) {{
      setTimeout(() => runLegs(pts, i + 1), 340);
    }} else if (hideWhenDone) {{
      hideWhenDone = false;
      setTimeout(() => {{ token.style.display = 'none'; }}, 340);
    }}
  }};
  return {{
    setOpState(opId, state) {{
      const g = container.querySelector('#op-' + opId);
      if (g) g.setAttribute('class', 'op-node ' + state);
    }},
    moveToken(key) {{
      if (key === null) {{
        // 若令牌正在折线上走，等走完后隐藏；否则直接隐藏
        hideWhenDone = true;
        setTimeout(() => {{ if (hideWhenDone) {{ hideWhenDone = false; token.style.display = 'none'; }} }}, 400);
        return;
      }}
      const p = pos[key];
      if (!p) return;
      hideWhenDone = false;
      token.style.display = '';
      runLegs([...(pathTo[key] || []), [p.x, p.y]], 0);
    }},
    reset() {{
      for (const op of ops) this.setOpState(op, '');
      hideWhenDone = false;
      token.style.display = 'none';
    }},
  }};
}}

// ===== ACCEPTANCE 栏：菱形闸 + 它自己的令牌 =====
// 它跟 BEELINE 平级（同一层、同样的黑盒粒度），但不是流水线的一步。
// 代码路径本来就分开：evaluate_acceptance 在 BeelineExecutor.execute()
// 返回之后单独调（kanban/trigger.py）。这里不画跨栏连线——
// IN / OUT / ACCEPTANCE 三栏之间本来就没有线，栏的左右顺序已经把
// 「投料 → 算 → 判 → 出」讲完了。
function initAccGate(container) {{
  let s = `<svg viewBox="0 0 200 118" style="width:100%;height:auto;display:block" preserveAspectRatio="xMidYMid meet">
    <g class="acc-gate" id="op-_acc">
      <polygon class="station acc-station" points="100,20 134,52 100,84 66,52" />
      <text x="100" y="106" class="op-label">判定</text>
    </g>
    <g id="acc-token" class="token-2d" style="display:none"><rect x="-8" y="-6" width="16" height="12" rx="3" /></g>
  </svg>`;
  container.innerHTML = s;
  const token = container.querySelector('#acc-token');
  const gate = container.querySelector('#op-_acc');
  return {{
    setState(state) {{
      if (gate) gate.setAttribute('class', 'acc-gate ' + (state || ''));
    }},
    arrive() {{   // 令牌从左边滑进菱形——它是从 BEELINE 栏交接过来的
      token.style.display = '';
      token.style.transition = 'none';
      token.style.transform = 'translate(24px, 52px)';
      void token.offsetWidth;                      // 强制回流，让下面这格是真过渡
      token.style.transition = '';
      token.style.transform = 'translate(100px, 52px)';
    }},
    release() {{  // 放行：令牌往右滑出视野（往 ARTIFACTS OUT 那个方向）
      token.style.transform = 'translate(186px, 52px)';
      setTimeout(() => {{ token.style.display = 'none'; }}, 360);
    }},
    hold() {{     // 没通过：令牌留在闸上，不放行
      token.style.display = '';
      token.style.transform = 'translate(100px, 52px)';
    }},
    reset() {{
      this.setState('');
      token.style.display = 'none';
    }},
  }};
}}

function cubeHtml(box) {{
  // 立方体 + 铭牌（不含外层 .box-card 外壳）
  const {{ core, edge }} = vsPalette(box);
  const tilt = _boxState.tilt || {{ rx: -14, ry: -24 }};
  const isSkeleton = box.maturity === 'skeleton';
  return `<div class="cube-scene ${{isSkeleton ? 'is-skeleton' : ''}}" style="--cw:144px;--ch:96px;--cd:62px;">
      <div class="cube-float">
        <div class="cube" style="--core-rgb:${{core}};--edge-rgb:${{edge}};transform:rotateX(${{tilt.rx}}deg) rotateY(${{tilt.ry}}deg)">
          <div class="cube-face cube-back"></div>
          <div class="cube-face cube-left"></div>
          <div class="cube-face cube-right"></div>
          <div class="cube-face cube-top"></div>
          <div class="cube-face cube-bottom"></div>
          <div class="cube-face cube-front"></div>
        </div>
      </div>
      <div class="cube-shadow"></div>
    </div>
    <div class="cube-caption">${{captionHtml(box)}}</div>`;
}}

// 环形视图里的紧凑铭牌：只留「谁 + 是不是未实现 + 跑了多少次」。
// 六行规格（协作边界 / 价值流 / 角色 / 次数 / 验收率）在这个视图里全是噪声——
// 这一屏要回答的是「结构长什么样」，细节点进单盒视图再看。
// 少了它们卡片矮一半，环半径和辐条空档才有地方。
function compactCaptionHtml(box) {{
  const meta = box.meta || {{}};
  const m = MATURITY_DISPLAY[box.maturity] || MATURITY_DISPLAY.live;
  const rate = m.acceptance ?? box.acceptance_rate;
  const tr = box.task_run;
  const stats = tr
    ? '本任务 ' + (tr.runs != null ? tr.runs : 1) + ' 次'
    : 'RUNS ' + box.total + ' · ACCEPTANCE ' + rate;
  return '<div class="name">' + (meta.display_name || box.box_id) + m.badge + '</div>'
    + '<div class="compact-state">' + boxStatePill(box) + '</div>'
    + '<div class="compact-stats">' + stats + '</div>';
}}

function compactCubeHtml(box) {{
  const {{ core, edge }} = vsPalette(box);
  const tilt = _boxState.tilt || {{ rx: -14, ry: -24 }};
  const isSkeleton = box.maturity === 'skeleton';
  return `<div class="cube-scene ${{isSkeleton ? 'is-skeleton' : ''}}" style="--cw:108px;--ch:72px;--cd:48px;">
      <div class="cube-float">
        <div class="cube" style="--core-rgb:${{core}};--edge-rgb:${{edge}};transform:rotateX(${{tilt.rx}}deg) rotateY(${{tilt.ry}}deg)">
          <div class="cube-face cube-back"></div>
          <div class="cube-face cube-left"></div>
          <div class="cube-face cube-right"></div>
          <div class="cube-face cube-top"></div>
          <div class="cube-face cube-bottom"></div>
          <div class="cube-face cube-front"></div>
        </div>
      </div>
      <div class="cube-shadow"></div>
    </div>
    <div class="cube-caption compact">${{compactCaptionHtml(box)}}</div>`;
}}

function renderCube(box) {{
  // CSS 3D 玻璃履约盒（仅用于多盒总览的小盒；单盒聚焦视图是 2D 流水线）
  // 默认角度比以前大（-14 / -24）。立体感靠角度露侧面，
  // 角度给小了立方体就是一张正方形的纸。
  // data-box-scope 供范围切换用；值取自**协作边界声明**的成员表。
  //
  // 卡片是**真链接**而不是 div + click：这样 cmd/中键打开、复制链接、
  // 键盘 Tab 过去全都自动可用。用 click 模拟出来的「可点」卡片
  // 一旦被人用键盘试一次就露馅——它压根不是链接。
  const scope = (box.meta || {{}}).fulfillment_scope || '';
  return `<a class="box-card" href="${{boxHref(box.box_id, _scopeFilter, _view)}}"
     data-box-scope="${{esc(scope)}}">
    ${{cubeHtml(box)}}
  </a>`;
}}

// ===== 环形视图：中心 = 边界内唯一汇点 =====
//
// **中心、环序、两类边全部来自服务端 layout**（`fulfillment_scope_layout` 从各盒
// 协作边界声明的边推导）。前端一个 box_id 都不认，也不判断
// 「哪只盒子该在中心」——那是业务事实，住在盒子里。
//
// 两类边分开画，因为是两件事：
//   环上实线 = 交接（交出去让下一只验）
//   向心虚线 = 累积（这次产出进档案）
// 混成一条就只剩「谁连谁」，流水线就看不出来了。
//
// 方向感：交接边顺时针，累积边全部**向心**入。中心位本身很容易被读成
// 「中心驱动其它盒子」，而实际方向是其它盒子喂给中心——所以累积边的
// 箭头必须一律指着圆心。

const RADIAL_CARD_W = 204;
// 环形视图是讲**结构**的，不该带六行铭牌。卡片一大，环半径就得大到
// 弧线绕得开、而中心卡到环卡的空档又被卡片吃掉——结果弧长得离谱，
// 虚线缩成短桩，两头都接不上。
// 紧凑卡（名字 + 未实现徽章 + 一行实测）把这个空档还回来。
const RADIAL_CARD_H = 170;
const RADIAL_GAP = 50;
// **放射形状**里，源盒那一行与汇点之间留出的**空带**。
//
// 为什么要有它：两条斜辐条要从这条带子里斜着收拢到汇点卡的上沿。
// 行贴得太近时，它们会擦过中间那只源盒的铭牌——
// 一条线从别人的名字上穿过去，比没有这条线还糟。
const STAR_GAP = 70;
// 环半径要比卡高大一倍多，虚线才有地方站：中心卡边框到环卡边框的距离
// 就是 R − 卡高。贴着卡走等于没有连线。
// **1.7 而不是 1.9**：R − 卡高 = 289 − 170 = 119px，辐条站得住；
// 而画布矮了 68px——一屏放不下整个环时，这 68px 就是「要不要滚动」的差别。
const RADIAL_R_FACTOR = 1.7;
// 弦长算够之后再加这么一点富余，免得两张卡刚好贴上
const RADIAL_CHORD_SLACK = 26;
// **交接边离圆心的最小净空**。
//
// 协作边界的交接图**不一定是一条链**——真实的数据依赖图里有「抄近路」的那几条
// （需求→测试、设计→测试、开发→运维）。其中「需求→测试」在六只盒子的环上
// 正好**隔着半圈**：直线画过去，它会从汇点那张卡上**穿过去**——
// 看板上就成了「需求盒连着测试盒，中间夹着档案盒」，读起来像三只串在一起。
//
// 所以直线的净空不够时，那条边改画**朝外鼓的弧**（鼓出去离圆心更远）。
// 这个常数是**净空的下限**；真正的下限是中心卡的对角线半径，
// 守卫（tests/test_box_standard.py）照着前端的同一套几何算。
const RADIAL_CENTER_CLEAR = 110;
// 弧鼓出去时额外留的余量
const RADIAL_ARC_SLACK = 18;
// 汇点卡（中心那只）的实际占位：compactCubeHtml 的 --cw/--ch
// × radial-center 的 scale。绕行时它跟别的卡片一样是障碍。
const RADIAL_CENTER_CARD_W = 108 * 1.14;
const RADIAL_CENTER_CARD_H = 72 * 1.14;
// 画布四周的余量：虚线框离画布边多远。
// **小一点**：画布是按高度卡满的（k = 可视高度 / 画布高度），
// 画布每矮 1px，图就大一点；而画布矮下来的那部分，
// 正好是图上方那条**空带**（框上方那一大片）。
const RADIAL_PAD = 10;
// BeeBox Map 边界离卡片多远
const FIELD_PAD = 18;
// 立方体 3D 投影探出卡片上沿的高度：画布按卡片量高不够，得给它留出来。
// **这一块不能省**：省了，最上面那只盒子的立方体就被画布削平了
// （看着像立方体被切了一刀）。
const CUBE_ALLOW = 46;

// 从盒子中心沿单位方向 (ux,uy) 走到盒子外框的那个点
function rectExit(cx, cy, ux, uy, hw, hh) {{
  const tx = Math.abs(ux) < 1e-6 ? Infinity : hw / Math.abs(ux);
  const ty = Math.abs(uy) < 1e-6 ? Infinity : hh / Math.abs(uy);
  const t = Math.min(tx, ty);
  return {{ x: cx + ux * t, y: cy + uy * t }};
}}

// 这条交接边该画弧吗？——先算直线的净空，不够就朝外鼓一个弧
//
// **净空 = 这条边离圆心最近有多远**。它必须大于中心卡的对角线半径，
// 否则那条线会从中心卡上斜穿过去（线上压着汇点的名字，看板上很难看，
// 而且**没有任何东西会报错**——图照常渲染）。
//
// **弧一律朝外鼓**：鼓出去的那一段离圆心更远，净空只会变大。
// 鼓多高由「差多少净空」决定，不是拍脑袋定的常数。
//
// 返回 null = 画直线；返回一个控制点 = 画二次贝塞尔弧。
function handoffCurve(a, b) {{
  const dx = b.x - a.x, dy = b.y - a.y;
  const L = Math.hypot(dx, dy) || 1;
  const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
  const gap = Math.hypot(mx, my);          // 弦到圆心的距离
  if (gap >= RADIAL_CENTER_CLEAR) return null;   // 直线够安全
  // 垂直于弦、指向远离圆心的那一侧
  let nx = -dy / L, ny = dx / L;
  if (mx * nx + my * ny < 0) {{ nx = -nx; ny = -ny; }}
  // 鼓多高：差多少补多少，再留一点余量
  const h = Math.max(RADIAL_ARC_SLACK,
                     RADIAL_CENTER_CLEAR - gap + RADIAL_ARC_SLACK);
  return {{
    cx: mx + 2 * h * nx, cy: my + 2 * h * ny,   // 控制点
    ax: mx + h * nx, ay: my + h * ny,           // 弧最鼓的那一点（画布要装得下）
    h: h, gap: gap,
  }};
}}

function polar(cx, cy, r, a) {{
  return {{ x: cx + r * Math.cos(a), y: cy + r * Math.sin(a) }};
}}

// ===== 哪些交接边画成线，哪些写成盒子上的字 =====
//
// **只有环上相邻的那几条画线**（主链，一圈清清楚楚）；
// 跨位的交接（真实存在，但画出来会横穿整张图）改成源盒上的一行字：
// 「也交给 WMS Testing」。
//
// **为什么跨位的边不画线**：环上两条边的端点**交替**时，
// 它们的弦必然相交——这是拓扑事实，不是画法能绕开的。
// 而两条交叉的实线在图上是**乱**的：读者顺着一条走会被另一条劈开，
// 读不出「谁交给谁」——而这张图的全部意义就是「谁交给谁」。
//
// 写成一句话反而更准：跨位的交接是**额外**的一条（不是替代主链），
// 「也交给 X」这句话就把这层意思说清楚了。
function splitHandoffs(layout) {{
  const chainPairs = new Set();
  for (let i = 0; i + 1 < layout.ring.length; i++) {{
    chainPairs.add(layout.ring[i] + '>' + layout.ring[i + 1]);
  }}
  const lines = [];
  const badges = {{}};
  for (const [s, d] of layout.handoffs) {{
    if (chainPairs.has(s + '>' + d)) {{
      lines.push([s, d]);
    }} else {{
      (badges[s] = badges[s] || []).push(d);
    }}
  }}
  return {{ lines: lines, badges: badges }};
}}

// 画这张图。
//
// 左栏（筛选条 + 图例）住在图的左边，不横在图上面：
// 图上面那一行是竖向空间，而竖向才是这张图的瓶颈——
// 图例占一整行，图就得缩一截才塞得下（缩小的图看不清接线）。
// 左栏是地图居中后空出来的那一块，白拿。
function renderRadial(layout, stats) {{
  const n = layout.ring.length;
  const byId = {{}};
  for (const s of stats) byId[s.box_id] = s;

  // 这个协作边界是**环**还是**放射**：
  //   ring —— 源盒在环上相邻，相邻即有交接边（交接边画实线）
  //   star —— 源盒之间**没有**交接，各自直投汇点（只画累积虚线）
  //
  // 两种形状的**位置算法不同**，不能共用：
  // 环上「相邻 = 有交接」是环的前提；放射里源盒两两之间都没有交接，
  // 把它们摆在环上相邻的位置，就是在暗示「这两只有关系」——
  // **画出来的是一张撒谎的图**。所以放射的源盒排成**一行**，不排成环。
  const isStar = layout.shape === 'star';

  // 半径由卡片尺寸和数量**算**出来：
  //   横向：相邻两张的弦长 2R·sin(π/n) ≥ 卡宽 + 间隙
  //   纵向：R ≥ 卡高 × RADIAL_R_FACTOR，让虚线辐条站得住
  const R = isStar ? 0 : Math.max(
    (RADIAL_CARD_W + RADIAL_GAP) / 2 / Math.sin(Math.PI / n) + RADIAL_CHORD_SLACK,
    RADIAL_CARD_H * RADIAL_R_FACTOR,
  );
  const step = 2 * Math.PI / n;
  // 一律先在**以圆心为原点**的坐标系里算，最后再平移到画布中心。
  // 直接在画布里猜 W/H，就得靠常数去凑「最远那个点在哪」。
  const pos = {{}};
  if (isStar) {{
    // **放射**：源盒排成一行，在汇点**上方**。
    //
    // 放在上方（不是下方）：汇点卡的铭牌「汇点 · 本边界所有产出落进这里」
    // 挂在它的**下面**，源盒若在下方，那条从中间源盒直下来的辐条
    // 会正穿在这行字上。
    //
    // 行与汇点之间留一条**空带**（STAR_GAP）：两条斜辐条要从这条带子里
    // 斜着收拢到汇点，行太靠上时它们会擦过中间那只盒子的铭牌。
    const pitch = RADIAL_CARD_W + RADIAL_GAP;
    const rowY = -(RADIAL_CARD_H + RADIAL_GAP + STAR_GAP);
    layout.ring.forEach((id, i) => {{
      pos[id] = {{ x: (i - (n - 1) / 2) * pitch, y: rowY }};
    }});
  }} else {{
    layout.ring.forEach((id, i) => {{
      pos[id] = polar(0, 0, R, -Math.PI / 2 + i * step);
    }});
  }}
  const center = layout.center;
  const cpos = {{ x: 0, y: 0 }};

  // ---- 先算点，再画线，最后从实际画出来的坐标倒推画布尺寸 ----
  //
  // 交接边**只画环上相邻的那几条**（主链）；跨位的交接改成源盒上的一行字
  // （见 splitHandoffs 的理由：端点交替的弦必然相交，画出来是乱线）。
  //
  // 相邻的边画直线；净空不够（弦会从汇点那张卡上穿过去）时改画
  // **朝外鼓的弧**——净空能算（见 handoffCurve），
  // tests 里有守卫：每条边的净空必须大于中心卡的半对角线。
  const split = splitHandoffs(layout);
  const handoffLines = [];
  for (const [s, d] of split.lines) {{
    const a = pos[s], b = pos[d];
    const dx = b.x - a.x, dy = b.y - a.y;
    const len = Math.hypot(dx, dy) || 1;
    // 从这张卡的边框出发，落在那张卡的边框上：不管两张在环上差多少角度，
    // 读出来都是「这张交出去、那张接进来」，不会悬在半空
    const p0 = rectExit(a.x, a.y, dx / len, dy / len, RADIAL_CARD_W / 2, RADIAL_CARD_H / 2);
    const p1 = rectExit(b.x, b.y, -dx / len, -dy / len, RADIAL_CARD_W / 2, RADIAL_CARD_H / 2);
    handoffLines.push({{ from: s, to: d, a: p0, b: p1, curve: handoffCurve(p0, p1) }});
  }}
  // 跨位的交接：源盒 id → 目标盒 id 列表（画成盒子上的一行字）
  const extraHandoffs = split.badges;
  // ---- 累积边：沿射线，两端各裁一次 ----
  //
  // 以前所有虚线的**终点都是圆心那一点**，五个箭头在同一个像素上叠成一团，
  // 正好糊在汇点盒子的名字上。每条虚线改成沿自己的射线，
  // 分别落在**中心卡边框的不同位置**——既读得出「都流进档案」，
  // 又不会在圆心打架。
  const feedLines = [];
  for (const s of layout.feeds_center) {{
    if (!pos[s]) continue;
    const dx = pos[s].x - cpos.x, dy = pos[s].y - cpos.y;
    const len = Math.hypot(dx, dy) || 1;
    const ux = dx / len, uy = dy / len;
    feedLines.push({{
      from: s, to: center || s,
      a: rectExit(pos[s].x, pos[s].y, -ux, -uy, RADIAL_CARD_W / 2, RADIAL_CARD_H / 2),
      b: rectExit(cpos.x, cpos.y, ux, uy, RADIAL_CARD_W / 2, RADIAL_CARD_H / 2),
    }});
  }}
  // ---- 反馈边：末位回到入口，闭环 ----
  //
  // 第三类边，单独一类样式。跟交接边长得像就废了：
  // 交接是「产出交出去让下一只验」，反馈是「上一轮结论变成新一轮输入」，
  // 下游根本不会去验它——合成一类，看板上就只剩「谁连谁」。
  const feedbackLines = [];
  for (const [s, d] of (layout.feedback || [])) {{
    if (!pos[s] || !pos[d]) continue;
    const a = pos[s], b = pos[d];
    const dx = b.x - a.x, dy = b.y - a.y;
    const len = Math.hypot(dx, dy) || 1;
    feedbackLines.push({{
      from: s, to: d,
      a: rectExit(a.x, a.y, dx / len, dy / len, RADIAL_CARD_W / 2, RADIAL_CARD_H / 2),
      b: rectExit(b.x, b.y, -dx / len, -dy / len, RADIAL_CARD_W / 2, RADIAL_CARD_H / 2),
    }});
  }}

  // 画布要装得下所有东西：卡片是矩形，只量中心点会裁掉四个角。
  // 横竖分开量——画布强行取方的，底部就会留一条谁也用不上的空白带。
  let spanX = 0, spanY = 0;
  const fitCard = (p) => {{
    spanX = Math.max(spanX, Math.abs(p.x) + RADIAL_CARD_W / 2);
    spanY = Math.max(spanY, Math.abs(p.y) + RADIAL_CARD_H / 2);
  }};
  for (const id in pos) fitCard(pos[id]);
  const fitEdge = (p) => {{
    spanX = Math.max(spanX, Math.abs(p.x) + 20);
    spanY = Math.max(spanY, Math.abs(p.y) + 20);
  }};
  for (const l of handoffLines) {{ fitEdge(l.a); fitEdge(l.b); }}
  // 弧最鼓的那一点也要装进画布——不然它会被裁掉（而且裁得看不出是哪儿错了）
  for (const l of handoffLines) {{
    if (l.curve) fitEdge({{ x: l.curve.ax, y: l.curve.ay }});
  }}
  for (const l of feedbackLines) {{ fitEdge(l.a); fitEdge(l.b); }}
  if (center) {{
    spanX = Math.max(spanX, RADIAL_CARD_W / 2);
    // 中心卡底下还挂一行汇点标签，竖向要多给它留出这一行的位置
    spanY = Math.max(spanY, RADIAL_CARD_H / 2 + 22);
  }}
  // ===== BeeBox Map 的边界 =====
  //
  // 虚线框 = 这个协作边界的 Map 的边界：里面是这个协作边界的全部盒子和它们的接线。
  // 它不是装饰——框里框外是**两个不同的范围**，框外的盒子不属于这个协作边界。
  //
  // 边界跟着卡片走（卡片外面留一圈 FIELD_PAD），不写死位置：
  // 环上多一只盒子，边界跟着长一圈；不跟着长的话，最后一只盒子就骑在框线上。
  const fieldHalfX = spanX + FIELD_PAD;
  const fieldHalfY = spanY + FIELD_PAD;
  // 画布还要装下立方体的 3D 投影：它是 rotateX/rotateY 出来的，
  // **探出卡片上沿**——画布只按卡片量高，探出去那一截就被裁掉，
  // 看上去就是「顶上的盒子被削平了」。
  const canvasHalfY = fieldHalfY + CUBE_ALLOW;
  const W = Math.round((fieldHalfX + RADIAL_PAD) * 2);
  const H = Math.round((canvasHalfY + RADIAL_PAD) * 2);
  const cx = W / 2;
  // **纵向的中心是 H/2，不是 W/2**。以前这里写的是 cx（宽的一半），
  // 于是整张环竖着偏移了 (W-H)/2 —— 顶部那张卡的立方体探出画布被裁掉，
  // 而画布看上去是正常的，最难查。
  const cy = H / 2;

  const edges = [];
  // BeeBox Map 的边界（虚线）：先画 → 压在所有连线**下面**。
  // 框 = 这个协作边界的 Map，里面是本边界的全部盒子和接线；框外的不属于这个协作边界。
  //
  // **框角写的是 Scope**——它标的是「**这个范围到哪儿为止**」。
  //
  // 为什么不是「BeeBox Map」：框上方那行标题已经写着
  // 「<范围> 协作范围的 BeeBox Map」，角标再说一遍是**同一句话说两遍**；
  // 而且它**答错了问题**——角标要回答的是「这条虚线是谁的边界」，
  // 不是「这张图叫什么」（标题已经说了）。
  //
  // **也不写范围名**（WMS 仓储）：标题已经说了，框角再说一遍也是同一句话两遍，
  // 而且框上那份更弱（少了「协作范围」这个限定，读起来像产品名的一部分）。
  //
  // 不用自造词（「活儿」「场」）：业务方看不懂，还得再解释一遍。
  // 「Scope」是这套系统自己的词（fulfillment scope / 协作边界），
  // 界面上也有它——顶部的「范围」筛选条。
  const fieldLabel = 'Scope';
  edges.push(
    '<rect class="edge-field" x="' + (cx - fieldHalfX).toFixed(1) + '"'
    + ' y="' + (cy - fieldHalfY).toFixed(1) + '"'
    + ' width="' + (fieldHalfX * 2).toFixed(1) + '"'
    + ' height="' + (fieldHalfY * 2).toFixed(1) + '" rx="18"/>'
    + '<text class="field-label" x="' + (cx - fieldHalfX + 14).toFixed(1) + '"'
    + ' y="' + (cy - fieldHalfY + 20).toFixed(1) + '">' + fieldLabel + '</text>');
  for (const l of handoffLines) {{
    if (l.poly && l.poly.length > 2) {{
      // **折线**：全是直线段，读起来像「绕开某样东西」。
      const pts = l.poly
        .map(p => (cx + p.x).toFixed(1) + ',' + (cy + p.y).toFixed(1))
        .join(' ');
      edges.push(
        '<polyline data-from="' + esc(l.from) + '" data-to="' + esc(l.to) + '"' +
        ' points="' + pts + '"' +
        ' class="edge edge-handoff" marker-end="url(#arrow-handoff)"/>');
    }} else if (l.curve) {{
      // **弧**：绕不开时的兜底（直线会从汇点卡上穿过去）
      edges.push(
        '<path data-from="' + esc(l.from) + '" data-to="' + esc(l.to) + '"' +
        ' d="M ' + (cx + l.a.x).toFixed(1) + ' ' + (cy + l.a.y).toFixed(1) +
        ' Q ' + (cx + l.curve.cx).toFixed(1) + ' ' + (cy + l.curve.cy).toFixed(1) +
        ' ' + (cx + l.b.x).toFixed(1) + ' ' + (cy + l.b.y).toFixed(1) + '"' +
        ' class="edge edge-handoff" marker-end="url(#arrow-handoff)"/>');
    }} else {{
      edges.push(
        '<line data-from="' + esc(l.from) + '" data-to="' + esc(l.to) + '"' +
        ' x1="' + (cx + l.a.x).toFixed(1) + '" y1="' + (cy + l.a.y).toFixed(1) + '"' +
        ' x2="' + (cx + l.b.x).toFixed(1) + '" y2="' + (cy + l.b.y).toFixed(1) + '"' +
        ' class="edge edge-handoff" marker-end="url(#arrow-handoff)"/>');
    }}
  }}
  for (const l of feedLines) {{
    edges.push(
      '<line data-from="' + esc(l.from) + '" data-to="' + esc(l.to) + '"' +
      ' x1="' + (cx + l.a.x).toFixed(1) + '" y1="' + (cy + l.a.y).toFixed(1) + '"' +
      ' x2="' + (cx + l.b.x).toFixed(1) + '" y2="' + (cy + l.b.y).toFixed(1) + '"' +
      ' class="edge edge-feed" marker-end="url(#arrow-feed)"/>');
  }}
  for (const l of feedbackLines) {{
    edges.push(
      '<line data-from="' + esc(l.from) + '" data-to="' + esc(l.to) + '"' +
      ' x1="' + (cx + l.a.x).toFixed(1) + '" y1="' + (cy + l.a.y).toFixed(1) + '"' +
      ' x2="' + (cx + l.b.x).toFixed(1) + '" y2="' + (cy + l.b.y).toFixed(1) + '"' +
      ' class="edge edge-feedback" marker-end="url(#arrow-feedback)"/>');
  }}

  const card = (id, isCenter) => {{
    const s = byId[id];
    if (!s) return '';
    const p = isCenter ? cpos : pos[id];
    const cls = isCenter
      ? 'box-card radial-center' + (s.maturity === 'skeleton' ? ' is-skeleton' : '')
      : 'box-card';
    // 跨位的交接：写成盒子上的一行字，不画线（见 splitHandoffs）。
    // 名字取目标盒的显示名（不取 box_id——那个是内部标识）。
    // **分两行**（「也交给」/ 名字）：一行太长，会横在「往下一只盒子」
    // 的那条连线上（线被盖掉一截，读起来像线断了）。
    const extra = (extraHandoffs[id] || []).map((t) => {{
      const nm = (byId[t] && byId[t].meta && byId[t].meta.display_name) || t;
      return '<span class="box-extra">'
        + '<span class="box-extra-lead">也交给</span>'
        + '<span class="box-extra-name">' + esc(nm) + '</span>'
        + '</span>';
    }}).join('');
    // 纯字符串拼接，不用模板字符串：`${...}` 只有在反引号里才是插值，
    // 裸露出来就是 SyntaxError——而且页面会停在 Loading，看起来像数据没到。
    // 环上和圆心那张都是真链接：环形视图要回答「谁接谁」，
    // 想点开某一只看细节时不该先得切回平铺。
    return '<a class="' + cls + '" data-box="' + esc(id) + '"'
      + ' href="' + esc(boxHref(id, _scopeFilter, _view)) + '"'
      + ' style="left:' + (cx + p.x - RADIAL_CARD_W / 2).toFixed(1) + 'px;'
      + 'top:' + (cy + p.y - RADIAL_CARD_H / 2).toFixed(1) + 'px">'
      + compactCubeHtml(s)
      + extra
      // 汇点标签挂在卡**下面**当铭牌，不当浮在卡上的贴纸：
      // 放卡顶时它正好压在卡片边框上，而那条向心虚线又从同一个方向过来，
      // 三个东西叠在同一行——「汇点」两个字最后谁都看不清。
      + (isCenter ? '<div class="center-tag">汇点 · 本协作范围所有产出落进这里</div>' : '')
      + '</a>';
  }};

  let cards = layout.ring.map(id => card(id, false)).join('');
  if (center) cards += card(center, true);

  // 图例按**形状**给：放射形状里没有交接边，
  // 还挂着「交接」和「反馈」两行，只会让读者去找不存在的线。
  // **图例住在图下方的一行小字**（.radial-foot）。
  //
  // 为什么在下面而不是左边那条：左边那条是**筛选条**的位置（视图 / 范围），
  // 把图例塞进去，两件不相干的事挤在一列里；而且图例是**注释**，
  // 注释该待在图的下沿（像论文的图注），不该抢读图入口的位置。
  //
  // 只留**三种线型**（交接 / 累积 / 反馈）——读者读图只需要知道线是什么。
  // 「环序 = 生命周期顺序」「跨位的交接写在盒子上」这两行删了：
  // 前者是**画面已经说清楚的事**（环就是环序），后者是**画法的说明**
  // （那张图上写着「也交给 …」的角标，看得见）。
  const legend = isStar
    ? `<div class="radial-foot">
      <span><svg width="26" height="10"><line x1="1" y1="5" x2="25" y2="5" class="edge edge-feed"/></svg>累积：产出直投汇点</span>
    </div>`
    : `<div class="radial-foot">
      <span><svg width="26" height="10"><line x1="1" y1="5" x2="25" y2="5" class="edge edge-handoff"/></svg>交接：交出去让下一只验</span>
      <span><svg width="26" height="10"><line x1="1" y1="5" x2="25" y2="5" class="edge edge-feed"/></svg>累积：产出并进系统档案</span>
      <span><svg width="26" height="10"><line x1="1" y1="5" x2="25" y2="5" class="edge edge-feedback"/></svg>反馈：上一轮结论变成新一轮输入</span>
    </div>`;

  // 左边那条 = **筛选条**（视图 / 范围）；图例在**图的下沿**一行小字。
  //
  // 为什么图例不横在图上面：图上面那一行占的是竖向空间，
  // 而竖向才是这张图的瓶颈（图的宽高接近 1，容器是宽扁的）。
  // 放在图的下沿 = 论文的图注位置：不跟读图入口抢地方，
  // 又紧挨着它解释的那张图。
  return `<div class="radial-wrap"><div class="radial-stage">
    <div class="radial-main">
    <div class="radial-host">
      <div class="radial-scale">
      <div class="radial" style="width:${{W}}px;height:${{H}}px">
      <svg class="radial-edges" width="${{W}}" height="${{H}}" viewBox="0 0 ${{W}} ${{H}}" data-shape="${{layout.shape || 'ring'}}">
        <defs>
          <marker id="arrow-handoff" viewBox="0 0 10 10" refX="9" refY="5"
                  markerWidth="7" markerHeight="7" orient="auto-start-reverse">
            <path d="M 0 0 L 10 5 L 0 10 z" fill="#64748b"/>
          </marker>
          <marker id="arrow-feed" viewBox="0 0 10 10" refX="9" refY="5"
                  markerWidth="7" markerHeight="7" orient="auto-start-reverse">
            <path d="M 0 0 L 10 5 L 0 10 z" fill="#0d9488"/>
          </marker>
          <marker id="arrow-feedback" viewBox="0 0 10 10" refX="9" refY="5"
                  markerWidth="7" markerHeight="7" orient="auto-start-reverse">
            <path d="M 0 0 L 10 5 L 0 10 z" fill="#b45309"/>
          </marker>
        </defs>
        ${{edges.join('')}}
      </svg>
      ${{cards}}
      </div>
      </div>
    </div>
    ${{legend}}
    </div>
  </div></div>`;
}}

// 连线必须接在**看得见**的东西上。
//
// 卡片盒子是 236×196 的透明框，立方体只有 132 宽；按卡片边框算端点，
// 线就悬在盒子外面半个身位——几何全对，视觉上照样是「没接上」。
// 立方体在卡里偏上多少、缩放后多大，JS 猜不出来，也不该猜：
// 所以渲染完直接量真实 DOM，再把每条边的端点吸附到立方体的可见外框上。
//
// 锚点往外扩到**铭牌底边**：铭牌在立方体下方，而环顶那只盒子的正下方
// 正好就是圆心——只按立方体吸附，那条汇入的虚线会从自己的名字上穿过去。
// 左右两边不扩：铭牌比立方体宽，扩了线又会离盒子悬空。
function snapRadialEdges() {{
  const wrap = document.querySelector('.radial');
  const svg = wrap && wrap.querySelector('.radial-edges');
  if (!svg) return;
  const base = wrap.getBoundingClientRect();
  const box = {{}};
  for (const card of wrap.querySelectorAll('.box-card')) {{
    const id = card.getAttribute('data-box');
    const scene = card.querySelector('.cube-scene');
    if (!id || !scene) continue;
    const r = scene.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    const cx = r.left + r.width / 2 - base.left;
    const cy = r.top + r.height / 2 - base.top;
    // 中心那只不做这个扩展：它的铭牌下面还挂着汇点标签，
    // 线要是拉到那一行，就变成「指着标签的空白处」，比穿过名字还糟
    const cap = card.classList.contains('radial-center')
      ? null : card.querySelector('.cube-caption');
    const capBottom = cap
      ? cap.getBoundingClientRect().bottom - base.top - cy
      : r.height / 2;
    box[id] = {{
      cx: cx, cy: cy,
      hw: r.width / 2,
      up: r.height / 2,
      down: Math.max(r.height / 2, capBottom),
    }};
  }}
  if (!Object.keys(box).length) return;
  const isStar = svg.getAttribute('data-shape') === 'star';
  for (const el of svg.querySelectorAll('[data-from]')) {{
    const a = box[el.getAttribute('data-from')];
    const b = box[el.getAttribute('data-to')];
    if (!a || !b) continue;
    if (isStar) {{
      // **放射形状的锚点跟环不一样**。
      //
      // 环里，线按方向从卡片边缘出去：环上的卡片四周都是空的，
      // 出线方向朝里，擦不到铭牌。
      // 放射里源盒排成一行、汇点在下面，线是**斜着**收拢过去的——
      // 按方向算出来的出口在卡片的角上，那条线正好从铭牌上的字穿过去
      // （实测：它压住了「未跑过」那个徽章）。
      //
      // 所以放射的线从源盒的**铭牌下方**出发，落在汇点卡的**上沿**。
      const p0 = {{ x: a.cx, y: a.cy + a.down }};
      const dy = b.cy - p0.y;
      const t = dy === 0 ? 0 : (b.cy - b.up - p0.y) / dy;
      const land = p0.x + (b.cx - p0.x) * t;
      const p1 = {{
        x: Math.max(b.cx - b.hw, Math.min(b.cx + b.hw, land)),
        y: b.cy - b.up,
      }};
      el.setAttribute('x1', p0.x.toFixed(1));
      el.setAttribute('y1', p0.y.toFixed(1));
      el.setAttribute('x2', p1.x.toFixed(1));
      el.setAttribute('y2', p1.y.toFixed(1));
      continue;
    }}
    const dx = b.cx - a.cx, dy = b.cy - a.cy;
    const len = Math.hypot(dx, dy) || 1;
    const p0 = edgeExit(a, dx / len, dy / len);
    const p1 = edgeExit(b, -dx / len, -dy / len);
    el.setAttribute('x1', p0.x.toFixed(1));
    el.setAttribute('y1', p0.y.toFixed(1));
    el.setAttribute('x2', p1.x.toFixed(1));
    el.setAttribute('y2', p1.y.toFixed(1));
  }}
}}

// 四边可以不一样长的出框点：从 (cx,cy) 沿单位方向 (ux,uy) 走到外框。
// 上/下分开，是因为铭牌只把「下」这一边撑长了。
function edgeExit(b, ux, uy) {{
  const tx = Math.abs(ux) < 1e-6 ? Infinity : b.hw / Math.abs(ux);
  const ty = Math.abs(uy) < 1e-6 ? Infinity : (uy > 0 ? b.down : b.up) / Math.abs(uy);
  const t = Math.min(tx, ty);
  return {{ x: b.cx + ux * t, y: b.cy + uy * t }};
}}

function bindTilt() {{
  // 鼠标跟随倾斜（真实感）；状态存 _boxState.tilt，跨 2s 刷新保持
  // **每个场景各绑一个**：以前 querySelector 只取到第一个盒子，
  // 于是 3 只盒子里只有 1 只会跟着鼠标转。加上骨架盒一共 7 只之后，
  // 「只有第一只会动」变成了肉眼可见的坏，而不是没人提的小瑕疵。
  const scenes = document.querySelectorAll('.cube-scene');
  for (const scene of scenes) {{
    scene.addEventListener('mousemove', (e) => {{
      const r = scene.getBoundingClientRect();
      const dx = (e.clientX - r.left) / r.width - 0.5;
      const dy = (e.clientY - r.top) / r.height - 0.5;
      _boxState.tilt = {{ rx: Math.round(-14 - dy * 12), ry: Math.round(-24 + dx * 18) }};
      for (const c of document.querySelectorAll('.cube')) {{
        c.style.transform = `rotateX(${{_boxState.tilt.rx}}deg) rotateY(${{_boxState.tilt.ry}}deg)`;
      }}
    }});
    scene.addEventListener('mouseleave', () => {{
      _boxState.tilt = {{ rx: -14, ry: -24 }};
      for (const c of document.querySelectorAll('.cube')) {{
        c.style.transform = 'rotateX(-14deg) rotateY(-24deg)';
      }}
    }});
  }}
}}

function renderCard(label, value, cssClass) {{
  return `<div class="card">
    <div class="card-label">${{label}}</div>
    <div class="card-value ${{cssClass || ''}}">${{value}}</div>
  </div>`;
}}

// DDD 战术设计视图：result.design_elements 按战术模式分组渲染
//
// **旧名兜底**：产出字段改过名（model_elements → design_elements），
// 改名前跑出来的产出还在落盘里。只认新名 = 那些产出在产出槽里是一片空白，
// 看起来像「这个盒子从没产出过东西」——真相是它产出过，只是字段改了名。
function renderDddDesign(r) {{
  const m = r && (r.design_elements || r.model_elements);
  if (!m) return '';
  const PATTERNS = [
    ['entities', 'ENTITY', 'pat-entity'],
    ['specifications', 'SPECIFICATION', 'pat-specification'],
    ['domain_services', 'DOMAIN SERVICE', 'pat-domain_service'],
    ['domain_events', 'DOMAIN EVENT', 'pat-domain_event'],
    ['domain_metrics', 'DOMAIN METRIC', 'pat-domain_metric'],
  ];
  let h = `<div class="ddd-design"><div class="ddd-goal">目标：${{r.business_goal || ''}}</div>`;
  for (const [key, label, cls] of PATTERNS) {{
    const els = m[key] || [];
    if (!els.length) continue;
    h += `<div class="ddd-group"><span class="ddd-pattern ${{cls}}">${{label}}</span>`;
    for (const el of els) {{
      const elName = el.name || el.entity_id || el.rule_id || el.process_id || el.metric_id;
      h += `<div class="ddd-el"><span class="ddd-name">${{elName}}</span><span class="ddd-trace">← ${{el.trace_to || ''}}</span></div>`;
    }}
    h += `</div>`;
  }}
  h += '</div>';
  return h;
}}

  // 流程图（捕获盒产出）——节点 + 边 + 守卫
// 为什么不再有 type 下拉：抽取结果里的类型由**位置**决定，
// 不在 nodes 里就是节点、在 edge.guard 上就是规则、在 measures 上就是指标。
// 位置不是模型猜的标签，所以没有"猜错要人改"这回事——原先那个下拉
// （rule vs metric vs process 实测仍会错）连同它的人工确认一起退休。
function esc(s) {{
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}}

function renderFlowGraph(r) {{
  const nodes = Array.isArray(r.nodes) ? r.nodes : [];
  const edges = Array.isArray(r.edges) ? r.edges : [];
  if (!nodes.length) return '<div class="fg-empty">(未抽出流程节点)</div>';

  // 每个节点的"下一个"是谁：先按 edges 找，没有出边就顺延到链上下一个
  const nxt = {{}};
  edges.forEach((e) => {{ (nxt[e.from] = nxt[e.from] || []).push(e); }});
  const seen = new Set();
  const guardOf = {{}};
  edges.forEach((e) => {{ if (e.guard) guardOf[e.from + '>' + e.to] = e.guard; }});

  function step(n, i) {{
    const outs = nxt[n.node_id] || [];
    const edge = outs[0];
    const guard = (n.guard || (edge && edge.guard) || '');
    const parts = [];
    parts.push(`<div class="fg-node">
      <span class="fg-seq">${{seen.size + 1}}</span>
      <span class="fg-action">${{esc(n.action)}}</span>
      ${{(n.measures || []).map((m) => `<span class="fg-tag fg-metric" title="要量的指标">度量 ${{esc(m)}}</span>`).join('')}}
      ${{(n.writes || []).map((w) => `<span class="fg-tag fg-obj" title="产出实体">产出 ${{esc(w)}}</span>`).join('')}}
      ${{(n.reads || []).map((rd) => `<span class="fg-tag fg-obj" title="读入实体">读入 ${{esc(rd)}}</span>`).join('')}}
      <span class="rs-trace" title="溯源到原文句子">← ${{esc(n.trace_to || '?')}}</span>
    </div>`);
    if (guard) {{
      parts.push(`<div class="fg-edge"><span class="fg-line"></span><span class="fg-guard" title="转移条件">${{esc(guard)}}</span></div>`);
    }} else if (edge) {{
      parts.push('<div class="fg-edge"><span class="fg-line"></span></div>');
    }}
    seen.add(n.node_id);
    if (edge && edge.to && !seen.has(edge.to)) {{
      const next = nodes.find((x) => x.node_id === edge.to);
      if (next) parts.push(step(next));
    }} else if (!edge && i + 1 < nodes.length) {{
      // 断链（没有边）：按原文顺序顺延，画成一条虚线，不假装有边
      parts.push('<div class="fg-edge fg-dangling"><span class="fg-line"></span></div>');
      if (!seen.has(nodes[i + 1].node_id)) parts.push(step(nodes[i + 1], i + 1));
    }}
    return parts.join('');
  }}

  const chain = step(nodes[0], 0);
  // 从 step 里没能走到的节点（分叉出去的）追加在末尾，不静默丢
  const rest = nodes.filter((n) => !seen.has(n.node_id)).map((n) =>
    `<div class="fg-node fg-orphan"><span class="fg-action">${{esc(n.action)}}</span></div>`
  ).join('');

  return `<div class="fg">${{chain}}${{rest}}</div>`;
}}

function renderRequirementDocument(doc) {{
  if (!doc || !Array.isArray(doc.items)) return '';
  const items = doc.items.map((it) => `
    <div class="rd-item">
      <span class="rd-id">${{esc(it.doc_id || '')}}</span>
      <span class="rd-type">${{esc(it.item_type || '')}}</span>
      <div>${{esc(it.description || '')}}</div>
      <div class="rd-quote">原文：${{esc(it.source_quote || '（未挂到原文句）')}}</div>
      <div class="rd-meta">流程位置：${{esc(it.flow_position || '—')}}${{it.priority ? ` · 优先级：${{esc(it.priority)}}` : ''}}</div>
      <div class="rd-meta">验收标准：${{esc((it.acceptance_criteria || []).join('；') || '—')}}</div>
    </div>`).join('');
  const matrix = Array.isArray(doc.trace_matrix) ? doc.trace_matrix : [];
  const rows = matrix.map((r) => `
    <tr>
      <td>${{esc(r.sentence_id || '')}}</td>
      <td>${{esc(r.text || '')}}</td>
      <td>${{esc(r.role || '')}}</td>
      <td>${{esc((r.claimed_by || []).join('、') || '—')}}</td>
      <td>${{esc(r.status || '')}}</td>
    </tr>`).join('');
  const matrixHtml = rows ? `
    <div class="rd-matrix">
      <div>需求 ↔ 原文追溯矩阵</div>
      <table>
        <thead><tr><th>原文句</th><th>内容</th><th>角色</th><th>被哪些条目认领</th><th>状态</th></tr></thead>
        <tbody>${{rows}}</tbody>
      </table>
    </div>` : '';
  return `<details class="rd-doc">
    <summary>需求文档（${{doc.items.length}} 条 · 可展开）</summary>
    ${{items}}
    ${{matrixHtml}}
  </details>`;
}}

function renderRequirementSet(r) {{
  if (!r) return '';
  // 4 项判据不在这里画——它们跟上面 ACCEPTANCE 区是同一批数据。
  // 重复一遍会让人误以为这是 beeline 的结论，而不是验收判定。
  const nNodes = (r.nodes || []).length;
  const nEdges = (r.edges || []).length;
  return `<div class="rs-pack">
    <div class="rs-head">业务目标：${{esc(r.business_goal || '—')}}</div>
    <div class="rs-hint">流程图：${{nNodes}} 个节点${{nEdges ? ` · ${{nEdges}} 条转移` : ''}} —— 类型由所在位置决定，无需逐条确认</div>
    ${{renderFlowGraph(r)}}
    ${{renderRequirementDocument(r.document)}}
  </div>`;
}}

// ===== ACCEPTANCE：跟 TASK IN / BEELINE / ARTIFACTS OUT 平级的第四栏 =====
// 它跟 beeline 不是一回事。beeline 的 op 是「算指标」，
// acceptance 是「拿盒子声明的判据比对，定过不过」——代码路径本来就在
// BeelineExecutor.execute() 返回之后单独调（kanban/trigger.py）。
// 所以盒内画成 IN → BEELINE → OUT → ACCEPTANCE：产物先摆清楚，
// 再判它过不过；不过的产出照样摆着（它确实是算出来的），
// 但接力口在验收栏里，按钮禁用，下游拿不到没判过的输入。
function renderAcceptance(a) {{
  const rows = Array.isArray(a.acceptance_detail) ? a.acceptance_detail : [];
  const acc = a.acceptance_status;
  const ok = acc === 'accepted';
  // 没产出就没得判。显示 0/0 条判据像「判了但全挂」，那是另一回事。
  if (a.status === 'failed') {{
    return `<div class="ac-summary ac-unknown">履约中止 · 未进入验收</div>`;
  }}
  if (!rows.length) {{
    return `<div class="ac-summary ac-unknown">本次履约没有走 acceptance（${{esc(acc || '未判定')}}）</div>`;
  }}
  const fmt = (v) => {{
    if (v === true) return 'true';
    if (v === false) return 'false';
    if (v === undefined || v === null) return '—';
    if (typeof v === 'number') return String(v);
    return esc(v);
  }};
  const isNa = (r) => r.outcome === 'not_applicable' || r.not_applicable;
  const items = rows.filter((r) => !isNa(r)).map((r) => {{
    // 三态：passed / failed / not_applicable。
    // n/a 绝不能画成 ✓——「这条票型用不上这条判据」和「这条验过了」是两回事，
    // 混起来就变成用 6/6 冒充「全都验过了」。
    const na = isNa(r);
    const passed = !na && !!r.passed;
    const cls = na ? 'na' : (passed ? 'ok' : 'bad');
    const mark = na ? '—' : (passed ? '✓' : '✗');
    const tail = na ? '这条票型用不上' : '';
    return `<div class="ac-row ${{cls}}">
      <span class="ac-mark">${{mark}}</span>
      <span class="ac-metric">${{esc(r.metric)}}</span>
      <span class="ac-rule">${{esc(r.op)}} ${{fmt(r.expected)}}</span>
      <span class="ac-actual">${{na ? tail : `实测 ${{fmt(r.actual)}}`}}</span>
    </div>`;
  }}).join('');
  const nOk = rows.filter((r) => r.outcome === 'passed' || (!r.not_applicable && r.passed)).length;
  const naRows = rows.filter((r) => isNa(r));
  const nNa = naRows.length;
  // 分母只数真正判过的。6 条里 1 条不适用，说「5/6」会让人以为还有一条没过。
  const nJudged = nOk + (rows.length - nOk - nNa);
  const naNote = nNa ? ` · ${{nNa}} 条不适用` : '';
  // **不适用的那几条折起来**：照片路径上它们永远是「不适用」，
  // 摊开三行灰字，家长只会以为漏验了什么。折成一行，要看再点开。
  const naItems = naRows.map((r) => `<div class="ac-row na">
      <span class="ac-mark">—</span>
      <span class="ac-metric">${{esc(r.metric)}}</span>
      <span class="ac-rule">${{esc(r.op)}} ${{fmt(r.expected)}}</span>
      <span class="ac-actual">这次用不上</span>
    </div>`).join('');
  const naBlock = nNa
    ? `<details class="ac-na"><summary>另有 ${{nNa}} 条这次用不上（点开看）</summary>${{naItems}}</details>`
    : '';
  return `<div class="ac">
    <div class="ac-summary ${{ok ? 'ok' : 'bad'}}">
      ${{ok ? '✓ 全部通过' : '✗ 未通过'}} · ${{nOk}} / ${{nJudged}} 条判据${{naNote}}
    </div>
    <div class="ac-rows">${{items}}</div>
    ${{naBlock}}
  </div>`;
}}

// 「有环节没走模型」是产物级事实，不属于「需求集」或「DDD 模型」任何一种
// 视图，所以在产物卡渲染一次、两个盒子共用。
// 只剩一种情况：模型参与了，但某些机械环节按规则走（business_goal 取规则版、
// id 重编号）——那是"LLM 只做语义、机械做校验"的正确应用，不是降级。
// 真正没模型参与的情况已经不存在了：那条腿删了，LLM 不可用就是履约中止。
function ruleAppliedNotice(r) {{
  if (!r) return '';
  const note = r._extractor_note || '';
  if (!note) return '';
  return `<div class="rs-degrade">
    部分处理按规则走 · ${{esc(note)}}<br>
    模型参与了产出，这些环节机械执行
  </div>`;
}}

// ===== 产出视图注册表 =====
// 盒子在 definition.result.view 里声明自己的产出形态，这里按声明分派。
// 以前是「result 里有没有 nodes 字段」猜的——猜错会把一只盒子的产出
// 渲染成另一只盒子的形状，而且不报错，看起来像渲染成功了。
// 声明了 view 却没注册渲染器 → 落到 generic，如实显示 JSON，
// 绝不掉进某个不相关的专用视图。
const ARTIFACT_VIEWS = {{
  flow_graph: renderRequirementSet,
  ddd_design: renderDddDesign,
  receipt: renderReceipt,
  math_review: renderMathReview,
}};

// 小票：抬头 + 商品行表 + 金额区 + 校验结论。
// 校验证据在这一屏直接给结论，不藏进 raw JSON——
// 「算术自洽」是这只盒子唯一能自证的正确性，藏起来等于没有。
function renderReceipt(r) {{
  const items = Array.isArray(r.items) ? r.items : [];
  // 折扣列**只在真有折扣时才出现**。
  // 每张小票都摆一列空格子，读者要逐行确认「这格是不是该有值」，
  // 反而是噪声；而折扣行正是最需要解释的那行——
  // 少了它，`1 × 498 → 290` 看着就像模型算错了。
  // 实测 MUJI：`1x498×5.83折=290.00`，498 和 290 都对，差在被 5.83 折掉了。
  const hasDiscount = items.some((it) => it && it.discount_rate !== null
    && it.discount_rate !== undefined && it.discount_rate !== '');
  const disc = (v) => (v === null || v === undefined || v === '') ? '' : `${{esc(String(v))}}折`;
  const rows = items.map((it, i) => `<tr>
      <td class="rc-no">${{esc(String(it.line_no || i + 1))}}</td>
      <td class="rc-name">${{esc(it.name || '—')}}</td>
      <td class="rc-num">${{esc(String(it.qty ?? ''))}}</td>
      <td class="rc-num">${{esc(String(it.unit_price ?? ''))}}</td>
      ${{hasDiscount ? `<td class="rc-num rc-disc">${{disc(it.discount_rate)}}</td>` : ''}}
      <td class="rc-num">${{esc(String(it.amount ?? ''))}}</td>
    </tr>`).join('');
  const money = (v) => (v === undefined || v === null || v === '') ? '—' : Number(v).toFixed(2);
  const lowConf = Array.isArray(r.low_confidence_fields) ? r.low_confidence_fields : [];
  const meta = [
    ['商户', r.merchant_name],
    ['单号', r.receipt_no],
    ['时间', [r.receipt_date, r.receipt_time].filter(Boolean).join(' ')],
    ['支付', r.payment_method],
  ].filter(([, v]) => v).map(([k, v]) =>
    `<span class="rc-meta-item"><b>${{esc(k)}}</b>${{esc(String(v))}}</span>`).join('');

  return `<div class="rc">
    <div class="rc-head">${{meta || '<span class="rs-hint">未读出抬头</span>'}}</div>
    ${{lowConf.length ? `<div class="rc-lowconf">
      模型自认看不清：${{lowConf.map(esc).join(' · ')}} —— 人工对账时优先核这几项
    </div>` : ''}}
    <table class="rc-table">
      <thead><tr><th>#</th><th>商品</th><th class="rc-num">数量</th><th class="rc-num">单价</th>${{hasDiscount ? '<th class="rc-num">折扣</th>' : ''}}<th class="rc-num">金额</th></tr></thead>
      <tbody>${{rows || `<tr><td colspan="${{hasDiscount ? 6 : 5}}" class="rc-empty">未读出商品行</td></tr>`}}</tbody>
    </table>
    <div class="rc-sum">
      <div><span>小计</span><b>${{esc(money(r.subtotal))}}</b></div>
      <div><span>税额</span><b>${{esc(money(r.tax))}}</b></div>
      <div><span>优惠</span><b>${{esc(money(r.discount))}}</b>${{
        r.included_discount ? `<i class="rc-incl">（含在合计里）</i>` : ''}}</div>
      <div class="rc-total"><span>实付</span><b>${{esc(money(r.total))}}</b></div>
    </div>
    <div class="rs-hint">机械校验只证明「数字对得上」，不证明「字认对了」——
      正确性靠人工对账，盲区写在 definition 顶部。</div>
  </div>`;
}}

// 数学盒：错题训练卡。
//
// 家长拿着这张卡只有两个问题：**错在哪**、**接下来练什么**。
// 所以顺序固定：错题清单 → 训练方案。得分率只是附注——
// 照片里没读出来就写「没有得分率」，**不摆一个 0.00 装成算过**。
function renderMathReview(r) {{
  const questions = Array.isArray(r.wrong_questions) ? r.wrong_questions : [];
  const plan = Array.isArray(r.training_plan) ? r.training_plan : [];
  const types = Array.isArray(r.error_types) ? r.error_types : [];
  const missing = Array.isArray(r.missing_fields) ? r.missing_fields : [];
  const na = (v) => v === 'n/a' || v === null || v === undefined || v === '';
  // **用全局的 esc**：卡上的每一格都是模型写出来的，
  // 不转义的话模型吐一句 <script> 就进了看板上所有人的页面。
  // （别在这里定义同名局部函数——那会把转义悄悄关掉。）

  const masteryText = na(r.mastery)
    ? '没有得分率' : ('掌握度 ' + Number(r.mastery).toFixed(2));
  const chips = types.map((t) => `<span class="mr-chip">${{esc(t)}}</span>`).join('');
  const head = `<div class="mr-head">
    <span class="mr-count">错 ${{questions.length}} 题</span>
    <span class="mr-chip">${{esc(masteryText)}}</span>
    ${{chips}}
  </div>`;

  // **缺了哪几个要说出来**：空着的格子不说，读者会以为「就是这样」。
  const notes = [];
  if (missing.length) {{
    notes.push(`<div class="mr-note">这次没拿到：${{esc(missing.join('、'))}} ——
      那些格子留空了，没有猜。</div>`);
  }}

  const summary = r.training_summary
    ? `<div class="mr-summary">${{esc(r.training_summary)}}</div>` : '';

  const rows = questions.map((q, i) => {{
    const src = q.answer_source === '模型推算'
      ? '<span class="mr-src">（模型推算）</span>' : '';
    return `<tr>
      <td class="mr-no">${{esc(q.no || (i + 1))}}</td>
      <td class="mr-q">${{esc(q.question || '—')}}</td>
      <td class="mr-wrong">${{esc(q.student_answer || '（空）')}}</td>
      <td class="mr-right">${{esc(q.correct_answer || '—')}}${{src}}</td>
      <td><span class="mr-tag">${{esc(q.error_type || '未分类')}}</span>
        ${{q.error_note ? `<div class="mr-note-inline">${{esc(q.error_note)}}</div>` : ''}}</td>
    </tr>`;
  }}).join('');

  const questionBlock = questions.length
    ? `<div class="mr-sec">错在哪</div>
       <table class="mr-table">
         <thead><tr><th>#</th><th>题目</th><th>孩子的答案</th><th>正确答案</th><th>错因</th></tr></thead>
         <tbody>${{rows}}</tbody>
       </table>`
    : '<div class="mr-sec">错在哪</div><div class="mr-empty">这次没读出错题。</div>';

  const plans = plan.map((p) => {{
    const drills = Array.isArray(p.drills) ? p.drills : [];
    const drillHtml = drills.length
      ? `<ul class="mr-drills">${{drills.map((d) => `<li>${{esc(d)}}</li>`).join('')}}</ul>`
      : '<div class="mr-plan-how">（这一组没给具体要练的题）</div>';
    return `<div class="mr-plan">
      <div class="mr-plan-focus">${{esc(p.focus || p.error_type || '针对性训练')}}
        <span class="mr-tag">${{esc(p.error_type || '')}}</span>
        ${{p.minutes ? `<span class="mr-min">约 ${{esc(p.minutes)}} 分钟</span>` : ''}}
      </div>
      ${{p.how ? `<div class="mr-plan-how">怎么练：${{esc(p.how)}}</div>` : ''}}
      ${{drillHtml}}
    </div>`;
  }}).join('');

  const planBlock = plan.length
    ? `<div class="mr-sec">接下来怎么练</div>${{plans}}`
    : '<div class="mr-sec">接下来怎么练</div><div class="mr-empty">这次没有要针对练的错因。</div>';

  const meta = [r.activity, r.observed_at, r.evidence]
    .filter((v) => v !== null && v !== undefined && v !== '')
    .map((v) => `<span class="mr-chip">${{esc(v)}}</span>`).join(' ');

  return `<div class="mr">
    ${{head}}
    ${{notes.join('')}}
    ${{summary}}
    ${{questionBlock}}
    ${{planBlock}}
    <div class="mr-foot">${{meta}}</div>
  </div>`;
}}

function renderArtifactBody(view, result) {{
  const fn = ARTIFACT_VIEWS[view];
  if (!fn) {{
    return `<div class="rs-hint">该盒声明的产出形态 <b>${{esc(view || 'generic')}}</b> `
      + `在看板没有专用视图，如实显示 JSON（看 raw JSON 段）。</div>`
      + `<pre>${{esc(JSON.stringify(result, null, 2))}}</pre>`;
  }}
  return fn(result);
}}

function renderArtifact() {{
  const a = _boxState.artifact;
  if (!a) return `<div class="empty" style="padding:24px 8px;">(等待产出)</div>`;
  // 履约中止：没有产出可摆。摆一张空卡片只会让人以为是「产出为空」，
  // 而真实情况是「压根没跑到产出那一步」——失败原因才是唯一有用的信息。
  if (a.status === 'failed') {{
    return `<div class="artifact-card">
      <span class="artifact-badge badge-failed">ABORTED</span>
      <div class="tid">task_run ${{a.task_run_id}}</div>
      <div class="rej-why">履约中止：<b>${{esc(a.failure || '执行失败')}}</b></div>
      <div class="rs-hint">没有产出，也就没有验收判定。这轮投料不算数，可以直接重试。</div>
    </div>`;
  }}
  const acc = a.acceptance_status || a.status || 'unknown';
  const badge = acc === 'accepted' ? 'badge-accepted' : 'badge-rejected';
  const why = a.rejection_class
    ? `<div class="rej-why">未通过原因：<b>${{REJECT_LABEL[a.rejection_class] || a.rejection_class}}</b></div>`
    : '';
  // 产出的形态由盒子声明（definition.result.view），不靠猜
  const body = renderArtifactBody(a.artifact_view, a.result);
  return `<div class="artifact-card">
    <span class="artifact-badge ${{badge}}">${{acc.toUpperCase()}}</span>
    <div class="tid">task_run ${{a.task_run_id}}</div>
    ${{why}}
    ${{ruleAppliedNotice(a.result)}}
    ${{body}}
    <details><summary>raw JSON</summary><pre>${{JSON.stringify(a.result, null, 2)}}</pre></details>
  </div>`;
}}

// 判据表和接力口都落在 ACCEPTANCE 栏：
// 产出口回答「算出了什么」，验收栏回答「凭什么说它合格、过没过能不能交出去」。
// 两处各留一份判据 = 两处都要跟着改，而它们不会一起变。
// 接力口也在这：它是「验收通过则交付」那句话里的最后两个字。
// 挂在产出口会让一个被闸控制的动作住在闸左边。
function renderAcceptanceInto() {{
  const el = document.getElementById('acc-detail');
  if (!el) return;
  const a = _boxState.artifact;
  el.innerHTML = a
    ? renderAcceptance(a) + renderRelayBar()
    : '<div class="empty" style="padding:18px 6px;">(等待判定)</div>';
}}

let _scene2d = null;      // 2D 场景 api（随 shell 持久，不被 2s 刷新重建）
let _accGate = null;      // ACCEPTANCE 栏的闸（跟 _scene2d 同生命周期，独立 api）
let _shellBox = null;   // 当前 shell 属于哪个 box

// rejected 归因 → 中文标签（runtime.models.RejectionClass）
// 文案按「为什么被拒」写，不写「哪个盒子被拒」：同一个类在不同盒子里指的事一样
const REJECT_LABEL = {{
  empty_input: '投料里没有可设计的业务需求',
  insufficient_coverage: '没覆盖住投料里的全部内容',
  conflict: '业务规则之间自相矛盾',
  structural: '结构 / 引用 / 指标不达标',
}};

// ===== BOX CONTEXT（盒子目录卡）=====
//
// 这张卡是这只盒子的**索引条目**：它吃什么（消费契约）、吐什么（产出契约）、
// 跑得怎么样（实测指标）。像图书馆目录卡那样，一条一条对着看。
//
// **定位信息（协作边界 / 价值流 / 角色 / 接线）不在卡上**——那些在门牌
// （nameplate）上。同一份信息两处各留一份，迟早对不上：门牌改了一句，
// 卡上那句还是旧的。判据也不在卡上：声明值和实测值都归 ACCEPTANCE 栏。
//
// 它不是第五个步骤。四栏跟它是**依赖**关系（同时引用它），
// 不是先后关系，所以它待在四栏下面，不排在链条末尾。
function renderBoxContext(ctx) {{
  if (!ctx) return '';
  const consumes = (ctx.consumes || []).map((c) => {{
    const req = (c.required || []).map((f) => esc(f.name)).join(' · ') || '—';
    return `<div class="ctx-line">
              <div class="ctx-v">${{esc(c.task_type)}}</div>
              <div class="ctx-v ctx-note">${{esc(c.task_schema)}}</div>
              <div class="ctx-v ctx-note">必填 ${{req}}</div>
            </div>`;
  }}).join('');
  const p = ctx.produces || {{}};
  const outFields = (p.fields || []).map(esc).join(' · ');
  return `<div class="ctx-band">
    <div class="ctx-head">BOX CONTEXT · 盒子目录卡 —— 它吃什么、吐什么、跑得怎么样</div>
    <div class="ctx-cols">
      <div class="ctx-sec">
        <div class="ctx-k">消费契约 · 吃进去什么</div>
        ${{consumes || '<div class="ctx-v ctx-note">—</div>'}}
      </div>
      <div class="ctx-sec">
        <div class="ctx-k">产出契约 · 吐出来什么</div>
        <div class="ctx-v">${{esc(p.type)}}</div>
        <div class="ctx-v ctx-note">${{esc(p.result_schema)}}</div>
        <div class="ctx-v ctx-note">${{outFields}}</div>
      </div>
    </div>
    ${{renderBoxMetrics(ctx.metrics)}}
  </div>`;
}}

// 履约度量：definition.metrics 里写的 target（承诺）跟履约历史聚合出的 actual（事实）并排。
// 没有 actual 的盒子，声明的指标就不会出现在这里——宁可空着，
// 也不摆一个算不出来的指标名占位置。
function fmtMetric(v, unit) {{
  if (v === null || v === undefined) return null;
  if (unit === 'pct') return v.toFixed(1) + '%';
  if (unit === 'count') return String(v);
  // 秒跨量级时换算：target 常是 3600 / 7200，直接显示 3600s 没人读得下去
  if (v >= 3600) return (v / 3600).toFixed(1) + 'h';
  if (v >= 60) return (v / 60).toFixed(1) + 'm';
  // 亚 0.1 秒不四舍五入到 "0.0s"——那会把「快得没测出来」
  // 显示成「零耗时」，是假信号的一种
  if (v < 0.1) return '<0.1s';
  return v.toFixed(1) + 's';
}}

function renderBoxMetrics(metrics) {{
  if (!metrics || !metrics.length) return '';
  // 方向由盒子自己声明（direction），不从 unit 反推：
  // 达成率和失败率都是 pct，猜方向会把「失败率 0%」误判成没达标
  const ok = (m) => m.direction === 'lower_is_better'
    ? m.actual <= m.target
    : m.actual >= m.target;
  const cells = metrics.map((m) => {{
    const actual = fmtMetric(m.actual, m.unit);
    const target = fmtMetric(m.target, m.unit);
    let cls = 'ctx-metric';
    let shown;
    if (actual === null) {{
      // 还没测过：明确写「未测」，不能退化成 0——0 是差，未测是没有
      cls += ' untested';
      shown = '未测';
    }} else {{
      if (!ok(m)) cls += ' off';
      shown = actual;
    }}
    const n = m.sample_size;
    const sample = actual === null
      ? '（还没跑过）'
      : `（近 ${{n}} 次 / 窗口 ${{m.window}}）`;
    return `<span class="${{cls}}" title="${{esc(m.definition)}}">
      <span class="ctx-mk">${{esc(m.name)}}</span>
      <span class="ctx-ma">${{esc(shown)}}</span>
      <span class="ctx-mt">目标 ${{esc(target)}} · ${{esc(sample)}}</span>
    </span>`;
  }}).join('');
  // 目录卡上这一段有小标题：读者得知道这些数是**实测**，
  // 不是判据（判据在 ACCEPTANCE 栏）。
  return `<div class="ctx-metrics">
    <div class="ctx-k ctx-metrics-k">实测指标 · 承诺（target）vs 事实（actual）</div>
    <div class="ctx-metric-row">${{cells}}</div>
  </div>`;
}}

function buildShell(boxId, box, entries) {{
  // 静态 shell：只建一次——工位图 DOM 不随 2s 刷新重建
  window._taskEntries = {{}};
  // 接力目标：协作边界声明里「本盒 → 下游」的那些**交接**边
  // （业务信息跟着协作边界走，不在前端硬编码）。
  // **只认真交接**：归档边不是接力目标——档案盒不收上游产出，
  // 把它列进来，接力过去必被投料拒。
  // 显示名取 box_context 随 id 一起给的那份——单盒过滤时前端手里只有
  // 当前这一只盒的名字表，自己补就会露出 box_id 原文。
  // （所以这里也不写任何具体 box_id：前端一旦认得某个名字，
  //   就有能力决定「谁在中心」，而那件事属于接线。）
  window._handoffs = ((box && box.box_context && box.box_context.handoffs) || [])
    .map((h) => ({{ box_id: h.id, display_name: h.name || h.id }}));
  let options = '';
  let ops = [];
  let placeholder = '在这里粘贴 task payload（JSON）。下方「填入示例」可取一份样例。';
  for (const e of entries) {{
    window._taskEntries[e.task_type] = e;
    if (e.payload_kind === 'text') {{
      // 换行符必须写成「反斜杠 + n」两个字符：这段 HTML 整体是 Python f-string，
      // 写成真正的转义会被 Python 提前解释成真换行，把 JS 字符串字面量撑破
      // （控制台报 SyntaxError: Invalid or unexpected token）。注释里也别写真转义。
      placeholder = (
        '在这里写业务表述（下方灰字只是示例，履约前请清空）\\n\\n'
        + '首句是业务目标，之后每句是一条业务事实。\\n'
        + '顿号「、」连接并列项时每项会单独成条。\\n\\n'
        + '示例：\\n'
        + 'wms的流程有入库流程、出库流程、盘点流程。\\n'
        + '出库要先进先出拣货。\\n'
        + '入库处理时长要可度量。'
      );
    }}
    options += `<option value="${{e.task_type}}">${{e.task_type}}</option>`;
    if (e.beeline_ops && e.beeline_ops.length > 0) ops = e.beeline_ops;
  }}
  // 任务类型行：多 task 才给下拉，单 task 直接显示静态文本。
  // 隐藏 input 是为了让 #task-type 的取值路径保持一条——
  // 三处调用方都写 getElementById('task-type').value。
  const taskTypeRow = entries.length > 1
    ? `<div class="task-type-row">
         <label class="task-type-label" for="task-type">任务类型</label>
         <select id="task-type" onchange="onTaskTypeChange()">${{options}}</select>
       </div>`
    : `<div class="task-type-row">
         <span class="task-type-label">任务类型</span>
         <span class="task-type-static">${{esc(entries.length ? entries[0].task_type : '')}}</span>
         <input type="hidden" id="task-type" value="${{esc(entries.length ? entries[0].task_type : '')}}">
       </div>`;
  // 投料框三种形态（text / json / media）由后端按 task_schema 形状决定。
  // media = schema 里有字段声明 media="image"，投的是图不是字。
  const firstEntry = entries.length ? entries[0] : {{}};
  const isMedia = firstEntry.payload_kind === 'media';
  const mediaField = (firstEntry.media_fields && firstEntry.media_fields[0])
    ? firstEntry.media_fields[0] : {{name: 'image', accept: []}};
  // 收什么格式由盒子声明（media_fields[].accept），前端不自己列清单。
  // 之前写 accept="image/*" 是把「浏览器认的」当成「系统认的」：
  // iPhone 的 .HEIC MIME 是 image/heic，一路放行到 API 才 400，
  // 用户等一轮才看到一句读不懂的 JSON。收窄要在投料口就发生。
  const mediaAccept = (mediaField.accept && mediaField.accept.length)
    ? mediaField.accept
    : ['image/jpeg', 'image/png', 'image/webp', 'image/gif'];
  window._mediaAccept = mediaAccept;
  const acceptAttr = mediaAccept.join(',');
  const acceptHint = mediaAccept
    .map((m) => m.replace('image/', '').replace('jpeg', 'jpg').toUpperCase())
    .join(' / ');
  const payloadBox = isMedia
    ? `<div class="media-intake" id="media-intake">
         <input type="file" id="media-file" accept="${{acceptAttr}}" hidden>
         <!-- 手机上的「拍照」：capture=environment 直接调后置相机。
              拖拽 / ⌘V 粘贴是桌面那条路，拍照是手机那条路——两条都得有，
              否则在手机上只能先去相册选一张，再传上来。 -->
         <input type="file" id="media-camera" accept="${{acceptAttr}}" capture="environment" hidden>
         <div class="media-drop" id="media-drop">
           <div class="media-drop-title">把图片拖到这里</div>
           <div class="media-drop-hint">
             或 <button type="button" class="link-btn" onclick="pickMedia()">选择文件</button>
             ，也可以直接 <kbd>⌘V</kbd> 粘贴截图
           </div>
           <div class="media-actions">
             <button type="button" class="media-cam-btn" onclick="pickCamera()">📷 拍照</button>
             <span class="media-cam-note">手机上点它直接调相机</span>
           </div>
           <div class="media-drop-limit">仅支持单张图片，${{acceptHint}} 格式，最大 8 MB</div>
         </div>
         <div class="media-preview" id="media-preview" hidden>
           <img id="media-img" alt="投料预览" />
           <div class="media-nopreview" id="media-nopreview" hidden>
             <b id="media-nopreview-title"></b>
             <span id="media-nopreview-why"></span>
           </div>
           <div class="media-meta">
             <span id="media-name"></span>
             <button type="button" class="link-btn" onclick="clearMedia()">移除</button>
           </div>
         </div>
         <div class="media-error" id="media-error" hidden></div>
       </div>
       <div class="media-fields" id="media-fields" hidden></div>`
    : `<textarea id="task-payload" rows="12" spellcheck="false"
                    oninput="onPayloadInput()"
                    placeholder="${{placeholder}}"></textarea>`;
  document.getElementById('content').innerHTML = `<div class="section">
    <div class="beebox-frame">
      <div class="beebox-nameplate" id="cube-caption"></div>
      <div class="beebox-body">
        <div class="port">
          <div class="port-title" id="port-title">TASK IN · 投料口</div>
          ${{taskTypeRow}}
          ${{payloadBox}}
          <div class="trigger-row">
            <button class="trigger-btn" id="trigger-btn" onclick="triggerTask('${{boxId}}')">▶ 履约</button>
            <button class="ghost-btn" id="sample-btn" onclick="toggleSample()">填入示例</button>
          </div>
          <div id="trigger-result" class="trigger-result"></div>
        </div>
        <div class="lane">
          <div class="lane-title">BEELINE · 履约流水线</div>
          <div id="box2d-stage"></div>
          <div class="lane-ops" id="lane-ops"></div>
        </div>
        <!-- 产出口排在验收前面：先明确产物，再判它过不过，最后才谈交付。
             顺序不能反过来摆——闸并没有拦住产物，REJECTED 的产出照样渲染
             在产出口里（renderArtifactInto 不看 acceptance_status），
             禁用的只是接力按钮。把闸画在产出口前面，它就不像在拦东西了。 -->
        <div class="port">
          <div class="port-title">ARTIFACTS OUT · 产出口</div>
          <div id="artifact-slot"></div>
        </div>
        <div class="lane-acc">
          <div class="lane-title">ACCEPTANCE · 验收闸</div>
          <div id="acc-stage"></div>
          <div class="acc-detail" id="acc-detail"></div>
        </div>
      </div>
      ${{renderBoxContext((box && box.box_context) || null)}}
    </div>
  </div>`;
  onTaskTypeChange();
  initMediaIntake();
  renderMediaFields(firstEntry);

  const stage = document.getElementById('box2d-stage');
  _scene2d = ops.length > 0 ? initBox2D(stage, ops) : null;
  _accGate = initAccGate(document.getElementById('acc-stage'));
  const laneOps = document.getElementById('lane-ops');
  if (laneOps) laneOps.textContent = ops.length > 0 ? ops.join(' · ') : '(该 task type 未绑定 beeline)';
  // shell 重建后恢复工位状态 + 验收闸状态
  if (_scene2d) {{
    for (const op of ops) _scene2d.setOpState(op, _boxState.opStates[op] || '');
  }}
  if (_accGate) _accGate.setState(_boxState.opStates._acc || '');
  _lastArtifactKey = null;   // shell 重建后 slot 是新 DOM，强制重渲 artifact
  renderArtifactInto();
  // 新建的按钮按当前履约状态同步一次：正在跑就禁着，跑完了才能再投
  const btn2 = document.getElementById('trigger-btn');
  if (btn2) btn2.disabled = !!_boxState.running;
}}

let _lastArtifactKey = null;   // 已渲染的 artifact 标识（内容没变就不重建 DOM，保留 details 开合状态）

function renderArtifactInto() {{
  const slot = document.getElementById('artifact-slot');
  if (slot) {{
    const a = _boxState.artifact;
    const key = a ? `${{a.task_run_id}}|${{a.acceptance_status}}` : 'none';
    // 判据表跟着 artifact 一起刷；key 变了才重建，保留 details 开合状态
    if (key !== _lastArtifactKey) {{
      _lastArtifactKey = key;
      // 产出口只摆产物，不过的产出照样摆在这儿——它确实是 beeline 算出来的
      slot.innerHTML = renderArtifact();
    }}
  }}
  // 验收栏独立渲染：shell 重建后它是新 DOM，不能靠 _lastArtifactKey 短路
  renderAcceptanceInto();
}}

// 接力：本盒产出 → 下游盒投料口
// 渲染在 ACCEPTANCE 栏底部：这条链是「算 → 出 → 判 → 交」，
// 「交」这个动作属于判完之后，不属于产物旁边。
// 目标盒子来自协作边界声明里「本盒 → 下游」的交接边
// （盒子之间的关系是业务信息，跟着盒子走，不在前端硬编码）。
// 投料字段按下游 task_schema 裁剪——把捕获盒的 evidence / 抽取者等内部字段
// 一起塞给下游会让人分不清哪些是对方需要的。
function renderRelayBar() {{
  const a = _boxState.artifact;
  const targets = window._handoffs || [];
  if (!a || !targets.length) return '';
  // 履约中止没有产出，也就没有东西可放行。画一个禁用的放行口会读成
  // "东西在这儿只是没过检"——实际是没有东西。别画。
  if (a.status === 'failed') return '';
  // 没验收过的产出不准往下游流——否则下游拿到一份判都没判过的输入，
  // 上游的验收就白做了。REJECTED 时按钮禁用并说明卡在哪条判据上。
  if (a.acceptance_status !== 'accepted') {{
    const failed = (a.acceptance_detail || []).filter((r) => !r.passed)
      .map((r) => r.metric);
    const why = failed.length ? `（未过：${{failed.join('、')}}）` : '';
    return `<div class="relay-bar">
      <button class="relay-btn" disabled>→ 投给下游</button>
      <span class="relay-note">未通过验收，不放行${{why}}</span>
    </div>`;
  }}
  const buttons = targets.map((t) =>
    `<button class="relay-btn" onclick="relayTo('${{t.box_id}}')">→ 投给 ${{t.display_name}}</button>`
  ).join('');
  return `<div class="relay-bar">${{buttons}}<span class="relay-note">验收通过 · 放行下游</span></div>`;
}}

function relayTo(boxId) {{
  const a = _boxState.artifact;
  if (!a) return;
  // 双保险：按钮已禁用之外，函数入口再挡一次——
  // URL 里塞 relay 参数也能绕过 UI
  if (a.acceptance_status !== 'accepted') {{
    const failed = (a.acceptance_detail || []).filter((r) => !r.passed)
      .map((r) => r.metric);
    window.alert(
      '这份产出没通过验收，不能投给下游。'
      + (failed.length ? `\\n未通过的判据：${{failed.join('、')}}` : '')
    );
    return;
  }}
  // 投料口径由下游盒子的 task_schema 决定：
  // 下游只要 set_id / business_goal / requirements（设计盒的输入契约），
  // 不把本盒的 evidence / extractor 之类内部字段塞过去
  const p = a.result || {{}};
  const payload = {{
    set_id: p.set_id, business_goal: p.business_goal,
    context: p.context || '', requirements: p.requirements || [],
  }};
  location.href = `/?box=${{boxId}}&relay=` + encodeURIComponent(JSON.stringify(payload));
}}

// 接力回填：从 URL 的 relay 参数还原投料内容到投料框
function applyRelayFromUrl() {{
  const m = location.search.match(/[?&]relay=([^&]*)/);
  if (!m) return;
  let payload;
  try {{
    payload = JSON.parse(decodeURIComponent(m[1]));
  }} catch (e) {{
    return;
  }}
  const el = document.getElementById('task-payload');
  const res = document.getElementById('trigger-result');
  if (!el) return;
  onTaskTypeChange();   // 先按 payload_kind 铺好形态
  el.value = JSON.stringify(payload, null, 2);
  _sampleBaseline = '';   // 接力来的是真实内容，不是示例 → 按钮该是「清空」
  if (res) {{
    res.className = 'trigger-result ok';
    res.textContent = `已接力 ${{payload.requirements ? payload.requirements.length : 0}} 条需求`
      + ' — 确认无误点「履约」';
  }}
  // 清掉 URL 里的 relay，避免 2s 刷新后误判为未履约
  history.replaceState(null, '', location.pathname + location.search.replace(/&?relay=[^&]*/, ''));
}}

function updateCaption(box) {{
  const el = document.getElementById('cube-caption');
  if (!el) return;
  // 单盒门牌**带接线那一行**：这只盒子在流程里的位置是定位信息，
  // 归门牌；盒子目录卡只讲接口和表现，不重复它。
  el.innerHTML = captionHtml(box, {{ wiring: true }});
}}

// 最近一次由按钮写入的示例原文，用来区分「框里是原样示例」还是「用户改过」。
// 声明必须在 onTaskTypeChange 之前——TDZ 会让先执行的赋值直接报错。
let _sampleBaseline = '';

function onTaskTypeChange() {{
  const typeEl = document.getElementById('task-type');
  const payloadEl = document.getElementById('task-payload');
  if (!typeEl || !payloadEl) return;
  const entry = (window._taskEntries || {{}})[typeEl.value] || {{}};
  const sample = entry.sample_payload || {{}};

  // 投料框形态由后端按 task_schema 形状决定（见 kanban/trigger._payload_kind）：
  // 纯文本 task 直接打字；嵌套结构 task 才用 JSON 编辑器。
  // 不在前端硬编码——加新盒子时不用改这里。
  const isText = entry.payload_kind === 'text';
  payloadEl.classList.toggle('payload-text', isText);
  // 故意不预填示例：预填内容看着像"已经有人在投料"，直接点履约会误以为
  // 那就是自己的数据。示例留在 placeholder（灰字，空框才显示）里，
  // 另给一个「填入示例 / 清空」切换按钮按需取用。
  payloadEl.value = '';
  _sampleBaseline = '';   // 换了 task type，旧的示例基准不再作数
  syncSampleBtn();

  const t = document.getElementById('port-title');
  if (t) t.textContent = isText
    ? 'TASK IN · 投料口（自然语言业务表述）'
    : 'TASK IN · 投料口（结构化表达）';
}}

function sampleTextOf(entry) {{
  const sample = entry.sample_payload || {{}};
  return entry.payload_kind === 'text'
    ? (sample.narrative || sample.text || '')
    : JSON.stringify(sample, null, 2);
}}

// 按钮就两态：空 → 填入示例，有内容 → 清空。
// 不再细分「清掉示例」——文案越细越像在说一件它做不到的事。
// 真正的保护不靠措辞：框里不是原封不动的示例时，清空前先问一句。
// 判据是 _sampleBaseline（按钮写入时留一份原文快照），跟文案无关。

function isPristineSample() {{
  const payloadEl = document.getElementById('task-payload');
  if (!payloadEl) return false;
  const cur = payloadEl.value;
  return !!_sampleBaseline && cur === _sampleBaseline;
}}

function toggleSample() {{
  const typeEl = document.getElementById('task-type');
  const payloadEl = document.getElementById('task-payload');
  if (!typeEl) return;
  if (!payloadEl) {{
    // media 形态没有文本框——示例填进**表单**里（图片那一栏填不了，
    // 得人自己拍）。没有表单就没什么可填的。
    const entry0 = (window._taskEntries || {{}})[typeEl.value] || {{}};
    const box0 = document.getElementById('media-fields');
    if (!box0) return;
    const sample0 = entry0.sample_payload || {{}};
    box0.querySelectorAll('.mf-input').forEach((el) => {{
      const name = el.id.replace(/^mf-/, '');
      const v = sample0[name];
      if (v === undefined || v === null) return;
      el.value = Array.isArray(v) ? v.join('\\n') : String(v);
    }});
    clearPayloadError();
    return;
  }}
  const entry = (window._taskEntries || {{}})[typeEl.value] || {{}};

  if (!payloadEl.value.trim()) {{
    _sampleBaseline = sampleTextOf(entry);
    payloadEl.value = _sampleBaseline;
  }} else {{
    // 只清原封不动的示例 → 可逆，直接撤。
    // 清用户自己写的内容 → 不可逆，先问一句，不给误点留口子。
    if (!isPristineSample()
        && !window.confirm('清空投料框？框里的内容会全部丢失，无法撤销。')) return;
    _sampleBaseline = '';
    payloadEl.value = '';
  }}
  clearPayloadError();
  syncSampleBtn();
  payloadEl.focus();
}}

function syncSampleBtn() {{
  const payloadEl = document.getElementById('task-payload');
  const btn = document.getElementById('sample-btn');
  if (!payloadEl || !btn) return;
  const has = !!payloadEl.value.trim();
  btn.textContent = has ? '清空' : '填入示例';
  if (!has) {{
    btn.title = '把示例填进投料框';
    btn.classList.remove('warn');
  }} else if (isPristineSample()) {{
    btn.title = '撤掉刚填进去的示例，回到空框';
    btn.classList.remove('warn');
  }} else {{
    btn.title = '清掉整个投料框，包括你自己写的内容（不可撤销，会先问一句）';
    btn.classList.add('warn');
  }}
}}

function onPayloadInput() {{
  // 一开始打字就把上一条报错撤掉，否则红字挂着会误导成"当前内容仍无效"
  clearPayloadError();
  syncSampleBtn();
}}

// ===== media 投料：收一张图，转 data URL =====
// 只做「收图 → data URL」，不解释这张图是什么——那是盒子的事。
const MEDIA_MAX_BYTES = 8 * 1024 * 1024;
window._mediaData = null;

function pickMedia() {{
  const f = document.getElementById('media-file');
  if (f) f.click();
}}

function clearMedia() {{
  window._mediaData = null;
  const drop = document.getElementById('media-drop');
  const prev = document.getElementById('media-preview');
  const err = document.getElementById('media-error');
  const img = document.getElementById('media-img');
  const note = document.getElementById('media-nopreview');
  if (prev) {{ prev.hidden = true; }}
  // 下次换一张能看的图时，别被上一次留下的 hidden 挡着
  if (img) {{ img.hidden = false; img.removeAttribute('src'); }}
  if (note) {{ note.hidden = true; }}
  if (drop) {{ drop.classList.remove('filled'); }}
  if (err) {{ err.hidden = true; }}
  const f = document.getElementById('media-file');
  if (f) f.value = '';
  clearPayloadError();
}}

function mediaError(msg) {{
  const err = document.getElementById('media-error');
  if (err) {{ err.textContent = msg; err.hidden = false; }}
  clearMedia();
}}

// 浏览器画不出、但盒子照样收的格式：预览摆说明牌。
// 「不给看」≠「不能用」——后端会转成 JPEG 再送给模型。
const NO_PREVIEW_TYPES = {{
  'image/heic': 'HEIC：你的浏览器解不了这个格式，所以没有预览图。'
    + '不影响识别——服务端会转成 JPEG 再交给模型。',
  'image/heif': 'HEIF：你的浏览器解不了这个格式，所以没有预览图。'
    + '不影响识别——服务端会转成 JPEG 再交给模型。',
  'image/avif': 'AVIF：你的浏览器解不了这个格式，所以没有预览图。',
}};

// MIME → 人话。HEIC 不是「不支持的怪格式」，是 iPhone 的默认拍照格式，
// 说「格式不支持」等于让用户以为自己拍错了。得告诉他该拿它怎么办。
const MEDIA_FIX_HINT = {{
  'image/heic': '这是 iPhone 的默认拍照格式。先在「照片」里打开 → 分享 → 存为 JPEG，或直接截图再投。',
  'image/heif': '这是 iPhone 的默认拍照格式。先在「照片」里打开 → 分享 → 存为 JPEG，或直接截图再投。',
  'image/avif': 'AVIF 格式暂不支持。截图或转成 JPEG 再投。',
  'image/svg+xml': 'SVG 是矢量图，不是照片。投实际的位图。',
  'image/bmp': 'BMP 格式暂不支持，转成 JPEG 或 PNG 再投。',
  'image/tiff': 'TIFF 格式暂不支持，转成 JPEG 或 PNG 再投。',
}};

function mediaTypeError(file) {{
  const type = (file.type || '').toLowerCase();
  const accept = window._mediaAccept || [];
  const shown = accept.map((m) => m.replace('image/', '').toUpperCase()).join(' / ');
  const fix = MEDIA_FIX_HINT[type];
  const what = type ? `${{type}}` : `未知类型`;
  return `${{file.name}}：${{what}}${{fix ? '。' + fix : `，这里只收 ${{shown}}。`}}`;
}}

function acceptMedia(file) {{
  if (!file) return;
  const accept = window._mediaAccept || [];
  const type = (file.type || '').toLowerCase();
  if (!/^image\\//.test(type) || (accept.length && accept.indexOf(type) < 0)) {{
    mediaError(mediaTypeError(file));
    return;
  }}
  if (file.size > MEDIA_MAX_BYTES) {{
    mediaError(`图片 ${{(file.size / 1024 / 1024).toFixed(1)}} MB，超过 8 MB 上限`);
    return;
  }}
  const reader = new FileReader();
  reader.onload = async () => {{
    const raw = reader.result;
    const shrunk = await shrinkImage(raw);
    window._mediaData = shrunk || raw;
    const img = document.getElementById('media-img');
    const nm = document.getElementById('media-name');
    const drop = document.getElementById('media-drop');
    const prev = document.getElementById('media-preview');
    const err = document.getElementById('media-error');
    const note = document.getElementById('media-nopreview');
    const noteTitle = document.getElementById('media-nopreview-title');
    const noteWhy = document.getElementById('media-nopreview-why');
    // 浏览器自己画不出的格式：摆说明牌，别摆破图。
    // 破图读起来是「载了张图但坏了」，而 HEIC 压根没坏——
    // 是这个浏览器解不了它（HEVC 有授权费，进不了 Web 栈）。
    // 后端会转成 JPEG 再送给模型，所以这里只是「不给看」，不是「不能用」。
    const noPreview = NO_PREVIEW_TYPES[type];
    if (img) {{
      if (noPreview) img.removeAttribute('src');
      else img.src = window._mediaData;
      img.hidden = !!noPreview;
    }}
    if (note) note.hidden = !noPreview;
    if (noteTitle) noteTitle.textContent = `${{file.name}}`;
    if (noteWhy) noteWhy.textContent = noPreview || '';
    if (nm) nm.textContent = `${{file.name}} · ${{(file.size / 1024).toFixed(0)}} KB`;
    if (drop) drop.classList.add('filled');
    if (prev) prev.hidden = false;
    if (err) err.hidden = true;
    clearPayloadError();
  }};
  reader.onerror = () => mediaError('读取文件失败');
  reader.readAsDataURL(file);
}}

// ===== media 投料：图片之外的那些字段 =====
//
// 以前 media 投料口只交图片本身，图片之外的字段一个都投不进去——
// 「拍一张作业照，再补一句备注」这种最自然的用法做不了。
//
// 字段清单由后端按 schema 给（entry.fields），**前端不自己列**：
// 猜一次字段名就多一份会漂的真相——盒子改个字段名，看板就得跟着改。
function renderMediaFields(entry) {{
  const box = document.getElementById('media-fields');
  if (!box) return;
  const fields = (entry && entry.fields) || [];
  const rest = fields.filter((f) => !f.media);
  if (!rest.length) {{
    box.innerHTML = '';
    box.hidden = true;
    return;
  }}
  const rows = rest.map((f) => {{
    const id = 'mf-' + f.name;
    const desc = f.description ? `<div class="mf-desc">${{esc(f.description)}}</div>` : '';
    // 「照片没读出来时可以留空」这句话**只在标题里说一遍**：
    // 每行都挂一遍，十行就是十遍同样的字，把每行都撑高。
    const flag = f.required ? '<span class="mf-flag req">必填</span>' : '';
    let input;
    if (f.type === 'enum' && f.values && f.values.length) {{
      const opts = f.values
        .map((v) => `<option value="${{esc(String(v))}}">${{esc(String(v))}}</option>`)
        .join('');
      input = `<select id="${{id}}" class="mf-input"><option value="">（不填）</option>${{opts}}</select>`;
    }} else if (f.type === 'number' || f.type === 'integer') {{
      input = `<input id="${{id}}" class="mf-input" type="number" step="any" inputmode="decimal" />`;
    }} else if (f.type === 'array') {{
      input = `<textarea id="${{id}}" class="mf-input mf-area" rows="2" placeholder="一行一条"></textarea>`;
    }} else {{
      input = `<input id="${{id}}" class="mf-input" type="text" />`;
    }}
    return `<div class="mf-row">`
      + `<label class="mf-label" for="${{id}}">${{esc(f.name)}}</label>`
      + input + flag + desc
      + `</div>`;
  }}).join('');
  box.innerHTML = `<details class="mf-more">
    <summary class="mf-title">可选：照片之外的事实（照片读不出来的，填这里）</summary>
    <div class="mf-rows">${{rows}}</div>
  </details>`;
  box.hidden = false;
}}

function collectMediaFields() {{
  const box = document.getElementById('media-fields');
  if (!box) return {{}};
  const out = {{}};
  box.querySelectorAll('.mf-input').forEach((el) => {{
    const name = el.id.replace(/^mf-/, '');
    const raw = (el.value || '').trim();
    if (!raw) return;
    if (el.type === 'number') {{
      const n = Number(raw);
      if (!isNaN(n)) out[name] = n;
      return;
    }}
    if (el.tagName === 'TEXTAREA') {{
      // 数组：一行一条，空行不算
      const items = raw.split('\\n').map((s) => s.trim()).filter(Boolean);
      if (items.length) out[name] = items;
      return;
    }}
    out[name] = raw;
  }});
  return out;
}}

function pickCamera() {{
  const f = document.getElementById('media-camera');
  if (f) f.click();
}}

// ===== 大图先缩一缩 =====
//
// 手机拍一张作业照 3~5 MB，base64 之后更大；这张图要过投料、传输、
// 模型接口三道。缩到 2000px 足够看清分数和批注，体积能小一半以上。
//
// **只缩浏览器自己画得出的格式**：HEIC 在 Chrome 里根本解不开，
// 缩图那一步会失败——失败就原样投（服务端会转 JPEG），不猜。
const MEDIA_SHRINK_MAX_PX = 2000;

function shrinkImage(dataUrl) {{
  return new Promise((resolve) => {{
    const img = new Image();
    img.onload = () => {{
      const scale = Math.min(1, MEDIA_SHRINK_MAX_PX / Math.max(img.width, img.height));
      if (scale >= 1) {{ resolve(null); return; }}
      const canvas = document.createElement('canvas');
      canvas.width = Math.round(img.width * scale);
      canvas.height = Math.round(img.height * scale);
      const ctx = canvas.getContext('2d');
      if (!ctx) {{ resolve(null); return; }}
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
      try {{
        resolve(canvas.toDataURL('image/jpeg', 0.85));
      }} catch (e) {{
        resolve(null);
      }}
    }};
    img.onerror = () => resolve(null);
    img.src = dataUrl;
  }});
}}

function initMediaIntake() {{
  const drop = document.getElementById('media-drop');
  const file = document.getElementById('media-file');
  if (!drop || !file) return;
  drop.addEventListener('click', () => file.click());
  file.addEventListener('change', (e) => acceptMedia(e.target.files && e.target.files[0]));
  const cam = document.getElementById('media-camera');
  if (cam) cam.addEventListener('change', (e) => acceptMedia(e.target.files && e.target.files[0]));
  drop.addEventListener('dragover', (e) => {{
    e.preventDefault(); drop.classList.add('hot');
  }});
  drop.addEventListener('dragleave', () => drop.classList.remove('hot'));
  drop.addEventListener('drop', (e) => {{
    e.preventDefault();
    drop.classList.remove('hot');
    acceptMedia(e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]);
  }});
  // 粘贴：截图常走这条路（⌘V），比走文件选择器快得多
  window.addEventListener('paste', (e) => {{
    if (!document.getElementById('media-intake')) return;
    const items = e.clipboardData && e.clipboardData.items;
    if (!items) return;
    for (const it of items) {{
      if (it.type && it.type.startsWith('image/')) {{
        acceptMedia(it.getAsFile());
        e.preventDefault();
        return;
      }}
    }}
  }});
}}

// 一开始打字/填示例就把上一条报错撤掉，否则红字挂着会误导成"当前内容仍无效"
function clearPayloadError() {{
  const res = document.getElementById('trigger-result');
  if (res && res.classList.contains('err')) {{
    res.className = 'trigger-result';
    res.textContent = '';
  }}
}}

function sleep(ms) {{ return new Promise(r => setTimeout(r, ms)); }}

async function triggerTask(boxId) {{
  const resultEl = document.getElementById('trigger-result');
  const btn = document.getElementById('trigger-btn');
  const taskType = document.getElementById('task-type').value;
  const entry = (window._taskEntries || {{}})[taskType] || {{}};
  let payload;
  if (entry.payload_kind === 'media') {{
    // media task：payload 的媒体字段值 = 收图时转好的 data URL
    const field = (entry.media_fields && entry.media_fields[0])
      ? entry.media_fields[0].name : 'image';
    if (!window._mediaData) {{
      resultEl.className = 'trigger-result err';
      resultEl.textContent = '先投一张图片再履约';
      return;
    }}
    payload = {{ [field]: window._mediaData }};
    // 照片之外的手填字段一起投：照片读不出来的那些，只有人才知道
    Object.assign(payload, collectMediaFields());
  }} else {{
    const raw = document.getElementById('task-payload').value;
    if (entry.payload_kind === 'text') {{
      // 纯文本 task：整段就是 narrative，套一层 JSON 是折磨
      if (!raw.trim()) {{
        resultEl.className = 'trigger-result err';
        resultEl.textContent = '先写业务表述再履约';
        return;
      }}
      payload = {{ narrative: raw }};
    }} else {{
      try {{
        payload = JSON.parse(raw);
      }} catch (e) {{
        resultEl.className = 'trigger-result err';
        resultEl.textContent = 'payload JSON 解析失败: ' + e.message;
        return;
      }}
    }}
  }}
  _boxState.running = true;
  btn.disabled = true;
  resultEl.className = 'trigger-result';
  resultEl.textContent = '履约中...';
  try {{
    const resp = await fetch('/api/trigger', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{box_id: boxId, task_type: taskType, payload: payload}}),
    }});
    const data = await resp.json();
    if (!resp.ok) {{
      resultEl.className = 'trigger-result err';
      // 400 = 投料被第一道闸（结构契约）拦下，这次投料没有产生 TaskRun
      const prefix = resp.status === 400 ? '投料被拒（未进入履约）: ' : '触发失败: ';
      resultEl.textContent = prefix + (data.error || resp.status);
    }} else {{
      // 在 2D 盒子内部回放真实执行轨迹（op_trace 来自服务端真实执行）
      const trace = data.op_trace || [];
      _boxState.opStates = {{}};
      _boxState.artifact = null;
      renderArtifactInto();
      if (_scene2d) {{
        _scene2d.reset();
        _scene2d.moveToken('_in');
      }}
      if (_accGate) _accGate.reset();
      await sleep(600);
      for (const step of trace) {{
        _boxState.opStates[step.op_id] = 'active';
        if (_scene2d) {{
          _scene2d.setOpState(step.op_id, 'active');
          _scene2d.moveToken(step.op_id);
        }}
        await sleep(600);
        const st = step.status === 'completed' ? 'done' : 'failed';
        _boxState.opStates[step.op_id] = st;
        if (_scene2d) _scene2d.setOpState(step.op_id, st);
      }}
      // 履约中止（LLM 不可用 / 某个 op 挂了）跟「跑完了但没过验收」是两件事，
      // 必须长得不一样：中止没有产出，不摆产出口，也不进验收闸——
      // 没有产出就没有可判的东西，让验收栏显示 0/0 条判据只会像「判了但全挂」。
      const failed = data.status === 'failed';
      if (failed) {{
        const bad = (trace || []).filter((s) => s.status === 'failed').pop();
        _boxState.artifact = {{
          task_run_id: data.task_run_id,
          status: 'failed',
          acceptance_status: null,
          acceptance_detail: [],
          // 中止的产出没有视图可言，但字段得留着——省掉它会让
          // 渲染层以为是「盒子声明了 generic」而不是「压根没产出」
          artifact_view: data.artifact_view || 'generic',
          result: data.result,
          failure: bad
            ? `${{bad.op_id}}：${{bad.error || '执行失败'}}`
            : '履约中止',
        }};
        renderArtifactInto();
        await sleep(600);
        if (_scene2d && bad) _scene2d.moveToken(bad.op_id);
        // 验收闸不亮：这一轮压根没走到判定
        _boxState.opStates._acc = 'skipped';
        resultEl.className = 'trigger-result err';
        resultEl.textContent =
          `task_run ${{data.task_run_id.slice(0, 8)}}… → 履约中止 · ${{_boxState.artifact.failure}}`;
      }} else {{
      // beeline 走完 → 令牌走到 OUT。先把产物摆出来，再判它过不过：
      // 产物确实是 beeline 算出来的，跟验收无关；验收发生在它之后，
      // 而且不拦它——不过的产出照样摆在这儿，只是接力按钮禁用。
      if (_scene2d) _scene2d.moveToken('_out');
      _boxState.artifact = {{
        task_run_id: data.task_run_id,
        status: data.status,
        acceptance_status: data.acceptance_status,
        acceptance_detail: data.acceptance_detail || [],
        rejection_class: data.rejection_class,
        // 产出的形态由盒子声明（后端 response 带过来），不在这儿猜
        artifact_view: data.artifact_view || 'generic',
        result: data.result,
      }};
      renderArtifactInto();
      await sleep(700);
      // 然后才轮到验收闸（最右一栏，终点判定）
      _boxState.opStates._acc = 'active';
      if (_accGate) {{
        _accGate.setState('active');
        _accGate.arrive();
      }}
      await sleep(700);
      const accPassed = data.acceptance_status === 'accepted';
      _boxState.opStates._acc = accPassed ? 'done' : 'failed';
      if (_accGate) _accGate.setState(_boxState.opStates._acc);
      if (accPassed) {{
        // 过了闸才算交付完——接力按钮这时才可点
        if (_accGate) _accGate.release();
        await sleep(600);
      }} else if (_accGate) {{
        // 不过：令牌停在闸上，产物留在产出口但投不出去
        _accGate.hold();
      }}
      resultEl.className = 'trigger-result ' + (data.acceptance_status === 'accepted' ? 'ok' : 'err');
      const why = data.rejection_class ? ` — ${{REJECT_LABEL[data.rejection_class] || data.rejection_class}}` : '';
      resultEl.textContent = `task_run ${{data.task_run_id.slice(0, 8)}}… → ${{data.status}} / ${{data.acceptance_status || 'n/a'}}${{why}}`;
      }}
    }}
  }} catch (e) {{
    resultEl.className = 'trigger-result err';
    resultEl.textContent = '请求失败: ' + e.message;
  }}
  _boxState.running = false;
  // 按 id 重取，别用函数入口捕获的那个引用：
  // 履约要跑几十秒（LLM 那条腿），期间 tick() 可能重建 shell 把按钮换掉，
  // 解锁旧节点等于没解——按钮就永久卡在 disabled，投料口瘫掉
  const btnNow = document.getElementById('trigger-btn');
  if (btnNow) btnNow.disabled = false;
  tick();
}}

// ===== 返回总览 =====
//
// 浏览器的前进/后退当然能回，但那条路**看不见**：从网格点进一只盒，整页
// 换掉，读者不知道刚才那张网格还在原地等他。所以详情页必须有一条看得见
// 的退路。
//
// 退路落点不是笼统的「首页」，而是**当前那两个轴推出来的那一屏**：URL 里
// 已经记着 domain 和 view，从 WMS 的拓扑点进来，就该落回 WMS 的拓扑。
// 写「返回首页」会许诺一个回去之后并不存在的落点——读者点下去发现范围和
// 视图都被重置了，那不是退路，是换了个地方迷路。
function updateBackLink(scopeLayouts, isSingle) {{
  const el = document.getElementById('back-link');
  if (!el) return;
  if (!isSingle) {{
    el.hidden = true;
    return;
  }}
  // 选了拓扑、但当前范围推不出环时，回去看到的其实是网格。
  // 这种情况下标签绝不能写「拓扑」——它会许诺一屏根本画不出来的画面。
  const {{ canRadial }} = currentScopeLayout(scopeLayouts);
  const effView = (_view === VIEW_TOPOLOGY && canRadial)
    ? VIEW_TOPOLOGY : VIEW_GRID;
  const scope = _scopeFilter === ALL_SCOPES
    ? '全部范围' : scopeLabel(_scopeFilter);
  el.href = overviewHref(effView, _scopeFilter);
  el.textContent = '← 返回 ' + scope + ' 的'
    + (effView === VIEW_TOPOLOGY ? '拓扑' : '网格');
  el.hidden = false;
}}

function render(data) {{
  _lastData = data;
  // 协作边界的**名字**（id → display_name）在每次渲染前刷新：
  // 服务端是唯一事实源，前端不自己存一份（存了就会漂）。
  _scopeNames = (data && data.fulfillment_scope_names) || {{}};
  // **选中的任务必须服务端也认**。
  // URL 里手塞一个跟当前盒子无关的 task 参数时，服务端会把它当没选
  // （task_filter=null）——前端要是还留着 _task，左栏高亮、右栏标题
  // 就都在说一件服务端没认下的事。
  if (_task && data.task_filter !== _task) {{
    _task = '';
    // 地址栏里那个参数也一起清掉：留着它，刷新一次又会被读回来。
    try {{
      const u = new URL(location.href);
      u.searchParams.delete('task');
      history.replaceState(null, '', u.toString());
    }} catch (e) {{ /* URL 不可改就不改：界面状态已经对了 */ }}
  }}
  const box = data.box_filter;
  const isSingle = !!box;
  // 单盒时整页锁成一屏（四栏 + 底座一屏看完）；多盒总览要滚，不锁
  document.body.classList.toggle(
    'single-box', isSingle && data.box_stats && data.box_stats.length > 0
  );

  const side = document.getElementById('sidebar');
  if (side) ensureSidebar(side, data, box);
  const rail = document.getElementById('rail');
  if (rail) ensureRail(rail, data);
  // 头部高度变了（返回链接出现 / 窗口改宽）就让两侧栏重算吸顶偏移
  syncHeadHeight();
  document.getElementById('last-refresh').textContent =
    'refreshed ' + new Date().toLocaleTimeString();
  updateBackLink(
    data.scope_layouts,
    isSingle && !!(data.box_stats && data.box_stats.length > 0)
  );

  // 单盒视图：静态 shell + 动态小更新（WebGL 场景常驻）
  if (isSingle && data.box_stats && data.box_stats.length > 0) {{
    // 盒子显示名表（接力按钮要用）
    window._boxNames = {{}};
    for (const b of data.box_stats) {{
      window._boxNames[b.box_id] = (b.meta && b.meta.display_name) || b.box_id;
    }}
    if (_shellBox !== box) {{
      buildShell(box, data.box_stats[0], data.box_stats[0].task_entries || []);
      _shellBox = box;
      applyRelayFromUrl();
    }}
    updateCaption(data.box_stats[0]);
    renderArtifactInto();
    return;
  }}

  // 多盒视图 / 空态：重建 DOM（CSS 立方体，无 WebGL 状态）
  _shellBox = null;
  _scene2d = null;
  _accGate = null;
  let html = '';
  // 这里原来有一条黄色横幅：「N 只骨架盒的运行记录未计入上方指标：<逐个 id>」。
  // 已删除，三条理由都是核对过代码的，不是看着碍眼就删：
  //
  // 1. **「上方指标」是悬空引用**。多盒总览渲染出来的 DOM 只有 section /
  //    boxes-scene / empty 三样；`data.metrics`、`data.status_counts`、
  //    `data.acceptance_counts` 三个字段的**前端引用次数是 0**——服务端算了、
  //    发过来了、前端从没渲染过。这条横幅在给一个读者看不见的数做解释。
  //    （注意：不能拿 `&& data.metrics` 当开关——那个字段一直在 payload 里，
  //    恒为真，这样的门是假的。）
  // 2. **5 个 box_id 逐个列出是第三遍重复**。每张卡片上有「未实现」徽章，
  //    `ACCEPTANCE` 那行又写着「未实现」，真实信号就在横幅下面 20px。
  // 3. **视觉权重反了**。它是全页最扎眼的元素（黄底 / 满宽 / 描边 / 独占
  //    一行），承载的却是最低优先级的元信息。
  //
  // 「不能悄悄排除盒子」这条原则本身没变——只是它现在**只属于 API**：
  // `excluded_skeleton_boxes` 仍在 payload 里，谁读数据谁看得见这份口径。
  // **什么时候页面上真的画出了聚合指标，这条说明就要跟着回来**，否则那个
  // 数字又会变成说不清来源的数。
  // 作用域提到 if 外面：下面渲染网格之后还要用它决定要不要做 DOM 过滤。
  const {{ lay, canRadial }} = currentScopeLayout(data.scope_layouts);
  // 中栏的外壳先搭好：**一段可滚画面**（筛选条在画面左边那条，输入框在左栏底部的浮钮里）。
  // 单盒详情页不搭——那边是另一套结构（buildShell 自己写 #content）。
  const scrollEl = ensureContentShell();
  const prevScrollTop = scrollEl.scrollTop;
  if (data.box_stats && data.box_stats.length > 0) {{
    // **视图由读者选，范围由接线决定能不能画**——两个轴独立。
    // 以前这里是 `lay.layout === 'radial' ? 环形 : 平铺`：点范围 chip 顺手
    // 换掉整页布局，读者以为在筛选、实际在换页面，URL 里也看不出视图变了。
    //
    // 选拓扑但当前范围推不出环时：**不静默退回网格**，把原因摆出来。
    //
    // 选了任务时同理：拓扑画的是**协作边界的接线**（一个环），这件任务只牵了
    // 其中几只盒子——环上缺段还叫拓扑，那是骗人。所以任务一律平铺。
    const topology = (_view === VIEW_TOPOLOGY && canRadial && !_task);
    // **筛选条住在中栏左边那一条**（两个视图同一个位置），不在画面上面。
    //
    // 以前它在**固定头**里（网格视图）或**地图左边**（拓扑视图）——
    // 两个视图两个家，读者得记「网格视图的筛选条在哪」；
    // 而且顶上那一行是竖向空间，图是按可视高度卡满的，
    // 那 97px 拿掉，图就大 21%。
    // 现在统一住左边：网格视图也给它一条左边栏（跟拓扑那条一样宽）。
    _lastData = data;
    if (topology) {{
      // **不再有标题**：「<范围> 协作范围的 BeeBox Map」+「环上 N 只 · 汇点由接线推导」
      // 说的都是**画面已经说清楚的事**——范围写在中栏的「范围」chip 和筛选摘要上，
      // 环和汇点就画在图里（汇点那只卡片上自己挂着「汇点」标签）。
      // 把已经看得见的再说一遍，是同一份信息出现两次。
      html += `<div class="section section-topology">${{
        renderRadial(lay, data.box_stats)}}</div>`;
    }} else {{
      if (_view === VIEW_TOPOLOGY && _task) {{
        html += `<div class="skeleton-note">这件任务走的是平铺，不是拓扑：
          拓扑画的是<strong>协作边界的接线</strong>（一个环），
          而这件任务只牵了 ${{(data.box_stats || []).length}} 只盒子——
          环上缺段还叫拓扑，那是骗人。</div>`;
      }} else if (_view === VIEW_TOPOLOGY) {{
        html += `<div class="skeleton-note">这个范围画不出拓扑：
          ${{esc((lay && lay.reason) || '服务端没给出该范围的布局')}}。<br>
          不静默退回网格——看着像「就是平铺的」，读的人会以为这个范围没有结构。</div>`;
      }}
      // 这里原来有一行 section-title：「beeBoxes in Flight (N)」。删掉的理由：
      // 1. 那个 N 是 `data.box_stats.length`，**整页渲染出来**——侧边栏「盒子」
      //    一栏列出同样的清单、逐只带名字，数量一眼就有，这个标题是第三遍重复；
      // 2. 它还多带一句「beeBoxes in Flight」——把每张卡上已经写着的
      //    协作边界 / 价值流 / 角色 重新概括一遍，等于替读者先总结一遍
      //    自己马上要读的东西；
      // 3. 全大写 + 字距拉开的标题样式，视觉权重比下面任何一个真实信号
      //    （未实现徽章、验收率）都重。
      // 范围切换后网格变几只，Tab 的位置不变，少这一行页面反而更安静。
      // （`id="box-count"` 随之消失，applyScopeFilter 里同步它的三行死代码
      //  一起删掉了——范围筛选本来就不依赖那个计数。）
      //
      // **选了任务时例外**：这时这一行是唯一说明「中间摆的是哪件任务
      // 牵过的盒子」的地方——不写，读者面对几只盒子不知道它们属于哪件任务。
      if (_task) {{
        const t = (data.tasks || []).find(x => x.ref === _task);
        html += `<div class="section"><div class="section-title">任务：${{
          esc(t ? (t.label || t.ref) : _task)}}`
          + `<span class="section-sub">（${{esc(_task)}} · 牵了 ${{
            (data.box_stats || []).length}} 只盒子）</span></div>`;
      }}
      // 网格视图也是「左边一条 + 右边一片」：
      // 左边那条放**筛选条**（跟拓扑视图同一个位置、同样宽），
      // 右边是卡片。筛选条不再横在画面**上面**一整行。
      html += `<div class="section"><div class="grid-wrap"><div class="grid-stage">`;
      html += `<div class="grid-main">`;
      html += `<div class="boxes-scene">`;
      for (const b of data.box_stats) {{
        html += renderCube(b);
      }}
      html += `</div>`;
      html += `<div class="empty" id="scope-empty" style="display:none">(该范围下没有盒子)</div>`;
      html += `</div></div></div></div>`;
    }}
  }} else {{
    html += `<div class="empty">(no BeeBoxes registered)</div>`;
  }}
  // 画面写进**可滚段**（不是整个 #content）：
  // 中栏现在只有这一段——没有固定头，也没有固定底。
  scrollEl.innerHTML = html;
  // 筛选抽屉（浮在中栏左边缘）：两个视图共用这一层，
  // 内容跟着这次的数据走（范围、计数）。
  renderFilterLayer(data);
  // 目标对象抽屉（浮在中栏右边缘）：同一份数据（subject_ref / subject_kind）。
  renderObjectLayer(data);
  // **必须在 innerHTML 之后**。放前面的话它过滤的是上一轮的旧 DOM，
  // 新插进来的卡片一个都没过滤——于是每 2 秒刷新一次，范围选择就被悄悄清掉，
  // 而看板上菜单还亮着「WMS」，看着像选了没反应。
  // 只在网格视图下过滤：环形视图的卡片本来就是按协作边界渲染的，没有边界外成员。
  if (!(_view === VIEW_TOPOLOGY && canRadial)) {{
    applyScopeFilter();
  }}
  bindTilt();
  snapRadialEdges();
  // 画布要在 DOM 落地**之后**才能量宽度（容器宽度这时才是真的）。
  // 右侧多了一条轨迹栏，内容列会变窄 —— 画布不缩就溢出。
  fitRadial();
  // **滚动位置放回去**（放在 fitRadial 之后：缩放会改画布高度，
  // 早放会被夹到一个错的范围里）。理由见 ensureContentShell 的注释：
  // 页面每 2 秒重画一次，不放回去读者正翻的那张图就被拉回顶部。
  scrollEl.scrollTop = prevScrollTop;
  // 输入框：结构没变就不重建（重建会清掉读者已经写下的那半句话）。
  renderComposer(data);
}}

async function tick() {{
  try {{
    const data = await fetchData();
    render(data);
  }} catch (e) {{
    // 报错也写进可滚段（抹掉整段画面）。
    const scroll = document.getElementById('content-scroll');
    const target = scroll || document.getElementById('content');
    if (target) {{
      target.innerHTML =
        `<div class="empty">Failed to fetch: ${{e.message}}</div>`;
    }}
  }}
}}

tick();
setInterval(tick, 2000);
window.addEventListener('resize', () => {{
  syncHeadHeight();
  fitRadial();
}});
syncHeadHeight();
initColumnTabs();
initFilterToggle();
initObjectToggle();
initComposerToggle();
</script>
</body>
</html>
"""


# ============================================================
# HTTP handler
# ============================================================


VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
CONSOLE_DIR = Path(__file__).resolve().parent / "dist"


class KanbanRequestHandler(BaseHTTPRequestHandler):
    """Kanban HTTP handler

    GET /             → HTML page
    GET /api/data     → JSON dashboard data
    GET /vendor/*     → 本地化前端依赖（three.js 等）
    POST /api/trigger → 触发 1 次履约（{box_id, task_type, payload}）
    """

    # 注入 store 实例（在 main 时设置）
    store: TaskRunStore = None  # type: ignore[assignment]

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)

        if parsed.path == "/" or parsed.path == "/index.html":
            self._serve_html()
        elif parsed.path.startswith("/console-assets/"):
            self._serve_console_asset(parsed.path.removeprefix("/console-assets/"))
        elif parsed.path == "/workshop" or parsed.path == "/workshop/":
            # **BeeOS Workshop**（工作台）：盒子体检台，只读。
            #
            # 目录平级、进程不分开——同一个服务、同一个端口。
            # 看板那边不放能改东西的入口，所以工作台单开一个路径。
            self._serve_workshop()
        elif parsed.path == "/api/data":
            box_filter = (qs.get("box") or [None])[0] or None
            self._serve_json(box_filter, (qs.get("task") or [None])[0] or None)
        elif parsed.path == "/api/maps":
            # BeeBox Map：各协作边界的接线结构。
            # 画布上那张图是它的一张照片——这个接口给的是**结构本身**，
            # 别的程序要读「WMS 协作边界有哪些盒子、谁交给谁」时不用去解析 SVG。
            self._send_json(200, wirings_payload())
        elif parsed.path == "/api/boxes":
            # 目录：所有已注册盒子 + 各自的 API 面
            self._send_json(200, {
                "boxes": [
                    box_manifest(b) for b in order_boxes_by_flow(registered_box_ids())
                ]
            })
        elif parsed.path.startswith("/api/runs/"):
            # 单次履约的完整记录（含产出本体）——「引用一次产出」的最小单位。
            # 以前产出只活在 trigger 那一瞬间的响应体里，请求一关就没了；
            # 响应体也不引用得到，因为没人记 run_id。
            run_id = unquote(parsed.path[len("/api/runs/"):])
            record = self.store.get_run(run_id) if self.store else None
            if record is None:
                self._send_json(404, {
                    "error": f"unknown task_run_id: {run_id!r}",
                })
                return
            self._send_json(200, record)
        elif parsed.path == "/api/boxes/health":
            # **整个目录的体检结论**——工作台体检台的数据源。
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
            # （scope_layouts / domains / box_stats 都只为渲染存在），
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
            rows = self.store.list_artifacts(
                bid, limit, accepted_only=accepted_only
            ) if self.store else []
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
        elif parsed.path.startswith("/vendor/"):
            self._serve_vendor(parsed.path[len("/vendor/"):])
        else:
            self.send_error(404)

    def _serve_vendor(self, rel: str) -> None:
        """静态服务 kanban/vendor/ 下的前端依赖（防路径穿越）"""
        target = (VENDOR_DIR / rel).resolve()
        if not str(target).startswith(str(VENDOR_DIR)) or not target.is_file():
            self.send_error(404)
            return
        body = target.read_bytes()
        mime = "text/javascript; charset=utf-8" if target.suffix == ".js" else "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path not in ("/api/trigger", "/api/structure") and not (
            parsed.path.startswith("/api/runs/") and parsed.path.endswith("/decision")
        ):
            self.send_error(404)
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._send_json(400, {"error": "invalid JSON body"})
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
            # 以前这里是写死 wms_requirement_box 的——那让看板服务器
            # 知道了某一只具体盒子的 task 类型，盒子就不再是可插拔单元。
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
            # **这里原来硬编码着 wms_requirement_box 的产出字段**
            # （requirement_count / _extractor_note）。投料路径早就修好了——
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
        # 以前 6 只盒子之间**没有数据通道**——接线声明只是看板上的箭头，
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

    def _serve_html(self) -> None:
        # Keep Python-only installations usable while migrating the dashboard.
        index = CONSOLE_DIR / "index.html"
        body = index.read_bytes() if index.is_file() else HTML_PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_workshop(self) -> None:
        """BeeOS Workshop 的只读页面

        体检数据是**现算的**：判定读的是当下这只盒子的声明，
        不是缓存的快照——快照会让人对着昨天的结论修今天的盒子。
        """
        body = workshop_page(self.store).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_json(self, box_filter: str | None, task_ref: str | None = None) -> None:
        data = dashboard_data(self.store, box_filter=box_filter, task_ref=task_ref)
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
