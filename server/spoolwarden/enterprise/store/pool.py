"""Per-handle PostgreSQL pools, on-demand connectors, and §7.7 start-up self-check."""
from __future__ import annotations

import atexit
import copy
import logging
import threading
import time
import traceback
import weakref
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from concurrent.futures import Future, TimeoutError as NoneInTime, as_completed
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from ... import database_ask
from ... import datastore_mode as dm
from ... import moved_store
from . import conninfo, refused
from .datastore_identity import check_binding
from .conninfo import DatabaseConfig, PROCESS_ROLE_MAP
from .errors import (
    CommitUnknown,
    RestorePendingError,
    RoleCheckError,
    SchemaIncompatibleError,
    StoreBusy,
    StoreUnavailable,
    translate_db_error,
    unconfirmed_commits,
)
from .handles import ReadHandle, WriteHandle
from .types import ProcessName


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


log = logging.getLogger("spoolwarden.enterprise.store.pool")

MIN_SERVER_VERSION_NUM = 160000
DEFAULT_SCHEMA_REQUIRES = 4
OPEN_TIMEOUT = 5.0  # seconds: what the first connections of a store's pools may take together, as connect_timeout
LONG_OPEN_PAUSE = 60.0  # seconds after an opening that used up OPEN_TIMEOUT in which a pool's first connection has PoolSpec.timeout
# How long the server may be silent on a pooled connection before it is given up: every byte that moves starts the limit
# anew. A frozen server keeps its sockets open and its kernel answers TCP keepalives, so only a limit on this side ends
# the wait.
ANSWER_WITHIN = 10.0    # seconds for a request's statements: twice the longest statement limit of the pooled roles
COMMIT_WITHIN = 60.0    # seconds for a commit: a slow disk may stall it, and one that is cut may still be stored
CHECK_WITHIN = 5.0      # seconds for the checks of a new or a checked-out connection
EXIT_WAIT = 1.0         # seconds the process's end waits for each thread of a pool that is still open
RECONNECT_WITHIN = 5.0  # seconds a pool goes on retrying one connection; after that a later request starts over


@dataclass(frozen=True)
class PoolSpec:
    pooled: bool
    max_size: int
    timeout: float = 2.0
    max_idle: float = 300.0
    max_lifetime: float = 3600.0
    max_waiting: int = 64  # requests that may wait for a connection, above the 40 worker threads that can ask at once


POOL_SPECS: dict[ProcessName, tuple[PoolSpec, PoolSpec | None]] = {    # (read pool, write pool) of each process
    # two services use the inventory roles: their pools and a start-up check each stay within the roles' limits
    "inventory": (    # one inventory service: (reads, writes)
        PoolSpec(pooled=True, max_size=4, timeout=2.0, max_idle=300.0, max_lifetime=3600.0),
        PoolSpec(pooled=True, max_size=3, timeout=2.0, max_idle=300.0, max_lifetime=3600.0),
    ),
    "service": (
        PoolSpec(pooled=True, max_size=6, timeout=2.0, max_idle=300.0, max_lifetime=3600.0),
        PoolSpec(pooled=True, max_size=4, timeout=2.0, max_idle=300.0, max_lifetime=3600.0),
    ),
    "web": (
        PoolSpec(pooled=True, max_size=3, timeout=2.0, max_idle=300.0, max_lifetime=3600.0),
        None,
    ),
    "helper": (
        PoolSpec(pooled=False, max_size=1, timeout=2.0),
        PoolSpec(pooled=False, max_size=1, timeout=2.0),
    ),
    "owner": (
        PoolSpec(pooled=False, max_size=1, timeout=2.0),
        PoolSpec(pooled=False, max_size=1, timeout=2.0),
    ),
    "backup": (
        PoolSpec(pooled=False, max_size=1, timeout=2.0),
        None,
    ),
}


class _NoAnswer(Exception):
    """The server did not answer within the connection's limit."""


def _until(gen: Any, conn: Any) -> Any:
    """A psycopg wait generator that gives up after `conn.sw_answer_within` seconds in which the socket neither took
    nor gave anything. psycopg resumes it at least every tenth of a second, also when the socket says nothing."""
    try:
        wanted = next(gen)
        heard = time.monotonic()    # when the socket last took or gave something
        while True:
            ready = yield wanted
            wanted = gen.send(ready)    # first take what has arrived
            if ready:
                heard = time.monotonic()
            elif time.monotonic() - heard >= conn.sw_answer_within:
                raise _NoAnswer()
    except StopIteration as done:
        return done.value


def _forget_gone_callers(pool: Any) -> None:
    """Take the callers that gave up out of the queue of the psycopg pool `pool`. The library leaves them there until a
    connection is made and counts them against max_waiting: after enough of them it turns everybody away before queueing,
    and only a queued caller makes it connect again, so without connections it stayed so until a restart."""
    if getattr(pool, "_waiting", None):    # somebody is, or was, queueing
        with pool._lock:
            for gone in [caller for caller in pool._waiting if caller.error]:    # no connection can be given to it
                pool._waiting.remove(gone)


def _commit_unanswered() -> CommitUnknown:
    """Note a commit without an answer, for the log and for the request that asked for it."""
    log.warning("no answer to a commit: the change may have been stored; it is not run again")
    noted = unconfirmed_commits.get()
    if noted is not None:
        noted.append(True)
    return CommitUnknown()


