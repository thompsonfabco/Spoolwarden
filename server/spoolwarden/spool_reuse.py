"""A spool number can belong to a second spool: deleted on the old spool server and given again before the move, or a Hub
set up again. Recently added, the usage logs and a printer's memory still mean the earlier one. A spool is another one
than a record means when its `registered` differs from the recorded one, or, where none was recorded, when it was added
after that record."""
from __future__ import annotations

from . import iso_time, moved_store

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


def known_reused(spool: dict) -> bool:
    """Recently added or a usage log names this spool's number and means an earlier spool."""
    number = spool.get("id")
    return (any(other_than_saved(rec, spool) for rec in records()
                if any(number in item.get("spool_ids", ()) for item in rec.get("saved") or ()))
            or any(other_spool(e, spool) for e in usage_entries() if e.get("spool_id") == number))
