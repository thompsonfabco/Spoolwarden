"""Sign-in gates of the Hub and the web unit when the Hub settings are lost or damaged (AT02-7).

The database policy decides first. Policy unreadable: 503 `ent_db_unavailable` with the reason, the mode and the action.
Sign-in required and no session: the normal refusal. Whoever passes the gate with damaged settings: 503
`recovery_required`. An ordinary outage (settings readable) keeps its body.
"""
from __future__ import annotations

import contextvars
import html
import json
import os
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from fakes.hub_settings import NATIVE
from spoolwarden import config, datastore_mode as dm, enterprise
from spoolwarden.profiles import statexml

pytestmark = [pytest.mark.datastore_record,      # these tests write their own record
              pytest.mark.skipif(os.name == "nt", reason="the Windows Hub reads HOME in code; it has no record")]

MODES = (dm.ENTERPRISE_PG, dm.LEGACY_SPLIT)      # the modes in which Enterprise can be installed and healthy
LOST = ("missing", "no_modules")                 # faults the settings reader answers with its defaults
BROKEN = ("damaged", "wrong_type")               # a file that does not parse; a `modules` value of the wrong type
FAULTS = (*LOST, *BROKEN)                        # every settings fault
WRONG_TYPES = (["enterprise"], "enterprise", 1, True, [])    # values `modules` cannot have
_FIELDS = {dm.HOME: {}, dm.LEGACY_SPLIT: {},     # valid record fields per mode
           dm.ENTERPRISE_PG: {"cutover_id": "c1", "system_identifier": "1", "database_name": "d"}}
_SETTINGS = {**NATIVE, "modules": {"server": True, "enterprise": True},     # what the Hub starts with
             "web": {"lan": ["192.0.2.0/24"], "public_url": "https://kit.local"}}
BANNER = "Enterprise database is unavailable. Sign-in and changes are paused until it returns."    # catalogue text
API_JSON = ("/api/auth/factors/available",)      # the device API's sign-in surface
SETUP_JSON = ("/setup/api/state", "/setup/api/devices", "/setup/api/enterprise/users")     # behind SetupPage.guard
CONSOLE_JSON = ("/setup/api/auth/me", "/auth/me", "/auth/login", "/auth/factors/available", "/scim/v2/Users")    # the console
ASSETS = ("/setup/setup.css", "/setup/shared/tokens.css", "/setup/api/strings/de.js")     # network check only
PAGES = ("/setup", "/setup/display")     # what a browser opens on the Hub


@pytest.fixture
def policy(monkeypatch):
    """The database policy: `on` (sign-in required), `off`, or None while PostgreSQL is down. No session is valid."""
    from spoolwarden.enterprise import store
    from spoolwarden.enterprise.store.errors import StoreUnavailable

    state = SimpleNamespace(signin=True, reads=0, scim=False, admin=True, allowlist=[], legacy=False)

    def row():
        state.reads += 1
        if state.signin is None:
            raise StoreUnavailable("down")
        return SimpleNamespace(version=1, toggles_on=frozenset({"multiuser_login", "setup_code_fallback"} if state.signin else ()),
                               admins_local_only=False, active_admin_exists=state.admin)

    def document(**_kw):
        pub = row()
        return {"toggles": {"multiuser_login": "multiuser_login" in pub.toggles_on, "scim_enabled": state.scim,
                            "allow_legacy_device_tokens": state.legacy},
                "network": {"admin_allowlist": state.allowlist, "trusted_proxies": []}}

    @contextmanager
    def no_session(*_a, **_kw):
        row()
        yield None, None

    @contextmanager
    def device_role(_key):
        row()
        yield None, "viewer"

    class _SettingsCursor:
        """Minimal cursor returning the database half of `_SETTINGS` from `ops.hub_document`."""

        description = (("name",), ("doc",), ("version",), ("unreadable",))  # columns read by intake_state_c.DOCUMENTS

        def __init__(self, doc):
            self._doc = doc  # settings document payload stored in the database
            self._rows = []  # rows matched by the most recent execute() call

        def execute(self, stmt, params=None):
            text = str(stmt)  # psycopg sql.Composed str() is its repr, so match schema and table names without a dot
            if "ops" in text and "hub_document" in text and params and params[0] == "settings":
                self._rows = [] if self._doc is None else [("settings", self._doc, 1, False)]
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

    @contextmanager
    def plain():
        if state.signin is None:
            raise StoreUnavailable("down")
        yield SimpleNamespace(cur=_SettingsCursor(config.split_bootstrap(_SETTINGS)[1]))

    handle = SimpleNamespace(
        read=SimpleNamespace(public_policy=row, user=no_session, device=device_role, plain=plain), write=None)
    monkeypatch.setattr(store, "get", lambda process="service": handle)
    monkeypatch.setattr(enterprise.policy, "load_policy", document)
    return state


@pytest.fixture
def install(tmp_path, monkeypatch, provision_audit_parent):
    """install(mode): an installation with Enterprise on and readable settings; returns its settings folder."""
    etc = tmp_path / "etc"
    etc.mkdir()
    for key in ("STATE", "WEB_STATE", "OPT", "BACKUPS", "SETUP_RUN"):
        (tmp_path / key.lower()).mkdir()
        monkeypatch.setenv("SPOOLWARDEN_" + key, str(tmp_path / key.lower()))
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(etc))
    monkeypatch.setenv("SPOOLWARDEN_SETUP_SOCKET", str(tmp_path / "unused.sock"))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    monkeypatch.setenv("SPOOLWARDEN_NATIVE_INVENTORY_DB", str(tmp_path / "inventory.db"))
    record = tmp_path / "authority" / dm.RECORD_NAME
    record.parent.mkdir()
    monkeypatch.setattr(dm, "record_path", lambda: record)

    def write(mode, *, installed=True):
        record.write_bytes(dm.render(dm.Record(mode=mode, **_FIELDS[mode])))
        dm.forget_cache()
        (etc / "config.xml").write_bytes(statexml.dumps("config", _SETTINGS))
        if installed:
            (etc / "enterprise").mkdir()
            (etc / "enterprise" / "database.xml").write_text(
                '<enterprise-database><server mode="local" dbname="spoolwarden"/></enterprise-database>',
                encoding="utf-8")
        provision_audit_parent()
        return etc
    yield write
    dm.forget_cache()


