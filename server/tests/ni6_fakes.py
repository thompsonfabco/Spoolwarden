"""Fakes shared by the NI-6 tests: the inventory service as the console's and the commands' clients see it, and the
parts of builder 1's interfaces the screens read."""
from __future__ import annotations

from spoolwarden.inventory_client import InventoryClient as Client, InventoryError as ClientError

CASE_OLD_CONFIG = "spoolman_config"     # the fail-closed case whose fix is the recovery line


def refusal(method: str, path: str, status: int, body: dict | None = None) -> ClientError:
    """The error the client raises for an answer with `status` and the JSON object `body`."""
    return ClientError(f"spoolman {method} {path} -> {status}", status=status, body=body)


def answers(monkeypatch, version: str = "0.8.0") -> None:
    """The inventory service answers `info` with `version`."""
    monkeypatch.setattr(Client, "ping", lambda self: version)


def no_answer(monkeypatch) -> None:
    """The inventory service does not answer."""
    def down(self):
        raise ClientError("refused")
    monkeypatch.setattr(Client, "ping", down)


def names_the_old_backend(text: str) -> bool:
    """Whether `text` names the old backend (a screen outside the importer must not)."""
    return "spoolman" in text.lower()


class Inv:
    """The inventory service as a client sees it: records every call, answers the reads, raises `error` when set."""

    def __init__(self):
        self.calls = []                 # (method, path[, body]) of every call
        self.error = None               # a ClientError to raise instead of answering
        self.used = 0                   # records that still use a vendor or filament (a delete answers 409)
        self.fields = {"spool": [{"key": "nfc_id", "name": "NFC", "field_type": "text", "order": 0}], "filament": [], "vendor": []}

    def _go(self, *call):
        self.calls.append(call)
        if self.error:
            raise self.error

    def get(self, path):
        self._go("GET", path)
        if path.startswith("field/"):
            return self.fields[path.split("/")[1]]
        return {"setting/currency": {"value": '"EUR"', "is_set": True},
                "vendor": [{"id": 1, "name": "Acme", "comment": ""}],
                "filament": [{"id": 5, "name": "PLA", "vendor": {"id": 1, "name": "Acme"}}]}.get(path)

    def post(self, path, body):
        self._go("POST", path, body)
        if path.startswith("field/"):
            _, entity, key = path.split("/")
            if key not in [f["key"] for f in self.fields[entity]] and "field_type" not in body:     # the contract: a new key needs its type
                raise refusal("POST", path, 400, {"message": "field_type is required for a new field"})
            self.fields[entity] = [f for f in self.fields[entity] if f["key"] != key] + [{"key": key, "field_type": "text", **body}]
        return {}

    def patch(self, path, body):
        self._go("PATCH", path, body)
        return {"id": 1, **body}

    def delete(self, path):
        self._go("DELETE", path)
        if self.used:      # this delete is refused; later calls answer as before (the refusal is not kept in `error`)
            raise refusal("DELETE", path, 409, {"used_by": self.used})
