"""Tests for the base PostgreSQL schema (0001_base.sql), bootstrap.sql, and manifest.xml."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import defusedxml.ElementTree as DET
import pytest

from spoolwarden import event_kinds
from spoolwarden.enterprise import rbac

STORE_DIR = Path(__file__).resolve().parents[1] / "spoolwarden" / "enterprise" / "store"
BASE_SQL_PATH = STORE_DIR / "migrations" / "0001_base.sql"
BOOTSTRAP_SQL_PATH = STORE_DIR / "bootstrap.sql"
MANIFEST_XML_PATH = STORE_DIR / "manifest.xml"

# Schema inventory after all owner migrations.
EXPECTED_SCHEMAS = (
    "production",
    "restore_state",
    "ops",
    "policy",
    "identity",
    "auth",
    "federation",
    "audit",
    "ctx",
    "api",
    "sw_meta",
    "inventory",
    "v_self",
    "v_manager",
    "v_auditor",
    "v_admin",
    "monitoring", "delivery", "printer", "devices", "intake", "profiles",  # T04 stores
)

# Schemas whose durable tables participate in logical backups.
EXPECTED_DATA_SCHEMAS = frozenset({"production", "ops", "policy", "identity", "auth", "federation", "audit", "sw_meta", "inventory",
                                   "monitoring", "delivery", "printer", "devices", "intake", "profiles"})
EXPECTED_NONE_SCHEMAS = frozenset({"restore_state", "ctx", "api", "v_self", "v_manager", "v_auditor", "v_admin"})

EXPECTED_ROLES: dict[str, bool] = {
    "sw_owner": True,
    "sw_views": False,
    "sw_ctx": False,
    "sw_mint": False,
    "sw_api": False,
    "sw_service_r": True,
    "sw_service_w": True,
    "sw_web_r": True,
    "sw_helper_r": True,
    "sw_helper_w": True,
    "sw_backup": True,
    "sw_inventory_r": True,
    "sw_inventory_w": True,
}

LOGIN_ROLES = frozenset(name for name, can_login in EXPECTED_ROLES.items() if can_login)
# the roles whose sessions are read-only
READ_ROLES = frozenset({"sw_service_r", "sw_web_r", "sw_helper_r", "sw_backup", "sw_inventory_r"})

EXPECTED_TABLES_0001: frozenset[tuple[str, str]] = frozenset({
    # restore_state (1)
    ("restore_state", "restore_pending"),
    # ops (9)
    ("ops", "schema_state"),
    ("ops", "schema_migration"),
    ("ops", "process"),
    ("ops", "process_role"),
    ("ops", "task"),
    ("ops", "task_grant"),
    ("ops", "note"),
    ("ops", "ldap_sync_snapshot"),
    ("ops", "acme_account"),
    # policy (8)
    ("policy", "document"),
    ("policy", "source_setting"),
    ("policy", "group_rule"),
    ("policy", "device_role"),
    ("policy", "function"),
    ("policy", "role"),
    ("policy", "role_grant"),
    ("policy", "config_secret"),
    # identity (12)
    ("identity", "app_user"),
    ("identity", "credential_type"),
    ("identity", "credential"),
    ("identity", "credential_password"),
    ("identity", "credential_totp"),
    ("identity", "recovery_code"),
    ("identity", "enrol_code"),
    ("identity", "helper_attempt"),
    ("identity", "service_account"),
    ("identity", "service_account_cidr"),
    ("identity", "service_account_disable"),
    ("identity", "service_account_use"),
    # auth (11)
    ("auth", "session"),
    ("auth", "session_seal"),
    ("auth", "seal_credential"),
    ("auth", "signin_pending"),
    ("auth", "signin_proof"),
    ("auth", "pkce_code"),
    ("auth", "code_grant"),
    ("auth", "session_revocation"),
    ("auth", "attempt_counter"),
    ("auth", "attempt"),
    ("auth", "network_marker"),
    # federation (5)
    ("federation", "saml_request"),
    ("federation", "saml_assertion_seen"),
    ("federation", "oidc_flow"),
    ("federation", "oidc_logout_jti"),
    ("federation", "scim_token"),
    # audit (8)
    ("audit", "kind"),
    ("audit", "event"),
    ("audit", "chain_head"),
    ("audit", "condition"),
    ("audit", "chain_start"),
    ("audit", "spool_seen"),
    ("audit", "prune_log"),
    ("audit", "siem_target"),
})

# Intended workshop tables and permitted direct write operations at schema version eight.
WORKSHOP_WRITES = {
    "workshop_center": {"insert", "update", "delete"}, "workshop_choice": {"insert", "update", "delete"},
    "workshop_group": {"insert", "update", "delete"}, "workshop_handoff": {"insert"},
    "workshop_handoff_care": {"insert"}, "workshop_ack": {"insert"}, "workshop_fact": set(),
}

# Baseline and subsequently migrated durable tables.
EXPECTED_TABLES_ALL: frozenset[tuple[str, str]] = EXPECTED_TABLES_0001 | {
    ("sw_meta", "datastore_singleton"),
    ("production", "control"), ("production", "printer_profile"), ("production", "endpoint_binding"),
    ("production", "work_guard"), ("production", "private_event"), ("production", "private_outbox"),
    ("production", "health_projection"), ("production", "job"), ("production", "artifact"),
    ("production", "artifact_reference"),
    ("production", "artifact_approval"),
    ("production", "profile_qualification"),
    ("production", "plate"),
    ("production", "circuit_profile"),
    ("production", "circuit_guard"),
    ("production", "circuit_binding"),
    ("production", "printer_guard"),
    ("production", "spool_guard"),
    ("production", "cost_basis_snapshot"),
    ("production", "attempt"),
    ("production", "readiness"),
    ("production", "execution_claim"),
    ("production", "material_reservation"),
    ("production", "command_intent"),
    ("production", "command_outbox"),
    ("production", "admission_context"),
    ("production", "idempotency_receipt"),
    ("production", "receipt_tombstone"),
    ("production", "usage_input"), ("production", "upload_session"),
    ("production", "lifecycle_edge"), ("production", "lifecycle_fact"), ("production", "job_review"),
    ("production", "submission_question"), ("production", "submission_review"),
    ("production", "run_inspection"), ("production", "run_observation"), ("production", "submission_archive"),
    ("production", "scope_deployment"), ("production", "scope_domain"), ("production", "scope_membership"),
    ("production", "scope_project_map"), ("production", "scope_pool_map"),
    ("production", "inventory_epoch_review"), ("production", "scope_context_resolution"),
    ("production", "material_load_review"),
    ("production", "inventory_authority"), ("production", "usage_source"), ("production", "usage_link"),
    ("production", "artifact_access"), ("production", "artifact_blob_hold"), ("production", "gateway_endpoint"), ("production", "endpoint_target_revision"),
    ("production", "external_run"), ("production", "observation_checkpoint"), ("production", "usage_receipt"),
    ("production", "gateway_client_binding"), ("production", "gateway_protocol_profile"), ("production", "gateway_endpoint_profile"),
    ("production", "gateway_virtual_file"), ("production", "gateway_media_ticket"),
    ("production", "assignment_rule_set"), ("production", "assignment_decision"), ("production", "provisional_load_plan"),
    ("production", "reservation_reconciliation_event"), ("production", "assignment_outbox_cursor"),
    ("production", "external_exclusion_qualification"), ("production", "automation_grant"), ("production", "automation_latch"),
    ("production", "work_order"), ("production", "operator_task"), ("production", "shift_handoff"),
    ("production", "meter_source"), ("production", "meter_binding"), ("production", "telemetry_sample"), ("production", "telemetry_ingest_loss"),
    ("production", "tariff_version"), ("production", "energy_interval"), ("production", "energy_allocation"),
    ("production", "maintenance_schedule"), ("production", "maintenance_counter"), ("production", "maintenance_due"), ("production", "maintenance_service_log"),
    ("production", "report_rollup"), ("production", "export_job"),
    ("ctx", "key"),
    ("identity", "credential_webauthn"),
    ("auth", "challenge"),
} | {("ops", table) for table in WORKSHOP_WRITES} | {
    ("inventory", table) for table in ("vendor", "filament", "spool", "field", "setting", "meta", "tare_v1", "rating_v1",
                                       "write_gate", "usage_entry", "receipt", "save_intent", "import_report")
} | {("ops", "inventory_outbox"), ("ops", "inventory_selection"), ("sw_meta", "migration_run"), ("sw_meta", "import_pending")} | {("ops", table) for table in (
    "api_client_list storage_layout follow_queue equivalence_policy recall_list health_acknowledged "
    "inventory_preference shopping_policy price_currency drill_result rule_cursor rule_intent "
    "digest_schedule maintenance_attempt assurance_setting assurance_sample command_barrier "
    "printer_maintenance_request printer_maintenance_publication printer_maintenance_status "
    "hub_document sealed_secret ").split()} | {("monitoring", table) for table in (
    "sample observation_day observation_cursor projection_evidence sensor_binding battery_state "
    "drying_session environment_policy alert_settings alert_schedule ").split()} | {("delivery", table) for table in (
    "push_subscription webhook_rule webhook_delivery share_state "
    "pm_webhook_subscription pm_webhook_delivery pm_webhook_seen pm_webhook_egress ").split()} | {("printer", table) for table in (
    "registry slot_map manual_map_offer mapping_status slot_rename_intent slot_snapshot "
    "klipper_detection klipper_slot_map care_record care_entry care_meter_reading observed_interval "
    "observed_total ").split()} | {("devices", table) for table in (
    "hub paired_device pairing_invite pairing_spent_code station_request pc_sync_binding reader_token "
    "reader_token_counter reader_seen reader_config endpoint_pin overview_layout connector_client "
    "connector_token ").split()} | {("intake", table) for table in (
    "read_stamp order_line failed_read failed_read_photo pending_read pending_read_photo "
    "history_record history_photo ").split()} | {("profiles", table) for table in (
    "line line_invalid document live_file live_system_file live_meta build build_file build_held "
    "library_version library_entry library_control library_local_entry ").split()} | {("production", table) for table in (
    "artifact_blob artifact_chunk upload_chunk ").split()}

# 0066: O42 gains its dropped counts
EXPECTED_TABLES_ALL = EXPECTED_TABLES_ALL | {("delivery", "pm_webhook_dropped")}
# 0071: the Hub's usage state over a restart
EXPECTED_TABLES_ALL = EXPECTED_TABLES_ALL | {("ops", "hub_usage_state")}

NEW_SECURITY_KINDS = frozenset({
    "auth.factor_enrolled",
    "auth.factor_revoked",
    "auth.step_up",
    "audit.pruned",
    "audit.restored",
    "audit.spool_broken",
    "audit.chain_merge",
    "enterprise.db_state",
    "enterprise.db_drill",
    "enterprise.db_upgraded",
    "enterprise.break_glass",
    "enterprise.context_key_rotated",
})

EXPECTED_Q_INDEXES = frozenset({
    "session_token_hash_uq",
    "session_user_created_ix",
    "session_expires_at_ix",
    "session_saml_ix",
    "session_oidc_ix",
    "session_seal_user_ix",
    "seal_credential_credential_ix",
    "app_user_username_key_uq",
    "app_user_federated_uq",
    "app_user_role_ix",
    "credential_user_type_state_ix",
    "credential_one_password_uq",
    "credential_one_recovery_uq",
    "credential_one_pending_uq",
    "attempt_key_at_ix",
    "attempt_counter_touched_ix",
    "helper_attempt_user_at_ix",
    "signin_pending_client_ix",
    "signin_pending_network_ix",
    "signin_pending_expires_at_ix",
    "signin_proof_expires_at_ix",
    "pkce_code_expires_at_ix",
    "code_grant_expires_at_ix",
    "saml_request_client_ix",
    "saml_request_network_ix",
    "saml_request_expires_at_ix",
    "saml_assertion_seen_expires_at_ix",
    "oidc_flow_client_ix",
    "oidc_flow_network_ix",
    "oidc_flow_expires_at_ix",
    "oidc_logout_jti_until_ix",
    "service_account_token_hash_uq",
    "service_account_owner_ix",
    "function_section_ix",
    "group_rule_lower_ix",
    "event_id_ix",
    "event_kind_id_ix",
    "event_subject_ix",
    "event_security_id_ix",
    "event_open_id_ix",
    "event_at_brin",
    "event_actor_user_ix",
    "service_account_use_sa_at_ix",
})

DEVICE_KINDS = (
    "legacy_role",
    "web_role",
    "intake_role",
    "station_role",
    "cli_role",
    "ha_role",
    "reader_role",
)

EXPECTED_TASK_GRANTS = frozenset({
    ("service_w", "signin"),
    ("service_w", "directory"),
    ("service_w", "ldap_sync"),
    ("service_w", "acme"),
    ("service_w", "siem"),
    ("service_w", "maintenance"),
    ("service_r", "siem"),
    ("service_r", "status"),
    ("helper_r", "maintenance"),
    ("helper_w", "maintenance"),
    ("helper_w", "scim"),
})


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


# ============================================================================
# Static DDL, bootstrap, seed, and manifest tests (run on all platforms)
# ============================================================================

def test_0001_base_sql_ddl_lint_and_structure():
    sql = BASE_SQL_PATH.read_text(encoding="utf-8")
    assert re.search(r"(?m)^--\s*kind:\s*expand\b", sql), "0001_base.sql must declare -- kind: expand"
    assert re.search(r"(?m)^--\s*release:\s*\S+", sql), "0001_base.sql must declare -- release:"

    code = _strip_sql_comments(sql)
    # No non-transactional or forbidden constructs
    for forbidden in (
        r"\bCONCURRENTLY\b",
        r"\bVACUUM\b",
        r"\bCLUSTER\b",
        r"\bREINDEX\b",
        r"\bUNLOGGED\b",
        r"\bpgcrypto\b",
        r"\bmd5\s*\(",
        r"\bformat\s*\(",
    ):
        assert not re.search(forbidden, code, re.IGNORECASE), f"Forbidden SQL pattern found: {forbidden}"

    # No dynamic SQL (EXECUTE) inside any function body
    fn_bodies = re.findall(r"AS\s+\$\$(.*?)\$\$", code, re.S)
    assert len(fn_bodies) >= 16
    for body in fn_bodies:
        assert not re.search(r"\bEXECUTE\b", body, re.IGNORECASE), f"Dynamic SQL EXECUTE found in function body: {body}"

    # No RAISE carrying column values (format placeholders)
    for match in re.finditer(r"RAISE\s+EXCEPTION\s+'([^']*)'", code, re.IGNORECASE):
        assert "%" not in match.group(1), f"RAISE EXCEPTION must not interpolate values: {match.group(0)}"

    # public dropped, restore_state uses IF NOT EXISTS
    assert "DROP SCHEMA IF EXISTS public;" in code
    assert re.search(r"CREATE\s+SCHEMA\s+IF\s+NOT\s+EXISTS\s+restore_state\s+AUTHORIZATION\s+sw_owner", code)
    assert re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+restore_state\.restore_pending", code)

    # All 13 schemas created
    created_schemas = set(
        re.findall(r"CREATE\s+SCHEMA\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-z_]+)\s+AUTHORIZATION\s+sw_owner", code)
    )
    assert created_schemas == set(EXPECTED_SCHEMAS) - {"production", "sw_meta", "inventory", "monitoring", "delivery", "printer",
                                                    "devices", "intake", "profiles"}

    # Exact 53 tables created in 0001_base.sql (ctx.key is created in 0002_ctx_rls.sql)
    created_tables = set(
        re.findall(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-z_]+)\.([a-z_]+)\s*\(", code)
    )
    assert len(EXPECTED_TABLES_0001) == 54
    assert created_tables == EXPECTED_TABLES_0001
    assert ("ctx", "key") not in created_tables
    assert ("ops", "restore_pending") not in created_tables

    # FIPS-safe ops.new_id
    assert "uuid_send(gen_random_uuid())" in code

    # R5-01 session_seal CHECK constraints
    seal_block = re.search(r"CREATE\s+TABLE\s+auth\.session_seal\s*\((.*?)\)\s*WITH", code, re.S)
    assert seal_block is not None
    assert "factor_count BETWEEN 1 AND 8" in seal_block.group(1)
    assert "aal >= 2" in seal_block.group(1)

    # All 42 Q1-Q34 indexes created
    created_indexes = set(re.findall(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+([a-z0-9_]+)\s+ON\s+", code))
    assert created_indexes == EXPECTED_Q_INDEXES

    # Every function in 0001 sets search_path = pg_catalog, pg_temp and is not SECURITY DEFINER
    fn_headers = re.findall(r"CREATE\s+FUNCTION\s+[a-z_]+\.[a-z_]+\([^)]*\).*?AS\s+\$\$", code, re.S)
    assert len(fn_headers) >= 16
    for hdr in fn_headers:
        assert "SET search_path = pg_catalog, pg_temp" in hdr, f"Missing safe search_path: {hdr}"
        assert "SECURITY DEFINER" not in hdr.upper(), f"0001 sw_owner functions must not be SECURITY DEFINER: {hdr}"


def test_0001_base_sql_seeds_match_codebase_and_contract():
    code = _strip_sql_comments(BASE_SQL_PATH.read_text(encoding="utf-8"))

    # audit.kind in 0001_base.sql: exact 78 base kinds (passkey kinds are added later in 0005_webauthn.sql)
    kind_block = re.search(r"INSERT\s+INTO\s+audit\.kind\s*\(name,\s*security\)\s*VALUES(.*?);", code, re.S)
    assert kind_block is not None
    seeded_kinds = {
        name: (sec.lower() == "true")
        for name, sec in re.findall(r"\('([a-z0-9_.]+)'\s*,\s*(true|false)\)", kind_block.group(1))
    }
    webauthn_kinds = {"auth.passkey_cloned", "auth.recovery_under_phr"}
    expected_kinds = {k: event_kinds.is_security(k) for k in event_kinds.KINDS if k not in webauthn_kinds}
    for k in NEW_SECURITY_KINDS:
        expected_kinds[k] = True
    assert len(expected_kinds) == 78
    assert seeded_kinds == expected_kinds
    assert sum(1 for v in seeded_kinds.values() if not v) == 41
    assert sum(1 for v in seeded_kinds.values() if v) == 37

    # ops.task_grant: exact 11 grants including ('helper_r', 'maintenance')
    tg_block = re.search(r"INSERT\s+INTO\s+ops\.task_grant\s*\(process,\s*task\)\s*VALUES(.*?);", code, re.S)
    assert tg_block is not None
    seeded_tg = set(re.findall(r"\('([a-z_]+)'\s*,\s*'([a-z_]+)'\)", tg_block.group(1)))
    assert ("helper_r", "maintenance") in seeded_tg
    assert seeded_tg == EXPECTED_TASK_GRANTS

    # policy.function: exact 30 functions from rbac.SECTIONS
    fn_block = re.search(r"INSERT\s+INTO\s+policy\.function\s*\(name,\s*section\)\s*VALUES(.*?);", code, re.S)
    assert fn_block is not None
    seeded_fns = dict(re.findall(r"\('([a-z._]+)'\s*,\s*'([a-z]+)'\)", fn_block.group(1)))
    expected_fns = {fn: sec for sec, fns in rbac.SECTIONS.items() if sec != "production" for fn in fns}
    assert seeded_fns == expected_fns

    # policy.role: exact 4 BUILTIN_ROLES + 7 DEVICE_ROLES
    role_block = re.search(r"INSERT\s+INTO\s+policy\.role\s*\(id,\s*name,\s*builtin,\s*device\)\s*VALUES(.*?);", code, re.S)
    assert role_block is not None
    seeded_roles = {
        rid: (name, b == "true", d == "true")
        for rid, name, b, d in re.findall(r"\('([a-z0-9_-]+)'\s*,\s*'([^']+)'\s*,\s*(true|false)\s*,\s*(true|false)\)", role_block.group(1))
    }
    expected_roles = {}
    for rid, r in rbac.BUILTIN_ROLES.items():
        expected_roles[rid] = (r["name"], True, False)
    for rid, r in rbac.DEVICE_ROLES.items():
        expected_roles[rid] = (r["name"], True, True)
    assert seeded_roles == expected_roles


def test_bootstrap_sql_defines_exact_11_roles_and_database():
    sql = BOOTSTRAP_SQL_PATH.read_text(encoding="utf-8")
    assert r"\set ON_ERROR_STOP on" in sql
    assert "sw_report" not in sql

    listed = {
        name: (login == "true")
        for name, login in re.findall(r"\('(sw_[a-z_]+)'\s*,\s*(true|false)\)", sql)
    }
    assert listed == EXPECTED_ROLES
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT" in sql
    assert "GRANT pg_use_reserved_connections TO sw_helper_w, sw_owner WITH INHERIT TRUE;" in sql
    for definer in ("sw_views", "sw_ctx", "sw_mint", "sw_api"):
        assert re.search(rf"GRANT\s+{definer}\s+TO\s+sw_owner\s+WITH\s+INHERIT\s+FALSE,\s*SET\s+TRUE;", sql)
    assert "CREATE DATABASE spoolwarden OWNER sw_owner" in sql
    assert "ALTER DATABASE spoolwarden SET timezone = 'UTC';" in sql
    assert "REVOKE ALL ON DATABASE spoolwarden FROM PUBLIC;" in sql


def test_manifest_xml_completeness_and_security_invariants():
    root = DET.fromstring(MANIFEST_XML_PATH.read_text(encoding="utf-8"))
    assert root.tag == "store-manifest"
    assert root.attrib.get("version") == "1"

    # Complete current schema inventory.
    schemas = {el.attrib["name"]: el for el in root.findall("schema")}
    assert set(schemas) == set(EXPECTED_SCHEMAS)
    assert schemas["restore_state"].attrib["backup"] == "none"
    assert schemas["ctx"].attrib["backup"] == "none"
    for name in EXPECTED_DATA_SCHEMAS:
        assert schemas[name].attrib["backup"] == "data"
    for name in EXPECTED_NONE_SCHEMAS:
        assert schemas[name].attrib["backup"] == "none"
    assert LOGIN_ROLES <= set(schemas["restore_state"].attrib["usage"].split())

    tables = {(el.attrib["schema"], el.attrib["name"]): el for el in root.findall("table")}
    assert len(tables) == 261
    assert set(tables) == EXPECTED_TABLES_ALL
    for name in ("scope_deployment", "scope_domain", "scope_membership", "scope_project_map", "scope_pool_map"):
        table = tables[("production", name)]
        assert table.get("backup") == "data"
        assert not table.findall("read") and not table.findall("write")
        readers = {"sw_ctx", "sw_api"} if name == "scope_project_map" else {"sw_ctx"}
        assert {(d.get("role"), d.get("ops")) for d in table.findall("definer")} == {(r, "select") for r in readers}
    for name in ("artifact", "job", "printer_profile"):
        policy = tables[("production", name)].find(f"policy[@name='scope_{name}']")
        assert policy is not None and policy.get("mode") == "restrictive"
        assert set(policy.attrib["roles"].split()) == {"sw_owner", "sw_ctx", "sw_views"}
    for name, writes in WORKSHOP_WRITES.items():
        table = tables[("ops", name)]
        assert table.attrib["backup"] == "data"
        assert {role for read in table.findall("read") for role in read.attrib["role"].split()} == {"service_r", "service_w"}
        assert all(write.attrib["role"] == "service_w" for write in table.findall("write"))
        assert {op for write in table.findall("write") for op in write.attrib["ops"].split()} == writes
        assert any(p.get("mode") == "restrictive" and p.get("command") == "select" for p in table.findall("policy"))

    # Plan Review 2 change 4: restore_state.restore_pending SELECT + policy for all 9 login roles
    rp = tables[("restore_state", "restore_pending")]
    assert rp.attrib["backup"] == "none"
    rp_policies = rp.findall("policy")
    assert any(
        p.attrib["command"] == "select"
        and p.attrib.get("using") == "true"
        and set(p.attrib["roles"].split()) == LOGIN_ROLES
        for p in rp_policies
    )

    # sw_mint has 3 single-command policies on auth.session + SELECT/policy on 4 lookup tables
    sess = tables[("auth", "session")]
    mint_sess_cmds = {
        p.attrib["command"]
        for p in sess.findall("policy")
        if p.attrib.get("roles") == "sw_mint"
    }
    assert mint_sess_cmds == {"select", "insert", "delete"}
    for tbl in (
        ("policy", "document"),
        ("policy", "role"),
        ("identity", "app_user"),
        ("ops", "process_role"),
    ):
        el = tables[tbl]
        assert any(
            d.attrib["role"] == "sw_mint" and "select" in d.attrib["ops"].split()
            for d in el.findall("definer")
        ), f"sw_mint missing SELECT definer grant on {tbl}"
        assert any(
            p.attrib["command"] == "select"
            and p.attrib["roles"] == "sw_mint"
            and p.attrib.get("using") == "true"
            for p in el.findall("policy")
        ), f"sw_mint missing FOR SELECT policy on {tbl}"

    # R5-03: sw_api INSERT/UPDATE/DELETE on audit.condition plus SELECT on its key and raised_by columns only (the
    # upsert's ON CONFLICT (key) and DELETE ... WHERE key read the key, a clear reads who raised the condition;
    # storage design 4.2, sw_api DML inside functions), one
    # single-command policy per command; ZERO SELECT on audit.event
    cond = tables[("audit", "condition")]
    cond_api_def = [d for d in cond.findall("definer") if d.attrib["role"] == "sw_api"]
    assert len(cond_api_def) == 1
    assert set(cond_api_def[0].attrib["ops"].split()) == {"select(key,raised_by)", "insert", "update", "delete"}
    assert "select" not in cond_api_def[0].attrib["ops"].split()
    cond_api_cmds = sorted(
        p.attrib["command"]
        for p in cond.findall("policy")
        if p.attrib.get("roles") == "sw_api"
    )
    assert cond_api_cmds == ["delete", "insert", "select", "update"]

    ev = tables[("audit", "event")]
    ev_api_def = [d for d in ev.findall("definer") if d.attrib["role"] == "sw_api"]
    assert len(ev_api_def) == 1
    assert set(ev_api_def[0].attrib["ops"].split()) == {"insert"}
    assert "select" not in ev_api_def[0].attrib["ops"].split()

    # policy.config_secret task directory ONLY
    cs = tables[("policy", "config_secret")]
    cs_api = [d for d in cs.findall("definer") if d.attrib["role"] == "sw_api"]
    assert len(cs_api) == 1 and cs_api[0].attrib.get("tasks") == "directory"

    # ctx.key backup="none", not readable by backup or helper
    ck = tables[("ctx", "key")]
    assert ck.attrib["backup"] == "none"
    assert ck.attrib.get("backup-select") == "false"
    assert ck.attrib.get("helper-access") == "false"

    # Exact CONTRACT §5.4 function grants
    fn_section = root.find("functions")
    assert fn_section is not None
    funcs = {(f.attrib["schema"], f.attrib["name"]): f for f in fn_section.findall("function")}
    assert ("api", "condition_set") not in funcs

    # ZERO grant on ctx._mac, ctx._set, ctx._get
    for internal in ("_mac", "_set", "_get"):
        assert funcs[("ctx", internal)].attrib["execute"].strip() == ""

    # ZERO api.* grants to any read role
    for (schema, name), f in funcs.items():
        grants = set(f.attrib["execute"].split())
        if schema == "api":
            assert not (grants & READ_ROLES), f"Read role granted EXECUTE on api.{name}: {grants & READ_ROLES}"

    # api.revoked_at -> sw_service_w only
    assert set(funcs[("api", "revoked_at")].attrib["execute"].split()) == {"sw_service_w"}
    # api.config_secret_get -> sw_service_w, task:directory only
    assert set(funcs[("api", "config_secret_get")].attrib["execute"].split()) == {"sw_service_w"}
    assert funcs[("api", "config_secret_get")].attrib.get("context") == "task:directory"
    # auth.session_mint -> sw_helper_w, sw_api only (never sw_service_w)
    assert set(funcs[("auth", "session_mint")].attrib["execute"].split()) == {"sw_helper_w", "sw_api"}


# ============================================================================
# Live PostgreSQL schema and trigger tests (run via sw_pg plugin on Linux)
# ============================================================================

def _insert_policy_doc(cur, *, admins_local_only: bool = False) -> int:
    doc = "<enterprise-policy version='1'/>"
    cur.execute(
        """
        INSERT INTO policy.document (
          actor_type, actor_id, actor_name, reason, document, document_sha256,
          toggles_on, admins_local_only, password_max_age_days,
          browser_idle_s, browser_abs_s, client_sliding_s, client_abs_s,
          sso_client_sliding_s, sso_client_abs_s, max_sessions_per_user,
          manager_min_aal, admin_min_aal, audit_keep_days
        ) VALUES (
          'installer', 'test', 'test', 'test', %s, %s,
          ARRAY['multiuser_login'], %s, 0,
          1800, 28800, 86400, 604800,
          86400, 604800, 10,
          1, 1, 400
        ) RETURNING version
        """,
        (doc, hashlib.sha256(doc.encode("utf-8")).digest(), admins_local_only),
    )
    return cur.fetchone()[0]


def _insert_user(
    cur,
    *,
    username: str,
    role_id: str = "viewer",
    source: str = "local",
    issuer: str | None = None,
    subject: str | None = None,
    active: bool = True,
) -> str:
    if source != "local":
        issuer = issuer or f"https://idp.example/{source}"
        subject = subject or f"sub-{username}"
    cur.execute(
        """
        INSERT INTO identity.app_user (username, source, issuer, subject, role_id, active)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (username, source, issuer, subject, role_id, active),
    )
    return cur.fetchone()[0]


