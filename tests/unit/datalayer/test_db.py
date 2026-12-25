"""The address of the data layer's database."""

import pytest

from src.config.settings import get_settings
from src.datalayer import db


@pytest.mark.parametrize("password", ["not/shown", "not#shown", "not?shown", "not[shown"])
def test_an_address_that_cannot_be_read_is_explained(monkeypatch, password):
    monkeypatch.setattr(
        get_settings(), "data_layer_database_url", f"postgres://lake:{password}@db:5432/lake")
    with pytest.raises(db.NotConfiguredError, match="not a valid address") as e:
        db.database_url()
    assert password[:4] not in str(e.value)
    assert e.value.__suppress_context__  # so that Python does not print the first error


@pytest.mark.parametrize("url", [
    "postgres://lake:a%2Fb%23c@db:5432/lake", "postgresql://db/lake",
    "postgresql:///lake?host=/var/run/postgresql", "postgresql://u:p@a:1,b:2/lake"])
def test_other_addresses_pass(monkeypatch, url):
    monkeypatch.setattr(get_settings(), "data_layer_database_url", url)
    assert db.database_url() == url.replace("postgres://", "postgresql://")
