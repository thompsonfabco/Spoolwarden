"""SIEM background forwarder worker, persistent cursor management, gap reporting, and lifecycle notices."""
from __future__ import annotations

import logging
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from ... import audit_read, datastore_mode, datastore_status, demo, event_kinds, event_sink, events, iso_time
from .. import egress, policy
from ..store.errors import is_lock_or_operational_error
from . import config as _config
from . import transport as _transport
from .config import (
    _ALERT_AFTER,
    _BACKLOG_MAX,
    _BATCH,
    _POLL_S,
    _QUARANTINE_AFTER,
    _RETRY_BASE_S,
    _RETRY_MAX_S,
    AUDIT_SWITCH_FIELDS,
    CURSOR_NOTE,
    DELIVERY_POLICY_FIELDS,
    DELIVERY_SECRETS,
    FLUSH_TIMEOUT_S,
    HEARTBEAT_S,
    CursorUnreadable,
    _active_targets,
    _forwards,
    _forwarding_cfg,
    _int,
    _strip_crlf,
    audit_state,
    delivery_changes,
)
from .formatters import policy_changes

log = logging.getLogger("spoolwarden.enterprise.siem")

_WORKER_LOCK = threading.Lock()
_WORKER: threading.Thread | None = None
_WAKE = threading.Event()
_STOP = threading.Event()
_PUMP_LOCK = threading.Lock()
_retry_at = 0.0
_last_anchor = 0.0
_since_hint: int | None = None  # the oldest event that woke the forwarder, for a cursor not yet kept
_mem_cursor: dict | None = None  # the cursor while its note cannot be written (F-078); None when the note is current
_cursor_error = ""  # why the note cannot be written (the Checks row fails while it is set)
_refused_reason = ""  # the database mode refusal the worker last logged ("" = none): one line per change of state
_store_down = False  # the event store was unavailable at the last pass: one line per outage, one when it answers again


def dropped_count() -> int:
    """The number of events the SIEM never got (each reported by a `siem.gap` event), kept in the cursor. 0 while the
    database mode refuses the event store (status() names the reason)."""
    try:
        return _load_cursor(strict=False)["gaps"]
    except datastore_mode.DatastoreRefused:
        return 0


def _empty_cursor() -> dict:
    return {
        "last": None,
        "failures": 0,
        "gaps": 0,
        "error": "",
        "anchored": 0,
        "anchored_at": None,
        "anchor_event": 0,
        "retry_at": None,
        "stuck": 0,
        "stuck_n": 0,
    }


def _load_cursor(*, strict: bool = True) -> dict:
    """The forwarding cursor. A database cursor that cannot be read raises CursorUnreadable: read as "no cursor" it
    would start forwarding over (or, switching on, skip what was written while it was off) without a `siem.gap`.
    `strict=False` (the status views only) shows an empty cursor instead."""
    global _cursor_error
    if _mem_cursor is not None:  # the cursor could not be saved: the position held in memory is newer
        return dict(_mem_cursor)
    if events._use_pg():
        from .. import store as ent_store
        from ..store.repos import siem as siem_repo

        targets = _active_targets()
        try:
            is_root = _config._is_root()
            st = ent_store.get("helper" if is_root else "service")
            from ... import moved_store
            read_ctx = st.read.helper() if is_root else moved_store.task_read(st, "siem", consistency="fresh")
            rows = []
            with read_ctx as tx:
                for target in targets:
                    rec = siem_repo.get_target(tx, target)
                    if rec is not None:
                        rows.append(rec)
        except Exception as exc:  # noqa: BLE001
            log.warning("SIEM cursor could not be read from database: %s", exc)
            if not strict:
                return _empty_cursor()
            _cursor_error = f"cursor unreadable: {exc}"[:200]
            raise CursorUnreadable(str(exc)) from exc
        if not rows:
            return _empty_cursor()
        # Use the most conservative (lowest) last_id across active targets so no target skips events.
        primary = min(rows, key=lambda r: r.last_id)
        anchored_at = max((r.anchored_at for r in rows if r.anchored_at is not None), default=None)
        anchor_event = max((int(r.anchor_event_id or 0) for r in rows), default=0)
        retry_at = max((r.retry_at for r in rows if r.retry_at is not None), default=None)
        return {
            "last": int(primary.last_id),
            "failures": max(int(r.failures) for r in rows),
            "gaps": max(int(r.gaps) for r in rows),
            "error": primary.last_error,
            "anchored": anchor_event,
            "anchored_at": anchored_at,
            "anchor_event": anchor_event,
            "retry_at": retry_at,
            "stuck": int(primary.stuck_id or 0),
            "stuck_n": int(primary.stuck_n),
        }
    el = events.store().read_note(CURSOR_NOTE)
    a = el.attrib if el is not None else {}
    return {
        "last": _int(a.get("last"), None),
        "failures": _int(a.get("failures")),
        "gaps": _int(a.get("gaps")),
        "error": a.get("error", ""),
        "anchored": _int(a.get("anchored")),
        "anchored_at": None,
        "anchor_event": _int(a.get("anchor-event")),
        "retry_at": None,
        "stuck": _int(a.get("stuck")),
        "stuck_n": _int(a.get("stuck-n")),
    }


