"""web.printers_app: the Printers tab of the phone web app, over a fake kit API (no printer, no kit server).

Session, LAN, Origin and CSP come from the intake app; these tests pin the printer routes, the SSE status stream,
the camera proxy, the controls (stop needs confirm), usage + re-map, and Web Push (off by default; allow-list)."""
from __future__ import annotations

import asyncio
import copy
import io
import json
import re
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("mcp")

from starlette.testclient import TestClient  # noqa: E402

from spoolwarden import config, modules  # noqa: E402
from spoolwarden.web import app as web_app, auth  # noqa: E402
from spoolwarden.web.slots import SlotError  # noqa: E402

PUBLIC = "https://mcp.example.test/filament"
ORIGIN = "https://mcp.example.test"
BASE = "/filament/intake"
HOME = ("192.168.1.20", 50000)
AWAY = ("203.0.113.9", 50000)
PASS = "correct horse battery"
SERIAL = "0948ZZ0A0000001"
OTHER = "03W00X123456789"
STATIC = Path(__file__).resolve().parent.parent / "spoolwarden" / "web" / "static"

STATUS = {"gcode_state": "RUNNING", "stage": "Printing", "job": "benchy", "percent": 42, "layer": 10,
          "total_layers": 50, "remaining_min": 30, "eta": None, "temps": [{"name": "Nozzle", "cur": 200, "tgt": 220}],
          "ams": [{"unit": 0, "label": "AMS A", "kind": "ams", "type_name": "AMS", "say": [], "slots": [
              {"slot": 0, "label": "A1", "say": [], "type": "PLA", "color_hex": "FF0000", "active": True,
               "present": True, "reading": False,
               "spool": {"id": 7, "name": "Overture PLA Red", "material": "PLA", "color_hex": "FF0000",
                         "remaining_weight": 612.0}}]}],
          "presence": "bits", "notes": [], "hms": [], "light": "off", "updated": 1}


