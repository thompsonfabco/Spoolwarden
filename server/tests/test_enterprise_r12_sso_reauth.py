"""Federated assurance and reauthentication at the identity provider (W-03, W-08, W-13 engine half), run against
the real engine and PostgreSQL store.

- A SAML AuthnContextClassRef is never read as methods: the session's amr is ("fed",), the class ref its idp_acr,
  and only a class ref listed in policy `sso.mfa_contexts` makes the session aal 2.
- A federated session that must meet a floor or a freshness requirement signs in again at the provider: OIDC sends
  prompt=login and max_age=0 (acr_values when aal 2 is needed), SAML sends ForceAuthn (and RequestedAuthnContext).
  The answer must have signed in after the request; one that still falls short is 403 `step_up_unavailable`.
- A sign-in that reports no sign-in time counts as a day old, never as the token's issue time.
- After a factor revoke the engine ends no session itself (the helper's revoke does, in its own transaction).

The OIDC `["otp"]` case (one factor class, aal 1) needs the database's new `policy.federated_aal`: it runs after
the SQL change is merged.
"""
from __future__ import annotations

import base64
import datetime as dt
import secrets
import time
import urllib.parse
import zlib
from urllib.parse import parse_qs, urlsplit

import enterprise_seal
import pytest

from spoolwarden import config, event_sink, pairing, setup_code, helper as setup_helper
from spoolwarden.enterprise import oidc_auth, policy, saml_auth, secrets_store, sessions, users
from spoolwarden.enterprise.auth import helper_client, signin
from spoolwarden.enterprise.auth.types import Assurance, ClientContext, Principal
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import credentials as cred_repo
from spoolwarden.enterprise.store.repos import sessions as sessions_repo

ISS = "https://oidc.example.test"
CLIENT_ID = "spoolwarden"
SP_BASE = "https://workshop-hub:8710"
IDP_ENTITY = "https://idp.example.test/meta"
CODE = "24681357"
ADMIN_PW = "Tq7-zebra-lantern-91"
OP_PW = "Mv2-copper-meadow-38"

MFA_CONTEXTS = [
    "https://refeds.org/profile/mfa",
    "http://schemas.microsoft.com/claims/multipleauthn",
    "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorContract",
    "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorUnregistered",
]
AC = "urn:oasis:names:tc:SAML:2.0:ac:classes:"
DAY_S = 24 * 3600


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
    return cert_pem, key_pem


_IDP: dict[str, str] = {}


def _idp() -> dict[str, str]:
    if not _IDP:
        _IDP["cert"], _IDP["key_pem"] = _idp_pair()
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
    pol["toggles"].update({"multiuser_login": True, "rbac": True, "local_accounts": True, "saml_sso": True,
                           "oidc_sso": True, "admins_local_only": False})
    pol["password"]["ip_rate_max"] = 200
    pol["saml"].update({"sp_base_url": SP_BASE, "idp_entity_id": IDP_ENTITY, "idp_sso_url": "https://idp.example.test/sso",
                        "idp_cert_pem": _idp()["cert"], "jit_provision": True, "default_role": "operator"})
    pol["oidc"].update({"enabled": True, "issuer_url": ISS, "client_id": CLIENT_ID,
                        "redirect_uri": f"{SP_BASE}/auth/oidc/callback", "jit_provision": True,
                        "default_role": "operator"})
    pol["sso"]["mfa_contexts"] = list(MFA_CONTEXTS)
    policy.save_policy(pol)
    yield tmp_path
    helper_client.set_transport(None)
    sessions.clear_rate_limits()
    event_sink.set_sink(None)


def _ctx(ip: str = "198.51.100.7") -> ClientContext:
    return ClientContext(kind="browser", surface="hub", client_type="hub", client_ip=ip, user_agent="r12-sso-test")


def _user_sessions(user_id: str) -> list:
    with get_store("helper").read.helper() as tx:
        return list(sessions_repo.list_sessions(tx, user_id=user_id))


def _ago(ts: float) -> float:
    return time.time() - float(ts)


# ---------------------------------------------------------------- OIDC: a fake provider


