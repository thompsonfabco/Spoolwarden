"""Loads, unloads and follow mode for Klipper printers (spec §6), mixed into KlipperFamily.

Load: the adapter's set gcode goes to Moonraker; the kit then waits up to CONFIRM_TIMEOUT for the printer to show the
spool in that slot. Only a confirmed load changes Spoolman (location "<name> – <label>", prev_location = where it
came from and the time of the load; the slot's earlier spools go back to their homes, `inventory.send_back`). Refused while printing (allowed paused or idle). A gcode
Klipper refuses is returned word for word in `problems`.

Follow mode: whenever a slot's spool changes on the printer without a kit load (an nfc2klipper tap, the touchscreen,
a macro, an AFC/Happy Hare lane change) the same Spoolman moves are made, so inventory matches the printer however
the spool got there. The first status after connecting is only recorded (no moves). Moves run on one worker
thread, never on the websocket's; a slot's kit load and its follow moves share one lock, and after every load the
slot is checked again so a tap that landed meanwhile wins.

Unload: the clear gcode when the printer is online and not printing, then the slot's spools go back (Spoolman only
when the printer is offline, like the Bambu unload).

Return: a checked-out spool taken out by hand goes back to its home (`inventory.return_spool`); the printer is told to
clear the slot when it answers, and a printer that does not answer does not stop it. The slot is then held: while the
printer still shows that spool there, follow mode does not load it back (kept in memory, until the printer shows
something else in the slot).
"""
from __future__ import annotations

from spoolwarden.inventory_port import inventory_provider

import logging
import queue
import threading
import time

from ... import datastore_mode, event_sink, inventory, profiles, spool_reuse
from ...inventory_client import InventoryError
from ...spoolman import SpoolmanError
from .. import loading, registry, status as bstatus
from ..connection import PrinterOffline
from . import lanes
from .adapters.base import NotSupported, UnknownSlot
from .moonraker import GcodeError, MoonrakerError, Offline

log = logging.getLogger(__name__)
CONFIRM_TIMEOUT = 10.0
FOLLOW_BACKOFF = (2.0, 30.0)        # a printer's Spoolman calls pause this long (doubling, up to the cap) after a failure
REUSED_NOTE = "{label}: spool number {number} was used by another spool before, so it was not taken. Choose the spool that is in this slot."  # asked of the owner


def _slot_location(s: dict, cur: str) -> bool:
    """`cur` is a printer slot: loading's rule, or a kit-placed spool (checked out) whose printer was renamed."""
    return loading._is_slot_location(cur) or loading.checked_out(s)


def _patch(s: dict, loc: str) -> dict:
    cur = s.get("location") or ""
    if cur == loc:
        return {}
    if _slot_location(s, cur):                  # slot-to-slot moves keep the original shelf and its time
        prev, since = inventory.prev_entry(s)
    else:
        prev, since = cur, inventory._now()
    return {"location": loc, "extra": {**(s.get("extra") or {}), **inventory.prev_extra(prev, since)}}


def _log_refusal(exc: Exception, pid: str, operation: str) -> bool:
    refused = datastore_mode.refusal_from(exc)
    if refused is None:
        return False
    log.warning("klipper %s: %s refused (%s). %s", pid, operation, refused.reason, refused.action)
    return True


