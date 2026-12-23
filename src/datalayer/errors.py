"""The one error shape of the ecosystem contract."""

from __future__ import annotations

STATUS = {
    "invalid_request": 400,
    "idempotency_key_missing": 400,
    "unauthorized": 401,
    "spend_cap_reached": 402,
    "missing_scope": 403,
    "not_found": 404,
    "request_in_progress": 409,
    "too_large": 413,
    "idempotency_key_reused": 422,
    "rate_limited": 429,
    "internal": 500,
    "unavailable": 503,
}


class ApiError(Exception):
    """A refusal or failure to show the caller. ``message`` must hold no secret."""

    def __init__(
        self, code: str, message: str, field: str | None = None, retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code, self.message, self.field = code, message, field
        self.retry_after = retry_after
        self.status = STATUS[code]

    def body(self, request_id: str) -> dict[str, str | None]:
        return {"error": self.message, "code": self.code, "field": self.field,
                "request_id": request_id}
