"""Regression suite for CISO security audit fixes across Enterprise auth, RBAC, SSO, SCIM, SIEM, certs, and secrets."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import socket
import ssl
import sys
import time
import types
import uuid
import zlib

import enterprise_seal
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import NameOID
from starlette.applications import Starlette
from starlette.testclient import TestClient

from spoolwarden import api, apply, config, event_sink, pairing, helper as setup_helper, setup_page
from spoolwarden.helper import access as helper_access
from spoolwarden.enterprise import (
    acme_client,
    certs,
    ldap_auth,
    mfa,
    oidc_auth,
    policy,
    rbac,
    saml_auth,
    scheduler,
    scim,
    secrets_store,
    service_accounts,
    sessions,
    siem,
    users,
)
from spoolwarden.enterprise.auth import helper_client
from spoolwarden.spoolman import Spoolman


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch, pg_store):
    """Isolate config/state/opt dirs, speed up scrypt, wire PG store + helper, and enable enterprise."""
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    enterprise_seal.fast_scrypt(monkeypatch)
    helper_client.set_transport(setup_helper.handle)
    try:
        yield
    finally:
        helper_client.set_transport(None)


def _enable_enterprise_policy(**toggle_overrides) -> dict:
    pol = policy.load_policy()
    pol["toggles"]["multiuser_login"] = True
    pol["toggles"]["rbac"] = True
    pol["toggles"]["local_accounts"] = True
    for k, v in toggle_overrides.items():
        pol["toggles"][k] = v
    policy.save_policy(pol)
    return pol


def _make_setup_client():
    _REAL_HELPER_PREFIXES = (
        "enterprise_factor_",
        "enterprise_session_",
        "enterprise_pkce_",
        "enterprise_enrol_",
        "enterprise_ldap_",
        "enterprise_change_password",       # the helper checks the current password behind its own gate
    )

    class _FakeHelper:
        def __call__(self, req):
            op = req.get("op") or ""
            if op.startswith(_REAL_HELPER_PREFIXES):
                res = setup_helper.handle(req)
                if not res.get("ok"):
                    raise setup_page.Refused(int(res.get("status") or 401), str(res.get("error") or "refused"))
                return res
            if op == "enterprise_role_op":
                action = req["action"]
                if action == "create":
                    r = rbac.create_role(
                        req["id"], req["name"], req["sections"], req.get("functions") or {}
                    )
                elif action == "update":
                    r = rbac.update_role(
                        req["id"], req["name"], req["sections"], req.get("functions") or {}
                    )
                else:
                    rbac.delete_role(req["id"])
                    return {"ok": True}
                return {"ok": True, "role": r}
            if op == "enterprise_policy_save":
                pol = policy.load_policy()
                new_pol = dict(req.get("policy") or {})
                merged = {**pol, **new_pol}
                policy.save_policy(merged)
                return {"ok": True, "policy": merged}
            if op == "enterprise_secret_set":
                users.set_secret(req["name"], req["value"])
                return {"ok": True}
            return {"ok": True}

    page = setup_page.SetupPage(helper=_FakeHelper(), hosts=lambda: {"workshop-hub"})
    return TestClient(
        Starlette(routes=page.routes()),
        client=("127.0.0.1", 1234),
        base_url="https://workshop-hub:8710",
    )


def _make_api_client(spoolman_url: str) -> TestClient:
    sm = Spoolman(spoolman_url)
    sm.ensure_fields()
    app = api.create_app(sm=sm)
    return TestClient(app, client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")


# ---------------------------------------------------------------------------
# C1: Mandatory MFA enrollment enforcement & disable block
# ---------------------------------------------------------------------------


def test_c1_mfa_enroll_required_enforced_and_disable_blocked(spoolman_url):
    _enable_enterprise_policy(mfa_enabled=True, mfa_require_all_local=True)
    u = users.create_user("alice", "administrator", password="correct-horse-battery-1")
    assert u["mfa_enabled"] is False

    sc = _make_setup_client()
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    # SetupPage login issues session with mfa_enroll_required=True
    r_login = sc.post(
        "/auth/login",
        headers=origin_hdr,
        json={"username": "alice", "password": "correct-horse-battery-1"},
    )
    assert r_login.status_code == 200
    assert r_login.json()["mfa_enroll_required"] is True

    # Blocked on normal setup API routes while mfa_enroll_required=True
    r_mod = sc.post("/setup/api/modules", headers=origin_hdr, json={})
    assert r_mod.status_code == 403
    assert r_mod.json()["error"] == "mfa_enroll_required"

    # API login also flags mfa_enroll_required and blocks /api/spools
    ac = _make_api_client(spoolman_url)
    r_api_login = ac.post(
        "/api/auth/login",
        json={"username": "alice", "password": "correct-horse-battery-1"},
    )
    assert r_api_login.status_code == 200
    api_body = r_api_login.json()
    assert api_body["mfa_enroll_required"] is True
    r_spools = ac.get("/api/spools", headers={"Authorization": f"Bearer {api_body['token']}"})
    assert r_spools.status_code == 403
    assert r_spools.json()["error"] == "mfa_enroll_required"

    # Allowed on /setup/api/auth/mfa/enroll and /setup/api/auth/mfa/confirm (a first enrolment needs an issued code)
    enrol_code, _ = mfa.issue_enrol_code(u["id"])
    r_enroll = sc.post("/setup/api/auth/mfa/enroll", headers=origin_hdr, json={"enrol_code": enrol_code})
    assert r_enroll.status_code == 200
    secret = r_enroll.json()["secret"]
    code = mfa.totp_code(secret)

    r_confirm = sc.post("/setup/api/auth/mfa/confirm", headers=origin_hdr, json={"code": code})
    assert r_confirm.status_code == 200
    assert r_confirm.json()["ok"] is True

    # After enrollment, /setup/api/modules is unblocked (no longer 403 mfa_enroll_required)
    r_mod_after = sc.post("/setup/api/modules", headers=origin_hdr, json={})
    assert r_mod_after.status_code != 403

    # Mandatory MFA blocks mfa_disable_post: the last second factor stays (CONTRACT 8.1: 409 last_factor_required)
    r_disable = sc.post(
        "/setup/api/auth/mfa/disable",
        headers=origin_hdr,
        json={"code": code, "password": "correct-horse-battery-1"},
    )
    assert r_disable.status_code == 409
    assert r_disable.json()["code"] == "last_factor_required"


# ---------------------------------------------------------------------------
# C2: Delegated SSO & partial role merge escalation blocked
# ---------------------------------------------------------------------------


def test_c2_delegated_sso_and_partial_role_merge_escalation_blocked():
    _enable_enterprise_policy(ldap_sso=True, saml_sso=True, oidc_sso=True, scim_enabled=True)
    rbac.create_role(
        "sso_delegate",
        "SSO Delegate",
        sections={"system": rbac.NA},
        functions={"enterprise.sso": rbac.RW, "enterprise.roles": rbac.RW},
    )
    rbac.create_role(
        "higher_role",
        "Higher Role",
        sections={"system": rbac.RW},
        functions={"enterprise.sso": rbac.RO},
    )
    delegate = users.create_user("del_user", "sso_delegate", password="delegate-password-123")
    tok, _ = enterprise_seal.mint_test_session(delegate, kind="browser", auth_method="local")

    sc = _make_setup_client()
    sc.cookies.set("__Host-fk_session", tok)
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    # Cannot set default_role="administrator" in ldap_save / saml_save / oidc_save
    r_ldap = sc.post(
        "/setup/api/enterprise/ldap",
        headers=origin_hdr,
        json={"url": "ldaps://ldap.example.com:636", "default_role": "administrator"},
    )
    assert r_ldap.status_code == 403

    r_saml = sc.post(
        "/setup/api/enterprise/saml",
        headers=origin_hdr,
        json={"idp_entity_id": "https://idp.example.com", "default_role": "administrator"},
    )
    assert r_saml.status_code == 403

    r_oidc = sc.post(
        "/setup/api/enterprise/oidc",
        headers=origin_hdr,
        json={"issuer_url": "https://idp.example.com", "default_role": "administrator"},
    )
    assert r_oidc.status_code == 403

    # Cannot mint SCIM tokens (403)
    r_scim = sc.post("/setup/api/enterprise/scim/token", headers=origin_hdr, json={})
    assert r_scim.status_code == 403

    # Cannot use partial roles_upsert to keep/gain system=RW on an existing higher role
    r_role = sc.post(
        "/setup/api/enterprise/roles",
        headers=origin_hdr,
        json={"id": "higher_role", "name": "Higher Role", "sections": {}},
    )
    assert r_role.status_code == 403
    assert rbac.get_role("higher_role")["sections"]["system"] == rbac.RW


# ---------------------------------------------------------------------------
# C3: SAML EncryptedAssertion padding oracle uniform error
# ---------------------------------------------------------------------------


def _build_encrypted_saml_response_b64(sp_pub_key, *, mode: str) -> str:
    assertion_xml = (
        '<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" '
        'ID="_a1" Version="2.0" IssueInstant="2026-01-01T00:00:00Z">'
        "<saml:Issuer>https://idp.example.com</saml:Issuer>"
        "<saml:Subject><saml:NameID>bob</saml:NameID></saml:Subject>"
        "</saml:Assertion>"
    ).encode("utf-8")

    cek = os.urandom(32)
    enc_cek = sp_pub_key.encrypt(
        cek,
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    )
    iv = os.urandom(12)
    ct = bytearray(AESGCM(cek).encrypt(iv, assertion_xml, None))

    if mode == "tampered_gcm_tag":
        ct[-1] ^= 0xFF
        data_alg = "http://www.w3.org/2009/xmlenc11#aes256-gcm"
        cipher_b64 = base64.b64encode(iv + bytes(ct)).decode("ascii")
    elif mode == "cbc_rejected":
        data_alg = "http://www.w3.org/2001/04/xmlenc#aes256-cbc"
        cipher_b64 = base64.b64encode(os.urandom(32)).decode("ascii")
    elif mode == "bad_cek_b64":
        data_alg = "http://www.w3.org/2009/xmlenc11#aes256-gcm"
        cipher_b64 = base64.b64encode(iv + bytes(ct)).decode("ascii")
        enc_cek_b64 = "!!!not-base64!!!"
    else:
        raise ValueError(mode)

    if mode != "bad_cek_b64":
        enc_cek_b64 = base64.b64encode(enc_cek).decode("ascii")

    if mode == "missing_enc_data":
        enc_body = ""
    else:
        enc_body = f"""
        <xenc:EncryptedData xmlns:xenc="http://www.w3.org/2001/04/xmlenc#" Type="http://www.w3.org/2001/04/xmlenc#Element">
          <xenc:EncryptionMethod Algorithm="{data_alg}"/>
          <ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
            <xenc:EncryptedKey>
              <xenc:EncryptionMethod Algorithm="http://www.w3.org/2009/xmlenc11#rsa-oaep">
                <ds:DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"/>
                <xenc11:MGF xmlns:xenc11="http://www.w3.org/2009/xmlenc11#" Algorithm="http://www.w3.org/2009/xmlenc11#mgf1sha256"/>
              </xenc:EncryptionMethod>
              <xenc:CipherData><xenc:CipherValue>{enc_cek_b64}</xenc:CipherValue></xenc:CipherData>
            </xenc:EncryptedKey>
          </ds:KeyInfo>
          <xenc:CipherData><xenc:CipherValue>{cipher_b64}</xenc:CipherValue></xenc:CipherData>
        </xenc:EncryptedData>
        """

    resp_xml = f"""<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol"
        xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion"
        ID="_r1" Version="2.0" IssueInstant="2026-01-01T00:00:00Z">
      <saml:Issuer>https://idp.example.com</saml:Issuer>
      <samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>
      <saml:EncryptedAssertion>{enc_body}</saml:EncryptedAssertion>
    </samlp:Response>""".encode("utf-8")
    return base64.b64encode(resp_xml).decode("ascii")


def _ensure_saml_xml_deps(monkeypatch):
    """The real lxml and signxml (the enterprise extra): missing, the test fails, never a stand-in (F-083)."""
    import lxml.etree  # noqa: F401
    import signxml  # noqa: F401


def test_c3_saml_padding_oracle_uniform_error(monkeypatch):
    _ensure_saml_xml_deps(monkeypatch)
    sp_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    sp_pem = sp_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    users.set_secret("saml_sp_key", sp_pem)

    pol = _enable_enterprise_policy(saml_sso=True)
    pol["saml"]["idp_entity_id"] = "https://idp.example.com"
    pol["saml"]["idp_sso_url"] = "https://idp.example.com/sso"
    pol["saml"]["idp_cert_pem"] = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----"
    policy.save_policy(pol)

    sc = _make_setup_client()
    for mode in ("tampered_gcm_tag", "cbc_rejected", "bad_cek_b64"):
        b64 = _build_encrypted_saml_response_b64(sp_key.public_key(), mode=mode)
        r = sc.post("/auth/saml/acs", data={"SAMLResponse": b64, "RelayState": ""})
        assert r.status_code == 401
        assert r.json()["error"] == "SAML authentication failed"


# ---------------------------------------------------------------------------
# C4: SCIM protects local accounts and blocks administrator assignment
# ---------------------------------------------------------------------------


def test_c4_scim_protects_local_accounts_and_blocks_admin_assignment():
    local_u = users.create_user("local_bob", "operator", password="local-password-123")
    # a local account is not found through SCIM at all, the same answer as an unknown id (F-085)
    assert scim.patch_user_from_scim(local_u["id"], {"active": False}) is None
    assert scim.delete_user_from_scim(local_u["id"]) is False
    assert users.get_user(local_u["id"])["active"] is True

    with pytest.raises(scim.ScimError, match="administrator"):
        scim.create_user_from_scim(
            {"userName": "scim_admin", "roles": [{"value": "administrator"}]}
        )

    scim_u = scim.create_user_from_scim({"userName": "scim_op", "roles": [{"value": "operator"}]})
    with pytest.raises(scim.ScimError, match="administrator"):
        scim.patch_user_from_scim(
            scim_u["id"],
            {
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [{"op": "replace", "path": "roles", "value": [{"value": "administrator"}]}],
            },
        )


# ---------------------------------------------------------------------------
# H1: SAML LogoutRequest decompression bomb rejected
# ---------------------------------------------------------------------------


def test_h1_saml_logout_decompression_bomb_rejected(monkeypatch):
    _ensure_saml_xml_deps(monkeypatch)
    # > 512 KiB uncompressed payload compressed with raw deflate (HTTP-Redirect binding)
    huge_payload = b"<LogoutRequest>" + (b"A" * (600 * 1024)) + b"</LogoutRequest>"
    comp = zlib.compressobj(level=9, wbits=-zlib.MAX_WBITS)
    deflated = comp.compress(huge_payload) + comp.flush()
    b64 = base64.b64encode(deflated).decode("ascii")
    with pytest.raises(saml_auth.SamlError, match="exceeds maximum"):
        saml_auth.process_logout_request(b64, {})


# ---------------------------------------------------------------------------
# H3: SSRF and scheme hardening on SIEM and OIDC discovery
# ---------------------------------------------------------------------------


def test_h3_ssrf_and_scheme_hardening():
    bad_urls = [
        "http://siem.example.com/ingest",
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
    ]
    for url in bad_urls:
        with pytest.raises(siem.SiemError):
            siem.test_siem({"webhook_url": url})
        with pytest.raises(oidc_auth.OidcError):
            oidc_auth.discover(url)


# ---------------------------------------------------------------------------
# H4: Crash-safe master key rotation
# ---------------------------------------------------------------------------


def test_h4_crash_safe_master_key_rotation():
    u = users.create_user("mfa_rot_user", "operator", password="rot-password-12345")
    secret, _ = enterprise_seal.enrol_totp(u["id"])
    users.set_secret("ldap_bind_pw", "bind-secret-value")
    users.set_secret("siem_webhook_secret", "webhook-secret-value")

    # Simulate crash after preparing master.key.new and encrypting with new_kek before commit
    new_kek, new_path = secrets_store.prepare_new_kek()
    assert new_path.exists()
    ct_under_new = secrets_store.encrypt_secret("ldap_bind_pw", "new_kek_secret", kek=new_kek)
    assert secrets_store.decrypt_secret("ldap_bind_pw", ct_under_new) == "new_kek_secret"
    new_path.unlink()

    # Full crash-safe rotation re-wraps PG config_secret rows while mfa.key-wrapped TOTP credentials stay intact
    count = users.rotate_secrets_master_key()
    assert count >= 2
    assert users.get_secret("ldap_bind_pw") == "bind-secret-value"
    assert users.get_secret("siem_webhook_secret") == "webhook-secret-value"
    from spoolwarden.enterprise import root_mfa
    # the next step's code: enrolment's confirm took this step's, and a step is never taken twice (replay)
    assert root_mfa.verify(u["id"], mfa.totp_code(secret, time.time() + 30)) is True


# ---------------------------------------------------------------------------
# M2: /api/auth/mfa/verify and /api/auth/change-password end-to-end
# ---------------------------------------------------------------------------


def test_m2_api_mfa_verify_and_change_password_routes(spoolman_url):
    _enable_enterprise_policy(mfa_enabled=True)
    u = users.create_user("api_mfa_user", "operator", password="initial-password-123")
    secret, _ = enterprise_seal.enrol_totp(u["id"])

    ac = _make_api_client(spoolman_url)
    r1 = ac.post(
        "/api/auth/login",
        json={"username": "api_mfa_user", "password": "initial-password-123"},
    )
    assert r1.status_code == 200
    assert r1.json()["mfa_required"] is True
    mfa_token = r1.json()["mfa_token"]

    r2 = ac.post(
        "/api/auth/mfa/verify",
        json={"mfa_token": mfa_token, "code": mfa.totp_code(secret)},
    )
    assert r2.status_code == 200
    tok = r2.json()["token"]

    r_pw = ac.post(
        "/api/auth/change-password",
        headers={"Authorization": f"Bearer {tok}"},
        json={"current_password": "initial-password-123", "new_password": "updated-password-456"},
    )
    assert r_pw.status_code == 200
    assert r_pw.json()["ok"] is True

    # New password works
    r3 = ac.post(
        "/api/auth/login",
        json={"username": "api_mfa_user", "password": "updated-password-456"},
    )
    assert r3.status_code == 200
    assert r3.json()["mfa_required"] is True


# ---------------------------------------------------------------------------
# M3: POST /api/events/web denied to viewer via RBAC
# ---------------------------------------------------------------------------


def test_m3_api_events_web_denied_to_viewer():
    assert rbac.route_permission("POST", "/api/events/web") == ("recent.intake", rbac.RW)
    assert rbac.allows("viewer", "recent.intake", rbac.RW) is False


# ---------------------------------------------------------------------------
# L2, L5, L6: Cert CA constraint, SIEM CRLF stripping, MFA recovery consistency
# ---------------------------------------------------------------------------


def _gen_ec_cert(cn: str, *, issuer_cert=None, issuer_key=None, ca: bool | None = None):
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    issuer_subj = issuer_cert.subject if issuer_cert is not None else subj
    sign_key = issuer_key if issuer_key is not None else key
    builder = (
        x509.CertificateBuilder()
        .subject_name(subj)
        .issuer_name(issuer_subj)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
    )
    if ca is not None:
        builder = builder.add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    cert = builder.sign(sign_key, hashes.SHA256())
    return key, cert


def test_l2_l5_l6_cert_ca_constraint_siem_crlf_and_mfa_recovery_consistency():
    # L2: Intermediate cert without BasicConstraints(ca=True) is rejected
    bad_inter_key, bad_inter_cert = _gen_ec_cert("not-a-ca", ca=False)
    leaf_key, leaf_cert = _gen_ec_cert("hub.local", issuer_cert=bad_inter_cert, issuer_key=bad_inter_key, ca=False)
    chain_pem = (
        leaf_cert.public_bytes(serialization.Encoding.PEM)
        + bad_inter_cert.public_bytes(serialization.Encoding.PEM)
    )
    leaf_key_pem = leaf_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    with pytest.raises(certs.CertError, match="not a CA"):
        certs.cert_upload(chain_pem, leaf_key_pem)

    from spoolwarden.enterprise.siem import formatters as siem_formatters
    # L5: siem_formatters._format_syslog strips \r\n
    syslog_line = siem_formatters._format_syslog(
        {"kind": "auth.login\r\nFAKE", "ts": "2026-01-01T00:00:00Z\r\n", "data": {"msg": "a\r\nb"}},
        "json",
    )
    assert "\r" not in syslog_line and "\n" not in syslog_line

    # L6: mfa_enroll_post recovery codes work in mfa_confirm_post + mfa_verify_post
    _enable_enterprise_policy(mfa_enabled=True)
    u = users.create_user("rec_user", "operator", password="recovery-password-123")
    tok, _ = enterprise_seal.mint_test_session(u, kind="browser", auth_method="local")
    sc = _make_setup_client()
    sc.cookies.set("__Host-fk_session", tok)
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    r_enr = sc.post("/setup/api/auth/mfa/enroll", headers=origin_hdr, json={"enrol_code": mfa.issue_enrol_code(u["id"])[0]})
    assert r_enr.status_code == 200
    secret = r_enr.json()["secret"]
    rec_codes = r_enr.json()["recovery_codes"]
    assert len(rec_codes) >= 1

    r_conf = sc.post(
        "/setup/api/auth/mfa/confirm",
        headers=origin_hdr,
        json={"code": mfa.totp_code(secret)},
    )
    assert r_conf.status_code == 200

    # Verify the returned recovery code works in a subsequent login + mfa_verify_post
    sc2 = _make_setup_client()
    r_l = sc2.post(
        "/auth/login",
        headers=origin_hdr,
        json={"username": "rec_user", "password": "recovery-password-123"},
    )
    assert r_l.status_code == 200
    mfa_tok = r_l.json()["mfa_token"]
    r_v = sc2.post(
        "/auth/mfa/verify",
        headers=origin_hdr,
        json={"mfa_token": mfa_tok, "recovery_code": rec_codes[0]},
    )
    assert r_v.status_code == 200
    assert r_v.json()["ok"] is True


# ---------------------------------------------------------------------------
# Round 2 CISO regression tests
# ---------------------------------------------------------------------------


def test_round2_c1_key_0640_mtls_ca_and_sa_state_usage():
    _, ca_cert = _gen_ec_cert("round2-mtls-ca", ca=True)
    ca_pem_bytes = ca_cert.public_bytes(serialization.Encoding.PEM)
    ca_pem_str = ca_pem_bytes.decode("utf-8")

    certs.cert_ca_bundle(ca_pem_bytes)
    mtls_path = config.paths().etc / "enterprise" / "mtls_ca.pem"
    assert mtls_path.is_file()
    assert mtls_path.read_text(encoding="utf-8").strip() == ca_pem_str.strip()

    ctx = certs.mtls_ssl_context(ca_pem_str)
    assert ctx is not None
    assert ctx.verify_mode == ssl.CERT_REQUIRED

    raw_tok, sa = service_accounts.create_service_account("round2-ci", "operator")
    assert not (config.paths().etc / "enterprise" / "service_accounts.xml").exists()

    ident = service_accounts.verify_token(raw_tok)
    assert ident is not None
    assert ident["id"] == sa["id"]
    assert not (config.paths().state / "enterprise" / "sa_usage.xml").exists()

    listed = service_accounts.list_service_accounts()
    matched = next(a for a in listed if a["id"] == sa["id"])
    assert matched["last_used_at"] != ""


def test_round2_c2_setup_helper_accepts_enterprise_session():
    _enable_enterprise_policy()
    users.create_user("helper_admin", "administrator", password="helper-password-123")
    # F-002 / I15: only a root-minted AAL-2 session reaches root helper operations
    tok, _ = enterprise_seal.seal_local_browser_session("helper_admin", "helper-password-123")

    assert helper_access._access({"op": "enterprise_get", "enterprise_session": tok}) is None


def test_round2_c3_intake_rbac_and_set_toggles_escalation_blocked():
    assert rbac.route_permission("POST", "/intake/api/printers/1/command") == ("printers.control", rbac.RW)
    assert rbac.route_permission("GET", "/setup/api/activity") == ("analytics.view", rbac.RO)

    _enable_enterprise_policy()
    rbac.create_role("toggles_mgr", "Toggles Manager", {}, {"enterprise.toggles": rbac.RW})
    u = users.create_user("delegated_mgr", "toggles_mgr", password="delegated-password-123")
    tok, _ = enterprise_seal.mint_test_session(u, kind="browser", auth_method="local")

    sc = _make_setup_client()
    sc.cookies.set("__Host-fk_session", tok)
    r = sc.post(
        "/setup/api/enterprise/toggles",
        headers={"Origin": "https://workshop-hub:8710"},
        json={"toggles": {"rbac": False}},
    )
    assert r.status_code == 403


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_int(val: int) -> str:
    length = max(1, (val.bit_length() + 7) // 8)
    return _b64url(val.to_bytes(length, "big"))


def test_round2_c4_upsert_external_user_no_username_rebind_and_oidc_email_verified(monkeypatch):
    # a federated record is keyed on its issuer and subject: name the issuer, as an OIDC sign-in always has one
    idp = "https://idp.example.com"
    # the store accepts a federated record only for the issuer the policy's source names (api.user_upsert_federated)
    pol = policy.load_policy()
    pol["oidc"]["issuer_url"] = idp
    policy.save_policy(pol)
    orig = users.upsert_external_user("oidc", "sub-alice", "alice", "viewer", issuer=idp, subject="sub-alice")
    with pytest.raises(users.UserError):
        users.upsert_external_user("oidc", "sub-attacker", "alice", "viewer", issuer=idp, subject="sub-attacker")
    assert users.get_user(orig["id"])["external_id"] == users.federated_external_id(idp, "sub-alice")

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": "k1",
        "use": "sig",
        "alg": "RS256",
        "n": _b64url_int(pub_nums.n),
        "e": _b64url_int(pub_nums.e),
    }
    cfg = {
        "client_id": "client-1",
        "issuer_url": "https://idp.example.com",
        "authorization_endpoint": "https://idp.example.com/auth",
        "token_endpoint": "https://idp.example.com/token",
        "jwks_uri": "https://idp.example.com/jwks",
    }
    _, flow = oidc_auth.build_auth_url(
        cfg,
        "https://workshop-hub:8710/auth/oidc/callback",
        discovery={"authorization_endpoint": cfg["authorization_endpoint"]},
    )

    now = int(time.time())
    header_b64 = _b64url(json.dumps({"alg": "RS256", "typ": "JWT", "kid": "k1"}).encode("utf-8"))
    payload_b64 = _b64url(
        json.dumps(
            {
                "iss": "https://idp.example.com",
                "aud": "client-1",
                "sub": "sub-unverified-1",
                "iat": now,
                "exp": now + 300,
                "nonce": flow["nonce"],
                "email": "alice@example.com",
                "email_verified": False,
            }
        ).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = priv.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    id_token = f"{header_b64}.{payload_b64}.{_b64url(sig)}"

    monkeypatch.setattr(oidc_auth, "_fetch_json", lambda *args, **kwargs: {"id_token": id_token})
    res = oidc_auth.exchange_and_verify(
        "auth-code-1",
        flow["state"],
        cfg,
        jwks_override={"keys": [jwk]},
    )
    assert res["username"] == "sub-unverified-1"
    assert res["username"] != "alice@example.com"


def test_round2_h1_h3_h4_m1_m3_fixes(monkeypatch):
    # H1: saml_acs returns 401 without consuming InResponseTo when _SSO_NONCE_COOKIE is missing
    _enable_enterprise_policy(saml_sso=True)
    req_id = "id_round2_saml_req_1"
    saml_auth._record_request_id(req_id, time.time())
    sc = _make_setup_client()
    r_saml = sc.post(
        "/auth/saml/acs",
        data={
            "SAMLResponse": base64.b64encode(b"<samlp:Response/>").decode("ascii"),
            "RelayState": "",
        },
    )
    assert r_saml.status_code == 401
    assert saml_auth._consume_request_id(req_id, time.time()) is True

    # H3: client_login rejects Sec-Fetch-Site: cross-site with 403
    r_pkce = sc.get(
        "/auth/client-login?redirect_uri=http://127.0.0.1:9999/cb&code_challenge=abc",
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert r_pkce.status_code == 403

    # H4: policy._normalize_policy rejects "0.0.0.0/0" in network.trusted_proxies
    with pytest.raises(policy.PolicyError, match="Wildcard"):
        policy._normalize_policy({"network": {"trusted_proxies": ["0.0.0.0/0"]}})

    # M1: scim rejects assigning a custom role with system: RW (ScimError)
    rbac.create_role("sys_admin_like", "Sys Admin Like", {}, {"system.settings": rbac.RW})
    with pytest.raises(scim.ScimError, match="privileged"):
        scim.create_user_from_scim({"userName": "scim_sys", "roles": [{"value": "sys_admin_like"}]})

    # M3: ldap_auth rejects cleartext ldap:// without starttls=True on non-loopback host (LdapError)
    monkeypatch.setattr(ldap_auth, "_import_ldap3", lambda: (types.SimpleNamespace(), Exception))
    with pytest.raises(ldap_auth.LdapError, match="LDAPS or StartTLS"):
        ldap_auth.test_connection({"url": "ldap://ldap.example.com:389", "starttls": False})


def test_round8_secrets_decrypt_readonly_lock(monkeypatch):
    enc = secrets_store.encrypt_secret("k1", "super-secret-value")
    real_open = os.open

    def _ro_open(path, flags, *args, **kwargs):
        if str(path).endswith("master.lock") and (flags & (os.O_RDWR | os.O_WRONLY | os.O_CREAT)):
            raise PermissionError(13, "read-only lock")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _ro_open)
    assert secrets_store.decrypt_secret("k1", enc) == "super-secret-value"


def test_round8_events_and_activity_csv_strip_audit_for_non_audit_callers(spoolman_url, monkeypatch):
    _enable_enterprise_policy()
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())
    event_sink.emit("spool.added", {"type": "spool", "id": "1"}, {"spool": "S-1"})
    event_sink.emit("auth.login_failed", {"type": "hub", "id": "auth"}, {"username": "x"})
    event_sink.emit("enterprise.policy_changed", {"type": "hub", "id": "pol"}, {"setting": "rbac", "state": "on"})
    event_sink.emit(
        "cert.expiring",
        {"type": "cert", "id": "hub"},
        {"subject": "hub", "expires": "2027-01-01T00:00:00Z", "days_left": 5, "fingerprint": "aa:bb"},
    )

    op = users.create_user("op_events", "operator", password="correct-horse-battery-1")
    op_tok, _ = enterprise_seal.mint_test_session(op)
    # a phone paired before multi-user login is refused by default since F-005; allowed here with a role that reads
    # events and exports, to show what it reads is stripped of audit kinds like a user's
    pol = policy.load_policy()
    pol["toggles"]["allow_legacy_device_tokens"] = True
    pol["devices"]["legacy_role"] = "operator"
    policy.save_policy(pol)
    legacy_tok = pairing.issue("phone").token

    ac = _make_api_client(spoolman_url)
    for tok in (op_tok, legacy_tok):
        hdr = {"Authorization": f"Bearer {tok}"}
        r_ev = ac.get("/api/events", headers=hdr)
        assert r_ev.status_code == 200
        kinds = [e.get("kind", "") for e in r_ev.json().get("events", [])]
        assert "spool.added" in kinds
        assert not any(k.startswith(("auth.", "enterprise.", "cert.")) for k in kinds)

        r_csv = ac.get("/api/export/activity.csv", headers=hdr)
        assert r_csv.status_code == 200
        assert "spool.added" in r_csv.text
        assert "auth.login_failed" not in r_csv.text
        assert "enterprise.policy_changed" not in r_csv.text
        assert "cert.expiring" not in r_csv.text


def test_round8_validate_session_permission_error_and_scim_downgrade_revoke(monkeypatch):
    _enable_enterprise_policy(mfa_enabled=True, mfa_require_all_local=True)
    u = users.create_user("bob_mfa", "operator", password="correct-horse-battery-1")
    enterprise_seal.enrol_totp(u["id"])
    tok, _ = enterprise_seal.mint_test_session(u, mfa_enrolled=True, mfa_satisfied=True)   # an MFA sign-in (F-064)

    def _deny_get_user(_uid):
        raise PermissionError(13, "denied")

    with monkeypatch.context() as mp:
        mp.setattr(users, "get_user", _deny_get_user)
        sess = sessions.validate_session(tok)
        assert sess is not None
        assert sess.get("mfa_enrolled") is True
        assert not sess.get("mfa_enroll_required")

    scim_uname = f"scim_bob_{uuid.uuid4().hex[:6]}"
    su = scim.create_user_from_scim({"userName": scim_uname, "roles": [{"value": "operator"}]})
    stok, _ = enterprise_seal.mint_test_session(su)
    assert sessions.validate_session(stok) is not None
    scim.patch_user_from_scim(su["id"], {"userName": scim_uname, "roles": [{"value": "viewer"}]})
    assert sessions.validate_session(stok) is None


def test_round8_mfa_disable_single_verification():
    _enable_enterprise_policy(mfa_enabled=False, mfa_require_all_local=False, mfa_require_admins=False)
    u = users.create_user("dana_mfa", "operator", password="correct-horse-battery-1")
    secret, rec_codes = enterprise_seal.enrol_totp(u["id"])
    tok, _ = enterprise_seal.seal_local_browser_session(
        "dana_mfa", "correct-horse-battery-1", totp_secret=secret,
    )

    sc = _make_setup_client()
    sc.cookies.set("__Host-fk_session", tok)
    r = sc.post(
        "/setup/api/auth/mfa/disable",
        headers={"Origin": "https://workshop-hub:8710"},
        json={"code": rec_codes[0], "password": "correct-horse-battery-1"},
    )
    assert r.status_code == 200
    assert users.get_user(u["id"])["mfa_enabled"] is False


def _pending_totp(user_id: str):
    """The user's unexpired pending authenticator, or None (`identity.credential` in state 'pending')."""
    from spoolwarden.enterprise.store import get as get_store
    from spoolwarden.enterprise.store.repos import credentials as cred_repos
    with get_store("helper").write.helper() as tx:
        return cred_repos.get_pending_totp(tx, user_id)


