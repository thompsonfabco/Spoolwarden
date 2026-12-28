"""Every setting the database holds can be changed (D754, F97): `config set` and `config get`, their checks, two
changes at once, and when each change takes effect. The database's own cases are in test_w01_db_settings_pg.py."""
from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import cli, config, helper, hostaddr, intake, library, local_intake_install, modules, remote, setting_keys, status
from spoolwarden import rule_execution, rules, security_limits, tagsources, updates, watch
from spoolwarden.api import context as api_context
from spoolwarden.apply import systemd_units
from spoolwarden.bridge import mapping, slottest
from spoolwarden.cli import cmd_config, context
from spoolwarden.plugins.print_management import control_gate, service
from spoolwarden.profiles import builds
from spoolwarden.web import app as web_app

DOC = Path(__file__).resolve().parents[2] / "docs" / "architecture" / "datastore-mode.md"    # the key lists

# per key: a value as typed, what it is read as, and a value that must be refused
SAMPLES = {
    "web.push": ("on", True, "maybe"),
    "security.require_code": ("off", False, "maybe"),
    "security.code_tries": ("0", 0, "2"),
    "trusted.days": ("30", 30, "0"),
    "security.passphrase_required": ("off", False, "maybe"),
    "security.login_tries": ("0", 0, "21"),
    "security.connector_days": ("30", 30, "0"),
    "security.private_only": ("off", False, "maybe"),
    "security.mdns": ("off", False, "maybe"),
    "remote.hostname": ("hub.example.com", "hub.example.com", "Not A Host"),
    "remote.email": ("owner@example.com", "owner@example.com", "owner"),
    "remote.acme_window": ("03:30 Europe/Berlin", "03:30 Europe/Berlin", "25:00"),
    "library.url": ("https://example.com/library.json", "https://example.com/library.json", "ftp://example.com/x"),
    "library.schedule": ("weekly", "weekly", "hourly"),
    "orders.file": ("{orders}", "{orders}", "/srv/orders.json"),        # filled in by `_sample`
    "tag_sources": ('[{"name": "bench", "url": "http://bench.local/last-tag"}]',
                    [{"name": "bench", "url": "http://bench.local/last-tag"}], '[{"name": "bench"}]'),
    "slicer_printers": ('[{"name": "Sovol SV08 MAX", "slicer": "orca", "nozzles": ["0.4"]}]',
                        [{"name": "Sovol SV08 MAX", "slicer": "orca", "nozzles": ["0.4"]}],
                        '[{"name": "Sovol SV08 MAX", "nozzles": []}]'),
    "presets_orca": ("on", True, "2"),
    "presets_orca_nozzles": ('["0.4", "0.6"]', ["0.4", "0.6"], '["big"]'),
    "auto_remap": ("off", False, "sometimes"),
    "intake.tare_hints": ('{"Sunlu": 137}', {"Sunlu": 137}, '{"Sunlu": "heavy"}'),
    "local_intake.repo": ("someone/reader", "someone/reader", "reader"),
    "local_intake.api": ("https://api.example.com", "https://api.example.com", "http://api.example.com"),
    "local_intake.token_file": ("/etc/hub/token", "/etc/hub/token", "token"),
    "web_instructions": ("Ask before adding a spool.", "Ask before adding a spool.", "   "),
    "events.keep_days": ("90", 90, "10"),
    "security.device_idle_days": ("90", 90, "3"),
    "updates.schedule": ("weekly", "weekly", "monthly"),
    "updates.repo": ("someone/hub", "someone/hub", "a/b/c"),
    "updates.api": ("https://api.example.com", "https://api.example.com", "api.example.com"),
    "updates.token_file": ("/etc/hub/token", "/etc/hub/token", "token"),
    "telemetry.humidity_history": ("on", True, "often"),
    "operational_rules": ("[]", [], '{"key": "x"}'),
    "print_management.profile": ("observe_only", "observe_only", "everything"),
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


def _orders(name="orders.json") -> str:
    """An order history file in the state folder, holding one order; its path."""
    path = config.paths().state / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"items": [{"title": name}]}), encoding="utf-8")
    return str(path.resolve())


def _sample(key):
    typed, value, bad = SAMPLES[key]
    if key == "orders.file":
        typed = value = _orders()
    return typed, value, bad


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
    typed, value, _bad = _sample(key)
    assert cmd_config.cmd_config_set(key, typed) == 0
    out = capsys.readouterr().out
    spec = setting_keys.KEYS[key]
    assert (spec.off_after if value is False and spec.off_after else spec.after) in " ".join(out.split())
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


