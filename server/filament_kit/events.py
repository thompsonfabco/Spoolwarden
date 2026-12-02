"""The event store (the design, Hub page): one place where the Hub writes what happens.

Layout under `<state>/events/`:
  <yyyy-mm>.xml    one file per month, one <event> per event, APPENDED without rewriting the file. The root element
                   is never closed on disk; a reader adds the closing tag and drops a torn last element (a crash in
                   the middle of an append), and the next append cuts the torn tail off before it writes.
  conditions.xml   the conditions raised now (the event that raised each one), rewritten atomically
  next-id          the counter: the id the next event gets. It is raised before the event is appended, so a crash
                   can lose an id but never reuse one
  .lock            the lock file two processes (the Hub service and the command line) take around a write
  chain-head.xml   the id and hash of the newest security event (event_kinds.is_security): each one is hash-chained
                   when written (its `prev-hash` and `hash`), so an edit or a deletion breaks the chain
  <name>.xml       a note a reader of the store keeps beside it (siem-cursor.xml: what the SIEM has been sent)

Owner and mode: whoever writes first (the Hub, or root: the command line, the installer), every directory and
file the store creates or touches belongs to the owner of the state folder, files 0644 and the events directory with
the state folder's mode bits (never more than 0750), so the Hub service can always write and the web unit can read. As
root the store chowns (guarded: only when the owner differs); nothing is ever followed through a symbolic link (O_NOFOLLOW,
new files with O_EXCL; a link at events/, a month file, conditions.xml or next-id is refused with an error). On POSIX
each call opens events/ ONCE by descriptor from the trusted state folder (safe_fs: no link on the way, owner checked),
and every open, rename, unlink, fchmod and fchown is relative to that descriptor, so the service user swapping events/
for a link between a check and a use sends root nowhere (F-062). The same logic as
storage.py's `_write`, kept local here so the two can be unified at the merge. No JSON is stored.
Texts are not stored and not built here (EA3): an event is its kind, its subject and actor and named values (all
text, as stored). The catalogue of kinds and value names is event_kinds.py.
"""
from __future__ import annotations

import contextlib
import copy
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, demo, event_kinds, nofollow, safe_fs

log = logging.getLogger("filament_kit.events")

try:
    import fcntl
except ImportError:                    # Windows
    fcntl = None
    import msvcrt

VERSION = "1"
KEEP_DAYS, KEEP_MIN, KEEP_MAX = 400, 30, 3650
WAIT_MAX = 55
POLL = 0.25                            # seconds between looks at next-id while a request waits
LIMIT_DEFAULT, LIMIT_MAX = 100, 1000
READ_ROWS_MAX = 1000                   # the rows one filtered read, or one undo check, reads from PostgreSQL
_MONTH = re.compile(r"^(\d{4})-(\d{2})\.xml$")
_EVENT = re.compile(r"<event\b.*?</event>", re.S)
_BAD_CHARS = re.compile("[^\u0009\u000a\u000d -퟿-�\U00010000-\U0010ffff]")
_END = b"</event>\n"
FILE_MODE = 0o644
CHAIN_FILE = "chain-head.xml"
ZERO_HASH = "0" * 64
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_NOTE = re.compile(r"^[a-z][a-z-]{0,40}\.xml$")
RETRY_REPLACE = os.name == "nt"        # Windows refuses a rename over a file another process has open (a reader)
REPLACE_TRIES, REPLACE_PAUSE = 40, 0.025


_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
_READ = os.O_RDONLY | _FLAGS
_OPEN = os.O_RDWR | _FLAGS
_NEW = os.O_RDWR | os.O_CREAT | os.O_EXCL | _FLAGS


class EventError(ValueError):
    """The call is not valid: an unknown kind, a value the kind does not have, a bad subject or actor."""


def _text(v) -> str:
    return _BAD_CHARS.sub(" ", str(v))               # XML 1.0 cannot hold a control character; one would make the
                                                      # month unreadable for good


def _is_root() -> bool:
    return getattr(os, "geteuid", lambda: -1)() == 0


def _state_owner(d) -> tuple[int, int]:
    """The user and group of the state folder (as the store's _Dir saw it through a descriptor: the folder above
    events/, or the folder itself when it is the state folder): whose the store's files must be."""
    return d.owner.st_uid, d.owner.st_gid


def _is_state_root(path: Path) -> bool:
    return Path(os.path.abspath(path)) == Path(os.path.abspath(config.paths().state))


def _tmp_name(f: Path) -> Path:
    return f.with_name(f"{f.name}.{secrets.token_hex(6)}.tmp")


def _refuse_link(path: Path) -> None:
    if safe_fs.is_link(path):
        raise EventError(f"{path.name} is a symbolic link, so the Hub does not use it. Remove the link.")


def _open(path: Path, flags: int, mode: int = FILE_MODE) -> int:
    """A file of the web unit's own (outbox, push) or the Windows store, opened through safe_fs (O_NOFOLLOW; as root
    through its folder's descriptor)."""
    try:
        return safe_fs.open_path(path, flags, mode)
    except safe_fs.Refused as e:
        raise _store_error(Path(path).name, e) from None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise EventError(f"{path.name} is a symbolic link, so the Hub does not use it. Remove the link.") from None
        raise


def _read_bytes(path: Path) -> bytes:
    """The file's bytes, never through a link (a link raises EventError); OSError as the file system says."""
    with os.fdopen(_open(path, _READ), "rb") as fh:
        return fh.read()


def _sync_dir(path: Path) -> None:
    """fsync the directory, so a new name or a rename survives a power loss (POSIX only)."""
    safe_fs.fsync_dir(path)


def _replace(tmp: Path, f: Path) -> None:
    """os.replace; on Windows a short bounded retry while a reader has `f` open, then a clear error."""
    tries = REPLACE_TRIES if RETRY_REPLACE else 1
    for i in range(tries):
        try:
            safe_fs.rename(tmp, f)
            return
        except PermissionError as e:
            if i == tries - 1:
                if not RETRY_REPLACE:
                    raise
                raise EventError(f"{f.name} could not be replaced: another program keeps it open ({e}).") from None
            time.sleep(REPLACE_PAUSE)


_cache: dict[str, tuple[tuple, list[dict]]] = {}       # month file -> (its size and time, its events)


def _iso(t) -> str | None:
    """A time as the stored text (UTC, to the second): from a datetime or an ISO text, None for none."""
    from . import iso_time
    if t is None or t == "":
        return None
    if isinstance(t, str):
        parsed = iso_time.parse_utc(t)
        if parsed is None:
            raise EventError(f"{t!r} is not a time. Use the form 2026-11-17T04:12:09Z.") from None
        t = parsed
    return _utc(t).strftime("%Y-%m-%dT%H:%M:%SZ")


def _since_dt(t) -> datetime | None:
    """A time as a UTC datetime (preserving subseconds): from a datetime or an ISO text, None for none."""
    from . import iso_time
    if t is None or t == "":
        return None
    if isinstance(t, str):
        parsed = iso_time.parse_utc(t)
        if parsed is None:
            raise EventError(f"{t!r} is not a time. Use the form 2026-11-17T04:12:09Z.") from None
        return parsed
    return _utc(t)


def _month_end(path: Path) -> datetime:
    """The first moment after the month a month file is named for."""
    y, m = (int(g) for g in _MONTH.match(path.name).groups())
    return datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)


def _utc(now: datetime | None) -> datetime:
    from . import iso_time
    return iso_time.utc_now(now)


# ---------------------------------------------------------------- the hash chain

def _same_text(v):
    """A stored text as a reader gets it back: an XML parser turns a CR (and CR LF) in element text into LF."""
    return v.replace("\r\n", "\n").replace("\r", "\n") if isinstance(v, str) else v


V2_PAYLOAD_PREFIX = "sw-event-v2|"     # audit.payload_v2 (0004_api_audit.sql)


