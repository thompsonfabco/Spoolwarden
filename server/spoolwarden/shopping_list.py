"""Shopping quantities derived from the reorder list and explicitly recorded purchases."""
from __future__ import annotations

import json
import math

from pathlib import Path

from . import moved_store, config, datastore_mode, demo, inventory, locks, pairing, safe_fs


def _path() -> Path:
    return demo.where(config.paths().state / "shopping-list.json", "shopping-list.json")


_LOCK = locks.ProcessLock(lambda: _path().with_suffix(".lock"))  # Serialize shopping policy edits across Hub workers.


class RevisionConflict(ValueError):
    """A different editor saved a newer revision of this SKU."""


def _records():
    return moved_store.forms().Records("ops.shopping_policy", ("authority", "filament_id"), json_columns=("data",))


def _read() -> dict:
    if moved_store.in_database("M20"):
        found: dict = {}
        with moved_store.reading() as tx:
            for row in _records().rows(tx):
                found.setdefault(row["authority"], {})[row["filament_id"]] = row["data"]
        return found
    path = _path()
    datastore_mode.guard_store("M20", path, backend="file")
    try:
        return json.loads(safe_fs.read_bytes(path))
    except FileNotFoundError:
        return {}


def policies(authority: str) -> dict:
    return _read().get(authority, {})


def _quantity(raw, unit: str):
    if raw is None:
        return None
    if (type(raw) not in (float, int) or not 0 <= raw <= 1_000_000_000
            or (unit == "spools" and int(raw) != raw)):
        raise ValueError("Enter a nonnegative quantity, in whole units for spools.")
    return raw


def save(authority: str, filament: dict, body: dict) -> None:
    unit = body.get("unit")
    if unit not in ("spools", "g"):
        raise ValueError("Choose spools or grams.")
    fid = str(filament["id"])
    if type(body.get("revision", 0)) is not int or body.get("revision", 0) < 0:
        raise ValueError("Invalid shopping revision.")
    policy = {k: _quantity(body.get(k), unit) for k in ("target", "pending", "quantity")}
    policy.update(unit=unit, name=_name(filament), revision=body.get("revision", 0))
    database = moved_store.in_database("M20")
    path = _path()
    if not database:
        datastore_mode.guard_store("M20", path, backend="file")
        path.parent.mkdir(parents=True, exist_ok=True)
    with moved_store.transaction("M20") if database else _LOCK:
        data = _read()
        entries = data.setdefault(authority, {})
        if entries.get(fid, {}).get("revision", 0) != policy["revision"]:
            raise RevisionConflict("Shopping settings changed. Reload before saving.")
        policy["revision"] += 1
        entries[fid] = policy
        if database:
            with moved_store.reading() as tx:
                _records().put(tx, {"authority": authority, "filament_id": fid, "data": policy,
                                    "revision": policy["revision"]})
        else:
            datastore_mode.guard_store("M20", path, backend="file")
            pairing._write_atomic(path, json.dumps(data).encode("utf-8"), 0o600, state_owned=True)


def _name(filament: dict) -> str:
    return " ".join(s for s in ((filament.get("vendor") or {}).get("name"), filament.get("name")) if s)


def project(spools: list[dict], low_rows: list[dict], preferences: dict, catalog=()) -> list[dict]:
    """One row per authority-local filament ID. Unknown mass cannot establish a gram deficit."""
    products = {f["id"]: f for f in catalog if type(f.get("id")) is int}
    groups = {int(fid): [] for fid in (*preferences, *products)}
    for spool in spools:
        fid = (spool.get("filament") or {}).get("id")
        if type(fid) is int and inventory.state_of(spool) != "empty":
            groups.setdefault(fid, []).append(spool)
    low_ids = {r["id"] for r in low_rows}
    result = []
    for fid, stock in groups.items():
        p = preferences.get(str(fid), {})
        fil = products.get(fid) or (stock[0]["filament"] if stock else {})
        weights = [s.get("remaining_weight") for s in stock]
        known = [w for w in weights if type(w) in (int, float) and math.isfinite(w) and w >= 0]
        sealed = sum(inventory.state_of(s) == "sealed" for s in stock)
        mass = sum(known) if len(known) == len(stock) else None
        flagged = sorted(s["id"] for s in stock if s.get("id") in low_ids)
        unit = p.get("unit", "spools")
        available = len(stock) if unit == "spools" else mass
        target = p.get("target")
        if target is not None:
            need = max(0, target - available) if available is not None else None
        elif unit == "spools":
            need = int(bool(flagged))
        else:
            need = fil.get("weight") if flagged else 0
        pending = p.get("pending") or 0
        suggested = max(0, need - pending) if need is not None else None
        override = p.get("quantity")
        result.append(dict(filament_id=fid, name=_name(fil) or p.get("name") or f"#{fid}",
                           sealed=sealed, opened=len(stock) - sealed, remaining_g=mass,
                           low_spool_ids=flagged, unit=unit, target=target, pending=pending,
                           override=override, quantity=suggested if override is None else override,
                           revision=p.get("revision", 0)))
    return sorted(result, key=lambda r: (r["name"].casefold(), r["filament_id"]))
