"""Provider conformance suite (Invariant 4).

Parametrized over every registered `AuthenticatorProvider` (`registry.all_providers()`), verifying identical
security controls: protocol & metadata shape, policy/source applicability, rate limiting & lockout/refund,
pending sign-in TTL & single use, audit event schema, session attributes, and revocation.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import enterprise_seal
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fido2 import cbor
from fido2.cose import ES256

from spoolwarden import config, event_kinds, pairing, helper as setup_helper
from spoolwarden.enterprise import ldap_auth, mfa, oidc_auth, policy, saml_auth, sessions, users
from spoolwarden.enterprise.auth import helper_client, registry, signin
from spoolwarden.enterprise.auth.types import (
    AccountRef,
    AuthenticatorProvider,
    ClientContext,
    EventSpec,
    Kind,
    UiDescriptor,
)
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import credentials as cred_repos
from spoolwarden.enterprise.store.repos import events as event_repos
from spoolwarden.enterprise.store.repos import lockout as lockout_repos
from spoolwarden.enterprise.store.repos import signin as signin_repos

VALID_INPUT_KINDS = {"password", "code", "redirect", "webauthn", "custom"}
VALID_SURFACES = {"hub", "api", "web_intake", "web_relay", "client_browser"}
VALID_AUTH_METHODS = {"local", "ldap", "saml", "oidc"}


def _all_registered_providers() -> tuple[AuthenticatorProvider, ...]:
    registry.ensure_builtins_loaded()
    provs = registry.all_providers()
    assert provs, "no providers registered"
    return provs


def _provider_ids() -> list[str]:
    return [p.id for p in _all_registered_providers()]


@pytest.fixture
def env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    monkeypatch.setenv("FK_NO_SYSTEMD", "1")
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    sessions.clear_rate_limits()
    helper_client.set_transport(setup_helper.handle)
    pol = policy.load_policy()
    pol["toggles"].update({
        "multiuser_login": True,
        "rbac": True,
        "local_accounts": True,
        "mfa_enabled": True,
        "ldap_sso": True,
        "saml_sso": True,
        "oidc_sso": True,
    })
    pol["password"]["lock_max"] = 3
    pol["password"]["lock_window_s"] = 300
    pol["password"]["ip_rate_max"] = 50
    pol["ldap"].update({
        "url": "ldaps://dir.example.test:636",
        "base_dn": "dc=example,dc=test",
        "jit_provision": True,
        "default_role": "operator",
    })
    pol["saml"].update({
        "sp_base_url": "https://workshop-hub:8710",
        "idp_entity_id": "https://idp.example.test/meta",
        "idp_sso_url": "https://idp.example.test/sso",
        "idp_cert_pem": "-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----",
        "jit_provision": True,
        "default_role": "operator",
    })
    pol["oidc"].update({
        "enabled": True,
        "issuer_url": "https://oidc.example.test",
        "client_id": "spoolwarden",
        "redirect_uri": "https://workshop-hub:8710/auth/oidc/callback",
        "jit_provision": True,
        "default_role": "operator",
    })
    pol["webauthn"].update({
        "rp_id": "localhost",
        "rp_name": "Spoolwarden Test",
        "allowed_origins": ["http://localhost:8710"],
        "user_verification": "preferred",
        "allow_synced": True,
        "allow_passwordless": True,
    })
    policy.save_policy(pol)
    yield tmp_path
    helper_client.set_transport(None)
    sessions.clear_rate_limits()


def _client_ctx(surface: str = "hub", ip: str = "198.51.100.10") -> ClientContext:
    return ClientContext(
        kind="browser",
        surface=surface,  # type: ignore[arg-type]
        client_type="hub",
        client_ip=ip,
        user_agent="conformance-test",
        network="198.51.100.0/24",
    )


def _sample_account(source: str = "local", cred_types: frozenset[str] = frozenset({"password"})) -> AccountRef:
    return AccountRef(
        id="usr_0000000000000001",
        username="sample",
        display_name="Sample",
        email="sample@example.test",
        source=source,  # type: ignore[arg-type]
        issuer=None if source == "local" else "https://idp.example.test",
        subject=None if source == "local" else "sub-sample",
        role_id="operator",
        active=True,
        must_change_password=False,
        admin_class=False,
        credential_types=cred_types,
    )


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _enrol_test_passkey(user_id: str, rp_id: str = "localhost") -> tuple[bytes, ec.EllipticCurvePrivateKey, bytes]:
    """Enrol an ES256 passkey directly in the helper store for conformance testing."""
    priv = ec.generate_private_key(ec.SECP256R1())
    cose_bytes = cbor.encode(dict(ES256.from_cryptography_key(priv.public_key())))
    cred_id = secrets.token_bytes(32)
    with get_store("helper").write.helper() as tx:
        handle = cred_repos.ensure_webauthn_handle(tx, user_id)
        cred_repos.create_webauthn_credential(
            tx,
            user_id,
            name="Conf Passkey",
            cred_id=cred_id,
            public_key=cose_bytes,
            sign_count=0,
            rp_id=rp_id,
            aaguid=b"\x00" * 16,
            transports=("internal",),
            uv=True,
            backup_eligible=False,
            backup_state=False,
        )
    return cred_id, priv, handle


def _make_webauthn_assertion(
    challenge_id: str,
    challenge_b64: str,
    cred_id: bytes,
    priv_key: ec.EllipticCurvePrivateKey,
    user_handle: bytes,
    *,
    succeed: bool = True,
    rp_id: str = "localhost",
    origin: str = "http://localhost:8710",
    sign_count: int = 1,
) -> dict[str, Any]:
    """Build a real ES256 WebAuthn assertion proof dict (or tampered signature when succeed=False)."""
    client_data = json.dumps({
        "type": "webauthn.get",
        "challenge": challenge_b64,
        "origin": origin,
        "crossOrigin": False,
    }).encode("utf-8")
    auth_data = hashlib.sha256(rp_id.encode("utf-8")).digest() + struct.pack("!BI", 0x05, sign_count)
    sig = priv_key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
    if not succeed:
        sig = bytes([sig[0] ^ 0xFF]) + sig[1:]
    return {
        "challenge_id": challenge_id,
        "credential": {
            "id": _b64u(cred_id),
            "rawId": _b64u(cred_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": _b64u(client_data),
                "authenticatorData": _b64u(auth_data),
                "signature": _b64u(sig),
                "userHandle": _b64u(user_handle),
            },
        },
    }


def _mock_provider_proofs(
    provider_id: str,
    monkeypatch,
    *,
    succeed: bool = True,
    username: str = "conf_user",
    password: str = "Conf-Pass-Strong-91!",
    totp_secret: str = "",
    recovery_code: str = "",
    in_response_to: str = "",
    webauthn_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a proof dict for `provider_id` and install transport fakes for external IdP providers."""
    if provider_id == "password":
        return {"username": username, "password": password if succeed else "wrong-password-999!"}
    if provider_id == "totp":
        # the next time step: enrolment confirmed the current one, and a used step is refused as a replay
        good = mfa.totp_code(totp_secret, time.time() + 30) if totp_secret else "123456"
        bad = "000000" if good != "000000" else "999999"
        return {"code": good if succeed else bad}
    if provider_id == "recovery":
        return {"code": recovery_code if succeed else "0000-0000"}
    if provider_id == "ldap":
        def fake_ldap(uname, pw, cfg, bind_pw="", ca_pem="", before_bind=None):
            dn = f"uid={uname},ou=users,dc=example,dc=test"
            if before_bind is not None:
                before_bind(dn)
            if not succeed:
                raise ldap_auth.LdapError("Invalid username or password")
            return {
                "issuer": "ldap:dir.example.test",
                "subject": dn,
                "external_id": f"ldap:dir.example.test|{dn}",
                "username": uname,
                "display_name": "LDAP User",
                "email": f"{uname}@example.test",
                "groups": ["operators"],
            }
        monkeypatch.setattr(ldap_auth, "authenticate_ldap", fake_ldap)
        return {"username": f"ldap_{username}", "password": "ldap-secret-pw" if succeed else "wrong"}
    if provider_id == "saml":
        def fake_saml(saml_response, cfg, **kw):
            if not succeed:
                raise saml_auth.SamlError("Invalid SAML assertion")
            return {
                "issuer": cfg.get("idp_entity_id", "https://idp.example.test/meta"),
                "subject": f"saml-sub-{username}",
                "external_id": f"{cfg.get('idp_entity_id', 'https://idp.example.test/meta')}|saml-sub-{username}",
                "name_id": f"saml-sub-{username}",
                "username": f"saml_{username}",
                "display_name": "SAML User",
                "email": f"saml_{username}@example.test",
                "groups": ["operators"],
                "session_index": "idx_conf_1",
                "in_response_to": in_response_to,
                "amr": ["pwd"],
                "acr": "urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport",
                "auth_time": datetime.now(timezone.utc),
            }
        monkeypatch.setattr(saml_auth, "process_acs_response", fake_saml)
        if in_response_to:
            # the ACS answer to a challenge: the IdP echoes the request id, which the server works out for itself
            # from the pending sign-in (no client-sent nonce)
            return {"saml_response": "ZHVtbXk="}
        return {"SAMLResponse": "ZHVtbXk=", "RelayState": ""}
    if provider_id == "oidc":
        def fake_oidc(code, state, cfg, **kw):
            if not succeed:
                raise oidc_auth.OidcError("Invalid OIDC code")
            return {
                "issuer": cfg.get("issuer_url", "https://oidc.example.test"),
                "subject": f"oidc-sub-{username}",
                "external_id": f"{cfg.get('issuer_url', 'https://oidc.example.test')}|oidc-sub-{username}",
                "username": f"oidc_{username}",
                "display_name": "OIDC User",
                "email": f"oidc_{username}@example.test",
                "groups": ["operators"],
                "sid": "sid_conf_1",
                "amr": ["pwd"],
                "acr": "1",
                "auth_time": datetime.now(timezone.utc),
            }
        monkeypatch.setattr(oidc_auth, "exchange_and_verify", fake_oidc, raising=False)
        monkeypatch.setattr(oidc_auth, "handle_callback", fake_oidc, raising=False)
        return {"code": "oidc-auth-code", "state": "oidc-state-1"}
    if provider_id == "webauthn":
        assert webauthn_state is not None, "webauthn_state required for webauthn proof"
        return _make_webauthn_assertion(
            webauthn_state["challenge_id"],
            webauthn_state["challenge_b64"],
            webauthn_state["cred_id"],
            webauthn_state["priv_key"],
            webauthn_state["user_handle"],
            succeed=succeed,
            sign_count=int(webauthn_state.get("sign_count", 1)),
        )
    raise AssertionError(f"unhandled registered provider in conformance harness: {provider_id}")


