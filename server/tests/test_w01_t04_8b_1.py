"""The connector's OAuth state (C29) in ENTERPRISE_PG: the Hub keeps it in devices.connector_client and
connector_token, the client secret sealed; the web unit reads and changes it only through the Hub's web-unit routes.
HOME and LEGACY_SPLIT keep oauth.xml."""
from __future__ import annotations

import json
import os
import time

import pytest

pytest.importorskip("mcp")

from mcp.server.auth.provider import TokenError  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from moved_store_fixtures import moved_pg, moved_unreachable  # noqa: E402,F401 - fixtures
from spoolwarden import datastore_mode as dm, moved_store  # noqa: E402
from spoolwarden.api import routes_oauth  # noqa: E402
from spoolwarden.enterprise.store.errors import Unreachable  # noqa: E402
from spoolwarden.enterprise.store.repos import connector  # noqa: E402
from spoolwarden.web import auth  # noqa: E402
from spoolwarden.web.slots import SlotError  # noqa: E402

SECRET = "client-secret-value"  # the registered client's secret


@pytest.fixture(autouse=True)
def _own_dirs(tmp_path, monkeypatch):
    for name in ("SPOOLWARDEN_STATE", "SPOOLWARDEN_ETC"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    assert os.environ["SPOOLWARDEN_STATE"]


def _entry(**more) -> dict:
    """A code or token entry as the provider writes it."""
    return {"client_id": "c1", "scopes": ["filament"], "expires_at": time.time() + 600, **more}


class HubKit:
    """The web unit's channel to the Hub, answered by the repository over a JSON round trip."""

    def __init__(self):
        self.down = False  # True: the Hub does not answer

    def post(self, path, body):
        if self.down:
            raise SlotError("not reachable", code="unreachable")
        body = json.loads(json.dumps(body))
        try:
            if path.endswith("/state"):
                with moved_store.read() as tx:
                    out = connector.state(tx)
            else:
                put, remove = routes_oauth._checked(body)
                with moved_store.write() as tx:
                    connector.change(tx, put, remove, actor="device:web-1", revocation=body.get("revocation") is True)
                out = {"ok": True}
        except connector.AlreadyUsed:
            raise SlotError("used", code="oauth_used", http=409) from None
        return json.loads(json.dumps(out))


def test_state_round_trip_keeps_the_secret_sealed(moved_pg, tmp_path):
    store = auth.Store(tmp_path / "oauth.json", kit=HubKit())
    with store.edit():
        store.d["clients"]["c1"] = {"client_id": "c1", "client_secret": SECRET}
        store.d["codes"]["h1"] = _entry()
        store.save()
    assert store.d["clients"]["c1"]["client_secret"] == SECRET
    assert store.d["codes"]["h1"]["client_id"] == "c1"
    with moved_store.read() as tx:
        tx.cur.execute("SELECT metadata::text FROM devices.connector_client")
        assert SECRET not in tx.cur.fetchone()[0]
        tx.cur.execute("SELECT value_enc FROM ops.sealed_secret WHERE store = 'C29'")
        assert SECRET not in tx.cur.fetchone()[0]
    assert not (tmp_path / "oauth.xml").exists()


def test_a_code_is_used_once_and_a_second_use_changes_nothing(moved_pg):
    with moved_store.write() as tx:
        connector.change(tx, {"codes": {"h1": _entry()}}, {}, actor="t")
    with moved_store.write() as tx:
        connector.change(tx, {}, {"codes": ["h1"]}, actor="t")
    with pytest.raises(connector.AlreadyUsed):
        with moved_store.write() as tx:
            connector.change(tx, {"access": {"a2": _entry()}}, {"codes": ["h1"]}, actor="t")
    with moved_store.read() as tx:
        assert connector.state(tx)["access"] == {}


def test_a_code_another_request_took_is_an_invalid_grant(moved_pg, tmp_path):
    store = auth.Store(tmp_path / "oauth.json", kit=HubKit())
    with moved_store.write() as tx:
        connector.change(tx, {"codes": {"h1": _entry()}}, {}, actor="t")
    with pytest.raises(TokenError):
        with store.edit():
            store.d["codes"].pop("h1")
            with moved_store.write() as tx:
                connector.change(tx, {}, {"codes": ["h1"]}, actor="t")
            store.save()


def test_expired_entries_are_not_answered_and_are_removed(moved_pg):
    with moved_store.write() as tx:
        connector.change(tx, {"access": {"old": _entry(expires_at=time.time() - 5)}}, {}, actor="t")
    with moved_store.read() as tx:
        assert connector.state(tx)["access"] == {}
    with moved_store.write() as tx:
        connector.change(tx, {}, {}, actor="t")
        tx.cur.execute("SELECT count(*) FROM devices.connector_token")
        assert tx.cur.fetchone()[0] == 0


def test_a_hub_that_does_not_answer_is_not_an_empty_state(moved_pg, tmp_path):
    kit = HubKit()
    kit.down = True
    store = auth.Store(tmp_path / "oauth.json", kit=kit)
    with pytest.raises(SlotError) as refused:
        store.d
    assert refused.value.code == "hub_unreachable"


def test_an_unreachable_database_raises(moved_unreachable):
    with pytest.raises(Unreachable):
        with moved_store.read() as tx:
            connector.state(tx)


@pytest.mark.parametrize("kind", ["phone", None])
def test_the_routes_refuse_every_other_caller(monkeypatch, kind):
    monkeypatch.setattr(routes_oauth, "_device_kind", lambda device, scope: kind)

    def paired(handler):     # the request as the access check hands it on: a paired device
        async def run(request):
            request.state.device = "d1"
            return await handler(request)
        return run

    routes = [Route(s.path, paired(s.handler), methods=[s.method]) for s in routes_oauth.ROUTES]
    with TestClient(Starlette(routes=routes)) as client:
        for name in ("state", "change"):
            assert client.post(routes_oauth.PREFIX + name, json={}).status_code == 403


@pytest.mark.parametrize("mode", [dm.HOME, dm.LEGACY_SPLIT])
def test_file_modes_keep_the_file_and_never_ask_the_hub(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(mode))
    kit = HubKit()
    kit.down = True
    store = auth.Store(tmp_path / "oauth.json", kit=kit)
    with store.edit():
        store.d["codes"]["h1"] = _entry()
        store.save()
    assert (tmp_path / "oauth.xml").exists()
