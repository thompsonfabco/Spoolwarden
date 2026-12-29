"""The event sink: where the code that changes things reports what happened.

`inventory.py`, the loading code, the usage code and the watcher never call the event store themselves: they call
`emit(...)`, which hands the event to the sink in force. In the Hub the sink is the store (`StoreSink`), in the
command line as root also the store, in the web unit the hand-over to the Hub (EA4 gives it with `set_sink`), in the
root setup helper its reply to the Hub (`ReplySink`).
Until a sink is given nothing is written (`NullSink`): code that runs in a short-lived process or a test needs no
event store. A sink never raises into the code that reports to it: an event that cannot be written is logged and
dropped (a spool change must not fail because its history could not be kept).

Who did it (`actor`) and which request it was part of (`batch`) are set by whoever handles the request, once, with
`with acting({"type": "page"}): ...`; spool events written inside carry that actor and one `batch` value.
Without it the actor is the Hub itself. `runs` keeps the `run` value of each printer's print run.
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import secrets
import threading

from . import event_kinds, events

log = logging.getLogger("spoolwarden.event_sink")

HUB = {"type": "hub"}
REJECTED = "enterprise.audit_rejected"
_actor: contextvars.ContextVar = contextvars.ContextVar("event_actor", default=None)
_batch: contextvars.ContextVar = contextvars.ContextVar("event_batch", default=None)
_spool_extra: contextvars.ContextVar = contextvars.ContextVar("event_spool_extra", default=None)


class NullSink:
    """Writes nothing."""

    store_process: str | None = None  # the database process name of a sink outside the Hub and root (the web unit's)

    def write(self, kind, subject, actor=None, data=None, **kw):
        return None

    def next_id(self) -> int:
        return 0

    def keep(self, kind, subject, actor, data, *, severity: str, event_id, at) -> bool:
        """`write` for a caller that must know: False when the event is not stored. `event_id` and `at` name it, so
        that asking again stores nothing twice. A sink with no store has nothing to lose."""
        self.write(kind, subject, actor, data, severity=severity)
        return True

    def is_raised(self, key: str) -> bool:
        return False

    def conditions(self) -> list:
        return []


class StoreSink(NullSink):
    """The event store itself (the Hub, and the command line as root): errors are logged, never raised."""

    def __init__(self, store=None):
        self._store = store

    @property
    def store(self):
        return self._store if self._store is not None else events.store()

    @store.setter
    def store(self, value) -> None:
        self._store = value

    @staticmethod
    def _is_store_error(exc: Exception) -> bool:
        return type(exc).__module__.startswith("spoolwarden.enterprise.store")

    def write(self, kind, subject, actor=None, data=None, **kw):
        try:
            st = self.store
        except events.EventError as e:
            if _joined():
                raise           # the change it records is still open: it fails with the event (T05-4)
            # the store cannot be chosen (settings unreadable on a Hub with an Enterprise database): the event waits in
            # this process's audit spool, which the drain writes to the database; it is never dropped with a log line
            log.error("event %s goes to the audit spool: %s", kind, e)
            events.spool_unplaced(kind, subject, actor or current_actor(), data, **kw)
            return None
        if isinstance(st, events.PgEventStore) and _joined():
            # inserted in the open moved-store write of its change (T05-4): any failure fails that change
            return st.write(kind, subject, actor or current_actor(), data, **kw)
        if event_kinds.is_security(kind) and not isinstance(st, events.PgEventStore):
            record_chain_start(st, kind)
        try:
            return st.write(kind, subject, actor or current_actor(), data, **kw)
        except events.EventError as e:
            if not event_kinds.is_security(kind) or kind == REJECTED:
                log.warning("event %s not written: %s", kind, e)
                return None
            # a security event the store refuses is never dropped in silence: the refusal is itself recorded
            log.error("security event %s refused by the event store: %s", kind, e)
            try:
                return st.write(REJECTED, HUB, HUB, {"rejected": str(kind)[:64], "error": str(e)[:300]})
            except Exception as e2:  # noqa: BLE001
                if not isinstance(e2, (events.EventError, OSError)) and not self._is_store_error(e2):
                    raise
                log.error("the refusal of security event %s could not be recorded either: %s", kind, e2)
                return None
        except OSError as e:
            log.warning("event %s not written: %s", kind, e)
            return None
        except Exception as e:  # noqa: BLE001 - PG StoreUnavailable (already spooled by PgEventStore) / StoreError
            if not self._is_store_error(e):
                raise
            from .enterprise.store.errors import StoreUnavailable
            if isinstance(e, StoreUnavailable) or not event_kinds.is_security(kind) or kind == REJECTED:
                log.warning("event %s not written to Enterprise database: %s", kind, e)
                return None
            # any other refusal of a security event (a missing partition, a value too long): recorded, never dropped
            log.error("security event %s refused by the Enterprise database: %s", kind, e)
            return self._record_refusal(st, kind, e)

    def keep(self, kind, subject, actor, data, *, severity: str, event_id, at) -> bool:
        try:
            st = self.store
            if isinstance(st, events.PgEventStore):
                return st.keep(kind, subject, actor, data, severity=severity, event_id=event_id, at=at)
            if event_kinds.is_security(kind):
                record_chain_start(st, kind)
            # the file store knows a resent event by its time and values (write_many)
            st.write_many([{"kind": kind, "subject": subject, "actor": actor, "data": data, "severity": severity,
                            "now": at}])
            return True
        except Exception as e:  # noqa: BLE001 - not kept: the caller asks again
            if not isinstance(e, (events.EventError, OSError)) and not self._is_store_error(e):
                raise
            log.warning("event %s not written: %s", kind, e)
            return False

    def _record_refusal(self, st, kind, err):
        """`enterprise.audit_rejected` for a security event the database refused; when that is refused too, it goes
        to this process's audit spool, which the drain retries (and sets aside, with `audit.spool_broken`, if the
        store still refuses it)."""
        data = {"rejected": str(kind)[:64], "error": f"{type(err).__name__}: {err}"[:300]}
        try:
            return st.write(REJECTED, HUB, HUB, data)
        except Exception as e2:  # noqa: BLE001
            if not isinstance(e2, (events.EventError, OSError)) and not self._is_store_error(e2):
                raise
            from .enterprise.store.errors import StoreUnavailable
            if isinstance(e2, StoreUnavailable):        # PgEventStore spooled it
                return None
            log.error("the refusal of security event %s could not be recorded in the database: %s", kind, e2)
        try:
            from .enterprise.store import audit_spool
            audit_spool.spool_event(kind=REJECTED, severity="bad", subject=dict(HUB), actor=dict(HUB), data=data,
                                    source="root" if events._is_root() else "service")
        except Exception as e3:  # noqa: BLE001
            log.error("the refusal of security event %s could not be spooled either: %s", kind, e3)
        return None

    def next_id(self) -> int:
        try:
            return self.store.last_id() + 1
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, (events.EventError, OSError)) and not self._is_store_error(e):
                raise
            return 0

    def is_raised(self, key: str) -> bool:
        try:
            return self.store.is_raised(key)
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, (events.EventError, OSError)) and not self._is_store_error(e):
                raise
            return False

    def conditions(self) -> list:
        try:
            return self.store.conditions()
        except Exception as e:  # noqa: BLE001
            if not isinstance(e, (events.EventError, OSError)) and not self._is_store_error(e):
                raise
            return []


class ReplySink(NullSink):
    """A confined process that may not write the store (the root setup helper's unit, F-072): every event goes to
    `hand(kind, subject, data, actor)`, which carries it back to the Hub (the helper's reply; the Hub stores it through
    its own sink: setup_helper.store_reply_events) and leaves a journal line. One path for all of the process's
    events: nothing it raises is written, or lost, beside it."""

    def __init__(self, hand):
        self.hand = hand

    def write(self, kind, subject, actor=None, data=None, **kw):
        try:
            self.hand(kind, {"type": subject} if isinstance(subject, str) else dict(subject or {"type": "hub"}),
                      {k: v for k, v in (data or {}).items() if v is not None}, actor or current_actor())
        except Exception:  # noqa: BLE001
            log.exception("event %s not handed over", kind)
        return None


CHAIN_START_NOTE = "chain-start.xml"
_chain_kinds_seen: set = set()


def chain_starts(store) -> dict[str, int]:
    """{kind: the first event id from which the store hash-chains that kind} (DECISIONS E10): an unhashed event of a
    kind below its start was written before chaining covered the kind (an older version, or before F-095 made it a
    security kind) and is outside the chain; at or above it, a missing hash is a failure. {} when unreadable."""
    el = store.read_note(CHAIN_START_NOTE)
    out: dict[str, int] = {}
    for k in (el.findall("kind") if el is not None else ()):
        try:
            out[str(k.get("name"))] = int(k.get("from"))
        except (TypeError, ValueError):
            continue
    return out


def record_chain_start(store, kind: str | None = None) -> None:
    """Record, once per kind, where the chain of each kind of event_kinds.LATE_SECURITY_KINDS starts (the kinds that
    were not chained before F-095; the prefixed kinds were always chained and get no start): every such kind not yet
    in the note starts at the store's next id. Never raises."""
    key = (str(getattr(store, "root", "")), kind)
    if key in _chain_kinds_seen:
        return
    try:
        import xml.etree.ElementTree as ET
        have = chain_starts(store)
        wanted = set(event_kinds.LATE_SECURITY_KINDS) | ({kind} if kind in event_kinds.LATE_SECURITY_KINDS else set())
        missing = sorted(wanted - set(have))
        if missing:
            start = store.last_id() + 1
            root = ET.Element("chain-start", version="1")
            for name, frm in sorted({**have, **{m: start for m in missing}}.items()):
                ET.SubElement(root, "kind", name=name, **{"from": str(frm)})
            store.write_note(CHAIN_START_NOTE, root)
        _chain_kinds_seen.add(key)
    except Exception as e:  # noqa: BLE001 - recorded at the next security event
        log.warning("the chain start of %s could not be recorded: %s", kind, e)


_sink = NullSink()


def set_sink(sink) -> None:
    """Give the sink in force (None: nothing is written)."""
    global _sink
    _sink = sink if sink is not None else NullSink()


def sink():
    return _sink


_held: contextvars.ContextVar = contextvars.ContextVar("event_held", default=None)
_captured: contextvars.ContextVar = contextvars.ContextVar("event_captured", default=None)


@contextlib.contextmanager
def capture():
    """Collect events actually written (with their assigned id) during this block, including flushed `held()` events."""
    buf: list[dict] = []
    tok = _captured.set(buf)
    try:
        yield buf
    finally:
        _captured.reset(tok)


@contextlib.contextmanager
def held():
    """Events emitted inside this block are kept and written, in order, when the OUTERMOST block ends: the code that
    reports from under a lock (inventory's `_LOCK`) takes the lock INSIDE this block, so the store's write (it costs
    O(month)) never lengthens the time the lock is held. Actor and batch are taken when `emit` is called."""
    if _held.get() is not None:
        yield
        return
    _check_event_store()                    # refuse before the change, not after it
    queue: list = []
    token = _held.set(queue)
    try:
        yield
    finally:
        _held.reset(token)
        for kind, subject, actor, data, kw in queue:
            _write(kind, subject, actor, data, kw)


def _check_event_store() -> None:
    """Raise DatastoreRefused now when the database mode refuses the event store (RECOVERY_REQUIRED, or MIGRATING
    without the migration), so a held block refuses before its change instead of losing the events after it. A store
    that cannot be chosen for another reason (EventError) is left to the write, which spools the event as before."""
    try:
        # Resolve a dynamic StoreSink before mutation. Flush selects again
        # because authority can change while events are held.
        if isinstance(_sink, StoreSink) and _sink._store is None:
            events.store()
        else:
            events._use_pg()
    except events.EventError:
        pass


def _audit_toggles() -> dict:
    """The policy's toggles, read with the database role of the process the sink in force works for."""
    from .enterprise import policy

    process = getattr(_sink, "store_process", None)
    if process is None:
        return policy.get_toggles()
    from .enterprise import store
    return policy.get_toggles(read=store.get(process).read, apply_break_glass=False)


def _should_audit(kind: str, *, strict: bool = False) -> bool:
    """Security kinds (event_kinds.is_security: sign-ins, users, roles, policy, sessions, SSO, certificates, the
    audit trail itself) are always recorded; the activity-audit switch governs only the other kinds."""
    if event_kinds.is_security(kind):
        return True
    try:
        from . import enterprise

        if enterprise.is_enabled() and not _audit_toggles().get("activity_audit", True):
            return False
    except Exception:  # noqa: BLE001 - never block event emission on policy read error
        if strict:
            raise
        log.debug("event_sink: policy read failed checking activity_audit for %s; defaulting to audit", kind, exc_info=True)
    return True


def _is_root() -> bool:
    import os
    return getattr(os, "geteuid", lambda: -1)() == 0


def _joined() -> bool:
    """True inside an open moved-store write (ENTERPRISE_PG): an event is inserted in that transaction (T05-4)."""
    from . import moved_store
    return moved_store.event_tx() is not None


def load_writer() -> None:
    """Load what writing an event loads late. The updater calls this before it swaps the program files: its event is
    written after the swap, when a late import reads the other release, which may lack what this one calls."""
    try:
        from . import webhooks  # noqa: F401
        from .enterprise import siem  # noqa: F401

        _should_audit("hub.updated")
        if isinstance(events.store(), events.PgEventStore):
            from .enterprise.store import audit_spool  # noqa: F401
            from .enterprise.store.repos import webhook_outbox  # noqa: F401
            from .enterprise.store.repos import events as events_repo  # noqa: F401 - read when a webhook rule is on
    except Exception as e:  # never stops an install: a refusal is reported by the write itself
        log.debug("Event writer not loaded ahead: %s", e)


def _write(kind, subject, actor, data, kw, to=None):
    if not _should_audit(kind):
        return None
    target = to or _sink
    joined = _joined()          # the event joins the open moved-store write of its change: its failure fails it
    try:
        deliver = True
        if isinstance(target, StoreSink):
            from . import webhooks
            deliver = webhooks.check_delivery(kind, subject)
        ev = target.write(kind, subject, actor, data, **kw)
    except Exception as e:  # noqa: BLE001
        from . import datastore_mode, safe_fs
        if isinstance(e, datastore_mode.DatastoreRefused):
            raise           # a mode refusal keeps its reason: the caller's boundary answers it
        if joined:
            raise           # the change it records rolls back with it; nothing is spooled (T05-4)
        if isinstance(e, safe_fs.LockWaitExpired) and event_kinds.is_security(kind) and _is_root():
            # root gave up on the store's lock (another process holds it): a security event is never dropped in
            # silence, the caller fails (E13); the change it reports may already be made, so say so
            raise safe_fs.LockWaitExpired(f"the security event {kind} was not written: {e}. The change it records "
                                          f"may already be made; check it, then run the command again.") from e
        log.exception("event %s not written", kind)
        return None
    if ev is not None:
        buf = _captured.get()

        def effects() -> None:
            try:
                from . import webhooks
                if deliver:
                    webhooks.enqueue(ev)
            except Exception as e:  # noqa: BLE001
                from . import datastore_mode
                if isinstance(e, datastore_mode.DatastoreRefused):
                    if not isinstance(target, StoreSink):
                        raise
                    # The queue changed after preflight. Retrying would duplicate the committed event.
                    log.warning("Webhook queue refused after recording %s: %s", kind, e.reason)
                else:
                    log.warning("Webhook queue unavailable for event %s: %s", kind, e)
            if buf is not None:
                buf.append(ev)
            try:
                from . import enterprise
                from .enterprise import siem

                if enterprise.is_enabled() and enterprise.policy.get_toggles().get("siem_forwarding", False):
                    siem.enqueue(ev)
            except Exception:  # noqa: BLE001
                pass

        from . import moved_store
        if not (joined and moved_store.after_commit(effects)):    # joined: only once the change is committed
            effects()
    return ev


_weight_hook = None


def set_weight_hook(fn) -> None:
    """The Hub gives a function that checks spools for running low; `weight_changed` calls it with Spoolman."""
    global _weight_hook
    _weight_hook = fn


def weight_changed(sm) -> None:
    """A spool's weight was changed by the Hub: check running low right away. Never raises."""
    if _weight_hook is not None:
        try:
            _weight_hook(sm)
        except Exception:  # noqa: BLE001 - a spool change must not fail because the check did
            log.exception("running-low check after a weight change failed")


def current_actor() -> dict:
    """The actor of this request or task, else the Hub. A name given as a function (`acting`) is looked up here, the
    first time an event needs it, so a request that writes no event never pays for it."""
    a = _actor.get()
    if a and callable(a.get("name")):
        try:
            a["name"] = a["name"]()
        except Exception as exc:  # noqa: BLE001 - a name is a courtesy
            from . import datastore_mode
            if datastore_mode.refusal_from(exc) is not None:
                raise
            a["name"] = ""
    return a or HUB


def actor_ref(actor: dict | str | None = None, default: str = "hub") -> str:
    """Who acts, as a stored row's `updated_by` names it: "<type>:<id>" of `actor` (the type alone when it has no
    id), else of the current `acting` block, else `default`. No name is looked up."""
    a = actor if actor is not None else _actor.get()
    if isinstance(a, str):
        a = {"type": a}
    if not isinstance(a, dict) or not a.get("type"):
        return default
    ident = a.get("id")
    return f"{a['type']}:{ident}" if ident not in (None, "") else str(a["type"])


def current_actor_or(default: dict | str) -> dict:
    """`current_actor`, but `default` (a dict, or a bare type) when no `acting` block set one."""
    if _actor.get():
        return current_actor()
    return {"type": default} if isinstance(default, str) else default


def new_batch() -> str:
    return "b-" + secrets.token_hex(4)


@contextlib.contextmanager
def acting(actor: dict | str | None = None, batch: str | None = None):
    """Events written inside this block (in this thread or task) have `actor`, and the spool events of one request
    share `batch` (a given id, else a new one). The actor's `name` may be a function: it is called once, when the first
    event is written."""
    a = _actor.set({"type": actor} if isinstance(actor, str) else actor)
    b = _batch.set(batch or _batch.get() or new_batch())
    try:
        yield
    finally:
        _batch.reset(b)
        _actor.reset(a)


@contextlib.contextmanager
def batch_scope():
    """One batch for what happens inside: the request's own when `acting` set one, else a new one for this call."""
    if _batch.get():
        yield _batch.get()
        return
    b = _batch.set(new_batch())
    try:
        yield _batch.get()
    finally:
        _batch.reset(b)


def current_batch() -> str:
    return _batch.get() or ""


def emit_stored(kind: str, subject, data: dict | None = None, *, actor=None, **kw):
    """`emit` for code that also runs where no sink is given: the root setup helper and its jobs, the backup. Without a
    sink the event store is written directly (as the command line as root does), so the event is kept, follows the
    audit rules and reaches the SIEM (the Hub forwards from the store)."""
    if type(_sink) is NullSink:                       # nothing given: this process writes the store itself
        actor = actor or current_actor()
        return _write(kind, subject, actor, data, kw, StoreSink())
    return emit(kind, subject, data, actor=actor, **kw)


def emit(kind: str, subject, data: dict | None = None, *, actor=None, **kw):
    """Report an event to the sink in force; returns the event or None. `actor` defaults to the one `acting` set.
    Never raises: whatever the sink does, the change that reported goes on. The exception (ENTERPRISE_PG, T05-4): inside
    an open moved-store write the event is inserted in that transaction, and a failed insert raises so the change rolls
    back with it."""
    actor = actor or current_actor()
    if _held.get() is not None and not _joined():       # under a lock: written when the lock is released (`held`)
        _held.get().append((kind, subject, actor, data, kw))
        return None
    return _write(kind, subject, actor, data, kw)


def is_recorded(kind: str, *, strict: bool = False) -> bool:
    """Whether the settings have events of this kind recorded now. `strict`: settings that cannot be read raise,
    where the event itself would be recorded."""
    return _should_audit(kind, strict=True) if strict else _should_audit(kind)


def emit_once(kind: str, subject, data: dict, *, field: str, since_at: str, first: bool, actor=None, at=None) -> bool:
    """Report an event that must be neither missing nor double; `data[field]` names it. True: it is stored, or no store
    keeps such events. False: not known now, ask again later with `first` false. `first`: no event was reported for it
    before, so the store is not searched. An unreadable store, or events still waiting in the Enterprise database's
    spool, answer nothing, so nothing is reported again. `actor` and `at` (a datetime): who did it and when, for an event
    that is reported after its request ended."""
    if not isinstance(_sink, StoreSink) or not _should_audit(kind):
        emit(kind, subject, data, actor=actor)
        return True
    if not first:
        try:
            if _is_stored(_sink.store, kind, field, data[field], since_at):
                return True
        except Exception as exc:  # noqa: BLE001 - unknown, so nothing is written
            log.warning("cannot look up event %s of %s: %s", kind, data[field], exc)
            return False
    return emit(kind, subject, data, actor=actor, **({} if at is None else {"now": at})) is not None


def _is_stored(store, kind: str, field: str, value: str, since_at: str) -> bool:
    if isinstance(store, events.PgEventStore):
        from .enterprise.store import audit_spool
        if audit_spool.backlog_count(source="all"):
            raise RuntimeError("events wait in the audit spool")
    cursor = 0
    while True:
        page = store.read(cursor, 1000, kind, since_at=since_at)
        if any((ev.get("data") or {}).get(field) == value for ev in page["events"]):
            return True
        if page["next"] <= cursor:
            return False
        cursor = page["next"]


def spool_subject(spool: dict | None, spool_id=None) -> dict:
    """The subject of a spool event: id and its name at that time ("<brand> <filament>")."""
    spool = spool or {}
    f = spool.get("filament") or {}
    name = " ".join(x for x in ((f.get("vendor") or {}).get("name"), f.get("name")) if x)
    sid = spool.get("id") if spool.get("id") is not None else spool_id
    return {"type": "spool", "id": "" if sid is None else str(sid), "name": name}


@contextlib.contextmanager
def spool_data(kind: str, **values):
    """Add `values` to the `data` of spool events of `kind` emitted inside this block (e.g. `auto="yes"`)."""
    extra = {k: v for k, v in values.items() if v is not None}
    cur = dict(_spool_extra.get() or {})
    cur[kind] = {**cur.get(kind, {}), **extra}
    tok = _spool_extra.set(cur)
    try:
        yield
    finally:
        _spool_extra.reset(tok)


def emit_spool(kind: str, spool: dict | None, spool_id=None, *, undo_of: int | None = None, **values) -> dict | None:
    """A spool event (`spool.moved` ...): the values are `spool`, `before_*` and `after_*` (None ones are left out),
    and the request's `batch`."""
    subject, data = spool_event(kind, spool, spool_id, **values)
    return emit(kind, subject, data, **({"undo_of": undo_of} if undo_of is not None else {}))


def spool_event(kind: str, spool: dict | None, spool_id=None, **values) -> tuple[dict, dict]:
    """(subject, data) of a spool event, for a caller that keeps it and reports it later."""
    from .inventory_identity import observation

    s = spool_subject(spool, spool_id)
    extra = (_spool_extra.get() or {}).get(kind) or {}
    data = {"spool": s["id"], **observation(spool), **extra, **{k: v for k, v in values.items() if v is not None}}
    if current_batch():
        data["batch"] = current_batch()
    return s, data


class RunBook:
    """The `run` value of each printer's print run: made when the first event of the run is written
    (`r-<id the first event gets>`; the guess is the next id, which is the id unless another writer was first by a
    hair, and every event of the run carries the same value either way). The run stays known after it ends, for the
    `usage.recorded` that settles later."""

    def __init__(self):
        self._lock = threading.Lock()
        self._runs: dict[str, dict] = {}

    def begin(self, printer: str, job: str = "") -> str:
        run = f"r-{_sink.next_id() or secrets.token_hex(3)}"
        with self._lock:
            self._runs[printer] = {"run": run, "job": job, "open": True}
        return run

    def current(self, printer: str) -> str:
        with self._lock:
            r = self._runs.get(printer)
            return r["run"] if r and r["open"] else ""

    def end(self, printer: str) -> None:
        with self._lock:
            if printer in self._runs:
                self._runs[printer]["open"] = False

    def last(self, printer: str, job: str | None = None) -> str:
        """The latest run of the printer, open or ended; with `job`, only when it is that job's."""
        with self._lock:
            r = self._runs.get(printer)
            return r["run"] if r and (job is None or r["job"] == job) else ""

    def forget(self, printer: str) -> None:
        with self._lock:
            self._runs.pop(printer, None)


runs = RunBook()
