"""boxes.project_archive.integrations.intranet - 万鑫内网业务系统的 HTTP 客户端

只做四件事：登录（拿 cookie + CSRF）、按项目号检索、新建/修改项目档案、回读项目详情。

**不直连数据库**：内网的写接口与留痕在那里，绕过它写库就绕过了权限、留痕与
校验。这一层只按内网 API 的契约说话（见 `wxzm/docs/内网系统实现.md`）。

**凭据只从环境变量读**：
- `WANXIN_BASE_URL`（如 `http://101.37.146.194/wanxin/system`）
- `WANXIN_USERNAME`
- `WANXIN_PASSWORD`

**报错里绝不带口令**：接口失败时带的是 HTTP 状态与业务码/消息，
环境变量缺失时报的是变量名。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.cookiejar import CookieJar
from typing import Any, Mapping


class IntranetError(RuntimeError):
    """内网接口调用失败（带 HTTP 状态或业务码）"""


@dataclass(frozen=True)
class IntranetConfig:
    base_url: str
    username: str
    password: str

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "IntranetConfig":
        """从环境变量读配置；缺哪个报哪个（不报值）"""
        names = ("WANXIN_BASE_URL", "WANXIN_USERNAME", "WANXIN_PASSWORD")
        missing = [name for name in names if not (env.get(name) or "").strip()]
        if missing:
            raise IntranetError("缺少内网接口配置环境变量：" + "、".join(missing))
        return cls(
            base_url=env["WANXIN_BASE_URL"].strip().rstrip("/"),
            username=env["WANXIN_USERNAME"].strip(),
            password=env["WANXIN_PASSWORD"],
        )


class IntranetClient:
    """万鑫内网业务系统的最小客户端

    一个实例 = 一次会话（cookie 装在 CookieJar 里，CSRF 存在 `_csrf`）。
    先用 `login()` 登录；之后 `find_project` / `create_project` /
    `update_project` / `get_project` 都复用这次会话。
    """

    def __init__(self, config: IntranetConfig, *, timeout: float = 20.0) -> None:
        self._config = config
        self._timeout = timeout
        self._jar = CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar)
        )
        self._csrf: str = ""

    # ---------------------------------------------------------------- 会话

    def login(self) -> dict[str, Any]:
        """账号密码登录：拿会话 cookie 与 CSRF 令牌"""
        data = self._json(
            "POST",
            "/api/v1/session",
            {"username": self._config.username, "password": self._config.password},
        )
        csrf = data.get("csrfToken") if isinstance(data, dict) else None
        if not csrf:
            raise IntranetError("登录响应里没有 csrfToken——无法继续写请求")
        self._csrf = str(csrf)
        return data

    def current_session(self) -> dict[str, Any]:
        """读当前会话（账号 + 生效功能点）；顺带刷新 CSRF 令牌"""
        data = self._json("GET", "/api/v1/session")
        if isinstance(data, dict) and data.get("csrfToken"):
            self._csrf = str(data["csrfToken"])
        return data

    # ---------------------------------------------------------------- 项目档案

    def find_project(self, code: str) -> dict[str, Any] | None:
        """按项目号精确找一条项目档案（接口的 keyword 是模糊匹配，这里再按 code 精确过滤）"""
        query = urllib.parse.urlencode({"keyword": code, "page": 1, "size": 50})
        data = self._json("GET", f"/api/v1/projects?{query}")
        items = data.get("list") if isinstance(data, dict) else None
        for item in items or []:
            if isinstance(item, dict) and item.get("code") == code:
                return item
        return None

    def get_project(self, project_id: str) -> dict[str, Any]:
        """回读项目详情（按 id）"""
        data = self._json("GET", f"/api/v1/projects/{project_id}")
        if not isinstance(data, dict):
            raise IntranetError(f"项目详情返回形状不对：{type(data).__name__}")
        return data

    def create_project(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """新建项目档案（POST /api/v1/projects）"""
        data = self._json("POST", "/api/v1/projects", dict(payload))
        if not isinstance(data, dict) or not data.get("id"):
            raise IntranetError("新建项目响应里没有 id")
        return data

    def update_project(self, project_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """修改项目档案（PUT /api/v1/projects/{id}；null 字段 = 不改，images 整份替换）"""
        data = self._json("PUT", f"/api/v1/projects/{project_id}", dict(payload))
        if not isinstance(data, dict):
            raise IntranetError("修改项目响应形状不对")
        return data

    # ---------------------------------------------------------------- 传输

    def _json(
        self, method: str, path: str, body: Mapping[str, Any] | None = None
    ) -> Any:
        url = self._config.base_url + path
        payload = None
        headers = {"Accept": "application/json"}
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if method != "GET" and self._csrf:
            headers["X-CSRF-Token"] = self._csrf

        request = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raw = ""
            try:
                raw = exc.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - 读错误体失败时退回状态码报错
                pass
            message = _error_message(raw) or f"HTTP {exc.code}"
            raise IntranetError(
                f"内网接口 {method} {path} 失败（HTTP {exc.code}）：{message}"
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise IntranetError(f"内网接口 {method} {path} 不可达：{exc}") from exc

        if not raw.strip():
            raise IntranetError(f"内网接口 {method} {path} 返回空响应")
        try:
            envelope = json.loads(raw)
        except ValueError as exc:
            raise IntranetError(
                f"内网接口 {method} {path} 返回的不是 JSON：{raw[:120]!r}"
            ) from exc
        if not isinstance(envelope, dict):
            raise IntranetError(f"内网接口 {method} {path} 响应不是对象")
        code = envelope.get("code")
        if code != 0:
            message = envelope.get("message") or "未知错误"
            raise IntranetError(
                f"内网接口 {method} {path} 失败（code={code}）：{message}"
            )
        return envelope.get("data")


def _error_message(raw: str) -> str:
    """从错误响应体里取 `{code, message}`（取不到就空串）"""
    if not raw.strip():
        return ""
    try:
        data = json.loads(raw)
    except ValueError:
        return raw.strip()[:160]
    if isinstance(data, dict):
        code = data.get("code")
        message = data.get("message") or ""
        if code is not None:
            return f"code={code}：{message}" if message else f"code={code}"
        return str(message or raw.strip()[:160])
    return raw.strip()[:160]
