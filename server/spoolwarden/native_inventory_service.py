"""Serve native inventory locally or expose the certificate-authenticated Moonraker subset."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import html
import tempfile
import ipaddress
import ssl
import csv
import functools
from contextlib import asynccontextmanager, closing, nullcontext
from datetime import datetime, timezone
import io
import json
import logging
import math
import os
import re
import secrets
import signal
import time
from pathlib import Path
import sqlite3
import sys
import threading

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute

from .inventory_database import (LIST_FILTERS, InventoryInUse, NativeInventory, compat_record, create_empty,
                                 verify_snapshot)
from . import (address_cli, config, datastore_mode, demo, hostlayout, http_body, hubport, inventory_api_clients,
               inventory_meta, moonraker_takeover as takeover, moved_store, reused_usage, tags)
from .api.commit_unknown import TellUnconfirmed
from .enterprise.store.errors import UNCONFIRMED_CODE, UNCONFIRMED_TEXT
from .inventory import observations
from .inventory.repository import StoreProvider
from .inventory.sqlite_repository import SqliteStoreProvider
from .inventory_client import MAINTENANCE_CODE, InventoryError
from .spoolman import EXTRA_FIELDS

DEFAULT_DATABASE = Path("/var/lib/spoolwarden-inventory/inventory.db")    # where --init-empty puts the store
LIST_KINDS = ("spool", "filament", "vendor")    # the record kinds that have list routes
PRINTER_PATCH_CAP = 16384    # largest body a printer address may PATCH (usage reports stay at 1024)
SWITCH_TTL = 5.0    # seconds the printer-edits switch read from the policy file is reused
FAILED_READ_TTL = 1.0    # seconds a failed read of the client list is answered from memory
POLICY_READ_CAP = 65536    # largest policy file the switch reader accepts
CLIENT_WRITE_CAP = 65536    # largest body a read-write client may send
READER_REFUSAL = "a tag reader's address only looks up tags and reads; nothing was changed"    # the 403 of a reader's write
COMPAT_INFO = {"version": "0.27.0", "name": "Spoolwarden inventory", "debug_mode": False, "db_type": "sqlite"}    # /info: the API version the Hub implements (clients branch on it), what is true of the store
RUNTIME_FOLDER = Path("/run/spoolwarden-inventory")    # writer locks in ENTERPRISE_PG, outside every sealed root
EVENT_LISTENERS = 64    # most event sockets open at once
EVENT_PER_PEER = 4    # most event sockets one address keeps open
EVENT_PRINTER_SLOTS = 8    # of EVENT_LISTENERS, the ones only policy printers on the spool socket may take
EVENT_SEND_SECONDS = 2.0    # how long one event may take to reach one socket before that socket is dropped
EVENT_RECHECK_SECONDS = 30.0    # how often an open event socket asks again whether its address may still be served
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
CLIENT_NOT_NEGATIVE = {    # the amounts a client may not send below 0 (a price, a weight)
    "vendor": ("empty_spool_weight",),
    "filament": ("price", "weight", "spool_weight"),
    "spool": ("price", "initial_weight", "spool_weight", "remaining_weight", "used_weight"),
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
            raise InventoryError("inventory export exceeds size limit", 413)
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


def _database_identity():
    """ENTERPRISE_PG's store identity: of the cutover, where the files had the inode of inventory.db."""
    record = datastore_mode.read_mode().record
    return hashlib.sha256(str(getattr(record, "cutover_id", "")).encode()).hexdigest()


def _writer_proof(database, in_database=False):
    from . import work_admission

    store = _database_identity() if in_database else _store_identity(database)
    folder = RUNTIME_FOLDER if in_database else database.parent
    prefix = f".writer-{store}-"
    suffix = ".admission-lock"
    active = []
    for path in folder.glob(prefix+"*"+suffix):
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


def _port_page_texts(accept_language):
    """(language, its texts) for the page of the printer port: the browser's first language that has a file, else
    English. The Hub's own language setting is not read: nobody is signed in on this port."""
    from . import languages
    for code in (*(part.split(";")[0].strip().lower().split("-")[0] for part in accept_language.split(",")), "en"):
        path = languages._safe_strings_file(f"{code}.json") if re.fullmatch("[a-z]{2,3}", code) else None
        if path is not None and path.is_file():
            with contextlib.suppress(OSError, ValueError):
                return code, json.loads(path.read_text(encoding="utf-8"))
    return "en", {}


def _hub_port(policy: Path | None = None):
    """The Hub's port. The listener's user cannot enter the settings folder (root:group 2750), so what everyone may read
    is asked first: its own policy file, which names the port while the network advert is off, then the advert, which
    every port change rewrites; without either, the settings."""
    if policy is not None:
        with contextlib.suppress(OSError, ValueError, AttributeError):
            with policy.open("rb") as file:
                named = json.loads(file.read(POLICY_READ_CAP + 1)).get("hub_port")
            if type(named) is int and 0 < named < 65536:
                return named
    with contextlib.suppress(OSError, ValueError):
        found = re.search(r"<port>([0-9]{1,5})</port>", Path(hostlayout.AVAHI_FILE).read_text(encoding="utf-8"))
        if found:
            return int(found[1])
    with contextlib.suppress(OSError, ValueError):
        return config.load().get("port", hubport.FALLBACK_PORT)
    return hubport.FALLBACK_PORT


def port_page(request):
    """What a browser sees at the printer port ("Manage Spools" in Fluidd, "open Spool Manager" in Mainsail): one
    short page with the way to the Hub. It shows nothing of the inventory."""
    lang, texts = _port_page_texts(request.headers.get("accept-language", ""))
    port = _hub_port(getattr(request.app.state, "legacy_policy", None))
    host = request.url.hostname or ""      # the name the browser used for this computer reaches the Hub too
    if re.fullmatch("[A-Za-z0-9.:-]+", host):
        shown = f"[{host}]" if ":" in host else host
        url = f"https://{shown}{hubport.url_port(port)}/setup"
    else:
        url = address_cli.hub_address({"port": port})
    name = texts.get("app_name", "Spoolwarden")
    text, link = (html.escape(texts.get(key, fallback).replace("{product}", name)) for key, fallback in (
        ("inventory_port_page_text", "This address is for printers. Your spools are on the {product} Hub."),
        ("inventory_port_page_link", "Open the Hub")))
    body = (f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{html.escape(name)}</title></head><body><p>{text}</p>'
            f'<p><a href="{html.escape(url)}">{link}</a></p></body></html>')
    return HTMLResponse(body, headers={"Content-Security-Policy": "default-src 'none'", "Cache-Control": "no-store",
                                       "X-Content-Type-Options": "nosniff"})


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


def _listener_clients(path):
    """The client list the listener serves: the database's once it has moved (read as the `inventory` process, role
    inventory_r; a database that does not answer raises, it never reads as an empty list), else the credential file's."""
    if moved_store.in_database("I06"):
        return inventory_api_clients.load(process="inventory")
    return inventory_api_clients.EMPTY if path is None else inventory_api_clients.read(path)


