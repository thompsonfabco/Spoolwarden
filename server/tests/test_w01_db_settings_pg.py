"""The database's cases of changing a setting (D754): the values go to the database, the event names the key only,
Checks names a file value that is not used, and a saved Enterprise policy decides how long records are kept."""
from __future__ import annotations

import json

import pytest

from spoolwarden import audit_read, config, datastore_mode, enterprise, events, modules, setting_keys, status
from spoolwarden.cli import cmd_config, context
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store.errors import StoreUnavailable
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)

PRINTERS = '[{"name": "Sovol SV08 MAX", "slicer": "orca", "nozzles": ["0.4"]}]'   # a value of slicer_printers, as typed


@pytest.fixture(autouse=True)
def installed(moved_pg, monkeypatch):  # noqa: F811
    """A Hub as installed, its settings in the database; no root, no systemd."""
    monkeypatch.setattr(context, "_no_systemd", lambda: True)
    cfg = config.load()
    modules.native_settings(cfg)
    config.save(cfg)


def _get(capsys, key):
    capsys.readouterr()
    assert cmd_config.cmd_config_get(key) == 0
    return capsys.readouterr().out.strip()


def _changes():
    return [e for e in events.store().read(0, 1000, ["settings.changed"], audit=audit_read.token("cli"))["events"]]


def test_the_database_is_changed_and_the_event_names_the_key_only(monkeypatch, capsys):
    monkeypatch.setenv("SUDO_USER", "pat")
    monkeypatch.setattr(events.sink, "_is_root", lambda: True)    # the command runs as root: the database takes a cli actor from the helper's role only
    assert cmd_config.cmd_config_set("slicer_printers", PRINTERS) == 0
    assert config.load()["slicer_printers"] == json.loads(PRINTERS)
    assert "slicer_printers" not in config.load_files_raw()
    assert json.loads(_get(capsys, "slicer_printers")) == json.loads(PRINTERS)
    assert cmd_config.cmd_config_set("server_name", "Bench Hub") == 0
    found = _changes()
    assert [e["data"]["names"] for e in found] == ["slicer_printers", "server_name"]
    assert {e["actor"]["name"] for e in found} == {"pat"}
    assert "Sovol" not in json.dumps(found) and "Bench Hub" not in json.dumps([e["data"] for e in found])


def test_checks_names_the_file_values_that_are_not_used():
    assert cmd_config.cmd_config_set("presets_orca", "on") == 0
    assert list(status.settings_file_rows()) == []
    path = config.paths().etc / "config.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.update({"presets_orca": False, "server_name": "Edited", "web": {**stored.get("web", {}), "push": True}})
    path.write_text(json.dumps(stored), encoding="utf-8")
    assert config.load()["presets_orca"] is True
    rows = list(status.settings_file_rows())
    assert [r.key for r in rows] == ["hub.settings-file"]
    assert "presets_orca, server_name, web.push" in rows[0].text
    assert "config set KEY VALUE" in rows[0].fix
    assert any(r.key == "hub.settings-file" for r in status.rows())


def test_the_days_to_keep_are_refused_once_a_policy_is_saved(capsys):
    policy.save_policy(policy.load_policy(apply_break_glass=False, allow_empty=True))
    before = config.load()
    assert cmd_config.cmd_config_set("events.keep_days", "600") == 2
    assert "Enterprise > SIEM Forwarding" in " ".join(capsys.readouterr().err.split())
    assert config.load() == before


@pytest.mark.parametrize("on, code", [(True, 2), (False, 0)])
def test_the_days_to_keep_with_a_saved_policy_and_the_settings_in_files(on, code, monkeypatch, capsys):
    policy.save_policy(policy.load_policy(apply_break_glass=False, allow_empty=True))
    split = datastore_mode.ModeState(datastore_mode.LEGACY_SPLIT)   # the record of an Enterprise database, settings in files
    monkeypatch.setattr(datastore_mode, "read_mode", lambda path=None: split)
    monkeypatch.setattr(enterprise, "is_enabled", lambda cfg=None: on)
    assert cmd_config.cmd_config_set("events.keep_days", "600") == code
    assert ("Enterprise > SIEM Forwarding" in " ".join(capsys.readouterr().err.split())) is on
    assert (config.load()["events"]["keep_days"] == 600) is not on


def test_the_days_to_keep_are_saved_where_no_policy_was(monkeypatch, capsys):
    def none(**_kw):
        raise StoreUnavailable("no row", reason="policy_missing")

    monkeypatch.setattr(policy, "public_policy", none)
    assert cmd_config.cmd_config_set("events.keep_days", "500") == 0
    assert "at least 365 days" in " ".join(capsys.readouterr().out.split())
    assert config.load()["events"]["keep_days"] == 500
