"""AMS model (units and slots read from a report) and the per-printer slot map store.

Units and labels come from `layout.build` (A1 ... Z4, AA1 ..., HT-A ..., Ext / Ext-L / Ext-R), the builder
`status` uses too, so the app, the status join and the slot map agree. The slot map ties each label to the
printer's own global slot id once calibrated; until then `default_global` is the guess. It also keeps the layout
fingerprint the map was made for (`fingerprint`) and `stale` (the printer's layout changed since).

The decoding a printer uses (P3): each slot's `global_id` (what calibration saw the printer report, or for a slot
the job skipped the proven scheme's number), `scheme` (the numbering scheme calibration proved, None when none was
proven), and `learned` (numbers a print taught: `usage`, exactly one loaded slot held the sliced filament).
`mismatch_streak` / `suspect`: prints whose decoded slot held another filament; two in a row make the map suspect
(observe until re-mapped; `mapping.LayoutWatch` re-maps when the printer is idle)."""
from __future__ import annotations

import contextlib
import json
import threading
import time
from dataclasses import dataclass, field

from .. import config, datastore_mode, demo, moved_store
from ..profiles import statexml
from . import hardware, layout, registry
from .status import EXT, EXT_ID, HT_BASE, _s  # noqa: F401 - EXT/EXT_ID re-exported
from .status import _int as status_int

FILE = "slotmap.json"      # the JSON name: `statexml` keeps the data in slotmap.xml and moves this file on first read


@dataclass
class Slot:
    tray_id: int
    label: str
    global_id: int | None
    type: str = ""
    color: str = ""
    preset: str = ""


@dataclass
class Unit:
    ams_id: int
    kind: str          # ams-type key ("ams", "ams_2pro", "ams_ht", "ams_lite", "generic") or "ext"
    label: str
    slots: list[Slot] = field(default_factory=list)


@dataclass
class SlotMap:
    slots: dict[str, dict] = field(default_factory=dict)   # label -> {ams_id, tray_id, global_id}
    calibrated: bool = False
    observe: bool = True
    updated: float | None = None
    fingerprint: list | None = None     # `layout` fingerprint of the hardware this map was made for
    stale: bool = False                 # the printer's layout changed since: re-map (auto when idle)
    scheme: str | None = None           # the numbering scheme calibration proved (`hardware.Scheme` key)
    learned: dict[str, str] = field(default_factory=dict)   # printer number (str) -> label, learned from prints
    mismatch_streak: int = 0            # prints in a row whose decoded slot held another filament than sliced
    suspect: bool = False               # two such prints: logging only (observe) until a re-map (auto when idle)
    by_user: dict[str, dict] = field(default_factory=dict)  # label -> {by: user | user-unverified, at[, nozzle]}:
                                                            # the owner said which slot this is (manual.py)
    job_file: str | None = None         # the calibration job file this printer answered (minimal | project): G3


def default_global(ams_id: int, tray_id: int, model=None, hw: hardware.Hardware | None = None) -> int:
    """Best guess of the printer's global slot id before calibration: the model's first numbering scheme
    (`hardware.ModelInfo.numbering`; no model / unknown model: legacy = ams_id*4+tray, an HT unit its id). A slot
    that scheme cannot number falls back to legacy. Calibration learns the real scheme (P3). `hw`: an already
    loaded `hardware.Hardware` (one load for many slots)."""
    hw = hw or hardware.load()
    mi = hw.model(model)
    for key in mi.numbering[:1] + ('legacy',):
        try:
            return hw.scheme(key).encode(ams_id, tray_id)
        except (KeyError, ValueError):
            continue
    return ams_id if ams_id >= HT_BASE else ams_id * 4 + tray_id


def scheme_global(ams_id: int, tray_id: int, scheme: str | None, model=None,
                  hw: hardware.Hardware | None = None) -> int:
    """The printer's number for a slot under a proven `scheme` (an external holder keeps its own id, the number
    Bambu uses for a virtual tray); without one, or one that cannot number the slot, `default_global`."""
    hw = hw or hardware.load()
    if scheme:
        mi = hw.model(model)
        if any(x.id == ams_id for x in mi.externals) or ams_id in layout.EXT_DEFAULT:
            return int(ams_id)
        try:
            return hw.scheme(scheme).encode(ams_id, tray_id)
        except (KeyError, ValueError):
            pass
    return default_global(ams_id, tray_id, model, hw)


def _slot(label: str, gid: int | None, tray_id: int, t: dict) -> Slot:
    return Slot(tray_id=tray_id, label=label, global_id=gid, type=_s(t.get('tray_type')),
                color=_s(t.get('tray_color')), preset=_s(t.get('tray_info_idx')))


def units(report: dict, model=None) -> list[Unit]:
    """AMS units (ordered by ams_id) plus the external spool holders (`vir_slot[]`, `vt_tray`) from a merged
    report, built by `layout.build` (the same units and labels `status` shows). `model`: the printer's model
    code or name (`printer_model(serial)`), None = generic."""
    out: list[Unit] = []
    hw = hardware.load()
    mi = hw.model(model)
    for u in layout.build(report, mi, hw).units:
        if u.kind == layout.EXT_KIND:
            out.append(Unit(u.ams_id, u.kind, u.label, [_slot(s.label, u.ams_id, s.tray_id, s.raw)
                                                        for s in u.slots]))
            continue
        out.append(Unit(u.ams_id, u.kind, u.label,
                        [_slot(s.label, default_global(u.ams_id, s.tray_id, mi, hw), s.tray_id, s.raw)
                         for s in u.slots]))
    return out


