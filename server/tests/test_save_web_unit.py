"""The separate web page service has the Hub add and open spools: its page and its connector in front of a real Hub, what it
says when the Hub does not answer, and who else may not use the two routes."""
import asyncio
import json
import socket
from uuid import uuid4

import pytest

pytest.importorskip("mcp")

from fakes import readers_fake  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from test_save_replay import UID, UID2, rig  # noqa: E402,F401

from spoolwarden import api, config, datastore_mode, inventory, modules, pairing, save_identity, tags, tagsources, web_access  # noqa: E402
from spoolwarden.api import middleware  # noqa: E402
from spoolwarden.inventory import mutations, save_records  # noqa: E402
from spoolwarden.web import event_outbox, mcp_tools, slots  # noqa: E402
from spoolwarden.web.app import as_phone  # noqa: E402
from spoolwarden.web.intake import IntakeApp  # noqa: E402

ITEM = {"vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "color_hex": "8A8C8E", "net": 1000, "tare": 213,
        "density": 1.27, "count": 1, "sealed": False}  # one opened spool
PUBLIC = "https://filament.example.test"  # the page's own address


class ReadOnly:
    """The inventory as the web unit has it in these tests: it reads, and any write fails the test."""

    def __init__(self, client):
        self._client = client  # the real one

    def __getattr__(self, name):
        if name in ("post", "patch", "put", "delete", "use"):
            raise AssertionError(f"the web unit writes the inventory itself: {name}")
        return getattr(self._client, name)


class Unit:
    """The web unit in front of a Hub at `url`: its page and its connector."""

    def __init__(self, rig, url):
        self.kit = slots.KitApi(url, token_file=rig.root / "kit_token", device=slots.DEVICE_NAME, role=web_access.WEB_ROLE)
        self.tools = mcp_tools.Tools(ReadOnly(rig.client), kit_api=self.kit, kit_writes=True, hub_saves=True)  # both use it
        page = IntakeApp(self.tools, public_url=PUBLIC, lan_cidrs=["127.0.0.0/8"], kit_api=self.kit)
        routes = page.routes()
        for route in routes:
            if route.path.startswith("/intake/api/") and "POST" in route.methods:       # as web.app.build_app mounts them
                route.app = type(route)(route.path, as_phone(route.endpoint), methods=["POST"]).app
        self.client = TestClient(Starlette(routes=routes), base_url=PUBLIC, client=("127.0.0.1", 50000))  # a visitor
        self.connector = {}  # its tools by name
        mcp_tools.register(self, self.tools)

    def tool(self, **_kw):
        return lambda fn: self.connector.setdefault(fn.__name__, fn)

    def call(self, name, **kw):
        return json.loads(asyncio.run(self.connector[name](**kw)))

    def post(self, path, body):
        return self.client.post(f"/intake/api/{path}", headers={"Origin": PUBLIC}, json=body)

    def keyed(self, link=None):
        seen = self.post("add", {"items": [ITEM], "dry_run": True, "link_tag": link}).json()
        assert seen["save_replay_v1"] is True, seen
        return {"save_replay_v1": {"items": [ITEM], "dry_run": False, "link_tag": link, "save_id": str(uuid4()),
                                   "save_sender": seen["save_sender"]}}


@pytest.fixture
def hub(rig, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mutations, "_record_lines", lambda items: None)
    monkeypatch.setattr(mutations, "_check_parents", lambda items: None)
    pairing.make_cert("fkhost", [], rig.root / "etc")
    config.save({"placement": {"box_count": 2}, "web": {"lan": ["127.0.0.0/8"], "public_url": PUBLIC},
                 "modules": {**{n: True for n in modules.MODES["server"]}, "web": True}})
    return api.create_app(sm=rig.client)


@pytest.fixture
def unit(hub, rig):  # noqa: F811
    with readers_fake.Served(hub) as url:
        yield Unit(rig, url)


def on_reader(monkeypatch, uid):
    """The tag that the Hub's readers have now, or none."""
    reply = {"status": "ok", "nfc_id": uid, "read_at_unix": 1000, "age_seconds": 3} if uid else {"status": "none"}
    monkeypatch.setattr(tagsources, "_read_all", lambda cfg: [("reader", reply)])


def sealed(rig):  # noqa: F811
    return inventory.add_spools(rig.client, [{**ITEM, "sealed": True}], {}, dry=False).spool_ids[0]


def test_the_page_adds_through_the_hub_once(unit, rig, monkeypatch):  # noqa: F811
    on_reader(monkeypatch, UID)
    body = unit.keyed(link=UID)
    first, again = unit.post("add", body), unit.post("add", body)
    assert first.status_code == again.status_code == 200, first.text
    assert first.json()["spool_ids"] == again.json()["spool_ids"]
    spool, = rig.spools()
    assert tags.stored(spool) == tags.normalize_uid(UID)
    event, = rig.events()
    assert (event["actor"]["id"], event["actor"]["name"]) == (event_outbox.ACTOR_PHONE["id"], event_outbox.ACTOR_PHONE["name"])
    assert len(rig.history()) == len(rig.events("spool.opened")) == 1 and "by_hub" not in first.json()


