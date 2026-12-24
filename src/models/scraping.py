from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel


class ScrapingTier(StrEnum):
    LIGHTPANDA = "lightpanda"
    PLAYWRIGHT = "playwright"
    PLAYWRIGHT_PROXY = "playwright_proxy"
    GO_HTTP = "go_http"  # Go sidecar: fast HTTP fetch (experimental, flag-gated)
    GO_BROWSER = "go_browser"  # Go sidecar: headless Chrome via chromedp (experimental)
    # Screenshot-guided fetch with cited facts (v2 probe, flag: enable_visual_fetcher).
    # Explicit tier_override only; never part of escalation.
    VISUAL = "visual"


class FetchResult(BaseModel):
    url: str
    status_code: int
    html: str
    headers: dict[str, str] = {}
    tier_used: ScrapingTier
    cost_usd: float
    duration_ms: int
    blocked: bool = False
    captcha_detected: bool = False
    engine: str | None = None  # the stealth engine that got the page, when one was needed
    content_bytes: bytes | None = None  # Binary content (PDF, DOCX)
    content_type: str = "text/html"
    screenshot_bytes: bytes | None = None  # PNG when capture_screenshot requested
    content_hash: str | None = None  # sha256 of normalized markdown (cache/change)
    fetched_at: datetime | None = None
    # Structured output from the visual tier: {"status": success|partial|blocked|failed,
    # "reason", "facts": {...cited...}, ...}. None for every other tier.
    facts: dict | None = None


class FetchOptions(BaseModel):
    tier: ScrapingTier | None = None
    timeout: int = 30000
    wait_for_selector: str | None = None
    headers: dict[str, str] = {}
    proxy_url: str | None = None  # Org-level proxy override from settings UI
    # Go straight to the stealth engines, this one first (it worked on this site before).
    engine: str | None = None
    region: str | None = None  # Geo-target: "us", "eu", "asia", etc.
    capture_screenshot: bool = False
    # The organisation whose cookies this fetch may reuse and update. Without one,
    # the browser starts clean and nothing is kept.
    session_owner: str | None = None
    # Scripted browser actions, interpreted by the Playwright fetcher (Phase 3).
    # Each item: {"type": "click|scroll|wait|screenshot", "selector"?: str, "ms"?: int}
    actions: list[dict] | None = None
