# 🌊 LakeStream

<p align="center">
  <strong>B2B Web Scraping & Data Extraction Platform</strong><br>
  Built for speed, built for scale, built for your business. 🚀
</p>

<p align="center">
  <a href="https://python.org"><img src="https://img.shields.io/badge/Python-3.12+-blue?logo=python" alt="Python"></a>
  <a href="https://github.com/Champ-Deep/LakeStream/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-green" alt="License"></a>
  <a href="https://github.com/Champ-Deep/LakeStream/actions/workflows/ci.yml"><img src="https://github.com/Champ-Deep/LakeStream/actions/workflows/ci.yml/badge.svg?branch=release/v2" alt="CI"></a>
</p>

---

## ✨ What is LakeStream?

LakeStream is a **powerful B2B web scraping platform** that extracts valuable data from any website: blogs, articles, pricing pages, contact info, tech stacks, and more! 

Whether you're an **SEO team** monitoring competitors or a **data team** building enrichment pipelines, LakeStream handles the heavy lifting so you can focus on insights. 💡

---

## ⚡ Quick Start

```bash
# 1️⃣ Install dependencies
pip install -r requirements.txt

# 2️⃣ Start infrastructure (PostgreSQL + Redis)
make docker-up

# 3️⃣ Run the API & worker
make dev          # API on http://localhost:8000
make worker       # Background job processor
```

**Boom!** You're ready to scrape. 🎉

---

## 🏗️ Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                         LakeStream                               │
├─────────────────────────────────────────────────────────────────┤
│                                                                  │
│   ┌──────────────┐     ┌──────────────┐     ┌──────────────┐  │
│   │   FastAPI   │────▶│  Job Queue   │────▶│   Workers    │  │
│   │     API     │     │    (arq)     │     │   (async)    │  │
│   └──────────────┘     └──────────────┘     └──────────────┘  │
│         │                                           │           │
│         │              ┌──────────────┐            │           │
│         └─────────────▶│  PostgreSQL  │◀───────────┘           │
│                        │   Database   │                       │
│                        └──────────────┘                       │
│                               │                                 │
│                               ▼                                 │
│                        ┌──────────────┐                        │
│                        │     n8n      │                        │
│                        │ Enrichment   │                        │
│                        └──────────────┘                        │
│                                                                  │
└─────────────────────────────────────────────────────────────────┘
```

### 🔥 Three-Tier Adaptive Scraping

| Tier | What It Does | Best For |
|------|--------------|----------|
| ⚡ **LightPanda** | Plain HTTP fetch, or a LightPanda browser when `LIGHTPANDA_WS_URL` is set | Most sites: always the first attempt |
| 🕵️ **Playwright** | Full Chromium with stealth defaults | SPAs, dynamic content, JS-heavy pages |
| 🛡️ **Playwright + Residential Proxy** | Routes Playwright through a residential IP pool | Cloudflare, DataDome, PerimeterX, geo-walls |

LakeStream **automatically escalates** between tiers when it detects blocks, CAPTCHAs, tiny responses, or an empty single-page-app shell that needs a browser. The proxy tier joins the chain only when a proxy is configured.

---

## 🎯 Use Cases

### For SEO Teams 🔍

> "I need to monitor my competitors' content strategy."

```python
# Scrape competitor blog posts
from src.services.scraper import ScraperService

scraper = ScraperService()
result = await scraper.scrape("https://competitor.com/blog")

print(result["title"])        # Blog post title
print(result["markdown"])     # Full content in Markdown
print(result["metadata"])     # Author, date, tags
```

| 🎯 Task | 💼 How LakeStream Helps |
|---------|------------------------|
| **Competitor Blogging** | Monitor posting frequency, topics, engagement |
| **Content Gaps** | Find topics competitors cover that you don't |
| **Pricing Monitoring** | Track competitor pricing pages in real-time |
| **Backlink Analysis** | Discover who's linking to competitors |
| **Site Audits** | Extract all pages for technical SEO analysis |

### For Data Teams 📊

> "I need to build B2B enrichment pipelines."

```python
# Enrich company data at scale
from src.services.scraper import ScraperService
from src.models.scraping import ScrapingTier

# Scrape with specific tier
scraper = ScraperService()
result = await scraper.scrape(
    "https://techcompany.com/about",
    tier=ScrapingTier.PLAYWRIGHT
)

# Extract structured data
print(result["markdown"])     # Clean Markdown
print(result["metadata"])     # JSON with title, description, etc.
```

| 🎯 Task | 💼 How LakeStream Helps |
|---------|------------------------|
| **Lead Generation** | Extract contact info, job titles, company data |
| **Tech Stack Detection** | Identify tools/tech used on any site |
| **Market Research** | Scrape industry blogs, news, resources |
| **Data Enrichment** | Fill gaps in existing databases |
| **API Alternative** | Get data when APIs don't exist |

---

## 🔧 Configuration

Create a `.env` file:

```bash
# Database
DATABASE_URL=postgresql://user:pass@localhost:5432/lakedb

# Redis
REDIS_URL=redis://localhost:6379

# 🔐 Proxy (optional - for Tier 3)
BRIGHTDATA_PROXY_URL=
SMARTPROXY_URL=

# 🔍 LakeCurrent (search discovery)
LAKECURRENT_BASE_URL=http://localhost:8001

# 🔑 Authentication
JWT_SECRET=your-secret-key

