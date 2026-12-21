"""Give up an unfinished rename, of storage locations or of a printer (T06-2, D470.5).

The spools stay where they are and nothing is moved back. `unfinished` says what is half done, which spools moved and
which did not; `discard` forgets one recorded plan, the one that was shown. A printer plan that cannot be read is kept in
a copy. A discarded rename cannot be resumed."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from . import config, inventory, storage
from .bridge import registry
from .inventory_backends import configured_client
from .inventory_port import inventory_provider
from .spoolman import Spoolman

KINDS = ("location", "printer")     # the two renames that record a plan
UNREADABLE = "unreadable"           # the token of a printer plan nobody can read


class Changed(Exception):
    """The rename is not the one that was shown: it finished, moved on or a rename is running."""


@dataclass(frozen=True)
class Unfinished:
    kind: str                       # one of KINDS
    text: str                       # what was being renamed
    token: str                      # names the plan that was shown
    left: tuple[str, ...] = ()      # one line for each spool that did not move
    moved: tuple[str, ...] = ()     # one line for each spool that did; its new place is in no list


def _token(plan: dict) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _positions() -> dict[int, str] | None:
    """Where each spool is now; None when the inventory cannot be asked."""
    try:
        sm = configured_client(config.load(), default=Spoolman)
        return {row["id"]: row.get("location") or "" for row in inventory_provider(sm).list_spools(archived=True)}
    except Exception:  # noqa: BLE001 - discarding must work while the inventory is away
        return None


def _sorted_moves(moves: list, positions: dict[int, str] | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(did not move, moved) of a recorded plan's (spool, old place, new place)."""
    left, moved = [], []
    for spool, old, new in moves:
        if positions is None:
            left.append(f"spool {spool}: {old!r} to {new!r} (not checked: the inventory does not answer)")
        elif positions.get(spool) == new:
            moved.append(f"spool {spool} is at {new!r} and needs a place by hand")
        elif spool in positions:
            left.append(f"spool {spool} stays at {positions[spool]!r}")
    return tuple(left), tuple(moved)


def _location() -> Unfinished | None:
    try:
        plan = storage.rename_plan()
    except storage.StorageError:
        return None         # the list itself cannot be read; the conversion check says so
    if not plan:
        return None
    names = ", ".join(f"{old!r} to {new!r}" for old, new, _ in plan["renames"])
    return Unfinished("location", f"location rename {names}", _token(plan),
                      *_sorted_moves(plan["spools"], _positions()))


def _printer() -> Unfinished | None:
    try:
        plan = registry.slot_rename_plan()
    except registry.RenameBlocked:
        return Unfinished("printer", "printer rename that cannot be read", UNREADABLE)
    if plan is None:
        return None
    return Unfinished("printer", f"printer rename {plan['old']!r} to {plan['new']!r}", _token(plan),
                      *_sorted_moves(plan["moves"], _positions()))


def unfinished() -> list[Unfinished]:
    return [found for found in (_location(), _printer()) if found is not None]


def running() -> bool:
    """A rename or another inventory change holds the inventory lock, here or in another process."""
    if not inventory._LOCK.acquire(blocking=False):
        return True
    inventory._LOCK.release()
    return False


def discard(kind: str, token: str) -> tuple[Unfinished, str | None]:
    """Forget the plan of `kind` that `token` names; where the copy of an unreadable printer plan is. Changed when a
    rename is running or the plan is another one. The inventory lock comes before the registry's, as in a rename."""
    if kind not in KINDS or not inventory._LOCK.acquire(blocking=False):
        raise Changed("a rename or another inventory change is running; try again when it has ended")
    try:
        found = _location() if kind == "location" else _printer()
        if found is None or found.token != token:
            raise Changed("the unfinished rename changed; look at it again")
        if kind == "printer":
            return found, registry.discard_slot_rename()
        storage.set_rename_plan(None, finishing=storage.rename_plan())
        return found, None
    finally:
        inventory._LOCK.release()
