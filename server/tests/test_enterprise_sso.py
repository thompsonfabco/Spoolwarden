"""Tests for enterprise LDAP/LDAPS and SAML 2.0 SSO authentication."""
from __future__ import annotations

import base64
import datetime as dt
import ssl
import sys
import types
import urllib.parse
import zlib
from types import SimpleNamespace

import pytest

from spoolwarden import config, demo, pairing
from spoolwarden.enterprise import ldap_auth, policy, saml_auth, users
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import federation as fed_repos


@pytest.fixture
def pg_env(tmp_path, monkeypatch, pg_store):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})
    yield tmp_path


# ---------------------------------------------------------------------------
# LDAP / LDAPS helpers & tests
# ---------------------------------------------------------------------------


class _FakeLDAPException(Exception):
    pass


class _FakeAttr:
    def __init__(self, values):
        if isinstance(values, (list, tuple)):
            self.values = list(values)
            self.value = self.values[0] if self.values else None
        else:
            self.values = None
            self.value = values


class _FakeEntry:
    def __init__(self, dn: str, attrs: dict):
        self.entry_dn = dn
        self._attrs = {k: _FakeAttr(v) for k, v in attrs.items()}

    def __getitem__(self, name: str):
        if name not in self._attrs:
            raise KeyError(name)
        return self._attrs[name]


def _install_fake_ldap3(
    monkeypatch,
    *,
    entries=None,
    bind_results=None,
    start_tls_result: bool = True,
    raise_on_search: Exception | None = None,
    raise_on_user_bind: Exception | None = None,
):
    """Install a mock `ldap3` package in `sys.modules` and record all calls."""
    recorded = {
        "tls": [],
        "servers": [],
        "connections": [],
        "searches": [],
    }
    bind_queue = list(bind_results) if bind_results is not None else [True, True]
    entry_list = list(entries) if entries is not None else []

    class FakeTls:
        def __init__(self, validate=None, ca_certs_data=None, valid_names=None):
            self.validate = validate
            self.ca_certs_data = ca_certs_data
            self.valid_names = valid_names
            recorded["tls"].append({"validate": validate, "ca_certs_data": ca_certs_data, "valid_names": valid_names})

    class FakeServer:
        def __init__(self, url, use_ssl=False, tls=None, get_info=None):
            self.url = url
            self.use_ssl = use_ssl
            self.tls = tls
            self.get_info = get_info
            recorded["servers"].append(
                {"url": url, "use_ssl": use_ssl, "tls": tls, "get_info": get_info}
            )

    class FakeConnection:
        def __init__(self, server, **kwargs):
            self.server = server
            self.kwargs = kwargs
            self.entries = []
            self.opened = False
            self.unbound = False
            self.started_tls = False
            self._record = {
                "user": kwargs.get("user", ""),
                "password": kwargs.get("password", ""),
                "auto_bind": kwargs.get("auto_bind"),
                "opened": False,
                "started_tls": False,
                "bound": False,
                "unbound": False,
            }
            recorded["connections"].append(self._record)

        def open(self):
            self.opened = True
            self._record["opened"] = True

        def start_tls(self):
            self.started_tls = True
            self._record["started_tls"] = True
            return start_tls_result

        def bind(self):
            if len(recorded["connections"]) > 1 and raise_on_user_bind is not None:
                raise raise_on_user_bind
            ok = bind_queue.pop(0) if bind_queue else True
            self._record["bound"] = ok
            return ok

        def search(self, search_base, search_filter, attributes=None):
            recorded["searches"].append(
                {
                    "search_base": search_base,
                    "search_filter": search_filter,
                    "attributes": attributes,
                }
            )
            if raise_on_search is not None:
                raise raise_on_search
            self.entries = list(entry_list)

        def unbind(self):
            self.unbound = True
            self._record["unbound"] = True

    fake_ldap3 = types.ModuleType("ldap3")
    fake_ldap3.NONE = "NONE"
    fake_ldap3.Tls = FakeTls
    fake_ldap3.Server = FakeServer
    fake_ldap3.Connection = FakeConnection

    fake_core = types.ModuleType("ldap3.core")
    fake_exc = types.ModuleType("ldap3.core.exceptions")
    fake_exc.LDAPException = _FakeLDAPException
    fake_core.exceptions = fake_exc
    fake_ldap3.core = fake_core

    monkeypatch.setitem(sys.modules, "ldap3", fake_ldap3)
    monkeypatch.setitem(sys.modules, "ldap3.core", fake_core)
    monkeypatch.setitem(sys.modules, "ldap3.core.exceptions", fake_exc)
    return recorded


