"""T06-1: the import adapters of the device stores. Sources are written by the file-side code; no database."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from spoolwarden import library, reader_config, reader_tokens, station_client
from spoolwarden.bridge import registry
from spoolwarden.import_adapters import core, devices
from spoolwarden.profiles import statexml

ADAPTER = {adapter.codes[0]: adapter for adapter in devices.ADAPTERS}  # first store code: its adapter
HUB_ID = "0123456789abcdef" * 2  # a made-up pairing id
DIGEST = "a" * 64  # a made-up token digest
ACCOUNT = "b" * 64  # a made-up account hash
SECRET = "made-up-secret-value"  # must appear in no refused record
LINE = {"line_id": "example-pla", "vendor": "Example", "product": "Basic", "material": "PLA", "bambu_parent": None,
        "parent_source": "none", "filament_id": "P0123abc", "created": "2026-01-02", "filaments": [2, 1],
        "orca_parent": None, "orca_parent_source": "none"}  # one valid material line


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
    return first


def _rows(result: core.Result, table: str) -> list[dict]:
    return [row.values for row in result.rows if row.table == table]


def _list_file(path: Path, items: list) -> None:
    statexml.write_list(path, items, 0o600, state_owned=True)


def test_every_adapter_yields_nothing_without_a_source(source):
    for adapter in devices.ADAPTERS:
        result = _run(adapter.codes[0], source)
        assert result.rows == [] and result.refused == []


def test_every_code_is_covered():
    codes = sorted(code for adapter in devices.ADAPTERS for code in adapter.codes)
    assert codes == ["C01", "C03", "C05", "C06", "C07", "C08", "C11", "C12", "C13", "C14", "C15", "C16", "C17", "C18",
                     "C19", "C21", "C36", "S04"]


def test_hub_id(source):
    statexml.write(source.state / "pairing_hub_id.xml", {"id": HUB_ID}, 0o600, tag="hub", state_owned=True)
    result = _run("C12", source)
    assert _rows(result, "devices.hub") == [{"singleton": True, "hub_id": HUB_ID}] and result.refused == []


def test_devices_and_a_planted_change(source):
    path = source.state / "devices.json"
    device = {"id": "d1", "name": "bench", "hash": DIGEST, "paired": 1000.0, "claimed": 1001.0, "kind": "phone"}
    _list_file(path, [device, {**device, "id": "d2"}, {**device, "id": "d3", "hash": "c" * 64, "name": 5}])
    result = _run("C13", source)
    row, = _rows(result, "devices.paired_device")
    assert (row["device_id"], row["token_hash"], row["scope"], row["body"]) == ("d1", DIGEST, None, {"kind": "phone"})
    assert row["paired_at"] == datetime.fromtimestamp(1000, timezone.utc) and row["expires_at"] is None
    assert [r.reason for r in result.refused] == [devices.TWICE, devices.BAD_RECORD]
    _list_file(path, [{**device, "name": "other"}])
    assert _run("C13", source).digest != result.digest


def test_an_older_json_form_changed_afterwards_wins(source):
    path = source.state / "pc-sync-bindings.json"
    _list_file(path, [{"session": DIGEST, "device": "d1", "at": 1000.0}])
    path.write_text(json.dumps([{"session": DIGEST, "device": None, "at": 2000.0}]), encoding="utf-8")
    row, = _rows(_run("C16", source), "devices.pc_sync_binding")
    assert row["device_id"] is None and row["verified_at"].timestamp() == 2000.0


def test_pairing_codes_are_refused_without_their_values(source):
    _list_file(source.state / "pending.json", [{"code": "123456", "device": "d1", "expires": 1000.0, "attempts": 0}])
    _list_file(source.state / "spent.json", [{"hash": DIGEST, "at": 1000.0}])
    result = _run("C14", source)
    assert result.rows == [] and [r.reason for r in result.refused] == [devices.PAIRING_CODE] * 2
    assert "123456" not in str(result.refused) and DIGEST not in str(result.refused)


def test_station_requests(source):
    request = {"id": "0123456789ab", "request_id": DIGEST, "state": "approved", "expires": 1000.0,
               "secret": SECRET, "token": SECRET + "-token", "name": "bench"}
    revoke = {"id": "0123456789ab", "request_id": DIGEST, "state": "revoke_pending", "expires": 0, "device_id": "d1"}
    _list_file(source.state / "station-requests.json", [request, revoke, {**request, "state": "pending"}])
    result = _run("C15", source)
    rows = _rows(result, "devices.station_request")
    assert [(r["row_id"], r["state"]) for r in rows] == [(1, "approved"), (2, "revoke_pending")]
    assert "secret" not in rows[0]["body"] and "token" not in rows[0]["body"]
    assert [(r["store"], r["key"], r["secret"]) for r in _rows(result, "ops.sealed_secret")] == [
        ("C15", "1:secret", SECRET), ("C15", "1:token", SECRET + "-token")]
    assert [r.reason for r in result.refused] == [devices.TWICE] and SECRET not in str(result.refused)


def test_reader_tokens_and_what_readers_reported(source):
    web = source.state / "web"
    web.mkdir()
    token = {"id": "r1", "name": "bench", "sha256": DIGEST, "created": "2026-01-02T03:04:05+00:00"}
    (web / "reader_tokens").write_bytes(reader_tokens.render_tokens([token], 4))
    seen = {tid: {"build": 7, "last_seen": "2026-01-02T03:04:05+00:00"} for tid in ("r1", "r2")}
    (source.state / "reader-seen").write_bytes(reader_tokens.SeenStore._render(seen))
    result = _run("C17", source)
    assert _rows(result, "devices.reader_token") == [
        {"token_id": "r1", "name": "bench", "token_sha256": DIGEST, "created_at": token["created"]}]
    assert _rows(result, "devices.reader_token_counter") == [{"singleton": True, "next_id": 4}]
    assert [r["token_id"] for r in _rows(result, "devices.reader_seen")] == ["r1"]
    assert [r.code for r in result.refused] == ["C18"]


def test_reader_config(source):
    reader_config._write_all(source.state / "reader-config.xml", {
        "r1": {"config_version": 3, "ota_now": True, "reboot_now": False, "values": {"buzzer_enabled": False}}})
    result = _run("C19", source)
    assert _rows(result, "devices.reader_config") == [
        {"token_id": "r1", "config_version": 3, "ota_now": True, "reboot_now": False,
         "settings": {"buzzer_enabled": False}}]
    assert result.refused == []


def test_endpoint_pins(source):
    station_client.pin_set("tag", "192.0.2.10", "AB" * 32)
    result = _run("C21", source)
    assert _rows(result, "devices.endpoint_pin") == [{"kind": "tag", "key": "192.0.2.10", "fingerprint": "ab" * 32}]


def test_overview_layouts(source):
    with closing(sqlite3.connect(source.state / "overview-layout.sqlite3")) as db, db:
        db.execute("CREATE TABLE layouts (account TEXT PRIMARY KEY, widgets TEXT NOT NULL)")
        db.execute("INSERT INTO layouts VALUES (?, ?)", (ACCOUNT, json.dumps([{"id": "low", "visible": False}])))
        db.execute("INSERT INTO layouts VALUES (?, ?)", ("browser", "[]"))
        db.execute("INSERT INTO layouts VALUES (?, ?)", ("c" * 64, "not json"))
    result = _run("C36", source)
    row, = _rows(result, "devices.overview_layout")
    assert row["account_hash"] == ACCOUNT and row["widgets"][0] == {"id": "low", "visible": False}
    assert len(row["widgets"]) == len(devices.WIDGETS) and len(result.refused) == 2


def test_the_widget_list_is_the_programs():
    pytest.importorskip("starlette")
    from spoolwarden.setup_console import overview_layout
    assert devices.WIDGETS == overview_layout.WIDGETS


def test_printers_and_their_sealed_keys(source):
    printers = {"SERIAL1": registry.Printer(serial="SERIAL1", name="bench", ip="192.0.2.20", access_code=SECRET),
                "klip1": registry.Printer(serial="klip1", family="klipper", host="192.0.2.21", api_key=SECRET)}
    mirror = registry._to_json(printers)
    (source.state / "printers.json").write_bytes(mirror)
    (source.state / "printers.xml").write_bytes(registry._to_xml(printers, registry._sha(mirror)))
    result = _run("S04", source)
    assert [(r["printer_id"], r["family"]) for r in _rows(result, "printer.registry")] == [
        ("SERIAL1", "bambu"), ("klip1", "klipper")]
    assert SECRET not in json.dumps(_rows(result, "printer.registry"))
    assert [r["key"] for r in _rows(result, "ops.sealed_secret")] == ["SERIAL1:access_code", "klip1:api_key"]
    assert result.refused == []


def test_lines_keep_the_rows_the_program_cannot_read(source):
    folder = source.state / "profiles"
    folder.mkdir()
    statexml.write(folder / "lines.json", {"version": 2, "lines": [LINE, {"line_id": "broken"}]})
    result = _run("C01", source)
    row, = _rows(result, "profiles.line")
    assert row["line_id"] == "example-pla" and row["body"]["filaments"] == [1, 2]
    raw, = _rows(result, "profiles.line_invalid")
    assert raw["seq"] == 0 and json.loads(raw["raw"]) == {"line_id": "broken"}


def test_state_documents_and_flags(source):
    folder = source.state / "profiles"
    folder.mkdir()
    statexml.write(folder / "installed.json", {"build": "20260102-030405"})
    (folder / "current.json").write_text("not json", encoding="utf-8")
    (folder / "restore-deleted").write_bytes(b"1\n")
    (folder / "rebuild-request").write_bytes(b"")
    os.utime(folder / "rebuild-request", (1000, 1000))
    result = _run("C03", source)
    bodies = {r["name"]: r["body"] for r in _rows(result, "profiles.document")}
    assert bodies["installed"] == {"build": "20260102-030405"} and bodies["rebuild_request"] == {"at": 1000.0}
    assert set(bodies) == {"installed", "rebuild_request", "restore_deleted"}
    assert [(r.code, r.place) for r in result.refused] == [("C05", "current.json")]


def test_the_owners_library_entries(source):
    entry = library.build_entry({"brand": "Example", "name": "Basic", "material": "PLA", "nozzle_min": 200,
                                           "nozzle_max": 220, "bed_min": 50, "bed_max": 60})
    vendor, product, entry_id = "example", "basic", "example--basic"  # the slugs of the names above
    folder = source.state / "library-local" / vendor
    folder.mkdir(parents=True)
    statexml.write(folder / f"{product}.json", entry, tag="entry")
    (folder / "bad.json").write_text("{}", encoding="utf-8")
    result = _run("C11", source)
    assert _rows(result, "profiles.library_local_entry") == [{"entry_id": entry_id, "body": entry}]
    assert [r.reason for r in result.refused] == ["not a valid library entry"]


@pytest.mark.parametrize("code, name", [
    ("C12", "pairing_hub_id.xml"), ("C13", "devices.xml"), ("C17", "web/reader_tokens"), ("C19", "reader-config.xml"),
    ("C21", "pins.xml"), ("C36", "overview-layout.sqlite3"), ("S04", "printers.xml"), ("C01", "profiles/lines.xml"),
])
def test_a_damaged_file_is_refused(source, code, name):
    path = source.state / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"<damaged")
    result = _run(code, source)
    assert result.rows == [] and [r.code for r in result.refused] == [code]


def test_a_torn_xml_form_gives_way_to_the_good_json_form(source):
    folder = source.state / "profiles"
    folder.mkdir()
    (folder / "lines.xml").write_bytes(b"<damaged")
    (folder / "lines.json").write_text('{"version": 1, "lines": []}', encoding="utf-8")
    result = _run("C01", source)
    assert [(r.place, r.reason) for r in result.refused] == [("lines.xml", core.TORN)]
