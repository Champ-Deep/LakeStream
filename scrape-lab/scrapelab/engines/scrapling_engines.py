"""Scrapling: local, free. HTTP tier (curl_cffi with browser TLS impersonation) and stealth browser tier."""
from __future__ import annotations

from typing import Optional

from ..result import ScrapeResult, Timer
from .base import Engine


MAIN_SELECTORS = ["main", "article", "[role=main]", "#main-content", "#content", ".main-content"]


def _to_markdown(page) -> str:
    """Prefer the page's main region (drops nav/footer, like Firecrawl's onlyMainContent), else the whole body."""
    try:
        full = page.markdown(main_content_only=True)
        for sel in MAIN_SELECTORS:
            if page.css(sel):
                main = page.markdown(css_selector=sel)
                if len(main.strip()) >= max(300, 0.25 * len(full)):
                    return main
        return full
    except Exception:  # markdownify missing or odd document: fall back to visible text
        return page.get_all_text(separator="\n", strip=True) if hasattr(page, "get_all_text") else str(page)


def _title(page) -> str:
    try:
        return (page.css("title::text").get() or "").strip()
    except Exception:
        return ""


class ScraplingHTTP(Engine):
    """Fastest, cheapest tier. Handles static and server-rendered pages, most B2B sites."""

    name = "scrapling_http"
    concurrency = 8

    def available(self):
        try:
            from scrapling.fetchers import Fetcher  # noqa: F401
            return True, ""
        except Exception as e:
            return False, f"scrapling not installed: {e}"

    def scrape(self, url, *, timeout=30, wait_selector=None):
        from scrapling.fetchers import Fetcher

        r = ScrapeResult(engine=self.name, url=url)
        with Timer() as t:
            try:
                page = Fetcher.get(
                    url,
                    impersonate=self.options.get("impersonate", "chrome"),
                    stealthy_headers=True,
                    follow_redirects=True,
                    timeout=timeout,
                    retries=self.options.get("retries", 1),
                    proxy=self.options.get("proxy"),
                )
                r.status, r.final_url = page.status, str(page.url)
                r.title, r.markdown = _title(page), _to_markdown(page)
            except Exception as e:
                r.error = f"{type(e).__name__}: {e}"[:500]
        r.elapsed_s = t.elapsed
        return r


class ScraplingStealth(Engine):
    """Real stealth Chromium: JS rendering, fingerprint hardening, optional Cloudflare Turnstile solving."""

    name = "scrapling_stealth"
    concurrency = 2

    def available(self):
        try:
            from scrapling.fetchers import StealthyFetcher  # noqa: F401
            return True, ""
        except Exception as e:
            return False, f"scrapling[fetchers] not installed (run: scrapling install): {e}"

    def scrape(self, url, *, timeout=60, wait_selector: Optional[str] = None):
        from scrapling.fetchers import StealthyFetcher

        r = ScrapeResult(engine=self.name, url=url)
        kwargs = dict(
            headless=True,
            network_idle=True,
            disable_resources=self.options.get("disable_resources", True),
            solve_cloudflare=self.options.get("solve_cloudflare", True),
            block_webrtc=True,
            hide_canvas=True,
            timeout=int(timeout * 1000),  # browser timeouts are milliseconds
            proxy=self.options.get("proxy"),
        )
        if wait_selector:
            kwargs["wait_selector"] = wait_selector
        with Timer() as t:
            try:
                page = StealthyFetcher.fetch(url, **{k: v for k, v in kwargs.items() if v is not None})
                r.status, r.final_url = page.status, str(page.url)
                r.title, r.markdown = _title(page), _to_markdown(page)
            except Exception as e:
                r.error = f"{type(e).__name__}: {e}"[:500]
        r.elapsed_s = t.elapsed
        return r
