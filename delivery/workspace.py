"""服务端管理的工程目录。只接收当前身份的工程编号，不接受客户端路径。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from .tree import snapshot


def tenant_id(owner: str) -> str:
    return hashlib.sha256(owner.encode()).hexdigest()


def project(tenant: str, project_id: str) -> Path:
    if not re.fullmatch("[a-f0-9]{64}", tenant) or not re.fullmatch(
        "[a-f0-9]{32}", project_id
    ):
        raise ValueError("工程编号或归属无效")
    default = Path.home() / ".local" / "share" / "beeos" / "deliveries"
    root = Path(os.environ.get("BEEOS_DELIVERY_ROOT") or default).expanduser()
    folder = root / tenant / project_id
    if not root.is_absolute() or folder.parent.is_symlink() or folder.is_symlink():
        raise ValueError("工程路径无效")
    return folder


def digest(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def validated(path: Path, expected: str) -> dict[str, str]:
    files = snapshot(path)
    if not files or digest(files) != expected:
        raise ValueError("工程内容与交接版本不一致")
    return files


def copy(source: Path, target: Path, expected: str) -> Path:
    validated(source, expected)
    shutil.copytree(source, target, symlinks=True)
    validated(target, expected)
    return target


def mark_available(folder: Path, result: dict) -> None:
    # 档案与工程分开存储，工程中的源码无法自行声明验收结论。
    metadata = {k: result[k] for k in ("template", "source_sha256", "scaffold_version")}
    with TemporaryDirectory(dir=folder) as temp:
        marker = Path(temp) / "available.json"
        marker.write_text(json.dumps(metadata), encoding="utf-8")
        marker.replace(folder / marker.name)


def base(tenant: str, project_id: str, template: str) -> dict:
    try:
        folder = project(tenant, project_id)
        marker = folder / "available.json"
        if marker.is_symlink():
            raise ValueError
        info = json.loads(marker.read_text(encoding="utf-8"))
        if info["template"] != template:
            raise ValueError
        validated(folder / "source", info["source_sha256"])
        return info
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError("已有工程不可用，请核对工程编号、归属、模板及完整性") from None


def _file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def publish(folder: Path, expected: str) -> str:
    source = folder / "source"
    files = validated(source, expected)
    with TemporaryDirectory(dir=folder) as temp:
        path = Path(temp) / "release.zip"
        with ZipFile(path, "x", compression=ZIP_DEFLATED) as archive:
            for name in files:
                archive.write(source / name, name)
        checksum = _file_hash(path)
        path.replace(folder / path.name)
        return checksum


def inspect(folder: Path, result: dict) -> int:
    path = folder / "release.zip"
    if path.is_symlink() or _file_hash(path) != result["archive_sha256"]:
        raise ValueError("发布包校验失败")
    files = validated(folder / "source", result["source_sha256"])
    with ZipFile(path) as archive:
        if archive.namelist() != list(files):
            raise ValueError("发布包内文件清单不符")
        for name, expected in files.items():
            with archive.open(name) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError("发布包内容与验收版本不一致")
    return len(files)


def package_bytes(artifact: dict, owner: str) -> bytes:
    tenant = tenant_id(owner)
    if artifact.get("tenant") != tenant:
        raise ValueError("工程不可用")
    path = project(tenant, artifact["project_id"]) / "release.zip"
    if path.is_symlink() or path.stat().st_size > 150 * 1024 * 1024:
        raise ValueError("发布包不可用")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != artifact.get("archive_sha256"):
        raise ValueError("发布包已变更")
    return data
