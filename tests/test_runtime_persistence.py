"""tests.test_runtime_persistence - 五张持久化表与 CAS

对应 docs/runtime-persistence-model.md §3 / §7.1。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import psycopg
import pytest

from runtime.persistence import (
    ContentAddressedStore,
    DatabaseUrlMissing,
    INLINE_LIMIT_BYTES,
    MigrationChecksumMismatch,
    MigrationFileError,
    OrderLockBusy,
    RuntimeRepository,
    StateConflict,
    discover_migrations,
    pack_json_value,
    unpack_json_value,
    ArtifactCorrupt,
    ArtifactMissing,
    ArtifactStoreUnavailable,
)
from tests.pg_support import clean_db, pg_database, requires_pg  # noqa: F401


pytestmark = requires_pg


def _new_order(repo: RuntimeRepository, *, biz_id: str | None = None, item_key: str = "default"):
    biz_id = biz_id or uuid.uuid4().hex
    task_id = uuid.uuid4()
    item_id = uuid.uuid4()
    order_id = uuid.uuid4()
    result = repo.accept_direct(
        task={
            "task_id": task_id,
            "task_type": "demo_task",
            "biz_source": "human",
            "biz_type": "demo_request",
            "biz_id": biz_id,
            "task_name": "演示任务",
            "task_content": "演示复用任务内容",
        },
        item={
            "task_item_id": item_id,
            "item_key": item_key,
            "item_type": "demo_item",
            "item_name": "演示子项",
            "beebox_id": "demo_box",
            "input": {"hello": "world"},
            "expected_result": {"hello": "world"},
        },
        order={
            "order_id": order_id,
            "beebox_id": "demo_box",
            "beebox_version": 1,
            "beeline_id": "beeline_demo_v1",
            "beeline_version": 1,
            "order_ext_json": {"box_task": "demo_task"},
        },
    )
    return result


# ============================================================
# 迁移
# ============================================================


def test_migration_files_follow_versioned_naming():
    migrations = discover_migrations()
    assert [m.version for m in migrations] == sorted(m.version for m in migrations)
    assert migrations[0].version == 1
    assert migrations[0].checksum and len(migrations[0].checksum) == 64


def test_discover_migrations_rejects_bad_name_and_duplicate(tmp_path):
    (tmp_path / "bad.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(MigrationFileError):
        discover_migrations(tmp_path)

    other = tmp_path / "dup"
    other.mkdir()
    (other / "001_a.sql").write_text("SELECT 1;", encoding="utf-8")
    (other / "001_b.sql").write_text("SELECT 2;", encoding="utf-8")
    with pytest.raises(MigrationFileError):
        discover_migrations(other)


def test_apply_migrations_is_idempotent(clean_db):
    assert clean_db.apply_migrations() == []
    with clean_db.transaction() as conn:
        rows = conn.execute("SELECT version, checksum FROM schema_version").fetchall()
    assert {r["version"]: r["checksum"] for r in rows} == {
        m.version: m.checksum for m in discover_migrations()
    }


def test_applied_migration_file_is_read_only(clean_db):
    with clean_db.transaction() as conn:
        original = conn.execute(
            "SELECT checksum FROM schema_version WHERE version = 1"
        ).fetchone()["checksum"]
        conn.execute(
            "UPDATE schema_version SET checksum = %s WHERE version = 1", ("0" * 64,)
        )
    try:
        with pytest.raises(MigrationChecksumMismatch):
            clean_db.apply_migrations()
    finally:
        with clean_db.transaction() as conn:
            conn.execute(
                "UPDATE schema_version SET checksum = %s WHERE version = 1",
                (original,),
            )


def test_database_requires_url(monkeypatch):
    from runtime.persistence import Database

    with pytest.raises(DatabaseUrlMissing):
        Database(url="")
    monkeypatch.delenv("BEEOS_DATABASE_URL", raising=False)
    with pytest.raises(DatabaseUrlMissing):
        Database.from_env()


# ============================================================
# 受理与约束
# ============================================================


def test_accept_direct_is_idempotent_by_business_key(clean_db):
    repo = RuntimeRepository(clean_db)
    first = _new_order(repo, biz_id="B1")
    second = _new_order(repo, biz_id="B1")
    assert first["created"] is True
    assert second["created"] is False
    assert second["task"]["task_id"] == first["task"]["task_id"]
    assert second["item"]["task_item_id"] == first["item"]["task_item_id"]
    assert second["order"]["order_id"] == first["order"]["order_id"]
    assert first["task"]["task_status"] == "decomposed"
    assert first["item"]["item_status"] == "pending"
    assert first["order"]["order_status"] == "pending"


def test_active_order_unique_per_item(clean_db):
    repo = RuntimeRepository(clean_db)
    bundle = _new_order(repo, biz_id="B-active")
    with pytest.raises(psycopg.errors.UniqueViolation):
        repo.insert_order(
            {
                "order_id": uuid.uuid4(),
                "task_item_id": bundle["item"]["task_item_id"],
                "task_id": bundle["task"]["task_id"],
                "beebox_id": "demo_box",
                "beebox_version": 1,
                "beeline_id": "beeline_demo_v1",
                "beeline_version": 1,
            }
        )


def test_optimistic_lock_rejects_stale_version(clean_db):
    repo = RuntimeRepository(clean_db)
    bundle = _new_order(repo, biz_id="B-version")
    order = bundle["order"]
    updated = repo.update_order_status(
        order["order_id"],
        expected_version=order["version"],
        from_statuses=("pending",),
        to_status="running",
        started_at=order["created_at"],
    )
    assert updated["version"] == order["version"] + 1
    with pytest.raises(StateConflict):
        repo.update_order_status(
            order["order_id"],
            expected_version=order["version"],
            from_statuses=("pending",),
            to_status="running",
        )


def test_process_record_attempts_are_numbered(clean_db):
    repo = RuntimeRepository(clean_db)
    bundle = _new_order(repo, biz_id="B-process")
    oid = bundle["order"]["order_id"]
    first = repo.start_process_record(oid, "op_a", input={"x": 1})
    assert first["retry_count"] == 0
    repo.finish_process_record(first["process_record_id"], status="failed", error_code="x")
    second = repo.start_process_record(oid, "op_a", input={"x": 2})
    assert second["retry_count"] == 1
    records = repo.list_process_records(oid)
    assert [r["retry_count"] for r in records] == [0, 1]


def test_result_record_requires_same_order_process_record(clean_db):
    repo = RuntimeRepository(clean_db)
    a = _new_order(repo, biz_id="B-result-a")
    b = _new_order(repo, biz_id="B-result-b")
    record = repo.start_process_record(a["order"]["order_id"], "@finalize_output")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        repo.append_result_record(
            b["order"]["order_id"],
            record["process_record_id"],
            result_type="artifact",
            result_key="x",
            result_content={"x": 1},
        )


def test_order_lock_is_exclusive_until_released(clean_db):
    lock = clean_db.order_lock(str(uuid.uuid4()))
    with lock as held:
        assert held.order_id
        with pytest.raises(OrderLockBusy):
            with clean_db.order_lock(held.order_id):
                pass
    # 释放后可再次获得同一把锁
    with clean_db.order_lock(held.order_id):
        pass


# ============================================================
# CAS 对象存储
# ============================================================


def test_cas_roundtrip_and_content_addressed(tmp_path):
    store = ContentAddressedStore(tmp_path)
    ref1 = store.put_bytes(b"hello", media_type="text/plain")
    ref2 = store.put_bytes(b"hello", media_type="text/plain")
    assert ref1 == ref2
    assert ref1["size"] == 5
    assert store.get_bytes(ref1) == b"hello"
    assert len(list((tmp_path / "objects").rglob("*"))) < 5


def test_cas_missing_and_corrupt_are_explicit(tmp_path):
    store = ContentAddressedStore(tmp_path)
    ref = store.put_bytes(b"abc", media_type="text/plain")
    path = store.object_path(ref["sha256"])
    path.write_bytes(b"abd")
    with pytest.raises(ArtifactCorrupt):
        store.get_bytes(ref)
    path.unlink()
    with pytest.raises(ArtifactMissing):
        store.get_bytes(ref)


def test_inline_threshold_and_large_content_go_to_cas(tmp_path):
    store = ContentAddressedStore(tmp_path)
    small = {"a": "b"}
    assert pack_json_value(small, store) == small
    large = {"blob": "x" * (INLINE_LIMIT_BYTES + 1)}
    ref = pack_json_value(large, store)
    assert ref["kind"] == "cas"
    assert unpack_json_value(ref, store) == large
    with pytest.raises(ArtifactStoreUnavailable):
        pack_json_value(large, None)
    with pytest.raises(Exception):
        unpack_json_value(ref, None)


def test_organization_upgrade_preserves_legacy_rows(clean_db):
    with clean_db.transaction() as conn:
        conn.execute("CREATE SCHEMA org_upgrade_check")
        conn.execute("SET LOCAL search_path = org_upgrade_check")
        migrations = {m.version: m.sql for m in discover_migrations()}
        for version in (1, 2, 3):
            conn.execute(migrations[version])
        task_id = uuid.uuid4()
        conn.execute(
            "INSERT INTO beeos_task (task_id, task_type, biz_source, biz_type, biz_id, "
            "task_name, task_content, created_at, updated_at) "
            "VALUES (%s, 'sample', 'human', 'sample', 'job', 'example', 'content', now(), now())",
            (task_id,),
        )
        conn.execute(migrations[4])
        row = conn.execute(
            "SELECT task_id, organization_id, creator_type, creator_id FROM beeos_task "
            "WHERE task_id = %s", (task_id,)
        ).fetchone()
        assert row == {
            "task_id": task_id,
            "organization_id": None,
            "creator_type": None,
            "creator_id": None,
        }
        conn.execute("DROP SCHEMA org_upgrade_check CASCADE")


def test_task_key_upgrade_preserves_unkeyed_tasks(clean_db):  # noqa: F811
    with clean_db.transaction() as conn:
        conn.execute("CREATE SCHEMA task_key_upgrade")
        conn.execute("SET LOCAL search_path = task_key_upgrade")
        migrations = {m.version: m.sql for m in discover_migrations()}
        for version in range(1, 6):
            conn.execute(migrations[version])
        unkeyed = uuid.uuid4()
        conn.execute(
            "INSERT INTO beeos_task (task_id, task_type, biz_source, biz_type, biz_id, "
            "task_name, task_content, created_at, updated_at) VALUES "
            "(%s, 'sample', 'human', 'sample', 'one', 'name', 'content', now(), now()), "
            "(%s, 'sample', 'human', 'sample', 'two', 'name', 'content', now(), now())",
            (uuid.uuid4(), unkeyed),
        )
        conn.execute(migrations[6])
        assert conn.execute(
            "SELECT task_id, idempotency_key FROM beeos_task ORDER BY biz_id"
        ).fetchall() == [
            {"task_id": conn.execute(
                "SELECT task_id FROM beeos_task WHERE biz_id = 'one'"
            ).fetchone()["task_id"], "idempotency_key": None},
            {"task_id": unkeyed, "idempotency_key": None},
        ]
        conn.execute("DROP SCHEMA task_key_upgrade CASCADE")


def test_retire_intake_request_requires_empty_table(clean_db):  # noqa: F811
    with clean_db.transaction() as conn:
        conn.execute("CREATE SCHEMA retire_intake")
        conn.execute("SET LOCAL search_path = retire_intake")
        migrations = {m.version: m.sql for m in discover_migrations()}
        for version in range(1, 7):
            conn.execute(migrations[version])
        conn.execute(migrations[7])
        assert conn.execute(
            "SELECT to_regclass('retire_intake.beeos_intake_request') AS table_name"
        ).fetchone()["table_name"] is None
        conn.execute("DROP SCHEMA retire_intake CASCADE")

    with clean_db.transaction() as conn:
        conn.execute("CREATE SCHEMA retire_intake_block")
        conn.execute("SET LOCAL search_path = retire_intake_block")
        migrations = {m.version: m.sql for m in discover_migrations()}
        for version in range(1, 7):
            conn.execute(migrations[version])
        task_id = uuid.uuid4()
        conn.execute(
            "INSERT INTO beeos_task (task_id, task_type, biz_source, biz_type, biz_id, "
            "task_name, task_content, created_at, updated_at) VALUES "
            "(%s, 'sample', 'human', 'sample', 'old', 'name', 'content', now(), now())",
            (task_id,),
        )
        conn.execute(
            "INSERT INTO beeos_intake_request (key_digest, task_id) VALUES "
            "('old', %s)", (task_id,)
        )
        with pytest.raises(psycopg.errors.RaiseException, match="must be empty"), conn.transaction():
            conn.execute(migrations[7])
        conn.execute("DROP SCHEMA retire_intake_block CASCADE")


def test_retire_m1_refuses_unrelated_tables(clean_db):
    """在私有 schema 中模拟旧表不完整或同名异构，确认不误删。"""
    migration = next(m.sql for m in discover_migrations() if m.version == 5)
    with clean_db.transaction() as conn:
        conn.execute("CREATE SCHEMA retire_check")
        conn.execute("SET LOCAL search_path = retire_check")
        conn.execute(migration)
        conn.execute("CREATE TABLE users (id int)")
        with pytest.raises(psycopg.errors.RaiseException, match="Incomplete M1"), conn.transaction():
            conn.execute(migration)
        conn.execute("""
            CREATE TABLE jobs (id int);
            CREATE TABLE credentials (id int);
            CREATE TABLE pollen (id int);
            CREATE TABLE box_manifests (id int);
            CREATE TABLE audit_log (id int);
        """)
        with pytest.raises(psycopg.errors.RaiseException, match="Unexpected M1"), conn.transaction():
            conn.execute(migration)
        assert conn.execute(
            "SELECT count(*) AS n FROM pg_tables WHERE schemaname='retire_check'"
        ).fetchone()["n"] == 6
        conn.execute("DROP SCHEMA retire_check CASCADE")


def test_retire_m1_only_drops_idle_legacy_tables(clean_db):
    migration = next(m.sql for m in discover_migrations() if m.version == 5)
    with clean_db.transaction() as conn:
        conn.execute("""
            CREATE SCHEMA retire_idle;
            SET LOCAL search_path = retire_idle;
            CREATE TABLE beeos_user (username text);
            INSERT INTO beeos_user VALUES ('current');
            CREATE TABLE audit_log (
                id bigserial, ts timestamptz, actor varchar, action varchar,
                resource varchar, payload jsonb, prev_hash varchar, curr_hash varchar);
            CREATE TABLE box_manifests (
                box_id uuid, box_type varchar, version varchar, modules jsonb,
                activated boolean, activated_at timestamptz);
            CREATE TABLE credentials (
                credential_id uuid, name varchar, kind varchar, ciphertext bytea,
                metadata jsonb, created_at timestamptz, updated_at timestamptz,
                rotated_at timestamptz);
            CREATE TABLE jobs (
                job_id uuid PRIMARY KEY, bee_type varchar, status varchar, params jsonb,
                context_id uuid, started_at timestamptz, finished_at timestamptz,
                result jsonb, error jsonb, created_at timestamptz, progress float8,
                current_step varchar);
            CREATE TABLE pollen (
                context_id uuid, job_id uuid REFERENCES jobs ON DELETE SET NULL,
                payload jsonb, expires_at timestamptz, created_at timestamptz);
            CREATE TABLE users (
                user_id uuid, username varchar, email varchar, display_name varchar,
                password_hash varchar, role varchar, is_active boolean,
                created_at timestamptz, last_login_at timestamptz);
            INSERT INTO jobs (job_id, status)
                VALUES ('00000000-0000-0000-0000-000000000001', 'Running');
        """)
        with pytest.raises(psycopg.errors.RaiseException, match="unfinished jobs"), conn.transaction():
            conn.execute(migration)
        conn.execute("UPDATE jobs SET status='Done'")
        conn.execute("CREATE VIEW job_history AS SELECT job_id FROM jobs")
        with pytest.raises(psycopg.errors.DependentObjectsStillExist), conn.transaction():
            conn.execute(migration)
        conn.execute("DROP VIEW job_history")
        conn.execute(migration)
        conn.execute(migration)
        assert conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='retire_idle'"
        ).fetchall() == [{"tablename": "beeos_user"}]
        assert conn.execute("SELECT username FROM beeos_user").fetchone()["username"] == "current"
        conn.execute("DROP SCHEMA retire_idle CASCADE")