def test_round8_mfa_confirm_clears_pending_after_five_failures(spoolman_url):
    _enable_enterprise_policy()
    u = users.create_user("carol_mfa", "operator", password="correct-horse-battery-1")
    tok, _ = enterprise_seal.mint_test_session(u)
    hdr = {"Authorization": f"Bearer {tok}"}

    ac = _make_api_client(spoolman_url)
    r_enroll = ac.post("/api/auth/mfa/enroll", headers=hdr, json={"enrol_code": mfa.issue_enrol_code(u["id"])[0]})
    assert r_enroll.status_code == 200
    secret = r_enroll.json()["secret"]
    bad_code = "000000" if mfa.totp_code(secret) != "000000" else "999999"

    for _ in range(5):
        r_bad = ac.post("/api/auth/mfa/confirm", headers=hdr, json={"code": bad_code})
        assert r_bad.status_code == 400
        assert r_bad.json()["error"] == "invalid_mfa_code"

    assert _pending_totp(u["id"]) is None
    r_after = ac.post("/api/auth/mfa/confirm", headers=hdr, json={"code": bad_code})
    assert r_after.status_code == 400


def test_round8_admin_only_routes_reject_non_admin_with_rbac_off():
    _enable_enterprise_policy(rbac=False)
    u = users.create_user("op_no_rbac", "operator", password="correct-horse-battery-1")
    tok, _ = enterprise_seal.mint_test_session(u)

    sc = _make_setup_client()
    sc.cookies.set("__Host-fk_session", tok)
    hdr = {"Origin": "https://workshop-hub:8710"}
    for path, payload in (
        ("/setup/api/enterprise/saml/sp-key", {}),
        ("/setup/api/enterprise/siem", {"enabled": True}),
        ("/setup/api/enterprise/acme", {"enabled": True}),
        ("/setup/api/enterprise/network", {"trusted_proxies": []}),
    ):
        r = sc.post(path, headers=hdr, json=payload)
        assert r.status_code == 403