class FakeKit:
    """Stands in for slots.KitApi: records calls, answers from `routes`."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.status = copy.deepcopy(STATUS)
        self.down = False
        self.camera = b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + b"J" * 40000 + b"\r\n"
        self.closed = 0

    def _check(self):
        if self.down:
            raise SlotError("the kit server (https://127.0.0.1:1) is not reachable: refused")

    def get(self, path):
        self._check()
        self.calls.append(("GET", path))
        if path == "/api/printers":
            return {"printers": [
                {"id": SERIAL, "name": "H2D", "model": "O1D", "configured": True, "state": "connected",
                 "camera": {"kind": "hls"}, "summary": None, "ip": "10.0.0.1", "serial": SERIAL},
                {"id": OTHER, "name": "X1", "model": "BL-P001", "configured": False, "state": "not_configured",
                 "camera": {"kind": "mjpeg"}, "summary": None, "ip": "10.0.0.2", "serial": OTHER}]}
        if path in (f"/api/printers/{SERIAL}",):
            return {"printer": {"id": SERIAL, "name": "H2D", "model": "O1D", "state": "connected",
                                "camera": {"kind": "hls"}}, "status": copy.deepcopy(self.status), "hardware": {}}
        if path.startswith(f"/api/printers/{SERIAL}/usage"):
            return {"entries": [{"id": "u1", "at": "2026-11-02T10:00:00", "job": "benchy", "undone": False}]}
        if path == f"/api/printers/{SERIAL}/map":
            return {"state": "none", "step": "", "slots": [], "problems": []}
        raise SlotError("the kit server answered 404")

    def post(self, path, body):
        self._check()
        self.calls.append(("POST", path, body))
        if path == f"/api/printers/{SERIAL}/command":
            return {"ok": True, "reply": {"ok": True, "reply": {"result": "success"}}}
        if path == f"/api/printers/{SERIAL}/map":
            return {"job_id": "j1"}
        if path == "/api/usage/u1/settle":
            return {"entry": {"id": "u1"}}
        if path == "/api/usage/u1/undo":
            return {"entry": {"id": "u1", "undone": True}}
        raise SlotError("the kit server answered 404")

    def raw(self, path):
        self._check()
        self.calls.append(("RAW", path))
        outer = self

        class R(io.BytesIO):
            def close(self):
                outer.closed += 1
                super().close()
        ctype = ("application/vnd.apple.mpegurl" if path.endswith(".m3u8") else
                 "video/mp2t" if path.endswith(".ts") else "multipart/x-mixed-replace; boundary=frame")
        return 200, ctype, R(self.camera)


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    mods = {n: True for n in modules.MODES["server"]}
    mods["web"] = True
    config.save({"modules": mods, "web": {"public_url": PUBLIC, "lan": ["192.168.1.0/24"]}})
    (tmp_path / "etc" / "web_passphrase").write_text(auth.hash_passphrase(PASS) + "\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def kit():
    return FakeKit()


def make_app(env, kit, **web_cfg):
    cfg = config.load()
    cfg["web"] = {**cfg["web"], **web_cfg}
    config.save(cfg)
    from spoolwarden.inventory_client import InventoryClient
    return web_app.build_app(cfg, sm=InventoryClient("http://127.0.0.1:9"), store=auth.Store(web_app.oauth_file()),
                             lockout=auth.Lockout(), kit_api=kit)


@pytest.fixture
def app(env, kit):
    return make_app(env, kit)


def signed(app, who=HOME):
    """A client on the home network (the web app has no sign-in)."""
    return TestClient(app, base_url=ORIGIN, client=who)


P = "/intake/api/printers"
H = {"Origin": ORIGIN}


# ---------- the tab ----------

def test_printers_module_default_on_for_server_mode():
    assert "printers" in modules.MODES["server"]


def test_page_shows_the_tab_with_the_printers_module(app):
    c = signed(app)
    body = c.get("/intake").text
    assert "data-printers='1'" in body and "data-push='0'" in body


def test_page_hides_the_tab_without_the_printers_module(env, kit):
    cfg = config.load()
    cfg["modules"]["printers"] = False
    config.save(cfg)
    c = signed(make_app(env, kit))
    assert "data-printers='0'" in c.get("/intake").text
    assert c.get(P).status_code == 404
    assert c.get(P + f"/{SERIAL}/camera.mjpeg").status_code == 404
    assert "printers.js" not in c.get("/intake").text


def test_csp_adds_only_media_src_self_with_the_printers_tab(app, env, kit):
    from spoolwarden.web import intake
    base = intake.HEADERS["Content-Security-Policy"]
    csp = signed(app).get("/intake").headers["content-security-policy"]
    assert "media-src 'self' blob:;" in csp and "unsafe" not in csp
    assert csp.replace(" media-src 'self' blob:;", "") == base
    assert "default-src 'none'" in csp and "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    cfg = config.load()
    cfg["modules"]["printers"] = False
    config.save(cfg)
    off = signed(make_app(env, kit)).get("/intake").headers["content-security-policy"]
    assert off == base and "media-src" not in off


def test_camera_branches_on_the_kit_kind_in_the_script():
    src = _printers_all()
    for needle in ('"mjpeg"', '"hls"', 'canPlayType("application/vnd.apple.mpegurl")', "playsInline", "autoplay",
                   'removeAttribute("src")', ".load()", "camera/index.m3u8",
                   "globalThis.Hls", "HlsCtor && HlsCtor.isSupported()", "xhr.withCredentials = true",
                   "hls.loadSource(src)", "hls.attachMedia(v)", "g.hls.destroy()", "HlsCtor.Events.ERROR"):
        assert needle in src, needle
    assert "g.camBtn.hidden = !kind" in src      # no kind, no button
    assert '"shared/hls.min.js"' in (STATIC / "sw.js").read_text(encoding="utf-8")


def test_list_carries_the_kit_camera_kind(app):
    c = signed(app)
    assert c.get(P).json()["printers"][0]["camera"] == {"kind": "hls"}


def test_script_never_uses_innerhtml():
    for name in ("app.js", "printers.js"):
        lines = (STATIC / name).read_text(encoding="utf-8").splitlines()
        src = " ".join(ln for ln in lines if not ln.lstrip().startswith("//"))
        assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", src), name


# ---------- access ----------

def test_routes_need_lan_and_origin(app, kit):
    home = signed(app)
    assert TestClient(app, base_url=ORIGIN, client=AWAY).get(P).status_code == 403
    assert TestClient(app, base_url=ORIGIN, client=AWAY).get(P + f"/{SERIAL}/camera.mjpeg").status_code == 403
    r = home.post(P + f"/{SERIAL}/command", json={"action": "pause"})
    assert r.status_code == 403 and r.json()["error"] == "bad origin"
    r = home.post(P + f"/{SERIAL}/command", json={"action": "pause"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert not [x for x in kit.calls if x[0] == "POST"]


def test_bad_serial_is_refused_before_the_kit_is_called(app, kit):
    c = signed(app)
    for bad in ("..%2f..", "a b", "x" * 80):
        assert c.get(P + f"/{bad}/state").status_code in (400, 404)
    assert not kit.calls


# ---------- list + state ----------

def test_printer_list_has_configured_printers_only(app):
    c = signed(app)
    r = c.get(P)
    assert r.status_code == 200
    ps = r.json()["printers"]
    assert [p["id"] for p in ps] == [SERIAL] and ps[0]["name"] == "H2D"
    assert "ip" not in ps[0] and "access_code" not in json.dumps(r.json())


def test_state_returns_units_with_filament(app):
    c = signed(app)
    r = c.get(P + f"/{SERIAL}/state")
    st = r.json()["status"]
    assert r.json()["printer"]["name"] == "H2D"
    assert st["ams"][0]["slots"][0]["spool"]["remaining_weight"] == 612.0


def test_kit_down_is_a_readable_error(app, kit):
    c = signed(app)
    kit.down = True
    r = c.get(P + f"/{SERIAL}/state")
    assert r.status_code == 502 and "not reachable" in r.json()["error"]


# ---------- controls ----------

@pytest.mark.parametrize("action", ["pause", "resume", "light_on", "light_off"])
def test_simple_commands_go_to_the_kit(app, kit, action):
    c = signed(app)
    r = c.post(P + f"/{SERIAL}/command", json={"action": action}, headers=H)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert ("POST", f"/api/printers/{SERIAL}/command", {"action": action}) in kit.calls


def test_stop_needs_confirm(app, kit):
    c = signed(app)
    for body in ({"action": "stop"}, {"action": "stop", "confirm": "yes"}, {"action": "stop", "confirm": False}):
        r = c.post(P + f"/{SERIAL}/command", json=body, headers=H)
        assert r.status_code == 400 and "confirm" in r.json()["error"]
    assert not [x for x in kit.calls if x[0] == "POST"]
    r = c.post(P + f"/{SERIAL}/command", json={"action": "stop", "confirm": True}, headers=H)
    assert r.status_code == 200
    assert ("POST", f"/api/printers/{SERIAL}/command", {"action": "stop"}) in kit.calls


def test_unknown_action_and_bad_body(app, kit):
    c = signed(app)
    assert c.post(P + f"/{SERIAL}/command", json={"action": "format_disk"}, headers=H).status_code == 400
    assert c.post(P + f"/{SERIAL}/command", content=b"nope", headers=H).status_code == 400
    assert not [x for x in kit.calls if x[0] == "POST"]


# ---------- usage + re-map ----------

def test_usage_list_and_undo(app, kit):
    c = signed(app)
    r = c.get(P + f"/{SERIAL}/usage")
    assert r.json()["entries"][0]["id"] == "u1"
    assert ("GET", f"/api/printers/{SERIAL}/usage") in kit.calls
    r = c.post(P + f"/{SERIAL}/usage/u1/undo", headers=H)
    assert r.status_code == 200 and r.json()["entry"]["undone"] is True
    assert c.post(P + f"/{SERIAL}/usage/..%2fx/undo", headers=H).status_code in (400, 404)


def test_usage_settle_passes_the_answer_on_for_this_printers_entries_only(app, kit):
    c = signed(app)
    body = {"taken_off": True, "attempt": 1}
    assert c.post(P + f"/{SERIAL}/usage/u1/settle", json=body, headers=H).json() == {"entry": {"id": "u1"}}
    assert ("POST", "/api/usage/u1/settle", body) in kit.calls
    assert c.post(P + f"/{SERIAL}/usage/u2/settle", json=body, headers=H).status_code == 400
    assert not [x for x in kit.calls if x[:2] == ("POST", "/api/usage/u2/settle")]


def test_remap_calls_the_map_route(app, kit):
    c = signed(app)
    r = c.post(P + f"/{SERIAL}/map", headers=H)
    assert r.status_code == 200 and r.json()["job_id"] == "j1"
    assert ("POST", f"/api/printers/{SERIAL}/map", {}) in kit.calls
    assert c.get(P + f"/{SERIAL}/map").json()["state"] == "none"


# ---------- camera ----------

def test_mjpeg_is_proxied_and_the_upstream_closed(app, kit):
    c = signed(app)
    r = c.get(P + f"/{SERIAL}/camera.mjpeg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("multipart/x-mixed-replace")
    assert r.content == kit.camera and ("RAW", f"/api/printers/{SERIAL}/camera.mjpeg") in kit.calls
    assert kit.closed == 1


def test_hls_names_are_checked(app, kit):
    c = signed(app)
    r = c.get(P + f"/{SERIAL}/camera/index.m3u8")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    assert c.get(P + f"/{SERIAL}/camera/seg00001.ts").headers["content-type"] == "video/mp2t"
    assert c.get(P + f"/{SERIAL}/camera/..%2fstate").status_code in (400, 404)
    assert c.get(P + f"/{SERIAL}/camera/x.txt").status_code == 400


def test_camera_off_the_lan_is_refused(app, kit):
    signed(app)
    assert TestClient(app, base_url=ORIGIN, client=AWAY).get(P + f"/{SERIAL}/camera.mjpeg").status_code == 403
    assert not [x for x in kit.calls if x[0] == "RAW"]


# ---------- SSE ----------

def test_event_stream_polls_pings_and_stops(env, kit):
    from spoolwarden.web import printers_app
    pa = printers_app.PrintersApp(None, kit)
    pa.poll, pa.ping = 0.02, 0.1

    async def run():
        alive = {"v": True}

        async def is_alive():
            return alive["v"]
        out = []
        gen = pa.events(SERIAL, is_alive)
        async for chunk in gen:
            out.append(chunk)
            if len(out) == 1:
                kit.status["percent"] = 43          # a change -> a second data event
            if len(out) >= 4:
                alive["v"] = False
        return out
    out = asyncio.run(run())
    assert out[0].startswith("data: ") and json.loads(out[0][6:])["status"]["percent"] == 42
    assert any(o.startswith("data: ") and json.loads(o[6:])["status"]["percent"] == 43 for o in out[1:])
    assert any(o.startswith(": ping") for o in out)
    polls = len([x for x in kit.calls if x == ("GET", f"/api/printers/{SERIAL}")])
    assert polls >= 2
    after = len(kit.calls)
    asyncio.run(asyncio.sleep(0.15))
    assert len(kit.calls) == after                  # no client, no polling
    assert pa.streams == 0


def test_streams_on_one_printer_share_one_kit_call_per_tick(env, kit):
    from spoolwarden.web import printers_app
    pa = printers_app.PrintersApp(None, kit)
    pa.poll, pa.ping = 0.2, 5

    async def run():
        n = {"i": 0}

        async def alive():
            n["i"] += 1
            return n["i"] <= 6
        return await asyncio.gather(*[_drain(pa.events(SERIAL, alive)) for _ in range(3)])

    async def _drain(gen):
        return [c async for c in gen]
    outs = asyncio.run(run())
    assert all(o and o[0].startswith("data: ") for o in outs)           # every stream got its data
    polls = len([x for x in kit.calls if x == ("GET", f"/api/printers/{SERIAL}")])
    assert polls <= 2, polls                                              # three streams, not three polls per tick


def test_event_stream_throttle_is_one_second_by_default(env, kit):
    from spoolwarden.web import printers_app
    assert printers_app.POLL_SECONDS >= 1.0 and printers_app.PING_SECONDS == 25.0


def test_event_stream_survives_a_kit_outage(env, kit):
    from spoolwarden.web import printers_app
    pa = printers_app.PrintersApp(None, kit)
    pa.poll, pa.ping = 0.01, 5
    kit.down = True

    async def run():
        n = {"i": 0}

        async def alive():
            n["i"] += 1
            return n["i"] < 4
        return [c async for c in pa.events(SERIAL, alive)]
    out = asyncio.run(run())
    assert out and "not reachable" in json.loads(out[0][6:])["error"]


def test_events_route_over_http(env, kit):
    """Real HTTP: the stream starts with a data event, and a closed client ends the server side."""
    import httpx2
    from fakes import readers_fake
    from conftest import free_port
    app = make_app(env, kit)

    async def main(url):
        async with httpx2.AsyncClient(headers={"Host": "mcp.example.test", "X-Forwarded-For": "192.168.1.20"}) as hc:
            async with hc.stream("GET", url + "/intake/api/printers/" + SERIAL + "/events") as s:
                assert s.status_code == 200 and s.headers["content-type"].startswith("text/event-stream")
                async for line in s.aiter_lines():
                    if line.startswith("data: "):
                        return json.loads(line[6:])
    with readers_fake.Served(app) as url:
        ev = asyncio.run(main(url))
    assert ev["status"]["gcode_state"] == "RUNNING"


# ---------- Web Push ----------

def test_push_off_by_default_runs_no_push_code(env, kit):
    sys.modules.pop("spoolwarden.web.push", None)
    app = make_app(env, kit)
    c = signed(app)
    assert "data-push='0'" in c.get("/intake").text
    for path in ("/push/key",):
        assert c.get(P + path).status_code == 404
    assert c.post(P + "/push/subscribe", json={}, headers=H).status_code == 404
    assert "spoolwarden.web.push" not in sys.modules


@pytest.fixture
def pushapp(env, kit, monkeypatch):
    from spoolwarden.web import push
    monkeypatch.setattr(push, "available", lambda: True)
    answer = {"code": 201}

    def fake_sender(info, payload, **kw):                 # no network: the answer is whatever the test sets
        if isinstance(answer["code"], Exception):
            raise answer["code"]
        return answer["code"]
    monkeypatch.setattr(push, "webpush_sender", lambda subject: fake_sender)
    monkeypatch.setattr(push.Feed, "start", lambda self: None)
    app = make_app(env, kit, push=True)
    app.push_answer = answer
    return app


def good_sub(host="fcm.googleapis.com"):
    return {"subscription": {"endpoint": f"https://{host}/fcm/send/abc", "keys": {"p256dh": "k", "auth": "a"}}}


def test_push_subscribe_allow_list(pushapp):
    c = signed(pushapp)
    assert "data-push='1'" in c.get("/intake").text
    key = c.get(P + "/push/key").json()["key"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{80,100}", key)
    for host in ("fcm.googleapis.com", "web.push.apple.com", "updates.push.services.mozilla.com",
                 "wns2.notify.windows.com"):
        assert c.post(P + "/push/subscribe", json=good_sub(host), headers=H).status_code == 200, host
    for host in ("evil.example", "fcm.googleapis.com.evil.example", "169.254.169.254", "notpush.apple.com"):
        r = c.post(P + "/push/subscribe", json=good_sub(host), headers=H)
        assert r.status_code == 400, host
    bad = good_sub()
    bad["subscription"]["endpoint"] = "http://fcm.googleapis.com/x"
    assert c.post(P + "/push/subscribe", json=bad, headers=H).status_code == 400
    nokeys = good_sub()
    nokeys["subscription"]["keys"] = {}
    assert c.post(P + "/push/subscribe", json=nokeys, headers=H).status_code == 400


def test_push_store_unsubscribe_and_file_mode(pushapp, env):
    c = signed(pushapp)
    c.post(P + "/push/subscribe", json=good_sub(), headers=H)
    f = config.paths().web / "push.xml"
    assert f.exists() and "fcm.googleapis.com" in f.read_text()
    if sys.platform != "win32":
        assert (f.stat().st_mode & 0o777) == 0o600
    c.post(P + "/push/unsubscribe", json=good_sub(), headers=H)
    assert "<sub " not in f.read_text()


def test_push_only_the_phone_itself_removes_or_replaces_its_subscription(pushapp, env):
    c = signed(pushapp)
    assert c.post(P + "/push/subscribe", json=good_sub(), headers=H).status_code == 200
    f = config.paths().web / "push.xml"
    before = f.read_bytes()
    other = good_sub()
    other["subscription"]["keys"] = {"p256dh": "k2", "auth": "a2"}
    old_page = {"endpoint": good_sub()["subscription"]["endpoint"]}    # a cached page sends the endpoint alone
    for body in (old_page, other):
        r = c.post(P + "/push/unsubscribe", json=body, headers=H)
        assert r.status_code == 200 and r.json() == {"ok": True}
        assert f.read_bytes() == before
    r = c.post(P + "/push/subscribe", json=other, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "Subscription is unavailable."
    assert f.read_bytes() == before


def test_push_send_drops_dead_subscriptions(env):
    from spoolwarden.web import push
    sent, store = [], push.Store(config.paths().web / "push.xml")
    store.add({"endpoint": "https://fcm.googleapis.com/a", "keys": {"p256dh": "k", "auth": "a"}})
    store.add({"endpoint": "https://fcm.googleapis.com/dead", "keys": {"p256dh": "k", "auth": "a"}})

    def fake(info, payload, **kw):
        sent.append((info["endpoint"], json.loads(payload)["title"]))
        return 410 if info["endpoint"].endswith("dead") else 201
    push.send_all(store, "Print finished", "benchy", "job", sender=fake)
    assert len(sent) == 2 and sent[0][1] == "Print finished"
    assert list(store.subs()) == ["https://fcm.googleapis.com/a"]


# ---------- KitApi.raw / status ----------

def test_kitapi_raw_streams_and_errors_carry_the_http_status(env, monkeypatch):
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route
    from fakes import readers_fake
    from conftest import free_port
    from spoolwarden.web import slots

    async def cam(request):
        assert request.headers["authorization"] == "Bearer tok"
        return Response(b"frame-bytes", media_type="multipart/x-mixed-replace; boundary=frame")

    async def gone(request):
        return JSONResponse({"error": "not_found", "message": "no such printer"}, 404)
    app = Starlette(routes=[Route("/api/printers/a/camera.mjpeg", cam), Route("/api/printers/b", gone)])
    monkeypatch.setattr(slots.KitApi, "_token", lambda self: "tok")
    with readers_fake.Served(app) as url:
        kit = slots.KitApi(base_url=url)
        status, ctype, r = kit.raw("/api/printers/a/camera.mjpeg")
        try:
            assert status == 200 and ctype == "multipart/x-mixed-replace" and r.read() == b"frame-bytes"
        finally:
            r.close()
        for call in (lambda: kit.get("/api/printers/b"), lambda: kit.raw("/api/printers/b")):
            with pytest.raises(slots.SlotError) as ei:
                call()
            assert ei.value.http == 404 and ei.value.code == "not_found" and "no such printer" in str(ei.value)
    with pytest.raises(slots.SlotError) as ei:
        slots.KitApi(base_url="http://127.0.0.1:1").raw("/x")
    assert ei.value.http is None and ei.value.code == "unreachable"


# ---------- review round 1 ----------

class _Req:
    def __init__(self, serial=SERIAL, **path):
        self.path_params = {"id": serial, **path}

    async def is_disconnected(self):
        return False


def test_camera_counter_cannot_leak_when_the_response_is_never_sent(env, kit):
    import gc
    from spoolwarden.web import printers_app
    pa = printers_app.PrintersApp(None, kit)

    async def open_one():
        return await pa.mjpeg(_Req())
    resp = asyncio.run(open_one())
    assert pa.cameras == 1 and kit.closed == 0
    del resp                                  # never started, never iterated
    gc.collect()
    assert pa.cameras == 0 and kit.closed == 1


def test_camera_counter_released_after_serving_and_on_open_failure(env, kit):
    from spoolwarden.web import printers_app
    pa = printers_app.PrintersApp(None, kit)

    async def serve():
        resp = await pa.mjpeg(_Req())
        sent = []

        async def receive():
            return {"type": "http.disconnect"}

        async def send(m):
            sent.append(m)
        await resp({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    asyncio.run(serve())
    assert pa.cameras == 0 and kit.closed == 1
    kit.down = True
    with pytest.raises(SlotError):
        asyncio.run(pa.mjpeg(_Req()))
    assert pa.cameras == 0


def test_over_the_stream_cap_the_phone_gets_a_message(env, kit):
    from spoolwarden.web import printers_app
    pa = printers_app.PrintersApp(None, kit)
    pa.streams = printers_app.MAX_STREAMS
    r = asyncio.run(pa.events_route(_Req()))
    text = r.body.decode()
    assert text.startswith("retry: 30000") and "Too many phones and tabs are watching the printers" in text and not kit.calls


def test_hls_relay_passes_the_kit_error_through(app, kit):
    c = signed(app)

    def boom(path):
        raise SlotError("the camera stream did not start; check that LAN mode liveview is enabled", http=503)
    kit.raw = boom
    r = c.get(P + f"/{SERIAL}/camera/index.m3u8")
    assert r.status_code == 503 and "liveview" in r.json()["error"]
    r = c.get(P + f"/{SERIAL}/camera.mjpeg")
    assert r.status_code == 503


def test_stream_count_returns_to_zero_when_the_client_closes(env, kit, monkeypatch):
    import httpx2
    from spoolwarden.web import printers_app
    from fakes import readers_fake
    from conftest import free_port
    seen = []
    orig = printers_app.PrintersApp.__init__

    def spy(self, *a, **k):
        orig(self, *a, **k)
        self.poll = 0.05
        seen.append(self)
    monkeypatch.setattr(printers_app.PrintersApp, "__init__", spy)
    app = make_app(env, kit)

    async def main(url):
        async with httpx2.AsyncClient(headers={"Host": "mcp.example.test", "X-Forwarded-For": "192.168.1.20"}) as hc:
            async with hc.stream("GET", url + f"/intake/api/printers/{SERIAL}/events") as s:
                async for line in s.aiter_lines():
                    if line.startswith("data: "):
                        break
                assert seen[0].streams == 1
        for _ in range(100):
            if seen[0].streams == 0:
                return True
            await asyncio.sleep(0.05)
        return False
    with readers_fake.Served(app) as url:
        assert asyncio.run(main(url)) is True
        n = len(kit.calls)
        asyncio.run(asyncio.sleep(0.3))
        assert len(kit.calls) <= n + 1           # polling stopped with the client


def test_print_error_in_the_kit_status():
    from spoolwarden.bridge import status
    assert status.summarize({"print_error": 0x0300_4001}, [])["print_error"] == "0300_4001"
    assert status.summarize({}, [])["print_error"] == ""


def test_push_unavailable_is_said_at_key_and_test(pushapp, monkeypatch):
    from spoolwarden.web import push
    monkeypatch.setattr(push, "available", lambda: False)
    c = signed(pushapp)
    for r in (c.get(P + "/push/key"), c.post(P + "/push/test", headers=H)):
        assert r.status_code == 400 and "pywebpush is not installed" in r.json()["error"]


def test_push_install_hint_names_the_dist_that_has_the_push_extra():
    """The hint and the user guide name the dist whose pyproject defines the `push` extra."""
    import tomllib
    from spoolwarden.web import push
    server = Path(__file__).resolve().parent.parent
    project = tomllib.loads((server / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert "push" in project["optional-dependencies"]
    hint = f"pip install '{project['name']}[push]'"
    assert hint in push.NOT_INSTALLED
    assert hint in (server.parent / "docs" / "user-guide.md").read_text(encoding="utf-8")


def test_push_caps_subscriptions_and_rate_limits_test(pushapp, env):
    c = signed(pushapp)
    for i in range(10):
        s = good_sub()
        s["subscription"]["endpoint"] = f"https://fcm.googleapis.com/fcm/send/{i}"
        assert c.post(P + "/push/subscribe", json=s, headers=H).status_code == 200
    s = good_sub()
    s["subscription"]["endpoint"] = "https://fcm.googleapis.com/fcm/send/extra"
    r = c.post(P + "/push/subscribe", json=s, headers=H)
    assert r.status_code == 400 and "too many" in r.json()["error"]
    s["subscription"]["endpoint"] = "https://fcm.googleapis.com/fcm/send/3"      # an existing one may refresh
    assert c.post(P + "/push/subscribe", json=s, headers=H).status_code == 200
    assert c.post(P + "/push/test", headers=H).status_code == 200
    r = c.post(P + "/push/test", headers=H)
    assert r.status_code == 400 and "wait" in r.json()["error"]


def test_push_test_says_when_the_push_service_cannot_be_reached(pushapp, monkeypatch):
    from spoolwarden.web import push
    monkeypatch.setattr(push, "TEST_EVERY", 0.0)
    c = signed(pushapp)
    assert c.post(P + "/push/subscribe", json=good_sub(), headers=H).status_code == 200
    r = c.post(P + "/push/test", headers=H)
    assert r.status_code == 200 and r.json()["sent"] == 1
    pushapp.push_answer["code"] = ConnectionError("blocked")
    r = c.post(P + "/push/test", headers=H)
    assert r.status_code == 400 and "cannot reach fcm.googleapis.com" in r.json()["error"]
    assert "network limits" in r.json()["error"]
    pushapp.push_answer["code"] = 403
    r = c.post(P + "/push/test", headers=H)
    assert r.status_code == 400 and "fcm.googleapis.com answered 403" in r.json()["error"]


def test_push_test_says_when_every_subscription_is_gone(pushapp, monkeypatch):
    from spoolwarden.web import push
    monkeypatch.setattr(push, "TEST_EVERY", 0.0)
    c = signed(pushapp)
    assert c.post(P + "/push/subscribe", json=good_sub(), headers=H).status_code == 200
    pushapp.push_answer["code"] = 410
    r = c.post(P + "/push/test", headers=H)
    assert r.status_code == 400 and "1 subscription(s) no longer exist" in r.json()["error"]


def test_push_test_refuses_with_409_when_no_subscriptions_and_reports_partial_failures(pushapp, monkeypatch):
    from spoolwarden.web import push
    c = signed(pushapp)
    r = c.post(P + "/push/test", headers=H)
    assert r.status_code == 409 and r.json()["code"] == "no_subscriptions"
    # A 409 for 0 subscriptions must not trip the 30 s rate limit once a phone subscribes.
    s1 = good_sub()
    s1["subscription"]["endpoint"] = "https://fcm.googleapis.com/fcm/send/ok"
    s2 = good_sub()
    s2["subscription"]["endpoint"] = "https://fcm.googleapis.com/fcm/send/fail"
    assert c.post(P + "/push/subscribe", json=s1, headers=H).status_code == 200
    assert c.post(P + "/push/subscribe", json=s2, headers=H).status_code == 200
    monkeypatch.setattr(push, "send_all", lambda *a, **k: {
        "sent": 1, "failed": [{"endpoint": s2["subscription"]["endpoint"], "code": 502}], "removed": 0})
    r = c.post(P + "/push/test", headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["sent"] == 1 and body["failed_count"] == 1 and len(body["failed"]) == 1


def _two_subs_and_a_clock(monkeypatch):
    """A store with two subscriptions and a fake clock (patched into push) that moves only when told to."""
    import types
    from spoolwarden.web import push
    store = push.Store(config.paths().web / "push.xml")
    for n in "ab":
        store.add({"endpoint": f"https://fcm.googleapis.com/{n}", "keys": {"p256dh": "k", "auth": "a"}})
    now = [100.0]
    monkeypatch.setattr(push, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    return store, now


def test_push_send_all_stops_trying_after_its_budget(env, monkeypatch):
    from spoolwarden.web import push
    store, now = _two_subs_and_a_clock(monkeypatch)
    tried = []

    def slow(info, payload, **kw):
        tried.append(info["endpoint"])
        now[0] += 5.0
        return 201
    r = push.send_all(store, "t", "b", "x", sender=slow, budget=1.0)
    assert len(tried) == 1 and r["sent"] == 1 and "not tried" in r["failed"][0]


def test_push_send_all_tries_one_subscription_even_when_the_budget_is_spent(env, monkeypatch):
    from spoolwarden.web import push
    store, now = _two_subs_and_a_clock(monkeypatch)
    tried = []

    def sender(info, payload, **kw):
        tried.append(info["endpoint"])
        now[0] += 1.0
        return 201
    r = push.send_all(store, "t", "b", "x", sender=sender, budget=-1.0)
    assert len(tried) == 1 and r["sent"] == 1 and "not tried" in r["failed"][0]


def test_push_send_all_budget_starts_after_the_subscriptions_are_read(env, monkeypatch):
    from spoolwarden.web import push
    store, now = _two_subs_and_a_clock(monkeypatch)
    tried, real_subs = [], store.subs

    def late_subs():
        subs = real_subs()
        now[0] += 5.0       # reading the file took longer than the whole budget
        return subs

    monkeypatch.setattr(store, "subs", late_subs)
    r = push.send_all(store, "t", "b", "x", sender=lambda info, payload, **kw: tried.append(1) or 201, budget=1.0)
    assert len(tried) == 2 and r["sent"] == 2 and not r["failed"]


def test_service_worker_is_behind_the_lan_guard(pushapp):
    assert TestClient(pushapp, base_url=ORIGIN, client=AWAY).get("/intake/sw.js").status_code == 403
    r = signed(pushapp).get("/intake/sw.js")
    assert r.status_code == 200 and "showNotification" in r.text


def test_service_worker_is_served_with_print_alerts_off(app):
    assert TestClient(app, base_url=ORIGIN, client=AWAY).get("/intake/sw.js").status_code == 403
    r = signed(app).get("/intake/sw.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/javascript")
    assert "caches.open" in r.text and "__VERSION__" not in r.text and "fk-shell-" in r.text
    assert signed(app).get(P + "/push/key").status_code == 404      # the push routes stay absent


def test_service_worker_is_served_with_the_printers_module_off(env, kit):
    cfg = config.load()
    cfg["modules"]["printers"] = False
    config.save(cfg)
    app = make_app(env, kit)                                         # print alerts off too
    assert "data-printers='1'" not in signed(app).get("/intake").text
    assert TestClient(app, base_url=ORIGIN, client=AWAY).get("/intake/sw.js").status_code == 403
    r = signed(app).get("/intake/sw.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/javascript")
    assert "fk-shell-" in r.text and "__VERSION__" not in r.text


def test_service_worker_shell_follows_its_scope_under_the_public_path(app):
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    page = signed(app).get("/intake").text
    assert f"data-base='{BASE}'" in page
    sw = signed(app).get("/intake/sw.js").text
    script = ("const vm = require('vm'); const ctx = vm.createContext({self: {registration: {scope: process.argv[2]},"
              " addEventListener() {}, location: {origin: 'x'}}, URL, caches: {}});"
              " vm.runInContext(process.argv[1], ctx); console.log(vm.runInContext('JSON.stringify(SHELL)', ctx));")
    for scope, base in ((ORIGIN + BASE + "/", BASE), ("https://hub.test/intake/", "/intake")):
        out = subprocess.run([node, "-e", script, sw, scope], capture_output=True, encoding="utf-8", check=True).stdout
        shell = json.loads(out)
        assert shell[0] == base and f"{base}/app.js" in shell and f"{base}/shared/tokens.css" in shell
        assert all(u == base or u.startswith(base + "/") for u in shell)
    assert f"{BASE}/app.js" in page and f"{BASE}/shared/tokens.css" in page      # the page links what the scope lists


def test_service_worker_may_claim_the_page_at_the_app_path(app):
    """The page is <base> (no slash); a worker at <base>/sw.js may claim only <base>/ unless the header allows <base>."""
    page = signed(app).get("/intake").text
    assert f"data-base='{BASE}'" in page
    assert signed(app).get("/intake/sw.js").headers["service-worker-allowed"] == BASE


def test_service_worker_caches_the_shell_and_never_the_api():
    src = (Path(web_app.__file__).parent / "static" / "sw.js").read_text(encoding="utf-8")
    listed = re.search(r"const SHELL = \[(.*?)\];", src, re.S).group(1)
    assert "api" not in listed.replace("app.", "") and '"app.js"' in listed and "BASE" in listed
    # no API path in the code (comments aside) but the texts of a language, kept for offline
    assert re.findall(r'"[^"\n]*/api[^"\n]*"', re.sub(r"//[^\n]*", "", src)) == ['"/api/strings/"']


# ---------- load / unload (queue item 4: the Android app's slot actions, through the kit API) ----------

LOAD_PLAN = {"spool": {"id": 9, "name": "Acme PLA Black", "location": "Rack 1"},
             "slot": {"label": "A2", "ams_id": 0, "tray_id": 1, "location": "H2D – AMS A2"},
             "preset": {"name": "Acme PLA Black @H2D"}, "dry_run": True, "moved_back": [], "confirmed": False,
             "problems": [], "nozzle_mm": 0.4, "nozzle_assumed": False}


class SlotKit(FakeKit):
    """FakeKit that also answers the kit's load/unload routes; `refuse` = the SlotError the kit answers with."""

    def __init__(self):
        super().__init__()
        self.refuse = None

    def post(self, path, body):
        if "/slots/" in path:
            self._check()
            self.calls.append(("POST", path, body))
            if self.refuse is not None:
                raise self.refuse
            if path.endswith("/load"):
                return {**LOAD_PLAN, "dry_run": body["dry_run"], "confirmed": None if body["dry_run"] else True}
            return {"spool": {"id": 7, "name": "Overture PLA Red"}, "slot": {"label": "A1"},
                    "dry_run": body["dry_run"], "moved_back": [{"id": 7, "location": "Rack 1"}],
                    "location": "Rack 1"}
        return super().post(path, body)