def _limit_waits(conn: Any) -> None:
    """Give up `conn` when the server is silent for `conn.sw_answer_within` seconds, COMMIT_WITHIN at least in a commit.
    It is then closed, so no pool hands it out again, and the caller gets psycopg's OperationalError. A commit without
    an answer, for this reason or a lost connection, is a CommitUnknown."""
    wait = getattr(conn, "wait", None)
    if wait is None:
        return
    send = getattr(conn, "_exec_command", None)    # psycopg sends every COMMIT through it, also a transaction block's

    def committing(command: Any, *args: Any, **kwargs: Any) -> Any:
        if command != b"COMMIT" or conn.closed:    # a closed connection sends nothing
            return (yield from send(command, *args, **kwargs))
        before = conn.sw_answer_within
        conn.sw_answer_within = max(before, COMMIT_WITHIN)
        conn.sw_committing = True
        try:
            return (yield from send(command, *args, **kwargs))
        finally:
            conn.sw_answer_within = before

    def limited(gen: Any, *args: Any, **kwargs: Any) -> Any:
        psycopg, _psycopg_pool = _import_psycopg()
        conn.sw_committing = False
        try:
            return wait(_until(gen, conn), *args, **kwargs)
        except _NoAnswer:
            seconds = conn.sw_answer_within
            conn.close()
            if conn.sw_committing:
                raise _commit_unanswered() from None
            raise psycopg.OperationalError(f"no answer from the database within {seconds:g} seconds") from None
        except psycopg.OperationalError as exc:
            if conn.sw_committing and exc.sqlstate is None:    # with a SQLSTATE the server did answer
                raise _commit_unanswered() from exc
            raise

    conn.sw_answer_within = CHECK_WITHIN  # seconds the server may be silent in the next exchange
    conn.sw_committing = False            # whether the exchange under way is a commit
    conn.wait = limited
    if send is not None:
        conn._exec_command = committing


def allow_slow_statement(cur: Any, seconds: float) -> None:
    """Until `cur`'s connection goes back to its pool: a statement that may run for `seconds`, silent all that time, is
    waited for that much longer."""
    conn = getattr(cur, "connection", None)    # a stand-in cursor has none, and so no limit to raise
    if conn is not None:
        conn.sw_answer_within = seconds + ANSWER_WITHIN


def _mark_lost_commits(conn: Any) -> None:
    """Make a commit of `conn` that gets no answer a CommitUnknown, with no limit on how long it is waited for: for the
    setup helper's on-demand connections, which have none."""
    wait, send = getattr(conn, "wait", None), getattr(conn, "_exec_command", None)
    if wait is None or send is None:    # a stand-in connection
        return

    def committing(command: Any, *args: Any, **kwargs: Any) -> Any:
        if command == b"COMMIT" and not conn.closed:    # a closed connection sends nothing
            conn.sw_committing = True
        return (yield from send(command, *args, **kwargs))

    def marked(gen: Any, *args: Any, **kwargs: Any) -> Any:
        psycopg, _psycopg_pool = _import_psycopg()
        conn.sw_committing = False
        try:
            return wait(gen, *args, **kwargs)
        except psycopg.OperationalError as exc:
            if conn.sw_committing and exc.sqlstate is None:    # with a SQLSTATE the server did answer
                raise _commit_unanswered() from exc
            raise

    conn.sw_committing = False    # whether the exchange under way is a commit
    conn.wait = marked
    conn._exec_command = committing


@dataclass(frozen=True)
class SelfCheckInfo:
    role_name: str
    server_version_num: int
    server_encoding: str
    schema_version: int
    compatible_from: int


class _OpenWaits:
    """How long the pools of one store may wait for their first connection: OPEN_TIMEOUT together, so a slow database
    can still open. After an opening that used it up, the next ones wait as a request does (PoolSpec.timeout) for
    LONG_OPEN_PAUSE seconds: every request opens a store that failed again, and a database that is down must not cost
    each of them the long wait."""

    _lock = threading.Lock()          # guards _ran_out_at
    _ran_out_at: float | None = None  # monotonic time of the last opening that used up OPEN_TIMEOUT, in this process

    def __init__(self) -> None:
        with self._lock:
            at = _OpenWaits._ran_out_at
        self._left = OPEN_TIMEOUT if at is None or time.monotonic() - at >= LONG_OPEN_PAUSE else None

    def open(self, connector: _PooledConnector, spec: PoolSpec) -> None:
        """Open one pool and take its waiting time off what is left for the next one."""
        if self._left is None:
            connector.open()
            return
        try:
            connector.open(timeout=self._left)
        except StoreUnavailable:
            if OPEN_TIMEOUT - self._left + connector.open_wait > spec.timeout:     # longer than a request may wait
                with self._lock:
                    _OpenWaits._ran_out_at = time.monotonic()
            raise
        self._left = max(0.0, self._left - connector.open_wait)


def _import_psycopg() -> tuple[Any, Any]:
    """Lazily import psycopg and psycopg_pool only when the store is opened."""
    try:
        import psycopg
        import psycopg_pool
    except ImportError as exc:
        raise StoreUnavailable(
            f"PostgreSQL driver (psycopg / psycopg_pool) is not installed: {exc}",
            reason="driver_missing",
        ) from exc
    return psycopg, psycopg_pool


def _let_go(exc: BaseException) -> BaseException:
    """`exc` without its traceback, and its finished frames without their locals: psycopg's errors and its connect()
    frame hold each other, and they the unfinished connection (one error for each address of the server's name)."""
    traceback.clear_frames(exc.__traceback__)
    return exc.with_traceback(None)


def _schema_xml_path() -> Path:
    return Path(__file__).resolve().parent / "schema.xml"


def _required_schema_version(schema_xml: Path | None = None) -> int:
    target = schema_xml if schema_xml is not None else _schema_xml_path()
    try:
        from . import migrate

        req, _compat = migrate.parse_schema_xml(target.read_bytes())
        return req
    except (OSError, DefusedXmlException, ET.ParseError, ValueError) as exc:
        log.error("Enterprise schema.xml at %s is missing or invalid: %s", target, exc)
        raise SchemaIncompatibleError(
            f"Enterprise schema.xml at {target} is missing or invalid: {exc}"
        ) from exc


def check_restore_pending_file(marker_path: Path | None = None) -> None:
    """Raise RestorePendingError immediately if the host restore-pending.xml file exists."""
    found = conninfo.read_restore_pending_file(marker_path)
    if found is not None:
        restore_id, step = found
        raise RestorePendingError(
            f"a restore has not finished (step: {step}): "
            "sudo spoolwarden enterprise db restore --resume (or --abandon)",
            step=step,
            restore_id=restore_id,
        )


