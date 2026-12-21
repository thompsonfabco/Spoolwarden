"""Server wave 3, group prod: native uploads, camera relay pauses, HEAD reads, native PUT permission, receipt retention
and the gateway client enrol command (RTA-X0102, X0122, X0159, X0191, X0259, X0321, X0377)."""
from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.datastructures import QueryParams

from spoolwarden.plugins.print_management import permissions, service, usage_api, webhooks, webhooks_api
from spoolwarden.plugins.print_management.companion import identity
from spoolwarden.plugins.print_management.companion.auth import PrincipalProof
from spoolwarden.plugins.print_management.gateway import listener, media_relay
from spoolwarden.plugins.print_management.gateway.parser import parse_profile_request
from spoolwarden.plugins.print_management.gateway.protocols import get_adapter
from spoolwarden.plugins.print_management.gateway.protocols.base import ProtocolError

_ENDPOINT = str(uuid4())  # endpoint id the native requests name


def _native(profile, method, path, body, headers=None):
    """One native request through the full ingress checks, with no upload store from the Hub."""
    return listener.dispatch_native_request(
        profile_id=profile, method=method, path=path, body_bytes=body,
        headers={"host": "gw.example.test", **(headers or {})},
        principal=PrincipalProof(b"a" * 32, "service_account", "sa_1", "usr_1", "127.0.0.1", True),
        endpoint_id=_ENDPOINT, allowed_host="gw.example.test",
        binding_meta={"allowed_operations": ["submit"], "allowed_endpoints": [_ENDPOINT]},
    )


@pytest.mark.parametrize("profile,method,path,body,headers", [
    ("orca-host", "POST", "/api/files/local", b"G28\n", {"x-file-name": "part.gcode"}),
    ("orca-moonraker", "POST", "/server/files/upload", b"G28\n", {"x-file-name": "part.gcode"}),
    ("prusa-link", "PUT", "/api/v1/files/usb/part.bgcode", b"GCDE\x01\x00", {}),
])
def test_x0102_a_native_upload_without_an_upload_store_is_refused(profile, method, path, body, headers):
    status, payload = _native(profile, method, path, body, headers)
    assert status == 503
    assert payload["error"] == "upload_unavailable"
    assert "artifact_id" not in payload


def test_x0102_a_legacy_prusalink_upload_without_a_store_is_refused_and_a_stored_one_is_kept():
    adapter = get_adapter("prusa-link", dialect="legacy")
    req = parse_profile_request(adapter.spec, "POST", "/api/files/local", body_bytes=b"G28\n",
                                headers={"x-file-name": "part.gcode"})
    with pytest.raises(ProtocolError) as exc:
        adapter.handle_request({}, req)
    assert (exc.value.status_code, exc.value.error_code) == (503, "upload_unavailable")
    artifact = str(uuid4())
    code, body = adapter.handle_request({"store_upload": lambda **_kw: {"artifact_id": artifact}}, req)
    assert code == 201 and body["artifact_id"] == artifact


def test_x0122_a_camera_frame_pause_longer_than_the_poll_keeps_the_stream_open():
    checks = []

    async def frames():
        yield b"frame-0"
        await asyncio.sleep(0.3)  # several poll intervals with no frame
        yield b"frame-1"

    def verify():
        checks.append(1)
        return True

    async def collect():
        return [chunk async for chunk in media_relay.relay_camera_frames(
            frame_iter=frames(), verify_fn=verify, poll_interval_s=0.05)]

    assert asyncio.run(asyncio.wait_for(collect(), timeout=5)) == [b"frame-0", b"frame-1"]
    assert len(checks) >= 3  # the credential was still checked while the frame was late


def test_x0122_a_revoked_credential_during_a_pause_closes_and_stops_the_pending_read():
    state = {"closed": False}

    async def frames():
        try:
            yield b"frame-0"
            await asyncio.sleep(5)
            yield b"frame-1"
        finally:
            state["closed"] = True

    calls = []

    def verify():
        calls.append(1)
        return len(calls) <= 2

    async def collect():
        out = [chunk async for chunk in media_relay.relay_camera_frames(
            frame_iter=frames(), verify_fn=verify, poll_interval_s=0.05)]
        await asyncio.sleep(0)  # let the cancelled read finish
        return out

    assert asyncio.run(asyncio.wait_for(collect(), timeout=3)) == [b"frame-0"]
    assert state["closed"] is True