# ---------------------------------------------------------------------------
# Round 9: Blind CISO audit regression tests
# ---------------------------------------------------------------------------


def test_round9_multiuser_login_enforces_rbac_when_rbac_toggle_off(spoolman_url):
    _enable_enterprise_policy(multiuser_login=True, rbac=False)
    sc = _make_setup_client()
    ac = _make_api_client(spoolman_url)
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    for role in ("viewer", "sync"):
        u = users.create_user(f"u_{role}_r9", role, password="correct-horse-battery-1")
        tok, _ = enterprise_seal.mint_test_session(u)
        sc.cookies.set("__Host-fk_session", tok)
        assert sc.post("/setup/api/modules", headers=origin_hdr, json={}).status_code == 403
        assert sc.post("/setup/api/pair", headers=origin_hdr, json={}).status_code == 403
        assert ac.post("/api/intake/add", headers={"Authorization": f"Bearer {tok}"}, json={}).status_code == 403


def test_round9_custom_admin_role_allowlist_and_mfa_require_admins(spoolman_url):
    pol = _enable_enterprise_policy(mfa_require_admins=True)
    pol["network"]["admin_allowlist"] = ["10.99.0.0/24"]
    policy.save_policy(pol)

    rbac.create_role("user_admin_r9", "User Admin", {}, {"enterprise.users": rbac.RW})
    users.create_user("custom_adm_r9", "user_admin_r9", password="correct-horse-battery-1")

    ac = _make_api_client(spoolman_url)
    r_denied = ac.post("/api/auth/login", json={"username": "custom_adm_r9", "password": "correct-horse-battery-1"})
    assert r_denied.status_code == 401  # a refused address gets a wrong password's answer (F-030)

    pol["network"]["admin_allowlist"] = ["127.0.0.1/32"]
    policy.save_policy(pol)
    r_ok = ac.post("/api/auth/login", json={"username": "custom_adm_r9", "password": "correct-horse-battery-1"})
    assert r_ok.status_code == 200
    assert r_ok.json()["mfa_enroll_required"] is True


