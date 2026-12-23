"""No save of a setting loses another one (F102): each saver runs in one real process and stops between its read and
its write, `config set` runs in a second one, and both changes must be there afterwards. Here the settings are in files on
a HOME record; test_w01_savers_split.py runs the same cases on LEGACY_SPLIT and test_w01_savers_pg.py on ENTERPRISE_PG."""
from __future__ import annotations

import contextlib
import multiprocessing
import os
import signal
import sys
from types import SimpleNamespace

import pytest

from spoolwarden import address_cli, apply, cli, config, hubport, moonraker_takeover, modules, safe_fs, secret_input
from spoolwarden import inventory_migration, local_intake_install, local_reader, share_corrections, updates
from spoolwarden.apply import executor as apply_executor
from spoolwarden.cli import cmd_config, cmd_features, cmd_intake, config_save, context, modules_menu
from spoolwarden.helper import _jobs, ops_backup, ops_printers, ops_storage, ops_system, server as helper_server
from spoolwarden.station import panel_setup
from test_apply_exec import Recorder, _res

pytestmark = [pytest.mark.skipif(not hasattr(os, "fork"), reason="two processes by fork"),    # for every case here and in the two files that import them
              pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")]

FORK = multiprocessing.get_context("fork") if hasattr(os, "fork") else None  # children inherit the test's patches
OTHER = "Saved by the other process."   # what the second process saves, in a key no saver under test touches
_KEPT: list = []                        # the parent's database stores, kept alive in a child so it never closes them


@pytest.fixture(autouse=True)
def installed(request, monkeypatch):
    """A Hub as installed (native inventory), in the database when the test asks for one; no root, no systemd."""
    if "moved_pg" in request.fixturenames:
        request.getfixturevalue("moved_pg")
    monkeypatch.setattr(context, "_no_systemd", lambda: True)
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(context, "_run_apply", lambda **kw: 0)
    monkeypatch.setattr(_jobs, "_not_applying", lambda: None)
    monkeypatch.setattr(_jobs, "_start_apply", lambda **kw: None)
    cfg = config.load()
    modules.native_settings(cfg)
    config.save(cfg)


def _child() -> None:
    store = sys.modules.get("spoolwarden.enterprise.store")
    if store is not None:       # connections are the parent's: this process opens its own
        _KEPT.append(dict(store._STORES))
        store._STORES.clear()


def _held(saver, where, skip, paused, go) -> None:
    _child()
    target, name = where
    real = getattr(target, name)
    calls = []

    def stop_here(*a, **kw):
        calls.append(1)
        if len(calls) == skip + 1:
            paused.set()
            assert go.wait(60)
        return real(*a, **kw)

    setattr(target, name, stop_here)
    saver()
    assert paused.is_set(), "the saver never reached the stop"


def _other() -> None:
    _child()
    assert cmd_config.cmd_config_set("web_instructions", OTHER) == 0


def _race(saver, where, skip: int = 0) -> None:
    """Run `saver` up to `where` (its `skip`+1st call), let the second process save, then let the saver finish."""
    paused, go = FORK.Event(), FORK.Event()
    first = FORK.Process(target=_held, args=(saver, where, skip, paused, go))
    second = FORK.Process(target=_other)
    first.start()
    try:
        assert paused.wait(60), "the saver never reached the stop"
        second.start()
        second.join(4)          # done by now, or waiting for the saver's lock
    finally:
        go.set()
        for p in (first, second):
            if p.pid:
                p.join(60)
                if p.is_alive():
                    p.kill()
    assert (first.exitcode, second.exitcode) == (0, 0)
    config._invalidate_load_cache()
    assert config.load().get("web_instructions") == OTHER, "the other process's change was lost"


SAVE = (config, "save")     # the stop between a saver's read and its write


def _at(path: str):
    cur = config.load()
    for part in path.split("."):
        cur = (cur or {}).get(part)
    return cur


# ---- the setup helper (the page) --------------------------------------------------------------------------

def test_the_pages_general_setting():
    _race(lambda: ops_storage._general({"key": "server_name", "value": "From the page"}), SAVE)
    assert _at("server_name") == "From the page"


def test_the_pages_group_of_settings():
    _race(lambda: ops_storage._general_group({"values": {"server_name": "Group", "log_level": "debug"}}), SAVE)
    assert _at("server_name") == "Group"


def test_the_pages_address_setting():
    _race(lambda: ops_storage._setting({"key": "web.public_url", "value": "https://hub.example.com"}), SAVE)
    assert _at("web.public_url") == "https://hub.example.com"


def test_the_pages_spoolman_address():
    _race(lambda: ops_printers._spoolman_url({"url": "http://spools.local:7912"}), SAVE)
    assert _at("spoolman_url") == "http://spools.local:7912"


def test_the_pages_backup_days():
    _race(lambda: ops_backup._backup_keep({"days": 33}), SAVE)
    assert _at("backup.keep_days") == 33


def test_the_pages_feature_switch():
    want = "environment_monitoring" not in modules.enabled(config.load())
    _race(lambda: ops_system._module({"name": "environment_monitoring", "on": want}), SAVE)
    assert ("environment_monitoring" in modules.enabled(config.load())) is want


def test_the_pages_setup_choice():
    cfg = config.load()
    cfg["modules"] = {n: n == "server" for n in modules.MODULES}
    config.save(cfg)
    _race(lambda: ops_system._mode({"mode": "all-in-one", "settings": {}}), SAVE)
    assert "station" in modules.enabled(config.load())


# ---- the command line -------------------------------------------------------------------------------------

def test_config_set_of_a_menu_item():
    _race(lambda: cmd_config.cmd_config_set("server_name", "By command"), SAVE)
    assert _at("server_name") == "By command"


def test_config_set_of_a_database_key():
    _race(lambda: cmd_config.cmd_config_set("auto_remap", "off"), SAVE)
    assert _at("auto_remap") is False


def test_config_theme():
    _race(lambda: cmd_config.cmd_config_theme("panes"), SAVE)
    assert _at("appearance.theme") == "panes"


class _Ui:
    """The settings menu's screen, as far as a save uses it."""

    def say(self, *_a):
        pass

    def error(self, *_a):
        pass

    def suspended(self):
        return contextlib.nullcontext()


def _menu_save():
    menu = config_save._ConfigMenu(config.load(), _Ui())
    menu.staged = {"name": "From the menu"}
    menu.save()


def test_the_settings_menu_saves_only_what_was_changed_in_it():
    _race(_menu_save, (config_save._ConfigMenu, "_save_sidecar_stores"))
    assert _at("server_name") == "From the menu"


def test_the_settings_menu_takes_back_only_its_own_change(monkeypatch):
    before = _at("server_name")

    def fail(self, done):
        raise OSError("no room")

    monkeypatch.setattr(config_save._ConfigMenu, "write_secrets", fail)
    _race(_menu_save, (config_save._ConfigMenu, "write_secrets"))
    assert _at("server_name") == before


def test_features_on_and_off(monkeypatch):
    want = "environment_monitoring" not in modules.enabled(config.load())
    name = modules_menu._KEY_OF["environment_monitoring"]
    toggle = cmd_features.cmd_features_on if want else cmd_features.cmd_features_off
    _race(lambda: toggle(name, yes=True), (cmd_features, "_run_toggle"))
    assert ("environment_monitoring" in modules.enabled(config.load())) is want


def test_the_features_screen(monkeypatch):
    monkeypatch.setattr(address_cli, "after_features", lambda *a, **k: None)
    cfg = config.load()
    on = frozenset(modules.enabled(cfg))
    chosen = set(on) ^ {"environment_monitoring"}
    _race(lambda: modules_menu._apply_features(_Ui(), cfg, frozenset(chosen), {"environment_monitoring"}, on, None),
          (modules_menu, "_ask_feature_settings"))
    assert set(modules.enabled(config.load())) == chosen


def test_local_intake_remove(monkeypatch):
    cfg = config.load()
    cfg["modules"] = modules.module_map(set(modules.enabled(cfg)) | {"local_intake"}, cfg)
    config.save(cfg)
    monkeypatch.setattr(local_intake_install, "installed", lambda: None)
    monkeypatch.setattr(context, "_confirm", lambda *a, **k: None)
    _race(lambda: cmd_intake.cmd_local_intake_remove(yes=True), (context, "_confirm"))
    assert "local_intake" not in modules.enabled(config.load())


def _share(monkeypatch, apply_=lambda *a, **k: {"ok": True, "saved": False, "actual": False, "reason": None}):
    cfg = config.load()
    cfg["label_reader"] = {**(cfg.get("label_reader") or {}), "share_corrections": True}
    config.save(cfg)
    monkeypatch.setattr(local_reader, "_token_in_database", lambda: None)
    monkeypatch.setattr(share_corrections, "saved", lambda _c: True)
    monkeypatch.setattr(share_corrections, "delete_waiting", lambda _c: 0)
    monkeypatch.setattr(share_corrections, "apply", apply_)
    return lambda: cmd_intake.cmd_local_intake_share("off", delete_waiting=True)


def test_share_corrections_off_while_the_waiting_ones_are_deleted(monkeypatch):
    _race(_share(monkeypatch), (share_corrections, "delete_waiting"))
    assert _at("label_reader.share_corrections") is False


def test_share_corrections_takes_back_only_its_own_change(monkeypatch):
    from spoolwarden import datastore_mode

    def refuse(*a, **k):
        raise datastore_mode.DatastoreRefused("test", mode=datastore_mode.HOME, action="try again")

    _race(_share(monkeypatch, refuse), (share_corrections, "apply"))
    assert _at("label_reader.share_corrections") is True


# ---- apply, port, station panel, rollback -----------------------------------------------------------------

def _first_run(monkeypatch, tmp_path, tty: bool):
    raw = config.load_raw()
    raw.pop("server_name", None)
    config.save(raw)
    monkeypatch.setattr(cli, "cmd_cert", lambda: 0)
    monkeypatch.setattr(apply, "_tty", lambda: tty)
    answers = iter(["Workshop\n", "y\n"])
    monkeypatch.setattr(apply_executor.sys, "stdin", SimpleNamespace(readline=lambda: next(answers)))
    monkeypatch.setattr(secret_input, "ask", lambda prompt: "")
    res, root = _res(tmp_path), tmp_path / "root"
    return lambda: apply.execute([apply.Action("server_setup", "key")], run=Recorder(), resources=res, root=root)


def test_the_first_run_name_unattended(monkeypatch, tmp_path):
    if "server_name" in config.DEFAULTS or config._in_database():
        pytest.skip("the name is already saved here")
    _race(_first_run(monkeypatch, tmp_path, False), SAVE)


def test_the_first_run_questions(monkeypatch, tmp_path):
    if config._in_database():
        pytest.skip("the name is already saved here")
    _race(_first_run(monkeypatch, tmp_path, True), (apply_executor, "_ask"), skip=1)
    assert _at("server_name") == "Workshop"


def _port(monkeypatch):
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    return lambda: hubport.change_port("8799", root=config.paths().etc.parent / "root", state=lambda _p: ("free", ""))


@pytest.mark.parametrize("where", [(hubport, "check_port"), SAVE], ids=["while-the-port-is-checked", "at-the-save"])
def test_the_port(monkeypatch, where):
    _race(_port(monkeypatch), where)
    assert _at("port") == 8799


def test_a_failed_port_change_takes_back_only_the_port(monkeypatch):
    before = _at("port")
    change = _port(monkeypatch)

    def fail(*a, **k):
        raise OSError("no room")

    monkeypatch.setattr(apply, "write_avahi", fail)

    def saver():
        with pytest.raises(RuntimeError, match="the port was not changed"):
            change()

    _race(saver, (apply, "write_hub_dropin"))
    assert _at("port") == before


def test_the_station_panel_link():
    _race(lambda: panel_setup._set_link("wifi", 5005), SAVE)
    assert _at("station.panel_link") == "wifi"


def test_the_rollback_that_drops_a_newer_feature():
    cfg = config.load()
    cfg["modules"] = {**cfg["modules"], "klipper": False}
    config.save(cfg)
    _race(lambda: updates._modules_fit("0.3.0"), SAVE)
    assert "klipper" not in config.load_raw()["modules"]


# ---- the Klipper compatibility listener and the move to the native inventory -------------------------------

SPEC = {"bind": "0.0.0.0", "clients": ["192.168.1.50"]}     # a listener policy


def _listener(monkeypatch, bring_up=lambda *a, **k: None):
    monkeypatch.setattr(moonraker_takeover, "_bring_up", bring_up)
    monkeypatch.setattr(moonraker_takeover, "_api_clients_to_write", lambda: SimpleNamespace(clients=(), bind=None,
                                                                                           allow_entries=lambda: ()))
    policy = moonraker_takeover.Policy.parse(SPEC)
    return lambda: moonraker_takeover._apply_policy(config.load(), policy)


def test_the_listener_policy(monkeypatch):
    _race(_listener(monkeypatch), SAVE)
    assert config.load_raw()["native_moonraker"]["clients"]


def test_a_listener_that_does_not_start_takes_back_only_its_policy(monkeypatch):
    def fail(*a, **k):
        raise moonraker_takeover.TakeoverError("no start")

    start = _listener(monkeypatch, fail)

    def saver():
        with pytest.raises(moonraker_takeover.TakeoverError):
            start()

    _race(saver, (moonraker_takeover, "_bring_up"))
    assert not config.load_raw().get("native_moonraker")


def test_the_listener_switched_off(monkeypatch):
    _listener(monkeypatch)()
    monkeypatch.setattr(apply, "execute", lambda *a, **k: None)
    _race(lambda: moonraker_takeover.disable(config.load()), SAVE)
    assert not config.load_raw().get("native_moonraker")


def test_the_listener_after_an_archive_import(monkeypatch):
    policy = moonraker_takeover.Policy.parse(SPEC)
    monkeypatch.setattr(moonraker_takeover, "for_printers", lambda *a, **k: (policy, []))
    monkeypatch.setattr(inventory_migration, "_write_report", lambda _r: None)
    report = inventory_migration.ImportReport.__new__(inventory_migration.ImportReport)
    monkeypatch.setattr(inventory_migration.dataclasses, "replace", lambda obj, **kw: obj)
    _race(lambda: inventory_migration.finish_archive_import(report, lambda _cmd: 0, lambda _line: None), SAVE)
    assert config.load_raw()["native_moonraker"]["clients"]


def test_the_cutover_keeps_a_change_made_while_the_units_stopped(monkeypatch, tmp_path):
    mig = inventory_migration
    for name in ("guard_store",):
        monkeypatch.setattr(mig.datastore_mode, name, lambda *a, **k: None)
    for target, name in ((mig.apply, "execute"), (mig, "_systemctl"), (mig, "release_freeze"), (mig, "_check_free"),
                         (mig.os, "chown"), (mig.bio, "write_file"), (mig, "_write_report"), (mig, "_rename_in"),
                         (mig, "_printers_pending")):
        monkeypatch.setattr(target, name, lambda *a, **k: ())
    monkeypatch.setattr(mig, "_service_ids", lambda: (0, 0))
    monkeypatch.setattr(mig, "native_db", lambda: tmp_path / "native" / "inventory.db")
    monkeypatch.setattr(mig.dataclasses, "replace", lambda obj, **kw: obj)
    staged = SimpleNamespace(folder=tmp_path / "staged", report=SimpleNamespace(kind="file", to_xml=lambda: b""))
    raw = config.load_raw()
    candidate = {**raw, "spoolman_url": "http://moved.local:1"}
    _race(lambda: mig.cutover(staged, raw, candidate, units=[], policy=None, step=lambda _s: None), (mig, "_rename_in"))
    assert _at("spoolman_url") == "http://moved.local:1"


def test_a_reverted_cutover_takes_back_only_its_own_change(monkeypatch):
    mig = inventory_migration
    monkeypatch.setattr(mig.inventory_access, "revoke", lambda *a, **k: None)
    raw = config.load_raw()
    candidate = {**raw, "spoolman_url": "http://moved.local:1"}
    config.save(candidate)
    _race(lambda: mig._revert(raw, candidate, [], saved=True, moved=[], stopped=False, source_stopped=False,
                              reenable_source=False), SAVE)
    assert _at("spoolman_url") == config._merge(config.DEFAULTS, raw).get("spoolman_url")


# ---- the lock itself --------------------------------------------------------------------------------------

def test_only_what_was_changed_is_laid_over_the_settings():
    before = {"a": 1, "gone": 2, "d": {"x": 1, "y": 1}, "same": 5}
    after = {"a": 3, "d": {"x": 1, "y": 2}, "same": 5, "new": {"k": 1}}
    now = {"a": 1, "gone": 2, "d": {"x": 9, "y": 1}, "same": 6, "other": 7}
    assert config.with_changes(now, before, after) == {"a": 3, "d": {"x": 9, "y": 2}, "same": 6, "other": 7,
                                                       "new": {"k": 1}}


def _hold(held, go):
    with config.editing():
        held.set()
        go.wait(60)


def test_a_killed_holder_holds_nothing():
    held, go = FORK.Event(), FORK.Event()
    holder = FORK.Process(target=_hold, args=(held, go))
    holder.start()
    assert held.wait(30)
    os.kill(holder.pid, signal.SIGKILL)
    holder.join(30)
    assert cmd_config.cmd_config_set("web_instructions", OTHER) == 0


def test_the_page_says_who_holds_the_settings():
    said = helper_server._translate_store_error(safe_fs.LockWaitExpired("another process holds X for over 60 s; "
                                                                        "nothing was changed"))
    assert said.status == 503 and said.message.startswith("another process holds X")
