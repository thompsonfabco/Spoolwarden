"""Previous peer modules on the current Hub test harness."""
import importlib.util
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from spoolwarden import api, events, pairing
from spoolwarden.web import event_outbox
from test_alerts_api import env, sm, web, _one


def previous(package, name):
    path = Path(__file__).with_name("peer081_" + name + ".py")
    spec = importlib.util.spec_from_file_location("spoolwarden." + package + ".peer081_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("older", ["sender", "receiver"])
def test_adjacent_handover(older, env, sm, monkeypatch):
    peer = event_outbox
    if older == "sender":
        peer = previous("web", "event_outbox")
    else:
        monkeypatch.setattr(api, "routes_alerts", previous("api", "routes_alerts"))
    pairing.make_cert("fkhost", [], env / "etc")
    hub = TestClient(api.create_app(sm=sm))
    headers = web()
    replies = []

    class Transport:
        def post(self, path, body):
            assert path == "/api/events/web" and all("n" not in row for row in body["events"])
            response = hub.post(path, json=body, headers=headers)
            assert response.status_code == 200
            replies.append(response.json())
            return replies[-1]

    box = peer.Outbox(env / "pending.xml")
    actor = {"type": "device", "id": "p", "name": "Synthetic"}
    for count in (1, 2):
        for _ in range(count):
            box.add(**_one(1, actor=actor))
        assert peer.Sender(box, Transport()).flush() and not len(box)
        assert replies[-1] == {"ok": True, "ids": [1] * count}
        assert events.last_id() == 1 and events.get(1)["actor"] == actor
    assert len(replies) == 2
