"""The load of a restore (F112): no trigger of ours changes what is loaded, and every backup can be restored.

The first test fills every table a dump carries (the reservation and the scoping by the program, the moved stores by the
shared fixture, the rest from the catalogue), backs the Hub up and restores it with the real command."""
from __future__ import annotations

import json
import random
import re
import uuid

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import config, safe_fs
from spoolwarden.enterprise import store
from spoolwarden.enterprise.secrets_store import encrypt_secret
from spoolwarden.enterprise.store import restore
from spoolwarden.enterprise.store.restore import pg_dump_restore, steps
from spoolwarden.enterprise.store.restore.models import _SEEDED_TABLES
from spoolwarden.plugins.print_management import scope_admin
from test_enterprise_pg_job_lifecycle import _session
from test_enterprise_pg_reservations import _plan_and_assign, _ready_assignment
from test_enterprise_pg_restore_scope import _ci, _dump, _release, _seed_policy
from test_w01_t08_3_pg import hub  # noqa: F401 - hub is a fixture

# every trigger of ours and how it is set; PostgreSQL's own are internal
_STATES = ("SELECT tgrelid::regclass::text, tgname::text, tgenabled::text FROM pg_catalog.pg_trigger "
           "WHERE NOT tgisinternal ORDER BY 1, 2")
