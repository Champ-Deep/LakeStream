"""Stealth retry for refused pages (src/scraping/fetcher/stealth_fallback.py)."""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.config.settings import get_settings
from src.scraping.fetcher import stealth_fallback as sf

REAL_PAGE = (
    "<html><head><title>Acme pricing</title></head><body>"
    + "<p>Plans and pricing for every team size.</p>" * 60
    + "</body></html>"
)
CLOUDFLARE = (
    "<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>"
    '<div id="challenge-running"></div><form id="challenge-form"></form>'
    + "<p>Checking if the site connection is secure</p>" * 40
    + "</body></html>"
)
PERIMETERX = (
    "<html><head><title>Access to this page has been denied</title></head><body>"
    '<div id="px-captcha"></div>'
    + "<p>Press &amp; Hold to confirm you are a human</p>" * 40
    + "</body></html>"
)
AKAMAI = (
    "<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD><BODY>You don't have permission</BODY></HTML>"
)


# ---------------------------------------------------------------- refusal detection
@pytest.mark.parametrize(
    "status,html",
    [
        (403, CLOUDFLARE),
        (403, PERIMETERX),
        (403, AKAMAI),
        (200, PERIMETERX),  # block page served with 200
        (200, CLOUDFLARE),
        (429, REAL_PAGE),
        (0, ""),
        (200, "<html><body>hi</body></html>"),  # too small to be the page
    ],
)
def test_refusals_are_detected(status, html):
    assert sf.looks_refused(status, html)


def test_real_page_is_not_a_refusal():
    assert not sf.looks_refused(200, REAL_PAGE)


def test_should_rescue_catches_block_pages_the_status_check_misses():
    assert sf.should_rescue(200, PERIMETERX, blocked=False, captcha=False)
    assert not sf.should_rescue(200, REAL_PAGE, blocked=False, captcha=False)
    assert sf.should_rescue(403, REAL_PAGE, blocked=True, captcha=False)  # small page + 403


BIG_REAL_PAGE = (
    "<html><head><title>HubSpot Reviews | Read Customer Service Reviews</title></head><body>"
    + "<article><p>Great CRM, easy onboarding and helpful support team.</p></article>" * 2000
    + "</body></html>"
)
BIG_CHALLENGE = CLOUDFLARE.replace("</body>", "<p>padding</p>" * 12000 + "</body>")


def test_403_with_the_full_real_page_is_kept():
    # Trustpilot answers 403 yet sends the whole reviews page
    assert len(BIG_REAL_PAGE) > sf.REAL_PAGE_BYTES
    assert not sf.looks_refused(403, BIG_REAL_PAGE)
    assert not sf.should_rescue(403, BIG_REAL_PAGE, blocked=True, captcha=False)


def test_big_challenge_page_is_still_a_refusal():
    # Glassdoor's "Just a moment..." challenge is 116 KB
    assert len(BIG_CHALLENGE) > sf.REAL_PAGE_BYTES
    assert sf.looks_refused(403, BIG_CHALLENGE)


# ---------------------------------------------------------------- engine ladder
@pytest.fixture
def ladder(monkeypatch):
    calls: list[str] = []
    outcomes: dict[str, object] = {}

    def make(name):
        async def engine(url, **kw):
            calls.append(name)
            out = outcomes[name]
            if isinstance(out, BaseException):
                raise out
            status, html = out
            return sf.Rescue(name, status, html)

        return engine

    monkeypatch.setattr(sf, "ENGINES", {"first": make("first"), "second": make("second")})
    settings = get_settings().model_copy(
        update={"playwright_stealth_fallback": True, "playwright_stealth_engines": "first,second"}
    )
    return calls, outcomes, settings


async def test_first_engine_that_gets_the_page_wins(ladder):
    calls, outcomes, settings = ladder
    outcomes.update({"first": (200, REAL_PAGE), "second": (200, REAL_PAGE)})
    r = await sf.rescue("https://acme.test", settings)
    assert r.engine == "first" and calls == ["first"]