@pytest.fixture
def slotkit():
    return SlotKit()


@pytest.fixture
def slotapp(env, slotkit):
    return make_app(env, slotkit)


def test_load_is_a_dry_run_unless_said_otherwise(slotapp, slotkit):
    c = signed(slotapp)
    r = c.post(P + f"/{SERIAL}/slots/A2/load", json={"spool_id": 9}, headers=H)
    assert r.status_code == 200 and r.json()["dry_run"] is True
    assert ("POST", f"/api/printers/{SERIAL}/slots/A2/load", {"spool_id": 9, "dry_run": True}) in slotkit.calls
    r = c.post(P + f"/{SERIAL}/slots/A2/load", json={"spool_id": 9, "dry_run": False}, headers=H)
    assert r.status_code == 200 and r.json()["confirmed"] is True
    assert ("POST", f"/api/printers/{SERIAL}/slots/A2/load", {"spool_id": 9, "dry_run": False}) in slotkit.calls


def test_unload_goes_to_the_kit(slotapp, slotkit):
    c = signed(slotapp)
    r = c.post(P + f"/{SERIAL}/slots/A1/unload", json={}, headers=H)
    assert r.status_code == 200 and r.json()["location"] == "Rack 1"
    assert ("POST", f"/api/printers/{SERIAL}/slots/A1/unload", {"dry_run": True}) in slotkit.calls
    c.post(P + f"/{SERIAL}/slots/A1/unload", json={"dry_run": False}, headers=H)
    assert ("POST", f"/api/printers/{SERIAL}/slots/A1/unload", {"dry_run": False}) in slotkit.calls


