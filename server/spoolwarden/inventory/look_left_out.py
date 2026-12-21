"""Records the owner agreed to leave out, for the T06-5b look (split out of import_look).

A conversion leaves some records out (a printer, line, device or station request the database cannot hold) and the
owner accepts each one by its line in the run (conversion_recovery._verify, `run.accepted`). Such a record is still
answered by the file readers and is missing in the database. The look accepts that only for a record that an accepted
refusal names exactly: its store code and its record id, or its position in the file when the id may not be printed.
Anything else missing is a difference. An id that stands more than once in its file names none of its records: they are
named by their position only. This module reads the refusals' code and place only; it never imports the adapters."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path

KINDS = {   # store code -> (file name without its suffix, the word naming one record in a refusal's place)
    "S04": ("printers", "printer"),
    "C01": ("lines", "line"),
    "C13": ("devices", "device"),
    "C15": ("station-requests", "request"),
}
NOTES = "left out keys"     # Side.notes entry: record label -> the refusal keys that name it
UNLOADED = "row that does not load"     # label of one lines row the program keeps as it is, by a digest of its content


def position(number: int) -> str:
    """The key of a record named by its position (1 = first) in its file."""
    return f"#{number}"


def refusal_key(code: str, place: str) -> tuple[str, str] | None:
    """(code, record id or position) of a refusal naming one record of a compared store; None for anything else
    (a whole file, another store)."""
    if code not in KINDS:
        return None
    stem, kind = KINDS[code]
    words = place.split(" ")
    if len(words) < 3 or words[0].rsplit(".", 1)[0] != stem:
        return None
    rest = words[1:]
    if len(rest) == 3 and rest[0] in (kind, "entry") and rest[1] == "number" and rest[2].isdigit():
        return code, position(int(rest[2]))
    if len(rest) == 2 and rest[0] == kind:
        return code, rest[1]
    return None


def note(notes: dict, label: str, code: str, *keys: object) -> None:
    """Remember on the file side which refusal keys name the record shown as `label`."""
    held = notes.setdefault(NOTES, {}).setdefault(label, set())
    held.update((code, str(key)) for key in keys if key is not None)


def once(ids: Iterable) -> set:
    """The text ids that stand exactly once in a file: only these may name a record by id."""
    counts = Counter(i for i in ids if isinstance(i, str))
    return {i for i, n in counts.items() if n == 1}


def unloaded(rows: Iterable) -> Iterator[tuple[str, object]]:
    """(label, row) of the lines rows that do not load, each by a digest of its content, so that one missing in the
    database is one record (the same content twice: numbered in order)."""
    seen: Counter = Counter()
    for row in rows:
        digest = hashlib.sha256(json.dumps(row, sort_keys=True, default=repr).encode()).hexdigest()[:12]
        seen[digest] += 1
        yield f"{UNLOADED} {digest}" + (f" ({seen[digest]})" if seen[digest] > 1 else ""), row


def note_lines(notes: dict) -> None:
    """Note each row of the lines file the program read (in the readers' copy) by its position, and by its line id when
    that stands once: a loaded line under "line <id>", any other row under its `unloaded` label."""
    from ..profiles import lines, statexml

    path = lines._path()
    xml = statexml.xml_path(path)
    if xml.exists():
        data = statexml.loads(xml.read_bytes(), "lines", keep_version=True)
    elif path.exists():
        data = json.loads(path.read_bytes().decode("utf-8"))
    else:
        return
    rows = data.get("lines") if isinstance(data, dict) else None
    rows = rows if isinstance(rows, list) else []
    ids = [row.get("line_id") if isinstance(row, dict) else None for row in rows]
    single, loaded, invalid = once(ids), set(), []
    for number, (row, rid) in enumerate(zip(rows, ids), 1):
        line = lines._row(row)
        if line is not None and line.line_id not in loaded:
            loaded.add(line.line_id)
            note(notes, f"line {line.line_id}", "C01", position(number), rid if rid in single else None)
        else:
            invalid.append((number, rid if rid in single else None, row))
    for (label, _), (number, rid, _) in zip(unloaded(row for _, _, row in invalid), invalid):
        note(notes, label, "C01", position(number), rid)


def accepted(refusals: Iterable) -> set[tuple[str, str]]:
    """The refusal keys of the accepted refusals (objects with `code` and `place`)."""
    found = (refusal_key(r.code, r.place) for r in refusals)
    return {key for key in found if key is not None}


def named(notes: dict, label: str, keys: set[tuple[str, str]]) -> bool:
    """An accepted refusal names the record shown as `label`."""
    return bool(notes.get(NOTES, {}).get(label, set()) & keys)
