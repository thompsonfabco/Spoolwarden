"""RTA-X0255: GET /api/spools/<id> notices that the inventory generation changed while the spool was read."""
import asyncio
import json
from types import SimpleNamespace

from spoolwarden import config, inventory_identity, inventory_port, labels
from spoolwarden.api import routes_spools


def _call(monkeypatch, *, change: bool):
    state = {"url": "A"}   # the inventory address the settings name right now
    monkeypatch.setattr(config, "load", lambda: {"spoolman_url": state["url"]})
    monkeypatch.setattr(inventory_identity, "authority_id", lambda cfg: "gen-" + cfg["spoolman_url"])
    monkeypatch.setattr(routes_spools.inventory, "spool_view", lambda s: {"location": None})
    monkeypatch.setattr(labels, "reference", lambda *a: "ref")

    def get_spool(_id):
        if change:
            state["url"] = "B"
        return {"id": 1}
    monkeypatch.setattr(inventory_port, "inventory_provider", lambda sm: SimpleNamespace(get_spool=get_spool))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(sm=None))), path_params={"id": "1"})
    resp = asyncio.run(routes_spools.spool_get(request))
    return resp.status_code, json.loads(resp.body)


def test_x0255_a_generation_change_during_the_read_is_a_409(monkeypatch):
    status, body = _call(monkeypatch, change=True)
    assert status == 409 and body["error"] == "changed_since", body


def test_x0255_an_unchanged_generation_answers(monkeypatch):
    status, body = _call(monkeypatch, change=False)
    assert status == 200 and body["spool"] == {"id": 1}