def test_round9_setup_mfa_confirm_invalidates_pending_after_five_failures():
    _enable_enterprise_policy()
    u = users.create_user("setup_mfa_r9", "operator", password="correct-horse-battery-1")
    tok, _ = enterprise_seal.mint_test_session(u)

    sc = _make_setup_client()
    sc.cookies.set("__Host-fk_session", tok)
    hdr = {"Origin": "https://workshop-hub:8710"}
    r_enroll = sc.post("/setup/api/auth/mfa/enroll", headers=hdr, json={"enrol_code": mfa.issue_enrol_code(u["id"])[0]})
    assert r_enroll.status_code == 200
    secret = r_enroll.json()["secret"]
    bad_code = "000000" if mfa.totp_code(secret) != "000000" else "999999"

    for _ in range(5):
        r_bad = sc.post("/setup/api/auth/mfa/confirm", headers=hdr, json={"code": bad_code})
        assert r_bad.status_code == 400

    assert _pending_totp(u["id"]) is None
    assert sc.post("/setup/api/auth/mfa/confirm", headers=hdr, json={"code": bad_code}).status_code == 400


def test_round9_validate_session_returns_none_for_deleted_user():
    _enable_enterprise_policy()
    u = users.create_user("del_user_r9", "operator", password="correct-horse-battery-1")
    tok, _ = enterprise_seal.mint_test_session(u)
    assert sessions.validate_session(tok) is not None
    users.delete_user(u["id"])
    assert sessions.validate_session(tok) is None


