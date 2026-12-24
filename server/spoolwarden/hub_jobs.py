"""What the Hub does for the catalog job, which has no master key (ENTERPRISE_PG).

The daily catalog update's unit is open to the internet, so systemd does not give it the master
key. Two things of it need the key, and the Hub, which holds it, does them for it and for nothing else:

- open the stored GitHub token (and no other secret);
- record its `catalog.changed` events (pairing, which the command line's hand-over uses, needs the key).

The way in is a Unix socket in the Hub's runtime directory, 0600 and checked again by the caller's user id: only the
service account and root reach it. There is no token or pairing to steal, and no request can name another secret or
another kind of event. One request per connection, one line of JSON each way; the GitHub token travels nowhere else."""
from __future__ import annotations

import json
import logging
import os
import socket
import stat
import struct
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)  # the Hub's note of a request it could not serve; never holds the token

SOCKET = "/run/filament-kit/jobs.sock"      # in the Hub unit's RuntimeDirectory, gone when the Hub stops
TOKEN, EVENTS = "token", "events"           # the two requests there are
REQUEST_LIMIT = 256 * 1024                  # bytes of one request or reply
SERVER_TIMEOUT = 10                         # seconds the Hub waits for a caller's line
CLIENT_TIMEOUT = 30                         # seconds the job waits for the Hub's answer
START_WAIT = 30                             # seconds a run waits for a Hub that does not listen yet (at boot)
START_RETRY = 1.0                           # seconds between its tries
CALLERS_LIMIT = 8                           # requests served at once; a further caller is closed unanswered
ACCEPT_RETRY = 1.0                          # seconds the Hub waits after it could not take a caller
EVENTS_LIMIT = 100                          # events in one request
WHATS = ("updated", "rolled_back", "entry_added", "entry_removed")      # what a catalog event may say happened
FUTURE_SLACK = timedelta(minutes=5)         # how far ahead an event may be dated
ORIGINS = {"page": "command line (Hub page job)", "hub": "command line (scheduled)"}     # the origin the log shows


class Unreachable(Exception):
    """The Hub did not answer on its socket (stopped, restarting, hung)."""


class Unanswered(Unreachable):
    """The Hub got the request and did not answer in time: it may still do what was asked."""


# ---------- the job's side ----------

def ask(message: dict) -> dict:
    """Send one request to the Hub and return its reply. Unreachable when there is none."""
    if not hasattr(socket, "AF_UNIX"):
        raise Unreachable()
    sent = False        # whether the Hub has the whole request
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(CLIENT_TIMEOUT)
            s.connect(SOCKET)
            s.sendall(json.dumps(message).encode("utf-8") + b"\n")
            sent = True
            reply = json.loads(_line(s))
    except TimeoutError:
        raise (Unanswered() if sent else Unreachable()) from None
    except (OSError, ValueError):
        raise Unreachable() from None
    if not isinstance(reply, dict):
        raise Unreachable()
    return reply


def ask_once_up(message: dict) -> dict:
    """`ask`, tried again while no Hub listens: a run at boot can come before the Hub's socket."""
    until = time.monotonic() + START_WAIT
    while True:
        try:
            return ask(message)
        except Unanswered:
            raise
        except Unreachable:
            if time.monotonic() >= until:
                raise
            time.sleep(START_RETRY)


def _line(s: socket.socket) -> bytes:
    """One newline-terminated line of at most REQUEST_LIMIT bytes."""
    data = bytearray()
    while not data.endswith(b"\n"):
        chunk = s.recv(65536)
        if not chunk or len(data) + len(chunk) > REQUEST_LIMIT:
            raise ValueError("no whole line")
        data += chunk
    return bytes(data)


# ---------- the Hub's side ----------

def _give_token() -> dict:
    """The stored GitHub token, or why the Hub cannot give it (`why`: no_key, cannot_open, database)."""
    from . import library
    try:
        return {"ok": True, "token": library.stored_token()}
    except ValueError:              # stored, but it does not open here
        return {"ok": False, "why": "cannot_open" if library.key_here() else "no_key"}
    except Exception as exc:        # noqa: BLE001 - the caller is told; the text of the cause stays out of the reply
        log.warning("the catalog token could not be read for the update: %s", type(exc).__name__)
        return {"ok": False, "why": "database"}


def _has_controls(text: str) -> bool:
    """A control character or a line break, which no version or entry name holds."""
    return any(unicodedata.category(c) in ("Cc", "Zl", "Zp") for c in text)


