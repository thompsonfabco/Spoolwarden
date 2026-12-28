"""One command, or one watcher round, asks a database that does not answer only once (D589).

Inside `once()` one plain question decides whether the database is away: put up front, and once more after a read or
write has failed (D661). A server that refuses a new connection in words of its own, other than that it is starting or
stopping, is there (D697). Without such words it is away, unless this process had an answer within HEARD_WITHIN seconds
or a connection of a pool answers. Then every later connection in the same context is refused at once, before it
waits. So it is when the server refuses the login and no pool connection answers: no read can be had, though the server
is there (D721). A failure the database answers around is remembered for what it hit, so the watcher leaves that alone
and compares the rest (D611). Outside it nothing changes: each caller connects and waits as before."""
from __future__ import annotations

import contextlib
import contextvars
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Iterator

from . import datastore_mode, demo

# what a StoreUnavailable may say about a database that did answer: it is not remembered
_ANSWERED = frozenset({"55P03", "57014", "LockNotAvailable", "QueryCanceled", "rollback_failed", "no_write_role",
                       "pool_closed", "pool_exhausted", "restore_incomplete", "schema_incompatible", "schema_unknown",
                       "policy_missing", "login_refused"})
# a lock or statement timeout: the server's own answer about one statement, so the question is not put for it
_TIMEOUTS = frozenset({"55P03", "57014", "LockNotAvailable", "QueryCanceled"})
# the answers that concern the whole database, as a failed role check and a mode refusal do; every other is one read's
_WHOLE = frozenset({"no_write_role", "pool_closed", "restore_incomplete", "schema_incompatible", "schema_unknown",
                    "policy_missing", "login_refused"})
# what a failure says when no answer came: no connection, a lost one, a server that is stopping or starting
_NO_ANSWER = frozenset({"connect_failed", "no_answer", "database_unreachable", "OperationalError", "PoolTimeout",
                        "ConnectionTimeout", "57P01", "57P02", "57P03", "08000", "08001", "08003", "08006"})
POOLED_LIMIT = 5.0  # seconds a connection a pool already has may take to answer: the connect timeout of a new one
HEARD_WITHIN = 15.0  # seconds for which an answer of the server still says that it is there
_HEARD: list[float] = []  # the monotonic time of the last answer this process had
_LAST: list[datetime] = []  # the database's clock as this process last read it
START_ASK_EVERY = 5.0  # seconds a starting service takes its "the database is away" as said before asking again
_START: list["_Start"] = []  # a starting service, and after that while its database stays away; every thread shares it


class Ask:
    """What one command or round has learned about the database."""

    def __init__(self) -> None:
        self.asked = False  # the up-front question has been put
        self.failed = False  # the database did not answer: nothing asks it again
        self.why = ""  # the reason of the first thing that could not be read, "" when all was read
        self.rights: BaseException | None = None  # the first refused rights check met, with the role and the right
        self.whole = ""  # the first reason that concerns the whole database, "" when only single reads failed
        self.misses = 0  # how many reads have failed
        self.since = 0  # `misses` when the watcher's present step began
        self.answered = False  # the up-front question was answered
        self.checked = False  # the question has been put again, after a failed read or write
        self.answers = False  # it was answered then: the database is there, whatever failed
        self.uses: bool | None = None  # whether this mode reads rows from the database; None: not known
        self.mode = ""  # the database mode at the up-front question
        self.refusal = ""  # the server's words when it refused a new connection and is there all the same
        self.shut = False  # it refused one and no pool connection answered: reads are skipped as in an outage
        self.short = False  # the settings could not be read: the short ones over the defaults are in use
        self.clock: tuple[datetime, float] | None = None  # the database's clock as read here, and when (monotonic)

    def server_now(self) -> datetime | None:
        """The database's time now; after a refused new connection a pool's one is asked for it. None when not had."""
        if self.clock is None:
            _pooled_answers()
        if self.clock is None:
            return None
        then, at = self.clock
        return then + timedelta(seconds=time.monotonic() - at)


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


class _Start:
    """What the threads of a starting service share about the database."""

    def __init__(self) -> None:
        self.away_at: float | None = None  # the monotonic time it last did not answer, None while it is there
        self.asking = threading.Lock()  # one question at a time
        self.asker: int | None = None  # the thread putting it, whose own connect is not refused
        self.over = False  # the service listens: this goes as soon as the database answers