# ---------------------------------------------------------------------------
# 1. Protocol, metadata, and EventSpec / audit.kind conformance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider_id", _provider_ids())
def test_provider_protocol_and_metadata_conformance(provider_id):
    registry.ensure_builtins_loaded()
    p = registry.get(provider_id)
    assert isinstance(p, AuthenticatorProvider)
    assert p.id == provider_id
    assert isinstance(p.kind, Kind)
    assert p.roles and p.roles <= {"first", "second"}
    assert p.verifier in ("helper", "kit")
    assert isinstance(p.phishing_resistant, bool)
    assert isinstance(p.events, EventSpec)
    assert isinstance(p.ui, UiDescriptor)
    assert p.ui.label_key and p.ui.prompt_key
    assert p.ui.input_kind in VALID_INPUT_KINDS
    assert p.ui.surfaces and p.ui.surfaces <= VALID_SURFACES

    # Local credentialed factors MUST verify in the root helper (Invariant 8)
    if p.credential_type is not None:
        assert p.verifier == "helper", f"{p.id} holds a local credential and must verify in the helper"


@pytest.mark.parametrize("provider_id", _provider_ids())
def test_provider_audit_event_schema_and_pg_kind_conformance(env, pg_role_conn, provider_id):
    registry.ensure_builtins_loaded()
    p = registry.get(provider_id)
    declared = (p.events.login_kind, p.events.fail_kind, p.events.enrol_kind, p.events.revoke_kind)
    for kind in declared:
        assert kind in event_kinds.KINDS, f"{p.id}: {kind} missing from event_kinds.KINDS"
        assert event_kinds.is_security(kind) is True, f"{p.id}: {kind} must be a security event"

    # M0 parity preservation check
    if provider_id in ("totp", "recovery"):
        assert p.events.fail_kind == "auth.mfa_failed"
        assert p.events.enrol_kind == "auth.mfa_enrolled"
    elif provider_id in ("password", "webauthn", "ldap", "saml", "oidc"):
        assert p.events.login_kind == "auth.login"
        assert p.events.fail_kind == "auth.login_failed"

    with pg_role_conn("sw_owner") as conn:
        rows = {
            name: sec
            for name, sec in conn.execute("SELECT name, security FROM audit.kind").fetchall()
        }
    for kind in declared:
        assert rows.get(kind) is True, f"{p.id}: {kind} missing or non-security in audit.kind"