@pytest.mark.parametrize("body", [{}, {"spool_id": "9"}, {"spool_id": True}, {"spool_id": 9.5},
                                  {"spool_id": 9, "dry_run": "no"}])
def test_load_checks_its_body_before_the_kit(slotapp, slotkit, body):
    c = signed(slotapp)
    r = c.post(P + f"/{SERIAL}/slots/A2/load", json=body, headers=H)
    assert r.status_code == 400
    assert not [x for x in slotkit.calls if x[0] == "POST"]


def test_bad_slot_labels_are_refused_before_the_kit(slotapp, slotkit):
    c = signed(slotapp)
    for bad in ("A%231", "..", "x" * 40, "A 1"):
        r = c.post(P + f"/{SERIAL}/slots/{bad}/unload", json={}, headers=H)
        assert r.status_code in (400, 404), bad
    assert not [x for x in slotkit.calls if x[0] == "POST"]


def test_load_and_unload_need_lan_and_origin(slotapp, slotkit):
    away = TestClient(slotapp, base_url=ORIGIN, client=AWAY)
    assert away.post(P + f"/{SERIAL}/slots/A2/load", json={"spool_id": 9}, headers=H).status_code == 403
    home = signed(slotapp)
    r = home.post(P + f"/{SERIAL}/slots/A2/load", json={"spool_id": 9})
    assert r.status_code == 403 and r.json()["error"] == "bad origin"
    r = home.post(P + f"/{SERIAL}/slots/A1/unload", json={}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert not [x for x in slotkit.calls if x[0] == "POST"]


@pytest.mark.parametrize("code,status,needle", [
    ("slot_in_use", 409, "feeds the print that is running"),
    ("printer_offline", 409, "The printer is offline"),
    ("no_preset", 409, "No Slicer preset for this filament on this printer yet"),
    ("already_running", 409, "Slot mapping or a load is in progress"),
    ("needs_developer_mode", 409, "Developer Mode"),
    ("cert_changed", 409, "certificate changed"),
])
def test_load_refusals_read_as_the_android_app_says_them(slotapp, slotkit, code, status, needle):
    slotkit.refuse = SlotError("raw kit text", code=code, http=status)
    r = signed(slotapp).post(P + f"/{SERIAL}/slots/A2/load", json={"spool_id": 9}, headers=H)
    assert r.status_code == status and needle in r.json()["error"] and r.json()["code"] == code


def test_a_not_found_refusal_keeps_the_kits_own_words(slotapp, slotkit):
    slotkit.refuse = SlotError("no slot 'Z9'", code="not_found", http=404)
    r = signed(slotapp).post(P + f"/{SERIAL}/slots/Z9/unload", json={}, headers=H)
    assert r.status_code == 404 and r.json()["error"] == "no slot 'Z9'"


def test_tagged_names_the_last_tapped_spool(slotapp, monkeypatch):
    from spoolwarden.web import mcp_tools
    monkeypatch.setattr(mcp_tools.Tools, "tag_state", lambda self: {
        "nfc_id": "04AABBCCDD", "spool": {"id": 9, "vendor": "Acme", "name": "PLA Black", "location": "Rack 1",
                                          "remaining_g": 800, "extra": {"x": 1}}, "near": [], "text": "t"})
    r = signed(slotapp).get(P + "/tagged")
    assert r.status_code == 200
    assert r.json() == {"nfc_id": "04AABBCCDD", "spool": {"id": 9, "vendor": "Acme", "name": "PLA Black",
                                                         "location": "Rack 1", "remaining_g": 800}}


def test_script_has_the_load_and_unload_flows():
    src = _printers_all()
    for needle in ("/slots/", "/load", "/unload", "dry_run: false", "printer_unload_title", "find?q=", "pj(\"tagged\")"):
        assert needle in src, needle


def test_script_reruns_a_dry_run_asked_for_while_another_ran():
    """Picking spool B while A's dry run is in flight queues B's (dryAgain), run when A's call ends, instead
    of leaving an empty plan and a disabled Load button (in the Load sheet; the busy flag is the printer page's)."""
    src = _printers_all()
    assert "if (g.slotBusy) { if (dry) dryAgain = true; return; }" in src
    assert "if (dryAgain && dlg.isConnected) { dryAgain = false; doLoad(true); }" in src
    assert src.count("g.slotBusy = false;") == 4 and "slotDone" not in src      # the page's start, the load's finally, the unload's and the clear's


def test_the_report_route_asks_the_kit_and_needs_lan_and_origin(app, kit):
    with TestClient(app, base_url=ORIGIN, client=HOME) as c:
        c.post(P + f"/{SERIAL}/report", headers=H)
        assert ("POST", f"/api/printers/{SERIAL}/report", {}) in kit.calls
        assert c.post(P + f"/{SERIAL}/report").status_code == 403       # no Origin


# ---------- Map by loading filament (interface parity, 2026-11-10: the setup page and Android had it) ----------

def test_manual_map_steps_go_to_the_kit_with_only_their_keys(app, kit):
    with TestClient(app, base_url=ORIGIN, client=HOME) as c:
        c.post(P + f"/{SERIAL}/manual-map/start", headers=H, json={})
        c.post(P + f"/{SERIAL}/manual-map/confirm", headers=H,
               json={"session": "s1", "position": "A2", "reported": {"ams_id": 0, "tray_id": 1}, "nozzle": None,
                     "by_hand": False, "path": "/api/pair"})
        c.post(P + f"/{SERIAL}/manual-map/offer", headers=H, json={"share": True})
        c.get(P + f"/{SERIAL}/manual-map")
    assert ("POST", f"/api/printers/{SERIAL}/manual-map/start", {}) in kit.calls
    assert ("POST", f"/api/printers/{SERIAL}/manual-map/confirm",
            {"session": "s1", "position": "A2", "reported": {"ams_id": 0, "tray_id": 1}, "nozzle": None,
             "by_hand": False}) in kit.calls
    assert ("POST", f"/api/printers/{SERIAL}/manual-map/offer", {"share": True}) in kit.calls
    assert ("GET", f"/api/printers/{SERIAL}/manual-map") in kit.calls


def test_manual_map_refuses_another_step_and_a_post_without_origin(app, kit):
    with TestClient(app, base_url=ORIGIN, client=HOME) as c:
        assert c.post(P + f"/{SERIAL}/manual-map/pair", headers=H, json={}).status_code == 400
        assert c.post(P + f"/{SERIAL}/manual-map/start", json={}).status_code == 403
    assert not [x for x in kit.calls if "manual-map" in x[1]]


def test_the_printers_tab_offers_map_by_loading_filament():
    text = (STATIC / "printers-mapping.js").read_text(encoding="utf-8")
    # while a mapping runs the button is aria-disabled with its reason beside it, not natively disabled
    assert 'SW.btn(t("printers_map_loading"), { action: "map-by-loading", run: () => openManual(ctx, byLoad) })' in text
    assert 'disabled(byLoad, running ? t("printers_map_running_reason") : null);' in text
    for step in ("start", "confirm", "skip", "stop", "offer"):
        assert f'"{step}"' in text


# ---------- Manage printers (interface parity gap 3: add, edit, forget from the phone web app) ----------

class ManagingKit(FakeKit):
    def get(self, path):
        if path == "/api/printers":
            self.calls.append(("GET", path))
            return {"printers": [
                {"id": SERIAL, "name": "H2D", "model": "O1D", "model_name": "H2D", "family": "bambu", "ip": "10.0.0.1",
                 "configured": True, "state": "connected", "access_code": "LEAK", "camera": {"kind": "hls"},
                 "pinned": True, "cert_fp": "LEAK"},
                {"id": "sv08-max", "name": "SV08", "family": "klipper", "host": "10.0.0.3", "configured": True,
                 "state": "connected", "api_key": "LEAK"}]}
        return super().get(path)

    def post(self, path, body):
        if path == "/api/printers":
            self.calls.append(("POST", path, body))
            return {"printer": {"id": body.get("serial", "x"), "name": body.get("name"), "configured": True,
                                "access_code": "LEAK"}}
        return super().post(path, body)

    def patch(self, path, body):
        self.calls.append(("PATCH", path, body))
        return {"printer": {"id": "sv08-max", "name": body.get("name"), "api_key": "LEAK"}, "changed": sorted(body),
                "note": "a note"}

    def delete(self, path):
        self.calls.append(("DELETE", path))
        return {"ok": True, "id": path.rsplit("/", 1)[-1]}


@pytest.fixture
def managing(env):
    """The web module's page at its public address, with "Allow printer changes from the public address" on."""
    kit = ManagingKit()
    return make_app(env, kit, printer_changes=True), kit


def test_manage_lists_every_printer_without_secrets(managing):
    app, kit = managing
    with TestClient(app, base_url=ORIGIN, client=HOME) as c:
        r = c.get(P + "/manage")
    assert r.status_code == 200 and "LEAK" not in r.text
    assert [p["id"] for p in r.json()["printers"]] == [SERIAL, "sv08-max"]
    assert r.json()["printers"][1]["host"] == "10.0.0.3" and r.json()["printers"][0]["pinned"] is True


def test_add_edit_and_forget_go_to_the_kit_with_only_their_keys(managing):
    app, kit = managing
    with TestClient(app, base_url=ORIGIN, client=HOME) as c:
        r = c.post(P + "/add", headers=H, json={"serial": SERIAL, "access_code": "12345678", "name": "H2D",
                                                 "configured": True})
        assert r.status_code == 200 and "LEAK" not in r.text
        r = c.post(P + "/sv08-max/edit", headers=H, json={"name": "Big", "api_key": "k", "family": "bambu"})
        assert r.status_code == 200 and "LEAK" not in r.text and r.json()["note"] == "a note"
        assert c.post(P + "/sv08-max/forget", headers=H, json={}).json() == {"ok": True, "id": "sv08-max"}
    assert ("POST", "/api/printers", {"serial": SERIAL, "access_code": "12345678", "name": "H2D"}) in kit.calls
    assert ("PATCH", "/api/printers/sv08-max", {"name": "Big", "api_key": "k"}) in kit.calls
    assert ("DELETE", "/api/printers/sv08-max") in kit.calls


def test_the_klipper_listeners_note_passes_through_add_edit_and_forget_and_is_shown(managing, monkeypatch):
    app, kit = managing
    note = "The Klipper compatibility listener admits this printer now."
    screen = "#inventory/klipper"        # the console screen the Hub names when it could not change the listener itself
    monkeypatch.setattr(kit, "post", lambda path, body: {"printer": {"id": "voron", "name": "Voron"}, "listener": note, "console_path": screen})
    monkeypatch.setattr(kit, "patch", lambda path, body: {"printer": {"id": "voron", "name": "Voron"}, "changed": ["address"], "listener": note, "console_path": screen})
    monkeypatch.setattr(kit, "delete", lambda path: {"ok": True, "id": "voron", "listener": note, "console_path": screen})
    with TestClient(app, base_url=ORIGIN, client=HOME) as c:
        added = c.post(P + "/add", headers=H, json={"family": "klipper", "host": "voron.local", "name": "Voron"})
        assert added.json()["listener"] == note and added.json()["console_path"] == screen and added.json()["printer"]["id"] == "voron"
        edited = c.post(P + "/voron/edit", headers=H, json={"address": "voron2.local"})
        assert edited.json()["listener"] == note and edited.json()["console_path"] == screen
        gone = c.post(P + "/voron/forget", headers=H, json={}).json()
        assert gone["listener"] == note and gone["console_path"] == screen
    for name in ("printers-add.js", "printers-mapping.js"):
        assert "listenerToast(" in (STATIC / name).read_text(encoding="utf-8")        # the note is shown beside the add, the edit and the forget
    assert 't("printers_listener_note"' in (STATIC / "printers-helpers.js").read_text(encoding="utf-8")


@pytest.mark.parametrize("hub_page, path, action", [("https://hub.test/setup/", "#inventory/klipper", True), ("", "#inventory/klipper", False),
                                                    ("https://hub.test/setup/", None, False)])
def test_the_listener_toast_opens_the_consoles_klipper_screen_only_when_the_hub_names_it_and_its_page_is_reachable(hub_page, path, action):
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    helpers = (STATIC / "printers-helpers.js").read_text(encoding="utf-8")
    fn = helpers[helpers.index("export function listenerToast("):helpers.index("export const lineNodes")].replace("export ", "", 1)
    harness = f"""
const HUB_PAGE = {json.dumps(hub_page)}, t = (key) => key, toasts = [], location = {{ href: "" }};
const SW = {{ toast: (text, kind, o) => toasts.push({{ text, kind, o }}) }};
{fn}
listenerToast({{ listener: "the note", console_path: {json.dumps(path)} }});
listenerToast({{}});
const o = toasts[0].o;
if (o.action) o.action.run();
console.log(JSON.stringify({{ count: toasts.length, text: toasts[0].text, label: o.action ? o.action.label : null, href: location.href }}));
"""
    out = json.loads(subprocess.run([node, "-e", harness], capture_output=True, encoding="utf-8", check=True).stdout)
    assert out["count"] == 1 and out["text"] == "printers_listener_note"        # a change without a note says nothing
    assert (out["label"], out["href"]) == (("inv_open_console", hub_page + path) if action else (None, ""))


def test_scan_test_and_clear_pass_to_the_kit_with_only_their_keys(managing):
    """the guided add's Klipper search and test, and Clear slot, are twins of the kit's routes."""
    app, kit = managing
    with TestClient(app, base_url=ORIGIN, client=HOME) as c:
        c.post(P + "/scan", headers=H, json={"subnet": "10.9.9.0/24"})
        c.post(P + "/test", headers=H, json={"family": "klipper", "host": "voron.local", "port": 7125, "api_key": "k", "serial": "x"})
        c.post(P + f"/{SERIAL}/slots/A1/clear", headers=H, json={})
        c.post(P + f"/{SERIAL}/slots/A1/clear", headers=H, json={"dry_run": False})
    posts = [x for x in kit.calls if x[0] == "POST"]
    assert ("POST", "/api/printers/scan", {}) in posts                      # no subnet: the kit's own /24
    assert ("POST", "/api/printers/test", {"family": "klipper", "host": "voron.local", "port": 7125, "api_key": "k"}) in posts
    assert ("POST", f"/api/printers/{SERIAL}/slots/A1/clear", {"dry_run": True}) in posts
    assert ("POST", f"/api/printers/{SERIAL}/slots/A1/clear", {"dry_run": False}) in posts


def test_scan_and_test_need_the_pages_origin_the_home_network_and_the_changes_switch(managing, env):
    app, kit = managing
    with TestClient(app, base_url=ORIGIN, client=HOME) as c:
        assert c.post(P + "/scan", json={}).status_code == 403 and c.post(P + "/test", json={"host": "x"}).status_code == 403
    off = make_app(env, ManagingKit(), printer_changes=False)
    with TestClient(off, base_url=ORIGIN, client=HOME) as c:
        assert c.post(P + "/scan", headers=H, json={}).status_code == 403 and c.post(P + "/test", headers=H, json={"host": "x"}).status_code == 403
    assert not [x for x in kit.calls if x[0] == "POST"]


def test_clear_checks_its_slot_label_and_flag_before_the_kit(slotapp, slotkit):
    c = signed(slotapp)
    assert c.post(P + f"/{SERIAL}/slots/A%231/clear", json={}, headers=H).status_code in (400, 404)
    assert c.post(P + f"/{SERIAL}/slots/A1/clear", json={"dry_run": "no"}, headers=H).status_code == 400
    assert not [x for x in slotkit.calls if x[0] == "POST"]
    assert signed(slotapp).post(P + f"/{SERIAL}/slots/A1/clear", json={}).status_code == 403          # a change needs the page's own origin


def _printers_src() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(STATIC.glob("printers*.js")))


