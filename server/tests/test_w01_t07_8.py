"""AT07-8 (plan DB-01-T07 5.2): a first Enterprise enable with no user data activates in the same apply, the rest of
the plan is filtered again and the run is finished once the lock is free; a Hub with data stays LEGACY_SPLIT with the
conversion offered. The conversion's entry points are faked: their own tests are T06's and T07-2's."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import apply, config, datastore_mode as dm, inventory_api_clients, modules
from spoolwarden import moonraker_takeover as takeover
from spoolwarden.apply import executor, systemd_units
from spoolwarden.apply.plan import LISTENER_SOURCE, Action
from spoolwarden.enterprise.store import (activation_archive, conversion_freeze, conversion_preflight,
                                          conversion_recovery, import_registry)
from spoolwarden.import_adapters import core

BACKUP_TIMER = modules.MODULES["backup"].units[0]  # on in ENTERPRISE_PG whatever the settings say
REAL_FINISH = activation_archive.finish  # the real step 5.1.6, before any test fakes it
INSTALL_SH = Path(__file__).resolve().parents[2] / "install" / "install.sh"  # the installer whose --restore sets the flag
FILE_LISTENER = Action("enable", takeover.UNIT)  # a listener start planned from the local client file
DB_INSTALL = [Action("install_unit", takeover.UNIT)]  # the listener install the database's client list gives
DB_START = [Action("enable", takeover.UNIT), Action("wait_http", "listener-ready")]  # and its start

# A first-enable plan cut down to the actions that matter here, in plan order.
PLAN = [Action("datastore_record"), Action("native_init", "/inventory.db"), Action("enterprise_db", "on"),
        Action("datastore_recompute"), Action("daemon_reload"), Action("datastore_check_enable"),
        Action("datastore_activate_fresh"), Action("enable", "spoolwarden-inventory.service"),
        Action("retire_spoolman", "spoolman.service"), FILE_LISTENER, Action("ensure_fields"),
        Action("enable", "filament-kit.service")]


posix_only = pytest.mark.skipif(os.name == "nt", reason="needs fcntl: the transition lock is flock, which the Windows Hub does not use")    # the applies that take that lock


class _Lock:
    """The transition lock the apply holds; says when it is released."""

    def __init__(self, calls: list):
        self.calls = calls      # the shared record of calls, in order

    def release(self) -> None:
        self.calls.append("release")


class _Hub:
    """The mode record, the census, the run file and the conversion's entry points, faked."""

    def __init__(self, monkeypatch, tmp_path, *, mode: str = dm.HOME, reason: str = "", empty: bool = True,
                 was_off: bool = True, clients: bool = False):
        self.mode, self.reason = mode, reason   # what the record says, and why (record_missing on a first install)
        self.empty = empty                      # what the census answers
        self.ran: list[Action] = []             # the actions run, in order
        self.calls: list = []                   # entry points called with the lock they got, and the lock's release
        self.fail_at: str | None = None         # the entry point that raises
        self.fail_mode = dm.LEGACY_SPLIT        # the mode the record is left in when `start` fails
        self.run_file = tmp_path / "migration-run.xml"  # the fake run file: there while a run is unfinished
        self.lock = _Lock(self.calls)           # the lock the apply takes
        monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)
        monkeypatch.setattr(dm, "windows", lambda: False)
        monkeypatch.setattr(dm, "read_mode", lambda path=None: SimpleNamespace(mode=self.mode, reason=self.reason))
        monkeypatch.setattr(executor, "_apply_lock", lambda ex, actions: self.lock)
        monkeypatch.setattr(executor, "_step", lambda ex, a: self._step(a))
        monkeypatch.setattr(executor, "_enterprise_db", lambda ex, arg, **kw: self.ran.append(Action("enterprise_db")))
        monkeypatch.setattr(executor, "_enterprise_db_was_off", lambda ex: was_off)
        monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: "live"))
        monkeypatch.setattr(conversion_preflight, "read_sources",
                            lambda source, **kw: (False, (), ()) if self.empty else (True, (), ()))
        monkeypatch.setattr(conversion_freeze, "run_file", lambda record=None: self.run_file)
        monkeypatch.setattr(conversion_recovery, "start", self._start)
        monkeypatch.setattr(activation_archive, "archive_sources", self._archive)
        monkeypatch.setattr(activation_archive, "finish", self._finish)
        monkeypatch.setattr(config, "load", lambda: {})
        monkeypatch.setattr(inventory_api_clients, "load", lambda: "database list")
        monkeypatch.setattr(takeover, "listener_actions",
                            lambda cfg, listed: (DB_INSTALL, DB_START) if clients else ([], []))

    def kinds(self) -> list[str]:
        return [a.kind for a in self.ran]

    def _step(self, a: Action) -> None:
        self.ran.append(a)
        if a.kind == "datastore_record" and self.reason == "record_missing":
            self.mode, self.reason = dm.HOME, ""
        if a.kind == "datastore_recompute" and self.mode == dm.HOME:
            self.mode = dm.LEGACY_SPLIT         # database.xml was written: HOME -> LEGACY_SPLIT

    def _start(self, live, *, accept, activate, confirm=None, lock=None):
        self.calls.append(("start", live, lock))
        if self.fail_at == "start":
            self.mode = self.fail_mode
            raise conversion_freeze.FreezeRefused("database", "stopped")
        self.run_file.write_text("run", encoding="utf-8")
        self.mode = dm.ENTERPRISE_PG

    def _archive(self, lock, live=None):
        self.calls.append(("archive", live, lock))
        if self.fail_at == "archive":
            raise conversion_freeze.FreezeRefused("archive", "archive stopped")
        return ["archived"]

    def _finish(self, live=None):
        self.calls.append("finish")
        if self.fail_at == "finish":
            raise conversion_freeze.FreezeRefused("ready", "the Hub is on PostgreSQL but it is not ready")
        self.run_file.unlink()
        return ["finished"]


