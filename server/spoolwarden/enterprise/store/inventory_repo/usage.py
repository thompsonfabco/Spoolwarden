"""The usage ledger (inventory.usage_entry) as the native service writes it: a debit, its ledger row, its audit row and
its receipt are one transaction, so one use counts once whatever the Hub repeats.

Only the native service writes here (plan 5.3); the Hub sends the row's fields with its keyed request and reads the
ledger back through the service's GET routes. Every function takes the caller's cursor and transaction."""
from __future__ import annotations

import datetime as dt
import math
from types import SimpleNamespace

from spoolwarden.inventory_client import UNRECONCILED_CREDIT, InventoryError

SOURCES = ("bambu", "moonraker")     # who may report a row: the Hub's Bambu settlement, the Klipper job log
RECORD_STATES = ("noted", "refused", "confirmed")     # the states a row may be recorded in without a debit
SAME_GRAMS = 0.005                  # two weights this close are one (the smallest deduction is 0.01 g)
TEXT = ("job", "file", "status", "slot", "material", "vendor", "name", "color_hex", "printer_name", "error",
        "inventory_authority", "spool_registered", "price_currency", "price_source", "print_id", "run",
        "event_material", "why")    # the row's text columns a producer gives (`why`: why it is uncertain)
NUMBERS = ("filament_mm", "grams", "price_amount", "price_weight_g", "used_before")   # its number columns
TIMES = ("at", "started", "ended")  # its time columns: ISO text or unix seconds in, timestamptz in the table
OUTCOMES = ("finished", "failed", "cancelled", "unknown")     # how a print may have ended
COLUMNS = ("source_kind", "printer_id", "id", "month", *TIMES, *TEXT, *NUMBERS, "outcome", "spool_id", "observe",
           "print_row", "state", "attempt", "undone_at", "credit_state", "event_published", "earlier")   # what a read returns
EARLIER_MAX = 100                   # print ids an entry may stand for (`earlier`, the earlier reports of its print)
ACTOR = ("hub", "", "")             # the audit actor: the Hub asked for it (the service is only its writer)


def _bad(message: str) -> InventoryError:
    return InventoryError(message, 422)


def _time(value, name: str) -> dt.datetime | None:
    if value is None:
        return None
    if type(value) in (int, float) and math.isfinite(value) and 0 <= value < 1e11:
        return dt.datetime.fromtimestamp(value, dt.timezone.utc)
    if isinstance(value, str):
        try:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise _bad(f"usage {name} is not a time") from None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
    raise _bad(f"usage {name} is not a time")


def clean(entry, *, state: str) -> dict:
    """The row a producer asked for, checked: unknown names and wrong kinds are refused (422), never stored."""
    if not isinstance(entry, dict):
        raise _bad("usage must be an object")
    known = {"source_kind", "printer_id", "id", "outcome", "spool_id", "observe", "print_row", "earlier", *TIMES, *TEXT,
             *NUMBERS}
    if set(entry) - known:
        raise _bad("unknown usage fields: " + ", ".join(sorted(set(entry) - known)))
    row = {"state": state}
    for name in ("printer_id", "id"):
        value = entry.get(name)
        if not isinstance(value, str) or not 0 < len(value) <= 100:
            raise _bad(f"usage {name} is required")
        row[name] = value
    if entry.get("source_kind") not in SOURCES:
        raise _bad("usage source_kind must be bambu or moonraker")
    row["source_kind"] = entry["source_kind"]
    for name in TEXT:
        value = entry.get(name)
        if value is not None and not (isinstance(value, str) and len(value) <= 1000):
            raise _bad(f"usage {name} must be text")
        row[name] = value
    for name in NUMBERS:
        value = entry.get(name)
        if value is not None and not (type(value) in (int, float) and math.isfinite(value)):
            raise _bad(f"usage {name} must be a number")
        row[name] = value
    for name in TIMES:
        row[name] = _time(entry.get(name), name)
    for name in ("spool_id", "print_row"):
        value = entry.get(name)
        if value is not None and type(value) is not int:
            raise _bad(f"usage {name} must be a whole number")
        row[name] = value
    earlier = entry.get("earlier")
    if earlier is not None and not (isinstance(earlier, list) and len(earlier) <= EARLIER_MAX
                                    and all(isinstance(x, str) and 0 < len(x) <= 100 for x in earlier)):
        raise _bad("usage earlier must be a list of print ids")
    row["earlier"] = earlier or None
    row["observe"] = entry.get("observe") is True
    row["outcome"] = entry.get("outcome") if entry.get("outcome") in OUTCOMES else None
    when = row["at"] or row["ended"]
    if when is None:
        raise _bad("usage needs its time (at, or ended)")
    row["month"] = when.astimezone(dt.timezone.utc).strftime("%Y-%m")
    return row