@contextlib.contextmanager
def starting() -> Iterator[None]:
    """The start of a service, for every thread of the process: once one plain question finds no answer, each caller
    is refused at once instead of waiting out its own connect timeout, one caller after the other, and the question is
    put again every START_ASK_EVERY seconds. A database that is still away when the start ends (`started`) is treated
    so until it answers."""
    _START[:] = [_Start()]
    try:
        yield
    finally:
        _START.clear()


def started() -> None:
    """The service listens. With the database there, each caller connects and waits as before from now on."""
    for held in _START[:]:
        held.over = True
        if held.away_at is None:
            _START.clear()


def _unanswered(held: _Start) -> bool:
    """A new connection gets no answer: not a server that refuses in words of its own (D697)."""
    from .enterprise.store.errors import RoleCheckError, StoreUnavailable
    held.asker = threading.get_ident()
    try:
        _question()
    except StoreUnavailable as exc:
        reason = getattr(exc, "reason", "")
        return not (isinstance(exc, RoleCheckError) or reason in _ANSWERED or reason in _WHOLE
                    or reason in datastore_mode.REASONS or server_refused(exc))
    except Exception:  # noqa: BLE001 - nothing was asked (the mode, no settings): each step finds that itself
        return False
    finally:
        held.asker = None
    return False


def _start_check(held: _Start) -> None:
    from .enterprise.store.errors import Unreachable
    if held.away_at is None or held.asker == threading.get_ident():     # there, or the question's own connect
        return
    if time.monotonic() - held.away_at >= START_ASK_EVERY and held.asking.acquire(blocking=False):
        try:
            held.away_at = time.monotonic() if _unanswered(held) else None
            if held.away_at is None and held.over:
                _START.clear()
        finally:
            held.asking.release()
    if held.away_at is not None:     # also while another thread asks: nobody waits behind the question
        raise Unreachable("the database does not answer", reason="no_answer")


def _start_missed(held: _Start, exc: BaseException) -> None:
    """A step failed without the server's answer: the question says whether the database is away."""
    from .enterprise.store.errors import RoleCheckError, StoreUnavailable
    reason = getattr(exc, "reason", "")
    if (not isinstance(exc, StoreUnavailable) or isinstance(exc, RoleCheckError) or reason in _ANSWERED
            or reason in _WHOLE or reason in datastore_mode.REASONS):
        return
    if not held.asking.acquire(blocking=False):     # the question runs already (its own failure comes here too)
        return
    try:
        if held.away_at is None and _unanswered(held):
            held.away_at = time.monotonic()
    finally:
        held.asking.release()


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


def heard() -> None:
    """The server answered a statement."""
    _HEARD[:] = [time.monotonic()]


def refusal() -> str:
    """The server's words for refusing a new connection while the database is there, "" when it did not."""
    held = _ASK.get()
    return "" if held is None or held.failed else held.refusal


def shut() -> bool:
    """The server refuses the login and no pool connection answered: nothing is read in this scope."""
    held = _ASK.get()
    return held is not None and held.shut


def settings_short() -> None:
    """The settings could not be read: what is made from them in this scope is made from stand-ins."""
    held = _ASK.get()
    if held is not None:
        held.short = True


def short() -> bool:
    """`settings_short` was said in this scope."""
    held = _ASK.get()
    return held is not None and held.short


def last_answer() -> datetime | None:
    """The database's clock when this process last read it; None when it never did."""
    return _LAST[-1] if _LAST else None


def _read_clock(now: datetime | None) -> None:
    if now is None:
        return
    _LAST[:] = [now]
    if (held := _ASK.get()) is not None:
        held.clock = (now, time.monotonic())


def step() -> None:
    """A step of the watcher's round begins: `step_missed` counts from here."""
    held = _ASK.get()
    if held is not None:
        held.since = held.misses


def step_missed() -> bool:
    """A read has failed since `step`, or nothing can be read at all."""
    held = _ASK.get()
    return held is not None and (bool(whole()) or held.misses > held.since)


