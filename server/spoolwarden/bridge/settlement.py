"""Settle the filament of one ended print exactly once, across a stop of the Hub at any point.

Responsibility: the plan file of a print (`usage/settle-<print_id>.json`), the state of each deduction in it, what may be
sent again after a stop, and what waits for the owner. It does not work out what a print used (`usage.settle` does) and
does not own the month files (`usage._write_line` writes them).

How to extend in 2 steps:
1. Add the row state to the constants below and say in `advance` what a stop in that state means.
2. Add the case to `tests/test_print_settlement.py`, with a real process stop and two restarts.

A row's states: `planned` (never sent) -> `sending` (marked on disk before the request leaves) -> `confirmed` (the
inventory answered with the spool), `refused` (it answered with a definite refusal) or `uncertain` (no answer that says
which). A row that starts as `uncertain` was never sent; its `why` says what the Hub does not know. `noted` rows have
nothing to send. A final row is written to the month file once (`logged`), and a confirmed one gets its `usage.recorded`
event once (`published`); then the plan file goes. The rule for every doubt: nothing is sent.
All sends happen under `inventory._LOCK`, which other processes share.

Nothing is sent before its plan is stored. A print whose plan cannot be stored is kept in memory (`keep`), shown as not
saved and tried again; a stop before that loses it, so its amounts are in the Hub's log. A damaged plan file is set aside
and stops only itself."""
from __future__ import annotations

import contextlib
import dataclasses
import logging
import math
import os
import re
import threading
import uuid
from pathlib import Path

from .. import config, datastore_mode, demo, event_sink, inventory_database, operational_state, safe_fs
from ..inventory_client import MAINTENANCE_CODE, InventoryError
from ..inventory_identity import observation
from ..inventory_port import inventory_provider
from . import last_print, registry, usage, usage_ledger, usage_state

log = logging.getLogger(__name__)  # this module's logger

VERSION = 1  # the plan file format this code reads and writes
PLAN_FILE = re.compile(r"settle-([0-9a-f]{32})\.json")  # a print's plan file in its printer's usage folder
ASIDE_FILE = re.compile(PLAN_FILE.pattern + r"\.unreadable(?:\.\d)?")  # a damaged one that was set aside
LEFT_FILE = re.compile(PLAN_FILE.pattern + r"\.\w+\.tmp")  # what a stop in the middle of a write leaves
PLANNED = 'planned'  # never sent
SENDING = 'sending'  # marked before the request leaves; after a stop nobody knows whether it arrived
UNCERTAIN = 'uncertain'  # sent or not, nobody can say: it waits for the owner
CONFIRMED = 'confirmed'  # the grams are off the spool
REFUSED = 'refused'  # the inventory said no, so nothing was written
NOTED = 'noted'  # nothing to send (logged only, no spool, an error before the deduction)
FINAL = (CONFIRMED, REFUSED, NOTED)  # the states that go to the month file
SENT = (SENDING, UNCERTAIN, CONFIRMED)  # the states of a row whose request left
DEFINITE_REFUSALS = (400, 401, 403, 404, 405, 409, 422)  # answers that say the inventory did not change
BACKEND_REFUSED = "spoolman_failed"  # the stored error of a deduction the inventory refused
PRICE_FIELDS = ('price_amount', 'price_weight_g', 'price_currency', 'price_source')  # only a deducted row keeps a price
SAME_GRAMS = 0.005  # two weights this close are the same one (the smallest deduction is 0.01 g)
CANNOT_STORE = (OSError, datastore_mode.DatastoreRefused)  # a full disk, a folder without the right, a refusing mode
OTHER_SPOOL = 'other_spool'  # why the owner is asked: the spool in the slot may not be the one the print used
REPEATED = 'print_repeated'  # why the owner is asked, and the error of an entry that counts for no print: it was reported before
REASONS = (OTHER_SPOOL, REPEATED)  # what `why` of a row can be
KEPT_ROWS = 1000  # entries kept in memory at most while their plans cannot be stored


@dataclasses.dataclass(frozen=True)
class Kept:
    """An ended print that is only in memory, because its plan cannot be stored."""
    serial: str  # its printer
    plan: dict  # its plan
    path: Path  # where the plan belongs; the problem is noted under it
    job: dict | None  # what the printer reported, to work the amounts out; None when they are known
    size: int  # the entries it counts for in KEPT_ROWS


_active: set[str] = set()  # print ids this process is settling now: recovery leaves them alone
_kept: dict[str, Kept] = {}  # the prints that are only in memory by print id, in the order they ended
_storing: dict[str, Kept] = {}  # kept prints that this process has stored and carries out now, so the list still has them
_active_lock = threading.Lock()  # guards _active, _kept and _storing
_unread = [0]  # ENTERPRISE_PG: how often the Hub's table could not be read; a change during `recover` means "try again"


# ---------------------------------------------------------------- the plan file

def _path(serial: str, print_id: str) -> Path:
    return usage._dir(serial) / usage.DIR / f"settle-{print_id}.json"