def _check_before_connect() -> None:
    """Refuse a disallowed backend before a missing configuration or outage can mask the mode."""
    dm.guard_store(dm.GUARD_GENERIC, backend="postgresql")
    try:
        check_restore_pending_file()
    except RestorePendingError as exc:
        database_ask.missed(exc)
        raise
    database_ask.check()


@contextmanager
def _check_cursor(conn: Any) -> Iterator[Any]:
    """Leave the connection idle or discard it without masking the original refusal."""
    completed = False
    try:
        with conn.cursor() as cur:
            yield cur
        completed = True
    finally:
        try:
            conn.rollback()
        except Exception as exc:
            with suppress(Exception):
                conn.close()
            if completed:
                raise StoreUnavailable(reason="rollback_failed") from exc


def run_self_check(
    conn: Any,
    cfg: DatabaseConfig,
    role_key: str,
    *,
    restore_pending_file: Path | None = None,
    schema_xml: Path | None = None,
) -> SelfCheckInfo:
    """Execute the §7.7 start-up self-check on an open connection."""
    check_restore_pending_file(restore_pending_file)
    expected_role = cfg.roles[role_key]

    try:
        with _check_cursor(conn) as cur:
            # 1. Database-level restore-pending check (restore_state.restore_pending).
            try:
                cur.execute("SELECT restore_id, step FROM restore_state.restore_pending LIMIT 1")
                pending_row = cur.fetchone()
            except Exception as exc:
                sqlstate = getattr(exc, "sqlstate", None)
                if sqlstate in ("42P01", "3F000"):
                    raise SchemaIncompatibleError(
                        "Enterprise database schema is not initialized (restore_state.restore_pending missing)"
                    ) from exc
                raise

            if pending_row is not None:
                restore_id = str(pending_row[0] or "")
                step = str(pending_row[1] or "unknown")
                raise RestorePendingError(
                    f"a restore has not finished (step: {step}): "
                    "sudo spoolwarden enterprise db restore --resume (or --abandon)",
                    step=step,
                    restore_id=restore_id,
                )

            # 2. current_user, session_user, server version, encoding, pg_roles flags.
            cur.execute(
                "SELECT current_user::text, session_user::text, "
                "current_setting('server_version_num')::integer, "
                "pg_catalog.pg_encoding_to_char(d.encoding), "
                "r.rolsuper, r.rolcreaterole, r.rolcreatedb, r.rolreplication, r.rolbypassrls "
                "FROM pg_catalog.pg_roles r "
                "JOIN pg_catalog.pg_database d ON d.datname = current_database() "
                "WHERE r.rolname = current_user"
            )
            row = cur.fetchone()
            if row is None:
                raise RoleCheckError(
                    f"current_user missing from pg_catalog.pg_roles for {role_key}",
                    check="role_missing",
                )

            (
                cur_user,
                sess_user,
                server_version_num,
                server_encoding,
                rolsuper,
                rolcreaterole,
                rolcreatedb,
                rolreplication,
                rolbypassrls,
            ) = row

            cur_user = str(cur_user)
            sess_user = str(sess_user)
            server_version_num = int(server_version_num)
            server_encoding = str(server_encoding)

            if cur_user != expected_role or sess_user != expected_role:
                raise RoleCheckError(
                    f"role mismatch for {role_key}: expected {expected_role}, "
                    f"got current_user={cur_user} session_user={sess_user}",
                    check="current_user",
                )

            refusal = refused.flags_refused(cur_user, (rolsuper, rolcreaterole, rolcreatedb, rolreplication,
                                                       rolbypassrls))
            if refusal is not None:
                raise refusal

            if server_version_num < MIN_SERVER_VERSION_NUM:
                raise RoleCheckError(
                    f"PostgreSQL server version {server_version_num} is below required {MIN_SERVER_VERSION_NUM}",
                    check="server_version",
                )

            if server_encoding != "UTF8":
                raise RoleCheckError(
                    f"PostgreSQL database encoding {server_encoding!r} must be 'UTF8'",
                    check="server_encoding",
                )

            owns_objects = False
            member_of_configured: str | None = None

            # Transitive role memberships for all roles (runtime + owner).
            cur.execute(
                "SELECT r.rolname::text "
                "FROM pg_catalog.pg_roles r "
                "WHERE r.rolname <> current_user "
                "  AND pg_catalog.pg_has_role(current_user, r.oid, 'MEMBER')"
            )
            members = [str(r[0]) for r in cur.fetchall()]
            refusal = refused.membership_refused(role_key, cur_user, members, cfg.roles)
            if refusal is not None:
                raise refusal

            if role_key != "owner":
                # 3. Runtime roles must own nothing (pg_class.relowner, pg_proc.proowner).
                cur.execute(
                    "SELECT EXISTS ("
                    "  SELECT 1 FROM pg_catalog.pg_class c "
                    "  JOIN pg_catalog.pg_roles r ON r.oid = c.relowner "
                    "  WHERE r.rolname = current_user"
                    ") OR EXISTS ("
                    "  SELECT 1 FROM pg_catalog.pg_proc p "
                    "  JOIN pg_catalog.pg_roles r ON r.oid = p.proowner "
                    "  WHERE r.rolname = current_user"
                    ")"
                )
                owns_row = cur.fetchone()
                owns_objects = bool(owns_row[0]) if owns_row is not None else False
                if owns_objects:
                    raise RoleCheckError(
                        f"runtime role {cur_user} owns database objects",
                        check="owns_nothing",
                    )

                # 4. ops.process_role match.
                try:
                    cur.execute(
                        "SELECT role::text FROM ops.process_role WHERE process = %s",
                        (role_key,),
                    )
                    pr_row = cur.fetchone()
                except Exception as exc:
                    sqlstate = getattr(exc, "sqlstate", None)
                    if sqlstate in ("42P01", "3F000"):
                        raise SchemaIncompatibleError(
                            "Enterprise database schema is not initialized (ops.process_role missing)"
                        ) from exc
                    raise
                if pr_row is None or str(pr_row[0]) != cur_user:
                    actual_pr = str(pr_row[0]) if pr_row is not None else None
                    raise RoleCheckError(
                        f"ops.process_role mismatch for {role_key}: "
                        f"expected {cur_user}, got {actual_pr!r}",
                        check="process_role",
                    )

            # 5. Remote-mode post-connect validation via remote.validate_remote_config (§7.5).
            if cfg.mode == "remote":
                role_attrs = {
                    "role_key": role_key,
                    "role": cur_user,
                    "current_user": cur_user,
                    "session_user": sess_user,
                    "expected_role": expected_role,
                    "rolsuper": bool(rolsuper),
                    "rolcreaterole": bool(rolcreaterole),
                    "rolcreatedb": bool(rolcreatedb),
                    "rolreplication": bool(rolreplication),
                    "rolbypassrls": bool(rolbypassrls),
                    "owns_objects": owns_objects,
                    "member_of": members,
                    "member_of_configured": member_of_configured,
                }
                conninfo._validate_remote_delegate(
                    cfg.raw,
                    server_version_num=server_version_num,
                    server_encoding=server_encoding,
                    role_attrs=role_attrs,
                )

            # 7. Schema compatibility check (§7.7, §9.3).
            try:
                cur.execute(
                    "SELECT version, compatible_from FROM ops.schema_state WHERE singleton = true"
                )
                sch_row = cur.fetchone()
            except Exception as exc:
                sqlstate = getattr(exc, "sqlstate", None)
                if sqlstate in ("42P01", "3F000"):
                    raise SchemaIncompatibleError(
                        "Enterprise database schema is not initialized (ops.schema_state missing)"
                    ) from exc
                raise

            if sch_row is None:
                raise SchemaIncompatibleError(
                    "Enterprise database ops.schema_state has no version row"
                )

            actual_version = int(sch_row[0])
            actual_compat = int(sch_row[1])
            req_version = _required_schema_version(schema_xml)

            if actual_version < req_version:
                raise SchemaIncompatibleError(
                    f"Enterprise database schema ({actual_version}) is older than required ({req_version})",
                    actual=actual_version,
                    required=req_version,
                    compatible_from=actual_compat,
                )
            if actual_compat > req_version:
                raise SchemaIncompatibleError(
                    f"Enterprise database schema ({actual_version}, compatible_from={actual_compat}) "
                    f"is newer than supported ({req_version})",
                    actual=actual_version,
                    required=req_version,
                    compatible_from=actual_compat,
                )

            # 8. Check the installation binding in the same transaction as the role and schema checks.
            check_binding(cur)

        return SelfCheckInfo(
            role_name=cur_user,
            server_version_num=server_version_num,
            server_encoding=server_encoding,
            schema_version=actual_version,
            compatible_from=actual_compat,
        )
    except (RestorePendingError, RoleCheckError, SchemaIncompatibleError, StoreUnavailable):
        raise
    except Exception as exc:
        translated = translate_db_error(exc)
        if translated is not None:
            raise translated from exc
        raise


