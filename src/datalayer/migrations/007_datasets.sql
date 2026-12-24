-- A task for many pages, and what came back. Rows and pages go 30 days after the
-- dataset ended; the dataset itself stays, as status 'expired'.
CREATE TABLE datasets (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    product          TEXT NOT NULL,
    key_id           UUID NOT NULL REFERENCES api_keys (id),
    idempotency_key  TEXT NOT NULL,
    body_hash        TEXT NOT NULL,
    name             TEXT NOT NULL,
    task             TEXT NOT NULL,
    columns          JSONB NOT NULL,             -- [{"name": ..., "description": ...}]
    searches         TEXT[] NOT NULL,
    one_row_per_page BOOLEAN NOT NULL,
    follow_pages     BOOLEAN NOT NULL,
    max_pages        INTEGER NOT NULL,
    max_rows         INTEGER NOT NULL,
    status           TEXT NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled', 'expired')),
    problem          TEXT,
    limit_reached    TEXT CHECK (limit_reached IN ('pages', 'rows', 'time')),
    searched         BOOLEAN NOT NULL DEFAULT false,
    attempts         INTEGER NOT NULL DEFAULT 0,
    lease_until      TIMESTAMPTZ,                -- a run that stops renewing it is picked up again
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at       TIMESTAMPTZ,
    finished_at      TIMESTAMPTZ,
    UNIQUE (key_id, idempotency_key)
);
CREATE INDEX datasets_product ON datasets (product, created_at DESC, id DESC);
CREATE INDEX datasets_open ON datasets (created_at) WHERE status IN ('queued', 'running');

CREATE TABLE dataset_pages (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id UUID NOT NULL REFERENCES datasets (id),
    url        TEXT NOT NULL,
    url_hash   TEXT NOT NULL,
    found_by   TEXT NOT NULL CHECK (found_by IN ('given', 'search', 'next_page')),
    status     TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'read', 'failed')),
    problem    TEXT,
    source     TEXT,
    rows       INTEGER NOT NULL DEFAULT 0,
    read_at    TIMESTAMPTZ,
    UNIQUE (dataset_id, url_hash)
);

CREATE TABLE dataset_rows (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id UUID NOT NULL REFERENCES datasets (id),
    page_id    BIGINT NOT NULL REFERENCES dataset_pages (id),
    cells      JSONB NOT NULL,                   -- {column: {"value": ..., "quote": ...} or null}
    found_in   TEXT NOT NULL,
    row_hash   TEXT NOT NULL,
    UNIQUE (dataset_id, row_hash)
);
CREATE INDEX dataset_rows_order ON dataset_rows (dataset_id, id);
CREATE INDEX dataset_rows_page ON dataset_rows (page_id);  -- or taking pages away takes hours
