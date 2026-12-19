-- 001_runtime_persistence.sql
-- 五张持久化表 + 约束（docs/runtime-persistence-model.md §3，第一阶段）
-- 只用 PostgreSQL 11 支持的语法：uuid / jsonb / timestamptz / bigserial / 部分唯一索引。

CREATE TABLE beeos_task (
    task_id uuid PRIMARY KEY,
    task_type text NOT NULL,
    biz_source text NOT NULL,
    biz_type text NOT NULL,
    biz_id text NOT NULL,
    task_name text NOT NULL,
    task_content text NOT NULL,
    task_status text NOT NULL DEFAULT 'created',
    version integer NOT NULL DEFAULT 0,
    task_ext_json jsonb,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    finished_at timestamptz,
    is_deleted boolean NOT NULL DEFAULT false,
    CONSTRAINT uq_beeos_task_biz UNIQUE (biz_source, biz_type, biz_id),
    CONSTRAINT ck_beeos_task_biz_source CHECK (biz_source IN ('human', 'agent', 'system')),
    CONSTRAINT ck_beeos_task_status CHECK (task_status IN (
        'created',
        'decomposed',
        'fulfillment_in_progress',
        'fulfillment_paused',
        'fulfillment_completed',
        'fulfillment_failed',
        'evaluation_in_progress',
        'evaluation_completed',
        'evaluation_failed',
        'completed',
        'cancelled'
    )),
    CONSTRAINT ck_beeos_task_finished CHECK (
        (task_status IN ('completed', 'cancelled')) = (finished_at IS NOT NULL)
    ),
    CONSTRAINT ck_beeos_task_version CHECK (version >= 0)
);

CREATE TABLE beeos_task_item (
    task_item_id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES beeos_task (task_id),
    item_key text NOT NULL,
    item_type text NOT NULL,
    item_name text NOT NULL,
    item_desc text,
    pre_item uuid[] NOT NULL DEFAULT '{}'::uuid[],
    beebox_id text NOT NULL,
    input jsonb,
    expected_result jsonb,
    item_status text NOT NULL DEFAULT 'pending',
    version integer NOT NULL DEFAULT 0,
    item_ext_json jsonb,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    finished_at timestamptz,
    is_deleted boolean NOT NULL DEFAULT false,
    CONSTRAINT uq_beeos_task_item_key UNIQUE (task_id, item_key),
    CONSTRAINT uq_beeos_task_item_id_task UNIQUE (task_item_id, task_id),
    CONSTRAINT ck_beeos_task_item_status CHECK (item_status IN (
        'completed', 'pending', 'in_progress', 'waiting_external', 'failed'
    )),
    CONSTRAINT ck_beeos_task_item_finished CHECK (
        (item_status = 'completed') = (finished_at IS NOT NULL)
    ),
    CONSTRAINT ck_beeos_task_item_version CHECK (version >= 0)
);

CREATE INDEX ix_beeos_task_item_task ON beeos_task_item (task_id);

CREATE TABLE beeos_task_fulfillment_order (
    order_id uuid PRIMARY KEY,
    task_item_id uuid NOT NULL,
    task_id uuid NOT NULL,
    beebox_id text NOT NULL,
    beebox_version integer NOT NULL,
    beeline_id text NOT NULL,
    beeline_version integer NOT NULL,
    order_status text NOT NULL DEFAULT 'pending',
    version integer NOT NULL DEFAULT 0,
    order_ext_json jsonb,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    started_at timestamptz,
    finished_at timestamptz,
    is_deleted boolean NOT NULL DEFAULT false,
    CONSTRAINT fk_beeos_order_item FOREIGN KEY (task_item_id, task_id)
        REFERENCES beeos_task_item (task_item_id, task_id),
    CONSTRAINT ck_beeos_order_status CHECK (order_status IN (
        'pending', 'running', 'waiting_external', 'completed', 'rejected', 'failed', 'cancelled'
    )),
    CONSTRAINT ck_beeos_order_finished CHECK (
        (order_status IN ('completed', 'rejected', 'failed', 'cancelled')) = (finished_at IS NOT NULL)
    ),
    CONSTRAINT ck_beeos_order_version CHECK (version >= 0)
);

CREATE UNIQUE INDEX uq_beeos_order_active_item
    ON beeos_task_fulfillment_order (task_item_id)
    WHERE order_status IN ('pending', 'running', 'waiting_external') AND is_deleted = false;

CREATE INDEX ix_beeos_order_status
    ON beeos_task_fulfillment_order (order_status)
    WHERE is_deleted = false;

CREATE INDEX ix_beeos_order_task ON beeos_task_fulfillment_order (task_id);

CREATE TABLE beeos_task_fulfillment_order_process_record (
    seq bigserial NOT NULL,
    process_record_id uuid PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES beeos_task_fulfillment_order (order_id),
    op_id text NOT NULL,
    retry_count integer NOT NULL,
    op_status text NOT NULL,
    input jsonb,
    expected_result jsonb,
    error_code text,
    error_msg text,
    started_at timestamptz NOT NULL,
    finished_at timestamptz,
    process_ext_json jsonb,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    is_deleted boolean NOT NULL DEFAULT false,
    CONSTRAINT uq_beeos_process_attempt UNIQUE (order_id, op_id, retry_count),
    CONSTRAINT uq_beeos_process_order_record UNIQUE (order_id, process_record_id),
    CONSTRAINT ck_beeos_process_status CHECK (op_status IN (
        'running', 'succeeded', 'failed', 'skipped', 'waiting', 'rejected', 'cancelled'
    )),
    CONSTRAINT ck_beeos_process_finished CHECK (
        (op_status = 'running') = (finished_at IS NULL)
    ),
    CONSTRAINT ck_beeos_process_retry CHECK (retry_count >= 0),
    CONSTRAINT ck_beeos_process_seq UNIQUE (seq)
);

CREATE INDEX ix_beeos_process_order
    ON beeos_task_fulfillment_order_process_record (order_id, seq);

CREATE TABLE beeos_task_fulfillment_order_result_record (
    seq bigserial NOT NULL,
    result_record_id uuid PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES beeos_task_fulfillment_order (order_id),
    process_record_id uuid NOT NULL,
    result_type text NOT NULL,
    result_key text NOT NULL,
    result_content jsonb NOT NULL,
    result_ext_json jsonb,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    is_deleted boolean NOT NULL DEFAULT false,
    CONSTRAINT uq_beeos_result_process_key UNIQUE (process_record_id, result_key),
    CONSTRAINT fk_beeos_result_process FOREIGN KEY (order_id, process_record_id)
        REFERENCES beeos_task_fulfillment_order_process_record (order_id, process_record_id),
    CONSTRAINT ck_beeos_result_type CHECK (result_type IN ('artifact', 'external_change')),
    CONSTRAINT ck_beeos_result_seq UNIQUE (seq)
);

CREATE INDEX ix_beeos_result_order
    ON beeos_task_fulfillment_order_result_record (order_id, seq);
