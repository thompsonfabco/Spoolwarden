"""Confirmed empty-package weights and manual performance observations with their original context."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
import statistics

from .. import config, datastore_mode, demo, pairing
from .advice import _product_key, amount
from .recalls import _text


def _db():
    name = "inventory-observations.sqlite3"
    path = demo.where(config.paths().state / name, name)
    datastore_mode.guard_store("I03", path)     # GL:26: before the folder, the open and the table creation
    pairing.make_state_dir(path.parent)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS tare_v1 (authority TEXT, spool INTEGER, registered TEXT, "
               "vendor TEXT, line TEXT, construction TEXT, revision TEXT, grams REAL, uncertainty REAL, "
               "PRIMARY KEY(authority,spool,registered))")
    db.execute("CREATE TABLE IF NOT EXISTS rating_v1 (authority TEXT, product TEXT, entry TEXT, facts TEXT, "
               "PRIMARY KEY(authority,entry))")
    return db


def _context(spool, body):
    fil = spool.get("filament") or {}
    vendor = fil.get("vendor") or {}
    if not vendor.get("name"):
        raise ValueError("A recorded brand is required to group empty packaging.")
    return [json.dumps([vendor.get("id"), vendor["name"]]), *(_text(body.get(k), 80) for k in ("line", "construction", "revision"))]


def tare(authority, spool, body, *, add=False):
    context = _context(spool, body)
    with closing(_db()) as db, db:
        if add:
            grams, uncertainty = body.get("measured_g"), body.get("uncertainty_g")
            if body.get("confirmed_empty") is not True or not amount(grams, 1, 5000) or not amount(uncertainty, 0, 100):
                raise ValueError("Confirm the empty packaging and enter measured grams and scale uncertainty.")
            try:
                db.execute("INSERT INTO tare_v1 VALUES (?,?,?,?,?,?,?,?,?)",
                           (authority, spool["id"], spool.get("registered") or "", *context, grams, uncertainty))
            except sqlite3.IntegrityError as exc:
                raise ValueError("This empty spool already contributed a measurement.") from exc
        samples = list(db.execute("SELECT spool, grams, uncertainty FROM tare_v1 WHERE authority=? "
                                  "AND vendor=? AND line=? AND construction=? AND revision=? ORDER BY spool", (authority, *context)))
    precise = [r for r in samples if r[2] <= max(2, r[1] * 0.03)]
    if len(precise) >= 3:
        center = statistics.median(g for _, g, _ in precise)
        mad = statistics.median(abs(g-center) for _, g, _ in precise)
        precise = [r for r in precise if abs(r[1]-center) <= max(5, 3 * 1.4826 * mad, 3 * r[2])]
    values = [g for _, g, _ in precise]
    return {"samples": len(samples), "accepted": len(values), "quarantined": len(samples) - len(values),
            "suggested_g": statistics.median(values) if len(values) >= 3 else None,
            "min_g": min(values, default=None), "max_g": max(values, default=None),
            "scale_uncertainty_g": max((r[2] for r in precise), default=None)}


def ratings(authority, filament, body, *, add=False):
    product = json.dumps(_product_key(filament)[:4], separators=(",", ":"))
    with closing(_db()) as db, db:
        if add:
            db.execute("BEGIN IMMEDIATE")
            scores = {k: body.get(k) for k in ("adhesion", "stringing", "dimensions", "quality")}
            if any(type(v) is not int or not 1 <= v <= 5 for v in scores.values()):
                raise ValueError("Enter ratings from 1 to 5.")
            if not amount(body.get("nozzle_mm"), 0.1, 4):
                raise ValueError("Enter the nozzle diameter.")
            context = {k: _text(body.get(k), limit, required=k != "notes")
                       for k, limit in (("printer", 120), ("preset", 160), ("conditions", 300), ("notes", 500))}
            entry = _text(body.get("entry"), 80)
            facts = {**context, "nozzle_mm": body["nozzle_mm"], "scores": scores}
            saved = db.execute("SELECT product,facts FROM rating_v1 WHERE authority=? AND entry=?", (authority, entry)).fetchone()
            if saved:
                old = json.loads(saved[1])
                if saved[0] != product or any(old.get(k) != v for k, v in facts.items()):
                    raise ValueError("Review identifier already belongs to another observation.")
            else:
                facts["at"] = datetime.now(timezone.utc).isoformat()
                db.execute("INSERT INTO rating_v1 VALUES (?,?,?,?)", (authority, product, entry, json.dumps(facts)))
        entries = [json.loads(row[0]) for row in db.execute("SELECT facts FROM rating_v1 WHERE authority=? AND product=? "
                                                            "ORDER BY rowid DESC", (authority, product))]
    groups = {}
    for row in entries:
        key = (row["printer"], row["preset"], row["nozzle_mm"], row["conditions"])
        groups.setdefault(key, []).append(row)
    return {"groups": [{"printer": key[0], "preset": key[1], "nozzle_mm": key[2], "conditions": key[3],
                        "count": len(group), "scores": {k: {"median": statistics.median(r["scores"][k] for r in group),
                                                            "range": [min(r["scores"][k] for r in group), max(r["scores"][k] for r in group)]}
                                                       for k in group[0]["scores"]}, "observations": group}
                       for key, group in groups.items()]}