def _write_json(etc, settings):
    (etc / "config.xml").unlink(missing_ok=True)
    (etc / "config.json").write_text(json.dumps(settings), encoding="utf-8")


def _fault(etc, fault):
    settings = etc / "config.xml"
    if fault == "missing":
        settings.unlink()
    elif fault == "no_modules":
        settings.write_bytes(statexml.dumps("config", {k: v for k, v in _SETTINGS.items() if k != "modules"}))
    elif fault in ("wrong_type", "null"):
        _write_json(etc, {**_SETTINGS, "modules": ["enterprise"] if fault == "wrong_type" else None})
    else:
        settings.write_bytes(b"<config")
        with pytest.raises(ValueError):
            config.load()


def _hub(peer="127.0.0.1", helper=None):
    """The real Hub application, started while the settings were readable."""
    from starlette.testclient import TestClient
    from spoolwarden import api
    setup = {"hosts": lambda: {"kit.local"}, **({"helper": helper} if helper else {})}
    return TestClient(api.create_app(setup=setup), base_url="https://kit.local", client=(peer, 50000),
                      follow_redirects=False)


def _web(tmp_path):
    """The web unit's connector sign-in and its intake, as build_app mounts them."""
    pytest.importorskip("mcp")
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from spoolwarden.web import app as web_app, auth
    from spoolwarden.web.intake.app import IntakeApp
    from spoolwarden.web.mcp_tools import Tools

    tokens = auth.Store(tmp_path / "oauth.json")
    tokens.pending["r1"] = {"t": time.time(), "client_name": "Connector", "client_id": "cid"}
    tools = Tools(None, kit_api=SimpleNamespace(get=lambda path: {}), kit_writes=True)
    public = "https://kit.local"
    routes = [*auth.login_routes(tokens, public, tmp_path / "unused", lockout=auth.Lockout(),
                                 admin_required=web_app.enterprise_login_required),
              *IntakeApp(tools, public_url=public, lan_cidrs=["192.0.2.0/24"], kit_api=tools.kit()).routes()]
    client = TestClient(Starlette(routes=routes), base_url=public, client=("127.0.0.1", 50000), follow_redirects=False)
    return client, tools


def _database_stops(policy):
    """PostgreSQL stops, and the trusted proxies kept for a few seconds have run out."""
    from spoolwarden.setup_page import proxy
    policy.signin = None
    proxy._proxy_cache.update(until=0)


def _unavailable(reply, mode):
    """503 of a Hub with lost settings and no database: the code stays, and the reason, the mode and the action come with it."""
    assert reply.status_code == 503, (reply.request.url.path, reply.status_code, reply.text[:200])
    assert reply.headers["cache-control"] == "no-store"
    if "json" in reply.headers["content-type"]:
        body = reply.json()
        assert body["error"] == body["code"] == "ent_db_unavailable" and body["message"].startswith(BANNER)
        assert body["reason"] == "recovery_required" and body["mode"] == mode and "modules apply" in body["action"]
    else:
        text = html.unescape(reply.text)
        assert BANNER in text and dm.REASONS["recovery_required"] in text and "modules apply" in text


def _recovery(reply, mode):
    """503 for a caller who passed the gate while the settings are damaged."""
    assert reply.status_code == 503, (reply.request.url.path, reply.status_code, reply.text[:200])
    assert reply.headers["cache-control"] == "no-store"
    if "json" in reply.headers["content-type"]:
        body = reply.json()
        assert dm.REFUSAL_CODE in (body.get("code"), body["error"]) and body["reason"] == "recovery_required"
        assert body["mode"] == mode and "modules apply" in body["action"]
    else:
        text = html.unescape(reply.text)
        assert dm.REASONS["recovery_required"] in text and "modules apply" in text


# ---- the policy cannot be read

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("fault", FAULTS)
def test_hub_names_the_reason_when_the_policy_is_unreadable(install, policy, mode, fault):
    etc = install(mode)
    policy.signin = None
    hub = _hub()
    _fault(etc, fault)
    for path in (*API_JSON, *SETUP_JSON, *CONSOLE_JSON, *ASSETS, "/setup/api/display/status"):
        _unavailable(hub.get(path), mode)
    _unavailable(hub.post("/api/auth/login", json={"username": "a", "password": "b"}), mode)
    for path in PAGES:
        _unavailable(hub.get(path, headers={"Accept": "text/html"}), mode)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("fault", [None, *FAULTS])
def test_sign_in_page_when_the_database_stops_after_the_network_check(install, policy, mode, fault):
    """The trusted proxies are cached for a few seconds, so the sign-in route's own store check can be first."""
    etc = install(mode)
    hub = _hub()
    if fault:
        _fault(etc, fault)
    hub.get("/auth/me")
    policy.signin = None
    reply = hub.get("/auth/login", headers={"Accept": "text/html"})
    assert "text/html" in reply.headers["content-type"] and reply.headers["retry-after"] == "30"
    if fault:
        _unavailable(reply, mode)
    else:
        assert reply.status_code == 503 and "modules apply" not in reply.text


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("fault", FAULTS)
def test_web_unit_names_the_reason_when_the_policy_is_unreadable(install, policy, tmp_path, mode, fault):
    etc = install(mode)
    policy.signin = None
    web, tools = _web(tmp_path)
    _fault(etc, fault)
    assert tools._through_hub()                        # a connector write never bypasses the Hub's own gate
    for path in ("/intake", "/intake/labels?ids=1", "/intake/api/tag", "/login?req=r1"):
        _unavailable(web.get(path), mode)


