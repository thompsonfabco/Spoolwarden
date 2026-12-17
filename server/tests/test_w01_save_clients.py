"""A save survives a lost reply, while a new intake gets a new identity."""
import json
from uuid import UUID, uuid4

import pytest

from test_station_flow_panel import fk_paths, panel, recognised_and_weighed, rig  # noqa: F401
from test_web_app import ORIGIN, READ, _client, app, env, fake, lockout, readers, sm, store  # noqa: F401

from spoolwarden.inventory import save_replay
from spoolwarden.station import server_api
from spoolwarden.web.mcp_tools import Tools


def test_station_reuses_save_id_only_for_the_same_intake(rig, monkeypatch):
    sent = []

    def lose_reply(body):
        sent.append(dict(body))
        return 0, {}

    lookup = rig.api.tag_lookup
    monkeypatch.setattr(rig.api, "tag_lookup", lambda uid: (200, {**lookup(uid)[1], "save_replay_v1": True}))
    monkeypatch.setattr(rig.api, "save", lose_reply)
    recognised_and_weighed(rig)
    panel.on_line(b"L H")
    assert rig.step() == "ready"
    panel.on_line(b"L H")
    panel.on_line(b"P D")
    assert rig.step() == "idle"
    recognised_and_weighed(rig)
    panel.on_line(b"L H")
    first, retry, another = sent
    assert first == retry
    assert UUID(first["save_id"]) != UUID(another["save_id"])
    assert {k: v for k, v in first.items() if k != "save_id"} == {
        k: v for k, v in another.items() if k != "save_id"
    }


def test_web_passes_the_save_identity_only_on_commit(app, monkeypatch):
    calls = []

    def record(self, items, dry, link, **kwargs):
        calls.append((dry, kwargs.get("save_id")))
        return {"dry": dry, "exit_code": 0, "spool_ids": [], "output": ""}

    monkeypatch.setattr(Tools, "add_spools", record)
    monkeypatch.setattr(save_replay, "supported", lambda sm: True)
    save_id = str(uuid4())
    with _client(app) as client:
        denied = client.post("/intake/api/add", headers={"Origin": ORIGIN}, json={
            "save_replay_v1": {"items": READ["items"], "save_id": save_id, "dry_run": False},
        })
        assert denied.status_code == 409 and "spool_ids" not in denied.json()
        for dry in (True, False, False):
            body = {"items": READ["items"], "dry_run": dry}
            if not dry:
                body = {"save_replay_v1": {**body, "save_id": save_id}}
            response = client.post("/intake/api/add", headers={"Origin": ORIGIN}, json=body)
            assert response.status_code == 200, response.text
            if dry:
                assert response.json()["save_replay_v1"] is True
                cookie = response.headers["set-cookie"].lower()
                assert all(k in cookie for k in ("secure", "httponly", "samesite=strict", "path=/intake"))
        monkeypatch.setattr(save_replay, "supported", lambda sm: False)
        refused = client.post("/intake/api/add", headers={"Origin": ORIGIN}, json=body)
        assert refused.status_code == 503 and refused.json()["code"] == "save_unavailable"
    assert calls == [(True, None), (False, save_id), (False, save_id)]


def test_external_web_inventory_does_not_advertise_replay(app):
    with _client(app) as client:
        response = client.post("/intake/api/add", headers={"Origin": ORIGIN},
                               json={"items": READ["items"], "dry_run": True})
        assert response.status_code == 200
        assert response.json()["save_replay_v1"] is False


def test_station_reopens_only_its_own_unconfirmed_request(tmp_path, monkeypatch):
    fk_paths(monkeypatch, tmp_path)
    uid = "04:bb:bb:aa"
    body = {"save_id": str(uuid4()), "uid": uid, "gross_g": 1042.5, "filament": READ["items"][0]}

    def client(token):
        link = server_api.Link("hub", 443, token, "1" * 64, ["127.0.0.1"])
        return server_api.ServerApi.from_link(link)

    first = client("original")
    requests = []
    monkeypatch.setattr(first, "_call", lambda *a: (requests.append(json.loads(a[2])) or 0, {"error": "timeout"}))
    assert first.save(body)[0] == 0
    assert requests == [{"save_replay_v1": body}]
    again = client("original")
    assert again.pending_save("4:bb:bb:aa") == body
    assert again.pending_save("4:bb:bb:ab") is None
    assert client("replacement").pending_save(uid) is None
    monkeypatch.setattr(again, "_call", lambda *a: (200, {"spool_id": 7}))
    assert again.save({**body, "gross_g": 1000})[0] == 409
    assert again.save(body)[0] == 200
    assert again.pending_save(uid) is None


@pytest.mark.parametrize(("status", "error", "terminal"), [
    (409, "tag_in_use", True),
    (409, "tag_mismatch", True),
    (409, "save_conflict", True),
    (422, "invalid", True),
    (0, "timeout", False),
    (503, "save_unavailable", False),
    (422, "unknown", False),
    (503, "history_unavailable", False),
    (409, "tag_save_pending", False),
])
def test_station_discards_only_terminal_refusals(tmp_path, monkeypatch, status, error, terminal):
    fk_paths(monkeypatch, tmp_path)
    link = server_api.Link("hub", 443, "original", "1" * 64, ["127.0.0.1"])
    station = server_api.ServerApi.from_link(link)
    body = {"save_id": str(uuid4()), "uid": "04:bb:bb:aa", "gross_g": 1042.5, "filament": READ["items"][0]}
    monkeypatch.setattr(station, "_call", lambda *a: (status, {"error": error}))
    assert station.save(body) == (status, {"error": error})
    restarted = server_api.ServerApi.from_link(link)
    assert restarted.pending_save(body["uid"]) == (None if terminal else body)


def test_late_refusal_cannot_clear_another_flow(tmp_path, monkeypatch, rig):
    from spoolwarden.station import state

    fk_paths(monkeypatch, tmp_path)
    link = server_api.Link("hub", 443, "original", "1" * 64, ["127.0.0.1"])
    station = server_api.ServerApi.from_link(link)
    body = {"save_id": str(uuid4()), "uid": "04:bb:bb:aa", "gross_g": 1042.5, "filament": READ["items"][0]}

    def late_refusal(*args):
        with state.lock:
            state.flow["seq"] += 1
        return 409, {"error": "tag_in_use"}

    monkeypatch.setattr(station, "_call", late_refusal)
    assert station.save(body)[0] == 409
    assert station.pending_save(body["uid"]) == body


def test_panel_releases_refused_request_but_keeps_uncertain_request(rig, monkeypatch):
    from spoolwarden.station import state

    lookup = rig.api.tag_lookup
    monkeypatch.setattr(rig.api, "tag_lookup", lambda uid: (200, {**lookup(uid)[1], "save_replay_v1": True}))
    monkeypatch.setattr(rig.api, "save", lambda body: (503, {"error": "save_unavailable"}))
    recognised_and_weighed(rig)
    panel.on_line(b"L H")
    assert state.flow["pending_save"]["save_id"]
    monkeypatch.setattr(rig.api, "save", lambda body: (409, {"error": "save_conflict"}))
    panel.on_line(b"L H")
    assert state.flow["pending_save"] is None