def test_the_guided_add_and_clear_slot_are_in_the_script():
    """the guided sheet's steps and its calls, and Clear slot beside Unload with a dry run before the sheet."""
    text = _printers_src()
    for words in ("function guidedAdd(", 'pj("scan", {})', 'pj("test", {', 'pj("add", sent)', "/clear`, { dry_run: true }", "/clear`, { dry_run: false }",
                  'action: "clear-slot"', 't("printer_guided_map_title")'):
        assert words in text, words
    assert "addBambuSheet" not in text and "addKlipperSheet" not in text


def test_a_field_the_kit_names_reaches_the_printers_tab(managing, monkeypatch):
    """the kit's `field` (api.py) travels through the web unit's answer to the page."""
    from spoolwarden.web.slots import SlotError
    app, kit = managing

    def refuse(path, body):
        raise SlotError("access_code is required", code="bad_request", http=400, field="access_code")
    monkeypatch.setattr(kit, "post", refuse)
    with TestClient(app, base_url=ORIGIN, client=HOME) as c:
        r = c.post(P + "/add", headers=H, json={"serial": SERIAL})
    assert r.status_code == 400 and r.json() == {"error": "access_code is required", "code": "bad_request",
                                                          "field": "access_code"}


def test_kit_api_client_keeps_the_kits_field(monkeypatch):
    import io
    import urllib.error
    from spoolwarden.web import slots
    body = b'{"error": "bad_request", "message": "port must be 1 to 65535", "field": "port"}'

    def fail(req, timeout, context=None):
        raise urllib.error.HTTPError("https://kit", 400, "bad", {}, io.BytesIO(body))
    monkeypatch.setattr(slots, "_http_json", fail)
    api = slots.KitApi(base_url="http://kit.invalid")
    monkeypatch.setattr(api, "_token", lambda: "t")
    with pytest.raises(slots.SlotError) as e:
        api.post("/api/printers", {})
    assert (e.value.field, e.value.http, e.value.code) == ("port", 400, "bad_request")


