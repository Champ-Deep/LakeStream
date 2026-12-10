"""ChampSet adapter: stateless domain-in, rows-out, and the fixes it relies on.

Runs offline against tests/fixtures/wordpress_site (a small WordPress-style
site): every fetch is served from those files, so no network, DB or Redis.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest
from fastapi import HTTPException

from src.models.scraping import FetchResult, ScrapingTier
from src.scraping.fetcher.base import BaseFetcher

SITE = Path(__file__).resolve().parents[2] / "fixtures" / "wordpress_site"
DOMAIN = "acme-fixture.test"


def _page(url: str) -> str | None:
    path = urlparse(url).path.strip("/")
    f = SITE / path / "index.html" if path else SITE / "index.html"
    return f.read_text() if f.exists() else None


class _SiteFetcher:
    """Serves the fixture site; records which tier was asked."""

    def __init__(self, tier: ScrapingTier, calls: list):
        self.tier = tier
        self.calls = calls

    async def fetch(self, url, options=None):
        self.calls.append((self.tier, url))
        html = _page(url)
        return FetchResult(
            url=url, status_code=200 if html else 404, html=html or "",
            tier_used=self.tier, cost_usd=0.001, duration_ms=1, blocked=html is None,
        )


CLASSIFIED = [
    {"url": f"https://{DOMAIN}/", "data_type": "page", "confidence": 1.0},
    {"url": f"https://{DOMAIN}/blog", "data_type": "blog_url", "confidence": 0.8},
    {"url": f"https://{DOMAIN}/about", "data_type": "contact", "confidence": 0.8},
    {"url": f"https://{DOMAIN}/contact", "data_type": "contact", "confidence": 0.8},
    {"url": f"https://{DOMAIN}/pricing", "data_type": "pricing", "confidence": 0.8},
]


@pytest.fixture
def offline_site():
    calls: list = []
    with (
        patch("src.services.escalation.create_fetcher",
              side_effect=lambda tier: _SiteFetcher(tier, calls)),
        patch("src.workers.domain_mapper.DomainMapperWorker.execute",
              new=AsyncMock(return_value=[dict(c) for c in CLASSIFIED])),
        patch("src.workers.content_worker.ContentWorker._get_domain_intel",
              new=AsyncMock(return_value=({}, ""))),
    ):
        yield calls


class TestIngestDomain:
    @pytest.mark.asyncio
    async def test_wordpress_template_turns_the_site_into_rows(self, offline_site):
        from src.adapter.champset import ingest_domain

        out = await ingest_domain(DOMAIN, template="wordpress", max_pages=20)

        assert out["timed_out"] is False
        counts = out["counts"]
        assert counts["article"] == 3  # three posts, each once (no slash duplicates)
        assert counts["contact"] == 3  # two people + the company inbox
        assert counts["pricing"] == 2
        assert counts["tech_stack"] >= 1
        assert out["row_count"] == len(out["rows"])
        assert out["cost_usd"] > 0

        articles = {r["title"]: r for r in out["rows"] if r["data_type"] == "article"}
        assert articles["How B2B Teams Use Intent Data"]["published_date"] == "2026-11-02"
        assert articles["How B2B Teams Use Intent Data"]["author"] == "Priya Raman"
        people = {r["title"] for r in out["rows"] if r["data_type"] == "contact"}
        assert {"Sarah Chen", "Rahul Verma", "Company contact"} <= people
        plans = {(r["plan_name"], r["price"]) for r in out["rows"] if r["data_type"] == "pricing"}
        assert plans == {("Starter", "$99"), ("Growth", "$499")}
        tech = next(r for r in out["rows"] if r["data_type"] == "tech_stack")
        assert tech["platform"] == "WordPress"
        # Every row has the same columns as the CSV export.
        assert all(set(r) == set(out["columns"]) for r in out["rows"])

    @pytest.mark.asyncio
    async def test_no_tier_given_starts_at_the_cheap_tier(self, offline_site):
        from src.adapter.champset import ingest_domain

        await ingest_domain(DOMAIN, max_pages=5)
        assert offline_site, "no fetch happened"
        assert {tier for tier, _ in offline_site} == {ScrapingTier.LIGHTPANDA}

    @pytest.mark.asyncio
    async def test_content_is_left_out_unless_asked(self, offline_site):
        from src.adapter.champset import ingest_domain

        out = await ingest_domain(DOMAIN, max_pages=5, data_types=["article", "blog_url"])
        assert all(r["content"] == "" for r in out["rows"])

    @pytest.mark.asyncio
    async def test_rejects_unknown_template_and_bad_domain(self):
        from src.adapter.champset import ingest_domain

        with pytest.raises(ValueError, match="Unknown template"):
            await ingest_domain(DOMAIN, template="nope")
        with pytest.raises(ValueError, match="domain"):
            await ingest_domain("localhost")


class TestFetchPage:
    @pytest.mark.asyncio
    async def test_matches_champset_fetch_contract(self, offline_site):
        from src.adapter.champset import fetch_page

        out = await fetch_page(f"https://{DOMAIN}/pricing")
        assert out["success"] is True
        assert out["title"] == "Pricing | Acme Data"
        assert "Starter" in out["text"] and out["text"] == out["markdown"]
        assert out["tier_used"] == "lightpanda"


class TestTierChain:
    @pytest.mark.asyncio
    async def test_escalates_past_a_blocked_and_a_broken_tier(self):
        from src.services import escalation

        ok = FetchResult(url="u", status_code=200, html="<p>x</p>" * 200,
                         tier_used=ScrapingTier.PLAYWRIGHT_PROXY, cost_usd=0, duration_ms=1)
        blocked = ok.model_copy(update={"blocked": True, "tier_used": ScrapingTier.LIGHTPANDA})

        def factory(tier):
            f = MagicMock()
            if tier == ScrapingTier.LIGHTPANDA:
                f.fetch = AsyncMock(return_value=blocked)
            elif tier == ScrapingTier.PLAYWRIGHT:
                f.fetch = AsyncMock(side_effect=RuntimeError("no browser"))
            else:
                f.fetch = AsyncMock(return_value=ok)
            return f

        with (
            patch("src.services.escalation.create_fetcher", side_effect=factory),
            patch("src.services.escalation.get_settings") as s,
        ):
            s.return_value.lightpanda_ws_url = ""
            s.return_value.enable_go_fetchers = False
            result = await escalation.fetch_through_tier_chain("u", proxy_available=True)
        assert result.tier_used == ScrapingTier.PLAYWRIGHT_PROXY


class TestJsShell:
    def test_empty_spa_mount_is_a_shell(self):
        html = '<html><body><div id="root"></div><script src="/app.js"></script></body></html>'
        assert BaseFetcher.looks_like_js_shell(html) is True

    def test_real_page_with_a_mount_is_not(self):
        body = "<p>" + "Real readable words. " * 30 + "</p>"
        html = f'<html><body><div id="app"></div>{body}</body></html>'
        assert BaseFetcher.looks_like_js_shell(html) is False

    def test_server_rendered_page_is_not(self):
        assert BaseFetcher.looks_like_js_shell(_page(f"https://{DOMAIN}/pricing")) is False


class TestExtractionFixes:
    def test_publish_date_from_time_tag_and_meta(self):
        from src.workers.extractors import _page_date, parse_published_date

        assert parse_published_date("2026-11-02T09:00:00+00:00") == date(2026, 11, 2)
        assert parse_published_date("not a date") is None
        html = '<meta property="article:published_time" content="2025-01-31T10:00:00Z">'
        assert parse_published_date(_page_date(html)) == date(2025, 1, 31)

    def test_record_key_separates_people_and_plans_on_one_page(self):
        from src.db.queries.scraped_data import record_key

        a = {"data_type": "contact", "title": "Sarah Chen", "metadata": {}}
        b = {"data_type": "contact", "title": "Rahul Verma", "metadata": {}}
        assert record_key(a) != record_key(b)
        assert record_key({"data_type": "pricing", "metadata": {"plan_name": "Growth"}}) == "growth"
        assert record_key({"data_type": "article", "title": "x", "metadata": {}}) == ""

    def test_contact_page_keeps_company_inbox_and_phone(self):
        from src.scraping.parser.contact_parser import ContactParser

        people = ContactParser(_page(f"https://{DOMAIN}/contact"), "u").extract_people()
        assert people == [{
            "email": "hello@acme-fixture.test",
            "phone": "+1 (415) 555-0142",
            "source": "company_contact",
        }]


class TestAuth:
    @pytest.mark.asyncio
    async def test_adapter_routes_refuse_anonymous_callers(self):
        from src.api.routes import champset

        request = MagicMock()
        request.state = MagicMock(spec=[])  # no org_id on the request
        with pytest.raises(HTTPException) as e:
            await champset.fetch(champset.FetchInput(url="https://example.com"), request)
        assert e.value.status_code == 401
        with pytest.raises(HTTPException) as e:
            await champset.rows(champset.RowsInput(domain="example.com"), request)
        assert e.value.status_code == 401
