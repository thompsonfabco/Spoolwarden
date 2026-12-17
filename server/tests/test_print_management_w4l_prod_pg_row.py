"""RTA-X0083: the status `attempt` block names the attempt's job, so a client can tie a control call to it (0039)."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from spoolwarden.enterprise.store import migrate
from spoolwarden.enterprise.store.repos import production_gateway_clients, production_gateway_status

from test_enterprise_pg_migrations import _fresh_owner_db

# The one key 0039 adds to the attempt object of ctx.production_gateway_status_context (0034 text otherwise).
_ADDED = ",\n               'job_id', (SELECT pl.job_id FROM production.plate pl WHERE pl.plate_id = a.plate_id)"


def _function_facts(cur):
    cur.execute("SELECT pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig, p.provolatile, p.proacl::text, p.prosrc "
                "FROM pg_catalog.pg_proc p WHERE p.oid = 'ctx.production_gateway_status_context(uuid)'::regprocedure")
    return cur.fetchone()


def test_x0083_0039_replaces_only_the_status_context_body_and_reruns_clean(pg_cluster, pg_template_db):
    with _fresh_owner_db(pg_cluster) as (_db_name, db):
        assert migrate.run_migrations(db, to_version=38, pre_dump=False) == 38
        with db.cursor() as cur:
            before = _function_facts(cur)
            cur.execute("SELECT count(*) FROM pg_catalog.pg_proc")
            procs = cur.fetchone()[0]
        assert migrate.run_migrations(db, to_version=39, pre_dump=False) == 39
        with db.cursor() as cur:
            after = _function_facts(cur)
            cur.execute("SELECT count(*) FROM pg_catalog.pg_proc")
            assert cur.fetchone()[0] == procs  # replaced in place, nothing added
        assert after[:5] == before[:5]  # owner, SECURITY DEFINER, search_path, volatility, execute rights
        assert _ADDED in after[5] and after[5].replace(_ADDED, "", 1) == before[5]
        assert migrate.run_migrations(db, to_version=39, pre_dump=False) == 39  # 0039 remains idempotent
        with db.cursor() as cur:
            assert _function_facts(cur) == after
        assert migrate.run_migrations(db, pre_dump=False) == 40  # worker projections leave gateway status intact
        assert migrate.run_migrations(db, pre_dump=False) == 40  # a rerun changes nothing
        with db.cursor() as cur:
            assert _function_facts(cur) == after


def test_x0083_the_status_attempt_block_carries_the_attempt_job_under_the_same_scope(pg_role_conn, pg_store):
    from test_print_management_ownership import _login

    owner, root = pg_role_conn("sw_owner", autocommit=True), pg_role_conn("postgres", autocommit=True)
    sa_id, token, endpoint = "sa_w4lprodjob0001", b"w" * 32, str(uuid4())
    with owner.transaction(), owner.cursor() as cur:
        owner_id, user_token = _login(cur, "w4l-prod-owner", "administrator")
        cur.execute("INSERT INTO identity.service_account(id, owner_id, name, role_id, token_hash, active, expires_at, created_by) "
                    "VALUES(%s, %s, %s, 'administrator', %s, true, %s, %s)",
                    (sa_id, owner_id, sa_id, hashlib.sha256(token).digest(),
                     datetime.now(timezone.utc) + timedelta(days=7), owner_id))
        cur.execute("UPDATE production.control SET recovery_hold = false WHERE singleton")
        cur.execute("INSERT INTO production.printer_profile(printer_id, owner_id, registry_generation, revision, config_digest) "
                    "VALUES('w4l-prn-1', %s, 1, 1, %s)", (owner_id, "c" * 64))
        cur.execute("INSERT INTO production.endpoint_binding(endpoint_id, printer_id, owner_id, revision, enabled) "
                    "VALUES(%s::uuid, 'w4l-prn-1', %s, 1, false)", (endpoint, owner_id))
        cur.execute("INSERT INTO production.gateway_endpoint(endpoint_id, owner_id, slug, display_name, kind, physical_binding_id, "
                    "revision, enabled) VALUES(%s::uuid, %s, 'ep-w4l', 'Endpoint w4l', 'physical', %s::uuid, 1, false)",
                    (endpoint, owner_id, endpoint))
    digest = root.execute("SELECT ctx._production_endpoint_digest('physical', 'w4l-prn-1', %s)", (owner_id,)).fetchone()[0]
    owner.execute("UPDATE production.gateway_endpoint SET binding_digest = %s WHERE endpoint_id = %s", (digest, endpoint))
    with pg_store["helper"].write.helper() as tx:  # a client limited to project A
        assert production_gateway_clients.upsert_binding(
            tx, service_account_id=sa_id, owner_id=owner_id, client_kind="gateway_status",
            allowed_endpoints=(endpoint,), allowed_projects=("proj-a",), allowed_operations=("status",),
            require_mtls=False)["outcome"] == "ok"

    attempt, plate, job, artifact = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
    root.execute("SET session_replication_role = replica")  # the fixture rows skip the lifecycle and foreign-key checks
    try:
        root.execute("INSERT INTO production.plate(plate_id, job_id, artifact_id, owner_id, project_key, ordinal) "
                     "VALUES(%s, %s, %s, %s, 'proj-a', 0)", (plate, job, artifact, owner_id))
        root.execute("INSERT INTO production.attempt(attempt_id, plate_id, artifact_id, approval_id, owner_id, project_key, "
                     "printer_id, qualification_id, configuration_digest, configuration_revision, revision, state) "
                     "VALUES(%s, %s, %s, %s, %s, 'proj-a', 'w4l-prn-1', %s, %s, 1, 2, 'running')",
                     (attempt, plate, artifact, uuid4(), owner_id, uuid4(), "c" * 64))
    finally:
        root.execute("RESET session_replication_role")
    user_hash = hashlib.sha256(user_token.encode()).digest()
    old_keys = {"attempt_id": attempt, "attempt_revision": 2, "state": "running", "observation_id": None}
    for reader in (lambda: pg_store["service"].read.service_account(token, "127.0.0.1", consistency="fresh"),
                   lambda: pg_store["service"].read.user(user_hash, consistency="fresh")):
        with reader() as (tx, _):
            block = production_gateway_status.status_context(tx, endpoint)["attempt"]
        assert block["job_id"] == job  # the attempt's job, the same id the submit receipt returns
        assert {key: block[key] for key in old_keys} == old_keys  # a caller that ignores job_id sees what it saw before
        assert set(block) == set(old_keys) | {"job_id"}

    # The same attempt filed under project B: the project-A client still gets a null block; the owner still sees it.
    root.execute("SET session_replication_role = replica")
    try:
        root.execute("UPDATE production.attempt SET project_key = 'proj-b' WHERE attempt_id = %s", (attempt,))
        root.execute("UPDATE production.plate SET project_key = 'proj-b' WHERE plate_id = %s", (plate,))
    finally:
        root.execute("RESET session_replication_role")
    with pg_store["service"].read.service_account(token, "127.0.0.1", consistency="fresh") as (tx, _):
        assert production_gateway_status.status_context(tx, endpoint)["attempt"] is None
    with pg_store["service"].read.user(user_hash, consistency="fresh") as (tx, _):
        assert production_gateway_status.status_context(tx, endpoint)["attempt"]["job_id"] == job
