"""The Devices section's kind, version, out of date and Open, a device's detail the Hub page draws itself with the station's
settings, and "Open this device's page" (setup_console/device_tab.py). Nothing a station sends is served by the Hub: the checks on what it takes are pinned here.

The Hub's other parts (a pairing's kind and version, the reader's build) are stubbed on device_tab for the row table,
while station calls run end-to-end through `station_client` over pinned TLS with `X-Station-Proof` against a TLS stub
station. The registry that mounts the routes is not this step's either: the tests mount them.
The same skip rules as test_hub_devices.py (no Node 22 or no browser is a skip, a failure with AUT5_REQUIRED=1)."""
from __future__ import annotations

import base64
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler

import pytest

from spoolwarden import config, pairing, reader_config, reader_tokens, station_client
from spoolwarden.setup_console import device_tab
from spoolwarden.station import http as station_http
from spoolwarden.station import page as station_page
from spoolwarden.station import state as station_state
from spoolwarden.web.slots import INTAKE_DEVICE

from test_hub_devices import DEVICES_PRELUDE, _T
from test_hub_page_audit import CODE, hub_app, hub_change  # noqa: F401
from test_remote_ota_config import _FakePage, reader_env  # noqa: F401
from test_setup_page import env, helper, manager  # noqa: F401
import test_setup_page as SP

browser = pytest.mark.browser_audit      # tools/testenv runs the browser tests as a group of 2 workers

# ---------------------------------------------------------------- the stubs
JPEG = base64.b64decode("/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////"
                        "wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA=")
SETTINGS = [{"id": "beep", "label": "Beep", "kind": "switch", "value": True},
            {"id": "voice", "label": "Voice", "kind": "choice", "value": "piper", "choices": ["piper", {"value": "espeak", "label": "espeak-ng"}]},
            {"id": "volume", "label": "Volume", "kind": "number", "value": 60, "min": 0, "max": 100},
            {"id": "lamp.weigh", "label": "Lamp for weighing", "kind": "choice", "value": "yellow", "choices": ["yellow", "red", "off"]}]
STATE = {"tag": {"uid": "04A1B2"}, "scale": None, "last_weight": {"grams": 612.5}, "panel": "v1.2", "version": "0.7.0",
         "settings_changed": False, "photo": {"url": "/photo", "taken_at": "2026-11-18T00:00:00+00:00", "age_seconds": 3}}
TICKET = "t" * 32
TOKEN = "T0ken_for_the_station_pairing_0123456789"
TOKEN_HASH = hashlib.sha256(TOKEN.encode("utf-8")).hexdigest()


class Station:
    """A station's own pinned TLS listener with the routes of 10.4 and /ticket. `fault` makes one route misbehave: {path: what}."""

    def __init__(self, cert_dir):
        self.calls, self.settings, self.fault = [], json.loads(json.dumps(SETTINGS)), {}
        cert, key, self.fp = station_state.ensure_cert(cert_dir)
        self.hash = TOKEN_HASH
        self.access = station_page.Access(lambda: station_page.token_key(TOKEN))
        me = self

        class H(BaseHTTPRequestHandler):
            def _send(self, status, body, kind, extra=()):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                for k, v in extra:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _json(self, path, obj):
                what = me.fault.get(path)
                if what == "html":
                    return self._send(200, json.dumps(obj).encode(), "text/html")
                if what == "text":
                    return self._send(200, b"not json at all", "application/json")
                if what == "big":
                    return self._send(200, json.dumps({"pad": "x" * (300 * 1024)}).encode(), "application/json")
                if what == "redirect":
                    return self._send(302, b"", "text/plain", [("Location", "http://127.0.0.1:9/elsewhere")])
                if what == "list":
                    return self._send(200, b"[1, 2]", "application/json")
                if isinstance(what, tuple):
                    return self._send(what[0], json.dumps(what[1]).encode(), "application/json")
                if callable(what):
                    obj = what(obj)
                self._send(200, json.dumps(obj).encode(), "application/json")

            def do_GET(self):
                me.calls.append(("GET", self.path, None))
                if self.path == "/state":
                    return self._json("state", STATE)
                if self.path == "/settings":
                    return self._json("settings", {"settings": me.settings})
                if self.path == "/photo":
                    what = me.fault.get("photo")
                    if what == "png":
                        return self._send(200, JPEG, "image/png")
                    if what == "html":
                        return self._send(200, b"<script>1</script>", "image/jpeg")
                    if what == "big":
                        return self._send(200, b"\xff\xd8" + b"0" * (4 * 1024 * 1024), "image/jpeg")
                    return self._send(200, JPEG, "image/jpeg")
                self._send(404, b'{"error": "no such page"}', "application/json")

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                me.calls.append(("POST", self.path, json.loads(raw or b"{}")))
                if self.path not in ("/ticket", "/settings"):
                    return self._send(404, b'{"error": "no such page"}', "application/json")
                purpose = "ticket" if self.path == "/ticket" else "settings"
                if not me.access.proof_ok(purpose, self.headers.get(station_page.PROOF_HEADER), raw):
                    return self._send(403, json.dumps({"error": "forbidden", "message": "This proof is not valid."}).encode(), "application/json")
                if self.path == "/ticket":
                    return self._json("ticket", {"ticket": TICKET, "expires_in": 60})
                got = json.loads(raw)
                if not me.fault.get("post"):
                    if got.get("reset"):
                        me.settings = json.loads(json.dumps(SETTINGS))
                    else:
                        for s in me.settings:
                            if s["id"] in got:
                                s["value"] = got[s["id"]]
                self._json("post", {"settings": me.settings})

            def log_message(self, *a):
                pass
        self.server = station_http.TlsServer(("127.0.0.1", 0), H, station_http.tls_context(cert, key))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_port
        self.url = f"https://127.0.0.1:{self.port}"

    def posts(self):
        return [c[2] for c in self.calls if c[0] == "POST" and c[1] == "/settings"]


PAIRINGS = [
    {"id": "d1", "name": "Kitchen phone", "type": None, "paired": 1.0, "last_seen": 1.0, "kind": "android", "version": "1.4.0"},
    {"id": "d2", "name": "Shop PC", "type": None, "paired": 1.0, "last_seen": 1.0, "kind": "slicer-sync", "version": "0.5.0"},
    {"id": "d3", "name": "Bench station", "type": "station", "paired": 1.0, "last_seen": 1.0, "kind": "weigh-station", "version": "0.5.0"},
    {"id": "d4", "name": "Garage tablet", "type": None, "paired": 1.0, "last_seen": 1.0, "kind": "web", "version": None},
    {"id": "d5", "name": "Old phone", "type": None, "paired": 1.0, "last_seen": 1.0},
    {"id": "d6", "name": INTAKE_DEVICE, "type": None, "paired": 1.0, "last_seen": 1.0},
]
READERS = [{"id": "r1", "name": "Tag Reader for Workshop X1", "created": "2026-11-01T10:00:00", "build": 5, "last_seen": 1.0},
           {"id": "r2", "name": "Tag Reader for Garage Voron", "created": "2026-11-02T10:00:00"}]


