"""Serve native inventory locally or expose the certificate-authenticated Moonraker subset."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import tempfile
import ipaddress
import ssl
import csv
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
import io
import json
import logging
import math
import re
import time
from pathlib import Path
import sqlite3
import sys

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute

from .inventory_database import (LIST_FILTERS, InventoryInUse, NativeInventory, compat_record, create_empty,
                                 verify_snapshot, EFFECTS_VERSION)
from . import http_body, inventory_api_clients, inventory_meta, moonraker_takeover as takeover, tags
from .inventory_client import InventoryError
from .spoolman import EXTRA_FIELDS, SpoolmanError

DEFAULT_DATABASE = Path("/var/lib/spoolwarden-inventory/inventory.db")    # where --init-empty puts the store
LIST_KINDS = ("spool", "filament", "vendor")    # the record kinds that have list routes
PRINTER_PATCH_CAP = 16384    # largest body a printer address may PATCH (usage reports stay at 1024)
SWITCH_TTL = 5.0    # seconds the printer-edits switch read from the policy file is reused
POLICY_READ_CAP = 65536    # largest policy file the switch reader accepts
CLIENT_WRITE_CAP = 65536    # largest body a read-write client may send
COMPAT_INFO = {"version": "0.27.0", "name": "Spoolwarden inventory", "debug_mode": False, "db_type": "sqlite"}    # /info: the API version the Hub implements (clients branch on it), what is true of the store
EVENT_LISTENERS = 64    # most event sockets open at once
EVENT_PER_PEER = 4    # most event sockets one address keeps open
EVENT_PRINTER_SLOTS = 8    # of EVENT_LISTENERS, the ones only policy printers on the spool socket may take
EVENT_SEND_SECONDS = 2.0    # how long one event may take to reach one socket before that socket is dropped
LOOKUP_ROUTES = ("location", "material", "lot-number")    # the lookup lists a client may read
_NUMBER, _WHOLE, _TEXT, _FLAG, _MAP = "number", "whole number", "text", "true or false", "object"    # the value kinds a client may send
# What a client may write on each kind, and the kind of each value. Any other key is ignored.
CLIENT_FIELDS = {
    "vendor": {"name": _TEXT, "comment": _TEXT, "empty_spool_weight": _NUMBER, "external_id": _TEXT, "extra": _MAP},
    "filament": {"name": _TEXT, "vendor_id": _WHOLE, "material": _TEXT, "price": _NUMBER, "density": _NUMBER,
                 "diameter": _NUMBER, "weight": _NUMBER, "spool_weight": _NUMBER, "article_number": _TEXT,
                 "comment": _TEXT, "settings_extruder_temp": _WHOLE, "settings_bed_temp": _WHOLE, "color_hex": _TEXT,
                 "external_id": _TEXT, "multi_color_hexes": _TEXT, "multi_color_direction": _TEXT, "extra": _MAP},
    "spool": {"first_used": _TEXT, "last_used": _TEXT, "filament_id": _WHOLE, "price": _NUMBER,
              "initial_weight": _NUMBER, "spool_weight": _NUMBER, "remaining_weight": _NUMBER, "used_weight": _NUMBER,
              "location": _TEXT, "lot_nr": _TEXT, "comment": _TEXT, "archived": _FLAG, "extra": _MAP},
}
CLIENT_REQUIRED = {"vendor": ("name",), "filament": ("density", "diameter"), "spool": ("filament_id",)}    # what a new record needs


def _export_csv(inventory, kind):
    from .csv_io import safe_cell
    from .inventory_backends import MAX_CSV_BYTES

    fields = (("id", "filament_id", "filament_name", "location", "initial_weight", "remaining_weight",
               "used_weight", "archived", "first_used", "last_used") if kind == "spools" else
              ("id", "vendor_id", "vendor_name", "name", "material", "color_hex", "weight", "diameter", "density"))
    output = bytearray()
    line = io.StringIO(newline="")
    writer = csv.writer(line)

    def append(cells):
        line.seek(0)
        line.truncate()
        writer.writerow([safe_cell(cell) for cell in cells])
        data = line.getvalue().encode("utf-8")
        if len(output) + len(data) > MAX_CSV_BYTES:
            raise SpoolmanError("inventory export exceeds size limit", 413)
        output.extend(data)

    append((*fields, "additional_fields"))
    parent = "filament" if kind == "spools" else "vendor"
    for record in inventory.export_rows(kind):
        related = record.pop(parent, None) or {}
        record[parent + "_id"] = related.get("id")
        record[parent + "_name"] = related.get("name")
        values = [record.pop(key, None) for key in fields]
        append((*values, json.dumps(record, ensure_ascii=False, sort_keys=True)))
    return Response(bytes(output), media_type="text/csv")


def _store_identity(database):
    stat = database.stat()
    return hashlib.sha256(f"{stat.st_dev}:{stat.st_ino}".encode()).hexdigest()


def _writer_proof(database):
    from . import work_admission

    store = _store_identity(database)
    prefix = f".writer-{store}-"
    suffix = ".admission-lock"
    active = []
    for path in database.parent.glob(prefix+"*"+suffix):
        fingerprint = path.name[len(prefix):-len(suffix)]
        try:
            with work_admission.lease(path, exclusive=True):
                pass
        except work_admission.WorkBusy:
            active.append(fingerprint)
    return {"store":store,"writer_cas":sorted(active)}


def _is_id(text):
    return text.isascii() and text.isdigit()


def printer_edits_from_policy(path: Path):
    """A reader of the D7 switch: `"printer_edits": true` in the policy file; false when it is missing or invalid."""
    seen = [-SWITCH_TTL, False]     # [when it was read, what it said]

    def read():
        now = time.monotonic()
        if now - seen[0] >= SWITCH_TTL:
            try:
                with path.open("rb") as file:
                    data = file.read(POLICY_READ_CAP + 1)
                info = json.loads(data) if len(data) <= POLICY_READ_CAP else None
                value = isinstance(info, dict) and info.get("printer_edits") is True
            except (OSError, ValueError):
                value = False
            seen[:] = [now, value]
        return seen[1]

    return read


def printer_allows(method, operation, edits_on):
    """What a printer address may do on the 7912 listener: reads, Moonraker's usage report, and (switch) spool edits."""
    if method == "GET":
        return ((len(operation) == 1 and operation[0] in (*LIST_KINDS, "info", "health"))
                or (len(operation) == 2 and (operation[0] in ("field", "setting")
                                             or (operation[0] == "spool" and _is_id(operation[1])))))
    spool = len(operation) >= 2 and operation[0] == "spool" and _is_id(operation[1])
    if method == "PUT":
        return spool and len(operation) == 3 and operation[2] == "use"
    return method == "PATCH" and spool and len(operation) == 2 and edits_on()


