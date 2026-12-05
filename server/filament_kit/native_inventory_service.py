"""Loopback HTTP service for a migrated native inventory database."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from .inventory_database import NativeInventory
from .spoolman import EXTRA_FIELDS, SpoolmanError


def create_app(database: Path):
    uri = database.resolve().as_uri() + "?mode=rw"

    def dispatch(request, body):
        operation = request.path_params["operation"].strip("/").split("/")
        method = request.method
        if method == "HEAD":
            method = "GET"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
            inventory = NativeInventory(db)
            if operation == ["info"] and method == "GET":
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
                    return inventory.record_usage(key, body.get("use_weight"))
            raise SpoolmanError("unsupported inventory operation", 405)

    async def endpoint(request):
        try:
            body = {}
            if request.method in ("POST", "PUT", "PATCH"):
                if request.headers.get("origin") or request.headers.get("content-type", "").split(";")[0] != "application/json":
                    return JSONResponse({"message": "expected a local JSON client"}, status_code=415)
                raw = bytearray()
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > 1 << 20:
                        return JSONResponse({"message": "inventory request too large"}, status_code=413)
                    raw.extend(chunk)
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError("expected an object")
            result = await run_in_threadpool(dispatch, request, body)
            return JSONResponse(result)
        except SpoolmanError as exc:
            return JSONResponse({"message": str(exc)}, status_code=exc.status or 503)
        except (ValueError, TypeError, OverflowError, sqlite3.IntegrityError):
            return JSONResponse({"message": "invalid inventory record"}, status_code=422)
        except sqlite3.Error:
            return JSONResponse({"message": "inventory database unavailable"}, status_code=503)

    return Starlette(routes=[Route("/api/v1/{operation:path}", endpoint, methods=["GET", "POST", "PATCH", "PUT"])],
                     middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])])


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--port", type=int, default=7913)
    args = parser.parse_args()
    uvicorn.run(create_app(args.database), host="127.0.0.1", port=args.port, proxy_headers=False)


if __name__ == "__main__":
    main()
