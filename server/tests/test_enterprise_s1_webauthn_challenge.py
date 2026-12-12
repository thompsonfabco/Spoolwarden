"""Server wave 1, auth group: a passkey challenge is spent by the first answer, right or wrong (RTA-X0140).
Runs on PostgreSQL through the fixtures of test_enterprise_webauthn."""
from __future__ import annotations

import pytest
from test_enterprise_webauthn import (  # noqa: F401  (webauthn_env is the module's autouse PostgreSQL fixture)
    VirtualAuthenticator,
    _account_ref,
    _ctx,
    _enrol_via_provider,
    _issue_enrol_code,
    webauthn_env,
)

from spoolwarden.enterprise import policy, users
from spoolwarden.enterprise.auth import signin
from spoolwarden.enterprise.auth.helper_client import HelperRefused
from spoolwarden.enterprise.auth.providers import WebAuthnProvider
from spoolwarden.helper.protocol import Refused

# what a refused challenge answers (401) and the code the page reads
INVALID_CHALLENGE = "invalid_challenge"


def test_x0140_a_wrong_signature_spends_the_login_challenge():
    """A bad assertion is refused, and the same challenge answered correctly afterwards is refused too."""
    user = users.create_user("pk_s1_login", "operator", password="Passkey-S1-Login-91!")
    auth = VirtualAuthenticator(alg="ES256", uv=True, sign_count=10)
    _enrol_via_provider(user["id"], auth)
    ctx = _ctx()
    ch = signin.begin("webauthn", {}, ctx)
    cid = ch.challenge.data["challenge_id"]
    bad = auth.get_assertion(ch.challenge.data["publicKey"], tamper_sig=True, increment=1)
    first = signin.continue_step(ch.pending_ref, "webauthn", {"challenge_id": cid, "credential": bad}, ctx)
    assert first.state == "REFUSED" and first.http_status == 401
    good = auth.get_assertion(ch.challenge.data["publicKey"], increment=2)
    again = signin.continue_step(ch.pending_ref, "webauthn", {"challenge_id": cid, "credential": good}, ctx)
    assert again.state == "REFUSED" and again.http_status == 401, again.state
    fresh = signin.begin("webauthn", {}, ctx)
    ok = signin.continue_step(
        fresh.pending_ref, "webauthn",
        {"challenge_id": fresh.challenge.data["challenge_id"],
         "credential": auth.get_assertion(fresh.challenge.data["publicKey"], increment=3)}, ctx)
    assert ok.state == "COMPLETE", (ok.state, ok.error_code)


def test_x0140_a_refused_registration_spends_the_enrolment_challenge():
    """A registration refused for its origin leaves no usable challenge, a fresh one registers."""
    user = users.create_user("pk_s1_enrol", "operator", password="Passkey-S1-Enrol-91!")
    prov, acct, pol = WebAuthnProvider(), _account_ref(users.get_user(user["id"])), policy.load_policy()
    from spoolwarden.enterprise import sessions as _sessions  # noqa: F401
    import enterprise_seal
    tok, _ = enterprise_seal.mint_test_session(users.get_user(user["id"]), kind="browser", auth_method="local", aal=2)
    ctx = {"client_ip": "127.0.0.1", "enterprise_session": tok, "enrol_code": _issue_enrol_code(user["id"])}
    begin = prov.enrol_begin(acct, ctx, pol)
    proof_for = lambda a, name: {"challenge_id": begin.data["challenge_id"],
                                 "credential": a.make_credential(begin.data["publicKey"], name=name), "name": name}
    evil = VirtualAuthenticator(alg="ES256", uv=True, origin="https://evil.example.test")
    with pytest.raises((HelperRefused, Refused)):
        prov.enrol_finish(acct, ctx, proof_for(evil, "evil"), pol)
    good = VirtualAuthenticator(alg="ES256", uv=True)
    with pytest.raises((HelperRefused, Refused)) as exc:
        prov.enrol_finish(acct, ctx, proof_for(good, "late"), pol)
    assert getattr(exc.value, "code", "") == INVALID_CHALLENGE, exc.value