def chain_payload(ev: dict) -> str:
    """What an event's `entry_hash` covers: every stored field but the hashes, as canonical JSON (hashed, never
    stored). An export carries this text, so anyone can recompute the chain. An event the Enterprise database
    chained (`chain_version` 2) is covered by `audit.payload_v2` instead, so its payload is that text (storage design
    revision 5, 8.4 event append: the Python mirror carried for exports and verification)."""
    if ev.get("chain_version") == 2:
        from .enterprise import siem
        return siem.payload_v2(ev).decode("utf-8")
    body = {"id": int(ev["id"]), "at": ev["at"], "kind": ev["kind"], "severity": ev["severity"],
            "subject": {f: _same_text((ev.get("subject") or {}).get(f, "")) for f in ("type", "id", "name")},
            "actor": {f: _same_text((ev.get("actor") or {}).get(f, "")) for f in ("type", "id", "name")},
            "data": {k: _same_text(v) for k, v in (ev.get("data") or {}).items()},
            "condition": ev.get("condition") or None}
    if ev.get("undo_of") is not None:
        body["undo_of"] = int(ev["undo_of"])
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def chain_hash(prev_hash: str, payload: str) -> str:
    """The `entry_hash` of an event from its `prev_hash` and `chain_payload`. A database payload (its text starts with
    `sw-event-v2|`; a file payload is JSON) is hashed as PostgreSQL does: sha256(prev_hash bytes || payload)."""
    if payload.startswith(V2_PAYLOAD_PREFIX):
        return hashlib.sha256(bytes.fromhex(prev_hash) + payload.encode("utf-8")).hexdigest()
    return hashlib.sha256((prev_hash + payload).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- elements

def _same(ev: dict) -> tuple:
    """What makes two events the one event (not its id): a hand-over sent twice is stored once."""
    return (ev["at"], ev["kind"], ev["severity"], tuple(ev["subject"].values()), tuple(ev["actor"].values()),
            tuple(sorted(ev["data"].items())))


def _party(p, types: tuple[str, ...], what: str) -> dict:
    if isinstance(p, str):
        p = {"type": p}
    if not isinstance(p, dict) or p.get("type") not in types:
        raise EventError(f"The {what} type must be one of {', '.join(types)}.")
    return {"type": p["type"], "id": _text(p.get("id") or ""), "name": _text(p.get("name") or "")}


def _element(ev: dict) -> ET.Element:
    a = {"id": str(ev["id"]), "at": ev["at"], "kind": ev["kind"], "severity": ev["severity"],
         "actor": ev["actor"]["type"], "subject": ev["subject"]["type"]}
    for tag, party in (("actor", ev["actor"]), ("subject", ev["subject"])):
        for f in ("id", "name"):
            if party[f]:
                a[f"{tag}-{f}"] = party[f]
    if ev["condition"]:
        a["condition"], a["state"] = ev["condition"]["key"], ev["condition"]["state"]
    if ev.get("undo_of") is not None:
        a["undo-of"] = str(ev["undo_of"])
    if ev.get("entry_hash"):
        a["prev-hash"], a["hash"] = ev.get("prev_hash") or ZERO_HASH, ev["entry_hash"]
    el = ET.Element("event", a)
    for name, value in ev["data"].items():
        ET.SubElement(el, "v", {"name": name}).text = value
    return el


def _dump(el: ET.Element) -> bytes:
    return ET.tostring(el, encoding="utf-8", short_empty_elements=False)


def _event(el: ET.Element) -> dict | None:
    try:
        cond = el.get("condition")
        ev = {"id": int(el.get("id")), "at": el.get("at", ""), "kind": el.get("kind", ""),
              "severity": el.get("severity", "info"),
              "subject": {"type": el.get("subject", ""), "id": el.get("subject-id", ""),
                          "name": el.get("subject-name", "")},
              "actor": {"type": el.get("actor", ""), "id": el.get("actor-id", ""), "name": el.get("actor-name", "")},
              "data": {v.get("name", ""): v.text or "" for v in el.findall("v")},
              "condition": {"key": cond, "state": el.get("state", "")} if cond else None}
        undo_of = el.get("undo-of")
        if undo_of is not None and undo_of != "":
            ev["undo_of"] = int(undo_of)
        if el.get("hash"):
            ev["prev_hash"], ev["entry_hash"] = el.get("prev-hash", ""), el.get("hash", "")
        return ev
    except (TypeError, ValueError):
        return None


def _parse(raw: bytes) -> list[dict]:
    """The events of a month file's bytes: the whole file when it parses (closing tag added), else every complete
    <event> element on its own, so a torn last element (or one damaged in the middle) costs only itself."""
    text = raw.decode("utf-8", errors="replace")
    out: list[dict] = []
    try:
        root = ET.fromstring(text.rstrip() + ("" if text.rstrip().endswith("</events>") else "\n</events>"))
        elements = list(root.iter("event"))
    except ET.ParseError:
        elements = []
        for m in _EVENT.finditer(text):
            try:
                elements.append(ET.fromstring(m.group(0)))
            except ET.ParseError:
                continue
    for el in elements:
        ev = _event(el)
        if ev:
            out.append(ev)
    return out


def _read_file(d: "_Dir", name: str) -> list[dict]:
    """The events of a month file, parsed again only when its size or time changed (a month is read often, and
    only the newest one changes)."""
    key = str(d.path / name)
    try:
        st = d.lstat_name(name)
        if st is None:
            raise FileNotFoundError(name)
        sig = (st.st_size, st.st_mtime_ns, st.st_ino)
        hit = _cache.get(key)
        if hit and hit[0] == sig:
            return hit[1]
        evs = _parse(d.read_name(name))
        _cache[key] = (sig, evs)
        return evs
    except (OSError, EventError):
        _cache.pop(key, None)
        return []


# ---------------------------------------------------------------- the store's folder, by descriptor (F-062)

def _anchored() -> bool:
    """True where the store works through a folder descriptor (POSIX with dir_fd); Windows keeps its paths."""
    return safe_fs.supported()


def _store_error(name: str, e: OSError) -> EventError:
    """The EventError for a name safe_fs refused (a link, a hard link, not a regular file, another user's folder)."""
    if e.errno == errno.EMLINK:
        return EventError(f"{name} has another name (a hard link), so the Hub does not use it. Remove the extra link.")
    if e.errno == errno.EPERM:
        return EventError(f"{name} belongs to another user, so the Hub does not use it.")
    if e.errno in (errno.EINVAL, errno.ENOTDIR):
        return EventError(f"{name} is not what the Hub keeps there (a regular file or a folder), so the Hub does not "
                          f"use it. Remove it.")
    return EventError(f"{name} is a symbolic link, so the Hub does not use it. Remove the link.")


class _Dir:
    """The store's folder, opened ONCE: on POSIX a read descriptor reached from the trusted root without following a
    link (safe_fs), its owner checked, and every open, rename, unlink, fchmod and fchown below it goes relative to that
    descriptor, so a folder swapped for a link after the check leads nowhere (F-062). `parent` is the stat of the
    folder above it (the state folder), taken through its descriptor: whose owner the store's files get. On Windows
    the path, with links refused by name, as before."""

    def __init__(self, root: Path, create: bool = False):
        self.path = Path(root)
        self.fd: int | None = None
        self.parent: os.stat_result | None = None
        self.owner: os.stat_result | None = None
        if not _anchored():
            _refuse_link(self.path)
            if create:
                safe_fs.makedirs(self.path)
                _refuse_link(self.path)
            self.parent = safe_fs.lstat(self.path.parent)
            self.owner = safe_fs.lstat(self.path) if _is_state_root(self.path) else self.parent
            return
        name = self.path.name
        made = False
        try:
            pfd = safe_fs.open_dir_of(self.path.parent, create=create)
        except safe_fs.Refused as e:
            raise _store_error(self.path.parent.name, e) from None
        try:
            self.parent = os.fstat(pfd)
            if create:
                made = safe_fs.mkdir_at(pfd, name, 0o700)     # its mode is set after, through its descriptor
            seen = nofollow.lstat_at(name, pfd)
            if seen is None:
                raise FileNotFoundError(errno.ENOENT, "No such folder", str(self.path))
            if not stat.S_ISDIR(seen.st_mode):
                raise _store_error(name, OSError(errno.ELOOP if stat.S_ISLNK(seen.st_mode) else errno.ENOTDIR, ""))
            sfd = safe_fs.open_dir_at(pfd, name, seen, self.path)
            try:
                self.fd = safe_fs.reopen_dir(sfd, self.path)
            finally:
                os.close(sfd)
        except safe_fs.Refused as e:
            raise _store_error(name, e) from None
        finally:
            os.close(pfd)
        own = os.fstat(self.fd)
        if own.st_uid not in safe_fs.split(self.path)[2]:
            self.close()
            raise _store_error(name, OSError(errno.EPERM, ""))
        # the files' owner: the state folder's. That is the folder itself when it IS the state folder (alerts.xml and
        # the alert-test marker are written directly in it), else the folder above (events/ in the state folder)
        self.owner = own if _is_state_root(self.path) else self.parent
        if not made and not _is_state_root(self.path) and own.st_uid != self.parent.st_uid:
            # a folder of another owner renamed in at this name (root's own, say) is never handed to the state owner
            self.close()
            raise _store_error(name, OSError(errno.EPERM, ""))

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self) -> "_Dir":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def own_stat(self) -> os.stat_result:
        return os.fstat(self.fd) if self.fd is not None else safe_fs.lstat(self.path)

    def set_mode(self, mode: int) -> None:
        if self.fd is not None:
            os.fchmod(self.fd, mode)
        else:
            safe_fs.chmod(self.path, mode)

    def set_owner(self, uid: int, gid: int) -> None:
        if self.fd is not None:
            os.fchown(self.fd, uid, gid)
        else:
            safe_fs.chown(self.path, uid, gid)

    def open_name(self, name: str, flags: int, mode: int = FILE_MODE) -> int:
        """A descriptor of the regular file `name` here (never a link, a FIFO, a device or a hard-linked file)."""
        if self.fd is None:
            return _open(self.path / name, flags, mode)
        try:
            return safe_fs.open_file(self.fd, name, flags, mode, where=self.path / name)
        except safe_fs.Refused as e:
            raise _store_error(name, e) from None

    def read_name(self, name: str) -> bytes:
        with os.fdopen(self.open_name(name, _READ), "rb") as fh:
            return fh.read()

    def lstat_name(self, name: str) -> os.stat_result | None:
        if self.fd is None:
            return safe_fs.lstat(self.path / name)
        return nofollow.lstat_at(name, self.fd)

    def has(self, name: str) -> bool:
        return self.lstat_name(name) is not None

    def refuse_link(self, name: str) -> None:
        st = self.lstat_name(name)
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise _store_error(name, OSError(errno.ELOOP, ""))

    def names(self) -> list[str]:
        try:
            return safe_fs.listdir_fd(self.fd) if self.fd is not None else safe_fs.listdir(self.path)
        except OSError:
            return []

    def rename_name(self, src: str, dst: str) -> None:
        """Rename `src` to `dst` here, never over a link or a hard-linked file; on Windows a short bounded retry while
        a reader has `dst` open."""
        if self.fd is None:
            _replace(self.path / src, self.path / dst)
            return
        tries = REPLACE_TRIES if RETRY_REPLACE else 1
        for i in range(tries):
            try:
                safe_fs.replace(self.fd, src, dst, where=self.path / dst)
                return
            except safe_fs.Refused as e:
                raise _store_error(dst, e) from None
            except PermissionError as e:
                if i == tries - 1:
                    if not RETRY_REPLACE:
                        raise
                    raise EventError(f"{dst} could not be replaced: another program keeps it open ({e}).") from None
                time.sleep(REPLACE_PAUSE)

    def unlink_name(self, name: str) -> None:
        if self.fd is not None:
            safe_fs.unlink_at(self.fd, name)
        else:
            safe_fs.unlink(self.path / name, missing_ok=True)

    def sync(self) -> None:
        """fsync the folder, so a new name or a rename survives a power loss (POSIX only)."""
        if self.fd is not None:
            os.fsync(self.fd)
        else:
            _sync_dir(self.path)