def _save(serial: str, plan: dict) -> None:
    """Write the plan so that it survives a power loss: the file, then its folder entry. Without the folder's fsync the
    rename could be lost and `sending` would read as `planned` again. Windows has no folder to flush; flushing the
    renamed file is what it offers, and on both systems the spool's own weight is checked before any resume."""
    if usage_ledger.active():  # no plan file: the plan is a row of the Hub's own table (0071), from `begin` on
        usage_state.put_plan(serial, plan)
        return
    path = _path(serial, plan['print_id'])
    datastore_mode.guard_store("I27", path)
    operational_state.write(path, plan)
    if os.name == "nt":
        inventory_database.fsync_file(path)
    else:
        safe_fs.fsync_dir(path.parent)


def _remove(serial: str, plan: dict) -> None:
    if usage_ledger.active():
        usage_state.drop_plan(serial, plan['print_id'])
        return
    path = _path(serial, plan['print_id'])
    datastore_mode.guard_store("I27", path)
    if path.parent.is_dir():
        path.unlink(missing_ok=True)
        safe_fs.fsync_dir(path.parent)


def _load(path: Path) -> dict | None:
    """A plan file's content; None for one that is gone, damaged or of a newer format. Such a file is noted and nothing
    is sent for it. `_tidy` sets a damaged one aside; one that a newer release wrote, or that cannot be read now, stays."""
    if usage_ledger.active():
        return _load_row(path)
    datastore_mode.guard_store("I27", path)
    try:
        plan = operational_state.read(path, None)
    except OSError as e:
        usage._report(path, f"cannot read this print's settlement: {e}")
        return None
    except (ValueError, RecursionError) as e:
        usage._report(path, f"this print's settlement is damaged ({e}); nothing is sent for it")
        return None
    if plan is None:
        return None
    if _is_newer(plan):
        usage._report(path, "this print's settlement is from a newer release; nothing is sent for it")
        return None
    if not _is_sound(plan) or path.name != f"settle-{plan['print_id']}.json":
        usage._report(path, "this print's settlement is damaged; nothing is sent for it")
        return None
    return plan


def _load_row(path: Path) -> dict | None:
    """`_load` in ENTERPRISE_PG: the plan's row of the Hub's table, checked as a file is."""
    name = PLAN_FILE.fullmatch(path.name)
    if not name:
        return None
    try:
        plan = usage_state.plan(name[1])
    except OSError as e:
        _unread[0] += 1
        log.warning("usage: cannot read the settlement of print %s: %s", name[1], e)
        return None
    if plan is None:
        return None
    if _is_newer(plan):
        log.warning("usage: the settlement of print %s is from a newer release; nothing is sent for it", name[1])
        return None
    if not _is_sound(plan) or plan['print_id'] != name[1]:
        log.warning("usage: the settlement of print %s is damaged; nothing is sent for it", name[1])
        return None
    return plan


def _is_newer(plan) -> bool:
    return isinstance(plan, dict) and type(plan.get('v')) is int and plan['v'] > VERSION


def _is_sound(plan) -> bool:
    """The plan has everything the code below reads, each of its kind."""
    return (isinstance(plan, dict) and plan.get('v') == VERSION
            and all(isinstance(plan.get(k), str) for k in ('print_id', 'at', 'job', 'outcome'))
            and plan.get('again') in (None, last_print.SAME, last_print.UNSURE) and last_print.is_ids(plan.get('earlier', []))
            and isinstance(plan.get('rows', []), list) and all(_is_sound_row(row, plan['print_id']) for row in plan.get('rows', [])))


def _is_sound_row(row, print_id: str) -> bool:
    entry = row.get('entry') if isinstance(row, dict) else None
    if not isinstance(entry, dict) or row.get('state') not in (PLANNED, *SENT, REFUSED, NOTED):
        return False
    return (isinstance(row.get('id'), str) and usage.ENTRY_ID.fullmatch(row['id']) is not None and entry.get('id') == row['id']
            and entry.get('print_id') == print_id and row.get('why') in (None, *REASONS)
            and type(row.get('attempt')) is int and all(type(row.get(k)) is bool for k in ('logged', 'published'))
            and (row.get('used_before') is None or _is_number(row['used_before']))
            and all(isinstance(entry.get(k), str) for k in ('at', 'job'))
            and (row['state'] == NOTED or (type(entry.get('spool_id')) is int and _is_number(entry.get('grams'))
                                           and entry['grams'] > 0)))


def _names(serial: str, pattern: re.Pattern) -> list[str]:
    if usage_ledger.active():  # only plans, each a row of the Hub's table
        if pattern is not PLAN_FILE:
            return []
        try:
            return sorted(f"settle-{pid}.json" for pid in usage_state.plan_ids(serial))
        except OSError as e:    # as an unreadable folder: nothing is listed now, the next look tries again
            _unread[0] += 1
            log.warning("usage: printer %s: the stored settlements cannot be read: %s", serial, e)
            return []
    try:
        return sorted(n for n in os.listdir(usage._dir(serial) / usage.DIR) if pattern.fullmatch(n))
    except OSError:
        return []


def _plans(serial: str) -> list[dict]:
    """The printer's stored plans. One whose print is in memory is left out: the memory knows more."""
    folder, kept = usage._dir(serial) / usage.DIR, {k.plan['print_id'] for k in _all_kept()}
    found = [plan for plan in (_load(folder / n) for n in _names(serial, PLAN_FILE)
                               if PLAN_FILE.fullmatch(n)[1] not in kept) if plan is not None]
    return sorted(found, key=lambda plan: plan['at'])


