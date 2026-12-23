"""Ending a dump or restore step only when it stands still (F60, D656): never for being long alone.

A step moves when its file grows, its rows pass or the server process working for it does something. A server on
this machine shows that in /proc; a load on another one is asked for on a second connection. After ``LIMIT_S``
seconds without any of these it is ended, or after ``UNASKED_LIMIT_S`` where the server cannot be asked."""
from __future__ import annotations

import contextlib
import logging
import os
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ..errors import StoreError

LIMIT_S = 300.0  # longest a dump or restore step may make no progress before it is ended
UNASKED_LIMIT_S = 1800.0  # the same for a load whose remote server cannot be asked whether it works
ACTIVE_ONLY_LOG_S = 1800.0  # a remote load that only says "active" this long gets one log line
_ASK_CONNECT_S = 10  # longest the second connection to a remote server may take to open
_CANCEL_WAIT_S = 10.0  # longest a cancelled statement may take to answer before its connection is cut
_DUMP_MARKS = (  # what the server says of the processes working for one pg_dump
    "SELECT a.pid, a.query_start, p.bytes_processed, p.tuples_processed FROM pg_catalog.pg_stat_activity a "
    "LEFT JOIN pg_catalog.pg_stat_progress_copy p ON p.pid = a.pid WHERE a.application_name = %s ORDER BY a.pid"
)
_LOAD_STATE = (  # whether a load's session works (not waiting for a lock or for the client), and how far its COPY is
    "SELECT a.state = 'active' AND coalesce(a.wait_event_type, '') NOT IN ('Lock', 'Client'), p.tuples_processed, "
    "p.bytes_processed FROM pg_catalog.pg_stat_activity a "
    "LEFT JOIN pg_catalog.pg_stat_progress_copy p ON p.pid = a.pid WHERE a.pid = %s"
)

log = logging.getLogger(__name__)  # this module's logger


class Stalled(StoreError):
    """A step that made no progress for the set time, and was ended."""


def _stalled_error(what: str, unasked: str = "") -> Stalled:
    said = f"{what} made no progress for {UNASKED_LIMIT_S if unasked else LIMIT_S:g} seconds and was ended"
    if unasked:
        said += f"; the server could not be asked whether its session was still working ({unasked})"
    return Stalled(said)


def _poll_s() -> float:
    return min(1.0, LIMIT_S / 10)


class _Clock:
    """How long one mark has stayed the same."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.mark: object = None  # the last thing seen
        self.since = time.monotonic()  # when it was first seen

    def stalled(self, mark: object, limit: float | None = None) -> bool:
        if mark != self.mark:
            self.mark, self.since = mark, time.monotonic()
        return time.monotonic() - self.since >= (LIMIT_S if limit is None else limit)


def file_size(path: Path) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return -1


def cut(conn: Any) -> None:
    """Shut the connection's socket, so a call waiting on a server that answers nothing returns."""
    with contextlib.suppress(Exception):
        sock = socket.socket(fileno=conn.fileno())
        try:
            sock.shutdown(socket.SHUT_RDWR)
        finally:
            sock.detach()      # the descriptor stays libpq's to close


