"""tests.test_web_kanban - Kanban Web HTTP server + JSON API

覆盖范围：
- HTTP / 返回 HTML
- HTTP /api/data 返回完整 JSON（boxes / status / acceptance / metrics / recent / exceptions）
- HTTP /api/data?box=xxx 按 box 过滤
- HTTP /notfound 返回 404

旧 WMS 盒子已删：端到端驱动统一改用 `tests/fixtures/sample_box` 夹具盒
（通过 `sample_box_registered` 夹具临时登记进注册表）。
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

from kanban.trigger import box_manifest
from kanban.web import (
    KanbanRequestHandler,
    _int_param,
    dashboard_data,
)
from runtime.store import TaskRunStore
from runtime import create_task_run, BeelineExecutor
from tests.fixtures.sample_box import get_definition as get_sample_def
from tests.fixtures.sample_box.beeline import get_beeline as get_sample_beeline
from tests.fixtures.sample_box.runner import RUNNER as SAMPLE_RUNNER


def _registry_roster() -> list[str]:
    """看板名册 = 注册表按业务流向排出来的那一串（**从注册表推**，不手抄）"""
    from kanban.trigger import order_boxes_by_flow, registered_box_ids

    return order_boxes_by_flow(registered_box_ids())


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _append_run(store: TaskRunStore, *, acceptance: str, sample_id: str = "s_001"):
    """往 store 里灌一条夹具盒的运行记录（形状按夹具盒 beeline 跑出来）"""
    inv_def = get_sample_def()
    inv_beeline = get_sample_beeline()
    tr = create_task_run(
        "o", "i", inv_def.result.result_schema, f"{inv_def.id}@v{inv_def.version}",
        inv_beeline.id, inv_beeline.version, "rt", "in",
    )
    BeelineExecutor(SAMPLE_RUNNER).execute(tr, inv_beeline, {"sample_id": sample_id})
    store.append(tr, box_id=inv_def.id, acceptance_status=acceptance)
    return tr


def _append_unregistered_run(store: TaskRunStore, box_id: str, acceptance: str = "accepted"):
    inv_def = get_sample_def()
    inv_beeline = get_sample_beeline()
    tr = create_task_run(
        "o", "i", inv_def.result.result_schema, "unregistered@v1",
        inv_beeline.id, inv_beeline.version, "rt", "in",
    )
    store.append(tr, box_id=box_id, acceptance_status=acceptance)
    return tr


def _escalating_runner():
    """夹具盒的「升级」变体：resolve 直接给出 escalated → 验收不通过 → 等人判"""
    from runtime.runner import HandlerRunner
    from tests.fixtures.sample_box.runner import SAMPLE_HANDLERS

    def _resolve_escalated(input_data):
        return {
            "sample_id": input_data.get("sample_id", "unknown"),
            "sample_state": "escalated",
            "notified": False,
            "steps": ["resolve"],
        }

    return HandlerRunner(
        {**SAMPLE_HANDLERS, "sample_resolve": _resolve_escalated}, owner="sample_box"
    )


@pytest.fixture
def server_url(tmp_path: Path, monkeypatch, sample_box_registered):
    """启动一个临时 Kanban server，返回 base url"""
    # Each server starts without a Vite build, independent of the developer's checkout.
    monkeypatch.setattr("kanban.web.CONSOLE_DIR", tmp_path / "dist")
    store = TaskRunStore(path=tmp_path / "task_runs.jsonl")

    # 1 条已注册夹具盒记录（accepted）+ 2 条未注册盒子的历史记录（应被隐藏）
    _append_run(store, acceptance="accepted")
    _append_run(store, acceptance="accepted")
    _append_unregistered_run(store, "legacy_unregistered_box", "accepted")

    # 起 server
    port = _find_free_port()
    KanbanRequestHandler.store = store
    server = ThreadingHTTPServer(("127.0.0.1", port), KanbanRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.1)

    yield f"http://127.0.0.1:{port}", store

    server.shutdown()
    server.server_close()


# ============================================================
# dashboard_data 函数测试
# ============================================================


class TestDashboardData:
    def test_returns_expected_keys(self, tmp_path: Path):
        store = TaskRunStore(path=tmp_path / "x.jsonl")
        data = dashboard_data(store)
        assert set(data.keys()) == {
            "box_filter",
            # task_filter：选中的活儿（没有就是 None）。
            "task_filter",
            # tasks：左栏那栏「活儿」的数据源。中间那栏是场（盒子+接线），
            # 左栏是活儿（哪件需求在飞、牵过哪些盒子）。
            "tasks",
            "boxes",
            "box_stats",
            "fulfillment_scopes",
            # fulfillment_scope_names：协作边界**给人看的名字**（id → display_name）。
            "fulfillment_scope_names",
            # scope_layouts 不是 fulfillment_scope_layouts：键是**范围**，除了每个协作边界
            # 还带一条「全部范围」。
            "scope_layouts",
            "status_counts",
            "acceptance_counts",
            "metrics",
            "excluded_skeleton_boxes",
            "recent",
            "exceptions",
            # op_trails：每只盒子最近一次履约的 op 执行顺序。
            "op_trails",
        }

    def test_the_all_domains_scope_is_in_the_layout_table(self, tmp_path: Path):
        """「全部范围」必须有一份诚实的布局，而不是让前端自行猜测"""
        from kanban.trigger import ALL_SCOPES

        store = TaskRunStore(path=tmp_path / "x.jsonl")
        lays = dashboard_data(store)["scope_layouts"]
        assert ALL_SCOPES in lays, (
            "scope_layouts 里没有「全部范围」这一条——"
            "前端会退回按协作边界隐式决定视图，两个轴又焊回去了"
        )
        assert set(lays) == {ALL_SCOPES, *lays.keys()} | set(
            dashboard_data(store)["fulfillment_scopes"]
        ), "scope_layouts 的键应恰好是「全部范围」+ 每个协作边界"

    def test_a_cross_domain_scope_never_becomes_a_ring(self, tmp_path: Path):
        """跨边界范围一律不出环——而且不能只靠「碰巧推不出来」

        看板一旦把跨边界范围画成环，就是在替业务声明一条没人声明过的拓扑。
        """
        from kanban.trigger import ALL_SCOPES

        store = TaskRunStore(path=tmp_path / "x.jsonl")
        lay = dashboard_data(store)["scope_layouts"][ALL_SCOPES]
        assert lay["layout"] == "flat", (
            "跨边界范围被画成了环——那等于替业务声明了一个不存在的拓扑"
        )
        assert lay["center"] is None, "退回平铺就不要再报中心"
        assert lay["reason"], "退回平铺必须说清为什么"
        assert lay["handoffs"] == [] and lay["feeds_center"] == [] and lay["feedback"] == [], (
            "跨边界范围不该画出任何边——边是接线的事实，跨边界的边没人声明过"
        )

    def test_box_filter_applied(self, tmp_path: Path, sample_box_registered):
        store = TaskRunStore(path=tmp_path / "x.jsonl")
        mod_def = get_sample_def()

        # 1 条已注册夹具盒记录 + 2 条未注册盒子的记录
        _append_run(store, acceptance="accepted")
        for _ in range(2):
            _append_unregistered_run(store, "legacy_unregistered_box", "rejected")

        # 无 filter：未注册盒子的记录被隐藏，只剩 1 条夹具盒。
        # 名单是注册表，运行记录只影响计数。
        data = dashboard_data(store)
        assert data["metrics"]["total"] == 1
        assert data["boxes"] == _registry_roster()
        # 过滤已注册盒子
        data_mod = dashboard_data(store, box_filter=mod_def.id)
        assert data_mod["metrics"]["total"] == 1
        assert data_mod["box_filter"] == mod_def.id
        assert data_mod["boxes"] == [mod_def.id]
        # 过滤未注册盒子：空
        data_inv = dashboard_data(store, box_filter="legacy_unregistered_box")
        assert data_inv["metrics"]["total"] == 0
        assert data_inv["boxes"] == []

    def test_box_stats_per_box(self, tmp_path: Path, sample_box_registered):
        """box_stats 只含已注册盒子的聚合数据（未注册盒子隐藏）"""
        store = TaskRunStore(path=tmp_path / "x.jsonl")
        mod_def = get_sample_def()

        # 1 条未注册盒子的记录（应被隐藏）
        _append_unregistered_run(store, "legacy_unregistered_box", "accepted")
        # 1 条已注册夹具盒记录（rejected）
        _append_run(store, acceptance="rejected")

        stats = dashboard_data(store)["box_stats"]
        # 所有注册盒子都在，哪怕只有 1 只跑过——「没跑过」读成 0 次运行，
        # 不是读成不存在。未注册的盒子不在名单里。
        assert [s["box_id"] for s in stats] == _registry_roster()
        assert all(s["total"] == 0 for s in stats if s["box_id"] != mod_def.id), (
            "没跑过的盒子也该有统计条目，只是计数为 0"
        )

        mod_stat = next(s for s in stats if s["box_id"] == mod_def.id)
        assert mod_stat["box_id"] == mod_def.id
        assert mod_stat["total"] == 1
        assert mod_stat["accepted"] == 0
        assert mod_stat["rejected"] == 1
        assert mod_stat["acceptance_rate"] == "0.0%"


# ============================================================
# HTTP server 端到端
# ============================================================


class TestKanbanServer:
    def test_serves_built_console_and_assets(self, server_url, tmp_path):
        url, _ = server_url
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

    def test_api_data_full(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/api/data")
        resp = conn.getresponse()
        assert resp.status == 200
        data = json.loads(resp.read())
        # 只展示已注册盒子：未注册盒子的 1 条历史记录被隐藏，只剩夹具盒的 2 条
        assert data["metrics"]["total"] == 2
        # **名单是注册表，不是运行记录**：注册盒子全在，哪怕只有 1 只跑过。
        assert data["boxes"] == _registry_roster()
        assert data["box_filter"] is None
        conn.close()

    def test_api_data_box_filter(self, server_url: tuple[str, TaskRunStore]):
        url, store = server_url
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

    def test_api_data_unregistered_box_hidden(self, server_url: tuple[str, TaskRunStore]):
        """未注册盒子即使有历史记录也不显示"""
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/api/data?box=not_a_registered_box")
        resp = conn.getresponse()
        assert resp.status == 200
        data = json.loads(resp.read())
        assert data["metrics"]["total"] == 0
        assert data["boxes"] == []
        assert data["recent"] == []
        conn.close()

    def test_api_data_unknown_box(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/api/data?box=nonexistent_box")
        resp = conn.getresponse()
        assert resp.status == 200
        data = json.loads(resp.read())
        # 空结果
        assert data["metrics"]["total"] == 0
        assert data["recent"] == []
        conn.close()

    def test_404_for_unknown_path(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/notfound")
        resp = conn.getresponse()
        assert resp.status == 404
        conn.close()

    def test_llm_error_keeps_the_actual_cause(self):
        """降级原因要能读：traceback 头部全是路径，答案在最后一两行。"""
        from runtime.llm import _readable_error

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

    def test_box_context_exposes_box_level_facts(self, server_url: tuple[str, TaskRunStore]):
        """盒子上下文是四栏共同依赖的底座——不是第五个先后步骤。
        接线从**协作边界声明**反推；夹具盒不属于任何协作边界 → 四个邻居栏都是空的。"""
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/api/data?box=sample_box")
        body = json.loads(conn.getresponse().read().decode("utf-8"))
        conn.close()
        ctx = body["box_stats"][0]["box_context"]
        assert ctx["self_name"] == "Sample Fixture Box"
        # 夹具盒没有协作边界声明 → 上游 / 交接 / 归档都是空的（不是伪造的关系）
        assert ctx["fed_by"] == []
        assert ctx["handoffs"] == []
        assert ctx["archive"] == []
        # 退休的两个键不许再出现
        assert "feeds_into" not in ctx
        assert "feedback_into" not in ctx
        assert ctx["consumes"][0]["task_type"] == "handle_sample_request"
        assert ctx["produces"]["type"] == "sample_resolved"
        assert "sample_id" in ctx["produces"]["fields"]
        # 判据不进上下文：声明值和实测值都归 ACCEPTANCE 栏
        assert "acceptance" not in ctx


# ============================================================
# POST /api/trigger（task 投料口）
# ============================================================


class TestTriggerApi:
    def _post(self, url: str, body: dict | None, raw: bytes | None = None):
        conn = HTTPConnection(url.replace("http://", ""))
        payload = raw if raw is not None else json.dumps(body).encode("utf-8")
        conn.request(
            "POST", "/api/trigger", body=payload,
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        data = json.loads(resp.read())
        conn.close()
        return resp.status, data

    def test_trigger_sample_box_accepted(self, server_url: tuple[str, TaskRunStore]):
        """有效触发：夹具盒走完整履约链 → completed + accepted，并落盘"""
        url, store = server_url
        before = len(store._cache)
        status, data = self._post(url, {
            "box_id": "sample_box",
            "task_type": "handle_sample_request",
            "payload": {"sample_id": "req_api_1", "kind": "generic"},
        })
        assert status == 200
        assert data["status"] == "completed"
        assert data["acceptance_status"] == "accepted"
        assert data["result"]["sample_id"] == "req_api_1"
        # 真实执行轨迹：3 个 op 按顺序全部 completed
        assert [s["op_id"] for s in data["op_trace"]] == [
            "sample_classify",
            "sample_resolve",
            "sample_notify",
        ]
        assert all(s["status"] == "completed" for s in data["op_trace"])
        # 已追加到 store
        assert len(store._cache) == before + 1
        assert store._cache[-1]["task_run_id"] == data["task_run_id"]
        assert store._cache[-1]["acceptance_status"] == "accepted"

    def test_trigger_rejected_flow(
        self, server_url: tuple[str, TaskRunStore], monkeypatch
    ):
        """履约跑完了但验收没过 → **停在等判定** + 验收层 rejected

        夹具盒的例外写的是 `action="escalate"` + 插件规则
        「sample_state == escalated → 交给人」：所以停在 `waiting_external`，等人给判定。
        """
        from kanban import trigger as trigger_mod

        monkeypatch.setitem(trigger_mod.RUNNER_REGISTRY, "sample_box", _escalating_runner())
        url, _ = server_url
        status, data = self._post(url, {
            "box_id": "sample_box",
            "task_type": "handle_sample_request",
            "payload": {"sample_id": "req_api_2", "kind": "generic"},
        })
        assert status == 200
        assert data["status"] == "waiting_external", data["status"]
        assert data["acceptance_status"] == "rejected"
        # 等的是谁、等什么——只有状态没有内容，读者不知道该干什么
        assert data["pending_external"]["kind"] == "acceptance_decision"
        # 决策可追溯（设计文档 §3.4.7）
        assert data["policy_decision"]["decision"] == "human_review"

    def test_removed_box_not_triggerable(self, server_url: tuple[str, TaskRunStore]):
        """未注册 = trigger 拒收"""
        url, _ = server_url
        status, data = self._post(url, {
            "box_id": "not_a_registered_box",
            "task_type": "handle_sample_request",
            "payload": {},
        })
        assert status == 400
        assert "not_a_registered_box" in data["error"]

    def test_unknown_box_400(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        status, data = self._post(url, {
            "box_id": "ghost_box", "task_type": "x", "payload": {},
        })
        assert status == 400
        assert "ghost_box" in data["error"]

    def test_unknown_task_type_400(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        status, data = self._post(url, {
            "box_id": "sample_box",
            "task_type": "handle_unknown_task",
            "payload": {},
        })
        assert status == 400
        assert "handle_unknown_task" in data["error"]

    def test_invalid_json_400(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        status, data = self._post(url, None, raw=b"{not json")
        assert status == 400
        assert "error" in data

    def test_missing_fields_400(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        status, data = self._post(url, {"box_id": "sample_box"})
        assert status == 400
        assert "error" in data

    def test_task_entries_in_dashboard_data(
        self, tmp_path: Path, sample_box_registered
    ):
        """dashboard_data 的 box_stats 带 task 入口（task_type + 示例 payload）"""
        store = TaskRunStore(path=tmp_path / "x.jsonl")
        _append_run(store, acceptance="accepted")

        stats = dashboard_data(store, box_filter=sample_box_registered)["box_stats"]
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
# POST /api/runs/{id}/decision（人在等判定时的回答口子）
# ============================================================


class TestDecisionApi:
    """「停在等判定」的履约，得有一个**能回答**的口子"""

    def _post_decision(self, url: str, run_id: str, body: dict):
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request(
            "POST", f"/api/runs/{run_id}/decision",
            body=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        data = json.loads(resp.read())
        conn.close()
        return resp.status, data

    def _waiting_run(self, store: TaskRunStore):
        """造一条**停在等判定**的履约（带「在等什么」）"""
        from runtime.models import TaskRunStatus

        tr = create_task_run(
            "pm", "i", "schema", "rel", "b", 1, "rt", "in",
        )
        tr.transition_to(TaskRunStatus.RUNNING, reason="x")
        tr.transition_to(TaskRunStatus.COMPLETED, reason="x")
        tr.transition_to(TaskRunStatus.WAITING_EXTERNAL, reason="等人判")
        tr.pending_external = {
            "kind": "acceptance_decision",
            "question": "这次交付要不要放行？",
            "failed_rules": [{"metric": "review_coverage", "actual": False}],
            "decidable_by": "human",
        }
        store.append(
            tr, box_id="sample_box", acceptance_status="rejected",
            acceptance_detail=[{
                "metric": "review_coverage", "outcome": "failed", "passed": False,
            }],
        )
        return tr

    def test_a_person_can_release_a_waiting_run(
        self, server_url: tuple[str, TaskRunStore],
    ):
        """放行 → 这次履约接回去（不再是永远停着）"""
        url, store = server_url
        run = self._waiting_run(store)
        status, data = self._post_decision(
            url, run.identity.task_run_id,
            {"decision": "approve", "note": "人看过，同意"},
        )
        assert status == 200
        assert data["status"] == "completed"
        assert data["acceptance_status"] == "accepted"

    def test_the_release_leaves_a_trace(
        self, server_url: tuple[str, TaskRunStore],
    ):
        """**放行要留痕**：放行了哪条没过、谁放的、为什么"""
        url, store = server_url
        run = self._waiting_run(store)
        _status, data = self._post_decision(
            url, run.identity.task_run_id,
            {"decision": "approve", "note": "人看过，同意"},
        )
        decision = data["human_decision"]
        assert decision["decision"] == "approve"
        assert decision["note"] == "人看过，同意"
        assert "review_coverage" in decision["overridden_rules"]

    def test_the_record_still_shows_the_failed_rule(
        self, server_url: tuple[str, TaskRunStore],
    ):
        """没过的那条判据**不许被抹掉**——历史记录里也要看得见"""
        url, store = server_url
        run = self._waiting_run(store)
        self._post_decision(
            url, run.identity.task_run_id, {"decision": "approve", "note": "行"},
        )
        record = store.get_run(run.identity.task_run_id)
        assert record["status"] == "completed"
        assert any(
            row.get("metric") == "review_coverage"
            and row.get("outcome") == "failed"
            for row in record["acceptance_detail"]
        ), "放行把没过的判据抹了"

    def test_refusing_keeps_the_run_rejected(
        self, server_url: tuple[str, TaskRunStore],
    ):
        url, store = server_url
        run = self._waiting_run(store)
        status, data = self._post_decision(
            url, run.identity.task_run_id, {"decision": "reject", "note": "不行"},
        )
        assert status == 200
        assert data["status"] == "rejected"

    def test_a_run_that_is_not_waiting_cannot_be_answered(
        self, server_url: tuple[str, TaskRunStore],
    ):
        """**别的状态不许接回去**——否则就是随便改历史"""
        url, store = server_url
        tr = create_task_run("pm", "i", "schema", "rel", "b", 1, "rt", "in")
        store.append(tr, box_id="sample_box", acceptance_status="accepted")
        status, data = self._post_decision(
            url, tr.identity.task_run_id, {"decision": "approve", "note": ""},
        )
        assert status == 409, data
        assert "等" in data["error"], data

    def test_an_unknown_decision_is_refused(
        self, server_url: tuple[str, TaskRunStore],
    ):
        url, store = server_url
        run = self._waiting_run(store)
        status, data = self._post_decision(
            url, run.identity.task_run_id, {"decision": "随便", "note": ""},
        )
        assert status == 409, data

    def test_an_unknown_run_is_404_not_409(
        self, server_url: tuple[str, TaskRunStore],
    ):
        """**没有这次履约**（404）跟「有，但此刻不接受回答」（409）是两回事"""
        url, _store = server_url
        status, data = self._post_decision(
            url, "no_such_run_id", {"decision": "approve", "note": ""},
        )
        assert status == 404, data


# ============================================================
# POST /api/structure（自然语言 → TASK IN 结构化表达）
# ============================================================


class TestStructureApi:
    def _post(self, url: str, body: dict):
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request(
            "POST", "/api/structure", body=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        data = json.loads(resp.read())
        conn.close()
        return resp.status, data

    def test_structure_empty_text_400(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        status, data = self._post(url, {"text": "   "})
        assert status == 400
        assert "text" in data["error"]

    def test_no_text_capable_box_is_refused_with_a_reason(
        self, server_url: tuple[str, TaskRunStore]
    ):
        """没有盒子声明「吃自然语言」→ 明确 400，不猜盒子、不静默降级"""
        url, _ = server_url
        status, data = self._post(url, {"text": "随便一句话"})
        assert status == 400
        assert "stage" in data and data["stage"] == "intake"
        assert "text" in data["error"]


class TestTheRosterComesFromTheRegistry:
    """看板列哪些盒子，由注册表说了算，不由运行记录说了算"""

    def _fresh_store(self, tmp_path: Path) -> TaskRunStore:
        return TaskRunStore(path=tmp_path / "empty.jsonl")

    def test_an_empty_store_still_lists_every_registered_box(
        self, tmp_path: Path, sample_box_registered
    ):
        """刚开箱、一条都没跑过的看板，该是「注册盒子都在 · 0 次运行」"""
        from kanban.trigger import BOX_REGISTRY, registered_box_ids

        data = dashboard_data(self._fresh_store(tmp_path))
        assert set(data["boxes"]) == set(BOX_REGISTRY), (
            "空 store 下看板列不出全部注册盒子——"
            "读者会以为这些盒子不存在，而不是没跑过"
        )
        assert len(data["box_stats"]) == len(BOX_REGISTRY)
        assert all(s["total"] == 0 for s in data["box_stats"]), (
            "没跑过的盒子计数应为 0，不是缺条目"
        )
        # 退役的样例盒不进名单（它已经删掉了，更不该出现）
        assert "order_exception_box" not in data["boxes"]
        assert "order_exception_box" not in registered_box_ids()

    def test_ordering_is_the_same_for_a_set_as_for_a_list(self, sample_box_registered):
        """本函数的结果不许依赖调用方传进来的迭代顺序"""
        from kanban.trigger import order_boxes_by_flow, registered_box_ids

        ids = registered_box_ids()
        assert not isinstance(ids, (list, tuple)), "前提变了：它现在不是 set 了"

        ascending = sorted(ids)
        descending = sorted(ids, reverse=True)
        assert order_boxes_by_flow(descending) == order_boxes_by_flow(ascending), (
            "结果依赖入参顺序——同层顺序会随调用方怎么传而变"
        )
        assert order_boxes_by_flow(ids) == order_boxes_by_flow(ascending), (
            "传 set 和传同样内容的 list 结果不同"
        )

    def test_the_names_land_in_flow_order(self, sample_box_registered):
        """名册按**流程**排：谁把产出投给谁，谁就在前面"""
        from kanban.trigger import (
            order_boxes_by_flow,
            registered_box_ids,
        )

        order = order_boxes_by_flow(registered_box_ids())
        pos = {b: i for i, b in enumerate(order)}

        def _handoffs(box_id: str) -> list[str]:
            """交接下游——**从协作边界声明读**（接线不在盒子自己身上了）"""
            from fulfillment_scopes import box_wiring

            return list(box_wiring(box_id)["handoffs"])

        # ① 上游必须在下游前面
        violations = [
            f"{box_id} → {target}"
            for box_id in order
            for target in _handoffs(box_id)
            if target in pos and pos[target] < pos[box_id]
        ]
        assert not violations, f"名册顺序没按流程：{violations}"

        # ② 同层按 box_id 字母序
        roots = [
            b for b in order
            if not any(b in _handoffs(other) for other in order)
        ]
        assert roots == sorted(roots), (
            f"没有上游的那些盒子该按字母序排：{roots}"
        )


class TestABoxIsAQueryableUnit:
    """盒子作为独立 API 单元：能调、能读回产出"""

    def _api(self, tmp_path):
        store = TaskRunStore(path=str(Path(tmp_path) / "runs.jsonl"))
        server = ThreadingHTTPServer(("127.0.0.1", 0), KanbanRequestHandler)
        server.RequestHandlerClass.store = store
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, store

    def _get(self, server, path: str):
        host, port = server.server_address
        conn = HTTPConnection(host, port, timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = json.loads(resp.read() or b"{}")
        return resp.status, body

    def _post(self, server, path: str, payload: dict):
        host, port = server.server_address
        conn = HTTPConnection(host, port, timeout=30)
        conn.request(
            "POST", path, json.dumps(payload),
            {"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        body = json.loads(resp.read() or b"{}")
        return resp.status, body

    def test_the_produced_artifact_survives_the_response(self, tmp_path, sample_box_registered):
        """产出必须落盘——不然「引用一次产出」根本无从谈起"""
        box = get_sample_def()
        beeline = get_sample_beeline()
        tr = create_task_run(
            "o", "i", box.result.result_schema, f"{box.id}@v{box.version}",
            beeline.id, beeline.version, "rt", "in",
        )
        tr.result = {"sample_id": "s_001", "sample_state": "resolved"}
        server, store = self._api(tmp_path)
        try:
            store.append(tr, box_id=box.id, acceptance_status="accepted")
            rec = store.list_recent()[0]
            assert rec["artifact"] == {
                "sample_id": "s_001", "sample_state": "resolved",
            }, f"产出没落盘：{rec}"
            assert rec["artifact_truncated"] is False
        finally:
            server.shutdown()
            server.server_close()

    def test_an_oversized_artifact_is_truncated_loudly_not_silently(
        self, tmp_path, sample_box_registered
    ):
        """超限要**显式标 truncated**——静默丢字段就是「算了却看不见」"""
        from runtime.store import ARTIFACT_MAX_BYTES

        box = get_sample_def()
        beeline = get_sample_beeline()
        tr = create_task_run(
            "o", "i", box.result.result_schema, f"{box.id}@v{box.version}",
            beeline.id, beeline.version, "rt", "in",
        )
        tr.result = {"nodes": ["x" * 4096 for _ in range(200)]}
        server, store = self._api(tmp_path)
        try:
            store.append(tr, box_id=box.id, acceptance_status="accepted")
            rec = store.list_recent()[0]
            assert rec["artifact_truncated"] is True
            assert rec["artifact"]["_truncated"] is True
            assert "超过上限" in rec["artifact"]["_note"]
        finally:
            server.shutdown()
            server.server_close()
        assert ARTIFACT_MAX_BYTES > 0

    def test_the_artifacts_endpoint_answers_what_the_box_produced(
        self, tmp_path, sample_box_registered
    ):
        server, store = self._api(tmp_path)
        try:
            box = get_sample_def()
            beeline = get_sample_beeline()

            def _run(n: int, acceptance: str):
                tr = create_task_run(
                    "o", "i", box.result.result_schema,
                    f"{box.id}@v{box.version}", beeline.id, beeline.version,
                    "rt", "in",
                )
                tr.result = {"sample_id": f"s_{n}"}
                store.append(tr, box_id=box.id, acceptance_status=acceptance)

            _run(1, "accepted")
            _run(2, "rejected")

            status, body = self._get(server, f"/api/boxes/{box.id}/artifacts")
            assert status == 200, body
            assert body["result_schema"] == box.result.result_schema
            assert body["count"] == 2
            # rejected 的产出照样读得到：判它不通过和读它产出了什么，是两件事
            assert [a["acceptance_status"] for a in body["artifacts"]] == [
                "rejected", "accepted",
            ], body["artifacts"]
            for a in body["artifacts"]:
                assert a["task_run_id"], "产出必须可追溯到某一次履约"
        finally:
            server.shutdown()
            server.server_close()

    def test_a_single_run_is_retrievable_by_id(self, tmp_path, sample_box_registered):
        server, store = self._api(tmp_path)
        try:
            box = get_sample_def()
            beeline = get_sample_beeline()
            tr = create_task_run(
                "o", "i", box.result.result_schema, f"{box.id}@v{box.version}",
                beeline.id, beeline.version, "rt", "in",
            )
            tr.result = {"sample_id": "s_001"}
            store.append(tr, box_id=box.id, acceptance_status="accepted")
            rid = tr.identity.task_run_id

            status, body = self._get(server, f"/api/runs/{rid}")
            assert status == 200, body
            assert body["task_run_id"] == rid
            assert body["artifact"] == {"sample_id": "s_001"}

            status, _ = self._get(server, "/api/runs/does-not-exist")
            assert status == 404, "不存在的 run 必须 404，不能静默返空"
        finally:
            server.shutdown()
            server.server_close()

    def test_the_artifacts_route_does_not_swallow_the_single_box_route(
        self, tmp_path, sample_box_registered
    ):
        """/api/boxes/{id} 和 /api/boxes/{id}/artifacts 两条路由都得活着"""
        server, _store = self._api(tmp_path)
        try:
            assert self._get(server, "/api/boxes/sample_box")[0] == 200
            assert self._get(
                server, "/api/boxes/sample_box/artifacts"
            )[0] == 200
            assert self._get(server, "/api/boxes/no_such_box/artifacts")[0] == 404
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

    def test_the_artifacts_route_honours_the_limit(
        self, tmp_path, sample_box_registered
    ):
        """接口本身也要真的按 limit 截断——夹取在两层都得成立"""
        server, store = self._api(tmp_path)
        try:
            box = get_sample_def()
            beeline = get_sample_beeline()
            for i in range(5):
                tr = create_task_run(
                    "o", "i", box.result.result_schema,
                    f"{box.id}@v{box.version}", beeline.id, beeline.version,
                    "rt", "in",
                )
                tr.result = {"sample_id": f"s_{i}"}
                store.append(tr, box_id=box.id, acceptance_status="accepted")

            _, body = self._get(server, f"/api/boxes/{box.id}/artifacts?limit=2")
            assert body["count"] == 2, body["count"]
            _, body = self._get(server, f"/api/boxes/{box.id}/artifacts?limit=999999")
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
