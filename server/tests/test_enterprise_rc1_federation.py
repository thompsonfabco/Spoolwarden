"""Federation, revocation and address findings (RF-005, 007, 008, 009, 011, 022, 035, 036, 037, 038;
RF-070 items 4 and 5). Each test is the reviewer's proof or stated failing test, run against the real engine, helper
and PostgreSQL store. Each refusal test fails on the reviewed tree for the reason the finding gives; the tests that
show the legitimate path still works (the victim's own sign-in, an unrevoked code, a role change after a mint) are
controls.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import secrets
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import enterprise_seal
import pytest
from starlette.datastructures import Headers

from spoolwarden import config, event_sink, pairing, setup_code, helper as setup_helper, setup_page
from spoolwarden.api import create_app, middleware as api
from spoolwarden.api import routes_enterprise as api_ent
from spoolwarden.enterprise import mfa, oidc_auth, policy, saml_auth, secrets_store, sessions, users
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.auth.types import ClientContext
from spoolwarden.enterprise.store import break_glass
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.errors import StoreUnavailable
from spoolwarden.enterprise.store.repos import lockout as lockout_repo
from spoolwarden.enterprise.store.repos import sessions as sessions_repo

ISS = "https://oidc.example.test"
CLIENT_ID = "spoolwarden"
SP_BASE = "https://workshop-hub:8710"
IDP_ENTITY = "https://idp.example.test/meta"
ADMIN_PW = "Tq7-zebra-lantern-91"
NEW_PW = "Vn9-timber-quartz-74"
OP_PW = "Mv2-copper-meadow-38"
CODE = "24681357"


# ---------------------------------------------------------------- shared set-up


def _idp_pair():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test IdP")])
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode("ascii")
    return key, cert_pem, key_pem


_IDP = {}


def _idp():
    if not _IDP:
        _IDP["key"], _IDP["cert"], _IDP["key_pem"] = _idp_pair()
    return _IDP


@pytest.fixture
def env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    monkeypatch.setenv("FK_SETUP_RUN", str(tmp_path / "run"))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    setup_code.write(CODE)
    secrets_store._load_or_create_kek(create=True)
    enterprise_seal.fast_scrypt(monkeypatch)
    sessions.clear_rate_limits()
    event_sink.set_sink(None)
    helper_client.set_transport(setup_helper.handle)
    pol = policy.load_policy()
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, "ldap_sso": True,
                           "saml_sso": True, "oidc_sso": True, "admins_local_only": False})
    pol["password"]["ip_rate_max"] = 200
    pol["ldap"].update({"url": "ldaps://dir.example.test:636", "base_dn": "dc=example,dc=test",
                        "jit_provision": True, "default_role": "operator"})
    pol["saml"].update({"sp_base_url": SP_BASE, "idp_entity_id": IDP_ENTITY, "idp_sso_url": "https://idp.example.test/sso",
                        "idp_cert_pem": _idp()["cert"], "jit_provision": True, "default_role": "operator"})
    pol["oidc"].update({"enabled": True, "issuer_url": ISS, "client_id": CLIENT_ID,
                        "redirect_uri": f"{SP_BASE}/auth/oidc/callback", "jit_provision": True,
                        "default_role": "operator"})
    policy.save_policy(pol)
    yield tmp_path
    helper_client.set_transport(None)
    sessions.clear_rate_limits()
    event_sink.set_sink(None)


def _ctx(ip: str = "198.51.100.7", *, surface: str = "hub", kind: str = "browser") -> ClientContext:
    return ClientContext(kind=kind, surface=surface, client_type="hub", client_ip=ip,  # type: ignore[arg-type]
                         user_agent="federation-test")


def _set_policy(**sections) -> dict:
    pol = policy.load_policy()
    for sec, vals in sections.items():
        if isinstance(pol.get(sec), dict) and isinstance(vals, dict):
            pol[sec].update(vals)
        else:
            pol[sec] = vals
    return policy.save_policy(pol)


# ---------------------------------------------------------------- RF-011: OIDC response bound to its sign-in


class _FakeIdp:
    """The IdP's token endpoint and keys (A's proof): an RS256 ID token carrying the nonce of the flow it answers."""

    def __init__(self, monkeypatch):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        self.jwt = jwt
        self.priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        nums = self.priv.public_key().public_numbers()
        b64 = lambda n: base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()
        self.jwks = {"keys": [{"kty": "RSA", "use": "sig", "kid": "k1", "alg": "RS256", "n": b64(nums.n),
                               "e": b64(nums.e)}]}
        self.nonce = ""
        self.token_calls = 0
        disc = {"issuer": ISS, "authorization_endpoint": f"{ISS}/auth", "token_endpoint": f"{ISS}/token",
                "jwks_uri": f"{ISS}/jwks"}
        monkeypatch.setattr(oidc_auth, "discover", lambda *a, **k: dict(disc))
        monkeypatch.setattr(oidc_auth, "_fetch_json", self._fetch)

    def _fetch(self, url, **kw):
        if url.endswith("/jwks"):
            return self.jwks
        if url.endswith("/token"):
            self.token_calls += 1
            now = int(time.time())
            claims = {"iss": ISS, "aud": CLIENT_ID, "sub": "sub-victim", "iat": now, "exp": now + 300,
                      "nonce": self.nonce, "preferred_username": "victim"}
            return {"id_token": self.jwt.encode(claims, self.priv, algorithm="RS256", headers={"kid": "k1"})}
        raise AssertionError(f"unexpected fetch {url}")

    def start(self, ctx: ClientContext):
        """The victim's start: its pending reference and the state the IdP sends back with the code."""
        out = signin.begin("oidc", {}, ctx)
        assert out.state == "CHALLENGE", out
        q = parse_qs(urlsplit(out.challenge.data["redirect_url"]).query)
        self.nonce = q["nonce"][0]
        return out.pending_ref, out.challenge.data["state"]


@pytest.mark.parametrize("surface", ["hub", "api"])
def test_rf011_a_leaked_oidc_code_and_state_complete_no_other_sign_in(env, monkeypatch, surface):
    """A's proof (test_oidc_code_completes_for_another_client): the attacker's begin with the victim's code and state
    printed COMPLETE. Now it is refused, on the Hub surface and on the Kit API's, and the code is never redeemed."""
    idp = _FakeIdp(monkeypatch)
    _, state = idp.start(_ctx("198.51.100.7"))
    out = signin.begin("oidc", {"code": "leaked-code", "state": state}, _ctx("203.0.113.66", surface=surface,
                                                                             kind="client" if surface == "api" else "browser"))
    assert out.state == "REFUSED", out
    assert out.session_token in (None, "")
    assert idp.token_calls == 0


