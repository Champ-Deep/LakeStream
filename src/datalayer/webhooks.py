"""Signed events from other products (section 4 of the ecosystem contract).

The signature follows https://www.standardwebhooks.com. A product's secrets are a
setting, separated by spaces: one for each sender, or an old and a new one while a
secret is changed.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import time
from collections.abc import Mapping

import structlog

from src.config.settings import get_settings
from src.datalayer.errors import ApiError
from src.datalayer.keys import Key

log = structlog.get_logger()

HARBINGER = "/api/v1/webhooks/harbinger"
MAX_AGE = 300  # seconds


def _secrets(setting: str) -> list[bytes]:
    found = []
    for secret in setting.split():
        try:
            raw = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
        except binascii.Error:
            raw = b""
        if 24 <= len(raw) <= 64:
            found.append(raw)
        else:
            log.error("data_layer_webhook_secret_unusable")
    return found


def check_signature(headers: Mapping[str, str], body: bytes) -> Key:
    """Harbinger, when it signed this body in the last 5 minutes. Otherwise an ApiError."""
    event, sent = headers.get("webhook-id", ""), headers.get("webhook-timestamp", "")
    fresh = re.fullmatch(r"[0-9]{1,12}", sent) and abs(time.time() - int(sent)) <= MAX_AGE
    given = [s.removeprefix("v1,").encode() for s in headers.get("webhook-signature", "").split()
             if s.startswith("v1,")]
    signed = f"{event}.{sent}.".encode() + body
    good = False
    for secret in _secrets(get_settings().data_layer_harbinger_webhook_secrets):
        mine = base64.b64encode(hmac.new(secret, signed, hashlib.sha256).digest())
        good |= any([hmac.compare_digest(mine, s) for s in given])
    if not (good and fresh and re.fullmatch(r"[\x21-\x7e]{1,200}", event)):
        raise ApiError("unauthorized", "The signature is missing, wrong or too old")
    return Key(None, "harbinger", frozenset())
