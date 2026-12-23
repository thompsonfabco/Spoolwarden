"""Add the spools of an imported file once, however often the import is asked and wherever it stops.

Responsibility: the split of a file's items into parts of PART spools, each one save of `save_replay` under an id made from
the import's id, so no record and no lock holds the whole file; how many of a file's spools are there; the sentence of a
stopped import; and the id the command line uses, which has no client that could keep one. The stops inside a part are
`save_replay`'s.

How to extend in 2 steps:
1. Change what a part is in `parts`; what tells two files apart is `file_mark`.
2. Add a stop to `Stopped` with its sentence in strings/en.json, and a test in `tests/test_import_once.py`."""
from __future__ import annotations

import itertools
from uuid import UUID, uuid5

from .. import datastore_mode, event_sink, save_identity
from ..inventory_client import InventoryError
from ..station.page import say
from . import save_records as records, save_replay
from . import AddFailed, AddResult

PART = 50  # the spools of one save of an import
SCOPE = "csv-import"  # the sender of the ids that a client chose
CLI_SCOPE = "csv-import-cli"  # the sender of the command line's ids
CLI_SPACE = UUID("1f0b7c4e-9a2d-4f57-8d4b-2c6a5e0b9d31")  # the name space the command line's ids are made in
OVER = ("partly", "lost", "replaced", save_replay.GIVEN_UP)  # outcomes after which an import can never be finished


class Stopped(Exception):
    """An import with an id did not end with all its spools. `code` names the case; the text is for the person."""

    def __init__(self, code: str, spool_ids: list[int], total: int, row: int, reason: str = ""):
        self.code, self.spool_ids = code, spool_ids  # the case, and the spools of the file that are there
        reason = (reason or say("csv_import_no_answer")).rstrip(".")
        super().__init__(say(code, made=len(spool_ids), total=total, row=row, reason=reason))


def parts(items: list[dict]) -> list[list[tuple[int, dict]]]:
    """The items in file order as parts of PART spools: [(the item's place in `items`, the item or a piece of it)]."""
    out: list[list[tuple[int, dict]]] = []
    room = 0
    for place, item in enumerate(items):
        left = item["count"]
        while left:
            if not room:
                out.append([])
                room = PART
            take = min(left, room)
            out[-1].append((place, {**item, "count": take}))
            left, room = left - take, room - take
    return out


def file_mark(items: list[dict]) -> str:
    """What tells the spools of one file from those of another."""
    return records.digest(["import", items])


def _save_id(import_id: str, number: int) -> str:
    return str(uuid5(UUID(save_identity.save_id(import_id)), f"part {number}"))


def made(sm, items: list[dict], *, import_id: str, scope: str = SCOPE) -> int:
    """How many spools of this import are in the inventory. SaveUnsupported: the inventory keeps no marks."""
    mark = file_mark(items)
    return sum(save_replay.made_of(sm, [it for _, it in part], save_id=_save_id(import_id, n), scope=scope, part_of=mark)
               for n, part in enumerate(parts(items)))


def add(sm, items: list[dict], rules: dict, rows: list[int], *, import_id: str, scope: str = SCOPE,
        theirs: bool = False) -> list[tuple[list[tuple[int, dict]], AddResult]]:
    """Make what is missing of the file's spools: [(a part, its result)]. `rows`: the file's row of each item."""
    mark, total = file_mark(items), sum(it["count"] for it in items)
    done: list[tuple[list[tuple[int, dict]], AddResult]] = []
    ids: list[int] = []

    def stopped(code: str, more=(), reason: str = "") -> Stopped:
        there = [*ids, *more]
        left = len(there)
        row = next((rows[i] for i, it in enumerate(items) if (left := left - it["count"]) < 0), rows[-1])
        return Stopped(code, there, total, row, reason)

    with event_sink.batch_scope():
        for number, part in enumerate(parts(items)):
            try:
                result = save_replay.save_once(sm, [dict(it) for _, it in part], rules, None, scope=scope,
                                               save_id=_save_id(import_id, number), part_of=mark, theirs=theirs)
            except save_replay.SaveUnsupported:
                raise
            except save_replay.SaveConflict as e:
                raise stopped("csv_import_changed") from e
            except (save_replay.SaveLost, save_replay.SaveGivenUp, save_replay.SaveReplaced) as e:
                raise stopped("csv_import_gone", e.spool_ids) from e
            except save_replay.SavePartly as e:
                raise stopped("csv_import_partly", e.spool_ids, e.values.get("reason", "")) from e
            except save_replay.SaveError as e:
                cause = e.__cause__
                raise stopped("csv_import_stopped", e.spool_ids,
                              e.values.get("reason") or (save_replay._reason(cause) if cause else "")) from e
            except (AddFailed, InventoryError, datastore_mode.DatastoreRefused) as e:
                if not ids:
                    raise           # nothing of the file is there: as an import without an id answers
                raise stopped("csv_import_stopped", reason=save_replay._reason(e.__cause__ or e)) from e
            ids += result.spool_ids
            done.append((part, result))
    return done


def command_line_id(sm, items: list[dict]) -> tuple[str, bool] | None:
    """(the id the command line imports this file under, whether it was imported before). The id of an import that stopped
    is found again, so the same command finishes it; after one that is over, the next one has an id of its own. None: the
    records of saves cannot be read here, and the import goes without an id."""
    mark, last = file_mark(items), len(parts(items)) - 1
    before = False
    try:
        for turn in itertools.count():
            import_id = str(uuid5(CLI_SPACE, f"{mark} {turn}"))
            over = False
            for number in range(last + 1):
                key = records.key_of(CLI_SCOPE, _save_id(import_id, number))
                rec = records.load(key)
                over = (records.is_finished(key) if rec is None else
                        rec["outcome"] in OVER or (number == last and rec["phase"] != records.PLANNED))
                if over or rec is None:
                    break
            if not over:
                return import_id, before
            before = True
    except Exception:  # noqa: BLE001 - e.g. no right to the database's key: the import works as before
        return None
