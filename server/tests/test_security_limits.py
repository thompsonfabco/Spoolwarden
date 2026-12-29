"""The two limits of the setup code the owner can change (security_limits.py): wrong codes per address
(`security.code_tries`) and the days a computer stays trusted (`trusted.days`). Their page is in
test_hub_security_group.py. The connector sign-in's three settings are read, saved and refused here too; what the web
unit does with them is in test_web_sign_in_limits.py."""
from __future__ import annotations

import json
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from spoolwarden import config, security_limits, setup_code, trusted
from spoolwarden.cli import cmd_config, context
from spoolwarden.helper import access as helper_access
from test_setup_page import CODE, client, env, helper, make, manager, post  # noqa: F401

auth = pytest.importorskip("spoolwarden.web.auth")    # the web unit's numbers, for the table test

ROOT = Path(__file__).resolve().parents[2]    # the repository
DAY = 24 * 3600                               # seconds
WRONG = "00000000"                            # a setup code that is not CODE
ADDRESS = "192.0.2.20"                        # a computer on the home network
# per key: a value that must be refused, as JSON to the page and as typed to `config set`
REFUSED = {"security.code_tries": ([True, "5", 2, 21, -1], ["true", "2", "21", "-1"]),
           "trusted.days": ([True, "5", 0, 366, -1], ["true", "0", "366", "-1"]),
           "security.passphrase_required": ([1, 0, "off", None], ["maybe", "2"]),
           "security.login_tries": ([True, "5", 21, -1], ["true", "21", "-1"]),
           "security.connector_days": ([True, "5", 0, 366, -1], ["true", "0", "366", "-1"])}


@pytest.fixture
def app(env, helper, manager):
    return make(env, helper, manager)


def _set(key: str, value) -> None:
    """A value written into the settings as a hand edit or a restore would, with no check."""
    section, name = key.split(".")
    cfg = config.load()
    cfg[section] = {**cfg[section], name: value}
    config.save(cfg)


def _check(c, code=WRONG):
    return post(c, "code/check", {"code": code}, code=None)


def test_three_tries(app):
    _set("security.code_tries", 3)
    c = client(app)
    got = [_check(c) for _ in range(3)]
    assert [(r.status_code, r.json()["tries_left"]) for r in got] == [(403, 2), (403, 1), (403, 0)]
    assert _check(c).status_code == 429 and _check(c, CODE).status_code == 429


def test_twenty_tries(app):
    _set("security.code_tries", 20)
    c = client(app)
    assert [_check(c).status_code for _ in range(6)] == [403] * 6


def test_no_limit_for_one_address_still_has_the_ceiling(app):
    _set("security.code_tries", 0)
    c = client(app)
    for _ in range(25):
        r = _check(c)
        assert r.status_code == 403 and "tries_left" not in r.json()
    assert _check(c, CODE).status_code == 200
    assert [_check(c).status_code for _ in range(setup_code.GLOBAL_MAX - 25)] == [403] * (setup_code.GLOBAL_MAX - 25)
    assert _check(c).status_code == 429 and _check(c, CODE).status_code == 429


