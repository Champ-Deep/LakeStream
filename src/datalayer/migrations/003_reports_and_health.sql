-- found stays true after the output is erased. address_uid is the contract's id
-- for the email address an answer vouches for. A flagged answer is never given again.
ALTER TABLE lookups
    ADD COLUMN found       BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN address_uid TEXT,
    ADD COLUMN flagged     TEXT CHECK (flagged IN ('hard_bounce', 'wrong_person')),
    ADD COLUMN flagged_at  TIMESTAMPTZ;
UPDATE lookups SET found = output IS NOT NULL;
CREATE INDEX lookups_address ON lookups (address_uid) WHERE address_uid IS NOT NULL;
CREATE INDEX lookups_source ON lookups (source, created_at) WHERE NOT from_cache;

-- Reports of a bounce or a wrong person. The address itself is never stored.
CREATE TABLE record_reports (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    product         TEXT NOT NULL,
    key_id          UUID NOT NULL REFERENCES api_keys (id),
    idempotency_key TEXT NOT NULL,
    body_hash       TEXT NOT NULL,
    problem         TEXT NOT NULL CHECK (problem IN ('hard_bounce', 'wrong_person')),
    lookup_id       UUID REFERENCES lookups (id),
    address_uid     TEXT,
    lookups_flagged INTEGER NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (key_id, idempotency_key)
);
CREATE INDEX record_reports_address ON record_reports (address_uid) WHERE address_uid IS NOT NULL;

-- Page reads and searches for each source and UTC day. Lookups count from their own table.
CREATE TABLE source_days (
    type   TEXT NOT NULL CHECK (type IN ('page', 'search')),
    name   TEXT NOT NULL,
    day    DATE NOT NULL,
    calls  INTEGER NOT NULL,
    usable INTEGER NOT NULL,
    PRIMARY KEY (type, name, day)
);