# ---- the policy is readable and asks for sign-in

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("fault", FAULTS)
def test_hub_asks_for_sign_in_when_the_policy_says_so(install, policy, mode, fault):
    etc = install(mode)
    hub = _hub()
    open_paths = ("/setup/api/state", "/setup/api/auth/me", "/setup", "/setup/setup.css")
    before = [hub.get(path).status_code for path in open_paths]      # the answers with the settings readable
    _fault(etc, fault)
    for path in ("/setup/api/devices", "/setup/api/enterprise/users"):
        reply = hub.get(path)
        assert reply.status_code == 401 and reply.json()["login_required"] is True, (path, reply.text)
    refused = hub.post("/setup/api/settings", json={}, headers={"Origin": "https://kit.local"})
    assert refused.status_code == 401 and refused.json()["login_required"] is True
    policy.admin = False        # before the first administrator exists the setup code stands in for a session
    refused = hub.post("/setup/api/settings", json={}, headers={"Origin": "https://kit.local"})
    assert refused.status_code == 403 and refused.json()["field"] == "code"
    assert hub.get("/api/spools").status_code == 401
    assert hub.get("/api/auth/me").status_code == 401
    if fault in BROKEN:      # these pass the gate without a session, so they need the settings
        for path in ("/setup/api/state", "/setup/api/auth/me", "/auth/me", "/auth/login", "/auth/factors/available",
                     *ASSETS, *PAGES):
            _recovery(hub.get(path), mode)
    else:
        assert [hub.get(path).status_code for path in open_paths] == before
        assert hub.get("/setup").status_code == 200


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("fault", FAULTS)
def test_web_unit_asks_for_sign_in_when_the_policy_says_so(install, policy, tmp_path, mode, fault):
    etc = install(mode)
    web, tools = _web(tmp_path)
    _fault(etc, fault)
    reply = web.get("/intake/api/tag")
    assert reply.status_code == 401 and reply.json()["code"] == "session_expired"
    assert web.get("/intake").status_code == 401
    login = web.get("/login?req=r1")
    if fault == "wrong_type" and mode == dm.LEGACY_SPLIT:       # the module flag decides there whether sign-in applies
        _recovery(login, mode)
    else:
        assert login.status_code == 200 and "admin_username" in login.text
    assert tools._through_hub()


# ---- the policy is readable and sign-in is off

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("fault", FAULTS)
def test_hub_with_sign_in_off(install, policy, mode, fault):
    etc = install(mode)
    policy.signin = False
    hub = _hub()
    paths = ("/setup/api/state", "/setup/api/auth/me", "/setup")
    before = [(hub.get(path).status_code, "reason" in hub.get(path).text) for path in paths]
    _fault(etc, fault)
    if fault in BROKEN:
        for path in (*paths, "/setup/api/devices", "/setup/api/enterprise/users", "/setup/display", *ASSETS):
            _recovery(hub.get(path), mode)
    else:
        after = [(hub.get(path).status_code, "reason" in hub.get(path).text) for path in paths]
        if mode == dm.ENTERPRISE_PG and before[0] == (503, False):
            # Without a write role, pairing.devices() raises Unreachable -> 503 ent_db_unavailable; once settings
            # are lost, db_unavailable_fields() adds the recovery reason, mode and action to that 503.
            _unavailable(hub.get(paths[0]), mode)
            assert after[1:] == before[1:]
        else:
            assert after == before
        assert before[1][0] == before[2][0] == 200


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("fault", FAULTS)
def test_web_unit_with_sign_in_off(install, policy, tmp_path, monkeypatch, mode, fault):
    etc = install(mode)
    policy.signin = False
    web, _tools = _web(tmp_path)
    _fault(etc, fault)
    if fault in BROKEN:
        for path in ("/intake", "/intake/labels?ids=1", "/intake/api/tag"):
            _recovery(web.get(path), mode)
    else:
        assert web.get("/intake/api/tag").status_code == 200


# ---- damaged settings: who passes the gate, and what is never asked

@pytest.mark.parametrize("mode", MODES)
def test_damaged_settings_refuse_a_signed_in_caller(install, policy, tmp_path, monkeypatch, mode):
    from spoolwarden.enterprise import sessions
    from spoolwarden.setup_page import SetupPage
    from spoolwarden.web.intake.app import IntakeApp

    etc = install(mode)
    user = {"id": "u1", "user_id": "u1", "username": "owner", "role": "viewer", "permissions": {}}
    monkeypatch.setattr(sessions, "session_token", lambda cookies: "session")
    monkeypatch.setattr(SetupPage, "_verify_session", lambda *a: dict(user))

    async def allowed(*_a, **_kw):
        return None

    monkeypatch.setattr(SetupPage, "_authorize_multiuser_user", allowed)
    monkeypatch.setattr(enterprise.rbac, "is_admin_role", lambda *a, **kw: False)
    monkeypatch.setattr(IntakeApp, "_session_user", lambda *a: dict(user))
    monkeypatch.setattr(IntakeApp, "_check_api_restrictions_and_rbac", allowed)
    hub, (web, _tools) = _hub(), _web(tmp_path)
    _fault(etc, "damaged")
    _recovery(hub.get("/setup/api/devices"), mode)
    for path in ("/intake", "/intake/api/tag"):
        _recovery(web.get(path), mode)


@pytest.mark.parametrize("mode", MODES)
def test_damaged_settings_refuse_before_a_setup_code_is_checked(install, policy, mode):
    etc = install(mode)
    asked = []

    def helper(req):
        asked.append(req["op"])
        return {"ok": True, "admin_level": True}

    hub = _hub(helper=helper)
    _fault(etc, "damaged")
    origin = {"Origin": "https://kit.local"}
    policy.admin = False                                        # so the setup code may stand in for a session
    for signin in (True, False):
        policy.signin = signin
        _recovery(hub.get("/setup/api/devices", headers={"X-Setup-Code": "12345678"}), mode)
        _recovery(hub.post("/setup/api/printers", json={"code": "12345678"}, headers=origin), mode)
        _recovery(hub.post("/setup/api/settings", json={"code": "12345678"}, headers=origin), mode)
    assert asked == []


