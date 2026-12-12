"""RTA-X0011 and RTA-X0083: a gateway client (service account) reads its endpoints and the endpoint status."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from spoolwarden.enterprise import store
from spoolwarden.enterprise.store.repos import production_gateway_status
from spoolwarden.plugins.print_management import endpoint_registry, gateway_status_api, service

_ENDPOINT = str(uuid4())  # endpoint id the tests ask about


def _request(user, *, path=None, method="GET"):
    """A request as the middleware leaves it for the given authenticated principal."""
    path = path or f"/api/production/v1/gateway/endpoints/{_ENDPOINT}/status"
    return SimpleNamespace(
        state=SimpleNamespace(token="fka_unit_token", user=user, client_ip="127.0.0.1", mtls_verified=False),
        client=SimpleNamespace(host="127.0.0.1"), method=method, headers={}, query_params={},
        path_params={"id": _ENDPOINT}, url=SimpleNamespace(path=path), app=SimpleNamespace(state=SimpleNamespace()))


_SERVICE = {"id": "sa_unit", "type": "service", "owner_id": "usr_owner"}  # the middleware's answer for an fka_ token


def test_x0011_the_proof_accepts_a_service_account_and_not_a_device():
    proof = gateway_status_api._proof(_request(_SERVICE))
    assert proof.kind == "service_account" and proof[1] == "sa_unit" and proof.client_ip == "127.0.0.1"
    assert gateway_status_api._proof(_request({"id": "usr_1", "type": "user"})).kind == "user"
    assert gateway_status_api._proof(_request({"id": "dev_1", "type": "device"})) is None


def test_x0011_the_status_route_answers_a_service_account_with_the_attempt(monkeypatch):
    seen = {}

    def scoped(principal, **kw):
        seen.update(kw, kind=principal.principal_kind)
        return kw["callback"](SimpleNamespace(), {"actor_id": "usr_owner"})

    context = {"revision": 3, "kind": "physical", "printer_id": "prn-1", "registry_generation": 2,
               "event_epoch": str(uuid4()), "enrollment": 5,
               "attempt": {"attempt_id": str(uuid4()), "attempt_revision": 7, "state": "running"}}
    monkeypatch.setattr(service, "require_capability", lambda *_a, **_kw: {})
    monkeypatch.setattr(gateway_status_api.companion_auth, "scoped_tx", scoped)
    monkeypatch.setattr(production_gateway_status, "status_context", lambda _tx, _endpoint: context)
    monkeypatch.setattr(gateway_status_api, "get_ctx", lambda _request: SimpleNamespace(printers=SimpleNamespace(production_fleet=None)))
    response = asyncio.run(gateway_status_api.handle(_request(_SERVICE)))
    assert response.status_code == 200
    body = json.loads(response.body)
    assert body["endpoint_id"] == _ENDPOINT and body["endpoint_revision"] == 3
    assert body["attempt"] == context["attempt"]
    assert seen["action"] == "production.gateway.status" and seen["op"] == "status" and seen["endpoint_id"] == _ENDPOINT
    assert seen["kind"] == "service_account"


def test_x0011_a_service_account_outside_the_endpoint_scope_gets_not_found(monkeypatch):
    def refuse(_principal, **_kw):
        raise store.PermissionDenied("gateway client scope denied")

    monkeypatch.setattr(service, "require_capability", lambda *_a, **_kw: {})
    monkeypatch.setattr(gateway_status_api.companion_auth, "scoped_tx", refuse)
    response = asyncio.run(gateway_status_api.handle(_request(_SERVICE)))
    assert response.status_code == 404


def test_x0011_the_endpoint_list_answers_a_service_account(monkeypatch):
    rows = [{"id": _ENDPOINT, "slug": "ep", "display_name": "Ep", "kind": "physical", "revision": 1,
             "reviewed": True, "enabled": False}]
    monkeypatch.setattr(endpoint_registry, "_client_page", lambda request, offset, limit: rows if request.state.user["type"] == "service" and (offset, limit) == (0, 50) else None)
    request = _request(_SERVICE, path="/api/production/v1/gateway/endpoints")
    request.path_params = {}
    response = asyncio.run(endpoint_registry._handle(request))
    assert response.status_code == 200 and json.loads(response.body) == {"endpoints": rows}
    device = _request({"id": "dev_1", "type": "device"}, path="/api/production/v1/gateway/endpoints")
    assert asyncio.run(endpoint_registry._handle(device)).status_code == 401


def test_x0083_the_status_context_builds_the_same_binding_a_user_read_does():
    epoch = str(uuid4())
    binding = production_gateway_status.binding_from_context(
        _ENDPOINT, {"revision": 3, "kind": "physical", "printer_id": "prn-1", "registry_generation": 2,
                    "event_epoch": epoch, "enrollment": 5}, ("service_account", "sa_unit"))
    assert (binding.endpoint, binding.revision, binding.source, binding.generation, binding.epoch, binding.enrollment,
            binding.reason) == (_ENDPOINT, 3, "prn-1", 2, epoch, 5, None)
    unreviewed = production_gateway_status.binding_from_context(
        _ENDPOINT, {"revision": 3, "kind": "physical", "printer_id": "prn-1", "registry_generation": 2,
                    "event_epoch": None, "enrollment": 0}, ("service_account", "sa_unit"))
    assert unreviewed.reason == "review_required" and unreviewed.source is None
