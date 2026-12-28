"""The writers of the reverse export (`reverse_export`): the database's rows as the files HOME reads, one writer for
each registry entry (`WRITERS`; the rest of them are in `reverse_export_hub`)."""
from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

from psycopg import sql

from ...import_adapters import core
from ...inventory import import_rows
from .reverse_export_files import (
    ROOTS, NOT_CARRIED, ExportRefused, exact, iso, sec, js, xml, Data, Out,
)
from .reverse_export_hub import (
    _w_push, _w_hooks, _w_share, _w_pm, _w_live, _w_builds, _w_library, _w_artifacts, _w_hub, _w_devices, _w_bindings,
    _w_requests, _w_readers, _w_config, _w_pins, _w_layouts, _w_printers, _w_lines, _w_documents, _w_local_library,
    _w_saves, _w_stamps, _w_orders, _w_failed, _w_pending, _w_history, _w_slot_maps, _w_offers, _w_mapping,
    _w_snapshots, _w_detections, _w_klipper_maps, _w_rename, _hub_document, _firstrun, _languages, _voice,
    _secret_file, _w_oauth,
)


def _names(names) -> sql.Composed:
    return sql.SQL(", ").join(sql.Identifier(name) for name in names)


def _insert(table: str, columns, named: bool = True) -> str:
    """The SQLite INSERT of one row into `table`; without `named` the columns are not listed."""
    into = sql.SQL(" ({})").format(_names(columns)) if named else sql.SQL("")
    values = sql.SQL(", ").join([sql.SQL("?")] * len(columns))
    return sql.SQL("INSERT INTO {}{} VALUES ({})").format(sql.Identifier(table), into, values).as_string(None)


# ---------------------------------------------------------------- writers: inventory

def _w_inventory(data: Data, out: Out) -> None:
    from ...inventory_database import _SCHEMA as schema

    with out.database("inventory/inventory.db") as db:
        for statement in schema:
            db.execute(statement)
        for table, columns in (("vendor", ("id", "payload")), ("filament", ("id", "vendor_id", "payload")),
                               ("spool", ("id", "filament_id", "payload"))):
            for row in data.rows(f"inventory.{table}", "id"):
                db.execute(_insert(table, columns),
                           [row[c] for c in columns])
            sequence = data.connection.execute("SELECT pg_get_serial_sequence(%s, 'id')",
                                               (f"inventory.{table}",)).fetchone()[0]
            last, called = data.connection.execute(sql.SQL("SELECT last_value, is_called FROM {}").format(
                sql.SQL(sequence))).fetchone()      # the name as the server itself quoted it
            if called:          # ids the Hub used and deleted are not used again
                db.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
                db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, last))
        db.execute("PRAGMA user_version=1")


def _w_meta(data: Data, out: Out) -> None:
    from ... import inventory_meta

    with out.database("inventory/inventory-meta.db") as db:
        for statement in inventory_meta._SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO meta VALUES ('format', ?)", (inventory_meta.FORMAT,))
        columns = tuple(import_rows._FIELD_COLUMNS)
        for row in data.rows("inventory.field", "entity, key"):
            db.execute(_insert("field", columns, named=False), [row[c] for c in columns])
        for row in data.rows("inventory.setting", "key"):
            db.execute("INSERT INTO setting VALUES (?, ?)", (row["key"], row["value"]))
        db.execute(sql.SQL("PRAGMA user_version={}").format(sql.Literal(inventory_meta.USER_VERSION)).as_string(None))


def _w_observations(data: Data, out: Out) -> None:
    tare, rating = data.rows("inventory.tare_v1", "authority, spool, registered"), data.rows("inventory.rating_v1",
                                                                                           "added")
    if not tare and not rating:
        return
    with out.database("state/inventory-observations.sqlite3") as db:
        for table, columns, rows in (("tare_v1", tuple(import_rows._TARE_COLUMNS), tare),
                                     ("rating_v1", tuple(import_rows._RATING_COLUMNS), rating)):
            keys = "authority, spool, registered" if table == "tare_v1" else "authority, entry"
            db.execute(sql.SQL("CREATE TABLE {} ({}, PRIMARY KEY ({}))").format(
                sql.Identifier(table), _names(columns), _names(keys.split(", "))).as_string(None))
            for row in rows:
                db.execute(_insert(table, columns, named=False), [row[c] for c in columns])


