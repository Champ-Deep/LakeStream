# LakeStream adapter on Cloudflare

LakeStream is Python with a headless browser, so it cannot run as a Python
Worker (Pyodide has no Chromium, curl_cffi or Playwright). It runs as a
**Cloudflare Container** behind a small **Worker**:

```
ChampSet  ->  Worker (cloudflare/src/index.ts)  ->  Container (Dockerfile.adapter)
              checks X-API-Key                      uvicorn src.adapter.app:app :8080
              picks 1 of INSTANCE_COUNT             no database, no Redis
```

Files: `wrangler.jsonc` (repo root), `cloudflare/src/index.ts`,
`cloudflare/package.json`, `Dockerfile.adapter`.

## What it needs

- A Cloudflare account on the **Workers Paid** plan (Containers are not on the
  free plan). Included each month: 25 GiB-hours of memory, 375 vCPU-minutes,
  200 GB-hours of disk; usage past that is billed per second while a
  container runs. Containers sleep after 10 idle minutes, so idle costs nothing.
- Docker running on the machine that deploys (Wrangler builds the image).
- Instance size: `standard-1` (1/2 vCPU, 4 GiB, 8 GB disk), enough for one
  Chromium. Change `INSTANCE_TYPE` in `wrangler.jsonc` to resize.

## Deploy steps (not run; for you or CI)

```bash
cd LakeStream            # release/v2 checkout
npm --prefix cloudflare install
npx --prefix cloudflare wrangler login

# Secrets live in Cloudflare, never in the repo.
openssl rand -hex 24 | npx --prefix cloudflare wrangler secret put ADAPTER_API_TOKEN
# optional, for the proxy tier:
npx --prefix cloudflare wrangler secret put BRIGHTDATA_PROXY_URL

npx --prefix cloudflare wrangler deploy
```

Then check it (replace the host with the one Wrangler prints):

```bash
curl -s https://lakestream-adapter.<subdomain>.workers.dev/health
curl -s -X POST https://lakestream-adapter.<subdomain>.workers.dev/rows \
  -H "X-API-Key: <token>" -H 'content-type: application/json' \
  -d '{"domain":"<a live site>","template":"wordpress","max_pages":10}'
```

The first call after idle starts a container; allow up to a minute.

## Wire ChampSet to it

In ChampSet's environment, wherever ChampSet runs:

```
LAKESTREAM_FETCH_URL=https://lakestream-adapter.<subdomain>.workers.dev/fetch
LAKESTREAM_API_KEY=<the ADAPTER_API_TOKEN value>
```

ChampSet needs the one-line header change in `docs/CHAMPSET_ADAPTER.md`
before it sends the key. If ChampSet itself moves to Cloudflare Workers, a
service binding can replace the public URL later.

## What was checked before this was written

- `wrangler deploy --dry-run` parsed `wrangler.jsonc` and stopped at the
  Docker build (no Docker daemon in the audit sandbox).
- `tsc` type-checks `cloudflare/src/index.ts` against `@cloudflare/workers-types`
  (also a CI job).
- The adapter service ran locally with the database and Redis pointed at
  closed ports and returned rows (see the task report).
- Not checked: building `Dockerfile.adapter`, a real deploy, and the browser
  tiers inside the container.
