"""从统一接入层验证已登记的系统交付图和交接数据。"""

from __future__ import annotations

import io
import sys
from uuid import uuid4
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from access.contract import PERMISSIONS, AccessError
from access.identity import Principal
from access.service import AccessService
from bootstrap import create_runtime_service
from delivery import scaffold, workspace
from delivery.plan import BOX_IDS, Request
from runtime.persistence.database import Database
from tests.pg_support import clean_db, pg_database, requires_pg  # noqa: F401


def request(**fields):
    return {
        "biz_type": "system_delivery",
        "biz_id": uuid4().hex,
        "task_type": "system_delivery",
        "task_name": "订单系统",
        "task_content": "跟踪订单进度",
        "box_id": "requirement_box",
        "box_task": "plan_system",
        "payload": {
            "name": "订单系统",
            "requirement": "跟踪订单进度",
            "template": "basic_system",
            "goal": "release",
            **fields,
        },
    }


def service(db=None, *, boxes=BOX_IDS, subject="alice"):
    runtime = create_runtime_service(database=db or Database("dbname=unused"))
    actor = Principal(
        subject, "human", PERMISSIONS, boxes, "trial", all_tasks=True, role="org_admin"
    )
    return AccessService(actor, service=runtime)


@pytest.fixture
def tools(tmp_path, monkeypatch):
    monkeypatch.setenv("BEEOS_DELIVERY_ROOT", str(tmp_path / "work"))
    monkeypatch.setattr(
        scaffold, "ensure_configured", lambda template, verify, profile=None: None
    )
    monkeypatch.delenv("BEEOS_CODING_ISOLATED", raising=False)
    builds = []

    def generate(target, *, name, template, project_id, profile=None):
        (target / "frontend").mkdir(parents=True)
        (target / "frontend/index.html").write_text(profile or "原页面")
        return {"scaffold_version": "0.2.0"}

    def verify(target):
        builds.append((target / "frontend/index.html").read_text())
        (target / "build.log").touch()
        return {"ok": True, "scope": "basic_e2e", "summary": "已验证"}

    monkeypatch.setattr(scaffold, "generate", generate)
    monkeypatch.setattr(scaffold, "verify", verify)
    return builds


def enable_editor(tmp_path, monkeypatch):
    executable = tmp_path / "edit"
    executable.write_text(
        f"#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\n"
        "Path('frontend/index.html').write_text(json.load(sys.stdin)['requirement'])\n"
    )
    executable.chmod(0o700)
    monkeypatch.setenv("BEEOS_CODING_ISOLATED", "1")
    monkeypatch.setenv("BEEOS_CODING_AGENT", str(executable))


def test_plan_selects_registered_beelines_without_writes(tmp_path, tools):
    for template in scaffold.TEMPLATES:
        for goal, n in [("generate", 2), ("verify", 3), ("release", 5)]:
            plan = service().call(
                "check_intake", body=request(goal=goal, template=template)
            )
            steps = [
                "requirement",
                "system_scaffold",
                "verification",
                "deployment",
                "inspection",
            ][:n]
            assert [i["item_key"] for i in plan["items"]] == steps
            assert [i["beeline_id"] for i in plan["items"]] == [
                s + "_flow" for s in steps
            ]
            assert [i["ready"] for i in plan["items"]] == [True] + [False] * (n - 1)
    assert not (tmp_path / "work").exists() and not tools


def test_factory_plan_checks_profile_before_acceptance(tools, monkeypatch):
    calls = []

    def preflight(template, *, verify, profile):
        calls.append((template, verify, profile))
        raise ValueError("未安装业务项目清单")

    monkeypatch.setattr(scaffold, "ensure_configured", preflight)
    for action in ("check_intake", "submit_task"):
        with pytest.raises(AccessError, match="未安装业务项目清单"):
            service().call(action, body=request(profile="factory-ai-system"))
    assert calls == [("basic_system", True, "factory-ai-system")] * 2
    assert not tools


