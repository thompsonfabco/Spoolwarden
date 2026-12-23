"""T06-8, fault 1: open settlements and the note of the last print go with a conversion (D687 A).

The open deductions of a print and the last-print note are carried into ops.hub_usage_state, where the converted Hub
reads them; an open deduction has no ledger row until it ends, and nothing of it is sent by itself. The registry walk
at the end fails for a file of a filled Hub that is neither imported nor named as left out."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from spoolwarden import config
from spoolwarden.bridge import last_print, settlement, usage
from spoolwarden.enterprise.store import conversion_import as ci
from spoolwarden.enterprise.store import conversion_validate as cv
from spoolwarden.enterprise.store import import_registry
from spoolwarden.import_adapters import core
from spoolwarden.inventory import import_look, import_rows
from spoolwarden.profiles import statexml
from test_w01_t06_5b import RUN, SERIAL, _every_compared_store, connection, source  # noqa: F401

USAGE = next(a for a in import_rows.ADAPTERS if "I27" in a.codes)     # the adapter of the usage files
BOOKED = "a" * 32                                                     # the entry of the first filament, deducted
ROWS = ("b" * 32, "c" * 32, "d" * 32, "e" * 32)                       # entries of the deductions still open
PRINTS = ("1" * 32, "2" * 32, "3" * 32)                               # prints with a stored plan
NOTE = {"job": "cube", "plate": "1", **dict.fromkeys(last_print.IDS, "4711"), "settled": True, "print_id": "9" * 32,
        "earlier": [], "unsure": False, "idle": False}                # the printer's last print, its end settled
FIXTURES = ("split_enterprise", "home_turned_enterprise")             # the two filled source Hubs


def _row(key: str, print_id: str, state: str, attempt: int, spool: int = 1) -> dict:
    """One row of a stored plan, as settlement.make_row and _send leave it."""
    entry = {"id": key, "at": "2026-03-04T10:00:00Z", "job": "cube", "grams": 12.5, "spool_id": spool, "slot": "A1",
             "observe": False, "outcome": "finished", "print_id": print_id}
    return {"id": key, "n": 1, "state": state, "attempt": attempt, "logged": state == "confirmed",
            "published": state == "confirmed", "used_before": 4.0, "material": "PLA", "entry": entry}


def _plan(print_id: str, *rows: dict) -> dict:
    return {"v": 1, "print_id": print_id, "at": "2026-03-04T10:00:00Z", "job": "cube", "outcome": "finished",
            "serial": SERIAL, "planned": True, "rows": list(rows)}


def _plans() -> list[dict]:
    """A print never sent with two spools, one on its way, and one partly settled (one row deducted, one unclear)."""
    return [_plan(PRINTS[0], _row(ROWS[0], PRINTS[0], "planned", 0), _row(ROWS[1], PRINTS[0], "planned", 0, 2)),
            _plan(PRINTS[1], _row(ROWS[2], PRINTS[1], "sending", 1)),
            _plan(PRINTS[2], _row(BOOKED, PRINTS[2], "confirmed", 1), _row(ROWS[3], PRINTS[2], "uncertain", 1, 2))]


def _files(state: Path) -> Path:
    folder = state / "printers" / SERIAL / "usage"
    folder.mkdir(parents=True, exist_ok=True)
    for plan in _plans():
        (folder / f"settle-{plan['print_id']}.json").write_text(json.dumps(plan), encoding="utf-8")
    booked = _row(BOOKED, PRINTS[2], "confirmed", 1)["entry"]
    (folder / "2026-03.xml").write_bytes(statexml.dumps(usage.TAG, {"entries": [booked], "undone": []}))
    (folder / last_print.FILE).write_text(json.dumps(NOTE), encoding="utf-8")
    return folder


def _state_rows(connection) -> dict:
    found = connection.execute("SELECT kind, name, printer, body FROM ops.hub_usage_state").fetchall()
    return {(kind, name): (printer, json.loads(body)) for kind, name, printer, body in found}


def _ledger(connection) -> list:
    return [r[0] for r in connection.execute("SELECT id FROM inventory.usage_entry WHERE printer_id = %s ORDER BY id",
                                             (SERIAL,)).fetchall()]


def test_the_adapter_carries_the_open_rows_and_the_note(source):
    _files(source.state)
    result = core.run(USAGE, source)
    assert not result.refused
    assert [r.key[1] for r in result.rows if r.table == "inventory.usage_entry"] == [BOOKED]
    carried = {r.key: json.loads(r.values["body"]) for r in result.rows if r.table == "ops.hub_usage_state"}
    assert sorted(carried) == [("last_print", SERIAL, "")] + [("plan", SERIAL, p) for p in PRINTS]
    assert carried["last_print", SERIAL, ""] == NOTE
    plans = [carried["plan", SERIAL, p] for p in PRINTS]
    assert all(settlement._is_sound(p) for p in plans)
    assert [(r["id"], r["state"], r["attempt"]) for p in plans for r in p["rows"]] == [
        (ROWS[0], "uncertain", 0), (ROWS[1], "uncertain", 0), (ROWS[2], "uncertain", 1), (BOOKED, "confirmed", 1),
        (ROWS[3], "uncertain", 1)]


def test_a_carried_plan_sends_nothing_by_itself(source, monkeypatch):
    _files(source.state)
    carried = [json.loads(r.values["body"]) for r in core.run(USAGE, source).rows
               if r.table == "ops.hub_usage_state" and r.key[0] == "plan"]
    sent, saved = [], []                    # requests that would leave, and plans written back
    monkeypatch.setattr(settlement, "_send", lambda *a: sent.append(a))
    monkeypatch.setattr(settlement, "_untouched", lambda *a: True)          # every spool is as the plan left it
    monkeypatch.setattr(settlement, "_save", lambda serial, plan: saved.append(plan))
    monkeypatch.setattr(settlement, "_remove", lambda *a: None)
    monkeypatch.setattr(settlement, "_publish", lambda *a, **k: None)
    monkeypatch.setattr(settlement, "_all_plans", lambda: [(SERIAL, p) for p in carried])
    monkeypatch.setattr(settlement.usage_ledger, "active", lambda: True)
    monkeypatch.setattr(settlement.usage_ledger, "has_receipt", lambda *a: False)
    monkeypatch.setattr(settlement.usage_ledger, "record", lambda *a, **k: {})
    for plan in carried:
        settlement.advance(SERIAL, plan, None)
    assert sent == []
    answerable = {r["id"]: settlement.shown(r).get("attempt") for p in carried for r in p["rows"]
                  if r["state"] != "confirmed"}
    assert answerable == {ROWS[0]: 0, ROWS[1]: 0, ROWS[2]: 1, ROWS[3]: 1}


@pytest.mark.parametrize("content,reason", [
    (b"{", "not valid JSON"), (json.dumps({"job": "cube"}).encode(), "a damaged note of the last print")])
def test_a_damaged_note_stops_the_conversion(source, content, reason):
    folder = source.state / "printers" / SERIAL / "usage"
    folder.mkdir(parents=True)
    (folder / last_print.FILE).write_bytes(content)
    result = core.run(USAGE, source)
    assert not result.rows
    assert [(r.code, r.reason, r.stops) for r in result.refused] == [
        ("I27", f"{reason}; {import_rows._NOTE_ADVICE}", True)]


def _copied(hub, tmp_path) -> core.Source:
    """The filled Hub's files as a conversion reads them: a copy taken while nothing writes them."""
    paths = config.paths()
    live = core.Source(paths.etc, paths.state, paths.web, hub.inventory, paths.backups)
    return import_look._copy(live, tmp_path / "snapshot")