@pytest.fixture
def stub(monkeypatch, tmp_path):
    """The Hub the Devices rows are built on, and a pinned TLS station."""
    st = Station(tmp_path / "station-tls")
    monkeypatch.setattr(device_tab, "_pairings", lambda: [dict(p) for p in PAIRINGS])
    monkeypatch.setattr(device_tab, "_readers", lambda: [dict(r) for r in READERS])
    monkeypatch.setattr(device_tab, "_phone_offer", lambda: "1.5.0")
    monkeypatch.setattr(device_tab, "_reader_offer", lambda: "7")
    monkeypatch.setattr(device_tab, "__version__", "0.7.0")
    station_client._reach.clear()
    yield st
    if st.server.fileno() != -1:
        st.server.shutdown()
        st.server.server_close()


def _station_url(st):
    cfg = config.load()
    cfg["station"] = {**cfg["station"], "url": st.url}
    config.save(cfg)


def _pair_station(st, fp=None, port=None, hash_=None, pinned=True):
    pairing._write("devices.json", [
        {"id": p["id"], "name": p["name"],
         "hash": (hash_ if hash_ is not None else st.hash) if p["type"] == "station" else "0" * 64,
         "paired": 1.0, "last_seen": 1.0, "expires": 0, "claimed": 1.0,
         **({"scope": "station", **({"fp": fp or st.fp, "port": port or st.port} if pinned else {})}
            if p["type"] == "station" else {})}
        for p in PAIRINGS
    ])


@pytest.fixture
def env_hub(env, helper, manager, stub):
    _station_url(stub)
    _pair_station(stub)
    return SP.client(SP.make(env, helper, manager)), stub


# ---------------------------------------------------------------- the routes
def test_the_rows_have_a_kind_a_version_and_the_out_of_date_sentence_of_the_table(env_hub):
    c, _ = env_hub
    rows = {r["name"]: r for r in c.get("/setup/api/devices").json()["devices"]}
    assert (rows["Kitchen phone"]["kind"], rows["Kitchen phone"]["version"], rows["Kitchen phone"]["out_of_date"]) == ("phone", "1.4.0", True)
    assert rows["Kitchen phone"]["advice"] == "Out of date. The app offers the update when it is opened."
    assert rows["Shop PC"]["advice"] == "Out of date (0.5.0). Install the current Slicer Sync on that PC."
    assert rows["Shop PC"]["kind"] == "pc" and rows["Shop PC"]["newest"] == "0.7.0"
    assert rows["Bench station"]["advice"] == "Out of date (0.5.0; the Hub is 0.7.0). On that machine: sudo spoolwarden update"
    assert rows["Bench station"]["kind"] == "station" and rows["Bench station"]["page"] is True
    assert rows["Tag Reader for Workshop X1"]["advice"] == "Out of date. Hold the knob for 4 seconds to update."
    assert rows["Tag Reader for Workshop X1"]["id"] == "reader-r1" and rows["Tag Reader for Workshop X1"]["kind"] == "reader"
    # a version that is not known is never out of date; a pairing without a kind is the name alone; the Hub's own is built in
    for name in ("Garage tablet", "Old phone", "Tag Reader for Garage Voron"):
        assert rows[name]["out_of_date"] is False and "version" not in rows[name] and "advice" not in rows[name], name
    assert rows["Garage tablet"]["kind"] == "web" and rows["Old phone"]["kind"] is None
    assert rows[INTAKE_DEVICE]["kind"] == "builtin" and rows[INTAKE_DEVICE]["built_in"] is True
    assert all(r["page"] is (r["kind"] == "station") for r in rows.values())


def test_a_version_that_is_not_lower_is_not_out_of_date(env_hub, monkeypatch):
    c, _ = env_hub
    new = [dict(p) for p in PAIRINGS]
    new[0]["version"], new[1]["version"], new[2]["version"] = "1.5.0", "0.7.0", "0.7.1"
    monkeypatch.setattr(device_tab, "_pairings", lambda: [dict(p) for p in new])
    rows = {r["name"]: r for r in c.get("/setup/api/devices").json()["devices"]}
    assert [rows[n]["out_of_date"] for n in ("Kitchen phone", "Shop PC", "Bench station")] == [False, False, False]


def test_a_reader_that_reported_shows_its_time_not_never(monkeypatch):
    """The reader store keeps last_seen as ISO text; the row shows it, and an unreadable or missing one stays empty."""
    iso = "2026-12-01T00:00:00+00:00"
    monkeypatch.setattr(device_tab, "_pairings", lambda: [])
    monkeypatch.setattr(device_tab.station_client, "station_reach", lambda devs, url: {})
    monkeypatch.setattr(device_tab, "_readers", lambda: [
        {"id": "a", "name": "A", "last_seen": iso}, {"id": "b", "name": "B", "last_seen": "not a time"},
        {"id": "c", "name": "C", "last_seen": None}])
    rows = {r["name"]: r for r in device_tab.rows()}
    assert rows["A"]["last_seen"] and rows["A"]["last_seen"].startswith("2026-")
    assert rows["B"]["last_seen"] is None and rows["C"]["last_seen"] is None


def test_the_state_keeps_its_devices_and_readers_fields(env_hub):
    c, _ = env_hub
    pairing._write("devices.json", [{"id": "d1", "name": "Kitchen phone", "hash": "0" * 64, "paired": 1.0, "last_seen": 1.0, "expires": 0, "claimed": 1.0}])
    s = c.get("/setup/api/state").json()
    assert {"id", "name", "type", "paired", "last_seen", "reachable", "built_in"} <= set(s["devices"][0]) and "kind" not in s["devices"][0]
    assert set(s["readers"]) == {"list", "error"}