def test_rf011_the_attackers_own_pending_sign_in_cannot_take_the_victims_code(env, monkeypatch):
    idp = _FakeIdp(monkeypatch)
    _, state = idp.start(_ctx("198.51.100.7"))
    mine = signin.begin("oidc", {}, _ctx("203.0.113.66"))
    assert mine.state == "CHALLENGE"
    out = signin.continue_step(mine.pending_ref, "oidc", {"code": "leaked-code", "state": state}, _ctx("203.0.113.66"))
    assert (out.state, out.error_code) == ("REFUSED", "invalid_state"), out
    assert idp.token_calls == 0


def test_rf011_the_victims_own_continue_completes(env, monkeypatch):
    idp = _FakeIdp(monkeypatch)
    ref, state = idp.start(_ctx("198.51.100.7"))
    out = signin.continue_step(ref, "oidc", {"code": "good-code", "state": state}, _ctx("198.51.100.7"))
    assert out.state == "COMPLETE", out
    assert out.session["auth_method"] == "oidc"


def test_rf070_5_the_oidc_redirect_is_never_the_clients_pkce_redirect(env, monkeypatch):
    """With oidc.redirect_uri unset the IdP was sent the client's own PKCE redirect (providers/oidc.py:76)."""
    _FakeIdp(monkeypatch)
    _set_policy(oidc={"redirect_uri": ""})
    out = signin.begin("oidc", {}, _ctx(), pkce_challenge=enterprise_seal.s256_challenge("v" * 43),
                       redirect_uri="http://127.0.0.1:9999/cb")
    assert out.state == "REFUSED", out
    if out.challenge is not None:
        assert "127.0.0.1" not in out.challenge.data.get("redirect_url", "")


# ---------------------------------------------------------------- RF-011: SAML response bound to its sign-in


def _saml_response(req_id: str, *, name_id: str = "saml-victim", name_format: str = "") -> str:
    from lxml import etree
    from signxml import XMLSigner

    now = dt.datetime.now(dt.timezone.utc)
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
    fmt = f' Format="{name_format}"' if name_format else ""
    acs = f"{SP_BASE}/auth/saml/acs"
    xml = (
        f'<samlp:Response xmlns:samlp="{saml_auth.SAMLP_NS}" xmlns:saml="{saml_auth.SAML_NS}" '
        f'ID="r_{secrets.token_hex(6)}" Version="2.0" IssueInstant="{iso(now)}" InResponseTo="{req_id}" '
        f'Destination="{acs}"><saml:Issuer>{IDP_ENTITY}</saml:Issuer>'
        f'<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
        f'<saml:Assertion ID="a_{secrets.token_hex(8)}" Version="2.0" IssueInstant="{iso(now)}">'
        f'<saml:Issuer>{IDP_ENTITY}</saml:Issuer><saml:Subject><saml:NameID{fmt}>{name_id}</saml:NameID>'
        f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData Recipient="{acs}" NotOnOrAfter="{iso(now + dt.timedelta(minutes=5))}" '
        f'InResponseTo="{req_id}"/></saml:SubjectConfirmation></saml:Subject>'
        f'<saml:Conditions NotBefore="{iso(now - dt.timedelta(minutes=1))}" '
        f'NotOnOrAfter="{iso(now + dt.timedelta(minutes=5))}"><saml:AudienceRestriction>'
        f'<saml:Audience>{SP_BASE}/auth/saml/metadata.xml</saml:Audience></saml:AudienceRestriction></saml:Conditions>'
        f'<saml:AuthnStatement AuthnInstant="{iso(now)}" SessionIndex="sidx-1"/>'
        f'</saml:Assertion></samlp:Response>'
    ).encode("utf-8")
    signed = XMLSigner(c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#").sign(
        etree.fromstring(xml), key=_idp()["key_pem"], cert=_idp()["cert"])
    return base64.b64encode(etree.tostring(signed)).decode("ascii")


def _saml_start(ip: str = "198.51.100.7"):
    out = signin.begin("saml", {}, _ctx(ip))
    assert out.state == "CHALLENGE", out
    return out.pending_ref, out.challenge.data["request_id"]


def test_rf011_a_leaked_saml_response_completes_no_other_sign_in(env):
    """The browser binding was the client's own `cookie_nonce` (A-66 step 6, B-110): the attacker sent the request id
    printed inside the response and completed. The id is now worked out from the pending sign-in on the server."""
    victim_ref, req_id = _saml_start()
    assert req_id == saml_auth.request_id_for(victim_ref)
    leaked = _saml_response(req_id)
    mine = signin.begin("saml", {}, _ctx("203.0.113.66"))
    out = signin.continue_step(mine.pending_ref, "saml", {"saml_response": leaked, "cookie_nonce": req_id},
                               _ctx("203.0.113.66"))
    assert (out.state, out.error_code) == ("REFUSED", "nonce_mismatch"), out
    one_shot = signin.begin("saml", {"SAMLResponse": _saml_response(_saml_start()[1])}, _ctx("203.0.113.66"))
    assert one_shot.state == "REFUSED", one_shot


def test_rf011_the_victims_own_saml_response_completes(env):
    ref, req_id = _saml_start()
    out = signin.continue_step(ref, "saml", {"saml_response": _saml_response(req_id)}, _ctx())
    assert out.state == "COMPLETE", out
    assert out.session["auth_method"] == "saml"


def test_rf011_cookie_nonce_is_dropped_from_every_client_proof():
    from spoolwarden.setup_console import enterprise as enterprise_tab

    for sanitize in (api_ent._sanitize_proof, enterprise_tab._sanitize_proof):
        assert sanitize({"cookie_nonce": "fk_x", "saml_response": "r"}) == {"saml_response": "r"}


def test_rf011_federated_providers_refuse_a_surface_they_do_not_declare(env):
    from spoolwarden.enterprise.auth import registry

    pol = policy.load_policy()
    for pid in ("oidc", "saml"):
        prov = registry.get(pid)
        assert prov.applicable(None, pol, _ctx(surface="hub")) is True
        assert prov.applicable(None, pol, _ctx(surface="api", kind="client")) is False


