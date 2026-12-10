# ChampSet adapter

LakeStream is ChampSet's ingestion adapter (ruling of 12 Nov 2026). ChampSet
asks for a page or a whole site; LakeStream fetches it cheapest tier first and
hands back text or flat rows. Code: `src/adapter/`. Tests:
`tests/unit/adapter/` (offline, against `tests/fixtures/wordpress_site`).

## Two ways to call it

### One URL to text: `POST /fetch`

```json
{"url": "https://blog.example.com/post", "tier": null, "max_chars": 20000}
```

Reply:

```json
{"success": true, "url": "...", "title": "Post title", "text": "# Post ...",
 "markdown": "# Post ...", "tier_used": "lightpanda", "status_code": 200,
 "content_hash": "...", "error": null}
```

This is the contract ChampSet's provider already reads
(`backend/src/mastra/tools/web-providers/lakestream.ts`: POST `{url}`, reads
`title` and the first of `text`, `markdown`, `content`). ChampSet must also
send the API key; see "ChampSet side" below.

### One domain to rows: `POST /rows`

```json
{"domain": "example.com", "template": "wordpress", "max_pages": 25,
 "data_types": ["article", "contact", "pricing", "tech_stack", "blog_url"],
 "include_content": false, "timeout_seconds": 180}
```

`template` is `auto` (detect per page), `wordpress`, `hubspot`, `webflow`,
`directory` or `generic`. `max_pages` is capped at 100.

Reply: `domain`, `template`, `pages_fetched`, `row_count`, `counts` (rows per
type), `columns`, `rows`, `cost_usd`, `timed_out`, `duration_ms`. Each row has
the same columns as LakeStream's CSV export (`src/services/csv_export.py`),
so a row for an article fills `title`, `published_date`, `author`,
`word_count`; a contact fills `first_name`, `last_name`, `job_title`,
`email`, `phone`; a pricing row fills `plan_name`, `price`, `billing_cycle`.
`content` is empty unless `include_content` is true.

## Where it runs

| Mode | Paths | Auth | Needs |
|------|-------|------|-------|
| Full app (`src.server:app`) | `/api/champset/fetch`, `/api/champset/rows` | login or LakeStream API key (`X-API-Key`) | Postgres, Redis |
| Adapter service (`SERVICE_MODE=adapter`) | `/fetch`, `/rows`, and the `/api/champset/*` paths | `ADAPTER_API_TOKEN` as `X-API-Key` or `Bearer` | nothing |

The adapter service is what runs on Cloudflare. See `docs/CLOUDFLARE.md`.

## Fetch tiers

Every fetch tries the cheapest tier first and moves up only when a page is
blocked, a captcha shows, the HTML is tiny, or plain HTTP got an empty
single-page-app shell:

1. LightPanda: plain HTTP (or a LightPanda browser if `LIGHTPANDA_WS_URL` is set)
2. Playwright: headless Chromium
3. Playwright plus proxy: only when `BRIGHTDATA_PROXY_URL` (or another proxy) is set

Pass `"tier": "playwright"` to force one tier.

## ChampSet side

ChampSet's provider sends no key today. To call the adapter it needs one
header. The change, in `backend/src/mastra/tools/web-providers/lakestream.ts`:

```ts
headers: {
  "Content-Type": "application/json",
  ...(process.env.LAKESTREAM_API_KEY ? { "X-API-Key": process.env.LAKESTREAM_API_KEY } : {}),
},
```

and in ChampSet's env: `LAKESTREAM_FETCH_URL=https://<adapter host>/fetch`,
`LAKESTREAM_API_KEY=<same value as ADAPTER_API_TOKEN>`. This repo does not
change ChampSet.

## Run it locally

```bash
pip install -e ".[dev]" && playwright install chromium
ADAPTER_API_TOKEN=$(openssl rand -hex 24) SERVICE_MODE=adapter PORT=8090 sh entrypoint.sh
curl -s localhost:8090/health
curl -s -X POST localhost:8090/rows -H "X-API-Key: $ADAPTER_API_TOKEN" \
  -H 'content-type: application/json' -d '{"domain":"example.com","template":"wordpress"}'
```
