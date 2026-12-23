"""The reverse export of a converted Hub (T07-3, plan DB-01-T07 5.6): the database as the files HOME reads.

`export` writes a new folder: `etc`, `state`, `web`, `inventory` and `backups` in the form the import adapters read, one
JSON file for every database table under `native`, a verified encrypted backup under `backup` and a signed report last.
The database, the mode, the seals and the archive are only read.

Nothing is left out silently. Every registry entry has a writer in `WRITERS`, or a reason in `NOT_CARRIED`. What was
written is read again with the import adapters and every row is looked up in the database by the import's own
comparison (`conversion_validate`); a row that is not there, or a count that differs, refuses the export. A column a
legacy file has no place for is named in `LOSSY`; its value is in the table's JSON file."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

from ... import hostlayout
from ... import datastore_mode as dm
from ...import_adapters import core
from ...inventory import import_rows
from . import conversion_import as ci
from . import conversion_validate as cv
from . import import_registry

REPORT = "export-report.json"                   # written last: a folder without it is unfinished
SIGNATURE = "export-report.sig"                 # the report's Ed25519 signature, written just before it gets its name
MARKER = "UNFINISHED"                           # there from the first write until the report has its name
REPORT_VERSION = 1                              # raised when the report's fields change
NATIVE_VERSION = 1                              # schema version of the files under native/
ROOTS = ("etc", "state", "web", "inventory", "backups")    # the source folders, as core.Source names them
NATIVE = "native"                               # one JSON file for each database table
BACKUP = "backup"                               # the verified encrypted backup
SIGNING_KEY = "export-signing.key"              # the private key's name, beside the mode record (root only)
TRUST_DIR = Path("/etc/spoolwarden-export-trust")    # the public key: outside every path a purge removes
TRUST_NAME = "export.pub"                       # the public key's file in it
SPARE_BYTES = 256 * 1024 * 1024                 # asked for beyond the estimate of what will be written
SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")    # PostgreSQL's own
SECRET_COLUMNS = ("value_enc", "password_hash", "token_enc", "secret_enc", "private_key_enc")  # never in native/
FORBIDDEN_TARGETS = ("/etc", "/var/lib", "/var/backups", "/opt", "/usr", "/boot", "/proc", "/sys", "/dev", "/run")   # no export there, below or above
USERS = {"state": hostlayout.HUB_USER, "web": hostlayout.WEB_USER, "inventory": hostlayout.INVENTORY_USER,
         "backups": hostlayout.HUB_USER}        # who owns a root's files on a Hub; etc stays root's

NOT_CARRIED = {     # store -> why the legacy files hold nothing for it
    "C14": "pairing codes are kept only as keyed hashes and last minutes: issue new ones",
    "O41a": "unfinished uploads are never carried",
}
LOSSY = {           # table -> columns a legacy file has no place for, so they are not compared
    "inventory.usage_entry": ("print_row", "run", "attempt", "used_before", "event_published", "event_material",
                              "undone_at"),
    "audit.chain_head": ("chain_id", "chain_hash", "pruned_below", "pruned_anchor_hash"),
    "audit.siem_target": ("last_id", "failures", "gaps", "anchored_at", "anchored_id", "anchor_event_id",
                          "retry_at", "stuck_id", "stuck_n", "last_error"),
    "delivery.webhook_rule": ("position",),
    "delivery.pm_webhook_seen": ("seen_at",),
    "ops.follow_queue": ("id", "batch_id"),
    "intake.read_stamp": ("id",),
    "devices.station_request": ("row_id",),
    "profiles.line_invalid": ("seq",),
    "inventory.save_intent": ("dataset_generation",),
}
NO_COUNT = ("audit.siem_target", "audit.chain_head", "ops.inventory_selection", "devices.pairing_invite",
            "devices.pairing_spent_code")       # row counts the files do not decide
DB_EVENT = "chain_version = 1"                  # events the file chain can hold; later ones are only in native/


class ExportRefused(Exception):
    """Why there is no export. The text names no stored value."""


def _step(name: str) -> None:
    """A place a test can stop the export at."""


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sec(value: datetime | None) -> float | None:
    return None if value is None else value.timestamp()


def js(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=1) + "\n").encode("utf-8")


def xml(root: ET.Element) -> bytes:
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


# ---------------------------------------------------------------- the database and the folder

class Data:
    """The database as the export reads it: one repeatable-read transaction on the owner's connection."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection        # the owner's connection, inside the reading transaction
        self.selection_epochs: dict = {}    # selection key -> identity, filled by the I05 writer

    def rows(self, table: str, order: str = "", where: str = "") -> list[dict]:
        from psycopg import sql

        query = sql.SQL("SELECT * FROM {}").format(ci._identifier(table))
        if where:
            query += sql.SQL(" WHERE " + where)
        if order:
            query += sql.SQL(" ORDER BY " + order)
        cursor = self.connection.execute(query)
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def secrets(self, store: str) -> dict[str, str]:
        from .. import secrets_store

        found = self.connection.execute("SELECT key, value_enc FROM ops.sealed_secret WHERE store = %s ORDER BY key",
                                        (store,)).fetchall()
        return {key: secrets_store.decrypt_secret(f"sealed:{store}:{key}", value) for key, value in found}


