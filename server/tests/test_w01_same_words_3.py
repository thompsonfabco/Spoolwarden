"""A Hub whose pool is filled by waiting sign-in lookups, and the location changes after a move that stopped."""
from __future__ import annotations

import contextlib
import ssl
import threading
import time
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from test_console_core import app, helper  # noqa: F401 - the setup page's fixtures
from test_datastore_ready import bound_database  # noqa: F401 - a real database of its own
from test_setup_page import env  # noqa: F401
from test_w01_t06_3 import posix_only
from test_w01_t09_1 import real, rec  # noqa: F401 - fixtures

from spoolwarden import config, datastore_mode as dm, datastore_status as ds, inventory, locations_cli, output, storage, storage_api
from spoolwarden.cli import cmd_datastore
from spoolwarden.apply import executor
from spoolwarden.inventory_client import InventoryError

ASKERS = 38     # signed-in requests at once, as many as the end-to-end run held
LOOKS = 8       # looks at the full Hub, spread over the pool's two-second timeouts


@contextlib.contextmanager
def _full_pool(database: str, pg_cluster):
    """Another session locks auth.session and signed-in requests keep asking: each lookup holds a pooled connection
    until it times out, and the next waiting one takes it."""
    base = f"https://127.0.0.1:{config.load()['port']}/api/"
    trusted = ssl.create_default_context(cafile=str(config.paths().etc / "cert.pem"))
    trusted.check_hostname = False
    on = threading.Event()      # set while the requests go on
    on.set()

    def ask():
        with httpx.Client(verify=trusted, trust_env=False, timeout=30) as c:
            while on.is_set():
                with contextlib.suppress(httpx.HTTPError):
                    c.get(base + "events", headers={"Authorization": "Bearer fks_" + "a" * 43})

    askers = [threading.Thread(target=ask, daemon=True) for _ in range(ASKERS)]
    with psycopg.connect(pg_cluster.conninfo(database)) as hog:
        hog.execute("LOCK TABLE auth.session IN ACCESS EXCLUSIVE MODE")
        for t in askers:
            t.start()
        try:
            time.sleep(4)
            yield base
        finally:
            on.clear()
            hog.rollback()
            for t in askers:
                t.join(30)


@posix_only
@pytest.mark.datastore_record      # it has a record of its own
def test_datastore_show_says_busy_while_waiting_lookups_fill_the_pool(real, pg_cluster, capsys):
    assert cmd_datastore._handle_show(SimpleNamespace()) == 0
    capsys.readouterr()
    seen = []
    with _full_pool(real.name, pg_cluster) as base:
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
        raise InventoryError("spoolman_unreachable")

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
