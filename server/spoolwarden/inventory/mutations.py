"""Inventory mutations: add spools, link NFC tags, open, update, return, and rename locations."""
from __future__ import annotations

import contextlib
import json
import math
import re
import sys
from collections import Counter


def _pkg_fn(name: str, default):
    pkg = sys.modules.get(__package__)
    return getattr(pkg, name, default) if pkg is not None else default

from .. import event_sink, placement, spool_reuse, storage, tags
from ..datastore_mode import DatastoreRefused
from ..inventory_client import InventoryError
from ..inventory_port import unlisted_spool
from ..profiles import builds, lines as lines_mod
from ..profiles.errors import ProfileError
from ..spoolman import Spoolman, SpoolmanError
from .provider import InventoryProvider, inventory_provider
from . import save_records
from .queries import checked_out, describe, prev_entry, prev_extra, spool_view, state_of, view_context
from .spoolman_client import (
    _LOCK,
    AddFailed,
    AddResult,
    ItemsInvalid,
    LinkResult,
    NotCheckedOut,
    RenamePending,
    SEALED_COMMENT,
    SpoolEditError,
    TagConflict,
    TagReserved,
    _all_spools,
    _is_int,
    _is_num,
    _join_line,
    _new_filament,
    _now,
    _parent,
    _read_back,
    _record_lines,
    _spool_lock,
    _used_locations,
    by_tag,
)

_REQUIRED = ("vendor", "name", "material", "net", "count")      # tare and density are optional: `_default_weights`
_OPT_NUM = ("nozzle", "bed", "price_per_kg", "gross")
DEFAULT_TARE = 200      # grams of an empty spool when neither the filament nor its vendor says (as the label reader guesses)
_HEX = re.compile(r"[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?")
_HALF = re.compile("[\ud800-\udfff]")  # half of a character outside the basic plane, which is no text of its own
_TEMP_RANGE = {"nozzle": (1, 500), "bed": (1, 200)}     # degrees C, wide enough for any filament
_OPT_STR = ("location", "color_hex", "lot", "note", "price_line", "nozzle_range", "bed_range", "spool_note",
            "line", "bambu_parent")
MAX_LINE_TEXT = lines_mod.MAX_TEXT

# why the placement rules chose a spool's location (placement.place's `placed_by`), for the result line
PLACED_BY = {"sealed": "where sealed spools go", "material": "the first place for {material} with room",
             "any": "the first place with room", "overflow": "every place for {material} is full",
             "overflow_none": "no place takes {material} automatically"}

RENAME_BATCH = 20          # a rename of more spools than this is a job with steps, one step per batch


def check_line_text(label: str, key: str, value) -> None:
    """`line` / `bambu_parent`: None or text as `lines.text_problem` allows (at most 100 characters, no `@`)."""
    if value is None:
        return
    problem = lines_mod.text_problem(value)
    if problem:
        raise ValueError(f"{label}: {key} {problem}")


def drop_half_characters(items) -> None:
    """Take half an emoji out of the items' texts (a text was cut in its middle). No store can hold one, and nobody sees it."""
    for it in items if isinstance(items, list) else ():
        if isinstance(it, dict):
            it.update({k: _HALF.sub("", v) for k, v in it.items() if isinstance(v, str) and _HALF.search(v)})


def _validate(items: list[dict]) -> None:
    if not isinstance(items, list) or not items:
        raise ValueError("no items to add")
    problems = []
    for i, it in enumerate(items):
        if isinstance(it, dict):
            problems += [{"item": i, "field": f, "message": m} for f, m in _item_problems(it)]
        else:
            problems.append({"item": i, "field": None, "message": "each item must be an object"})
    if problems:
        raise ItemsInvalid(problems[0]["message"], problems)


def _item_problems(it: dict) -> list[tuple[str, str]]:
    """(the item's key, message) for each thing wrong with one item, in the order `_validate` always checked."""
    out: list[tuple[str, str]] = []
    label = f"{it.get('vendor')} {it.get('name')}"

    def bad(key: str, text: str) -> None:
        out.append((key, f"{label}: {text}"))
    for k in ("vendor", "name", "material"):
        if not isinstance(it.get(k), str) or not it[k].strip():
            bad(k, f"{k} must be a non-empty string")
    for k in ("net", "count"):
        if it.get(k) is None:
            bad(k, f"missing {k}")
    if it.get("count") is not None and (not _is_int(it["count"]) or it["count"] < 1):
        bad("count", "count must be a whole number of at least 1")
    for k in ("net", "tare", "density"):
        if it.get(k) is not None and (not _is_num(it[k]) or it[k] <= 0):
            bad(k, f"{k} must be a positive number")
    for k in _OPT_NUM:
        if it.get(k) is not None and not _is_num(it[k]):
            bad(k, f"{k} must be a number")
    if _is_num(it.get("price_per_kg")) and it["price_per_kg"] < 0:      # 0 is no price, as before
        bad("price_per_kg", "price_per_kg must be above zero")
    for k in _OPT_STR:
        if it.get(k) is not None and not isinstance(it[k], str):
            bad(k, f"{k} must be text")
    hx = it.get("color_hex")
    if hx and not (isinstance(hx, str) and _HEX.fullmatch(hx)):     # Spoolman refuses the filament after the vendor was made: a part-way add
        bad("color_hex", "color_hex must be 6 or 8 hex digits, like 8A8C8E")
    for k, (lo, hi) in _TEMP_RANGE.items():
        if it.get(k) and _is_num(it[k]) and not (float(it[k]).is_integer() and lo <= it[k] <= hi):     # 0 is left out, as before
            bad(k, f"{k} must be a whole number between {lo} and {hi} degrees")
    if it.get("sealed") is not None and not isinstance(it["sealed"], bool):
        bad("sealed", "sealed must be true or false")
    tare = it.get("tare")       # a tare left out is the filament's or vendor's: `add_spools` checks the gross against it
    if _is_num(it.get("gross")) and (it.get("count") != 1 or (tare is not None and (not _is_num(tare) or it["gross"] <= tare))):
        bad("gross", f"gross {it['gross']} g needs count 1 and a weight above the spool")
    for k in ("line", "bambu_parent"):
        if not isinstance(it.get(k), str):                  # None, or not text: reported above
            continue
        try:
            check_line_text(label, k, it.get(k))
        except ValueError as e:
            out.append((k, str(e)))
    return out


