from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional

from ..result import ScrapeResult


class Engine(ABC):
    """One scraping backend. Every engine returns Markdown so results are comparable."""

    name: str = "base"
    cost_per_page: float = 0.0   # USD, override from config for paid engines
    concurrency: int = 4         # benchmark parallelism for this engine

    def __init__(self, **options: Any):
        self.options = options
        if "cost_per_page" in options:
            self.cost_per_page = float(options["cost_per_page"])
        if "concurrency" in options:
            self.concurrency = int(options["concurrency"])

    def available(self) -> tuple[bool, str]:
        """(usable, reason). Engines missing keys or deps report False instead of failing mid-run."""
        return True, ""

    @abstractmethod
    def scrape(self, url: str, *, timeout: float = 30, wait_selector: Optional[str] = None) -> ScrapeResult:
        ...