def test_ldap_authenticate_bind_escape_rebind_and_jit_upsert(pg_env, monkeypatch):
    entry = _FakeEntry(
        "uid=alice,ou=users,dc=example,dc=com",
        {
            "memberOf": ["cn=PrintAdmins,ou=groups,dc=example,dc=com"],
            "displayName": ["Alice Smith"],
            "mail": ["alice@example.com"],
            "entryUUID": ["3f2c1a90-6b1e-4f5a-9d2e-0c7b8a6e5d41"],
        },
    )
    rec = _install_fake_ldap3(monkeypatch, entries=[entry], bind_results=[True, True])
    cfg = {
        "url": "ldaps://ldap.example.com:636",
        "verify_tls": True,
        "bind_dn": "cn=svc,dc=example,dc=com",
        "base_dn": "ou=users,dc=example,dc=com",
        "user_filter": "(&(objectClass=person)(uid={username}))",
        "group_attr": "memberOf",
        "group_map": {"cn=printadmins,ou=groups,dc=example,dc=com": "admin"},
        "default_role": "viewer",
    }
    ca_pem = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"

    # Include RFC 4515 special characters in username to verify filter escaping.
    injected_user = "alice*(test)\x00\\"
    info = ldap_auth.authenticate_ldap(
        injected_user,
        "s3cr3t",
        cfg,
        bind_pw="svc-pw",
        ca_pem=ca_pem,
    )

    assert len(rec["tls"]) == 1
    assert rec["tls"][0]["validate"] == ssl.CERT_REQUIRED
    assert rec["tls"][0]["ca_certs_data"] == ca_pem.strip()
    assert rec["servers"][0]["use_ssl"] is True
    assert rec["servers"][0]["get_info"] == "NONE"

    # Service bind -> search -> user re-bind
    assert len(rec["connections"]) == 2
    svc_conn, user_conn = rec["connections"]
    assert svc_conn["user"] == "cn=svc,dc=example,dc=com"
    assert svc_conn["password"] == "svc-pw"
    assert svc_conn["bound"] is True
    assert svc_conn["unbound"] is True

    expected_escaped = r"alice\2a\28test\29\00\5c"
    assert rec["searches"][0]["search_base"] == "ou=users,dc=example,dc=com"
    assert rec["searches"][0]["search_filter"] == f"(&(objectClass=person)(uid={expected_escaped}))"

    assert user_conn["user"] == "uid=alice,ou=users,dc=example,dc=com"
    assert user_conn["password"] == "s3cr3t"
    assert user_conn["bound"] is True
    assert user_conn["unbound"] is True

    # keyed on the directory plus the entry's stable id (F-120, ldap.id_attribute auto); the DN is the bind hint
    assert info["issuer"] == "ldap:ldap.example.com"
    assert info["subject"] == "entryUUID:3f2c1a90-6b1e-4f5a-9d2e-0c7b8a6e5d41"
    assert info["dn"] == "uid=alice,ou=users,dc=example,dc=com"
    assert info["username"] == injected_user
    assert info["display_name"] == "Alice Smith"
    assert info["email"] == "alice@example.com"
    assert "cn=PrintAdmins,ou=groups,dc=example,dc=com" in info.get("groups", [])
    assert users.federated_role_for_groups(
        {**cfg, "group_map": {"cn=printadmins,ou=groups,dc=example,dc=com": "operator"}},
        info["groups"],
    ) == "operator"

    # JIT user upsert creates and updates external user in PostgreSQL via policy group mapping
    pol = policy.load_policy()
    pol["toggles"]["ldap_sso"] = True
    pol["ldap"].update(
        url=cfg["url"],
        group_map={"cn=printadmins,ou=groups,dc=example,dc=com": "operator"},
        default_role="viewer",
    )
    policy.save_policy(pol)

    created = users.upsert_external_user(
        "ldap",
        "",
        info["username"],
        display_name=info["display_name"],
        email=info["email"],
        issuer=info["issuer"],
        subject=info["subject"],
        groups=info["groups"],
    )
    assert created["source"] == "ldap"
    assert created["role"] == "operator"
    assert created["issuer"] == info["issuer"]
    assert created["subject"] == info["subject"]

    pol["ldap"]["group_map"] = {}
    policy.save_policy(pol)
    updated = users.upsert_external_user(
        "ldap",
        "",
        info["username"],
        display_name=info["display_name"],
        email=info["email"],
        issuer=info["issuer"],
        subject=info["subject"],
        groups=info["groups"],
    )
    assert updated["id"] == created["id"]
    assert updated["role"] == "viewer"


