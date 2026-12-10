-- One page can hold several records of one type: two people on a team page,
-- three plans on a pricing page. The old unique index on (domain, url,
-- data_type) let each new record overwrite the last, so only one survived.
-- record_key tells them apart (a person's name or email, a plan's name).
-- Records that are one-per-page keep record_key = '' and dedupe as before.
ALTER TABLE scraped_data
    ADD COLUMN IF NOT EXISTS record_key TEXT NOT NULL DEFAULT '';

DROP INDEX IF EXISTS idx_scraped_data_dedup;

CREATE UNIQUE INDEX IF NOT EXISTS idx_scraped_data_dedup_key
    ON scraped_data (domain, url, data_type, record_key)
    WHERE url IS NOT NULL;
