"""在独立构建环境调用受信任的 Coding Agent 适配程序。

仅在运维已隔离进程、构建依赖、凭据、网络和文件系统的专用环境中，才能设置
BEEOS_CODING_ISOLATED=1。该开关是部署方声明，本模块本身不提供沙箱。
BEEOS_CODING_AGENT 指向可执行程序的绝对路径，不接受客户端命令。
BEEOS_CODING_ATTEMPTS 限制尝试次数（1 至 3，默认 2），单次编辑限时 300 秒。
程序在暂存工程内执行，以 UTF-8 从标准输入读取单个 JSON 对象，其中包含
requirement、attempt（从 1 开始）、max_attempts、feedback（上轮检查摘要）。
直接修改源码并退出，退出码 0 表示编辑完成。标准输出、错误输出均不入库。
程序自行负责受控接入模型，环境变量只保留 PATH、LANG 和 TMPDIR。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from .tree import snapshot

_TIMEOUT = 300
_MODULES = {
    "sys-domain",
    "sys-application",
    "sys-api",
    "sys-api-impl",
    "sys-infra",
    "sys-server",
}


def _settings() -> tuple[Path, int]:
    if os.environ.get("BEEOS_CODING_ISOLATED") != "1":
        raise ValueError("请在隔离构建环境中启用 Coding Agent")
    executable = Path(os.environ.get("BEEOS_CODING_AGENT", ""))
    if (
        not executable.is_absolute()
        or not executable.is_file()
        or not os.access(executable, os.X_OK)
    ):
        raise ValueError("BEEOS_CODING_AGENT 需指向可执行程序的绝对路径")
    attempts = os.environ.get("BEEOS_CODING_ATTEMPTS", "2")
    if attempts not in {"1", "2", "3"}:
        raise ValueError("BEEOS_CODING_ATTEMPTS 仅支持 1 至 3 次")
    return executable, int(attempts)


def ensure_configured() -> None:
    """预检只读配置，不能启动 Agent。"""
    _settings()


def _edit(executable: Path, target: Path, request: dict) -> None:
    with subprocess.Popen(
        [executable],
        cwd=target,
        start_new_session=True,
        env={
            key: os.environ[key]
            for key in ("PATH", "LANG", "TMPDIR")
            if key in os.environ
        },
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            proc.communicate(
                json.dumps(request, ensure_ascii=False).encode("utf-8"),
                timeout=_TIMEOUT,
            )
        finally:
            # 即便适配程序已退出，也不能保留进程组中的后台编辑器继续写暂存目录。
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        if proc.returncode != 0:
            raise RuntimeError("Coding Agent 未正常完成编辑")


def _source(name: str) -> bool:
    path = Path(name)
    parts = path.parts
    if any(
        part.startswith(".")
        or part.lower()
        in {
            "test",
            "tests",
            "__tests__",
            "__fixtures__",
            "fixtures",
            "node_modules",
            "scripts",
        }
        for part in parts
    ):
        return False
    if parts[:2] == ("frontend", "src"):
        return path.suffix in {
            ".vue",
            ".ts",
            ".tsx",
            ".js",
            ".jsx",
            ".css",
        } and not path.stem.endswith((".test", ".spec", ".config"))
    if name == "frontend/index.html":
        return True
    return (
        len(parts) >= 6
        and parts[0] == "backend"
        and parts[1] in _MODULES
        and parts[2:5] == ("src", "main", "java")
        and path.suffix == ".java"
    )


def develop(target: Path, *, requirement: str, check: Callable[[Path], dict]) -> dict:
    """调用方必须提供可丢弃的源码副本。仅 ok 为 True 时才可交接给独立验收。"""
    attempts = 0

    def failure(reason: str) -> dict:
        return {
            "ok": False,
            "attempts": attempts,
            "summary": reason,
            "changed_files": [],
        }

    try:
        executable, limit = _settings()
    except ValueError as exc:
        return failure(str(exc))
    if not isinstance(requirement, str) or not requirement.strip():
        return failure("请填写定制需求")
    feedback = ""
    try:
        original = previous = snapshot(target)
        for attempts in range(1, limit + 1):
            _edit(
                executable,
                target,
                {
                    "requirement": requirement,
                    "attempt": attempts,
                    "max_attempts": limit,
                    "feedback": feedback,
                },
            )
            current = snapshot(target)
            changes = sorted(
                name for name, digest in current.items() if original.get(name) != digest
            )
            if original.keys() - current.keys() or not all(map(_source, changes)):
                return failure(
                    "仅可新增或修改前后端业务源码，禁止删除文件或修改构建、验收配置"
                )
            if current == previous or not changes:
                feedback = "未检测到新的业务源码变更"
                previous = current
                continue
            for name in changes:
                text = (target / name).read_text(encoding="utf-8")
                if not text.strip() or "\0" in text:
                    return failure("业务源码必须是非空的 UTF-8 文本")
            previous = current
            # 构建依赖、测试输出和缓存不进入下一轮输入或交接产物。
            with TemporaryDirectory(prefix="ibuild-check-") as folder:
                candidate = shutil.copytree(
                    target, Path(folder) / "candidate", symlinks=True
                )
                if snapshot(candidate) != current:
                    return failure("复制时源码发生变化")
                result = check(candidate)
            if snapshot(target) != current:
                return failure("检查期间源码发生变化")
            if not isinstance(result, dict):
                return failure("开发自检未返回检查结果")
            if result.get("ok") is True:
                return {
                    "ok": True,
                    "attempts": attempts,
                    "changed_files": changes,
                    "summary": f"已修改 {len(changes)} 个源码文件，开发自检通过",
                }
            feedback = str(result.get("summary") or "开发自检未通过")[:512]
    except subprocess.TimeoutExpired:
        return failure("Coding Agent 编辑超时")
    except (OSError, RuntimeError, ValueError):
        return failure("定制失败，请检查 Agent、源码目录和隔离构建环境")
    return failure("达到定制尝试上限，未产生通过自检的源码变更")
