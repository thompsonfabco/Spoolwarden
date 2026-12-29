"""Prove F1 shared bounded body reader refuses oversized bodies without reading them whole and allows <= cap."""
from __future__ import annotations

import asyncio
import json
import time
import anyio
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from spoolwarden import api, config, http_body, pairing, reader_api, reader_tokens, setup_page
from spoolwarden import intake as label_intake
from spoolwarden.setup_console import voice_tab
from spoolwarden.web import app as web_app, auth, intake


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt", "backups"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    return tmp_path


class FakeSpoolman:
    def get(self, path):
        return []


def _asgi_call(app, method: str, path: str, *, cap: int, chunk_size: int = 4096, headers: dict[str, str] | None = None, body: bytes | None = None,
               start: bytes = b'{"code":"123456","pad":"', client: str = "127.0.0.1", handed: list[int] | None = None, as_json: bool = True):
    """Invoke a Starlette ASGI app directly with a chunked receive() that fails if consumed past cap + one chunk."""
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": (client, 12345),
        "server": ("testserver", 80),
    }
    if body is not None:
        chunks = [body[i : i + chunk_size] for i in range(0, len(body), chunk_size)] or [b""]
    else:
        chunks = None

    sent_total = 0
    idx = 0
    done = False
    status_out = 0
    body_out = bytearray()

    async def receive():
        nonlocal sent_total, idx, done
        if done:
            return {"type": "http.disconnect"}
        if chunks is not None:
            chunk = chunks[idx]
            idx += 1
            if handed is not None:
                handed.append(len(chunk))
            more = idx < len(chunks)
            if not more:
                done = True
            return {"type": "http.request", "body": chunk, "more_body": more}
        if sent_total == 0:
            chunk = start
            sent_total += len(chunk)
            if handed is not None:
                handed.append(len(chunk))
            return {"type": "http.request", "body": chunk, "more_body": True}
        limit = cap + chunk_size
        if sent_total <= cap:
            chunk = b"a" * chunk_size
            sent_total += len(chunk)
            if sent_total > limit + chunk_size:
                raise AssertionError(f"Route consumed {sent_total} bytes past cap={cap} + one chunk")
            return {"type": "http.request", "body": chunk, "more_body": True}
        raise AssertionError(f"Route kept consuming stream after cap={cap} (sent_total={sent_total})")

    async def send(msg):
        nonlocal status_out
        if msg["type"] == "http.response.start":
            status_out = msg["status"]
        elif msg["type"] == "http.response.body":
            body_out.extend(msg.get("body", b""))

    async def run():
        await app(scope, receive, send)

    anyio.run(run)
    text = body_out.decode("utf-8")
    return status_out, json.loads(text) if as_json else text


def test_http_body_stream_stops_at_cap_and_allows_under_cap():
    async def echo(request: Request):
        try:
            body = await http_body.read_json_object(request, 128)
            return JSONResponse({"ok": True, "len": len(json.dumps(body))})
        except http_body.BodyTooLarge:
            return JSONResponse({"error": "too_large", "message": http_body.too_large_text()}, 413)

    app = Starlette(routes=[Route("/echo", echo, methods=["POST"])])
    st_ok, js_ok = _asgi_call(app, "POST", "/echo", cap=128, body=b'{"x":"' + b"a" * 100 + b'"}', headers={"content-type": "application/json"})
    assert st_ok == 200 and js_ok["ok"] is True

    st_big, js_big = _asgi_call(app, "POST", "/echo", cap=128, chunk_size=64, headers={"content-type": "application/json"})
    assert st_big == 413
    assert js_big == {"error": "too_large", "message": "Request too large."}


def test_kit_api_routes_enforce_caps_and_stop_early(env):
    pairing.make_cert("fkhost", [], env / "etc")
    token = pairing.redeem_code(pairing.issue("Phone").code)
    auth = {"authorization": f"Bearer {token}", "content-type": "application/json"}
    app = api.create_app(FakeSpoolman())

    # 1. Unauthenticated POST /api/pair (DEFAULT_JSON_CAP = 64 KiB)
    st_big, js_big = _asgi_call(app, "POST", "/api/pair", cap=http_body.DEFAULT_JSON_CAP, headers={"content-type": "application/json"})
    assert st_big == 413 and js_big["error"] == "too_large"
    st_ok, _ = _asgi_call(app, "POST", "/api/pair", cap=http_body.DEFAULT_JSON_CAP, body=b'{"code":"000000","pad":"' + b"x" * (http_body.DEFAULT_JSON_CAP - 100) + b'"}', headers={"content-type": "application/json"})
    assert st_ok != 413

    # 2. Authenticated POST /api/alerts/test (SMALL_JSON_CAP = 4 KiB)
    st_abig, js_abig = _asgi_call(app, "POST", "/api/alerts/test", cap=http_body.SMALL_JSON_CAP, chunk_size=1024, headers=auth)
    assert st_abig == 413 and js_abig["error"] == "too_large"
    st_aok, _ = _asgi_call(app, "POST", "/api/alerts/test", cap=http_body.SMALL_JSON_CAP, body=b'{"client":"' + b"c" * 80 + b'"}', headers=auth)
    assert st_aok == 200

    # 3. Multipart /api/intake/read caps max_files and max_fields
    with TestClient(app) as c:
        files = [("photos", (f"p{i}.jpg", b"\xff\xd8\xff\xe0", "image/jpeg")) for i in range(12)]
        r_mp = c.post("/api/intake/read", files=files, headers={"authorization": f"Bearer {token}"})
        assert r_mp.status_code == 400