def _run(tmp_path, plan=PLAN):
    executor.execute(list(plan), run=lambda cmd: None, resources=tmp_path, root=tmp_path)


@posix_only
def test_empty_first_enable_activates_refilters_and_finishes_after_the_lock(tmp_path, monkeypatch, capsys):
    hub = _Hub(monkeypatch, tmp_path, mode=dm.RECOVERY_REQUIRED, reason="record_missing")
    _run(tmp_path)
    assert hub.mode == dm.ENTERPRISE_PG and not hub.run_file.exists()
    # the held lock for the conversion and the archive; finish only once it is released
    assert hub.calls == [("start", "live", hub.lock), ("archive", "live", hub.lock), "release", "finish"]
    # native_init ran before the activation (it made the empty store that was archived); ensure_fields and the
    # listener start planned from the local file do not run after it; no client list: the listener is switched off
    # Backup off in this plan: its timer, on in ENTERPRISE_PG, is installed and started after the activation
    assert hub.kinds() == ["datastore_record", "native_init", "enterprise_db", "datastore_recompute", "daemon_reload",
                           "datastore_check_enable", "listener_source", "disable", "remove_file", "install_unit",
                           "install_unit", "daemon_reload", "enable", "retire_spoolman", "enable", "enable"]
    assert hub.ran[-1] == Action("enable", BACKUP_TIMER) and Action("install_unit", BACKUP_TIMER) in hub.ran
    assert FILE_LISTENER not in hub.ran[6:]
    out = capsys.readouterr().out
    assert "archived" in out and "finished" in out


@posix_only
def test_the_listener_is_planned_again_from_the_database(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch, tmp_path, clients=True)
    _run(tmp_path)
    after = hub.ran[hub.kinds().index("datastore_check_enable") + 1:]
    assert after[:5] == [LISTENER_SOURCE, *DB_INSTALL, Action("install_unit", BACKUP_TIMER),
                         Action("install_unit", BACKUP_TIMER.replace(".timer", ".service")), Action("daemon_reload")]
    at = [a.kind for a in after].index("retire_spoolman")
    assert after[at + 1:at + 3] == DB_START         # started after the native inventory, before the Hub
    assert after.count(FILE_LISTENER) == 1          # the database's start, not the file's as well


@posix_only
def test_a_backup_timer_the_plan_starts_is_not_added_again(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch, tmp_path)
    _run(tmp_path, [*PLAN, Action("enable", BACKUP_TIMER)])     # Backup on in the settings
    assert hub.ran.count(Action("enable", BACKUP_TIMER)) == 1
    assert Action("install_unit", BACKUP_TIMER) not in hub.ran


