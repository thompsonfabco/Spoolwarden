"""Per-account Overview presentation preferences, independent of enabled modules.
ENTERPRISE_PG: one row of devices.overview_layout per account (C36), read and saved in one transaction; a database
that does not answer raises moved_store.Unreachable (never the default layout). Browser-cookie layouts stay as they are."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing

import anyio
from starlette.responses import JSONResponse

from .. import config, datastore_mode, demo, moved_store

WIDGETS = ("start", "low", "summary", "usage", "checks", "environment")  # Stable IDs, including optional module cards.
COOKIE = "sw_overview_layout"  # Standalone Hubs have browser profiles and no user accounts.
LOCK_SQL = "LOCK TABLE devices.overview_layout IN SHARE ROW EXCLUSIVE MODE"  # one layout save at a time


def normalize(value):
    """Require unique known IDs and explicit booleans. Append cards added since a layout was saved."""
    if not isinstance(value, list) or len(value) > len(WIDGETS):
        raise ValueError("Invalid dashboard layout")
    out = []
    seen = set()
    for row in value:
        if not isinstance(row, dict) or set(row) != {"id", "visible"}:
            raise ValueError("Invalid dashboard widget")
        key = row["id"]
        if not isinstance(key, str) or key not in WIDGETS or key in seen or type(row["visible"]) is not bool:
            raise ValueError("Invalid dashboard widget")
        seen.add(key)
        out.append({"id": key, "visible": row["visible"]})
    return out + [{"id": key, "visible": True} for key in WIDGETS if key not in seen]


def _profile(request):
    principal = getattr(request.state, "principal", None)
    if principal is not None and principal.type == "user" and principal.id and principal.session_id:
        return hashlib.sha256(("overview:" + principal.id).encode()).hexdigest()
    if getattr(request.state, "multiuser_login", False):
        return None  # Account sign-out or setup-code fallback has no personal layout.
    return "browser-demo" if demo.is_on() else "browser"


def _stamp(profile, layout):
    return hashlib.sha256(json.dumps([profile, layout], sort_keys=True).encode()).hexdigest()


def _stored(raw):
    """A saved layout, or the default one when it cannot be read (bad JSON, a card that is gone, a wrong shape), so
    the owner can still see and reset it."""
    try:
        return normalize(json.loads(raw))
    except (TypeError, ValueError):
        return normalize([])


def _db_layout(profile, apply, save: bool):
    """The account's layout through `apply`, from devices.overview_layout; written back when `save`."""
    if not save:
        with moved_store.read() as tx:
            tx.cur.execute("SELECT widgets FROM devices.overview_layout WHERE account_hash = %s", (profile,))
            row = tx.cur.fetchone()
        return apply(_stored(json.dumps(row[0])) if row else normalize([]))
    with moved_store.write() as tx:
        tx.cur.execute(LOCK_SQL)
        tx.cur.execute("SELECT widgets FROM devices.overview_layout WHERE account_hash = %s", (profile,))
        row = tx.cur.fetchone()
        layout = apply(_stored(json.dumps(row[0])) if row else normalize([]))
        tx.cur.execute("INSERT INTO devices.overview_layout (account_hash, widgets, updated_at) VALUES (%s, %s::jsonb, now()) "
                       "ON CONFLICT (account_hash) DO UPDATE SET widgets = EXCLUDED.widgets, updated_at = now()",
                       (profile, json.dumps(layout)))
    return layout


def _cookie_layout(request, profile):
    return _stored(request.cookies.get(COOKIE + "_" + profile, "[]"))


def _layout(request, body=None):
    from ..setup_page import Refused

    profile = _profile(request)
    if profile is None:
        if body is not None:
            raise Refused(403, "Sign in to personalize the dashboard")
        return {"editable": False, "widgets": normalize([])}

    def apply(current):
        if body is None:
            return current
        if body.get("revision") != _stamp(profile, current):
            raise Refused(409, "The dashboard layout or account changed")
        try:
            return normalize(body.get("widgets"))
        except ValueError as exc:
            raise Refused(400, str(exc), field="widgets") from None

    if profile.startswith("browser"):
        layout = apply(_cookie_layout(request, profile))
    elif moved_store.in_database("C36"):
        layout = _db_layout(profile, apply, body is not None)
    else:
        name = "overview-layout.sqlite3"
        path = demo.where(config.paths().state / name, name)
        datastore_mode.guard_store("C36", path, backend="sqlite")
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA synchronous=EXTRA")  # an answered write survives a power cut
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS layouts (account TEXT PRIMARY KEY, widgets TEXT NOT NULL)")
            row = db.execute("SELECT widgets FROM layouts WHERE account=?", (profile,)).fetchone()
            layout = apply(_stored(row[0]) if row else normalize([]))
            if body is not None:
                db.execute("INSERT OR REPLACE INTO layouts VALUES (?, ?)", (profile, json.dumps(layout)))
    data = {"editable": True, "widgets": layout, "revision": _stamp(profile, layout)}
    if body is None or not profile.startswith("browser"):
        return data
    reply = JSONResponse(data)
    reply.set_cookie(COOKIE + "_" + profile, json.dumps(layout, separators=(",", ":")), max_age=31536000,
                     httponly=True, samesite="strict", secure=request.url.scheme == "https", path="/setup")
    return reply


def routes(page):
    async def read(request, body):
        return await anyio.to_thread.run_sync(_layout, request)

    async def save(request, body):
        return await anyio.to_thread.run_sync(_layout, request, body)

    return [("/overview/layout", page.guard(read), "GET"),
            ("/overview/layout", page.guard(save, write=True), "POST")]