def test_setup_page_and_voice_and_reader_and_intake_app_caps(env, monkeypatch):
    # Setup page (64 KiB)
    monkeypatch.setattr(setup_page.SetupPage, "_lan", lambda self, req: True)
    sp = setup_page.SetupPage(hosts=lambda: {"testserver"})
    sp_app = Starlette(routes=sp.routes())
    st_sp, _ = _asgi_call(sp_app, "POST", "/setup/api/code/check", cap=setup_page.MAX_BODY, headers={"content-type": "application/json", "origin": "https://testserver", "host": "testserver"})
    assert st_sp == 413
    st_sp_ok, _ = _asgi_call(sp_app, "POST", "/setup/api/code/check", cap=setup_page.MAX_BODY, body=b'{"code":"000000"}', headers={"content-type": "application/json", "origin": "https://testserver", "host": "testserver"})
    assert st_sp_ok != 413

    # Reader /reader/scan (SMALL_JSON_CAP = 4 KiB)
    _, tok = reader_tokens.TokenStore().issue("R1")
    monkeypatch.setattr(reader_api.Reader, "_lan", lambda self, req: True)
    fake_tools = type("FakeTools", (), {"kit_bridge": lambda self: None, "cfg": lambda self: {}})()
    ra_app = Starlette(routes=reader_api.Reader(fake_tools, FakeSpoolman()).routes())
    st_ra, js_ra = _asgi_call(ra_app, "POST", "/reader/scan", cap=http_body.SMALL_JSON_CAP, chunk_size=1024, headers={"x-auth-token": tok, "content-type": "application/json"})
    assert st_ra == 413 and js_ra["status"] == "error"

    # Voice PATCH /api/voice (VOICE_JSON_CAP = 16 KiB)
    v_app = Starlette(routes=voice_tab.kit_routes(lambda fn: fn))
    st_v, js_v = _asgi_call(v_app, "PATCH", "/api/voice", cap=http_body.VOICE_JSON_CAP, chunk_size=2048, headers={"content-type": "application/json"})
    assert st_v == 413 and js_v["error"] == "too_large"

    # Web Twin IntakeApp._body (DEFAULT_JSON_CAP = 64 KiB)
    ia = intake.IntakeApp(fake_tools, public_url=None, lan_cidrs=(), kit_api=FakeSpoolman(), host_ok=None)
    monkeypatch.setattr(ia, "_origin_ok", lambda req: True)
    ia_app = Starlette(routes=ia.routes())
    st_ia, js_ia = _asgi_call(ia_app, "POST", "/intake/api/add", cap=http_body.DEFAULT_JSON_CAP, headers={"content-type": "application/json", "origin": "https://testserver"})
    assert st_ia == 413 and js_ia["error"] == "too_large"


def test_a_body_over_the_cap_with_a_stop_given_raises_body_too_large():
    async def run():
        async def receive():
            return {"type": "http.request", "body": b"x" * 200, "more_body": False}

        request = Request({"type": "http", "method": "POST", "headers": []}, receive)
        return await http_body.read_json_object(request, 128, stop=asyncio.Event())

    with pytest.raises(http_body.BodyTooLarge):    # itself, not wrapped in a group
        asyncio.run(run())


UPLOAD_CAP = 8 * 3 * 1024 * 1024 + 256 * 1024    # a whole photo form: 8 photos of 3 MiB and the fields
BOUNDARY = "fkbound"    # the multipart boundary of the made-up photo forms


def _photo_part(data: bytes) -> bytes:
    return (f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="photos"; filename="p.jpg"\r\n'
            "Content-Type: image/jpeg\r\n\r\n").encode("ascii") + data


@pytest.fixture(params=["hub", "web_unit"])
def label_read(request, env, monkeypatch):
    """(app, origin headers, charged reads, reads made) of the phone web app's label read, as each service serves it."""
    pytest.importorskip("mcp")
    config.save({"modules": {"web": True, "ai_intake": True},
                 "web": {"public_url": "https://testserver/filament", "lan": ["192.168.1.0/24"]}})
    charged, reads = [], []

    def read_labels(sm, images, *args, charge, **kwargs):
        charge()
        reads.append([len(i) for i in images])
        return {"items": []}

    monkeypatch.setattr(label_intake, "read_labels", read_labels)
    monkeypatch.setattr(label_intake, "read_context", lambda *args, **kwargs: {})
    monkeypatch.setattr(intake.IntakeApp, "_make_cap_charge", lambda self: lambda: charged.append(1))
    if request.param == "hub":
        monkeypatch.setattr(setup_page, "host_ok", lambda *args: True)
        app = api.create_app(object())    # no inventory is asked: the read itself is stood in for
    else:
        app = web_app.build_app(sm=object(), kit_api=object(), claude=object())
    headers = {"host": "testserver", "origin": "https://testserver",
               "content-type": f"multipart/form-data; boundary={BOUNDARY}"}
    return app, headers, charged, reads


