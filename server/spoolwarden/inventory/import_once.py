"""Add the spools of an imported file once, however often and by whichever client the import is asked.

Responsibility: the Hub knows an import by what is in the file. The split of a file's items into parts of PART spools, each
one save of `save_replay` under an id made from that content, so no record and no lock holds the whole file; what is left
of an earlier try (`status`); making what is missing (`add`); and the sentence of a stopped import. A whole import is
made again only when the person says so: that is the next `turn`, with ids of its own. All clients share one SCOPE, so
that any of them finishes what another began. The stops inside a part are `save_replay`'s.

How to extend in 2 steps:
1. Change what a part is in `parts`; what tells two files apart is `file_mark`.
2. Add a stop to `Stopped` with its sentence in strings/en.json, and a test in `tests/test_import_once.py`."""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from uuid import UUID, uuid5

from .. import datastore_mode, event_sink
from ..inventory_client import InventoryError
from ..profiles.errors import ProfileError
from ..station.page import say
from . import save_records as records, save_replay
from . import AddFailed, AddResult, ItemsInvalid

PART = 50  # the spools of one save of an import
MOST = 10000  # the spools of one file at most: more are refused before the parts are asked about
SCOPE = "csv-import"  # the sender of every import's ids, whichever client asked
SPACE = UUID("1f0b7c4e-9a2d-4f57-8d4b-2c6a5e0b9d31")  # the name space the ids of the saves are made in
OVER = ("partly", "lost", "replaced", save_replay.GIVEN_UP)  # outcomes after which an import can never be finished
NEEDS_WORD = ("whole", "old", "ended", "changed")  # states of an import in which a repeat adds nothing by itself


@dataclass
class Known:
    """What is left of the newest try to import a file."""

    turn: int = 0  # 0 for the first import, one more for each that was asked for on purpose
    # new, open (can be finished), whole, old (no longer known in detail), ended (cannot be finished), changed (the
    # inventory was replaced, or lacks spools that were made: it was put back to an earlier state)
    state: str = "new"
    date: str = ""  # the day and time this try began; empty when its record is gone
    have: dict[int, list[int]] = field(default_factory=dict)  # by part, the spools of it that are in the inventory
    done: set[int] = field(default_factory=set)  # the parts that were made whole, whatever happened to their spools since
    todo: list[int] = field(default_factory=list)  # the parts to save: missing, or made and not yet written up

    @property
    def there(self) -> int:
        return sum(len(ids) for ids in self.have.values())


class Stopped(Exception):
    """An import did not end with all its spools. `code` names the case; the text is for the person."""

    def __init__(self, code: str, items: list[dict], rows: list[int], known: Known, *, reason: str = "",
                 uncounted: bool = False, unsure: bool = False):
        self.code = code  # the case
        self.spool_ids = [i for n in sorted(known.have) for i in known.have[n]]  # the spools that are there
        of_row = by_item(items, known.have)
        self.rows_added = [{"n": rows[i], "count": items[i]["count"], "spool_ids": ids}  # the same by file row
                           for i, ids in enumerate(of_row) if ids]
        row = _first_missing(items, rows, known)
        self.row_unknown = row if uncounted or unsure else None  # a row of which a spool more may be there
        reason = (reason or say("csv_import_no_answer")).rstrip(".")
        made = len(self.spool_ids)
        total = sum(it["count"] for it in items)
        if uncounted and code == "csv_import_stopped":
            code = "csv_import_at_least"
        super().__init__(say(code, made=made, total=total, row=row, reason=reason))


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


def by_item(items: list[dict], have: dict[int, list[int]]) -> list[list[int]]:
    """The spools of each item, from the spools of each part."""
    out: list[list[int]] = [[] for _ in items]
    for number, part in enumerate(parts(items)):
        ids = list(have.get(number, []))
        for place, piece in part:
            out[place] += ids[:piece["count"]]
            ids = ids[piece["count"]:]
    return out


def _first_missing(items: list[dict], rows: list[int], known: Known) -> int:
    """The file's row of the first spool that was never made."""
    for number, part in enumerate(parts(items)):
        if number in known.done:
            continue
        left = len(known.have.get(number, []))
        for place, piece in part:
            left -= piece["count"]
            if left < 0:
                return rows[place]
    return rows[-1]


def file_mark(items: list[dict]) -> str:
    """What tells the spools of one file from those of another."""
    return records.digest(["import", items])


def _save_id(mark: str, turn: int, number: int) -> str:
    return str(uuid5(SPACE, f"{mark} {turn} {number}"))


def _trace(sm, mark: str, turn: int, number: int):
    return save_replay.trace(sm, save_id=_save_id(mark, turn, number), scope=SCOPE)


