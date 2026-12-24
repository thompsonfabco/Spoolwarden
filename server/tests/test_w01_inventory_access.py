"""D642. F67: apply gives the inventory service's user search, through an ACL of its own, on the two settings folders,
so its restore-marker check can answer; perms, conninfo and acl with real accounts in a user namespace. F68: what a
fresh install and its Hub write themselves does not stop fresh activation (import_registry.Seeded)."""
from __future__ import annotations

import contextlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode as dm, event_sink, hostlayout, inventory_access, inventory_migration
from spoolwarden import acl, pairing, storage
from spoolwarden.apply import executor, systemd_units
from spoolwarden.enterprise import store
from spoolwarden.enterprise.store import activation_archive, conversion_preflight, conversion_recovery
from spoolwarden.enterprise.store import datastore_rebind, import_registry
from spoolwarden.enterprise.store.restore import files as restore_files
from spoolwarden.enterprise.store.restore import journal as restore_journal
from spoolwarden.import_adapters import core
from spoolwarden.inventory_backends import NATIVE_UNIT
from spoolwarden.profiles import builds, statexml
from test_w01_t05_7 import home_hub, own_work_folder, switch_enterprise_on  # noqa: F401 - home_hub is a fixture
from test_w01_t06_3 import hub  # noqa: F401 - hub is a fixture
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
def test_the_inventory_service_itself_is_ready_only_without_a_marker(home_hub, folder, pg_cluster, monkeypatch,
                                                                     tmp_path):
    socket_dir = Path(pg_cluster.socket_dir)
    before = socket_dir.stat().st_mode & 0o7777
    home_hub.enable()
    switch_enterprise_on(monkeypatch, tmp_path / "archive")
    assert dm.read_mode().mode == dm.ENTERPRISE_PG
    store.reset_for_tests()
    try:
        got, _ = _drive("ready", folder, {"SPOOLWARDEN_TEST_DATASTORE_RECORD": str(dm.record_path()),
                                          "INVENTORY_ACCESS_HOOK": str(TESTS / "datastore_harness"),
                                          "INVENTORY_ACCESS_SOCKET": str(socket_dir)})
        assert got == {"root": 200, "before": 503, "absent": 200, "present": 503, "damaged": 503, "linked": 503,
                       "cleared": 200}
    finally:
        socket_dir.chmod(before)


@needs_accounts
def test_the_search_is_there_in_database_mode_only_at_every_change(folder):
    got, _ = _drive("modes", folder)
    yes, no = [True, 1], [False, None]      # the account can ask about the marker, and its entry is search only
    wanted = {"home": no, "split": no, "migrating": yes, "left": no, "again": yes, "database": yes, "recovery": no,
              "rebound": yes, "cleared": no}
    assert got.pop("unit_off") == [no, {}]
    assert got == {name: [state, state] for name, state in wanted.items()}      # after the write, and after apply


@needs_accounts
@pytest.mark.parametrize("first", ["revoke", "grant"])
def test_no_change_of_an_entry_widens_what_the_owner_tightened(folder, first):
    got, printed = _drive("tightened", folder, {"INVENTORY_ACCESS_FIRST": first})
    before = got["before"]
    assert before["modes"] == {"cert.pem": 0o600, "enterprise": 0o700, "bambu_hardware.xml": 0o600}
    assert before["web"] == [False, False] and before["tells"] is False
    for step in ("revoke", "grant"):
        assert got[step] == before, step            # modes, every other entry in effect, both accounts
    assert "enterprise has mode 700, which keeps out spoolwarden-inventory" in printed and got["opened"] is True


@needs_accounts
def test_a_read_only_mount_hears_nothing_where_the_entries_are_right(folder):
    got, _ = _drive("read_only", folder)
    assert got["right"] == ""
    assert got["missing"].count("warning:") == 1 and "Read-only file system" in got["missing"]


def _in_effect(entries) -> dict:
    """(tag, id) -> what that entry may do, the mask applied."""
    mask = next((perm for tag, perm, _ in entries if tag == acl.MASK), 7)
    masked = (acl.USER, acl.GROUP, acl.GROUP_OBJ)          # the tags the mask limits
    return {(tag, eid): perm & mask if tag in masked else perm for tag, perm, eid in entries if tag != acl.MASK}


def _mode_group(entries) -> int:
    """The group bits `ls` shows: the mask, or without one the group's entry."""
    found = {tag: perm for tag, perm, _ in entries}
    return found.get(acl.MASK, found[acl.GROUP_OBJ])


