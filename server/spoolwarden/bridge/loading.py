"""Loading a Spoolman spool into a printer's AMS slot, and unloading it again.

`load(manager, sm, serial, label, spool_id, dry)`:
  1. the printer must be in the registry, the spool in Spoolman (not archived), the printer connected with a
     known `gcode_state`, the slot known (the calibrated slot map's address, else the report's units
     (`ams.units`: A1 ... Z4, AA1 ..., HT-A ..., Ext or Ext-L / Ext-R)). a print does not block a
     load (the owner loads a spool into a free slot while printing, as the scanner allowed); only the slot that
     feeds the running job is refused (`SlotInUse`: `ams.tray_now`, and an extruder's `snow` when the report has
     it; on a multi-nozzle or unknown model without `snow`, every slot in the job's `mapping`, and
     every slot while the job has no `mapping` yet, when the printer is asked for a pushall, at most every 30 s),
     and a slot mapping or calibration job (`mapping.load_guard`). Mapping and the slot test keep
     `slottest.check_idle`;
  2. nozzle size: the report's top-level `nozzle_diameter`, else `device.nozzle.info[].diameter` of the slot's
     extruder (bits 8-11 of the unit's `info`; id 0 when the report does not say), else 0.4 with
     `nozzle_assumed: true` in the result (never refused for a missing size); preset =
     `profiles.preset_for(filament, model, nozzle_mm)`; None -> `NoPreset`, nothing sent. Never a Generic
     preset, never an invented id: `tray_info_idx` is the preset's `filament_id`;
  3. `ams_filament_setting` (`Manager.set_slot`): `tray_info_idx`, `tray_color` (Spoolman `color_hex` + "FF"),
     `tray_type` (the preset's Bambu filament_type, not the Spoolman material), `setting_id` (the preset's,
     from the live upload, else ""), nozzle temps from the preset (ints); then the next reports must show it
     (CONFIRM_TIMEOUT). A refused write raises `SlotWriteFailed` and Spoolman is untouched; a write that is not
     confirmed in time is reported (`confirmed: false`, `problems`), not raised, and Spoolman is still updated;
  4. Spoolman (under the inventory lock): every other spool at "<printer name> – AMS <label>" goes back to its
     `extra.prev_location` (its home; with none recorded, where the placement rules put it, as `auto_location`
     does: `inventory.send_back`) and its prev_location is cleared (placed nowhere: it has no location and the
     answer names none); the spool moves to that location with its previous
     location and the time of the load in `extra.prev_since` beside it (a spool coming from another printer slot
     keeps the prev_location and the time it already had). A spool is checked out from the load until it is sent
     back, whether or not it had a place: the time in `prev_since` marks it (`inventory.checked_out`).
  `sealed_location` (load, unload, clear) is kept for callers and no longer used: a spool with no home is placed by
  the placement rules, not put in "Sealed stock".
  Loads into the same printer slot are serialised (a lock per (serial, label)): the last one wins on the printer
  and in Spoolman, and Spoolman ends with exactly one spool at that location. The write phase holds the printer
  against slot mapping (`mapping.load_guard`: refused at once with `mapping.AlreadyRunning` while a mapping job
  runs in this or another process; loads do not exclude each other); a confirmed-sent write also drops that slot
  from a pending slot snapshot (`snapshot.forget`), so restoring an interrupted mapping never undoes a load.
  `dry=True` runs every check and returns the plan (`command`, `moved_back`, the spool as it would be) without
  writing anything to the printer or Spoolman.

`unload(manager, sm, serial, label, dry)`: Spoolman only, the printer's slot setting is left as it is (no MQTT
command, so it works whatever the printer is doing): every spool at that slot's location goes back to its
prev_location (or, with none, where the placement rules put it).

Both return `{spool, slot: {label, ams_id, tray_id, location}, preset, dry_run, moved_back: [{id, location}]}`;
load adds `confirmed` (None on a dry run), `problems`, `nozzle_mm`, `nozzle_assumed` and, on a dry run, `command`.

Errors (the API maps them):
  NoPreset                     -> 409 no_preset
  SlotInUse                    -> 409 slot_in_use (the target slot feeds the running print)
  slottest.NoStatus            -> 409 printer_offline (no gcode_state reported yet)
  mapping.AlreadyRunning      -> 409 already_running (slot mapping holds the printer)
  connection.PrinterOffline    -> 409 printer_offline (also when the printer drops during the write)
  connection.UnknownPrinter    -> 404 not_found (printer not in the registry)
  NotFound                     -> 404 not_found (unknown slot, unknown or archived spool, empty slot on unload)
  SlotWriteFailed              -> the printer refused the write (e.g. Developer Mode needed); nothing in Spoolman
  inventory_client.InventoryError -> the inventory failed (after a confirmed printer write: the slot is already set)"""
