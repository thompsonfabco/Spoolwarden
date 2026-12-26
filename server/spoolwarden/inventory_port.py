"""Semantic inventory port and compatibility adapter for the existing client.

Implement InventoryProvider to support inventory operations without embedding REST
paths in domain logic. Wrap the current client with inventory_provider; existing
test doubles and the demo continue to use the same client methods and errors.
Locking, authorization and audit remain the responsibility of domain callers.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable
from urllib.parse import urlencode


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
        try:
            moved = started_in_demo != demo.is_on() or origin != dataset_id(backend, self.client.base_url, started_in_demo)
        except Exception:
            if writing:
                return rows     # the write is stored, so it is not reported as failed because the identity cannot be read
            raise
        if moved:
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

    def create_spool(self, body: dict) -> dict:
        return self._observe(self.client.post, "spool", body, writing=True)

    # The next two are not part of InventoryProvider: only the built-in inventory marks spools (`save_replay.supported`).
    def save_spool_once(self, body: dict, *, save: str, number: int, digest: str, intent: dict | None = None) -> dict:
        sent = {"spool": body, "save": save, "number": number, "digest": digest}
        if intent is not None:      # ENTERPRISE_PG: the pending tag is stored with the spool (`inventory.save_intent`)
            sent["intent"] = intent
        return self._observe(self.client.post, "spool/save", sent, writing=True)

    def save_intent(self, **asked: str) -> dict | None:
        return self.client.get("spool/intent?" + urlencode(asked))["intent"]

    def left_over_intents(self, older_than_s: int) -> list[dict]:
        return self.client.get(f"spool/intent?older_than_s={older_than_s}")["intents"]

    def pending_save_intents(self) -> list[dict]:
        return self.client.get("spool/intent?pending=true")["intents"]

    def end_save_intent(self, producer: str, save_id: str, state: str) -> None:
        self.client.post("spool/intent", {"producer": producer, "save_id": save_id, "state": state})

    def saved_spools(self, save: str) -> list[dict]:
        return self.client.get(f"spool/save?save={save}")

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


def unlisted_spool(read, spool_id: int) -> dict | None:
    """The record of a planned spool that the list of spools leaves out (marked empty); None when the inventory has
    no such spool."""
    from . import storage
    from .inventory_client import InventoryError

    try:
        row = read(spool_id)
    except InventoryError as exc:
        if exc.status == 404:
            return None
        raise
    if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] != spool_id:
        raise storage.InventoryChanged()
    return row


def peek_bound_spools(client, plan: dict) -> list[dict]:
    """Observe a bound list rename for display or preview without establishing a new identity."""
    from . import demo, storage
    from .inventory_identity import ObservedSpool, peek_dataset_id

    provider = inventory_provider(client)
    transport = provider.client if isinstance(provider, SpoolmanInventory) else provider

    def selection():
        # A paired reader can initialize identity on the other Hub. It has no peek contract.
        if "paired_inventory_authority" in getattr(transport, "__dict__", {}):
            raise storage.InventoryChanged()
        backend = getattr(transport, "inventory_backend_key", None)
        if backend is None:
            return None, None, demo.is_on()
        if not isinstance(backend, str) or not backend or not isinstance(transport.base_url, str) or not transport.base_url:
            raise storage.InventoryChanged()
        return backend, transport.base_url, demo.is_on()

    try:
        storage.check_rename_identity(plan)
        registrations = plan.get("registered")
        if not isinstance(registrations, dict) or not registrations or any(type(k) is not int for k in registrations):
            raise storage.InventoryChanged()
        ids = [key for key, _, _ in plan["spools"]]
        if any(type(key) is not int for key in ids) or set(ids) != registrations.keys():
            raise storage.InventoryChanged()
        expected = plan.get("authority")
        start = selection()
        if (start[0] is None) != (expected is None):
            raise storage.InventoryChanged()

        def verify():
            if expected is not None:
                actual = peek_dataset_id(*start)
                storage.check_rename_authority(actual)
                if actual != expected:
                    raise storage.InventoryMismatch()

        verify()
        # The normal adapter initializes an absent generation, even during a list request.
        rows = transport.get("spool") if isinstance(provider, SpoolmanInventory) else provider.list_spools()
        if selection() != start:
            raise storage.InventoryChanged()
        verify()
        seen = set()
        result = []
        for row in rows:
            sid = row.get("id") if isinstance(row, dict) else None
            if type(sid) is not int or sid in seen:
                raise storage.InventoryChanged()
            seen.add(sid)
            if isinstance(row, ObservedSpool):
                storage.check_rename_authority(row.authority)
                if expected is None or row.authority != expected:
                    raise storage.InventoryChanged()
            elif expected is not None and not isinstance(provider, SpoolmanInventory):
                raise storage.InventoryChanged()
            if sid in registrations:
                storage.check_rename_registration(row.get("registered"))
                if row["registered"] != registrations[sid]:
                    raise storage.InventoryMismatch()
            result.append(ObservedSpool(row, expected) if expected is not None else row)
        read = ((lambda sid: transport.get(f"spool/{sid}")) if transport is not provider
                else provider.get_spool)
        for sid in registrations.keys() - seen:     # checked like the listed ones, but not counted
            row = unlisted_spool(read, sid)
            if row is None:
                if expected is None:
                    raise storage.InventoryChanged()
                continue
            storage.check_rename_registration(row.get("registered"))
            if row["registered"] != registrations[sid]:
                raise storage.InventoryMismatch()
        verify()
        return result
    except (ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
        raise storage.InventoryChanged() from exc
