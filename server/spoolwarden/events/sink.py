"""Event sink, storage provider routing, and PostgreSQL event store backend."""
from __future__ import annotations

import contextlib
import contextvars
import copy
import hashlib
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from .. import config, demo, event_kinds, safe_fs
from ..core.constants import Timeouts
from ..core.hooks import get_providers
from .schema import (
    KEEP_DAYS,
    LIMIT_DEFAULT,
    LIMIT_MAX,
    POLL,
    READ_ROWS_MAX,
    WAIT_MAX,
    ZERO_HASH,
    EventError,
    EventStoreUnknown,
    _is_root,
    _same,
    _since_dt,
    _utc,
    log,
)
from .sqlite_backend import EventStore

if TYPE_CHECKING:
    import xml.etree.ElementTree as ET

# ---------------------------------------------------------------- PostgreSQL event store (Enterprise ON)

_pg_cond = threading.Condition()
_HANDOVER_LOCK = threading.Lock()  # one hand-over at a time: a resend racing its first try must find what it stored


_USE_PG_LAST: list[bool] = []      # this process's last answer, kept for a settings read that fails
_USE_PG_MODE: list[str] = []       # the database mode that answer was given in; in LEGACY_SPLIT no other mode's answer counts


def _use_pg() -> bool:
    """True when the Enterprise module is enabled (and demo mode is off), dispatching `events.store()` to PG.

    A settings read that fails never sends an event to the file store by itself (a security event would leave the
    chain): the process keeps the store it last found; a process that never read them uses the file store only when no
    Enterprise database is configured (the base install), and otherwise refuses the event.

    The database mode is read first, outside that fallback: ENTERPRISE_PG always means PostgreSQL;
    RECOVERY_REQUIRED or a MIGRATING record raises DatastoreRefused, forgets the remembered answer, and no event is
    spooled for it (event_sink.write passes the refusal on)."""
    return False if demo.is_on() else enterprise_log()


def _no_database_yet() -> bool:
    """True when the record says HOME and no Enterprise database is configured. A file that cannot be looked at counts
    as configured, so the refusal stands."""
    from .. import datastore_mode
    if datastore_mode.read_mode().mode != datastore_mode.HOME:
        return False
    try:
        return safe_fs.lstat(config.paths().etc / "enterprise" / "database.xml") is None
    except OSError:
        return False


def handover_open() -> bool:
    """True while the last apply's database drop-ins are there: with Enterprise off in the settings, the apply has not
    yet handed the numbering and the chain to the files, so the events are still the database's."""
    from ..apply.executor import enterprise_was_on
    return enterprise_was_on()


def enterprise_log() -> bool:
    """`_use_pg` without the demo: True when this installation's events belong in the Enterprise log.

    In LEGACY_SPLIT they do, unless readable settings turn Enterprise off and the apply has handed the events to the
    files (`handover_open`). Lost settings (none, or none that name the
    modules: the rule of datastore_mode.enterprise_auth_forced) turn nothing off: this process's last readable answer
    stands, and without one it is the Enterprise log. Settings that cannot be read raise EventStoreUnknown there."""
    from .. import datastore_mode, modules
    state = datastore_mode.read_mode()
    if state.mode in (datastore_mode.RECOVERY_REQUIRED, datastore_mode.MIGRATING):
        _USE_PG_LAST.clear()                # a refusal is never followed by a remembered store
        raise datastore_mode.DatastoreRefused(
            state.reason or ("migrating" if state.mode == datastore_mode.MIGRATING else "recovery_required"),
            "the event store", mode=state.mode, action=state.action or None)
    if state.mode == datastore_mode.ENTERPRISE_PG:
        _USE_PG_LAST[:] = [True]
        return True
    split = state.mode == datastore_mode.LEGACY_SPLIT
    if _USE_PG_MODE != [state.mode]:
        if split:
            _USE_PG_LAST.clear()            # an answer given as HOME says nothing about this installation now
        _USE_PG_MODE[:] = [state.mode]
    try:
        cfg = config.load_bootstrap()
        if split and ("modules" not in cfg or datastore_mode.modules_damaged(cfg)):
            return _USE_PG_LAST[-1] if _USE_PG_LAST else True
        on = "enterprise" in modules.enabled(cfg) or (split and handover_open())
    except Exception as exc:  # noqa: BLE001 - any failure to read the settings
        if _USE_PG_LAST:
            log.warning("the settings could not be read (%s); events stay in the store this process used", exc)
            return _USE_PG_LAST[-1]
        if split:
            raise EventStoreUnknown(f"the settings could not be read ({exc}), and this installation is not HOME") from exc
        try:
            configured = safe_fs.lstat(config.paths().etc / "enterprise" / "database.xml") is not None
        except OSError:
            configured = True               # cannot tell: as configured, so the event is refused, not misplaced
        if not configured:
            return False
        raise EventError(f"the settings could not be read ({exc}), so the event store is not known") from exc
    _USE_PG_LAST[:] = [on]
    return on