def test_ldap_starttls_and_bad_credentials(monkeypatch):
    entry = _FakeEntry("uid=bob,dc=example,dc=com", {"cn": ["Bob"], "entryUUID": ["0b6d7c1e-2f3a-4b5c-8d9e-1a2b3c4d5e6f"]})
    rec = _install_fake_ldap3(
        monkeypatch,
        entries=[entry],
        bind_results=[True, False],
        start_tls_result=True,
    )
    cfg = {
        "url": "ldap://ldap.example.com:389",
        "starttls": True,
        "verify_tls": True,
        "bind_dn": "cn=svc,dc=example,dc=com",
        "base_dn": "dc=example,dc=com",
    }

    with pytest.raises(ldap_auth.LdapError, match="Invalid username or password"):
        ldap_auth.authenticate_ldap("bob", "wrong-pw", cfg, bind_pw="svc-pw")

    assert rec["servers"][0]["use_ssl"] is False
    assert rec["connections"][0]["started_tls"] is True
    assert rec["connections"][1]["started_tls"] is True


def test_ldap_starttls_failure_raises(monkeypatch):
    _install_fake_ldap3(monkeypatch, entries=[], start_tls_result=False)
    cfg = {
        "url": "ldap://ldap.example.com:389",
        "starttls": True,
        "base_dn": "dc=example,dc=com",
    }
    with pytest.raises(ldap_auth.LdapError, match="StartTLS"):
        ldap_auth.test_connection(cfg)


def test_ldap_test_connection_with_sample_user(monkeypatch):
    entry = _FakeEntry("uid=jdoe,ou=users,dc=example,dc=com", {"cn": ["Jane Doe"]})
    rec = _install_fake_ldap3(monkeypatch, entries=[entry], bind_results=[True])
    cfg = {
        "url": "ldaps://ldap.example.com:636",
        "verify_tls": True,
        "bind_dn": "cn=svc,dc=example,dc=com",
        "base_dn": "ou=users,dc=example,dc=com",
    }
    res = ldap_auth.test_connection(cfg, bind_pw="pw", sample_user="jdoe*")
    assert res == {
        "ok": True,
        "url": "ldaps://ldap.example.com:636",
        "bound_dn": "cn=svc,dc=example,dc=com",
        "sample_dn": "uid=jdoe,ou=users,dc=example,dc=com",
    }
    assert r"uid=jdoe\2a" in rec["searches"][0]["search_filter"]


def test_ldap_stops_when_demo_active(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: True)
    cfg = {"url": "ldaps://ldap.example.com:636", "base_dn": "dc=example,dc=com"}
    with pytest.raises(demo.NotInDemo):
        ldap_auth.authenticate_ldap("alice", "pw", cfg)
    with pytest.raises(demo.NotInDemo):
        ldap_auth.test_connection(cfg)


# ---------------------------------------------------------------------------
# SAML 2.0 helpers & tests
# ---------------------------------------------------------------------------


def _generate_self_signed_idp_keypair():
    import cryptography
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test SAML IdP")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    assert cryptography is not None
    return cert_pem, key_pem


def test_saml_ensure_sp_keypair_and_sp_metadata(pg_env):
    import cryptography  # noqa: F401
    cert1, key1 = saml_auth.ensure_sp_keypair()
    assert "BEGIN CERTIFICATE" in cert1
    assert "BEGIN PRIVATE KEY" in key1

    cert2, key2 = saml_auth.ensure_sp_keypair()
    assert (cert2, key2) == (cert1, key1)

    cfg = {"sp_base_url": "https://hub.example.com/"}
    md_xml = saml_auth.sp_metadata_xml(cfg, cert1)
    assert 'entityID="https://hub.example.com/auth/saml/metadata.xml"' in md_xml
    assert 'Location="https://hub.example.com/auth/saml/acs"' in md_xml
    assert 'Location="https://hub.example.com/auth/saml/logout"' in md_xml
    assert "<ds:X509Certificate>" in md_xml


def test_saml_parse_idp_metadata():
    b64_cert = base64.b64encode(b"FAKECERTDATA" * 8).decode("ascii")
    xml_text = f"""<?xml version="1.0" encoding="UTF-8"?>
<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata"
    xmlns:ds="http://www.w3.org/2000/09/xmldsig#"
    entityID="https://idp.example.com/metadata">
  <md:IDPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">
    <md:KeyDescriptor use="signing">
      <ds:KeyInfo><ds:X509Data>
        <ds:X509Certificate>{b64_cert}</ds:X509Certificate>
      </ds:X509Data></ds:KeyInfo>
    </md:KeyDescriptor>
    <md:SingleLogoutService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
        Location="https://idp.example.com/slo"/>
    <md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
        Location="https://idp.example.com/sso/post"/>
    <md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
        Location="https://idp.example.com/sso/redirect"/>
  </md:IDPSSODescriptor>
</md:EntityDescriptor>"""

    parsed = saml_auth.parse_idp_metadata(xml_text)
    assert parsed["idp_entity_id"] == "https://idp.example.com/metadata"
    assert parsed["idp_sso_url"] == "https://idp.example.com/sso/redirect"
    assert parsed["idp_slo_url"] == "https://idp.example.com/slo"
    assert parsed["idp_cert_pem"].startswith("-----BEGIN CERTIFICATE-----\n")
    assert b64_cert[:32] in parsed["idp_cert_pem"]