# ---- the review's findings ----------------------------------------------------------------------------

def _refused(capsys, key, typed, rc=2) -> str:
    before = config.load()
    capsys.readouterr()
    assert cmd_config.cmd_config_set(key, typed) == rc
    assert config.load() == before
    return " ".join(capsys.readouterr().err.split())


@pytest.mark.parametrize("window", ["03:30 Bad/Zone", "3:30 --"])
def test_a_window_with_an_unknown_zone_is_refused_and_never_written(window, capsys):
    assert "a time zone this system knows" in _refused(capsys, "remote.acme_window", window)
    cfg = {"web": {"public_url": "https://hub.example.com/filament"}, "remote": {"acme_window": window}}
    assert remote.settings(cfg)["window"] is None        # what the apply writes the timer drop-in from
    cfg["remote"]["acme_window"] = "03:30 UTC"
    assert remote.settings(cfg)["window"] == "03:30 UTC"


def test_checks_names_a_window_the_timer_refuses(monkeypatch):
    cfg = config.load()
    cfg["modules"] = {**cfg.get("modules", {}), "server": True, "web": True, "remote": True}
    cfg["web"] = {**cfg.get("web", {}), "public_url": "https://hub.example.com/filament"}
    cfg["remote"] = {"acme_window": "03:30 Bad/Zone"}
    config.save(cfg)
    monkeypatch.setattr(remote, "served_certificate", lambda: None)
    monkeypatch.setattr(remote, "certificate_warning", lambda _c: None)
    rows = {r.key: r for r in status.web_rows(config.load())}
    assert "03:30 Bad/Zone" in rows["web.acme-window"].text
    assert "config set remote.acme_window" in rows["web.acme-window"].fix


def test_draining_is_left_to_its_command(capsys):
    err = _refused(capsys, "print_management.draining", "on")
    assert "sudo spoolwarden print-management drain sudo spoolwarden print-management end-drain" in err   # each on its own line, unwrapped here
    capsys.readouterr()
    assert cmd_config.cmd_config_get("print_management.draining") == 0


def test_library_url_follows_the_readers_rule(capsys):
    assert "must be https://" in _refused(capsys, "library.url", "http://example.com/library/")


@pytest.mark.parametrize("key, typed", [
    ("intake.tare_hints", '{"Sun\\u0000lu": 1}'), ("intake.tare_hints", '{"Sunlu": Infinity}'),
    ("intake.tare_hints", '{"Sunlu": 1e999}'), ("updates.api", "https://api.example.com/\nx"),
    ("web_instructions", "a\x00b"), ("web_instructions", "a\udcffb"), ("server_name", "a\x00b")])
def test_what_the_settings_cannot_keep_is_refused(key, typed, capsys):
    assert "nothing was saved" in _refused(capsys, key, typed)


def test_text_for_the_connector_keeps_its_lines(tmp_path):
    source = tmp_path / "text.txt"
    source.write_bytes(b"one\r\ntwo\r\n")
    assert cmd_config.cmd_config_set("web_instructions", None, str(source)) == 0
    assert config.load()["web_instructions"] == "one\ntwo"


@pytest.mark.parametrize("error, words", [("ConstraintViolation", "nothing was saved"),
                                          ("CommitUnknown", "may or may not be saved")])
@pytest.mark.parametrize("key, typed", [("presets_orca", "on"), ("server_name", "Bench")])
def test_a_database_failure_is_told_truthfully(error, words, key, typed, monkeypatch, capsys):
    from spoolwarden.enterprise.store import errors

    def fail(*_a, **_kw):
        raise getattr(errors, error)("boom")

    monkeypatch.setattr(config, "save", fail)
    assert cmd_config.cmd_config_set(key, typed) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert words in err
    assert (f"spoolwarden config get {key}" in err) == (error == "CommitUnknown")


def test_a_file_that_is_too_large_or_no_file_is_not_read(tmp_path, capsys):
    big = tmp_path / "big.json"
    big.write_text(" " * 1_000_001, encoding="utf-8")
    assert cmd_config.cmd_config_set("slicer_printers", None, str(big)) == 2
    assert "larger than 1 MB" in " ".join(capsys.readouterr().err.split())
    pipe = tmp_path / "pipe"
    if hasattr(os, "mkfifo"):
        os.mkfifo(pipe)
    else:
        pipe.mkdir()
    assert cmd_config.cmd_config_set("slicer_printers", None, str(pipe)) == 2
    assert "not a regular file" in " ".join(capsys.readouterr().err.split())


