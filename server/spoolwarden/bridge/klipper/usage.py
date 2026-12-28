"""The Klipper usage log: Moonraker's `[spoolman]` deducts filament live; the kit only records each job (spec §6).

`state/printers/<id>/usage.xml` holds `<entry>` elements (newest last, at most KEEP): id ("k-<job id>"), job,
file, started, ended (unix seconds), status (Moonraker's job status: completed, cancelled, error, klippy_shutdown
...), spool-id, filament-mm, grams (the file's `filament_weight_total` when the slicer wrote it, scaled by `filament_used` / `filament_total`
for a job that did not complete; empty when that share is unknown) and
source="moonraker". Entries cannot be undone (Moonraker wrote Spoolman; the API answers 409 recorded_by_moonraker).
Nothing here ever writes to Spoolman or Moonraker.

`spoolman_report(server_config, kit_url, printer_host)` says whether Moonraker reports usage to the kit's Spoolman: same,
different or unknown (a name that doesn't resolve here may well resolve on the printer), with the line to show.
"""
from __future__ import annotations

import calendar
import datetime as dt
import ipaddress
import logging
import random
import socket
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET

from ... import config, datastore_mode, event_sink, pairing, usage_cost
from .. import registry, usage_ledger, usage_state, xmlfile
from ..family import KLIPPER_ENTRY
from .moonraker import MoonrakerError, NotFound, _host_part

log = logging.getLogger(__name__)
FILE = "usage.xml"
RETENTION_MONTHS = 13
_OUTCOMES = ("finished", "failed", "cancelled", "unknown")
_lock = threading.Lock()
RETRIES = 3  # ENTERPRISE_PG: sends of one job before the printer waits for a catch-up from its marker
RETRY_S = 2.0  # seconds before the first resend; each later one waits longer, plus up to a second of jitter
CATCH_UP = 100  # jobs read from Moonraker's history in one catch-up
_unsaved: dict[tuple[str, str], int] = {}  # ENTERPRISE_PG: counted jobs (printer, field) the Hub's table could not take yet
_waiting: set[str] = set()  # ENTERPRISE_PG: printers this process knows to wait for a catch-up (the table keeps it too)
_unkept: dict[str, dict | None] = {}  # ENTERPRISE_PG: waiting the table could not take yet: printer -> first missed job
_looked: set[str] = set()  # ENTERPRISE_PG: printers the look after a start is done for (with a recorded job: the Hub's table was read)
_from_look: set[str] = set()  # ENTERPRISE_PG: waiting only because of that look; held in this process, not in the table
_state_lock = threading.Lock()  # guards _unsaved, _waiting, _unkept, _looked, _from_look and _turns
_turns: dict[str, threading.RLock] = {}  # ENTERPRISE_PG: per printer, held while its jobs are sent: a job's end or a catch-up


def _outcome(status: str) -> str:
    s = (status or "").strip().lower()
    if s == "completed":
        return "finished"
    if s == "cancelled":
        return "cancelled"
    if s in {"error", "shutdown", "klippy_shutdown"}:
        return "failed"
    return "unknown"


def _cutoff_13_months(now: float | None = None) -> float:
    cur = dt.datetime.fromtimestamp(time.time() if now is None else now, dt.timezone.utc)
    y, m = cur.year, cur.month - RETENTION_MONTHS
    while m <= 0:
        m += 12
        y -= 1
    last_day = calendar.monthrange(y, m)[1]
    return cur.replace(year=y, month=m, day=min(cur.day, last_day)).timestamp()


def _file(pid: str):
    return config.paths().state / "printers" / pid / FILE


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) < 1e12 else None