_POOLED: weakref.WeakSet = weakref.WeakSet()  # the pooled connectors of this process, for close_pools_at_exit


def close_pools_at_exit() -> None:
    """Close the pools still open when a command or helper ends, however it ends. Left to the interpreter's own
    teardown, a pool's threads cannot be joined any more (Python 3.14 prints a traceback for each pool)."""
    for connector in list(_POOLED):
        connector.close(timeout=EXIT_WAIT)


atexit.register(close_pools_at_exit)


class _PooledConnector:
    """psycopg_pool.ConnectionPool wrapper with §7.7 start-up self-check."""

    def __init__(
        self,
        cfg: DatabaseConfig,
        role_key: str,
        spec: PoolSpec,
        *,
        prepare_threshold: int | None | object = conninfo._UNSET,
    ) -> None:
        self._cfg = cfg
        self._role_key = role_key
        self._spec = spec
        self._prepare_threshold = prepare_threshold
        self._pool: Any = None
        self._closed = False
        self.self_check_info: SelfCheckInfo | None = None
        self.open_wait = 0.0  # seconds that the last open() waited for the pool's first connection
        self._checkout = threading.local()
        self._taken = 0  # connections that callers hold now
        self._taken_lock = threading.Lock()  # guards _taken and _served
        self._served = 0  # connections handed out sound so far: tells a slow queue from a database that is away
        self._refusal: StoreUnavailable | None = None  # why the pool's last new connection was refused, until one works
        _POOLED.add(self)

    def _check_checkout(self, conn: Any) -> None:
        """The pool's check on every checkout, in the caller's thread: the liveness round trip also reads
        `restore_state.restore_pending`, whose row (kept by an abandoned disaster restore without the host file)
        closes the store as the start-up self-check does. Noted here, raised by `connection()`: a raising check only
        makes the pool try other connections until it times out. In ENTERPRISE_PG the same statement reads the database's
        name, its cluster and the cutover row, kept on the connection for `check_binding`."""
        conn.sw_answer_within = CHECK_WITHIN
        conn.sw_binding = None
        prev = conn.autocommit
        if not prev:
            conn.autocommit = True
        try:
            row, conn.sw_binding = _checkout_rows(conn)
        finally:
            if not prev:
                try:
                    conn.autocommit = False
                except Exception:
                    pass
        self._checkout.pending = (str(row[0] or ""), str(row[1] or "unknown")) if row is not None else None

    def _configure(self, conn: Any) -> None:
        _limit_waits(conn)
        try:
            run_self_check(conn, self._cfg, self._role_key)
        except dm.DatastoreRefused:
            # The binding is checked last. The pool retries configure failures in a background thread,
            # losing the refusal. Recheck it on this connection in the caller before allowing any use.
            pass
        except (RestorePendingError, RoleCheckError, SchemaIncompatibleError) as exc:
            self._refusal = exc    # the caller only times out: connection() tells it this
            conn.close()    # psycopg_pool does not, and the error holds the connection in a loop only gc would free
            raise
        except Exception:
            self._refusal = None
            conn.close()
            raise
        self._refusal = None

    def _connection_class(self, psycopg: Any) -> Any:
        """The driver's connection, noting why the server refused a new one; None for a driver without the class."""
        connector = self
        base = getattr(psycopg, "Connection", None)  # the class the pool makes its connections of
        if base is None:
            return None

        class Noting(base):
            @classmethod
            def connect(cls, conninfo_str: str = "", **kwargs: Any) -> Any:
                try:
                    return super().connect(conninfo_str, **kwargs)
                except Exception as exc:
                    # a server that does not answer also ends here, and then an earlier refusal is no longer told
                    words = str(exc)  # what the server or the driver said
                    note_starting(exc, conninfo_str)
                    connector._refusal = (StoreBusy() if _no_free_place(exc) else None) or (refused.connect_off(words, connector._cfg.roles[connector._role_key],
                                                              connector._cfg.dbname)
                                          or refused.login_off(words)
                                          # any other refusal of a server that is there: no start is named for it
                                          or (StoreUnavailable(words, reason="login_refused")
                                              if database_ask.server_refused(exc) else None))
                    raise _let_go(exc)

        return Noting

    def open(self, timeout: float | None = None) -> SelfCheckInfo:
        """Check a first connection, then open the pool. The pool's own first connection, self-check included, has
        `timeout` seconds (PoolSpec.timeout when None); requests on the open pool always have PoolSpec.timeout."""
        self.open_wait = 0.0
        _check_before_connect()
        psycopg, psycopg_pool = _import_psycopg()
        dsn = conninfo.build_conninfo(self._cfg, self._role_key)
        kwargs = conninfo.build_connect_kwargs(
            self._cfg,
            self._role_key,
            prepare_threshold=self._prepare_threshold,
        )
        # the start-up self-check runs first on a connection of its own: inside the pool a failing `configure` only
        # counts as a failed connection attempt, so the caller would get a PoolTimeout in place of the reason
        # (restore pending, wrong role, incompatible schema)
        try:
            first = psycopg.connect(dsn, **kwargs)
        except Exception as exc:
            _let_go(exc)
            note_starting(exc, dsn)
            refusal = refused.connect_off(str(exc), self._cfg.roles[self._role_key], self._cfg.dbname)
            if refusal is not None:
                raise refusal from exc
            translated = translate_db_error(exc)
            if translated is not None:
                raise translated from exc
            raise StoreUnavailable(str(exc), reason="connect_failed") from exc
        try:
            _limit_waits(first)
            run_self_check(first, self._cfg, self._role_key)
        finally:
            try:
                first.close()
            except Exception:
                pass
        noting = self._connection_class(psycopg)  # the class that keeps a refused login's reason
        pool = psycopg_pool.ConnectionPool(
            **({} if noting is None else {"connection_class": noting}),
            conninfo=dsn,
            kwargs=kwargs,
            min_size=0,
            max_size=self._spec.max_size,
            timeout=self._spec.timeout,
            max_waiting=self._spec.max_waiting,
            max_idle=self._spec.max_idle,
            max_lifetime=self._spec.max_lifetime,
            reconnect_timeout=RECONNECT_WITHIN,
            check=self._check_checkout,
            configure=self._configure,
            open=False,
        )
        try:
            pool.open(wait=False)
            began = time.monotonic()
            reached = False
            try:
                with pool.connection(timeout=self._spec.timeout if timeout is None else timeout) as conn:
                    self.open_wait, reached = time.monotonic() - began, True
                    conn.sw_answer_within = ANSWER_WITHIN
                    info = run_self_check(conn, self._cfg, self._role_key)
            finally:
                if not reached:
                    self.open_wait = time.monotonic() - began
            self._pool = pool
            self._closed = False
            self.self_check_info = info
            return info
        except BaseException as exc:
            try:
                pool.close()
            except Exception:
                pass
            translated = translate_db_error(exc)
            if translated is not None:
                raise translated from exc
            raise

    def ask(self, limit: float) -> datetime | None:
        """The server's time over a connection of this pool, without `connection()`'s checks and notes."""
        pool = self._pool
        if self._closed or pool is None:
            return None
        try:
            with pool.connection(timeout=limit) as conn:
                return conn.execute("SELECT pg_catalog.statement_timestamp()").fetchone()[0]
        finally:
            _forget_gone_callers(pool)

    @contextmanager
    def connection(self) -> Iterator[Any]:
        pool = self._pool  # the psycopg pool asked here, also when close() drops it meanwhile
        if self._closed or pool is None:
            raise StoreUnavailable("connection pool is closed", reason="pool_closed")
        _check_before_connect()
        moved_store.release_shared()    # an idle shared read would hold one connection while this waits for another
        self._checkout.pending = None
        held = False  # whether this caller got a connection
        served = self._served
        try:
            with pool.connection(timeout=self._spec.timeout) as conn:
                with self._taken_lock:
                    self._taken += 1
                held = True
                self._refusal = None
                conn.sw_answer_within = ANSWER_WITHIN
                pending = getattr(self._checkout, "pending", None)
                if pending is not None:
                    raise RestorePendingError(
                        f"a restore has not finished (step: {pending[1]}): "
                        "sudo spoolwarden enterprise db restore --resume (or --abandon)",
                        step=pending[1],
                        restore_id=pending[0],
                    )
                # Never raise a binding refusal inside the pool's retrying check callback. Leave the
                # connection idle so the caller can select its own isolation level and transaction mode.
                with _check_cursor(conn) as cur:
                    check_binding(cur)
                database_ask.heard()
                with self._taken_lock:
                    self._served += 1
                yield conn
        except Exception as exc:
            # A full wait queue is always busy (a pool still opening its connections has none taken). A database that does
            # not answer also times out here: a timeout is busy when callers hold the whole pool, or when others got a
            # working connection while this one waited.
            raised = type(exc).__name__  # the pool's own errors are told by name
            if not held and (raised == "TooManyRequests"
                             or raised == "PoolTimeout" and (self._taken >= self._spec.max_size
                                                             or self._served != served
                                                             and self._refusal is None)):
                busy = StoreBusy()
                database_ask.missed(busy)
                raise busy from exc
            if not held and raised == "PoolTimeout" and self._refusal is not None:
                told = copy.copy(self._refusal)  # a copy: the kept one must not collect every caller's traceback
                database_ask.missed(told)
                raise told from exc
            translated = translate_db_error(exc)
            if translated is not None:
                database_ask.missed(translated)
            if translated is not None and translated is not exc:
                raise translated from exc
            raise
        finally:
            if held:
                with self._taken_lock:
                    self._taken -= 1
            else:
                _forget_gone_callers(pool)

    def stats(self) -> dict[str, int]:
        if self._closed or self._pool is None:
            return {"used": 0, "max": self._spec.max_size}
        try:
            raw = self._pool.get_stats()
            size = int(raw.get("pool_size", 0))
            avail = int(raw.get("pool_available", 0))
            return {"used": max(0, size - avail), "max": self._spec.max_size}
        except Exception:
            return {"used": 0, "max": self._spec.max_size}

    def close(self, **how: float) -> None:        # how: psycopg_pool's own arguments of close
        self._closed = True
        pool = self._pool
        self._pool = None
        if pool is not None:
            try:
                pool.close(**how)
            except Exception:
                pass


