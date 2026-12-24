import re
from typing import Any

import structlog
from selectolax.parser import HTMLParser

from src.models.scraping import FetchOptions, ScrapingTier
from src.scraping.fetcher.factory import create_fetcher
from src.scraping.parser.markdown import html_to_markdown
from src.services.escalation import EscalationService, fetch_through_tier_chain

log = structlog.get_logger()


class ScraperService:
    """Firecrawl-level native scraper for high-quality Markdown extraction."""

    def __init__(self, escalation_service: EscalationService | None = None):
        self.escalation = escalation_service
        self.log = log.bind(service="ScraperService")

    async def scrape(
        self,
        url: str,
        tier: ScrapingTier | None = None,
        only_main_content: bool = True,
        proxy_available: bool | None = None,
        start: ScrapingTier | None = None,
        engine: str | None = None,
        keep_html: bool = False,
    ) -> dict[str, Any]:
        """Scrape a page and return Markdown + Metadata.

        ``proxy_available=False`` keeps the paid proxy tier out of the chain.
        ``start`` and ``engine`` skip the cheaper ways on a site where they are known to fail.
        ``keep_html`` adds the page's own HTML.
        """
        domain = re.sub(r"^https?://(www\.)?", "", url).split("/")[0]

        if self.escalation:
            # Use the single authoritative escalation loop
            result = await self.escalation.fetch_with_escalation(url, domain)
        elif tier:
            # Explicit tier: fetch at exactly that tier.
            result = await create_fetcher(tier).fetch(url, FetchOptions())
        else:
            # No tier and no escalation service: cheapest tier first, then up.
            result = await fetch_through_tier_chain(
                url, FetchOptions(engine=engine), proxy_available, start)

        blocked = result.blocked or result.captcha_detected
        if not result.html:
            out: dict[str, Any] = {
                "markdown": "", "metadata": {}, "success": False, "error": "No content found",
                "tier_used": result.tier_used.value, "status_code": result.status_code,
                "blocked": blocked, "engine": result.engine,
            }
            if result.facts:  # visual tier: a wall/failure is an explicit status, not silence
                out.update(facts=result.facts, error=result.facts.get("reason"))
            return out

        # 4. Extract Main Content & Metadata
        parser = HTMLParser(result.html)
        metadata = self._extract_metadata(parser, url)

        content_node = parser.body
        if only_main_content:
            content_node = self._find_main_content(parser)

        # 5. Convert to Markdown
        markdown = self._html_to_markdown(content_node.html) if content_node else ""

        out = {
            "markdown": markdown,
            "metadata": metadata,
            "success": True,
            "tier_used": result.tier_used.value,
            "status_code": result.status_code,
            "blocked": blocked,
            "engine": result.engine,
        }
        if keep_html:
            out["html"] = result.html
        if result.facts:  # visual tier: cited facts travel with the markdown
            out["facts"] = result.facts
        return out

    def _find_main_content(self, parser: HTMLParser) -> Any:
        """Find the main content area, stripping noise."""
        selectors = [
            "main",
            "article",
            "[role='main']",
            "#content",
            ".content",
            ".post-content",
            ".entry-content",
            ".main-content",
            "#main-content",
        ]

        for selector in selectors:
            node = parser.css_first(selector)
            if node:
                for noise in node.css("nav, footer, header, aside, .sidebar, .ads, script, style"):
                    noise.decompose()
                return node

        # Fallback: remove global noise and return body
        body = parser.body
        if body:
            for noise in body.css("nav, footer, header, aside, .sidebar, .ads, script, style"):
                noise.decompose()
        return body

    def _html_to_markdown(self, html: str) -> str:
        """Convert HTML to clean Markdown (main content already isolated)."""
        return html_to_markdown(html, find_main=False)

    def _extract_metadata(self, parser: HTMLParser, url: str) -> dict[str, Any]:
        """Extract OG, Schema, and meta tags."""
        meta = {
            "url": url,
            "title": "",
            "description": "",
            "og_title": "",
            "og_description": "",
            "og_image": "",
            "canonical": "",
            "author": "",
        }

        title_node = parser.css_first("title")
        if title_node:
            meta["title"] = title_node.text().strip()

        # Meta tags
        for m in parser.css("meta"):
            name = (m.attributes.get("name") or "").lower()
            prop = (m.attributes.get("property") or "").lower()
            content = m.attributes.get("content") or ""

            if name == "description":
                meta["description"] = content
            elif prop == "og:title":
                meta["og_title"] = content
            elif prop == "og:description":
                meta["og_description"] = content
            elif prop == "og:image":
                meta["og_image"] = content
            elif name == "author":
                meta["author"] = content

        link_canonical = parser.css_first("link[rel='canonical']")
        if link_canonical:
            meta["canonical"] = link_canonical.attributes.get("href") or ""

        return meta