def open_questions() -> list[dict]:
    """The entry of every deduction, of any printer, that waits for the owner's answer."""
    return [entry for serial in _serials() for entry in waiting(serial) if entry.get('error') == usage.UNCERTAIN]


def _serials() -> list[str]:
    """Every printer with a log, set up or not."""
    if usage_ledger.active():
        try:
            return usage_state.plan_printers()
        except OSError as e:
            _unread[0] += 1
            log.warning("usage: the stored settlements cannot be read: %s", e)
            return []
    root = demo.where(config.paths().state / "printers", "printers")
    if not root.is_dir():
        return []
    return [d.name for d in sorted(root.iterdir()) if d.is_dir() and registry.SERIAL.fullmatch(d.name)]


def _all_plans() -> list[tuple[str, dict]]:
    """(serial, plan) of every printer."""
    return [(serial, plan) for serial in _serials() for plan in _plans(serial)]


def _tidy() -> None:
    """Remove what a stop left of unfinished writes, and set the damaged plans aside under their own names. The caller
    holds `inventory._LOCK`; a print that is being settled without it is active, and its files are left alone."""
    if usage_ledger.active():
        return  # no files
    for serial in _serials():
        folder = usage._dir(serial) / usage.DIR
        for pattern in (LEFT_FILE, PLAN_FILE):
            for name in _names(serial, pattern):
                path = folder / name
                datastore_mode.guard_store("I27", path)
                try:
                    if _is_active({'print_id': pattern.fullmatch(name)[1]}):
                        continue
                    if pattern is LEFT_FILE:
                        path.unlink(missing_ok=True)
                    elif _is_damaged(path) and (aside := usage._set_aside(path, "I27")) is not None:
                        usage._forget(path)
                        usage._report(aside, "this print's settlement is damaged; kept aside, nothing is sent for it")
                except OSError as e:
                    log.warning("usage: %s cannot be tidied: %s", path, e)


def _is_damaged(path: Path) -> bool:
    if usage_ledger.active():
        return False  # a row that is not sound is reported and skipped when it is loaded (`_load_row`)
    datastore_mode.guard_store("I27", path)
    try:
        plan = operational_state.read(path, None)
    except (ValueError, RecursionError):
        return True
    return plan is not None and not _is_newer(plan) and not (
        _is_sound(plan) and path.name == f"settle-{plan['print_id']}.json")


def damaged() -> list[Path]:
    """The damaged plans, set aside or not yet, that wait for the owner's look (the Checks row)."""
    found = []
    for serial in _serials():
        folder = usage._dir(serial) / usage.DIR
        found += [folder / name for name in _names(serial, ASIDE_FILE)]
        found += [folder / name for name in _names(serial, PLAN_FILE) if _is_damaged(folder / name)]
    return found


# ---------------------------------------------------------------- prints that cannot be stored yet

def _all_kept() -> list[Kept]:
    with _active_lock:
        return list(_kept.values())


def kept_count() -> int:
    """How many ended prints are only in memory (the Checks row)."""
    return len(_all_kept())


def keep(serial: str, plan: dict, why, job: dict | None = None) -> None:
    """Hold a print whose plan cannot be stored, so that it is shown and tried again. Its amounts go to the log, the only
    place that has them when the Hub stops first. `job`: needed while the amounts are not known."""
    pid, path = plan['print_id'], _path(serial, plan['print_id'])
    size = len(plan.get('rows', [])) or 1
    with _active_lock:
        before = _kept.get(pid)
        room = size + sum(k.size for k in _kept.values() if k is not before) <= KEPT_ROWS
        if room:
            _kept[pid] = Kept(serial, plan, path, job, size)
        else:
            _kept.pop(pid, None)
    if before is None or (before.job is not None and job is None) or not room:
        for row in plan.get('rows', [{}]):
            entry = row.get('entry', {})
            log.warning("usage: printer %s: job %r ended %s at %s %% (print %s) and is not saved: %s g of spool %s, slot %s, %s",
                        serial, plan['job'], plan['at'], plan.get('pct'), pid, entry.get('grams'), entry.get('spool_id'),
                        entry.get('slot'), 'kept in memory' if room else 'given up, too many wait already')
    usage._report(path, f"this print cannot be saved ({why}); " + (
        "it is kept in memory and tried again" if room else "too many wait already, its amounts are only in the Hub's log"))


def _release(plan: dict) -> None:
    """The plan is on disk now. Until its settling ends the list still shows it from here (`waiting`)."""
    with _active_lock:
        was = _kept.pop(plan['print_id'], None)
        if was is not None and plan.get('rows') and plan['print_id'] in _active:
            _storing[plan['print_id']] = was
    if was is not None:
        usage._forget(was.path)


# ---------------------------------------------------------------- from the end of a print to its plan

