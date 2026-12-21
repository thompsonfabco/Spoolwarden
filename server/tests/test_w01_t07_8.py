"""AT07-8 (plan DB-01-T07 5.2): a first Enterprise enable with no user data activates in the same apply, and the
rest of the plan is filtered again; a Hub with data stays LEGACY_SPLIT with the conversion offered."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import apply, config, datastore_mode as dm, modules
from spoolwarden.apply import executor, systemd_units
from spoolwarden.apply.plan import Action
from spoolwarden.enterprise.store import activation_archive, conversion_preflight, conversion_recovery
from spoolwarden.import_adapters import core

INSTALL_SH = Path(__file__).resolve().parents[2] / "install" / "install.sh"  # the installer whose --restore sets the flag
LOCK = object()  # stands for the transition lock the apply holds

# A first-enable plan cut down to the actions that matter here, in plan order.
PLAN = [Action("datastore_record"), Action("native_init", "/inventory.db"), Action("enterprise_db", "on"),
        Action("datastore_recompute"), Action("daemon_reload"), Action("datastore_check_enable"),
        Action("datastore_activate_fresh"), Action("enable", "spoolwarden-inventory.service"),
        Action("ensure_fields"), Action("enable", "filament-kit.service")]


class _Hub:
    """The mode record, the census and the conversion's two entry points, faked."""

    def __init__(self, monkeypatch, *, mode: str = dm.HOME, reason: str = "", empty: bool = True,
                 was_off: bool = True):
        self.mode, self.reason = mode, reason   # what the record says, and why (record_missing on a first install)
        self.empty = empty                      # what the census answers
        self.ran: list[str] = []                # the action kinds run, in order
        self.calls: list[tuple] = []            # the conversion entry points called, with the lock they got
        self.fail_at: str | None = None         # the entry point that raises, and the mode it leaves
        self.fail_mode = dm.LEGACY_SPLIT        # the mode the record is left in when an entry point fails
        monkeypatch.setattr(systemd_units, "_no_systemd", lambda: False)
        monkeypatch.setattr(dm, "windows", lambda: False)
        monkeypatch.setattr(dm, "read_mode", lambda path=None: SimpleNamespace(mode=self.mode, reason=self.reason))
        monkeypatch.setattr(executor, "_step", self._step)
        monkeypatch.setattr(executor, "_enterprise_db", lambda ex, arg, **kw: self.ran.append("enterprise_db"))
        monkeypatch.setattr(executor, "_enterprise_db_was_off", lambda ex: was_off)
        monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: "live"))
        monkeypatch.setattr(conversion_preflight, "read_sources",
                            lambda source: (False, (), ()) if self.empty else (True, (), ()))
        monkeypatch.setattr(conversion_recovery, "start", self._start)
        monkeypatch.setattr(activation_archive, "finish", self._finish)

    def _step(self, ex, a):
        self.ran.append(a.kind)
        if a.kind == "datastore_record" and self.reason == "record_missing":
            self.mode, self.reason = dm.HOME, ""
        if a.kind == "datastore_recompute" and self.mode == dm.HOME:
            self.mode = dm.LEGACY_SPLIT         # database.xml was written: HOME -> LEGACY_SPLIT

    def _start(self, live, *, accept, activate, confirm=None, lock=None):
        self.calls.append(("start", live, lock))
        if self.fail_at == "start":
            self.mode = self.fail_mode
            raise RuntimeError("stopped")
        self.mode = dm.ENTERPRISE_PG

    def _finish(self, live=None, *, lock=None, start=True):
        self.calls.append(("finish", live, lock, start))
        if self.fail_at == "finish":
            raise RuntimeError("archive stopped")
        return ["archived"]


def _run(tmp_path, plan=PLAN):
    ex = systemd_units._Exec(lambda cmd: None, tmp_path, tmp_path)
    executor._execute(ex, list(plan), None, LOCK)


def test_empty_first_enable_activates_and_refilters_the_rest(tmp_path, monkeypatch, capsys):
    hub = _Hub(monkeypatch, mode=dm.RECOVERY_REQUIRED, reason="record_missing")
    _run(tmp_path)
    assert hub.mode == dm.ENTERPRISE_PG
    assert hub.calls == [("start", "live", LOCK), ("finish", "live", LOCK, False)]  # the held lock, no unit start
    # native_init ran before the activation (it created the empty store the activation archived); ensure_fields,
    # skipped in ENTERPRISE_PG, no longer runs after it, while unit starts stay
    assert hub.ran == ["datastore_record", "native_init", "enterprise_db", "datastore_recompute", "daemon_reload",
                       "datastore_check_enable", "enable", "enable"]
    assert "archived" in capsys.readouterr().out


def test_populated_enable_stays_split_with_the_conversion_offered(tmp_path, monkeypatch, capsys):
    hub = _Hub(monkeypatch, empty=False)
    _run(tmp_path)
    assert hub.mode == dm.LEGACY_SPLIT and hub.calls == []
    assert "ensure_fields" in hub.ran
    assert executor.CONVERT_ACTION in capsys.readouterr().out


@pytest.mark.parametrize("answer", ["raises", "stopping", "listed"])
def test_a_store_that_cannot_be_read_is_not_empty(monkeypatch, answer):
    def read(source):
        if answer == "raises":
            raise PermissionError("denied")
        return (False, ("refused",), ()) if answer == "stopping" else (False, (), ("I01 left out",))

    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: "live"))
    monkeypatch.setattr(conversion_preflight, "read_sources", read)
    assert executor._fresh_census() is False


