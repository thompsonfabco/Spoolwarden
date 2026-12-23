"""Minimal client for the inventory service's Spoolman-shaped REST (urllib, JSON). Paths are relative to /api/v1.

`spoolman.py` re-exports these names (`Spoolman`, `SpoolmanError`) for the callers that still use them."""
from __future__ import annotations

import http.client
import json
import logging
import socket
import time
import urllib.error
import urllib.request
from typing import Any

from .secret_text import secrets

log = logging.getLogger(__name__)      # this module's logger
SAID_CHARS = 512        # the longest sentence of the service that may reach a caller (as a refusal's action)
CHANGE_REFUSED = (400, 405, 409, 422, 503)      # statuses with which the service refuses a change (503: maintenance)

MAINTENANCE_CODE = "inventory_maintenance"     # `code` of the built-in service's 503 that is raised before the request is looked at
UNCONFIRMED_CODE = "ent_db_unconfirmed"       # `code` of a 500 whose change may have been stored (api/commit_unknown.py)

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
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def refusal_text(method: str, path: str, status: int | None) -> str:
    """The text of an HTTP refusal: the request and the status only. The service's own body never joins it, because the
    callers show this text to a phone, a page or the command line."""
    return f"spoolman {method} {path} -> {status}"


def refusal_body(answer: urllib.error.HTTPError, limit: int | None = None) -> bytes:
    """What the service sent with a refusal, at most `limit` bytes; empty when it broke off, because the status is known
    all the same."""
    try:
        return answer.read(limit)
    except (http.client.HTTPException, OSError):
        return b""


def never_sent(request: urllib.request.Request, cause: BaseException) -> bool:
    """True when `cause` shows that nothing of `request` reached a service: its name was not found or the connection was
    refused. A lost connection or a time limit can also come after the request was sent, and after a redirect
    (urllib then puts `redirect_dict` on the request) the first service had it already."""
    refused = isinstance(cause, urllib.error.URLError) and isinstance(cause.reason, (ConnectionRefusedError, socket.gaierror))
    return refused and not hasattr(request, "redirect_dict")


def no_answer(cause: BaseException, *, unsure: bool = False, unsent: bool = False) -> "InventoryError":
    """The error for a service that did not answer because of `cause`. Its text never repeats the cause."""
    error = InventoryError("spoolman_unreachable", status=None, unsure=unsure)
    error.unsent = unsent
    late = isinstance(cause, TimeoutError) or isinstance(getattr(cause, "reason", None), TimeoutError)
    error.timed_out = late or getattr(cause, "timed_out", False) is True
    return error


def log_refusal(error: "InventoryError", size: int) -> None:
    """Log a refusal: the request, the status and the size of its body, never the body, which may hold a secret in a form
    no pattern knows. A missing record, a record in use and a valid database mode refusal are ordinary answers, so they
    stay at debug level."""
    from . import datastore_mode
    ordinary = error.status in (404, 409) or datastore_mode.refusal_from(error) is not None
    log.log(logging.DEBUG if ordinary else logging.WARNING, "%s (%d bytes)", error, size)


# said when an undo's credit was sent and its result is not known: nothing is credited again
UNRECONCILED_CREDIT = "The previous credit needs reconciliation. No additional credit was sent."


class InventoryError(Exception):
    def __init__(self, message: str, status: int | None = None, body: dict | None = None, *, unsure: bool = False):
        super().__init__(message)
        self.unsure = unsure          # a write was sent and its result is not known: it may have been stored
        self.unsent = False           # True when it is certain that the request never reached the service
        self.status = status          # the HTTP status of the refusal, None when the service did not answer
        self.body = body or {}        # the refusal's JSON object (e.g. `used_by` of a 409), empty when it had none
        self.timed_out = False        # True when the client itself gave up waiting for the answer
        self.change = True            # the client sets False for a read: only a refused change has a sentence to show

    @property
    def said(self) -> str:
        """The service's own sentence for a refused change (`message`, or the one `detail` entry of a 422) when it is one
        printable line of a fair length, else "". No password, token or user of an address in it is kept. A 503 with a `code`
        other than the maintenance one speaks of the database mode, which has its own path."""
        body = self.body if isinstance(self.body, dict) else {}
        unconfirmed = self.status == 500 and body.get("code") == UNCONFIRMED_CODE
        if not self.change or (not unconfirmed and self.status not in CHANGE_REFUSED) or (
                self.status == 503 and body.get("code", MAINTENANCE_CODE) != MAINTENANCE_CODE):
            return ""
        text, detail = body.get("message"), body.get("detail")
        if text is None and isinstance(detail, list) and len(detail) == 1 and isinstance(detail[0], dict):
            text = detail[0].get("msg")
        fair = isinstance(text, str) and len(text) <= SAID_CHARS and text.isprintable()
        return secrets(text.strip()) if fair else ""

    @property
    def shown(self) -> str:
        """The text for a person: the request and the status, and the service's sentence when it has one to show."""
        return f"{self}: {self.said}" if self.said else str(self)


class InventoryClient:
    def __init__(self, base_url: str, timeout: float = 15):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: Any = None, extra: dict | None = None) -> Any:
        from . import demo      # here: the demo imports this module
        if demo.is_on():        # the demo's own inventory answers; the real Spoolman is never reached
            return names_as_text(self._demo(method, path, body))
        url = f"{self.base_url}/api/v1/{path.lstrip('/')}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        headers.update(extra or {})
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = resp.status
                raw = resp.read()
        except urllib.error.HTTPError as e:
            log.debug("spoolman %s %s -> %d (%.1fms)", method, path, e.code, (time.monotonic() - t0) * 1000)
            sent = refusal_body(e)
            detail = sent.decode(errors="replace")[:4000]   # room for a whole database mode refusal, or the longest sentence
            refused = InventoryError(refusal_text(method, path, e.code), status=e.code, body=_object(detail))
            refused.change = method != "GET"
            refused.unsure = refused.change and refused.body.get("code") == UNCONFIRMED_CODE
            log_refusal(refused, len(sent))
            raise refused from e
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            log.debug("spoolman %s %s -> error=%s (%.1fms)", method, path, type(e).__name__, (time.monotonic() - t0) * 1000)
            # urllib wraps a failed connect or send in URLError; anything else came after the whole request was sent
            raise no_answer(e, unsure=method != "GET" and not isinstance(e, urllib.error.URLError),
                            unsent=never_sent(req, e)) from e
        log.debug("spoolman %s %s -> %d (%.1fms)", method, path, status, (time.monotonic() - t0) * 1000)
        if not raw:
            return None
        try:
            return names_as_text(json.loads(raw))
        except ValueError as e:
            raise InventoryError(f"bad response from spoolman {method} {path}: not JSON", status=status,
                                 unsure=method != "GET") from e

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

    def keyed(self, method: str, path: str, body: Any, headers: dict) -> Any:
        """A write with its idempotency headers (`inventory.outbox`)."""
        return self._request(method, path, body, headers)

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