def clients_from_file(path):
    """A reader of the client list file, reused for SWITCH_TTL seconds; EMPTY (nobody admitted) when there is no file."""
    seen = [-SWITCH_TTL, inventory_api_clients.EMPTY]     # [when it was read, what it said]

    def read():
        now = time.monotonic()
        if now - seen[0] >= SWITCH_TTL:
            seen[:] = [now, inventory_api_clients.EMPTY if path is None else inventory_api_clients.read(path)]
        return seen[1]

    return read


def client_route(method, operation):
    """How the full scope of the compatible API treats a request: "ok" (served), "method" (a route that does not take
    this method) or "none" (not part of the scope, answered like an unknown path)."""
    count, first = len(operation), operation[0] if operation else ""
    if count == 1 and first in LIST_KINDS:
        allowed = ("GET", "POST")
    elif count == 1 and (first in LOOKUP_ROUTES or first in ("info", "health")):
        allowed = ("GET",)
    elif count == 2 and first in LIST_KINDS:
        allowed = ("GET", "PATCH", "DELETE")
    elif count == 3 and first == "spool" and operation[2] in ("use", "measure"):
        allowed = ("PUT",)
    elif method == "GET" and count == 2 and first in ("field", "setting"):
        allowed = ("GET",)
    elif method == "POST" and (count == 3 and first == "field" or operation == ["setting", "currency"]):
        allowed = ("POST",)
    else:
        return "none"
    return "ok" if method in allowed else "method"


def _kind_ok(value, kind):
    if kind == _FLAG:
        return type(value) is bool
    if kind == _MAP:
        return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
    if kind == _TEXT:
        return isinstance(value, str)
    if kind == _WHOLE:
        return type(value) is int
    return type(value) in (int, float) and math.isfinite(value)


def clean_client_body(kind, body, *, creating):
    """What a client may write of `body`: the known keys of the kind, each of the right kind (null clears one).
    InventoryError (422) for a wrong value, or a missing one on a new record."""
    allowed = CLIENT_FIELDS[kind]
    clean = {key: value for key, value in body.items() if key in allowed}
    for key, value in clean.items():
        if value is not None and not _kind_ok(value, allowed[key]):
            raise InventoryError(f"{key} must be a {allowed[key]}", 422)
    if creating:
        for key in CLIENT_REQUIRED[kind]:
            if clean.get(key) is None:
                raise InventoryError(f"{key} is required", 422)
        for key in ("density", "diameter"):
            if kind == "filament" and not clean[key] > 0:
                raise InventoryError(f"{key} must be above 0", 422)
    return clean


def _client_id(text):
    if not re.fullmatch(r"-?[0-9]{1,19}", text):
        raise InventoryError("the id must be a whole number", 422)
    value = int(text)
    if not 1 <= value < 2**63:
        raise InventoryError("missing inventory record", 404)
    return value


def _client_flag(text):
    lowered = text.lower()
    if lowered in ("1", "on", "t", "true", "y", "yes"):
        return True
    if lowered in ("0", "off", "f", "false", "n", "no"):
        return False
    raise InventoryError("allow_archived must be true or false", 422)


def _client_number(text, name):
    try:
        return int(text)
    except ValueError:
        raise InventoryError(f"{name} must be a whole number", 422) from None


