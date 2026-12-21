"""The slot snapshot on disk: what the slot test / calibration job must put back, kept until the restore is confirmed.

`state/printers/<serial>/slottest-snapshot.xml` (state-owned, written atomically; a slottest-snapshot.json from before
is read and moved) is saved BEFORE the first write to the printer and deleted only after a confirmed restore. If it is still there, a job was cut short (the
process was killed, or its restore was not confirmed): the next mapping job (service or CLI) restores from it
first and refuses to go on unless that restore is confirmed; the service also restores from it at start when the
printer is connected and idle.

    {"kind": "slottest" | "calibration", "at": <unix s>,
     "slots": [{"label", "ams_id", "tray_id", "setting": {tray_info_idx, tray_color, tray_type, ...}}],
     "test_colours": ["FA0100FF", ...]}      # the colours the slot test may have written

Loading a spool into a slot drops that slot from the file (`forget`): the owner set it, so a later restore must not
undo the load."""
from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from typing import Callable

from .. import config, datastore_mode, demo, moved_store
from ..profiles import statexml
from . import layout, registry, status
from .connection import PrinterOffline, UnknownPrinter

log = logging.getLogger(__name__)

FILE = "slottest-snapshot.json"      # the JSON name: `statexml` keeps the data in the .xml beside it
CONFIRM_TIMEOUT = 20.0
ONLINE = ('connected', 'needs_developer_mode')
_forget_lock = threading.Lock()      # one `forget` at a time: each reads, changes and rewrites the same file


def path(serial: str):
    if not isinstance(serial, str) or not registry.SERIAL.fullmatch(serial):
        raise ValueError(f"bad serial {serial!r}")
    return demo.where(config.paths().state / "printers" / serial, f"printers/{serial}") / FILE      # the demo keeps its own


def _tables():
    from ..enterprise.store.repos import intake_state_b
    return intake_state_b


def guarded_path(serial: str):
    """The slot snapshot has both an XML authority and a rollback JSON copy. None when it lives in the database."""
    f = path(serial)
    if moved_store.in_database("M08"):
        return None
    datastore_mode.guard_store("M08", statexml.xml_path(f))
    datastore_mode.guard_store("M08", f)
    return f


def _old_form(data) -> bytes:
    """slottest-snapshot.json as the release before wrote it (json.dumps indent 2, no newline), kept current for a rollback."""
    return json.dumps(data, indent=2).encode("utf-8")


def _cleared_by_older_release(serial: str) -> bool:
    """The XML form and the recorded hash of the JSON form are there but the JSON is gone: the release before restored the
    printer and cleared the snapshot (it deletes only the JSON). That settles it: the XML form goes too."""
    f = guarded_path(serial)
    if f.exists() or not statexml.xml_path(f).is_file() or not f.with_name(f.name + ".sha256").is_file():
        return False
    statexml.unlink(guarded_path(serial))
    return True


def save(serial: str, kind: str, slots: list[dict], test_colours=()) -> None:
    """Write the snapshot (raises OSError: the caller must then not touch the printer)."""
    data = {"kind": kind, "at": time.time(),
            "slots": [{"label": s["label"], "ams_id": int(s["ams_id"]), "tray_id": int(s["tray_id"]),
                       "setting": dict(s["setting"])} for s in slots],
            "test_colours": [str(c).upper() for c in test_colours]}
    f = guarded_path(serial)
    if f is None:
        tables = _tables()
        doc = tables.clean({k: v for k, v in data.items() if k != "kind"})
        with moved_store.transaction(f"M08 {serial}") as tx:
            tables.SNAPSHOT.put(tx, {"serial": serial, "corrupt": False, "kind": kind, "doc": doc})
        return
    statexml.write(f, data, mode=0o600, old_format=_old_form)      # the release before reads the JSON form


def _stored(serial: str) -> dict | None:
    """The snapshot's row, or None."""
    with moved_store.reading() as tx:
        return _tables().SNAPSHOT.get(tx, serial)


