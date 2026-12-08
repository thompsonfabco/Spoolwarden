"""Every printer's state, job progress and slots in one read (`G printers/states`, / N14): it answers from what the
managers already hold, opens no printer connection, and leaves the per-printer replies as they were."""
from __future__ import annotations

import csv
import io

import pytest

from spoolwarden import api, trusted
from spoolwarden.bridge import registry, status
from test_setup_page import (AWAY, CODE, HOME, SERIAL, STATIC, client, env, helper, make)  # noqa: F401
from test_setup_trusted import _trust

NAME = "voron.example.com"
REPORT = {"gcode_state": "RUNNING", "subtask_name": "bracket", "mc_percent": 42, "mc_remaining_time": 30,
          "layer_num": 10, "total_layer_num": 50, "ams": {"tray_now": "0", "ams": [{"id": "0", "tray": [
              {"id": "0", "tray_type": "PLA", "tray_color": "FF0000FF", "tray_info_idx": "GFA00"}]}]}}


class CountingManager:
    """A Printers stand-in: reads are answered from held data; anything that would touch a printer is counted."""

    def __init__(self, held):
        self.held, self.touched, self.reads = held, [], 0

    def state(self, serial):
        return "connected" if self.held.get(serial) is not None else "offline"

    def summary(self, serial):
        return None

    def status(self, serial):
        self.reads += 1
        return self.held.get(serial)

    def __getattr__(self, name):    # sync, wait_settled, command, publish, request_pushall ...: a connection or a write
        self.touched.append(name)
        raise AttributeError(name)


def _klipper_status():
    return {"gcode_state": "STANDBY", "stage": "", "job": "", "percent": 0, "layer": None, "total_layers": None,
            "remaining_min": 0, "eta": None, "ams": [{"unit": 0, "label": "Toolhead", "kind": "tool", "slots": [
                {"slot": 0, "label": "T0", "type": "PETG", "color_hex": "00FF00", "present": True, "active": True,
                 "spool": None}]}]}


@pytest.fixture
def fleet():
    bambu = registry.Printer(SERIAL, "H2D", "H2D", "192.0.2.40", "12345678", True)
    registry.upsert(bambu)
    kl = registry.add_klipper("Workshop", NAME, 7125)
    off = registry.Printer("0948ZZ0A0000002", "P1S", "P1S", "192.0.2.41", "12345678", True)
    registry.upsert(off)
    held = {SERIAL: status.summarize(REPORT, [], printer_name="H2D", model="H2D"), kl.serial: _klipper_status()}
    return CountingManager(held), kl


def _states(env, helper, mgr, *, unlocked=True):
    app = make(env, helper, mgr, add=frozenset({"klipper"}))
    headers = {"X-Setup-Code": CODE} if unlocked else {}
    return client(app).get("/setup/api/printers/states", headers=headers)


def test_one_read_returns_every_printer_with_state_job_and_slots(env, helper, fleet):
    mgr, kl = fleet
    r = _states(env, helper, mgr)
    assert r.status_code == 200, r.text
    rows = {p["serial"]: p for p in r.json()["printers"]}
    assert set(rows) == {SERIAL, kl.serial, "0948ZZ0A0000002"}
    b, k, o = rows[SERIAL], rows[kl.serial], rows["0948ZZ0A0000002"]
    assert (b["family"], b["state"]) == ("bambu", "connected")
    assert b["job"]["gcode_state"] == "RUNNING" and b["job"]["percent"] == 42 and b["job"]["name"] == "bracket"
    assert b["job"]["remaining_min"] == 30 and (b["job"]["layer"], b["job"]["total_layers"]) == (10, 50)
    assert b["slots"][0]["slots"][0]["type"] == "PLA" and b["slots"][0]["slots"][0]["color_hex"] == "FF0000"
    assert (k["family"], k["state"]) == ("klipper", "connected")
    assert k["job"]["gcode_state"] == "STANDBY" and k["job"]["percent"] == 0 and k["job"]["name"] is None
    assert k["slots"][0]["slots"][0]["label"] == "T0"
    assert (o["state"], o["job"], o["slots"]) == ("offline", None, None)


def test_the_read_opens_no_printer_connection_and_shows_no_address(env, helper, fleet):
    mgr, kl = fleet
    r = _states(env, helper, mgr)
    assert r.status_code == 200 and mgr.touched == [] and mgr.reads == 3
    for secret in ("192.0.2.40", "12345678", NAME, "api_key"):
        assert secret not in r.text


def test_the_read_is_for_the_lan_only(env, helper, fleet):
    mgr, _ = fleet
    app = make(env, helper, mgr, add=frozenset({"klipper"}))
    assert client(app, AWAY).get("/setup/api/printers/states").status_code == 403