async def test_refused_engine_falls_through_to_the_next(ladder):
    calls, outcomes, settings = ladder
    outcomes.update({"first": (403, CLOUDFLARE), "second": (200, REAL_PAGE)})
    r = await sf.rescue("https://acme.test", settings)
    assert r.engine == "second" and calls == ["first", "second"]


async def test_missing_or_crashing_engines_are_skipped(ladder):
    calls, outcomes, settings = ladder
    outcomes.update(
        {"first": ImportError("not installed"), "second": RuntimeError("launch failed")}
    )
    assert await sf.rescue("https://acme.test", settings) is None
    assert calls == ["first", "second"]


async def test_all_refused_is_still_a_refusal(ladder):
    calls, outcomes, settings = ladder
    outcomes.update({"first": (403, AKAMAI), "second": (403, PERIMETERX)})
    assert (await sf.rescue("https://acme.test", settings)).refused


async def test_setting_off_tries_nothing(ladder):
    calls, outcomes, settings = ladder
    off = settings.model_copy(update={"playwright_stealth_fallback": False})
    assert await sf.rescue("https://acme.test", off) is None
    assert calls == []


def test_engine_order_ignores_unknown_names():
    s = get_settings().model_copy(
        update={"playwright_stealth_engines": "scrapling, nope ,camoucat"}
    )
    assert sf.engine_order(s) == ["scrapling", "camoucat"]


def test_old_engine_names_still_work():
    s = get_settings().model_copy(
        update={"playwright_stealth_engines": "invisible_firefox,camoufox,scrapling"}
    )
    assert sf.engine_order(s) == ["camoucat", "scrapling"]


async def test_the_engine_that_worked_before_goes_first(ladder):
    calls, outcomes, settings = ladder
    outcomes.update({"first": (200, REAL_PAGE), "second": (200, REAL_PAGE)})
    r = await sf.rescue("https://acme.test", settings, first="second")
    assert r.engine == "second" and calls == ["second"]


def test_akamai_starts_with_chromium_and_others_with_the_default():
    akamai = AKAMAI.replace("permission", "permission. https://errors.edgesuite.net/18.1")
    assert sf.first_for(akamai) == "scrapling"
    assert sf.first_for(CLOUDFLARE) is None and sf.first_for("") is None


async def test_only_a_few_heavy_browsers_run_at_once(monkeypatch):
    running = most = 0

    async def engine(url, **kw):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.02)
        running -= 1
        return sf.Rescue("camoucat", 200, REAL_PAGE)

    monkeypatch.setattr(sf, "ENGINES", {"camoucat": engine})
    got = await asyncio.gather(
        *(sf.rescue(f"https://acme.test/{i}", get_settings()) for i in range(6)))
    assert all(got) and most == get_settings().stealth_max_browsers


def test_defaults():
    s = get_settings()
    assert s.playwright_stealth_fallback is True
    assert sf.engine_order(s) == ["camoucat", "scrapling"]


# ---------------------------------------------------------------- wired into the real fetcher
def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
        return True
    except Exception:
        return False


needs_chromium = pytest.mark.skipif(
    not _chromium_available(), reason="Playwright Chromium not installed"
)


class _Site:
    def __init__(self, status: int, body: str):
        site = self
        self.hits = 0

        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                site.hits += 1
                data = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/leadership"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


async def _fetch(monkeypatch, url, rescue_result):
    from src.scraping.fetcher import lake_playwright_fetcher as mod

    calls = []

    async def fake_rescue(u, settings, **kw):
        calls.append(u)
        return rescue_result

    monkeypatch.setattr(mod.stealth_fallback, "rescue", fake_rescue)
    f = mod.LakePlaywrightFetcher()

    async def _none(*_a, **_k):
        return None

    monkeypatch.setattr(f, "_get_redis_client", _none)
    monkeypatch.setattr(f, "_load_session", _none)
    monkeypatch.setattr(f, "_save_session", _none)
    return await f.fetch(url), calls


