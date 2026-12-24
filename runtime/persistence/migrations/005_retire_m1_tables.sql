-- 旧 M1 ORM 在建库时创建了六张表。只处理经过确认的整套旧表，
-- 避免误删同名的其他应用表。迁移器负责外层事务和 schema_version。
SET LOCAL lock_timeout = '3s';

DO $migration$
DECLARE
    ns text := current_schema();
    legacy text[] := ARRAY['audit_log','box_manifests','credentials','jobs','pollen','users'];
    found_count integer;
    spec record;
    actual text[];
    in_use boolean;
BEGIN
    SELECT count(*) INTO found_count
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname=ns AND c.relname=ANY(legacy);
    IF found_count = 0 THEN
        RETURN;
    ELSIF found_count <> cardinality(legacy) THEN
        RAISE EXCEPTION 'Incomplete M1 table set in schema %', ns;
    END IF;

    EXECUTE format('LOCK TABLE %1$I.audit_log, %1$I.box_manifests, %1$I.credentials,
        %1$I.jobs, %1$I.pollen, %1$I.users IN ACCESS EXCLUSIVE MODE', ns);
    FOR spec IN SELECT * FROM (VALUES
        ('audit_log', 'id:int8 ts:timestamptz actor:varchar action:varchar resource:varchar payload:jsonb prev_hash:varchar curr_hash:varchar'),
        ('box_manifests', 'box_id:uuid box_type:varchar version:varchar modules:jsonb activated:bool activated_at:timestamptz'),
        ('credentials', 'credential_id:uuid name:varchar kind:varchar ciphertext:bytea metadata:jsonb created_at:timestamptz updated_at:timestamptz rotated_at:timestamptz'),
        ('jobs', 'job_id:uuid bee_type:varchar status:varchar params:jsonb context_id:uuid started_at:timestamptz finished_at:timestamptz result:jsonb error:jsonb created_at:timestamptz progress:float8 current_step:varchar'),
        ('pollen', 'context_id:uuid job_id:uuid payload:jsonb expires_at:timestamptz created_at:timestamptz'),
        ('users', 'user_id:uuid username:varchar email:varchar display_name:varchar password_hash:varchar role:varchar is_active:bool created_at:timestamptz last_login_at:timestamptz')
    ) AS specs(tbl, fields)
    LOOP
        SELECT array_agg(a.attname || ':' || t.typname ORDER BY a.attname) INTO actual
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
        JOIN pg_catalog.pg_type t ON t.oid=a.atttypid
        WHERE n.nspname=ns AND c.relname=spec.tbl AND c.relkind='r'
          AND NOT c.relispartition AND NOT c.relhassubclass
          AND a.attnum>0 AND NOT a.attisdropped;
        IF actual IS DISTINCT FROM ARRAY(
            SELECT field FROM unnest(string_to_array(spec.fields,' ')) field ORDER BY split_part(field,':',1)::name
        ) THEN
            RAISE EXCEPTION 'Unexpected M1 table structure: %.%', ns, spec.tbl;
        END IF;
    END LOOP;

    EXECUTE format('SELECT EXISTS (SELECT FROM %1$I.users)
        OR EXISTS (SELECT FROM %1$I.credentials)
        OR EXISTS (SELECT FROM %1$I.box_manifests)
        OR EXISTS (SELECT FROM %1$I.jobs WHERE status IS DISTINCT FROM ''Done'')', ns) INTO in_use;
    IF in_use THEN
        RAISE EXCEPTION 'M1 contains users, credentials, manifests or unfinished jobs';
    END IF;

    -- pollen 依赖 jobs。若有其他对象依赖这些旧表，整个事务回滚。
    EXECUTE format('DROP TABLE %1$I.pollen, %1$I.jobs, %1$I.audit_log,
        %1$I.box_manifests, %1$I.credentials, %1$I.users RESTRICT', ns);
END
$migration$;
