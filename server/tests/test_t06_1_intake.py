"""T06-1: the import adapters of the intake, printer, document, secret and connector stores. Sources are written by the
file-side code where it runs without a service; no database."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from spoolwarden import firstrun, orders_import
from spoolwarden.bridge import snapshot
from spoolwarden.bridge.klipper import detect
from spoolwarden.bridge.klipper import manual as klipper_manual
from spoolwarden.import_adapters import core, intake
from spoolwarden.profiles import statexml

ADAPTER = {adapter.codes[0]: adapter for adapter in intake.ADAPTERS}  # first store code: its adapter
SECRET = "made-up-secret-value"  # must appear in no refused record
RECORD = "0123456789ab"  # a made-up history record id
PRINTER = "EXAMPLE0001"  # a made-up printer serial
DIGEST = "a" * 64  # a made-up token digest
JPEG = b"\xff\xd8made-up\xff\xd9"  # stands for a photo
WHEN = 1_700_000_000  # a fixed file time


@pytest.fixture
def source(tmp_path, monkeypatch) -> core.Source:
    for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web")):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / folder))
    return core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory")


def _tree(source: core.Source) -> dict:
    """Every file under the source with its content digest and time."""
    root = source.etc.parent
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file()}


def _run(code: str, source: core.Source) -> core.Result:
    """Two runs, which must agree and leave the source as it was."""
    before = _tree(source)
    first, second = core.run(ADAPTER[code], source), core.run(ADAPTER[code], source)
    assert first.digest == second.digest and first.refused == second.refused
    assert _tree(source) == before
    assert SECRET not in repr(first.refused)
    return first


def _rows(result: core.Result, table: str) -> list[dict]:
    return [row.values for row in result.rows if row.table == table]


def _put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_every_adapter_yields_nothing_without_a_source(source):
    for adapter in intake.ADAPTERS:
        result = _run(adapter.codes[0], source)
        assert result.rows == [] and result.refused == []


def test_every_code_is_covered():
    codes = sorted(code for adapter in intake.ADAPTERS for code in adapter.codes)
    assert codes == sorted(["S10", "S12", "S13", "S14", "S15", "M03", "M04", "M05", "M07", "M08", "M12", "M16", "M22",
                            "M26", "M27", "O17", "C35", "S08", "S09", "S26", "C29", "I30"])


def test_read_stamps(source):
    statexml.write_list(source.state / "reads.json", [float(WHEN), {"t": WHEN, "ticket": DIGEST, "device": "bench"},
                                                      {"t": WHEN, "ticket": DIGEST}], 0o644, state_owned=True)
    result = _run("S10", source)
    at = datetime.fromtimestamp(WHEN, timezone.utc)
    assert _rows(result, "intake.read_stamp") == [
        {"taken_at": at, "ticket_hash": None, "device": None},
        {"taken_at": at, "ticket_hash": DIGEST, "device": "bench"}]
    assert [r.reason for r in result.refused] == [intake.TWICE]


def test_orders_and_a_planted_change(source):
    orders_import.import_orders(json.dumps([{"seller": "Example", "material": "PLA", "id": "o1"}]))
    result = _run("S12", source)
    row, = _rows(result, "intake.order_line")
    assert (row["id"], row["qty"], row["seller"]) == ("o1", 1, "Example") and result.refused == []
    orders_import.import_orders(json.dumps([{"seller": "Other", "id": "o1"}]), replace=True)
    assert _run("S12", source).digest != result.digest


def test_the_hub_failed_reads_are_imported_and_the_web_ones_listed(source):
    for root, rid in ((source.state, "read1"), (source.web, "read2")):
        folder = root / "failed" / rid
        _put(folder / "photo0.jpg", JPEG)
        _put(folder / "meta.json", json.dumps({"hint": "blue", "tag_uid": None}).encode())
        os.utime(folder, (WHEN, WHEN))
    _put(source.state / "failed" / "read1" / "photo9.jpg", JPEG)
    result = _run("S13", source)
    assert [(r["holder"], r["read_id"], r["hint"]) for r in _rows(result, "intake.failed_read")] == [
        ("hub", "read1", "blue")]
    assert [(r["read_id"], r["n"]) for r in _rows(result, "intake.failed_read_photo")] == [("read1", 0)]
    assert [r.reason for r in result.refused] == ["failed reads the web unit keeps are not carried over: 1",
                                                  intake.BAD_PHOTO]


def test_pending_read_and_history_record(source):
    history = source.state / "intake-history"
    pending, record = history / "pending" / "read1", history / RECORD
    pending.mkdir(parents=True)
    record.mkdir()
    statexml.write(pending / "read.json", {"items": [], "hint": "h"}, mode=0o600, old_format={})
    statexml.write(record / "record.json", {"id": RECORD, "version": 2, "save": "s1"}, mode=0o600)
    _put(pending / "photo1.jpg", JPEG)
    _put(record / "photo1.jpg", JPEG)
    _put(record / "made", str(float(WHEN)).encode())
    (history / "ffffffffffff").mkdir()
    result = _run("S14", source)
    row, = _rows(result, "intake.pending_read")
    assert row["body"] == {"items": [], "hint": "h"} and len(_rows(result, "intake.pending_read_photo")) == 1
    result = _run("S15", source)
    row, = _rows(result, "intake.history_record")
    assert (row["save_key"], row["version"], row["body"]["version"]) == ("s1", 2, 2)
    assert row["published_at"] == datetime.fromtimestamp(WHEN, timezone.utc)
    assert len(_rows(result, "intake.history_photo")) == 1
    assert [r.reason for r in result.refused] == [intake.NO_NOTE]


def test_printer_files(source):
    folder = source.state / "printers" / PRINTER
    folder.mkdir(parents=True)
    statexml.write(folder / "slotmap.json", {"slots": {"B": 1, "A": 0}, "updated": 5.0}, mode=0o600)
    statexml.write(folder / "mapping.json", {"state": "done", "job_id": "j1"}, mode=0o600)
    _put(folder / "manual-map-offered", b"no\n")
    snapshot.save(PRINTER, "slottest", [{"label": "A1", "ams_id": 0, "tray_id": 0, "setting": {}}])
    klipper_manual.save_map(PRINTER, {"T0": {"printer": "T1", "by": "user", "at": "2026-01-02"}})
    detect.save(detect.Detected("generic", "single", False, "bench", ["why"]), folder / "detected.xml")
    row, = _rows(_run("M03", source), "printer.slot_map")
    assert row["doc"]["slot_order"] == ["B", "A"] and row["updated"] == 5.0
    assert _rows(_run("M04", source), "printer.manual_map_offer") == [{"serial": PRINTER, "share": False}]
    row, = _rows(_run("M05", source), "printer.mapping_status")
    assert row["doc"]["job_id"] == "j1" and row["doc"]["saved_at"] > 0
    row, = _rows(_run("M08", source), "printer.slot_snapshot")
    assert (row["kind"], row["corrupt"], row["doc"]["slots"][0]["label"]) == ("slottest", False, "A1")
    row, = _rows(_run("M26", source), "printer.klipper_detection")
    assert (row["model_key"], row["reasons"]) == ("generic", ["why"])
    row, = _rows(_run("M27", source), "printer.klipper_slot_map")
    assert row["entries"] == {"T0": {"printer": "T1", "by": "user", "at": "2026-01-02"}}


def test_damaged_snapshot_and_rename_intent_keep_blocking(source):
    _put(source.state / "printers" / PRINTER / "slottest-snapshot.xml", b"<broken")
    _put(source.state / "printer-slot-rename.json", b"{broken")
    result = _run("M08", source)
    row, = _rows(result, "printer.slot_snapshot")
    assert row["corrupt"] is True and row["doc"] is None and [r.reason for r in result.refused] == [intake.CORRUPT]
    result = _run("M07", source)
    row, = _rows(result, "printer.slot_rename_intent")
    assert row["unreadable"] is True and [r.reason for r in result.refused] == [intake.CORRUPT]


def test_documents(source):
    assert firstrun.install_first(["name"])
    _put(source.state / "languages.xml", b'<language_state version="1" hub="de" removed="fr,en"/>')
    _put(source.state / "voice.xml", b'<voice version="1" speed="120" volume="loud"/>')
    row, = _rows(_run("M12", source), "ops.hub_document")
    assert row["doc"]["answered"] == ["name"] and row["unreadable"] is False
    row, = _rows(_run("M16", source), "ops.hub_document")
    assert row["doc"] == {"hub": "de", "removed": ["fr"]}
    result = _run("M22", source)
    row, = _rows(result, "ops.hub_document")
    assert row["doc"] == {"speed": 120} and len(result.refused) == 1
    _put(source.state / "voice.xml", b"<broken")
    row, = _rows(_run("M22", source), "ops.hub_document")
    assert row["unreadable"] is True and row["doc"] is None


def test_secrets(source):
    pem = "-----BEGIN PRIVATE KEY-----\nbWFkZS11cA==\n-----END PRIVATE KEY-----\n"
    _put(source.web / "vapid.pem", pem.encode())
    for name in ("anthropic_key", "local_intake_token", "github_token"):
        _put(source.etc / name, f"{SECRET}\n".encode())
    for code, value in (("O17", pem), ("S08", SECRET), ("S09", SECRET), ("S26", SECRET)):
        assert _rows(_run(code, source), "ops.sealed_secret") == [{"store": code, "key": "", "secret": value}]
    _put(source.web / "vapid.pem", SECRET.encode())
    result = _run("O17", source)
    assert result.rows == [] and [r.reason for r in result.refused] == [intake.BAD_SECRET]


def test_connector_sign_ins(source):
    data = {"clients": {"c1": {"client_id": "c1", "client_secret": SECRET}},
            "access": {DIGEST: {"client_id": "c1", "expires_at": WHEN}}, "codes": {}, "refresh": {}, "used": {},
            "sessions": {}}
    statexml.write(source.web / "oauth.json", data, mode=0o600, state_owned=False)
    result = _run("C29", source)
    assert _rows(result, "devices.connector_client") == [{"client_id": "c1", "metadata": {"client_id": "c1"}}]
    assert _rows(result, "ops.sealed_secret") == [{"store": "C29", "key": "c1", "secret": SECRET}]
    row, = _rows(result, "devices.connector_token")
    assert (row["kind"], row["expires_at"]) == ("access", datetime.fromtimestamp(WHEN, timezone.utc))
    assert [r.reason for r in result.refused] == ["a section the program does not keep"]
    _put(source.web / "oauth.xml", b"<broken")
    assert _run("C29", source).rows == []


def test_a_save_that_is_not_finished_stops_the_conversion_and_a_finished_one_is_an_intent(tmp_path):
    from spoolwarden.inventory import save_records

    source = core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory")
    folder = source.state / save_records.FOLDER
    folder.mkdir(parents=True)
    key = save_records.key_of("station:one", "s1")
    rec = {"version": 1, "key": key, "save": "0" * 64, "authority": "a", "digest": "1" * 64,
           "at": "2026-01-01T00:00:00+00:00", "stamp": 1767225600, "phase": "closed", "outcome": "done", "refusal": "",
           "uid": "04AABBCC", "keep_sealed": False, "tag": "linked", "placed": [], "exact": {}, "filaments": {},
           "total": 1, "rows": [{"number": 0, "id": 7, "registered": "r"}], "events": [], "result": {},
           "lined": False, "history": None, "recorded": "done", "actor": {}, "batch": "b", "audited": False,
           "looks": 0, "why": ""}
    (folder / f"{key}.xml").write_bytes(save_records.render(rec))
    adapter = next(a for a in intake.ADAPTERS if a.codes == ("I30",))
    result = core.run(adapter, source)
    assert [(row.key, row.values["spool_id"]) for row in result.rows] == [(("import", key), 7)]
    (folder / f"{key}.xml").write_bytes(save_records.render({**rec, "phase": "planned"}))
    result = core.run(adapter, source)
    assert result.rows == [] and [r.stops for r in result.refused] == [True]
    (folder / f"{key}.xml").write_bytes(b"<damaged")
    result = core.run(adapter, source)
    assert result.rows == [] and [r.stops for r in result.refused] == [True]
    (folder / f"{key}.xml").write_bytes(save_records.render({**rec, "tag": "none"}))
    row, = core.run(adapter, source).rows     # it links no tag: carried as ended, no spool number, its repeat answered
    assert (row.values["spool_id"], row.values["pending_uid"], row.values["link_state"]) == (0, "", "conflict")