@pytest.mark.parametrize("fixture", FIXTURES)
def test_a_stopped_import_carries_each_record_once_and_abandon_takes_it_out(fixture, request, connection, tmp_path):
    hub = request.getfixturevalue(fixture)
    _every_compared_store(hub)
    _files(config.paths().state)
    found = _copied(hub, tmp_path)
    stop = [True]                           # stop once, after the first carried row

    def read(source):
        for row in USAGE.read(source):
            yield row
            if stop and isinstance(row, core.Row) and row.table == "ops.hub_usage_state":
                stop.clear()
                raise RuntimeError("stopped")

    adapters = tuple(core.Adapter(a.codes, a.version, a.tables, read, a.control) if a is USAGE else a
                     for a in import_registry.ADAPTERS)
    before = core.fingerprint(found)
    ci.open_run(connection, RUN, "cut-68", adapters)
    with pytest.raises(RuntimeError):
        ci.import_all(connection, connection, RUN, found, adapters)
    assert _state_rows(connection) == {} and _ledger(connection) == []       # the domain is all or nothing
    ci.import_all(connection, connection, RUN, found, adapters)
    done = ci.import_all(connection, connection, RUN, found, adapters)      # again: nothing more
    accepted = tuple(cv.line_digest(cv.refusal_line(r)) for r in done.refused)      # as the owner's yes does
    rows = _state_rows(connection)
    assert sorted(rows) == [("last_print", "")] + [("plan", p) for p in PRINTS]
    assert {printer for printer, _ in rows.values()} == {SERIAL} and rows["last_print", ""][1] == NOTE
    assert _ledger(connection) == [BOOKED]
    assert cv.validate(connection, RUN, found, adapters, trail=lambda connection: True, accepted=accepted).ok
    connection.execute("UPDATE ops.hub_usage_state SET body = %s WHERE kind = 'last_print'", ("{}",))
    wrong = cv.validate(connection, RUN, found, adapters, trail=lambda connection: True, accepted=accepted)
    assert [f.table for f in wrong.findings] == ["ops.hub_usage_state"]      # the check compares it
    ci.drop(connection, connection, RUN)
    assert _state_rows(connection) == {} and _ledger(connection) == []
    assert core.fingerprint(found) == before                                 # the files as before


