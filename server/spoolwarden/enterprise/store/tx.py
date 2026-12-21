"""Transaction wrapper and commit-time audit event queue (§8.4)."""
from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID

from ... import event_kinds
from .errors import (
    ConstraintViolation,
    PermissionDenied,
    StoreUnavailable,
    is_lock_or_operational_error,
    translate_db_error,
)
from .types import require_utc

log = logging.getLogger("spoolwarden.enterprise.store.tx")

_BAD_CHARS = re.compile("[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_MAX_PARTY_LEN = 1000
_VALID_CONDITION_STATES = ("raised", "cleared")


def _clean_text(value: Any) -> str:
    return _BAD_CHARS.sub(" ", str(value))


def _truncate_party(value: Any) -> str:
    text = _clean_text(value)
    if len(text) > _MAX_PARTY_LEN:
        return text[: _MAX_PARTY_LEN - 1] + "\u2026"
    return text


def _normalize_party(party: dict[str, str], label: str) -> tuple[dict[str, str], list[str]]:
    if not isinstance(party, dict):
        raise ValueError(f"{label} must be a dict with 'type', 'id', 'name'")
    ptype = _truncate_party(party.get("type", "")).strip()
    if not ptype:
        raise ValueError(f"{label}.type must be a non-empty string")
    pid = _truncate_party(party.get("id", ""))
    pname = _truncate_party(party.get("name", ""))
    cleaned = {"type": ptype, "id": pid, "name": pname}
    return cleaned, [ptype, pid, pname]


def _normalize_data(data: dict[str, Any] | None) -> tuple[dict[str, str], list[str], list[str]]:
    if not data:
        return {}, [], []
    cleaned: dict[str, str] = {}
    names: list[str] = []
    values: list[str] = []
    for k, v in data.items():
        if v is None:
            continue
        ck = _clean_text(k)
        cv = _clean_text(v)
        cleaned[ck] = cv
        names.append(ck)
        values.append(cv)
    return cleaned, names, values


@dataclass(frozen=True)
class _QueuedEvent:
    kind: str
    severity: str
    subject: dict[str, str]
    subject_arr: list[str]
    actor: dict[str, str]
    actor_arr: list[str]
    data: dict[str, str]
    value_names: list[str]
    value_values: list[str]
    condition: tuple[str, Literal["raised", "cleared"]] | None
    condition_arr: list[str] | None
    undo_of: int | None
    at: datetime
    spool_id: UUID | None
    has_state_change: bool


def _spool_queued(ev: _QueuedEvent, *, source: Literal["root", "service"]) -> None:
    """Write a failed non-security or standalone event to the local audit spool."""
    from . import audit_spool

    audit_spool.spool_event(
        kind=ev.kind,
        severity=ev.severity,
        subject=dict(ev.subject),
        actor=dict(ev.actor),
        data=dict(ev.data) if ev.data else None,
        condition=ev.condition,
        undo_of=ev.undo_of,
        at=ev.at,
        spool_id=ev.spool_id,
        source=source,
    )


class _TranslatingCursor:
    """Cursor proxy that raises the store error at the statement that caused it.

    A driver error inside a transaction arrives at the call as its StoreError (same mapping as translate_db_error),
    so a caller inside the transaction can catch ConstraintViolation and the rest there. PostgreSQL still holds the
    transaction aborted after such an error: a caller that catches and goes on must run the statement under
    Tx.savepoint(). Errors raised at commit (deferred constraints) are still translated where the transaction ends.
    """

    def __init__(self, cur: Any) -> None:
        self._cur = cur

    def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        try:
            out = getattr(self._cur, name)(*args, **kwargs)
        except Exception as exc:
            translated = translate_db_error(exc)
            if translated is None or translated is exc:
                raise
            raise translated from exc
        return self if out is self._cur else out

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("execute", *args, **kwargs)

    def executemany(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("executemany", *args, **kwargs)

    def fetchone(self) -> Any:
        return self._call("fetchone")

    def fetchmany(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("fetchmany", *args, **kwargs)

    def fetchall(self) -> Any:
        return self._call("fetchall")

    def __iter__(self) -> Iterator[Any]:
        return iter(self.fetchall())

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cur, name)


class Tx:
    """Active database transaction holding a single cursor and commit-time event queue."""

    def __init__(
        self,
        cur: Any,
        *,
        read_only: bool,
        context_kind: str,
        spool_source: Literal["root", "service"] = "service",
    ) -> None:
        self.cur = cur if isinstance(cur, _TranslatingCursor) else _TranslatingCursor(cur)
        self.read_only = read_only
        self.context_kind = context_kind
        self._spool_source: Literal["root", "service"] = spool_source
        self._queued: list[_QueuedEvent] = []
        self._flushed: bool = False
        self.spooled = False  # an event of this transaction went to the spool file, which a rollback does not undo
        self._high_note: int | None = None
        self._read_committed_chain: Callable[[int], tuple[int, str] | None] | None = None
        self.strict_events: bool = False  # True (a moved-store write, T05-4): an event of a change is never spooled

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        """Run a block under its own SAVEPOINT so a caller can catch a store error and keep the transaction.

        An error in the block rolls back to the savepoint, which leaves the transaction usable, and propagates
        unchanged. If the rollback itself fails, that error propagates and the whole transaction rolls back.
        Nesting is safe: PostgreSQL resolves a repeated savepoint name to the most recent one.
        """
        prior_note = self._high_note
        self.cur.execute("SAVEPOINT sw_sp")
        try:
            yield
        except BaseException:
            self._high_note = prior_note
            self.cur.execute("ROLLBACK TO SAVEPOINT sw_sp")
            self.cur.execute("RELEASE SAVEPOINT sw_sp")
            raise
        self.cur.execute("RELEASE SAVEPOINT sw_sp")

    def event(
        self,
        kind: str,
        subject: dict[str, str],
        actor: dict[str, str],
        data: dict[str, Any] | None = None,
        *,
        severity: str | None = None,
        condition: tuple[str, Literal["raised", "cleared"]] | None = None,
        undo_of: int | None = None,
        at: datetime | None = None,
        spool_id: UUID | None = None,
        has_state_change: bool = True,
    ) -> None:
        """Queue an audit event to be appended LAST before COMMIT via api.event_append."""
        if self.read_only:
            raise PermissionDenied("cannot queue events on a read-only transaction")
        if self._flushed:
            raise RuntimeError("cannot queue events after transaction flush")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("event kind must be a non-empty string")
        kind_str = kind.strip()

        if severity is None:
            meta = event_kinds.get(kind_str)
            sev_str = meta.severity if meta is not None else "info"
        else:
            sev_str = str(severity).strip()
            if not sev_str:
                raise ValueError("event severity must be non-empty")

        subj_dict, subj_arr = _normalize_party(subject, "subject")
        actor_dict, actor_arr = _normalize_party(actor, "actor")
        data_dict, val_names, val_values = _normalize_data(data)

        cond_norm: tuple[str, Literal["raised", "cleared"]] | None = None
        cond_arr: list[str] | None = None
        if condition is not None:
            if not isinstance(condition, tuple) or len(condition) != 2:
                raise ValueError("condition must be a (key, 'raised'|'cleared') 2-tuple")
            ckey_raw, cstate_raw = condition
            ckey = _clean_text(ckey_raw).strip()
            if not ckey:
                raise ValueError("condition key must be non-empty")
            if cstate_raw not in _VALID_CONDITION_STATES:
                raise ValueError(
                    f"invalid condition state {cstate_raw!r}; expected 'raised' or 'cleared'"
                )
            cstate: Literal["raised", "cleared"] = "raised" if cstate_raw == "raised" else "cleared"
            cond_norm = (ckey, cstate)
            cond_arr = [ckey, cstate]

        if at is None:
            ev_at = datetime.now(timezone.utc)
        else:
            ev_at = require_utc(at, "at")

        if undo_of is not None:
            undo_of = int(undo_of)

        if spool_id is not None and not isinstance(spool_id, UUID):
            raise ValueError("spool_id must be a UUID or None")

        self._queued.append(
            _QueuedEvent(
                kind=kind_str,
                severity=sev_str,
                subject=subj_dict,
                subject_arr=subj_arr,
                actor=actor_dict,
                actor_arr=actor_arr,
                data=data_dict,
                value_names=val_names,
                value_values=val_values,
                condition=cond_norm,
                condition_arr=cond_arr,
                undo_of=undo_of,
                at=ev_at,
                spool_id=spool_id,
                has_state_change=bool(has_state_change),
            )
        )

    def _spool(self, ev: _QueuedEvent) -> None:
        """Spool a queued event and note it, so that the transaction is not run a second time."""
        self.spooled = True
        _spool_queued(ev, source=self._spool_source)

    def _append_event_sql(self, ev: _QueuedEvent) -> Any:
        self.cur.execute(
            "SELECT api.event_append(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                ev.at,
                ev.kind,
                ev.severity,
                ev.subject_arr,
                ev.actor_arr,
                ev.condition_arr,
                ev.undo_of,
                ev.value_names,
                ev.value_values,
                ev.spool_id,
            ),
        )
        row = self.cur.fetchone()
        return row[0] if row is not None else None

    def _flush_events(self) -> list[int | None]:
        """Append all queued events LAST before COMMIT following §8.4 rules."""
        self._flushed = True
        if not self._queued:
            return []

        unique_kinds = list(dict.fromkeys(ev.kind for ev in self._queued))
        any_state_change = any(ev.has_state_change for ev in self._queued)

        try:
            self.cur.execute(
                "SELECT name, security FROM api.kind_security(%s)",
                (unique_kinds,),
            )
            rows = self.cur.fetchall()
        except Exception as exc:
            if not any_state_change and is_lock_or_operational_error(exc):
                for ev in self._queued:
                    self._spool(ev)
                return [None for _ in self._queued]
            translated = translate_db_error(exc)
            if translated is not None and translated is not exc:
                raise translated from exc
            raise

        sec_map: dict[str, bool] = {str(name): bool(sec) for name, sec in rows}
        for ev in self._queued:
            if ev.kind not in sec_map:
                raise ConstraintViolation(
                    f"unknown event kind: {ev.kind}",
                    sqlstate="22023",
                )

        appended_ids: list[int | None] = []
        for ev in self._queued:
            is_security = sec_map[ev.kind]

            if is_security and ev.has_state_change:
                try:
                    appended_ids.append(self._append_event_sql(ev))
                except Exception as exc:
                    if is_lock_or_operational_error(exc):
                        raise StoreUnavailable(
                            f"security event append failed for {ev.kind}; transaction rolled back",
                            reason=str(getattr(exc, "sqlstate", None) or type(exc).__name__),
                        ) from exc
                    translated = translate_db_error(exc)
                    if translated is not None and translated is not exc:
                        raise translated from exc
                    raise
                continue

            if not ev.has_state_change:
                try:
                    self.cur.execute("SAVEPOINT sw_ev")
                    ev_id = self._append_event_sql(ev)
                    self.cur.execute("RELEASE SAVEPOINT sw_ev")
                    appended_ids.append(ev_id)
                except Exception as exc:
                    try:
                        self.cur.execute("ROLLBACK TO SAVEPOINT sw_ev")
                        self.cur.execute("RELEASE SAVEPOINT sw_ev")
                    except Exception:
                        pass
                    log.warning("standalone event %s append failed (%s); spooling", ev.kind, exc)
                    self._spool(ev)
                    appended_ids.append(None)
                continue

            # Non-security event with a state change: SAVEPOINT -> rollback savepoint + spool -> commit state.
            self.cur.execute("SAVEPOINT sw_ev")
            try:
                ev_id = self._append_event_sql(ev)
                self.cur.execute("RELEASE SAVEPOINT sw_ev")
                appended_ids.append(ev_id)
            except Exception as exc:
                try:
                    self.cur.execute("ROLLBACK TO SAVEPOINT sw_ev")
                    self.cur.execute("RELEASE SAVEPOINT sw_ev")
                except Exception as rb_exc:
                    translated = translate_db_error(rb_exc) or translate_db_error(exc)
                    if translated is not None:
                        raise translated from exc
                    raise
                if self.strict_events:
                    # the event records a change made in this transaction: both roll back (T05-4), never spooled
                    translated = translate_db_error(exc)
                    if translated is not None and translated is not exc:
                        raise translated from exc
                    raise
                log.warning("non-security event %s append failed (%s); spooling", ev.kind, exc)
                self._spool(ev)
                appended_ids.append(None)

        # Only successful, non-duplicate appends survived their savepoints.
        for event_id in reversed(appended_ids):
            if event_id is not None:
                self._high_note = int(event_id)
                break
        return appended_ids


__all__ = ["Tx"]