def _w_identities(data: Data, out: Out) -> None:
    """state/inventory-epochs: the identity each selection has now (inventory_identity._database_dataset_id)."""
    cutover = data.connection.execute("SELECT cutover_id FROM sw_meta.datastore_singleton").fetchone()
    for row in data.rows("ops.inventory_selection", "selection_key"):
        key, identity = row["selection_key"], row["imported_identity"]
        if identity is None or row["imported_generation"] != row["generation"]:
            identity = hashlib.sha256(json.dumps((str(cutover[0]), key, row["generation"])).encode()).hexdigest()
        data.selection_epochs[key] = identity
        out.file(f"state/inventory-epochs/{key}", identity.encode("ascii"))


def _w_reports(data: Data, out: Out) -> None:
    from ... import inventory_migration as migration

    rows = data.rows("inventory.import_report", "finished")
    if len(rows) > 1:
        raise ExportRefused("the database holds more than one inventory import report; the files hold one")
    for row in rows:
        types = migration._types()
        anomalies, fields = row.get("anomalies") or {}, row.get("fields") or {}
        settings = row.get("settings") or {}
        report = migration.ImportReport(
            kind=row["kind"], finished=iso(row["finished"]),
            identity=migration.SourceIdentity(*(row[f"source_{name}"] for name in
                                               ("kind", "url", "version", "cert_sha256", "file_sha256"))),
            counts=migration.Counts(row["vendors"], row["filaments"], row["spools"]),
            fields=types.FieldMerge(added=tuple(fields.get("added", ())), merged=tuple(fields.get("merged", ())),
                                    conflicts=tuple(types.FieldConflict(**c) for c in fields.get("conflicts", ()))),
            settings=types.SettingsResult(imported=tuple(settings.get("imported", ())),
                                          skipped=tuple(settings.get("skipped", ()))),
            difference=row.get("difference"),
            anomalies=migration.Anomalies(
                null_initial_weight=tuple(anomalies.get("null_initial_weight", ())),
                used_over_initial=tuple(anomalies.get("used_over_initial", ())),
                shared_nfc=tuple(tuple(group) for group in anomalies.get("shared_nfc", ()))),
            printers=tuple(row.get("printers") or ()),
            printers_pending=tuple(types.OffHub(**p) for p in row.get("printers_pending") or ()),
            notes=tuple(row.get("notes") or ()))
        out.file("state/inventory-import-report.xml", report.to_xml())


def _usage_record(row: dict) -> dict:
    record = {name: row[name] for name in (*import_rows._USAGE_TEXT, *import_rows._USAGE_FLOAT, "outcome",
                                           "spool_id", "why", "earlier") if row[name] is not None}
    record.update({"id": row["id"], "observe": row["observe"]})
    if row["at"] is not None:
        record["at"] = iso(row["at"])
    record.update({name: sec(row[name]) for name in ("started", "ended") if row[name] is not None})
    return record


def _plan_row(row: dict) -> dict:
    """A deduction's place in its print's settlement, as the plan file holds it."""
    return {"id": row["id"], "n": row["print_row"], "state": row["state"], "attempt": row["attempt"],
            "logged": row["state"] not in ("planned", "sending"), "published": row["event_published"],
            "used_before": row["used_before"], "material": row["event_material"], "why": row["why"],
            "entry": _usage_record(row)}


def _credit_identity(row: dict) -> dict:
    """What `usage._pinned_credit` compares a repeated undo with: the entry's own spool and weight."""
    record = _usage_record(row)
    return {k: record.get(k) for k in ("inventory_authority", "spool_registered", "spool_id", "grams")}


def _caught_up(body: str, printer: str, ledger: dict) -> str:
    """A kept settlement plan with the deductions the ledger already holds as confirmed (a resend delivered them, the
    Hub has not taken the plan up since), as `settlement.recover` would mark them. Else `body` as it is."""
    from ...bridge import settlement

    try:
        plan = json.loads(body)
        late = [row for row in plan["rows"]
                if row["state"] not in settlement.FINAL and (printer, row["id"]) in ledger]
    except (ValueError, KeyError, TypeError):
        return body         # not a plan this release reads: kept as it is
    for row in late:
        row.update(state=settlement.CONFIRMED, logged=True,
                   published=ledger[(printer, row["id"])]["event_published"])
    return js(plan).decode("utf-8") if late else body


