-- 任务保留首个显式幂等键的作用域摘要。其他重试键仍由原关联表保存。
SET LOCAL lock_timeout = '3s';

ALTER TABLE beeos_task ADD COLUMN idempotency_key text;

UPDATE beeos_task AS t
SET idempotency_key = first_key.key_digest
FROM (
    SELECT DISTINCT ON (task_id) task_id, key_digest
    FROM beeos_intake_request
    ORDER BY task_id, created_at, key_digest
) AS first_key
WHERE t.task_id = first_key.task_id;

CREATE UNIQUE INDEX uq_beeos_task_idempotency_key
    ON beeos_task (idempotency_key)
    WHERE idempotency_key IS NOT NULL;