def _listed():
    """`COLUMNS` as a composed list."""
    from psycopg import sql

    return sql.SQL(", ").join(map(sql.Identifier, COLUMNS))


def _select(tail: str):
    """A read of `COLUMNS` from the ledger; `tail` is this module's own text."""
    from psycopg import sql

    return sql.SQL("SELECT {} FROM inventory.usage_entry {}").format(_listed(), sql.SQL(tail))


def _insert(cursor, row: dict, *, attempt: int, final: str = "DO NOTHING") -> tuple | None:
    names = [name for name in row if name != "state"] + ["state", "attempt"]
    values = [row[name] for name in names[:-2]] + [row["state"], attempt]
    from psycopg import sql

    cursor.execute(sql.SQL("INSERT INTO inventory.usage_entry ({}) VALUES ({}) ON CONFLICT (printer_id, id) {}"
                           " RETURNING {}").format(
        sql.SQL(", ").join(map(sql.Identifier, names)), sql.SQL(", ").join(sql.Placeholder() * len(names)),
        sql.SQL(final), _listed()), values)     # `final` is this module's own text
    return cursor.fetchone()


def _shown(found: tuple) -> dict:
    """A row as the routes answer it: times as ISO text, `started` and `ended` also as unix seconds (the Klipper log's
    form)."""
    out = dict(zip(COLUMNS, found))
    for name in ("at", "undone_at"):
        if out[name] is not None:
            out[name] = out[name].astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for name in ("started", "ended"):
        if out[name] is not None:
            out[name] = out[name].timestamp()
    return out


def audit_on(cursor) -> bool:
    """The activity-audit switch, as the Hub's own event sink follows it for these non-security kinds (0071's
    `api.usage_audit_on`, granted to inventory_w): off, no usage audit row is written."""
    cursor.execute("SELECT api.usage_audit_on()")
    return bool(cursor.fetchone()[0])


def audit(cursor, kind: str, row: dict, grams) -> None:
    """The audit row of a use or its undo, in the caller's transaction (`api.event_append`, granted to inventory_w),
    when the activity-audit switch is on. The Hub's webhook and SIEM workers read it from the event log."""
    from spoolwarden.enterprise.store.repos import events

    if not audit_on(cursor):
        return
    data = {"printer": row["printer_id"], "job": row.get("file") or row.get("job"), "spool": row.get("spool_id"),
            "grams": grams, "entry": row["id"], "inventory_authority": row.get("inventory_authority"),
            "spool_registered": row.get("spool_registered")}
    ended = row.get("ended") or row.get("at")
    if isinstance(ended, dt.datetime):
        ended = ended.timestamp()
    data["ended"] = ended
    if kind == "usage.recorded":
        data.update(material=row.get("event_material") or row.get("material"), run=row.get("run"),
                    printer_job=row.get("job") if row["source_kind"] == "moonraker" else None)
    events.append_via_api(SimpleNamespace(cur=cursor), at=dt.datetime.now(dt.timezone.utc), kind=kind, severity="info",
                          subject=("printer", row["printer_id"], row.get("printer_name") or row["printer_id"]),
                          actor=ACTOR, data=data)


