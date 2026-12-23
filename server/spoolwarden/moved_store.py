"""Where a moved store lives, and the transaction it is used in.

HOME and LEGACY_SPLIT keep today's files. ENTERPRISE_PG uses the tables of migrations 0052 to 0063 through
`enterprise.store.repos.forms`. A database that does not answer raises `Unreachable`; it never reads as "nothing
stored"."""
from __future__ import annotations

import contextlib
import contextvars
import os
from typing import Any, Iterator

from . import datastore_mode, demo


def __getattr__(name: str) -> Any:
    if name in ("StoreError", "Unreachable"):   # loaded on first use: this module is imported below the enterprise package
        from .enterprise.store import errors
        return getattr(errors, name)
    raise AttributeError(name)


def in_database(code: str) -> bool:
    """True when the store with guard-list code `code` lives in PostgreSQL. False: use the files as today, with the
    caller's own `datastore_mode.guard_store` call, which also refuses in MIGRATING and RECOVERY_REQUIRED."""
    if demo.is_on() or datastore_mode.read_mode().mode != datastore_mode.ENTERPRISE_PG:
        return False
    datastore_mode.guard_store(code, backend="postgresql")
    return True


_NAMED: str | None = None  # the process name a unit gave itself; None: told by the user it runs as


def name_process(name: str | None) -> None:
    """A unit names itself once at its start (the web unit: "web"), for every call that passes no `process`."""
    global _NAMED
    _NAMED = name


def web_unit() -> bool:
    """Whether this process named itself the web unit."""
    return _NAMED == "web"


def _process(process: str | None) -> str:
    if process or _NAMED:
        return process or _NAMED
    return "helper" if hasattr(os, "geteuid") and os.geteuid() == 0 else "service"


@contextlib.contextmanager
def _reachable() -> Iterator[None]:
    from .enterprise.store.errors import StoreUnavailable, Unreachable
    try:
        yield
    except Unreachable:
        raise
    except StoreUnavailable as exc:
        raise Unreachable(str(exc), reason=getattr(exc, "reason", "")) from exc


@contextlib.contextmanager
def read(process: str | None = None) -> Iterator[Any]:
    """A read transaction. The web unit passes `process="web"`."""
    with _reachable():
        from .enterprise import store
        with store.get(_process(process)).read.plain() as tx:
            yield tx


class _Open:
    """The write transaction open in this context: an event raised inside it is inserted in it (T05-4), and what
    must act only once the change is kept (listeners, webhooks, in-memory effects) waits in `after`."""

    __slots__ = ("tx", "process", "after")

    def __init__(self, tx: Any, process: str) -> None:
        self.tx = tx                        # the open write transaction
        self.process = process              # the process name whose write role it runs under
        self.after: list = []               # callables run, in order, after the commit; dropped on rollback


_OPEN: contextvars.ContextVar[_Open | None] = contextvars.ContextVar("moved_store_open", default=None)  # the open write


def event_tx() -> Any:
    """The write transaction open in this context, or None. An event that records a change made inside it is
    inserted in it, so both commit or roll back together."""
    held = _OPEN.get()
    return held.tx if held is not None else None


def after_commit(fn: Any) -> bool:
    """Run `fn` once the open write transaction has committed (never when it rolls back). False when no write is
    open: the caller runs `fn` itself."""
    held = _OPEN.get()
    if held is None:
        return False
    held.after.append(fn)
    return True


def _run_after(after: list) -> None:
    import logging
    for fn in after:
        try:
            fn()
        except Exception:  # noqa: BLE001 - the change is committed; an after-effect must not make it look failed
            logging.getLogger("spoolwarden.moved_store").exception("after-commit effect failed")


@contextlib.contextmanager
def write(process: str | None = None, *, own: bool = False) -> Iterator[Any]:
    """One write transaction (root: the helper's; else the service's), committed when the block ends without error.
    The web unit has no write role: there it raises `Unreachable` (an OSError). Who acted goes into the rows (`actor`)
    and into the event the caller records with `tx.event` or `event_sink.emit` inside the block: one transaction, so
    a failed event insert fails the change. A write opened inside another one of the same process joins it, unless
    `own`: then it commits on its own when its block ends, for a record that must be kept before an outside effect
    (a printer rename's plan, before the first spool moves)."""
    name = _process(process)
    held = _OPEN.get()
    if held is not None and held.process == name and not own:
        yield held.tx
        return
    with _reachable():
        from .enterprise import store
        handle = store.get(name).write
        if handle is None:
            from .enterprise.store.errors import Unreachable
            raise Unreachable("this process has no database write role", reason="no_write_role")
        with (handle.helper() if name == "helper" else handle.task("maintenance")) as tx:
            if hasattr(tx, "strict_events"):    # an event of this change that cannot be inserted fails the change
                tx.strict_events = True
            opened = _Open(tx, name)
            token = _OPEN.set(opened)
            try:
                yield tx
            finally:
                _OPEN.reset(token)
    _run_after(opened.after)


_HELD: contextvars.ContextVar[Any] = contextvars.ContextVar("moved_store_tx", default=None)  # the open locked write


def lock(tx: Any, name: str) -> None:
    """Hold the lock `name` until the transaction ends: what a file lock did for the file. The names are fixed (the
    store's guard-list code), seeded in ops.hub_lock."""
    from .enterprise.store import named_lock
    named_lock.take(tx.cur, named_lock.HUB, name)


@contextlib.contextmanager
def transaction(name: str, process: str | None = None) -> Iterator[Any]:
    """The write transaction that holds the lock `name`. A call made inside one joins it."""
    held = _HELD.get()
    if held is not None:
        lock(held, name)
        yield held
        return
    with write(process) as tx:     # joins an open write of the same process
        lock(tx, name)
        token = _HELD.set(tx)
        try:
            yield tx
        finally:
            _HELD.reset(token)


@contextlib.contextmanager
def reading(process: str | None = None) -> Iterator[Any]:
    """The open `transaction` when there is one, else a read transaction of its own."""
    held = _HELD.get()
    if held is not None:
        yield held
        return
    with read(process) as tx:
        yield tx


def forms() -> Any:
    """`enterprise.store.repos.forms`, loaded when a database-backed store is first used."""
    from .enterprise.store.repos import forms as module
    return module
