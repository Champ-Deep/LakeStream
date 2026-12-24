"""Ask the language model on our own server for JSON in a fixed shape.

Any server with an OpenAI-style ``/chat/completions`` works, such as llama.cpp, vLLM or
Ollama. Its calls are not in the spend ledger, so only an address that costs nothing for
each call belongs in ``DATA_LAYER_MODEL_URL``.

What the model says is never trusted as a fact: it picks keys and copies words, and
``extract`` checks both against the page.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import structlog

from src.config.settings import get_settings

log = structlog.get_logger()

_slots: asyncio.Semaphore | None = None


class ModelError(RuntimeError):
    """The model gave no usable answer."""


class TooLongError(ModelError):
    """The answer did not fit, so less should be asked at once."""


def configured() -> bool:
    return bool(get_settings().data_layer_model_url)


async def ask(rules: str, question: str, shape: dict[str, Any], max_tokens: int) -> dict[str, Any]:
    global _slots
    settings = get_settings()
    if _slots is None:
        _slots = asyncio.Semaphore(settings.data_layer_model_calls)
    headers = ({"Authorization": f"Bearer {settings.data_layer_model_key}"}
               if settings.data_layer_model_key else {})
    body = {
        "model": settings.data_layer_model, "temperature": 0, "max_tokens": max_tokens,
        "messages": [{"role": "system", "content": rules}, {"role": "user", "content": question}],
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "answer", "strict": True, "schema": shape}},
    }
    url = settings.data_layer_model_url.rstrip("/") + "/chat/completions"
    try:
        async with _slots, httpx.AsyncClient(
                timeout=settings.data_layer_model_timeout, trust_env=False) as client:
            resp = await client.post(url, json=body, headers=headers)
        resp.raise_for_status()
        choice = resp.json()["choices"][0]
        if choice.get("finish_reason") == "length":
            raise TooLongError("The answer was cut off")
        answer = json.loads(choice["message"]["content"])
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:
        log.warning("data_layer_model_failed", error=type(e).__name__)
        raise ModelError("The model gave no usable answer") from e
    if not isinstance(answer, dict):
        raise ModelError("The model gave no usable answer")
    return answer
