"""Inventory-owned, deterministic spool recommendations and reviewed product equivalents."""
from __future__ import annotations

from datetime import date
import json
import math
import re

from .. import moved_store, config, datastore_mode, demo, locks, pairing, safe_fs
from ..profiles.values import _nozzle_range
from .queries import state_of


def _path():
    return demo.where(config.paths().state / "inventory-equivalence.json", "inventory-equivalence.json")


_LOCK = locks.ProcessLock(lambda: _path().with_suffix(".lock"))  # Serialize reviewed policy revisions.


def _records():
    return moved_store.forms().Records("ops.equivalence_policy", ("authority",), json_columns=("document",))


def policy(authority):
    if moved_store.in_database("M13"):
        with moved_store.reading() as tx:
            row = _records().get(tx, authority)
        doc = row["document"] if row else {"version": 1, "revision": 0, "groups": {}}
        return ({authority: doc} if row else {}), doc
    path = _path()
    datastore_mode.guard_store("M13", path, backend="file")
    try:
        obj = json.loads(safe_fs.read_bytes(path))
    except FileNotFoundError:
        obj = {}
    return obj, obj.get(authority, {"version": 1, "revision": 0, "groups": {}})


def amount(value, low=0, high=1e9):
    return type(value) in (int, float) and low <= value <= high and math.isfinite(value)


def _material(filament):
    return str(filament.get("material") or "").strip().upper()


def _product_key(filament):
    """Bind approval to this product's matching facts so changes require a fresh review."""
    return [filament.get("id"), _material(filament), filament.get("name"), (filament.get("vendor") or {}).get("name"),
            filament.get("color_hex"), _nozzle_range(filament) and list(_nozzle_range(filament))]


def revise(authority, products, body):
    """Review or remove a named equivalence group, with optimistic concurrency across editors."""
    name, ids = body.get("name"), body.get("ids")
    if not isinstance(name, str) or not name.strip() or not name.isprintable() or len(name) > 80:
        raise ValueError("Enter a group name.")
    name = name.strip()
    database = moved_store.in_database("M13")
    path = _path()
    if not database:
        datastore_mode.guard_store("M13", path, backend="file")
        pairing.make_state_dir(path.parent)
    with moved_store.transaction("M13") if database else _LOCK:
        all_groups, current = policy(authority)
        if type(body.get("revision")) is not int or current["revision"] != body["revision"]:
            raise ValueError("Group revision changed. Reload the review.")
        if body.get("remove") is True:
            current["groups"].pop(name, None)
        else:
            if (not isinstance(ids, list) or not 2 <= len(ids) <= 64 or
                    any(type(i) is not int or i not in products for i in ids) or len(set(ids)) != len(ids)):
                raise ValueError("Choose two or more distinct products.")
            materials = {_material(products[i]) for i in ids}
            if len(materials) != 1 or "" in materials:
                raise ValueError("Products must share their recorded material and variant.")
            hardened = body.get("hardened")
            delta, minimum = body.get("color_delta"), body.get("nozzle_min_mm")
            if type(hardened) is not bool or not amount(delta, 0, 255) or not amount(minimum, 0.1, 4):
                raise ValueError("Confirm the nozzle requirements and RGB tolerance.")
            if name not in current["groups"] and len(current["groups"]) >= 128:
                raise ValueError("Too many equivalence groups.")
            current["groups"][name] = {"members": {str(i): _product_key(products[i]) for i in sorted(ids)},
                                       "hardened": hardened, "color_delta": delta, "nozzle_min_mm": minimum}
        current["revision"] += 1
        all_groups[authority] = current
        if database:
            with moved_store.reading() as tx:
                _records().put(tx, {"authority": authority, "revision": current["revision"], "document": current})
        else:
            datastore_mode.guard_store("M13", path, backend="file")
            pairing._write_atomic(path, json.dumps(all_groups).encode(), 0o600, state_owned=True)
        return current


def _color(f):
    value = f.get("color_hex")
    if isinstance(value, str) and re.fullmatch("[0-9a-fA-F]{6}", value):
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))
    return None


def _date(value):
    try:
        return date.fromisoformat(value[:10]).isoformat() if isinstance(value, str) else None
    except ValueError:
        return None


