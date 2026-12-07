"""Serve native inventory locally or expose the certificate-authenticated Moonraker subset."""
from __future__ import annotations

import argparse
import hashlib
import tempfile
import ipaddress
import ssl
import csv
from contextlib import asynccontextmanager, closing
import io
import json
import logging
import math
import time
from pathlib import Path
import sqlite3

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute

from .inventory_database import NativeInventory
from . import http_body, moonraker_takeover as takeover, tags
from .spoolman import EXTRA_FIELDS, SpoolmanError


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


def create_app(database: Path, *, moonraker_only=False, legacy_policy: Path | None = None,
               nfc_read_only=False, writer_ca=None):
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

    path_uri = database.resolve().as_uri()
    uri = path_uri + "?mode=rw"

    reports: dict[str, tuple[int, int]] = {}
    nfc_reads: dict[str, tuple[int, int]] = {}
    log = logging.getLogger("uvicorn.error")

    def admission(connection, *, nfc=False) -> int:
        if (nfc or legacy_policy is not None) and "origin" in connection.headers:
            return 403
        if legacy_policy is None:
            return 200
        try:
            policy, armed = takeover.read_policy(legacy_policy)
        except (OSError, ValueError):
            return 503
        if connection.client is None or connection.client.host not in (policy.nfc_readers if nfc else policy.clients):
            return 403
        return 200 if armed else 503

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
            takeover.read_policy(legacy_policy)
            await run_in_threadpool(probe)
        except (OSError, ValueError, sqlite3.Error):
            return JSONResponse({"message": "not ready"}, status_code=503)
        return JSONResponse({"name": takeover.NAME})

    def dispatch(request, body):
        if moonraker_only:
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
            if len(operation) == 2 and operation[0] == "export" and operation[1] in ("spools", "filaments"):
                if method != "GET":
                    raise SpoolmanError("unsupported inventory operation", 405)
                if request.query_params.get("fmt", "csv") != "csv":
                    raise SpoolmanError("unsupported inventory export format", 422)
                return _export_csv(inventory, operation[1])
            if operation == ["info"] and method == "GET":
                db.execute("SELECT s.payload, f.payload, v.payload FROM spool s "
                           "JOIN filament f ON f.id=s.filament_id LEFT JOIN vendor v ON v.id=f.vendor_id LIMIT 0")
                if request.query_params.get("writer_authority") == "true":
                    return _writer_proof(database)
                return {"version": "1.0", "name": "Spoolwarden inventory"}
            if len(operation) == 2 and operation[0] == "field" and method == "GET":
                return [{"key": key, "name": key, "field_type": typ} for entity, key, typ in EXTRA_FIELDS
                        if entity == operation[1]]
            kind = operation[0]
            if kind not in ("vendor", "filament", "spool"):
                raise SpoolmanError("unknown inventory operation", 404)
            if len(operation) == 1:
                if method == "POST":
                    return getattr(inventory, "create_" + kind)(body)
                if method == "GET":
                    if kind == "spool":
                        archived = request.query_params.get("allow_archived", "false").lower() == "true"
                        return inventory.list_spools(archived=archived)
                    return inventory.list_vendors() if kind == "vendor" else inventory.list_filaments()
            elif len(operation) in (2, 3) and operation[1].isascii() and operation[1].isdigit():
                key = int(operation[1])
                if len(operation) == 2 and kind in ("filament", "spool"):
                    if method == "GET":
                        return getattr(inventory, "get_" + kind)(key)
                    if method == "PATCH":
                        return getattr(inventory, "update_" + kind)(key, body)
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

    async def endpoint(request):
        status = admission(request)
        if status != 200:
            return JSONResponse({"message": "printer not allowed or inventory not ready"}, status_code=status)
        if legacy_policy is not None and request.method == "PUT" and not rate_ok(request.client.host):
            return JSONResponse({"message": "printer usage rate exceeded"}, status_code=429)
        try:
            body = {}
            if request.method in ("POST", "PUT", "PATCH"):
                if request.headers.get("origin") or request.headers.get("content-type", "").split(";")[0] != "application/json":
                    return JSONResponse({"message": "expected a local JSON client"}, status_code=415)
                body = await http_body.read_json_object(request, cap=1024 if legacy_policy else 1 << 20)
            result = await run_in_threadpool(dispatch_admitted, request, body)
            if moonraker_only:
                if legacy_policy is not None and request.method == "PUT":
                    log.info("Moonraker inventory usage accepted: peer=%s spool=%s", request.client.host, result["id"])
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

    async def spool_socket(socket):
        # Moonraker gates extrusion reporting on this connection. The native
        # store retains archived spools and has no delete operation to announce.
        if "origin" in socket.headers or admission(socket) != 200:
            await socket.close(code=1008)
            return
        await socket.accept()
        if (await socket.receive())["type"] != "websocket.disconnect":
            await socket.close(code=1003)

    nfc_route = Route("/api/v1/nfc/{uid}", nfc_lookup, methods=["GET"])
    if nfc_read_only:
        # main() serves this application only on a listener that requires a client certificate.
        return _legacy_app([nfc_route], lifespan=lifespan)
    routes = [WebSocketRoute("/api/v1/spool", spool_socket)]
    if moonraker_only:
        routes.extend([Route("/api/v1/spool/{spool_id:int}", endpoint, methods=["GET"]),
                       Route("/api/v1/spool/{spool_id:int}/use", endpoint, methods=["PUT"])])
    else:
        routes.append(Route("/api/v1/{operation:path}", endpoint, methods=["GET", "POST", "PATCH", "PUT"]))
    if legacy_policy is not None:
        # Legacy Moonraker may address the Hub by an existing DNS name. Drop
        # proxy headers and enforce the peer allowlist on HTTP and WebSocket.
        routes.extend([nfc_route, Route(takeover.READY, readiness, methods=["GET"])])
        return _legacy_app(routes, lifespan=lifespan)
    return Starlette(routes=routes, lifespan=lifespan, middleware=[
        Middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])])