def test_the_page_opens_a_spool_through_the_hub(unit, rig, monkeypatch):  # noqa: F811
    on_reader(monkeypatch, UID)
    sid = sealed(rig)
    seen = unit.post("open", {"spool": sid, "dry_run": True})
    assert seen.status_code == 200 and seen.json()["dry"] and not tags.stored(rig.spools()[0])
    done = unit.post("open", {"spool": sid, "dry_run": False, "nfc_id": seen.json()["nfc_id"], "read_at": seen.json()["read_at"]})
    assert done.status_code == 200, done.text
    assert tags.stored(rig.spools()[0]) == tags.normalize_uid(UID)
    event, = rig.events("spool.opened")
    assert event["actor"]["id"] == event_outbox.ACTOR_PHONE["id"]
    on_reader(monkeypatch, UID2)
    other = unit.post("open", {"spool": sid, "dry_run": False, "nfc_id": UID, "read_at": 1000})
    assert other.status_code == 409 and other.json()["code"] == "tap_changed"
    assert unit.post("open", {"spool": 999, "dry_run": True}).status_code == 404


def test_a_duplicated_product_is_checked_by_the_hub(unit, rig):  # noqa: F811
    record = unit.client.get(f"/intake/api/spools/{sealed(rig)}").json()
    same = {**ITEM, "duplicate_product": {"id": record["spool"]["filament"]["id"], "authority": record["inventory_authority"]}}
    assert unit.post("add", {"items": [same], "dry_run": False}).status_code == 200 and len(rig.spools()) == 2
    same["duplicate_product"]["authority"] = "b" * 64
    assert unit.post("add", {"items": [same], "dry_run": False}).status_code == 400 and len(rig.spools()) == 2


def test_the_connector_adds_and_opens_through_the_hub(unit, rig, monkeypatch):  # noqa: F811
    on_reader(monkeypatch, UID)
    item = mcp_tools.SpoolItem(**{**ITEM, "sealed": True})
    seen = unit.call("add_spools", items=[item], dry_run=True)
    assert seen["dry"] and "dry_run=false" in seen["output"] and rig.spools() == []
    sid, = unit.call("add_spools", items=[item], dry_run=False)["spool_ids"]
    assert "dry_run=false" in unit.call("open_spool", spool=sid)["output"]
    unit.call("open_spool", spool=sid, dry_run=False)
    assert tags.stored(rig.spools()[0]) == tags.normalize_uid(UID)
    assert [e["actor"]["type"] for kind in ("spool.added", "spool.opened") for e in rig.events(kind)] == ["connector"] * 2


@pytest.mark.parametrize("why", ["another tag", "no tag", "reserved"])
def test_a_tag_that_may_not_be_used_is_refused_by_the_hub(unit, rig, monkeypatch, why):  # noqa: F811
    on_reader(monkeypatch, UID)
    sid, body = sealed(rig), unit.keyed(link=UID)
    if why == "reserved":
        monkeypatch.setattr(save_records, "holder", lambda sm, uid: "another save")
    else:
        on_reader(monkeypatch, UID2 if why == "another tag" else None)
    before = rig.spools()
    refused = unit.post("add", body)
    assert refused.status_code == 409 and refused.json()["save_state"] == "none", refused.text
    if why == "reserved":
        assert unit.post("open", {"spool": sid, "dry_run": False}).status_code == 409
    assert rig.spools() == before


# ---------------------------------------------------------------- a Hub that does not answer, or is older

def _elsewhere(unit, url):
    unit.kit.base = url


@pytest.mark.parametrize("hub_is", ["down", "late", "older", "older still"])
def test_the_page_keeps_the_save_and_never_writes_itself(unit, rig, monkeypatch, hub_is):  # noqa: F811
    on_reader(monkeypatch, UID)
    sid, body, here = sealed(rig), unit.keyed(), unit.kit.base
    before = rig.spools()
    with socket.create_server(("127.0.0.1", 0)) as silent, readers_fake.Served(Starlette()) as old:
        with monkeypatch.context() as patch:
            if hub_is == "down":
                with socket.create_server(("127.0.0.1", 0)) as gone:
                    port = gone.getsockname()[1]
                _elsewhere(unit, f"http://127.0.0.1:{port}")
            elif hub_is == "late":
                ask = slots._http_json
                patch.setattr(slots, "_http_json", lambda req, timeout, context=None: ask(req, 0.5, context))
                _elsewhere(unit, f"http://127.0.0.1:{silent.getsockname()[1]}")
            elif hub_is == "older":
                patch.setattr(middleware, "_web_save_may", lambda request, device: False)
            else:
                _elsewhere(unit, old)
            refused = unit.post("add", body)
            opened = unit.post("open", {"spool": sid, "dry_run": False})
            seen = unit.post("add", {"items": [ITEM], "dry_run": True})
    code = "hub_unreachable" if hub_is in ("down", "late") else "hub_too_old"
    assert refused.status_code == 503 and refused.json()["save_state"] == "open" and refused.json()["code"] == code
    assert opened.status_code == seen.status_code == 503 and opened.json()["code"] == seen.json()["code"] == code
    assert ("Update the Hub" if code == "hub_too_old" else "does not answer") in refused.json()["message"]
    assert rig.spools() == before
    _elsewhere(unit, here)
    assert len(unit.post("add", body).json()["spool_ids"]) == 1 and len(rig.spools()) == 2