def status(sm, items: list[dict], *, again: bool = False) -> Known:
    """What the newest try to import these items left. `again`: the person asks to add a file that was imported before,
    so a try that is over is answered with the next one. Nothing is made. SaveUnsupported: the inventory keeps no marks."""
    save_replay.require_marks(sm)
    mark, turn = file_mark(items), 0
    while True:                                 # a try begins with its first part
        rec, finished, marks, _ = _trace(sm, mark, turn + 1, 0)
        if rec is None and not finished and not marks:
            break
        turn += 1
    known = Known(turn=turn)
    over = unknown = changed = False
    split = parts(items)
    for number, part in enumerate(split):
        want = sum(it["count"] for _, it in part)
        rec, finished, marks, replaced = _trace(sm, mark, turn, number)
        if marks:
            known.have[number] = [m["id"] for m in sorted(marks, key=lambda m: m["number"])]
        if not known.date and rec is not None:
            known.date = datetime.datetime.fromisoformat(rec["at"]).astimezone().strftime("%Y-%m-%d %H:%M")
        if rec is not None:
            unwritten = rec["phase"] == records.PLANNED
            if replaced or save_replay.gone(rec, marks):    # spools are archived, never deleted: a lost one was not made yet
                changed = True
            elif rec["outcome"] in OVER:
                over = True
            elif not unwritten or len(marks) == want:
                known.done.add(number)
            if rec["phase"] != records.CLOSED and not (over or changed):
                known.todo.append(number)
        elif len(marks) == want:
            known.done.add(number)
        elif finished:
            unknown = True
        elif marks:
            over = True
        else:
            known.todo.append(number)
    if changed:
        known.state = "changed"
    elif over:
        known.state = "ended"
    elif unknown:
        known.state = "old"
    elif len(known.done) == len(split):
        known.state = "whole"
    elif known.have or known.done:
        known.state = "open"
    if again and known.state in NEEDS_WORD:
        return Known(turn=turn + 1, todo=list(range(len(split))))
    return known


def add(sm, items: list[dict], rules: dict, rows: list[int],
        known: Known) -> list[tuple[list[tuple[int, dict]], AddResult, list[int]]]:
    """Save the parts in `known.todo`: [(a part, its result, the spools this call made)]. `rows`: the file's row of each
    item."""
    mark, split = file_mark(items), parts(items)
    done: list[tuple[list[tuple[int, dict]], AddResult, list[int]]] = []

    def stopped(code: str, number: int, error: Exception, reason: str = "") -> Stopped:
        uncounted = False
        try:                                    # what is there now, not what was last seen
            known.have[number] = [m["id"] for m in _trace(sm, mark, known.turn, number)[2]]
        except (save_replay.SaveError, InventoryError, datastore_mode.DatastoreRefused):
            uncounted = True
            known.have[number] = max(known.have.get(number, []), list(getattr(error, "spool_ids", [])), key=len)
        cause = error.__cause__ or error
        return Stopped(code, items, rows, known, reason=reason, uncounted=uncounted,
                       unsure=bool(getattr(cause, "unsure", False)))

    with event_sink.batch_scope():
        for number in known.todo:
            part = split[number]
            made_now: list[int] = []
            try:
                result = save_replay.save_once(sm, [dict(it) for _, it in part], rules, None, scope=SCOPE,
                                               save_id=_save_id(mark, known.turn, number), part_of=mark,
                                               made_now=made_now)
            except save_replay.SaveUnsupported:
                raise
            except (save_replay.SaveLost, save_replay.SaveGivenUp, save_replay.SaveReplaced) as e:
                raise stopped("csv_import_gone", number, e) from e
            except save_replay.SavePartly as e:
                raise stopped("csv_import_partly", number, e, e.values.get("reason", "")) from e
            except save_replay.SaveError as e:
                cause = e.__cause__
                raise stopped("csv_import_stopped", number, e,
                              e.values.get("reason") or (save_replay._reason(cause) if cause else "")) from e
            except (ItemsInvalid, ProfileError) as e:
                if not known.there:             # nothing of the file is there: as an import without an id answers
                    if isinstance(e, ItemsInvalid):
                        e.problems = [{**p, "item": part[p["item"]][0]} if isinstance(p.get("item"), int) else p
                                      for p in e.problems]
                    raise
                problems = getattr(e, "problems", None)
                raise stopped("csv_import_stopped", number, e,
                              problems[0]["message"] if problems else str(e)) from e
            except (AddFailed, InventoryError, datastore_mode.DatastoreRefused) as e:
                if not known.there:
                    raise
                raise stopped("csv_import_stopped", number, e, save_replay._reason(e.__cause__ or e)) from e
            known.have[number] = list(result.spool_ids)
            known.done.add(number)
            done.append((part, result, made_now))
    return done