def spool_unplaced(kind: str, subject, actor, data: dict | None = None, *, severity: str | None = None,
                   key: str | None = None, now: datetime | None = None, undo_of: int | None = None) -> None:
    """Keep an event whose store cannot be chosen (`_use_pg` refused it: the settings cannot be read on a Hub with an
    Enterprise database) in this process's audit spool; the drain writes it to the database. An event that is not
    valid, or a spool that cannot be written either, is logged as an error. Never raises. Never called for a
    database mode refusal (a DatastoreRefused is not an EventError): a refused action's event is not spooled."""
    from .. import iso_time
    from ..enterprise.store import audit_spool

    try:
        ev = EventStore._prepare(EventStore(), kind, subject, actor, data, severity, key, now, undo_of)
        cond = ev.get("condition")
        audit_spool.spool_event(
            kind=ev["kind"],
            severity=ev["severity"],
            subject=dict(ev["subject"]),
            actor=dict(ev["actor"]),
            data=dict(ev["data"]),
            condition=(cond["key"], cond["state"]) if cond else None,
            undo_of=ev.get("undo_of"),
            at=iso_time.parse_utc(ev["at"]),
            source="root" if _is_root() else "service",
        )
    except Exception as exc:  # noqa: BLE001 - the caller's change must not fail; the loss is logged
        log.error("event %s could not be stored or spooled: %s", kind, exc)


def _fmt_pg_at(dt: datetime) -> str:
    utc = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    if utc.microsecond:
        return utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def _record_to_event_dict(rec) -> dict:
    ev: dict = {
        "id": int(rec.id),
        "at": _fmt_pg_at(rec.at),
        "kind": rec.kind,
        "severity": rec.severity,
        "subject": {"type": rec.subject_type, "id": rec.subject_id, "name": rec.subject_name},
        "actor": {"type": rec.actor_type, "id": rec.actor_id, "name": rec.actor_name},
        "data": dict(rec.values),
        "condition": {"key": rec.condition_key, "state": rec.condition_state} if rec.condition_key else None,
    }
    if rec.undo_of is not None:
        ev["undo_of"] = int(rec.undo_of)
    if rec.hash is not None:
        ev["prev_hash"] = rec.prev_hash.hex() if rec.prev_hash is not None else ZERO_HASH
        ev["entry_hash"] = rec.hash.hex()
        ev["chain_version"] = int(rec.chain_version)
    return ev


def _expand_sql_kinds(prefixes: tuple[str, ...]) -> tuple[str, ...]:
    if not prefixes:
        return ()
    out: list[str] = []
    for p in prefixes:
        # PostgreSQL can filter complete namespaces directly, even after their
        # module is removed. Partial names retain the public prefix semantics.
        if p.startswith("extension.") and p.endswith("."):
            out.append(p)
            continue
        if p.startswith("extension.") or "extension.".startswith(p):
            return ()
        matched = [k for k in event_kinds.catalogue_names() if k.startswith(p)]
        if not matched:
            return ()
        out.extend(matched)
    return tuple(dict.fromkeys(out))


def _condition_record_to_dict(rec) -> dict:
    return {
        "id": int(rec.event_id),
        "at": _fmt_pg_at(rec.event_at),
        "kind": rec.event_kind,
        "severity": rec.event_severity,
        "subject": {"type": rec.subject_type, "id": rec.subject_id, "name": rec.subject_name},
        "actor": {"type": rec.actor_type, "id": rec.actor_id, "name": rec.actor_name},
        "data": dict(rec.values),
        "condition": {"key": rec.key, "state": rec.state},
    }


