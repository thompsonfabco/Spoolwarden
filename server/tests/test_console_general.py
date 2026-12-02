"""The Settings tab's whitelist: the helper's table is the only list of what the page may write into config.json."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from test_setup_page import Helper, client, env, make, post  # noqa: F401

from filament_kit import cli, config, remote, helper as setup_helper
from filament_kit.helper import _jobs as helper_jobs, ops_printers, ops_storage, ops_system, server as helper_server
from filament_kit.setup_console import general_tab

STATIC = Path(cli.__file__).parent.parent / "setup_static"


class Mgr:
    def sync(self):
        pass

    def state(self, serial):
        return None


@pytest.fixture
def app(env):  # noqa: F811
    return make(env, Helper(), Mgr())


@pytest.fixture
def restarts(env, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(ops_system, "_restart_kit", lambda: seen.append(True))
    monkeypatch.setattr(ops_storage, "_restart_kit", lambda: seen.append(True))
    return seen


@pytest.fixture
def applies(env, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(helper_jobs, "_start_apply", lambda checked=False: seen.append(True))
    monkeypatch.setattr(helper_server, "_start_apply", lambda checked=False: seen.append(True))
    return seen


def _set(app, key, value):
    return post(client(app), "settings/general", {"key": key, "value": value})


@pytest.mark.parametrize("key,value,read", [
    ("server_name", "  Workshop ", lambda c: c["server_name"] == "Workshop"),
    ("model", "claude-sonnet-5-5", lambda c: c["model"] == "claude-sonnet-5-5"),
    ("reads_per_day", 25, lambda c: c["reads_per_day"] == 25),
    ("station.tts", "espeak", lambda c: c["station"]["tts"] == "espeak"),
    ("intake.reader", "cloud-then-local", lambda c: c["intake"]["reader"] == "cloud-then-local"),
    ("local_intake.url", "http://gpu-box.example:7915/", lambda c: c["local_intake"]["url"] == "http://gpu-box.example:7915"),
    ("local_intake.tier", "gpu", lambda c: c["local_intake"]["tier"] == "gpu"),
    ("web.printer_changes", True, lambda c: c["web"]["printer_changes"] is True),
    ("web.printer_changes", False, lambda c: c["web"]["printer_changes"] is False),
    ("setup.hosts", "Kit.Example.Test, other.example.test.", lambda c: c["setup"]["hosts"] == ["kit.example.test", "other.example.test"]),
    ("setup.hosts", [], lambda c: c["setup"]["hosts"] == []),
    ("server_name", "x" * 100, lambda c: c["server_name"] == "x" * 100),             # the accepted maximums
    ("reads_per_day", 100000, lambda c: c["reads_per_day"] == 100000),
])
def test_each_key_saves(app, restarts, applies, key, value, read):
    r = _set(app, key, value)
    assert r.status_code == 200, r.text
    assert read(config.load())


@pytest.mark.parametrize("key,value", [
    ("server_name", ""), ("server_name", "x" * 101), ("server_name", "a\nb"), ("server_name", 5),
    ("model", ""), ("model", "has space"), ("model", "x/../y"),
    ("reads_per_day", 0), ("reads_per_day", -1), ("reads_per_day", "25"), ("reads_per_day", True), ("reads_per_day", 1.5),
    ("station.tts", "other"),
    ("intake.reader", "fastest"), ("intake.reader", None),
    ("local_intake.url", "gpu-box:7915"), ("local_intake.url", "http://h:7915/v1/read"), ("local_intake.url", "file:///x"),
    ("local_intake.tier", "tpu"),
    ("web.printer_changes", "true"), ("web.printer_changes", 1), ("web.printer_changes", None), ("web.printer_changes", "yes"),
    ("setup.hosts", "192.0.2.5"), ("setup.hosts", "bad_name!"), ("setup.hosts", [5]), ("setup.hosts", ["a.example.test"] * 21),
    ("setup.hosts", 5),
    ("reads_per_day", 100001),
])
def test_a_bad_value_is_refused_and_nothing_saved(app, restarts, applies, key, value):
    before = config.load()
    assert _set(app, key, value).status_code == 400
    assert config.load() == before and not restarts and not applies


@pytest.mark.parametrize("key", ["port", "spoolman_url", "station.allow", "orders.file", "modules", "web.lan", "web.public_url",
                                 "placement", "__class__", None, 5,
                                 "locations", "placement.pla_location", "placement.box_prefix", "placement.box_count",
                                 "placement.overflow"])    # the five old storage keys: the list is settings/storage now
def test_nothing_outside_the_table_is_written(app, key):
    before = config.load()
    assert _set(app, key, "x").status_code == 400
    assert config.load() == before


def test_it_needs_the_code(app):
    before = config.load()
    assert post(client(app), "settings/general", {"key": "server_name", "value": "x"}, code=None).status_code in (401, 403)
    assert post(client(app), "settings/general", {"key": "server_name", "value": "x"}, code="0000-0000").status_code == 403
    assert config.load() == before


def test_what_is_read_once_at_the_start_restarts_the_server(app, restarts, applies):
    assert _set(app, "reads_per_day", 5).json()["restarts"] is True
    assert _set(app, "model", "m1").json()["restarts"] is True
    assert len(restarts) == 2 and not applies


def test_what_is_read_each_time_restarts_nothing(app, restarts, applies):
    r = _set(app, "server_name", "Shop").json()
    assert r["restarts"] is False and r["applies"] is False and not restarts and not applies
    for key, value in (("intake.reader", "local"), ("local_intake.url", "http://10.0.0.5:7915"),
                       ("local_intake.tier", "cpu")):         # read on every label read
        r = _set(app, key, value).json()
        assert r["restarts"] is False and r["applies"] is False
    assert not restarts and not applies


def test_the_station_voice_goes_through_an_apply(app, restarts, applies):
    assert _set(app, "station.tts", "espeak").json()["applies"] is True
    assert applies and not restarts


def test_restart_is_no_block_and_only_the_kit(env, monkeypatch):  # noqa: F811
    monkeypatch.delenv("FK_NO_SYSTEMD")
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    ops_system._restart_kit()
    assert calls == [["systemctl", "restart", "--no-block", "filament-kit.service"]]


def test_the_view_needs_no_code_and_hides_the_spoolman_address(app):
    cfg = config.load()
    cfg["spoolman_url"] = "http://192.0.2.77:7912"
    config.save(cfg)
    r = client(app).get("/setup/api/settings/general")
    assert r.status_code == 200 and "192.0.2.77" not in r.text
    assert set(r.json()["values"]) == set(setup_helper.GENERAL)


def _external(monkeypatch, answers=True):
    cfg = config.load()
    cfg["modules"]["spoolman"] = False
    cfg["spoolman_url"] = "http://spoolman.example:7912"
    config.save(cfg)
    asked = []

    class Fake:
        def __init__(self, url, timeout=15):
            asked.append(url)

        def ping(self):
            if not answers:
                raise general_tab.SpoolmanError("connection refused")
            return "ok"
    monkeypatch.setattr(general_tab, "Spoolman", Fake)
    return asked


def test_spoolman_address_is_saved_after_it_answers_and_applies(app, monkeypatch, applies):
    asked = _external(monkeypatch)
    r = post(client(app), "settings/spoolman", {"url": "http://new.example:7912/"})
    assert r.status_code == 200, r.text
    assert asked == ["http://new.example:7912"] and config.load()["spoolman_url"] == "http://new.example:7912" and applies


def test_a_spoolman_that_does_not_answer_changes_nothing(app, monkeypatch, applies):
    _external(monkeypatch, answers=False)
    r = post(client(app), "settings/spoolman", {"url": "http://new.example:7912"})
    assert r.status_code == 400 and "nothing was changed" in r.json()["error"]
    assert config.load()["spoolman_url"] == "http://spoolman.example:7912" and not applies


def test_spoolman_address_is_not_probed_without_the_code(app, monkeypatch):
    asked = _external(monkeypatch)
    assert post(client(app), "settings/spoolman", {"url": "http://new.example:7912"}, code="0000-0000").status_code == 403
    assert asked == []


def test_the_helper_refuses_a_spoolman_address_with_the_module_on(env):  # noqa: F811
    with pytest.raises(setup_helper.Refused):
        ops_printers._spoolman_url({"url": "http://new.example:7912"})


def test_remote_issue_is_a_job_running_the_command():
    assert setup_helper.JOBS["remote_issue"] == ("remote", "issue", "--yes") and "remote_issue" in setup_helper.BUSY


def test_firewall_text_takes_the_code_and_the_module(app, monkeypatch):
    assert post(client(app), "remote/firewall", {}).status_code == 409
    cfg = config.load()
    cfg["modules"]["remote"] = True
    config.save(cfg)
    monkeypatch.setattr(remote, "settings", lambda c: {"x": 1})
    monkeypatch.setattr(remote, "firewall_text", lambda s, p: "the rules")
    assert post(client(app), "remote/firewall", {}, code="0000-0000").status_code == 403
    assert post(client(app), "remote/firewall", {}).json() == {"text": "the rules"}


def test_the_settings_tab_has_the_cards():
    src = (STATIC / "setup.js").read_text(encoding="utf-8")
    assert "[settingsTab]" in src
    tabs = (STATIC / "setup_settings_general.js").read_text(encoding="utf-8") + (STATIC / "setup_settings_system.js").read_text(encoding="utf-8")
    assert "function groupGeneral(" in tabs and "function remoteBlock(" in tabs and '"remote_issue"' in tabs


# ---------- several keys of one group at once (N2) ----------

def _group(app, values, **kw):
    return post(client(app), "settings/general", {"values": values}, **kw)


def test_a_mixed_group_names_each_bad_key_and_changes_nothing(app, restarts, applies):
    before = config.load()
    r = _group(app, {"server_name": "Shop", "reads_per_day": 0, "model": "x y", "port": 1,
                     "placement.overflow": "Floor"})      # an old storage key is "not a setting" now
    assert r.status_code == 400
    assert set(r.json()["errors"]) == {"reads_per_day", "model", "port", "placement.overflow"}
    assert "nothing was changed" in r.json()["error"]
    assert config.load() == before and not restarts and not applies


def test_a_good_group_saves_every_key_with_one_answer(app, restarts, applies):
    r = _group(app, {"server_name": "Shop", "intake.history_keep": 7, "reads_per_day": 25, "model": "m1"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "keys": ["server_name", "intake.history_keep", "reads_per_day", "model"],
                        "restarts": True, "applies": False}
    c = config.load()
    assert c["server_name"] == "Shop" and c["intake"]["history_keep"] == 7
    assert c["reads_per_day"] == 25 and c["model"] == "m1"
    assert len(restarts) == 1 and not applies


def test_a_group_with_nothing_to_restart_says_so(app, restarts, applies):
    r = _group(app, {"server_name": "Shop", "intake.history_keep": 3}).json()
    assert r["restarts"] is False and r["applies"] is False and not restarts and not applies


def test_a_group_with_the_station_voice_applies_once(app, restarts, applies):
    assert _group(app, {"station.tts": "espeak", "server_name": "Shop"}).json()["applies"] is True
    assert len(applies) == 1 and not restarts


@pytest.mark.parametrize("values", [{}, [], "x", None])
def test_a_group_needs_values(app, values):
    assert _group(app, values).status_code == 400


def test_a_group_needs_the_code(app):
    before = config.load()
    assert _group(app, {"server_name": "x"}, code=None).status_code in (401, 403)
    assert _group(app, {"server_name": "x"}, code="0000-0000").status_code == 403
    assert config.load() == before


def test_the_one_key_form_is_unchanged(app, restarts, applies):
    r = _set(app, "reads_per_day", 7).json()
    assert r == {"ok": True, "restarts": True, "applies": False} and config.load()["reads_per_day"] == 7
    bad = _set(app, "reads_per_day", 0)
    assert bad.status_code == 400 and bad.json()["field"] == "value" and "errors" not in bad.json()


def test_the_view_and_local_intake_health_show_local_intake_url(app, monkeypatch):
    cfg = config.load()
    cfg["modules"]["local_intake"] = True
    cfg["local_intake"] = {"url": "http://192.0.2.88:7915", "tier": "auto"}
    config.save(cfg)
    r = client(app).get("/setup/api/settings/general")
    assert r.status_code == 200
    assert r.json()["values"]["local_intake.url"] == "http://192.0.2.88:7915"
    monkeypatch.setattr(general_tab.local_reader, "test", lambda c: {
        "ok": False, "degraded": False, "url": "http://192.0.2.88:7915", "api_version": None,
        "version": None, "tiers": {}, "revise": False, "auth_required": False, "last_read_at": None,
        "error": "cannot reach http://192.0.2.88:7915", "capabilities": {}, "fp": None, "pin": None,
        "https": False, "warning": None,
    })
    r2 = client(app).get("/setup/api/settings/local-intake")
    assert r2.status_code == 200
    assert r2.json()["url"] == "http://192.0.2.88:7915"


def test_history_use_counts_valid_record_folders_without_parsing_json(app, monkeypatch):
    from filament_kit import intake_history
    from filament_kit.profiles import statexml
    root = intake_history._root()
    good = root / "abcdef012345"
    good.mkdir(parents=True, exist_ok=True)
    statexml.write(good / "record.json", {"id": "abcdef012345"}, mode=0o600, old_format={})
    (good / "photo1.jpg").write_bytes(b"12345")
    (root / "not_an_id_dir").mkdir(exist_ok=True)
    (root / "111111111111").mkdir(exist_ok=True)  # missing record.json XML
    monkeypatch.setattr(intake_history, "list_records", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not parse")))
    got = client(app).get("/setup/api/settings/general").json()["intake_history"]
    assert got == {"count": 1, "photo_bytes": 5}


@pytest.mark.parametrize("level,expected", [
    ("error", "error"),
    ("warning", "warning"),
    ("info", "info"),
    ("debug", "debug"),
    (" DEBUG ", "debug"),
])
def test_log_level_saves_and_applies_live(app, restarts, applies, level, expected):
    import logging
    from filament_kit import logging_cfg

    fk = logging.getLogger("filament_kit")
    st = logging.getLogger("intake-station")
    old_fk, old_st = fk.level, st.level
    try:
        r = _set(app, "log_level", level)
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "restarts": False, "applies": False}
        assert not restarts and not applies
        assert config.load()["log_level"] == expected
        want = logging_cfg.to_int(expected)
        assert fk.level == want and st.level == want
    finally:
        fk.setLevel(old_fk)
        st.setLevel(old_st)


@pytest.mark.parametrize("bad", ["trace", "", 123, None])
def test_log_level_invalid_is_refused(app, restarts, applies, bad):
    before = config.load()
    assert _set(app, "log_level", bad).status_code == 400
    assert config.load() == before and not restarts and not applies


def test_log_level_in_group_saves_and_applies_live(app, restarts, applies):
    import logging
    from filament_kit import logging_cfg

    fk = logging.getLogger("filament_kit")
    st = logging.getLogger("intake-station")
    old_fk, old_st = fk.level, st.level
    try:
        r = _group(app, {"log_level": "warning", "server_name": "Shop"})
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "keys": ["log_level", "server_name"], "restarts": False, "applies": False}
        assert not restarts and not applies
        c = config.load()
        assert c["log_level"] == "warning" and c["server_name"] == "Shop"
        assert fk.level == logging.WARNING and st.level == logging.WARNING
    finally:
        fk.setLevel(old_fk)
        st.setLevel(old_st)
