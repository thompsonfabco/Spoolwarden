"""Disjoint credential and offline submission journal store for companion job submissions.

Uses `submit_token.bin` (DPAPI with separate entropy on Windows, 0600 on POSIX) and
`submit-queue/` under the companion data directory. Never reads or modifies preset
sync files (`token.bin`, `user_session.bin`, `state.json`, `config.json`).
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from . import store

SUBMIT_ENTROPY = b"filament-kit-submit"  # separate DPAPI entropy so submit tokens are isolated from preset tokens
EXPIRY_DAYS = 30  # maximum age of an offline admission context before reconciliation is required
EXPIRY_SECONDS = EXPIRY_DAYS * 86400  # 30-day expiry window in seconds
DEFAULT_QUEUE_MAX_ITEMS = 64  # default maximum number of queued submission items
DEFAULT_QUEUE_MAX_BYTES = 512 * 1024 * 1024  # default 512 MiB staging quota for offline submissions
JOURNAL_LOCK = "journal.lock"  # file in submit-queue/ whose lock serialises every journal change across processes
JOURNAL_LOCK_WAIT = 60.0  # seconds a queue command waits for another one's journal change before it gives up
UPLOADS_FILE = "uploads.json"  # in submit-queue/: the uploads at the Hub of contents that are not queued yet
ALREADY_SENDING = "this file is already being sent by another PC Sync command"  # said by the second one

IMMUTABLE_IDENTITY_FIELDS = (
    "artifact_sha256",
    "idempotency_key",
    "admission_context_id",
    "admission_epoch",
    "request_digest",
)  # identity fields that must never be mutated after journal creation

VALID_STATUSES = frozenset({
    "pending",
    "uploading",
    "uploaded",
    "submitted",
    "reconciliation_required",
    "superseded",
    "failed",
})  # allowed lifecycle states for a queued submission record
VALID_DESTINATION_KINDS = frozenset({"hub", "pool", "printer"})  # allowed destination target kinds for retries


class QuotaExceeded(Exception):
    """Raised when staging an offline submission would exceed the local queue quota."""


class QueueTrouble(OSError):
    """journal.json, uploads.json or their lock cannot be read or written; the text names the file."""


class JournalBusy(QueueTrouble):
    """Raised when another queue command held the journal for longer than JOURNAL_LOCK_WAIT."""


class WatchRunning(Exception):
    """Another watch holds this folder for this pairing."""


class AlreadySending(Exception):
    """Another process is sending this content."""


class ImmutableRecordError(ValueError):
    """Raised when code attempts to mutate an immutable submission identity field."""


@dataclass(frozen=True)
class SubmitDirs:
    """Filesystem paths for companion submission credentials, config, and offline queue."""

    base: Path  # root data directory (e.g. AppDirs.base)
    config: Path  # companion submit Hub config (submit_config.json)
    token: Path  # encrypted/0600 submit service-account token (submit_token.bin)
    queue_dir: Path  # root of the offline submission queue (submit-queue/)
    staged_dir: Path  # directory holding atomically staged artifact copies
    journal_file: Path  # JSON journal of immutable submission records

    @classmethod
    def from_base(cls, base: Path | store.AppDirs) -> "SubmitDirs":
        """Build SubmitDirs from a Path or existing store.AppDirs without touching preset files."""
        root = base.base if isinstance(base, store.AppDirs) else Path(base)
        qdir = root / "submit-queue"
        return cls(
            base=root,
            config=root / "submit_config.json",
            token=root / "submit_token.bin",
            queue_dir=qdir,
            staged_dir=qdir / "staged",
            journal_file=qdir / "journal.json",
        )

    def ensure(self) -> None:
        """Create queue and staging directories with owner-only permissions on POSIX."""
        store.win_long_path(self.base).mkdir(parents=True, exist_ok=True)
        store.win_long_path(self.queue_dir).mkdir(parents=True, exist_ok=True)
        store.win_long_path(self.staged_dir).mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            for path in (self.base, self.queue_dir, self.staged_dir):
                if (store.win_long_path(path).stat().st_mode & 0o777) != 0o700:
                    os.chmod(store.win_long_path(path), 0o700)


@dataclass
class SubmitRecord:
    """Immutable-identity submission journal entry."""

    queue_id: str  # unique local queue entry UUID
    artifact_path: str  # original source file path provided by the user or watcher
    staged_path: str  # atomically staged artifact path inside submit-queue/staged/
    filename: str  # sanitized basename of the submitted artifact
    size_bytes: int  # exact byte length of the staged artifact
    artifact_sha256: str  # immutable SHA-256 hex digest of the artifact bytes
    idempotency_key: str  # immutable UUID idempotency key bound to this submission
    admission_context_id: str  # immutable server-issued admission context UUID
    admission_epoch: str  # immutable server admission epoch UUID
    request_digest: str  # immutable SHA-256 digest of the canonical submission request
    project_id: str  # target production project identifier
    destination: str  # target pool_id, printer_id, or 'hub'
    context_issued_at: str  # ISO-8601 UTC timestamp when the server issued the context
    status: str = "pending"  # current lifecycle status
    artifact_id: str | None = None  # server-assigned artifact UUID after finalize
    job_id: str | None = None  # server-assigned job UUID after admission
    reconciliation_id: str | None = None  # server reconciliation UUID on 409 conflict
    last_error: str | None = None  # last non-secret error code; the Hub's words, if any, follow ": "
    created_at: str = ""  # ISO-8601 UTC creation timestamp
    updated_at: str = ""  # ISO-8601 UTC last-update timestamp
    attempts: int = 0  # number of submission attempts made
    destination_kind: str = "hub"  # target kind ('hub', 'pool', or 'printer') for routing retries


def utc_now_iso(now: float | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string."""
    ts = datetime.datetime.now(datetime.timezone.utc) if now is None else datetime.datetime.fromtimestamp(
        float(now), datetime.timezone.utc
    )
    return ts.isoformat().replace("+00:00", "Z")


