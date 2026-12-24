-- The most each product may spend. A product with no row may spend nothing.
CREATE TABLE spend_caps (
    product     TEXT PRIMARY KEY,
    daily_usd   NUMERIC(12, 6) NOT NULL DEFAULT 0 CHECK (daily_usd >= 0),
    monthly_usd NUMERIC(12, 6) NOT NULL DEFAULT 0 CHECK (monthly_usd >= 0),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by  TEXT NOT NULL
);

-- One row for each paid lookup. It is also the spend ledger: a row counts for
-- charged_usd once that is known, and for reserved_usd until then. Rows stay;
-- only the output, which is personal data, goes after 30 days.
CREATE TABLE lookups (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    product         TEXT NOT NULL,
    key_id          UUID NOT NULL REFERENCES api_keys (id),
    idempotency_key TEXT NOT NULL,
    body_hash       TEXT NOT NULL,
    kind            TEXT NOT NULL,
    input_hash      TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('running', 'pending', 'done', 'failed')),
    problem         TEXT,
    output          JSONB,
    source          TEXT,
    from_cache      BOOLEAN NOT NULL DEFAULT false,
    reserved_usd    NUMERIC(12, 6) NOT NULL CHECK (reserved_usd >= 0),
    charged_usd     NUMERIC(12, 6),
    treg_call_id    TEXT,
    audit_id        UUID REFERENCES audit (id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    fetched_at      TIMESTAMPTZ,
    UNIQUE (key_id, idempotency_key)
);
CREATE INDEX lookups_spend ON lookups (product, created_at);
CREATE INDEX lookups_answers ON lookups (kind, input_hash, fetched_at DESC) WHERE output IS NOT NULL;
CREATE INDEX lookups_to_clear ON lookups (fetched_at) WHERE output IS NOT NULL;