def _check_parents(items: list[dict]) -> None:
    wanted = [p for p in (_parent(it) for it in items) if p is not None]
    if not wanted:
        return
    store = builds.system_store()
    for i, it in enumerate(items):
        p = _parent(it)
        try:
            lines_mod.check_parent(p, store)
        except ProfileError as e:                            # name the item and the field, as a refused add does
            problems = [{"item": i, "field": "bambu_parent", "message": e.message}]
            e.field, e.problems = "items", problems
            e.extra.update(field="items", problems=problems)
            raise


def add_spools(sm: Spoolman | InventoryProvider, items: list[dict], rules: dict, dry: bool, *, parents_checked: bool = False) -> AddResult:
    drop_half_characters(items)
    _validate(items)
    if not parents_checked:
        _check_parents(items)                   # before _LOCK: it may wait on the build's live.lock
    result = AddResult(dry=dry)
    try:
        with event_sink.held(), _LOCK:
            placed, vendors, fils, exact = _place_items(sm, items, rules)
            try:
                with event_sink.batch_scope():          # the spool.added events of this request share one batch
                    _write_items(sm, placed, vendors, fils, result, dry, exact)
            except (SpoolmanError, RuntimeError, DatastoreRefused) as e:  # RuntimeError: a written spool did not read
                raise AddFailed(f"spoolman failed part-way: {e}", result) from e    # back; a refusal keeps the spool ids
    except DatastoreRefused as e:   # the held events, written after the block, were refused:
        if result.spool_ids:        # the spools exist; report them so a retry does not add them twice
            raise AddFailed(f"the spools were added but their events were refused: {e}", result) from e
        raise
    return result


def _place_items(sm, items: list[dict], rules: dict) -> tuple[list[dict], dict, dict, dict]:
    """What an add will write, decided before its first write: (the placed items, the vendors, the filaments by name, the
    filament of each item that names one). Refuses what cannot be added."""
    try:
        placed = placement.place([{**it, "_i": i} for i, it in enumerate(items)], _used_locations(sm), rules)
    except placement.NoFreeContainer as e:        # a set named as the location, every container taken
        raise ItemsInvalid(str(e), [{"item": e.index, "field": "location", "message": str(e)}]) from None
    vendors, products, fils = _known_products(sm)
    pinned = _pinned_products(placed, products)
    exact = {**pinned, **_duplicate_products(sm, placed, products)}
    for it in placed:
        _default_weights(it, exact.get(it["_i"]), fils, vendors)
    # re-check gross against the tare that will really be used (an existing filament's, else the item's)
    tares = {k: f.get("spool_weight") for k, f in fils.items()}
    for it in placed:
        key = (it["vendor"].lower(), it["name"].lower())
        tares.setdefault(key, it["tare"])
        product = exact.get(it["_i"])
        tare = (product.get("spool_weight") if product else tares[key]) or it["tare"]
        if it.get("gross") is not None and it["gross"] <= tare:
            msg = (f"{it['vendor']} {it['name']}: gross {it['gross']} g is not above the spool "
                   f"weight {tare} g used for this filament")
            raise ItemsInvalid(msg, [{"item": it.get("_i"), "field": "gross", "message": msg}])
    return placed, vendors, fils, exact


def _known_products(sm) -> tuple[dict, list[dict], dict]:
    """(vendors by name, every filament, filaments by vendor and name) of the inventory now."""
    vendors = {str(v["name"]).lower(): v for v in inventory_provider(sm).list_vendors()}
    products = inventory_provider(sm).list_filaments()
    return vendors, products, {(str((f.get("vendor") or {}).get("name", "")).lower(), str(f["name"]).lower()): f for f in products}


def _default_weights(it: dict, product: dict | None, fils: dict, vendors: dict) -> None:
    """An item left without `tare` or `density` (the add card calls both optional) takes them, in place: the tare of
    the filament it joins, else its vendor's empty-spool weight, else DEFAULT_TARE; the density the label reader
    uses for the material (PLA's for one it does not know)."""
    if it.get("tare") is None:
        own = product or fils.get((it["vendor"].lower(), it["name"].lower())) or {}
        found = own.get("spool_weight")
        if not _is_num(found) or found <= 0:
            found = (vendors.get(it["vendor"].lower()) or {}).get("empty_spool_weight")
        it["tare"] = found if _is_num(found) and found > 0 else DEFAULT_TARE
    if it.get("density") is None:
        from ..local_reader import DENSITY      # the usual density of each material, shared with the label reader
        it["density"] = DENSITY.get(it["material"].upper().split()[0], 1.24)


def _pinned_products(placed, products) -> dict:
    """An item that names an existing filament (`existing_filament_id`, as the picker and a read give it) joins that
    filament, and takes its vendor and name, whatever the item's own text says. A number that names no filament (or
    one without a vendor) is left out: the item joins by name, or makes a new filament, as it always did."""
    by_id = {f["id"]: f for f in products if type(f.get("id")) is int}
    matched = {}
    for item in placed:
        product = by_id.get(item.get("existing_filament_id")) if "duplicate_product" not in item else None
        vendor = ((product or {}).get("vendor") or {}).get("name")
        if product is None or not vendor or not product.get("name"):
            continue
        item["vendor"], item["name"] = vendor, product["name"]
        matched[item["_i"]] = product
    return matched


def _duplicate_products(sm, placed, products) -> dict:
    """Resolve only a duplicate draft's pinned SKU, before the first mutation."""
    from ..inventory_identity import client_authority

    matched = {}
    for item in placed:
        if "duplicate_product" not in item:
            continue
        ref = item["duplicate_product"]
        authority = client_authority(sm)
        product = next((f for f in products if isinstance(ref, dict) and f.get("id") == ref.get("id")), None)
        if (not authority or not isinstance(ref, dict) or ref.get("authority") != authority
                or type(ref.get("id")) is not int or product is None):
            message = "The source inventory or filament changed. Create a new duplicate draft."
            raise ItemsInvalid(message, [{"item": item["_i"], "field": "name", "message": message}])
        if (str((product.get("vendor") or {}).get("name", "")).lower(), str(product.get("name", "")).lower()) == (
                item["vendor"].lower(), item["name"].lower()):
            matched[item["_i"]] = product
    return matched