def _w_usage(data: Data, out: Out) -> None:
    months: dict = {}       # (printer, month) -> the month file's content
    klipper: dict = {}      # printer -> its usage.xml root
    plans: dict = {}        # (printer, print id) -> the settlement plan's content
    for row in data.rows("inventory.usage_entry", "printer_id, month, at, ended, id"):
        printer = row["printer_id"]
        if row["source_kind"] == "bambu":
            month = months.setdefault((printer, row["month"]), {"entries": [], "undone": []})
            settled = row["print_id"] is not None and (row["print_row"] is not None or row["run"] is not None
                                                       or row["attempt"] or row["state"] in ("planned", "sending"))
            if settled:     # the settlement's own columns live in its plan file
                record = _usage_record(row)
                plan = plans.setdefault((printer, row["print_id"]), {
                    "v": 1, "print_id": row["print_id"], "at": record.get("at", ""), "job": record.get("job", ""),
                    "outcome": row["outcome"] or "unknown", "run": row["run"], "rows": []})
                plan["rows"].append(_plan_row(row))
            if not (settled and row["state"] in ("planned", "sending")):    # not yet in the log
                month["entries"].append(_usage_record(row))
            if row["undone_at"] is not None:
                month["undone"].append({"entry": row["id"], "at": iso(row["undone_at"])})
            if row["credit_state"] is not None:
                out.file(f"state/printers/{printer}/usage/credit-{row['id']}.json",
                         js({"state": row["credit_state"], "identity": _credit_identity(row)}))
            continue
        root = klipper.setdefault(printer, ET.Element("usage", version="1"))
        attrs = {"id": row["id"], "source": "moonraker"}
        for column, name in (("job", "job"), ("file", "file"), ("status", "status"), ("material", "material"),
                             ("vendor", "vendor"), ("name", "name"), ("color_hex", "color-hex"),
                             ("printer_name", "printer-name"), ("outcome", "outcome"),
                             ("inventory_authority", "inventory_authority"), ("spool_registered", "spool_registered"),
                             ("price_currency", "price_currency"), ("price_source", "price_source"),
                             ("filament_mm", "filament-mm"), ("grams", "grams"), ("spool_id", "spool-id"),
                             ("price_amount", "price_amount"), ("price_weight_g", "price_weight_g")):
            if row[column] is not None:
                attrs[name] = str(row[column])
        for column in ("started", "ended"):
            if row[column] is not None:
                attrs[column] = repr(sec(row[column]))
        ET.SubElement(root, "entry", attrs)
    from ...bridge import last_print, settlement
    from ...profiles import statexml

    kept = {}       # (printer, print id) -> the settlement plan the Hub itself holds, as its text
    for row in data.rows("ops.hub_usage_state", "kind, printer, name"):
        if row["kind"] == "plan":
            kept[(row["printer"], row["name"])] = row["body"]
        elif row["kind"] == "last_print":
            out.file(f"state/printers/{row['printer']}/usage/{last_print.FILE}", row["body"].encode("utf-8"))
    ledger = {(r["printer_id"], r["id"]): r for r in data.rows("inventory.usage_entry", "printer_id, id")
              if r["source_kind"] == "bambu" and r["state"] == settlement.CONFIRMED}
    for (printer, print_id), body in kept.items():
        caught = _caught_up(body, printer, ledger)
        if caught != body:
            out.caught_up.add((printer, print_id))  # says what the ledger says: counted, its text not compared
        out.file(f"state/printers/{printer}/usage/settle-{print_id}.json", caught.encode("utf-8"))
    for (printer, print_id), plan in plans.items():
        if (printer, print_id) not in kept:     # a finished print: the plan the ledger rows still tell
            if all(r["state"] in settlement.FINAL for r in plan["rows"]):
                out.rebuilt.add((printer, print_id))    # the database keeps none for it: not compared
            out.file(f"state/printers/{printer}/usage/settle-{print_id}.json", js(plan))
    for (printer, month), content in months.items():
        out.file(f"state/printers/{printer}/usage/{month}.xml", statexml.dumps("usage", content))
    for printer, root in klipper.items():
        out.file(f"state/printers/{printer}/usage.xml", xml(root))


# ---------------------------------------------------------------- writers: events and the Hub's side stores

