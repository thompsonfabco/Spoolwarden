"""The event feeds read in the caller's own database context (storage design revision 5, the event-feed views: the
Hub, the kit API, the phone web app and the Android events loop read `repos.events` inside the caller's verified
context, `v_auditor.event` at auditor level, else `v_self.event`). Per surface family: a caller without the audit
right sees no security event and an administrator does, and the store's read ran in the caller's context (user,
setup code grant, device), not in a task context. The store-level proofs pass an allowing decision with a caller
that is not at auditor level: the database's view alone leaves the security events out."""
from __future__ import annotations

import enterprise_seal
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import audit_read, config, event_sink, events, pairing, setup_code, helper as setup_helper, setup_page
from spoolwarden.api import create_app
from spoolwarden.enterprise import policy, rbac, sessions, siem, users
from spoolwarden.enterprise.siem import pump as siem_pump
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.inventory_client import InventoryClient

CODE = "13572468"
HOST = "workshop-hub"
BASE = f"https://{HOST}:8710"
VIEWER_PW = "Kx4-orchid-harbor-52"
ADMIN_PW = "Tq7-zebra-lantern-91"
SECURITY = ("auth.login_failed", "siem.gap", "device.paired")


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    (tmp_path / "backups").mkdir(exist_ok=True)
    monkeypatch.setenv("FK_BACKUPS", str(tmp_path / "backups"))
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    monkeypatch.setenv("FK_SETUP_SOCKET", str(tmp_path / "no-helper.sock"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    monkeypatch.setattr(siem_pump, "_ensure_worker", lambda: None)
    setup_code.write(CODE)
    setup_helper._REPLY_EVENTS.clear()
    helper_client.set_transport(setup_helper.handle)
    event_sink.set_sink(event_sink.StoreSink())
    yield
    helper_client.set_transport(None)
    event_sink.set_sink(None)


@pytest.fixture
def contexts(monkeypatch):
    """The context kind of every transaction `repos.events.read` ran in."""
    seen: list[str] = []
    real = events_repo.read

    def spy(tx, *a, **kw):
        seen.append(tx.context_kind)
        return real(tx, *a, **kw)

    monkeypatch.setattr(events_repo, "read", spy)
    return seen


def _audit_events():
    events.write("auth.login_failed", {"type": "hub", "id": "boss"}, event_sink.HUB,
                 {"username": "boss", "ip": "10.0.0.7", "reason": "bad_password"})
    events.write("siem.gap", {"type": "hub", "id": "siem"}, event_sink.HUB,
                 {"count": 1, "first": 1, "last": 1, "reason": "pruned"})
    events.write("device.paired", {"type": "device", "id": "d1"}, event_sink.HUB, {"kind": "phone"})
    events.write("spool.moved", {"type": "spool", "id": "7"}, event_sink.HUB, {"spool": "7"})


def _security_in(text: str) -> list[str]:
    return [k for k in SECURITY if f'"{k}"' in text]


def _multiuser():
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": False, "local_accounts": True})
    policy.save_policy(pol)


def _no_device_token_event(fn):
    prev = event_sink.sink()
    event_sink.set_sink(None)
    try:
        return fn()
    finally:
        event_sink.set_sink(prev)


# ---------------------------------------------------------------- the kit API (Android EventsLoop, PC sync)


def _token(c, username, password):
    r = c.post("/api/auth/login", json={"username": username, "password": password, "client": "pc-sync"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def test_the_kit_api_feed_reads_in_the_callers_user_context(spoolman_url, contexts):
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    c = TestClient(create_app(sm=sm))
    users.create_user("vu", "viewer", password=VIEWER_PW)
    users.create_user("boss", "administrator", password=ADMIN_PW)
    viewer, admin = _token(c, "vu", VIEWER_PW), _token(c, "boss", ADMIN_PW)
    _audit_events()
    contexts.clear()
    r = c.get("/api/events", headers=viewer)
    assert r.status_code == 200 and "spool.moved" in r.text, r.text
    assert not _security_in(r.text), _security_in(r.text)
    assert contexts and set(contexts) == {"user"}, contexts
    contexts.clear()
    r = c.get("/api/events", headers=admin)
    assert r.status_code == 200 and set(_security_in(r.text)) == set(SECURITY), r.text
    assert contexts and set(contexts) == {"user"}, contexts


def test_the_store_leaves_security_events_out_in_a_viewers_context_whatever_the_decision():
    users.create_user("vu", "viewer", password=VIEWER_PW)
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _audit_events()
    vtok, _ = enterprise_seal.mint_test_session(users.get_by_username("vu"), kind="api", auth_method="local")
    atok, _ = enterprise_seal.mint_test_session(users.get_by_username("boss"), kind="api", auth_method="local")
    forged = audit_read.decide({"role": "administrator"}, caller=audit_read.caller("user", vtok))
    kinds = [e["kind"] for e in events.read(since=0, limit=1000, audit=forged)["events"]]
    assert "spool.moved" in kinds and not set(kinds) & set(SECURITY), kinds
    auditor = audit_read.decide({"role": "administrator"}, caller=audit_read.caller("user", atok))
    kinds = [e["kind"] for e in events.read(since=0, limit=1000, audit=auditor)["events"]]
    assert set(SECURITY) <= set(kinds), kinds


# ---------------------------------------------------------------- the Hub page


def _page_client(**cookies):
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {HOST})
    c = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url=BASE)
    for k, v in cookies.items():
        c.cookies.set(k, v)
    return c


def test_the_hub_page_feeds_read_in_the_signed_in_users_context(contexts):
    users.create_user("vu", "viewer", password=VIEWER_PW)
    users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser()
    _audit_events()
    vtok, _ = enterprise_seal.mint_test_session(users.get_by_username("vu"), kind="browser", auth_method="local")
    atok, _ = enterprise_seal.mint_test_session(users.get_by_username("boss"), kind="browser", auth_method="local")
    for url in ("/setup/api/activity", "/setup/api/events"):
        # with role-based access off, the Setup Console's API is the administrators' (setup_page's multi-user guard,
        # as before the database): a viewer is refused before any read; a viewer's feed without the security events
        # is proven on the kit API above
        contexts.clear()
        r = _page_client(**{sessions.SESSION_COOKIE: vtok}).get(url)
        assert r.status_code == 403 and "administrator role required" in r.text, (url, r.text)
        assert not contexts, (url, contexts)
        r = _page_client(**{sessions.SESSION_COOKIE: atok}).get(url)
        assert r.status_code == 200 and "auth.login_failed" in r.text, (url, r.text)
        assert contexts and set(contexts) == {"user"}, (url, contexts)


def test_the_hub_page_unlocked_with_the_code_reads_in_its_grants_context(contexts):
    _audit_events()
    contexts.clear()
    r = _page_client().get("/setup/api/activity", headers={"X-Setup-Code": CODE})
    assert r.status_code == 200 and "auth.login_failed" in r.text, r.text
    assert contexts and set(contexts) == {"setup_code"}, contexts


# ---------------------------------------------------------------- the phone web app (the web unit's pairing)


def test_the_web_units_feed_reads_in_its_device_context(spoolman_url, contexts):
    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    c = TestClient(create_app(sm=sm))
    web = {"Authorization": "Bearer " + _no_device_token_event(
        lambda: pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code))}
    _audit_events()
    contexts.clear()
    r = c.get("/api/events", headers=web)
    assert r.status_code == 200 and "spool.moved" in r.text, r.text
    assert not _security_in(r.text), _security_in(r.text)
    assert contexts and set(contexts) == {"device"}, contexts


def test_the_store_never_shows_security_events_to_a_device_context():
    """RF-043: a device context never reaches the auditor tier, not even when its device role holds enterprise.audit
    read; it sees the other events only."""
    _audit_events()
    forged = audit_read.decide({"role": "administrator"}, caller=audit_read.caller("device", "web_role"))
    kinds = [e["kind"] for e in events.read(since=0, limit=1000, audit=forged)["events"]]
    assert "spool.moved" in kinds and not set(kinds) & set(SECURITY), kinds     # device-web: no audit right
    rbac.create_role("web-audit", "Web audit", sections={"spools": rbac.RO},
                     functions={"enterprise.audit": rbac.RO})
    pol = policy.load_policy()
    pol["devices"]["web_role"] = "web-audit"
    policy.save_policy(pol)
    kinds = [e["kind"] for e in events.read(since=0, limit=1000, audit=forged)["events"]]
    assert "spool.moved" in kinds and not set(kinds) & set(SECURITY), kinds     # the audit right does not count


# ---------------------------------------------------------------- the phone web app, a user signed in


class _HubOverTestClient:
    """The phone web app's kit API (slots.KitApi) against the kit API app in-process: this app's pairing, or the
    signed-in user's own session when the feed relays it (`bearer`)."""

    def __init__(self, client, pairing_token):
        self.c, self.tok = client, pairing_token
        self.bearers: list[str] = []

    def get(self, path, *, bearer=None):
        self.bearers.append(bearer or "")
        r = self.c.get(path, headers={"Authorization": "Bearer " + (bearer or self.tok)})
        assert r.status_code == 200, (path, r.status_code, r.text)
        return r.json()


def test_the_phone_web_app_relays_a_signed_in_users_session_so_the_feed_reads_in_their_context(spoolman_url,
                                                                                            contexts):
    from spoolwarden.web.intake import IntakeApp

    sm = InventoryClient(spoolman_url)
    sm.ensure_fields()
    hub = _HubOverTestClient(TestClient(create_app(sm=sm)), _no_device_token_event(
        lambda: pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)))
    rbac.create_role("auditor", "Auditor", sections={"spools": rbac.RO, "recent": rbac.RO, "analytics": rbac.RO},
                     functions={"enterprise.audit": rbac.RO})
    users.create_user("vu", "viewer", password=VIEWER_PW)
    users.create_user("aud", "auditor", password=ADMIN_PW)
    _multiuser()
    _audit_events()
    vtok, _ = enterprise_seal.mint_test_session(users.get_by_username("vu"), kind="browser", auth_method="local")
    atok, _ = enterprise_seal.mint_test_session(users.get_by_username("aud"), kind="browser", auth_method="local")

    class _Tools:
        def cfg(self):
            return config.load()

    phone = Starlette(routes=IntakeApp(_Tools(), public_url=None, lan_cidrs=["127.0.0.0/8"], kit_api=hub, push=False,
                                       host_ok=lambda _r: True).routes())
    for url in ("/intake/api/events", "/intake/api/activity"):
        ic = TestClient(phone, client=("127.0.0.1", 1234), base_url=BASE)
        ic.cookies.set(sessions.SESSION_COOKIE, vtok)
        contexts.clear()
        hub.bearers.clear()
        r = ic.get(url)
        assert r.status_code == 200 and "spool.moved" in r.text, (url, r.text)
        assert not _security_in(r.text), (url, _security_in(r.text))
        assert hub.bearers == [vtok], url                  # the viewer's own session, not the pairing
        assert contexts and set(contexts) == {"user"}, (url, contexts)

        ic.cookies.set(sessions.SESSION_COOKIE, atok)
        contexts.clear()
        hub.bearers.clear()
        r = ic.get(url)
        assert r.status_code == 200, (url, r.text)
        assert hub.bearers == [atok], url
        assert contexts and set(contexts) == {"user"}, (url, contexts)
        # an auditor reads the security events in its own context: the Hub's v_auditor view, not the pairing's
        assert "auth.login_failed" in r.text, (url, r.text)