def _write_items(sm, placed, vendors, fils, result, dry, exact, once=None) -> None:
    """Write the placed items. `once` (`save_replay.Stock`): make each spool under its save's mark and keep its event."""
    made: set[tuple[str, str]] = set()      # filaments this add creates: "new" for every item that uses them
    new_vendors: set[str] = set()
    for it in placed:
        index = it.pop("_i", None)
        it.pop("duplicate_product", None)  # A draft reference does not enter intake history.
        vn = it["vendor"]
        earlier, begun = once.filament(it) if once else (None, False)       # decided before; `begun`: before a stop
        v = vendors.get(vn.lower()) or (earlier or {}).get("vendor")
        if v is None:
            new_vendors.add(vn.lower())
            v = ({"id": None, "name": vn} if dry
                 else inventory_provider(sm).create_vendor({"name": vn, "empty_spool_weight": it["tare"]}))
            vendors[vn.lower()] = v
            result.lines.append(f"new vendor {vn}")
        key = (vn.lower(), it["name"].lower())
        f = earlier or exact.get(index) or fils.get(key)
        if f is None:
            f = _new_filament(sm, it, v, dry)
            fils[key] = f
            made.add(key)
            state = "new filament"
        else:
            state = "existing filament"
            if index not in exact and not begun:
                _join_line(sm, f, it, result, dry)
        if once:
            once.use(f)
        tare = f.get("spool_weight") or it["tare"]
        remaining = round(it["gross"] - tare, 1) if it.get("gross") is not None else it["net"]
        opened = it.get("sealed") is False
        comment = " | ".join(x for x in (SEALED_COMMENT if not opened else "", it.get("spool_note")) if x)
        ids: list[int | None] = []
        mine: list[dict] = []  # the spools made for this line, as the inventory answered
        for _ in range(it["count"]):
            body = {"filament_id": f["id"], "initial_weight": it["net"], "spool_weight": tare,
                    "remaining_weight": remaining, "location": it["location"], "comment": comment}
            if it.get("lot"):
                body["lot_nr"] = it["lot"]
            if dry:
                ids.append(None)
                continue
            result.waiting = True
            stored = once.create(body) if once else inventory_provider(sm).create_spool(body)
            if not isinstance(stored, dict) or stored.get("id") is None:
                raise InventoryError("the inventory's answer does not name the new spool", status=200, unsure=True)
            sid = stored["id"]
            result.spool_ids.append(sid)
            result.waiting = False
            if not ids:
                result.added.append(it)
            if once is None:
                added = _read_back(sm, sid)
                event_sink.emit_spool("spool.added", added, sid, after_location=it["location"], after_grams=remaining)
            ids.append(sid)
            mine.append(stored)
        if not dry and any(ids):
            result.saved.append({"values": dict(it), "spool_ids": [i for i in ids if i is not None],
                                 "filament_id": f.get("id"), "registered": spool_reuse.registered_of(mine)})
        _item_result(result, index, it, f, key in made, vn.lower() in new_vendors, [i for i in ids if i is not None])
        # a sentence a person reads (the app shows these lines as the result of Add), not a log line
        n = it["count"]
        gross_note = f" (weighed {it['gross']} g, the spool itself {tare} g)" if it.get("gross") is not None else ""
        which = f"{state} F{f['id']}" if f.get("id") is not None and state == "existing filament" else state
        if dry:
            id_note = ""
        elif len(ids) == 1:
            id_note = f", spool id {ids[0]},"
        else:
            id_note = f", spool ids {', '.join(str(i) for i in ids)},"
        why = PLACED_BY.get(it.get("placed_by") or "", "").format(material=it.get("material") or "this material")
        where = f"{it['location']} ({why}, since no location was given)" if why else it["location"]
        result.lines.append(
            f"{'Would add' if dry else 'Added'} {n} spool{'' if n == 1 else 's'} of {vn} {it['name']} ({which}){id_note} "
            f"at {where}{', opened' if opened else ''}, {remaining} g{' each' if n > 1 else ''}{gross_note}")


def _item_result(result: AddResult, index: int | None, it: dict, f: dict, new_filament: bool, new_vendor: bool,
                 spool_ids: list[int]) -> None:
    """Add what one placed item does to `result.items` (an item the placement split over boxes is one entry with
    several `placements`). In a preview `spool_ids` is empty; the counts and places are what an add would do."""
    where = {"location": it["location"], "spools": it["count"], "placed_by": it.get("placed_by")}
    if result.items and result.items[-1]["index"] == index:
        r = result.items[-1]
        r["spools"] += it["count"]
        r["spool_ids"].extend(spool_ids)
        r["placements"].append(where)
        return
    tare = f.get("spool_weight") or it["tare"]
    result.items.append({
        "index": index, "vendor": it["vendor"], "name": it["name"],
        "filament": "new" if new_filament else "existing", "filament_id": f.get("id"), "new_vendor": new_vendor,
        "spools": it["count"], "spool_ids": spool_ids, "location": it["location"], "placements": [where],
        "opened": it.get("sealed") is False,
        "remaining_g": round(it["gross"] - tare, 1) if it.get("gross") is not None else it["net"],
        "problems": []})


