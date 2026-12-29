"""The web unit on an Enterprise Hub with its own database role only (`sw_web_r`), as on an installed machine.

PostgreSQL logs this process in by peer with the production `pg_ident` rows of one service account (`pg_web_db`: the
web unit's, `pg_hub_db`: the Hub's), so a read that asks for another process's role is refused, also one whose
failure the code swallows: the cluster's own log is read after every test. The app is the real one (`build_app`);
the paired Hub and the spool database are stand-ins.
"""
from __future__ import annotations

import hashlib
import secrets
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, event_sink
from spoolwarden.enterprise import policy, rbac, store
from spoolwarden.enterprise.sessions import SESSION_COOKIE

ORIGIN = "https://mcp.example.test"  # the web unit's public origin
HOME = "192.168.1.20"  # a browser on the home network
READ = "/intake/api/activity"  # a read: analytics.view RO
WRITE = "/intake/api/library/local/x/remove"  # a write: its function is WRITE_FN
WRITE_FN = rbac.route_permission("POST", WRITE)[0]  # the function a write to WRITE needs at RW
ROUTER_CONF = Path(__file__).resolve().parents[2] / "install/remote/mcp-proxy.conf"  # the headers the router sets
PROXY = "192.168.1.30"  # a reverse proxy in front of the router
EVENTS = [{"id": 1, "kind": "spool.added"}, {"id": 2, "kind": "auth.login"}]  # what the paired Hub answers
LAN_CIDR = "192.168.1.0/24"  # the home network of the settings
PASSWORD_HASH = "$scrypt$ln=14,r=8,p=1$" + "A" * 22 + "$" + "A" * 43  # well formed, of no password: no test signs in by it


class _Hub:
    """The paired Hub's API as the web unit calls it."""

    def __init__(self):
        self.writes: list[str] = []

    def get(self, path, *, bearer=None):
        return {"events": [dict(e) for e in EVENTS], "conditions": []} if path.startswith("/api/events") else {}

    def post(self, path, body):
        return {"ok": True, "ids": [n + 1 for n in range(len(body.get("events") or []))]}

    def delete(self, path):
        self.writes.append(path)
        return {"ok": True}


@pytest.fixture
def refusals(pg_cluster):
    """The logins PostgreSQL refused since the test began; none may be left unexpected at its end."""
    start = pg_cluster.log_path.stat().st_size
    expected = SimpleNamespace(any=False)

    def read():
        with pg_cluster.log_path.open("rb") as log:
            log.seek(start)
            return [ln for ln in log.read().decode("utf-8", "replace").splitlines() if "authentication failed" in ln]

    yield SimpleNamespace(read=read, expected=expected)
    if not expected.any:
        assert read() == []


def _as_helper(cluster, dbname, work):
    """Run `work(tx)` as the root helper's role, whose login this process does not have (the superuser becomes it)."""
    import psycopg

    from spoolwarden.enterprise.store.tx import Tx

    with psycopg.connect(cluster.conninfo(dbname=dbname, user="postgres")) as conn:
        with conn.cursor() as cur:
            cur.execute("SET SESSION AUTHORIZATION sw_helper_w")
            cur.execute("SELECT ctx.begin_task('maintenance')")
            assert cur.fetchone()[0] is True
            out = work(Tx(cur, read_only=False, context_kind="task", spool_source="root"))
        conn.commit()
    return out


