"""T06-1: the import adapters of the event store and the inventory side stores. Sources are written by the file-side
code where it runs without a service; no database."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import datetime, timezone

import pytest

from spoolwarden import inventory_api_clients, shopping_list, storage, usage_cost
from spoolwarden.events.sqlite_backend import EventStore
from spoolwarden.import_adapters import core, events
from spoolwarden.inventory import advice, recalls

BY_CODE = {adapter.codes[0]: adapter for adapter in events.ADAPTERS}  # each adapter under its first code
WHEN = datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)  # the time of the events written here
PRINTER = {"type": "printer", "id": "p1", "name": "Left"}  # the subject of the printer events
EVIDENCE = "a" * 64  # a finding digest
PRODUCT = {"id": 1, "material": "PLA", "name": "Basic", "vendor": {"id": 2, "name": "Maker"}}  # a catalogue product


@pytest.fixture
def source(tmp_path, monkeypatch) -> core.Source:
    for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web"), ("BACKUPS", "backups")):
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
    first, second = core.run(BY_CODE[code], source), core.run(BY_CODE[code], source)
    assert first.digest == second.digest and first.refused == second.refused
    assert _tree(source) == before
    return first


def _rows(result: core.Result, table: str) -> list[dict]:
    return [row.values for row in result.rows if row.table == table]


def _reasons(result: core.Result) -> list[str]:
    return [item.reason for item in result.refused]


def _log(source: core.Source) -> EventStore:
    """Three events: a raised condition, a chained security event, and another raised condition."""
    store = EventStore(source.state / "events")
    store.write("printer.offline", PRINTER, "hub", now=WHEN)
    store.write("auth.denied", "hub", "hub", {"path": "/x"}, now=WHEN)
    store.write("printer.offline", {"type": "printer", "id": "p2"}, "hub", now=WHEN)
    return store


def test_events_keep_their_ids_and_hashes(source):
    _log(source)
    result = _run("O01", source)
    rows = _rows(result, "audit.event")
    assert [r["id"] for r in rows] == [1, 2, 3] and not result.refused
    assert [r["security"] for r in rows] == [False, True, False]
    assert len(rows[1]["hash"]) == 32 and rows[0]["hash"] is None and rows[0]["at"] == WHEN
    head = _rows(_run("O02", source), "audit.chain_head")[0]
    assert (head["last_id"], head["chain_id"], head["chain_hash"]) == (3, 2, rows[1]["hash"])
    assert [r["event_id"] for r in _rows(_run("O03", source), "audit.condition")] == [1, 3]


def test_a_changed_event_changes_the_digest(source):
    _log(source)
    before = _run("O01", source).digest
    month = source.state / "events" / "2026-03.xml"
    month.write_bytes(month.read_bytes().replace(b'subject-name="Left"', b'subject-name="Gone"'))
    assert _run("O01", source).digest != before


def test_torn_tampered_and_repeated_events_are_refused(source):
    _log(source)
    month = source.state / "events" / "2026-03.xml"
    data = month.read_bytes().replace(b">/x<", b">/y<")
    first = data[data.index(b"<event "):data.index(b"</event>") + 9]
    month.write_bytes(data + first + b'<event id="9"')
    result = _run("O01", source)
    assert [r["id"] for r in _rows(result, "audit.event")] == [1, 3]
    assert sorted(_reasons(result)) == ["a second record with this key", "a torn event element",
                                        "the event fails its hash-chain check"]


def test_a_stale_conditions_file_is_replayed(source):
    store = _log(source)
    saved = (source.state / "events" / "conditions.xml").read_bytes()
    store.write("printer.online", PRINTER, "hub", now=WHEN)
    (source.state / "events" / "conditions.xml").write_bytes(saved)
    (source.state / "events" / "conditions-stale").write_bytes(b"4\n")
    assert [r["event_id"] for r in _rows(_run("O03", source), "audit.condition")] == [3]


def test_notes_become_chain_starts_and_siem_targets(source):
    store = _log(source)
    start = ET.Element("chain-start", version="1")
    ET.SubElement(start, "kind", name="auth.denied", **{"from": "2"})
    store.write_note("chain-start.xml", start)
    store.write_note("siem-cursor.xml", ET.Element("siem-cursor", {"version": "1", "last": "2", "anchored": "2"}))
    store.write_note("other.xml", ET.Element("other"))
    result = _run("O04b", source)
    assert _rows(result, "audit.chain_start") == [{"kind": "auth.denied", "from_id": 2}]
    assert [(r["target"], r["last_id"], r["anchored_id"], r["anchor_event_id"])
            for r in _rows(result, "audit.siem_target")] == [("syslog", 2, 2, None), ("webhook", 2, 2, None)]
    assert [item.place for item in result.refused] == ["other.xml"]


def test_the_client_list(source):
    listed = inventory_api_clients.add(inventory_api_clients.EMPTY, "192.168.1.40", "Home")
    inventory_api_clients.save(listed, source.etc / inventory_api_clients.FILE_NAME)
    assert _rows(_run("I06", source), "ops.api_client_list")[0]["clients"] == [
        {"address": "192.168.1.40", "name": "Home", "role": "read"}]
    (source.etc / inventory_api_clients.FILE_NAME).write_bytes(b"<clients>")
    broken = _run("I06", source)
    assert not broken.rows and _reasons(broken) == ["not a valid client list"]


def test_the_storage_list(source):
    text = storage.to_xml(storage.Storage([
        storage.Location("Shelf", id="loc-1", overflow=True, default_overflow=True),
        storage.Location("Sealed", id="loc-2", sealed=True),
    ], 3))
    (source.state / "storage.xml").write_text(text, encoding="utf-8", newline="")
    assert _rows(_run("I08", source), "ops.storage_layout")[0]["document"] == {"xml": text}
    (source.state / "storage.xml").write_bytes(b"<storage>")
    broken = _run("I08", source)
    assert not broken.rows and _reasons(broken) == ["not a readable storage list"]


def test_the_follow_queue_keeps_the_claimed_batch_first(source):
    backups = source.etc.parent / "backups"
    (backups / "klipper-follow-queue.work").write_bytes(b"add p1\nremove p2\n")
    (backups / "klipper-follow-queue").write_bytes(b"add p3\nbroken\n")
    result = _run("I18", source)
    assert [(r["id"], r["printer_id"], r["batch_id"]) for r in _rows(result, "ops.follow_queue")] == [
        (1, "p1", 2), (2, "p2", 2), (3, "p3", None)]
    assert _reasons(result) == ["not a queued change"]


def test_equivalence_and_recalls(source):
    advice.revise("inv", {1: PRODUCT, 3: {**PRODUCT, "id": 3}}, {
        "name": "Same", "ids": [1, 3], "revision": 0, "hardened": False, "color_delta": 5, "nozzle_min_mm": 0.4})
    recalls.update("inv", {1: PRODUCT}, {"revision": 0, "filament_id": 1, "scope": "product", "date": "2026-03-04",
                                         "source": "Notice"})
    assert _rows(_run("M13", source), "ops.equivalence_policy")[0]["revision"] == 1
    assert len(_rows(_run("M14", source), "ops.recall_list")[0]["document"]["rules"]) == 1


def test_shopping_and_currency(source):
    shopping_list.save("inv", PRODUCT, {"unit": "spools", "target": 2})
    usage_cost.inventory_currency("inv", "EUR")
    assert _rows(_run("M20", source), "ops.shopping_policy")[0]["revision"] == 1
    assert _rows(_run("M21", source), "ops.price_currency") == [
        {"authority_sha256": hashlib.sha256(b"inv").hexdigest(), "currency": "EUR"}]
    (source.state / "shopping-list.json").write_text(json.dumps({"inv": {"1": {"unit": "kg"}}}), encoding="utf-8")
    assert _reasons(_run("M20", source)) == ["not a shopping policy"]


def test_health_acknowledgements_and_preferences(source):
    with closing(sqlite3.connect(source.state / "inventory-health.sqlite3")) as db, db:
        db.execute("CREATE TABLE acknowledged (authority TEXT, evidence TEXT, PRIMARY KEY(authority, evidence))")
        db.executemany("INSERT INTO acknowledged VALUES (?, ?)", [("inv", EVIDENCE), ("inv", "short")])
    with closing(sqlite3.connect(source.state / "inventory-preferences.sqlite3")) as db, db:
        db.execute("CREATE TABLE preferences (scope TEXT, authority TEXT, data TEXT, PRIMARY KEY(scope,authority))")
        db.execute("INSERT INTO preferences VALUES (?, ?, ?)", ("who", "inv", '{"favorites": [1], "searches": {}}'))
    health = _run("M15", source)
    assert _rows(health, "ops.health_acknowledged") == [{"authority": "inv", "evidence": EVIDENCE}]
    assert _reasons(health) == ["not an acknowledged finding"]
    assert _rows(_run("M19", source), "ops.inventory_preference")[0]["data"]["favorites"] == [1]


def test_the_drill_result(source):
    (source.etc / "enterprise").mkdir()
    (source.etc / "enterprise" / "last-drill.xml").write_bytes(
        b'<enterprise-drill version="1" ok="false" at="2026-03-04T05:06:07.000000Z" duration_s="1.500" '
        b'failures_in_a_row="2" reason="stopped"><removed-by-never-wider><table name="a.b" count="3" />'
        b'</removed-by-never-wider></enterprise-drill>')
    row = _rows(_run("E13a", source), "ops.drill_result")[0]
    assert (row["ok"], row["failures_in_a_row"], row["removed_by_never_wider"]) == (False, 2, {"a.b": 3})


def test_absent_sources_yield_nothing(source):
    for adapter in events.ADAPTERS:
        result = core.run(adapter, source)
        assert not result.rows and not result.refused, adapter.codes


def test_long_party_texts_are_shortened_and_the_chain_stays(source):
    store = EventStore(source.state / "events")
    store.write("auth.denied", {"type": "printer", "id": "i" * 1001, "name": "n" * 1001}, "hub", now=WHEN)
    store.write("auth.denied", "hub", "hub", now=WHEN)
    result = _run("O01", source)
    first, second = _rows(result, "audit.event")
    assert not result.refused and second["prev_hash"] == first["hash"]
    assert first["subject_id"] == "i" * 997 + "..." and first["subject_name"] == "n" * 997 + "..."


def test_a_chain_start_without_a_high_water_mark_is_reported(source):
    store = EventStore(source.state / "events")
    for day in (WHEN, WHEN.replace(month=4)):
        store.write("auth.denied", "hub", "hub", now=day)
    (source.state / "events" / "2026-03.xml").unlink()
    (source.state / "events" / "high-water").unlink(missing_ok=True)
    result = _run("O02", source)
    assert [(item.code, item.place) for item in result.refused] == [("O02", "events id 2")]
    assert _rows(result, "audit.chain_head")[0]["pruned_below"] == 0
    (source.state / "events" / "high-water").write_bytes(b"1\n")
    assert not _run("O02", source).refused
