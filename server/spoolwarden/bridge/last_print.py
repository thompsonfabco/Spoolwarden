"""Tell a print that its printer reports once more from a new one.

Responsibility: the last print of each printer and whether its end was settled (`usage/last-print.json`, so a restart of
the Hub knows it too). It does not settle anything: `usage.Tracker` asks it at a print's start and end, and
`settlement` sends nothing for a print before this note of it is on disk (`save`).

How to extend in 2 steps:
1. A printer report has another field that names a print: add it to `IDS`.
2. Add the case to `tests/test_print_settlement_rows.py`, with a reconnect and a restart.

A printer says RUNNING and FINISH; only a cloud print also has ids of its own (a LAN, card or touchscreen print says "0").
So what decides is whether a start was seen after the last settled end: the printer said that it was preparing. When it
said only that it was idle, the next print is new too, unless it has the id of the last one (`UNSURE`). The note keeps
both, also over a restart. A print without either is either the last one reported again after a reconnect
or restart, or a second one that started while nobody listened. With the same id it is the same print (`SAME`), but with
another file or plate nobody can say (`UNSURE`): a report can still have the id of the print before. With two ids it is
another. Without an id another file or plate is another print, and else nobody can say (`UNSURE`), also when
one of the two reports names no plate. A report that may be a repeat does not replace the reports before it: the note has
the `print_id` of each, because what one of them took off counts for all. When the first one took nothing off, the note
also has the spools that were in the printer then (`remember`): a later report may find others there."""
from __future__ import annotations

import logging
import re
import threading
from pathlib import Path

from .. import datastore_mode, moved_store, operational_state
from . import usage

log = logging.getLogger(__name__)  # this module's logger

FILE = "last-print.json"  # in the printer's usage folder
LEFT_FILE = re.compile(re.escape(FILE) + r"\.\w+\.tmp")  # what a stop in the middle of a write leaves
IDS = ('task_id', 'subtask_id')  # the report's fields that name a print; "0" or "" names none
STARTING = {'PREPARE', 'SLICING'}  # states a printer has only before a print runs
IDLE = 'IDLE'  # the state in which no print runs
SAME = 'same'  # the last print, reported again
UNSURE = 'unsure'  # the last print reported again, or a second one of the same file
_notes: dict[Path, LastPrint] = {}  # the note each printer's tracker uses now, by its file


def save(serial: str) -> None:
    """Put the printer's note on disk if it is not there yet; raises what keeps it from being written."""
    note = _notes.get(_file(serial))
    if note is not None:
        note.save()


def remember(serial: str, print_id: str, spools: dict | None) -> None:
    """Keep which spools the printer had when nothing was written for the first report of its last print."""
    note = _notes.get(_file(serial))
    if note is not None and spools is not None:
        note.remember(print_id, spools)


def spools(serial: str, print_id: str) -> dict | None:
    """What `remember` kept for this first report; None when nobody knows."""
    note = _notes.get(_file(serial))
    return note.spools(print_id) if note is not None else None


def _file(serial: str) -> Path:
    return usage._dir(serial) / usage.DIR / FILE


def identity(report: dict, job: dict) -> dict:
    """What the printer says a print is."""
    ids = {k: str(report.get(k) or '').strip() for k in IDS}
    return {'job': job['subtask'], 'plate': job['plate'], **{k: v if v != '0' else '' for k, v in ids.items()}}


