"""D642. F67: apply gives the inventory service's user search, through an ACL of its own, on the two settings folders,
so its restore-marker check can answer; perms, conninfo and acl with real accounts in a user namespace. F68: what a
fresh install and its Hub write themselves does not stop fresh activation (import_registry.Seeded)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import pytest

from spoolwarden import config, datastore_mode as dm, event_sink, hostlayout, pairing, storage
from spoolwarden.apply import executor
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import conversion_freeze, conversion_preflight, import_registry
from spoolwarden.import_adapters import core
from spoolwarden.profiles import builds, statexml
from test_w01_t05_7 import guest
from test_w01_t06_3 import Units, hub  # noqa: F401 - hub is a fixture
from test_w01_t07_8 import _first_install

TESTS = Path(__file__).resolve().parent                 # this folder, where the namespace's driver is
USERNS = ("unshare", "--user", "--map-root-user", "--map-auto", "--mount")    # root with the Hub's accounts


def _namespaces() -> bool:
    return sys.platform == "linux" and shutil.which("unshare") is not None and subprocess.run(
        [*USERNS, "true"], capture_output=True).returncode == 0


# The namespace tests run only where the box can map more than one account.
needs_accounts = pytest.mark.skipif(not _namespaces(), reason="needs user namespaces with subordinate ids")


def _drive(case: str, folder: Path, env: dict | None = None) -> tuple[dict, str]:
    """The driver's result and what it printed, run with real accounts."""
    env = {**os.environ, **(env or {})}
    env["PYTHONPATH"] = os.pathsep.join([str(TESTS.parent), str(TESTS), env.get("PYTHONPATH", "")])
    done = subprocess.run([*USERNS, sys.executable, str(TESTS / "inventory_access_driver.py"), case, str(folder)],
                          env=env, capture_output=True, text=True, timeout=240)
    assert done.returncode == 0, done.stdout + done.stderr
    line = next(x for x in done.stdout.splitlines() if x.startswith("RESULT "))
    return json.loads(line[7:]), done.stdout


@pytest.fixture
def folder():
    """A folder the other account can reach (pytest's own are closed), removed afterwards."""
    path = Path(tempfile.mkdtemp(prefix="invacc-"))
    path.chmod(0o755)
    yield path
    shutil.rmtree(path)


SEARCH = {"": 1, "enterprise": 1}          # the two folders: search, nothing else
# What every account may read below them: each gets an entry that gives the inventory user nothing.
CLOSED = {name: 0 for name in ("cert.pem", "bambu_hardware.xml", "inventory-api-clients.xml", "reader-ota.pub",
                               "notes.d", "enterprise/mtls_ca.pem")}


@needs_accounts
def test_the_account_gets_search_only_through_every_step(folder):
    got, _ = _drive("access", folder)
    nothing = {"listed": [], "read": [], "seen": [""]}           # before: the folder itself, nothing below it
    assert got["before"] == nothing and got["markers_before"] == ["", "unknown"]
    assert got["installed"]["listed"] == [] and got["installed"]["read"] == []
    assert "enterprise/restore-pending.xml" not in got["installed"]["seen"]
    assert got["entries"] == {**SEARCH, **CLOSED}
    # Of names it may now ask about, only ones that exist are answered; the marker is not one of them.
    assert got["installed"]["seen"] == ["", *sorted(["anthropic_key", "bambu_hardware.xml", "cert.pem", "config.json",
                                                     "config.xml", "enterprise", "enterprise/database.xml",
                                                     "enterprise/db", "enterprise/master.key", "enterprise/mtls_ca.pem",
                                                     "inventory-api-clients.xml", "key.pem", "notes.d",
                                                     "reader-ota.pub", "setup_code"])]
    assert got["after_install_d"] == {**SEARCH, **CLOSED}
    assert got["modes"] == got["modes_before"]                   # no mode bit changed: perms.check stays clean
    assert got["markers"] == {"absent": None, "present": ["", "unknown"], "damaged": ["", "unknown"],
                              "linked": ["", "unknown"], "dangling": ["", "unknown"]}
    for step in ("twice", "updated", "restored"):
        assert got[step] == {**SEARCH, **CLOSED}, step
    assert got["swapped"] == ["", "unknown"] and got["restored_marker"] is None
    assert got["unit_installed"] == {**SEARCH, **CLOSED}
    assert got["saved"]["read"] == [] and got["saved"]["listed"] == []
    assert got["removed"] == {} and got["removed_reach"] == nothing and got["removed_marker"] == ["", "unknown"]