def load(serial: str) -> dict | None:
    f = guarded_path(serial)
    if f is None:
        row = _stored(serial)
        if row is None:
            return None
        return _checked(None if row["corrupt"] else {**row["doc"], "kind": row["kind"]})
    if _cleared_by_older_release(serial) or not statexml.exists(f):
        return None
    d = statexml.read(guarded_path(serial), mode=0o600)          # a rewrite from the older release's JSON keeps the save's mode
    return _checked(d)


def _checked(d: dict | None) -> dict:
    """What was saved, as the callers use it; None: it could not be read."""
    if d is None:
        # unreadable but present: still a pending restore, with nothing we can trust in it
        return {"kind": "unknown", "slots": [], "test_colours": [], "corrupt": True}
    if not isinstance(d.get("slots"), list):
        return {"kind": "unknown", "slots": [], "test_colours": [], "corrupt": True}
    slots = []
    for s in d["slots"]:
        if isinstance(s, dict) and isinstance(s.get("setting"), dict) and \
                status._int(s.get("ams_id")) is not None and status._int(s.get("tray_id")) is not None:
            slots.append({"label": str(s.get("label") or ""), "ams_id": int(s["ams_id"]),
                          "tray_id": int(s["tray_id"]), "setting": s["setting"]})
    tc = d.get("test_colours")
    return {"kind": str(d.get("kind") or ""), "slots": slots,
            "test_colours": [str(c).upper() for c in tc] if isinstance(tc, list) else []}


def pending(serial: str) -> bool:
    try:
        if guarded_path(serial) is None:
            return _stored(serial) is not None
        return not _cleared_by_older_release(serial) and statexml.exists(guarded_path(serial))
    except ValueError:
        return False


def pending_serials() -> list[str]:
    if moved_store.in_database("M08"):
        with moved_store.reading() as tx:
            rows = _tables().SNAPSHOT.rows(tx)
        return sorted(r["serial"] for r in rows if registry.SERIAL.fullmatch(r["serial"]))
    root = demo.where(config.paths().state / "printers", "printers")
    datastore_mode.guard_store("M08", root)
    if not root.is_dir():
        return []
    return sorted(d.name for d in root.iterdir() if registry.SERIAL.fullmatch(d.name) and pending(d.name))


def clear(serial: str) -> None:
    f = guarded_path(serial)
    if f is None:
        with moved_store.transaction(f"M08 {serial}") as tx:
            _tables().SNAPSHOT.delete(tx, {"serial": serial})
        return
    statexml.unlink(f)       # both forms: a left-over slottest-snapshot.json would be a pending restore again


def forget(serial: str, ams_id: int, tray_id: int) -> None:
    """Drop one slot from a pending snapshot (it was loaded since); the file goes when no slot is left."""
    held = moved_store.transaction(f"M08 {serial}") if moved_store.in_database("M08") else contextlib.nullcontext()
    with _forget_lock, held:
        snap = load(serial)
        if snap is None or snap.get("corrupt"):
            return
        keep = [s for s in snap["slots"] if (s["ams_id"], s["tray_id"]) != (int(ams_id), int(tray_id))]
        if len(keep) == len(snap["slots"]):
            return
        if keep:
            save(serial, snap["kind"], keep, snap["test_colours"])
        else:
            clear(serial)


# ---------------------------------------------------------------- restoring from the file

def trays(report: dict) -> dict[tuple[int, int], dict]:
    """(ams_id, tray_id) -> raw tray dict; each external holder as (its id, 0) (`layout.raw_trays`)."""
    return layout.raw_trays(report)


def _norm(colour) -> str:
    c = (colour if isinstance(colour, str) else '').upper()
    return '' if c in ('', '00000000') else c


def same(setting: dict, tray: dict | None) -> bool:
    """The tray shows that setting (preset, type, colour)."""
    t = tray or {}
    return (status._s(t.get('tray_info_idx')) == status._s(setting.get('tray_info_idx'))
            and status._s(t.get('tray_type')) == status._s(setting.get('tray_type'))
            and _norm(t.get('tray_color')) == _norm(setting.get('tray_color')))


def _failed(reply) -> bool:
    return isinstance(reply, dict) and str(reply.get('result', '')).lower() != 'success'


