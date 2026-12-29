"""web.app: the MCP endpoint through the SDK client over the ASGI app, /health, and the phone intake app
(sign-in, dry-run add, add + tag link, open), LAN-only, Origin and CSP."""
from __future__ import annotations

import json
import re
from pathlib import Path

import anyio
import pytest

pytest.importorskip("mcp")

import httpx2  # noqa: E402
from fakes import readers_fake  # noqa: E402
from fakes.claude_fake import FakeClaude  # noqa: E402
from mcp.client.client import Client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from spoolwarden import config, inventory, modules, tags, tagsources  # noqa: E402
from spoolwarden.profiles import statexml  # noqa: E402
from spoolwarden.spoolman import Spoolman  # noqa: E402
from spoolwarden.web import __main__ as web_main  # noqa: E402
from spoolwarden.web import app as web_app, auth  # noqa: E402
from test_shared_files import INTAKE_CSP, INTAKE_CSP_PRINTERS, check_files, check_sprite_first  # noqa: E402

PUBLIC = "https://mcp.example.test/filament"
ORIGIN = "https://mcp.example.test"
BASE = "/filament/intake"
HOME = ("192.168.1.20", 50000)
AWAY = ("203.0.113.9", 50000)
PASS = "correct horse battery"
UID = "a:b:c:d:e:f:1"
JPEG = b"\xff\xd8\xff\xe0" + b"x" * 100
TOOLS = {"find_spools", "add_spools", "tag_state", "open_spool", "preset_status", "list_lines", "find_parents",
         "add_filaments_to_line", "add_line", "generate", "printer_slots", "printer_set_slot"}
RULES = {"pla_location": "Rack 1", "box_prefix": "Storage box ", "box_count": 2,
         "overflow": "Overflow", "sealed_location": "Sealed stock"}
READ = {"questions": ["which grey?"], "items": [{
    "photos": [0], "existing_filament_id": None, "vendor": "OVERTURE", "name": "PETG Black", "material": "PETG",
    "color_hex": "111111", "net": 1000, "tare": 155, "density": 1.27, "count": 1, "nozzle": 240, "bed": 75,
    "nozzle_range": "230-250", "bed_range": "70-80", "lot": None, "note": "SKU X", "estimates": [],
    "sealed": True, "sealed_reason": "in bag", "line": "PETG"}]}


@pytest.fixture(autouse=True)
def _sse_not_shutting_down():
    """sse_starlette keeps a process-wide "server is exiting" flag that its uvicorn hook sets on handle_exit
    (test_main_wiring calls it); once set, every SSE reply closes at once. A real process only sets it on its
    own shutdown, so reset it for these tests."""
    from sse_starlette.sse import AppStatus
    AppStatus.should_exit = False
    yield
    AppStatus.should_exit = False


@pytest.fixture
def readers():
    data = readers_fake.new_data()
    with readers_fake.Served(readers_fake.app(data)) as url:
        yield data, url


@pytest.fixture
def env(tmp_path, monkeypatch, readers):
    for name in ("etc", "state", "opt"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    tagsources._failed.clear()
    data, url = readers
    mods = {n: True for n in modules.MODES["server"]}
    mods["web"] = mods["ai_intake"] = True
    config.save({"placement": RULES, "modules": mods, "tag_sources": [{"name": "printer", "url": url + "/last-tag"}],
                 "web": {"public_url": PUBLIC, "lan": ["192.168.1.0/24"]}})
    (tmp_path / "etc" / "web_passphrase").write_text(auth.hash_passphrase(PASS) + "\n", encoding="utf-8")
    (tmp_path / "etc" / "anthropic_key").write_text("test-key\n", encoding="utf-8")
    return data


@pytest.fixture
def sm(spoolman_url, env):
    s = Spoolman(spoolman_url)
    s.ensure_fields()
    return s


@pytest.fixture
def store(env):
    return auth.Store(web_app.oauth_file())


@pytest.fixture
def lockout():
    return auth.Lockout()


@pytest.fixture
def fake():
    return FakeClaude(READ)


class CapKit:
    """The kit API's label-read cap and order routes, served from the kit's own ReadCap as api.py does. With `sm`, adding
    and opening spools goes to a real Hub on that inventory, as the web unit asks it on this computer."""

    def __init__(self, sm=None):
        self._sm, self._hub = sm, None    # the Hub's inventory, and the Hub once it was asked

    def _ask_hub(self, path, body):
        from spoolwarden import api, pairing, web_access
        from spoolwarden.web import slots
        if self._hub is None:
            pairing.make_cert("fkhost", [], config.paths().etc)
            token = slots.pair_token(config.paths().state / "kit_token", web_access.WEB_ROLE, slots.DEVICE_NAME)
            self._hub = TestClient(api.create_app(sm=self._sm), client=("127.0.0.1", 50000), headers={"Authorization": f"Bearer {token}"})
        r = self._hub.post(path, json=body)
        if r.status_code >= 400:
            refusal = slots.SlotError(r.json().get("message") or "refused", code=r.json().get("error"), http=r.status_code)
            refusal.reply = r.json()
            raise refusal
        return r.json()

    def _cap(self):
        from spoolwarden import intake
        return intake.ReadCap(config.paths().state / "reads.json", config.load()["reads_per_day"])

    def post(self, path, body):
        from spoolwarden import intake
        from spoolwarden.web.slots import SlotError
        if path == "/api/intake/cap/take":
            try:
                return {"ok": True, "ticket": self._cap().take("web (MCP)")}
            except intake.CapReached as e:
                raise SlotError(str(e), code="daily_cap", http=429) from None
        if path == "/api/intake/cap/refund":
            if self.refund_down:
                raise SlotError("the kit server did not answer", code="unreachable")
            try:
                self._cap().refund(body.get("ticket"), "web (MCP)")
            except intake.RefundRefused as e:
                raise SlotError(str(e), code="refund_refused", http=409) from None
            return {"ok": True}
        if self._sm is not None and path in ("/api/web/add", "/api/web/open"):
            return self._ask_hub(path, body)
        raise SlotError("the kit server answered 404", http=404)

    refund_down = orders_down = False

    def get(self, path):
        from spoolwarden.web.slots import SlotError
        if path == "/api/intake/orders":
            if self.orders_down:
                raise SlotError("the kit server answered 401", code="unpaired", http=401)
            return {"orders": None}
        raise SlotError("the kit server answered 404", http=404)


@pytest.fixture
def app(sm, store, lockout, fake):
    return web_app.build_app(sm=sm, store=store, lockout=lockout, claude=fake, kit_api=CapKit(sm))


def _token(store) -> str:
    return auth.Provider(store, PUBLIC)._issue("client-1", ["filament"], None).access_token


# ---------- MCP ----------

MCP_TIMEOUT = 60.0         # seconds the test client waits for a reply, as a real MCP client does


def _mcp(app, token, fn):
    """Run `fn(client)` against the app served by uvicorn on 127.0.0.1 (real HTTP + SSE and the app's own
    lifespan); the Host header is the public host, as nginx passes it."""
    async def main(url):
        # httpx's default 5 s read timeout is less than a tool call can take on a loaded test machine: the reply
        # was cut off as "SSE stream ended without a response" (test_mcp_calls_reach_kit, the flaky list)
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}",
                                               "Host": "mcp.example.test"}, timeout=MCP_TIMEOUT) as hc:
            async with Client(streamable_http_client(url + "/mcp", http_client=hc), mode="legacy") as c:
                return await fn(c)
    with readers_fake.Served(app) as url:
        return anyio.run(main, url)


def test_mcp_handshake_and_tools_list(app, store):
    async def run(c):
        listed = await c.list_tools()
        return c.instructions, {t.name: t for t in listed.tools}
    instructions, tools = _mcp(app, _token(store), run)
    assert set(tools) == TOOLS
    assert "find_spools" in instructions and "'Rack 1'" in instructions
    assert tools["find_spools"].annotations.read_only_hint is True
    assert tools["add_spools"].annotations.read_only_hint is False
    props = tools["open_spool"].input_schema["properties"]
    assert set(props) == {"spool", "filament", "location", "gross", "remaining", "humidity", "force", "dry_run"}
    assert set(tools["printer_set_slot"].input_schema["properties"]) == {"spool", "slot", "dry_run", "printer"}
    assert set(tools["add_line"].input_schema["properties"]) == {"name", "vendor", "filament_ids", "orca_parent",
                                                                 "bs_template"}


def test_mcp_calls_reach_kit(app, store):
    async def run(c):
        added = await c.call_tool("add_spools", {"items": [{
            "vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "net": 1000, "tare": 213, "density": 1.24,
            "count": 1}], "dry_run": False})
        found = await c.call_tool("find_spools", {"query": "sunlu"})
        refused = await c.call_tool("open_spool", {})
        return added, found, refused
    added, found, refused = _mcp(app, _token(store), run)
    assert not added.is_error and len(json.loads(added.content[0].text)["spool_ids"]) == 1
    assert json.loads(found.content[0].text)["matches"] == 1
    assert refused.is_error and "exactly one of spool or filament" in refused.content[0].text


def test_mcp_a_slow_tool_call_still_gets_its_answer(app, store, monkeypatch):
    """The flaky test_mcp_calls_reach_kit (reproduced under load: 'SSE stream ended without a response'): a tool
    call longer than the test client's read timeout lost its answer. Real clients wait; so does the test's."""
    import time
    from spoolwarden import inventory
    slow = inventory.add_and_link

    def add_and_link(*a, **kw):
        time.sleep(6)                                     # past httpx's default 5 s read timeout
        return slow(*a, **kw)
    monkeypatch.setattr(inventory, "add_and_link", add_and_link)

    async def run(c):
        return await c.call_tool("add_spools", {"items": [{
            "vendor": "SUNLU", "name": "PLA+ Grey", "material": "PLA", "net": 1000, "tare": 213, "density": 1.24,
            "count": 1}], "dry_run": True})
    added = _mcp(app, _token(store), run)
    assert not added.is_error, added.content[0].text


def test_mcp_needs_token_host_and_origin(app, store):
    tok = _token(store)
    with TestClient(app, base_url=ORIGIN, client=AWAY) as c:
        assert c.post("/mcp", json={}).status_code == 401
        h = {"Authorization": f"Bearer {tok}", "Accept": "application/json, text/event-stream",
             "Content-Type": "application/json"}
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
        assert c.post("/mcp", json=init, headers={**h, "Origin": "https://evil.example"}).status_code == 403
        assert c.post("/mcp", json=init, headers={**h, "Host": "evil.example"}).status_code in (400, 421)
        assert c.post("/mcp", json=init, headers={**h, "Origin": "https://claude.ai"}).status_code == 200


