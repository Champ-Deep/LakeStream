"""What the scraper gives as the text of a page."""

import pytest

from src.models.scraping import FetchResult, ScrapingTier
from src.services import scraper

BOOKS = "".join(f"<article><h3>Book number {n}</h3><p>£{n}.00</p></article>" for n in range(20))
POST = "<article><h1>One post</h1><p>" + "Long story. " * 40 + "</p></article>"


@pytest.mark.parametrize("body, has, has_not", [
    (BOOKS, ["Book number 0", "Book number 19"], []),
    (f"<main></main>{BOOKS}", ["Book number 19"], []),
    (f"<nav>Menu</nav>{POST}<div>Read more</div><footer>Imprint</footer>",
     ["One post", "Long story."], ["Menu", "Read more", "Imprint"]),
])
async def test_the_text_is_that_of_the_whole_list_or_of_the_one_article(
        monkeypatch, body, has, has_not):
    async def fetch(url, *_):
        return FetchResult(url=url, html=f"<html><body>{body}</body></html>", status_code=200,
                           tier_used=ScrapingTier.LIGHTPANDA, cost_usd=0, duration_ms=1)

    monkeypatch.setattr(scraper, "fetch_through_tier_chain", fetch)
    text = (await scraper.ScraperService().scrape("https://books.example/"))["markdown"]
    assert all(part in text for part in has)
    assert not any(part in text for part in has_not)