@pytest.mark.parametrize("reports,build", [
    ((100,), 100), ((None,), None), ((100, None), 100), ((300,), 300),
], ids=["known", "unknown", "later-omitted", "newer"])
@pytest.mark.parametrize("before,after,change_at,ota,reboot", [
    (200, None, "pending", True, False), (None, 200, "pending", False, True),
    (200, None, "settings", False, True), (None, 200, "settings", True, False),
    (200, 200, None, False, False), (None, None, None, True, True),
], ids=["withdraw-pending", "restore-pending", "withdraw-settings", "restore-settings", "available", "absent"])
def test_reader_detail_uses_one_final_offer(reader_env, monkeypatch, reports, build, before, after, change_at, ota, reboot):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    tid, _ = reader_tokens.TokenStore().issue("Workshop")
    for i, value in enumerate(reports):
        mark = {"id": tid, "seen_at": f"2026-12-01T00:00:0{i}+00:00"}
        if value is not None:
            mark["build"] = value
        assert reader_tokens.record_seen([mark], now=1800000000) == {"ok": True}

    offer = before
    events = []
    listing = reader_config.listing

    def offered_build():
        events.append("offer")
        return offer

    def pending(reader_id):
        nonlocal offer
        assert reader_id == tid
        if change_at == "pending":
            offer = after
        events.append("pending")
        return {"ota_now": ota, "reboot_now": reboot}

    def settings(reader_id):
        nonlocal offer
        assert reader_id == tid
        result = listing(reader_id)
        if change_at == "settings":
            offer = after
        events.append("settings")
        return result

    monkeypatch.setattr(device_tab, "_pairings", lambda: [])
    monkeypatch.setattr(station_client, "station_reach", lambda devs, url: {})
    monkeypatch.setattr(reader_tokens, "offered_build", offered_build)
    monkeypatch.setattr(reader_config, "pending", pending)
    monkeypatch.setattr(reader_config, "listing", settings)
    routes = [Route(path, handler, methods=[method])
              for path, handler, method in device_tab.routes(_FakePage()) if method == "GET"]
    with TestClient(Starlette(routes=routes)) as client:
        response = client.get("/device/reader-" + tid)
    assert response.status_code == 200
    data = response.json()
    assert events[-3:] == ["pending", "settings", "offer"]
    assert data["pending_ota"] is ota and data["pending_reboot"] is reboot
    assert data["offered_build"] == after and data["ota_capable"] is (after is not None)
    row = data["device"]
    assert row["id"] == "reader-" + tid and row["kind"] == "reader"
    assert ("version" in row) is (build is not None)
    assert row.get("version") == (str(build) if build is not None else None)
    assert ("newest" in row) is (after is not None)
    assert row.get("newest") == (str(after) if after is not None else None)
    assert row["out_of_date"] is (after is not None and build == 100)
    if row["out_of_date"]:
        assert row["advice"] == "Out of date. Hold the knob for 4 seconds to update."
    else:
        assert "advice" not in row


def test_a_station_detail_reads_status_settings_and_its_own_address_and_a_phone_detail_is_the_row(env_hub, stub):
    c, _ = env_hub
    one = c.get("/setup/api/device/d3").json()
    assert one["device"]["name"] == "Bench station" and one["status"]["tag"]["uid"] == "04A1B2" and one["photo"] is True
    assert [s["id"] for s in one["settings"]] == ["beep", "voice", "volume", "lamp.weigh"] and "settings_dropped" not in one
    assert one["own_page"] == f"https://{SP.HOSTNAME}:{stub.port}/"
    plain = c.get("/setup/api/device/d1").json()
    assert plain["device"]["name"] == "Kitchen phone" and plain["photo"] is False
    assert not ({"status", "settings", "own_page"} & set(plain))
    assert c.get("/setup/api/device/nope").status_code == 404


def test_a_station_that_does_not_answer_is_a_row_marked_not_reachable_not_an_error(env_hub):
    c, st = env_hub
    st.server.shutdown()
    st.server.server_close()
    one = c.get("/setup/api/device/d3")
    assert one.status_code == 200 and one.json()["device"]["reachable"] is False and "status" not in one.json()


def test_a_setting_is_saved_only_with_the_code_and_goes_to_the_station_without_it(env_hub):
    c, st = env_hub
    url = "/setup/api/device/d3/settings"
    assert c.post(url, json={"beep": False}, headers=SP.H).status_code == 403
    assert st.posts() == []
    r = SP.post(c, "device/d3/settings", {"beep": False, "volume": 40})
    assert r.status_code == 200, r.text
    assert st.posts() == [{"beep": False, "volume": 40}]
    assert {s["id"]: s["value"] for s in r.json()["settings"]}["beep"] is False
    assert SP.post(c, "device/d3/settings", {"reset": True}).status_code == 200 and st.posts()[-1] == {"reset": True}
    # what is not a setting, a row with nothing to set, and a device nobody knows
    assert SP.post(c, "device/d3/settings", {"Beep Loud": 1}).status_code == 400
    assert SP.post(c, "device/d3/settings", {"beep": {"a": 1}}).status_code == 400
    assert SP.post(c, "device/d3/settings", {}).status_code == 400
    assert SP.post(c, "device/d1/settings", {"beep": True}).status_code == 404
    assert SP.post(c, "device/zz/settings", {"beep": True}).status_code == 404
    assert len(st.posts()) == 2


def test_no_route_serves_a_stations_page(env_hub):
    c, _ = env_hub
    for path in ("/setup/device/d3/", "/setup/device/d3", "/setup/device/d3/static/page.js", "/setup/device/d3/state"):
        assert c.get(path, follow_redirects=False).status_code == 404, path
    assert not hasattr(device_tab, "passthrough_routes")


# ---------------------------------------------------------------- what the Hub takes from a station is checked data
@pytest.mark.parametrize("fault,why", [("html", "JSON"), ("text", "valid"), ("big", "too large"), ("redirect", "redirect"), ("list", "valid")])
def test_a_station_answer_that_is_not_checked_data_is_an_error_not_a_detail(env_hub, fault, why):
    c, st = env_hub
    st.fault["state"] = fault
    one = c.get("/setup/api/device/d3")
    assert one.status_code == 200 and one.json()["device"]["reachable"] is False and "status" not in one.json()      # as unreachable
    st.fault.clear()
    st.fault["settings"] = fault
    two = c.get("/setup/api/device/d3").json()
    assert two["device"]["reachable"] is False and "settings" not in two
    st.fault.clear()
    st.fault["post"] = fault
    r = SP.post(c, "device/d3/settings", {"beep": False})
    assert r.status_code == 502 and why in r.json()["error"], r.text


def test_a_redirect_is_never_followed(env_hub):
    c, st = env_hub
    st.fault["state"] = "redirect"
    c.get("/setup/api/device/d3")
    assert all(call[1] != "/elsewhere" for call in st.calls)