def test_health(app):
    with TestClient(app, base_url=ORIGIN, client=AWAY) as c:
        r = c.get("/health")
    assert r.status_code == 200 and r.text == "ok"


def test_uvicorn_options_trust_only_local_proxy():
    o = web_main.uvicorn_options({"web": {"port": 8101}})
    assert o["host"] == "127.0.0.1" and o["port"] == 8101 and o["proxy_headers"] is True
    assert o["forwarded_allow_ips"] == "127.0.0.1" and o["workers"] == 1


def test_build_app_needs_public_url(sm):
    cfg = config.load()
    cfg["web"]["public_url"] = None
    with pytest.raises(web_app.NotConfigured):
        web_app.build_app(cfg, sm=sm)


# ---------- phone intake app ----------

def _client(app, who=HOME):
    return TestClient(app, base_url=ORIGIN, client=who)


def test_shared_files_are_served_and_the_sprite_comes_first(app):
    with _client(app) as c:
        r = c.get("/intake")
        check_sprite_first(r.text, "<div id=app>")                              # the shell replaces it
        assert r.headers["content-security-policy"] in (INTAKE_CSP, INTAKE_CSP_PRINTERS)
        check_files(c.get, "/intake")
        head = r.text.split("<body")[0]                                         # theme first, then tokens, components, own
        links = ["/intake/manifest-light.webmanifest", "/intake/shared/theme-init.js", "/intake/shared/tokens.css",
                 "/intake/shared/components.css", "/intake/app.css"]
        assert [head.index(x) for x in links] == sorted(head.index(x) for x in links)
        # the catalogue and the shared script load after the stylesheets and before the page's own scripts
        order = ["/intake/shared/components.css", "/intake/app.css", "/intake/shared/strings.js",
                 "/intake/shared/components.js", "/intake/app.js"]
        assert [r.text.index(x) for x in order] == sorted(r.text.index(x) for x in order)
        assert r.text.index("/intake/shared/strings.js") < r.text.index("/intake/shared/components.js")
        assert re.search(r"<title>[^<]+</title>", head) and "Spool intake" not in r.text   # the shell adds the page and the Hub
        for name in ("theme-init.js", "tokens.css", "components.css"):
            assert c.get(f"/intake/shared/{name}").status_code == 200
    away = _client(app, AWAY)                                   # no lifespan: the app ran once above
    assert away.get("/intake/shared/tokens.css").status_code == 200   # the refusal page's files
    assert away.get("/intake/shared/strings.js").status_code == 403


def test_page_needs_no_sign_in_and_has_csp(app):
    with _client(app) as c:
        r = c.get("/intake")
        assert r.status_code == 200 and "Passphrase" not in r.text and "Sign out" not in r.text
        assert f"src='{BASE}/app.js'" in r.text and f"data-base='{BASE}'" in r.text
        assert "data-sealed='Sealed stock'" in r.text and "Rack 1" in r.text
        csp = r.headers["content-security-policy"]
        assert "default-src 'none'" in csp and "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
        assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
        assert "set-cookie" not in r.headers
        assert c.get("/intake/app.js").text.startswith("// Spoolwarden web intake app entrypoint")
        assert c.get("/intake/icon.png").content[:4] == bytes([0x89]) + b"PNG"
        assert c.get("/intake/manifest-light.webmanifest").json()["start_url"] == BASE


def _tokens(look="console"):
    data = json.loads((Path(__file__).resolve().parents[2] / "tokens" / "tokens.json").read_text(encoding="utf-8"))
    return data["themes"][look]


def _metas(text, name):
    return re.findall(rf"<meta name={name} content='([^']*)'(?: media='([^']*)')?>", text)


def _body_attrs(text):
    return dict(re.findall(r"data-([a-z-]+)='([^']*)'", re.search(r"<body ([^>]*)>", text).group(1)))


def _home_client(sm, host="hub.local:8710", ok=True):
    from starlette.applications import Starlette
    from spoolwarden.web import mcp_tools
    from spoolwarden.web.intake import IntakeApp
    tools = mcp_tools.Tools(sm, kit_api=CapKit(), kit_writes=True)
    routes = IntakeApp(tools, public_url=None, lan_cidrs=["192.168.1.0/24"], push=False, host_ok=lambda r: ok).routes()
    return TestClient(Starlette(routes=routes), base_url=f"https://{host}", client=HOME)


def test_page_head_has_two_theme_colours_and_the_catalogue_name(app):
    names = json.loads((Path(__file__).resolve().parents[2] / "strings" / "en.json").read_text(encoding="utf-8"))
    light, dark = _tokens()["light"], _tokens()["dark"]
    with _client(app) as c:
        text = c.get("/intake").text
        assert _metas(text, "theme-color") == [(light["surface"], "(prefers-color-scheme: light)"),
                                              (dark["surface"], "(prefers-color-scheme: dark)")]
        assert _metas(text, "apple-mobile-web-app-title") == [(names["app_name"], "")]
        assert "<meta name=apple-mobile-web-app-status-bar-style content=default>" in text
        assert f"<link rel=manifest href='{BASE}/manifest-light.webmanifest'>" in text
        for appearance, colours in (("light", light), ("dark", dark)):
            m = c.get(f"/intake/manifest-{appearance}.webmanifest")
            j = m.json()
            assert m.headers["content-type"].startswith("application/manifest+json")
            assert j["name"] == j["short_name"] == names["app_name"] and j["display"] == "standalone"
            assert j["theme_color"] == colours["surface"] and j["background_color"] == colours["bg"]
            assert j["start_url"] == j["scope"] == BASE
            assert [(i["sizes"], i["src"]) for i in j["icons"]] == [("180x180", f"{BASE}/icon.png"),
                                                                    ("512x512", f"{BASE}/icon-512.png")]
        assert c.get("/intake/icon-512.png").content[:4] == bytes([0x89]) + b"PNG"
        old = c.get("/intake/manifest.webmanifest")          # home-screen apps added before keep their manifest
        assert old.status_code == 200 and old.json() == c.get("/intake/manifest-light.webmanifest").json()


def test_public_page_has_hub_name_presets_and_no_hub_page_address(app, env):
    with _client(app) as c:
        r = c.get("/intake")
        a = _body_attrs(r.text)
        assert a["hub"] == config.load()["server_name"] and "hub-page" not in a
        assert a["presets"] == "1" and a["spool-edit"] == "1"
        assert a["base"] == BASE and a["history"] == "0" and a["ai"] == "1"      # today's attributes stay
        assert r.headers["content-security-policy"] in (INTAKE_CSP, INTAKE_CSP_PRINTERS)


def test_presets_attribute_follows_the_module(app, env):
    cfg = config.load()
    cfg["modules"]["presets"] = False
    config.save(cfg)
    with _client(app) as c:
        assert _body_attrs(c.get("/intake").text)["presets"] == "0"


def test_home_page_names_the_hub_page_by_the_address_it_was_opened_at(sm):
    with _home_client(sm) as c:
        r = c.get("/intake")
        a = _body_attrs(r.text)
        assert a["hub-page"] == "https://hub.local:8710/setup" and a["history"] == "1" and a["base"] == "/intake"
        assert r.headers["content-security-policy"] in (INTAKE_CSP, INTAKE_CSP_PRINTERS)
        assert c.get("/intake/manifest-dark.webmanifest").json()["start_url"] == "/intake"
    with _home_client(sm, ok=False) as c:       # a name the Hub refuses gets no page, so no address
        assert c.get("/intake").status_code == 403


def test_no_sign_in_routes(app):
    with _client(app) as c:
        for path in ("/intake/login", "/intake/logout"):
            assert c.post(path, data={"passphrase": PASS}, headers={"Origin": ORIGIN}).status_code in (404, 405), path


def test_api_answers_without_a_session(app):
    with _client(app) as c:
        r = c.get("/intake/api/vendors")
        assert r.status_code == 200, r.text


def test_lan_only_refusal(app):
    with _client(app, AWAY) as c:
        for path in ("/intake", "/intake/api/find", "/intake/api/vendors", "/login", "/authorize"):
            r = c.get(path)
            assert r.status_code == 403 and "home network" in r.text, path
        r = c.post("/intake/api/add", json={"items": [], "dry_run": True}, headers={"Origin": ORIGIN})
        assert r.status_code == 403


