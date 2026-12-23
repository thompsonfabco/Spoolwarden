"""One command, or one watcher round, asks a database that does not answer only once (D589).

Inside `once()` one plain question decides whether the database is away: put up front, and once more after a read or
write has failed (D661). When it gets no answer, every later connection in the same context is refused at once, before
it waits. A failure the database answers around is remembered for what it hit, so the watcher leaves that alone and
compares the rest (D611). Outside it nothing changes: each caller connects and waits as before."""
from __future__ import annotations

import contextlib
import contextvars
from typing import Iterator

from . import datastore_mode, demo

# what a StoreUnavailable may say about a database that did answer: it is not remembered
_ANSWERED = frozenset({"55P03", "57014", "LockNotAvailable", "QueryCanceled", "rollback_failed", "no_write_role",
                       "pool_closed", "pool_exhausted", "restore_incomplete", "schema_incompatible", "schema_unknown",
                       "policy_missing"})
# a lock or statement timeout: the server's own answer about one statement, so the question is not put for it
_TIMEOUTS = frozenset({"55P03", "57014", "LockNotAvailable", "QueryCanceled"})
# the answers that concern the whole database, as a failed role check and a mode refusal do; every other is one read's
_WHOLE = frozenset({"no_write_role", "pool_closed", "restore_incomplete", "schema_incompatible", "schema_unknown",
                    "policy_missing"})


class Ask:
    """What one command or round has learned about the database."""

    def __init__(self) -> None:
        self.asked = False  # the up-front question has been put
        self.failed = False  # the database did not answer: nothing asks it again
        self.why = ""  # the reason of the first thing that could not be read, "" when all was read
        self.whole = ""  # the first reason that concerns the whole database, "" when only single reads failed
        self.misses = 0  # how many reads have failed
        self.since = 0  # `misses` when the watcher's present step began
        self.answered = False  # the up-front question was answered
        self.checked = False  # the question has been put again, after a failed read or write
        self.answers = False  # it was answered then: the database is there, whatever failed
        self.uses: bool | None = None  # whether this mode reads rows from the database; None: not known
        self.mode = ""  # the database mode at the up-front question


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


def unread() -> str:
    """Why rows could not be read in this scope: "away" (no answer), the database's reason, or "" (all was read)."""
    held = _ASK.get()
    if held is None:
        return ""
    return "away" if held.failed else held.why


def answers() -> bool:
    """The database answered the question put after a failure."""
    held = _ASK.get()
    return held is not None and held.answers and not held.failed


def whole() -> str:
    """Why nothing at all can be read in this scope ("away" or the database's reason), "" when at most single reads
    failed."""
    held = _ASK.get()
    if held is None:
        return ""
    return "away" if held.failed else held.whole


def misses() -> int:
    """How many reads have failed in this scope."""
    held = _ASK.get()
    return 0 if held is None else held.misses


def step() -> None:
    """A step of the watcher's round begins: `step_missed` counts from here."""
    held = _ASK.get()
    if held is not None:
        held.since = held.misses


def step_missed() -> bool:
    """A read has failed since `step`, or nothing can be read at all."""
    held = _ASK.get()
    return held is not None and (bool(whole()) or held.misses > held.since)


# why rows could not be read -> (what to say of the database, what to do)
_UNREAD = {
    "away": ("the database does not answer", "Check the database service: sudo spoolwarden enterprise db status"),
    "restore_incomplete": ("a database restore did not finish",
                           "Finish or abandon the restore: sudo spoolwarden enterprise db restore --resume (or --abandon)"),
    "schema_incompatible": ("the database schema does not fit this Hub",
                            "Check it: sudo spoolwarden enterprise db status, then update the Hub or run: "
                            "sudo spoolwarden enterprise db migrate"),
    "pool_exhausted": ("the database is busy: no connection is free",
                       "Try again shortly; if it stays, check: sudo spoolwarden enterprise db status"),
    **dict.fromkeys(("55P03", "LockNotAvailable"), ("another database session holds what was to be read",
                                                    "Try again shortly; if it stays, restart the database service")),
    **dict.fromkeys(("57014", "QueryCanceled"), ("the database took too long over one read",
                                                 "Try again shortly; if it stays, restart the database service")),
    "53100": ("the database's disk is full (53100)",
              "Free space on the database's disk, then check: sudo spoolwarden enterprise db status"),
    "58P01": ("a database file is missing (58P01)",
              "Check the database's log and disk and restore what is gone: sudo spoolwarden enterprise db status"),
    "58030": ("a database file cannot be read (58030)",
              "Check the database's log and disk: sudo spoolwarden enterprise db status"),
    "one_connection": ("one connection to the database failed",
                       "Try again shortly; if it stays, check: sudo spoolwarden enterprise db status"),
}


