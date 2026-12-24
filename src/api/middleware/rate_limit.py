"""Inbound API protection (v2.1): rate limiting + usage metering.

Two middlewares:

- RateLimitMiddleware: after auth. Redis fixed-window per minute for each API key,
  signed-in user or, for anybody else, client address. 429 + Retry-After.
  Fails open if Redis is unreachable.
- UsageMeteringMiddleware: after auth too, optional credit enforcement
  (402 when over the monthly allowance) and fire-and-forget usage recording
  for successful billable POSTs.
"""

import time
from uuid import UUID

import structlog
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from src.api.client_address import client_address
from src.config.settings import get_settings

log = structlog.get_logger()

_EXEMPT_PATHS = ("/api/health", "/ping")

_redis = None


async def _get_redis():
    global _redis
    if _redis is None:
        import redis.asyncio as aioredis

        settings = get_settings()
        _redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    return _redis


def _client_key(request) -> str:
    """Whose limit this counts for. Only a key or a sign-in that was checked counts."""
    for name in ("api_key_id", "user_id"):
        if value := getattr(request.state, name, None):
            return f"{name}:{value}"
    return f"address:{client_address(request)}"


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        settings = get_settings()
        path = request.url.path
        if (
            not settings.rate_limit_enabled
            or not path.startswith("/api/")
            or path.startswith(_EXEMPT_PATHS)
        ):
            return await call_next(request)

        window = int(time.time() // 60)
        key = f"ls:ratelimit:{_client_key(request)}:{window}"
        try:
            r = await _get_redis()
            count = await r.incr(key)
            if count == 1:
                await r.expire(key, 90)
        except Exception as e:
            log.warning("rate_limit_redis_unavailable", error=str(e))
            return await call_next(request)

        limit = settings.rate_limit_per_minute
        if count > limit:
            retry_after = 60 - int(time.time() % 60)
            return JSONResponse(
                status_code=429,
                content={
                    "success": False,
                    "error": f"Rate limit exceeded ({limit} requests/minute)",
                },
                headers={"Retry-After": str(retry_after)},
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(max(0, limit - count))
        return response


class UsageMeteringMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        from src.services.usage import (
            BILLABLE_PREFIXES,
            over_credit_limit,
            record_usage,
        )

        path = request.url.path
        billable = request.method == "POST" and path.startswith(BILLABLE_PREFIXES)
        if not billable:
            return await call_next(request)

        user_id_raw = getattr(request.state, "user_id", None)
        user_id = None
        if user_id_raw:
            try:
                user_id = UUID(str(user_id_raw))
            except ValueError:
                pass

        pool = None
        if user_id:
            try:
                from src.db.pool import get_pool

                pool = await get_pool()
                if await over_credit_limit(pool, user_id):
                    settings = get_settings()
                    return JSONResponse(
                        status_code=402,
                        content={
                            "success": False,
                            "error": (
                                f"Monthly credit limit reached "
                                f"({settings.free_monthly_credits} credits)"
                            ),
                        },
                    )
            except Exception as e:
                log.warning("credit_check_failed", error=str(e))

        response = await call_next(request)

        if pool is not None and response.status_code < 400:
            org_raw = getattr(request.state, "org_id", None)
            org_id = None
            if org_raw:
                try:
                    org_id = UUID(str(org_raw))
                except ValueError:
                    pass
            await record_usage(
                pool, endpoint=path, user_id=user_id, org_id=org_id
            )
        return response
