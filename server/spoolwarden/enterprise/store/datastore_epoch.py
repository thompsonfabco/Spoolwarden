"""Raise the bound database's epoch independently of the Enterprise scheduler and dump snapshot."""
from __future__ import annotations

import contextlib
import contextvars
import logging
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

from ... import config, datastore_mode as dm, demo, pairing, safe_fs
from ..auth import helper_client
from . import conninfo, datastore_copy
from .datastore_identity import VerifiedTarget, verify_target
from .errors import StoreError

log = logging.getLogger(__name__)    # Diagnostics for the background worker and post-dump hook.
EPOCH_INTERVAL_S = 3600              # Maximum normal interval between Hub raises.
_WARNING = "datastore-epoch.warning"  # Shared by the root backup, Hub and CLI status processes.
_archive = contextvars.ContextVar("epoch_archive", default="")  # Final archive name around a temporary dump.


@contextlib.contextmanager
def backup_name(out: Path) -> Iterator[None]:
    """Let an enclosing archive identify itself instead of its temporary .dump member."""
    token = _archive.set(out.name)
    try:
        yield
    finally:
        _archive.reset(token)


def epoch_warning() -> str:
    """Read a diagnostic only. This file never determines the binding or the trusted epoch."""
    if dm.read_mode().mode != dm.ENTERPRISE_PG:
        return ""
    try:
        data = safe_fs.read_bytes(config.paths().state / _WARNING, max_bytes=4096)
    except FileNotFoundError:
        return ""
    except OSError:
        return "epoch recording status unavailable"
    return " ".join(data.decode("utf-8", errors="replace").split())


def _warning(*, failed: bool, backup: Path | None) -> None:
    """Retain affected backup names across failed hourly attempts until a copy succeeds."""
    try:
        import fcntl

        state = config.paths().state
        path = state / _WARNING
        pairing.make_state_dir(state)
        lock = state / "datastore-epoch.lock"
        with pairing.open_lock(lock) as fh:
            safe_fs.flock(fh.fileno(), fcntl.LOCK_EX, lock)
            if not failed:
                safe_fs.unlink(path, missing_ok=True)
                return
            previous = epoch_warning()
            message = previous if previous.startswith("epoch not recorded") else "epoch not recorded"
            if backup is not None:
                name = " ".join((_archive.get() or backup.name).split())
                message = f"epoch not recorded ({name})" + message[len("epoch not recorded"):]
            pairing._write_atomic(path, message.encode("utf-8")[:4096], 0o600, state_owned=True)
    except Exception as exc:
        # Diagnostics (including a LockWaitExpired) must never mask a refusal or invalidate a completed dump.
        log.warning("cannot update epoch recording status: %s", exc)


def _raise_epoch(source: VerifiedTarget | None) -> VerifiedTarget:
    """Use a fresh writable transaction. Never use the dump's read-only role or connection."""
    import psycopg

    role = "helper_w" if helper_client.root_process() else "service_w"
    params = conninfo.build_conninfo_params(conninfo.load_config(), role)
    with psycopg.connect(**params, **dm.PROBE_KEEPALIVES) as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL statement_timeout = '5s'")
        cur.execute("SET LOCAL lock_timeout = '2s'")
        target = verify_target(cur)
        if target.mode != dm.ENTERPRISE_PG:
            raise dm.DatastoreRefused("identity_mismatch", mode=target.mode)
        # An hourly raise may have advanced the same database during pg_dump.
        if source is not None:
            if (source.database_name != target.database_name or source.cutover_id != target.cutover_id
                    or source.generation != target.generation
                    or (source.system_identifier and target.system_identifier
                        and source.system_identifier != target.system_identifier)):
                raise dm.DatastoreRefused("identity_mismatch", mode=target.mode)
            if target.epoch < source.epoch:
                raise dm.DatastoreRefused("stale_dataset", mode=target.mode)
        cur.execute("SELECT sw_meta.raise_datastore_epoch()")
        # The function holds the singleton row lock until commit. Roll back on a concurrent rebind.
        current = verify_target(cur)
        if (current.mode != target.mode or current.cutover_id != target.cutover_id
                or current.generation != target.generation):
            raise dm.DatastoreRefused("identity_mismatch", mode=current.mode)
    return current


def _report_stale() -> None:
    """Best effort: the refusal that found the stale database is what the caller gets."""
    try:
        datastore_copy.mark_stale()
    except Exception as exc:  # noqa: BLE001
        log.warning("stale database not recorded (%s)", type(exc).__name__)


def record_epoch(*, source: VerifiedTarget | None = None, backup: Path | None = None, required: bool = False) -> None:
    """Keep a completed dump on operational failure, but never hide a datastore refusal. `required` (the raise before
    a dump) turns an operational failure into an error, so that no dump is made."""
    before = dm.read_mode()
    if (source is not None and source.mode == dm.ENTERPRISE_PG
            and before.mode in (dm.MIGRATING, dm.RECOVERY_REQUIRED)):
        raise before.refusal()
    if before.mode != dm.ENTERPRISE_PG or demo.is_on():
        return
    if source is not None and source.mode != dm.ENTERPRISE_PG:
        return
    try:
        try:
            committed = _raise_epoch(source)
        except dm.DatastoreRefused as exc:
            if exc.reason == "stale_dataset":
                _report_stale()     # found on the database itself; a late record copy below is not reported
            raise
        committed.require_current(before)
        datastore_copy.copy_epoch()     # Only after the writer has committed and disconnected.
        # A failover between the commit and the helper's independent read can leave the record behind.
        # A concurrent writer may legitimately copy a higher epoch, but no other field may change.
        after = dm.read_mode()
        if not after.ok:
            raise after.refusal()
        if (before.record is None or after.record is None
                or replace(after.record, epoch=before.record.epoch) != before.record):
            raise dm.DatastoreRefused("identity_mismatch", mode=after.mode)
        if committed.epoch is None or after.record.epoch < committed.epoch:
            raise dm.DatastoreRefused("stale_dataset", mode=after.mode)
    except Exception as exc:
        _warning(failed=True, backup=backup)
        refused = dm.refusal_from(exc)
        if refused is not None:
            raise refused
        if required:
            raise StoreError(f"the epoch could not be raised and recorded ({type(exc).__name__}: {exc}); "
                             "no dump was made") from exc
        log.warning("epoch not recorded (%s)", type(exc).__name__)
    else:
        _warning(failed=False, backup=backup)


class EpochWorker:
    """One Hub thread, independent of the Enterprise module flag and scheduler."""

    def __init__(self) -> None:
        self._stop = threading.Event()  # Interrupt the hourly wait on lifespan exit.
        self._thread = threading.Thread(target=self._run, name="datastore-epoch", daemon=True)  # Hub lifetime.

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while True:
            try:
                record_epoch()
            except dm.DatastoreRefused as exc:
                log.warning("epoch not recorded: %s, %s", exc, exc.action)
            except Exception:
                log.exception("epoch not recorded")
            if self._stop.wait(EPOCH_INTERVAL_S):
                return