def _save_cursor(st: dict) -> None:
    global _mem_cursor, _cursor_error
    if events._use_pg():
        from .. import store as ent_store
        from ..store.repos import siem as siem_repo

        targets = _active_targets()
        err_text = _strip_crlf(st.get("error") or "")[:300]
        anc_at = st.get("anchored_at")
        if isinstance(anc_at, str):
            anc_at = iso_time.parse_utc(anc_at)
        ret_at = st.get("retry_at")
        if isinstance(ret_at, str):
            ret_at = iso_time.parse_utc(ret_at)
        anc_ev = _int(st.get("anchor_event"), None)
        if anc_ev == 0:
            anc_ev = None
        stuck_id = _int(st.get("stuck"), None)
        if stuck_id == 0:
            stuck_id = None
        try:
            db = ent_store.get("service")
            with db.write.task("siem") as tx:
                for target in targets:
                    siem_repo.update_target(
                        tx,
                        target,
                        last_id=int(st.get("last") or 0),
                        failures=int(st.get("failures") or 0),
                        gaps=int(st.get("gaps") or 0),
                        anchored_at=anc_at,
                        anchor_event_id=anc_ev,
                        retry_at=ret_at,
                        stuck_id=stuck_id,
                        stuck_n=int(st.get("stuck_n") or 0),
                        last_error=err_text,
                    )
            _mem_cursor, _cursor_error = None, ""
        except Exception as e:  # noqa: BLE001 - F-078: keep cursor in memory and flag Checks row until DB returns
            if not _cursor_error:
                log.error("SIEM cursor cannot be saved to database (%s): the position is kept in memory until it can", e)
            _mem_cursor, _cursor_error = dict(st), str(e)[:200]
        return
    attrs = {
        "version": "1",
        "last": str(st["last"] or 0),
        "failures": str(st["failures"]),
        "gaps": str(st["gaps"]),
        "anchored": str(st["anchored"]),
        "anchor-event": str(st["anchor_event"]),
        "stuck": str(st.get("stuck") or 0),
        "stuck-n": str(st.get("stuck_n") or 0),
    }
    if st.get("error"):
        attrs["error"] = _strip_crlf(st["error"])[:300]
    try:
        events.store().write_note(CURSOR_NOTE, ET.Element("siem-cursor", attrs))
        _mem_cursor, _cursor_error = None, ""
    except (OSError, events.EventError) as e:
        if not _cursor_error:
            log.error("SIEM cursor %s cannot be saved (%s): the position is kept in memory until it can", CURSOR_NOTE, e)
        _mem_cursor, _cursor_error = dict(st), str(e)[:200]


def _report_gap(st: dict, first: int, last: int, reason: str, *, count: int | None = None, dropped: bool = True,
                kind: str | None = None) -> None:
    """A `siem.gap` event: `count` events from `first` to `last` (the whole range when not given). `dropped`: the SIEM
    never gets them (counted in `dropped_count`); a lost cursor's range is sent again instead."""
    count = last - first + 1 if count is None else count
    if count <= 0:
        return
    if dropped:
        st["gaps"] += count
    log.warning("SIEM: %d events (%d to %d) %s (%s)", count, first, last,
                "were not forwarded" if dropped else "are sent again", reason)
    data = {"count": count, "first": first, "last": last, "reason": reason}
    if kind:
        data["kind"] = kind
    event_sink.emit_stored("siem.gap", {"type": "hub", "id": "siem"}, data, actor=event_sink.HUB)


