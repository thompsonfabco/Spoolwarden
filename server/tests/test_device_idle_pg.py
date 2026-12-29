"""`security.device_idle_days` with the pairings in PostgreSQL: the counts live in a device's `body` column."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from spoolwarden import audit_read, config, events, pairing, watch
from spoolwarden.event_sink import StoreSink, set_sink
from moved_store_fixtures import moved_pg  # noqa: F401  (fixture)
from test_w01_pairings_once import _converted_export, _hub, _old_hub
from test_w01_t07_3 import connection, posix  # noqa: F401  (fixtures)

DAY = 24 * 60 * 60 + 1      # seconds: just past one counted look


def test_the_count_and_the_removal_in_the_database(moved_pg, monkeypatch, tmp_path):  # noqa: F811
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"SPOOLWARDEN_{name.upper()}", str(tmp_path / name))
    pairing.make_cert("idle-test", [], config.paths().etc)
    now = [1_800_000_000.123456789]     # finer than the database keeps a time
    monkeypatch.setattr(pairing, "time", SimpleNamespace(time=lambda: now[0]))
    set_sink(StoreSink())
    token = pairing.redeem_code(pairing.issue("old phone").code)
    device = pairing.check(token)
    loop = watch.Loop(devices=lambda: [])
    cfg = config.load()
    cfg["security"] = {"device_idle_days": 7}
    config.save(cfg)
    loop._expire_devices()
    for _ in range(6):
        now[0] += DAY
        loop._expire_devices()
    assert next(d for d in pairing._read("devices.json") if d["id"] == device)["idle_days"] == 6
    now[0] += DAY
    loop._expire_devices()
    assert pairing.check(token) is None and pairing.devices() == []
    found = events.store().read(0, 100, ["device.removed"], audit=audit_read.token("cli"))["events"]
    set_sink(None)
    assert [(e["data"]["reason"], e["data"]["days"]) for e in found] == [("idle", "7")]


@posix
def test_the_counts_survive_the_import_and_the_export_back(connection, monkeypatch, tmp_path):  # noqa: F811
    live, _own = _old_hub(monkeypatch, tmp_path)
    assert pairing.check(pairing.redeem_code(pairing.issue("test phone").code))
    values = {"idle_days": 5, "idle_seen": 1_700_000_000.5, "idle_at": 1_700_000_100.25}
    devs = pairing._read("devices.json")
    next(d for d in devs if d["name"] == "test phone").update(values)
    pairing._write("devices.json", devs)
    out = _converted_export(connection, live, tmp_path)
    _hub(monkeypatch, out)
    back = next(d for d in pairing._read("devices.json") if d["name"] == "test phone")
    assert {key: back[key] for key in values} == values