def begin(serial: str, job: dict, pct: float) -> dict:
    """The plan of an ended print, on disk before anything is worked out. When it cannot be stored the settling goes on:
    `run_plan` stores it before anything is sent, or keeps the print. `finished` must be called when its settling ends."""
    name = job.get('subtask') or ''
    plan = {'v': VERSION, 'print_id': uuid.uuid4().hex, 'serial': serial, 'job': name,
            'outcome': job.get('outcome') if job.get('outcome') in usage.OUTCOMES else 'unknown', 'pct': pct,
            'at': usage._iso(usage._now()), 'run': event_sink.runs.last(serial, name) or None, 'printer_name': serial}
    if job.get('again'):
        plan.update(again=job['again'], earlier=job['earlier'])  # a stop before the amounts are known needs them
    working(plan)
    try:
        usage._guard_record(serial, {})
        printer = registry.load().get(serial)
        if printer is not None:
            plan['printer_name'] = registry.display_name(printer)
        _save(serial, plan)
        folder = _path(serial, plan['print_id']).parent
        for parent in (folder.parent, folder.parent.parent) if not usage_ledger.active() else ():  # the first print of a printer made these folders
            safe_fs.fsync_dir(parent)
    except CANNOT_STORE as e:
        log.warning("usage: printer %s: the end of %r is not saved yet: %s", serial, name, e)
    except BaseException:
        finished(plan)
        raise
    return plan


def working(plan: dict) -> None:
    """This process settles the print now, until `finished`."""
    with _active_lock:
        _active.add(plan['print_id'])


def finished(plan: dict) -> None:
    """This process no longer settles the print: from here on its file says what is left."""
    with _active_lock:
        _active.discard(plan['print_id'])
        _storing.pop(plan['print_id'], None)


def _is_active(plan: dict) -> bool:
    with _active_lock:
        return plan['print_id'] in _active


def make_row(plan: dict, entry: dict, *, send: bool = False, used_before=None, material=None, why: str | None = None) -> dict:
    """One filament of the print with its final entry ID. `send`: its grams are to be taken off the spool, with `why` (one
    of REASONS) only by the owner's word."""
    row = {'id': uuid.uuid4().hex, 'n': len(plan.setdefault('rows', [])) + 1, 'state': PLANNED if send else NOTED,
           'used_before': used_before if _is_number(used_before) else None, 'attempt': 0, 'logged': False,
           'published': False, 'material': material}
    if send and why:
        row.update(state=UNCERTAIN, why=why)
    row['entry'] = {'id': row['id'], 'at': usage._iso(usage._now()), **entry, 'print_id': plan['print_id'],
                    **({'earlier': plan['stands_for']} if plan.get('stands_for') else {})}
    plan['rows'].append(row)
    return row


def run_plan(serial: str, plan: dict, sm) -> tuple[list[dict], bool]:
    """Store the complete plan, then carry it out: (the print's entries, whether something was deducted). A plan that
    cannot be stored is kept, and nothing is sent."""
    plan.setdefault('rows', [])
    plan['planned'] = True  # from here on its amounts are known
    try:
        _store(serial, plan)
    except CANNOT_STORE as e:
        keep(serial, plan, e)
        return [_unsaved(entry) for entry in _entries(plan)], False
    deducted = bool(plan['rows']) and advance(serial, plan, sm, fresh=True)
    return [shown(row) for row in plan['rows']], deducted


def _store(serial: str, plan: dict) -> None:
    last_print.save(serial)  # first: without it on disk, the same print reported again after a stop would be new
    if plan['rows'] and usage_ledger.active():
        _keep_rows(serial, plan)
    if plan['rows']:
        _save(serial, plan)
    else:
        _remove(serial, plan)  # nothing was used
    _release(plan)


def _keep_rows(serial: str, plan: dict) -> None:
    """ENTERPRISE_PG: every row's request is kept before the first is sent, so a stop between two allocations leaves
    the rest to the next start, which sends each once under its key (D222-C). A row that waits for the owner is not
    kept: only the owner's answer sends it. A Hub database that does not answer is a plan that cannot be stored."""
    try:
        for row in plan['rows']:
            if row['state'] == PLANNED:
                usage_ledger.keep_debit(serial, row['entry'], material=row.get('material'))
                row['kept'] = True  # its `use:` key holds the debit
            elif row['state'] == NOTED:
                usage_ledger.keep_record(serial, row['entry'])
    except datastore_mode.DatastoreRefused:
        raise
    except Exception as exc:  # the outbox's database, or a key kept for another request: kept in memory, tried again
        raise OSError(f"the print's requests cannot be kept: {exc}") from exc


def _is_open(plan: dict) -> bool:
    """Its rows are shown and can be answered: nobody works on it, also when a failure left it without the mark."""
    return bool(plan.get('open')) or ('rows' in plan and not _is_active(plan))


def _job_entry(plan: dict, error: str) -> dict:
    """The one entry of a print without amounts. The print's own id is the entry's, so it cannot be there twice."""
    return {'id': plan['print_id'], 'at': plan['at'], 'job': plan['job'], 'print_id': plan['print_id'], 'grams': None,
            'spool_id': None, 'slot': None, 'observe': False, 'material': None, 'vendor': None, 'name': None,
            'color_hex': None, 'printer_name': plan.get('printer_name') or plan.get('serial'), 'outcome': plan['outcome'],
            'error': error}


def doubt(again) -> dict:
    """What an entry with an error has besides when its report may be a repeat: it counts for no print."""
    return {'why': REPEATED} if again else {}


def stands_for(plan: dict, again) -> list[str]:
    """The `print_id` of every earlier report of this print, when nothing was written for any of them (`again`: what
    `usage._again` said). Its entries name them, so that the totals count one print."""
    return plan['earlier'] if plan.get('again') and not again else []


