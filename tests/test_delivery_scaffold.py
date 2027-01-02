"""交付工具契约测试。仅使用临时目录，不要求同级仓库或本机有构建工具。"""

import json
import signal
import subprocess
from unittest.mock import MagicMock, call

import pytest

from delivery import scaffold

PROJECT_ID = "1234abcd" * 4


@pytest.fixture
def install(tmp_path, monkeypatch):
    root = tmp_path / "SystemScaffold"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for script in ("generate-system.mjs", "verify-system.mjs"):
        (scripts / script).touch()
    for template in scaffold.TEMPLATES:
        folder = root / "templates" / template
        folder.mkdir(parents=True)
        (folder / "system.manifest.example.json").write_text(
            json.dumps(
                {
                    "template": {"id": template, "version": "0.2.0"},
                    "capabilities": ["testing"],
                }
            )
        )
    monkeypatch.setenv("BEEOS_SCAFFOLD_ROOT", str(root))
    monkeypatch.setattr(
        scaffold.shutil, "which", lambda cmd: "/bin/node" if cmd == "node" else None
    )
    return root


def test_read_only_preflight(install, monkeypatch):
    (install / "scripts" / "verify-system.mjs").unlink()
    scaffold.ensure_configured("crm", verify=False)
    with pytest.raises(ValueError, match="verify-system"):
        scaffold.ensure_configured("crm", verify=True)
    monkeypatch.setattr(scaffold.shutil, "which", lambda cmd: None)
    with pytest.raises(ValueError, match="Node"):
        scaffold.ensure_configured("crm", verify=False)
    monkeypatch.setenv("BEEOS_SCAFFOLD_ROOT", "relative")
    with pytest.raises(ValueError, match="BEEOS_SCAFFOLD_ROOT"):
        scaffold.ensure_configured("crm", verify=False)


@pytest.fixture
def factory(install):
    path = install / "examples/factory-ai-system.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "id": "factory-ai-system",
                "scaffold_version": "0.4.0",
                "factory": True,
                "template": {"id": "basic_system", "version": "0.4.0"},
                "capabilities": ["crud-resource"],
                "resources": [
                    {"id": key}
                    for key in ("customer", "supplier", "product", "design", "followup")
                ],
            }
        )
    )
    return path


def test_factory_profile_uses_fixed_manifest_without_modifying_it(
    factory, tmp_path, monkeypatch
):
    original = json.loads(factory.read_text())
    original["resources"].append({"id": "order"})
    factory.write_text(json.dumps(original))

    def run(root, script, flag, manifest, output, target, *, timeout):
        spec = json.loads(manifest.read_text())
        assert spec["resources"] == original["resources"]
        assert spec["id"] == f"app-{PROJECT_ID}" and spec["name"] == "工厂"
        spec["$schema"] = "./docs/system-manifest.schema.json"
        target.mkdir()
        (target / "system.manifest.json").write_text(json.dumps(spec))

    monkeypatch.setattr(scaffold, "_run", run)
    scaffold.ensure_configured("basic_system", verify=True, profile="factory-ai-system")
    scaffold.generate(
        tmp_path / "factory",
        name="工厂",
        template="basic_system",
        profile="factory-ai-system",
        project_id=PROJECT_ID,
    )
    assert json.loads(factory.read_text()) == original


@pytest.mark.parametrize(
    "problem",
    ["missing", "file_link", "dir_link", "invalid", "wrong_template", "no_factory"],
)
def test_factory_profile_never_falls_back_to_default(factory, problem):
    if problem == "missing":
        factory.unlink()
    elif problem in ("file_link", "dir_link"):
        entry = factory if problem == "file_link" else factory.parent
        entry.symlink_to(entry.rename(entry.with_suffix(".moved")))
    else:
        spec = json.loads(factory.read_text())
        if problem == "invalid":
            spec["resources"].pop()
        elif problem == "no_factory":
            spec.pop("factory")
        else:
            spec["template"]["id"] = "wms"
        factory.write_text(json.dumps(spec))
    with pytest.raises(ValueError, match="清单"):
        scaffold.ensure_configured(
            "basic_system", verify=True, profile="factory-ai-system"
        )
    scaffold.ensure_configured("basic_system", verify=True)