@pytest.mark.parametrize("path, code", [("/api/printers/P/slots/auto/load", "auto_not_possible"), ("/api/events/1/undo", "changed_since")])
@pytest.mark.parametrize("legacy", [False, True])
def test_kit_api_client_reads_auto_and_undo_refusals_in_both_shapes(monkeypatch, path, code, legacy):
    import urllib.error
    from spoolwarden.web import slots

    message = "That choice is no longer available."
    refusal = {"error": message, "code": code} if legacy else {"error": code, "message": message}

    def fail(req, timeout, context=None):
        raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, io.BytesIO(json.dumps(refusal).encode()))

    monkeypatch.setattr(slots, "_http_json", fail)
    api = slots.KitApi(base_url="http://kit.invalid")
    monkeypatch.setattr(api, "_token", lambda: "t")
    with pytest.raises(SlotError) as raised:
        api.post(path, {})
    assert (raised.value.http, raised.value.code, str(raised.value)) == (409, code, message)


def test_add_edit_and_forget_need_the_pages_origin_and_the_home_network(managing):
    app, kit = managing
    with TestClient(app, base_url=ORIGIN, client=HOME) as c:
        assert c.post(P + "/add", json={"serial": SERIAL}).status_code == 403
        assert c.post(P + f"/{SERIAL}/edit", json={"name": "x"}).status_code == 403
        assert c.post(P + f"/{SERIAL}/forget", json={}).status_code == 403
        assert c.post(P + "/bad%20id/forget", headers=H, json={}).status_code == 400
    assert not [x for x in kit.calls if x[0] in ("PATCH", "DELETE") or (x[0] == "POST" and x[1] == "/api/printers")]


def test_at_the_public_address_printer_changes_are_off_by_default(env):
    """Read-only at the web module's public address unless the owner turns it on."""
    kit = ManagingKit()
    with TestClient(make_app(env, kit), base_url=ORIGIN, client=HOME) as c:
        m = c.get(P + "/manage")
        assert m.status_code == 200 and m.json()["changes"] is False and len(m.json()["printers"]) == 2
        for r in (c.post(P + "/add", headers=H, json={"serial": SERIAL, "access_code": "12345678"}),
                  c.post(P + f"/{SERIAL}/edit", headers=H, json={"name": "x"}),
                  c.post(P + f"/{SERIAL}/forget", headers=H, json={})):
            assert r.status_code == 403 and "Allow printer changes from the public address" in r.json()["error"]
    assert not [x for x in kit.calls if x[0] in ("PATCH", "DELETE") or (x[0] == "POST" and x[1] == "/api/printers")]


def test_the_page_the_kit_server_serves_at_home_may_always_change_printers(env):
    from spoolwarden.web.printers_app import PrintersApp

    class Intake:
        origin = None              # api._intake_web_app: no public URL, home network only
    assert PrintersApp(Intake(), ManagingKit()).changes_allowed() is True
    Intake.origin = ORIGIN         # the web module's page: the switch decides
    assert PrintersApp(Intake(), ManagingKit()).changes_allowed() is False
    cfg = config.load()
    cfg["web"]["printer_changes"] = True
    config.save(cfg)
    assert PrintersApp(Intake(), ManagingKit()).changes_allowed() is True


def test_forget_from_away_needs_the_session(env):
    kit = ManagingKit()
    with TestClient(make_app(env, kit, printer_changes=True), base_url=ORIGIN, client=AWAY) as c:
        assert c.post(P + f"/{SERIAL}/forget", headers=H, json={}).status_code in (401, 403)
    assert not [x for x in kit.calls if x[0] == "DELETE"]


