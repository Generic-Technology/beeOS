"""HTTP、命令行和 MCP 使用同一份动作目录。"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    permission: str


@dataclass(frozen=True)
class PackageDownload:
    filename: str
    content: bytes = field(repr=False)


PREFIX = "/api/v1"
ENDPOINTS = {
    "list_boxes": Endpoint("GET", "/boxes", "discover"),
    "list_assets": Endpoint("GET", "/assets", "read"),
    "box_manifest": Endpoint("GET", "/boxes/{box_id}", "discover"),
    "catalog_health": Endpoint("GET", "/boxes/health", "inspect"),
    "box_health": Endpoint("GET", "/boxes/{box_id}/health", "inspect"),
    "box_metrics": Endpoint("GET", "/boxes/{box_id}/metrics", "inspect"),
    "list_artifacts": Endpoint("GET", "/boxes/{box_id}/artifacts", "read"),
    "check_intake": Endpoint("POST", "/tasks/check", "check"),
    "submit_task": Endpoint("POST", "/tasks", "submit"),
    "get_task": Endpoint("GET", "/tasks/{task_id}", "read"),
    "advance_task": Endpoint("POST", "/tasks/{task_id}/advance", "advance"),
    "cancel_task": Endpoint("POST", "/tasks/{task_id}/cancel", "cancel"),
    "get_order": Endpoint("GET", "/orders/{order_id}", "read"),
    "get_order_report": Endpoint("GET", "/orders/{order_id}/report", "read"),
    "get_order_package": Endpoint("GET", "/orders/{order_id}/package", "read"),
    "execute_order": Endpoint("POST", "/orders/{order_id}/execute", "execute"),
    "submit_decision": Endpoint("POST", "/orders/{order_id}/decision", "decide"),
    "confirm_order_version": Endpoint(
        "POST", "/orders/{order_id}/confirm-version", "confirm_version"
    ),
    "open_refill_order": Endpoint("POST", "/items/{item_id}/refill", "refill"),
}
PERMISSIONS = frozenset(e.permission for e in ENDPOINTS.values())


class AccessError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code = status, code
        super().__init__(message)


def not_found():
    return AccessError(404, "not_found", "没有可访问的资源")
