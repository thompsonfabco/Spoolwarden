"""Fault 13: Print Management answers a busy database (StoreBusy) with 503 to try again, never 500 and never "not
available"."""
from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from spoolwarden import modules
from spoolwarden.enterprise import store
from spoolwarden.plugins.print_management import gateway_status_api, service
from spoolwarden.plugins.print_management.gateway import media_relay

PLUGIN = Path(service.__file__).parent              # the Print Management sources
ROUTES = sorted([*PLUGIN.glob("*_api.py"), *PLUGIN.glob("gateway/*.py")])    # every module that answers a request


def _busy(*_args, **_kwargs):
    raise store.StoreBusy()


@pytest.fixture
def busy_store(monkeypatch):
    """A capability check on a Hub that has Print Management on and no database connection free."""
    cfg = {"print_management": True}
    monkeypatch.setattr(service.config, "load", lambda: cfg)
    monkeypatch.setattr(service.config, "print_management_activation", lambda: "on")
    monkeypatch.setattr(service, "policy_record", lambda _cfg: "on")
    monkeypatch.setattr(service, "_enabled", lambda _cfg: True)
    monkeypatch.setattr(service.demo, "is_on", lambda: False)
    monkeypatch.setattr(service, "_options", lambda _cfg: ("p", False))
    monkeypatch.setattr(service, "_effective_capabilities", lambda _cfg: {"core"})
    monkeypatch.setattr(service, "_store_reader", lambda: SimpleNamespace(public_policy=_busy))


def test_a_capability_check_says_busy_to_a_route_and_stays_a_refusal_to_the_rest(busy_store):
    with pytest.raises(store.StoreBusy) as caught:
        service.require_capability("core")
    assert isinstance(caught.value, modules.ModuleError) and caught.value.reason == "pool_exhausted"
    with pytest.raises(store.StoreBusy):        # not False, which a route reads as "not available"
        service.capability_enabled("core")


def test_the_gateway_status_route_answers_503_when_no_connection_is_free_for_the_attempt(monkeypatch):
    binding = SimpleNamespace(reason="")
    monkeypatch.setattr(gateway_status_api, "_proof", lambda request: (b"t", uuid4()))
    monkeypatch.setattr(gateway_status_api, "_authorized", lambda *a: (binding, None, None))
    monkeypatch.setattr(gateway_status_api, "_broker", lambda request: None)
    monkeypatch.setattr(gateway_status_api, "_frame_snapshot", lambda *a: {})
    monkeypatch.setattr(gateway_status_api, "_active_attempt", _busy)
    request = SimpleNamespace(path_params={"id": str(uuid4())}, query_params={}, url=SimpleNamespace(path="/x/status"))
    reply = asyncio.run(gateway_status_api.handle(request))
    assert reply.status_code == 503 and reply.headers["Retry-After"] == "2"
    assert json.loads(reply.body)["error"] == "ent_db_unavailable"


def test_a_busy_database_is_no_refused_camera(monkeypatch):
    monkeypatch.setattr(media_relay.companion_auth, "scoped_tx", _busy)
    monkeypatch.setattr(media_relay.companion_auth, "proof", lambda request: SimpleNamespace(principal_kind="user"))
    monkeypatch.setattr(media_relay, "_capability_enabled", lambda cap: True)
    request = SimpleNamespace(method="GET", headers={}, query_params={}, path_params={"id": str(uuid4())},
                              app=SimpleNamespace(state=SimpleNamespace()))
    reply = asyncio.run(media_relay.handle(request))
    assert reply.status_code == 503 and json.loads(reply.body)["error"] == "ent_db_unavailable"
    assert media_relay._still(_busy) is False       # a running stream ends, as before


def _names(handler: ast.ExceptHandler) -> str:
    return ast.unparse(handler.type) if handler.type else ""


@pytest.mark.parametrize("source", ROUTES, ids=lambda p: p.name)
def test_no_route_reads_a_busy_database_as_unavailable(source):
    """Every handler that answers "unavailable" has, before it in its own try, one for StoreBusy."""
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Try):
            continue
        said_busy = False
        for handler in node.handlers:
            names = _names(handler)
            said_busy = said_busy or "StoreBusy" in names
            answers = any(isinstance(n, ast.Constant) and n.value == "unavailable" for n in ast.walk(handler))
            if answers and ("StoreError" in names or "ModuleError" in names):
                assert said_busy, f"{source.name}:{handler.lineno}"
