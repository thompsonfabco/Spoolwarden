"""An apply that fails after web_state stopped the web app starts it again when the Hub can go on (D943)."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm, modules
from spoolwarden.apply import executor
from spoolwarden.apply.plan import Action
from spoolwarden.enterprise.store import cluster
from spoolwarden.enterprise.store.restore import situation

WEB = executor.WEB_UNIT                                           # the unit these tests watch
STOP = ["systemctl", "stop", WEB]                                 # what web_state does to it
START = ["systemctl", "start", WEB]                               # what a failed apply owes it
SWITCH = [Action("web_state"), Action("enterprise_db", "on")]     # the two actions of a plan that matter here


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """A Hub on its files whose `modules apply` switches Enterprise on; `active` says whether the web app runs,
    `mode` what the record says, `ran` the commands."""
    state = SimpleNamespace(active=True, mode=dm.LEGACY_SPLIT, ran=[], fail=None)

    def run(cmd):
        if cmd[:2] == ["systemctl", "is-active"]:
            if not state.active:
                raise subprocess.CalledProcessError(3, cmd)
            return
        state.ran.append(list(cmd))
        if cmd == state.fail:
            raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    monkeypatch.delenv("SPOOLWARDEN_NO_SYSTEMD", raising=False)
    monkeypatch.setattr(dm, "read_mode", lambda *a, **k: SimpleNamespace(mode=state.mode, ok=True, reason=""))
    monkeypatch.setattr(dm, "claim_switch_on", lambda starts=False: False)
    monkeypatch.setattr(executor, "_web_state", lambda ex: ex.ok(STOP))
    monkeypatch.setattr(executor, "_enterprise_db_was_off", lambda ex: True)
    for name in ("_ensure_service_spool_parent", "_ensure_root_audit_spool"):
        monkeypatch.setattr(executor, name, lambda: None)
    for name in ("_relay_emptied_packages", "_remake_empty_certificate"):
        monkeypatch.setattr(executor, name, lambda ex: None)
    monkeypatch.setattr(modules, "save_enterprise", lambda on: None)
    monkeypatch.setattr(cluster, "read_database_config", lambda: None)

    def provision(**kwargs):
        kwargs["before_bootstrap"]()
        return SimpleNamespace(major=18), False

    monkeypatch.setattr(cluster, "provision_local_cluster", provision)
    monkeypatch.setattr(cluster, "migrate_and_import_events", lambda **kw: None)
    monkeypatch.setattr(situation, "switch_on_stop", lambda: ("", "", False))

    def apply(actions=SWITCH) -> str:
        with pytest.raises(Exception) as refused:
            executor.execute(list(actions), run=run, resources=tmp_path, root=tmp_path)
        return str(refused.value)

    state.apply = apply
    return state


def _restore_left(monkeypatch):
    monkeypatch.setattr(situation, "switch_on_stop", lambda: ("a restore is unfinished", "restore --abandon", True))


def _database_refuses(monkeypatch, error):
    def refuse(**_kw):
        raise error

    monkeypatch.setattr(cluster, "migrate_and_import_events", refuse)


def test_the_restore_stop_starts_the_web_app_again(hub, monkeypatch):
    _restore_left(monkeypatch)
    assert "was not switched on" in hub.apply()
    assert hub.ran == [STOP, ["systemctl", "daemon-reload"], START]


@pytest.mark.parametrize("error", [RuntimeError("refused"), OSError("no answer"), ValueError("not foreseen")])
def test_a_database_that_refuses_starts_the_web_app_again(hub, monkeypatch, error):
    _database_refuses(monkeypatch, error)
    hub.apply()
    assert hub.ran[0] == STOP and hub.ran[-1] == START and hub.ran.count(START) == 1


def test_a_later_step_that_fails_starts_the_web_app_again(hub, monkeypatch):
    monkeypatch.setattr(executor, "_enterprise_db", lambda ex, state: None)
    hub.fail = ["systemctl", "daemon-reload"]
    hub.apply([*SWITCH, Action("daemon_reload")])
    assert hub.ran[-1] == START


def test_a_web_app_that_did_not_run_is_not_started(hub, monkeypatch):
    _restore_left(monkeypatch)
    hub.active = False
    hub.apply()
    assert hub.ran == [STOP]


@pytest.mark.parametrize("mode", [dm.MIGRATING, dm.RECOVERY_REQUIRED])
def test_a_held_hub_keeps_the_web_app_down(hub, monkeypatch, mode):
    def half_made(**_kw):
        hub.mode = mode
        raise RuntimeError("stopped half way")

    monkeypatch.setattr(cluster, "migrate_and_import_events", half_made)
    hub.apply()
    assert START not in hub.ran


def test_the_missing_key_refusal_starts_what_ran_before_once(hub, monkeypatch):
    def missing(ex):
        raise executor.ApplyError("the master key is missing")

    monkeypatch.setattr(executor, "require_key_before_change", lambda **kw: None)
    monkeypatch.setattr(executor, "_require_key_or_none", missing)
    monkeypatch.setattr(executor, "_save_enterprise_off", lambda ex, e: None)
    assert "master key" in hub.apply([Action("web_state"), Action("enterprise_key_mode")])
    assert hub.ran == [STOP, ["systemctl", "daemon-reload"], START]
