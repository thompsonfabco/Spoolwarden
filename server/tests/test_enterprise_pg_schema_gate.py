"""The schema gate: every migration above the base applies up, down and up again, on an empty and a seeded database."""
from __future__ import annotations

import subprocess

import pytest

from spoolwarden.enterprise.store import migrate
from spoolwarden.enterprise.store.restore import models, pg_dump_restore, steps
from test_enterprise_pg_migrations import _fresh_owner_db

BASE = 39  # the schema version the down steps lead back to
DOWN_DIR = migrate.MIGRATIONS_DIR.parent / "migrations_down"  # one undo file per migration above the base

# rows of tables that exist at the base; they must come through the round trip unchanged
SEED_BASE = (
    "INSERT INTO ops.note (name, at, value) VALUES ('schema_gate', '2026-01-01T00:00:00Z', 'kept');"
    "INSERT INTO audit.siem_target (target) VALUES ('syslog');"
    "INSERT INTO production.upload_session (upload_id, owner_id, project_key, filename, digest, byte_length) VALUES ('00000000-0000-0000-0000-000000000001', 'o', 'p', 'f', repeat('a', 64), 1);"
    # an old event of a security kind without a hash, in its own past month: 0063 has to mark it
    "CREATE TABLE audit.event_2020_01 PARTITION OF audit.event FOR VALUES FROM ('2020-01-01') TO ('2020-02-01');"
    "ALTER TABLE audit.event_2020_01 OWNER TO sw_owner;"
    "INSERT INTO audit.event (id, stored_at, at, kind, severity, subject_type, actor_type, security, chain_version)"
    " VALUES (1, '2020-01-02', '2020-01-02', 'auth.login', 'info', 'hub', 'hub', false, 1)"
)

