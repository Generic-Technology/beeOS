-- 账号与组织表统一归入 identity 命名空间。
-- 表中的数据和外键关系保留，迁移只调整表名及其辅助索引名。
SET LOCAL lock_timeout = '3s';

DO $migration$
BEGIN
    IF to_regclass(current_schema() || '.beeos_identity_organization') IS NOT NULL
       OR to_regclass(current_schema() || '.beeos_identity_user') IS NOT NULL
       OR to_regclass(current_schema() || '.beeos_identity_session') IS NOT NULL
       OR to_regclass(current_schema() || '.beeos_identity_api_key') IS NOT NULL THEN
        RAISE EXCEPTION 'identity tables have already been renamed';
    END IF;

    IF to_regclass(current_schema() || '.beeos_organization') IS NULL
       OR to_regclass(current_schema() || '.beeos_user') IS NULL
       OR to_regclass(current_schema() || '.beeos_session') IS NULL
       OR to_regclass(current_schema() || '.beeos_api_key') IS NULL THEN
        RAISE EXCEPTION 'legacy identity tables are incomplete';
    END IF;

    ALTER TABLE beeos_organization RENAME TO beeos_identity_organization;
    ALTER TABLE beeos_user RENAME TO beeos_identity_user;
    ALTER TABLE beeos_session RENAME TO beeos_identity_session;
    ALTER TABLE beeos_api_key RENAME TO beeos_identity_api_key;

    ALTER INDEX IF EXISTS ix_beeos_user_organization
        RENAME TO ix_beeos_identity_user_organization;
    ALTER INDEX IF EXISTS ix_beeos_session_user
        RENAME TO ix_beeos_identity_session_user;
    ALTER INDEX IF EXISTS ix_beeos_session_expiry
        RENAME TO ix_beeos_identity_session_expiry;
END
$migration$;