def _chmod_group(entries, bits):
    tag_set = acl.MASK if any(tag == acl.MASK for tag, _, _ in entries) else acl.GROUP_OBJ
    return [(tag, bits if tag == tag_set else perm, eid) for tag, perm, eid in entries]


def test_no_grant_or_take_moves_another_right_fuzz():
    """Random entries, then chmods, grants and takes in a row (fixed seed): the mode (while a named entry is left) and every other account's
    right in effect stay at every grant and take, and the owner's chmod back restores the group's right."""
    rng = random.Random(8669)
    for _ in range(4000):
        start = rng.randrange(8)                           # the group bits the path began with
        entries = [(acl.USER_OBJ, rng.randrange(8), acl.UNDEFINED), (acl.GROUP_OBJ, start, acl.UNDEFINED),
                   (acl.OTHER, rng.randrange(8), acl.UNDEFINED)]
        owners = start                                     # what the owner's last chmod asked for
        for _step in range(8):
            what = rng.choice(("chmod", "grant", "take"))
            uid = rng.choice((11, 12, 13))
            if what == "chmod":
                owners = rng.randrange(8)
                entries = _chmod_group(entries, owners)
                continue
            before = _in_effect(entries)
            after = (acl._with_users(entries, {uid: rng.randrange(8)}) if what == "grant"
                     else acl._without_users(entries, {uid}))
            held = _in_effect(after)
            mine = (acl.USER, uid)
            assert {k: v for k, v in held.items() if k != mine} == {k: v for k, v in before.items() if k != mine}
            named = any(tag == acl.USER for tag, _, _ in after)    # without one the mode is the group's entry
            assert _mode_group(after) == (_mode_group(entries) if named else before[(acl.GROUP_OBJ, acl.UNDEFINED)])
            entries = after
        restored = _in_effect(_chmod_group(entries, start))
        if any(tag == acl.MASK for tag, _, _ in entries):
            assert restored[(acl.GROUP_OBJ, acl.UNDEFINED)] == next(
                perm for tag, perm, _ in entries if tag == acl.GROUP_OBJ) & start


@needs_accounts
def test_a_chmod_back_restores_what_every_account_could_do(folder):
    got, _ = _drive("chmod_back", folder)
    assert len(got["rows"]) > 50
    for name, row in got["rows"].items():
        assert row["shut_modes"] == row["granted_modes"], name          # no grant widened or narrowed a mode
        assert row["after"]["hub"] == row["before"]["hub"], (name, row["differs"])
        for who, seen in row["before"].items():                         # nothing lost, nothing beyond a healthy Hub
            for path, could in seen.items():
                can = row["after"][who][path]
                assert can & could == could and can | got["healthy"][who][path] | could == got["healthy"][who][path] | could, (
                    name, who, path, row["differs"])
        assert row["applied"] == got["healthy"], name                   # and the next apply gives the rest


@needs_accounts
def test_a_file_made_after_a_grant_is_readable_as_before(folder):
    got, _ = _drive("new_files", folder)
    assert got["new"] == got["old"]


@needs_accounts
def test_a_short_group_entry_is_named_and_set_back_only_where_the_mode_allows(folder):
    got, printed = _drive("short_group", folder)
    assert got["shut"] == {"mode": 0o700, "group": 0} and got["again"] == got["shut"]
    assert got["opened"] == {"mode": 0o750, "group": 5} and got["hub"] is True
    assert got["said"].count("warning:") == 1 and "needs 750" in got["said"] and "its group" in got["said"]
    assert got["said_again"] == "" and "lacked r-x; it is set back" in printed


@needs_accounts
def test_a_shut_path_is_told_once_a_day(folder):
    got, _ = _drive("told", folder)
    assert got["first"].count("warning:") == 1 and "needs 2750" in got["first"]
    assert got["second"] == ""
    assert got["next_day"] == got["first"]
    told = [line for line in got["person"].splitlines() if line.startswith("warning:")]
    assert "warning:" in got["web"] and len(told) == 1 and "enterprise has mode 700" in told[0]   # once in the run
    assert "warning:" not in got["timer"] and got["hourly"] == ""


def test_the_update_timers_run_is_marked_as_automatic():
    unit = Path(__file__).resolve().parents[2] / "install" / "systemd" / "filament-kit-update.service"
    assert f"\nEnvironment={acl.AUTOMATIC}=1\n" in unit.read_text(encoding="utf-8")


