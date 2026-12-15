"""Explicit local enrollment of a quiesced inventory authority."""
from contextlib import closing, nullcontext
import hashlib
import json
from pathlib import Path
import sqlite3
import ssl

from ... import config, datastore_mode, inventory_identity, output
from ...backup.policy import native_db
from ...cli import context
from ...enterprise.store import StoreError, admin_ops
from ...inventory_backends import configured_client
from ...inventory_database import NativeInventory, verify_import
from ...inventory_port import inventory_provider
from ...inventory_client import InventoryError
from . import service


def _markers(rows):
    result = {}
    for row in rows:
        spool = row.get("id")
        marker = row.get("registered")
        if type(spool) is not int or spool < 1 or spool in result or not isinstance(marker, str) or not marker.strip():
            raise ValueError("Every captured spool needs a distinct ID and a registration marker.")
        result[spool] = marker
    return result


def verify(cfg, snapshot_file, fingerprint=None):
    backend = cfg.get("inventory_backend", "spoolman")
    if backend not in {"spoolman", "native"}:
        raise ValueError("This production writer has no inventory conformance record.")
    if backend == "native":
        datastore_mode.guard_store("I01", native_db())
    origin = inventory_identity.authority_id(cfg)
    with Path(snapshot_file).open("rb") as stream:
        capture = json.load(stream)
    if not isinstance(capture, dict) or set(capture) != {"vendors","filaments","spools"} or not all(
            isinstance(rows, list) and all(isinstance(row, dict) for row in rows) for rows in capture.values()):
        raise ValueError("Use a released quiesced inventory capture.")
    if backend == "native":
        database = native_db()
        datastore_mode.guard_store("I01", database)
        uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            verify_import(db, **capture)
            staged = NativeInventory(db)
            db.execute("BEGIN")
            expected={"spools":staged.list_spools(archived=True),"vendors":staged.list_vendors(),"filaments":staged.list_filaments()}
    else:
        expected=capture
    client=configured_client(cfg)
    port = inventory_provider(client)
    if backend=="native":
        from ...native_inventory_service import _store_identity
        proof=client.get("info?writer_authority=true")
        datastore_mode.guard_store("I01", database)
        if proof!={"store":_store_identity(database),"writer_cas":[fingerprint]}:
            raise ValueError("The selected service does not attest the reviewed database and running remote writer CA.")
    spools = port.list_spools(archived=True)
    if any(inventory_identity.observation(s).get("inventory_authority") != origin for s in spools):
        raise ValueError("Selected inventory returned another dataset.")
    if _markers(spools) != _markers(capture["spools"]):
        raise ValueError("Selected inventory spool IDs or registration markers differ from the capture.")
    for name, actual in (("vendors",port.list_vendors()),("filaments",port.list_filaments()),("spools",spools)):
        def canonical(rows):
            return json.dumps(sorted(rows,key=lambda r:r["id"]),sort_keys=True,allow_nan=False)
        if canonical(expected[name]) != canonical(actual):
            raise ValueError("The selected inventory differs from the quiesced capture.")
    digest = hashlib.sha256(json.dumps(capture,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    if origin != inventory_identity.authority_id(config.load()):
        raise ValueError("Configured writer changed during review.")
    return backend, origin, digest


def activate(cur, expected, backend, origin, digest, ca_fingerprint=None, custody=None):
    cur.execute("SELECT singleton FROM production.control WHERE singleton FOR UPDATE")
    cur.execute("SELECT generation,authority_id,snapshot_digest,verified FROM production.inventory_authority WHERE singleton")
    prior = cur.fetchone()
    if (prior[0] if prior else 0) != expected:
        raise ValueError("Inventory generation changed; review the selected writer again.")
    if prior and prior[1:] == (origin,digest,True):
        cur.execute("SELECT ca_fingerprint,custody_reference FROM production.inventory_epoch_review WHERE generation=%s",(expected,))
        if cur.fetchone() == (ca_fingerprint,custody):
            return expected
    cur.execute("INSERT INTO production.inventory_epoch_review(generation,previous_authority,authority_id,backend,"
                "snapshot_digest,writer_trust,ca_fingerprint,custody_reference) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (expected+1,prior[1] if prior else None,origin,backend,digest,
                 "dedicated_ca_all_spools" if backend=="native" else "source_writer",ca_fingerprint,custody))
    cur.execute("SELECT printer_id FROM production.printer_guard ORDER BY printer_id FOR UPDATE")
    cur.execute("UPDATE production.readiness SET invalidated_at=clock_timestamp() WHERE consumed_at IS NULL AND invalidated_at IS NULL")
    cur.execute("UPDATE production.material_reservation SET state='uncertain' WHERE state='held'")
    cur.execute("INSERT INTO production.inventory_authority(authority_id,backend,generation,snapshot_digest) VALUES(%s,%s,%s,%s) "
                "ON CONFLICT(singleton) DO UPDATE SET authority_id=excluded.authority_id,backend=excluded.backend,"
                "generation=excluded.generation,snapshot_digest=excluded.snapshot_digest,reviewed_at=clock_timestamp(),verified=true",
                (origin,backend,expected+1,digest))
    return expected+1


def command(args):
    if not context._require_root():
        return 1
    cfg = service.require_capability("core", during_drain=True)
    if not service.capability_enabled("manual_execution", cfg, during_drain=True):
        output.error("Inventory authority enrollment requires manual execution.")
        return 1
    from ... import work_admission
    try:
        if args.snapshot is None:
            if args.expected_generation is not None or args.writers_quiesced or args.accept_all_spool_ca or args.client_ca or args.custody_reference:
                raise ValueError("To enroll a writer, supply its snapshot and expected generation.")
            with admin_ops.open_owner_connection() as conn:
                row = conn.execute("SELECT backend,generation,verified FROM production.inventory_authority WHERE singleton").fetchone()
            print(json.dumps({"backend": row[0] if row else None, "generation": row[1] if row else 0,
                              "verified": row[2] if row else False}))
            return 0
        if not args.writers_quiesced or args.expected_generation is None or args.expected_generation < 0:
            raise ValueError("Confirm all writers are quiesced and supply the expected production generation.")
        custody, fingerprint = None, None
        if cfg.get("inventory_backend") == "native":
            custody=(args.custody_reference or "").strip()
            if not args.accept_all_spool_ca or not args.client_ca or not 1 <= len(custody) <= 256 or not custody.isprintable():
                raise ValueError("Supply the dedicated client CA, its custody reference, and confirm all-spool writer trust.")
            with Path(args.client_ca).open("r",encoding="ascii") as cert:
                pem=cert.read(65537)
            if len(pem)>65536 or pem.count("BEGIN CERTIFICATE")!=1 or "PRIVATE KEY" in pem:
                raise ValueError("Supply one public PEM CA certificate.")
            ssl.create_default_context(cadata=pem)
            fingerprint=hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
        elif args.accept_all_spool_ca or args.client_ca or args.custody_reference:
            raise ValueError("Dedicated-CA options apply to native remote writers.")
        if fingerprint:
            datastore_mode.guard_store("I01", native_db())
        lease = work_admission.lease(work_admission.inventory_lock(native_db()), exclusive=True) if fingerprint else nullcontext()
        with lease:
            backend, origin, digest = verify(cfg,args.snapshot,fingerprint)
            with admin_ops.open_owner_connection() as conn, conn.transaction(), conn.cursor() as cur:
                if backend == "native":
                    datastore_mode.guard_store("I01", native_db())
                generation = activate(cur,args.expected_generation,backend,origin,digest,fingerprint,custody)
    except (OSError, ValueError, KeyError, sqlite3.Error, StoreError, InventoryError, work_admission.WorkBusy) as exc:
        refused = datastore_mode.refusal_from(exc)
        if refused is not None:
            raise refused from exc
        output.error(str(exc) if isinstance(exc, ValueError) else "Inventory authority could not be verified.")
        return 1
    print(json.dumps({"backend":backend,"generation":generation,"verified":True}))
    return 0