def test_settings_that_fail_the_checks_are_dropped_and_the_detail_says_so(env_hub, monkeypatch):
    c, st = env_hub
    good = {"id": "ok.one", "label": "Fine", "kind": "text", "value": "x"}
    bad = [{"id": "Bad Id", "label": "x", "kind": "text", "value": "x"}, {"id": "a" * 41, "label": "x", "kind": "text", "value": "x"},
           {"id": "kind", "label": "x", "kind": "slider", "value": 1}, {"id": "long", "label": "x" * 81, "kind": "text", "value": "x"},
           {"id": "nolabel", "kind": "text", "value": "x"}, {"id": "badval", "label": "x", "kind": "switch", "value": "yes"},
           {"id": "ok.one", "label": "Twice", "kind": "text", "value": "y"}, "text", None]
    for extra in bad:
        st.settings = [good] + [extra]
        one = c.get("/setup/api/device/d3").json()
        assert [s["id"] for s in one["settings"]] == ["ok.one"] and one["settings_dropped"] is True, extra
    st.settings = [{"id": f"s{i}", "label": "x", "kind": "text", "value": "x"} for i in range(61)]
    one = c.get("/setup/api/device/d3").json()
    assert len(one["settings"]) == 60 and one["settings_dropped"] is True
    st.settings = [{"id": f"s{i}", "label": "x", "kind": "text", "value": "x"} for i in range(60)]
    assert "settings_dropped" not in c.get("/setup/api/device/d3").json()
    st.settings = json.loads(json.dumps(SETTINGS))
    r = SP.post(c, "device/d3/settings", {"beep": True})
    assert r.status_code == 200 and "settings_dropped" not in r.json()
    st.settings = [good, bad[0]]
    assert SP.post(c, "device/d3/settings", {"ok.one": "z"}).json()["settings_dropped"] is True


def test_the_photo_is_a_jpeg_of_at_most_four_mib_or_nothing(env_hub):
    c, st = env_hub
    ok = c.get("/setup/api/device/d3/photo")
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/jpeg" and ok.content == JPEG
    assert ok.headers["x-content-type-options"] == "nosniff" and ok.headers["content-security-policy"] == "default-src 'none'"
    for fault in ("png", "html", "big"):
        st.fault["photo"] = fault
        assert c.get("/setup/api/device/d3/photo").status_code == 502, fault
    assert c.get("/setup/api/device/d1/photo").status_code == 404 and c.get("/setup/api/device/zz/photo").status_code == 404


# ---------------------------------------------------------------- Open this device's page
def test_open_gives_the_address_with_the_ticket_in_the_fragment_and_only_when_unlocked(env_hub, stub, caplog):
    c, st = env_hub
    assert c.post("/setup/api/device/d3/open", json={}, headers=SP.H).status_code == 403
    assert not [x for x in st.calls if x[1] == "/ticket"]
    with caplog.at_level("DEBUG"):
        r = SP.post(c, "device/d3/open")
    assert r.status_code == 200, r.text
    assert r.json() == {"address": f"https://{SP.HOSTNAME}:{stub.port}/#ticket={TICKET}"} and "?" not in r.json()["address"]
    assert [x for x in st.calls if x[1] == "/ticket"] == [("POST", "/ticket", {})]
    assert TICKET not in caplog.text and TICKET not in str(c.get("/setup/api/device/d3").json())
    assert SP.post(c, "device/d1/open").status_code == 404 and SP.post(c, "device/zz/open").status_code == 404


@pytest.mark.parametrize("answer", [{"ticket": TICKET}, {"ticket": TICKET, "expires_in": 61}, {"ticket": TICKET, "expires_in": True},
                                    {"expires_in": 60}, {"ticket": "short", "expires_in": 60}, {"ticket": "a b" * 12, "expires_in": 60},
                                    {"ticket": 12345678901234567890, "expires_in": 60}])
def test_a_ticket_answer_that_is_not_right_is_a_clear_error(env_hub, answer):
    c, st = env_hub
    st.fault["ticket"] = lambda obj: answer
    r = SP.post(c, "device/d3/open")
    assert r.status_code == 502 and "ticket is not valid" in r.json()["error"]


@pytest.mark.parametrize("fault", ["html", "text", "big", "redirect", "list"])
def test_a_ticket_from_a_station_that_sends_anything_but_json_is_refused(env_hub, fault):
    c, st = env_hub
    st.fault["ticket"] = fault
    assert SP.post(c, "device/d3/open").status_code == 502


def test_open_uses_the_announced_tls_port_and_the_browser_hub_host_for_a_cohosted_station(env_hub):
    c, st = env_hub
    cfg = config.load()
    cfg["station"] = {**cfg["station"], "url": "http://127.0.0.1:5003"}
    config.save(cfg)
    detail = c.get("/setup/api/device/d3").json()
    assert detail["own_page"] == f"https://{SP.HOSTNAME}:{st.port}/"
    r = SP.post(c, "device/d3/open")
    assert r.status_code == 200, r.text
    assert r.json()["address"] == f"https://{SP.HOSTNAME}:{st.port}/#ticket={TICKET}"
    assert [x for x in st.calls if x[1] == "/ticket"] == [("POST", "/ticket", {})]


def test_open_will_not_issue_a_ticket_to_an_unrecognised_hub_host(env_hub):
    c, st = env_hub
    r = SP.post(c, "device/d3/open", headers={"Host": "evil.example", "Origin": "https://evil.example"})
    assert r.status_code == 403
    assert not [x for x in st.calls if x[1] == "/ticket"]


def test_detail_converts_dict_photo_and_none_photo_via_read_state(env_hub):
    c, st = env_hub
    for removed in ("_proof_headers", "call_station", "StationError"):
        assert not hasattr(device_tab, removed), removed
    one = c.get("/setup/api/device/d3").json()
    assert one["photo"] is True and one["status"]["photo"] is True
    st.fault["state"] = lambda o: {**o, "photo": None}
    none_photo = c.get("/setup/api/device/d3").json()
    assert none_photo["photo"] is False and none_photo["status"]["photo"] is False


