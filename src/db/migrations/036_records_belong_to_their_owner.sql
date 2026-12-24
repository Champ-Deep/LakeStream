-- One record per page and owner. The old key was the page alone, so the same
-- page saved by two people shared one row.
--
-- owner_id is the user who saved the record, or the organisation when no user
-- did. It has no foreign key on purpose: user_id becomes NULL when a user is
-- removed, and two such rows must not collide.
ALTER TABLE scraped_data ADD COLUMN IF NOT EXISTS owner_id UUID;
UPDATE scraped_data SET owner_id = COALESCE(user_id, org_id) WHERE owner_id IS NULL;
ALTER TABLE scraped_data ALTER COLUMN owner_id SET NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_scraped_data_owner_key
    ON scraped_data (org_id, owner_id, domain, url, data_type, record_key)
    WHERE url IS NOT NULL;
DROP INDEX IF EXISTS idx_scraped_data_dedup_key;

-- A person can stop a job, which was never among the allowed values.
ALTER TABLE scrape_jobs DROP CONSTRAINT IF EXISTS scrape_jobs_status_check;
ALTER TABLE scrape_jobs ADD CONSTRAINT scrape_jobs_status_check
    CHECK (status IN ('pending', 'running', 'completed', 'failed', 'cancelled'));

-- Each organisation has its own schedule for a site.
ALTER TABLE tracked_domains DROP CONSTRAINT IF EXISTS tracked_domains_pkey;
ALTER TABLE tracked_domains ADD PRIMARY KEY (org_id, domain);

-- Who asked for a schedule or a search, so that its jobs belong to that person.
ALTER TABLE tracked_domains
    ADD COLUMN IF NOT EXISTS user_id UUID REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE tracked_searches
    ADD COLUMN IF NOT EXISTS user_id UUID REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE discovery_jobs
    ADD COLUMN IF NOT EXISTS user_id UUID REFERENCES users(id) ON DELETE SET NULL;
