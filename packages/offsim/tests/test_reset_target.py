"""Which database ``--reset`` drops, and that naming it never shows the password."""

from __future__ import annotations

import pytest

from offsim.backfill import reset_target


def test_default_is_the_sim_database(monkeypatch):
    monkeypatch.delenv("OFFSIM_DATABASE_URL", raising=False)
    assert reset_target() == "offball_sim"


def test_url_from_the_environment_gives_only_the_name(monkeypatch):
    monkeypatch.setenv("OFFSIM_DATABASE_URL",
                       "postgresql://someone:s3cret@db.example:5432/offball_sim_x?password=s3cret")
    assert reset_target() == "offball_sim_x"


@pytest.mark.parametrize("url", [
    "postgresql://someone:s3cret@127.0.0.1:5432/offball",
    "postgresql://someone:s3cret@127.0.0.1:5432",
    "host=127.0.0.1 dbname=offball_sim password=s3cret",
    "offball_sim password=s3cret",
])
def test_refusal_does_not_repeat_the_connection_string(url):
    with pytest.raises(SystemExit) as refused:
        reset_target(url)
    assert "refusing to reset" in str(refused.value)
    assert "s3cret" not in str(refused.value)