@needs_accounts
def test_without_acls_apply_says_so_and_the_account_stays_closed(folder):
    got, printed = _drive("no_acl", folder)
    assert "keeps no access lists" in printed and "stays closed" in printed
    assert got == {"reach": {"listed": [], "read": [], "seen": [""]}, "marker": ["", "unknown"]}


@needs_accounts
@pytest.mark.datastore_record
def test_the_inventory_service_itself_is_ready_only_without_a_marker(hub, folder, pg_cluster, pg_template_db,
                                                                     monkeypatch):
    import psycopg
    import sw_pg

    name = "invacc_" + uuid4().hex  # a private copy of the migrated database
    units = Units(hostlayout.HUB_UNIT, hostlayout.INVENTORY_UNIT)
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: hub))
    monkeypatch.setattr(conversion_freeze, "_systemctl", units.run)
    monkeypatch.setattr(conversion_freeze, "_is_active", units.active)
    (hub.etc / "config.json").write_text('{"port": 8443, "server_name": "Fixture Hub", "inventory_backend": "native"}',
                                         encoding="utf-8")
    config._invalidate_load_cache()
    store.reset_for_tests()
    sw_pg._clone_database(pg_cluster, pg_template_db, name, psycopg, psycopg.sql)
    socket_dir = Path(pg_cluster.socket_dir)
    before = socket_dir.stat().st_mode & 0o7777
    try:
        sw_pg.write_database_xml(hub.etc, pg_cluster, name)
        exec(guest.BIND, {})
        store.reset_for_tests()
        got, _ = _drive("ready", folder, {"SPOOLWARDEN_TEST_DATASTORE_RECORD": str(dm.record_path()),
                                          "INVENTORY_ACCESS_HOOK": str(TESTS / "datastore_harness"),
                                          "INVENTORY_ACCESS_SOCKET": str(socket_dir)})
        assert got == {"root": 200, "before": 503, "absent": 200, "present": 503, "damaged": 503, "linked": 503,
                       "cleared": 200}
    finally:
        socket_dir.chmod(before)
        store.reset_for_tests()
        dm.forget_cache()
        sw_pg._drop_database(pg_cluster, name, psycopg, psycopg.sql)


# ---- F68: a fresh install counts as empty

def _fresh(tmp_path, monkeypatch) -> core.Source:
    """A first install's files: _first_install's, then what the Hub's first start, the first call that names it and
    apply's `first_build` write."""
    monkeypatch.setattr(event_sink, "_weight_hook", event_sink._weight_hook, raising=False)
    source = _first_install(tmp_path, monkeypatch, enterprise=False)
    storage.migrate_at_start()
    pairing.hub_id()
    builds.run_build(None)
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    return source


def _a_day_of_the_hub(monkeypatch, state: str = "ok") -> None:
    """The Hub's own start steps and its 5-minute round across a day. There are no services here, so the Checks rows
    are one row in `state`."""
    from spoolwarden import __main__ as main, status
    from spoolwarden.inventory import outbox

    monkeypatch.setattr(status, "collect", lambda *a, **k: [status.Row(state, "the Hub's service", key="hub.api")])

    cfg = config.load_for_start()
    storage.migrate_at_start()
    pairing.hub_id()
    main._make_push_key()
    main._wake_pending_build()
    outbox.at_start(cfg)
    now = [time.monotonic()]
    _watcher, loop = main.event_parts(None)
    loop._clock = lambda: now[0]
    for _ in range(5):
        loop.tick()
        now[0] += 6 * 3600
    builds.run_build(None)