def _ended_entry(serial: str, plan: dict, error: str) -> dict:
    """`_job_entry` for the month file, with its doubt."""
    try:
        again = usage._again(serial, plan)
    except Exception:  # noqa: BLE001 - the same trouble may have ended the settling
        log.exception("usage: printer %s: the earlier reports of %s cannot be read", serial, plan['job'])
        again = plan['again']
    earlier = stands_for(plan, again)
    return {**_job_entry(plan, error), **doubt(again), **({'earlier': earlier} if earlier else {})}


def _interrupted(serial: str, plan: dict) -> None:
    """The Hub stopped before it knew what the print used: say so, deduct nothing."""
    usage._write_line(serial, _ended_entry(serial, plan, usage.INTERRUPTED), once=True)
    _remove(serial, plan)


def give_up(serial: str, plan: dict) -> list[dict]:
    """An error in the Hub ended the settling before the amounts were known, and would end it again: say so, deduct
    nothing."""
    entry = _ended_entry(serial, plan, usage.FAILED)
    usage._write_line(serial, entry, once=True)
    _remove(serial, plan)
    _release(plan)
    return [entry]


# ---------------------------------------------------------------- the deductions

def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def same_weight(one, other) -> bool:
    return _is_number(one) and _is_number(other) and abs(one - other) < SAME_GRAMS


def _held(plan: dict, row: dict, others: list[dict]) -> bool:
    """Another deduction from the same spool is uncertain: its weight cannot show whether this one is still due. One that
    was never sent did not change the weight and holds nothing up."""
    spool = row['entry']['spool_id']
    return any(r['state'] in (UNCERTAIN, SENDING) and r['entry'].get('spool_id') == spool and r is not row
               and _asked_for(r) is None for p in (plan, *others) for r in p.get('rows', []))


def _asked_for(row: dict) -> str | None:
    """Why the owner is asked about a row that was never sent; None when its request left, or for no such reason."""
    return row.get('why') if row['state'] == UNCERTAIN and row['attempt'] == 0 else None


def _same_spool(entry: dict, spool) -> bool:
    """The inventory and the spool are the ones the plan was made with. Missing evidence is not a match."""
    seen = observation(spool)
    return all(entry.get(k) and seen.get(k) == entry[k] for k in ('inventory_authority', 'spool_registered')) \
        and spool.get('id') == entry['spool_id']


def _untouched(plan: dict, row: dict, sm) -> bool | None:
    """Whether the spool is exactly as the plan left it, so this never sent deduction is still due. None: the inventory
    cannot be read now. A restored backup, a weighing in between or a reused spool id shows as a difference."""
    entry = row['entry']
    try:
        spool = inventory_provider(sm).get_spool(entry['spool_id'])
    except InventoryError as e:
        return False if e.status == 404 else None
    except Exception as e:  # noqa: BLE001 - an inventory that changes under the read: ask again later
        log.warning("usage: spool %s cannot be checked: %s", entry['spool_id'], e)
        return None
    if not isinstance(spool, dict) or not _same_spool(entry, spool):
        return False
    return _is_number(row['used_before']) and same_weight(spool.get('used_weight'),
                                                          row['used_before'] + _taken(plan, entry['spool_id']))


def _taken(plan: dict, spool_id: int) -> float:
    """The grams of this print that are confirmed off the spool."""
    return sum(r['entry']['grams'] for r in plan['rows']
               if r['state'] == CONFIRMED and r['entry']['spool_id'] == spool_id)


def _send(serial: str, plan: dict, row: dict, sm) -> None:
    """One request for one row. The mark is on disk before the request leaves, so a stop can never hide it."""
    entry = row['entry']
    usage._guard_record(serial, entry)
    row['state'] = SENDING
    row['attempt'] += 1
    _save(serial, plan)
    error = None
    try:
        if usage_ledger.active():  # the debit, its row, its audit row and its receipt: one native transaction
            answer = usage_ledger.debit(serial, entry, material=row.get('material'))
        else:
            answer = inventory_provider(sm).record_usage(entry['spool_id'], entry['grams'])
        state = CONFIRMED if isinstance(answer, dict) and answer.get('id') == entry['spool_id'] else UNCERTAIN
        row['ledger'] = state == CONFIRMED and usage_ledger.active()  # its row is in the ledger already
    except InventoryError as e:
        # A typed refusal of the native inventory is raised before it opens its store, so nothing was written.
        refused = datastore_mode.refusal_from(e)
        if refused:
            log.warning("usage: printer %s: deduction refused (%s). %s", serial, refused.reason, refused.action)
            state, error = REFUSED, refused.reason
        elif e.status == 503 and e.body.get('code') == MAINTENANCE_CODE:
            log.info("usage: printer %s: the inventory is in maintenance; %s g from spool %s wait", serial, entry['grams'],
                     entry['spool_id'])
            state = PLANNED
        else:
            state, error = (REFUSED, BACKEND_REFUSED) if e.status in DEFINITE_REFUSALS else (UNCERTAIN, None)
            log.warning("usage: printer %s: deducting %s g from spool %s: %s: %s", serial, entry['grams'],
                        entry['spool_id'], state, e)
    except Exception:  # noqa: BLE001 - whatever broke, the request may have arrived
        log.exception("usage: printer %s: deducting %s g from spool %s", serial, entry['grams'], entry['spool_id'])
        state = UNCERTAIN
    row['state'] = state
    if error:
        _refuse(row, error)
    _save(serial, plan)
    if state == CONFIRMED:
        _shift(plan, entry)