# rows added once a version is reached, so every later down step runs against data in the tables below it
SEEDS = {
    40: ("INSERT INTO sw_meta.datastore_singleton (cutover_id, generation, epoch) VALUES ('schema-gate', 1, 1)",),
    41: ("INSERT INTO inventory.vendor (id, payload) VALUES (1, '{\"name\": \"Acme\"}')",
         "INSERT INTO inventory.filament (id, vendor_id, payload) VALUES (1, 1, '{}')",
         "INSERT INTO inventory.spool (id, filament_id, payload) VALUES (1, 1, '{}')",
         "INSERT INTO inventory.field (entity, key, name, field_type) VALUES ('spool', 'k', 'K', 'text')",
         "INSERT INTO inventory.setting (key, value) VALUES ('k', 'v')",
         "INSERT INTO inventory.meta (key, value) VALUES ('k', 'v')",
         "INSERT INTO inventory.tare_v1 (authority, spool, registered) VALUES ('a', 1, 'r')",
         "INSERT INTO inventory.rating_v1 (authority, entry) VALUES ('a', 'e')"),
    43: ("INSERT INTO inventory.usage_entry (source_kind, printer_id, id, month) VALUES ('bambu', 'p1', 'e1', '2026-01')",),
    44: ("INSERT INTO inventory.receipt (installation, producer, operation_id, operation_kind, request_digest,"
         " dataset_generation, outcome) VALUES ('i1', 'home-web', 'op1', 'debit_length', 'd', 1, 'committed')",),
    45: ("INSERT INTO inventory.save_intent (installation, producer, save_id, request_digest, dataset_generation, spool_id,"
         " pending_uid) VALUES ('i1', 'home-web', 's1', 'd', 1, 1, '04AABBCC')",),
    46: ("INSERT INTO inventory.import_report (kind, finished, source_kind, source_version, vendors, filaments, spools,"
         " fields, settings, anomalies) VALUES ('file', '2026-01-01T00:00:00Z', 'native', '1', 1, 1, 1, '{}', '{}', '{}')",),
    47: ("INSERT INTO ops.inventory_outbox (operation_id, producer, method, path, request_body, request_digest, dataset_id)"
         " VALUES ('op1', 'home-web', 'PUT', '/probe/use', '{}', repeat('a', 64), repeat('b', 64))",),
    48: ("INSERT INTO ops.inventory_selection (selection_key, generation) VALUES (repeat('c', 64), 1)",),
    49: ("INSERT INTO sw_meta.migration_run (run_id, cutover_id) VALUES (repeat('1', 32), 'schema-gate')",),
    50: ("INSERT INTO sw_meta.import_pending (run_id, target_table, source_key, seq, payload, digest)"
         " VALUES (repeat('1', 32), 'audit.event', '1', 1, '{}', repeat('d', 64))",),
    51: ("UPDATE sw_meta.datastore_singleton SET minimum_release = '0.8.2'",),
    52: (
        "INSERT INTO ops.api_client_list (clients) VALUES ('[]')",
        "INSERT INTO ops.storage_layout (document) VALUES ('{}')",
        "INSERT INTO ops.follow_queue (change, printer_id) VALUES ('add', 'p1')",
        "INSERT INTO ops.equivalence_policy (authority, document) VALUES ('k', '{}')",
        "INSERT INTO ops.recall_list (authority, document) VALUES ('k', '{}')",
        "INSERT INTO ops.health_acknowledged (authority, evidence) VALUES ('a', repeat('a', 64))",
        "INSERT INTO ops.inventory_preference (scope, authority, data) VALUES ('s', 'a', '{}')",
        "INSERT INTO ops.shopping_policy (authority, filament_id, data) VALUES ('a', 'f', '{}')",
        "INSERT INTO ops.price_currency (authority_sha256, currency) VALUES (repeat('a', 64), 'USD')",
    ),
    53: (
        'INSERT INTO ops.drill_result (ok, at) VALUES (true, now())',
        'INSERT INTO ops.rule_cursor (event_id) VALUES (0)',
        "INSERT INTO ops.rule_intent (rule, event_id, action, status) VALUES ('r', 1, 'a', 'pending')",
        "INSERT INTO ops.digest_schedule (user_ref, cadence) VALUES ('u', 'daily')",
        "INSERT INTO ops.maintenance_attempt (task_key, revision, attempted_at) VALUES ('t', 1, now())",
        'INSERT INTO ops.assurance_setting (enabled) VALUES (true)',
        "INSERT INTO ops.assurance_sample (bucket, at, authority, document) VALUES (1, now(), 'a', '{}')",
        "INSERT INTO ops.command_barrier (printer_ref, wall) VALUES ('p', 1)",
        'INSERT INTO ops.printer_maintenance_request (requested_at) VALUES (1)',
        "INSERT INTO ops.printer_maintenance_publication (sampled) VALUES (1)",
        "INSERT INTO ops.printer_maintenance_status (printer_id, family, state, online) VALUES ('p', 'bambu', 'idle', true)",
        "INSERT INTO ops.hub_document (name, doc) VALUES ('voice', '{}')",
    ),
    54: (
        "INSERT INTO monitoring.sample (metric, source, value, at) VALUES ('m', 's', 1, now())",
        "INSERT INTO monitoring.observation_day (utc_day, source, metric, samples, valid) VALUES (1, 's', 'm', 1, 1)",
        "INSERT INTO monitoring.observation_cursor (source, epoch, sequence) VALUES ('s', 'e', 1)",
        "INSERT INTO monitoring.projection_evidence (utc_day, source, receiver, epoch, sequence, binding_revision, observed_at, received_at, quality) VALUES (1, 's', 'r', 'e', 1, 1, now(), now(), 'good')",
        "INSERT INTO monitoring.sensor_binding (device, revision, scope, epoch, effective_at) VALUES ('d', 1, 's', 'e', now())",
        "INSERT INTO monitoring.battery_state (device, epoch, sequence, low, reported_at) VALUES ('d', 'e', 1, false, now())",
        "INSERT INTO monitoring.drying_session (scope, authority, id, spool_ids, state, started_at) VALUES ('s', 'a', '1', '{1}', 'running', now())",
        "INSERT INTO monitoring.environment_policy (scope, authority, revision, document) VALUES ('s', 'a', 1, '{}')",
        "INSERT INTO monitoring.alert_settings (document) VALUES ('{}')",
        "INSERT INTO monitoring.alert_schedule (user_ref, schedule) VALUES (repeat('a', 64), '{}')",
    ),
    55: (
        "INSERT INTO delivery.push_subscription (endpoint_sha256) VALUES (repeat('a', 64))",
        "INSERT INTO delivery.webhook_rule (id, version, url, kinds, enabled, enterprise) VALUES ('r', 1, 'https://hook.invalid', '{}', true, false)",
        "INSERT INTO delivery.webhook_delivery (id, rule, version, event_id, kind, stamp, fingerprint, state, due) VALUES ('d', 'r', 1, 1, 'k', 's', 'f', 'ready', now())",
        "INSERT INTO delivery.share_state (record_id, entries) VALUES ('r', '[]')",
        "INSERT INTO delivery.pm_webhook_subscription (id, owner_id, url, event_kinds, secret_fingerprint, secret_sha256) VALUES ('s', 'o', 'https://hook.invalid', '{}', 'f', 'h')",
        "INSERT INTO delivery.pm_webhook_delivery (delivery_id, subscription_id, owner_id, event_kind, idempotency_key, body, status) VALUES ('d', 's', 'o', 'k', 'i', '{}', 'queued')",
        "INSERT INTO delivery.pm_webhook_seen (owner_id, idempotency_key) VALUES ('o', 'i')",
        "INSERT INTO delivery.pm_webhook_egress (address) VALUES ('192.0.2.1')",
    ),
    56: (
        "INSERT INTO printer.registry (printer_id, family, body) VALUES ('p', 'bambu', '{}')",
        "INSERT INTO printer.slot_map (serial, doc, updated) VALUES ('s', '{}', 1)",
        "INSERT INTO printer.manual_map_offer (serial, share) VALUES ('s', true)",
        "INSERT INTO printer.mapping_status (serial, doc) VALUES ('s', '{}')",
        "INSERT INTO printer.slot_rename_intent (doc) VALUES ('{}')",
        "INSERT INTO printer.slot_snapshot (serial, kind, doc) VALUES ('s', 'test', '{}')",
        "INSERT INTO printer.klipper_detection (serial) VALUES ('s')",
        "INSERT INTO printer.klipper_slot_map (serial, entries) VALUES ('s', '{}')",
        "INSERT INTO printer.care_record (printer_id, version, document) VALUES ('p', 1, '{}')",
        "INSERT INTO printer.care_entry (printer_id, kind, entry_id, at, body) VALUES ('p', 'failure', 'e', 1, '{}')",
        "INSERT INTO printer.care_meter_reading (printer_id, unit, at, total, source) VALUES ('p', 'hours', 1, 1, 's')",
        "INSERT INTO printer.observed_interval (printer_ref, started_at, ended_at, state) VALUES ('p', 1, 2, 'busy')",
        "INSERT INTO printer.observed_total (printer_ref, busy_seconds) VALUES ('p', 1)",
    ),
    57: (
        "INSERT INTO devices.hub (hub_id) VALUES (repeat('a', 32))",
        "INSERT INTO devices.paired_device (device_id, name, token_hash) VALUES ('d', 'n', 'h')",
        "INSERT INTO devices.pairing_invite (code_hmac, device_id, expires_at) VALUES (repeat('a', 64), 'd', now())",
        "INSERT INTO devices.pairing_spent_code (code_hmac, spent_at) VALUES (repeat('a', 64), now())",
        "INSERT INTO devices.station_request (id, request_id, state, expires_at, body) VALUES ('i', 'r', 'pending', now(), '{}')",
        "INSERT INTO devices.pc_sync_binding (session_hash, verified_at) VALUES ('s', now())",
        "INSERT INTO devices.reader_token (token_id, name, token_sha256, created_at) VALUES ('r1', 'n', 'h', 't')",
        'INSERT INTO devices.reader_token_counter (next_id) VALUES (2)',
        "INSERT INTO devices.reader_seen (token_id, last_seen) VALUES ('r1', 't')",
        "INSERT INTO devices.reader_config (token_id, config_version, settings) VALUES ('r1', 1, '{}')",
        "INSERT INTO devices.endpoint_pin (kind, key, fingerprint) VALUES ('tag', 'k', 'f')",
        "INSERT INTO devices.overview_layout (account_hash, widgets) VALUES ('a', '[]')",
        "INSERT INTO devices.connector_client (client_id, metadata) VALUES ('c', '{}')",
        "INSERT INTO devices.connector_token (token_hash, kind, client_id, expires_at, body) VALUES ('h', 'access', 'c', now(), '{}')",
    ),
    58: (
        'INSERT INTO intake.read_stamp (taken_at) VALUES (now())',
        "INSERT INTO intake.order_line (id, qty) VALUES ('o', 1)",
        "INSERT INTO intake.failed_read (read_id, hint) VALUES ('r', '')",
        "INSERT INTO intake.failed_read_photo (read_id, n, jpeg) VALUES ('r', 0, '\\x00')",
        "INSERT INTO intake.pending_read (read_id, body) VALUES ('r', '{}')",
        "INSERT INTO intake.pending_read_photo (read_id, n, jpeg) VALUES ('r', 1, '\\x00')",
        "INSERT INTO intake.history_record (record_id, published_at, version, body) VALUES ('r', now(), 1, '{}')",
        "INSERT INTO intake.history_photo (record_id, n, jpeg) VALUES ('r', 1, '\\x00')",
    ),
    59: (
        "INSERT INTO profiles.line (line_id, body) VALUES ('l', '{}')",
        "INSERT INTO profiles.line_invalid (seq, raw) VALUES (1, 'x')",
        "INSERT INTO profiles.document (name, body) VALUES ('current', '{}')",
        "INSERT INTO profiles.live_file (tree, rel_path, content, sha256) VALUES ('user', 'p', '\\x00', 'h')",
        "INSERT INTO profiles.live_system_file (rel_path, content, sha256) VALUES ('p', '\\x00', 'h')",
        "INSERT INTO profiles.live_meta (body) VALUES ('{}')",
        "INSERT INTO profiles.build (stamp, manifest) VALUES ('s', '{}')",
        "INSERT INTO profiles.build_file (stamp, tree, name, content, sha256) VALUES ('s', 'base', 'n', '\\x00', 'h')",
        "INSERT INTO profiles.build_held (stamp, tree, name, content, sha256) VALUES ('s', 'base', 'n', '\\x00', 'h')",
        "INSERT INTO profiles.library_version (dir, library_version, index_doc) VALUES ('v', 1, '\\x00')",
        "INSERT INTO profiles.library_entry (dir, path, content, sha256) VALUES ('v', 'p', '\\x00', 'h')",
        "INSERT INTO profiles.library_control (name, body) VALUES ('current', '{}')",
        "INSERT INTO profiles.library_local_entry (entry_id, body) VALUES ('a--b', '{}')",
    ),
    60: (
        "INSERT INTO production.artifact_blob (digest, byte_length, chunk_count) VALUES (repeat('a', 64), 1, 1)",
        "INSERT INTO production.artifact_chunk (digest, seq, data, chunk_sha256) VALUES (repeat('a', 64), 0, '\\x00', 'h')",
        "INSERT INTO production.upload_chunk (upload_id, chunk_offset, data, chunk_sha256) VALUES ('00000000-0000-0000-0000-000000000001', 0, '\\x00', 'h')",
    ),
    61: (
        "INSERT INTO ops.sealed_secret (store, value_enc, updated_by) VALUES ('O17', 'enc:v1:AAAA', 'gate')",
    ),
    62: (
        "UPDATE audit.siem_target SET anchored_id = 1",
    ),
}