_SHA = "a" * 64      # a value for the columns that hold a digest
# the values the filler tries for a column, by its type's name; the literals of the table's checks are tried too
_VALUES = {
    "text": ["x", _SHA, "b" * 64, "a" * 32, "{}", "[]", "a" * 43 + "=", "/x", "https://x.invalid", "1", "AA", "",
             str(uuid.UUID(int=1)), "2026-01", "2026-01-02T00:00:00+00:00", "usr_" + "a" * 16],
    "bigint": [1, 2, 0, 100],
    "integer": [1, 2, 0, 100],
    "smallint": [1, 0, 2],
    "numeric": [1, 0, 2, 100],
    "double precision": [1.0, 0.0, 2.0],
    "real": [1.0, 0.0],
    "boolean": [True, False],
    "uuid": [str(uuid.UUID(int=n)) for n in (1, 2, 3)],
    "bytea": [b"a" * 32, b"b" * 32, b"x", b"a" * 16, b"a" * 64],
    "jsonb": ["{}", "[]", '{"a": 1}', "[1]", '"x"'],
    "json": ["{}", "[]"],
    "timestamp with time zone": ["2026-01-02T00:00:00+00:00", "2036-01-02T00:00:00+00:00",
                                 "2026-01-03T00:00:00+00:00"],
    "date": ["2026-01-02", "2026-01-03"],
    "interval": ["1 hour", "0"],
    "inet": ["192.0.2.1"],
    "cidr": ["192.0.2.0/24"],
    "text[]": [[], ["x"], ["pwd"]],
    "bigint[]": [[], [1]],
    "integer[]": [[], [1]],
    "uuid[]": [[]],
}
_DAY, _LATER = "2026-01-02T00:00:00+00:00", "2036-01-02T00:00:00+00:00"     # when a row was made; kept until
# the columns whose checks no tried value meets (a shape, or two columns that must agree), by table
_SHAPED: dict[str, dict[str, object]] = {
    "identity.credential_password": {"type": "password", "phc": "$scrypt$ln=15,r=8,p=1$" + "a" * 16 + "$" + "a" * 43},
    "identity.credential_totp": {"type": "totp", "seed_enc": "enc:v2:AAAA"},
    "identity.credential_webauthn": {"type": "webauthn", "cred_id": b"a" * 32, "public_key": b"b" * 32,
                                     "rp_id": "x.invalid", "aaguid": None},
    "identity.recovery_code": {"type": "recovery_codes", "n": 1, "code_hash": "$s1$x"},
    "inventory.save_intent": {"link_state": "linked"},       # an unfinished save or send stops a restore
    "ops.inventory_outbox": {"state": "confirmed"},
    "ops.acme_account": {"key_enc": "enc:v1:AAAA"},
    "policy.config_secret": {"name": "ca_bundle", "value_enc": "enc:v1:AAAA"},
    "production.assignment_rule_set": {"auto_start": False, "definition": "{}", "definition_digest": _SHA,
                                       "mode": "manual", "status": "draft"},
    "production.gateway_endpoint": {"kind": "pool", "physical_binding_id": None, "pool_id": "lab",
                                    "binding_digest": None, "allowed_host": None},
    "production.gateway_protocol_profile": {
        "profile_id": "orca-host", "status": "not_tested", "evidence_level": "D", "evidence_refs": "[]",
        "tls_mode": "strict_ca", "slicer_sha256": _SHA, "plugin_sha256": None, "feature_results": json.dumps(
            dict.fromkeys(("native_status", "upload", "start", "pause_resume_cancel", "material_sync", "camera",
                           "admission_context_retry", "restore_replay_refusal", "executable_policy",
                           "strict_tls_http_wss"), "not_tested"))},
    "production.gateway_virtual_file": {"alias": "sw-" + "a" * 32 + ".gcode", "display_name": "x"},
    "production.inventory_epoch_review": {"authority_id": _SHA, "backend": "native", "ca_fingerprint": _SHA,
                                          "writer_trust": "dedicated_ca_all_spools", "custody_reference": "x",
                                          "snapshot_digest": _SHA},
    "production.report_rollup": {"period_start": _DAY, "period_end": "2026-01-03T00:00:00+00:00",
                                 "retain_until": _LATER, "coverage": "{}", "metrics": "{}", "currency": None,
                                 "unavailable_reasons": "[]", "status": "final"},
    "production.run_inspection": {"correction_of": None},
    "production.submission_review": {"question_id": None, "resolution": "unresolved", "evidence": "x"},
    "production.tariff_version": {"effective_from": _DAY, "effective_to": None, "recorded_at": _DAY,
                                  "retain_until": _LATER, "currency": "EUR", "schedule": "{}"},
    "production.telemetry_sample": {"quality": "valid", "sequence_origin": "device", "source_kind": "meter",
                                    "time_origin": "device", "null_reason": None},
    "production.usage_input": {"consumed_g": 1, "missing_reason": None, "recorded_at": _DAY, "retain_until": _LATER,
                               "observed_at": _DAY, "provisional_until": "2026-01-09T00:00:00+00:00",
                               "correction_of": None},
}
_ATTEMPT = ["attempt_id", "owner_id", "project_key"]     # how a row names the attempt it belongs to
# what a row has to name though no key of its own says so: a key of a table that points at it does
_ALSO_NAMES = {"production.usage_input": [(_ATTEMPT, "production.attempt", _ATTEMPT)],
               "production.usage_source": [(_ATTEMPT[1:], "production.attempt", _ATTEMPT[1:])],
               # an attempt and its claim copy this printer, and a claim is refused where the printer has no guard
               "production.profile_qualification": [(["printer_id"], "production.printer_guard", ["printer_id"])]}
# what a restore changes by design once the loaded tables have been compared with the archive (step 4 and the inert
# copy): nothing comes back wider, work and sends of the old time are not taken up again. Only these may differ.
_CHANGED_BY_A_RESTORE = frozenset((
    "audit.event", "auth.session_revocation", "delivery.pm_webhook_delivery", "delivery.pm_webhook_subscription",
    "delivery.webhook_delivery", "delivery.webhook_rule", "devices.pairing_invite", "devices.station_request",
    "ops.hub_document", "policy.document", "policy.group_rule", "policy.source_setting", "production.artifact_blob_hold",
    "production.attempt", "production.automation_grant", "production.automation_latch", "production.command_intent",
    "production.execution_claim", "production.gateway_client_binding", "production.inventory_authority",
    "production.job", "production.lifecycle_fact", "production.material_reservation", "production.printer_guard",
    "production.readiness", "production.scope_deployment", "production.spool_guard", "production.work_guard",
    "profiles.library_control", "sw_meta.datastore_singleton",
    "production.command_outbox", "production.gateway_endpoint",
    "ops.rule_cursor", "ops.rule_intent"))      # a restore denies pending rule actions and plans from the event head
