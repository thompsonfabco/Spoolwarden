"""T04-8b review findings on the connector's sign-ins (C29): a lost Hub answer, revocations and a Hub that is away."""
from __future__ import annotations

import time

import pytest

pytest.importorskip("mcp")

from mcp.server.auth.provider import TokenError  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from spoolwarden import moved_store  # noqa: E402
from spoolwarden.enterprise.store.repos import connector  # noqa: E402
from spoolwarden.web import app as web_app, auth  # noqa: E402
from spoolwarden.web.slots import SlotError  # noqa: E402
from test_w01_t04_8b_1 import HubKit, _entry, _own_dirs, moved_pg  # noqa: E402,F401  (fixtures)


class LostAnswer(HubKit):
    """The Hub takes (`taken`) or never gets a change, and no answer comes back."""

    def __init__(self, taken: bool):
        super().__init__()
        self.taken = taken  # whether the change arrives

    def post(self, path, body):
        if not path.endswith("/change"):
            return super().post(path, body)
        if self.taken:
            super().post(path, body)
        raise SlotError("not reachable", code="unreachable")


def _rotate(store) -> None:
    with store.edit():
        store.d["refresh"].pop("old")
        store.d["used"]["old"] = _entry()
        store.d["refresh"]["new"] = _entry()
        store.save()


@pytest.mark.parametrize("taken", [True, False])
def test_a_rotation_whose_answer_is_lost(moved_pg, tmp_path, taken):
    with moved_store.write() as tx:
        connector.change(tx, {"refresh": {"old": _entry()}}, {}, actor="t")
    store = auth.Store(tmp_path / "oauth.json", kit=LostAnswer(taken))
    if taken:
        _rotate(store)
    else:
        with pytest.raises(SlotError):
            _rotate(store)
    with moved_store.read() as tx:
        assert set(connector.state(tx)["refresh"]) == ({"new"} if taken else {"old"})


@pytest.mark.parametrize("kind", ["codes", "refresh"])
def test_a_code_that_expires_before_the_save_is_still_sent(moved_pg, tmp_path, monkeypatch, kind):
    with moved_store.write() as tx:
        connector.change(tx, {kind: {"h1": _entry()}}, {}, actor="t")
    store = auth.Store(tmp_path / "oauth.json", kit=HubKit())
    with pytest.raises(TokenError):
        with store.edit():
            store.d[kind].pop("h1")
            with moved_store.write() as tx:      # another request takes it
                connector.change(tx, {}, {kind: ["h1"]}, actor="t")
            later = time.time() + 3600      # a web clock ahead of the entry's end
            monkeypatch.setattr(auth.time, "time", lambda: later)
            store.save()


def test_a_revocation_ignores_a_token_that_is_gone(moved_pg, tmp_path):
    with moved_store.write() as tx:
        connector.change(tx, {"refresh": {"r1": _entry(), "r2": _entry()}}, {}, actor="t")
    store = auth.Store(tmp_path / "oauth.json", kit=HubKit())
    with store.edit():
        store.d["refresh"].clear()
        with moved_store.write() as tx:
            connector.change(tx, {}, {"refresh": ["r1"]}, actor="t")
        store.save(revocation=True)
    with moved_store.read() as tx:
        assert connector.state(tx)["refresh"] == {}


@pytest.mark.parametrize("path", ["/token", "/register", "/mcp"])
def test_a_hub_that_is_away_is_answered_503(moved_pg, tmp_path, path):
    kit = HubKit()
    kit.down = True
    store = auth.Store(tmp_path / "oauth.json", kit=kit)

    async def provider(scope, receive, send):
        store.d

    client = TestClient(web_app._oauth_guard(provider, store))     # no lifespan: `provider` answers requests only
    response = client.post(path)
    assert response.status_code == 503 and response.json()["error"] == "hub_unreachable"