class _Idp:
    """The provider's token endpoint and keys: an RS256 ID token carrying the nonce of the flow it answers and the
    claims the test names (a claim given as None is left out)."""

    def __init__(self, monkeypatch, sub: str = "sub-reauth"):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        self.jwt = jwt
        self.sub = sub
        self.priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        nums = self.priv.public_key().public_numbers()
        b64 = lambda n: base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()
        self.jwks = {"keys": [{"kty": "RSA", "use": "sig", "kid": "k1", "alg": "RS256", "n": b64(nums.n),
                               "e": b64(nums.e)}]}
        self.nonce = ""
        self.claims: dict = {}
        disc = {"issuer": ISS, "authorization_endpoint": f"{ISS}/auth", "token_endpoint": f"{ISS}/token",
                "jwks_uri": f"{ISS}/jwks"}
        monkeypatch.setattr(oidc_auth, "discover", lambda *a, **k: dict(disc))
        monkeypatch.setattr(oidc_auth, "_fetch_json", self._fetch)

    def _fetch(self, url, **kw):
        if url.endswith("/jwks"):
            return self.jwks
        if url.endswith("/token"):
            now = int(time.time())
            claims = {"iss": ISS, "aud": CLIENT_ID, "sub": self.sub, "iat": now, "exp": now + 300,
                      "nonce": self.nonce, "preferred_username": self.sub}
            claims.update(self.claims)
            claims = {k: v for k, v in claims.items() if v is not None}
            return {"id_token": self.jwt.encode(claims, self.priv, algorithm="RS256", headers={"kid": "k1"})}
        raise AssertionError(f"unexpected fetch {url}")

    def start(self, **kw):
        out = signin.begin("oidc", {}, _ctx(), **kw)
        assert out.state == "CHALLENGE", out
        q = parse_qs(urlsplit(out.challenge.data["redirect_url"]).query)
        self.nonce = q["nonce"][0]
        return out, q

    def answer(self, out, **claims):
        self.claims = dict(claims)
        return signin.continue_step(out.pending_ref, "oidc", {"code": "c-" + secrets.token_hex(4),
                                                              "state": out.challenge.data["state"]}, _ctx())

    def sign_in(self, *, reauth_aal: int = 0, **claims):
        out, _ = self.start(**({"reauth_aal": reauth_aal} if reauth_aal else {}))
        return self.answer(out, **claims)


# ---------------------------------------------------------------- SAML: signed responses


def _saml_response(req_id: str, *, name_id: str, acr: str = "", authn_instant: dt.datetime | None = None,
                   statement: bool = True) -> str:
    from lxml import etree
    from signxml import XMLSigner

    now = dt.datetime.now(dt.timezone.utc)
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
    acs = f"{SP_BASE}/auth/saml/acs"
    ctx_part = (f"<saml:AuthnContext><saml:AuthnContextClassRef>{acr}</saml:AuthnContextClassRef></saml:AuthnContext>"
                if acr else "")
    stmt = (f'<saml:AuthnStatement AuthnInstant="{iso(authn_instant or now)}" SessionIndex="sidx-1">{ctx_part}'
            f"</saml:AuthnStatement>" if statement else "")
    xml = (
        f'<samlp:Response xmlns:samlp="{saml_auth.SAMLP_NS}" xmlns:saml="{saml_auth.SAML_NS}" '
        f'ID="r_{secrets.token_hex(6)}" Version="2.0" IssueInstant="{iso(now)}" InResponseTo="{req_id}" '
        f'Destination="{acs}"><saml:Issuer>{IDP_ENTITY}</saml:Issuer>'
        f'<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
        f'<saml:Assertion ID="a_{secrets.token_hex(8)}" Version="2.0" IssueInstant="{iso(now)}">'
        f'<saml:Issuer>{IDP_ENTITY}</saml:Issuer><saml:Subject><saml:NameID>{name_id}</saml:NameID>'
        f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData Recipient="{acs}" NotOnOrAfter="{iso(now + dt.timedelta(minutes=5))}" '
        f'InResponseTo="{req_id}"/></saml:SubjectConfirmation></saml:Subject>'
        f'<saml:Conditions NotBefore="{iso(now - dt.timedelta(minutes=1))}" '
        f'NotOnOrAfter="{iso(now + dt.timedelta(minutes=5))}"><saml:AudienceRestriction>'
        f'<saml:Audience>{SP_BASE}/auth/saml/metadata.xml</saml:Audience></saml:AudienceRestriction></saml:Conditions>'
        f"{stmt}</saml:Assertion></samlp:Response>"
    ).encode("utf-8")
    signed = XMLSigner(c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#").sign(
        etree.fromstring(xml), key=_idp()["key_pem"], cert=_idp()["cert"])
    return base64.b64encode(etree.tostring(signed)).decode("ascii")


