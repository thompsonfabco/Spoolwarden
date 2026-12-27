"""Storage layer exceptions and PostgreSQL error translation."""
from __future__ import annotations

from contextvars import ContextVar

# The commits without an answer of the request under way (api/commit_unknown.py sets the list), else None.
unconfirmed_commits: ContextVar[list | None] = ContextVar("sw_unconfirmed_commits", default=None)

UNCONFIRMED_CODE = "ent_db_unconfirmed"  # `error` or `code` of an answer whose change may have been stored
UNCONFIRMED_TEXT = "The database did not confirm the change. It may have been stored: check before you try again."  # its English message


def note_unconfirmed() -> None:
    """Note for the request under way, when it keeps such notes, that a change of it may have been stored."""
    noted = unconfirmed_commits.get()
    if noted is not None:
        noted.append(True)


class StoreError(RuntimeError):
    """Base exception for all Enterprise PostgreSQL storage errors."""


class StoreUnavailable(StoreError):
    """Database unreachable, pool exhausted, or lock/statement timeout (HTTP 503)."""

    def __init__(self, message: str = "Enterprise database unavailable", *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


class Unreachable(StoreUnavailable, OSError):
    """A moved store's database does not answer. Also an OSError, so a caller treats it as a file it cannot read."""


class CommitUnknown(StoreUnavailable):
    """A commit got no answer: the change may have been stored. It is never run again."""

    def __init__(self, message: str = "no answer to a commit: the change may have been stored") -> None:
        super().__init__(message, reason="commit_unknown")


class StoreBusy(StoreUnavailable):
    """Every connection of a pool is taken and none came free in time, or its wait queue is full (HTTP 503)."""

    def __init__(self, message: str = "Enterprise database busy: no connection is free") -> None:
        super().__init__(message, reason="pool_exhausted")


class RestorePendingError(StoreUnavailable):
    """Raised whenever a restore-pending marker file or table row exists."""

    def __init__(
        self,
        message: str = (
            "a restore has not finished: "
            "sudo spoolwarden enterprise db restore --resume (or --abandon)"
        ),
        *,
        step: str = "",
        restore_id: str = "",
    ) -> None:
        super().__init__(message, reason="restore_incomplete")
        self.step = step
        self.restore_id = restore_id


class SchemaIncompatibleError(StoreUnavailable):
    """Database schema version is older or newer than this release supports."""

    def __init__(
        self,
        message: str,
        *,
        actual: int | None = None,
        required: int | None = None,
        compatible_from: int | None = None,
    ) -> None:
        super().__init__(message, reason="schema_incompatible")
        self.actual = actual
        self.required = required
        self.compatible_from = compatible_from


class RoleCheckError(StoreUnavailable):
    """Start-up self-check or remote configuration security check failed."""

    def __init__(self, message: str, *, check: str = "") -> None:
        super().__init__(message, reason=check or "role_check")
        self.check = check


RIGHTS_REASON = "role_rights"    # the setup helper's reason for a refused rights check: the database answers


def role_refusal(exc: object) -> RoleCheckError | None:
    """The refused rights check that `exc` is, or was made from (a moved store raises `Unreachable` from it)."""
    for one in (exc, getattr(exc, "__cause__", None)):
        if isinstance(one, RoleCheckError):
            return one
    return None


def rights_refused(exc: object) -> bool:
    """A rights check refused, here or in the setup helper: the database answers, its rights have to be looked at."""
    extra = getattr(exc, "extra", None)
    if isinstance(extra, dict) and extra.get("reason") == RIGHTS_REASON:
        return True
    return role_refusal(exc) is not None or getattr(exc, "rights_refused", False) is True


class ConstraintViolation(StoreError):
    """Database integrity constraint or data validation violation (SQLSTATE 22xxx/23xxx)."""

    def __init__(self, message: str, *, sqlstate: str = "", constraint: str = "") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        self.constraint = constraint


class PermissionDenied(StoreError):
    """Database context or privilege refusal (SQLSTATE 42501)."""

    def __init__(self, message: str = "permission denied", *, sqlstate: str = "42501") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


class RightMissing(PermissionDenied):
    """The Hub's database role lacks a right: PostgreSQL's own check, not a refusal of the person or session."""

    rights_refused = True      # the database answers; its rights have to be looked at (`rights_refused`)


class TransactionConflict(StoreError):
    """The transaction lost to another one (SQLSTATE class 40: serialization failure, deadlock): the same work may
    succeed when run again."""

    def __init__(self, message: str, *, sqlstate: str = "") -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


_UNAVAILABLE_SQLSTATES = frozenset({"55P03", "57014"})
_UNAVAILABLE_PREFIXES = ("08", "53", "57", "58")
_TRANSIENT_SQLSTATES = frozenset({"55P03", "57014"})
_TRANSIENT_PREFIXES = ("40", "08")
_NO_PARTITION_TEXT = "no partition of relation"
_UNAVAILABLE_CLASS_NAMES = frozenset({
    "OperationalError",
    "InterfaceError",
    "PoolTimeout",
    "PoolClosed",
    "TooManyRequests",
    "QueryCanceled",
    "LockNotAvailable",
    "AdminShutdown",
    "CrashShutdown",
    "CannotConnectNow",
})


BUSY_REASONS = frozenset({"pool_exhausted", "conflict"})  # the reasons a busy database is answered with


def busy_reason(exc: object) -> str | None:
    """The reason of a database that answers but could not do this request now (503, try again shortly), else None."""
    if isinstance(exc, StoreBusy):
        return exc.reason
    if isinstance(exc, TransactionConflict):
        return "conflict"
    if isinstance(exc, Unreachable) and exc.reason in BUSY_REASONS:    # a moved store passes the reason on
        return exc.reason
    reason = getattr(exc, "busy_reason", None)    # a sign-in outcome carries it
    extra = getattr(exc, "extra", None)           # the setup helper's refusal carries it with its code
    if not reason and getattr(exc, "status", None) == 503 and isinstance(extra, dict):
        if (getattr(exc, "code", None) or extra.get("code")) == "ent_db_unavailable":
            reason = extra.get("reason")
    return reason if isinstance(reason, str) and reason in BUSY_REASONS else None


def is_lock_or_operational_error(exc: BaseException) -> bool:
    """Return True when exc represents a timeout, lock failure, or connection/pool outage."""
    if isinstance(exc, StoreUnavailable):
        return True
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and (
        sqlstate in _UNAVAILABLE_SQLSTATES or sqlstate[:2] in _UNAVAILABLE_PREFIXES
    ):
        return True
    mod = type(exc).__module__ or ""
    if mod.startswith(("psycopg", "psycopg_pool")):
        for cls in type(exc).__mro__:
            if cls.__name__ in _UNAVAILABLE_CLASS_NAMES:
                return True
    return False


def is_transient_refusal(exc: BaseException) -> bool:
    """True when a refusal says nothing about the statement itself, so running it again later may succeed: a lost
    transaction (class 40), a lock or statement timeout (55P03, 57014), a connection failure (class 08), or a row
    whose month has no partition yet (the maintenance pass creates it). False for a bad kind, value or size."""
    if isinstance(exc, TransactionConflict):
        return True
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and sqlstate:
        if sqlstate in _TRANSIENT_SQLSTATES or sqlstate[:2] in _TRANSIENT_PREFIXES:
            return True
        if sqlstate == "23514" and _NO_PARTITION_TEXT in str(exc):
            return True
    return False


def translate_db_error(exc: BaseException) -> StoreError | None:
    """Translate a psycopg / psycopg_pool exception into a StoreError subclass.

    Returns None for non-database Python exceptions so application errors propagate unchanged.
    """
    if isinstance(exc, StoreError):
        return exc

    sqlstate = getattr(exc, "sqlstate", None)
    mod = type(exc).__module__ or ""
    is_pg = mod.startswith(("psycopg", "psycopg_pool")) or isinstance(sqlstate, str)
    if not is_pg:
        return None

    if isinstance(sqlstate, str):
        if sqlstate == "42501":    # our own RAISE also uses it, for a refused person or session
            checked = getattr(getattr(exc, "diag", None), "source_function", None) == "aclcheck_error"
            return (RightMissing if checked else PermissionDenied)(str(exc), sqlstate=sqlstate)
        if sqlstate in _UNAVAILABLE_SQLSTATES or sqlstate[:2] in _UNAVAILABLE_PREFIXES:
            return StoreUnavailable(str(exc), reason=sqlstate)
        if sqlstate[:2] == "40":
            return TransactionConflict(str(exc), sqlstate=sqlstate)
        if sqlstate[:2] in ("22", "23"):
            diag = getattr(exc, "diag", None)
            constraint = getattr(diag, "constraint_name", "") or ""
            return ConstraintViolation(str(exc), sqlstate=sqlstate, constraint=constraint)

    if is_lock_or_operational_error(exc):
        return StoreUnavailable(str(exc), reason=type(exc).__name__)

    return StoreError(str(exc))


__all__ = [
    "StoreError",
    "StoreUnavailable",
    "CommitUnknown",
    "StoreBusy",
    "RestorePendingError",
    "SchemaIncompatibleError",
    "RoleCheckError",
    "ConstraintViolation",
    "PermissionDenied",
    "TransactionConflict",
    "is_lock_or_operational_error",
    "is_transient_refusal",
    "translate_db_error",
    "RIGHTS_REASON",
    "rights_refused",
    "role_refusal",
]