# Admin account created by migrations.
# Set this to activate the account (openssl rand -base64 24).
# If it is unset, that account cannot log in.
# Changing it and restarting rotates the password.
ADMIN_EMAIL=admin@lakeb2b.internal
ADMIN_PASSWORD=
```

`ADMIN_PASSWORD` is read from the environment (or `.env`) when migrations run. Leave it unset and the seeded admin stays unable to log in. Set it and startup stores a bcrypt hash of that value. Signup for a new organization uses its own account.

---

## 📚 API Examples

### Scrape a Single URL

```python
import asyncio
from src.services.scraper import ScraperService

async def main():
    scraper = ScraperService()
    result = await scraper.scrape("https://example.com")
    
    print(result["markdown"])  # Clean content
    print(result["metadata"])  # {title, author, date, ...}

asyncio.run(main())
```

### Discover Domains from Search

```python
from src.services.lakecurrent import LakeCurrentClient

client = LakeCurrentClient(
    base_url="http://localhost:8001",
    timeout=15.0
)
results = await client.search("B2B SaaS companies", limit=10)

for r in results.results:
    print(r.url, r.title)
```

### Map All URLs on a Domain

```python
from src.services.crawler import CrawlerService

crawler = CrawlerService()
urls = await crawler.map_domain("https://example.com", limit=100)

print(f"Found {len(urls)} URLs")
```

---

## 🔗 ChampSet adapter

LakeStream is ChampSet's ingestion adapter. Two endpoints, both needing a login or an `X-API-Key`:

| Endpoint | In | Out |
|----------|----|-----|
| `POST /api/champset/fetch` | `{"url": "https://site.com/page"}` | `{title, text, markdown, tier_used, status_code}`: the contract ChampSet's `LAKESTREAM_FETCH_URL` provider reads |
| `POST /api/champset/rows` | `{"domain": "site.com", "template": "wordpress", "max_pages": 25}` | `{rows, counts, columns, cost_usd}`: one flat row per article, contact, pricing plan, tech stack and page, with the CSV export columns |

Both run with no database or queue. On Cloudflare they run as a standalone service (`SERVICE_MODE=adapter`, `Dockerfile.adapter`) behind a Worker: see [docs/CLOUDFLARE.md](docs/CLOUDFLARE.md) and [docs/CHAMPSET_ADAPTER.md](docs/CHAMPSET_ADAPTER.md).

```bash
curl -s -X POST http://localhost:8000/api/champset/rows \
  -H "X-API-Key: $LAKESTREAM_API_KEY" -H 'content-type: application/json' \
  -d '{"domain":"example.com","template":"wordpress","max_pages":10}'
```

---

## 🧪 Testing

```bash
# Run all tests
make test

# Run specific test
pytest tests/unit/scraping/test_lake_fetcher.py -v

# Run with coverage
pytest --cov=src tests/
```

---

## 📊 Benchmarking

Compare tier performance:

```bash
python benchmarks/scrapling_benchmark.py https://example.com https://python.org
```

---

## 🔌 API Endpoints

### Web Dashboard
| Endpoint | Description |
|----------|-------------|
| `GET /` | Main dashboard |
| `GET /jobs` | Job list |
| `GET /results` | Browse extracted data |
| `GET /domains` | Domain analytics |
| `GET /tech` | Tech Lookup (catalog engine, paste domains) |
| `GET /tech-detect` | Tech Detect (single URL, CSV batch, category filter) |

### Technology detection: two engines

Both are available and neither replaces the other:

| Surface | Engine | How it works |
|---------|--------|--------------|
| `/tech`, `/api/tech/*` | Catalog engine (`src/scraping/parser/tech_engine.py`) | LakeStream's own curated fingerprint set, precompiled once per process and matched against targeted page fields (script URLs, one named header, a cookie, a meta tag). Measured ~2600x faster than matching every pattern over the whole document. |
| `/tech-detect`, `tech_detect_jobs` | Wappalyzer (`src/scraping/parser/wappalyzer_runner.py`) | Runs the real Wappalyzer fingerprint library plus the `TechParser` signature set (`tech_parser.py`, `wapp_converted_signatures.py`). |

Per tracked domain, two optional add-on layers run homepage-only and are off
by default. Set them on the tracked-domain row:

| Flag | Effect |
|------|--------|
| `tech_stack_wappalyzer` | Merges any extra Wappalyzer findings into the crawler record |
| `tech_stack_llm_fallback` | Asks the LLM for a stack guess, only when nothing recommended was detected |

The Wappalyzer catalog is deliberately **not** vendored as a fingerprint
database; see `docs/TECH_CATALOG.md` and `docs/adding-tech-signatures.md`.
Signatures live in `src/data/tech_signatures.py`, whose header documents the
accuracy rules that keep `cdn` and `hosting` false positives at a measured
~1.3%.

### REST API
| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/scrape/execute` | POST | Create scrape job |
| `/api/scrape/status/{job_id}` | GET | Job status |
| `/api/discover/search` | POST | Search-driven discovery |
| `/api/export/csv/{job_id}` | GET | Export as CSV |
| `/api/champset/fetch` | POST | One URL to readable text (ChampSet adapter) |
| `/api/champset/rows` | POST | One domain to flat rows (ChampSet adapter) |
| `/api/health` | GET | Health check |

---

## 🤝 Contributing

1. 🍴 Fork the repo
2. 🌿 Create a branch (`git checkout -b feature/amazing`)
3. 💻 Make your changes
4. ✅ Run tests (`make test`)
5. 📝 Commit with clear messages
6. 🚀 Submit a PR

---

## 📄 License

**MIT License**. See [LICENSE](LICENSE) for details.

---

## 🙏 Acknowledgments

- 🐍 Python community, for making this all possible
- 💜 **You**, for choosing LakeStream!

---

<p align="center">
  <sub>Built with ❤️ by <a href="https://lakeb2b.com">Lake B2B</a></sub>
</p>