def link_tag(sm: Spoolman | InventoryProvider, spool_id: int, uid: str, force: bool, dry: bool, keep_sealed: bool = False,
             _events: bool = True, _save: str | None = None) -> LinkResult:
    """Link the tag to the spool. Linking opens a spool (first_used set, the sealed note dropped) unless
    `keep_sealed` (the intake station's sealed spool with its tag already on the bag). A spool that was sealed and is
    opened by it is reported as spool.opened (`_events` False: the caller, open_spool, reports its own). A tag that an
    unfinished save has reserved is linked by that save only (`_save`: its key)."""
    uid = tags.normalize_uid(uid)
    with event_sink.capture() as cap:
        with event_sink.held(), _LOCK:
            target = inventory_provider(sm).get_spool(spool_id)
            if tags.holds(target, uid):
                return LinkResult(spool_id, uid, noop=True, dry=dry)
            others = [s for s in _all_spools(sm) if tags.holds(s, uid) and s["id"] != spool_id]
            if others and not force:
                raise TagConflict(others[0], f"tag {uid} is already linked to {describe(others[0])}")
            if tags.stored(target) and not force:
                raise TagConflict(None, f"{describe(target)} already has tag {tags.stored(target)}; "
                                        f"tapped {uid} (force replaces it)", reason="spool_has_other_tag")
            if not dry and save_records.holder(sm, uid) not in (None, _save):
                raise TagReserved(uid)
            patch: dict = {}
            if not keep_sealed:
                if not target.get("first_used"):
                    patch["first_used"] = _now()
                comment = (target.get("comment") or "").replace(SEALED_COMMENT, "").strip(" |;.")
                if comment != (target.get("comment") or ""):
                    patch["comment"] = comment
            result = LinkResult(spool_id, uid, dry=dry, cleared=[s["id"] for s in others], patch=patch)
            if dry:
                return result
            for s in others:
                inventory_provider(sm).update_spool(s['id'], {"extra": {**(s.get("extra") or {}), "nfc_id": json.dumps("")}})
            inventory_provider(sm).update_spool(spool_id,
                     {**patch, "extra": {**(target.get("extra") or {}), "nfc_id": json.dumps(uid)}})
            if not tags.holds(inventory_provider(sm).get_spool(spool_id), uid):
                raise RuntimeError("tag did not land")
            if _events and patch:                        # sealed before, opened now
                with event_sink.batch_scope():
                    event_sink.emit_spool("spool.opened", target, spool_id, before_location=target.get("location"),
                                          after_location=target.get("location"),
                                          before_grams=target.get("remaining_weight"),
                                          after_grams=target.get("remaining_weight"),
                                          before_tag=tags.stored(target) or "",
                                          after_tag=uid,
                                          before_first_used=target.get("first_used") or "",
                                          before_comment=target.get("comment") or "",
                                          took_tag_from=",".join(str(i) for i in result.cleared))
    if cap:
        result.event_id = cap[-1]["id"]
        result.event = cap[-1]
    return result


def check_tag(sm, uid: str, *, tag_check=None, save: str | None = None) -> None:
    """Refuse a tag for a new spool before anything is written. The caller holds `_LOCK`. `tag_check`: the reader's own
    check, which raises when the tag is no longer there. `save`: the save that may have reserved it."""
    if tag_check is not None:
        tag_check()
    other = by_tag(sm, uid)
    if other is not None:  # refuse before writing, so a retry cannot duplicate the spool
        raise TagConflict(other, f"tag {uid} is already linked to {describe(other)}")
    if save_records.holder(sm, uid) not in (None, save):
        raise TagReserved(uid)


def add_and_link(sm: Spoolman | InventoryProvider, items: list[dict], rules: dict, dry: bool, uid: str | None,
                 keep_sealed: bool = False, tag_check=None) -> AddResult:
    """Add the spools (and link the tag of a single opened one; with `keep_sealed`, of a single sealed one too,
    which the link leaves sealed: the intake station's spool with its tag on the bag). The Bambu parents are checked before _LOCK is
    taken and the lines recorded after it is released: both may wait for a build (live.lock, the lines lock), and
    a spool load needs _LOCK meanwhile (final review I6). `tag_check`: see `check_tag`; a preview does not call it, and only
    says what stands against the tag."""
    if uid is not None:
        uid = tags.normalize_uid(uid)  # refuse before anything is written
    single_opened = (isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict)
                     and items[0].get("count") == 1 and (items[0].get("sealed") is False or keep_sealed))
    drop_half_characters(items)
    _validate(items)
    _check_parents(items)
    record: list[dict] = []
    try:
        with event_sink.held(), _LOCK:
            against = None
            if uid is not None and single_opened:
                try:
                    check_tag(sm, uid, tag_check=None if dry else tag_check)
                except TagConflict as e:
                    if not dry:
                        raise
                    against = str(e)
            try:
                result = add_spools(sm, items, rules, dry, parents_checked=True)
            except AddFailed as e:  # Spoolman failed part-way: the items that got a spool still join their lines
                if not dry:
                    record = e.partial.added
                raise
            if uid is None:
                if not dry:
                    record = result.added
                return result
            if not single_opened:
                result.lines.append("tag not linked: it can only be linked when exactly one opened spool is added")
            elif dry:
                result.lines.append(f"would link tag {uid}" if against is None else f"tag not linked: {against}")
                result.tag_refused = against or ""
            else:
                try:
                    _pkg_fn("link_tag", link_tag)(sm, result.spool_ids[0], uid, force=False, dry=False, keep_sealed=keep_sealed)
                except (SpoolmanError, RuntimeError, DatastoreRefused) as e:  # the spool exists; so a retry doesn't
                    record = result.added                  # duplicate it, and it joins its line all the same
                    raise AddFailed(f"spool {result.spool_ids[0]} was added but linking tag {uid} failed: {e}",
                                    result) from e
                result.lines.append(f"linked tag {uid} to spool {result.spool_ids[0]}")
            if not dry:
                record = result.added
        return result
    finally:
        if record:                              # after _LOCK is released
            _record_lines(record)


def _cap_remaining(spool: dict, patch: dict) -> None:
    """Spoolman holds no more than a full spool: a preview shows the weight it will keep."""
    full = spool.get("initial_weight") or (spool.get("filament") or {}).get("weight")
    if "remaining_weight" in patch and isinstance(full, (int, float)) and full > 0:
        patch["remaining_weight"] = min(patch["remaining_weight"], full)