from __future__ import annotations

from spoolwarden.inventory_port import inventory_provider

import contextlib
import logging
import threading
import time

from .. import event_sink, inventory, profiles
from ..profiles import builds
from ..inventory_client import InventoryError
from . import ams, hardware, layout, mapping, registry, slottest, snapshot, status
from .connection import PrinterOffline, UnknownPrinter
from .models import model_name

log = logging.getLogger(__name__)

CONFIRM_TIMEOUT = 10.0            # seconds for a report to show the new slot setting
DEFAULT_NOZZLE = 0.4              # assumed when the report gives no nozzle size (`nozzle_assumed: true`)
SEALED = "Sealed stock"
SLOT_MARK = f" {status.DASH} AMS "   # every printer-slot location contains this

_SLOT_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_SLOT_LOCKS_GUARD = threading.Lock()
MAPPING_PUSHALL_GAP = 30.0        # a job without a mapping asks the printer for a pushall at most this often (s)
_PUSHALL_AT: dict[str, float] = {}
_PUSHALL_GUARD = threading.Lock()
_clock = time.monotonic


class NoPreset(Exception):
    """No preset of the owner's matches this filament on this printer and nozzle; nothing was sent."""


class NotFound(Exception):
    """Unknown slot or spool (or nothing in the slot to unload)."""


class SlotInUse(Exception):
    """The target slot feeds the print that is running now; nothing was changed."""


def _feeding(report: dict) -> set[tuple[int, int]]:
    """(ams_id, tray_id) of the slots feeding the job now: `ams.tray_now` and, when the report has them, each
    extruder's `snow` ((ams_id << 8) | tray_id; 0xFFFF / 0xFF.. = none)."""
    out = set()
    tag = status.tray_now_tag(status._d(status._d(report).get("ams")).get("tray_now"))
    if tag:
        a, t = tag.split(":")
        out.add((int(a), int(t)))
    for e in status._l(status._d(status._d(status._d(report).get("device")).get("extruder")).get("info")):
        v = status._int(e.get("snow"))
        if v is not None and 0 <= v < 0xFF00 and (v >> 8) != 0xFF:
            out.add((v >> 8, v & 0xFF))
    return out


def reported_nozzles(report: dict) -> int | None:
    """How many nozzles the report says the printer has (`device.extruder.info` entries), None when it does not say.
    Used for a printer whose model is empty or unknown; a known model's own count wins."""
    n = len(status._l(status._d(status._d(status._d(report).get("device")).get("extruder")).get("info")))
    return n or None


def _has_snow(report: dict) -> bool:
    infos = status._l(status._d(status._d(status._d(report).get("device")).get("extruder")).get("info"))
    return any("snow" in e for e in infos)


def _job_labels(serial: str, model, report: dict) -> set[str] | None:
    """The labels of every slot the running job's `mapping` names, or None when the report has no mapping. Decoded
    with the calibrated slot map, and also with every numbering scheme the model may use (a union: this only ever
    refuses more, )."""
    raw = status._d(report).get("mapping")
    if not isinstance(raw, list) or not raw:
        return None
    hw = hardware.load()
    mi = hw.model(model)
    smap = ams.load_map(serial)
    by_global = {}
    if smap.calibrated:
        for lab, a in smap.slots.items():
            g = status._int(a.get("global_id")) if isinstance(a, dict) else None
            if g is not None:
                by_global[g] = lab
    out = set()
    for v in raw:
        g = status._int(v)
        if g is None or g < 0:
            continue
        if g in by_global:
            out.add(by_global[g])
        for key in mi.numbering or ("legacy",):
            try:
                dec = hw.scheme(key).decode(g)
            except KeyError:
                continue
            lab = layout.label_for(dec[0], dec[1], mi, hw) if dec else None
            if lab:
                out.add(lab)
    return out