def test_station_call_error_handling_across_detail_photo_settings_and_open(env_hub, monkeypatch):
    c, st = env_hub
    _pair_station(st, pinned=False)
    detail = c.get("/setup/api/device/d3")
    assert detail.status_code == 200 and detail.json()["device"]["reachable"] is False
    for call in (lambda: c.get("/setup/api/device/d3/photo"),
                 lambda: SP.post(c, "device/d3/settings", {"beep": False}),
                 lambda: SP.post(c, "device/d3/open")):
        r = call()
        assert r.status_code == 503 and r.json() == {"error": station_client.TEXT_STATION_NO_PIN}

    _pair_station(st, fp="ab" * 32)
    for call in (lambda: c.get("/setup/api/device/d3/photo"),
                 lambda: SP.post(c, "device/d3/settings", {"beep": False}),
                 lambda: SP.post(c, "device/d3/open")):
        r = call()
        assert r.status_code == 502 and station_client.TEXT_STATION_CERT_CHANGED in r.json()["error"]

    _pair_station(st, hash_="1" * 64)
    assert SP.post(c, "device/d3/settings", {"beep": False}).status_code == 403
    assert SP.post(c, "device/d3/open").status_code == 403

    _pair_station(st)
    st.fault["post"] = (400, {"error": "bad_request", "message": "volume: out of range"})
    bad_set = SP.post(c, "device/d3/settings", {"volume": 500})
    assert bad_set.status_code == 400 and bad_set.json() == {"error": "volume: out of range"}
    st.fault["ticket"] = (429, {"error": "too_many_wrong_tickets", "message": "Too many tickets are waiting."})
    many = SP.post(c, "device/d3/open")
    assert many.status_code == 429 and many.json() == {"error": "Too many tickets are waiting."}

    monkeypatch.setattr(station_client, "read_photo",
                        lambda url: (_ for _ in ()).throw(station_client.StationCallError(0, "unexpected")))
    zero = c.get("/setup/api/device/d3/photo")
    assert zero.status_code == 502 and zero.json() == {"error": "unexpected"}


def test_the_web_apps_home_address_drops_the_port_on_443(env_hub):
    c, _ = env_hub
    cfg = config.load()
    assert c.get("/setup/api/webapp").json()["url"].endswith(".local:8710/intake")
    cfg["port"] = 443
    config.save(cfg)
    assert c.get("/setup/api/webapp").json()["url"].endswith(".local/intake")


# ---------------------------------------------------------------- the page: rows, Open, detail, settings, in the four looks
def _drive(url: str, tmp_path, script: str, width: int, look: str) -> dict:
    import subprocess
    from test_hub_devices import DRIVER, _missing, _node
    node = _node()
    if not node:
        _missing("the page driver needs Node 22 or later")
    (tmp_path / "drive.js").write_text(script.replace("__CODE__", CODE), encoding="utf-8")
    (tmp_path / "init.js").write_text(f'try {{ localStorage.setItem("spoolwarden.look", "{look}"); }} catch (e) {{}}', encoding="utf-8")
    run = subprocess.run([node, str(DRIVER), "--url", url, "--script", str(tmp_path / "drive.js"), "--width", str(width),
                          "--init", str(tmp_path / "init.js")], capture_output=True, encoding="utf-8", timeout=300)
    if run.returncode == 2 and "no Chrome, Edge or Chromium" in run.stderr:
        _missing("the page driver needs a Chrome, Edge or Chromium (set AUT5_BROWSER)")
    if run.returncode == 3:
        _missing("page driver: " + run.stderr.strip().replace("AUT-5: ", "", 1))
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(run.stdout)


EVIL = 'Beep <img src=x onerror="window.__x=1">'
ROWS_SCRIPT = DEVICES_PRELUDE + """
unlock();
await until(() => $$(".coll--paired .coll__item").length >= 8 && !$("[aria-busy=true]:not(button)"), "the rows with their kinds");
const row = (n) => $$(".coll--paired .coll__item").find((i) => text($(".devices__name", i)) === n);
const names = $$(".coll--paired .coll__item").map((i) => text($(".devices__name", i)));
const overflow = () => { const b = $("dialog[open] .dialog__body"); return { page: document.documentElement.scrollWidth - innerWidth,
  table: $(".coll--paired") ? $(".coll--paired").scrollWidth - $(".coll--paired").clientWidth : 0, dialog: b ? b.scrollWidth - b.clientWidth : 0 }; };
const info = (n) => { const i = row(n); return { subs: $$(".coll__sub", i).map(text), actions: $$(".actions > *", i).map((e) => e.tagName.toLowerCase() + ":" + e.dataset.action),
  name: Math.round($(".coll__cell[data-col=title]", i).getBoundingClientRect().width), cut: $$(".actions .btn", i).some((b) => b.getBoundingClientRect().right > $(".coll--paired").getBoundingClientRect().right + 1) }; };
out.rows = Object.fromEntries(names.map((n) => [n, info(n)]));
out.label = $('[data-action="open"]', row("Bench station")).getAttribute("aria-label");
const clicked = [], realClick = HTMLAnchorElement.prototype.click;      // a new tab is recorded, not opened
HTMLAnchorElement.prototype.click = function () { if (this.target === "_blank") { clicked.push([this.href, this.target, this.rel]); return; } return realClick.call(this); };
out.overflowRows = overflow();
// Open on a row that serves nothing: its detail in a dialog
$('[data-action="open"]', row("Kitchen phone")).click();
await until(() => dlg() && $$(".kv__row", dlg()).length, "the phone's detail");
out.phone = { title: text($(".dialog__title", dlg())), facts: $$(".kv__row", dlg()).map(text), banner: text($(".banner", dlg())), hash: location.hash,
  link: !!$('[data-action="open-station-page"]', dlg()) };
out.overflowPhone = overflow();
$('.dialog__foot [data-action="confirm"]').click();
await until(closed, "Close");
out.hashClosed = location.hash;
// a Tag Reader's detail points to Flash a device
$('[data-action="open"]', row("Tag Reader for Workshop X1")).click();
await until(() => dlg() && $$(".kv__row", dlg()).length, "the reader's detail");
out.reader = { stationLink: !!$('[data-action="open-station-page"]', dlg()), facts: $$(".kv__row", dlg()).map(text), line: text($(".dialog__body > .devdetail > p", dlg())), link: $('a[href="#flash"]', dlg()).textContent };
$('a[href="#flash"]', dlg()).click();
await until(() => closed() && location.hash === "#flash", "the link to Flash a device");
location.hash = "#devices";
await until(() => $$(".coll--paired .coll__item").length >= 8, "the section again");
// a Weigh Station's settings: change three, preview, cancel, then the lock, then save
$('[data-action="open"]', row("Bench station")).click();
await until(() => dlg() && $("form.group", dlg()), "the station's detail");
await sleep(400);
out.station = { hash: location.hash, facts: $$(".kv__row", dlg()).map(text), fields: $$(".field__label", dlg()).map(text), overflow: overflow(),
  ownPage: text($(".devdetail__page .mono", dlg())), hint: text($(".devdetail__page .muted", dlg())), button: text($('[data-action="open-station-page"]', dlg())),
  photo: (() => { const i = $("img", dlg()); return i ? [i.getAttribute("src").replace(/\\?t=\\d+/, ""), i.alt, i.naturalWidth] : null; })(),
  injected: [!!$("img[src=x]", dlg()), window.__x === undefined, !!$$(".field__label", dlg()).find((l) => l.textContent.includes("<img"))] };
$('[data-action="open-station-page"]', dlg()).click();
await until(() => clicked.length === 1 && sentTo("device/d3/open").length === 1, "the station's page to be opened");
out.openSent = sentTo("device/d3/open");
out.clicked = clicked;
const form = () => $("form.group", dlg());
const set = (name, value) => { const c = form().elements[name]; c.value = value; c.dispatchEvent(new Event("input", { bubbles: true })); c.dispatchEvent(new Event("change", { bubbles: true })); };
set("beep", "off"); set("volume", "40"); set("lamp.weigh", "red");
const save = () => $('[type="submit"]', form()).click();
const open2 = () => $$("dialog[open]")[1];
save();
await until(() => $$("dialog[open]").length === 2 && /Save these settings/.test(text(open2())), "the preview");
out.preview = $$("li", open2()).map(text);
open2().querySelector('[data-action="cancel"]').click();
await until(() => $$("dialog[open]").length === 1, "Cancel of the preview");
out.afterCancel = { sent: sentTo("device/d3/settings").length, dirty: form().dataset.state };
save();
await until(() => $$("dialog[open]").length === 2, "the preview again");
open2().querySelector('[data-action="confirm"]').click();
await until(() => sentTo("device/d3/settings").length === 1, "the save to be sent");
out.sent = sentTo("device/d3/settings");
await until(() => text($(".group__foot .result", form())), "the result");
out.saved = text($(".group__foot .result", form()));
out.values = ["beep", "volume", "lamp.weigh"].map((n) => form().elements[n].value);
// back to the installed values
$('[data-action="reset"]', form()).click();
await until(() => $$("dialog[open]").length === 2, "the question");
open2().querySelector('[data-action="confirm"]').click();
await until(() => sentTo("device/d3/settings").length === 2, "the reset to be sent");
await until(() => form() && form().elements["beep"].value === "on", "the form drawn again");
out.reset = { sent: sentTo("device/d3/settings")[1], values: ["beep", "volume", "lamp.weigh"].map((n) => form().elements[n].value) };
out.overflowEnd = overflow();
// locked: the preview, then the unlock dialog asks, and nothing is sent
SW.setLock("locked");
set("beep", "off");
save();
await until(() => $$("dialog[open]").length === 2 && /Save these settings/.test(text(open2())), "the preview while locked");
open2().querySelector('[data-action="confirm"]').click();
await until(() => $$("dialog[open]").length === 2 && !/Save these settings/.test(text(open2())), "the unlock dialog");
await sleep(300);
out.locked = { sent: sentTo("device/d3/settings").length, state: SW.lock.state };
return out;
"""