def open_spool(sm: Spoolman | InventoryProvider, spool_id: int, uid: str, rules: dict, *, gross: float | None = None,
               location: str | None = None, force: bool = False, dry: bool,
               humidity: float | None = None, remaining: float | None = None, tag_check=None) -> dict:
    """Link the tag and mark the spool opened: first_used, SEALED comment dropped, moved out of sealed stock.
    `gross` (scale weight with the spool) or `remaining` (filament grams) sets the weight; `humidity` (the box
    hygrometer, %) is kept as `extra.box_humidity` with `extra.humidity_checked` = now (UTC), as ops did. `tag_check`: called
    under the lock before anything is written; it raises when the tag is no longer on the reader."""
    uid = tags.normalize_uid(uid)
    if gross is not None and remaining is not None:
        raise ValueError("give only one of gross or remaining")
    if remaining is not None and (not _is_num(remaining) or remaining < 0):
        raise ValueError("remaining must be a number of grams, not negative")
    if gross is not None and not _is_num(gross):
        raise ValueError("gross must be a number of grams")
    if humidity is not None and (not _is_num(humidity) or not 0 <= humidity <= 100):
        raise ValueError("humidity must be a percentage (0-100)")
    with event_sink.capture() as cap:
        with event_sink.held(), _LOCK:
            if tag_check is not None and not dry:
                tag_check()
            spool = inventory_provider(sm).get_spool(spool_id)
            if spool.get("archived"):
                raise ValueError(f"spool {spool_id} is marked empty (archived): it cannot be opened")
            patch: dict = {}
            if gross is not None:
                tare = spool.get("spool_weight") or (spool.get("filament") or {}).get("spool_weight") or 0
                if gross < tare:
                    raise ValueError(f"gross {gross} g is below the spool tare {tare} g - check the weight")
                patch["remaining_weight"] = round(gross - tare, 1)
            elif remaining is not None:
                patch["remaining_weight"] = remaining
            _cap_remaining(spool, patch)
            link = _pkg_fn("link_tag", link_tag)(sm, spool_id, uid, force=force, dry=dry, _events=False)   # raises TagConflict first
            if location is None and spool.get("location") in (None, "", placement.sealed_name(rules)):
                used = Counter(s["location"] for s in inventory_provider(sm).list_spools() if s.get("location") and s["id"] != spool_id)
                material = (spool.get("filament") or {}).get("material") or ""
                location = placement.place([{"material": material, "sealed": False, "count": 1}], used, rules)[0][
                    "location"]
            if location is not None:                      # a containers location's name = its lowest free container
                used = Counter(s["location"] for s in inventory_provider(sm).list_spools() if s.get("location") and s["id"] != spool_id)
                location = placement.resolve(placement.as_storage(rules), location, used)
            if location is not None and location != spool.get("location"):
                patch["location"] = location
            moist = {} if humidity is None else {"box_humidity": json.dumps(humidity),
                                                 "humidity_checked": json.dumps(_now())}
            if dry:
                return {**spool, **link.patch, **patch,
                        "extra": {**(spool.get("extra") or {}), "nfc_id": json.dumps(uid), **moist}}
            fresh = inventory_provider(sm).get_spool(spool_id)
            if not fresh.get("first_used"):
                patch["first_used"] = _now()
            comment = (fresh.get("comment") or "").replace(SEALED_COMMENT, "").strip(" |;.")
            if comment != (fresh.get("comment") or ""):
                patch["comment"] = comment
            if moist:  # on top of the fresh extra, which now holds the linked tag
                patch["extra"] = {**(fresh.get("extra") or {}), **moist}
            if patch:
                inventory_provider(sm).update_spool(spool_id, patch)
            final = inventory_provider(sm).get_spool(spool_id)
            with event_sink.batch_scope():
                event_sink.emit_spool("spool.opened", final, spool_id, before_location=spool.get("location"),
                                      after_location=final.get("location"), before_grams=spool.get("remaining_weight"),
                                      after_grams=final.get("remaining_weight"),
                                      before_tag=tags.stored(spool) or "", after_tag=uid,
                                      before_first_used=spool.get("first_used") or "",
                                      before_comment=spool.get("comment") or "",
                                      took_tag_from=",".join(str(i) for i in link.cleared))
            if "remaining_weight" in patch:
                event_sink.weight_changed(sm)
    if cap:
        return {**final, "event_id": cap[-1]["id"], "event": cap[-1]}
    return final


def update_spool(sm: Spoolman | InventoryProvider, spool_id: int, *, gross: float | None = None, remaining: float | None = None,
                 location: str | None = None, empty: bool = False, dry: bool,
                 locations: list[str] | None = None, rules=None, home: str | None = None) -> dict:
    """Set a spool's weight (`gross` with the spool, or `remaining` filament), move it, or mark it empty. `home`
    changes the remembered place of a checked-out spool (NotCheckedOut when it is not; a place that is not one of
    the storage locations is refused, `field` "home"). With
    `locations` (the web app's list), a location outside it is refused; the app's route passes none and takes any.
    With `rules` (the storage list), the name of an Individual containers location means its lowest free container."""
    if location is None and home is None:
        guard = _spool_lock(spool_id)                       # a weight or archive edit takes no place from anyone
    else:
        guard = _placing_guard(spool_id)                    # a move reads the places in use: no add or move meanwhile
    with guard:
        return _update_spool_locked(
            sm, spool_id, gross=gross, remaining=remaining, location=location,
            empty=empty, dry=dry, locations=locations, rules=rules, home=home,
        )


@contextlib.contextmanager
def _placing_guard(spool_id):
    """`_LOCK` (the one adds and loads place under), then the spool's own lock, as `return_spool` takes them."""
    with event_sink.held(), _LOCK, _spool_lock(spool_id):
        yield


