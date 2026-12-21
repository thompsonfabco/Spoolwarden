"""Database authority operations for the root setup helper."""

from spoolwarden.core.plugins import AccessRule, OpSpec


def _copy_epoch(req: dict) -> dict:
    """Only the root process reads the value and chooses the record path."""
    from ..enterprise.store.datastore_copy import copy_epoch_root

    copy_epoch_root()
    return {}


def _mark_stale(req: dict) -> dict:
    """Root reads the database itself before it changes the record."""
    from ..enterprise.store.datastore_copy import mark_stale_root

    mark_stale_root()
    return {}


# The peer may request a copy or a check, but cannot supply a value or a destination.
OP_SPECS: tuple[OpSpec, ...] = (
    OpSpec("datastore_copy_epoch", {}, AccessRule(), _copy_epoch),
    OpSpec("datastore_mark_stale", {}, AccessRule(), _mark_stale),
)