def _installation(cluster, dbname, tmp_path, monkeypatch):
    for name in ("state", "opt", "web"):
        (tmp_path / name).mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    cfg = {"modules": {"server": True, "web": True, "enterprise": True},
           "web": {"public_url": ORIGIN, "lan": [LAN_CIDR]}}
    config.save(cfg)

    def set_policy(**sections):
        def save(tx):
            pol = policy.load_policy(tx=tx, apply_break_glass=False)
            pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True,
                                   **sections.get("toggles", {})})
            for section in ("network", "step_up", "sessions"):
                pol[section].update(sections.get(section, {}))
            policy.save_policy(pol, tx=tx)
        _as_helper(cluster, dbname, save)

    def damage_policy(document):
        """Puts `document` in the place of the stored text, as a fault would: the product only ever appends a checked one."""
        import psycopg

        with psycopg.connect(cluster.conninfo(dbname=dbname, user="postgres")) as conn:
            conn.execute("SET session_replication_role = replica")      # the table's own guard refuses every update
            assert conn.execute("UPDATE policy.document SET document = %s", (document,)).rowcount

    def add_role(role_id, sections=None, functions=None):
        _as_helper(cluster, dbname, lambda tx: rbac.create_role(role_id, role_id, sections, functions, tx=tx))

    def sign_in(role, *, aal=1):
        from spoolwarden.enterprise.store.repos import sessions as sessions_repo, users as users_repo
        token = secrets.token_urlsafe(32)

        def mint(tx):
            user = users_repo.create_local(tx, username=f"{role}-{secrets.token_hex(3)}", display_name=role, email="",
                                           role_id=role, phc=PASSWORD_HASH)
            sessions_repo.mint_local(tx, user_id=user.id, token_hash=hashlib.sha256(token.encode()).digest(),
                                     kind="browser", client_type="browser", amr=("pwd", "otp") if aal > 1 else ("pwd",),
                                     aal=aal, phishing_resistant=False, auth_time=datetime.now(timezone.utc),
                                     client_ip=HOME, user_agent="test")
        _as_helper(cluster, dbname, mint)
        return token

    def end_sessions():
        _as_helper(cluster, dbname, lambda tx: tx.cur.execute("DELETE FROM auth.session"))

    set_policy()
    return SimpleNamespace(cfg=cfg, set_policy=set_policy, damage_policy=damage_policy, add_role=add_role, sign_in=sign_in, end_sessions=end_sessions,
                           hub=_Hub())


@pytest.fixture
def web(pg_cluster, pg_web_db, refusals, tmp_path, monkeypatch):
    """The installation as the web unit's account sees it."""
    return _installation(pg_cluster, pg_web_db, tmp_path, monkeypatch)


def _behind_the_router(app):
    """The app as its process serves it: uvicorn takes the caller's address from X-Forwarded-For when the router asks."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from spoolwarden.web.__main__ import uvicorn_options

    options = uvicorn_options({"web": {"port": 8712}})
    assert options["proxy_headers"] is True
    return ProxyHeadersMiddleware(app, trusted_hosts=options["forwarded_allow_ips"])


@contextmanager
def _unit(site, peer=HOME, *, routed=False):
    """The web unit as its factory and lifespan start it. `grant` is a connector's token from before sign-in was on.
    `routed`: the installation's router is between `peer` and the unit and writes X-Forwarded-For (ROUTER_CONF)."""
    pytest.importorskip("mcp")
    from spoolwarden.web import app as web_app, auth

    tokens = auth.Store(web_app.oauth_file())
    with tokens.edit():
        tokens.d["access"][auth._h("grant")] = {"client_id": "c1", "scopes": ["filament"], "resource": None,
                                                "expires_at": int(time.time()) + 600}
        tokens.save()
    sm = SimpleNamespace(get=lambda *a, **k: [], base_url="http://127.0.0.1:9")
    app = web_app.build_app(site.cfg, sm=sm, store=tokens, kit_api=site.hub)
    if routed:
        app = _behind_the_router(app)
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1" if routed else peer, 50000), raise_server_exceptions=False,
                    follow_redirects=False, headers={"X-Forwarded-For": peer} if routed else None) as client:
        yield client


def _ask(client, method, path, token=None, **headers):
    if token:
        headers["Cookie"] = f"{SESSION_COOKIE}={token}"
    if method == "POST":
        return client.post(path, json={}, headers={"Origin": ORIGIN, **headers})
    return client.get(path, headers=headers)


def test_the_fixture_gives_each_process_its_own_roles_only(pg_cluster, pg_web_db, pg_hub_db, refusals):
    import psycopg

    refusals.expected.any = True
    from sw_pg import LOGIN_ROLES

    def allowed(dbname):
        out = set()
        for role in LOGIN_ROLES:
            try:
                psycopg.connect(pg_cluster.conninfo(dbname=dbname, user=role)).close()
                out.add(role)
            except psycopg.OperationalError:
                pass
        return out

    assert allowed(pg_web_db) == {"sw_web_r"}
    assert allowed(pg_hub_db) == {"sw_service_r", "sw_service_w"}