def test_an_answer_that_was_lost_is_given_again(unit, rig, monkeypatch):  # noqa: F811
    body, ask = unit.keyed(), slots._http_json

    def lost(*args, **kw):
        ask(*args, **kw)
        raise TimeoutError("timed out")
    with monkeypatch.context() as patch:
        patch.setattr(slots, "_http_json", lost)
        assert unit.post("add", body).json()["save_state"] == "open"
    assert len(rig.spools()) == 1
    assert unit.post("add", body).json()["spool_ids"] == [rig.spools()[0]["id"]] and len(rig.events()) == 1


def test_with_a_sign_in_the_unit_writes_as_before_and_the_hub_takes_nothing_from_it(hub, rig, monkeypatch):  # noqa: F811
    monkeypatch.setattr("spoolwarden.enterprise.auth_enabled", lambda *a, **kw: True)
    tools = mcp_tools.Tools(rig.client, kit_api=object(), kit_writes=True, hub_saves=True)
    assert tools.asks_hub() is False and not mcp_tools.Tools(rig.client, kit_writes=True).asks_hub()


def _asked(device, path):
    """The gate's answer to a request of `device` from this computer."""
    return middleware._web_save_may(Request({"type": "http", "method": "POST", "path": path, "headers": [], "client": ("127.0.0.1", 50000)}), device)


@pytest.mark.parametrize("path", [path for _, path in api.WEB_SAVE_ROUTES])
def test_the_gate_is_closed_by_a_sign_in_alone_and_by_another_mode_alone(hub, rig, monkeypatch, path):  # noqa: F811
    device, _scope = pairing.authorize(_web_token(rig))
    assert _asked(device, path) is True
    with monkeypatch.context() as patch:
        patch.setattr("spoolwarden.enterprise.auth_enabled", lambda *a, **kw: True)
        assert datastore_mode.read_mode().mode == datastore_mode.HOME and _asked(device, path) is False
    monkeypatch.setattr("spoolwarden.enterprise.auth_enabled", lambda *a, **kw: False)
    assert _asked(device, path) is True
    monkeypatch.setattr(datastore_mode, "read_mode", lambda: datastore_mode.Record(mode=datastore_mode.LEGACY_SPLIT))
    assert _asked(device, path) is False            # in the other modes the Hub may not even read its devices


@pytest.mark.skipif(datastore_mode.windows(), reason="on Windows the database mode always reads as HOME: no split stores there")
@pytest.mark.parametrize("path", [path for _, path in api.WEB_SAVE_ROUTES])
def test_a_hub_with_split_stores_and_no_sign_in_refuses_the_two_routes(hub, rig, monkeypatch, path):  # noqa: F811
    """As after the user sign-in was switched off again: the database settings stay, and so does the mode."""
    token = _web_token(rig)
    datastore_mode.record_path().write_bytes(datastore_mode.render(datastore_mode.Record(mode=datastore_mode.LEGACY_SPLIT)))
    datastore_mode.forget_cache()
    monkeypatch.setattr(datastore_mode, "enterprise_auth_forced", lambda: False)
    refused = _save(_door(hub), path, token)
    assert refused.status_code == 403 and REFUSED in refused.json()["message"] and rig.spools() == []


# ---------------------------------------------------------------- who may use the two routes

REFUSED = "the web unit's token is for the web unit's routes only"  # the gate's words


def _door(hub, address="127.0.0.1"):
    return TestClient(hub, base_url="https://127.0.0.1", client=(address, 50000), raise_server_exceptions=False)


def _web_token(rig):  # noqa: F811
    return slots.pair_token(rig.root / "kit_token", web_access.WEB_ROLE, slots.DEVICE_NAME)


def _head(token):
    return {"Authorization": f"Bearer {token}"}


def _save(door, path, token, **more):
    body = {"items": [ITEM], "dry_run": False, "by": "page"} if path.endswith("add") else {"spool": 1, "dry_run": False, "by": "page"}
    return door.post(path, headers={**(_head(token) if token else {}), **more}, json=body)


