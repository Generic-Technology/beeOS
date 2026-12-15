"""tests.test_web_kanban - Kanban Web HTTP server + JSON API

覆盖范围：
- HTTP / 返回 HTML
- HTTP /api/data 返回完整 JSON（boxes / status / acceptance / metrics / recent / exceptions）
- HTTP /api/data?box=xxx 按 box 过滤
- HTTP /notfound 返回 404
"""

from __future__ import annotations

import html as html_mod
import inspect
import json
import re
import sys
import socket
import threading
import time
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.fixtures.sample_box.runner import RUNNER as SAMPLE_RUNNER
from boxes.wms_design.runner import RUNNER as DESIGN_RUNNER
from kanban.trigger import box_manifest
from kanban.web import (
    HTML_PAGE,
    KanbanRequestHandler,
    _int_param,
    dashboard_data,
)
from runtime.store import TaskRunStore
from runtime import create_task_run, BeelineExecutor
from tests.fixtures.sample_box import get_definition as get_sample_def
from tests.fixtures.sample_box.beeline import get_beeline as get_sample_beeline
from boxes.wms_design import get_definition as get_mod_def
from boxes.wms_design import get_beeline as get_mod_beeline


class _ClassParents:
    """把一段 HTML 摊成「每个 class 挂在谁底下」+「每个 class 出现几次」

    只看结构（谁是谁的子节点），不看长相。
    """

    VOID = {"br", "hr", "img", "input", "meta", "link", "source", "path", "line"}

    def __init__(self, html: str) -> None:
        from html.parser import HTMLParser

        outer = self

        class _P(HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)
                self.stack: list[tuple[str, str]] = []

            def _register(self, attrs) -> str:
                cls = (dict(attrs).get("class") or "").strip()
                parent = self.stack[-1][1] if self.stack else ""
                for c in cls.split():
                    outer.count[c] = outer.count.get(c, 0) + 1
                    outer.parent_of.setdefault(c, tuple(parent.split()))
                return cls

            def handle_starttag(self, tag, attrs):
                cls = self._register(attrs)
                if tag not in outer.VOID:
                    self.stack.append((tag, cls))

            def handle_startendtag(self, tag, attrs):
                self._register(attrs)

            def handle_endtag(self, tag):
                for i in range(len(self.stack) - 1, -1, -1):
                    if self.stack[i][0] == tag:
                        del self.stack[i:]
                        return

        self.parent_of: dict[str, tuple[str, ...]] = {}
        self.count: dict[str, int] = {}
        parser = _P()
        parser.feed(html)


def _js_const_block(name: str) -> str:
    """抠出页面上的一个 JS 常量（按括号配平，能装对象 / 数组字面量）

    `_js_const` 只认 `const X = 数字` 这种单行字面量；
    Tab 注册表里装的是函数引用，抠不出来——这里按括号配平取整块。
    """
    head = f"const {name} = "
    start = HTML_PAGE.index(head)
    i = start + len(head)
    while HTML_PAGE[i] not in "[{":
        i += 1
    open_ch = HTML_PAGE[i]
    close_ch = "]" if open_ch == "[" else "}"
    depth = 0
    for j in range(i, len(HTML_PAGE)):
        if HTML_PAGE[j] == open_ch:
            depth += 1
        elif HTML_PAGE[j] == close_ch:
            depth -= 1
            if depth == 0:
                return HTML_PAGE[start : j + 1] + ";"
    raise AssertionError(f"HTML_PAGE 里常量 {name} 的括号没配平")