@pytest.fixture
def baseline(factory, tmp_path):
    base = json.loads(factory.read_text())
    base.pop("factory")
    base["resources"] = base["resources"][:3]
    base["id"] = "factory-base"
    factory.with_name("factory-base.json").write_text(json.dumps(base))
    scaffold.ensure_configured("basic_system", verify=False, profile="factory-base")
    base.update(
        id="app-old",
        name="原系统",
        version="1.1.0",
        package={"name": "app-old", "group": "org.original"},
    )
    source = tmp_path / "old"
    source.mkdir()
    (source / "system.manifest.json").write_text(json.dumps(base))
    (source / "scaffold.lock.json").write_text("lock")
    return source


@pytest.mark.parametrize("stale", [None, "source", "generator", "extension"])
def test_update_uses_original_identity_and_binds_to_the_preview(
    baseline, install, monkeypatch, stale
):
    calls = []
    extension = install / "extensions/factory/frontend/page.vue"
    extension.parent.mkdir(parents=True)
    extension.write_text("before")
    original = json.loads((baseline / "system.manifest.json").read_text())

    def run(root, script, flag, manifest, command, directory, *args, timeout, stdout):
        assert (script, flag, command, directory) == (
            "generate-system.mjs",
            "--manifest",
            "--update",
            baseline,
        )
        spec = json.loads(manifest.read_text())
        for key in ("id", "name", "package", "version"):
            assert spec[key] == original[key]
        assert spec["factory"] and len(spec["resources"]) == 5
        calls.append(args)
        if not args:
            (baseline / "new.java").write_text("example")
            spec["$schema"] = "./docs/system-manifest.schema.json"
            (baseline / "system.manifest.json").write_text(json.dumps(spec))
        stdout.write(b'{"created":["new.java"],"updated":["system.manifest.json"]}')

    monkeypatch.setattr(scaffold, "_run", run)
    preview = scaffold.update(baseline, profile="factory-ai-system", dry_run=True)
    assert preview["created"] == ["new.java"] and preview["updated"] == [
        "system.manifest.json"
    ]
    assert not (baseline / "new.java").exists()
    options = {
        "profile": "factory-ai-system",
        "dry_run": False,
        "preview_sha256": preview["preview_sha256"],
    }
    if stale:
        changed = {
            "source": baseline / "manual.js",
            "generator": install / "scripts/generate-system.mjs",
            "extension": extension,
        }[stale]
        changed.write_text("changed")
        with pytest.raises(ValueError, match="重新预览"):
            scaffold.update(baseline, **options)
    else:
        assert scaffold.update(baseline, **options) == preview
    assert calls == [("--dry-run",), ()]


@pytest.mark.parametrize("problem", ["missing_lock", "path", "changed", "bad_json"])
def test_update_fails_closed(baseline, monkeypatch, problem):
    if problem == "missing_lock":
        (baseline / "scaffold.lock.json").unlink()

    def run(*args, timeout, stdout):
        assert problem != "missing_lock"
        if problem == "changed":
            (baseline / "unwanted").touch()
        stdout.write(
            {
                "changed": b'{"created":[],"updated":[]}',
                "path": b'{"created":["../secret"],"updated":[]}',
                "bad_json": b"bad",
            }[problem]
        )

    monkeypatch.setattr(scaffold, "_run", run)
    with pytest.raises((ValueError, RuntimeError)):
        scaffold.update(baseline, profile="factory-ai-system", dry_run=True)


@pytest.mark.parametrize(
    "field,value",
    [
        ("name", "   "),
        ("name", "系统\n名称"),
        ("name", "名" * 81),
        ("template", "../wms"),
        ("profile", "../examples/factory-ai-system.json"),
        ("profile", "factory-ai-system"),  # CRM 不接收基础系统业务项目
        ("project_id", "../../project"),
    ],
)
def test_reject_invalid_inputs_before_accessing_installation(tmp_path, field, value):
    args = {"name": "企业系统", "template": "crm", "project_id": PROJECT_ID}
    args[field] = value
    with pytest.raises(ValueError):
        scaffold.generate(tmp_path, **args)


