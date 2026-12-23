"""tests.test_project_archive_box - 项目档案盒的腿与客户端

不起真实网络，也不碰真实内网/官网：

- 内网客户端打的是本进程里起的假 HTTP 服务（真走 cookie 路径、CSRF、包络、400/409）
- 官网发布链路用注入的命令执行器与 HTTP 取数器，验证「每一步失败都显式报错」
- 完整四跳链在进程内串起来，验证产出契约与判据读数

不验证真实服务器上的连通性（那是上线走查的事）。
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from boxes.project_archive.beebox import DECLARATION
from boxes.project_archive.integrations.publish import (
    CommandResult,
    HttpResult,
    PublishConfig,
    PublishError,
    PublishOutcome,
    run_publish,
)
from boxes.project_archive.internal.handlers import (
    HANDLERS,
    project_archive_intake_handler,
    project_archive_packager_handler,
    project_archive_record_handler,
)
from boxes.project_archive.internal.schemas import PROJECT_ARCHIVE_OUTPUT_SCHEMA
from runtime.acceptance.evaluator import _evaluate_rule
from runtime.acceptance.exceptions import evaluate_condition
from runtime.support.validation import validate_payload

PREFIX = "/wanxin/system"
SID = "sid-token-456"
CSRF = "csrf-token-123"
PROJECT_ID = "11111111-1111-4111-8111-111111111111"


# ============================================================
# 假内网服务
# ============================================================


class _FakeIntranet:
    """内存里的万鑫内网业务系统（只实现盒子用到的那几条接口）"""

    def __init__(self, *, users=None, projects=None, detail_override=None):
        self.users = users or {
            "tester": {
                "password": "correct-horse",
                "perms": ["archive.read", "archive.write"],
            }
        }
        self.projects: dict[str, dict] = dict(projects or {})
        self.detail_override: dict | None = detail_override
        self.requests: list[tuple[str, str]] = []
        self.session_user: str | None = None
        self.next_id = PROJECT_ID

    def perms(self) -> list[str]:
        if self.session_user is None:
            return []
        return list(self.users.get(self.session_user, {}).get("perms", []))

    def _make_handler(self):
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401 - 测试里不要访问日志
                pass

            def _send(self, status: int, payload: dict, headers: dict | None = None) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def _authed(self) -> bool:
                cookie = self.headers.get("Cookie") or ""
                if f"wanxin_sid={SID}" not in cookie:
                    self._send(401, {"code": 40102, "message": "未登录或会话已过期", "data": None})
                    return False
                return True

            def _csrf_ok(self) -> bool:
                if self.headers.get("X-CSRF-Token") != CSRF:
                    self._send(403, {"code": 40303, "message": "CSRF 校验未通过", "data": None})
                    return False
                return True

            def _body(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                return json.loads(raw.decode("utf-8"))

            def _path(self) -> str:
                full = urlparse(self.path).path
                return full[len(PREFIX):] if full.startswith(PREFIX) else full

            def _detail(self, rec: dict) -> dict:
                detail = {
                    "id": rec.get("id"),
                    "code": rec.get("code"),
                    "name": rec.get("name"),
                    "alias": rec.get("alias"),
                    "spaceTypeId": rec.get("spaceTypeId"),
                    "spaceCategoryName": None,
                    "spaceTypeName": None,
                    "intro": rec.get("intro"),
                    "images": list(rec.get("images") or []),
                    "scope": rec.get("scope"),
                    "owner": rec.get("owner"),
                    "materials": rec.get("materials"),
                    "pendingNote": rec.get("pendingNote"),
                    "products": [],
                }
                if state.detail_override:
                    detail.update(state.detail_override)
                return detail

            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 命名
                state.requests.append(("GET", self.path))
                path = self._path()
                if path == "/api/v1/session":
                    if not self._authed():
                        return
                    self._send(200, {
                        "code": 0, "message": "ok",
                        "data": {
                            "user": {"username": state.session_user, "perms": state.perms()},
                            "csrfToken": CSRF,
                        },
                    })
                    return
                if path == "/api/v1/projects":
                    if not self._authed():
                        return
                    query = parse_qs(urlparse(self.path).query)
                    keyword = (query.get("keyword") or [""])[0]
                    items = [
                        p for p in state.projects.values()
                        if keyword in (p.get("code") or "")
                        or keyword in (p.get("name") or "")
                        or keyword in (p.get("alias") or "")
                    ]
                    items.sort(key=lambda p: p.get("code") or "")
                    cards = [
                        {
                            "id": p.get("id"),
                            "code": p.get("code"),
                            "name": p.get("name"),
                            "alias": p.get("alias"),
                            "spaceTypeId": p.get("spaceTypeId"),
                            "images": list(p.get("images") or []),
                        }
                        for p in items
                    ]
                    self._send(200, {
                        "code": 0, "message": "ok",
                        "data": {"list": cards, "total": len(cards), "page": 1, "size": 50},
                    })
                    return
                if path.startswith("/api/v1/projects/"):
                    if not self._authed():
                        return
                    project_id = path.rsplit("/", 1)[1]
                    rec = state.projects.get(project_id)
                    if rec is None:
                        self._send(404, {"code": 40401, "message": "项目不存在", "data": None})
                        return
                    self._send(200, {"code": 0, "message": "ok", "data": self._detail(rec)})
                    return
                self._send(404, {"code": 40401, "message": "not found", "data": None})

            def do_POST(self):  # noqa: N802
                state.requests.append(("POST", self.path))
                path = self._path()
                if path == "/api/v1/session":
                    body = self._body()
                    username = body.get("username")
                    user = state.users.get(username)
                    if user is None or user.get("password") != body.get("password"):
                        self._send(401, {"code": 40101, "message": "账号或密码不正确", "data": None})
                        return
                    state.session_user = username
                    self._send(
                        200,
                        {
                            "code": 0, "message": "ok",
                            "data": {
                                "user": {"username": username, "perms": state.perms()},
                                "csrfToken": CSRF,
                            },
                        },
                        {"Set-Cookie": f"wanxin_sid={SID}; Path={PREFIX}; HttpOnly"},
                    )
                    return
                if path == "/api/v1/projects":
                    if not self._authed() or not self._csrf_ok():
                        return
                    body = self._body()
                    if any(p.get("code") == body.get("code") for p in state.projects.values()):
                        self._send(409, {"code": 40901, "message": "项目号已存在", "data": None})
                        return
                    project_id = state.next_id
                    rec = {
                        "id": project_id,
                        "code": body.get("code"),
                        "name": body.get("name"),
                        "alias": body.get("alias"),
                        "spaceTypeId": body.get("spaceTypeId"),
                        "scope": body.get("scope"),
                        "owner": body.get("owner"),
                        "materials": body.get("materials"),
                        "pendingNote": body.get("pendingNote"),
                        "intro": body.get("intro"),
                        "images": list(body.get("images") or []),
                    }
                    state.projects[project_id] = rec
                    self._send(200, {"code": 0, "message": "ok", "data": {"id": project_id, "code": rec["code"]}})
                    return
                self._send(404, {"code": 40401, "message": "not found", "data": None})

            def do_PUT(self):  # noqa: N802
                state.requests.append(("PUT", self.path))
                path = self._path()
                if path.startswith("/api/v1/projects/"):
                    if not self._authed() or not self._csrf_ok():
                        return
                    project_id = path.rsplit("/", 1)[1]
                    rec = state.projects.get(project_id)
                    if rec is None:
                        self._send(404, {"code": 40401, "message": "项目不存在", "data": None})
                        return
                    body = self._body()
                    for key in ("name", "alias", "spaceTypeId", "scope", "owner", "materials", "pendingNote", "intro"):
                        if key in body and body[key] is not None:
                            rec[key] = body[key]
                    if "images" in body:
                        rec["images"] = list(body["images"] or [])
                    self._send(200, {"code": 0, "message": "ok", "data": self._detail(rec)})
                    return
                self._send(404, {"code": 40401, "message": "not found", "data": None})

        return Handler

    @contextmanager
    def run(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}{PREFIX}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


# ============================================================
# 投料校验（op 1）
# ============================================================


VALID_INPUT = {
    "code": "PR-042",
    "name": "杭州·测试酒店",
    "intro": "杭州测试酒店位于西湖边，是万鑫承接的照明工程。",
    "materials": "公司画册第 52 页，实景图 2 张",
    "images": ["cases/PR-042-1.jpg", "cases/PR-042-2.jpg"],
    "slug": "hangzhou-test-hotel",
    "alias": "测试酒店",
    "owner": "陈嘉",
    "pending_note": "",
}


class TestIntake:
    def test_valid_input_is_ready_and_normalized(self):
        plan = project_archive_intake_handler(VALID_INPUT)
        assert plan["ready"] is True
        assert plan["reasons"] == []
        assert plan["slug"] == "hangzhou-test-hotel"
        assert plan["images"] == ["cases/PR-042-1.jpg", "cases/PR-042-2.jpg"]
        assert plan["pending_note"] is None
        assert "PR-042" in plan["plan"]

    def test_missing_page_reference_is_rejected(self):
        payload = {**VALID_INPUT, "materials": "画册里有一些图"}
        plan = project_archive_intake_handler(payload)
        assert plan["ready"] is False
        assert any("公司画册第 N 页" in reason for reason in plan["reasons"])

    def test_bad_slug_and_empty_images_are_rejected(self):
        payload = {**VALID_INPUT, "slug": "Bad Slug", "images": []}
        plan = project_archive_intake_handler(payload)
        assert plan["ready"] is False
        text = "；".join(plan["reasons"])
        assert "slug" in text
        assert "images" in text

    def test_bad_space_type_uuid_is_rejected(self):
        payload = {**VALID_INPUT, "space_type_id": "not-a-uuid"}
        plan = project_archive_intake_handler(payload)
        assert plan["ready"] is False
        assert any("space_type_id" in reason for reason in plan["reasons"])

    def test_empty_intro_is_rejected(self):
        payload = {**VALID_INPUT, "intro": "   "}
        plan = project_archive_intake_handler(payload)
        assert plan["ready"] is False


# ============================================================
# 内网录入 + 回读（op 2）
# ============================================================


class TestRecord:
    def _env(self, monkeypatch, base_url, *, username="tester", password="correct-horse"):
        monkeypatch.setenv("WANXIN_BASE_URL", base_url)
        monkeypatch.setenv("WANXIN_USERNAME", username)
        monkeypatch.setenv("WANXIN_PASSWORD", password)

    def test_creates_project_and_verifies_by_readback(self, monkeypatch):
        fake = _FakeIntranet()
        with fake.run() as base_url:
            self._env(monkeypatch, base_url)
            plan = project_archive_intake_handler(VALID_INPUT)
            result = project_archive_record_handler(plan)

        assert result["recorded"] is True
        assert result["intranet_touched"] is True
        assert result["project_id"] == PROJECT_ID
        assert result["errors"] == []
        stored = fake.projects[PROJECT_ID]
        assert stored["code"] == "PR-042"
        assert stored["name"] == "杭州·测试酒店"
        assert stored["alias"] == "测试酒店"
        assert stored["owner"] == "陈嘉"
        assert stored["images"] == ["cases/PR-042-1.jpg", "cases/PR-042-2.jpg"]
        assert stored["pendingNote"] is None
        # 写请求带了 CSRF；读详情发生过（回读）
        assert any(method == "GET" and path.endswith(f"/api/v1/projects/{PROJECT_ID}") for method, path in fake.requests)

    def test_updates_existing_project_by_code(self, monkeypatch):
        existing_id = "22222222-2222-4222-8222-222222222222"
        fake = _FakeIntranet(projects={
            existing_id: {
                "id": existing_id, "code": "PR-042", "name": "旧名字",
                "alias": "旧别名", "spaceTypeId": None, "scope": None, "owner": "旧负责人",
                "materials": "公司画册第 10 页", "pendingNote": None, "intro": "旧介绍",
                "images": ["cases/old.jpg"],
            }
        })
        with fake.run() as base_url:
            self._env(monkeypatch, base_url)
            plan = project_archive_intake_handler(VALID_INPUT)
            result = project_archive_record_handler(plan)

        assert result["recorded"] is True
        assert result["project_id"] == existing_id
        assert len(fake.projects) == 1
        stored = fake.projects[existing_id]
        assert stored["name"] == "杭州·测试酒店"
        assert stored["owner"] == "陈嘉"
        assert stored["images"] == ["cases/PR-042-1.jpg", "cases/PR-042-2.jpg"]
        assert any(method == "PUT" for method, _ in fake.requests)

    def test_readback_mismatch_marks_touched_but_not_recorded(self, monkeypatch):
        fake = _FakeIntranet(detail_override={"name": "被别的东西改过的名字"})
        with fake.run() as base_url:
            self._env(monkeypatch, base_url)
            plan = project_archive_intake_handler(VALID_INPUT)
            result = project_archive_record_handler(plan)

        assert result["intranet_touched"] is True
        assert result["recorded"] is False
        assert any("回读与投料不一致" in e for e in result["errors"])

    def test_missing_config_does_not_touch_intranet(self, monkeypatch):
        for name in ("WANXIN_BASE_URL", "WANXIN_USERNAME", "WANXIN_PASSWORD"):
            monkeypatch.delenv(name, raising=False)
        plan = project_archive_intake_handler(VALID_INPUT)
        result = project_archive_record_handler(plan)
        assert result["intranet_touched"] is False
        assert result["recorded"] is False
        assert any("WANXIN_BASE_URL" in e for e in result["errors"])

    def test_missing_write_perm_fails_loudly_without_write(self, monkeypatch):
        fake = _FakeIntranet(users={"tester": {"password": "correct-horse", "perms": ["archive.read"]}})
        with fake.run() as base_url:
            self._env(monkeypatch, base_url)
            plan = project_archive_intake_handler(VALID_INPUT)
            result = project_archive_record_handler(plan)

        assert result["intranet_touched"] is False
        assert result["recorded"] is False
        assert any("archive.write" in e for e in result["errors"])
        writes = [
            (method, path) for method, path in fake.requests
            if method in ("POST", "PUT") and "/api/v1/projects" in path
        ]
        assert writes == []

    def test_login_failure_does_not_leak_password(self, monkeypatch):
        fake = _FakeIntranet(users={"tester": {"password": "another-password", "perms": ["archive.read", "archive.write"]}})
        with fake.run() as base_url:
            self._env(monkeypatch, base_url, password="top-secret-password")
            plan = project_archive_intake_handler(VALID_INPUT)
            result = project_archive_record_handler(plan)

        assert result["recorded"] is False
        assert result["intranet_touched"] is False
        text = "；".join(result["errors"])
        assert "内网录入失败" in text
        assert "top-secret-password" not in text

    def test_invalid_plan_skips_intranet_entirely(self, monkeypatch):
        fake = _FakeIntranet()
        with fake.run() as base_url:
            self._env(monkeypatch, base_url)
            plan = project_archive_intake_handler({**VALID_INPUT, "slug": "Bad Slug"})
            result = project_archive_record_handler(plan)

        assert result["recorded"] is False
        assert result["intranet_touched"] is False
        assert fake.requests == []


# ============================================================
# 官网发布（op 3）
# ============================================================


def _publish_fixture(tmp_path: Path, *, project=None):
    """在 tmp_path 下造一份发布工具链骨架 + 配置"""
    kit = tmp_path / "kit"
    (kit / "website" / "scripts").mkdir(parents=True)
    (kit / "website" / "data").mkdir(parents=True)
    (kit / "website" / "scripts" / "export-archive.mjs").write_text("// export\n", encoding="utf-8")
    (kit / "website" / "scripts" / "build.mjs").write_text("// build\n", encoding="utf-8")
    state = tmp_path / "state"
    stage_root = state / "stage"
    stage_root.mkdir(parents=True)
    registry = state / "project-slugs.json"
    config = PublishConfig(
        kit_dir=kit,
        site_url="http://example.test/wanxin",
        slug_registry=registry,
        stage_root=stage_root,
        db_url="postgresql://ro@127.0.0.1/wanxin",
        health_url="http://example.test/wanxin/system/api/v1/health",
        install_cmd=("fake-install",),
    )
    project = project or {
        "code": "PR-042",
        "slug": "hangzhou-test-hotel",
        "name": "杭州·测试酒店",
        "intro": "杭州测试酒店位于西湖边，是万鑫承接的照明工程。",
        "images": ["cases/PR-042-1.jpg", "cases/PR-042-2.jpg"],
    }
    return config, kit, project


def _snapshot_for(project: dict) -> dict:
    return {
        "meta": {"version": "2.0"},
        "projects": [
            {
                "id": project["code"],
                "slug": project["slug"],
                "name": project["name"],
                "intro": project["intro"],
                "images": [f"assets/cases/{Path(p).name}" for p in project["images"]],
                "source": {"doc": "公司画册", "page": 52},
                "city": "杭州",
            }
        ],
        "products": [],
    }


def _js_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;").replace("'", "&#39;")
    )


class _FakeRunner:
    """记录命令行调用并按步骤造文件 / 返回结果的假命令执行器"""

    def __init__(self, config: PublishConfig, project: dict, *,
                 fail_export: bool = False, fail_build: bool = False,
                 protocol_relative: bool = False, snapshot=None,
                 install_rc: int = 0, install_stdout: str = "release=20261222-000000\n"):
        self.config = config
        self.project = project
        self.fail_export = fail_export
        self.fail_build = fail_build
        self.protocol_relative = protocol_relative
        self.snapshot = snapshot
        self.install_rc = install_rc
        self.install_stdout = install_stdout
        self.calls: list[tuple[list[str], str | None, dict]] = []

    def __call__(self, args, *, cwd=None, env=None, timeout=120.0):
        self.calls.append((list(args), cwd, dict(env or {})))
        if args[:2] == ["node", "website/scripts/export-archive.mjs"]:
            if self.fail_export:
                return CommandResult(1, "", "连接内网数据库失败")
            snapshot = self.snapshot if self.snapshot is not None else _snapshot_for(self.project)
            (self.config.kit_dir / "website" / "data" / "publish-snapshot.json").write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return CommandResult(0, "已生成快照\n", "")
        if args[:2] == ["node", "scripts/build.mjs"]:
            if self.fail_build:
                return CommandResult(1, "", "构建校验失败：缺图")
            dist = self.config.kit_dir / "website" / "dist"
            slug = self.project["slug"]
            (dist / "projects" / slug).mkdir(parents=True, exist_ok=True)
            html_attr = '//cdn.example/site.css' if self.protocol_relative else 'assets/site.css'
            (dist / "index.html").write_text(
                f'<html><head><link rel="stylesheet" href="{html_attr}"></head><body>首页</body></html>',
                encoding="utf-8",
            )
            (dist / "projects" / slug / "index.html").write_text(
                f"<html><body><h1>{_js_escape(self.project['name'])}</h1>"
                f"<p>{_js_escape(self.project['intro'])}</p></body></html>",
                encoding="utf-8",
            )
            return CommandResult(0, "已生成 dist\n", "")
        if args and args[0] == "fake-install":
            stage = Path(args[-1])
            assert (stage / "website" / "wanxin" / "index.html").is_file()
            return CommandResult(self.install_rc, self.install_stdout, "")
        raise AssertionError(f"unexpected command: {args}")


def _fake_http_get(config: PublishConfig, project: dict, *, changed_after=()):
    """按 URL 返回页面；changed_after 里的路径在第二次请求时返回 500"""
    changed = set(changed_after)
    counts: dict[str, int] = {}

    def get(url: str, timeout: float = 15.0) -> HttpResult:
        counts[url] = counts.get(url, 0) + 1
        if url in changed and counts[url] > 1:
            return HttpResult(500, "boom")
        if url == f"{config.site_url}/projects/{project['slug']}/":
            return HttpResult(
                200,
                f"<html><body><h1>{_js_escape(project['name'])}</h1>"
                f"<p>{_js_escape(project['intro'])}</p></body></html>",
            )
        if url == f"{config.site_url}/projects/":
            return HttpResult(200, f'<a href="../projects/{project["slug"]}/">查看</a>')
        return HttpResult(200, "<html>ok</html>")

    return get


class TestPublish:
    def test_success_verifies_and_records_slug(self, tmp_path):
        config, kit, project = _publish_fixture(tmp_path)
        runner = _FakeRunner(config, project)
        outcome = run_publish(
            project, config=config, env={"PATH": "/usr/bin"},
            run_command=runner, http_get=_fake_http_get(config, project),
        )
        assert outcome.verified is True
        assert outcome.slug == "hangzhou-test-hotel"
        assert outcome.url == "http://example.test/wanxin/projects/hangzhou-test-hotel/"
        assert outcome.release_id == "20261222-000000"
        assert outcome.errors == []
        # 导出环境带了只读库连接串与 slug 登记表
        export_call = runner.calls[0]
        assert export_call[2]["WANXIN_DB_URL"] == config.db_url
        assert export_call[2]["WANXIN_SLUG_REGISTRY"] == str(config.slug_registry)
        # 构建环境带了 SITE_URL
        build_call = runner.calls[1]
        assert build_call[2]["SITE_URL"] == config.site_url
        # slug 已登记
        assert json.loads(config.slug_registry.read_text(encoding="utf-8")) == {
            "PR-042": "hangzhou-test-hotel"
        }
        # 暂存目录被清理
        assert list(config.stage_root.iterdir()) == []

    def test_export_failure_is_reported(self, tmp_path):
        config, _, project = _publish_fixture(tmp_path)
        runner = _FakeRunner(config, project, fail_export=True)
        outcome = run_publish(
            project, config=config, env={}, run_command=runner, http_get=_fake_http_get(config, project)
        )
        assert outcome.verified is False
        assert any("导出快照失败" in e for e in outcome.errors)

    def test_snapshot_without_project_is_reported(self, tmp_path):
        config, _, project = _publish_fixture(tmp_path)
        snapshot = {**_snapshot_for(project), "projects": []}
        runner = _FakeRunner(config, project, snapshot=snapshot)
        outcome = run_publish(
            project, config=config, env={}, run_command=runner, http_get=_fake_http_get(config, project)
        )
        assert outcome.verified is False
        assert any("快照里没有项目 PR-042" in e for e in outcome.errors)

    def test_snapshot_slug_mismatch_is_reported(self, tmp_path):
        config, _, project = _publish_fixture(tmp_path)
        snapshot = _snapshot_for(project)
        snapshot["projects"][0]["slug"] = "registered-old-slug"
        runner = _FakeRunner(config, project, snapshot=snapshot)
        outcome = run_publish(
            project, config=config, env={}, run_command=runner, http_get=_fake_http_get(config, project)
        )
        assert outcome.verified is False
        assert any("slug 不一致" in e for e in outcome.errors)

    def test_build_failure_is_reported(self, tmp_path):
        config, _, project = _publish_fixture(tmp_path)
        runner = _FakeRunner(config, project, fail_build=True)
        outcome = run_publish(
            project, config=config, env={}, run_command=runner, http_get=_fake_http_get(config, project)
        )
        assert outcome.verified is False
        assert any("官网构建失败" in e for e in outcome.errors)

    def test_protocol_relative_asset_is_blocked(self, tmp_path):
        config, _, project = _publish_fixture(tmp_path)
        runner = _FakeRunner(config, project, protocol_relative=True)
        outcome = run_publish(
            project, config=config, env={}, run_command=runner, http_get=_fake_http_get(config, project)
        )
        assert outcome.verified is False
        assert any("协议相对地址" in e for e in outcome.errors)

    def test_existing_page_status_change_is_blocked(self, tmp_path):
        config, _, project = _publish_fixture(tmp_path)
        runner = _FakeRunner(config, project)
        probe_url = f"{config.site_url}/products/"
        outcome = run_publish(
            project, config=config, env={}, run_command=runner,
            http_get=_fake_http_get(config, project, changed_after={probe_url}),
        )
        assert outcome.verified is False
        assert any("响应码发生变化" in e for e in outcome.errors)

    def test_detail_page_missing_name_is_not_verified(self, tmp_path):
        config, _, project = _publish_fixture(tmp_path)
        runner = _FakeRunner(config, project)

        def get(url: str, timeout: float = 15.0) -> HttpResult:
            if url == f"{config.site_url}/projects/{project['slug']}/":
                return HttpResult(200, "<html><body>没有项目名</body></html>")
            if url == f"{config.site_url}/projects/":
                return HttpResult(200, f"projects/{project['slug']}/")
            return HttpResult(200, "ok")

        outcome = run_publish(project, config=config, env={}, run_command=runner, http_get=get)
        assert outcome.verified is False
        assert any("没有项目名" in e for e in outcome.errors)

    def test_install_failure_is_reported(self, tmp_path):
        config, _, project = _publish_fixture(tmp_path)
        runner = _FakeRunner(config, project, install_rc=1, install_stdout="")
        outcome = run_publish(
            project, config=config, env={}, run_command=runner, http_get=_fake_http_get(config, project)
        )
        assert outcome.verified is False
        assert any("上线安装失败" in e for e in outcome.errors)

    def test_existing_slug_cannot_change(self, tmp_path):
        config, _, project = _publish_fixture(tmp_path)
        config.slug_registry.write_text(json.dumps({"PR-042": "old-slug"}), encoding="utf-8")
        runner = _FakeRunner(config, project)
        outcome = run_publish(
            project, config=config, env={}, run_command=runner, http_get=_fake_http_get(config, project)
        )
        assert outcome.verified is False
        assert any("不能改成" in e for e in outcome.errors)
        assert runner.calls == []

    def test_config_from_env_names_missing_variable(self, monkeypatch):
        for name in ("WANXIN_PUBLISH_KIT", "WANXIN_SITE_URL", "WANXIN_SLUG_REGISTRY"):
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(PublishError, match="WANXIN_PUBLISH_KIT"):
            PublishConfig.from_env({})


# ============================================================
# 完整四跳链 + 判据 / 例外
# ============================================================


def _run_chain(payload: dict, *, publish_outcome: PublishOutcome | None = None, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(
            "boxes.project_archive.internal.handlers.run_publish",
            lambda project, config: publish_outcome
            or PublishOutcome(verified=True, slug=project["slug"], url="http://example.test/x", release_id="r1"),
        )
    plan = HANDLERS["project_archive_intake"](payload)
    record = HANDLERS["project_archive_record"](plan)
    publish = HANDLERS["project_archive_publish"](record)
    output = HANDLERS["project_archive_packager"](publish)
    return plan, record, publish, output


class TestChainAndAcceptance:
    def test_full_chain_success_passes_contract_and_acceptance(self, monkeypatch):
        fake = _FakeIntranet()
        with fake.run() as base_url:
            monkeypatch.setenv("WANXIN_BASE_URL", base_url)
            monkeypatch.setenv("WANXIN_USERNAME", "tester")
            monkeypatch.setenv("WANXIN_PASSWORD", "correct-horse")
            # 发布配置给了，但 run_publish 被替换成成功结果
            monkeypatch.setenv("WANXIN_PUBLISH_KIT", "/tmp/unused")
            monkeypatch.setenv("WANXIN_SITE_URL", "http://example.test/wanxin")
            monkeypatch.setenv("WANXIN_SLUG_REGISTRY", "/tmp/unused-slugs.json")
            _, _, _, output = _run_chain(VALID_INPUT, monkeypatch=monkeypatch)

        assert output["recorded"] is True
        assert output["intranet_touched"] is True
        assert output["publish_verified"] is True
        assert output["project_id"] == PROJECT_ID
        assert output["published_slug"] == "hangzhou-test-hotel"
        assert output["errors"] == []
        # 产出满足 schema（包括可选字段为 None）
        errors = validate_payload(output, PROJECT_ARCHIVE_OUTPUT_SCHEMA, schemas=[PROJECT_ARCHIVE_OUTPUT_SCHEMA])
        assert errors == []
        # 两条判据都为 True
        for rule in DECLARATION.acceptance:
            assert _evaluate_rule(rule, output) is True

    def test_record_failure_skips_publish_and_matches_no_deliver_exception(self, monkeypatch):
        for name in ("WANXIN_BASE_URL", "WANXIN_USERNAME", "WANXIN_PASSWORD"):
            monkeypatch.delenv(name, raising=False)

        called = {"publish": False}

        def boom(*args, **kwargs):
            called["publish"] = True
            raise AssertionError("publish should not run when record failed")

        monkeypatch.setattr("boxes.project_archive.internal.handlers.run_publish", boom)
        _, _, _, output = _run_chain(VALID_INPUT, monkeypatch=monkeypatch)

        assert called["publish"] is False
        assert output["recorded"] is False
        assert output["intranet_touched"] is False
        assert output["publish_verified"] is False
        assert output["errors"]
        # 例外顺序：第一条（已触网但回读不一致）不成立；第二条（未写入）成立
        rules = DECLARATION.exceptions
        assert evaluate_condition(rules[0].condition, output).matched is False
        assert evaluate_condition(rules[1].condition, output).matched is True
        assert rules[1].action == "no_deliver"

    def test_publish_failure_after_record_escalates(self, monkeypatch):
        fake = _FakeIntranet()
        with fake.run() as base_url:
            monkeypatch.setenv("WANXIN_BASE_URL", base_url)
            monkeypatch.setenv("WANXIN_USERNAME", "tester")
            monkeypatch.setenv("WANXIN_PASSWORD", "correct-horse")
            monkeypatch.setenv("WANXIN_PUBLISH_KIT", "/tmp/unused")
            monkeypatch.setenv("WANXIN_SITE_URL", "http://example.test/wanxin")
            monkeypatch.setenv("WANXIN_SLUG_REGISTRY", "/tmp/unused-slugs.json")
            _, _, _, output = _run_chain(
                VALID_INPUT, monkeypatch=monkeypatch,
                publish_outcome=PublishOutcome(verified=False, slug="hangzhou-test-hotel", errors=["构建失败"]),
            )

        assert output["recorded"] is True
        assert output["publish_verified"] is False
        rules = DECLARATION.exceptions
        assert evaluate_condition(rules[0].condition, output).matched is False
        assert evaluate_condition(rules[1].condition, output).matched is False
        assert evaluate_condition(rules[2].condition, output).matched is True
        assert rules[2].action == "escalate"

    def test_touched_but_mismatch_escalates_first_exception(self, monkeypatch):
        fake = _FakeIntranet(detail_override={"name": "被改过的名字"})
        with fake.run() as base_url:
            monkeypatch.setenv("WANXIN_BASE_URL", base_url)
            monkeypatch.setenv("WANXIN_USERNAME", "tester")
            monkeypatch.setenv("WANXIN_PASSWORD", "correct-horse")
            monkeypatch.setattr(
                "boxes.project_archive.internal.handlers.run_publish",
                lambda project, config: PublishOutcome(verified=True, slug=project["slug"]),
            )
            _, record, publish, output = _run_chain(VALID_INPUT, monkeypatch=monkeypatch)

        assert record["intranet_touched"] is True
        assert record["recorded"] is False
        assert publish["publish_verified"] is False
        rules = DECLARATION.exceptions
        assert evaluate_condition(rules[0].condition, output).matched is True
        assert rules[0].action == "escalate"
        assert project_archive_packager_handler(publish)["recorded"] is False


def test_legacy_imports_share_the_same_box_and_business_modules():
    """旧导入路径和新路径须共享装配结果、处理函数及外部调用。"""
    from boxes import project_archive as archive
    from boxes.project_archive import definition, intranet, measure, publish, runner, schemas
    from boxes.project_archive.integrations import intranet as intranet_api
    from boxes.project_archive.integrations import publish as publish_api
    from boxes.project_archive.internal import handlers

    assert archive.ASSEMBLED is archive.BOX
    assert archive.get_definition() is archive.PROJECT_ARCHIVE_BOX is archive.BOX.definition
    assert archive.get_beeline() is archive.PROJECT_ARCHIVE_BEELINE is archive.BOX.beeline
    assert definition.DECLARATION is DECLARATION
    assert runner is handlers
    assert runner.PROJECT_ARCHIVE_HANDLERS is archive.PROJECT_ARCHIVE_HANDLERS is HANDLERS
    assert runner.RUNNER is archive.RUNNER
    assert runner.RUNNER.handlers == archive.BOX.handlers
    assert intranet is intranet_api
    assert publish is publish_api
    assert measure.COMPUTERS is archive.COMPUTERS
    assert schemas.PROJECT_ARCHIVE_OUTPUT_SCHEMA is PROJECT_ARCHIVE_OUTPUT_SCHEMA
