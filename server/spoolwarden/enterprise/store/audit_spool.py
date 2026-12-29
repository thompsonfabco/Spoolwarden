"""Local hash-chained XML audit spools for when PostgreSQL is unavailable.

Two isolated spool directories (both mode 0700):
- Root spool: `/etc/filament-kit/enterprise/audit-spool/` (root 0700) + journal mirror line.
- Service spool: `/var/lib/filament-kit/enterprise/audit-spool/` (kit 0700).

Each spooled event is one atomic XML file named `<utc>-<uuid>.xml` holding the `<event>`
element format of `events.py` plus `spool_id`, `prev-hash`, and `hash` chained over the
previous spooled event so a modified or removed file breaks the local chain.

`drain()` replays files in spool order through `repos.events.append_via_api` (which calls
`api.event_append` with `spool_id` so `audit.spool_seen` makes any re-drain after a crash a
no-op), adding `spooled=1`, deleting each file only after commit, and emitting a
high-severity `audit.spool_broken` event whenever local chain tampering or missing files are
detected.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import heapq
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal
from uuid import UUID, uuid4

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from ... import config, datastore_mode as dm, event_kinds, iso_time, safe_fs
from . import datastore_identity
from .datastore_identity import VerifiedTarget

try:
    import fcntl
except ImportError:  # Windows fallback
    fcntl = None
    import msvcrt

log = logging.getLogger("spoolwarden.enterprise.audit_spool")

# Dedicated logger for root spool journal mirroring (always >= INFO so Hub log_level cannot
# filter root audit lines out of the systemd journal).
_ROOT_JOURNAL_LOG = logging.getLogger("spoolwarden.enterprise.audit_spool.root")
_ROOT_JOURNAL_LOG.setLevel(logging.INFO)

ZERO_HASH = "0" * 64
DIR_MODE = 0o700
FILE_MODE = 0o600
MAX_SPOOL_FILE_BYTES = 262144
HEAD_FILENAME = ".chain-head.xml"
LOCK_FILENAME = ".lock"

_VALID_SOURCES = ("root", "service")
_SPOOL_FILE_RE = re.compile(
    r"^\d{8}T\d{6}(?:\d{6})?Z-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.xml$"
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_BAD_CHARS = re.compile("[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_OPEN_FLAGS = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
CARRY_NOTE = "spool-carry.xml"    # in the event files' folder: the spool file being taken, and the first id it can have
REFUSED_SUFFIX = ".refused"     # a spool file the store refused, set aside under a name the drain never lists
# Kinds only the owner may store (api.event_append refuses them to every writer) that root spools: a refused restore
# changed nothing in the database, so its audit.restored waits in the root spool and the owner writes it at the drain.
_OWNER_SPOOLED_KINDS = frozenset({"audit.restored"})

# The service drains its own spool (design 10.3): after a write of its own reached the database again, and on the
# scheduler's tick. True at start, since files may be left from before this process started.
_service_drain_due = True
_service_drain_lock = threading.Lock()
_service_drain_thread: threading.Thread | None = None
_drain_context = threading.local()  # A connection failure can spool a diagnostic on the draining thread.

_RESTORE_HOLD_ENV = "SPOOLWARDEN_RESTORE_HOLD_FD"    # names the locked descriptor a restore hands to its own apply
_restore_hold_fd: int | None = None    # the descriptor this process's restore holds the spools with


def spool_dir(source: Literal["root", "service"]) -> Path:
    """Return the spool directory path for `source` (`'root'` or `'service'`)."""
    p = config.paths()
    if source == "root":
        return p.etc / "enterprise" / "audit-spool"
    if source == "service":
        return p.state / "enterprise" / "audit-spool"
    raise ValueError(f"unknown spool source: {source!r}")


def _clean_xml_text(value: Any) -> str:
    return _BAD_CHARS.sub(" ", str(value))


def _normalize_newlines(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _require_utc(at: datetime | None) -> datetime:
    if at is None:
        return datetime.now(timezone.utc)
    if not isinstance(at, datetime) or at.tzinfo is None:
        raise ValueError("at must be a timezone-aware UTC datetime")
    return at.astimezone(timezone.utc)


def _iso_us(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _filename_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _party_dict(party: dict[str, str] | None, *, default_type: str = "hub") -> dict[str, str]:
    p = party if isinstance(party, dict) else {}
    return {
        "type": _clean_xml_text(p.get("type") or default_type),
        "id": _clean_xml_text(p.get("id") or ""),
        "name": _clean_xml_text(p.get("name") or ""),
    }


def _spool_payload(
    *,
    spool_id: str,
    at_iso: str,
    kind: str,
    severity: str,
    subject: dict[str, str],
    actor: dict[str, str],
    data: dict[str, str],
    condition: tuple[str, str] | None,
    undo_of: int | None,
) -> str:
    body: dict[str, Any] = {
        "spool_id": spool_id,
        "at": at_iso,
        "kind": kind,
        "severity": severity,
        "subject": {f: _normalize_newlines(subject.get(f, "")) for f in ("type", "id", "name")},
        "actor": {f: _normalize_newlines(actor.get(f, "")) for f in ("type", "id", "name")},
        "data": {k: _normalize_newlines(v) for k, v in data.items()},
        "condition": {"key": condition[0], "state": condition[1]} if condition else None,
    }
    if undo_of is not None:
        body["undo_of"] = int(undo_of)
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _spool_hash(prev_hash: str, payload: str) -> str:
    return hashlib.sha256((prev_hash + payload).encode("utf-8")).hexdigest()


def guard_spool_buffer(code: str, path: Path | str) -> dm.ModeState:
    """A local outage queue remains writable after cutover, unlike an authoritative file store."""
    state = dm.read_mode()
    if not state.ok or state.mode not in (dm.HOME, dm.LEGACY_SPLIT, dm.ENTERPRISE_PG):
        raise state.refusal()
    # A seal beside either the configured spool or its resolved target closes the buffer.
    for source in dict.fromkeys((Path(os.path.abspath(path)), Path(os.path.realpath(path)))):
        if dm.is_sealed(source):
            raise dm.DatastoreRefused("sealed_source", code, mode=state.mode)
    return state


def guard_spool_drain(code: str, path: Path | str, target: VerifiedTarget) -> dm.ModeState:
    """Revalidate the destination observed in the append transaction before retiring local evidence."""
    state = guard_spool_buffer(code, path)
    if not isinstance(target, VerifiedTarget):
        raise dm.DatastoreRefused("identity_mismatch", code, mode=state.mode)
    target.require_current(state)
    return state


def _verify_drain(cursor: Any, directory: Path) -> VerifiedTarget:
    from .errors import StoreError, StoreUnavailable

    try:
        target = datastore_identity.verify_target(cursor)
    except dm.DatastoreRefused:
        raise
    except (StoreError, OSError) as exc:
        # A failed identity query is never a permanent rejection of the queued event.
        raise StoreUnavailable("cannot verify the audit spool destination") from exc
    guard_spool_drain("E10", directory, target)
    return target


def _service_spool_dir(path: Path, *, create: bool) -> None:
    """Only provisioning may make the service parent. Checks and sign-in inspect it without writing."""
    state = guard_spool_buffer("E10", path)
    try:
        if safe_fs.supported():
            with contextlib.ExitStack() as stack:
                parent = safe_fs.open_dir_of(path.parent)
                stack.callback(os.close, parent)
                if create:
                    safe_fs.mkdir_at(parent, path.name, DIR_MODE)
                try:
                    directory = safe_fs.open_dir_of(path)
                except FileNotFoundError:
                    if create:
                        raise
                    return  # the service can make the leaf on its first append
                stack.callback(os.close, directory)
                if create:
                    fd = safe_fs.reopen_dir(directory, path)
                    stack.callback(os.close, fd)
                    os.fchmod(fd, DIR_MODE)
        else:
            for folder in (path.parent.parent, path.parent, path):
                info = safe_fs.lstat(folder)
                if info is None and folder == path:
                    break
                if (info is None or not stat.S_ISDIR(info.st_mode)
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    raise NotADirectoryError(folder)
            if create:
                path.mkdir(mode=DIR_MODE, exist_ok=True)
                os.chmod(path, DIR_MODE)
    except OSError as exc:
        raise dm.DatastoreRefused(
            "recovery_required", "E10", mode=state.mode,
            action="Check the service audit spool folder and run `sudo spoolwarden modules apply`.",
        ) from exc


def check_service_spool_parent() -> None:
    """Report a missing or unsafe service parent during a database outage."""
    _service_spool_dir(spool_dir("service"), create=False)


def _ensure_spool_dir(path: Path) -> None:
    if path == spool_dir("service"):
        _service_spool_dir(path, create=True)
        return
    guard_spool_buffer("E10", path)
    if safe_fs.is_link(path):
        raise OSError(errno.ELOOP, f"{path} is a symbolic link")
    if safe_fs.is_link(path.parent):
        raise OSError(errno.ELOOP, f"{path.parent} is a symbolic link")
    if safe_fs.supported():
        safe_fs.makedirs(path)
        try:
            safe_fs.chmod(path, DIR_MODE)
        except OSError:
            pass
    else:
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, DIR_MODE)
        except OSError:
            pass


@contextlib.contextmanager
def _buffer_lock(directory: Path) -> Iterator[None]:
    # Opening a pool or an owner connection can synchronously report missing database.xml.
    # Reuse our own lock for that append only. A second flock on another descriptor deadlocks.
    held = getattr(_drain_context, "directory", None)
    if held == directory:
        guard_spool_buffer("E10", directory)
        yield
        return
    with _dir_lock(directory):
        yield


@contextlib.contextmanager
def _drain_lock(directory: Path) -> Iterator[None]:
    with _dir_lock(directory):
        held = getattr(_drain_context, "directory", None)
        _drain_context.directory = directory
        try:
            yield
        finally:
            _drain_context.directory = held


@contextlib.contextmanager
def _dir_lock(directory: Path) -> Iterator[None]:
    _ensure_spool_dir(directory)
    guard_spool_buffer("E10", directory)
    lock_path = directory / LOCK_FILENAME
    if safe_fs.is_link(lock_path):
        raise OSError(errno.ELOOP, f"{lock_path} is a symbolic link")
    flags = os.O_RDWR | os.O_CREAT | _OPEN_FLAGS
    fd = safe_fs.open_path(lock_path, flags, FILE_MODE) if safe_fs.supported() else os.open(lock_path, flags, FILE_MODE)
    try:
        if os.name != "nt":
            try:
                os.fchmod(fd, FILE_MODE)
            except OSError:
                pass
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        try:
            guard_spool_buffer("E10", directory)
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            else:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
    finally:
        os.close(fd)


def _write_file_atomic(path: Path, payload: bytes, *, target: VerifiedTarget | None) -> None:
    def check() -> None:
        if target is None:
            guard_spool_buffer("E10", path.parent)
        else:
            guard_spool_drain("E10", path.parent, target)

    check()
    if safe_fs.is_link(path):
        raise OSError(errno.ELOOP, f"{path} is a symbolic link")
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_FLAGS
    fd = -1
    try:
        fd = safe_fs.open_path(tmp, flags, FILE_MODE) if safe_fs.supported() else os.open(tmp, flags, FILE_MODE)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        if os.name != "nt":
            try:
                os.fchmod(fd, FILE_MODE)
            except OSError:
                pass
        os.close(fd)
        fd = -1
        check()
        if safe_fs.supported():
            safe_fs.rename(tmp, path)
            safe_fs.fsync_dir(path.parent)
        else:
            os.replace(tmp, path)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if safe_fs.supported():
                safe_fs.unlink(tmp, missing_ok=True)
            else:
                tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_file_bytes(path: Path) -> bytes:
    flags = os.O_RDONLY | _OPEN_FLAGS
    fd = safe_fs.open_path(path, flags) if safe_fs.supported() else os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"{path} is not a regular file")
        if st.st_size > MAX_SPOOL_FILE_BYTES:
            raise ValueError(f"{path} exceeds {MAX_SPOOL_FILE_BYTES} bytes")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return fh.read(MAX_SPOOL_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _unlink_file(path: Path) -> None:
    if safe_fs.supported():
        safe_fs.unlink(path)
        safe_fs.fsync_dir(path.parent)
    else:
        path.unlink(missing_ok=True)


def _list_spool_files(directory: Path) -> list[str]:
    try:
        names = safe_fs.listdir(directory) if safe_fs.supported() else os.listdir(directory)
    except (FileNotFoundError, PermissionError, OSError):
        return []
    return sorted(n for n in names if _SPOOL_FILE_RE.match(n))


def _chain_snapshot(directory: Path, files: list[str], start: str,
                    recorded_tail: str | None) -> tuple[list[str], str | None]:
    """`files` in the order the chain was linked, from the entry whose `prev-hash` is `start`. A file name carries the
    event's own time, taken before the lock, so two writers can link in the other order than their names sort; the drain
    must follow the links. Files the walk does not reach (after a gap) follow piece by piece: each piece starts at a
    file whose `prev-hash` no other such file has, in name order, and goes on by its links, so a real gap is reported
    once and not again for every file whose name sorts out of link order. What is still left (a corrupt file, a
    loop) ends the list in name order."""
    by_prev: dict[str, str] = {}
    hash_of: dict[str, str] = {}
    prev_of: dict[str, str] = {}
    for name in files:
        try:
            parsed = _parse_spool_xml(_read_file_bytes(directory / name))
        except Exception:  # noqa: BLE001 - a file that cannot be read is left to the drain's own report
            continue
        prev = parsed["prev_hash"]
        if prev not in by_prev:                 # two entries after one: the first by name wins, the other is a gap
            by_prev[prev] = name
        hash_of[name] = parsed["hash"]
        prev_of[name] = prev
    ordered: list[str] = []
    seen: set[str] = set()

    def walk(link: str) -> None:
        while link in by_prev and by_prev[link] not in seen:
            name = by_prev[link]
            ordered.append(name)
            seen.add(name)
            link = hash_of[name]

    walk(start)
    left = {hash_of[n] for n in files if n not in seen and n in hash_of}
    for name in files:
        if name in seen or name not in prev_of or prev_of[name] in left:
            continue
        ordered.append(name)
        seen.add(name)
        walk(hash_of[name])
    # Reconstruct a missing tail before the first retirement, so an interrupted drain never
    # leaves an intermediate entry as the tail. Advance a saved tail only along its actual
    # successors: an absent final file must still trigger the missing-tail alarm.
    ordered.extend(n for n in files if n not in seen)
    tail = recorded_tail
    for name in ordered:
        digest = hash_of.get(name)
        if digest and _HEX64_RE.fullmatch(digest) and (recorded_tail is None or prev_of[name] == tail):
            tail = digest
    return ordered, tail


def _read_chain_head(directory: Path) -> tuple[str, str | None]:
    """Return `(last_drained_hash, last_spooled_hash)` from `.chain-head.xml`."""
    head_path = directory / HEAD_FILENAME
    try:
        raw = _read_file_bytes(head_path)
    except (FileNotFoundError, OSError, ValueError):
        return ZERO_HASH, None
    try:
        el = DET.fromstring(raw)
    except (ET.ParseError, DefusedXmlException, ValueError):
        return ZERO_HASH, None
    if el.tag != "spool-chain":
        return ZERO_HASH, None
    drained = (el.get("last-drained-hash") or "").strip().lower()
    spooled = (el.get("last-spooled-hash") or "").strip().lower()
    if not _HEX64_RE.match(drained):
        drained = ZERO_HASH
    if not _HEX64_RE.match(spooled):
        spooled_out: str | None = None
    else:
        spooled_out = spooled
    # A mode change or a crash may have stopped a two-file transition before its final head
    # write. The atomic publish, unlink or quarantine of the named file is the commit point.
    name = el.get("pending-file", "")
    digest = el.get("pending-hash", "")
    if _SPOOL_FILE_RE.fullmatch(name) and _HEX64_RE.fullmatch(digest):
        names = safe_fs.listdir(directory) if safe_fs.supported() else os.listdir(directory)
        if el.get("pending-action") == "append" and name in names:
            spooled_out = digest
        elif el.get("pending-action") == "retire" and name not in names:
            drained = digest
    return drained, spooled_out


def _write_chain_head(directory: Path, *, last_drained_hash: str, last_spooled_hash: str,
                      target: VerifiedTarget | None, pending_file: str = "", pending_hash: str = "",
                      retire: bool = False) -> None:
    el = ET.Element(
        "spool-chain",
        {
            "version": "1",
            "last-drained-hash": last_drained_hash,
            "last-spooled-hash": last_spooled_hash,
        },
    )
    if pending_file:
        el.set("pending-file", pending_file)
        el.set("pending-hash", pending_hash)
        el.set("pending-action", "append" if target is None and not retire else "retire")
    payload = ET.tostring(el, encoding="utf-8", xml_declaration=False) + b"\n"
    _write_file_atomic(directory / HEAD_FILENAME, payload, target=target)


def _parse_spool_xml(raw: bytes) -> dict[str, Any]:
    el = DET.fromstring(raw)
    if el.tag != "event":
        raise ValueError(f"unexpected root tag {el.tag!r}")
    raw_sid = (el.get("spool_id") or el.get("spool-id") or "").strip()
    if not raw_sid:
        raise ValueError("missing spool_id")
    sid = UUID(raw_sid)
    at_iso = (el.get("at") or "").strip()
    at_dt = iso_time.parse_utc(at_iso)
    if at_dt is None:
        raise ValueError(f"invalid timestamp {at_iso!r}")
    kind = (el.get("kind") or "").strip()
    if not kind:
        raise ValueError("missing kind")
    severity = (el.get("severity") or "info").strip()
    subject = {
        "type": el.get("subject", "hub"),
        "id": el.get("subject-id", ""),
        "name": el.get("subject-name", ""),
    }
    actor = {
        "type": el.get("actor", "hub"),
        "id": el.get("actor-id", ""),
        "name": el.get("actor-name", ""),
    }
    cond_key = el.get("condition")
    cond_state = el.get("state")
    condition: tuple[str, str] | None = None
    if cond_key:
        if cond_state not in ("raised", "cleared"):
            raise ValueError(f"invalid condition state {cond_state!r}")
        condition = (cond_key, cond_state)
    undo_raw = el.get("undo-of")
    undo_of = int(undo_raw) if undo_raw not in (None, "") else None
    data = {str(v.get("name") or ""): str(v.text or "") for v in el.findall("v") if v.get("name")}
    prev_hash = (el.get("prev-hash") or "").strip().lower()
    entry_hash = (el.get("hash") or "").strip().lower()
    return {
        "spool_id": sid,
        "spool_id_str": str(sid),
        "at": at_dt,
        "at_iso": at_iso,
        "kind": kind,
        "severity": severity,
        "subject": subject,
        "actor": actor,
        "condition": condition,
        "undo_of": undo_of,
        "data": data,
        "prev_hash": prev_hash,
        "hash": entry_hash,
    }


def spool_event(
    *,
    kind: str,
    severity: str,
    subject: dict[str, str],
    actor: dict[str, str],
    data: dict[str, Any] | None = None,
    condition: tuple[str, Literal["raised", "cleared"]] | None = None,
    undo_of: int | None = None,
    at: datetime | None = None,
    spool_id: UUID | None = None,
    source: Literal["root", "service"] = "service",
) -> UUID:
    """Append one hash-chained XML event file to the root or service audit spool.

    Root-spooled events are also written to the root journal logger. Returns the event's
    `spool_id` UUID.
    """
    if source not in _VALID_SOURCES:
        raise ValueError(f"unknown spool source: {source!r}")
    if condition is not None:
        if not isinstance(condition, tuple) or len(condition) != 2 or condition[1] not in ("raised", "cleared"):
            raise ValueError("condition must be (key, 'raised'|'cleared')")
    if not kind or not isinstance(kind, str):
        raise ValueError("kind must be a non-empty string")

    at_dt = _require_utc(at)
    at_iso = _iso_us(at_dt)
    sid = spool_id if isinstance(spool_id, UUID) else (UUID(str(spool_id)) if spool_id is not None else uuid4())
    sid_str = str(sid)

    clean_kind = _clean_xml_text(kind).strip()
    clean_sev = _clean_xml_text(severity or "info").strip()
    subj = _party_dict(subject, default_type="hub")
    act = _party_dict(actor, default_type="hub")
    clean_data = {
        _clean_xml_text(k): _clean_xml_text(v)
        for k, v in (data or {}).items()
        if v is not None
    }
    cond_clean = (_clean_xml_text(condition[0]), condition[1]) if condition is not None else None

    directory = spool_dir(source)
    with _buffer_lock(directory):
        last_drained, last_spooled = _read_chain_head(directory)
        # A nested diagnostic may precede the drain's first opportunity to repair a stale head.
        if last_spooled is None or getattr(_drain_context, "directory", None) == directory:
            _, last_spooled = _chain_snapshot(directory, _list_spool_files(directory), last_drained, last_spooled)
        prev_hash = last_spooled or last_drained

        payload = _spool_payload(
            spool_id=sid_str,
            at_iso=at_iso,
            kind=clean_kind,
            severity=clean_sev,
            subject=subj,
            actor=act,
            data=clean_data,
            condition=cond_clean,
            undo_of=undo_of,
        )
        entry_hash = _spool_hash(prev_hash, payload)

        attrs: dict[str, str] = {
            "at": at_iso,
            "kind": clean_kind,
            "severity": clean_sev,
            "actor": act["type"],
            "subject": subj["type"],
            "spool_id": sid_str,
            "prev-hash": prev_hash,
            "hash": entry_hash,
        }
        for tag, party in (("actor", act), ("subject", subj)):
            for field in ("id", "name"):
                if party[field]:
                    attrs[f"{tag}-{field}"] = party[field]
        if cond_clean is not None:
            attrs["condition"] = cond_clean[0]
            attrs["state"] = cond_clean[1]
        if undo_of is not None:
            attrs["undo-of"] = str(int(undo_of))

        el = ET.Element("event", attrs)
        for name, value in sorted(clean_data.items()):
            ET.SubElement(el, "v", {"name": name}).text = value

        raw_xml = ET.tostring(el, encoding="utf-8", short_empty_elements=False) + b"\n"
        filename = f"{_filename_utc(at_dt)}-{sid_str}.xml"
        _write_chain_head(directory, last_drained_hash=last_drained, last_spooled_hash=prev_hash,
                          target=None, pending_file=filename, pending_hash=entry_hash)
        _write_file_atomic(directory / filename, raw_xml, target=None)
        _write_chain_head(
            directory,
            last_drained_hash=last_drained,
            last_spooled_hash=entry_hash,
            target=None,
        )

    if source == "service":
        _mark_service_drain_due()

    if source == "root":
        kv = " ".join(f"{k}={v}" for k, v in sorted(clean_data.items()))
        _ROOT_JOURNAL_LOG.warning(
            "audit-spool root event kind=%s severity=%s spool_id=%s at=%s subject=%s:%s actor=%s:%s %s",
            clean_kind,
            clean_sev,
            sid_str,
            at_iso,
            subj["type"],
            subj["id"],
            act["type"],
            act["id"],
            kv,
        )

    return sid


def _open_drain_tx(store: Any, source: Literal["root", "service"]):
    if store.write is None:
        raise RuntimeError(f"store for {source!r} has no write handle")
    if source == "root":
        return store.write.helper()
    return store.write.task("maintenance")


def _emit_spool_broken(
    store: Any,
    *,
    source: Literal["root", "service"],
    reason: str,
    filename: str = "",
    expected_prev: str = "",
    actual_prev: str = "",
    spool_id: str = "",
    kind: str = "",
) -> VerifiedTarget:
    from .errors import StoreError, StoreUnavailable
    from .repos import events as events_repo

    data: dict[str, str] = {"source": source, "reason": reason}
    if filename:
        data["file"] = filename
    if kind:
        data["kind"] = kind
    if expected_prev:
        data["expected_prev"] = expected_prev
    if actual_prev:
        data["actual_prev"] = actual_prev
    if spool_id:
        data["spool_id"] = spool_id

    target = None
    try:
        with _open_drain_tx(store, source) as tx:
            target = _verify_drain(tx.cur, spool_dir(source))
            events_repo.append_via_api(
                tx,
                at=datetime.now(timezone.utc),
                kind="audit.spool_broken",
                severity="bad",
                subject=("hub", "audit_spool", f"{source} audit spool"),
                actor=("hub", "audit_spool", "audit-spool"),
                data=data,
            )
            guard_spool_drain("E10", spool_dir(source), target)
    except StoreUnavailable:
        raise
    except StoreError as exc:
        refusal = dm.refusal_from(exc)
        if refusal is not None:
            raise refusal
        if target is None or not reason.startswith("refused:"):
            raise
        log.error("audit spool (%s): audit.spool_broken for %s could not be written: %s", source, filename, exc)
    return target


@contextlib.contextmanager
def _owner_cursor() -> Iterator[Any]:
    """Keep verification and the owner-only append in the same PostgreSQL transaction."""
    from .errors import translate_db_error
    from .health import _open_owner_conn

    conn = _open_owner_conn()
    try:
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    yield cur
        except Exception as exc:
            translated = translate_db_error(exc)
            if translated is None or translated is exc:
                raise
            raise translated from exc
    finally:
        conn.close()


def _append_as_owner(cur: Any, ev: dict[str, Any], data: dict[str, str]) -> int | None:
    """Store one spooled event of an owner-only kind through the owner connection, as the restore stores its own
    audit.restored: chained, under the head lock, with this spool's id in audit.spool_seen so a second drain of the same
    file adds nothing (None then). Database errors arrive as their StoreError."""
    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM audit.spool_seen WHERE spool_id = %s AND written_by = session_user)",
        (ev["spool_id"],),
    )
    if cur.fetchone()[0]:
        return None
    cur.execute(
        "SELECT last_id, chain_hash, greatest(clock_timestamp(), last_stored_at) "
        "FROM audit.chain_head WHERE singleton FOR UPDATE"
    )
    last_id, prev_hash, stored_at = cur.fetchone()
    nid = int(last_id) + 1
    names = sorted(data)
    values = [data[n] for n in names]
    subj = [ev["subject"]["type"], ev["subject"]["id"][:1000], ev["subject"]["name"][:1000]]
    act = [ev["actor"]["type"], ev["actor"]["id"][:1000], ev["actor"]["name"][:1000]]
    cur.execute(
        "SELECT sha256(%s || audit.payload_v2(%s, %s, %s, %s, %s, %s, NULL::text[], NULL::bigint, "
        "%s, %s))",
        (bytes(prev_hash), nid, ev["at"], ev["kind"], ev["severity"], subj, act, names, values),
    )
    entry_hash = bytes(cur.fetchone()[0])
    cur.execute(
        "UPDATE audit.chain_head SET last_id = %s, chain_id = %s, chain_hash = %s, last_stored_at = %s "
        "WHERE singleton",
        (nid, nid, entry_hash, stored_at),
    )
    cur.execute(
        "INSERT INTO audit.event (id, stored_at, at, kind, severity, subject_type, subject_id, "
        "subject_name, actor_type, actor_id, actor_name, security, value_names, value_values, "
        "chain_version, prev_hash, hash) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, true, %s, %s, 2, %s, %s)",
        (nid, stored_at, ev["at"], ev["kind"], ev["severity"], *subj, *act, names, values,
         bytes(prev_hash), entry_hash),
    )
    cur.execute(
        "INSERT INTO audit.spool_seen (spool_id, event_id) VALUES (%s, %s)", (ev["spool_id"], nid)
    )
    return nid


def _quarantine_file(path: Path) -> None:
    """Set a refused spool file aside in its own folder as `<name>.refused`: kept for the operator, never drained
    again, so it cannot hold up the files after it."""
    dest = path.with_name(path.name + REFUSED_SUFFIX)
    if safe_fs.supported():
        safe_fs.rename(path, dest)
        safe_fs.fsync_dir(path.parent)
    else:
        os.replace(path, dest)


@contextlib.contextmanager
def _restore_gate(*, restoring: bool) -> Iterator[bool]:
    """Coordinate outside the state tree: restore renames the tree and replaces its locks.

    On Linux the service can open the stable parent read-only without creating a root-owned
    file there. Drainers share that lock. Never wait for the parent restore from modules apply.
    """
    global _restore_hold_fd
    state = config.paths().state
    if fcntl is not None:
        fd = os.open(state.parent, os.O_RDONLY | os.O_DIRECTORY | _OPEN_FLAGS)
    else:
        # Windows cannot lock a directory descriptor. Leave the sibling lock in place across swaps.
        path = state.with_name(state.name + ".audit-restore.lock")
        if safe_fs.is_link(path):
            raise OSError(errno.ELOOP, f"{path} is a symbolic link")
        fd = os.open(path, os.O_RDWR | os.O_CREAT | _OPEN_FLAGS, FILE_MODE)
    try:
        # Give an active drain up to two seconds to finish before the first backup.
        # A drain invoked by modules apply must still defer immediately.
        deadline = time.monotonic() + 2.0 if restoring else None
        while True:
            try:
                if fcntl is not None:
                    kind = fcntl.LOCK_EX if restoring else fcntl.LOCK_SH
                    fcntl.flock(fd, kind | fcntl.LOCK_NB)
                else:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if deadline is None:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    yield False
                    return
                busy = (errno.EAGAIN, errno.EWOULDBLOCK) if fcntl is not None else (errno.EACCES, errno.EDEADLK)
                if exc.errno not in busy:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.05, remaining))
                if time.monotonic() >= deadline:
                    raise
        if restoring:
            _restore_hold_fd = fd
        yield True
    finally:
        if restoring:
            _restore_hold_fd = None
        os.close(fd)


_MARK_SECONDS = 1.0    # how long a restore tries for its mark while somebody asks about it


def _restore_marks() -> tuple[Path, Path]:
    """The folders a restore locks, both outside what it swaps: the drain gate's, and the program's for the time the
    services are stopped around the gate."""
    return config.paths().state.parent, config.paths().opt


@contextlib.contextmanager
def restore_marked() -> Iterator[None]:
    """Say that a restore runs, from before it stops the services until they are started again. Never refuses."""
    fd = -1
    if fcntl is not None:
        with contextlib.suppress(OSError):
            fd = os.open(_restore_marks()[1], os.O_RDONLY | os.O_DIRECTORY | _OPEN_FLAGS)
            deadline = time.monotonic() + _MARK_SECONDS
            while True:    # a status that asks just now holds it for a moment
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
    try:
        yield
    finally:
        if fd >= 0:
            os.close(fd)


def restore_running() -> bool:
    """True while a restore holds one of its locks. Any account can ask; where it cannot be asked (Windows), False."""
    if fcntl is None:
        return False
    for folder in _restore_marks():
        try:
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | _OPEN_FLAGS)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            pass
        finally:
            os.close(fd)
    return False


def restore_guard():
    """Exclusive, fail-before-swap side of the cross-process drain gate."""
    return _restore_gate(restoring=True)


@contextlib.contextmanager
def lend_restore_hold() -> Iterator[None]:
    """For the apply a restore runs itself: hand it the locked descriptor of `restore_guard` (through `lent_fds`), so
    its `drain_to_files` is let through. Nothing to hand over without a hold, or where the lock is not `fcntl`'s."""
    if _restore_hold_fd is None or fcntl is None:
        yield
        return
    os.environ[_RESTORE_HOLD_ENV] = str(_restore_hold_fd)
    try:
        yield
    finally:
        os.environ.pop(_RESTORE_HOLD_ENV, None)


