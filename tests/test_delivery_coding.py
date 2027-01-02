"""定制适配契约。只在临时目录使用本地测试程序，不连接模型或执行生成的源码。"""

import hashlib
import os
import sys
from textwrap import dedent

import pytest

from delivery import coding
from delivery.tree import snapshot


@pytest.fixture
def project(tmp_path, monkeypatch):
    folder = tmp_path / "staging"
    (folder / "frontend/src").mkdir(parents=True)
    (folder / "frontend/index.html").write_text("initial")
    (folder / "frontend/package.json").write_text("{}")
    executable = tmp_path / "coding agent"
    monkeypatch.setenv("BEEOS_CODING_ISOLATED", "1")
    monkeypatch.setenv("BEEOS_CODING_AGENT", str(executable))
    monkeypatch.delenv("BEEOS_CODING_ATTEMPTS", raising=False)

    def install(script):
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "request = json.load(sys.stdin)\n" + dedent(script)
        )
        executable.chmod(0o700)
        return executable

    return folder, install


def test_coding_requires_opt_in_and_valid_operator_configuration(project, monkeypatch):
    folder, install = project
    executable = install("Path('started').touch()")
    coding.ensure_configured()
    assert not (folder / "started").exists()
    for setting, value in (
        ("BEEOS_CODING_ISOLATED", "0"),
        ("BEEOS_CODING_AGENT", "relative/path"),
        ("BEEOS_CODING_AGENT", str(executable) + " --option"),
        ("BEEOS_CODING_ATTEMPTS", "0"),
        ("BEEOS_CODING_ATTEMPTS", "4"),
    ):
        with monkeypatch.context() as ctx:
            ctx.setenv(setting, value)
            with pytest.raises(ValueError):
                coding.ensure_configured()
            result = coding.develop(folder, requirement="需求", check=pytest.fail)
            assert not result["ok"] and result["attempts"] == 0
    assert not coding.develop(folder, requirement=" ", check=pytest.fail)["ok"]
    executable.chmod(0o600)
    with pytest.raises(ValueError):
        coding.ensure_configured()


def test_agent_receives_json_and_feedback_checks_on_disposable_copy(
    project, monkeypatch, capfd
):
    folder, install = project
    monkeypatch.setenv("BEEOS_ACCESS_TOKEN", "secret")
    install("""
        assert request["max_attempts"] == 2
        assert request["requirement"] == "业务 $(touch injected)"
        assert "BEEOS_ACCESS_TOKEN" not in os.environ
        print("secret")
        print("secret", file=sys.stderr)
        assert not Path("build-output").exists()
        if request["attempt"] == 1:
            assert request["feedback"] == ""
            Path("frontend/index.html").write_text("changed")
        else:
            assert request["feedback"] == "缺少订单页面"
            Path("frontend/src/Order.vue").write_text("<template>订单</template>")
            backend = Path("backend/sys-domain/src/main/java/com/example/Order.java")
            backend.parent.mkdir(parents=True)
            backend.write_text("public class Order {}")
    """)
    checked = []

    def check(candidate):
        assert candidate.resolve() != folder.resolve()
        assert (candidate / "frontend/index.html").read_text() == "changed"
        assert not (candidate / "build-output").exists()
        (candidate / "build-output").touch()
        checked.append(candidate)
        return {
            "ok": (candidate / "frontend/src/Order.vue").is_file(),
            "scope": "basic_e2e",
            "summary": "缺少订单页面",
        }

    result = coding.develop(folder, requirement="业务 $(touch injected)", check=check)
    assert "secret" not in str(result) + str(capfd.readouterr())
    assert result["ok"] and result["attempts"] == len(checked) == 2
    assert result["changed_files"] == [
        "backend/sys-domain/src/main/java/com/example/Order.java",
        "frontend/index.html",
        "frontend/src/Order.vue",
    ]
    assert not any(candidate.exists() for candidate in checked)
    assert not (folder / "injected").exists()
    assert not (folder / "build-output").exists()


