"""Tell a print that its printer reports once more from a new one.

Responsibility: the last print of each printer and whether its end was settled (`usage/last-print.json`, so a restart of
the Hub knows it too). It does not settle anything: `usage.Tracker` asks it at a print's start and end.

How to extend in 2 steps:
1. A printer report has another field that names a print: add it to `IDS`.
2. Add the case to `tests/test_print_settlement_rows.py`, with a reconnect and a restart.

A printer says RUNNING and FINISH; only a cloud print also has ids of its own (a LAN, card or touchscreen print says "0").
So what decides is whether a start was seen after the last settled end: the printer said it was idle or preparing, while
the Hub listened. A print without one, of the same file and plate, is either the last one reported again after a reconnect
or restart, or a second one that started while nobody listened. With the same id it is the same print (`SAME`), with two
ids it is another, and with none nobody can say (`UNSURE`)."""
from __future__ import annotations

import logging
import re
from pathlib import Path

from .. import datastore_mode, operational_state
from . import usage

log = logging.getLogger(__name__)  # this module's logger

FILE = "last-print.json"  # in the printer's usage folder
LEFT_FILE = re.compile(re.escape(FILE) + r"\.\w+\.tmp")  # what a stop in the middle of a write leaves
IDS = ('task_id', 'subtask_id')  # the report's fields that name a print; "0" or "" names none
STARTING = {'PREPARE', 'SLICING'}  # states a printer has only before a print runs
SAME = 'same'  # the last print, reported again
UNSURE = 'unsure'  # the last print reported again, or a second one of the same file


def identity(report: dict, job: dict) -> dict:
    """What the printer says a print is."""
    ids = {k: str(report.get(k) or '').strip() for k in IDS}
    return {'job': job['subtask'], 'plate': job['plate'], **{k: v if v != '0' else '' for k, v in ids.items()}}


class LastPrint:
    """One printer's last print. The caller serializes the calls."""

    def __init__(self, serial: str):
        self._path: Path = usage._dir(serial) / usage.DIR / FILE
        self._serial = serial
        self._known: dict | None = None  # its identity with `settled`
        self._is_read = False  # the file was read, or what it says is out of date
        self._is_saved = True  # the file says what `_known` says
        self._said: str | None = None  # the trouble with the file that was logged last

    def _say(self, problem) -> None:
        if str(problem) != self._said:
            self._said = str(problem)
            log.warning("usage: printer %s: the note of its last print: %s", self._serial, problem)

    def refresh(self) -> None:
        """Read or write the file when that is still due; called with every report, so a short trouble ends by itself."""
        try:
            if not self._is_read:
                self._read()
            elif not self._is_saved:
                datastore_mode.guard_store("I27", self._path)
                operational_state.write(self._path, self._known)
                self._is_saved, self._said = True, None
        except (OSError, ValueError, RecursionError, datastore_mode.DatastoreRefused) as e:
            self._say(e)

    def _read(self) -> None:
        datastore_mode.guard_store("I27", self._path)
        if self._path.parent.is_dir():
            for left in self._path.parent.iterdir():
                if LEFT_FILE.fullmatch(left.name):
                    left.unlink(missing_ok=True)
        known = operational_state.read(self._path, None)
        if known is not None and not _is_sound(known):
            raise ValueError("it is damaged")
        self._known, self._is_read = known, True

    def _note(self, what: dict, settled: bool) -> None:
        known = {**what, 'settled': settled}
        if known != self._known or not self._is_read:
            self._known, self._is_read, self._is_saved = known, True, False
            self.refresh()

    def running(self, what: dict, first: bool, before: str | None, state: str) -> None:
        """The printer says `what` runs. `first`: in the first report of a connection; `before`: the state before it."""
        seen = not first and before not in usage.ACTIVE and (before not in usage.TERMINAL or state in STARTING)
        if seen or (self._known is not None and not self._known['settled']):
            self._note(what, settled=False)

    def ended(self, what: dict) -> str | None:
        """The print ended. None: settle it. SAME or UNSURE: see the module's docstring."""
        last = self._known
        if not self._is_read:
            return UNSURE  # it may be the one that the unreadable file names
        if last is None or not last['settled'] or any(last[k] != what[k] for k in ('job', 'plate')):
            return None
        pairs = [(last[k], what[k]) for k in IDS if last[k] and what[k]]
        if any(one != other for one, other in pairs):
            return None
        return SAME if pairs else UNSURE

    def settled(self, what: dict) -> None:
        """Its end is in the Hub's hands now (its plan is stored or kept)."""
        self._note(what, settled=True)


def _is_sound(known) -> bool:
    return (isinstance(known, dict) and type(known.get('settled')) is bool
            and all(isinstance(known.get(k), str) for k in ('job', *IDS)) and isinstance(known.get('plate'), (str, type(None))))
