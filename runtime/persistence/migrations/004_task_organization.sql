-- 明确组织和创建人。历史归属由经过核实的管理操作补录，迁移不猜测。
ALTER TABLE beeos_task
    ADD COLUMN organization_id text REFERENCES beeos_organization (organization_id),
    ADD COLUMN creator_type text CHECK (creator_type IN ('user', 'agent', 'system')),
    ADD COLUMN creator_id text,
    DROP CONSTRAINT uq_beeos_task_biz;

-- PostgreSQL 11 下 UNIQUE 不会阻止多条 NULL，旧记录需单独维护唯一性。
CREATE UNIQUE INDEX uq_beeos_task_org_biz
    ON beeos_task (organization_id, biz_source, biz_type, biz_id)
    WHERE organization_id IS NOT NULL;
CREATE UNIQUE INDEX uq_beeos_task_legacy_biz
    ON beeos_task (biz_source, biz_type, biz_id)
    WHERE organization_id IS NULL;