def _read(pid: str) -> list[dict]:
    path = _file(pid)
    datastore_mode.guard_store("I28", path)
    try:
        from defusedxml.ElementTree import fromstring
        root = fromstring(path.read_bytes(), forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except FileNotFoundError:
        return []
    except Exception as e:  # noqa: BLE001 - a broken file: start a new log rather than fail the status
        log.error("klipper usage log of %s is unreadable (%s)", pid, type(e).__name__)
        return []
    out = []
    for el in root.findall("entry"):
        sid = el.get("spool-id")
        st = el.get("status", "")
        raw_out = el.get("outcome")
        out.append({"id": el.get("id", ""), "job": el.get("job", ""), "file": el.get("file", ""),
                    "started": _num(el.get("started")), "ended": _num(el.get("ended")),
                    "status": st, "spool_id": int(sid) if (sid or "").isdigit() else None,
                    "filament_mm": _num(el.get("filament-mm")), "grams": _num(el.get("grams")),
                    "source": el.get("source", "moonraker"),
                    **{k: el.get(k) for k in ("inventory_authority", "spool_registered") if el.get(k)},
                    **{k: _num(el.get(k)) for k in ("price_amount", "price_weight_g") if el.get(k) is not None},
                    **{k: el.get(k) for k in ("price_source", "price_currency") if el.get(k)},
                    "material": el.get("material") or None,
                    "vendor": el.get("vendor") or None,
                    "name": el.get("name") or None,
                    "color_hex": el.get("color-hex") or None,
                    "printer_name": el.get("printer-name") or None,
                    "outcome": raw_out if raw_out in _OUTCOMES else _outcome(st)})
    return out


def _write(pid: str, entries: list[dict]) -> None:
    root = ET.Element("usage", version="1")
    for e in entries:
        attrs = {k: xmlfile.clean(e[k]) for k in ("id", "job", "file", "status", "source")}
        for k, name in (("started", "started"), ("ended", "ended"), ("filament_mm", "filament-mm"),
                        ("grams", "grams"), ("spool_id", "spool-id"),
                        ("price_amount", "price_amount"), ("price_weight_g", "price_weight_g")):
            if e.get(k) is not None:
                attrs[name] = repr(e[k]) if isinstance(e[k], float) else str(e[k])
        for k, name in (("material", "material"), ("vendor", "vendor"), ("name", "name"),
                        ("color_hex", "color-hex"), ("printer_name", "printer-name"), ("outcome", "outcome"),
                        ("inventory_authority", "inventory_authority"), ("spool_registered", "spool_registered"),
                        ("price_currency", "price_currency"), ("price_source", "price_source")):
            if e.get(k):
                attrs[name] = xmlfile.clean(str(e[k]))
        ET.SubElement(root, "entry", attrs)
    ET.indent(root)
    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    f = _file(pid)
    datastore_mode.guard_store("I28", f)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    datastore_mode.guard_store("I28", f)
    tmp.write_bytes(data)
    try:
        datastore_mode.guard_store("I28", f)
        tmp.replace(f)
    except datastore_mode.DatastoreRefused:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            log.warning("klipper usage: could not remove the temporary log for %s", pid)
        raise


def job_spool_id(job: dict, fallback: int | None) -> int | None:
    """Prefer Moonraker's recorded spool to the printer's current spool."""
    aux = next((a.get("value") for a in (job.get("auxiliary_data") or [])
                if isinstance(a, dict) and a.get("name") == "spool_ids"), None)
    return aux[0] if isinstance(aux, list) and aux and type(aux[0]) is int else fallback


def _restarted(old, new) -> bool:
    """Both start times are known and differ: a job number seen before now names another job (Moonraker's numbers began
    again, as after a reset of its database)."""
    return old is not None and new is not None and abs(old - new) >= 1


def _renumber(entry: dict, old: dict | None) -> bool:
    """When `old`, the recorded entry of this id, is another job, the start time joins the id. Whether it did."""
    if old is None or not _restarted(old.get("started"), entry["started"]):
        return False
    entry["id"] = f"{entry['id']}-{int(entry['started'])}"
    return True


def record(pid: str, job: dict, spool_id, *, spool: dict | None = None, origin: dict | None = None,
           client=None, known=None) -> dict | None:
    """Append Moonraker's history `job` (once per job id) and return the entry. In ENTERPRISE_PG the native service
    records it (`_record_in_ledger`); None there for a job that is not recorded now. `known(spool id)` gives a
    caught-up job's (spool, origin)."""
    if usage_ledger.active():
        return _record_in_ledger(pid, job, spool_id, spool=spool, origin=origin, client=client, known=known)
    datastore_mode.guard_store("I28", _file(pid))
    meta = job.get("metadata") or {}
    jid = str(job.get("job_id") or "")
    spool_id = job_spool_id(job, spool_id)
    status = str(job.get("status") or "")
    used_mm, total_mm = _num(job.get("filament_used")), _num(meta.get("filament_total"))
    grams = _num(meta.get("filament_weight_total"))      # the whole file's weight: right for a job that finished
    if status != "completed" and grams is not None:
        grams = round(grams * min(used_mm / total_mm, 1.0), 2) if used_mm is not None and total_mm else None
    p = registry.load().get(pid)
    pname = registry.display_name(p) if p else pid
    fil = (spool.get("filament") or {}) if isinstance(spool, dict) else {}
    raw_color = meta.get("filament_color") or fil.get("color_hex") or ""
    color_hex = str(raw_color).strip().lstrip("#")[:6].upper() or None
    e = {"id": f"{KLIPPER_ENTRY}{jid or int(time.time())}", "job": jid, "file": str(job.get("filename") or ""),
         "started": _num(job.get("start_time")), "ended": _num(job.get("end_time")) or time.time(),
         "status": status, "spool_id": spool_id if isinstance(spool_id, int) else None,
         "filament_mm": used_mm, "grams": grams,
         "source": "moonraker",
         "material": meta.get("filament_type") or fil.get("material") or None,
         "vendor": meta.get("filament_vendor") or (fil.get("vendor") or {}).get("name") or None,
         "name": fil.get("name") or meta.get("filament_name") or None,
         "color_hex": color_hex,
         "printer_name": pname,
         "outcome": _outcome(status)}
    e.update(origin or {})
    if origin:  # The source belongs to this inventory, as verified by the Klipper manager.
        e.update(usage_cost.snapshot(spool))
    cutoff = _cutoff_13_months()
    with _lock:
        entries = _read(pid)
        old = next((x for x in entries if x["id"] == e["id"]), None)
        if _renumber(e, old):
            old = next((x for x in entries if x["id"] == e["id"]), None)
        if old is not None:
            return old
        entries = [x for x in (entries + [e]) if (x.get("ended") or 0) >= cutoff]
        _write(pid, entries)
    log.info("klipper usage %s: job %s %s, %.0f mm (Moonraker deducted it in the inventory)", pid, jid, e["status"],
             e["filament_mm"] or 0)
    if e["grams"]:                                                  # a new entry with a weight: usage.recorded
        event_sink.emit("usage.recorded", {"type": "printer", "id": pid, "name": pname},
                        {"printer": pid, "job": e["file"], "spool": e["spool_id"],
                         "material": e["material"], "grams": e["grams"],
                         "entry": e["id"], "ended": e["ended"], **(origin or {}), "printer_job": jid or None, "run": event_sink.runs.last(pid, e["file"]) or None})
    return e


def entries(pid: str, days: float, *, by: str | None = None, evidence=False) -> list[dict] | dict:
    """Entries of the last `days` days, newest first (or `{months: [...]}` when `by='month'`), shaped like the Bambu usage log's."""
    since = time.time() - days * 86400
    if usage_ledger.active():
        month = dt.datetime.fromtimestamp(max(since, 0), dt.timezone.utc).strftime("%Y-%m")
        got = [_ledger_entry(row) for row in usage_ledger.rows(pid, month)        # job rows only: a printer report's
               if row.get("source_kind") == "moonraker" and str(row.get("id")).startswith(KLIPPER_ENTRY)]  # row is not one
    else:
        datastore_mode.guard_store("I28", _file(pid))
        with _lock:
            got = _read(pid)
    out = [{**e, "undone": False, "can_undo": False} for e in reversed(got) if (e["ended"] or 0) >= since]
    if by == "month":
        from .. import usage as busage
        return {"months": busage.by_month(out)}
    if by is not None:
        raise ValueError(f"unsupported grouping {by!r}")
    if not evidence:
        for row in out:
            for key in ("inventory_authority", "spool_registered", "price_amount", "price_weight_g", "price_currency", "price_source"):
                row.pop(key, None)
    return out


# --- ENTERPRISE_PG: the job log in the native service's ledger (plan 5.6, TF-15) -----------------------------------

def _entry(pid: str, job: dict, spool_id, *, spool: dict | None, origin: dict | None) -> dict:
    """The entry of a history job that has its id, as `record` builds it."""
    meta = job.get("metadata") or {}
    jid = str(job.get("job_id") or "")
    status = str(job.get("status") or "")
    used_mm, total_mm = _num(job.get("filament_used")), _num(meta.get("filament_total"))
    grams = _num(meta.get("filament_weight_total"))
    if status != "completed" and grams is not None:
        grams = round(grams * min(used_mm / total_mm, 1.0), 2) if used_mm is not None and total_mm else None
    p = registry.load().get(pid)
    fil = (spool.get("filament") or {}) if isinstance(spool, dict) else {}
    color_hex = str(meta.get("filament_color") or fil.get("color_hex") or "").strip().lstrip("#")[:6].upper() or None
    e = {"id": f"{KLIPPER_ENTRY}{jid}", "job": jid, "file": str(job.get("filename") or ""),
         "started": _num(job.get("start_time")), "ended": _num(job.get("end_time")) or time.time(),
         "status": status, "spool_id": spool_id if isinstance(spool_id, int) else None,
         "filament_mm": used_mm, "grams": grams, "source": "moonraker",
         "material": meta.get("filament_type") or fil.get("material") or None,
         "vendor": meta.get("filament_vendor") or (fil.get("vendor") or {}).get("name") or None,
         "name": fil.get("name") or meta.get("filament_name") or None, "color_hex": color_hex,
         "printer_name": registry.display_name(p) if p else pid, "outcome": _outcome(status)}
    e.update(origin or {})
    if origin:
        e.update(usage_cost.snapshot(spool))
    return e


def _ledger_entry(row: dict) -> dict:
    """A ledger row in the form `_read` gives."""
    out = {name: row.get(name) for name in ("id", "job", "file", "started", "ended", "status", "spool_id", "filament_mm",
                                            "grams", "material", "vendor", "name", "color_hex", "printer_name")}
    out.update(source="moonraker", outcome=row.get("outcome") if row.get("outcome") in _OUTCOMES else _outcome(row.get("status")),
               **{k: row[k] for k in ("inventory_authority", "spool_registered", "price_amount", "price_weight_g",
                                      "price_currency", "price_source") if row.get(k) is not None})
    out["file"] = out["file"] or ""
    out["status"] = out["status"] or ""
    out["job"] = out["job"] or ""
    return out


def _send(pid: str, entry: dict) -> dict:
    """One job to the native service, once under `use:<printer>:k-<job id>`: a repeat gets the same row back. A request
    kept under that key before (a send that got no answer) goes out as it was kept, never rebuilt."""
    return usage_ledger.record_kept_first(pid, entry, source_kind="moonraker")


def _number_anew(pid: str, entry: dict) -> dict:
    """`entry` with the id the ledger knows it by, or can take it under: see `_renumber`."""
    _renumber(entry, next((r for r in usage_ledger.find(entry["id"]) if r.get("printer_id") == pid), None))
    return entry


def _refused(exc) -> bool:
    """The inventory answered that it will not record this job (not a mode refusal, not an outage)."""
    return datastore_mode.refusal_from(exc) is None and getattr(exc, "status", None) in (400, 409, 422)


def _refused_before(exc) -> bool:
    """The request kept for this job was refused at an earlier send, which counted it."""
    body = getattr(exc, "body", None)
    return isinstance(body, dict) and body.get("code") == "kept_refused"


def _recorded_already(exc) -> bool:
    """The ledger has this job's row already, under another key (409 `usage_recorded`) or done long ago (410)."""
    body = getattr(exc, "body", None)
    return getattr(exc, "status", None) == 410 or (
        getattr(exc, "status", None) == 409 and isinstance(body, dict) and body.get("code") == "usage_recorded")


def _count(pid: str, field: str) -> None:
    """One more job of `field` (unidentified, refused) for the printer, in the Hub's table (0071) so that a restart and
    the CLI's `status` see it; in this process only while the table cannot be written."""
    try:
        usage_state.add_count(pid, field)
    except OSError as exc:
        log.warning("klipper usage %s: the count of jobs not recorded cannot be kept (%s)", pid, exc)
        with _state_lock:
            _unsaved[(pid, field)] = _unsaved.get((pid, field), 0) + 1


def _set_waiting(pid: str, waiting: bool, start: dict | None = None) -> None:
    with _state_lock:
        (_waiting.add if waiting else _waiting.discard)(pid)
        _from_look.discard(pid)
        start = (_unkept.get(pid) or start) if waiting else None     # the first missed job stays the first
    try:
        usage_state.set_waiting(pid, waiting, start)
    except OSError as exc:
        log.warning("klipper usage %s: whether its jobs wait cannot be kept (%s)", pid, exc)
        if waiting:     # held here until `keep_waiting` can write it
            with _state_lock:
                _unkept[pid] = start
        return
    with _state_lock:
        _unkept.pop(pid, None)


def keep_waiting() -> None:
    """Write the waiting the Hub's table could not take when it began (the database was away)."""
    with _state_lock:
        held = list(_unkept)
    for pid in held:
        with _turn(pid):
            if pid in _unkept:
                _set_waiting(pid, True)


def _look_after_start(pid: str) -> None:
    """Once after a start, a printer with a recorded job waits for a catch-up: what an earlier process held only in
    memory (a job that ended while the database was away) is lost, and the printer's history still has it. A wait that
    only this look made is not written to the table: a history that was cleared meanwhile ends it (`_catch_up`). It is
    the look's only once the table was read and holds no kept wait; until then the printer waits and is looked at again."""
    if pid in _looked or not usage_ledger.active():
        return
    try:
        mark = usage_ledger.marker(pid)
    except Exception as exc:  # noqa: BLE001 - the inventory is away: looked for again the next time
        log.warning("klipper usage %s: its last recorded job cannot be read yet (%s)", pid, type(exc).__name__)
        return
    kept = {}     # the printer's row in the Hub's table; None while it cannot be read
    if mark:
        try:
            kept = usage_state.klipper_counters().get(pid) or {}
        except OSError as exc:
            log.warning("klipper usage %s: its kept wait cannot be read yet (%s)", pid, type(exc).__name__)
            kept = None
    with _state_lock:
        if kept and kept.get("waiting"):
            _from_look.discard(pid)     # a wait that was kept stays what it is
        elif mark and pid not in _waiting:
            _waiting.add(pid)
            _from_look.add(pid)
        if kept is not None:
            _looked.add(pid)


def _kept_state(pid: str) -> dict:
    if not usage_ledger.active():
        return {}
    try:
        return usage_state.klipper_counters().get(pid) or {}
    except OSError:
        return {}


def _spool(spool_id) -> dict | None:
    """The spool as the inventory has it now, for a catch-up entry's material and name; None when unknown."""
    if type(spool_id) is not int:
        return None
    try:
        from ...inventory_backends import NATIVE_URL
        from ...inventory_client import InventoryClient

        found = InventoryClient(NATIVE_URL).get(f"spool/{spool_id}")
    except Exception:  # noqa: BLE001 - the entry is recorded without it
        return None
    return found if isinstance(found, dict) else None


def _turn(pid: str) -> threading.RLock:
    """One sender at a time per printer: a job that ends during a catch-up waits for it, so it is not passed over."""
    with _state_lock:
        return _turns.setdefault(pid, threading.RLock())


def _record_in_ledger(pid: str, job: dict, spool_id, *, spool, origin, client, known=None) -> dict | None:
    """A job without an id is counted (the Checks row), never recorded under an invented one. A printer that waits for
    a catch-up takes its jobs up from the marker, in order, so the marker stays the last contiguous job."""
    jid = str(job.get("job_id") or "")
    if not jid:
        _count(pid, "unidentified")
        log.warning("klipper usage %s: Moonraker's job has no id; it is not recorded (counted in Checks)", pid)
        return None
    spool_id = job_spool_id(job, spool_id)
    with _turn(pid):
        return _send_ended(pid, job, jid, spool_id, spool=spool, origin=origin, client=client, known=known)


def _send_ended(pid: str, job: dict, jid: str, spool_id, *, spool, origin, client, known=None) -> dict | None:
    """The send of a job that just ended, for a caller that holds the printer's turn."""
    _look_after_start(pid)
    if is_waiting(pid):
        done = catch_up(pid, client, ended=(job, spool_id, spool, origin), known=known)
        if done is not None:
            if not done and pid in _from_look:
                _set_waiting(pid, True)     # this job is missed now, not only guessed at: the wait is kept
            return None
    for attempt in range(RETRIES):
        try:
            entry = _entry(pid, job, spool_id, spool=spool, origin=origin)     # reads the registry: the database too
            _send(pid, _number_anew(pid, entry))
            break
        except Exception as exc:  # noqa: BLE001 - refused or away: tried again, then taken up from the marker
            if _recorded_already(exc):
                break
            if _refused(exc):
                _count(pid, "refused")
                log.warning("klipper usage %s: job %s refused (%s); not recorded (counted in Checks)", pid, jid, exc)
                return None
            if attempt == RETRIES - 1:
                _set_waiting(pid, True, {"job": jid, "started": _num(job.get("start_time"))})
                log.warning("klipper usage %s: job %s not recorded (%s); it is taken up from the last recorded job",
                            pid, jid, type(exc).__name__)
                return None
            time.sleep(RETRY_S * (attempt + 1) + random.random())    # jitter: printers that ended together part
    log.info("klipper usage %s: job %s %s recorded (Moonraker deducted it in the inventory)", pid, jid, entry["status"])
    return entry


def catch_up(pid: str, client, *, ended: tuple | None = None, known=None) -> bool | None:
    """`_catch_up` in the printer's turn."""
    with _turn(pid):
        return _catch_up(pid, client, ended, known)


def catch_up_if_waiting(pid: str, client, *, known=None) -> None:
    """The 5-minute round's catch-up: nothing when the printer's jobs no longer wait once its turn has come."""
    with _turn(pid):
        _look_after_start(pid)
        if is_waiting(pid):
            _catch_up(pid, client, known=known)


def go_on() -> int:
    """The owner accepts that Moonraker's history may no longer hold the last recorded job: each waiting printer records
    what its history still holds, at the next 5-minute round. Nothing is taken off a spool. The waiting printers."""
    if not usage_ledger.active():
        return 0
    keep_waiting()      # one that waits only in memory is taken too
    return usage_state.accept_gap()


def _catch_up(pid: str, client, ended: tuple | None = None, known=None) -> bool | None:
    """Record the printer's jobs from the ledger's marker on, oldest first. Only with verified overlap: the history read
    must hold the marker's own job, else a gap or a truncated history leaves the printer waiting, and the marker and
    Moonraker's history as they are, until the owner accepts the gap (`go_on`). A printer with no recorded job yet starts at the first job that was not recorded
    (kept when it began to wait), never at older history. A job the inventory refuses is counted and passed over; one
    whose request was kept goes out as it was kept. `ended` is (job, spool id, spool, origin) of the job that just
    ended, recorded with what the Hub knows of it; the others with what `known(spool id)` gives. True when nothing waits any more; None when nothing waits and `ended`
    is still to be sent."""
    if client is None:
        return False
    try:
        mark = usage_ledger.marker(pid)
        kept = _kept_state(pid)
        start = (kept.get("start") or _unkept.get(pid) or {}) if not mark else {}
        if not mark and not start.get("job"):
            if kept.get("accept"):      # nothing says where the missed jobs begin, and older history is not taken
                _set_waiting(pid, False)
                return None if ended else True
            log.warning("klipper usage %s: no recorded job and no first missed job to start a catch-up from; waiting", pid)
            return False
        first = mark.get("started") or mark.get("ended") if mark else start.get("started")
        jobs = client.history_since(max((first or 0) - 1, 0), CATCH_UP)
    except Exception as exc:  # noqa: BLE001 - the service or the printer is away: the printer keeps waiting
        log.warning("klipper usage %s: catch-up waits (%s)", pid, type(exc).__name__)
        return False
    ids = [str(j.get("job_id") or "") for j in jobs]
    read = len(jobs)
    sought = mark or start      # the job to find again: by its number and, where both are known, its start time
    at = next((i for i, j in enumerate(jobs) if ids[i] == str(sought.get("job"))
               and not _restarted(sought.get("started"), _num(j.get("start_time")))), None)
    if mark and at == 0:
        jobs, ids = jobs[1:], ids[1:]
    elif not mark and at is not None:
        jobs, ids = jobs[at:], ids[at:]
    elif not kept.get("accept"):
        if mark and at is None and pid in _from_look and pid in _looked:     # looked: the table holds no kept wait
            log.warning("klipper usage %s: history was cleared; a job that ended while the Hub was away may be missing",
                        pid)
            _set_waiting(pid, False)
            return None if ended else True
        log.warning("klipper usage %s: Moonraker's history does not hold the %s; waiting", pid,
                    "last recorded job" if mark else "first missed job")
        return False
    for job, jid in zip(jobs, ids):
        if job.get("status") == "in_progress":
            break
        if not jid:
            _count(pid, "unidentified")
            continue
        spool_id, spool, origin = job_spool_id(job, None), None, None
        if ended and jid == str(ended[0].get("job_id")) and not _restarted(
                _num(ended[0].get("start_time")), _num(job.get("start_time"))):
            _, spool_id, spool, origin = ended
        else:
            spool_id = job_spool_id(job, None)
        try:
            if origin is None and spool is None and known is not None:
                spool, origin = known(spool_id)
            _send(pid, _number_anew(pid, _entry(pid, job, spool_id, spool=spool or _spool(spool_id), origin=origin)))
        except Exception as exc:  # noqa: BLE001 - stops here; the marker is the last job that was recorded
            if _recorded_already(exc):
                continue
            if _refused(exc):
                if not _refused_before(exc):    # one refused before was counted then (its end or an earlier catch-up)
                    _count(pid, "refused")
                log.warning("klipper usage %s: catch-up: job %s refused (%s); counted in Checks", pid, jid, exc)
                continue
            log.warning("klipper usage %s: catch-up stopped at job %s (%s)", pid, jid, type(exc).__name__)
            if pid in _from_look:
                _set_waiting(pid, True)     # a missed job that could not be sent: the wait is kept
            return False
    if read >= CATCH_UP:
        return False        # more than one read: the next round or job end goes on from the new marker
    _set_waiting(pid, False)
    return True


def is_waiting(pid: str) -> bool:
    """The printer's jobs wait for a catch-up: as this process knows it, or as the Hub's table kept it (a restart)."""
    with _state_lock:
        if pid in _waiting:
            return True
    return bool(_kept_state(pid).get("waiting"))


def seen() -> int:
    """The owner has read the Checks rows about jobs without an id and refused jobs: they are counted no more. How many
    there were."""
    if not usage_ledger.active():
        return 0
    total = usage_state.klipper_seen()
    with _state_lock:
        total += sum(_unsaved.values())
        _unsaved.clear()
    return total


def forget(pid: str) -> None:
    """A removed printer leaves the Checks rows: its counts and its waiting go. A process that may not write the Hub's
    table (the command line) leaves that to the Hub's 5-minute round."""
    with _state_lock:
        _waiting.discard(pid)
        _from_look.discard(pid)
        _unkept.pop(pid, None)
        for key in [k for k in _unsaved if k[0] == pid]:
            del _unsaved[key]
    if not usage_ledger.active():
        return
    try:
        usage_state.forget_klipper(pid)
    except Exception as exc:  # noqa: BLE001 - the removal itself is done
        log.warning("klipper usage %s: its Checks counts stay for now (%s)", pid, exc)


def kept_printers() -> set[str]:
    """The printers that have a count or wait, as this process knows them and as the Hub's table kept them."""
    if not usage_ledger.active():
        return set()
    try:
        kept = usage_state.klipper_counters()
    except OSError:
        kept = {}
    with _state_lock:
        return set(kept) | _waiting | {pid for pid, _ in _unsaved}


def waiting_printers() -> set[str]:
    """The printers whose jobs wait for a catch-up, as this process knows them and as the Hub's table kept them."""
    if not usage_ledger.active():
        return set()
    try:
        kept = usage_state.klipper_counters()
    except OSError:
        kept = {}
    with _state_lock:
        found = set(_waiting)
    return found | {pid for pid, body in kept.items() if body.get("waiting")}


def counts() -> tuple[int, int, int]:
    """(jobs without an id that were not recorded, jobs the inventory refused, printers waiting for a catch-up), as the
    Hub's table keeps them plus what this process could not write there."""
    try:
        kept = usage_state.klipper_counters() if usage_ledger.active() else {}
    except OSError:
        kept = {}
    with _state_lock:
        unsaved, waiting = dict(_unsaved), set(_waiting)
    total = {field: sum(int(body.get(field) or 0) for body in kept.values()) for field in ("unidentified", "refused")}
    for (_, field), n in unsaved.items():
        total[field] += n
    waiting |= {pid for pid, body in kept.items() if body.get("waiting")}
    return total["unidentified"], total["refused"], len(waiting)


_published: list = [None]  # ENTERPRISE_PG: the printers (id, host, port) whose addresses the Hub's table has now


def _printers_seen(printers: dict) -> list:
    return sorted((pid, p.host or getattr(p, "ip", None), p.port) for pid, p in printers.items())


def publish_addresses_soon(printers: dict) -> None:
    """`publish_addresses` on a thread of its own when the printers changed: name lookups can take seconds."""
    if usage_ledger.active() and _printers_seen(printers) != _published[0]:
        threading.Thread(target=publish_addresses, args=(dict(printers),), daemon=True, name="klipper-addresses").start()


def publish_addresses(printers: dict) -> None:
    """ENTERPRISE_PG: name each Klipper printer's one IPv4 address in the Hub's table, so that a report on the printer
    listener is named by the Hub's printer id (else by its address). An address of two printers names neither. Only
    when the printers changed; a table that cannot be written is tried again at the next change or start."""
    if not usage_ledger.active():
        return
    seen = _printers_seen(printers)
    if seen == _published[0]:
        return
    from ...moonraker_takeover import _addresses

    owners: dict[str, set[str]] = {}
    for pid, p in printers.items():
        for ip in _addresses(p):
            owners.setdefault(str(ip), set()).add(pid)
    try:
        usage_state.replace_addresses({ip: next(iter(ids)) for ip, ids in owners.items() if len(ids) == 1})
    except OSError as exc:
        log.warning("klipper usage: the printers' addresses cannot be kept (%s)", exc)
        return
    _published[0] = seen


# --- which Spoolman does Moonraker report to ----------------------------------------------------------------------

def _parse_host_port(url: str) -> tuple[str, int] | None:
    try:
        u = urllib.parse.urlsplit(url)
        host = (u.hostname or "").lower()
        return (host, u.port or (443 if u.scheme == "https" else 80)) if host else None
    except ValueError:
        return None


def _host_port(url: str) -> tuple[str, int] | None:
    """(host, port) of a URL, None when it has no readable host. An unencoded /, # or ? in a password would make
    urlsplit take part of the credentials for the host, so what comes before the last @ is dropped first. An @ after
    one of those characters is ambiguous when the part before them reads as host[:port] too: `user:123/x@host` and
    `host:7912/x@y` have the same shape, and guessing shows either a password or a wrong host. Those are unreadable."""
    try:
        scheme, sep, rest = url.strip().partition("://")
    except AttributeError:
        return None
    end = next((i for i, c in enumerate(rest) if c in "/?#"), len(rest))
    if "@" in rest[end:] and _parse_host_port(f"{scheme}{sep}{rest[:end].rpartition('@')[2]}"):
        return None
    return _parse_host_port(f"{scheme}{sep}{rest.rpartition('@')[2]}")


def spoolman_address(url: str) -> str | None:
    """A Spoolman URL as host:port, safe to show (it never holds the URL's credentials); None when unreadable."""
    hp = _host_port(url)
    return f"{_host_part(hp[0])}:{hp[1]}" if hp else None


def _resolve(host: str) -> set[str] | None:
    try:
        return {a[4][0] for a in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):     # UnicodeError: a label idna can't encode (empty, or over 63 characters)
        return None


def _is_loopback(addrs: set[str]) -> bool:
    return any(ipaddress.ip_address(a.split("%")[0]).is_loopback for a in addrs)


def _local_addrs() -> set[str]:
    """This machine's addresses. Its name alone often resolves only to a loopback address; _candidate_ips, not
    local_ips: that drops IPv6, and a printer may point at the kit's IPv6 address."""
    out = {"127.0.0.1", "::1"}
    try:
        out |= {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None)}
    except (OSError, UnicodeError):
        pass
    return out | set(pairing._candidate_ips())