def link(cursor, claim, row: dict) -> None:
    """Name the ledger row on the claim's receipt (its `ledger_*` columns), in the same transaction."""
    cursor.execute("UPDATE inventory.receipt SET ledger_printer_id = %s, ledger_entry_id = %s"
                   " WHERE installation = %s AND producer = %s AND operation_id = %s",
                   (row["printer_id"], row["id"], claim.installation, claim.producer, claim.operation_id))


def record(cursor, claim, entry, *, state: str) -> dict:
    """A row without a debit: a Klipper job (Moonraker deducted it), a print that took nothing off, a refused deduction,
    or grams the owner says were taken off already. A row that is there already is answered as it is."""
    if state not in RECORD_STATES:
        raise _bad("usage state must be one of " + ", ".join(RECORD_STATES))
    row = clean(entry, state=state)
    if row["source_kind"] == "bambu" and state != "noted" and not (row["spool_id"] is not None and (row["grams"] or 0) > 0):
        raise _bad("a deduction row needs its spool and grams")
    found = _insert(cursor, row, attempt=0)
    if found is None:
        raise InventoryError("this usage entry is recorded already", 409, {"code": "usage_recorded"})
    if claim is not None:
        link(cursor, claim, row)
    if (state == "confirmed" or row["source_kind"] == "moonraker") and row["grams"]:
        audit(cursor, "usage.recorded", row, row["grams"])
    return _shown(found)


def check_use(entry, spool_id: int, spool: dict, measurement: dict) -> dict:
    """The row of a debit before it is made: it names this spool, and that spool is still the one it was (a spool id that
    was used again is another spool, `spool_changed`)."""
    row = clean(entry, state="confirmed")
    if row["source_kind"] != "bambu":
        raise _bad("only the Hub's settlement debits through the ledger")
    if row["spool_id"] != spool_id:
        raise _bad("the usage entry names another spool")
    if "use_weight" in measurement and (row["grams"] is None
                                        or abs(row["grams"] - measurement["use_weight"]) > SAME_GRAMS):
        raise _bad("the usage entry's grams differ from the use")
    if row["spool_registered"] and str(spool.get("registered")) != row["spool_registered"]:
        raise InventoryError("this spool id belongs to another spool now", 409, {"code": "spool_changed"})
    return row


def debited(cursor, claim, row: dict, grams: float) -> dict:
    """Book the debit that was just made in this transaction: its row (planned rows become confirmed), audit row and
    receipt link. A row with a final state is refused, so the transaction and its debit roll back. A length's grams are
    kept as the spool took them, to the thousandth its weights keep, so a reversal gives back exactly that."""
    row = {**row, "grams": round(grams, 3) if row["grams"] is None else row["grams"]}
    found = _insert(cursor, row, attempt=1, final=(
        "DO UPDATE SET state = 'confirmed', attempt = inventory.usage_entry.attempt + 1, error = NULL"
        " WHERE inventory.usage_entry.state IN ('planned', 'sending', 'uncertain')"))
    if found is None:
        raise InventoryError("this usage entry is recorded already", 409, {"code": "usage_recorded"})
    link(cursor, claim, row)
    audit(cursor, "usage.recorded", row, row["grams"])
    return _shown(found)


def _parse_use_key(operation_id: str) -> tuple[str, str] | None:
    """(printer, entry id) of a `use:<printer>:<entry id>` key; the entry id has no colon, a printer id may."""
    if not operation_id.startswith("use:"):
        return None
    printer, _, entry = operation_id[4:].rpartition(":")
    return (printer, entry) if printer and entry else None


