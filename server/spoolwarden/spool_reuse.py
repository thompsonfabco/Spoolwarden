"""A spool number can belong to a second spool: deleted on the old spool server and given again before the move, or a Hub
set up again. Recently added, the usage logs and a printer's memory still mean the earlier one. A spool is another one
than a record means when its `registered` differs from the recorded one, or, where none was recorded, when it was added
after that record."""
from __future__ import annotations

import logging

from . import datastore_mode, iso_time, moved_store

log = logging.getLogger(__name__)   # names the file a reuse check could not read
PRINTER_SKEW_S = 600    # a Klipper job's end is read off the printer's own clock: this much behind still means the same spool
RECORD_SLACK_S = 600    # a record without its spools' `registered` has the time its save was planned: this much later is still the same spool
ALL_DAYS = 36500        # reads a usage log from its start


def _seconds(value) -> int | None:
    """An epoch number or ISO text in whole epoch seconds, None when it says no time."""
    if type(value) in (int, float):
        return int(value)
    when = iso_time.parse_utc(value)
    return None if when is None else int(when.timestamp())


def added_after(spool: dict, at) -> bool:
    """The spool was added after `at`. False when either time is unknown."""
    added, then = _seconds(spool.get("registered")), _seconds(at)
    return added is not None and then is not None and added > then


def registered_of(spools: list[dict]) -> dict[str, str]:
    """What a save keeps of its spools to know each one again: {spool number: `registered`}."""
    return {str(s["id"]): str(s["registered"]) for s in spools if s.get("registered")}


def other_than_saved(rec: dict, spool: dict) -> bool:
    """The record of Recently added that names this spool's number saved an earlier spool: its recorded `registered`
    differs, or (a record without one) the spool was added well after it."""
    recorded = _seconds((rec.get("registered") or {}).get(str(spool.get("id"))))
    added = _seconds(spool.get("registered"))
    if recorded is not None and added is not None:
        return recorded != added
    at = _seconds(rec.get("at"))
    return at is not None and added_after(spool, at + RECORD_SLACK_S)


def other_spool(entry: dict, spool: dict) -> bool:
    """The usage entry was taken off an earlier spool of this number: its recorded `registered` differs, or (an entry
    without one) the spool was added after it."""
    recorded, added = _seconds(entry.get("spool_registered")), _seconds(spool.get("registered"))
    if recorded is not None and added is not None:
        return recorded != added
    if entry.get("at"):
        return added_after(spool, entry["at"])
    ended = _seconds(entry.get("ended"))
    return ended is not None and added_after(spool, ended + PRINTER_SKEW_S)


def records():
    """Every readable record of Recently added."""
    from . import intake_history
    for rid in intake_history._ids_newest_first():
        try:
            yield intake_history._load(rid)
        except moved_store.Unreachable:
            raise
        except (intake_history.HistoryError, OSError):
            continue


def usage_entries():
    """Every usage entry of every registered printer, with the spool evidence it recorded."""
    from .bridge import registry, usage
    from .bridge.klipper import usage as klipper_usage
    for key, printer in registry.peek().items():
        log = klipper_usage if printer.family == "klipper" else usage
        try:
            yield from log.entries(key, ALL_DAYS, evidence=True)
        except moved_store.Unreachable:     # an OSError too: a log that is not read names no spool
            raise
        except (usage.UsageError, OSError):
            continue


def _printer_numbers():
    """The number each Klipper printer that answers still remembers as its active spool."""
    from .bridge import registry
    from .bridge.klipper.moonraker import Moonraker, MoonrakerError
    for printer in registry.peek().values():
        if printer.family == "klipper":
            try:
                yield Moonraker(printer.host, printer.port, api_key=printer.api_key).spool_id()
            except MoonrakerError:
                continue


def highest_number() -> int:
    """The highest spool number that Recently added, a usage log or a printer names; 0 for none."""
    named = [n for rec in records() for item in rec.get("saved") or () for n in item.get("spool_ids", ())]
    named += [e.get("spool_id") for e in usage_entries()]
    named += _printer_numbers()
    return max((n for n in named if type(n) is int and 0 < n < 2**31), default=0)