@pytest.mark.parametrize("mode", MODES)
def test_damaged_settings_and_scim(install, policy, monkeypatch, mode):
    from spoolwarden.enterprise.auth import helper_client

    etc = install(mode)
    hub = _hub()
    _fault(etc, "damaged")
    assert hub.get("/scim/v2/Users").status_code == 404         # the policy has SCIM off
    policy.scim = True
    calls = []

    def ask(op, fields, **_kw):
        calls.append(fields["action"])
        if fields["auth"] != "Bearer good":
            raise helper_client.HelperRefused(401, "unauthorized")
        return {}

    monkeypatch.setattr(helper_client, "call", ask)
    assert hub.get("/scim/v2/Users", headers={"Authorization": "Bearer bad"}).status_code == 401
    _recovery(hub.get("/scim/v2/Users", headers={"Authorization": "Bearer good"}), mode)
    assert calls == ["auth", "auth"]                            # never the accounts themselves


@pytest.mark.parametrize("mode", MODES)
def test_damaged_settings_do_not_guess_the_home_network_or_the_names(install, policy, mode):
    """The owner's own network ranges and page names are in the damaged file: the caller gets the reason, not a 403."""
    etc = install(mode)
    home, far = _hub("192.168.7.7"), _hub("198.51.100.9")
    _fault(etc, "damaged")
    if mode == dm.ENTERPRISE_PG:
        # In ENTERPRISE_PG, load_for_start() writes the owner's web.lan (192.0.2.0/24) to the start copy, so 192.168.7.7
        # is outside the last-known range and gets recovery_required instead of a guessed home network.
        _recovery(home.get("/setup/api/devices"), mode)
    else:
        assert home.get("/setup/api/devices").status_code == 401
    for path in ("/setup/api/devices", "/setup/api/auth/me", "/setup", "/setup/setup.css"):
        _recovery(far.get(path), mode)
    for path in ("/setup/api/devices", "/setup/api/auth/me", "/setup"):
        _recovery(home.get(path, headers={"Host": "spools.example.com"}), mode)


@pytest.mark.parametrize("mode", MODES)
def test_damaged_settings_keep_the_trusted_proxy_rule(install, policy, mode):
    """A forwarded address counts only from a proxy of the database policy, whatever the settings file looks like."""
    from spoolwarden.setup_page import proxy

    etc = install(mode)
    _fault(etc, "damaged")
    proxy._proxy_cache.update(until=0, gen=-1, scope=None, last=None)
    assert proxy.trusted_proxy_nets() == () and proxy.policy_read_state() == (None, False)
    policy.signin = None
    proxy._proxy_cache.update(until=0, gen=-1, scope=None, last=None)
    problem, glass = proxy.policy_read_state()
    assert type(problem).__name__ == "StoreUnavailable" and glass is False


# ---- what does not change

@pytest.mark.parametrize("mode", MODES)
def test_an_ordinary_outage_keeps_its_body(install, policy, tmp_path, mode):
    install(mode)
    policy.signin = None
    hub, (web, _tools) = _hub(), _web(tmp_path)
    from spoolwarden.setup_page.auth_gate import _root_recovery_hint
    plain = {"error": "ent_db_unavailable", "code": "ent_db_unavailable", "message": BANNER}
    setup = {**plain, "message": BANNER + _root_recovery_hint()}
    for path in API_JSON:
        reply = hub.get(path)
        assert reply.status_code == 503 and reply.json() == plain and reply.headers["retry-after"] == "30"
    for path in (*SETUP_JSON, *CONSOLE_JSON):
        reply = hub.get(path)
        assert reply.status_code == 503 and reply.json() == setup and reply.headers["retry-after"] == "30", path
    for path in ASSETS:
        reply = hub.get(path)
        assert reply.status_code == 503 and reply.content == b"", path
    for path in PAGES:
        reply = hub.get(path, headers={"Accept": "text/html"})
        assert reply.status_code == 503 and f"<p>{html.escape(setup['message'])}</p>" in reply.text
    reply = hub.get("/setup/api/display/status")
    assert reply.status_code == 503 and reply.json() == setup
    reply = web.get("/intake/api/tag")
    assert reply.status_code == 503 and reply.json() == plain
    for path in ("/intake", "/login?req=r1"):
        reply = web.get(path)
        assert reply.status_code == 503 and BANNER in html.unescape(reply.text)
        assert dm.REASONS["recovery_required"] not in reply.text and "modules apply" not in reply.text


@pytest.mark.parametrize("mode,installed", [(dm.HOME, True), (dm.LEGACY_SPLIT, False)])
def test_without_enterprise_the_gates_stay_as_they_were(install, policy, mode, installed):
    from spoolwarden.setup_page import proxy

    etc = install(mode, installed=installed)
    (etc / "config.xml").write_bytes(statexml.dumps("config", {**_SETTINGS, "modules": {"server": True}}))
    hub = _hub()
    assert hub.get("/setup/api/state").status_code == 200
    _fault(etc, "missing")
    assert hub.get("/setup/api/state").status_code == 200 and not enterprise.auth_enabled()
    (etc / "config.xml").write_bytes(b"<config")
    with pytest.raises(ValueError):                             # no reason is made up for a Hub without Enterprise
        proxy.auth_settings()
    assert policy.reads == 0


def test_legacy_split_with_enterprise_turned_off_stays_open(install, policy):
    etc = install(dm.LEGACY_SPLIT)
    (etc / "config.xml").write_bytes(statexml.dumps("config", {**_SETTINGS, "modules": {"server": True}}))
    assert _hub().get("/setup/api/state").json()["enterprise"]["enabled"] is False
    assert policy.reads == 0


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("content", ["[]", "{damaged"])
def test_settings_of_the_wrong_shape_count_as_damaged(install, policy, mode, content):
    etc = install(mode)
    hub = _hub()
    (etc / "config.xml").unlink()
    (etc / "config.json").write_text(content, encoding="utf-8")
    assert hub.get("/setup/api/devices").status_code == 401
    _recovery(hub.get("/setup/api/state"), mode)
    _recovery(hub.get("/setup", headers={"Host": "spools.example.com"}), mode)


@pytest.mark.parametrize("mode", MODES)
def test_damaged_settings_with_a_policy_that_does_not_parse(install, policy, monkeypatch, mode):
    etc = install(mode)
    hub = _hub()

    def unreadable(**_kw):
        raise ValueError("not a policy document")

    monkeypatch.setattr(enterprise.policy, "load_policy", unreadable)
    assert hub.get("/setup/api/devices").status_code == 403         # as today with readable settings
    _fault(etc, "damaged")
    _recovery(hub.get("/setup/api/devices"), mode)