def _legacy_app(routes, lifespan=None):
    app = Starlette(routes=routes, lifespan=lifespan)
    app.router.redirect_slashes = False
    return app

def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--port", type=int, default=7913)
    parser.add_argument("--moonraker-bind", type=ipaddress.IPv4Address,
                        help="serve only remote Moonraker spool checks and extrusion over mutual TLS")
    parser.add_argument("--nfc-read-only", action="store_true", help="only tag lookup; requires mutual TLS")
    parser.add_argument("--legacy-policy", type=Path, help="managed same-port stock Moonraker compatibility")
    parser.add_argument("--server-cert", type=Path)
    parser.add_argument("--server-key", type=Path)
    parser.add_argument("--client-ca", type=Path, help="dedicated CA for authorized Moonraker clients")
    args = parser.parse_args()
    credentials = (args.server_cert, args.server_key, args.client_ca)
    if args.nfc_read_only and (args.moonraker_bind is None or args.legacy_policy is not None):
        parser.error("NFC-only authentication requires a separate TLS bind and all three TLS files")
    if args.legacy_policy is not None:
        if args.moonraker_bind is not None or any(credentials):
            parser.error("legacy takeovers and mutual TLS listeners are separate services")
        policy, _ = takeover.read_policy(args.legacy_policy)
        uvicorn.run(create_app(args.database, legacy_policy=args.legacy_policy), host=policy.bind,
                    port=takeover.PORT, proxy_headers=False, access_log=False, limit_concurrency=128,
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
                create_app(args.database, moonraker_only=True, writer_ca=fingerprint),
                host=str(args.moonraker_bind), port=args.port, limit_concurrency=64,
                ssl_certfile=str(args.server_cert), ssl_keyfile=str(args.server_key),
                ssl_ca_certs=str(frozen_ca), ssl_cert_reqs=ssl.CERT_REQUIRED,
                proxy_headers=False, access_log=False)
        return
    if any(credentials):
        parser.error("TLS files require --moonraker-bind")
    uvicorn.run(create_app(args.database), host="127.0.0.1", port=args.port,
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