# the amounts a load with a trigger on would count twice or move on: the same after a restore as in the backup
_AMOUNTS = ("SELECT reserved_g, reconciled_g FROM production.material_reservation ORDER BY 1, 2",
            "SELECT outstanding_g FROM production.spool_guard ORDER BY 1",
            "SELECT department_key, site_key, project_scope FROM production.scope_domain ORDER BY 1, 2, 3")


def _columns(conn, table: str) -> list[tuple]:
    """(name, type, not null, has a default) of the columns a row may give a value."""
    return conn.execute(
        "SELECT a.attname, pg_catalog.format_type(CASE WHEN t.typtype = 'd' THEN t.typbasetype ELSE a.atttypid END, "
        "NULL), a.attnotnull, a.atthasdef OR a.attidentity <> '' FROM pg_catalog.pg_attribute a "
        "JOIN pg_catalog.pg_type t ON t.oid = a.atttypid WHERE a.attrelid = %s::regclass AND a.attnum > 0 "
        "AND NOT a.attisdropped AND a.attgenerated = '' AND a.attidentity <> 'a' ORDER BY a.attnum", (table,)).fetchall()


def _foreign_keys(conn, table: str) -> list[tuple[list[str], str, list[str]]]:
    """(columns, referenced table, referenced columns) of each foreign key."""
    return _ALSO_NAMES.get(table, []) + conn.execute(
        "SELECT (SELECT array_agg(a.attname::text ORDER BY k.n) FROM unnest(c.conkey) WITH ORDINALITY k(num, n) "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num), c.confrelid::regclass::text, "
        "(SELECT array_agg(a.attname::text ORDER BY k.n) FROM unnest(c.confkey) WITH ORDINALITY k(num, n) "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.num) "
        "FROM pg_catalog.pg_constraint c WHERE c.conrelid = %s::regclass AND c.contype = 'f' ORDER BY c.conname",
        (table,)).fetchall()


def _fill_one(conn, table: str, chooser: random.Random) -> str:
    """Put one row into `table`, trying values until its constraints take them; "" or why none was taken."""
    from psycopg import errors, sql

    # every read the chooser draws from is ordered: the same rows on every PostgreSQL version
    columns, keys = _columns(conn, table), _foreign_keys(conn, table)
    checks = " ".join(row[0] for row in conn.execute(
        "SELECT pg_catalog.pg_get_constraintdef(oid) FROM pg_catalog.pg_constraint WHERE conrelid = %s::regclass "
        "AND contype = 'c' ORDER BY conname", (table,)).fetchall())
    literals = [text.replace("''", "'") for text in re.findall(r"'((?:[^']|'')*)'::text", checks)]
    numbers = [int(text) for text in re.findall(r"(?<![\w'.])\d{1,9}(?![\w'.])", checks)]
    shaped, parents = _SHAPED.get(table, {}), []
    for names, target, referenced in keys:
        named = sql.SQL(", ").join(map(sql.Identifier, referenced))
        found = conn.execute(sql.SQL("SELECT {} FROM {} ORDER BY {} LIMIT 500").format(
            named, sql.SQL(target), named)).fetchall()
        parents.append((names, [key for key in found
                                if all(shaped.get(name, value) == value for name, value in zip(names, key))]))
    why = "nothing was tried"
    for attempt in range(6000):
        row: dict[str, object] = {}
        for name, kind, not_null, has_default in columns:
            if (has_default or not not_null) and chooser.random() < (0.8 if attempt < 3000 else 0.4):
                if not has_default:
                    row[name] = None
                continue
            values = list(_VALUES.get(kind, ["x"]))
            if kind == "text":
                values = literals + values if literals and chooser.random() < 0.6 else values
            elif kind in ("bigint", "integer", "smallint", "numeric"):
                values += numbers
            elif kind == "text[]":
                values += [[text] for text in literals]
            row[name] = chooser.choice(values)
        for names, found in sorted(parents, key=lambda parent: len(parent[0])):     # the widest key has the last word
            if found:
                row.update({name: value for name, value in zip(names, chooser.choice(found))
                            if any(name == column[0] for column in columns)})
        row.update(shaped)
        statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.SQL(table), sql.SQL(", ").join(map(sql.Identifier, row)),
            sql.SQL(", ").join([sql.Placeholder()] * len(row))) if row else sql.SQL(
            "INSERT INTO {} DEFAULT VALUES").format(sql.SQL(table))
        try:
            conn.execute(statement, list(row.values()))
            return ""
        except (errors.DatabaseError, TypeError, ValueError) as exc:
            why = str(exc).splitlines()[0]
    return why


