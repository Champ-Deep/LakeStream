-- One key per calling product. Only the hash of a key is stored.
CREATE TABLE api_keys (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    product      TEXT NOT NULL,
    name         TEXT NOT NULL,
    key_hash     TEXT NOT NULL UNIQUE,
    key_prefix   TEXT NOT NULL,
    scopes       TEXT[] NOT NULL DEFAULT '{}',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at TIMESTAMPTZ,
    expires_at   TIMESTAMPTZ,
    revoked_at   TIMESTAMPTZ
);

-- Answers worth keeping: a readable page or a search with results.
CREATE TABLE cache (
    kind       TEXT NOT NULL CHECK (kind IN ('page', 'search')),
    key_hash   TEXT NOT NULL,
    value      JSONB NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (kind, key_hash)
);
CREATE INDEX cache_expires_at ON cache (expires_at);

-- One row for each change, and for each request a rule refused. Rows are only
-- added. Never put a key, an email address, a phone number or a URL here.
CREATE TABLE audit (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    product        TEXT NOT NULL DEFAULT 'data_layer',
    actor_type     TEXT NOT NULL CHECK (actor_type IN ('person', 'api_key', 'mcp', 'webhook', 'system')),
    actor_id       TEXT NOT NULL,
    key_id         UUID REFERENCES api_keys (id),
    owner_id       TEXT NOT NULL,
    action         TEXT NOT NULL,
    target_type    TEXT NOT NULL,
    target_id      TEXT,
    count          INTEGER NOT NULL DEFAULT 1,
    counts         JSONB,
    outcome        TEXT NOT NULL CHECK (outcome IN ('ok', 'refused', 'failed', 'pending')),
    reason         TEXT,
    changed_fields TEXT[] NOT NULL DEFAULT '{}',
    approved_by    TEXT,
    cost_usd       NUMERIC(12, 6) NOT NULL DEFAULT 0,
    request_id     TEXT
);
CREATE INDEX audit_owner_at ON audit (owner_id, at DESC);
