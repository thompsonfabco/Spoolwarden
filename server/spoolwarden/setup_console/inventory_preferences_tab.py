"""Account and browser scoped filament favorites and named inventory queries."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from contextlib import closing

import anyio
from starlette.responses import JSONResponse

from .. import config, datastore_mode, demo, inventory, moved_store
from ..inventory_backends import configured_client
from ..inventory_visibility import public_row
from ..inventory_identity import authority_id
from ..inventory_port import inventory_provider
from .overview_layout import _profile

COOKIE = "sw_inventory_profile"  # Opaque local browser identity when account sessions are unavailable.
MAX_FAVORITES = 256  # Bound per-authority favorite storage.
MAX_SEARCHES = 64  # Maximum named searches per account and authority.


def _query(raw, filaments):
    from ..setup_page import Refused
    if not isinstance(raw, dict) or set(raw) - {"q", "filter", "sort", "filament_id"}:
        raise Refused(400, "Invalid saved search")
    query, flt = raw.get("q", ""), raw.get("filter", "")
    sort, fid = raw.get("sort", "id_asc"), raw.get("filament_id")
    if not isinstance(query, str) or len(query) > 160 or not query.isprintable() and query:
        raise Refused(400, "Invalid search text")
    if flt not in ["", *inventory.filter_names()] or sort not in ("id_asc", "id_desc"):
        raise Refused(400, "Invalid search filter or sort")
    if fid is not None and (type(fid) is not int or fid not in filaments):
        raise Refused(400, "Filament unavailable")
    return {"q": query, "filter": flt, "sort": sort, "filament_id": fid}


def _apply(data, body, filaments):
    from ..setup_page import Refused
    action = body.get("action")
    if action in ("favorite", "unfavorite"):
        fid = body.get("filament_id")
        if type(fid) is not int or fid not in filaments:
            raise Refused(409, "Filament unavailable")
        favorites = set(data["favorites"])
        if action == "favorite":
            favorites.add(fid)
        else:
            favorites.discard(fid)
        if len(favorites) > MAX_FAVORITES:
            raise Refused(400, "Too many favorite filaments")
        data["favorites"] = sorted(favorites)
    elif action in ("save_search", "delete_search"):
        name = body.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 60 or not name.isprintable():
            raise Refused(400, "Invalid search name")
        name = name.strip()
        if action == "delete_search":
            data["searches"].pop(name, None)
        else:
            if len(data["searches"]) >= MAX_SEARCHES and name not in data["searches"]:
                raise Refused(400, "Too many saved searches")
            data["searches"][name] = {"version": 1, **_query(body.get("query"), filaments)}
    else:
        raise Refused(400, "Unknown preference operation")


def _view(data, scope, authority, body, filaments):
    """Drop what names a filament that is gone, apply `body`, and give `(the data to keep, the answer)`."""
    from ..setup_page import Refused
    data["favorites"] = [fid for fid in data["favorites"] if fid in filaments]
    data["searches"] = {k: v for k, v in data["searches"].items()
                        if v.get("filament_id") is None or v["filament_id"] in filaments}

    def revision():
        return hashlib.sha256(json.dumps([scope, authority, data], sort_keys=True).encode()).hexdigest()

    if body is not None:
        if body.get("revision") != revision():
            raise Refused(409, "Account or inventory preferences changed")
        _apply(data, body, filaments)
    return data, {**data, "authority": authority, "revision": revision(), "filaments": [
        {"id": fid, "name": f.get("name"), "vendor": (f.get("vendor") or {}).get("name")}
        for fid, f in sorted(filaments.items())]}


def preferences(client, scope, authority, body=None, *, store=None):
    from ..setup_page import Refused
    database = store is None and moved_store.in_database("M19")
    name = "inventory-preferences.sqlite3"
    path = store or demo.where(config.paths().state / name, name)
    if not database:
        datastore_mode.guard_store("M19", path, backend="sqlite")
        path.parent.mkdir(parents=True, exist_ok=True)
    if body is not None and body.get("authority") != authority:
        raise Refused(409, "Inventory authority changed")
    available = inventory_provider(client).list_filaments()
    filaments = {f["id"]: f for f in available if public_row(f)}
    empty = {"favorites": [], "searches": {}}
    if database:
        records = moved_store.forms().Records("ops.inventory_preference", ("scope", "authority"), json_columns=("data",),
                                               touch="updated_at")
        with moved_store.transaction("M19") as tx:
            row = records.get(tx, scope, authority)
            old = json.dumps(row["data"], sort_keys=True) if row else None
            data, answer = _view(row["data"] if row else empty, scope, authority, body, filaments)
            if (row and json.dumps(data, sort_keys=True) != old) or (not row and body is not None):
                records.put(tx, {"scope": scope, "authority": authority, "data": data})
        return answer
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA synchronous=EXTRA")  # an answered write survives a power cut
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS preferences (scope TEXT, authority TEXT, data TEXT, PRIMARY KEY(scope,authority))")
        args = (scope, authority)
        row = db.execute("SELECT data FROM preferences WHERE scope=? AND authority=?", args).fetchone()
        data, answer = _view(json.loads(row[0]) if row else empty, scope, authority, body, filaments)
        serialized = json.dumps(data, sort_keys=True)
        if (row and serialized != row[0]) or (not row and body is not None):
            db.execute("INSERT OR REPLACE INTO preferences VALUES (?, ?, ?)", (*args, serialized))
        return answer


def routes(page, run):
    from ..setup_page import Refused

    def answer(request, body=None):
        profile = _profile(request)
        if profile is None:
            raise Refused(403, "Sign in to use personal inventory preferences")
        token = None
        if profile.startswith("browser"):
            token = request.cookies.get(COOKIE)
            if not token or not re.fullmatch(r"[a-f0-9]{64}", token):
                token = secrets.token_hex(32)
            profile += ":" + hashlib.sha256(token.encode()).hexdigest()
        cfg = config.load()
        data = preferences(configured_client(cfg), profile, authority_id(cfg), body)
        reply = JSONResponse(data)
        if token and token != request.cookies.get(COOKIE):
            reply.set_cookie(COOKIE, token, max_age=31536000, httponly=True, samesite="strict",
                             secure=request.url.scheme == "https", path="/setup")
        return reply

    async def listing(request, body):
        return await anyio.to_thread.run_sync(run, answer, request)

    async def update(request, body):
        return await anyio.to_thread.run_sync(run, answer, request, body)

    return [("/spools/preferences", page.guard(listing), "GET"),
            ("/spools/preferences", page.guard(update, write=True), "POST")]
