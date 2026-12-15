"""Enterprise workshop operations over verified user transactions and immutable event references."""
from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from ..errors import PermissionDenied


def _str(value, limit, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise ValueError("Invalid workshop field.")
    return value.strip()


def _strings(value):
    if not isinstance(value, list) or len(value) > 1000:
        raise ValueError("Choose a list of members.")
    return sorted({_str(item, 160) for item in value})


def _id(value):
    return str(uuid.UUID(_str(value, 36)))


def _rows(tx, sql, parameters=()):
    tx.cur.execute(sql, parameters)
    names = [c.name for c in tx.cur.description]
    return [dict(zip(names, (v.isoformat() if isinstance(v, dt.datetime) else v for v in row))) for row in tx.cur.fetchall()]


def _identity(tx):
    tx.cur.execute("SELECT ctx.user_id(),ctx.is_builtin_admin(),ctx.has('analytics.view',1::smallint),"
                   "ctx.has('printers.manage',1::smallint),ctx.has('spools.inventory',1::smallint)")
    uid, admin, report, printers, spools = tx.cur.fetchone()
    if not uid or not report:
        raise PermissionDenied("A signed-in report reader is required.")
    return uid, admin, printers, spools


def _available_printers(allowed):
    from ....bridge import registry
    return {pid: registry.display_name(p) for pid, p in registry.load().items() if p.configured} if allowed else {}


# Shift snapshots contain the shared operational subset of each caller's visible events.
_SHARED_EVENT = ("COALESCE(value_values[array_position(value_names,'scope')],'') IN ('','public','global') "
                 "AND NOT (value_names && ARRAY['private','owner_id','employee_id','project_id','cost_center_id'])")


def _visible_activity(tx, can_printers, can_spools):
    """Use only visible chronological evidence and retain the original timestamp in each snapshot."""
    kinds = []
    if can_printers:
        kinds += ["print.started", "print.finished", "print.failed", "printer.error", "printer.offline", "printer.online",
                  "print.paused", "print.resumed", "condition.cleared"]
    if can_spools:
        kinds += ["spool.low", "spool.ok"]
    rows = _rows(tx, "SELECT id,at,kind,subject_id,subject_name,condition_key,condition_state "
                 "FROM v_self.event WHERE kind=ANY(%s) AND " + _SHARED_EVENT +
                 " AND at >= now()-interval '90 days' ORDER BY id DESC LIMIT 1500", (kinds,))
    open_items = {}
    for row in reversed(rows):
        kind = row["kind"]
        if row["condition_key"]:
            ref = ("condition", row["condition_key"])
            if row["condition_state"] == "cleared":
                open_items.pop(ref, None)
            elif row["condition_state"] == "raised":
                open_items[ref] = row
        ref = ("print", row["subject_id"])
        if kind == "print.started":
            open_items[ref] = row
        elif kind in ("print.finished", "print.failed"):
            open_items.pop(ref, None)
    return sorted(open_items.values(), key=lambda r: r["id"], reverse=True)[:100]


def _handoffs(tx, allowed_printers, allowed_spools):
    handoffs = _rows(tx, "SELECT h.id::text,h.created,h.author,h.recipient,h.note,h.evidence,h.care_count,a.at AS acknowledged "
                     "FROM ops.workshop_handoff h LEFT JOIN ops.workshop_ack a ON h.id=a.handoff "
                     "ORDER BY h.created DESC LIMIT 100")
    ids = {eid for row in handoffs for eid in row["evidence"]}
    events = _rows(tx, "SELECT id,at,kind,subject_id,subject_name FROM v_self.event WHERE id=ANY(%s) AND " + _SHARED_EVENT, (list(ids),))
    permitted = {r["id"]:r for r in events if (allowed_spools if r["kind"].startswith("spool.") else allowed_printers)}
    allowed = _available_printers(allowed_printers)
    maintenance = _rows(tx, "SELECT handoff::text,printer,task::text,label,unit,remaining::text FROM ops.workshop_handoff_care "
                        "WHERE handoff=ANY(%s::uuid[]) ORDER BY printer,task", ([r["id"] for r in handoffs],)) if allowed else []
    for item in handoffs:
        item["maintenance"] = [m for m in maintenance if m["handoff"] == item["id"] and m["printer"] in allowed]
        refs = item.pop("evidence")
        # A note can describe a linked resource. Withhold it if the recipient can no longer read that resource.
        expected_care = item.pop("care_count")
        if any(e not in permitted for e in refs) or len(item["maintenance"]) != expected_care:
            item["note"] = None
        item["snapshot"] = [permitted[e] for e in refs if e in permitted]
    return handoffs


def require_history_access(tx, inventory, *, actors=False):
    """Check the current business grants independently of whether this projection has rows."""
    tx.cur.execute("SELECT ctx.has('analytics.view', 1::smallint), ctx.has('spools.inventory', 1::smallint), "
                   "ctx.has('enterprise.audit', 1::smallint)")
    analytics, spools, audit = tx.cur.fetchone()
    if not analytics or (inventory and not spools) or (actors and not audit):
        raise PermissionDenied("Insufficient permission to read this workshop history.")


def visible_event_facts(tx, ids, high):
    """Join the authorized journal page to verified facts, bounded at the same event head."""
    tx.cur.execute(
        "SELECT event_id,verified_actor,occurred_at,coalesce(reversed_by<=%s,false) "
        "FROM ops.workshop_fact WHERE kind<>'usage.undone' AND event_id=ANY(%s::bigint[])",
        (high, ids))
    return {eid: (actor, occurred, undone) for eid, actor, occurred, undone in tx.cur.fetchall()}


def _usage(tx):
    from .... import analytics, operating_report, spool_passport, usage_cost
    rows = _rows(tx, "SELECT f.event_id,f.person,f.provenance,f.department,f.project,f.printer,f.entry,"
                 "f.origin,f.spool,f.registered,f.grams,f.occurred_at FROM ops.workshop_fact f WHERE f.kind='usage.recorded' "
                 "AND f.occurred_at BETWEEN now()-interval '90 days' AND now() "
                 "AND f.undo_of IS NULL AND f.reversed_by IS NULL ORDER BY f.event_id")
    recorded = {}
    for row in rows:
        identity = (row["printer"], row["entry"], row["origin"], row["spool"], row["registered"],
                    spool_passport._iso(row["occurred_at"]))
        # Older facts without a complete identity have no price join or provable duplicate.
        key = identity if all(identity) else (row["event_id"],)
        if key not in recorded:
            recorded[key] = row
        elif recorded[key]["grams"] != row["grams"]:
            recorded[key]["grams"] = None

    prices = {}
    for pid in {key[0] for key in recorded if len(key) == 6}:
        for printer, _, entry in analytics._collect_entries(91, pid, source_ids=True):
            if printer != pid or entry.get("undone") or entry.get("error") or not operating_report._public(entry):
                continue
            ended = entry.get("ended")
            source_time = entry.get("at") if ended is None else ended
            occurred = spool_passport._iso(source_time)
            if occurred is None and isinstance(source_time, str):
                occurred = spool_passport._iso(spool_passport._number(source_time))
            key = (pid, entry.get("id"), entry.get("inventory_authority"), str(entry.get("spool_id")),
                   entry.get("spool_registered"), occurred)
            if key in recorded and usage_cost.number(entry.get("grams")):
                if Decimal(str(entry["grams"])) == recorded[key]["grams"]:
                    prices[key] = None if key in prices else entry

    groups = {}
    for key, row in recorded.items():
        dims = ("person", "provenance", "department", "project")
        group = groups.setdefault(tuple(row[d] for d in dims), {**{d:row[d] for d in dims}, "entries":0,
                                  "known_grams":0, "mass":Decimal(0), "unpriced":0, "costs":{}})
        group["entries"] += 1
        if row["grams"] is not None:
            group["mass"] += row["grams"]
            group["known_grams"] += 1
        line = prices.get(key)
        amount = None
        if line:
            amount = usage_cost.material_cost(line)
        if amount is None:
            group["unpriced"] += 1
        else:
            cur, cost = amount
            group["costs"][cur] = group["costs"].get(cur, Decimal(0)) + cost
    for group in groups.values():
        mass = group.pop("mass")
        group["grams"] = operating_report.formatted(mass) if group["known_grams"] else None
        group["costs"] = {k: operating_report.formatted(v) for k,v in group["costs"].items()}
    return list(groups.values())


def _view(tx):
    uid, admin, can_printers, can_spools = _identity(tx)
    centers = _rows(tx, "SELECT id::text,department,project FROM ops.workshop_center ORDER BY department,project")
    chosen = _rows(tx, "SELECT center_id::text FROM ops.workshop_choice WHERE person=%s", (uid,))
    printers = _available_printers(can_printers)
    groups = _rows(tx, "SELECT id::text,label,printers FROM ops.workshop_group ORDER BY label") if can_printers else []
    for row in groups:
        row["printers"] = [p for p in row["printers"] if p in printers]
    costs = _usage(tx)
    history = []
    if can_spools:
        history = _rows(tx, "SELECT event_id,kind,at,origin,spool,person,provenance FROM ops.workshop_fact "
                        "WHERE kind IN ('spool.loaded','spool.returned','spool.unloaded') ORDER BY event_id DESC LIMIT 200")
    return {"admin": admin, "self": uid, "centers": centers, "selected": chosen[0]["center_id"] if chosen else None,
            "printers": printers, "groups": groups, "usage": costs, "checkouts": history,
            "handoffs": _handoffs(tx, can_printers, can_spools)}


def _change(tx, body, activity):
    uid, admin, printers, spools = _identity(tx)
    action = body.get("action")
    ref = _id(body.get("id"))
    if action in ("center", "group", "remove_group") and not admin:
        raise PermissionDenied("Administrator permission is required.")
    if action == "center":
        department, project = _str(body.get("department"), 120), _str(body.get("project"), 120)
        members = _strings(body.get("members"))
        tx.cur.execute("INSERT INTO ops.workshop_center(id,department,project,members) VALUES(%s,%s,%s,%s) ON CONFLICT(id) "
                       "DO UPDATE SET department=excluded.department,project=excluded.project,members=excluded.members",
                       (ref, department, project, members))
    elif action == "choose":
        tx.cur.execute("SELECT 1 FROM ops.workshop_center WHERE id=%s AND %s=ANY(members)", (ref, uid))
        if not tx.cur.fetchone():
            raise PermissionDenied("That center is unavailable.")
        tx.cur.execute("INSERT INTO ops.workshop_choice(person,center_id) VALUES(%s,%s) ON CONFLICT(person) "
                       "DO UPDATE SET center_id=excluded.center_id", (uid, ref))
    elif action == "clear_choice":
        tx.cur.execute("DELETE FROM ops.workshop_choice WHERE person=%s", (uid,))
    elif action == "group":
        ids, label = _strings(body.get("printers")), _str(body.get("label"), 120)
        if not set(ids) <= _available_printers(printers).keys():
            raise PermissionDenied("This printer is unavailable.")
        tx.cur.execute("INSERT INTO ops.workshop_group(id,label,printers) VALUES(%s,%s,%s) ON CONFLICT(id) "
                       "DO UPDATE SET label=excluded.label,printers=excluded.printers", (ref, label, ids))
    elif action == "remove_group":
        tx.cur.execute("DELETE FROM ops.workshop_group WHERE id=%s", (ref,))
    elif action == "handoff":
        recipient = _str(body.get("recipient"), 120)
        note = _str(body.get("note", ""), 1000, True)
        refs = [row["id"] for row in activity if (spools if row["kind"].startswith("spool.") else printers)]
        from .... import datastore_mode, printer_care
        maintenance = []
        for pid in _available_printers(printers):
            path = printer_care._path(pid)
            datastore_mode.guard_store("O25", path.parent)
            datastore_mode.guard_store("O25", path)
            if path.is_file():
                maintenance.extend((pid, s) for s in printer_care.view(pid)["schedules"] if s["due"] is not False)
            if len(maintenance) >= 100:
                break
        maintenance = maintenance[:100]
        tx.cur.execute("INSERT INTO ops.workshop_handoff(id,author,recipient,note,evidence,care_count) VALUES (%s,%s,%s,%s,%s,%s) "
                       "ON CONFLICT(id) DO NOTHING RETURNING id", (ref, uid, recipient, note, refs, len(maintenance)))
        if tx.cur.fetchone():
            for pid, schedule in maintenance:
                tx.cur.execute("INSERT INTO ops.workshop_handoff_care(handoff,printer,task,label,unit,remaining) "
                               "VALUES (%s,%s,%s,%s,%s,%s)", (ref, pid, schedule["id"], schedule["task"], schedule["unit"], schedule["remaining"]))
        else:
            tx.cur.execute("SELECT author,recipient,note FROM ops.workshop_handoff WHERE id=%s", (ref,))
            if tx.cur.fetchone() != (uid, recipient, note):
                raise ValueError("This handoff identifier is already in use.")
    elif action == "ack":
        tx.cur.execute("SELECT 1 FROM ops.workshop_handoff WHERE id=%s AND recipient=%s", (ref, uid))
        if not tx.cur.fetchone():
            raise PermissionDenied("Only the named recipient can acknowledge this handoff.")
        tx.cur.execute("INSERT INTO ops.workshop_ack(handoff,person) VALUES (%s,%s) ON CONFLICT(handoff) DO NOTHING", (ref, uid))
    else:
        raise ValueError("Unknown workshop operation.")
