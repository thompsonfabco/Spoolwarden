"""Pre-save Enterprise transition checks and application of already-saved settings (W20, W21)."""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import apply, cli, config, datastore_mode as dm, inventory_migration, modules, output, updates
from spoolwarden.apply import executor
from spoolwarden.apply.plan import Action
from spoolwarden.cli import cmd_config, cmd_features, context, modules_menu
from spoolwarden.cli.config_items import _ITEMS
from spoolwarden.helper import ops_system

pytestmark = pytest.mark.datastore_record  # Each case supplies the mode record, including a fresh install.
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows always uses HOME")  # Bound database modes only.


@pytest.fixture
def record(tmp_path, monkeypatch):
    path = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)
    dm.forget_cache()

    def write(mode, reason="cutover_row"):
        if mode == dm.ENTERPRISE_PG:
            rec = dm.Record(mode, cutover_id="c1", database_name="hub", system_identifier="10", epoch=1)
        elif mode == dm.RECOVERY_REQUIRED:
            rec = dm.Record(mode, reason=reason)
        elif mode == dm.MIGRATING:
            rec = dm.Record(mode, earlier_mode=dm.LEGACY_SPLIT, generation=2)
        else:
            rec = dm.Record(mode)
        path.write_bytes(dm.render(rec))
        dm.forget_cache()

    yield write
    dm.forget_cache()


def _settings(enterprise):
    cfg = {"modules": {"server": True}}
    modules.native_settings(cfg)
    if enterprise is not None:
        cfg["modules"]["enterprise"] = enterprise
    return cfg


@pytest.mark.parametrize("mode", [None, dm.HOME, dm.LEGACY_SPLIT])
def test_before_cutover_enterprise_can_be_turned_off(record, mode, monkeypatch):
    if mode is not None:
        record(mode)
    plan = Mock(return_value=[])
    monkeypatch.setattr(apply, "plan", plan)
    cfg = _settings(False)
    assert context._plan_error(cfg, _settings(True)) is None
    plan.assert_called_once_with(cfg)


@posix_only
@pytest.mark.parametrize("mode", [dm.ENTERPRISE_PG, dm.MIGRATING])
@pytest.mark.parametrize("proposed", [False, None])
def test_only_an_actual_disable_is_refused(record, mode, proposed, monkeypatch):
    record(mode)
    cfg = _settings(proposed)
    with pytest.raises(modules.ModuleError, match="uninstall flow"):
        modules.check_enterprise_disable(cfg, _settings(True))
    modules.check_enterprise_disable(_settings(True), _settings(True))
    modules.check_enterprise_disable(_settings(True), _settings(False))
    plan = Mock(return_value=[])
    monkeypatch.setattr(apply, "plan", plan)
    assert context._plan_error(cfg, _settings(False)) is None
    plan.assert_called_once_with(cfg)


@posix_only
@pytest.mark.parametrize("entry", ["toggle", "menu", "setup"])
def test_feature_change_stops_before_saving_or_applying(record, monkeypatch, entry):
    record(dm.ENTERPRISE_PG)
    # Give each load a fresh copy: the CLI edits its candidate in place.
    monkeypatch.setattr(config, "load_raw", lambda: _settings(True))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(context, "_tty", lambda: False)
    save = Mock()
    execute = Mock(return_value=0)
    errors = Mock()
    monkeypatch.setattr(config, "save", save)
    monkeypatch.setattr(context, "_run_apply", execute)
    monkeypatch.setattr(output, "error", errors)
    if entry == "toggle":
        rc = cmd_features.cmd_modules_toggle("enterprise", False, yes=True)
    elif entry == "setup":
        rc = cmd_features.cmd_modules_set("station", server="192.0.2.42")
    else:
        ui = SimpleNamespace(suspended=nullcontext)
        cfg = config.load()
        changed, rc = modules_menu._apply_features(
            ui, cfg, frozenset({"server"}), {"enterprise"}, modules.enabled(cfg), None,
        )
        assert not changed
    assert rc == 1
    assert "uninstall flow" in errors.call_args.args[0]
    save.assert_not_called()
    execute.assert_not_called()