# ---------------------------------------------------------------- locking

class _FileLock:
    """An exclusive lock on events/.lock: flock where there is one, msvcrt byte lock on Windows. `d`: the store's
    folder the lock file is opened through (by name when None: the web unit's own files)."""

    def __init__(self, path: Path, needed: bool, give=None, d: _Dir | None = None):
        self.path, self.needed, self.give, self.fd, self.d = path, needed, give, None, d

    def _open(self, flags: int) -> int:
        return self.d.open_name(self.path.name, flags) if self.d is not None else _open(self.path, flags)

    def __enter__(self):
        try:
            try:
                self.fd = self._open(_OPEN)
            except FileNotFoundError:
                try:
                    self.fd = self._open(_NEW)
                except FileExistsError:          # another process made it a moment ago
                    self.fd = self._open(_OPEN)
        except PermissionError:
            if self.needed:                      # a reader that cannot open the lock file reads without it
                raise
            return self
        if os.fstat(self.fd).st_nlink > 1:       # a hard link planted at .lock: never chmod, chown or lock it
            os.close(self.fd)
            self.fd = None
            raise EventError(f"{self.path.name} has another name (a hard link), so the Hub does not use it. "
                             f"Remove the extra link.")
        if self.give:
            self.give(self.fd)
        if fcntl:
            safe_fs.flock(self.fd, fcntl.LOCK_EX, self.path)     # root gives up after a bound, loudly (F-077, E9)
        else:
            while True:
                try:
                    os.lseek(self.fd, 0, os.SEEK_SET)
                    msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.01)
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            if not fcntl:
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            os.close(self.fd)                    # closing drops the flock
            self.fd = None


_shared: dict[str, tuple[threading.Lock, threading.Condition]] = {}
_shared_guard = threading.Lock()


def _shared_for(root: Path) -> tuple[threading.Lock, threading.Condition]:
    with _shared_guard:
        return _shared.setdefault(str(root), (threading.Lock(), threading.Condition()))


# ---------------------------------------------------------------- the store

DIR_MODE_MAX = 0o750                   # the events folder: the state folder's mode bits, never more (F-062)