def compare_spoolman(server_url: str, kit_url: str, printer_host: str) -> str:
    """Is Moonraker's `[spoolman] server` the kit's `spoolman_url`? "same", "different" or "unknown". A loopback address
    means the machine that holds that setting: the printer on Moonraker's side, the kit on the kit's. So a printer
    pointing at its own loopback is the kit's Spoolman only if the printer is on the kit's machine, or the kit's URL
    names the printer. Only a setting that says loopback in so many words counts: a name that merely resolves to
    loopback HERE (stock Ubuntu's /etc/hosts gives the machine's own name 127.0.1.1) is this machine. Each name is looked
    up at most once per call, and this machine's own addresses found at most once."""
    server, kit = _host_port(server_url), _host_port(kit_url)
    if server is None or kit is None:
        return "unknown"
    if server[1] != kit[1]:
        return "different"
    seen: dict[str, set[str] | None] = {}
    local: set[str] | None = None

    def machine(host: str) -> set[str] | None:
        nonlocal local
        host = host.strip("[]")
        if host not in seen:
            seen[host] = _resolve(host)
        addrs = seen[host]
        if addrs and _is_loopback(addrs):
            if local is None:
                local = _local_addrs()
            return addrs | local
        return addrs

    if _names_loopback(server_url):
        theirs = machine(printer_host)
    else:
        theirs = machine(server[0])
        if theirs is None and server[0] == kit[0]:
            return "same"
    ours = machine(kit[0])
    if theirs is None or ours is None:
        return "unknown"
    return "same" if theirs & ours else "different"


