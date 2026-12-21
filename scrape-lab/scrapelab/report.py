"""Self-contained HTML report for one benchmark run."""
from __future__ import annotations

import html
from pathlib import Path
from typing import Any

CSS = """
:root{--ink:#1a1d23;--mute:#6b7280;--line:#e5e7eb;--bg:#fafaf9;--good:#0f766e;--bad:#b91c1c}
*{box-sizing:border-box}body{font:14px/1.5 -apple-system,Segoe UI,Inter,sans-serif;color:var(--ink);background:var(--bg);margin:0;padding:32px;max-width:1200px;margin:auto}
h1{font-size:24px;margin:0 0 4px}h2{font-size:16px;margin:32px 0 8px}p.sub{color:var(--mute);margin:0 0 24px}
table{border-collapse:collapse;width:100%;background:#fff;border:1px solid var(--line)}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:right;font-variant-numeric:tabular-nums}
th:first-child,td:first-child{text-align:left}th{font-weight:600;color:var(--mute);font-size:12px;text-transform:uppercase;letter-spacing:.03em}
td.cell{text-align:center}.win{font-weight:700;outline:2px solid var(--good);outline-offset:-2px}
.ok{color:var(--good)}.no{color:var(--bad)}code{font-size:12px}
.small{font-size:12px;color:var(--mute)}
"""


def _cell_bg(score: float) -> str:
    # 0 -> pale red, 100 -> teal
    t = max(0, min(1, score / 100))
    r, g, b = int(254 - t * (254 - 204)), int(226 + t * (251 - 226)), int(226 + t * (241 - 226))
    return f"background:rgb({r},{g},{b})"


def write_html(path: Path, summary: dict[str, Any], rows: list[dict]) -> None:
    e = summary["engines"]
    order = summary["ranking"]
    out = [f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>Scrape bake-off</title><style>{CSS}</style></head><body>"]
    out.append("<h1>Scraper bake-off</h1>")
    out.append(f"<p class='sub'>{len(rows)} fetches · {len(summary['categories'])} page type{'s' if len(summary['categories']) != 1 else ''} · score = 45% success, 30% content recall, 15% speed, 10% cost</p>")

    out.append("<h2>Overall</h2><table><tr><th>Engine</th><th>Score</th><th>Success</th><th>Recall</th><th>p50 s</th><th>p95 s</th><th>Avg chars</th><th>$ / 1k ok</th><th>Failures</th></tr>")
    for name in order:
        m = e[name]
        fails = ", ".join(f"{k}:{v}" for k, v in m["failures"].items()) or "–"
        out.append(f"<tr><td><b>{html.escape(name)}</b></td><td>{m['score']}</td><td>{m['success_rate']:.0%}</td><td>{m['recall']:.0%}</td>"
                   f"<td>{m['p50_s']}</td><td>{m['p95_s']}</td><td>{m['avg_chars']:,}</td><td>{m['cost_per_1k_ok']}</td><td class='small'>{html.escape(fails)}</td></tr>")
    out.append("</table>")

    cats = summary["categories"]
    out.append("<h2>Score by page type</h2><p class='small'>Outlined cell = best engine for that page type. Cell text: score · success.</p><table><tr><th>Engine</th>")
    out += [f"<th>{html.escape(c)}</th>" for c in cats]
    out.append("</tr>")
    for name in order:
        out.append(f"<tr><td><b>{html.escape(name)}</b></td>")
        for c in cats:
            m = summary["matrix"].get(name, {}).get(c)
            if not m:
                out.append("<td class='cell'>–</td>")
                continue
            win = " win" if summary["winners"].get(c) == name else ""
            out.append(f"<td class='cell{win}' style='{_cell_bg(m['score'])}'>{m['score']} · {m['success_rate']:.0%}</td>")
        out.append("</tr>")
    out.append("</table>")

    out.append("<h2>Every fetch</h2><table><tr><th>Case</th><th>Engine</th><th>Result</th><th>Status</th><th>Seconds</th><th>Chars</th><th>Recall</th><th>Path / error</th></tr>")
    for r in sorted(rows, key=lambda r: (r["case"], r["engine"])):
        res = "<span class='ok'>ok</span>" if r["ok"] else f"<span class='no'>{html.escape(r['blocked_reason'] or 'fail')}</span>"
        note = " → ".join(r.get("router_path", [])) or r.get("error", "")
        out.append(f"<tr><td>{html.escape(r['case'])}</td><td>{html.escape(r['engine'])}</td><td>{res}</td><td>{r['status'] or ''}</td>"
                   f"<td>{r['elapsed_s']}</td><td>{r['chars']:,}</td><td>{r['recall']:.0%}</td><td class='small'>{html.escape(str(note)[:160])}</td></tr>")
    out.append("</table></body></html>")
    Path(path).write_text("".join(out))