# ---- accounts of the device API and one request per gate

@pytest.fixture
def accounts(policy, monkeypatch):
    """Stand-ins for the accounts in the database: a user, an administrator, a service account and a password sign-in."""
    from spoolwarden import alerts_api
    from spoolwarden.enterprise import rbac, service_accounts, sessions
    from spoolwarden.enterprise.auth import helper_client, signin
    from spoolwarden.enterprise.auth.signin.factor_dispatch import SignInOutcome

    policy.legacy = True        # paired devices keep their access beside the accounts
    seen = []

    def session(token, **_kw):
        role = {"fks_user": "viewer", "fks_admin": "administrator"}.get(token)
        if role is None:
            return None
        return {"id": "s1", "user_id": "u1", "username": role, "role": role, "role_admin_class": role == "administrator",
                "aal": 2, "amr": ["pwd"], "auth_time": time.time()}

    def service(token, *, client_ip=""):
        return {"id": "a1", "name": "robot", "role": "viewer", "owner_id": "u1"} if token == "fka_good" else None

    def signed_in(proof, client):
        seen.append(client.client_ip)
        return SignInOutcome(state="REFUSED", error_code="invalid_credentials", http_status=401)

    def scim(op, fields, **_kw):
        if fields.get("auth") != "Bearer good":
            raise helper_client.HelperRefused(401, "unauthorized")
        return {"users": [], "total": 0}

    monkeypatch.setattr(sessions, "validate_session", session)
    monkeypatch.setattr(service_accounts, "verify_token", service)
    monkeypatch.setattr(signin, "begin_identify", signed_in)
    monkeypatch.setattr(signin, "gate_place", lambda *a, **kw: signin.GatePlace())
    monkeypatch.setattr(signin, "available_factors", lambda *a, **kw: ())
    monkeypatch.setattr(helper_client, "call", scim)
    monkeypatch.setattr(alerts_api, "events_answer", lambda *a, **kw: {"events": []})
    monkeypatch.setattr(rbac, "effective_permissions", lambda role, **kw: dict.fromkeys(rbac.ALL_FUNCTIONS, rbac.RW))
    monkeypatch.setattr(rbac, "is_admin_role", lambda role, **kw: role == "administrator")
    return seen


GATES = (            # one request per sign-in gate; the letter position in ADMITTED
    "device", "user", "admin", "service", "events", "login", "factors", "info", "pc",
    "state", "anonymous", "session", "me", "page", "css", "plugin", "display", "scim", "outside",
    "connector", "grant", "intake", "intake_api")


@pytest.fixture
def ask(install, policy, accounts, tmp_path, monkeypatch):
    """start(mode) starts the Hub and the web unit with readable settings; the callable it returns sends one gate's request
    and gives the reply and whether the caller got through."""
    from spoolwarden import pairing
    from spoolwarden.core.plugins import HubPlugin, ModuleMeta
    from spoolwarden.enterprise import sessions
    from spoolwarden.setup_page import app, manifest
    from spoolwarden.web import app as web_app, auth

    files = tmp_path / "plugin"
    files.mkdir()
    (files / "tab.js").write_text("ok", encoding="utf-8")
    plugin = HubPlugin(meta=ModuleMeta(name="example", title="Example", description="Example"), static_dir=files, trusted=True)
    real = manifest.plugin_static_routes
    monkeypatch.setattr(app, "plugin_static_routes", lambda page: real(page, plugins={"example": plugin}))

    def start(mode):
        etc = install(dm.HOME)              # the devices pair before Enterprise
        pairing.make_cert("kit.local", ["192.0.2.1"], etc)
        phone = pairing.redeem_code(pairing.issue("phone", role="phone").code)
        computer = pairing.redeem_code(pairing.issue("pc", scope=pairing.PC_SYNC_SCOPE).code)
        dm.record_path().write_bytes(dm.render(dm.Record(mode=mode, **_FIELDS[mode])))
        dm.forget_cache()
        hub, far = _hub(), _hub("192.168.7.7")
        web, _tools = _web(tmp_path)
        provider = auth.Provider(auth.Store(tmp_path / "grants.json"), "https://kit.local",
                                 admin_required=web_app.enterprise_login_required, approver_ok=lambda *a: True)

        def bearer(token):
            return {"headers": {"Authorization": f"Bearer {token}"}}

        requests = {
            "device": (hub, "/api/auth/me", bearer(phone)), "user": (hub, "/api/auth/me", bearer("fks_user")),
            "admin": (hub, "/api/auth/me", bearer("fks_admin")), "service": (hub, "/api/auth/me", bearer("fka_good")),
            "events": (hub, "/api/events", bearer("fka_good")), "factors": (hub, "/api/auth/factors/available", {}),
            "info": (hub, "/api/info", {}), "pc": (hub, "/api/sync/state?pairing=1", bearer(computer)),
            "state": (hub, "/setup/api/state", {}), "anonymous": (hub, "/setup/api/plugins/manifest", {}),
            "session": (hub, "/setup/api/plugins/manifest", {"headers": {"Cookie": f"{sessions.SESSION_COOKIE}=fks_admin"}}),
            "me": (hub, "/auth/me", {}), "page": (hub, "/setup", {}), "css": (hub, "/setup/setup.css", {}),
            "plugin": (hub, "/setup/plugins/example/tab.js", {}), "display": (hub, "/setup/display", {}),
            "scim": (hub, "/scim/v2/Users", bearer("good")), "outside": (far, "/setup", {}),
            "connector": (web, "/login?req=r1", {}), "intake": (web, "/intake", {}), "intake_api": (web, "/intake/api/tag", {}),
        }

        def send(gate):
            policy.scim, policy.allowlist = gate == "scim", ["127.0.0.0/8"] if gate == "admin" else []
            accounts.clear()
            if gate == "grant":
                try:
                    return None, provider._grant_ok_sync({"approved_by": "u1", "approved_at": time.time(), "approval": "x"})
                except Exception as exc:  # noqa: BLE001 - the connector answers any error with a refusal
                    return exc, False
            if gate == "login":
                reply = hub.post("/api/auth/login", json={"username": "a", "password": "b"})
                return reply, bool(accounts)
            client, path, kw = requests[gate]
            reply = client.get(path, **kw)
            return reply, reply.status_code < 400

        send.etc, send.hub, send.web, send.far, send.requests = etc, hub, web, far, requests
        return send
    return start


