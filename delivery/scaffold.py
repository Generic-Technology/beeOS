"""调用独立安装的 SystemScaffold。路径由交付工作区提供，不接收客户端命令。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from .tree import snapshot

TEMPLATES = ("basic_system", "crm", "wms")
# 客户端只传项目标识。文件名和必需的资源由服务端决定，允许清单增加资源。
PROFILES = {
    "factory-base": ("factory-base.json", {"customer", "supplier", "product"}),
    "factory-ai-system": (
        "factory-ai-system.json",
        {"customer", "supplier", "product", "design", "followup"},
    ),
}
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


def _template(template: str, profile: str | None = None) -> tuple[Path, dict]:
    if template not in TEMPLATES:
        raise ValueError("不支持的系统模板")
    if profile is not None and (
        not isinstance(profile, str)
        or profile not in PROFILES
        or template != "basic_system"
    ):
        raise ValueError("业务项目清单无效或与系统模板不匹配")
    root = _root()
    if profile is None:
        spec = _manifest(root / "templates" / template / "system.manifest.example.json")
    else:
        filename, required = PROFILES[profile]
        examples = root / "examples"
        if examples.is_symlink():
            raise RuntimeError("业务项目清单目录不能是符号链接")
        spec = _manifest(examples / filename)
        resources = spec.get("resources")
        if (
            spec.get("id") != profile
            or (profile == "factory-ai-system" and spec.get("factory") is not True)
            or not isinstance(resources, list)
            or not all(
                isinstance(r, dict) and isinstance(r.get("id"), str) for r in resources
            )
            or not required.issubset({r["id"] for r in resources})
        ):
            raise RuntimeError("业务项目清单与选定项目或必需模块不匹配")
    if spec["template"].get("id") != template:
        raise RuntimeError("示例清单与选定模板不一致")
    return root, spec


def ensure_configured(
    template: str, *, verify: bool, profile: str | None = None
) -> None:
    """只读预检，不执行 Node 或构建命令。"""
    try:
        root, _ = _template(template, profile)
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


def _run(
    root: Path, script: str, *args: str | Path, timeout: int, stdout=subprocess.DEVNULL
) -> None:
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
            stdout=stdout,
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


def generate(
    target: Path,
    *,
    name: str,
    template: str,
    project_id: str,
    profile: str | None = None,
) -> dict:
    """只从受信模板取得模块、版本和能力。项目标识同时区分工程、包名及 Maven 坐标。"""
    name = validate_name(name)
    if not isinstance(project_id, str) or not re.fullmatch(
        "[0-9a-fA-F]{32}", project_id
    ):
        raise ValueError("无效的系统工程编号")
    project_id = project_id.lower()
    root, spec = _template(template, profile)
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


def _generator_inputs(root: Path) -> dict:
    # --dry-run 只列文件名，同名文件的内容也可能随生成器和工厂扩展变化。
    return {
        name: snapshot(root / name)
        for name in (
            "scripts",
            "catalog",
            "templates/basic_system/scripts",
            "extensions/factory",
        )
        if (root / name).exists()
    }


def update(
    target: Path, *, profile: str, dry_run: bool, preview_sha256: str | None = None
) -> dict:
    """只在已核对来源的副本执行。保留原工程身份，由登记清单提供业务能力。"""
    if profile != "factory-ai-system":
        raise ValueError("请选择 AI 工厂经营版进行增量更新")
    root, spec = _template("basic_system", profile)
    inputs = _generator_inputs(root)
    before = snapshot(target)
    original = _manifest(target / "system.manifest.json")
    if (
        "scaffold.lock.json" not in before
        or original["template"] != spec["template"]
        or original.get("scaffold_version") != spec.get("scaffold_version")
        or not all(k in original for k in ("id", "name", "version", "package"))
    ):
        raise ValueError("已有工程缺少增量生成记录或脚手架版本不匹配")
    for key in ("id", "name", "version", "package"):
        spec[key] = original[key]
    with TemporaryDirectory(prefix="ibuild-update-") as temp, TemporaryFile() as output:
        manifest = Path(temp) / "request.json"
        manifest.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        _run(
            root,
            "generate-system.mjs",
            "--manifest",
            manifest,
            "--update",
            target.absolute(),
            *(["--dry-run"] if dry_run else []),
            timeout=60,
            stdout=output,
        )
        output.seek(0)
        try:
            changes = json.loads(output.read(2 * 1024 * 1024))
        except (ValueError, RecursionError):
            raise RuntimeError("增量生成未返回有效的变更清单") from None
    if not isinstance(changes, dict) or set(changes) != {"created", "updated"}:
        raise RuntimeError("增量变更清单格式无效")
    for names in changes.values():
        if not isinstance(names, list) or any(
            not isinstance(name, str)
            or not name.isprintable()
            or "\\" in name
            or ":" in name
            or any(p in ("", ".", "..") for p in name.split("/"))
            for name in names
        ):
            raise RuntimeError("增量变更清单含无效文件名")
        names.sort()
    after = snapshot(target)
    if dry_run:
        if after != before:
            raise RuntimeError("预览期间工程副本发生变化")
    elif (
        _manifest(target / "system.manifest.json")
        != {**spec, "$schema": "./docs/system-manifest.schema.json"}
        or not before.keys() <= after.keys()
        or changes["created"] != sorted(after.keys() - before.keys())
        or changes["updated"] != sorted(k for k in before if before[k] != after[k])
    ):
        raise RuntimeError("增量生成的源码与变更清单不符")
    if inputs != _generator_inputs(root):
        raise ValueError("生成器或扩展在执行期间发生变化，请重新预览增量变更")
    checksum = hashlib.sha256(
        json.dumps([before, spec, inputs, changes], sort_keys=True).encode()
    ).hexdigest()
    if preview_sha256 and checksum != preview_sha256:
        raise ValueError("工程、业务清单或生成器已变化，请重新预览增量变更")
    return {**changes, "preview_sha256": checksum}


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
    if basic and spec.get("factory") is True:
        summary = "工厂经营版通过隔离环境验收，覆盖数据导入与回滚、缺料预警、跟单审批、问答证据与权限隔离、重启持久化及浏览器操作"
    elif basic:
        summary = "基础系统前后端构建、数据库持久化及浏览器端到端验收通过"
    else:
        summary = f"{template.upper()} 后端架构与契约测试、静态前端构建通过，未执行端到端业务验收"
    return {"ok": True, "scope": scope, "summary": summary}
