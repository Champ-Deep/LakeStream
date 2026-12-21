"""scrapelab CLI.

  python -m scrapelab.cli check                         # which engines are ready
  python -m scrapelab.cli scrape URL [--engine NAME]    # one URL through the router (or one engine)
  python -m scrapelab.cli compare URL                   # one URL through every engine, side by side
  python -m scrapelab.cli bench suites/b2b_core.yaml    # full bake-off, writes results/run-*/report.html
"""
from __future__ import annotations

import argparse
import json
import sys

from .bench import load_suite, run
from .config import load_config
from .detect import assess
from .engines import build_engines
from .router import Router


def main(argv=None):
    ap = argparse.ArgumentParser(prog="scrapelab")
    ap.add_argument("--config", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    s = sub.add_parser("scrape"); s.add_argument("url"); s.add_argument("--engine"); s.add_argument("--full", action="store_true")
    c = sub.add_parser("compare"); c.add_argument("url")
    b = sub.add_parser("bench"); b.add_argument("suite"); b.add_argument("--engines", help="comma list, default all ready")
    b.add_argument("--repeats", type=int, default=1); b.add_argument("--no-router", action="store_true")
    b.add_argument("--category", help="only run cases of this category")
    a = ap.parse_args(argv)

    cfg = load_config(a.config)
    engines = build_engines(cfg.get("engines"))

    if a.cmd == "check":
        for n, e in engines.items():
            ok, why = e.available()
            print(f"{'READY ' if ok else 'MISSING'} {n:<18} {why}")
        return 0

    if a.cmd == "scrape":
        out = Router(cfg, engines).scrape(a.url, engine=a.engine)
        r = out["result"]
        print(json.dumps({**r.to_dict(), "attempts": [x["engine"] + (":ok" if x["ok"] else ":" + x["blocked_reason"]) for x in out["attempts"]]}, indent=2), file=sys.stderr)
        print(r.markdown if a.full else r.markdown[:3000])
        return 0 if r.ok else 1

    if a.cmd == "compare":
        min_chars = cfg.get("router", {}).get("min_chars", 400)
        print(f"{'engine':<18}{'result':<11}{'status':>7}{'secs':>8}{'chars':>9}  title")
        for n, e in engines.items():
            ok, why = e.available()
            if not ok:
                print(f"{n:<18}{'skipped':<11}{'':>7}{'':>8}{'':>9}  {why}")
                continue
            r = assess(e.scrape(a.url), min_chars)
            print(f"{n:<18}{('ok' if r.ok else r.blocked_reason):<11}{str(r.status or ''):>7}{r.elapsed_s:>8.2f}{r.chars:>9}  {r.title[:50] or r.error[:60]}")
        return 0

    if a.cmd == "bench":
        cases = load_suite(a.suite)
        if a.category:
            cases = [c for c in cases if c["category"] == a.category]
        if a.engines:
            keep = set(a.engines.split(","))
            engines = {k: v for k, v in engines.items() if k in keep}
        router = None if a.no_router else Router(cfg, build_engines(cfg.get("engines")))
        out = run(cases, engines, router, repeats=a.repeats, min_chars=cfg.get("router", {}).get("min_chars", 400))
        summary = json.loads((out / "summary.json").read_text())
        print("\nRanking:")
        for n in summary["ranking"]:
            m = summary["engines"][n]
            print(f"  {n:<18} score {m['score']:>5}  success {m['success_rate']:.0%}  recall {m['recall']:.0%}  p50 {m['p50_s']}s  ${m['cost_per_1k_ok']}/1k")
        print("Best per page type:", summary["winners"])
        print(f"Report: {out / 'report.html'}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