def used_up() -> bool:
    """Callers of this process hold every connection of one of its pools: the next one waits."""
    return any(c._taken >= c._spec.max_size for c in list(_POOLED) if not c._closed)


def _checkout_rows(conn: Any) -> tuple[Any, tuple | None]:
    """(the restore_pending row or None, ((database name, cluster identifier or None), cutover rows) or None when they
    were not read). Not read outside ENTERPRISE_PG, nor when the statement cannot name them: `check_binding` then asks
    itself and says why. A role that may not call pg_control_system() is remembered on the connection, and its
    statement asks only whether it may by now."""
    if dm.read_mode().mode == dm.ENTERPRISE_PG:
        closed = getattr(conn, "sw_cluster_closed", False) is True
        for without_cluster in ((True,) if closed else (False, True)):
            try:
                # One round trip for all, in one of two literal statements: they differ in the cluster column only, which
                # for a role refused pg_control_system() asks whether it may call it by now. Both tables are named first:
                # a trace or a log keeps the start of a statement
                if without_cluster:
                    cur = conn.execute(
                        "WITH p AS (TABLE restore_state.restore_pending), s AS (TABLE sw_meta.datastore_singleton) "
                        "SELECT p.found, p.restore_id, p.step, s.singleton_id, s.cutover_id, s.generation, s.epoch, "
                        "pg_catalog.current_database(), pg_catalog.has_function_privilege("
                        "pg_catalog.to_regprocedure('pg_catalog.pg_control_system()'), 'EXECUTE') "
                        "FROM (VALUES (1)) AS one(x) "
                        "LEFT JOIN (SELECT true AS found, restore_id, step FROM p LIMIT 1) AS p ON true "
                        "LEFT JOIN (SELECT singleton_id, cutover_id, generation, epoch FROM s LIMIT 2) AS s ON true")
                else:
                    cur = conn.execute(
                        "WITH p AS (TABLE restore_state.restore_pending), s AS (TABLE sw_meta.datastore_singleton) "
                        "SELECT p.found, p.restore_id, p.step, s.singleton_id, s.cutover_id, s.generation, s.epoch, "
                        "pg_catalog.current_database(), "
                        "(SELECT system_identifier::text FROM pg_catalog.pg_control_system()) "
                        "FROM (VALUES (1)) AS one(x) "
                        "LEFT JOIN (SELECT true AS found, restore_id, step FROM p LIMIT 1) AS p ON true "
                        "LEFT JOIN (SELECT singleton_id, cutover_id, generation, epoch FROM s LIMIT 2) AS s ON true")
                found = cur.fetchall()
            except Exception as exc:
                code = getattr(exc, "sqlstate", None)
                if code not in ("42P01", "3F000", "42501", "42703"):
                    raise
                if code != "42501":
                    break
                continue
            first = found[0]  # (pending?, restore_id, step, singleton_id, cutover_id, generation, epoch, database, cluster)
            pending = (first[1], first[2]) if first[0] else None
            conn.sw_cluster_closed = without_cluster
            if without_cluster and first[8]:    # granted since: `check_binding` asks, the next statement reads it
                conn.sw_cluster_closed = False
                return pending, None
            identity = (first[7], None if without_cluster else first[8])
            return pending, (identity, [tuple(r[3:7]) for r in found if r[3] is not None])
    return conn.execute("SELECT restore_id, step FROM restore_state.restore_pending LIMIT 1").fetchone(), None


