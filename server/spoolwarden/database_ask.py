"""One command, or one watcher round, asks a database that does not answer only once (D589).

Inside `once()` the first failed connection is remembered and every later one in the same context is refused at once,
before it waits. Outside it nothing changes: each caller connects and waits as before."""
from __future__ import annotations

import contextlib
import contextvars
from typing import Iterator

from . import datastore_mode, demo

# what a StoreUnavailable may say about a database that did answer: it is not remembered
_ANSWERED = frozenset({"55P03", "57014", "LockNotAvailable", "QueryCanceled", "rollback_failed", "no_write_role",
                       "pool_closed", "pool_exhausted", "restore_incomplete", "schema_incompatible"})


class Ask:
    """What one command or round has learned about the database."""

    def __init__(self) -> None:
        self.asked = False  # the up-front question has been put
        self.failed = False  # the database did not answer: nothing asks it again


_ASK: contextvars.ContextVar[Ask | None] = contextvars.ContextVar("database_ask", default=None)  # the open scope


@contextlib.contextmanager
def once() -> Iterator[Ask]:
    """The scope of one command or round; one opened inside another is the same scope."""
    held = _ASK.get()
    if held is not None:
        yield held
        return
    opened = Ask()
    token = _ASK.set(opened)
    try:
        yield opened
    finally:
        _ASK.reset(token)


def away() -> bool:
    """The database has not answered in this scope."""
    held = _ASK.get()
    return held is not None and held.failed


def check() -> None:
    """Called before a connection is made or taken from a pool."""
    if away():
        from .enterprise.store.errors import Unreachable
        raise Unreachable("the database does not answer", reason="no_answer")


def missed(exc: BaseException) -> None:
    """Remember a failed connection or a lost one."""
    held = _ASK.get()
    if held is None:
        return
    from .enterprise.store.errors import StoreUnavailable
    reason = getattr(exc, "reason", "")
    if isinstance(exc, StoreUnavailable) and reason not in _ANSWERED and reason not in datastore_mode.REASONS:
        held.failed = True


def ask() -> None:
    """Put the question once, on a new connection with the connect timeout: a connection already in a pool waits
    without limit on a server that has stopped answering."""
    held = _ASK.get()
    if held is None or held.asked:
        return
    held.asked = True
    if demo.is_on() or datastore_mode.read_mode().mode != datastore_mode.ENTERPRISE_PG:
        return
    try:
        from . import moved_store
        from .enterprise.store import pool
        pool.ask_database(moved_store._process(None))
    except Exception as exc:  # noqa: BLE001 - anything but "no answer" is for the caller's own read to report
        missed(exc)