@contextlib.contextmanager
def _caller_read(st, who, consistency: str):
    """A read transaction in `who`'s verified context (an audit_read.Caller): the database checks the proof again for
    this read; a proof it no longer accepts reads nothing (store PermissionDenied)."""
    from ..enterprise.store.errors import PermissionDenied

    if who.kind == "device":
        with st.read.device(who.proof, consistency=consistency) as (tx, _role):
            yield tx
        return
    proof = hashlib.sha256(who.proof.encode("utf-8")).digest()
    if who.kind == "user":
        with st.read.user(proof, consistency=consistency) as (tx, row):
            if row is None:
                raise PermissionDenied("the caller's session is not valid")
            yield tx
    elif who.kind == "service_account":
        with st.read.service_account(proof, who.ip or "0.0.0.0", consistency=consistency) as (tx, row):
            if row is None:
                raise PermissionDenied("the caller's service account token is not valid")
            yield tx
    else:
        with st.read.setup_code(proof, who.ip or "", consistency=consistency) as (tx, ok):
            if not ok:
                raise PermissionDenied("the caller's setup code grant is not valid")
            yield tx


_SPOOL_CALLER = contextvars.ContextVar("workshop_spool_caller", default=None)  # Verified Hub session for a synchronous spool action.


@contextlib.contextmanager
def spool_caller(proof, user_id):
    mark = _SPOOL_CALLER.set((proof, user_id) if proof and user_id else None)
    try:
        yield
    finally:
        _SPOOL_CALLER.reset(mark)


