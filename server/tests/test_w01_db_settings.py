"""Every setting the database holds can be changed (D754, F97): `config set` and `config get`, their checks, two
changes at once, the event, and the Checks row for a file value that is not used."""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import pytest

from spoolwarden import audit_read, cli, config, events, helper, modules, setting_keys, status
from spoolwarden.cli import cmd_config, context
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)

DOC = Path(__file__).resolve().parents[2] / "docs" / "architecture" / "datastore-mode.md"    # the key lists

# per key: a value as typed, what it is read as, and a value that must be refused
SAMPLES = {
    "web.push": ("on", True, "maybe"),
    "remote.hostname": ("hub.example.com", "hub.example.com", "Not A Host"),
    "remote.email": ("owner@example.com", "owner@example.com", "owner"),
    "remote.acme_window": ("03:30 Europe/Berlin", "03:30 Europe/Berlin", "25:00"),
    "library.url": ("https://example.com/library.json", "https://example.com/library.json", "ftp://example.com/x"),
    "library.schedule": ("weekly", "weekly", "hourly"),
    "orders.file": ("/srv/orders.json", "/srv/orders.json", "orders.json"),
    "tag_sources": ('[{"name": "bench", "url": "http://bench.local/last-tag"}]',
                    [{"name": "bench", "url": "http://bench.local/last-tag"}], '[{"name": "bench"}]'),
    "slicer_printers": ('[{"name": "Sovol SV08 MAX", "slicer": "orca", "nozzles": ["0.4"]}]',
                        [{"name": "Sovol SV08 MAX", "slicer": "orca", "nozzles": ["0.4"]}],
                        '[{"name": "Sovol SV08 MAX", "nozzles": []}]'),
    "presets_orca": ("on", True, "2"),
    "presets_orca_nozzles": ('["0.4", "0.6"]', ["0.4", "0.6"], '["big"]'),
    "auto_remap": ("off", False, "sometimes"),
    "intake.tare_hints": ('{"Sunlu": 137}', {"Sunlu": 137}, '{"Sunlu": "heavy"}'),
    "intake.model": ("claude-test", "claude-test", "x" * 101),
    "local_intake.repo": ("someone/reader", "someone/reader", "reader"),
    "local_intake.api": ("https://api.example.com", "https://api.example.com", "http://api.example.com"),
    "local_intake.token_file": ("/etc/hub/token", "/etc/hub/token", "token"),
    "web_instructions": ("Ask before adding a spool.", "Ask before adding a spool.", "   "),
    "events.keep_days": ("90", 90, "10"),
    "updates.schedule": ("weekly", "weekly", "monthly"),
    "updates.repo": ("someone/hub", "someone/hub", "a/b/c"),
    "updates.api": ("https://api.example.com", "https://api.example.com", "api.example.com"),
    "updates.token_file": ("/etc/hub/token", "/etc/hub/token", "token"),
    "telemetry.humidity_history": ("on", True, "often"),
    "operational_rules": ("[]", [], '{"key": "x"}'),
    "print_management.profile": ("observe_only", "observe_only", "everything"),
    "print_management.draining": ("on", True, "later"),
    "print_management.extensions": ('["webhooks"]', ["webhooks"], '["other"]'),
}


@pytest.fixture(autouse=True)
def installed(request, monkeypatch):
    """A Hub as installed (native inventory), in the database when the test asks for one; no root, no systemd."""
    if "moved_pg" in request.fixturenames:
        request.getfixturevalue("moved_pg")
    monkeypatch.setattr(context, "_no_systemd", lambda: True)
    cfg = config.load()
    modules.native_settings(cfg)
    config.save(cfg)


def _get(capsys, key):
    capsys.readouterr()
    assert cmd_config.cmd_config_get(key) == 0
    return capsys.readouterr().out.strip()


def _database_keys() -> set[str]:
    """Every database key and sub-key of the defaults and of the helper's page tables."""
    out = set()
    for key, value in config.split_bootstrap(config.DEFAULTS)[1].items():
        out |= {f"{key}.{name}" for name in value} if isinstance(value, dict) else {key}
    pages = set(helper.GENERAL) | set(helper.SETTINGS)
    return out | {k for k in pages if config.split_bootstrap({k.split(".")[0]: {}})[0] == {}
                  and k.split(".")[0] not in config.BOOTSTRAP_KEYS}


def _way(key: str) -> bool:
    return (key in cmd_config._set_keys() or key in helper.GENERAL or key in setting_keys.OTHER_WAYS
            or key.split(".")[0] in setting_keys.OTHER_WAYS)


def test_every_database_key_has_a_way_to_change_it():
    keys = _database_keys()
    assert {"slicer_printers", "presets_orca", "tag_sources", "web.push"} <= keys
    assert sorted(k for k in keys if not _way(k)) == []


def test_every_documented_database_key_or_section_has_a_way():
    table = DOC.read_text(encoding="utf-8").split("Keys kept in the database:")[1].split("A key not named here")[0]
    named = [n for line in table.splitlines() if line.startswith("| `")
             for n in re.findall(r"`([a-z_.]+)`", line.split("|")[1])]
    assert "presets_orca_nozzles" in named
    known = set(cmd_config._set_keys()) | set(helper.GENERAL) | set(setting_keys.OTHER_WAYS)
    assert sorted(n for n in named if n not in known and not any(k.startswith(n + ".") for k in known)) == []


