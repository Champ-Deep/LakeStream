-- The cheapest way that reads each site, so the next page starts there.
CREATE TABLE site_routes (
    host       TEXT PRIMARY KEY,
    how        TEXT NOT NULL,              -- 'browser', the name of a stealth engine, or 'closed'
    seen       INTEGER NOT NULL DEFAULT 1, -- pages in a row that needed it
    learned_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
