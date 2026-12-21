"""LakeStream: our in-house scraper (github.com/Champ-Deep/LakeStream), called over HTTP.

Defaults match LakeStream's synchronous endpoint  POST /api/scrape/page  with X-API-Key auth.
LakeStream picks its own tier (Lightpanda/Scrapling -> Playwright -> Playwright + proxy) and escalates.
Request and response shapes can be overridden in config.yaml (engines.lakestream).
"""
from __future__ import annotations

import json
import os
from typing import Any

from ..result import ScrapeResult, Timer
from .base import Engine


def _dig(obj: Any, path: str) -> Any:
    """Read 'data.markdown' or 'results.0.content' from nested JSON."""
    if not path:
        return None
    for part in path.split("."):
        if obj is None:
            return None
        if isinstance(obj, list):
            try:
                obj = obj[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(obj, dict):
            obj = obj.get(part)
        else:
            return None
    return obj


def _fill(template: Any, values: dict[str, Any]) -> Any:
    if isinstance(template, str):
        for k, v in values.items():
            template = template.replace("{" + k + "}", str(v))
        return template
    if isinstance(template, dict):
        return {k: _fill(v, values) for k, v in template.items()}
    if isinstance(template, list):
        return [_fill(v, values) for v in template]
    return template


class LakeStreamEngine(Engine):
    name = "lakestream"
    concurrency = 6

    DEFAULTS = {
        "method": "POST",
        "path": "/api/scrape/page",
        "body": {"url": "{url}", "only_main_content": True},
        "markdown_path": "data.markdown",
        "html_path": "data.html",
        "status_path": "data.status_code",
        "title_path": "data.title",
        "tier_path": "data.tier_used",
        "auth_header": "X-API-Key",
        "auth_prefix": "",
    }

    def __init__(self, **options):
        super().__init__(**options)
        self.base_url = (options.get("base_url") or os.getenv("LAKESTREAM_URL") or "").rstrip("/")
        self.api_key = options.get("api_key") or os.getenv("LAKESTREAM_API_KEY")
        self.cfg = {**self.DEFAULTS, **{k: v for k, v in options.items() if k in self.DEFAULTS}}

    def available(self):
        if not self.base_url:
            return False, "LAKESTREAM_URL not set"
        return True, ""

    def scrape(self, url, *, timeout=45, wait_selector=None):
        import requests

        r = ScrapeResult(engine=self.name, url=url)
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers[self.cfg["auth_header"]] = f'{self.cfg["auth_prefix"]}{self.api_key}'
        body = _fill(self.cfg["body"], {"url": url, "timeout": int(timeout), "wait_selector": wait_selector or ""})
        endpoint = self.base_url + self.cfg["path"]
        with Timer() as t:
            try:
                if self.cfg["method"].upper() == "GET":
                    resp = requests.get(endpoint, params=body, headers=headers, timeout=timeout + 10)
                else:
                    resp = requests.post(endpoint, data=json.dumps(body), headers=headers, timeout=timeout + 10)
                data = resp.json() if resp.status_code < 400 else None
                if data is None:
                    r.error = f"LakeStream API {resp.status_code}: {resp.text[:300]}"
                elif data.get("success") is False:
                    r.error = f"LakeStream: {data.get('error', 'scrape failed')}"
                else:
                    md = _dig(data, self.cfg["markdown_path"])
                    if not md:
                        html = _dig(data, self.cfg["html_path"])
                        if html:
                            from markdownify import markdownify
                            md = markdownify(html)
                    r.markdown = md or ""
                    r.status = _dig(data, self.cfg["status_path"]) or 200
                    r.title = _dig(data, self.cfg["title_path"]) or ""
                    r.final_url = url
                    tier = _dig(data, self.cfg["tier_path"])
                    if tier:
                        r.meta["lakestream_tier"] = tier
                    r.cost_usd = self.cost_per_page
            except Exception as e:
                r.error = f"{type(e).__name__}: {e}"[:500]
        r.elapsed_s = t.elapsed
        return r
