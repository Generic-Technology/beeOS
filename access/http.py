"""独立 BeeOS API。控制台复用同一个请求处理器，并额外提供页面和视图。"""

import argparse
import ipaddress
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import uuid4

import psycopg
from pydantic import ValidationError

from runtime.persistence import errors
from runtime.service import to_jsonable

from .contract import ENDPOINTS, PREFIX, AccessError, not_found
from .identity import authenticate
from .service import AccessService

_MAX_BODY = 32 * 1024 * 1024


def resolve(method, path):
    legacy = not path.startswith(PREFIX + "/")
    prefix = "/api" if legacy else PREFIX
    if not path.startswith(prefix + "/"):
        raise not_found()
    path = path[len(prefix) :]
    # 固定路径优先，例如 /boxes/health。
    for action, endpoint in sorted(
        ENDPOINTS.items(), key=lambda pair: "{" in pair[1].path
    ):
        if method != endpoint.method:
            continue
        pattern = re.sub(r"{\w+}", r"([^/]+)", endpoint.path)
        if match := re.fullmatch(pattern, path):
            key = unquote(match[1]) if match.groups() else ""
            if "/" in key or "\x00" in key:
                raise not_found()
            return action, key, legacy
    raise not_found()


def translate(exc):
    if isinstance(exc, AccessError):
        return exc
    if isinstance(
        exc, (errors.TaskNotFound, errors.OrderNotFound, errors.ItemNotFound)
    ):
        return not_found()
    if isinstance(exc, (errors.StateConflict, errors.OrderLockBusy)):
        return AccessError(409, "conflict", "状态、版本或幂等键冲突，请核对当前任务")
    if isinstance(exc, ValidationError):
        fields = sorted({str(e["loc"][0]) for e in exc.errors() if e["loc"]})
        return AccessError(
            400, "invalid_request", "请核对请求字段 " + ", ".join(fields)[:128]
        )
    if isinstance(exc, (errors.IntakeError, errors.BoxResolutionError)):
        return AccessError(
            400, "invalid_intake", "投料与盒子契约不符，请核对入口、版本和数据"
        )
    if isinstance(exc, (errors.PersistenceError, psycopg.Error)):
        return AccessError(503, "unavailable", "存储服务暂不可用")
    if isinstance(exc, ValueError):
        return AccessError(400, "invalid_request", "请求参数无效")
    return AccessError(500, "internal_error", "请求处理失败，请提供请求编号排查")


class AccessRequestHandler(BaseHTTPRequestHandler):
    runtime_service = None
    registry = None
    views: ClassVar[dict] = {}

    def _local(self):
        host = self.headers.get("Host", "")
        return (
            ipaddress.ip_address(self.server.server_address[0]).is_loopback
            and ipaddress.ip_address(self.client_address[0]).is_loopback
            and re.fullmatch(r"(localhost|127\.0\.0\.1|\[::1\])(:[0-9]+)?", host)
            is not None
            and not any(
                h.lower().startswith(("forwarded", "x-forwarded-", "x-real-ip"))
                for h in self.headers
            )
            and self.headers.get("Origin", "http://" + host) == "http://" + host
            and self.headers.get("Sec-Fetch-Site", "same-origin")
            in ("none", "same-origin")
        )

    def _body(self):
        if (
            self.headers.get("Transfer-Encoding")
            or len(self.headers.get_all("Content-Length", [])) > 1
        ):
            raise AccessError(400, "invalid_request", "不支持此请求编码")
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= _MAX_BODY:
            raise AccessError(413, "too_large", "请求体过大")
        if (
            length
            and self.headers.get("Content-Type")
            and self.headers.get_content_type() != "application/json"
        ):
            raise AccessError(415, "invalid_media_type", "请提交 JSON 对象")
        data = json.loads(self.rfile.read(length).decode()) if length else {}
        if not isinstance(data, dict):
            raise AccessError(400, "invalid_request", "请求体应为 JSON 对象")
        return data

    def _dispatch(self):
        request_id = uuid4().hex
        actor, action, key = None, None, ""
        status = 200
        try:
            url = urlsplit(self.path)
            query = dict(parse_qsl(url.query, max_num_fields=32))
            view = self.views.get(url.path) if self.command == "GET" else None
            if view:
                action = view.__name__
            else:
                action, key, legacy = resolve(self.command, url.path)
            for header in ("Authorization", "Idempotency-Key", "Host", "Origin"):
                if len(self.headers.get_all(header, [])) > 1:
                    raise ValueError
            actor = authenticate(self.headers.get("Authorization"), local=self._local())
            api = AccessService(
                actor, service=self.runtime_service, registry=self.registry
            )
            if view:
                result = view(api, query)
            else:
                actor.require(action)
                idem = self.headers.get("Idempotency-Key")
                if idem is not None and (
                    action != "submit_task" or not re.fullmatch(r"[!-~]{1,128}", idem)
                ):
                    raise AccessError(
                        400, "invalid_key", "幂等键无效或操作不支持幂等键"
                    )
                result = api.call(
                    action,
                    key=key,
                    query=query,
                    legacy=legacy,
                    body=self._body() if self.command == "POST" else None,
                    idempotency_key=idem,
                )
            payload = json.dumps(
                to_jsonable(result), ensure_ascii=False, allow_nan=False
            ).encode()
        except Exception as exc:  # noqa: BLE001 - HTTP 边界统一隐藏服务异常
            error = translate(exc)
            status = error.status
            result = {"error": str(error), "code": error.code, "request_id": request_id}
            if error.code == "invalid_intake":
                result["stage"] = "intake"
            payload = json.dumps(result, ensure_ascii=False).encode()
        audit = {
            "request_id": request_id,
            "action": action,
            "status": status,
            "subject": actor.subject if actor else None,
            "organization": actor.organization if actor else None,
        }
        if key and re.fullmatch(r"[0-9a-fA-F-]{36}", key):
            audit["target"] = key
        if status == 200 and action == "submit_task":
            audit["task_id"] = result.get("task_id") or result["task"]["task_id"]
            audit["created"] = result["created"]
        print(json.dumps(audit), file=sys.stderr, flush=True)
        self.send_response(status)
        self.send_header("X-Request-ID", request_id)
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = _dispatch

    def log_message(self, format, *args):
        # 上方统一记录操作，避免默认日志写入查询参数。
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="BeeOS API")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    with ThreadingHTTPServer((args.host, args.port), AccessRequestHandler) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
