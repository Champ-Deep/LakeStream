"""The address check, tested with real sockets.

127.0.0.1 plays the inside of the network. 127.0.0.2 plays a public site: the
``network`` fixture makes that one address count as public and resolves the
made-up names, so nothing here leaves the machine.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import socket
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from playwright.async_api import Error as PlaywrightError

from src.scraping.fetcher.lake_lightpanda_fetcher import LakeLightPandaFetcher
from src.services import job_boards, ssl_intel
from src.utils import egress

SECRET = "INTERNAL SECRET PAGE " * 20

REFUSED = [
    "http://127.0.0.1/", "http://127.1/", "http://0x7f.1/", "http://2130706433/",
    "http://0177.0.0.1/", "http://localhost/", "http://10.0.0.5/", "http://172.16.0.1/",
    "http://192.168.1.1/", "http://169.254.169.254/latest/meta-data/", "http://100.64.0.1/",
    "http://0.0.0.0/", "http://192.0.2.1/", "http://198.18.0.1/", "http://224.0.0.1/",
    "http://255.255.255.255/", "http://[::1]/", "http://[::]/", "http://[fd00:ec2::254]/",
    "http://[fe80::1]/", "http://[::ffff:10.0.0.1]/", "http://[64:ff9b::7f00:1]/",
    "http://[2002:7f00:1::]/", "http://[2001:db8::1]/", "http://[3fff::1]/", "http://[ff02::1]/",
    "ftp://example.com/", "file:///etc/passwd", "https:///path", "not a url", "",
    "http://user:pass@8.8.8.8/", "http://8.8.8.8\\@127.0.0.1/", "http://8.8.8.8:port/",
]
ALLOWED = ["http://8.8.8.8/", "https://1.1.1.1:8443/a?b=c", "http://[2606:4700:4700::1111]/",
           "http://[::ffff:8.8.8.8]/"]


@pytest.mark.parametrize("url", REFUSED)
def test_refused(url):
    with pytest.raises(egress.UnsafeURLError):
        egress.assert_safe_url(url)


@pytest.mark.parametrize("url", ALLOWED)
def test_allowed(url):
    egress.assert_safe_url(url)


def test_a_name_with_one_private_address_is_refused(monkeypatch):
    monkeypatch.setattr(egress.socket, "getaddrinfo", lambda *a, **k: [
        (2, 1, 6, "", ("8.8.8.8", 0)), (2, 1, 6, "", ("10.0.0.1", 0))])
    with pytest.raises(egress.UnsafeURLError, match="10.0.0.1"):
        egress.assert_safe_url("http://mixed.test/")


class _Site(BaseHTTPRequestHandler):
    inside = ""  # base URL of the internal server

    def do_GET(self):  # noqa: N802
        self.server.hits.append(self.path)
        if self.path == "/slow":
            self.send_response(200)
            self.end_headers()
            for _ in range(10):
                self.wfile.write(b"x" * 1000)
                time.sleep(0.1)
            return None
        if self.path == "/to-inside":
            return self._send(302, "", location=self.inside)
        if self.path == "/to-inside-name":
            return self._send(302, "", location=self.inside.replace("127.0.0.1", "inside.test"))
        if self.path == "/to-inside-localhost":
            return self._send(302, "", location=self.inside.replace("127.0.0.1", "localhost"))
        if self.path == "/embeds-inside":
            local = self.inside.replace("127.0.0.1", "localhost")
            return self._send(200, f'<iframe src="{self.inside}"></iframe><img src="{local}">')
        return self._send(200, SECRET if self.server.secret else f"public page {self.path} " * 20)

    def _send(self, status, body, location=None):
        data = f"<html><body><p>{body}</p></body></html>".encode()
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class _Server(ThreadingHTTPServer):
    connections = 0

    def get_request(self):
        self.connections += 1
        return super().get_request()


def _serve(address, secret, port=0):
    server = _Server((address, port), _Site)
    server.hits, server.secret = [], secret
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def network(monkeypatch):
    """(public base URL, internal server)."""
    inside, public = _serve("127.0.0.1", True), _serve("127.0.0.2", False)
    monkeypatch.setattr(_Site, "inside", f"http://127.0.0.1:{inside.server_port}/")

    names = {"public.test": "127.0.0.2", "inside.test": "127.0.0.1"}
    real_resolve, real_public = socket.getaddrinfo, egress.is_public_ip
    monkeypatch.setattr(egress.socket, "getaddrinfo",
                        lambda host, *a, **k: real_resolve(names.get(host, host), *a, **k))
    monkeypatch.setattr(egress, "is_public_ip", lambda ip: ip == "127.0.0.2" or real_public(ip))
    yield f"http://public.test:{public.server_port}", inside
    inside.shutdown()
    public.shutdown()


async def test_guard_passes_a_public_page_with_its_path(network):
    base, _ = network
    async with httpx.AsyncClient(proxy=egress.guard_proxy_url()) as client:
        for path in ("/a?b=c", "/second"):  # a second request on the same client works too
            resp = await client.get(base + path)
            assert resp.status_code == 200
            assert f"public page {path}" in resp.text


@pytest.mark.parametrize("path", ["/to-inside", "/to-inside-name"])
async def test_guard_stops_a_redirect_to_the_inside(network, path):
    base, inside = network
    async with httpx.AsyncClient(proxy=egress.guard_proxy_url(), follow_redirects=True) as client:
        resp = await client.get(base + path)
    assert resp.status_code == 403
    assert "SECRET" not in resp.text
    assert inside.hits == []


async def test_guard_refuses_a_tunnel_to_the_inside(network):
    _, inside = network
    async with httpx.AsyncClient(proxy=egress.guard_proxy_url()) as client:
        with pytest.raises(httpx.ProxyError, match="403"):
            await client.get(f"https://127.0.0.1:{inside.server_port}/")
    assert inside.hits == []


async def test_a_name_that_changes_after_the_check_is_still_refused(network, monkeypatch):
    """DNS rebinding: public when first checked, private when connecting."""
    _, inside = network
    answers = iter(["8.8.8.8"])
    monkeypatch.setattr(egress.socket, "getaddrinfo", lambda *a, **k: [
        (2, 1, 6, "", (next(answers, "127.0.0.1"), 0))])
    url = f"http://rebind.test:{inside.server_port}/"
    egress.assert_safe_url(url)
    async with httpx.AsyncClient(proxy=egress.guard_proxy_url()) as client:
        assert (await client.get(url)).status_code == 403
    assert inside.hits == []


async def test_http_tier_loads_public_and_never_reaches_the_inside(network):
    base, inside = network
    fetcher = LakeLightPandaFetcher()
    good = await fetcher.fetch(base + "/page")
    assert good.status_code == 200 and "public page /page" in good.html
    for url in (_Site.inside, base + "/to-inside", base + "/to-inside-name"):
        bad = await fetcher.fetch(url)
        assert bad.blocked and "SECRET" not in bad.html
    assert inside.hits == []


async def test_adapter_answers_422_for_an_inside_address():
    from fastapi.testclient import TestClient

    from src.adapter import app as adapter_app

    adapter_app.app.dependency_overrides[adapter_app.require_token] = lambda: None
    try:
        resp = TestClient(adapter_app.app).post("/fetch", json={"url": "http://127.0.0.1:8999/"})
    finally:
        adapter_app.app.dependency_overrides.clear()
    assert resp.status_code == 422
    assert "non-public" in resp.json()["detail"]


async def test_guard_connects_to_the_address_it_checked(network, monkeypatch):
    """The name turns private right after the guard's own lookup."""
    base, _ = network
    port = int(base.rsplit(":", 1)[1])
    trap = _serve("127.0.0.1", True, port)
    answers = iter(["127.0.0.2"])
    real = socket.getaddrinfo
    monkeypatch.setattr(egress.socket, "getaddrinfo", lambda host, *a, **k: real(
        next(answers, "127.0.0.1") if host == "public.test" else host, *a, **k))
    try:
        async with httpx.AsyncClient(proxy=egress.guard_proxy_url()) as client:
            assert "public page" in (await client.get(base + "/page")).text
    finally:
        trap.shutdown()
    assert trap.connections == 0