# the server's words for SQLSTATE 53300; a refused login carries no SQLSTATE of its own
_NO_PLACE_WORDS = ("too many connections for", "too many clients already", "remaining connection slots are reserved")
_PLACE_PAUSE = 0.05        # seconds before the first new try for a free place
_PLACE_PAUSE_MOST = 0.25   # the longest pause between two tries


def _no_free_place(exc: BaseException) -> bool:
    """A login refused because every place is taken: the only refusal that passes by waiting."""
    if getattr(exc, "sqlstate", None) == "53300":
        return True
    words = str(exc)
    return any(said in words for said in _NO_PLACE_WORDS)


class _OnDemandConnector:
    """Single on-demand connection connector for helper / owner / backup processes."""

    def __init__(
        self,
        cfg: DatabaseConfig,
        role_key: str,
        spec: PoolSpec,
        *,
        prepare_threshold: int | None | object = conninfo._UNSET,
    ) -> None:
        self._cfg = cfg
        self._role_key = role_key
        self._spec = spec
        self._prepare_threshold = prepare_threshold
        self._lock = threading.Lock()
        self._conn: Any = None
        self._in_use = False
        self._closed = False
        self._deadline = 0.0    # time.monotonic() up to which a full server is asked again, set by connection()
        self.self_check_info: SelfCheckInfo | None = None

    def _ensure_connected_locked(self) -> Any:
        if self._closed:
            raise StoreUnavailable("on-demand connector is closed", reason="pool_closed")
        _check_before_connect()

        if self._conn is not None and not getattr(self._conn, "closed", False):
            # a reused connection passed its self-check before any restore began: the row is read again
            conn = self._conn
            try:
                with _check_cursor(conn) as cur:
                    cur.execute("SELECT restore_id, step FROM restore_state.restore_pending LIMIT 1")
                    row = cur.fetchone()
                    if row is not None:
                        raise RestorePendingError(
                            f"a restore has not finished (step: {row[1] or 'unknown'}): "
                            "sudo spoolwarden enterprise db restore --resume (or --abandon)",
                            step=str(row[1] or "unknown"),
                            restore_id=str(row[0] or ""),
                        )
                    check_binding(cur)
            except (dm.DatastoreRefused, RestorePendingError, StoreUnavailable):
                self._conn = None
                with suppress(Exception):
                    conn.close()
                raise
            except Exception:
                with suppress(Exception):
                    conn.close()
                self._conn = None
            else:
                return conn

        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

        psycopg, _psycopg_pool = _import_psycopg()
        dsn = conninfo.build_conninfo(self._cfg, self._role_key)
        kwargs = conninfo.build_connect_kwargs(
            self._cfg,
            self._role_key,
            prepare_threshold=self._prepare_threshold,
        )
        pause = _PLACE_PAUSE
        while True:
            try:
                conn = psycopg.connect(dsn, **kwargs)
                break
            except Exception as exc:
                _let_go(exc)
                if _no_free_place(exc):     # another process of this role ends soon: helpers live for one request
                    if time.monotonic() + pause < self._deadline:
                        time.sleep(pause)
                        pause = min(pause * 2, _PLACE_PAUSE_MOST)
                        continue
                    raise StoreBusy() from exc
                refusal = refused.connect_off(str(exc), self._cfg.roles[self._role_key], self._cfg.dbname)
                if refusal is not None:
                    raise refusal from exc
                translated = translate_db_error(exc)
                if translated is not None:
                    raise translated from exc
                raise StoreUnavailable(str(exc), reason="connect_failed") from exc

        try:
            info = run_self_check(conn, self._cfg, self._role_key)
        except BaseException:
            try:
                conn.close()
            except Exception:
                pass
            raise

        if self._role_key in PROCESS_ROLE_MAP["helper"]:
            _mark_lost_commits(conn)
        self._conn = conn
        self.self_check_info = info
        return conn

    def ask(self, limit: float) -> datetime | None:
        """The server's time over the connection held here; None when none is held or it is in use."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            conn = self._conn
            if conn is None or getattr(conn, "closed", False):
                return None
            with _check_cursor(conn) as cur:
                cur.execute("SELECT pg_catalog.statement_timestamp()")
                return cur.fetchone()[0]
        finally:
            self._lock.release()

    @contextmanager
    def connection(self) -> Iterator[Any]:
        deadline = time.monotonic() + self._spec.timeout    # the wait for the lock and for a place, together
        acquired = self._lock.acquire(timeout=self._spec.timeout)
        if not acquired:
            busy = StoreBusy()
            database_ask.missed(busy)
            raise busy
        try:
            self._deadline = deadline
            try:
                conn = self._ensure_connected_locked()
            except StoreUnavailable as exc:
                database_ask.missed(exc)
                raise
            database_ask.heard()
            self._in_use = True
            try:
                yield conn
            except BaseException as exc:
                if getattr(conn, "closed", False) or getattr(conn, "broken", False):
                    self._conn = None
                translated = translate_db_error(exc)
                if translated is not None:
                    database_ask.missed(translated)
                if translated is not None and translated is not exc:
                    raise translated from exc
                raise
            finally:
                self._in_use = False
        finally:
            self._lock.release()

    def stats(self) -> dict[str, int]:
        return {"used": 1 if self._in_use else 0, "max": 1}

    def close(self) -> None:
        self._closed = True
        with self._lock:
            conn = self._conn
            self._conn = None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


class Store:
    """Process-scoped PostgreSQL store holding a ReadHandle and optional WriteHandle."""

    def __init__(
        self,
        *,
        process: ProcessName,
        config: DatabaseConfig,
        read_connector: Any,
        write_connector: Any | None,
    ) -> None:
        self.process: ProcessName = process
        self.config: DatabaseConfig = config
        self._read_connector = read_connector
        self._write_connector = write_connector
        self.read: ReadHandle = ReadHandle(read_connector, process=process)
        self.write: WriteHandle | None = (
            WriteHandle(write_connector, process=process, reader=self.read)
            if write_connector is not None
            else None
        )
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True
        self._read_connector.close()
        if self._write_connector is not None and self._write_connector is not self._read_connector:
            self._write_connector.close()

    def health(self) -> dict[str, Any]:
        """Return a structured health dictionary without raising on DB outage."""
        read_stats = self._read_connector.stats()
        write_stats = (
            self._write_connector.stats()
            if self._write_connector is not None and self._write_connector is not self._read_connector
            else None
        )
        total_used = read_stats["used"] + (write_stats["used"] if write_stats else 0)
        total_max = read_stats["max"] + (write_stats["max"] if write_stats else 0)

        info: SelfCheckInfo | None = getattr(self._read_connector, "self_check_info", None)
        if self._closed:
            return {
                "process": self.process,
                "mode": self.config.mode,
                "connected": False,
                "closed": True,
                "pg_major": info.server_version_num // 10000 if info else None,
                "server_version_num": info.server_version_num if info else None,
                "schema_version": info.schema_version if info else None,
                "compatible_from": info.compatible_from if info else None,
                "pool_used": total_used,
                "pool_max": total_max,
                "read_pool": read_stats,
                "write_pool": write_stats,
                "error": "store is closed",
            }

        try:
            with self._read_connector.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
                conn.rollback()
            info = getattr(self._read_connector, "self_check_info", None)
            return {
                "process": self.process,
                "mode": self.config.mode,
                "connected": True,
                "closed": False,
                "pg_major": info.server_version_num // 10000 if info else None,
                "server_version_num": info.server_version_num if info else None,
                "schema_version": info.schema_version if info else None,
                "compatible_from": info.compatible_from if info else None,
                "pool_used": total_used,
                "pool_max": total_max,
                "read_pool": read_stats,
                "write_pool": write_stats,
                "error": None,
            }
        except dm.DatastoreRefused:
            raise
        except Exception as exc:
            return {
                "process": self.process,
                "mode": self.config.mode,
                "connected": False,
                "closed": False,
                "pg_major": info.server_version_num // 10000 if info else None,
                "server_version_num": info.server_version_num if info else None,
                "schema_version": info.schema_version if info else None,
                "compatible_from": info.compatible_from if info else None,
                "pool_used": total_used,
                "pool_max": total_max,
                "read_pool": read_stats,
                "write_pool": write_stats,
                "error": str(exc),
                **_refusal_fields(exc),
            }


def _refusal_fields(exc: BaseException) -> dict[str, Any]:
    """What `Store.health()` adds when the database answered and refused, so its readers tell that apart from an
    outage: a restore that has not finished, a start-up role check that failed, or a schema this release cannot use.
    Nothing for any other error (the database did not answer). A full pool says that it is busy, and a lock or statement
    limit gives its code."""
    if isinstance(exc, StoreBusy) or database_ask.timed_out(getattr(exc, "reason", "")):
        return {"reason": exc.reason}
    if isinstance(exc, RestorePendingError):
        return {"reason": exc.reason, "restore_incomplete": True, "restore_step": exc.step or "unknown"}
    if isinstance(exc, RoleCheckError):
        return {"reason": exc.reason, "role_check_failed": exc.check or str(exc) or "unknown",
                "role_check_detail": str(exc)}
    if isinstance(exc, SchemaIncompatibleError):
        return {"reason": exc.reason, "schema_incompatible": {
            "actual": exc.actual, "required": exc.required, "compatible_from": exc.compatible_from}}
    return {}


_POOLED_ASK: dict[Any, Future] = {}  # connector -> the question last put to it; one not answered yet is shared
_POOLED_LOCK = threading.Lock()  # guards _POOLED_ASK


def ask_database(process: ProcessName) -> datetime | None:
    """One new connection with the read role of `process`, closed at once; StoreUnavailable when none is had. Returns
    the server's time, None when the connection was had and the time was not."""
    _check_before_connect()
    cfg = conninfo.require_config(process=process)
    role_key = PROCESS_ROLE_MAP[process][0]
    psycopg, _psycopg_pool = _import_psycopg()
    try:
        conn = psycopg.connect(conninfo.build_conninfo(cfg, role_key),
                               **conninfo.build_connect_kwargs(cfg, role_key))
    except Exception as exc:
        _let_go(exc)
        translated = translate_db_error(exc)
        if translated is not None:
            raise translated from exc
        raise StoreUnavailable(str(exc), reason="connect_failed") from exc
    database_ask.heard()
    try:
        return conn.execute("SELECT pg_catalog.statement_timestamp()").fetchone()[0]
    except Exception:  # noqa: BLE001 - the connection was had: that is the answer
        return None
    finally:
        conn.close()


