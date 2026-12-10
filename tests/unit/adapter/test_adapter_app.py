"""The standalone adapter service: token auth and route wiring, no DB."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.adapter import app as adapter_app

TOKEN = "test-token-123"


@pytest.fixture
def client():
    settings = adapter_app.get_settings()
    with patch.object(settings, "adapter_api_token", TOKEN):
        yield TestClient(adapter_app.app)


def test_health_needs_no_key(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"


@pytest.mark.parametrize("path", ["/fetch", "/api/champset/fetch"])
def test_fetch_refuses_missing_or_wrong_key(client, path):
    assert client.post(path, json={"url": "https://example.com"}).status_code == 401
    r = client.post(path, json={"url": "https://example.com"}, headers={"X-API-Key": "nope"})
    assert r.status_code == 401


def test_refuses_everything_when_no_token_is_configured():
    settings = adapter_app.get_settings()
    with patch.object(settings, "adapter_api_token", ""):
        r = TestClient(adapter_app.app).post(
            "/rows", json={"domain": "example.com"}, headers={"X-API-Key": "anything"},
        )
    assert r.status_code == 503


def test_key_works_as_header_or_bearer(client):
    fake = AsyncMock(return_value={"success": True, "text": "hi", "title": "t"})
    with patch("src.adapter.champset.fetch_page", fake):
        a = client.post("/fetch", json={"url": "https://e.com"}, headers={"X-API-Key": TOKEN})
        b = client.post("/fetch", json={"url": "https://e.com"},
                        headers={"Authorization": f"Bearer {TOKEN}"})
    assert a.status_code == b.status_code == 200
    assert a.json()["text"] == "hi"


def test_rows_validation_error_is_422(client):
    r = client.post("/rows", json={"domain": "example.com", "template": "nope"},
                    headers={"X-API-Key": TOKEN})
    assert r.status_code == 422
    assert "Unknown template" in r.json()["detail"]
