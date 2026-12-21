"""T04-8b part 2 rework: callers of the settings split between the files and the database."""
from __future__ import annotations

import pytest

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: F401 - fixtures
from spoolwarden import config, moved_store


@pytest.fixture(autouse=True)
def folders(monkeypatch, tmp_path):
    for name in ("SPOOLWARDEN_STATE", "SPOOLWARDEN_ETC"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))


def test_apply_sees_the_name_saved_in_the_database(moved_pg):
    from spoolwarden.apply import executor
    config.save({"server_name": "Bench"})
    assert executor._raw_config()["server_name"] == "Bench"


def test_apply_stops_when_the_name_cannot_be_read(moved_unreachable):
    from spoolwarden.apply import executor
    with pytest.raises(moved_store.Unreachable):
        executor._raw_config()
