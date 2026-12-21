"""Records the owner agreed to leave out, for the T06-5b look (split out of import_look).

A conversion leaves some records out (a printer, line, device or station request the database cannot hold) and the
owner accepts each one by its line in the run (conversion_recovery._verify, `run.accepted`). Such a record is still
answered by the file readers and is missing in the database. The look accepts that only for a record that an accepted
refusal names exactly: its store code and its record id, or its position in the file when the id may not be printed.
Anything else missing is a difference. This module reads the refusals' code and place only; it never imports the
adapters."""
from __future__ import annotations

from collections.abc import Iterable

KINDS = {   # store code -> (file name without its suffix, the word naming one record in a refusal's place)
    "S04": ("printers", "printer"),
    "C01": ("lines", "line"),
    "C13": ("devices", "device"),
    "C15": ("station-requests", "request"),
}
NOTES = "left out keys"     # Side.notes entry: record label -> the refusal keys that name it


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


def accepted(refusals: Iterable) -> set[tuple[str, str]]:
    """The refusal keys of the accepted refusals (objects with `code` and `place`)."""
    found = (refusal_key(r.code, r.place) for r in refusals)
    return {key for key in found if key is not None}


def named(notes: dict, label: str, keys: set[tuple[str, str]]) -> bool:
    """An accepted refusal names the record shown as `label`."""
    return bool(notes.get(NOTES, {}).get(label, set()) & keys)
