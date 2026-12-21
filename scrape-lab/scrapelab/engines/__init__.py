from __future__ import annotations

from typing import Any

from .base import Engine
from .firecrawl_engine import FirecrawlEngine
from .lakestream import LakeStreamEngine
from .scrapling_engines import ScraplingHTTP, ScraplingStealth

REGISTRY: dict[str, type[Engine]] = {
    "scrapling_http": ScraplingHTTP,
    "scrapling_stealth": ScraplingStealth,
    "lakestream": LakeStreamEngine,
    "firecrawl": FirecrawlEngine,
}


def build_engines(engine_cfg: dict[str, dict[str, Any]] | None = None) -> dict[str, Engine]:
    engine_cfg = engine_cfg or {}
    out: dict[str, Engine] = {}
    for name, cls in REGISTRY.items():
        opts = engine_cfg.get(name) or {}
        if opts.get("enabled", True) is False:
            continue
        out[name] = cls(**{k: v for k, v in opts.items() if k != "enabled"})
    return out


__all__ = ["Engine", "REGISTRY", "build_engines"]