def in_use(serial: str, model, report: dict, ams_id: int, tray_id: int, label: str,
           on_no_mapping=None) -> str | None:
    """Why this slot may not be changed now (None: it may). Only while a job is active: the slot that
    feeds it (`tray_now`, an extruder's `snow`). On a model with more than one nozzle whose report has no `snow`, `tray_now` shows one nozzle only, so every slot in the job's `mapping` counts as in use, and an
    active job without a `mapping` refuses every slot (fails closed). An unknown model (nozzle count not known)
    takes its nozzle count from the report (`device.extruder.info`, ); when the report does not say
    either it is treated as one with more than one nozzle. `on_no_mapping()` is called on that last refusal."""
    gs = status._s(status._d(report).get("gcode_state"))
    if gs not in status.ACTIVE:
        return None
    if (ams_id, tray_id) in _feeding(report):
        return f"{label} feeds the print that is running ({gs})"
    mi = hardware.load().model(model)
    nozzles = mi.nozzles if mi.known else reported_nozzles(report)   # 
    if (nozzles is None or nozzles > 1) and not _has_snow(report):
        labels = _job_labels(serial, model, report)
        if labels is None:
            if on_no_mapping is not None:
                on_no_mapping()
            return f"the running print ({gs}) does not say yet which slots it uses"
        if label in labels:
            return f"{label} is used by the print that is running ({gs})"
    return None


def check_slot_free(manager, serial: str, report: dict, ams_id: int, tray_id: int, label: str, model=None) -> None:
    """Raise PrinterOffline / NoStatus unless the printer is connected and says what it is doing; SlotInUse when
    `in_use` says so. A print on other slots does not refuse."""
    if manager.state(serial) not in slottest.ONLINE:
        raise PrinterOffline(serial)
    gs = status._s(status._d(report).get("gcode_state"))
    if gs in ("", "UNKNOWN"):
        raise slottest.NoStatus(serial)
    why = in_use(serial, model, report, ams_id, tray_id, label, lambda: ask_for_mapping(manager, serial))
    if why:
        raise SlotInUse(f"{why}; set it once the print is done, or pick another slot")


def ask_for_mapping(manager, serial: str) -> None:
    """A job without a `mapping`: ask the printer for a full report, which carries it, so the next load is
    not refused for the whole print. At most once per MAPPING_PUSHALL_GAP s per printer; best effort."""
    now = _clock()
    with _PUSHALL_GUARD:
        last = _PUSHALL_AT.get(serial)
        if last is not None and now - last < MAPPING_PUSHALL_GAP:
            return
        _PUSHALL_AT[serial] = now
    try:
        manager.request_pushall(serial)
    except Exception:  # noqa: BLE001 - the refusal stands either way
        log.warning("printer %s: could not ask for a full report", serial, exc_info=True)


class SlotWriteFailed(Exception):
    """The printer refused the slot write (its reply is the message); Spoolman was not changed."""


def _slot_lock(serial: str, label: str) -> threading.Lock:
    with _SLOT_LOCKS_GUARD:
        return _SLOT_LOCKS.setdefault((serial, label), threading.Lock())


def _printer(serial: str) -> registry.Printer:
    p = registry.load().get(serial)
    if p is None:
        raise UnknownPrinter(serial)
    return p


def _spool(sm, spool_id) -> dict:
    try:
        s = inventory_provider(sm).get_spool(int(spool_id))
    except (TypeError, ValueError) as e:
        raise NotFound(f"spool {spool_id!r} not found") from e
    except InventoryError as e:
        if e.status == 404:
            raise NotFound(f"spool {spool_id} not found") from e
        raise
    if not isinstance(s, dict) or s.get("id") is None:
        raise NotFound(f"spool {spool_id} not found")
    if s.get("archived"):
        raise NotFound(f"spool {spool_id} is archived")
    return s