def printer_model(serial: str) -> str | None:
    """The model code or name the registry has for a printer (None when unknown)."""
    try:
        p = registry.load().get(serial)
    except datastore_mode.DatastoreRefused:
        raise
    except Exception:  # noqa: BLE001 - a broken registry file: generic handling, never a crash here
        return None
    return (p.model or None) if p is not None else None


def _file(serial: str):
    return demo.where(config.paths().state / "printers" / serial / FILE, f"printers/{serial}/{FILE}")


def _tables():
    from ..enterprise.store.repos import intake_state_b
    return intake_state_b


def _guard_map(serial: str):
    """The map file, guarded; None when the map lives in the database."""
    if moved_store.in_database("M03"):
        return None
    path = _file(serial)
    datastore_mode.guard_store("M03", statexml.xml_path(path))
    return path


def _current_labels(slots: dict, model) -> dict:
    """Slot-map keys under an older external label ("Ext" on the H2D) renamed to the current one ("Ext-L"); a
    key the current label already has wins. In memory only: the file changes at the next save."""
    names = layout.aliases(model)
    if not names or not any(k in names for k in slots):
        return slots
    out = {k: v for k, v in slots.items() if k not in names}
    for k, v in slots.items():
        if k in names:
            out.setdefault(names[k], v)
    return out


def _old_form(data) -> bytes:
    """slotmap.json as the release before wrote it (json.dumps indent 2, no newline), kept current for a rollback."""
    return json.dumps(data, indent=2).encode("utf-8")


def _stored_map(serial: str) -> dict | None:
    with moved_store.reading() as tx:
        row = _tables().SLOT_MAP.get(tx, serial)
    if row is None:
        return None
    d = dict(row["doc"])
    order, slots = d.pop("slot_order", None), d.get("slots")
    if isinstance(order, list) and isinstance(slots, dict):     # jsonb does not keep the order of keys
        d["slots"] = {k: slots[k] for k in [*(x for x in order if x in slots), *(x for x in slots if x not in order)]}
    return d


def load_map(serial: str) -> SlotMap:
    with _SAVE_LOCK:        # a read that rewrites the XML (a JSON an older release changed) must not undo a save
        path = _guard_map(serial)
        # slotmap.xml; a slotmap.json from before is moved on the way
        d = _stored_map(serial) if path is None else statexml.read(path, mode=0o600)
    if d is None:
        return SlotMap()
    slots = d.get('slots')
    fp = d.get('fingerprint')
    model = printer_model(serial)
    slots = _current_labels(slots, model) if isinstance(slots, dict) else {}
    scheme = d.get('scheme')
    learned = d.get('learned')
    names = layout.aliases(model)
    learned = {str(k): names.get(v, v) for k, v in learned.items()
               if isinstance(v, str) and status_int(k) is not None} if isinstance(learned, dict) else {}
    streak = d.get('mismatch_streak')
    return SlotMap(slots=slots, calibrated=bool(d.get('calibrated')),
                   observe=bool(d.get('observe', True)), updated=d.get('updated'),
                   fingerprint=fp if isinstance(fp, list) else None, stale=bool(d.get('stale')),
                   scheme=scheme if isinstance(scheme, str) and scheme else None, learned=learned,
                   mismatch_streak=streak if isinstance(streak, int) and streak >= 0 else 0,
                   suspect=bool(d.get('suspect')),
                   by_user={k: v for k, v in (d.get('by_user') or {}).items()
                            if isinstance(v, dict) and v.get('by') in ('user', 'user-unverified') and k in slots}
                   if isinstance(d.get('by_user'), dict) else {},
                   job_file=d.get('job_file') if d.get('job_file') in ('minimal', 'project') else None)


# Every slot-map save in this process (mapping job, layout watch, usage) runs under this lock, so a
# compare-and-save (`save_map_if`) cannot interleave with another save. `updated` only grows, so it identifies the
# version a reader saw.
_SAVE_LOCK = threading.RLock()
_last_updated = 0.0


def _held(serial: str):
    """The database's hold on one printer's slot map, for other processes; in the file modes `_SAVE_LOCK` is all."""
    return moved_store.transaction(f"M03 {serial}") if moved_store.in_database("M03") else contextlib.nullcontext()


def save_map(serial: str, m: SlotMap) -> None:
    global _last_updated
    with _SAVE_LOCK:
        path = _guard_map(serial)
        m.updated = _last_updated = max(time.time(), _last_updated + 0.001)
        data = {'slots': m.slots, 'calibrated': m.calibrated, 'observe': m.observe, 'updated': m.updated,
                'fingerprint': m.fingerprint, 'stale': m.stale, 'scheme': m.scheme, 'learned': m.learned,
                'mismatch_streak': m.mismatch_streak, 'suspect': m.suspect, 'by_user': m.by_user,
                'job_file': m.job_file}
        if path is None:
            tables = _tables()
            with _held(serial) as tx:
                tables.SLOT_MAP.put(tx, {"serial": serial, "updated": m.updated,
                                         "doc": tables.clean({**data, "slot_order": list(m.slots)})})
            return
        statexml.write(path, data, mode=0o600, old_format=_old_form)


def save_map_if(serial: str, m: SlotMap, stamp) -> bool:
    """Save `m` only if the saved map is still the version read (its `updated` == `stamp`); False (nothing
    written) when another save came in between."""
    with _SAVE_LOCK, _held(serial):
        if load_map(serial).updated != stamp:
            return False
        save_map(serial, m)
        return True