def _compatibility(reference, fil, groups, request):
    exact = reference["id"] == fil["id"]
    temp = request.get("temperature_c")
    nozzle = request.get("nozzle_mm")
    hardened = request.get("hardened")
    material = _material(fil)
    if not material:
        return "unknown_material"
    if re.search(r"(?:CF|GF)(?:$|\d|[- +])", material) and hardened is not True:
        return "hardened_nozzle_required"
    bounds = _nozzle_range(fil)
    if temp is not None or not exact:
        if not bounds or temp is None:
            return "unknown_temperature"
        if not bounds[0] <= temp <= bounds[1]:
            return "temperature_outside_range"
    if exact:
        return "exact"
    if material != _material(reference):
        return "material_mismatch"
    failures = []
    for name, group in sorted(groups.items()):
        members = group["members"]
        if any(members.get(str(f["id"])) != _product_key(f) for f in (reference, fil)):
            continue
        if nozzle is None or hardened is None:
            failures.append("unknown_nozzle")
        elif nozzle < group["nozzle_min_mm"] or group["hardened"] and not hardened:
            failures.append("incompatible_nozzle")
        elif not _color(reference) or not _color(fil):
            failures.append("unknown_color")
        elif max(abs(a-b) for a, b in zip(_color(reference), _color(fil))) > group["color_delta"]:
            failures.append("color_outside_tolerance")
        else:
            return "approved"
    return failures[0] if failures else "unapproved"


def recommend(spools, products, groups, request, *, commitments=None):
    """Evaluate one demand. Commitments, when provided, aggregate OTHER jobs once per spool."""
    target, demand = request.get("filament_id"), request.get("grams")
    if type(target) is not int or target not in products or not amount(demand) or not demand:
        raise ValueError("Choose a current product and positive demand in grams.")
    for k, low, high in (("temperature_c", 1, 500), ("nozzle_mm", 0.1, 4)):
        if request.get(k) is not None and not amount(request[k], low, high):
            raise ValueError("Invalid temperature or nozzle diameter.")
    for k in ("finish_partials", "manual_swap", "hardened"):
        if request.get(k) is not None and type(request[k]) is not bool:
            raise ValueError("Invalid selection preference.")
    finish = request.get("finish_partials", True)
    location = request.get("location") or ""
    if not isinstance(location, str) or len(location) > 200:
        raise ValueError("Invalid preferred location.")
    eligible, excluded, partials = [], [], []
    members = {int(i) for group in groups.values() if str(target) in group["members"] for i in group["members"]}
    for spool in spools:
        fid, sid = (spool.get("filament") or {}).get("id"), spool.get("id")
        if type(sid) is not int or fid not in products or fid not in members | {target} or spool.get("archived"):
            continue
        state = state_of(spool)
        if state == "empty":
            continue
        match = _compatibility(products[target], products[fid], groups, request)
        mass = spool.get("remaining_weight")
        held = (commitments or {}).get(sid, 0)
        usable = max(0, mass - held) if amount(mass) and amount(held) else None
        place = spool.get("location") or None
        expiry = _date(spool.get("expires") or spool.get("expiry"))
        age = _date(spool.get("first_used") or spool.get("registered"))
        row = {"id": sid, "filament_id": fid, "match": match, "usable_g": usable, "committed_g": held,
               "state": state, "location": place, "preferred_location": bool(location and place == location),
               "expiry": expiry, "age_date": age}
        if match not in ("exact", "approved"):
            reason = match
        elif usable is None:
            reason = "unknown_mass"
        elif usable < demand:
            reason = "insufficient_mass"
        else:
            reason = "sufficient"
        row["reason"] = reason
        (eligible if reason == "sufficient" else excluded).append(row)
        if reason == "insufficient_mass" and usable > 0 and state == "opened":
            partials.append(row)

    def rank(row):
        return (row["match"] != "exact", finish and row["state"] != "opened", row["expiry"] or "9999",
                row["age_date"] or "9999", not row["preferred_location"], row["usable_g"] if finish else 0, row["id"])

    eligible.sort(key=rank)
    swap = []
    if request.get("manual_swap") and not eligible:
        total = 0
        for row in sorted(partials, key=rank):
            swap.append(row)
            total += row["usable_g"]
            if total >= demand:
                break
        if total < demand:
            swap = []
    return {"eligible": eligible, "excluded": sorted(excluded, key=lambda r: r["id"]),
            "manual_swap": swap, "combined_g": sum(r["usable_g"] for r in swap),
            "finish_partials": finish, "demand_g": demand,
            "basis": "physical_stock" if commitments is None else "net_other_commitments"}

