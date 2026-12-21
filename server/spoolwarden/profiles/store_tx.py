"""ENTERPRISE_PG: the write transaction the profile stores share (lines C01, documents C03 C05 C06 C07 C08).

A write that runs inside an open one joins it, so a build's rows, its lines and the `current` record commit together.
Writers are kept apart with table locks (SHARE ROW EXCLUSIVE conflicts with itself, not with readers): the Hub's
database role may not take advisory locks."""
from __future__ import annotations

import contextlib
import contextvars
from typing import Any, Iterator

from .. import moved_store

LINES = ("profiles.line", "profiles.line_invalid")    # the tables of the lines store (C01)
DOCUMENTS = ("profiles.document",)                     # the table of the profile records (C03 C05 C06 C07 C08)
LIVE = ("profiles.live_meta",)                         # the live upload's facts (C02 meta)
BUILDS = ("profiles.build",)                           # the build rows (C04)
ORDER = (*BUILDS, *LINES, *DOCUMENTS, *LIVE)           # every lock is taken in this order, so two writers never deadlock

_HELD: contextvars.ContextVar[Any] = contextvars.ContextVar("profiles_tx", default=None)  # open write of this context
_LOCKED: contextvars.ContextVar[frozenset] = contextvars.ContextVar("profiles_tx_locked", default=frozenset())  # tables it locked


def _lock(tx: Any, tables: tuple[str, ...]) -> None:
    from psycopg import sql
    have = _LOCKED.get()
    for table in sorted(set(tables) - have, key=ORDER.index):
        tx.cur.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(sql.Identifier(*table.split("."))))
    _LOCKED.set(have | set(tables))


@contextlib.contextmanager
def writing(*tables: str) -> Iterator[Any]:
    """The write transaction holding the locks of `tables` (names from ORDER); a call inside an open one joins it
    and takes the locks it lacks. Open the outer block with every table it will write, so the order holds."""
    held = _HELD.get()
    if held is not None:
        _lock(held, tables)
        yield held
        return
    with moved_store.write() as tx:
        token, locks = _HELD.set(tx), _LOCKED.set(frozenset())
        try:
            _lock(tx, tables)
            yield tx
        finally:
            _LOCKED.reset(locks)
            _HELD.reset(token)


@contextlib.contextmanager
def reading() -> Iterator[Any]:
    """The open write transaction, which sees its own changes; else a read transaction of its own."""
    held = _HELD.get()
    if held is not None:
        yield held
        return
    with moved_store.read() as tx:
        yield tx


def open_write() -> bool:
    """True inside a `writing` block."""
    return _HELD.get() is not None


# ---------- the profile records (profiles.document): one JSON object for each name ----------

def _documents() -> Any:
    return moved_store.forms().Records("profiles.document", ("name",), json_columns=("body",), version="revision",
                                       touch="updated_at")


def document_row(name: str) -> dict | None:
    """The stored row of record `name` {name, body, revision, updated_at}, or None when there is none. StoreError
    when its body is not an object (a damaged row is never read as no record)."""
    with reading() as tx:
        row = _documents().get(tx, name)
    if row is not None and not isinstance(row["body"], dict):
        from ..enterprise.store.errors import StoreError   # not at the top: lines.py is imported early
        raise StoreError(f"the stored profiles record {name} is damaged")
    return row


def document(name: str) -> dict | None:
    """A copy of record `name`, or None when there is none."""
    row = document_row(name)
    return None if row is None else dict(row["body"])


def put_document(name: str, body: dict) -> None:
    with writing(*DOCUMENTS) as tx:
        _documents().put(tx, {"name": name, "body": body})


def drop_document(name: str, row: dict | None = None) -> int:
    """Remove record `name`; with `row` (as `document_row` read it) only while it is still that row."""
    match = {"name": name}
    if row is not None:
        match.update(revision=row["revision"], updated_at=row["updated_at"])
    with writing(*DOCUMENTS) as tx:
        return _documents().delete(tx, match)