@posix_only
def test_an_unreadable_client_list_stops_the_apply(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch, tmp_path)
    monkeypatch.setattr(inventory_api_clients, "load", lambda: (_ for _ in ()).throw(OSError("down")))
    with pytest.raises(systemd_units.ApplyError, match="client list"):
        _run(tmp_path)
    assert "finish" not in hub.calls and hub.run_file.exists()      # a later apply or --resume finishes it


@posix_only
def test_populated_enable_stays_split_with_the_conversion_offered(tmp_path, monkeypatch, capsys):
    hub = _Hub(monkeypatch, tmp_path, empty=False)
    _run(tmp_path)
    assert hub.mode == dm.LEGACY_SPLIT and hub.calls == ["release"]
    assert "ensure_fields" in hub.kinds() and FILE_LISTENER in hub.ran
    assert executor.CONVERT_ACTION in capsys.readouterr().out


@pytest.mark.parametrize("answer", ["raises", "stopping", "listed"])
def test_a_store_that_cannot_be_read_is_not_empty(monkeypatch, answer):
    def read(source, **kw):
        if answer == "raises":
            raise PermissionError("denied")
        return (False, ("refused",), ()) if answer == "stopping" else (False, (), ("I01 left out",))

    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: "live"))
    monkeypatch.setattr(conversion_preflight, "read_sources", read)
    assert executor._fresh_census() is None


def test_the_census_counts_an_unreadable_adapter_as_data(monkeypatch):
    def broken(adapter, source, on_row):
        raise OSError("unreadable")

    monkeypatch.setattr(core, "run", broken)
    user_data, stopping, _listed = conversion_preflight.read_sources(
        "live", adapters=[SimpleNamespace(codes=("I01",), control=())])
    assert user_data and stopping


@posix_only
def test_an_unreadable_census_keeps_the_hub_split(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch, tmp_path)
    monkeypatch.setattr(conversion_preflight, "read_sources",
                        lambda source, **kw: (_ for _ in ()).throw(OSError("x")))
    _run(tmp_path)
    assert hub.mode == dm.LEGACY_SPLIT and hub.calls == ["release"]


def _first_install(tmp_path, monkeypatch, *, enterprise: bool, add=None) -> core.Source:
    """The stores a Hub leaves before `datastore_activate_fresh`, written by the program's own code: the Getting started
    list (install.sh `firstrun new`, then the name and storage questions), the empty inventory pair (`native_init`) and
    the web unit's pairing (`web_state`), with the real event store as the sink, as `modules apply` as root has it.
    `web_state` runs after `datastore_record` wrote HOME (no database.xml yet) and before `enterprise_db`. With
    `enterprise` on in the settings (a first install with Enterprise on) the pairing's `device.paired` event belongs to
    the Enterprise log, which has no database yet: it waits in root's audit spool and the file event store gets nothing
    (events.sink.enterprise_log, PgEventStore._pg_commit). With it off (a HOME Hub; Enterprise on later) the event
    and its chain starts are written to the file event store. `add` writes the user's own rows in the same state."""
    import importlib

    from spoolwarden import event_sink, firstrun, native_inventory_service, pairing
    from spoolwarden.web import slots

    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())     # the root command line's sink
    etc, state, web, inventory = (tmp_path / name for name in ("etc", "state", "web", "inventory"))
    for name, path in (("ETC", etc), ("STATE", state), ("WEB_STATE", web)):
        monkeypatch.setenv(f"FK_{name}", str(path))
    state.mkdir()
    inventory.mkdir()
    cfg = modules.set_mode(config._merge(config.DEFAULTS, dict(NATIVE)), "server")    # the settings of this apply
    cfg["modules"].update(web=True, enterprise=enterprise)
    home = dm.ModeState(dm.HOME)            # what `datastore_record` wrote: no database.xml yet
    with monkeypatch.context() as mp:       # the census after it reads LEGACY_SPLIT, as after the recompute
        mp.setattr(dm, "read_mode", lambda path=None: home)
        mp.setattr(config, "load_bootstrap", lambda: cfg)
        mp.setattr(importlib.import_module("spoolwarden.events.sink"), "_is_root", lambda: True)   # as root
        pairing.make_cert("hub", [], etc)
        assert firstrun.install_first(("features",))
        firstrun.mark("name")
        firstrun.mark("storage")
        native_inventory_service.init_empty(inventory / "inventory.db", inventory / "inventory-meta.db")
        slots.pair_token(web / "kit_token", role=pairing.WEB_ROLE)
        source = core.Source(etc, state, web, inventory, None)
        if add is not None:
            add(source)
    return source


