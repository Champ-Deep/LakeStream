"""One address check for every page LakeStream fetches.

A caller chooses the URL, so without a check the server would fetch its own
network for them: ``http://127.0.0.1/``, a database on ``10.x``, or the cloud
metadata address. Checking the URL first is not enough on its own, because a
public page can redirect to a private address, a browser loads whatever the
page links to, and a name can change its address between the check and the
connection.

So there are two parts:

* :func:`assert_safe_url` refuses a bad URL early, with a clear reason.
* :func:`guard_proxy_url` returns a small forward proxy running inside this
  process. HTTP clients and browsers go out through it. It resolves each host
  once, refuses anything that is not public, and connects to the exact address
  it checked. That covers redirects and sub-resources with no extra code.

Limits: a request sent through a paid or self-hosted proxy leaves from that
proxy, so only the first URL is checked here. The guard connects directly and
does not use HTTP_PROXY. The plain HTTP tier uses curl, which skips the guard
for any host listed in NO_PROXY, so leave that unset on a scraping server.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import structlog

log = structlog.get_logger()

CONNECT_TIMEOUT = 15.0
RESOLVE_TIMEOUT = 10.0
NEXT_ADDRESS_DELAY = 0.3  # start on the next address when one has not answered yet
HEADER_TIMEOUT = 30.0
IDLE_TIMEOUT = 300.0  # no bytes in either direction
MAX_HEADER_BYTES = 64 * 1024

_V6_PUBLIC = ipaddress.ip_network("2000::/3")
# Tunnels that carry an IPv4 address inside, and documentation ranges that
# Python 3.12 does not know about.
_V6_REFUSED = tuple(ipaddress.ip_network(n) for n in ("2002::/16", "2001::/32", "3fff::/20"))
_REFUSED = frozenset({"168.63.129.16"})  # Azure's host service, on a public address

# Name lookups block a thread. Their own pool keeps a few slow names from
# holding up every other fetch.
_dns = ThreadPoolExecutor(max_workers=64, thread_name_prefix="egress-dns")


class UnsafeURLError(ValueError):
    """The URL points somewhere we refuse to fetch."""


class ResolveError(UnsafeURLError):
    """The host has no address at all (not a safety refusal)."""


def is_public_ip(value: str) -> bool:
    """True only for an address on the public internet."""
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:  # includes scoped addresses such as fe80::1%eth0 on some platforms
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return is_public_ip(str(ip.ipv4_mapped))
        if ip not in _V6_PUBLIC or any(ip in net for net in _V6_REFUSED):
            return False
    return str(ip) not in _REFUSED and ip.is_global and not ip.is_multicast and not ip.is_reserved


def _check_addresses(host: str, infos: list) -> list[str]:
    addrs = list(dict.fromkeys(info[4][0] for info in infos))
    if not addrs:
        raise ResolveError(f"Could not resolve host '{host}'")
    # One private answer is enough to refuse: a mixed answer is how a name
    # that sometimes points inside gets past a check.
    for addr in addrs:
        if not is_public_ip(addr):
            raise UnsafeURLError(f"Host resolves to a non-public address ({addr})")
    return addrs


def resolve_public(host: str) -> list[str]:
    """Every address of ``host``, or raise when any of them is not public."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise ResolveError(f"Could not resolve host '{host}'") from e
    return _check_addresses(host, infos)


def assert_safe_url(url: str) -> None:
    """Refuse other schemes, sign-in details in the URL, and non-public hosts."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        _ = parsed.port  # raises on a port that is not a number
    except ValueError as e:
        raise UnsafeURLError("Invalid URL") from e
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError(f"Unsupported scheme: {parsed.scheme or 'none'}")
    if not host:
        raise UnsafeURLError("URL has no host")
    if "@" in parsed.netloc or "\\" in url:
        raise UnsafeURLError("URL must not hold a user name, a password or a backslash")
    resolve_public(host)


async def ensure_safe_url(url: str) -> None:
    """:func:`assert_safe_url` without blocking the event loop on DNS."""
    await _in_dns_pool(assert_safe_url, url)


async def _in_dns_pool[T](func: Callable[[str], T], value: str) -> T:
    try:
        return await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(_dns, func, value), RESOLVE_TIMEOUT)
    except TimeoutError as e:
        raise ResolveError(f"Looking up '{value}' took too long") from e


def connect_public(host: str, port: int, timeout: float) -> socket.socket:
    """``socket.create_connection`` to the address that was checked."""
    error: OSError | None = None
    for addr in resolve_public(host):
        try:
            return socket.create_connection((addr, port), timeout=timeout)
        except OSError as e:
            error = e
    raise error or OSError("no address")


# --------------------------------------------------------------- guard proxy


class _Relay:
    """Copies bytes both ways and gives up only when both directions are quiet."""

    def __init__(self) -> None:
        self.last = asyncio.get_running_loop().time()

    async def pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        now = asyncio.get_running_loop().time
        try:
            while True:
                wait = self.last + IDLE_TIMEOUT - now()
                try:
                    data = await asyncio.wait_for(reader.read(65536), max(wait, 0.01))
                except TimeoutError:
                    if now() - self.last < IDLE_TIMEOUT:
                        continue  # the other direction was busy
                    writer.close()
                    return
                self.last = now()
                if not data:
                    break
                writer.write(data)
                await writer.drain()
                self.last = now()
            if writer.can_write_eof():
                writer.write_eof()
        except OSError:
            writer.close()


async def _dial(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to the first checked address that answers, starting them one by one."""
    waiting = await _in_dns_pool(resolve_public, host)
    trying: set[asyncio.Task] = set()
    error: BaseException = OSError("no address")
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            while waiting or trying:
                if waiting:
                    trying.add(asyncio.create_task(asyncio.open_connection(waiting.pop(0), port)))
                done, trying = await asyncio.wait(
                    trying, timeout=NEXT_ADDRESS_DELAY if waiting else None,
                    return_when=asyncio.FIRST_COMPLETED)
                won = [t for t in done if t.exception() is None]
                for extra in won[1:]:
                    extra.result()[1].close()
                if won:
                    return won[0].result()
                for task in done:
                    error = task.exception() or error
    finally:
        for task in trying:
            task.add_done_callback(_close_late)
            task.cancel()
    raise error