def _event(row: dict, prefix: str = "") -> dict:
    """An audit.event or audit.condition row as the event store's own record."""
    from ...events import schema

    at = row[prefix + "at"]
    ev = {"id": row["event_id" if prefix else "id"], "at": iso(at), "kind": row[prefix + "kind"],
          "severity": row[prefix + "severity"], "data": dict(zip(row["value_names"], row["value_values"])),
          "subject": {k: row[f"subject_{k}"] for k in ("type", "id", "name")},
          "actor": {k: row[f"actor_{k}"] for k in ("type", "id", "name")}, "condition": None}
    if prefix:
        ev["condition"] = {"key": row["key"], "state": row["state"]}
    else:
        if row["condition_key"] is not None:
            ev["condition"] = {"key": row["condition_key"], "state": row["condition_state"]}
        ev["undo_of"] = row["undo_of"]
        if row["hash"] is not None:
            ev["prev_hash"] = bytes(row["prev_hash"]).hex() or schema.ZERO_HASH
            ev["entry_hash"] = bytes(row["hash"]).hex()
    return ev


def _shortened(ev: dict) -> bool:
    """The import shortened a party's id or name of this chained event, so its hash no longer fits what is kept."""
    from ...events import schema
    from ...import_adapters import events as adapter

    texts = [ev[party][key] for party in ("subject", "actor") for key in ("id", "name")]
    return any(len(t) == adapter.PARTY_MAX and t.endswith("...") for t in texts) \
        and schema.chain_hash(ev["prev_hash"], schema.chain_payload(ev)) != ev["entry_hash"]


def _readable(element: ET.Element) -> bool:
    """HOME's event files can hold this element as it is, without a chain hash."""
    from ...import_adapters import events as adapter

    try:
        adapter._check_chain(adapter._fields(element), {})
    except adapter._Bad:
        return False
    return True


def _w_events(data: Data, out: Out) -> None:
    """The events up to the move as they were, and those since it without a chain hash. HOME shows the latter; one that
    HOME would take for a damaged record (a security event without its hash) stays in native/ only."""
    from ...events import schema

    months: dict[str, list[bytes]] = {}     # "YYYY-MM.xml" -> its event elements
    newest = None                           # the last chained event the files hold
    for row in data.rows("audit.event", "id"):
        ev = _event(row)
        if row["chain_version"] == 1:
            element = schema._element(ev)
            if "entry_hash" in ev:
                newest = ev
                if _shortened(ev):
                    out.shortened.append(ev["id"])
        else:
            ev.pop("prev_hash", None)
            ev.pop("entry_hash", None)
            element = schema._element(ev)
            if not _readable(element):
                out.only_native += 1
                continue
            out.unchained.append(ev["id"])
        months.setdefault(f"{ev['at'][:7]}.xml", []).append(schema._dump(element))
    for name, events in months.items():
        if not schema._MONTH.match(name):
            raise ExportRefused("the event store's month file name changed")
        out.file(f"state/events/{name}", b'<events version="1">\n' + b"\n".join(events) + b"\n</events>\n")
    if newest is not None:
        out.file(f"state/events/{schema.CHAIN_FILE}", xml(ET.Element(
            "chain", version=schema.VERSION, id=str(newest["id"]), hash=newest["entry_hash"])))


def _w_notes(data: Data, out: Out) -> None:
    starts = data.rows("audit.chain_start", "kind")
    if starts:
        root = ET.Element("chain-start")
        for row in starts:
            ET.SubElement(root, "kind", {"name": row["kind"], "from": str(row["from_id"])})
        out.file("state/events/chain-start.xml", xml(root))
    targets = data.rows("audit.siem_target", "last_id")
    if targets:         # one file cursor for both: the one furthest behind, so nothing is skipped
        row = targets[0]
        attrs = {"last": row["last_id"], "failures": row["failures"], "gaps": row["gaps"],
                 "anchored": row["anchored_id"] or 0, "anchor-event": row["anchor_event_id"] or 0,
                 "stuck": row["stuck_id"] or 0, "stuck-n": row["stuck_n"], "error": row["last_error"] or ""}
        out.file("state/events/siem-cursor.xml", xml(ET.Element("siem-cursor", {k: str(v) for k, v in attrs.items()})))


def _w_head(data: Data, out: Out) -> None:
    for row in data.rows("audit.chain_head"):
        if row["last_id"]:
            out.file("state/events/next-id", f"{row['last_id'] + 1}\n".encode("ascii"))
            out.file("state/events/high-water", f"{row['last_id']}\n".encode("ascii"))


def _w_conditions(data: Data, out: Out) -> None:
    from ...events import schema

    rows = data.rows("audit.condition", "event_id, key")
    if rows:
        root = ET.Element("conditions", version=schema.VERSION)
        root.extend(schema._element(_event(row, "event_")) for row in rows)
        out.file("state/events/conditions.xml", schema._dump(root) + b"\n")