# ---------------------------------------------------------------------------
# 2. Policy & account-source applicability (no local 2FA for non-local accounts)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider_id", _provider_ids())
def test_provider_applicability_respects_policy_and_r10(env, provider_id):
    registry.ensure_builtins_loaded()
    p = registry.get(provider_id)
    pol = policy.load_policy()
    ctx = _client_ctx()

    # Non-local accounts must NEVER be offered local second factors
    if "second" in p.roles and p.credential_type is not None:
        for ext_src in ("ldap", "saml", "oidc", "scim"):
            assert p.applicable(_sample_account(ext_src, frozenset()), pol, ctx) is False
        # A local account without that credential may have it (so it can enrol its first one), but the engine never
        # offers or verifies it at sign-in (CONTRACT.md, sign-in engine lines: applicable() = active local account,
        # continue_step and step_up_verify refuse a second factor whose credential the account does not hold)
        from spoolwarden.enterprise.auth.signin import factor_dispatch as signin_fd
        without = _sample_account("local", frozenset({"password"}))
        assert p.applicable(without, pol, ctx) is True
        assert signin_fd._holds_credential(p, without) is False
        # Local account holding that credential is applicable and verifiable
        holding = _sample_account("local", frozenset({"password", p.credential_type}))
        assert p.applicable(holding, pol, ctx) is True
        assert signin_fd._holds_credential(p, holding) is True

    # Disabling every auth toggle must make first-factor providers inapplicable
    disabled_pol = policy.load_policy()
    disabled_pol["toggles"].update({
        "local_accounts": False,
        "ldap_sso": False,
        "saml_sso": False,
        "oidc_sso": False,
    })
    if "first" in p.roles:
        assert p.applicable(None, disabled_pol, ctx) is False