def _update_spool_locked(sm: Spoolman | InventoryProvider, spool_id: int, *, gross: float | None = None, remaining: float | None = None,
                         location: str | None = None, empty: bool = False, dry: bool,
                         locations: list[str] | None = None, rules=None, home: str | None = None) -> dict:
    spool = inventory_provider(sm).get_spool(spool_id)
    if sum(x is not None for x in (gross, remaining)) + bool(empty) > 1:
        raise SpoolEditError("give only one of gross, remaining or empty", "empty" if empty else "remaining")
    for key, value in (("gross", gross), ("remaining", remaining)):
        if value is not None and not _is_num(value):
            raise SpoolEditError(f"{key} must be a number of grams", key)
    patch: dict = {}
    if gross is not None:
        tare = spool.get("spool_weight") or (spool.get("filament") or {}).get("spool_weight") or 0
        if gross < tare:
            raise SpoolEditError(f"gross {gross} g is below the spool tare {tare} g - check the weight", "gross")
        patch["remaining_weight"] = round(gross - tare, 1)
    elif remaining is not None:
        if remaining < 0:
            raise SpoolEditError("remaining cannot be negative", "remaining")
        patch["remaining_weight"] = remaining
    _cap_remaining(spool, patch)
    if empty:
        patch.update(remaining_weight=0, archived=True)
    if location is not None:
        if locations is not None and location not in locations:
            raise SpoolEditError(f"{location!r} is not one of the Hub's storage locations", "location")
        if rules is not None:
            used = Counter(x["location"] for x in inventory_provider(sm).list_spools() if x.get("location") and x["id"] != spool_id)
            try:
                location = placement.resolve(placement.as_storage(rules), location, used)
            except placement.NoFreeContainer as e:
                raise SpoolEditError(str(e), "location") from None
        patch["location"] = location
    if home is not None:
        _cur_home, since = prev_entry(spool)
        if not checked_out(spool):
            raise NotCheckedOut()
        if not isinstance(home, str) or not home.strip():
            raise SpoolEditError("home must be one of the Hub's storage locations", "home")
        st = placement.as_storage(rules) if rules is not None else storage.current()
        if home not in (locations if locations is not None else st.choosable()):
            raise SpoolEditError(f"{home!r} is not one of the Hub's storage locations", "home")
        used = Counter(x["location"] for x in inventory_provider(sm).list_spools() if x.get("location") and x["id"] != spool_id)
        try:
            home = placement.resolve(st, home, used)
        except placement.NoFreeContainer as e:
            raise SpoolEditError(str(e), "home") from None
        patch["extra"] = {**(spool.get("extra") or {}), **prev_extra(home, since)}
    if "location" in patch and patch["location"] != spool.get("location") and checked_out(spool):
        if view_context().slot_of(patch["location"]) is None:
            patch["extra"] = {**(spool.get("extra") or {}), **prev_extra("")}
    if not patch:
        return spool
    if dry:
        return {**spool, **patch}
    result = inventory_provider(sm).update_spool(spool_id, patch)
    _report_update(sm, spool, result, patch, empty)
    return result


def _report_update(sm: Spoolman | InventoryProvider, before: dict, after: dict, patch: dict, empty: bool) -> None:
    """The events of an edit: spool.emptied, or spool.weighed when the weight changed, and spool.moved when the
    location did; then the running-low check right after a weight change."""
    sid = before.get("id")
    grams = {"before_grams": before.get("remaining_weight"), "after_grams": patch.get("remaining_weight")}
    with event_sink.batch_scope():
        if empty:
            event_sink.emit_spool("spool.emptied", before, sid,
                                  before_archived=str(bool(before.get("archived", False))).lower(), **grams)
        elif "remaining_weight" in patch:
            event_sink.emit_spool("spool.weighed", before, sid, **grams)
        if "location" in patch and patch["location"] != before.get("location"):
            if checked_out(before) and view_context().slot_of(patch["location"]) is None:
                before_home, before_since = prev_entry(before)
                slot = (view_context().slot_of(before.get("location")) or {}).get("slot")
                event_sink.emit_spool("spool.returned", before, sid, before_location=before.get("location"),
                                      after_location=patch["location"] or None, before_slot=slot,
                                      after_grams=patch.get("remaining_weight"),
                                      before_since=before_since, before_home=before_home)
            else:
                event_sink.emit_spool("spool.moved", before, sid, before_location=before.get("location"),
                                      after_location=patch["location"])
    if "remaining_weight" in patch:
        event_sink.weight_changed(sm)


def auto_place(sm: Spoolman | InventoryProvider, spool: dict, rules) -> tuple[str, str]:
    """(location, why) the placement rule gives `spool` as an add without a location does: a sealed spool goes
    where sealed spools go, an opened one to the first place for its material with room (`PLACED_BY` words)."""
    if rules is None:
        raise SpoolEditError("there is no storage rule to place it by", "location")
    f = spool.get("filament") or {}
    used = Counter(x["location"] for x in inventory_provider(sm).list_spools() if x.get("location") and x["id"] != spool.get("id"))
    item = {"material": f.get("material") or "", "sealed": state_of(spool) == "sealed"}
    try:
        (got,) = placement.place([item], used, rules)
    except placement.NoFreeContainer as e:
        raise SpoolEditError(str(e), "location") from None
    return got["location"], got["placed_by"]


def send_back(sm: Spoolman | InventoryProvider, spool: dict, *, rules=None, dry: bool = False) -> str:
    """The one way a spool goes back (Unload, Clear, a replacing load and Return): its location becomes its home
    (`prev_location`); with no home recorded (a spool loaded from no place) it is placed as `auto_location` places it (`rules`, else the storage list
    in force; an opened spool is not sealed stock); `prev_location` (and `prev_since`) is emptied. Where the rules place
    it nowhere (no rule, no free container) it does not fail: the location is emptied and "" is returned (the return
    ends with "Returned." and no place). Returns the new location; `dry` writes nothing. The caller holds `_LOCK` and
    reports the event."""
    home, _since = prev_entry(spool)
    dest = home
    if not dest:
        try:
            dest = _pkg_fn("auto_place", auto_place)(sm, spool, rules if rules is not None else storage.current())[0]
        except SpoolEditError:
            dest = ""
    if not dry:
        inventory_provider(sm).update_spool(spool['id'], {"location": dest,
                                          "extra": {**(spool.get("extra") or {}), **prev_extra("")}})
    return dest


