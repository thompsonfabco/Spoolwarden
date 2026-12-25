"""`security.device_idle_days`: a paired device not used on that many days of the Hub running is removed, and an event
says why. The days are counted by the 5-minute round, never worked out from times."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from spoolwarden import alerts_api, audit_read, cli, config, demo, helper, modules, pairing, watch
from spoolwarden.cli import cmd_config, context
from spoolwarden.event_sink import StoreSink, set_sink
from spoolwarden.events import EventStore
from spoolwarden.setup_page.shell_html import BUILT_IN_DEVICES

DAY = 24 * 60 * 60 + 1      # seconds: just past one counted look
START = 1_800_000_000.0     # the test clock's first second


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    monkeypatch.setattr(context, "_no_systemd", lambda: True)
    pairing.make_cert("idle-test", [], config.paths().etc)
    cfg = config.load()
    modules.native_settings(cfg)           # a Hub as installed: `config set` refuses one that still names Spoolman
    config.save(cfg)
    return tmp_path


@pytest.fixture
def clock(monkeypatch):
    now = [START]
    monkeypatch.setattr(pairing, "time", SimpleNamespace(time=lambda: now[0]))
    return now


@pytest.fixture
def events(env):
    store = EventStore(env / "state" / "events")
    set_sink(StoreSink(store))
    yield store
    set_sink(None)


def pair(name="phone", **kw):
    token = pairing.redeem_code(pairing.issue(name, **kw).code)
    return token, pairing.check(token)


def turn_on(days=7):
    assert cmd_config.cmd_config_set("security.device_idle_days", str(days)) == 0


def look():
    """The step of the 5-minute round."""
    watch.Loop(devices=lambda: [])._expire_devices()


def days_pass(clock, count):
    for _ in range(count):
        clock[0] += DAY
        look()


def record(device_id):
    return next((d for d in pairing._read("devices.json") if d["id"] == device_id), None)


def removed(events):
    return events.read(0, 100, ["device.removed"], audit=audit_read.token("cli"))["events"]


def test_a_device_not_used_goes_at_the_seventh_counted_day_and_a_used_one_stays(clock, events):
    idle, idle_id = pair("old phone")
    used, used_id = pair("desk phone")
    turn_on()
    look()                                  # the first look: counted from here
    days_pass(clock, 3)
    assert pairing.check(used) == used_id   # one use in between
    days_pass(clock, 3)
    assert record(idle_id)["idle_days"] == 6 and not removed(events)
    days_pass(clock, 1)
    assert record(idle_id) is None and record(used_id)["idle_days"] == 3
    assert pairing.check(idle) is None
    event, = removed(events)
    assert event["subject"]["name"] == "old phone"
    assert (event["data"]["reason"], event["data"]["days"], event["data"]["kind"]) == ("idle", "7", "phone")
    assert alerts_api.words(event)[1] == "old phone was removed: not used for 7 days."


def test_a_removal_by_hand_reads_as_before(events):
    _, device = pair()
    assert pairing.revoke(device)
    event, = removed(events)
    assert event["data"] == {"kind": "phone"} and alerts_api.words(event)[1] == "phone was removed."


def test_the_round_of_the_hub_has_the_step(clock, events):
    _, device = pair()
    turn_on()
    loop = watch.Loop(devices=lambda: [])
    loop.tick()
    assert record(device)["idle_days"] == 0
    for _ in range(7):
        clock[0] += DAY
        loop.tick()
    assert record(device) is None and len(removed(events)) == 1


def test_rounds_inside_a_day_count_once_and_write_nothing(clock, monkeypatch):
    _, device = pair()
    turn_on()
    writes, real = [], pairing._write
    monkeypatch.setattr(pairing, "_write", lambda name, obj: (writes.append(name), real(name, obj)))
    for _ in range(2 * 24 * 12):            # two days of 5-minute rounds
        look()
        clock[0] += 300
    assert record(device)["idle_days"] == 1 and writes == ["devices.json"] * 2


def test_a_hub_that_was_off_a_jumped_clock_and_an_old_backup_add_one_day_at_most(clock, events):
    _, device = pair()
    turn_on()
    look()
    days_pass(clock, 3)
    backup = pairing._read("devices.json")
    clock[0] += 400 * DAY                   # off for 400 days, or a clock 400 days ahead
    look()
    assert record(device)["idle_days"] == 4
    clock[0] -= 400 * DAY                   # and back again
    look()
    assert record(device)["idle_days"] == 4 and record(device)["idle_at"] == clock[0]
    pairing._write("devices.json", backup)  # an old devices.json restored
    clock[0] += 100 * DAY
    look()
    assert record(device)["idle_days"] == 4 and not removed(events)


def test_a_device_in_use_while_the_clock_is_behind_its_last_use_is_not_counted(clock, events):
    token, device = pair()
    turn_on()
    look()
    clock[0] -= 400 * DAY                   # last_seen is now later than the clock, and a call does not move it
    for _ in range(20):
        assert pairing.check(token) == device
        days_pass(clock, 1)
    assert record(device) is not None and not removed(events)


def test_turning_it_on_after_an_update_removes_nothing_on_the_first_day(clock, events):
    _, device = pair()
    devs = pairing._read("devices.json")    # as 0.8.2 writes it: no idle values, last use a year ago
    devs[0]["last_seen"] = devs[0]["claimed"] = devs[0]["paired"] = START - 365 * DAY
    pairing._write("devices.json", devs)
    turn_on()
    for _ in range(24 * 12 - 1):
        look()
        clock[0] += 300
    assert record(device)["idle_days"] == 0 and not removed(events)


def test_the_hubs_own_pairings_and_a_pc_by_session_only_stay(clock, events):
    web = pair("web (MCP)", role=pairing.WEB_ROLE)[1]
    own = [pair(name)[1] for name in BUILT_IN_DEVICES]
    pc = pair("slicer PC", scope=pairing.PC_SYNC_SCOPE)[1]
    station = pair("station")[1]
    turn_on()
    for _ in range(12):
        pairing.remember_pc_sync_binding("session-1", pc)
        assert pairing.pc_sync_binding("session-1", None) == (pc, pairing.PC_SYNC_SCOPE)
        days_pass(clock, 1)
    assert all(record(device) is not None for device in [web, *own, pc])
    assert all("idle_days" not in record(device) for device in [web, *own])
    assert record(station) is None          # every other kind counts
    assert removed(events)[0]["data"]["kind"] == "station"


def test_the_session_of_a_pc_brings_last_seen_up_to_date_once_a_minute(clock):
    pc = pair("slicer PC", scope=pairing.PC_SYNC_SCOPE)[1]
    pairing.remember_pc_sync_binding("session-1", pc)
    clock[0] += 30
    pairing.pc_sync_binding("session-1", None)
    assert record(pc)["last_seen"] == START
    clock[0] += 31
    pairing.pc_sync_binding("session-1", None)
    assert record(pc)["last_seen"] == START + 61


def test_off_drops_the_values_once_and_then_writes_nothing(clock, monkeypatch):
    _, device = pair()
    turn_on()
    look()
    days_pass(clock, 2)
    assert cmd_config.cmd_config_set("security.device_idle_days", "0") == 0
    writes, real = [], pairing._write
    monkeypatch.setattr(pairing, "_write", lambda name, obj: (writes.append(name), real(name, obj)))
    days_pass(clock, 3)
    assert writes == ["devices.json"]
    assert not {"idle_days", "idle_seen", "idle_at"} & set(record(device))


def test_a_shorter_number_removes_the_devices_already_counted_past_it_at_the_next_round(clock, events):
    _, device = pair()
    turn_on(30)
    look()
    days_pass(clock, 10)
    turn_on(7)
    look()
    assert record(device) is None
    assert removed(events)[0]["data"]["days"] == "10"


def test_the_demo_and_a_value_the_setting_does_not_take_remove_nothing(clock, monkeypatch, events):
    _, device = pair()
    for value in (3, "7", True):
        config.save({"security": {"device_idle_days": value}})
        look()
    monkeypatch.setattr(demo, "is_on", lambda: True)
    config.save({"security": {"device_idle_days": 7}})
    look()
    days_pass(clock, 10)
    assert "idle_days" not in record(device) and not removed(events)


@pytest.mark.parametrize("typed", ["3", "731", "-1", "seven"])
def test_config_set_refuses_a_number_out_of_range_and_names_the_range(typed, capsys):
    before = config.load()
    assert cmd_config.cmd_config_set("security.device_idle_days", typed) == 2
    assert "0 (off) or a number of days from 7 to 730" in " ".join(capsys.readouterr().err.split())
    assert config.load() == before


def test_config_set_saves_and_get_reads_it_back(capsys):
    assert cli.main(["config", "set", "security.device_idle_days", "90"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "get", "security.device_idle_days"]) == 0
    assert capsys.readouterr().out.strip() == "90"


def test_the_page_takes_the_same_values():
    check = helper.GENERAL["security.device_idle_days"][0]
    assert [check(n) for n in (0, 7, 730)] == [0, 7, 730]
    for wrong in (3, 731, "90", True, False, None):
        with pytest.raises(ValueError, match="0 \\(off\\) or a whole number from 7 to 730"):
            check(wrong)
