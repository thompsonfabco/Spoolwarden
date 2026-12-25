"""A Hub whose read pool is full, as waiting sign-in lookups fill it, and the location changes after a move that stopped."""
from __future__ import annotations

import contextlib
import time
from types import SimpleNamespace

import pytest
from test_console_core import app, helper  # noqa: F401 - the setup page's fixtures
from test_datastore_ready import bound_database  # noqa: F401 - a real database of its own
from test_setup_page import env  # noqa: F401
from test_w01_t06_3 import posix_only
from test_w01_t09_1 import real, rec  # noqa: F401 - fixtures

from spoolwarden import config, datastore_mode as dm, datastore_status as ds, inventory, locations_cli, output, storage, storage_api
from spoolwarden.cli import cmd_datastore
from spoolwarden.enterprise import store
from spoolwarden.apply import executor
from spoolwarden.inventory_client import InventoryError

LOOKS = 8       # looks at the full Hub, spread over the pool's two-second timeouts


@contextlib.contextmanager
def _full_pool():
    """Every connection of the Hub's read pool (the Hub runs in this process) is taken for the whole block, so each of
    its reads waits for one and is told the database is busy, however many checkouts a request makes."""
    reads = store.get("service").read._connector  # the Hub's own read pool
    held = []                                     # the checkouts kept open
    base = f"https://127.0.0.1:{config.load()['port']}/api/"    # read while the pool still answers
    try:
        for _ in range(reads._spec.max_size):
            one = reads.connection()
            one.__enter__()
            held.append(one)
        yield base
    finally:
        for one in held:
            with contextlib.suppress(Exception):    # the server may have ended an idle one
                one.__exit__(None, None, None)


@posix_only
@pytest.mark.datastore_record      # it has a record of its own
def test_datastore_show_says_busy_while_waiting_lookups_fill_the_pool(real, capsys):
    assert cmd_datastore._handle_show(SimpleNamespace()) == 0
    capsys.readouterr()
    seen = []
    with _full_pool() as base:
        for _ in range(LOOKS):
            start = time.monotonic()
            info = executor.https_local_refusal(base + "info", timeout=20).rsplit("/api/", 1)[-1]
            took = round(time.monotonic() - start, 1)
            code = cmd_datastore._handle_show(SimpleNamespace())
            busy = ds.view(ready=ds.ask_hub).get("busy", False)
            seen.append((info, took, code, busy, " ".join(capsys.readouterr().out.split())[-160:]))
            time.sleep(0.3)
    assert all(code == 1 and busy and "busy: " in out for _i, _t, code, busy, out in seen), [s[:4] for s in seen]


@pytest.fixture
def no_inventory(monkeypatch):
    """No Hub answers, so the spool counts a location change reads first cannot be read."""
    def refuse(_sm):
        raise InventoryError("no answer")

    monkeypatch.setattr(executor, "https_local_refusal", lambda url, **_kw: f"{url} does not answer (URLError)")
    monkeypatch.setattr(storage, "current", lambda: None)
    monkeypatch.setattr(storage_api, "_base", lambda: None)
    monkeypatch.setattr(inventory, "_used_locations", refuse)


def _open_a_change(capsys) -> str:
    """What `locations sealed`, `edit` and `default-overflow` say before their change (they share this first step)."""
    output.reset()
    assert locations_cli._open_plan(object) == output.FAILED
    return " ".join("".join(capsys.readouterr()).split())


@posix_only
def test_a_location_change_names_the_way_on_of_a_move_stopped_after_its_activation(rec, capsys, no_inventory):
    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    ds.publish("activate", run="a" * 8)
    said = _open_a_change(capsys)
    assert ds.ACTIONS[f"{ds.STOPPED}.resume"] in said and "inventory did not answer" not in said, said


@posix_only
def test_a_location_change_names_no_way_on_while_the_move_runs(rec, capsys, no_inventory):
    rec(dm.ENTERPRISE_PG, cutover_id="a" * 32)
    with ds.running():
        ds.publish("activate", run="a" * 8)
        said = _open_a_change(capsys)
    assert "datastore migrate" not in said and "inventory did not answer" in said, said
