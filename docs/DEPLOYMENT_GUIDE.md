# LakeStream Production Deployment Guide

## Prerequisites

- PostgreSQL 16+ database
- Redis 7+ instance
- Python 3.12+ runtime (or Docker)
- `JWT_SECRET` generated: `openssl rand -hex 32`

## Quick Deploy (Railway)

Railway builds the repo from the `Dockerfile` (which installs Chromium for
Playwright). The previous `nixpacks.toml` was removed because it skipped
the `playwright install chromium` step, so every Playwright fetch failed
on Railway. Connect the repo and set env vars:

```bash
# Required env vars
JWT_SECRET=<your-generated-secret>
DATABASE_URL=<your-postgres-url>
REDIS_URL=<your-redis-url>
BASE_URL=https://<your-domain>
TRUSTED_PROXY_HOPS=1

# Optional (proxy services)
BRIGHTDATA_PROXY_URL=<if-available>
SMARTPROXY_URL=<if-available>
CUSTOM_PROXY_URL=<if-available>
```

Both `web` and `worker` processes are defined in `Procfile`.

### Behind a proxy

Set `TRUSTED_PROXY_HOPS` to the number of proxies in front of the app: 1 when the
host's own edge is the only one, 2 with Cloudflare in front of that. At 0 behind a
proxy, all visitors count as one address, so 30 wrong passwords from anybody stop
sign-in for everybody for 15 minutes. Do not set it higher than the real number:
the limits would then count an address that the visitor can make up.

Start the server with `--no-proxy-headers`, as the start scripts do, so that only this
setting decides. With `BASE_URL` on `https://`, cookies are sent over HTTPS only.

## Docker Deploy

```bash
# Build
docker build -t lakestream .

# Run (migrations auto-run via start.sh)
docker run -p 3000:3000 \
  -e JWT_SECRET=<secret> \
  -e DATABASE_URL=<postgres-url> \
  -e REDIS_URL=<redis-url> \
  -e BASE_URL=https://<your-domain> \
  -e TRUSTED_PROXY_HOPS=<number of proxies in front, see above> \
  lakestream
```

## Manual Deploy

```bash
# 1. Install
pip install -e .
playwright install chromium

# 2. Set environment
cp .env.example .env
# Edit .env with your values (JWT_SECRET is required)

# 3. Run migrations
python -m src.db.migrate

# 4. Start API (terminal 1)
uvicorn src.server:app --no-proxy-headers --host 0.0.0.0 --port 3000

# 5. Start worker (terminal 2)
arq src.queue.worker.WorkerSettings
```

## Post-Deploy Validation

```bash
# 1. Health check
curl https://your-domain/api/ping

# 2. Run QA validation (from dev machine)
PYTHONPATH=. python scripts/qa_production_validation.py

# 3. Test a scrape
curl -X POST https://your-domain/api/scrape/execute \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"domain": "blog.hubspot.com", "data_types": ["blog_url", "article"], "max_pages": 5}'

# 4. Check job status
curl https://your-domain/api/scrape/status/<job_id>
```

## Monitoring

```sql
-- Scrape success rate (last 24h)
SELECT strategy_used, COUNT(*) as total,
  SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as completed,
  AVG(cost_usd) as avg_cost
FROM scrape_jobs
WHERE created_at > NOW() - INTERVAL '24 hours'
GROUP BY strategy_used;

-- Error rate
SELECT status, COUNT(*) FROM scrape_jobs
WHERE created_at > NOW() - INTERVAL '24 hours'
GROUP BY status;
```

## Architecture

```
Tier 1: BASIC_HTTP    ($0.0001/req) → httpx, server-rendered HTML
Tier 2: PLAYWRIGHT    ($0.003/req)  → Playwright + session persistence
Tier 3: PLAYWRIGHT_PROXY ($0.0035/req) → Playwright + proxy + session

Escalation: blocked/403/429 → next tier automatically
Session: Redis-backed cookies, 1-hour TTL, 5x speed on reuse
Rate limits: LinkedIn 5s, HubSpot 2s, WordPress 1.5s, default 1s
```

## Known Limitations

- LinkedIn Sales Navigator requires rotating residential proxies for scale (not included)
- Single proxy per request (no rotation pool)
- CAPTCHA solving not implemented (escalates to proxy instead)
- Cloudflare-protected sites may require Tier 3 with good proxy