class Out:
    """The export folder. Files are new, 0600 unless said otherwise, and owned as the live root's files are."""

    def __init__(self, top: Path, owners: dict[str, tuple[int, int]]) -> None:
        self.top = top              # the export folder
        self.owners = owners        # root name -> (uid, gid); empty when not root

    def _own(self, path: Path) -> None:
        owner = self.owners.get(path.relative_to(self.top).parts[0])
        if owner is not None:
            os.chown(path, *owner)

    def folder(self, relative: str) -> Path:
        path = self.top
        for part in relative.split("/"):
            if part in ("", ".", ".."):
                raise ExportRefused("a stored name is not a file name")
            path = path / part
            if not path.is_dir():
                path.mkdir(mode=0o700)
                self._own(path)
        return path

    def file(self, relative: str, data: bytes, *, mode: int = 0o600, when: datetime | float | None = None) -> Path:
        parent, _, name = relative.rpartition("/")
        if "\\" in relative or name in ("", ".", ".."):
            raise ExportRefused("a stored name is not a file name")
        path = (self.folder(parent) if parent else self.top) / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(path, mode)
        if parent:
            self._own(path)
        if when is not None:
            self.touch(path, when)
        return path

    def touch(self, path: Path, when: datetime | float) -> None:
        stamp = when.timestamp() if isinstance(when, datetime) else when
        os.utime(path, (stamp, stamp))

    @contextlib.contextmanager
    def database(self, relative: str) -> Iterator[sqlite3.Connection]:
        """A new SQLite file, closed and committed after the block."""
        path = self.file(relative, b"")
        with closing(sqlite3.connect(path)) as db:
            yield db
            db.commit()


# ---------------------------------------------------------------- writers: inventory

def _w_inventory(data: Data, out: Out) -> None:
    from ...inventory_database import _SCHEMA as schema

    with out.database("inventory/inventory.db") as db:
        for statement in schema:
            db.execute(statement)
        for table, columns in (("vendor", ("id", "payload")), ("filament", ("id", "vendor_id", "payload")),
                               ("spool", ("id", "filament_id", "payload"))):
            for row in data.rows(f"inventory.{table}", "id"):
                db.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                           [row[c] for c in columns])
            sequence = data.connection.execute("SELECT pg_get_serial_sequence(%s, 'id')",
                                               (f"inventory.{table}",)).fetchone()[0]
            last, called = data.connection.execute(f"SELECT last_value, is_called FROM {sequence}").fetchone()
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
            db.execute(f"INSERT INTO field VALUES ({', '.join('?' * len(columns))})", [row[c] for c in columns])
        for row in data.rows("inventory.setting", "key"):
            db.execute("INSERT INTO setting VALUES (?, ?)", (row["key"], row["value"]))
        db.execute(f"PRAGMA user_version={inventory_meta.USER_VERSION}")


def _w_observations(data: Data, out: Out) -> None:
    tare, rating = data.rows("inventory.tare_v1", "authority, spool, registered"), data.rows("inventory.rating_v1",
                                                                                           "added")
    if not tare and not rating:
        return
    with out.database("state/inventory-observations.sqlite3") as db:
        for table, columns, rows in (("tare_v1", tuple(import_rows._TARE_COLUMNS), tare),
                                     ("rating_v1", tuple(import_rows._RATING_COLUMNS), rating)):
            keys = "authority, spool, registered" if table == "tare_v1" else "authority, entry"
            db.execute(f"CREATE TABLE {table} ({', '.join(columns)}, PRIMARY KEY ({keys}))")
            for row in rows:
                db.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(columns))})", [row[c] for c in columns])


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
                         js({"state": row["credit_state"], "identity": {}}))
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
    from ...profiles import statexml

    for (printer, print_id), plan in plans.items():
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