def clients_from_file(path):
    """A reader of the client list file, reused for SWITCH_TTL seconds; EMPTY (nobody admitted) when there is no file.
    In ENTERPRISE_PG a failed read raises (OSError, ClientsError); for FAILED_READ_TTL the same failure is raised again,
    so a database that is away is not waited for by every request."""
    seen = [-SWITCH_TTL, inventory_api_clients.EMPTY, False]     # [when read, what it said, whether the database said it]

    failed = [0.0, None]     # [when a read failed, its error]

    def read():
        now = time.monotonic()
        if failed[1] is not None and now - failed[0] < min(FAILED_READ_TTL, SWITCH_TTL):
            raise failed[1].with_traceback(None)
        moved = moved_store.in_database("I06")
        if moved != seen[2] or now - seen[0] >= SWITCH_TTL:     # a list read from the file does not outlive the move
            try:
                seen[:] = [now, _listener_clients(path), moved]
            except (OSError, inventory_api_clients.ClientsError) as e:
                failed[:] = [time.monotonic(), e]
                raise
            failed[1] = None
        elif path is not None and not moved:
            # Cache the parsed list but never the decision to serve it.
            datastore_mode.guard_store("I06", path, backend="file")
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


def _check_vendor_name(body):
    name = body.get("name")
    if "name" in body and (not isinstance(name, str) or not name.strip()):
        raise InventoryError("name must be nonblank text", 422)


def clean_client_body(kind, body, *, creating):
    """What a client may write of `body`: the known keys of the kind, each of the right kind (null clears one).
    InventoryError (422) for a wrong value, or a missing one on a new record."""
    allowed = CLIENT_FIELDS[kind]
    clean = {key: value for key, value in body.items() if key in allowed}
    for key, value in clean.items():
        if value is not None and not _kind_ok(value, allowed[key]):
            raise InventoryError(f"{key} must be a {allowed[key]}", 422)
    if kind == "vendor":
        _check_vendor_name(clean)
    for key in CLIENT_NOT_NEGATIVE.get(kind, ()):
        if clean.get(key) is not None and clean[key] < 0:
            raise InventoryError(f"{key} must not be below 0", 422)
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


def _peer(connection):
    """The address a connection came from, or None."""
    return connection.client.host if connection.client is not None else None


