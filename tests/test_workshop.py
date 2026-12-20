"""
tests.test_workshop - BeeOS Workshop（工作台）的守卫

工作台第一版只做**体检台**：把一只盒子声明得对不对摊开给人看。

这组守卫盯三件事：

1. **页面里不许出现某一只盒子的名字**——加盒子不用改页面；
2. **页面不许把业务事实的值重新敲一遍**——归属、价值流、协作边界的值都住在盒子里；
3. **页面和守卫说的是同一件事**——它们读的是同一份判定
   （`runtime/box_health.py`），不是各说各话。

第 3 条最要紧：以前「盒子合不合规」只住在 pytest 断言里。
工作台要给人看同一批结论，照抄一遍就会出现两套口径——
守卫说绿、页面说红，而且没人知道该信哪个。
"""

from __future__ import annotations

import ast
import json
import pathlib
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from fulfillment_scopes import fulfillment_scope_display_name, fulfillment_scopes_of
from kanban.catalog import catalog_health
from kanban.trigger import BOX_REGISTRY
from kanban.web import KanbanRequestHandler
from runtime.store import TaskRunStore
from tests.conftest import requires_checkout
from workshop import workshop_payload


REPO = pathlib.Path(__file__).resolve().parent.parent
WORKSHOP_DIR = REPO / "workshop"


def _business_facts() -> set[str]:
    facts = set()
    for box_id, (get_def, _bl) in BOX_REGISTRY.items():
        d = get_def()
        facts.update((d.display_name, d.value_stream, d.role))
        for scope in fulfillment_scopes_of(box_id):
            facts.update((scope, fulfillment_scope_display_name(scope)))
    return {fact for fact in facts if fact}


