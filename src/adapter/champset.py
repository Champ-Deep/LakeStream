"""ChampSet ingestion adapter: a URL or a domain in, text or rows out.

ChampSet (Champ-Deep/ChampSet) calls LakeStream in two ways:

* ``fetch_page``: one URL in, readable text out. Matches the contract of
  ChampSet's ``fetchWithLakestream`` provider (POST {url}, reply {title, text}),
  so ChampSet can point LAKESTREAM_FETCH_URL at ``/api/champset/fetch``.
* ``ingest_domain``: a domain and a template in, flat rows out (articles,
  contacts, pricing plans, tech stack, pages), one dict per row with the same
  columns as LakeStream's CSV export.

Both are stateless: no Postgres, no Redis, no job queue. Every fetch walks the
tier chain cheapest first (plain HTTP, then a browser, then a proxy) without
reading or writing domain history, so one container can serve ChampSet on its
own. The job pipeline (``/api/scrape/execute``) is unchanged for the dashboard.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import Counter
from typing import Any
from uuid import UUID, uuid4

import structlog

from src.models.scraped_data import ScrapedData
from src.models.scraping import ScrapingTier
from src.models.template import TemplateConfig
from src.services.csv_export import CSV_FIELDNAMES, _row_for_item
from src.workers.content_worker import ContentWorker

log = structlog.get_logger()

DEFAULT_DATA_TYPES = ["blog_url", "article", "contact", "tech_stack", "resource", "pricing"]
MAX_PAGES_LIMIT = 100
DEFAULT_MAX_PAGES = 25
DEFAULT_TIMEOUT_SECONDS = 180


class _CollectingContentWorker(ContentWorker):
    """ContentWorker that keeps records in memory instead of writing to Postgres."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.collected: list[dict[str, Any]] = []

    async def export_results(self, data: list[dict[str, Any]]) -> int:
        self.collected.extend(data)
        return len(data)


def _tier(value: str | None) -> ScrapingTier | None:
    if not value:
        return None
    try:
        return ScrapingTier(value)
    except ValueError as e:
        valid = ", ".join(t.value for t in ScrapingTier)
        raise ValueError(f"Unknown tier '{value}' (valid: {valid})") from e


async def fetch_page(
    url: str, tier: str | None = None, max_chars: int | None = None,
) -> dict[str, Any]:
    """One URL in, readable text out (ChampSet fetch provider contract)."""
    from src.scraping.parser.markdown import content_hash
    from src.services.scraper import ScraperService
    from src.utils.egress import ResolveError, ensure_safe_url

    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    # A refused address is the caller's mistake (422); a dead name is just a failed fetch.
    with contextlib.suppress(ResolveError):
        await ensure_safe_url(url)
    result = await ScraperService().scrape(url, tier=_tier(tier), only_main_content=True)
    markdown = result.get("markdown") or ""
    if max_chars:
        markdown = markdown[: int(max_chars)]
    meta = result.get("metadata") or {}
    return {
        "success": bool(result.get("success")) and bool(markdown.strip()),
        "url": url,
        "title": meta.get("title") or None,
        # ChampSet reads text, then markdown, then content: all three carry it.
        "text": markdown,
        "markdown": markdown,
        "metadata": meta,
        "tier_used": result.get("tier_used"),
        "status_code": result.get("status_code"),
        "content_hash": content_hash(markdown) if markdown else None,
        "error": None if markdown.strip() else (result.get("error") or "No readable text"),
    }


def _template_for(template_id: str | None) -> TemplateConfig | None:
    from src.templates.registry import get_template

    if not template_id or template_id == "auto":
        return None
    config = get_template(template_id)
    if config is None:
        raise ValueError(f"Unknown template '{template_id}'")
    return config


async def ingest_domain(
    domain: str,
    *,
    template: str | None = "auto",
    data_types: list[str] | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
    tier: str | None = None,
    include_content: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """A domain and a template in, flat rows out. No database or queue."""
    from src.workers.domain_mapper import DomainMapperWorker

    domain = domain.strip().lower()
    for prefix in ("https://", "http://"):
        if domain.startswith(prefix):
            domain = domain[len(prefix):]
    domain = domain.split("/")[0]
    if not domain or "." not in domain:
        raise ValueError("domain must look like example.com")
    max_pages = max(1, min(int(max_pages), MAX_PAGES_LIMIT))
    data_types = data_types or list(DEFAULT_DATA_TYPES)
    template_config = _template_for(template)
    tier_override = _tier(tier)

    job_id = str(uuid4())
    started = time.monotonic()
    cost = 0.0

    async def _run() -> tuple[list[dict[str, Any]], int]:
        nonlocal cost
        mapper = DomainMapperWorker(domain=domain, job_id=job_id, pool=None)
        classified = await mapper.execute(max_pages=max_pages)
        homepage = f"https://{domain}"
        if "tech_stack" in data_types and not any(
            c["url"].rstrip("/") == homepage for c in classified
        ):
            classified.insert(0, {"url": homepage, "data_type": "page", "confidence": 1.0})
        classified = classified[:max_pages]
        worker = _CollectingContentWorker(
            domain=domain, job_id=job_id, pool=None, template=template_config,
            tier_override=tier_override.value if tier_override else None,
        )
        await worker.execute(classified, data_types)
        cost = worker.cost_usd
        return worker.collected, len(classified)

    timed_out = False
    try:
        records, pages = await asyncio.wait_for(_run(), timeout=timeout_seconds)
    except TimeoutError:
        timed_out = True
        records, pages = [], 0
        log.warning("champset_ingest_timeout", domain=domain, timeout=timeout_seconds)

    rows = [_flatten(rec, job_id, domain, include_content) for rec in records]
    counts = Counter(r["data_type"] for r in rows)
    return {
        "domain": domain,
        "template": template or "auto",
        "data_types": data_types,
        "pages_requested": max_pages,
        "pages_fetched": pages,
        "row_count": len(rows),
        "counts": dict(sorted(counts.items())),
        "columns": list(CSV_FIELDNAMES),
        "rows": rows,
        "cost_usd": round(cost, 6),
        "timed_out": timed_out,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


def _flatten(
    rec: dict[str, Any], job_id: str, domain: str, include_content: bool,
) -> dict[str, Any]:
    """One record -> one flat row with LakeStream's CSV export columns."""
    from datetime import UTC, datetime

    item = ScrapedData(
        id=uuid4(),
        job_id=UUID(job_id),
        domain=rec.get("domain") or domain,
        data_type=rec["data_type"],
        url=rec.get("url"),
        title=rec.get("title"),
        published_date=rec.get("published_date"),
        metadata=rec.get("metadata") or {},
        scraped_at=datetime.now(UTC),
    )
    row = _row_for_item(item)
    row["data_type"] = str(item.data_type.value if hasattr(item.data_type, "value")
                           else item.data_type)
    if not include_content:
        row["content"] = ""
    return row