def _asking(connector: Any, limit: float) -> Future:
    """The question running on `connector`, or a new one, on a thread of its own: a server that has stopped answering
    would hold the caller."""
    with _POOLED_LOCK:
        running = _POOLED_ASK.get(connector)
        if running is not None and not running.done():
            return running
        asked = _POOLED_ASK[connector] = Future()

    def run() -> None:
        try:
            asked.set_result(connector.ask(limit))
        except Exception:  # noqa: BLE001 - this pool gives no answer
            asked.set_result(None)

    threading.Thread(target=run, name="database-ask", daemon=True).start()
    return asked


def ask_pooled(stores: list[Store], limit: float) -> datetime | None:
    """The server's time from the first connection of `stores`' pools that answers within `limit` seconds, each pool
    asked at the same time; None when none does."""
    asked = [_asking(connector, limit) for store in stores
             for connector in {store._read_connector, store._write_connector} - {None}]
    with suppress(NoneInTime):
        for one in as_completed(asked, timeout=limit):
            if (now := one.result()) is not None:
                database_ask.heard()
                return now
    return None


def open_store(
    process: ProcessName = "service",
    *,
    config: DatabaseConfig | None = None,
    prepare_threshold: int | None | object = conninfo._UNSET,
    writer: bool = True,
) -> Store:
    """Open a Store for the given process with §7.7 start-up self-checks. `writer=False`: its read role only."""
    try:
        return _open_store(process, config, prepare_threshold, writer)
    except StoreUnavailable as exc:
        database_ask.missed(exc)
        raise


