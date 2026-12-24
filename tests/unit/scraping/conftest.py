"""The browser tests open pages of a small server on this machine, which the address check
refuses everywhere else. Only that one address is let through, and only when a test asks."""

from __future__ import annotations

import pytest

from src.utils import egress


@pytest.fixture
def local_pages(monkeypatch):
    real = egress.is_public_ip
    monkeypatch.setattr(egress, "is_public_ip", lambda ip: ip == "127.0.0.1" or real(ip))