async def _publish_to(listeners, events, seconds):
    """Send each event to every open socket of its kind at once, each send within `seconds`; a socket that cannot
    take an event in time is dropped (the write itself has succeeded). Events go out in order."""
    async def one(kind, socket, message):
        try:
            await asyncio.wait_for(socket.send_json(message), seconds)
        except Exception:
            listeners[kind].discard(socket)

    for kind, what, record in events:
        message = {"type": what, "resource": kind, "payload": record,
                   "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
        await asyncio.gather(*(one(kind, socket, message) for socket in list(listeners[kind])))


def _backend():
    """The store the database mode names: PostgreSQL in ENTERPRISE_PG, else the file."""
    if moved_store.in_database("I01"):
        from .enterprise.store.inventory_repo import PostgresStoreProvider

        return PostgresStoreProvider
    return None


FIELDS_AGAIN = 15.0     # seconds before the Hub's fields are tried again
MOVED_CHECK = 5.0       # seconds between looks at whether the database mode now names the other store
LOOK_LIMIT = 10.0       # seconds one such look may take before the log says that it has not answered
GOOD_STRETCH = 60       # looks in a row that raised nothing, after which earlier failures are no longer counted
_LOOK_THREADS = ("_look_at_mode", "_watch_looks")    # the functions that wait in threads of their own for the looks
# Seconds a stopping service waits for its requests. Above what a write may take (lock 2 s, statement 5 s, a database
# transaction left idle 15 s, 2 s for each event sent) and below systemd's own stop limit (90 s). A write that is past it
# at a requested stop is not promised: it is stored whole or not at all, and its caller got no success.
STOP_LIMIT = 30
# Seconds more, after a mode change only, for a write thread that still hangs (a database or disk that does not answer):
# then the process is ended hard, or it would stay and systemd would not start it again.
END_LIMIT = 15
# Seconds a closing TLS connection waits for the other side's goodbye (asyncio's own: 30). A reader keeps its connection
# open and does not read it, so each stop, and with it the Hub's restart, waited the whole time.
TLS_CLOSE_LIMIT = 2
STOPPING = "the inventory service is restarting; send the request again"    # to a request whose body was not all sent


class _WriteInterrupted(Exception):
    """Grace expired before the service could confirm the write."""

    def response(self):
        return JSONResponse({"code": UNCONFIRMED_CODE, "error": UNCONFIRMED_CODE, "message": UNCONFIRMED_TEXT},
                            status_code=500, headers={"Cache-Control": "no-store"})


async def _dispatch_in_pool(ending, write, function, *args):
    if not write or ending is None:
        return await run_in_threadpool(function, *args)

    # Uvicorn cancels the request at the end of grace. AnyIO can defer delivery
    # of that cancellation until the worker returns, even past our hard exit.
    # Keep the HTTP task separate. Only it can start a response, and the worker
    # still owns its transaction and admission lease until it actually returns.
    closed = threading.Event()
    work = asyncio.create_task(run_in_threadpool(function, *args, closed))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        closed.set()
        if ending.is_set() and work.done() and not work.cancelled():
            # A completed result (including a refusal) won the race with grace.
            return work.result()
        work.cancel()
        if not ending.is_set():
            raise
        raise _WriteInterrupted from None


def _still_running() -> str:
    """Show each blocked product call and its nearest inventory service caller, if present."""
    product = str(Path(__file__).parent) + os.sep
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    found = []
    for ident, frame in sys._current_frames().items():
        name = names.get(ident, ident)
        if str(name).startswith("hard-end"):
            continue
        calls = []
        while frame is not None:
            code = frame.f_code
            if code.co_name in _LOOK_THREADS:    # ignore an idle watcher
                break
            # The server loop may already be gone. Read the operation from this
            # worker's own stack, keeping the inner wait and no argument values.
            in_service = frame.f_globals is globals()
            if in_service or (not calls and code.co_filename.startswith(product)):
                calls.append(f"{Path(code.co_filename).name}:{frame.f_lineno} {code.co_name}")
                if in_service:
                    break
            frame = frame.f_back
        if calls:
            found.append(f"{name} in " + " called by ".join(calls))
    return "; ".join(found) or "no call of the inventory service"


def _tell_the_end(due: threading.Event, told: threading.Event, seconds: float) -> None:
    """The log line of a hard end, in a thread of its own: whatever it waits for, the end does not wait for it."""
    due.wait()
    try:
        logging.getLogger("uvicorn.error").error(
            "The inventory service did not end within %s s of the mode change: it is ended now. Still running: %s",
            seconds, _still_running())
    finally:
        told.set()


def _end_hard(due: threading.Event, told: threading.Event) -> None:
    """End the process with exit 1 although threads still run: the database rolls an unfinished write back."""
    due.set()
    told.wait(1)    # a log that does not take the line does not hold the end
    os._exit(1)


def _end_when_due(asked: threading.Event, seconds: float, end) -> None:
    """Wait for the stop to be asked for, give it `seconds`, then `end` the process."""
    asked.wait()
    time.sleep(seconds)
    end()


def _arm_end(asked: threading.Event) -> None:
    """Start, with the service, the two threads of the hard end, so that a mode change needs no new thread. Setting
    `asked` begins the limits; the threads die with a process that ends by itself."""
    seconds = STOP_LIMIT + END_LIMIT    # from the start of the stop
    due, told = threading.Event(), threading.Event()    # the line is to be written; it is written
    end, hard = functools.partial(_end_hard, due, told), {"daemon": True}    # `_end_hard` as it is now, at the start
    threading.Thread(target=_tell_the_end, args=(due, told, seconds), name="hard-end-log", **hard).start()
    threading.Thread(target=_end_when_due, args=(asked, seconds, end), name="hard-end", **hard).start()


def _store_moved(in_database: bool) -> bool:
    """True when the mode allows writes again and names the other store than the one the service started with. A
    refusing mode names none: the service stays and answers 503. The mode is read once: it may change at any moment."""
    state = datastore_mode.read_mode()
    if not state.ok:
        return False
    return (state.mode == datastore_mode.ENTERPRISE_PG and not demo.is_on()) != in_database


def _log_failure(log, failed: dict, error: Exception) -> None:
    """The log of a look, or an ask for the stop, that raised: the first of its kind in full, then one line with the
    count at the 2nd, 4th, 8th and so on. Its kind is its class and the line that raised it, not its message."""
    at = error.__traceback__    # walked to the frame that raised
    while at.tb_next is not None:
        at = at.tb_next
    kind = (type(error), at.tb_frame.f_code.co_filename, at.tb_lineno)    # what counts as the same failure
    count = failed[kind] = failed.get(kind, 0) + 1
    if count == 1:
        log.error("The database mode could not be acted on; it is looked at again", exc_info=error)
    elif not count & (count - 1):    # a power of two
        log.error("The database mode could not be acted on %s times now; it is looked at again: %s: %s", count,
                  type(error).__name__, " ".join(str(error).split()))


def _look_at_mode(in_database: bool, act, stop: threading.Event, began: list, log) -> None:
    """Look at the database mode until it names the other store, then `act` until that returns True. Runs in a thread
    of its own, so requests that hold every thread of the pool do not hide the change. Once a change was seen the mode
    is not read again: a disk that stops answering then does not hold the end. `began[0]`: the start of the look under
    way, None between looks. A look that ends after `stop` was set asks for nothing."""
    seen = False    # a look found the other store
    failed: dict = {}    # how often each kind of failure was met
    good = 0    # looks in a row that raised nothing
    while not stop.is_set():
        try:
            if not seen:
                began[0] = time.monotonic()
                seen = _store_moved(in_database)
                began[0] = None
            if seen and not stop.is_set() and act():
                return
            good += 1
            if good >= GOOD_STRETCH:
                failed.clear()    # the next failure is logged in full again
        except Exception as error:
            began[0] = None
            good = 0
            with contextlib.suppress(Exception):    # such as an exception whose text cannot be made
                _log_failure(log, failed, error)
        stop.wait(MOVED_CHECK)


def _watch_looks(began: list, stop: threading.Event, log) -> None:
    """Say in the log, once for each, that a look at the database mode has not answered within LOOK_LIMIT."""
    told = None    # the start of the look that was last reported
    while not stop.wait(MOVED_CHECK):
        since = began[0]    # read once: the other thread changes it
        if since is not None and since != told and time.monotonic() - since >= LOOK_LIMIT:
            told = since
            log.error("The look at the database mode has not answered for %s s: a mode change is not seen until it does",
                      LOOK_LIMIT)


def _seed_fields(store, log) -> bool:
    """The Hub's fields, which the file store gets when its meta file is made; False when they could not be checked
    now (no database, an update's maintenance window, or a database mode that refuses writes), to be tried again."""
    try:
        datastore_mode.guard_store("I02", backend="postgresql")    # before any open: only a database store is seeded
        with store.open_meta(write=True) as db, db.transaction():
            have = {entity: {f["key"] for f in inventory_meta.list_fields(db, entity)} for entity in inventory_meta.ENTITIES}
            for entity, key, kind in inventory_meta.KIT_FIELDS:
                if key not in have[entity]:
                    db.add_field(entity, key, {"name": key, "order": 0, "unit": None, "field_type": kind,
                                               "default_value": None, "choices": None, "multi_choice": None})
    except (datastore_mode.DatastoreRefused, InventoryError, *store.unavailable) as exc:   # the service still starts
        why = f": mode {exc.mode}, reason {exc.reason}" if isinstance(exc, datastore_mode.DatastoreRefused) else ""
        log.warning("the inventory's fields were not checked (%s%s)", type(exc).__name__, why)
        return False
    return True


def _installation() -> str:
    """The installation a receipt belongs to: the cutover. 503 without one, so no receipt gets an empty name."""
    cutover = getattr(datastore_mode.read_mode().record, "cutover_id", "")
    if not cutover:
        raise InventoryError("the installation has no cutover record", 503)
    return cutover


def _claim(request, key: str, operation: list[str], body):
    """The receipt claim of a request that carries an `Idempotency-Key`."""
    from .enterprise.store.inventory_repo.receipts import Claim

    method, reverses = request.method, request.query_params.get("reverses")
    producer = request.headers.get("x-spoolwarden-producer", "hub")
    if not (0 < len(key) <= 200 and 0 < len(producer) <= 100):
        raise InventoryError("invalid idempotency key", 422)
    if operation[2:] == ["use"]:
        kind = "use" if reverses is None else "reversal"
    elif reverses is None:
        kind = ("create_" if method == "POST" else "update_") + operation[0]
    else:
        raise InventoryError("only a use can be given back", 422)
    return Claim(_installation(), "local:" + producer, key, kind, "/".join(operation), body,
                 reverses)


def _printer_claim(request, operation: list[str], body):
    """The receipt claim of a printer's usage report on the 7912 listener: producer `moonraker:<printer address>`, the
    request's `Idempotency-Key` when it sends a valid one, else a key of its own (stock Moonraker sends none)."""
    from .enterprise.store.inventory_repo.receipts import Claim

    peer = request.client.host if request.client is not None else "unknown"
    key = request.headers.get("idempotency-key") or ""
    if len(key) > 200:    # replaced, a resend would be billed again
        raise InventoryError("invalid idempotency key", 422)
    if not key:
        key = "report-" + secrets.token_hex(16)
    return Claim(_installation(), "moonraker:" + peer, key, "use", "/".join(operation), body)


def _opened(store, method: str):
    """How `store` is opened for a request: one that only reads uses the store's readers, where it has them apart."""
    return getattr(store, "open_reads", store.open) if method in ("GET", "HEAD") else store.open


def create_app(database: Path, *, moonraker_only=False, legacy_policy: Path | None = None,
               nfc_read_only=False, writer_ca=None, meta: Path | None = None, printer_edits=False,
               api_clients=None, provider: StoreProvider | None = None, generation: str = "", on_store_moved=None):
    if nfc_read_only and (moonraker_only or legacy_policy is not None):
        raise ValueError("NFC-only TLS service cannot share stock Moonraker routes")
    if legacy_policy is not None:
        moonraker_only = True

    async def seed_later():
        while not await run_in_threadpool(_seed_fields, store, log):
            await asyncio.sleep(FIELDS_AGAIN)

    ending = None if on_store_moved is None else asyncio.Event()    # set once the service ends for the other store

    def watch_store(loop, stop):
        """Start, with the service, the thread that looks at the mode and the one that reports a look that hangs."""
        def act():
            # asked from the look's own thread: an event loop that is held up does not hold the end
            if on_store_moved():    # False: a stop is already under way, and stays as it is
                with contextlib.suppress(RuntimeError):    # the loop is already closed
                    loop.call_soon_threadsafe(ending.set)    # requests still waiting for their body are answered now
                log.warning("The database mode names another inventory store: the service ends, to be started "
                            "again on it")
            return True

        began = [None]    # the start of the look under way
        threading.Thread(target=_watch_looks, args=(began, stop, log), name="mode-look-watch", daemon=True).start()
        threading.Thread(target=_look_at_mode, args=(in_database, act, stop, began, log), name="mode-look",
                         daemon=True).start()

    @asynccontextmanager
    async def lifespan(app):
        seeding = None      # the retry of the Hub's fields, while they cannot be written
        # before the first question to the database, so that a start that hangs ends the same way
        stop = threading.Event()    # set when the application ends: the two threads of the look leave
        try:
            if on_store_moved is not None:    # inside the try: a second thread that cannot start stops the first
                watch_store(asyncio.get_running_loop(), stop)
            if in_database and not nfc_read_only and not await run_in_threadpool(_seed_fields, store, log):
                seeding = asyncio.create_task(seed_later())
            async with held():
                yield
        finally:
            stop.set()
            if seeding is not None:
                seeding.cancel()

    @asynccontextmanager
    async def held():
        if writer_ca is None:
            yield
        else:
            from . import work_admission
            if in_database:
                path = RUNTIME_FOLDER / f".writer-{_database_identity()}-{writer_ca}.admission-lock"
            else:
                path = database.with_name(f".writer-{_store_identity(database)}-{writer_ca}.admission-lock")
            with work_admission.lease(path):
                yield

    meta_path = meta if meta is not None else database.with_name(inventory_meta.PATH.name)
    legacy = legacy_policy is not None
    edits_on = printer_edits if callable(printer_edits) else (lambda: bool(printer_edits))
    clients_now = api_clients if callable(api_clients) else clients_from_file(api_clients)    # the client list, as of a few seconds ago

    store = provider if provider is not None else SqliteStoreProvider(database, meta_path)   # where the records are
    in_database = getattr(store, "backend", "") == "postgresql"    # no file of the inventory is opened
    away = {"reason": "inventory_unavailable"} if in_database else {}    # what a 503 of a database that is away adds

    reports: dict[str, tuple[int, int]] = {}
    nfc_reads: dict[str, tuple[int, int]] = {}
    listeners: dict[str, set] = {kind: set() for kind in LIST_KINDS}    # the open event sockets of each kind
    printer_sockets: set = set()    # the open spool sockets of policy printers (they may use the reserved slots)
    log = logging.getLogger("uvicorn.error")

    def guard():
        """The database mode allows the store (I01): before every open, read or write."""
        if in_database:
            datastore_mode.guard_store("I01", backend="postgresql")
        else:
            datastore_mode.guard_store("I01", database)

    def refused(exc, headers=None):
        """A mode refusal as 503 with its reason (refusal_fields only, so the Hub's clip keeps it whole); the detail,
        which names paths, goes to the log."""
        log.warning("Inventory refused by the database mode: %s; %s", exc, exc.action)
        return JSONResponse(datastore_mode.refusal_fields(exc), status_code=503,
                            headers={**(headers or {}), "Cache-Control": "no-store"})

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
        try:
            role = clients_now().role_for(host) if host is not None else None
        except (OSError, inventory_api_clients.ClientsError):
            return 503, False, None     # the client list cannot be read now: nobody is served, nobody is refused for good
        if not printer and role is None:
            return 403, False, None
        return (200 if armed else 503), printer, role

    def only_looks_up(host) -> bool:
        """The peer is a tag reader that changes nothing. Raises OSError or ValueError."""
        return host in takeover.limited_readers(legacy_policy)

    def write_refusal(connection, as_client):
        """The answer when the peer lost the right to its write while the body arrived; None while it holds it."""
        host = connection.client.host if connection.client is not None else None
        try:
            status, printer, role = standing(connection)
            if status == 200:
                writes = (clients_now().exact_role(host) if printer else role) == inventory_api_clients.READ_WRITE
                if printer and not writes and only_looks_up(host):
                    status, text = 403, READER_REFUSAL
                elif not (writes if as_client else printer):
                    status, text = 403, "not allowed from this address"
                else:
                    return None
            else:
                text = "printer not allowed or inventory not ready"
        except datastore_mode.DatastoreRefused as exc:
            return JSONResponse(datastore_mode.refusal_fields(exc), status_code=503)
        except (OSError, ValueError, inventory_api_clients.ClientsError):
            status, text = 503, "printer not allowed or inventory not ready"
        return JSONResponse({"message": text}, status_code=status)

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
        guard()
        with store.open_read_only() as repo:
            return NativeInventory(repo).nfc_identity(uid)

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
        except datastore_mode.DatastoreRefused as exc:
            return refused(exc, headers)
        except InventoryError as exc:
            return JSONResponse({"message": str(exc)}, status_code=exc.status or 503, headers=headers)
        except store.unavailable:
            return JSONResponse({"message": "inventory database unavailable", **away}, status_code=503, headers=headers)

    def probe():
        guard()
        store.probe()

    async def readiness(request):
        if request.client is None or request.client.host != "127.0.0.1" or "origin" in request.headers:
            return JSONResponse({"message": "not authorized"}, status_code=403)
        try:
            takeover.read_admission(legacy_policy)
            await run_in_threadpool(probe)
        except datastore_mode.DatastoreRefused as exc:
            return refused(exc)
        except (OSError, ValueError, *store.unavailable):
            return JSONResponse({"message": "not ready"}, status_code=503)
        body = {"name": takeover.NAME}
        if generation:      # ENTERPRISE_PG: the policy generation this start serves, for the Hub's readiness
            body["generation"] = generation
        nonce = request.query_params.get("nonce", "")
        key = takeover.read_ready_key() if takeover.READY_NONCE_HEX.fullmatch(nonce) else None
        if key is not None:      # the root check asks with a challenge: only this unit holds the secret of this start
            body["proof"] = takeover.ready_proof(key, nonce)
        return JSONResponse(body)

    def meta_call(use, *, write=False, fallback=None):
        """Run `use(db)` on the meta file; `fallback()` answers a read when the file is absent (an older store)."""
        if in_database:
            datastore_mode.guard_store("I02", backend="postgresql")
        else:
            datastore_mode.guard_store("I02", meta_path)
        if not store.meta_exists():
            if write or fallback is None:
                raise InventoryError("inventory meta file is missing", 503)
            return fallback()
        try:
            with store.open_meta(write=write) as db:
                return use(db)
        except inventory_meta.FieldExists as exc:
            raise InventoryError(str(exc), 409) from None
        except store.rejected:
            raise InventoryError("invalid inventory record", 422) from None
        except ValueError as exc:
            raise InventoryError(str(exc), 422) from None
        except store.unavailable:
            if in_database:
                raise InventoryError("inventory database unavailable", 503, dict(away)) from None
            raise InventoryError("inventory meta file unavailable", 503) from None

    def static_fields(entity):
        return [{"key": key, "name": key, "field_type": typ} for ent, key, typ in EXTRA_FIELDS if ent == entity]

    def field_entity(name):
        if name not in inventory_meta.ENTITIES:
            raise InventoryError("unknown field entity", 404)
        return name

    def meta_operation(operation, method, body):
        """The field and setting routes."""
        if operation[0] == "field":
            entity = field_entity(operation[1])
            if len(operation) == 2 and method == "GET":
                return meta_call(lambda db: inventory_meta.list_fields(db, entity),
                                 fallback=lambda: static_fields(entity))
            if len(operation) == 3 and method == "POST":
                return meta_call(lambda db: inventory_meta.set_field(db, entity, operation[2], body, typed_adds=True),
                                 write=True)
        elif len(operation) == 2 and method == "GET":
            found = meta_call(lambda db: inventory_meta.get_setting(db, operation[1]),
                              fallback=lambda: ({"value": json.dumps(inventory_meta.DEFAULT_CURRENCY),
                                                 "is_set": False, "type": "string"}
                                                if operation[1] == "currency" else None))
            if found is None:
                raise InventoryError("unknown setting", 404)
            return found
        elif (operation == ["setting", "number_reuse"] and method == "POST" and not legacy
                and not moonraker_only):      # the Hub's own note for the printers' port
            def note(db):       # checked with the store open: an outage is answered as one, whatever was sent
                if not (isinstance(body, dict) and set(body) == {"spools", "places", "printers"}):
                    raise InventoryError("expected spools, places and printers", 422)
                return inventory_meta.put_json(db, reused_usage.KNOWN, body)
            return meta_call(note, write=True)
        elif operation == ["setting", "currency"] and method == "POST":
            value = body.get("value")
            if isinstance(value, str) and value.startswith('"'):
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
            return meta_call(lambda db: inventory_meta.set_currency(db, value), write=True)
        raise InventoryError("unsupported inventory operation", 405)

    def observation(kind, body):
        """A weighed empty reel or a print rating from the Hub: this service alone writes the inventory's tables."""
        handle = {"tare": observations.tare_in, "ratings": observations.ratings_in}.get(kind)
        if handle is None:
            raise InventoryError("unknown inventory operation", 404)
        record, asked = body.get("record"), body.get("body")
        if not (isinstance(body.get("authority"), str) and isinstance(record, dict) and isinstance(asked, dict)):
            raise InventoryError("invalid observation", 422)
        try:
            with store.open_observations() as repo:
                return handle(repo, body["authority"], record, asked, add=body.get("add") is True)
        except ValueError as exc:
            raise InventoryError(str(exc), 422) from None

    def list_query(request):
        params = request.query_params
        try:
            limit = params.get("limit")
            return dict(allow_archived=params.get("allow_archived", "false").lower() == "true",
                        limit=None if limit is None else int(limit), offset=int(params.get("offset", "0")),
                        sort=params.get("sort", "id:asc"))
        except ValueError:
            raise InventoryError("limit and offset must be whole numbers", 422) from None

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
        guard()
        # a key that cannot be honoured is refused, not ignored; the file stores have no keys at all
        if (request.headers.get("idempotency-key") and method != "GET" and getattr(store, "keyed", False)
                and (method == "DELETE" or operation[0] not in ("vendor", "filament", "spool", "usage"))):
            raise InventoryError("this request cannot carry an idempotency key", 422)
        # only a store that keeps observations has the route; the file stores leave them in the Hub's own file
        if (operation[0] == "observations" and len(operation) == 2 and method == "POST" and not legacy
                and not moonraker_only and hasattr(store, "open_observations")):
            return observation(operation[1], body)
        # before the store is opened: these open their own connection, and a request holds one at a time
        if operation[0] in ("field", "setting") and len(operation) > 1:
            return meta_operation(operation, method, body)
        if legacy and method == "PUT" and operation[2:] == ["use"] and _is_id(operation[1]):
            refuse_reused(request, int(operation[1]), body)
        with _opened(store, method)() as repo:
            key = request.headers.get("idempotency-key")
            # record writes only: fields and settings are written through their own connection, outside this transaction
            if (key and method in ("POST", "PATCH", "PUT") and operation[0] in ("vendor", "filament", "spool", "usage")
                    and not (legacy or moonraker_only) and hasattr(repo, "receipted")):
                claim = _claim(request, key, operation, body)
                request.state.giving_back = claim.reverses is not None     # `once` checks it against the use
                request.state.claim = claim     # the usage ledger names its row on this receipt
                return repo.receipted(claim,
                                      lambda: route(repo, request, body, operation, method))
            # Stock Moonraker's usage report on the 7912 listener: one debit, one receipt, in one transaction (a
            # store that keeps receipts: PostgreSQL). Moonraker sends no key, so each report gets its own.
            if legacy and method == "PUT" and operation[2:] == ["use"] and hasattr(repo, "receipted"):
                request.state.giving_back = False
                return repo.receipted(_printer_claim(request, operation, body),
                                      lambda: route(repo, request, body, operation, method))
            return route(repo, request, body, operation, method)

    def refuse_reused(request, key, body):
        """A printer's usage of a number another spool had before is refused (404: Moonraker then lets go of the
        number) and kept for the Hub to show, unless the spool is placed on that printer."""
        known = meta_call(lambda db: inventory_meta.get_setting(db, reused_usage.KNOWN), fallback=lambda: None)
        known = json.loads(known["value"]) if known else None
        if not known or str(key) not in known.get("spools", {}):
            return
        with _opened(store, "GET")() as repo:
            spool = NativeInventory(repo).get_spool(key)
        peer = request.client.host if request.client is not None else None
        if not reused_usage.refuses(known, spool, peer):
            return
        meta_call(lambda db: inventory_meta.append_json(db, reused_usage.REFUSED,
                                                        reused_usage.refusal(spool, peer, body), reused_usage.KEEP),
                  write=True)
        log.warning("Moonraker inventory usage refused: spool number %s was used by another spool before and is not "
                    "placed on the printer at %s", key, peer)
        raise InventoryError(f"No spool with ID {key} found.", 404)

    def route(repo, request, body, operation, method):
        """The routes on the records, for one request with its repository."""
        inventory = NativeInventory(repo)
        if len(operation) == 2 and operation[0] == "export" and operation[1] in ("spools", "filaments"):
            if method != "GET":
                raise InventoryError("unsupported inventory operation", 405)
            if request.query_params.get("fmt", "csv") != "csv":
                raise InventoryError("unsupported inventory export format", 422)
            return _export_csv(inventory, operation[1])
        if operation == ["spool", "save"] and not legacy and not moonraker_only:    # the Hub's own saves (save_replay)
            if method == "GET":
                return inventory.saved_spools(request.query_params.get("save"))
            if method == "POST" and isinstance(body.get("spool"), dict):
                clean_client_body("spool", body["spool"], creating=True)
                intent = body.get("intent")
                if intent is not None:      # only a store with the table takes one
                    if not (hasattr(repo, "add_intent") and isinstance(intent, dict)
                            and all(isinstance(intent.get(k), str) and 0 < len(intent[k]) <= 100
                                    for k in ("producer", "save_id", "uid"))):
                        raise InventoryError("invalid save intent", 422)
                    intent = {**intent, "installation": _installation()}
                return inventory.save_spool_once(body["spool"], save=body.get("save"), number=body.get("number"),
                                                 digest=body.get("digest"), intent=intent)
        if (operation == ["spool", "intent"] and not legacy and not moonraker_only   # the Hub's pending tags
                and hasattr(repo, "add_intent")):
            if method == "GET" and request.query_params.get("pending") == "true":
                return {"intents": inventory.pending_save_intents(_installation())}
            if method == "GET":
                older = request.query_params.get("older_than_s")
                if older is not None:       # the list for Checks: the saves that did not finish
                    if not older.isdecimal():
                        raise InventoryError("invalid age", status=422)
                    return {"intents": inventory.left_over_intents(_installation(), int(older))}
                asked = {k: request.query_params.get(k) for k in ("producer", "save_id", "uid")}
                return {"intent": inventory.save_intent(_installation(), **asked)}
            if method == "POST":
                inventory.end_save_intent(_installation(), body.get("producer"), body.get("save_id"), body.get("state"))
                return {}
        if operation == ["health"] and method == "GET":
            return {"status": "healthy"}
        if operation == ["info"] and method == "GET":
            repo.check_readable()
            if request.query_params.get("save_replay_v1") == "true" and not legacy and not moonraker_only:
                return {"save_replay_v1": True}     # an older service ignores the question and sends its version
            if request.query_params.get("writer_authority") == "true" and not legacy:
                return _writer_proof(database, in_database)
            return {**COMPAT_INFO, "db_type": "postgresql"} if in_database else dict(COMPAT_INFO)
        if operation[0] == "usage" and in_database and not legacy and not moonraker_only:
            return usage_route(repo, request, body, operation, method)
        kind = operation[0]
        if kind not in ("vendor", "filament", "spool"):
            raise InventoryError("unknown inventory operation", 404)
        if len(operation) == 1:
            if method == "POST":
                clean_client_body(kind, body, creating=True)        # a wrong kind or a missing key is refused (422), not stored
                return getattr(inventory, "create_" + kind)(body)
            if method == "GET":
                try:
                    found, total = inventory.page(kind, **list_query(request))
                except ValueError as exc:
                    raise InventoryError(str(exc), 422) from None
                return JSONResponse(found, headers={"X-Total-Count": str(total)})
        elif len(operation) in (2, 3) and _is_id(operation[1]):
            key = int(operation[1])
            if len(operation) == 2 and kind in ("filament", "spool"):
                if method == "GET":
                    return getattr(inventory, "get_" + kind)(key)
            if len(operation) == 2 and method == "PATCH":
                if kind == "vendor":
                    _check_vendor_name(body)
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
                claim = getattr(request.state, "claim", None)
                if in_database and claim is not None and not (legacy or moonraker_only):
                    ledger = ledger_use(repo, inventory, claim, key, body)
                    if ledger is not None:
                        return ledger
                if set(body) == {"use_length"}:
                    length = body["use_length"]
                    if legacy_policy is not None and (type(length) not in (int, float) or
                            not math.isfinite(length) or not 0 < length <= 100_000):
                        raise InventoryError("invalid or excessive extrusion length", 422)
                    return inventory.record_usage(key, length_mm=length,
                                                  give_back=getattr(request.state, "giving_back", False))
                if not moonraker_only and set(body) == {"use_weight"}:
                    return inventory.record_usage(key, body["use_weight"])
                raise InventoryError("expected one usage measurement", 422)
        raise InventoryError("unsupported inventory operation", 405)

    def ledger_use(repo, inventory, claim, key, body):
        """A keyed use that goes through the usage ledger, in the receipt's transaction: a debit with its row
        (`usage` in the body), or the reversal of such a use, which gives back the grams its row recorded. None: a use
        without a ledger row, served as before."""
        from .enterprise.store.inventory_repo import usage

        with repo.connection.cursor() as cursor:
            if claim.reverses is not None:
                row = usage.reversed_row(cursor, claim)
                if row is None:
                    return None
                grams = usage.check_reversal(row, key, body)
                # "confirmed" without `undone_at`: the credit arrived before a conversion, only the undo mark is missing
                answer = (inventory.get_spool(key) if row["credit_state"] == "confirmed"
                          else inventory.record_usage(key, -grams))
                usage.given_back(cursor, claim, row)
                return answer
            if "usage" not in body:
                return None
            measurement = {name: value for name, value in body.items() if name != "usage"}
            if set(measurement) not in ({"use_weight"}, {"use_length"}):
                raise InventoryError("expected one usage measurement", 422)
            before = inventory.get_spool(key)
            row = usage.check_use(body["usage"], key, before, measurement)
            if "use_weight" in measurement:
                answer = inventory.record_usage(key, measurement["use_weight"])
            else:
                answer = inventory.record_usage(key, length_mm=measurement["use_length"])
                row["filament_mm"] = measurement["use_length"]
            grams = (answer.get("used_weight") or 0) - (before.get("used_weight") or 0)
            usage.debited(cursor, claim, row, grams)
            return answer

    def usage_route(repo, request, body, operation, method):
        """The usage ledger (ENTERPRISE_PG, 7913 only): the Hub records rows without a debit (keyed POST) and reads them
        back; the Klipper job log reads its marker here, so it needs no database grant of its own."""
        from .enterprise.store.inventory_repo import usage

        params = request.query_params
        with repo.connection.cursor() as cursor:
            if method == "GET" and operation == ["usage"] and params.get("entry"):
                return usage.one(cursor, params["entry"])
            if method == "GET" and operation == ["usage"] and params.get("printer"):
                return usage.rows(cursor, params["printer"], params.get("since"))
            if method == "GET" and operation == ["usage", "marker"] and params.get("printer"):
                return usage.marker(cursor, params["printer"])
            if method == "GET" and operation == ["usage", "printers"]:
                return usage.printers(cursor)
            if method == "GET" and operation == ["usage", "receipt"] and params.get("key"):
                producer = "local:" + request.headers.get("x-spoolwarden-producer", "hub")
                return {"receipt": usage.has_receipt(cursor, _installation(), producer, params["key"])}
            if method == "POST" and operation == ["usage"]:
                claim = getattr(request.state, "claim", None)
                if claim is None:       # a row without a key could be recorded twice
                    raise InventoryError("a usage row needs an idempotency key", 422)
                if not isinstance(body, dict) or set(body) - {"usage", "state"}:
                    raise InventoryError("expected usage and state", 422)
                return usage.record(cursor, claim, body.get("usage"), state=body.get("state", "noted"))
        raise InventoryError("unsupported inventory operation", 405)

    def dispatch_admitted(request, body, closed=None):
        if request.method in ("GET", "HEAD"):
            return dispatch(request, body)
        guard()     # before the admission lease, whose lock file is made in the store's folder
        from . import work_admission
        try:
            with nullcontext() if in_database else work_admission.lease(work_admission.inventory_lock(database)):
                if closed is not None and closed.is_set():    # still queued when the request ended
                    return None
                return dispatch(request, body)
        except work_admission.WorkBusy:
            raise InventoryError("Inventory maintenance is in progress", 503, {"code": MAINTENANCE_CODE}) from None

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

    def client_dispatch(method, operation, query, body, usage_claim=None, reuse_check=None):
        """Serve a request of the full scope. Returns (answer, events); an event is (kind, type, record)."""
        first = operation[0]
        if first in ("field", "setting"):
            return client_meta(operation, method, body), []
        guard()
        if reuse_check is not None:     # before the store is opened: it opens its own connections
            reuse_check()
        with _opened(store, method)() as repo:
            inventory = NativeInventory(repo, compat=True)
            if first == "health":
                return {"status": "healthy"}, []
            if first == "info":
                repo.check_readable()
                return {**COMPAT_INFO, "db_type": "postgresql"} if in_database else dict(COMPAT_INFO), []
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
                def debit():
                    return (inventory.record_usage(key, body[name]) if name == "use_weight"
                            else inventory.record_usage(key, length_mm=body[name]))

                # a store that keeps receipts: one debit, one receipt, in one transaction, as on the printer's path
                if usage_claim is not None and method == "PUT" and hasattr(repo, "receipted"):
                    return event("updated", repo.receipted(usage_claim(), debit)), events
                return event("updated", debit()), events
            except InventoryError as exc:
                if exc.status == 404 and str(exc).startswith("missing inventory"):
                    raise InventoryError(f"No {kind} with ID {key} found.", 404) from None
                raise

    def client_dispatch_admitted(method, operation, query, body, usage_claim=None, reuse_check=None, closed=None):
        if method == "GET":
            return client_dispatch(method, operation, query, body)
        guard()     # before the admission lease, whose lock file is made in the store's folder
        from . import work_admission
        try:
            with nullcontext() if in_database else work_admission.lease(work_admission.inventory_lock(database)):
                if closed is not None and closed.is_set():    # still queued when the request ended
                    return None
                return client_dispatch(method, operation, query, body, usage_claim, reuse_check)
        except work_admission.WorkBusy:
            raise InventoryError("Inventory maintenance is in progress", 503, {"code": MAINTENANCE_CODE}) from None

    def peers_standing(sockets):
        """What `standing` says now about each address that holds one of `sockets`, asked once an address; 503 when
        it cannot be asked. Runs in a thread."""
        found = {}
        for socket in sockets:
            host = _peer(socket)
            if host not in found:
                try:
                    found[host] = standing(socket)[0]
                except Exception as exc:
                    log.warning("Inventory could not check an open event socket (%s)", type(exc).__name__)
                    found[host] = 503
        return found

    async def drop(socket, status):
        """Close an event socket that may no longer be served and free its slot (before the first await)."""
        for group in listeners.values():
            group.discard(socket)
        printer_sockets.discard(socket)
        with contextlib.suppress(Exception):    # already closed, or the peer does not take the close in time
            await asyncio.wait_for(socket.close(code=1008 if status == 403 else 1013), EVENT_SEND_SECONDS)

    async def publish(events):
        """Tell the open event sockets of each kind what a write changed, after asking whether their addresses may
        still be served."""
        held = [s for kind in {kind for kind, _, _ in events} for s in listeners[kind]]
        refused = []
        if held:
            found = await run_in_threadpool(peers_standing, held)
            refused = [(s, found[_peer(s)]) for s in held if found[_peer(s)] != 200]
        # the drops come first: each leaves the listeners before the events are handed out
        await asyncio.gather(*(drop(s, status) for s, status in refused),
                             _publish_to(listeners, events, EVENT_SEND_SECONDS))

    def client_failure(exc):
        """The answer to a failed client request, worded as the other inventory servers word theirs."""
        if isinstance(exc, InventoryError):
            status, text = exc.status or 503, str(exc)
            if text.startswith("missing inventory"):
                text = "No " + text[len("missing inventory "):] + " found."
        elif isinstance(exc, http_body.BodyTooLarge):
            return JSONResponse({"message": "inventory request too large"}, status_code=413)
        elif isinstance(exc, store.unavailable) and not isinstance(exc, store.rejected):
            return JSONResponse({"message": "inventory database unavailable", **away}, status_code=503)
        else:
            status, text = 422, "invalid inventory record"
        if status == 422:
            return JSONResponse({"detail": [{"loc": ["body"], "msg": text, "type": "value_error"}]}, status_code=422)
        return JSONResponse({**getattr(exc, "body", {}), "message": text}, status_code=status)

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
                        body = json.loads(await http_body.read_bytes(request, CLIENT_WRITE_CAP, stop=ending))
                    except ValueError:
                        raise InventoryError("the body must be JSON", 422) from None
                else:
                    body = await http_body.read_json_object(request, cap=CLIENT_WRITE_CAP, stop=ending)
            if write and (lost := await run_in_threadpool(write_refusal, request, True)):
                return lost
            usage_claim = reuse_check = None
            if method == "PUT" and operation[2:] == ["use"]:
                def usage_claim():    # made only for a store that keeps receipts
                    request.state.giving_back = False
                    return _printer_claim(request, operation, body)
                # a registered printer that writes as a client is still a printer to the reused-number check
                if getattr(request.state, "printer", False) and _is_id(operation[1]):
                    reuse_check = functools.partial(refuse_reused, request, int(operation[1]), body)
            answer, events = await _dispatch_in_pool(ending, write, client_dispatch_admitted, method, operation,
                                                     dict(request.query_params), body, usage_claim, reuse_check)
            if write:
                log.info("Inventory write accepted: peer=%s %s %s", request.client.host, method, "/".join(operation))
            await publish(events)
            return answer if isinstance(answer, Response) else JSONResponse(answer)
        except _WriteInterrupted as exc:
            return exc.response()
        except datastore_mode.DatastoreRefused as exc:
            return refused(exc)
        except http_body.BodyStopped:
            return JSONResponse({"message": STOPPING}, status_code=503)
        except (InventoryError, http_body.BodyTooLarge, http_body.BadBody, ValueError, TypeError, OverflowError,
                *store.unavailable, *store.rejected) as exc:
            return client_failure(exc)

    async def endpoint(request):
        try:
            status, printer, role = await run_in_threadpool(standing, request)    # it may read the database
        except datastore_mode.DatastoreRefused as exc:
            return JSONResponse(datastore_mode.refusal_fields(exc), status_code=503)
        if status != 200:
            return JSONResponse({"message": "printer not allowed or inventory not ready"}, status_code=status)
        if legacy:
            # A printer address reads, reports usage and, with the switch, edits a spool: nothing else (3.1(3)). A listed
            # client reads the full scope and, when it may write, writes it.
            method = "GET" if request.method == "HEAD" else request.method
            operation = request.path_params["operation"].strip("/").split("/")
            host = request.client.host if request.client is not None else None
            request.state.printer = printer
            # A registered printer writes as a client only through an entry for its exact address (R6-S1): a network
            # entry that covers it gives reads.
            try:
                writes = (await run_in_threadpool(lambda: clients_now().exact_role(host)) if printer
                          else role) == inventory_api_clients.READ_WRITE
            except datastore_mode.DatastoreRefused as exc:
                return JSONResponse(datastore_mode.refusal_fields(exc), status_code=503)
            except (OSError, inventory_api_clients.ClientsError):
                return JSONResponse({"message": "printer not allowed or inventory not ready"}, status_code=503)
            # A tag reader admitted by its address reads and looks up tags; only its own client entry lets it write.
            if method != "GET" and printer and not writes:
                try:
                    reader = await run_in_threadpool(only_looks_up, host)
                except (OSError, ValueError):
                    return JSONResponse({"message": "printer not allowed or inventory not ready"}, status_code=503)
                if reader:
                    return JSONResponse({"message": READER_REFUSAL}, status_code=403)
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
                body = await http_body.read_json_object(request, cap=cap, stop=ending)
            if legacy and request.method in ("PUT", "PATCH") and (lost := await run_in_threadpool(write_refusal, request, False)):
                return lost
            result = await _dispatch_in_pool(ending, request.method not in ("GET", "HEAD"), dispatch_admitted,
                                             request, body)
            if legacy and request.method in ("PUT", "PATCH"):
                await publish([("spool", "updated", compat_record("spool", result))])
            if legacy and request.method == "PUT":
                log.info("Moonraker inventory usage accepted: peer=%s spool=%s", request.client.host, result["id"])
                return JSONResponse({"id": result["id"]})
            if moonraker_only and not legacy:
                return JSONResponse({"id": result["id"]})
            return result if isinstance(result, Response) else JSONResponse(result)
        except _WriteInterrupted as exc:
            return exc.response()
        except datastore_mode.DatastoreRefused as exc:
            return refused(exc)
        except InventoryError as exc:
            return JSONResponse({**exc.body, "message": str(exc)}, status_code=exc.status or 503)
        except http_body.BodyStopped:
            return JSONResponse({"message": STOPPING}, status_code=503)
        except http_body.BodyTooLarge:
            return JSONResponse({"message": "inventory request too large"}, status_code=413)
        except (http_body.BadBody, ValueError, TypeError, OverflowError, *store.rejected):
            return JSONResponse({"message": "invalid inventory record"}, status_code=422)
        except store.unavailable:
            return JSONResponse({"message": "inventory database unavailable", **away}, status_code=503)

    def event_socket(kind):
        async def serve(socket):
            # Moonraker gates extrusion reporting on the spool connection; clients follow every kind through it.
            # Events come from writes made through this listener.
            try:
                status, printer, _ = await run_in_threadpool(standing, socket)
            except datastore_mode.DatastoreRefused:
                await socket.close(code=1013)
                return
            host = _peer(socket)
            held = [s for group in listeners.values() for s in group]
            # One address holds few sockets, and the last slots are for printers' spool sockets (a printer reports
            # extrusion only while its spool socket is open).
            reserved = printer and kind == "spool"
            if ("origin" in socket.headers or status != 200 or len(held) >= EVENT_LISTENERS
                    or sum(1 for s in held if s.client is not None and s.client.host == host) >= EVENT_PER_PEER
                    or (not reserved and len(held) - len(printer_sockets) >= EVENT_LISTENERS - EVENT_PRINTER_SLOTS)):
                await socket.close(code=1013 if status == 503 else 1008)    # 1013: try again later
                return
            await socket.accept()
            listeners[kind].add(socket)
            if reserved:
                printer_sockets.add(socket)
            receiving = asyncio.ensure_future(socket.receive())    # one receive, kept across the checks
            try:
                while not (await asyncio.wait({receiving}, timeout=EVENT_RECHECK_SECONDS))[0]:
                    if socket in listeners[kind]:    # not already dropped by a write
                        status = (await run_in_threadpool(peers_standing, [socket]))[_peer(socket)]
                        if status == 403:    # 503 changes nothing here: nothing is being sent
                            await drop(socket, status)
                            return
                if receiving.result()["type"] != "websocket.disconnect":
                    with contextlib.suppress(RuntimeError):    # a write may have closed it just now
                        await socket.close(code=1003)
            finally:
                receiving.cancel()
                listeners[kind].discard(socket)
                printer_sockets.discard(socket)
        return serve

    def check_database():
        guard()
        with _opened(store, "GET")() as repo:
            repo.check_readable()

    async def native_ready(request):
        """ENTERPRISE_PG: 200 when the database answers at the expected schema version."""
        try:
            await run_in_threadpool(check_database)
        except (datastore_mode.DatastoreRefused, *store.unavailable):
            return JSONResponse({"ready": False, "reason": "inventory_unavailable"}, status_code=503)
        return JSONResponse({"ready": True})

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
                       Route("/", port_page, methods=["GET"]),
                       Route("/api/v1/{operation:path}", endpoint,
                             methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])])
        app = _legacy_app(routes, lifespan=lifespan)
        app.state.legacy_policy = legacy_policy    # the port page reads the Hub's port there
        return app
    if moonraker_only:
        routes.extend([Route("/api/v1/spool/{spool_id:int}", endpoint, methods=["GET"]),
                       Route("/api/v1/spool/{spool_id:int}/use", endpoint, methods=["PUT"])])
    else:
        routes.append(Route("/api/v1/{operation:path}", endpoint, methods=["GET", "POST", "PATCH", "PUT", "DELETE"]))
        if in_database and not moonraker_only:
            routes.append(Route("/ready", native_ready, methods=["GET"]))
    return Starlette(routes=routes, lifespan=lifespan, middleware=[
        Middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"]), Middleware(TellUnconfirmed)])


def _legacy_app(routes, lifespan=None):
    app = Starlette(routes=routes, lifespan=lifespan, middleware=[Middleware(TellUnconfirmed)])
    app.router.redirect_slashes = False
    return app

def init_empty(database: Path, meta: Path) -> None:
    """Create whichever of the empty store and the meta file is missing; check the one that exists.
    ValueError, OSError or sqlite3.Error when a file is there but is not a valid one. DatastoreRefused, before either
    file is read or written, when the database mode refuses the store (I01, I02; W48)."""
    datastore_mode.guard_store("I01", database)
    datastore_mode.guard_store("I02", meta)
    for path, create, check in ((database, create_empty, _check_store), (meta, inventory_meta.create, _check_meta)):
        if path.exists():
            check(path)
        else:
            create(path)


def _check_store(path):
    datastore_mode.guard_store("I01", path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        try:
            verify_snapshot(db)
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"{path} is not a valid inventory store: {exc}") from None


def _check_meta(path):
    inventory_meta.open_meta(path).close()


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, nargs="?")
    parser.add_argument("--init-empty", action="store_true",
                        help="create the empty store and meta file that are missing, then exit")
    parser.add_argument("--db", type=Path, default=DEFAULT_DATABASE, help="the store for --init-empty")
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
    # The store is chosen once per process. When the mode record names the other one, the service ends as a failure and
    # systemd (Restart=on-failure) starts it on that store: requests in flight finish on the store they started with.
    backend = _backend()
    moved = []    # filled when the service ends for that
    asked = threading.Event()    # set when the service is asked to end for that: the limits of the hard end begin

    def leave() -> bool:
        """Begin uvicorn's clean stop, which waits for the requests in flight; False when one is already under way."""
        # uvicorn's own handler is on SIGINT while it serves. The stop is asked for on its server, not with a signal:
        # a second SIGINT would force the end.
        server = getattr(signal.getsignal(signal.SIGINT), "__self__", None)
        if not isinstance(server, uvicorn.Server):
            moved.append(True)
            asked.set()
            signal.raise_signal(signal.SIGINT)
        elif server.should_exit:
            return False
        else:
            moved.append(True)
            asked.set()
            server.should_exit = True
        return True

    def serve(app, **options):
        _arm_end(asked)
        if "ssl_certfile" in options:
            asyncio.constants.SSL_SHUTDOWN_TIMEOUT = TLS_CLOSE_LIMIT    # read by asyncio at each new connection
        uvicorn.run(app, timeout_graceful_shutdown=STOP_LIMIT, **options)
        if moved:
            sys.exit(1)     # not a clean end, or systemd would leave it stopped

    def provider(**options):
        return None if backend is None else backend(**options)

    if args.init_empty:
        try:
            init_empty(args.db, args.meta or args.db.with_name(inventory_meta.PATH.name))
        except datastore_mode.DatastoreRefused as exc:
            print(f"cannot initialize the inventory: {datastore_mode.REASONS.get(exc.reason, exc.reason)} "
                  f"(reason {exc.reason}); {exc.action}", file=sys.stderr)
            sys.exit(1)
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
        clients = _listener_clients(clients_file)
        bind = takeover.listener_bind(policy, clients)
        if bind is None:
            parser.error("the listener needs a printer address or a listed client")
        serve(create_app(args.database, legacy_policy=args.legacy_policy, meta=args.meta,
                         printer_edits=printer_edits_from_policy(args.legacy_policy), api_clients=clients_file,
                         generation=takeover.started_generation(),
                         on_store_moved=leave, provider=provider()),
              host=bind, port=takeover.PORT, proxy_headers=False, access_log=False, limit_concurrency=128,
              ws_max_size=4096)
        return
    if args.moonraker_bind is not None:
        if not all(credentials) or args.moonraker_bind.is_unspecified or args.moonraker_bind.is_multicast:
            parser.error("Moonraker requires a specific bind address and all three TLS files")
        if args.nfc_read_only:
            serve(create_app(args.database, moonraker_only=False, nfc_read_only=True,
                             on_store_moved=leave, provider=provider(read_only=True)),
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
            serve(
                create_app(args.database, moonraker_only=True, writer_ca=fingerprint, meta=args.meta,
                           on_store_moved=leave, provider=provider()),
                host=str(args.moonraker_bind), port=args.port, limit_concurrency=64,
                ssl_certfile=str(args.server_cert), ssl_keyfile=str(args.server_key),
                ssl_ca_certs=str(frozen_ca), ssl_cert_reqs=ssl.CERT_REQUIRED,
                proxy_headers=False, access_log=False)
        return
    if any(credentials):
        parser.error("TLS files require --moonraker-bind")
    serve(create_app(args.database, meta=args.meta, on_store_moved=leave, provider=provider()),
          host="127.0.0.1", port=args.port,
          proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
