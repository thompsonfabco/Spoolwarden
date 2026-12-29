"""T03-9: the import adapters of the inventory stores read the program's own files and change none of them."""
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest

from spoolwarden import inventory_database, inventory_meta, inventory_migration
from spoolwarden.bridge import settlement, usage
from spoolwarden.bridge.klipper import usage as klipper_usage
from spoolwarden.import_adapters import core
from spoolwarden.inventory import import_rows, observations
from spoolwarden.inventory.sqlite_repository import SqliteObservations
from spoolwarden.profiles import statexml

SERIAL = "00M00A000000001"                                              # the Bambu printer of the fixtures
BOOKED, TAKEN_IN, PLANNED, PENDING = ("a" * 32, "b" * 32, "c" * 32, "d" * 32)   # its entry ids
PRINT = "e" * 32                                                        # the print of the settlement plan
ADAPTER = {adapter.codes[0]: adapter for adapter in import_rows.ADAPTERS}       # by first store code


@pytest.fixture
def source(tmp_path, monkeypatch):
    found = core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "var" / "inventory")
    for folder in (found.etc, found.state, found.web, found.inventory):
        folder.mkdir(parents=True)
    monkeypatch.setenv("SPOOLWARDEN_STATE", str(found.state))    # where the file-side writers write
    return found


def _files(source):
    root = source.state.parent      # every source folder is under it
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _run(code, source):
    """The result of one adapter, after checking that a second run agrees and that nothing on disk changed."""
    before = _files(source)
    first, second = core.run(ADAPTER[code], source), core.run(ADAPTER[code], source)
    assert first.digest == second.digest and first.refused == second.refused
    assert _files(source) == before
    return first


def _by_key(result):
    return {(row.table, row.key): row.values for row in result.rows}


def _reasons(result):
    return sorted((refused.code, refused.place, refused.reason) for refused in result.refused)


def _sql(path, statement, values=()):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(statement, values)


def test_absent_sources_yield_nothing(source):
    for adapter in import_rows.ADAPTERS:
        result = core.run(adapter, source)
        assert not result.rows and not result.refused
    assert import_rows.sequences(source) == {}


def test_codes_and_order():
    assert [a.codes[0] for a in import_rows.ADAPTERS] == ["I01", "I02", "I03", "I05", "I16", "I22"]
    assert ADAPTER["I01"].tables == ("inventory.vendor", "inventory.filament", "inventory.spool")


def test_records_keep_ids_text_and_sequences(source):
    path = source.inventory / "inventory.db"
    inventory_database.create_empty(path)
    with closing(sqlite3.connect(path)) as db:
        inventory_database.import_inventory(
            db, vendors=[{"id": 3, "name": "Acme"}],
            filaments=[{"id": 4, "name": "PLA", "vendor": {"id": 3, "name": "Acme"}}],
            spools=[{"id": 5, "filament": {"id": 4}, "used_weight": 1.5},
                    {"id": 9, "filament": {"id": 4}, "used_weight": 0}])
    with closing(sqlite3.connect(path)) as db:
        stored = db.execute("SELECT payload FROM spool WHERE id=5").fetchone()[0]
    _sql(path, "DELETE FROM spool WHERE id=9")

    result = _run("I01", source)
    rows = _by_key(result)
    assert not result.refused
    assert [row.table for row in result.rows] == ["inventory.vendor", "inventory.filament", "inventory.spool"]
    assert rows["inventory.spool", (5,)] == {"id": 5, "filament_id": 4, "payload": stored}
    assert rows["inventory.filament", (4,)]["vendor_id"] == 3
    assert import_rows.sequences(source) == {"inventory.filament": 4, "inventory.spool": 9, "inventory.vendor": 3}

    _sql(path, "UPDATE spool SET payload=? WHERE id=5", (stored.replace("1.5", "2.5"),))     # a planted change
    assert _run("I01", source).digest != result.digest


def test_records_that_cannot_be_kept_are_refused(source):
    path = source.inventory / "inventory.db"
    inventory_database.create_empty(path)
    _sql(path, "INSERT INTO vendor VALUES (1, ?)", ('{"name": "bad\\u0000"}',))
    _sql(path, "INSERT INTO filament VALUES (1, 1, ?)", ('{"name": "PLA"}',))
    _sql(path, "INSERT INTO filament VALUES (2, NULL, ?)", ('{"name": "PETG"}',))
    _sql(path, "INSERT INTO spool VALUES (1, 2, ?)", ('{"_sw_save": {"save": "s", "number": 1}}',))
    _sql(path, "INSERT INTO spool VALUES (2, 2, ?)", ('{"_sw_save": {"save": "s", "number": 1}}',))
    _sql(path, "INSERT INTO spool VALUES (3, 2, ?)", ("not json",))

    result = _run("I01", source)
    assert sorted(_by_key(result)) == [("inventory.filament", (2,)), ("inventory.spool", (1,))]
    assert [place for _, place, _ in _reasons(result)] == [
        "inventory.db filament 1", "inventory.db spool 2", "inventory.db spool 3", "inventory.db vendor 1"]


