"""What the web unit does with the owner's three settings for the connector's sign-in (security_limits.py): wrong
passphrases before a wait, whether the passphrase is asked at all, and the days a connector lasts without use. The app
is the one the web unit runs, asked for the paths nginx hands it (the public prefix stripped); a setting saved while
it runs counts at the next use."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("mcp")

from mcp.server.auth.provider import RefreshToken  # noqa: E402
from mcp.shared.auth import OAuthClientInformationFull  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from spoolwarden import config, security_limits  # noqa: E402
from spoolwarden.web import app as web_app, auth  # noqa: E402
from test_w01_t04_8b_1 import HubKit, moved_pg  # noqa: E402,F401  (fixture)
from test_web_app import AWAY, HOME, ORIGIN, PASS, PUBLIC, CapKit, env, fake, readers, sm, store  # noqa: E402,F401
from test_web_auth import CB, _pkce  # noqa: E402

DAY = 24 * 3600                      # seconds
ADMIN = {"admin_username": "boss", "admin_password": "right", "admin_code": ""}   # the fake Hub accepts this one


def _set(**values) -> None:
    """Values written into `security` as a save on the Hub would leave them."""
    cfg = config.load()
    cfg["security"] = {**cfg["security"], **values}
    config.save(cfg)


@pytest.fixture
def build(sm, store, fake):
    return lambda: web_app.build_app(sm=sm, store=store, claude=fake, kit_api=CapKit(sm))


@pytest.fixture
def c(build):
    return TestClient(build(), base_url=ORIGIN, client=HOME)


def _start(c):
    """A registered connector at the sign-in page: (client id, PKCE verifier, pending request)."""
    cid = c.post("/register", json={
        "redirect_uris": [CB], "client_name": "Claude", "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}).json()["client_id"]
    verifier, challenge = _pkce()
    r = c.get("/authorize", params={
        "response_type": "code", "client_id": cid, "redirect_uri": CB, "code_challenge": challenge,
        "code_challenge_method": "S256", "state": "st8", "scope": "filament"}, follow_redirects=False)
    assert r.status_code == 302, r.text
    return cid, verifier, parse_qs(urlparse(r.headers["location"]).query)["req"][0]


def _page(c, rid):
    return c.get("/login", params={"req": rid})


def _post(c, rid, origin=ORIGIN, **fields):
    return c.post("/login", data={"req": rid, **fields}, headers={"Origin": origin}, follow_redirects=False)


def _tokens(c, cid, verifier, allowed):
    assert allowed.status_code == 302, allowed.text
    code = parse_qs(urlparse(allowed.headers["location"]).query)["code"][0]
    t = c.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CB,
                                      "client_id": cid, "code_verifier": verifier})
    assert t.status_code == 200, t.text
    return t.json()


def _refresh(c, cid, token):
    return c.post("/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": cid})


# ---------- wrong passphrases before a wait ----------

def test_the_saved_number_of_tries_counts_without_a_restart(c):
    _cid, _verifier, rid = _start(c)
    _set(login_tries=2)
    assert [_post(c, rid, passphrase="wrong").status_code for _ in range(3)] == [401, 401, 429]
    assert _post(c, rid, passphrase=PASS).status_code == 429
    _set(login_tries=3)
    assert _post(c, rid, passphrase="wrong").status_code == 401
    assert _post(c, rid, passphrase="wrong").status_code == 429


def test_no_limit_on_wrong_passphrases(c):
    _set(login_tries=0)
    cid, verifier, rid = _start(c)
    assert [_post(c, rid, passphrase="wrong").status_code for _ in range(10)] == [401] * 10
    _tokens(c, cid, verifier, _post(c, rid, passphrase=PASS))
    _cid, _verifier, rid = _start(c)
    _set(login_tries=5)                       # the earlier failures are still counted
    assert _post(c, rid, passphrase=PASS).status_code == 429


# ---------- the passphrase switched off ----------

def test_without_the_passphrase_allow_is_enough(c, env, tmp_path):
    (tmp_path / "etc" / "web_passphrase").unlink()      # none set, and none needed
    _set(passphrase_required=False, login_tries=1)
    cid, verifier, rid = _start(c)
    page = _page(c, rid)
    assert page.status_code == 200 and "name=passphrase" not in page.text and "type=submit" in page.text
    assert _post(c, rid, origin="https://evil.example").status_code == 403
    away = TestClient(c.app, base_url=ORIGIN, client=AWAY)
    assert _post(away, rid).status_code == 403
    assert _tokens(c, cid, verifier, _post(c, rid))["access_token"]
    cid, verifier, rid = _start(c)                      # nothing is guessed, so nothing is counted
    _tokens(c, cid, verifier, _post(c, rid))


def test_without_the_passphrase_an_administrator_still_signs_in(build, store, monkeypatch):
    monkeypatch.setattr(web_app, "enterprise_login_required", lambda: True)
    monkeypatch.setattr(web_app, "hub_admin_approval",
                        lambda kit, user, password, code, client: None if password == "right" else "signin_admin_wrong")
    c = TestClient(build(), base_url=ORIGIN, client=HOME)
    _set(passphrase_required=False, login_tries=3)
    _cid, _verifier, rid = _start(c)
    page = _page(c, rid)
    assert "name=passphrase" not in page.text and "name=admin_password" in page.text
    for fields in ({}, {**ADMIN, "admin_password": "guess"}):
        r = _post(c, rid, **fields)
        assert r.status_code == 401 and "role=alert" in r.text and "name=passphrase" not in r.text
    assert not store.d["codes"]
    assert _post(c, rid, **{**ADMIN, "admin_password": "guess"}).status_code == 401
    assert _post(c, rid, **ADMIN).status_code == 429        # refused administrator sign-ins are counted


def test_a_form_opened_while_off_and_sent_once_on_again_gets_the_field(c, store):
    _set(passphrase_required=False)
    _cid, _verifier, rid = _start(c)
    assert "name=passphrase" not in _page(c, rid).text
    _set(passphrase_required=True)
    r = _post(c, rid)
    assert r.status_code == 401 and "name=passphrase" in r.text
    assert not store.d["codes"]


def test_settings_that_cannot_be_read_ask_and_keep_the_defaults(c, store, monkeypatch):
    _set(passphrase_required=False, login_tries=1, connector_days=365)
    cid, verifier, rid = _start(c)

    def away():
        raise OSError("the database does not answer")

    monkeypatch.setattr(security_limits, "config", SimpleNamespace(load=away, DEFAULTS=config.DEFAULTS))
    assert "name=passphrase" in _page(c, rid).text
    assert [_post(c, rid, passphrase="wrong").status_code for _ in range(4)] == [401] * 4
    _tokens(c, cid, verifier, _post(c, rid, passphrase=PASS))          # the right one is not counted
    _cid, _verifier, rid = _start(c)
    assert [_post(c, rid, passphrase="wrong").status_code for _ in range(2)] == [401, 429]
    entry = next(iter(store.d["refresh"].values()))
    assert entry["expires_at"] - entry["issued_at"] == 60 * DAY


# ---------- the days a connector lasts without use ----------

def _age(store, days, *, old_format=False):
    """Makes the one refresh token look issued `days` ago; `old_format`: as 0.8.2 wrote it, with no issue time."""
    with store.edit():
        entry = next(iter(store.d["refresh"].values()))
        entry["issued_at"] -= days * DAY
        entry["expires_at"] -= days * DAY
        if old_format:
            del entry["issued_at"]
        store.save()


def test_fewer_days_end_an_older_connector_at_once(c, store):
    cid, verifier, rid = _start(c)
    token = _tokens(c, cid, verifier, _post(c, rid, passphrase=PASS))["refresh_token"]
    _age(store, 8)
    _set(connector_days=7)
    r = _refresh(c, cid, token)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    _set(connector_days=60)
    assert _refresh(c, cid, token).status_code == 200


def test_the_next_token_gets_the_days_now_set(c, store):
    cid, verifier, rid = _start(c)
    token = _tokens(c, cid, verifier, _post(c, rid, passphrase=PASS))["refresh_token"]
    _age(store, 6)
    _set(connector_days=7)
    before = int(time.time())
    assert _refresh(c, cid, token).status_code == 200
    entry = next(iter(store.d["refresh"].values()))
    assert before <= entry["issued_at"] <= int(time.time())
    assert entry["expires_at"] == entry["issued_at"] + 7 * DAY


def test_a_token_from_the_release_before_counts_from_its_60_days(c, store):
    cid, verifier, rid = _start(c)
    token = _tokens(c, cid, verifier, _post(c, rid, passphrase=PASS))["refresh_token"]
    _age(store, 10, old_format=True)          # ends in 50 days
    _set(connector_days=7)
    assert _refresh(c, cid, token).status_code == 400
    _set(connector_days=60)
    assert _refresh(c, cid, token).status_code == 200


@pytest.fixture
def own_dirs(tmp_path, monkeypatch):
    for name in ("SPOOLWARDEN_STATE", "SPOOLWARDEN_ETC"):
        monkeypatch.setenv(name, str(tmp_path / name.lower()))


def test_the_days_hold_in_the_database_mode(own_dirs, moved_pg, tmp_path):
    """The sign-ins live in the database and reach the web unit through the Hub; the issue time goes with them."""
    store = auth.Store(tmp_path / "oauth.json", kit=HubKit())
    provider = auth.Provider(store, PUBLIC, connector_days=security_limits.connector_days)
    client = OAuthClientInformationFull(client_id="c1", redirect_uris=[CB])
    now = int(time.time())
    grant = {"client_id": "c1", "scopes": ["filament"], "resource": None, "access": "none"}
    with store.edit():
        store.d["refresh"][auth._h("new")] = {**grant, "issued_at": now - 8 * DAY, "expires_at": now + 52 * DAY}
        store.d["refresh"][auth._h("old")] = {**grant, "expires_at": now + 50 * DAY}      # 0.8.2: issued 10 days ago
        store.save()
    load = lambda token: asyncio.run(provider.load_refresh_token(client, token))  # noqa: E731
    _set(connector_days=7)
    assert load("new") is None and load("old") is None
    _set(connector_days=60)
    assert load("new") and load("old")
    _set(connector_days=9)
    held = load("new")
    assert isinstance(held, RefreshToken) and load("old") is None
    asyncio.run(provider.exchange_refresh_token(client, held, ["filament"]))
    with store.edit():
        fresh = [v for k, v in store.d["refresh"].items() if k != auth._h("old")]
    assert [v["expires_at"] - v["issued_at"] for v in fresh] == [9 * DAY]
