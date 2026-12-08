"""Comprehensive unit, integration, and security tests for Enterprise Passkeys (WebAuthn)."""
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
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from fido2 import cbor
from fido2.cose import ES256, EdDSA
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import config, pairing, helper as setup_helper, setup_page
from spoolwarden.cli import main as cli_main
from spoolwarden.enterprise import mfa, policy, sessions, users
from spoolwarden.enterprise.auth import helper_client, registry, signin
from spoolwarden.enterprise.auth.helper_client import HelperRefused
from spoolwarden.enterprise.auth.providers import WebAuthnProvider
from spoolwarden.enterprise.auth.restrictions import RESTRICTION_ENROL_PHR
from spoolwarden.enterprise.auth.types import AccountRef, ClientContext
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import credentials as cred_repos
from spoolwarden.enterprise.store.repos import events as events_repo
from spoolwarden.setup_page.auth_gate import _principal_from_session_dict


# Default RP ID used across WebAuthn tests.
DEFAULT_RP_ID = "localhost"
# Default allowed origin used across WebAuthn tests.
DEFAULT_ORIGIN = "https://localhost:8710"
# Cached sealed AAL-2 browser session tokens keyed by admin username (validated per call).
_SEALED_ADMIN_TOKENS: dict[str, str] = {}


def _b64u(raw: bytes) -> str:
    """Encode bytes as unpadded base64url ASCII."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_dec(text: str) -> bytes:
    """Decode unpadded or padded base64url ASCII."""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class VirtualAuthenticator:
    """Real cryptographic FIDO2/WebAuthn virtual authenticator (ES256 & EdDSA, zero mocked crypto)."""

    def __init__(
        self,
        *,
        alg: str = "ES256",
        sign_count: int = 0,
        up: bool = True,
        uv: bool = True,
        be: bool = False,
        bs: bool = False,
        origin: str = DEFAULT_ORIGIN,
        rp_id: str | None = None,
        cross_origin: bool = False,
        user_handle: bytes | None = None,
        cred_id: bytes | None = None,
        aaguid: bytes = b"\x00" * 16,
    ) -> None:
        self.alg = alg  # COSE algorithm name ('ES256' or 'EdDSA')
        self.sign_count = sign_count  # monotonic signature counter
        self.up = up  # User Present flag
        self.uv = uv  # User Verified flag
        self.be = be  # Backup Eligible flag
        self.bs = bs  # Backup State flag
        self.origin = origin  # clientDataJSON.origin
        self.rp_id_override = rp_id  # optional RP ID override for wrong-rpIdHash tests
        self.cross_origin = cross_origin  # clientDataJSON.crossOrigin
        self.user_handle = user_handle  # stored discoverable userHandle bytes
        self.cred_id = cred_id or secrets.token_bytes(32)  # raw credential ID
        self.aaguid = aaguid  # 16-byte authenticator AAGUID
        if alg == "ES256":
            self.priv_key: Any = ec.generate_private_key(ec.SECP256R1())
            self.cose_key = dict(ES256.from_cryptography_key(self.priv_key.public_key()))
        elif alg == "EdDSA":
            self.priv_key = ed25519.Ed25519PrivateKey.generate()
            self.cose_key = dict(EdDSA.from_cryptography_key(self.priv_key.public_key()))
        else:
            raise ValueError(f"unsupported alg: {alg}")

    def _flags(self, *, attested: bool = False) -> int:
        flags = 0
        if self.up:
            flags |= 0x01
        if self.uv:
            flags |= 0x04
        if self.be:
            flags |= 0x08
        if self.bs:
            flags |= 0x10
        if attested:
            flags |= 0x40
        return flags

    def make_credential(
        self,
        public_key: dict[str, Any],
        *,
        name: str = "Test Passkey",
        transports: tuple[str, ...] = ("internal",),
    ) -> dict[str, Any]:
        """Execute a real WebAuthn navigator.credentials.create() ceremony."""
        rp_id = self.rp_id_override or str(public_key["rp"]["id"])
        user_id_raw = public_key.get("user", {}).get("id")
        if self.user_handle is None and isinstance(user_id_raw, str):
            self.user_handle = _b64u_dec(user_id_raw)
        client_data = json.dumps({
            "type": "webauthn.create",
            "challenge": str(public_key["challenge"]),
            "origin": self.origin,
            "crossOrigin": self.cross_origin,
        }).encode("utf-8")
        cose_bytes = cbor.encode(self.cose_key)
        attested_data = (
            self.aaguid
            + struct.pack("!H", len(self.cred_id))
            + self.cred_id
            + cose_bytes
        )
        auth_data = (
            hashlib.sha256(rp_id.encode("utf-8")).digest()
            + struct.pack("!BI", self._flags(attested=True), self.sign_count)
            + attested_data
        )
        att_obj = cbor.encode({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {
            "id": _b64u(self.cred_id),
            "rawId": _b64u(self.cred_id),
            "type": "public-key",
            "name": name,
            "transports": list(transports),
            "response": {
                "clientDataJSON": _b64u(client_data),
                "attestationObject": _b64u(att_obj),
                "transports": list(transports),
            },
        }

    def get_assertion(
        self,
        public_key: dict[str, Any],
        *,
        increment: int = 1,
        user_handle: bytes | None = None,
        tamper_sig: bool = False,
    ) -> dict[str, Any]:
        """Execute a real WebAuthn navigator.credentials.get() ceremony."""
        rp_id = self.rp_id_override or str(public_key["rpId"])
        if increment:
            self.sign_count += increment
        client_data = json.dumps({
            "type": "webauthn.get",
            "challenge": str(public_key["challenge"]),
            "origin": self.origin,
            "crossOrigin": self.cross_origin,
        }).encode("utf-8")
        auth_data = (
            hashlib.sha256(rp_id.encode("utf-8")).digest()
            + struct.pack("!BI", self._flags(attested=False), self.sign_count)
        )
        signed = auth_data + hashlib.sha256(client_data).digest()
        if self.alg == "ES256":
            sig = self.priv_key.sign(signed, ec.ECDSA(hashes.SHA256()))
        else:
            sig = self.priv_key.sign(signed)
        if tamper_sig:
            sig = bytes([sig[0] ^ 0xFF]) + sig[1:]
        uh = self.user_handle if user_handle is None else user_handle
        resp: dict[str, Any] = {
            "clientDataJSON": _b64u(client_data),
            "authenticatorData": _b64u(auth_data),
            "signature": _b64u(sig),
        }
        if uh is not None:
            resp["userHandle"] = _b64u(uh)
        return {
            "id": _b64u(self.cred_id),
            "rawId": _b64u(self.cred_id),
            "type": "public-key",
            "response": resp,
        }


@pytest.fixture(autouse=True)
def webauthn_env(tmp_path, monkeypatch, pg_store):
    """Isolated enterprise PG environment with WebAuthn configured."""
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
        "mfa_require_admins": False,
        "mfa_require_all_local": False,
        "require_phishing_resistant_admins": False,
    })
    pol["webauthn"].update({
        "rp_id": DEFAULT_RP_ID,
        "rp_name": "Spoolwarden",
        "allowed_origins": [DEFAULT_ORIGIN],
        "user_verification": "preferred",
        "attachment": "any",
        "attestation": "none",
        "allow_synced": True,
        "allow_passwordless": True,
        "device_bound_roles": [],
    })
    policy.save_policy(pol)
    registry.ensure_builtins_loaded()
    yield tmp_path
    helper_client.set_transport(None)
    sessions.clear_rate_limits()


def _ctx(surface: str = "hub", ip: str = "198.51.100.10") -> ClientContext:
    return ClientContext(
        kind="browser",
        surface=surface,  # type: ignore[arg-type]
        client_type="hub",
        client_ip=ip,
        user_agent="webauthn-pytest",
        network="198.51.100.0/24",
    )


def _hub_client() -> TestClient:
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"localhost", "localhost:8710"})
    app = Starlette(routes=page.routes())
    return TestClient(app, base_url=DEFAULT_ORIGIN, client=("127.0.0.1", 50000))


def _account_ref(user: dict[str, Any]) -> AccountRef:
    return AccountRef(
        id=str(user["id"]),
        username=str(user["username"]),
        display_name=str(user.get("display_name") or user["username"]),
        email=str(user.get("email") or ""),
        source=str(user.get("source") or "local"),  # type: ignore[arg-type]
        issuer=str(user.get("issuer") or ""),
        subject=str(user.get("external_id") or ""),
        role_id=str(user.get("role") or "operator"),
        active=bool(user.get("active", True)),
        must_change_password=bool(user.get("must_change_password", False)),
        admin_class=str(user.get("role") or "") == "administrator",
        credential_types=frozenset(),
    )


def _mint_sealed_admin_tok(username: str = "pk_fixture_admin") -> str:
    """Return a cached or freshly sealed AAL-2 browser session token for `username`."""
    cached = _SEALED_ADMIN_TOKENS.get(username)
    if cached and sessions.validate_session(cached, touch=False) is not None:
        return cached
    admin_pw = "Passkey-Fixture-Admin-91!"
    admin = users.get_by_username(username)
    if admin is None:
        admin = users.create_user(username, "administrator", password=admin_pw)
        totp_secret, _ = enterprise_seal.enrol_totp(admin["id"])
    else:
        totp_secret, _ = enterprise_seal.root_factor(admin["id"])
    ref = secrets.token_urlsafe(24)
    r1 = setup_helper.handle({
        "op": "enterprise_factor_verify",
        "pending_ref": ref,
        "provider": "password",
        "username": username,
        "proof": {"password": admin_pw},
    })
    assert r1.get("ok") is True and r1.get("verified") is True, r1
    r2 = setup_helper.handle({
        "op": "enterprise_factor_verify",
        "pending_ref": ref,
        "provider": "totp",
        "user_id": r1["user_id"],
        "proof": {"code": mfa.totp_code(totp_secret)},
    })
    assert r2.get("ok") is True and r2.get("verified") is True, r2
    r3 = setup_helper.handle({
        "op": "enterprise_session_create_local",
        "pending_ref": ref,
        "kind": "browser",
        "client_type": "hub",
        "client_ip": "127.0.0.1",
        "user_agent": "pytest",
    })
    assert r3.get("ok") is True and r3.get("sealed") is True, r3
    tok = str(r3["token"])
    _SEALED_ADMIN_TOKENS[username] = tok
    return tok


def _issue_enrol_code(user_id: str) -> str:
    """Issue a one-time MFA enrolment code for `user_id` using a fixture administrator session."""
    admin_tok = _mint_sealed_admin_tok()
    code_res = setup_helper.handle({
        "op": "enterprise_enrol_code_issue",
        "enterprise_session": admin_tok,
        "user_id": user_id,
    })
    assert code_res.get("ok") is True, code_res
    return str(code_res["enrol_code"])


def _enrol_via_provider(
    user_id: str,
    auth: VirtualAuthenticator,
    *,
    name: str = "Key 1",
    pol: dict[str, Any] | None = None,
    enrol_code: str | None = None,
):
    """Enrol a passkey for `user_id` through WebAuthnProvider.enrol_begin + enrol_finish."""
    prov = WebAuthnProvider()
    user_dict = users.get_user(user_id)
    assert user_dict is not None
    acct = _account_ref(user_dict)
    p = pol if pol is not None else policy.load_policy()
    tok, _ = enterprise_seal.mint_test_session(user_dict, kind="browser", auth_method="local", aal=2)
    ctx: dict[str, Any] = {"client_ip": "127.0.0.1", "enterprise_session": tok}
    with get_store("helper").read.helper() as tx:
        has_passkey = bool(cred_repos.list_webauthn_credentials(tx, user_id, active_only=True))
    if not has_passkey:
        ctx["enrol_code"] = enrol_code or _issue_enrol_code(user_id)
    begin = prov.enrol_begin(acct, ctx, p)
    cred = auth.make_credential(begin.data["publicKey"], name=name)
    return prov.enrol_finish(
        acct,
        ctx,
        {"challenge_id": begin.data["challenge_id"], "credential": cred, "name": name},
        p,
    )


# ---------------------------------------------------------------------------
# 1. Registration (enrolment code, step-up, ES256/EdDSA, duplicate, non-local, device-bound)
# ---------------------------------------------------------------------------


def test_registration_first_factor_with_enrolment_code_and_second_passkey():
    pw = "Passkey-Reg-Strong-91!"
    user = users.create_user("pk_alice", "administrator", password=pw)
    # Issue a one-time enrolment code for pk_alice
    enrol_code = _issue_enrol_code(user["id"])

    client = _hub_client()
    origin_hdr = {"Origin": DEFAULT_ORIGIN}
    # Authenticate with password first to obtain an enterprise session cookie
    r_login = client.post(
        "/setup/api/auth/login",
        json={"username": "pk_alice", "password": pw},
        headers=origin_hdr,
    )
    assert r_login.status_code == 200, r_login.text
    cookie = client.cookies.get(sessions.SESSION_COOKIE)
    assert cookie, "login must set enterprise session cookie"

    # Begin enrolment using the authenticated session + enrolment code
    r_begin = client.post(
        "/setup/api/auth/factors/enrol/begin",
        json={"provider": "webauthn", "enrol_code": enrol_code},
        headers=origin_hdr,
    )
    assert r_begin.status_code == 200, r_begin.text
    bdata = r_begin.json()
    assert bdata["data"]["challenge_id"] and bdata["data"]["publicKey"]["rp"]["id"] == DEFAULT_RP_ID

    auth1 = VirtualAuthenticator(alg="ES256", uv=True)
    cred1 = auth1.make_credential(bdata["data"]["publicKey"], name="YubiKey ES256")
    r_conf = client.post(
        "/setup/api/auth/factors/enrol/confirm",
        json={
            "provider": "webauthn",
            "proof": {
                "challenge_id": bdata["data"]["challenge_id"],
                "credential": cred1,
                "name": "YubiKey ES256",
            },
        },
        headers=origin_hdr,
    )
    assert r_conf.status_code == 200, r_conf.text
    cdata = r_conf.json()
    assert cdata["credential"]["type"] == "webauthn"
    assert len(cdata.get("recovery_codes") or []) == 10

    live = sessions.validate_session(cookie, touch=False)
    assert live is not None
    assert live["aal"] == 2
    assert live["phishing_resistant"] is True

    # Verify 64-byte webauthn_handle and credential rows in PG
    with get_store("helper").read.helper() as tx:
        handle = cred_repos.get_webauthn_handle(tx, user["id"])
        assert handle is not None and len(handle) == 64
        creds = cred_repos.list_webauthn_credentials(tx, user["id"], rp_id=DEFAULT_RP_ID)
        assert len(creds) == 1

    # Register a second passkey (EdDSA) on the authenticated session (with step-up if prompted)
    auth2 = VirtualAuthenticator(alg="EdDSA", uv=True)
    r_b2 = client.post(
        "/setup/api/auth/factors/enrol/begin",
        json={"provider": "webauthn"},
        headers=origin_hdr,
    )
    assert r_b2.status_code == 200, r_b2.text
    b2 = r_b2.json()
    cred2 = auth2.make_credential(b2["data"]["publicKey"], name="EdDSA Key")
    r_c2 = client.post(
        "/setup/api/auth/factors/enrol/confirm",
        json={
            "provider": "webauthn",
            "proof": {
                "challenge_id": b2["data"]["challenge_id"],
                "credential": cred2,
                "name": "EdDSA Key",
            },
        },
        headers=origin_hdr,
    )
    assert r_c2.status_code == 200, r_c2.text
    with get_store("helper").read.helper() as tx:
        creds = cred_repos.list_webauthn_credentials(tx, user["id"], rp_id=DEFAULT_RP_ID)
        assert len(creds) == 2


def test_registration_duplicate_cred_id_refused_409_and_missing_proof_refused():
    user = users.create_user("pk_dup", "operator", password="Passkey-Dup-Strong-91!")
    auth = VirtualAuthenticator(alg="ES256", uv=True)
    _enrol_via_provider(user["id"], auth, name="First")

    # Duplicate cred_id must be refused with 409 passkey_already_registered
    with pytest.raises(HelperRefused) as exc:
        _enrol_via_provider(user["id"], auth, name="Duplicate")
    assert exc.value.status == 409
    assert exc.value.code == "passkey_already_registered"

    # Registration without proof refused (400)
    prov = WebAuthnProvider()
    user_dict = users.get_user(user["id"])
    assert user_dict is not None
    acct = _account_ref(user_dict)
    tok, _ = enterprise_seal.mint_test_session(user_dict, kind="browser", auth_method="local", aal=2)
    with pytest.raises(HelperRefused) as exc_bad:
        prov.enrol_finish(
            acct,
            {"client_ip": "127.0.0.1", "enterprise_session": tok},
            {},
            policy.load_policy(),
        )
    assert exc_bad.value.status == 400


def test_registration_refuses_non_local_and_synced_when_disallowed():
    prov = WebAuthnProvider()
    pol = policy.load_policy()
    for src in ("saml", "oidc", "ldap", "scim"):
        acct = AccountRef(
            id="usr_nonlocal_1",
            username=f"{src}_u",
            display_name="Ext",
            email="ext@example.test",
            source=src,  # type: ignore[arg-type]
            issuer="https://idp.example.test",
            subject="sub-1",
            role_id="operator",
            active=True,
            must_change_password=False,
            admin_class=False,
            credential_types=frozenset(),
        )
        assert prov.applicable(acct, pol, _ctx()) is False
        with pytest.raises(HelperRefused) as exc:
            prov.enrol_begin(acct, {}, pol)
        assert exc.value.code == "factor_not_applicable"

    # allow_synced=False refuses BE=True passkey
    op = users.create_user("pk_nosync", "operator", password="Passkey-NoSync-91!")
    pol_nosync = policy.load_policy()
    pol_nosync["webauthn"]["allow_synced"] = False
    policy.save_policy(pol_nosync)
    with pytest.raises(HelperRefused) as exc_sync:
        _enrol_via_provider(op["id"], VirtualAuthenticator(be=True, bs=True), pol=pol_nosync)
    assert exc_sync.value.status == 403
    assert exc_sync.value.code == "synced_passkey_not_allowed"

    # device_bound_roles=["administrator"] refuses BE=True for administrator even if allow_synced=True
    adm = users.create_user("pk_adm_db", "administrator", password="Passkey-AdmDB-91!")
    pol_db = policy.load_policy()
    pol_db["webauthn"]["allow_synced"] = True
    pol_db["webauthn"]["device_bound_roles"] = ["administrator"]
    policy.save_policy(pol_db)
    with pytest.raises(HelperRefused) as exc_db:
        _enrol_via_provider(adm["id"], VirtualAuthenticator(be=True, bs=False), pol=pol_db)
    assert exc_db.value.status == 403
    assert exc_db.value.code == "device_bound_passkey_required"


# ---------------------------------------------------------------------------
# 2. 2FA sign-in, no-downgrade, passwordless R5-01 seal, and step-up
# ---------------------------------------------------------------------------


def test_2fa_signin_and_no_downgrade_with_passkey():
    pw = "Passkey-2FA-Strong-91!"
    user = users.create_user("pk_2fa", "operator", password=pw)
    auth = VirtualAuthenticator(alg="ES256", uv=True)
    _enrol_via_provider(user["id"], auth)

    # Even with mfa_enabled=False, an account with an enrolled passkey MUST NOT downgrade to AAL-1!
    pol = policy.load_policy()
    pol["toggles"]["mfa_enabled"] = False
    policy.save_policy(pol)

    ctx = _ctx()
    step1 = signin.begin("password", {"username": user["username"], "password": pw}, ctx)
    assert step1.state == "NEED"
    assert "webauthn" in [o["provider_id"] for o in step1.options]

    ch = signin.continue_step(step1.pending_ref, "webauthn", {"init_only": True}, ctx)
    assert ch.state == "CHALLENGE" and ch.challenge is not None
    assertion = auth.get_assertion(ch.challenge.data["publicKey"])
    done = signin.continue_step(
        step1.pending_ref,
        "webauthn",
        {"challenge_id": ch.challenge.data["challenge_id"], "credential": assertion},
        ctx,
    )
    assert done.state == "COMPLETE"
    assert done.session is not None
    assert done.session["aal"] == 2
    assert done.session["phishing_resistant"] is True
    token_hash = hashlib.sha256(done.session_token.encode("utf-8")).digest()
    with get_store("service").read.user(token_hash) as (_tx, row):
        assert row is not None and row.sealed is True and row.aal == 2


def test_passwordless_discoverable_signin_r5_01_seal_and_revoke_invalidation():
    user = users.create_user("pk_pwless", "operator", password="Passkey-Pwless-91!")
    auth = VirtualAuthenticator(alg="EdDSA", uv=True)
    enrol_res = _enrol_via_provider(user["id"], auth)
    cred_pk_id = enrol_res.id

    ctx = _ctx()
    ch = signin.begin("webauthn", {}, ctx)
    assert ch.state == "CHALLENGE" and ch.challenge is not None
    pk_opts = ch.challenge.data["publicKey"]
    assert pk_opts["allowCredentials"] == []
    assert pk_opts["userVerification"] == "required"

    assertion = auth.get_assertion(pk_opts)
    done = signin.continue_step(
        ch.pending_ref,
        "webauthn",
        {"challenge_id": ch.challenge.data["challenge_id"], "credential": assertion},
        ctx,
    )
    assert done.state == "COMPLETE"
    assert done.session is not None
    assert done.session["aal"] == 2
    assert done.session["phishing_resistant"] is True

    token_hash = hashlib.sha256(done.session_token.encode("utf-8")).digest()
    with get_store("service").read.user(token_hash) as (_tx, row):
        assert row is not None and row.sealed is True and row.has_second_factor is True and row.aal == 2

    # Unknown credential returns uniform 401 with zero enumeration
    ch2 = signin.begin("webauthn", {}, ctx)
    unknown_auth = VirtualAuthenticator(alg="ES256", uv=True, user_handle=secrets.token_bytes(64))
    bad_assertion = unknown_auth.get_assertion(ch2.challenge.data["publicKey"])
    bad_res = signin.continue_step(
        ch2.pending_ref,
        "webauthn",
        {"challenge_id": ch2.challenge.data["challenge_id"], "credential": bad_assertion},
        ctx,
    )
    assert bad_res.state == "REFUSED" and bad_res.http_status == 401

    # Revoking the credential immediately voids the 1-credential R5-01 seal
    with get_store("helper").write.helper() as tx:
        cred_repos.revoke_credential(tx, user["id"], cred_pk_id)
    with get_store("service").read.user(token_hash) as (_tx, row_after):
        assert row_after is not None and row_after.sealed is False


def test_step_up_via_webauthn_raises_aal_and_refreshes_auth_time(pg_role_conn):
    pw = "Passkey-StepUp-91!"
    user = users.create_user("pk_stepup", "administrator", password=pw)
    auth = VirtualAuthenticator(alg="ES256", uv=True)
    _enrol_via_provider(user["id"], auth)

    # Sign in with password + passkey to obtain a real sealed Hub session, then backdate auth_time
    sign_ctx = _ctx()
    step1 = signin.begin("password", {"username": user["username"], "password": pw}, sign_ctx)
    assert step1.state == "NEED"
    ch_in = signin.continue_step(step1.pending_ref, "webauthn", {"init_only": True}, sign_ctx)
    assert ch_in.state == "CHALLENGE" and ch_in.challenge is not None
    done = signin.continue_step(
        step1.pending_ref,
        "webauthn",
        {"challenge_id": ch_in.challenge.data["challenge_id"], "credential": auth.get_assertion(ch_in.challenge.data["publicKey"])},
        sign_ctx,
    )
    assert done.state == "COMPLETE" and done.session_token and done.session is not None
    tok = done.session_token

    tok_hash = hashlib.sha256(tok.encode("utf-8")).digest()
    with pg_role_conn("postgres") as conn:
        conn.execute("SET session_replication_role = replica")
        cur = conn.execute(
            "UPDATE auth.session SET auth_time = auth_time - make_interval(secs => 120) "
            "WHERE token_hash IN (%s, %s)",
            (tok_hash, hashlib.sha256(tok_hash).digest()),
        )
        assert cur.rowcount == 1
        conn.commit()

    aged = sessions.validate_session(tok, touch=False)
    assert aged is not None
    old_auth_time = aged["auth_time"]
    principal = _principal_from_session_dict(aged, {})
    ctx = _ctx()

    ch = signin.step_up_begin(principal, "webauthn", ctx)
    assert ch.provider_id == "webauthn"
    assert ch.data["pending_ref"] and ch.data["publicKey"]
    assertion = auth.get_assertion(ch.data["publicKey"])
    res = signin.step_up_verify(
        principal,
        "webauthn",
        {
            "pending_ref": ch.data["pending_ref"],
            "challenge_id": ch.data["challenge_id"],
            "credential": assertion,
            "enterprise_session": tok,
        },
        ctx,
    )
    assert res.state == "COMPLETE"
    live = sessions.validate_session(tok, touch=False)
    assert live is not None
    assert live["aal"] == 2
    assert live["phishing_resistant"] is True
    assert float(live["auth_time"]) > float(old_auth_time)


# ---------------------------------------------------------------------------
# 3. Threat tests
# ---------------------------------------------------------------------------


def _run_passwordless(auth: VirtualAuthenticator, *, tamper_sig: bool = False, increment: int = 1):
    ctx = _ctx()
    ch = signin.begin("webauthn", {}, ctx)
    assert ch.state == "CHALLENGE" and ch.challenge is not None
    assertion = auth.get_assertion(ch.challenge.data["publicKey"], tamper_sig=tamper_sig, increment=increment)
    return ch, signin.continue_step(
        ch.pending_ref,
        "webauthn",
        {"challenge_id": ch.challenge.data["challenge_id"], "credential": assertion},
        ctx,
    )


def test_threats_origin_cross_origin_rp_id_replay_expiry_and_uv():
    user = users.create_user("pk_threats", "operator", password="Passkey-Threats-91!")
    good_auth = VirtualAuthenticator(alg="ES256", uv=True, sign_count=10)
    _enrol_via_provider(user["id"], good_auth)

    # Wrong origin
    bad_origin = VirtualAuthenticator(
        alg="ES256", uv=True, origin="https://evil.example.test",
        cred_id=good_auth.cred_id, user_handle=good_auth.user_handle,
    )
    bad_origin.priv_key = good_auth.priv_key
    _, res_orig = _run_passwordless(bad_origin)
    assert res_orig.state == "REFUSED" and res_orig.http_status == 401

    # crossOrigin=True
    bad_cross = VirtualAuthenticator(
        alg="ES256", uv=True, cross_origin=True,
        cred_id=good_auth.cred_id, user_handle=good_auth.user_handle,
    )
    bad_cross.priv_key = good_auth.priv_key
    _, res_cross = _run_passwordless(bad_cross)
    assert res_cross.state == "REFUSED" and res_cross.http_status == 401

    # Wrong rpIdHash
    bad_rp = VirtualAuthenticator(
        alg="ES256", uv=True, rp_id="evil.example.test",
        cred_id=good_auth.cred_id, user_handle=good_auth.user_handle,
    )
    bad_rp.priv_key = good_auth.priv_key
    _, res_rp = _run_passwordless(bad_rp)
    assert res_rp.state == "REFUSED" and res_rp.http_status == 401

    # UV missing when required (passwordless always sets uv_required=True)
    no_uv = VirtualAuthenticator(
        alg="ES256", uv=False, sign_count=15,
        cred_id=good_auth.cred_id, user_handle=good_auth.user_handle,
    )
    no_uv.priv_key = good_auth.priv_key
    _, res_uv = _run_passwordless(no_uv)
    assert res_uv.state == "REFUSED" and res_uv.http_status == 401

    # Challenge replay: second verify with same challenge_id fails
    ctx = _ctx()
    ch = signin.begin("webauthn", {}, ctx)
    assertion = good_auth.get_assertion(ch.challenge.data["publicKey"], increment=1)
    proof = {"challenge_id": ch.challenge.data["challenge_id"], "credential": assertion}
    assert signin.continue_step(ch.pending_ref, "webauthn", proof, ctx).state == "COMPLETE"
    replay = signin.continue_step(ch.pending_ref, "webauthn", proof, ctx)
    assert replay.state == "REFUSED" and replay.http_status == 401

    # Expired challenge (>120s)
    ch_exp = signin.begin("webauthn", {}, ctx)
    cid_hash = hashlib.sha256(ch_exp.challenge.data["challenge_id"].encode("utf-8")).digest()
    with get_store("helper").write.helper() as tx:
        row = tx.cur.execute(
            "SELECT purpose, pending_ref, user_id, rp_id, uv_required, challenge FROM auth.challenge WHERE id_hash = %s",
            (cid_hash,),
        ).fetchone()
        assert row is not None
        tx.cur.execute("DELETE FROM auth.challenge WHERE id_hash = %s", (cid_hash,))
        tx.cur.execute(
            "INSERT INTO auth.challenge (id_hash, purpose, pending_ref, user_id, rp_id, uv_required, challenge, created_at, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, now() - interval '130 seconds', now() - interval '10 seconds')",
            (cid_hash, row[0], row[1], row[2], row[3], row[4], row[5]),
        )
    exp_assertion = good_auth.get_assertion(ch_exp.challenge.data["publicKey"], increment=1)
    res_exp = signin.continue_step(
        ch_exp.pending_ref,
        "webauthn",
        {"challenge_id": ch_exp.challenge.data["challenge_id"], "credential": exp_assertion},
        ctx,
    )
    assert res_exp.state == "REFUSED" and res_exp.http_status == 401


def test_signature_counter_regression_audited_and_synced_zero_accepted():
    user = users.create_user("pk_counter", "operator", password="Passkey-Counter-91!")
    # Device-bound key with initial sign_count=5
    auth = VirtualAuthenticator(alg="ES256", uv=True, sign_count=5)
    _enrol_via_provider(user["id"], auth, name="Hardware Key")

    # stored=5, received=5 -> refused 401 + auth.passkey_cloned persisted
    auth_eq = VirtualAuthenticator(
        alg="ES256", uv=True, sign_count=5,
        cred_id=auth.cred_id, user_handle=auth.user_handle,
    )
    auth_eq.priv_key = auth.priv_key
    _, res_eq = _run_passwordless(auth_eq, increment=0)
    assert res_eq.state == "REFUSED" and res_eq.http_status == 401

    # stored=5, received=4 -> refused 401 + auth.passkey_cloned persisted
    auth_lt = VirtualAuthenticator(
        alg="ES256", uv=True, sign_count=4,
        cred_id=auth.cred_id, user_handle=auth.user_handle,
    )
    auth_lt.priv_key = auth.priv_key
    _, res_lt = _run_passwordless(auth_lt)
    assert res_lt.state == "REFUSED" and res_lt.http_status == 401

    with get_store("helper").read.helper() as tx:
        evs = [e for e in events_repo.read(tx, limit=50) if e.kind == "auth.passkey_cloned"]
        assert len(evs) >= 2
        assert evs[0].severity == "bad"

    # Synced passkey with (0, 0) accepted repeatedly
    synced_user = users.create_user("pk_synced", "operator", password="Passkey-Synced-91!")
    synced_auth = VirtualAuthenticator(alg="ES256", uv=True, be=True, bs=True, sign_count=0)
    _enrol_via_provider(synced_user["id"], synced_auth, name="Synced Passkey")
    for _ in range(2):
        ctx = _ctx()
        ch = signin.begin("webauthn", {}, ctx)
        assertion = synced_auth.get_assertion(ch.challenge.data["publicKey"], increment=0)
        done = signin.continue_step(
            ch.pending_ref,
            "webauthn",
            {"challenge_id": ch.challenge.data["challenge_id"], "credential": assertion},
            ctx,
        )
        assert done.state == "COMPLETE"


def test_phr_admin_recovery_restricted_and_totp_only_refused():
    pw = "Passkey-PHR-Strong-91!"
    adm = users.create_user("pk_phr_adm", "administrator", password=pw)
    totp_secret, rec_codes = enterprise_seal.enrol_totp(adm["id"])
    enrol_code = _issue_enrol_code(adm["id"])

    pol = policy.load_policy()
    pol["toggles"]["require_phishing_resistant_admins"] = True
    policy.save_policy(pol)

    ctx = _ctx()
    # When adm has TOTP + recovery and NO passkey yet, TOTP is offered so adm can land in RESTRICTED(enrol_phr)
    s1 = signin.begin("password", {"username": adm["username"], "password": pw}, ctx)
    assert s1.state == "NEED"
    assert "totp" in [o["provider_id"] for o in s1.options]
    real_totp = mfa.totp_code(totp_secret, time.time() + 30)
    totp_res = signin.continue_step(s1.pending_ref, "totp", {"code": real_totp}, ctx)
    assert totp_res.state == "RESTRICTED"
    assert RESTRICTION_ENROL_PHR in (totp_res.restrictions or ())
    assert totp_res.session_token
    totp_tok_hash = hashlib.sha256(totp_res.session_token.encode("utf-8")).digest()
    with get_store("service").read.user(totp_tok_hash) as (_tx, totp_row):
        assert totp_row is not None and RESTRICTION_ENROL_PHR in totp_row.restrictions and totp_row.phishing_resistant is False

    # Recovery code under require_phishing_resistant_admins=True -> RESTRICTED(enrol_phr) + auth.recovery_under_phr
    s2 = signin.begin("password", {"username": adm["username"], "password": pw}, ctx)
    rec_res = signin.continue_step(s2.pending_ref, "recovery", {"code": rec_codes[0]}, ctx)
    assert rec_res.state == "RESTRICTED"
    assert RESTRICTION_ENROL_PHR in (rec_res.restrictions or ())
    assert rec_res.session_token
    tok_hash = hashlib.sha256(rec_res.session_token.encode("utf-8")).digest()
    with get_store("service").read.user(tok_hash) as (_tx, row):
        assert row is not None and RESTRICTION_ENROL_PHR in row.restrictions and row.phishing_resistant is False
    with get_store("helper").read.helper() as tx:
        evs = [e for e in events_repo.read(tx, limit=50) if e.kind == "auth.recovery_under_phr"]
        assert len(evs) >= 1

    # enrol_code is still required when not row.phishing_resistant (and no existing second factor)
    adm_nofac = users.create_user("pk_phr_nofac", "administrator", password=pw)
    adm_nofac_dict = users.get_user(adm_nofac["id"])
    assert adm_nofac_dict is not None
    nofac_tok, _ = enterprise_seal.mint_test_session(
        adm_nofac_dict, kind="browser", auth_method="local", aal=1, phishing_resistant=False,
    )
    prov = WebAuthnProvider()
    with pytest.raises(HelperRefused) as exc_code:
        prov.enrol_begin(
            _account_ref(adm_nofac_dict),
            {"client_ip": "127.0.0.1", "enterprise_session": nofac_tok},
            pol,
        )
    assert exc_code.value.status == 403
    assert exc_code.value.code == "enrol_code_required"

    # Recovery code under PHR when a passkey IS enrolled -> still RESTRICTED(enrol_phr) + auth.recovery_under_phr
    _enrol_via_provider(adm["id"], VirtualAuthenticator(alg="ES256", uv=True), name="PHR Key", pol=pol, enrol_code=enrol_code)
    s3 = signin.begin("password", {"username": adm["username"], "password": pw}, ctx)
    assert "totp" not in [o["provider_id"] for o in s3.options]
    rec_pk_res = signin.continue_step(s3.pending_ref, "recovery", {"code": rec_codes[1]}, ctx)
    assert rec_pk_res.state == "RESTRICTED"
    assert RESTRICTION_ENROL_PHR in (rec_pk_res.restrictions or ())
    assert rec_pk_res.session_token
    tok_hash_pk = hashlib.sha256(rec_pk_res.session_token.encode("utf-8")).digest()
    with get_store("service").read.user(tok_hash_pk) as (_tx, row_pk):
        assert row_pk is not None and RESTRICTION_ENROL_PHR in row_pk.restrictions and row_pk.phishing_resistant is False
    with get_store("helper").read.helper() as tx:
        evs_pk = [e for e in events_repo.read(tx, limit=50) if e.kind == "auth.recovery_under_phr"]
        assert len(evs_pk) >= 2

    # Once a passkey is enrolled, TOTP is no longer offered or sufficient under PHR
    s4 = signin.begin("password", {"username": adm["username"], "password": pw}, ctx)
    assert "totp" not in [o["provider_id"] for o in s4.options]
    totp_after_res = signin.continue_step(
        s4.pending_ref,
        "totp",
        {"code": mfa.totp_code(totp_secret, time.time() + 60)},
        ctx,
    )
    assert totp_after_res.state == "REFUSED"


def test_rp_id_change_refused_in_use_and_allowed_with_retire_passkeys():
    user = users.create_user("pk_rpid", "operator", password="Passkey-RpId-91!")
    _enrol_via_provider(user["id"], VirtualAuthenticator(alg="ES256", uv=True))

    # Changing rp_id without retire_passkeys=True is refused 409 webauthn_rp_id_in_use
    r_bad = setup_helper.handle({
        "op": "enterprise_policy_set",
        "enterprise_session": _mint_sealed_admin_tok(),
        "webauthn": {"rp_id": "new-hub.example.test", "allowed_origins": ["https://new-hub.example.test"]},
    })
    assert r_bad.get("ok") is False
    assert r_bad.get("status") == 409
    assert r_bad.get("code") == "webauthn_rp_id_in_use"

    # With retire_passkeys=True, rp_id changes and old passkeys are retired
    r_ok = setup_helper.handle({
        "op": "enterprise_policy_set",
        "enterprise_session": _mint_sealed_admin_tok(),
        "webauthn": {"rp_id": "new-hub.example.test", "allowed_origins": ["https://new-hub.example.test"]},
        "retire_passkeys": True,
    })
    assert r_ok.get("ok") is True, r_ok
    with get_store("helper").read.helper() as tx:
        assert cred_repos.list_webauthn_credentials(tx, user["id"], rp_id=DEFAULT_RP_ID, active_only=True) == []


def test_service_roles_have_zero_access_to_webauthn_secret_tables(pg_role_conn):
    with pg_role_conn("sw_owner") as owner:
        with owner.cursor() as cur:
            for role in ("sw_service_r", "sw_service_w"):
                for tbl in ("identity.credential_webauthn", "auth.challenge"):
                    for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                        cur.execute("SELECT has_table_privilege(%s, %s, %s)", (role, tbl, priv))
                        assert cur.fetchone()[0] is False, f"{role} unexpectedly has {priv} on {tbl}"


# ---------------------------------------------------------------------------
# 4. Self-revoke, admin-revoke, reset-mfa, and CLI passkey list/remove
# ---------------------------------------------------------------------------


def test_self_revoke_admin_revoke_reset_mfa_and_cli(capsys, monkeypatch):
    user = users.create_user("pk_mgmt", "operator", password="Passkey-Mgmt-91!")
    auth1 = VirtualAuthenticator(alg="ES256", uv=True)
    auth2 = VirtualAuthenticator(alg="EdDSA", uv=True)
    c1 = _enrol_via_provider(user["id"], auth1, name="Key One").id
    c2 = _enrol_via_provider(user["id"], auth2, name="Key Two").id

    user_dict = users.get_user(user["id"])
    assert user_dict is not None
    acct = _account_ref(user_dict)
    pol = policy.load_policy()
    sign_ctx = _ctx()
    ch_in = signin.begin("webauthn", {}, sign_ctx)
    assert ch_in.state == "CHALLENGE" and ch_in.challenge is not None
    done_in = signin.continue_step(
        ch_in.pending_ref,
        "webauthn",
        {
            "challenge_id": ch_in.challenge.data["challenge_id"],
            "credential": auth1.get_assertion(ch_in.challenge.data["publicKey"]),
        },
        sign_ctx,
    )
    assert done_in.state == "COMPLETE" and done_in.session_token
    user_tok = done_in.session_token
    prov = WebAuthnProvider()
    # Self-revoke one of two succeeds (returns None) and removes c1
    assert prov.revoke(acct, c1, pol, enterprise_session=user_tok) is None
    with get_store("helper").read.helper() as tx:
        rem = cred_repos.list_webauthn_credentials(tx, user["id"], active_only=True)
        assert [r.credential_id for r in rem] == [c2]
    # Self-revoke the last required factor refuses 409 last_factor_required
    with pytest.raises(HelperRefused) as exc_last:
        prov.revoke(acct, c2, pol, enterprise_session=user_tok)
    assert exc_last.value.status == 409
    assert exc_last.value.code == "last_factor_required"

    # Admin revoke removes single passkey even when it is the last factor
    admin_tok = _mint_sealed_admin_tok("pk_mgmt_admin")
    assert prov.revoke(acct, c2, pol, enterprise_session=admin_tok) is None
    with get_store("helper").read.helper() as tx:
        assert cred_repos.list_webauthn_credentials(tx, user["id"], active_only=True) == []

    # Re-enrol passkey + TOTP, then reset-mfa clears passkeys + TOTP + recovery codes
    c3 = _enrol_via_provider(user["id"], VirtualAuthenticator(alg="ES256", uv=True), name="Key Three").id
    enterprise_seal.enrol_totp(user["id"])
    r_reset = setup_helper.handle({"op": "enterprise_mfa_reset", "enterprise_session": admin_tok, "user_id": user["id"]})
    assert r_reset.get("ok") is True
    with get_store("helper").read.helper() as tx:
        assert cred_repos.list_webauthn_credentials(tx, user["id"], active_only=True) == []
        assert not any(m.type == "totp" for m in cred_repos.list_meta(tx, user["id"], state="active"))
        assert cred_repos.has_recovery_codes(tx, user["id"]) is False

    # CLI: enterprise passkey list & enterprise passkey remove
    c4 = _enrol_via_provider(user["id"], VirtualAuthenticator(alg="ES256", uv=True), name="CLI Key").id
    assert c3 != c4
    from spoolwarden.cli import context as cli_context
    monkeypatch.setattr(cli_context, "_is_root", lambda: True)
    rc_list = cli_main(["--json", "enterprise", "passkey", "list", user["username"]])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed["passkeys"]) == 1
    assert listed["passkeys"][0]["id"] == c4

    rc_rem = cli_main(["--json", "enterprise", "passkey", "remove", user["username"], c4])
    assert rc_rem == 0
    with get_store("helper").read.helper() as tx:
        assert cred_repos.list_webauthn_credentials(tx, user["id"], active_only=True) == []
