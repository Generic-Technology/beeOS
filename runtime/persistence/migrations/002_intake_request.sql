-- 同一受理可被多个客户端重试键引用。仅存作用域和键的组合摘要。
-- 没有传入重试键时，由原有的业务唯一键负责去重。
CREATE TABLE beeos_intake_request (
    key_digest text PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES beeos_task(task_id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX ix_beeos_intake_request_task ON beeos_intake_request(task_id);