def create_app(database: Path, *, moonraker_only=False, legacy_policy: Path | None = None,
               nfc_read_only=False, writer_ca=None, meta: Path | None = None, printer_edits=False,
               api_clients=None):
    if nfc_read_only and (moonraker_only or legacy_policy is not None):
        raise ValueError("NFC-only TLS service cannot share stock Moonraker routes")
    if legacy_policy is not None:
        moonraker_only = True

    @asynccontextmanager
    async def lifespan(app):
        if writer_ca is None:
            yield
        else:
            from . import work_admission
            path = database.with_name(f".writer-{_store_identity(database)}-{writer_ca}.admission-lock")
            with work_admission.lease(path):
                yield

    meta_path = meta if meta is not None else database.with_name(inventory_meta.PATH.name)
    legacy = legacy_policy is not None
    edits_on = printer_edits if callable(printer_edits) else (lambda: bool(printer_edits))
    clients_now = api_clients if callable(api_clients) else clients_from_file(api_clients)    # the client list, as of a few seconds ago

    path_uri = database.resolve().as_uri()
    uri = path_uri + "?mode=rw"

    reports: dict[str, tuple[int, int]] = {}
    nfc_reads: dict[str, tuple[int, int]] = {}
    listeners: dict[str, set] = {kind: set() for kind in LIST_KINDS}    # the open event sockets of each kind
    printer_sockets: set = set()    # the open spool sockets of policy printers (they may use the reserved slots)
    log = logging.getLogger("uvicorn.error")

    def standing(connection, *, nfc=False):
        """(status, is a registered printer, client role) of a peer on the listener; 200 when it may be served."""
        if (nfc or legacy_policy is not None) and "origin" in connection.headers:
            return 403, False, None
        if legacy_policy is None:
            return 200, False, None
        try:
            policy, armed = takeover.read_admission(legacy_policy)
        except (OSError, ValueError):
            return 503, False, None
        host = connection.client.host if connection.client is not None else None
        if nfc:
            return (200 if armed else 503) if policy is not None and host in policy.nfc_readers else 403, False, None
        printer = policy is not None and host in policy.clients
        role = clients_now().role_for(host) if host is not None else None
        if not printer and role is None:
            return 403, False, None
        return (200 if armed else 503), printer, role

    def admission(connection, *, nfc=False) -> int:
        return standing(connection, nfc=nfc)[0]

    def rate_ok(peer: str, *, nfc=False) -> bool:
        reads = nfc_reads if nfc else reports
        minute = int(time.monotonic() // 60)
        seen, count = reads.get(peer, (-1, 0))
        if seen != minute:
            count = 0
        # Bound retained state even if the root-managed allowlist changes.
        if peer not in reads and len(reads) >= takeover.MAX_CLIENTS:
            reads.clear()
        reads[peer] = (minute, count + 1)
        return count < 240

    def read_nfc_identity(uid):
        with closing(sqlite3.connect(path_uri + "?mode=ro", uri=True, timeout=2)) as db:
            return NativeInventory(db).nfc_identity(uid)

    async def nfc_lookup(request):
        headers = {"Cache-Control": "no-store"}
        status = admission(request, nfc=True)
        if status != 200:
            return JSONResponse({"message": "reader not allowed or inventory not ready"}, status_code=status,
                                headers=headers)
        if request.client is not None and not rate_ok(request.client.host, nfc=True):
            return JSONResponse({"message": "reader lookup rate exceeded"}, status_code=429, headers=headers)
        raw = request.path_params["uid"]
        if len(raw) > 59 or request.url.query:
            return JSONResponse({"message": "invalid tag UID"}, status_code=422, headers=headers)
        try:
            uid = tags.normalize_uid(raw)
            if len(uid.split(":")) > 20:
                raise ValueError("tag too long")
            result = await run_in_threadpool(read_nfc_identity, uid)
            return JSONResponse(result, headers=headers)
        except ValueError:
            return JSONResponse({"message": "invalid tag UID"}, status_code=422, headers=headers)
        except SpoolmanError as exc:
            return JSONResponse({"message": str(exc)}, status_code=exc.status or 503, headers=headers)
        except sqlite3.Error:
            return JSONResponse({"message": "inventory database unavailable"}, status_code=503, headers=headers)

    def probe():
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            db.execute("SELECT s.id FROM spool s JOIN filament f ON f.id=s.filament_id LIMIT 1").fetchone()

    async def readiness(request):
        if request.client is None or request.client.host != "127.0.0.1" or "origin" in request.headers:
            return JSONResponse({"message": "not authorized"}, status_code=403)
        try:
            takeover.read_admission(legacy_policy)
            await run_in_threadpool(probe)
        except (OSError, ValueError, sqlite3.Error):
            return JSONResponse({"message": "not ready"}, status_code=503)
        return JSONResponse({"name": takeover.NAME})

    def meta_call(use, *, write=False, fallback=None):
        """Run `use(db)` on the meta file; `fallback()` answers a read when the file is absent (an older store)."""
        if not meta_path.exists():
            if write or fallback is None:
                raise SpoolmanError("inventory meta file is missing", 503)
            return fallback()
        try:
            with closing(inventory_meta.open_meta(meta_path, write=write)) as db:
                return use(db)
        except ValueError as exc:
            raise SpoolmanError(str(exc), 422) from None
        except sqlite3.Error:
            raise SpoolmanError("inventory meta file unavailable", 503) from None

    def static_fields(entity):
        return [{"key": key, "name": key, "field_type": typ} for ent, key, typ in EXTRA_FIELDS if ent == entity]

    def field_entity(name):
        if name not in inventory_meta.ENTITIES:
            raise SpoolmanError("unknown field entity", 404)
        return name

    def meta_operation(operation, method, body):
        """The field and setting routes."""
        if operation[0] == "field":
            entity = field_entity(operation[1])
            if len(operation) == 2 and method == "GET":
                return meta_call(lambda db: inventory_meta.list_fields(db, entity),
                                 fallback=lambda: static_fields(entity))
            if len(operation) == 3 and method == "POST":
                return meta_call(lambda db: inventory_meta.set_field(db, entity, operation[2], body), write=True)
        elif len(operation) == 2 and method == "GET":
            found = meta_call(lambda db: inventory_meta.get_setting(db, operation[1]),
                              fallback=lambda: ({"value": json.dumps(inventory_meta.DEFAULT_CURRENCY),
                                                 "is_set": False, "type": "string"}
                                                if operation[1] == "currency" else None))
            if found is None:
                raise SpoolmanError("unknown setting", 404)
            return found
        elif operation == ["setting", "currency"] and method == "POST":
            value = body.get("value")
            if isinstance(value, str) and value.startswith('"'):
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
            return meta_call(lambda db: inventory_meta.set_currency(db, value), write=True)
        raise SpoolmanError("unsupported inventory operation", 405)

    def list_query(request):
        params = request.query_params
        try:
            limit = params.get("limit")
            return dict(allow_archived=params.get("allow_archived", "false").lower() == "true",
                        limit=None if limit is None else int(limit), offset=int(params.get("offset", "0")),
                        sort=params.get("sort", "id:asc"))
        except ValueError:
            raise SpoolmanError("limit and offset must be whole numbers", 422) from None

    def station_action(inventory, request, method, operation, body):
        # Only the existing trusted native local inventory interface, never
        # the exposed printer/client compatibility listeners.
        if request.client is None or request.client.host != "127.0.0.1" or "origin" in request.headers:
            raise InventoryError("station action access requires the local Hub", status=403)
        if request.url.query:
            raise InventoryError("unexpected station action query", status=422)
        if method == "GET" and operation == ["station-actions", "status"]:
            version, = inventory.db.execute("PRAGMA user_version").fetchone()
            return JSONResponse({"version": version, "store": _store_identity(database)},
                                headers={"Cache-Control": "no-store"})
        if method == "GET" and operation == ["station-actions"]:
            version = inventory._require_receipts()
            return JSONResponse({"version": version, "store": _store_identity(database)},
                                headers={"Cache-Control": "no-store"})
        if method == "GET" and operation == ["station-actions", "catalog"]:
            store = _store_identity(database)
            catalog = inventory.station_catalog()
            if store != _store_identity(database):
                raise InventoryError("inventory store changed", status=409)
            from .inventory_database import station_snapshot_digest
            return JSONResponse({"store": store, "catalog": catalog, "digest": station_snapshot_digest(catalog)},
                                headers={"Cache-Control": "no-store"})
        if method == "POST" and len(operation) == 4 and operation[3] == "fence":
            if set(body) != {"authority", "store"}:
                raise InventoryError("invalid station reconciliation body", status=422)
            if body["store"] != _store_identity(database):
                raise InventoryError("inventory store changed", status=409)
            result = inventory.station_fence_receipt(operation[1], operation[2], body["authority"])
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        if method != "POST" or len(operation) != 3:
            raise InventoryError("unsupported station action operation", status=405)
        if set(body) in ({"authority", "store", "uid", "expected_digest", "plan", "intent_digest"},
                         {"authority", "store", "uid", "expected_digest", "plan", "intent_digest", "context"}):
            if body["store"] != _store_identity(database):
                raise InventoryError("inventory store changed", status=409)
            result = inventory.station_create_receipt(operation[1], operation[2], body["authority"], uid=body["uid"],
                         expected_digest=body["expected_digest"], plan=body["plan"], intent_digest=body["intent_digest"],
                         context=body.get("context"))
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        if set(body) == {"authority", "store", "uid", "spool_id", "expected_digest",
                         "catalog_digest", "plan", "intent_digest"}:
            if body["store"] != _store_identity(database):
                raise InventoryError("inventory store changed", status=409)
            if type(body["spool_id"]) is not int or not 1 <= body["spool_id"] <= 2**31 - 1:
                raise InventoryError("invalid station spool identity", status=422)
            result = inventory.station_return_receipt(operation[1], operation[2], body["authority"],
                         uid=body["uid"], spool_id=body["spool_id"], expected_digest=body["expected_digest"],
                         catalog_digest=body["catalog_digest"], plan=body["plan"], intent_digest=body["intent_digest"])
            return JSONResponse(result, headers={"Cache-Control": "no-store"})
        if set(body) != {"authority", "store", "uid", "spool_id", "expected_digest",
                         "remaining_g", "intent_digest"}:
            raise InventoryError("invalid station action body", status=422)
        if body["store"] != _store_identity(database):
            raise InventoryError("inventory store changed", status=409)
        if type(body["spool_id"]) is not int or not 1 <= body["spool_id"] <= 2**31 - 1:
            raise InventoryError("invalid station spool identity", status=422)
        if not isinstance(body["intent_digest"], str):
            raise InventoryError("station intent digest is required", status=422)
        result = inventory.station_weight_receipt(
            operation[1], operation[2], body["authority"], uid=body["uid"],
            spool_id=body["spool_id"], expected_digest=body["expected_digest"],
            remaining_g=body["remaining_g"], intent_digest=body["intent_digest"])
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    def station_effect(inventory, request, method, operation, body):
        if request.client is None or request.client.host != "127.0.0.1" or "origin" in request.headers:
            raise InventoryError("station effect access requires the local Hub", status=403)
        if method == "GET" and operation == ["station-effects"]:
            params = request.query_params
            if (len(params.multi_items()) != len(params) or "authority" not in params
                    or set(params) - {"authority", "limit", "after", "kind", "pending"}):
                raise InventoryError("invalid station effect listing query", status=422)
            limit, after = params.get("limit", "50"), params.get("after", "0")
            pending = params.get("pending", "false")
            if not re.fullmatch(r"[0-9]{1,2}", limit) or not re.fullmatch(r"[0-9]{1,19}", after) or pending not in ("true", "false"):
                raise InventoryError("invalid station effect listing query", status=422)
            result = inventory.station_effects(params["authority"], limit=int(limit), after=int(after),
                                               kind=params.get("kind"), pending=pending == "true")
        elif method == "POST" and operation in (["station-effects", "profile-queued"],
                                                ["station-effects", "profile-lines-reconciled"]):
            if request.url.query or set(body) != {"authority", "store", "sequences"}:
                raise InventoryError("invalid station effect acknowledgement", status=422)
            if body["store"] != _store_identity(database):
                raise InventoryError("inventory store changed", status=409)
            acknowledge = (inventory.acknowledge_profile_requests if operation[1] == "profile-queued"
                           else inventory.acknowledge_profile_lines)
            result = acknowledge(body["authority"], body["sequences"])
        else:
            raise InventoryError("unsupported station effect operation", status=405)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    def dispatch(request, body):
        if moonraker_only and not legacy:
            operation = ["spool", str(request.path_params["spool_id"])]
            if request.method == "PUT":
                operation.append("use")
        else:
            operation = request.path_params["operation"].strip("/").split("/")
        method = request.method
        if method == "HEAD":
            method = "GET"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
            inventory = NativeInventory(db)
            if operation[0] == "station-actions" and not moonraker_only and not legacy:
                return station_action(inventory, request, method, operation, body)
            if operation[0] == "station-effects" and not moonraker_only and not legacy:
                return station_effect(inventory, request, method, operation, body)
            if operation[0] == "station-receipts" and len(operation) in (1, 3) and not moonraker_only and not legacy:
                # The Hub's native client is loopback-only; neither a browser
                # origin nor a compatibility listener may recover receipts.
                if request.client is None or request.client.host != "127.0.0.1" or "origin" in request.headers:
                    raise InventoryError("station receipt access requires the local Hub", status=403)
                if method != "GET":
                    raise InventoryError("station receipts are read-only", status=405)
                authority = request.query_params.get("authority")
                if len(operation) == 1:
                    params = request.query_params
                    if (authority is None or len(params.multi_items()) != len(params)
                            or set(params) - {"authority", "limit", "after"}):
                        raise InventoryError("invalid station receipt listing query", status=422)
                    raw_limit = params.get("limit", "50")
                    if not re.fullmatch(r"[0-9]{1,3}", raw_limit):
                        raise InventoryError("invalid station receipt page size", status=422)
                    cursor = params.get("after")
                    after = cursor.split("/") if cursor is not None else None
                    result = inventory.station_pending_receipts(authority, limit=int(raw_limit), after=after)
                    return JSONResponse(result, headers={"Cache-Control": "no-store"})
                if len(request.query_params.multi_items()) != 1 or authority is None:
                    raise InventoryError("inventory generation is required", status=422)
                result = inventory.station_receipt(operation[1], operation[2], authority)
                if result is None:
                    raise InventoryError("station receipt not found", status=404)
                return JSONResponse(result, headers={"Cache-Control": "no-store"})
            if len(operation) == 2 and operation[0] == "export" and operation[1] in ("spools", "filaments"):
                if method != "GET":
                    raise SpoolmanError("unsupported inventory operation", 405)
                if request.query_params.get("fmt", "csv") != "csv":
                    raise SpoolmanError("unsupported inventory export format", 422)
                return _export_csv(inventory, operation[1])
            if operation == ["health"] and method == "GET":
                return {"status": "healthy"}
            if operation[0] in ("field", "setting") and len(operation) > 1:
                return meta_operation(operation, method, body)
            if operation == ["info"] and method == "GET":
                db.execute("SELECT s.payload, f.payload, v.payload FROM spool s "
                           "JOIN filament f ON f.id=s.filament_id LEFT JOIN vendor v ON v.id=f.vendor_id LIMIT 0")
                if request.query_params.get("writer_authority") == "true" and not legacy:
                    return _writer_proof(database)
                return dict(COMPAT_INFO)
            kind = operation[0]
            if kind not in ("vendor", "filament", "spool"):
                raise SpoolmanError("unknown inventory operation", 404)
            if len(operation) == 1:
                if method == "POST":
                    return getattr(inventory, "create_" + kind)(body)
                if method == "GET":
                    try:
                        found, total = inventory.page(kind, **list_query(request))
                    except ValueError as exc:
                        raise SpoolmanError(str(exc), 422) from None
                    return JSONResponse(found, headers={"X-Total-Count": str(total)})
            elif len(operation) in (2, 3) and _is_id(operation[1]):
                key = int(operation[1])
                if len(operation) == 2 and kind in ("filament", "spool"):
                    if method == "GET":
                        return getattr(inventory, "get_" + kind)(key)
                if len(operation) == 2 and method == "PATCH":
                    return getattr(inventory, "update_" + kind)(key, body)
                if len(operation) == 2 and method == "DELETE":
                    if kind == "spool":
                        return inventory.archive_spool(key)
                    try:
                        getattr(inventory, "delete_" + kind)(key)
                    except InventoryInUse as exc:
                        return JSONResponse({"message": str(exc), "used_by": exc.used_by}, status_code=409)
                    return Response(status_code=204)
                if kind == "spool" and operation[2:] == ["use"] and method == "PUT":
                    if set(body) == {"use_length"}:
                        length = body["use_length"]
                        if legacy_policy is not None and (type(length) not in (int, float) or
                                not math.isfinite(length) or not 0 < length <= 100_000):
                            raise SpoolmanError("invalid or excessive extrusion length", 422)
                        return inventory.record_usage(key, length_mm=length)
                    if not moonraker_only and set(body) == {"use_weight"}:
                        return inventory.record_usage(key, body["use_weight"])
                    raise SpoolmanError("expected one usage measurement", 422)
            raise SpoolmanError("unsupported inventory operation", 405)

    def dispatch_admitted(request, body):
        if request.method in ("GET", "HEAD"):
            return dispatch(request, body)
        from . import work_admission
        try:
            with work_admission.lease(work_admission.inventory_lock(database)):
                return dispatch(request, body)
        except work_admission.WorkBusy:
            raise SpoolmanError("Inventory maintenance is in progress", 503) from None

    def client_fields(entity, rows):
        return [{**{key: value for key, value in row.items() if value is not None}, "entity_type": entity} for row in rows]

    def client_meta(operation, method, body):
        """The field and setting routes for a client: lists as fields, a currency posted as a JSON text."""
        if operation[0] == "field":
            if operation[1] not in inventory_meta.ENTITIES:
                raise InventoryError("the field entity must be vendor, filament or spool", 422)
            entity = operation[1]
            if method == "GET":
                return client_fields(entity, meta_call(lambda db: inventory_meta.list_fields(db, entity),
                                                       fallback=lambda: static_fields(entity)))
            try:
                return client_fields(entity, meta_call(
                    lambda db: (inventory_meta.set_field(db, entity, operation[2], body),
                                inventory_meta.list_fields(db, entity))[1], write=True))
            except InventoryError as exc:
                if "cannot be changed" in str(exc):
                    raise InventoryError("Field type cannot be changed.", 400) from None
                raise
        if method == "GET":
            return meta_operation(operation, method, {})
        if not isinstance(body, str):
            raise InventoryError("the value must be text", 422)
        try:
            value = json.loads(body)
        except ValueError as exc:
            raise InventoryError(str(exc), 400) from None
        return meta_call(lambda db: inventory_meta.set_currency(db, value), write=True)

    def client_dispatch(method, operation, query, body):
        """Serve a request of the full scope. Returns (answer, events); an event is (kind, type, record)."""
        first = operation[0]
        if first in ("field", "setting"):
            return client_meta(operation, method, body), []
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
            inventory = NativeInventory(db, compat=True)
            if first == "health":
                return {"status": "healthy"}, []
            if first == "info":
                db.execute("SELECT s.payload, f.payload, v.payload FROM spool s "
                           "JOIN filament f ON f.id=s.filament_id LEFT JOIN vendor v ON v.id=f.vendor_id LIMIT 0")
                return dict(COMPAT_INFO), []
            if first in LOOKUP_ROUTES:
                return inventory.lookup(first), []
            kind = first
            events = []

            def event(what, record):
                events.append((kind, what, compat_record(kind, record)))
                return events[-1][2]

            if len(operation) == 1 and method == "POST":
                return event("added", getattr(inventory, "create_" + kind)(clean_client_body(kind, body, creating=True))), events
            if len(operation) == 1:
                names = {name: query[name] for name in LIST_FILTERS[kind] if name in query}
                limit = query.get("limit")
                try:
                    found, total = inventory.page(
                        kind, allow_archived=_client_flag(query.get("allow_archived", "false")),
                        limit=None if limit is None else _client_number(limit, "limit"),
                        offset=_client_number(query.get("offset", "0"), "offset"), sort=query.get("sort", "id:asc"),
                        filters=names)
                except ValueError as exc:
                    raise InventoryError(str(exc), 422) from None
                return JSONResponse([compat_record(kind, doc) for doc in found],
                                    headers={"X-Total-Count": str(total)}), []
            key = _client_id(operation[1])
            try:
                if len(operation) == 2 and method == "GET":
                    return compat_record(kind, getattr(inventory, "get_" + kind)(key)), []
                if len(operation) == 2 and method == "PATCH":
                    return event("updated", getattr(inventory, "update_" + kind)(
                        key, clean_client_body(kind, body, creating=False))), events
                if len(operation) == 2:
                    if kind == "spool":
                        event("deleted", inventory.archive_spool(key))
                    else:
                        record = getattr(inventory, "get_" + kind)(key)
                        try:
                            getattr(inventory, "delete_" + kind)(key)
                        except InventoryInUse as exc:
                            return JSONResponse({"message": str(exc), "used_by": exc.used_by}, status_code=409), []
                        event("deleted", record)
                    return {"message": "Success!"}, events
                if operation[2] == "measure":
                    if not isinstance(body.get("weight"), (int, float)) or isinstance(body.get("weight"), bool):
                        raise InventoryError("weight must be a number", 422)
                    try:
                        return event("updated", inventory.measure(key, body["weight"])), events
                    except InventoryError as exc:
                        if exc.status == 404:
                            raise InventoryError("Spool not found.", 400) from None
                        raise
                if ("use_weight" in body) == ("use_length" in body):
                    raise InventoryError("Only specify either use_weight or use_length." if body else
                                        "Either use_weight or use_length must be specified.", 400)
                name = "use_weight" if "use_weight" in body else "use_length"
                if not _kind_ok(body[name], _NUMBER):
                    raise InventoryError(f"{name} must be a number", 422)
                return event("updated", inventory.record_usage(
                    key, body[name]) if name == "use_weight" else inventory.record_usage(key, length_mm=body[name])), events
            except InventoryError as exc:
                if exc.status == 404 and str(exc).startswith("missing inventory"):
                    raise InventoryError(f"No {kind} with ID {key} found.", 404) from None
                raise

    def client_dispatch_admitted(method, operation, query, body):
        if method == "GET":
            return client_dispatch(method, operation, query, body)
        from . import work_admission
        try:
            with work_admission.lease(work_admission.inventory_lock(database)):
                return client_dispatch(method, operation, query, body)
        except work_admission.WorkBusy:
            raise InventoryError("Inventory maintenance is in progress", 503) from None

    async def publish(events):
        """Tell the open event sockets of each kind what a write changed."""
        for kind, what, record in events:
            message = {"type": what, "resource": kind, "payload": record,
                       "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
            for socket in list(listeners[kind]):
                try:
                    await asyncio.wait_for(socket.send_json(message), EVENT_SEND_SECONDS)
                except Exception:   # a socket that cannot take the event is dropped; the write itself has succeeded
                    listeners[kind].discard(socket)

    def client_failure(exc):
        """The answer to a failed client request, worded as the other inventory servers word theirs."""
        if isinstance(exc, InventoryError):
            status, text = exc.status or 503, str(exc)
            if text.startswith("missing inventory"):
                text = "No " + text[len("missing inventory "):] + " found."
        elif isinstance(exc, http_body.BodyTooLarge):
            return JSONResponse({"message": "inventory request too large"}, status_code=413)
        elif isinstance(exc, sqlite3.Error) and not isinstance(exc, sqlite3.IntegrityError):
            return JSONResponse({"message": "inventory database unavailable"}, status_code=503)
        else:
            status, text = 422, "invalid inventory record"
        if status == 422:
            return JSONResponse({"detail": [{"loc": ["body"], "msg": text, "type": "value_error"}]}, status_code=422)
        return JSONResponse({"message": text}, status_code=status)

    async def client_endpoint(request, method, operation):
        """The full scope of the compatible API, for a listed client."""
        route = client_route(method, operation)
        if route != "ok":
            return JSONResponse({"detail": "Not Found" if route == "none" else "Method Not Allowed"},
                                status_code=404 if route == "none" else 405)
        write = method != "GET"
        if write and not rate_ok(request.client.host):
            return JSONResponse({"message": "inventory write rate exceeded"}, status_code=429)
        try:
            body = {}
            if method in ("POST", "PUT", "PATCH"):
                if request.headers.get("origin") or request.headers.get("content-type", "").split(";")[0] != "application/json":
                    return JSONResponse({"message": "expected a local JSON client"}, status_code=415)
                if operation[:2] == ["setting", "currency"]:
                    try:
                        body = json.loads(await http_body.read_bytes(request, CLIENT_WRITE_CAP))
                    except ValueError:
                        raise InventoryError("the body must be JSON", 422) from None
                else:
                    body = await http_body.read_json_object(request, cap=CLIENT_WRITE_CAP)
            answer, events = await run_in_threadpool(client_dispatch_admitted, method, operation,
                                                     dict(request.query_params), body)
            if write:
                log.info("Inventory write accepted: peer=%s %s %s", request.client.host, method, "/".join(operation))
            await publish(events)
            return answer if isinstance(answer, Response) else JSONResponse(answer)
        except (InventoryError, http_body.BodyTooLarge, http_body.BadBody, ValueError, TypeError, OverflowError,
                sqlite3.Error) as exc:
            return client_failure(exc)

    async def endpoint(request):
        status, printer, role = standing(request)
        if status != 200:
            return JSONResponse({"message": "printer not allowed or inventory not ready"}, status_code=status)
        if legacy:
            # A printer address reads, reports usage and, with the switch, edits a spool: nothing else (3.1(3)). A listed
            # client reads the full scope and, when it may write, writes it.
            method = "GET" if request.method == "HEAD" else request.method
            operation = request.path_params["operation"].strip("/").split("/")
            host = request.client.host if request.client is not None else None
            # A registered printer writes as a client only through an entry for its exact address (R6-S1): a network
            # entry that covers it gives reads.
            writes = (clients_now().exact_role(host) if printer else role) == inventory_api_clients.READ_WRITE
            if role is not None and (method == "GET" or writes):
                return await client_endpoint(request, method, operation)
            if role is not None and method != "GET" and client_route(method, operation) == "none":
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            if printer and method == "GET" and (printer_allows(method, operation, edits_on)
                                                or (len(operation) == 2 and operation[0] == "spool")):
                # Reads are answered by the client path, so a printer address sees what a listed client sees (sort,
                # record shape, a bad id). A spool route with an id that is no number reaches it only to be refused as it
                # refuses it; nothing else is added to what a printer address may read.
                return await client_endpoint(request, method, operation)
            if not printer or not printer_allows(method, operation, edits_on):
                if method == "GET":
                    return JSONResponse({"detail": "Not Found"}, status_code=404)      # as an unknown path is answered
                return JSONResponse({"message": "not allowed from a printer address"}, status_code=403)
            if request.method in ("PUT", "PATCH") and not rate_ok(request.client.host):
                return JSONResponse({"message": "printer usage rate exceeded"}, status_code=429)
        try:
            body = {}
            if request.method in ("POST", "PUT", "PATCH"):
                if request.headers.get("origin") or request.headers.get("content-type", "").split(";")[0] != "application/json":
                    return JSONResponse({"message": "expected a local JSON client"}, status_code=415)
                cap = (PRINTER_PATCH_CAP if request.method == "PATCH" else 1024) if legacy else 1 << 20
                body = await http_body.read_json_object(request, cap=cap)
            result = await run_in_threadpool(dispatch_admitted, request, body)
            if legacy and request.method in ("PUT", "PATCH"):
                await publish([("spool", "updated", compat_record("spool", result))])
            if legacy and request.method == "PUT":
                log.info("Moonraker inventory usage accepted: peer=%s spool=%s", request.client.host, result["id"])
                return JSONResponse({"id": result["id"]})
            if moonraker_only and not legacy:
                return JSONResponse({"id": result["id"]})
            return result if isinstance(result, Response) else JSONResponse(result)
        except SpoolmanError as exc:
            return JSONResponse({"message": str(exc)}, status_code=exc.status or 503)
        except http_body.BodyTooLarge:
            return JSONResponse({"message": "inventory request too large"}, status_code=413)
        except (http_body.BadBody, ValueError, TypeError, OverflowError, sqlite3.IntegrityError):
            return JSONResponse({"message": "invalid inventory record"}, status_code=422)
        except sqlite3.Error:
            return JSONResponse({"message": "inventory database unavailable"}, status_code=503)

    def event_socket(kind):
        async def serve(socket):
            # Moonraker gates extrusion reporting on the spool connection; clients follow every kind through it.
            # Events come from writes made through this listener.
            status, printer, _ = standing(socket)
            host = socket.client.host if socket.client is not None else None
            held = [s for group in listeners.values() for s in group]
            # One address holds few sockets, and the last slots are for printers' spool sockets (a printer reports
            # extrusion only while its spool socket is open).
            reserved = printer and kind == "spool"
            if ("origin" in socket.headers or status != 200 or len(held) >= EVENT_LISTENERS
                    or sum(1 for s in held if s.client is not None and s.client.host == host) >= EVENT_PER_PEER
                    or (not reserved and len(held) - len(printer_sockets) >= EVENT_LISTENERS - EVENT_PRINTER_SLOTS)):
                await socket.close(code=1008)
                return
            await socket.accept()
            listeners[kind].add(socket)
            if reserved:
                printer_sockets.add(socket)
            try:
                if (await socket.receive())["type"] != "websocket.disconnect":
                    await socket.close(code=1003)
            finally:
                listeners[kind].discard(socket)
                printer_sockets.discard(socket)
        return serve

    nfc_route = Route("/api/v1/nfc/{uid}", nfc_lookup, methods=["GET"])
    if nfc_read_only:
        # main() serves this application only on a listener that requires a client certificate.
        return _legacy_app([nfc_route], lifespan=lifespan)
    # Only the listener announces writes, so only it serves the filament and vendor sockets.
    routes = [WebSocketRoute(f"/api/v1/{kind}", event_socket(kind)) for kind in (LIST_KINDS if legacy else ("spool",))]
    if legacy:
        # Legacy Moonraker may address the Hub by an existing DNS name. Drop proxy headers and enforce the peer
        # allowlist on HTTP and WebSocket. nfc and readiness first; the catch-all answers (and refuses) the rest.
        routes.extend([nfc_route, Route(takeover.READY, readiness, methods=["GET"]),
                       Route("/api/v1/{operation:path}", endpoint,
                             methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])])
        return _legacy_app(routes, lifespan=lifespan)
    if moonraker_only:
        routes.extend([Route("/api/v1/spool/{spool_id:int}", endpoint, methods=["GET"]),
                       Route("/api/v1/spool/{spool_id:int}/use", endpoint, methods=["PUT"])])
    else:
        routes.append(Route("/api/v1/{operation:path}", endpoint, methods=["GET", "POST", "PATCH", "PUT", "DELETE"]))
    return Starlette(routes=routes, lifespan=lifespan, middleware=[
        Middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])])


