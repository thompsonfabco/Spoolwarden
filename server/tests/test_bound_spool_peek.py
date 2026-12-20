"""Pending storage displays must not create the evidence they are trying to verify."""
from unittest.mock import Mock

import pytest

from spoolwarden import config, datastore_mode, demo, inventory_identity as identity, storage
from spoolwarden.inventory_port import inventory_provider, peek_bound_spools
from test_storage_authority import BIRTH, client, interrupt, reopen  # noqa: F401


def epoch(client):
    return identity._epoch_path("native", client.base_url, False)


@pytest.mark.parametrize("state", ["missing", "damaged", "unreadable", "matching", "rotated"])
@pytest.mark.parametrize("bound", [False, True])
def test_generation(client, monkeypatch, bound, state):
    plan = interrupt(client) if bound else None
    path = epoch(client)
    origin = identity.client_authority(client)
    if state == "missing":
        path.unlink()
    elif state == "damaged":
        path.write_bytes(b"bad")
    elif state == "rotated":
        identity.rotate(config.load(), expected=origin)
    elif state == "unreadable":
        read = identity.safe_fs.read_bytes

        def denied(target, **kwargs):
            if target == path:
                raise PermissionError
            return read(target, **kwargs)

        monkeypatch.setattr(identity.safe_fs, "read_bytes", denied)
    before = path.read_bytes() if path.exists() else None
    get = Mock(wraps=client.get)
    monkeypatch.setattr(client, "get", get)
    if bound:
        if state == "matching":
            rows = peek_bound_spools(client, plan)
            assert [r.authority for r in rows] == [origin] * 3
            get.assert_called_once_with("spool")
        else:
            with pytest.raises(storage.InventoryChanged) as err:
                peek_bound_spools(client, plan)
            assert isinstance(err.value, storage.InventoryMismatch) == (state == "rotated")
            get.assert_not_called()
        assert reopen().rename_plan == plan and client.moves == [1]
    elif state in ("damaged", "unreadable"):
        with pytest.raises((ValueError, PermissionError)):
            inventory_provider(client).list_spools()
    else:
        rows = inventory_provider(client).list_spools()
        assert rows[0].authority == path.read_text()
        assert (rows[0].authority == origin) == (state == "matching")
    if bound or state != "missing":
        assert (path.read_bytes() if path.exists() else None) == before


@pytest.mark.parametrize("fault", ["missing", "rotated", "mode", "backend", "url", "guard"])
def test_change_during_list(client, monkeypatch, fault):
    plan = interrupt(client)
    path = epoch(client)
    get = client.get

    def change(key):
        rows = get(key)
        if fault == "missing":
            path.unlink()
        elif fault == "rotated":
            identity.rotate(config.load())
        elif fault == "mode":
            monkeypatch.setattr(demo, "is_on", lambda: True)
        elif fault == "backend":
            client.inventory_backend_key = "other"
        elif fault == "url":
            client.base_url += "/new"
        else:
            guard = datastore_mode.guard_store

            def refuse(code, target):
                if code == "I05":
                    raise datastore_mode.DatastoreRefused("sealed")
                return guard(code, target)

            monkeypatch.setattr(datastore_mode, "guard_store", refuse)
        return rows

    monkeypatch.setattr(client, "get", change)
    with pytest.raises(datastore_mode.DatastoreRefused if fault == "guard" else storage.InventoryChanged):
        peek_bound_spools(client, plan)
    assert path.exists() == (fault != "missing")


@pytest.mark.parametrize("bound", [True, False], ids=["generation", "registration"])
@pytest.mark.parametrize("fault", ["none", "missing", "duplicate", "lost", "malformed", "different", "observed",
                                   "paired", "plan", "tag", "legacy"])
def test_all_registrations(client, monkeypatch, bound, fault):
    plan = interrupt(client)
    rows = client.get("spool")
    if not bound:
        del plan["authority"]
        client.inventory_backend_key = None
    if fault == "missing":
        rows.pop()
    elif fault == "duplicate":
        rows.append(rows[-1])
    elif fault == "lost":
        del rows[-1]["registered"]
    elif fault == "malformed":
        rows[-1]["registered"] = "?"
    elif fault == "different":
        rows[0]["registered"] = BIRTH[3]
    elif fault == "observed":
        rows[0] = identity.ObservedSpool(rows[0], "b" * 64)
    elif fault == "paired":
        client.paired_inventory_authority = Mock(side_effect=AssertionError)
    elif fault == "plan":
        plan["registered"][3] = None
    elif fault == "tag":
        client.inventory_backend_key = None if bound else "native"
    elif fault == "legacy":
        plan.pop("authority", None)
        del plan["registered"]
    monkeypatch.setattr(client, "get", lambda key: rows)
    if fault == "none":
        result = peek_bound_spools(client, plan)
        assert result == rows
        assert all(isinstance(row, identity.ObservedSpool) == bound for row in result)
    else:
        with pytest.raises(storage.InventoryChanged):
            peek_bound_spools(client, plan)


def test_demo_seed_and_normal_first_write(client, monkeypatch, tmp_path):
    monkeypatch.setattr(demo, "folder", lambda: tmp_path / "demo")
    monkeypatch.setattr(demo, "inventory_generation", lambda: "existing-demo")
    args = ("native", client.base_url, True)
    assert identity.peek_dataset_id(*args) == identity.dataset_id(*args)
    assert not (tmp_path / "demo").exists()
    assert identity.peek_dataset_id(*args[:2], False) is None
    assert not epoch(client).parent.exists()
    client.post = Mock(return_value={"id": 9})
    row = inventory_provider(client).create_spool({})
    assert row.authority == epoch(client).read_text()
    client.post.assert_called_once_with("spool", {})