def _w_clients(data: Data, out: Out) -> None:
    from ... import inventory_api_clients as clients

    for row in data.rows("ops.api_client_list"):
        root = ET.Element("clients", **({"bind": row["bind"]} if row["bind"] else {}))
        for item in row["clients"]:
            ET.SubElement(root, "client", address=item["address"], name=item["name"], role=item["role"])
        out.file(f"etc/{clients.FILE_NAME}", xml(root), mode=0o644)


def _w_storage(data: Data, out: Out) -> None:
    for row in data.rows("ops.storage_layout"):
        for key, name in (("xml", "storage.xml"), ("unreadable", "storage.xml.unreadable")):
            if key in row["document"]:
                out.file(f"state/{name}", row["document"][key].encode("utf-8"))


def _w_follows(data: Data, out: Out) -> None:
    lines: dict[str, list] = {}     # file name -> its queued changes, in order
    for row in data.rows("ops.follow_queue", "id"):
        name = "klipper-follow-queue" + (".work" if row["batch_id"] is not None else "")
        lines.setdefault(name, []).append(f"{row['change']} {row['printer_id']}\n")
    for name, found in lines.items():
        out.file(f"backups/{name}", "".join(found).encode("utf-8"))


def _by_authority(table: str, name: str) -> Callable:
    def write(data: Data, out: Out) -> None:
        found = {row["authority"]: row["document"] for row in data.rows(table, "authority")}
        if found:
            out.file(f"state/{name}", js(found))
    return write


def _w_shopping(data: Data, out: Out) -> None:
    found: dict = {}        # authority -> {filament: policy}
    for row in data.rows("ops.shopping_policy", "authority, filament_id"):
        found.setdefault(row["authority"], {})[row["filament_id"]] = row["data"]
    if found:
        out.file("state/shopping-list.json", js(found))


def _w_currency(data: Data, out: Out) -> None:
    for row in data.rows("ops.price_currency"):
        out.file(f"state/cost-currency-{row['authority_sha256']}.json",
                 js({"version": 1, "currency": row["currency"]}))


def _sqlite(table: str, file: str, name: str, schema: str, columns: tuple, convert: Callable) -> Callable:
    def write(data: Data, out: Out) -> None:
        rows = data.rows(table, columns[0])
        if rows:
            with out.database(file) as db:
                db.execute(sql.SQL("CREATE TABLE {} {}").format(sql.Identifier(name), sql.SQL(schema)).as_string(None))
                db.executemany(_insert(name, columns),
                               [convert(row) for row in rows])
    return write


def _w_drill(data: Data, out: Out) -> None:
    for row in data.rows("ops.drill_result"):
        root = ET.Element("enterprise-drill", ok="true" if row["ok"] else "false", at=exact(row["at"]),
                          duration_s=repr(row["duration_s"]), failures_in_a_row=str(row["failures_in_a_row"]),
                          reason=row["reason"])
        removed = ET.SubElement(root, "removed-by-never-wider")
        for name, count in row["removed_by_never_wider"].items():
            ET.SubElement(removed, "table", name=name, count=str(count))
        out.file("etc/enterprise/last-drill.xml", xml(root))


# ---------------------------------------------------------------- writers: operational state

def _w_rules(data: Data, out: Out) -> None:
    # `reason` stays out: the older program does not know it.
    for row in data.rows("ops.rule_cursor"):
        pending = [{k: r[k] for k in ("rule", "event_id", "action", "arguments", "status", "definition",
                                      "event_digest") if r[k] is not None}
                   for r in data.rows("ops.rule_intent", "event_id, rule")]
        out.file("state/operational-rules.json", js({"version": 1, "cursor": row["event_id"], "pending": pending}))


