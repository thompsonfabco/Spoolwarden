"""Durable native station follow-up through the existing profile owners."""
from __future__ import annotations

import logging
from urllib.parse import urlencode

from . import inventory
from .inventory_client import InventoryError
from .inventory_database import EFFECT_KINDS, EFFECTS_VERSION
from .station_p4 import DIGEST, Refused, identifier, receipt_authority

log = logging.getLogger(__name__)


def _effect_store(client):
    capability = client.get("station-actions/status")
    if (not isinstance(capability, dict) or capability.get("version") != EFFECTS_VERSION
            or not isinstance(capability.get("store"), str) or not DIGEST.fullmatch(capability["store"])):
        return None
    return capability["store"]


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
            store = _effect_store(client)
            if store is None:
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
                                 {"authority": authority, "store": store, "sequences": sequences})
            if result != {"queued": len(sequences)}:
                raise Refused(503, "Station profile queue acknowledgement unavailable")
            return len(sequences)
        except (InventoryError, Refused, OSError, ValueError) as exc:
            log.warning("Station profile requests remain pending: %s", type(exc).__name__)
            return 0


def _reconcile_profile_line(client, row, lib, system):
    from .profiles import lines

    payload = row["payload"]
    item, fid = payload.get("item"), payload.get("filament_id")
    if (not isinstance(item, dict) or type(fid) is not int or fid <= 0
            or any(not isinstance(item.get(k), str) for k in ("vendor", "name", "material"))):
        raise Refused(503, "Invalid station profile evidence")
    filament = client.get(f"filament/{fid}")
    if (not isinstance(filament, dict) or filament.get("id") != fid or filament.get("archived")
            or not isinstance(filament.get("vendor"), dict)):
        raise Refused(409, "Station filament unavailable")
    for field in ("line", "bambu_parent"):
        if item.get(field) is not None and lines.text_problem(item[field]):
            raise Refused(503, "Invalid station profile evidence")
    parent = (item.get("bambu_parent") or "").strip()
    # The builder owns grouping. Do not wait for its line lock while holding
    # the inventory generation lease.
    with lines.locked(wait=False):
        saved = lines.load()
        grouped = lines.group([filament], saved, library=lib, store=system, used_fids=set())
        if len(grouped) != 1:
            raise Refused(409, "Station filament has no current product line")
        lid = next(iter(grouped))
        if parent:
            wanted = (item.get("line") or "").strip() or lines.product_of(
                {"name": item["name"], "vendor": {"name": item["vendor"]}, "extra": {}}, lib) or item["material"]
            line = saved[lid]
            current = (filament["vendor"].get("name"), filament.get("name"), filament.get("material"))
            intended = (item["vendor"], item["name"], item["material"])
            if (lines.line_id_for(item["vendor"], wanted) != lid
                    or any(not isinstance(have, str) or have.strip().casefold() != want.strip().casefold()
                           for have, want in zip(current, intended))):
                raise Refused(409, "Station product line changed")
            if line.parent_source == "user" and line.bambu_parent != parent:
                raise Refused(409, "Station parent conflicts with a current owner choice")
            lines.check_parent(parent, system)
            lines.ensure(saved, line.vendor, line.product, line.material, bambu_parent=parent,
                         library=lib, store=system, used_fids=set())
        lines.save(saved)


def reconcile_profile_lines(client, *, after=0):
    """Deliver one bounded page; failures stay pending and the next page is not starved."""
    from . import library
    from .profiles import builds
    from .profiles.errors import ProfileError

    cursor = 0
    try:
        authority = receipt_authority(client)
        if authority is None:
            return 0, cursor
        store = _effect_store(client)
        if store is None:
            return 0, cursor
        page = effect_page(client, kind="profile_lines", pending=True, authority=authority, limit=10, after=after)
        cursor = page["next"] or 0
        if not page["effects"]:
            return 0, cursor
        # system_store can take live.lock; resolve it before taking inventory._LOCK.
        lib, system = library.load(), builds.system_store()
        with inventory._LOCK:
            if receipt_authority(client) != authority or _effect_store(client) != store:
                return 0, 0
            sequences = []
            for row in page["effects"]:
                try:
                    _reconcile_profile_line(client, row, lib, system)
                except (InventoryError, Refused, ProfileError, OSError, ValueError) as exc:
                    log.warning("Station profile line effect %s remains pending: %s", row["seq"], type(exc).__name__)
                else:
                    sequences.append(row["seq"])
            if not sequences:
                return 0, cursor
            # A prior rebuild effect may have been queued before lines were
            # reconciled. Queue again after the durable line write.
            builds.request_rebuild("native station product lines reconciled")
            if receipt_authority(client) != authority or _effect_store(client) != store:
                return 0, 0
            result = client.post("station-effects/profile-lines-reconciled",
                                 {"authority": authority, "store": store, "sequences": sequences})
            if result != {"reconciled": len(sequences)}:
                raise Refused(503, "Station profile line acknowledgement unavailable")
            return len(sequences), cursor
    except (InventoryError, Refused, ProfileError, OSError, ValueError) as exc:
        log.warning("Station profile line requests remain pending: %s", type(exc).__name__)
        return 0, cursor