ALL_FAULTS = (None, *FAULTS, "null")                   # every state of the settings file in the table
POLICIES = {"on": True, "off": False, "down": None}    # the database policy: sign-in required, off, unreadable

# Who got through before damaged settings were handled at the gates (recorded on that tree): per mode and policy one row
# per state of ALL_FAULTS, one sign per gate of GATES; `+` admitted, `.` refused.
ADMITTED = {
    (dm.HOME, "on"): (
        "++++++++++.+++++++.++..", "+....+++.+++.++++.+++++", "+....+++.+++.++++..++++",
        "...................++..", "...................++..", "+....+++.+++.++++..++++",),
    (dm.HOME, "off"): (
        "++++++++.+++++++++.++++", "+....+++.+++.++++.+++++", "+....+++.+++.++++..++++",
        "...................++..", "...................++..", "+....+++.+++.++++..++++",),
    (dm.HOME, "down"): (
        ".+..................+..", "+........+++.++++.+++++", "+........+++.++++..++++",
        "...................++..", "...................++..", "+........+++.++++..++++",),
    (dm.LEGACY_SPLIT, "on"): (
        "++++++++++.+++++++.++..", "++++++++++.++++++++++..", "++++++++++.+++++++.++..",
        "++......+..........++..", "...................++..", "+....+++.+++.++++..++++",),
    (dm.LEGACY_SPLIT, "off"): (
        "++++++++.+++++++++.++++", "++++++++.++++++++++++++", "++++++++.+++++++++.++++",
        "++.................++..", "...................++..", "+....+++.+++.++++..++++",),
    (dm.LEGACY_SPLIT, "down"): (
        ".+..................+..", ".+..................+..", ".+..................+..",
        ".+..................+..", "...................++..", "+........+++.++++..++++",),
    # In ENTERPRISE_PG with readable settings from the DB policy fixture, `state` (restricted sign-in metadata) on
    # `on` and `intake` (sign-in off) on `off` now return 200 for None/missing/no_modules/null, matching HOME and
    # LEGACY_SPLIT; damaged, wrong_type and down rows stay unchanged.
    (dm.ENTERPRISE_PG, "on"): (
        ".....++..+.+++++++.++..", ".....++..+.++++++++++..", ".....++..+.+++++++.++..",
        "...................++..", "...................++..", ".....++..+.+++++++.++..",),
    (dm.ENTERPRISE_PG, "off"): (
        ".....++...++++++++.++++", ".....++...+++++++++++++", ".....++...++++++++.++++",
        "...................++..", "...................++..", ".....++...++++++++.++++",),
    (dm.ENTERPRISE_PG, "down"): ("....................+..",) * len(ALL_FAULTS),
    (dm.MIGRATING, "on"): ("...................++..",) * len(ALL_FAULTS),
    (dm.MIGRATING, "off"): ("...................++..",) * len(ALL_FAULTS),
    (dm.MIGRATING, "down"): ("....................+..",) * len(ALL_FAULTS),
    (dm.RECOVERY_REQUIRED, "on"): ("...................++..",) * len(ALL_FAULTS),
    (dm.RECOVERY_REQUIRED, "off"): ("...................++..",) * len(ALL_FAULTS),
    (dm.RECOVERY_REQUIRED, "down"): ("....................+..",) * len(ALL_FAULTS),
}


def _set_mode(mode):
    """Change the record under the running Hub; RECOVERY_REQUIRED is a lost record."""
    if mode == dm.RECOVERY_REQUIRED:
        dm.record_path().unlink()
    elif mode == dm.MIGRATING:
        dm.record_path().write_bytes(dm.render(dm.Record(mode=mode, earlier_mode=dm.LEGACY_SPLIT)))
    dm.forget_cache()


@pytest.mark.parametrize("signin", POLICIES)
@pytest.mark.parametrize("fault", ALL_FAULTS)
@pytest.mark.parametrize("mode", dm.MODES)
def test_nobody_gets_through_who_was_refused_before(ask, policy, mode, fault, signin):
    send = ask(mode if mode in (dm.HOME, dm.ENTERPRISE_PG) else dm.LEGACY_SPLIT)
    _set_mode(mode)
    policy.signin = POLICIES[signin]
    if fault:
        _fault(send.etc, fault)
    before = dict(zip(GATES, ADMITTED[mode, signin][ALL_FAULTS.index(fault)], strict=True))
    for gate in GATES:
        try:
            reply, admitted = send(gate)
        except (OSError, ValueError, AttributeError, dm.DatastoreRefused) as exc:     # an error page of the server
            reply, admitted = exc, False
        assert not admitted or before[gate] == "+", (gate, reply)
        if mode in MODES and fault in BROKEN and gate != "grant":
            assert reply.status_code in (200, 401, 403, 404, 409, 503), (gate, reply.text[:200])


# ---- the device API with damaged settings

API_GATES = ("admin", "service", "events", "login", "factors", "info")     # gates of the device API that need the caller's address


@pytest.mark.parametrize("fault", BROKEN)
@pytest.mark.parametrize("mode", MODES)
def test_damaged_settings_refuse_the_device_api(ask, policy, accounts, mode, fault):
    send = ask(mode)
    _fault(send.etc, fault)
    gates = API_GATES if mode == dm.LEGACY_SPLIT else ("login", "factors", "info")   # the others stop at a sealed file there
    for signin in (True, False):
        policy.signin = signin
        for gate in gates:
            _recovery(send(gate)[0], mode)
            assert accounts == []
    _database_stops(policy)
    for gate in ("login", "factors", *(("service",) if mode == dm.LEGACY_SPLIT else ())):
        _unavailable(send(gate)[0], mode)