class PgEventStore:
    """PostgreSQL-backed event store used when Enterprise is enabled; mirrors EventStore's API."""

    @property
    def root(self) -> Path:
        return config.paths().state / "events"

    @staticmethod
    def _store():
        from ..enterprise import store as ent_store
        return ent_store.get("helper" if _is_root() else "service")

    @staticmethod
    def _open_read(st, *, auditor: bool, consistency: str = "lagging"):
        if _is_root():
            return st.read.helper()
        from .. import moved_store
        return moved_store.task_read(st, "siem" if auditor else "status", consistency=consistency)

    @staticmethod
    def _open_feed(st, audit, *, consistency: str = "lagging"):
        """The transaction a feed read runs in: the caller's verified context when the decision carries one
        (audit_read.Caller, verified again by the database for this read), so v_auditor.event or v_self.event is
        chosen by what the caller is; the task contexts only for the named internal readers, a request with no
        verified caller, and root."""
        from .. import audit_read
        who = audit_read.caller_of(audit)
        if who is None or _is_root():
            return PgEventStore._open_read(st, auditor=audit_read.shows_security(audit), consistency=consistency)
        return _caller_read(st, who, consistency)

    @staticmethod
    def _open_write(st):
        if _is_root():
            return st.write.helper()
        return st.write.task("maintenance")

    def _prepare(self, kind, subject, actor, data, severity, key, now, undo_of=None) -> dict:
        return EventStore._prepare(EventStore(), kind, subject, actor, data, severity, key, now, undo_of)

    def _pg_commit(self, ev: dict, *, spool: bool = True, spool_id=None) -> dict:
        """Store `ev`. When the database does not answer, a copy waits in the audit spool and the error is raised;
        `spool=False` for a caller that keeps the event itself and sends it again (it would arrive twice). `spool_id`
        names the event: stored again with the same one, it is not doubled."""
        from .. import iso_time
        from ..enterprise.store import audit_spool
        from ..enterprise.store.errors import RoleCheckError, SchemaIncompatibleError, StoreUnavailable
        from ..enterprise.store.repos import events as events_repo

        at_dt = iso_time.parse_utc(ev["at"]) or datetime.now(timezone.utc).replace(microsecond=0)
        sub = ev["subject"]
        act = ev["actor"]
        cond = ev.get("condition")
        cond_tuple = (cond["key"], cond["state"]) if cond else None
        from .. import moved_store
        joined = moved_store.event_tx()    # the open moved-store write whose change this event records, if any
        if joined is not None:
            return self._pg_join(joined, ev, at_dt, cond_tuple)
        from .. import datastore_mode
        try:
            try:
                st = self._store()
            except datastore_mode.DatastoreRefused as exc:
                if not (_no_database_yet() or datastore_mode.switching_on()):
                    raise
                # A first install before `enterprise_db`, or a switch-on that runs (an own server's database.xml is
                # already there): the record still says HOME and no database can be written yet. The event waits in the spool, as in an outage; if it cannot,
                # the refusal goes to the caller.
                raise StoreUnavailable("the Enterprise database is not set up yet") from exc
            with contextlib.ExitStack() as stack:
                who = _SPOOL_CALLER.get()
                tx = None
                if who and act["type"] == "user" and ev["kind"] in ("spool.loaded", "spool.returned", "spool.unloaded", "spool.moved", "spool.emptied"):
                    from ..enterprise import store as ent_store
                    from ..enterprise.store.errors import PermissionDenied
                    proof, user_id = who
                    try:
                        tx, _ = stack.enter_context(ent_store.get("service").write.user(
                            hashlib.sha256(proof.encode()).digest(), expected_user_id=user_id))
                    except PermissionDenied:
                        # The mutation occurred; log it without an employee attribution after a session expires.
                        tx = None
                if tx is None:
                    tx = stack.enter_context(self._open_write(st))
                event_id = events_repo.append_via_api(
                    tx,
                    at=at_dt,
                    kind=ev["kind"],
                    severity=ev["severity"],
                    subject=(sub["type"], sub["id"], sub["name"]),
                    actor=(act["type"], act["id"], act["name"]),
                    condition=cond_tuple,
                    undo_of=ev.get("undo_of"),
                    data=ev["data"],
                    spool_id=spool_id,
                )
                if event_id is not None and event_kinds.is_security(ev["kind"]):
                    # Reuse the existing fresh read before the first (throttled) note publication.
                    def read_chain(committed_id: int) -> tuple[int, str] | None:
                        with self._open_read(st, auditor=True, consistency="fresh") as rtx:
                            rec = events_repo.get_by_id(rtx, committed_id)
                        if rec is None or rec.id != committed_id or rec.hash is None:
                            return None
                        ev["prev_hash"] = rec.prev_hash.hex() if rec.prev_hash is not None else ZERO_HASH
                        ev["entry_hash"] = rec.hash.hex()
                        ev["chain_version"] = int(rec.chain_version)
                        return rec.id, ev["entry_hash"]

                    tx._read_committed_chain = read_chain
        except (StoreUnavailable, RoleCheckError, SchemaIncompatibleError) as exc:
            if getattr(exc, "reason", None) in datastore_mode.REASONS:
                raise                           # a mode or identity refusal: no spool fallback
            no_database = exc.__cause__ if isinstance(exc.__cause__, datastore_mode.DatastoreRefused) else None
            if not spool:
                raise no_database or exc
            try:
                audit_spool.spool_event(
                    kind=ev["kind"],
                    severity=ev["severity"],
                    subject=dict(sub),
                    actor=dict(act),
                    data=dict(ev["data"]),
                    condition=cond_tuple,
                    undo_of=ev.get("undo_of"),
                    at=at_dt,
                    source="root" if _is_root() else "service",
                )
            except Exception as exc:  # noqa: BLE001 - best-effort spool fallback
                log.error("event %s could not be spooled while DB unavailable: %s", ev["kind"], exc)
                if no_database is not None:     # neither stored nor waiting: the caller is told, never dropped quietly
                    raise no_database from exc
            raise

        ev["id"] = int(event_id) if event_id is not None else 0
        with _pg_cond:
            _pg_cond.notify_all()
        return ev

    def _pg_join(self, tx, ev: dict, at_dt: datetime, cond_tuple) -> dict:
        """Insert `ev` in the open write transaction `tx` of the change it records (T05-4, ENTERPRISE_PG): both commit
        or roll back together. Nothing is spooled: a failed insert raises and the change rolls back with it. Readers
        waiting for new events are woken only after the commit."""
        from .. import moved_store
        from ..enterprise.store.repos import events as events_repo

        sub = ev["subject"]
        act = ev["actor"]
        event_id = events_repo.append_via_api(
            tx,
            at=at_dt,
            kind=ev["kind"],
            severity=ev["severity"],
            subject=(sub["type"], sub["id"], sub["name"]),
            actor=(act["type"], act["id"], act["name"]),
            condition=cond_tuple,
            undo_of=ev.get("undo_of"),
            data=ev["data"],
        )
        ev["id"] = int(event_id) if event_id is not None else 0
        if event_id is not None and event_kinds.is_security(ev["kind"]):
            st = self._store()

            def read_chain(committed_id: int) -> tuple[int, str] | None:
                with self._open_read(st, auditor=True, consistency="fresh") as rtx:
                    rec = events_repo.get_by_id(rtx, committed_id)
                if rec is None or rec.id != committed_id or rec.hash is None:
                    return None
                ev["prev_hash"] = rec.prev_hash.hex() if rec.prev_hash is not None else ZERO_HASH
                ev["entry_hash"] = rec.hash.hex()
                ev["chain_version"] = int(rec.chain_version)
                return rec.id, ev["entry_hash"]

            tx._read_committed_chain = read_chain   # read after the commit (handles._publish_high_note)

        def wake() -> None:
            with _pg_cond:
                _pg_cond.notify_all()

        moved_store.after_commit(wake)
        return ev

    def write(self, kind: str, subject, actor, data: dict | None = None, *, severity: str | None = None,
              key: str | None = None, now: datetime | None = None, undo_of: int | None = None) -> dict:
        ev = self._prepare(kind, subject, actor, data, severity, key, now, undo_of)
        return self._pg_commit(ev)

    def keep(self, kind: str, subject, actor, data: dict | None, *, severity: str, event_id, at: datetime) -> bool:
        """`write` for an event that is not spooled: True once it is stored, else it raises. `event_id` names it, so
        that asking again stores nothing twice."""
        self._pg_commit(self._prepare(kind, subject, actor, data, severity, None, at), spool=False, spool_id=event_id)
        return True

    def write_many(self, items: list[dict]) -> list[int]:
        """Store a hand-over. The web unit keeps it until it is confirmed, so nothing of it is spooled here. Each event
        is committed before its id is answered; one hand-over runs at a time in this process and reads what is held
        from the primary ("fresh"), so a resend (also one racing its first, timed-out try) finds what that try
        committed and is answered with the stored ids, never written twice."""
        with _HANDOVER_LOCK:
            return self._write_many(items)

    def _write_many(self, items: list[dict]) -> list[int]:
        evs = []
        for i, it in enumerate(items):
            try:
                evs.append(self._prepare(it["kind"], it.get("subject"), it.get("actor"), it.get("data"),
                                         it.get("severity"), it.get("key"), it.get("now"), it.get("undo_of")))
            except EventError as e:
                raise EventError(f"event {i + 1} of {len(items)}: {e}") from None
        held: dict[tuple, int] = {}
        if evs:
            for old in self._events_after(0, (), min(e["at"] for e in evs), audit=_bookkeeping(), consistency="fresh"):
                held.setdefault(_same(old), old["id"])
        ids = []
        for ev in evs:
            known = held.get(_same(ev))
            ids.append(known if known is not None else self._pg_commit(ev, spool=False)["id"])
        return ids

    def chain_head(self) -> dict:
        from ..enterprise.store.repos import events as events_repo

        st = self._store()
        with self._open_read(st, auditor=True, consistency="fresh") as tx:
            head = events_repo.chain_head(tx)
        return {"id": head.chain_id, "hash": head.chain_hash.hex()}

    def last_id(self) -> int:
        from ..enterprise.store.repos import events as events_repo

        st = self._store()
        with self._open_read(st, auditor=True, consistency="fresh") as tx:
            return events_repo.chain_head(tx).last_id

    def oldest(self, *, audit=None) -> int:
        """The oldest event id kept; a feed passes its decision, so it is the oldest its caller may read."""
        from ..enterprise.store.repos import events as events_repo

        st = self._store()
        if audit is None:
            with self._open_read(st, auditor=True, consistency="fresh") as tx:
                return events_repo.oldest_id(tx)
        with self._open_feed(st, audit, consistency="fresh") as tx:
            return events_repo.oldest_id(tx)

    def scope_holds_printer(self, pid: str, who) -> bool:
        """Whether the production scope of `who` (an audit_read.Caller) holds the printer."""
        from ..enterprise.store.repos import production_fleet

        with _caller_read(self._store(), who, "fresh") as tx:
            return production_fleet.scope_holds_printer(tx, pid)

    @contextlib.contextmanager
    def workshop_access(self, audit, *, inventory, actors=False):
        """Discard the operation if its current caller loses access before the result is returned."""
        from ..enterprise.store.errors import PermissionDenied
        from ..enterprise.store.repos import workshop
        from .. import audit_read

        who = audit_read.caller_of(audit)
        if who is None or _is_root():
            raise PermissionError("Caller-scoped workshop history unavailable.")
        try:
            with _caller_read(self._store(), who, "fresh") as tx:
                workshop.require_history_access(tx, inventory, actors=actors and who.kind == "user")
            yield
            with _caller_read(self._store(), who, "fresh") as tx:
                workshop.require_history_access(tx, inventory, actors=actors and who.kind == "user")
        except PermissionDenied as exc:
            raise PermissionError("Insufficient permission to read this workshop history.") from exc

    def workshop_rows(self, rows, audit, high, *, inventory=False):
        """Read a page and its permissions in the same fresh caller transaction, even for empty pages."""
        from .. import audit_read
        from ..enterprise.store.repos import workshop

        who = audit_read.caller_of(audit)
        if who is None or _is_root():
            raise PermissionError("Caller-scoped workshop history unavailable.")
        with _caller_read(self._store(), who, "fresh") as tx:
            workshop.require_history_access(tx, inventory)
            facts = workshop.visible_event_facts(tx, [row["id"] for row in rows], high) if rows else {}
        visible = []
        for row in rows:
            if row["id"] in facts:
                actor, occurred, undone = facts[row["id"]]
                visible.append({**row, "actor": {"name": actor}, "undone": undone,
                                "workshop_occurrence": occurred.timestamp() if occurred is not None else None})
        return visible

    def _events_after(self, since: int, kinds: tuple[str, ...], since_at: datetime | str | None = None, *,
                      audit=None, first: int | None = None, last: int | None = None, match=None,
                      rows: int | None = None, stop: list[int] | None = None,
                      consistency: str = "lagging") -> list[dict]:
        """The events after `since` that `kinds`, `since_at` and `match` (a predicate on the event) let through, oldest
        first. `first=N` stops at the oldest N of them, `last=N` reads back from the newest and keeps the newest N:
        the database is asked for at most N rows a batch, never for the whole tail (a feed or the SIEM forwarder
        reading from 0 costs one page); a read the database cannot filter by itself asks for LIMIT_MAX rows a batch.
        Neither: every one of them. `rows=N` reads at most N rows in all; when it stops there before the end, the id it
        stopped at is put in `stop`, so the caller pages on from it. `consistency="fresh"` for a reader that must see
        its own process's last commits (the hand-over's dedup)."""
        from .. import audit_read, iso_time
        from ..enterprise.store.repos import events as events_repo

        since_dt = _since_dt(since_at)
        sql_kinds = _expand_sql_kinds(kinds)
        want = first if first is not None else last
        filtered = match is not None or since_dt is not None or (bool(kinds) and not sql_kinds)
        batch_n = min(max(int(want), 1), LIMIT_MAX) if want is not None and not filtered else LIMIT_MAX
        if rows is not None:
            batch_n = min(batch_n, max(int(rows), 1))
        out: list[dict] = []
        since = max(int(since or 0), 0)
        cursor = since
        before: int | None = None
        read_n = 0
        st = self._store()
        with self._open_feed(st, audit, consistency=consistency) as tx:
            while True:
                n = batch_n if rows is None else min(batch_n, rows - read_n)
                if n <= 0:
                    if stop is not None:
                        stop.append(before if last is not None else cursor)
                    break
                if last is not None:
                    batch = events_repo.read(tx, since_id=since, before_id=before, kinds=sql_kinds, limit=n,
                                             order="desc")
                else:
                    batch = events_repo.read(tx, since_id=cursor, kinds=sql_kinds, limit=n, order="asc")
                if not batch:
                    break
                read_n += len(batch)
                if last is not None:
                    before = batch[-1].id
                else:
                    cursor = batch[-1].id
                visible = audit_read.filter_records(batch, audit)
                for rec in visible:
                    ev = _record_to_event_dict(rec)
                    if since_dt is not None:
                        ev_dt = iso_time.parse_utc(ev["at"])
                        if ev_dt is None or ev_dt < since_dt:
                            continue
                    if kinds and not ev["kind"].startswith(kinds):
                        continue
                    if match is not None and not match(ev):
                        continue
                    out.append(ev)
                if want is not None and len(out) >= want:
                    break
                if len(batch) < n:
                    break
        if last is not None:
            out = out[:last]
            out.reverse()
        elif first is not None:
            out = out[:first]
        return out

    def all_events(self, since_at: datetime | str | None = None, *, audit=None,
                   kinds: tuple[str, ...] = (), rows: int | None = None) -> list[dict]:
        return self._events_after(0, kinds, _since_dt(since_at), audit=audit, rows=rows)

    def _enrich(self, evs: list[dict], audit) -> list[dict]:
        """`undo.enrich` for `evs` from what it needs and nothing more: the changes of undoable kinds from the first of
        them on (an undo is one of them), at most READ_ROWS_MAX rows. When there are more than that, an undo that may
        have been overtaken by a change past them is not offered."""
        from .. import undo

        if not evs:
            return evs
        later = self._events_after(min(e["id"] for e in evs) - 1, tuple(sorted(undo.UNDOABLE_KINDS)), audit=audit,
                                   first=READ_ROWS_MAX, rows=READ_ROWS_MAX)
        evs = undo.enrich(evs, all_evs=later)
        if len(later) >= READ_ROWS_MAX:
            for ev in evs:
                if (ev.get("undo") or {}).get("possible"):
                    ev["undo"] = {"possible": False, "why_not": "changed_since"}
        return evs

    def undo_window(self, event_id: int) -> tuple[dict | None, list[dict], bool]:
        """What an undo of `event_id` is checked against (`undo.undo_event`): the event, read by its id, and the changes
        of undoable kinds from it on (an undo is one of them), at most READ_ROWS_MAX rows; True when the read stopped
        there, so a change past them may have overtaken it (the undo is then refused, `changed_since`)."""
        from .. import audit_read, undo
        from ..enterprise.store.repos import events as events_repo

        eid = int(event_id)
        st = self._store()
        with self._open_feed(st, None, consistency="fresh") as tx:
            rec = events_repo.get_by_id(tx, eid)
        if rec is None or audit_read.is_hidden_record(rec):
            return None, [], False
        later = self._events_after(eid - 1, tuple(sorted(undo.UNDOABLE_KINDS)), first=READ_ROWS_MAX,
                                   rows=READ_ROWS_MAX)
        return _record_to_event_dict(rec), later, len(later) >= READ_ROWS_MAX

    def get(self, event_id: int, *, audit=None) -> dict | None:
        from .. import audit_read
        from ..enterprise.store.repos import events as events_repo

        try:
            eid = int(event_id)
        except (TypeError, ValueError):
            return None
        shows = audit_read.shows_security(audit)
        st = self._store()
        with self._open_feed(st, audit, consistency="fresh") as tx:
            rec = events_repo.get_by_id(tx, eid)
        if rec is None:
            return None
        if not shows and audit_read.is_hidden_record(rec):
            return None
        return self._enrich([_record_to_event_dict(rec)], audit)[0]

    def read(self, since: int = 0, limit: int = LIMIT_DEFAULT, kinds=None, wait: float = 0, *,
             since_at: datetime | str | None = None, activity: bool = False,
             subject: str | None = None, actor: str | None = None,
             include_undo: bool = False, newest: int | None = None, audit=None) -> dict:
        since = max(int(since or 0), 0)
        limit = min(max(int(limit or LIMIT_DEFAULT), 1), LIMIT_MAX)
        newest = None if newest in (None, "") else min(max(int(newest), 1), LIMIT_MAX)
        since_dt = _since_dt(since_at)
        if isinstance(kinds, str):
            kinds = kinds.split(",")
        prefixes = tuple(p.strip() for p in (kinds or ()) if p and p.strip())
        deadline = time.monotonic() + min(max(float(wait or 0), 0.0), WAIT_MAX)
        seen = None
        while True:
            top = self.last_id()
            if seen is None or top > seen:
                seen = top
                match = ((lambda e: EventStore._matches(e, activity, subject, actor))
                         if (activity or subject or actor) else None)
                # a filtered read reads at most READ_ROWS_MAX rows; when it stops short, `next` is where it stopped
                sql_kinds = _expand_sql_kinds(prefixes)
                filtered = match is not None or since_dt is not None or (bool(prefixes) and not sql_kinds)
                rows = READ_ROWS_MAX if filtered else None
                stop: list[int] = []
                # the limit goes to the database: one more than asked shows whether more follow
                if newest is not None:
                    found = self._events_after(since, prefixes, since_dt, audit=audit, last=newest, match=match,
                                               rows=rows, stop=stop)
                else:
                    found = self._events_after(since, prefixes, since_dt, audit=audit, first=limit + 1, match=match,
                                               rows=rows, stop=stop)
                cut = newest is None and len(found) > limit
                evs = copy.deepcopy(found if newest is not None else found[:limit])
                if evs:
                    if activity or include_undo:
                        evs = self._enrich(evs, audit)
                    nxt = evs[-1]["id"] if cut else (stop[0] if (stop and newest is None) else max(evs[-1]["id"], top))
                    return {"events": evs, "next": nxt, "oldest": self.oldest(audit=audit)}
                if stop:
                    return {
                        "events": [],
                        "next": top if newest is not None else stop[0],
                        "oldest": self.oldest(audit=audit),
                    }
            left = deadline - time.monotonic()
            if left <= 0:
                return {"events": [], "next": self.last_id(), "oldest": self.oldest(audit=audit)}
            with _pg_cond:
                _pg_cond.wait(min(POLL, left))

    def conditions(self) -> list[dict]:
        from ..enterprise.store.repos import events as events_repo

        st = self._store()
        def ask() -> list[dict]:
            with self._open_read(st, auditor=True, consistency="lagging") as tx:
                return [_condition_record_to_dict(r) for r in events_repo.conditions(tx)]

        from .. import config
        return config.once("conditions", ask)

    def is_raised(self, key: str) -> bool:
        return key in {e["condition"]["key"] for e in self.conditions()}

    def read_note(self, name: str) -> ET.Element | None:
        return EventStore().read_note(name)

    def write_note(self, name: str, el: ET.Element) -> None:
        EventStore().write_note(name, el)

    def carry(self, high: int) -> None:
        EventStore().carry(high)

    def prune(self, keep_days: int = KEEP_DAYS, now: datetime | None = None) -> list[str]:
        return []


