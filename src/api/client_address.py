"""The address a request came from."""

from starlette.requests import Request

from src.config.settings import get_settings


def client_address(request: Request) -> str:
    """The caller's address, for limits.

    A caller can write anything in X-Forwarded-For; only the entries that our own
    proxies added at its end are true. With ``TRUSTED_PROXY_HOPS`` proxies in
    front, the caller is that many entries from the end. Without any, the header
    is not read.
    """
    peer = request.client.host if request.client else "unknown"
    hops = get_settings().trusted_proxy_hops
    if hops < 1:
        return peer
    seen = [a.strip() for a in ",".join(
        request.headers.getlist("x-forwarded-for")).split(",") if a.strip()]
    return seen[-hops] if len(seen) >= hops else peer
