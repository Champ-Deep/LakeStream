"""The production path: try the cheapest engine that can do the job, escalate on block, remember per domain.

Default ladder:  scrapling_http -> lakestream -> scrapling_stealth -> firecrawl
                 (free, ~0.5s)     (in-house)    (free, ~5-15s)        (paid, hardest sites)

Per-domain memory: once a domain needed tier N, later requests start at tier N for `memory_ttl_days`,
so we don't pay the failed cheap attempts again on every page of a hard site.
"""
from __future__ import annotations

import sqlite3
import threading
import time
import urllib.robotparser
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from .detect import assess
from .engines import Engine, build_engines
from .result import ScrapeResult

DEFAULT_LADDER = ["scrapling_http", "lakestream", "scrapling_stealth", "firecrawl"]


class DomainMemory:
    def __init__(self, path: str | Path, ttl_days: float = 14):
        self.path, self.ttl = str(path), ttl_days * 86400
        self._lock = threading.Lock()
        with self._conn() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS domain_engine (domain TEXT PRIMARY KEY, engine TEXT, updated REAL)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS attempts (ts REAL, domain TEXT, url TEXT, engine TEXT, ok INT, "
                "reason TEXT, status INT, elapsed REAL, chars INT, cost REAL)"
            )

    def _conn(self):
        return sqlite3.connect(self.path, timeout=10)

    def get(self, domain: str) -> Optional[str]:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT engine, updated FROM domain_engine WHERE domain=?", (domain,)).fetchone()
        if row and time.time() - row[1] < self.ttl:
            return row[0]
        return None

    def set(self, domain: str, engine: str):
        with self._lock, self._conn() as c:
            c.execute("INSERT OR REPLACE INTO domain_engine VALUES (?,?,?)", (domain, engine, time.time()))

    def log(self, domain: str, r: ScrapeResult):
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?,?,?)",
                (time.time(), domain, r.url, r.engine, int(r.ok), r.blocked_reason, r.status, r.elapsed_s, r.chars, r.cost_usd),
            )

    def stats(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT engine, COUNT(*), SUM(ok), AVG(elapsed), SUM(cost) FROM attempts GROUP BY engine"
            ).fetchall()
        return [
            {"engine": e, "attempts": n, "success_rate": round((s or 0) / n, 3), "avg_s": round(a or 0, 2), "cost_usd": round(c or 0, 4)}
            for e, n, s, a, c in rows
        ]


class Router:
    def __init__(self, cfg: dict[str, Any] | None = None, engines: dict[str, Engine] | None = None):
        cfg = cfg or {}
        rc = cfg.get("router", {})
        self.engines = engines if engines is not None else build_engines(cfg.get("engines"))
        self.ladder = [e for e in rc.get("ladder", DEFAULT_LADDER) if e in self.engines]
        self.min_chars = rc.get("min_chars", 400)
        self.respect_robots = rc.get("respect_robots", True)
        self.user_agent = rc.get("user_agent", "scrape-lab")
        self.max_cost_per_url = rc.get("max_cost_per_url", 0.01)
        self.domain_overrides: dict[str, str] = rc.get("domain_overrides", {})  # e.g. {"g2.com": "firecrawl"}
        mem_path = rc.get("memory_db", str(Path(__file__).resolve().parent.parent / "results" / "router_memory.sqlite"))
        Path(mem_path).parent.mkdir(parents=True, exist_ok=True)
        self.memory = DomainMemory(mem_path, rc.get("memory_ttl_days", 14))
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._unavailable = {n: why for n, e in self.engines.items() for ok, why in [e.available()] if not ok}

    # robots.txt ---------------------------------------------------------
    def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = urllib.robotparser.RobotFileParser(base + "/robots.txt")
            try:
                rp.read()
            except Exception:
                rp = None  # unreachable robots.txt: treat as allowed
            self._robots[base] = rp
        rp = self._robots[base]
        return True if rp is None else rp.can_fetch(self.user_agent, url)

    # main entry -----------------------------------------------------------
    def plan(self, url: str) -> list[str]:
        domain = _domain(url)
        ladder = [e for e in self.ladder if e not in self._unavailable]
        forced = self.domain_overrides.get(domain)
        if forced and forced in ladder:
            return [forced] + [e for e in ladder if e != forced]
        learned = self.memory.get(domain)
        if learned in ladder:
            return ladder[ladder.index(learned):]
        return ladder

    def scrape(self, url: str, *, engine: str | None = None, wait_selector: str | None = None, timeout: float = 45) -> dict[str, Any]:
        domain = _domain(url)
        if not self.allowed(url):
            r = ScrapeResult(engine="router", url=url, blocked_reason="robots", error="Disallowed by robots.txt")
            return {"result": r, "attempts": [r.to_dict()]}
        order = [engine] if engine else self.plan(url)
        attempts, spent, best = [], 0.0, None
        for name in order:
            eng = self.engines.get(name)
            if eng is None or name in self._unavailable:
                continue
            if spent + eng.cost_per_page > self.max_cost_per_url and attempts:
                break
            r = assess(eng.scrape(url, timeout=timeout, wait_selector=wait_selector), self.min_chars)
            spent += r.cost_usd
            self.memory.log(domain, r)
            attempts.append(r.to_dict())
            if best is None or (r.ok and not best.ok) or (r.ok == best.ok and r.chars > best.chars):
                best = r
            if r.ok:
                if not engine:
                    self.memory.set(domain, name)
                break
        if best is None:
            best = ScrapeResult(engine="router", url=url, error="No engine available: " + "; ".join(f"{k}: {v}" for k, v in self._unavailable.items()), blocked_reason="error")
        return {"result": best, "attempts": attempts, "cost_usd": round(spent, 5)}

    def status(self) -> dict[str, Any]:
        return {
            "ladder": self.ladder,
            "unavailable": self._unavailable,
            "domain_overrides": self.domain_overrides,
            "stats": self.memory.stats(),
        }


def _domain(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host