@pytest.mark.parametrize("length", [str(UPLOAD_CAP + 1), None, "100"], ids=["declared_over", "no_length", "false_length"])
def test_label_read_stops_a_photo_form_over_the_limit(label_read, length):
    app, headers, charged, reads = label_read
    if length is not None:
        headers = {**headers, "content-length": length}
    status, reply = _asgi_call(app, "POST", "/intake/api/read", cap=UPLOAD_CAP, chunk_size=65536, headers=headers,
                               start=_photo_part(b"\xff\xd8\xff\xe0"))
    assert status == 413
    assert reply == {"error": "too_large", "message": "Request too large."}
    assert charged == [] and reads == []


def test_label_read_takes_eight_photos_of_three_mib(label_read):
    app, headers, charged, reads = label_read
    photo = b"\xff\xd8\xff" + bytes(3 * 1024 * 1024 - 3)
    body = b"\r\n".join([_photo_part(photo)] * 8)
    body += f'\r\n--{BOUNDARY}\r\nContent-Disposition: form-data; name="hint"\r\n\r\n{"h" * 500}\r\n--{BOUNDARY}--\r\n'.encode("ascii")
    status, reply = _asgi_call(app, "POST", "/intake/api/read", cap=UPLOAD_CAP, chunk_size=65536, body=body,
                               headers={**headers, "content-length": str(len(body))})
    assert status == 200, reply
    assert reads == [[len(photo)] * 8] and charged == [1]


SIGN_IN_ORIGIN = "https://mcp.example.test"    # the origin of the sign-in page under test
SIGN_IN_PASS = "correct horse battery"    # its passphrase


@pytest.fixture
def sign_in(env):
    """(app, a pending sign-in's id, the lockout) of the connector's /login page."""
    pytest.importorskip("mcp")
    passfile = env / "etc" / "web_passphrase"
    passfile.write_text(auth.hash_passphrase(SIGN_IN_PASS) + "\n", encoding="utf-8")
    store, lockout = auth.Store(env / "state" / "oauth.xml"), auth.Lockout()
    store.pending["r1"] = {"t": time.time(), "client_id": "c1", "client_name": "Claude", "params": {
        "scopes": ["filament"], "code_challenge": "x", "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
        "redirect_uri_provided_explicitly": True}}
    routes = auth.login_routes(store, SIGN_IN_ORIGIN + "/filament", passfile, lan_cidrs=["192.168.1.0/24"],
                               lockout=lockout)
    return Starlette(routes=routes), "r1", lockout


@pytest.mark.parametrize("length", [str(http_body.DEFAULT_JSON_CAP + 1), None, "100"],
                         ids=["declared_over", "no_length", "false_length"])
def test_sign_in_stops_a_form_over_the_limit(sign_in, length):
    app, rid, lockout = sign_in
    headers = {"origin": SIGN_IN_ORIGIN, "content-type": "application/x-www-form-urlencoded"}
    if length is not None:
        headers["content-length"] = length
    for _ in range(auth.LOCK_MAX + 1):    # none of them counts as a wrong passphrase
        status, page = _asgi_call(app, "POST", "/login", cap=http_body.DEFAULT_JSON_CAP, headers=headers,
                                  start=f"req={rid}&passphrase=".encode("ascii"), as_json=False)
        assert status == 413 and "Request too large." in page
    form = f"req={rid}&passphrase={SIGN_IN_PASS.replace(' ', '+')}".encode("ascii")
    status, _ = _asgi_call(app, "POST", "/login", cap=http_body.DEFAULT_JSON_CAP, body=form, as_json=False,
                           headers={"origin": SIGN_IN_ORIGIN, "content-type": "application/x-www-form-urlencoded"})
    assert status == 302    # the pending sign-in stayed usable


@pytest.mark.parametrize(("client", "origin"), [("203.0.113.9", SIGN_IN_ORIGIN), ("127.0.0.1", "https://evil.example")],
                         ids=["away", "other_origin"])
def test_sign_in_refuses_a_stranger_before_reading_the_body(sign_in, client, origin):
    app, rid, _ = sign_in
    handed: list[int] = []
    status, _ = _asgi_call(app, "POST", "/login", cap=http_body.DEFAULT_JSON_CAP, client=client, handed=handed,
                           headers={"origin": origin, "content-type": "application/x-www-form-urlencoded",
                                    "content-length": str(http_body.DEFAULT_JSON_CAP + 1)},
                           start=f"req={rid}&passphrase=".encode("ascii"), as_json=False)
    assert status == 403 and handed == []
