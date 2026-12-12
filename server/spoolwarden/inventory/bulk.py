"""Preview and reconcile each selected inventory edit at its actual provider write boundary."""
from __future__ import annotations

import hashlib
import json

from .. import config, event_sink, storage, tags, tagsources
from ..inventory_backends import configured_client
from ..inventory_identity import authority_id
from ..inventory_port import SpoolmanInventory
from ..setup_console.inventory_report_tab import public_row
from . import mutations
from .spoolman_client import _LOCK


class _Changed(ValueError):
    """The selected row or its reviewed change can no longer be confirmed."""


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class _Reviewed(SpoolmanInventory):
    def __init__(self, client, authority, current, sid):
        super().__init__(client)
        self.authority = authority  # Inventory generation selected at review.
        self.current = current  # Resolve the live selection immediately before writing.
        self.sid = sid  # One approved physical spool.
        self.revision = None  # Expected facts for the pending mutation.
        self.desired = {}  # Reviewed fields authorized for this spool.
        self.attempted = False  # Distinguish an uncertain transport result from preflight refusal.

    def visible(self):
        row = self.get_spool(self.sid)
        if (self.current() != self.authority or getattr(row, "authority", self.authority) != self.authority
                or not public_row(row) or not public_row(row.get("filament") or {})):
            raise _Changed()
        return row

    def update_spool(self, spool_id, body):
        if spool_id != self.sid or _digest(self.visible()) != self.revision:
            raise _Changed()
        if any(body.get(k) != value for k, value in self.desired.items()):
            raise _Changed()
        self.attempted = True
        return super().update_spool(spool_id, body)


def _intent(provider, row, op, body):
    if op == "tag":
        scan = tagsources.latest(body["config"])
        if not scan or not 0 <= scan["age_seconds"] <= tagsources.TAG_FRESH:
            raise _Changed()
        uid = tags.normalize_uid(scan["nfc_id"])
        return {"uid": uid, "reader": scan.get("reader")}, {}
    if op == "empty":
        return {"archived": True, "remaining_weight": 0}, {"empty": True}
    place = body.get("location")
    rules = storage.current()
    if not isinstance(place, str) or place not in rules.choosable():
        raise _Changed()
    args = {"location": place, "rules": rules, "locations": rules.choosable()}
    preview = mutations.update_spool(provider, row["id"], dry=True, **args)
    return {"location": preview["location"]}, args


def _matches(provider, row, desired):
    if "uid" in desired:
        uid = desired["uid"]
        return tags.stored(row) == uid and [s["id"] for s in provider.list_spools(archived=True)
                                            if tags.stored(s) == uid] == [row["id"]]
    return all(row.get(k) == v for k, v in desired.items())


def _one(provider, op, item, cfg, apply):
    row = provider.visible()
    identity = _digest(provider.authority, row["id"], row.get("registered"), (row.get("filament") or {}).get("id"))
    if apply and item.get("identity") != identity:
        raise _Changed()
    desired, args = _intent(provider, row, op, {**item, "config": cfg})
    revision = _digest(row)
    token = _digest(identity, revision, op, item.get("location"), desired)
    output = {"id": row["id"], "identity": identity, "revision": token, "after": desired,
              "before": {"location": row.get("location")} if op == "move" else
                        {"archived": bool(row.get("archived")), "remaining_weight": row.get("remaining_weight")} if op == "empty" else
                        {"uid": tags.stored(row)}}
    if apply and item.get("after") != desired:
        raise _Changed()
    if _matches(provider, row, desired):
        return {**output, "status": "current"}
    if apply and item.get("revision") != token:
        raise _Changed()
    provider.revision = revision
    if op == "tag":
        mutations.link_tag(provider, row["id"], desired["uid"], force=False, dry=not apply, keep_sealed=True)
    elif apply:
        provider.desired = desired
        mutations.update_spool(provider, row["id"], dry=False, **args)
    if not apply:
        return {**output, "status": "eligible"}
    if _matches(provider, provider.visible(), desired):
        return {**output, "status": "confirmed"}
    return {"id": row["id"], "status": "uncertain"}


def perform(body, apply=False, cfg=None):
    from ..setup_page import Refused
    current = config.load if cfg is None else lambda: cfg
    initial = current()
    authority, op, items = body.get("authority"), body.get("operation"), body.get("items")
    if authority != authority_id(initial):
        raise Refused(409, "Inventory changed. Reload the selection.")
    if (op not in ("move", "empty", "tag") or not isinstance(items, list) or not 1 <= len(items) <= 100
            or any(not isinstance(i, dict) or type(i.get("id")) is not int or i["id"] < 1 for i in items)
            or len({i["id"] for i in items}) != len(items) or op == "tag" and len(items) != 1):
        raise Refused(400, "Review up to 100 distinct spools or scan one tag at a time.")
    if op == "move":        # a place that is no storage location is the caller's mistake: say so, not "unavailable" per spool
        places = storage.current().choosable()
        if any(i.get("location") not in places for i in items):
            raise Refused(400, "Choose one of the Hub's storage locations for each spool.")
    client = configured_client(initial)
    results = []
    for item in items:
        provider = _Reviewed(client, authority, lambda: authority_id(current()), item["id"])
        try:
            with event_sink.held(), _LOCK:
                result = _one(provider, op, item, initial, apply)
        except Exception:
            # A backend can accept a write before its reply fails. Re-preview a failed row before retry.
            result = {"id": item["id"], "status": "uncertain" if provider.attempted else "unavailable"}
        results.append(result)
    return {"items": results}
