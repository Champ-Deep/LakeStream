# LakeStream Deployment Guide

## Local Testing

### Prerequisites
- Docker Desktop running
- Python 3.12+ installed
- OpenSSL for generating JWT secret

### Quick Start

1. **Run the automated test script:**
   ```bash
   ./scripts/test_local_full.sh
   ```

2. **Manual steps (alternative):**
   ```bash
   # 1. Start Docker services
   make docker-up

   # 2. Set up environment
   cp .env.example .env
   # Edit .env and set JWT_SECRET (run: openssl rand -hex 32)

   # 3. Run migrations
   make migrate

   # 4. Install Playwright browsers
   playwright install chromium

   # 5. Start API server (terminal 1)
   make dev

   # 6. Start worker (terminal 2)
   make worker
   ```

3. **Test the features:**
   - Open http://localhost:8000
   - Should redirect to `/login` (auth protection working ✅)
   - Sign in as the first admin (`ADMIN_PASSWORD` must be set when migrations run)
   - Test Quick Scrape with a URL (e.g., https://blog.hubspot.com)
   - Select tier: `headless` (Playwright)
   - Click "Scrape"
   - Job should show RUNNING → COMPLETED (with data) or FAILED (if no data)

### Test Cases

**Test 1: New Account**
- Sign in as an admin and open `/users`
- Create an account with valid details
- Check database: `SELECT * FROM users;` should show the new user

**Test 2: Login Flow**
- Logout (click logout button)
- Visit `/login`
- Enter the email and password of the new account
- Should redirect to dashboard with user data

**Test 3: False Success Fix**
- Scrape an invalid domain: `https://nonexistent-domain-12345.com`
- Job should show **FAILED** (not COMPLETED)
- Error message: "No data extracted from domain (empty site or blocked)"

**Test 4: Playwright Networkidle**
- Scrape a JS-heavy site: `https://blog.hubspot.com`
- Select tier: `headless`
- Job should extract content (pages_scraped > 0, data_count > 0)
- Check logs for: `playwright_networkidle_complete`

**Test 5: Strategy Display**
- Check job detail page: `/jobs/{job_id}`
- Strategy should show: "Playwright" (not "headless_browser")
- Legacy jobs should show: "Playwright (legacy)"

---

## Railway Deployment

### Prerequisites
- Railway CLI installed: `npm i -g @railway/cli`
- Railway account connected: `railway login`
- Railway project initialized: `railway init`

### Environment Variables

Set these in Railway dashboard or via CLI:

**Required:**
```bash
railway variables set JWT_SECRET=$(openssl rand -hex 32)
railway variables set DATABASE_URL=<postgres_url_from_railway>
railway variables set REDIS_URL=<redis_url_from_railway>
railway variables set ADMIN_PASSWORD=<password_of_the_first_admin>
railway variables set BASE_URL=https://<your-app>.railway.app
railway variables set TRUSTED_PROXY_HOPS=1
```

Set `TRUSTED_PROXY_HOPS` to the number of proxies in front of the app: 1 when the
host's own edge is the only one, 2 with Cloudflare in front of that. At 0 behind a
proxy, all visitors count as one address, so 30 wrong passwords from anybody stop
sign-in for everybody for 15 minutes. Do not set it higher than the real number:
the limits would then count an address that the visitor can make up.

**Optional (Proxies):**
```bash
railway variables set BRIGHTDATA_PROXY_URL=<your_brightdata_url>
railway variables set SMARTPROXY_URL=<your_smartproxy_url>
```

**Optional (LakeCurrent):**
```bash
railway variables set LAKECURRENT_BASE_URL=<lakecurrent_backend_url>
railway variables set LAKECURRENT_ENABLED=true
```

### Deployment Steps

1. **Commit all changes:**
   ```bash
   git add .
   git commit -m "feat: production-ready with auth flow + false success fix + Playwright networkidle"
   ```

2. **Deploy to Railway:**
   ```bash
   # If using Railway CLI
   railway up

   # Or push to GitHub (if connected to Railway)
   git push origin main
   ```

3. **Set up services:**
   - Railway will detect `Procfile` and create 2 services:
     - **web**: API server (uvicorn)
     - **worker**: arq worker
   - Make sure both services are enabled

4. **Add Postgres + Redis:**
   - In Railway dashboard, add:
     - PostgreSQL (Railway Postgres)
     - Redis (Railway Redis)
   - Railway will auto-set `DATABASE_URL` and `REDIS_URL`

5. **Run migrations (one-time):**
   ```bash
   # In Railway web service console, or via CLI:
   railway run python -m src.db.migrate
   ```
   The server also does this at each start. When a database change fails, or the database does
   not answer for a minute, the server stops and its log names the change or the reason.

6. **Verify deployment:**
   - Open your Railway domain: `https://<your-app>.railway.app`
   - Should redirect to `/login`
   - Test signing in as the first admin
   - Test scraping with a real URL

### Service Configuration

**Web Service (API):**
- **Start Command**: `uvicorn src.server:app --no-proxy-headers --host 0.0.0.0 --port $PORT`
- **Health Check**: `/api/ping`
- **Replicas**: 1 (scale up as needed)

**Worker Service:**
- **Start Command**: `arq src.queue.worker.WorkerSettings`
- **Health Check**: None (arq workers don't expose HTTP)
- **Replicas**: 1-3 (scale based on job volume)

### Post-Deployment Checks

1. **Health Check:**
   ```bash
   curl https://<your-app>.railway.app/api/ping
   # Should return: {"status":"ok"}
   ```

2. **Create Test Account:**
   - Sign in as the first admin and open `https://<your-app>.railway.app/users`
   - Create an account and sign in with it

3. **Test Scraping:**
   - Submit a scrape job via Quick Scrape
   - Check job status updates from PENDING → RUNNING → COMPLETED/FAILED
   - Verify data appears in database

4. **Check Logs:**
   ```bash
   # Railway CLI
   railway logs --service web
   railway logs --service worker
   ```

5. **Monitor Worker:**
   - Check worker logs for job processing
   - Should see: `job_started`, `playwright_networkidle_complete`, `job_completed`

### Troubleshooting

**Issue: Jobs stuck in PENDING**
- Check worker logs: `railway logs --service worker`
- Verify Redis connection: `REDIS_URL` is set correctly
- Restart worker service

**Issue: Playwright crashes**
- Check logs for: `playwright._impl._api_types.Error`
- **First check shared memory, not RAM.** Chromium writes shared-memory
  segments to `/dev/shm`, which Docker defaults to 64MB. That is too small for
  more than a page or two and kills the renderer with an error that looks
  exactly like OOM. `docker-compose.yml` now sets `shm_size: "2gb"` — on
  Railway or any other host that doesn't read compose, verify in-container
  with `df -h /dev/shm` and raise it there.
  (Avoid the common `--disable-dev-shm-usage` workaround: it moves those
  writes to disk-backed `/tmp` and trades the crash for slow page loads.)
- **Then memory.** 1GB is not enough for concurrent browser work: budget
  ~300-500MB per concurrently open page, i.e. roughly 2-3 pages per GB.
  A 1GB worker supports a concurrency of about 2; 4GB supports about 8.
  In Railway, increase the worker service memory limit accordingly.

**Issue: False success (COMPLETED with 0 data)**
- This should be fixed! Check code version deployed
- Verify `src/queue/jobs.py` has the validation logic (lines 143-183)

**Issue: Login redirects to /login infinitely**
- Check `JWT_SECRET` is set in Railway
- Verify cookie domain settings (should work automatically)

---

## Rollback Plan

If deployment fails:

1. **Revert code:**
   ```bash
   git revert HEAD
   git push origin main
   ```

2. **Or rollback in Railway:**
   - Railway dashboard → Deployments → Select previous version → Redeploy

---

## Success Metrics

After deployment, verify:
- ✅ An admin can create an account
- ✅ Login flow authenticates and redirects to dashboard
- ✅ Jobs with 0 data show FAILED (not COMPLETED)
- ✅ Playwright scraping extracts content from JS-heavy sites
- ✅ Strategy display shows "Playwright" (not "headless_browser")
- ✅ Worker processes jobs without getting stuck

---

## Monitoring

**Key Metrics to Track:**
- Job success rate: `SELECT COUNT(*) FROM scrape_jobs WHERE status = 'completed';`
- False success rate: Should be 0% (COMPLETED with pages_scraped = 0)
- Worker health: Check arq logs every hour
- Playwright crashes: Monitor worker logs for errors

**Alerts to Set Up:**
- Worker offline for >5 minutes
- Job failure rate >20%
- Postgres connection errors
- Redis connection errors

---

## Next Steps

After successful deployment:
1. Set up monitoring (Railway Metrics or external APM)
2. Configure email notifications (ChampMail integration)
3. Add proxy services (Bright Data, Smartproxy)
4. Test with production data
5. Invite team members to create accounts

## Updating the packages

`requirements.txt` holds the exact version of every package, so two installs are the same. It is
made from `pyproject.toml`. To take newer versions:

```bash
uv pip compile pyproject.toml --universal --python-version 3.12 --upgrade -o requirements.txt
uvx pip-audit -r requirements.txt --no-deps --disable-pip   # known security holes
pip install -r requirements.txt && pytest
```

`pyproject.toml` says why a package is held at an older version. When a package is new in the
list or jumps to a new major version, look at its licence too: some change it between versions.
