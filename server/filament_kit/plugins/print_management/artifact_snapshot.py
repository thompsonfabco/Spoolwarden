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

CHUNK_BYTES = 1024 * 1024  # Streaming SHA-256 read buffer size (1 MiB).
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")  # Canonical lowercase SHA-256 hex digest pattern.
_SNAPSHOT_LOCK = threading.RLock()  # Process-local reentrant lock for artifact snapshot and publish/reap.


@contextmanager
def snapshot_lock(state_dir: Path):
    """Hold across backup capture or artifact publish/reap under ``state_dir / 'production'``."""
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
    with _SNAPSHOT_LOCK, _FileLock(lock, needed=True, give=_give):
        yield


def query_db_artifacts(cur) -> list[tuple[str, int | None]]:
    """Return sorted distinct ``(digest, byte_length)`` pairs from ``production.artifact``."""
    cur.execute("SELECT to_regclass('production.artifact')")
    if cur.fetchone()[0] is None:
        return []
    cur.execute("SELECT DISTINCT digest, byte_length FROM production.artifact ORDER BY digest, byte_length")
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


def reconcile_restored_blobs(cur, artifacts_dir: Path) -> list[tuple[str, str]]:
    """Verify restored ``production.artifact`` rows against ``artifacts_dir`` and hold any non-ok digests."""
    expected = query_db_artifacts(cur)
    if not expected:
        return []
    statuses = inspect_blob_dir(artifacts_dir, expected)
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
