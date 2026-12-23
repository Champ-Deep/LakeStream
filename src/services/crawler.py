import asyncio
from collections import deque
from urllib.parse import urljoin, urlparse

import httpx
import structlog
from selectolax.parser import HTMLParser

from src.models.scraping import FetchOptions, FetchResult, ScrapingTier
from src.scraping.fetcher.factory import create_fetcher
from src.utils.egress import guard_proxy_url
from src.utils.url import ensure_scheme, is_valid_scrape_url, normalize_url

log = structlog.get_logger()

SITEMAP_PATHS = ["/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml"]


class CrawlerService:
    """Native domain crawler and URL discovery engine."""

    def __init__(
        self,
        max_concurrent: int = 15,
        max_per_domain: int = 6,
        timeout: int = 30000,
        pool=None,
        job_id: str | None = None,
        user_id: str | None = None,
    ):
        self.max_concurrent = max_concurrent
        self.max_per_domain = max_per_domain
        self.timeout = timeout
        self.pool = pool
        self.job_id = job_id
        self.user_id = user_id
        self._domain_semaphores: dict[str, asyncio.Semaphore] = {}
        # Captured (source_url -> target_url) link-graph edges (v2 knowledge graph)
        self._edges: list[tuple[str, str]] = []
        self.log = log.bind(service="CrawlerService")

    def _get_semaphore(self, domain: str) -> asyncio.Semaphore:
        """Get or create a semaphore for the given domain."""
        if domain not in self._domain_semaphores:
            self._domain_semaphores[domain] = asyncio.Semaphore(self.max_per_domain)
        return self._domain_semaphores[domain]

    async def fetch_with_limit(self, url: str, fetcher, options: FetchOptions) -> FetchResult:
        """Fetch a URL with per-domain concurrency limiting."""
        parsed = urlparse(url)
        domain = parsed.netloc.lower().replace("www.", "")
        sem = self._get_semaphore(domain)
        async with sem:
            return await fetcher.fetch(url, options)

    async def map_domain(self, domain: str, limit: int = 100) -> list[str]:
        """Discover all valid URLs on a domain."""
        base_url = ensure_scheme(domain)
        self.log.info("mapping_domain", domain=domain, limit=limit)

        # 1. Try sitemaps first (most efficient)
        sitemap_urls = await self._try_sitemap(base_url)
        if sitemap_urls:
            self.log.info("sitemap_found", urls=len(sitemap_urls))
            if len(sitemap_urls) >= limit:
                return list(sitemap_urls)[:limit]
            # Supplement with crawl if sitemap didn't fill the quota
            remaining = limit - len(sitemap_urls)
            self.log.info(
                "supplementing_with_crawl",
                sitemap_count=len(sitemap_urls),
                remaining=remaining,
            )
            crawled = await self._crawl_recursive(base_url, remaining, exclude=sitemap_urls)
            combined = list(sitemap_urls) + crawled
            return combined[:limit]

        # 2. Fallback to native recursive crawl (uses cheap HTTP fetcher)
        urls = await self._crawl_recursive(base_url, limit)

        # 3. If cheap fetcher found nothing, try a single Playwright fetch of the
        #    homepage to extract links. Many sites block simple HTTP but allow
        #    headless browsers. This one extra fetch can unblock the entire job.
        if not urls:
            self.log.info("crawl_escalating_to_playwright", base_url=base_url)
            try:
                pw_fetcher = create_fetcher(ScrapingTier.PLAYWRIGHT)
                pw_result = await pw_fetcher.fetch(base_url, FetchOptions(timeout=30000))
                if pw_result.html and not pw_result.blocked:
                    parser = HTMLParser(pw_result.html)
                    parsed_base = urlparse(base_url)
                    base_domain = parsed_base.netloc.lower().replace("www.", "")

                    for a in parser.css("a[href]"):
                        href = a.attributes.get("href")
                        if not href:
                            continue
                        full_url = normalize_url(href, base_url)
                        link_domain = urlparse(full_url).netloc.lower().replace("www.", "")
                        if link_domain == base_domain and is_valid_scrape_url(full_url):
                            self._edges.append((base_url, full_url))
                            urls.append(full_url)
                            if len(urls) >= limit:
                                break

                    self.log.info("playwright_fallback_urls", count=len(urls))
            except Exception as e:
                self.log.warning("playwright_fallback_failed", error=str(e))

        # Flush any edges captured by the Playwright fallback (crawl edges were
        # already persisted inside _crawl_recursive).
        await self._persist_edges(urlparse(base_url).netloc.lower().replace("www.", ""))
        return urls

    async def _try_sitemap(self, base_url: str) -> set[str]:
        """Attempt to find and parse sitemaps, including sitemap indexes."""
        import re

        all_urls: set[str] = set()

        async with httpx.AsyncClient(
            timeout=10.0, follow_redirects=True, proxy=guard_proxy_url(),
        ) as client:
            for path in SITEMAP_PATHS:
                sitemap_url = urljoin(base_url, path)
                try:
                    r = await client.get(sitemap_url)
                    if r.status_code != 200:
                        continue

                    # Check if this is a sitemap index (contains <sitemap><loc> entries)
                    child_sitemaps = re.findall(r"<sitemap>\s*<loc>(.*?)</loc>", r.text)
                    if child_sitemaps:
                        self.log.info(
                            "sitemap_index_found", path=path, children=len(child_sitemaps)
                        )
                        for child_url in child_sitemaps:
                            try:
                                cr = await client.get(child_url)
                                if cr.status_code == 200:
                                    urls = re.findall(r"<loc>(.*?)</loc>", cr.text)
                                    all_urls.update(u for u in urls if is_valid_scrape_url(u))
                            except Exception as e:
                                self.log.warning(
                                    "child_sitemap_failed", url=child_url, error=str(e),
                                )
                                continue
                    else:
                        # Regular sitemap — extract page URLs directly
                        urls = re.findall(r"<loc>(.*?)</loc>", r.text)
                        all_urls.update(u for u in urls if is_valid_scrape_url(u))

                    if all_urls:
                        self.log.info("sitemap_parsed", path=path, total_urls=len(all_urls))
                        break  # Found a working sitemap, no need to try others

                except Exception as e:
                    self.log.warning("sitemap_not_found", url=sitemap_url, error=str(e))

        return all_urls

    async def _crawl_recursive(
        self, base_url: str, limit: int, exclude: set[str] | None = None
    ) -> list[str]:
        """Recursively crawl the domain up to the limit.

        - Logs blocked pages instead of silently skipping
        - Stall detection: exits early if 3 consecutive batches find 0 new URLs
        - Reduced timeout (15s) for faster discovery
        - Updates DB with crawl progress when pool is available
        """
        parsed_base = urlparse(base_url)
        base_domain = parsed_base.netloc.lower().replace("www.", "")

        discovered: set[str] = set(exclude) if exclude else set()
        discovered.add(base_url)
        to_crawl: deque[str] = deque([base_url])
        crawled: set[str] = set()
        new_urls: list[str] = []  # Only URLs not in exclude
        blocked_count = 0
        stall_batches = 0  # Consecutive batches with zero new URLs

        # Use LightPanda for discovery (cheapest tier, just finding URLs)
        fetcher = create_fetcher(ScrapingTier.LIGHTPANDA)
        options = FetchOptions(timeout=min(self.timeout, 15000))  # 15s max for discovery
        sem = self._get_semaphore(base_domain)

        async def _fetch_with_limit(url: str):
            async with sem:
                return await fetcher.fetch(url, options)

        while to_crawl and len(new_urls) < limit:
            batch_size = min(self.max_concurrent, len(to_crawl))
            batch = [to_crawl.popleft() for _ in range(batch_size)]

            tasks = [_fetch_with_limit(u) for u in batch]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            batch_new = 0
            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    url = batch[i] if i < len(batch) else "unknown"
                    self.log.warning("crawl_fetch_error", url=url, error=str(result))
                    continue
                if result.blocked or not result.html:
                    blocked_count += 1
                    self.log.debug(
                        "crawl_blocked",
                        url=result.url if hasattr(result, "url") else "unknown",
                        status=result.status_code if hasattr(result, "status_code") else 0,
                    )
                    continue

                crawled.add(result.url)
                parser = HTMLParser(result.html)

                for a in parser.css("a[href]"):
                    href = a.attributes.get("href")
                    if not href:
                        continue

                    full_url = normalize_url(href, result.url)
                    parsed_link = urlparse(full_url)
                    link_domain = parsed_link.netloc.lower().replace("www.", "")

                    if link_domain == base_domain and is_valid_scrape_url(full_url):
                        # Capture the link-graph edge (source page -> target page)
                        self._edges.append((result.url, full_url))
                        if full_url not in discovered:
                            discovered.add(full_url)
                            if not exclude or full_url not in exclude:
                                new_urls.append(full_url)
                                batch_new += 1
                            if full_url not in crawled:
                                to_crawl.append(full_url)

                    if len(new_urls) >= limit:
                        break

            # Stall detection: only count stalls when pages were fetched successfully
            # but yielded no new URLs (graph exhausted). Blocked batches don't count.
            batch_fetched = sum(
                1 for r in results
                if not isinstance(r, Exception) and not r.blocked and r.html
            )
            if batch_new == 0 and batch_fetched > 0:
                stall_batches += 1
                if stall_batches >= 3:
                    self.log.info(
                        "crawl_stalled",
                        new_urls=len(new_urls),
                        blocked=blocked_count,
                        remaining_queue=len(to_crawl),
                    )
                    break
            elif batch_new > 0:
                stall_batches = 0

            # Update database with real-time progress
            if self.pool and self.job_id:
                try:
                    from uuid import UUID
                    await self.pool.execute(
                        "UPDATE scrape_jobs SET pages_scraped = $1 WHERE id = $2",
                        len(crawled),
                        UUID(self.job_id),
                    )
                except Exception as e:
                    self.log.warning("failed_to_update_progress", error=str(e))

            await asyncio.sleep(0.1)  # Minimal delay to avoid overwhelming

        if blocked_count > 0:
            self.log.info(
                "crawl_complete",
                new_urls=len(new_urls),
                blocked=blocked_count,
                crawled=len(crawled),
            )

        await self._persist_edges(base_domain)
        return new_urls[:limit]

    async def _persist_edges(self, domain: str) -> None:
        """Flush captured link-graph edges to page_links, then clear the buffer."""
        if not self._edges or not self.pool:
            return
        edges, self._edges = self._edges, []
        try:
            from uuid import UUID

            from src.db.queries.page_links import bulk_insert_page_links

            await bulk_insert_page_links(
                self.pool,
                job_id=UUID(self.job_id) if self.job_id else None,
                user_id=UUID(self.user_id) if self.user_id else None,
                domain=domain,
                edges=edges,
            )
            self.log.info("page_links_persisted", domain=domain, edges=len(edges))
        except Exception as e:
            self.log.warning("page_links_persist_failed", domain=domain, error=str(e))
