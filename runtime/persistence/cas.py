"""runtime.persistence.cas - 内容寻址对象存储（docs/runtime-persistence-model.md §7.1）

- 大对象与二进制（小票照片、附件等）写入 `BEEOS_ARTIFACT_DIR` 下的 CAS；
- 引用形状：`{"kind":"cas","sha256":"<64 位十六进制>","size":12345,"media_type":"..."}`；
- 写入顺序：临时文件 → 校验 SHA-256 → 原子重命名进 CAS → 由数据库事务提交引用；
- 读取时核对摘要与大小，缺失或损坏显式报错；
- 不超过 64 KiB 的结构化内容直接内联进 JSONB，不落 CAS。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from runtime.persistence.errors import (
    ArtifactCorrupt,
    ArtifactMissing,
    ArtifactStoreError,
    ArtifactStoreUnavailable,
)

ARTIFACT_DIR_ENV = "BEEOS_ARTIFACT_DIR"
INLINE_LIMIT_BYTES = 64 * 1024
CAS_KIND = "cas"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class ContentAddressedStore:
    """以 SHA-256 为地址的不可变对象存储"""

    root: Path

    @classmethod
    def from_env(cls) -> "ContentAddressedStore":
        root = os.environ.get(ARTIFACT_DIR_ENV, "").strip()
        if not root:
            raise ArtifactStoreUnavailable(
                f"未设置环境变量 {ARTIFACT_DIR_ENV}；无法定位对象存储目录"
            )
        return cls(root=Path(root))

    def object_path(self, sha256: str) -> Path:
        if not _SHA256_RE.match(sha256):
            raise ArtifactCorrupt(f"非法 sha256：{sha256!r}")
        return self.root / "objects" / sha256[:2] / sha256

    def put_bytes(self, data: bytes, *, media_type: str) -> dict[str, Any]:
        """写入字节并返回 CAS 引用（同一内容只落一份）"""
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("put_bytes 需要 bytes")
        payload = bytes(data)
        digest = hashlib.sha256(payload).hexdigest()
        target = self.object_path(digest)
        if target.exists() and target.stat().st_size == len(payload):
            return self._make_ref(digest, len(payload), media_type)

        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, target)
            try:
                dir_fd = os.open(str(target.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return self._make_ref(digest, len(payload), media_type)

    def get_bytes(self, ref: dict[str, Any]) -> bytes:
        """按引用读取并校验摘要与大小；缺失或损坏显式报错"""
        sha256, size = _validate_ref(ref)
        path = self.object_path(sha256)
        if not path.exists():
            raise ArtifactMissing(f"对象不存在：sha256={sha256}")
        data = path.read_bytes()
        actual = hashlib.sha256(data).hexdigest()
        if actual != sha256:
            raise ArtifactCorrupt(
                f"对象摘要不符：期望 {sha256}，实际 {actual}"
            )
        if len(data) != size:
            raise ArtifactCorrupt(
                f"对象大小不符：期望 {size}，实际 {len(data)}"
            )
        return data

    @staticmethod
    def _make_ref(digest: str, size: int, media_type: str) -> dict[str, Any]:
        return {
            "kind": CAS_KIND,
            "sha256": digest,
            "size": size,
            "media_type": media_type,
        }


def _validate_ref(ref: Any) -> tuple[str, int]:
    if not isinstance(ref, dict) or ref.get("kind") != CAS_KIND:
        raise ArtifactCorrupt(f"不是 CAS 引用：{ref!r}")
    sha256 = ref.get("sha256")
    size = ref.get("size")
    media_type = ref.get("media_type")
    if not isinstance(sha256, str) or not _SHA256_RE.match(sha256):
        raise ArtifactCorrupt(f"CAS 引用的 sha256 非法：{sha256!r}")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ArtifactCorrupt(f"CAS 引用的 size 非法：{size!r}")
    if not isinstance(media_type, str) or not media_type:
        raise ArtifactCorrupt(f"CAS 引用的 media_type 非法：{media_type!r}")
    return sha256, size


def is_cas_ref(value: Any) -> bool:
    """是不是一个 CAS 引用（而不是普通结构化内容）"""
    return (
        isinstance(value, dict)
        and value.get("kind") == CAS_KIND
        and isinstance(value.get("sha256"), str)
    )


def pack_json_value(value: Any, store: Optional[ContentAddressedStore]) -> Any:
    """结构化内容入库前的打包

    序列化后不超过 64 KiB → 原样返回（内联进 JSONB）；
    超过阈值 → 写入 CAS 并返回引用；没有配置 CAS 则显式报错（不静默内联超大内容）。
    """
    if value is None:
        return None
    if is_cas_ref(value):
        return value
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) <= INLINE_LIMIT_BYTES:
        return value
    if store is None:
        raise ArtifactStoreUnavailable(
            f"内容有 {len(raw)} 字节，超过内联阈值 {INLINE_LIMIT_BYTES}，"
            f"但未配置对象存储（设置 {ARTIFACT_DIR_ENV} 或传入 ContentAddressedStore）"
        )
    return store.put_bytes(raw, media_type="application/json")


def unpack_json_value(value: Any, store: Optional[ContentAddressedStore]) -> Any:
    """把 CAS 引用还原成结构化内容；内联内容原样返回"""
    if is_cas_ref(value):
        if store is None:
            raise ArtifactStoreError(
                "内容以 CAS 引用保存，但当前未配置对象存储，无法还原"
            )
        raw = store.get_bytes(value)
        return json.loads(raw.decode("utf-8"))
    return value
