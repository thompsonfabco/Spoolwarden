"""Where a moved store lives, and the transaction it is used in.

HOME and LEGACY_SPLIT keep today's files. ENTERPRISE_PG uses the tables of migrations 0052 to 0063 through
`enterprise.store.repos.forms`. A database that does not answer raises `Unreachable`; it never reads as "nothing
stored"."""
from __future__ import annotations

import contextlib
import os
from typing import Any, Iterator

from . import datastore_mode, demo
from .enterprise.store.errors import StoreUnavailable


class Unreachable(StoreUnavailable, OSError):
    """The database does not answer. Also an OSError, so a caller treats it as it treats a file it cannot read."""


def in_database(code: str) -> bool:
    """True when the store with guard-list code `code` lives in PostgreSQL. False: use the files as today, with the
    caller's own `datastore_mode.guard_store` call, which also refuses in MIGRATING and RECOVERY_REQUIRED."""
    if demo.is_on() or datastore_mode.read_mode().mode != datastore_mode.ENTERPRISE_PG:
        return False
    datastore_mode.guard_store(code, backend="postgresql")
    return True


def _process(process: str | None) -> str:
    if process:
        return process
    return "helper" if hasattr(os, "geteuid") and os.geteuid() == 0 else "service"


@contextlib.contextmanager
def _reachable() -> Iterator[None]:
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


@contextlib.contextmanager
def write(process: str | None = None) -> Iterator[Any]:
    """One write transaction (root: the helper's; else the service's), committed when the block ends without error.
    The web unit has no write role. Who acted goes into the rows (`actor`) and into the event the caller records
    with `tx.event`."""
    with _reachable():
        from .enterprise import store
        name = _process(process)
        handle = store.get(name).write
        with (handle.helper() if name == "helper" else handle.task("maintenance")) as tx:
            yield tx