def _empty(conn, table: str) -> bool:
    return not conn.execute(f"SELECT EXISTS (SELECT 1 FROM {table})").fetchone()[0]


def _fill_the_rest(conn) -> dict[str, str]:
    """A row in every table a dump carries that has none, parents first; the tables no row could be made for."""
    conn.execute("SET session_replication_role = replica")     # no trigger and no foreign key check while filling
    wanted = sorted(name for name in pg_dump_restore.restore_data_tables()
                    if conn.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0] is not None)
    chooser = random.Random(112)
    done: set[str] = set()
    failed: dict[str, str] = {}

    def visit(table: str) -> None:
        if table in done:
            return
        done.add(table)
        for _names, target, _referenced in _foreign_keys(conn, table):
            visit(target)
        if table in wanted and _empty(conn, table):
            why = _fill_one(conn, table, chooser)
            if why:
                failed[table] = why

    for number, kind in enumerate(("password", "totp", "webauthn", "recovery_codes")):     # one of each to hang on
        conn.execute("INSERT INTO identity.credential (id, user_id, type, state) "
                     "SELECT %s, id, %s, 'active' FROM identity.app_user LIMIT 1", (f"cr_fill{number}", kind))
    for name in wanted:
        visit(name)
    conn.execute("RESET session_replication_role")
    for name in wanted:      # what the load will check: every reference leads somewhere
        for names, target, referenced in _foreign_keys(conn, name):
            here, there = ", ".join(f'c."{n}"' for n in names), ", ".join(f'p."{n}"' for n in referenced)
            given = " AND ".join(f'c."{n}" IS NOT NULL' for n in names)
            if conn.execute(f"SELECT EXISTS (SELECT 1 FROM {name} c WHERE {given} AND NOT EXISTS (SELECT 1 FROM "
                            f"{target} p WHERE ({there}) = ({here})))").fetchone()[0]:
                failed[f"{name} -> {target}"] = f"a row names no row of the referenced table ({', '.join(names)})"
    return failed


