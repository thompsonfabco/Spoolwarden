"""T06-5d: a damaged record of the shopping list, recalls, preferences, slot maps or extra fields and settings stops the
conversion in the preflight, all of them at once (ruling D514); the look names a line by its position and a device id
that stands twice names neither device (review points 7 and 8)."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from spoolwarden import datastore_mode as dm, inventory_meta
from spoolwarden.enterprise.store import conversion_preflight as cp, import_registry
from spoolwarden.import_adapters import core
from spoolwarden.inventory import import_look
from spoolwarden.profiles import statexml

ADAPTERS = tuple(a for a in import_registry.ADAPTERS if set(a.codes) & set(cp.DAMAGED))   # the five stores' readers
PRINTER = "EXAMPLE0001"                                                  # a made-up printer serial
QUESTION = {q.name: q for q in import_look.QUESTIONS}                    # the look's questions by name
LINE = {"line_id": "example-pla", "vendor": "Example", "product": "Basic", "material": "PLA", "bambu_parent": None,
        "parent_source": "none", "filament_id": "P0123abc", "created": "2026-01-02", "filaments": [1],
        "orca_parent": None, "orca_parent_source": "none"}              # one valid material line


@pytest.fixture
def source(tmp_path, monkeypatch) -> core.Source:
    for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web"), ("BACKUPS", "backups")):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / folder))
    (tmp_path / "inventory").mkdir()
    return core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory")


def _json(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _preferences(source, data: str) -> None:
    with closing(sqlite3.connect(source.state / "inventory-preferences.sqlite3")) as db, db:
        db.execute("CREATE TABLE preferences (scope TEXT, authority TEXT, data TEXT, PRIMARY KEY(scope,authority))")
        db.execute("INSERT INTO preferences VALUES (?, ?, ?)", ("who", "inv", data))


def _meta(source, *rows: tuple[str, tuple]) -> None:
    """The meta file as inventory_meta writes it, then `rows` (statement, values) on top."""
    with closing(sqlite3.connect(source.inventory / "inventory-meta.db")) as db, db:
        for statement in inventory_meta._SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO meta VALUES ('format', ?)", (inventory_meta.FORMAT,))
        db.execute('INSERT INTO field(entity, key, name, "order", field_type) VALUES (?, ?, ?, 0, ?)',
                   ("spool", "nfc_id", "nfc_id", "text"))
        for statement, values in rows:
            db.execute(statement, values)
        db.execute(f"PRAGMA user_version={inventory_meta.USER_VERSION}")


def _slot_map(source, folder: str, data: dict) -> None:
    (source.state / "printers" / folder).mkdir(parents=True, exist_ok=True)
    statexml.write(source.state / "printers" / folder / "slotmap.json", data, mode=0o600)


def _sound(source) -> None:
    """One sound record in each of the five stores."""
    _json(source.state / "shopping-list.json", {"inv": {"1": {"unit": "spools", "target": 2, "revision": 1}}})
    _json(source.state / "inventory-recalls.json", {"inv": {"version": 1, "revision": 1, "rules": []}})
    _preferences(source, '{"favorites": [1], "searches": {}}')
    _slot_map(source, PRINTER, {"slots": {"A": 0}, "updated": 5.0})
    _meta(source, ("INSERT INTO setting VALUES (?, ?)", ("currency", '"EUR"')))


def _stopping(source) -> list[cp.Refusal]:
    found, stopping, listed = cp.read_sources(source, ADAPTERS)
    assert found and not listed         # a record of these stores is never only listed for the owner's yes
    return list(stopping)


def test_a_hub_without_damaged_records_passes(source):
    _sound(source)
    assert _stopping(source) == []


def _one(source, store: str, file) -> cp.Refusal:
    found, = _stopping(source)
    assert found.code == "record" and found.message.startswith(f"The {store} record ")
    assert str(file) in found.action and "restore" in found.action and "from a backup" in found.action
    return found


def test_a_damaged_shopping_entry_stops(source):
    _json(source.state / "shopping-list.json", {"inv": {"1": {"unit": "kg"}}})
    found = _one(source, "shopping list", source.state / "shopping-list.json")
    assert "shopping-list.json inventory 1 entry 1" in found.message and "not a shopping policy" in found.message


def test_a_damaged_recall_list_stops(source):
    _json(source.state / "inventory-recalls.json", {"inv": {"version": 1, "revision": 1, "rules": "none"}})
    found = _one(source, "recall list", source.state / "inventory-recalls.json")
    assert "inventory-recalls.json inventory 1" in found.message


def test_a_damaged_preference_stops(source):
    _preferences(source, "not json")
    found = _one(source, "inventory preferences", source.state / "inventory-preferences.sqlite3")
    assert "inventory-preferences.sqlite3 row 1" in found.message and "not a preference record" in found.message


def test_a_damaged_slot_map_stops(source):
    _slot_map(source, PRINTER, {"slots": "A", "updated": 5.0})
    found = _one(source, "slot map", source.state / "printers")
    assert f"printers printer {PRINTER} slotmap.xml" in found.message


def test_the_slot_map_of_a_printer_whose_id_the_database_refuses_stops(source):
    _slot_map(source, "not a printer id", {"slots": {"A": 0}, "updated": 5.0})
    found = _one(source, "slot map", source.state / "printers")
    assert "printers printer number 1 slotmap.xml" in found.message and "not a printer id" in found.message


@pytest.mark.parametrize("statement, values, place", [
    ('INSERT INTO field(entity, key, name, "order", field_type) VALUES (?, ?, ?, ?, ?)',
     ("spool", "zz_extra", "Extra", "first", "text"), "inventory-meta.db field record 2"),
    ("INSERT INTO setting VALUES (?, ?)", ("currency", b"\x00"), "inventory-meta.db setting record 1"),
])
def test_a_damaged_field_or_setting_stops(source, statement, values, place):
    _meta(source, (statement, values))
    found = _one(source, "extra fields and settings", source.inventory / "inventory-meta.db")
    assert place in found.message


def test_every_damaged_record_is_named_at_once(source):
    _json(source.state / "shopping-list.json", {"inv": {"1": {"unit": "kg"}, "2": {"unit": "kg"}}})
    _json(source.state / "inventory-recalls.json", {"inv": {"rules": "none"}})
    _preferences(source, "not json")
    _slot_map(source, PRINTER, {"slots": "A"})
    _meta(source, ("INSERT INTO setting VALUES (?, ?)", ("currency", b"\x00")))
    assert len(_stopping(source)) == 6


def test_a_line_is_named_by_its_position_and_a_row_that_does_not_load_by_itself(source, tmp_path):
    """Review 7: a line whose id may not be printed, and a row the program keeps as it is."""
    _json(source.state / "profiles" / "lines.json",
          {"version": 2, "lines": [LINE, {**LINE, "line_id": "odd id!", "filaments": [2]}, {"line_id": "broken"}]})
    side = import_look.Side(import_look.FILES, source=import_look._copy(source, tmp_path / "look"))
    question = QUESTION["lines"]
    files = import_look._ask(question, side, dm.LEGACY_SPLIT)
    unloaded = [label for label in files if label.startswith(import_look.left_out.UNLOADED)]
    assert len(unloaded) == 1 and {"line example-pla", "line odd id!"} <= set(files)
    database = {k: v for k, v in files.items() if k not in ("line odd id!", unloaded[0])}
    accepted = [SimpleNamespace(code="C01", place="lines.xml line number 2"),
                SimpleNamespace(code="C01", place="lines.xml line broken")]
    report = import_look.judge((question,), {question.name: (files, database)}, side.notes, accepted)
    assert report.ok and sorted(d.record for d in report.left_out) == sorted(["line odd id!", unloaded[0]])
    report = import_look.judge((question,), {question.name: (files, database)}, side.notes, accepted[:1])
    assert [d.record for d in report.differences] == unloaded


def test_a_device_id_that_stands_twice_names_neither_device(source, tmp_path):
    """Review 8: the second device with id d1 is refused under d1; that must not cover the first if it is lost."""
    from spoolwarden import pairing
    from spoolwarden.import_adapters import devices

    pairing._write("devices.json", [{"id": i, "name": f"bench {n}", "hash": f"{n}" * 64, "paired": 1000.0}
                                    for n, i in enumerate(("d1", "d1", "d2"), 1)])
    side = import_look.Side(import_look.FILES, source=import_look._copy(source, tmp_path / "look"))
    question = QUESTION["devices and pairings"]
    files = import_look._ask(question, side, dm.LEGACY_SPLIT)
    assert {"device d1", "device number 2", "device d2"} <= set(files)
    database = {k: v for k, v in files.items() if k not in ("device d1", "device number 2")}
    accepted = [r for r in devices._read_devices(source) if isinstance(r, core.Refused)]    # the importer's own
    assert [r.place for r in accepted] == ["devices.xml device number 2"]
    report = import_look.judge((question,), {question.name: (files, database)}, side.notes, accepted)
    assert [d.record for d in report.differences] == ["device d1"]    # the sound first one is not covered
    assert [d.record for d in report.left_out] == ["device number 2"]


def test_a_refused_line_whose_id_stands_twice_is_named_by_its_position(source, tmp_path):
    """Review 12 (b): the importer names a refused line by its position when its id stands twice, as the look does."""
    from spoolwarden.import_adapters import devices

    _json(source.state / "profiles" / "lines.json", {"version": 2, "lines": [LINE, {**LINE, "vendor": "Ex\x00ample"}]})
    accepted = [r for r in devices._read_lines(source) if isinstance(r, core.Refused)]     # the importer's own
    assert [r.place for r in accepted] == ["lines.json line number 2"]
    side = import_look.Side(import_look.FILES, source=import_look._copy(source, tmp_path / "look"))
    question = QUESTION["lines"]
    files = import_look._ask(question, side, dm.LEGACY_SPLIT)
    unloaded = [label for label in files if label.startswith(import_look.left_out.UNLOADED)]
    assert len(unloaded) == 1 and "line example-pla" in files
    database = {k: v for k, v in files.items() if k != unloaded[0]}
    report = import_look.judge((question,), {question.name: (files, database)}, side.notes, accepted)
    assert report.ok and [d.record for d in report.left_out] == unloaded


@pytest.mark.parametrize("line_id", [[], {}])
def test_a_line_id_that_is_not_text_does_not_stop_the_look(source, tmp_path, line_id):
    """L1: a list or an object as line_id is a row that does not load, not a failed question."""
    _json(source.state / "profiles" / "lines.json", {"version": 2, "lines": [LINE, {**LINE, "line_id": line_id}]})
    side = import_look.Side(import_look.FILES, source=import_look._copy(source, tmp_path / "look"))
    files = import_look._ask(QUESTION["lines"], side, dm.LEGACY_SPLIT)
    assert "line example-pla" in files
    assert len([label for label in files if label.startswith(import_look.left_out.UNLOADED)]) == 1


@pytest.mark.parametrize("record", [{**LINE, "line_id": []}, {**LINE, "line_id": {}}, {**LINE, "line_id": 7},
                                    {k: v for k, v in LINE.items() if k != "line_id"}])
def test_a_line_without_a_text_id_stops_before_the_conversion(source, record):
    """D537: it is named by file and position, with what to do, and never reaches the import or the look."""
    from spoolwarden.enterprise.store import damaged_records
    from spoolwarden.import_adapters import devices

    _json(source.state / "profiles" / "lines.json", {"version": 2, "lines": [LINE, record]})
    found, = [r for r in devices._read_lines(source) if isinstance(r, core.Refused)]
    assert (found.place, found.reason, found.stops) == ("lines.json line number 2", devices.LINE_ID, True)
    what, action = damaged_records.line_id_refusal(found, source)
    assert "line number 2" in what and str(source.state / "profiles" / "lines.json") in action