def _address(serial: str, report: dict, label: str) -> tuple[int, int, str | None, str | None] | None:
    """(ams_id, tray_id, unit kind, older label) of a slot: the calibrated map's address, else the report's."""
    model = ams.printer_model(serial)
    lay = layout.build(report or {}, model)
    kinds = {u.ams_id: u.kind for u in lay.units}
    for x in lay.model.externals:       # a holder the live report does not list right now is still external
        kinds.setdefault(x.id, layout.EXT_KIND)
    alias = next((s.alias for u in lay.units for s in u.slots if s.label == label), None)
    m = ams.load_map(serial)
    a = m.slots.get(label) if m.calibrated else None
    if isinstance(a, dict) and status._int(a.get("ams_id")) is not None and status._int(a.get("tray_id")) is not None:
        aid = int(a["ams_id"])
        return aid, int(a["tray_id"]), kinds.get(aid), alias
    for u in lay.units:
        for s in u.slots:
            if s.label == label:
                return u.ams_id, s.tray_id, u.kind, s.alias
    return None


def _label(serial: str, label: str) -> str:
    """An older external label ("Ext" on the H2D) names the holder's current one ("Ext-L")."""
    return layout.aliases(ams.printer_model(serial)).get(label, label)


def _mm(v) -> float | None:
    try:
        n = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n > 0 else None


def _extruder(report: dict, ams_id: int) -> int | None:
    """The extruder an AMS unit feeds, when the report says so: bits 8-11 of the unit's hex `info` (H2D/X2D, as
    Home Assistant's bambulab integration reads it). None when the report does not say (or for the Ext holder)."""
    for u in status._l(status._d(status._d(report).get("ams")).get("ams")):
        if status._int(u.get("id")) == ams_id:
            info = u.get("info")
            if isinstance(info, str) and info.strip():
                try:
                    return (int(info, 16) >> 8) & 0xF
                except ValueError:
                    return None
            return None
    return None


def _nozzle(report: dict, ams_id: int) -> tuple[float, bool]:
    """(nozzle mm, assumed) for the slot's unit: the top-level `nozzle_diameter`; else
    `device.nozzle.info[].diameter` of the unit's extruder (id 0 when the report does not say which); else 0.4,
    assumed."""
    p = status._d(report)
    n = _mm(p.get("nozzle_diameter"))
    if n is not None:
        return n, False
    infos = status._l(status._d(status._d(p.get("device")).get("nozzle")).get("info"))
    ex = _extruder(report, ams_id)
    want = 0 if ex is None else ex
    for e in infos:
        if status._int(e.get("id")) == want:
            n = _mm(e.get("diameter"))
            if n is not None:
                return n, False
    return DEFAULT_NOZZLE, True


def _colour(filament: dict) -> str:
    c = (status._s(filament.get("color_hex")) or "000000").upper().lstrip("#")
    return c + "FF" if len(c) == 6 else c


def _tray_at(report: dict, ams_id: int, tray_id: int) -> dict:
    return layout.raw_trays(report).get((ams_id, tray_id), {})


def _shows(report: dict, ams_id: int, tray_id: int, setting: dict) -> bool:
    t = _tray_at(report, ams_id, tray_id)
    return (status._s(t.get("tray_info_idx")) == setting["tray_info_idx"]
            and status._s(t.get("tray_type")) == setting["tray_type"]
            and status._s(t.get("tray_color")).upper() == setting["tray_color"])


def _prev(s: dict) -> str:
    return inventory.prev_entry(s)[0]


def checked_out(s: dict) -> bool:
    return inventory.checked_out(s)


def _is_slot_location(loc: str) -> bool:
    """A printer slot: a Bambu AMS location, or "<Klipper printer name> – <label>"."""
    loc = loc or ""
    if SLOT_MARK in loc:
        return True
    if f" {status.DASH} " not in loc:
        return False
    return any(loc.startswith(f"{n} {status.DASH} ") for n in registry.klipper_names())


def _slot_from_location(loc: str | None) -> str:
    loc = loc or ""
    if SLOT_MARK in loc:
        return loc.split(SLOT_MARK, 1)[1].strip()
    if f" {status.DASH} " in loc:
        return loc.split(f" {status.DASH} ", 1)[1].strip()
    return ""


