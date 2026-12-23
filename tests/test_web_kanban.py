"""tests.test_web_kanban - Kanban Web HTTP server + JSON API

覆盖范围：
- HTTP / 返回 HTML
- HTTP /api/data 返回完整 JSON（boxes / status / acceptance / metrics / recent / exceptions）
- HTTP /api/data?box=xxx 按 box 过滤
- HTTP /notfound 返回 404
- 旧 JSONL 路径接口（/api/trigger、/api/structure、/api/runs/{id}/decision）
  已删除 → POST 一律 404

旧 WMS 盒子已删：端到端驱动统一改用 `tests/fixtures/sample_box` 夹具盒
（通过 `sample_box_registered` 夹具临时登记进注册表）；
数据源为 PostgreSQL 五张表的只读查询层。
"""

from __future__ import annotations

import inspect
import json
import sys
import socket
import threading
import time
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from kanban.read_model import build_dashboard
from kanban.trigger import box_manifest
from kanban.web import (
    KanbanRequestHandler,
    _int_param,
)
from runtime.persistence import RuntimeReadModel
from tests.fixtures.sample_box import get_definition as get_sample_def
from tests.pg_support import clean_db, pg_database, requires_pg  # noqa: F401


def _registry_roster() -> list[str]:
    """看板名册 = 注册表按 box_id 排出来的那一串（**从注册表推**，不手抄）"""
    from kanban.trigger import registered_box_ids

    return sorted(registered_box_ids())


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _read_model(service) -> RuntimeReadModel:
    return RuntimeReadModel(service.database, service.artifact_store)


@pytest.fixture
def server_url(tmp_path: Path, monkeypatch):
    """启动一个临时 Kanban server（静态页面 / 404 检查用），返回 base url"""
    # Each server starts without a Vite build, independent of the developer's checkout.
    monkeypatch.setattr("kanban.web.CONSOLE_DIR", tmp_path / "dist")
    port = _find_free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), KanbanRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.1)

    yield f"http://127.0.0.1:{port}"

    server.shutdown()
    server.server_close()


@pytest.fixture
def pg_service(clean_db, sample_box_registered, tmp_path):
    """指向测试库的五张表 runtime 服务（只读接口的数据源）"""
    from kanban.trigger import resolve_box_binding
    from runtime.persistence import ContentAddressedStore
    from runtime.service import RuntimeService

    return RuntimeService(
        clean_db, resolve_box_binding, ContentAddressedStore(tmp_path / "cas")
    )


def _direct_order(service, biz_id: str, sample_id: str = "s_001"):
    from kanban.trigger import trigger_task_direct

    return trigger_task_direct(
        biz_source="human",
        biz_type="sample_batch",
        biz_id=biz_id,
        task_type="sample_job",
        task_name=f"任务 {biz_id}",
        task_content="看板 HTTP 测试",
        box_id="sample_box",
        box_task="handle_sample_request",
        payload={"sample_id": sample_id, "kind": "generic"},
        execute=True,
        service=service,
    )


def _unnotified_runner():
    from runtime.execution.runner import HandlerRunner
    from tests.fixtures.sample_box.runner import SAMPLE_HANDLERS

    def _notify(input_data):
        return {
            "sample_id": input_data.get("sample_id", "unknown"),
            "sample_state": input_data.get("sample_state", "resolved"),
            "notified": False,
            "steps": list(input_data.get("steps", [])) + ["notify"],
        }

    return HandlerRunner(
        {**SAMPLE_HANDLERS, "sample_notify": _notify}, owner="sample_box"
    )


@pytest.fixture
def pg_server_url(pg_service, tmp_path: Path, monkeypatch):
    """PG 只读接口的临时 server：夹具盒跑出 2 条 accepted 履约"""
    _direct_order(pg_service, "NET-1", "s_001")
    _direct_order(pg_service, "NET-2", "s_002")
    monkeypatch.setattr(
        KanbanRequestHandler, "runtime_service", pg_service, raising=False
    )
    port = _find_free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), KanbanRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.1)
    yield f"http://127.0.0.1:{port}", pg_service
    server.shutdown()
    server.server_close()


# ============================================================
# 看板载荷（build_dashboard）
# ============================================================