def _close_late(task: asyncio.Task) -> None:
    """Close a connection that opened just as it was cancelled."""
    if not task.cancelled() and task.exception() is None:
        task.result()[1].close()


_HOP_HEADERS = (b"proxy-", b"connection:", b"keep-alive:")


async def _response_head(reader: asyncio.StreamReader) -> bytes:
    """The site's answer up to its body, telling the client not to reuse the connection.

    A client that kept it open could send its next request, for another host,
    to this site.
    """
    out = b""
    while True:
        head = await reader.readuntil(b"\r\n\r\n")
        first, *headers = head[:-4].split(b"\r\n")
        if first.partition(b" ")[2].startswith(b"1"):
            out += head  # an interim answer such as 103; the real one follows
            if len(out) > MAX_HEADER_BYTES:
                raise OSError("too many interim answers")
            continue
        kept = [h for h in headers if not h.lower().startswith(_HOP_HEADERS)]
        return out + b"\r\n".join([first, *kept, b"Connection: close"]) + b"\r\n\r\n"


def _target(method: str, target: str) -> tuple[str, int, str]:
    """(host, port, path) of a proxy request line."""
    parsed = urlsplit(f"//{target}" if method == "CONNECT" else target)
    if method != "CONNECT" and parsed.scheme != "http":
        raise ValueError("only http can be forwarded")
    if not parsed.hostname:
        raise ValueError("no host")
    port = parsed.port or (443 if method == "CONNECT" else 80)
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    return parsed.hostname, port, path


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    upstream: asyncio.StreamWriter | None = None

    async def answer(status: str) -> None:
        head = f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        writer.write(head.encode())
        await writer.drain()

    try:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT)
            first, *headers = head[:-4].split(b"\r\n")
            method, target, _version = first.decode("latin-1").split(" ")
            host, port, path = _target(method, target)
        except (ValueError, asyncio.LimitOverrunError):
            await answer("400 Bad Request")
            return
        try:
            up_reader, upstream = await _dial(host, port)
        except ResolveError:
            if method == "CONNECT":
                await answer("502 Bad Gateway")
            return
        except UnsafeURLError as e:
            log.warning("egress_refused", host=host, port=port, reason=str(e))
            await answer("403 Forbidden")
            return
        except (OSError, TimeoutError):
            # Plain http: hang up, so the caller sees a failed connection and not
            # an answer that looks like it came from the site.
            if method == "CONNECT":
                await answer("502 Bad Gateway")
            return

        relay = _Relay()
        if method == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        else:
            # One request per connection: a second one could name another host.
            kept = [h for h in headers if not h.lower().startswith(_HOP_HEADERS)]
            upstream.write(b"\r\n".join(
                [f"{method} {path} HTTP/1.1".encode("latin-1"), *kept, b"Connection: close"]
            ) + b"\r\n\r\n")
            sending = asyncio.create_task(relay.pipe(reader, upstream))
            try:
                async with asyncio.timeout(IDLE_TIMEOUT):
                    writer.write(await _response_head(up_reader))
            except BaseException:
                sending.cancel()
                raise
            await asyncio.gather(sending, relay.pipe(up_reader, writer))
            return
        await asyncio.gather(relay.pipe(reader, upstream), relay.pipe(up_reader, writer))
    except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass  # the client or the site went away
    finally:
        for w in (upstream, writer):
            if w is not None:
                with contextlib.suppress(OSError):
                    w.close()


_lock = threading.Lock()
_proxy_url: str | None = None


def guard_proxy_url() -> str:
    """Address of this process's guard proxy, started on first use.

    It has its own thread and event loop because fetches come from several
    loops and from worker threads.
    """
    global _proxy_url
    with _lock:
        if _proxy_url is None:
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, name="egress-guard", daemon=True).start()
            server = asyncio.run_coroutine_threadsafe(
                asyncio.start_server(_handle, "127.0.0.1", 0, limit=MAX_HEADER_BYTES), loop
            ).result(timeout=10)
            _proxy_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            log.info("egress_guard_started", url=_proxy_url)
        return _proxy_url


def guard_browser_proxy() -> dict[str, str]:
    """The guard as a Playwright ``proxy`` option."""
    return {"server": guard_proxy_url()}
