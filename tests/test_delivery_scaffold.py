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


@pytest.mark.parametrize(
    "field,value",
    [
        ("name", "   "),
        ("name", "系统\n名称"),
        ("name", "名" * 81),
        ("template", "../wms"),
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