def _spooled_pairings(source: core.Source) -> int:
    """How many `device.paired` events wait in root's audit spool."""
    import xml.etree.ElementTree as ET

    from spoolwarden.enterprise.store import audit_spool
    folder = audit_spool.spool_dir("root")
    return sum(ET.fromstring((folder / name).read_bytes()).get("kind") == "device.paired"
               for name in audit_spool._list_spool_files(folder))


@pytest.mark.parametrize("enterprise", [True, False])
def test_the_real_census_finds_a_first_install_empty(tmp_path, monkeypatch, enterprise):
    source = _first_install(tmp_path, monkeypatch, enterprise=enterprise)
    user_data, stopping, listed = conversion_preflight.read_sources(source)
    assert not user_data and not stopping
    held = import_registry.Seeded(source)
    assert not conversion_preflight.read_sources(source, seeded=held)[0]
    if enterprise:      # the event is in root's spool, drained to the database later: the census has no event to match
        assert _spooled_pairings(source) == 1
        assert held.device is None and not held._events and not held._starts
    else:               # the event and its chain starts are in the file store, and matched
        assert _spooled_pairings(source) == 0
        assert held.device and len(held._events) == 1 and held._starts
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    seeded = executor._fresh_census()
    assert seeded is not None and set(listed) == seeded       # only the web pairing's used code is left out


GOOD_DB = conversion_preflight.Database(
    major=17, owner="sw_owner", expected_owner="sw_owner", encoding="UTF8", collation="C.UTF-8", schema=None,
    cutover_row=False)                                   # a database with nothing in it, as enterprise_db leaves it


@pytest.mark.parametrize("records,refused", [(1, False), (2, True)])
def test_only_the_web_pairings_own_event_needs_no_backup(records, refused):
    import dataclasses
    database = dataclasses.replace(GOOD_DB, records=records, web_paired=("abc123",))
    facts = conversion_preflight.Facts(mode=dm.LEGACY_SPLIT, database=database, user_data=False,
                                       seeded_device="abc123", free_bytes=10 << 30, backup=None)
    codes = [r.code for r in conversion_preflight._data_refusals(facts, 0.0)]
    assert ("backup" in codes) is refused
    unmatched = dataclasses.replace(facts, seeded_device="other")      # the event of another device: data
    assert "backup" in [r.code for r in conversion_preflight._data_refusals(unmatched, 0.0)]


def _spool(source: core.Source) -> None:
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(source.inventory / "inventory.db")) as db:
        db.execute("INSERT INTO filament VALUES (1, NULL, ?)", ('{"name": "PLA"}',))
        db.execute("INSERT INTO spool VALUES (1, 1, ?)", ('{"id": 1}',))
        db.commit()


def _phone(source: core.Source) -> None:
    from spoolwarden import pairing
    pairing.check(pairing.issue("phone").token)         # issued and claimed, as a phone's first call does


def _step_done(source: core.Source) -> None:
    from spoolwarden import firstrun
    firstrun.mark_done("printer")


def _event(source: core.Source) -> None:
    from spoolwarden import event_sink
    event_sink.emit("device.paired", {"type": "device", "id": "0123456789ab", "name": "phone"}, {"kind": "phone"})


@pytest.mark.parametrize("add", [_spool, _phone, _step_done, _event])
def test_the_real_census_finds_data_beside_the_install_rows(tmp_path, monkeypatch, add):
    # a HOME Hub, Enterprise turned on later: the user's rows, an event of another device too, are in the files
    source = _first_install(tmp_path, monkeypatch, enterprise=False, add=add)
    assert conversion_preflight.read_sources(source)[0]
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    assert executor._fresh_census() is None