# the rows the migrations themselves must leave, as (query, rows)
SEEDED_ROWS = (
    ("SELECT singleton_id, state, holder, started, expires, token FROM inventory.write_gate",
     [(1, "idle", None, None, None, None)]),
    ("SELECT selection_key, generation FROM ops.inventory_selection WHERE selection_key <> repeat('c', 64)",
     [("bed8cf0df73383473e11ddeaac9a8637acffddc5f022889e9db4e2a81fcb254e", 0)]),
    ("SELECT name FROM ops.hub_lock ORDER BY name COLLATE \"C\"",
     [(name,) for name in "I06 I08 I18 M03 M08 M13 M14 M15 M19 M20 S10 S12 S13 S14 S15 firstrun languages selection vapid voice".split()]),
    ("SELECT name FROM inventory.named_lock ORDER BY name", [("field",), ("rating",)]),
)

# every column of each new table in order: a round trip cannot see a column that was never made
COLUMNS = {
    "inventory.vendor": "id payload payload_json",
    "inventory.filament": "id vendor_id payload payload_json",
    "inventory.spool": "id filament_id payload payload_json",
    "inventory.field": "entity key name order unit field_type default_value choices multi_choice",
    "inventory.setting": "key value",
    "inventory.meta": "key value",
    "inventory.tare_v1": "authority spool registered vendor line construction revision grams uncertainty",
    "inventory.rating_v1": "authority product entry facts added",
    "inventory.write_gate": "singleton_id state holder started expires token",
    "inventory.usage_entry": "source_kind printer_id id month at job file started ended status outcome filament_mm grams "
                             "spool_id slot observe material vendor name color_hex printer_name error inventory_authority "
                             "spool_registered price_amount price_weight_g price_currency price_source print_id print_row "
                             "run state attempt used_before event_published event_material undone_at credit_state why earlier",
    "inventory.receipt": "installation producer operation_id producer_binding operation_kind request_digest "
                         "dataset_generation outcome result_kind result_id response_status response ledger_printer_id "
                         "ledger_entry_id reversed_operation_id created_at completed_at compacted_at",
    "inventory.save_intent": "installation producer save_id request_digest dataset_generation spool_id spool_registered "
                             "pending_uid keep_sealed link_state created_at linked_at",
    "inventory.import_report": "id kind finished source_kind source_url source_version source_cert_sha256 "
                               "source_file_sha256 vendors filaments spools fields settings difference anomalies printers "
                               "printers_pending notes",
    "ops.inventory_outbox": "operation_id producer method path request_body request_digest dataset_id state created_at "
                            "updated_at not_sent_at seen_at",
    "ops.inventory_selection": "selection_key generation imported_identity imported_generation",
    "sw_meta.datastore_singleton": "singleton_id cutover_id generation epoch updated_at minimum_release",
    "sw_meta.migration_run": "run_id cutover_id earlier_mode state phase hashes_complete source_hashes domains "
                             "report_revision choices seals started_at updated_at",
    "sw_meta.import_pending": "run_id target_table source_key seq payload digest",
    "ops.api_client_list": "singleton bind clients revision",
    "ops.storage_layout": "singleton document revision",
    "ops.follow_queue": "id change printer_id queued_at batch_id",
    "ops.equivalence_policy": "authority revision document",
    "ops.recall_list": "authority revision document",
    "ops.health_acknowledged": "authority evidence",
    "ops.inventory_preference": "scope authority data updated_at",
    "ops.shopping_policy": "authority filament_id data revision",
    "ops.price_currency": "authority_sha256 currency",
    "ops.drill_result": "singleton ok at duration_s failures_in_a_row reason removed_by_never_wider",
    "ops.rule_cursor": "singleton event_id",
    "ops.rule_intent": "rule event_id action arguments status definition seq event_digest reason",
    "ops.digest_schedule": "user_ref cadence quiet since period start_date inbox_ref",
    "ops.maintenance_attempt": "task_key revision attempted_at",
    "ops.assurance_setting": "singleton enabled",
    "ops.assurance_sample": "bucket at authority document",
    "ops.command_barrier": "printer_ref wall mark",
    "ops.printer_maintenance_request": "singleton requested_at",
    "ops.printer_maintenance_publication": "singleton sampled sampled_mark",
    "ops.printer_maintenance_status": "printer_id family state online observed mark",
    "ops.hub_document": "name doc unreadable version",
    "monitoring.sample": "id metric source value at observation",
    "monitoring.observation_day": "utc_day source metric samples valid minimum maximum first_received last_received projection ",
    "monitoring.observation_cursor": "source epoch sequence",
    "monitoring.projection_evidence": "utc_day source receiver epoch sequence binding_revision location observed_at received_at quality "
        "humidity_pct temperature_c transition reference policy_revision policy_authority ",
    "monitoring.sensor_binding": "device revision scope epoch model firmware location reference contact battery calibration "
        "effective_at ",
    "monitoring.battery_state": "device epoch sequence low reported_at last_low_at policy pending_incident",
    "monitoring.drying_session": "scope authority id spool_ids temperature_kind temperature_c dryer_location source state started_at "
        "ended_at duration_seconds outcome ",
    "monitoring.environment_policy": "scope authority revision document",
    "monitoring.alert_settings": "singleton document",
    "monitoring.alert_schedule": "user_ref schedule",
    "delivery.push_subscription": "endpoint_sha256 seq created_at lang delivery",
    "delivery.webhook_rule": "id seq version url private_ip kinds enabled enterprise issuer",
    "delivery.webhook_delivery": "id seq rule version event_id kind stamp fingerprint state attempts due",
    "delivery.share_state": "record_id entries failed_reason failed_at",
    "delivery.pm_webhook_subscription": "id owner_id project_key pool_id url event_kinds description secret_fingerprint secret_sha256 "
        "created_at revoked_at ",
    "delivery.pm_webhook_delivery": "delivery_id seq subscription_id owner_id event_kind idempotency_key body attempt status last_error "
        "last_status_code created_at next_attempt_at lease_until ",
    "delivery.pm_webhook_seen": "owner_id idempotency_key seen_at",
    "delivery.pm_webhook_egress": "address",
    "printer.registry": "printer_id seq family body revision",
    "printer.slot_map": "serial doc updated",
    "printer.manual_map_offer": "serial share",
    "printer.mapping_status": "serial doc",
    "printer.slot_rename_intent": "singleton doc unreadable",
    "printer.slot_snapshot": "serial corrupt kind doc saved_at",
    "printer.klipper_detection": "serial model_key system_key verified hostname reasons",
    "printer.klipper_slot_map": "serial entries revision",
    "printer.care_record": "printer_id version document",
    "printer.care_entry": "printer_id kind entry_id seq at body",
    "printer.care_meter_reading": "printer_id unit at total source",
    "printer.observed_interval": "printer_ref started_at ended_at state",
    "printer.observed_total": "printer_ref busy_seconds",
    "devices.hub": "singleton hub_id",
    "devices.paired_device": "device_id name token_hash scope role paired_at last_seen_at expires_at claimed_at body ",
    "devices.pairing_invite": "code_hmac device_id expires_at attempts",
    "devices.pairing_spent_code": "code_hmac spent_at",
    "devices.station_request": "row_id id request_id state expires_at body",
    "devices.pc_sync_binding": "session_hash device_id verified_at",
    "devices.reader_token": "token_id name token_sha256 created_at",
    "devices.reader_token_counter": "singleton next_id",
    "devices.reader_seen": "token_id build last_seen",
    "devices.reader_config": "token_id config_version ota_now reboot_now settings",
    "devices.endpoint_pin": "kind key fingerprint updated_at",
    "devices.overview_layout": "account_hash widgets updated_at",
    "devices.connector_client": "client_id metadata",
    "devices.connector_token": "token_hash kind client_id expires_at body",
    "intake.read_stamp": "id taken_at ticket_hash device",
    "intake.order_line": "id seq ordered_on seller material color weight_g price currency qty spool_id notes imported_at ",
    "intake.failed_read": "holder read_id hint tag_uid created_at",
    "intake.failed_read_photo": "holder read_id n jpeg",
    "intake.pending_read": "read_id body created_at",
    "intake.pending_read_photo": "read_id n jpeg",
    "intake.history_record": "record_id published_at save_key version body",
    "intake.history_photo": "record_id n jpeg",
    "profiles.line": "line_id seq filament_id body revision",
    "profiles.line_invalid": "seq raw",
    "profiles.document": "name body revision updated_at",
    "profiles.live_file": "tree rel_path content sha256",
    "profiles.live_system_file": "rel_path content sha256",
    "profiles.live_meta": "singleton body revision updated_at",
    "profiles.build": "stamp manifest slicer has_orca created_at",
    "profiles.build_file": "stamp tree name content sha256",
    "profiles.build_held": "stamp tree name content sha256",
    "profiles.library_version": "dir library_version index_doc installed_at",
    "profiles.library_entry": "dir path content sha256",
    "profiles.library_control": "name body updated_at",
    "profiles.library_local_entry": "entry_id body updated_at",
    "production.artifact_blob": "digest byte_length chunk_count created_at",
    "production.artifact_chunk": "digest seq data chunk_sha256",
    "production.upload_chunk": "upload_id chunk_offset data chunk_sha256",
    "ops.sealed_secret": "store key value_enc updated_at updated_by",
}