def _usage_request(method):
    """A reconciliation list request as the middleware leaves it for a signed-in user."""
    return SimpleNamespace(method=method, query_params=QueryParams(""), path_params={},
                           state=SimpleNamespace(token="tok", user={"id": "usr_1", "type": "user"}),
                           url=SimpleNamespace(path="/api/production/v1/reconciliation"))


def test_x0159_head_on_the_reconciliation_list_answers_like_get(monkeypatch):
    seen = []
    monkeypatch.setattr(service, "require_capability", lambda *_a, **_kw: {})
    monkeypatch.setattr(service, "capability_enabled", lambda *_a, **_kw: True)
    monkeypatch.setattr(usage_api, "_scoped", lambda _proof, cb: seen.append("page") or {"outcome": "ok", "items": []})
    head = asyncio.run(usage_api.handle(_usage_request("HEAD")))
    get = asyncio.run(usage_api.handle(_usage_request("GET")))
    assert head.status_code == get.status_code == 200
    assert head.body == get.body
    assert seen == ["page", "page"]


def _webhook_request(method, path="/api/production/v1/webhooks", sub_id=None):
    """A webhook API request for a signed-in user."""
    return SimpleNamespace(method=method, path_params={"id": sub_id} if sub_id else {},
                           url=SimpleNamespace(path=path),
                           state=SimpleNamespace(token="tok", user={"id": "usr_1", "type": "user"}, client_ip="127.0.0.1"))


def test_x0191_head_on_the_webhook_list_and_item_answers_like_get(monkeypatch):
    sub = {"id": "sub-1", "project_key": "default", "pool_id": "default"}
    monkeypatch.setattr(service, "require_capability", lambda *_a, **_kw: {})
    monkeypatch.setattr(webhooks_api.companion_auth, "scoped_tx",
                        lambda _p, **kw: kw["callback"](SimpleNamespace(), {"actor_id": "usr_1"}))
    monkeypatch.setattr(webhooks_api.production_gateway_clients, "scope_match", lambda *_a, **_kw: True)
    monkeypatch.setattr(webhooks, "list_subscriptions", lambda _owner, **_kw: [sub])
    monkeypatch.setattr(webhooks, "get_subscription", lambda _sid, _owner, **_kw: sub)
    for path, sub_id in (("/api/production/v1/webhooks", None), ("/api/production/v1/webhooks/sub-1", "sub-1")):
        head = webhooks_api._handle_sync(_webhook_request("HEAD", path, sub_id), b"")
        get = webhooks_api._handle_sync(_webhook_request("GET", path, sub_id), b"")
        assert head.status_code == get.status_code == 200, path
        assert head.body == get.body


def test_x0191_head_on_a_missing_webhook_is_still_not_found(monkeypatch):
    monkeypatch.setattr(service, "require_capability", lambda *_a, **_kw: {})
    monkeypatch.setattr(webhooks_api.companion_auth, "scoped_tx",
                        lambda _p, **kw: kw["callback"](SimpleNamespace(), {"actor_id": "usr_1"}))
    monkeypatch.setattr(webhooks, "get_subscription", lambda _sid, _owner, **_kw: None)
    head = webhooks_api._handle_sync(_webhook_request("HEAD", "/api/production/v1/webhooks/none", "none"), b"")
    assert head.status_code == 404


def test_x0259_a_native_put_upload_has_the_submit_permission():
    path = f"/gateway/native/prusa-link/{_ENDPOINT}/api/v1/files/usb/part.bgcode"
    assert permissions.route_permission("PUT", path) == ("production.gateway.submit", 2)
    assert permissions.route_permission("POST", path) == ("production.gateway.submit", 2)
    assert permissions.route_permission("PUT", "/fleet") == ("production.unknown", 2)  # other PUTs stay unknown