def test_round9_ssrf_blocks_cgnat_and_ipv4_mapped_ipv6():
    from spoolwarden.enterprise.siem import transport as siem_transport
    for host in ("100.64.0.1", "[::ffff:100.64.0.1]"):
        with pytest.raises(oidc_auth.OidcError):
            oidc_auth._resolve_and_pin_ip(f"https://{host}/", allow_private_ip=False)
        with pytest.raises(siem.SiemError):
            siem_transport._validate_webhook_url(f"https://{host}/hook", allow_private_ip=False)
        with pytest.raises(acme_client.AcmeError):
            acme_client._validate_acme_url(f"https://{host}/dir", allow_private_ip=False)


def test_round9_rbac_route_mappings():
    assert rbac.route_permission("POST", "/setup/api/webapp") == ("system.settings", rbac.RW)
    for path in (
        "/setup/api/events",
        "/setup/api/storage-use",
        "/setup/api/intake/history",
        "/setup/api/firmware",
    ):
        assert rbac.route_permission("GET", path) is not None


def test_round9_acme_install_cert_sends_no_key_and_no_mac(monkeypatch):
    # F-035: the HMAC over cert + key with the service-readable master key is gone; the helper keeps the key
    # (op acme_csr) and takes only the certificate (op acme_install), see test_enterprise_fix_g2_helper.py
    sent: list[dict] = []
    monkeypatch.setattr(scheduler, "_ask_helper", lambda req: sent.append(dict(req)) or {"ok": True, "csr": "CSR"})
    monkeypatch.setattr(scheduler.certs, "cert_info", lambda: {"days_left": 1})
    monkeypatch.setattr(scheduler.acme_client, "renew_if_needed",
                        lambda cfg, ca_pem="", *, install=True, csr_pem=None: {"cert_pem": "CERT", "key_pem": None})
    pol = policy.load_policy()
    pol["toggles"]["acme_enabled"] = True
    pol["acme"].update({"directory_url": "https://acme.example.test/directory", "domains": ["hub.example.test"]})
    assert scheduler._check_acme_renewal(pol) is True
    assert [r["op"] for r in sent] == ["acme_csr", "acme_install"]
    assert all("key" not in r and "acme_internal_mac" not in r for r in sent)