def test_saml_parse_idp_metadata_missing_descriptor():
    with pytest.raises(saml_auth.SamlError, match="IDPSSODescriptor"):
        saml_auth.parse_idp_metadata('<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata"/>')


def test_saml_build_authn_request(pg_env):
    cfg = {
        "sp_base_url": "https://hub.example.com",
        "idp_sso_url": "https://idp.example.com/sso",
    }
    redirect_url, req_id = saml_auth.build_authn_request(cfg)
    assert req_id.startswith("fk_")
    parsed = urllib.parse.urlparse(redirect_url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "idp.example.com"
    qs = urllib.parse.parse_qs(parsed.query)
    deflated = base64.b64decode(qs["SAMLRequest"][0])
    xml_bytes = zlib.decompress(deflated, -zlib.MAX_WBITS)
    xml_str = xml_bytes.decode("utf-8")
    assert f'ID="{req_id}"' in xml_str
    assert 'AssertionConsumerServiceURL="https://hub.example.com/auth/saml/acs"' in xml_str
    assert "<saml:Issuer>https://hub.example.com/auth/saml/metadata.xml</saml:Issuer>" in xml_str


def _build_signed_saml_response_b64(
    *,
    idp_cert_pem: str,
    idp_key_pem: str,
    in_response_to: str,
    recipient: str,
    audience: str,
    not_before_offset_s: int = -60,
    not_on_or_after_offset_s: int = 300,
    groups: list[str] | None = None,
    tamper_after_sign: bool = False,
    destination: str | None = None,
) -> str:
    from lxml import etree  # the enterprise extra: missing, the test fails (never skips)
    import signxml

    now = dt.datetime.now(dt.timezone.utc)
    issue_instant = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    nb = (now + dt.timedelta(seconds=not_before_offset_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
    nooa = (now + dt.timedelta(seconds=not_on_or_after_offset_s)).strftime("%Y-%m-%dT%H:%M:%SZ")

    group_els = "".join(
        f"<saml:AttributeValue>{g}</saml:AttributeValue>"
        for g in (groups if groups is not None else ["FleetAdmins", "Operators"])
    )
    xml_str = (
        f'<samlp:Response xmlns:samlp="{saml_auth.SAMLP_NS}" xmlns:saml="{saml_auth.SAML_NS}" '
        f'ID="resp_1" Version="2.0" IssueInstant="{issue_instant}" '
        f'Destination="{destination if destination is not None else recipient}" InResponseTo="{in_response_to}">'
        f'<saml:Issuer>https://idp.example.com/metadata</saml:Issuer>'
        f'<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
        f'<saml:Assertion ID="assert_1" Version="2.0" IssueInstant="{issue_instant}">'
        f'<saml:Issuer>https://idp.example.com/metadata</saml:Issuer>'
        f'<saml:Subject>'
        f'<saml:NameID>ext-alice-123</saml:NameID>'
        f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData NotOnOrAfter="{nooa}" Recipient="{recipient}" InResponseTo="{in_response_to}"/>'
        f'</saml:SubjectConfirmation>'
        f'</saml:Subject>'
        f'<saml:Conditions NotBefore="{nb}" NotOnOrAfter="{nooa}">'
        f'<saml:AudienceRestriction><saml:Audience>{audience}</saml:Audience></saml:AudienceRestriction>'
        f'</saml:Conditions>'
        f'<saml:AttributeStatement>'
        f'<saml:Attribute Name="uid"><saml:AttributeValue>alice</saml:AttributeValue></saml:Attribute>'
        f'<saml:Attribute Name="displayName"><saml:AttributeValue>Alice SAML</saml:AttributeValue></saml:Attribute>'
        f'<saml:Attribute Name="email"><saml:AttributeValue>alice@example.com</saml:AttributeValue></saml:Attribute>'
        f'<saml:Attribute Name="groups">{group_els}</saml:Attribute>'
        f'</saml:AttributeStatement>'
        f'</saml:Assertion>'
        f'</samlp:Response>'
    )
    root = etree.fromstring(xml_str.encode("utf-8"))
    signer = signxml.XMLSigner(
        method=signxml.methods.enveloped,
        signature_algorithm="rsa-sha256",
        digest_algorithm="sha256",
        c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#",
    )
    signed_root = signer.sign(root, key=idp_key_pem, cert=idp_cert_pem)
    if tamper_after_sign:
        name_id = signed_root.find(f".//{{{saml_auth.SAML_NS}}}NameID")
        name_id.text = "tampered-user"
    return base64.b64encode(etree.tostring(signed_root, encoding="utf-8")).decode("ascii")


def test_saml_process_acs_response_success_and_replay_rejection(pg_env):
    import signxml  # noqa: F401 - the enterprise extra: missing, the test fails (never skips)
    idp_cert_pem, idp_key_pem = _generate_self_signed_idp_keypair()
    cfg = {
        "sp_base_url": "https://hub.example.com",
        "idp_entity_id": "https://idp.example.com/metadata",
        "idp_sso_url": "https://idp.example.com/sso",
        "idp_cert_pem": idp_cert_pem,
        "role_attr": "groups",
        "group_map": {"fleetadmins": "administrator", "operators": "operator"},
        "default_role": "viewer",
    }

    _, req_id = saml_auth.build_authn_request(cfg)
    resp_b64 = _build_signed_saml_response_b64(
        idp_cert_pem=idp_cert_pem,
        idp_key_pem=idp_key_pem,
        in_response_to=req_id,
        recipient="https://hub.example.com/auth/saml/acs",
        audience="https://hub.example.com/auth/saml/metadata.xml",
        groups=["FleetAdmins"],
    )

    info = saml_auth.process_acs_response(resp_b64, cfg)
    assert info["issuer"] == "https://idp.example.com/metadata"
    assert info["subject"] == "ext-alice-123"
    assert info["name_id"] == "ext-alice-123"
    assert info["username"] == "alice"
    assert info["display_name"] == "Alice SAML"
    assert info["email"] == "alice@example.com"
    assert info["groups"] == ["FleetAdmins"]
    assert users.federated_role_for_groups(cfg, info["groups"]) == "administrator"
    assert info["session_index"] == ""
    assert info["in_response_to"] == req_id

    # Replay of the same InResponseTo must be rejected.
    with pytest.raises(saml_auth.SamlError, match="replayed"):
        saml_auth.process_acs_response(resp_b64, cfg)


def test_saml_process_acs_response_rejections(pg_env):
    import signxml  # noqa: F401 - the enterprise extra: missing, the test fails (never skips)
    idp_cert_pem, idp_key_pem = _generate_self_signed_idp_keypair()
    other_cert_pem, other_key_pem = _generate_self_signed_idp_keypair()
    cfg = {
        "sp_base_url": "https://hub.example.com",
        "idp_entity_id": "https://idp.example.com/metadata",
        "idp_sso_url": "https://idp.example.com/sso",
        "idp_cert_pem": idp_cert_pem,
    }

    # Expired NotOnOrAfter (beyond 120s clock skew)
    _, req_expired = saml_auth.build_authn_request(cfg)
    expired_b64 = _build_signed_saml_response_b64(
        idp_cert_pem=idp_cert_pem,
        idp_key_pem=idp_key_pem,
        in_response_to=req_expired,
        recipient="https://hub.example.com/auth/saml/acs",
        audience="https://hub.example.com/auth/saml/metadata.xml",
        not_before_offset_s=-600,
        not_on_or_after_offset_s=-300,
    )
    with pytest.raises(saml_auth.SamlError, match="expired"):
        saml_auth.process_acs_response(expired_b64, cfg)

    # Wrong Audience
    _, req_aud = saml_auth.build_authn_request(cfg)
    wrong_aud_b64 = _build_signed_saml_response_b64(
        idp_cert_pem=idp_cert_pem,
        idp_key_pem=idp_key_pem,
        in_response_to=req_aud,
        recipient="https://hub.example.com/auth/saml/acs",
        audience="https://other-sp.example.com/metadata",
    )
    with pytest.raises(saml_auth.SamlError, match="Audience"):
        saml_auth.process_acs_response(wrong_aud_b64, cfg)

    # Wrong Destination on the signed Response (the Response is checked before the assertion's Recipient)
    _, req_dest = saml_auth.build_authn_request(cfg)
    wrong_dest_b64 = _build_signed_saml_response_b64(
        idp_cert_pem=idp_cert_pem,
        idp_key_pem=idp_key_pem,
        in_response_to=req_dest,
        recipient="https://hub.example.com/auth/saml/acs",
        audience="https://hub.example.com/auth/saml/metadata.xml",
        destination="https://evil.example.com/acs",
    )
    with pytest.raises(saml_auth.SamlError, match="Destination"):
        saml_auth.process_acs_response(wrong_dest_b64, cfg)

    # Wrong Recipient (the Response's Destination is right, so the assertion's Recipient is what is refused)
    _, req_rec = saml_auth.build_authn_request(cfg)
    wrong_rec_b64 = _build_signed_saml_response_b64(
        idp_cert_pem=idp_cert_pem,
        idp_key_pem=idp_key_pem,
        in_response_to=req_rec,
        recipient="https://evil.example.com/acs",
        audience="https://hub.example.com/auth/saml/metadata.xml",
        destination="https://hub.example.com/auth/saml/acs",
    )
    with pytest.raises(saml_auth.SamlError, match="Recipient"):
        saml_auth.process_acs_response(wrong_rec_b64, cfg)

    # Bad signature (signed with wrong key)
    _, req_sig = saml_auth.build_authn_request(cfg)
    wrong_key_b64 = _build_signed_saml_response_b64(
        idp_cert_pem=other_cert_pem,
        idp_key_pem=other_key_pem,
        in_response_to=req_sig,
        recipient="https://hub.example.com/auth/saml/acs",
        audience="https://hub.example.com/auth/saml/metadata.xml",
    )
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(wrong_key_b64, cfg)

    # Tampered XML after valid signature
    _, req_tamper = saml_auth.build_authn_request(cfg)
    tampered_b64 = _build_signed_saml_response_b64(
        idp_cert_pem=idp_cert_pem,
        idp_key_pem=idp_key_pem,
        in_response_to=req_tamper,
        recipient="https://hub.example.com/auth/saml/acs",
        audience="https://hub.example.com/auth/saml/metadata.xml",
        tamper_after_sign=True,
    )
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(tampered_b64, cfg)


def test_saml_stops_when_demo_active(monkeypatch):
    monkeypatch.setattr(demo, "is_on", lambda: True)
    with pytest.raises(demo.NotInDemo):
        saml_auth.process_acs_response("ZHVtbXk=", {"sp_base_url": "https://hub.example.com", "idp_cert_pem": "x"})


def test_saml_signed_authn_request_and_idp_certs_rollover(pg_env):
    import cryptography  # noqa: F401
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    sp_cert_pem, _ = saml_auth.ensure_sp_keypair()
    cfg = {
        "sp_base_url": "https://hub.example.com",
        "idp_sso_url": "https://idp.example.com/sso",
        "sign_requests": True,
    }
    redirect_url, req_id = saml_auth.build_authn_request(cfg)
    assert req_id.startswith("fk_")
    parsed = urllib.parse.urlparse(redirect_url)
    qs = urllib.parse.parse_qs(parsed.query)
    assert "SigAlg" in qs
    assert "Signature" in qs
    assert qs["SigAlg"][0].endswith("#rsa-sha256")

    # Verify HTTP-Redirect signature against SP public key
    signed_query = (
        f"SAMLRequest={urllib.parse.quote(qs['SAMLRequest'][0], safe='')}"
        f"&SigAlg={urllib.parse.quote(qs['SigAlg'][0], safe='')}"
    ).encode("ascii")
    sp_cert = x509.load_pem_x509_certificate(sp_cert_pem.encode("ascii"))
    sp_cert.public_key().verify(
        base64.b64decode(qs["Signature"][0]),
        signed_query,
        padding.PKCS1v15(),
        hashes.SHA256(),
    )

    # Multi-cert idp_certs_pem rollover deduplicates and preserves order
    certs = saml_auth._idp_certs({"idp_certs_pem": ["CERT_A", "CERT_B", "CERT_A"], "idp_cert_pem": "CERT_C"})
    assert certs == ["CERT_A", "CERT_B", "CERT_C"]

    # process_acs_response accepts an assertion signed by the secondary cert (the enterprise extra: missing, it fails)
    import signxml  # noqa: F401
    import lxml.etree  # noqa: F401
    cert1, _ = _generate_self_signed_idp_keypair()
    cert2, key2 = _generate_self_signed_idp_keypair()
    rollover_cfg = {
        "sp_base_url": "https://hub.example.com",
        "idp_entity_id": "https://idp.example.com/metadata",
        "idp_sso_url": "https://idp.example.com/sso",
        "idp_certs_pem": [cert1, cert2],
    }
    _, rid = saml_auth.build_authn_request(rollover_cfg)
    resp_b64 = _build_signed_saml_response_b64(
        idp_cert_pem=cert2,
        idp_key_pem=key2,
        in_response_to=rid,
        recipient="https://hub.example.com/auth/saml/acs",
        audience="https://hub.example.com/auth/saml/metadata.xml",
    )
    info = saml_auth.process_acs_response(resp_b64, rollover_cfg)
    assert info["username"] == "alice"


def test_saml_encrypted_assertion_decryption(pg_env):
    from lxml import etree  # the enterprise extra: missing, the test fails (never skips)
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    import os

    sp_cert_pem, _ = saml_auth.ensure_sp_keypair()
    sp_cert = x509.load_pem_x509_certificate(sp_cert_pem.encode("ascii"))

    assertion_xml = (
        f'<saml:Assertion xmlns:saml="{saml_auth.SAML_NS}" ID="_enc_1" Version="2.0" '
        'IssueInstant="2026-01-01T00:00:00Z">'
        "<saml:Issuer>https://idp.example.com</saml:Issuer>"
        "<saml:Subject><saml:NameID>bob</saml:NameID></saml:Subject>"
        "</saml:Assertion>"
    ).encode("utf-8")

    cek = AESGCM.generate_key(bit_length=256)
    iv = os.urandom(12)
    ct = AESGCM(cek).encrypt(iv, assertion_xml, None)
    enc_cek = sp_cert.public_key().encrypt(
        cek,
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    )

    enc_assertion_xml = (
        f'<saml:EncryptedAssertion xmlns:saml="{saml_auth.SAML_NS}" '
        f'xmlns:xenc="{saml_auth.XENC_NS}" xmlns:xenc11="{saml_auth.XENC11_NS}" '
        f'xmlns:ds="{saml_auth.DS_NS}">'
        '<xenc:EncryptedData Type="http://www.w3.org/2001/04/xmlenc#Element">'
        f'<xenc:EncryptionMethod Algorithm="{saml_auth.XENC11_NS}aes256-gcm"/>'
        "<ds:KeyInfo>"
        "<xenc:EncryptedKey>"
        f'<xenc:EncryptionMethod Algorithm="{saml_auth.XENC11_NS}rsa-oaep">'
        f'<ds:DigestMethod Algorithm="{saml_auth.DS_NS}sha256"/>'
        f'<xenc11:MGF Algorithm="{saml_auth.XENC11_NS}mgf1sha256"/>'
        "</xenc:EncryptionMethod>"
        "<xenc:CipherData><xenc:CipherValue>"
        f"{base64.b64encode(enc_cek).decode('ascii')}"
        "</xenc:CipherValue></xenc:CipherData>"
        "</xenc:EncryptedKey>"
        "</ds:KeyInfo>"
        "<xenc:CipherData><xenc:CipherValue>"
        f"{base64.b64encode(iv + ct).decode('ascii')}"
        "</xenc:CipherValue></xenc:CipherData>"
        "</xenc:EncryptedData>"
        "</saml:EncryptedAssertion>"
    ).encode("utf-8")

    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    enc_el = etree.fromstring(enc_assertion_xml, parser=parser)
    decrypted = saml_auth._decrypt_encrypted_assertion(enc_el, parser, etree)
    assert decrypted.tag == f"{{{saml_auth.SAML_NS}}}Assertion"
    assert decrypted.attrib["ID"] == "_enc_1"
    name_el = decrypted.find(f".//{{{saml_auth.SAML_NS}}}NameID")
    assert name_el is not None and name_el.text == "bob"


def test_saml_slo_build_and_process_logout_request(pg_env):
    cfg = {
        "sp_base_url": "https://hub.example.com",
        "idp_entity_id": "https://idp.example.com/meta",
        "idp_slo_url": "https://idp.example.com/slo",
    }
    redirect_url, slo_id = saml_auth.build_logout_request(cfg, "alice@example.com", session_index="idx_42")
    assert slo_id.startswith("fk_slo_")
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(redirect_url).query)
    xml_str = zlib.decompress(base64.b64decode(qs["SAMLRequest"][0]), -zlib.MAX_WBITS).decode("utf-8")
    assert "<saml:NameID>alice@example.com</saml:NameID>" in xml_str
    assert "<samlp:SessionIndex>idx_42</samlp:SessionIndex>" in xml_str

    import signxml  # the enterprise extra: missing, the test fails (never skips)
    from lxml import etree
    # the IdP's LogoutRequest must be signed by its certificate, name this SP's logout URL and be fresh
    idp_cert_pem, idp_key_pem = _generate_self_signed_idp_keypair()
    cfg["idp_cert_pem"] = idp_cert_pem
    issue_instant = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    idp_logout_xml = (
        f'<samlp:LogoutRequest xmlns:samlp="{saml_auth.SAMLP_NS}" xmlns:saml="{saml_auth.SAML_NS}" '
        f'ID="_idp_slo_1" Version="2.0" IssueInstant="{issue_instant}" '
        'Destination="https://hub.example.com/auth/saml/logout">'
        "<saml:Issuer>https://idp.example.com/meta</saml:Issuer>"
        "<saml:NameID>alice@example.com</saml:NameID>"
        "<samlp:SessionIndex>idx_42</samlp:SessionIndex>"
        "</samlp:LogoutRequest>"
    ).encode("utf-8")
    with pytest.raises(saml_auth.SamlError, match="signature missing"):
        saml_auth.process_logout_request(base64.b64encode(idp_logout_xml).decode("ascii"), cfg)
    signer = signxml.XMLSigner(method=signxml.methods.enveloped, signature_algorithm="rsa-sha256",
                               digest_algorithm="sha256", c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#")
    signed = signer.sign(etree.fromstring(idp_logout_xml), key=idp_key_pem, cert=idp_cert_pem)
    b64_req = base64.b64encode(etree.tostring(signed)).decode("ascii")
    parsed_slo = saml_auth.process_logout_request(b64_req, cfg)
    assert parsed_slo["name_id"] == "alice@example.com"
    assert parsed_slo["session_index"] == "idx_42"
    assert parsed_slo["request_id"] == "_idp_slo_1"


def test_saml_assertion_id_replay_rejection(pg_env):
    st = get_store("service")
    assert st.write is not None
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=300)
    with st.write.task("signin") as tx:
        assert fed_repos.saml_assertion_claim(tx, "assert_unique_123", expires) is True
        assert fed_repos.saml_assertion_claim(tx, "assert_unique_123", expires) is False


def test_group_rules_priority_ldap_and_saml(pg_env, pg_role_conn):
    rules = [
        {"group": "admins", "role": "administrator"},
        {"group": "operators", "role": "operator"},
    ]
    pol = policy.load_policy()
    pol["ldap"].update({"group_rules": rules, "group_map": {"operators": "viewer"}, "default_role": "viewer"})
    pol["saml"].update({"group_rules": rules, "group_map": {"operators": "viewer"}, "default_role": "viewer"})
    policy.save_policy(pol)

    # Role mapping runs inside PostgreSQL policy.role_for_groups (kit-side _map_role deleted)
    with pg_role_conn("sw_api") as conn:
        assert conn.execute("SELECT policy.role_for_groups('ldap', ARRAY['operators','admins'])").fetchone()[0] == "administrator"
        assert conn.execute("SELECT policy.role_for_groups('saml', ARRAY['operators','admins'])").fetchone()[0] == "administrator"
        assert conn.execute("SELECT policy.role_for_groups('ldap', ARRAY['operators'])").fetchone()[0] == "operator"
        assert conn.execute("SELECT policy.role_for_groups('saml', ARRAY['unmapped'])").fetchone()[0] == "viewer"


def test_ldap_nested_groups_and_sync_user_status(monkeypatch):
    user_entry = _FakeEntry(
        "uid=alice,ou=users,dc=example,dc=com",
        {
            "uid": "alice",
            "displayName": "Alice",
            "mail": "alice@example.com",
            "memberOf": ["cn=direct,ou=groups,dc=example,dc=com"],
            "userAccountControl": "512",
        },
    )
    nested_entry = _FakeEntry(
        "cn=nested-admins,ou=groups,dc=example,dc=com",
        {"cn": "nested-admins", "distinguishedName": "cn=nested-admins,ou=groups,dc=example,dc=com"},
    )
    disabled_entry = _FakeEntry(
        "uid=bob,ou=users,dc=example,dc=com",
        {"uid": "bob", "memberOf": [], "userAccountControl": "514"},
    )

    cfg = {
        "url": "ldaps://ldap.example.com:636",
        "bind_dn": "cn=svc,dc=example,dc=com",
        "base_dn": "dc=example,dc=com",
        "nested_groups": True,
        "group_rules": [{"group": "cn=nested-admins,ou=groups,dc=example,dc=com", "role": "administrator"}],
        "default_role": "viewer",
    }

    # Custom fake ldap3 that returns user_entry on first search and nested_entry on nested group search
    search_calls = []

    class FakeConn:
        def __init__(self, server, **kwargs):
            self.entries = []

        def open(self):
            return True

        def bind(self):
            return True

        def unbind(self):
            return True

        def search(self, search_base, search_filter, attributes=None):
            search_calls.append(search_filter)
            if "1.2.840.113556.1.4.1941" in search_filter:
                self.entries = [nested_entry]
            elif "alice" in search_filter:
                self.entries = [user_entry]
            elif "bob" in search_filter:
                self.entries = [disabled_entry]
            else:
                self.entries = []
            return True

    fake_ldap3 = SimpleNamespace(
        Tls=lambda **kw: SimpleNamespace(**kw),
        Server=lambda url, **kw: SimpleNamespace(url=url, **kw),
        Connection=FakeConn,
        NONE=0,
    )
    monkeypatch.setattr(ldap_auth, "_import_ldap3", lambda: (fake_ldap3, _FakeLDAPException))

    res_alice = ldap_auth.sync_user_status("alice", cfg, bind_pw="svc-pw")
    assert res_alice is not None
    assert res_alice["active"] is True
    assert "cn=nested-admins,ou=groups,dc=example,dc=com" in res_alice["groups"]
    assert users.federated_role_for_groups(cfg, res_alice["groups"]) == "administrator"
    assert res_alice["display_name"] == "Alice"
    assert res_alice["email"] == "alice@example.com"
    assert any("1.2.840.113556.1.4.1941" in f for f in search_calls)

    res_bob = ldap_auth.sync_user_status("bob", cfg, bind_pw="svc-pw")
    assert res_bob is not None
    assert res_bob["active"] is False

    # no entry for the name and no stored DN to read: not proof of removal (F-070), the caller keeps the account
    with pytest.raises(ldap_auth.LdapError, match="no stored DN"):
        ldap_auth.sync_user_status("nobody", cfg, bind_pw="svc-pw")