def test_the_printers_tab_has_manage_printers():
    text = _printers_src()
    for words in ('"common_add"', '"common_rename"', '"common_change"', '"common_replace"', '"common_forget"',
                  '"printers_forget"', '"common_add_klipper_printer"', '`${id}/edit`', '`${id}/forget`', 'pj("add", sent)'):
        assert words in text, words
    # the review's rules, as the kit enforces them: a new certificate comes with the code, an unpinned printer's new
    # address with its code, a Klipper move with its key
    # (the address change asks for the Access Code pinned or not, the user's staging decision of 2026-11-12)
    assert "edit({ unpin: true, access_code: c }" in text
    assert "...(bambu ? { access_code: rest[0] } : { api_key: rest[0] })" in text


# ---------- a Klipper printer's id is a slug (user report: SV08 MAX "no such printer", "Reconnecting...") ----------

def test_a_klipper_printer_is_reachable_by_its_slug(app, kit, monkeypatch):
    """A Klipper printer's id is its name as a slug ("sv08-max"); the Bambu-serial check refused it before the kit was
    asked, so state, events (the "Reconnecting..." stream), usage and slots all said "no such printer"."""
    slug = "sv08-max"
    real_get = kit.get

    def get(path):
        if path == f"/api/printers/{slug}":
            kit.calls.append(("GET", path))
            return {"printer": {"id": slug, "name": "SV08 MAX", "family": "klipper", "state": "connected",
                                "camera": None}, "status": {"ams": []}}
        if path.startswith(f"/api/printers/{slug}/usage"):
            kit.calls.append(("GET", path))
            return {"entries": []}
        return real_get(path)
    monkeypatch.setattr(kit, "get", get)
    c = signed(app)
    r = c.get(P + f"/{slug}/state")
    assert r.status_code == 200, r.text
    assert r.json()["printer"]["name"] == "SV08 MAX"
    r = c.get(P + f"/{slug}/usage")
    assert r.status_code == 200 and r.json() == {"entries": []}
    assert ("GET", f"/api/printers/{slug}") in kit.calls and ("GET", f"/api/printers/{slug}/usage") in kit.calls


def test_every_printer_route_takes_the_id_shape_the_kit_makes():
    """One id check for all of them: the kit's Bambu serials and Klipper slugs (registry.slug), never a path."""
    from spoolwarden.bridge import registry
    from spoolwarden.web import printers_app as pa
    for good in ("0948ZZ0A0000001", registry.slug("SV08 MAX", set()), registry.slug("Voron 2.4 #1", set()), "printer-2"):
        assert pa.ENTRY.fullmatch(good), good
    for bad in ("..", "a/b", "a b", "x" * 65, ""):
        assert not pa.ENTRY.fullmatch(bad), bad
    assert not hasattr(pa, "SERIAL")


def _printers_all() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(STATIC.glob("printers*.js")))


def test_manage_printers_uses_inline_fields_not_prompts():
    """FB-044: no window.prompt (it cannot mask a secret); the Access Code and API key fields are secret fields of the shared
    field component (in sheets); the Klipper add is one form, and its port must be 1-65535 instead of silently becoming
    7125 (FB-045a)."""
    text = _printers_all()
    code = " ".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("//"))
    assert "window.prompt" not in code and "prompt(" not in code
    assert text.count('type: "secret"') == 2 and 'type: "password"' not in text
    assert "|| 7125" not in text and "parsePort(v(f.kPort))" in text and 't("common_error_port")' in text
    assert "n >= 1 && n <= 65535" in text


def test_the_list_carries_the_printer_family(app):
    from spoolwarden.web.printers_app import LIST_FIELDS
    assert "family" in LIST_FIELDS


def test_klipper_printers_get_no_remap_or_report_buttons():
    """FB-025: the kit refuses the map and report routes for a Klipper printer, so the page shows only Map by loading filament."""
    text = (STATIC / "printers-mapping.js").read_text(encoding="utf-8") + "\n" + (STATIC / "printers-live.js").read_text(encoding="utf-8")
    load = text.index("export async function loadMap(")
    klip = text.index("if (g.isKlipper()) {", load)
    ret = text.index("return;", klip)
    # the Klipper branch comes first in loadMap, offers only Map by loading filament, and leaves before the map route is read
    assert load < klip < ret < text.index('mapPath(g, "map")', load)
    assert 'mapPath(g, "map")' not in text[klip:ret] and "printers_map_slots" not in text[klip:ret] and "printers_collect_report" not in text[klip:ret]
    assert "printers_map_loading" in text[klip:ret]
    assert 'g.isKlipper = () => (ctx.known(id) || ctx.meta(id)).family === "klipper"' in text


def test_review_r304_small_fixes_are_in_the_page():
    """What the browser flows in test_web_app_audit.py do not reach."""
    text = _printers_all()
    assert "again: () => unloadSlot(ctx, sl, sp, button)" in text              # 1: Try again runs the whole unload, sheet included
    assert text.count("g.camBtn.hidden = !g.camKind()") == 2                   # 2: no camera, no button, from the first paint
    assert 'known(current) || meta(current).id ? nameOf(current) : t("printer_unknown_title")' in text   # 4: never the raw address
    assert '`S${s.id}' not in text and '} g`' not in text.split("const row = (s) =>")[1].split("async function search")[0]   # 5: through t()
    assert "if (mine !== asked) return;" in text                               # 6: an older search answer is dropped
    assert text.count("await backSettled();") == 2                             # MED 1 and 2: the sheet's Back lands before the address changes
    assert "backSettled" in (STATIC / "app-core.js").read_text(encoding="utf-8")


def test_the_report_link_is_replaced_and_its_url_freed_and_usage_refreshes_at_job_end():
    """FB-026"""
    text = _printers_all()
    assert "URL.revokeObjectURL(g.reportUrl)" in text and "g.reportBox.replaceChildren(" in text
    assert "mapBox.append" not in text
    assert "if (was && !isLive(d.status)) ctx.loadUsage();" in text


def test_a_failed_manual_map_poll_backs_off_and_keeps_polling():
    """FB-045b"""
    text = (STATIC / "printers-mapping.js").read_text(encoding="utf-8")
    assert "if (++m.fails >= 8)" in text and "Math.min(2000 * 2 ** m.fails, 20000)" in text


def test_confirmations_and_questions_are_sheets_not_native_dialogs():
    """the five confirmations and the seven questions of the design, web app are SW.ask sheets, opened through app.js's
    openHere (Back closes them); a secret is a secret field and the stored text comes from the catalogue."""
    src = _printers_all()
    code = " ".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("//"))
    assert not re.search(r"(?:window\.)?(?:confirm|prompt|alert)\(", code)
    assert "SW.ask({ open: openHere" in src
    for key in ("printer_stop_dialog_title", "printer_unload_title", "printer_usage_undo_title", "printers_map_title", "printers_forget_title",
                "printers_rename_title", "printers_change_address_title", "printers_access_code_title", "printers_forget_cert_title", "printers_key_title",
                "common_add_printer", "common_add_klipper_printer"):
        assert f't("{key}"' in src, key
    assert 't("printer_guided_title")' in src and 't("printer_clear_title"' in src
    assert 'kind: "destructive", title: t("printer_stop_dialog_title")' in src
    assert 'kind: "destructive", title: t("printers_forget_cert_title"' in src and 'kind: "destructive", title: t("printers_forget_title"' in src
    # secrets never go in a plain input: Access Code and Moonraker API key are SW.field secrets
    assert src.count('type: "secret"') == 2 and 'type: "password"' not in src
    # the address change of a Bambu printer and the certificate forget both ask for the Access Code (staging 2026-11-12)
    assert "...(bambu ? { access_code: rest[0] } : { api_key: rest[0] })" in src
    assert "edit({ unpin: true, access_code: c }" in src


def test_every_catalogue_key_is_written_once():
    """json.loads keeps the last of two equal keys, so a key added twice on two branches silently overrides the
    other text (printers_fix_unauthorized had two wordings after a rebase)."""
    import collections
    repo = Path(__file__).resolve().parents[2]
    pairs = json.loads((repo / "strings" / "en.json").read_text(encoding="utf-8"), object_pairs_hook=lambda kv: kv)
    twice = sorted(k for k, n in collections.Counter(k for k, _ in pairs).items() if n > 1)
    assert not twice, twice



# ---------- Auto (A6, AS3): the three routes, the printer's auto object and auto_possible ----------
AUTO_WAIT = {"spool_id": 9, "spool": {"id": 9, "name": "PLA Red", "material": "PLA", "color_hex": "C0392B"}, "state": "waiting", "text": "Waiting for 9.",
             "expires_at": "2026-11-18T01:30:00-05:00"}


class AutoKit(FakeKit):
    """FakeKit with the Auto routes of contract A6: a printer that can do it, its `auto` object, and the three POSTs."""

    def __init__(self):
        super().__init__()
        self.auto = None

    def get(self, path):
        d = super().get(path)
        if path == "/api/printers":
            d["printers"][0]["auto_possible"] = True
        if path == f"/api/printers/{SERIAL}":
            d["printer"]["auto_possible"] = True
            d["auto"] = self.auto
        return d

    def post(self, path, body):
        if path.endswith("/slots/auto/load") or path.endswith("/auto/choose") or path.endswith("/auto/cancel"):
            self._check()
            self.calls.append(("POST", path, body))
            if path.endswith("/slots/auto/load"):
                if body["dry_run"]:
                    return {"auto": True, "watching": ["A1", "A2"], "replaces": {"spool_id": 4, "name": "PETG Blue"}, "dry_run": True}
                return {"auto": True, "pending": True, "confirmed": None, "expires_in": 900, "message": "Waiting for 9."}
            if path.endswith("/auto/choose"):
                return {"slot": {"label": body["slot"]}, "confirmed": True, "dry_run": False}
            return {"cancelled": True}
        return super().post(path, body)


@pytest.fixture
def autokit():
    return AutoKit()


