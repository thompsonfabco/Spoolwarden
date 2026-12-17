"""Semantic inventory port and compatibility adapter for the existing client.

Implement InventoryProvider to support inventory operations without embedding REST
paths in domain logic. Wrap the current client with inventory_provider; existing
test doubles and the demo continue to use the same client methods and errors.
Locking, authorization and audit remain the responsibility of domain callers.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class InventoryProvider(Protocol):
    def list_spools(self, *, archived: bool = False) -> list[dict]: ...
    def get_spool(self, spool_id: int) -> dict: ...
    def list_filaments(self) -> list[dict]: ...
    def get_filament(self, filament_id: int) -> dict: ...
    def record_usage(self, spool_id: int, grams: float) -> object: ...
    def list_vendors(self) -> list[dict]: ...
    def create_spool(self, body: dict) -> dict: ...
    def create_filament(self, body: dict) -> dict: ...
    def create_vendor(self, body: dict) -> dict: ...
    def update_spool(self, spool_id: int, body: dict) -> dict: ...
    def update_filament(self, filament_id: int, body: dict) -> dict: ...


class SpoolmanInventory:
    """Translate semantic calls into the existing Spoolman-compatible transport."""

    def __init__(self, client):
        self.client = client  # retain the caller's existing transport and demo behavior

    def _observe(self, operation, *args, writing=False):
        from . import demo
        from .inventory_identity import ObservedSpool, dataset_id

        backend = getattr(self.client, "inventory_backend_key", None)
        if not isinstance(backend, str):
            return operation(*args)
        started_in_demo = demo.is_on()
        origin = dataset_id(backend, self.client.base_url, started_in_demo)
        rows = operation(*args)
        if started_in_demo != demo.is_on() or origin != dataset_id(backend, self.client.base_url, started_in_demo):
            if writing:
                return rows  # Preserve an acknowledged write when its generation cannot be proven.
            raise ValueError("Inventory generation changed during the read.")
        if isinstance(rows, list):
            return [ObservedSpool(row, origin) for row in rows]
        return ObservedSpool(rows, origin)

    def list_spools(self, *, archived: bool = False) -> list[dict]:
        return self._observe(self.client.get, "spool?allow_archived=true" if archived else "spool")

    def get_spool(self, spool_id: int) -> dict:
        return self._observe(self.client.get, f"spool/{spool_id}")

    def list_filaments(self) -> list[dict]:
        return self.client.get("filament")

    def get_filament(self, filament_id: int) -> dict:
        return self.client.get(f"filament/{filament_id}")

    def record_usage(self, spool_id: int, grams: float) -> object:
        return self.client.use(spool_id, grams)

    def list_vendors(self) -> list[dict]:
        return self.client.get("vendor")

    def save_spool_once(self, body: dict, operation: str, digest: str, uid: str | None) -> dict:
        return self._observe(self.client.post, "spool/save", {
            "spool": body, "operation": operation, "digest": digest, "uid": uid,
        }, writing=True)

    def create_spool(self, body: dict) -> dict:
        return self._observe(self.client.post, "spool", body, writing=True)

    def create_filament(self, body: dict) -> dict:
        return self.client.post("filament", body)

    def create_vendor(self, body: dict) -> dict:
        return self.client.post("vendor", body)

    def update_spool(self, spool_id: int, body: dict) -> dict:
        return self.client.patch(f"spool/{spool_id}", body)

    def update_filament(self, filament_id: int, body: dict) -> dict:
        return self.client.patch(f"filament/{filament_id}", body)


def inventory_provider(client) -> InventoryProvider:
    """Accept a semantic provider or adapt a legacy client without changing it."""
    # Mock and proxy clients may synthesize arbitrary attributes at runtime.
    # Require real methods on the type, not just dynamic protocol membership.
    methods = ("list_spools", "get_spool", "list_filaments", "get_filament",
               "record_usage", "list_vendors", "create_spool", "create_filament",
               "create_vendor", "update_spool", "update_filament")
    if all(callable(getattr(type(client), name, None)) for name in methods):
        return client
    return SpoolmanInventory(client)
