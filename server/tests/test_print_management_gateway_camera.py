"""The gateway camera source of a started Hub: registration, the printer binding it needs, and when a viewer is closed."""
from __future__ import annotations

from datetime import datetime, timezone
import re
from threading import Event, Thread
import time
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import __main__ as boot, config, webhooks
from spoolwarden.api import create_app
from spoolwarden.bridge import camera, registry
from spoolwarden.bridge.klipper.manager import KlipperFamily
from spoolwarden.bridge.klipper.moonraker import MoonrakerError
from spoolwarden.bridge.registry import Printer
from spoolwarden.plugins.print_management.gateway import media_relay as relay
from test_camera_klipper import stream_server  # noqa: F401 - a fixture: a finite webcam stream that stays open

ROOT = "/api/production/v1/gateway/endpoints"  # endpoint registry path
EP = "00000000-0000-4000-8000-000000000088"  # endpoint id of the tests without a database
CHUNK = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 4\r\n\r\n\xff\xd8\xff\xd9\r\n"  # one finite frame
PRINTERS = ("cam-prn-a", "cam-prn-b")  # two registered printers, one endpoint each
CLOSE_WITHIN = 8.0  # seconds a viewer may stay open after its reason is gone: the 5 s limit plus a loaded box


def _activate(monkeypatch, tmp_path):
    for key in ("STATE", "OPT"):
        folder = tmp_path / key
        folder.mkdir(exist_ok=True)
        for prefix in ("FK_", "SPOOLWARDEN_"):
            monkeypatch.setenv(prefix + key, str(folder))
    config.save({"modules": {"server": True, "enterprise": True, "print_management": True},
                 "print_management": {"profile": "native_manual"}})


# ---------------------------------------------------------------- registration

def test_x0088_started_printer_lifespan_registers_gateway_camera(tmp_path, monkeypatch, pg_store):
    from spoolwarden import enterprise

    _activate(monkeypatch, tmp_path)
    lifecycle = []
    printer = SimpleNamespace(start=lambda: lifecycle.append("start"), stop=lambda: lifecycle.append("stop"),
                              state=lambda pid: "connected")
    monkeypatch.setattr(boot, "extra_printer_providers", lambda sm, cfg: {"fixture": printer})
    monkeypatch.setattr(boot, "configured_client", lambda *a, **kw: object())
    monkeypatch.setattr(boot, "event_parts", lambda *a, **kw: (None, None))
    monkeypatch.setattr(boot.logging_cfg, "configure", lambda cfg: None)
    monkeypatch.setattr(enterprise, "scheduler", None, raising=False)
    monkeypatch.setattr(webhooks, "start", Event)
    states = []

    def serve(app, hub, **kwargs):
        assert app.state.ctx.camera_hub is hub
        assert getattr(app.state, "gateway_camera_source", None) is None  # nothing has started yet
        with TestClient(app):
            assert lifecycle == ["start"] and not hub.stopping.is_set()
            assert relay._capability_enabled("native_slicer")
            states.append(callable(getattr(app.state, "gateway_camera_source", None)))
        assert hub.stopping.is_set()
        assert getattr(app.state, "gateway_camera_source", None) is None  # withdrawn with the printers

    monkeypatch.setattr(boot, "serve", serve)
    boot.main()
    assert lifecycle == ["start", "stop"]
    assert states == [True], "printer lifespan ran without a registered gateway camera source"


def test_no_gateway_camera_while_print_management_is_off():
    assert boot.gateway_camera(frozenset({"server", "printers"}), object()) is None


# ---------------------------------------------------------------- the mounted route without a database