def test_the_census_counts_an_unreadable_adapter_as_data(monkeypatch):
    def broken(adapter, source, on_row):
        raise OSError("unreadable")

    monkeypatch.setattr(core, "run", broken)
    user_data, stopping, _listed = conversion_preflight.read_sources(
        "live", adapters=[SimpleNamespace(codes=("I01",), control=())])
    assert user_data and stopping


def test_an_unreadable_census_keeps_the_hub_split(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch)
    monkeypatch.setattr(conversion_preflight, "read_sources", lambda source: (_ for _ in ()).throw(OSError("x")))
    _run(tmp_path)
    assert hub.mode == dm.LEGACY_SPLIT and hub.calls == []


@pytest.mark.parametrize("case", ["split_before", "database_on_before", "enterprise_pg"])
def test_a_later_apply_does_nothing(tmp_path, monkeypatch, case):
    if case == "split_before":           # an existing LEGACY_SPLIT Hub, even with Enterprise off and on again
        hub = _Hub(monkeypatch, mode=dm.LEGACY_SPLIT)
    elif case == "database_on_before":   # the database drop-ins were there: this apply did not turn it on
        hub = _Hub(monkeypatch, was_off=False)
    else:
        hub = _Hub(monkeypatch, mode=dm.ENTERPRISE_PG)
    _run(tmp_path)
    assert hub.calls == []
    assert hub.mode == (dm.ENTERPRISE_PG if case == "enterprise_pg" else dm.LEGACY_SPLIT)


def test_the_restore_flag_omits_the_activation(tmp_path, monkeypatch, capsys):
    hub = _Hub(monkeypatch)
    monkeypatch.setenv(executor.NO_FRESH_ACTIVATION, "1")
    _run(tmp_path)
    assert hub.mode == dm.LEGACY_SPLIT and hub.calls == []
    assert "restored" in capsys.readouterr().out


def test_install_restore_sets_the_flag():
    text = INSTALL_SH.read_text(encoding="utf-8")
    restore = text[text.index('if terminal[0] == "restore":'):text.index('argv = [cli, "restore"')]
    assert f'os.environ["{executor.NO_FRESH_ACTIVATION}"] = "1"' in restore
    assert executor.NO_FRESH_ACTIVATION not in text[text.index('argv = [cli, "restore"'):text.index("PY_OWNER\n")]


def test_entry_points_that_take_the_lock_themselves_are_not_called(tmp_path, monkeypatch, capsys):
    hub = _Hub(monkeypatch)
    monkeypatch.setattr(conversion_recovery, "start", lambda live, *, accept, **conversion: hub.calls.append("start"))
    _run(tmp_path)
    assert hub.mode == dm.LEGACY_SPLIT and hub.calls == []
    assert executor.CONVERT_ACTION in capsys.readouterr().out


def test_a_failure_before_the_freeze_leaves_the_split_hub(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch)
    hub.fail_at = "start"
    _run(tmp_path)
    assert hub.mode == dm.LEGACY_SPLIT and "ensure_fields" in hub.ran


@pytest.mark.parametrize("fail_at,mode", [("start", dm.MIGRATING), ("finish", dm.ENTERPRISE_PG)])
def test_a_failure_past_the_freeze_stops_the_apply(tmp_path, monkeypatch, fail_at, mode):
    hub = _Hub(monkeypatch)
    hub.fail_at, hub.fail_mode = fail_at, mode
    with pytest.raises(systemd_units.ApplyError, match="datastore show"):
        _run(tmp_path)
    assert "enable" not in hub.ran       # no unit is started after a stopped activation


def test_dry_run_and_a_missing_lock_activate_nothing(tmp_path, monkeypatch):
    hub = _Hub(monkeypatch)
    ex = systemd_units._Exec(lambda cmd: None, tmp_path, tmp_path)
    assert executor._datastore_activate_fresh(ex, None, True) is False
    ex.dry = True
    assert executor._datastore_activate_fresh(ex, LOCK, True) is False
    assert hub.calls == []


def _plan(tmp_path, monkeypatch, *, mode: str, reason: str = "", enterprise: bool) -> list[str]:
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(tmp_path / "etc"))
    monkeypatch.setattr(dm, "read_mode", lambda path=None: SimpleNamespace(mode=mode, reason=reason))
    cfg = modules.set_mode(config._merge(config.DEFAULTS, dict(NATIVE)), "server")
    cfg["modules"]["enterprise"] = enterprise
    return [a.kind for a in apply.plan(cfg)]


@pytest.mark.parametrize("mode,reason", [(dm.HOME, ""), (dm.RECOVERY_REQUIRED, "record_missing")])
def test_the_plan_places_the_action_after_the_check_enable(tmp_path, monkeypatch, mode, reason):
    kinds = _plan(tmp_path, monkeypatch, mode=mode, reason=reason, enterprise=True)
    assert kinds.count("datastore_activate_fresh") == 1
    at = kinds.index("datastore_activate_fresh")
    assert kinds.index("datastore_recompute") < kinds.index("datastore_check_enable") == at - 1
    assert at < kinds.index("ensure_fields") and at < kinds.index("enable")     # before Phase 2 starts anything


@pytest.mark.parametrize("mode,enterprise", [(dm.HOME, False), (dm.LEGACY_SPLIT, True), (dm.LEGACY_SPLIT, False)])
def test_home_and_split_plans_are_unchanged(tmp_path, monkeypatch, mode, enterprise):
    assert "datastore_activate_fresh" not in _plan(tmp_path, monkeypatch, mode=mode, enterprise=enterprise)