def _names_loopback(url: str) -> bool:
    """Without a lookup: does this URL say, in so many words, the machine holding it?"""
    hp = _host_port(url)
    if hp is None:
        return False
    if hp[0] == "localhost" or hp[0].endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(hp[0]).is_loopback
    except ValueError:
        return False


def spoolman_report(server_config: dict, kit_url: str | None, printer_host: str) -> dict:
    """{"server": host:port or None, never the URL (it may hold a password); "match": "same" | "different" | "unknown" |
    None (no [spoolman] server, or no kit URL to compare with); "warning": the line to show, or None}."""
    section = server_config.get("spoolman")
    server = section.get("server") if isinstance(section, dict) else None
    if not server:
        return {"server": None, "match": None,
                "warning": "Moonraker does not report usage to Spoolman (no [spoolman] section)" if kit_url else None}
    address = spoolman_address(server)
    if not kit_url:
        return {"server": address, "match": None, "warning": None}
    match = compare_spoolman(server, kit_url, printer_host)
    if match == "different" and _own_listener(server, kit_url, printer_host):
        match = "same"
    if address is None:     # a fixed sentence: the unreadable URL itself may hold a password
        warning = "Moonraker's [spoolman] server address cannot be read; usage may not reach this Spoolman"
    elif match == "same":
        warning = None
    elif match == "unknown":
        why = "a name does not resolve here" if _host_port(kit_url) else "this kit's spoolman_url cannot be read"
        warning = f"cannot tell whether Moonraker's Spoolman {address} is this kit's: {why}"
    elif _names_loopback(server):
        warning = f"usage goes to the printer's own {address}, not this kit's Spoolman"
    else:
        warning = f"usage goes to another Spoolman: {address}"
    return {"server": address, "match": match, "warning": warning}


