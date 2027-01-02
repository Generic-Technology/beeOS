"""交付源码的内容清单。仅处理独立源码目录，不含构建缓存。"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path


def snapshot(root: Path) -> dict[str, str]:
    """返回相对 POSIX 文件名及 SHA-256。拒绝链接、特殊文件和过大的目录。"""
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError("交付目录必须是独立的真实目录")
    files: dict[str, str] = {}
    size = count = 0
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                count += 1
                path = Path(entry.path)
                relative = path.relative_to(root).as_posix()
                if count > 8192 or len(relative) > 1024:
                    raise ValueError("交付目录条目过多或路径过长")
                if (
                    not entry.name.isprintable()
                    or "\\" in entry.name
                    or ":" in entry.name
                ):
                    raise ValueError("交付源码含不安全的文件名")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("交付源码禁止软链接、硬链接和特殊文件")
                size += info.st_size
                if size > 128 * 1024 * 1024:
                    raise ValueError("交付源码总量超过 128 MiB")
                with path.open("rb") as source:
                    files[relative] = hashlib.file_digest(source, "sha256").hexdigest()
    return dict(sorted(files.items()))
