"""A Hub whose database is down, busy or silent says so: in the `config` menu, on the Devices and History tabs of the
Hub page, to the Tag Reader and over the API."""
from __future__ import annotations

import asyncio
import io
import json
import sys
from types import SimpleNamespace

import pytest

from spoolwarden import cli, config, locations_cli, reader_api, safe_fs, station_requests, storage
from spoolwarden.api import middleware
from spoolwarden.cli import config_menu
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.inventory_client import InventoryError
from spoolwarden.moved_store import Unreachable
from spoolwarden.setup_console import history_tab

from fakes.hub_settings import NATIVE
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from test_setup_page import app, client, env, helper, manager, post  # noqa: F401  (fixtures)


# ----- D5
# A new name typed in General, Save, back to the list, leave, and yes to leaving unsaved.
RENAME_AND_SAVE = "2\n1\nShelf Z\ns\nq\nq\ny\n"


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """A 0.8.0 Hub of this test's own, its settings saved (in the database when the test asks for `moved_pg` first)."""
    for name in ("etc", "state", "opt", "bk"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv("SPOOLWARDEN_BACKUPS" if name == "bk" else f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setattr(config.socket, "gethostname", lambda: "workshop")    # the Hub's own name is a placeholder here
    config.save(dict(NATIVE))


def _menu(monkeypatch, capsys, before_save, typed=RENAME_AND_SAVE) -> tuple[int, str]:
    """`config --numbered` with `before_save()` run when the save is chosen: the exit code and all it printed."""
    real = config_menu._ConfigMenu.save

    def save(self):
        before_save()
        real(self)

    monkeypatch.setattr(config_menu._ConfigMenu, "save", save)
    monkeypatch.setattr(sys, "stdin", io.StringIO(typed))
    rc = cli.main(["config", "--numbered"])
    got = capsys.readouterr()
    return rc, " ".join((got.out + got.err).split())


def test_save_with_the_database_down_keeps_the_menu_and_the_changes(moved_pg, folders, monkeypatch, capsys):  # noqa: F811
    def down(process="service"):
        raise StoreUnavailable("no database", reason="test")

    rc, out = _menu(monkeypatch, capsys, lambda: monkeypatch.setattr(store, "get", down))
    assert "nothing was saved: the database does not answer" in out, out
    assert "Nothing saved." in out and rc == 5, out


def test_save_while_another_task_holds_the_settings_keeps_the_menu_and_the_changes(folders, monkeypatch, capsys):
    def held(*args, **kwargs):
        raise safe_fs.LockWaitExpired("the settings are held by another task")

    rc, out = _menu(monkeypatch, capsys, lambda: monkeypatch.setattr(config, "save_changes", held))
    assert "nothing was saved: the settings are held by another task" in out, out
    assert "Nothing saved." in out and rc == 5, out


# A new name for the one location, from the list or the location's own screen; Save twice; then leave.
STORAGE_SAVES = {"list": "3\n1\n1\nShelf Z\nq\ns\ns\nq\nq\n", "location": "3\n1\n1\nShelf Z\ns\ns\nq\nq\nq\n"}


@pytest.mark.parametrize("screen", sorted(STORAGE_SAVES))
def test_a_save_in_storage_locations_with_the_database_down_keeps_the_changes(screen, moved_pg, folders,  # noqa: F811
                                                                              monkeypatch, capsys):
    config.save({**NATIVE, "locations": ["Shelf A"]})
    monkeypatch.setattr(locations_cli, "default_spoolman", locations_cli.NoSpools)    # an inventory with no spools
    real, saves = store.get, []

    def down(process="service"):
        raise StoreUnavailable("no database", reason="test")

    def first_save_finds_no_database():
        saves.append(None)
        monkeypatch.setattr(store, "get", down if len(saves) == 1 else real)

    rc, out = _menu(monkeypatch, capsys, first_save_finds_no_database, STORAGE_SAVES[screen])
    assert "nothing was saved: the database does not answer" in out, out
    assert rc == 0 and len(saves) == 2, out
    assert [x.name for x in storage.peek().locations][:2] == ["Shelf Z", "Shelf A"], out    # stored by the second Save


# ----- C15
def test_a_busy_database_is_not_told_as_an_unreadable_certificate(app, monkeypatch):  # noqa: F811
    def busy():
        raise Unreachable("pool exhausted", reason="busy")

    monkeypatch.setattr(station_requests, "pending", busy)
    got = post(client(app), "stations/requests", {})
    assert got.status_code == 503, got.text
    assert "certificate" not in got.text and got.json()["code"] == "ent_db_unavailable", got.text


# ----- C16
def test_the_reader_gets_the_outage_sentence_as_its_message(env):  # noqa: F811
    class Tokens:
        def identify(self, token):
            raise Unreachable("no database")

    reader = reader_api.Reader(SimpleNamespace(kit_bridge=None), None, lan_cidrs=("192.0.2.0/24",), tokens=Tokens(),
                               queue=SimpleNamespace(kit_fn=object()), seen=object())
    request = SimpleNamespace(client=SimpleNamespace(host="192.0.2.5"), headers={}, state=SimpleNamespace())

    async def unused(request):
        raise AssertionError("not reached")

    got = asyncio.run(reader._gated(unused)(request))
    body = json.loads(got.body)
    assert got.status_code == 503
    assert body["message"] == "The Hub's database does not answer; try again", body


# ----- C17
UNSURE = "The database did not confirm the change. It may have been stored: check before you try again."


def _lost_answer(*args, **kwargs):
    raise InventoryError("no answer", unsure=True)


def test_the_api_tells_a_write_without_an_answer_as_unconfirmed():
    got = middleware._to_response(InventoryError("no answer", unsure=True))
    body = json.loads(got.body)
    assert (got.status_code, body["error"], body["message"]) == (500, "ent_db_unconfirmed", UNSURE), body


def test_the_hub_page_tells_an_undo_without_an_answer_as_unconfirmed(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(history_tab, "_call_undo", _lost_answer)
    got = post(client(app), "events/1/undo", {})
    assert got.status_code == 500, got.text
    assert got.json() == {"error": UNSURE, "code": "ent_db_unconfirmed"}