def _w_events(data: Data, out: Out) -> None:
    from ...events import schema

    months: dict[str, list[bytes]] = {}     # "YYYY-MM.xml" -> its event elements
    newest = None                           # the last chained event the files hold
    for row in data.rows("audit.event", "id", DB_EVENT):
        ev = _event(row)
        months.setdefault(f"{ev['at'][:7]}.xml", []).append(schema._dump(schema._element(ev)))
        if "entry_hash" in ev:
            newest = ev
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
                db.execute(f"CREATE TABLE {name} {schema}")
                db.executemany(f"INSERT INTO {name} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                               [convert(row) for row in rows])
    return write


def _w_drill(data: Data, out: Out) -> None:
    for row in data.rows("ops.drill_result"):
        root = ET.Element("enterprise-drill", ok="true" if row["ok"] else "false", at=iso(row["at"]),
                          duration_s=repr(row["duration_s"]), failures_in_a_row=str(row["failures_in_a_row"]),
                          reason=row["reason"])
        removed = ET.SubElement(root, "removed-by-never-wider")
        for name, count in row["removed_by_never_wider"].items():
            ET.SubElement(removed, "table", name=name, count=str(count))
        out.file("etc/enterprise/last-drill.xml", xml(root))


# ---------------------------------------------------------------- writers: operational state

def _w_rules(data: Data, out: Out) -> None:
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
    return {**{k: row[k] for k in names}, **{k: None if row[k] is None else iso(row[k]) for k in times}}


def _w_sensors(data: Data, out: Out) -> None:
    found: dict = {}
    for r in data.rows("monitoring.sensor_binding", "device, revision"):
        found.setdefault(r["device"], []).append({
            k: (iso(v) if k == "effective_at" else v) for k, v in r.items() if v is not None})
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
        record.update({k: iso(r[k]) for k in ("started_at", "ended_at") if r[k] is not None})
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


# ---------------------------------------------------------------- writers: delivery and payloads

def _w_push(data: Data, out: Out) -> None:
    rows, secrets = data.rows("delivery.push_subscription", "created_at, endpoint_sha256"), data.secrets("O16")
    if not rows:
        return
    root = ET.Element("push", version="2")
    for r in rows:
        info = json.loads(secrets[r["endpoint_sha256"]])
        attrs = {"endpoint": info["endpoint"], **info["keys"], "created": repr(sec(r["created_at"]))}
        if r["lang"] is not None:
            attrs["lang"] = r["lang"]
        element = ET.SubElement(root, "sub", attrs)
        if r["delivery"]:
            ET.SubElement(element, "delivery").text = json.dumps(r["delivery"], separators=(",", ":"))
    out.file("web/push.xml", xml(root))


def _w_hooks(data: Data, out: Out) -> None:
    rules, secrets = data.rows("delivery.webhook_rule", "id"), data.secrets("O20")
    if not rules:
        return
    with out.database("state/webhook-delivery.sqlite3") as db:
        db.execute("CREATE TABLE rules (id TEXT PRIMARY KEY, version INTEGER, url TEXT, private_ip TEXT, kinds TEXT, "
                   "enabled INTEGER, signing_key TEXT, enterprise INTEGER, issuer BLOB)")
        db.execute("CREATE TABLE deliveries (id TEXT PRIMARY KEY, rule TEXT, version INTEGER, event_id INTEGER, "
                   "kind TEXT, stamp TEXT, fingerprint TEXT, state TEXT, attempts INTEGER, due REAL)")
        for r in rules:
            db.execute("INSERT INTO rules VALUES (?,?,?,?,?,?,?,?,?)", (
                r["id"], r["version"], r["url"], r["private_ip"], json.dumps(r["kinds"]), int(r["enabled"]),
                secrets[r["id"]], int(r["enterprise"]), None if r["issuer"] is None else bytes(r["issuer"])))
        for r in data.rows("delivery.webhook_delivery", "due, id"):
            db.execute("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?,?,?)", (
                *(r[k] for k in ("id", "rule", "version", "event_id", "kind", "stamp", "fingerprint", "state",
                                 "attempts")), sec(r["due"])))


def _w_share(data: Data, out: Out) -> None:
    for r in data.rows("delivery.share_state", "record_id"):
        state: dict = {"entries": r["entries"]}
        if r["failed_reason"] is not None or r["failed_at"] is not None:
            state["failed"] = {"reason": r["failed_reason"], "at": r["failed_at"]}
        out.file(f"state/intake-history/{r['record_id']}/share.json", js(state))


def _w_pm(data: Data, out: Out) -> None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    subscriptions = data.rows("delivery.pm_webhook_subscription", "created_at, id")
    queued = data.rows("delivery.pm_webhook_delivery", "created_at, delivery_id")
    dropped = data.rows("delivery.pm_webhook_dropped", "owner_id")
    seen = data.rows("delivery.pm_webhook_seen", "owner_id, seen_at, idempotency_key")
    egress = data.rows("delivery.pm_webhook_egress", "address")
    if not (subscriptions or queued or dropped or seen or egress):
        return
    key, secrets = os.urandom(32), data.secrets("O42")
    state: dict = {"subscriptions": {}, "queue": [], "dead_letter_queue": [], "dropped_by_owner": {
        r["owner_id"]: r["dropped"] for r in dropped}, "seen_idempotency_by_owner": {},
        "egress_allowlist": [r["address"] for r in egress]}
    for r in subscriptions:
        record = {**r, "created_at": sec(r["created_at"]), "revoked_at": sec(r["revoked_at"])}
        if r["id"] in secrets:
            nonce = os.urandom(12)
            sealed = nonce + AESGCM(key).encrypt(nonce, secrets[r["id"]].encode("utf-8"), r["id"].encode("utf-8"))
            record["secret_sealed"] = base64.b64encode(sealed).decode("ascii")
        state["subscriptions"][r["id"]] = record
    for r in queued:
        record = {k: v for k, v in r.items() if k != "lease_until"}
        record.update(created_at=sec(r["created_at"]), next_attempt_at=sec(r["next_attempt_at"]),
                      claim_until=sec(r["lease_until"]), failed_at=sec(r["failed_at"]))
        state["dead_letter_queue" if r["status"] == "dead_letter" else "queue"].append(record)
    for r in seen:
        state["seen_idempotency_by_owner"].setdefault(r["owner_id"], []).append(r["idempotency_key"])
    out.file("state/print-management/webhooks.json", js(state), when=max((r["seen_at"] for r in seen), default=None))
    out.file("state/print-management/webhooks.key", base64.b64encode(key) + b"\n")


def _w_live(data: Data, out: Out) -> None:
    trees = {"user": "user", "orca/user": "orca/user", "orca/system": "orca/system"}
    for r in data.rows("profiles.live_file", "tree, rel_path"):
        out.file(f"state/profiles/live/{trees[r['tree']]}/{r['rel_path']}", bytes(r["content"]))
    for r in data.rows("profiles.live_system_file", "rel_path"):
        out.file(f"state/profiles/live/system/{r['rel_path']}", bytes(r["content"]))
    for r in data.rows("profiles.live_meta"):
        out.file("state/profiles/live/meta.json", js(r["body"]), when=r["updated_at"])


def _w_builds(data: Data, out: Out) -> None:
    for r in data.rows("profiles.build", "stamp"):
        folder = f"state/profiles/builds/{r['stamp']}"
        out.folder(folder + ("/orca" if r["has_orca"] else ""))
        names = set()
        for table in ("profiles.build_file", "profiles.build_held"):
            held = table.endswith("held")
            for item in data.rows(table, "stamp, tree, name"):
                if item["stamp"] != r["stamp"]:
                    continue
                relative = "/".join(p for p in ("held" if held else "", item["tree"], item["name"]) if p)
                names.add(relative)
                out.file(f"{folder}/{relative}", bytes(item["content"]))
        if not names & {"BUILD.json", "BUILD.xml"}:
            out.file(f"{folder}/BUILD.json", js(r["manifest"]))
        if r["slicer"] and not names & {"SLICER.json", "SLICER.xml"}:
            out.file(f"{folder}/SLICER.json", js(r["slicer"]))


def _w_library(data: Data, out: Out) -> None:
    root = "state/library"
    for r in data.rows("profiles.library_version", "dir"):
        out.file(f"{root}/versions/{r['dir']}/index.json", bytes(r["index_doc"]))
    for r in data.rows("profiles.library_entry", "dir, path"):
        out.file(f"{root}/versions/{r['dir']}/{r['path']}", bytes(r["content"]))
    for r in data.rows("profiles.library_control", "name"):
        body = dict(r["body"])
        if r["name"] in ("current", "previous"):
            body.pop("index_sha256", None)
        out.file(f"{root}/{r['name']}.json", js(body), when=r["updated_at"])


def _w_artifacts(data: Data, out: Out) -> None:
    for r in data.rows("production.artifact_blob", "digest"):
        found = data.connection.execute("SELECT data FROM production.artifact_chunk WHERE digest = %s ORDER BY seq",
                                        (r["digest"],)).fetchall()
        content = b"".join(bytes(piece) for (piece,) in found)
        if hashlib.sha256(content).hexdigest() != r["digest"]:
            raise ExportRefused("a stored artifact's bytes do not match its digest")
        out.file(f"state/production/artifacts/{r['digest']}", content)


# ---------------------------------------------------------------- writers: devices, printers, profiles

def _w_hub(data: Data, out: Out) -> None:
    for r in data.rows("devices.hub"):
        out.file("state/pairing_hub_id.xml", js({"id": r["hub_id"]}))


def _w_devices(data: Data, out: Out) -> None:
    from ...import_adapters.devices import DEVICE_TEXT, DEVICE_TIMES

    found = []
    for r in data.rows("devices.paired_device", "paired_at, device_id"):
        record = dict(r["body"])
        record.update({k: r[c] for k, c in DEVICE_TEXT.items() if r[c] is not None})
        record.update({k: sec(r[c]) for k, c in DEVICE_TIMES.items() if r[c] is not None})
        found.append(record)
    if found:
        out.file("state/devices.json", js(found))


def _w_bindings(data: Data, out: Out) -> None:
    found = [{"session": r["session_hash"], "device": r["device_id"], "at": sec(r["verified_at"])}
             for r in data.rows("devices.pc_sync_binding", "verified_at, session_hash")]
    if found:
        out.file("state/pc-sync-bindings.json", js(found))


def _w_requests(data: Data, out: Out) -> None:
    rows, secrets, found = data.rows("devices.station_request", "row_id"), data.secrets("C15"), []
    for r in rows:
        record = dict(r["body"])
        for field in ("secret", "token"):
            if f"{r['row_id']}:{field}" in secrets:
                record[field] = secrets[f"{r['row_id']}:{field}"]
        found.append(record)
    if found:
        out.file("state/station-requests.json", js(found))


def _w_readers(data: Data, out: Out) -> None:
    from ... import reader_tokens

    counter = data.rows("devices.reader_token_counter")
    if counter:
        tokens = [{"id": r["token_id"], "name": r["name"], "sha256": r["token_sha256"], "created": r["created_at"]}
                  for r in data.rows("devices.reader_token", "token_id")]
        out.file("state/web/reader_tokens", reader_tokens.render_tokens(tokens, counter[0]["next_id"]), mode=0o644)
    seen = {r["token_id"]: {"build": r["build"], "last_seen": r["last_seen"]}
            for r in data.rows("devices.reader_seen", "token_id")}
    if seen:
        out.file("state/reader-seen", reader_tokens.SeenStore._render(seen))


def _w_config(data: Data, out: Out) -> None:
    from ... import reader_config

    rows = data.rows("devices.reader_config", "token_id")
    if not rows:
        return
    root = ET.Element("reader-config", version=reader_config.VERSION)
    for r in rows:
        element = ET.SubElement(root, "reader", {
            "id": r["token_id"], "config-version": str(r["config_version"]),
            "ota-now": "1" if r["ota_now"] else "0", "reboot-now": "1" if r["reboot_now"] else "0"})
        for name, value in sorted(r["settings"].items()):
            ET.SubElement(element, "setting", id=name, value=reader_config._encode_value(value))
    out.file("state/reader-config.xml", xml(root))


def _w_pins(data: Data, out: Out) -> None:
    rows = data.rows("devices.endpoint_pin", "kind, key")
    if rows:
        root = ET.Element("pins")
        for r in rows:
            ET.SubElement(root, "pin", kind=r["kind"], key=r["key"], fp=r["fingerprint"])
        out.file("state/pins.xml", xml(root))


def _w_layouts(data: Data, out: Out) -> None:
    rows = data.rows("devices.overview_layout", "account_hash")
    if rows:
        with out.database("state/overview-layout.sqlite3") as db:
            db.execute("CREATE TABLE layouts (account TEXT PRIMARY KEY, widgets TEXT NOT NULL)")
            db.executemany("INSERT INTO layouts VALUES (?, ?)",
                           [(r["account_hash"], json.dumps(r["widgets"])) for r in rows])


def _w_printers(data: Data, out: Out) -> None:
    from ...bridge import registry

    rows, secrets = data.rows("printer.registry", "seq"), data.secrets("S04")
    if rows:
        printers = {}
        for r in rows:
            pid = r["printer_id"]
            own = {k: secrets[f"{pid}:{k}"] for k in ("access_code", "api_key") if f"{pid}:{k}" in secrets}
            printers[pid] = registry.Printer(serial=pid, family=r["family"], **r["body"], **own)
        out.file("state/printers.xml", registry._to_xml(printers))


def _w_lines(data: Data, out: Out) -> None:
    lines = [r["body"] for r in data.rows("profiles.line", "line_id")]
    lines += [json.loads(r["raw"]) for r in data.rows("profiles.line_invalid", "seq")]
    if lines:
        out.file("state/profiles/lines.json", js({"version": 1, "lines": lines}))


def _w_documents(data: Data, out: Out) -> None:
    from ...import_adapters.devices import DOCUMENTS

    files = {name: file for _code, file, name in DOCUMENTS}
    for r in data.rows("profiles.document", "name"):
        body = r["body"]
        if r["name"] == "restore_deleted":
            out.file("state/profiles/restore-deleted", b"", when=body["at"])
        elif r["name"] == "rebuild_request":
            out.file("state/profiles/rebuild-request", js(body), when=body["at"])
        else:
            out.file(f"state/profiles/{files[r['name']]}", js(body))


def _w_local_library(data: Data, out: Out) -> None:
    for r in data.rows("profiles.library_local_entry", "entry_id"):
        vendor, _, product = r["entry_id"].partition("--")
        out.file(f"state/library-local/{vendor}/{product}.json", js(r["body"]))


# ---------------------------------------------------------------- writers: intake, printers' small files, secrets

def _w_saves(data: Data, out: Out) -> None:
    from ...inventory import save_records as records

    for r in data.rows("inventory.save_intent", "save_id", "producer = 'import'"):
        key = r["save_id"]
        rec = {"version": records.VERSION, "phase": records.CLOSED, "key": key, "save": key, "authority": "",
               "digest": r["request_digest"], "at": iso(r["created_at"]), "batch": "", "refusal": "",
               "outcome": "saved", "why": "", "tag": "linked" if r["link_state"] == "linked" else "refused",
               "uid": r["pending_uid"], "actor": {}, "total": 1, "stamp": int(sec(r["created_at"])), "looks": 0,
               "keep_sealed": r["keep_sealed"], "lined": True, "audited": True, "exact": {}, "filaments": {},
               "history": None, "recorded": "done", "result": {}, "placed": [],
               "rows": [{"number": 1, "id": r["spool_id"], "registered": r["spool_registered"]}], "events": []}
        out.file(f"state/{records.FOLDER}/{key}.xml", records.render(rec))


def _w_stamps(data: Data, out: Out) -> None:
    found = [{k: v for k, v in (("t", sec(r["taken_at"])), ("ticket", r["ticket_hash"]), ("device", r["device"]))
              if v is not None} for r in data.rows("intake.read_stamp", "id")]
    if found:
        out.file("state/reads.json", js(found))


def _w_orders(data: Data, out: Out) -> None:
    from ... import orders_import

    found = [orders_import._from_row(r) for r in data.rows("intake.order_line", "imported_at, id")]
    if found:
        out.file("state/orders.json", js(found))


def _photos(data: Data, out: Out, table: str, column: str, value: str, folder: str) -> None:
    for n, jpeg in data.connection.execute(f"SELECT n, jpeg FROM {table} WHERE {column} = %s ORDER BY n",
                                           (value,)).fetchall():
        out.file(f"{folder}/photo{n}.jpg", bytes(jpeg))


def _w_failed(data: Data, out: Out) -> None:
    for r in data.rows("intake.failed_read", "read_id", "holder = 'hub'"):
        folder = f"state/failed/{r['read_id']}"
        out.file(f"{folder}/meta.json", js({"hint": r["hint"], "tag_uid": r["tag_uid"]}))
        _photos(data, out, "intake.failed_read_photo", "read_id", r["read_id"], folder)
        out.touch(out.top / folder, r["created_at"])


def _w_pending(data: Data, out: Out) -> None:
    for r in data.rows("intake.pending_read", "read_id"):
        folder = f"state/intake-history/pending/{r['read_id']}"
        out.file(f"{folder}/read.json", js(r["body"]))
        _photos(data, out, "intake.pending_read_photo", "read_id", r["read_id"], folder)
        out.touch(out.top / folder, r["created_at"])


def _w_history(data: Data, out: Out) -> None:
    for r in data.rows("intake.history_record", "published_at, record_id"):
        folder = f"state/intake-history/{r['record_id']}"
        out.file(f"{folder}/record.json", js(r["body"]))
        out.file(f"{folder}/made", repr(sec(r["published_at"])).encode("ascii"))
        _photos(data, out, "intake.history_photo", "record_id", r["record_id"], folder)


def _w_slot_maps(data: Data, out: Out) -> None:
    for r in data.rows("printer.slot_map", "serial"):
        doc = dict(r["doc"])
        order = doc.pop("slot_order", [])
        if "slots" in doc:
            doc["slots"] = {k: doc["slots"][k] for k in order if k in doc["slots"]}
        out.file(f"state/printers/{r['serial']}/slotmap.json", js(doc))


def _w_offers(data: Data, out: Out) -> None:
    for r in data.rows("printer.manual_map_offer", "serial"):
        out.file(f"state/printers/{r['serial']}/manual-map-offered", b"yes\n" if r["share"] else b"no\n")


def _w_mapping(data: Data, out: Out) -> None:
    for r in data.rows("printer.mapping_status", "serial"):
        doc = dict(r["doc"])
        saved = doc.pop("saved_at", None)
        out.file(f"state/printers/{r['serial']}/mapping.json", js(doc), when=saved)


def _w_snapshots(data: Data, out: Out) -> None:
    for r in data.rows("printer.slot_snapshot", "serial"):
        doc = None if r["corrupt"] else {**r["doc"], **({"kind": r["kind"]} if r["kind"] else {})}
        out.file(f"state/printers/{r['serial']}/slottest-snapshot.json", b"{" if doc is None else js(doc),
                 when=r["saved_at"])


def _w_detections(data: Data, out: Out) -> None:
    for r in data.rows("printer.klipper_detection", "serial"):
        root = ET.Element("detected", model=r["model_key"], system=r["system_key"],
                          verified="true" if r["verified"] else "false", hostname=r["hostname"])
        for reason in r["reasons"]:
            ET.SubElement(root, "reason").text = reason
        out.file(f"state/printers/{r['serial']}/detected.xml", xml(root))


def _w_klipper_maps(data: Data, out: Out) -> None:
    for r in data.rows("printer.klipper_slot_map", "serial"):
        root = ET.Element("slot-map")
        for label, entry in r["entries"].items():
            ET.SubElement(root, "slot", label=label, **entry)
        out.file(f"state/printers/{r['serial']}/slot-map.xml", xml(root))


def _w_rename(data: Data, out: Out) -> None:
    for r in data.rows("printer.slot_rename_intent"):
        out.file("state/printer-slot-rename.json", b"{" if r["unreadable"] else js(r["doc"]))


def _hub_document(name: str, file: str, render: Callable[[dict], bytes]) -> Callable:
    def write(data: Data, out: Out) -> None:
        for r in data.rows("ops.hub_document"):
            if r["name"] == name:
                out.file(f"state/{file}", b"<" if r["unreadable"] else render(r["doc"]))
    return write


def _firstrun(doc: dict) -> bytes:
    from ... import firstrun
    return firstrun._to_xml(firstrun._from_doc(doc)).encode("utf-8")


def _languages(doc: dict) -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<language_state version="1" hub={quoteattr(doc["hub"])} '
            f'removed={quoteattr(",".join(doc["removed"]))}/>\n').encode("utf-8")


