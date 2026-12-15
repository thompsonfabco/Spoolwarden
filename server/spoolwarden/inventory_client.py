"""Minimal client for the inventory service's Spoolman-shaped REST (urllib, JSON). Paths are relative to /api/v1.

`spoolman.py` re-exports these names (`Spoolman`, `SpoolmanError`) for the callers that still use them."""
from __future__ import annotations

import http.client
import json
import logging
import time
import urllib.error
import urllib.request
from typing import Any

log = logging.getLogger(__name__)      # this module's logger

EXTRA_FIELDS: list[tuple[str, str, str]] = [      # (entity, key, type) of the extra fields the Hub keeps on its records
    ("spool", "nfc_id", "text"),
    ("spool", "prev_location", "text"),
    ("spool", "prev_since", "text"),       # when the spool was checked out (a JSON string holding {location, since}; prev_location stays plain)
    ("spool", "box_humidity", "float"),          # open_spool: box hygrometer % ...
    ("spool", "humidity_checked", "datetime"),   # ... and when it was read (UTC)
    ("filament", "nozzle_range", "text"),
    ("filament", "bed_range", "text"),
    ("filament", "line", "text"),
]


def names_as_text(value: Any) -> Any:
    """`value` with every number found as a `name` turned into text, in place and returned: a filament or vendor
    that an older Hub stored with a number for its name reads as text, so no consumer calls a text method on a number.
    The stored row is not changed."""
    if isinstance(value, dict):
        name = value.get("name")
        if type(name) in (int, float):
            value["name"] = str(name)
        for inner in value.values():
            if isinstance(inner, (dict, list)):
                names_as_text(inner)
    elif isinstance(value, list):
        for inner in value:
            names_as_text(inner)
    return value


def _object(text: str) -> dict:
    """The JSON object in a refusal's text, or {} when it is not one."""
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class InventoryError(Exception):
    def __init__(self, message: str, status: int | None = None, body: dict | None = None):
        super().__init__(message)
        self.status = status          # the HTTP status of the refusal, None when the service did not answer
        self.body = body or {}        # the refusal's JSON object (e.g. `used_by` of a 409), empty when it had none


class InventoryClient:
    def __init__(self, base_url: str, timeout: float = 15):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: Any = None) -> Any:
        from . import demo      # here: the demo imports this module
        if demo.is_on():        # the demo's own inventory answers; the real Spoolman is never reached
            return names_as_text(self._demo(method, path, body))
        url = f"{self.base_url}/api/v1/{path.lstrip('/')}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = resp.status
                raw = resp.read()
        except urllib.error.HTTPError as e:
            log.debug("spoolman %s %s -> %d (%.1fms)", method, path, e.code, (time.monotonic() - t0) * 1000)
            detail = e.read().decode(errors="replace")[:4000 if e.code == 503 else 500]   # a 503 refusal body whole
            raise InventoryError(f"spoolman {method} {path} -> {e.code}: {detail}", status=e.code, body=_object(detail)) from e
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            log.debug("spoolman %s %s -> error=%s (%.1fms)", method, path, type(e).__name__, (time.monotonic() - t0) * 1000)
            raise InventoryError("spoolman_unreachable", status=None) from e
        log.debug("spoolman %s %s -> %d (%.1fms)", method, path, status, (time.monotonic() - t0) * 1000)
        if not raw:
            return None
        try:
            return names_as_text(json.loads(raw))
        except ValueError as e:
            raise InventoryError(f"bad response from spoolman {method} {path}: not JSON", status=status) from e

    @staticmethod
    def _demo(method: str, path: str, body: Any) -> Any:
        from .demo import inventory
        try:
            return inventory.request(method, path, body)
        except inventory.DemoSpoolmanError as e:
            raise InventoryError(f"spoolman {method} {path} -> {e.status}: {e.message}", status=e.status) from e
        except (OSError, ValueError, KeyError) as e:     # the demo's file is gone or unreadable (the demo just ended)
            raise InventoryError("spoolman_unreachable", status=None) from e

    def get(self, path: str) -> Any:
        return self._request("GET", path)

    def post(self, path: str, body: Any) -> Any:
        return self._request("POST", path, body)

    def patch(self, path: str, body: Any) -> Any:
        return self._request("PATCH", path, body)

    def put(self, path: str, body: Any) -> Any:
        return self._request("PUT", path, body)

    def delete(self, path: str) -> Any:
        return self._request("DELETE", path)

    def use(self, spool_id: int, grams: float) -> Any:
        """Record `grams` used from a spool (`PUT /spool/{id}/use`); negative grams give them back (undo)."""
        return self.put(f"spool/{int(spool_id)}/use", {"use_weight": grams})

    def ping(self) -> str:
        return self.get("info")["version"]

    def missing_fields(self) -> list[str]:
        """The kit's extra fields Spoolman does not have yet (`ensure_fields` makes them)."""
        existing: dict[str, set[str]] = {}
        out = []
        for entity, key, _ftype in EXTRA_FIELDS:
            if entity not in existing:
                existing[entity] = {f["key"] for f in self.get(f"field/{entity}")}
            if key not in existing[entity]:
                out.append(key)
        return out

    def ensure_fields(self) -> list[str]:
        created: list[str] = []
        existing: dict[str, set[str]] = {}
        for entity, key, ftype in EXTRA_FIELDS:
            if entity not in existing:
                existing[entity] = {f["key"] for f in self.get(f"field/{entity}")}
            if key in existing[entity]:
                continue
            self.post(f"field/{entity}/{key}", {"name": key, "order": 0, "field_type": ftype})
            created.append(key)
        return created
