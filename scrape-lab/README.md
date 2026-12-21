# scrape-lab

One scraping interface for the Hermes agent over **Scrapling**, **LakeStream** and **Firecrawl**, plus:

- a **router** that tries the cheapest engine first, escalates only on a block, and remembers per domain;
- a **bake-off benchmark** that runs every engine over the same URLs and scores them;
- an **MCP server** so Hermes gets `smart_scrape`, `compare_engines`, `batch_scrape`, `scraper_status`.

```
Hermes ──MCP──> scrape-lab router ──> scrapling_http   (free, ~0.5 s, static/SSR pages)
                                  ├─> lakestream       (in-house)
                                  ├─> scrapling_stealth(free, ~7 s, JS + Cloudflare)
                                  └─> firecrawl        (paid, PDFs, hardest sites)
```

## Install (on the Hermes host)

```bash
git clone https://github.com/Champ-Deep/LakeStream /opt/LakeStream && cd /opt/LakeStream/scrape-lab
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
scrapling install                 # downloads the stealth browser
cp .env.example .env              # add FIRECRAWL_API_KEY, LAKESTREAM_URL, LAKESTREAM_API_KEY
python -m scrapelab check         # shows which engines are READY
```

LakeStream is called through its `POST /api/scrape/page` endpoint with an `X-API-Key` (create one in LakeStream: `POST /api/auth/api-keys`). Point `LAKESTREAM_URL` at the LakeStream server, e.g. `http://localhost:3001`.

## Try it

```bash
python -m scrapelab scrape https://www.hubspot.com/pricing/marketing        # router
python -m scrapelab scrape https://example.com --engine firecrawl           # one engine
python -m scrapelab compare https://www.g2.com/products/hubspot/reviews     # all engines, one URL
python -m scrapelab bench suites/smoke.yaml                                  # 2-min sanity check
python -m scrapelab bench suites/b2b_core.yaml --repeats 2                   # the real bake-off
```

Each bench writes `results/run-*/report.html` (ranking, score per page type, every fetch), `summary.json`, `rows.jsonl`.

**Score** (0-100) = 45% success, 30% content recall (expected strings found), 15% speed, 10% cost.
Cases disallowed by robots.txt are skipped for all engines.

## Hook into Hermes

1. Paste `hermes/config.snippet.yaml` into `~/.hermes/config.yaml` (fix the path).
2. `cp -r hermes/skills/scrape-lab ~/.hermes/skills/` and optionally `hermes skills install official/research/scrapling`.
3. `hermes mcp test scrape_lab`, then in chat: *"compare_engines on https://... and tell me which to use"*.

For a shared team server instead of one per user: `python -m scrapelab.mcp_server --http --host 0.0.0.0 --port 8765`
behind your auth proxy, and point Hermes at it with `url:`.

## Tests

```bash
pytest -q        # offline: local test site + fake LakeStream API
```