async def test_a_long_download_is_not_cut(network, monkeypatch):
    monkeypatch.setattr(egress, "IDLE_TIMEOUT", 0.4)
    async with httpx.AsyncClient(proxy=egress.guard_proxy_url()) as client:
        resp = await client.get(network[0] + "/slow")  # 10 parts, 0.1 s apart
    assert len(resp.content) == 10_000


async def test_a_dead_address_does_not_hold_up_a_live_one(monkeypatch):
    async def connect(addr, port):
        if addr == "8.8.8.8":
            await asyncio.sleep(60)
        return addr, None

    monkeypatch.setattr(egress, "resolve_public", lambda host: ["8.8.8.8", "1.1.1.1"])
    monkeypatch.setattr(egress.asyncio, "open_connection", connect)
    async with asyncio.timeout(3):
        assert (await egress._dial("two.test", 80))[0] == "1.1.1.1"


async def test_slow_names_do_not_hold_up_other_fetches(network, monkeypatch):
    resolve = egress.socket.getaddrinfo
    monkeypatch.setattr(egress.socket, "getaddrinfo", lambda host, *a, **k: (
        time.sleep(3) if host.startswith("slow") else None) or resolve(
            "public.test" if host.startswith("slow") else host, *a, **k))
    slow = [asyncio.create_task(egress.ensure_safe_url(f"http://slow{i}.test/")) for i in range(24)]
    await asyncio.sleep(0.1)
    started = time.monotonic()
    async with httpx.AsyncClient(proxy=egress.guard_proxy_url()) as client:
        assert (await client.get(network[0] + "/page")).status_code == 200
    assert time.monotonic() - started < 1.5
    await asyncio.gather(*slow)