def _legacy_app(routes, lifespan=None):
    app = Starlette(routes=routes, lifespan=lifespan)
    app.router.redirect_slashes = False
    return app

def init_empty(database: Path, meta: Path) -> None:
    """Create whichever of the empty store and the meta file is missing; check the one that exists.
    ValueError, OSError or sqlite3.Error when a file is there but is not a valid one."""
    for path, create, check in ((database, create_empty, _check_store), (meta, inventory_meta.create, _check_meta)):
        if path.exists():
            check(path)
        else:
            create(path)


def _check_store(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        try:
            verify_snapshot(db)
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"{path} is not a valid inventory store: {exc}") from None


def _check_meta(path):
    inventory_meta.open_meta(path).close()


def upgrade_existing_receipts(database, expected_store, *, target=2):
    """Maintenance subprocess run as the inventory owner, under the parent's leases."""
    import os
    from . import safe_fs
    from .inventory_database import upgrade_station_receipts, upgrade_station_effects

    if target not in (2, EFFECTS_VERSION):
        raise ValueError("unsupported station migration")
    fd = safe_fs.open_read(database)
    try:
        st = os.fstat(fd)
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise ValueError("migration must run as the inventory owner")
        if (hashlib.sha256(f"{st.st_dev}:{st.st_ino}".encode()).hexdigest() != expected_store
                or _store_identity(database) != expected_store):
            raise ValueError("inventory store identity changed")
        with closing(sqlite3.connect(database.absolute().as_uri() + "?mode=rw", uri=True, timeout=10)) as db:
            if _store_identity(database) != expected_store:
                raise ValueError("inventory store identity changed")
            if target == EFFECTS_VERSION:
                upgrade_station_effects(db)
            else:
                upgrade_station_receipts(db)
            verify_snapshot(db, expected_version=target)
    finally:
        os.close(fd)


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, nargs="?")
    parser.add_argument("--init-empty", action="store_true",
                        help="create the empty store and meta file that are missing, then exit")
    upgrade = parser.add_mutually_exclusive_group()
    upgrade.add_argument("--upgrade-station-receipts", action="store_true", help=argparse.SUPPRESS)
    upgrade.add_argument("--upgrade-station-effects", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--expected-store", help=argparse.SUPPRESS)
    parser.add_argument("--db", type=Path, default=DEFAULT_DATABASE, help="the store for initialization or maintenance")
    parser.add_argument("--meta", type=Path, help="the meta file (default: beside the store)")
    parser.add_argument("--port", type=int, default=7913)
    parser.add_argument("--moonraker-bind", type=ipaddress.IPv4Address,
                        help="serve only remote Moonraker spool checks and extrusion over mutual TLS")
    parser.add_argument("--nfc-read-only", action="store_true", help="only tag lookup; requires mutual TLS")
    parser.add_argument("--legacy-policy", type=Path, help="managed same-port stock Moonraker compatibility")
    parser.add_argument("--api-clients", type=Path,
                        help="the client list file (default: the credential the service manager hands over)")
    parser.add_argument("--server-cert", type=Path)
    parser.add_argument("--server-key", type=Path)
    parser.add_argument("--client-ca", type=Path, help="dedicated CA for authorized Moonraker clients")
    args = parser.parse_args()
    if args.upgrade_station_receipts or args.upgrade_station_effects:
        if args.init_empty or args.database is not None or not args.expected_store or not re.fullmatch(r"[0-9a-f]{64}", args.expected_store):
            parser.error("maintenance requires the reviewed store identity")
        try:
            upgrade_existing_receipts(args.db, args.expected_store,
                                      target=EFFECTS_VERSION if args.upgrade_station_effects else 2)
        except (ValueError, OSError, sqlite3.Error) as exc:
            print(f"station receipt migration failed: {type(exc).__name__}", file=sys.stderr)
            sys.exit(1)
        return
    if args.init_empty:
        try:
            init_empty(args.db, args.meta or args.db.with_name(inventory_meta.PATH.name))
        except (ValueError, OSError, sqlite3.Error) as exc:
            print(f"cannot initialize the inventory: {str(exc).splitlines()[0] if str(exc) else type(exc).__name__}",
                  file=sys.stderr)
            sys.exit(1)
        return
    if args.database is None:
        parser.error("the database path is required")
    credentials = (args.server_cert, args.server_key, args.client_ca)
    if args.nfc_read_only and (args.moonraker_bind is None or args.legacy_policy is not None):
        parser.error("NFC-only authentication requires a separate TLS bind and all three TLS files")
    if args.legacy_policy is not None:
        if args.moonraker_bind is not None or any(credentials):
            parser.error("legacy takeovers and mutual TLS listeners are separate services")
        policy, _ = takeover.read_admission(args.legacy_policy)
        clients_file = args.api_clients if args.api_clients is not None else inventory_api_clients.listener_path()
        clients = inventory_api_clients.EMPTY if clients_file is None else inventory_api_clients.read(clients_file)
        bind = takeover.listener_bind(policy, clients)
        if bind is None:
            parser.error("the listener needs a printer address or a listed client")
        uvicorn.run(create_app(args.database, legacy_policy=args.legacy_policy, meta=args.meta,
                               printer_edits=printer_edits_from_policy(args.legacy_policy), api_clients=clients_file),
                    host=bind, port=takeover.PORT, proxy_headers=False, access_log=False, limit_concurrency=128,
                    ws_max_size=4096)
        return
    if args.moonraker_bind is not None:
        if not all(credentials) or args.moonraker_bind.is_unspecified or args.moonraker_bind.is_multicast:
            parser.error("Moonraker requires a specific bind address and all three TLS files")
        if args.nfc_read_only:
            uvicorn.run(create_app(args.database, moonraker_only=False, nfc_read_only=True),
                        host=str(args.moonraker_bind), port=args.port, limit_concurrency=64,
                        ssl_certfile=str(args.server_cert), ssl_keyfile=str(args.server_key),
                        ssl_ca_certs=str(args.client_ca), ssl_cert_reqs=ssl.CERT_REQUIRED,
                        proxy_headers=False, access_log=False)
            return
        # Pin the single reviewed CA to the very bytes loaded by the TLS listener.
        pem = args.client_ca.read_bytes()
        with tempfile.TemporaryDirectory() as folder:
            frozen_ca = Path(folder) / "client-ca.pem"
            frozen_ca.write_bytes(pem)
            fingerprint = hashlib.sha256(pem).hexdigest()
            if pem.count(b"-----BEGIN CERTIFICATE-----") == 1:
                fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem.decode("ascii"))).hexdigest()
            uvicorn.run(
                create_app(args.database, moonraker_only=True, writer_ca=fingerprint, meta=args.meta),
                host=str(args.moonraker_bind), port=args.port, limit_concurrency=64,
                ssl_certfile=str(args.server_cert), ssl_keyfile=str(args.server_key),
                ssl_ca_certs=str(frozen_ca), ssl_cert_reqs=ssl.CERT_REQUIRED,
                proxy_headers=False, access_log=False)
        return
    if any(credentials):
        parser.error("TLS files require --moonraker-bind")
    uvicorn.run(create_app(args.database, meta=args.meta), host="127.0.0.1", port=args.port,
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