def _voice(doc: dict) -> bytes:
    from ... import voice_state
    return voice_state._to_xml(doc).encode("utf-8")


def _secret_file(store: str, relative: str) -> Callable:
    def write(data: Data, out: Out) -> None:
        for key, value in data.secrets(store).items():
            if key:
                raise ExportRefused(f"store {store} holds more than one secret")
            out.file(relative, value.encode("utf-8"))
    return write


def _w_oauth(data: Data, out: Out) -> None:
    secrets = data.secrets("C29")
    state: dict = {}
    for r in data.rows("devices.connector_client", "client_id"):
        entry = dict(r["metadata"])
        if r["client_id"] in secrets:
            entry["client_secret"] = secrets[r["client_id"]]
        state.setdefault("clients", {})[r["client_id"]] = entry
    kinds = {"code": "codes", "access": "access", "refresh": "refresh", "used": "used"}
    for r in data.rows("devices.connector_token", "token_hash"):
        state.setdefault(kinds[r["kind"]], {})[r["token_hash"]] = r["body"]
    if state:
        out.file("web/oauth.json", js(state))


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


def source_of(folder: Path) -> core.Source:
    """The export folder as the import adapters read a Hub."""
    return core.Source(*(Path(folder) / name for name in ROOTS))


# ---------------------------------------------------------------- the check of what was written