_RESTART = "restart the database service"    # the Hub's own cluster only; a remote server has an administrator
# why rows could not be read -> (what to say of the database, what to do)
_UNREAD = {
    "away": ("the database does not answer", "Check the database service: sudo spoolwarden enterprise db status"),
    "restore_incomplete": ("a database restore did not finish",
                           "Finish or abandon the restore: sudo spoolwarden enterprise db restore --resume (or --abandon)"),
    "schema_incompatible": ("the database schema does not fit this Hub",
                            "Update this Hub, or finish the database update: sudo spoolwarden update"),
    "pool_exhausted": ("the database is busy: no connection is free",
                       "Try again shortly; if it stays, check: sudo spoolwarden enterprise db status"),
    **dict.fromkeys(("55P03", "LockNotAvailable"), ("another database session holds what was to be read",
                                                    f"Try again shortly; if it stays, {_RESTART}")),
    **dict.fromkeys(("57014", "QueryCanceled"), ("the database took too long over one read",
                                                 f"Try again shortly; if it stays, {_RESTART}")),
    "53100": ("the database's disk is full (53100)",
              "Free space on the database's disk, then check: sudo spoolwarden enterprise db status"),
    "58P01": ("a database file is missing (58P01)",
              "Check the database's log and disk and restore what is gone: sudo spoolwarden enterprise db status"),
    "58030": ("a database file cannot be read (58030)",
              "Check the database's log and disk: sudo spoolwarden enterprise db status"),
    "login_refused": ("the database refuses the Hub's login",
                      "Check the database: sudo spoolwarden enterprise db status"),
    "credential_unreadable": ("this command was not given the database certificate or password file",
                              "Put a good copy of the file back at its path, readable by root only, then run the "
                              "command again. If the Hub no longer uses that file: sudo spoolwarden modules apply"),
    "one_connection": ("one connection to the database failed",
                       "Try again shortly; if it stays, check: sudo spoolwarden enterprise db status"),
}


START_FIX = "Start the database: sudo spoolwarden enterprise db start"  # for this machine's own cluster only


def hubs_own_database() -> bool:
    """Whether the Hub is on PostgreSQL and database.xml says it is this machine's cluster; False when either cannot
    be read, so a remote server is never told a start."""
    try:
        from .enterprise.store import conninfo
        return (datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG
                and conninfo.load_config().mode == "local")
    except Exception:  # noqa: BLE001 - not known: no start is named
        return False


def note_starting(exc: BaseException, dsn: str) -> None:
    """Mark `exc`, a failed new connection that carries a server's words, when libpq says that server is starting or
    stopping (SQLSTATE 57P03): its words are in the server's language."""
    if "FATAL:" not in str(exc):
        return
    try:
        from psycopg import pq
        from psycopg.conninfo import make_conninfo

        try:
            dsn = make_conninfo(dsn, connect_timeout=5)
        except Exception:  # noqa: BLE001 - asked without a limit of its own
            pass
        if pq.PGconn.ping(dsn.encode()) == pq.Ping.REJECT:
            exc.sw_starting = True
    except Exception:  # noqa: BLE001 - not known: the words decide, as before
        pass


def server_refused(exc: BaseException) -> bool:
    """`exc` carries the words of a server that refused a connection and is there: not those of one that is starting
    or stopping (D697)."""
    if getattr(exc, "sw_starting", False) or getattr(exc.__cause__, "sw_starting", False):
        return False
    said = str(exc)
    return "FATAL:" in said and "the database system is" not in said


def unanswered(exc: object) -> bool:
    """`exc`, a failure in hand, says that the database gave no answer. Nothing is asked. A sign-in outcome says it in
    `unanswered`, the setup helper's refusal in the reason it carries."""
    if getattr(exc, "unanswered", False):
        return True
    extra = getattr(exc, "extra", None)
    reason = str(extra.get("reason") if isinstance(extra, dict) else getattr(exc, "reason", "") or "")
    return reason in _NO_ANSWER and not server_refused(exc)


def _server_is_remote() -> bool:
    try:
        from .enterprise.store import conninfo
    except ImportError:     # without the Enterprise packages there is no server
        return False
    return conninfo.server_is_remote()


def _settings_read() -> bool:
    """Whether database.xml, which says where the database runs, can be read."""
    try:
        from .enterprise.store import conninfo
        conninfo.load_config()
    except Exception:  # noqa: BLE001 - not known
        return False
    return True


def say_unread(reason: str = "") -> tuple[str, str]:
    """What to say of rows that could not be read: (what is wrong with the database, the fix). `reason` is the one the
    failed read itself gave. With nothing remembered (outside a scope) it is a database that does not answer."""
    reason = reason or unread() or "away"
    held = _ASK.get()
    if held is not None and held.rights is not None and reason == getattr(held.rights, "reason", None):
        from .enterprise.store import refused
        return refused.what_of(str(held.rights)), refused.fix_of(getattr(held.rights, "check", ""))
    if reason in ("connect_failed", "no_answer", "OperationalError"):    # the driver's word for a lost server too
        reason = "one_connection" if answers() else "away"
    if reason == "away" and hubs_own_database():
        return _UNREAD[reason][0], START_FIX
    said = _UNREAD.get(reason)
    if said and said[1].endswith(_RESTART):
        if _server_is_remote():
            return said[0], said[1].replace(_RESTART, "ask the database server's administrator")
        if not _settings_read():    # where the database runs is not known: no service of this machine is named
            return said[0], said[1].replace(_RESTART, "restart PostgreSQL on the database's machine")
    return said or (f"the database refused the read: {reason}",
                                   "Check the database: sudo spoolwarden enterprise db status")


