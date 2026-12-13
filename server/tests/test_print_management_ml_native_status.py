"""The native listener's status routes answer from the endpoint status (RTA-X0102)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from spoolwarden.plugins.print_management import gateway_status_api, service
from spoolwarden.plugins.print_management.companion import auth as companion_auth
from spoolwarden.plugins.print_management.companion.auth import PrincipalProof
from spoolwarden.plugins.print_management.gateway import listener

_ENDPOINT = str(uuid4())  # endpoint id the requests name


class _Broker:
    """A status broker whose endpoint is connected and printing."""

    def __init__(self):
        self.asked = []  # bindings the listener asked for a frame

    def snapshot(self, binding, **_kw):
        self.asked.append(binding)
        return {"endpoint_id": _ENDPOINT, "connection_state": "connected", "printer_state": "printing",
                "progress_percent": 42, "eta_seconds": 600, "temperatures_c": {"nozzle": 215.0, "bed": 60.0}}


def _native_request(broker, method="GET", path="/api/job", body=b""):
    async def _stream():
        if body:
            yield body

    printers = SimpleNamespace(production_fleet=SimpleNamespace(gateway=broker))
    return SimpleNamespace(
        state=SimpleNamespace(token="tok-user-ml", user={"id": "usr_1", "type": "user"}, client_ip="127.0.0.1"),
        path_params={"profile_id": "orca-host", "id": _ENDPOINT},
        method=method,
        url=SimpleNamespace(path=path, query=""),
        headers={"host": "gw.example.test"},
        stream=_stream,
        app=SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(printers=printers))),
        client=SimpleNamespace(host="127.0.0.1"),
    )


@pytest.fixture
def native_endpoint(monkeypatch):
    """An enabled, qualified native endpoint the signed-in owner may use; the status read is the status route's."""
    monkeypatch.setattr(service, "capability_enabled", lambda *_a, **_kw: True, raising=False)
    monkeypatch.setattr(listener, "_load_native_context", lambda *_a: {
        "binding_meta": None, "manage_all": False, "has_qualifications": True, "matched_qualification": True,
        "profile_tls_mode": "strict_ca", "preserves_admission_context": False,
        "ep_ctx": {"owner_id": "usr_1", "enabled": True, "native_enabled": True, "allowed_host": "gw.example.test",
                   "endpoint_profile": {"profile_revision": 1}},
    })
    monkeypatch.setattr(companion_auth, "scoped_tx", lambda *_a, **kw: kw["callback"](object(), {"actor_id": "usr_1"}))
    allowed = {"value": True}  # whether the status route's own check lets this caller read the endpoint
    binding = SimpleNamespace(endpoint=_ENDPOINT, reason=None)  # the binding the status check resolves
    seen = []  # (endpoint, path) pairs the status check was asked about

    def _authorized(proof, endpoint, path):
        seen.append((str(endpoint), path))
        return (binding, None, None) if allowed["value"] else None

    monkeypatch.setattr(gateway_status_api, "_authorized", _authorized)
    return SimpleNamespace(allowed=allowed, binding=binding, seen=seen)


def test_x0102_a_native_status_route_answers_from_the_endpoint_status(native_endpoint):
    broker = _Broker()
    resp = asyncio.run(listener.handle_native(_native_request(broker)))
    assert resp.status_code == 200, resp.body
    body = json.loads(resp.body)
    assert body["state"] == "Printing" and body["progress"]["completion"] == 42
    assert broker.asked == [native_endpoint.binding]
    assert native_endpoint.seen == [(_ENDPOINT, f"/api/production/v1/gateway/endpoints/{_ENDPOINT}/status")]


def test_x0102_a_caller_the_status_route_refuses_gets_no_printer_state(native_endpoint):
    native_endpoint.allowed["value"] = False
    broker = _Broker()
    resp = asyncio.run(listener.handle_native(_native_request(broker)))
    assert resp.status_code == 503
    assert json.loads(resp.body)["error"] == "printer_unavailable"
    assert broker.asked == []


def test_x0102_a_native_upload_does_not_read_the_status(native_endpoint):
    broker = _Broker()
    req = _native_request(broker, method="POST", path="/api/files/local", body=b"G28\n")
    req.headers = {"host": "gw.example.test", "x-file-name": "part.gcode"}
    resp = asyncio.run(listener.handle_native(req))
    assert resp.status_code == 503 and json.loads(resp.body)["error"] == "upload_unavailable"
    assert native_endpoint.seen == [] and broker.asked == []


def test_x0102_the_service_account_proof_is_the_status_route_proof():
    """The native listener asks the status route's own check with the status route's proof of the caller."""
    req = _native_request(_Broker())
    req.state.user = {"id": "sa_ml_1", "type": "service", "owner_id": "usr_1"}
    proof = gateway_status_api._proof(req)
    assert proof is not None and proof.kind == "service_account" and proof.subject == "sa_ml_1"
    assert isinstance(companion_auth.proof(req), PrincipalProof)


def test_x0102_a_native_read_that_is_not_a_status_route_does_not_read_the_status(native_endpoint):
    broker = _Broker()
    req = _native_request(broker, path="/server/files/list")
    req.path_params = {"profile_id": "orca-moonraker", "id": _ENDPOINT}
    asyncio.run(listener.handle_native(req))
    assert native_endpoint.seen == [] and broker.asked == []


def test_x0102_the_status_is_read_only_after_the_operation_is_allowed(native_endpoint, monkeypatch):
    """A caller the per-operation check refuses costs no status read."""
    from spoolwarden.enterprise import store

    def _refuse(*_a, **_kw):
        raise store.PermissionDenied("no status right")

    monkeypatch.setattr(companion_auth, "scoped_tx", _refuse)
    broker = _Broker()
    resp = asyncio.run(listener.handle_native(_native_request(broker)))
    assert resp.status_code == 403
    assert native_endpoint.seen == [] and broker.asked == []