def _count(data: Data, table: str, adapter: core.Adapter) -> int:
    from psycopg import sql

    query = sql.SQL("SELECT count(*) FROM {}").format(ci._identifier(table))
    if table == "ops.sealed_secret":
        query += sql.SQL(" WHERE store = {}").format(sql.Literal(SECRET_STORES[adapter.codes[0]]))
    elif table == "ops.hub_document":
        query += sql.SQL(" WHERE name = {}").format(sql.Literal(HUB_DOCUMENTS[adapter.codes[0]]))
    elif table == "audit.event":
        query += sql.SQL(" WHERE " + DB_EVENT)
    elif table == "inventory.save_intent":
        query += sql.SQL(" WHERE producer = 'import'")
    elif table == "intake.failed_read":
        query += sql.SQL(" WHERE holder = 'hub'")
    elif table == "intake.failed_read_photo":
        query += sql.SQL(" WHERE holder = 'hub'")
    return data.connection.execute(query).fetchone()[0]


def compare(data: Data, folder: Path, adapters=import_registry.ADAPTERS) -> dict[str, dict]:
    """Read the export with the import adapters and look every row up in the database. {codes: {"rows": {table: n},
    "digest": ...}}; ExportRefused naming the stores and tables that differ."""
    tables, faults, found = cv._Tables(data.connection), [], {}
    source = source_of(folder)
    requests = [r["row_id"] for r in data.rows("devices.station_request", "row_id")]
    for adapter in adapters:
        name, counts = " ".join(adapter.codes), {t: 0 for t in adapter.tables}
        result = core.run(adapter, source)
        for refused in result.refused:
            if refused.code not in NOT_CARRIED and not _expected(refused):
                faults.append(f"{name}: {refused.place}: {refused.reason}")
        for row in result.rows:
            counts[row.table] += 1
            if row.table == ci.IDENTITY_TABLE:
                continue
            if core.SECRET_COLUMN in row.values:
                key = row.values["key"]
                if row.values["store"] == "C15":        # filed under the database's row number
                    number, _, field = key.partition(":")
                    key = f"{requests[int(number) - 1]}:{field}"
                if data.secrets(row.values["store"]).get(key) != row.values[core.SECRET_COLUMN]:
                    faults.append(f"{name}: a secret differs or is missing")
                continue
            values = {k: v for k, v in row.values.items() if k not in LOSSY.get(row.table, ())}
            if values and not tables.has(row.table, values, values):
                faults.append(f"{name}: a row of {row.table} is not in the database as exported")
        for table, n in counts.items():
            if table not in NO_COUNT and (there := _count(data, table, adapter)) != n:
                faults.append(f"{name}: {table} holds {there} rows, the export {n}")
        found[name] = {"rows": counts, "digest": result.digest}
    stores = set(SECRET_STORES.values())
    for (store,) in data.connection.execute("SELECT DISTINCT store FROM ops.sealed_secret").fetchall():
        if store not in stores:
            faults.append(f"secrets of store {store} have no legacy form")
    if faults:
        raise ExportRefused("the export does not match the database: " + "; ".join(sorted(set(faults))[:20]))
    return found


