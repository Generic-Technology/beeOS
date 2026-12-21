"""runtime.persistence - runtime 五张持久化表的数据访问层

设计真源：`docs/runtime-persistence-model.md`

模块：
- database：连接、事务、按版本迁移、履约单执行互斥锁（advisory lock）
- repository：五张表的读写与乐观锁受控更新
- read_model：五张表的只读查询层（履约记录 / 任务总览 / 盒子产出）
- cas：内容寻址对象存储（超过 64 KiB 的内容与二进制对象）
- legacy：旧 JSONL 运行记录的只读历史视图
- statuses / errors：状态枚举与异常类型
"""

from runtime.persistence.cas import (
    ContentAddressedStore,
    INLINE_LIMIT_BYTES,
    is_cas_ref,
    pack_json_value,
    unpack_json_value,
)
from runtime.persistence.database import (
    DATABASE_URL_ENV,
    MIGRATIONS_DIR,
    Database,
    Migration,
    OrderLock,
    advisory_lock_key,
    apply_migrations,
    discover_migrations,
)
from runtime.persistence.errors import (
    ArtifactCorrupt,
    ArtifactMissing,
    ArtifactStoreError,
    ArtifactStoreUnavailable,
    BoxResolutionError,
    DatabaseUrlMissing,
    IntakeError,
    ItemNotFound,
    MigrationChecksumMismatch,
    MigrationFileError,
    OrderLockBusy,
    OrderNotFound,
    PersistenceError,
    StateConflict,
    TaskNotFound,
)
from runtime.persistence.legacy import LegacyJsonlView
from runtime.persistence.read_model import RuntimeReadModel
from runtime.persistence.repository import RuntimeRepository

__all__ = [
    "ArtifactCorrupt",
    "ArtifactMissing",
    "ArtifactStoreError",
    "ArtifactStoreUnavailable",
    "BoxResolutionError",
    "ContentAddressedStore",
    "DATABASE_URL_ENV",
    "Database",
    "DatabaseUrlMissing",
    "INLINE_LIMIT_BYTES",
    "IntakeError",
    "ItemNotFound",
    "LegacyJsonlView",
    "MIGRATIONS_DIR",
    "Migration",
    "MigrationChecksumMismatch",
    "MigrationFileError",
    "OrderLock",
    "OrderLockBusy",
    "OrderNotFound",
    "PersistenceError",
    "RuntimeReadModel",
    "RuntimeRepository",
    "StateConflict",
    "TaskNotFound",
    "advisory_lock_key",
    "apply_migrations",
    "discover_migrations",
    "is_cas_ref",
    "pack_json_value",
    "unpack_json_value",
]