@pytest.mark.parametrize("fault", BROKEN)
def test_damaged_settings_refuse_the_connector_approval(ask, accounts, monkeypatch, fault):
    """The web unit sends the browser's address with its own token; the Hub takes it as one more proxy hop."""
    from spoolwarden import pairing
    from spoolwarden.api import middleware

    send = ask(dm.LEGACY_SPLIT)
    monkeypatch.setattr(pairing, "authorize", lambda token, *a: ("w1", "web") if token == "web" else None)
    monkeypatch.setattr(middleware, "_device_kind", lambda *a: "web")
    ask_hub = {"json": {"username": "a", "password": "b", "client": "mcp-approval"},
               "headers": {"X-Spoolwarden-Web-Unit": "web", "X-Forwarded-For": "192.0.2.9"}}
    assert send.hub.post("/api/auth/login", **ask_hub).status_code == 401 and accounts == ["192.0.2.9"]
    accounts.clear()
    _fault(send.etc, fault)
    _recovery(send.hub.post("/api/auth/login", **ask_hub), dm.LEGACY_SPLIT)
    assert accounts == []


def test_damaged_settings_refuse_the_caller_of_the_event_feed(ask):
    """The feed asks for a service account's address itself, after the gate did."""
    from starlette.requests import Request
    from spoolwarden.api import middleware

    send = ask(dm.LEGACY_SPLIT)
    request = Request({"type": "http", "method": "GET", "path": "/api/events", "query_string": b"", "headers": [],
                       "client": ("127.0.0.1", 50000), "state": {"token": "fka_good", "user": {"id": "a1"}}})
    assert middleware._feed_caller(request).kind == "service_account"
    _fault(send.etc, "damaged")
    with pytest.raises(dm.DatastoreRefused):
        middleware._feed_caller(request)


def test_damaged_settings_refuse_a_password_change(ask, monkeypatch):
    from spoolwarden.enterprise.auth import helper_client

    send = ask(dm.LEGACY_SPLIT)
    _fault(send.etc, "damaged")
    monkeypatch.setattr(helper_client, "call", lambda *a, **kw: pytest.fail("the helper was asked"))
    reply = send.hub.post("/api/auth/change-password", json={"current_password": "a", "new_password": "b"},
                          headers={"Authorization": "Bearer fks_user"})
    assert reply.status_code == 503 and "modules apply" in reply.text


def test_a_wrong_modules_value_refuses_every_verified_token(ask, policy):
    """In LEGACY_SPLIT the module flag decides whether sign-in applies, so a token alone is not enough."""
    from spoolwarden.api import middleware
    from spoolwarden.web import app as web_app

    send = ask(dm.LEGACY_SPLIT)
    assert middleware._verify_enterprise_token("fks_user")[0] and middleware._verify_service_account_token("fka_good", "")[0]
    _fault(send.etc, "wrong_type")
    for check in (lambda: middleware._verify_enterprise_token("fks_user"),
                  lambda: middleware._verify_service_account_token("fka_good", ""), web_app.enterprise_login_required):
        with pytest.raises(dm.DatastoreRefused) as refused:
            check()
        assert refused.value.reason == "recovery_required"
    for gate in ("device", "user", "pc"):
        _recovery(send(gate)[0], dm.LEGACY_SPLIT)
    assert middleware._verify_enterprise_token("fks_wrong")[0] is None


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("value", WRONG_TYPES)
def test_every_wrong_modules_value_is_damage(install, policy, tmp_path, mode, value):
    etc = install(mode)
    hub, (web, _tools) = _hub(), _web(tmp_path)
    _write_json(etc, {**_SETTINGS, "modules": value})
    assert hub.get("/setup/api/devices").status_code == 401 and web.get("/intake/api/tag").status_code == 401
    _recovery(hub.get("/setup"), mode)
    policy.signin = False
    _recovery(web.get("/intake/api/tag"), mode)
    _database_stops(policy)
    _unavailable(hub.get("/setup/setup.css"), mode)


def test_home_answers_with_a_wrong_modules_value_as_before(install):
    etc = install(dm.HOME, installed=False)
    (etc / "config.xml").write_bytes(statexml.dumps("config", {**_SETTINGS, "modules": {"server": True}}))
    hub = _hub()
    _write_json(etc, {**_SETTINGS, "modules": ["server"]})
    assert hub.get("/api/info").status_code == 200


# ---- one request, one reading: the file is repaired while the request runs

@pytest.mark.parametrize("signin", [True, False])
@pytest.mark.parametrize("fault", BROKEN)
@pytest.mark.parametrize("mode", MODES)
def test_a_repair_during_the_request_admits_nobody(ask, policy, accounts, monkeypatch, mode, fault, signin):
    send = ask(mode)
    policy.signin, policy.scim = signin, True
    good, state = (send.etc / "config.xml").read_bytes(), SimpleNamespace(left=0, others=frozenset())
    read = config.load_raw

    def load_raw():
        # a thread that lived before the request is not part of it: its read neither counts nor repairs
        if threading.current_thread() in state.others:
            return read()
        if state.left == 0:
            (send.etc / "config.xml").write_bytes(good)
            (send.etc / "config.json").unlink(missing_ok=True)
        state.left -= 1
        return read()

    monkeypatch.setattr(config, "load_raw", load_raw)
    far = [(send.far, path, {}) for path in (
        "/setup", "/setup/setup.css", "/setup/shared/tokens.css", "/setup/api/strings/de.js", "/setup/plugins/example/tab.js",
        "/setup/display", "/setup/api/state", "/setup/api/plugins/manifest", "/auth/me")]
    far.append((send.far, "/scim/v2/Users", {"headers": {"Authorization": "Bearer good"}}))
    gates = ["factors", *([] if signin else ["intake", "intake_api"])]
    if mode == dm.LEGACY_SPLIT:
        gates += ["service", *(["device", "user", "connector"] if fault == "wrong_type" else [])]
    near = [send.requests[gate] for gate in gates]
    for client, path, kw in (*far, *near):
        for reads in range(1, 12):
            state.others = frozenset(threading.enumerate())   # every thread that is here now, this one too
            state.left = -1                                 # no repair while the fault is made
            (send.etc / "config.xml").write_bytes(good)
            _fault(send.etc, fault)
            state.left = reads
            reply = client.get(path, **kw)
            assert reply.status_code in (401, 403, 503), (path, reads, reply.status_code, reply.text[:200])


