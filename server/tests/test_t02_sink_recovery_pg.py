"""PostgreSQL delivery checks with the same producer and child as HOME."""
from unittest.mock import patch

import pytest

from spoolwarden import datastore_mode as dm, event_sink, events, inventory, webhooks
from spoolwarden.events import sink as routing
from test_t02_sink_recovery import (
    MOVE, _direct_move, _fresh, _identity, _move_refused_before_inventory_change,
    _prepare, _read, _web_move_reconciliation, _writer,
)


# what the `kit` fixture is given here: True, the PostgreSQL store
BACKENDS = [pytest.param(True, id="pg", marks=pytest.mark.datastore_legacy_split)]


@pytest.fixture
def kit(request, tmp_path, monkeypatch, spoolman_url, provision_audit_parent):
    assert request.param is True and dm.read_mode().mode == dm.LEGACY_SPLIT
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    request.getfixturevalue("pg_store")
    connect = request.getfixturevalue("pg_role_conn")
    provision_audit_parent()
    return _prepare(True, connect, tmp_path, monkeypatch, spoolman_url)


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
def test_direct_move(kit):
    _direct_move(kit)


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
@pytest.mark.parametrize("stage", ["lost", "abort"])
def test_web_move_reconciliation(kit, stage):
    _web_move_reconciliation(kit, stage)


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
def test_move_refused_before_inventory_change(kit, monkeypatch):
    _move_refused_before_inventory_change(kit, monkeypatch)


@pytest.mark.parametrize("kit", BACKENDS, indirect=True)
def test_service_cannot_use_cli_actor_but_helper_can(kit, monkeypatch):
    """Select the helper branch in the fixture, never change the OS identity."""
    from spoolwarden.enterprise.store import audit_spool
    from spoolwarden.enterprise.store.errors import PermissionDenied

    pg, sm, sid, path, connect = kit
    assert not routing._is_root()
    before = [audit_spool.backlog_count(source=s) for s in ("root", "service")]
    with pytest.raises(PermissionDenied) as refused:
        events.write(MOVE, {"type": "spool", "id": str(sid)}, "cli", {"spool": str(sid)})
    assert refused.value.sqlstate == "42501"
    assert not _read(pg)
    _writer(connect, [])
    assert [audit_spool.backlog_count(source=s) for s in ("root", "service")] == before
    with monkeypatch.context() as helper, patch.object(webhooks, "enqueue") as enqueue:
        helper.setattr(routing, "_is_root", lambda: True)
        with event_sink.acting("cli"):
            result = inventory.edit_spool(sm, sid, location="Shelf B", dry=False)
        event = result["event"]
        assert event["actor"]["type"] == "cli" and event["data"]["spool"] == str(sid)
        enqueue.assert_called_once_with(event)
    assert _fresh(pg, path)["before"] == [_identity(event)]
    _writer(connect, [event], "sw_helper_w")
