"""tests.pg_support - PostgreSQL 集成测试的公共夹具

需要环境变量 `BEEOS_TEST_DATABASE_URL` 指向一个可清空的测试库；
未配置时相关测试整组 skip（不在无数据库的环境里红着装它能跑）。
"""

from __future__ import annotations

import os

import pytest

from runtime.persistence import Database

TEST_DATABASE_URL = (
    os.environ.get("BEEOS_TEST_DATABASE_URL")
    or os.environ.get("BEEOS_DATABASE_URL")
    or ""
).strip()

requires_pg = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="需要 PostgreSQL 测试库：设置 BEEOS_TEST_DATABASE_URL 后运行",
)

_TABLES = (
    "beeos_task_fulfillment_order_result_record",
    "beeos_task_fulfillment_order_process_record",
    "beeos_task_fulfillment_order",
    "beeos_task_item",
    "beeos_task",
)


@pytest.fixture(scope="session")
def pg_database() -> Database:
    if not TEST_DATABASE_URL:
        pytest.skip("需要 PostgreSQL 测试库：设置 BEEOS_TEST_DATABASE_URL 后运行")
    db = Database(TEST_DATABASE_URL)
    db.apply_migrations()
    return db


@pytest.fixture()
def clean_db(pg_database: Database) -> Database:
    with pg_database.transaction() as conn:
        for table in _TABLES:
            conn.execute(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE")
    return pg_database


@pytest.fixture()
def pg_service(clean_db: Database, sample_box_registered: str, tmp_path):
    """指向测试库五张表的 `RuntimeService`（夹具盒 sample_box 已临时登记）"""
    from kanban.trigger import resolve_box_binding
    from runtime.persistence import ContentAddressedStore
    from runtime.service import RuntimeService

    return RuntimeService(
        clean_db, resolve_box_binding, ContentAddressedStore(tmp_path / "cas")
    )