def test_a_phone_paired_with_enterprise_on_is_data_though_its_event_is_only_spooled(tmp_path, monkeypatch):
    source = _first_install(tmp_path, monkeypatch, enterprise=True, add=_phone)
    assert conversion_preflight.read_sources(source)[0]     # the device row counts; the census never reads the spool
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    assert executor._fresh_census() is None


@posix_only
@pytest.mark.parametrize("case", ["split_before", "database_on_before", "enterprise_pg"])
def test_a_later_apply_does_nothing(tmp_path, monkeypatch, case):
    if case == "split_before":           # an existing LEGACY_SPLIT Hub, even with Enterprise off and on again
        hub = _Hub(monkeypatch, tmp_path, mode=dm.LEGACY_SPLIT)
    elif case == "database_on_before":   # the database drop-ins were there: this apply did not turn it on
        hub = _Hub(monkeypatch, tmp_path, was_off=False)
    else:                                # converted already, nothing unfinished
        hub = _Hub(monkeypatch, tmp_path, mode=dm.ENTERPRISE_PG)
    _run(tmp_path)
    assert hub.calls == ["release"]
    assert hub.mode == (dm.ENTERPRISE_PG if case == "enterprise_pg" else dm.LEGACY_SPLIT)


@posix_only
def test_a_later_apply_finishes_an_unfinished_activation(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch, tmp_path, mode=dm.ENTERPRISE_PG)
    hub.run_file.write_text("run", encoding="utf-8")
    _run(tmp_path)
    assert hub.calls == [("archive", None, hub.lock), "release", "finish"] and not hub.run_file.exists()


@posix_only
def test_a_left_run_is_archived_before_phase_2_starts_a_unit(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch, tmp_path, mode=dm.ENTERPRISE_PG)
    hub.run_file.write_text("run", encoding="utf-8")        # an archive that failed in the first apply left it
    started: list[Action] = []                              # the units started when the archive ran
    fake = activation_archive.archive_sources

    def archive(lock, live=None):
        started.extend(a for a in hub.ran if a.kind == "enable")
        return fake(lock, live)

    monkeypatch.setattr(activation_archive, "archive_sources", archive)
    _run(tmp_path)
    assert started == [] and "enable" in hub.kinds()
    assert hub.calls == [("archive", None, hub.lock), "release", "finish"]


@posix_only
def test_a_left_run_that_cannot_be_archived_starts_nothing(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch, tmp_path, mode=dm.ENTERPRISE_PG)
    hub.run_file.write_text("run", encoding="utf-8")
    hub.fail_at = "archive"
    with pytest.raises(systemd_units.ApplyError, match="--resume"):
        _run(tmp_path)
    assert hub.ran == [] and hub.calls == [("archive", None, hub.lock), "release"] and hub.run_file.exists()


@posix_only
def test_a_migrating_run_is_left_to_the_conversion_tool(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch, tmp_path, mode=dm.LEGACY_SPLIT)
    hub.run_file.write_text("run", encoding="utf-8")
    _run(tmp_path)
    assert hub.calls == ["release"] and hub.run_file.exists()


@posix_only
def test_the_restore_flag_omits_the_activation(tmp_path, monkeypatch, capsys):
    hub = _Hub(monkeypatch, tmp_path)
    monkeypatch.setenv(executor.NO_FRESH_ACTIVATION, "1")
    _run(tmp_path)
    assert hub.mode == dm.LEGACY_SPLIT and hub.calls == ["release"]
    assert "restored" in capsys.readouterr().out


def test_install_restore_sets_the_flag():
    text = INSTALL_SH.read_text(encoding="utf-8")
    restore = text[text.index('if terminal[0] == "restore":'):text.index('argv = [cli, "restore"')]
    assert f'os.environ["{executor.NO_FRESH_ACTIVATION}"] = "1"' in restore
    assert executor.NO_FRESH_ACTIVATION not in text[text.index('argv = [cli, "restore"'):text.index("PY_OWNER\n")]


@posix_only
def test_a_failure_before_the_freeze_leaves_the_split_hub(tmp_path, monkeypatch, capsys):
    hub = _Hub(monkeypatch, tmp_path)
    hub.fail_at = "start"
    _run(tmp_path)
    assert hub.mode == dm.LEGACY_SPLIT and "ensure_fields" in hub.kinds()
    assert executor.CONVERT_ACTION in capsys.readouterr().out


