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