class EventStore:
    """The store under `root` (default: `<state>/events`, found at each call so a changed state folder is followed).
    Each call opens the folder once (_Dir) and does everything through that descriptor."""

    def __init__(self, root: Path | str | None = None):
        self._root = Path(root) if root is not None else None

    @property
    def root(self) -> Path:
        return self._root if self._root is not None else demo.where(config.paths().state / "events", "events")

    # ---- the folder
    @contextlib.contextmanager
    def _reader(self):
        """The folder to read through (a _Dir), None when there is no store yet; a link at events/ or a folder of
        another user raises EventError."""
        try:
            d = _Dir(self.root)
        except FileNotFoundError:
            yield None
            return
        with d:
            yield d

    def _guard(self) -> None:
        with self._reader():
            pass

    def _ensure_root(self) -> _Dir:
        """events/ exists, is no link, has the state folder's mode bits (at most DIR_MODE_MAX) and, as root, its
        owner: set through the folder's descriptor, which is returned (the caller closes it)."""
        d = _Dir(self.root, create=True)
        try:
            st = d.own_stat()
            want = stat.S_IMODE(d.parent.st_mode) & DIR_MODE_MAX
            if stat.S_IMODE(st.st_mode) != want:
                d.set_mode(want)
            if _is_root():
                uid, gid = _state_owner(d)
                if (st.st_uid, st.st_gid) != (uid, gid):
                    d.set_owner(uid, gid)
        except BaseException:
            d.close()
            raise
        return d

    # ---- files
    @staticmethod
    def _months(d: _Dir | None) -> list[str]:
        return [] if d is None else sorted(n for n in d.names() if _MONTH.match(n))

    def _give(self, fd: int, d: _Dir) -> None:
        """Mode 0644 and, as root, the state folder's owner (only when it differs), on a file this process opened."""
        st = os.fstat(fd)
        if st.st_nlink > 1:
            raise EventError("A file of the event store has another name (a hard link), so the Hub does not use it. "
                             "Remove the extra link.")
        if hasattr(os, "fchmod") and stat.S_IMODE(st.st_mode) != FILE_MODE:
            os.fchmod(fd, FILE_MODE)
        if _is_root():
            uid, gid = _state_owner(d)
            if (st.st_uid, st.st_gid) != (uid, gid):
                os.fchown(fd, uid, gid)

    def _counter(self, d: _Dir | None) -> int:
        """The id the next event gets: one above the highest of every source: the counter file, the highest
        id in the month files, the high-water mark (prune and restore record it) and the ids in conditions.xml."""
        n = 0
        if d is not None:
            try:
                n = int(d.read_name("next-id").decode("ascii").strip()) - 1
            except (OSError, ValueError, EventError):
                n = 0
        top = max(n, self._high_water(d), *(e["id"] for e in self._load_conditions(d).values()), 0)
        if self._root is None and demo.is_on():           # the demo's ids start above the real log's: no cursor skips
            real = EventStore(config.paths().state / "events")
            try:
                with real._reader() as rd:
                    top = max(top, real._counter(rd) - 1)
            except (OSError, EventError):
                pass
        for name in self._months(d):                      # by id, not by name: the clock may have stepped back
            top = max([top] + [e["id"] for e in _read_file(d, name)])
        return top + 1

    @staticmethod
    def _high_water(d: _Dir | None) -> int:
        """The highest id ever given, recorded by prune before it deletes a month (so ids are never reused)."""
        if d is None:
            return 0
        try:
            return int(d.read_name("high-water").decode("ascii").strip())
        except (OSError, ValueError, EventError):
            return 0

    def _put_counter(self, d: _Dir, n: int) -> None:
        self._atomic(self.root / "next-id", f"{n}\n".encode("ascii"), d)

    def _atomic(self, f: Path, data: bytes, d: _Dir | None = None) -> None:
        """Write `f` through a new file only this process made (O_EXCL | O_NOFOLLOW), then rename it over `f`, both in
        the folder `d` (by its descriptor; when None, `f`'s own folder opened from its trusted root: alerts.xml). A
        link at `f` is refused; a name planted for the temporary file is skipped."""
        f = Path(f)
        if d is None:
            with _Dir(f.parent) as own:
                self._atomic(f, data, own)
            return
        d.refuse_link(f.name)
        for _ in range(20):
            tmp = _tmp_name(f).name
            try:
                fd = d.open_name(tmp, _NEW)
                break
            except (FileExistsError, EventError):        # EventError: a link planted at that name
                continue
        else:
            raise OSError(errno.EEXIST, "no free name for the temporary file")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
                self._give(fh.fileno(), d)
            d.rename_name(tmp, f.name)
            d.sync()
        except BaseException:
            try:
                d.unlink_name(tmp)
            except OSError:
                pass
            raise

    def _append(self, d: _Dir, name: str, month: str, chunk: bytes) -> None:
        header = f'<events version="{VERSION}" month="{month}">\n'.encode("ascii")
        try:
            fd, existed = d.open_name(name, _OPEN), True
        except FileNotFoundError:
            fd, existed = d.open_name(name, _NEW), False
        with os.fdopen(fd, "r+b") as fh:
            self._give(fh.fileno(), d)
            size = fh.seek(0, os.SEEK_END)
            if existed:
                fh.seek(max(size - len(_END), 0))
                tail = fh.read()
                if not (tail == _END or (size == len(header) and self._head(fh, size) == header)):
                    self._cut_torn_tail(fh, header)       # a crash left half an element (or half a header)
            else:
                fh.write(header)
            fh.seek(0, os.SEEK_END)
            fh.write(chunk + b"\n")
            fh.flush()
            os.fsync(fh.fileno())
        if not existed:
            d.sync()

    @staticmethod
    def _head(fh, n: int) -> bytes:
        fh.seek(0)
        return fh.read(n)

    @staticmethod
    def _cut_torn_tail(fh, header: bytes) -> None:
        fh.seek(0)
        data = fh.read()
        cut = data.rfind(_END)
        keep = cut + len(_END) if cut >= 0 else (len(header) if data.startswith(header) else 0)
        fh.truncate(keep)
        if keep == 0:
            fh.seek(0)
            fh.write(header)
        fh.seek(0, os.SEEK_END)

    # ---- conditions
    @staticmethod
    def _load_conditions(d: _Dir | None) -> dict[str, dict]:
        if d is None:
            return {}
        try:
            root = ET.fromstring(d.read_name("conditions.xml"))
        except (OSError, EventError, ET.ParseError):
            return {}
        out = {}
        for el in root.iter("event"):
            ev = _event(el)
            if ev and ev["condition"]:
                out[ev["condition"]["key"]] = ev
        return out

    def _save_conditions(self, conds: dict[str, dict], d: _Dir | None = None) -> None:
        root = ET.Element("conditions", {"version": VERSION})
        for ev in sorted(conds.values(), key=lambda e: e["id"]):
            root.append(_element(ev))
        ET.indent(root, space="  ")
        self._atomic(self.root / "conditions.xml", _dump(root) + b"\n", d)

    # ---- write
    def write(self, kind: str, subject, actor, data: dict | None = None, *, severity: str | None = None,
              key: str | None = None, now: datetime | None = None, undo_of: int | None = None) -> dict:
        """Write one event and return it (the dict `read` returns). `subject` and `actor` are {type, id, name} (id
        and name optional; a bare string is the type). `severity` is the kind's own unless the kind allows two
        (storage.low: warn or bad). `key` is the condition key's suffix when it is not the subject id (a check row's
        key). A kind that raises a condition raises it (a later raise of the same key replaces the stored one: the
        newest raise wins); a kind that clears one clears it, whether or not it was raised (`condition.cleared`
        clears the key in its value `key`)."""
        ev = self._prepare(kind, subject, actor, data, severity, key, now, undo_of)
        return self._commit(ev)

    def write_many(self, items: list[dict]) -> list[int]:
        """Write a hand-over of events (each item: kind, subject, actor, data, now, as `write`) all or none, and
        again without doubling: every item is checked before anything is written (an EventError names the item), and
        an item the store already holds (the same time, kind, subject, actor and values: what a resent hand-over
        carries) is not written again. Returns each item's id, in order."""
        evs = []
        for i, it in enumerate(items):
            try:
                evs.append(self._prepare(it["kind"], it.get("subject"), it.get("actor"), it.get("data"),
                                         it.get("severity"), it.get("key"), it.get("now"), it.get("undo_of")))
            except EventError as e:
                raise EventError(f"event {i + 1} of {len(items)}: {e}") from None
        held: dict[tuple, int] = {}
        if evs:
            for old in self._events_after(0, (), min(e["at"] for e in evs), audit=_bookkeeping()):
                held.setdefault(_same(old), old["id"])
        ids = []
        for ev in evs:
            known = held.get(_same(ev))
            ids.append(known if known is not None else self._commit(ev)["id"])
        return ids

    def _prepare(self, kind, subject, actor, data, severity, key, now, undo_of=None) -> dict:
        """The event `write` would store, checked, with id 0."""
        k = event_kinds.get(kind)
        if k is None:
            raise EventError(f"Unknown event kind {kind!r}.")
        if not k.emitted:
            raise EventError(f"The event kind {kind} is reserved for a later phase and cannot be written yet.")
        sev = severity or k.severity
        if sev not in k.severities:
            raise EventError(f"{kind} has severity {' or '.join(k.severities)}, not {sev!r}.")
        subject = _party(subject, event_kinds.SUBJECT_TYPES, "subject")
        actor = _party(actor, event_kinds.ACTOR_TYPES, "actor")
        values = {}
        for name, value in (data or {}).items():
            if name not in k.values:
                raise EventError(f"{kind} has no value called {name!r}. It has: {', '.join(k.values) or 'none'}.")
            if value is not None:
                values[name] = _text(value)
        for name, allowed in k.choices:
            if name in values and values[name] not in allowed:
                raise EventError(f"{kind} value {name} must be one of {', '.join(allowed)}.")
        if k.key_from_data:                                  # condition.cleared: the value `key` names what it clears
            ckey = values.get("key") or None
            if not ckey:
                raise EventError(f"{kind} needs the value key: the condition it clears.")
        else:
            ckey = event_kinds.condition_key(k, subject["id"], None if key is None else _text(key))
        if ckey is not None and ckey.endswith(":"):
            raise EventError(f"{kind} needs a subject id (or a key) for its condition.")
        at = _utc(now)
        ev = {"id": 0, "at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "kind": kind, "severity": sev, "subject": subject,
              "actor": actor, "data": values,
              "condition": {"key": ckey, "state": "raised" if k.condition == event_kinds.RAISES else "cleared"}
              if ckey else None}
        if undo_of is not None:
            ev["undo_of"] = int(undo_of)
        return ev

    def _commit(self, ev: dict) -> dict:
        tlock, cond = _shared_for(self.root)
        with tlock:
            with self._ensure_root() as d:
                month = f"{ev['at'][:7]}.xml"
                for f in (month, "next-id", "conditions.xml", CHAIN_FILE):
                    d.refuse_link(f)                         # before anything is written
                with _FileLock(self.root / ".lock", needed=True, give=lambda fd: self._give(fd, d), d=d):
                    n = self._counter(d)
                    ev["id"] = n
                    chained = event_kinds.is_security(ev["kind"])
                    if chained:                              # chained at write: an edit later breaks the chain
                        ev["prev_hash"] = self._chain_head(d)
                        ev["entry_hash"] = chain_hash(ev["prev_hash"], chain_payload(ev))
                    self._put_counter(d, n + 1)
                    self._append(d, month, ev["at"][:7], _dump(_element(ev)))
                    if chained:
                        self._put_chain_head(d, ev)
                    self._conditions_for(d, ev)
        with cond:
            cond.notify_all()
        return ev

    # ---- the hash chain of the security events
    def _newest_chained(self, d: _Dir | None) -> dict | None:
        return max((e for name in self._months(d) for e in _read_file(d, name) if e.get("entry_hash")),
                   key=lambda e: e["id"], default=None)

    def _chain_head(self, d: _Dir | None) -> str:
        """The hash the next security event chains to: the newest chained event's in the month files, unless
        chain-head.xml names a later one (events cut off the end of the log: the chain then shows the break)."""
        newest = self._newest_chained(d)
        head = self._read_note(d, CHAIN_FILE)
        if head is not None and _HEX64.match(head.get("hash", "")):
            try:
                head_id = int(head.get("id", "0"))
            except ValueError:
                head_id = 0
            if newest is None or head_id > newest["id"]:
                return head.get("hash")
        return newest["entry_hash"] if newest is not None else ZERO_HASH

    def _put_chain_head(self, d: _Dir, ev: dict) -> None:
        try:
            el = ET.Element("chain", {"version": VERSION, "id": str(ev["id"]), "hash": ev["entry_hash"]})
            self._atomic(self.root / CHAIN_FILE, _dump(el) + b"\n", d)
        except (OSError, EventError) as e:      # the event is written; the month files still hold the head
            log.warning("event %s is written but %s was not updated (%s)", ev["id"], CHAIN_FILE, e)

    def _put_chain_head_raw(self, head_id: int, head_hash: str) -> None:
        """Write `chain-head.xml` atomically with `head_id` and `head_hash` (used on disable carry)."""
        if not _HEX64.match(str(head_hash or "")):
            raise EventError("chain head hash must be 64 lowercase hex characters")
        tlock, _ = _shared_for(self.root)
        with tlock:
            with self._ensure_root() as d:
                d.refuse_link(CHAIN_FILE)
                with _FileLock(self.root / ".lock", needed=True, give=lambda fd: self._give(fd, d), d=d):
                    el = ET.Element("chain", {"version": VERSION, "id": str(int(head_id)), "hash": str(head_hash)})
                    self._atomic(self.root / CHAIN_FILE, _dump(el) + b"\n", d)

    def chain_head(self) -> dict:
        """{"id", "hash"} of the newest chained event (id 0 and the zero hash when there is none): what an anchor
        sends to the SIEM."""
        tlock, _ = _shared_for(self.root)
        with tlock:
            with self._reader() as d:
                newest = self._newest_chained(d)
        if newest is not None:
            return {"id": newest["id"], "hash": newest["entry_hash"]}
        return {"id": 0, "hash": ZERO_HASH}

    # ---- notes kept beside the store
    @staticmethod
    def _read_note(d: _Dir | None, name: str) -> ET.Element | None:
        if d is None:
            return None
        try:
            return ET.fromstring(d.read_name(name))
        except (OSError, EventError, ET.ParseError):
            return None

    def read_note(self, name: str) -> ET.Element | None:
        """The root element of `<name>` (an XML file beside the month files), None when missing or unreadable."""
        if not _NOTE.match(name):
            raise EventError(f"{name!r} is not a note name.")
        try:
            with self._reader() as d:
                return self._read_note(d, name)
        except (OSError, EventError):
            return None

    def write_note(self, name: str, el: ET.Element) -> None:
        """Replace `<name>` atomically (never through a link; the store's owner and mode)."""
        if not _NOTE.match(name) or name in ("conditions.xml", CHAIN_FILE):
            raise EventError(f"{name!r} is not a note name.")
        tlock, _ = _shared_for(self.root)
        with tlock:
            with self._ensure_root() as d:
                self._atomic(self.root / name, _dump(el) + b"\n", d)

    @staticmethod
    def _apply(conds: dict[str, dict], ev: dict) -> bool:
        """Raise or clear the condition of one event in `conds`; True when `conds` changed."""
        c = ev["condition"]
        if not c:
            return False
        if c["state"] == "raised":
            cur = conds.get(c["key"])
            if cur is not None and cur["id"] > ev["id"]:
                return False                             # an older event replayed never replaces a newer raise
            conds[c["key"]] = ev                         # the newest raise wins, whatever its severity
            return True
        return conds.pop(c["key"], None) is not None

    def _conditions_for(self, d: _Dir, ev: dict) -> None:
        """Bring conditions.xml up to the event just appended. The event is committed by now, so a failure here is
        not the caller's error: it is logged and a marker (conditions-stale, holding the first id not applied) makes
        the next write or `conditions()` replay the events from the log (`_heal`)."""
        try:
            self._heal(d)
            if ev["condition"]:
                conds = self._load_conditions(d)
                if self._apply(conds, ev):
                    self._save_conditions(conds, d)
        except (OSError, EventError) as e:
            log.warning("event %s is written but conditions.xml was not updated (%s); it is repaired at the next "
                        "write or read", ev["id"], e)
            try:
                if not d.has("conditions-stale"):
                    self._atomic(self.root / "conditions-stale", f"{ev['id']}\n".encode("ascii"), d)
            except (OSError, EventError):
                pass

    def _heal(self, d: _Dir) -> None:
        """If a marker says conditions.xml missed events, replay those from the month files (in id order), save, and
        remove the marker. Called under the file lock."""
        try:
            first = int(d.read_name("conditions-stale").decode("ascii").strip())
        except (OSError, EventError):
            return
        except ValueError:
            first = 0
        conds = self._load_conditions(d)
        for ev in self._events_after(first - 1, (), d=d, audit=_bookkeeping()):
            self._apply(conds, ev)
        self._save_conditions(conds, d)
        d.unlink_name("conditions-stale")

    # ---- read
    def last_id(self) -> int:
        """The id of the newest event (0 when there is none)."""
        tlock, _ = _shared_for(self.root)
        with tlock:
            with self._reader() as d:
                if d is None:
                    return 0
                try:
                    with _FileLock(self.root / ".lock", needed=False, d=d):
                        return self._counter(d) - 1
                except OSError:
                    return 0

    def _events_after(self, since: int, kinds: tuple[str, ...], since_at: str | None = None, *,
                      d: _Dir | None = None, audit=None) -> list[dict]:
        """The events after `since`. Security kinds only with `audit`: an allowing audit_read.decide Decision or a named
        audit_read.token; without one they are left out, whoever calls and from wherever (F-076)."""
        if d is None:
            try:
                with self._reader() as own:
                    return self._events_after(since, kinds, since_at, d=own, audit=audit) if own is not None else []
            except (OSError, EventError):
                return []
        from . import audit_read
        shows = audit_read.shows_security(audit)
        out: list[dict] = []
        for name in self._months(d):                     # every month: by id, not by name (the clock can step back)
            if since_at and _month_end(Path(name)) <= datetime.strptime(since_at, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc):
                continue                                 # the month ended before the time asked for
            out += [e for e in _read_file(d, name)
                    if e["id"] > since and (not since_at or e["at"] >= since_at)
                    and (not kinds or e["kind"].startswith(kinds))
                    and (shows or not event_kinds.is_security(e["kind"]))]
        out.sort(key=lambda e: (e["id"], e["at"]))
        return [e for i, e in enumerate(out) if i == 0 or e["id"] != out[i - 1]["id"]]   # one id, one event: first

    def oldest(self) -> int:
        """The lowest id still kept in the month files (0 when there is none): the API's `oldest`; `gap` is true
        when a client's `since` is lower than this minus one (events between were deleted by age)."""
        tlock, _ = _shared_for(self.root)
        with tlock:
            with self._reader() as d:
                ids = [e["id"] for name in self._months(d) for e in _read_file(d, name)]
        return min(ids, default=0)

    def all_events(self, since_at: datetime | str | None = None, *, audit=None) -> list[dict]:
        """All kept events, oldest first (optionally at or after `since_at`); security kinds only with `audit`."""
        return self._events_after(0, (), _iso(since_at), audit=audit)

    def get(self, event_id: int, *, audit=None) -> dict | None:
        """One event by id (enriched with `undo` and `undone`), or None when not found (a security event without
        `audit` is not found)."""
        try:
            eid = int(event_id)
        except (TypeError, ValueError):
            return None
        all_evs = self._events_after(0, (), audit=audit)
        ev = next((e for e in all_evs if e["id"] == eid), None)
        if ev is None:
            return None
        from . import undo
        return undo.enrich([copy.deepcopy(ev)], all_evs=all_evs)[0]

    @staticmethod
    def _matches(ev: dict, activity: bool, subject: str | None, actor: str | None) -> bool:
        if activity and ev["kind"] not in event_kinds.ACTIVITY_KINDS:
            return False
        if subject:
            stype, sep, sid = subject.partition(":")
            if ev["subject"]["type"] != stype:
                return False
            if sep and sid != "" and ev["subject"]["id"] != sid:
                return False
        if actor:
            atype, sep, aid = actor.partition(":")
            if ev["actor"]["type"] != atype:
                return False
            if sep and aid != "" and ev["actor"]["id"] != aid:
                return False
        return True

    def read(self, since: int = 0, limit: int = LIMIT_DEFAULT, kinds=None, wait: float = 0, *,
             since_at: datetime | str | None = None, activity: bool = False,
             subject: str | None = None, actor: str | None = None,
             include_undo: bool = False, newest: int | None = None, audit=None) -> dict:
        """Security events only with `audit` (audit_read: a Decision or a named token; F-076). Events newer than `since` (an id) and, when `since_at` (a time, UTC: a datetime or an ISO text) is given,
        at or after it; oldest first, at most `limit` (1 to 1000), whose kind starts with one of `kinds` (a list or a
        comma-separated string of prefixes; none = all). `activity` limits to Activity kinds; `subject` (`<type>:<id>`)
        and `actor` (`<type>` or `<type>:<id>`) filter by subject/actor. `wait` (0 to 55 s) blocks until such an event
        exists; the answer is empty after the time. Returns {"events": [...], "next": id, "oldest": lowest id kept}:
        continue with since=next. `newest=N` (1 to 1000) returns the newest N matching events instead (still in ascending
        id order; `limit` is then not used): a "last ten" asks for those. `next` is the store's highest id, also when nothing is new (never an echo of `since`:
        a `since` above it, from another Hub, shows as next < since); only a page cut by `limit` ends at its last event."""
        since = max(int(since or 0), 0)
        limit = min(max(int(limit or LIMIT_DEFAULT), 1), LIMIT_MAX)
        newest = None if newest in (None, "") else min(max(int(newest), 1), LIMIT_MAX)
        at_text = _iso(since_at)
        if isinstance(kinds, str):
            kinds = kinds.split(",")
        prefixes = tuple(p.strip() for p in (kinds or ()) if p and p.strip())
        deadline = time.monotonic() + min(max(float(wait or 0), 0.0), WAIT_MAX)
        _, cond = _shared_for(self.root)
        seen = None                                      # the newest id looked at, so a wait reads only on news
        while True:
            top = self.last_id()
            if seen is None or top > seen:
                seen = top
                found = self._events_after(since, prefixes, at_text, audit=audit)
                if activity or subject or actor:
                    found = [e for e in found if self._matches(e, activity, subject, actor)]
                cut = newest is None and len(found) > limit
                evs = copy.deepcopy(found[-newest:] if newest is not None else found[:limit])
                if evs:
                    if activity or include_undo:
                        from . import undo
                        all_evs = self._events_after(0, (), audit=audit)
                        evs = undo.enrich(evs, all_evs=all_evs)
                    # cut by `limit`: continue after the last one given; else everything up to the store's highest id
                    # is covered (what is in between does not match), so `next` is that
                    return {"events": evs, "next": evs[-1]["id"] if cut else max(evs[-1]["id"], top),
                            "oldest": self.oldest()}
            left = deadline - time.monotonic()
            if left <= 0:
                return {"events": [], "next": self.last_id(), "oldest": self.oldest()}
            with cond:
                cond.wait(min(POLL, left))               # a writer in this process wakes it at once; another
                                                         # process is noticed by the next look at next-id

    def carry(self, high: int) -> None:
        """Carry `high` as the high-water mark, so ids continue above it. The restore of a backup calls it
        after the state folder is replaced, with the last id the store held before (`last_id()`): the counter is
        the highest of every source, so ids continue above the restored store's own highest and above `high`."""
        high = int(high)
        tlock, _ = _shared_for(self.root)
        with tlock:
            with self._ensure_root() as d:
                with _FileLock(self.root / ".lock", needed=True, give=lambda fd: self._give(fd, d), d=d):
                    if high > self._high_water(d):
                        self._atomic(self.root / "high-water", f"{high}".encode("ascii") + b"\n", d)

    def conditions(self) -> list[dict]:
        """The conditions raised now: the event that raised each, oldest first."""
        tlock, _ = _shared_for(self.root)
        with tlock:
            with self._reader() as d:
                if d is not None and d.has("conditions-stale"):
                    try:
                        with _FileLock(self.root / ".lock", needed=True, give=lambda fd: self._give(fd, d), d=d):
                            self._heal(d)
                    except (OSError, EventError) as e:
                        log.warning("conditions.xml could not be repaired yet (%s)", e)
                return sorted(self._load_conditions(d).values(), key=lambda e: e["id"])

    def is_raised(self, key: str) -> bool:
        return key in {e["condition"]["key"] for e in self.conditions()}

    # ---- retention
    def prune(self, keep_days: int = KEEP_DAYS, now: datetime | None = None) -> list[str]:
        """Delete whole month files that ended more than `keep_days` ago (30 to 3650; out of range is clamped),
        nothing else. Returns the file names deleted. The daily job calls it with the setting events.keep_days."""
        keep_days = min(max(int(keep_days), KEEP_MIN), KEEP_MAX)
        cutoff = _utc(now) - timedelta(days=keep_days)
        gone = []
        tlock, _ = _shared_for(self.root)
        with tlock:
            with self._reader() as d:
                old = []
                for name in self._months(d):
                    if 1 <= int(name[5:7]) <= 12 and _month_end(Path(name)) <= cutoff:
                        old.append(name)                     # the month ended before the cutoff
                if old:
                    with _FileLock(self.root / ".lock", needed=True, give=lambda fd: self._give(fd, d), d=d):
                        self._atomic(self.root / "high-water", f"{self._counter(d) - 1}\n".encode("ascii"), d)
                        for name in old:                     # the highest id is recorded first: ids are never reused
                            d.unlink_name(name)
                            _cache.pop(str(d.path / name), None)
                            gone.append(name)
                        d.sync()
        return gone