@pytest.fixture
def mounted(tmp_path, monkeypatch):
    for key in ("ETC", "STATE", "OPT"):
        folder = tmp_path / key
        folder.mkdir(exist_ok=True)
        monkeypatch.setenv("FK_" + key, str(folder))
    config.save({"modules": {"server": True, "enterprise": True, "printers": True, "print_management": True}})
    app = create_app(sm=object())
    flags = {"capability": True, "permission": True, "enabled": True}
    calls = []
    principal = SimpleNamespace(principal_kind="user")
    monkeypatch.setattr(relay, "_capability_enabled", lambda name: name == "native_slicer" and flags["capability"])
    monkeypatch.setattr(relay, "_authenticate_bearer_header",
                        lambda req: principal if req.headers.get("authorization") == "Bearer fixture" else None)

    def scoped(proof, *, action, min_level, op, endpoint_id, callback):
        assert proof is principal
        assert (action, min_level, op, endpoint_id) == ("production.gateway.camera", 1, "camera", EP)
        return callback(object(), principal)

    monkeypatch.setattr(relay.companion_auth, "scoped_tx", scoped)
    monkeypatch.setattr(relay.production_gateway_clients, "has_camera_permission",
                        lambda tx, eid: eid == EP and flags["permission"])
    monkeypatch.setattr(relay.production_gateway_clients, "resolve_endpoint_target",
                        lambda tx, eid: {"enabled": flags["enabled"]} if eid == EP else None)

    def provider(eid):
        calls.append(eid)

        async def frames():
            yield CHUNK
        return frames()

    with TestClient(app) as http:
        yield http, app, flags, calls, provider


def test_mounted_missing_provider_vs_finite_source(mounted):
    http, app, _flags, calls, provider = mounted
    headers = {"Authorization": "Bearer fixture"}
    missing = http.get(f"{ROOT}/{EP}/camera", headers=headers)
    assert (missing.status_code, missing.json()["error"]) == (503, "camera_unavailable")
    app.state.gateway_camera_source = provider
    available = http.get(f"{ROOT}/{EP}/camera", headers=headers)
    assert available.status_code == 200 and available.content == CHUNK
    assert available.headers["content-type"] == "multipart/x-mixed-replace; boundary=frame"
    assert available.headers["cache-control"] == "private, no-store"
    assert calls == [EP]


@pytest.mark.parametrize("control,status,code", [
    ("permission", 403, "forbidden"), ("enabled", 403, "forbidden"),
    ("capability", 404, "not_found"), ("anonymous", 401, "unauthorized"),
])
def test_denial_precedes_any_camera_read(mounted, control, status, code):
    http, app, flags, calls, provider = mounted
    app.state.gateway_camera_source = provider
    flags[control] = False
    headers = {} if control == "anonymous" else {"Authorization": "Bearer fixture"}
    result = http.get(f"{ROOT}/{EP}/camera", headers=headers)
    assert (result.status_code, result.json()["error"]) == (status, code)
    assert not calls


# ---------------------------------------------------------------- a started Hub, the real store and its bindings

class FakeCamera:
    """A printer's MJPEG source: a new frame on every read, naming the printer it belongs to."""

    started: list[str] = []  # serial of every source started in this test, in order

    def __init__(self, printer, hub):
        self.printer, self.running, self.seq = printer, False, 0

    def start(self):
        self.running = True
        FakeCamera.started.append(self.printer.serial)

    def stop(self):
        self.running = False

    def alive(self):
        return self.running

    def frame(self):
        self.seq += 1
        return self.seq, b"\xff\xd8" + self.printer.serial.encode() + b"\xff\xd9"