def _record(items) -> dict:
    """Write the catalog events of a run; all or none, and nothing but `catalog.changed`."""
    from . import events
    if not isinstance(items, list) or not 0 < len(items) <= EVENTS_LIMIT:
        return {"ok": False, "why": "bad request"}
    batch = []          # the events as the store takes them
    try:
        for it in items:
            data = it["data"]
            if (it["kind"] != "catalog.changed" or data.get("what") not in WHATS or set(data) - {"what", "version", "entry"}
                    or any(not isinstance(v, str) or len(v) > 200 or _has_controls(v) for v in data.values())):
                return {"ok": False, "why": "only catalog events are taken"}
            at = datetime.fromisoformat(str(it["at"]).replace("Z", "+00:00"))
            if at > datetime.now(timezone.utc) + FUTURE_SLACK:
                return {"ok": False, "why": "an event is dated ahead"}
            origin = str((it.get("actor") or {}).get("type"))
            batch.append({"kind": "catalog.changed", "subject": {"type": "hub"}, "data": data, "now": at,
                          "actor": {"type": "service", "id": "catalog-update",
                                    "name": ORIGINS.get(origin, "command line")}})
        return {"ok": True, "ids": events.write_many(batch)}
    except (KeyError, TypeError, AttributeError):
        return {"ok": False, "why": "bad request"}
    except Exception as exc:        # noqa: BLE001 - said to the caller, who says the events were not recorded
        log.warning("catalog events were not recorded: %s", type(exc).__name__)
        return {"ok": False, "why": "the event store did not take them"}


def answer(request) -> dict:
    op = request.get("op") if isinstance(request, dict) else None
    if op == TOKEN:
        return _give_token()
    if op == EVENTS:
        return _record(request.get("events"))
    return {"ok": False, "why": "bad request"}


def _peer_allowed(conn: socket.socket) -> bool:
    """The caller runs as this account or as root."""
    _pid, uid, _gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    return uid in (0, os.geteuid())


class Server:
    """The Hub's listener: `start()` returns one, `stop()` ends it and removes the socket."""

    def __init__(self, sock: socket.socket, path: Path):
        self._sock, self._path = sock, path
        self._made = _identity(path)        # this Hub's own socket file: stop() removes no other
        self._callers = threading.BoundedSemaphore(CALLERS_LIMIT)
        self._stopping = threading.Event()      # set by stop(): the accept loop ends
        self._thread = threading.Thread(target=self._accept, name="hub-jobs", daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        failing = False     # said once, not on every retry
        while not self._stopping.is_set():
            try:
                conn, _ = self._sock.accept()
                if not self._callers.acquire(blocking=False):
                    conn.close()
                    continue
                self._start_serving(conn)
                failing = False
            except TimeoutError:
                continue
            except (OSError, RuntimeError) as exc:      # out of descriptors or threads: it passes
                if not failing:
                    log.warning("a catalog job's caller could not be taken: %s", type(exc).__name__)
                failing = True
                self._stopping.wait(ACCEPT_RETRY)

    def _start_serving(self, conn: socket.socket) -> None:
        try:
            threading.Thread(target=self._serve, args=(conn,), name="hub-job", daemon=True).start()
        except RuntimeError:
            conn.close()
            self._callers.release()
            raise

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            try:
                conn.settimeout(SERVER_TIMEOUT)
                if not _peer_allowed(conn):
                    return
                reply = answer(json.loads(_line(conn)))
                conn.sendall(json.dumps(reply).encode("utf-8") + b"\n")
            except (OSError, ValueError, RecursionError) as exc:       # the last: JSON nested too deep
                log.warning("a catalog job's request was not served: %s", type(exc).__name__)
            finally:
                self._callers.release()

    def stop(self) -> None:
        self._stopping.set()
        self._thread.join(timeout=5)
        self._sock.close()
        if self._made is not None and _identity(self._path) == self._made:
            self._path.unlink(missing_ok=True)


def _identity(path: Path) -> tuple[int, int] | None:
    """Which file is at `path` now; None when there is none."""
    try:
        found = os.lstat(path)
    except OSError:
        return None
    return (found.st_dev, found.st_ino) if stat.S_ISSOCK(found.st_mode) else None


def start() -> Server | None:
    """Listen for the catalog job; None where there is no runtime directory (not a systemd install) or it cannot be done."""
    path = Path(SOCKET)
    if not hasattr(socket, "SO_PEERCRED") or not path.parent.is_dir():
        return None
    sock = None
    try:
        path.unlink(missing_ok=True)        # what a killed Hub left
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(path))
        os.chmod(path, 0o600)
        sock.listen(8)
        sock.settimeout(0.5)                # the accept loop looks for stop()
    except OSError as exc:
        if sock is not None:
            sock.close()
        log.warning("the catalog update cannot ask this Hub for help: %s", type(exc).__name__)
        return None
    return Server(sock, path)