# ---------------------------------------------------------------- PostgreSQL event store (Enterprise ON)

_pg_cond = threading.Condition()


_USE_PG_LAST: list[bool] = []      # this process's last answer, kept for a settings read that fails


def _use_pg() -> bool:
    """True when the Enterprise module is enabled (and demo mode is off), dispatching `events.store()` to PG.

    A settings read that fails never sends an event to the file store by itself (a security event would leave the
    chain): the process keeps the store it last found; a process that never read them uses the file store only when no
    Enterprise database is configured (the base install), and otherwise refuses the event."""
    if demo.is_on():
        return False
    from . import modules
    try:
        on = "enterprise" in modules.enabled(config.load())
    except Exception as exc:  # noqa: BLE001 - any failure to read the settings
        if _USE_PG_LAST:
            log.warning("the settings could not be read (%s); events stay in the store this process used", exc)
            return _USE_PG_LAST[-1]
        try:
            configured = safe_fs.lstat(config.paths().etc / "enterprise" / "database.xml") is not None
        except OSError:
            configured = True               # cannot tell: as configured, so the event is refused, not misplaced
        if not configured:
            return False
        raise EventError(f"the settings could not be read ({exc}), so the event store is not known") from exc
    _USE_PG_LAST[:] = [on]
    return on