def test_round10_setup_events_strips_audit_for_viewer_and_operator(monkeypatch):
    _enable_enterprise_policy()
    monkeypatch.setattr(event_sink, "_sink", event_sink.StoreSink())
    event_sink.emit("spool.added", {"type": "spool", "id": "1"}, {"spool": "S-1"})
    event_sink.emit("auth.login_failed", {"type": "hub", "id": "auth"}, {"username": "x"})
    event_sink.emit("enterprise.policy_changed", {"type": "hub", "id": "pol"}, {"setting": "rbac", "state": "on"})
    event_sink.emit(
        "cert.expiring",
        {"type": "cert", "id": "hub"},
        {"subject": "hub", "expires": "2027-01-01T00:00:00Z", "days_left": 5, "fingerprint": "aa:bb"},
    )

    sc = _make_setup_client()
    for uname, role in (("viewer_r10", "viewer"), ("op_r10", "operator")):
        u = users.create_user(uname, role, password="correct-horse-battery-1")
        tok, _ = enterprise_seal.mint_test_session(u)
        sc.cookies.set("__Host-fk_session", tok)
        r = sc.get("/setup/api/events?kinds=auth.,enterprise.,cert.")
        assert r.status_code == 200
        kinds = [e.get("kind", "") for e in r.json().get("events", [])]
        assert not any(k.startswith(("auth.", "enterprise.", "cert.")) for k in kinds)


def test_round10_intake_label_svg_rbac_and_sync_denied():
    assert rbac.route_permission("GET", "/intake/api/spools/1/label.svg") == ("spools.labels", rbac.RO)
    assert rbac.allows("sync", "spools.labels", rbac.RO) is False


def test_round10_change_password_and_mfa_enroll_lockout(spoolman_url):
    pol = _enable_enterprise_policy()
    pol["password"]["lock_max"] = 5
    pol["password"]["ip_rate_max"] = 50
    policy.save_policy(pol)

    u_pw = users.create_user("pw_lock_r10", "operator", password="correct-horse-battery-1")
    tok_pw, _ = enterprise_seal.mint_test_session(u_pw)
    sc = _make_setup_client()
    sc.cookies.set("__Host-fk_session", tok_pw)
    origin_hdr = {"Origin": "https://workshop-hub:8710"}
    for _ in range(5):
        r = sc.post(
            "/setup/api/auth/change-password",
            headers=origin_hdr,
            json={"current_password": "wrong-password-1234", "new_password": "new-horse-battery-2"},
        )
        assert r.status_code == 401
    r_locked = sc.post(
        "/setup/api/auth/change-password",
        headers=origin_hdr,
        json={"current_password": "correct-horse-battery-1", "new_password": "new-horse-battery-2"},
    )
    assert r_locked.status_code == 429

    u_mfa = users.create_user("mfa_lock_r10", "operator", password="correct-horse-battery-1")
    secret, _ = enterprise_seal.enrol_totp(u_mfa["id"])
    tok_mfa, _ = enterprise_seal.mint_test_session(
        u_mfa, kind="client", auth_method="local", mfa_enrolled=True, mfa_satisfied=True,
    )   # an MFA sign-in (F-064)
    ac = _make_api_client(spoolman_url)
    auth_hdr = {"Authorization": f"Bearer {tok_mfa}"}
    bad_code = "000000" if mfa.totp_code(secret) != "000000" else "999999"
    for _ in range(5):
        r = ac.post("/api/auth/mfa/enroll", headers=auth_hdr, json={"current_code": bad_code})
        assert r.status_code == 403
    r_mfa_locked = ac.post("/api/auth/mfa/enroll", headers=auth_hdr, json={"current_code": mfa.totp_code(secret)})
    assert r_mfa_locked.status_code == 429


