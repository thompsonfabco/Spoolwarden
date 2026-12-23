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
UPLOADS_FILE = "uploads.json"  # in submit-queue/: the uploads begun at the Hub for files that are not queued yet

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


class JournalBusy(OSError):
    """Raised when another queue command held the journal for longer than JOURNAL_LOCK_WAIT."""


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
    try:
        raw = store.win_long_path(dirs.config).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("submit_config.json must be a JSON object")
    return data


@contextlib.contextmanager
def _journal_lock(dirs: SubmitDirs):
    """Hold the queue's journal lock: two queue commands (`submit-queue watch` beside `submit --queue-offline`, say)
    each load, change and save journal.json, and without it the later save drops the other's change (RTA-X0105).
    Waits up to JOURNAL_LOCK_WAIT for the other command, then raises JournalBusy. Not reentrant."""
    dirs.ensure()
    f = open(store.win_long_path(dirs.queue_dir / JOURNAL_LOCK), "a+b")
    try:
        deadline = time.monotonic() + JOURNAL_LOCK_WAIT
        if sys.platform == "win32":
            import msvcrt
            while True:
                f.seek(0)
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise JournalBusy("another submit-queue command is still changing the queue") from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                f.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise JournalBusy("another submit-queue command is still changing the queue") from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    finally:
        f.close()


def _load_journal_raw(dirs: SubmitDirs) -> list[dict]:
    try:
        raw = store.win_long_path(dirs.journal_file).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("submit journal must be a JSON array")
    return data


def _save_journal_raw(dirs: SubmitDirs, items: list[dict]) -> None:
    dirs.ensure()
    raw = json.dumps(items, sort_keys=True, indent=2).encode("utf-8")
    store._write_atomic(dirs.journal_file, raw, mode=0o600)


def list_records(dirs: SubmitDirs) -> list[SubmitRecord]:
    """Return all submission records from the local journal."""
    with _journal_lock(dirs):
        return [SubmitRecord(**row) for row in _load_journal_raw(dirs)]


def get_record(dirs: SubmitDirs, queue_id: str) -> SubmitRecord | None:
    """Return a single submission record by queue_id, or None."""
    for rec in list_records(dirs):
        if rec.queue_id == queue_id:
            return rec
    return None


def load_uploads(dirs: SubmitDirs) -> list[dict]:
    """The uploads not yet queued: account, sha256, project, path, upload_id, offset and, once stored, artifact_id.
    A file that cannot be read counts as empty."""
    with _journal_lock(dirs):
        return _load_uploads_raw(dirs)


def _load_uploads_raw(dirs: SubmitDirs) -> list[dict]:
    try:
        data = json.loads(store.win_long_path(dirs.queue_dir / UPLOADS_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return []
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def _save_uploads_raw(dirs: SubmitDirs, rows: list[dict]) -> None:
    store._write_atomic(dirs.queue_dir / UPLOADS_FILE, json.dumps(rows, sort_keys=True, indent=2).encode("utf-8"),
                        mode=0o600)


def put_upload(dirs: SubmitDirs, entry: dict) -> None:
    """Remember one upload, in place of the one for the same file content and project."""
    with _journal_lock(dirs):
        rows = [r for r in _load_uploads_raw(dirs)
                if (r.get("sha256"), r.get("project")) != (entry["sha256"], entry["project"])]
        _save_uploads_raw(dirs, [*rows, entry])


def drop_upload(dirs: SubmitDirs, sha256: str, project: str) -> None:
    """Forget the upload of one file content in one project."""
    with _journal_lock(dirs):
        rows = _load_uploads_raw(dirs)
        kept = [r for r in rows if (r.get("sha256"), r.get("project")) != (sha256, project)]
        if len(kept) != len(rows):
            _save_uploads_raw(dirs, kept)


def check_room(dirs: SubmitDirs, size_bytes: int, max_items: int = DEFAULT_QUEUE_MAX_ITEMS,
               max_bytes: int = DEFAULT_QUEUE_MAX_BYTES) -> None:
    """QuotaExceeded when the queue has no room for one more file of this size."""
    _check_quota(list_records(dirs), size_bytes, max_items, max_bytes)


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
    now: float | None = None,
) -> SubmitRecord:
    """Atomically stage an artifact copy and append an immutable journal entry."""
    if destination_kind not in VALID_DESTINATION_KINDS:
        raise ValueError(f"invalid destination_kind {destination_kind!r}")
    dirs.ensure()
    with _journal_lock(dirs):   # quota check, staging and append are one step against other queue commands
        return _stage_locked(dirs, source_path, artifact_sha256=artifact_sha256, size_bytes=size_bytes,
                             idempotency_key=idempotency_key, admission_context_id=admission_context_id,
                             admission_epoch=admission_epoch, context_issued_at=context_issued_at,
                             project_id=project_id, destination=destination, destination_kind=destination_kind,
                             max_items=max_items, max_bytes=max_bytes, now=now)


def _stage_locked(dirs: SubmitDirs, source_path: Path, *, artifact_sha256: str, size_bytes: int, idempotency_key: str,
                  admission_context_id: str, admission_epoch: str, context_issued_at: str, project_id: str,
                  destination: str, destination_kind: str, max_items: int, max_bytes: int,
                  now: float | None) -> SubmitRecord:
    """stage_submission's work; the caller holds the journal lock."""
    records = [SubmitRecord(**row) for row in _load_journal_raw(dirs)]
    _check_quota(records, size_bytes, max_items, max_bytes)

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
        artifact_path=str(source_path),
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
    )
    rows = _load_journal_raw(dirs)
    rows.append(asdict(record))
    _save_journal_raw(dirs, rows)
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