def spool_unplaced(kind: str, subject, actor, data: dict | None = None, *, severity: str | None = None,
                   key: str | None = None, now: datetime | None = None, undo_of: int | None = None) -> None:
    """Keep an event whose store cannot be chosen (`_use_pg` refused it: the settings cannot be read on a Hub with an
    Enterprise database) in this process's audit spool; the drain writes it to the database. An event that is not
    valid, or a spool that cannot be written either, is logged as an error. Never raises."""
    from . import iso_time
    from .enterprise.store import audit_spool

    try:
        ev = EventStore._prepare(EventStore(), kind, subject, actor, data, severity, key, now, undo_of)
        cond = ev.get("condition")
        audit_spool.spool_event(
            kind=ev["kind"],
            severity=ev["severity"],
            subject=dict(ev["subject"]),
            actor=dict(ev["actor"]),
            data=dict(ev["data"]),
            condition=(cond["key"], cond["state"]) if cond else None,
            undo_of=ev.get("undo_of"),
            at=iso_time.parse_utc(ev["at"]),
            source="root" if _is_root() else "service",
        )
    except Exception as exc:  # noqa: BLE001 - the caller's change must not fail; the loss is logged
        log.error("event %s could not be stored or spooled: %s", kind, exc)


def _fmt_pg_at(dt: datetime) -> str:
    utc = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    if utc.microsecond:
        return utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def _record_to_event_dict(rec) -> dict:
    ev: dict = {
        "id": int(rec.id),
        "at": _fmt_pg_at(rec.at),
        "kind": rec.kind,
        "severity": rec.severity,
        "subject": {"type": rec.subject_type, "id": rec.subject_id, "name": rec.subject_name},
        "actor": {"type": rec.actor_type, "id": rec.actor_id, "name": rec.actor_name},
        "data": dict(rec.values),
        "condition": {"key": rec.condition_key, "state": rec.condition_state} if rec.condition_key else None,
    }
    if rec.undo_of is not None:
        ev["undo_of"] = int(rec.undo_of)
    if rec.hash is not None:
        ev["prev_hash"] = rec.prev_hash.hex() if rec.prev_hash is not None else ZERO_HASH
        ev["entry_hash"] = rec.hash.hex()
        ev["chain_version"] = int(rec.chain_version)
    return ev


def _expand_sql_kinds(prefixes: tuple[str, ...]) -> tuple[str, ...]:
    if not prefixes:
        return ()
    out: list[str] = []
    for p in prefixes:
        matched = [k for k in event_kinds.KINDS if k.startswith(p)]
        if not matched:
            return ()
        out.extend(matched)
    return tuple(dict.fromkeys(out))


