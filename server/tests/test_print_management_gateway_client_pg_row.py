"""RTA-X0011 and RTA-X0083: the status context and endpoint list for a bound service account (migration 0034)."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from spoolwarden.enterprise.store.repos import production_endpoints, production_gateway_clients, production_gateway_status


def test_x0011_x0083_a_bound_service_account_reads_the_status_context_and_its_endpoints(pg_role_conn, pg_store):
    from test_print_management_ownership import _login

    owner, root = pg_role_conn("sw_owner", autocommit=True), pg_role_conn("postgres", autocommit=True)
    sa_bound, sa_free, tok_bound, tok_free = "sa_x11bound000001", "sa_x11free0000001", b"x" * 32, b"y" * 32
    expires = datetime.now(timezone.utc) + timedelta(days=7)
    endpoints = {"mine": str(uuid4()), "foreign": str(uuid4()), "unlisted": str(uuid4())}  # owner's two, other owner's one
    with owner.transaction(), owner.cursor() as cur:
        owner_id, user_token = _login(cur, "x11-owner", "administrator")
        other_id, _ = _login(cur, "x11-other", "administrator")
        for sid, token in ((sa_bound, tok_bound), (sa_free, tok_free)):
            cur.execute("INSERT INTO identity.service_account(id, owner_id, name, role_id, token_hash, active, expires_at, created_by) "
                        "VALUES(%s, %s, %s, 'administrator', %s, true, %s, %s)",
                        (sid, owner_id, sid, hashlib.sha256(token).digest(), expires, owner_id))
        cur.execute("UPDATE production.control SET recovery_hold = false WHERE singleton")
        for key, (printer, who) in {"mine": ("x11-prn-1", owner_id), "unlisted": ("x11-prn-2", owner_id),
                                    "foreign": ("x11-prn-3", other_id)}.items():
            cur.execute("INSERT INTO production.printer_profile(printer_id, owner_id, registry_generation, revision, config_digest) "
                        "VALUES(%s, %s, 1, 1, %s)", (printer, who, "c" * 64))
            cur.execute("INSERT INTO production.endpoint_binding(endpoint_id, printer_id, owner_id, revision, enabled) "
                        "VALUES(%s::uuid, %s, %s, 1, false)", (endpoints[key], printer, who))
            cur.execute("INSERT INTO production.gateway_endpoint(endpoint_id, owner_id, slug, display_name, kind, physical_binding_id, "
                        "revision, enabled) VALUES(%s::uuid, %s, %s, %s, 'physical', %s::uuid, 1, false)",
                        (endpoints[key], who, f"ep-{key}", f"Endpoint {key}", endpoints[key]))
    for key, (printer, who) in {"mine": ("x11-prn-1", owner_id), "unlisted": ("x11-prn-2", owner_id),
                                "foreign": ("x11-prn-3", other_id)}.items():  # reviewed once the profiles are committed
        digest = root.execute("SELECT ctx._production_endpoint_digest('physical', %s, %s)", (printer, who)).fetchone()[0]
        owner.execute("UPDATE production.gateway_endpoint SET binding_digest = %s WHERE endpoint_id = %s", (digest, endpoints[key]))
    with pg_store["helper"].write.helper() as tx:
        assert production_gateway_clients.upsert_binding(
            tx, service_account_id=sa_bound, owner_id=owner_id, client_kind="gateway_status",
            allowed_endpoints=(endpoints["mine"],), allowed_projects=("",), allowed_operations=("status",),
            require_mtls=False)["outcome"] == "ok"

    with pg_store["service"].read.service_account(tok_bound, "127.0.0.1", consistency="fresh") as (tx, _):
        context = production_gateway_status.status_context(tx, endpoints["mine"])
        assert (context["kind"], context["printer_id"], context["registry_generation"], context["revision"]) == (
            "physical", "x11-prn-1", 1, 1)
        assert context["event_epoch"] and context["attempt"] is None
        assert production_gateway_status.status_context(tx, endpoints["unlisted"]) is None  # not in allowed_endpoints
        assert production_gateway_status.status_context(tx, endpoints["foreign"]) is None  # another owner's endpoint
        assert [row["id"] for row in production_endpoints.client_page(tx, 0, 50)] == [endpoints["mine"]]
        assert production_endpoints.client_page(tx, 0, 50)[0]["reviewed"] is True
    with pg_store["service"].read.service_account(tok_free, "127.0.0.1", consistency="fresh") as (tx, _):
        assert production_gateway_status.status_context(tx, endpoints["mine"]) is None  # no gateway client binding
        assert production_endpoints.client_page(tx, 0, 50) == []

    attempt = str(uuid4())
    root.execute("SET session_replication_role = replica")  # the fixture row skips the lifecycle and foreign-key checks
    try:
        root.execute("INSERT INTO production.attempt(attempt_id, plate_id, artifact_id, approval_id, owner_id, project_key, "
                     "printer_id, qualification_id, configuration_digest, configuration_revision, revision, state) "
                     "VALUES(%s, %s, %s, %s, %s, '', 'x11-prn-1', %s, %s, 1, 4, 'running')",
                     (attempt, uuid4(), uuid4(), uuid4(), owner_id, uuid4(), "c" * 64))
        root.execute("UPDATE production.attempt SET run_identity = 'run-1' WHERE attempt_id = %s", (attempt,))
        observations = {}  # kind -> observation id: an older and a newer correlated run, and one that is not correlated
        for kind, proof, age in (("old", "correlated_run", 30), ("new", "reconciled_run", 5), ("loose", "uncorrelated", 1)):
            observations[kind] = str(uuid4())
            root.execute("INSERT INTO production.run_observation(observation_id, attempt_id, printer_id, generation, run_identity, "
                         "observed_state, identity_proof, artifact_digest, plate_id, event_epoch, enrollment, occurred_at) "
                         "VALUES(%s, %s, 'x11-prn-1', 1, 'run-1', 'running', %s, %s, %s, %s, 1, now() - make_interval(secs => %s))",
                         (observations[kind], attempt, proof, "d" * 64, uuid4(), uuid4(), age))
    finally:
        root.execute("RESET session_replication_role")
    expected = {"attempt_id": attempt, "attempt_revision": 4, "state": "running", "observation_id": observations["new"],
                "job_id": None}  # 0039: the fixture attempt has no plate row, so it names no job
    with pg_store["service"].read.service_account(tok_bound, "127.0.0.1", consistency="fresh") as (tx, _):
        assert production_gateway_status.status_context(tx, endpoints["mine"])["attempt"] == expected
    with pg_store["service"].read.user(hashlib.sha256(user_token.encode()).digest(), consistency="fresh") as (tx, _):
        assert production_gateway_status.status_context(tx, endpoints["mine"])["attempt"] == expected
    # An attempt filed under a project the client is not bound to is not shown to it (the owner still sees it).
    root.execute("SET session_replication_role = replica")
    try:
        root.execute("UPDATE production.attempt SET project_key = 'proj-b' WHERE attempt_id = %s", (attempt,))
    finally:
        root.execute("RESET session_replication_role")
    with pg_store["service"].read.service_account(tok_bound, "127.0.0.1", consistency="fresh") as (tx, _):
        assert production_gateway_status.status_context(tx, endpoints["mine"])["attempt"] is None
    with pg_store["service"].read.user(hashlib.sha256(user_token.encode()).digest(), consistency="fresh") as (tx, _):
        assert production_gateway_status.status_context(tx, endpoints["mine"])["attempt"] == expected
