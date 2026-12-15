"""Actionable inventory findings derived from the selected authority's current records."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone

from . import config, datastore_mode, demo, inventory, tags
from .iso_time import parse_utc
from .inventory_visibility import public_row
from .inventory_port import inventory_provider

STALE_DAYS = 180  # Review stock with no recorded activity for this many days.


def _digest(value) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def findings(client, authority: str, ctx, now: datetime) -> list[dict]:
    provider = inventory_provider(client)
    catalog = provider.list_filaments()
    filament_ids = {f["id"] for f in catalog}
    hidden = {f["id"] for f in catalog if not public_row(f)}
    spools = [s for s in provider.list_spools() if public_row(s) and
              (s.get("filament") or {}).get("id", s.get("filament_id")) not in hidden]
    issues = []
    by_tag = defaultdict(list)
    by_slot = defaultdict(list)

    def issue(kind, ids, evidence):
        ids = sorted(ids)
        issues.append({"kind": kind, "spools": ids, "detail": evidence,
                       "fingerprint": _digest([authority, kind, ids, evidence])})

    for spool in spools:
        if spool.get("archived"):
            continue
        sid = spool["id"]
        tag = tags.stored(spool)
        if tag:
            try:
                tag = tags.normalize_uid(tag)
            except ValueError:
                pass  # Even a legacy noncanonical identifier may be duplicated.
            by_tag[tag].append(sid)
        else:
            issue("missing_tag", [sid], None)
        weight = spool.get("remaining_weight")
        if type(weight) not in (int, float) or not math.isfinite(weight) or weight < 0:
            issue("unknown_mass", [sid], None if weight is None else str(weight))
        fid = (spool.get("filament") or {}).get("id", spool.get("filament_id"))
        if fid not in filament_ids:
            issue("orphan_filament", [sid], fid)
        location = spool.get("location")
        slot = ctx.slot_of(location)
        if slot:
            by_slot[location].append(sid)
        elif inventory.checked_out(spool):
            issue("checkout_location", [sid], [location, *inventory.prev_entry(spool)])
        times = [parse_utc(spool.get(field)) for field in ("registered", "first_used", "last_used", "updated_at")]
        latest = max((t for t in times if t is not None), default=None)
        if latest and now - latest >= timedelta(days=STALE_DAYS):
            issue("stale", [sid], latest.isoformat())
    for tag, ids in by_tag.items():
        if len(ids) > 1:
            issue("duplicate_tag", ids, tag)
    for slot, ids in by_slot.items():
        if len(ids) > 1:
            issue("shared_slot", ids, slot)
    return sorted(issues, key=lambda i: (i["spools"][0], i["kind"]))


class FindingChanged(ValueError):
    """The requested evidence no longer matches the selected inventory."""


def dashboard(client, authority, ctx, *, acknowledge=None, now=None, store=None):
    """Expire acknowledgements when their evidence changes or the condition clears."""
    name = "inventory-health.sqlite3"
    path = store or demo.where(config.paths().state / name, name)
    datastore_mode.guard_store("M15", path, backend="sqlite")
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        # Serialize observations with acknowledgements so an older overlapping read
        # cannot discard an acknowledgement made against newer evidence.
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS acknowledged (authority TEXT, evidence TEXT, PRIMARY KEY(authority, evidence))")
        current = findings(client, authority, ctx, now or datetime.now(timezone.utc))
        live = {row["fingerprint"] for row in current}
        saved = {row[0] for row in db.execute("SELECT evidence FROM acknowledged WHERE authority=?", (authority,))}
        db.executemany("DELETE FROM acknowledged WHERE authority=? AND evidence=?",
                       [(authority, fp) for fp in saved - live])
        if acknowledge is not None:
            if acknowledge not in live:
                raise FindingChanged("Inventory evidence changed. Refresh the dashboard.")
            db.execute("INSERT OR IGNORE INTO acknowledged VALUES (?, ?)", (authority, acknowledge))
            saved.add(acknowledge)
        return {"authority": authority, "stale_days": STALE_DAYS, "acknowledged_count": len(saved & live),
                "issues": [row for row in current if row["fingerprint"] not in saved]}