# 0066: O42 gains its dropped counts and failure times; O20 rules gain their event-log positions; O16 push
# subscriptions gain the user they are for
SEEDS[66] = (
    "INSERT INTO delivery.pm_webhook_dropped (owner_id, dropped) VALUES ('o', 1)",
    "UPDATE delivery.pm_webhook_delivery SET failed_at = now()",
    "UPDATE delivery.webhook_rule SET position = 1",
    "UPDATE delivery.push_subscription SET owner_user_id = 'u'",
)
COLUMNS["delivery.pm_webhook_delivery"] += "failed_at"
COLUMNS["delivery.pm_webhook_dropped"] = "owner_id dropped"
COLUMNS["delivery.webhook_rule"] += " position"
COLUMNS["delivery.push_subscription"] += " owner_user_id"

# 0067: the named locks (seeded by the migration)
COLUMNS["ops.hub_lock"] = "name"
COLUMNS["inventory.named_lock"] = "name"

# 0069: a usage entry's reason and the earlier reports it stands for
SEEDS[69] = ("UPDATE inventory.usage_entry SET why = 'repeated', earlier = '{p0}'",)

# 0070: the three secrets only root writes
# 0070 changes only who may write: no seed rows, since its down step removes the policies and keeps every row

# 0071: the Hub's usage state over a restart (a plan, and an address the printer listener reads)
SEEDS[71] = ("INSERT INTO ops.hub_usage_state (kind, printer, name, body) VALUES ('plan', 's1', 'p1', '{}'),"
             " ('address', '192.168.1.20', '', '{\"printer_id\": \"k1\"}')",)