def test_orders_file_outside_the_state_folder_is_refused(tmp_path, capsys):
    outside = tmp_path / "orders.json"
    outside.write_text("{}", encoding="utf-8")
    assert "expected an existing .json file in" in _refused(capsys, "orders.file", str(outside))


def test_source_and_exposure_keys_warn(capsys):
    assert cmd_config.cmd_config_set("updates.repo", "someone/hub") == 0
    assert setting_keys.WARNING in " ".join(capsys.readouterr().out.split())
    assert cmd_config.cmd_config_set("updates.repo", "null") == 0
    assert "Warning" not in capsys.readouterr().out
    assert cmd_config.cmd_config_set("presets_orca", "on") == 0
    assert "Warning" not in capsys.readouterr().out
    for key in setting_keys.KEYS:
        assert setting_keys.KEYS[key].warn == (key == "web.push" or key.startswith(("remote.", "updates.", "local_intake."))
                                               and key != "updates.schedule"), key
        assert setting_keys.KEYS[key].warn_off == (key == "security.private_only"), key     # turning it off opens
    for typed in ("../..", "a/..", "./b"):
        assert "a repository" in _refused(capsys, "updates.repo", typed)


def test_a_wrong_choice_is_not_printed_back(capsys):
    err = _refused(capsys, "appearance.theme", "hunter2-secret")
    assert "hunter2" not in err and "choose one of:" in err


def test_the_push_sentence_names_what_else_it_needs(capsys):
    assert cmd_config.cmd_config_set("web.push", "on") == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "spoolwarden[push]" in out and "IPAddressAllow=any" in out
    assert cmd_config.cmd_config_set("web.push", "off") == 0
    assert "IPAddressAllow" not in capsys.readouterr().out


def test_a_broken_address_is_refused_with_what_is_expected(capsys):
    err = _refused(capsys, "updates.api", "https://[")
    assert "expected an https address" in err and "IPv6" not in err


# ---- when a change takes effect: each group is run against the program that reads it ----------------------

def _running(monkeypatch):
    """The long-lived parts as a started Hub and web unit hold them."""
    held = {}
    real_mcp, real_intake = web_app.MCPServer, web_app.IntakeApp

    def mcp(*a, **kw):
        held["instructions"] = kw["instructions"]
        return real_mcp(*a, **kw)

    def app(*a, **kw):
        held["intake"] = real_intake(*a, **kw)
        return held["intake"]

    with monkeypatch.context() as m:
        m.setattr(web_app, "MCPServer", mcp)
        m.setattr(web_app, "IntakeApp", app)
        web_app.build_app(config.load(), sm=object(), claude=object())
    held["hub"] = api_context.build_context(sm=object(), enabled_modules=frozenset({"server", "environment_monitoring"}))
    return held


def _remap(held):
    watcher = SimpleNamespace(_settle=0, _retry=0, _m=SimpleNamespace(state=lambda _s: next(iter(slottest.ONLINE))),
                              _mapper=SimpleNamespace(in_progress=lambda _s: False))
    seen = SimpleNamespace(tries=0, since=0, last_try=None, pending=True)
    return mapping.LayoutWatch._due(watcher, "s", seen, {"print": {"gcode_state": "IDLE"}, "gcode_state": "IDLE"}, 1.0)


def _remote(name):
    def read(_held):
        try:
            return remote.settings(config.load())[name]
        except modules.ModuleError:
            return "not usable"

    return read


def _web(held):
    return held["intake"].tools.cfg()         # the web unit's live read