def _condition_record_to_dict(rec) -> dict:
    return {
        "id": int(rec.event_id),
        "at": _fmt_pg_at(rec.event_at),
        "kind": rec.event_kind,
        "severity": rec.event_severity,
        "subject": {"type": rec.subject_type, "id": rec.subject_id, "name": rec.subject_name},
        "actor": {"type": rec.actor_type, "id": rec.actor_id, "name": rec.actor_name},
        "data": dict(rec.values),
        "condition": {"key": rec.key, "state": rec.state},
    }


@contextlib.contextmanager
def _caller_read(st, who, consistency: str):
    """A read transaction in `who`'s verified context (an audit_read.Caller): the database checks the proof again for
    this read; a proof it no longer accepts reads nothing (store PermissionDenied)."""
    from .enterprise.store.errors import PermissionDenied

    if who.kind == "device":
        with st.read.device(who.proof, consistency=consistency) as (tx, _role):
            yield tx
        return
    proof = hashlib.sha256(who.proof.encode("utf-8")).digest()
    if who.kind == "user":
        with st.read.user(proof, consistency=consistency) as (tx, row):
            if row is None:
                raise PermissionDenied("the caller's session is not valid")
            yield tx
    elif who.kind == "service_account":
        with st.read.service_account(proof, who.ip or "0.0.0.0", consistency=consistency) as (tx, row):
            if row is None:
                raise PermissionDenied("the caller's service account token is not valid")
            yield tx
    else:
        with st.read.setup_code(proof, who.ip or "", consistency=consistency) as (tx, ok):
            if not ok:
                raise PermissionDenied("the caller's setup code grant is not valid")
            yield tx


class PgEventStore:
    """PostgreSQL-backed event store used when Enterprise is enabled; mirrors EventStore's API."""

    @property
    def root(self) -> Path:
        return config.paths().state / "events"

    @staticmethod
    def _store():
        from .enterprise import store as ent_store
        return ent_store.get("helper" if _is_root() else "service")

    @staticmethod
    def _open_read(st, *, auditor: bool, consistency: str = "lagging"):
        if _is_root():
            return st.read.helper()
        return st.read.task("siem" if auditor else "status", consistency=consistency)

    @staticmethod
    def _open_feed(st, audit, *, consistency: str = "lagging"):
        """The transaction a feed read runs in: the caller's verified context when the decision carries one
        (audit_read.Caller, verified again by the database for this read), so v_auditor.event or v_self.event is
        chosen by what the caller is; the task contexts only for the named internal readers, a request with no
        verified caller, and root."""
        from . import audit_read
        who = audit_read.caller_of(audit)
        if who is None or _is_root():
            return PgEventStore._open_read(st, auditor=audit_read.shows_security(audit), consistency=consistency)
        return _caller_read(st, who, consistency)

    @staticmethod
    def _open_write(st):
        if _is_root():
            return st.write.helper()
        return st.write.task("maintenance")

    def _prepare(self, kind, subject, actor, data, severity, key, now, undo_of=None) -> dict:
        return EventStore._prepare(EventStore(), kind, subject, actor, data, severity, key, now, undo_of)

    def _pg_commit(self, ev: dict) -> dict:
        from . import iso_time
        from .enterprise.store import audit_spool
        from .enterprise.store.errors import RoleCheckError, SchemaIncompatibleError, StoreUnavailable
        from .enterprise.store.repos import events as events_repo

        at_dt = iso_time.parse_utc(ev["at"]) or datetime.now(timezone.utc).replace(microsecond=0)
        sub = ev["subject"]
        act = ev["actor"]
        cond = ev.get("condition")
        cond_tuple = (cond["key"], cond["state"]) if cond else None
        try:
            st = self._store()
            with self._open_write(st) as tx:
                event_id = events_repo.append_via_api(
                    tx,
                    at=at_dt,
                    kind=ev["kind"],
                    severity=ev["severity"],
                    subject=(sub["type"], sub["id"], sub["name"]),
                    actor=(act["type"], act["id"], act["name"]),
                    condition=cond_tuple,
                    undo_of=ev.get("undo_of"),
                    data=ev["data"],
                )
        except (StoreUnavailable, RoleCheckError, SchemaIncompatibleError):
            try:
                audit_spool.spool_event(
                    kind=ev["kind"],
                    severity=ev["severity"],
                    subject=dict(sub),
                    actor=dict(act),
                    data=dict(ev["data"]),
                    condition=cond_tuple,
                    undo_of=ev.get("undo_of"),
                    at=at_dt,
                    source="root" if _is_root() else "service",
                )
            except Exception as exc:  # noqa: BLE001 - best-effort spool fallback
                log.error("event %s could not be spooled while DB unavailable: %s", ev["kind"], exc)
            raise

        ev["id"] = int(event_id) if event_id is not None else 0
        if ev["id"] > 0 and event_kinds.is_security(ev["kind"]):
            try:
                with self._open_read(st, auditor=True, consistency="fresh") as rtx:
                    rec = events_repo.get_by_id(rtx, ev["id"])
                if rec is not None and rec.hash is not None:
                    ev["prev_hash"] = rec.prev_hash.hex() if rec.prev_hash is not None else ZERO_HASH
                    ev["entry_hash"] = rec.hash.hex()
                    ev["chain_version"] = int(rec.chain_version)
                    events_repo.write_db_high_note(ev["id"], chain_id=ev["id"], chain_hash_hex=ev["entry_hash"])
            except Exception:  # noqa: BLE001 - event is already committed
                pass
        with _pg_cond:
            _pg_cond.notify_all()
        return ev

    def write(self, kind: str, subject, actor, data: dict | None = None, *, severity: str | None = None,
              key: str | None = None, now: datetime | None = None, undo_of: int | None = None) -> dict:
        ev = self._prepare(kind, subject, actor, data, severity, key, now, undo_of)
        return self._pg_commit(ev)

    def write_many(self, items: list[dict]) -> list[int]:
        evs = []
        for i, it in enumerate(items):
            try:
                evs.append(self._prepare(it["kind"], it.get("subject"), it.get("actor"), it.get("data"),
                                         it.get("severity"), it.get("key"), it.get("now"), it.get("undo_of")))
            except EventError as e:
                raise EventError(f"event {i + 1} of {len(items)}: {e}") from None
        held: dict[tuple, int] = {}
        if evs:
            for old in self._events_after(0, (), min(e["at"] for e in evs), audit=_bookkeeping()):
                held.setdefault(_same(old), old["id"])
        ids = []
        for ev in evs:
            known = held.get(_same(ev))
            ids.append(known if known is not None else self._pg_commit(ev)["id"])
        return ids

    def chain_head(self) -> dict:
        from .enterprise.store.repos import events as events_repo

        st = self._store()
        with self._open_read(st, auditor=True, consistency="fresh") as tx:
            head = events_repo.chain_head(tx)
        return {"id": head.chain_id, "hash": head.chain_hash.hex()}

    def last_id(self) -> int:
        from .enterprise.store.repos import events as events_repo

        st = self._store()
        with self._open_read(st, auditor=True, consistency="fresh") as tx:
            return events_repo.chain_head(tx).last_id

    def oldest(self, *, audit=None) -> int:
        """The oldest event id kept; a feed passes its decision, so it is the oldest its caller may read."""
        from .enterprise.store.repos import events as events_repo

        st = self._store()
        if audit is None:
            with self._open_read(st, auditor=True, consistency="fresh") as tx:
                return events_repo.oldest_id(tx)
        with self._open_feed(st, audit, consistency="fresh") as tx:
            return events_repo.oldest_id(tx)

    def _events_after(self, since: int, kinds: tuple[str, ...], since_at: datetime | str | None = None, *,
                      audit=None, first: int | None = None, last: int | None = None, match=None,
                      rows: int | None = None, stop: list[int] | None = None) -> list[dict]:
        """The events after `since` that `kinds`, `since_at` and `match` (a predicate on the event) let through, oldest
        first. `first=N` stops at the oldest N of them, `last=N` reads back from the newest and keeps the newest N:
        the database is asked for at most N rows a batch, never for the whole tail (a feed or the SIEM forwarder
        reading from 0 costs one page); a read the database cannot filter by itself asks for LIMIT_MAX rows a batch.
        Neither: every one of them. `rows=N` reads at most N rows in all; when it stops there before the end, the id it
        stopped at is put in `stop`, so the caller pages on from it."""
        from . import audit_read, iso_time
        from .enterprise.store.repos import events as events_repo

        since_dt = _since_dt(since_at)
        sql_kinds = _expand_sql_kinds(kinds)
        want = first if first is not None else last
        filtered = match is not None or since_dt is not None or (bool(kinds) and not sql_kinds)
        batch_n = min(max(int(want), 1), LIMIT_MAX) if want is not None and not filtered else LIMIT_MAX
        if rows is not None:
            batch_n = min(batch_n, max(int(rows), 1))
        out: list[dict] = []
        since = max(int(since or 0), 0)
        cursor = since
        before: int | None = None
        read_n = 0
        st = self._store()
        with self._open_feed(st, audit, consistency="lagging") as tx:
            while True:
                n = batch_n if rows is None else min(batch_n, rows - read_n)
                if n <= 0:
                    if stop is not None:
                        stop.append(before if last is not None else cursor)
                    break
                if last is not None:
                    batch = events_repo.read(tx, since_id=since, before_id=before, kinds=sql_kinds, limit=n,
                                             order="desc")
                else:
                    batch = events_repo.read(tx, since_id=cursor, kinds=sql_kinds, limit=n, order="asc")
                if not batch:
                    break
                read_n += len(batch)
                if last is not None:
                    before = batch[-1].id
                else:
                    cursor = batch[-1].id
                visible = audit_read.filter_records(batch, audit)
                for rec in visible:
                    ev = _record_to_event_dict(rec)
                    if since_dt is not None:
                        ev_dt = iso_time.parse_utc(ev["at"])
                        if ev_dt is None or ev_dt < since_dt:
                            continue
                    if kinds and not ev["kind"].startswith(kinds):
                        continue
                    if match is not None and not match(ev):
                        continue
                    out.append(ev)
                if want is not None and len(out) >= want:
                    break
                if len(batch) < n:
                    break
        if last is not None:
            out = out[:last]
            out.reverse()
        elif first is not None:
            out = out[:first]
        return out

    def all_events(self, since_at: datetime | str | None = None, *, audit=None,
                   kinds: tuple[str, ...] = (), rows: int | None = None) -> list[dict]:
        return self._events_after(0, kinds, _since_dt(since_at), audit=audit, rows=rows)

    def _enrich(self, evs: list[dict], audit) -> list[dict]:
        """`undo.enrich` for `evs` from what it needs and nothing more: the changes of undoable kinds from the first of
        them on (an undo is one of them), at most READ_ROWS_MAX rows. When there are more than that, an undo that may
        have been overtaken by a change past them is not offered."""
        from . import undo

        if not evs:
            return evs
        later = self._events_after(min(e["id"] for e in evs) - 1, tuple(sorted(undo.UNDOABLE_KINDS)), audit=audit,
                                   first=READ_ROWS_MAX, rows=READ_ROWS_MAX)
        evs = undo.enrich(evs, all_evs=later)
        if len(later) >= READ_ROWS_MAX:
            for ev in evs:
                if (ev.get("undo") or {}).get("possible"):
                    ev["undo"] = {"possible": False, "why_not": "changed_since"}
        return evs

    def undo_window(self, event_id: int) -> tuple[dict | None, list[dict], bool]:
        """What an undo of `event_id` is checked against (`undo.undo_event`): the event, read by its id, and the changes
        of undoable kinds from it on (an undo is one of them), at most READ_ROWS_MAX rows; True when the read stopped
        there, so a change past them may have overtaken it (the undo is then refused, `changed_since`)."""
        from . import audit_read, undo
        from .enterprise.store.repos import events as events_repo

        eid = int(event_id)
        st = self._store()
        with self._open_feed(st, None, consistency="fresh") as tx:
            rec = events_repo.get_by_id(tx, eid)
        if rec is None or audit_read.is_hidden_record(rec):
            return None, [], False
        later = self._events_after(eid - 1, tuple(sorted(undo.UNDOABLE_KINDS)), first=READ_ROWS_MAX,
                                   rows=READ_ROWS_MAX)
        return _record_to_event_dict(rec), later, len(later) >= READ_ROWS_MAX

    def get(self, event_id: int, *, audit=None) -> dict | None:
        from . import audit_read
        from .enterprise.store.repos import events as events_repo

        try:
            eid = int(event_id)
        except (TypeError, ValueError):
            return None
        shows = audit_read.shows_security(audit)
        st = self._store()
        with self._open_feed(st, audit, consistency="fresh") as tx:
            rec = events_repo.get_by_id(tx, eid)
        if rec is None:
            return None
        if not shows and audit_read.is_hidden_record(rec):
            return None
        return self._enrich([_record_to_event_dict(rec)], audit)[0]

    def read(self, since: int = 0, limit: int = LIMIT_DEFAULT, kinds=None, wait: float = 0, *,
             since_at: datetime | str | None = None, activity: bool = False,
             subject: str | None = None, actor: str | None = None,
             include_undo: bool = False, newest: int | None = None, audit=None) -> dict:
        since = max(int(since or 0), 0)
        limit = min(max(int(limit or LIMIT_DEFAULT), 1), LIMIT_MAX)
        newest = None if newest in (None, "") else min(max(int(newest), 1), LIMIT_MAX)
        since_dt = _since_dt(since_at)
        if isinstance(kinds, str):
            kinds = kinds.split(",")
        prefixes = tuple(p.strip() for p in (kinds or ()) if p and p.strip())
        deadline = time.monotonic() + min(max(float(wait or 0), 0.0), WAIT_MAX)
        seen = None
        while True:
            top = self.last_id()
            if seen is None or top > seen:
                seen = top
                match = ((lambda e: EventStore._matches(e, activity, subject, actor))
                         if (activity or subject or actor) else None)
                # a filtered read reads at most READ_ROWS_MAX rows; when it stops short, `next` is where it stopped
                sql_kinds = _expand_sql_kinds(prefixes)
                filtered = match is not None or since_dt is not None or (bool(prefixes) and not sql_kinds)
                rows = READ_ROWS_MAX if filtered else None
                stop: list[int] = []
                # the limit goes to the database: one more than asked shows whether more follow
                if newest is not None:
                    found = self._events_after(since, prefixes, since_dt, audit=audit, last=newest, match=match,
                                               rows=rows, stop=stop)
                else:
                    found = self._events_after(since, prefixes, since_dt, audit=audit, first=limit + 1, match=match,
                                               rows=rows, stop=stop)
                cut = newest is None and len(found) > limit
                evs = copy.deepcopy(found if newest is not None else found[:limit])
                if evs:
                    if activity or include_undo:
                        evs = self._enrich(evs, audit)
                    nxt = evs[-1]["id"] if cut else (stop[0] if (stop and newest is None) else max(evs[-1]["id"], top))
                    return {"events": evs, "next": nxt, "oldest": self.oldest(audit=audit)}
                if stop:
                    return {
                        "events": [],
                        "next": top if newest is not None else stop[0],
                        "oldest": self.oldest(audit=audit),
                    }
            left = deadline - time.monotonic()
            if left <= 0:
                return {"events": [], "next": self.last_id(), "oldest": self.oldest(audit=audit)}
            with _pg_cond:
                _pg_cond.wait(min(POLL, left))

    def conditions(self) -> list[dict]:
        from .enterprise.store.repos import events as events_repo

        st = self._store()
        with self._open_read(st, auditor=True, consistency="lagging") as tx:
            recs = events_repo.conditions(tx)
        return [_condition_record_to_dict(r) for r in recs]

    def is_raised(self, key: str) -> bool:
        return key in {e["condition"]["key"] for e in self.conditions()}

    def read_note(self, name: str) -> ET.Element | None:
        return EventStore().read_note(name)

    def write_note(self, name: str, el: ET.Element) -> None:
        EventStore().write_note(name, el)

    def carry(self, high: int) -> None:
        EventStore().carry(high)

    def prune(self, keep_days: int = KEEP_DAYS, now: datetime | None = None) -> list[str]:
        return []