COLUMNS["ops.hub_usage_state"] = "kind printer name body updated_at"
# 0072: the identity an imported inventory keeps
SEEDS[72] = ("UPDATE ops.inventory_selection SET imported_identity = repeat('a', 64), imported_generation = 1"
             " WHERE selection_key = repeat('c', 64)",)
# 0074: who asked for a kept inventory request
SEEDS[74] = ("UPDATE ops.inventory_outbox SET requested_by = 'user:u'",)
COLUMNS["ops.inventory_outbox"] += " requested_by"

# tables whose rows record when and how the migrations ran, not what they made
LEDGER = {"ops.schema_migration", "ops.schema_state", "ctx.key"}


def _superuser(pg_cluster, dbname):
    import psycopg

    return psycopg.connect(pg_cluster.conninfo(dbname=dbname, user="postgres"), autocommit=False)


def _dump(pg_cluster, dbname) -> list[str]:
    """The schema as `pg_dump` lines, without the lines that differ from run to run."""
    out = subprocess.run(
        [str(pg_cluster.bin_dir / "pg_dump"), "--schema-only", "-h", pg_cluster.connect_host, "-p", str(pg_cluster.port),
         "-U", "postgres", "-d", dbname], check=True, capture_output=True, text=True, timeout=120).stdout
    return [x for x in out.splitlines() if x and not x.startswith(("--", "\\restrict", "\\unrestrict"))]


