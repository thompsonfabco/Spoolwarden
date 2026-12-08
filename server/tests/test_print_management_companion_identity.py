"""Tests for Stage 3 companion/gateway identity, scoping, rate limits, and AT-014/AT-096/AT-098."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from spoolwarden.plugins.print_management import service
from spoolwarden.plugins.print_management.companion import auth as companion_auth
from spoolwarden.plugins.print_management.companion.identity import (
    GatewayClientError,
    RateLimiter,
    validate_binding_spec,
)
from spoolwarden.plugins.print_management.gateway import listener

SAMPLE_ENDPOINT_ID = str(uuid4())  # Deterministic test endpoint UUID.
FOREIGN_ENDPOINT_ID = str(uuid4())  # Foreign endpoint UUID for scope denial tests.


def _make_request(*, token: str | None, user: dict | None, path_params: dict | None = None, body: bytes = b"{}"):
    state = SimpleNamespace(token=token, user=user, client_ip="127.0.0.1", mtls_verified=True)

    async def _body():
        return body

    return SimpleNamespace(
        state=state,
        path_params=path_params or {"id": SAMPLE_ENDPOINT_ID},
        headers={},
        client=SimpleNamespace(host="127.0.0.1"),
        body=_body,
    )


def test_at014_device_preset_sync_token_rejected_and_binding_scope_enforced():
    """AT-014: Device preset sync tokens and forbidden operations are unconditionally rejected."""
    device_req = _make_request(token="fkd_preset_sync_tok", user={"id": "dev_1", "type": "device"})
    assert companion_auth.proof(device_req) is None

    none_user_req = _make_request(token="fkd_preset_sync_tok", user=None)
    assert companion_auth.proof(none_user_req) is None

    sa_req = _make_request(
        token="fka_test_secret_token",
        user={"id": "sa_submit_1", "type": "service", "owner_id": "usr_owner1"},
    )
    sa_proof = companion_auth.proof(sa_req)
    assert sa_proof is not None
    assert sa_proof.principal_kind == "service_account"
    assert sa_proof.principal_id == "sa_submit_1"
    assert sa_proof.owner_id == "usr_owner1"

    for bad_op in ("arm", "disarm", "manage"):
        with pytest.raises(GatewayClientError):
            validate_binding_spec(
                client_kind="companion_submit",
                allowed_operations=(bad_op,),
            )

    with pytest.raises(GatewayClientError):
        validate_binding_spec(
            client_kind="native_slicer",
            allowed_operations=("status",),
            allowed_endpoints=(),
        )

    with pytest.raises(GatewayClientError):
        validate_binding_spec(
            client_kind="companion_submit",
            allowed_operations=("submit",),
            max_requests_per_min=601,
        )


def test_rate_limiter_enforces_per_client_cap():
    """Per-service-account RateLimiter enforces max_requests_per_min sliding window."""
    now_val = [100.0]
    limiter = RateLimiter(now=lambda: now_val[0])
    assert limiter.check("sa_1", 2) is True
    assert limiter.check("sa_1", 2) is True
    assert limiter.check("sa_1", 2) is False
    now_val[0] = 161.0
    assert limiter.check("sa_1", 2) is True


def test_at096_scoped_tx_denies_when_effective_actor_empty(monkeypatch):
    """AT-096: scoped_tx/scoped_write_tx deny when ctx.production_effective_actor returns empty."""
    from spoolwarden.enterprise import store

    fake_tx = MagicMock()
    fake_sa_row = SimpleNamespace(service_account_id="sa_1", role_id="operator")

    class _FakeCtxMgr:
        def __enter__(self):
            return fake_tx, fake_sa_row

        def __exit__(self, *args):
            return False

    fake_svc = SimpleNamespace(
        read=SimpleNamespace(service_account=lambda *_a, **_kw: _FakeCtxMgr()),
        write=SimpleNamespace(service_account=lambda *_a, **_kw: _FakeCtxMgr()),
    )
    monkeypatch.setattr(store, "get", lambda *_a, **_kw: fake_svc)
    monkeypatch.setattr(companion_auth, "resolve_companion_actor", lambda *_a, **_kw: None)

    sa_req = _make_request(
        token="fka_test_secret_token",
        user={"id": "sa_1", "type": "service", "owner_id": "usr_owner1"},
    )
    sa_proof = companion_auth.proof(sa_req)
    with pytest.raises(store.PermissionDenied):
        companion_auth.scoped_tx(
            sa_proof,
            action="production.jobs.submit",
            op="start",
            endpoint_id=FOREIGN_ENDPOINT_ID,
            callback=lambda tx, actor: actor,
        )


def test_at098_handle_submit_returns_404_when_capability_disabled(monkeypatch):
    """AT-098: handle_submit refuses with 404 not_found when companion_submission/native_slicer disabled."""
    monkeypatch.setattr(service, "capability_enabled", lambda _cap: False, raising=False)
    req = _make_request(token="fka_tok", user={"id": "sa_1", "type": "service"})
    resp = asyncio.run(listener.handle_submit(req))
    assert resp.status_code == 404
    assert resp.body == b'{"error":"not_found"}'


def test_s3_pg_effective_actor_companion_submit_media_ticket_and_restore(
    pg_cluster, pg_db, pg_role_conn, pg_store, tmp_path
):
    """S3-#10: Real PG 0027 test for effective_actor, companion_submit, media_ticket, helper roles, and restore."""
    import hashlib
    from datetime import datetime, timedelta, timezone
    from spoolwarden.enterprise.store import restore
    from spoolwarden.enterprise.store.repos import production_gateway_clients
    from test_print_management_ownership import _login

    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        owner_id, _ = _login(cur, "s3-comp-owner", "administrator")
        sa_unbound = "sa_a1b2c3d4e5f60001"
        sa_bound = "sa_a1b2c3d4e5f60002"
        tok_unbound = b"u" * 32
        tok_bound = b"b" * 32
        exp = datetime.now(timezone.utc) + timedelta(days=7)
        for sid, th in ((sa_unbound, tok_unbound), (sa_bound, tok_bound)):
            cur.execute(
                "INSERT INTO identity.service_account(id, owner_id, name, role_id, token_hash, active, expires_at, created_by) "
                "VALUES(%s, %s, %s, 'administrator', %s, true, %s, %s)",
                (sid, owner_id, sid, hashlib.sha256(th).digest(), exp, owner_id),
            )
        cur.execute(
            "INSERT INTO production.printer_profile(printer_id, owner_id, pool_id, registry_generation, revision, config_digest) "
            "VALUES('s3-printer-1', %s, 's3-pool-1', 1, 1, %s)",
            (owner_id, "c" * 64),
        )
        ep_id = str(uuid4())
        cur.execute(
            "INSERT INTO production.endpoint_binding(endpoint_id, printer_id, owner_id, revision, enabled) "
            "VALUES(%s::uuid, 's3-printer-1', %s, 1, true)",
            (ep_id, owner_id),
        )
        cur.execute(
            "INSERT INTO production.gateway_endpoint("
            "endpoint_id, owner_id, slug, display_name, kind, physical_binding_id, revision, enabled) "
            "VALUES(%s::uuid, %s, 's3-ep-1', 'S3 Ep 1', 'physical', %s::uuid, 1, true)",
            (ep_id, owner_id, ep_id),
        )
        art_digest = "a" * 64
        cur.execute(
            "INSERT INTO production.artifact(owner_id, project_key, byte_length, digest) "
            "VALUES(%s, '', 128, %s) RETURNING artifact_id",
            (owner_id, art_digest),
        )
        art_id = str(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO production.artifact_reference("
            "artifact_id, owner_id, project_key, parser_revision, policy_revision, "
            "manifest_digest, parser_manifest, quarantined"
            ") VALUES(%s::uuid, %s, '', 'p1', 'v1', %s, '{\"disposition\":\"validated\"}'::jsonb, false)",
            (art_id, owner_id, art_digest),
        )
        cur.execute(
            "UPDATE production.control SET admission_epoch = coalesce(admission_epoch, gen_random_uuid()), "
            "recovery_hold = false, admission_open = true WHERE singleton"
        )
        cur.execute("SELECT admission_epoch FROM production.control WHERE singleton")
        live_epoch = str(cur.fetchone()[0])

    # Unbound SA is denied by ctx.production_effective_actor
    with pg_store["service"].read.service_account(tok_unbound, "127.0.0.1", consistency="fresh") as (tx, _):
        assert (
            production_gateway_clients.effective_actor(
                tx, action="production.jobs.submit", min_level=2, project="", op="submit"
            )
            is None
        )

    # sw_helper_w upserts binding; sw_helper_r lists it
    with pg_store["helper"].write.helper() as wtx:
        up = production_gateway_clients.upsert_binding(
            wtx,
            service_account_id=sa_bound,
            owner_id=owner_id,
            client_kind="companion_submit",
            allowed_endpoints=(ep_id,),
            allowed_projects=("",),
            allowed_operations=("submit", "camera", "read_own"),
            require_mtls=False,
        )
        assert up["outcome"] == "ok"
    with pg_store["helper"].read.helper() as rtx:
        found = production_gateway_clients.find_binding_for_service_account(rtx, sa_bound)
        assert found is not None
        assert found["owner_id"] == owner_id
    with pg_store["service"].read.task("production_gateway") as rtx:
        task_binding = production_gateway_clients.find_binding_for_service_account(rtx, sa_bound)
        assert task_binding is not None
        assert task_binding["owner_id"] == owner_id

    # Bound SA resolves effective_actor with p_project='' and runs companion_context + companion_submit
    with pg_store["service"].write.service_account(tok_bound, "127.0.0.1") as (tx, _):
        eff = production_gateway_clients.effective_actor(
            tx, action="production.jobs.submit", min_level=2, project="", op="submit"
        )
        assert eff is not None
        assert eff["actor_id"] == owner_id
        assert eff["principal_kind"] == "service_account"
        sub_key = str(uuid4())
        sub_payload = {"schema_version": 2, "artifact_id": art_id, "plates": [{"plate_index": 1, "copies": 1}]}
        ctx_res = production_gateway_clients.companion_context(
            tx, epoch=live_epoch, project="", destination="hub", key=sub_key, payload=sub_payload
        )
        assert ctx_res["outcome"] == "ok"
        sub_res = production_gateway_clients.companion_submit(
            tx,
            context_id=str(ctx_res["admission_context_id"]),
            live_epoch=live_epoch,
            claimed_epoch=live_epoch,
            project="",
            destination="hub",
            key=sub_key,
            payload=sub_payload,
        )
        assert sub_res["outcome"] in ("created", "existing")
        target = production_gateway_clients.resolve_endpoint_target(tx, ep_id)
        assert target is not None
        assert target["owner_id"] == owner_id
        assert target["printer_id"] == "s3-printer-1"
        assert target["enabled"] is True
        job_info = production_gateway_clients.companion_job_get(tx, sub_res["job_id"])
        assert job_info is not None
        assert str(job_info["job_id"]) == str(sub_res["job_id"])
        assert job_info["owner_id"] == owner_id
        recon = production_gateway_clients.companion_reconciliation(tx, project="", limit=10)
        assert recon["outcome"] == "ok"
        assert any(str(item.get("job_id")) == str(sub_res["job_id"]) for item in recon["items"])
        assert production_gateway_clients.has_camera_permission(tx, ep_id) is True

    # Media ticket issue -> verify -> revoke
    raw_ticket = "fkcam_test_ticket_0027"
    t_hash = hashlib.sha256(raw_ticket.encode("utf-8")).digest()
    with pg_store["service"].write.service_account(tok_bound, "127.0.0.1") as (tx, _):
        issued = production_gateway_clients.issue_media_ticket(
            tx, ticket_hash=t_hash, endpoint_id=ep_id, ttl_seconds=60
        )
        assert issued["outcome"] == "ok"
    with pg_store["service"].read.task("status") as rtx:
        verified = production_gateway_clients.verify_media_ticket(rtx, ticket_hash=t_hash, endpoint_id=ep_id)
        assert verified is not None
        assert verified["valid"] is True
    with pg_store["helper"].write.helper() as wtx:
        rev = production_gateway_clients.revoke_binding(wtx, sa_bound)
        assert rev["outcome"] == "ok"

    # Same-host restore via _capture_live_state + _apply_never_wider
    ci = restore.make_conninfo(host=pg_cluster.connect_host, port=pg_cluster.port, dbname=pg_db, user="sw_owner")
    live_xml = tmp_path / "live_s3.xml"
    assert restore._capture_live_state(ci, live_xml) == "same_host"
    live = restore._read_live_state(live_xml)
    assert "gateway_client_bindings" in live
    with owner.transaction(), owner.cursor() as cur:
        restore._apply_never_wider(cur, live, allow_wider=False)


def test_s3_pg_scope_deployment_bound_sa_and_deleted_sa_restore(
    pg_cluster, pg_db, pg_role_conn, pg_store, tmp_path
):
    """S3-#10: scope_deployment.enabled=true with bound SA and same-host restore after deleting a bound SA."""
    import hashlib
    from datetime import datetime, timedelta, timezone
    from spoolwarden.enterprise.store import restore
    from spoolwarden.enterprise.store.repos import production_gateway_clients
    from test_print_management_ownership import _login

    owner = pg_role_conn("sw_owner", autocommit=True)
    ep_id = str(uuid4())
    sa_scoped = "sa_s3scope00000001"
    sa_deleted = "sa_s3del0000000002"
    tok_scoped = b"s" * 32
    tok_deleted = b"d" * 32
    exp = datetime.now(timezone.utc) + timedelta(days=7)

    with owner.transaction(), owner.cursor() as cur:
        owner_id, _ = _login(cur, "s3-scope-owner", "administrator")
        for sid, th in ((sa_scoped, tok_scoped), (sa_deleted, tok_deleted)):
            cur.execute(
                "INSERT INTO identity.service_account(id, owner_id, name, role_id, token_hash, active, expires_at, created_by) "
                "VALUES(%s, %s, %s, 'administrator', %s, true, %s, %s)",
                (sid, owner_id, sid, hashlib.sha256(th).digest(), exp, owner_id),
            )
        cur.execute(
            "INSERT INTO production.printer_profile(printer_id, owner_id, project_id, pool_id, registry_generation, revision, config_digest) "
            "VALUES('s3-prn-scoped', %s, 'proj-s3', 's3-pool-scoped', 1, 1, %s)",
            (owner_id, "e" * 64),
        )
        cur.execute(
            "INSERT INTO production.endpoint_binding(endpoint_id, printer_id, owner_id, revision, enabled) "
            "VALUES(%s::uuid, 's3-prn-scoped', %s, 1, true)",
            (ep_id, owner_id),
        )
        cur.execute(
            "INSERT INTO production.gateway_endpoint("
            "endpoint_id, owner_id, slug, display_name, kind, physical_binding_id, revision, enabled) "
            "VALUES(%s::uuid, %s, 's3-ep-scoped', 'S3 Scoped Ep', 'physical', %s::uuid, 1, true)",
            (ep_id, owner_id, ep_id),
        )
        cur.execute(
            "INSERT INTO production.scope_deployment(enabled) VALUES(true) "
            "ON CONFLICT (singleton) DO UPDATE SET enabled = true"
        )
        cur.execute(
            "UPDATE production.control SET admission_epoch = coalesce(admission_epoch, gen_random_uuid()), "
            "recovery_hold = false, admission_open = true WHERE singleton"
        )
        cur.execute("SELECT admission_epoch FROM production.control WHERE singleton")
        live_epoch = str(cur.fetchone()[0])

    with pg_store["helper"].write.helper() as wtx:
        for sid in (sa_scoped, sa_deleted):
            up = production_gateway_clients.upsert_binding(
                wtx,
                service_account_id=sid,
                owner_id=owner_id,
                client_kind="companion_submit",
                allowed_endpoints=(ep_id,),
                allowed_projects=("proj-s3",),
                allowed_operations=("submit", "camera", "read_own"),
                require_mtls=False,
            )
            assert up["outcome"] == "ok"

    # With scope_deployment.enabled=true and no scope_membership yet, companion_context is denied
    scope_payload = {"schema_version": 2, "artifact_id": str(uuid4()), "plates": [{"plate_index": 1, "copies": 1}]}
    with pg_store["service"].write.service_account(tok_scoped, "127.0.0.1") as (tx, _):
        denied_ctx = production_gateway_clients.companion_context(
            tx,
            epoch=live_epoch,
            project="proj-s3",
            destination="s3-prn-scoped",
            key=str(uuid4()),
            payload=scope_payload,
        )
        assert denied_ctx["outcome"] == "denied"
        assert production_gateway_clients.resolve_endpoint_target(tx, ep_id) is None

    # Grant scope_domain, scope_project_map, scope_pool_map, and scope_membership for owner_id
    with owner.transaction(), owner.cursor() as cur:
        cur.execute(
            "INSERT INTO production.scope_domain(department_key, site_key, project_scope) "
            "VALUES('dept-s3', 'site-s3', 'scope-s3') ON CONFLICT DO NOTHING"
        )
        cur.execute(
            "INSERT INTO production.scope_project_map(owner_id, project_key, department_key, site_key, project_scope) "
            "VALUES(%s, 'proj-s3', 'dept-s3', 'site-s3', 'scope-s3')",
            (owner_id,),
        )
        cur.execute(
            "INSERT INTO production.scope_pool_map(owner_id, project_key, pool_id, pool_scope) "
            "VALUES(%s, 'proj-s3', 's3-pool-scoped', 'pool-scope-s3')",
            (owner_id,),
        )
        for pool_scope in ("", "pool-scope-s3"):
            cur.execute(
                "INSERT INTO production.scope_membership(user_id, department_key, site_key, project_scope, pool_scope) "
                "VALUES(%s, 'dept-s3', 'site-s3', 'scope-s3', %s)",
                (owner_id, pool_scope),
            )

    with pg_store["service"].write.service_account(tok_scoped, "127.0.0.1") as (tx, _):
        eff = production_gateway_clients.effective_actor(
            tx, action="production.jobs.submit", min_level=2, project="proj-s3", op="submit"
        )
        assert eff is not None
        assert eff["actor_id"] == owner_id
        assert eff["principal_kind"] == "service_account"
        ok_ctx = production_gateway_clients.companion_context(
            tx,
            epoch=live_epoch,
            project="proj-s3",
            destination="s3-prn-scoped",
            key=str(uuid4()),
            payload=scope_payload,
        )
        assert ok_ctx["outcome"] == "ok"
        target = production_gateway_clients.resolve_endpoint_target(tx, ep_id)
        assert target is not None
        assert target["printer_id"] == "s3-prn-scoped"

    # Delete sa_deleted on live host, capture live state, re-seed sa_deleted+binding (simulating backup),
    # then verify _apply_never_wider removes both the SA and its binding.
    with owner.transaction(), owner.cursor() as cur:
        cur.execute("DELETE FROM identity.service_account WHERE id = %s", (sa_deleted,))

    ci = restore.make_conninfo(host=pg_cluster.connect_host, port=pg_cluster.port, dbname=pg_db, user="sw_owner")
    live_xml = tmp_path / "live_s3_deleted_sa.xml"
    assert restore._capture_live_state(ci, live_xml) == "same_host"
    live = restore._read_live_state(live_xml)

    with owner.transaction(), owner.cursor() as cur:
        cur.execute(
            "INSERT INTO identity.service_account(id, owner_id, name, role_id, token_hash, active, expires_at, created_by) "
            "VALUES(%s, %s, %s, 'administrator', %s, true, %s, %s)",
            (sa_deleted, owner_id, sa_deleted, hashlib.sha256(tok_deleted).digest(), exp, owner_id),
        )
    with pg_store["helper"].write.helper() as wtx:
        reup = production_gateway_clients.upsert_binding(
            wtx,
            service_account_id=sa_deleted,
            owner_id=owner_id,
            client_kind="companion_submit",
            allowed_endpoints=(ep_id,),
            allowed_projects=("proj-s3",),
            allowed_operations=("submit",),
            require_mtls=False,
        )
        assert reup["outcome"] == "ok"

    with owner.transaction(), owner.cursor() as cur:
        changes = restore._apply_never_wider(cur, live, allow_wider=False)
        assert f"removed_sa:{sa_deleted}" in changes[2]
        cur.execute("SELECT 1 FROM identity.service_account WHERE id = %s", (sa_deleted,))
        assert cur.fetchone() is None
        cur.execute("SELECT 1 FROM production.gateway_client_binding WHERE service_account_id = %s", (sa_deleted,))
        assert cur.fetchone() is None


def test_s3_pg_http_media_relay_and_handle_native_tenant_isolation(
    pg_role_conn, pg_store, tmp_path, monkeypatch
):
    """HTTP-level media_relay (X-Media-Ticket without Authorization + direct SA bearer) and handle_native tenant isolation."""
    import hashlib
    from datetime import datetime, timedelta, timezone
    from spoolwarden import config
    from spoolwarden.enterprise import store
    from spoolwarden.enterprise.store.repos import production_gateway_clients
    from spoolwarden.plugins.print_management.gateway import media_relay
    from test_print_management_ownership import _login

    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    config.save({"modules": {"server": True, "enterprise": True, "print_management": True}})
    monkeypatch.setattr(service, "capability_enabled", lambda _cap: True, raising=False)
    monkeypatch.setattr(store, "get", lambda name="service": pg_store[name])

    owner = pg_role_conn("sw_owner", autocommit=True)
    ep_a = str(uuid4())
    sa_a = "sa_s3http00000001"
    sa_b = "sa_s3http00000002"
    raw_tok_a = "fka_s3_http_tok_a_0027"
    raw_tok_b = "fka_s3_http_tok_b_0027"
    exp = datetime.now(timezone.utc) + timedelta(days=7)

    with owner.transaction(), owner.cursor() as cur:
        owner_a, _ = _login(cur, "s3-http-owner-a", "administrator")
        owner_b, _ = _login(cur, "s3-http-owner-b", "administrator")
        for sid, oid, raw_tok in ((sa_a, owner_a, raw_tok_a), (sa_b, owner_b, raw_tok_b)):
            cur.execute(
                "INSERT INTO identity.service_account(id, owner_id, name, role_id, token_hash, active, expires_at, created_by) "
                "VALUES(%s, %s, %s, 'administrator', %s, true, %s, %s)",
                (
                    sid,
                    oid,
                    sid,
                    hashlib.sha256(hashlib.sha256(raw_tok.encode("utf-8")).digest()).digest(),
                    exp,
                    oid,
                ),
            )
        cur.execute(
            "INSERT INTO production.printer_profile(printer_id, owner_id, pool_id, registry_generation, revision, config_digest) "
            "VALUES('s3-http-prn-a', %s, 's3-http-pool-a', 1, 1, %s)",
            (owner_a, "f" * 64),
        )
        cur.execute(
            "INSERT INTO production.endpoint_binding(endpoint_id, printer_id, owner_id, revision, enabled) "
            "VALUES(%s::uuid, 's3-http-prn-a', %s, 1, true)",
            (ep_a, owner_a),
        )
        cur.execute(
            "INSERT INTO production.gateway_endpoint("
            "endpoint_id, owner_id, slug, display_name, kind, physical_binding_id, revision, enabled, native_enabled) "
            "VALUES(%s::uuid, %s, 's3-http-ep-a', 'S3 HTTP Ep A', 'physical', %s::uuid, 1, true, true)",
            (ep_a, owner_a, ep_a),
        )

    with pg_store["helper"].write.helper() as wtx:
        for sid, oid, eps in ((sa_a, owner_a, (ep_a,)), (sa_b, owner_b, ())):
            res = production_gateway_clients.upsert_binding(
                wtx,
                service_account_id=sid,
                owner_id=oid,
                client_kind="companion_submit",
                allowed_endpoints=eps,
                allowed_projects=("",),
                allowed_operations=("camera", "status"),
                require_mtls=False,
            )
            assert res["outcome"] == "ok"

    principal_a = companion_auth.PrincipalProof(
        token_hash=hashlib.sha256(raw_tok_a.encode("utf-8")).digest(),
        principal_kind="service_account",
        principal_id=sa_a,
        owner_id=owner_a,
        client_ip="127.0.0.1",
        mtls_verified=True,
    )
    status_code, ticket_payload = media_relay.issue_ticket_for_endpoint(principal_a, ep_a, ttl_seconds=60)
    assert status_code == 201
    raw_ticket = ticket_payload["ticket"]

    async def _camera_frames(_endpoint_id):
        yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\njpegbytes\r\n"

    app_obj = SimpleNamespace(state=SimpleNamespace(gateway_camera_source=_camera_frames))

    async def _run_http_checks():
        # 1. X-Media-Ticket without Authorization header
        ticket_req = SimpleNamespace(
            method="GET",
            query_params={},
            path_params={"id": ep_a},
            headers={"x-media-ticket": raw_ticket},
            state=SimpleNamespace(token=None, user=None, client_ip="127.0.0.1", mtls_verified=True),
            client=SimpleNamespace(host="127.0.0.1"),
            app=app_obj,
        )
        ticket_resp = await media_relay.handle(ticket_req)
        assert ticket_resp.status_code == 200
        chunks = [chunk async for chunk in ticket_resp.body_iterator]
        assert b"jpegbytes" in b"".join(chunks)

        # 2. Direct SA bearer without X-Media-Ticket
        bearer_req = SimpleNamespace(
            method="GET",
            query_params={},
            path_params={"id": ep_a},
            headers={"authorization": f"Bearer {raw_tok_a}"},
            state=SimpleNamespace(token=None, user=None, client_ip="127.0.0.1", mtls_verified=True),
            client=SimpleNamespace(host="127.0.0.1"),
            app=app_obj,
        )
        bearer_resp = await media_relay.handle(bearer_req)
        assert bearer_resp.status_code == 200
        bearer_chunks = [chunk async for chunk in bearer_resp.body_iterator]
        assert b"jpegbytes" in b"".join(bearer_chunks)

        # 3. handle_native tenant isolation: sa_b (owner_b) targeting ep_a (owner_a) -> 403 forbidden
        async def _empty_body():
            return b""

        async def _empty_stream():
            yield b""

        native_req = SimpleNamespace(
            method="GET",
            url=SimpleNamespace(path=f"/api/production/v1/gateway/native/orca-host/{ep_a}/api/version", query=""),
            path_params={"id": ep_a, "profile_id": "orca-host"},
            headers={"host": "127.0.0.1"},
            state=SimpleNamespace(
                token=raw_tok_b,
                user={"id": sa_b, "type": "service", "owner_id": owner_b},
                client_ip="127.0.0.1",
                mtls_verified=True,
            ),
            client=SimpleNamespace(host="127.0.0.1"),
            body=_empty_body,
            stream=_empty_stream,
        )
        native_resp = await listener.handle_native(native_req)
        assert native_resp.status_code in (403, 404)
        assert native_resp.status_code == 403

    asyncio.run(_run_http_checks())


def test_s3_pg_r1_r2_rn_cli_empty_projects_submit_reconcile_and_native_qual(
    pg_cluster, pg_db, pg_role_conn, pg_store, monkeypatch
):
    """R1/R2/RN1/RN2/RN3: empty allowed_projects submit/reconcile/enqueue, native qual fail-closed, scope endpoint, key filter."""
    import hashlib
    import json
    from datetime import datetime, timedelta, timezone
    from starlette.datastructures import QueryParams
    from spoolwarden.enterprise import store
    from spoolwarden.enterprise.store.repos import production_gateway_clients
    from spoolwarden.plugins.print_management import admission_anchor, jobs_api
    from test_print_management_ownership import _login

    del pg_cluster, pg_db
    monkeypatch.setattr(store, "get", lambda name="service": pg_store[name])
    monkeypatch.setattr(service, "capability_enabled", lambda _cap, *_a, **_kw: True, raising=False)
    monkeypatch.setattr(service, "require_capability", lambda _cap, **_kw: {}, raising=False)

    owner = pg_role_conn("sw_owner", autocommit=True)
    ep_id = str(uuid4())
    ep_scoped_id = str(uuid4())
    printer_id = "s3-r-prn-unscoped"
    printer_scoped_id = "s3-r-prn-proj"
    sa_unrestricted = "sa_s3r000000000001"
    sa_restricted = "sa_s3r000000000002"
    raw_tok_unres = "fka_s3_r_unres_tok_0027"
    raw_tok_restr = "fka_s3_r_restr_tok_0027"
    tok_unres_hash = hashlib.sha256(raw_tok_unres.encode("utf-8")).digest()
    tok_restr_hash = hashlib.sha256(raw_tok_restr.encode("utf-8")).digest()
    exp = datetime.now(timezone.utc) + timedelta(days=7)
    profile_id = "other-host"

    with owner.transaction(), owner.cursor() as cur:
        owner_id, owner_tok = _login(cur, "s3-r-fixes-owner", "administrator")
        for sid, raw_tok in ((sa_unrestricted, raw_tok_unres), (sa_restricted, raw_tok_restr)):
            cur.execute(
                "INSERT INTO identity.service_account(id, owner_id, name, role_id, token_hash, active, expires_at, created_by) "
                "VALUES(%s, %s, %s, 'administrator', %s, true, %s, %s)",
                (
                    sid,
                    owner_id,
                    sid,
                    hashlib.sha256(hashlib.sha256(raw_tok.encode("utf-8")).digest()).digest(),
                    exp,
                    owner_id,
                ),
            )
        cur.execute(
            "INSERT INTO production.printer_profile(printer_id, owner_id, project_id, pool_id, registry_generation, revision, config_digest) "
            "VALUES(%s, %s, '', 's3-r-pool', 1, 1, %s), (%s, %s, 'proj-s3', 's3-r-pool-proj', 1, 1, %s)",
            (printer_id, owner_id, "a" * 64, printer_scoped_id, owner_id, "b" * 64),
        )
        cur.execute(
            "INSERT INTO production.endpoint_binding(endpoint_id, printer_id, owner_id, revision, enabled) "
            "VALUES(%s::uuid, %s, %s, 1, true), (%s::uuid, %s, %s, 1, true)",
            (ep_id, printer_id, owner_id, ep_scoped_id, printer_scoped_id, owner_id),
        )
        cur.execute(
            "INSERT INTO production.gateway_endpoint("
            "endpoint_id, owner_id, slug, display_name, kind, physical_binding_id, revision, enabled, native_enabled) "
            "VALUES(%s::uuid, %s, 's3-r-ep', 'S3 R Ep', 'physical', %s::uuid, 1, true, true), "
            "(%s::uuid, %s, 's3-r-ep-proj', 'S3 R Ep Proj', 'physical', %s::uuid, 1, true, true)",
            (ep_id, owner_id, ep_id, ep_scoped_id, owner_id, ep_scoped_id),
        )
        cur.execute(
            "INSERT INTO production.gateway_protocol_profile("
            "profile_id, profile_revision, slicer_build, gateway_version, auth_mode, tls_mode, status, evidence_level, feature_results) "
            "VALUES(%s, 999, 'test-build', '1.0', 'bearer', 'strict_ca', 'not_tested', 'D', %s::jsonb) "
            "ON CONFLICT (profile_id, profile_revision) DO NOTHING",
            (
                profile_id,
                json.dumps(
                    {
                        "native_status": "not_tested",
                        "upload": "not_tested",
                        "start": "not_tested",
                        "pause_resume_cancel": "not_tested",
                        "material_sync": "not_tested",
                        "camera": "not_tested",
                        "admission_context_retry": "not_tested",
                        "restore_replay_refusal": "not_tested",
                        "executable_policy": "not_tested",
                        "strict_tls_http_wss": "not_tested",
                    }
                ),
            ),
        )
        cur.execute(
            "INSERT INTO production.gateway_endpoint_profile(endpoint_id, profile_id, profile_revision, allow_status) "
            "VALUES(%s::uuid, %s, 999, true), (%s::uuid, %s, 999, true)",
            (ep_id, profile_id, ep_scoped_id, profile_id),
        )
        cur.execute(
            "UPDATE production.control SET admission_epoch = coalesce(admission_epoch, gen_random_uuid()), "
            "recovery_hold = false, admission_open = true WHERE singleton"
        )
        cur.execute("SELECT admission_epoch FROM production.control WHERE singleton")
        live_epoch = str(cur.fetchone()[0])

    monkeypatch.setattr(admission_anchor, "read", lambda: live_epoch)

    spec_unrestricted = validate_binding_spec(
        client_kind="companion_submit",
        allowed_endpoints=(ep_id, ep_scoped_id),
        allowed_projects=(),
        allowed_operations=("submit", "read_own", "control"),
        require_mtls=False,
    )
    spec_restricted = validate_binding_spec(
        client_kind="companion_submit",
        allowed_endpoints=(ep_id, ep_scoped_id),
        allowed_projects=("other-proj",),
        allowed_operations=("submit", "read_own", "control"),
        require_mtls=False,
    )
    with pg_store["helper"].write.helper() as wtx:
        assert (
            production_gateway_clients.upsert_binding(
                wtx,
                service_account_id=sa_unrestricted,
                owner_id=owner_id,
                **spec_unrestricted,
            )["outcome"]
            == "ok"
        )
        assert (
            production_gateway_clients.upsert_binding(
                wtx,
                service_account_id=sa_restricted,
                owner_id=owner_id,
                **spec_restricted,
            )["outcome"]
            == "ok"
        )

    def _submit_via_listener(ep: str, key: str, project: str = "") -> tuple[int, dict]:
        with owner.transaction(), owner.cursor() as cur:
            art_digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
            cur.execute(
                "INSERT INTO production.artifact(owner_id, project_key, byte_length, digest) "
                "VALUES(%s, %s, 128, %s) RETURNING artifact_id",
                (owner_id, project, art_digest),
            )
            artifact_id = str(cur.fetchone()[0])
            cur.execute(
                "INSERT INTO production.artifact_reference("
                "artifact_id, owner_id, project_key, parser_revision, policy_revision, "
                "manifest_digest, parser_manifest, quarantined"
                ") VALUES(%s::uuid, %s, %s, 'p1', 'v1', %s, '{\"disposition\":\"validated\"}'::jsonb, false)",
                (artifact_id, owner_id, project, art_digest),
            )

        payload = {
            "filename": "job.3mf",
            "artifact_id": artifact_id,
            "plates": [{"plate_index": 1, "copies": 1}],
            "project_id": project,
            "schema_version": 2,
        }
        with pg_store["service"].write.service_account(tok_unres_hash, "127.0.0.1") as (tx, _):
            target = production_gateway_clients.resolve_endpoint_target(tx, ep)
            assert target is not None
            assert target["target"] == (printer_id if ep == ep_id else printer_scoped_id)
            ctx_res = production_gateway_clients.companion_context(
                tx,
                epoch=live_epoch,
                project=project,
                destination=target["target"],
                key=key,
                payload=payload,
            )
            assert ctx_res["outcome"] == "ok"
            context_id = ctx_res["admission_context_id"]

        body_bytes = json.dumps(payload).encode("utf-8")

        async def _body():
            return body_bytes

        async def _stream():
            yield body_bytes

        req = SimpleNamespace(
            state=SimpleNamespace(
                token=raw_tok_unres,
                user={"id": sa_unrestricted, "type": "service", "owner_id": owner_id},
                client_ip="127.0.0.1",
                mtls_verified=True,
            ),
            path_params={"id": ep},
            headers={
                "content-type": "application/json",
                "x-spoolwarden-epoch": live_epoch,
                "x-spoolwarden-context": context_id,
                "x-spoolwarden-key": key,
            },
            client=SimpleNamespace(host="127.0.0.1"),
            body=_body,
            stream=_stream,
        )
        resp = asyncio.run(listener.handle_submit(req))
        return resp.status_code, json.loads(resp.body)

    # R1 + R2: handle_submit creates real job_id; job_get, reconciliation, and enqueue work for allowed_projects=()
    key1 = str(uuid4())
    key2 = str(uuid4())
    st1, body1 = _submit_via_listener(ep_id, key1)
    assert st1 in (200, 201)
    job_id1 = body1["job_id"]
    st2, body2 = _submit_via_listener(ep_id, key2)
    assert st2 in (200, 201)
    assert body2["job_id"]

    with pg_store["service"].write.service_account(tok_unres_hash, "127.0.0.1") as (tx, _):
        job_row = production_gateway_clients.companion_job_get(tx, job_id1)
        assert job_row is not None
        assert str(job_row.get("job_id")) == job_id1
        rec = production_gateway_clients.companion_reconciliation(tx, project="", limit=10)
        assert rec["outcome"] == "ok"
        assert any(str(item.get("job_id")) == job_id1 for item in rec["items"])
        enq = production_gateway_clients.gateway_enqueue_command(
            tx,
            endpoint_id=ep_id,
            attempt_id=str(uuid4()),
            action="pause",
            attempt_revision=1,
            operation_key=str(uuid4()),
            epoch=live_epoch,
        )
        assert enq["outcome"] != "denied"

    # RN3: jobs_api GET /api/production/v1/submission-reconciliation?key=<key1> filters for service_account
    async def _empty_body():
        return b""

    reconcile_req = SimpleNamespace(
        method="GET",
        url=SimpleNamespace(path="/api/production/v1/submission-reconciliation", query=f"key={key1}"),
        query_params=QueryParams([("key", key1)]),
        path_params={},
        headers={},
        state=SimpleNamespace(
            token=raw_tok_unres,
            user={"id": sa_unrestricted, "type": "service", "owner_id": owner_id},
            client_ip="127.0.0.1",
            mtls_verified=True,
        ),
        client=SimpleNamespace(host="127.0.0.1"),
        body=_empty_body,
    )
    reconcile_resp = asyncio.run(jobs_api.handle(reconcile_req))
    assert reconcile_resp.status_code == 200
    reconcile_body = json.loads(reconcile_resp.body)
    returned_keys = [str(item.get("idempotency_key")) for item in reconcile_body.get("items") or []]
    assert key1 in returned_keys
    assert key2 not in returned_keys

    # RN1: handle_native fail-closed with 0 qualifications even as endpoint owner
    async def _empty_stream():
        yield b""

    native_owner_req = SimpleNamespace(
        method="GET",
        url=SimpleNamespace(path=f"/api/production/v1/gateway/native/{profile_id}/{ep_id}/api/version", query=""),
        path_params={"id": ep_id, "profile_id": profile_id},
        headers={"host": "127.0.0.1"},
        state=SimpleNamespace(
            token=owner_tok,
            user={"id": owner_id, "type": "user"},
            client_ip="127.0.0.1",
            mtls_verified=True,
        ),
        client=SimpleNamespace(host="127.0.0.1"),
        body=_empty_body,
        stream=_empty_stream,
    )
    native_owner_resp = asyncio.run(listener.handle_native(native_owner_req))
    assert native_owner_resp.status_code == 403
    assert json.loads(native_owner_resp.body)["error"] == "qualification_required"

    # R2 + RN2 under scope_deployment.enabled = true on named project 'proj-s3'
    with owner.transaction(), owner.cursor() as cur:
        cur.execute(
            "INSERT INTO production.scope_deployment(enabled) VALUES(true) "
            "ON CONFLICT (singleton) DO UPDATE SET enabled = true"
        )
        cur.execute(
            "INSERT INTO production.scope_domain(department_key, site_key, project_scope) "
            "VALUES('dept-s3-r', 'site-s3-r', 'scope-s3-r') ON CONFLICT DO NOTHING"
        )
        cur.execute(
            "INSERT INTO production.scope_project_map(owner_id, project_key, department_key, site_key, project_scope) "
            "VALUES(%s, 'proj-s3', 'dept-s3-r', 'site-s3-r', 'scope-s3-r') ON CONFLICT DO NOTHING",
            (owner_id,),
        )
        cur.execute(
            "INSERT INTO production.scope_pool_map(owner_id, project_key, pool_id, pool_scope) "
            "VALUES(%s, 'proj-s3', 's3-r-pool-proj', 'pool-scope-s3-r') ON CONFLICT DO NOTHING",
            (owner_id,),
        )
        for pool_scope in ("", "pool-scope-s3-r"):
            cur.execute(
                "INSERT INTO production.scope_membership(user_id, department_key, site_key, project_scope, pool_scope) "
                "VALUES(%s, 'dept-s3-r', 'site-s3-r', 'scope-s3-r', %s) ON CONFLICT DO NOTHING",
                (owner_id, pool_scope),
            )

    # Unrestricted SA (allowed_projects=()) succeeds on 'proj-s3'
    st_proj, body_proj = _submit_via_listener(ep_scoped_id, str(uuid4()), project="proj-s3")
    assert st_proj in (200, 201)
    assert body_proj["job_id"]

    # Restricted SA (allowed_projects=('other-proj',)) is denied on 'proj-s3'
    with pg_store["service"].write.service_account(tok_restr_hash, "127.0.0.1") as (tx, _):
        denied_ctx = production_gateway_clients.companion_context(
            tx,
            epoch=live_epoch,
            project="proj-s3",
            destination=printer_scoped_id,
            key=str(uuid4()),
            payload={"schema_version": 2, "artifact_id": str(uuid4()), "plates": [{"plate_index": 1, "copies": 1}]},
        )
        assert denied_ctx["outcome"] == "denied"

    # RN2: ctx.production_gateway_native_endpoint_context returns non-None for owner under scope_deployment.enabled=true
    owner_tok_hash = hashlib.sha256(owner_tok.encode("utf-8")).digest()
    with pg_store["service"].read.user(owner_tok_hash, consistency="fresh") as (utx, _):
        ep_ctx = production_gateway_clients.get_native_endpoint_context(utx, ep_scoped_id, profile_id)
        assert ep_ctx is not None
        assert ep_ctx["owner_id"] == owner_id