def test_round10_apply_enterprise_egress_toggles_uses_siem_forwarding():
    assert "siem_forwarding" in apply._ENTERPRISE_EGRESS_TOGGLES
    assert "siem_enabled" not in apply._ENTERPRISE_EGRESS_TOGGLES


# ---------------------------------------------------------------------------
# Round 11: Blind CISO audit regression tests
# ---------------------------------------------------------------------------


def _make_real_helper_setup_client():
    page = setup_page.SetupPage(helper=setup_helper.handle, hosts=lambda: {"workshop-hub"})
    return TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")


def test_round11_sso_mgr_and_backup_mgr_admin_gates():
    _enable_enterprise_policy(multiuser_login=True, rbac=True)
    rbac.create_role(
        "sso_mgr",
        "SSO Manager",
        sections={"system": rbac.NA},
        functions={"enterprise.sso": rbac.RW},
    )
    u_sso = users.create_user("sso_mgr_r11", "sso_mgr", password="correct-horse-battery-1")
    tok_sso, _ = enterprise_seal.mint_test_session(u_sso, kind="browser", auth_method="local")

    sc = _make_real_helper_setup_client()
    sc.cookies.set("__Host-fk_session", tok_sso)
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    assert sc.post("/setup/api/enterprise/ldap", headers=origin_hdr, json={"bind_password": "secret"}).status_code == 403
    assert sc.post("/setup/api/enterprise/ldap", headers=origin_hdr, json={"base_dn": "dc=example,dc=com"}).status_code == 403
    assert sc.post("/setup/api/enterprise/oidc", headers=origin_hdr, json={"client_secret": "secret"}).status_code == 403
    assert sc.post("/setup/api/enterprise/oidc", headers=origin_hdr, json={"redirect_uri": "https://workshop-hub:8710/auth/oidc/callback"}).status_code == 403
    assert sc.post("/setup/api/enterprise/saml", headers=origin_hdr, json={"idp_entity_id": "https://idp.example.com/entity"}).status_code == 403

    helper_res = setup_helper.handle({
        "op": "enterprise_secret_set",
        "enterprise_session": tok_sso,
        "name": "ldap_bind_pw",
        "value": "secret",
    })
    assert helper_res["ok"] is False and helper_res["status"] == 403

    _enable_enterprise_policy(multiuser_login=True, rbac=False)
    rbac.create_role(
        "backup_mgr",
        "Backup Manager",
        sections={"system": rbac.NA},
        functions={"system.backups": rbac.RW},
    )
    u_bak = users.create_user("backup_mgr_r11", "backup_mgr", password="correct-horse-battery-1")
    tok_bak, _ = enterprise_seal.mint_test_session(u_bak, kind="browser", auth_method="local")
    sc.cookies.set("__Host-fk_session", tok_bak)
    assert sc.post("/setup/api/modules", headers=origin_hdr, json={}).status_code == 403


def test_round11_saml_idp_cert_rotation_replaces_and_clears_idp_certs_pem():
    pol = _enable_enterprise_policy(saml_sso=True)
    old_cert = "-----BEGIN CERTIFICATE-----\nOLD_CERT_DATA\n-----END CERTIFICATE-----"
    new_cert = "-----BEGIN CERTIFICATE-----\nNEW_CERT_DATA\n-----END CERTIFICATE-----"
    pol["saml"]["idp_cert_pem"] = old_cert
    pol["saml"]["idp_certs_pem"] = [old_cert]
    pol["saml"]["idp_entity_id"] = "https://idp.example.com/metadata"
    policy.save_policy(pol)

    users.create_user("admin_saml_r11", "administrator", password="correct-horse-battery-1")
    # F-002 / I15: a root operation takes only a root-minted AAL-2 session
    tok_admin, _ = enterprise_seal.seal_local_browser_session("admin_saml_r11", "correct-horse-battery-1")
    sc = _make_real_helper_setup_client()
    sc.cookies.set("__Host-fk_session", tok_admin)
    origin_hdr = {"Origin": "https://workshop-hub:8710"}

    r_rot = sc.post("/setup/api/enterprise/saml", headers=origin_hdr, json={"idp_cert_pem": new_cert})
    assert r_rot.status_code == 200
    certs_after = saml_auth._idp_certs(policy.load_policy()["saml"])
    assert new_cert in certs_after and old_cert not in certs_after

    r_clr = sc.post("/setup/api/enterprise/saml", headers=origin_hdr, json={"idp_cert_pem": ""})
    assert r_clr.status_code == 200
    assert saml_auth._idp_certs(policy.load_policy()["saml"]) == []


def test_round11_api_mfa_verify_uses_shared_mfa_challenge_lock(spoolman_url):
    assert not hasattr(api, "_MFA_CHALLENGE_LOCK")
    _enable_enterprise_policy(mfa_enabled=True)
    u = users.create_user("api_mfa_r11", "operator", password="initial-password-123")
    secret, _ = enterprise_seal.enrol_totp(u["id"])

    ac = _make_api_client(spoolman_url)
    r1 = ac.post("/api/auth/login", json={"username": "api_mfa_r11", "password": "initial-password-123"})
    assert r1.status_code == 200
    mfa_token = r1.json()["mfa_token"]

    r2 = ac.post("/api/auth/mfa/verify", json={"mfa_token": mfa_token, "code": mfa.totp_code(secret)})
    assert r2.status_code == 200
    # Atomic PG consumption of auth.signin_pending rejects replay of the same pending token
    r_replay = ac.post("/api/auth/mfa/verify", json={"mfa_token": mfa_token, "code": mfa.totp_code(secret)})
    assert r_replay.status_code == 401


# ---------------------------------------------------------------------------
# Round 12: Blind CISO audit regression tests
# ---------------------------------------------------------------------------


def test_round12_safe_redirect_uri_rejects_backslash_and_userinfo():
    from spoolwarden.setup_console import enterprise as enterprise_tab

    assert enterprise_tab._safe_redirect_uri("http://evil.com\\@127.0.0.1:8080/cb") is False
    assert enterprise_tab._safe_redirect_uri("http://user@127.0.0.1:8080/cb") is False
    assert enterprise_tab._safe_redirect_uri("http://127.0.0.1:8080/cb") is True
    assert enterprise_tab._safe_redirect_uri("http://localhost:9000/callback") is True