@browser
@pytest.mark.parametrize("look,width", [(lk, w) for lk in ("console", "workbench", "palette", "panes") for w in (1280, 390)])
def test_the_rows_open_and_the_station_settings_work_in_every_look_at_both_widths(stub, hub_change, tmp_path, look, width):
    _station_url(stub)
    stub.settings[0]["label"] = EVIL
    pairing._write("devices.json", [
        {"id": p["id"], "name": p["name"], "hash": stub.hash if p["type"] == "station" else "0" * 64,
         "paired": 1.0, "last_seen": 1.0, "expires": 0, "claimed": 1.0,
         **({"scope": "station", "fp": stub.fp, "port": stub.port} if p["type"] == "station" else {})}
        for p in PAIRINGS
    ])
    page = _drive(hub_change + "#devices", tmp_path, ROWS_SCRIPT, width, look)
    rows = page["rows"]
    # the kind and version line, the out-of-date sentence, "Version not known", the name alone
    assert rows["Kitchen phone"]["subs"] == ["Phone · Version 1.4.0", "Out of date. The app offers the update when it is opened."]
    assert rows["Shop PC"]["subs"] == ["Slicer Sync PC · Version 0.5.0", "Out of date (0.5.0). Install the current Slicer Sync on that PC."]
    assert rows["Bench station"]["subs"] == ["Weigh Station · Version 0.5.0",
                                             "Out of date (0.5.0; the Hub is 0.7.0). On that machine: sudo spoolwarden update"]
    assert rows["Garage tablet"]["subs"] == ["Web app · Version not known"]
    assert rows["Old phone"]["subs"] == []
    assert rows["Tag Reader for Workshop X1"]["subs"] == ["Tag Reader · Version 5", "Out of date. Hold the knob for 4 seconds to update."]
    assert rows["Tag Reader for Garage Voron"]["subs"] == ["Tag Reader · Version not known"]
    assert rows[INTAKE_DEVICE]["subs"][0] == _T("devices_built_in_line")
    # Open: a link to the pass-through for a station, a button for the rest; Unpair only where a pairing can be undone
    assert rows["Bench station"]["actions"] == ["button:open", "button:unpair"]
    assert rows["Kitchen phone"]["actions"] == ["button:open", "button:unpair"]
    assert rows["Tag Reader for Workshop X1"]["actions"] == ["button:open"] and rows[INTAKE_DEVICE]["actions"] == ["button:open"]
    assert page["label"] == "Open Bench station"
    assert page["phone"]["hash"] == "#devices/d1" and page["hashClosed"] == "#devices"
    assert page["phone"]["link"] is False and page["reader"]["stationLink"] is False        # nothing serves a page: no link
    st = page["station"]
    assert st["hash"] == "#devices/d3" and st["ownPage"] == f"Its own page: {stub.url}/" and st["button"] == "Open this device's page"
    assert st["hint"] == "Your browser asks once whether to trust this device's certificate."
    assert st["photo"] == ["/setup/api/device/d3/photo", "The last photo of the Weigh Station", 1]
    assert st["injected"] == [False, True, True]                                      # a station's text is text, never markup
    assert page["openSent"] == [{"code": CODE}] and page["clicked"] == [[f"{stub.url}/#ticket={TICKET}", "_blank", "noopener noreferrer"]]
    assert all(not r["cut"] and r["name"] >= 120 for r in rows.values()), rows
    assert max(page["overflowRows"].values()) <= 1 and page["overflowPhone"]["dialog"] <= 1 and page["overflowEnd"]["page"] <= 1
    # the details
    assert page["phone"]["title"] == "Kitchen phone" and len(page["phone"]["facts"]) == 4
    assert page["phone"]["facts"][:2] == ["KindPhone", "Version1.4.0"]
    assert "Out of date. The app offers the update" in page["phone"]["banner"]
    assert page["reader"]["facts"][:2] == ["KindTag Reader", "Build5"] and page["reader"]["line"] == "Its settings are changed in Flash a device."
    assert page["reader"]["link"] == _T("nav_flash_device")
    assert "Version0.5.0" in page["station"]["facts"] and "Tag{\"uid\": \"04A1B2\"}" not in page["station"]["facts"]
    assert page["station"]["fields"] == [EVIL, "Voice", "Volume", "Lamp for weighing"]
    assert page["station"]["overflow"]["dialog"] <= 1
    # the settings: a preview first, cancelling sends nothing, the lock asks, then the station gets only what changed
    assert page["preview"] == [f"{EVIL}: On to Off", "Volume: 60 to 40", "Lamp for weighing: yellow to red"]
    assert page["afterCancel"] == {"sent": 0, "dirty": "dirty"} and page["locked"] == {"sent": 2, "state": "locked"}
    assert page["sent"] == [{"beep": False, "volume": 40, "lamp.weigh": "red", "code": CODE}]
    assert page["values"] == ["off", "40", "red"] and page["saved"]
    assert page["reset"] == {"sent": {"reset": True, "code": CODE}, "values": ["on", "60", "yellow"]}
    assert stub.posts() == [{"beep": False, "volume": 40, "lamp.weigh": "red"}, {"reset": True}]



