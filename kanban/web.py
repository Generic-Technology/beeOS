"""BeeOS 控制台静态文件和页面投影，通用 API 由 Access 承接。"""

import argparse
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlparse

from access.http import AccessRequestHandler
from kanban.read_model import build_dashboard
from workshop import workshop_payload

CONSOLE_DIR = Path(__file__).resolve().parent / "dist"


def dashboard(api, query):
    return api.view(
        build_dashboard,
        box_filter=query.get("box"),
        task_ref=query.get("task"),
        task_id=query.get("task_id"),
        task_kind=query.get("kind"),
    )


def workshop(api, query):
    api.actor.require("catalog_health")
    return api.view(workshop_payload)


class KanbanRequestHandler(AccessRequestHandler):
    views: ClassVar[dict] = {"/api/data": dashboard, "/api/workshop": workshop}

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/" or parsed.path == "/index.html":
            self._serve_html("index.html")
        elif parsed.path.startswith("/console-assets/"):
            self._serve_console_asset(parsed.path.removeprefix("/console-assets/"))
        elif parsed.path in ("/workshop", "/workshop/"):
            self._serve_html("workshop.html")
        else:
            super().do_GET()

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
                503,
                "BeeOS frontend is not built",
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
    print("  press Ctrl+C to stop")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down...")
        server.shutdown()
        return 0


if __name__ == "__main__":
    sys.exit(main())