def _expected(refused: core.Refused) -> bool:
    """What an adapter says of a faithful copy too: a record the database holds as unreadable, and a folder that has
    a share state and no history record (the row counts still find a record that was left out)."""
    from ...import_adapters import intake

    return refused.reason == intake.CORRUPT or (refused.code == "S15" and refused.reason == intake.NO_NOTE) or (refused.code == "I30" and "30 days" in refused.reason) or (
        refused.code == "O02" and "not recorded as a prune" in refused.reason)


def check_registry(adapters=import_registry.ADAPTERS) -> None:
    """ExportRefused when a registry entry has no writer: never a silent gap."""
    missing = [" ".join(a.codes) for a in adapters if a.codes not in WRITERS]
    nothing = [" ".join(codes) for codes, write in WRITERS.items()
               if write is _nothing and codes != ("O09",) and codes[0] not in NOT_CARRIED]
    if missing or nothing:
        raise ExportRefused("no reverse form for: " + ", ".join(missing + nothing))


# ---------------------------------------------------------------- the database's tables as JSON

def native(data: Data, out: Out) -> dict[str, int]:
    """One versioned JSON file for every table: what no legacy file holds is here. Sealed values and password hashes
    are never written; the file names the columns it leaves out."""
    tables = data.connection.execute(
        "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND n.nspname <> ALL(%s) ORDER BY 1, 2",
        (list(SYSTEM_SCHEMAS),)).fetchall()
    written = {}
    for schema, name in tables:
        table = f"{schema}.{name}"
        if table == "ops.sealed_secret":
            continue        # secrets leave only in the legacy files
        rows = data.rows(table)
        omitted = sorted({c for row in rows for c in row if c in SECRET_COLUMNS})
        body = {"schema_version": NATIVE_VERSION, "table": table, "omitted_columns": omitted,
                "rows": [{k: ci._encode(_plain(v)) for k, v in row.items() if k not in omitted} for row in rows]}
        out.file(f"{NATIVE}/{table}.json", js(body))
        written[table] = len(rows)
    return written