def _w_telemetry(data: Data, out: Out) -> None:
    """The index with full pages for all but the last rows, as telemetry_pages.unpack reads it."""
    from ... import telemetry_pages

    samples = [{"metric": r["metric"], "source": r["source"], "value": r["value"], "at": sec(r["at"]),
                **({"observation": r["observation"]} if r["observation"] is not None else {})}
               for r in data.rows("monitoring.sample", "at, metric, source")]
    days: dict = {}
    for r in data.rows("monitoring.observation_day", "utc_day, source"):
        bucket = {k: r[k] for k in ("metric", "samples", "valid", "minimum", "maximum")}
        bucket.update({k: sec(r[k]) for k in ("first_received", "last_received")})
        bucket.update(r["projection"] or {})
        days.setdefault(str(r["utc_day"]), {})[r["source"]] = bucket
    cursors = {r["source"]: [r["epoch"], r["sequence"]] for r in data.rows("monitoring.observation_cursor", "source")}
    evidence: dict = {}
    for r in data.rows("monitoring.projection_evidence", "utc_day, source, epoch, sequence, receiver"):
        evidence.setdefault((r["utc_day"], r["source"]), []).append(r)
    for (day, source), rows in evidence.items():
        from ... import telemetry_projection_pages as projection

        bucket = days.get(str(day), {}).get(source)
        if bucket is None:
            raise ExportRefused("projection evidence without its observation day")
        copy = bucket.setdefault("projection_copy", 0)
        page = []
        for r in rows:
            item = {k: r[k] for k in projection.FIELDS if k != "observed_at_estimate" and r.get(k) is not None}
            item.update(observed_at_estimate=sec(r["observed_at"]), received_at=sec(r["received_at"]))
            page.append(item)
        name = f"telemetry-history.json.projection-{day}-{hashlib.sha256(source.encode()).hexdigest()}-{copy}"
        out.file(f"state/{name}", js(page))
    if not (samples or days or cursors):
        return
    full = len(samples) // telemetry_pages.PAGE
    if full > telemetry_pages.SLOTS:
        raise ExportRefused("more telemetry samples than the history file holds")
    for slot in range(full):
        out.file(f"state/telemetry-history.json.page-{slot:02d}",
                 js(samples[slot * telemetry_pages.PAGE:(slot + 1) * telemetry_pages.PAGE]))
    out.file("state/telemetry-history.json", js({
        "version": 2, "pages": [[slot, 0] for slot in range(full)], "tail": samples[full * telemetry_pages.PAGE:],
        "observation_days": days, "observation_cursors": cursors}))


def _record(row: dict, names, times=()) -> dict:
    return {**{k: row[k] for k in names}, **{k: None if row[k] is None else exact(row[k]) for k in times}}


def _w_sensors(data: Data, out: Out) -> None:
    found: dict = {}
    for r in data.rows("monitoring.sensor_binding", "device, revision"):
        found.setdefault(r["device"], []).append({
            k: (exact(v) if k == "effective_at" else v) for k, v in r.items() if v is not None})
    if found:
        out.file("state/environment/sensors.json", js(found))


def _w_batteries(data: Data, out: Out) -> None:
    found = {}
    for r in data.rows("monitoring.battery_state", "device"):
        record = {"sequence": r["sequence"], "epoch": r["epoch"], "low": r["low"], "reported_at": sec(r["reported_at"]),
                  "policy": r["policy"], "last_low_at": sec(r["last_low_at"]), "pending": r["pending_incident"]}
        found[r["device"]] = {k: v for k, v in record.items() if v is not None}
    if found:
        out.file("state/environment/battery.json", js(found))


def _scoped_name(folder: str, scope: str, authority: str) -> str:
    return f"state/environment/{folder}/{hashlib.sha256(f'{scope}:{authority}'.encode()).hexdigest()}.json"


def _w_drying(data: Data, out: Out) -> None:
    found: dict = {}
    for r in data.rows("monitoring.drying_session", "scope, authority, id"):
        record = {k: v for k, v in r.items() if k not in ("scope", "authority") and v is not None}
        record.update({k: exact(r[k]) for k in ("started_at", "ended_at") if r[k] is not None})
        found.setdefault((r["scope"], r["authority"]), {})[r["id"]] = record
    for (scope, authority), sessions in found.items():
        out.file(_scoped_name("drying", scope, authority), js(sessions))


def _w_policies(data: Data, out: Out) -> None:
    for r in data.rows("monitoring.environment_policy", "scope, authority"):
        out.file(_scoped_name("policies", r["scope"], r["authority"]), js(r["document"]))


def _w_alerts(data: Data, out: Out) -> None:
    from ... import alerts

    for r in data.rows("monitoring.alert_settings"):
        out.file(f"state/{alerts.FILE}", alerts.to_xml(r["document"]))


def _w_schedules(data: Data, out: Out) -> None:
    for r in data.rows("monitoring.alert_schedule", "user_ref"):
        out.file(f"state/alert-schedule-{r['user_ref']}.json", js({"version": 1, "schedule": r["schedule"]}))


