import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from scrapelab.bench import run, summarize
from scrapelab.detect import assess, recall
from scrapelab.engines.base import Engine
from scrapelab.engines.lakestream import LakeStreamEngine
from scrapelab.engines.scrapling_engines import ScraplingHTTP
from scrapelab.result import ScrapeResult
from scrapelab.router import Router

GOOD = "<html><head><title>Acme Corp</title></head><body><main><h1>Acme Corp</h1>" + "<p>Acme builds data pipelines for revenue teams. </p>" * 30 + "</main></body></html>"
CHALLENGE = "<html><head><title>Just a moment...</title></head><body>Checking your browser before accessing</body></html>"


class Site(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        routes = {"/good": (200, GOOD), "/blocked": (403, "Forbidden"), "/challenge": (503, CHALLENGE),
                  "/robots.txt": (200, "User-agent: *\nDisallow: /private\n")}
        code, body = routes.get(self.path, (404, "nope"))
        self.send_response(code); self.send_header("Content-Type", "text/html"); self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self):  # fake LakeStream API
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/api/scrape/page" and self.headers["X-API-Key"] == "secret"
        if "fail" in body["url"]:
            out = {"success": False, "error": "Page blocked (HTTP 403)"}
        else:
            out = {"success": True, "data": {"markdown": f"# LakeStream\n{body['url']}\n" + "content " * 100,
                                             "status_code": 200, "title": "LS", "tier_used": "lightpanda"}}
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps(out).encode())


@pytest.fixture(scope="module")
def site():
    srv = HTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


class Fake(Engine):
    def __init__(self, name, ok_domains=(), cost=0.0):
        super().__init__(); self.name, self.ok_domains, self.cost_per_page, self.calls = name, ok_domains, cost, 0

    def scrape(self, url, *, timeout=30, wait_selector=None):
        self.calls += 1
        if any(d in url for d in self.ok_domains):
            return ScrapeResult(self.name, url, status=200, markdown="real content " * 100, cost_usd=self.cost_per_page)
        return ScrapeResult(self.name, url, status=403, markdown="", cost_usd=self.cost_per_page)


def test_detection():
    assert assess(ScrapeResult("x", "u", status=200, markdown="word " * 200)).ok
    assert assess(ScrapeResult("x", "u", status=403, markdown="word " * 200)).blocked_reason == "http_403"
    assert assess(ScrapeResult("x", "u", status=200, markdown="Just a moment... cf-chl-bypass")).blocked_reason == "challenge"
    assert assess(ScrapeResult("x", "u", status=200, markdown="<div id=root></div>")).blocked_reason == "thin"
    # a long genuine article that mentions captchas is not a block
    assert assess(ScrapeResult("x", "u", status=200, markdown="verify you are human " + "text " * 3000)).ok
    assert recall("Hello World", ["hello", "missing"]) == 0.5


def test_scrapling_http_local(site):
    e = ScraplingHTTP()
    r = assess(e.scrape(site + "/good", timeout=10))
    assert r.ok and r.title == "Acme Corp" and "revenue teams" in r.markdown
    assert assess(e.scrape(site + "/blocked", timeout=10)).blocked_reason == "http_403"
    assert assess(e.scrape(site + "/challenge", timeout=10)).blocked_reason == "http_503"


def test_lakestream_adapter(site):
    e = LakeStreamEngine(base_url=site, api_key="secret")
    r = assess(e.scrape("https://example.com/about"))
    assert r.ok and "example.com/about" in r.markdown and r.title == "LS"
    assert r.meta["lakestream_tier"] == "lightpanda"
    bad = assess(e.scrape("https://fail.example.com/"))
    assert not bad.ok and "Page blocked" in bad.error
    assert not LakeStreamEngine(base_url="").available()[0]


def test_router_escalates_and_remembers(tmp_path):
    cheap, mid, paid = Fake("cheap", ["easy.com"]), Fake("mid", ["medium.com"]), Fake("paid", ["easy.com", "medium.com", "hard.com"], cost=0.001)
    cfg = {"router": {"ladder": ["cheap", "mid", "paid"], "respect_robots": False, "memory_db": str(tmp_path / "m.db")}}
    rt = Router(cfg, {"cheap": cheap, "mid": mid, "paid": paid})

    out = rt.scrape("https://easy.com/a")
    assert out["result"].engine == "cheap" and len(out["attempts"]) == 1

    out = rt.scrape("https://hard.com/a")
    assert [a["engine"] for a in out["attempts"]] == ["cheap", "mid", "paid"] and out["result"].ok
    assert out["cost_usd"] == 0.001

    before = cheap.calls
    out = rt.scrape("https://hard.com/b")  # memory: start straight at "paid"
    assert [a["engine"] for a in out["attempts"]] == ["paid"] and cheap.calls == before

    stats = {s["engine"]: s for s in rt.status()["stats"]}
    assert stats["paid"]["attempts"] == 2


def test_robots(site, tmp_path):
    rt = Router({"router": {"memory_db": str(tmp_path / "m.db")}}, {"scrapling_http": ScraplingHTTP()})
    assert rt.scrape(site + "/private/x")["result"].blocked_reason == "robots"
    assert rt.scrape(site + "/good")["result"].ok


def test_bench_end_to_end(tmp_path):
    engines = {"cheap": Fake("cheap", ["easy.com"]), "paid": Fake("paid", ["easy.com", "hard.com"], cost=0.001)}
    cases = [{"id": "e", "category": "static", "url": "https://easy.com/", "expect": ["real content"]},
             {"id": "h", "category": "anti-bot", "url": "https://hard.com/", "expect": ["real"]}]
    rt = Router({"router": {"ladder": ["cheap", "paid"], "respect_robots": False, "memory_db": str(tmp_path / "m.db")}}, engines)
    out = run(cases, engines, rt, out_dir=tmp_path, progress=lambda *_: None)
    s = json.loads((out / "summary.json").read_text())
    assert s["engines"]["paid"]["success_rate"] == 1.0 and s["engines"]["cheap"]["success_rate"] == 0.5
    assert s["engines"]["router"]["success_rate"] == 1.0
    assert s["winners"]["static"] in ("cheap", "router")  # free beats paid on easy pages
    assert "Scraper bake-off" in (out / "report.html").read_text()
