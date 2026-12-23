-- NaN passes a plain ">= 0" in Postgres, so it is named.
ALTER TABLE spend_caps ADD CHECK (daily_usd <> 'NaN' AND monthly_usd <> 'NaN');
ALTER TABLE lookups ADD CHECK (charged_usd >= 0 AND charged_usd <> 'NaN');
CREATE INDEX lookups_held ON lookups (product) WHERE charged_usd IS NULL;

-- A hash of one answer to one question, so a wrong person or phone number is
-- recognised when a provider sells it again.
ALTER TABLE record_reports ADD COLUMN answer_hash TEXT;
CREATE INDEX record_reports_answer ON record_reports (answer_hash) WHERE answer_hash IS NOT NULL;