@pytest.mark.parametrize("tamper", [False, True])
def test_generate_uses_installed_spec_and_checks_result(
    tmp_path, install, monkeypatch, tamper
):
    target = tmp_path / "output folder"
    monkeypatch.setenv("BEEOS_ACCESS_TOKEN", "secret")
    monkeypatch.setenv("NODE_OPTIONS", "secret")

    def generate_command(command, **options):
        node, script, flag, manifest, output, directory = command
        assert (node, script) == ("node", install / "scripts/generate-system.mjs")
        assert (flag, output, directory) == ("--manifest", "--output", target)
        assert (
            "BEEOS_ACCESS_TOKEN" not in options["env"]
            and "NODE_OPTIONS" not in options["env"]
        )
        assert options["stdout"] == options["stderr"] == subprocess.DEVNULL
        spec = json.loads(manifest.read_text())
        assert spec["name"] == "企业 & 项目"
        assert spec["id"] == spec["package"]["name"] == f"app-{PROJECT_ID}"
        assert spec["package"]["group"].endswith(".p" + PROJECT_ID)
        assert spec["template"] == {"id": "wms", "version": "0.2.0"}
        assert spec["capabilities"] == ["testing"]
        spec["$schema"] = "./docs/system-manifest.schema.json"
        if tamper:
            spec["capabilities"] = []
        directory.mkdir()
        (directory / "system.manifest.json").write_text(json.dumps(spec))
        proc = MagicMock()
        proc.__enter__.return_value.wait.return_value = 0
        return proc

    monkeypatch.setattr(subprocess, "Popen", generate_command)
    request = {"name": "  企业 & 项目  ", "template": "wms", "project_id": PROJECT_ID}
    if tamper:
        with pytest.raises(RuntimeError, match="与请求不一致"):
            scaffold.generate(target, **request)
    else:
        assert scaffold.generate(target, **request) == json.loads(
            (target / "system.manifest.json").read_text()
        )


@pytest.mark.parametrize(
    "template,scope",
    [
        ("basic_system", "basic_e2e"),
        ("crm", "template_build"),
        ("wms", "template_build"),
    ],
)
def test_verify_scopes_and_failures(tmp_path, install, monkeypatch, template, scope):
    popen = MagicMock()
    proc = popen.return_value.__enter__.return_value
    proc.wait.return_value = 0
    monkeypatch.setattr(subprocess, "Popen", popen)
    assert scaffold.verify(tmp_path)["scope"] == "not_run"
    popen.assert_not_called()
    (tmp_path / "system.manifest.json").write_text(
        json.dumps({"template": {"id": template}})
    )
    assert not scaffold.verify(tmp_path)["ok"]
    for path in ("backend/sys-server/target/app.jar", "frontend/dist/index.html"):
        file = tmp_path / path
        file.parent.mkdir(parents=True)
        file.write_bytes(b"built")
    result = scaffold.verify(tmp_path)
    assert popen.call_args.args[0] == [
        "node",
        install / "scripts/verify-system.mjs",
        "--system",
        tmp_path,
    ]
    assert result["ok"] and result["scope"] == scope
    assert ("未执行端到端业务验收" in result["summary"]) == (template != "basic_system")
    assert "经营版" not in result["summary"]
    if template == "basic_system":
        (tmp_path / "system.manifest.json").write_text(
            json.dumps({"template": {"id": template}, "factory": True})
        )
        summary = scaffold.verify(tmp_path)["summary"]
        assert all(
            key in summary for key in ("经营版", "导入", "跟单审批", "问答", "权限")
        )
        assert "ERP" not in summary and "现场" not in summary
    proc.wait.return_value = 1
    assert not scaffold.verify(tmp_path)["ok"]  # 遗留产物不能掩盖本次构建失败
    kill = MagicMock()
    monkeypatch.setattr(scaffold.os, "killpg", kill)
    proc.wait.side_effect = [subprocess.TimeoutExpired("secret", 900), -1]
    result = scaffold.verify(tmp_path)
    assert (
        not result["ok"] and "超时" in result["summary"] and "secret" not in str(result)
    )
    assert kill.call_args_list == [
        call(proc.pid, signal.SIGTERM),
        call(proc.pid, signal.SIGKILL),
    ]