def _cannot_read(what, why: Exception):
    """A log or record that is there and cannot be read is not "no evidence": the check cannot be made."""
    log.warning("reuse check: %s cannot be read (%s)", what, type(why).__name__)
    raise moved_store.Unreachable("a usage log or a record of Recently added cannot be read") from None


def _verify_file(path, parse=None):
    """Read `path` (and `parse` its bytes); a file that is not there is fine."""
    try:
        raw = path.read_bytes()
        if parse:
            parse(raw)
    except FileNotFoundError:
        return
    except Exception as e:  # noqa: BLE001 - permission, I/O, a parser's refusal
        _cannot_read(path, e)


def _verify_records():
    """`records` leaves out what it cannot read: here that stops the check."""
    from . import intake_history
    try:
        for rid in intake_history._ids_newest_first():
            try:
                intake_history._load(rid)
            except moved_store.Unreachable:
                raise
            except (intake_history.HistoryError, OSError) as e:
                if rid in intake_history._ids_newest_first():      # else pruned meanwhile
                    _cannot_read(intake_history._root() / rid / "record.xml", e)
    except moved_store.Unreachable:
        raise
    except (OSError, ValueError) as e:
        _cannot_read(intake_history._root(), e)


def _verify_log(key: str, family: str):
    """The files of one printer's usage log: its readers take a broken one for an empty one."""
    from .bridge import usage
    from .bridge.klipper import usage as klipper_usage
    from .profiles import statexml
    if family == "klipper":
        from defusedxml.ElementTree import fromstring
        path = klipper_usage._file(key)
        datastore_mode.guard_store("I28", path)
        _verify_file(path, lambda raw: fromstring(raw, forbid_dtd=True, forbid_entities=True, forbid_external=True))
        return
    old = usage._dir(key) / usage.FILE
    datastore_mode.guard_store("I23", old)
    _verify_file(old)
    try:
        usage._migrate(key)     # an old log that cannot be taken in; reading the entries would leave it out silently
    except usage.UsageError as e:
        _cannot_read(old, e)
    try:
        months = usage._month_files(key, strict=True)
    except OSError as e:
        _cannot_read(old.parent / usage.DIR, e)
    for path in months:
        _verify_file(path, lambda raw: statexml.loads(raw, usage.TAG))
    for code, name in (("I25", usage.PENDING), ("I26", usage.DRAINING)):
        path = old.parent / usage.DIR / name
        datastore_mode.guard_store(code, path)
        _verify_file(path)


def _verify_usage():
    """`usage_entries` skips a log it cannot read: here that stops the check."""
    from .bridge import registry, usage, usage_ledger
    from .bridge.klipper import usage as klipper_usage
    for key, printer in registry.peek().items():
        try:
            if not usage_ledger.active():
                _verify_log(key, printer.family)
                continue
            (klipper_usage if printer.family == "klipper" else usage).entries(key, ALL_DAYS, evidence=True)
        except usage.UsageNotFound:      # an id no log can have
            continue
        except moved_store.Unreachable:
            raise
        except (usage.UsageError, OSError) as e:
            _cannot_read(f"the usage log of printer {key}", e)


def reused_among(spools: list[dict]) -> set:
    """The numbers among `spools` that `known_reused` says yes to, with one read of the records and logs."""
    by_id = {s.get("id"): s for s in spools}
    found = {n for rec in records() for item in rec.get("saved") or () for n in item.get("spool_ids", ())
             if n in by_id and other_than_saved(rec, by_id[n])}
    return found | {e["spool_id"] for e in usage_entries()
                    if e.get("spool_id") in by_id and other_spool(e, by_id[e["spool_id"]])}


def known_reused(spool: dict, *, strict: bool = False) -> bool:
    """Recently added or a usage log names this spool's number and means an earlier spool. `strict`
    (a label scan): moved_store.Unreachable when one of them is there and cannot be read; else a damaged one names
    nothing, so that it does not stop every printer from being followed."""
    number = spool.get("id")
    if strict:
        _verify_records()
    if any(other_than_saved(rec, spool) for rec in records()
           if any(number in item.get("spool_ids", ()) for item in rec.get("saved") or ())):
        return True
    if strict:
        _verify_usage()
    return any(other_spool(e, spool) for e in usage_entries() if e.get("spool_id") == number)