def _shift(plan: dict, entry: dict) -> None:
    """The Hub itself took the grams off just now, so the rows of other prints that were planned before it and never sent
    are due from the spool's new weight. Where a stop or an error leaves this out, their weight does not agree and the
    owner is asked."""
    def due(other):
        return [r for r in other.get('rows', []) if r['state'] == PLANNED and r['entry']['spool_id'] == entry['spool_id']
                and _is_number(r['used_before'])]
    for kept in _all_kept():
        for row in due(kept.plan):
            row['used_before'] += entry['grams']
        for spool in usage.spools_of_end(kept.job):
            if spool['id'] == entry['spool_id'] and _is_number(spool['used_weight']):
                spool['used_weight'] += entry['grams']
    for serial, other in _all_plans():
        rows = due(other) if other['print_id'] != plan['print_id'] else []
        for row in rows:
            row['used_before'] += entry['grams']
        if rows:
            try:
                _save(serial, other)
            except CANNOT_STORE as e:
                log.warning("usage: printer %s: %s cannot be updated: %s", serial, other['job'], e)


def _refuse(row: dict, error: str) -> None:
    """The row's final outcome is that nothing was taken off, for this reason."""
    row['state'] = REFUSED
    row['entry'] = {**{k: v for k, v in row['entry'].items() if k not in PRICE_FIELDS}, 'error': error}


def _publish(serial: str, plan: dict, row: dict, *, first: bool) -> None:
    owed = bool(row.get('owed'))  # confirmed before a conversion and not reported: nothing wrote its audit row
    if usage_ledger.active() and not owed:  # the native service wrote the audit row with the ledger row
        row['published'] = True
        return
    entry = row['entry']
    try:
        row['published'] = event_sink.emit_once(
            "usage.recorded", {"type": "printer", "id": serial, "name": entry.get('printer_name') or serial},
            {"printer": serial, "job": entry['job'], "spool": entry['spool_id'], "entry": row['id'],
             "ended": usage._epoch(entry['at']),
             **{k: entry[k] for k in ('inventory_authority', 'spool_registered') if entry.get(k)},
             "material": row.get('material'), "grams": entry['grams'], "run": plan.get('run')},
            field="entry", since_at=usage._iso((usage._epoch(entry['at']) or usage._now()) - 86400),
            first=first and not owed)  # an owed one may have gone out just before a stop: look first
    except datastore_mode.DatastoreRefused as e:
        log.warning("usage: printer %s: the event of entry %s waits (%s). %s", serial, row['id'], e.reason, e.action)


def advance(serial: str, plan: dict, sm, *, fresh: bool = False) -> bool:
    """Take every row as far as it can be proven; True when a deduction was confirmed. The caller holds
    `inventory._LOCK`. `fresh`: the plan was made under this same hold of the lock, so its spools need no second look."""
    deducted = False
    others = [] if fresh else [p for _, p in _all_plans() if p['print_id'] != plan['print_id']]
    stopped = [r for r in plan['rows'] if r['state'] == SENDING]
    if stopped:  # the process stopped between the mark and the answer
        for row in stopped:
            row['state'] = UNCERTAIN
        _save(serial, plan)
    for row in plan['rows']:
        if usage_ledger.active() and row['state'] == UNCERTAIN and row['attempt'] > 0 and _arrived(serial, row):
            # ENTERPRISE_PG: its kept debit went out (before the stop, or from the outbox since) and the service did it:
            # the debit's own ledger row stands, so the owner has nothing to answer
            row['state'], row['ledger'] = CONFIRMED, True
            _save(serial, plan)
            deducted = True
    for row in plan['rows']:
        if row['state'] == PLANNED and not _held(plan, row, others):
            due = True if fresh else _untouched(plan, row, sm)
            if due is False and row.get('kept') and not usage_ledger.withdraw_debit(serial, row['id']):
                due = True  # ENTERPRISE_PG: its kept debit went out meanwhile; the same key gets its answer
            if due:
                _send(serial, plan, row, sm)
                deducted = deducted or row['state'] == CONFIRMED
            elif due is False:
                row['state'] = UNCERTAIN
                _save(serial, plan)
        if row['state'] not in FINAL:
            continue
        first = not row['logged']  # the event follows this mark, so without it no event was written yet
        if first:
            if not usage_ledger.active():
                usage._write_line(serial, row['entry'], once=True)
            elif not row.get('ledger'):  # a debit through the ledger wrote its row; one whose `use:` key is spent gets its own
                try:
                    usage_ledger.record(serial, row['entry'], state=row['state'],
                                        spent=bool(row.get('kept') or row['attempt']))
                except InventoryError as e:
                    if not usage_ledger.recorded_already(e):
                        raise
                    row['ledger'] = True  # a debit still on its way when the owner answered wrote the row after all
            row['logged'] = True
            _save(serial, plan)
        if row['state'] == CONFIRMED and not row['published']:
            _publish(serial, plan, row, first=first)
    if all(_done(row) for row in plan['rows']):
        _remove(serial, plan)
    else:
        plan['open'] = True  # nobody works on it now: its rows show as uncertain
        _save(serial, plan)
    return deducted