def restore(manager, serial: str, on_step: Callable[[str], None] | None = None,
            timeout: float = CONFIRM_TIMEOUT) -> list[str]:
    """Put back the slots of a pending snapshot that still show one of its test colours, and confirm it from the
    report. Returns the problems; [] means confirmed (or nothing pending) and the file is gone. The caller makes
    sure the printer is idle and nothing else writes to it.

    The snapshot may be old (the process was killed, the restore runs at the next start), and the owner may have
    changed a slot since (another spool, RFID, Studio, the touchscreen): only what a mapping wrote is undone. The
    slot test writes only its test colours, so a slot is put back only while its colour is one of the snapshot's
    `test_colours`; every other slot is left as is (logged). The calibration writes no slot setting at all, so a
    calibration snapshot puts nothing back. That one rule covers a snapshot of any age (also one older than ten
    minutes). The final check that no test colour is left looks only at the snapshot's own slots: a spool loaded
    since (`forget`) whose real colour equals a test colour must not block mapping."""
    snap = load(serial)
    if snap is None:
        return []
    if snap.get("corrupt"):
        return [f"the saved slot snapshot cannot be read, so the slots an interrupted mapping changed are unknown. "
                f"Test colours look like near-pure red FAnn00FF (the first two digits F7 to FE): set the filament "
                f"of any slot showing such a colour again, on the printer or in Bambu Studio, then delete "
                f"{statexml.xml_path(path(serial))} and map again"]
    if manager.state(serial) not in ONLINE:
        return ["The printer is offline, so the slots an interrupted mapping changed cannot be put back yet."]
    report = manager.wait_report(serial, lambda r: True, 0)
    if report is None:
        return ["The printer is offline, so the slots an interrupted mapping changed cannot be put back yet."]
    if on_step is not None:
        on_step("Restoring the slots an interrupted mapping changed")
    problems: list[str] = []
    now = trays(report)
    printer = registry.load().get(serial)
    kinds = layout.kinds(report, printer.model if printer is not None else None)   # "ext": the model's addressing
    pending_slots = []
    tests = set(snap["test_colours"])
    for s in snap["slots"]:
        key = (s["ams_id"], s["tray_id"])
        if same(s["setting"], now.get(key)):
            continue
        if _norm((now.get(key) or {}).get('tray_color')) not in tests:
            log.info("%s: slot %s changed since the %s snapshot, left as is", registry.log_label(serial), s["label"],
                     snap["kind"])
            continue
        try:
            guarded_path(serial)
            reply = manager.set_slot(serial, key[0], key[1], s["setting"], kind=kinds.get(key[0]))
        except (PrinterOffline, UnknownPrinter):
            problems.append(f"{s['label']}: not restored (the printer went offline); it may still hold a test colour")
            continue
        if _failed(reply):
            problems.append(f"{s['label']}: restore refused ({reply.get('reason') or reply.get('result')}); "
                            f"it may still hold a test colour")
            continue
        pending_slots.append(s)
    if pending_slots:
        last: dict = {}

        def back(r: dict) -> bool:
            last['t'] = trays(r)
            return all(same(s["setting"], last['t'].get((s["ams_id"], s["tray_id"]))) for s in pending_slots)
        if manager.wait_report(serial, back, timeout) is None:
            seen = last.get('t', {})
            for s in pending_slots:
                if not same(s["setting"], seen.get((s["ams_id"], s["tray_id"]))):
                    problems.append(f"{s['label']}: restore not confirmed by the printer; it may still hold a "
                                    f"test colour")
    if not problems and snap["test_colours"]:
        final = trays(manager.wait_report(serial, lambda r: True, 0) or {})
        for s in snap["slots"]:              # only the snapshot's own slots (a forgotten slot was loaded since)
            t = final.get((s["ams_id"], s["tray_id"])) or {}
            if _norm(t.get('tray_color')) in tests:
                problems.append(f"{s['label']}: test colour {t.get('tray_color')} still in the slot")
    if problems:
        log.warning("%s: restore from the saved slot snapshot not confirmed: %s", registry.log_label(serial), problems)
        return problems
    clear(serial)
    log.info("%s: slots restored from the saved slot snapshot (%s)", registry.log_label(serial), snap["kind"])
    return []
