"""Unit tests for POST /api/scrape/page (synchronous single-page scrape)."""

import pytest

from src.api.routes import scrape as scrape_routes


class FakeRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class FakeScraper:
    calls: list = []

    def __init__(self, escalation_service=None):
        self.escalation = escalation_service

    async def scrape(self, url, tier=None, only_main_content=True):
        FakeScraper.calls.append((url, tier, only_main_content))
        if "empty" in url:
            return {"markdown": "", "metadata": {}, "success": False, "error": "No content found"}
        return {
            "markdown": "# Acme\n\nWe build pipelines.",
            "metadata": {"title": "Acme", "og_title": "Acme Corp"},
            "success": True,
            "tier_used": "playwright",
            "status_code": 200,
        }


@pytest.fixture(autouse=True)
def fake_scraper(monkeypatch):
    import src.services.scraper as scraper_mod

    FakeScraper.calls = []
    monkeypatch.setattr(scraper_mod, "ScraperService", FakeScraper)


async def test_returns_markdown_in_firecrawl_shape():
    out = await scrape_routes.scrape_page(FakeRequest({"url": "https://acme.com", "escalate": False}))
    assert out["success"] is True
    assert out["data"]["markdown"].startswith("# Acme")
    assert out["data"]["title"] == "Acme Corp"
    assert out["data"]["status_code"] == 200
    assert out["data"]["tier_used"] == "playwright"
    assert isinstance(out["data"]["duration_ms"], int)


async def test_forced_tier_is_passed_through():
    await scrape_routes.scrape_page(FakeRequest({"url": "https://acme.com", "tier": "lightpanda", "escalate": False}))
    assert FakeScraper.calls[-1][1].value == "lightpanda"


async def test_rejects_missing_url_and_bad_tier():
    assert (await scrape_routes.scrape_page(FakeRequest({})))["success"] is False
    out = await scrape_routes.scrape_page(FakeRequest({"url": "https://acme.com", "tier": "warp"}))
    assert out["success"] is False and "lightpanda" in out["error"]


async def test_reports_failure():
    out = await scrape_routes.scrape_page(FakeRequest({"url": "https://empty.com", "escalate": False}))
    assert out["success"] is False and out["error"] == "No content found"