def test_workshop_payload_uses_no_hardcoded_business_facts():
    facts = _business_facts()
    for path in sorted(WORKSHOP_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        docstrings = {
            ast.get_docstring(node, clean=False)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if node.value in docstrings:
                continue
            assert node.value not in facts, f"{path.name}:{node.lineno} {node.value!r}"
            assert not any(box_id in node.value for box_id in BOX_REGISTRY), (
                f"{path.name}:{node.lineno} 里写死了盒子 id {node.value!r}"
            )


@requires_checkout
def test_workshop_frontend_reads_box_names_and_ownership_from_data():
    for path in (REPO / "frontend/src/Workshop.tsx", REPO / "frontend/workshop.html"):
        source = path.read_text(encoding="utf-8")
        offenders = [s for s in _business_facts() | set(BOX_REGISTRY) if s in source]
        assert not offenders, f"{path.name} 里写死了盒子 id 或业务事实 {offenders}"


def test_workshop_shares_all_checks_and_verdicts_with_runtime():
    expected = catalog_health().to_dict()
    payload = workshop_payload()
    boxes = payload["boxes"]
    assert {b["box_id"] for b in boxes} == set(BOX_REGISTRY)
    assert [b["health"] for b in boxes] == expected["boxes"]
    assert payload["counts"] == {
        "boxes": len(boxes),
        "failed": expected["counts"]["boxes_failed"],
        "unknown": expected["counts"]["boxes_unknown"],
        "passed": expected["counts"]["boxes_passed"],
    }
    for box in boxes:
        assert box["health"]["box_id"] == box["box_id"]
        assert box["health"]["verdict"] in ("pass", "fail", "unknown")
        assert box["health"]["checks"]
        for check in box["health"]["checks"]:
            assert check["why"], f"{box['box_id']} 的检查 {check['id']} 没有解释检查原因"


@pytest.fixture
def server_url(tmp_path: pathlib.Path, monkeypatch):
    monkeypatch.setattr("kanban.web.CONSOLE_DIR", tmp_path / "dist")
    store = TaskRunStore(path=tmp_path / "task_runs.jsonl")
    monkeypatch.setattr(KanbanRequestHandler, "store", store)
    with ThreadingHTTPServer(("127.0.0.1", 0), KanbanRequestHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


class TestHealthEndpoints:
    def test_the_catalog_endpoint_answers_with_every_box(self, server_url):
        with urllib.request.urlopen(f"{server_url}/api/boxes/health") as resp:
            data = json.loads(resp.read())
        assert data["counts"]["boxes"] == len(BOX_REGISTRY)
        assert {b["box_id"] for b in data["boxes"]} == set(BOX_REGISTRY)

    def test_a_single_box_endpoint_answers_with_that_box(self, server_url):
        if not BOX_REGISTRY:
            pytest.skip("当前没有已注册的盒子")
        box_id = sorted(BOX_REGISTRY)[0]
        with urllib.request.urlopen(f"{server_url}/api/boxes/{box_id}/health") as resp:
            data = json.loads(resp.read())
        assert data["box_id"] == box_id
        assert data["checks"]

    def test_an_unknown_box_is_refused_with_a_reason(self, server_url):
        try:
            urllib.request.urlopen(f"{server_url}/api/boxes/no_such_box/health")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
            body = json.loads(exc.read())
            assert "no_such_box" in body["error"]
            assert body["registered"] == sorted(BOX_REGISTRY), (
                "404 得说清目录里有哪些盒子"
            )
        else:
            pytest.fail("不存在的盒子居然答了 200")

    def test_workshop_delivers_declarations_health_and_recent_metrics(self, server_url, monkeypatch):
        # 让每个盒子的近期指标带一个可识别的值，验证路由确实传入了当前服务的 store。
        def recent(*, limit, box_id):
            assert limit == 20
            return [{"box_id": box_id}]

        monkeypatch.setattr(KanbanRequestHandler.store, "list_recent", recent)
        monkeypatch.setattr("workshop.views.box_metrics_readings", lambda _id, records: records)
        with urllib.request.urlopen(f"{server_url}/api/workshop") as resp:
            assert resp.headers.get_content_type() == "application/json"
            data = json.load(resp)
        assert data["title"] == "BeeOS Workshop"
        assert data["counts"]["boxes"] == len(BOX_REGISTRY)
        assert {b["box_id"] for b in data["boxes"]} == set(BOX_REGISTRY)
        for box in data["boxes"]:
            assert box["health"]["box_id"] == box["box_id"]
            assert box["metrics"] == [{"box_id": box["box_id"]}]
            assert {"tasks", "beelines", "acceptance", "exceptions",
                    "handoffs", "feedback", "archive", "fulfillment_scope"} <= box.keys()

    def test_workshop_serves_vite_entry_independently_of_the_console(self, server_url, tmp_path):
        dist = tmp_path / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("console", encoding="utf-8")
        entry = '<script type="module" src="/console-assets/workshop.js"></script>'
        (dist / "workshop.html").write_text(entry, encoding="utf-8")
        for path in ("/workshop", "/workshop/", "/workshop?box=example"):
            with urllib.request.urlopen(server_url + path) as resp:
                assert resp.headers.get_content_type() == "text/html"
                assert resp.headers["Cache-Control"] == "no-cache"
                assert resp.read().decode("utf-8") == entry

    def test_missing_build_offers_instructions_and_keeps_apis_available(self, server_url):
        for path in ("/", "/index.html", "/workshop", "/workshop/"):
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(server_url + path)
            assert error.value.code == 503
            assert b"npm --prefix frontend run build" in error.value.read()
        for path in ("/api/data", "/api/workshop"):
            with urllib.request.urlopen(server_url + path) as resp:
                assert resp.headers.get_content_type() == "application/json"
                assert "boxes" in json.load(resp)

    @pytest.mark.parametrize("path", ["/workshop", "/api/workshop"])
    def test_the_workshop_is_read_only(self, server_url, path):
        req = urllib.request.Request(server_url + path, data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(req)
        assert error.value.code == 404


class TestTheWorkshopShowsTheScopeName:
    """工作台上的协作边界得是**名字**，不是 id

    同一个事实，看板和工作台不能两种说法。

    id 是机器用的（URL / API / 接线）；摆到界面上的是声明里的
    `display_name`——协作边界的 id 摆出来，读者分不出它是
    协作边界还是价值流（盒子的 `value_stream` 也许正好也叫同一个名字）。
    """

    def test_the_scope_is_shown_by_name_not_by_id(self):
        from fulfillment_scopes import FULFILLMENT_SCOPE_REGISTRY

        names = {
            d.display_name
            for d in FULFILLMENT_SCOPE_REGISTRY.values()
            if d.display_name
        }
        ids = set(FULFILLMENT_SCOPE_REGISTRY)

        payload = workshop_payload()
        if not payload["boxes"]:
            # 当前没有已注册的盒子（旧 WMS 线已移除）——守卫没有对象
            return
        for box in payload["boxes"]:
            shown = box["fulfillment_scope"]
            assert shown not in ids, (
                f"{box['box_id']} 摆的是协作边界的 **id**（{shown!r}）——"
                f"界面上该摆名字（{sorted(names)}）"
            )
            assert shown == "" or shown in names, (
                f"{box['box_id']} 摆的 {shown!r} 不是任何协作边界声明的名字——"
                f"该是 {sorted(names)} 里的一个，或者空（没归范围）"
            )
