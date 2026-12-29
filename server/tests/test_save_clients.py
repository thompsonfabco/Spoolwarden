"""A save with an id at the Hub's own doors: the phone's and the station's routes and the page the Hub serves. What a save
does behind them is in test_save_replay.py; the station's side is in test_station_waiting.py."""
import json
from uuid import uuid4

import pytest
from starlette.testclient import TestClient
from test_save_replay import NO_ANSWER, NOT_THERE, UID, UID2, _break_events, _quiet, rig  # noqa: F401

from spoolwarden import config, inventory, modules, pairing, tags
from spoolwarden.api import create_app
from spoolwarden.inventory import mutations, save_records, save_replay, save_request

ITEM = {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000, "tare": 213,
        "density": 1.27, "count": 1, "sealed": False}  # one opened spool
ORIGIN = {"Origin": "https://127.0.0.1"}  # the Hub's own page
DOORS = ["phone", "page", "station"]  # who saves


class Door:
    """One kind of client at the Hub: it previews, makes a request with an id and sends it."""

    def __init__(self, kind, hub, rig):
        self.kind, self.hub, self.rig = kind, hub, rig  # who it is, the Hub's app and the inventory behind it
        self.head = ORIGIN if kind == "page" else self.paired()  # what signs its requests
        self.path = {"phone": "/api/intake/add", "page": "/intake/api/add", "station": "/api/station/save"}[kind]  # its Add

    def paired(self):
        code = pairing.issue("station", scope="station") if self.kind == "station" else pairing.issue()
        return {"Authorization": f"Bearer {pairing.redeem_code(code.code)}"}

    def post(self, body):
        return self.hub.post(self.path, headers=self.head, json=body)

    def preview(self, uid=UID):
        if self.kind == "station":
            return self.hub.get(f"/api/station/tag/{uid}?save_replay_v1=1", headers=self.head).json()
        return self.post({"items": [ITEM], "dry_run": True}).json()

    def plain(self, name="PLA+ Grey", uid=UID):
        item = {**ITEM, "name": name}
        if self.kind == "station":
            return {"uid": uid, "gross_g": 900, "filament": item}
        return {"items": [item], "dry_run": False, **({"tag": uid} if self.kind == "phone" else {})}

    def keyed(self, **change):
        seen = self.preview(change.get("uid", UID))
        assert seen["save_replay_v1"] is True, seen
        sender = {} if self.kind == "station" else {"save_sender": seen["save_sender"]}
        return {"save_replay_v1": {**self.plain(**change), "save_id": str(uuid4()), **sender}}

    def ids(self, reply):
        assert reply.status_code == 200, reply.text
        data = reply.json()
        return [data["spool_id"]] if self.kind == "station" else data["spool_ids"]


@pytest.fixture
def hub(rig, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mutations, "_record_lines", lambda items: None)
    monkeypatch.setattr(mutations, "_check_parents", lambda items: None)
    pairing.make_cert("fkhost", [], rig.root / "etc")
    config.save({"placement": {"box_count": 2}, "web": {"lan": ["127.0.0.0/8"]},
                 "modules": {n: True for n in modules.MODES["server"]}})
    return TestClient(create_app(sm=rig.client), base_url="https://127.0.0.1", client=("127.0.0.1", 50000))


@pytest.fixture(params=DOORS)
def door(request, hub, rig):  # noqa: F811
    return Door(request.param, hub, rig)


def test_the_same_save_sent_again_adds_nothing(door):
    body = door.keyed()
    first, again = door.post(body), door.post(body)
    assert door.ids(first) == door.ids(again) and len(door.rig.spools()) == 1
    assert len(door.rig.events()) == 1 and len(door.rig.history()) == 1
    assert len(door.rig.events("spool.weighed")) == 0


def test_half_an_emoji_in_a_text_is_left_out_and_the_spool_is_saved(door):
    """A text that was cut in the middle of an emoji: JSON can carry the half, no store can."""
    def send(body):
        return door.hub.post(door.path, headers={**door.head, "Content-Type": "application/json"}, content=json.dumps(body))
    body = door.keyed()
    save = body["save_replay_v1"]
    item = save["filament"] if door.kind == "station" else save["items"][0]
    item.update(note="good \ud83d", name="PLA+ \ude00Grey", vendor="SUNLU")
    if door.kind != "station":
        seen = send({"items": [item], "dry_run": True})
        assert seen.status_code == 200 and seen.json()["items"][0]["name"] == "PLA+ Grey", seen.text
    first, again = send(body), send(body)
    assert door.ids(first) == door.ids(again)
    spool, = door.rig.spools()
    assert spool["filament"]["name"] == "PLA+ Grey"
    assert len(door.rig.history()) == 1 and len(door.rig.events()) == 1