def _send_back(sm, spools: list[dict], dry: bool, *, kind: str = "spool.unloaded",
               slot: str | None = None) -> list[dict]:
    """Send each spool back (`inventory.send_back`: to its home, else where the placement rules put it) and report it."""
    out = []
    for s in sorted(spools, key=lambda s: s["id"]):
        dest = inventory.send_back(sm, s, dry=dry)
        if not dry:
            home, since = inventory.prev_entry(s)
            if kind == "slot.cleared":
                event_sink.emit_spool("slot.cleared", s, s["id"], slot=slot or _slot_from_location(s.get("location")),
                                      before_location=s.get("location"), after_location=dest or None,
                                      before_since=since, before_home=home)
            else:
                event_sink.emit_spool("spool.unloaded", s, s["id"], before_location=s.get("location"),
                                      after_location=dest or None, before_since=since, before_home=home,
                                      before_slot=slot or _slot_from_location(s.get("location")))
        out.append({"id": s["id"], "location": dest})
    return out


def _occupants(sm, loc: str, except_id=None, also: str | None = None) -> list[dict]:
    """Spools at `loc` (or at `also`, the slot's location under its older label) other than `except_id`."""
    locs = {loc, also} - {None}
    return [s for s in (inventory_provider(sm).list_spools() or []) if s.get("location") in locs and s.get("id") != except_id]


def report_loaded(before: dict, patch: dict, label: str) -> None:
    """spool.loaded for a spool a load just moved into slot `label` (`patch` is `_target_patch`'s; empty: no move)."""
    if patch:
        event_sink.emit_spool("spool.loaded", before, before.get("id"), before_location=before.get("location"),
                              after_location=patch["location"], before_slot=_slot_from_location(before.get("location")),
                              after_slot=label)


def _target_patch(s: dict, loc: str) -> dict:
    cur = s.get("location") or ""
    if cur == loc:
        return {}
    if _is_slot_location(cur):                              # slot-to-slot moves keep the original shelf and its time
        prev, since = inventory.prev_entry(s)
    else:
        prev, since = cur, inventory._now()
    return {"location": loc, "extra": {**(s.get("extra") or {}), **inventory.prev_extra(prev, since)}}


def _preset_view(p: profiles.PresetRef) -> dict:
    return {"filament_id": p.filament_id, "name": p.name, "nozzle_temp_min": p.nozzle_temp_min,
            "nozzle_temp_max": p.nozzle_temp_max, "filament_type": p.filament_type}


def _current_slot_locations(serial: str, label: str, alias: str | None) -> tuple[str, str, str | None]:
    """Refresh the name under the inventory lock before changing a spool."""
    try:
        if registry.slot_rename_pending(serial):
            raise SlotInUse("Finish the printer rename before moving spools in its slots.")
    except registry.RenameBlocked as e:
        raise SlotInUse(str(e)) from None
    name = registry.display_name(_printer(serial))
    return name, status.location(name, label), status.location(name, alias) if alias else None