@pytest.mark.parametrize(
    "payload",
    [
        {"name": " "},
        {"name": "a" * 81},
        {"template": "../private"},
        {"profile": "../examples/factory-ai-system.json"},
        {"profile": "unknown"},
        {"profile": "factory-ai-system", "template": "crm"},
        {"profile": "factory-ai-system", "customize": True, "base_id": "a" * 32},
        {"profile": "factory-base", "base_id": "a" * 32},
        {"profile": "factory-ai-system", "goal": "generate", "base_id": "a" * 32},
        {"profile": "factory-ai-system", "preview_sha256": "f" * 64},
        {"profile": "factory-ai-system", "base_id": "a" * 32, "preview_sha256": "bad"},
        {"requirement": " "},
        {"command": "bad"},
        {"tenant": "a" * 64},
        {"project_id": "0" * 32},
        {"base_id": "../../"},
        {"base_id": "a" * 32},
        {"customize": "false"},
        {"customize": True, "goal": "generate"},
        {"goal": "prod"},
    ],
)
def test_reject_invalid_requirement(payload):
    with pytest.raises(ValidationError):
        Request.model_validate(request(**payload)["payload"])


@pytest.mark.parametrize("action", ["check_intake", "submit_task"])
def test_access_validates_every_step_and_blocks_arbitrary_routes(action, tools):
    api = service()
    with pytest.raises(AccessError, match="目标不可用"):
        service(boxes=BOX_IDS - {"inspection_box"}).call(action, body=request())
    with pytest.raises(AccessError, match="隔离"):
        api.call(action, body=request(customize=True))
    for box_id in BOX_IDS:
        body = request()
        item = {k: body.pop(k) for k in ("box_id", "box_task", "payload")}
        item.update(box_id=f" {box_id} ", item_key="bypass")
        for attempt in [dict(body, items=[item]), {**body, **item}]:
            with pytest.raises(AccessError, match="需求规划"):
                api.call(action, body=attempt)


def report(api, result, index=-1):
    return api.call("get_order_report", key=result["orders"][index]["order_id"])


@pytest.fixture
def organization(clean_db):  # noqa: F811
    with clean_db.transaction() as conn:
        conn.execute(
            "INSERT INTO beeos_identity_organization (organization_id, name, boxes) VALUES ('trial', '测试', %s)",
            (sorted(BOX_IDS),),
        )
    return clean_db


@requires_pg
@pytest.mark.parametrize("profile", [None, "factory-ai-system"])
def test_release_through_runtime_and_download(organization, tools, profile):
    api = service(organization)
    body = request(profile=profile) if profile else request()
    plan = api.call("check_intake", body=body)
    assert len(plan["items"]) == 5
    result = api.call("submit_task", body=body, idempotency_key=body["biz_id"])
    assert result["task_status"] == "completed" and len(result["orders"]) == 5
    for i in range(5):
        assert report(api, result, i)["acceptance_status"] == "accepted"
    replay = api.call("submit_task", body=body, idempotency_key=body["biz_id"])
    assert not replay["created"] and replay["orders"] == result["orders"]
    assert tools == [profile or "原页面"]
    final = report(api, result)
    assert final["artifact_view"] == "system_delivery" and final["can_download_package"]
    assert final["artifact"]["scope"] == "basic_e2e"
    assert final["artifact"].get("profile") == profile
    key = final["order_id"]
    response = api.call("get_order_package", key=key, query={"download": "1"})
    with ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["frontend/index.html"]
        assert archive.read("frontend/index.html").decode() == (profile or "原页面")
    other = service(organization, subject="bob")
    assert not report(other, result)["can_download_package"]
    with pytest.raises(AccessError) as exc:
        other.call("get_order_package", key=key)
    assert exc.value.status == 404


