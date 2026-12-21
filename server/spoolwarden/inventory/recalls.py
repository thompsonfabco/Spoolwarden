"""Owner-recorded recall notices and exact local lot matches."""
from __future__ import annotations

from datetime import date
import json
import secrets

from .. import config, datastore_mode, demo, locks, moved_store, pairing, safe_fs
from .advice import _product_key


def _path():
    return demo.where(config.paths().state / "inventory-recalls.json", "inventory-recalls.json")


_LOCK = locks.ProcessLock(lambda: _path().with_suffix(".lock"))  # Serialize recall entry and resolution.


def _records():
    return moved_store.forms().Records("ops.recall_list", ("authority",), json_columns=("document",))


def _data():
    if moved_store.in_database("M14"):
        with moved_store.reading() as tx:
            return {row["authority"]: row["document"] for row in _records().rows(tx)}
    path = _path()
    datastore_mode.guard_store("M14", path, backend="file")
    try:
        return json.loads(safe_fs.read_bytes(path))
    except FileNotFoundError:
        return {}


def _text(value, maximum, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > maximum:
        raise ValueError("Enter a valid recall field.")
    return value.strip()


def update(authority, products, body):
    database = moved_store.in_database("M14")
    path = _path()
    if not database:
        datastore_mode.guard_store("M14", path, backend="file")
        pairing.make_state_dir(path.parent)
    with moved_store.transaction("M14") if database else _LOCK:
        data = _data()
        doc = data.setdefault(authority, {"version": 1, "revision": 0, "rules": []})
        if type(body.get("revision")) is not int or body["revision"] != doc["revision"]:
            raise ValueError("Recall list changed. Reload it before editing.")
        if "resolve" in body:
            rule = next((r for r in doc["rules"] if r["id"] == body["resolve"]), None)
            if rule is None or rule.get("resolution"):
                raise ValueError("Choose an active recall notice.")
            rule["resolution"] = _text(body.get("resolution"), 500)
            rule["resolved_on"] = date.today().isoformat()
        else:
            if len(doc["rules"]) >= 1000:
                raise ValueError("Recall record limit reached.")
            product = products.get(body.get("filament_id")) if type(body.get("filament_id")) is int else None
            if product is None:
                raise ValueError("Choose a current inventory product.")
            when = date.fromisoformat(_text(body.get("date"), 10))
            scope = body.get("scope")
            vendor = product.get("vendor") or {}
            if scope not in ("product", "vendor") or scope == "vendor" and (type(vendor.get("id")) is not int or not vendor.get("name")):
                raise ValueError("Choose a product or a known vendor.")
            doc["rules"].append({"id": secrets.token_hex(12), "scope": scope, "product": _product_key(product),
                                 "vendor_id": vendor.get("id"), "vendor_name": vendor.get("name"),
                                 "lot": _text(body.get("lot"), 120, required=False),
                                 "source": _text(body.get("source"), 500), "date": when.isoformat()})
        doc["revision"] += 1
        if database:
            with moved_store.reading() as tx:
                _records().put(tx, {"authority": authority, "revision": doc["revision"], "document": doc})
        else:
            datastore_mode.guard_store("M14", path, backend="file")
            pairing._write_atomic(path, json.dumps(data).encode(), 0o600, state_owned=True)


def view(authority, stock, products):
    doc = _data().get(authority, {"version": 1, "revision": 0, "rules": []})
    rules = []
    for rule in doc["rules"]:
        if rule["scope"] == "product" and rule["product"][0] not in products:
            continue
        if rule["scope"] == "vendor" and not any((f.get("vendor") or {}).get("id") == rule["vendor_id"] for f in products.values()):
            continue
        rule = {**rule, "matches": []}
        rules.append(rule)
        if rule.get("resolution"):
            continue
        for spool in stock:
            fil = products.get((spool.get("filament") or {}).get("id"))
            if not fil:
                continue
            if rule["scope"] == "product":
                # Recall identity uses the exact SKU/name/vendor/material; color/spec corrections do not erase a recall.
                if _product_key(fil)[:4] != rule["product"][:4]:
                    continue
            else:
                vendor = fil.get("vendor") or {}
                if (vendor.get("id"), vendor.get("name")) != (rule["vendor_id"], rule["vendor_name"]):
                    continue
            lot = spool.get("lot_nr")
            if rule["lot"] is not None and lot not in (None, "", rule["lot"]):
                continue
            rule["matches"].append({"id": spool["id"], "status": "potential" if rule["lot"] and not lot else "confirmed"})
    return {**doc, "rules": rules}