def test_origin_refusal(app):
    with _client(app) as c:
        r = c.post("/intake/api/add", json={"items": [], "dry_run": True}, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403 and r.json()["error"] == "bad origin"
        assert c.post("/intake/api/add", json={"items": []}).status_code == 403   # no Origin at all


def test_add_and_open_refusals_name_their_field(app):
    with _client(app) as c:
        post = {"headers": {"Origin": ORIGIN}}
        r = c.post("/intake/api/add", json={"items": []}, **post)
        assert r.status_code == 400 and r.json()["field"] == "items" and r.json()["error"] == "no items"
        r = c.post("/intake/api/open", json={"spool": "x"}, **post)
        assert r.status_code == 400 and r.json()["field"] == "spool"
        r = c.post("/intake/api/open", json={"spool": 1, "gross": "heavy"}, **post)
        assert r.status_code == 400 and r.json()["field"] == "gross"
        r = c.post("/intake/api/add", json={"items": []}, headers={"Origin": "https://evil.example"})
        assert "field" not in r.json()                                  # bad origin: about no field


def test_read_add_link_open_flow(app, env, sm, fake):
    data = env
    with _client(app) as c:
        post = {"headers": {"Origin": ORIGIN}}
        # label read: a fresh unknown tap on the reader makes the pictured spool an opened one
        data["tag"] = {"status": "ok", "nfc_id": UID, "read_at_unix": 1, "age_seconds": 8}
        r = c.post("/intake/api/read", files=[("photos", ("a.jpg", JPEG, "image/jpeg"))], data={"hint": "one"}, **post)
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["tag"]["nfc_id"] == UID and res["items"][0]["sealed"] is False
        assert res["questions"] == ["which grey?"] and fake.calls
        items = [dict(it, location="") for it in res["items"]]
        # dry run: nothing written
        r = c.post("/intake/api/add", json={"items": items, "dry_run": True, "link_tag": UID}, **post)
        assert r.status_code == 200, r.text
        assert r.json()["spool_ids"] == [] and f"would link tag {UID}" in r.json()["output"]
        assert "call again" not in r.json()["output"]       # that sentence is for an MCP client, not the page
        assert sm.get("spool") == []
        # add + link by the new spool's id
        r = c.post("/intake/api/add", json={"items": items, "dry_run": False, "link_tag": UID}, **post)
        assert r.status_code == 200, r.text
        (sid,) = r.json()["spool_ids"]
        s = sm.get(f"spool/{sid}")
        assert tags.stored(s) == UID and s["location"] == "Storage box 01" and s["first_used"]
        # a second, sealed spool to open with the next tap
        r = c.post("/intake/api/add", json={"items": [dict(items[0], sealed=True, name="PETG Red")],
                                            "dry_run": False}, **post)
        (sid2,) = r.json()["spool_ids"]
        uid2 = "4:1:2:3:4:5:6"
        data["tag"] = {"status": "ok", "nfc_id": uid2, "read_at_unix": 2, "age_seconds": 3}
        t = c.get("/intake/api/tag").json()
        assert t["nfc_id"] == uid2 and "not linked" in t["text"] and t["reader"] == "printer"
        found = c.get("/intake/api/find", params={"q": "overture red", "sealed": "1"}).json()
        assert found["filaments"][0]["spools"][0]["spool_id"] == sid2
        r = c.post("/intake/api/open", json={"spool": sid2, "gross": "1100", "location": "", "humidity": "41",
                                             "dry_run": True}, **post)
        assert r.status_code == 200 and tags.stored(sm.get(f"spool/{sid2}")) is None
        assert "call again" not in r.json()["output"] and r.json()["dry"] is True
        r = c.post("/intake/api/open", json={"spool": sid2, "gross": "1100", "location": "", "humidity": "41",
                                             "dry_run": False}, **post)
        assert r.status_code == 200, r.text
        s2 = sm.get(f"spool/{sid2}")
        assert tags.stored(s2) == uid2 and s2["remaining_weight"] == 945 and s2["location"] == "Storage box 02"
        assert json.loads(s2["extra"]["box_humidity"]) == 41
        # the first tag again on another spool: refused (no force from the phone)
        data["tag"] = {"status": "ok", "nfc_id": UID, "read_at_unix": 3, "age_seconds": 1}
        r = c.post("/intake/api/open", json={"spool": sid2, "dry_run": False}, **post)
        assert r.status_code == 409 and "already" in r.json()["error"]


def test_bad_inputs_are_400(app):
    with _client(app) as c:
        post = {"headers": {"Origin": ORIGIN}}
        r = c.post("/intake/api/add", json={"items": [{"vendor": "X", "name": "Y", "material": "PLA"}]}, **post)
        assert r.status_code == 400 and "net" in r.json()["error"]
        assert c.post("/intake/api/open", json={"spool": "x"}, **post).status_code == 400
        r = c.post("/intake/api/read", files=[("photos", ("a.heic", b"\x89PNG....", "image/heic"))], **post)
        assert r.status_code == 400 and "a.heic" in r.json()["error"]


def test_start_pairs_for_the_bridge_and_ignores_an_old_slot_service(env, monkeypatch):
    from spoolwarden import pairing
    from spoolwarden.web import slots
    pairing.make_cert("fkhost", [], config.paths().etc)
    cfg = config.load()                                          # printers on, no slot_service
    kit = web_main.kit_api_at_start(cfg)
    assert isinstance(kit, slots.KitApi)
    assert [d["name"] for d in pairing.devices()] == ["web (MCP)"]
    assert (config.paths().web / "kit_token").is_file()
    # a slot_service left from the old standalone scanner is ignored: the printer tools are the kit's bridge
    cfg["slot_service"] = {"state_url": "http://x/api/state", "set_url": "http://x/set", "token_file": "/x"}
    assert isinstance(web_main.kit_api_at_start(cfg), slots.KitApi)
    cfg["modules"]["printers"] = False
    assert web_main.kit_api_at_start(cfg) is None


def test_start_survives_a_pairing_failure(env, caplog):
    import logging
    # no server certificate: pairing fails; logged, the unit still starts
    with caplog.at_level(logging.ERROR, logger="spoolwarden"):
        assert web_main.kit_api_at_start(config.load()) is not None
    assert any("cannot pair" in r.getMessage() for r in caplog.records)


# ---------- fix round 1 ----------

def test_web_numbers_and_line_bodies_are_checked(app, sm):
    with _client(app) as c:
        post = {"headers": {"Origin": ORIGIN}}
        for bad in ("nan", "inf", "-Infinity"):
            r = c.post("/intake/api/open", json={"spool": 1, "gross": bad, "dry_run": True}, **post)
            assert r.status_code == 400 and "gross" in r.json()["error"], bad
        for path, body in (("line_add", {}), ("line_add", {"line": "X", "ids": "1"}),
                           ("line_add", {"line": 5, "ids": [1]}), ("line_new", {"name": "A B", "ids": [1]}),
                           ("line_new", {"name": "A B", "vendor": "A", "ids": [True], "bs_template": "x"})):
            r = c.post(f"/intake/api/{path}", json=body, **post)
            assert r.status_code == 400, (path, body, r.text)


def test_web_unexpected_errors_are_generic(app, monkeypatch, caplog):
    import logging
    from spoolwarden.web import mcp_tools as mt

    def boom(self, *a, **kw):
        raise KeyError("secret detail")
    monkeypatch.setattr(mt.Tools, "find_spools", boom)
    with _client(app) as c:
        with caplog.at_level(logging.ERROR, logger="spoolwarden"):
            r = c.get("/intake/api/find")
    assert r.status_code == 500 and "secret detail" not in r.text
    assert any("intake" in rec.getMessage() for rec in caplog.records)


def test_web_read_refunds_only_when_claude_was_not_reached(app, sm, fake, monkeypatch):
    from spoolwarden.spoolman import SpoolmanError
    reads = config.paths().state / "reads.json"

    def count():
        return len(statexml.read_list(reads) or [])
    with _client(app) as c:
        post = {"headers": {"Origin": ORIGIN}}
        photo = [("photos", ("a.jpg", JPEG, "image/jpeg"))]
        fake.raises = RuntimeError("Claude blew up after the call")       # Claude was reached: no refund
        assert c.post("/intake/api/read", files=photo, **post).status_code == 500
        assert count() == 1
        fake.raises = None
        orig = sm.get

        def down(path, *a, **kw):
            if "filament" in path:
                raise SpoolmanError("spoolman_unreachable", status=None)
            return orig(path, *a, **kw)
        monkeypatch.setattr(sm, "get", down)                             # catalog fetch fails: refunded
        r = c.post("/intake/api/read", files=photo, **post)
        assert r.status_code == 400 and count() == 1


def test_web_read_gives_the_cap_back_when_claude_is_unreachable(app, fake):
    import anthropic
    reads = config.paths().state / "reads.json"
    fake.raises = anthropic.APIConnectionError(request=None)
    with _client(app) as c:
        r = c.post("/intake/api/read", files=[("photos", ("a.jpg", JPEG, "image/jpeg"))],
                   headers={"Origin": ORIGIN})
    assert r.status_code >= 400
    assert not reads.exists() or len(json.loads(reads.read_text())) == 0


def test_web_read_goes_on_without_orders_when_the_kit_cannot_give_them(sm, store, lockout, fake):
    kit = CapKit()
    kit.orders_down = True
    app = web_app.build_app(sm=sm, store=store, lockout=lockout, claude=fake, kit_api=kit)
    with _client(app) as c:
        r = c.post("/intake/api/read", files=[("photos", ("a.jpg", JPEG, "image/jpeg"))],
                   headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    assert fake.calls


def test_web_read_failed_refund_never_hides_the_spoolman_error(sm, store, lockout, fake, monkeypatch, caplog):
    from spoolwarden.spoolman import SpoolmanError
    kit = CapKit()
    kit.refund_down = True
    app = web_app.build_app(sm=sm, store=store, lockout=lockout, claude=fake, kit_api=kit)
    orig = sm.get

    def down(path, *a, **kw):
        if "filament" in path:
            raise SpoolmanError("spoolman_unreachable", status=None)
        return orig(path, *a, **kw)
    monkeypatch.setattr(sm, "get", down)
    with _client(app) as c:
        r = c.post("/intake/api/read", files=[("photos", ("a.jpg", JPEG, "image/jpeg"))],
                   headers={"Origin": ORIGIN})
    assert r.status_code == 400 and "the inventory is not reachable" in r.text.lower(), r.text
    # the cap is taken only just before a cloud read, after the catalog fetch: Spoolman down uses no read at all
    from spoolwarden import intake
    assert intake.reads_today(config.paths().state / "reads.json") == 0


def test_ai_off_page_hides_reading_and_manual_add_works(app, env, sm):
    """R1: without ai_intake the page says so (no photo read), label reading is refused, and a spool added by
    hand (vendor, name, material, weights; or an existing filament picked from the list) is saved."""
    cfg = config.load()
    cfg["modules"]["ai_intake"] = False
    config.save(cfg)
    with _client(app) as c:
        post = {"headers": {"Origin": ORIGIN}}
        assert "data-ai='0'" in c.get("/intake").text
        r = c.post("/intake/api/read", files=[("photos", ("a.jpg", JPEG, "image/jpeg"))], **post)
        assert r.status_code == 400 and "Label reading is off" in r.json()["error"]
        item = {"vendor": "Elegoo", "name": "PLA Red", "material": "PLA", "net": "1000", "tare": "160",
                "density": "1.24", "count": "2", "sealed": True, "location": "", "color_hex": "cc0000"}
        r = c.post("/intake/api/add", json={"items": [item], "dry_run": False}, **post)
        assert r.status_code == 200, r.text
        assert len(r.json()["spool_ids"]) == 2
        fils = c.get("/intake/api/filaments", params={"q": "elegoo"}).json()["filaments"]
        assert [(f["vendor"], f["name"], f["tare"], f["spools"]) for f in fils] == [("Elegoo", "PLA Red", 160, 2)]
        assert [v["name"] for v in c.get("/intake/api/vendors").json()["vendors"]] == ["Elegoo"]
        cfg["modules"]["ai_intake"] = True
        config.save(cfg)
        assert "data-ai='1'" in c.get("/intake").text


# ---------- R1 minors: the manual add's picker ----------

def test_picker_tare_falls_back_to_the_vendor_and_vendorless_filaments_are_listed(app, sm):
    v = sm.post("vendor", {"name": "SUNLU", "empty_spool_weight": 213})
    sm.post("filament", {"name": "PLA+ Grey", "vendor_id": v["id"], "material": "PLA+", "density": 1.24})
    sm.post("filament", {"name": "PETG Blue", "vendor_id": v["id"], "material": "PETG", "density": 1.27,
                         "spool_weight": 180})
    sm.post("filament", {"name": "Mystery PLA", "material": "PLA", "density": 1.24})
    with _client(app) as c:
        fils = c.get("/intake/api/filaments").json()["filaments"]
    by = {f["name"]: f for f in fils}
    assert by["PLA+ Grey"]["tare"] == 213             # no spool weight of its own: the vendor's empty spool
    assert by["PETG Blue"]["tare"] == 180             # its own wins
    assert by["Mystery PLA"]["vendor"] == "" and by["Mystery PLA"]["tare"] is None   # listed, not dropped


def test_picker_routes_refuse_off_lan(app):
    with _client(app, AWAY) as c:
        for path in ("/intake/api/filaments", "/intake/api/vendors", "/intake/api/presets", "/intake/api/parents",
                     "/intake/api/tag"):
            r = c.get(path)
            assert r.status_code == 403 and "home network" in r.text, path


def _node():
    import shutil
    return shutil.which("node")


@pytest.mark.skipif(not _node(), reason="needs node")
def test_density_lookup_matches_by_prefix():
    """A material with no exact entry gets the density of the longest known material it starts with."""
    import re
    import subprocess
    from pathlib import Path
    src = (Path(web_app.__file__).parent / "static" / "app-core.js").read_text(encoding="utf-8")
    table = re.search(r"^(?:export )?(const DENSITY = .*?;)$", src, re.M).group(1)
    fn = re.search(r"^(?:export )?(function densityFor\(.*?^})$", src, re.M | re.S).group(1)
    probe = ["PLA", "pla+", "PLA Silk", "PETG-CF", "PA6-GF", "ASA", "Wood", "", " petg ", "PCTG", "pctg-cf", "PC"]
    js = f"{table}\n{fn}\nconsole.log(JSON.stringify({json.dumps(probe)}.map(densityFor)));"
    out = subprocess.run([_node(), "-e", js], capture_output=True, encoding="utf-8", timeout=30, check=True).stdout
    assert json.loads(out) == [1.24, 1.24, 1.24, 1.27, 1.14, 1.07, None, None, 1.27, 1.23, 1.23, 1.2]


def test_picker_names_filaments_without_a_vendor():
    src = _add_src()
    assert 'SW.t("add_row_no_brand")' in src          # a filament without a brand is listed by its name, with a word for the brand


# ---------- Add spools in the new design ----------

def _add_src() -> str:
    """The Add spools modules of the web app."""
    from pathlib import Path
    static = Path(web_app.__file__).parent / "static"
    return "\n".join((static / n).read_text(encoding="utf-8") for n in ("app-add.js", "app-add-card.js", "app-add-helpers.js"))


def test_add_spools_keeps_every_action_of_today_and_the_requests():
    src = _add_src()
    for call in ('call("read", { form: fd })', 'const plain = { items: items.map(wire), dry_run: dry, link_tag: tag ? tag.nfc_id : null, read_id: readId };', 'res = await call("add", { body });',
                 'api("vendors")', "filaments?q=${encodeURIComponent(q)}", 'fd.append("hint"', 'fd.append("photos", p.blob, `photo${i}.jpg`)'):
        assert call in src, call
    assert "const ADD_MAX_PHOTOS = 8" in src and "MAX_EDGE / Math.max(" in src and 'c.toBlob(ok, "image/jpeg", QUALITY)' in src   # 8 photos, 1568 px, JPEG 0.85
    assert 'k[0] !== "_"' in src                                                    # the page's own keys never reach the Hub
    for feature in ("existing_filament_id: f.id", 'match: "existing filament"', 'match: "new filament"', "hand: true", "sealed_reason", "price_line", "densityFor(it.material)",
                    "getVendorTare().get(", "add_summary_error_preview", "add_added_set_up_presets", "add_replace_title", "link_tag"):
        assert feature in src, feature


def test_add_spools_keeps_the_draft_under_its_key_and_wraps_storage():
    src = _add_src()
    assert 'const ADD_DRAFT = "spoolwarden.draft.add", ADD_NEW' in src
    assert 'ADD_NEW = "spoolwarden.draft.add-new"' in src                         # work started while a draft waits has a slot of its own
    for call in ("localStorage.getItem(key)", "localStorage.setItem(key, text)", "localStorage.removeItem(key)", 'sessionStorage.getItem("spoolwarden.tab")'):
        i = src.index(call)
        assert "try {" in src[max(0, i - 160):i], call                              # every read and write is in a try
    assert 'addEventListener("pagehide", save)' in src and 'visibilityState === "hidden"' in src and "setTimeout(save, 400)" in src


def test_try_again_after_a_failed_read_or_a_failed_add_starts_that_request_again():
    from pathlib import Path
    src = _add_src()
    assert "again: read }" in src and "again: () => submit(true) }" in src       # a failed Add is tried again as a preview, never as a second Add
    shared = (Path(web_app.__file__).parent / "static" / "app-core.js").read_text(encoding="utf-8")
    assert "o.again || (() => act(box, label, fn, o))" in shared


def test_add_spools_texts_come_from_the_catalogue():
    import re
    from pathlib import Path
    keys = json.loads((Path(__file__).resolve().parents[2] / "strings" / "en.json").read_text(encoding="utf-8"))
    used = set(re.findall(r'SW\.t\(\s*"([a-z0-9_]+)"', _add_src()))
    assert used and not sorted(k for k in used if k not in keys)
    assert not [k for k in used if k.startswith("web_")]


# ---------- the public prefix (nginx strips it) ----------

def test_intake_with_a_slash_is_refused_off_the_lan(app):
    """The redirect itself (kept within the public prefix) is test_slash_redirects_stay_within_the_public_prefix."""
    assert _client(app, AWAY).get("/intake/", follow_redirects=False).status_code == 403


def test_router_streams_sse_under_the_public_prefix():
    """The Printers tab's live status (SSE) goes through the router's route: no buffering, and a read timeout far
    above the stream's keep-alive ping; /<name> without a slash gets nginx's own redirect to /<name>/ (a prefix
    location ending in a slash with proxy_pass)."""
    import re
    from pathlib import Path
    from spoolwarden.web import printers_app
    remote = Path(__file__).resolve().parents[2] / "install" / "remote"
    route = (remote / "route.template").read_text(encoding="utf-8")
    proxy = (remote / "mcp-proxy.conf").read_text(encoding="utf-8")
    assert re.search(r"location \^~ /@NAME@/ \{\s*proxy_pass http://127\.0\.0\.1:@PORT@/;", route)
    assert route.count("include /etc/nginx/mcp-proxy.conf;") == 3
    assert "proxy_buffering off;" in proxy and "proxy_cache off;" in proxy
    timeout = int(re.search(r"proxy_read_timeout (\d+)s;", proxy).group(1))
    assert timeout >= 10 * printers_app.PING_SECONDS
    assert 'proxy_set_header Connection "";' in proxy and "proxy_http_version 1.1;" in proxy


@pytest.mark.parametrize("path, target", [("/health/", "/filament/health"),
                                          ("/intake/", BASE)])
def test_slash_redirects_stay_within_the_public_prefix(app, path, target):
    """M4: the app runs with the public path as its root_path, so every slash redirect keeps the prefix nginx
    strips (not only /intake/)."""
    with _client(app) as c:
        r = c.get(path, follow_redirects=False)
    assert r.status_code in (301, 302, 303, 307, 308), (r.status_code, r.text[:200])
    assert r.headers["location"] in (target, ORIGIN + target), r.headers["location"]


def test_reader_routes_are_not_mounted_on_the_web_app(app):
    import importlib
    with _client(app) as c:
        assert c.get("/reader/healthz").status_code == 404
        assert c.get("/reader/printers").status_code == 404
    pytest.raises(ModuleNotFoundError, importlib.import_module, "spoolwarden.web.reader")


def _app_js():
    from pathlib import Path
    return (Path(web_app.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")


def _app_src():
    from pathlib import Path
    static = Path(web_app.__file__).parent / "static"
    return "\n".join((static / n).read_text(encoding="utf-8") for n in ("app.js", "app-core.js"))


def test_a_link_can_open_a_place_by_its_hash():
    """The setup page's "Open the live printer view" links /intake#printers; today's addresses keep working."""
    src = _app_js()
    assert 'const PLACES = ["add", "spools", "printers", "recent", "presets"];' in src
    assert 'const ALIAS = { open: "spools", history: "recent" };' in src          # #open and #history redirect
    assert 'if (PLACES.includes(name)) { show(name); if (name === "spools") tabs.spools.address(raw.slice(head.length + 1), initial); return; }' in src   # #spools/<id> opens the sheet
    assert 'const PLACE_KEY = "spoolwarden.place";' in src and 'localStorage.getItem("tab")' in src


def test_the_shell_is_built_from_the_catalogue_and_the_page_attributes():
    src = _app_src()
    assert "SW.shell(" in src and "SW.segmented(" in src and "SW.sheet(" in src
    for key in ("app_name", "nav_label", "nav_more", "nav_add", "nav_spools", "nav_printers", "nav_recent", "nav_recently_added",
                "nav_slicer_presets", "nav_settings", "common_skip_to_content", "home_add_title", "nav_printers_off", "nav_recent_public",
                "recent_public_title", "presets_off_title", "nav_more_home_screen", "common_open_hub_page",
                "settings_this_hub", "settings_saved_on_phone", "appearance_theme_title"):
        assert f'"{key}"' in src, key
    for attr in ("hubPage", "hub", "presets", "push", "printers", "history"):
        assert f"document.body.dataset.{attr}" in src, attr
    code = " ".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("//"))
    assert 'SW.t("app_name")' in src and "Spoolwarden" not in code and "filament-kit" not in code   # the name flips at the rename


def test_settings_is_never_the_stored_place_and_sheets_push_an_entry():
    src = _app_src()
    assert 'if (key !== "settings") { try { localStorage.setItem(PLACE_KEY, key); } catch {} }' in src
    assert 'history.pushState({ sheet: true }, "", location.href)' in src            # a sheet: Back closes it
    assert 'window.addEventListener("popstate"' in src


def test_the_print_alert_controls_moved_to_settings():
    from pathlib import Path
    static = Path(web_app.__file__).parent / "static"
    printers = (static / "printers.js").read_text(encoding="utf-8")
    tab = printers[printers.index("export function printersTab()"):printers.index("export function alertsPanel(")]
    assert "push/" not in tab and "pushBox" not in tab and "Notify this phone" not in tab      # not on the Printers page any more
    panel = printers[printers.index("export function alertsPanel("):]
    for call in ('"push/key"', '"push/subscribe"', '"push/unsubscribe"', '"push/test"'):
        assert call in panel, call                                                     # what a subscription does is unchanged
    alerts = (static / "app-alerts.js").read_text(encoding="utf-8")
    helpers = (static / "printers-helpers.js").read_text(encoding="utf-8")
    assert "SW.toggle(" in panel and "alertsPanel(" in alerts and "PUSH &&" in alerts   # only when alerts are offered
    assert 'const KEY = "spoolwarden.printer"' in helpers and "localStorage.getItem(KEY)" in printers


# ---------- the add preview per item, colour in find, search paging ----------

def _stock(sm) -> str:
    return json.dumps({k: sm.get(k) for k in ("vendor", "filament", "spool")}, sort_keys=True)


def _preview_items(sm):
    """One item for a filament Spoolman has, one for a new filament (opened, so each spool gets its own box)."""
    base = {"vendor": "SUNLU", "name": "PETG Grey", "material": "PETG", "net": 1000, "tare": 213, "density": 1.27,
            "count": 2, "color_hex": "8A8C8E"}
    inventory.add_spools(sm, [{**base, "count": 1}], RULES, dry=False)
    return base, {**base, "name": "PETG Blue", "sealed": False, "color_hex": "0000FF"}


def test_add_preview_answers_per_item_and_writes_nothing(app, sm):
    ok, new = _preview_items(sm)
    before = _stock(sm)
    with _client(app) as c:
        r = c.post("/intake/api/add", json={"items": [ok, new], "dry_run": True}, headers={"Origin": ORIGIN})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["dry"] is True and body["spool_ids"] == [] and "Would add" in body["output"]     # today's fields
        first, second = body["items"]
        (grey,) = [f for f in sm.get("filament") if f["name"] == "PETG Grey"]
        assert (first["index"], first["filament"], first["filament_id"], first["new_vendor"]) == (
            0, "existing", grey["id"], False)
        assert (first["spools"], first["location"], first["problems"]) == (2, "Sealed stock", [])
        assert (second["index"], second["filament"], second["filament_id"], second["new_vendor"]) == (
            1, "new", None, False)
        assert second["spools"] == 2 and second["location"] == "Storage box 01" and second["problems"] == []
        assert [(p["location"], p["spools"]) for p in second["placements"]] == [("Storage box 01", 1),
                                                                             ("Storage box 02", 1)]
        assert _stock(sm) == before                                                                 # nothing written
        r = c.post("/intake/api/add", json={"items": [ok, new], "dry_run": False}, headers={"Origin": ORIGIN})
        first, second = r.json()["items"]
        assert len(first["spool_ids"]) == 2 and len(second["spool_ids"]) == 2 and second["filament"] == "new"


def test_add_preview_problems_name_their_item_and_field(app, sm):
    ok, new = _preview_items(sm)
    before = _stock(sm)
    with _client(app) as c:
        r = c.post("/intake/api/add", json={"items": [ok, {**new, "net": 0, "color_hex": "blue"}], "dry_run": True},
                   headers={"Origin": ORIGIN})
    body = r.json()
    assert r.status_code == 400 and body["field"] == "items"
    assert [(p["item"], p["field"]) for p in body["problems"]] == [(1, "net"), (1, "color_hex")]
    assert "net must be a positive number" in body["error"] and body["problems"][0]["message"] == body["error"]
    assert _stock(sm) == before


def test_the_phone_page_finds_an_emptied_spool_by_its_number(app, sm):
    a, b = inventory.add_spools(sm, [{"vendor": "SUNLU", "name": "PETG Grey", "material": "PETG", "net": 1000,
                                      "tare": 213, "density": 1.27, "count": 2}], RULES, dry=False).spool_ids
    sm.patch(f"spool/{a}", {"remaining_weight": 0, "archived": True})
    with _client(app) as c:
        ids = lambda q: [s["spool_id"] for f in c.get("/intake/api/find", params={"q": q}).json()["filaments"]  # noqa: E731
                         for s in f["spools"]]
        assert ids(str(a)) == [a] == ids(f"#{a}")
        assert ids("") == [b] == ids("grey")


def test_find_results_carry_the_filament_colour_and_page(app, sm):
    for n in range(3):
        inventory.add_spools(sm, [{"vendor": "SUNLU", "name": f"PETG Grey {n}", "material": "PETG", "net": 1000,
                                   "tare": 213, "density": 1.27, "count": 1, "color_hex": "8A8C8E"}],
                             RULES, dry=False)
    with _client(app) as c:
        found = c.get("/intake/api/find", params={"q": "grey"}).json()
        assert [f["color_hex"] for f in found["filaments"]] == ["8A8C8E"] * 3
        assert (found["matches"], found["total"], found["offset"], found["has_more"]) == (3, 3, 0, False)
        page = c.get("/intake/api/find", params={"q": "grey", "limit": 2}).json()
        rest = c.get("/intake/api/find", params={"q": "grey", "limit": 2, "offset": 2}).json()
        assert [f["name"] for f in page["filaments"]] == ["PETG Grey 0", "PETG Grey 1"] and page["has_more"] is True
        assert [f["name"] for f in rest["filaments"]] == ["PETG Grey 2"] and rest["has_more"] is False
        fils = c.get("/intake/api/filaments", params={"limit": 2, "offset": 1}).json()
        assert [f["name"] for f in fils["filaments"]] == ["PETG Grey 1", "PETG Grey 2"]
        assert (fils["total"], fils["offset"], fils["has_more"]) == (3, 1, False)
        r = c.get("/intake/api/find", params={"offset": "x"})
        assert r.status_code == 400 and r.json()["field"] == "offset"


def _web_refused(c, items):
    r = c.post("/intake/api/add", json={"items": items, "dry_run": True}, headers={"Origin": ORIGIN})
    assert r.status_code == 400, r.text
    return r.json()


def test_web_type_and_required_errors_name_their_item_and_field(app, sm):
    ok, _ = _preview_items(sm)
    with _client(app) as c:
        # two items of the same filament, the second missing net
        body = _web_refused(c, [ok, {k: v for k, v in ok.items() if k != "net"}])
        assert body["field"] == "items" and [(p["item"], p["field"]) for p in body["problems"]] == [(1, "net")]
        assert "SUNLU PETG Grey: net" in body["error"]
        body = _web_refused(c, [ok, {**ok, "net": "abc"}])
        assert [(p["item"], p["field"]) for p in body["problems"]] == [(1, "net")]
        body = _web_refused(c, [{**ok, "count": 1.5}, ok])
        assert [(p["item"], p["field"]) for p in body["problems"]] == [(0, "count")]
        body = _web_refused(c, [{**ok, "net": "abc", "count": 1.5}])          # one entry per error
        assert sorted(p["field"] for p in body["problems"]) == ["count", "net"]


def test_web_gross_and_non_object_problems_name_their_item(app, sm):
    ok, _ = _preview_items(sm)
    with _client(app) as c:
        low = {**ok, "tare": 100, "count": 1, "sealed": False, "gross": 150}
        body = _web_refused(c, [low])
        assert [(p["item"], p["field"]) for p in body["problems"]] == [(0, "gross")]
        body = _web_refused(c, [ok, 5])
        assert body["problems"] == [{"item": 1, "field": None, "message": "each item must be an object"}]


def _web_spool(sm, **kw) -> int:
    it = {"vendor": "SUNLU", "name": "PETG Grey", "material": "PETG", "net": 1000, "tare": 213, "density": 1.27,
          "count": 1, **kw}
    return inventory.add_spools(sm, [it], RULES, dry=False).spool_ids[0]


def test_web_spool_read(app, sm, spoolman_fake_store):
    sid = _web_spool(sm)
    spoolman_fake_store["spools"][sid]["lot_nr"] = "L-42"       # the fake does not keep a lot from an add
    with _client(app) as c:
        r = c.get(f"/intake/api/spools/{sid}")
        assert r.status_code == 200 and r.json()["spool"]["id"] == sid
        v = r.json()["view"]
        assert (v["location"], v["remaining_g"], v["net_g"], v["tare_g"], v["tag"], v["state"], v["lot"]) == (
            "Sealed stock", 1000, 1000, 213, None, "sealed", "L-42")
        assert (v["vendor"], v["name"], v["material"], v["filament_id"] is not None) == ("SUNLU", "PETG Grey", "PETG", True)
        r = c.get("/intake/api/spools/99999")
        assert r.status_code == 404 and "99999" in r.json()["error"]
    away = _client(app, AWAY)                                   # no lifespan: the app ran once above
    assert away.get(f"/intake/api/spools/{sid}").status_code == 403


def test_web_spool_edit_previews_then_saves_moves_and_marks_empty(app, sm):
    sid = _web_spool(sm)
    post = {"headers": {"Origin": ORIGIN}}
    with _client(app) as c:
        r = c.post(f"/intake/api/spools/{sid}", json={"gross": 713}, **post)                  # no dry_run: a preview
        assert r.status_code == 200 and r.json()["dry"] is True
        assert (r.json()["before"]["remaining_g"], r.json()["view"]["remaining_g"]) == (1000, 500)
        r = c.post(f"/intake/api/spools/{sid}", json={"gross": 713, "dry_run": True}, **post)
        assert sm.get(f"spool/{sid}")["remaining_weight"] == 1000
        r = c.post(f"/intake/api/spools/{sid}", json={"gross": 713, "dry_run": False}, **post)
        assert r.status_code == 200 and r.json()["dry"] is False and r.json()["view"]["remaining_g"] == 500
        assert sm.get(f"spool/{sid}")["remaining_weight"] == 500
        r = c.post(f"/intake/api/spools/{sid}", json={"location": "Rack 1", "dry_run": False}, **post)
        assert r.status_code == 200 and sm.get(f"spool/{sid}")["location"] == "Rack 1"
        r = c.post(f"/intake/api/spools/{sid}", json={"empty": True, "dry_run": False}, **post)
        assert r.status_code == 200 and r.json()["view"]["state"] == "empty"
        stored = sm.get(f"spool/{sid}")
        assert stored["remaining_weight"] == 0 and stored["archived"] is True


def test_web_spool_edit_refusals_name_their_field_and_write_nothing(app, sm):
    sid = _web_spool(sm)
    before = sm.get(f"spool/{sid}")
    post = {"headers": {"Origin": ORIGIN}}
    with _client(app) as c:
        for sent, field in (({"gross": 10}, "gross"), ({"gross": "heavy"}, "gross"), ({"remaining": -5}, "remaining"),
                            ({"location": "Nowhere Shelf"}, "location"), ({"location": 7}, "location"),
                            ({"gross": 800, "remaining": 5}, "remaining"), ({"empty": "yes"}, "empty"),
                            ({"dry_run": "no"}, "dry_run")):
            r = c.post(f"/intake/api/spools/{sid}", json={"dry_run": False, **sent}, **post)
            assert r.status_code == 400 and r.json()["field"] == field, (sent, r.text)
        assert sm.get(f"spool/{sid}") == before
        assert c.post("/intake/api/spools/99999", json={"gross": 700, "dry_run": False}, **post).status_code == 404
        assert c.post(f"/intake/api/spools/{sid}", json={"gross": 713, "dry_run": False}).status_code == 403   # no Origin
        assert c.post(f"/intake/api/spools/{sid}", json={"gross": 713, "dry_run": False},
                      headers={"Origin": "https://evil.example"}).status_code == 403
    away = _client(app, AWAY)
    assert away.post(f"/intake/api/spools/{sid}", json={"gross": 713, "dry_run": False}, **post).status_code == 403
    assert sm.get(f"spool/{sid}") == before


def test_every_text_key_built_from_a_prefix_in_the_page_scripts_exists():
    """A key put together in a page script (SW.t("install_step_" + n)) is invisible to the string lint, so a
    renamed catalogue key leaves the text missing on screen: each such prefix must start at least one key."""
    repo = Path(__file__).resolve().parents[2]
    keys = json.loads((repo / "strings" / "en.json").read_text(encoding="utf-8"))
    pkg = repo / "server" / "spoolwarden"
    found = []
    for folder in ("web/static", "setup_static", "shared_static"):
        for f in sorted((pkg / folder).glob("*.js")):
            if f.name == "strings.js":
                continue
            for prefix in re.findall(r'\bt\("([a-z0-9_]+)"\s*\+', f.read_text(encoding="utf-8")):
                found.append((f.name, prefix))
                assert any(k.startswith(prefix) for k in keys), f"{f.name}: no catalogue key starts with {prefix!r}"
    assert ("app.js", "install_step_") in found


# ---------- Spools in the new design ----------

def _spools_src() -> str:
    """The Spools part of the web app: app-spools.js and app-spools-sheet.js."""
    return "\n".join((STATIC / name).read_text(encoding="utf-8") for name in ("app-spools.js", "app-spools-sheet.js"))


def test_spools_keeps_every_action_of_today_and_the_requests():
    src = _spools_src()
    for call in ('api("tag")', "find?q=${encodeURIComponent(q)}&sealed=${sealedOnly ? 1 : 0}",
                 'body = { spool: id, gross: num(weight), location: loc._control.value, humidity: num(hum), ...tap, dry_run: true };',
                 'body = { ...shot.body, dry_run: false };', 'api("open", { body })',      # Link sends what was previewed
                 "add_summary_error_preview", "add_summary_preview_ok", "spool_sheet_opened_toast", "spool_sheet_link",
                 "const entries = placeEntries()", "PICKS.filter("):   # the place suggestions: the list with how full each is, and the extra picks                        # Last tag, search, Preview (Check) and Link tag and open
        assert call in src, call
    for call in ("api(`spools/${id}`)", "{ body: { gross: value, dry_run: dry } }", "value = wShot.value;", "{ body: { location: l, dry_run: false } }",
                 "{ body: { empty: true, dry_run: false } }"):                      # the routes: weight, move, mark empty
        assert call in src, call
    for call in ('api("printers")', 'api("printers/tagged")', "api(`printers/${enc(p.id)}/state`)", "/load`, { body: { spool_id: id, dry_run: dry } }"):
        assert call in src, call                                                    # Load into a printer: the load sheet's own routes


def test_spools_poll_the_tag_every_3_s_only_while_shown_and_visible():
    src = _spools_src()
    assert "setInterval(poll, 3000)" in src and "clearInterval(timer)" in src
    assert 'addEventListener("visibilitychange"' in src and "if (document.hidden) stopPoll(); else startPoll();" in src
    assert "leave() { shown = false; stopPoll(); closeSheet(); }" in src and "if (!document.hidden) startPoll();" in src


def test_spools_remember_sealed_only_under_its_key_and_wrap_storage():
    src = _spools_src()
    assert 'SEALED_KEY = "spoolwarden.sealedOnly"' in src
    for call in ("localStorage.getItem(SEALED_KEY)", "localStorage.setItem(SEALED_KEY,"):
        i = src.index(call)
        assert "try {" in src[max(0, i - 120):i], call                              # every read and write is in a try


def test_spools_other_actions_follow_what_the_hub_offers():
    src = _spools_src()
    assert 'document.body.dataset.spoolEdit === "1"' in src
    # editing, Return (only while checked out), Print a label (always), Load with the Printers Feature
    assert "ctx.EDIT ? weightBtn : null, ctx.EDIT ? moveBtn : null, retBtn, printBtn, duplicateBtn, PRINTERS ? loadBtn : null" in src
    assert "duplicateBtn.hidden = !r.inventory_authority || !r.spool?.filament?.id" in src
    assert "retBtn.hidden = !out" in src
    assert "const other = part(" in src and "ctx.EDIT ? h(\"div\", { class: \"spools__danger\" }, emptyBtn)" in src
    assert "history.pushState({ sheet: true }, \"\", `#spools/${id}`)" in src and "document.title" not in src   # the title comes from the shell


def test_spools_texts_come_from_the_catalogue_and_new_keys_use_the_section_prefix():
    keys = json.loads((Path(__file__).resolve().parents[2] / "strings" / "en.json").read_text(encoding="utf-8"))
    src = _spools_src()
    used = set(re.findall(r'SW\.t\(\s*"([a-z0-9_]+)"', src)) | set(re.findall(r'"((?:spool|spools|common|add)_(?!_)[a-z0-9_]+)"', src))
    # a text read through tt() has a stub in app.js until the catalogue step adds the key (EA3 lists them in the keys file); once the
    # catalogue has it the stub is dead and this exemption costs nothing
    stubbed = set(re.findall(r'(?<![\w.])tt\(\s*"([a-z0-9_]+)"', src))
    assert used and not sorted(k for k in used - stubbed if k not in keys)
    assert not [k for k in used if k.startswith("web_")]
    for key in ("spool_sheet_humidity", "spool_sheet_reason_empty", "spool_sheet_slot_empty"):
        assert key in used and key in keys
    assert "innerHTML" not in src and ".style." not in src                         # no data into markup, no inline style (the CSP)


# ---------- open names the tap it was asked about; a spool edit is shown as Spoolman holds it ----------

def test_web_open_with_the_tap_the_page_looked_at(app, env, sm):
    sid = _web_spool(sm)
    uid = "4:1:2:3:4:5:6"
    env["tag"] = {"status": "ok", "nfc_id": uid, "read_at_unix": 7, "age_seconds": 3}
    post = {"headers": {"Origin": ORIGIN}}
    body = {"spool": sid, "gross": "", "location": "", "humidity": "", "dry_run": True}
    with _client(app) as c:
        r = c.post("/intake/api/open", json={**body, "nfc_id": uid, "read_at": 7}, **post)                 # the same tap: as before
        assert r.status_code == 200 and uid in r.json()["output"]
        r = c.post("/intake/api/open", json={**body, "nfc_id": uid}, **post)                               # one of the two is enough
        assert r.status_code == 200
        r = c.post("/intake/api/open", json=body, **post)                                                  # absent: the old behaviour
        assert r.status_code == 200
        env["tag"] = {"status": "ok", "nfc_id": "4:AA:BB:CC:DD:EE:FF", "read_at_unix": 8, "age_seconds": 1}   # another tap, between two polls
        for sent, code, words in (({"nfc_id": uid, "read_at": 7}, "tap_changed", "A new tag was tapped. Preview again."),
                                  ({"nfc_id": uid}, "tap_changed", "A new tag was tapped. Preview again."),
                                  ({"read_at": 7}, "tap_again", "The tag was tapped again. Preview again."),
                                  ({"nfc_id": None, "read_at": None}, "tap_changed", "A new tag was tapped. Preview again.")):   # the page saw no tag
            for dry in (True, False):
                r = c.post("/intake/api/open", json={**body, **sent, "dry_run": dry}, **post)
                assert r.status_code == 409 and r.json()["code"] == code and r.json()["error"] == words, (sent, dry)
        assert tags.stored(sm.get(f"spool/{sid}")) is None                                                 # nothing was linked
        r = c.post("/intake/api/open", json={**body, "nfc_id": "4:AA:BB:CC:DD:EE:FF", "read_at": 8, "dry_run": False}, **post)
        assert r.status_code == 200 and tags.stored(sm.get(f"spool/{sid}")) == "4:aa:bb:cc:dd:ee:ff"
        r = c.post("/intake/api/open", json={**body, "nfc_id": 5}, **post)
        assert r.status_code == 400 and r.json()["field"] == "nfc_id"
        r = c.post("/intake/api/open", json={**body, "spool": 99999, "nfc_id": "x"}, **post)               # not a tag at all: still a refusal, not a crash
        assert r.status_code in (400, 404, 409)


def test_open_spool_tool_asks_for_the_tap_only_when_given_one(app, env, sm):
    from spoolwarden.web import mcp_tools
    from spoolwarden.web.errors import TapChanged
    sid = _web_spool(sm)
    env["tag"] = {"status": "ok", "nfc_id": "4:1:2:3:4:5:6", "read_at_unix": 7, "age_seconds": 3}
    tools = mcp_tools.Tools(sm)
    assert tools.open_spool(spool=sid, dry_run=True)["exit_code"] == 0                                    # the MCP tool and the app: no tap named
    assert tools.open_spool(spool=sid, dry_run=True, nfc_id="4:1:2:3:4:5:6", read_at=7)["exit_code"] == 0
    for kw in ({"nfc_id": "4:9:9:9:9:9:9"}, {"read_at": 6}):
        with pytest.raises(TapChanged):
            tools.open_spool(spool=sid, dry_run=False, **kw)
    assert tags.stored(sm.get(f"spool/{sid}")) is None


def test_web_weight_preview_is_capped_at_a_full_spool_as_spoolman_holds_it(app, sm):
    sid = _web_spool(sm)
    post = {"headers": {"Origin": ORIGIN}}
    with _client(app) as c:
        r = c.post(f"/intake/api/spools/{sid}", json={"gross": 5000, "dry_run": True}, **post)
        assert r.status_code == 200 and r.json()["view"]["remaining_g"] == 1000
        r = c.post(f"/intake/api/spools/{sid}", json={"remaining": 4000, "dry_run": False}, **post)
        assert r.json()["view"]["remaining_g"] == 1000 and sm.get(f"spool/{sid}")["remaining_weight"] == 1000


def test_web_open_preview_names_the_tap_it_would_link_and_link_can_send_it_back(app, env, sm):
    sid = _web_spool(sm)
    uid = "4:1:2:3:4:5:6"
    env["tag"] = {"status": "ok", "nfc_id": uid, "read_at_unix": 7, "age_seconds": 3}
    post = {"headers": {"Origin": ORIGIN}}
    body = {"spool": sid, "gross": "", "location": "", "humidity": ""}
    with _client(app) as c:
        seen = c.post("/intake/api/open", json={**body, "dry_run": True}, **post).json()           # the page showed no tag: it sends none
        assert (seen["nfc_id"], seen["read_at"]) == (uid, 7)
        env["tag"] = {"status": "ok", "nfc_id": "4:AA:BB:CC:DD:EE:FF", "read_at_unix": 8, "age_seconds": 1}   # a tap the page has not seen
        r = c.post("/intake/api/open", json={**body, "nfc_id": seen["nfc_id"], "read_at": seen["read_at"], "dry_run": False}, **post)
        assert r.status_code == 409 and r.json()["code"] == "tap_changed" and tags.stored(sm.get(f"spool/{sid}")) is None
        env["tag"] = {"status": "ok", "nfc_id": uid, "read_at_unix": 9, "age_seconds": 1}                   # the same tag, tapped again
        r = c.post("/intake/api/open", json={**body, "nfc_id": uid, "read_at": 7, "dry_run": False}, **post)
        assert r.status_code == 409 and r.json()["code"] == "tap_again"
        r = c.post("/intake/api/open", json={**body, "nfc_id": uid, "read_at": 9, "dry_run": False}, **post)
        assert r.status_code == 200 and r.json()["read_at"] == 9 and tags.stored(sm.get(f"spool/{sid}")) == uid


def test_web_open_preview_shows_the_weight_spoolman_will_keep(app, env, sm):
    sid = _web_spool(sm)
    env["tag"] = {"status": "ok", "nfc_id": "4:1:2:3:4:5:6", "read_at_unix": 7, "age_seconds": 3}
    with _client(app) as c:
        r = c.post("/intake/api/open", json={"spool": sid, "gross": "4800", "dry_run": True}, headers={"Origin": ORIGIN})
        assert r.status_code == 200 and r.json()["spool"]["remaining_g"] == 1000                           # a full spool at most
# ---- the service worker keeps the shell, never the API ----

STATIC = Path(web_app.__file__).parent / "static"


def _sw_code() -> str:
    return re.sub(r"//[^\n]*", "", (STATIC / "sw.js").read_text(encoding="utf-8"))


def test_the_service_worker_keeps_the_whole_shell_and_nothing_else():
    code = _sw_code()
    listed = re.search(r"const SHELL = \[(.*?)\];", code, re.S).group(1)
    files = set(re.findall(r'"([^"]+)"', listed))
    assert {"app.css", "app.js", "app-core.js", "app-spools.js", "app-spools-sheet.js", "printers.js",
            "icon.png", "icon-512.png", "manifest-light.webmanifest", "manifest-dark.webmanifest",
            "shared/theme-init.js", "shared/tokens.css", "shared/components.css", "shared/strings.js",
            "shared/constants.js", "shared/components.js", "shared/components-core.js",
            "shared/alerts.js", "shared/alerts.css", "shared/sprite.svg"} <= files
    assert listed.startswith("BASE,")                              # the page itself, at the app's path
    assert all(not f.startswith("api") and "/api" not in f for f in files)


def test_the_service_worker_cache_is_named_after_the_version_and_older_ones_go():
    code = _sw_code()
    assert 'const VERSION = "__VERSION__"' in code and 'const CACHE = "fk-shell-" + VERSION' in code
    assert 'k.startsWith("fk-shell-") && k !== CACHE' in code and "caches.delete(k)" in code     # an update replaces the copy
    assert "skipWaiting" in code and "clients.claim" in code


def test_the_service_worker_never_answers_or_stores_an_api_request():
    """Only a listed shell file is handled, and of the Hub's api only the texts of a language (the app opens offline
    in the language last used); test_rc4_web runs the worker on both."""
    code = _sw_code()
    guard = re.search(r'if \((.*?)\) return;', code.split('addEventListener("fetch"')[1], re.S).group(1)
    assert 'r.method !== "GET"' in guard and "SHELL.includes(u.pathname) || isStrings(u.pathname)" in guard
    assert re.findall(r'"[^"\n]*api[^"\n]*"', code) == ['"/api/strings/"'] and code.count("api/") == 1
    puts = re.findall(r"\.put\(([^)]*)\)", code)
    assert puts == ["u, resp", "u.pathname, copy"]            # the install and the fetch handler store, nothing else does
    assert "resp.ok && !resp.redirected" in code               # a redirect to the sign-in page is not the shell
    assert 'u.origin !== self.location.origin' in guard         # same origin only


def test_the_service_worker_falls_back_to_the_copy_when_the_hub_does_not_answer():
    code = _sw_code()
    assert "fetch(r).then(" in code and ".catch(() => caches.match(u.pathname).then((hit) => hit || Response.error()))" in code


def test_the_page_registers_the_worker_for_the_app_path():
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    offline = (STATIC / "app-offline.js").read_text(encoding="utf-8")
    assert 'navigator.serviceWorker.register(BASE + "/sw.js", { scope: BASE })' in offline
    assert 'register(BASE + "/sw.js", { scope: BASE })' in (STATIC / "printers.js").read_text(encoding="utf-8")
    assert "install_step_" in js and "web_install_step_" not in js


SW_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8").replace("__VERSION__", "t");
const puts = [], handlers = {};
const reply = (url) => (/app\.(js|css)$/.test(url) ? { ok: true, redirected: true, url: "signin" } : { ok: true, redirected: false, url });
const ctx = { URL, Response: { error: () => "error" },
  self: { registration: { scope: "https://x/intake" }, location: { origin: "https://x" }, skipWaiting() {}, clients: { claim() {} },
          addEventListener: (n, f) => { handlers[n] = f; } },
  caches: { open: async () => ({ put: async (u, r) => { puts.push(String(u)); } }), keys: async () => [], match: async () => undefined },
  fetch: async (u) => { const x = String(u && u.url ? u.url : u); if (x.endsWith("printers.js")) throw new TypeError("down"); return { ...reply(x), clone() { return this; } }; } };
vm.runInNewContext(src, ctx);
(async () => {
  let wait; handlers.install({ waitUntil: (p) => { wait = p; } }); await wait;
  const installed = puts.splice(0);
  for (const path of ["/intake/app.js", "/intake/app.css"]) {
    let hit; handlers.fetch({ request: { method: "GET", url: "https://x" + path }, respondWith: (p) => { hit = p; } }); await hit;
  }
  await new Promise((r) => setTimeout(r, 20));
  console.log(JSON.stringify({ installed, fetched: puts }));
})();
"""


def test_a_redirect_during_install_or_fetch_is_never_cached(tmp_path):
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node")
    (tmp_path / "h.js").write_text(SW_HARNESS, encoding="utf-8")
    run = subprocess.run([node, str(tmp_path / "h.js"), str(STATIC / "sw.js")], capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    assert "/intake/app.js" not in out["installed"] and "/intake/app.css" not in out["installed"]   # redirected: not stored
    assert "/intake/shared/components.js" in out["installed"] and "/intake/icon.png" in out["installed"]
    assert "/intake/printers.js" not in out["installed"]       # a file that cannot be fetched is skipped, not fatal
    assert out["fetched"] == []                                 # a redirected answer to a later request is not stored either


SW_ALERT_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8").replace("__VERSION__", "t");
const handlers = {}, shown = [], opened = [], navigated = [], focused = [], closed = [], live = [{ tag: "sw-condition-print-paused:p-3", close() { closed.push("p-3"); } }, { tag: "other", close() { closed.push("other"); } }];
const win = (url, name) => ({ url, focus: async () => { focused.push(name); return win(url, name); }, navigate: async (u) => { navigated.push([name, u]); return win(u, name); } });
let windows = [];
const ctx = { URL, Response: { error: () => "error" },
  self: { registration: { scope: "https://x/intake/", showNotification: async (t, o) => { shown.push([t, o]); },
                          getNotifications: async (f) => live.filter((n) => !f || !f.tag || n.tag === f.tag) }, location: { origin: "https://x" },
          skipWaiting() {}, clients: { claim() {}, matchAll: async () => windows, openWindow: async (u) => { opened.push(u); } },
          addEventListener: (n, f) => { handlers[n] = f; } },
  caches: {}, fetch: async () => ({}) };
vm.runInNewContext(src, ctx);
const push = (d) => handlers.push({ data: { json: () => d }, waitUntil: (p) => p });
const click = (url) => handlers.notificationclick({ notification: { close() {}, data: { url } }, waitUntil: (p) => { click.p = p; } });
(async () => {
  await push({ title: "Filament ran out on Workshop X1", body: "bracket.3mf is paused at 41 %.", tag: "sw-condition-print-paused:p-3", url: "https://x/intake/#printers/p-3" });
  await push({ title: "Running low: Elegoo PLA Red", body: "Spool 11 has 80 g left.", kind: "spool.low" });
  await push({});
  await push({ title: "Print resumed on Workshop X1", body: "bracket.3mf is printing again.", tag: "sw-condition-print-paused:p-3", silent: true, renotify: false, url: "https://x/intake/#printers/p-3" });
  await push({ clear: true, tag: "sw-condition-print-paused:p-3" });
  windows = [win("https://x/intake/#spools", "mine")];
  click("https://x/intake/#spools/low"); await click.p;
  windows = [win("https://other/", "foreign")];
  click("https://x/intake/#printers"); await click.p;
  windows = [];
  click("https://x/intake/#printers/p-3"); await click.p;
  console.log(JSON.stringify({ shown, opened, navigated, focused, closed }));
})();
"""


def test_the_service_worker_shows_every_alert_and_takes_a_window_to_the_place(tmp_path):
    """EA7: one notification per alert with the Hub's title, line and tag (a kind when no tag), any alert type, not
    only print states; a click takes an open window of the app to the place that fixes it, never another site's window."""
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node")
    (tmp_path / "h.js").write_text(SW_ALERT_HARNESS, encoding="utf-8")
    run = subprocess.run([node, str(tmp_path / "h.js"), str(STATIC / "sw.js")], capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    assert out["shown"][0] == ["Filament ran out on Workshop X1", {"body": "bracket.3mf is paused at 41 %.", "tag": "sw-condition-print-paused:p-3",
                                                                    "data": {"url": "https://x/intake/#printers/p-3"}}]
    assert out["shown"][1][1]["tag"] == "spool.low" and out["shown"][1][0] == "Running low: Elegoo PLA Red"
    assert out["shown"][2] == ["Spoolwarden", {"body": "", "tag": "alert", "data": {"url": "./"}}]    # a push without fields still shows, as a plain notice
    assert out["shown"][3] == ["Print resumed on Workshop X1", {"body": "bracket.3mf is printing again.", "tag": "sw-condition-print-paused:p-3",
                                                                 "data": {"url": "https://x/intake/#printers/p-3"}, "silent": True, "renotify": False}]   # an ended alert replaces its own: same tag, quiet
    assert len(out["shown"]) == 5 and out["closed"] == []            # no push shows nothing and none closes anything: an unknown payload ({clear: true}) is shown too
    assert out["navigated"] == [["mine", "https://x/intake/#spools/low"]]                            # the app's own window is taken there
    assert out["focused"] == ["mine"]
    assert out["opened"] == ["https://x/intake/#printers", "https://x/intake/#printers/p-3"]          # another site's window is left alone


def test_a_hidden_screen_stays_hidden_whatever_display_its_own_class_sets():
    """`.add { display: grid }` came after `.hidden { display: none }` with the same specificity, so the Add spools
    screen showed on every screen (Bug-bash 1, 2026-11-15). The hidden rule must outrank every one-class rule that
    sets display, wherever that rule sits in the file."""
    import re as _re
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert _re.search(r"^body \.hidden \{ display: none; \}", css, _re.M), "the hidden rule needs body .hidden"
    plain = _re.findall(r"^\.hidden\s*\{", css, _re.M)
    assert not plain, "a bare .hidden rule loses to a later one-class display rule"
    one_class = _re.findall(r"^\.([a-z][\w-]*)\s*\{[^}]*\bdisplay:\s*(?!none)", css, _re.M)
    assert "add" in one_class and "spools" in one_class      # the screens that showed through


def test_the_page_closes_the_notifications_of_conditions_that_are_over(tmp_path):
    """EA7: an answer's conditions name what is still raised; a notification tagged sw-condition-<key> of a key that is no
    longer there is closed by the page, everything else (a raised condition, a moment, another tag) is left."""
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node")
    js = (STATIC / "app-alerts.js").read_text(encoding="utf-8")
    start = js.index("export async function closeStaleNotifications")
    end = js.index("function startAlerts()")
    harness = js[start:end].replace("export async function", "async function", 1) + r"""
const closed = [];
const n = (tag) => ({ tag, close() { closed.push(tag); } });
const reg = { getNotifications: async () => [n("sw-condition-print-paused:p-3"), n("sw-condition-storage-use"), n("sw-event-41"), n("printer"), { close() { closed.push("untagged"); } }] };
(async () => {
  await closeStaleNotifications([{ condition: { key: "storage-use" } }], reg);
  await closeStaleNotifications(null, reg);                       // an answer without conditions closes nothing
  await closeStaleNotifications([], { getNotifications: async () => { throw new Error("no"); } });   // a failure is not an error
  console.log(JSON.stringify(closed));
})();
"""
    (tmp_path / "h.js").write_text(harness, encoding="utf-8")
    run = subprocess.run([node, str(tmp_path / "h.js")], capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == ["sw-condition-print-paused:p-3"]

class LibraryKit(CapKit):
    """The kit's Hub overview and own-entry routes, recording what the twins pass on."""

    def __init__(self):
        self.calls = []

    def get(self, path):
        self.calls.append(("GET", path, None))
        if path == "/api/hub":
            return {"name": "Workshop hub", "version": "0.6.2", "getting_started": {"done": 4, "total": 8, "hidden": False, "finished": False}}
        if path == "/api/library/local":
            return {"entries": [{"id": "a1", "brand": "Acme", "name": "Red", "material": "PLA", "added": 1700000000}], "materials": ["PLA", "PETG"]}
        return super().get(path)

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        if path == "/api/library/local/form":
            return {"entry": {"id": "a2", "brand": body["brand"], "name": body["name"], "material": body["material"], "added": 1700000100}}
        return super().post(path, body)

    def delete(self, path):
        self.calls.append(("DELETE", path, None))
        return {"removed": True}


def test_the_twins_pass_the_hub_overview_and_the_own_catalog_entries_on(sm):
    """GET hub, GET and POST library/local (the form) and library/local/<id>/remove reach the kit routes unchanged."""
    from starlette.applications import Starlette
    from spoolwarden.web import mcp_tools
    from spoolwarden.web.intake import IntakeApp
    kit = LibraryKit()
    tools = mcp_tools.Tools(sm, kit_api=kit, kit_writes=True)
    routes = IntakeApp(tools, public_url=None, lan_cidrs=["192.168.1.0/24"], push=False, host_ok=lambda r: True, kit_api=kit).routes()
    origin = {"origin": "https://hub.local:8710"}
    with TestClient(Starlette(routes=routes), base_url="https://hub.local:8710", client=HOME) as c:
        assert c.get("/intake/api/hub").json()["getting_started"]["done"] == 4
        assert c.get("/intake/api/library/local").json()["entries"][0]["id"] == "a1"
        form = {"brand": "Acme", "name": "Blue", "material": "PETG", "nozzle_min": 230}
        assert c.post("/intake/api/library/local", json=form, headers=origin).json()["entry"]["id"] == "a2"
        assert c.post("/intake/api/library/local/a%201/remove", json={}, headers=origin).json() == {"removed": True}
        assert c.post("/intake/api/library/local", json=form).status_code == 403          # a change needs the page's own origin
    assert kit.calls == [("GET", "/api/hub", None), ("GET", "/api/library/local", None),
                         ("POST", "/api/library/local/form", form), ("DELETE", "/api/library/local/a%201", None)]


def test_the_web_app_reads_the_hubs_iso_times_and_whole_seconds(tmp_path):
    """A time of the Hub is ISO 8601 with an offset (also Z); whole seconds since 1970 are read too, as a number or as text;
    nothing readable is shown as it came, an empty value as nothing."""
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node")
    js = (STATIC / "app-hub.js").read_text(encoding="utf-8")
    start = js.index("export function whenText")
    end = js.index("export const gettingStartedText")
    harness = "Date.prototype.toLocaleString = function () { return this.toISOString(); };\n" + js[start:end].replace("export function", "function", 1) + r"""
const at = [whenText("2026-11-17T22:05:00-05:00"), whenText("2026-11-18T03:05:00Z"), whenText("2026-11-18T03:05:00+00:00"), whenText(1794971100), whenText("1794971100"),
            whenText(1794971100000), whenText(null), whenText(""), whenText("last Tuesday")];
console.log(JSON.stringify(at));
"""
    (tmp_path / "h.js").write_text(harness, encoding="utf-8")
    run = subprocess.run([node, str(tmp_path / "h.js")], capture_output=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    same = "2026-11-18T03:05:00.000Z"      # the moment in all forms (the harness shows a time as its ISO text)
    assert out[:6] == [same] * 6 and out[6] == "" and out[7] == "" and out[8] == "last Tuesday", out


def test_running_low_draws_only_the_newest_answer():
    """Gate 1, area 9: the address turned the filter on while an older spools/low question was still out; the older answer came back
    last and brought the rows back. Each question has a stamp and only the newest answer is drawn."""
    js = (STATIC / "app-spools.js").read_text(encoding="utf-8")
    start = js.index("async function loadLow()")
    body = js[start:js.index("const setLow =", start)]
    assert "const mine = ++lowStamp" in body and body.count("mine !== lowStamp") == 2


def test_the_spools_chips_are_drawn_in_the_ruled_order_checked_out_before_running_low():
    """Sealed, Opened, In a printer, Checked out, Running low in every interface."""
    from spoolwarden.web import app as _app   # noqa: F401  (the module exists; the order is in its script)
    import pathlib
    src = (pathlib.Path(_app.__file__).parent / "static" / "app-spools.js").read_text(encoding="utf-8")
    assert 'class: "spools__chips" }, co.chip, lowBtn)' in src and "lowBtn, co.chip" not in src


def test_standalone_intake_uses_paired_draft_evidence_and_keeps_ordinary_add_available(sm, store, lockout, fake, monkeypatch):
    from spoolwarden import inventory_identity
    from spoolwarden.web.slots import SlotError

    item, _ = _preview_items(sm)
    sid = next(row["id"] for row in sm.get("spool") if row["filament"]["name"] == item["name"]
               and row["filament"]["vendor"]["name"] == item["vendor"])
    cfg = {**config.load(), "inventory_backend": "native", "spoolman_url": sm.base_url}      # the fake answers as the built-in inventory (conftest.spoolman_url)
    generation = ["a" * 64]
    class PairedKit(CapKit):
        def get(self, path):
            if path != "/api/hub?view=inventory-origin":
                return super().get(path)
            if not generation:
                raise SlotError("unpaired", http=403)
            return {"selection": inventory_identity.selection_key(cfg["inventory_backend"], sm.base_url, False),
                    "authority": generation[0]}

    web = web_app.build_app(cfg, store=store, lockout=lockout, claude=fake, kit_api=PairedKit())
    monkeypatch.setattr(web_app.mcp_tools.Tools, "asks_hub", lambda self: False)      # as with a sign-in: the web unit adds itself
    monkeypatch.setattr(inventory_identity, "_epoch", lambda *_: pytest.fail("web opened private Hub epoch"))
    headers = {"Origin": ORIGIN}
    with _client(web) as client:
        record = client.get(f"/intake/api/spools/{sid}").json()
        assert record["inventory_authority"] == generation[0]
        draft = {**item, "count": 1, "duplicate_product": {"id": record["spool"]["filament"]["id"],
                                                         "authority": record["inventory_authority"]}}
        def add(line):
            return client.post("/intake/api/add", headers=headers, json={"items": [line], "dry_run": False})
        before = len(sm.get("spool"))
        assert add(draft).status_code == 200 and len(sm.get("spool")) == before + 1
        generation[0] = "b" * 64
        assert add(draft).status_code == 400 and len(sm.get("spool")) == before + 1
        generation.clear()
        assert "inventory_authority" not in client.get(f"/intake/api/spools/{sid}").json()
        assert add({**item, "count": 1}).status_code == 200 and len(sm.get("spool")) == before + 2