# ---------------------------------------------------------------- the Hub's own store

def store() -> EventStore | PgEventStore:
    from .. import datastore_mode as dm

    try:
        return _select_store()
    except dm.DatastoreRefused:
        # Even opening the provider or reading its descriptor can refuse.
        # A later deferral cannot reuse the choice made before that refusal.
        _USE_PG_LAST.clear()
        raise


def _select_store() -> EventStore | PgEventStore:
    provider = get_providers().storage
    custom = provider.open_event_store()
    if custom is not None:
        from .. import datastore_mode as dm

        state = dm.read_mode()
        backend = provider.backend_name
        if state.mode in (dm.MIGRATING, dm.RECOVERY_REQUIRED):
            raise dm.DatastoreRefused(state.reason or ("migrating" if state.mode == dm.MIGRATING
                                                       else "recovery_required"),
                                      "the event store", mode=state.mode, action=state.action or None)
        if (not dm.storage_backend_allowed(state.mode, backend)
                or (isinstance(custom, EventStore) and backend != "sqlite")
                or (isinstance(custom, PgEventStore) and backend != "postgresql")
                or not all(callable(getattr(custom, name, None))
                           for name in ("read", "write", "write_many", "get", "last_id", "all_events"))):
            raise dm.DatastoreRefused("recovery_required", "invalid event store selection", mode=state.mode)
        return custom
    return PgEventStore() if _use_pg() else EventStore()