class LoadsMixin:
    def _loads_init(self) -> None:
        self._slot_locks: dict[tuple[str, str], threading.Lock] = {}
        self._slot_locks_lock = threading.Lock()
        self._seen: dict[str, dict[str, int | None]] = {}
        self._follow_clock = time.monotonic
        self._follow_fail: dict[str, tuple[float, float]] = {}      # pid -> (retry not before, last pause)
        self._reused: dict[str, dict[str, int]] = {}        # pid -> {label: spool number} not taken: an earlier spool had it
        self._uncleared: dict[str, dict[str, tuple[float, float]]] = {}     # pid -> {label: (retry not before, last pause)} of such a number still on the printer
        self._returned: dict[str, dict[str, int]] = {}      # pid -> {label: spool id} returned by hand, not to follow
        self._returned_lock = threading.Lock()      # guards `_returned`: follow mode walks it while a return adds to it
        self._follow_q: queue.Queue = queue.Queue()
        self._follow_thread: threading.Thread | None = None
        self.add_listener(self._on_change)

    def _follow_start(self) -> None:
        if self._follow_thread is None or not self._follow_thread.is_alive():
            self._follow_thread = threading.Thread(target=self._follow_run, daemon=True, name="klipper-follow")
            self._follow_thread.start()

    def _follow_stop(self) -> None:
        self._follow_q.put(None)
        if self._follow_thread is not None:
            self._follow_thread.join(5)
        self._follow_thread = None
        self._seen.clear()
        self._follow_fail.clear()
        self._reused.clear()
        self._uncleared.clear()
        with self._returned_lock:
            self._returned.clear()

    def _slot_lock(self, pid: str, label: str) -> threading.Lock:
        with self._slot_locks_lock:
            return self._slot_locks.setdefault((pid, label), threading.Lock())

    # --- follow mode ---------------------------------------------------------------------------------------------
    def _on_change(self, pid: str, event: str, data) -> None:
        if event in ("status", "spool"):
            self._follow_q.put(pid)
        elif event == "job_ended":
            # its own thread: waiting for Moonraker's history must never hold up any printer's follow moves
            threading.Thread(target=self._record_job_safe, args=(pid,), daemon=True,
                             name=f"klipper-usage-{pid}").start()
        elif event == "klippy" and (data or {}).get("state") not in ("connected", "unknown_model"):
            self._seen.pop(pid, None)            # re-baseline after a reconnect: no moves for the first snapshot

    def _record_job_safe(self, pid: str) -> None:
        try:
            self._record_job(pid)
        except Exception as exc:  # noqa: BLE001 - a usage entry is a record only: log and go on
            if not _log_refusal(exc, pid, "record finished job"):
                log.exception("klipper %s: cannot record the finished job", pid)

    def _follow_run(self) -> None:
        while True:
            pid = self._follow_q.get()
            if pid is None:
                return
            pending = [pid]
            while not self._follow_q.empty():       # coalesce bursts of updates
                more = self._follow_q.get()
                if more is None:
                    return
                if more not in pending:
                    pending.append(more)
            for p in pending:
                try:
                    self._follow_check(p)
                    self._retry_clears(p)
                except PrinterOffline:
                    log.info("klipper follow %s: the printer went offline; the reconcile at connect catches up", p)
                except OSError as exc:  # the database or a file cannot be read: one line, then the same pause as Spoolman
                    if not _log_refusal(exc, p, "follow"):
                        pause, _first = self._follow_pause(p)
                        log.warning("klipper follow %s: cannot read (%s); trying again in %g s at the earliest",
                                    p, type(exc).__name__, pause)
                        log.debug("klipper follow %s: failure detail", p, exc_info=True)
                except Exception as exc:  # noqa: BLE001 - Spoolman down etc.: the next update tries again
                    if not _log_refusal(exc, p, "follow"):
                        log.exception("klipper follow %s failed", p)

    def _follow_pause(self, pid: str) -> tuple[float, bool]:
        """Start or keep the printer's pause after a failure: (its length, whether this is the pass's first failure)."""
        first, cap = FOLLOW_BACKOFF
        until, last = self._follow_fail.get(pid, (0.0, first / 2))
        now = self._follow_clock()
        new = now >= until
        pause = min(last * 2, cap) if new else last      # one doubling per pass, however many slots fail
        self._follow_fail[pid] = (now + pause, pause)
        return pause, new

    def _current(self, pid: str) -> dict[str, int | None]:
        return {s.label: s.spool_id for u in self.slots(pid) for s in u.slots}

    def _follow_check(self, pid: str) -> None:
        c = self._conn(pid)
        if c is None or c.state not in ("connected", "unknown_model") or not (c.sub and c.sub.connected):
            return
        if self._follow_clock() < self._follow_fail.get(pid, (0.0, 0.0))[0]:
            return          # a recent Spoolman failure: the slots stay unseen, the first update after the pause retries
        cur = self._current(pid)
        with self._returned_lock:
            held = self._returned.get(pid) or {}
            for label in [l for l, sid in held.items() if cur.get(l) != sid]:
                del held[label]             # the printer shows something else there now: follow it again
            held = dict(held)               # this walk reads its own copy, a return meanwhile does not change it
        seen = self._seen.get(pid)
        failed = False
        if seen is None:
            # first status after connecting: reconcile what changed while the kit was not watching (a tap during a
            # kit restart). Only a spool the printer shows counts: Moonraker forgets its active spool on a restart,
            # and that is no reason to unload Spoolman.
            # A slot left out of the baseline stays unseen until its move succeeds, so a failure is retried.
            todo = []
            for label, sid in cur.items():
                if sid is None or held.get(label) == sid:       # a returned spool the printer still shows
                    continue
                here = [s.get("id") for s in loading.occupants(self.sm, self._location(pid, label))]
                if here != [sid]:
                    todo.append((label, sid))
            self._seen[pid] = {l: s for l, s in cur.items() if (l, s) not in todo}
            for label, sid in todo:
                with self._slot_lock(pid, label):
                    ok = self._follow_slot(pid, label, sid)
                failed |= not ok
                if ok:
                    self._followed(pid, label, sid)
            if not failed:
                self._follow_fail.pop(pid, None)
            return
        for label, sid in cur.items():
            if seen.get(label, "unset") == sid:
                continue
            with self._slot_lock(pid, label):
                now = self._current(pid).get(label)
                if self._seen.get(pid, {}).get(label, "unset") == now:
                    continue
                if now is not None and held.get(label) == now:
                    self._seen.setdefault(pid, {})[label] = now      # returned by hand: seen, not loaded back
                    continue
                ok = self._follow_slot(pid, label, now)
            failed |= not ok
            if ok:
                self._followed(pid, label, now)
        if not failed:
            self._follow_fail.pop(pid, None)

    def reused_notes(self, pid: str) -> list[str]:
        """What to ask about the slots whose remembered number was not taken."""
        return [REUSED_NOTE.format(label=label, number=number) for label, number in sorted(dict(self._reused.get(pid) or {}).items())]

    def _followed(self, pid: str, label: str, spool_id) -> None:
        """After a follow move, outside the slot lock: a number that was not taken is cleared on the printer, so nothing
        is charged to the spool that has it now; a taken one ends the waits for it."""
        if spool_id is None or self._reused.get(pid, {}).get(label) != spool_id:
            self._placed(spool_id)
            return
        self._clear_reused(pid, label, spool_id)

    def _retry_clears(self, pid: str) -> None:
        """A number that was not taken and is still on the printer is cleared as soon as the printer allows it."""
        c = self._conn(pid)
        if c is None or c.state not in ("connected", "unknown_model") or not (c.sub and c.sub.connected):
            return
        if self._follow_clock() < self._follow_fail.get(pid, (0.0, 0.0))[0]:
            return          # this pass's failure is logged already: the clears wait out the same pause
        for label, (not_before, _) in list(self._uncleared.get(pid, {}).items()):
            if self._follow_clock() >= not_before:
                self._clear_reused(pid, label, self._reused.get(pid, {}).get(label))

    def _clear_reused(self, pid: str, label: str, spool_id) -> None:
        """Clear the number `spool_id` in that slot on the printer, or note the slot for `_retry_clears`."""
        from ...plugins.print_management import control_gate

        waiting = self._uncleared.setdefault(pid, {})
        try:
            with control_gate.acquire_printer(pid, "klipper_clear"), self._slot_lock(pid, label):
                c, model, system, adapter, st, plabel = self._target(pid, label)
                if (spool_id is None or self._reused.get(pid, {}).get(label) != spool_id
                        or self._current(pid).get(label) != spool_id):
                    waiting.pop(label, None)
                    return
                # a one-extruder printer only forgets a number; other systems are not commanded while printing
                if adapter.name != "single" and (st.get("print_stats") or {}).get("state") == "printing":
                    waiting[label] = (0.0, 0.0)         # looked at again at the next status
                    return
                if spool_id in [s.get("id") for s in loading.occupants(self.sm, self._location(pid, label))]:
                    self._reused[pid].pop(label)        # placed here meanwhile: the owner chose it
                    waiting.pop(label, None)
                    return
                gcode = adapter.clear_gcode(plabel, model, system, self.hw(), st)
                if gcode:
                    c.client.gcode(gcode)
                    self._seen.setdefault(pid, {})[label] = None
                    self._publish(pid)
                waiting.pop(label, None)
        except (control_gate.ControlBlocked, NotSupported, UnknownSlot, loading.NotFound, MoonrakerError, PrinterOffline,
                InventoryError, datastore_mode.DatastoreRefused) as e:
            first, cap = FOLLOW_BACKOFF
            last = waiting.get(label, (0.0, 0.0))[1]
            pause = min(last * 2, cap) if last else first
            waiting[label] = (self._follow_clock() + pause, pause)
            if datastore_mode.refusal_from(e) is not None:
                raise           # `_follow_run` logs a refusal once for the printer, without the path
            log.warning("klipper %s %s: cannot clear spool %s on the printer (%s); trying again in %g s at the earliest",
                        pid, label, spool_id, e, pause)

    def _placed(self, spool_id) -> None:
        """Follow mode put spool `spool_id` into a slot: every Auto and named wait for it ends, on every printer (D3).
        Called with no slot lock held (the spool lock comes first in the lock order)."""
        if spool_id is None:
            return
        from .. import auto_slot
        try:
            auto_slot.spool_placed(spool_id)
        except Exception as exc:  # noqa: BLE001 - the move is made; a wait left behind expires
            if not _log_refusal(exc, str(spool_id), "end waits for spool"):
                log.exception("klipper follow: cannot end the waits for spool %s", spool_id)

    def _follow_slot(self, pid: str, label: str, spool_id) -> bool:
        """One slot's move; a failure (Spoolman down, a 4xx) is logged and leaves the slot unseen for the next update,
        and never holds back the printer's other slots. One line per failure, not a traceback. After a failure the
        printer's Spoolman calls pause for a short, growing time (FOLLOW_BACKOFF; see _follow_check), so a down or slow
        Spoolman is not hit on every status update. Returns whether the move went through."""
        try:
            self._follow_move(pid, label, spool_id)
            return True
        except PrinterOffline:
            raise
        except Exception as e:  # noqa: BLE001
            first, cap = FOLLOW_BACKOFF
            until, last = self._follow_fail.get(pid, (0.0, first / 2))
            now = self._follow_clock()
            pause = last if now < until else min(last * 2, cap)      # one doubling per pass, however many slots fail
            self._follow_fail[pid] = (now + pause, pause)
            if _log_refusal(e, pid, "follow slot"):
                return False
            log.warning("klipper %s %s: Spoolman could not follow (%s); trying again in %g s at the earliest",
                        pid, label, e, pause)
            log.debug("klipper %s %s: follow failure detail", pid, label, exc_info=True)
            return False

    def _follow_move(self, pid: str, label: str, spool_id) -> None:
        """Spoolman follows the printer for one slot. A spool id this Spoolman does not have (Moonraker reports to
        another one, or the spool was deleted) moves nothing and is logged once; it still counts as seen. Any other
        failure leaves the slot unseen, so the next update tries again. The seen map is the one in place when the move
        began: a reconnect that re-baselined meanwhile must not get this late write."""
        seen = self._seen.get(pid)
        if spool_id is not None:
            try:
                spool = inventory_provider(self.sm).get_spool(spool_id)
            except SpoolmanError as e:
                if e.status == 404:
                    log.warning("klipper %s %s: the printer shows spool %s, which this Spoolman does not have; "
                                "Spoolman left unchanged", pid, label, spool_id)
                    if seen is not None:
                        seen[label] = spool_id
                    return
                raise
            here = [s.get("id") for s in loading.occupants(self.sm, self._location(pid, label))]
            if spool_id not in here and spool_reuse.known_reused(spool):    # already placed here: the owner chose it
                log.warning("klipper %s %s: spool number %s was used by another spool before; not taken", pid, label,
                            spool_id)
                self._reused.setdefault(pid, {})[label] = spool_id
                if seen is not None:
                    seen[label] = spool_id
                return
            self._reused.get(pid, {}).pop(label, None)
        self._move(pid, label, spool_id, dry=False)
        if seen is not None:
            seen[label] = spool_id
        self._publish(pid)
        log.info("klipper %s %s: printer shows spool %s; Spoolman follows", pid, label, spool_id)

    # --- Spoolman moves ------------------------------------------------------------------------------------------
    def _location(self, pid: str, label: str) -> str:
        p = registry.load().get(pid)
        return bstatus.location(registry.display_name(p) if p else pid, label, family="klipper")

    def _move(self, pid: str, label: str, spool_id, dry: bool):
        """Spoolman: spool `spool_id` (or nothing) is now in that slot. Returns (moved_back, final spool | None)."""
        sm, loc = self.sm, self._location(pid, label)
        with inventory._LOCK, event_sink.batch_scope():
            moved = loading.send_back(sm, loading.occupants(sm, loc, spool_id), dry)
            final = None
            if spool_id is not None:
                fresh = inventory_provider(sm).get_spool(spool_id)
                patch = _patch(fresh, loc)
                if patch and not dry:
                    inventory_provider(sm).update_spool(spool_id, patch)
                    loading.report_loaded(fresh, patch, label)
                final = {**fresh, **patch} if dry else inventory_provider(sm).get_spool(spool_id)
        self.forget_spools()
        return moved, final

    # --- load / unload -------------------------------------------------------------------------------------------
    def _target(self, pid: str, label: str):
        c = self._need(pid)
        model, system, adapter = self.model(pid)
        with c.lock:
            st, sid, db = dict(c.status), c.spool_id, c.lane_db
        plabel = self.printer_label(pid, label, st, sid, db, model, system, adapter)    # the owner's map, if any
        try:
            adapter.spool_on(st, sid, db, plabel, model, system)
        except UnknownSlot as e:
            raise loading.NotFound(f"{registry.display_name(registry.load()[pid])} has no slot {label}") from e
        return c, model, system, adapter, st, plabel

    def load(self, sm, pid: str, label: str, spool_id, dry: bool, *, sealed_location: str = loading.SEALED) -> dict:
        p = registry.load().get(pid)
        if p is None:
            raise loading.NotFound(f"no printer {pid}")
        spool = loading._spool(sm, spool_id)
        c, model, system, adapter, st, plabel = self._target(pid, label)
        if c.state not in ("connected", "unknown_model"):
            raise PrinterOffline(pid)
        if (st.get("print_stats") or {}).get("state") == "printing":
            raise loading.SlotInUse(f"{registry.display_name(p)} is printing; load {label} when it is paused or done")
        try:
            gcode = adapter.set_gcode(plabel, spool["id"], model, system, self.hw(), st)
        except (UnknownSlot, NotSupported) as e:
            raise loading.NotFound(f"{label}: {e}") from e
        loc = self._location(pid, label)
        preset = self._preset(spool.get("filament") or {}, pid)
        nozzle, assumed = self._nozzle(pid)
        result = {"slot": {"label": label, "location": loc}, "preset": preset, "dry_run": bool(dry), "problems": [],
                  "nozzle_mm": nozzle, "nozzle_assumed": assumed}
        if dry:
            moved, final = self._move(pid, label, spool["id"], dry=True)
            return {**result, "spool": final, "confirmed": None, "moved_back": moved, "command": {"gcode": gcode}}
        from ...plugins.print_management import control_gate

        confirmed = False
        with control_gate.acquire_printer(pid, "klipper_load"), self._slot_lock(pid, label):
            try:
                c.client.gcode(gcode)
                confirmed = self._wait_shows(pid, plabel, spool["id"])
                if not confirmed:
                    result["problems"].append(f"{label}: not confirmed (the printer did not show spool {spool['id']}"
                                              f" within {CONFIRM_TIMEOUT:g} s); Spoolman left unchanged")
            except GcodeError as e:
                result["problems"].append(f"{label}: Klipper refused {gcode!r}: {e}")
            except Offline as e:
                result["problems"].append(f"{label}: {e}")
            except MoonrakerError as e:
                result["problems"].append(f"{label}: {e}")
            moved = []
            final = inventory_provider(sm).get_spool(spool['id'])
            if confirmed:
                moved, final = self._move(pid, label, spool["id"], dry=False)
                self._seen.setdefault(pid, {})[label] = spool["id"]
                self._reused.get(pid, {}).pop(label, None)
                self._publish(pid)
        self._follow_q.put(pid)                  # a tap that landed meanwhile wins
        return {**result, "spool": final, "confirmed": confirmed, "moved_back": moved}

    def _wait_shows(self, pid: str, label: str, spool_id: int) -> bool:
        """`label` is the printer's own (not the owner's map)."""
        end = time.monotonic() + CONFIRM_TIMEOUT
        c = self._conn(pid)
        drops = c.sub.drops if c is not None and c.sub else 0
        while time.monotonic() < end:
            c = self._conn(pid)
            if c is None or not (c.sub and c.sub.connected) or c.sub.drops != drops:
                return False                      # the websocket dropped: unconfirmed, follow mode settles it
            model, system, adapter = self.model(pid)
            with c.lock:
                st, sid, db = dict(c.status), c.spool_id, c.lane_db
            try:
                if adapter.spool_on(st, sid, db, label, model, system) == spool_id:
                    return True
            except UnknownSlot:
                return False
            time.sleep(0.05)
        return False

    def unload(self, sm, pid: str, label: str, dry: bool, *, sealed_location: str = loading.SEALED) -> dict:
        p = registry.load().get(pid)
        if p is None:
            raise loading.NotFound(f"no printer {pid}")
        loc = self._location(pid, label)
        c = self._conn(pid)
        online = c is not None and c.state in ("connected", "unknown_model")
        gcode = None
        if online:
            c, model, system, adapter, st, plabel = self._target(pid, label)
            if (st.get("print_stats") or {}).get("state") == "printing":
                raise loading.SlotInUse(f"{registry.display_name(p)} is printing; unload {label} once it is done")
            try:
                gcode = adapter.clear_gcode(plabel, model, system, self.hw(), st)
            except NotSupported:
                gcode = None
            except UnknownSlot as e:        # as load does: a message, not a server error
                raise loading.NotFound(f"{label}: {e}") from e
        from contextlib import nullcontext
        from ...plugins.print_management import control_gate

        gate = control_gate.acquire_printer(pid, "klipper_unload") if not dry else nullcontext()
        with gate, self._slot_lock(pid, label):
            here = loading.occupants(sm, loc)
            if not here:
                raise loading.NotFound(f"no spool is in {registry.display_name(p)} slot {label}")
            problems = []
            if gcode and not dry:
                try:
                    c.client.gcode(gcode)
                except MoonrakerError as e:
                    problems.append(f"{label}: {e}")
            moved = loading.send_back(sm, here, dry)
            if not dry:
                self._seen.setdefault(pid, {})[label] = None
                self._reused.get(pid, {}).pop(label, None)
                self.forget_spools()
                self._publish(pid)
            first = min(here, key=lambda s: s["id"])
            spool = ({**first, "location": moved[0]["location"]} if dry else inventory_provider(sm).get_spool(first['id']))
        return {"spool": spool, "slot": {"label": label, "location": loc}, "preset": None, "dry_run": bool(dry),
                "moved_back": moved, "problems": problems, **({"command": {"gcode": gcode}} if dry and gcode else {})}

    def clear(self, sm, pid: str, label: str, dry: bool, *, sealed_location: str = loading.SEALED) -> dict:
        """Clear slot `label`: the Hub forgets its spool (it goes back as `unload` moves it) and, when the printer is
        online and can do it, the slot's setting on the printer is cleared (`printer_cleared`). No spool recorded is
        not an error; a printer that is offline or cannot clear leaves the slot's setting (a Spoolman-only clear).
        The kit route's answer (`loading.clear_view`)."""
        p = registry.load().get(pid)
        if p is None:
            raise loading.NotFound(f"no printer {pid}")
        loc = self._location(pid, label)
        c = self._conn(pid)
        online = c is not None and c.state in ("connected", "unknown_model")
        gcode = None
        if online:
            c, model, system, adapter, st, plabel = self._target(pid, label)
            if (st.get("print_stats") or {}).get("state") == "printing":
                raise loading.SlotInUse(f"{registry.display_name(p)} is printing; clear {label} once it is done")
            try:
                gcode = adapter.clear_gcode(plabel, model, system, self.hw(), st)
            except NotSupported:
                gcode = None
            except UnknownSlot as e:
                raise loading.NotFound(f"{label}: {e}") from e
        from contextlib import nullcontext
        from ...plugins.print_management import control_gate

        cleared = False
        gate = control_gate.acquire_printer(pid, "klipper_clear") if not dry else nullcontext()
        with gate, self._slot_lock(pid, label):
            here = loading.occupants(sm, loc)
            if gcode and not dry:
                try:
                    c.client.gcode(gcode)
                    cleared = True
                except MoonrakerError as e:
                    log.warning("klipper %s: cannot clear %s on the printer (%s)", pid, label, e)
            moved = loading.send_back(sm, here, dry) if here else []
            if not dry:
                self._seen.setdefault(pid, {})[label] = None
                self._reused.get(pid, {}).pop(label, None)
                self.forget_spools()
                self._publish(pid)
            first = min(here, key=lambda s: s["id"]) if here else None
            spool = (None if first is None else {**first, "location": moved[0]["location"]} if dry
                     else inventory_provider(sm).get_spool(first['id']))
        return loading.clear_view({"slot": {"label": label, "location": loc}, "spool": spool, "moved_back": moved,
                                   "printer_cleared": cleared if not dry else bool(gcode), "dry_run": dry}, False)

    def return_spool(self, sm, pid: str, spool_id, *, grams: float | None = None, rules=None,
                     dry: bool = False, gross: float | None = None) -> dict:
        """`inventory.return_spool` for a spool taken out of printer `pid` by hand. The Hub's record comes first and is
        never stopped by the printer: when the spool is recorded in one of this printer's slots and the printer
        answers (online, not printing) it is told to clear that slot, as Clear does; a printer that does not answer, or
        refuses, only leaves a log line. Either way the slot is held (`_returned`), so follow mode does not load the
        spool back when the printer shows it again. NotCheckedOut for a spool that is not checked out."""
        p = registry.load().get(pid)
        if p is None:
            raise loading.NotFound(f"no printer {pid}")
        prefix = self._location(pid, "")
        spool = loading._spool(sm, spool_id)
        loc = spool.get("location") or ""
        label = loc[len(prefix):] if prefix and loc.startswith(prefix) and len(loc) > len(prefix) else None
        if label is None:
            return inventory.return_spool(sm, spool_id, grams=grams, rules=rules, dry=dry, gross=gross)
        with self._slot_lock(pid, label):
            out = inventory.return_spool(sm, spool_id, grams=grams, rules=rules, dry=dry, gross=gross)
            if dry:
                return out
            with self._returned_lock:
                self._returned.setdefault(pid, {})[label] = int(spool["id"])
            self._seen.setdefault(pid, {})[label] = None
            c = self._conn(pid)
            told = False
            if c is not None and c.state in ("connected", "unknown_model"):
                from ...plugins.print_management import control_gate

                try:
                    with control_gate.acquire_printer(pid, "klipper_return"):
                        c, model, system, adapter, st, plabel = self._target(pid, label)
                        if (st.get("print_stats") or {}).get("state") != "printing":
                            gcode = adapter.clear_gcode(plabel, model, system, self.hw(), st)
                            if gcode:
                                c.client.gcode(gcode)
                            told = True
                except control_gate.ControlBlocked:
                    told = False
                except (NotSupported, UnknownSlot, loading.NotFound):
                    told = True
                except (MoonrakerError, PrinterOffline) as e:
                    log.warning("klipper %s: cannot clear %s on the printer after a return (%s)", pid, label, e)
                except Exception as exc:
                    if not _log_refusal(exc, pid, "clear printer after return"):
                        raise
            if not told:
                out["printer_notified"] = False
            self.forget_spools()
            self._publish(pid)
        return out

    def _publish(self, pid: str) -> None:
        """Write the printer's slots to Moonraker lane_data when its setting says so (lanes.should_publish)."""
        try:
            p, c = registry.load().get(pid), self._conn(pid)
            if p is None or c is None:
                return
            _model, _system, adapter = self.model(pid)
            if not lanes.should_publish(p, adapter):
                if adapter.name not in lanes.NEVER:      # `off`, or `auto` that resolves to off: no kit lane stays behind
                    self._retract_lanes(pid, c)
                return
            units = self.slots(pid)
            ids = {s.spool_id for u in units for s in u.slots if s.spool_id is not None}
            by_id = {}
            for i in sorted(ids):               # these spools only, not the whole inventory
                try:
                    sp = inventory_provider(self.sm).get_spool(i)
                except SpoolmanError as e:
                    if e.status != 404:
                        raise
                    continue                    # deleted in Spoolman while a slot still shows it: that slot is empty
                if sp:
                    by_id[i] = sp
            presets = {}
            for u in units:
                for s in u.slots:
                    sp = by_id.get(s.spool_id)
                    if sp is not None:
                        pr = self._preset(sp.get("filament") or {}, pid)
                        presets[s.label] = pr["name"] if pr else None
            pl = lanes.payload(units, by_id, presets)
            wrote = lanes.publish(c.client, pl, c.lane_last)
            if wrote:
                log.info("klipper %s: lane_data %s updated", pid, ", ".join(wrote))
            gone = lanes.retract(c.client, pl, c.lane_last, c.client.db_get(lanes.NAMESPACE))
            if gone:
                log.info("klipper %s: lane_data %s removed", pid, ", ".join(gone))
        except Exception as e:  # noqa: BLE001 - publishing is a convenience: never fail a load over it
            if not _log_refusal(e, pid, "publish lane_data"):
                log.warning("klipper %s: cannot publish lane_data (%s)", pid, e)

    def _retract_lanes(self, pid: str, c) -> None:
        """The printer's setting is `off`: take the lanes the kit published out of lane_data (the slicer would read
        them as the loaded spools). Lanes without the kit's source stay."""
        try:
            gone = lanes.retract(c.client, {}, c.lane_last, c.client.db_get(lanes.NAMESPACE))
            if gone:
                log.info("klipper %s: lane_data %s removed (publishing is off)", pid, ", ".join(gone))
        except Exception as e:  # noqa: BLE001 - a convenience: never fail a load over it
            log.warning("klipper %s: cannot clear lane_data (%s)", pid, e)

    def _nozzle(self, pid: str) -> tuple[float, bool]:
        """(nozzle mm, assumed): Klipper's [extruder] nozzle_diameter, else the model's first Orca nozzle, else 0.4."""
        c = self._conn(pid)
        if c is not None and c.nozzle:
            return c.nozzle, False
        model, _s, _a = self.model(pid)
        try:
            return (float(model.orca[0].nozzle) if model.orca else 0.4), True
        except ValueError:
            return 0.4, True

    def _preset(self, filament: dict, pid: str):
        """The Orca preset view for this filament on this printer, or None (shown, never required)."""
        p = registry.load().get(pid)
        if p is None:
            return None
        model, _s, _a = self.model(pid)
        nozzle, _assumed = self._nozzle(pid)
        try:
            ref = profiles.preset_for(filament, model.key, nozzle, family="klipper",
                                      printer_name=registry.display_name(p))
        except datastore_mode.DatastoreRefused:
            raise
        except Exception:  # noqa: BLE001 - a broken build must not block a load
            log.exception("klipper %s: preset lookup failed", pid)
            return None
        return loading._preset_view(ref) if ref else None