# ---------------------------------------------------------------------------
# 3. Pending sign-in TTL and single-use conformance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider_id", _provider_ids())
def test_provider_pending_ttl_and_single_use(env, provider_id):
    registry.ensure_builtins_loaded()
    st = get_store("service")
    assert st.write is not None

    ref = f"pending_{provider_id}_{secrets.token_urlsafe(12)}"
    ref_hash = hashlib.sha256(ref.encode("utf-8")).digest()

    with st.write.task("signin") as tx:
        signin_repos.pending_put(
            tx,
            ref_hash=ref_hash,
            user_id=None,
            client_kind="browser",
            client_type="hub",
            client_ip="198.51.100.10",
            network="198.51.100.0/24",
            pkce_challenge="",
            redirect_uri="",
            first_method="local" if provider_id in ("password", "totp", "recovery", "webauthn") else provider_id,
            amr=(),
            phishing_resistant=False,
            satisfied=(),
            ttl_s=60,
        )

    # Single-use take succeeds once and refuses replay
    with st.write.task("signin") as tx:
        first = signin_repos.pending_take(tx, ref_hash)
        second = signin_repos.pending_take(tx, ref_hash)
    assert first is not None
    assert second is None

    # Expired TTL row cannot be read or taken
    expired_hash = hashlib.sha256(f"expired_{provider_id}_{secrets.token_urlsafe(8)}".encode("utf-8")).digest()
    with st.write.task("signin") as tx:
        signin_repos.pending_put(
            tx,
            ref_hash=expired_hash,
            user_id=None,
            client_kind="browser",
            client_type="hub",
            client_ip="198.51.100.10",
            network="198.51.100.0/24",
            pkce_challenge="",
            redirect_uri="",
            first_method=None,
            amr=(),
            phishing_resistant=False,
            satisfied=(),
            ttl_s=1,
        )
    # the service reaches auth.signin_pending only through its api functions (storage design 4.2), so the row ages
    # past its one-second TTL rather than being rewritten
    time.sleep(1.5)
    with st.write.task("signin") as tx:
        assert signin_repos.pending_get(tx, expired_hash) is None
        assert signin_repos.pending_take(tx, expired_hash) is None