def _probe_event() -> dict:
    """What the forwarder sends to learn whether the target works at all after it refused an event (never stored)."""
    return {
        "kind": "siem.probe",
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "actor": {"type": "hub"},
        "subject": {"type": "hub", "id": "siem"},
        "data": {"note": "delivery check after a refused event"},
    }


def _refused(ev: dict, cfg: dict) -> str:
    """After `ev` failed once: "down" when the target does not take a probe either (an outage: retry later), "taken"
    when `ev` goes through on a try again, "poison" when the target takes the probe but refuses `ev`
    `_QUARANTINE_AFTER` times in all. Each event is judged on its own, so poison events in a row never block."""
    try:
        _transport._deliver_event(_probe_event(), cfg)
    except Exception:  # noqa: BLE001
        return "down"
    for _ in range(_QUARANTINE_AFTER - 1):
        try:
            _transport._deliver_event(ev, cfg)
            return "taken"
        except Exception:  # noqa: BLE001
            continue
    return "poison"


def _pump(upto: int | None = None) -> bool:
    """Send every stored event after the cursor, oldest first, moving the cursor as each is taken. Stops at the first
    failure (the pause before the next try grows). True when the cursor reached `upto` (else: the newest event).

    Never fails open (F-078, F-073): a cursor that is missing, unreadable or from another store starts again at the
    oldest event kept (sending twice is safe, skipping is not) and says so with a `siem.gap`; a backlog longer than
    `_BACKLOG_MAX` skips only non-security events (reported as a gap), never a security one; an event the target refuses
    `_QUARANTINE_AFTER` times while it takes a probe is set aside, named by id in a `siem.gap`, and the rest goes on
    (any number of them in a row). A cursor that cannot be saved is kept in memory (`_load_cursor`), so the lost
    position is reported once and nothing is sent again in a loop; the Checks row fails until it can be saved."""
    global _retry_at, _since_hint
    with _PUMP_LOCK:
        cfg = _forwarding_cfg()
        if cfg is None:
            return False
        store = events.store()
        try:
            st = _load_cursor()
        except CursorUnreadable:  # not "no cursor": send nothing and report no gap; try again later
            _retry_at = time.monotonic() + _POLL_S
            return False
        top = store.last_id()
        _since_hint = None
        if st["last"] is None or st["last"] > top:  # no cursor (removed, damaged) or another store's: the last safe
            first = max(store.oldest() or 1, 1)  # position is the start of what the store keeps, never the top
            st["last"] = first - 1
            _report_gap(st, first, top, "cursor_lost", dropped=False)
        oldest = store.oldest()
        if oldest and st["last"] < oldest - 1:
            first = st["last"] + 1
            st["last"] = oldest - 1
            _report_gap(st, first, oldest - 1, "pruned")
        skip_to = top - _BACKLOG_MAX if top - st["last"] > _BACKLOG_MAX else 0
        skipped: list[int] | None = None  # [first, last, count] of the non-security events skipped

        def report_skipped():
            nonlocal skipped
            if skipped:
                _report_gap(st, skipped[0], skipped[1], "backlog", count=skipped[2])
            skipped = None

        while True:
            batch = store.read(since=st["last"], limit=_BATCH, audit=audit_read.token("siem-forwarder"))["events"]
            if not batch:
                break
            for ev in batch:
                if ev["id"] <= skip_to and not event_kinds.is_security(ev.get("kind", "")):
                    skipped = [skipped[0] if skipped else ev["id"], ev["id"], (skipped[2] if skipped else 0) + 1]
                    st["last"] = ev["id"]
                    continue
                report_skipped()
                try:
                    _transport._deliver_event(ev, cfg)
                except Exception as exc:  # noqa: BLE001
                    verdict = _refused(ev, cfg)
                    if verdict == "poison":  # the target works but refuses this one event: set it aside
                        log.error("SIEM: event %s was refused %d times while the target works; set aside",
                                  ev["id"], _QUARANTINE_AFTER)
                        _report_gap(st, ev["id"], ev["id"], "quarantined", kind=str(ev.get("kind") or ""))
                        st["last"], st["failures"], st["error"] = ev["id"], 0, ""
                        continue
                    if verdict == "down":
                        st["failures"] += 1
                        st["error"] = str(exc)
                        pause_s = min(_RETRY_MAX_S, _RETRY_BASE_S * (2 ** min(st["failures"] - 1, 16)))
                        _retry_at = time.monotonic() + pause_s
                        st["retry_at"] = datetime.now(timezone.utc) + timedelta(seconds=pause_s)
                        _save_cursor(st)
                        log.warning("SIEM delivery of event %s failed (attempt %d), kept for a retry: %s",
                                    ev.get("id"), st["failures"], exc)
                        return False
                st["last"] = ev["id"]
                if st["failures"]:
                    log.warning("SIEM delivery works again after %d failed attempts", st["failures"])
                st["failures"], st["error"], st["stuck"], st["stuck_n"], st["retry_at"] = 0, "", 0, 0, None
            if skipped is None:  # a skip still running is saved with its gap report
                _save_cursor(st)
        report_skipped()
        _retry_at = 0.0
        st["retry_at"] = None
        _save_cursor(st)
        return st["last"] >= (upto if upto is not None else top)