def _rows(pg_cluster, dbname) -> dict[str, list[str]]:
    """Every row of every table outside the ledger, without the times a row was made at."""
    from psycopg import sql

    found = {}
    with _superuser(pg_cluster, dbname) as db:
        tables = db.execute(
            "SELECT n.nspname, c.relname, array_agg(a.attname::text) FILTER (WHERE format_type(a.atttypid, NULL)"
            " LIKE 'timestamp%') FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a"
            " ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped WHERE c.relkind = 'r' AND n.nspname NOT LIKE"
            " 'pg\\_%' AND n.nspname <> 'information_schema' GROUP BY n.nspname, c.relname").fetchall()
        for schema, table, times in tables:
            if f"{schema}.{table}" in LEDGER:
                continue
            query = sql.SQL("SELECT (to_jsonb(t) - %s::text[])::text FROM {} t ORDER BY 1").format(
                sql.Identifier(schema, table))
            rows = [r[0] for r in db.execute(query, (times or [],)).fetchall()]
            if rows:
                found[f"{schema}.{table}"] = rows
    return found


def _state(pg_cluster, dbname):
    return _dump(pg_cluster, dbname), _rows(pg_cluster, dbname)


def _up(owner, version: int) -> None:
    assert migrate.run_migrations(owner, to_version=version, render=False, pre_dump=False) == version
    owner.commit()