def timed_out(reason: str) -> bool:
    """`reason` is a lock or statement limit: the server answered, about one statement."""
    return reason in _TIMEOUTS


def check() -> None:
    """Called before a connection is made or taken from a pool."""
    for start in _START[:]:
        _start_check(start)
    if away():
        from .enterprise.store.errors import Unreachable
        raise Unreachable("the database does not answer", reason="no_answer")
    if shut():
        from .enterprise.store.errors import Unreachable
        raise Unreachable("the database refuses the Hub's login", reason="login_refused")


def missed(exc: BaseException) -> None:
    """Remember what could not be read, and whether the database did not answer."""
    for start in _START[:]:
        _start_missed(start, exc)
    held = _ASK.get()
    if held is None:
        return
    from .enterprise.store.errors import RoleCheckError, StoreUnavailable
    if not isinstance(exc, StoreUnavailable):
        return
    reason = getattr(exc, "reason", "")
    held.why = held.why or reason or "refused"
    held.misses += 1
    if isinstance(exc, RoleCheckError):
        held.rights = held.rights or exc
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
    _read_clock(pool.ask_database(moved_store._process(None)))


def _pooled_answers() -> bool:
    """A connection a pool of this process already has answers a statement in time."""
    from .enterprise import store
    from .enterprise.store import pool
    now = pool.ask_pooled(store.open_stores(), POOLED_LIMIT)
    _read_clock(now)
    return now is not None


def _server_words(exc: BaseException) -> str:
    """What the server, or else the driver, said of a refused connection, on one line."""
    return " ".join(str(exc).split("FATAL:")[-1].split()).rstrip(".")[:200]


# what the server says when it refuses a login -> the code an event stores for it; its own words are not stored: they
# can name an address or a role
_REFUSALS = (
    ("password authentication failed", "password"),
    ("pg_hba.conf", "rules"),
    ("is not permitted to log in", "login_off"),
    ("role  does not exist", "no_role"),
    ("database  does not exist", "no_database"),
    ("permission denied for database", "no_permission"),
    ("connection slots", "slots"),
    ("too many clients", "slots"),
    ("too many connections", "slots"),
    ("not currently accepting connections", "closed"),
)


def refusal_code(words: str) -> str:
    """The code of a refused login in the server's `words`, "other" when they are not known."""
    said = re.sub('"[^"]*"', "", words).lower()     # without the names it quotes
    return next((code for part, code in _REFUSALS if part in said), "other")


def _put(held: Ask) -> bool:
    """The question; whether the database is there for the reads after it (D697)."""
    from .enterprise.store.errors import RoleCheckError, StoreUnavailable
    try:
        _question()
    except StoreUnavailable as exc:
        reason = getattr(exc, "reason", "")
        no_answer = not (isinstance(exc, RoleCheckError) or reason in _ANSWERED or reason in _WHOLE
                         or reason in datastore_mode.REASONS)
        if no_answer:
            if server_refused(exc):
                held.answers, held.refusal = True, _server_words(exc)
                if not _pooled_answers():
                    held.shut = True
                    held.why = held.why or "login_refused"
                    held.whole = held.whole or "login_refused"
                return True
            if _HEARD and time.monotonic() - _HEARD[-1] <= HEARD_WITHIN or _pooled_answers():
                held.answers = True
                return True
            held.failed = True
        missed(exc)         # whole or one read, as any answer
        return False
    return True


def _ask_again(held: Ask) -> None:
    """Once in a scope: whether the database is still there after something failed."""
    if held.checked:
        return
    held.checked = True     # set first: the question's own refusals come back through `missed`
    try:
        held.answers = _put(held)
    except Exception as exc:  # noqa: BLE001 - a refusal before any connection (the mode): not an outage
        held.whole = held.whole or str(getattr(exc, "reason", "") or type(exc).__name__)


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
            held.answered = _put(held)
    except Exception as exc:  # noqa: BLE001 - anything but a store refusal is for the caller's own read to report
        missed(exc)
