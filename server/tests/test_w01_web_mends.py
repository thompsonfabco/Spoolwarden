"""Full-review mends of the web unit that need no database: a 503 (C6) or a 403 (B9) from the Hub on a connector
route."""
from __future__ import annotations

import pytest

pytest.importorskip("mcp")

from starlette.testclient import TestClient  # noqa: E402

from spoolwarden import config  # noqa: E402
from spoolwarden.inventory_client import InventoryClient  # noqa: E402
from spoolwarden.web import app as web_app, auth  # noqa: E402
from spoolwarden.web.slots import SlotError  # noqa: E402
from test_web_printers import HOME, ORIGIN, env, kit  # noqa: E402,F401  (fixtures)

WORDS = "The Hub cannot reach its database. Check the database, then try again."  # what the Hub's 503 says


class _NoDatabase:
    """The Hub is up, its database is not: every call for the connector's sign-ins is answered 503."""

    def post(self, path, body):
        raise SlotError(WORDS, code="ent_db_unavailable", http=503)


@pytest.mark.parametrize("path,request_args", [
    ("mcp", {"headers": {"Authorization": "Bearer t", "Accept": "application/json, text/event-stream"}, "json": {}}),
    ("token", {"data": {"grant_type": "refresh_token", "refresh_token": "r", "client_id": "c"}}),
    ("register", {"json": {"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}}),
])
def test_a_hub_503_reaches_the_connector_with_its_words(env, kit, monkeypatch, path, request_args):
    monkeypatch.setattr(auth.moved_store, "in_database", lambda code: code == "C29")
    store = auth.Store(web_app.oauth_file(), kit=_NoDatabase())
    app = web_app.build_app(config.load(), sm=InventoryClient("http://127.0.0.1:9"), store=store,
                            lockout=auth.Lockout(), kit_api=kit)
    with TestClient(app, base_url=ORIGIN, client=HOME, raise_server_exceptions=False) as client:
        response = client.post("/" + path, **request_args)
    assert response.status_code == 503, response.text
    assert response.json() == {"error": "ent_db_unavailable", "message": WORDS}


NO_RIGHT = "permission denied: devices.alerts required"    # what the Hub's 403 starts with


class _NoRight:
    """The web unit's role on the Hub lacks the right the connector's sign-ins need."""

    def post(self, path, body):
        raise SlotError(NO_RIGHT, code="forbidden", http=403)


@pytest.mark.parametrize("path,request_args", [
    ("mcp", {"headers": {"Authorization": "Bearer t", "Accept": "application/json, text/event-stream"}, "json": {}}),
    ("token", {"data": {"grant_type": "refresh_token", "refresh_token": "r", "client_id": "c"}}),
    ("register", {"json": {"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}}),
    ("revoke", {"data": {"token": "t", "client_id": "c"}}),
    ("authorize", {"data": {"client_id": "c", "response_type": "code", "code_challenge": "x" * 43,
                            "code_challenge_method": "S256"}}),
])
def test_a_hub_403_reaches_the_connector_with_its_words(env, kit, monkeypatch, path, request_args):
    monkeypatch.setattr(auth.moved_store, "in_database", lambda code: code == "C29")
    store = auth.Store(web_app.oauth_file(), kit=_NoRight())
    app = web_app.build_app(config.load(), sm=InventoryClient("http://127.0.0.1:9"), store=store,
                            lockout=auth.Lockout(), kit_api=kit)
    with TestClient(app, base_url=ORIGIN, client=HOME, raise_server_exceptions=False) as client:
        response = client.post("/" + path, **request_args)
    assert response.status_code == 403, response.text
    assert response.json() == {"error": "forbidden", "message": NO_RIGHT}


CURE = "Set the web unit's role back to device-web on the Hub: sudo spoolwarden enterprise devices"  # the Hub's cure


class _NoRightWithCure:
    """The same 403 as the Hub sends it, with the command that puts the role back."""

    def post(self, path, body):
        raise SlotError(f"{NO_RIGHT}. {CURE}", code="forbidden", http=403)


def test_the_connector_is_not_told_the_command_and_no_traceback_is_logged(env, kit, monkeypatch, caplog):
    monkeypatch.setattr(auth.moved_store, "in_database", lambda code: code == "C29")
    store = auth.Store(web_app.oauth_file(), kit=_NoRightWithCure())
    app = web_app.build_app(config.load(), sm=InventoryClient("http://127.0.0.1:9"), store=store,
                            lockout=auth.Lockout(), kit_api=kit)
    with TestClient(app, base_url=ORIGIN, client=HOME, raise_server_exceptions=False) as client:
        response = client.post("/authorize", data={"client_id": "c", "response_type": "code",
                                                    "code_challenge": "x" * 43, "code_challenge_method": "S256"})
    assert response.status_code == 403, response.text
    assert "sudo" not in response.text
    assert not [r for r in caplog.records if r.exc_info], caplog.text


DATABASE = "The database is an older copy than the one this installation last used."  # a 503's cause


class _DatabaseRefused:
    """The Hub's 503 for its database: the cause, and the command that goes with it."""

    def post(self, path, body):
        raise SlotError(f"{DATABASE} run `sudo spoolwarden datastore verify`", code="datastore_refused", http=503,
                        body={"message": DATABASE, "action": "run `sudo spoolwarden datastore verify`"})


@pytest.mark.parametrize("path,data", [
    ("token", {"grant_type": "refresh_token", "refresh_token": "r", "client_id": "c"}),
    ("authorize", {"client_id": "c", "response_type": "code", "code_challenge": "x" * 43,
                   "code_challenge_method": "S256"}),
])
def test_a_hub_503_keeps_its_cause_without_the_command(env, kit, monkeypatch, path, data):
    monkeypatch.setattr(auth.moved_store, "in_database", lambda code: code == "C29")
    store = auth.Store(web_app.oauth_file(), kit=_DatabaseRefused())
    app = web_app.build_app(config.load(), sm=InventoryClient("http://127.0.0.1:9"), store=store,
                            lockout=auth.Lockout(), kit_api=kit)
    with TestClient(app, base_url=ORIGIN, client=HOME, raise_server_exceptions=False) as client:
        response = client.post("/" + path, data=data)
    assert response.status_code == 503, response.text
    assert response.json() == {"error": "datastore_refused", "message": DATABASE}