def test_damaged_database_is_refused(source):
    (source.inventory / "inventory.db").write_bytes(b"not a database" * 100)
    result = _run("I01", source)
    assert not result.rows and [r.code for r in result.refused] == ["I01"]


def test_meta_fields_and_settings(source):
    path = source.inventory / "inventory-meta.db"
    inventory_meta.create(path)
    with closing(inventory_meta.open_meta(path, write=True)) as db:
        inventory_meta.set_currency(db, "EUR")

    result = _run("I02", source)
    rows = _by_key(result)
    assert not result.refused
    assert rows["inventory.setting", ("currency",)] == {"key": "currency", "value": '"EUR"'}
    assert rows["inventory.field", ("spool", "nfc_id")]["field_type"] == "text"
    assert not any(row.table == "inventory.meta" for row in result.rows)

    _sql(path, "UPDATE setting SET value=? WHERE key='currency'", ('"USD"',))
    assert _run("I02", source).digest != result.digest


def test_observations_in_the_order_they_were_added(source):
    with closing(observations._db()) as db:
        repo = SqliteObservations(db)
        with repo.transaction():
            repo.add_tare(("data", 1, "2026-01-01T00:00:00Z", "v", "line", "card", "1", 240.0, 2.0))
            repo.add_rating("data", "product", "z-first", '{"quality": 5}')
            repo.add_rating("data", "product", "a-second", '{"quality": 4}')
    path = source.state / "inventory-observations.sqlite3"
    _sql(path, "INSERT INTO tare_v1 (authority, spool) VALUES ('data', 2)")

    result = _run("I03", source)
    assert [row.key for row in result.rows if row.table == "inventory.rating_v1"] == [
        ("data", "z-first"), ("data", "a-second")]
    assert _by_key(result)["inventory.tare_v1", ("data", 1, "2026-01-01T00:00:00Z")]["grams"] == 240.0
    assert [(r.code, r.place) for r in result.refused] == [("I03", "inventory-observations.sqlite3 tare_v1 record 2")]

    _sql(path, "UPDATE tare_v1 SET grams=241 WHERE spool=1")
    assert _run("I03", source).digest != result.digest


def _report(vendors):
    return inventory_migration.ImportReport(
        kind="file", finished="2026-03-04T10:00:00Z",
        identity=inventory_migration.SourceIdentity("file", None, "0.22.1", None, "0" * 64),
        counts=inventory_migration.Counts(vendors, 2, 3), fields=inventory_meta.FieldMerge((), (), ()),
        settings=inventory_meta.SettingsResult(("currency",), ()), difference=None,
        anomalies=inventory_migration.Anomalies())


def test_final_report_and_staging_folders(source):
    final = source.state / "inventory-import-report.xml"
    final.write_bytes(_report(1).to_xml())
    for name, vendors, moved in ((".native-import-copy", 1, True), (".native-import-half", 7, False)):
        folder = source.inventory.parent / name
        folder.mkdir()
        (folder / "report.pending.xml").write_bytes(_report(vendors).to_xml())
        if not moved:
            (folder / "inventory.db").write_bytes(b"")

    result = _run("I16", source)
    (row,) = result.rows
    assert row.table == "inventory.import_report" and "id" not in row.values
    assert row.values["finished"] == datetime(2026, 3, 4, 10, tzinfo=timezone.utc)
    assert (row.values["source_kind"], row.values["source_version"], row.values["vendors"]) == ("file", "0.22.1", 1)
    assert [(r.code, r.place) for r in result.refused] == [
        ("I15", ".native-import-copy/report.pending.xml"), ("I15", ".native-import-half/report.pending.xml")]

    final.write_bytes(_report(2).to_xml())
    assert _run("I16", source).digest != result.digest


def _entry(key, **more):
    return {"id": key, "at": "2026-03-04T10:00:00Z", "job": "cube", "grams": 12.5, "spool_id": 1, "slot": "A1",
            "observe": False, "outcome": "finished", **more}


