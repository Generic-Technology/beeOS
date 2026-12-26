-- 007 之后任务幂等键直接保存在 beeos_task。
-- 旧关联表必须为空才允许删除，避免静默丢失历史请求键。
SET LOCAL lock_timeout = '3s';

DO $migration$
DECLARE
    ns text := current_schema();
    rows_in_table bigint;
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = ns AND c.relname = 'beeos_intake_request'
    ) THEN
        RETURN;
    END IF;

    EXECUTE format('SELECT count(*) FROM %I.beeos_intake_request', ns)
        INTO rows_in_table;
    IF rows_in_table <> 0 THEN
        RAISE EXCEPTION
            'beeos_intake_request must be empty before retirement, found % rows',
            rows_in_table;
    END IF;

    EXECUTE format('DROP TABLE %I.beeos_intake_request RESTRICT', ns);
END
$migration$;
