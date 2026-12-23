"""The writers of the reverse export for delivery, print files, devices, printers, profiles, intake and the sealed
secrets (`reverse_export_writers` lists every writer)."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from xml.sax.saxutils import quoteattr

from psycopg import sql

from .reverse_export_files import (
    ExportRefused, iso, sec, js, xml, Data, Out,
)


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


def _chunks(data: Data, digest: str, whole) -> Iterator[bytes]:
    """One artifact's bytes, a piece at a time (never all of them in memory), each added to the hash `whole`."""
    query = "SELECT data FROM production.artifact_chunk WHERE digest = %s ORDER BY seq"
    for (piece,) in data.connection.cursor().stream(query, (digest,)):
        whole.update(piece)
        yield bytes(piece)


def _w_artifacts(data: Data, out: Out) -> None:
    for r in data.rows("production.artifact_blob", "digest"):
        whole = hashlib.sha256()
        out.file(f"state/production/artifacts/{r['digest']}", _chunks(data, r["digest"], whole))
        if whole.hexdigest() != r["digest"]:
            raise ExportRefused("a stored artifact's bytes do not match its digest")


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
    """The finished saves of before the move as the records they came from: a row with a spool is a save of one spool
    with its tag; an ended row (spool 0) holds how the save ended, "removed" being a record that was already gone."""
    from ...inventory import save_records as records

    removed = []        # the keys that go back into the list of removed records
    for r in data.rows("inventory.save_intent", "save_id", "producer = 'import'"):
        key = r["save_id"]
        rec = {"version": records.VERSION, "phase": records.CLOSED, "key": key, "save": key, "authority": "",
               "digest": r["request_digest"], "at": iso(r["created_at"]), "batch": "", "refusal": "",
               "outcome": "saved", "why": "", "tag": "linked" if r["link_state"] == "linked" else "refused",
               "uid": r["pending_uid"], "actor": {}, "total": 1, "stamp": int(sec(r["created_at"])), "looks": 0,
               "keep_sealed": r["keep_sealed"], "lined": True, "audited": True, "exact": {}, "filaments": {},
               "history": None, "recorded": "done", "result": {}, "placed": [], "events": []}
        if r["spool_id"]:
            rec["rows"] = [{"number": 1, "id": r["spool_id"], "registered": r["spool_registered"]}]
        else:
            was = json.loads(r["spool_registered"])
            if was["ended"] == records.REMOVED_RECORD:
                removed.append(key)
                continue
            rec.update(outcome=was["ended"], authority=was["authority"], rows=was["rows"], total=was["total"],
                       refusal=was["refusal"], tag="none", uid="")
        out.file(f"state/{records.FOLDER}/{key}.xml", records.render(rec))
    if removed:
        out.file(f"state/{records.FOLDER}/{records.FINISHED}", "".join(f"{key}\n" for key in removed).encode("ascii"))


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
    query = sql.SQL("SELECT n, jpeg FROM {} WHERE {} = %s ORDER BY n").format(sql.Identifier(*table.split(".")),
                                                                             sql.Identifier(column))
    for n, jpeg in data.connection.execute(query, (value,)).fetchall():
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