def _saml_start(**kw):
    out = signin.begin("saml", {}, _ctx(), **kw)
    assert out.state == "CHALLENGE", out
    return out


def _saml_sign_in(name_id: str, *, reauth_aal: int = 0, **resp_kw):
    out = _saml_start(**({"reauth_aal": reauth_aal} if reauth_aal else {}))
    resp = _saml_response(out.challenge.data["request_id"], name_id=name_id, **resp_kw)
    return signin.continue_step(out.pending_ref, "saml", {"saml_response": resp}, _ctx())


def _authn_request_xml(out) -> str:
    q = parse_qs(urlsplit(out.challenge.data["redirect_url"]).query)
    raw = base64.b64decode(urllib.parse.unquote(q["SAMLRequest"][0]))
    return zlib.decompress(raw, -zlib.MAX_WBITS).decode("utf-8")


# ---------------------------------------------------------------- W-03: SAML class refs and the assurance rule


@pytest.mark.parametrize("ref", ["SoftwarePKI", "TimeSyncToken", "Smartcard", "SmartcardPKI",
                                 "PasswordProtectedTransport"])
def test_w03_a_saml_class_ref_is_the_sessions_acr_never_its_methods(env, ref):
    """Before: the class ref was mapped to methods (SoftwarePKI -> swk, TimeSyncToken -> otp, Smartcard -> sc), and
    any of those made the session aal 2. Now the amr is ("fed",), the class ref is idp_acr, and aal stays 1 while
    `sso.mfa_contexts` does not list it."""
    acr = AC + ref
    info_ref = f"saml-{ref.lower()}"
    out = _saml_sign_in(info_ref, acr=acr)
    assert out.state == "COMPLETE", out
    assert out.session["amr"] == ["fed"], out.session
    assert out.session["aal"] == 1, out.session
    rows = _user_sessions(out.session["user_id"])
    assert [r.idp_acr for r in rows] == [acr]


def test_w03_process_acs_response_reports_no_methods_for_a_class_ref(env):
    out = _saml_start()
    resp = _saml_response(out.challenge.data["request_id"], name_id="saml-direct", acr=AC + "TimeSyncToken")
    info = saml_auth.process_acs_response(resp, policy.load_policy()["saml"])
    assert info["idp_amr"] == () and info["idp_acr"] == AC + "TimeSyncToken"
    assert not hasattr(saml_auth, "_SAML_ACR_TO_AMR") and not hasattr(saml_auth, "_map_authn_context_to_amr")


def test_w03_a_saml_class_ref_listed_in_mfa_contexts_gives_aal_2(env):
    out = _saml_sign_in("saml-refeds", acr="https://refeds.org/profile/mfa")
    assert out.state == "COMPLETE", out
    assert out.session["amr"] == ["fed"] and out.session["aal"] == 2, out.session


@pytest.mark.parametrize("amr, acr, want", [
    (["pwd", "otp"], None, 2),           # two factor classes: knowledge and possession
    (["mfa"], None, 2),
    (["pwd"], None, 1),
    (["pwd", "kba"], None, 1),           # two methods, one class
    (["pwd"], "http://schemas.microsoft.com/claims/multipleauthn", 2),     # an acr listed in sso.mfa_contexts
    (["pwd"], "urn:example:acr:unlisted", 1),
])
def test_w03_oidc_assurance_follows_the_multi_factor_rule(env, monkeypatch, amr, acr, want):
    idp = _Idp(monkeypatch, sub=f"sub-{secrets.token_hex(3)}")
    out = idp.sign_in(amr=amr, acr=acr, auth_time=int(time.time()))
    assert out.state == "COMPLETE", out
    assert out.session["aal"] == want, (amr, acr, out.session)


def test_w03_oidc_otp_alone_is_one_factor_class_aal_1(env, monkeypatch):
    """Runs after the SQL change is merged: the old policy.federated_aal gave any of otp, hwk, swk, sc aal 2."""
    idp = _Idp(monkeypatch, sub="sub-otp-only")
    for amr in (["otp"], ["hwk"], ["swk"], ["sc"], ["otp", "hwk"]):
        out = idp.sign_in(amr=amr, auth_time=int(time.time()))
        assert out.state == "COMPLETE", out
        assert out.session["aal"] == 1, (amr, out.session)