def test_the_per_printer_replies_are_unchanged(env, helper, fleet):
    mgr, kl = fleet
    app = make(env, helper, mgr, add=frozenset({"klipper"}))
    c = client(app)
    hdr = {"X-Setup-Code": CODE}
    before = c.get("/setup/api/state", headers=hdr).json()["printers"]["list"]
    assert c.get("/setup/api/printers/states", headers=hdr).status_code == 200
    assert c.get("/setup/api/state", headers=hdr).json()["printers"]["list"] == before
    keys = {r["serial"]: set(r) for r in before}
    assert keys[SERIAL] == {"serial", "serial_hash", "name", "model", "ip", "configured", "state", "pinned", "family",
                            "mapping", "report_why", "redacted"}
    assert keys[kl.serial] == {"serial", "serial_hash", "name", "model", "ip", "configured", "state", "pinned", "family",
                               "host", "port", "api_key", "lane_data", "redacted"}
    p = registry.load()[SERIAL]
    from spoolwarden.api import routes_printers as api_printers
    assert set(api_printers._printer_view(p, mgr)) == {"id", "name", "model", "serial", "ip", "configured", "state", "camera",
                                                       "model_name", "summary", "family", "pinned", "auto", "auto_possible"}


def test_locked_state_and_printer_states_redact_identity_and_addresses(env, helper, fleet):
    mgr, kl = fleet
    r = _states(env, helper, mgr, unlocked=False)
    assert r.status_code == 200
    body = r.json()
    assert body["printers_redacted"] is True
    assert [p["serial"] for p in body["printers"]] == ["locked-1", "locked-2", "locked-3"]
    assert all(p["redacted"] is True for p in body["printers"])
    for secret in (SERIAL, kl.serial, "0948ZZ0A0000002", "192.0.2.40", NAME):
        assert secret not in r.text


def test_printers_csv_requires_the_code_or_a_trusted_computer(env, helper, fleet):
    mgr, _ = fleet
    app = make(env, helper, mgr, add=frozenset({"klipper"}))
    c = client(app)
    path = "/setup/api/export/printers.csv"
    for refused in (c.get(path), c.get(path, headers={"X-Setup-Code": "00000000"}),
                    client(app, AWAY).get(path, headers={"X-Setup-Code": CODE})):
        assert refused.status_code == 403 and "content-disposition" not in refused.headers
    assert mgr.reads == 0

    assert _trust(c).status_code == 200
    r = c.get(path)
    assert r.status_code == 200 and trusted.COOKIE in r.headers["set-cookie"]
    assert "name,kind,model,slot,spool" in r.text


def test_printers_csv_contains_only_printer_and_slot_fields(env, helper, fleet):
    mgr, kl = fleet
    registry.rename(kl.serial, '=Étage, "Atelier"')
    unnamed = registry.add_klipper("", "192.0.2.44", 7125)
    registry.set_api_key(unnamed.serial, "moonraker-key")
    registry.set_address(unnamed.serial, "new-host", 7125)
    other = registry.add_klipper("", "former-printer.local", 7125)
    registry.set_address(other.serial, "other-host", 7125)
    single_label = registry.add_klipper("", "workshop-voron", 7125)
    registry.set_address(single_label.serial, "new-voron", 7125)
    registry.add_klipper("Workshop Voron", "192.0.2.45", 7125)
    mgr.held[kl.serial]["ams"][0]["slots"][0]["spool"] = {"id": 42, "name": "Secret spool description"}
    app = make(env, helper, mgr, add=frozenset({"klipper"}))
    r = client(app).get("/setup/api/export/printers.csv", headers={"X-Setup-Code": CODE})
    assert r.status_code == 200, r.text
    assert r.headers["Content-Type"] == "text/csv; charset=utf-8"
    assert r.headers["Content-Disposition"] == 'attachment; filename="printers.csv"'
    assert r.headers["Cache-Control"] == "no-store"
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0] == ["name", "kind", "model", "slot", "spool"]
    assert ["'=Étage, \"Atelier\"", "klipper", "", "T0", "42"] in rows
    assert ["P1S", "bambu", "P1S", "", ""] in rows
    assert ["Workshop Voron", "klipper", "", "", ""] in rows
    assert rows.count(["", "klipper", "", "", ""]) == 3
    assert all(len(row) == 5 for row in rows)
    for hidden in (NAME, SERIAL, "192.0.2.40", "192.0.2.44", "former-printer.local", "workshop-voron",
                   "new-voron", "12345678", "moonraker-key", "Secret spool description"):
        assert hidden not in r.text
    assert mgr.touched == []
