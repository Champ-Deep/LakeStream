import os
from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    port: int = 3001
    host: str = "0.0.0.0"
    debug: bool = False
    log_level: str = "info"
    base_url: str = ""

    database_url: str = "postgresql://scraper:scraper_dev@localhost:5433/lakeb2b_scraper"
    redis_url: str = "redis://localhost:6379"

    brightdata_proxy_url: str = ""       # Residential proxy (general sites)
    brightdata_isp_proxy_url: str = ""   # ISP proxy (LinkedIn)
    smartproxy_url: str = ""
    custom_proxy_url: str = ""
    custom_proxy_username: str = ""
    custom_proxy_password: str = ""
    proxy_pool_urls: str = ""  # Comma-separated VPS Squid URLs: "http://vps1:3128,http://vps2:3128"
    # JSON proxy pool with region tags: [{"url":"http://vps1:3128","region":"us"}, ...]
    # Falls back to parsing proxy_pool_urls if empty.
    proxy_pool_config: str = ""

    max_concurrent_jobs: int = 10
    max_scrape_pages_per_job: int = 500
    default_rate_limit_ms: int = 200
    # Minimum HTML size before treating as blocked (catches truly empty responses)
    min_html_bytes: int = 20

    # LightPanda (Zig headless browser via CDP)
    lightpanda_ws_url: str = ""  # e.g. ws://127.0.0.1:9222 (empty = disabled)

    # LakeCurrent search API
    lakecurrent_base_url: str = "http://lakecurrent-backend:8001"
    lakecurrent_timeout: float = 15.0
    lakecurrent_enabled: bool = True

    # Discovery pipeline
    discovery_max_search_pages: int = 10
    discovery_skip_recent_days: int = 7
    discovery_max_domains_per_query: int = 50

    # Authentication & Multi-tenancy
    jwt_secret: str = Field(
        ..., description="JWT signing secret (required, use: openssl rand -hex 32)"
    )
    jwt_algorithm: str = "HS256"
    access_token_expire_hours: int = 24

    # Multi-tenancy limits
    default_max_users_per_org: int = 5
    default_max_domains_per_org: int = 10

    # Seeded admin account. The email is inserted by migration; the password
    # comes only from ADMIN_PASSWORD. Empty means unset: startup will not
    # invent a password or activate a new admin account.
    admin_email: str = "admin@lakeb2b.internal"
    admin_password: str = ""

    # --- Auth provider (v2) ---
    # "legacy" = bcrypt + local HS256 JWT (default; app runs with no Clerk keys).
    # "clerk"  = verify Clerk session JWTs (set the CLERK_* vars below).
    auth_provider: str = "legacy"
    # Keep the legacy HS256 path reachable as a fallback while migrating.
    enable_legacy_jwt: bool = True
    # Distinct secret for Starlette session cookies (decoupled from jwt_secret).
    session_secret: str = ""
    # Clerk configuration (only needed when auth_provider="clerk").
    clerk_secret_key: str = ""
    clerk_publishable_key: str = ""
    clerk_jwks_url: str = ""  # e.g. https://<subdomain>.clerk.accounts.dev/.well-known/jwks.json
    clerk_issuer: str = ""  # e.g. https://<subdomain>.clerk.accounts.dev
    # Link a new Clerk identity to an existing local user with the same email.
    # OFF by default: only enable for a one-time migration of existing users,
    # and only if Clerk email verification is enforced (else it risks takeover).
    clerk_link_by_email: bool = False
    # Svix signing secret for the Clerk webhook endpoint (/api/webhooks/clerk).
    # Empty = webhook endpoint refuses all deliveries (503).
    clerk_webhook_signing_secret: str = ""

    # MCP server over HTTP transport requires an X-API-Key by default; stdio
    # transport (Claude Desktop) is unaffected. Only disable on a loopback-only
    # deployment you fully trust.
    mcp_require_api_key: bool = True
    mcp_http_host: str = "127.0.0.1"

    # Email notifications (ChampMail engine)
    mail_engine_url: str = "http://localhost:8025"
    mail_engine_api_key: str = ""
    mail_engine_from_address: str = "LakeStream <notifications@lakeb2b.com>"
    mail_engine_enabled: bool = False

    # ChampSet adapter service (src/adapter/app.py, SERVICE_MODE=adapter).
    # Shared secret callers send as X-API-Key or "Authorization: Bearer".
    # Empty means the adapter service refuses every request.
    adapter_api_token: str = ""

    # Shared data layer (src/datalayer, /api/v1 of the adapter service). It has
    # its own Postgres database. Empty means every /api/v1 route answers 503.
    data_layer_database_url: str = ""
    data_layer_rate_limit: int = 120  # requests a minute for each key
    data_layer_max_fetches: int = 5  # pages fetched at the same time
    # Treg, the paid data provider. Empty key = no paid lookups. Each product
    # also has a spend cap that starts at $0 (python -m src.datalayer.spend).
    data_layer_treg_key: str = ""
    data_layer_treg_url: str = "https://treg.to"
    # The language model that plans datasets and reads pages with no clear structure: any
    # OpenAI-style server of our own, such as http://model:8080/v1. Its calls are not under
    # the spend caps, so never put one here that bills for each call. Datasets need it: without
    # it nothing is planned, and only pages whose own names fit the columns give rows.
    data_layer_model_url: str = ""
    data_layer_model: str = ""
    data_layer_model_key: str = ""
    data_layer_model_timeout: float = 300.0
    data_layer_model_calls: int = 1  # questions at the same time
    data_layer_dataset_runs: int = 2  # datasets worked on at the same time
    # The whsec_ secrets Harbinger signs its events with, separated by spaces.
    # Empty = every event is refused.
    data_layer_harbinger_webhook_secrets: str = ""

    # The Collect screen of the web app is a caller of the data layer like any other product:
    # its address, such as http://datalayer:8080, and a key made with
    # python -m src.datalayer.keys create lakestream --scopes datasets:read datasets:write
    # Empty = the screen says that collecting is not set up.
    data_layer_url: str = ""
    data_layer_key: str = ""

    # OpenRouter LLM extraction (AI-powered structured extraction)
    openrouter_api_key: str = ""  # Empty = AI extraction disabled
    llm_extraction_model: str = "anthropic/claude-haiku-4.5"
    llm_extraction_max_tokens: int = 4096

    # Playwright session-based scraping
    playwright_session_ttl_seconds: int = 3600  # Session expiration (1 hour)
    playwright_headless: bool = True  # False for debugging
    playwright_timeout_ms: int = 30000  # Page load timeout (30 seconds)
    # Drop images, media, fonts, beacons and ad/analytics/tracker requests in the
    # Playwright fetchers. Scripts, XHR and stylesheets still load, so the DOM the
    # parsers read is unchanged. Visuals are kept when a screenshot is requested.
    playwright_block_resources: bool = True
    # When a page refuses the normal browser (403/429/503, "Access Denied",
    # "Just a moment...", captcha), retry it with stronger stealth browsers before
    # giving up. Engines, in order: camoucat, scrapling. See
    # src/scraping/fetcher/stealth_fallback.py.
    playwright_stealth_fallback: bool = True
    playwright_stealth_engines: str = "camoucat,scrapling"
    stealth_max_browsers: int = 2  # each takes close to 1 GB
    camoucat_browser_path: str = ""  # empty = the browser that `python -m camoucat fetch` installed
    playwright_challenge_wait_s: int = 30  # how long to let a bot-check page clear
    linkedin_session_cookies: str = ""  # Pre-authenticated cookies as JSON

    # --- LakeStream v2 feature flags (additive; safe defaults) ---
    lakestream_version: str = "v2"
    # Persist clean markdown + raw HTML + content_hash per page (Phase 1)
    enable_content_persistence: bool = True
    # Skip re-extraction when a page's content_hash is unchanged (Phase 2).
    # Off by default: every fetch re-runs extraction so results always come from
    # the latest parsers. The hash is still stored and changes still recorded.
    enable_scrape_cache: bool = False
    # Record content changes and fire change webhooks (Phase 2)
    enable_change_monitoring: bool = True
    # Capture page screenshots when requested (Phase 3; heavier, opt-in)
    enable_screenshots: bool = False
    # Local directory for screenshot storage (filesystem StorageBackend)
    screenshot_dir: str = "./data/screenshots"
    # Go fetcher sidecars (Phase 4); Python fetchers remain default
    enable_go_fetchers: bool = False
    go_http_fetcher_url: str = ""  # e.g. http://go-http-fetcher:8080
    go_browser_fetcher_url: str = ""  # e.g. http://go-browser-fetcher:8080
    # Visual tier (v2 probe): screenshot -> vision -> Jev -> cited facts. Off by
    # default; only an explicit tier override "visual" reaches it. Needs
    # openrouter_api_key (vision) and typesafe_api_key (Jev).
    enable_visual_fetcher: bool = False
    typesafe_api_key: str = ""
    visual_vision_model: str = "google/gemini-2.5-flash-lite"
    visual_max_steps: int = 8
    visual_budget_s: float = 180.0
    visual_max_model_calls: int = 16
    # Capture + serve the sitemap link graph (Phase 5)
    enable_knowledge_graph: bool = True

    # --- Technology detection (v2.2) ---
    # Optional path to an external Wappalyzer-format fingerprint catalog
    # (a .json file or a directory of them). Loaded at runtime and merged on
    # top of the built-in curated set, so the catalog can be updated without a
    # code release — and is deliberately NOT vendored into this repo (see
    # docs/TECH_CATALOG.md for the licensing reason).
    tech_catalog_path: str = ""
    # LLM judge reviews low-confidence/outlier detections after regex matching.
    # It never performs primary extraction.
    enable_tech_judge: bool = False
    # Only detections at or below this confidence are sent to the judge.
    tech_judge_max_detections: int = 40

    # --- v2.1 "Enrichment Edition" flags ---
    # Parse Bytes: POST /api/parse (PDF/DOCX/HTML/text → markdown)
    enable_document_parsing: bool = True
    # First-class search endpoint (needs LakeCurrent): POST /api/search
    enable_search_api: bool = True
    # Company/brand enrichment: POST /api/enrich
    enable_enrichment: bool = True
    # Inbound API protection (public exposure)
    rate_limit_enabled: bool = True
    # How many of our own proxies stand in front of the app, each adding the address
    # it saw to X-Forwarded-For. 0: none, and the header is ignored.
    trusted_proxy_hops: int = 0
    # Other sites whose pages may call the API with a key or token, comma-separated.
    cors_origins: str = ""
    rate_limit_per_minute: int = 60
    # Usage metering records always; enforcement (402 past the allowance) is opt-in
    enable_credit_enforcement: bool = False
    free_monthly_credits: int = 5000

    # extra="ignore": a .env shared across branches may hold keys another branch
    # declares (e.g. TYPESAFE_API_KEY from the visual-probe branch). Unknown keys are
    # skipped instead of failing validation and crashing every import of settings.
    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}

    @model_validator(mode="after")
    def fix_postgres_scheme(self) -> "Settings":
        # Railway/Heroku provide postgres:// but asyncpg requires postgresql://
        if self.database_url.startswith("postgres://"):
            self.database_url = self.database_url.replace("postgres://", "postgresql://", 1)
        return self

    @property
    def secure_cookies(self) -> bool:
        """Send cookies over HTTPS only, wherever the app itself is on HTTPS."""
        return self.base_url.startswith("https://")

    @model_validator(mode="after")
    def compute_base_url(self) -> "Settings":
        """Auto-detect public URL from Railway env or fall back to localhost."""
        if not self.base_url:
            railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN")
            if railway_domain:
                self.base_url = f"https://{railway_domain}"
            else:
                self.base_url = f"http://localhost:{self.port}"
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