def _w_digests(data: Data, out: Out) -> None:
    users = {}
    for r in data.rows("ops.digest_schedule", "user_ref"):
        spec = {"cadence": r["cadence"], "quiet": r["quiet"], "since": sec(r["since"]),
                "period": None if r["period"] is None else str(r["period"]),
                "start": None if r["start_date"] is None else str(r["start_date"]), "inbox": r["inbox_ref"]}
        users[r["user_ref"]] = {k: v for k, v in spec.items() if v is not None}
    if users:
        out.file("state/workshop-digests.json", js({"version": 1, "users": users}))


def _w_maintenance(data: Data, out: Out) -> None:
    tasks = {r["task_key"]: {"revision": r["revision"], "attempted_at": sec(r["attempted_at"])}
             for r in data.rows("ops.maintenance_attempt", "task_key")}
    if tasks:
        out.file("state/maintenance-schedule.json", js({"version": 1, "tasks": tasks}))


def _w_care(data: Data, out: Out) -> None:
    for r in data.rows("printer.care_record", "printer_id"):
        pid = r["printer_id"]
        state = {**r["document"], "printer": pid, "version": 1, "completions": [], "downtime": [], "failures": {},
                 "capability_history": []}
        for entry in data.rows("printer.care_entry", "printer_id, kind, at, entry_id"):
            if entry["printer_id"] != pid:
                continue
            if entry["kind"] == "failure":
                state["failures"][entry["entry_id"]] = entry["body"]
            else:
                field = {"completion": "completions", "downtime": "downtime",
                         "capability": "capability_history"}[entry["kind"]]
                state[field].append(entry["body"])
        history: dict = {}
        for reading in data.rows("printer.care_meter_reading", "printer_id, unit, at, source"):
            if reading["printer_id"] == pid:
                history.setdefault(reading["unit"], []).append(
                    {k: reading[k] for k in ("at", "total", "source")})
        if history:
            state["meter_history"] = {unit: {"version": 1, "printer": pid, "unit": unit, "readings": rows}
                                      for unit, rows in history.items()}
        out.file(f"state/printer-care/{hashlib.sha256(pid.encode()).hexdigest()}.json", js(state))


def _w_observed(data: Data, out: Out) -> None:
    found: dict = {}
    for r in data.rows("printer.observed_interval", "printer_ref, started_at"):
        found.setdefault(r["printer_ref"], {"version": 1, "intervals": []})["intervals"].append(
            [r["started_at"], r["ended_at"], r["state"]])
    for r in data.rows("printer.observed_total", "printer_ref"):
        found.setdefault(r["printer_ref"], {"version": 1, "intervals": []})["busy_seconds"] = r["busy_seconds"]
    for ref, content in found.items():
        out.file(f"state/printer-observations/{ref}.json", js(content))


def _w_assurance(data: Data, out: Out) -> None:
    for r in data.rows("ops.assurance_setting"):
        samples = [s["document"] for s in data.rows("ops.assurance_sample", "bucket")]
        out.file("state/operations-assurance.json", js({"enabled": r["enabled"], "samples": samples}))


def _w_barriers(data: Data, out: Out) -> None:
    for r in data.rows("ops.command_barrier", "printer_ref"):
        out.file(f"state/work-admission/command-{r['printer_ref']}.json", js(r["wall"]))
        if r["mark"] is not None:
            out.file(f"state/work-admission/command-{r['printer_ref']}.mark.json",
                     js({"wall": r["wall"], "mark": r["mark"]}))


def _w_printer_state(data: Data, out: Out) -> None:
    for r in data.rows("ops.printer_maintenance_request"):
        out.file("state/printer-maintenance-request.json", js(r["requested_at"]))
    published = data.rows("ops.printer_maintenance_publication")
    printers = {r["printer_id"]: {k: r[k] for k in ("family", "state", "online", "observed", "mark")}
                for r in data.rows("ops.printer_maintenance_status", "printer_id")}
    if published or printers:
        head = published[0] if published else {"sampled": None, "sampled_mark": None}
        out.file("state/printer-maintenance-status.json", js({
            "sampled": head["sampled"], "sampled_mark": head["sampled_mark"], "printers": printers}))


def _nothing(data: Data, out: Out) -> None:
    """A store that is not carried (NOT_CARRIED)."""


