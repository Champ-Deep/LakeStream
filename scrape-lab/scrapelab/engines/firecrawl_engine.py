"""Firecrawl: managed API (also Hermes' default web backend). Paid per page, strongest on hard/JS sites."""
from __future__ import annotations

import os

from ..result import ScrapeResult, Timer
from .base import Engine


class FirecrawlEngine(Engine):
    name = "firecrawl"
    cost_per_page = 0.00083  # ~ Standard plan, 1 credit/page. Set yours in config.yaml.
    concurrency = 5

    def __init__(self, **options):
        super().__init__(**options)
        self.api_key = options.get("api_key") or os.getenv("FIRECRAWL_API_KEY")
        self.api_url = options.get("api_url") or os.getenv("FIRECRAWL_API_URL")  # self-hosted Firecrawl works too
        self._client = None

    def available(self):
        if not self.api_key and not self.api_url:
            return False, "FIRECRAWL_API_KEY not set"
        try:
            import firecrawl  # noqa: F401
        except Exception as e:
            return False, f"firecrawl-py not installed: {e}"
        return True, ""

    def client(self):
        if self._client is None:
            from firecrawl import Firecrawl
            kw = {"api_key": self.api_key}
            if self.api_url:
                kw["api_url"] = self.api_url
            self._client = Firecrawl(**kw)
        return self._client

    def scrape(self, url, *, timeout=60, wait_selector=None):
        r = ScrapeResult(engine=self.name, url=url)
        kw = dict(
            formats=["markdown"],
            only_main_content=self.options.get("only_main_content", True),
            timeout=int(timeout * 1000),
            max_age=self.options.get("max_age", 0),  # 0 = always live; raise to use Firecrawl's cache (cheaper, faster)
        )
        if self.options.get("proxy"):
            kw["proxy"] = self.options["proxy"]  # "basic" | "stealth" | "auto"
        if wait_selector:
            kw["wait_for"] = 2000
        with Timer() as t:
            try:
                doc = self.client().scrape(url, **kw)
                md = getattr(doc, "markdown", None) or ""
                meta = getattr(doc, "metadata", None)
                get = (lambda k: getattr(meta, k, None)) if meta is not None else (lambda k: None)
                r.markdown = md
                r.status = get("status_code") or (200 if md else None)
                r.final_url = get("url") or get("source_url") or url
                r.title = get("title") or ""
                r.cost_usd = self.cost_per_page
            except Exception as e:
                r.error = f"{type(e).__name__}: {e}"[:500]
        r.elapsed_s = t.elapsed
        return r