@pytest.fixture
def hub_app(tmp_path, monkeypatch, pg_store, pg_role_conn):
    """A served Hub with two printers and one reviewed endpoint for each. No API can enable an endpoint yet, so
    `enable` sets the two flags as the table owner; everything else goes through the routes."""
    from enterprise_seal import mint_test_session
    from fakes import serving
    from spoolwarden.enterprise import policy
    from test_print_management_ownership import _login

    _activate(monkeypatch, tmp_path)
    monkeypatch.setattr(webhooks, "start", Event)
    FakeCamera.started = []
    with pg_store["helper"].write.helper() as tx:
        rules = policy.load_policy(tx=tx, apply_break_glass=False)
        rules["step_up"]["production.gateway.manage:RW"] = {"aal": 1, "max_age_s": 900, "min_level": 2}
        policy.save_policy(rules, tx=tx)
    owner = pg_role_conn("sw_owner", autocommit=True)
    with owner.transaction(), owner.cursor() as cur:
        uid, _ = _login(cur, "gw-camera", "administrator")
        cur.execute("UPDATE production.control SET recovery_hold = false WHERE singleton")
        for printer in PRINTERS:
            cur.execute("INSERT INTO production.printer_profile(printer_id, owner_id, registry_generation, revision, "
                        "config_digest) VALUES (%s, %s, 1, 1, %s)", (printer, uid, "a" * 64))
    token, _ = mint_test_session(uid, auth_method="local", kind="client", auth_time=datetime.now(timezone.utc))
    printers = {serial: Printer(serial, serial, "C12", "127.0.0.1", "code1234", True) for serial in PRINTERS}
    hub = camera.Hub(lookup=printers.get, runtime_dir=tmp_path / "run", idle_stop=0.1, sources={"mjpeg": FakeCamera})
    app = create_app(sm=object(), printers=object(), camera_hub=hub)
    app.router.lifespan_context = boot.printer_lifespan(
        None, camera_hub=hub, gateway_camera=boot.gateway_camera({"print_management"}, hub))
    running = serving.start(app)
    http = httpx.Client(base_url=running.url, headers={"Authorization": "Bearer " + token}, timeout=15)

    def create(printer):
        review = http.post(ROOT, json={"review": True, "printer_id": printer})
        assert review.status_code == 200, review.text
        made = http.post(ROOT, json={"slug": printer, "display_name": printer, "printer_id": printer,
                                     "binding_digest": review.json()["binding_digest"]})
        assert made.status_code == 201, made.text
        return made.json()["id"]

    def enable(*endpoints):
        for eid in endpoints:
            with owner.transaction():
                owner.execute("UPDATE production.endpoint_binding SET enabled = true WHERE endpoint_id = %s", (eid,))
                owner.execute("UPDATE production.gateway_endpoint SET enabled = true WHERE endpoint_id = %s", (eid,))

    endpoints = [create(printer) for printer in PRINTERS]
    enable(*endpoints)
    try:
        yield SimpleNamespace(http=http, url=running.url, hub=hub, owner=owner, uid=uid, printers=printers,
                              endpoints=endpoints, enable=enable, app=app, running=running)
    finally:
        hub.begin_stop()
        http.close()
        running.stop()


def _ticket(env, eid):
    made = env.http.post(f"{ROOT}/{eid}/camera")
    assert made.status_code == 201, made.text
    return {"X-Media-Ticket": made.json()["ticket"]}


def _credential(env, eid, how):
    return _ticket(env, eid) if how == "ticket" else {"Authorization": env.http.headers["Authorization"]}


def _refusal(env, eid, headers):
    """The status and JSON body of a refused viewer. A stream is never read, so a wrong 200 fails instead of hanging."""
    with httpx.stream("GET", f"{env.url}{ROOT}/{eid}/camera", headers=headers, timeout=15) as reply:
        assert reply.status_code != 200, "the camera was shown"
        reply.read()
        return reply.status_code, reply.json()


class Viewer:
    """One open camera viewer, read in a thread until the Hub closes it."""

    def __init__(self, env, eid, headers, path=None):
        self.env, self.path, self.headers = env, path or f"{ROOT}/{eid}/camera", headers
        self.status, self.data, self.opened, self.closed = None, b"", Event(), Event()
        Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            with httpx.stream("GET", self.env.url + self.path, headers=self.headers, timeout=20) as reply:
                self.status = reply.status_code
                for chunk in reply.iter_bytes():
                    self.data += chunk
                    self.opened.set()
        except httpx.HTTPError:
            pass  # a server that goes down may cut the stream
        finally:
            self.closed.set()

    def printers(self):
        return {m.decode() for m in re.findall(rb"\xff\xd8(cam-prn-.)\xff\xd9", self.data)}


def _open(env, eid, how):
    viewer = Viewer(env, eid, _credential(env, eid, how))
    assert viewer.opened.wait(15), (viewer.status, viewer.data)
    assert viewer.status == 200 and not viewer.closed.is_set()
    return viewer


def _released(env, printer):
    end = time.monotonic() + 5
    while env.hub.running(printer) and time.monotonic() < end:
        time.sleep(0.02)
    return not env.hub.running(printer)


@pytest.mark.parametrize("how", ["bearer", "ticket"])
def test_each_endpoint_shows_only_its_own_printer(hub_app, how):
    viewers = [_open(hub_app, eid, how) for eid in hub_app.endpoints]
    time.sleep(relay.REVOCATION_POLL_S + 0.5)  # past one check: a valid viewer stays open
    assert not any(viewer.closed.is_set() for viewer in viewers)
    assert [viewer.printers() for viewer in viewers] == [{PRINTERS[0]}, {PRINTERS[1]}]


