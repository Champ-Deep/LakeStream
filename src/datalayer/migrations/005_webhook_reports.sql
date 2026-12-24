-- A report that came as a signed webhook has no API key. Its idempotency key is the
-- event's id.
ALTER TABLE record_reports ALTER COLUMN key_id DROP NOT NULL;
CREATE UNIQUE INDEX record_reports_event ON record_reports (product, idempotency_key)
    WHERE key_id IS NULL;