def test_rf070_4_a_transient_saml_name_id_makes_no_account(env):
    ref, req_id = _saml_start()

    def count():
        with get_store("helper").read.helper() as tx:
            return len(users.list_users(tx=tx))
    before = count()
    out = signin.continue_step(
        ref, "saml",
        {"saml_response": _saml_response(req_id, name_id=f"tr-{secrets.token_hex(4)}",
                                         name_format=saml_auth.NAMEID_TRANSIENT)}, _ctx())
    assert (out.state, out.error_code) == ("REFUSED", "invalid_assertion"), out
    assert count() == before


# ---------------------------------------------------------------- RF-009: self-service password change


def _mint_local(username: str, password: str, *, totp_secret: str = "", recovery: str = "") -> dict:
    ref = secrets.token_urlsafe(24)
    r1 = setup_helper.handle({"op": "enterprise_factor_verify", "client": "127.0.0.1", "pending_ref": ref,
                              "provider": "password", "username": username, "proof": {"password": password}})
    assert r1["ok"] is True, r1
    # the next time step: enrolment confirmed the current one, and a used step is refused as a replay
    proof = {"code": mfa.totp_code(totp_secret, time.time() + 30)} if totp_secret else {"code": recovery}
    r2 = setup_helper.handle({"op": "enterprise_factor_verify", "client": "127.0.0.1", "pending_ref": ref,
                              "provider": "totp" if totp_secret else "recovery", "user_id": r1["user_id"],
                              "proof": proof})
    assert r2["ok"] is True, r2
    return setup_helper.handle({"op": "enterprise_session_create_local", "client": "127.0.0.1", "pending_ref": ref,
                                "kind": "browser", "client_type": "hub", "client_ip": "127.0.0.1",
                                "user_agent": "pytest"})


def test_rf009_a_hand_off_code_and_device_marker_end_with_a_self_service_password_change(env, pg_store):
    """B-84: a code minted from a stolen browser session S1 still exchanged after the victim changed the password
    from S2 keeping S2 (no revocation note on that path); the account's device marker stayed known."""
    u = users.create_user("pat", "operator", password=ADMIN_PW)
    secret, codes = enterprise_seal.enrol_totp(u["id"])
    s1 = _mint_local("pat", ADMIN_PW, totp_secret=secret)
    s2 = _mint_local("pat", ADMIN_PW, recovery=codes[0])
    assert s1["ok"] and s2["ok"], (s1, s2)
    verifier = secrets.token_urlsafe(48)
    code = setup_helper.handle({"op": "enterprise_pkce_create_local", "client": "127.0.0.1",
                                "enterprise_session": s1["token"], "redirect_uri": "spoolwarden://auth/callback",
                                "code_challenge": enterprise_seal.s256_challenge(verifier), "client_type": "android"})
    assert code["ok"] is True, code
    marker = f"known:{u['id']}|dev:{hashlib.sha256(b'stolen-device').hexdigest()}"
    with get_store("service").write.task("signin") as tx:
        lockout_repo.marker_set(tx, marker, dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=10))

    r = setup_helper.handle({"op": "enterprise_change_password", "client": "127.0.0.1",
                             "enterprise_session": s2["token"], "user_id": u["id"], "current_password": ADMIN_PW,
                             "new_password": NEW_PW, "keep_session_id": s2["session_id"]})
    assert r["ok"] is True, r
    assert sessions.validate_session(s2["token"], touch=False) is not None     # the caller's own session stays

    ex = setup_helper.handle({"op": "enterprise_pkce_exchange", "client": "127.0.0.1", "code": code["code"],
                              "code_verifier": verifier, "redirect_uri": "spoolwarden://auth/callback",
                              "client_ip": "127.0.0.1", "user_agent": "android"})
    assert ex["ok"] is False, ex
    with get_store("service").write.task("signin") as tx:
        assert lockout_repo.marker_live(tx, marker) is None


# ---------------------------------------------------------------- RF-035: federated codes and revocation


def _oidc_user(name: str) -> dict:
    return users.create_user(name, "operator", source="oidc", issuer=ISS, subject=f"sub-{name}")


def _fed_code(user: dict, *, amr=("fed",), oidc_sid: str = "") -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    code = enterprise_seal.create_test_pkce_code(user, "pc-sync", enterprise_seal.s256_challenge(verifier),
                                                 "http://127.0.0.1:9999/cb", auth_method="oidc", amr=amr,
                                                 oidc_sid=oidc_sid)
    return code, verifier


def _exchange(code: str, verifier: str):
    return signin.exchange_pkce(code, verifier, "http://127.0.0.1:9999/cb",       # the redirect _fed_code minted for
                                ClientContext(kind="client", surface="pkce", client_type="client",
                                              client_ip="127.0.0.1"))


def test_rf035_an_administrators_revoke_ends_an_unredeemed_federated_code(env):
    """A-80 / B-100: api.pkce_exchange had no session_revocation check; a code issued before the revoke minted."""
    u = _oidc_user("fedrev")
    code, verifier = _fed_code(u)
    time.sleep(0.01)
    sessions.revoke_user_sessions(u["id"])
    out = _exchange(code, verifier)
    assert (out.state, out.error_code) == ("REFUSED", "invalid_code"), out


def test_rf035_back_channel_logout_ends_the_subjects_codes(env):
    u = _oidc_user("fedlogout")
    code, verifier = _fed_code(u, oidc_sid="sid-77")
    with get_store("service").write.task("signin") as tx:
        sessions_repo.revoke_by_subject(tx, ISS, "sub-fedlogout")
    out = _exchange(code, verifier)
    assert (out.state, out.error_code) == ("REFUSED", "invalid_code"), out
    u2 = _oidc_user("fedsid")
    code2, verifier2 = _fed_code(u2, oidc_sid="sid-88")
    with get_store("service").write.task("signin") as tx:
        sessions_repo.revoke_by_subject(tx, ISS, "", "sid-88")
    out2 = _exchange(code2, verifier2)
    assert (out2.state, out2.error_code) == ("REFUSED", "invalid_code"), out2


def test_rf035_an_unrevoked_code_still_exchanges(env):
    code, verifier = _fed_code(_oidc_user("fedok"))
    assert _exchange(code, verifier).state == "COMPLETE"


# ---------------------------------------------------------------- RF-037: marker lifetime