@requires_pg
class TestDashboardData:
    def test_returns_expected_keys(self, pg_service):
        data = build_dashboard(_read_model(pg_service))
        assert set(data.keys()) == {
            "box_filter",
            # task_filter：选中的活儿（没有就是 None）。
            "task_filter",
            # tasks：左栏那栏「活儿」的数据源。中间那栏是场（盒子），
            # 左栏是活儿（哪件需求在飞、牵过哪些盒子）。
            "tasks",
            "boxes",
            "box_stats",
            "status_counts",
            "acceptance_counts",
            "metrics",
            "excluded_skeleton_boxes",
            "recent",
            "exceptions",
            # op_trails：每只盒子最近一次履约的 op 执行顺序。
            "op_trails",
        }

    def test_box_filter_applied(self, pg_service):
        mod_def = get_sample_def()
        _direct_order(pg_service, "FLT-1", "s_1")
        _direct_order(pg_service, "FLT-2", "s_2")
        read_model = _read_model(pg_service)

        # 无 filter：名单是注册表，运行记录只影响计数。
        data = build_dashboard(read_model)
        assert data["metrics"]["total"] == 2
        assert data["boxes"] == _registry_roster()
        # 过滤已注册盒子
        data_mod = build_dashboard(read_model, box_filter=mod_def.id)
        assert data_mod["metrics"]["total"] == 2
        assert data_mod["box_filter"] == mod_def.id
        assert data_mod["boxes"] == [mod_def.id]
        # 过滤未注册盒子：空
        data_inv = build_dashboard(read_model, box_filter="legacy_unregistered_box")
        assert data_inv["metrics"]["total"] == 0
        assert data_inv["boxes"] == []
        assert data_inv["recent"] == []

    def test_box_stats_per_box(self, pg_service, monkeypatch):
        """box_stats 只含已注册盒子的聚合数据（未注册盒子隐藏）"""
        from kanban import trigger as trigger_mod
        from tests.fixtures.sample_box.runner import RUNNER

        mod_def = get_sample_def()
        _direct_order(pg_service, "STAT-OK", "s_1")
        monkeypatch.setitem(
            trigger_mod.RUNNER_REGISTRY, "sample_box", _unnotified_runner()
        )
        try:
            _direct_order(pg_service, "STAT-REJ", "s_2")
        finally:
            monkeypatch.setitem(trigger_mod.RUNNER_REGISTRY, "sample_box", RUNNER)

        stats = build_dashboard(_read_model(pg_service))["box_stats"]
        # 所有注册盒子都在，哪怕只有 1 只跑过——「没跑过」读成 0 次运行，
        # 不是读成不存在。未注册的盒子不在名单里。
        assert [s["box_id"] for s in stats] == _registry_roster()
        assert all(s["total"] == 0 for s in stats if s["box_id"] != mod_def.id), (
            "没跑过的盒子也该有统计条目，只是计数为 0"
        )

        mod_stat = next(s for s in stats if s["box_id"] == mod_def.id)
        assert mod_stat["box_id"] == mod_def.id
        assert mod_stat["total"] == 2
        assert mod_stat["accepted"] == 1
        assert mod_stat["rejected"] == 1
        assert mod_stat["acceptance_rate"] == "50.0%"

    def test_task_entries_in_dashboard_data(self, pg_service):
        """看板 box_stats 带 task 入口（task_type + 示例 payload）"""
        _direct_order(pg_service, "ENTRY-1", "s_1")

        stats = build_dashboard(
            _read_model(pg_service), box_filter="sample_box"
        )["box_stats"]
        entries = stats[0]["task_entries"]
        assert len(entries) == 1
        assert entries[0]["task_type"] == "handle_sample_request"
        # 示例 payload 符合 task_schema 顶层字段
        assert set(entries[0]["sample_payload"]) >= {"sample_id", "kind"}
        # 内部工位图：beeline 全部 op 按声明顺序
        assert entries[0]["beeline_ops"] == [
            "sample_classify",
            "sample_resolve",
            "sample_notify",
            "sample_escalate",
        ]


# ============================================================
# HTTP server 端到端
# ============================================================