def _bambu(source):
    """One printer with a month file, an old log, a pending line, a settlement plan and a credit intent."""
    folder = source.state / "printers" / SERIAL
    (folder / "usage").mkdir(parents=True)
    month = folder / "usage" / "2026-03.xml"
    month.write_bytes(statexml.dumps(usage.TAG, {"entries": [_entry(BOOKED)], "undone": []}))
    old = usage._line(_entry(BOOKED))
    (folder / usage.FILE).write_bytes(
        old + usage._line(_entry(TAKEN_IN, error="deduction_uncertain"))
         + usage._line({"undo": BOOKED, "at": "2026-03-05T10:00:00Z"}) + b"torn{\n")
    taken = old
    (folder / "usage" / usage.MIGRATED).write_bytes(
        f"usage.jsonl taken in: {len(taken)} {hashlib.sha256(taken).hexdigest()}\n".encode())
    (folder / "usage" / usage.PENDING).write_bytes(
        usage._line(_entry(PENDING, spool_id=None)) + usage._line(_entry(BOOKED, grams=99.0)))
    return folder


def test_bambu_usage(source):
    folder = _bambu(source)
    (folder / "usage" / usage.PENDING).write_bytes(usage._line(_entry(PENDING, spool_id=None)))
    planned = _entry(PLANNED, print_id=PRINT)
    (folder / "usage" / f"settle-{PRINT}.json").write_text(json.dumps({
        "v": 1, "print_id": PRINT, "at": planned["at"], "job": "cube", "outcome": "finished",
        "rows": [{"id": PLANNED, "n": 0, "state": "sending", "attempt": 1, "logged": False, "published": False,
                  "used_before": 4.0, "entry": planned}]}), encoding="utf-8")

    result = _run("I22", source)
    rows = {row.key[1]: row.values for row in result.rows if row.table == "inventory.usage_entry"}
    assert sorted(rows) == [BOOKED, TAKEN_IN, PENDING]      # PLANNED is open: no ledger row until it ends
    assert (rows[BOOKED]["state"], rows[BOOKED]["month"], rows[BOOKED]["event_published"]) == (
        "confirmed", "2026-03", True)
    assert rows[BOOKED]["undone_at"] == datetime(2026, 3, 5, 10, tzinfo=timezone.utc)
    assert rows[TAKEN_IN]["state"] == "uncertain"
    (plan,) = [json.loads(row.values["body"]) for row in result.rows if row.table == "ops.hub_usage_state"]
    (open_row,) = plan["rows"]      # on its way at the conversion: it waits for the owner under the same id and attempt
    assert (open_row["id"], open_row["state"], open_row["attempt"], open_row["used_before"]) == (
        PLANNED, "uncertain", 1, 4.0)
    assert rows[PENDING]["state"] == "noted"
    assert [(r.code, r.place) for r in result.refused] == [("I23", f"printers/{SERIAL}/usage.jsonl line 4")]

    (folder / "usage" / f"credit-{BOOKED}.json").write_text(json.dumps(
        {"identity": {"spool_id": 1, "grams": 12.5}, "state": "pending"}), encoding="utf-8")
    changed = _run("I22", source)
    assert {row.key[1]: row.values for row in changed.rows}[BOOKED]["credit_state"] == "pending"
    assert changed.digest != result.digest


def test_bambu_conflicting_lines_are_all_refused(source):
    _bambu(source)      # the pending file says other grams for an entry of the month file
    result = _run("I22", source)
    assert sorted(row.key[1] for row in result.rows) == [BOOKED, PENDING]
    assert {r.code for r in result.refused} == {"I23", "I25"}
    assert any(r.reason.startswith("records of one entry id disagree") for r in result.refused)


def test_damaged_usage_files_are_refused(source):
    folder = source.state / "printers" / SERIAL / "usage"
    folder.mkdir(parents=True)
    (folder / "2026-01.xml").write_bytes(b"<usage")
    (folder / "2026-02.xml.unreadable").write_bytes(b"x")
    (folder / f"settle-{PRINT}.json").write_text(json.dumps(
        {"v": 1, "print_id": PRINT, "at": "2026-03-04T10:00:00Z", "job": "cube", "outcome": "finished"}),
        encoding="utf-8")
    result = _run("I22", source)
    assert not result.rows
    assert sorted(r.code for r in result.refused) == ["I22", "I22", "I27"]