# ---------------------------------------------------------------- one deadline, no proxy, odd keys and ids
import socket
import time


def _trickle(mode: str, cert_dir):
    """A pinned TLS station that answers one byte every 2 s: of the body (`body`), status line (`head`), or HTTP/1.0."""
    cert, key, fp = station_state.ensure_cert(cert_dir)
    ctx = station_http.tls_context(cert, key)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    old = mode == "http10"

    def serve():
        while True:
            try:
                raw, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=answer, args=(raw,), daemon=True).start()

    def answer(raw):
        conn = None
        try:
            raw.settimeout(3)
            conn = ctx.wrap_socket(raw, server_side=True)
            conn.settimeout(3)
            conn.recv(4096)
            if old:         # HTTP/1.0, no Content-Length, ends by closing
                conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n")
                for _ in range(40):
                    conn.sendall(b" ")
                    time.sleep(2)
            elif mode == "body":
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 400\r\n\r\n")
                for _ in range(40):
                    conn.sendall(b" ")
                    time.sleep(2)
            else:
                for ch in b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{}":
                    conn.sendall(bytes([ch]))
                    time.sleep(2)
        except OSError:
            pass
        finally:
            (conn or raw).close()
    threading.Thread(target=serve, daemon=True).start()
    port = srv.getsockname()[1]
    return srv, f"https://127.0.0.1:{port}", fp, port


@pytest.mark.parametrize("mode", ["body", "head", "http10"])
def test_a_station_that_trickles_its_answer_is_cut_off_at_one_deadline(mode, tmp_path):
    srv, url, fp, port = _trickle(mode, tmp_path / "tls")
    pairing._write("devices.json", [{"id": "d3", "name": "Bench station", "hash": TOKEN_HASH, "paired": 1.0,
                                     "last_seen": 1.0, "expires": 0, "claimed": 1.0, "scope": "station",
                                     "fp": fp, "port": port}])
    try:
        t = time.monotonic()
        with pytest.raises(station_client.StationCallError) as e:
            station_client.call(url, "GET", "/state")
        took = time.monotonic() - t
        assert 4.5 < took < 6.5 and e.value.status == 502, (took, e.value.message)
    finally:
        srv.close()


def test_the_photo_and_the_ticket_calls_have_the_same_deadline(env_hub, monkeypatch, tmp_path):
    c, st = env_hub
    monkeypatch.setattr(device_tab.station_client, "station_reach", lambda devs, url: {})      # that probe is station_client's own
    monkeypatch.setattr(device_tab.station_client, "station_panel", lambda url: None)          # so is the panel-link probe
    monkeypatch.setattr(device_tab.station_client, "station_flash_notice", lambda url: None)   # and the flash-notice probe
    srv, url, fp, port = _trickle("body", tmp_path / "trickle-tls")
    try:
        _pair_station(st, fp=fp, port=port)
        cfg = config.load()
        cfg["station"] = {**cfg["station"], "url": url}
        config.save(cfg)
        for call in (lambda: c.get("/setup/api/device/d3/photo"), lambda: SP.post(c, "device/d3/open")):
            t = time.monotonic()
            r = call()
            assert r.status_code == 502 and time.monotonic() - t < 8, r.text
    finally:
        srv.close()


def test_the_station_call_never_goes_through_a_proxy(env_hub, monkeypatch):
    c, st = env_hub
    for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(k, "http://127.0.0.1:9")                 # nothing listens there
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    assert c.get("/setup/api/device/d3").json()["status"]["tag"]["uid"] == "04A1B2"
    for mod in (device_tab, station_client):
        src = open(mod.__file__, encoding="utf-8").read()
        assert "urllib.request" not in src and "build_opener" not in src      # no opener, so no proxy handler


def test_an_empty_status_key_is_dropped_and_ids_that_are_properties_of_the_form_collection_are_kept():
    assert device_tab.clean_status({"": 1, " ": 2, "a": 3, "b_c": {"": 4, "d": 5}}) == {"a": 3, "b_c": {"d": 5}}
    odd = [{"id": i, "label": i, "kind": "text", "value": "x"} for i in ("length", "item", "nameditem")]
    kept, dropped = device_tab.clean_settings(odd)
    assert [s["id"] for s in kept] == ["length", "item", "nameditem"] and dropped is False
    assert device_tab.clean_settings([dict(odd[0], id="namedItem")])[1] is True        # a capital is not in the id pattern


def test_the_script_reads_the_settings_form_by_a_map_not_by_form_elements():
    src = (SP.STATIC / "setup_devices_detail.js").read_text(encoding="utf-8")
    assert "form.elements[" not in src and "ctl.get(id)" in src