def reversed_row(cursor, claim) -> dict | None:
    """The ledger row the reversal `claim` gives back, locked, or None for a use without one (then the receipt's digest
    rule holds). A use made through the ledger names it on its receipt; an entry from before the receipts (imported
    history) is found by the key's own printer and entry id."""
    cursor.execute("SELECT ledger_printer_id, ledger_entry_id FROM inventory.receipt WHERE installation = %s"
                   " AND producer = %s AND operation_id = %s AND operation_kind = 'use'",
                   (claim.installation, claim.producer, claim.reverses))
    found = cursor.fetchone()
    if found is not None and found[0] is None:
        return None
    key = found if found is not None else _parse_use_key(claim.reverses or "")
    if key is None:
        return None
    cursor.execute(_select("WHERE printer_id = %s AND id = %s FOR UPDATE"), key)
    row = cursor.fetchone()
    if row is None:
        if found is not None:
            raise InventoryError("the recorded use has no ledger row", 409)
        return None
    return dict(zip(COLUMNS, row))


def check_reversal(row: dict, spool_id: int, body: dict) -> float:
    """The grams a reversal gives back: those recorded on the use's row, never a length converted at the filament's
    present density. The body must name the same amount, negated, and the row must have taken it off."""
    if row["source_kind"] != "bambu" or row["state"] != "confirmed" or row["observe"] or row["error"]:
        raise InventoryError("this usage entry took nothing off", 409, {"code": "nothing_to_undo"})
    if row["undone_at"] is not None:
        raise InventoryError("this usage entry was given back already", 409, {"code": "already_undone"})
    if row["credit_state"] == "pending":
        raise InventoryError(UNRECONCILED_CREDIT, 409, {"code": "spool_changed"})
    grams = row["grams"]
    if row["spool_id"] != spool_id or not grams or grams <= 0:
        raise InventoryError("this reversal does not match a recorded use", 409)
    if set(body) == {"use_weight"} and type(body["use_weight"]) in (int, float):
        same = abs(body["use_weight"] + grams) <= SAME_GRAMS
    elif set(body) == {"use_length"} and type(body["use_length"]) in (int, float) and row["filament_mm"]:
        same = abs(body["use_length"] + row["filament_mm"]) <= 0.001
    else:
        same = False
    if not same:
        raise InventoryError("this reversal does not match a recorded use", 409)
    return grams


def given_back(cursor, claim, row: dict) -> None:
    """Book the credit just made: the row is undone, its audit row and the reversal's receipt link (one reversal per
    row: the receipt's unique ledger index)."""
    cursor.execute("UPDATE inventory.usage_entry SET undone_at = clock_timestamp(), credit_state = 'confirmed'"
                   " WHERE printer_id = %s AND id = %s", (row["printer_id"], row["id"]))
    link(cursor, claim, row)
    audit(cursor, "usage.undone", row, row["grams"])


def rows(cursor, printer: str, since: str | None) -> list[dict]:
    """A printer's rows from the month `since` on (all without it), oldest first; open rows whatever their month."""
    cursor.execute(_select("WHERE printer_id = %s"
                           " AND (%s::text IS NULL OR month >= %s OR state IN ('planned', 'sending', 'uncertain'))"
                           " ORDER BY coalesce(at, ended), id"), (printer, since, since))
    return [_shown(found) for found in cursor.fetchall()]


def one(cursor, entry_id: str) -> list[dict]:
    """The rows with this entry id: one, or none (an id is random hex; a Klipper id is per printer)."""
    cursor.execute(_select("WHERE id = %s ORDER BY printer_id"), (entry_id,))
    return [_shown(found) for found in cursor.fetchall()]


def marker(cursor, printer: str) -> dict:
    """The last Klipper job recorded for this printer (its id and end): where the job log takes up again after a refusal
    or an outage. `{}` when none is recorded."""
    cursor.execute("SELECT id, job, started, ended FROM inventory.usage_entry WHERE printer_id = %s"
                   " AND source_kind = 'moonraker' AND id LIKE 'k-%%' ORDER BY ended DESC NULLS LAST, id DESC LIMIT 1",
                   (printer,))    # job rows only: a printer report's `r-` row is in no Moonraker history
    found = cursor.fetchone()
    if found is None:
        return {}
    return {"id": found[0], "job": found[1], **{name: None if value is None else value.timestamp()
                                                 for name, value in (("started", found[2]), ("ended", found[3]))}}