def load(manager, sm, serial: str, label: str, spool_id, dry: bool, *, preset_for=None,
         sealed_location: str = SEALED) -> dict:
    """Load spool `spool_id` into slot `label` of printer `serial` (see the module docstring)."""
    preset_for = preset_for or profiles.preset_for
    p = _printer(serial)
    name = registry.display_name(p)
    spool = _spool(sm, spool_id)
    if manager.state(serial) not in slottest.ONLINE:
        raise PrinterOffline(serial)
    report = manager.wait_report(serial, lambda r: True, 0)
    if report is None:
        raise PrinterOffline(serial)
    label = _label(serial, label)
    addr = _address(serial, report, label)
    if addr is None:
        raise NotFound(f"{name} has no slot {label}")
    ams_id, tray_id, kind, alias = addr
    check_slot_free(manager, serial, report, ams_id, tray_id, label, p.model)
    loc = status.location(name, label)
    old_loc = status.location(name, alias) if alias else None
    slot = {"label": label, "ams_id": ams_id, "tray_id": tray_id, "location": loc}
    fil = spool.get("filament") or {}
    nozzle, assumed = _nozzle(report, ams_id)
    preset = preset_for(fil, p.model, nozzle)
    if preset is None:
        what = f"{status._s((fil.get('vendor') or {}).get('name'))} {status._s(fil.get('name'))}".strip()
        why = f". {builds.SLOT_NEEDS_STUDIO}" if builds.without_studio() else ""
        raise NoPreset(f"no preset of yours for Spoolman filament {fil.get('id')} ({what}) on {model_name(p.model) or name} "
                       f"with a {nozzle:g} mm nozzle; slot left unchanged{why}")
    setting = {"tray_info_idx": preset.filament_id, "tray_color": _colour(fil),
               "tray_type": preset.filament_type, "tray_sub_brands": "", "setting_id": preset.setting_id,
               "nozzle_temp_min": preset.nozzle_temp_min, "nozzle_temp_max": preset.nozzle_temp_max}
    result = {"slot": slot, "preset": _preset_view(preset), "dry_run": bool(dry), "problems": [],
              "nozzle_mm": nozzle, "nozzle_assumed": assumed}

    if dry:
        with inventory._LOCK:
            moved = _send_back(sm, _occupants(sm, loc, spool["id"], old_loc), dry=True)
        patch = _target_patch(spool, loc)
        return {**result, "spool": {**spool, **patch}, "confirmed": None, "moved_back": moved,
                "command": {"ams_id": ams_id, "tray_id": tray_id, **setting}}

    with mapping.load_guard(serial), _slot_lock(serial, label):
        now = manager.wait_report(serial, lambda r: True, 0)   # the job may have moved on while we waited
        if now is None:
            raise PrinterOffline(serial)
        check_slot_free(manager, serial, now, ams_id, tray_id, label, p.model)
        reply = manager.set_slot(serial, ams_id, tray_id, setting, kind=kind)
        if reply is not None and str(reply.get("result", "")).lower() != "success":
            raise SlotWriteFailed(f"{name} refused the write to {label}: "
                                  f"{reply.get('reason') or reply.get('err_code') or reply.get('result')}")
        try:      # the owner set this slot: a pending restore of an interrupted mapping must not undo it
            snapshot.forget(serial, ams_id, tray_id)
        except (OSError, ValueError):
            log.exception("load on %s: cannot update the pending slot snapshot", serial)
        confirmed = manager.wait_report(serial, lambda r: _shows(r, ams_id, tray_id, setting),
                                        CONFIRM_TIMEOUT) is not None
        if not confirmed:
            result["problems"].append(f"{label}: not confirmed (no report showed the new setting within "
                                      f"{CONFIRM_TIMEOUT:g} s)")
            log.warning("load on %s: %s not confirmed", serial, label)
        with event_sink.capture() as cap, inventory._LOCK, event_sink.batch_scope():       # what leaves and what enters: one batch
            _, loc, old_loc = _current_slot_locations(serial, label, alias)
            slot["location"] = loc
            moved = _send_back(sm, _occupants(sm, loc, spool["id"], old_loc), dry=False)
            fresh = inventory_provider(sm).get_spool(spool['id'])
            patch = _target_patch(fresh, loc)
            if patch:
                inventory_provider(sm).update_spool(spool['id'], patch)
                report_loaded(fresh, patch, label)
            final = inventory_provider(sm).get_spool(spool['id'])
    ev = cap[-1] if cap else None
    return {**result, "spool": final, "confirmed": confirmed, "moved_back": moved,
            **({"event_id": ev["id"], "event": ev} if ev else {})}


def unload(manager, sm, serial: str, label: str, dry: bool, *, sealed_location: str = SEALED) -> dict:
    """Take the spool(s) in slot `label` of printer `serial` back to their previous location, in Spoolman only."""
    p = _printer(serial)
    name = registry.display_name(p)
    label = _label(serial, label)
    loc = status.location(name, label)
    report = manager.wait_report(serial, lambda r: True, 0) if manager is not None else None
    addr = _address(serial, report or {}, label)
    slot = {"label": label, "ams_id": addr[0] if addr else None, "tray_id": addr[1] if addr else None,
            "location": loc}
    alias = addr[3] if addr else next((a for a, cur in layout.aliases(p.model).items() if cur == label), None)
    old_loc = status.location(name, alias) if alias else None
    # Spoolman only, so it works offline; but not the slot the running print feeds
    why = in_use(serial, p.model, report, addr[0], addr[1], label,
                 lambda: ask_for_mapping(manager, serial)) if addr and report else None
    if why:
        raise SlotInUse(f"{why}; unload it once the print is done")
    guard = mapping.load_guard(serial) if not dry else contextlib.nullcontext()
    with event_sink.capture() as cap, guard, _slot_lock(serial, label), inventory._LOCK, event_sink.batch_scope():
        name, loc, old_loc = _current_slot_locations(serial, label, alias)
        slot["location"] = loc
        here = _occupants(sm, loc, also=old_loc)
        if not here:
            raise NotFound(f"no spool is in {name} slot {label}")
        moved = _send_back(sm, here, dry, slot=label)
        first = min(here, key=lambda s: s["id"])
        if dry:
            spool = {**first, "location": moved[0]["location"],
                     "extra": {**(first.get("extra") or {}), **inventory.prev_extra("")}}
        else:
            spool = inventory_provider(sm).get_spool(first['id'])
    ev = cap[-1] if (not dry and cap) else None
    return {"spool": spool, "slot": slot, "preset": None, "dry_run": bool(dry), "moved_back": moved,
            **({"event_id": ev["id"], "event": ev} if ev else {})}