@requires_pg
def test_profile_update_inspects_a_new_version_and_preserves_original(
    organization, tools, monkeypatch
):
    api = service(organization)
    original = api.call(
        "submit_task", body=request(profile="factory-base", goal="generate")
    )
    ref = report(api, original)["artifact"]
    base = workspace.project(ref["tenant"], ref["project_id"])
    changes = {
        "created": ["new.sql"],
        "updated": ["frontend/index.html"],
        "preview_sha256": "5" * 64,
    }
    calls = []

    def update(source, *, profile, dry_run, preview_sha256=None):
        assert profile == "factory-ai-system"
        assert not source.is_relative_to(base)
        page = source / "frontend/index.html"
        assert page.read_text() == "factory-base"
        calls.append(dry_run)
        if not dry_run:
            assert preview_sha256 == changes["preview_sha256"]
            page.write_text(profile)
            (source / "new.sql").write_text("new migration")
        return changes

    monkeypatch.setattr(scaffold, "update", update)
    body = request(profile="factory-ai-system", base_id=ref["project_id"])
    with pytest.raises(AccessError, match="已有工程不可用"):
        service(organization, subject="bob").call("check_intake", body=body)
    with pytest.raises(AccessError, match="目标不可用"):
        service(organization, boxes=BOX_IDS - {"system_analysis_box"}).call(
            "check_intake", body=body
        )
    assert not calls
    preview = api.call("check_intake", body=body)
    assert preview["changes"] == changes
    assert [i["item_key"] for i in preview["items"]] == [
        "requirement",
        "system_analysis",
        "system_scaffold",
        "verification",
        "deployment",
        "inspection",
    ]
    assert list(base.parent.iterdir()) == [base] and calls == [True] and not tools
    body["payload"]["preview_sha256"] = preview["changes"]["preview_sha256"]
    result = api.call("submit_task", body=body, idempotency_key=body["biz_id"])
    assert result["task_status"] == "completed" and len(result["orders"]) == 6
    final = report(api, result)
    assert (
        final["can_download_package"]
        and final["artifact"]["project_id"] != ref["project_id"]
    )
    assert final["artifact"]["changed_files"] == changes["created"] + changes["updated"]
    response = api.call(
        "get_order_package", key=final["order_id"], query={"download": "1"}
    )
    with ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.read("new.sql") == b"new migration"
        assert archive.read("frontend/index.html") == b"factory-ai-system"
    assert calls == [True, False] and tools == ["factory-ai-system"]
    assert (base / "source/frontend/index.html").read_text() == "factory-base"
    assert not (base / "source/new.sql").exists()


@requires_pg
def test_existing_source_is_private_immutable_and_customization_verified_twice(
    organization, tools, tmp_path, monkeypatch
):
    api = service(organization)
    original = api.call("submit_task", body=request(goal="generate"))
    ref = report(api, original)["artifact"]
    base_id = ref["project_id"]
    enable_editor(tmp_path, monkeypatch)
    body = request(base_id=base_id, customize=True)
    for target, args in [
        (service(organization, subject="bob"), body),
        (api, request(template="crm", base_id=base_id, customize=True)),
    ]:
        with pytest.raises(AccessError, match="已有工程不可用"):
            target.call("check_intake", body=args)
    result = api.call("submit_task", body=body)
    assert result["task_status"] == "completed"
    artifact = report(api, result)["artifact"]
    assert (
        "system_analysis" in artifact["steps"]
        and "system_scaffold" not in artifact["steps"]
    )
    assert artifact["project_id"] != base_id
    assert artifact["changed_files"] == ["frontend/index.html"]
    assert tools == ["跟踪订单进度"] * 2
    source = workspace.project(ref["tenant"], base_id) / "source/frontend/index.html"
    assert source.read_text() == "原页面"
    source.write_text("修改")
    with pytest.raises(AccessError, match="已有工程不可用"):
        api.call("check_intake", body=body)


@requires_pg
def test_failed_verification_blocks_release_even_after_agent_self_check(
    organization, tools, tmp_path, monkeypatch
):
    api = service(organization)
    enable_editor(tmp_path, monkeypatch)
    outcomes = iter([True, False])
    monkeypatch.setattr(
        scaffold,
        "verify",
        lambda target: {
            "ok": next(outcomes),
            "summary": "独立验收失败",
            "scope": "basic_e2e",
        },
    )
    result = api.call("submit_task", body=request(customize=True))
    last = report(api, result)
    assert (
        last["box_id"] == "verification_box" and last["acceptance_status"] == "rejected"
    )
    assert last["artifact"]["ok"] is False
    assert not list(tmp_path.rglob("release.zip"))
    assert not list(tmp_path.rglob("available.json"))
