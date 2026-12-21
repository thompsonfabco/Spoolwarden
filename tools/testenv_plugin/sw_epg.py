"""The shared filled ENTERPRISE_PG fixture (reports/w01-db-test-plan.md, "Needed before testing", point 1).

`epg`, `epg_hub` and `epg_web` give one test database that ran the real migrations, holds at least one row in every
table of the moved stores (migrations 0041 to 0061), and is bound to a host record of its own, so the product reads
ENTERPRISE_PG. They differ in the login only: `epg` has every role (trust), `epg_hub` the Hub account's peer login and
`epg_web` the web account's (both Linux and not as root, else skipped). Secrets are sealed under the fixed test key in
SPOOLWARDEN_SECRETS_KEY; a test of the units' real key setup removes that variable and makes its own."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Iterator

import pytest

from sw_pg import PgCluster, _import_psycopg

TEST_KEY = "A" * 43 + "="                    # the master key of the filled database
CUTOVER_ID = "0" * 31 + "1"                  # the binding's identity
_HEX = hashlib.sha256(b"epg").hexdigest()    # a well-formed digest for columns that only check the form
_PAYLOAD = b"epg payload"                    # the bytes of the one stored artifact
_AT = "2026-01-02T00:00:00+00:00"            # every recorded time
_LATER = "2036-01-02T00:00:00+00:00"         # an expiry that has not passed


@dataclass(frozen=True)
class Filled:
    """What a test needs to reach the filled database."""

    dbname: str                              # the test's database
    cluster: PgCluster                       # its cluster, for a connection as another role
    record: Any                              # the bound host record (None on Windows, which has no record)

    def connect(self, user: str = "postgres") -> Any:
        """A psycopg connection to the database as `user` (trust or ident decides what that may be)."""
        psycopg, _sql = _import_psycopg()
        return psycopg.connect(self.cluster.conninfo(dbname=self.dbname, user=user), autocommit=True)


def _j(value: Any) -> str:
    """A list for a json column (a Python list would be sent as an array)."""
    return json.dumps(value)


def _rows(sealed: str) -> list[tuple[str, dict[str, Any]]]:
    """`(table, row)` in foreign key order. Identity columns are left out, so their sequences stay right."""
    vendor = json.dumps({"name": "Acme", "registered": _AT})
    filament = json.dumps({"name": "PLA", "material": "PLA", "density": 1.24, "diameter": 1.75, "registered": _AT})
    spool = json.dumps({"registered": _AT, "used_weight": 10.0, "archived": False})
    inventory = [
        ("inventory.vendor", {"payload": vendor}),
        ("inventory.filament", {"vendor_id": 1, "payload": filament}),
        ("inventory.spool", {"filament_id": 1, "payload": spool}),
        ("inventory.field", {"entity": "spool", "key": "note", "name": "Note", "field_type": "text"}),
        ("inventory.setting", {"key": "currency", "value": '"EUR"'}),
        ("inventory.meta", {"key": "schema", "value": "1"}),
        ("inventory.tare_v1", {"authority": "auth", "spool": 1, "registered": _AT, "grams": 200.0}),
        ("inventory.rating_v1", {"authority": "auth", "entry": "e1", "facts": "{}"}),
        ("inventory.usage_entry", {"source_kind": "moonraker", "printer_id": "p1", "id": "u1", "month": "2026-01"}),
        ("inventory.receipt", {"installation": "i", "producer": "p", "operation_id": "o", "operation_kind": "use",
                               "request_digest": _HEX, "dataset_generation": 1, "outcome": "applied"}),
        ("inventory.save_intent", {"installation": "i", "producer": "p", "save_id": "s", "request_digest": _HEX,
                                   "dataset_generation": 1, "spool_id": 1, "pending_uid": "04A1B2C3"}),
        ("inventory.import_report", {"kind": "import", "finished": _AT, "source_kind": "spoolman",
                                     "source_version": "1", "vendors": 1, "filaments": 1, "spools": 1,
                                     "fields": _j([]), "settings": _j([]), "anomalies": _j([])}),
        ("ops.inventory_outbox", {"operation_id": "o", "producer": "p", "method": "PUT", "path": "/spool/1/use",
                                  "request_body": "{}", "request_digest": _HEX, "dataset_id": _HEX}),
        ("sw_meta.migration_run", {"run_id": CUTOVER_ID, "cutover_id": CUTOVER_ID, "state": "activated", "phase": 7}),
        ("sw_meta.import_pending", {"run_id": CUTOVER_ID, "target_table": "inventory.spool", "source_key": "1",
                                    "seq": 1, "payload": "{}", "digest": _HEX}),
    ]
    stores = [
        ("ops.api_client_list", {"clients": _j([{"address": "192.168.1.40", "name": "tool", "role": "read"}])}),
        ("ops.storage_layout", {"document": {"xml": '<storage version="1"/>'}}),
        ("ops.follow_queue", {"change": "add", "printer_id": "p1"}),
        ("ops.equivalence_policy", {"authority": "auth", "document": {"version": 1, "revision": 0, "groups": {}}}),
        ("ops.recall_list", {"authority": "auth", "document": {"version": 1, "revision": 0, "rules": []}}),
        ("ops.health_acknowledged", {"authority": "auth", "evidence": _HEX}),
        ("ops.inventory_preference", {"scope": "local", "authority": "auth",
                                      "data": {"favorites": [1], "searches": {}}}),
        ("ops.shopping_policy", {"authority": "auth", "filament_id": "1", "data": {"unit": "spools", "target": 2,
                                                                                  "revision": 1}}),
        ("ops.price_currency", {"authority_sha256": _HEX, "currency": "EUR"}),
        ("ops.drill_result", {"ok": True, "at": _AT, "removed_by_never_wider": {}}),
        ("ops.rule_cursor", {"event_id": 1}),
        ("ops.rule_intent", {"rule": "r1", "event_id": 1, "action": "notify", "status": "pending"}),
        ("ops.digest_schedule", {"user_ref": _HEX, "cadence": "daily"}),
        ("ops.maintenance_attempt", {"task_key": "t", "revision": 1, "attempted_at": _AT}),
        ("ops.assurance_setting", {"enabled": True}),
        ("ops.assurance_sample", {"bucket": 1, "at": _AT, "authority": "auth", "document": {}}),
        ("ops.command_barrier", {"printer_ref": "p1", "wall": 1.0}),
        ("ops.printer_maintenance_request", {"requested_at": 1.0}),
        ("ops.printer_maintenance_publication", {"sampled": 1.0}),
        ("ops.printer_maintenance_status", {"printer_id": "p1", "family": "moonraker"}),
        ("ops.hub_document", {"name": "settings", "doc": {}}),
    ]
    monitoring = [
        ("monitoring.sample", {"metric": "humidity", "source": "s1", "value": 40.0, "at": _AT}),
        ("monitoring.observation_day", {"utc_day": 20000, "source": "s1", "metric": "humidity", "samples": 1,
                                        "valid": 1}),
        ("monitoring.observation_cursor", {"source": "s1", "epoch": "e1", "sequence": 1}),
        ("monitoring.projection_evidence", {"utc_day": 20000, "source": "s1", "receiver": "hub", "epoch": "e1",
                                            "sequence": 1, "binding_revision": 1, "observed_at": _AT,
                                            "received_at": _AT, "quality": "good"}),
        ("monitoring.sensor_binding", {"device": "d1", "revision": 1, "scope": "local", "epoch": "e1",
                                       "effective_at": _AT}),
        ("monitoring.battery_state", {"device": "d1", "epoch": "e1", "sequence": 1, "low": False, "reported_at": _AT}),
        ("monitoring.drying_session", {"scope": "local", "authority": "auth", "id": "y1", "spool_ids": [1],
                                       "state": "running", "started_at": _AT}),
        ("monitoring.environment_policy", {"scope": "local", "authority": "auth", "revision": 0, "document": {}}),
        ("monitoring.alert_settings", {"document": {}}),
        ("monitoring.alert_schedule", {"user_ref": _HEX, "schedule": {}}),
    ]
    delivery = [
        ("delivery.push_subscription", {"endpoint_sha256": _HEX}),
        ("delivery.web_event_outbox", {"kind": "test", "at": _AT, "subject": {}, "data": {}}),
        ("delivery.web_event_rejected", {"n": 1, "queued_at": _AT, "kind": "test", "at": _AT, "subject": {},
                                         "data": {}}),
        ("delivery.webhook_rule", {"id": "r1", "version": 1, "url": "https://hook.invalid", "kinds": ["test"],
                                   "enabled": True, "enterprise": False}),
        ("delivery.webhook_delivery", {"id": "w1", "rule": "r1", "version": 1, "event_id": 1, "kind": "test",
                                       "stamp": _AT, "fingerprint": _HEX, "state": "ready", "due": _AT}),
        ("delivery.share_state", {"record_id": "h1", "entries": _j([])}),
        ("delivery.pm_webhook_subscription", {"id": "s1", "owner_id": "o1", "url": "https://hook.invalid",
                                              "event_kinds": [], "secret_fingerprint": "f", "secret_sha256": _HEX}),
        ("delivery.pm_webhook_delivery", {"delivery_id": "d1", "subscription_id": "s1", "owner_id": "o1",
                                          "event_kind": "test", "idempotency_key": "k1", "body": "{}",
                                          "status": "queued"}),
        ("delivery.pm_webhook_seen", {"owner_id": "o1", "idempotency_key": "k1"}),
        ("delivery.pm_webhook_egress", {"address": "192.0.2.1"}),
    ]
    printer = [
        ("printer.registry", {"printer_id": "p1", "family": "moonraker", "body": {"id": "p1"}}),
        ("printer.slot_map", {"serial": "SN1", "doc": {}}),
        ("printer.manual_map_offer", {"serial": "SN1", "share": True}),
        ("printer.mapping_status", {"serial": "SN1", "doc": {}}),
        ("printer.slot_rename_intent", {"doc": {}}),
        ("printer.slot_snapshot", {"serial": "SN1", "kind": "ams", "doc": {}}),
        ("printer.klipper_detection", {"serial": "SN1"}),
        ("printer.klipper_slot_map", {"serial": "SN1", "entries": _j([])}),
        ("printer.care_record", {"printer_id": "p1", "version": 1, "document": "{}"}),
        ("printer.care_entry", {"printer_id": "p1", "kind": "completion", "entry_id": "c1", "at": 1.0, "body": "{}"}),
        ("printer.care_meter_reading", {"printer_id": "p1", "unit": "h", "at": 1.0, "total": 2.0, "source": "s"}),
        ("printer.observed_interval", {"printer_ref": "p1", "started_at": 1.0, "ended_at": 2.0, "state": "busy"}),
        ("printer.observed_total", {"printer_ref": "p1", "busy_seconds": 1.0}),
    ]
    devices = [
        ("devices.hub", {"hub_id": _HEX[:32]}),
        ("devices.paired_device", {"device_id": "dev1", "name": "phone", "token_hash": _HEX}),
        ("devices.pairing_invite", {"code_hmac": _HEX, "device_id": "dev1", "expires_at": _LATER}),
        ("devices.pairing_spent_code", {"code_hmac": _HEX, "spent_at": _AT}),
        ("devices.station_request", {"id": "st1", "request_id": "q1", "state": "pending", "expires_at": _LATER,
                                     "body": {}}),
        ("devices.pc_sync_binding", {"session_hash": _HEX, "verified_at": _AT}),
        ("devices.reader_token", {"token_id": "r1", "name": "reader", "token_sha256": _HEX, "created_at": _AT}),
        ("devices.reader_token_counter", {"next_id": 2}),
        ("devices.reader_seen", {"token_id": "r1", "last_seen": _AT}),
        ("devices.reader_config", {"token_id": "r1", "config_version": 1, "settings": {}}),
        ("devices.endpoint_pin", {"kind": "reader", "key": "r1", "fingerprint": _HEX}),
        ("devices.overview_layout", {"account_hash": _HEX, "widgets": _j([])}),
        ("devices.connector_client", {"client_id": "cl1", "metadata": {}}),
        ("devices.connector_token", {"token_hash": _HEX, "kind": "access", "client_id": "cl1", "body": {}}),
    ]
    jpeg = b"\xff\xd8\xff\xd9"
    intake = [
        ("intake.read_stamp", {"taken_at": _AT, "ticket_hash": _HEX}),
        ("intake.order_line", {"id": "ol1", "qty": 1}),
        ("intake.failed_read", {"read_id": "f1", "hint": "blurred"}),
        ("intake.failed_read_photo", {"read_id": "f1", "n": 0, "jpeg": jpeg}),
        ("intake.pending_read", {"read_id": "pr1", "body": {}}),
        ("intake.pending_read_photo", {"read_id": "pr1", "n": 1, "jpeg": jpeg}),
        ("intake.history_record", {"record_id": "h1", "published_at": _AT, "version": 1, "body": {}}),
        ("intake.history_photo", {"record_id": "h1", "n": 1, "jpeg": jpeg}),
    ]
    text_sha = hashlib.sha256(b"{}").hexdigest()
    profiles = [
        ("profiles.line", {"line_id": "l1", "filament_id": "P0000001", "body": {}}),
        ("profiles.line_invalid", {"seq": 1, "raw": "not a line"}),
        ("profiles.document", {"name": "current", "body": {}}),
        ("profiles.live_file", {"tree": "user", "rel_path": "a.json", "content": b"{}", "sha256": text_sha}),
        ("profiles.live_system_file", {"rel_path": "a.json", "content": b"{}", "sha256": text_sha}),
        ("profiles.live_meta", {"body": {}}),
        ("profiles.build", {"stamp": "b1", "manifest": {}}),
        ("profiles.build_file", {"stamp": "b1", "tree": "", "name": "a.json", "content": b"{}", "sha256": text_sha}),
        ("profiles.build_held", {"stamp": "b1", "tree": "base", "name": "a.json", "content": b"{}",
                                 "sha256": text_sha}),
        ("profiles.library_version", {"dir": "v1", "library_version": 1, "index_doc": b"{}"}),
        ("profiles.library_entry", {"dir": "v1", "path": "a.json", "content": b"{}", "sha256": text_sha}),
        ("profiles.library_control", {"name": "current", "body": {}}),
        ("profiles.library_local_entry", {"entry_id": "acme--pla", "body": {}}),
    ]
    data_sha = hashlib.sha256(_PAYLOAD).hexdigest()
    upload = "00000000-0000-4000-8000-000000000001"
    payloads = [
        ("production.artifact_blob", {"digest": data_sha, "byte_length": len(_PAYLOAD), "chunk_count": 1}),
        ("production.artifact_chunk", {"digest": data_sha, "seq": 0, "data": _PAYLOAD, "chunk_sha256": data_sha}),
        ("production.upload_session", {"upload_id": upload, "owner_id": "o1", "project_key": "k1",
                                       "filename": "a.3mf", "digest": data_sha, "byte_length": len(_PAYLOAD)}),
        ("production.upload_chunk", {"upload_id": upload, "chunk_offset": 0, "data": _PAYLOAD,
                                     "chunk_sha256": data_sha}),
        ("ops.sealed_secret", {"store": "O17", "key": "private", "value_enc": sealed, "updated_by": "epg"}),
    ]
    return inventory + stores + monitoring + delivery + printer + devices + intake + profiles + payloads


def fill(connection: Any) -> None:
    """Write one row of every moved store into an autocommit superuser connection, in one transaction."""
    _psycopg, sql = _import_psycopg()
    from spoolwarden.enterprise.secrets_store import encrypt_secret

    with connection.transaction(), connection.cursor() as cur:
        for table, row in _rows(encrypt_secret("sealed:O17:private", "epg-secret")):
            values = [json.dumps(v) if isinstance(v, dict) else v for v in row.values()]
            cur.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                sql.Identifier(*table.split(".")), sql.SQL(", ").join(map(sql.Identifier, row)),
                sql.SQL(", ").join([sql.Placeholder()] * len(row))), values)


def _bind(connection: Any, dbname: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Make a host record of this test's own and the database's matching singleton row. None on Windows."""
    from spoolwarden import datastore_mode as dm

    if dm.windows():
        monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.ENTERPRISE_PG))
        return None
    path = tmp_path / "authority" / dm.RECORD_NAME
    monkeypatch.setattr(dm, "record_path", lambda: path)
    monkeypatch.setenv("SPOOLWARDEN_TEST_DATASTORE_RECORD", str(path))
    dm.forget_cache()
    dm.ensure_folder()
    system = str(connection.execute("SELECT system_identifier FROM pg_control_system()").fetchone()[0])
    record = dm.transition(None, dm.ENTERPRISE_PG, database_name=dbname, system_identifier=system,
                           cutover_id=CUTOVER_ID, epoch=1)
    connection.execute("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES (%s, %s, %s)",
                       (CUTOVER_ID, record.generation, record.epoch))
    with dm.record_lock():
        dm.write_record(record)
    return record


def _filled(request: pytest.FixtureRequest, login: str) -> Iterator[Filled]:
    """Fill and bind the database of the `login` fixture."""
    dbname = request.getfixturevalue(login)
    cluster = request.getfixturevalue("pg_cluster")
    monkeypatch = request.getfixturevalue("monkeypatch")
    tmp_path = request.getfixturevalue("tmp_path")
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", TEST_KEY)
    psycopg, _sql = _import_psycopg()
    with psycopg.connect(cluster.conninfo(dbname=dbname, user="postgres"), autocommit=True) as connection:
        fill(connection)
        record = _bind(connection, dbname, tmp_path, monkeypatch)
    try:
        yield Filled(dbname, cluster, record)
    finally:
        from spoolwarden import datastore_mode as dm
        dm.forget_cache()


@pytest.fixture
def epg(request: pytest.FixtureRequest) -> Iterator[Filled]:
    yield from _filled(request, "pg_db")


@pytest.fixture
def epg_hub(request: pytest.FixtureRequest) -> Iterator[Filled]:
    yield from _filled(request, "pg_hub_db")


@pytest.fixture
def epg_web(request: pytest.FixtureRequest) -> Iterator[Filled]:
    yield from _filled(request, "pg_web_db")
