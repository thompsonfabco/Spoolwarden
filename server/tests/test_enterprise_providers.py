"""Proving tests for all 7 built-in AuthenticatorProviders, secret reads via directory task, F-070, SAML PG, and SCIM F-087."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import secrets
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from spoolwarden.enterprise import ldap_auth, mfa, oidc_auth, policy, saml_auth, scim, secrets_store
from spoolwarden.enterprise.auth import helper_client, providers, registry
from spoolwarden.enterprise.auth.helper_client import HelperRefused
from spoolwarden.enterprise.auth.pending import PendingSignIn
from spoolwarden.enterprise.auth.providers import (
    LdapProvider,
    OidcProvider,
    PasswordProvider,
    RecoveryProvider,
    SamlProvider,
    TotpProvider,
    WebAuthnProvider,
    helper_execution,
)
from spoolwarden.enterprise.auth.providers.password import _hash_phc_scrypt
from spoolwarden.enterprise.auth.types import AccountRef, AuthenticatorProvider, ClientContext, FactorError, Kind
from spoolwarden.enterprise.store.repos import credentials as creds_repo
from spoolwarden.enterprise.store.repos import secrets as secrets_repo
from spoolwarden.enterprise.store.repos import users as users_repo


def _client_ctx(surface: str = "hub") -> ClientContext:
    return ClientContext(
        kind="browser",
        surface=surface,  # type: ignore[arg-type]
        client_type="hub",
        client_ip="198.51.100.5",
        user_agent="pytest",
    )


def _pending(user_id: str | None = None, redirect_uri: str = "https://hub.example.org:8710/auth/oidc/callback") -> PendingSignIn:
    ref = f"pend_{secrets.token_hex(8)}"
    now = dt.datetime.now(dt.timezone.utc)
    return PendingSignIn(
        ref=ref,
        ref_hash=hashlib.sha256(ref.encode("utf-8")).digest(),
        user_id=user_id,
        client_kind="browser",
        client_type="hub",
        client_ip="198.51.100.5",
        network="",
        pkce_challenge="",
        redirect_uri=redirect_uri,
        first_method=None,
        amr=(),
        phishing_resistant=False,
        satisfied=(),
        fails=0,
        created_at=now,
        expires_at=now + dt.timedelta(seconds=300),
    )


def _account(
    *,
    uid: str = "usr_0123456789abcdef",
    username: str = "alice",
    source: str = "local",
    cred_types: frozenset[str] = frozenset({"password", "totp", "recovery_codes"}),
    active: bool = True,
) -> AccountRef:
    return AccountRef(
        id=uid,
        username=username,
        display_name="Alice",
        email="alice@example.org",
        source=source,  # type: ignore[arg-type]
        issuer=None if source == "local" else "https://idp.example.org",
        subject=None if source == "local" else "sub-alice",
        role_id="operator",
        active=active,
        must_change_password=False,
        admin_class=False,
        credential_types=cred_types,
    )


# ---------------------------------------------------------------------------
# 1. Registry registration, Protocol conformance, exact §8.3 UI keys, M0 EventSpec
# ---------------------------------------------------------------------------


def test_all_seven_builtin_providers_registered_with_exact_ui_keys_and_events():
    providers.register_builtins()
    expected_ui = {
        "password": ("ent_auth_provider_password_label", "ent_auth_provider_password_prompt"),
        "totp": ("ent_auth_provider_totp_label", "ent_auth_provider_totp_prompt"),
        "recovery": ("ent_auth_provider_recovery_label", "ent_auth_provider_recovery_prompt"),
        "webauthn": ("ent_auth_provider_webauthn_label", "ent_auth_provider_webauthn_prompt"),
        "ldap": ("ent_auth_provider_ldap_label", "ent_auth_provider_ldap_prompt"),
        "saml": ("ent_auth_provider_saml_label", "ent_auth_provider_saml_prompt"),
        "oidc": ("ent_auth_provider_oidc_label", "ent_auth_provider_oidc_prompt"),
    }
    for pid, (label_key, prompt_key) in expected_ui.items():
        prov = registry.get(pid)
        assert isinstance(prov, AuthenticatorProvider)
        assert prov.ui.label_key == label_key
        assert prov.ui.prompt_key == prompt_key

    # M0 EventSpec parity on totp and recovery.
    for pid in ("totp", "recovery"):
        ev = registry.get(pid).events
        assert ev.login_kind == "auth.login"
        assert ev.fail_kind == "auth.mfa_failed"
        assert ev.enrol_kind == "auth.mfa_enrolled"
        assert ev.revoke_kind == "auth.factor_revoked"

    # First-factor providers keep auth.login / auth.login_failed.
    for pid in ("password", "webauthn", "ldap", "saml", "oidc"):
        ev = registry.get(pid).events
        assert ev.login_kind == "auth.login"
        assert ev.fail_kind == "auth.login_failed"

    # Verifier boundaries and credential types (federated/LDAP own no local credentials).
    assert registry.get("password").verifier == "helper"
    assert registry.get("totp").verifier == "helper"
    assert registry.get("recovery").verifier == "helper"
    wa = registry.get("webauthn")
    assert wa.verifier == "helper"
    assert wa.credential_type == "webauthn"
    assert wa.phishing_resistant is True
    assert wa.roles == frozenset({"first", "second"})
    assert wa.ui.input_kind == "webauthn"
    assert wa.ui.challenge_first is True
    for pid in ("ldap", "saml", "oidc"):
        prov = registry.get(pid)
        assert prov.verifier == "kit"
        assert prov.credential_type is None

    # Kit-side _map_role deleted from all three federation modules.
    assert not hasattr(ldap_auth, "_map_role")
    assert not hasattr(oidc_auth, "_map_role")
    assert not hasattr(saml_auth, "_map_role")


def test_r10_federated_and_ldap_carry_no_local_factors():
    totp = TotpProvider()
    recovery = RecoveryProvider()
    webauthn = WebAuthnProvider()
    ctx = _client_ctx()
    wa_pol = {"webauthn": {"rp_id": "localhost", "allowed_origins": ["http://localhost:8710"]}}
    for src in ("ldap", "saml", "oidc", "scim"):
        acct = _account(source=src, cred_types=frozenset({"totp", "recovery_codes", "webauthn"}))
        assert totp.applicable(acct, {}, ctx) is False
        assert recovery.applicable(acct, {}, ctx) is False
        assert webauthn.applicable(acct, wa_pol, ctx) is False
        with pytest.raises(HelperRefused) as exc_totp:
            totp.enrol_begin(acct, {}, {})
        assert exc_totp.value.code == "factor_not_applicable"
        with pytest.raises(HelperRefused) as exc_rec:
            recovery.enrol_begin(acct, {}, {})
        assert exc_rec.value.code == "factor_not_applicable"
        with pytest.raises(HelperRefused) as exc_wa:
            webauthn.enrol_begin(acct, wa_pol, {})
        assert exc_wa.value.code == "factor_not_applicable"

    for prov in (LdapProvider(), SamlProvider(), OidcProvider()):
        acct = _account(source=prov.id)
        with pytest.raises(HelperRefused) as exc:
            prov.enrol_begin(acct, {}, {})
        assert exc.value.code == "factor_not_applicable"
        with pytest.raises(HelperRefused) as exc2:
            prov.revoke(acct, "cr_1", {})
        assert exc2.value.code == "factor_not_applicable"


# ---------------------------------------------------------------------------
# 2. Kit-side delegation to helper_client for password / totp / recovery
# ---------------------------------------------------------------------------


def test_local_providers_delegate_to_helper_client_on_kit_side():
    seen: list[dict] = []

    def fake_transport(req: dict) -> dict:
        seen.append(req)
        op = req["op"]
        if op == "enterprise_factor_verify":
            prov = req["provider"]
            return {
                "ok": True,
                "verified": True,
                "user_id": req.get("user_id") or "usr_aabbccddeeff0011",
                "amr": ["pwd"] if prov == "password" else ["otp"],
                "phishing_resistant": False,
                "credential_id": f"cr_{prov}",
            }
        if op == "enterprise_factor_enrol_begin":
            return {
                "ok": True,
                "credential_id": "cr_pendtotp",
                "data": {"secret": "JBSWY3DPEHPK3PXP", "uri": "otpauth://totp/x", "qr_svg": "<svg/>"},
                "expires_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
        if op == "enterprise_factor_enrol_confirm":
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            return {
                "ok": True,
                "credential": {
                    "id": "cr_totp1",
                    "user_id": req["user_id"],
                    "type": "totp",
                    "state": "active",
                    "name": "Phone",
                    "created_at": now,
                    "changed_at": now,
                    "last_used_at": None,
                    "expires_at": None,
                },
            }
        if op == "enterprise_factor_revoke":
            return {"ok": True, "revoked": True}
        return {"ok": False, "status": 400, "error": "unknown"}

    helper_client.set_transport(fake_transport)
    try:
        acct = _account()
        pend = _pending(acct.id)
        ctx = _client_ctx()

        with helper_execution(False):
            r_pw = PasswordProvider().verify(pend, acct, {"username": "alice", "password": "secret"}, {}, ctx)
            assert r_pw.amr == ("pwd",)
            assert r_pw.credential_id == "cr_password"
            assert r_pw.verified_by == "helper"

            r_totp = TotpProvider().verify(pend, acct, {"code": "123456"}, {}, ctx)
            assert r_totp.amr == ("otp",)
            assert r_totp.credential_id == "cr_totp"

            r_rec = RecoveryProvider().verify(pend, acct, {"recovery_code": "AAAA-BBBB-CCCC-DDDD"}, {}, ctx)
            assert r_rec.amr == ("otp",)
            assert r_rec.credential_id == "cr_recovery"

            ch = TotpProvider().enrol_begin(acct, {"name": "Phone"}, {})
            assert ch.credential_id == "cr_pendtotp"
            meta = TotpProvider().enrol_finish(acct, {"credential_id": "cr_pendtotp"}, {"code": "123456"}, {})
            assert meta.id == "cr_totp1"
            TotpProvider().revoke(acct, "cr_totp1", {})

        assert [r["op"] for r in seen] == [
            "enterprise_factor_verify",
            "enterprise_factor_verify",
            "enterprise_factor_verify",
            "enterprise_factor_enrol_begin",
            "enterprise_factor_enrol_confirm",
            "enterprise_factor_revoke",
        ]
    finally:
        helper_client.set_transport(None)


# ---------------------------------------------------------------------------
# 3. Helper-side PG verification & enrolment for password / totp / recovery
# ---------------------------------------------------------------------------


def test_local_providers_verify_and_enrol_against_pg_helper_repos(pg_store):
    pw_plain = "Correct-Horse-Battery-42!"
    phc = _hash_phc_scrypt(pw_plain, ln=12, r=8, p=1)  # low ln triggers needs_rehash
    with pg_store["helper"].write.helper() as tx:
        user = users_repo.create_local(
            tx,
            username="localalice",
            display_name="Local Alice",
            email="alice@local.test",
            role_id="operator",
            phc=phc,
        )

    acct = _account(uid=user.id, username=user.username, source="local", cred_types=frozenset({"password"}))
    pend = _pending(user.id)
    ctx = _client_ctx()

    with helper_execution(True):
        # Wrong password rejected.
        with pytest.raises(HelperRefused) as exc_bad:
            PasswordProvider().verify(pend, acct, {"username": "localalice", "password": "wrong"}, {}, ctx)
        assert exc_bad.value.status == 401

        # Correct password succeeds and marks needs_rehash (transparent upgrade from ln=12 -> ln=17).
        res_pw = PasswordProvider().verify(pend, acct, {"username": "localalice", "password": pw_plain}, {}, ctx)
        assert res_pw.account_id == user.id
        assert res_pw.amr == ("pwd",)
        assert res_pw.needs_rehash is True

        # Enrol TOTP via helper PG repos -> confirm -> verify code + replay blocked.
        enrol_ch = TotpProvider().enrol_begin(acct, {"name": "Authenticator"}, {})
        assert enrol_ch.credential_id and enrol_ch.credential_id.startswith("cr_")
        secret_b32 = enrol_ch.data["secret"]
        code1 = mfa.totp_code(secret_b32)
        enrol_ctx: dict = {"credential_id": enrol_ch.credential_id}
        totp_meta = TotpProvider().enrol_finish(acct, enrol_ctx, {"code": code1}, {})
        assert totp_meta.id == enrol_ch.credential_id
        assert totp_meta.state == "active"
        plain_recovery = enrol_ctx["recovery_codes"]
        assert len(plain_recovery) == 10

        acct_with_mfa = _account(
            uid=user.id,
            username=user.username,
            source="local",
            cred_types=frozenset({"password", "totp", "recovery_codes"}),
        )
        # Replaying the exact same step used during enrol_finish is rejected.
        with pytest.raises(HelperRefused) as exc_rep:
            TotpProvider().verify(pend, acct_with_mfa, {"code": code1}, {}, ctx)
        assert exc_rep.value.status == 401

        # Recovery code works once and is consumed (single-use).
        res_rec = RecoveryProvider().verify(
            pend, acct_with_mfa, {"recovery_code": plain_recovery[0]}, {}, ctx
        )
        assert res_rec.amr == ("recovery",)          # the helper's own answer for a recovery code
        assert res_rec.account_id == user.id
        with pytest.raises(HelperRefused) as exc_used:
            RecoveryProvider().verify(pend, acct_with_mfa, {"recovery_code": plain_recovery[0]}, {}, ctx)
        assert exc_used.value.status == 401


# ---------------------------------------------------------------------------
# 4. Config secret reads via store.write.task("directory") & LDAP provider + F-070
# ---------------------------------------------------------------------------


def test_ldap_and_oidc_secret_reads_use_directory_task_and_ldap_provider_amr(pg_store, monkeypatch):
    kek_hex = secrets.token_hex(32)
    monkeypatch.setenv("SPOOLWARDEN_SECRETS_KEY", kek_hex)

    with pg_store["helper"].write.helper() as tx:
        secrets_repo.set_config_secret(
            tx, "ldap_bind_pw", secrets_store.encrypt_secret("ldap_bind_pw", "bind-s3cr3t"), "admin"
        )
        secrets_repo.set_config_secret(
            tx, "oidc_client_secret", secrets_store.encrypt_secret("oidc_client_secret", "oidc-s3cr3t"), "admin"
        )
        secrets_repo.set_config_secret(
            tx, "ca_bundle", secrets_store.encrypt_secret("ca_bundle", "-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n"), "admin"
        )

    bind_pw, ca_pem = ldap_auth.get_ldap_secrets()
    assert bind_pw == "bind-s3cr3t"
    assert "BEGIN CERTIFICATE" in ca_pem

    oidc_sec, oidc_ca = oidc_auth.get_oidc_secrets()
    assert oidc_sec == "oidc-s3cr3t"
    assert oidc_ca == ca_pem

    # LDAP provider emits amr=('pwd',), reads bind_pw via directory task, upserts via DB policy.role_for_groups.
    pol = policy.load_policy()
    pol["toggles"]["ldap_sso"] = True
    pol["toggles"]["sso_jit_provisioning"] = True
    pol["ldap"].update(
        {
            "url": "ldaps://dir.example.org:636",
            "bind_dn": "cn=svc,dc=example,dc=org",
            "base_dn": "dc=example,dc=org",
            "default_role": "viewer",
            "group_rules": [{"group": "cn=ops,dc=example,dc=org", "role": "operator"}],
        }
    )
    policy.save_policy(pol)

    captured: dict = {}

    def fake_auth_ldap(username, password, cfg, bind_pw="", ca_pem="", before_bind=None):
        captured["bind_pw"] = bind_pw
        captured["ca_pem"] = ca_pem
        return {
            "issuer": ldap_auth.server_identity(cfg),
            "subject": "uid=jdoe,ou=people,dc=example,dc=org",
            "dn": "uid=jdoe,ou=people,dc=example,dc=org",
            "username": username,
            "display_name": "Jane Doe",
            "email": "jdoe@example.org",
            "groups": ["cn=ops,dc=example,dc=org"],
        }

    monkeypatch.setattr(ldap_auth, "authenticate_ldap", fake_auth_ldap)
    res = LdapProvider().verify(
        _pending(), None, {"username": "jdoe", "password": "pw"}, policy.load_policy(), _client_ctx()
    )
    assert captured["bind_pw"] == "bind-s3cr3t"
    assert res.amr == ("pwd",)
    assert res.kind == Kind.KNOWLEDGE
    assert res.verified_by == "kit"
    assert res.account_id and res.account_id.startswith("usr_")
    assert res.external_issuer == "ldap:dir.example.org"
    assert res.external_subject == "uid=jdoe,ou=people,dc=example,dc=org"


def test_f070_ldap_stopped_sync_snapshot_bounds_confirm(pg_store):
    snap = ldap_auth.save_stopped_sync_snapshot(
        "ldap:dir.example.org",
        checked_count=10,
        gone_user_ids=["usr_0001", "usr_0002", "usr_0003"],
    )
    loaded = ldap_auth.load_stopped_sync_snapshot(server="ldap:dir.example.org")
    assert loaded is not None
    assert loaded.snapshot_id == snap.snapshot_id
    assert loaded.gone_user_ids == ("usr_0001", "usr_0002", "usr_0003")

    # Even if a directory outage later hides all 10 users, confirm_targets NEVER exceeds the stopped snapshot!
    all_ten = [f"usr_{i:04d}" for i in range(1, 11)]
    bounded = ldap_auth.confirm_targets(loaded, all_ten, expected_snapshot_id=snap.snapshot_id)
    assert bounded == ("usr_0001", "usr_0002", "usr_0003")

    # Wrong snapshot ID or mismatched server refused.
    assert ldap_auth.load_stopped_sync_snapshot(server="ldap:other.example.org") is None
    with pytest.raises(ldap_auth.LdapError, match="mismatch"):
        ldap_auth.confirm_targets(loaded, expected_snapshot_id="lsnap_wrong")

    ldap_auth.clear_stopped_sync_snapshot()
    assert ldap_auth.load_stopped_sync_snapshot(server="ldap:dir.example.org") is None


# ---------------------------------------------------------------------------
# 5. SAML provider PG request/replay & AMR/ACR/auth_time extraction
# ---------------------------------------------------------------------------


def test_saml_provider_emits_fed_amr_acr_auth_time_and_pg_replay_protection(pg_store, monkeypatch):
    from lxml import etree
    from signxml import XMLSigner

    # Generate test IdP key + self-signed cert.
    idp_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.timezone.utc)
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test IdP")])
    idp_cert = (
        x509.CertificateBuilder()
        .subject_name(subj)
        .issuer_name(subj)
        .public_key(idp_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .sign(idp_key, hashes.SHA256())
    )
    idp_cert_pem = idp_cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    idp_key_pem = idp_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode("ascii")

    saml_cfg = {
        "sp_base_url": "https://hub.example.org:8710",
        "idp_entity_id": "https://idp.example.org/saml",
        "idp_sso_url": "https://idp.example.org/sso",
        "idp_cert_pem": idp_cert_pem,
        "role_attr": "groups",
        "default_role": "viewer",
    }
    pol = policy.load_policy()
    pol["toggles"]["saml_sso"] = True
    pol["toggles"]["sso_jit_provisioning"] = True
    pol["saml"].update(saml_cfg)
    policy.save_policy(pol)

    prov = SamlProvider()
    pend = _pending()
    ch = prov.begin(pend, None, policy.load_policy(), _client_ctx())
    req_id = ch.data["request_id"]
    assert ch.data["redirect_url"].startswith("https://idp.example.org/sso?")

    issue_str = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    nb_str = (now - dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    nooa_str = (now + dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    authn_str = (now - dt.timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assertion_id = f"id_{secrets.token_hex(12)}"
    resp_xml = (
        f'<samlp:Response xmlns:samlp="{saml_auth.SAMLP_NS}" xmlns:saml="{saml_auth.SAML_NS}" '
        f'ID="resp_1" Version="2.0" IssueInstant="{issue_str}" InResponseTo="{req_id}" '
        # a signed Response names its ACS (SAML 2.0 Bindings 3.5.5.2; saml_auth.process_acs_response checks it)
        f'Destination="{saml_cfg["sp_base_url"]}/auth/saml/acs">'
        f'<saml:Issuer>{saml_cfg["idp_entity_id"]}</saml:Issuer>'
        f'<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
        f'<saml:Assertion ID="{assertion_id}" Version="2.0" IssueInstant="{issue_str}">'
        f'<saml:Issuer>{saml_cfg["idp_entity_id"]}</saml:Issuer>'
        f'<saml:Subject>'
        f'<saml:NameID>saml-user-1</saml:NameID>'
        f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData Recipient="{saml_cfg["sp_base_url"]}/auth/saml/acs" '
        f'NotOnOrAfter="{nooa_str}" InResponseTo="{req_id}"/>'
        f'</saml:SubjectConfirmation>'
        f'</saml:Subject>'
        f'<saml:Conditions NotBefore="{nb_str}" NotOnOrAfter="{nooa_str}">'
        f'<saml:AudienceRestriction><saml:Audience>{saml_cfg["sp_base_url"]}/auth/saml/metadata.xml</saml:Audience></saml:AudienceRestriction>'
        f'</saml:Conditions>'
        f'<saml:AuthnStatement AuthnInstant="{authn_str}" SessionIndex="sidx-42">'
        f'<saml:AuthnContext><saml:AuthnContextClassRef>https://refeds.org/profile/mfa</saml:AuthnContextClassRef></saml:AuthnContext>'
        f'</saml:AuthnStatement>'
        f'<saml:AttributeStatement>'
        f'<saml:Attribute Name="uid"><saml:AttributeValue>samlelin</saml:AttributeValue></saml:Attribute>'
        f'<saml:Attribute Name="email"><saml:AttributeValue>elin@example.org</saml:AttributeValue></saml:Attribute>'
        f'</saml:AttributeStatement>'
        f'</saml:Assertion>'
        f'</samlp:Response>'
    ).encode("utf-8")

    root = etree.fromstring(resp_xml)
    signed = XMLSigner(c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#").sign(
        root, key=idp_key_pem, cert=idp_cert_pem
    )
    saml_b64 = base64.b64encode(etree.tostring(signed)).decode("ascii")

    res = prov.verify(pend, None, {"SAMLResponse": saml_b64}, policy.load_policy(), _client_ctx())
    assert res.kind == Kind.FEDERATED
    assert res.amr == ("fed",)
    assert res.idp_amr == ()
    assert res.idp_acr == "https://refeds.org/profile/mfa"
    assert res.auth_time is not None
    assert res.saml_name_id == "saml-user-1"
    assert res.saml_session_index == "sidx-42"
    assert res.account_id and res.account_id.startswith("usr_")

    # Replay of same SAMLResponse rejected because InResponseTo was consumed in PG. A provider refuses with a
    # FactorError (auth framework design 2.2), the SamlError from the consumed request id as its cause.
    with pytest.raises(FactorError) as exc_replay:
        prov.verify(pend, None, {"SAMLResponse": saml_b64}, policy.load_policy(), _client_ctx())
    assert exc_replay.value.reason == "replay" and exc_replay.value.http_status == 401
    assert isinstance(exc_replay.value.__cause__, saml_auth.SamlError)
    assert "InResponseTo" in str(exc_replay.value.__cause__)


# ---------------------------------------------------------------------------
# 6. SCIM PG migration & F-087 (separate issuer/subject preserving usr_ IDs)
# ---------------------------------------------------------------------------


def test_scim_pg_separate_issuer_subject_closes_f087_and_preserves_usr_ids(pg_store):
    pol = policy.load_policy()
    pol["toggles"]["oidc_sso"] = True
    pol["toggles"]["scim_enabled"] = True
    pol["oidc"]["issuer_url"] = "https://idp.example.org"
    policy.save_policy(pol)

    # Bearer token stored hashed in federation.scim_token.
    assert scim.authenticate_scim("Bearer anything") is False
    scim.set_scim_token("scim-secret-token-42")
    assert scim.authenticate_scim("Bearer wrong") is False
    assert scim.authenticate_scim("Bearer scim-secret-token-42") is True

    # F-087: externalId containing "|" is stored verbatim in subject while issuer comes solely from Hub policy.
    bar_subject = "tenant-a|user-999"
    created = scim.create_user_from_scim(
        {
            "schemas": [scim.SCIM_USER_SCHEMA],
            "externalId": bar_subject,
            "issuer": "https://attacker.invalid",  # ignored! SCIM cannot choose issuer
            "userName": "carol",
            "displayName": "Carol Ops",
            "emails": [{"value": "carol@example.org", "primary": True}],
            "roles": [{"value": "operator"}],
            "active": True,
        }
    )
    uid = created["id"]
    assert uid.startswith("usr_")
    assert created["externalId"] == bar_subject

    with pg_store["helper"].read.helper() as tx:
        rec = users_repo.get_by_id(tx, uid)
    assert rec is not None
    assert rec.source == "oidc"
    assert rec.issuer == "https://idp.example.org"
    assert rec.subject == bar_subject

    # Filter by externalId containing "|" works cleanly.
    listed = scim.list_users_response(filter_expr=f'externalId eq "{bar_subject}"')
    assert listed["totalResults"] == 1
    assert listed["Resources"][0]["id"] == uid
    assert listed["Resources"][0]["externalId"] == bar_subject

    # Local accounts remain invisible to SCIM (F-085) and SCIM cannot assign admin roles.
    with pg_store["helper"].write.helper() as tx:
        local_u = users_repo.create_local(
            tx,
            username="locadmin",
            display_name="Local Admin",
            email="",
            role_id="administrator",
            phc=_hash_phc_scrypt("Admin-Pass-1234!", ln=12),
        )
    assert scim.get_user_response(local_u.id) is None
    assert scim.delete_user_from_scim(local_u.id) is False
    with pytest.raises(scim.ScimError, match="administrator"):
        scim.create_user_from_scim({"userName": "eviladmin", "roles": [{"value": "administrator"}]})

    # PatchOp deactivation & delete.
    patched = scim.patch_user_from_scim(
        uid,
        {
            "schemas": [scim.SCIM_PATCH_SCHEMA],
            "Operations": [{"op": "replace", "path": "active", "value": False}],
        },
    )
    assert patched is not None and patched["active"] is False
    assert scim.delete_user_from_scim(uid) is True
    assert scim.get_user_response(uid) is None