# per key: what the program does with it. Run on parts built before the change and on parts built after.
PROBES = {
    "web.push": lambda h: h["intake"].printers.push_on,
    "security.require_code": lambda h: security_limits.code_asked(False),
    "security.code_tries": lambda h: security_limits.code_tries(),
    "trusted.days": lambda h: security_limits.trusted_days(),
    "security.passphrase_required": lambda h: security_limits.passphrase_required(),
    "security.login_tries": lambda h: security_limits.login_tries(),
    "security.connector_days": lambda h: security_limits.connector_days(),
    "security.private_only": lambda h: hostaddr.hub_open(config.load()),
    "security.mdns": lambda h: systemd_units.mdns_on(config.load()),
    "remote.hostname": _remote("hostname"),
    "remote.email": _remote("email"),
    "remote.acme_window": _remote("window"),
    "library.url": lambda h: library.configured_url(config.load()),
    "library.schedule": lambda h: library.schedule(config.load()),
    "orders.file": lambda h: intake.available_orders(_web(h)),
    "tag_sources": lambda h: tagsources._sources(_web(h)),
    "slicer_printers": lambda h: builds._orca_config(),
    "presets_orca": lambda h: builds._orca_config(),
    "presets_orca_nozzles": lambda h: builds._orca_config(),
    "auto_remap": _remap,
    "intake.tare_hints": lambda h: (_web(h).get("intake") or {}).get("tare_hints"),      # a label read
    "local_intake.repo": lambda h: local_intake_install.settings(config.load())["repo"],
    "local_intake.api": lambda h: local_intake_install.settings(config.load())["api"],
    "local_intake.token_file": lambda h: local_intake_install.settings(config.load())["token_file"],
    "web_instructions": lambda h: h["instructions"],
    "events.keep_days": lambda h: watch.keep_days_now(config.load()),
    "security.device_idle_days": lambda h: (config.load().get("security") or {}).get("device_idle_days", 0),
    "updates.schedule": lambda h: updates.settings(config.load())["schedule"],
    "updates.repo": lambda h: updates.settings(config.load())["repo"],
    "updates.api": lambda h: updates.settings(config.load())["api"],
    "updates.token_file": lambda h: updates.settings(config.load())["token_file"],
    "telemetry.humidity_history": lambda h: (h["hub"].telemetry is not None
                                             and "environment.humidity" in h["hub"].telemetry.registry.keys()),
    "operational_rules": lambda h: h["hub"].rule_journal._rules()[1],
    "print_management.profile": lambda h: service._effective_capabilities(config.load()),
    "print_management.extensions": lambda h: service._effective_capabilities(config.load()),
}
RULE = '[{"key": "failure", "trigger": "print.failed", "action": "bench.note", "enabled": true}]'   # one rule


def _bench_action(monkeypatch) -> None:
    """A rule action of the test's own: the shipped ones need the Enterprise database."""
    actions = rules.build_registry((rules.ActionSpec("bench.note"),))
    monkeypatch.setattr(rules, "configured_registry", lambda _cfg=None: actions)
    monkeypatch.setattr(rule_execution, "configured_registry", lambda *_a: None)


def test_every_key_has_a_probe():
    assert set(PROBES) == set(setting_keys.KEYS)


@pytest.mark.parametrize("key", sorted(PROBES))
def test_a_change_takes_effect_when_the_answer_says(key, monkeypatch):
    cfg = config.load()
    cfg["modules"] = {**cfg.get("modules", {}), "server": True, "web": True, "printers": True, "ai_intake": True,
                      "orders": True}
    cfg["web"] = {**cfg.get("web", {}), "public_url": "https://hub.example.com/filament"}
    if key == "remote.hostname":
        cfg["web"].pop("public_url")             # else the name can only be the address's own
    if key == "presets_orca_nozzles":
        cfg["presets_orca"] = True
    if key == "operational_rules":
        _bench_action(monkeypatch)
    config.save(cfg)
    if key == "auto_remap":                      # a printer at rest whose slot map is out of date
        monkeypatch.setattr(mapping.ams, "load_map", lambda _s: SimpleNamespace(stale=True, suspect=False))
        monkeypatch.setattr(control_gate, "acquire_printer", lambda *_a, **_kw: contextlib.nullcontext())
    if key == "remote.hostname":
        monkeypatch.setattr(web_app, "public_url", lambda _c: "https://hub.example.com/filament")
    typed = RULE if key == "operational_rules" else _sample(key)[0]
    if key == "telemetry.humidity_history":      # on first, so that turning it off shows
        assert cmd_config.cmd_config_set(key, "on") == 0
        typed = "off"
    probe, after = PROBES[key], setting_keys.KEYS[key].after
    held = _running(monkeypatch)
    old = probe(held)
    assert cmd_config.cmd_config_set(key, typed) == 0
    new = probe(_running(monkeypatch))
    assert new != old, "the change changes nothing the program does"
    needs_restart = after in (setting_keys.RESTART_HUB, setting_keys.RESTART_WEB, setting_keys.RESTART_PUSH)
    assert (probe(held) == old) == needs_restart, after


def test_the_connector_text_takes_new_tares_at_the_web_restart(monkeypatch):
    cfg = config.load()
    cfg["web"] = {**cfg.get("web", {}), "public_url": "https://hub.example.com/filament"}
    config.save(cfg)
    held = _running(monkeypatch)
    assert cmd_config.cmd_config_set("intake.tare_hints", SAMPLES["intake.tare_hints"][0]) == 0
    assert "Sunlu 137" not in held["instructions"] and "Sunlu 137" in _running(monkeypatch)["instructions"]
    assert "sudo systemctl restart" in setting_keys.KEYS["intake.tare_hints"].after