def test_every_command_only_key_is_documented():
    text = DOC.read_text(encoding="utf-8")
    assert sorted(k for k in setting_keys.KEYS if f"`{k}`" not in text) == []


def test_samples_cover_every_key():
    assert set(SAMPLES) == set(setting_keys.KEYS)


@pytest.mark.parametrize("key", sorted(SAMPLES))
def test_a_value_is_saved_and_read_back(key, capsys):
    typed, value, _bad = SAMPLES[key]
    assert cmd_config.cmd_config_set(key, typed) == 0
    out = capsys.readouterr().out
    assert setting_keys.KEYS[key].after in out
    assert setting_keys.value_of(config.load(), key) == value
    shown = _get(capsys, key)
    assert (shown if isinstance(value, str) else json.loads(shown)) == value


@pytest.mark.parametrize("key", sorted(SAMPLES))
def test_a_wrong_value_is_refused_and_nothing_is_saved(key, capsys):
    before = config.load()
    assert cmd_config.cmd_config_set(key, SAMPLES[key][2]) == 2
    assert f"nothing was saved: {key}: expected " in capsys.readouterr().err
    assert config.load() == before


def test_null_takes_an_optional_key_back_to_its_default():
    assert cmd_config.cmd_config_set("library.url", "https://example.com/l.json") == 0
    assert cmd_config.cmd_config_set("library.url", "null") == 0
    assert config.load()["library"]["url"] is None


def test_a_value_loading_would_refuse_is_not_saved(capsys):
    cfg = config.load()
    cfg["modules"] = {"server": True, "ai_intake": True, "orders": True}      # orders needs the reader
    cfg["orders"] = {"file": "/srv/orders.json"}
    config.save(cfg)
    assert cmd_config.cmd_config_set("orders.file", "null") == 1
    assert "orders needs orders.file" in capsys.readouterr().err
    assert config.load()["orders"]["file"] == "/srv/orders.json"


def test_the_value_is_read_from_a_file(tmp_path, capsys):
    source = tmp_path / "printers.json"
    source.write_text(SAMPLES["slicer_printers"][0], encoding="utf-8")
    assert cmd_config.cmd_config_set("slicer_printers", None, str(source)) == 0
    assert config.load()["slicer_printers"] == SAMPLES["slicer_printers"][1]
    assert cmd_config.cmd_config_set("slicer_printers", None, str(tmp_path / "none.json")) == 2
    assert "could not be read" in " ".join(capsys.readouterr().err.split())      # wrapped at any space
    assert cmd_config.cmd_config_set("slicer_printers", "[]", str(source)) == 2
    assert cmd_config.cmd_config_set("slicer_printers", None) == 2


@pytest.mark.parametrize("pair", [(("web.push", "on"), ("presets_orca", "on")),
                                  (("server_name", "Bench"), ("auto_remap", "off"))])
def test_two_changes_at_once_lose_none(pair, monkeypatch):
    real = config.save

    def slow(cfg, **kw):
        time.sleep(0.5)         # the other change reads meanwhile unless the read waits for this save
        real(cfg, **kw)

    monkeypatch.setattr(config, "save", slow)
    done = []
    threads = [threading.Thread(target=lambda k=k, v=v: done.append(cmd_config.cmd_config_set(k, v))) for k, v in pair]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert done == [0, 0]
    cfg = config.load()
    for key, typed in pair:
        assert setting_keys.value_of(cfg, key) == {"on": True, "off": False}.get(typed, typed)


def _changes():
    return [e for e in events.store().read(0, 1000, ["settings.changed"], audit=audit_read.token("cli"))["events"]]


def test_the_database_is_changed_and_the_event_names_the_key_only(moved_pg, monkeypatch, capsys):
    monkeypatch.setenv("SUDO_USER", "pat")
    monkeypatch.setattr(events.sink, "_is_root", lambda: True)    # the command runs as root: the database takes a cli actor from the helper's role only
    assert cmd_config.cmd_config_set("slicer_printers", SAMPLES["slicer_printers"][0]) == 0
    assert config.load()["slicer_printers"] == SAMPLES["slicer_printers"][1]
    assert "slicer_printers" not in config.load_files_raw()
    assert json.loads(_get(capsys, "slicer_printers")) == SAMPLES["slicer_printers"][1]
    assert cmd_config.cmd_config_set("server_name", "Bench Hub") == 0
    found = _changes()
    assert [e["data"]["names"] for e in found] == ["slicer_printers", "server_name"]
    assert {e["actor"]["name"] for e in found} == {"pat"}
    assert "Sovol" not in json.dumps(found) and "Bench Hub" not in json.dumps([e["data"] for e in found])


def test_checks_names_the_file_values_that_are_not_used(moved_pg):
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


def test_checks_has_no_such_row_without_a_database():
    assert cmd_config.cmd_config_set("presets_orca", "on") == 0
    assert list(status.settings_file_rows()) == []


def test_the_command_line_takes_get_and_file(tmp_path, capsys):
    source = tmp_path / "printers.json"
    source.write_text(SAMPLES["slicer_printers"][0], encoding="utf-8")
    assert cli.main(["config", "set", "slicer_printers", "--file", str(source)]) == 0
    capsys.readouterr()
    assert cli.main(["config", "get", "slicer_printers", "--json"]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["ok"] is True and answer["value"] == SAMPLES["slicer_printers"][1]