def _maybe_anchor() -> None:
    """Send the hash chain's head to the SIEM (a `siem.anchor` event) once per `HEARTBEAT_S`, whether it moved or
    not: the anchor is also the heartbeat, so a quiet Hub and one whose forwarding stopped look different (F-079)."""
    global _last_anchor
    now = time.monotonic()
    if _last_anchor and now - _last_anchor < HEARTBEAT_S:
        return
    if _forwarding_cfg() is None:
        return
    _last_anchor = now
    head = events.store().chain_head()
    ev = event_sink.emit_stored(
        "siem.anchor",
        {"type": "hub", "id": "siem"},
        {"head_id": head["id"], "head_hash": head["hash"]},
        actor=event_sink.HUB,
    )
    with _PUMP_LOCK:
        try:
            st = _load_cursor()
        except CursorUnreadable:  # the anchor event is sent; its place in the cursor waits for a read
            return
        st["anchored"] = head["id"]
        st["anchored_at"] = datetime.now(timezone.utc)
        st["anchor_event"] = (ev or {}).get("id", 0)
        _save_cursor(st)


def _worker_loop() -> None:
    while not _STOP.is_set():
        delay = _retry_at - time.monotonic()
        if delay > 0:  # after a failure: wait out the pause, then try again
            _STOP.wait(min(delay, _POLL_S))
            continue
        _WAKE.clear()
        try:
            _pump()
            _maybe_anchor()
            _note_refusal(None)
            _note_outage(None)
        except datastore_mode.DatastoreRefused as e:   # the event store is refused by the database mode: wait quietly
            _note_refusal(e)
        except Exception as e:  # noqa: BLE001
            if is_lock_or_operational_error(e):     # a stopped or busy database is expected: no traceback
                _note_outage(e)
            else:
                log.exception("Unexpected SIEM worker error")
        _WAKE.wait(_POLL_S)


def _note_refusal(e: datastore_mode.DatastoreRefused | None) -> None:
    """Log a database mode refusal once per change of state (paused with its reason and action, then resumed), never
    a traceback per poll."""
    global _refused_reason
    reason = e.reason if e is not None else ""
    if reason == _refused_reason:
        return
    if e is not None:
        fields = datastore_status.refusal_fields(e)
        log.warning("SIEM forwarding paused: %s %s", fields["message"], fields["action"])
    else:
        log.warning("SIEM forwarding resumed: the database mode allows the event store again")
    _refused_reason = reason


def _note_outage(e: Exception | None) -> None:
    """Log an unavailable event store once per outage (one line, then resumed), never a traceback per poll."""
    global _store_down
    if (e is not None) == _store_down:
        return
    if e is not None:
        log.warning("SIEM forwarding paused: the event store is unavailable (%s)", " ".join(str(e).split())[:200])
    else:
        log.warning("SIEM forwarding resumed: the event store answers again")
    _store_down = e is not None


def _ensure_worker() -> None:
    global _WORKER
    if _WORKER is not None and _WORKER.is_alive():
        return
    with _WORKER_LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _STOP.clear()
            _WORKER = threading.Thread(
                target=_worker_loop,
                name="spoolwarden-siem",
                daemon=True,
            )
            _WORKER.start()


def start() -> None:
    """Start the Hub's forwarder (the enterprise scheduler starts it with the Hub); it sends nothing while forwarding
    is off."""
    if not demo.is_on() and not _config._is_root():
        _ensure_worker()
        _WAKE.set()