class TestKanbanServer:
    def test_serves_built_console_and_assets(self, server_url, tmp_path):
        url = server_url
        dist = tmp_path / "dist"
        assets = dist / "console-assets"
        assets.mkdir(parents=True)
        index = '<script type="module" src="/console-assets/app.js"></script>'
        (dist / "index.html").write_text(index, encoding="utf-8")
        (assets / "app.js").write_text("export {}", encoding="utf-8")
        (assets / "app.css").write_text("body {}", encoding="utf-8")
        (dist / "outside.js").write_text("private", encoding="utf-8")
        for path, mime, expected in [
            ("/", "text/html", index),
            ("/index.html", "text/html", index),
            ("/console-assets/app.js", "text/javascript", "export {}"),
            ("/console-assets/app.css", "text/css", "body {}"),
        ]:
            conn = HTTPConnection(url.removeprefix("http://"))
            conn.request("GET", path)
            resp = conn.getresponse()
            assert resp.status == 200
            assert resp.headers.get_content_type() == mime
            assert resp.read().decode() == expected
            conn.close()
        for path in ("/console-assets/../outside.js", "/console-assets/missing.js",
                     "/vendor/three.module.js", "/vendor/beebox3d.js"):
            conn = HTTPConnection(url.removeprefix("http://"))
            conn.request("GET", path)
            assert conn.getresponse().status == 404
            conn.close()

    @requires_pg
    def test_api_data_full(self, pg_server_url: tuple[str, object]):
        url, _ = pg_server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/api/data")
        resp = conn.getresponse()
        assert resp.status == 200
        data = json.loads(resp.read())
        assert data["metrics"]["total"] == 2
        # **名单是注册表，不是运行记录**：注册盒子全在，哪怕只有 1 只跑过。
        assert data["boxes"] == _registry_roster()
        assert data["box_filter"] is None
        conn.close()

    @requires_pg
    def test_api_data_box_filter(self, pg_server_url: tuple[str, object]):
        url, _ = pg_server_url
        mod_box_id = get_sample_def().id
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", f"/api/data?box={mod_box_id}")
        resp = conn.getresponse()
        assert resp.status == 200
        data = json.loads(resp.read())
        assert data["box_filter"] == mod_box_id
        assert data["metrics"]["total"] == 2
        # 所有 recent 的 box_id 必须匹配
        for r in data["recent"]:
            assert r["box_id"] == mod_box_id
        conn.close()

    @requires_pg
    def test_api_data_unregistered_box_hidden(
        self, pg_server_url: tuple[str, object], monkeypatch
    ):
        """未注册盒子即使有历史记录也不显示"""
        from kanban import trigger as trigger_mod

        url, _ = pg_server_url
        monkeypatch.delitem(trigger_mod.BOX_REGISTRY, "sample_box")
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/api/data?box=sample_box")
        resp = conn.getresponse()
        assert resp.status == 200
        data = json.loads(resp.read())
        assert data["metrics"]["total"] == 0
        assert data["boxes"] == []
        assert data["recent"] == []
        conn.close()

    @requires_pg
    def test_api_data_unknown_box(self, pg_server_url: tuple[str, object]):
        url, _ = pg_server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/api/data?box=nonexistent_box")
        resp = conn.getresponse()
        assert resp.status == 200
        data = json.loads(resp.read())
        # 空结果
        assert data["metrics"]["total"] == 0
        assert data["recent"] == []
        conn.close()

    def test_404_for_unknown_path(self, server_url: str):
        conn = HTTPConnection(server_url.replace("http://", ""))
        conn.request("GET", "/notfound")
        resp = conn.getresponse()
        assert resp.status == 404
        conn.close()

    def test_llm_error_keeps_the_actual_cause(self):
        """降级原因要能读：traceback 头部全是路径，答案在最后一两行。"""
        from runtime.support.llm import _readable_error

        tb = (
            "Traceback (most recent call last):\n"
            '  File "/venv/lib/httpx/_transports/default.py", line 101, in map_httpcore_exceptions\n'
            "    yield\n"
            "httpx.ReadTimeout: timed out\n"
        )
        out = _readable_error(tb)
        assert "httpx.ReadTimeout: timed out" in out
        assert "default.py" not in out          # 堆栈路径不该出现在原因里
        assert "Traceback (most recent call last)" not in out

        # 已经够短的就原样保留，别加省略号
        assert _readable_error("401 Unauthorized") == "401 Unauthorized"
        # 空输入不炸
        assert _readable_error("   \n  ") == ""

    @requires_pg
    def test_box_context_exposes_box_level_facts(self, pg_server_url: tuple[str, object]):
        """盒子上下文是四栏共同依赖的底座——不是第五个先后步骤。
        它只讲这只盒子自己的事实，不含与其他盒子的固定依赖。"""
        url, _ = pg_server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/api/data?box=sample_box")
        resp = conn.getresponse()
        assert resp.status == 200
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        ctx = body["box_stats"][0]["box_context"]
        assert ctx["self_name"] == "Sample Fixture Box"
        # 盒子之间不声明固定依赖（流转由任务的 task_item 图决定）→ 这些键都不该出现
        for key in ("fed_by", "handoffs", "archive", "feeds_into", "feedback_into"):
            assert key not in ctx
        assert ctx["consumes"][0]["task_type"] == "handle_sample_request"
        assert ctx["produces"]["type"] == "sample_resolved"
        assert "sample_id" in ctx["produces"]["fields"]
        # 判据不进上下文：声明值和实测值都归 ACCEPTANCE 栏
        assert "acceptance" not in ctx