def parse_iso_utc(value: str) -> float:
    """Parse an ISO-8601 timestamp string into a UTC POSIX timestamp."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def is_expired(record: SubmitRecord, now: float | None = None) -> bool:
    """Return True when the record's server context_issued_at is older than 30 days."""
    current = datetime.datetime.now(datetime.timezone.utc).timestamp() if now is None else float(now)
    issued = parse_iso_utc(record.context_issued_at)
    return (current - issued) > EXPIRY_SECONDS


def compute_request_digest(
    *,
    artifact_sha256: str,
    project_id: str,
    destination: str,
    destination_kind: str = "hub",
    idempotency_key: str,
    admission_context_id: str,
    admission_epoch: str,
) -> str:
    """Compute a deterministic SHA-256 digest over all immutable submission parameters."""
    canonical = {
        "admission_context_id": admission_context_id,
        "admission_epoch": admission_epoch,
        "artifact_sha256": artifact_sha256.lower(),
        "destination": destination,
        "destination_kind": destination_kind,
        "idempotency_key": idempotency_key,
        "project_id": project_id,
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path: Path) -> tuple[str, int]:
    """Return (sha256_hex, size_bytes) for a file on disk."""
    h = hashlib.sha256()
    total = 0
    with open(store.win_long_path(path), "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def save_submit_token(dirs: SubmitDirs, token: str) -> None:
    """Persist the companion submit token using DPAPI on Windows or 0600 on POSIX."""
    if not token or not token.isascii() or any(ch.isspace() for ch in token):
        raise ValueError("invalid submit token")
    dirs.ensure()
    raw = token.encode("utf-8")
    protected = store._dpapi_protect(raw, SUBMIT_ENTROPY) if sys.platform == "win32" else raw
    store._write_atomic(dirs.token, protected, mode=0o600)


def load_submit_token(dirs: SubmitDirs) -> str | None:
    """Load the companion submit token, or None if missing or undecryptable."""
    try:
        raw = store.win_long_path(dirs.token).read_bytes()
    except FileNotFoundError:
        return None
    if sys.platform == "win32":
        try:
            raw = store._dpapi_unprotect(raw, SUBMIT_ENTROPY)
        except OSError:
            return None
    try:
        token = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return token or None


def clear_submit_token(dirs: SubmitDirs) -> None:
    """Delete the stored companion submit token."""
    store.win_long_path(dirs.token).unlink(missing_ok=True)


def save_submit_config(dirs: SubmitDirs, cfg: dict) -> None:
    """Persist companion submit connection configuration atomically (never stores tokens)."""
    dirs.ensure()
    sanitized = {k: v for k, v in cfg.items() if k != "token"}
    raw = json.dumps(sanitized, sort_keys=True, indent=2).encode("utf-8")
    store._write_atomic(dirs.config, raw, mode=0o600)


def load_submit_config(dirs: SubmitDirs) -> dict:
    """Load companion submit connection configuration, or {} when absent."""
    with _trouble(dirs.config):
        try:
            raw = store.win_long_path(dirs.config).read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("submit_config.json must be a JSON object")
        return data


def wall() -> float:
    """The time of day, for the ages of remembered uploads."""
    return time.time()


def _advice(path: Path, damaged: bool) -> str:
    """What the owner does about a queue file in trouble."""
    if not damaged:
        return "Close the program that holds it, let this user read and write it, or move away what is in its place."
    if path.name == UPLOADS_FILE:
        return "Delete it; an unfinished upload at the Hub expires by itself."
    if path.name == "submit_config.json":
        return "Run 'spoolwarden-sync submit-enroll' again."
    return ("Move it away. The jobs it listed are then forgotten on this PC: see on the Hub what was ordered before "
            "you queue a file again.")


@contextlib.contextmanager
def _trouble(path: Path):
    """Any failure to read or write a queue file becomes one QueueTrouble that names it."""
    try:
        yield
    except QueueTrouble:
        raise
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        damaged = not isinstance(exc, OSError)
        # without a temporary file's name: the same trouble reads the same
        why = "it is damaged" if damaged else exc.strerror or "it cannot be used"
        raise QueueTrouble(f"{path}: {why}. {_advice(path, damaged)}") from None


def _still_there(f, path: Path) -> bool:
    """True when the open lock file is still the one at `path` (its last holder may have removed it)."""
    try:
        return os.fstat(f.fileno()).st_ino == os.stat(store.win_long_path(path)).st_ino
    except FileNotFoundError:
        return False


@contextlib.contextmanager
def _file_lock(path: Path, wait: float, busy: Exception):
    """Hold the lock on `path`; raises `busy` when another holder keeps it longer than `wait` seconds."""
    deadline = time.monotonic() + wait
    if sys.platform == "win32":
        import msvcrt
    else:
        import fcntl
    while True:
        with _trouble(path):
            f = store.when_free(lambda: open(store.win_long_path(path), "a+b"))
        try:
            if sys.platform == "win32":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            if time.monotonic() >= deadline:
                raise busy from None
            time.sleep(0.02)
            continue
        if sys.platform == "win32" or _still_there(f, path):
            break
        f.close()
    try:
        try:
            yield
        finally:
            if sys.platform == "win32":
                f.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    finally:
        f.close()


@contextlib.contextmanager
def _journal_lock(dirs: SubmitDirs):
    """Hold the queue's journal lock: two queue commands (`submit-queue watch` beside `submit --queue-offline`, say)
    each load, change and save journal.json, and without it the later save drops the other's change (RTA-X0105).
    Waits up to JOURNAL_LOCK_WAIT for the other command, then raises JournalBusy. Not reentrant."""
    with _trouble(dirs.queue_dir):
        dirs.ensure()
    with _file_lock(dirs.queue_dir / JOURNAL_LOCK, JOURNAL_LOCK_WAIT,
                    JournalBusy(f"{dirs.queue_dir / JOURNAL_LOCK}: another submit-queue command is still "
                            "changing the queue; try again when it has ended.")):
        yield


@contextlib.contextmanager
def watch_lock(dirs: SubmitDirs, folder: Path, account: str):
    """One watch for each folder and pairing: WatchRunning while another one holds it."""
    where = os.path.normcase(os.path.realpath(folder))
    name = hashlib.sha256(f"{account}\n{where}".encode("utf-8", "surrogatepass")).hexdigest()[:16]
    with _trouble(dirs.queue_dir):
        dirs.ensure()
    with _file_lock(dirs.queue_dir / f"watch-{name}.lock", 0.0, WatchRunning()):
        yield


@contextlib.contextmanager
def content_lock(dirs: SubmitDirs, account: str, sha256: str, project: str):
    """One process at a time sends one content of one pairing and project: AlreadySending while another one does."""
    name = hashlib.sha256(f"{account}\n{sha256}\n{project}".encode("utf-8", "surrogatepass")).hexdigest()[:24]
    path = dirs.queue_dir / f"send-{name}.lock"
    with _trouble(dirs.queue_dir):
        dirs.ensure()
    with _file_lock(path, 0.0, AlreadySending(ALREADY_SENDING)):
        try:
            yield
        finally:
            if sys.platform != "win32":  # removed while held: a taker sees that and opens the new one
                with contextlib.suppress(OSError):
                    store.win_long_path(path).unlink()
    if sys.platform == "win32":  # refused while another process has it open, which then keeps it
        with contextlib.suppress(OSError):
            store.when_free(store.win_long_path(path).unlink)


def _load_journal_raw(dirs: SubmitDirs) -> list[dict]:
    with _trouble(dirs.journal_file):
        try:
            raw = store.win_long_path(dirs.journal_file).read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        data = json.loads(raw)
        if not isinstance(data, list):
            raise ValueError("submit journal must be a JSON array")
        return data


def _save_journal_raw(dirs: SubmitDirs, items: list[dict]) -> None:
    with _trouble(dirs.journal_file):
        dirs.ensure()
        raw = json.dumps(items, sort_keys=True, indent=2).encode("utf-8")
        store._write_atomic(dirs.journal_file, raw, mode=0o600)


def list_records(dirs: SubmitDirs) -> list[SubmitRecord]:
    """Return all submission records from the local journal."""
    with _journal_lock(dirs), _trouble(dirs.journal_file):
        return [SubmitRecord(**row) for row in _load_journal_raw(dirs)]


def get_record(dirs: SubmitDirs, queue_id: str) -> SubmitRecord | None:
    """Return a single submission record by queue_id, or None."""
    for rec in list_records(dirs):
        if rec.queue_id == queue_id:
            return rec
    return None


def load_uploads(dirs: SubmitDirs) -> list[dict]:
    """The uploads of contents not yet queued, one for each account, sha256 and project: upload_id ("" while one is
    about to be made), offset, artifact_id once stored, made and asked (times of day), context (the admission context
    or the key it is asked with) and refused (the destination the Hub does not take it for)."""
    with _journal_lock(dirs):
        return _load_uploads_raw(dirs)


def _load_uploads_raw(dirs: SubmitDirs) -> list[dict]:
    path = dirs.queue_dir / UPLOADS_FILE
    with _trouble(path):
        try:
            data = json.loads(store.win_long_path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        if not isinstance(data, list):
            raise ValueError("it is not a JSON array")
        return [row for row in data if isinstance(row, dict)]


def _save_uploads_raw(dirs: SubmitDirs, rows: list[dict]) -> None:
    path = dirs.queue_dir / UPLOADS_FILE
    with _trouble(path):
        store._write_atomic(path, json.dumps(rows, sort_keys=True, indent=2).encode("utf-8"), mode=0o600)


def _upload_of(row: dict) -> tuple:
    return row.get("account"), row.get("sha256"), row.get("project")


def find_upload(dirs: SubmitDirs, account: str, sha256: str, project: str) -> dict | None:
    """The upload of one content in one project by one pairing, or None."""
    return next((r for r in load_uploads(dirs) if _upload_of(r) == (account, sha256, project)), None)


def put_upload(dirs: SubmitDirs, entry: dict) -> None:
    """Remember one upload, in place of the one for the same content, project and pairing."""
    with _journal_lock(dirs):
        rows = [r for r in _load_uploads_raw(dirs) if _upload_of(r) != _upload_of(entry)]
        _save_uploads_raw(dirs, [*rows, entry])


def drop_upload(dirs: SubmitDirs, account: str, sha256: str, project: str) -> None:
    """Forget the upload of one content."""
    with _journal_lock(dirs):
        rows = _load_uploads_raw(dirs)
        kept = [r for r in rows if _upload_of(r) != (account, sha256, project)]
        if len(kept) != len(rows):
            _save_uploads_raw(dirs, kept)


def patch_upload(dirs: SubmitDirs, account: str, sha256: str, project: str, **fields: object) -> None:
    """Change some fields of one remembered upload, if it is still there."""
    with _journal_lock(dirs):
        rows = _load_uploads_raw(dirs)
        for row in rows:
            if _upload_of(row) == (account, sha256, project):
                row.update(fields)
                _save_uploads_raw(dirs, rows)
                return


def drop_used_uploads(dirs: SubmitDirs) -> None:
    """Forget uploads whose context a queued item already uses (a kill left the row): the next order gets its own."""
    with _journal_lock(dirs):
        rows = _load_uploads_raw(dirs)
        with _trouble(dirs.journal_file):
            used = {str(item.get("admission_context_id")) for item in _load_journal_raw(dirs)
                    if isinstance(item, dict)}
        kept = [r for r in rows if not (isinstance(r.get("context"), dict)
                                        and str(r["context"].get("admission_context_id")) in used)]
        if len(kept) != len(rows):
            _save_uploads_raw(dirs, kept)


def check_room(dirs: SubmitDirs, size_bytes: int, max_items: int = DEFAULT_QUEUE_MAX_ITEMS,
               max_bytes: int = DEFAULT_QUEUE_MAX_BYTES) -> None:
    """Asked before a file is sent: QuotaExceeded when the queue has no room for one of this size, QueueTrouble when
    the journal cannot be written (it is written back as it is)."""
    _check_quota(list_records(dirs), size_bytes, max_items, max_bytes)
    with _journal_lock(dirs):
        _save_journal_raw(dirs, _load_journal_raw(dirs))


def _check_quota(records: list[SubmitRecord], size_bytes: int, max_items: int, max_bytes: int) -> None:
    active_items = [r for r in records if r.status not in ("submitted", "superseded")]
    if len(active_items) >= max_items:
        raise QuotaExceeded(f"submit queue item quota exceeded ({max_items})")
    if sum(r.size_bytes for r in active_items) + size_bytes > max_bytes:
        raise QuotaExceeded(f"submit queue byte quota exceeded ({max_bytes} bytes)")


def _stage_artifact_atomic(src: Path, dest: Path) -> None:
    """Copy src into a temporary file next to dest, fsync, chmod 0600, and atomically replace dest."""
    store.win_long_path(dest.parent).mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".part", dir=store.win_long_path(dest.parent, tree=True))
    try:
        with os.fdopen(fd, "wb") as out_fh, open(store.win_long_path(src), "rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh, 1024 * 1024)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        if sys.platform != "win32":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, store.win_long_path(dest))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def drop_copy(dirs: SubmitDirs, rec: SubmitRecord) -> None:
    """Delete the queue's own copy of one item. The row stays, and the file it was copied from is never touched."""
    name = Path(rec.staged_path).name
    if name.startswith(f"{rec.queue_id}_"):  # only a name this queue made, in its own folder
        with contextlib.suppress(OSError):  # held by another program: a later round deletes it
            store.win_long_path(dirs.staged_dir / name).unlink()


def drop_sent_copies(dirs: SubmitDirs, records: list[SubmitRecord]) -> None:
    """Delete the copies of the items that were sent, and of replaced or removed ones whose content the Hub has;
    also those an older version kept."""
    for rec in records:
        if rec.status == "submitted" or (rec.status == "superseded" and rec.artifact_id):
            drop_copy(dirs, rec)


def stage_submission(
    dirs: SubmitDirs,
    source_path: Path,
    *,
    artifact_sha256: str,
    size_bytes: int,
    idempotency_key: str,
    admission_context_id: str,
    admission_epoch: str,
    context_issued_at: str,
    project_id: str = "",
    destination: str = "hub",
    destination_kind: str = "hub",
    max_items: int = DEFAULT_QUEUE_MAX_ITEMS,
    max_bytes: int = DEFAULT_QUEUE_MAX_BYTES,
    artifact_id: str | None = None,
    now: float | None = None,
    once: bool = False,
    artifact_path: str = "",
    replaces: str = "",
) -> SubmitRecord:
    """Atomically stage an artifact copy and append an immutable journal entry. With `once`, an item still open for the
    same content, project and destination is returned instead: looked for under the lock that appends.

    `artifact_path` is the user's file when `source_path` is not it. The item `replaces` names is marked superseded in
    the write that appends the new one, after the new copy is made."""
    if destination_kind not in VALID_DESTINATION_KINDS:
        raise ValueError(f"invalid destination_kind {destination_kind!r}")
    dirs.ensure()
    with _journal_lock(dirs):   # quota check, staging and append are one step against other queue commands
        if once:
            with _trouble(dirs.journal_file):
                for row in _load_journal_raw(dirs):
                    rec = SubmitRecord(**row)
                    if (rec.status not in ("submitted", "superseded") and rec.destination == destination
                            and rec.artifact_sha256 == artifact_sha256.lower() and rec.project_id == project_id):
                        return rec
        return _stage_locked(dirs, source_path, artifact_sha256=artifact_sha256, size_bytes=size_bytes,
                             idempotency_key=idempotency_key, admission_context_id=admission_context_id,
                             admission_epoch=admission_epoch, context_issued_at=context_issued_at,
                             project_id=project_id, destination=destination, destination_kind=destination_kind,
                             max_items=max_items, max_bytes=max_bytes, artifact_id=artifact_id, now=now,
                             artifact_path=artifact_path, replaces=replaces)


def _stage_locked(dirs: SubmitDirs, source_path: Path, *, artifact_sha256: str, size_bytes: int, idempotency_key: str,
                  admission_context_id: str, admission_epoch: str, context_issued_at: str, project_id: str,
                  destination: str, destination_kind: str, max_items: int, max_bytes: int,
                  artifact_id: str | None, now: float | None, artifact_path: str, replaces: str) -> SubmitRecord:
    """stage_submission's work; the caller holds the journal lock."""
    records = [SubmitRecord(**row) for row in _load_journal_raw(dirs)]
    _check_quota([r for r in records if r.queue_id != replaces], size_bytes, max_items, max_bytes)

    queue_id = str(uuid.uuid4())
    safe_name = Path(source_path).name
    staged_file = dirs.staged_dir / f"{queue_id}_{safe_name}"
    _stage_artifact_atomic(source_path, staged_file)

    digest = compute_request_digest(
        artifact_sha256=artifact_sha256,
        project_id=project_id,
        destination=destination,
        destination_kind=destination_kind,
        idempotency_key=idempotency_key,
        admission_context_id=admission_context_id,
        admission_epoch=admission_epoch,
    )
    ts = utc_now_iso(now)
    record = SubmitRecord(
        queue_id=queue_id,
        artifact_path=artifact_path or str(Path(source_path).absolute()),  # read again from any folder
        staged_path=str(staged_file),
        filename=safe_name,
        size_bytes=size_bytes,
        artifact_sha256=artifact_sha256.lower(),
        idempotency_key=idempotency_key,
        admission_context_id=admission_context_id,
        admission_epoch=admission_epoch,
        request_digest=digest,
        project_id=project_id,
        destination=destination,
        context_issued_at=context_issued_at,
        status="pending",
        created_at=ts,
        updated_at=ts,
        attempts=0,
        destination_kind=destination_kind,
        artifact_id=artifact_id,
    )
    rows = _load_journal_raw(dirs)
    for row in rows:
        if row.get("queue_id") == replaces:  # its artifact_id lets a later round delete a copy that stayed
            row.update(status="superseded", artifact_id=row.get("artifact_id") or artifact_id, updated_at=ts)
    rows.append(asdict(record))
    try:
        _save_journal_raw(dirs, rows)
    except OSError:  # no item, so no staged copy either
        with contextlib.suppress(OSError):
            store.win_long_path(staged_file).unlink()
        raise
    return record


def update_record(
    dirs: SubmitDirs,
    queue_id: str,
    mutator: Callable[[SubmitRecord], None],
    *,
    now: float | None = None,
) -> SubmitRecord:
    """Update mutable lifecycle fields on a journal record while enforcing identity immutability."""
    with _journal_lock(dirs):
        return _update_locked(dirs, queue_id, mutator, now)


def _update_locked(dirs: SubmitDirs, queue_id: str, mutator: Callable[[SubmitRecord], None],
                   now: float | None) -> SubmitRecord:
    """update_record's work; the caller holds the journal lock."""
    rows = _load_journal_raw(dirs)
    for idx, row in enumerate(rows):
        if row.get("queue_id") != queue_id:
            continue
        before = SubmitRecord(**row)
        after = SubmitRecord(**row)
        mutator(after)
        if before.status == "superseded" and after.status != "submitted":  # a send that ended late reopens nothing
            after.status = "superseded"
        for field_name in IMMUTABLE_IDENTITY_FIELDS:
            if getattr(after, field_name) != getattr(before, field_name):
                raise ImmutableRecordError(f"cannot mutate immutable field {field_name}")
        if after.status not in VALID_STATUSES:
            raise ValueError(f"invalid status {after.status!r}")
        after.updated_at = utc_now_iso(now)
        rows[idx] = asdict(after)
        _save_journal_raw(dirs, rows)
        return after
    raise KeyError(f"unknown queue_id {queue_id}")
