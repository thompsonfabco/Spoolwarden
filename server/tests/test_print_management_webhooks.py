"""Tests for opt-in print management scoped webhooks, egress allowlist, redaction, signing, and DLQ."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import socket
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from spoolwarden import config, modules
from spoolwarden.api import create_app
from spoolwarden.enterprise import policy
from spoolwarden.enterprise.store.repos import production_fleet
from spoolwarden.plugins.print_management import plugin, service, webhooks, webhooks_api
from spoolwarden.plugins.print_management.companion import auth as companion_auth


def _base_cfg(*, extensions: list[str] | None = None, profile: str = "full_production") -> dict:
    pm = {"profile": profile, "draining": False}
    if extensions is not None:
        pm["extensions"] = extensions
    return {
        "modules": {"server": True, "enterprise": True, "print_management": True},
        "print_management": pm,
    }


def _make_request(method: str, path: str, *, body: dict | None = None, user_id: str = "usr_1", path_params: dict | None = None):
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""

    async def _body():
        return raw_body

    async def _stream():
        yield raw_body

    return SimpleNamespace(
        method=method,
        url=SimpleNamespace(path=path),
        path_params=path_params or {},
        headers={"content-length": str(len(raw_body)), "content-type": "application/json"},
        state=SimpleNamespace(
            token=f"tok_{user_id}",
            user={"id": user_id, "type": "user"},
            client_ip="10.0.0.5",
            mtls_verified=False,
        ),
        client=SimpleNamespace(host="10.0.0.5"),
        body=_body,
        stream=_stream,
    )


@pytest.fixture
def isolated_webhook_state(tmp_path, monkeypatch):
    paths = SimpleNamespace(state=tmp_path)
    monkeypatch.setattr(config, "paths", lambda: paths)
    return tmp_path


def test_service_profiles_and_opt_in_extensions(monkeypatch):
    assert service._PROFILES["observe_only"] == frozenset({"core"})
    assert service._PROFILES["manual_core"] == frozenset({"core", "manual_execution"})
    assert "webhooks" not in service._PROFILES["full_production"]

    base = _base_cfg()
    with_ext = _base_cfg(extensions=["webhooks"])
    rec_base = service.policy_record(base)
    rec_ext = service.policy_record(with_ext)
    assert b"extensions" not in rec_base
    assert b'"extensions":["webhooks"]' in rec_ext
    assert service.saved_policy(rec_base)["print_management"] == {"profile": "full_production", "draining": False}
    assert service.saved_policy(rec_ext)["print_management"]["extensions"] == ["webhooks"]

    monkeypatch.setattr(service.demo, "is_on", lambda: False)
    monkeypatch.setattr(service.config, "print_management_activation", lambda: rec_base)
    assert service.capability_enabled("webhooks", cfg=base) is False

    monkeypatch.setattr(service.config, "print_management_activation", lambda: rec_ext)
    assert service.capability_enabled("webhooks", cfg=with_ext) is True

    with pytest.raises(modules.ModuleError):
        service.validate_config(_base_cfg(extensions=["unknown_ext"]))
    with pytest.raises(modules.ModuleError):
        service.validate_config(_base_cfg(extensions=["webhooks", "webhooks"]))


def test_disabled_webhooks_api_returns_404_before_db(monkeypatch):
    monkeypatch.setattr(service, "capability_configured", lambda cap: False)
    called = False

    def _boom(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("DB should not be touched when webhooks extension is disabled")

    monkeypatch.setattr(companion_auth, "scoped_tx", _boom)
    monkeypatch.setattr(companion_auth, "scoped_write_tx", _boom)

    resp = asyncio.run(webhooks_api.handle(_make_request("GET", "/api/production/v1/webhooks")))
    assert resp.status_code == 404
    assert called is False


def test_egress_allowlist_and_ssrf_guards(isolated_webhook_state):
    # Empty allowlist denies arbitrary HTTPS destinations.
    with pytest.raises(webhooks.WebhookValidationError):
        webhooks.validate_destination_url("https://hooks.example.com/events")

    webhooks.set_egress_allowlist(["hooks.example.com", "*.trusted.example"])
    assert webhooks.validate_destination_url("https://hooks.example.com/events") == "https://hooks.example.com/events"
    assert webhooks.validate_destination_url("https://api.trusted.example/hook") == "https://api.trusted.example/hook"

    for bad_url in (
        "http://hooks.example.com/events",
        "https://localhost/events",
        "https://127.0.0.1/events",
        "https://169.254.169.254/latest/meta-data",
        "https://user:pass@hooks.example.com/events",
        "https://hooks.example.com/events?api_key=secret123",
        "https://evil.example.net/events",
    ):
        with pytest.raises(webhooks.WebhookValidationError):
            webhooks.validate_destination_url(bad_url)

    for refused_host in ("localhost", "127.0.0.1", "169.254.169.254", "fd00:ec2::254"):
        with pytest.raises(webhooks.WebhookValidationError):
            webhooks.set_egress_allowlist([refused_host])


def test_secret_redaction_strips_credentials_and_printer_ips():
    payload = {
        "printer_name": "mk4-01",
        "printer_host": "192.168.10.42:7125",
        "endpoint_url": "https://admin:hunter2@10.0.0.15/api",
        "access_code": "87654321",
        "api_key": "fka_secret_value",
        "authorization": "Bearer topsecret123",
        "nested": [
            {"client_secret": "cs_abc", "password": "pw", "cookie": "sid=xyz", "private_key": "pem"},
            "upstream=printer-02.local:7125 token=tok_999 Bearer abc.def.ghi",
        ],
        "timestamp": "2026-12-06T23:07:34Z",
    }
    cleaned = webhooks.redact_payload(payload)
    assert cleaned["printer_name"] == "mk4-01"
    assert cleaned["timestamp"] == "2026-12-06T23:07:34Z"
    assert cleaned["access_code"] == "[REDACTED]"
    assert cleaned["api_key"] == "[REDACTED]"
    assert cleaned["authorization"] == "[REDACTED]"
    assert cleaned["nested"][0] == {
        "client_secret": "[REDACTED]",
        "password": "[REDACTED]",
        "cookie": "[REDACTED]",
        "private_key": "[REDACTED]",
    }
    serialized = json.dumps(cleaned)
    for leaked in ("192.168.10.42", "10.0.0.15", "hunter2", "87654321", "fka_secret_value", "topsecret123", "printer-02.local:7125", "tok_999"):
        assert leaked not in serialized


def test_scoped_api_crud_signing_dedup_dlq_replay_and_revocation(isolated_webhook_state, monkeypatch):
    webhooks.set_egress_allowlist(["hooks.example.com"])
    monkeypatch.setattr(service, "capability_configured", lambda cap: cap == "webhooks")
    monkeypatch.setattr(service, "require_capability", lambda cap, during_drain=False: _base_cfg(extensions=["webhooks"]))
    monkeypatch.setattr(
        production_fleet,
        "read",
        lambda _tx, _pid, _status, _offset, _limit: ({"printers": [{"id": "p1", "pool_id": "pool-1"}], "more": False}, 200),
    )
    monkeypatch.setattr(
        companion_auth,
        "scoped_tx",
        lambda principal, *, action, min_level, op, callback, **_kw: callback(None, {"user_id": principal.principal_id}),
    )
    monkeypatch.setattr(
        companion_auth,
        "scoped_write_tx",
        lambda principal, *, action, min_level, op, callback, **_kw: callback(None, {"user_id": principal.principal_id}),
    )

    create_req = _make_request(
        "POST",
        "/api/production/v1/webhooks",
        body={
            "url": "https://hooks.example.com/wh",
            "event_kinds": ["job.held", "job.approved"],
            "project_key": "proj-alpha",
            "pool_id": "pool-1",
        },
        user_id="usr_1",
    )
    create_resp = asyncio.run(webhooks_api.handle(create_req))
    assert create_resp.status_code == 201
    created = json.loads(create_resp.body)
    sub_id = created["id"]
    raw_secret = created["signing_secret"]
    assert raw_secret.startswith("whsec_")

    # GET never returns raw signing secret; foreign owner gets 404.
    get_resp = asyncio.run(webhooks_api.handle(_make_request("GET", f"/api/production/v1/webhooks/{sub_id}", user_id="usr_1", path_params={"id": sub_id})))
    assert get_resp.status_code == 200
    assert "signing_secret" not in json.loads(get_resp.body)

    foreign_resp = asyncio.run(webhooks_api.handle(_make_request("GET", f"/api/production/v1/webhooks/{sub_id}", user_id="usr_2", path_params={"id": sub_id})))
    assert foreign_resp.status_code == 404

    # Cross-scope filtering drops foreign owner/project/pool events.
    assert webhooks.enqueue_scoped_event({"event_kind": "job.held", "owner_id": "usr_2", "project_key": "proj-alpha", "pool_id": "pool-1"}) == []
    assert webhooks.enqueue_scoped_event({"event_kind": "job.held", "owner_id": "usr_1", "project_key": "proj-beta", "pool_id": "pool-1"}) == []
    assert webhooks.enqueue_scoped_event({"event_kind": "job.held", "owner_id": "usr_1", "project_key": "proj-alpha", "pool_id": "pool-2"}) == []
    assert webhooks.enqueue_scoped_event({"event_kind": "work_order.updated", "owner_id": "usr_1", "project_key": "proj-alpha", "pool_id": "pool-1"}) == []

    # Idempotent dedup on matching scope.
    enqueued = webhooks.enqueue_scoped_event({
        "event_kind": "job.held",
        "owner_id": "usr_1",
        "project_key": "proj-alpha",
        "pool_id": "pool-1",
        "idempotency_key": "evt-100",
        "payload": {"job_id": "job_1", "printer_ip": "192.168.1.99"},
    })
    assert len(enqueued) == 1
    assert webhooks.enqueue_scoped_event({
        "event_kind": "job.held",
        "owner_id": "usr_1",
        "project_key": "proj-alpha",
        "pool_id": "pool-1",
        "idempotency_key": "evt-100",
        "payload": {"job_id": "job_1"},
    }) == []

    # Verify HMAC signature and headers on delivery attempt, then drive bounded retries -> DLQ.
    seen_headers: list[dict[str, str]] = []
    seen_bodies: list[bytes] = []

    def _fail_sender(_url, headers, body_bytes):
        seen_headers.append(headers)
        seen_bodies.append(body_bytes)
        return 502, "bad_gateway"

    t = time.time() + 1.0
    for expected_retried, expected_dlq in ((1, 0), (1, 0), (1, 0), (0, 1)):
        res = webhooks.deliver_pending(sender=_fail_sender, now=t)
        assert res["retried"] == expected_retried
        assert res["dead_lettered"] == expected_dlq
        t += webhooks.MAX_BACKOFF_S + 1.0

    assert len(seen_headers) == webhooks.MAX_RETRY_ATTEMPTS
    hdr = seen_headers[0]
    assert hdr["X-Spoolwarden-Webhook-Version"] == "1"
    assert hdr["X-Spoolwarden-Idempotency-Key"] == "evt-100"
    assert webhooks.verify_signature(
        raw_secret,
        hdr["X-Spoolwarden-Timestamp"],
        hdr["X-Spoolwarden-Delivery-Id"],
        seen_bodies[0],
        hdr["X-Spoolwarden-Signature-256"],
    )

    dlq = webhooks.get_dead_letter_queue("usr_1", sub_id)
    assert len(dlq["items"]) == 1
    delivery_id = dlq["items"][0]["delivery_id"]

    # Replay via API succeeds with fresh timestamp and same idempotency_key.
    replay_res = webhooks.replay_delivery(sub_id, delivery_id, "usr_1", sender=lambda _u, _h, _b: 200, now=5000.0)
    assert replay_res["status"] == "delivered"
    assert replay_res["idempotency_key"] == "evt-100"
    assert replay_res["timestamp"] == 5000

    # Revocation purges queued deliveries and blocks replay (409).
    webhooks.enqueue_scoped_event({
        "event_kind": "job.approved",
        "owner_id": "usr_1",
        "project_key": "proj-alpha",
        "pool_id": "pool-1",
        "idempotency_key": "evt-101",
    })
    del_resp = asyncio.run(webhooks_api.handle(_make_request("DELETE", f"/api/production/v1/webhooks/{sub_id}", user_id="usr_1", path_params={"id": sub_id})))
    assert del_resp.status_code == 200
    assert json.loads(del_resp.body)["revoked_at"] is not None

    replay_revoked = asyncio.run(webhooks_api.handle(_make_request(
        "POST",
        f"/api/production/v1/webhooks/{sub_id}/replay",
        body={"delivery_id": delivery_id},
        user_id="usr_1",
        path_params={"id": sub_id},
    )))
    assert replay_revoked.status_code == 409


def test_dead_letter_queue_bounded_cap(isolated_webhook_state):
    webhooks.set_egress_allowlist(["hooks.example.com"])
    sub = webhooks.create_subscription(
        owner_id="usr_cap",
        url="https://hooks.example.com/cap",
        event_kinds=["job.held"],
    )
    total = webhooks.MAX_DEAD_LETTER_QUEUE + 5
    for idx in range(total):
        webhooks.enqueue_scoped_event({
            "event_kind": "job.held",
            "owner_id": "usr_cap",
            "idempotency_key": f"evt-cap-{idx}",
        })
    t = time.time() + 1.0
    for _ in range(webhooks.MAX_RETRY_ATTEMPTS):
        webhooks.deliver_pending(sender=lambda _u, _h, _b: 500, now=t)
        t += webhooks.MAX_BACKOFF_S + 1.0

    dlq = webhooks.get_dead_letter_queue("usr_cap", sub["id"])
    assert len(dlq["items"]) == webhooks.MAX_DEAD_LETTER_QUEUE
    assert dlq["dropped_count"] == 5
    assert dlq["items"][0]["idempotency_key"] == "evt-cap-5"


def test_mounted_webhooks_disabled_404_including_oversized_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(service, "capability_configured", lambda cap: False)
    with TestClient(
        create_app(
            sm=object(),
            printers=SimpleNamespace(state=lambda *a, **kw: {}),
            enabled_modules=frozenset({"server", "enterprise", "print_management"}),
        )
    ) as client:
        r_get = client.get("/api/production/v1/webhooks")
        assert r_get.status_code == 404
        assert r_get.json() == {"error": "not_found"}

        oversized = b"{" + b" " * (webhooks.MAX_PAYLOAD_BYTES + 1024) + b"}"
        r_post = client.post(
            "/api/production/v1/webhooks",
            content=oversized,
            headers={"Content-Type": "application/json"},
        )
        assert r_post.status_code == 404
        assert r_post.json() == {"error": "not_found"}


def test_mounted_webhooks_auth_rbac_step_up_and_admin_ip(pg_role_conn, pg_store, tmp_path, monkeypatch):
    from enterprise_seal import mint_test_session
    from test_enterprise_pg_ctx_catalog_grants import _seed_role
    from test_print_management_ownership import _login

    with pg_store["helper"].write.helper() as tx:
        current = policy.load_policy(tx=tx, apply_break_glass=False)
        current["network"]["admin_allowlist"] = ["198.51.100.0/24"]
        current["step_up"]["production.gateway.manage:RW"] = {"aal": 2, "max_age_s": 900, "min_level": 2}
        policy.save_policy(current, tx=tx)

    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        _seed_role(cur, "wh-operator", {"production.events__view": 1, "production.fleet__view": 1})
        _, op_tok = _login(cur, "wh-op", "wh-operator")
        admin_id, _ = _login(cur, "wh-admin", "administrator")

    owner.execute(
        "INSERT INTO production.printer_profile(printer_id,owner_id,pool_id,registry_generation,revision,config_digest) "
        "VALUES(%s,%s,%s,1,1,%s)",
        ("wh-printer-1", admin_id, "pool-1", "a" * 64),
    )
    aal1_tok, _ = mint_test_session(
        admin_id, auth_method="local", kind="client", aal=1,
        auth_time=datetime.now(timezone.utc) - timedelta(seconds=10),
    )
    aal2_tok, _ = mint_test_session(
        admin_id, auth_method="local", kind="client", aal=2,
        auth_time=datetime.now(timezone.utc) - timedelta(seconds=10),
    )

    state_dir = tmp_path / "state"
    etc_dir = tmp_path / "etc"
    etc_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FK_STATE", str(state_dir))
    monkeypatch.setenv("FK_ETC", str(etc_dir))
    cfg = _base_cfg(extensions=["webhooks"])
    config.save(cfg)
    webhooks.set_egress_allowlist(["hooks.example.com"])

    body = {
        "url": "https://hooks.example.com/wh",
        "event_kinds": ["job.held"],
        "pool_id": "pool-1",
    }
    with TestClient(
        create_app(
            sm=object(),
            printers=SimpleNamespace(state=lambda *a, **kw: {}),
            enabled_modules=frozenset({"server", "enterprise", "print_management"}),
        ),
        client=("198.51.100.10", 50000),
    ) as allowed_client:
        assert allowed_client.get("/api/production/v1/webhooks").status_code == 401
        assert allowed_client.post(
            "/api/production/v1/webhooks",
            headers={"Authorization": f"Bearer {op_tok}"},
            json=body,
        ).status_code == 403
        su = allowed_client.post(
            "/api/production/v1/webhooks",
            headers={"Authorization": f"Bearer {aal1_tok}"},
            json=body,
        )
        assert su.status_code == 403
        assert su.json()["error"] == "step_up_required"

        bad_wild = allowed_client.post(
            "/api/production/v1/webhooks",
            headers={"Authorization": f"Bearer {aal2_tok}"},
            json={**body, "project_key": "*"},
        )
        assert bad_wild.status_code == 400

        bad_pool_wild = allowed_client.post(
            "/api/production/v1/webhooks",
            headers={"Authorization": f"Bearer {aal2_tok}"},
            json={**body, "pool_id": "*"},
        )
        assert bad_pool_wild.status_code == 400

        unknown_pool = allowed_client.post(
            "/api/production/v1/webhooks",
            headers={"Authorization": f"Bearer {aal2_tok}"},
            json={**body, "pool_id": "nonexistent-pool"},
        )
        assert unknown_pool.status_code == 404

        ok = allowed_client.post(
            "/api/production/v1/webhooks",
            headers={"Authorization": f"Bearer {aal2_tok}"},
            json=body,
        )
        assert ok.status_code == 201, ok.text

    with TestClient(
        create_app(
            sm=object(),
            printers=SimpleNamespace(state=lambda *a, **kw: {}),
            enabled_modules=frozenset({"server", "enterprise", "print_management"}),
        ),
        client=("203.0.113.50", 50000),
    ) as denied_client:
        ip_denied = denied_client.post(
            "/api/production/v1/webhooks",
            headers={"Authorization": f"Bearer {aal2_tok}"},
            json=body,
        )
        assert ip_denied.status_code == 403
        assert ip_denied.json()["error"] == "admin_ip_denied"


def test_ssrf_rejects_private_cgnat_ula_mapped_nat64_wildcard_ip_and_mixed_dns(isolated_webhook_state, monkeypatch):
    for bad_host in (
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "fd00::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "64:ff9b::127.0.0.1",
        "64:ff9b:1::1",
        "*.168.1.1",
        "*.123",
    ):
        with pytest.raises(webhooks.WebhookValidationError):
            webhooks.set_egress_allowlist([bad_host])

    webhooks.set_egress_allowlist(["rebind.example.com"])
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ],
    )
    with pytest.raises(webhooks.WebhookValidationError):
        webhooks._default_sender("https://rebind.example.com/hook", {}, b"{}")

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_kw: [])
    with pytest.raises(webhooks.WebhookValidationError):
        webhooks._default_sender("https://rebind.example.com/hook", {}, b"{}")


def test_never_wider_reconcile_and_drain_strip_unapproved_extensions(tmp_path, monkeypatch):
    approved = _base_cfg()
    local = service.policy_record(approved)
    before = _base_cfg(extensions=["webhooks"])
    after = {
        "modules": dict(before["modules"]),
        "print_management": {**before["print_management"], "draining": True},
    }
    with pytest.raises(modules.ModuleError):
        service.next_approval(before, after, local, reconcile=True)

    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(config, "load_raw", lambda: _base_cfg(extensions=["webhooks"]))
    monkeypatch.setattr(config, "print_management_activation", lambda: local)
    saved: list[dict] = []
    monkeypatch.setattr(config, "save", lambda cfg, **_kw: saved.append(cfg))
    from spoolwarden.cli import context as cli_context
    monkeypatch.setattr(cli_context, "_require_root", lambda: True)
    from spoolwarden.enterprise.store import StoreError, admin_ops

    def _raise_store():
        raise StoreError("offline")

    monkeypatch.setattr(admin_ops, "open_owner_connection", _raise_store)
    assert plugin._drain(None) == 0
    assert saved and "extensions" not in saved[0]["print_management"]


def test_cross_owner_dlq_and_idempotency_isolation(isolated_webhook_state):
    webhooks.set_egress_allowlist(["hooks.example.com"])
    sub_a = webhooks.create_subscription(owner_id="usr_a", url="https://hooks.example.com/a", event_kinds=["job.held"])
    sub_b = webhooks.create_subscription(owner_id="usr_b", url="https://hooks.example.com/b", event_kinds=["job.held"])

    for idx in range(webhooks.MAX_DLQ_PER_OWNER + 5):
        webhooks.enqueue_scoped_event({"event_kind": "job.held", "owner_id": "usr_a", "idempotency_key": f"a-{idx}"})
    for idx in range(3):
        webhooks.enqueue_scoped_event({"event_kind": "job.held", "owner_id": "usr_b", "idempotency_key": f"b-{idx}"})

    t = time.time() + 1.0
    for _ in range(webhooks.MAX_RETRY_ATTEMPTS):
        webhooks.deliver_pending(sender=lambda _u, _h, _b: (500, "err 10.0.0.5 Bearer tok_abc"), now=t)
        t += webhooks.MAX_BACKOFF_S + 1.0

    dlq_a = webhooks.get_dead_letter_queue("usr_a", sub_a["id"])
    dlq_b = webhooks.get_dead_letter_queue("usr_b", sub_b["id"])
    assert len(dlq_a["items"]) == webhooks.MAX_DLQ_PER_OWNER
    assert dlq_a["dropped_count"] == 5
    assert len(dlq_b["items"]) == 3
    assert dlq_b["dropped_count"] == 0
    assert "10.0.0.5" not in (dlq_b["items"][0]["last_error"] or "")
    assert "tok_abc" not in (dlq_b["items"][0]["last_error"] or "")

    for idx in range(webhooks.MAX_SEEN_PER_OWNER + 10):
        webhooks.enqueue_scoped_event({"event_kind": "job.held", "owner_id": "usr_a", "idempotency_key": f"seen-a-{idx}"})
    assert webhooks.enqueue_scoped_event({"event_kind": "job.held", "owner_id": "usr_b", "idempotency_key": "b-0"}) == []


def test_corrupted_webhooks_key_raises_runtime_error(isolated_webhook_state):
    key_path = webhooks._key_path()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(b"not-valid-base64!!!")
    with pytest.raises(RuntimeError):
        webhooks._load_or_create_key()