# ============================================================
# 旧 JSONL 路径的接口已删除
# ============================================================


class TestRemovedLegacyRoutes:
    """旧路径的路由删干净了：POST 到它们一律 404，不静默接住"""

    @pytest.mark.parametrize(
        "path",
        [
            "/api/trigger",
            "/api/structure",
            "/api/runs/whatever/decision",
        ],
    )
    def test_legacy_post_route_is_gone(self, server_url: str, path: str):
        conn = HTTPConnection(server_url.replace("http://", ""))
        conn.request(
            "POST",
            path,
            body=json.dumps(
                {"box_id": "sample_box", "text": "一句话"}
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 404, path


class TestTheRosterComesFromTheRegistry:
    """看板列哪些盒子，由注册表说了算，不由运行记录说了算"""

    @requires_pg
    def test_an_empty_store_still_lists_every_registered_box(
        self, pg_service, sample_box_registered
    ):
        """刚开箱、一条都没跑过的看板，该是「注册盒子都在 · 0 次运行」"""
        from kanban.trigger import BOX_REGISTRY, registered_box_ids

        data = build_dashboard(_read_model(pg_service))
        assert set(data["boxes"]) == set(BOX_REGISTRY), (
            "空库下看板列不出全部注册盒子——"
            "读者会以为这些盒子不存在，而不是没跑过"
        )
        assert len(data["box_stats"]) == len(BOX_REGISTRY)
        assert all(s["total"] == 0 for s in data["box_stats"]), (
            "没跑过的盒子计数应为 0，不是缺条目"
        )
        # 退役的样例盒不进名单（它已经删掉了，更不该出现）
        assert "order_exception_box" not in data["boxes"]
        assert "order_exception_box" not in registered_box_ids()

    @requires_pg
    def test_the_roster_is_sorted_by_box_id(self, pg_service):
        """名册顺序稳定：一律按 box_id 排"""
        from kanban.trigger import registered_box_ids

        data = build_dashboard(_read_model(pg_service))
        assert data["boxes"] == sorted(registered_box_ids())


class TestABoxIsAQueryableUnit:
    """盒子作为独立 API 单元：能调、能读回产出"""

    @requires_pg
    def test_the_produced_artifact_survives_the_response(self, pg_service):
        """产出必须落盘——不然「引用一次产出」根本无从谈起"""
        result = _direct_order(pg_service, "ART-SURVIVE", "s_001")
        rec = _read_model(pg_service).get_order_record(result["order"]["order_id"])
        assert rec["artifact"]["sample_id"] == "s_001", f"产出没落盘：{rec}"
        assert rec["artifact"]["sample_state"] == "resolved"
        assert rec["artifact"]["notified"] is True
        assert rec["artifact_truncated"] is False

    def _pg_api(self, monkeypatch, service):
        monkeypatch.setattr(
            KanbanRequestHandler, "runtime_service", service, raising=False
        )
        port = _find_free_port()
        server = ThreadingHTTPServer(("127.0.0.1", port), KanbanRequestHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server

    @staticmethod
    def _get_from(server, path: str):
        host, port = server.server_address
        conn = HTTPConnection(host, port, timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = json.loads(resp.read() or b"{}")
        conn.close()
        return resp.status, body

    @requires_pg
    def test_the_artifacts_endpoint_answers_what_the_box_produced(
        self, pg_service, monkeypatch
    ):
        from kanban import trigger as trigger_mod
        from tests.fixtures.sample_box.runner import RUNNER

        _direct_order(pg_service, "ART-ACC", "s_1")
        time.sleep(0.01)
        monkeypatch.setitem(
            trigger_mod.RUNNER_REGISTRY, "sample_box", _unnotified_runner()
        )
        try:
            _direct_order(pg_service, "ART-REJ", "s_2")
        finally:
            monkeypatch.setitem(trigger_mod.RUNNER_REGISTRY, "sample_box", RUNNER)

        box = get_sample_def()
        server = self._pg_api(monkeypatch, pg_service)
        try:
            status, body = self._get_from(
                server, f"/api/boxes/{box.id}/artifacts"
            )
            assert status == 200, body
            assert body["result_schema"] == box.result.result_schema
            assert body["count"] == 2
            # rejected 的产出照样读得到：判它不通过和读它产出了什么，是两件事
            assert [a["acceptance_status"] for a in body["artifacts"]] == [
                "rejected", "accepted",
            ], body["artifacts"]
            for a in body["artifacts"]:
                assert a["order_id"], "产出必须可追溯到某一次履约"
        finally:
            server.shutdown()
            server.server_close()

    @requires_pg
    def test_order_report_is_retrievable_by_id(self, pg_service, monkeypatch):
        result = _direct_order(pg_service, "ORDER-1", "s_001")
        order_id = str(result["order"]["order_id"])
        server = self._pg_api(monkeypatch, pg_service)
        try:
            status, body = self._get_from(server, f"/api/orders/{order_id}/report")
            assert status == 200, body
            assert body["order_id"] == order_id
            assert body["artifact"]["sample_id"] == "s_001"

            status, _ = self._get_from(server, "/api/orders/does-not-exist/report")
            assert status == 404, "不存在的履约单必须返回 404"

            # 用有效单号验证旧路由已下线，防止查无此单的 404 掩盖问题。
            conn = HTTPConnection(*server.server_address, timeout=10)
            try:
                conn.request("GET", f"/api/runs/{order_id}")
                assert conn.getresponse().status == 404
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()

    @requires_pg
    def test_the_artifacts_route_does_not_swallow_the_single_box_route(
        self, pg_service, monkeypatch
    ):
        """/api/boxes/{id} 和 /api/boxes/{id}/artifacts 两条路由都得活着"""
        server = self._pg_api(monkeypatch, pg_service)
        try:
            assert self._get_from(server, "/api/boxes/sample_box")[0] == 200
            assert self._get_from(
                server, "/api/boxes/sample_box/artifacts"
            )[0] == 200
            assert self._get_from(
                server, "/api/boxes/no_such_box/artifacts"
            )[0] == 404
        finally:
            server.shutdown()
            server.server_close()

    def test_limit_is_clamped_so_a_query_cannot_drain_the_store(self):
        """`limit` 要夹在 [1, 200]"""
        assert _int_param({}, "limit", 20) == 20
        assert _int_param({"limit": ["5"]}, "limit", 20) == 5
        # 坏参数退回默认值，而不是抛异常变成 500
        assert _int_param({"limit": ["abc"]}, "limit", 20) == 20
        assert _int_param({"limit": [""]}, "limit", 20) == 20
        # 上下界都要夹
        assert _int_param({"limit": ["0"]}, "limit", 20, maximum=200) == 1
        assert _int_param({"limit": ["-5"]}, "limit", 20, maximum=200) == 1
        assert _int_param({"limit": ["999999"]}, "limit", 20, maximum=200) == 200

    @requires_pg
    def test_the_artifacts_route_honours_the_limit(
        self, pg_service, monkeypatch
    ):
        """接口本身也要真的按 limit 截断——夹取在两层都得成立"""
        for i in range(5):
            _direct_order(pg_service, f"LIM-{i}", f"s_{i}")
        box = get_sample_def()
        server = self._pg_api(monkeypatch, pg_service)
        try:
            _, body = self._get_from(
                server, f"/api/boxes/{box.id}/artifacts?limit=2"
            )
            assert body["count"] == 2, body["count"]
            _, body = self._get_from(
                server, f"/api/boxes/{box.id}/artifacts?limit=999999"
            )
            assert body["count"] == 5, "条数本来就少于上限，不该被截"
        finally:
            server.shutdown()
            server.server_close()

    def test_the_manifest_declares_what_the_http_layer_actually_accepts(
        self, sample_box_registered
    ):
        """manifest 里的能力声明不能和 HTTP 层脱节

        `accepts_free_text` 声明的「这只盒子能不能直接吃一段自然语言」——
        夹具盒的 schema 有两个必填标量字段、没有声明 accepts_free_text →
        manifest 必须如实说 False / text，且 write 结论标注为 trigger_only。
        """
        m = box_manifest("sample_box")
        assert m["tasks"][0]["accepts_free_text"] is False, (
            "不吃自然语言的盒子不能在 manifest 里声称能吃"
        )
        assert m["tasks"][0]["payload_kind"] == "text"
        assert m["tasks"][0]["write_mode"] == "trigger_only", (
            "write 没有「只存不跑」的实现，必须如实标注而不是留白"
        )

    def test_the_http_layer_knows_no_single_box_output_field(self):
        """HTTP 层不许出现某一只盒子的产出字段名"""
        src = inspect.getsource(sys.modules[KanbanRequestHandler.__module__])
        body = "\n".join(
            ln.split("#", 1)[0] for ln in src.splitlines()
        )
        assert "requirement_count" not in body, (
            "HTTP 层硬编码了某只盒子的产出字段——产出是盒子自己的契约"
        )
