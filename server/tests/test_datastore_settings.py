"""Pre-save Enterprise transition checks and application of already-saved settings (W20, W21)."""
from __future__ import annotations

import os
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from spoolwarden import apply, config, datastore_mode as dm, inventory_migration, modules, output, updates
from spoolwarden.apply.plan import Action
from spoolwarden.cli import cmd_features, context, modules_menu

pytestmark = pytest.mark.datastore_record  # Each case supplies the mode record, including a fresh install.
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows always uses HOME")  # Bound database modes only.


@pytest.fixture
def record(tmp_path, monkeypatch):
    path = tmp_path / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)
    dm.forget_cache()

    def write(mode):
        if mode == dm.ENTERPRISE_PG:
            rec = dm.Record(mode, cutover_id="c1", database_name="hub", system_identifier="10", epoch=1)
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
@pytest.mark.parametrize("mode,enterprise", [(dm.ENTERPRISE_PG, False), (dm.ENTERPRISE_PG, None),
                                              (dm.LEGACY_SPLIT, False), (dm.ENTERPRISE_PG, True)])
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
    protected = mode == dm.ENTERPRISE_PG and not enterprise
    expected = [a for a in original if a.kind != "enterprise_db"] if protected else original
    assert execute.call_args.args[0] == expected
    finish.assert_called_once_with(cfg, pairing=False)
    assert any("PostgreSQL remains" in call.args[0] for call in note.call_args_list) is protected