def test_round12_intake_rbac_enforced_when_multiuser_on_rbac_off():
    from spoolwarden.web import intake

    _enable_enterprise_policy(multiuser_login=True, rbac=False)
    u_view = users.create_user("viewer_intake_r12", "viewer", password="correct-horse-battery-1")
    tok_view, _ = enterprise_seal.mint_test_session(u_view, kind="browser", auth_method="local")

    assert intake.IntakeApp._rbac_denied({"role": "viewer"}, "POST", "/intake/api/add") is True

    class _StubTools:
        def cfg(self):
            return config.load()

    app = Starlette(routes=intake.IntakeApp(
        _StubTools(),
        public_url=None,
        lan_cidrs=["127.0.0.0/8"],
        push=False,
        host_ok=lambda _r: True,
    ).routes())
    ic = TestClient(app, client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")
    ic.cookies.set("__Host-fk_session", tok_view)
    r = ic.post("/intake/api/add", headers={"Origin": "https://workshop-hub:8710"}, json={})
    assert r.status_code == 403


@pytest.mark.parametrize("rbac_on", [False, True])
def test_x0245_signed_in_role_checks_match_for_intake_history_and_helper(rbac_on, fake_inventory, monkeypatch):
    from spoolwarden import setup_code
    from spoolwarden.helper import _jobs
    from spoolwarden.web import intake

    def idle_units(action, *_):
        assert action in {"list-units", "list-jobs", "show"}
        return "inactive\n" if action == "show" else ""

    monkeypatch.setattr(_jobs, "_asked", idle_units)
    _enable_enterprise_policy(multiuser_login=True, rbac=rbac_on)
    rbac.create_role("settings_delegate", "Settings Delegate", {}, {"system.settings": rbac.RW})
    operator = users.create_user("x0245_operator", "operator", password="Pq2-harbor-maple-73")
    no_history = users.create_user("x0245_sync", "sync", password="Pq2-harbor-maple-73")
    delegate = users.create_user("x0245_delegate", "settings_delegate", password="Pq2-harbor-maple-73")
    enterprise_seal.enrol_totp(delegate["id"])
    delegate_token, _ = enterprise_seal.mint_test_session(delegate, seal=True)
    operator_token, _ = enterprise_seal.mint_test_session(operator)
    no_history_token, _ = enterprise_seal.mint_test_session(no_history)
    setup_code.write("13572468")
    policy.set_setup_code_fallback_break_glass(True)

    class Tools:
        def cfg(self):
            return config.load()

    web_app = Starlette(routes=intake.IntakeApp(
        Tools(), public_url=None, lan_cidrs=["127.0.0.0/8"], push=False, host_ok=lambda _r: True,
    ).routes())
    web = TestClient(web_app, client=("127.0.0.1", 1234), base_url="https://workshop-hub:8710")
    setup = _make_real_helper_setup_client()
    kit = _make_api_client(fake_inventory)
    for token, status in ((operator_token, 200), (no_history_token, 403)):
        setup.cookies.set(sessions.SESSION_COOKIE, token)
        web.cookies.set(sessions.SESSION_COOKIE, token)
        assert setup.get("/setup/api/intake/history").status_code == status
        assert kit.get("/api/intake/history", headers={"Authorization": "Bearer " + token}).status_code == status
        assert web.get("/intake/api/history").status_code == status

    origin = {"Origin": "https://workshop-hub:8710"}
    route = "/setup/api/settings/general"
    setup.cookies.set(sessions.SESSION_COOKIE, delegate_token)
    reply = setup.post(route, headers=origin, json={"key": "server_name", "value": "Delegated Workshop"})
    assert reply.status_code == 200, reply.text
    assert config.load()["server_name"] == "Delegated Workshop"
    setup.cookies.set(sessions.SESSION_COOKIE, no_history_token)
    body = {"key": "server_name", "value": "Forbidden Workshop", "code": "13572468"}
    assert setup.post(route, headers=origin, json=body).status_code == 403
    root_reply = setup_helper.handle({
        **body, "op": "general", "enterprise_session": no_history_token, "client": "loopback",
    })
    assert root_reply["status"] == 403 and not root_reply.get("ok")
    assert config.load()["server_name"] == "Delegated Workshop"


def test_x0245_rbac_off_jobs_and_ldap_sync_use_mapped_delegation(monkeypatch):
    _enable_enterprise_policy(multiuser_login=True, rbac=False)
    rbac.create_role("jobs_sso_delegate", "Jobs and SSO Delegate", {},
                     {"system.backups": rbac.RW, "enterprise.sso": rbac.RW})
    delegate = users.create_user("x0245_jobs_sso", "jobs_sso_delegate", password="Pq2-harbor-maple-73")
    viewer = users.create_user("x0245_jobs_viewer", "viewer", password="Pq2-harbor-maple-73")
    delegate_token, _ = enterprise_seal.mint_test_session(delegate, aal=2)
    viewer_token, _ = enterprise_seal.mint_test_session(viewer, aal=2)
    helper_calls = []
    def helper_call(req):
        helper_calls.append(req["op"])
        return {"ok": True}
    def ldap_check(pol, *, credential):
        raise setup_page.Refused(409, "LDAP fixture reached the directory preflight")
    monkeypatch.setattr(scheduler, "ldap_sync_check", ldap_check)
    page = setup_page.SetupPage(helper=helper_call, hosts=lambda: {"workshop-hub"})
    setup = TestClient(Starlette(routes=page.routes()), client=("127.0.0.1", 1234),
                       base_url="https://workshop-hub:8710")
    headers = {"Origin": "https://workshop-hub:8710"}
    setup.cookies.set(sessions.SESSION_COOKIE, viewer_token)
    assert setup.post("/setup/api/job", headers=headers, json={"name": "backup"}).status_code == 403
    assert setup.post("/setup/api/enterprise/ldap/sync", headers=headers, json={}).status_code == 403
    assert helper_calls == []
    setup.cookies.set(sessions.SESSION_COOKIE, delegate_token)
    assert setup.post("/setup/api/job", headers=headers, json={"name": "backup"}).status_code == 200
    assert helper_calls == ["job"]
    ldap = setup.post("/setup/api/enterprise/ldap/sync", headers=headers, json={})
    assert ldap.status_code == 409 and "directory preflight" in ldap.json()["error"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows: no owners; the lock is taken without safe_fs or the "
                                                    "owner table (perms.apply runs on POSIX only)")
def test_round12_locked_file_chowns_state_lock_when_root(monkeypatch):
    from spoolwarden import perms, safe_fs
    seen = []
    monkeypatch.setattr(perms, "apply", lambda key, fd: seen.append(key))     # the owner table decides (P2)
    spool_dir = config.paths().state / "enterprise" / "audit-spool"
    fd = safe_fs.open_dir_of(
        spool_dir,
        create=True,
        on_made=lambda made_fd, _p: perms.apply("state/enterprise/audit-spool", made_fd),
    )
    os.close(fd)
    assert "state/enterprise/audit-spool" in seen
    assert perms.get("state/enterprise/audit-spool").owner == config.KIT_USER


def test_round12_setup_state_redacts_ungranted_sections_when_rbac_off_and_allowlist_paths():
    pol = _enable_enterprise_policy(multiuser_login=True, rbac=False)
    cfg = config.load()
    cfg["web"] = {"public_url": "https://hub.example.com"}
    cfg["station"] = {"url": "http://192.168.1.50:8711"}
    config.save(cfg)

    u_view = users.create_user("viewer_setup_r12", "sync", password="correct-horse-battery-1")
    tok_view, _ = enterprise_seal.mint_test_session(u_view, kind="browser", auth_method="local")
    sc = _make_setup_client()
    sc.cookies.set("__Host-fk_session", tok_view)

    r = sc.get("/setup/api/state")
    assert r.status_code == 200
    data = r.json()
    assert data["devices"] == []
    assert data["readers"]["list"] == []
    assert data["printers_redacted"] is True
    assert data["web"]["public_url"] == ""
    assert data["station"]["url"] == ""
    assert data["enterprise"]["restricted"] is False
    assert data["summaries"]["recent"] is None

    pol["network"]["admin_allowlist"] = ["10.99.0.0/24"]
    policy.save_policy(pol)
    origin_hdr = {"Origin": "https://workshop-hub:8710"}
    for path in (
        "/setup/api/device/1/open",
        "/setup/api/printers",
        "/setup/api/readers/1/revoke",
    ):
        resp = sc.post(path, headers=origin_hdr, json={})
        assert resp.status_code == 403
        assert resp.json()["error"] == "admin_ip_denied"