STILL_SHOWS = "The printer still shows the old filament for this slot until a spool is loaded."


def clear(manager, sm, serial: str, label: str, dry: bool, *, sealed_location: str = SEALED) -> dict:
    """Clear slot `label` of printer `serial`: the Hub forgets which spool is in it. Whatever spool is
    recorded there goes back where it was, exactly as `unload` moves it; no spool recorded is not an error. Nothing
    is sent to a Bambu Lab printer (no recorded printer answer shows a command that resets a slot's setting without
    moving anything), so `printer_cleared` is False and the slot keeps showing its old filament. Refused for the
    slot the running print feeds, as `unload` is."""
    p = _printer(serial)
    name = registry.display_name(p)
    label = _label(serial, label)
    loc = status.location(name, label)
    report = manager.wait_report(serial, lambda r: True, 0) if manager is not None else None
    addr = _address(serial, report or {}, label)
    slot = {"label": label, "ams_id": addr[0] if addr else None, "tray_id": addr[1] if addr else None,
            "location": loc}
    alias = addr[3] if addr else next((a for a, cur in layout.aliases(p.model).items() if cur == label), None)
    old_loc = status.location(name, alias) if alias else None
    why = in_use(serial, p.model, report, addr[0], addr[1], label,
                 lambda: ask_for_mapping(manager, serial)) if addr and report else None
    if why:
        raise SlotInUse(f"{why}; clear it once the print is done")
    guard = mapping.load_guard(serial) if not dry else contextlib.nullcontext()
    with event_sink.capture() as cap, guard, _slot_lock(serial, label), inventory._LOCK, event_sink.batch_scope():
        name, loc, old_loc = _current_slot_locations(serial, label, alias)
        slot["location"] = loc
        here = _occupants(sm, loc, also=old_loc)
        moved = _send_back(sm, here, dry, kind="slot.cleared", slot=label) if here else []
        if not here and not dry:
            event_sink.emit("slot.cleared", {"type": "printer", "id": serial, "name": name}, {"slot": label})
        first = min(here, key=lambda s: s["id"]) if here else None
        if first is None:
            spool = None
        elif dry:
            spool = {**first, "location": moved[0]["location"],
                     "extra": {**(first.get("extra") or {}), **inventory.prev_extra("")}}
        else:
            spool = inventory_provider(sm).get_spool(first['id'])
    ev = cap[-1] if (not dry and cap) else None
    return {"slot": slot, "spool": spool, "moved_back": moved, "printer_cleared": False, "dry_run": bool(dry),
            "text": STILL_SHOWS, **({"event_id": ev["id"], "event": ev} if ev else {})}


def clear_view(r: dict, waiting_ended: bool) -> dict:
    """`clear`'s result as the kit route answers it: `slot` the label, `spool` its spool view and
    `moved_back` the place it goes back to (None without a spool); `text` (Bambu Lab: the printer keeps showing the old
    filament, `STILL_SHOWS`) only when the result has one."""
    moved = r.get("moved_back") or []
    sp = r.get("spool")
    return {"slot": r["slot"]["label"], "spool": inventory.spool_view(sp) if sp else None,
            "moved_back": moved[0]["location"] if moved else None, "waiting_ended": bool(waiting_ended),
            "printer_cleared": bool(r.get("printer_cleared")), "dry_run": bool(r["dry_run"]),
            **({"text": r["text"]} if r.get("text") else {}),
            **({"event_id": r["event_id"]} if "event_id" in r else {})}


# the Spoolman moves, shared with the Klipper family (bridge.klipper.loads)
send_back, occupants, target_patch, prev_location = _send_back, _occupants, _target_patch, _prev