@needs_accounts
def test_a_partly_shut_path_costs_nothing_after_the_chmod_back(folder):
    got, _ = _drive("partly_shut", folder)
    assert len(got) == 14
    for name, row in got.items():
        assert row["mode"][0] == row["mode"][1], name
        for who in ("hub", "stranger"):
            assert row["granted"][who] == row["shut"][who], (name, who)     # while shut nobody gains
        assert row["after"]["hub"] == row["before"]["hub"], name


@pytest.fixture
def follows(monkeypatch):
    """The modes the record's writer handed to the access, each with the units started by then."""
    seen = []  # (mode, number of unit commands so far)
    units = []  # the Units stand-in of the test, when it has one
    monkeypatch.setattr(inventory_access, "follow",
                        lambda etc, mode: seen.append((mode, len(units[0].calls) if units else 0)))
    return SimpleNamespace(seen=seen, units=units)


@pytest.mark.datastore_record
@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
@pytest.mark.parametrize("data", [False, True], ids=["fresh-activation", "conversion-with-data"])
def test_the_way_into_the_database_has_the_search_before_the_first_start(home_hub, follows, monkeypatch, tmp_path,
                                                                         data):
    follows.units.append(home_hub.units)
    home_hub.enable()
    if not data:
        switch_enterprise_on(monkeypatch, tmp_path / "archive")
    else:
        saved = storage.migrate(config.load())
        saved.locations.append(storage.Location("Shelf 9"))
        storage.save(saved)
        monkeypatch.setattr(activation_archive, "ARCHIVE", tmp_path / "archive")
        own_work_folder(monkeypatch, tmp_path / "conversion-work")
        monkeypatch.setattr(conversion_preflight, "_data_refusals", lambda facts, now: ())    # backup and space checks
        with dm.record_lock():
            dm.write_record(dm.transition(dm.read_mode().record, dm.LEGACY_SPLIT))
        del follows.seen[:]
        conversion_recovery.start(home_hub.source, accept=lambda report: True, confirm=lambda lines: True,
                                  activate=activation_archive.activate)
    dm.forget_cache()
    assert dm.read_mode().mode == dm.ENTERPRISE_PG
    modes = [mode for mode, _ in follows.seen]
    assert modes[-2:] == [dm.MIGRATING, dm.ENTERPRISE_PG]
    given = follows.seen[modes.index(dm.MIGRATING)][1]      # unit commands run when the search was first given
    assert not any(command[0] in ("start", "restart") and command[1] == hostlayout.INVENTORY_UNIT
                   for command in home_hub.units.calls[:given])


@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
def test_a_restore_on_a_new_machine_gives_the_search_as_it_binds(hub, follows, monkeypatch):
    class Cursor:
        def execute(self, *args):
            pass

        def fetchone(self):
            return (9,)

    connection = SimpleNamespace(cursor=lambda: contextlib.nullcontext(Cursor()), commit=lambda: None,
                                 close=lambda: None)
    monkeypatch.setattr(restore_files, "_cutover", lambda journal: "c" * 32)
    monkeypatch.setattr(datastore_rebind, "_read", lambda cursor: ("7", "c" * 32, 3, 4))
    restore_files._bind_new(lambda *args: connection,
                            SimpleNamespace(live_db="spoolwarden", start_mode=dm.LEGACY_SPLIT, restore_id="r1"))
    assert dm.read_mode().mode == dm.RECOVERY_REQUIRED    # held until the restore is released (D617)
    restore_journal.release(dm.ENTERPRISE_PG)
    assert dm.read_mode().mode == dm.ENTERPRISE_PG
    assert [mode for mode, _ in follows.seen] == [dm.RECOVERY_REQUIRED, dm.ENTERPRISE_PG]


@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
def test_a_failing_access_change_leaves_the_record_written(hub, monkeypatch, capsys):
    def fail(etc, mode):
        raise PermissionError("read-only")

    monkeypatch.setattr(inventory_access, "follow", fail)
    with dm.record_lock():
        dm.write_record(dm.transition(dm.read_mode().record, dm.HOME))
    assert dm.read_mode().mode == dm.HOME and "was not set" in capsys.readouterr().out


@pytest.fixture
def calls(monkeypatch):
    """The access functions replaced by a list of what was asked of them."""
    seen = []  # (function, folder or file)
    for name in ("grant", "revoke", "follow"):
        monkeypatch.setattr(inventory_access, name, lambda path, *args, name=name: seen.append((name, path)))
    return seen


