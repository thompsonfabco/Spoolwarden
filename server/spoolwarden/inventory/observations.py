"""Confirmed empty-package weights and manual performance observations with their original context."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
import statistics
import urllib.error
import urllib.request

from .. import config, datastore_mode, demo, moved_store, pairing
from .advice import _product_key, amount
from .recalls import _text
from .sqlite_repository import SqliteObservations


def _db():
    name = "inventory-observations.sqlite3"
    path = demo.where(config.paths().state / name, name)
    datastore_mode.guard_store("I03", path)  # before the folder, the open and the table creation
    pairing.make_state_dir(path.parent)
    db = sqlite3.connect(path)
    db.execute("PRAGMA synchronous=EXTRA")  # an answered write survives a power cut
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


def _through_the_service(kind: str, authority, record, body, add):
    """Ask the native service, which alone writes the inventory's tables. ValueError is its refusal of the input."""
    from ..inventory_backends import NATIVE_URL

    request = urllib.request.Request(
        f"{NATIVE_URL}/api/v1/observations/{kind}", method="POST", headers={"Content-Type": "application/json"},
        data=json.dumps({"authority": authority, "record": record, "body": body, "add": add}).encode())
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=10) as answer:
            try:
                return json.load(answer)
            except ValueError as exc:     # cut off: not a refusal of what the user entered
                raise moved_store.Unreachable("the inventory service's answer is incomplete", reason="answer") from exc
    except urllib.error.HTTPError as exc:
        if exc.code == 422:
            try:
                message = str(json.load(exc)["message"])
            except (ValueError, KeyError, TypeError):
                message = "the inventory service refused the observation"
            raise ValueError(message) from None
        raise moved_store.Unreachable("the inventory service cannot keep observations now", reason=str(exc.code)) from None
    except OSError as exc:
        raise moved_store.Unreachable("the inventory service does not answer", reason="unreachable") from exc


def tare(authority, spool, body, *, add=False):
    if moved_store.in_database("I03"):
        return _through_the_service("tare", authority, spool, body, add)
    with closing(_db()) as db:
        return tare_in(SqliteObservations(db), authority, spool, body, add=add)


def tare_in(repo, authority, spool, body, *, add=False):
    """`tare` against an `ObservationRepository`."""
    context = _context(spool, body)
    with repo.transaction():
        if add:
            grams, uncertainty = body.get("measured_g"), body.get("uncertainty_g")
            if body.get("confirmed_empty") is not True or not amount(grams, 1, 5000) or not amount(uncertainty, 0, 100):
                raise ValueError("Confirm the empty packaging and enter measured grams and scale uncertainty.")
            if not repo.add_tare((authority, spool["id"], spool.get("registered") or "", *context, grams, uncertainty)):
                raise ValueError("This empty spool already contributed a measurement.")
        samples = repo.tare_samples(authority, tuple(context))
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
    if moved_store.in_database("I03"):
        return _through_the_service("ratings", authority, filament, body, add)
    with closing(_db()) as db:
        return ratings_in(SqliteObservations(db), authority, filament, body, add=add)


def ratings_in(repo, authority, filament, body, *, add=False):
    """`ratings` against an `ObservationRepository`."""
    product = json.dumps(_product_key(filament)[:4], separators=(",", ":"))
    with repo.transaction():
        if add:
            repo.lock()
            scores = {k: body.get(k) for k in ("adhesion", "stringing", "dimensions", "quality")}
            if any(type(v) is not int or not 1 <= v <= 5 for v in scores.values()):
                raise ValueError("Enter ratings from 1 to 5.")
            if not amount(body.get("nozzle_mm"), 0.1, 4):
                raise ValueError("Enter the nozzle diameter.")
            context = {k: _text(body.get(k), limit, required=k != "notes")
                       for k, limit in (("printer", 120), ("preset", 160), ("conditions", 300), ("notes", 500))}
            entry = _text(body.get("entry"), 80)
            facts = {**context, "nozzle_mm": body["nozzle_mm"], "scores": scores}
            saved = repo.rating(authority, entry)
            if saved:
                old = json.loads(saved[1])
                if saved[0] != product or any(old.get(k) != v for k, v in facts.items()):
                    raise ValueError("Review identifier already belongs to another observation.")
            else:
                facts["at"] = datetime.now(timezone.utc).isoformat()
                repo.add_rating(authority, product, entry, json.dumps(facts))
        entries = [json.loads(facts) for facts in repo.ratings_of(authority, product)]
    groups = {}
    for row in entries:
        key = (row["printer"], row["preset"], row["nozzle_mm"], row["conditions"])
        groups.setdefault(key, []).append(row)
    return {"groups": [{"printer": key[0], "preset": key[1], "nozzle_mm": key[2], "conditions": key[3],
                        "count": len(group), "scores": {k: {"median": statistics.median(r["scores"][k] for r in group),
                                                            "range": [min(r["scores"][k] for r in group), max(r["scores"][k] for r in group)]}
                                                       for k in group[0]["scores"]}, "observations": group}
                       for key, group in groups.items()]}