# ---------------------------------------------------------------- the Hub's own store

def store() -> EventStore | PgEventStore:
    return PgEventStore() if _use_pg() else EventStore()


def write(kind: str, subject, actor, data: dict | None = None, **kw) -> dict:
    return store().write(kind, subject, actor, data, **kw)


def write_many(items: list[dict]) -> list[int]:
    return store().write_many(items)


def read(since: int = 0, limit: int = LIMIT_DEFAULT, kinds=None, wait: float = 0, *, since_at=None,
         activity: bool = False, subject: str | None = None, actor: str | None = None,
         include_undo: bool = False, newest: int | None = None, audit=None) -> dict:
    return store().read(since, limit, kinds, wait, since_at=since_at, activity=activity, subject=subject,
                        actor=actor, include_undo=include_undo, newest=newest, audit=audit)


def get(event_id: int, *, audit=None) -> dict | None:
    return store().get(event_id, audit=audit)


def _bookkeeping():
    from . import audit_read
    return audit_read.token("store-bookkeeping")


def oldest() -> int:
    return store().oldest()


def carry(high: int) -> None:
    store().carry(high)


def conditions() -> list[dict]:
    return store().conditions()


def is_raised(key: str) -> bool:
    return store().is_raised(key)


def last_id() -> int:
    return store().last_id()


def prune(keep_days: int = KEEP_DAYS, now: datetime | None = None) -> list[str]:
    return store().prune(keep_days, now)