def test_rf037_a_marker_never_outlives_the_known_network_lifetime(env):
    """A-83: as sw_service_w, marker_set('known:usr_x|dev:00', 'infinity') stored until = infinity."""
    far = dt.datetime(9999, 12, 31, tzinfo=dt.timezone.utc)
    cap = dt.timedelta(seconds=users.KNOWN_NETWORK_TTL_S)
    with get_store("service").write.task("signin") as tx:
        lockout_repo.marker_set(tx, "known:usr_x|dev:00", far)
        lockout_repo.marker_set(tx, "known:usr_x|dev:00", far)          # the extend path too
        until = lockout_repo.marker_live(tx, "known:usr_x|dev:00")
    assert until is not None
    assert until <= dt.datetime.now(dt.timezone.utc) + cap + dt.timedelta(minutes=1)


# ---------------------------------------------------------------- RF-036: mint racing a role change


def test_rf036_a_mint_racing_a_deactivation_does_not_survive_it(env, pg_store):
    """B-105: session_mint read the account unlocked and the account-change trigger could not see the session a
    concurrent mint was adding. Here the deactivation is in flight (its trigger has run, not yet committed) when the
    mint starts: the mint read the account as still active and its session survived the deactivation. The trigger now
    holds the account's mint lock, so the mint waits and then finds no active account."""
    u = _oidc_user("racer")
    tok_hash = hashlib.sha256(b"race-token").digest()
    done = threading.Event()
    outcome: list[object] = []

    def mint():
        try:
            with pg_store["service"].write.task("signin") as tx:
                outcome.append(sessions_repo.mint_federated(
                    tx, token_hash=tok_hash, user_id=u["id"], kind="client", client_type="pc-sync",
                    auth_method="oidc", amr=("fed",), idp_acr="", auth_time=dt.datetime.now(dt.timezone.utc),
                    client_ip=None, user_agent="race"))
        except BaseException as exc:  # noqa: BLE001
            outcome.append(exc)
        finally:
            done.set()

    with pg_store["helper"].write.helper() as tx:
        tx.cur.execute("UPDATE identity.app_user SET active = false WHERE id = %s", (u["id"],))
        worker = threading.Thread(target=mint)
        worker.start()
        assert done.wait(1.0) is False        # the mint waits for the account change in flight
    worker.join(30)
    assert outcome and isinstance(outcome[0], Exception), outcome
    with pg_store["helper"].read.helper() as tx:
        assert sessions_repo.validate(tx, tok_hash) is None
        assert sessions_repo.list_sessions(tx, user_id=u["id"]) == []


def test_rf036_a_role_change_waits_for_a_mint_in_flight(env, pg_store):
    """The other order: a mint not yet committed when the role changes; its session ends with the change."""
    u = _oidc_user("racer2")
    tok_hash = hashlib.sha256(b"race-token-2").digest()
    done = threading.Event()
    errors: list[BaseException] = []

    def change_role():
        try:
            with pg_store["helper"].write.helper() as tx:
                tx.cur.execute("UPDATE identity.app_user SET role_id = 'viewer' WHERE id = %s", (u["id"],))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    with pg_store["service"].write.task("signin") as tx:
        sessions_repo.mint_federated(tx, token_hash=tok_hash, user_id=u["id"], kind="client", client_type="pc-sync",
                                     auth_method="oidc", amr=("fed",), idp_acr="",
                                     auth_time=dt.datetime.now(dt.timezone.utc), client_ip=None, user_agent="race")
        worker = threading.Thread(target=change_role)
        worker.start()
        done.wait(1.0)
    worker.join(30)
    assert not errors, errors
    with pg_store["helper"].read.helper() as tx:
        assert sessions_repo.list_sessions(tx, user_id=u["id"]) == []


# ---------------------------------------------------------------- RF-005: the web unit's address hop


@pytest.fixture
def sm(spoolman_url):
    from spoolwarden.spoolman import Spoolman
    s = Spoolman(spoolman_url)
    s.ensure_fields()
    return s


def test_rf005_the_hop_counts_only_on_the_approval_sign_in(env, sm, monkeypatch):
    """A's proof (test_web_unit_hop_forges_address_on_engine_routes): from the loopback with the web unit's token,
    `X-Forwarded-For` chose the address on factor/begin and on every login, so admin allow-list and per-address limits
    followed the forged value."""
    from starlette.testclient import TestClient

    users.create_user("boss", "administrator", password=ADMIN_PW)
    web = pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)
    _set_policy(network={"admin_allowlist": ["10.9.0.0/16"]})
    seen: list[tuple[str, str]] = []

    def spy(name):
        real = getattr(signin, name)

        def wrapped(*a, **k):
            ctx = next(x for x in (*a, *k.values()) if isinstance(x, ClientContext))
            seen.append((name, ctx.client_ip))
            return real(*a, **k)
        return wrapped

    for name in ("begin", "begin_identify"):
        monkeypatch.setattr(signin, name, spy(name))
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False, client=("127.0.0.1", 50000))
    hop = {api.WEB_UNIT_HOP: web, "x-forwarded-for": "10.9.1.1"}

    r = c.post("/api/auth/factor/begin", headers=hop,
               json={"provider": "password", "username": "boss", "password": ADMIN_PW})
    assert r.status_code == 401, r.text                                # loopback is outside the allow-list
    r = c.post("/api/auth/login", headers=hop, json={"username": "boss", "password": "wrong-pw-1", "client": "api"})
    assert r.status_code in (401, 429), r.text
    assert seen and {ip for _, ip in seen} == {"127.0.0.1"}, seen
    seen.clear()
    r = c.post("/api/auth/login", headers=hop, json={"username": "boss", "password": ADMIN_PW, "client": "mcp-approval"})
    assert r.status_code == 200, r.text                                # the approval sign-in keeps its relay
    assert seen and {ip for _, ip in seen} == {"10.9.1.1"}, seen


def test_rf005_twenty_five_forged_addresses_hit_the_one_address_limit(env, sm):
    from starlette.testclient import TestClient

    users.create_user("opx", "operator", password=OP_PW)
    web = pairing.redeem_code(pairing.issue("web (MCP)", role=pairing.WEB_ROLE).code)
    _set_policy(password={"ip_rate_max": 20})
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False, client=("127.0.0.1", 50000))
    codes = [c.post("/api/auth/login", headers={api.WEB_UNIT_HOP: web, "x-forwarded-for": f"10.9.{i}.1"},
                    json={"username": "opx", "password": f"wrong-{i}", "client": "api"}).status_code
             for i in range(25)]
    assert 429 in codes, codes


# ---------------------------------------------------------------- RF-007: the Hub page's address read