# ---------------------------------------------------------------------------
# 4. Lockout / reserve-refund conformance per provider
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider_id", _provider_ids())
def test_provider_lockout_reserve_and_refund_conformance(env, provider_id):
    """The store's counter itself: three reservations fill a window of three, a refund with its key frees it."""
    st = get_store("service")
    assert st.write is not None
    key = f"conformance:{provider_id}:acct"

    reservations = []
    for _ in range(3):
        with st.write.task("signin") as tx:
            res = lockout_repos.attempt_reserve(tx, key, window_s=300, max_attempts=3)
        assert res.reservation is not None
        reservations.append(res.reservation)

    # 4th attempt is locked out
    with st.write.task("signin") as tx:
        locked = lockout_repos.attempt_reserve(tx, key, window_s=300, max_attempts=3)
    assert locked.reservation is None and locked.recent >= 3

    # Refund + clear unlocks cleanly
    with st.write.task("signin") as tx:
        lockout_repos.attempt_refund(tx, reservations[0], clear_key=True)
    with st.write.task("signin") as tx:
        after = lockout_repos.attempt_reserve(tx, key, window_s=300, max_attempts=3)
    assert after.reservation is not None


@pytest.mark.parametrize("provider_id", _provider_ids())
def test_provider_lockout_through_the_engine(env, monkeypatch, provider_id):
    """Each provider's failures go through the sign-in engine's one counter (policy lock_max = 3):
    - a provider whose proof names an account (password, LDAP, and the second factors on a password account): three
      refused proofs lock that account, so the right proof is refused next, through the same provider;
    - a federated assertion that fails names no account, so its failures lock none: the right assertion still
      completes after three refused ones.
    A success refunds what the failures before it counted. The repository-level test above checks the counter alone;
    this one goes through `signin.begin` / `continue_step`, as every sign-in surface does."""
    registry.ensure_builtins_loaded()
    p = registry.get(provider_id)
    ctx = _client_ctx(ip="198.51.100.77")
    pw = "Conf-Pass-Strong-91!"

    if "second" in p.roles and "first" not in p.roles:
        user = users.create_user(f"lk_{provider_id}", "operator", password=pw)
        account = (user["id"], user["username"])
        totp_secret, codes = enterprise_seal.enrol_totp(user["id"])

        def attempt(succeed: bool):
            step1 = signin.begin("password", {"username": user["username"], "password": pw}, ctx)
            if step1.state != "NEED":
                return step1
            proof = _mock_provider_proofs(provider_id, monkeypatch, succeed=succeed, totp_secret=totp_secret,
                                          recovery_code=codes.pop() if succeed else "")
            return signin.continue_step(step1.pending_ref, provider_id, proof, ctx)
        names_an_account = True
    else:
        wa_cred: tuple[bytes, ec.EllipticCurvePrivateKey, bytes] | None = None
        if provider_id == "password":
            pol = policy.load_policy()
            pol["toggles"]["mfa_enabled"] = False
            policy.save_policy(pol)
            account = (users.create_user("lk_password", "operator", password=pw)["id"], "lk_password")
            uname = "lk_password"
        elif provider_id == "webauthn":
            uname = "lk_webauthn"
            wa_uid = users.create_user(uname, "operator", password=pw)["id"]
            wa_cred = _enrol_test_passkey(wa_uid)
            account = (wa_uid, uname)
        else:
            uname = f"lk_{provider_id}"

        wa_counter = [0]

        def attempt(succeed: bool):
            if provider_id not in ("saml", "webauthn"):
                proof = _mock_provider_proofs(provider_id, monkeypatch, succeed=succeed, username=uname, password=pw)
                return signin.begin(provider_id, proof, ctx)
            ch = signin.begin(provider_id, {}, ctx)
            assert ch.state == "CHALLENGE" and ch.pending_ref and ch.challenge is not None, ch
            wa_state = None
            if provider_id == "webauthn":
                assert wa_cred is not None
                if succeed:
                    wa_counter[0] += 1
                wa_state = {
                    "challenge_id": ch.challenge.data["challenge_id"],
                    "challenge_b64": ch.challenge.data["publicKey"]["challenge"],
                    "cred_id": wa_cred[0],
                    "priv_key": wa_cred[1],
                    "user_handle": wa_cred[2],
                    "sign_count": wa_counter[0],
                }
            proof = _mock_provider_proofs(
                provider_id,
                monkeypatch,
                succeed=succeed,
                username=uname,
                in_response_to=str(ch.challenge.data.get("request_id", "")),
                webauthn_state=wa_state,
            )
            return signin.continue_step(ch.pending_ref, provider_id, proof, ctx)
        names_an_account = provider_id in ("password", "ldap")
        if provider_id == "ldap":
            assert attempt(True).state == "COMPLETE"        # the directory account exists before it is guessed at

    if provider_id == "ldap":
        keys = [users.lockout_key_for_name(f"ldap_{uname}"),
                users.lockout_key_for_dn(f"uid=ldap_{uname},ou=users,dc=example,dc=test")]
    elif names_an_account:
        keys = [users.lockout_key_for_account(account[0]), users.lockout_key_for_name(account[1])]
    else:
        keys = []

    def counted() -> int:
        with get_store("service").write.task("signin") as tx:
            return max((lockout_repos.attempt_count(tx, k, 300) for k in keys), default=0)

    # two failures count on the account; a success refunds them
    for _ in range(2):
        assert attempt(False).state == "REFUSED"
    assert counted() == (2 if names_an_account else 0), (provider_id, counted())
    assert attempt(True).state == "COMPLETE", provider_id
    assert counted() == 0, (provider_id, counted())

    # three failures in a row: an account they name is locked, even to the right proof
    for _ in range(3):
        assert attempt(False).state == "REFUSED"
    if not names_an_account:
        assert counted() == 0 and attempt(True).state == "COMPLETE", provider_id
        return
    assert counted() >= 3, (provider_id, counted())
    if provider_id != "totp":           # the right TOTP code was spent above; a second use is refused as a replay
        after = attempt(True)
        assert after.state == "REFUSED" and after.http_status in (401, 429), (provider_id, after)


