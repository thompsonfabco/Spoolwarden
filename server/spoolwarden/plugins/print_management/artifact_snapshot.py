"""Backup snapshot barrier and post-restore blob verification for production artifacts."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat
import threading
from typing import Iterable

from ... import datastore_mode

CHUNK_BYTES = 1024 * 1024  # Streaming SHA-256 read buffer size (1 MiB).
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")  # Canonical lowercase SHA-256 hex digest pattern.
_SNAPSHOT_LOCK = threading.RLock()  # Process-local reentrant lock for artifact snapshot and publish/reap.


@contextmanager
def snapshot_lock(state_dir: Path, *, wait: bool = True):
    """Hold across backup capture or artifact publish/reap under ``state_dir / 'production'``.

    Yields True when held. With ``wait`` False a lock that is in use is not waited for: False is yielded."""
    from ... import pairing
    from ...events.sqlite_backend import _FileLock

    prod_dir = Path(state_dir) / "production"
    pairing.make_state_dir(prod_dir)
    if os.name == "posix":
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(prod_dir, dir_flags)
        try:
            st = os.fstat(fd)
            if os.geteuid() in (0, st.st_uid):
                os.fchmod(fd, 0o700)
        finally:
            os.close(fd)

    def _give(fd: int) -> None:
        if getattr(os, "geteuid", lambda: -1)() == 0:
            owner = prod_dir.stat()
            os.fchown(fd, owner.st_uid, owner.st_gid)

    lock = prod_dir / ".artifact-snapshot.lock"
    if not _SNAPSHOT_LOCK.acquire(blocking=wait):
        yield False
        return
    try:
        held = _FileLock(lock, needed=True, give=_give, wait=wait)
        try:
            held.__enter__()
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            held.__exit__()
    finally:
        _SNAPSHOT_LOCK.release()


def query_db_artifacts(cur) -> list[tuple[str, int | None]]:
    """Return sorted distinct ``(digest, byte_length)`` pairs from ``production.artifact``, without the files whose
    bytes were cleaned up: they are neither expected nor lost."""
    cur.execute("SELECT to_regclass('production.artifact'), to_regclass('production.artifact_blob_cleaned')")
    artifacts, cleaned = cur.fetchone()
    if artifacts is None:
        return []
    keep = "" if cleaned is None else (" WHERE NOT EXISTS(SELECT 1 FROM production.artifact_blob_cleaned c "
                                       "WHERE c.digest=a.digest)")
    cur.execute("SELECT DISTINCT a.digest, a.byte_length FROM production.artifact a" + keep
                + " ORDER BY a.digest, a.byte_length")
    return [(str(digest), None if byte_length is None else int(byte_length)) for digest, byte_length in cur.fetchall()]


def _classify_blob(artifacts_dir: Path, digest: str, byte_length: int | None) -> str:
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        return "unreadable_blob"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(artifacts_dir / digest, flags)
    except (FileNotFoundError, NotADirectoryError):
        return "missing_blob"
    except OSError:
        return "unreadable_blob"
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    try:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return "unreadable_blob"
        if byte_length is not None and info.st_size != int(byte_length):
            return "size_mismatch"
        hasher = hashlib.sha256()
        while True:
            chunk = stream.read(CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
        if hasher.hexdigest() != digest:
            return "digest_mismatch"
        return "ok"
    except OSError:
        return "unreadable_blob"
    finally:
        stream.close()


def inspect_blob_dir(artifacts_dir: Path, expected: Iterable[tuple[str, int | None]]) -> dict[str, str]:
    """Verify each expected ``(digest, byte_length)`` in ``artifacts_dir`` without following symlinks."""
    base = Path(artifacts_dir)
    results: dict[str, str] = {}
    for digest, byte_length in expected:
        status = _classify_blob(base, digest, byte_length)
        if digest not in results or results[digest] == "ok":
            results[digest] = status
    return results


def _classify_stored(cur, digest: str, byte_length: int | None) -> str | None:
    """The state of one blob in the database, or None when the database holds none under `digest`."""
    cur.execute("SELECT to_regclass('production.artifact_blob') IS NOT NULL")
    if not cur.fetchone()[0]:
        return None
    cur.execute("SELECT chunk_count FROM production.artifact_blob WHERE digest = %s", (digest,))
    blob = cur.fetchone()
    if blob is None:
        return None
    hasher, length = hashlib.sha256(), 0
    for seq in range(blob[0]):
        cur.execute("SELECT data, chunk_sha256 FROM production.artifact_chunk WHERE digest = %s AND seq = %s",
                    (digest, seq))
        row = cur.fetchone()
        if row is None:
            return "size_mismatch"
        if hashlib.sha256(row[0]).hexdigest() != row[1]:
            return "digest_mismatch"
        hasher.update(row[0])
        length += len(row[0])
    if byte_length is not None and length != byte_length:
        return "size_mismatch"
    return "ok" if hasher.hexdigest() == digest else "digest_mismatch"


def reconcile_restored_blobs(cur, artifacts_dir: Path) -> list[tuple[str, str]]:
    """Verify restored ``production.artifact`` rows against ``artifacts_dir`` and hold any non-ok digests."""
    expected = query_db_artifacts(cur)
    if not expected:
        return []
    # In ENTERPRISE_PG a blob the database does not hold is missing: the files are no fallback.
    database = datastore_mode.read_mode().mode == datastore_mode.ENTERPRISE_PG
    statuses: dict[str, str] = {}
    for digest, byte_length in expected:
        status = _classify_stored(cur, digest, byte_length)
        if status is None:
            status = "missing_blob" if database else _classify_blob(Path(artifacts_dir), digest, byte_length)
        if statuses.get(digest, "ok") == "ok":
            statuses[digest] = status
    held = [(digest, reason) for digest, reason in sorted(statuses.items()) if reason != "ok"]
    if not held:
        return []
    cur.execute("SELECT to_regclass('production.artifact_blob_hold') IS NOT NULL")
    if cur.fetchone()[0]:
        for digest, reason in held:
            cur.execute(
                "INSERT INTO production.artifact_blob_hold (digest, reason, resolved_at, resolved_by, evidence) "
                "VALUES (%s, %s, NULL, NULL, NULL) "
                "ON CONFLICT (digest) DO UPDATE "
                "SET reason = EXCLUDED.reason, resolved_at = NULL, resolved_by = NULL, evidence = NULL",
                (digest, reason),
            )
    return held