def test_the_same_spools_with_a_new_id_are_a_second_save(door):
    ids = door.ids(door.post(door.keyed())) + door.ids(door.post(door.keyed(uid=UID2)))
    assert len(set(ids)) == 2 == len(door.rig.spools())


def test_an_id_is_not_used_for_other_values(door):
    body = door.keyed()
    door.ids(door.post(body))
    before = door.rig.spools()
    body["save_replay_v1"] |= door.plain(name="Blue")
    refused = door.post(body)
    assert refused.status_code == 409 and refused.json()["save_state"] == "over", refused.text
    assert door.rig.spools() == before


def test_a_save_without_an_answer_is_kept_and_sent_again(door):
    body = door.keyed()

    def lost(method, path, sent):
        if method == "POST" and path == "spool/save":
            raise NO_ANSWER
    door.rig.client.after = lost
    refused = door.post(body)
    door.rig.client.after = _quiet
    assert refused.status_code == 503 and refused.json()["save_state"] == "open", refused.text
    made, = door.rig.spools()
    assert door.ids(door.post(body)) == [made["id"]] and len(door.rig.spools()) == 1


def test_an_inventory_that_is_down_leaves_the_save_open(door):
    body = door.keyed()
    door.rig.client.before = lambda *_: (_ for _ in ()).throw(NOT_THERE)
    refused = door.post(body)
    door.rig.client.before = _quiet
    assert refused.status_code == 503 and refused.json()["save_state"] == "open" and door.rig.spools() == []
    assert len(door.ids(door.post(body))) == 1


def test_a_save_whose_events_wait_is_a_success(door, monkeypatch):
    with monkeypatch.context() as broken:
        _break_events(broken)
        reply = door.post(door.keyed())
    assert len(door.ids(reply)) == 1
    if door.kind != "station":
        assert reply.json()["finishing"] is True


@pytest.mark.parametrize("kind", ["phone", "station"])         # the page's tag: test_save_tag_check.py
def test_a_tag_on_another_spool_saves_nothing_and_frees_the_id(hub, rig, kind):  # noqa: F811
    door = Door(kind, hub, rig)
    door.ids(door.post(door.keyed()))
    if door.kind == "station":
        waiting = {"save_replay_v1": {**door.plain(), "save_id": str(uuid4())}}       # the tag was linked after its tap
    else:
        waiting = door.keyed()
    refused = door.post(waiting)
    assert refused.status_code == 409 and refused.json()["save_state"] == "none" and len(door.rig.spools()) == 1


def test_wrong_values_save_nothing_and_free_the_id(door):
    body = door.keyed()
    items = [body["save_replay_v1"]["filament"]] if door.kind == "station" else body["save_replay_v1"]["items"]
    items[0]["net"] = -5
    refused = door.post(body)
    assert refused.status_code in (400, 422) and door.rig.spools() == []
    if door.kind != "page":                     # the page's own check of the fields comes before the save
        assert refused.json()["save_state"] == "none"


@pytest.mark.parametrize("change", [{"save_id": "seven"}, {"save_id": None}, {"dry_run": True}])
def test_a_save_that_is_not_whole_is_refused(door, change):
    body = door.keyed()
    body["save_replay_v1"] |= change
    assert door.post(body).status_code == 400
    assert door.post({**door.plain(), "save_id": str(uuid4())}).status_code == 400       # an id outside its envelope
    assert door.post({**door.keyed(), **door.plain()}).status_code == 400
    assert door.rig.spools() == []


@pytest.mark.parametrize("why", ["contributed", "demo", "older"])
def test_an_inventory_without_marks_gets_no_ids_and_a_plain_add_works(door, monkeypatch, why):
    body = door.keyed()
    if why == "contributed":
        monkeypatch.setattr(door.rig.client, "inventory_backend_key", "spoolman")
    elif why == "older":
        real = door.rig.client.get
        monkeypatch.setattr(door.rig.client, "get", lambda path: {"version": "1"} if path.startswith("info") else real(path))
    else:
        monkeypatch.setattr(save_replay.demo, "is_on", lambda: True)
        assert save_request.supported(door.rig.client) is False
        return
    assert door.preview()["save_replay_v1"] is False
    refused = door.post(body)
    assert refused.status_code == 409 and refused.json()["save_state"] == "over" and door.rig.spools() == []
    assert len(door.ids(door.post(door.plain()))) == 1 and save_records.keys() == []


