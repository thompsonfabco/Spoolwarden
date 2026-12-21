"""Give up an unfinished rename, of storage locations or of a printer (T06-2, D470.5).

The spools stay where they are and nothing is moved back. `unfinished` says what is half done and which spools did not
move; `discard` forgets the recorded plans. An unreadable printer plan is kept in a copy. A finished plan can no longer
be resumed afterwards."""
from __future__ import annotations

from dataclasses import dataclass

from . import config, storage
from .bridge import registry
from .inventory_backends import configured_client
from .inventory_port import inventory_provider
from .spoolman import Spoolman


@dataclass(frozen=True)
class Unfinished:
    kind: str                       # "location" or "printer"
    text: str                       # what was being renamed
    left: tuple[str, ...] = ()      # one line for each spool that did not move


def _positions() -> dict[int, str] | None:
    """Where each spool is now; None when the inventory cannot be asked."""
    try:
        sm = configured_client(config.load(), default=Spoolman)
        return {row["id"]: row.get("location") or "" for row in inventory_provider(sm).list_spools(archived=True)}
    except Exception:  # noqa: BLE001 - discarding must work while the inventory is away
        return None


def _left(moves: list, positions: dict[int, str] | None) -> tuple[str, ...]:
    """`moves`: (spool, old place, new place) of a recorded plan."""
    lines = []
    for spool, old, new in moves:
        if positions is None:
            lines.append(f"spool {spool}: {old!r} to {new!r} (not checked: the inventory does not answer)")
        elif spool in positions and positions[spool] != new:
            lines.append(f"spool {spool} is at {positions[spool]!r}, not {new!r}")
    return tuple(lines)


def _describe(location: dict | None, printer: dict | None) -> list[Unfinished]:
    """The entries for the two recorded plans; `printer` of {} is one that cannot be read."""
    found = []
    positions = _positions() if location or printer else None
    if location:
        names = ", ".join(f"{old!r} to {new!r}" for old, new, _ in location["renames"])
        found.append(Unfinished("location", f"location rename {names}", _left(location["spools"], positions)))
    if printer:
        found.append(Unfinished("printer", f"printer rename {printer['old']!r} to {printer['new']!r}",
                                _left(printer["moves"], positions)))
    elif printer is not None:
        found.append(Unfinished("printer", "printer rename that cannot be read"))
    return found


def _printer_plan() -> dict | None:
    """The recorded printer plan, {} when it cannot be read."""
    try:
        return registry.slot_rename_plan()
    except registry.RenameBlocked:
        return {}


def unfinished() -> list[Unfinished]:
    return _describe(storage.rename_plan(), _printer_plan())


def discard() -> tuple[list[Unfinished], str | None]:
    """Forget both plans. What was discarded, and where the copy of an unreadable printer plan is."""
    location, printer = storage.rename_plan(), _printer_plan()
    found = _describe(location, printer)
    if location:
        storage.set_rename_plan(None, finishing=location)
    copy = registry.discard_slot_rename() if printer is not None else None
    return found, copy