# ---------------------------------------------------------------- W-08: OIDC reauthentication


def test_w08_a_reauthentication_url_forces_a_new_sign_in_at_the_provider(env, monkeypatch):
    idp = _Idp(monkeypatch)
    _, q2 = idp.start(reauth_aal=2)
    assert q2["prompt"] == ["login"] and q2["max_age"] == ["0"], q2
    assert q2["acr_values"] == [" ".join(MFA_CONTEXTS)], q2
    _, q1 = idp.start(reauth_aal=1)
    assert q1["prompt"] == ["login"] and q1["max_age"] == ["0"] and "acr_values" not in q1, q1
    _, q0 = idp.start()
    assert "prompt" not in q0 and "max_age" not in q0 and "acr_values" not in q0, q0


def test_w08_a_reauthentication_url_replaces_the_endpoints_own_prompt(env):
    cfg = {"client_id": CLIENT_ID, "authorization_endpoint": f"{ISS}/auth?prompt=select_account&max_age=600"}
    redirect = f"{SP_BASE}/auth/oidc/callback"
    reauth = oidc_auth.Reauth(required_aal=2, requested_at=time.time(), mfa_contexts=tuple(MFA_CONTEXTS[:1]))
    with oidc_auth.reauth_scope(reauth):
        url, _ = oidc_auth.build_auth_url(cfg, redirect, client="198.51.100.7")
    q = parse_qs(urlsplit(url).query)
    assert q["prompt"] == ["login"] and q["max_age"] == ["0"] and q["acr_values"] == [MFA_CONTEXTS[0]], q
    url0, _ = oidc_auth.build_auth_url(cfg, redirect, client="198.51.100.7")
    q0 = parse_qs(urlsplit(url0).query)
    assert q0["prompt"] == ["select_account"] and q0["max_age"] == ["600"] and "acr_values" not in q0, q0


def test_w08_an_id_token_without_auth_time_after_max_age_is_refused(env, monkeypatch):
    idp = _Idp(monkeypatch, sub="sub-maxage")
    out = idp.sign_in(reauth_aal=1, amr=["mfa"])
    assert (out.state, out.error_code) == ("REFUSED", "invalid_token"), out
    out = idp.sign_in(reauth_aal=1, amr=["mfa"], auth_time=int(time.time()) - 3600)
    assert (out.state, out.error_code) == ("REFUSED", "invalid_token"), out
    out = idp.sign_in(reauth_aal=1, amr=["mfa"], auth_time=int(time.time()))
    assert out.state == "COMPLETE", out
    assert _ago(out.session["auth_time"]) < 60


def test_w08_a_sign_in_without_auth_time_counts_as_a_day_old(env, monkeypatch):
    """Before: auth_time fell back to the token's iat, so a provider that names no sign-in time looked fresh."""
    idp = _Idp(monkeypatch, sub="sub-no-auth-time")
    out = idp.sign_in(amr=["mfa"])
    assert out.state == "COMPLETE", out
    assert _ago(out.session["auth_time"]) >= DAY_S - 120, out.session


def test_w08_a_second_short_answer_is_403_step_up_unavailable(env, monkeypatch):
    idp = _Idp(monkeypatch, sub="sub-short")
    first = idp.sign_in(amr=["pwd"], auth_time=int(time.time()))
    assert first.state == "COMPLETE" and first.session["aal"] == 1, first
    uid = first.session["user_id"]
    out = idp.sign_in(reauth_aal=2, amr=["pwd"], auth_time=int(time.time()))
    assert (out.state, out.error_code, out.http_status) == ("REFUSED", "step_up_unavailable", 403), out
    assert out.session_token in (None, "")
    assert [r.id for r in _user_sessions(uid)] == [first.session["id"]]      # the short session is gone
    good = idp.sign_in(reauth_aal=2, amr=["pwd", "otp"], auth_time=int(time.time()))
    assert good.state == "COMPLETE" and good.session["aal"] == 2, good


def test_w08_a_freshness_reauthentication_needs_no_second_factor(env, monkeypatch):
    idp = _Idp(monkeypatch, sub="sub-fresh")
    out = idp.sign_in(reauth_aal=1, amr=["pwd"], auth_time=int(time.time()))
    assert out.state == "COMPLETE" and out.session["aal"] == 1, out


