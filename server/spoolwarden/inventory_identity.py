"""Bind local inventory references to the configured provider and dataset."""
from __future__ import annotations

from contextlib import nullcontext

import hashlib
import json
import secrets
import threading

from . import config, datastore_mode, demo, locks, pairing, safe_fs
from .inventory_backends import validate_selection


def authority_id(cfg: dict) -> str:
    """Return an opaque identity without exposing connection details."""
    validate_selection(cfg)
    return dataset_id(cfg.get("inventory_backend", "spoolman"), cfg["spoolman_url"], demo.is_on())


_LOCK = locks.ProcessLock(lambda: config.paths().state / "inventory-generation.lock")  # Serialize generation creation and rotation.

# Keep concurrent Hub reads out of the Windows rename window without touching a lock file on read.
_EPOCH_IO = threading.Lock()


def selection_key(backend, url, demo_mode):
    """Compare selected transports across paired processes without disclosing their URLs."""
    return hashlib.sha256(json.dumps((backend, url.rstrip("/"), demo_mode)).encode()).hexdigest()


def web_draft_authority(backend, url, demo_mode):
    """Issue a purpose-bound identity for drafts without disclosing the Hub generation record."""
    epoch = dataset_id(backend, url, demo_mode)
    return hashlib.sha256(("standalone-web-duplicate:" + epoch).encode("ascii")).hexdigest()


def _epoch_path(backend, url, demo_mode):
    key = selection_key(backend, url, demo_mode)
    base = demo.folder() if demo_mode else config.paths().state
    return base / "inventory-epochs" / key


def _epoch(path):
    try:
        with _EPOCH_IO:
            value = safe_fs.read_bytes(path, max_bytes=65).decode("ascii")
    except FileNotFoundError:
        return None
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("Invalid inventory generation record.")
    return value


def _new_epoch(path):
    datastore_mode.guard_store("I05", path)  # before the generation file is written
    value = secrets.token_hex(32)
    with _EPOCH_IO:
        pairing._write_atomic(path, value.encode("ascii"), 0o600, state_owned=True)
    return value


def peek_dataset_id(backend: str, url: str, demo_mode: bool) -> str | None:
    """Read existing identity only. Never initialize an absent generation."""
    return _read_generation(_epoch_path(backend, url, demo_mode), demo_mode)


def _read_generation(path, demo_mode):
    datastore_mode.guard_store("I05", path)  # before reading the generation
    value = _epoch(path)
    if value is None and demo_mode:
        seed = demo.inventory_generation()
        return hashlib.sha256((path.name + ":" + seed).encode()).hexdigest()
    return value


def dataset_id(backend: str, url: str, demo_mode: bool) -> str:
    path = _epoch_path(backend, url, demo_mode)
    value = _read_generation(path, demo_mode)
    if value is None:
        pairing.make_state_dir(path.parent)
        with _LOCK:
            value = _epoch(path) or _new_epoch(path)
    return value


def rotate(cfg, expected=None):
    """Invalidate local references before a replacement database at the same endpoint is used."""
    from . import inventory
    validate_selection(cfg)
    demo_mode = demo.is_on()
    path = _epoch_path(cfg.get("inventory_backend", "spoolman"), cfg["spoolman_url"], demo_mode)
    datastore_mode.guard_store("I05", path)  # before the folder and the new generation
    pairing.make_state_dir(path.parent)
    lock = locks.ProcessLock(lambda: demo.folder() / "inventory-generation.lock") if demo_mode else _LOCK
    with (nullcontext() if demo_mode else inventory._LOCK), lock:
        current = dataset_id(cfg.get("inventory_backend", "spoolman"), cfg["spoolman_url"], True) if demo_mode else _epoch(path)
        if expected is not None and expected != current:
            raise ValueError("Inventory generation changed. Refresh before confirming.")
        return _new_epoch(path)


class ObservedSpool(dict):
    """A normal inventory payload with origin metadata kept outside its JSON fields."""

    def __init__(self, row: dict, authority: str):
        super().__init__(row)
        self.authority = authority  # Actual selected inventory that returned this spool.


def observation(row) -> dict:
    if not isinstance(row, ObservedSpool):
        return {}
    data = {"inventory_authority": row.authority}
    if row.get("registered"):
        data["spool_registered"] = str(row["registered"])
    return data


def client_authority(client) -> str | None:
    """Identify a transport that the inventory selector actually constructed."""
    reader = getattr(client, "__dict__", {}).get("paired_inventory_authority")
    if reader is not None:
        return reader()
    backend = getattr(client, "inventory_backend_key", None)
    if not isinstance(backend, str):
        return None
    return dataset_id(backend, client.base_url, demo.is_on())