@pytest.mark.parametrize("how", ["bearer", "ticket"])
@pytest.mark.parametrize("flaw", ["not reviewed", "older binding revision", "recovery hold"])
def test_an_enabled_endpoint_without_a_confirmed_binding_is_refused(hub_app, how, flaw):
    eid = hub_app.endpoints[0]
    hub_app.owner.execute(*{
        "not reviewed": ("UPDATE production.gateway_endpoint SET binding_digest = NULL WHERE endpoint_id = %s", (eid,)),
        "older binding revision": ("UPDATE production.gateway_endpoint SET revision = revision + 1 WHERE endpoint_id = %s", (eid,)),
        "recovery hold": ("UPDATE production.control SET recovery_hold = true WHERE singleton",),
    }[flaw])
    assert _refusal(hub_app, eid, _credential(hub_app, eid, how)) == (403, {"error": "forbidden"})
    assert FakeCamera.started == []  # refused before any printer connection


def test_a_source_that_runs_before_the_binding_is_confirmed_is_not_shown(hub_app):
    eid = hub_app.endpoints[0]
    hub_app.owner.execute("UPDATE production.gateway_endpoint SET binding_digest = NULL WHERE endpoint_id = %s", (eid,))
    hub_app.hub.acquire(PRINTERS[0], "mjpeg")  # the app's own camera view has started it
    bearer = _credential(hub_app, eid, "bearer")
    assert _refusal(hub_app, eid, bearer) == (403, {"error": "forbidden"})
    revision = hub_app.owner.execute("SELECT revision FROM production.gateway_endpoint WHERE endpoint_id = %s", (eid,)).fetchone()[0]
    digest = hub_app.http.post(ROOT, json={"review": True, "printer_id": PRINTERS[0]}).json()["binding_digest"]
    fixed = hub_app.http.patch(f"{ROOT}/{eid}", json={"revision": revision, "printer_id": PRINTERS[0], "binding_digest": digest})
    assert fixed.status_code == 200, fixed.text
    assert _refusal(hub_app, eid, bearer) == (403, {"error": "forbidden"})  # confirmed, but still disabled
    hub_app.enable(eid)
    assert _open(hub_app, eid, "bearer").printers() == {PRINTERS[0]}
    assert FakeCamera.started == [PRINTERS[0]]


@pytest.mark.parametrize("how", ["bearer", "ticket"])
def test_a_new_binding_closes_the_viewer_even_when_the_endpoint_is_enabled_again(hub_app, how):
    eid = hub_app.endpoints[0]
    viewer = _open(hub_app, eid, how)
    with hub_app.owner.transaction():  # one step, so no check can see the endpoint disabled in between
        hub_app.owner.execute("UPDATE production.endpoint_binding SET printer_id = %s, revision = revision + 1 "
                              "WHERE endpoint_id = %s", (PRINTERS[1], eid))
        hub_app.owner.execute("UPDATE production.gateway_endpoint g SET revision = g.revision + 1, binding_digest = other.binding_digest "
                              "FROM production.gateway_endpoint other WHERE g.endpoint_id = %s AND other.endpoint_id = %s",
                              (eid, hub_app.endpoints[1]))
    assert viewer.closed.wait(CLOSE_WITHIN)
    assert viewer.printers() == {PRINTERS[0]}
    assert _released(hub_app, PRINTERS[0])
    assert _open(hub_app, eid, how).printers() == {PRINTERS[1]}


@pytest.mark.parametrize("how", ["bearer", "ticket"])
def test_a_revoked_right_closes_the_viewer(hub_app, how):
    viewer = _open(hub_app, hub_app.endpoints[0], how)
    hub_app.owner.execute("UPDATE identity.app_user SET active = false WHERE id = %s", (hub_app.uid,))
    assert viewer.closed.wait(CLOSE_WITHIN)
    assert _released(hub_app, PRINTERS[0])


def _hold(env):
    env.owner.execute("UPDATE production.control SET recovery_hold = true WHERE singleton")


@pytest.mark.parametrize("how", ["bearer", "ticket"])
def test_a_hold_set_after_the_credential_refuses_a_new_viewer(hub_app, how):
    eid = hub_app.endpoints[0]
    credential = _credential(hub_app, eid, how)
    _hold(hub_app)
    assert _refusal(hub_app, eid, credential) == (403, {"error": "forbidden"})
    assert FakeCamera.started == []  # refused before any printer connection


@pytest.mark.parametrize("how", ["bearer", "ticket"])
def test_a_hold_closes_an_open_viewer(hub_app, how):
    viewer = _open(hub_app, hub_app.endpoints[0], how)
    _hold(hub_app)
    assert viewer.closed.wait(CLOSE_WITHIN)
    assert _released(hub_app, PRINTERS[0])