class LastPrint:
    """One printer's last print. The tracker serializes its calls; `save`, `remember` and `spools` come from another thread."""

    def __init__(self, serial: str):
        self._path = _file(serial)
        self._serial = serial
        self._lock = threading.RLock()  # guards what follows
        self._known: dict | None = None  # its identity with `settled`, the `print_id` it was settled under, the `earlier` ones, `unsure`, `idle` and `spools`
        self._is_read = False  # the file was read, or what it says is out of date
        self._is_saved = True  # the file says what `_known` says
        self._said: str | None = None  # the trouble with the file that was logged last
        _notes[self._path] = self

    def _say(self, problem) -> None:
        if str(problem) != self._said:
            self._said = str(problem)
            log.warning("usage: printer %s: the note of its last print: %s", self._serial, problem)

    def refresh(self) -> None:
        """Read or write the file when that is still due; called with every report, so a short trouble ends by itself."""
        try:
            with self._lock:
                if not self._is_read:
                    self._read()
            self.save()
        except (OSError, ValueError, RecursionError, datastore_mode.DatastoreRefused) as e:
            self._say(e)

    def save(self) -> None:
        with self._lock:
            if not self._is_saved and moved_store.in_database("I27"):
                # ENTERPRISE_PG: no file; the note is a row of the Hub's table (0071), so a restart knows it too
                from . import usage_state
                from ..enterprise.store.inventory_repo.hub_state import LAST_PRINT

                usage_state.put(LAST_PRINT, self._serial, "", self._known)
                self._is_saved, self._said = True, None
            if not self._is_saved:
                datastore_mode.guard_store("I27", self._path)
                operational_state.write(self._path, self._known)
                self._is_saved, self._said = True, None

    def _read(self) -> None:
        if moved_store.in_database("I27"):     # ENTERPRISE_PG: the note's row; a database that does not answer
            from . import usage_state          # raises, and the note stays unread (an unsure print, never a new one)
            from ..enterprise.store.inventory_repo.hub_state import LAST_PRINT

            known = usage_state.get(LAST_PRINT, self._serial)
            if known is not None and not _is_sound(known):
                raise ValueError("it is damaged")
            self._known, self._is_read = known, True
            return
        datastore_mode.guard_store("I27", self._path)
        if self._path.parent.is_dir():
            for left in self._path.parent.iterdir():
                if LEFT_FILE.fullmatch(left.name):
                    left.unlink(missing_ok=True)
        known = operational_state.read(self._path, None)
        if known is not None and not _is_sound(known):
            raise ValueError("it is damaged")
        self._known, self._is_read = known, True

    def _note(self, what: dict, settled: bool, print_id: str = '', earlier: list[str] | None = None,
              unsure: bool = False) -> None:
        known = {**what, 'settled': settled, 'print_id': print_id, 'earlier': earlier or [], 'unsure': unsure, 'idle': False}
        with self._lock:
            if earlier and self._is_read and self._known is not None and 'spools' in self._known:
                known['spools'] = self._known['spools']
            if known == self._known and self._is_read:
                return
            self._known, self._is_read, self._is_saved = known, True, False
        self.refresh()

    def remember(self, print_id: str, spools: dict) -> None:
        with self._lock:
            if not self._is_first(print_id) or 'spools' in self._known:
                return
            self._known, self._is_saved = {**self._known, 'spools': spools}, False
        self.refresh()

    def spools(self, print_id: str) -> dict | None:
        with self._lock:
            return self._known.get('spools') if self._is_first(print_id) else None

    def _is_first(self, print_id: str) -> bool:
        """The last print, as far as the note goes back, begins with this report."""
        known = self._known
        return bool(print_id and self._is_read and known and known['settled']
                    and [*known['earlier'], known['print_id']][0] == print_id)

    def running(self, what: dict, first: bool, before: str | None, state: str) -> None:
        """The printer says `what` runs. `first`: in the first report of a connection; `before`: the state before it."""
        if state in STARTING:
            self._open(what)
        elif not (first or before in usage.ACTIVE or before in usage.TERMINAL):
            self.idle()

    def idle(self) -> None:
        """The printer says that no print runs: the next one is new, unless it has the id of the last one."""
        with self._lock:
            if not self._is_read:       # nobody knows the last one, so any id can be its id
                self._known = {'job': '', 'plate': None, **dict.fromkeys(IDS, ''), 'settled': True, 'print_id': '', 'earlier': [],
                               'unsure': True}
            elif self._known is None or not self._known['settled'] or self._known['idle']:
                return
            self._known, self._is_read, self._is_saved = {**self._known, 'idle': True}, True, False
        self.refresh()

    def _open(self, what: dict) -> None:
        if not self._is_read or (self._known is not None and self._known['settled']):
            self._note(what, settled=False)

    def ended(self, what: dict) -> tuple[str | None, list[str]]:
        """The print ended. (None: settle it; SAME or UNSURE: see the module's docstring, the `print_id` of every report
        before this one that may be of the same print, oldest first; "" for one that nobody knows)."""
        again = self._again(what)
        if not again:
            return None, []
        return again, [*self._known['earlier'], self._known['print_id']] if self._is_read else ['']

    def _again(self, what: dict) -> str | None:
        last = self._known
        if not self._is_read:
            return UNSURE  # it may be the one that the unreadable file names
        if last is None or not last['settled']:
            return None
        pairs = [(last[k], what[k]) for k in IDS if last[k] and what[k]]
        if any(one != other for one, other in pairs):
            return None
        if last['idle']:
            is_unknown = not last['job'] and any(what[k] for k in IDS)
            return UNSURE if pairs or is_unknown else None
        other_plate = last['plate'] and what['plate'] and last['plate'] != what['plate']    # a report may lack it
        is_other = last['job'] != what['job'] or other_plate
        if pairs:                       # after a doubt the same id can be that of either print
            return UNSURE if is_other or last['unsure'] else SAME
        return None if is_other else UNSURE

    def settled(self, what: dict, print_id: str, earlier: list[str]) -> None:
        """Its end is in the Hub's hands now (its plan is stored or kept). `earlier`: as `ended` gave it."""
        unsure = bool(earlier) and self._again(what) == UNSURE
        self._note(what, settled=True, print_id=print_id, earlier=earlier, unsure=unsure)


def _is_sound(known) -> bool:
    return (isinstance(known, dict) and all(type(known.get(k)) is bool for k in ('settled', 'unsure', 'idle'))
            and all(isinstance(known.get(k), str) for k in ('job', 'print_id', *IDS)) and isinstance(known.get('plate'), (str, type(None)))
            and is_ids(known.get('earlier')) and _are_spools(known.get('spools', {})))


def _are_spools(value) -> bool:
    """Spools by their place, as `usage.spools_in` gives them."""
    return (isinstance(value, dict) and all(isinstance(here, list) for here in value.values())
            and all(isinstance(x, dict) and 'used_weight' in x for here in value.values() for x in here))


def is_ids(value) -> bool:
    """A list of print ids, as `LastPrint.ended` gives it."""
    return isinstance(value, list) and all(isinstance(x, str) for x in value)