def _down_one(pg_cluster, dbname, mig) -> None:
    """Undo one migration and take its ledger row, in one transaction."""
    with _superuser(pg_cluster, dbname) as db:
        db.execute((DOWN_DIR / mig.path.name).read_text(encoding="utf-8"))
        db.execute("DELETE FROM ops.schema_migration WHERE version = %s", (mig.version,))
        db.execute("UPDATE ops.schema_state SET version = %s WHERE singleton", (mig.version - 1,))


def _above_base():
    return [m for m in migrate.discover_migrations() if m.version > BASE]


def _seed(pg_cluster, dbname, statements) -> None:
    with _superuser(pg_cluster, dbname) as db:
        for statement in statements:
            db.execute(statement)


def _check_new_schema(pg_cluster, dbname) -> None:
    """The seeded rows and the columns of the new tables."""
    with _superuser(pg_cluster, dbname) as db:
        for query, rows in SEEDED_ROWS:
            assert db.execute(query).fetchall() == rows, query
        for table, columns in COLUMNS.items():
            made = [r[0] for r in db.execute(
                "SELECT attname::text FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0"
                " AND NOT attisdropped ORDER BY attnum", (table,)).fetchall()]
            assert made == columns.split(), table


def test_every_migration_above_the_base_has_a_down_step():
    up = [m.path.name for m in _above_base()]
    assert up and sorted(p.name for p in DOWN_DIR.glob("*.sql")) == sorted(up)


def _climb(pg_cluster, dbname, owner, seeded) -> dict:
    """Go up one version at a time, seeding after each; return the schema and rows from before every step."""
    before = {}
    for mig in _above_base():
        before[mig.version] = _state(pg_cluster, dbname)
        _up(owner, mig.version)
        if seeded:
            _seed(pg_cluster, dbname, SEEDS.get(mig.version, ()))
    return before


@pytest.mark.parametrize("seeded", [False, True], ids=["empty", "seeded"])
def test_pg_each_down_step_returns_the_schema_and_rows_before_it(pg_cluster, pg_template_db, seeded):
    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        _up(owner, BASE)
        if seeded:
            _seed(pg_cluster, dbname, [SEED_BASE])
        before = _climb(pg_cluster, dbname, owner, seeded)
        head = _state(pg_cluster, dbname)

        for mig in reversed(_above_base()):
            _down_one(pg_cluster, dbname, mig)
            dump, rows = _state(pg_cluster, dbname)
            assert dump == before[mig.version][0], mig.path.name
            assert rows == before[mig.version][1], mig.path.name

        _climb(pg_cluster, dbname, owner, seeded)
        assert _state(pg_cluster, dbname) == head
        _check_new_schema(pg_cluster, dbname)


