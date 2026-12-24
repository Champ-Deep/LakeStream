"""How many protected pages do LakeStream, Crawl4AI and Scrapling open from this machine?

Every tool reads the same addresses (refusal_urls.txt) one at a time, with its strongest free
settings, no paid proxy and no solving service. One judge that belongs to none of them decides:
a page counts as opened when it has real text and is not a refusal or a bot check.

    python benchmarks/compare_bench.py lakestream
    pip install crawl4ai    # in an environment of its own, it pins other versions
    python benchmarks/compare_bench.py crawl4ai
    pip install "scrapling[fetchers]"
    python benchmarks/compare_bench.py scrapling

A result says something about this machine's address and this day, not about a tool in general:
sites treat a data centre, an office and a home differently. Run each tool more than once.
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
from html import unescape
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
PROXY = os.environ.get("BENCH_PROXY")  # only for a network that has no other way out
LONGEST_S = 150
MIN_TEXT = 600  # characters a reader sees; block pages have less

REFUSAL = re.compile(
    r"access denied|access to this page has been denied|just a moment|attention required"
    r"|pardon our interruption|robot or human|are you a robot|verify (?:that )?you are (?:a )?human"
    r"|press (?:&|and) hold|checking your browser|unusual (?:traffic|activity)|security check"
    r"|enable javascript and cookies|request (?:was )?blocked|you have been blocked"
    r"|additional verification required",
    re.I,
)
UNSEEN = re.compile(
    r"<(script|style|noscript|template|svg)\b.*?</\1>|<!--.*?-->|<[^<>]*>", re.S | re.I)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)


def judge(html: str) -> tuple[bool, str, int]:
    """Opened or not, the title, and how much text there is."""
    title = " ".join(unescape(m.group(1) if (m := TITLE.search(html)) else "").split())
    text = " ".join(unescape(UNSEEN.sub(" ", html)).split())
    # A long article may mention such words. A refusal is short, or says so in its title.
    refused = REFUSAL.search(title) or (len(text) < 3000 and REFUSAL.search(text))
    return len(text) >= MIN_TEXT and not refused, title, len(text)


async def _through_proxy(host: str, port: int):
    from src.utils import egress

    await egress._in_dns_pool(egress.resolve_public, host)
    way = urlsplit(PROXY)
    reader, writer = await asyncio.open_connection(way.hostname, way.port)
    writer.write(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
    if b" 200" not in (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")[0]:
        writer.close()
        raise OSError("the proxy refused")
    return reader, writer


async def lakestream(url: str) -> str:
    sys.path.insert(0, str(HERE.parent))
    os.environ.setdefault("JWT_SECRET", "benchmark-only")
    from src.scraping.fetcher import lake_playwright_fetcher as normal

    async def nothing(*_a, **_k):
        return None

    if PROXY:  # the same way out as the others get, still behind LakeStream's address check
        from src.utils import egress

        egress._dial = _through_proxy
    fetcher = normal.LakePlaywrightFetcher()
    fetcher._get_redis_client = fetcher._load_session = fetcher._save_session = nothing
    return (await fetcher.fetch(url)).html


async def crawl4ai(url: str) -> str:
    """Its guide's own two steps: stealth first, then the undetected browser."""
    from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig, UndetectedAdapter
    from crawl4ai.async_crawler_strategy import AsyncPlaywrightCrawlerStrategy

    more = {"proxy_config": {"server": PROXY}} if PROXY else {}
    run = CrawlerRunConfig(
        magic=True, simulate_user=True, override_navigator=True, page_timeout=60_000,
        delay_before_return_html=8, max_retries=1, verbose=False)
    show = {"headless": not os.environ.get("DISPLAY"), "verbose": False}
    stealth = BrowserConfig(enable_stealth=True, **show, **more)
    async with AsyncWebCrawler(config=stealth) as crawler:
        html = (await crawler.arun(url, config=run)).html or ""
    if judge(html)[0]:
        return html
    plain = BrowserConfig(**show, **more)
    strategy = AsyncPlaywrightCrawlerStrategy(
        browser_config=plain, browser_adapter=UndetectedAdapter())
    async with AsyncWebCrawler(crawler_strategy=strategy, config=plain) as crawler:
        return (await crawler.arun(url, config=run)).html or ""


async def scrapling(url: str) -> str:
    from scrapling.fetchers import StealthyFetcher

    page = await StealthyFetcher.async_fetch(
        url, headless=not os.environ.get("DISPLAY"), solve_cloudflare=True, hide_canvas=True,
        block_webrtc=True, google_search=True, timeout=60_000, wait=8000,
        **({"proxy": PROXY} if PROXY else {}))
    return page.html_content or ""


TOOLS = {"lakestream": lakestream, "crawl4ai": crawl4ai, "scrapling": scrapling}


async def main(tool: str, urls: list[str], keep: Path | None) -> None:
    opened = 0
    for url in urls:
        start, problem, html = time.monotonic(), None, ""
        try:
            html = await asyncio.wait_for(TOOLS[tool](url), LONGEST_S)
        except Exception as e:
            problem = f"{type(e).__name__}: {e}"[:200]
        ok, title, text = judge(html)
        opened += ok
        print(json.dumps({
            "tool": tool, "url": url, "opened": ok, "seconds": round(time.monotonic() - start, 1),
            "text": text, "title": title[:80], "problem": problem}, ensure_ascii=False), flush=True)
        if keep:
            keep.mkdir(parents=True, exist_ok=True)
            name = re.sub(r"\W+", "_", url.split("//")[1])[:60]
            (keep / f"{tool}-{name}.html").write_text(html)
    print(f"{tool}: {opened} of {len(urls)} opened", flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("tool", choices=TOOLS)
    ap.add_argument("--urls", type=Path, default=HERE / "refusal_urls.txt")
    ap.add_argument("--keep", type=Path, help="folder for the pages, to check the judge by eye")
    a = ap.parse_args()
    listed = [ln.strip() for ln in a.urls.read_text().splitlines()]
    asyncio.run(main(a.tool, [u for u in listed if u and not u.startswith("#")], a.keep))