def test_twenty_at_the_same_moment_are_counted_one_by_one(env, monkeypatch):
    _set("security.code_tries", 3)
    checked, answers = [], []

    def check(text):
        checked.append(text)
        time.sleep(0.05)
        return False

    monkeypatch.setattr(setup_code, "check", check)
    start = threading.Barrier(20)

    def guess():
        start.wait()
        try:
            helper_access._check_code(WRONG, ADDRESS)
        except helper_access.Refused as e:
            answers.append(e.status)

    threads = [threading.Thread(target=guess) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(checked) <= 3 and sorted(answers) == [403] * len(checked) + [429] * (20 - len(checked))


def test_a_new_computer_lasts_the_set_days(env):
    _set("trusted.days", 30)
    now = time.time()
    did, token = trusted.add("A", ADDRESS, now)
    assert [d["expires"] for d in trusted.listing(now)] == [now + 30 * DAY]
    assert trusted.use(token, ADDRESS, now + 31 * DAY) is None


def test_fewer_days_count_at_once(env):
    now = time.time()
    _did, token = trusted.add("A", ADDRESS, now - 8 * DAY)
    assert trusted.status(token)["trusted"] is True and len(trusted.listing()) == 1
    _set("trusted.days", 7)
    assert trusted.status(token)["trusted"] is False and trusted.listing() == [] and trusted.use(token, ADDRESS) is None


def test_more_days_count_from_the_next_use(env):
    now = time.time()
    _did, token = trusted.add("A", ADDRESS, now)
    _set("trusted.days", 365)
    assert trusted.listing(now)[0]["expires"] == now + 90 * DAY
    assert trusted.use(token, ADDRESS, now + 60)["expires"] == now + 60 + 365 * DAY
    assert trusted.listing(now + 60)[0]["expires"] == now + 60 + 365 * DAY


def test_the_status_names_the_days(env):
    _set("trusted.days", 30)
    assert trusted.status(None)["days"] == 30


@pytest.mark.parametrize("key", sorted(REFUSED))
def test_a_value_out_of_range_is_refused_and_counts_as_the_default(app, monkeypatch, capsys, key):
    monkeypatch.setattr(context, "_no_systemd", lambda: True)
    typed_json, typed_words = REFUSED[key]
    section, name = key.split(".")
    default = config.DEFAULTS[section][name]
    read = getattr(security_limits, "trusted_days" if section == "trusted" else name)
    before = config.load()
    c = client(app)
    for value in typed_json:
        assert post(c, "settings/general", {"values": {key: value}}).status_code == 400, value
    for word in typed_words:
        assert cmd_config.cmd_config_set(key, word) != 0, word
    assert config.load() == before
    for value in typed_json:
        _set(key, value)
        assert read() == default, value
        assert c.get("/setup/api/settings/general").json()["values"][key] == default, value


def test_settings_that_cannot_be_read_keep_the_default_and_renew_nobody(env, monkeypatch):
    now = time.time()
    _set("trusted.days", 7)
    _set("security.code_tries", 20)
    did, token = trusted.add("A", ADDRESS, now)
    end = trusted._load()["devices"][0]["expires"]

    def away():
        raise OSError("the database does not answer")

    monkeypatch.setattr(config, "load", away)
    answers = []
    for _ in range(6):
        with pytest.raises(helper_access.Refused) as e:
            helper_access._check_code(WRONG, ADDRESS)
        answers.append(e.value.status)
    assert answers == [403] * 5 + [429]
    assert trusted.use(token, ADDRESS, end - 1)["id"] == did
    assert trusted._load()["devices"][0]["expires"] == end
    assert trusted.use(token, ADDRESS, end + 1) is None


def test_config_set_saves_and_config_get_prints(env, monkeypatch, capsys):
    monkeypatch.setattr(context, "_no_systemd", lambda: True)
    for key, word, printed in (("trusted.days", "30", "30"), ("security.code_tries", "0", "0"),
                               ("security.passphrase_required", "off", "false"), ("security.login_tries", "0", "0"),
                               ("security.connector_days", "7", "7")):
        assert cmd_config.cmd_config_set(key, word) == 0
        capsys.readouterr()
        assert cmd_config.cmd_config_get(key) == 0
        assert capsys.readouterr().out.strip() == printed
    assert security_limits.trusted_days() == 30 and security_limits.code_tries() == 0
    assert security_limits.passphrase_required() is False and security_limits.login_tries() == 0
    assert security_limits.connector_days() == 7


def test_the_code_holds_the_numbers_of_the_security_table():
    rows = {r.get("id"): r for r in ET.parse(ROOT / "server" / "spoolwarden" / "security_table.xml").getroot().iter()}
    tries, days = rows["code_tries"], rows["trusted_days"]
    assert (tries.get("key"), days.get("key")) == ("security.code_tries", "trusted.days")
    assert [int(tries.get(a)) for a in ("default", "min", "max", "off")] == [
        config.DEFAULTS["security"]["code_tries"], security_limits.CODE_TRIES_MIN, security_limits.CODE_TRIES_MAX,
        security_limits.CODE_TRIES_OFF]
    assert [int(days.get(a)) for a in ("default", "min", "max")] == [
        config.DEFAULTS["trusted"]["days"], security_limits.TRUSTED_DAYS_MIN, security_limits.TRUSTED_DAYS_MAX]
    assert setup_code.LOCK_MAX == config.DEFAULTS["security"]["code_tries"]
    tries, days, needed = rows["login_tries"], rows["connector_days"], rows["passphrase_required"]
    assert [r.get("key") for r in (tries, days, needed)] == [
        "security.login_tries", "security.connector_days", "security.passphrase_required"]
    assert [int(tries.get(a)) for a in ("default", "min", "max", "off")] == [
        config.DEFAULTS["security"]["login_tries"], security_limits.LOGIN_TRIES_OFF, security_limits.LOGIN_TRIES_MAX,
        security_limits.LOGIN_TRIES_OFF]
    assert [int(days.get(a)) for a in ("default", "min", "max")] == [
        config.DEFAULTS["security"]["connector_days"], security_limits.CONNECTOR_DAYS_MIN,
        security_limits.CONNECTOR_DAYS_MAX]
    assert needed.get("default") == "true" and config.DEFAULTS["security"]["passphrase_required"] is True
    assert auth.LOCK_MAX == config.DEFAULTS["security"]["login_tries"]
    assert auth.REFRESH_TTL == config.DEFAULTS["security"]["connector_days"] * DAY


@pytest.mark.parametrize("lang", ["en", "de", "ru"])
def test_no_text_about_trust_names_a_fixed_number_of_days(lang):
    texts = json.loads((ROOT / "strings" / f"{lang}.json").read_text(encoding="utf-8"))
    for key in ("unlock_trust", "unlock_toast_trusted", "devices_trusted_explain", "settings_security_trusted_explain"):
        forms = texts[key].values()
        assert all("{count}" in f and "90" not in f for f in forms), key
    assert "90" not in texts["settings_security_trusted_row_explain"]