def _arrived(serial: str, row: dict) -> bool:
    """ENTERPRISE_PG: the service has the receipt of the row's debit. A service that cannot say leaves the row as is."""
    try:
        return usage_ledger.has_receipt(serial, row['id'])
    except Exception as e:  # noqa: BLE001 - asked again at the next look
        log.warning("usage: printer %s: whether entry %s arrived cannot be told now: %s", serial, row['id'], e)
        return False


def _due_from_outbox(serial: str, row: dict) -> bool:
    """ENTERPRISE_PG: an unclear debit that the outbox still has to send; once it is sent, its receipt settles the row.
    A database that cannot say counts as due: the next look asks again."""
    if not (usage_ledger.active() and row['state'] == UNCERTAIN and row['attempt'] > 0):
        return False
    try:
        return usage_ledger.debit_pending(serial, row['id'])
    except Exception:  # noqa: BLE001 - see above
        return True


def _done(row: dict) -> bool:
    return row['state'] in FINAL and row['logged'] and (row['published'] or row['state'] != CONFIRMED)


def recover(sm) -> bool:
    """Take up what an earlier stop or failure left, in the order the prints ended, then the prints that are only in
    memory. True: try again later."""
    from .. import inventory

    if demo.is_on():  # the real plans are out of reach while the demo's folder is in use
        return True
    unread = _unread[0]  # a read of the Hub's table that fails from here on is work not found yet, not none
    deducted = False
    if _has_work():
        with inventory._LOCK:
            _tidy()
            for serial, print_id in [(serial, plan['print_id']) for serial, plan in _all_plans()]:
                plan = _load(_path(serial, print_id))  # as the prints before it left it
                if plan is None or _is_active(plan):
                    continue
                with _noted(serial, plan):
                    if 'rows' in plan:
                        deducted = advance(serial, plan, sm) or deducted
                    else:
                        _interrupted(serial, plan)
    for kept in _all_kept():
        with _noted(kept.serial, kept.plan):
            deducted = _take_up(kept, sm) or deducted
    if deducted:
        event_sink.weight_changed(sm)
    return unfinished() or _unread[0] != unread


def _has_work() -> bool:
    """Something in the folders is not a print that is being settled now."""
    return any(not _is_active({'print_id': pattern.fullmatch(name)[1]}) for serial in _serials()
               for pattern in (PLAN_FILE, LEFT_FILE) for name in _names(serial, pattern))


def _take_up(kept: Kept, sm) -> bool:
    """Try again to store a print that is only in memory, then carry it out; True when a deduction was confirmed."""
    from .. import inventory

    if kept.job is not None:
        usage.settle_kept(kept.serial, kept.job, sm, kept.plan)
        return False  # it has told the weight change itself
    working(kept.plan)
    try:
        with inventory._LOCK:
            _store(kept.serial, kept.plan)
            return bool(kept.plan['rows']) and advance(kept.serial, kept.plan, sm)
    finally:
        finished(kept.plan)


@contextlib.contextmanager
def _noted(serial: str, plan: dict):
    """One print's trouble must not keep the others waiting."""
    try:
        yield
    except datastore_mode.DatastoreRefused as e:
        log.warning("usage: printer %s: settlement refused (%s). %s", serial, e.reason, e.action)
    except OSError as e:
        log.warning("usage: printer %s: settling %s waits: %s", serial, plan.get('job'), e)
    except Exception:  # noqa: BLE001 - see above
        log.exception("usage: printer %s: settling %s could not be taken up", serial, plan.get('job'))


def unfinished() -> bool:
    """Something is left that this Hub can still finish by itself (a row that waits for the owner is not)."""
    if _all_kept():
        return True
    found = [(serial, p) for serial, p in _all_plans() if not _is_active(p)]
    plans = [p for _, p in found]
    for serial, plan in found:
        if not plan.get('open'):
            return True
        others = [p for p in plans if p is not plan]
        for row in plan['rows']:
            waits = row['state'] == UNCERTAIN or (row['state'] == PLANNED and _held(plan, row, others))
            if (not waits and not _done(row)) or _due_from_outbox(serial, row):
                return True
    return False


# ---------------------------------------------------------------- the owner's answer