def test_the_web_role_reads_the_whole_policy_and_the_roles_in_a_session_only(web):
    web.set_policy(network={"admin_allowlist": [LAN_CIDR]}, step_up={f"{WRITE_FN}:RW": {"aal": 2}})
    web.add_role("shelf", {"spools": rbac.RW}, {"enterprise.audit": rbac.RO})
    token_hash = hashlib.sha256(web.sign_in("viewer").encode()).digest()
    read = store.get("web").read
    with read.user(token_hash) as (tx, row):
        assert row is not None
        pol = policy.load_policy(tx=tx, apply_break_glass=False)
        assert pol["network"]["admin_allowlist"] == [LAN_CIDR] and pol["step_up"][f"{WRITE_FN}:RW"]["aal"] == 2
        assert rbac.allows("shelf", WRITE_FN, rbac.RW, tx=tx) and rbac.allows("shelf", "enterprise.audit", rbac.RO, tx=tx)
    with read.user(b"\0" * 32) as (tx, row):
        assert row is None
        with pytest.raises(store.StoreUnavailable):
            policy.load_policy(tx=tx, apply_break_glass=False)


def test_healthy_baseline_of_the_policy_run(web):
    """The web unit's rows of the policy run's healthy baseline: page, intake API and connector endpoint."""
    admin = web.sign_in("administrator")
    with _unit(web) as unit:
        assert _ask(unit, "GET", "/intake").status_code == 401
        assert _ask(unit, "GET", "/intake", admin).status_code == 200
        signed_out = _ask(unit, "GET", READ)
        assert (signed_out.status_code, signed_out.json()["code"]) == (401, "session_expired")
        reply = _ask(unit, "GET", READ, admin)
        assert reply.status_code == 200 and len(reply.json()["events"]) == 2, reply.text
        for headers in ({}, {"Authorization": "Bearer grant"}):
            reply = unit.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                              headers={"Accept": "application/json, text/event-stream", **headers})
            assert reply.status_code == 401


@pytest.mark.parametrize("role, aal, write, security", [
    ("administrator", 2, 200, True), ("operator", 1, 200, False), ("viewer", 1, 403, False),
    ("shelf", 1, 200, False), ("shelf_audit", 1, 200, True), ("shelf_read", 1, 403, False)])
def test_roles_read_and_write(web, role, aal, write, security):
    web.add_role("shelf", {"spools": rbac.RW, "analytics": rbac.RO})
    web.add_role("shelf_audit", {"spools": rbac.RW, "analytics": rbac.RO}, {"enterprise.audit": rbac.RO})
    web.add_role("shelf_read", {"spools": rbac.RO, "analytics": rbac.RO})
    token = web.sign_in(role, aal=aal)
    with _unit(web) as unit:
        assert _ask(unit, "GET", "/intake", token).status_code == 200
        reply = _ask(unit, "GET", READ, token)
        assert reply.status_code == 200, reply.text
        assert ("auth.login" in {e["kind"] for e in reply.json()["events"]}) is security
        reply = _ask(unit, "POST", WRITE, token)
        assert reply.status_code == write, reply.text
        assert write == 200 or reply.json()["error"] == "forbidden"
    assert bool(web.hub.writes) is (write == 200)


@pytest.mark.parametrize("role", ["administrator", "operator", "shelf"])
def test_step_up_is_asked_for_a_write_and_met_by_a_second_factor(web, role):
    web.add_role("shelf", {"spools": rbac.RW, "analytics": rbac.RO})
    web.set_policy(step_up={f"{WRITE_FN}:RW": {"aal": 2}})
    password, factor = web.sign_in(role), web.sign_in(role, aal=2)
    with _unit(web) as unit:
        assert _ask(unit, "GET", READ, password).status_code == 200
        refused = _ask(unit, "POST", WRITE, password)
        assert (refused.status_code, refused.json()["error"], refused.json()["required_aal"]) == (403, "step_up_required", 2)
        assert web.hub.writes == []
        assert _ask(unit, "POST", WRITE, factor).status_code == 200


def test_the_router_replaces_the_forwarded_address():
    """What `routed` stands for: the unit sees who connected to the router. What a browser or another proxy wrote is gone."""
    lines = [ln.split(";")[0].split() for ln in ROUTER_CONF.read_text(encoding="utf-8").splitlines() if "X-Forwarded-For" in ln]
    assert lines == [["proxy_set_header", "X-Forwarded-For", "$remote_addr"]]


