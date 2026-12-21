"""MCP server that gives Hermes one smart scraping tool plus side-by-side comparison.

stdio (Hermes launches it):   python -m scrapelab.mcp_server
HTTP  (shared team server):   python -m scrapelab.mcp_server --http --port 8765
"""
from __future__ import annotations

import argparse
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

try:  # mcp >= 2.0
    from mcp.server.mcpserver import MCPServer as _Server
    _V2 = True
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server
    _V2 = False

from .config import load_config
from .detect import assess
from .router import Router

mcp = _Server("scrape-lab")
_router: Router | None = None


def router() -> Router:
    global _router
    if _router is None:
        _router = Router(load_config())
    return _router


def _clip(md: str, limit: int) -> str:
    if len(md) <= limit:
        return md
    return md[:limit] + f"\n\n[truncated: {len(md) - limit:,} more characters. Call again with a larger max_chars if needed.]"


@mcp.tool()
def smart_scrape(url: str, engine: Optional[str] = None, wait_selector: Optional[str] = None, max_chars: int = 15000) -> dict:
    """Fetch a web page as clean Markdown, using the cheapest engine that works.

    Tries scrapling_http -> lakestream -> scrapling_stealth -> firecrawl, escalating only when a page is
    blocked, challenged or empty, and remembers which engine each domain needs. Pass `engine` to force one
    (scrapling_http, scrapling_stealth, lakestream, firecrawl). Pass `wait_selector` (CSS) for JS pages whose
    content appears late. Returns markdown plus which engines were tried, timing and cost.
    """
    out = router().scrape(url, engine=engine, wait_selector=wait_selector)
    r = out["result"]
    return {
        "ok": r.ok,
        "served_by": r.engine,
        "url": r.final_url or url,
        "title": r.title,
        "status": r.status,
        "blocked_reason": r.blocked_reason,
        "error": r.error,
        "tried": [f'{a["engine"]}:{"ok" if a["ok"] else a["blocked_reason"]} ({a["elapsed_s"]}s)' for a in out["attempts"]],
        "cost_usd": out.get("cost_usd", 0),
        "markdown": _clip(r.markdown, max_chars),
    }


@mcp.tool()
def compare_engines(url: str, engines: Optional[list[str]] = None) -> dict:
    """Fetch one URL with every scraping engine in parallel and report success, speed, size and cost for each.

    Use it when the team wants to see which engine handles a specific site best. Does not change the router's
    domain memory. Returns a 600-character preview per engine, not full pages.
    """
    rt = router()
    names = [n for n in (engines or list(rt.engines)) if n in rt.engines]

    def one(n):
        e = rt.engines[n]
        ok, why = e.available()
        if not ok:
            return {"engine": n, "skipped": why}
        r = assess(e.scrape(url), rt.min_chars)
        return {"engine": n, "ok": r.ok, "blocked_reason": r.blocked_reason, "status": r.status, "seconds": r.elapsed_s,
                "chars": r.chars, "cost_usd": r.cost_usd, "title": r.title, "error": r.error, "preview": r.markdown[:600]}

    with ThreadPoolExecutor(max_workers=len(names) or 1) as pool:
        rows = list(pool.map(one, names))
    ranked = sorted([r for r in rows if r.get("ok")], key=lambda r: (r["cost_usd"], r["seconds"]))
    return {"url": url, "recommendation": ranked[0]["engine"] if ranked else None, "results": rows}


@mcp.tool()
def batch_scrape(urls: list[str], max_chars_each: int = 4000) -> dict:
    """Scrape up to 25 URLs through the smart router in parallel. Returns clipped Markdown for each."""
    urls = urls[:25]
    with ThreadPoolExecutor(max_workers=6) as pool:
        res = list(pool.map(lambda u: smart_scrape(u, max_chars=max_chars_each), urls))
    return {"count": len(res), "ok": sum(r["ok"] for r in res), "results": res}


@mcp.tool()
def scraper_status() -> dict:
    """Which engines are configured, the escalation ladder, per-engine success rates and spend so far."""
    return router().status()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", action="store_true")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    if a.http:
        if _V2:
            mcp.run(transport="streamable-http", host=a.host, port=a.port)
        else:
            mcp.settings.host, mcp.settings.port = a.host, a.port
            mcp.run(transport="streamable-http")
    else:
        mcp.run()


if __name__ == "__main__":
    main()