def resolve(entry_id: str, taken_off: bool, attempt: int, sm) -> dict:
    """Settle one uncertain row by the owner's word and return it. "Taken off" sends nothing. "Not taken off" sends the
    row once more under its own id, to the same spool only; when that spool is gone or replaced, nothing is sent and the
    row ends as `spool_changed`. For a print that may be the last one reported again, "Taken off" says that it was: the row
    ends as `print_repeated` and counts nowhere. `attempt` is the one the owner saw: a second click or a
    second page names one that is over and is refused."""
    from .. import inventory

    with inventory._LOCK:
        found = next(((serial, plan, row) for serial, plan in _all_plans() if _is_open(plan)
                      for row in plan['rows'] if row['id'] == entry_id), None)
        if found is None:
            if usage.known_entry(entry_id):
                raise usage.AlreadySettled(f"usage entry {entry_id} is settled already")
            raise usage.UsageNotFound(f"no usage entry {entry_id}")
        serial, plan, row = found
        usage._guard_record(serial, row['entry'])
        if row['state'] != UNCERTAIN or row['attempt'] != attempt:
            raise usage.AlreadySettled(f"usage entry {entry_id} changed meanwhile; look at it again")
        deducted = False
        if usage_ledger.active() and row['attempt'] > 0 and taken_off:
            # its debit went out with no clear answer, and the owner says the grams are off (maybe by hand): the kept
            # request is withdrawn first, so no start sends it later, then the receipt tells whether it arrived. Done:
            # the debit's own row stands. Not done: nothing is sent; the row is recorded without a debit, as file
            # mode's "taken off" is.
            withdrawn = usage_ledger.withdraw_debit(serial, row['id'])
            arrived = usage_ledger.has_receipt(serial, row['id'])
            row['state'] = CONFIRMED
            row['ledger'] = arrived            # a debit that arrived wrote its row; else `advance` records one
            if not arrived and not withdrawn:
                log.warning("usage: printer %s: entry %s: its debit has no receipt and was not pending; recorded "
                            "without a debit", serial, entry_id)
            _save(serial, plan)
        elif usage_ledger.active() and row['attempt'] > 0:
            # "not taken off": only the same key goes again, which the receipt answers when it arrived, so the grams
            # come off once (an unclear answer never licenses a debit under another key)
            _send(serial, plan, row, sm)
            deducted = row['state'] == CONFIRMED
        elif taken_off:
            if _asked_for(row) == REPEATED:
                row['state'] = NOTED        # its grams came off with the print's first entry and count only there
                row['entry'] = {**{k: v for k, v in row['entry'].items() if k not in PRICE_FIELDS}, 'grams': None, 'error': REPEATED}
            else:
                row['state'] = CONFIRMED
            _save(serial, plan)
        elif not _rebase(plan, row, sm):
            _refuse(row, usage.SpoolChanged.code)
            _save(serial, plan)
        else:
            _save(serial, plan)         # a stop here leaves it planned: sent on restart if the spool is still like this
            _send(serial, plan, row, sm)
            deducted = row['state'] == CONFIRMED
        deducted = advance(serial, plan, sm) or deducted
    if deducted:
        event_sink.weight_changed(sm)
    return shown(row)


def _rebase(plan: dict, row: dict, sm) -> bool:
    """Make the row due again, measured from the spool's weight now; False when its spool is gone or is another one.
    A spool that cannot be told apart is neither: the row stays as it is."""
    entry = row['entry']
    try:
        spool = inventory_provider(sm).get_spool(entry['spool_id'])
    except InventoryError as e:
        if e.status != 404:
            raise
        return False
    seen = observation(spool)
    if not all(entry.get(k) and seen.get(k) for k in ('inventory_authority', 'spool_registered')):
        raise usage.SpoolChanged(f"spool {entry['spool_id']} cannot be identified; nothing was taken off")
    if not _same_spool(entry, spool):
        return False
    if not _is_number(spool.get('used_weight')):
        raise usage.SpoolChanged(f"spool {entry['spool_id']} has no readable weight; nothing was taken off")
    row['used_before'] = spool['used_weight'] - _taken(plan, entry['spool_id'])
    row['state'] = PLANNED
    return True


# ---------------------------------------------------------------- what the owner sees

def shown(row: dict) -> dict:
    """The row as a usage entry. Without a final outcome it is uncertain; `attempt` is there when the owner can answer
    (a row that was never sent still waits for the inventory or for another row of its spool)."""
    if row['state'] in FINAL:
        return row['entry']
    entry = {**{k: v for k, v in row['entry'].items() if k not in PRICE_FIELDS}, 'error': usage.UNCERTAIN}
    if row['state'] != UNCERTAIN:
        return entry
    why = _asked_for(row)
    return {**entry, 'attempt': row['attempt'], **({'why': why} if why else {})}


def _entries(plan: dict) -> list[dict]:
    if 'planned' not in plan:
        return [{**_job_entry(plan, usage.UNSAVED), **doubt(plan.get('again'))}]
    return [{**row['entry'], **doubt(row.get('why') == REPEATED)} for row in plan['rows']]


def _unsaved(entry: dict) -> dict:
    return {**{k: v for k, v in entry.items() if k not in PRICE_FIELDS}, 'error': usage.UNSAVED}


def _going_on(row: dict) -> dict:
    """The row of a print that is being carried out now: until its outcome is in the month file it waits, and nobody can
    answer it."""
    if row['logged'] or row['state'] == NOTED:
        return row['entry']
    return {**{k: v for k, v in row['entry'].items() if k not in PRICE_FIELDS}, 'error': usage.UNCERTAIN}


def waiting(serial: str) -> list[dict]:
    """The entries of the prints that are only in memory, of those among them that are being carried out now, and of the
    printer's open plans; those already in the month file have the same ids."""
    found = []
    if not demo.is_on():
        with _active_lock:  # both at once: a print moves from the one to the other
            kept, storing = list(_kept.values()), list(_storing.values())
        found = [_unsaved(entry) for k in kept if k.serial == serial for entry in _entries(k.plan)]
        found += [_going_on(row) for k in storing if k.serial == serial for row in k.plan['rows']]
    return found + [shown(row) for plan in _plans(serial) if _is_open(plan) for row in plan['rows']]
