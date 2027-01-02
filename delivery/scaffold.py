"""调用独立安装的 SystemScaffold。路径由交付工作区提供，不接收客户端命令。"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

TEMPLATES = ("basic_system", "crm", "wms")
_DEFAULT_ROOT = Path(__file__).resolve().parents[2] / "SystemScaffold"
_BUILD_ENV = ("PATH", "HOME", "LANG", "JAVA_HOME", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH")


def validate_name(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name.isprintable()
        or not 1 <= len(name.strip()) <= 80
    ):
        raise ValueError("系统名称须为 1 至 80 个可打印字符")
    return name.strip()


def _root() -> Path:
    configured = os.getenv("BEEOS_SCAFFOLD_ROOT", "").strip()
    root = Path(configured).expanduser() if configured else _DEFAULT_ROOT
    if not root.is_absolute() or not root.is_dir():
        raise RuntimeError(
            "请将 BEEOS_SCAFFOLD_ROOT 设置为 SystemScaffold 的安装绝对路径"
        )
    return root


def _manifest(path: Path) -> dict:
    try:
        if (
            path.is_file()
            and not path.is_symlink()
            and path.stat().st_size <= 256 * 1024
        ):
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("template"), dict):
                return data
    except (OSError, ValueError, RecursionError):
        pass
    raise RuntimeError("系统清单缺失或格式无效")


def _template(template: str) -> tuple[Path, dict]:
    if template not in TEMPLATES:
        raise ValueError("不支持的系统模板")
    root = _root()
    spec = _manifest(root / "templates" / template / "system.manifest.example.json")
    if spec["template"].get("id") != template:
        raise RuntimeError("示例清单与选定模板不一致")
    return root, spec


def ensure_configured(template: str, *, verify: bool) -> None:
    """只读预检，不执行 Node 或构建命令。"""
    try:
        root, _ = _template(template)
    except RuntimeError as error:
        raise ValueError(str(error)) from None
    scripts = ["generate-system.mjs"]
    if verify:
        scripts.append("verify-system.mjs")
    for script in scripts:
        if not (root / "scripts" / script).is_file():
            raise ValueError(f"SystemScaffold 缺少 {script}，请核对安装版本")
    if not shutil.which("node"):
        raise ValueError("未找到 Node.js，请检查 PATH")


def _run(root: Path, script: str, *args: str | Path, timeout: int) -> None:
    command = root / "scripts" / script
    if not command.is_file():
        raise RuntimeError(f"SystemScaffold 缺少 {script}，请核对安装版本")
    # 避免把平台令牌、数据库连接串或构建工具的原始日志写入履约记录。
    try:
        with subprocess.Popen(
            ["node", command, *args],
            cwd=root,
            env={key: os.environ[key] for key in _BUILD_ENV if key in os.environ},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as proc:
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                # 先让验收程序清理临时服务，再回收进程组中仍在运行的构建工具。
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGTERM)
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=10)
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise RuntimeError(
                    f"SystemScaffold {script} 超时（{timeout} 秒）"
                ) from None
    except OSError:
        raise RuntimeError(
            "无法启动 SystemScaffold，请检查 Node.js 和安装目录"
        ) from None
    if code:
        raise RuntimeError(
            f"SystemScaffold {script} 执行失败（退出码 {code}），请核对模板与构建环境"
        )


def generate(target: Path, *, name: str, template: str, project_id: str) -> dict:
    """只从受信模板取得模块、版本和能力。项目标识同时区分工程、包名及 Maven 坐标。"""
    name = validate_name(name)
    if not isinstance(project_id, str) or not re.fullmatch(
        "[0-9a-fA-F]{32}", project_id
    ):
        raise ValueError("无效的系统工程编号")
    project_id = project_id.lower()
    root, spec = _template(template)
    key = f"app-{project_id}"
    spec.update(
        id=key, name=name, package={"name": key, "group": f"com.ibuild.p{project_id}"}
    )
    with TemporaryDirectory(prefix="ibuild-manifest-") as directory:
        manifest = Path(directory) / "request.json"
        manifest.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        _run(
            root,
            "generate-system.mjs",
            "--manifest",
            manifest,
            "--output",
            target.absolute(),
            timeout=60,
        )
    actual = _manifest(target / "system.manifest.json")
    if actual != {**spec, "$schema": "./docs/system-manifest.schema.json"}:
        raise RuntimeError("生成的系统清单与请求不一致")
    return actual


def _missing_artifacts(target: Path) -> str:
    def built(path: Path) -> bool:
        return path.is_file() and not path.is_symlink() and path.stat().st_size > 0

    if not any(
        built(path) for path in (target / "backend/sys-server/target").glob("*.jar")
    ):
        return "未找到后端 JAR，请检查 Maven 编译和测试"
    if not built(target / "frontend/dist/index.html"):
        return "未找到前端入口，请检查 npm 依赖和前端构建"
    return ""


def verify(target: Path) -> dict:
    """构建受信生成工程。仅基础模板提供真实数据库及浏览器端到端验收。"""
    scope = "not_run"
    try:
        manifest = target / "system.manifest.json"
        if target.is_symlink():
            raise RuntimeError("待验收的系统目录无效")
        spec = _manifest(manifest)
        template = spec["template"].get("id")
        if template not in TEMPLATES:
            raise RuntimeError("待验收的系统模板或目录无效")
        basic = template == "basic_system"
        scope = "basic_e2e" if basic else "template_build"
        root = _root()
        try:
            _run(root, "verify-system.mjs", "--system", target.absolute(), timeout=900)
        except RuntimeError as error:
            hint = _missing_artifacts(target)
            return {
                "ok": False,
                "scope": scope,
                "summary": f"{error}。{hint}" if hint else str(error),
            }
        if _manifest(manifest) != spec:
            raise RuntimeError("验收期间系统清单发生变化")
        missing = _missing_artifacts(target)
        if missing:
            raise RuntimeError(missing)
    except (OSError, RuntimeError) as error:
        message = (
            str(error) if isinstance(error, RuntimeError) else "无法读取系统构建产物"
        )
        return {"ok": False, "scope": scope, "summary": message}
    summary = (
        "基础系统前后端构建、数据库持久化及浏览器端到端验收通过"
        if basic
        else f"{template.upper()} 后端架构与契约测试、静态前端构建通过，未执行端到端业务验收"
    )
    return {"ok": True, "scope": scope, "summary": summary}
