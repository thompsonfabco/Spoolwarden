"""Historical filament price evidence stored with a printer's original usage record."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from decimal import Decimal


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def currency(value):
    return value if isinstance(value, str) and re.fullmatch("[A-Z]{3}", value) else None


def _database_currency(moved_store, digest, value):
    records = moved_store.forms().Records("ops.price_currency", ("authority_sha256",))
    if value is None:
        with moved_store.read() as tx:
            row = records.get(tx, digest)
        return currency(row["currency"]) if row else None
    if value != "" and not currency(value):
        raise ValueError("Enter a three-letter currency code.")
    with moved_store.write() as tx:
        records.put(tx, {"authority_sha256": digest, "currency": value})
    return value or None


def inventory_currency(authority, value=None):
    """A declared price currency belongs to a specific selected inventory dataset."""
    from . import config, datastore_mode, demo, events, moved_store
    if moved_store.in_database("M21"):
        return _database_currency(moved_store, hashlib.sha256(authority.encode()).hexdigest(), value)
    name = "cost-currency-" + hashlib.sha256(authority.encode()).hexdigest() + ".json"
    path = demo.where(config.paths().state / name, name)
    datastore_mode.guard_store("M21", path, backend="file")
    if value is None:
        try:
            data = json.loads(events._read_bytes(path))
        except FileNotFoundError:
            return None
        if data.get("version") != 1:
            raise ValueError("Unknown currency settings version.")
        return currency(data.get("currency"))
    if value != "" and not currency(value):
        raise ValueError("Enter a three-letter currency code.")
    path.parent.mkdir(parents=True, exist_ok=True)
    events.EventStore()._atomic(path, json.dumps({"version": 1, "currency": value}).encode())
    return value or None


def snapshot(spool):
    """Prefer the spool's own purchase price, then its filament's price and package size."""
    if not isinstance(spool, dict):
        return {}
    fil = spool.get("filament") or {}
    for owner, row, net in (("spool", spool, spool.get("initial_weight") or fil.get("weight")),
                            ("filament", fil, fil.get("weight"))):
        price = row.get("price")
        if not (number(price) and number(net) and net > 0):
            continue
        # A currency may be an ordinary inventory field or an explicitly configured Spoolman extra.
        code = row.get("currency")
        if not code:
            try:
                code = json.loads((row.get("extra") or {}).get("currency", "null"))
            except (ValueError, TypeError):
                code = None
        if not currency(code) and getattr(spool, "authority", None):
            try:
                code = inventory_currency(spool.authority)
            except (ValueError, OSError, RuntimeError) as e:
                logging.getLogger(__name__).warning("Could not read the inventory price currency: %s", type(e).__name__)
        return {"price_amount": price, "price_weight_g": net, "price_source": owner,
                **({"price_currency": code} if currency(code) else {})}
    return {}


def material_cost(entry):
    """Return the original currency and unrounded amount, or None for incomplete evidence."""
    grams, amount, net = entry.get("grams"), entry.get("price_amount"), entry.get("price_weight_g")
    code = currency(entry.get("price_currency"))
    if not (number(grams) and number(amount) and number(net) and net > 0 and code):
        return None
    return code, Decimal(str(grams)) * Decimal(str(amount)) / Decimal(str(net))