def stop(timeout: float = 5.0) -> None:
    global _WORKER
    with _WORKER_LOCK:
        _STOP.set()
        _WAKE.set()
        worker, _WORKER = _WORKER, None
    if worker is not None and worker.is_alive():
        worker.join(timeout=timeout)


def enqueue(event_dict: dict | None = None) -> None:
    """A new event is in the store: wake the forwarder; never raises. The event itself is read back from the store,
    so nothing is lost when the target is down or the Hub restarts. A root process (the command line, the setup
    helper) only writes the store: the Hub sends what it wrote."""
    global _since_hint
    try:
        if demo.is_on() or _config._is_root():
            return
        if _forwarding_cfg() is None:
            return
        eid = _int((event_dict or {}).get("id"), None)
        if eid:
            _since_hint = eid if _since_hint is None else min(_since_hint, eid)
        _ensure_worker()
        _WAKE.set()
    except Exception:  # noqa: BLE001 - SIEM forwarding must never break event emission
        pass


def mark_start() -> None:
    """Forwarding is being switched on: when it never ran, it starts with the events written from now on (not the
    whole history). A cursor already kept stays: events written while forwarding was off are sent too."""
    try:
        with _PUMP_LOCK:
            st = _load_cursor()
            if st["last"] is None:
                st["last"] = events.store().last_id()
                _save_cursor(st)
    except Exception:  # noqa: BLE001
        log.warning("SIEM cursor could not be set", exc_info=True)


def flush(upto: int | None = None, timeout: float = FLUSH_TIMEOUT_S) -> bool:
    """Send what the store holds up to event `upto` now, in this thread, to the targets set now (called before a
    change that turns forwarding off or moves it to another target, so the current target hears of it). True when it
    was delivered; never raises."""
    deadline = time.monotonic() + max(float(timeout), 0.0)
    try:
        while True:
            if _pump(upto):
                return True
            if _forwarding_cfg() is None or time.monotonic() >= deadline:
                return False
            time.sleep(min(0.5, max(deadline - time.monotonic(), 0.0)))
    except Exception:  # noqa: BLE001
        log.warning("SIEM flush failed", exc_info=True)
        return False


def notice(setting: str, state: str, changes: str | None, *, subject_id: str = "enterprise",
           to: dict | None = None, via: tuple[str, int] | None | bool = True,
           timeout: float = FLUSH_TIMEOUT_S) -> dict | None:
    """Record a security event for a change that stops or moves forwarding, and send it now, before the change: to
    the target set now (`flush`), or to `to` (a SIEM configuration saved before, for a change already made, as a
    restore) over the egress route `via` (the proxy of that configuration; True: the saved policy's). Returns the
    event; never raises. A process that cannot reach the network (the root setup helper) only records it."""
    try:
        ev = event_sink.emit_stored("enterprise.policy_changed", {"type": "hub", "id": subject_id},
                                    {"setting": setting, "state": state, "changes": changes or None})
        if ev is None:
            return None
        if to is not None:
            _transport._ROUTE.proxy = via
            try:
                _transport._deliver_event(ev, to)
            except Exception as exc:  # noqa: BLE001
                log.warning("the SIEM did not take the notice of event %s: %s", ev.get("id"), exc)
            finally:
                _transport._ROUTE.proxy = True
        elif not flush(ev["id"], timeout=timeout):
            log.warning("the SIEM did not take the notice of this change (event %s); it is kept in the event store",
                        ev.get("id"))
        return ev
    except Exception:  # noqa: BLE001
        log.warning("SIEM notice failed", exc_info=True)
        return None


def notice_module_change(old_cfg: dict | None, new_cfg: dict) -> dict | None:
    """Before a configuration that switches the Enterprise module off is saved while forwarding is on: the notice
    goes to the SIEM first (after the change nothing forwards). config.save calls it, so every path is covered."""
    from ... import modules

    try:
        if datastore_mode.enterprise_auth_forced() or "enterprise" in modules.enabled(new_cfg):
            return None
        before = audit_state(old_cfg)
        if not _forwards(before):
            return None
    except Exception:  # noqa: BLE001
        return None
    return notice("enterprise_module", "disabling", "modules.enterprise: true -> false",
                  timeout=3.0 if _config._is_root() else FLUSH_TIMEOUT_S)  # the root helper has no network: do not wait long