@needs_chromium
@pytest.mark.usefixtures("local_pages")
async def test_refused_page_is_rescued_and_not_marked_blocked(monkeypatch):
    site = _Site(403, AKAMAI)
    try:
        result, calls = await _fetch(
            monkeypatch, site.url, sf.Rescue("camoucat", 200, REAL_PAGE, {"x": "1"})
        )
    finally:
        site.close()
    assert calls == [site.url]
    assert result.status_code == 200 and not result.blocked and not result.captcha_detected
    assert "Plans and pricing" in result.html


async def test_a_known_hard_site_skips_the_normal_browser(monkeypatch):
    from src.models.scraping import FetchOptions
    from src.scraping.fetcher import lake_playwright_fetcher as mod

    asked = []

    async def rescue(url, settings, **kw):
        asked.append(kw["first"])
        return sf.Rescue("scrapling", 200, REAL_PAGE)

    async def resolves(url):
        return None

    monkeypatch.setattr(mod.stealth_fallback, "rescue", rescue)
    monkeypatch.setattr(mod, "async_playwright", None)  # starting it would fail the test
    monkeypatch.setattr("src.scraping.fetcher.base.ensure_safe_url", resolves)
    r = await mod.LakePlaywrightFetcher().fetch(
        "https://acme.test/", FetchOptions(engine="scrapling"))
    assert asked == ["scrapling"] and r.engine == "scrapling" and not r.blocked


@needs_chromium
@pytest.mark.usefixtures("local_pages")
async def test_refused_page_stays_blocked_when_every_engine_fails(monkeypatch):
    site = _Site(403, AKAMAI)
    try:
        result, calls = await _fetch(monkeypatch, site.url, None)
    finally:
        site.close()
    assert calls == [site.url] and result.blocked and result.status_code == 403


@needs_chromium
@pytest.mark.usefixtures("local_pages")
async def test_normal_page_never_triggers_the_stealth_retry(monkeypatch):
    site = _Site(200, REAL_PAGE)
    try:
        result, calls = await _fetch(monkeypatch, site.url, None)
    finally:
        site.close()
    assert calls == [] and result.status_code == 200 and not result.blocked


@needs_chromium
@pytest.mark.usefixtures("local_pages")
async def test_403_with_full_real_page_is_kept_without_a_retry(monkeypatch):
    site = _Site(403, BIG_REAL_PAGE)
    try:
        result, calls = await _fetch(monkeypatch, site.url, None)
    finally:
        site.close()
    assert calls == []  # no slow stealth retry needed
    assert not result.blocked and "Great CRM" in result.html


def test_small_page_that_loaded_fine_is_not_retried():
    small = "<html><head><title>Hi</title></head><body><p>Small but real.</p></body></html>"
    assert not sf.should_rescue(200, small, blocked=False, captcha=False)


RECAPTCHA_WIDGET = '<form><div class="g-recaptcha" data-sitekey="6Lc_x"></div></form>'


@pytest.mark.parametrize("status", [200, 403])
def test_big_real_page_with_a_captcha_widget_in_a_form_is_kept(status):
    page = BIG_REAL_PAGE.replace("</body>", RECAPTCHA_WIDGET + "</body>")
    assert not sf.looks_refused(status, page)
    assert not sf.should_rescue(status, page, blocked=status == 403, captcha=True)


def test_small_captcha_wall_is_still_refused():
    wall = (
        "<html><head><title>Verify</title></head><body>"
        + RECAPTCHA_WIDGET
        + "x" * 3000
        + "</body></html>"
    )
    assert sf.looks_refused(200, wall)
    assert sf.should_rescue(200, wall, blocked=False, captcha=True)


def test_cloudflare_bot_script_on_a_normal_page_is_not_a_challenge():
    page = REAL_PAGE.replace(
        "</body>", '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script></body>'
    )
    assert not sf.looks_refused(200, page)


NOT_FOUND = "<html><head><title>404</title></head><body><h1>Page not found</h1></body></html>"
CONTACT = ("<html><body><h1>Contact</h1><p>Acme Ltd, 1 High Street, London. "
           "Call 020 7946 0000.</p></body></html>")