def return_spool(sm: Spoolman | InventoryProvider, spool_id: int, *, grams: float | None = None, rules=None, dry: bool = False,
                 gross: float | None = None) -> dict:
    """Send a checked-out spool back that was taken out of the printer by hand: `send_back`, so its location (the Hub's
    record of the slot) becomes its home; the printer itself is not told here (a Klipper printer is, by
    `LoadsMixin.return_spool`). NotCheckedOut for a spool that is not checked out (a spool with no home is). `grams` (the weight just taken at
    the Weigh Station) is only recorded as `after_grams`. `gross` (that weighing, scale weight with the spool) is saved here, under
    the same lock and after the checked-out check, so its spool.weighed comes before spool.returned (the return's Undo
    stays possible) and a spool that is no longer checked out gets nothing written. Reports spool.returned
    (`before_location`, `after_location` (left out when the rules place it nowhere), `before_slot`, `after_grams`,
    `before_since`, `before_home`). Answers `spool` (Spoolman's, after), `view`,
    `before`, `dry`, `event_id` and `event`."""
    with event_sink.capture() as cap:
        with event_sink.held(), _LOCK:
            before = inventory_provider(sm).get_spool(spool_id)
            if not checked_out(before):
                raise NotCheckedOut()
            if gross is not None and not dry:
                update_spool(sm, spool_id, gross=gross, dry=False)
            dest = send_back(sm, before, rules=rules, dry=dry)
            if dry:
                final = {**before, "location": dest,
                         "extra": {**(before.get("extra") or {}), **prev_extra("")}}
            else:
                final = inventory_provider(sm).get_spool(spool_id)
                slot = (view_context().slot_of(before.get("location")) or {}).get("slot")
                with event_sink.batch_scope():
                    event_sink.emit_spool("spool.returned", before, spool_id, before_location=before.get("location"),
                                          after_location=dest or None, before_slot=slot, after_grams=grams,
                                          before_since=prev_entry(before)[1], before_home=prev_entry(before)[0])
    out = {"spool": final, "view": spool_view(final), "before": spool_view(before), "dry": dry}
    if cap:
        out["event_id"] = cap[-1]["id"]
        out["event"] = cap[-1]
    return out


def edit_spool(sm: Spoolman | InventoryProvider, spool_id: int, *, auto_location: bool = False, **kw) -> dict:
    """`update_spool`, answered with what the phones show: `spool` (Spoolman's spool after the change, or as it would be
    after it when `dry`), `view` (the same in spool_view's shape), `before` (spool_view of it as it was) and `dry`.
    `auto_location` true with no `location` places the spool by the storage rule (`rules`), and the answer says
    `placed_by` and `placed_text` as an add without a location does; a given location wins, false is ignored."""
    placing = auto_location is True and kw.get("location") is None
    with _LOCK if placing else contextlib.nullcontext():     # the place is chosen and written under one lock
        return _edit_spool(sm, spool_id, placing, **kw)


def _edit_spool(sm: Spoolman | InventoryProvider, spool_id: int, placing: bool, **kw) -> dict:
    before = inventory_provider(sm).get_spool(spool_id)
    placed = None
    if placing:
        loc, why = _pkg_fn("auto_place", auto_place)(sm, before, kw.get("rules"))
        kw["location"] = loc
        placed = {"placed_by": why, "placed_text": PLACED_BY.get(why, why).format(material=(before.get("filament") or {}).get("material") or "")}
    with event_sink.capture() as cap:
        spool = update_spool(sm, spool_id, **kw)
    out = {"spool": spool, "view": spool_view(spool), "before": spool_view(before), "dry": kw["dry"], **(placed or {})}
    if kw.get("home") is not None:
        out["home_text"] = "Home is now {location}.".format(location=spool_view(spool)["home"])    # the result sentence
    if not kw["dry"] and cap:
        out["event_id"] = cap[-1]["id"]
        out["event"] = cap[-1]
    return out


def _renamed(location: str, items: list) -> str | None:
    for r in items:
        if not r.containers and location == r.old:
            return r.new
        if r.containers and location.startswith(r.old) and len(location) - len(r.old) >= 2 and location[len(r.old):].isdigit():
            return r.new + location[len(r.old):]
    return None


def pending_rename() -> dict | None:
    """The recorded plan of an unfinished rename job: {"renames": [[old, new, containers]], "spools":
    [[id, old, new]]}, else None. The plan is written (into storage.xml) before the first spool changes and
    removed when done."""
    return storage.rename_plan()


def _keys(items: list) -> list:
    return [[r.old, r.new, bool(r.containers)] for r in items]


def rename_steps(sm: Spoolman | InventoryProvider, items: list) -> int:
    """How many steps `rename_locations` will report: 0 for up to RENAME_BATCH spools, else one per batch (an
    unfinished job: its spools still to move)."""
    plan = pending_rename()
    if plan is not None:
        here = {sp["id"]: sp.get("location") for sp in inventory_provider(sm).list_spools()}
        n = sum(1 for sid, old, _ in plan["spools"] if here.get(sid) == old)
    else:
        n = sum(1 for sp in inventory_provider(sm).list_spools() if _renamed(sp.get("location") or "", items) is not None)
    return 0 if n <= RENAME_BATCH else math.ceil(n / RENAME_BATCH)


def _rename_rows(sm, plan: dict | None = None) -> dict:
    """Keep observation metadata until the complete plan has been checked. With a bound `plan`, its spools that
    the list leaves out (marked empty) are read one by one; only those the inventory no longer has stay out."""
    try:
        rows = inventory_provider(sm).list_spools()
    except (ValueError, TypeError, OSError) as exc:
        raise storage.InventoryChanged() from exc
    found = {}
    for row in rows:
        sid = row.get("id") if isinstance(row, dict) else None
        if type(sid) is not int or sid in found:
            raise storage.InventoryChanged()
        found[sid] = row
    if plan is not None and plan.keys() & {"authority", "registered"}:
        for sid, _, _ in plan["spools"]:
            if sid in found:
                continue
            try:
                row = unlisted_spool(inventory_provider(sm).get_spool, sid)
            except (ValueError, TypeError, OSError) as exc:
                raise storage.InventoryChanged() from exc
            if row is not None:
                found[sid] = row
    return found