def _retention_fakes(monkeypatch, backlog):
    """Patch the retention tick's storage so each call archives or prunes one queued receipt."""
    from spoolwarden import config, demo
    from spoolwarden.enterprise import store
    from spoolwarden.enterprise.store.repos import production_jobs

    queues = {False: list(backlog), True: list(backlog)}
    transactions = []

    def retain(_tx, receipt, *, prune=False):
        assert receipt is None
        if not queues[prune]:
            return {"outcome": "not_found"}
        return {"outcome": "pruned" if prune else "archived", "receipt_id": queues[prune].pop(0)}

    @contextlib.contextmanager
    def task(name):
        assert name == "production_receipt_retention"
        transactions.append(name)
        yield SimpleNamespace()

    monkeypatch.setattr(demo, "is_on", lambda: False)
    monkeypatch.setattr(config, "load", lambda: {"print_management": {"profile": "manual_core"}})
    monkeypatch.setattr(service, "require_capability", lambda *_a, **_kw: {})
    monkeypatch.setattr(store, "get", lambda _name: SimpleNamespace(write=SimpleNamespace(task=task)))
    monkeypatch.setattr(production_jobs, "retain_receipt", retain)
    return production_jobs, queues, transactions


def test_x0321_one_retention_tick_clears_a_backlog_of_receipts(monkeypatch):
    production_jobs, queues, transactions = _retention_fakes(monkeypatch, [str(uuid4()) for _ in range(40)])
    production_jobs.retention_tick()
    assert queues == {False: [], True: []}
    assert len(transactions) == 2 * 40 + 2  # one short transaction per receipt, plus the empty read of each phase


def test_x0321_one_retention_tick_is_bounded(monkeypatch):
    from spoolwarden.enterprise.store.repos import production_jobs

    cap = getattr(production_jobs, "RECEIPT_RETENTION_BATCH", 1)
    production_jobs, queues, _ = _retention_fakes(monkeypatch, list(range(cap + 7)))
    production_jobs.retention_tick()
    assert cap >= 100  # an hourly tick keeps up with far more than a day's worth of receipts
    assert len(queues[False]) == len(queues[True]) == 7


def _enroll_args(*extra):
    return ["enroll", "--name", "x", "--owner-id", "usr_admin", "--role", "administrator", "--op", "read_own",
            "--project", "p", "--expires-in-days", "1", *extra]


def test_x0377_enrol_without_endpoints_is_a_short_refusal(monkeypatch, capsys):
    from spoolwarden.cli import context

    monkeypatch.setattr(context, "_require_root", lambda: True)
    for kind, extra in (("gateway_status", ()), ("native_slicer", ()), ("gateway_status", ("--endpoint", "not-a-uuid"))):
        assert identity.gateway_client_command(_enroll_args("--kind", kind, *extra)) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["outcome"] == "invalid" and out["error"] and "token" not in out


def test_x0377_enrol_with_an_endpoint_still_prints_the_token(monkeypatch, capsys):
    from spoolwarden.cli import context

    monkeypatch.setattr(context, "_require_root", lambda: True)
    monkeypatch.setattr(identity, "enroll_gateway_client", lambda **kw: ("fka_tok", {"client_kind": kw["client_kind"]}))
    assert identity.gateway_client_command(_enroll_args("--kind", "gateway_status", "--endpoint", _ENDPOINT)) == 0
    assert json.loads(capsys.readouterr().out)["token"] == "fka_tok"


def test_x0143_the_environment_correlation_asks_for_environmental_samples_only(monkeypatch):
    from spoolwarden.plugins.print_management import analytics_api

    seen = {}

    def query(_tx, **kw):
        seen.update(kw)
        return {"outcome": "ok", "samples": [], "attempts": []}

    monkeypatch.setattr(analytics_api.production_analytics, "query_telemetry", query)
    monkeypatch.setattr(analytics_api, "_scoped_read", lambda _proof, cb: cb(SimpleNamespace()))
    request = SimpleNamespace(method="GET", query_params=QueryParams("limit=5"))
    response = analytics_api._run(request, (b"t" * 32, "usr_1"), {}, "environment-correlation")
    assert response.status_code == 200
    assert seen["source_kind"] == "environment" and seen["limit"] == 5
    assert json.loads(response.body)["status"] == "unavailable"  # no environmental samples, nothing inferred
