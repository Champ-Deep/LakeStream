from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any, Optional


@dataclass
class ScrapeResult:
    engine: str
    url: str
    final_url: str = ""
    status: Optional[int] = None
    markdown: str = ""
    title: str = ""
    elapsed_s: float = 0.0
    cost_usd: float = 0.0
    ok: bool = False
    blocked_reason: str = ""  # "", "http_403", "challenge", "thin", "error", "robots"
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def chars(self) -> int:
        return len(self.markdown or "")

    def to_dict(self, include_markdown: bool = False) -> dict[str, Any]:
        d = asdict(self)
        d["chars"] = self.chars
        if not include_markdown:
            d.pop("markdown")
        return d


class Timer:
    def __enter__(self):
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, *exc):
        self.elapsed = round(time.perf_counter() - self.t0, 3)
        return False
