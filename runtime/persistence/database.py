"""runtime.persistence.database - 连接、事务、迁移与履约单执行互斥锁

设计口径见 docs/runtime-persistence-model.md §0.1：

- 连接串由环境变量 `BEEOS_DATABASE_URL` 提供，不写进代码仓库或日志；
- 迁移文件按版本号命名（`001_xxx.sql`），单事务执行，`schema_version` 记录版本与摘要；
- 隔离级别默认 `READ COMMITTED`；
- 同一履约单的执行互斥使用 PostgreSQL 会话级 advisory lock，
  不写入表字段。**会话级锁不会随连接归还连接池而释放**——必须用专用连接，
  并在释放时显式解锁（或关闭该连接）。

只使用 PostgreSQL 11 支持的语法。
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid as uuid_module
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

import psycopg
from psycopg.rows import dict_row

from runtime.persistence.errors import (
    DatabaseUrlMissing,
    MigrationChecksumMismatch,
    MigrationFileError,
    OrderLockBusy,
)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
DATABASE_URL_ENV = "BEEOS_DATABASE_URL"

_MIGRATION_FILE_RE = re.compile(r"^(\d+)_.+\.sql$")

_SCHEMA_VERSION_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version integer PRIMARY KEY,
    description text NOT NULL,
    checksum text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


@dataclass(frozen=True)
class Migration:
    """一个按版本编号的 SQL 迁移文件"""

    version: int
    name: str
    checksum: str
    sql: str


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """按版本号升序读迁移目录；文件名不合规或版本重复当场报错"""
    if not directory.is_dir():
        return []
    seen: set[int] = set()
    migrations: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        matched = _MIGRATION_FILE_RE.match(path.name)
        if not matched:
            raise MigrationFileError(
                f"迁移文件名必须形如 <版本号>_<说明>.sql：{path.name}"
            )
        version = int(matched.group(1))
        if version in seen:
            raise MigrationFileError(f"迁移版本号重复：{version}（{path.name}）")
        seen.add(version)
        sql = path.read_text(encoding="utf-8")
        migrations.append(
            Migration(
                version=version,
                name=path.stem,
                checksum=hashlib.sha256(sql.encode("utf-8")).hexdigest(),
                sql=sql,
            )
        )
    return sorted(migrations, key=lambda m: m.version)


def advisory_lock_key(order_id: str) -> int:
    """履约单 ID → 会话级 advisory lock 的 64 位有符号键

    键由 SHA-256 派生，跨进程稳定；同一个 order_id 永远拿同一把锁。
    """
    digest = hashlib.sha256(f"beeos:order:{order_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class OrderLock:
    """同一履约单的执行互斥锁（绑定一条**专用连接**）

    使用会话级 `pg_try_advisory_lock`：
    - 拿到锁的连接必须一直持有到执行结束；归还连接池不会释放锁；
    - 连接断开（进程退出）时数据库自动释放锁，恢复扫描器才能接管；
    - 释放时显式 `pg_advisory_unlock` 并关闭这条专用连接。
    """

    def __init__(self, order_id: str, key: int, connection: psycopg.Connection) -> None:
        self.order_id = order_id
        self.key = key
        self.connection = connection
        self._released = False

    @classmethod
    def acquire(cls, database: "Database", order_id: str) -> Optional["OrderLock"]:
        # 同一个 order_id 无论传 str 还是 UUID，都必须落到同一把锁上
        order_id = str(uuid_module.UUID(str(order_id)))
        key = advisory_lock_key(order_id)
        connection = database.connect()
        try:
            row = connection.execute(
                "SELECT pg_try_advisory_lock(%s) AS acquired", (key,)
            ).fetchone()
            connection.commit()
        except Exception:
            connection.close()
            raise
        if not row or not row["acquired"]:
            connection.close()
            return None
        return cls(order_id=order_id, key=key, connection=connection)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            self.connection.execute("SELECT pg_advisory_unlock(%s)", (self.key,))
            self.connection.commit()
        finally:
            # 关闭专用连接，会话级锁随之彻底释放
            self.connection.close()


@dataclass
class Database:
    """一个 PostgreSQL 数据库的连接入口（短连接式：每次事务新开连接）"""

    url: str

    def __post_init__(self) -> None:
        if not self.url:
            raise DatabaseUrlMissing(f"数据库连接串为空；请设置环境变量 {DATABASE_URL_ENV}")

    @classmethod
    def from_env(cls) -> "Database":
        url = os.environ.get(DATABASE_URL_ENV, "").strip()
        if not url:
            raise DatabaseUrlMissing(
                f"未设置环境变量 {DATABASE_URL_ENV}；无法连接 PostgreSQL"
            )
        return cls(url=url)

    def connect(self) -> psycopg.Connection:
        return psycopg.connect(self.url, row_factory=dict_row)

    @contextmanager
    def transaction(self) -> Iterator[psycopg.Connection]:
        connection = self.connect()
        try:
            with connection.transaction():
                yield connection
        finally:
            connection.close()

    def apply_migrations(self) -> list[int]:
        """应用尚未执行的迁移，返回本次应用的版本号列表"""
        return apply_migrations(self)

    @contextmanager
    def order_lock(self, order_id: str) -> Iterator[OrderLock]:
        """获取同一履约单的执行互斥锁；已被占用时抛 OrderLockBusy"""
        lock = OrderLock.acquire(self, order_id)
        if lock is None:
            raise OrderLockBusy(f"履约单 {order_id} 正由另一个执行者持有互斥锁")
        try:
            yield lock
        finally:
            lock.release()


def apply_migrations(database: Database, directory: Path = MIGRATIONS_DIR) -> list[int]:
    """按版本顺序应用迁移

    - 已应用的版本：核对文件摘要，不一致直接报错（已应用的迁移文件只读）；
    - 未应用的版本：在**单个事务**里执行 SQL 并写入 schema_version；
    - 返回本次新应用的版本号列表。
    """
    migrations = discover_migrations(directory)

    with database.transaction() as conn:
        conn.execute(_SCHEMA_VERSION_SQL)
        rows = conn.execute(
            "SELECT version, checksum FROM schema_version ORDER BY version"
        ).fetchall()
    applied = {int(row["version"]): str(row["checksum"]) for row in rows}

    known = {m.version for m in migrations}
    unknown = sorted(set(applied) - known)
    if unknown:
        raise MigrationFileError(
            f"schema_version 里有未找到迁移文件的版本：{unknown}"
        )

    applied_now: list[int] = []
    for migration in migrations:
        if migration.version in applied:
            if applied[migration.version] != migration.checksum:
                raise MigrationChecksumMismatch(
                    f"迁移 {migration.name} 的摘要与 schema_version 记录不符——"
                    "已应用的迁移文件只读，要改表结构请新增迁移"
                )
            continue
        with database.transaction() as conn:
            conn.execute(migration.sql)
            conn.execute(
                "INSERT INTO schema_version (version, description, checksum) "
                "VALUES (%s, %s, %s)",
                (migration.version, migration.name, migration.checksum),
            )
        applied_now.append(migration.version)
    return applied_now