@pytest.mark.datastore_record     # the epg fixture binds a record of its own
@pytest.mark.skipif(not safe_fs.supported(), reason="the files are restored on a Linux Hub only")
@pytest.mark.parametrize("mapped", [False, True], ids=["empty-mappings", "filled-mappings"])
def test_a_hub_with_every_table_filled_is_backed_up_and_restored(  # noqa: F811
        hub, pg_store, pg_role_conn, monkeypatch, tmp_path, mapped):
    owner = pg_role_conn("sw_owner", autocommit=True)
    _seed_policy(owner)
    config.save({**NATIVE, "modules": {"server": True, "enterprise": True, "print_management": True}})
    writer = pg_store["service"].write
    uid, token = _session(owner, "restore-load")
    plate, body, _ = _ready_assignment(owner, pg_store, uid, monkeypatch)
    assert _plan_and_assign(writer, token, uid, plate, body)["outcome"] == "ok"      # an open reservation
    domain = {"department_key": "engineering", "site_key": "north", "project_scope": "reviewed"}
    project = {"owner_id": uid, "project_key": "parts"}
    member = {**domain, "user_id": uid}
    scoping = {"enabled": True, "domains": [], "projects": [], "pools": [], "memberships": []}
    if mapped:
        scoping.update(domains=[domain], projects=[{**project, **domain}],
                       pools=[{**project, "pool_id": "lab", "pool_scope": "floor"}],
                       memberships=[{**member, "pool_scope": ""}, {**member, "pool_scope": "floor"}])
    policy_file = tmp_path / "scope.json"
    policy_file.write_text(json.dumps(scoping), encoding="utf-8")
    with owner.transaction(), owner.cursor() as cur:
        scope_admin.replace(cur, 0, *scope_admin.read_policy(policy_file))
    _release(owner)
    for handle in pg_store.values():
        handle.close()
    store.reset_for_tests()

    for table, column, name in (("policy.config_secret", "value_enc", "ca_bundle"),
                                ("ops.acme_account", "key_enc", "acme_account_key")):
        monkeypatch.setitem(_SHAPED[table], column, encrypt_secret(name, "x"))     # a restore opens every secret
    with hub.raw(hub.epg.dbname) as conn:
        failed = _fill_the_rest(conn)
        assert not failed, "\n".join(f"{name}: {why}" for name, why in sorted(failed.items()))
        empty = sorted(name for name in pg_dump_restore.restore_data_tables() if _empty(conn, name))
    assert empty == []

    path = hub.make()
    states = hub.read(_STATES)
    before = hub.rows()
    amounts = [hub.read(query) for query in _AMOUNTS]
    assert amounts[0] and amounts[1]
    assert hub.read("SELECT enabled, revision FROM production.scope_deployment") == [(True, 1)]
    rc, said = hub.restore(path)
    assert rc == 0, said
    assert hub.read(_STATES) == states
    after = hub.rows()
    carried = {name for name in pg_dump_restore.restore_data_tables() if tuple(name.split(".")) not in _SEEDED_TABLES}
    differing = {name for name in carried if after[name] != before[name]}
    assert differing <= _CHANGED_BY_A_RESTORE, sorted(differing - _CHANGED_BY_A_RESTORE)
    assert [hub.read(query) for query in _AMOUNTS] == amounts
    # a dump cannot grant membership, so a restore leaves scoping off: one revision on, and no more
    assert hub.read("SELECT enabled, revision FROM production.scope_deployment") == [(False, 2)]


def test_each_trigger_is_off_during_the_load_and_set_back_as_it_was(pg_db, pg_role_conn):
    owner = pg_role_conn("sw_owner", autocommit=True)
    owner.execute("ALTER TABLE production.scope_domain DISABLE TRIGGER scope_domain_revision")
    owner.execute("ALTER TABLE production.scope_pool_map ENABLE ALWAYS TRIGGER scope_pool_revision")
    owner.execute("ALTER TABLE production.scope_membership ENABLE REPLICA TRIGGER scope_member_revision")
    month = owner.execute("SELECT c.relname::text FROM pg_catalog.pg_inherits i JOIN pg_catalog.pg_class c "
                          "ON c.oid = i.inhrelid WHERE i.inhparent = 'audit.event'::regclass LIMIT 1").fetchone()[0]
    tables = {("production", "scope_domain"), ("production", "scope_pool_map"), ("production", "scope_membership"),
              ("production", "material_reservation"), ("audit", "event"), ("audit", "absent_table")}
    before = owner.execute(_STATES).fetchall()
    inside = {f"{schema}.{table}" for schema, table in tables} | {f"audit.{month}"}
    with owner.transaction(), owner.cursor() as cur:
        with steps._triggers_off(cur, tables):
            cur.execute(_STATES)
            during = [row for row in cur.fetchall() if row[0] in inside]
            assert {row[0] for row in during} >= {f"audit.{month}", "production.material_reservation"}
            assert {row[2] for row in during} == {"D"}, during
    assert owner.execute(_STATES).fetchall() == before
    with pytest.raises(RuntimeError):      # a failure: the transaction takes the switches back
        with owner.transaction(), owner.cursor() as cur, steps._triggers_off(cur, tables):
            raise RuntimeError("a failure in the load")
    assert owner.execute(_STATES).fetchall() == before