def _own_listener(server: str, kit_url: str, printer_host: str) -> bool:
    """Is `server` the built-in inventory's own listener on this machine? It is never "another" one."""
    from ...inventory_backends import NATIVE_URL
    from ...moonraker_takeover import URL

    return kit_url in (NATIVE_URL, URL) and compare_spoolman(server, URL, printer_host) == "same"


def spoolman_warning(server_config: dict | None, kit_url: str | None, printer_host: str) -> str | None:
    if server_config is None:
        return None
    return spoolman_report(server_config, kit_url, printer_host)["warning"]


def spoolman_connected(client, previous: bool | None = None) -> bool | None:
    """Moonraker's own word on whether it reaches its Spoolman; None when it won't say (no [spoolman] section: 404, or
    an odd answer). A request that fails says nothing new, so `previous` stands: it must not clear a real warning."""
    try:
        v = client.spoolman_status().get("spoolman_connected")
    except NotFound:
        return None
    except MoonrakerError:
        return previous
    except AttributeError:
        return None
    return v if isinstance(v, bool) else None


def with_connection(warning: str | None, connected: bool | None) -> str | None:
    """A warning with Moonraker's connection added: only False says anything (None is "it won't say")."""
    if connected is not False:
        return warning
    lost = "Moonraker cannot reach its Spoolman: usage is not getting there"
    return f"{warning}; {lost}" if warning else lost