def test_a_client_without_an_id_is_protected_against_a_stop_only(door):
    other = UID2 if door.kind != "page" else None
    first = door.ids(door.post(door.plain()))
    again = door.ids(door.post(door.plain(uid=other)))
    assert first != again and len(door.rig.spools()) == 2 == len(door.rig.events()) == len(door.rig.history())
    assert len(save_records.keys()) == 2


def test_a_client_without_an_id_is_not_told_to_send_it_again(door):
    def lost(method, path, sent):
        if method == "POST" and path == "spool/save":
            raise NO_ANSWER
    door.rig.client.before = lost
    refused = door.post(door.plain())
    door.rig.client.before = _quiet
    text = refused.text
    assert refused.status_code in (400, 502) and "save_state" not in refused.json()
    assert "Check the list" in text and "not add the spools twice" not in text


@pytest.mark.parametrize("kind", ["phone", "page"])
def test_a_save_from_another_pairing_is_not_taken_for_a_new_one(hub, rig, kind):  # noqa: F811
    door = Door(kind, hub, rig)
    body = door.keyed()
    door.ids(door.post(body))
    if kind == "phone":
        door.head = door.paired()               # the phone was paired again since
    else:
        body["save_replay_v1"]["save_sender"] = "0" * 16        # as after a sign-in as somebody else
    refused = door.post(body)
    assert refused.status_code == 409 and refused.json()["save_state"] == "over" and len(rig.spools()) == 1
    assert "another pairing" in refused.text


def test_a_phone_cannot_use_a_stations_door_for_an_id(hub, rig):  # noqa: F811
    station, phone = Door("station", hub, rig), Door("phone", hub, rig)
    body = station.keyed()
    station.head = phone.head
    assert station.preview()["save_replay_v1"] is False
    assert station.post(body).status_code == 409 and rig.spools() == []


def test_the_web_unit_with_a_sign_in_offers_no_ids(hub, rig, monkeypatch):  # noqa: F811
    from spoolwarden.web.intake import IntakeApp
    from spoolwarden.web.mcp_tools import Tools
    from starlette.applications import Starlette
    unit = IntakeApp(Tools(rig.client), public_url="https://filament.example.test", lan_cidrs=["127.0.0.0/8"], kit_api=object())
    page = TestClient(Starlette(routes=unit.routes()), base_url="https://filament.example.test", client=("127.0.0.1", 50000))
    head = {"Origin": "https://filament.example.test"}
    seen = page.post("/intake/api/add", headers=head, json={"items": [ITEM], "dry_run": True})
    assert seen.status_code == 200 and seen.json()["save_replay_v1"] is False
    keyed = page.post("/intake/api/add", headers=head, json={"save_replay_v1": {"items": [ITEM], "save_id": str(uuid4())}})
    assert keyed.status_code == 409 and rig.spools() == []
    plain = page.post("/intake/api/add", headers=head, json={"items": [ITEM], "dry_run": False})
    assert plain.status_code == 200 and len(rig.spools()) == 1 and save_records.keys() == []


def test_a_station_save_is_never_taken_for_a_weighing(hub, rig):  # noqa: F811
    door = Door("station", hub, rig)
    body = door.keyed()
    door.ids(door.post(body))
    for extra in ({"spool_id": rig.spools()[0]["id"]}, {"return": True}):
        refused = door.post({"save_replay_v1": {**body["save_replay_v1"], "save_id": str(uuid4()), **extra}})
        assert refused.status_code == 400
    assert door.preview()["known"] is True and len(rig.spools()) == 1


def test_a_spool_without_its_tag_is_linked_by_the_stations_next_press(hub, rig, monkeypatch):  # noqa: F811
    door = Door("station", hub, rig)
    body = door.keyed()
    with monkeypatch.context() as broken:
        broken.setattr(inventory, "link_tag", lambda *a, **kw: (_ for _ in ()).throw(inventory.TagConflict(None, "the tag is taken")))
        refused = door.post(body)
    assert refused.status_code == 502 and refused.json()["error"] == "tag_not_linked" and refused.json()["save_state"] == "over"
    sid = refused.json()["spool_id"]
    linked = door.post({"uid": UID, "gross_g": 900, "spool_id": sid})
    assert door.ids(linked) == [sid] and tags.stored(rig.spools()[0]) == tags.normalize_uid(UID)