def test_the_auto_routes_pass_to_the_kit_with_only_their_keys(env, autokit):
    c = signed(make_app(env, autokit))
    r = c.post(P + f"/{SERIAL}/slots/auto/load", json={"spool_id": 9, "x": 1}, headers=H)
    assert r.status_code == 200 and r.json()["watching"] == ["A1", "A2"] and r.json()["replaces"]["name"] == "PETG Blue"
    r = c.post(P + f"/{SERIAL}/slots/auto/load", json={"spool_id": 9, "dry_run": False}, headers=H)
    assert r.json()["pending"] is True and r.json()["expires_in"] == 900
    assert c.post(P + f"/{SERIAL}/auto/choose", json={"slot": "A2", "y": 2}, headers=H).json()["slot"]["label"] == "A2"
    assert c.post(P + f"/{SERIAL}/auto/cancel", json={}, headers=H).json() == {"cancelled": True}
    posts = [x for x in autokit.calls if x[0] == "POST"]
    assert posts == [("POST", f"/api/printers/{SERIAL}/slots/auto/load", {"spool_id": 9, "dry_run": True}),
                     ("POST", f"/api/printers/{SERIAL}/slots/auto/load", {"spool_id": 9, "dry_run": False}),
                     ("POST", f"/api/printers/{SERIAL}/auto/choose", {"slot": "A2"}), ("POST", f"/api/printers/{SERIAL}/auto/cancel", {})]


def test_auto_refusal_uses_the_kit_twin_shape(env, autokit, monkeypatch):
    def refuse(path, body):
        raise SlotError("This slot no longer waits.", http=409, code="nothing_to_choose")

    monkeypatch.setattr(autokit, "post", refuse)
    c = signed(make_app(env, autokit))
    response = c.post(P + f"/{SERIAL}/auto/choose", json={"slot": "A2"}, headers=H)
    assert response.status_code == 409
    assert response.json() == {"error": "nothing_to_choose", "message": "This slot no longer waits."}


def test_the_auto_routes_check_their_input_before_the_kit_and_need_the_pages_origin(env, autokit):
    c = signed(make_app(env, autokit))
    assert c.post(P + f"/{SERIAL}/slots/auto/load", json={}, headers=H).status_code == 400
    assert c.post(P + f"/{SERIAL}/slots/auto/load", json={"spool_id": 9, "dry_run": "no"}, headers=H).status_code == 400
    assert c.post(P + f"/{SERIAL}/auto/choose", json={"slot": "A%231"}, headers=H).status_code == 400
    assert c.post(P + f"/{SERIAL}/auto/choose", json={}, headers=H).status_code == 400
    assert not [x for x in autokit.calls if x[0] == "POST"]
    c2 = signed(make_app(env, autokit))
    for path, body in ((f"/{SERIAL}/slots/auto/load", {"spool_id": 9}), (f"/{SERIAL}/auto/choose", {"slot": "A1"}), (f"/{SERIAL}/auto/cancel", {})):
        assert c2.post(P + path, json=body).status_code == 403          # a change needs the page's own origin


def test_auto_is_not_taken_for_a_slot_named_auto(env, autokit):
    """"auto" is a reserved label: its load goes to the Auto route, never to the named-slot route."""
    c = signed(make_app(env, autokit))
    c.post(P + f"/{SERIAL}/slots/auto/load", json={"spool_id": 9, "dry_run": False}, headers=H)
    assert [x[1] for x in autokit.calls if x[0] == "POST"] == [f"/api/printers/{SERIAL}/slots/auto/load"]


def test_the_printers_state_carries_its_auto_object_and_the_list_auto_possible(env, autokit):
    autokit.auto = AUTO_WAIT
    c = signed(make_app(env, autokit))
    st = c.get(P + f"/{SERIAL}/state").json()
    assert st["auto"]["spool_id"] == 9 and st["auto"]["state"] == "waiting" and st["printer"]["auto_possible"] is True
    assert c.get(P).json()["printers"][0]["auto_possible"] is True
    autokit.auto = None
    assert c.get(P + f"/{SERIAL}/state").json()["auto"] is None


def test_the_printer_page_has_load_a_spool_the_notice_and_automatic_first():
    """AS3: the client sends Auto to its own route, shows Stop waiting without a question and the choice
    for two slots; the spool sheet's slot step is one list with Automatic first and selected."""
    js = _printers_all()
    for words in ("g.loadAny", "/slots/auto/load`", "/auto/choose`", "/auto/cancel`", 'state === "choose"', 't("auto_stop")', 't("auto_choose"',
                  'name: "pload-target"', 'value: "auto", label: t("auto_option")', "SW.segmented("):
        assert words in js, words
    assert "sheetAsk" not in js[js.index("async function autoStop"):js.index("async function autoChoose")]          # Stop waiting does not ask
    app = (STATIC / "app-spools-sheet.js").read_text(encoding="utf-8")
    for words in ("p.auto_possible", "const autoRow = pickRow(", 'aria-current", "true"', "plan(p, { label: \"auto\" })", "plan(p, sl)"):
        assert words in app, words
    # no step in front of the slot list, so no segmented control with a Continue that a named slot would need
    assert 'name: "spools-target"' not in app and "let chosen" not in app


@pytest.mark.parametrize("refusal", [
    {"error": "auto_not_possible", "message": "Auto is unavailable."},
    {"error": "Auto is unavailable.", "code": "auto_not_possible"},
])
@pytest.mark.parametrize("during_dry_run", [True, False])
def test_slot_choices_show_the_spool_and_auto_refusal_reviews_the_first_slot(tmp_path, refusal, during_dry_run):
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node")
    app_core = (STATIC / "app-core.js").read_text(encoding="utf-8")
    app_sheet = (STATIC / "app-spools-sheet.js").read_text(encoding="utf-8")
    printers_helpers = (STATIC / "printers-helpers.js").read_text(encoding="utf-8")
    printers_slots = (STATIC / "printers-slots.js").read_text(encoding="utf-8")
    snippets = [
        app_core[app_core.index("export const autoNotPossible = "):app_core.index("const scopeOf = ")].replace("export ", "", 1),
        app_sheet[app_sheet.index("  function pickSlot(p)"):app_sheet.index("  function plan(p, sl)")],
        printers_helpers[printers_helpers.index("export const slotPath = "):printers_helpers.index("export function cardHref(")].replace("export ", ""),
        printers_slots[printers_slots.index("function showAutoPlan("):printers_slots.index("export async function unloadSlot(")].replace("export ", "", 1),
    ]
    harness = r"""
const t = (key) => key, tt = t, tg = t, enc = encodeURIComponent;
const resultLine = () => ({}), needsHub = (button) => button, disabled = (button, why) => { button.why = why; };
const clear = (line) => { delete line.kind; };
const h = (tag, props, ...children) => ({
  tag, ...props, children, replaceChildren(...kids) { this.children = kids; }, addEventListener() {},
});
const picker = { id: "P", auto_possible: true };
const planned = [], grams = (g) => g, hexOf = (x) => x;
const plan = (p, sl) => planned.push(sl.label);
const pickRow = (kids, run) => ({ tag: "li", run, classList: { add() {} }, querySelector: () => ({ setAttribute() {} }) });
const state = { printer: picker, status: { ams: [{ slots: [
  { label: "A1", spool: { id: 7, name: "PLA Red" } }, { label: "A2" },
] }] } };
const page = { id: "P", lastSnap: state, msg: {}, slotLines: new Map() };
const nameOf = () => "Workshop", loadBox = {}, stepFoot = () => null, pickPrinter = () => null;
const ctx = { getPage: () => page, known: () => picker, nameOf, pollStates: () => {} };
const fill = (_, __, fn) => fn();
const api = async () => state;
const act = async (_, __, fn) => fn();
const undoToast = () => {};
const lineNodes = (lines) => lines;
const segments = [], calls = [];
let sheet;
const openHere = () => {};
const SW = {
  t, btn: (_, opts) => opts, field: () => ({}), swatch: () => ({}), icon: () => ({}), sheet: (opts) => (sheet = { ...opts, isConnected: true }),
  segmented: (opts) => { segments.push(opts); return h("fieldset"); },
  result: (line, kind, text) => Object.assign(line, { kind, text }),
  HubError: class extends Error { constructor(status, data) { super(); this.status = status; this.data = data; } },
};
const pj = async (path, body) => {
  if (path === "tagged") return { spool: { id: 9, name: "New Spool" } };
  calls.push([path, body]);
  if (path === "P/slots/auto/load") {
    if (duringDryRun || !body.dry_run) throw new SW.HubError(409, refusal);
    return { watching: ["A1"] };
  }
  return {};
};
"""
    run = r"""
(async () => {
  const stepList = await pickSlot(picker);
  const rows = stepList[1].children;                     // Automatic first, then A1 and A2: one list
  rows[2].run(); rows[0].run(); stepList[2].children[0].run();
  openLoad(ctx, null, {});
  await sheet.body.children[0].run();
  await new Promise(setImmediate);
  if (!duringDryRun) {
    await sheet.foot[1].run();
    await new Promise(setImmediate);
  }
  console.log(JSON.stringify({ planned, rowCount: rows.length, segments, calls, lines: sheet.body.children.filter((el) => el.kind), load: sheet.foot[1] }));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    script = tmp_path / "auto_picker.js"
    setup = f"const refusal = {json.dumps(refusal)}, duringDryRun = {json.dumps(during_dry_run)};"
    script.write_text("\n".join([setup, harness, *snippets, run]), encoding="utf-8")
    completed = subprocess.run([node, str(script)], capture_output=True, encoding="utf-8", timeout=60)
    assert completed.returncode == 0, completed.stderr
    out = json.loads(completed.stdout)
    assert [(s["name"], s["value"]) for s in out["segments"]] == [("pload-target", "auto"), ("pload-target", "A1")]
    for segment in out["segments"]:
        assert segment["options"][1] == {"value": "A1", "label": "A1 · PLA Red"}
    # the spool sheet's step: a slot row goes on at once (no Continue first), Automatic's row and Continue go on with Automatic
    assert out["rowCount"] == 3 and out["planned"] == ["A2", "auto", "auto"]
    calls = [["P/slots/auto/load", {"spool_id": 9, "dry_run": True}]]
    if not during_dry_run:
        calls.append(["P/slots/auto/load", {"spool_id": 9, "dry_run": False}])
    assert out["calls"] == [*calls, ["P/slots/A1/load", {"spool_id": 9, "dry_run": True}]]
    assert out["lines"][0] == {"kind": "bad", "text": "auto_not_possible"}
    assert out["lines"][1]["kind"] == "ok" and out["load"]["why"] is None