@posix_only
@pytest.mark.parametrize("fail_at,mode", [("start", dm.MIGRATING), ("archive", dm.ENTERPRISE_PG)])
def test_a_failure_past_the_freeze_stops_the_apply(tmp_path, monkeypatch, fail_at, mode):
    hub = _Hub(monkeypatch, tmp_path)
    hub.fail_at, hub.fail_mode = fail_at, mode
    with pytest.raises(systemd_units.ApplyError, match="datastore show"):
        _run(tmp_path)
    assert "enable" not in hub.kinds()      # no unit is started after a stopped activation
    assert "finish" not in hub.calls


@posix_only
def test_a_hub_not_ready_after_the_activation_names_resume(tmp_path, monkeypatch, capsys):
    hub = _Hub(monkeypatch, tmp_path)
    hub.fail_at = "finish"
    with pytest.raises(systemd_units.ApplyError, match="--resume"):
        _run(tmp_path)
    assert hub.mode == dm.ENTERPRISE_PG and hub.run_file.exists()      # what --resume or a later apply finishes
    assert "FAIL datastore_activate_fresh" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="the transition lock is flock, which the Windows Hub does not use")
def test_a_lock_still_held_by_the_parent_leaves_the_run_and_does_not_fail(tmp_path, monkeypatch, capsys):
    import fcntl

    hub = _Hub(monkeypatch, tmp_path, mode=dm.ENTERPRISE_PG)
    hub.run_file.write_text("run", encoding="utf-8")            # an earlier finish() that was not ready left it
    monkeypatch.setattr(activation_archive, "finish", REAL_FINISH)
    dm.ensure_folder()
    parent = dm._open_lock_file(dm.transition_lock_path())      # the updater, which keeps the lock until it ends
    try:
        fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _run(tmp_path)                                          # the real finish() meets TransitionBusy
    finally:
        os.close(parent)
    assert hub.calls == [("archive", None, hub.lock), "release"] and hub.run_file.exists()
    out = capsys.readouterr().out
    assert "--resume" in out and "FAIL" not in out


def test_dry_run_and_a_missing_lock_activate_nothing(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch, tmp_path)
    ex = systemd_units._Exec(lambda cmd: None, tmp_path, tmp_path)
    assert executor._datastore_activate_fresh(ex, None, True) is False
    ex.dry = True
    assert executor._datastore_activate_fresh(ex, hub.lock, True) is False
    assert hub.calls == []


def _plan(tmp_path, monkeypatch, *, mode: str, reason: str = "", enterprise: bool) -> list[str]:
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    if reason == "record_missing":      # a first install: no record at all (the test carries the datastore_record mark)
        monkeypatch.setattr(dm, "record_path", lambda: tmp_path / "absent" / dm.RECORD_NAME)
    else:
        state = dm.ModeState(mode, reason)  # the record as the plan reads it
        monkeypatch.setattr(dm, "read_mode", lambda path=None: state)
    cfg = modules.set_mode(config._merge(config.DEFAULTS, dict(NATIVE)), "server")
    cfg["modules"]["enterprise"] = enterprise
    return [a.kind for a in apply.plan(cfg)]


@pytest.mark.parametrize("mode,reason", [
    (dm.HOME, ""), pytest.param(dm.RECOVERY_REQUIRED, "record_missing", marks=pytest.mark.datastore_record)])
def test_the_plan_places_the_action_after_the_check_enable(tmp_path, monkeypatch, mode, reason):
    kinds = _plan(tmp_path, monkeypatch, mode=mode, reason=reason, enterprise=True)
    assert kinds.count("datastore_activate_fresh") == 1
    at = kinds.index("datastore_activate_fresh")
    assert kinds.index("datastore_recompute") < kinds.index("datastore_check_enable") == at - 1
    assert at < kinds.index("ensure_fields") and at < kinds.index("enable")     # before Phase 2 starts anything


@pytest.mark.parametrize("mode,enterprise", [(dm.HOME, False), (dm.LEGACY_SPLIT, True), (dm.LEGACY_SPLIT, False)])
def test_home_and_split_plans_are_unchanged(tmp_path, monkeypatch, mode, enterprise):
    assert "datastore_activate_fresh" not in _plan(tmp_path, monkeypatch, mode=mode, enterprise=enterprise)