def printers(cursor) -> list[dict]:
    """Every printer the ledger has rows of, with the family that reported them: the analytics find removed printers
    here, as the other modes find them by their usage files."""
    cursor.execute("SELECT DISTINCT printer_id, source_kind FROM inventory.usage_entry ORDER BY printer_id, source_kind")
    return [{"printer_id": printer, "source_kind": kind} for printer, kind in cursor.fetchall()]


def has_receipt(cursor, installation: str, producer: str, operation_id: str) -> bool:
    """Whether a keyed request of this producer was done (its receipt is committed): what the owner's word on an
    unclear debit needs to know before anything is sent or withdrawn."""
    cursor.execute("SELECT 1 FROM inventory.receipt WHERE installation = %s AND producer = %s AND operation_id = %s",
                   (installation, producer, operation_id))
    return cursor.fetchone() is not None


def used_before(cursor, claim) -> float | None:
    """The spool's used weight before a keyed use, as `record_usage` reads it; None when it cannot be told."""
    parts = claim.target.split("/")
    if len(parts) != 3 or parts[0] != "spool" or not parts[1].isdigit():
        return None
    cursor.execute("SELECT s.payload_json, f.payload_json FROM inventory.spool s"
                   " JOIN inventory.filament f ON f.id = s.filament_id WHERE s.id = %s FOR UPDATE OF s",
                   (int(parts[1]),))    # held to the commit: a second report of the spool reads after this debit
    found = cursor.fetchone()
    spool, filament = (found if found and isinstance(found[0], dict) else (None, None))
    if spool is None:
        return None
    if type(spool.get("used_weight")) in (int, float):
        return float(spool["used_weight"])
    if type(spool.get("remaining_weight")) not in (int, float):
        return 0.0
    initial = spool.get("initial_weight")
    if initial is None:
        initial = (filament or {}).get("weight") or 1000
    return float(initial - spool["remaining_weight"]) if type(initial) in (int, float) else None


def after_use(cursor, claim, before: float | None, answer) -> None:
    """Every keyed use leaves its record in the receipt's transaction. The Hub's settlement names its ledger row in the
    request (`debited` has linked it already). A printer's report on the printer listener (producer `moonraker:<address>`,
    stock Moonraker or a read-write client) is one debit of a job whose entry the Hub's job log records: it keeps its
    receipt and gets the audit fact `usage.reported`, named by the Hub's printer id where the Hub knows the address,
    and no ledger row and no `usage.recorded` (one job, one counted entry). A use of any other producer without a
    ledger row keeps the same two, named by its producer: the ledger has no source kind for it (D474.2)."""
    if not isinstance(answer, dict):
        return
    from .hub_state import printer_at

    printed = claim.producer.startswith("moonraker:")      # a report on the printer listener
    if not printed:
        cursor.execute("SELECT ledger_entry_id FROM inventory.receipt WHERE installation = %s AND producer = %s"
                       " AND operation_id = %s", (claim.installation, claim.producer, claim.operation_id))
        row = cursor.fetchone()
        if row is not None and row[0]:      # its ledger row has its own audit fact
            return
    address = claim.producer[len("moonraker:"):] if printed else claim.producer
    after = answer.get("used_weight")
    grams = round(after - before, 4) if type(after) in (int, float) and before is not None else None
    printer = printer_at(cursor, address) or address
    if not audit_on(cursor):
        return
    from spoolwarden.enterprise.store.repos import events

    data = {"printer": printer, "spool": answer.get("id"), "grams": grams, "entry": "r-" + claim.operation_id}
    events.append_via_api(SimpleNamespace(cur=cursor), at=dt.datetime.now(dt.timezone.utc), kind="usage.reported",
                          severity="info", subject=("printer", printer[:200], printer[:200]), actor=ACTOR, data=data)