def test_the_label_of_a_status_key_handles_an_empty_or_missing_key():
    import re
    import subprocess
    from test_hub_devices import _missing, _node
    node = _node()
    if not node:
        _missing("needs Node 22 or later")
    src = (SP.STATIC / "setup_devices_detail.js").read_text(encoding="utf-8")
    line = re.search(r"^const devLabel = .*$", src, re.M).group(0)
    run = subprocess.run([node, "-e", "const SW = { t: (k) => k };" + line + "; console.log(JSON.stringify([devLabel(''), devLabel(null), devLabel(undefined), devLabel('  '), devLabel('last_weight')]))"],
                         capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == ["common_unknown", "common_unknown", "common_unknown", "common_unknown", "Last weight"]


@browser
def test_settings_ids_that_are_properties_of_the_form_collection_can_be_saved(stub, hub_change, tmp_path):      # BROWSER: not run in this batch
    _station_url(stub)
    stub.settings = [{"id": i, "label": i, "kind": "text", "value": "a"} for i in ("length", "item")]
    pairing._write("devices.json", [{"id": "d3", "name": "Bench station", "hash": stub.hash, "paired": 1.0,
                                     "last_seen": 1.0, "expires": 0, "claimed": 1.0, "scope": "station",
                                     "fp": stub.fp, "port": stub.port}])
    page = _drive(hub_change + "#devices", tmp_path, DEVICES_PRELUDE + """
unlock();
await until(() => $$(".coll--paired .coll__item").length, "the rows");
$('[data-action="open"]', $(".coll--paired .coll__item")).click();
await until(() => dlg() && $("form.group", dlg()), "the detail");
for (const n of ["length", "item"]) { const c = $(`[name="${n}"]`, dlg()); c.value = "b"; c.dispatchEvent(new Event("input", { bubbles: true })); }
$('[type="submit"]', dlg()).click();
await until(() => $$("dialog[open]").length === 2, "the preview");
$$("dialog[open]")[1].querySelector('[data-action="confirm"]').click();
await until(() => sentTo("device/d3/settings").length === 1, "the save");
return { sent: sentTo("device/d3/settings") };
""", 1280, "console")
    assert page["sent"] == [{"length": "b", "item": "b", "code": CODE}]


def test_a_station_without_a_certificate_has_its_settings_changed_with_the_proof_but_no_ticket_over_http(env_hub, tmp_path, monkeypatch):
    """A Weigh Station that told the Hub no certificate (not updated, or it could not make one) is called over
    plain HTTP for a settings change, which carries the proof. The Hub does NOT fetch a
    page ticket over plain HTTP: it refuses with the not-pinned text and no ticket request leaves. The station is the real handler."""
    from http.server import ThreadingHTTPServer
    import http.client
    from spoolwarden.station import settings as station_settings
    c, st = env_hub
    sent = []
    real_call = station_client.bounded_call
    monkeypatch.setattr(station_client, "bounded_call", lambda host, port, fp, method, path, *a, **k: sent.append((fp, method, path)) or real_call(host, port, fp, method, path, *a, **k))
    store = station_settings.Store(tmp_path / "settings.xml", {"beep": True, "speech": True, "tts": "auto",
                                                               "speaker_volume": 50, "panel_swap": False}, {})
    access = station_page.Access(lambda: station_page.token_key(TOKEN))
    from test_wave1_round3_station import _view as view
    srv = ThreadingHTTPServer(("127.0.0.1", 0), station_http.make_handler(view, {"127.0.0.1"}, access, store))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        _pair_station(st, pinned=False)
        cfg = config.load()
        cfg["station"] = {**cfg["station"], "url": f"http://127.0.0.1:{srv.server_port}"}
        config.save(cfg)
        assert c.get("/setup/api/device/d3").json()["page_from"] == "home"      # the station's page access, for Devices
        r = SP.post(c, "device/d3/settings", {"beep": False})
        assert r.status_code == 200, r.text
        assert next(s for s in r.json()["settings"] if s["id"] == "beep")["value"] is False
        assert store.listing()[0] == {**store.listing()[0], "id": "beep", "value": False}
        assert (None, "POST", "/settings") in sent                 # the change went over plain HTTP, with the proof
        sent.clear()
        opened = SP.post(c, "device/d3/open")                      # D14: no page ticket over plain HTTP
        assert opened.status_code == 503, opened.text
        assert station_client.TEXT_STATION_NO_PIN in opened.text
        assert not [x for x in sent if x[2] == "/ticket"], sent    # no ticket request left, over http or any other way
        # a pinned station is still never called plain: with a certificate told, the same plain listener is refused
        _pair_station(st, fp="ab" * 32, port=srv.server_port)
        assert SP.post(c, "device/d3/settings", {"beep": True}).status_code == 502
    finally:
        srv.shutdown()
        srv.server_close()


@browser
@pytest.mark.parametrize("look,width", [("console", 1280), ("panes", 390)])
@pytest.mark.parametrize("panel,line", [("usb", "Panel: on USB"), ("wifi", "Panel: on Wi-Fi"), (None, None), ("ttyACM0", None)])
def test_the_weigh_stations_detail_says_how_its_panel_is_connected(stub, hub_change, tmp_path, monkeypatch, look, width, panel, line):
    """The station's /state `panel` ("usb" | "wifi" | null) shows as "Panel: on USB" / "Panel: on Wi-Fi", null nothing. A value that is
    neither (an older station's port) stays in the status list as it was."""
    monkeypatch.setitem(STATE, "panel", panel)
    _station_url(stub)
    pairing._write("devices.json", [{"id": "d3", "name": "Bench station", "hash": stub.hash, "paired": 1.0,
                                     "last_seen": 1.0, "expires": 0, "claimed": 1.0, "scope": "station",
                                     "fp": stub.fp, "port": stub.port}])
    page = _drive(hub_change + "#devices", tmp_path, DEVICES_PRELUDE + """
unlock();
await until(() => $$(".coll--paired .coll__item").length, "the rows");
$('[data-action="open"]', $(".coll--paired .coll__item")).click();
await until(() => dlg() && $("form.group", dlg()), "the detail");
await sleep(300);
const b = $("dialog[open] .dialog__body");
return { line: $(".devdetail__panel", dlg()) ? text($(".devdetail__panel", dlg())) : null, status: $$(".kv__row", dlg()).map(text).filter((t) => /^Panel/.test(t)), overflow: b.scrollWidth - b.clientWidth };
""", width, look)
    assert page["line"] == line and page["overflow"] <= 0
    assert [x.replace(" ", "") for x in page["status"]] == ([] if line else (["PanelttyACM0"] if panel else ["Panel" + _T("common_unknown").replace(" ", "")]))