# ---------------------------------------------------------------------------
# 5. End-to-end sign-in, session attributes, audit event emission, and revocation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider_id", _provider_ids())
def test_provider_signin_session_attributes_audit_and_revocation(env, monkeypatch, provider_id):
    registry.ensure_builtins_loaded()
    p = registry.get(provider_id)
    ctx = _client_ctx(ip="198.51.100.42")

    local_pw = "Conf-Pass-Strong-91!"
    local_user = users.create_user(f"u_{provider_id}", "operator", password=local_pw)
    totp_secret, rec_codes = enterprise_seal.enrol_totp(local_user["id"])

    if "second" in p.roles and "first" not in p.roles:
        # Start with password first factor, then test this second-factor provider via continue_step
        step1 = signin.begin("password", {"username": local_user["username"], "password": local_pw}, ctx)
        assert step1.state == "NEED" and step1.pending_ref

        # Wrong second-factor proof must be refused and emit fail_kind
        bad_proof = _mock_provider_proofs(
            provider_id, monkeypatch, succeed=False, totp_secret=totp_secret, recovery_code=rec_codes[-1]
        )
        failed = signin.continue_step(step1.pending_ref, provider_id, bad_proof, ctx)
        assert failed.state == "REFUSED" and failed.http_status in (401, 429)

        # Valid second-factor proof completes sign-in at AAL 2
        good_proof = _mock_provider_proofs(
            provider_id, monkeypatch, succeed=True, totp_secret=totp_secret, recovery_code=rec_codes.pop()
        )
        done = signin.continue_step(step1.pending_ref, provider_id, good_proof, ctx)
        assert done.state == "COMPLETE", done
        assert done.session_token and done.session is not None
        assert done.session["auth_method"] == "local"
        assert done.session["aal"] >= 2
        assert len(done.session["amr"]) >= 2

        # Replay of consumed pending_ref must be refused
        replay = signin.continue_step(step1.pending_ref, provider_id, good_proof, ctx)
        assert replay.state == "REFUSED"
    else:
        # First-factor provider
        wa_cred2: tuple[bytes, ec.EllipticCurvePrivateKey, bytes] | None = None
        if provider_id == "password":
            # Use a fresh local user without 2FA so password alone completes at AAL 1; mfa_enabled demands a second
            # factor of every local account (auth.second_factor_required, storage design 5.2), so it is off here
            plain_user = users.create_user("u_pw_only", "operator", password=local_pw)
            uname = plain_user["username"]
            pol = policy.load_policy()
            pol["toggles"]["mfa_enabled"] = False
            policy.save_policy(pol)
        elif provider_id == "webauthn":
            uname = local_user["username"]
            wa_cred2 = _enrol_test_passkey(local_user["id"])
        else:
            uname = f"u_{provider_id}"

        def _first_factor(succeed: bool):
            if provider_id not in ("saml", "webauthn"):
                proof = _mock_provider_proofs(
                    provider_id, monkeypatch, succeed=succeed, username=uname, password=local_pw
                )
                return signin.begin(provider_id, proof, ctx)
            # SAML and WebAuthn are challenge-first: begin hands out the challenge and its pending reference,
            # and the response continues that pending sign-in.
            ch = signin.begin(provider_id, {}, ctx)
            assert ch.state == "CHALLENGE" and ch.pending_ref and ch.challenge is not None, ch
            wa_state = None
            if provider_id == "webauthn":
                assert wa_cred2 is not None
                wa_state = {
                    "challenge_id": ch.challenge.data["challenge_id"],
                    "challenge_b64": ch.challenge.data["publicKey"]["challenge"],
                    "cred_id": wa_cred2[0],
                    "priv_key": wa_cred2[1],
                    "user_handle": wa_cred2[2],
                }
            proof = _mock_provider_proofs(
                provider_id,
                monkeypatch,
                succeed=succeed,
                username=uname,
                in_response_to=str(ch.challenge.data.get("request_id", "")),
                webauthn_state=wa_state,
            )
            return signin.continue_step(ch.pending_ref, provider_id, proof, ctx)

        failed = _first_factor(False)
        assert failed.state == "REFUSED" and failed.http_status in (401, 403, 429)

        done = _first_factor(True)
        assert done.state == "COMPLETE", done
        assert done.session_token and done.session is not None
        assert done.session["auth_method"] in VALID_AUTH_METHODS
        assert done.session["auth_method"] != "pkce"
        assert 1 <= len(done.session["amr"]) <= 8
        if p.kind == Kind.FEDERATED:
            assert done.session["aal"] == 1
            assert done.session["phishing_resistant"] is False
        else:
            assert done.session["aal"] >= 1

    # Verify live session via ctx.begin_user / sessions.validate_session and bounded UTC auth_time
    live = sessions.validate_session(done.session_token, touch=False)
    assert live is not None
    now_ts = datetime.now(timezone.utc).timestamp()
    assert abs(now_ts - float(live["auth_time"])) <= 600

    # Verify audit trail recorded both failure and success kinds
    st = get_store("helper")
    with st.read.helper() as tx:
        evs = event_repos.read(tx, limit=200)
    kinds_seen = {ev.kind for ev in evs}
    assert p.events.fail_kind in kinds_seen, f"{p.id}: expected {p.events.fail_kind} in {kinds_seen}"
    assert p.events.login_kind in kinds_seen, f"{p.id}: expected {p.events.login_kind} in {kinds_seen}"

    # Revocation immediately invalidates the session
    assert sessions.revoke_session(live["id"]) is True
    assert sessions.validate_session(done.session_token, touch=False) is None

    # For credentialed second-factor providers, revoking the credential removes it from active list
    if p.credential_type is not None and "second" in p.roles:
        with st.read.helper() as tx:
            before = cred_repos.list_meta(tx, local_user["id"], cred_type=p.credential_type, state="active")
        assert before
        with st.write.helper() as tx:
            assert cred_repos.revoke_credential(tx, local_user["id"], before[0].id) is True
        with st.read.helper() as tx:
            after = cred_repos.list_meta(tx, local_user["id"], cred_type=p.credential_type, state="active")
        assert all(m.id != before[0].id for m in after)
