"""Printer care facts are independent of production control. Tests use local records only."""
import uuid

import pytest

from spoolwarden import printer_care as care


def change(action, **values):
    return {"id": str(uuid.uuid4()), "action": action, **values}


def test_service_counters_reboot_unknown_and_idempotent_completion(tmp_path, monkeypatch):
    monkeypatch.setattr(care, "_path", lambda pid: tmp_path / pid / "records.json")
    def put(req, now):
        return care.apply("printer-a", "configured model", "operator-a", req, now=now)
    new = change("schedule", task="Inspect feed", unit="hours", every=10, guidance="Manufacturer service card A")
    assert put(new, 100)["schedules"][0]["due"] is None
    for i, reading in enumerate([25, 29, 1, 6]):
        view = put(change("meter", unit="hours", reading=reading, source="printer hour meter"), 101 + i)
    assert view["meters"]["hours"]["total"] == 35 and view["schedules"][0]["due"]
    done = change("complete", schedule=new["id"], parts="gear", minutes=15, notes="Tested manually.")
    closed = put(done, 106)
    assert closed["schedules"][0]["remaining"] == 10
    assert put(done, 108)["completions"] == closed["completions"]
    record, = closed["completions"]
    assert record["id"] == done["id"] and record["actor"] == "operator-a" and record["baseline"] == 35
    assert record["meter_source"] == "printer hour meter" and record["parts"] == "gear"
    with pytest.raises(ValueError):
        put({**done, "parts": "different"}, 120)


def test_known_capability_never_silently_overrides_temperature_or_unknown_hardening():
    needs = {"abrasive": True, "temperature": 280}
    assert care.compatible({"temperature": 300}, needs)["result"] == "unknown"
    actual = {"temperature": 250, "hardened": True, "source": "installed hotend manual"}
    result = care.compatible(actual, {**needs, "force": True})
    assert result["result"] == "unsupported" and result["source"] == actual["source"]
    assert care.compatible(actual, {"temperature": 230,"abrasive":False,"flexible":False})["result"] == "supported"


def test_manual_downtime_is_disjoint_and_does_not_reclassify_cancelled_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(care, "_path", lambda pid: tmp_path / "records.json")
    def write(req, event=None):
        return care.apply("p", "extension-family", "owner", req, evidence=event, now=100)
    write(change("downtime", start=10, end=30, reason="network"))
    with pytest.raises(ValueError):
        write(change("downtime", start=20, end=50, reason="mechanical"))
    row = write(change("downtime", start=30, end=40, reason="unknown"))["downtime"][0]
    assert row["source"] == "manual" and row["reason"] == "network"
    event = {"id": 8, "data": {"reason": "cancelled"}}
    with pytest.raises(ValueError):
        write(change("failure", event=8, reason="mechanical"), event)
    assert write(change("failure", event=8, reason="cancelled"), event)["failures"]["8"]["reason"] == "cancelled"

def test_inventory_matrix_respects_actual_declarations_and_missing_requirements(tmp_path, monkeypatch):
    monkeypatch.setattr(care, "_path", lambda pid: tmp_path / "printer.json")
    rows = [{"id":2,"name":"Composite","material":"PLA","settings_extruder_temp":240,
             "extra":{"requires_hardened_nozzle":"true","requires_flexible_feed":"false"}},
            {"id":3,"name":"No specifications"}, {"id":4,"owner_id":"hidden"}]
    first = care.material_matrix("printer",rows,0)
    assert [r["id"] for r in first["rows"]] == [2,3]
    assert first["rows"][0]["rules"]["hardened"] == "unknown"
    care.apply("printer","model","actor",change("capability",temperature=220,hardened=True,source="Installed nozzle label"),now=100)
    result = care.material_matrix("printer",rows,0)
    assert result["rows"][0]["result"] == "unsupported" and result["rows"][1]["result"] == "unknown"


def test_unknown_failure_classification_reopens_with_original_event_cause(tmp_path, monkeypatch):
    monkeypatch.setattr(care, "_path", lambda pid: tmp_path / pid / "records.json")
    evidence = {"id": 18, "data": {"reason": "controller stopped"}}
    request = change("failure", event=18, reason="unknown", notes="Cause still under investigation")
    care.apply("printer-a", "configured model", "operator-a", request, evidence=evidence, now=100)
    reopened = care.view("printer-a", now=500)["failures"]["18"]
    assert reopened["reason"] == "unknown" and reopened["observed"] == "controller stopped"
    assert reopened["event"] == evidence["id"] and reopened["id"] == request["id"]
    assert reopened["source"] == "manual" and reopened["actor"] == "operator-a"
    assert evidence == {"id": 18, "data": {"reason": "controller stopped"}}