def coverage(spools, products, groups, request, *, commitments=None, loaded=None):
    """Calculate physical copy coverage for explicit tool demands without spending the same spool twice."""
    from ..inventory_database import _grams_per_mm
    from ..bridge.loading import _is_slot_location
    requirements = request.get("tools")
    margin = request.get("margin_pct", 0)
    if not isinstance(requirements, list) or not 1 <= len(requirements) <= 32 or not amount(margin, 0, 100):
        raise ValueError("Choose 1–32 tools and a margin from 0 to 100 percent.")
    rows, assigned = [], {}
    for index, req in enumerate(requirements):
        if not isinstance(req, dict) or type(req.get("filament_id")) is not int or req["filament_id"] not in products:
            raise ValueError("Choose a current product for each tool.")
        problems = []
        grams, length = req.get("part_g"), req.get("part_mm")
        if (grams is None) == (length is None) or not amount(grams if length is None else length) or not (grams or length):
            raise ValueError("Enter one positive part demand in grams or millimetres.")
        if length is not None:
            factor = _grams_per_mm(products[req["filament_id"]])
            grams = length * factor if factor else None
            if grams is None:
                problems.append("unknown_geometry")
        for key in ("purge_per_copy_g", "support_per_copy_g", "fixed_purge_g"):
            if req.get(key) is not None and not amount(req[key]):
                raise ValueError("Purge and support must be nonnegative grams.")
        if any(req.get(k) is None for k in ("purge_per_copy_g", "fixed_purge_g")):
            problems.append("unknown_purge")
        if req.get("support_per_copy_g") is None:
            problems.append("unknown_support")
        if req.get("profile_confirmed") is not True:
            problems.append("missing_profile")
        ranked = recommend(spools, products, groups, {**req, "grams": 0.000001}, commitments=commitments)
        ids = req.get("spool_ids")
        if ids is not None and (not isinstance(ids, list) or not ids or any(type(i) is not int or i <= 0 for i in ids)
                                or len(ids) != len(set(ids))):
            raise ValueError("Invalid spool allocation.")
        pool = [row for row in ranked["eligible"] if ids is None or row["id"] in ids]
        if ids is not None and {r["id"] for r in pool} != set(ids):
            problems.append("unavailable_allocation")
        if any(r["reason"] == "unknown_mass" and (ids is None or r["id"] in ids) for r in ranked["excluded"]):
            problems.append("unknown_mass")
        if not pool and not problems:
            problems.append("insufficient_mass")
        per_copy = ((grams + req["purge_per_copy_g"] + req["support_per_copy_g"]) * (1 + margin / 100)
                    if grams is not None and req.get("purge_per_copy_g") is not None and req.get("support_per_copy_g") is not None else None)
        fixed = req.get("fixed_purge_g")
        fixed = fixed * (1 + margin / 100) if fixed is not None else None
        confirmed = [r["id"] for r in pool if req.get("slot") and (loaded or {}).get(r["id"]) == req["slot"]]
        last_known = [r["id"] for r in pool if _is_slot_location(r["location"] or "") and r["id"] not in confirmed]
        if req.get("require_loaded") is True:
            pool = [row for row in pool if row["id"] in confirmed]
            if not pool:
                problems.append("stale_slot" if last_known else "not_loaded")
        if not req.get("manual_swap") and pool:
            # Without an allowed swap, one physical spool must serve every copy on this tool.
            pool = [max(pool, key=lambda row: row["usable_g"])]
        mass = sum(row["usable_g"] for row in pool)
        for row in pool:
            assigned.setdefault(row["id"], []).append(index)
        copies = math.floor(max(0, mass-fixed) / per_copy) if per_copy and fixed is not None else None
        if copies == 0 and "insufficient_mass" not in problems:
            problems.append("insufficient_mass")
        rows.append({"tool": index + 1, "filament_id": req["filament_id"], "part_g": grams,
                     "per_copy_g": per_copy, "fixed_g": fixed, "available_g": mass, "copies": copies,
                     "allocation": [{"id": r["id"], "grams": r["usable_g"], "match": r["match"]} for r in pool],
                     "loaded": confirmed, "slot_last_known": last_known, "issues": problems})
    for indices in assigned.values():
        if len(indices) > 1:
            for index in indices:
                if "overlapping_allocation" not in rows[index]["issues"]:
                    rows[index]["issues"].append("overlapping_allocation")
    uncertain = any(set(row["issues"]) - {"insufficient_mass"} for row in rows)
    return {"tools": rows, "copies": None if uncertain else min(row["copies"] for row in rows),
            "margin_pct": margin, "basis": "physical_stock" if commitments is None else "net_other_commitments"}
