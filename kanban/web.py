"""
kanban.web - BeeOS HTTP 服务（JSON API 与静态文件）

按 [beebox-design.md §4.2] 实现的运行面板 Web 版。

启动：
  python -m kanban.web --port 8765

数据源为 PostgreSQL 五张表（`BEEOS_DATABASE_URL`）；
`--store` 已废弃，仅为兼容旧部署单元保留为空操作参数。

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
  POST /api/tasks → 受理并执行：单盒直投（box_id + box_task + payload）或
                    拆解任务（items 列表：item_key / pre_item / handoff）
  GET  /api/tasks/{task_id} → 任务 + 子项 + 履约单明细
  POST /api/tasks/{task_id}/advance → 把就绪子项（pre_item 全部通过）开单
  GET  /api/orders/{order_id} → 履约单当前状态（含过程记录与结果记录）
  GET  /api/orders/{order_id}/report → 履约评测报告（含产出本体和验收明细）
  POST /api/orders/{order_id}/execute → 执行/接管该履约单
  POST /api/orders/{order_id}/decision → 人工判定接回（approve / reject）
  POST /api/tasks/{task_id}/cancel → 取消非终态任务

`GET /api/data`、`GET /api/orders/{order_id}/report`、`GET /api/boxes/{id}/artifacts`、
`GET /api/workshop` 的读数来自 PostgreSQL 五张表的只读查询层
（`runtime/persistence/read_model.py` + `kanban/read_model.py`）。

控制台 Composer 的提交改走 `POST /api/tasks`（受理后按返回的 `order_id`
读 `GET /api/orders/{order_id}/report`），人工判定改走 `POST /api/orders/{order_id}/decision`。
"""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from kanban.catalog import catalog_health
from kanban.read_model import build_dashboard
from kanban.trigger import (
    BOX_REGISTRY,
    box_context,
    box_manifest,
    box_maturity,
    box_meta,
    declared_beeline_components,
    declared_beeline_ops,
    list_task_entries,
    registered_box_ids,
)
from workshop import health_summary, workshop_payload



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

            key, separator, resource = parsed.path.removeprefix("/api/orders/").partition("/")
            if not key or (separator and resource != "report"):
                self._send_json(404, {"error": "unknown order resource"})
                return
            order_id = unquote(key)
            try:
                if resource == "report":
                    # 看板评测报告，包含产出本体和验收明细。
                    payload = self._read_model().get_order_record(order_id)
                    if payload is None:
                        self._send_json(404, {"error": f"unknown order_id: {order_id!r}"})
                        return
                else:
                    payload = to_jsonable(self._runtime_service().get_state(order_id))
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, payload)
        elif parsed.path.startswith("/api/tasks/"):
            from runtime.service import to_jsonable

            task_id = unquote(parsed.path[len("/api/tasks/"):])
            try:
                detail = self._runtime_service().get_task_detail(task_id)
            except Exception as exc:
                self._send_runtime_error(exc)
                return
            self._send_json(200, to_jsonable(detail))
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
                        "order_id": r["order_id"],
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
        if parsed.path != "/api/tasks" and not (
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

    不夹上限的话 `?limit=999999` 会把整份记录序列化出去；而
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
        default=None,
        help="已废弃：旧 JSONL store 路径（忽略，仅为兼容旧部署单元保留）",
    )
    args = parser.parse_args(argv)

    if args.store:
        print("  --store 已废弃，已忽略（数据源为 PostgreSQL 五张表）")

    server = ThreadingHTTPServer((args.host, args.port), KanbanRequestHandler)
    print(f"BeeOS Kanban Web running at http://{args.host}:{args.port}")
    print(f"  press Ctrl+C to stop")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down...")
        server.shutdown()
        return 0


if __name__ == "__main__":
    sys.exit(main())