def say_unread(reason: str = "") -> tuple[str, str]:
    """What to say of rows that could not be read: (what is wrong with the database, the fix). `reason` is the one the
    failed read itself gave. With nothing remembered (outside a scope) it is a database that does not answer."""
    reason = reason or unread() or "away"
    if reason in ("connect_failed", "no_answer"):
        reason = "one_connection" if answers() else "away"
    return _UNREAD.get(reason) or (f"the database refused the read: {reason}",
                                   "Check the database: sudo spoolwarden enterprise db status")


def check() -> None:
    """Called before a connection is made or taken from a pool."""
    if away():
        from .enterprise.store.errors import Unreachable
        raise Unreachable("the database does not answer", reason="no_answer")


def missed(exc: BaseException) -> None:
    """Remember what could not be read, and whether the database did not answer."""
    held = _ASK.get()
    if held is None:
        return
    from .enterprise.store.errors import RoleCheckError, StoreUnavailable
    if not isinstance(exc, StoreUnavailable):
        return
    reason = getattr(exc, "reason", "")
    held.why = held.why or reason or "refused"
    held.misses += 1
    if isinstance(exc, RoleCheckError) or reason in _WHOLE or reason in datastore_mode.REASONS:
        held.whole = held.whole or reason or "refused"
    elif reason in _TIMEOUTS:
        return
    elif held.answered:     # it answered up front: only the question says that it is gone now
        _ask_again(held)
    elif reason not in _ANSWERED:
        held.failed = True


def _question() -> None:
    """A new connection outside the pools, with the connect timeout."""
    from . import moved_store
    from .enterprise.store import pool
    pool.ask_database(moved_store._process(None))


def _ask_again(held: Ask) -> None:
    """Once in a scope: whether the database is still there after something failed."""
    if held.checked:
        return
    held.checked = True     # set first: the question's own refusals come back through `missed`
    from .enterprise.store.errors import StoreUnavailable
    try:
        _question()
    except StoreUnavailable as exc:
        missed(exc)         # whole or one read, as any answer
        reason = getattr(exc, "reason", "")
        if reason not in _ANSWERED and reason not in _WHOLE and reason not in datastore_mode.REASONS:
            held.failed = True
    except Exception as exc:  # noqa: BLE001 - a refusal before any connection (the mode): not an outage
        held.whole = held.whole or str(getattr(exc, "reason", "") or type(exc).__name__)
    else:
        held.answers = True


def ask() -> None:
    """Put the question once, on a new connection with the connect timeout: a connection already in a pool waits
    without limit on a server that has stopped answering. Asked in every mode that reads rows from the database."""
    held = _ASK.get()
    if held is None or held.asked:
        return
    held.asked = True
    try:
        held.mode = datastore_mode.read_mode().mode
        uses = False  # this mode reads rows from the database
        if held.mode in (datastore_mode.ENTERPRISE_PG, datastore_mode.LEGACY_SPLIT) and not demo.is_on():
            from .events.sink import enterprise_log
            uses = enterprise_log()
        held.uses = uses
        if uses:
            _question()
            held.answered = True
    except Exception as exc:  # noqa: BLE001 - anything but a store refusal is for the caller's own read to report
        missed(exc)
