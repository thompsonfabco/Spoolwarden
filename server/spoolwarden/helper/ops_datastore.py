"""Database authority operations for the root setup helper."""

from spoolwarden.core.plugins import AccessRule, OpSpec


def _copy_epoch(req: dict) -> dict:
    """Only the root process reads the value and chooses the record path."""
    from ..enterprise.store.datastore_copy import copy_epoch_root

    copy_epoch_root()
    return {}


# The peer may request a copy, but cannot supply a value or a destination.
OP_SPECS: tuple[OpSpec, ...] = (
    OpSpec("datastore_copy_epoch", {}, AccessRule(), _copy_epoch),
)