@pytest.mark.parametrize("seeded", [False, True], ids=["empty", "seeded"])
def test_pg_migrations_with_their_grants_go_up_down_and_up_again(pg_cluster, pg_template_db, seeded):
    """The same round trip with grants and policies rendered, as an installation runs it."""
    head = _above_base()[-1].version
    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        _up(owner, BASE)
        if seeded:
            _seed(pg_cluster, dbname, [SEED_BASE])
        assert migrate.run_migrations(owner, pre_dump=False) == head
        owner.commit()
        first = sorted(_dump(pg_cluster, dbname))  # the order of grants may differ, their set may not
        if seeded:
            _seed(pg_cluster, dbname, [x for version in sorted(SEEDS) for x in SEEDS[version]])

        for mig in reversed(_above_base()):
            _down_one(pg_cluster, dbname, mig)
        assert migrate.run_migrations(owner, pre_dump=False) == head
        owner.commit()
        assert sorted(_dump(pg_cluster, dbname)) == first
        _check_new_schema(pg_cluster, dbname)
        if seeded:
            with _superuser(pg_cluster, dbname) as db:
                assert db.execute("SELECT value FROM ops.note WHERE name = 'schema_gate'").fetchone() == ("kept",)
                assert db.execute("SELECT security, unchained_security FROM audit.event WHERE id = 1").fetchone() == (False, True)


def test_pg_every_seeded_table_a_dump_carries_is_cleared_before_a_restore_loads_it(pg_cluster, pg_template_db):
    """A table a migration fills and a dump carries must be in `_SEEDED_TABLES`, or the restore's copy collides."""
    from psycopg import sql

    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        _up(owner, _above_base()[-1].version)
        with _superuser(pg_cluster, dbname) as db:
            filled = set()
            for name in pg_dump_restore.restore_data_tables():
                query = sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(sql.Identifier(*name.split(".", 1)))
                if db.execute(query).fetchone()[0]:
                    filled.add(name)
    assert filled - {f"{schema}.{table}" for schema, table in models._SEEDED_TABLES} == set()


def test_pg_every_identity_column_a_dump_carries_has_its_sequence_set_after_a_restore(pg_cluster, pg_template_db):
    """A restore loads ids without moving their sequence, so a table left out refuses the next insert."""
    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        _up(owner, _above_base()[-1].version)
        with _superuser(pg_cluster, dbname) as db:
            made = {(f"{schema}.{table}", column) for schema, table, column in db.execute(
                "SELECT n.nspname::text, c.relname::text, a.attname::text FROM pg_attribute a JOIN pg_class c"
                " ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace WHERE a.attidentity <> ''"
                " AND c.relkind IN ('r', 'p') AND NOT c.relispartition").fetchall()}
    carried = pg_dump_restore.restore_data_tables()
    listed = {(f"{schema}.{table}", column) for schema, table, column in steps._IDENTITY_COLUMNS}
    assert {x for x in made if x[0] in carried} - listed == set()


def test_pg_an_existing_database_loses_the_web_units_production_views(pg_cluster, pg_template_db):
    """D478.1: a render keeps the grants of a view it keeps, so 0073 itself has to take them back."""
    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        _up(owner, 72)
        with _superuser(pg_cluster, dbname) as db:
            db.execute("CREATE VIEW v_self.production_left_over AS SELECT 1 AS one")
            db.execute("ALTER VIEW v_self.production_left_over OWNER TO sw_views")
            db.execute("GRANT SELECT ON v_self.production_left_over TO sw_web_r")
        _up(owner, 73)
        with _superuser(pg_cluster, dbname) as db:
            assert db.execute("SELECT has_table_privilege('sw_web_r', 'v_self.production_left_over',"
                              " 'SELECT')").fetchone() == (False,)


@pytest.mark.parametrize("start", [38, 88], ids=["from-0.8.2", "from-0.8.90"])
def test_pg_the_sign_in_clock_goes_up_down_and_up_over_an_installed_schema(pg_cluster, pg_template_db, start):
    mig = next(m for m in _above_base() if m.path.name == "0089_w01_signin_one_clock.sql")
    body = "SELECT prosrc LIKE '%s.created_at >= p_since%' FROM pg_proc WHERE proname = '_signin_fresh'"
    with _fresh_owner_db(pg_cluster) as (dbname, owner):
        _up(owner, start)
        assert migrate.run_migrations(owner, pre_dump=False) >= mig.version    # with grants, as an update runs it
        owner.commit()

        def one_clock() -> bool:
            with _superuser(pg_cluster, dbname) as db:
                return db.execute(body).fetchone()[0]

        assert one_clock()
        _down_one(pg_cluster, dbname, mig)
        assert not one_clock()
        _up(owner, mig.version)
        assert one_clock()