WRITERS: dict[tuple[str, ...], Callable[[Data, Out], None]] = {     # registry entry (its codes) -> its writer
    ("I01",): _w_inventory, ("I02",): _w_meta, ("I03",): _w_observations, ("I05",): _w_identities,
    ("I16", "I15"): _w_reports, ("I22", "I23", "I24", "I25", "I26", "I27", "I28"): _w_usage,
    ("O01",): _w_events, ("O04b",): _w_notes, ("O02", "M11"): _w_head, ("O03", "M10"): _w_conditions,
    ("I06",): _w_clients, ("I08",): _w_storage, ("I18", "I19"): _w_follows,
    ("M13",): _by_authority("ops.equivalence_policy", "inventory-equivalence.json"),
    ("M14",): _by_authority("ops.recall_list", "inventory-recalls.json"),
    ("M15",): _sqlite("ops.health_acknowledged", "state/inventory-health.sqlite3", "acknowledged",
                      "(authority TEXT, evidence TEXT, PRIMARY KEY(authority, evidence))", ("authority", "evidence"),
                      lambda r: (r["authority"], r["evidence"])),
    ("M19",): _sqlite("ops.inventory_preference", "state/inventory-preferences.sqlite3", "preferences",
                      "(scope TEXT, authority TEXT, data TEXT, PRIMARY KEY(scope,authority))",
                      ("scope", "authority", "data"), lambda r: (r["scope"], r["authority"], json.dumps(r["data"]))),
    ("M20",): _w_shopping, ("M21",): _w_currency, ("E13a",): _w_drill,
    ("O06",): _w_rules, ("O07", "O08"): _w_telemetry, ("O09",): _nothing,    # O09 is written with O07
    ("O10",): _w_sensors, ("O11",): _w_batteries, ("O12",): _w_drying, ("O13",): _w_policies, ("O14",): _w_alerts,
    ("O15",): _w_schedules, ("O23",): _w_digests, ("O24",): _w_maintenance, ("O25",): _w_care,
    ("O26",): _w_observed, ("O27",): _w_assurance, ("O28",): _w_barriers, ("O29",): _w_printer_state,
    ("O16", "C34"): _w_push, ("O20", "O21"): _w_hooks, ("O22",): _w_share, ("O42",): _w_pm,
    ("C02",): _w_live, ("C04", "M18"): _w_builds, ("C10", "C09"): _w_library, ("O40",): _w_artifacts,
    ("O41a",): _nothing,
    ("C12",): _w_hub, ("C13",): _w_devices, ("C14",): _nothing, ("C16",): _w_bindings, ("C15",): _w_requests,
    ("C17", "C18"): _w_readers, ("C19",): _w_config, ("C21",): _w_pins, ("C36",): _w_layouts, ("S04",): _w_printers,
    ("C01",): _w_lines, ("C03", "C05", "C06", "C07", "C08"): _w_documents, ("C11",): _w_local_library,
    ("I30",): _w_saves, ("S10",): _w_stamps, ("S12",): _w_orders, ("S13",): _w_failed, ("S14",): _w_pending,
    ("S15",): _w_history, ("M03",): _w_slot_maps, ("M04",): _w_offers, ("M05",): _w_mapping, ("M07",): _w_rename,
    ("M08",): _w_snapshots, ("M26",): _w_detections, ("M27",): _w_klipper_maps,
    ("M12",): _hub_document("firstrun", "firstrun.xml", _firstrun),
    ("M16",): _hub_document("languages", "languages.xml", _languages),
    ("M22",): _hub_document("voice", "voice.xml", _voice),
    ("O17", "C35"): _secret_file("O17", "web/vapid.pem"), ("S08",): _secret_file("S08", "etc/anthropic_key"),
    ("S09",): _secret_file("S09", "etc/local_intake_token"), ("S26",): _secret_file("S26", "etc/github_token"),
    ("C29",): _w_oauth,
}
ORDER_FIRST = (("I05",),)       # written before what names an inventory identity
HUB_DOCUMENTS = {"M12": "firstrun", "M16": "languages", "M22": "voice"}     # store -> its ops.hub_document row
SECRET_STORES = {"O16": "O16", "O20": "O20", "O42": "O42", "C15": "C15", "S04": "S04", "O17": "O17", "S08": "S08",
                 "S09": "S09", "S26": "S26", "C29": "C29"}     # registry code -> store in ops.sealed_secret


def source_of(folder: Path, siem_targets: tuple[str, ...] | None = None) -> core.Source:
    """The export folder as the import adapters read a Hub; `siem_targets`: the SIEM targets that Hub has configured."""
    return core.Source(*(Path(folder) / name for name in ROOTS), siem_targets=siem_targets)


# ---------------------------------------------------------------- the check of what was written
