"""每个 MCP 进程代表配置令牌的单个调用方，通过标准输入输出与其 Agent 通信。"""

from typing import Any

from .client import call
from .contract import ENDPOINTS, PREFIX


def _tool(action):
    endpoint = ENDPOINTS[action]
    if action == "submit_task":

        def submit(body: dict, idempotency_key: str | None = None) -> dict[str, Any]:
            return call(action, body=body, idempotency_key=idempotency_key)

        return submit
    if action == "check_intake":

        def check(body: dict) -> dict[str, Any]:
            return call(action, body=body)

        return check
    if "{" not in endpoint.path:

        def listing() -> dict[str, Any]:
            return call(action)

        return listing
    if action == "list_artifacts":

        def artifacts(
            key: str, limit: int = 20, accepted_only: bool = False
        ) -> dict[str, Any]:
            return call(
                action, key, {"limit": limit, "accepted_only": int(accepted_only)}
            )

        return artifacts
    if endpoint.method == "GET" or action in {"advance_task", "execute_order"}:

        def lookup(key: str) -> dict[str, Any]:
            return call(action, key)

        return lookup

    def update(key: str, body: dict | None = None) -> dict[str, Any]:
        return call(action, key, body)

    return update


def build_server():
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise SystemExit("请先安装 beeos[mcp]") from exc
    server = FastMCP("BeeOS")
    for action, endpoint in ENDPOINTS.items():
        description = f"{endpoint.method} {PREFIX}{endpoint.path}"
        if "{" in endpoint.path:
            description += "，key 为路径中的目标编号"
        if action in ("submit_task", "check_intake"):
            description += "，body 同投料请求，先用 box_manifest 查询入口与 payload"
        if action == "submit_task":
            description += "。本操作会落库并默认执行，可能产生外部写入"
        if action == "submit_decision":
            description += "，body 需指定 decision 为 approve 或 reject"
        server.add_tool(_tool(action), name=action, description=description)
    return server


def main():
    build_server().run(transport="stdio")


if __name__ == "__main__":
    main()