def test_klipper_usage(source):
    folder = source.state / "printers" / "voron"
    folder.mkdir(parents=True)
    ended = datetime(2026, 4, 2, 12, tzinfo=timezone.utc).timestamp()
    entry = {"id": "k-000001", "job": "000001", "file": "cube.gcode", "status": "completed", "source": "moonraker",
             "started": ended - 60, "ended": ended, "filament_mm": 1000.0, "grams": 3.0, "spool_id": 2,
             "outcome": "finished"}
    klipper_usage._write("voron", [entry, {**entry, "id": "k-000002", "ended": None}])

    result = _run("I22", source)
    (row,) = result.rows
    assert row.key == ("voron", "k-000001")
    assert (row.values["source_kind"], row.values["month"], row.values["state"]) == ("moonraker", "2026-04", "noted")
    assert row.values["at"] is None and row.values["ended"] == datetime.fromtimestamp(ended, timezone.utc)
    assert [(r.code, r.reason) for r in result.refused] == [("I28", "an entry without its end time")]

    klipper_usage._write("voron", [{**entry, "grams": 4.0}])
    assert _run("I22", source).digest != result.digest


@pytest.mark.skipif(os.name == "nt", reason="making a link needs a privilege there")
def test_a_linked_source_is_refused(source, tmp_path):
    real = tmp_path / "elsewhere.db"
    inventory_database.create_empty(real)
    (source.inventory / "inventory.db").symlink_to(real)
    result = core.run(ADAPTER["I01"], source)
    assert not result.rows and [r.reason for r in result.refused] == ["not a regular file"]


def test_why_an_entry_is_open_and_its_earlier_reports_are_kept():
    values = import_rows._usage_values("bambu", "p1", "e1", {"why": "repeated", "earlier": ["a1", "a2"]})
    assert values["why"] == "repeated" and values["earlier"] == ["a1", "a2"]
    assert import_rows._usage_values("bambu", "p1", "e1", {})["earlier"] is None
    assert import_rows._usage_values("bambu", "p1", "e1", {"earlier": "a1"}) is None


def test_klipper_values_are_read_as_the_program_reads_them(source):
    folder = source.state / "printers" / "voron"
    folder.mkdir(parents=True)
    ended = datetime(2026, 4, 2, 12, tzinfo=timezone.utc).timestamp()
    (folder / "usage.xml").write_text(
        f'<usage version="1"><entry id="k-000001" status="cancelled" outcome="odd" ended="{ended}" grams="many" '
        f'filament-mm="nan" spool-id="x" /></usage>', encoding="utf-8")
    result = _run("I22", source)
    (row,) = result.rows
    assert not result.refused and row.values["outcome"] == "cancelled"
    assert (row.values["grams"], row.values["filament_mm"], row.values["spool_id"]) == (None, None, None)


def test_left_out_usage_files_and_folders_are_reported(source):
    folder = source.state / "printers" / SERIAL / "usage"
    folder.mkdir(parents=True)
    (source.state / "printers" / "not a printer").mkdir()
    (folder / "2026-03.xml").write_bytes(
        statexml.dumps(usage.TAG, {"entries": [_entry(BOOKED, print_id=PRINT)], "undone": []}))
    (folder / f"settle-{PRINT}.json").write_text(json.dumps(
        {"v": 1, "print_id": PRINT, "at": "2026-03-04T10:00:00Z", "job": "cube", "outcome": "finished"}),
        encoding="utf-8")
    (folder / f"settle-{PRINT}.json.ab12.tmp").write_bytes(b"{")
    result = _run("I22", source)
    assert [row.key[1] for row in result.rows] == [BOOKED]
    assert sorted((r.code, r.place) for r in result.refused) == [
        ("I22", "printers/not a printer"), ("I27", f"printers/{SERIAL}/usage/settle-{PRINT}.json"),
        ("I27", f"printers/{SERIAL}/usage/settle-{PRINT}.json.ab12.tmp")]


@pytest.mark.parametrize("error", [settlement.BACKEND_REFUSED, "spool_changed", "migrating"])
def test_a_refused_deduction_stays_refused(source, error):
    folder = source.state / "printers" / SERIAL / "usage"
    folder.mkdir(parents=True)
    (folder / "2026-03.xml").write_bytes(
        statexml.dumps(usage.TAG, {"entries": [_entry(BOOKED, error=error)], "undone": []}))
    (row,) = _run("I22", source).rows
    assert (row.values["state"], row.values["error"], row.values["event_published"]) == ("refused", error, False)


def test_each_selection_keeps_the_identity_its_file_holds(source):
    folder = source.state / "inventory-epochs"
    folder.mkdir(parents=True)
    (folder / ("b" * 64)).write_text("1" * 64)
    (folder / ("c" * 64)).write_text("short")
    result = _run("I05", source)
    assert [row.values for row in result.rows] == [{"selection_key": "b" * 64, "imported_identity": "1" * 64}]
    assert [(r.code, r.stops) for r in result.refused] == [("I05", True)]
