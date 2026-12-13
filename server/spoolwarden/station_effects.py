"""Durable native station follow-up: coalesce safely repeatable profile rebuild requests."""
from __future__ import annotations

import logging
from urllib.parse import urlencode

from . import inventory
from .inventory_client import InventoryError
from .inventory_database import EFFECT_KINDS, EFFECTS_VERSION
from .station_p4 import DIGEST, Refused, identifier, receipt_authority

log = logging.getLogger(__name__)


def effect_page(client, *, limit=50, after=0, kind=None, pending=False, authority=None):
    if type(limit) is not int or not 1 <= limit <= 50 or type(after) is not int or not 0 <= after < 2**63:
        raise Refused(422, "Invalid station effect page")
    authority = authority if authority is not None else receipt_authority(client)
    if not isinstance(authority, str) or not DIGEST.fullmatch(authority):
        raise Refused(503, "Native inventory generation unavailable")
    args = {"authority": authority, "limit": limit, "after": after}
    if kind is not None:
        args["kind"] = kind
    if pending:
        args["pending"] = "true"
    try:
        page = client.get("station-effects?" + urlencode(args))
    except InventoryError:
        raise Refused(503, "Native station effects unavailable") from None
    if receipt_authority(client) != authority:
        raise Refused(409, "Inventory generation changed")
    if (not isinstance(page, dict) or set(page) != {"effects", "next"}
            or not isinstance(page["effects"], list) or len(page["effects"]) > limit):
        raise Refused(503, "Invalid station effect page")
    previous = after
    for row in page["effects"]:
        if (not isinstance(row, dict) or set(row) != {"seq", "device", "action_id", "kind", "payload", "state", "spool_id"}
                or type(row["seq"]) is not int or not previous < row["seq"] < 2**63
                or not identifier(row["device"]) or not identifier(row["action_id"])
                or row["kind"] not in EFFECT_KINDS or (kind is not None and row["kind"] != kind)
                or row["state"] not in ("pending", "done") or (pending and row["state"] != "pending")
                or not isinstance(row["payload"], dict)
                or type(row["spool_id"]) is not int or not 1 <= row["spool_id"] <= 2**31 - 1):
            raise Refused(503, "Invalid station effect")
        previous = row["seq"]
    if page["next"] is not None and (type(page["next"]) is not int or page["next"] != previous or len(page["effects"]) != limit):
        raise Refused(503, "Invalid station effect cursor")
    return page


def queue_profile_rebuilds(client):
    """One bounded batch per Hub maintenance round; never retry an inventory mutation."""
    from .profiles import builds

    # Generation rotation uses this same cross-process lock. The rebuild request
    # is an atomic file replacement, not a synchronous profile build or printer call.
    with inventory._LOCK:
        try:
            authority = receipt_authority(client)
            if authority is None:
                return 0
            capability = client.get("station-actions/status")
            if (not isinstance(capability, dict) or capability.get("version") != EFFECTS_VERSION
                    or not isinstance(capability.get("store"), str) or not DIGEST.fullmatch(capability["store"])):
                return 0
            page = effect_page(client, kind="profile_rebuild", pending=True, authority=authority)
            sequences = [row["seq"] for row in page["effects"]]
            if not sequences:
                return 0
            if receipt_authority(client) != authority:
                return 0
            builds.request_rebuild("native station inventory changed")
            if receipt_authority(client) != authority:
                return 0
            result = client.post("station-effects/profile-queued",
                                 {"authority": authority, "store": capability["store"], "sequences": sequences})
            if result != {"queued": len(sequences)}:
                raise Refused(503, "Station profile queue acknowledgement unavailable")
            return len(sequences)
        except (InventoryError, Refused, OSError, ValueError) as exc:
            log.warning("Station profile requests remain pending: %s", type(exc).__name__)
            return 0