@pytest.mark.parametrize("mode", MODES)
def test_another_threads_reads_do_not_use_up_the_requests_fault(ask, policy, accounts, monkeypatch, mode):
    """The case above with a thread that reads the settings all the time, as a background worker may."""
    reading, stop = threading.Event(), threading.Event()

    def worker():
        while not stop.is_set():
            try:
                config.load_raw()
            except (OSError, ValueError):
                pass
            reading.set()
            stop.wait(0.001)

    class Started(threading.Thread):
        def run(self):
            worker()

    other = Started(daemon=True)
    ask_then_read = lambda m: (ask(m), other.start(), reading.wait(5))[0]     # the thread starts after the Hub
    try:
        test_a_repair_during_the_request_admits_nobody(ask_then_read, policy, accounts, monkeypatch, mode, "damaged", True)
        assert reading.is_set() and other.is_alive()
    finally:
        stop.set()
        if other.ident is not None:
            other.join(5)


def test_a_task_of_an_ended_request_reads_for_itself(install, policy):
    import anyio

    etc = install(dm.ENTERPRISE_PG)
    kept = []

    @dm.one_settings_reading
    async def handler():
        with pytest.raises(dm.DatastoreRefused):
            dm.read_settings(config.load)
        _write_json(etc, _SETTINGS)
        with pytest.raises(dm.DatastoreRefused):
            dm.read_settings(config.load)
        kept.append(contextvars.copy_context())

    _fault(etc, "damaged")
    anyio.run(handler)
    assert kept[0].run(dm.read_settings, config.load)["port"] and dm.read_settings(config.load)["port"]


# ---- the changed lines that another check stands behind

@pytest.mark.parametrize("mode", MODES)
def test_plugin_files_follow_the_network_gate(ask, policy, mode):
    from spoolwarden.setup_page import proxy

    send = ask(mode)
    assert send("plugin")[0].text == "ok"
    _database_stops(policy)
    reply = send("plugin")[0]
    assert reply.status_code == 503 and reply.content == b""        # an ordinary outage
    _fault(send.etc, "damaged")
    _unavailable(send("plugin")[0], mode)
    policy.signin = True
    proxy._proxy_cache.update(until=0)
    _recovery(send("plugin")[0], mode)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("fault", [None, *FAULTS])
def test_an_outage_the_helper_reports_names_the_reason(install, policy, mode, fault):
    from starlette.requests import Request
    from spoolwarden.api import middleware, routes_enterprise
    from spoolwarden.enterprise.auth.helper_client import HelperRefused
    from spoolwarden.enterprise.auth.signin.factor_dispatch import SignInOutcome
    from spoolwarden.setup_console.enterprise.context import EnterpriseRouteCtx

    etc = install(mode)
    if fault:
        _fault(etc, fault)
    down = SignInOutcome(state="REFUSED", http_status=503)
    request = Request({"type": "http", "method": "GET", "path": "/auth/login", "query_string": b"", "headers": []})
    for reply in (middleware._store_error_response(HelperRefused(503, "down", code="ent_db_unavailable")),
                  routes_enterprise._format_refused_outcome(down, exchange_shape=False, legacy_mfa=False),
                  EnterpriseRouteCtx.format_hub_outcome(SimpleNamespace(), request, down)):
        body = json.loads(reply.body)
        assert reply.status_code == 503 and body["code"] == "ent_db_unavailable"
        assert (body.get("reason"), body.get("mode")) == (("recovery_required", mode) if fault else (None, None))
        assert ("action" in body) is bool(fault)


@pytest.mark.parametrize("mode", MODES)
def test_an_outage_inside_a_handler_names_the_reason(install, policy, mode):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden.setup_console.enterprise.context import EnterpriseRouteCtx
    from spoolwarden.setup_page import Refused, SetupPage

    async def down(request, body=None):
        raise Refused(503, "down", code="ent_db_unavailable")

    page = SetupPage(hosts=lambda: {"kit.local"})
    routes = [Route("/setup/api/auth/probe", page.guard(down)), Route("/auth/probe", EnterpriseRouteCtx(page).guard_auth(down))]
    client = TestClient(Starlette(routes=routes), base_url="https://kit.local", client=("127.0.0.1", 50000))
    etc = install(mode)
    for path in ("/setup/api/auth/probe", "/auth/probe"):
        assert "reason" not in client.get(path).json()
    _fault(etc, "missing")
    for path in ("/setup/api/auth/probe", "/auth/probe"):
        _unavailable(client.get(path), mode)


@pytest.mark.parametrize("mode", MODES)
def test_the_setup_gate_itself_refuses_damaged_settings(install, policy, mode):
    """A handler that reads no settings is refused too, and with sign-in off the refusal comes before the other checks."""
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from spoolwarden.setup_page import SetupPage

    async def handler(request, body):
        return {"ok": True}

    page = SetupPage(hosts=lambda: {"kit.local"})
    routes = [Route("/setup/api/auth/probe", page.guard(handler)), Route("/setup/api/probe", page.guard(handler), methods=["POST"])]
    client = TestClient(Starlette(routes=routes), base_url="https://kit.local", client=("127.0.0.1", 50000))
    etc = install(mode)
    assert client.get("/setup/api/auth/probe").json() == {"ok": True}
    _fault(etc, "damaged")
    _recovery(client.get("/setup/api/auth/probe"), mode)
    policy.signin = False
    _recovery(client.post("/setup/api/probe", json={}, headers={"Origin": "https://other.example"}), mode)


@pytest.mark.datastore_record
def test_the_outage_page_asks_again_for_the_same_labels(install, policy, tmp_path):  # noqa: F811
    install(dm.ENTERPRISE_PG)
    web, _tools = _web(tmp_path)
    policy.signin = None  # the database does not answer
    away = web.get("/intake/labels?ids=1,2&size=50x30")
    assert away.status_code == 503 and "http-equiv=refresh content='15;url=?ids=1,2&amp;size=50x30'" in away.text