def _req(peer: str, **headers):
    return SimpleNamespace(client=SimpleNamespace(host=peer),
                           headers=Headers(raw=[(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]))


def test_rf007_module_off_never_reads_the_policy_for_an_address(tmp_path, monkeypatch):
    """B-89: with the module off and a leftover database.xml, every Hub-page request read the PostgreSQL policy."""
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    config.save({"placement": {"box_count": 2}, "modules": {}})
    calls: list[str] = []
    monkeypatch.setattr(policy, "load_policy", lambda *a, **k: calls.append("load_policy") or {})
    monkeypatch.setattr(policy, "network_policy", lambda *a, **k: calls.append("network_policy") or {}, raising=False)
    from spoolwarden.enterprise import store as ent_store
    monkeypatch.setattr(ent_store, "get", lambda *a, **k: calls.append("store") or None)
    assert setup_page.SetupPage._client_key(_req("192.168.1.9", x_forwarded_for="203.0.113.50")) == "192.168.1.9"
    assert calls == []


def test_rf007_a_read_failure_never_empties_the_proxy_list(tmp_path, monkeypatch):
    """B-89: any read failure made the trusted-proxy list empty, so the proxy's address became every client's."""
    monkeypatch.setenv("FK_ETC", str(tmp_path))
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    good = {"mtls_enabled": False, "admin_allowlist": [], "trusted_proxies": ["10.0.0.0/8"]}
    reads: list[int] = []

    def ok(*a, **k):
        reads.append(1)
        return good
    monkeypatch.setattr(policy, "network_policy", ok, raising=False)
    monkeypatch.setattr(policy, "load_policy",
                        lambda *a, **k: reads.append(1) or {"network": {"trusted_proxies": ["10.0.0.0/8"]}})
    req = _req("10.0.0.5", x_forwarded_for="203.0.113.50")
    assert setup_page.SetupPage._effective_client_ip(req) == "203.0.113.50"
    assert setup_page.SetupPage._effective_client_ip(req) == "203.0.113.50"
    assert len(reads) == 1                                     # one read per TTL, not one per request

    def down(*a, **k):
        raise StoreUnavailable("down")
    monkeypatch.setattr(policy, "network_policy", down, raising=False)
    monkeypatch.setattr(policy, "load_policy", down)
    setup_page._proxy_cache["until"] = 0.0
    assert setup_page.SetupPage._effective_client_ip(req) == "203.0.113.50"   # the last good list holds
    setup_page._proxy_cache.update({"until": 0.0, "nets": None, "last": None})
    assert setup_page.SetupPage._effective_client_ip(req) == ""                 # unknown: no address, never the proxy's
    assert setup_page.SetupPage._effective_client_ip(_req("192.168.1.9")) == "192.168.1.9"


# ---------------------------------------------------------------- RF-022: break-glass keeps the network controls


def _store_down(monkeypatch):
    from spoolwarden.enterprise import store as ent_store
    from spoolwarden.enterprise.store.repos import policy as policy_repo

    def down(*a, **k):
        raise StoreUnavailable("down")
    monkeypatch.setattr(ent_store, "get", lambda *a, **k: SimpleNamespace(read=None, write=None))
    monkeypatch.setattr(policy_repo, "public_policy", down)
    monkeypatch.setattr(policy, "load_policy", down)


def test_rf022_break_glass_with_the_store_down_still_requires_client_certificates(tmp_path, monkeypatch):
    """A-73's stated test: break-glass on, StoreUnavailable, mtls_ca.pem present: serve_options has ssl_cert_reqs."""
    import ssl

    from spoolwarden import __main__ as main_mod

    monkeypatch.setenv("FK_ETC", str(tmp_path))
    monkeypatch.setenv("FK_STATE", str(tmp_path / "state"))
    (tmp_path / "enterprise").mkdir()
    (tmp_path / "enterprise" / "mtls_ca.pem").write_text("-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----\n")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    break_glass.set_login_off(reason="test", actor="pytest")
    _store_down(monkeypatch)
    opts = main_mod.serve_options(config.load(), tmp_path)
    assert opts.get("ssl_cert_reqs") == ssl.CERT_REQUIRED
    assert policy.get_toggles()["multiuser_login"] is False                     # login is still overlaid off


def test_rf022_the_last_known_allow_list_and_proxies_hold_through_an_outage(env, monkeypatch):
    from spoolwarden.enterprise.store import network_lkg
    _set_policy(network={"admin_allowlist": ["10.9.0.0/16"], "trusted_proxies": ["10.0.0.0/8"]})
    assert network_lkg.read() == {"mtls_enabled": False, "admin_allowlist": ["10.9.0.0/16"],
                                  "trusted_proxies": ["10.0.0.0/8"]}
    break_glass.set_login_off(reason="test", actor="pytest")
    _store_down(monkeypatch)
    assert setup_page._load_admin_allowlist() == ["10.9.0.0/16"]
    setup_page._proxy_cache["until"] = 0.0
    assert setup_page.SetupPage._effective_client_ip(_req("10.0.0.5", x_forwarded_for="203.0.113.50")) == "203.0.113.50"


def test_rf022_network_open_is_root_s_audited_off_switch(env, monkeypatch):
    from spoolwarden.enterprise.store import network_lkg
    from spoolwarden.enterprise import db_cli
    from spoolwarden.enterprise.store.repos import events as event_repos

    _set_policy(network={"admin_allowlist": ["10.9.0.0/16"]})
    (config.paths().etc / "enterprise" / "mtls_ca.pem").write_text("x")
    args = SimpleNamespace(yes=True, network_open=True, break_glass_cmd=None)
    assert db_cli._cmd_break_glass_network_open(args, confirm=lambda *a, **k: None, err_line=print) == 0
    assert break_glass.network_open() is True and break_glass.is_active() is True
    assert network_lkg.fallback() == {"mtls_enabled": False, "admin_allowlist": [], "trusted_proxies": []}
    with get_store("helper").read.helper() as tx:
        evs = [e for e in event_repos.read(tx, limit=50) if e.kind == "enterprise.break_glass"]
    assert any(e.values.get("network") == "open" for e in evs), evs
    assert break_glass.clear(actor="pytest") is True
    assert break_glass.network_open() is False


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links need POSIX here")
def test_rf022_a_linked_lkg_file_is_neither_followed_nor_written_through(env, tmp_path):
    from spoolwarden.enterprise.store import network_lkg
    target = tmp_path / "elsewhere.xml"
    target.write_text("untouched")
    path = network_lkg.lkg_path()
    if path.exists():
        path.unlink()
    path.symlink_to(target)
    assert network_lkg.read() is None
    _set_policy(network={"admin_allowlist": ["10.9.0.0/16"]})      # the save stands; the link is refused
    assert target.read_text() == "untouched"
    assert path.is_symlink()


# ---------------------------------------------------------------- RF-008 / RF-038: step-up on every surface


def _principal(source: str, aal: int, amr=("pwd",)):
    from spoolwarden.enterprise.auth.types import Assurance
    return SimpleNamespace(type="user", source=source,
                           assurance=Assurance(amr=tuple(amr), aal=aal, phishing_resistant=False,
                                               auth_time=dt.datetime.now(dt.timezone.utc)))


REAUTH = ["reauthenticate_at_idp"]


def _sso_refused(got) -> bool:
    return got is not None and got["error"] == "step_up_required" and got["options"] == REAUTH


def test_rf038_directory_and_sso_accounts_meet_the_floors():
    # the floor is admin_min_aal on a write to an admin-class function; an everyday write (spools) has none (W-04)
    pol = policy._normalize_policy({"sessions": {"manager_min_aal": 2, "admin_min_aal": 2}})
    for src, amr in (("local", ("pwd",)), ("ldap", ("pwd",)), ("oidc", ("fed",)), ("saml", ("fed",))):
        assert signin.step_up_requirement("spools.inventory", 2, _principal(src, 1, amr), pol) is None, src
    ldap = signin.step_up_requirement("system.logs", 2, _principal("ldap", 1), pol)
    assert ldap is not None and ldap["error"] == "step_up_unavailable" and ldap["required_aal"] == 2
    assert ldap["options"] == []
    assert signin.step_up_requirement("system.logs", 2, _principal("oidc", 2, ("fed", "mfa")), pol) is None
    for src in ("oidc", "saml"):
        got = signin.step_up_requirement("system.logs", 2, _principal(src, 1, ("fed",)), pol)
        assert _sso_refused(got) and got["provider"] == src, got
        assert signin.step_up_body(got)["options"] == REAUTH and signin.step_up_body(got)["provider"] == src
    pol["step_up"]["directory_exempt"] = True
    assert signin.step_up_requirement("system.logs", 2, _principal("ldap", 1), pol) is None
    assert _sso_refused(signin.step_up_requirement("system.logs", 2, _principal("oidc", 1, ("fed",)), pol))
    local = signin.step_up_requirement("system.logs", 2, _principal("local", 1), pol)
    assert local is not None and local["error"] == "step_up_required"           # the off switch is LDAP only
    assert local["options"] != REAUTH


def test_rf038_the_identity_providers_multi_factor_gives_a_federated_session_aal_2(env):
    mfa_user, pw_user = _oidc_user("fedmfa"), _oidc_user("fedpw")
    t_mfa, _ = enterprise_seal.mint_test_session(mfa_user, kind="browser", auth_method="oidc", amr=("fed", "mfa"))
    t_pw, _ = enterprise_seal.mint_test_session(pw_user, kind="browser", auth_method="oidc", amr=("fed",))
    assert sessions.validate_session(t_mfa, touch=False)["aal"] == 2
    assert sessions.validate_session(t_pw, touch=False)["aal"] == 1
    code, verifier = _fed_code(mfa_user, amr=("fed", "mfa"))
    out = _exchange(code, verifier)
    assert out.state == "COMPLETE" and out.session["aal"] == 2, out


def test_rf038_an_acr_in_sso_mfa_contexts_gives_aal_2_in_the_database(env):
    """Item 16: policy.federated_aal reads policy.document.sso_mfa_contexts for the provider's acr."""
    _set_policy(sso={"mfa_contexts": ["urn:example:acr:strong"]})
    u = _oidc_user("acruser")
    for acr, want in (("urn:example:acr:strong", 2), ("urn:example:acr:weak", 1), ("", 1)):
        tok = secrets.token_urlsafe(16)
        with get_store("service").write.task("signin") as tx:
            sessions_repo.mint_federated(tx, token_hash=hashlib.sha256(tok.encode()).digest(), user_id=u["id"],
                                         kind="client", client_type="pc-sync", auth_method="oidc", amr=("fed",),
                                         idp_acr=acr, auth_time=dt.datetime.now(dt.timezone.utc), client_ip=None,
                                         user_agent="acr")
        assert sessions.validate_session(tok, touch=False)["aal"] == want, acr
    verifier = secrets.token_urlsafe(48)
    code = enterprise_seal.create_test_pkce_code(u, "pc-sync", enterprise_seal.s256_challenge(verifier),
                                                 "http://127.0.0.1:9999/cb", auth_method="oidc", amr=("fed",),
                                                 idp_acr="urn:example:acr:strong")
    out = _exchange(code, verifier)
    assert out.state == "COMPLETE" and out.session["aal"] == 2, out


def test_rf038_the_new_policy_columns_round_trip_through_save_and_restore(env, pg_cluster, pg_db, pg_role_conn,
                                                                          tmp_path):
    from spoolwarden.enterprise.store import restore
    from spoolwarden.enterprise.store.repos import policy as policy_repo

    _set_policy(sso={"mfa_contexts": ["urn:a", "urn:b"]}, step_up={"directory_exempt": True})
    with get_store("helper").read.helper() as tx:
        rec = policy_repo.current(tx)
    assert rec.sso_mfa_contexts == ("urn:a", "urn:b") and rec.step_up_directory_exempt is True
    assert policy.load_policy()["sso"]["mfa_contexts"] == ["urn:a", "urn:b"]

    ci = restore.make_conninfo(host=pg_cluster.connect_host, port=pg_cluster.port, dbname=pg_db, user="sw_owner")
    live_xml = tmp_path / "live.xml"
    assert restore._capture_live_state(ci, live_xml) == "same_host"
    live = restore._read_live_state(live_xml)
    doc = live["policy"]["document"]
    assert list(doc["sso_mfa_contexts"]) == ["urn:a", "urn:b"] and bool(doc["step_up_directory_exempt"]) is True
    conn = pg_role_conn("sw_owner")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT max(version) FROM policy.document")
            before = cur.fetchone()[0]
            restore._apply_never_wider(cur, live, allow_wider=False)
            cur.execute("SELECT version, sso_mfa_contexts, step_up_directory_exempt FROM policy.document "
                        "ORDER BY version DESC LIMIT 1")
            ver, ctxs, exempt = cur.fetchone()
        assert ver > before and list(ctxs) == ["urn:a", "urn:b"] and exempt is True      # the carried live row
    finally:
        conn.rollback()


def test_rf038_kit_api_refuses_a_password_only_directory_session_under_a_floor(env, sm):
    from starlette.testclient import TestClient

    _set_policy(sessions={"manager_min_aal": 2, "admin_min_aal": 2})
    ldap_user = users.create_user("lena", "operator", source="ldap", issuer="ldap:dir.example.test",
                                  subject="uid=lena,dc=example,dc=test")
    tok, _ = enterprise_seal.mint_test_session(ldap_user, kind="client", auth_method="ldap", amr=("pwd",))
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    oidc_user = _oidc_user("olga")
    tok2, _ = enterprise_seal.mint_test_session(oidc_user, kind="client", auth_method="oidc", amr=("fed", "mfa"))
    pw_user = _oidc_user("oscar")
    tok_pw, _ = enterprise_seal.mint_test_session(pw_user, kind="client", auth_method="oidc", amr=("fed", "pwd"))
    # an everyday write (spools) has no floor (W-04): none of the three is asked to step up
    for t in (tok, tok2, tok_pw):
        r = c.patch("/api/spools/1", headers={"Authorization": f"Bearer {t}"}, json={"remaining_weight": 500})
        assert r.status_code != 403 or r.json().get("error") not in ("step_up_required", "step_up_unavailable"), r.text
    # a write on an admin-class function (devices.paired) meets admin_min_aal through the Kit API's step-up check
    got = api._step_up_denied(_principal_of(tok), "POST", "/api/pair")
    assert got is not None and got["error"] == "step_up_unavailable", got
    assert api._step_up_denied(_principal_of(tok2), "POST", "/api/pair") is None
    got = api._step_up_denied(_principal_of(tok_pw), "POST", "/api/pair")
    assert _sso_refused(got) and got["provider"] == "oidc", got
    _set_policy(step_up={"directory_exempt": True})
    assert api._step_up_denied(_principal_of(tok), "POST", "/api/pair") is None          # LDAP exempt
    assert _sso_refused(api._step_up_denied(_principal_of(tok_pw), "POST", "/api/pair"))  # SSO never exempt


class _IntakeRead:
    def __init__(self, rows):
        self.rows = rows

    def public_policy(self):
        from spoolwarden.enterprise.store.types import PublicPolicyRow
        return PublicPolicyRow(version=1, toggles_on=frozenset({"multiuser_login", "rbac"}), admins_local_only=False,
                               active_admin_exists=True)

    def user(self, token_hash, *, consistency="fresh"):
        import contextlib

        @contextlib.contextmanager
        def cm():
            yield SimpleNamespace(cur=None), self.rows.get(token_hash)
        return cm()


def _intake_row(source: str, aal: int):
    from spoolwarden.enterprise.store.types import UserRow
    now = dt.datetime.now(dt.timezone.utc)
    return UserRow(session_id="ses_0123456789abcdef", user_id="usr_0123456789abcdef", username="ivy",
                   source=source, role_id="operator", role_admin_class=False, kind="browser",  # type: ignore[arg-type]
                   client_type="browser", auth_method="local" if source == "local" else source,  # type: ignore[arg-type]
                   amr=(("fed", "mfa") if aal >= 2 else ("fed",)) if source in ("saml", "oidc")
                   else (("pwd",) if aal == 1 else ("pwd", "otp")), aal=aal, phishing_resistant=False, auth_time=now,
                   expires_at=now + dt.timedelta(hours=1), abs_expires_at=now + dt.timedelta(hours=8),
                   has_second_factor=aal >= 2, sealed=False, restrictions=(), policy_version=1)


@pytest.mark.parametrize("override", [False, True], ids=["manager_floor", "function_step_up"])
@pytest.mark.parametrize("source,aal,expect", [("local", 1, "step_up_required"), ("ldap", 1, "step_up_unavailable"),
                                               ("local", 2, None), ("oidc", 1, "step_up_required"),
                                               ("oidc", 2, None), ("saml", 2, None)])
def test_rf008_the_phone_web_app_applies_step_up(tmp_path, monkeypatch, source, aal, expect, override):
    """B-82's stated test, under W-04: with manager_min_aal=2 alone a write on the phone web app (an everyday
    function) has no floor; a policy step-up on that function (aal 2) gets the step-up answers."""
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from spoolwarden import storage
    from spoolwarden.enterprise import store as ent_store
    from spoolwarden.enterprise.sessions import SESSION_COOKIE
    from spoolwarden.web.intake import IntakeApp

    for name in ("etc", "state", "opt", "web"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(f"FK_{name.upper()}", str(tmp_path / name))
    cfg = {"modules": {"server": True, "spoolman": True, "web": True, "enterprise": True},
           "web": {"public_url": "https://mcp.example.test/filament", "lan": ["192.168.1.0/24"]},
           "spoolman_url": "http://127.0.0.1:9"}
    config.save(cfg)
    tok = "sess-" + secrets.token_hex(8)
    read = _IntakeRead({hashlib.sha256(tok.encode()).digest(): _intake_row(source, aal)})
    monkeypatch.setattr(ent_store, "get", lambda proc="service": SimpleNamespace(read=read, write=None))
    monkeypatch.setattr(break_glass, "is_active", lambda: False)
    floor = policy._normalize_policy({"sessions": {"manager_min_aal": 2}})
    floor["manager_min_aal"] = 2
    if override:
        from spoolwarden.enterprise import rbac
        for path in ("/intake/api/add", "/api/intake/add", "/api/add"):     # whichever form the app matches
            perm = rbac.route_permission("POST", path)
            if perm is not None:
                floor["step_up"][f"{perm[0]}:RW"] = {"aal": 2}
    else:
        expect = None
    monkeypatch.setattr(policy, "load_policy", lambda *a, **k: floor)
    tools = SimpleNamespace(cfg=lambda: cfg, sm=SimpleNamespace(get=lambda p: {"id": 1}, find=lambda *a, **k: []),
                            storage_list=lambda: storage.Storage([]), find_spools=lambda *a, **k: {"spools": []})
    intake = IntakeApp(tools, public_url="https://mcp.example.test/filament", lan_cidrs=["192.168.1.0/24"],  # type: ignore[arg-type]
                       kit_api=SimpleNamespace(get=lambda *a, **k: {}), push=False)
    client = TestClient(Starlette(routes=intake.routes()), base_url="https://mcp.example.test",
                        client=("192.168.1.20", 50000), raise_server_exceptions=False)
    r = client.post("/intake/api/add", json={"items": []}, headers={"Origin": "https://mcp.example.test"},
                    cookies={SESSION_COOKIE: tok})
    if expect is None:
        assert r.status_code != 403 or r.json().get("error") not in ("step_up_required", "step_up_unavailable"), r.text
    else:
        assert r.status_code == 403 and r.json()["error"] == expect, r.text
        if source in ("saml", "oidc"):
            assert r.json()["options"] == REAUTH and r.json()["provider"] == source, r.text


def _principal_of(token: str):
    from spoolwarden.enterprise.auth.types import Principal
    with get_store("service").read.user(hashlib.sha256(token.encode("utf-8")).digest()) as (_tx, row):
        assert row is not None
        return Principal.from_session(row, {})


def test_rf038_hub_page_passes_an_sso_mfa_session_and_refuses_the_others(env):
    """The Hub page's guard asks `SetupPage._step_up_check` with the session's principal (real minted sessions).
    An everyday write (spools) has no floor; a write on an admin-class function (system.logs) meets admin_min_aal."""
    _set_policy(sessions={"manager_min_aal": 2, "admin_min_aal": 2})
    check = setup_page.SetupPage._step_up_check
    mfa_tok, _ = enterprise_seal.mint_test_session(_oidc_user("hubmfa"), kind="browser", auth_method="oidc",
                                                   amr=("fed", "mfa"))
    pw_tok, _ = enterprise_seal.mint_test_session(_oidc_user("hubpw"), kind="browser", auth_method="oidc",
                                                  amr=("fed", "pwd"))
    ldap_u = users.create_user("hubldap", "operator", source="ldap", issuer="ldap:dir.example.test",
                               subject="uid=hubldap,dc=example,dc=test")
    ldap_tok, _ = enterprise_seal.mint_test_session(ldap_u, kind="browser", auth_method="ldap", amr=("pwd",))
    for t in (mfa_tok, pw_tok, ldap_tok):
        assert check("PATCH", "/api/spools/1", _principal_of(t)) is None
    assert check("POST", "/setup/api/job/log", _principal_of(mfa_tok)) is None
    assert _sso_refused(check("POST", "/setup/api/job/log", _principal_of(pw_tok)))
    got = check("POST", "/setup/api/job/log", _principal_of(ldap_tok))
    assert got is not None and got["error"] == "step_up_unavailable", got


def test_rf038_client_login_hand_off_carries_the_providers_mfa(env, sm):
    """Android / PC sync: the hand-off code from an SSO browser session gives a client session with the same
    assurance. An everyday write (spools) has no floor, so both write; under admin_min_aal 2 the MFA one meets an
    admin-class function's floor and the password-only one is asked to sign in again at the provider."""
    from starlette.testclient import TestClient

    _set_policy(sessions={"manager_min_aal": 2, "admin_min_aal": 2})
    c = TestClient(create_app(sm=sm), raise_server_exceptions=False)
    results = {}
    for name, amr in (("clmfa", ("fed", "mfa")), ("clpw", ("fed", "pwd"))):
        code, verifier = _fed_code(_oidc_user(name), amr=amr)
        out = _exchange(code, verifier)
        assert out.state == "COMPLETE", out
        r = c.patch("/api/spools/1", headers={"Authorization": f"Bearer {out.session_token}"},
                    json={"remaining_weight": 500})
        body = r.json() if r.status_code == 403 else {}
        assert body.get("error") not in ("step_up_required", "step_up_unavailable"), (name, r.text)
        admin = api._step_up_denied(_principal_of(out.session_token), "POST", "/api/pair")
        results[name] = (out.session["aal"], (admin or {}).get("error", ""), (admin or {}).get("options"))
    assert results["clmfa"] == (2, "", None), results
    assert results["clpw"] == (1, "step_up_required", REAUTH), results


def test_rf038_freshness_is_met_only_by_signing_in_again_at_the_provider(env):
    pol = policy.load_policy()
    pol["admin_step_up_max_age_s"] = 300
    from spoolwarden.enterprise.auth.types import Assurance
    old = SimpleNamespace(type="user", source="oidc", assurance=Assurance(
        amr=("fed", "mfa"), aal=2, phishing_resistant=False,
        auth_time=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)))
    fresh = SimpleNamespace(type="user", source="oidc", assurance=Assurance(
        amr=("fed", "mfa"), aal=2, phishing_resistant=False, auth_time=dt.datetime.now(dt.timezone.utc)))
    stale = signin.step_up_requirement("enterprise.users", 2, old, pol)
    assert _sso_refused(stale) and stale["max_age_s"] == 300
    assert signin.step_up_requirement("enterprise.users", 2, fresh, pol) is None


def test_rf038_the_database_floors_exempt_ldap_sessions_only(env):
    """ctx.has (and the manager / administrator tiers) exempt an LDAP aal-1 session from the floors only while
    step_up.directory_exempt is on; an SSO aal-1 session stays refused. The write floor of ctx.has is the
    administrator floor, on an administrator-class function."""
    from spoolwarden.enterprise import rbac

    _set_policy(sessions={"admin_min_aal": 2})
    rbac.create_role("dblogs", "Logs", {}, {"system.logs": rbac.RW})
    ldap_u = users.create_user("dbldap", "dblogs", source="ldap", issuer="ldap:dir.example.test",
                               subject="uid=dbldap,dc=example,dc=test")
    ldap_tok, _ = enterprise_seal.mint_test_session(ldap_u, kind="client", auth_method="ldap", amr=("pwd",))
    sso_u = users.create_user("dbsso", "dblogs", source="oidc", issuer=ISS, subject="sub-dbsso")
    sso_tok, _ = enterprise_seal.mint_test_session(sso_u, kind="client", auth_method="oidc", amr=("fed",))

    def has_write(tok: str) -> bool:
        with get_store("service").read.user(hashlib.sha256(tok.encode("utf-8")).digest()) as (tx, row):
            assert row is not None and int(row.aal) == 1
            tx.cur.execute("SELECT ctx.has('system.logs', 2::smallint)")
            return bool(tx.cur.fetchone()[0])

    assert has_write(ldap_tok) is False and has_write(sso_tok) is False
    _set_policy(step_up={"directory_exempt": True})
    assert has_write(ldap_tok) is True
    assert has_write(sso_tok) is False