@pytest.mark.parametrize("change", ["re-keyed", "removed", "restarted"])
def test_a_replaced_source_closes_only_its_own_viewer(hub_app, change):
    first, other = (_open(hub_app, eid, "bearer") for eid in hub_app.endpoints)
    if change == "removed":
        del hub_app.printers[PRINTERS[0]]
    else:
        hub_app.printers[PRINTERS[0]] = Printer(PRINTERS[0], PRINTERS[0], "C12", "127.0.0.1", "other567", True)
    if change == "restarted":
        hub_app.hub.acquire(PRINTERS[0], "mjpeg")  # the next viewer makes the Hub replace the source
    assert first.closed.wait(CLOSE_WITHIN)
    assert not other.closed.is_set()


def test_shutdown_closes_open_viewers_and_refuses_new_ones(hub_app):
    viewers = [_open(hub_app, eid, "bearer") for eid in hub_app.endpoints]
    hub_app.hub.begin_stop()  # what the signal handler does first
    assert all(viewer.closed.wait(CLOSE_WITHIN) for viewer in viewers)
    eid = hub_app.endpoints[0]
    assert _refusal(hub_app, eid, _credential(hub_app, eid, "bearer")) == (503, {"error": "camera_unavailable"})
    hub_app.running.stop()
    assert hub_app.app.state.gateway_camera_source is None
    assert not any(hub_app.hub.running(printer) for printer in PRINTERS)


def test_a_printer_without_a_usable_camera_is_unavailable_without_details(hub_app):
    hub_app.printers[PRINTERS[0]] = Printer(PRINTERS[0], PRINTERS[0], "ZZZ", "127.0.0.1", "code1234", True)
    eid = hub_app.endpoints[0]
    assert _refusal(hub_app, eid, _credential(hub_app, eid, "bearer")) == (503, {"error": "camera_unavailable"})


# ---------------------------------------------------------------- a Klipper printer's webcam list

def test_a_failed_webcam_read_keeps_gateway_and_ordinary_viewers(tmp_path, monkeypatch, moonraker, stream_server):  # noqa: F811
    from fakes import serving

    monkeypatch.setenv("FK_STATE", str(tmp_path))
    moonraker.webcams = [{"name": "Front", "enabled": True, "service": "mjpegstreamer", "stream_url": stream_server}]
    pid = registry.add_klipper("Voron", moonraker.host, moonraker.port).serial
    family = KlipperFamily(SimpleNamespace(get=lambda path: []), backoff=(0.1, 0.4))
    hub = camera.Hub(runtime_dir=tmp_path / "run", klipper_url=family.camera_url, idle_stop=0.1)
    source = relay.GatewayCameraSource(hub)

    async def gateway(request):
        return await source(SimpleNamespace(source=pid), lambda: True)

    running = serving.start(Starlette(routes=[Route("/gateway", gateway), *camera.routes(hub, lambda fn: fn)]))
    try:
        family.start()
        assert family.wait_settled(pid, 8) == "unknown_model"
        conn = family._conn(pid)
        viewers = [Viewer(running, None, {}, path) for path in ("/gateway", f"/api/printers/{pid}/camera.mjpeg")]
        assert all(viewer.opened.wait(15) and viewer.status == 200 for viewer in viewers)

        def set_up_again(read):
            """Let the connection read its settings once more, as after a reconnect, with this webcam answer."""
            reads, done = [], Event()

            def webcams():
                reads.append(1)
                return read()

            def spool_id():
                if reads:
                    done.set()  # set-up asks for this right after the webcams
                return None
            monkeypatch.setattr(conn.client, "webcams", webcams)
            monkeypatch.setattr(conn.client, "spool_id", spool_id)
            conn._again.set()
            assert done.wait(10)

        def failed():
            raise MoonrakerError("webcams: timed out")

        set_up_again(failed)
        time.sleep(relay.REVOCATION_POLL_S + 1)  # past one check
        assert [viewer.closed.is_set() for viewer in viewers] == [False, False]
        set_up_again(list)  # a read that worked and shows no webcam: it was removed
        assert viewers[0].closed.wait(CLOSE_WITHIN)
    finally:
        hub.begin_stop()
        running.stop()
        hub.shutdown()
        family.stop()