@pytest.mark.parametrize("status,html,refused", [
    (404, NOT_FOUND, False),
    (410, "", False),
    (200, CONTACT, False),
    (500, CONTACT, False),
    (403, CONTACT, True),
    (404, CLOUDFLARE, True),
    (200, "<html><script>" + "x()" * 200 + "</script></html>", True),  # a bare bot check
])
def test_a_short_answer_is_not_always_a_refusal(status, html, refused):
    assert sf.looks_refused(status, html) is refused


async def test_the_last_refusal_keeps_its_status(ladder):
    calls, outcomes, settings = ladder
    outcomes.update({"first": (403, AKAMAI), "second": RuntimeError("launch failed")})
    r = await sf.rescue("https://acme.test", settings)
    assert calls == ["first", "second"] and r.refused and r.status_code == 403


@needs_chromium
@pytest.mark.usefixtures("local_pages")
@pytest.mark.parametrize("status,body", [
    (403, AKAMAI), (200, CLOUDFLARE),
    (200, "<html><body><p>Please confirm you are human</p>" + RECAPTCHA_WIDGET + "</body></html>"),
])
async def test_a_refusal_stays_one_on_a_site_no_engine_opens(monkeypatch, status, body):
    from src.models.scraping import FetchOptions
    from src.scraping.fetcher import lake_playwright_fetcher as mod

    async def nothing(*_a, **_k):
        return None

    monkeypatch.setattr(mod.stealth_fallback, "rescue", None)  # asking it would fail the test
    fetcher = mod.LakePlaywrightFetcher()
    for name in ("_get_redis_client", "_load_session", "_save_session"):
        monkeypatch.setattr(fetcher, name, nothing)
    site = _Site(status, body)
    try:
        got = await fetcher.fetch(site.url, FetchOptions(engine=sf.NO_ENGINE))
    finally:
        site.close()
    assert got.blocked and got.status_code == status


async def test_time_spent_waiting_for_a_browser_is_counted(monkeypatch):
    async def engine(url, **kw):
        await asyncio.sleep(0.1)
        return sf.Rescue("camoucat", 200, REAL_PAGE)

    async def one():
        queue = sf.watch_queue()
        await sf.rescue("https://acme.test/", get_settings())
        return queue.seconds

    monkeypatch.setattr(sf, "ENGINES", {"camoucat": engine})
    waits = sorted(await asyncio.gather(*(one() for _ in range(3))))
    assert waits[1] < 0.05 and waits[2] >= 0.09


@pytest.mark.parametrize("part", ["<", "<script ", "<script>", "<div ", "<div id=", "<title ",
                                  "<a><"])
def test_a_page_of_broken_tags_does_not_hold_the_service(part):
    import time

    from src.scraping.fetcher.base import BaseFetcher

    page = "<html><body>enable javascript<p>" + part * (300_000 // len(part)) + "</p></body></html>"
    start = time.perf_counter()
    BaseFetcher.is_blocked(200, page)
    BaseFetcher.looks_like_js_shell(page)
    sf.should_rescue(403, page, blocked=True, captcha=True)
    assert time.perf_counter() - start < 2


class _Tab:
    """A browser tab that shows the next of ``pages`` after each wait."""

    def __init__(self, *pages: str) -> None:
        self.pages, self.waits = list(pages), 0

    async def content(self) -> str:
        return self.pages[0]

    async def wait_for_timeout(self, _ms: int) -> None:
        self.waits += 1
        if len(self.pages) > 1:
            self.pages.pop(0)


@pytest.mark.parametrize("page", [
    "<title>Attention Required! | Cloudflare</title><div id='cf-error-details'>",
    "<title>Access Denied</title> https://errors.edgesuite.net/18.2",
    "<title>ERROR: The request could not be satisfied</title>",
])
async def test_a_plain_no_is_not_waited_for(page):
    tab = _Tab(page)
    assert await sf._wait_for_challenge(tab, {"status": 403}, 30) == page
    assert tab.waits == 0


async def test_a_bot_check_gets_its_time_to_clear():
    check = "<title>Just a moment...</title>"
    tab = _Tab(check, check, "<h1>Shop</h1>")
    assert await sf._wait_for_challenge(tab, {"status": 200}, 30) == "<h1>Shop</h1>"
    assert tab.waits == 2