_OPENED: list[set] = []                                               # where the audit hook notes what is opened


def _note_open(event: str, args: tuple) -> None:
    if _OPENED and event in ("open", "sqlite3.connect") and isinstance(args[0], (str, bytes, os.PathLike)):
        name = os.fsdecode(args[0]).removeprefix("file:").split("?")[0]      # a database may be named as a URI
        _OPENED[-1].add(os.path.realpath(name))


sys.addaudithook(_note_open)                    # cannot be removed; it notes nothing outside `_unaccounted`


def _unaccounted(found: core.Source) -> list[str]:
    """The files of `found` that no adapter opens and import_registry.LEFT_OUT does not name."""
    _OPENED.append(set())
    try:
        for adapter in import_registry.ADAPTERS:
            core.run(adapter, found, lambda row: None)
    finally:
        opened = _OPENED.pop()
    missed = []
    for name in ("etc", "state", "web", "inventory"):
        root = getattr(found, name)
        for folder, _, files in os.walk(root):
            for file in files:
                path = Path(folder) / file
                where = path.relative_to(root).as_posix()
                if os.path.realpath(path) not in opened and import_registry.left_out(name, where) is None:
                    missed.append(f"{name}/{where}")
    return sorted(missed)


@pytest.mark.skipif(sys.platform == "win32", reason="a conversion runs on Linux only")
@pytest.mark.parametrize("fixture", FIXTURES)
def test_every_file_of_a_filled_hub_is_imported_or_named(fixture, request, tmp_path):
    hub = request.getfixturevalue(fixture)
    _every_compared_store(hub)
    _files(config.paths().state)
    found = _copied(hub, tmp_path)
    assert _unaccounted(found) == []
    stray = found.state / "printers" / SERIAL / "usage" / "a-store-nobody-imports.json"
    stray.write_text("{}", encoding="utf-8")
    assert _unaccounted(found) == [f"state/printers/{SERIAL}/usage/{stray.name}"]
