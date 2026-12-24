-- Schedules and saved searches from before 036 name no person, so what they find
-- shows on nobody's pages. A schedule goes to the person of its organisation who
-- last scraped the site, or else to the organisation's only active person. Where
-- several people could be meant, it stays open until one of them adds it again.
UPDATE tracked_domains t
SET user_id = (
    SELECT j.user_id FROM scrape_jobs j
    JOIN users u ON u.id = j.user_id AND u.org_id = t.org_id AND u.is_active
    WHERE j.org_id = t.org_id AND j.domain = t.domain
    ORDER BY j.created_at DESC LIMIT 1)
WHERE t.user_id IS NULL;

UPDATE tracked_domains t
SET user_id = (SELECT u.id FROM users u WHERE u.org_id = t.org_id AND u.is_active)
WHERE t.user_id IS NULL
  AND (SELECT count(*) FROM users u WHERE u.org_id = t.org_id AND u.is_active) = 1;

UPDATE tracked_searches t
SET user_id = (SELECT u.id FROM users u WHERE u.org_id = t.org_id AND u.is_active)
WHERE t.user_id IS NULL
  AND (SELECT count(*) FROM users u WHERE u.org_id = t.org_id AND u.is_active) = 1;
