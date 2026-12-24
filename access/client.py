"""仅依赖 HTTP 和公开动作定义，客户端不连接业务数据库。"""

import os
from urllib.parse import quote, urlsplit

import httpx

from .contract import ENDPOINTS, PREFIX, AccessError


def call(
    action: str,
    key: str = "",
    body: dict | None = None,
    idempotency_key: str | None = None,
) -> dict:
    endpoint = ENDPOINTS[action]
    root = os.environ.get("BEEOS_API_URL", "http://127.0.0.1:8765").rstrip("/")
    url = urlsplit(root)
    local = url.hostname in ("localhost", "127.0.0.1", "::1")
    if (
        not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or (url.scheme != "https" and not (local and url.scheme == "http"))
    ):
        raise ValueError("BEEOS_API_URL 需要 HTTPS，本机可使用 HTTP")
    if ("{" in endpoint.path) != bool(key) or key in (".", "..") or "/" in key:
        raise ValueError(f"请核对目标编号 {endpoint.path}")
    if body is not None and not isinstance(body, dict):
        raise ValueError("参数必须为 JSON 对象")
    path = endpoint.path
    if key:
        target = path[path.index("{") : path.index("}") + 1]
        path = path.replace(target, quote(key, safe=""))
    headers = {}
    if token := os.environ.get("BEEOS_ACCESS_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    try:
        response = httpx.request(
            endpoint.method,
            root + PREFIX + path,
            headers=headers,
            timeout=120,
            follow_redirects=False,
            trust_env=False,
            **({"params": body} if endpoint.method == "GET" else {"json": body or {}}),
        )
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise AccessError(
            503, "transport_error", "未收到有效响应，请核对服务地址和任务状态"
        ) from exc
    if not response.is_success:
        raise AccessError(
            response.status_code,
            payload["code"],
            f"{payload['error']} (request_id={payload['request_id']})",
        )
    return payload
