"""An unfinished location rename whose planned spools were marked empty or removed meanwhile."""
import sqlite3
from contextlib import closing

import pytest

from spoolwarden import config, inventory_identity, storage, storage_api
from spoolwarden.inventory_client import InventoryError
from spoolwarden.inventory_database import NativeInventory

from test_storage_authority import BIRTH, NEW, OLD, Client, client, interrupt, refuse, reopen, request_body  # noqa: F401


def archive(sm, sid):
    with closing(sqlite3.connect(sm.path)) as db:
        NativeInventory(db).archive_spool(sid)


def remove(sm, *gone):
    """The same inventory, without the spools `gone`: not listed, and not found when asked for."""
    real = sm.get

    def get(key):
        if key == "spool":
            return [row for row in real(key) if row["id"] not in gone]
        if int(key.split("/")[1]) in gone:
            raise InventoryError("no such spool", status=404)
        return real(key)

    sm.get = get


def test_spool_marked_empty_does_not_block_the_rename(client):
    interrupt(client)
    archive(client, 2)
    assert storage_api.save(client, request_body(client))["saved"]
    assert not reopen().rename_pending and client.moves == [1, 2, 3]
    with closing(sqlite3.connect(client.path)) as db:
        row = NativeInventory(db).get_spool(2)
    assert row["archived"] and row["location"] == NEW[1]


@pytest.mark.parametrize("gone", [(2,), (1, 2, 3)], ids=["one", "all"])
def test_removed_spool_does_not_block_the_rename(client, gone):
    interrupt(client)
    remove(client, *gone)
    assert storage_api.save(client, request_body(client))["saved"]
    assert not reopen().rename_pending
    assert client.moves == [1] + [sid for sid in (2, 3) if sid not in gone]


@pytest.mark.parametrize("gone", [(2,), (1, 2, 3)], ids=["one", "all"])
def test_removed_spool_with_another_identity_is_refused(client, gone):
    plan = interrupt(client)
    inventory_identity.rotate(config.load(), expected=plan["authority"])
    remove(client, *gone)
    original = storage._file().read_bytes()
    with pytest.raises(storage_api.StorageRefused) as error:
        storage_api.save(client, request_body(client))
    assert error.value.status == 409 and client.moves == [1]
    assert storage._file().read_bytes() == original


def test_marked_empty_spool_of_another_registration_is_refused(client, tmp_path):
    interrupt(client)
    other = Client(tmp_path / "other.db", client.positions(), {**BIRTH, 2: "2026-12-01T12:00:00Z"})
    archive(other, 2)
    refuse(other, mismatch=True)
    assert not other.moves


def test_rename_left_by_082_names_discard(client):
    """0.8.2 recorded no inventory identity, so saving again can never finish its plan."""
    storage.set_rename_plan({"renames": [["Box ", "Annex  ", True]],
                             "spools": [[i, old, new] for i, (old, new) in enumerate(zip(OLD, NEW), 1)]})
    assert storage_api.unfinished_rename() == {"rename_unfinished": "save"}
    for said in (storage_api.job_state()["error"], storage_api.say("storage_fix_rename_unfinished")):
        assert "Discard rename" in said
    with pytest.raises(storage_api.StorageRefused) as error:
        storage_api.save(client, request_body(client))
    assert "Discard rename" in str(error.value) and not client.moves