@pytest.mark.parametrize("peer, allowed, proxies, status", [
    (HOME, HOME, [], 200), (PROXY, HOME, [], 403), ("127.0.0.1", HOME, [], 403),
    # behind another proxy the router passes on that proxy's address only: no administrator gets in through one that is
    # trusted, also not when its own address is allowed. Without the trust it is a caller like any other.
    (PROXY, HOME, [PROXY + "/32"], 403), (PROXY, PROXY, [PROXY + "/32"], 403), (PROXY, PROXY, [], 200)])
def test_administrator_allow_list(web, peer, allowed, proxies, status):
    web.set_policy(network={"admin_allowlist": [allowed + "/32"], "trusted_proxies": proxies})
    admin, operator = web.sign_in("administrator"), web.sign_in("operator")
    with _unit(web, peer, routed=True) as unit:
        assert _ask(unit, "GET", "/intake", admin).status_code == status
        reply = _ask(unit, "GET", READ, admin)
        assert reply.status_code == status, reply.text
        assert status == 200 or reply.json()["error"] == "admin_ip_denied"
        assert _ask(unit, "GET", READ, operator).status_code == 200


def test_a_browser_on_the_hub_itself_leaves_no_proxy_note(web):
    """Behind the installation's own router a loopback browser carries X-Forwarded-For; noting it needs the Hub's write role."""
    web.set_policy(network={"admin_allowlist": ["127.0.0.1/32"]})
    admin = web.sign_in("administrator")
    with _unit(web, "127.0.0.1") as unit:
        assert _ask(unit, "GET", READ, admin, **{"X-Forwarded-For": "127.0.0.1"}).status_code == 200


def test_an_unreadable_policy_stays_closed(web, monkeypatch):
    from spoolwarden.enterprise.store.repos import policy as policy_repo

    admin, operator = web.sign_in("administrator"), web.sign_in("operator")
    monkeypatch.setattr(policy_repo, "current", lambda tx: None)
    with _unit(web) as unit:
        assert _ask(unit, "GET", "/intake", admin).status_code == 503
        for token, method, path in ((admin, "GET", READ), (operator, "POST", WRITE)):
            reply = _ask(unit, method, path, token)
            assert (reply.status_code, reply.json()["error"]) == (503, "ent_db_unavailable")
    assert web.hub.writes == []


@pytest.mark.parametrize("document", [
    "<enterprise-policy><toggles>", "<settings/>", '<?xml version="1.0" encoding="none-such"?><enterprise-policy/>',
    "<enterprise-policy/>", '<?xml version="1.0" encoding="utf-32"?><enterprise-policy/>', '<?xml version="1.0" encoding="undefined"?><enterprise-policy/>',
], ids=["cut off", "another document", "unknown encoding", "bare root", "multi-byte encoding", "undefined encoding"])
def test_a_damaged_policy_stays_closed_and_says_so(web, caplog, document):
    admin, operator = web.sign_in("administrator"), web.sign_in("operator")
    web.damage_policy(document)
    with _unit(web) as unit:
        page = _ask(unit, "GET", "/intake", admin)
        assert page.status_code == 503 and "text/html" in page.headers["content-type"]
        for token, method, path in ((admin, "GET", READ), (admin, "POST", WRITE), (operator, "POST", WRITE)):
            reply = _ask(unit, method, path, token)
            assert (reply.status_code, reply.json()["error"]) == (503, "ent_db_unavailable")
            assert "enterprise policy repair" in reply.json()["message"]    # the 503 names the command that clears it
        assert "enterprise policy repair" in page.text
        assert _ask(unit, "GET", READ, operator).status_code == 200     # needs nothing from the document
    assert web.hub.writes == []
    assert "the stored Enterprise policy cannot be read" in caplog.text


@pytest.mark.parametrize("document", ["", " ", "\n\t \n"], ids=["empty", "blank", "lines"])
def test_a_blank_policy_does_not_turn_the_allow_list_off(web, document):
    web.set_policy(network={"admin_allowlist": [PROXY + "/32"]})
    admin = web.sign_in("administrator")
    with _unit(web) as unit:
        assert _ask(unit, "GET", READ, admin).status_code == 403
        web.set_policy(network={"admin_allowlist": []})         # cleared on purpose: a whole document is saved
        assert _ask(unit, "GET", READ, admin).status_code == 200
        web.set_policy(network={"admin_allowlist": [PROXY + "/32"]})
        web.damage_policy(document)
        reply = _ask(unit, "GET", READ, admin)
        assert (reply.status_code, reply.json()["error"]) == (503, "ent_db_unavailable")
        assert "enterprise policy repair" in reply.json()["message"]