def _plain(value: Any) -> Any:
    """A column value `ci._encode` and JSON can take."""
    if isinstance(value, memoryview):
        return bytes(value)
    if value is None or isinstance(value, (bool, int, float, str, bytes, datetime, dict, list, tuple)):
        return value
    return str(value)


# ---------------------------------------------------------------- the report and its signature

def public_path() -> Path:
    return TRUST_DIR / TRUST_NAME


def signing_key(private: Path, public: Path):
    """The installation's export key, made on first use: the private half root's alone, the public half outside every
    path a purge removes. The public file is what a check trusts."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    try:
        raw = private.read_bytes()
    except FileNotFoundError:
        raw = Ed25519PrivateKey.generate().private_bytes_raw()
        fd = os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            os.fsync(handle.fileno())
    key = Ed25519PrivateKey.from_private_bytes(raw)
    public.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    half = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    temporary = public.with_name(public.name + ".new")
    temporary.write_bytes(half)
    os.chmod(temporary, 0o644)
    os.replace(temporary, public)
    return key


def _sha(path: Path) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def listing(folder: Path) -> dict[str, dict]:
    """{relative path: size, sha256, mode, uid, gid} of every file of the export but the report's own."""
    found = {}
    for top, folders, files in os.walk(folder):
        folders.sort()
        for name in sorted(files + [f for f in folders if os.path.islink(os.path.join(top, f))]):
            path = Path(top) / name
            relative = path.relative_to(folder).as_posix()
            if relative in (REPORT, SIGNATURE, MARKER, REPORT + ".new"):
                continue
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                found[relative] = {"size": -1, "sha256": "", "mode": 0, "uid": info.st_uid, "gid": info.st_gid}
                continue
            found[relative] = {"size": info.st_size, "sha256": _sha(path), "mode": stat.S_IMODE(info.st_mode),
                               "uid": info.st_uid, "gid": info.st_gid}
    return found


def check(folder: Path, public: Path | None = None, cutover_id: str | None = None) -> dict:
    """The report of a finished export whose every file is as listed; ExportRefused otherwise. `public`: the trusted
    public key (never one from the folder). `cutover_id`: the installation the report must be of."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    folder, public = Path(folder), Path(public or public_path())
    if os.path.lexists(folder / MARKER) or not (folder / REPORT).is_file():
        raise ExportRefused(f"{folder} is not a finished export")
    try:
        raw, signature = (folder / REPORT).read_bytes(), (folder / SIGNATURE).read_bytes()
        Ed25519PublicKey.from_public_bytes(public.read_bytes()).verify(signature, raw)
    except (OSError, ValueError, InvalidSignature):
        raise ExportRefused("the report's signature does not fit this installation's export key") from None
    report = json.loads(raw)
    if report.get("report_version") != REPORT_VERSION:
        raise ExportRefused("the report is of another version")
    if cutover_id is not None and report.get("cutover_id") != cutover_id:
        raise ExportRefused("the report is of another installation")
    now, listed = listing(folder), report["files"]
    wrong = [f"missing: {p}" for p in sorted(set(listed) - set(now))]
    wrong += [f"added: {p}" for p in sorted(set(now) - set(listed))]
    wrong += [f"changed: {p}" for p in sorted(set(now) & set(listed))
              if (now[p]["size"], now[p]["sha256"]) != (listed[p]["size"], listed[p]["sha256"])]
    if wrong:
        raise ExportRefused("the export is not as its report says: " + "; ".join(wrong[:20]))
    return report


# ---------------------------------------------------------------- the target and the run

def target(folder: Path, forbidden=FORBIDDEN_TARGETS, owner: int = 0) -> Path:
    """The folder to write into: new, or empty and `owner`'s alone, with no folder on the way that another user can
    change, and on none of the program's own folders."""
    folder = Path(os.path.abspath(folder))
    if Path(os.path.realpath(folder)) != folder:
        raise ExportRefused(f"{folder} goes through a link")
    for root in forbidden:
        if folder == Path(root) or Path(root) in folder.parents or folder in Path(root).parents:
            raise ExportRefused(f"{folder} is on the system's or the program's own folders ({root})")
    for parent in folder.parents:
        info = os.lstat(parent) if os.path.lexists(parent) else None
        if info is None:
            continue
        open_to_others = info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
        if info.st_uid not in (0, owner) or open_to_others:
            raise ExportRefused(f"another user can change {parent}")
    if os.path.lexists(folder):
        info = os.lstat(folder)
        if not stat.S_ISDIR(info.st_mode):
            raise ExportRefused(f"{folder} is not a folder")
        if os.path.lexists(folder / MARKER):
            raise ExportRefused(f"{folder} holds an unfinished export: remove it, then run this again")
        if os.listdir(folder):
            raise ExportRefused(f"{folder} is not empty")
        if info.st_uid != owner or info.st_mode & 0o077:
            raise ExportRefused(f"{folder} must be {'root' if owner == 0 else 'this user'}'s alone (mode 0700)")
    elif not folder.parent.is_dir():
        raise ExportRefused(f"{folder.parent} is not there")
    return folder


