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

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from .sqlite_backend import _Dir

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
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import config, demo, event_kinds, nofollow, safe_fs
from ..core.constants import FileMode, Timeouts

log = logging.getLogger("spoolwarden.events")

try:
    import fcntl
except ImportError:                    # Windows
    fcntl = None
    import msvcrt

VERSION = "1"
KEEP_DAYS, KEEP_MIN, KEEP_MAX = 400, 30, 3650
WAIT_MAX = 55  # bounded below Timeouts.SYSTEM_OP (60s)
POLL = 0.25                            # seconds between looks at next-id while a request waits
LIMIT_DEFAULT, LIMIT_MAX = 100, 1000
READ_ROWS_MAX = 1000                   # the rows one filtered read, or one undo check, reads from PostgreSQL
_MONTH = re.compile(r"^(\d{4})-(\d{2})\.xml$")
_EVENT = re.compile(r"<event\b.*?</event>", re.S)
_BAD_CHARS = re.compile("[^\u0009\u000a\u000d -퟿-�\U00010000-\U0010ffff]")
_END = b"</event>\n"
FILE_MODE = int(FileMode.PUBLIC_FILE)
CHAIN_FILE = "chain-head.xml"
PRUNE_FILE = "pruned.xml"               # what retention removed: the last chained event of each removed month (M11)
ZERO_HASH = "0" * 64
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_NOTE = re.compile(r"^[a-z][a-z-]{0,40}\.xml$")
_DEFAULT_RETRY_REPLACE = os.name == "nt"
RETRY_REPLACE = _DEFAULT_RETRY_REPLACE        # Windows refuses a rename over a file another process has open (a reader)
REPLACE_TRIES, REPLACE_PAUSE = 40, 0.025


def _retry_replace() -> bool:
    pkg = sys.modules.get(__package__) if __package__ else None
    if pkg is not None and hasattr(pkg, "RETRY_REPLACE"):
        pkg_val = getattr(pkg, "RETRY_REPLACE")
        if pkg_val != _DEFAULT_RETRY_REPLACE or RETRY_REPLACE == _DEFAULT_RETRY_REPLACE:
            return bool(pkg_val)
    return bool(RETRY_REPLACE)


_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
_READ = os.O_RDONLY | _FLAGS
_OPEN = os.O_RDWR | _FLAGS
_NEW = os.O_RDWR | os.O_CREAT | os.O_EXCL | _FLAGS


class EventError(ValueError):
    """The call is not valid: an unknown kind, a value the kind does not have, a bad subject or actor."""


class EventStoreUnknown(EventError):
    """The Hub settings cannot be read on an installation that is not HOME, so its event store is not chosen. The
    event waits in the audit spool; it never goes to the file store."""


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
    retry = _retry_replace()
    tries = REPLACE_TRIES if retry else 1
    for i in range(tries):
        try:
            safe_fs.rename(tmp, f)
            return
        except PermissionError as e:
            if i == tries - 1:
                if not retry:
                    raise
                raise EventError(f"{f.name} could not be replaced: another program keeps it open ({e}).") from None
            time.sleep(REPLACE_PAUSE)


_cache_lock = threading.Lock()
_parse_state = threading.local()
_cache: dict[str, tuple] = {}  # month file -> (sig, clean, sentinel, events, time of the read in ns, sha256 of the content)
_RACY_NS = 2_000_000_000  # an edit this close to a read can leave size and time as they were (file times move in steps)


def _iso(t) -> str | None:
    """A time as the stored text (UTC, to the second): from a datetime or an ISO text, None for none."""
    from .. import iso_time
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
    from .. import iso_time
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
    from .. import iso_time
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
        from ..enterprise import siem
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
    clean = False
    try:
        root = ET.fromstring(text.rstrip() + ("" if text.rstrip().endswith("</events>") else "\n</events>"))
        elements = list(root.iter("event"))
        clean = True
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
    _parse_state.clean = clean
    return out


def _read_file(d: "_Dir", name: str) -> list[dict]:
    """The events of a month file, parsed again only when its size or time changed (a month is read often, and
    only the newest one changes). A file written just before it was read is compared by content instead."""
    key = str(d.path / name)
    try:
        st = d.lstat_name(name)
        if st is None:
            raise FileNotFoundError(name)
        sig = (st.st_size, st.st_mtime_ns, st.st_ino)
        with _cache_lock:
            hit = _cache.get(key)
        if hit is not None and hit[0] == sig and hit[4] - sig[1] > _RACY_NS:
            return hit[3]
        read_ns = time.time_ns()
        fd = d.open_name(name, _READ)
        try:
            fh = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            st = os.fstat(fh.fileno())
            new_sig = (st.st_size, st.st_mtime_ns, st.st_ino)
            if hit is not None:
                prev_sig, hit_clean, sentinel, prev_evs, _read_ns, prev_hash = hit
                if new_sig == prev_sig and hashlib.sha256(fh.read()).digest() == prev_hash.digest():
                    with _cache_lock:      # written just before the last read: the content says it is unchanged
                        _cache[key] = (new_sig, hit_clean, sentinel, prev_evs, read_ns, prev_hash)
                    return prev_evs
                prev_size, _prev_mtime, prev_ino = prev_sig
                if hit_clean and st.st_size > prev_size and (prev_ino == 0 or st.st_ino == prev_ino):
                    fh.seek(prev_size - len(sentinel))
                    if fh.read(len(sentinel)) == sentinel:
                        tail = fh.read()
                        if tail.endswith(_END):
                            try:
                                root = ET.fromstring("<events>\n" + tail.decode("utf-8", errors="replace") + "</events>")
                                tail_evs = [ev for ev in (_event(el) for el in root.iter("event")) if ev]
                                evs = prev_evs + tail_evs
                                new_sentinel = (sentinel + tail)[-64:]
                                whole = prev_hash.copy()
                                whole.update(tail)
                                with _cache_lock:
                                    _cache[key] = (new_sig, True, new_sentinel, evs, read_ns, whole)
                                return evs
                            except ET.ParseError:
                                pass
            fh.seek(0)
            raw = fh.read()
        _parse_state.clean = False
        evs = _parse(raw)
        clean = bool(getattr(_parse_state, "clean", False) and raw.endswith(_END))
        with _cache_lock:
            _cache[key] = (new_sig, clean, raw[-64:], evs, read_ns, hashlib.sha256(raw))
        return evs
    except (OSError, EventError):
        with _cache_lock:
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


def _bookkeeping():
    from .. import audit_read
    return audit_read.token("store-bookkeeping")


