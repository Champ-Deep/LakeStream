import asyncio
from abc import ABC, abstractmethod
from urllib.parse import urlparse
from uuid import UUID

import httpx
import structlog

from src.models.scraped_data import ScrapedData
from src.models.scraping import FetchOptions, FetchResult, ScrapingTier
from src.models.template import TemplateConfig
from src.scraping.fetcher.factory import create_fetcher
from src.services.rate_limiter import RateLimiter
from src.utils.retry import retry_async
from src.workers.job_lifecycle import JobLifecycle

_RETRY_ON = (
    ConnectionError, TimeoutError, OSError,
    httpx.TimeoutException, asyncio.TimeoutError,
)


class BaseWorker(ABC):
    def __init__(
        self,
        domain: str,
        job_id: str,
        template: TemplateConfig | None = None,
        pool: object | None = None,
        org_id: str | None = None,
        user_id: str | None = None,
        tier_override: str | None = None,
        proxy_url: str | None = None,
        region: str | None = None,
        raw_only: bool = False,
        llm_mode: str = "off",
        extraction_schema: dict | None = None,
        extraction_mode: str = "css",
        force_refresh: bool = False,
        capture_screenshot: bool = False,
        tech_stack_wappalyzer: bool = False,
        tech_stack_llm_fallback: bool = False,
    ):
        self.domain = domain
        self.job_id = job_id
        self.template = template
        self._pool = pool
        self.org_id = org_id
        self.user_id = user_id
        self._tier_override = ScrapingTier(tier_override) if tier_override else None
        self.proxy_url = proxy_url or ""
        self.region = region
        self.raw_only = raw_only
        self.llm_mode = llm_mode  # "off" | "fallback" | "only"
        self.extraction_schema = extraction_schema  # custom CSS/AI schema (dict) or None
        self.extraction_mode = extraction_mode  # "css" | "ai" | "auto"
        self.force_refresh = force_refresh  # bypass content cache (Phase 2)
        self.capture_screenshot = capture_screenshot  # per-page screenshot (Phase 3)
        self.tech_stack_wappalyzer = tech_stack_wappalyzer  # kept for older callers, no effect
        self.tech_stack_llm_fallback = tech_stack_llm_fallback  # add-on: LLM guess when nothing detected
        self.log = structlog.get_logger().bind(
            worker=self.__class__.__name__, domain=domain, job_id=job_id
        )
        self._rate_limiter = RateLimiter()
        self.cost_usd = 0.0  # sum of every fetch's tier cost, for the job row
        self._lifecycle = JobLifecycle(pool, job_id, logger=self.log)

        if pool is not None:
            from src.services.escalation import EscalationService

            self._escalation = EscalationService(pool)
        else:
            self._escalation = None  # type: ignore[assignment]

    async def heartbeat(self) -> None:
        """Update heartbeat timestamp to signal the job is still active.

        Throttled to at most once per 30 seconds (see
        ``JobLifecycle.heartbeat`` / ``DEFAULT_HEARTBEAT_MIN_INTERVAL_SECONDS``)
        to avoid excessive DB writes. Delegates to ``JobLifecycle`` so this
        time-based throttling behavior is shared, byte-for-byte, with
        non-``BaseWorker`` workers like ``DomainMapperWorker``.
        """
        await self._lifecycle.heartbeat()

    @abstractmethod
    async def execute(self, urls: list[str]) -> list[ScrapedData]: ...

    async def fetch_page(self, url: str, options: FetchOptions | None = None) -> FetchResult:
        """Fetch a page with automatic tier escalation, rate limiting, and cost tracking.

        If tier_override is set, uses that tier directly (no escalation).
        Injects org-level proxy_url into options when available.
        """
        # Signal that the job is still alive before each fetch
        await self.heartbeat()

        options = options or FetchOptions()
        if self.proxy_url:
            options.proxy_url = self.proxy_url
        options.session_owner = self.org_id
        if self.region:
            options.region = self.region
        if self.capture_screenshot:
            options.capture_screenshot = True

        domain = urlparse(url).netloc or self.domain

        # If tier override is set, use it directly (no escalation)
        if self._tier_override:
            await self._rate_limiter.wait(domain)
            fetcher = create_fetcher(self._tier_override)
            result = await retry_async(
                fetcher.fetch,
                url,
                options,
                max_retries=2,
                base_delay=2.0,
                retry_on=_RETRY_ON,
            )
            self._rate_limiter.report_result(domain, result.status_code)
            self.log.info(
                "fetch_tier_override",
                url=url,
                tier=self._tier_override.value,
                status=result.status_code,
            )
            self.cost_usd += result.cost_usd or 0.0
            return result

        if self._escalation is None:
            # No DB pool (stateless run): same cheapest-first chain, no history.
            from src.services.escalation import fetch_through_tier_chain

            await self._rate_limiter.wait(domain)
            result = await fetch_through_tier_chain(
                url, options, proxy_available=bool(self.proxy_url) or None,
            )
            self._rate_limiter.report_result(domain, result.status_code)
            self.cost_usd += result.cost_usd or 0.0
            return result

        proxy_available = bool(self.proxy_url)
        await self._rate_limiter.wait(domain)
        result = await self._escalation.fetch_with_escalation(
            url, domain, options=options, proxy_available=proxy_available,
        )
        self._rate_limiter.report_result(domain, result.status_code)
        self.cost_usd += result.cost_usd or 0.0
        return result

    async def export_results(self, data: list[dict]) -> int:
        from src.db.pool import get_pool
        from src.db.queries.scraped_data import batch_insert_scraped_data

        # Inject org_id and user_id into each record if the worker has them
        if self.org_id:
            org_uuid = UUID(self.org_id) if isinstance(self.org_id, str) else self.org_id
            for rec in data:
                rec.setdefault("org_id", org_uuid)
        if self.user_id:
            user_uuid = UUID(self.user_id) if isinstance(self.user_id, str) else self.user_id
            for rec in data:
                rec.setdefault("user_id", user_uuid)

        pool = self._pool or await get_pool()
        try:
            return await batch_insert_scraped_data(pool, data)  # type: ignore[arg-type]
        except Exception as e:
            self.log.error(
                "db_insert_failed",
                record_count=len(data),
                domain=self.domain,
                error=str(e),
            )
            raise