def lent_fds() -> tuple[int, ...]:
    """The descriptors a command started now must inherit (`lend_restore_hold`)."""
    value = os.environ.get(_RESTORE_HOLD_ENV, "")
    return (int(value),) if value.isdigit() else ()


def _lent_by_restore() -> bool:
    """Whether this process was handed the restore's own hold. The name alone proves nothing: the descriptor must be
    the gated folder's and able to hold it alone, which no other opening of the folder is while the restore does."""
    fds = lent_fds()
    if not fds or fcntl is None:
        return False
    try:
        mine, there = os.fstat(fds[0]), os.stat(config.paths().state.parent)
        if (mine.st_dev, mine.st_ino) != (there.st_dev, there.st_ino):
            return False
        fcntl.flock(fds[0], fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def drain(*, source: Literal["root", "service"] = "service") -> tuple[int, int]:
    """Drain spooled events in order into PostgreSQL via `api.event_append`.

    Returns `(drained_count, broken_count)`.
    - Each file is deleted only after its database transaction commits.
    - `audit.spool_seen` guarantees idempotency across crashes/re-drains.
    - Broken local chains or corrupt files emit a high-severity `audit.spool_broken` event.
    - A file the store refuses for a reason that may pass (a lost transaction, a timeout, a month with no partition
      yet: `errors.is_transient_refusal`) stays where it is, and the drain stops there, so it and the files after it
      are tried again, in order, on the next pass.
    - A file the store refuses for good (a bad kind, value or size) is set aside as `<name>.refused` with an
      `audit.spool_broken` event (reason `refused:<error>`, and the kind), and the drain goes on with the next file.
    - An owner-only kind in the root spool (`_OWNER_SPOOLED_KINDS`) is written by the owner connection.
    """
    if source not in _VALID_SOURCES:
        raise ValueError(f"unknown spool source: {source!r}")

    # Gate the public entry once, including callers that bypass the service scheduler.
    with _restore_gate(restoring=False) as available:
        if not available:
            if source == "service":
                _mark_service_drain_due()
            return (0, 0)
        return _drain_locked(source)


def _drain_locked(source: Literal["root", "service"]) -> tuple[int, int]:
    directory = spool_dir(source)
    guard_spool_buffer("E10", directory)
    if not directory.exists():
        return (0, 0)

    drained_count = 0
    broken_count = 0

    with _drain_lock(directory):
        last_drained, recorded_tail = _read_chain_head(directory)
        files, last_spooled = _chain_snapshot(directory, _list_spool_files(directory), last_drained, recorded_tail)
        tail_missing_only = not files and last_spooled is not None and last_spooled != last_drained
        if not files and not tail_missing_only:
            return (0, 0)

        from . import get as get_store
        from .errors import StoreError, StoreUnavailable, is_transient_refusal
        from .repos import events as events_repo

        store = get_store("helper" if source == "root" else "service")
        expected_prev = last_drained

        for name in files:
            path = directory / name
            try:
                raw = _read_file_bytes(path)
                ev = _parse_spool_xml(raw)
            except Exception as exc:  # noqa: BLE001 - corrupt XML file breaks local chain
                broken_count += 1
                target = _emit_spool_broken(
                    store,
                    source=source,
                    reason=f"corrupt_xml:{type(exc).__name__}",
                    filename=name,
                    expected_prev=expected_prev,
                )
                guard_spool_drain("E10", directory, target)
                _unlink_file(path)
                continue

            payload = _spool_payload(
                spool_id=ev["spool_id_str"],
                at_iso=ev["at_iso"],
                kind=ev["kind"],
                severity=ev["severity"],
                subject=ev["subject"],
                actor=ev["actor"],
                data=ev["data"],
                condition=ev["condition"],
                undo_of=ev["undo_of"],
            )
            computed_hash = _spool_hash(ev["prev_hash"], payload)
            hash_ok = _HEX64_RE.match(ev["hash"]) is not None and ev["hash"] == computed_hash
            link_ok = _HEX64_RE.match(ev["prev_hash"]) is not None and ev["prev_hash"] == expected_prev

            if not hash_ok or not link_ok:
                broken_count += 1
                reason = "hash_mismatch" if not hash_ok else "chain_gap"
                _emit_spool_broken(
                    store,
                    source=source,
                    reason=reason,
                    filename=name,
                    expected_prev=expected_prev,
                    actual_prev=ev["prev_hash"],
                    spool_id=ev["spool_id_str"],
                )

            out_data = dict(ev["data"])
            out_data["spooled"] = "1"
            subj = (ev["subject"]["type"], ev["subject"]["id"], ev["subject"]["name"])
            act = (ev["actor"]["type"], ev["actor"]["id"], ev["actor"]["name"])

            target = None
            try:
                if source == "root" and ev["kind"] in _OWNER_SPOOLED_KINDS and ev["condition"] is None \
                        and ev["undo_of"] is None:
                    with _owner_cursor() as cur:
                        target = _verify_drain(cur, directory)
                        event_id = _append_as_owner(cur, ev, out_data)
                        guard_spool_drain("E10", directory, target)
                else:
                    with _open_drain_tx(store, source) as tx:
                        target = _verify_drain(tx.cur, directory)
                        event_id = events_repo.append_via_api(
                            tx,
                            at=ev["at"],
                            kind=ev["kind"],
                            severity=ev["severity"],
                            subject=subj,
                            actor=act,
                            condition=ev["condition"],
                            undo_of=ev["undo_of"],
                            data=out_data,
                            spool_id=ev["spool_id"],
                        )
                        guard_spool_drain("E10", directory, target)
            except StoreUnavailable:
                raise
            except StoreError as exc:
                refusal = dm.refusal_from(exc)
                if refusal is not None:
                    raise refusal
                if is_transient_refusal(exc):
                    # Refused for now, not for good: this file and the ones after it wait for the next pass.
                    log.warning("audit spool (%s): %s is kept for the next drain: %s", source, name, exc)
                    if source == "service":
                        _mark_service_drain_due()
                    return (drained_count, broken_count)
                # The store refuses this one event: set it aside, record that, and go on with the rest.
                broken_count += 1
                if target is None:
                    raise
                guard_spool_drain("E10", directory, target)
                target = _emit_spool_broken(
                    store,
                    source=source,
                    reason=f"refused:{type(exc).__name__}",
                    filename=name,
                    spool_id=ev["spool_id_str"],
                    kind=ev["kind"],
                )
                retire = _quarantine_file
                event_id = None
            else:
                retire = _unlink_file

            # A diagnostic added while connecting belongs to the next drain. Preserve its
            # tail when advancing our anchor, without mistaking it for a missing file.
            _, current_tail = _read_chain_head(directory)
            if current_tail == recorded_tail:
                current_tail = last_spooled
            if _HEX64_RE.fullmatch(ev["hash"]):
                _write_chain_head(directory, last_drained_hash=expected_prev,
                                  last_spooled_hash=current_tail or ev["hash"], target=target,
                                  pending_file=name, pending_hash=ev["hash"])
            guard_spool_drain("E10", directory, target)
            retire(path)
            # Advance the chain anchor past this file either way.
            if event_id is not None:
                drained_count += 1
            if _HEX64_RE.match(ev["hash"]):
                expected_prev = ev["hash"]
                _write_chain_head(
                    directory,
                    last_drained_hash=expected_prev,
                    last_spooled_hash=current_tail or expected_prev,
                    target=target,
                )

        if last_spooled is not None and expected_prev != last_spooled:
            broken_count += 1
            target = _emit_spool_broken(
                store,
                source=source,
                reason="tail_missing",
                expected_prev=last_spooled,
                actual_prev=expected_prev,
            )
            guard_spool_drain("E10", directory, target)
            _, current_tail = _read_chain_head(directory)
            _write_chain_head(
                directory,
                target=target,
                last_drained_hash=last_spooled,
                last_spooled_hash=last_spooled if current_tail == recorded_tail else current_tail or last_spooled,
            )

    return (drained_count, broken_count)


def _give_back(directory: Path) -> None:
    """Root took from the service's spool: its lock and chain head stay the spool owner's."""
    if os.name == "nt" or os.geteuid() != 0:
        return
    owner = os.stat(directory)
    for name in (LOCK_FILENAME, HEAD_FILENAME):
        with contextlib.suppress(FileNotFoundError):
            os.chown(directory / name, owner.st_uid, owner.st_gid, follow_symlinks=False)


def _file_once(store: Any, key: str, events_of_file: list[dict]) -> None:
    """Write the events of one spool file to the event files. A run cut between the write and the file's retirement
    finds them there: the note holds the lowest id they can have, so an older equal event does not count."""
    from ... import event_sink
    from ...events.schema import _same
    from . import event_import

    note = store.read_note(CARRY_NOTE)
    if note is not None and note.get("file") == key:
        since = int(note.get("next", "0"))    # the lowest id an earlier run can have given
        held = {_same(e) for e in event_import._read_all_file_events(store) if e["id"] >= since}
    else:
        held = set()
        store.write_note(CARRY_NOTE, ET.Element("spool-carry", {"file": key, "next": str(store.last_id() + 1)}))
    for ev in events_of_file:
        if _same(ev) not in held:
            if event_kinds.is_security(ev["kind"]):
                event_sink.record_chain_start(store, ev["kind"])
            store._commit(ev)


def _broken_for_files(store: Any, source: str, name: str, reason: str, at: datetime) -> dict:
    return store._prepare("audit.spool_broken", "hub", "hub", {"source": source, "file": name, "reason": reason},
                          "bad", None, at)


_FILES_BATCH = 25    # spool files drain_to_files takes before it gives the spool locks back to the writers
_FILES_PAUSE_S = 0.05    # how long it then leaves them free, so a waiting writer gets its turn


def drain_to_files() -> int:
    """After the switch off's carry (root): the events waiting in both spools go to the event files, each spool in its
    chain's order and the two by their times, chained and once. A break in a spool's chain is recorded as the database
    drain records it; a file that cannot be taken is set aside as `<name>.refused`. Returns the events written.

    The spool locks are given back after every batch. Once as many files as waited at the start are taken, what
    writers added meanwhile goes in one last hold, so the pass ends."""
    from ... import events

    store = events.EventStore()
    taken = 0    # events written from the spools
    with _restore_gate(restoring=False) as available:
        if not available and not _lent_by_restore():
            raise OSError("a restore holds the audit spools; run the apply again")
        waiting = sum(len(_list_spool_files(d)) for d in map(spool_dir, _VALID_SOURCES) if d.exists())    # at the start
        handled = 0    # files the batches so far took, at least
        while True:
            written, finished = _batch_to_files(store, _FILES_BATCH if handled < waiting else None)
            taken += written
            if finished:
                return taken
            handled += _FILES_BATCH
            time.sleep(_FILES_PAUSE_S)


def _batch_to_files(store: Any, limit: int | None) -> tuple[int, bool]:
    """One hold of the spool locks: the oldest `limit` waiting files (None: all) to the event files. Returns the events
    written and whether nothing is left."""
    from ... import events

    taken = 0    # events written from the spools
    with contextlib.ExitStack() as locks:
        lanes = []    # per spool, in chain order: (time, source, folder, file name, parsed event or None)
        chains = {}    # per source: [folder, hash of the last file taken, the spool's recorded tail]
        for source in _VALID_SOURCES:
            directory = spool_dir(source)
            if not directory.exists():
                continue
            locks.enter_context(_drain_lock(directory))
            _give_back(directory)
            last_drained, recorded = _read_chain_head(directory)
            files, tail = _chain_snapshot(directory, _list_spool_files(directory), last_drained, recorded)
            chains[source] = [directory, last_drained, tail]
            lane = []
            for name in files:
                try:
                    ev = _parse_spool_xml(_read_file_bytes(directory / name))
                    at = ev["at"]
                except Exception:  # noqa: BLE001 - a corrupt file is reported and set aside below
                    ev, at = None, datetime.fromtimestamp(os.lstat(directory / name).st_mtime, timezone.utc)
                lane.append((at, source, name, ev))
            lanes.append(lane)

        total = sum(map(len, lanes))    # files waiting under this hold
        merged = heapq.merge(*lanes, key=lambda item: item[0])
        for number, (at, source, name, ev) in enumerate(merged, 1):
            directory, expected_prev, tail = chains[source]
            path = directory / name
            found = []    # what this file puts into the event files
            refused = ev is None    # set aside instead of removed
            digest = ""    # the file's own hash, when it has a usable one
            if ev is None:
                found.append(_broken_for_files(store, source, name, "corrupt_xml", at))
            else:
                digest = ev["hash"] if _HEX64_RE.fullmatch(ev["hash"]) else ""
                payload = _spool_payload(spool_id=ev["spool_id_str"], **{k: ev[k] for k in (
                    "at_iso", "kind", "severity", "subject", "actor", "data", "condition", "undo_of")})
                hash_ok = bool(digest) and digest == _spool_hash(ev["prev_hash"], payload)
                if not hash_ok or ev["prev_hash"] != expected_prev:
                    found.append(_broken_for_files(store, source, name,
                                                   "chain_gap" if hash_ok else "hash_mismatch", at))
                try:
                    found.append(_as_filed(store, ev, at))
                    taken += 1
                except events.EventError as exc:
                    log.error("audit spool (%s): %s cannot be written to the event files: %s", source, name, exc)
                    found.append(_broken_for_files(store, source, name, "refused:EventError", at))
                    refused = True
            _file_once(store, f"{source}/{name}", found)
            if digest:
                _write_chain_head(directory, last_drained_hash=expected_prev, last_spooled_hash=tail or digest,
                                  target=None, pending_file=name, pending_hash=digest, retire=True)
            (_quarantine_file if refused else _unlink_file)(path)
            if digest:
                chains[source][1] = digest
                _write_chain_head(directory, last_drained_hash=digest, last_spooled_hash=tail or digest, target=None)
            _give_back(directory)
            # only behind a file with a hash of its own: the next batch starts its chain from there
            if limit is not None and digest and limit <= number < total:
                return taken, False

        for source, (directory, expected_prev, tail) in chains.items():
            if tail is None or tail == expected_prev:
                continue
            at = datetime.fromtimestamp(os.lstat(directory / HEAD_FILENAME).st_mtime, timezone.utc)
            _file_once(store, f"{source}/{tail}", [_broken_for_files(store, source, "", "tail_missing", at)])
            _write_chain_head(directory, last_drained_hash=tail, last_spooled_hash=tail, target=None)
            _give_back(directory)
    return taken, True


def _as_filed(store: Any, ev: dict[str, Any], at: datetime) -> dict:
    """A parsed spool file as the event the event files take."""
    out = store._prepare(ev["kind"], ev["subject"], ev["actor"], ev["data"], ev["severity"],
                         "spooled", at, ev["undo_of"])    # the key is replaced on the next line
    out["condition"] = dict(zip(("key", "state"), ev["condition"])) if ev["condition"] else None
    return out


def taken_to_files(carried: dict[str, bytes], directory: Path) -> set[str]:
    """Of the files a restore carried back into `directory`, those its own apply has since taken with `drain_to_files`:
    gone with their event in the event files, or set aside under the refused name with the same bytes; and then the
    chain head it moved. A file that is missing any other way is not named."""
    from ... import events
    from ...events.schema import _same
    from . import event_import

    left = set(os.listdir(directory)) if carried and directory.exists() else set()    # names in the live spool
    gone = [name for name in carried if _SPOOL_FILE_RE.match(name) and name not in left]
    if not gone:
        return set()
    store = events.EventStore()
    held = {_same(e) for e in event_import._read_all_file_events(store)}    # what the event files have
    taken: set[str] = set()    # the carried names accounted for
    for name in gone:
        aside = directory / (name + REFUSED_SUFFIX)
        try:
            if aside.name in left and _read_file_bytes(aside) == carried[name]:
                taken.add(name)
                continue
            ev = _parse_spool_xml(carried[name])
            if _same(_as_filed(store, ev, ev["at"])) in held:
                taken.add(name)
        except (ValueError, DefusedXmlException, ET.ParseError, events.EventError):
            pass    # not shown to be carried
    if taken:
        taken.add(HEAD_FILENAME)
    return taken


def backlog_count(*, source: Literal["root", "service", "all"] = "all") -> int:
    """Return the count of spooled XML files waiting to drain for `source`."""
    if source == "all":
        return backlog_count(source="root") + backlog_count(source="service")
    if source not in _VALID_SOURCES:
        raise ValueError(f"unknown spool source: {source!r}")
    return len(_list_spool_files(spool_dir(source)))


def refused_count(*, source: Literal["root", "service", "all"] = "all") -> int:
    """Return the count of spool files the store refused for good, set aside as `<name>.refused` for `source`: events
    that never reached the trail, kept for the operator (Checks names them)."""
    if source == "all":
        return refused_count(source="root") + refused_count(source="service")
    if source not in _VALID_SOURCES:
        raise ValueError(f"unknown spool source: {source!r}")
    directory = spool_dir(source)
    try:
        names = safe_fs.listdir(directory) if safe_fs.supported() else os.listdir(directory)
    except (FileNotFoundError, PermissionError, OSError):
        return 0
    return sum(1 for n in names if n.endswith(REFUSED_SUFFIX))


def _mark_service_drain_due() -> None:
    global _service_drain_due
    _service_drain_due = True


def drain_service_spool() -> tuple[int, int]:
    """Drain the service's own spool now, in this thread (the scheduler's tick). One drain at a time: while one is
    running this returns `(0, 0)`. A drain that fails leaves the spool due, so the next write or tick tries again."""
    global _service_drain_due
    if not _service_drain_lock.acquire(blocking=False):
        return (0, 0)
    try:
        _service_drain_due = False
        try:
            return drain(source="service")
        except BaseException:
            _service_drain_due = True
            raise
    finally:
        _service_drain_lock.release()


def _service_drain_worker() -> None:
    try:
        drained, broken = drain_service_spool()
        if drained or broken:
            log.info("audit spool (service): drained %d event(s), %d broken", drained, broken)
    except Exception as exc:  # noqa: BLE001 - the spool stays due; the next write or tick tries again
        log.warning("audit spool (service) could not be drained: %s", exc)


def after_service_write() -> None:
    """A write of the service reached the database: when its spool may hold events (spooled while the store was
    unreachable, or left from before this process started), drain it in the background. Never raises."""
    global _service_drain_due, _service_drain_thread
    if not _service_drain_due or _service_drain_lock.locked():
        return
    _service_drain_due = False          # one worker per due spool, however many writes end meanwhile
    try:
        worker = threading.Thread(target=_service_drain_worker, name="spoolwarden-audit-spool", daemon=True)
        _service_drain_thread = worker
        worker.start()
    except Exception:  # noqa: BLE001 - the spool stays due
        _service_drain_due = True