def notice_module_switched_off(before: dict) -> dict | None:
    """After the setup helper switched the Enterprise module off (it has no network and nothing forwards afterwards):
    when forwarding was on in `before` (`audit_state()` taken before), a security event records the change and goes
    to the target that was set before it, over the route set before it."""
    try:
        if not _forwards(before) or audit_state()["module"]:
            return None
        return notice("enterprise_module", "disabling", "modules.enterprise: true -> false",
                      to=dict(before["policy"].get("siem") or {}), via=egress.proxy_from_policy(before["policy"]))
    except Exception:  # noqa: BLE001 - a switch-off never fails because the notice could not be given
        return None


def notice_restore(before: dict) -> dict | None:
    """After a restore put another state in place (before its services start): when it stops forwarding, turns the
    module off or moves delivery (any field of DELIVERY_POLICY_FIELDS: the target, the egress proxy, ...), a security
    event records that the restore changed it and goes to the target that was set before the restore, over the route
    set before it (`before` is `audit_state()` taken before)."""
    try:
        after = audit_state()
        if not _forwards(before):
            return None
        stopped = not _forwards(after)
        moved = delivery_changes(before["policy"], after["policy"])
        if not stopped and not moved:
            return None
        if before["module"] and not after["module"]:
            changes = "modules.enterprise: true -> false"  # the policy is not read with the module off
        else:
            sections = {n.split(".", 1)[0] for n in (*DELIVERY_POLICY_FIELDS, *AUDIT_SWITCH_FIELDS)}
            changes = policy_changes({k: before["policy"].get(k) for k in sorted(sections)},
                                     {k: after["policy"].get(k) for k in sorted(sections)})
        return notice("restore", "disabling" if stopped else "retargeting", changes,
                      to=dict(before["policy"].get("siem") or {}), via=egress.proxy_from_policy(before["policy"]))
    except Exception:  # noqa: BLE001
        log.warning("SIEM restore notice failed", exc_info=True)
        return None


def notice_delivery_change(before: dict, after: dict) -> dict | None:
    """Before a policy change that moves delivery (delivery_changes) is saved while forwarding is on: the change is
    recorded and sent now, over the route and to the target set now. Every writer of those fields calls it (the setup
    page's policy change, `enterprise egress`). Returns the event, None when nothing is announced; never raises."""
    try:
        if not delivery_changes(before, after) or not _forwards({"module": True, "policy": before}):
            return None
        if not audit_state()["module"]:
            return None
    except Exception:  # noqa: BLE001
        return None
    return notice("siem_target", "retargeting", policy_changes(before, after), subject_id="siem")


def notice_secret_change(name: str) -> dict | None:
    """Before a stored secret of DELIVERY_SECRETS changes while forwarding is on (the webhook signing secret, the CA
    bundle the TLS check trusts): the current target hears of it first, the value never."""
    if name not in DELIVERY_SECRETS:
        return None
    try:
        if not _forwards(audit_state()):
            return None
    except Exception:  # noqa: BLE001
        return None
    return notice(name, "changing", f"secret {name}: changed (value not shown)", subject_id="siem")


def status() -> dict:
    """What the status views show: events waiting, events never delivered, consecutive failures, the last error, and
    warnings about the settings (syslog without TLS)."""
    pol = policy.load_policy()
    on = bool((pol.get("toggles") or {}).get("siem_forwarding", False))
    cfg = pol.get("siem") or {}
    try:
        st = _load_cursor(strict=False)
        top = events.store().last_id()
    except datastore_mode.DatastoreRefused as e:   # the status view answers with the reason instead of raising
        fields = datastore_status.refusal_fields(e)
        return {"forwarding": on, "waiting": 0, "not_delivered": 0, "failures": 0, "failing": on,
                "last_error": f"{fields['message']} {fields['action']}".strip() if on else "", "cursor_error": "",
                "warnings": [], "datastore_refused": fields}
    waiting = max(top - st["last"], 0) if (on and st["last"] is not None) else 0
    warnings = []
    if on and cfg.get("syslog_host") and not cfg.get("syslog_tls", True):
        warnings.append("syslog_without_tls")
    return {
        "forwarding": on,
        "waiting": waiting,
        "not_delivered": st["gaps"],
        "failures": st["failures"],
        "failing": on and st["failures"] >= _ALERT_AFTER,
        "last_error": st["error"] if on else "",
        "cursor_error": _cursor_error if on else "",
        "warnings": warnings,
    }
