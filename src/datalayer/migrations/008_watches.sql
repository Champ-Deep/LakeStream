-- A dataset that is read again every day, week or month, and what was new, changed or gone.
ALTER TABLE datasets ADD COLUMN watch_of UUID REFERENCES datasets (id);  -- a later reading
CREATE INDEX datasets_watch_of ON datasets (watch_of) WHERE watch_of IS NOT NULL;

CREATE TABLE watches (
    dataset_id  UUID PRIMARY KEY REFERENCES datasets (id),
    every       TEXT NOT NULL CHECK (every IN ('day', 'week', 'month')),
    status      TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'stopped')),
    problem     TEXT,                       -- why it stopped by itself
    urls        TEXT[] NOT NULL,            -- the pages that gave rows, read again each time
    key_columns TEXT[] NOT NULL,            -- what tells one row from another
    open_ends   TEXT[] NOT NULL,            -- sites that the last check did not read to the end
    run_id      UUID REFERENCES datasets (id),  -- the check that is under way
    failures    INTEGER NOT NULL DEFAULT 0,     -- in a row
    next_at     TIMESTAMPTZ NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    stopped_at  TIMESTAMPTZ
);
CREATE INDEX watches_active ON watches (next_at) WHERE status = 'active';

-- The rows as last seen. A dataset's own rows go after 30 days, and these stay.
CREATE TABLE watch_rows (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id UUID NOT NULL REFERENCES watches (dataset_id),
    cells      JSONB NOT NULL,
    found_in   TEXT NOT NULL,
    source_url TEXT NOT NULL,
    position   INTEGER NOT NULL,
    missed     INTEGER NOT NULL DEFAULT 0,  -- checks in a row that should have shown it
    first_at   TIMESTAMPTZ NOT NULL,
    seen_at    TIMESTAMPTZ NOT NULL,
    gone_at    TIMESTAMPTZ
);
CREATE INDEX watch_rows_order ON watch_rows (dataset_id, position, id);

CREATE TABLE watch_checks (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id  UUID NOT NULL REFERENCES watches (dataset_id),
    run_id      UUID NOT NULL UNIQUE REFERENCES datasets (id),
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    problem     TEXT,                       -- nothing could be compared
    rows        INTEGER NOT NULL DEFAULT 0,
    added       INTEGER NOT NULL DEFAULT 0,
    changed     INTEGER NOT NULL DEFAULT 0,
    gone        INTEGER NOT NULL DEFAULT 0,
    unconfirmed INTEGER NOT NULL DEFAULT 0  -- rows not seen this time that may still be there
);
CREATE INDEX watch_checks_order ON watch_checks (dataset_id, id);

CREATE TABLE watch_changes (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_id UUID NOT NULL REFERENCES watches (dataset_id),
    kind       TEXT NOT NULL CHECK (kind IN ('added', 'changed', 'gone')),
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    columns    TEXT[] NOT NULL DEFAULT '{}',  -- the ones that changed
    before     JSONB,
    after      JSONB,
    source_url TEXT NOT NULL
);
CREATE INDEX watch_changes_order ON watch_changes (dataset_id, id);