@posix_only
def test_enterprise_disable_reports_uninstall_flow_through_a_pipe(record, monkeypatch):
    record(dm.ENTERPRISE_PG)
    monkeypatch.setattr(config, "load_raw", lambda: _settings(True))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setenv("COLUMNS", "80")
    save, apply_settings = Mock(), Mock()
    monkeypatch.setattr(config, "save", save)
    monkeypatch.setattr(context, "_run_apply", apply_settings)
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(read_fd, encoding="utf-8") as reader, ThreadPoolExecutor(max_workers=1) as pool:
            with os.fdopen(write_fd, "w", encoding="utf-8") as writer:
                captured = pool.submit(reader.read)
                with redirect_stdout(writer), redirect_stderr(writer):
                    rc = cli.main(["modules", "disable", "enterprise", "--yes"])
            text = captured.result()
    finally:
        output.reset()
    assert rc == 1
    assert "uninstall flow" in " ".join(text.split())
    save.assert_not_called()
    apply_settings.assert_not_called()


@posix_only
@pytest.mark.parametrize("mode,enterprise", [(dm.ENTERPRISE_PG, False), (dm.ENTERPRISE_PG, None),
                                              (dm.LEGACY_SPLIT, False), (dm.ENTERPRISE_PG, True),
                                              (dm.MIGRATING, False), (dm.RECOVERY_REQUIRED, False)])
def test_apply_keeps_other_actions_and_protects_the_active_database(record, monkeypatch, mode, enterprise):
    record(mode)
    cfg = _settings(enterprise)
    selection = "on" if enterprise else "off"
    actions = [Action("datastore_record"), Action("enterprise_egress_dropin", selection),
               Action("datastore_recompute")]
    if enterprise is not None:
        actions.insert(1, Action("enterprise_db", selection))
    original = list(actions)
    execute, finish, note = Mock(), Mock(), Mock()
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(apply, "plan", lambda candidate: actions)
    monkeypatch.setattr(apply, "execute", execute)
    monkeypatch.setattr(apply, "finish", finish)
    monkeypatch.setattr(output, "note", note)
    monkeypatch.setattr(context, "_remember_network_lkg", lambda: None)
    monkeypatch.setattr(inventory_migration, "write_missing_report", lambda: False)
    monkeypatch.setattr(updates, "_read_state", lambda: {})
    assert context._run_apply(pairing=False) == 0
    assert actions == original
    protected = mode in (dm.ENTERPRISE_PG, dm.MIGRATING, dm.RECOVERY_REQUIRED) and not enterprise
    expected = [a for a in original if a.kind != "enterprise_db"] if protected else original
    assert execute.call_args.args[0] == expected
    finish.assert_called_once_with(cfg, pairing=False)
    if mode in (dm.MIGRATING, dm.RECOVERY_REQUIRED):
        assert any(dm.read_mode().reason in call.args[0] for call in note.call_args_list)
    else:
        assert any("PostgreSQL remains" in call.args[0] for call in note.call_args_list) is protected


@posix_only
@pytest.mark.parametrize("reason", ["cutover_row", "sealed_source", "record_unreadable"])
def test_recovery_refuses_disable_before_helper_or_cli_save(record, reason, monkeypatch, capsys):
    if reason == "record_unreadable":
        dm.record_path().write_bytes(b"not XML")
    else:
        record(dm.RECOVERY_REQUIRED, reason)
    assert dm.read_mode().reason == reason
    monkeypatch.setattr(config, "load_raw", lambda: _settings(True))
    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(context, "_tty", lambda: False)
    monkeypatch.setattr(ops_system._jobs, "_not_applying", lambda: None)
    save, start = Mock(), Mock()
    monkeypatch.setattr(config, "save", save)
    monkeypatch.setattr(ops_system._jobs, "_start_apply", start)
    with pytest.raises(ops_system.Refused) as caught:
        ops_system._module({"name": "enterprise", "on": False})
    assert caught.value.status == 400 and reason in str(caught.value)
    try:
        assert cli.main(["features", "off", "enterprise", "--yes", "--json"]) == 1
        result = json.loads(capsys.readouterr().out)
        assert result["ok"] is False and reason in result["error"]
    finally:
        output.reset()
    save.assert_not_called()
    start.assert_not_called()


