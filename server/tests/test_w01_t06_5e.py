"""T06-5e: `datastore discard-damaged`. It removes exactly the records the preflight calls damaged, in the
shopping list, recalls, preferences, slot maps and extra fields and settings, after a root-only copy of the whole file,
and leaves the sound records as they were; and a link among the printer folders is named as a link (review point 11)."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing

import pytest

from spoolwarden import datastore_mode as dm, hostlayout, inventory_meta
from spoolwarden.enterprise.store import conversion_freeze, damaged_discard as dd, import_registry
from spoolwarden.enterprise.store import conversion_preflight as cp, damaged_records
from spoolwarden.import_adapters import core
from spoolwarden.profiles import statexml

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the folder walk and locks are POSIX")  # Linux test boxes only

ADAPTERS = tuple(a for a in import_registry.ADAPTERS if set(a.codes) & set(cp.DAMAGED))   # the five stores' readers
GOOD = {"unit": "spools", "target": 2, "revision": 1}                   # a sound shopping policy
RECALLS = {"version": 1, "revision": 1, "rules": []}                     # a sound recall document
PRINTER = "EXAMPLE0001"                                                  # a made-up printer serial
OTHER = "EXAMPLE0002"                                                    # a second made-up printer serial
AS_ROOT = os.name != "nt" and os.geteuid() == 0                          # then the stores are the service account's
SERVICE = 65534                                                          # that account's uid: nobody


def _give(*paths) -> None:
    """As root: `paths` and all below them belong to the service account, which can also pass through to them."""
    if not AS_ROOT:
        return
    for top in paths:
        for path in (top, *top.rglob("*")):
            os.chown(path, SERVICE, SERVICE)
        for folder in top.parents:
            if folder.stat().st_uid == 0 and not folder.stat().st_mode & 0o001:
                folder.chmod(folder.stat().st_mode | 0o011)
WRITE_NOW = ("import sqlite3, sys\n"
             "sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None).execute('BEGIN IMMEDIATE')\n")  # a writer
CUT = ("import os, sqlite3, sys\n"
       "db = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
       "db.execute('PRAGMA cache_size=1')\n"
       "db.execute('BEGIN')\n"
       "db.execute(\"UPDATE preferences SET data = data || ' '\")\n"
       "os._exit(0)\n")                     # a write a power cut stops: its journal stays beside the file


class Stopped(BaseException):
    """A stop (a kill, a lost power) at one step of the removal."""


@pytest.fixture
def source(tmp_path, monkeypatch) -> core.Source:
    for name, folder in (("ETC", "etc"), ("STATE", "state"), ("WEB_STATE", "web"), ("BACKUPS", "backups")):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / folder))
    (tmp_path / "inventory").mkdir()
    monkeypatch.setattr(dd, "KEEP", tmp_path / "kept")
    monkeypatch.setattr(conversion_freeze, "_is_active", lambda unit: False)     # the Hub is stopped
    if AS_ROOT:
        monkeypatch.setattr(hostlayout, "HUB_USER", "nobody")
        monkeypatch.setattr(hostlayout, "INVENTORY_USER", "nobody")
        _give(tmp_path / "state", tmp_path / "inventory")
    return core.Source(tmp_path / "etc", tmp_path / "state", tmp_path / "web", tmp_path / "inventory")


def _json(path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    _give(path.parent)


def _preferences(source, *rows: tuple) -> None:
    with closing(sqlite3.connect(source.state / "inventory-preferences.sqlite3")) as db, db:
        db.execute("CREATE TABLE preferences (scope TEXT, authority TEXT, data TEXT, PRIMARY KEY(scope,authority))")
        db.executemany("INSERT INTO preferences VALUES (?, ?, ?)", rows)
    _give(source.state)


def _meta(source, *rows: tuple[str, tuple]) -> None:
    with closing(sqlite3.connect(source.inventory / "inventory-meta.db")) as db, db:
        for statement in inventory_meta._SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO meta VALUES ('format', ?)", (inventory_meta.FORMAT,))
        db.execute('INSERT INTO field(entity, key, name, "order", field_type) VALUES (?, ?, ?, 0, ?)',
                   ("spool", "nfc_id", "nfc_id", "text"))
        for statement, values in rows:
            db.execute(statement, values)
        db.execute(f"PRAGMA user_version={inventory_meta.USER_VERSION}")
    _give(source.inventory)


def _slot_map(source, folder: str, data: dict) -> None:
    (source.state / "printers" / folder).mkdir(parents=True, exist_ok=True)
    statexml.write(source.state / "printers" / folder / "slotmap.json", data, mode=0o600)
    _give(source.state)


def _rows(source, code: str) -> list[core.Row]:
    return dd._read(source, code)[1]


def _table(path, table: str) -> list[tuple]:
    with closing(sqlite3.connect(path)) as db:
        return db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()


def _discard_all(source) -> list:
    plans = dd.survey(source)
    assert plans and all(p.records and not p.blocked for p in plans)
    return [dd.discard(plan, source) for plan in plans]


def _kept_alone(folder, name: str, data: bytes) -> None:
    """The copy is the whole file, root's (here: the test user's) alone."""
    assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700
    assert (folder / name).read_bytes() == data and stat.S_IMODE(os.stat(folder / name).st_mode) == 0o600


def _passes(source) -> None:
    _found, stopping, _listed = cp.read_sources(source, ADAPTERS)
    assert list(stopping) == []


def test_a_damaged_shopping_entry_is_removed_and_the_rest_stays(source):
    path = source.state / "shopping-list.json"
    _json(path, {"inv": {"1": GOOD, "2": {"unit": "kg"}}, "other": {"3": {**GOOD, "target": 5}}})
    before, rows = path.read_bytes(), _rows(source, "M20")
    plan, = dd.survey(source)
    assert [r.line for r in plan.records] == ["shopping list: inventory 'inv' filament '2': not a shopping policy"]
    kept, = _discard_all(source)
    assert json.loads(path.read_text()) == {"inv": {"1": GOOD}, "other": {"3": {**GOOD, "target": 5}}}
    assert _rows(source, "M20") == rows
    _kept_alone(kept, path.name, before)
    _passes(source)


def test_a_damaged_recall_document_is_removed(source):
    path = source.state / "inventory-recalls.json"
    _json(path, {"a": RECALLS, "b": {"version": 1, "revision": 1, "rules": "none"}})
    rows = _rows(source, "M14")
    kept, = _discard_all(source)
    assert json.loads(path.read_text()) == {"a": RECALLS} and _rows(source, "M14") == rows
    assert (kept / path.name).exists()
    _passes(source)


def test_a_damaged_preference_is_removed_in_one_transaction(source):
    path = source.state / "inventory-preferences.sqlite3"
    good = ("who", "inv", '{"favorites": [1], "searches": {}}')
    _preferences(source, good, ("who", "other", "not json"))
    before, rows = path.read_bytes(), _rows(source, "M19")
    plan, = dd.survey(source)
    assert [r.line for r in plan.records] == [
        "inventory preferences: preferences scope 'who' authority 'other': not a preference record"]
    kept, = _discard_all(source)
    assert _table(path, "preferences") == [good] and _rows(source, "M19") == rows
    _kept_alone(kept, path.name, before)
    _passes(source)


def test_a_damaged_slot_map_and_its_older_json_twin_are_both_removed(source):
    _slot_map(source, PRINTER, {"slots": "A", "updated": 5.0})
    _slot_map(source, OTHER, {"slots": {"A": 0}, "updated": 5.0})
    folder = source.state / "printers" / PRINTER
    assert {p.name for p in folder.iterdir()} >= set(dd.MAP_FORMS)     # the XML and the JSON twin with its hash
    before, rows = {n: (folder / n).read_bytes() for n in dd.MAP_FORMS}, _rows(source, "M03")
    kept, = _discard_all(source)
    assert not any((folder / n).exists() for n in dd.MAP_FORMS)
    assert dd._read(source, "M03")[0] == [] and _rows(source, "M03") == rows     # no twin brings the damage back
    for name, data in before.items():
        _kept_alone(kept, name, data)
    _passes(source)


def test_a_slot_map_is_not_removed_while_the_hub_runs(source, monkeypatch):
    _slot_map(source, PRINTER, {"slots": "A", "updated": 5.0})
    monkeypatch.setattr(conversion_freeze, "_is_active", lambda unit: unit == dm.freeze_units()[0])
    plan, = dd.survey(source)
    with pytest.raises(dd.Refused, match="Map that printer's slots again"):
        dd.discard(plan, source)
    assert (source.state / "printers" / PRINTER / "slotmap.xml").exists() and not dd.KEEP.exists()


@pytest.mark.parametrize("statement, values, table", [
    ('INSERT INTO field(entity, key, name, "order", field_type) VALUES (?, ?, ?, ?, ?)',
     ("spool", "zz_extra", "Extra", "first", "text"), "field"),
    ("INSERT INTO setting VALUES (?, ?)", ("currency", b"\x00"), "setting"),
])
def test_a_damaged_field_or_setting_is_removed(source, statement, values, table):
    path = source.inventory / "inventory-meta.db"
    _meta(source, (statement, values), ("INSERT INTO setting VALUES (?, ?)", ("locations_spoolorders", "{}")))
    damaged_key = values[1] if table == "field" else values[0]     # field: (entity, key, ...); setting: (key, value)
    sound = {"field": [r for r in _table(path, "field") if table != "field" or r[1] != damaged_key],
             "setting": [r for r in _table(path, "setting") if table != "setting" or r[0] != damaged_key]}
    rows = _rows(source, "I02")
    kept, = _discard_all(source)
    assert {t: _table(path, t) for t in ("field", "setting")} == sound and _rows(source, "I02") == rows
    assert (kept / path.name).exists()
    _passes(source)


def test_every_store_at_once_keeps_every_sound_record_field_for_field(source):
    _json(source.state / "shopping-list.json", {"inv": {"1": GOOD, "2": {"unit": "kg"}}})
    _json(source.state / "inventory-recalls.json", {"a": RECALLS, "b": {"rules": "none"}})
    _preferences(source, ("who", "inv", '{"favorites": [], "searches": {}}'), ("who", "x", "not json"))
    _slot_map(source, PRINTER, {"slots": "A"})
    _slot_map(source, OTHER, {"slots": {"B": 1}, "updated": 7.0})
    _meta(source, ("INSERT INTO setting VALUES (?, ?)", ("currency", b"\x00")))
    rows = {code: _rows(source, code) for code in cp.DAMAGED}
    assert len(_discard_all(source)) == 5
    assert {code: _rows(source, code) for code in cp.DAMAGED} == rows
    _passes(source)


@pytest.mark.parametrize("store", ["json", "sqlite"])
def test_a_stop_between_the_copy_and_the_removal_changes_nothing_and_a_second_run_keeps_the_first_copy(
        source, monkeypatch, store):
    if store == "json":
        path, step = source.state / "shopping-list.json", "_remove_json"
        _json(path, {"inv": {"1": GOOD, "2": {"unit": "kg"}}})
    else:       # the removal runs in its own process: root stops once the copy is kept, before its word to go
        path, step = source.state / "inventory-preferences.sqlite3", "_keep"
        _preferences(source, ("who", "inv", '{"favorites": [], "searches": {}}'), ("who", "x", "not json"))
    before = path.read_bytes()
    real = getattr(dd, step)

    def stopped(*args):
        if step == "_keep":
            real(*args)
        raise Stopped()

    monkeypatch.setattr(dd, step, stopped)
    plan, = dd.survey(source)
    with pytest.raises(Stopped):
        dd.discard(plan, source)
    assert path.read_bytes() == before
    first, = dd.KEEP.iterdir()
    assert (first / path.name).read_bytes() == before
    monkeypatch.setattr(dd, step, real)
    kept, = _discard_all(source)
    assert kept != first and (first / path.name).read_bytes() == before == (kept / path.name).read_bytes()
    assert path.read_bytes() != before
    _passes(source)


def test_a_file_that_cannot_be_read_as_a_whole_is_not_touched(source):
    path = source.state / "shopping-list.json"
    path.write_text("not json", encoding="utf-8")
    _give(source.state)
    plan, = dd.survey(source)
    assert not plan.records and plan.blocked and "restore" in plan.advice
    with pytest.raises(dd.Refused):
        dd.discard(plan, source)
    assert path.read_text(encoding="utf-8") == "not json" and not dd.KEEP.exists()
    found, = cp.read_sources(source, ADAPTERS)[1]
    assert "restore" in found.action and damaged_records.COMMAND not in found.action


def test_the_preflight_names_the_command_and_for_a_slot_map_mapping_again(source):
    _json(source.state / "shopping-list.json", {"inv": {"2": {"unit": "kg"}}})
    _slot_map(source, PRINTER, {"slots": "A"})
    actions = sorted(r.action for r in cp.read_sources(source, ADAPTERS)[1])
    assert len(actions) == 2 and all("sudo spoolwarden datastore discard-damaged" in a for a in actions)
    assert sum("map that printer's slots again in the Hub, which is enough" in a for a in actions) == 1


def test_records_that_changed_since_the_list_are_not_removed(source):
    path = source.state / "shopping-list.json"
    _json(path, {"inv": {"1": GOOD, "2": {"unit": "kg"}}})
    plan, = dd.survey(source)
    _json(path, {"inv": {"1": {"unit": "kg"}, "2": {"unit": "kg"}}})
    with pytest.raises(dd.Refused, match="changed"):
        dd.discard(plan, source)
    assert json.loads(path.read_text()) == {"inv": {"1": {"unit": "kg"}, "2": {"unit": "kg"}}} and not dd.KEEP.exists()


def test_a_link_among_the_printer_folders_is_named_as_a_link(source, tmp_path):
    """Review point 11: the link is what has to go, not a slotmap.xml."""
    (tmp_path / "elsewhere").mkdir()
    (source.state / "printers").mkdir()
    _give(source.state)
    (source.state / "printers" / PRINTER).symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    found, = cp.read_sources(source, ADAPTERS)[1]
    assert "link" in found.message and "slotmap.xml" not in found.message + found.action
    assert "remove the link itself" in found.action
    plan, = dd.survey(source)
    assert not plan.records and "remove the link itself" in plan.advice
    with pytest.raises(dd.Refused):
        dd.discard(plan, source)
    assert (source.state / "printers" / PRINTER).is_symlink()


def test_it_refuses_during_a_conversion_and_after_the_move(source):
    _json(source.state / "shopping-list.json", {"inv": {"2": {"unit": "kg"}}})
    run = conversion_freeze.run_file()
    run.write_text("<run/>", encoding="utf-8")
    try:
        with pytest.raises(dd.Refused, match="conversion is unfinished"):
            dd.survey(source)
    finally:
        run.unlink()
    dm.seal_path(source.state / "shopping-list.json").write_text("cutover", encoding="utf-8")
    with pytest.raises(dm.DatastoreRefused):
        dd.survey(source)


@pytest.fixture
def installed(source, monkeypatch) -> core.Source:
    """The Hub's Checks read the installed stores: here, the test's."""
    monkeypatch.setattr(core.Source, "installed", classmethod(lambda cls: source))
    return source


def test_the_checks_row_names_the_command_only_when_damaged_records_exist(installed, monkeypatch):
    from types import SimpleNamespace

    from spoolwarden import status

    _json(installed.state / "shopping-list.json", {"inv": {"1": GOOD}})
    assert list(status.damaged_rows()) == []                            # sound records: no row
    _json(installed.state / "shopping-list.json", {"inv": {"1": GOOD, "2": {"unit": "kg"}}})
    row, *details = status.damaged_rows()
    assert row.state == status.FAIL and row.text.startswith("1 damaged records") and row.group == "Hub"
    assert "sudo spoolwarden datastore discard-damaged" in row.fix and "slots again" not in row.fix
    assert [d.state for d in details] == [status.DETAIL] and "filament '2'" in details[0].text
    _slot_map(installed, PRINTER, {"slots": "A"})
    row, *_ = status.damaged_rows()
    assert row.text.startswith("2 damaged records")
    assert "mapping that printer's slots again in the Hub is enough" in row.fix and "discard-damaged" in row.fix
    real = dd._read
    monkeypatch.setattr(dd, "_read", lambda *a: (_ for _ in ()).throw(OSError("no access")))
    row, = status.damaged_rows()                                       # a failure to read is not "none"
    assert row.state == status.FAIL and "could not be looked for" in row.text and "no access" in row.text
    monkeypatch.setattr(dd, "_read", real)
    monkeypatch.setattr(dm, "read_mode", lambda *a, **k: SimpleNamespace(mode=dm.ENTERPRISE_PG))
    assert list(status.damaged_rows()) == []                            # never on PostgreSQL


def _can_write(path) -> bool:
    """Whether a second process could begin a write to `path` at this moment."""
    done = subprocess.run([sys.executable, "-c", WRITE_NOW, str(path)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 or "locked" in done.stderr, done.stderr
    return done.returncode == 0


@pytest.mark.parametrize("store", ["M19", "I02"])
def test_no_other_process_can_write_the_sqlite_file_while_its_copy_is_kept(source, monkeypatch, store):
    """Review point 13: from its read to its commit the removal holds SQLite's write lock, and nothing in the process
    that holds it opens the file in another way. A second process is refused while the copy is written and synced."""
    if store == "M19":
        path = source.state / "inventory-preferences.sqlite3"
        _preferences(source, ("who", "inv", '{"favorites": [], "searches": {}}'), ("who", "x", "not json"))
    else:
        path = source.inventory / "inventory-meta.db"
        _meta(source, ("INSERT INTO setting VALUES (?, ?)", ("currency", b"\x00")))
    real, tries = dd._keep, []

    def keep(*args):
        tries.append(_can_write(path))
        kept = real(*args)
        tries.append(_can_write(path))
        return kept

    monkeypatch.setattr(dd, "_keep", keep)
    assert _can_write(path)
    kept, = _discard_all(source)
    assert tries == [False, False] and _can_write(path)
    assert (kept / path.name).exists() and dd._read(source, store)[0] == []
    _passes(source)


def test_the_checks_row_keeps_the_hubs_own_lock_on_the_preferences(installed):
    """Review point 17: the row is made inside the Hub, which may hold a write lock on the preferences. It reads the
    file through SQLite alone, so that lock stays."""
    from spoolwarden import status

    path = installed.state / "inventory-preferences.sqlite3"
    _preferences(installed, ("who", "inv", '{"favorites": [], "searches": {}}'), ("who", "x", "not json"))
    with closing(sqlite3.connect(path, isolation_level=None)) as hub:
        hub.execute("BEGIN IMMEDIATE")
        row, *details = status.damaged_rows()
        assert row.text.startswith("1 damaged records") and "authority 'x'" in details[0].text
        assert not _can_write(path)
        hub.execute("ROLLBACK")


def test_a_journal_a_power_cut_left_is_settled_by_the_hub_and_restored_only_if_it_stays(installed):
    """Review point 16: such a journal is no damage; the Hub's next save rolls it back."""
    from spoolwarden import status

    path = installed.state / "inventory-preferences.sqlite3"
    _preferences(installed, *[("who", f"inv{n}", '{"favorites": [], "searches": {}}' + " " * 500) for n in range(400)])
    subprocess.run([sys.executable, "-c", CUT, str(path)], check=True, timeout=60)
    assert os.path.getsize(f"{path}-journal") > 0
    plan, = dd.survey(installed)
    assert plan.unfinished and not plan.records and plan.blocked
    assert "open the Hub's page" in plan.advice and "only if this stays" in plan.advice
    found, = cp.read_sources(installed, ADAPTERS)[1]
    assert "only if this stays" in found.action and damaged_records.COMMAND not in found.action
    row, *_ = status.damaged_rows()
    assert "left unfinished" in row.fix and "only if this stays" in row.fix
    with closing(sqlite3.connect(path)) as hub:        # the Hub's next use rolls the write back
        hub.execute("SELECT count(*) FROM preferences").fetchone()
    assert dd.survey(installed) == [] and list(status.damaged_rows()) == []