def _move_identity(sm, rows: dict, ids: list[int], bound: bool = False) -> dict:
    """Only a transport or an observed spool can attest a generation."""
    from ..inventory_identity import ObservedSpool, client_authority

    if not ids and not bound:
        return {}
    selected = isinstance(getattr(sm, "inventory_backend_key", None), str)
    paired = "paired_inventory_authority" in getattr(sm, "__dict__", {})
    if paired and not callable(sm.paired_inventory_authority):
        raise storage.InventoryChanged()
    tagged = any(isinstance(row, ObservedSpool) for row in rows.values())
    evidence = {}
    if selected or paired or tagged:
        try:
            authority = client_authority(sm) if selected or paired else rows[ids[0]].authority
        except (KeyError, IndexError, ValueError, OSError, AttributeError, TypeError) as exc:
            raise storage.InventoryChanged() from exc
        if not authority:
            raise storage.InventoryChanged()
        if selected or tagged:
            for sid in ids:
                row = rows.get(sid)
                if not isinstance(row, ObservedSpool) or getattr(row, "authority", None) != authority:
                    raise storage.InventoryChanged()
        evidence["authority"] = authority
    registered = {sid: rows.get(sid, {}).get("registered") for sid in ids}
    if evidence or any(value is not None for value in registered.values()):
        evidence["registered"] = registered
    return evidence


def _check_move_identity(sm, plan: dict, rows: dict, sid: int | None = None) -> None:
    ids = [sid] if sid is not None else [key for key, _, _ in plan["spools"]]
    bound = sid is None and "authority" in plan
    if bound:
        ids = [key for key in ids if key in rows]    # the inventory, checked below, no longer has the others
    evidence = _move_identity(sm, rows, ids, bound)
    authority = evidence.get("authority")
    if authority != plan.get("authority"):
        if not authority or not plan.get("authority"):
            raise storage.InventoryChanged()
        storage.check_rename_authority(authority)
        raise storage.InventoryMismatch()
    if "registered" in plan:
        for key in ids:
            observed = evidence.get("registered", {}).get(key)
            if observed != plan["registered"][key]:
                storage.check_rename_registration(observed)
                raise storage.InventoryMismatch()


def rename_locations(sm: Spoolman | InventoryProvider, items: list, *, step=None,
                     publication: tuple[storage.Storage, storage.Storage] | None = None) -> dict:
    """Move the spools stored under renamed locations (`storage.renames`) to the new names, under `_LOCK` so no add
    places a spool meanwhile. The plan (which spool goes from which text to which) is worked out ONCE and recorded
    before the first spool changes (in storage.xml, `<rename>`: `storage.rename_pending` tells);
    a job that failed half-way is finished by calling this again with the same items (or none): only the spools
    still at their recorded old text move, so a swap or a chain of renames never moves a spool twice. Another
    rename while one is unfinished raises RenamePending. More than RENAME_BATCH spools: `step(text)` is called
    once per batch (the sentence holds no name). List owners pass the original and final lists as publication,
    so only publishing the new names clears the plan. Returns {"updated": n, "text": "Renamed A to B. 18 spools updated."}."""
    with event_sink.held(), _LOCK:
        if publication is not None:
            before, after = publication
            plan = before.rename_plan
        else:
            plan = pending_rename()
        resuming = plan is not None
        if plan is None:
            if not items:
                if publication is not None:
                    storage.save(after, before=before, expected=before)
                return {"updated": 0, "text": ""}
            rows = _rename_rows(sm)
            positions = {sid: row.get("location") for sid, row in rows.items()}
            plan = {"renames": _keys(items),
                    "spools": [[sid, source, new] for sid, source in positions.items()
                               if (new := _renamed(source or "", items)) is not None]}
            if publication is not None:
                plan.update(_move_identity(sm, rows, [sid for sid, _, _ in plan["spools"]]))
                storage.check_rename_identity(plan)
                storage.record_container_intent(before, after, plan)
                storage.set_rename_plan(plan, expected=before, proposed=after, positions=positions)
            else:
                storage.set_rename_plan(plan)
        elif (publication is None and plan.keys() & {"containers", "authority", "registered"}) or (
                items and _keys(items) != plan["renames"]):
            raise RenamePending()
        return _run_plan(sm, plan, step, publication, resuming)


def _run_plan(sm: Spoolman | InventoryProvider, plan: dict, step, publication, resuming: bool) -> dict:
    rows = _rename_rows(sm, plan)
    here = {sid: row.get("location") for sid, row in rows.items()}
    if resuming or publication is not None:
        _check_move_identity(sm, plan, rows)
    if publication is not None:
        before, after = publication
        expected = storage.copy_of(before)
        expected.rename_plan = plan
        storage.check_resume(expected, after, here)
    todo = [(sid, new) for sid, old, new in plan["spools"] if here.get(sid) == old]
    # a spool at its recorded new text is done; one moved by hand or gone since the plan was made is left alone
    updated = len(todo) + sum(1 for sid, old, new in plan["spools"] if here.get(sid) == new and old != new)
    for start in range(0, len(todo), RENAME_BATCH):
        if step is not None and len(todo) > RENAME_BATCH:
            step(f"Updating spools {start + 1} to {min(start + RENAME_BATCH, len(todo))} of {len(todo)}")
        for sid, new in todo[start:start + RENAME_BATCH]:
            provider = inventory_provider(sm)
            if "registered" in plan:
                try:
                    row = provider.get_spool(sid)
                except (InventoryError, ValueError, TypeError, OSError) as exc:
                    if isinstance(exc, InventoryError) and exc.status != 404:
                        raise
                    raise storage.InventoryChanged() from exc
                if (not isinstance(row, dict) or type(row.get("id")) is not int or
                        row["id"] != sid or row.get("location") != here[sid]):
                    raise storage.InventoryChanged()
                _check_move_identity(sm, plan, {sid: row}, sid)
            provider.update_spool(sid, {"location": new})
    items = [storage.Rename(o, n, c) for o, n, c in plan["renames"]]
    if publication is None:
        storage.set_rename_plan(None, finishing=plan)
    else:
        rows = _rename_rows(sm, plan)
        _check_move_identity(sm, plan, rows)
        current = {sid: row.get("location") for sid, row in rows.items()}
        storage.save(after, before=before, expected=expected, finish_rename=True, positions=current)
    for r in items:                          # one event per rename, not one spool.moved per spool
        n = sum(1 for _sid, old, new in plan["spools"] if _renamed(old or "", [r]) == new)
        event_sink.emit("location.renamed", {"type": "location", "id": r.new, "name": r.new},
                        {"from": r.old, "to": r.new, "spools": n})
    return {"updated": updated, "text": storage.rename_text(items, updated)}