@posix_only
@pytest.mark.parametrize("mode", [dm.ENTERPRISE_PG, dm.MIGRATING])
def test_helper_refuses_active_enterprise_disable(record, mode, monkeypatch):
    record(mode)
    monkeypatch.setattr(config, "load_raw", lambda: _settings(True))
    monkeypatch.setattr(ops_system._jobs, "_not_applying", lambda: None)
    save, start = Mock(), Mock()
    monkeypatch.setattr(config, "save", save)
    monkeypatch.setattr(ops_system._jobs, "_start_apply", start)
    with pytest.raises(ops_system.Refused, match="uninstall flow") as caught:
        ops_system._module({"name": "enterprise", "on": False})
    assert caught.value.status == 400
    save.assert_not_called()
    start.assert_not_called()


@posix_only
def test_config_set_rechecks_stale_menu_selection_before_save(record, monkeypatch):
    record(dm.ENTERPRISE_PG)
    # Enterprise came on after the menu loaded its old settings.
    monkeypatch.setattr(config, "load_raw", lambda: _settings(False))
    session = cmd_config._ConfigMenu(config.load(), None)
    monkeypatch.setattr(config, "load_raw", lambda: _settings(True))
    save = Mock()
    monkeypatch.setattr(config, "save", save)
    errors = Mock()
    monkeypatch.setattr(output, "error", errors)
    rc = cmd_config._commit_config_set(session, _ITEMS["voice"], "espeak", "Voice changed.",
                                       station_policy=False, refresh_station=False)
    assert rc == 1 and "uninstall flow" in errors.call_args.args[0]
    save.assert_not_called()


@posix_only
@pytest.mark.parametrize("mode", [dm.ENTERPRISE_PG, dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_planned_shutdown_rechecks_record_under_apply_lock(record, mode, tmp_path, monkeypatch):
    from spoolwarden.enterprise.store import cluster

    record(dm.LEGACY_SPLIT)
    monkeypatch.setattr(config, "load_raw", lambda: _settings(False))
    actions = [a for a in apply.plan(config.load()) if a.kind in ("datastore_record", "enterprise_db")]
    assert [(a.kind, a.arg) for a in actions][-1] == ("enterprise_db", "off")
    root = tmp_path / "root"
    root.mkdir()
    path = executor._under(root, str(dm.record_path()))
    path.parent.mkdir(parents=True, exist_ok=True)
    dm.write_record(dm.Record(dm.LEGACY_SPLIT), path)
    init = executor._Exec.__init__

    def live(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self.dry = False

    def transition(ex, recompute):
        # The first action sees a newer decision than the preview did.
        with pytest.raises(dm.TransitionBusy):
            dm._take_lock_at(path).release()
        record(mode)
        path.write_bytes(dm.record_path().read_bytes())

    monkeypatch.setattr(executor._Exec, "__init__", live)
    monkeypatch.setattr(executor, "_datastore_record", transition)
    run = Mock()
    probe = Mock(side_effect=AssertionError("protected database probed"))
    monkeypatch.setattr(cluster, "cluster_info", probe)
    if mode == dm.ENTERPRISE_PG:
        apply.execute(actions, root=root, run=run)
    else:
        with pytest.raises(apply.ApplyError) as caught:
            apply.execute(actions, root=root, run=run)
        assert dm.read_mode().reason in str(caught.value)
        assert dm.read_mode().action in str(caught.value)
    probe.assert_not_called()
    run.assert_not_called()