@pytest.mark.parametrize(
    "file",
    [
        "system.manifest.json",
        "frontend/package.json",
        "frontend/src/Main.spec.ts",
        "frontend/src/__fixtures__/user.ts",
        "frontend/src/vite.config.ts",
        "backend/pom.xml",
        "backend/sys-domain/src/test/java/Order.java",
        "scripts/verify-system.mjs",
        ".env",
    ],
)
def test_protected_writes_stop_before_check(project, file):
    folder, install = project
    install(f"""
        Path("frontend/index.html").write_text("edited")
        path = Path({file!r})
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("tampered")
    """)
    result = coding.develop(folder, requirement="需求", check=pytest.fail)
    assert not result["ok"] and result["attempts"] == 1 and not result["changed_files"]


@pytest.mark.parametrize(
    "script",
    [
        "Path('frontend/index.html').unlink()",
        "Path('frontend/src/Empty.ts').touch()",
        "Path('frontend/src/Main.ts').write_bytes(bytes([0, 1]))",
        "Path('frontend/src/User.ts').symlink_to('../index.html')",
        "os.link('frontend/index.html', 'frontend/src/User.ts')",
        "sys.exit('secret')",
    ],
)
def test_invalid_edit_or_agent_failure_stops_immediately(project, script):
    folder, install = project
    install(script)
    result = coding.develop(folder, requirement="需求", check=pytest.fail)
    assert not result["ok"] and result["attempts"] == 1
    assert "secret" not in str(result)


def test_noop_or_failed_edits_never_pass_and_retries_are_bounded(project, monkeypatch):
    folder, install = project
    install("pass")
    result = coding.develop(folder, requirement="需求", check=pytest.fail)
    assert not result["ok"] and result["attempts"] == 2
    monkeypatch.setenv("BEEOS_CODING_ATTEMPTS", "3")
    install('Path("frontend/index.html").write_text(str(request["attempt"]))')
    checks = []

    def check(candidate):
        checks.append((candidate / "frontend/index.html").read_text())
        return {"ok": False, "scope": "template_build", "summary": "未通过"}

    result = coding.develop(folder, requirement="需求", check=check)
    assert not result["ok"] and result["attempts"] == 3
    assert checks == ["1", "2", "3"]


def test_timeout_is_sanitized_and_stops_agent(project, monkeypatch):
    folder, install = project
    install("import time; time.sleep(5)")
    monkeypatch.setattr(coding, "_TIMEOUT", 0.05)
    result = coding.develop(folder, requirement="需求", check=pytest.fail)
    assert (
        not result["ok"]
        and "超时" in result["summary"]
        and str(folder) not in str(result)
    )


def test_reject_staging_mutation_during_check(project):
    folder, install = project
    install('Path("frontend/index.html").write_text("changed")')

    def check(_candidate):
        (folder / "frontend/index.html").write_text("replacement")
        return {"ok": True, "scope": "template_build", "summary": "通过"}

    result = coding.develop(folder, requirement="需求", check=check)
    assert not result["ok"] and result["attempts"] == 1


def test_snapshot_covers_content_and_rejects_special_paths(tmp_path):
    root = tmp_path / "output"
    (root / "nested").mkdir(parents=True)
    (root / "nested/example.txt").write_bytes(b"abc")
    assert snapshot(root) == {"nested/example.txt": hashlib.sha256(b"abc").hexdigest()}
    link = tmp_path / "link"
    link.symlink_to(root)
    with pytest.raises(ValueError):
        snapshot(link)
    for filename in ("a:b", "a\\b", "a\nb"):
        (root / filename).touch()
        with pytest.raises(ValueError):
            snapshot(root)
        (root / filename).unlink()
    os.mkfifo(root / "special")
    with pytest.raises(ValueError):
        snapshot(root)
