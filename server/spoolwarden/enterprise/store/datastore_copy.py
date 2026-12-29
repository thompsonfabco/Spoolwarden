"""Copy the committed epoch from the bound database into the root-owned mode record."""

from __future__ import annotations

from dataclasses import replace

from ... import datastore_mode as dm
from ..auth import helper_client
from . import conninfo, datastore_identity
from .errors import StoreUnavailable


def _read_target() -> datastore_identity.VerifiedTarget:
    """Read independently of the writer, without waiting for the record lock during network I/O."""
    import psycopg

    helper_client.require_root("reading the database epoch")
    cfg = conninfo.load_config()
    params = conninfo.build_conninfo_params(cfg, "helper_r")
    if cfg.mode == "remote":
        # helper_r defaults to read-only even on the primary. Exclude standbys without requiring write access.
        params["target_session_attrs"] = "primary"
    args = {**params, **dm.PROBE_KEEPALIVES, "options": dm.PROBE_OPTIONS}
    try:
        with psycopg.connect(**args, autocommit=False) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                return datastore_identity.verify_target(cur)
    except psycopg.Error as exc:
        # Binding refusals carry their own reason and action. Only driver failures use the outage response.
        raise StoreUnavailable(reason="epoch_probe_failed") from exc


def copy_epoch_root() -> None:
    """The helper and root commands share this path, including while the setup socket is stopped."""
    helper_client.require_root("recording the database epoch")
    before = dm.read_mode()
    if before.mode != dm.ENTERPRISE_PG or before.record is None:
        raise before.refusal()
    target = _read_target()
    target.require_current(before)
    if target.epoch is None:
        raise dm.DatastoreRefused("identity_mismatch", "no bound database epoch")

    with dm.record_lock():
        state = dm.read_mode()
        current = state.record
        if state.mode != dm.ENTERPRISE_PG or current is None:
            raise state.refusal()
        # A concurrent copy can advance the epoch. Any other change invalidates the probe,
        # including a changed cluster binding when helper_r cannot call pg_control_system().
        if replace(current, epoch=before.record.epoch) != before.record:
            raise dm.DatastoreRefused("identity_mismatch", "database binding changed during epoch copy")
        dm.write_record(replace(current, epoch=max(current.epoch, target.epoch)))


def mark_stale_root() -> None:
    """Move an ENTERPRISE_PG record to RECOVERY_REQUIRED when root's own read finds the database older than the record.
    Nothing a caller observed is taken: a database that is current changes nothing, any other mismatch refuses."""
    helper_client.require_root("recording a stale database")
    before = dm.read_mode()
    if before.mode != dm.ENTERPRISE_PG or before.record is None:
        raise before.refusal()
    try:
        _read_target()      # verify_target compares the database with the record
    except dm.DatastoreRefused as exc:
        if exc.reason != "stale_dataset":
            raise
    else:
        return

    with dm.record_lock():
        state = dm.read_mode()
        if state.record != before.record:   # changed while the database was read: the next check decides
            return
        dm.write_record(dm.transition(state.record, dm.RECOVERY_REQUIRED, reason="stale_dataset"))


def mark_stale() -> None:
    """Ask root to check the database for itself and record it as stale."""
    if helper_client.root_process():
        mark_stale_root()
        return
    helper_client.call("datastore_mark_stale")


def copy_epoch() -> None:
    """Request a fresh observation, never a caller-selected epoch."""
    if helper_client.root_process():
        copy_epoch_root()
        return
    try:
        helper_client.call("datastore_copy_epoch")
    except helper_client.HelperRefused as exc:
        if exc.code == dm.REFUSAL_CODE and exc.extra.get("reason"):
            raise dm.DatastoreRefused(exc.extra["reason"], mode=exc.extra.get("mode", dm.RECOVERY_REQUIRED),
                                      action=exc.extra.get("action")) from exc
        raise