async def test_a_dead_http_site_is_an_error_not_an_answer(network):
    async with httpx.AsyncClient(proxy=egress.guard_proxy_url()) as client:
        with pytest.raises(httpx.TransportError):
            await client.get("http://public.test:9/")


def test_a_site_cannot_keep_the_connection_for_the_next_host(network):
    """curl would send its next request, for another host, down a kept connection."""
    base, _ = network
    host, port = egress.guard_proxy_url()[7:].split(":")
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(f"GET {base}/keep HTTP/1.1\r\nHost: public.test\r\n\r\n".encode())
        head = sock.recv(65536).split(b"\r\n\r\n")[0].lower()
    assert head.count(b"connection:") == 1 and b"connection: close" in head


async def test_job_board_search_never_reaches_the_inside(network):
    _, inside = network
    for host in (f"127.0.0.1:{inside.server_port}", f"inside.test:{inside.server_port}"):
        assert await job_boards.discover_board(host) is None
    assert inside.connections == 0


# Clients that open a fixed or operator-chosen address, never one from a page
# or a caller. Anything else has to pass ``proxy``.
OWN_ADDRESS = {
    "src/mcp_server.py": 2,  # LakeStream's own API
    "src/cli/client.py": 2,
    "src/cli/commands/auth.py": 1,
    "src/services/lakecurrent.py": 1,  # our search service
    "src/scraping/fetcher/lake_go_http_fetcher.py": 1,  # our Go sidecar
    "src/datalayer/treg.py": 1,  # Treg, at the address in our settings
    "src/datalayer/model.py": 1,  # the language model, at the address in our settings
    "src/services/collect.py": 1,  # our data layer, at the address in our settings
    "src/services/job_boards.py": 1,  # the job boards' public APIs
    # Webhooks a user sets up, which may be internal on purpose:
    "src/services/webhook_export.py": 1,
    "src/services/change_monitor.py": 1,
    "src/services/signals/notifications.py": 4,
    "src/api/routes/webhook.py": 1,
    "src/api/routes/exports.py": 1,
}


def test_every_outbound_client_goes_through_the_guard():
    """A new client, or one that lost its proxy, fails here."""
    root = Path(egress.__file__).parents[2]
    found = {}
    for path in (root / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func)
            opens = name in ("httpx.AsyncClient", "httpx.Client", "httpx.get", "httpx.post",
                             "httpx.request", "httpx.stream", "AsyncCamoucat",
                             "socket.create_connection", "asyncio.open_connection",
                             "urllib.request.urlopen", "requests.get", "requests.post",
                             ) or name.endswith((".launch", ".launch_persistent_context"))
            if opens and not any(k.arg == "proxy" for k in node.keywords):
                key = path.relative_to(root).as_posix()
                found[key] = found.get(key, 0) + 1
    found.pop("src/utils/egress.py")
    assert found == OWN_ADDRESS


