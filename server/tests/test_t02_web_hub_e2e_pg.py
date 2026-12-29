"""The same web unit to Hub deliveries as test_t02_web_hub_e2e.py, with the Hub's events in PostgreSQL."""
import pytest

from spoolwarden import datastore_mode as dm
from test_t02_web_hub_e2e import (  # noqa: F401 - prepared is a fixture
    _hub_away_then_web_restart_delivers_once, _web_start_delivers_one_move, prepared,
)

BACKENDS = [pytest.param(True, id="pg")]  # the store of the Hub


@pytest.fixture
def kit(request, prepared, provision_audit_parent):  # noqa: F811
    assert request.param is True and dm.read_mode().mode == dm.LEGACY_SPLIT
    request.getfixturevalue("pg_store")
    connect = request.getfixturevalue("pg_role_conn")
    provision_audit_parent()
    return prepared(True, connect)


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
def test_web_start_delivers_one_move(kit, tmp_path):
    _web_start_delivers_one_move(kit, tmp_path)


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
def test_hub_away_then_web_restart_delivers_once(kit, tmp_path, caplog):
    _hub_away_then_web_restart_delivers_once(kit, tmp_path, caplog)