def _insert_session(
    cur,
    *,
    user_id: str,
    seed: str,
    kind: str = "browser",
    auth_method: str = "local",
    aal: int = 1,
    amr: list[str] | None = None,
    phishing_resistant: bool = False,
) -> tuple[str, bytes]:
    tok_hash = hashlib.sha256(seed.encode("utf-8")).digest()
    now = datetime.now(timezone.utc)
    cur.execute(
        """
        INSERT INTO auth.session (
          token_hash, user_id, kind, client_type, auth_method, amr, aal,
          phishing_resistant, auth_time, expires_at, abs_expires_at, idle_s, sliding_s
        ) VALUES (
          %s, %s, %s, 'browser', %s, %s, %s,
          %s, %s, %s, %s, 1800, 0
        ) RETURNING id
        """,
        (
            tok_hash,
            user_id,
            kind,
            auth_method,
            amr or ["pwd"],
            aal,
            phishing_resistant,
            now,
            now + timedelta(hours=1),
            now + timedelta(hours=8),
        ),
    )
    return cur.fetchone()[0], tok_hash


def test_pg_schemas_tables_indexes_and_roles(pg_db, pg_role_conn):
    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT nspname FROM pg_catalog.pg_namespace
                 WHERE nspname NOT LIKE 'pg_%' AND nspname <> 'information_schema'
                """
            )
            schemas = {r[0] for r in cur.fetchall()}
            assert "public" not in schemas
            assert schemas == set(EXPECTED_SCHEMAS)

            cur.execute(
                """
                SELECT n.nspname, c.relname
                  FROM pg_catalog.pg_class c
                  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                 WHERE c.relkind IN ('r', 'p')
                   AND NOT c.relispartition
                   AND n.nspname = ANY (%s)
                """,
                (list(EXPECTED_SCHEMAS),),
            )
            tables = {(r[0], r[1]) for r in cur.fetchall()}
            assert tables == EXPECTED_TABLES_ALL

            cur.execute(
                """
                SELECT indexname FROM pg_catalog.pg_indexes
                 WHERE schemaname = ANY (%s)
                """,
                (list(EXPECTED_SCHEMAS),),
            )
            indexes = {r[0] for r in cur.fetchall()}
            assert EXPECTED_Q_INDEXES <= indexes

            cur.execute(
                """
                SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
                       rolreplication, rolbypassrls, rolinherit
                  FROM pg_catalog.pg_roles
                 WHERE rolname LIKE 'sw_%'
                """
            )
            roles = cur.fetchall()
            assert {r[0]: r[1] for r in roles} == EXPECTED_ROLES
            for row in roles:
                assert row[2:] == (False, False, False, False, False, False), f"Unsafe role flags on {row[0]}: {row}"


def test_pg_restore_state_isolation_and_login_role_select(pg_db, pg_role_conn):
    with pg_role_conn("sw_owner") as owner:
        with owner.cursor() as cur:
            cur.execute(
                """
                INSERT INTO restore_state.restore_pending (restore_id, step, dump_sha256)
                VALUES ('rst_01', 'started', %s)
                """,
                (b"\x11" * 32,),
            )
        owner.commit()

    for role in sorted(LOGIN_ROLES):
        with pg_role_conn(role) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT restore_id, step FROM restore_state.restore_pending")
                row = cur.fetchone()
                assert row == ("rst_01", "started"), f"Login role {role} could not read restore_state.restore_pending"


def test_pg_seeds_audit_kind_task_grant_roles_and_new_id(pg_db, pg_role_conn):
    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT name, security FROM audit.kind")
            kinds = dict(cur.fetchall())
            assert set(kinds) == set(event_kinds.catalogue_names())
            for k in event_kinds.KINDS:
                assert kinds[k] == event_kinds.is_security(k)
            for k in NEW_SECURITY_KINDS:
                assert kinds[k] is True

            cur.execute("SELECT process, task FROM ops.task_grant")
            assert set(cur.fetchall()) == EXPECTED_TASK_GRANTS | {
                ("service_r", "production_gateway"),
                ("service_w", "production_ingest"), ("service_w", "production_cost_capture"),
                ("service_w", "production_artifact_seal"), ("service_w", "production_run_observe"),
                ("service_w", "production_receipt_retention"), ("service_w", "production_dispatch"),
                ("service_w", "production_automation"), ("service_w", "production_telemetry_ingest"),
                ("service_w", "production_maintenance_tick"), ("service_w", "production_analytics_rollup"),
            }

            cur.execute("SELECT coalesce(canonical_key,name), section FROM policy.function")
            assert dict(cur.fetchall()) == {fn: sec for sec, fns in rbac.SECTIONS.items() for fn in fns}

            cur.execute("SELECT id, builtin, device, admin_class FROM policy.role")
            role_rows = {r[0]: (r[1], r[2], r[3]) for r in cur.fetchall()}
            assert role_rows["administrator"] == (True, False, True)
            for rid in ("operator", "viewer", "sync"):
                assert role_rows[rid] == (True, False, False)
            for rid in rbac.DEVICE_ROLES:
                assert role_rows[rid] == (True, True, False)

            cur.execute("SELECT last_id, chain_id, chain_hash FROM audit.chain_head")
            assert cur.fetchone() == (0, 0, b"\x00" * 32)

            # FIPS-safe ops.new_id
            for prefix in ("usr", "ses", "sa", "cr"):
                cur.execute("SELECT ops.new_id(%s) FROM generate_series(1, 50)", (prefix,))
                ids = [r[0] for r in cur.fetchall()]
                assert len(set(ids)) == 50
                for val in ids:
                    assert re.fullmatch(rf"{prefix}_[0-9a-f]{{16}}", val), f"Unexpected id: {val}"


def test_pg_role_admin_class_derive_guard_and_builtin_immutable(pg_db, pg_role_conn):
    import psycopg

    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            # INSERT trying to smuggle admin_class = true is forced to false
            cur.execute(
                "INSERT INTO policy.role (id, name, admin_class) VALUES ('custom_a', 'Custom A', true) RETURNING admin_class"
            )
            assert cur.fetchone()[0] is False

            # Direct UPDATE of admin_class is refused
            cur.execute("SAVEPOINT sp1")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("UPDATE policy.role SET admin_class = true WHERE id = 'custom_a'")
            cur.execute("ROLLBACK TO SAVEPOINT sp1")

            # Matrix of section/function overrides compared against rbac.is_admin_permissions
            cases = [
                ({"spools": 2, "devices": 1, "system": 1, "enterprise": 0}, {}),
                ({"devices": 0}, {"devices.paired": 2}),
                ({"devices": 2}, {"devices.paired": 1}),
                ({"enterprise": 2}, {fn: 1 for fn in rbac.SECTIONS["enterprise"]}),
                ({"system": 2}, {}),
                ({"system": 1}, {"system.logs": 2}),
            ]
            for idx, (sections, functions) in enumerate(cases):
                rid = f"matrix_{idx}"
                cur.execute("INSERT INTO policy.role (id, name) VALUES (%s, %s)", (rid, rid))
                for sec, lvl in sections.items():
                    cur.execute(
                        "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES (%s, 'section', %s, %s)",
                        (rid, sec, lvl),
                    )
                for fn, lvl in functions.items():
                    cur.execute(
                        "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES (%s, 'function', %s, %s)",
                        (rid, fn, lvl),
                    )
                cur.execute("SELECT admin_class FROM policy.role WHERE id = %s", (rid,))
                actual = cur.fetchone()[0]
                eff = {
                    fn: functions.get(fn, sections.get(sec, 0))
                    for sec, fns in rbac.SECTIONS.items()
                    for fn in fns
                }
                assert actual is rbac.is_admin_permissions(eff), f"Mismatch on case {idx}"

            # Deleting an admin function override drops admin_class back to false
            cur.execute("DELETE FROM policy.role_grant WHERE role_id = 'matrix_1' AND name = 'devices.paired'")
            cur.execute("SELECT admin_class FROM policy.role WHERE id = 'matrix_1'")
            assert cur.fetchone()[0] is False

            # Built-in roles and grants are immutable
            for stmt in (
                "UPDATE policy.role SET name = 'Hacked' WHERE id = 'viewer'",
                "DELETE FROM policy.role WHERE id = 'viewer'",
                "INSERT INTO policy.role (id, name, builtin) VALUES ('fake_bi', 'Fake', true)",
                "UPDATE policy.role_grant SET level = 2 WHERE role_id = 'viewer' AND name = 'system'",
                "DELETE FROM policy.role_grant WHERE role_id = 'viewer' AND name = 'system'",
            ):
                cur.execute("SAVEPOINT sp_bi")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(stmt)
                cur.execute("ROLLBACK TO SAVEPOINT sp_bi")


def test_pg_device_role_not_admin_and_role_device_admin_guard(pg_db, pg_role_conn):
    import psycopg

    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            ver = _insert_policy_doc(cur, admins_local_only=False)
            cur.execute("INSERT INTO policy.role (id, name) VALUES ('dev_custom', 'Dev Custom')")

            # Every one of the 7 device kinds refuses an admin-class role
            for kind in DEVICE_KINDS:
                cur.execute("SAVEPOINT sp_dev")
                with pytest.raises(psycopg.errors.CheckViolation):
                    cur.execute(
                        "INSERT INTO policy.device_role (version, kind, role_id) VALUES (%s, %s, 'administrator')",
                        (ver, kind),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_dev")

            # Assigning non-admin role to a device kind succeeds
            cur.execute(
                "INSERT INTO policy.device_role (version, kind, role_id) VALUES (%s, 'cli_role', 'dev_custom')",
                (ver,),
            )

            # Promoting that role to admin-class is refused by role_device_admin_guard
            cur.execute("SAVEPOINT sp_promote")
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute(
                    "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES ('dev_custom', 'function', 'system.settings', 2)"
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_promote")


def test_pg_user_role_and_role_raise_end_sessions(pg_db, pg_role_conn):
    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO policy.role (id, name) VALUES ('custom_r', 'Custom R')")
            cur.execute(
                "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES ('custom_r', 'section', 'spools', 1)"
            )
            uid = _insert_user(cur, username="alice", role_id="custom_r", source="oidc")
            sid, _ = _insert_session(cur, user_id=uid, seed="s1", auth_method="oidc")

            # Rewriting the same role_id while active does NOT end sessions
            cur.execute("UPDATE identity.app_user SET role_id = 'custom_r', display_name = 'Alice' WHERE id = %s", (uid,))
            cur.execute("SELECT count(*) FROM auth.session WHERE id = %s", (sid,))
            assert cur.fetchone()[0] == 1

            # Changing role_id ends sessions
            cur.execute("UPDATE identity.app_user SET role_id = 'viewer' WHERE id = %s", (uid,))
            cur.execute("SELECT count(*) FROM auth.session WHERE user_id = %s", (uid,))
            assert cur.fetchone()[0] == 0

            # Deactivating user ends sessions (and cascades seals)
            sid2, th2 = _insert_session(cur, user_id=uid, seed="s2", auth_method="oidc", aal=2, amr=["pwd", "otp"])
            now = datetime.now(timezone.utc)
            cur.execute(
                """
                INSERT INTO auth.session_seal (session_id, token_hash, user_id, factor_count, aal, amr, idle_s, expires_at)
                VALUES (%s, %s, %s, 2, 2, ARRAY['pwd','otp'], 1800, %s)
                """,
                (sid2, th2, uid, now + timedelta(hours=1)),
            )
            cur.execute("UPDATE identity.app_user SET active = false WHERE id = %s", (uid,))
            cur.execute("SELECT count(*) FROM auth.session WHERE user_id = %s", (uid,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM auth.session_seal WHERE user_id = %s", (uid,))
            assert cur.fetchone()[0] == 0

            # Raising a role's effective grant ends sessions of role holders
            uid2 = _insert_user(cur, username="bob", role_id="custom_r", source="local")
            sid3, _ = _insert_session(cur, user_id=uid2, seed="s3")
            cur.execute(
                "UPDATE policy.role_grant SET level = 2 WHERE role_id = 'custom_r' AND scope = 'section' AND name = 'spools'"
            )
            cur.execute("SELECT count(*) FROM auth.session WHERE id = %s", (sid3,))
            assert cur.fetchone()[0] == 0


def test_pg_admins_local_only_guard(pg_db, pg_role_conn):
    import psycopg

    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            _insert_policy_doc(cur, admins_local_only=True)
            cur.execute("INSERT INTO policy.role (id, name) VALUES ('promo_r', 'Promo R')")

            # Non-local user with admin-class role refused on INSERT
            for src in ("ldap", "saml", "oidc", "scim"):
                cur.execute("SAVEPOINT sp_alo")
                with pytest.raises(psycopg.errors.CheckViolation):
                    _insert_user(cur, username=f"fed_{src}", role_id="administrator", source=src)
                cur.execute("ROLLBACK TO SAVEPOINT sp_alo")

            # Non-local user with non-admin role succeeds
            fed_uid = _insert_user(cur, username="fed_ok", role_id="promo_r", source="oidc")

            # Updating non-local user to admin-class role refused
            cur.execute("SAVEPOINT sp_upd_role")
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute("UPDATE identity.app_user SET role_id = 'administrator' WHERE id = %s", (fed_uid,))
            cur.execute("ROLLBACK TO SAVEPOINT sp_upd_role")

            # Promoting promo_r to admin-class while held by non-local user refused
            cur.execute("SAVEPOINT sp_promo")
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute(
                    "INSERT INTO policy.role_grant (role_id, scope, name, level) VALUES ('promo_r', 'function', 'enterprise.users', 2)"
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_promo")

            # Local admin succeeds
            local_uid = _insert_user(cur, username="loc_admin", role_id="administrator", source="local")
            assert local_uid.startswith("usr_")


def test_pg_credential_local_only_and_source_guard(pg_db, pg_role_conn):
    import psycopg

    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            for src in ("ldap", "saml", "oidc", "scim"):
                uid = _insert_user(cur, username=f"u_{src}", source=src)
                for ctype in ("password", "totp", "recovery_codes"):
                    cur.execute("SAVEPOINT sp_cred")
                    with pytest.raises(psycopg.errors.CheckViolation):
                        cur.execute(
                            "INSERT INTO identity.credential (user_id, type, state) VALUES (%s, %s, 'active')",
                            (uid, ctype),
                        )
                    cur.execute("ROLLBACK TO SAVEPOINT sp_cred")

            loc_uid = _insert_user(cur, username="u_local", source="local")
            cur.execute(
                "INSERT INTO identity.credential (user_id, type, state) VALUES (%s, 'password', 'active')",
                (loc_uid,),
            )
            cur.execute("SAVEPOINT sp_src")
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute(
                    "UPDATE identity.app_user SET source = 'oidc', issuer = 'https://idp', subject = 's1' WHERE id = %s",
                    (loc_uid,),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_src")


def test_pg_session_guard_and_session_seal_checks(pg_db, pg_role_conn):
    import psycopg

    with pg_role_conn("sw_owner") as owner:
        with owner.cursor() as cur:
            uid = _insert_user(cur, username="seal_user", source="local")
            sid, th = _insert_session(cur, user_id=uid, seed="seal-s1", aal=1, amr=["pwd"])
            now = datetime.now(timezone.utc)

            # session_seal CHECKs: factor_count 0 and 9 refused; aal 1 refused; factor_count 1 with aal 2 accepted (R5-01)
            for fc, aal in ((0, 2), (9, 2), (2, 1)):
                cur.execute("SAVEPOINT sp_sc")
                with pytest.raises(psycopg.errors.CheckViolation):
                    cur.execute(
                        """
                        INSERT INTO auth.session_seal (session_id, token_hash, user_id, factor_count, aal, amr, idle_s, expires_at)
                        VALUES (%s, %s, %s, %s, %s, ARRAY['pwd','otp'], 1800, %s)
                        """,
                        (sid, th, uid, fc, aal, now + timedelta(hours=1)),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_sc")

            cur.execute(
                """
                INSERT INTO auth.session_seal (session_id, token_hash, user_id, factor_count, aal, amr, idle_s, expires_at)
                VALUES (%s, %s, %s, 1, 2, ARRAY['hwk'], 1800, %s)
                """,
                (sid, th, uid, now + timedelta(hours=1)),
            )

            # Non-helper cannot raise aal or mutate immutable session columns
            cur.execute("SAVEPOINT sp_imm")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("UPDATE auth.session SET aal = 2 WHERE id = %s", (sid,))
            cur.execute("ROLLBACK TO SAVEPOINT sp_imm")

            cur.execute("SAVEPOINT sp_imm2")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute("UPDATE auth.session SET auth_method = 'oidc' WHERE id = %s", (sid,))
            cur.execute("ROLLBACK TO SAVEPOINT sp_imm2")

            # Non-helper can touch last_seen_at within abs_expires_at
            cur.execute("UPDATE auth.session SET last_seen_at = now() WHERE id = %s", (sid,))
        owner.commit()

    # sw_helper_w can step up session and advance seal, but cannot downgrade
    with pg_role_conn("sw_helper_w") as helper:
        with helper.cursor() as cur:
            cur.execute(
                """
                UPDATE auth.session
                   SET aal = 2, amr = ARRAY['pwd', 'otp'], phishing_resistant = true, auth_time = auth_time + interval '5 seconds'
                 WHERE id = %s
                """,
                (sid,),
            )
            cur.execute("SAVEPOINT sp_down")
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute("UPDATE auth.session SET aal = 1 WHERE id = %s", (sid,))
            cur.execute("ROLLBACK TO SAVEPOINT sp_down")

            cur.execute("SAVEPOINT sp_amr")
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute("UPDATE auth.session SET amr = ARRAY['otp'] WHERE id = %s", (sid,))
            cur.execute("ROLLBACK TO SAVEPOINT sp_amr")

            cur.execute(
                "UPDATE auth.session_seal SET last_used_at = last_used_at + interval '10 seconds' WHERE session_id = %s",
                (sid,),
            )
        helper.commit()


def test_pg_append_only_and_monotonic_triggers(pg_db, pg_role_conn):
    import psycopg

    with pg_role_conn("sw_owner") as conn:
        with conn.cursor() as cur:
            ver = _insert_policy_doc(cur)
            cur.execute(
                "INSERT INTO policy.source_setting (version, source, jit, default_role) VALUES (%s, 'oidc', false, 'viewer')",
                (ver,),
            )
            cur.execute(
                "INSERT INTO policy.group_rule (version, source, kind, ord, group_exact, role_id) VALUES (%s, 'oidc', 'rule', 1, 'G', 'viewer')",
                (ver,),
            )
            cur.execute(
                "INSERT INTO policy.device_role (version, kind, role_id) VALUES (%s, 'cli_role', 'device-cli')",
                (ver,),
            )
            for stmt in (
                f"UPDATE policy.document SET reason = 'x' WHERE version = {ver}",
                f"DELETE FROM policy.document WHERE version = {ver}",
                "TRUNCATE policy.document CASCADE",
                f"UPDATE policy.source_setting SET jit = true WHERE version = {ver}",
                f"DELETE FROM policy.group_rule WHERE version = {ver}",
                f"DELETE FROM policy.device_role WHERE version = {ver}",
            ):
                cur.execute("SAVEPOINT sp_ao")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(stmt)
                cur.execute("ROLLBACK TO SAVEPOINT sp_ao")

            # audit.prune_log append-only
            cur.execute(
                "INSERT INTO audit.prune_log (partition_name, below_id, removed, keep_days) VALUES ('event_y2025m01', 10, 10, 365)"
            )
            for stmt in (
                "UPDATE audit.prune_log SET removed = 0",
                "DELETE FROM audit.prune_log",
                "TRUNCATE audit.prune_log",
            ):
                cur.execute("SAVEPOINT sp_pl")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(stmt)
                cur.execute("ROLLBACK TO SAVEPOINT sp_pl")

            # identity.service_account_disable: UPDATE raises, DELETE succeeds
            cur.execute(
                """
                INSERT INTO identity.service_account (name, token_hash, role_id, created_by)
                VALUES ('sa1', %s, 'viewer', 'cli') RETURNING id
                """,
                (b"\x22" * 32,),
            )
            sa_id = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO identity.service_account_disable (service_account_id, reason) VALUES (%s, 'compromised')",
                (sa_id,),
            )
            cur.execute("SAVEPOINT sp_sa")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                cur.execute(
                    "UPDATE identity.service_account_disable SET reason = 'other' WHERE service_account_id = %s",
                    (sa_id,),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_sa")
            cur.execute("DELETE FROM identity.service_account_disable WHERE service_account_id = %s", (sa_id,))

            # auth.session_revocation monotonic
            t1 = datetime.now(timezone.utc)
            cur.execute("INSERT INTO auth.session_revocation (subject, at) VALUES ('*', %s)", (t1,))
            cur.execute("SAVEPOINT sp_rev")
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute(
                    "UPDATE auth.session_revocation SET at = %s WHERE subject = '*'",
                    (t1 - timedelta(seconds=10),),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_rev")
            cur.execute(
                "UPDATE auth.session_revocation SET at = %s WHERE subject = '*'",
                (t1 + timedelta(seconds=10),),
            )


def test_production_restore_orders_profile_dependents(tmp_path):
    from spoolwarden.enterprise.store.restore.pg_dump_restore import _select_restore_toc

    tables = ("gateway_endpoint", "external_run", "endpoint_binding", "usage_receipt",
              "observation_checkpoint", "printer_profile")
    entries = [f"{i}; 0 {i} TABLE DATA production {table} sw_owner" for i, table in enumerate(tables, 1)]
    listing = tmp_path / "restore.list"
    selected = _select_restore_toc(entries, listing)
    assert selected == {("production", table) for table in tables}
    restored = [line.split()[-2] for line in listing.read_text().splitlines()]
    assert restored.index("printer_profile") < restored.index("endpoint_binding")
    assert restored[-1] == "gateway_endpoint"
    assert sorted(restored) == sorted(tables)