def test_a_deferred_check_that_waits_does_not_keep_a_trigger_from_being_set_back(pg_db, pg_role_conn):
    """A table with a deferred check waiting cannot be altered; the check is made first."""
    owner = pg_role_conn("sw_owner", autocommit=True)
    owner.execute("CREATE TABLE production.zz_named (id integer PRIMARY KEY)")
    owner.execute("CREATE TABLE production.zz_naming (id integer REFERENCES production.zz_named "
                  "DEFERRABLE INITIALLY DEFERRED)")
    owner.execute("CREATE TRIGGER zz_history BEFORE UPDATE ON production.zz_naming FOR EACH ROW "
                  "EXECUTE FUNCTION production.keep_manual_evidence()")
    before = owner.execute(_STATES).fetchall()
    with owner.transaction(), owner.cursor() as cur:
        with steps._triggers_off(cur, {("production", "zz_naming")}):
            cur.execute("INSERT INTO production.zz_naming VALUES (1)")     # the row it names comes after it
            cur.execute("INSERT INTO production.zz_named VALUES (1)")
    assert owner.execute(_STATES).fetchall() == before


def test_a_restore_stopped_after_the_load_leaves_no_trigger_off(pg_cluster, pg_db, pg_role_conn, tmp_path, monkeypatch):
    owner = pg_role_conn("sw_owner")
    _seed_policy(owner)
    _release(owner)
    backup = tmp_path / "before.dump"
    _dump(pg_role_conn, backup)

    def boom(step: int, _restore_id: str) -> None:
        if step == 3:
            raise RuntimeError("stopped after the load")

    monkeypatch.setattr(restore.models, "_after_step_hook", boom)
    with pytest.raises(RuntimeError):
        restore.run(backup, marker_path=tmp_path / "marker.xml", work_dir=tmp_path / "work",
                    target_conninfo=_ci(pg_cluster, pg_db), live_conninfo=_ci(pg_cluster, pg_db))
    owner = pg_role_conn("sw_owner", autocommit=True)
    assert [row for row in owner.execute(_STATES).fetchall() if row[2] != "O"] == []


def test_the_schema_holds_nothing_else_that_writes_during_a_load(pg_db, pg_role_conn):
    """A later migration that brings one of these needs the load (restore/steps.py) to handle it first."""
    owner = pg_role_conn("sw_owner", autocommit=True)
    ours = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%%'"
    found = {
        "a rule": f"SELECT r.rulename FROM pg_catalog.pg_rewrite r JOIN pg_catalog.pg_class c ON c.oid = r.ev_class "
                  f"JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE r.rulename <> '_RETURN' AND {ours}",
        "an event trigger": "SELECT evtname FROM pg_catalog.pg_event_trigger",
        "a constraint trigger": "SELECT tgname FROM pg_catalog.pg_trigger WHERE NOT tgisinternal AND tgconstraint <> 0",
        "a sequence that is no column's identity":     # the load sets the identity sequences only
            f"SELECT c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            f"WHERE c.relkind = 'S' AND {ours} AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d "
            f"WHERE d.objid = c.oid AND d.deptype = 'i')",
    }
    for what, query in found.items():
        assert owner.execute(query.replace("%%", "%")).fetchall() == [], what