@pytest.mark.parametrize("path", [path for _, path in api.WEB_SAVE_ROUTES])
def test_nobody_but_the_web_unit_of_this_computer_may_use_the_two_routes(hub, rig, path):  # noqa: F811
    web, here = _web_token(rig), _door(hub)
    phone = pairing.redeem_code(pairing.issue().code)
    station = pairing.redeem_code(pairing.issue("station", scope="station").code)
    own_page = slots.pair_token(rig.root / "page_token", web_access.WEB_ROLE, slots.INTAKE_DEVICE)
    viewer = slots.pair_token(rig.root / "viewer_token", pairing.VIEWER_ROLE, "a screen")
    assert _save(here, path, None).status_code == _save(here, path, "wrong").status_code == 401
    for token in (phone, station, own_page, viewer):
        assert _save(here, path, token).status_code == 403
    assert _save(_door(hub, "192.0.2.7"), path, web).status_code == 403
    assert _save(here, path, web, **{"X-Spoolwarden-Reader": "r1"}).status_code == 403
    assert rig.spools() == []
    assert _save(here, path, web).status_code != 403            # the web unit itself
    config.save({**config.load_raw(), "modules": {**config.load_raw()["modules"], "web": False}})
    assert _save(here, path, web).status_code == 403            # switched off
    config.save({**config.load_raw(), "modules": {**config.load_raw()["modules"], "web": True}})
    for device in pairing.devices():
        pairing.revoke(device["id"])
    count = len(rig.spools())
    assert _save(here, path, web).status_code == 401 and len(rig.spools()) == count


@pytest.mark.parametrize("name,value", [("X-Forwarded-For", "127.0.0.1"), ("Forwarded", "for=127.0.0.1"), ("X-Real-IP", "127.0.0.1"),
                                        ("x-forwarded-for", "")])
@pytest.mark.parametrize("path", [path for _, path in api.WEB_SAVE_ROUTES])
def test_a_request_that_a_program_passed_on_is_refused(hub, rig, path, name, value):  # noqa: F811
    web, here = _web_token(rig), _door(hub)
    refused = _save(here, path, web, **{name: value})
    assert refused.status_code == 403 and REFUSED in refused.json()["message"] and rig.spools() == []
    assert _save(here, path, web).status_code != 403            # the same without the header


def test_the_web_units_key_opens_no_other_route_than_before(hub, rig):  # noqa: F811
    door, head = _door(hub), _head(_web_token(rig))
    known = {*api.WEB_ROUTES, *api.WEB_SAVE_ROUTES}
    refused, rows = 0, {(method, route.path) for route in hub.routes if getattr(route, "methods", None)
                        for method in route.methods - {"HEAD"} if route.path.startswith("/api/")}
    assert set(api.WEB_SAVE_ROUTES) <= rows and len(api.WEB_SAVE_ROUTES) == 2
    for method, path in sorted(rows):
        example = path
        for part in ("{id:int}", "{id}", "{entry_id}", "{spool_id}", "{n:int}"):
            example = example.replace(part, "1")
        example = "/".join("x" if p.startswith("{") else p for p in example.split("/"))
        if (method, path) in known or middleware._web_may(method, example) or middleware._web_may(method, path):
            continue
        answer = door.request(method, example, headers=head, json={} if method != "GET" else None)
        anybody = door.request(method, example, json={} if method != "GET" else None)
        if anybody.status_code != 401 or anybody.text == answer.text:
            continue                                            # open to everybody: the key adds nothing
        assert answer.status_code == 403 and REFUSED in answer.json()["message"], (method, path, answer.text)
        refused += 1
    assert refused > 60
    assert rig.spools() == []


@pytest.mark.parametrize("path,body", [("/api/web/add", {"items": [ITEM], "settings": {}}), ("/api/web/open", {"spool": 1, "delete": True}),
                                       ("/api/web/add", {"items": [ITEM], "by": "admin"}), ("/api/web/open", {"spool": 1})])
def test_the_two_requests_say_nothing_else(hub, rig, path, body):  # noqa: F811
    answer = _door(hub).post(path, headers=_head(_web_token(rig)), json={"by": "page", **body} if "by" not in body and len(body) > 1 else body)
    assert answer.status_code == 400 and rig.spools() == []


def test_a_waiting_save_outlives_a_new_pairing_of_the_unit(unit, rig):  # noqa: F811
    body = unit.keyed()
    for device in pairing.devices():
        pairing.revoke(device["id"])
    (rig.root / "kit_token").unlink()
    assert unit.post("add", body).status_code == 200 and len(rig.spools()) == 1
    assert save_identity.WEB_UNIT_SCOPE != save_identity.PAGE_SCOPE