@pytest.mark.parametrize("on", [True, False], ids=["enable", "disable"])
def test_a_dry_run_changes_no_entry(calls, tmp_path, on):
    ex = systemd_units._Exec(lambda command: None, tmp_path, tmp_path)
    ex.dry = True
    executor._inventory_access(ex, NATIVE_UNIT, on=on)
    assert calls == []
    ex.dry = False
    executor._inventory_access(ex, "spoolwarden.service", on=on)      # another unit: nothing
    assert calls == []
    executor._inventory_access(ex, NATIVE_UNIT, on=on)
    assert [name for name, _ in calls] == ["follow" if on else "revoke"]


def _failing_migration(monkeypatch):
    def down():
        raise inventory_migration.MigrationError("no answer")

    monkeypatch.setattr(inventory_migration, "_systemctl", lambda *args: "")
    monkeypatch.setattr(inventory_migration, "_wait_native", down)
    monkeypatch.setattr(inventory_migration, "_store_files", lambda path: [])
    monkeypatch.setattr(config, "save", lambda cfg: None)
    with pytest.raises(inventory_migration.MigrationError, match="reverted"):
        inventory_migration.finish({}, [], None, lambda line: None)


def test_a_failed_migration_takes_the_entries_back(calls, monkeypatch):
    _failing_migration(monkeypatch)
    assert calls == [("revoke", config.paths().etc)]


def test_entries_that_cannot_be_taken_back_do_not_fail_the_recovery(monkeypatch, capsys):
    def fail(etc):
        raise PermissionError("read-only")

    monkeypatch.setattr(inventory_access, "revoke", fail)
    _failing_migration(monkeypatch)                  # it still ends in "the change was reverted"
    assert "was not taken back (read-only)" in capsys.readouterr().out


@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
def test_a_record_written_elsewhere_leaves_this_hubs_entries_alone(hub, follows, tmp_path):
    with dm.record_lock():
        dm.write_record(dm.transition(None, dm.HOME), tmp_path / "another-record.xml")
    assert follows.seen == []


@pytest.fixture
def entry_calls(monkeypatch, tmp_path):
    """grant and revoke on a made settings folder, with the ACL writes listed in order."""
    etc = tmp_path / "etc"
    (etc / "enterprise").mkdir(parents=True)
    for name in ("open.pem", "enterprise/open.pem"):
        (etc / name).write_text("x")
        (etc / name).chmod(0o644)
    (etc / "link").symlink_to(etc / "open.pem")
    seen = []  # (function, path below the settings folder)
    monkeypatch.setattr(inventory_access, "_uid", lambda: 4321)
    for name in ("grant", "revoke"):
        monkeypatch.setattr(acl, name, lambda path, *args, name=name, **kw: seen.append((name, str(path.relative_to(etc)))))
    return SimpleNamespace(etc=etc, seen=seen)


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes and links")
def test_files_are_closed_before_a_folder_is_opened_and_a_link_is_left_alone(entry_calls):
    inventory_access.grant(entry_calls.etc)
    assert entry_calls.seen == [("grant", "open.pem"), ("grant", "."), ("grant", "enterprise/open.pem"),
                                ("grant", "enterprise")]
    del entry_calls.seen[:]
    inventory_access.revoke(entry_calls.etc)        # the search goes first
    assert entry_calls.seen == [("revoke", "enterprise"), ("revoke", "enterprise/open.pem"), ("revoke", "."),
                                ("revoke", "open.pem")]


# ---- F68: a fresh install counts as empty

def _fresh(tmp_path, monkeypatch) -> core.Source:
    """A first install's files: _first_install's, then what the Hub's first start, the first call that names it and
    apply's `first_build` write."""
    monkeypatch.setattr(event_sink, "_weight_hook", event_sink._weight_hook, raising=False)
    with dm.record_lock():                      # a first install is a HOME Hub; this file's tests start split
        dm.write_record(dm.transition(dm.read_mode().record, dm.HOME))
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


@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
@pytest.mark.parametrize("day", [False, True], ids=["fresh", "after-a-day"])
def test_a_fresh_install_counts_as_empty(tmp_path, monkeypatch, day):
    source = _fresh(tmp_path, monkeypatch)
    if day:
        _a_day_of_the_hub(monkeypatch)
    for name in ("storage.xml", "pairing_hub_id.xml", "profiles/build-state.xml"):
        assert (source.state / name).is_file(), name
    assert _data(source) == set()
    assert executor._fresh_census() is not None


@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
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


@pytest.mark.skipif(os.name != "posix", reason="Linux mode record")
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