def write(kind: str, subject, actor, data: dict | None = None, **kw) -> dict:
    return store().write(kind, subject, actor, data, **kw)


def write_many(items: list[dict]) -> list[int]:
    try:
        st = store()
    except EventStoreUnknown:
        st = PgEventStore()     # refused as a bad event, the hand-over would be set aside for good by the web unit
    return st.write_many(items)


def read(since: int = 0, limit: int = LIMIT_DEFAULT, kinds=None, wait: float = 0, *, since_at=None,
         activity: bool = False, subject: str | None = None, actor: str | None = None,
         include_undo: bool = False, newest: int | None = None, audit=None, only_events: bool = False) -> dict:
    """`only_events`, with `newest`: just {"events"}, the newest of `kinds` (no `next`, no `oldest`). The head and the
    oldest id are still asked, so the read fails where a full one does; both first, on the auditor's one checkout."""
    st = store()
    if only_events and isinstance(st, PgEventStore):
        prefixes = tuple(p.strip() for p in (kinds or ()) if p and p.strip())
        st.last_id()
        st.oldest(audit=audit)
        return {"events": st._events_after(0, prefixes, None, audit=audit, last=newest)}
    return st.read(since, limit, kinds, wait, since_at=since_at, activity=activity, subject=subject,
                        actor=actor, include_undo=include_undo, newest=newest, audit=audit)


def get(event_id: int, *, audit=None) -> dict | None:
    return store().get(event_id, audit=audit)


def _bookkeeping():
    from .. import audit_read
    return audit_read.token("store-bookkeeping")


def oldest() -> int:
    return store().oldest()


def carry(high: int) -> None:
    store().carry(high)


def conditions() -> list[dict]:
    return store().conditions()


def is_raised(key: str) -> bool:
    return store().is_raised(key)


def last_id() -> int:
    return store().last_id()


def prune(keep_days: int = KEEP_DAYS, now: datetime | None = None) -> list[str]:
    return store().prune(keep_days, now)