def _open_store(process: ProcessName, config: DatabaseConfig | None, prepare_threshold: int | None | object,
                writer: bool) -> Store:
    if process not in PROCESS_ROLE_MAP:
        raise ValueError(f"unknown process name: {process!r}")

    _check_before_connect()
    cfg = config if config is not None else conninfo.require_config(process=process)
    read_role_key, write_role_key = PROCESS_ROLE_MAP[process]
    read_spec, write_spec = POOL_SPECS[process]
    if not writer:
        write_role_key = None
    waits = _OpenWaits()

    if read_spec.pooled:
        read_conn: Any = _PooledConnector(
            cfg, read_role_key, read_spec, prepare_threshold=prepare_threshold
        )
        waits.open(read_conn, read_spec)
    else:
        read_conn = _OnDemandConnector(
            cfg, read_role_key, read_spec, prepare_threshold=prepare_threshold
        )

    write_conn: Any | None = None
    if write_role_key is not None and write_spec is not None:
        if write_role_key == read_role_key and not write_spec.pooled:
            write_conn = read_conn
        elif write_spec.pooled:
            write_conn = _PooledConnector(
                cfg, write_role_key, write_spec, prepare_threshold=prepare_threshold
            )
            try:
                waits.open(write_conn, write_spec)
            except BaseException:
                read_conn.close()
                raise
        else:
            write_conn = _OnDemandConnector(
                cfg, write_role_key, write_spec, prepare_threshold=prepare_threshold
            )

    return Store(
        process=process,
        config=cfg,
        read_connector=read_conn,
        write_connector=write_conn,
    )


__all__ = [
    "MIN_SERVER_VERSION_NUM",
    "DEFAULT_SCHEMA_REQUIRES",
    "PoolSpec",
    "POOL_SPECS",
    "SelfCheckInfo",
    "check_restore_pending_file",
    "run_self_check",
    "Store",
    "open_store",
]