def _data(source) -> set[str]:
    """What the apply's own census takes as data here: the tables of such rows, and whether it found any."""
    seeded, found = import_registry.Seeded(source), set()
    for adapter in import_registry.ADAPTERS:
        core.run(adapter, source,
                 lambda row: seeded.row(row) or row.table in adapter.control or found.add(row.table))
    user_data, stopping, _listed = conversion_preflight.read_sources(source)
    if user_data or stopping or not seeded.settle():
        found.add("the census")
    return found


@pytest.mark.parametrize("day", [False, True], ids=["fresh", "after-a-day"])
def test_a_fresh_install_counts_as_empty(tmp_path, monkeypatch, day):
    source = _fresh(tmp_path, monkeypatch)
    if day:
        _a_day_of_the_hub(monkeypatch)
    for name in ("storage.xml", "pairing_hub_id.xml", "profiles/build-state.xml"):
        assert (source.state / name).is_file(), name
    assert _data(source) == set()
    assert executor._fresh_census() is not None


def test_a_check_that_failed_in_that_day_is_data(tmp_path, monkeypatch):
    """Not something an install writes: the Hub's own record of a failed check stays data (D642 point 2)."""
    source = _fresh(tmp_path, monkeypatch)
    _a_day_of_the_hub(monkeypatch, "fail")
    assert "audit.event" in _data(source)
    assert executor._fresh_census() is None


def _storage_change(source):
    st = storage.load()
    st.locations.append(storage.Location("Shelf 9"))
    storage.save(st)


def _hub_id_change(source):
    statexml.write(source.state / "pairing_hub_id.xml", {"id": "the owner's Hub"}, 0o600, tag="hub", state_owned=True)


def _build_change(source):
    builds._set_state(last_attempt={"at": time.time(), "ok": False, "error": "another error"})


def _build_more(source):
    builds._set_state(uploaded=1)


@pytest.mark.parametrize("day", [False, True], ids=["fresh", "after-a-day"])
@pytest.mark.parametrize("change", [_storage_change, _hub_id_change, _build_change, _build_more])
def test_one_owner_change_is_data(tmp_path, monkeypatch, change, day):
    source = _fresh(tmp_path, monkeypatch)
    if day:
        _a_day_of_the_hub(monkeypatch)
    change(source)
    assert executor._fresh_census() is None


def test_only_the_exact_content_is_the_installs():
    seeded = import_registry.Seeded(None)
    text = storage.to_xml(storage.migrate(config.DEFAULTS))
    row = lambda table, values: seeded.row(core.Row(table, (True,), values))
    layout = lambda document: row("ops.storage_layout", {"singleton": True, "document": document})
    assert layout({"xml": text})
    assert not layout({"xml": text, "unreadable": "<storage/>"}) and not layout({"xml": text + " "})
    hub_row = lambda **more: row("devices.hub", {"singleton": True, **more})
    assert hub_row(hub_id="0" * 32) and not hub_row(hub_id="0" * 31) and not hub_row(hub_id="0" * 32, name="x")
    build = lambda name, body: row("profiles.document", {"name": name, "body": body})
    waiting = {"last_attempt": {"at": 1.5, "ok": False, "error": builds.NO_SYSTEM}, "handled": {"started": 1.5}}
    assert build("build_state", waiting)
    assert not build("current", waiting) and not build("build_state", {**waiting, "stamp": "s"})
    assert not build("build_state", {**waiting, "handled": {"started": 1.5, "more": 1}})
    assert not build("build_state", {**waiting, "last_attempt": {**waiting["last_attempt"], "ok": True}})