# ---------------------------------------------------------------- W-08: SAML reauthentication


def test_w08_the_authn_request_of_a_reauthentication_carries_force_authn(env):
    xml2 = _authn_request_xml(_saml_start(reauth_aal=2))
    assert 'ForceAuthn="true"' in xml2, xml2
    assert '<samlp:RequestedAuthnContext Comparison="minimum">' in xml2, xml2
    for c in MFA_CONTEXTS:
        assert f"<saml:AuthnContextClassRef>{c}</saml:AuthnContextClassRef>" in xml2, xml2
    xml1 = _authn_request_xml(_saml_start(reauth_aal=1))
    assert 'ForceAuthn="true"' in xml1 and "RequestedAuthnContext" not in xml1, xml1
    xml0 = _authn_request_xml(_saml_start())
    assert "ForceAuthn" not in xml0 and "RequestedAuthnContext" not in xml0, xml0


def test_w08_a_saml_answer_signed_in_before_the_reauthentication_is_refused(env):
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
    out = _saml_sign_in("saml-reauth", reauth_aal=1, authn_instant=old)
    assert (out.state, out.error_code) == ("REFUSED", "invalid_assertion"), out
    out = _saml_sign_in("saml-reauth", reauth_aal=1, statement=False)
    assert (out.state, out.error_code) == ("REFUSED", "invalid_assertion"), out
    out = _saml_sign_in("saml-reauth", reauth_aal=1)
    assert out.state == "COMPLETE" and _ago(out.session["auth_time"]) < 60, out


def test_w08_a_saml_assertion_without_authn_instant_counts_as_a_day_old(env):
    out = _saml_sign_in("saml-no-instant", statement=False)
    assert out.state == "COMPLETE", out
    assert _ago(out.session["auth_time"]) >= DAY_S - 120, out.session


def test_w08_a_short_saml_reauthentication_is_403_step_up_unavailable(env):
    out = _saml_sign_in("saml-short", reauth_aal=2, acr=AC + "PasswordProtectedTransport")
    assert (out.state, out.error_code, out.http_status) == ("REFUSED", "step_up_unavailable", 403), out
    good = _saml_sign_in("saml-short", reauth_aal=2, acr=MFA_CONTEXTS[2])
    assert good.state == "COMPLETE" and good.session["aal"] == 2, good
    assert [r.id for r in _user_sessions(good.session["user_id"])] == [good.session["id"]]


# ---------------------------------------------------------------- W-13: the engine ends no session after a revoke


def test_w13_the_engine_ends_no_session_after_a_factor_revoke(env):
    """Before: revoke_credential ended the target's sessions itself afterwards, under task `maintenance`. With the
    helper's revoke answered by a stub that ends nothing, the target's session must still be there."""
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    target = users.create_user("tina", "operator", password=OP_PW)
    enterprise_seal.enrol_totp(target["id"])
    target_tok, _ = enterprise_seal.mint_test_session(users.get_user(target["id"]), kind="browser", aal=2,
                                                      amr=("pwd", "otp"))
    boss_tok, _ = enterprise_seal.mint_test_session(users.get_user(boss["id"]), kind="browser", aal=2,
                                                    amr=("pwd", "otp"))
    with get_store("helper").read.helper() as tx:
        cred_id = next(c.id for c in cred_repo.list_meta(tx, target["id"], state="active") if c.type == "totp")
    revokes: list[dict] = []

    def transport(req: dict) -> dict:
        if req.get("op") == "enterprise_factor_revoke":
            revokes.append(req)
            return {"ok": True, "revoked": True}
        return setup_helper.handle(req)

    helper_client.set_transport(transport)
    admin = Principal(type="user", id=boss["id"], username="boss", role_id="administrator", admin_class=False,
                      assurance=Assurance(amr=("pwd", "otp"), aal=2, phishing_resistant=False,
                                          auth_time=dt.datetime.now(dt.timezone.utc)),
                      session_id="s-boss", permissions={"enterprise.users": 2})
    signin.revoke_credential(admin, target["id"], cred_id, {"enterprise_session": boss_tok}, _ctx())
    assert len(revokes) == 1 and revokes[0]["credential_id"] == cred_id
    assert sessions.validate_session(target_tok, touch=False) is not None
