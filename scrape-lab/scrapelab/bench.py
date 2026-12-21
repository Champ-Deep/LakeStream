"""Run every engine (and the router) over a suite of URLs and score them side by side."""
from __future__ import annotations

import json
import statistics
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import yaml

from .detect import assess, recall
from .engines import Engine
from .router import Router


def load_suite(path: str | Path) -> list[dict[str, Any]]:
    with open(path) as f:
        data = yaml.safe_load(f)
    cases = data["cases"] if isinstance(data, dict) else data
    for i, c in enumerate(cases):
        c.setdefault("id", f"case{i}")
        c.setdefault("category", "general")
        c.setdefault("expect", [])
    return cases


def _run_case(engine: Engine | Router, name: str, case: dict, min_chars: int, timeout: float) -> dict:
    if isinstance(engine, Router):
        out = engine.scrape(case["url"], wait_selector=case.get("wait_selector"), timeout=timeout)
        r = out["result"]
        extra = {"router_path": [a["engine"] for a in out["attempts"]], "cost_usd": out.get("cost_usd", 0)}
    else:
        r = assess(engine.scrape(case["url"], timeout=timeout, wait_selector=case.get("wait_selector")), case.get("min_chars", min_chars))
        extra = {}
    row = {
        "engine": name,
        "case": case["id"],
        "category": case["category"],
        "url": case["url"],
        "ok": r.ok,
        "blocked_reason": r.blocked_reason,
        "status": r.status,
        "elapsed_s": r.elapsed_s,
        "chars": r.chars,
        "recall": recall(r.markdown, case["expect"]) if r.ok else 0.0,
        "cost_usd": r.cost_usd,
        "error": r.error[:200],
        "served_by": r.engine,
        "sample": (r.markdown or "")[:400],
    }
    row.update(extra)
    return row


def run(cases: list[dict], engines: dict[str, Engine], router: Router | None, *, repeats: int = 1,
        min_chars: int = 400, timeout: float = 45, out_dir: str | Path = "results",
        progress=print) -> Path:
    out = Path(out_dir) / time.strftime("run-%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    targets: dict[str, Engine | Router] = {}
    for n, e in engines.items():
        ok, why = e.available()
        if ok:
            targets[n] = e
        else:
            progress(f"  skip {n}: {why}")
    if router is not None:
        targets["router"] = router
        # Same rules for every engine: drop cases robots.txt disallows, instead of penalising only the router.
        disallowed = [c for c in cases if not router.allowed(c["url"])]
        for c in disallowed:
            progress(f"  skip case {c['id']}: disallowed by robots.txt")
        cases = [c for c in cases if c not in disallowed]
    rows: list[dict] = []
    with open(out / "rows.jsonl", "w") as fh:
        for name, eng in targets.items():
            workers = getattr(eng, "concurrency", 2)
            jobs = [c for c in cases for _ in range(repeats)]
            progress(f"> {name}: {len(jobs)} fetches, {workers} parallel")
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for row in pool.map(lambda c: _run_case(eng, name, c, min_chars, timeout), jobs):
                    rows.append(row)
                    fh.write(json.dumps(row) + "\n")
                    mark = "ok " if row["ok"] else (row["blocked_reason"] or "fail")
                    progress(f"   {mark:<10} {row['elapsed_s']:>6.2f}s {row['chars']:>7}ch  {row['case']}")
    summary = summarize(rows)
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    from .report import write_html
    write_html(out / "report.html", summary, rows)
    return out


def _pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    k = min(len(xs) - 1, max(0, round(p * (len(xs) - 1))))
    return round(xs[k], 2)


def score(success: float, recall_: float, p50: float, cost_per_1k: float) -> float:
    """0-100. Success 45%, content recall 30%, speed 15% (5s p50 = half marks), cost 10% ($5/1k = half marks)."""
    speed = 1 / (1 + p50 / 5)
    cheap = 1 / (1 + cost_per_1k / 5)
    return round(100 * (0.45 * success + 0.30 * recall_ + 0.15 * speed + 0.10 * cheap), 1)


def summarize(rows: list[dict]) -> dict[str, Any]:
    by_engine: dict[str, list[dict]] = defaultdict(list)
    by_eng_cat: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        by_engine[r["engine"]].append(r)
        by_eng_cat[(r["engine"], r["category"])].append(r)

    def agg(rs: list[dict]) -> dict[str, Any]:
        n = len(rs)
        oks = [r for r in rs if r["ok"]]
        lat = [r["elapsed_s"] for r in rs]
        cost = sum(r.get("cost_usd", 0) or 0 for r in rs)
        success = len(oks) / n if n else 0
        rec = statistics.mean([r["recall"] for r in rs]) if rs else 0
        cpk = (cost / len(oks) * 1000) if oks else (cost * 1000 / max(n, 1))
        reasons = defaultdict(int)
        for r in rs:
            if not r["ok"]:
                reasons[r["blocked_reason"] or "fail"] += 1
        return {
            "n": n, "success_rate": round(success, 3), "recall": round(rec, 3),
            "p50_s": _pct(lat, 0.5), "p95_s": _pct(lat, 0.95),
            "avg_chars": int(statistics.mean([r["chars"] for r in oks])) if oks else 0,
            "cost_usd": round(cost, 4), "cost_per_1k_ok": round(cpk, 2),
            "failures": dict(reasons),
            "score": score(success, rec, _pct(lat, 0.5), cpk),
        }

    engines = {e: agg(rs) for e, rs in by_engine.items()}
    cats = sorted({r["category"] for r in rows})
    matrix = {e: {c: agg(by_eng_cat[(e, c)]) for c in cats if by_eng_cat.get((e, c))} for e in by_engine}
    winners = {}
    for c in cats:
        best = max(((e, m[c]) for e, m in matrix.items() if c in m), key=lambda x: x[1]["score"], default=None)
        if best:
            winners[c] = best[0]
    return {"engines": engines, "categories": cats, "matrix": matrix, "winners": winners,
            "ranking": sorted(engines, key=lambda e: -engines[e]["score"])}