def run_watched(cmd: list[str], *, marks: Callable[[], object], what: str,
                env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run ``cmd`` to its end, however long, while ``marks()`` keeps changing; return its code and error text."""
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
        clock = _Clock()
        try:
            while True:
                try:
                    code = proc.wait(timeout=_poll_s())
                    break
                except subprocess.TimeoutExpired:
                    if clock.stalled(marks()):
                        raise _stalled_error(what) from None
        finally:
            if proc.poll() is None:
                proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=30)
        err.seek(0)
        text = err.read().decode("utf-8", "replace").strip()
    if code < 0:
        text = f"it was killed (signal {-code}) before it finished. {text}".strip()
    return code, text


class ServerMarks:
    """Reads, on a thread of its own, what the server says of the sessions named ``app_name``. The thread owns
    ``conn`` until ``close``; a server process that answers nothing therefore never holds the caller."""

    def __init__(self, conn: Any, app_name: str) -> None:
        self.value: object = None  # the latest answer
        self._conn = conn  # the connection asked
        self._app = app_name  # the watched sessions' application_name
        self._local = _local(conn)  # the server's processes can be read in /proc
        self._stop = threading.Event()  # set by close
        self._thread = threading.Thread(target=self._run, daemon=True)  # the reader
        self._thread.start()

    def _run(self) -> None:
        with contextlib.suppress(Exception):     # no answer: the step's file alone says whether it moves
            while True:
                with self._conn.cursor() as cur:
                    cur.execute("SELECT pg_catalog.pg_stat_clear_snapshot()")
                    cur.execute(_DUMP_MARKS, (self._app,))
                    rows = tuple(cur.fetchall())
                # a statement that passes no row and no byte (a scan of dead rows) still shows as the process's work
                self.value = (rows, tuple(_server_work(row[0]) for row in rows) if self._local else ())
                if self._stop.wait(_poll_s()):
                    return

    def close(self) -> None:
        self._stop.set()
        self._thread.join(_CANCEL_WAIT_S)
        if self._thread.is_alive():
            cut(self._conn)
            self._thread.join(_CANCEL_WAIT_S)


def _ask_connection(conn: Any) -> Any:
    """A second connection to the server of ``conn``, as the same role."""
    return type(conn).connect(conn.info.dsn, password=conn.info.password or None, autocommit=True,
                              connect_timeout=_ASK_CONNECT_S)


class LoadAsker:
    """Asks a remote server, on a second connection and a thread of its own, whether the session loading on ``conn``
    works. A server that stops answering adds nothing to ``worked``."""

    def __init__(self, conn: Any) -> None:
        self.worked = 0  # answers so far that found the session working or its COPY further on
        self.unasked = ""  # why the server cannot be asked; "" while it can
        self.gone = False  # the server showed the session before and has none now
        self.copied: object = None  # how far the COPY was at the last answer
        self._conn = conn  # the connection that loads
        self._asking: Any = None  # the second connection, once open
        self._stop = threading.Event()  # set by close
        self._thread = threading.Thread(target=self._run, daemon=True)  # the asker
        self._thread.start()

    def _run(self) -> None:
        try:
            pid = self._conn.info.backend_pid
            self._asking = _ask_connection(self._conn)
            seen = False  # the server has shown the session: no row then means it is gone
            while not self._stop.is_set():
                with self._asking.cursor() as cur:
                    cur.execute(_LOAD_STATE, (pid,))
                    row = cur.fetchone()
                if row is None and seen:      # never seen: behind a pooler the process id is not the server's
                    self.gone = True
                    return
                if row is None or row[0] is None:
                    self.unasked = "it does not show the session to this role"
                    return
                seen = True
                if row[0] or row[1:] != self.copied:
                    self.worked += 1
                self.copied = row[1:]
                self._stop.wait(_poll_s())
        except Exception as exc:  # noqa: BLE001 - the longer limit then applies, and its message says why
            self.unasked = type(exc).__name__
        finally:
            if self._asking is not None:
                with contextlib.suppress(Exception):
                    self._asking.close()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(_CANCEL_WAIT_S)
        if self._thread.is_alive() and self._asking is not None:
            cut(self._asking)
            self._thread.join(_CANCEL_WAIT_S)


def ask_once(conn: Any) -> None:
    """One short question on ``conn``, so a connection that is lost shows as broken; cut when no answer comes."""
    def ask() -> None:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute("SELECT 1")

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    thread.join(_CANCEL_WAIT_S)
    if thread.is_alive():
        cut(conn)
        thread.join(_CANCEL_WAIT_S)


def end_sessions(conn: Any, app_name: str) -> None:
    """End the server processes a killed client left (one waiting on a lock would otherwise stay)."""
    with contextlib.suppress(Exception):
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_catalog.pg_terminate_backend(pid, 5000) FROM pg_catalog.pg_stat_activity "
                "WHERE application_name = %s",
                (app_name,),
            )
        conn.rollback()


def _server_work(pid: int) -> object:
    """The CPU time and disk traffic of the server process ``pid``; None when it is not on this machine."""
    proc = Path("/proc") / str(pid)
    try:
        if (proc / "comm").read_text().strip() != "postgres":
            return None
        fields = (proc / "stat").read_text().rpartition(")")[2].split()
        work: tuple[str, ...] = (fields[11], fields[12])      # utime, stime
    except (OSError, IndexError):
        return None
    with contextlib.suppress(OSError):      # readable by root and the process's own account only
        work += tuple((proc / "io").read_text().split())
    return work


def _local(conn: Any) -> bool:
    """Whether the server process behind ``conn`` can be read in /proc on this machine."""
    host = str(conn.info.host)
    on_this_machine = host.startswith("/") or host in ("localhost", "127.0.0.1", "::1")
    return on_this_machine and _server_work(conn.info.backend_pid) is not None


@contextlib.contextmanager
def watched_load(conn: Any, passed: Callable[[], int], what: str) -> Iterator[None]:
    """Cancel the statement on ``conn``, then cut the connection, once neither ``passed()`` nor the server process
    behind it has moved for the set time (``UNASKED_LIMIT_S`` where a remote server cannot be asked). Where a remote
    server has lost the session and ``conn`` has not heard of it, the connection is cut."""
    stop, fired = threading.Event(), threading.Event()
    pid = conn.info.backend_pid
    asker = None if _local(conn) else LoadAsker(conn)
    unasked: list[str] = []  # why the server could not be asked, when the load was ended on that limit
    lost = threading.Event()  # the load was ended because the server no longer has its session

    def watch() -> None:
        clock = _Clock()
        signs = _Clock()  # how long "active" alone has counted
        said = False  # that has been logged
        while not stop.wait(_poll_s()):
            if asker is not None and asker.gone:
                if not stop.wait(_CANCEL_WAIT_S):     # unless the load's own connection hears of it by itself
                    lost.set()
                    fired.set()
                    cut(conn)
                return
            if asker is not None and not asker.unasked:
                if signs.stalled((passed(), asker.copied), ACTIVE_ONLY_LOG_S) and not said:
                    said = True
                    log.warning("%s: for %g seconds the only sign of work has been that the server calls its "
                                "session active", what, ACTIVE_ONLY_LOG_S)
            why = "" if asker is None else asker.unasked
            work = _server_work(pid) if asker is None else asker.worked
            if clock.stalled((passed(), work), UNASKED_LIMIT_S if why else None):
                unasked.append(why)
                fired.set()
                with contextlib.suppress(Exception):
                    getattr(conn, "cancel_safe", conn.cancel)()
                if not stop.wait(_CANCEL_WAIT_S):
                    cut(conn)
                return

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield
    except BaseException as exc:
        if lost.is_set():
            raise Stalled(f"{what} was ended: the server no longer has its session") from exc
        if fired.is_set():
            raise _stalled_error(what, unasked[0]) from exc
        raise
    finally:
        stop.set()
        thread.join(2 * _CANCEL_WAIT_S)
        if asker is not None:
            asker.close()


def watched_lines(proc: subprocess.Popen, what: str, read: list | None = None) -> Iterator[bytes]:
    """The lines of ``proc``'s output; ``proc`` is killed when the next one does not come in the set time. The time
    the caller takes over a line does not count. ``read``, ``[0, False]``, is filled with the lines read so far."""
    stop, fired = threading.Event(), threading.Event()
    read = [0, False] if read is None else read  # lines read, and whether the next one is awaited

    def watch() -> None:
        clock = _Clock()
        while not stop.wait(_poll_s()):
            if not read[1]:
                clock.reset()
            elif clock.stalled(read[0]):
                fired.set()
                proc.kill()
                return

    threading.Thread(target=watch, daemon=True).start()
    try:
        assert proc.stdout is not None
        lines = iter(proc.stdout)
        while True:
            read[1] = True
            line = next(lines, None)
            read[1] = False
            if line is None:
                break
            read[0] += 1
            yield line
    finally:
        stop.set()
    if fired.is_set():
        raise _stalled_error(what)