async def test_stealth_rescue_is_given_the_guard(monkeypatch):
    from types import SimpleNamespace

    from src.scraping.fetcher import stealth_fallback

    seen = {}

    async def engine(url, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop here")

    monkeypatch.setitem(stealth_fallback.ENGINES, "scrapling", engine)
    settings = SimpleNamespace(playwright_stealth_engines="scrapling")
    await stealth_fallback.rescue("http://8.8.8.8/", settings)
    assert seen["proxy"] == egress.guard_browser_proxy()


def _camoucat_missing() -> bool:
    try:
        from camoucat.pkgman import launch_path

        return not (os.environ.get("CAMOUCAT_BROWSER_PATH") or launch_path())
    except Exception:
        return True


@pytest.mark.skipif(_camoucat_missing(), reason="the camoucat browser is not installed")
@pytest.mark.parametrize("path", ["/to-inside", "/to-inside-localhost", "/embeds-inside"])
async def test_the_stealth_firefox_cannot_reach_this_machine(network, path):
    """Firefox leaves its proxy out for addresses on the same machine by default."""
    from src.scraping.fetcher import stealth_fallback

    base, inside = network
    try:
        got = await stealth_fallback._camoucat(
            base + path, timeout_ms=60_000, headless=True, proxy=egress.guard_browser_proxy(),
            screenshot=False, max_wait_s=0)
        assert "SECRET" not in got.html
    except PlaywrightError as e:  # Firefox shows its own error page for a refused address
        assert "NS_ERROR" in str(e)
    assert inside.connections == 0


def _tls_site(ip, tmp_path):
    """A TLS server on ``ip`` with a self-signed certificate for public.test."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "public.test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(1)
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=9))
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / f"{ip}.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    server = ThreadingHTTPServer((ip, 0), _Site)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_certificate_check_reads_a_public_site_only(network, tmp_path):
    public, inside = _tls_site("127.0.0.2", tmp_path), _tls_site("127.0.0.1", tmp_path)
    try:
        seen = ssl_intel._inspect_sync("public.test", public.server_port)
        assert seen.subject_cn == "public.test"
        refused = ssl_intel._inspect_sync("inside.test", inside.server_port)
        assert refused.subject_cn is None
    finally:
        public.shutdown()
        inside.shutdown()


# --- OpenGTM's cases ---------------------------------------------------------
#
# github.com/debpalash/OpenGTM, apps/backend-go/testdata/url_guard_vectors.json,
# is AGPL-3.0 and this repository is MIT, so the file is not copied here. To run
# against it, download it and set URL_GUARD_VECTORS to its path.

# Cases the file allows and we refuse. OpenGTM only reads the text of the URL
# here and checks the address again when it connects; we resolve the name first.
STRICTER = {
    "http://0x7f.1/",  # short forms of 127.0.0.1
    "http://127.1/",
    "http://100.64.0.1/",  # carrier NAT range, which the file marks go_only_blocked
    "http://metadata.google.internal./",  # resolves to the metadata address
    "http://127.0.0.1:80@example.com/",  # we refuse any URL with sign-in details
}


@pytest.mark.skipif(not os.environ.get("URL_GUARD_VECTORS"), reason="URL_GUARD_VECTORS not set")
def test_opengtm_vectors(monkeypatch):
    def resolve(host, *args, **kwargs):
        """Names get a public address, so only the check itself is on trial."""
        if host in ("localhost", "ip6-localhost", "ip6-loopback"):
            return [(2, 1, 6, "", ("127.0.0.1", 0))]
        if host.rstrip(".") in ("metadata", "metadata.google.internal"):
            return [(2, 1, 6, "", ("169.254.169.254", 0))]
        try:
            return real(host, *args, flags=socket.AI_NUMERICHOST, **kwargs)
        except OSError:
            if host in ("256.256.256.256", "4294967297", "0x100000000"):
                raise  # too big for an address, and DNS has no such name
            return [(2, 1, 6, "", ("8.8.8.8", 0))]

    real = socket.getaddrinfo
    monkeypatch.setattr(egress.socket, "getaddrinfo", resolve)
    wrong = []
    for case in json.loads(Path(os.environ["URL_GUARD_VECTORS"]).read_text()):
        if not case["allow_http"]:
            continue  # an https-only mode, which a scraper does not have
        try:
            egress.assert_safe_url(case["url"])
            blocked = False
        except egress.UnsafeURLError:
            blocked = True
        if blocked != (case["blocked"] or case["url"] in STRICTER):
            wrong.append((case["url"], blocked))
    assert wrong == []