def test_an_audit_right_that_cannot_be_read_hides_the_security_events(web, monkeypatch):
    web.add_role("shelf_audit", {"analytics": rbac.RO}, {"enterprise.audit": rbac.RO})
    token = web.sign_in("shelf_audit")
    real = rbac.allows

    def allows(role_id, key, level, *, tx=None):
        if key == "enterprise.audit":
            raise store.StoreUnavailable("down")
        return real(role_id, key, level, tx=tx)

    monkeypatch.setattr(rbac, "allows", allows)
    with _unit(web) as unit:
        reply = _ask(unit, "GET", READ, token)
    assert [e["kind"] for e in reply.json()["events"]] == ["spool.added"]


@pytest.mark.parametrize("role, method, path", [
    ("administrator", "GET", "/intake"), ("administrator", "GET", READ), ("operator", "POST", WRITE), ("shelf", "GET", READ)])
def test_a_session_that_ends_before_the_policy_is_read_is_signed_out(web, monkeypatch, role, method, path):
    from spoolwarden.web.intake import IntakeApp

    web.add_role("shelf", {"spools": rbac.RW, "analytics": rbac.RO})
    token = web.sign_in(role)
    real = IntakeApp._session_user

    def then_ended(self, request):
        user = real(self, request)
        web.end_sessions()
        return user

    monkeypatch.setattr(IntakeApp, "_session_user", then_ended)
    with _unit(web) as unit:
        assert _ask(unit, method, path, token).status_code == 401
    assert web.hub.writes == []


@pytest.mark.parametrize("audited", [True, False])
def test_the_activity_switch_is_read_for_a_spool_change(web, audited):
    from spoolwarden.web import event_outbox

    web.set_policy(toggles={"activity_audit": audited})
    written = []
    sink = event_outbox.OutboxSink(SimpleNamespace(add=lambda kind, *rest: written.append(kind)))
    before = event_sink.sink()
    event_sink.set_sink(sink)
    try:
        event_sink.emit("spool.moved", {"type": "spool", "id": "1"}, {})
        event_sink.emit("auth.denied", {"type": "hub", "id": "/intake"}, {})     # a security event is always kept
    finally:
        event_sink.set_sink(before)
    assert written == (["spool.moved"] if audited else []) + ["auth.denied"]


def test_the_connector_approval_reads_a_custom_role(web):
    pytest.importorskip("mcp")
    from spoolwarden.web import app as web_app

    web.add_role("pairer", {}, {"devices.paired": rbac.RW})
    assert web_app.enterprise_login_required() is True
    assert web_app._approval_session_status(web.sign_in("pairer", aal=2))[0] is True
    assert web_app._approval_session_status(web.sign_in("operator"))[0] is False


def test_the_hub_keeps_its_own_role_for_the_same_pages(pg_cluster, pg_hub_db, refusals, tmp_path, monkeypatch):
    """The Hub mounts the same app and opens its own task context, with its own roles only."""
    from spoolwarden import storage
    from spoolwarden.web.intake import IntakeApp

    site = _installation(pg_cluster, pg_hub_db, tmp_path, monkeypatch)
    site.add_role("shelf", {"spools": rbac.RW, "analytics": rbac.RO}, {"enterprise.audit": rbac.RO})
    site.set_policy(network={"admin_allowlist": [HOME + "/32"]}, step_up={f"{WRITE_FN}:RW": {"aal": 2}})
    tools = SimpleNamespace(cfg=lambda: site.cfg, storage_list=lambda: storage.Storage([
        storage.Location(name="Rack 1", fill=storage.ANY, overflow=True, default_overflow=True, sealed=True)]))
    app = IntakeApp(tools, public_url=None, lan_cidrs=[LAN_CIDR], kit_api=site.hub, push=False)
    unit = TestClient(Starlette(routes=app.routes()), base_url=ORIGIN, client=(HOME, 50000), follow_redirects=False)
    for role in ("administrator", "shelf"):
        password, factor = site.sign_in(role), site.sign_in(role, aal=2)
        assert _ask(unit, "GET", "/intake", password).status_code == 200
        assert len(_ask(unit, "GET", READ, password).json()["events"]) == 2
        assert _ask(unit, "POST", WRITE, password).json()["error"] == "step_up_required"
        assert _ask(unit, "POST", WRITE, factor).status_code == 200