def _registry_roster() -> list[str]:
    """看板名册 = 注册表按业务流向排出来的那一串（**从注册表推**，不手抄）

    **为什么不能手抄**：手抄的那份是**第二份事实**。
    仓里多一只盒子（一次再正常不过的产品变化）那份抄的就过期了，
    而红的不是它，是「名册该从注册表来」这条守卫——
    改产品的人不该替守卫还债。

    真发生过：脚手架接一个新协作边界（= 加一只盒子），
    4 条看板守卫一起红，红的却是一条「手抄的名单」。
    名册是**机械事实**（注册表里有哪些盒子），
    产品事实（WMS 链长什么样）另有守卫钉着，不该混在一起。
    """
    from kanban.trigger import order_boxes_by_flow, registered_box_ids

    return order_boxes_by_flow(registered_box_ids())


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server_url(tmp_path: Path, monkeypatch):
    """启动一个临时 Kanban server，返回 base url"""
    # Each server starts without a Vite build, independent of the developer's checkout.
    monkeypatch.setattr("kanban.web.CONSOLE_DIR", tmp_path / "dist")
    store = TaskRunStore(path=tmp_path / "task_runs.jsonl")

    # 灌入测试数据
    inv_def = get_sample_def()
    inv_beeline = get_sample_beeline()
    mod_def = get_mod_def()
    mod_beeline = get_mod_beeline()

    # 2 个 inv + 1 个 mod
    for _ in range(2):
        tr = create_task_run(
            "o", "i", inv_def.result.result_schema, f"{inv_def.id}@v{inv_def.version}",
            inv_beeline.id, inv_beeline.version, "rt", "in",
        )
        BeelineExecutor(SAMPLE_RUNNER).execute(tr, inv_beeline, {"sample_id": "s_001"})
        store.append(tr, box_id=inv_def.id, acceptance_status="accepted")

    tr = create_task_run(
        "pm", "i", mod_def.result.result_schema, f"{mod_def.id}@v{mod_def.version}",
        mod_beeline.id, mod_beeline.version, "rt", "in",
    )
    BeelineExecutor(DESIGN_RUNNER).execute(tr, mod_beeline, {
        "set_id": "s1", "business_goal": "x",
        "requirements": [{"requirement_id": "r1", "description": "x", "requirement_type": "object", "priority": "must_have"}],
    })
    store.append(tr, box_id=mod_def.id, acceptance_status="rejected")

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
            # id 是机器用的，界面上摆的是名字——`Learning` 摆出来读者分不出
            # 是协作边界还是价值流（学习那 4 只盒子的 value_stream 也叫 Learning）。
            "fulfillment_scope_names",
            # scope_layouts 不是 fulfillment_scope_layouts：键是**范围**，除了每个协作边界
            # 还带一条「全部范围」。以前只有真协作边界，「全部范围」查不到布局，
            # 视图于是被协作边界隐式决定了。
            "scope_layouts",
            "status_counts",
            "acceptance_counts",
            "metrics",
            "excluded_skeleton_boxes",
            "recent",
            "exceptions",
            # op_trails：每只盒子最近一次履约的 op 执行顺序。
            # 以前 op 轨迹只活在 trigger 那一瞬间的响应里——刷新就没了，
            # 右侧「操作轨迹」面板因此没有数据源。
            "op_trails",
        }

    def test_the_all_domains_scope_is_in_the_layout_table(self, tmp_path: Path):
        """「全部范围」必须有一份诚实的布局，而不是让前端自行猜测

        缺了它，前端拿不到 `scope_layouts['__all__']`，就退回到
        「有没有 radial 记录」来判断视图——范围于是又偷偷决定了视图。
        """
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

        「全部范围」确实算得出唯一汇点（wms_system_box），因为边界内汇点
        那条规则跨了几条互不相干的流水线之后**照样成立**：它只看图结构。
        于是费用报销线的 receipt_capture_box 会被画成 WMS 流水线的一环，
        还画了条边投给它——**假的**，而图上看不出任何异常。

        看板一旦这么画，就是在替业务声明一条没人声明过的拓扑。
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

    def test_box_filter_applied(self, tmp_path: Path):
        store = TaskRunStore(path=tmp_path / "x.jsonl")
        inv_def = get_sample_def()
        inv_beeline = get_sample_beeline()
        mod_def = get_mod_def()
        mod_beeline = get_mod_beeline()

        # 1 inv
        tr = create_task_run(
            "o", "i", inv_def.result.result_schema, f"{inv_def.id}@v{inv_def.version}",
            inv_beeline.id, inv_beeline.version, "rt", "in",
        )
        BeelineExecutor(SAMPLE_RUNNER).execute(tr, inv_beeline, {"sample_id": "s_001"})
        store.append(tr, box_id=inv_def.id, acceptance_status="accepted")

        # 2 mod
        for _ in range(2):
            tr = create_task_run(
                "pm", "i", mod_def.result.result_schema, f"{mod_def.id}@v{mod_def.version}",
                mod_beeline.id, mod_beeline.version, "rt", "in",
            )
            BeelineExecutor(DESIGN_RUNNER).execute(tr, mod_beeline, {
                "set_id": "s1", "business_goal": "x",
                "requirements": [{"requirement_id": "r1", "description": "x", "requirement_type": "object", "priority": "must_have"}],
            })
            store.append(tr, box_id=mod_def.id, acceptance_status="rejected")

        # 无 filter：未注册盒子的记录被隐藏，只剩 2 条 mod。
        # 名单是注册表（7 只都在），运行记录只影响计数。
        data = dashboard_data(store)
        assert data["metrics"]["total"] == 2
        assert data["boxes"] == _registry_roster()
        # 过滤 mod
        data_mod = dashboard_data(store, box_filter=mod_def.id)
        assert data_mod["metrics"]["total"] == 2
        assert data_mod["box_filter"] == mod_def.id
        assert data_mod["boxes"] == [mod_def.id]
        # 过滤未注册盒子：空
        data_inv = dashboard_data(store, box_filter=inv_def.id)
        assert data_inv["metrics"]["total"] == 0
        assert data_inv["boxes"] == []

    def test_box_stats_per_box(self, tmp_path: Path):
        """box_stats 只含已注册盒子的聚合数据（未注册盒子隐藏）"""
        store = TaskRunStore(path=tmp_path / "x.jsonl")
        inv_def = get_sample_def()
        inv_beeline = get_sample_beeline()
        mod_def = get_mod_def()
        mod_beeline = get_mod_beeline()

        # 1 inv (accepted) —— 未注册，应被隐藏
        tr = create_task_run(
            "o", "i", inv_def.result.result_schema, f"{inv_def.id}@v{inv_def.version}",
            inv_beeline.id, inv_beeline.version, "rt", "in",
        )
        BeelineExecutor(SAMPLE_RUNNER).execute(tr, inv_beeline, {"sample_id": "s_001"})
        store.append(tr, box_id=inv_def.id, acceptance_status="accepted")

        # 1 mod (rejected)
        tr = create_task_run(
            "pm", "i", mod_def.result.result_schema, f"{mod_def.id}@v{mod_def.version}",
            mod_beeline.id, mod_beeline.version, "rt", "in",
        )
        BeelineExecutor(DESIGN_RUNNER).execute(tr, mod_beeline, {
            "set_id": "s1", "business_goal": "x",
            "requirements": [{"requirement_id": "r1", "description": "x", "requirement_type": "object", "priority": "must_have"}],
        })
        store.append(tr, box_id=mod_def.id, acceptance_status="rejected")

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
    def test_beeline_runs_left_to_right_with_ports_at_both_ends(self):
        """BEELINE 栏内：IN 在最左、OUT 在最右，每排都左→右

        以前是蛇形（第二排右→左），于是逻辑上最后一个 op 被甩到最左边，
        OUT 跟着掉到左下角——可读图的人认的尽头在右边，一看就觉得
        「链条怎么往回走」。Z 字折行（每排左→右，折行处走中间道回绕）
        消掉这个逆流，也不用横穿任何工位框。
        """
        html = HTML_PAGE
        assert "Z 字折行" in html
        assert "蛇形两排布局" not in html, "蛇形布局会把末步甩到左下角，OUT 跟着错位"
        # 折行路由：同排一条横线，跨排下到中间道再横移
        assert "a.y === b.y" in html
        assert "[a.x, midY], [b.x, midY]" in html
        # 两端分居：IN 靠左贴投料栏，OUT 靠右贴产出口
        assert "pos._in = { x: 34" in html or "x: 34, y: 96" in html
        assert "x: 526" in html

    def test_intake_names_the_task_type_instead_of_a_bare_dropdown(self):
        """投料口要有「任务类型」label；只有一个 task 时不画下拉

        以前那个 select 没 label，读图的人不知道框里那串英文是什么；
        而且只有一只盒注册了一个 task，下拉根本没有第二个选项——
        一个不能选的下拉是纯装饰，还会让人以为这里能选。
        """
        html = HTML_PAGE
        assert "任务类型" in html
        assert "task-type-label" in html
        assert "entries.length > 1" in html, "多 task 才给下拉"
        # 静态化后仍要保住 #task-type 的取值路径：隐藏 input，
        # 三处调用方都写 getElementById('task-type').value
        assert '<input type="hidden" id="task-type"' in html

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
        for path in ("/console-assets/../outside.js", "/console-assets/missing.js"):
            conn = HTTPConnection(url.removeprefix("http://"))
            conn.request("GET", path)
            assert conn.getresponse().status == 404
            conn.close()

    def test_html_endpoint(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/")
        resp = conn.getresponse()
        assert resp.status == 200
        body = resp.read().decode("utf-8")
        assert "BeeOS Fulfillment Center" in body
        assert "<script>" in body
        assert "/api/data" in body  # JS fetch URL
        conn.close()

    def test_api_data_full(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/api/data")
        resp = conn.getresponse()
        assert resp.status == 200
        data = json.loads(resp.read())
        # 只展示已注册盒子：2 条 inv 历史记录被隐藏，只剩 1 条 mod
        assert data["metrics"]["total"] == 1
        # **名单是注册表，不是运行记录**：三只注册盒子全在，哪怕只有 1 只跑过。
        # 以前这里断言 ["wms_design_box"]——它把「只显示跑过的盒子」
        # 也写死了，于是清一次 RUNS 整个看板就空成「没有盒子」。
        # 「没跑过」该读成 0 次运行，不是读成不存在。
        # 顺序 = WMS 生命周期链 + 费用报销线。
        # 传 set 会让同层顺序随进程哈希随机化变，所以这里必须是稳定顺序。
        assert data["boxes"] == _registry_roster()
        assert data["box_filter"] is None
        conn.close()

    def test_api_data_box_filter(self, server_url: tuple[str, TaskRunStore]):
        url, store = server_url
        mod_box_id = get_mod_def().id
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", f"/api/data?box={mod_box_id}")
        resp = conn.getresponse()
        assert resp.status == 200
        data = json.loads(resp.read())
        assert data["box_filter"] == mod_box_id
        assert data["metrics"]["total"] == 1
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

    def test_vendor_static_serving(self, server_url: tuple[str, TaskRunStore]):
        """本地化前端依赖（three.js）可访问"""
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/vendor/three.module.js")
        resp = conn.getresponse()
        assert resp.status == 200
        assert "javascript" in resp.getheader("Content-Type")
        assert len(resp.read()) > 100_000  # three.module.js ~650KB
        conn.close()

    def test_vendor_path_traversal_blocked(self, server_url: tuple[str, TaskRunStore]):
        """/vendor/../web.py 之类的路径穿越被拒绝"""
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/vendor/../web.py")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 404
        conn.close()

    def test_404_for_unknown_path(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/notfound")
        resp = conn.getresponse()
        assert resp.status == 404
        conn.close()

    def test_html_contains_auto_refresh_js(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        # 自动刷新 setInterval 2s
        assert "setInterval" in body
        assert "2000" in body  # 2 秒
        conn.close()

    def test_html_wires_four_parallel_columns(self, server_url: tuple[str, TaskRunStore]):
        """四栏都在：投料 / 流水线 / 验收闸 / 产出。

        验收闸曾经被画成 BEELINE 栏里的一个菱形工位——跟单个 op 一样大，
        读起来就成了流水线上的第 6 步，但它判的是整条链。这条测试盯的就是
        别再退回去。
        """
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/")
        body = conn.getresponse().read().decode("utf-8")
        conn.close()
        assert 'id="box2d-stage"' in body
        assert 'class="lane-acc"' in body
        assert 'id="acc-stage"' in body
        assert 'id="acc-detail"' in body
        assert 'id="artifact-slot"' in body
        # 闸不再挂在 beeline 那张图的坐标系上
        assert "pos._acc" not in body
        assert "_scene2d.setAcceptance" not in body

    def test_html_shows_artifact_before_it_is_judged(self, server_url: tuple[str, TaskRunStore]):
        """链条是 IN → BEELINE → OUT → ACCEPTANCE：先明确产物，再判它过不过。

        顺序和标签是同一个决定，挪不动。产出口排在验收前面，是因为闸
        并没有拦住产物——REJECTED 的产出照样渲染在产出口里，禁用的只是
        接力口。把菱形画在产出口前面，它就不像在拦任何东西。
        """
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/")
        body = conn.getresponse().read().decode("utf-8")
        conn.close()
        out_at = body.index("ARTIFACTS OUT · 产出口")
        acc_at = body.index("ACCEPTANCE · 验收闸")
        assert out_at < acc_at
        # 接力口是「验收通过则交付」的最后两个字，跟着闸住，不住产物旁边
        assert "renderAcceptance(a) + renderRelayBar()" in body
        assert "renderArtifact() + renderRelayBar()" not in body

    def test_html_distinguishes_abort_from_rejection(self, server_url: tuple[str, TaskRunStore]):
        """履约中止 ≠ 跑完了但没过验收。

        降级删掉之后，LLM 不可用会让这一轮压根跑不完（没有产出）。
        如果照样走「产物 + 验收判据」那套呈现，看板上会显示
        「0/0 条判据」——读起来像"判了但全挂"，实际是"没得判"。
        这两种失败必须长得不一样，否则等于把显性失败又变回假信号。
        """
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/")
        body = conn.getresponse().read().decode("utf-8")
        conn.close()
        # 中止有专属呈现，且不走闸
        assert "履约中止 · 未进入验收" in body
        assert "ABORTED" in body
        assert "data.status === 'failed'" in body
        # 降级这套东西整体没了
        assert "ruleAppliedNotice" in body
        assert "degradeNotice" not in body
        assert "degrade_reason" not in body

    def test_llm_error_keeps_the_actual_cause(self):
        """降级原因要能读：traceback 头部全是路径，答案在最后一两行。

        按字符截前 300 会把真正的原因（httpx.ReadTimeout / 401）切掉，
        看板上就只剩一串文件路径——那不叫原因。
        """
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

    def test_the_single_box_page_may_scroll_but_its_columns_keep_a_floor(self, server_url: tuple[str, TaskRunStore]):
        """单盒页允许整页滚动，但四栏不能塌。

        以前这里锁死 `height:100vh; overflow:hidden`，为的是「四栏 + 底座
        一屏看完」。底座换成**盒子目录卡**（消费契约 / 产出契约 / 实测指标
        三段）之后内容一多，硬锁就把目录卡压扁——挤成一团、字段名被裁，
        读不出「它吃什么、吐什么」。所以改成正常文档流：页面可滚，
        四栏保底高度不变，超出部分各自内部滚动。
        """
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/")
        body = conn.getresponse().read().decode("utf-8")
        conn.close()
        assert "body.single-box" in body
        # 不再锁死整页高度、不再藏掉滚动条
        assert "height: 100vh; min-height: 0; overflow: hidden;" not in body, (
            "单盒页还锁着一屏——目录卡会被压扁"
        )
        assert "height: auto; min-height: 100vh; overflow: visible;" in body, (
            "单盒页要能整页纵向滚动"
        )
        # 四栏仍有一个明确高度（不是让它塌成 0）
        assert "clamp(420px, 62vh, 620px)" in body
        # 四栏能被压扁：grid item 默认不许缩到内容高度以下
        assert ".beebox-body > * { min-height: 0; }" in body
        # 四栏内部各自滚动（产出可能很长）
        assert "body.single-box .port, body.single-box .lane" in body

    def test_box_context_exposes_box_level_facts(self, server_url: tuple[str, TaskRunStore]):
        """盒子上下文是四栏共同依赖的底座——不是第五个先后步骤。
        上游从**协作边界声明**反推，不另写一遍。"""
        url, _ = server_url
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request("GET", "/api/data?box=wms_design_box")
        body = json.loads(conn.getresponse().read().decode("utf-8"))
        conn.close()
        ctx = body["box_stats"][0]["box_context"]
        assert ctx["self_name"] == "WMS Design Box"
        # 上游 = 协作边界声明里把产出交给本盒的那只盒
        assert [h["id"] for h in ctx["fed_by"]] == ["wms_requirement_box"]
        # 上游名字必须跟着 id 出，不能让前端自己补——单盒过滤时它只有一只盒的名字表
        assert ctx["fed_by"][0]["name"] == "WMS Requirement Box"
        # **交接和归档分两栏**：档案盒不收上游产出，混在一起读者会看错
        assert [h["id"] for h in ctx["handoffs"]] == [
            "wms_development_box",
            "wms_testing_box",
        ]
        assert [h["id"] for h in ctx["archive"]] == ["wms_system_box"]
        # 退休的两个键不许再出现
        assert "feeds_into" not in ctx
        assert "feedback_into" not in ctx
        assert ctx["consumes"][0]["task_type"] == "handle_design_request"
        assert ctx["produces"]["type"] == "business_design_produced"
        assert "design_elements" in ctx["produces"]["fields"]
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

    def test_trigger_modeling_box_accepted(self, server_url: tuple[str, TaskRunStore],
                                           stub_llm):
        """有效触发：设计盒走完整履约链 → completed + accepted，并落盘"""
        url, store = server_url
        before = len(store._cache)
        status, data = self._post(url, {
            "box_id": "wms_design_box",
            "task_type": "handle_design_request",
            "payload": {"requirement_set_ref": {
                "set_id": "req_api_1",
                "business_goal": "把入库上架和拣货出库管清楚",
                # description 是真 WMS 需求。以前这里是 "x" 和「设计退款流程」——
                # 现在盒子只服务 WMS 协作边界，喂非 WMS 需求被 wms_binding 打回是对的，
                # 而这条测试要验的是「有效触发 → accepted」，所以得给真需求。
                "requirements": [
                    {"requirement_id": "r_obj", "description": "库存按 SKU 和库位记账",
                     "requirement_type": "object", "priority": "must_have"},
                    {"requirement_id": "r_met", "description": "拣货准确率要达到 99.5%",
                     "requirement_type": "metric", "priority": "must_have"},
                ],
            }},
        })
        assert status == 200
        assert data["status"] == "completed"
        assert data["acceptance_status"] == "accepted"
        assert data["result"]["requirement_coverage"] == 100.0
        # 真实执行轨迹：7 个 op 按顺序全部 completed
        assert [s["op_id"] for s in data["op_trace"]] == [
            "parse_requirements",
            "classify_requirements",
            "generate_design_elements",
            "verify_coverage",
            "check_consistency",
            "generate_evidence",
            "package_design",
        ]
        assert all(s["status"] == "completed" for s in data["op_trace"])
        # 已追加到 store
        assert len(store._cache) == before + 1
        assert store._cache[-1]["task_run_id"] == data["task_run_id"]
        assert store._cache[-1]["acceptance_status"] == "accepted"

    def test_trigger_rejected_flow(self, server_url: tuple[str, TaskRunStore],
                                   stub_llm):
        """履约跑完了但验收没过 → **停在等判定** + 验收层 rejected

        **为什么履约层不是 completed、也不是 rejected**（2026-11-01 产品决定）：
        - 不是 completed：判据在验收层、交付在履约层，
          履约层的终态要说「交付了没有」，不能各说各话。
        - 也不是 rejected：这次投料里的需求**一条都绑不上 WMS 概念**，
          盒子的例外写的是 `action="escalate"`——
          **升级的意思就是交给人看**（是投料错了，不是建模失败）。
          直接拒掉就是一次**没人看的拒绝**：读者看到「没交付」，却没人被叫来。

        所以这次履约停在 `waiting_external`，等人给判定。
        """
        url, _ = server_url
        status, data = self._post(url, {
            "box_id": "wms_design_box",
            "task_type": "handle_design_request",
            "payload": {"requirement_set_ref": {
                "set_id": "req_api_2",
                "business_goal": "x",
                "requirements": [
                    {"requirement_id": "r_obj", "description": "x", "requirement_type": "object", "priority": "must_have"},
                ],
            }},
        })
        assert status == 200
        assert data["status"] == "waiting_external", data["status"]
        assert data["acceptance_status"] == "rejected"
        # 等的是谁、等什么——只有状态没有内容，读者不知道该干什么
        assert data["pending_external"]["kind"] == "acceptance_decision"
        # 决策可追溯（设计文档 §3.4.7）
        assert data["policy_decision"]["decision"] == "human_review"

    def test_removed_box_not_triggerable(self, server_url: tuple[str, TaskRunStore]):
        """未注册 = trigger 拒收

        退役的样例盒（order_exception_box）也走这条路：它连代码都没了，
        更不可能接得到投料。
        """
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
            "box_id": "wms_design_box",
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
        status, data = self._post(url, {"box_id": "wms_design_box"})
        assert status == 400
        assert "error" in data

    def test_task_entries_in_dashboard_data(self, tmp_path: Path):
        """dashboard_data 的 box_stats 带 task 入口（task_type + 示例 payload）"""
        store = TaskRunStore(path=tmp_path / "x.jsonl")
        mod_def = get_mod_def()
        tr = create_task_run(
            "pm", "i", mod_def.result.result_schema, f"{mod_def.id}@v{mod_def.version}",
            "beeline_wms_design_v1", 1, "rt", "in",
        )
        store.append(tr, box_id=mod_def.id, acceptance_status="accepted")

        stats = dashboard_data(store, box_filter=mod_def.id)["box_stats"]
        entries = stats[0]["task_entries"]
        assert len(entries) == 1
        assert entries[0]["task_type"] == "handle_design_request"
        # 示例 payload 符合 task_schema 顶层字段
        # （设计盒的需求集走 ref: 通道 → 顶层只有 requirement_set_ref）
        assert set(entries[0]["sample_payload"]) >= {"requirement_set_ref"}
        assert "requirements" in entries[0]["sample_payload"]["requirement_set_ref"]
        # 内部工位图：beeline 7 个 op 按声明顺序
        assert entries[0]["beeline_ops"] == [
            "parse_requirements",
            "classify_requirements",
            "generate_design_elements",
            "verify_coverage",
            "check_consistency",
            "generate_evidence",
            "package_design",
        ]

# ============================================================
# POST /api/runs/{id}/decision（人在等判定时的回答口子）
# ============================================================


class TestDecisionApi:
    """「停在等判定」的履约，得有一个**能回答**的口子

    没有这个口子，它就永远停着——比直接拒绝还糟：
    读者看到一个永远不动的任务，却不知道该干什么。
    """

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
            tr, box_id="wms_design_box", acceptance_status="rejected",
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
        """**放行要留痕**：放行了哪条没过、谁放的、为什么

        「人放行了」和「判据过了」是两件事，混成一件就是造假信号。
        """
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
        store.append(tr, box_id="wms_design_box", acceptance_status="accepted")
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
        """**没有这次履约**（404）跟「有，但此刻不接受回答」（409）是两回事

        混成一个码，读者分不清「我 id 写错了」还是「时机不对」。
        """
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

    def test_structure_llm_failure_is_explicit(self, server_url: tuple[str, TaskRunStore], monkeypatch):
        """LLM 不可用 → 履约中止，调用方能一眼看出"没成"。

        这里原先断言降级路径能产出合规投料（extractor == "rule"）。
        降级删掉之后那条断言是错的：规则版语义最差却能过全部机械判据，
        拿绿灯、被放行下游。

        注意返回码仍是 200：投料被结构契约拒才是 400，
        LLM 失败是履约跑到一半中止——TaskRun 已经产生了（记着失败原因），
        这是执行结果不是请求错误。所以判断依据是 status == "failed"，
        而 error 必须跟着 op_trace 带出来，否则等于什么都没说。
        """
        from runtime import llm
        # **用 monkeypatch 装桩**：直接赋值会漏到下一个测试文件去——
        # 那边以为自己调的是真 LLM，其实调的是这里留下的桩。
        monkeypatch.setattr(
            llm, "complete_json",
            lambda *a, **kw: (_ for _ in ()).throw(
                llm.LLMError("stubbed in web-layer test")
            ),
        )
        url, _ = server_url
        status, data = self._post(url, {
            "text": "设计订单退款流程。退款必须在 7 天内完成。退款申请走主管审批流程。",
        })
        assert status == 200
        assert data["status"] == "failed"
        # 没有产出，也没有验收判定
        assert data["acceptance_status"] is None
        assert data["payload"] == {}
        # 失败原因随 op_trace 带出来
        failed = [s for s in data["op_trace"] if s["status"] == "failed"]
        assert len(failed) == 1
        assert "stubbed in web-layer test" in failed[0]["error"]

    def test_structure_empty_text_400(self, server_url: tuple[str, TaskRunStore]):
        url, _ = server_url
        status, data = self._post(url, {"text": "   "})
        assert status == 400
        assert "text" in data["error"]

    def test_structured_payload_fulfills_end_to_end(self, server_url: tuple[str, TaskRunStore], monkeypatch):
        """结构化产物可以直接履约：structure → trigger 全链路

        LLM 路径被 stub 掉——web 层只测编排，LLM 行为在 test_llm_structurer 覆盖。
        这里 stub 的是**一份合规输出**：降级删掉之后捕获盒没有"LLM 挂了
        也能出东西"这条路了，编排要验就得喂一份真能过判据的产出。
        设计盒同样没有降级——它没参与就是履约中止，不会产出粗糙模型。
        """
        from runtime import llm
        # **用 monkeypatch 装桩**（直接赋值会漏到下一个测试文件）
        monkeypatch.setattr(llm, "complete_json", lambda *a, **kw: {
            # **roles 也要给**：句子的角色由模型判（机械层只守下限）。
            # 缺了 roles 的输出会被抽取腿判成「模型没按要求履约」→ 中止。
            "roles": {
                "sent_1": "goal", "sent_2": "fact", "sent_3": "fact",
                "sent_4": "fact", "sent_5": "fact",
            },
            "goal": "设计订单退款流程",
            "nodes": [
                # **首句也是内容句**：它本身就是那句需求，必须有节点指向它。
                # （旧契约把首句当「不计入覆盖率分母」的目标，
                #   于是「需求写在第一句」整条需求都不见了。）
                {"action": "设计订单退款流程", "writes": [],
                 "reads": [], "measures": [], "trace_to": "sent_1"},
                {"action": "退款申请走审批流程", "writes": ["退款单"],
                 "reads": [], "measures": [], "trace_to": "sent_3"},
                {"action": "通知财务", "writes": [], "reads": ["退款单"],
                 "measures": ["退款处理时长要可度量"], "trace_to": "sent_4"},
            ],
            "edges": [
                {"from": "node_1", "to": "node_2", "guard": "退款必须在 7 天内完成",
                 "trace_to": "sent_2"},
            ],
        })
        url, _ = server_url
        _, structured = self._post(url, {
            "text": "设计订单退款流程。退款必须在 7 天内完成。退款申请走审批流程。"
                    "通知财务。退款处理时长要可度量。",
        })
        assert structured["status"] == "completed"
        assert structured["acceptance_status"] == "accepted"
        conn = HTTPConnection(url.replace("http://", ""))
        conn.request(
            "POST", "/api/trigger",
            body=json.dumps({
                "box_id": "wms_design_box",
                "task_type": "handle_design_request",
                # **走接力通道**：需求集整个从需求盒的产出接过来。
                # 以前这里是手工把产出的字段摊进 payload——
                # 需求集改一次形状，抄的地方就漏一次。
                "payload": {},
                "handoff": {"requirement_set_ref": structured["task_run_id"]},
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        data = json.loads(resp.read())
        conn.close()
        assert resp.status == 200
        # 设计盒的 LLM 也被 stub 了，但没有降级路径可走：
        # 要么按这份产出履约完成，要么直接中止——不能"假装成功"
        if data["status"] == "failed":
            bad = [s for s in data["op_trace"] if s["status"] == "failed"]
            assert bad and bad[0].get("error")
        else:
            assert data["status"] == "completed"
            assert data["acceptance_status"] in ("accepted", "rejected")


class TestTheRosterComesFromTheRegistry:
    """看板列哪些盒子，由注册表说了算，不由运行记录说了算

    以前 `all_boxes = order_boxes_by_flow(store.list_boxes())`，
    而 `list_boxes()` 返回「跑过过的盒子」。后果是：一只还没跑过的盒子
    在看板上根本不存在——清一次 RUNS 就能让整个看板空成「没有盒子」。

    「没跑过」该读成 **0 次运行**，不是读成 **不存在**。前者是诚实的读数，
    后者是谎报，而且没人会注意到。
    """

    def _fresh_store(self, tmp_path: Path) -> TaskRunStore:
        return TaskRunStore(path=tmp_path / "empty.jsonl")

    def test_an_empty_store_still_lists_every_registered_box(self, tmp_path: Path):
        """刚开箱、一条都没跑过的看板，该是「3 只盒子 · 0 次运行」"""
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

    def test_ordering_is_the_same_for_a_set_as_for_a_list(self):
        """本函数的结果不许依赖调用方传进来的迭代顺序

        以前 `order_boxes_by_flow` 直接用传入顺序分层，而
        `registered_box_ids()` 返回 set——Python 的字符串哈希按进程
        随机化，于是同层里哪只盒子排前面会随进程重启而变。看板照常渲染，
        只是顺序悄悄换了，而且没有任何东西会报错。

        排序收进函数之后，「传 set 还是传 list」不再是调用方的隐含约定。
        这条在**单进程内**就能确定性地验：同一个 set 和同样内容的 list
        必须给出同一个答案。以前则会分道扬镳（看 PYTHONHASHSEED）。
        """
        from kanban.trigger import order_boxes_by_flow, registered_box_ids

        ids = registered_box_ids()
        assert not isinstance(ids, (list, tuple)), "前提变了：它现在不是 set 了"

        # **倒序 list 而不是 set**：set 的迭代顺序随进程哈希变，
        # 用它当对照，测试在某些 PYTHONHASHSEED 下会「碰巧」抓不到回退
        # （实测 8 个 seed 里只有 4 个红）。倒序 list 一定跟正序不同，
        # 不管哈希怎么随机化，回退都 100% 被逮住。
        ascending = sorted(ids)
        descending = sorted(ids, reverse=True)
        assert order_boxes_by_flow(descending) == order_boxes_by_flow(ascending), (
            "结果依赖入参顺序——同层顺序会随调用方怎么传而变"
        )
        assert order_boxes_by_flow(ids) == order_boxes_by_flow(ascending), (
            "传 set 和传同样内容的 list 结果不同"
        )

    def test_the_names_land_in_flow_order(self):
        """名册按**流程**排：谁把产出投给谁，谁就在前面

        **问性质，不钉名单**：钉名单 = 第二份事实（仓里多一只盒子就过期）。
        改成问两件从 placement 推得出、又能真正逮住回退的事：

        ① 每条已声明的交接边，上游都排在下游前面
        ② 同层（没有上游的）按 box_id 字母序

        ① 对**按字母序排**立刻红：analysis 按字母排在 requirement 前面，
        而链上 requirement 在前。
        ② 对**同层乱序**立刻红。
        WMS 链本身的结构（哪只接哪只）由
        `tests/test_wms_requirement_box.py::TestFeedInto` 钉着——
        **产品事实归产品事实的守卫**，名册是机械事实，不混在一起。

        分析盒在这条链上，但它**反馈**给需求盒那条边不进排序：
        闭环塞进线性列表就成环，而成环时 `order_boxes_by_flow` 会
        静默按原顺序收尾。反馈由 fulfillment_scope_layout 单独处理。
        """
        from kanban.trigger import (
            BOX_REGISTRY,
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


class TestTheFlatGridStaysScannable:
    """平铺视图：8 张卡片的规格区必须能按列扫

    这条守卫守的是一次真实的排版修复。原来 `.cube-caption .spec` 是
    `display: inline-block`：宽度由**该卡片自己最长的一行**决定，8 张卡片
    就有 8 个不同宽度，再被 `text-align: center` 各自居中——
    协作边界 / 价值流 / 角色 三行的左边缘全部错开，整片网格读起来像散沙。

    危险的是它不报错、不空白、不缺内容，只是「不好读」。所以必须钉住。

    同理 `box_id` 早先是行内跟着名字走的，名字一长就折行、被挤到第二行
    还贴着名字，卡片之间规格区的起始高度也跟着参差。
    """

    @staticmethod
    def _rule(selector: str) -> str:
        """取一条 CSS 规则的完整声明体（支持 {} 嵌套，够用了）。"""
        start = HTML_PAGE.find(selector)
        assert start != -1, f"HTML_PAGE 里找不到 {selector}"
        brace = HTML_PAGE.find("{", start)
        depth = 0
        for i in range(brace, len(HTML_PAGE)):
            if HTML_PAGE[i] == "{":
                depth += 1
            elif HTML_PAGE[i] == "}":
                depth -= 1
                if depth == 0:
                    return HTML_PAGE[brace : i + 1]
        raise AssertionError(f"{selector} 的规则体没闭合")

    def test_the_spec_block_spans_the_whole_card(self):
        """规格区必须占满整卡宽——inline-block 会让每张卡各自居中、左边缘全错开"""
        body = self._rule(".cube-caption .spec")
        assert "display: block" in body, (
            "`.cube-caption .spec` 必须 display: block。"
            "改回 inline-block 的话，每张卡的宽度由它自己最长的一行决定，"
            "8 张卡得到 8 个不同宽度，各自居中后规格区左边缘全部错开"
        )
        assert "inline-block" not in body, (
            "`.cube-caption .spec` 里又出现 inline-block——"
            "inline-block 宽度随内容变，正是左边缘错开的根源"
        )
        assert "width: 100%" in body, (
            "规格区没占满整卡宽，.k 的定宽右对齐就失去意义，"
            "分界线不会落在同一个 x 上"
        )

    def test_the_box_id_gets_a_line_of_its_own(self):
        """box_id 独占一行，否则名字一长就折行把规格区整体顶下去"""
        body = self._rule(".cube-caption .name .bid")
        assert "display: block" in body, (
            "box_id 必须是块级独占一行。行内的话，名字一长它就被挤到第二行"
            "还贴着名字，卡片之间规格区的起始高度跟着参差"
        )

    def test_a_ragged_last_row_starts_from_the_same_line(self):
        """除不尽列数时，最后一排要左对齐——居中会像漏排了几只"""
        body = self._rule(".boxes-scene")
        assert "justify-content: flex-start" in body, (
            "`.boxes-scene` 要 justify-content: flex-start。"
            "居中时 8 只盒子排 6 列，最后一排两只孤零零浮在正中间，"
            "看着像漏排——而且每排起点都不同，没法按列扫"
        )


class TestViewAndScopeAreTwoSeparateAxes:
    """视图（怎么摆）和范围（摆哪些）必须是两个独立的选择

    以前代码里根本没有「视图」：渲染分支写的是
    `lay && lay.layout === 'radial' ? 环形 : 平铺`——也就是**点范围 chip
    顺手把整页布局换掉**。读者以为自己在筛选，实际在换页面，而 URL 里
    只有 `scope` 没有 `view`，换视图这件事根本看不出来。

    更贵的代价是两个轴被焊死：全部范围下永远看不到环形，WMS 下永远看不了网格。

    这条守卫守的就是「视图由 _view 决定，范围只决定能不能画」。
    """

    def test_both_axes_are_read_from_the_url(self):
        """两个轴都进 URL——否则换视图既看不出来也没法分享"""
        assert "_params.get('view')" in HTML_PAGE, (
            "视图没从 URL 读——换个视图地址栏纹丝不动，刷新就丢"
        )
        assert "_params.get('scope')" in HTML_PAGE, "范围没从 URL 读"

    def test_the_render_branch_follows_the_view_not_the_scope(self):
        """渲染分支必须先问 _view，不能拿 lay.layout 当条件

        只查 `render()` 函数体：`currentScopeLayout` 里有同一段
        `lay && lay.layout === 'radial'`，那是**能力判断**（这个范围
        能不能画成环），是合法且必要的。一把梭子搜全文会把它一起打掉，
        那种守卫逼着人把能力判断也改成假的——守住的东西自己先错了。
        """
        start = HTML_PAGE.index("\nfunction render(data) {")
        end = HTML_PAGE.index("\nasync function tick(", start)
        # 先剥掉行注释再查：render() 里那条注释**正是在解释这个反模式**
        # （`lay.layout === 'radial' ? 环形 : 平铺`），查全文会命中注释本身。
        # 守的是代码，不是散文——不然哪天有人把注释改个说法，守卫就废了。
        body = "\n".join(
            line.split("//", 1)[0] for line in HTML_PAGE[start:end].splitlines()
        )

        assert "_view === VIEW_TOPOLOGY && canRadial" in body, (
            "渲染分支必须先判断读者选了哪个视图。"
            "写成只看 lay.layout 就是范围在替读者决定视图"
        )
        assert "lay.layout" not in body, (
            "render() 里不该再出现 lay.layout —— "
            "「点范围 chip 顺手换整页布局」的老写法，两个轴又焊回去了。"
            "能不能画环由 currentScopeLayout 算好传进来，render 只看 canRadial"
        )

    def test_a_scope_that_cannot_ring_disables_topology_instead_of_falling_back(self):
        """推不出环时必须禁用 + 写明原因，不许静默退回网格

        行为那条由 TestHomepageIsQuieterAndTheViewIsATabBar 里真跑 renderFilters 的守卫
        守；这里只钉住「它必须是个真 disabled button，而不是没有 href 的
        <a>」这个形状——它在无障碍树里会退化成 role=generic，
        还会把 title 当成可访问名，读屏念出来的是那句原因而不是「拓扑」。
        """
        assert (
            "'<button type=\"button\" class=\"seg-item disabled\" disabled'"
            in HTML_PAGE
        ), (
            "拓扑不可用时要渲染成真的 disabled button——"
            "没有 href 的 <a> 在无障碍树里退化成 role=generic"
        )
        assert "这个范围画不出拓扑" in HTML_PAGE, (
            "选拓扑但推不出环时，得在正文里说清原因，"
            "不能悄悄画成网格——看着像「这个范围没有结构」"
        )

    def test_the_scope_table_covers_the_all_domains_sentinel(self):
        """scope_layouts 必须含「全部范围」——少了它前端就退回按范围猜视图"""
        assert "ALL_SCOPES" in HTML_PAGE or "__all__" in HTML_PAGE, (
            "scope_layouts 没覆盖「全部范围」这个范围"
        )


def _extract_js_function(name: str) -> str:
    """从 HTML_PAGE 里抠出某个 JS 函数的完整源码（按花括号配平）。

    用抠出来的**真源码**去 node 里跑，不是抄一份逻辑到 Python 里再测——
    抄的那份和页面上的那份是两份代码，改了页面上的那份，测试照样绿。
    """
    # `async function` 也是函数（await 在里面）——两种前缀都认。
    start = None
    for prefix in (f"\nfunction {name}(", f"\nasync function {name}("):
        idx = HTML_PAGE.find(prefix)
        if idx >= 0:
            start = idx + 1
            break
    if start is None:
        raise AssertionError(f"HTML_PAGE 里找不到函数 {name}")
    i = HTML_PAGE.index("{", start)
    depth = 0
    for j in range(i, len(HTML_PAGE)):
        if HTML_PAGE[j] == "{":
            depth += 1
        elif HTML_PAGE[j] == "}":
            depth -= 1
            if depth == 0:
                return HTML_PAGE[start : j + 1]
    raise AssertionError(f"{name} 的花括号没配平")


def _strip_js_comments(text: str) -> str:
    """剥掉 // 整行注释和 /* */ 块注释。

    存在性守卫必须查这个结果，不查原文：页面里解释「这次删掉了什么」的
    注释里，往往就写着被删掉的那句话原文。查全文等于守注释。
    """
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return "\n".join(
        line for line in text.splitlines() if not line.strip().startswith("//")
    )


def _js_const(name: str) -> str:
    for line in HTML_PAGE.splitlines():
        s = line.strip()
        if s.startswith(f"const {name} ="):
            return s
    raise AssertionError(f"HTML_PAGE 里找不到常量 {name}")


def _run_scope_links(cases: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """在 node 里真跑 scopeQuery/overviewHref/boxHref，返回每个组合的 href。"""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node，跳过链接形状守卫")

    src = "\n".join(
        [
            _js_const("ALL_SCOPES"),
            _js_const("VIEW_GRID"),
            _extract_js_function("scopeQuery"),
            _extract_js_function("overviewHref"),
            _extract_js_function("boxHref"),
            "const CASES = " + json.dumps(cases),
            "const out = {};",
            "for (const [v, d] of CASES) {",
            "  out[JSON.stringify([v, d])] = "
            "[overviewHref(v, d), boxHref('wms_ops_box', d, v)];",
            "}",
            "console.log(JSON.stringify(out));",
        ]
    )
    proc = subprocess.run(
        [node, "-e", src], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, f"node 跑链接拼装失败：\n{proc.stderr}"
    raw = json.loads(proc.stdout.strip().splitlines()[-1])
    return {tuple(json.loads(k)): tuple(v) for k, v in raw.items()}


def _js_let(name: str) -> str:
    """抠出页面上的一个 `let` 状态变量（单行声明）"""
    for line in HTML_PAGE.splitlines():
        s = line.strip()
        if s.startswith(f"let {name} ="):
            return s
    raise AssertionError(f"HTML_PAGE 里找不到状态变量 {name}")


def _render_rail_html(task: str = "", **data_overrides) -> str:
    """在 node 里真跑页面上的 renderRailColumn（右栏），把它吐出来的 HTML 拿回来

    右栏跟左栏**共用同一套 Tab 机制**——所以它得用同一套判据验，
    而且验的是它自己那份注册表（RAIL_TABS）。

    `task` 用来切「选中了任务」那个视图（那时轨迹是**这件任务里**那次运行）。
    """
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node，跳过右栏 Tab 守卫")

    data = {"op_trails": []}
    data.update(data_overrides)

    src = "\n".join(
        [
            _js_const_block("RAIL_TABS"),
            _js_const_block("LEGACY_OP_IDS"),
            _js_let("_railTab"),
            _extract_js_function("esc"),
            _extract_js_function("renderRailRecords"),
            _extract_js_function("renderRailPluginFacts"),
            _extract_js_function("renderTabColumn"),
            _extract_js_function("renderRailColumn"),
            # 只管「文字怎么写 / 链接长什么样」的替身，跟结构无关
            "function scopeBoxIds(data) { return new Set(['wms_ops_box']); }",
            "function currentScopeLabel() { return 'WMS 仓储'; }",
            "function fmtClock(at) { return '11-25 08:53'; }",
            "let _task = " + json.dumps(task) + ";",
            "const DATA = " + json.dumps(data, ensure_ascii=False) + ";",
            "console.log(renderRailColumn(DATA));",
        ]
    )
    proc = subprocess.run(
        [node, "-e", src], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, f"node 跑 renderRailColumn 失败：\n{proc.stderr}"
    return proc.stdout


def _render_object_layer_html(**data_overrides) -> str:
    """在 node 里真跑页面上的 renderObjectLayer（中栏右边缘那层），拿它吐出来的 HTML

    右边缘那层答的是「这些盒子动的是哪些业务对象」——
    数据来自**同一份事实**（落盘记录里的 subject_ref / subject_kind），
    不新算一遍。
    """
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node，跳过目标对象浮层守卫")

    data = {"op_trails": []}
    data.update(data_overrides)

    src = "\n".join(
        [
            _extract_js_function("esc"),
            _extract_js_function("objectScopeTrails"),
            _extract_js_function("objectLayerHtml"),
            # 只管「文字怎么写 / 哪些盒子在范围内」的替身，跟结构无关
            "function scopeBoxIds(data) { return new Set(['wms_ops_box']); }",
            "function fmtClock(at) { return '11-25 08:53'; }",
            "const DATA = " + json.dumps(data, ensure_ascii=False) + ";",
            "console.log(objectLayerHtml(objectScopeTrails(DATA)));",
        ]
    )
    proc = subprocess.run(
        [node, "-e", src], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, f"node 跑 renderObjectLayer 失败：\n{proc.stderr}"
    return proc.stdout


def _render_sidebar_html(**data_overrides) -> str:
    """在 node 里真跑页面上的 renderSidebar（左栏），把它吐出来的 HTML 拿回来

    抄一份渲染逻辑到 Python 里再测 = **第二份事实**：
    页面改了左栏结构，守卫还在按老结构判，绿着说明不了任何事。

    `data_overrides` 用来改喂进去的数据（当前范围 / 当前盒子），
    好让守卫能验「过滤了才出现」的那些分支。
    """
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node，跳过左栏 Tab 守卫")

    data = {"tasks": [], "box_filter": ""}
    data.update(data_overrides)

    src = "\n".join(
        [
            _js_const_block("SIDE_TABS"),
            _js_let("_sideTab"),
            _extract_js_function("esc"),
            _extract_js_function("renderTaskList"),
            _extract_js_function("renderTabColumn"),
            _extract_js_function("renderSidebar"),
            # 这些只管「链接长什么样 / 文字怎么写」，跟「谁挂在谁底下」无关：
            # 换掉它们，省得把整页搬进 node。
            "function scopeBoxIds(data) { return new Set(['wms_ops_box']); }",
            "function currentScopeLabel() { return 'WMS 仓储'; }",
            "function taskHref(ref, scope, view) { return '/?task=' + ref; }",
            "function overviewHref(view, scope) { return '/'; }",
            "function fmtClock(at) { return '11-25 08:53'; }",
            "function runStateLabel(s, a) { return s; }",
            "let _task = '';",
            "let _scopeFilter = 'WMS';",
            "let _view = 'topology';",
            "const DATA = " + json.dumps(data, ensure_ascii=False) + ";",
            "console.log(renderSidebar(DATA));",
        ]
    )
    proc = subprocess.run(
        [node, "-e", src], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, f"node 跑 renderSidebar 失败：\n{proc.stderr}"
    return proc.stdout


class TestScopeAndViewLinksAreRealQueryUrls:
    """侧边栏每一条 href 都必须是一条**真的**查询 URL

    这里守的是一个已经咬过人的坑：`overviewHref` 曾写成 `'/' + v + d`，
    两段各自以 `&` 开头、谁也不写 `?`，拼出来是 `/&scope=WMS`——不是
    查询串，是一条路径。浏览器跳过去，服务端返 404，nginx 兜底再把首页
    原样吐回来。于是点「WMS」看着毫无反应：页面纹丝不动、高亮还留在
    「全部范围」、盒子一只没少，**而且一条错都不报**。

    之前 7 条轴相关的守卫全绿也照样没抓到：它们查的是源码里有没有
    `_params.get('view')` 这类字符串，没有一条断言过 href 的形状。

    所以这里不用文本匹配，直接把真源码扔进 node 跑一遍，断言产出**能被
    解析回原来那两个轴**。
    """

    CASES = [
        (view, scope_id)
        for view in ("grid", "topology")
        for scope_id in ("__all__", "WMS", "")
    ]

    def test_a_scope_link_is_a_query_url_not_a_path(self):
        """href 要么正好是 '/'，要么是 '/?...'——绝不能是 '/&...'"""
        for (view, scope_id), (overview, _box) in _run_scope_links(self.CASES).items():
            assert overview == "/" or overview.startswith("/?"), (
                f"范围/视图链接拼出了路径而不是查询串：view={view!r} "
                f"scope={scope_id!r} -> {overview!r}。"
                "少一个 '?' 的话浏览器会把它当未知路由跳走，"
                "服务端 404、兜底再把首页吐回来——点上去看着毫无反应。"
            )

    def test_the_link_round_trips_both_axes_back(self):
        """拼出来的查询串解析回来，必须还是当初选的那两个轴

        形状对了还不够：查询串里少写一个轴，页面看着也是「能点」，
        但回到总览时另一个轴已经悄悄丢了。
        """
        for (view, scope_id), (overview, _box) in _run_scope_links(self.CASES).items():
            from urllib.parse import parse_qs, urlsplit

            parts = urlsplit(overview)
            # keep_blank_values：scope=（未归范围）取到的是空串，
            # 默认的 parse_qs 会把空值整个丢掉，测试就会自己骗自己。
            q = parse_qs(parts.query, keep_blank_values=True)

            assert parts.path == "/", f"总览链接的路径不该变：{overview!r}"
            assert q.get("scope", ["__all__"])[0] == scope_id, (
                f"范围没能从链接里读回来：{overview!r}"
            )
            if view == "grid":
                assert "view" not in q, f"网格是默认值，不该写进 URL：{overview!r}"
            else:
                assert q.get("view", [None])[0] == view, (
                    f"视图没能从链接里读回来：{overview!r}"
                )

    def test_the_unassigned_domain_survives_the_round_trip(self):
        """未归范围（空串）必须显式写出 scope=

        URL 里「scope=」和「不写这个参数」长得一样，于是未归范围和全部范围
        会生成同一个 href，侧边栏里两项一起亮成 active——看着像同时选中了
        两个范围。
        """
        hrefs = _run_scope_links(self.CASES)
        unassigned = hrefs[("grid", "")][0]
        everything = hrefs[("grid", "__all__")][0]

        assert "scope=" in unassigned, f"未归范围没显式写进 URL：{unassigned!r}"
        assert unassigned != everything, "未归范围和全部范围生成了同一个 href"

    def test_a_box_link_keeps_the_axes_and_has_exactly_one_question_mark(self):
        """盒子链接要保住两个轴，且只能有一个 '?'"""
        from urllib.parse import parse_qs, urlsplit

        for (view, scope_id), (_overview, box) in _run_scope_links(self.CASES).items():
            assert box.count("?") == 1, f"盒子链接里有多个 '?'：{box!r}"

            parts = urlsplit(box)
            q = parse_qs(parts.query, keep_blank_values=True)
            assert parts.path == "/", f"盒子链接的路径不该变：{box!r}"
            assert q.get("box", [None])[0] == "wms_ops_box", f"盒子 id 丢了：{box!r}"
            assert q.get("scope", ["__all__"])[0] == scope_id, f"盒子链接丢了范围：{box!r}"
            if view == "topology":
                assert q.get("view", [None])[0] == view, f"盒子链接丢了视图：{box!r}"

    def test_the_sidebar_highlights_the_selected_task_not_by_href(self):
        """侧边栏的 active 判据是「哪件活儿开着」，不是「href 等于某个链接」

        侧边栏现在是**活儿**列表，项的 href 是 `/?task=xxx`。
        拿 href 去比某个固定链接，每轮都会把高亮抹掉——选中一件活儿，
        列表里它却是不亮的，而渲染函数刚给它加上的 active 被这个循环覆盖。

        活儿这一层换掉盒子那一层之后，这条判据**换了个对象**：
        现在比的是 `data-task-ref`。
        """
        tasks = _extract_js_function("renderTaskList")
        assert "data-task-ref" in tasks, (
            "活儿项要带上 data-task-ref —— 没有它就没法按「哪件开着」判高亮"
        )
        ensure = _extract_js_function("ensureSidebar")
        assert "overviewHref(_view, _scopeFilter)" not in ensure, (
            "ensureSidebar 不该再拿总览 href 去比侧边栏项——"
            "这个比较每轮都会抹掉高亮"
        )
        assert "data-task-ref" in ensure, "高亮同步必须改按 data-task-ref 判"



def _js_const_array(name: str) -> str:
    """抽 `const NAME = [...]` 这种字面量常量（多行也要）。"""
    start = HTML_PAGE.index(f"const {name} = ")
    i = HTML_PAGE.index("[", start)
    depth = 0
    for j in range(i, len(HTML_PAGE)):
        if HTML_PAGE[j] == "[":
            depth += 1
        elif HTML_PAGE[j] == "]":
            depth -= 1
            if depth == 0:
                return HTML_PAGE[start : j + 1]
    raise AssertionError(f"{name} 的方括号没配平")


# 两个范围的口径：一个真协作边界（算得出环）、一个跨边界（算不出）。
# 「为什么跨边界推不出环」是服务端 _layout_for 的推导结果，前端不另造判断。
SCOPE_ASSIGNMENTS = {"": ["receipt_capture_box"], "WMS": ["wms_ops_box"]}

# 同一份口径的两种范围：WMS 单边界画得出环，__all__ 跨边界画不出。
SCOPE_LAYOUTS = {
    "__all__": {"layout": "flat", "reason": "跨边界范围推不出唯一汇点"},
    "WMS": {"layout": "radial", "scope": "WMS", "ring": [], "reason": ""},
}


def _run_filters(scope_layouts: dict, view: str, scope_id: str,
                  task: str = "", opts: dict | None = None) -> str:
    """在 node 里真跑 renderFilters，返回它吐出的 HTML。

    用 HTML_PAGE 里的真源码，不抄一份到 Python——抄的那份和页面上的那份
    是两份代码，改了页面上的那份测试照样绿。
    """
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node，跳过筛选条守卫")

    data = {"scope_layouts": scope_layouts, "fulfillment_scopes": SCOPE_ASSIGNMENTS}
    src = "\n".join(
        [
            _js_const("ALL_SCOPES"),
            _js_const("VIEW_GRID"),
            _js_const("VIEW_TOPOLOGY"),
            _js_const("UNASSIGNED_SCOPE"),
            _js_const_array("FILTER_VIEWS"),
            _extract_js_function("scopeLabel"),
            _extract_js_function("esc"),
            _extract_js_function("scopeQuery"),
            _extract_js_function("overviewHref"),
            _extract_js_function("currentScopeLayout"),
            _extract_js_function("renderFilters"),
            "let _view = " + json.dumps(view) + ";",
            "let _scopeFilter = " + json.dumps(scope_id) + ";",
            # renderFilters 现在还看**选中的活儿**（选了活儿时拓扑不适用）。
            # 少了这一行，node 里就是 ReferenceError——守卫会因为一个
            # 跟被测行为无关的缺失而红，久了就没人信它了。
            "let _task = " + json.dumps(task) + ";",
            "console.log(JSON.stringify(renderFilters(" + json.dumps(data)
              + ", " + json.dumps(opts or {}) + ")));",
        ]
    )
    proc = subprocess.run(
        [node, "-e", src], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, f"node 跑 renderFilters 失败：\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


class TestHomepageIsQuieterAndTheViewIsATabBar:
    """首页减字 + 卡片左对齐 + 「视图」搬成内容区顶部的 Tab"""

    def test_the_tab_bar_offers_both_axes_when_the_scope_can_ring(self):
        """能画环的范围：两个 Tab 都是可点的链接，且带着当前范围"""
        # 比对前先 unescape：渲染出来的 HTML 里 & 会被 esc() 转成 &amp;
        # （这是**正确**的 HTML），浏览器读到的才是下面这个裸 URL。
        # 拿转义后的串去断言 URL，等于在断言「转义规则对不对」，
        # 查不出「Tab 指向了哪个视图」——那才是这里要守的东西。
        html = html_mod.unescape(_run_filters(SCOPE_LAYOUTS, "grid", "WMS"))

        assert 'href="/?scope=WMS"' in html, (
            f"网格 Tab 应当指向 WMS 的网格：{html}"
        )
        assert 'href="/?scope=WMS&view=topology"' in html, (
            f"拓扑 Tab 应当指向 WMS 的拓扑：{html}"
        )
        assert "disabled" not in html, "WMS 推得出环，拓扑不该是禁用的"

    def test_the_tab_bar_disables_topology_when_the_scope_cannot_ring(self):
        """推不出环：拓扑渲染成真 <button disabled>，而且没有 href

        不能是一个没有 href 的 <a>——它在无障碍树里退化成 role=generic，
        还会把 title 当成可访问名。
        """
        html = _run_filters(SCOPE_LAYOUTS, "grid", "__all__")

        assert '<button type="button" class="seg-item disabled" disabled' in html, (
            f"跨边界范围下拓扑该是禁用 button：{html}"
        )
        assert "view=topology" not in html, (
            f"禁用的拓扑不该留下可点的 href：{html}"
        )
        assert "跨边界范围推不出唯一汇点" in html, (
            f"禁用时要写明原因：{html}"
        )

    def test_each_filter_group_highlights_exactly_one_choice(self):
        """每一组各有且仅有一个选中项——两组是两个独立的选择，不是同一个

        断言「整页只有一个 active」是错的：视图组选一个、范围组也选一个，
        那是两个轴各自的状态。判据得按组数。
        """
        for view, scope in (("grid", "WMS"), ("topology", "WMS")):
            html = _run_filters(SCOPE_LAYOUTS, view, scope)
            groups = html.split('class="filter-group"')[1:]
            assert len(groups) == 2, (
                f"应当有视图 / 范围两组，实际 {len(groups)} 组：{html}"
            )
            for g in groups:
                n = g.count('class="seg-item active"')
                assert n == 1, (
                    f"view={view} scope={scope}：每组应恰好一个 active，"
                    f"实际 {n} 个"
                )
            assert 'aria-selected="true"' in html, f"aria-selected 没跟上：{html}"
            assert 'aria-selected="false"' in html, f"非选中项也该标 false：{html}"
            # 范围组用 aria-current（它是筛选，不是 tab 切换）
            assert 'aria-current="true"' in html, f"范围组的当前项没标：{html}"

    def test_the_sidebar_is_the_task_list_and_owns_no_axis(self):
        """侧边栏搬成「活儿」列表：它不拥有视图轴，也不再列盒子

        改版前的判据是「侧边栏只剩盒子列表」——中间那栏已经把盒子画全了，
        左栏再列一遍是同一份信息的第二遍。现在左栏搬成**活儿**：
        「现在有哪些活儿在飞」，中间那栏才是「场」（盒子和接线）。

        所以这里守三件事：
        ① 侧边栏不拥有视图轴（视图是内容区顶部筛选条的事）；
        ② 侧边栏**不再**列盒子（盒子在中间）；
        ③ 侧边栏只生成活儿链接，不生成总览链接。
        """
        sidebar = _extract_js_function("renderTaskList")
        assert "VIEW_TOPOLOGY" not in sidebar, (
            "侧边栏不该再渲染视图选项——它搬进内容区顶部的筛选条了"
        )
        assert "currentScopeLayout" not in sidebar, (
            "侧边栏不该再算「这个范围能不能画环」——那是筛选条的事"
        )
        # 盒子清单搬走了：中间那栏已经画全，左栏再列一遍是重复。
        assert "boxHref(" not in sidebar, (
            "侧边栏不该再生成盒子详情链接——盒子在中间那栏"
        )
        assert "taskHref(" in sidebar, "活儿项要能点进去（真链接）"
        # 只查「没有 overviewHref」有盲区：有人用**硬编码** href 加回一个
        # 范围段也照样滑过去。结构判据没有盲区——侧边栏只准有一个分组。
        assert sidebar.count('side-group"') == 1, (
            "侧边栏只该剩「活儿」一个分组，实际 "
            f"{sidebar.count('side-group')} 个——范围被搬回来了"
        )
        assert "renderFilters" in HTML_PAGE, "顶部筛选条的渲染函数不见了"

    def test_both_columns_are_tab_bars_driven_by_the_same_mechanism(self):
        """左栏（任务管理）和右栏（操作管理）**共用同一套 Tab 机制**

        两栏长得一样不是巧合，是**同一段代码**渲出来的——
        样式、切换逻辑、状态机各一份。
        两处各写一套 → 改一处忘一处，右栏就慢慢长得跟左栏不一样了。

        判据跑的是**真代码**（node 里真跑两栏各自的渲染函数），看它们
        吐出来的结构：
        - 每栏都有 Tab 条 + 面板区，且两者**平级**
        - 每个 Tab 都有对应的一个面板，一个都不多
        - 恰好一个 Tab、恰好一个面板是当前选中的
        """
        for name, html in (
            ("左栏", _render_sidebar_html()),
            ("右栏", _render_rail_html()),
        ):
            tree = _ClassParents(html)
            parent = tree.parent_of
            assert "panel-tabs" in parent, f"{name}没有 Tab 条"
            assert "panel-panels" in parent, f"{name}没有面板区"
            # Tab 条和面板区**平级**：Tab 条不在面板区里面
            assert parent.get("panel-tabs") == (), (
                f"{name}的 Tab 条被塞进了某个面板里——它得跟面板区平级，"
                "否则切 Tab 时它跟着一起消失"
            )
            assert parent.get("panel-panels") == (), (
                f"{name}的面板区不在栏的顶上（它被别的元素包住了）"
            )
            # 每个 Tab 一个面板，一个都不多
            assert tree.count.get("panel-tab") == tree.count.get("panel-panel"), (
                f"{name}的 Tab 数（{tree.count.get('panel-tab')}）和面板数"
                f"（{tree.count.get('panel-panel')}）对不上——"
                "有 Tab 没有面板，点进去是空的"
            )
            assert tree.count.get("panel-tab", 0) >= 1, f"{name}连一个 Tab 都没有"
            # 恰好一个选中：Tab 和面板各一个
            assert html.count("is-active") == 2, (
                f"{name}当前选中的 Tab 和面板必须各恰好一个"
                f"（实际 {html.count('is-active')} 处）"
            )

    def test_the_two_columns_have_their_own_tab_registries(self):
        """两栏各有自己的注册表：左栏任务管理，右栏操作管理

        加一个功能 = 在对应那张表里加一行（id + 标签 + 渲染函数）。
        两张表**分开**：左栏的功能不能混进右栏——
        「这栏有哪些功能」是这栏的事。
        """
        side = _js_const_block("SIDE_TABS")
        rail = _js_const_block("RAIL_TABS")
        assert "id: 'tasks'" in side and "label: '任务列表'" in side, (
            "左栏的「任务列表」没在左栏注册表里"
        )
        assert "id: 'records'" in rail and "label: '操作记录'" in rail, (
            "右栏的「操作记录」没在右栏注册表里"
        )
        assert "任务列表" not in rail, "任务列表是左栏的功能，别混进右栏"
        assert "操作记录" not in side, "操作记录是右栏的功能，别混进左栏"

    def test_the_rail_only_explains_itself_when_it_differs(self):
        """右栏那行提示，**只在它跟默认不一样的时候**才出现

        一般视图：Tab 叫「操作轨迹」，每张卡是「盒子名 + 时间 + op 列表」，
        而且每只盒子**只列一条**——「每只盒子最近一次履约的 op 执行顺序」
        是把眼前就有的东西又说一遍 → **不写**。

        选了任务时：给的是**这件任务里那次运行**的轨迹，
        不是盒子最近一次（盒子后来又跑过别的任务）→ **必须写**，
        而且不能照抄「最近一次」那个说法（在任务视图里它是另一回事）。
        """
        general = _render_rail_html()
        assert 'class="panel-note"' not in general, (
            "一般视图不用解释「每只盒子最近一次」——每只盒子只列一条，"
            "列出来的那条就是它"
        )

        in_task = _render_rail_html(task="req_set_nl_3f6f10b5")
        assert 'class="panel-note"' in in_task, (
            "选了任务时必须说明这是**这件任务里**那次运行的轨迹——"
            "不是盒子最近一次（它后来又跑过别的任务）"
        )
        note = re.search(r'<div class="panel-note">([^<]*)</div>', in_task)
        assert note and "这件任务里" in note.group(1), (
            "任务视图的说明要写明是「这件任务里」"
        )
        assert "最近一次" not in (note.group(1) if note else ""), (
            "任务视图里别说「最近一次」——那是盒子最近一次，不是这件任务那次"
        )

    def test_the_rail_title_lives_on_the_tab_not_in_the_panel(self):
        """右栏的「操作记录」住在 Tab 条上，面板里不许再写一遍

        同一个名字一屏出现两次就是噪音；而且它是**同一份信息两处**
        ——两份事实迟早不一致。

        面板里那行「口径」小字（什么时候出现、说什么）由另一条守卫管
        （`test_the_rail_only_explains_itself_when_it_differs`）。
        """
        html = _render_rail_html(op_trails=[{
            "box_id": "wms_ops_box", "display_name": "WMS Ops Box",
            "at": "2026-11-25T08:53:12",
            "ops": [{"op_id": "ops_intake", "status": "completed"}],
            "declared_ops": ["ops_intake"],
        }])
        assert html.count("操作记录") == 1, (
            "「操作记录」出现 "
            f"{html.count('操作记录')} 次——它住在 Tab 条上，面板里别再写一遍"
        )

    def test_the_filters_collapse_to_a_narrow_tab_when_the_map_needs_the_height(self):
        """筛选条收成左边缘一条窄标签——那 97px 要让给图

        图是按可视高度卡满的（k = 可视高度 / 画布高度）：
        筛选条原来横在画面**上面**一整行（97px），固定头因此一直占着高度。
        挪进浮层抽屉、默认收起后，固定头空出来 → 图大 21%。

        把手上的字是**固定的 `beebox`**——它答的是「这一层是什么」
        （跟右边那条「资产」对称），不再写当前选择。
        「视图 · 范围」那串字原来是为了「收起时也看得见当前范围」，
        现在它搬进了**悬停提示**（renderFilterLayer 写的 title）和地址栏，
        展开态的芯片照样写着当前选择——所以把手上那一串不许再回来。
        """
        collapsed = _run_filters(
            SCOPE_LAYOUTS, "topology", "WMS", opts={"collapsed": True}
        )
        assert 'class="filter-tab-text"' in collapsed, (
            "收起态是一条窄标签"
        )
        text = re.search(r'<span class="filter-tab-text">(.*?)</span>', collapsed)
        assert text and text.group(1) == "beebox", (
            f"把手上的字应当是 beebox（{collapsed!r}）"
        )
        # 当前选择不再写在把手上（它搬进了悬停提示 / 地址栏 / 展开态芯片）
        assert "拓扑" not in collapsed and "WMS" not in collapsed, (
            f"把手不该再写当前选择（{collapsed!r}）"
        )
        # 还能点开：收起态留着那个小箭头
        assert 'class="filter-tab-caret"' in collapsed, (
            f"把手要留着展开的箭头（{collapsed!r}）"
        )
        # 芯片收起来了（不然折叠了个什么）
        assert "seg-item" not in collapsed, (
            "收起态不该还带着芯片——那就不是收起"
        )
        # 当前选择搬到了悬停提示里：title 得还写着视图 / 范围，
        # 否则收起时读者就完全看不出自己看的是哪个范围了。
        layer = _extract_js_function("renderFilterLayer")
        assert "视图：" in layer and "范围：" in layer, (
            "收起态把当前选择搬进了悬停提示——title 里得还写着视图 / 范围"
        )

    def test_the_expanded_filters_still_carry_every_chip_and_a_collapse_switch(self):
        """展开态：芯片全在 + 还能再收起

        收起是为了让位，**不是**把选择藏起来——
        展开时必须能再收回去。
        """
        expanded = _run_filters(
            SCOPE_LAYOUTS, "topology", "WMS", opts={"collapsible": True}
        )
        assert "seg-item" in expanded, "展开态要有芯片"
        assert 'class="filter-toggle"' in expanded, "展开态也要有收起开关"
        assert "data-filter-toggle" in expanded, "收起开关要能被点到"

    def test_the_filters_live_in_one_floating_drawer_of_both_views(self):
        """筛选条是**中栏左边缘的浮层抽屉**——两个视图共用一层

        以前是**两个家**：拓扑视图在地图左边（固定头空出来），
        网格视图在固定头（顶上横着 97px 的芯片）。
        两个家 = 读者得记「网格视图的筛选条在哪」，
        而且顶上那一行是竖向空间——图是按可视高度卡满的。

        现在是**一层浮层**（`.filter-layer`）：中栏左边缘一条窄标签，
        点开滑出芯片面板，**浮在画面上面**（不推挤画面），
        **默认收起**。两个视图共用它——「筛选条在哪儿」只有一个答案。

        这里查的是**接线**（谁把什么写进哪里），所以看源码；
        筛选条本身的形态由上面两条在 node 里真跑验。
        """
        render = _extract_js_function("render")
        # 固定头整个没了：中栏不再有 content-head
        assert "content-head" not in HTML_PAGE, (
            "中栏不该再有固定头——筛选条在浮层抽屉里，"
            "顶上那 97px 要让给图"
        )
        # 抽屉是**一层**（不是每个视图各写一份）
        assert 'class="filter-layer"' in HTML_PAGE, (
            "中栏缺筛选浮层"
        )
        assert 'id="filter-tab"' in HTML_PAGE and 'id="filter-drawer"' in HTML_PAGE, (
            "浮层缺把手（窄标签）或面板（芯片）"
        )
        assert render.count("renderFilterLayer(data)") == 1, (
            "两个视图共用这一层——只在渲染完之后刷新一次"
        )
        # **浮层**：不占布局（图不会被推走）
        code = _strip_js_comments(HTML_PAGE)
        assert ".filter-layer {" in code and "position: absolute" in code, (
            "筛选浮层得是浮层——占布局就把图挤走了"
        )
        assert ".filter-drawer.is-open" in code, (
            "抽屉要有开合态"
        )

    def test_the_card_shows_the_component_chain_with_the_plugins_underneath(self):
        """右栏那张卡是三层：**盒子 → 组件 → 插件**

        - 组件行带**接口契约**（吃什么 → 吐什么）——
          组件 id 就是 op id（执行记录里已有一份，不抄第二份），
          接口契约是组件这一层**唯一多出来的信息**；
        - 插件层**默认收起**（`<details>` 不带 open）：
          一屏塞不下（全展开是几百行），
          而默认要回答的是「谁对什么做了什么」，插件是细节；
        - 没有插件的行**不套 details**：不能展开的行不该假装能展开。
        """
        html = _render_rail_html(op_trails=[{
            "box_id": "wms_ops_box", "display_name": "WMS Ops Box",
            "at": "2026-11-25T08:53:12",
            "ops": [
                {"op_id": "op1", "status": "completed"},
                {"op_id": "op2", "status": "completed"},
            ],
            "declared_ops": ["op1", "op2"],
            "components": [
                {"op_id": "op1", "input": "s_in", "output": "s_out",
                 "leaves_artifact": False,
                 "plugins": [
                     # 跑过的那个
                     {"id": "gate", "extension_point": "op.before"},
                     # **配了但没调用的那个**（最该被看见的那种）
                     {"id": "watcher", "extension_point": "op.after"},
                 ]},
                {"op_id": "op2", "input": "s_out", "output": "s_out",
                 "leaves_artifact": True, "plugins": []},
            ],
            "plugins": [
                {"id": "gate", "extension_point": "op.before",
                 "granularity": "per_call", "status": "rejected",
                 "calls": 1, "error": "输入不合法", "error_kind": "", "op_id": "op1"},
            ],
            # **这次运行有插件执行记录**（不是加落盘之前跑的）
            "has_plugin_trace": True,
        }])
        # **组件行 + 接口契约**
        assert "split" not in html  # 组件名来自声明，这里是 op1
        assert "op1" in html and "s_in" in html and "s_out" in html, html
        assert 'class="rail-op-io"' in html, html
        # **插件层默认收起**
        assert '<details class="rail-comp">' in html, html
        assert "<details class=\"rail-comp\" open" not in html, "插件层默认必须收起"
        # **执行事实 + 「配了但没调用」都在**
        assert "未调用" in html, html
        assert "输入不合法" in html, html

    def test_an_old_record_shows_no_plugins_instead_of_making_them_up(self):
        """旧记录没有插件字段 → 显示成「没挂插件」，不报错也不编造

        跟 `has_trace` 同一族纪律：没轨迹时画一串「未执行」等于编造那次运行。

        **更狠的一种编造是「未调用」**：旧记录压根没有插件执行记录，
        那不是「没调用」，是**不知道**——
        写成「未调用」就是替那次运行编了一个结论。
        所以旧记录只说「没有插件执行记录」，不列徽标、不说「未调用」。
        """
        html = _render_rail_html(op_trails=[{
            "box_id": "wms_ops_box", "display_name": "WMS Ops Box",
            "at": "2026-11-25T08:53:12",
            "ops": [{"op_id": "op1", "status": "completed"}],
            "declared_ops": ["op1"],
            # **旧记录**：没有 plugin_trace 这个字段
            "has_plugin_trace": False,
            "components": [
                {"op_id": "op1", "input": "s_in", "output": "s_out",
                 "leaves_artifact": False,
                 "plugins": [{"id": "gate", "extension_point": "op.before"}]},
            ],
        }])
        assert "op1" in html, html
        # **没有插件徽标**（不编造）
        assert "rail-op-plugins" not in html, html
        # 也不套 details（不能展开的行不该假装能展开）
        assert "<details" not in html, html
        # **明说没有记录**（照实说没有）
        assert "没有插件执行记录" in html, html
        # **更不能写成「未调用」**——那是替那次运行编结论
        assert "未调用" not in html, html

    def test_a_click_on_the_handle_is_judged_by_the_event_path(self):
        """点击「发生在哪」要按**事件路径**判，不能按 `ev.target.closest()`

        **这个 bug 真实发生过**（2026-12-02 实测撞出来）：
        点把手里的**文字**时，toggle 会把把手的内容重建 →
        被点的那个节点**脱离 DOM** → 紧接着跑的「点外面就收起」处理器
        再算 `target.closest('.filter-layer')` 时**找不到祖先**
        （它已经不在文档里了）→ 认定「点在浮层外面」→ 立刻收回去。

        于是**点文字没反应、点按钮空白处才有反应**——
        「点击不灵敏」的根因不是命中区域小，是**自己把自己关掉了**。

        `composedPath()` 是事件**分发时**的路径快照：哪怕那个节点
        后来被替换掉，路径里它还在 ✓。
        """
        # node 里真跑 clickWasInside：给一个「target 已脱离 DOM、
        # 但事件路径里仍有浮层」的事件，它必须说「在里面」。
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            pytest.skip("没有 node，跳过点击判定守卫")
        src = "\n".join([
            _extract_js_function("clickWasInside"),
            # 一个**脱离 DOM** 的节点：closest() 在它身上找不到祖先
            "const detached = { closest: () => null, matches: () => false };",
            # 事件路径里仍然有浮层（分发时的快照）
            "const layer = { matches: (sel) => sel === '.filter-layer' };",
            "const ev = { target: detached, composedPath: () => [detached, layer] };",
            "console.log(clickWasInside(ev, '.filter-layer'));",
        ])
        proc = subprocess.run([node, "-e", src], capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, f"node 跑 clickWasInside 失败：\n{proc.stderr}"
        assert proc.stdout.strip() == "true", (
            "脱离 DOM 的 target 也要按事件路径判——"
            "用 target.closest() 的话，点文字会被误判成「点在浮层外面」，"
            "刚打开就被自己关掉（这就是「点击不灵敏」的根因）"
        )

        # 左右两层的「点外面就收起」都走这一个判断
        # （这两个才是会被自己点开的那个坑咬到的）
        for fn in ("initFilterToggle", "initObjectToggle"):
            src = _extract_js_function(fn)
            assert "clickWasInside(ev, '.filter-layer')" in src \
                or "clickWasInside(ev, '.object-layer')" in src, (
                f"{fn} 的「点外面就收起」必须按事件路径判——"
                "用 target.closest() 的话，点文字会被误判成「点在浮层外面」，"
                "刚打开就被自己关掉"
            )
            assert ".closest('.filter-layer')" not in src \
                and ".closest('.object-layer')" not in src, (
                f"{fn} 里还有用 target.closest() 判点击的地方"
            )

    def test_the_right_edge_has_an_object_layer(self):
        """中栏**右边缘**有一条跟左边对称的浮层：资产

        左边那条答「我现在看的是哪一批盒子」（视图 · 范围），
        右边这条答「**这些盒子动的是哪些业务对象**」——
        看图的时候这两个都在眼前，不必跑到右栏去找。

        同样：默认收起、浮在画面上面（不推挤画面）、点别处收起。
        """
        page = HTML_PAGE
        assert 'id="obj-tab"' in page, "中栏右边缘缺那条把手"
        assert 'id="obj-drawer"' in page, "中栏右边缘缺那个抽屉"
        code = _strip_js_comments(page)
        assert ".object-layer {" in code and "position: absolute" in code, (
            "右边缘那层得是浮层——占布局就把图挤走了"
        )
        assert ".obj-drawer.is-open" in code, "抽屉要有开合态"

    def test_the_object_layer_lists_each_box_and_its_target(self):
        """抽屉里是**每只盒子 → 它的资产**（类别 + 标识）

        数据来自**同一份事实**：落盘记录里的 subject_ref / subject_kind
        （盒子自己声明的，归档和左栏的任务列表用的也是它 ✓）。
        """
        html = _render_object_layer_html(op_trails=[{
            "box_id": "wms_ops_box", "display_name": "WMS Ops Box",
            "at": "2026-11-25T08:53:12",
            "subject_kind": "ops_event", "subject_ref": "ops_7e0027d4",
        }])
        assert "WMS Ops Box" in html, html
        assert "ops_event" in html, html
        assert "ops_7e0027d4" in html, html

    def test_a_box_without_an_object_says_so_instead_of_making_one_up(self):
        """没有归属对象的盒子**照实说没有**——不拿别的数来凑"""
        html = _render_object_layer_html(op_trails=[{
            "box_id": "wms_ops_box", "display_name": "WMS Ops Box",
            "at": "2026-11-25T08:53:12",
            "subject_kind": None, "subject_ref": None,
        }])
        assert "没有归属对象" in html, html

    def test_the_object_layer_filters_by_scope_like_the_rail(self):
        """这一层也要按**范围**过滤

        范围换了「看哪些盒子」，这一层就得跟着换——
        Learning 的地图旁边挂着 WMS 的对象，两件事对不上。
        """
        html = _render_object_layer_html(op_trails=[{
            "box_id": "some_other_box", "display_name": "别的盒子",
            "at": "2026-11-25T08:53:12",
            "subject_kind": "requirement", "subject_ref": "req_1",
        }])
        assert "req_1" not in html, html

    def test_the_card_shows_the_composite_hierarchy(self):
        """复合组件（盒内的一段）在卡片里**缩进**显示（递归组合 M8）

        盒子 → 复合组件 → 作业组件：
        复合组件是**一层**，不是一跳——它跟它的子组件缩进一级 ✓
        """
        html = _render_rail_html(op_trails=[{
            "box_id": "wms_ops_box", "display_name": "WMS Ops Box",
            "at": "2026-11-25T08:53:12",
            "ops": [
                {"op_id": "stage", "status": "completed"},
                {"op_id": "work", "status": "completed"},
            ],
            "declared_ops": ["stage", "work"],
            "components": [
                {
                    "op_id": "stage", "input": "s_in", "output": "s_out",
                    "leaves_artifact": False, "plugins": [], "composite": True,
                    "children": [
                        {
                            "op_id": "work", "input": "s_in", "output": "s_mid",
                            "leaves_artifact": False, "plugins": [],
                            "composite": False, "children": [],
                        },
                    ],
                },
            ],
            "has_plugin_trace": True,
        }])
        assert "stage" in html and "work" in html, html
        # 复合组件标成「段」（它是一层，不是一跳）
        assert ">段<" in html, html
        # **子组件缩进**（递归的层级要在界面上看得见）
        assert "padding-left:14px" in html, html

    def test_the_rail_is_one_record_card_not_two_tabs(self):
        """右栏 = **一张卡**（主谓宾），不是两个 Tab

        以前是「操作对象」+「操作轨迹」两个 Tab，但它们打的是**同一份列表**
        （每只盒子最近一次履约），只是各显示其中一部分：
        轨迹有主语（盒子）+ 谓语（op），没有宾语（业务对象）；
        对象有主语 + 宾语，没有谓语。
        于是**主语出现两次**，读者为了读完整一句
        （「谁，对什么，做了什么」）得来回切 Tab。

        现在合成一张卡：同一次履约的记录，主谓宾一次读完。
        """
        rail = _js_const_block("RAIL_TABS")
        assert "id: 'records'" in rail, "右栏该有「操作记录」这个 Tab"
        assert "label: '操作记录'" in rail, "Tab 的名字不对"
        assert "render: renderRailRecords" in rail, "Tab 要有渲染函数"
        assert "id: 'objects'" not in rail and "id: 'trails'" not in rail, (
            "两个 Tab 应该合成一张卡——它们打的是同一份列表，"
            "主语会因此出现两次"
        )
        # 默认落在第一个（跟左栏一致）
        assert _js_let("_railTab") == "let _railTab = 'records';", (
            "默认 Tab 应该落在第一个（操作记录）"
        )

    def test_the_card_shows_the_kind_and_the_id(self):
        """那张卡里要写清**类别 + 标识**

        只写标识分不出是「这条需求的一次运维」还是一个「运维事件」——
        类别和标识可能撞字符串（这正是模型里 `subject_kind` 存在的原因）。

        同一份事实，不新算：每条履约记录都带着 subject_ref / subject_kind，
        那是**盒子自己声明的**（core/models.py 的 subject_ref_* 三个字段），
        归档和左栏的任务列表用的就是它 ✓。
        """
        html = _render_rail_html(op_trails=[{
            "box_id": "wms_ops_box", "display_name": "WMS Ops Box",
            "at": "2026-11-06T19:33:04",
            "ops": [], "declared_ops": [],
            "subject_kind": "ops_event", "subject_ref": "ops_7e0027d4",
        }])
        assert "ops_event" in html, "要写清对象是哪一类"
        assert "ops_7e0027d4" in html, "要写清对象的标识"

    def test_a_box_without_an_object_says_so_instead_of_making_one_up(self):
        """没有归属对象的盒子照实说没有——不拿别的数来凑

        小票捕获、档案同步这类盒子本来就不针对某个特定业务对象，
        硬给它安一个对象就是编造。

        （用范围内的盒子：`wms_ops_box`——范围外的会被**正确地**过滤掉 ✓，
        那正是另一条守卫在守的事。）
        """
        html = _render_rail_html(op_trails=[{
            "box_id": "wms_ops_box", "display_name": "WMS Ops Box",
            "at": "2026-10-18T21:33:39",
            "ops": [], "declared_ops": [],
            "subject_kind": None, "subject_ref": None,
        }])
        assert "没有归属对象" in html, (
            "这次运行没有归属对象，要照实说"
        )

    def test_the_card_filters_by_scope(self):
        """这一栏也要按**范围**过滤

        范围换了「看哪些盒子」，这一栏就得跟着换——
        Learning 的地图旁边挂着 WMS 的记录，两件事对不上。
        """
        src = _extract_js_function("renderRailRecords")
        assert "scopeBoxIds(data)" in src and "scope.has(t.box_id)" in src, (
            "右栏这一栏没按范围过滤——范围外的盒子会混进来"
        )

    def test_the_task_list_tab_is_registered_with_its_label(self):
        """Tab 的名字在**注册表**里，不在段标题里

        「任务列表」这四个字现在住在 Tab 条上。注册表是**唯一真源**：
        以后加 Tab 的人照着这张表加，标签、面板、切换逻辑都不用另写一遍。
        """
        tabs = _js_const_block("SIDE_TABS")
        assert "id: 'tasks'" in tabs, "「任务列表」这个 Tab 没在注册表里"
        assert "label: '任务列表'" in tabs, "Tab 的名字写错了"
        # 名字不许在面板里再写一遍：同一个名字一屏出现两次就是噪音
        # （先剥注释——注释里当然会提到这个名字）
        task_list = _strip_js_comments(_extract_js_function("renderTaskList"))
        assert "任务列表" not in task_list, (
            "「任务列表」已经住在 Tab 条上了，面板里别再写一遍"
        )

    def test_the_scope_note_only_says_what_is_not_said_elsewhere(self):
        """口径说明**只在别处没说过的时候**才出现

        - **范围**：写在中栏的「范围」chip 上（右栏的小标题还写着一遍）。
          左栏再说一遍就是**同一份信息的第二遍**——两份事实迟早不一致，
          而且读者要把同一句话读两遍。所以范围页**不写**这行。
        - **盒子**：页面上**没有任何地方**说明「这一栏被这只盒子过滤过」
          （盒子页的中栏是这只盒子的详情，不是清单）→ 这行必须留着，
          而且必须是**一句完整的话**（不能是悬空的定语）。
        """
        tasks = [{"ref": "t1", "at": 0, "state": "completed",
                  "boxes": [{"box_id": "wms_ops_box",
                             "display_name": "WMS Ops Box",
                             "status": "completed"}]}]

        # 范围页：不写这行
        scope_html = _render_sidebar_html(tasks=tasks)
        assert 'class="panel-note"' not in scope_html, (
            "范围已经写在「范围」chip 上了，左栏不要再写一遍——"
            "同一份信息两处，就是两份事实"
        )

        # 盒子页：写，而且必须是完整句
        box_html = _render_sidebar_html(tasks=tasks, box_filter="wms_ops_box")
        m = re.search(r'<div class="panel-note">([^<]*)</div>', box_html)
        assert m, (
            "盒子页要写清这一栏被过滤过——页面上没有别的地方说这件事，"
            "读者会以为这就是全平台的任务清单"
        )
        text = m.group(1)
        assert text.startswith("只列"), (
            f"口径说明是悬空的定语（{text!r}）——"
            "标题搬进 Tab 之后它没了主语，读起来像 Tab 的副标题，"
            "其实说的是列表的口径"
        )
        assert "任务" in text, (
            f"口径说明要写清列的是什么（{text!r}）"
        )

    def test_the_page_header_is_just_the_title(self):
        """副标题和 in-flight 计数都删了，标题改名

        先剥注释再查：解释「这次为什么删掉它们」的注释里**正好写着**
        这些文案（「beeBoxes in Flight (N)」）。不剥的话守卫命中的是
        注释，删没删都绿——守的是散文，不是页面。
        """
        code = _strip_js_comments(HTML_PAGE)

        assert "<h1>BeeOS Fulfillment Center</h1>" in HTML_PAGE
        assert "BeeBox Fulfillment Overview" not in code, (
            "旧标题还在（<title> 或 h1）"
        )
        assert "auto-refresh every 2s" not in code, (
            "「beeOS Kanban · live view · auto-refresh every 2s」删了"
        )
        assert "beeBoxes in Flight" not in code, (
            "「beeBoxes in Flight (N)」删了——数字和侧边栏清单重复"
        )
        assert "box-count" not in code, (
            "box-count 元素和同步它的死代码都要一起删干净"
        )

    def test_the_header_names_the_platform_and_the_box_names_stay(self):
        """抬头写**平台**的名字（BeeOS）；盒子的名字（BeeBox）一个字不动

        两个面板是**不同层级**的东西：
        - **BeeOS Workshop**（体检台）——层级在**盒子**：这只盒子声明得对不对
        - **BeeOS Fulfillment Center**（本页面）——层级在**平台**：
          哪个协作范围有哪些盒子、谁交给谁、跑得怎么样

        两个页面是**同一个服务里的两个页面**（`/workshop` 和 `/`），
        页头都写**产品名**（BeeOS）：页头写子对象名（BeeBox），
        两个面板都叫「BeeBox X」，读者分不清自己看的是盒子还是平台。

        **反过来也不许改**：工作台是「BeeOS Workshop」（做盒子的地方，
        另一个页面 ✓），盒子族的名字在界面上是 **BeeBox**（大写），
        改成 beeOS 才是把层级说反。
        """
        code = _strip_js_comments(HTML_PAGE)

        # 平台层：抬头 = 平台名 + 画面角色
        assert "<h1>BeeOS Fulfillment Center</h1>" in HTML_PAGE, (
            "抬头的平台名不对——看板是 BeeOS 的履约面，层级在平台"
        )
        assert "<title>BeeOS Fulfillment Center</title>" in HTML_PAGE, (
            "标签页标题也该是平台名（原来还挂着「— beeOS Kanban」，重复）"
        )
        assert "BeeBox Fulfillment" not in code, (
            "旧抬头「BeeBox Fulfillment Center」还在——那是盒子名占了平台的位置"
        )

        # 盒子层：盒子的名字不许改成平台名
        assert "BeeOS Map" not in code, (
            "别把盒子族的名字改成「BeeOS Map」——那不是系统名"
        )

    def test_the_ui_writes_both_product_names_the_same_way(self):
        """界面上两个产品名**一样大写**：BeeOS（平台）/ BeeBox（盒子）

        同一个词两种写法（`beeOS` 跟 `BeeBox Map` 并排）看着像两样东西——
        这不是风格问题，是**名字不一致**：读者会以为平台和盒子族是两个厂商的。

        界面上（抬头 / 标签页标题 / 图例标签 / 空状态 / 命令行输出）：
        BeeOS、BeeBox，一律大写。

        **文档和代码散文里的小写不算**：那里的「beeBox」说的是
        「一只盒子」这个概念（core.models - beeBox Definition 顶层数据结构），
        不是产品名——产品名在界面上才大写。
        """
        code = _strip_js_comments(HTML_PAGE)
        # 命令行那两句不在页面里，在模块源码里（CLI 也是看得见的界面）
        import inspect

        import kanban.web as web_mod

        module_src = inspect.getsource(web_mod)

        # 界面上不许出现小写的产品名
        for wrong in ("beeOS Fulfillment", "no beeBoxes registered"):
            assert wrong not in code, (
                f"界面上的产品名还写着「{wrong}」——界面上统一大写："
                "BeeOS / BeeBox"
            )
        assert "beeOS Kanban Web" not in module_src, (
            "命令行里的产品名还写着「beeOS」——界面上统一大写：BeeOS / BeeBox"
        )
        # 盒子那边的大写不许回退
        assert "(no BeeBoxes registered)" in code, (
            "空状态里的产品名也要大写（BeeBoxes）"
        )
        assert "BeeOS Kanban Web dashboard" in module_src, (
            "命令行里的产品名也要大写（BeeOS）"
        )

    def test_deleting_markup_also_deletes_its_css(self):
        """删掉的元素不许留下孤儿 CSS

        .subtitle 和 .side-note 各只有一个产家，两个产家都随这次改动搬走了。
        留着样式就是「以后有人照着这个 class 写 markup，写出来是隐形的」。
        """
        code = _strip_js_comments(HTML_PAGE)
        for css in (".subtitle {", ".side-note {"):
            assert css not in code, f"{css} 已经没人用了，删掉"

    def test_the_caption_is_left_aligned_and_the_cube_stays_centred(self):
        """立方体居中、文字左对齐，是两件独立的事

        以前整张卡 text-align:center，立方体居中对，文字跟着居中就错了：
        名字长短不一于是每张卡首行起点都不同，ROLE 折行后第二行还是居中，
        卡片底部参差。所以立方体自己居中（auto margin），铭牌管自己的文字。
        """
        assert ".cube-caption { text-align: left;" in HTML_PAGE, (
            "铭牌文字应当左对齐"
        )
        assert ".cube-scene { margin-left: auto; margin-right: auto; }" in (
            HTML_PAGE
        ), "立方体要自己居中，不能靠整张卡 text-align 带着走"
        assert "text-align: center" not in HTML_PAGE.split(".cube-caption")[1][:80], (
            ".cube-caption 上不该再有 text-align: center"
        )

    def test_the_spec_label_column_still_has_a_fixed_width(self):
        """标签列定宽不能丢——那是纵向当表扫的基础"""
        assert ".spec-row .k {" in HTML_PAGE
        assert "width: 104px" in HTML_PAGE, (
            "标签列的定宽被改掉了，8 张卡片的规格行就散开了"
        )


class TestTheThreeRegionsAreVisuallySeparate:
    """头部 / 左侧导航 / 右侧内容要分得开，页面也不该有假的滚动条"""

    def test_the_side_columns_are_a_third_of_the_middle_one(self):
        """两侧栏 = 中栏的 **1/3**（1fr : 3fr : 1fr）

        两侧栏是**读数**（有哪些任务在飞 / 刚才跑了哪几步），
        中栏是**画面**。以前两侧栏是写死的 232 / 280px，
        视口一变它们跟中栏的比例就乱跳——宽屏上中栏越拉越宽，
        两侧栏纹丝不动，于是「一张大图旁边两堵窄墙」。

        按比例分，三栏在任何视口下都是同一个关系。
        """
        code = _strip_js_comments(HTML_PAGE)
        assert "grid-template-columns: 1fr 3fr 1fr;" in code, (
            "三栏要按 1:3:1 分（两侧栏 = 中栏的 1/3）"
        )
        # 网格列默认 min-width:auto（不许比内容窄）——
        # 任务标题那种长文本会把侧栏顶宽，整页就被撑出横向滚动。
        assert (
            "body:not(.single-box) .sidebar," in code
            and "body:not(.single-box) .rail { min-width: 0; }" in code
        ), "三列都要放开 min-width，才真的按 1:3:1 分"
        # 单盒详情页是另一套布局（它没有右栏），不能被这条规则套上
        assert "body:not(.single-box) .page-body" in code, (
            "1:3:1 只作用在总览页"
        )

    def test_the_body_measures_its_min_height_including_padding(self):
        """body 必须 box-sizing:border-box，否则永远多出 64px 可滚

        `min-height:100vh` 量的是**内容盒**，padding:32px 加在它外面——
        于是页面总高恒等于 100vh + 64px，内容再短也多出 64px 可滚，
        右侧永远挂一条滚动条，而读者根本没东西可滚。

        这条曾经只在单盒视图里设过（那里本来就要 border-box），总览页一直漏着。
        """
        body_rule = HTML_PAGE[
            HTML_PAGE.index("body {") : HTML_PAGE.index("h1 {")
        ]
        assert "box-sizing: border-box" in body_rule, (
            "body 少了 box-sizing:border-box —— min-height:100vh 量的是内容盒，"
            "上下 padding 会加在外面，于是内容再短也多出 64px 可滚"
        )

    def test_the_three_regions_each_have_their_own_surface(self):
        """三块各有各的表面，压在同一张底色上就分不出来"""
        code = _strip_js_comments(HTML_PAGE)
        # 头部 / 侧栏 / 内容区三处都要有白底 + 描边的卡片
        assert code.count("background: #fff; border: 1px solid #dbe3ec") >= 3, (
            "头部 / 侧栏 / 内容区应当各是一张白底描边的卡片，"
            "否则三块全糊在同一张底色上"
        )
        for sel in (".page-head {", ".sidebar {", "body:not(.single-box) #content {"):
            assert sel in code, f"{sel} 这块区域不见了"

    def test_the_content_card_is_withheld_from_the_single_box_page(self):
        """单盒详情页不能套内容卡片

        盒子那块自己有边框有底（beebox-frame），外面再套一层内容卡片
        就是框里套框——两层 padding 白吃高度，两层描边也把「这是一只盒子」
        这件事说两遍。
        """
        assert "body:not(.single-box) #content {" in HTML_PAGE, (
            "内容区卡片必须排除 single-box —— 盒子那块自己有边框有底"
        )
        assert "body.single-box .page-head {" in HTML_PAGE, (
            "单盒页的头部卡片要单独收薄（padding 8px），把高度让给四栏"
        )


class TestTheBoxContextIsACatalogCard:
    """BOX CONTEXT 是一张**目录卡**：吃什么、吐什么、跑得怎么样

    为什么这么定：
    - 定位信息（协作边界 / 价值流 / 角色 / 接线）只在**门牌**上说一次。
      卡上再抄一遍 = 同一份信息两处，迟早对不上。
    - 判据不在卡上：声明值和实测值都归 ACCEPTANCE 栏。
    - 指标段要写明是**实测**——读者得知道那些数是履约历史聚合出来的，
      不是这只盒子承诺的判据。
    """

    def test_the_card_only_carries_the_contracts_and_the_measurements(self):
        card = _strip_js_comments(_extract_js_function("renderBoxContext"))
        assert "消费契约" in card and "产出契约" in card, (
            "目录卡的主体是这只盒子的两个契约"
        )
        assert "价值流位置" not in card, (
            "定位归门牌，不该在目录卡上再抄一遍"
        )
        assert "fed_by" not in card and "feeds_into" not in card, (
            "接线归门牌，不该在目录卡上再抄一遍"
        )
        assert "renderBoxMetrics" in card, "目录卡要带着实测指标这一段"
        assert "实测指标" in _strip_js_comments(
            _extract_js_function("renderBoxMetrics")
        ), "指标段要写明是实测，不是判据"

    def test_the_card_keeps_its_own_name(self):
        """那节的名字得是 **BOX CONTEXT**——不许改成 DOMAIN CONTEXT / SCOPE CONTEXT

        两个词都有主了：`domain` 指**领域知识**（DDD），`scope` 指**查看范围**
        （看板当前看的是哪个协作边界，URL `?scope=`）。硬塞进来就是撞车。

        而且这不是「取个好听的名字」的问题：改了名，读者会以为里面装的是
        **整个域**的东西——而它装的是**这只盒子**的一份契约。
        （决定写在 `kanban/trigger.py::box_context()` 的 docstring 里；
        这里让那条决定不再只活在一段注释里。）

        ## 也考虑过 `BOX PROFILE · 盒子概览`，否掉了

        - **英文和中文本来就「不对应」，那不是毛病**：这一页的模式是
          **英文给概念，中文给概念 + 物件化**——
          TASK IN · 投料口 / BEELINE · 履约流水线 / ARTIFACTS OUT · 产出口 /
          ACCEPTANCE · 验收闸。`CONTEXT`（上下文）+ 一张「目录卡」正是在这个模式里。
        - **「概览」是抽象名词**，而这一行五个中文名全是物件（口 / 流水线 / 出口 /
          闸 / 卡）。换过去，它成了这一行里唯一的异类。
        - **PROFILE 太泛**：这节装的是这只盒子自己的**契约 + 实测**。
          PROFILE 什么都能装，读者点进来看到两份契约，会觉得名字比内容大。
        - **改名要连函数一起改**（UI 一词一名），而 `box_context()` 的返回字段
          **全部有人在读**（门牌的接线行就是从它的 `fed_by`/`handoffs` 来的）——
          它装的确实是上下文，名字没毛病。
        """
        card = _strip_js_comments(_extract_js_function("renderBoxContext"))
        assert "BOX CONTEXT" in card, "目录卡的名字必须是 BOX CONTEXT"
        for bad in ("DOMAIN CONTEXT", "SCOPE CONTEXT"):
            assert bad not in card, (
                f"目录卡不许改叫 {bad!r}——"
                f"domain 指领域知识、scope 指查看范围，两个词都撞车；"
                f"而且这节装的是这只盒子的契约，不是整个域的东西"
            )

    def test_the_wiring_row_lives_on_the_nameplate_only(self):
        """接线那一行只在**单盒门牌**上给

        总览的卡片挤在一张环里，接线由画布上的线说；
        每张卡再抄一遍，就是同一份信息两处。
        """
        assert "wiring: true" in _extract_js_function("updateCaption"), (
            "单盒门牌要给出接线那一行"
        )
        assert "wiringRows" in _extract_js_function("captionHtml"), (
            "门牌的接线那一行得由 captionHtml 画"
        )
        assert "captionHtml(box)" in HTML_PAGE, (
            "总览的立方体卡不该带接线那一行"
        )

    def test_a_task_the_server_did_not_select_is_dropped_by_the_frontend(self):
        """服务端没认下的任务，前端不能还留着选中态

        盒子页的 URL 里手塞一个跟这只盒子无关的 task 参数，服务端会当
        没选（task_filter=null）。前端要是还留着 _task，左栏高亮和
        右栏标题就在说一件服务端没认下的事。
        """
        render = _extract_js_function("render")
        assert "data.task_filter" in render, "前端没按服务端口径校准选中态"
        assert "_task = ''" in render, "失效的选中态没被清掉"


def _legacy_op_ids() -> dict[str, str]:
    """从页面里抠出 LEGACY_OP_IDS 这张「旧 op id → 新 op id」别名表"""
    start = HTML_PAGE.index("const LEGACY_OP_IDS = {")
    end = HTML_PAGE.index("};", start)
    return dict(re.findall(r"(\w+):\s*'(\w+)'", HTML_PAGE[start:end]))


class TestTheRenameKeepsHistoryReadable:
    """改名（建模 → 设计）不许把历史变成一片空白

    **产出字段和 op id 都落在盘上**：老记录的产出里是 `model_elements`，
    老记录的 op_trace 里是 `generate_model_elements`。改完名之后，
    读它们的地方必须**两个名字都认**——不然服务器上那批历史运行会显示成
    「这个盒子从没产出过东西」「这次一跳都没跑到」。
    """

    def test_the_old_artifact_field_is_still_readable(self):
        """旧产出（model_elements）还得读得出来"""
        dev_runner = Path(__file__).resolve().parent.parent / (
            "boxes/wms_development/runner.py"
        )
        src = dev_runner.read_text(encoding="utf-8")
        assert '"model_elements"' in src, (
            "开发盒读不到旧产出的 model_elements——旧设计包接不进开发盒"
        )
        assert '"design_elements"' in src
        # 产出槽的 DDD 视图
        assert "r.model_elements" in HTML_PAGE and "r.design_elements" in HTML_PAGE, (
            "产出槽认不出旧产出的 model_elements——老运行会显示成一片空白"
        )

    def test_every_renamed_op_id_is_in_the_legacy_alias_table(self):
        """改过名的 op id 必须在旧名别名表里，否则老记录显示成「一跳都没跑到」"""
        from boxes.wms_design import get_beeline as get_design_beeline

        ops = {op.op_id for op in get_design_beeline().operations}
        assert not any("model" in op for op in ops), (
            f"op id 里还留着「建模」：{sorted(o for o in ops if 'model' in o)}"
        )
        legacy = _legacy_op_ids()
        assert set(legacy) <= ops, (
            f"别名表的键必须都是当前的 op id：{sorted(set(legacy) - ops)}"
        )
        assert not (set(legacy.values()) & ops), (
            "别名表的值（旧名）不该再是当前的 op id——那是历史，不是现在"
        )

    def test_the_design_package_no_longer_speaks_of_models(self):
        """产出契约里不许再有「model」字样的字段"""
        from boxes.wms_design.schemas import ALL_SCHEMAS

        pkg = next(s for s in ALL_SCHEMAS if s.id == "schema_business_design_package")
        offenders = [f.name for f in pkg.fields if "model" in f.name]
        assert not offenders, f"产出契约里还留着「建模」的字段：{offenders}"


def _run_back_link(scope_layouts: dict, view: str, scope_id: str, is_single: bool, task: str = "") -> dict:
    """在 node 里真跑 updateBackLink，返回退路链接的最终状态。"""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node，跳过返回链接守卫")

    src = "\n".join(
        [
            _js_const("ALL_SCOPES"),
            _js_const("VIEW_GRID"),
            _js_const("VIEW_TOPOLOGY"),
            _js_const("UNASSIGNED_SCOPE"),
            _extract_js_function("scopeLabel"),
            _extract_js_function("scopeQuery"),
            _extract_js_function("overviewHref"),
            _extract_js_function("currentScopeLayout"),
            _extract_js_function("updateBackLink"),
            "const el = { hidden: false, href: '', textContent: '' };",
            "const document = { getElementById: (id) =>"
            " (id === 'back-link' ? el : null) };",
            "let _view = " + json.dumps(view) + ";",
            "let _scopeFilter = " + json.dumps(scope_id) + ";",
            # renderFilters 现在还看**选中的活儿**（选了活儿时拓扑不适用）。
            # 少了这一行，node 里就是 ReferenceError——守卫会因为一个
            # 跟被测行为无关的缺失而红，久了就没人信它了。
            "let _task = " + json.dumps(task) + ";",
            "updateBackLink(" + json.dumps(scope_layouts) + ", "
            + json.dumps(is_single) + ");",
            "console.log(JSON.stringify("
            "{hidden: el.hidden, href: el.href, text: el.textContent}));",
        ]
    )
    proc = subprocess.run(
        [node, "-e", src], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, f"node 跑 updateBackLink 失败：\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


class TestTheDetailPageHasAVisibleWayBack:
    """详情页必须有一条看得见的退路，而且要落回刚才那一屏"""

    def test_the_overview_page_shows_no_back_link(self):
        """总览页没有「返回」可退——那个链接不该在那里"""
        got = _run_back_link(SCOPE_LAYOUTS, "grid", "__all__", False)
        assert got["hidden"] is True, f"总览页不该显示返回链接：{got}"

    def test_the_detail_page_points_back_at_the_same_scope_and_view(self):
        """退路落点是**原来的两个轴**，不是笼统的首页"""
        got = _run_back_link(SCOPE_LAYOUTS, "topology", "WMS", True)
        assert got["hidden"] is False, f"详情页该有返回链接：{got}"
        assert got["href"] == "/?scope=WMS&view=topology", (
            f"该落回 WMS 的拓扑：{got}"
        )
        assert "WMS" in got["text"] and "拓扑" in got["text"], (
            f"标签要写清回到哪一屏：{got}"
        )

    def test_the_grid_detail_page_returns_to_the_grid(self):
        got = _run_back_link(SCOPE_LAYOUTS, "grid", "WMS", True)
        assert got["href"] == "/?scope=WMS", f"该落回 WMS 的网格：{got}"
        assert "网格" in got["text"], f"标签要写「网格」：{got}"

    def test_the_unassigned_scope_round_trips_as_an_empty_domain(self):
        """未归范围是空串：退路必须写回 scope=，不能退回全部范围"""
        got = _run_back_link(SCOPE_LAYOUTS, "grid", "", True)
        assert got["href"] == "/?scope=", f"未归范围退路丢了 scope=：{got}"

    def test_the_label_never_promises_a_view_that_cannot_be_drawn(self):
        """选了拓扑但推不出环时，标签不许写「拓扑」

        那会许诺一屏根本画不出来的画面——点下去看到的是网格，
        于是这条退路自己变成了一次骗人的导航。
        """
        got = _run_back_link(SCOPE_LAYOUTS, "topology", "__all__", True)
        assert "拓扑" not in got["text"], (
            f"这一屏画不出拓扑，标签却许诺了拓扑：{got}"
        )
        assert "网格" in got["text"], f"应当说明实际会看到网格：{got}"
        assert got["href"] == "/", f"落点应当是网格的首页：{got}"

    def test_the_back_link_is_a_real_anchor_in_the_head(self):
        """必须是真 <a href>，不是 div+click——cmd/中键/复制链接才可用"""
        assert '<a id="back-link" class="back-link" href="/" hidden>' in HTML_PAGE
        assert "updateBackLink" in HTML_PAGE, "退路链接没人更新，落点会是写死的 /"
        calls = [
            ln.strip()
            for ln in _extract_js_function("render").splitlines()
            if "updateBackLink(" in ln
        ]
        assert calls, "render() 根本没调用它——页面每 2s 重绘一次，不同步的话" \
            "从详情退回总览，那条链接会留在页面上"
        # 查「字符串在不在」抓不住死调用：写成 `if (x) updateBackLink(...)`
        # 源码里照样搜得到，回退验证时实测过——守卫照样绿。所以要求它
        # 出现在**语句首位**，前面不能挂着 if。
        assert all(c.startswith("updateBackLink(") for c in calls), (
            f"render() 里的 updateBackLink 必须在语句首位，实际：{calls}——"
            "挂在 if 后面就是个死调用，退回总览时退路不会被同步"
        )


class TestABoxIsAQueryableUnit:
    """盒子作为独立 API 单元：能调、能读回产出

    以前 `GET /api/boxes/{id}` 只答「它是什么」，产出没有读取接口——
    唯一入口是 `GET /api/data?box=`，那是**看板渲染载荷**
    （scope_layouts / domains / box_stats 都只为渲染存在）。
    程序要拿到产出只能整个吞下去再刨：渲染接口不能当查询接口用。
    而且产出当时**根本没落盘**——只在 trigger 那一瞬间的响应体里存在过。
    """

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

    def test_the_produced_artifact_survives_the_response(self, tmp_path):
        """产出必须落盘——不然「引用一次产出」根本无从谈起

        当初不落盘的理由是「体积大且能从重放得到」，**后半句对 LLM 腿是错的**：
        receipt_capture / requirement_capture 都调 complete_json 带采样，
        重放出来的是另一个产出。于是不落盘 = 产出永久丢失。
        """
        box = get_mod_def()
        beeline = get_mod_beeline()
        tr = create_task_run(
            "o", "i", box.result.result_schema, f"{box.id}@v{box.version}",
            beeline.id, beeline.version, "rt", "in",
        )
        tr.result = {"_extractor": "llm", "business_goal": "把 WMS 讲清楚"}
        server, store = self._api(tmp_path)
        try:
            store.append(tr, box_id=box.id, acceptance_status="accepted")
            rec = store.list_recent()[0]
            assert rec["artifact"] == {
                "_extractor": "llm", "business_goal": "把 WMS 讲清楚",
            }, f"产出没落盘：{rec}"
            assert rec["artifact_truncated"] is False
        finally:
            server.shutdown()
            server.server_close()

    def test_an_oversized_artifact_is_truncated_loudly_not_silently(self, tmp_path):
        """超限要**显式标 truncated**——静默丢字段就是「算了却看不见」"""
        from runtime.store import ARTIFACT_MAX_BYTES

        box = get_mod_def()
        beeline = get_mod_beeline()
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

    def test_the_artifacts_endpoint_answers_what_the_box_produced(self, tmp_path):
        server, store = self._api(tmp_path)
        try:
            box = get_mod_def()
            beeline = get_mod_beeline()

            def _run(n: int, acceptance: str):
                tr = create_task_run(
                    "o", "i", box.result.result_schema,
                    f"{box.id}@v{box.version}", beeline.id, beeline.version,
                    "rt", "in",
                )
                tr.result = {"business_goal": f"目标{n}"}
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

    def test_a_single_run_is_retrievable_by_id(self, tmp_path):
        server, store = self._api(tmp_path)
        try:
            box = get_mod_def()
            beeline = get_mod_beeline()
            tr = create_task_run(
                "o", "i", box.result.result_schema, f"{box.id}@v{box.version}",
                beeline.id, beeline.version, "rt", "in",
            )
            tr.result = {"business_goal": "可被引用的那次产出"}
            store.append(tr, box_id=box.id, acceptance_status="accepted")
            rid = tr.identity.task_run_id

            status, body = self._get(server, f"/api/runs/{rid}")
            assert status == 200, body
            assert body["task_run_id"] == rid
            assert body["artifact"] == {"business_goal": "可被引用的那次产出"}

            status, _ = self._get(server, "/api/runs/does-not-exist")
            assert status == 404, "不存在的 run 必须 404，不能静默返空"
        finally:
            server.shutdown()
            server.server_close()

    def test_the_artifacts_route_does_not_swallow_the_single_box_route(self, tmp_path):
        """/api/boxes/{id} 和 /api/boxes/{id}/artifacts 两条路由都得活着"""
        server, _store = self._api(tmp_path)
        try:
            assert self._get(server, "/api/boxes/wms_system_box")[0] == 200
            assert self._get(
                server, "/api/boxes/wms_system_box/artifacts"
            )[0] == 200
            assert self._get(server, "/api/boxes/no_such_box/artifacts")[0] == 404
        finally:
            server.shutdown()
            server.server_close()

    def test_limit_is_clamped_so_a_query_cannot_drain_the_store(self):
        """`limit` 要夹在 [1, 200]——不然 `?limit=999999` 把整份 store 吐出去

        上一版这条守卫写成了同义反复（拿默认参数和显式默认值比，两边都是
        False），所以把夹取整个删掉它照样绿。回退验证时才发现的。
        判据得**直接打在被测函数上**，不是打在一个碰巧相等的比较上。
        """
        assert _int_param({}, "limit", 20) == 20
        assert _int_param({"limit": ["5"]}, "limit", 20) == 5
        # 坏参数退回默认值，而不是抛异常变成 500
        assert _int_param({"limit": ["abc"]}, "limit", 20) == 20
        assert _int_param({"limit": [""]}, "limit", 20) == 20
        # 上下界都要夹
        assert _int_param({"limit": ["0"]}, "limit", 20, maximum=200) == 1
        assert _int_param({"limit": ["-5"]}, "limit", 20, maximum=200) == 1
        assert _int_param({"limit": ["999999"]}, "limit", 20, maximum=200) == 200

    def test_the_artifacts_route_honours_the_limit(self, tmp_path):
        """接口本身也要真的按 limit 截断——夹取在两层都得成立"""
        server, store = self._api(tmp_path)
        try:
            box = get_mod_def()
            beeline = get_mod_beeline()
            for i in range(5):
                tr = create_task_run(
                    "o", "i", box.result.result_schema,
                    f"{box.id}@v{box.version}", beeline.id, beeline.version,
                    "rt", "in",
                )
                tr.result = {"i": i}
                store.append(tr, box_id=box.id, acceptance_status="accepted")

            _, body = self._get(server, f"/api/boxes/{box.id}/artifacts?limit=2")
            assert body["count"] == 2, body["count"]
            _, body = self._get(server, f"/api/boxes/{box.id}/artifacts?limit=999999")
            assert body["count"] == 5, "条数本来就少于上限，不该被截"
        finally:
            server.shutdown()
            server.server_close()

    def test_the_manifest_declares_what_the_http_layer_actually_accepts(self):
        """manifest 里的能力声明不能和 HTTP 层脱节

        `accepts_free_text` 声明的是「这只盒子能直接吃一段自然语言」——
        以前这件事只在 HTTP 层的 /api/structure 里，声明里查不到，
        调用方只能试一次。而 `write_mode: trigger_only` 是**如实标注**
        「write 没有独立实现」，不是留白。
        """
        m = box_manifest("wms_requirement_box")
        assert m["tasks"][0]["accepts_free_text"] is True, (
            "吃自然语言的盒子必须在 manifest 里声明"
        )
        assert m["tasks"][0]["payload_kind"] == "text"

        m2 = box_manifest("wms_ops_box")
        assert m2["tasks"][0]["accepts_free_text"] is False
        for task in (m["tasks"][0], m2["tasks"][0]):
            assert task["write_mode"] == "trigger_only", (
                "write 没有「只存不跑」的实现，必须如实标注而不是留白"
            )

    def test_the_http_layer_knows_no_single_box_output_field(self):
        """HTTP 层不许出现某一只盒子的产出字段名

        投料路径早就按能力解析、不写死 box_id 了；但响应形状里还留着
        `requirement_count` / `_extractor_note` —— 那等于看板服务器仍然知道
        某一只盒子的产出长什么样，换个盒子这条路就撒谎。
        """
        # 读 **Python 源码**（不是 HTML_PAGE——那是渲染后的页面），
        # 并且剥掉 # 行注释：解释「为什么删掉」的那段注释里就写着这个字段名。
        src = inspect.getsource(sys.modules[KanbanRequestHandler.__module__])
        body = "\n".join(
            ln.split("#", 1)[0] for ln in src.splitlines()
        )
        assert "requirement_count" not in body, (
            "HTTP 层硬编码了某只盒子的产出字段——产出是盒子自己的契约"
        )


# ============================================================
# 固定头部 + 右侧「操作轨迹」面板
# ============================================================


class TestTheHeaderStaysAndTheTrailPanelSitsOnTheRight:
    """两件都是读者一直在找的东西：

    - **头部不跟着滚动跑掉**——它是「这是 BeeOS 看板 / 上次刷新是什么时候」
      这两句话唯一的位置。读者往拓扑图下面翻的时候，看板还开着，
      但那两句话没了。
    - **右侧常驻一条操作轨迹**，跟左侧盒子列表并排：左边回答「有哪些盒子」，
      右边回答「它们刚才跑了哪几步」。
    """

    @staticmethod
    def _rule(selector: str) -> str:
        start = HTML_PAGE.find(selector)
        assert start != -1, f"HTML_PAGE 里找不到 {selector}"
        brace = HTML_PAGE.find("{", start)
        depth = 0
        for i in range(brace, len(HTML_PAGE)):
            if HTML_PAGE[i] == "{":
                depth += 1
            elif HTML_PAGE[i] == "}":
                depth -= 1
                if depth == 0:
                    return HTML_PAGE[brace : i + 1]
        raise AssertionError(f"{selector} 的规则体没闭合")

    def test_the_header_is_sticky_at_the_top(self):
        body = self._rule(".page-head")
        assert "position: sticky" in body, (
            "头部不固定 = 往下滚两屏就看不见「这是 BeeOS 看板」和刷新时间了"
        )
        assert "top: 0" in body, "头部要吸在视口顶端"
        assert "z-index" in body, (
            "头部没有 z-index 会被两侧栏 / 内容盖住——它是固定层，得压在上面"
        )

    def test_the_side_panels_clear_the_sticky_header(self):
        """两侧栏的吸顶位置要让开固定的头部

        写死一个像素值不行：头部高度会变（单盒详情页多一行返回链接），
        写死的偏移会让侧栏滑到 header 底下，两层叠在一起。
        """
        for selector in (".sidebar", ".rail"):
            body = self._rule(selector)
            assert "--head-h" in body, (
                f"{selector} 的吸顶偏移必须跟着头部实际高度走（--head-h），"
                "不能写死一个数"
            )

    def test_the_rail_is_a_real_element_sitting_on_the_right(self):
        html = HTML_PAGE
        assert '<aside class="rail" id="rail">' in html, "右侧没有轨迹面板"
        # DOM 顺序 = 视觉顺序：左（盒子）→ 中（内容）→ 右（轨迹）
        assert html.index('id="sidebar"') < html.index('id="content"')
        assert html.index('id="content"') < html.index('id="rail"')

    def test_the_rail_renders_the_server_side_trail(self):
        """轨迹数据来自服务端（op_trails），前端不自己从 recent 刨

        前端再算一遍「每只盒子最近一次」= 第二份口径，迟早跟看板对不上。
        """
        html = HTML_PAGE
        assert "function renderRailRecords(data)" in html
        assert "data.op_trails" in html
        assert "ensureRail" in html, "轨迹面板每 2 秒跟着数据走"

    def test_the_panel_says_so_when_there_is_no_trail(self):
        """旧记录没有轨迹 → 照实说没有，不拿别的数来凑"""
        assert "这次运行没有 op 轨迹" in HTML_PAGE

    def test_the_panel_shows_the_date_for_anything_not_from_today(self):
        """不是今天的运行必须带日期

        只显示时间的话，6 天前那次会显示成「08:40:15」——
        看着就像刚刚跑的，而这个面板答的恰恰是「**刚才**发生了什么」。
        """
        html = HTML_PAGE
        assert "function fmtClock(iso)" in html
        assert "toDateString() === now.toDateString()" in html, (
            "fmtClock 必须判断是不是今天"
        )
        assert "mm + '-' + dd + ' ' + t" in html, (
            "不是今天的必须显示 MM-DD"
        )

    def test_the_rail_yields_to_the_single_box_layout(self):
        """单盒详情页是「一屏四栏」的密排布局，右栏放不下也不该抢位置"""
        assert "body.single-box .rail" in HTML_PAGE

    def test_the_canvas_scales_on_the_canvas_not_on_the_wrapper(self):
        """缩放必须加在**画布**上，不能加在收窄后的那层

        实测踩过的坑：收窄层已经按 W*k 设了宽，再对它 scale 就是缩两次——
        视觉宽度变成 W*k*k，而它的 overflow:hidden 仍在 W*k 处裁切，
        于是画布右边被切掉一截。**缩放本身看着是对的**，最难查。
        """
        html = HTML_PAGE
        assert 'class="radial-host"' in html, "画布宿主没了"
        assert 'class="radial-scale"' in html, "缩放层没了"
        assert "radial.style.transform = 'scale(' + k + ')'" in html, (
            "缩放必须加在画布（radial）上"
        )
        assert "scaler.style.transform" not in html, (
            "缩放加在了收窄层上 = 缩两次 + 裁切，画布右边会被切掉"
        )
        assert "scaler.style.width = (W * k) + 'px'" in html, (
            "收窄层的布局盒必须跟着缩放走（否则宿主按原宽度裁切）"
        )


class TestTheScopeNameIsShownNotTheId:
    """协作边界摆到界面上得是**名字**，不是 id

    id 是机器用的（URL / API / 接线）；协作边界声明里那个
    `display_name`（「学习成长」/「WMS 仓储」）才是给人看的。

    摆 id 有两个毛病：

    - `Learning` 读起来分不出是协作边界还是价值流
      （学习协作边界那 4 只盒子的 `value_stream` 也正好叫 `Learning`）；
    - 声明里的名字就成了**第二份没人核对的事实**——
      改了声明，界面上一个字都不动，也没有任何东西会报错。
    """

    def test_the_label_function_prefers_the_name(self):
        """真跑前端那一份 scopeLabel——不抄一份逻辑到 Python 里再测

        抄的那份和页面上的那份是两份代码：改了页面上的那份，测试照样绿。
        """
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            pytest.skip("没有 node，跳过界面文案守卫")

        src = "\n".join(
            [
                "const UNASSIGNED_SCOPE = '（未归范围）';",
                "let _scopeNames = {Learning: '学习成长', WMS: 'WMS 仓储'};",
                _extract_js_function("scopeLabel"),
                "console.log(JSON.stringify(["
                "scopeLabel('Learning'), scopeLabel('WMS'), "
                "scopeLabel(''), scopeLabel('__all__')]));",
            ]
        )
        proc = subprocess.run(
            [node, "-e", src], capture_output=True, text=True, timeout=30
        )
        assert proc.returncode == 0, f"node 跑挂了：{proc.stderr}"
        out = json.loads(proc.stdout)
        assert out[0] == "学习成长", (
            f"界面上摆的还是 id，不是协作边界的名字（拿到 {out[0]!r}）"
        )
        assert out[1] == "WMS 仓储", (
            f"界面上摆的还是 id，不是协作边界的名字（拿到 {out[1]!r}）"
        )
        assert out[2] == "（未归范围）", "没归范围的盒子该显示「（未归范围）」"
        assert out[3] == "__all__", "没有名字的 id 该原样退回，不该变空白"

    def test_the_name_table_is_filled_from_the_payload(self):
        """名字表得来自**接口**——前端自己存一份就是第二份事实，迟早漂"""
        assert "fulfillment_scope_names" in HTML_PAGE, (
            "前端没读接口给的协作边界名字——它要么自己存一份（会漂），"
            "要么根本没接"
        )
        assert "_scopeNames = (data && data.fulfillment_scope_names)" in HTML_PAGE, (
            "名字表没从接口数据里刷新——服务端改了名字，前端还摆旧的"
        )


class TestTheSpecRowNamesTheDimensionsInChinese:
    """门牌那一行的三个维度键得是**概念自己的中文名**

    以前写的是 `COLLABORATION` / `VALUE STREAM` / `ROLE`，两个毛病：

    1. `COLLABORATION` **只说了「协作」，丢了「边界」**——
       而「边界」正是关键：它说的是这组盒子在哪一段协作、到哪儿为止。
       丢掉它，读者看到的是一个**没有范围的词**
       （真被问过「COLLABORATION 啥意思？」）。
    2. **同一行里中英混排**：这三个键是英文，
       紧跟着的「状态」「接线」是中文，一行之内换了语言。

    **不能改叫 `SCOPE`**：看板里 `scope` 已经指「当前查看的范围」
    （URL `?scope=`），那是三层命名里的第二层——协作边界不能抢它。
    """

    def test_the_dimension_keys_are_the_chinese_concept_names(self):
        """抠出真源码再抠键名——抄一份逻辑到 Python 里再测，改了页面测试照样绿"""
        fn = _extract_js_function("captionHtml")
        keys = re.findall(r"row\('([^']+)'", fn)
        assert keys, f"captionHtml 里一个 row(...) 都没有——键名抠法变了？{keys}"
        for want in ("协作边界", "价值流", "角色"):
            assert want in keys, (
                f"门牌上没有「{want}」这一行——键名现在是 {keys}"
            )
        for bad in ("COLLABORATION", "VALUE STREAM", "ROLE"):
            assert bad not in keys, (
                f"门牌上还在用英文键 {bad!r}——"
                f"读者认不出它是哪个维度（现在的键：{keys}）"
            )