def needed_bytes(data: Data, source: core.Source) -> int:
    """About what the export takes: the database twice (files and JSON), the backup and the settings."""
    size = data.connection.execute("SELECT pg_database_size(current_database())").fetchone()[0]
    settings = sum(p.stat().st_size for p in Path(source.etc).rglob("*") if p.is_file())
    return 3 * size + 2 * settings + SPARE_BYTES


def _settings(source: core.Source, out: Out) -> None:
    """The settings folder's own files (config.xml, certificates): they stay files on a converted Hub. Sealed
    sources, the Enterprise folder and what a writer makes are left to the writers."""
    top = Path(source.etc)
    taken = {"enterprise", "anthropic_key", "local_intake_token", "github_token", "inventory-api-clients.xml"}
    for folder, folders, files in os.walk(top):
        folders[:] = sorted(f for f in folders if not (Path(folder) == top and f in taken)
                            and not f.endswith(dm.SEAL_SUFFIX))
        for name in sorted(files):
            path = Path(folder) / name
            info = os.lstat(path)
            if (Path(folder) == top and name in taken) or name.endswith(dm.SEAL_SUFFIX) \
                    or not stat.S_ISREG(info.st_mode):
                continue
            out.file(f"etc/{path.relative_to(top).as_posix()}", path.read_bytes(),
                     mode=stat.S_IMODE(info.st_mode) & 0o755, when=info.st_mtime)


def _owners() -> dict[str, tuple[int, int]]:
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return {}
    import pwd

    found = {}
    for root, user in USERS.items():
        try:
            entry = pwd.getpwnam(user)
        except KeyError:
            continue
        found[root] = (entry.pw_uid, entry.pw_gid)
    return found


def write_files(data: Data, out: Out, live: core.Source, adapters=import_registry.ADAPTERS) -> dict:
    """The legacy files, checked against the database, and the JSON tables. Returns the report's `stores` and
    `tables`."""
    check_registry(adapters)
    for root in ROOTS:
        out.folder(root)
    _settings(live, out)
    for adapter in sorted(adapters, key=lambda a: a.codes not in ORDER_FIRST):
        _step("write " + adapter.codes[0])
        WRITERS[adapter.codes](data, out)
    _step("check")
    stores = compare(data, out.top, adapters)
    _step("native")
    return {"stores": stores, "tables": native(data, out)}


def export(folder: Path, connection: Any, live: core.Source, *, backup: Callable[[Path], Path], private: Path,
           public: Path, forbidden=FORBIDDEN_TARGETS, owner: int = 0, say: Callable[[str], None] = print) -> dict:
    """Write the export into `folder`. The caller holds the transition lock and has stopped the writers. `backup(dir)`
    writes a verified encrypted backup into `dir` and returns it. Nothing outside `folder` changes but the signing
    key, made on first use. Returns the report."""
    folder = target(folder, forbidden, owner)
    data = Data(connection)
    identity = connection.execute("SELECT cutover_id FROM sw_meta.datastore_singleton").fetchone()
    if identity is None:
        raise ExportRefused("the database holds no conversion record")
    check_registry()
    free = shutil.disk_usage(folder if folder.exists() else folder.parent).free
    need = needed_bytes(data, live)
    if free < need:
        raise ExportRefused(f"not enough free space: about {need // 2**20} MB are needed, {free // 2**20} MB are free")
    connection.rollback()
    folder.mkdir(mode=0o700, exist_ok=True)
    out = Out(folder, _owners())
    out.file(MARKER, b"This export is not finished. Remove the folder and run the command again.\n")
    say("Writing a verified encrypted backup first.")
    out.folder(BACKUP)
    _step("backup")
    archive = backup(folder / BACKUP)
    say("Writing the files.")
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        snapshot = connection.execute("SELECT pg_current_snapshot()::text, now()").fetchone()
        written = write_files(data, out, live)
    report = {"report_version": REPORT_VERSION, "registry_version": import_registry.REGISTRY_VERSION,
              "cutover_id": str(identity[0]), "snapshot": snapshot[0], "written_at": iso(snapshot[1]),
              "folder": str(folder), "backup": archive.relative_to(folder).as_posix(), **written,
              "not_carried": {**NOT_CARRIED, **{t: "columns " + ", ".join(c) for t, c in LOSSY.items()}},
              "files": listing(folder)}
    raw = js(report)
    _step("sign")
    out.file(SIGNATURE, signing_key(private, public).sign(raw))
    out.file(REPORT + ".new", raw)
    _step("publish")
    os.replace(folder / (REPORT + ".new"), folder / REPORT)
    (folder / MARKER).unlink()
    fd = os.open(folder, os.O_RDONLY) if os.name == "posix" else None
    if fd is not None:
        os.fsync(fd)
        os.close(fd)
    return report
