"""Supply chain and egress of the Enterprise module.

F-012: the test environment has the enterprise extra, no enterprise test can skip on a missing module, and SAML
signatures are checked with the real signxml. F-013: the extra comes from a hashed, == pinned requirements file inside
the release, installed with --require-hashes and wheels only. F-023: 0.8.0 runs no Spoolman service, so no
status or health view carries a Spoolman "open" check. F-029: the kit service's egress drop-in lists the configured endpoints'
addresses, never `any`, or only an egress proxy's.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import re
import socket
import ssl
import threading
import tomllib
from pathlib import Path

import pytest
from test_console_core import owned  # noqa: F401
from test_setup_page import env  # noqa: F401

from spoolwarden import apply, cli, config, helper as setup_helper, status
from spoolwarden.helper import ops_enterprise_policy
from spoolwarden.enterprise import acme_client, oidc_auth, policy, saml_auth, siem, users
from spoolwarden.enterprise.siem import transport as siem_transport
from spoolwarden.apply import egress as apply_egress, station_sync as apply_station_sync, systemd_units as apply_systemd_units

ROOT = Path(__file__).resolve().parents[2]
REQS = ROOT / "server" / "spoolwarden" / "enterprise-requirements.txt"


def _egress():
    """enterprise/egress.py is new with this fix: imported in the tests that use it, so the file still runs on
    the tree before it and each test fails there for its own reason."""
    from spoolwarden.enterprise import egress
    return egress


# ---------------------------------------------------------------- F-012: the extra is there, nothing skips

def test_the_test_environment_imports_signxml_lxml_and_ldap3():
    """Fails (ModuleNotFoundError) in a venv built from server[test,web] only, as CI and the test boxes had."""
    import ldap3
    import lxml.etree
    import signxml
    assert ldap3.Server and lxml.etree.fromstring and signxml.XMLVerifier


def test_the_recipes_install_the_enterprise_extra_from_the_hashed_file():
    for name in ("tools/testenv.sh", "tools/testenv.ps1"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "server[test,web,enterprise]" in text, name
        assert "--require-hashes --only-binary :all:" in text and "enterprise-requirements.txt" in text, name
    flow = (ROOT / ".github/workflows/server.yml").read_text(encoding="utf-8")
    assert flow.count("bash tools/testenv.sh") >= 3     # every server job runs the recipe, so it gets the extra


_PROBE = '''
import pytest

def test_skip():
    pytest.skip("no signxml")

@pytest.mark.skipif(True, reason="ModuleNotFoundError: No module named 'xmlsec'")
def test_skipif():
    pass

@pytest.mark.skipif(True, reason="POSIX only: no symlinks or fchown on Windows")
def test_windows_platform_skip():
    pass

@pytest.mark.skipif(True, reason="Windows only")
def test_saml_platform_skip():
    pass

@pytest.mark.xfail(reason="known")
def test_xfail():
    assert False

@pytest.mark.xfail(reason="known")
def test_xpass():
    pass

def test_importorskip():
    pytest.importorskip("no_such_module_g8")

def test_runs():
    pass
'''


def test_a_missing_module_skip_in_an_enterprise_test_fails_and_a_platform_skip_stays(tmp_path):
    """A skip does not fail the run (tools/testenv.sh), so a missing signxml used to pass silently. In
    test_enterprise_*.py the suite's conftest hooks fail a skip caused by a missing module or library, an xfail or
    xpass, and on Linux any skip of a SAML or LDAP test; a platform skip (POSIX only, on Windows) stays a skip, and
    other files keep their skips."""
    import os
    import subprocess
    import sys
    tests = Path(__file__).resolve().parent
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(
        "import importlib.util, sys\n"
        f"sys.path.insert(0, {str(tests)!r})\n"
        f"spec = importlib.util.spec_from_file_location('fk_suite_conftest', {str(tests / 'conftest.py')!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "for name in ('pytest_runtest_makereport', 'pytest_make_collect_report'):\n"
        "    if hasattr(mod, name):\n"
        "        globals()[name] = getattr(mod, name)\n", encoding="utf-8")
    (tmp_path / "test_enterprise_probe.py").write_text(_PROBE, encoding="utf-8")
    (tmp_path / "test_enterprise_modskip.py").write_text(
        "import pytest\npytest.importorskip('no_such_module_g8')\n", encoding="utf-8")
    (tmp_path / "test_other_probe.py").write_text("import pytest\n\ndef test_skip():\n    pytest.skip('fine here')\n",
                                                  encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "-c",
                        str(tmp_path / "pytest.ini"), "--rootdir", str(tmp_path), "-p", "no:randomly", "--continue-on-collection-errors", str(tmp_path)],
                       capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path)
    out = r.stdout + r.stderr
    failing = ["test_skip", "test_skipif", "test_xfail", "test_xpass", "test_importorskip"]
    if sys.platform.startswith("linux"):
        failing.append("test_saml_platform_skip")     # on Linux a SAML or LDAP test may not skip at all
        failing.append("test_windows_platform_skip")  # and a POSIX reason does not hold on Linux (E8c)
    for name in failing:
        assert re.search(rf"^(FAILED|ERROR) test_enterprise_probe\.py::{name}\b", out, re.M), (name, out[-3000:])
    assert re.search(r"^PASSED test_enterprise_probe\.py::test_runs\b", out, re.M), out[-3000:]
    assert re.search(r"^ERROR test_enterprise_modskip\.py", out, re.M), out[-3000:]
    if not sys.platform.startswith("linux"):
        assert re.search(r"^SKIPPED .*test_enterprise_probe\.py:\d+: POSIX only", out, re.M), out[-3000:]
    assert re.search(r"^SKIPPED .*test_other_probe\.py", out, re.M), out[-3000:]
    assert "may not skip or xfail" in out and r.returncode == 1


# ---------------------------------------------------------------- F-012: SAML signatures with the real signxml

SP = "https://hub.example.com"
ACS = f"{SP}/auth/saml/acs"
AUDIENCE = f"{SP}/auth/saml/metadata.xml"
IDP = "https://idp.example.com/metadata"
DS = "http://www.w3.org/2000/09/xmldsig#"


def _keypair():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "g8 test IdP")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=30)).sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode("ascii"))


@pytest.fixture(scope="module")
def idp():
    return _keypair()


def _cfg(cert_pem: str) -> dict:
    return {"sp_base_url": SP, "idp_sso_url": "https://idp.example.com/sso", "idp_cert_pem": cert_pem,
            "idp_entity_id": IDP, "role_attr": "groups", "group_map": {"admins": "administrator"},
            "default_role": "viewer"}


def _assertion(req_id: str, name_id: str, aid: str, groups=("staff",)) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    t = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    nb = (now - dt.timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    na = (now + dt.timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%SZ")
    vals = "".join(f"<saml:AttributeValue>{g}</saml:AttributeValue>" for g in groups)
    return (f'<saml:Assertion xmlns:saml="{saml_auth.SAML_NS}" ID="{aid}" Version="2.0" IssueInstant="{t}">'
            f"<saml:Issuer>{IDP}</saml:Issuer>"
            f"<saml:Subject><saml:NameID>{name_id}</saml:NameID>"
            f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
            f'<saml:SubjectConfirmationData NotOnOrAfter="{na}" Recipient="{ACS}" InResponseTo="{req_id}"/>'
            f"</saml:SubjectConfirmation></saml:Subject>"
            f'<saml:Conditions NotBefore="{nb}" NotOnOrAfter="{na}"><saml:AudienceRestriction>'
            f"<saml:Audience>{AUDIENCE}</saml:Audience></saml:AudienceRestriction></saml:Conditions>"
            f'<saml:AttributeStatement><saml:Attribute Name="groups">{vals}</saml:Attribute>'
            f"</saml:AttributeStatement></saml:Assertion>")


def _response(req_id: str, inner: str, rid: str = "resp_1", extensions: str = "") -> str:
    t = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ext = f"<samlp:Extensions>{extensions}</samlp:Extensions>" if extensions else ""
    return (f'<samlp:Response xmlns:samlp="{saml_auth.SAMLP_NS}" xmlns:saml="{saml_auth.SAML_NS}" ID="{rid}" '
            f'Version="2.0" IssueInstant="{t}" Destination="{ACS}" InResponseTo="{req_id}">'
            f"<saml:Issuer>{IDP}</saml:Issuer>{ext}"
            f'<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
            f"{inner}</samlp:Response>")


def _signer(alg="rsa-sha256", digest="sha256", allow_sha1=False):
    import signxml

    class Signer(signxml.XMLSigner):
        def check_deprecated_methods(self):     # an attacker's (or an old IdP's) SHA-1 signature
            if not allow_sha1:
                super().check_deprecated_methods()
    return Signer(method=signxml.methods.enveloped, signature_algorithm=alg, digest_algorithm=digest,
                  c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#")


def _signed(xml: str, idp, ref: str, **signer) -> str:
    """`xml` (one element) signed enveloped, the reference naming its ID; returned as text."""
    from lxml import etree
    cert, key = idp
    el = etree.fromstring(xml.encode("utf-8"))
    out = _signer(**signer).sign(el, key=key, cert=cert, reference_uri=f"#{ref}", id_attribute="ID")
    return etree.tostring(out, encoding="unicode")


def _b64(xml: str) -> str:
    return base64.b64encode(xml.encode("utf-8")).decode("ascii")


def _req(cfg) -> str:
    return saml_auth.build_authn_request(cfg)[1]


def test_saml_a_valid_assertion_signature_is_accepted(idp, pg_store):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a1", groups=("admins",)), idp, "a1")
    info = saml_auth.process_acs_response(_b64(_response(rid, signed)), cfg)
    assert info["issuer"] == IDP and info["subject"] == "ext-alice"
    assert info["groups"] == ["admins"]
    assert users.federated_role_for_groups(cfg, info["groups"]) == "administrator"


def test_saml_a_valid_response_signature_is_accepted(idp, pg_store):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_response(rid, _assertion(rid, "ext-bob", "a2")), idp, "resp_1")
    info = saml_auth.process_acs_response(_b64(signed), cfg)
    assert info["issuer"] == IDP and info["subject"] == "ext-bob"


def test_saml_an_unsigned_response_is_refused(idp, pg_store):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(_b64(_response(rid, _assertion(rid, "ext-alice", "a3"))), cfg)


def test_saml_a_signature_of_another_key_is_refused(idp, pg_store):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a4"), _keypair(), "a4")
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(_b64(_response(rid, signed)), cfg)


def test_saml_a_changed_signed_assertion_is_refused(idp, pg_store):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a5"), idp, "a5").replace("ext-alice", "ext-mallory")
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(_b64(_response(rid, signed)), cfg)


@pytest.mark.parametrize("alg,digest", [("rsa-sha1", "sha1"), ("rsa-sha256", "sha1"), ("rsa-sha1", "sha256")])
def test_saml_a_sha1_signature_or_digest_is_refused(idp, alg, digest, pg_store):
    """A genuine signature by the IdP's own key, made with SHA-1: weak, so refused."""
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a6"), idp, "a6", alg=alg, digest=digest, allow_sha1=True)
    assert "sha1" in signed
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(_b64(_response(rid, signed)), cfg)


def _with_signature_method(signed: str, algorithm: str, value: bytes | None) -> str:
    from lxml import etree
    root = etree.fromstring(signed.encode("utf-8"))
    sig = root.find(f".//{{{DS}}}Signature")
    si = sig.find(f"{{{DS}}}SignedInfo")
    si.find(f"{{{DS}}}SignatureMethod").set("Algorithm", algorithm)
    c14n = etree.tostring(si, method="c14n", exclusive=True)
    sig.find(f"{{{DS}}}SignatureValue").text = base64.b64encode(value(c14n) if value else b"").decode("ascii")
    return etree.tostring(root, encoding="unicode")


@pytest.mark.parametrize("algorithm", ["http://www.w3.org/2001/04/xmldsig-more#hmac-sha256", "none", ""])
def test_saml_an_hmac_or_no_algorithm_is_refused(idp, algorithm, pg_store):
    """HMAC keyed with the IdP's public certificate (key confusion), an unknown "none" and an empty algorithm."""
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-mallory", "a7"), idp, "a7")
    forged = _with_signature_method(
        signed, algorithm, (lambda data: hmac.new(idp[0].encode("ascii"), data, hashlib.sha256).digest())
        if "hmac" in algorithm else None)
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(_b64(_response(rid, forged)), cfg)


def _refused_as_wrapped(b64: str, cfg: dict) -> None:
    """A Response with more than one Assertion or EncryptedAssertion, anywhere in it, is refused before any of it is
    used (before: it was accepted as the signed subject)."""
    with pytest.raises(saml_auth.SamlError, match="exactly one Assertion"):
        saml_auth.process_acs_response(b64, cfg)


def test_saml_wrapping_a_duplicated_assertion_is_refused(idp, pg_store):
    cfg = _cfg(idp[0])
    for evil_first in (True, False):
        rid = _req(cfg)
        aid = f"a8-{int(evil_first)}"
        signed = _signed(_assertion(rid, "ext-alice", aid), idp, aid)
        evil = _assertion(rid, "ext-mallory", f"evil1-{int(evil_first)}", groups=("admins",))
        _refused_as_wrapped(_b64(_response(rid, evil + signed if evil_first else signed + evil)), cfg)


def test_saml_wrapping_a_moved_assertion_is_refused(idp, pg_store):
    """The signed assertion moved into samlp:Extensions, an unsigned one where the SP looks."""
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a9"), idp, "a9")
    evil = _assertion(rid, "ext-mallory", "evil2", groups=("admins",))
    _refused_as_wrapped(_b64(_response(rid, evil, extensions=signed)), cfg)


def test_saml_wrapping_an_assertion_with_the_signed_id_is_refused(idp, pg_store):
    """An unsigned assertion carrying the signed one's ID, before it."""
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a10"), idp, "a10")
    evil = _assertion(rid, "ext-mallory", "a10", groups=("admins",))
    _refused_as_wrapped(_b64(_response(rid, evil + signed)), cfg)


def test_saml_wrapping_a_signed_response_inside_an_unsigned_one_is_refused(idp, pg_store):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed_resp = _signed(_response(rid, _assertion(rid, "ext-alice", "a11")), idp, "resp_1")
    signed_resp = re.sub(r"^<\?xml[^>]*>", "", signed_resp)
    outer = _response(rid, _assertion(rid, "ext-mallory", "evil3", groups=("admins",)), rid="resp_evil",
                      extensions=signed_resp)
    _refused_as_wrapped(_b64(outer), cfg)


def test_saml_an_encrypted_and_a_plain_assertion_together_are_refused(idp, pg_store):
    """Counted before anything is decrypted: an EncryptedAssertion next to a signed plain one."""
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a12"), idp, "a12")
    enc = f'<saml:EncryptedAssertion xmlns:saml="{saml_auth.SAML_NS}"><x/></saml:EncryptedAssertion>'
    _refused_as_wrapped(_b64(_response(rid, enc + signed)), cfg)


# ---------------------------------------------------------------- F-012: LDAP with the real ldap3 library

LDAP_CFG = {"url": "ldaps://dc.corp.example:636", "bind_dn": "cn=svc,dc=corp,dc=example",
            "base_dn": "dc=corp,dc=example", "group_map": {"cn=admins,dc=corp,dc=example": "administrator"},
            "default_role": "viewer", "verify_tls": True}
LDAP_DIT = {
    "cn=svc,dc=corp,dc=example": {"objectClass": ["person"], "cn": "svc", "userPassword": "svc-pw"},
    "uid=alice,ou=people,dc=corp,dc=example": {
        "objectClass": ["person"], "uid": "alice", "cn": "Alice A", "displayName": "Alice",
        "mail": "alice@corp.example", "userPassword": "alice-pw", "memberOf": ["cn=admins,dc=corp,dc=example"],
        "entryUUID": "8a1f5e2c-3d4b-4c6a-9e7f-2b1c0d9e8f7a"},
    "uid=bob,ou=people,dc=corp,dc=example": {
        "objectClass": ["person"], "uid": "bob", "cn": "Bob B", "userPassword": "bob-pw",
        "entryUUID": "5c4b3a29-1e0f-4d8c-b7a6-9f8e7d6c5b4a"},
}


@pytest.fixture
def real_ldap(monkeypatch):
    """The real ldap3 Server, Connection, filters, search and bind, over its in-memory directory (MOCK_SYNC) instead
    of a socket. Returns the connections ldap_auth made."""
    import ldap3
    made = []
    real = ldap3.Connection

    def connection(server, **kw):
        conn = real(server, client_strategy=ldap3.MOCK_SYNC, **kw)
        for dn, attrs in LDAP_DIT.items():
            conn.strategy.add_entry(dn, attrs)      # one directory per Server object; a second add is a no-op
        made.append(conn)
        return conn
    monkeypatch.setattr(ldap3, "Connection", connection)
    return made


def test_ldap_service_bind_search_and_user_bind_with_the_real_library(real_ldap):
    from spoolwarden.enterprise import ldap_auth
    info = ldap_auth.authenticate_ldap("alice", "alice-pw", dict(LDAP_CFG), bind_pw="svc-pw")
    # keyed on the directory plus the entry's stable id (F-120, ldap.id_attribute auto); the DN is the bind hint
    assert info["issuer"] == "ldap:dc.corp.example"
    assert info["subject"] == "entryUUID:8a1f5e2c-3d4b-4c6a-9e7f-2b1c0d9e8f7a"
    assert info["dn"] == "uid=alice,ou=people,dc=corp,dc=example"
    assert info["groups"] == ["cn=admins,dc=corp,dc=example"]
    assert users.federated_role_for_groups(LDAP_CFG, info["groups"]) == "administrator"
    assert info["email"] == "alice@corp.example"
    assert [c.user for c in real_ldap] == ["cn=svc,dc=corp,dc=example", "uid=alice,ou=people,dc=corp,dc=example"]


def test_ldap_a_wrong_password_a_wrong_service_password_or_a_filter_injection_is_refused(real_ldap):
    from spoolwarden.enterprise import ldap_auth
    with pytest.raises(ldap_auth.LdapError, match="Invalid username or password"):
        ldap_auth.authenticate_ldap("alice", "nope", dict(LDAP_CFG), bind_pw="svc-pw")
    with pytest.raises(ldap_auth.LdapError, match="bind failed"):
        ldap_auth.authenticate_ldap("alice", "alice-pw", dict(LDAP_CFG), bind_pw="wrong")
    for name in ("*", "al*", "alice)(uid=*", "*)(|(uid=bob"):
        with pytest.raises(ldap_auth.LdapError, match="Invalid username or password"):
            ldap_auth.authenticate_ldap(name, "alice-pw", dict(LDAP_CFG), bind_pw="svc-pw")


def test_ldap_connections_never_follow_referrals(real_ldap):
    """A referral would carry the bind to a server the directory names; before, ldap3's default (follow) was kept."""
    from spoolwarden.enterprise import ldap_auth
    ldap_auth.authenticate_ldap("bob", "bob-pw", dict(LDAP_CFG), bind_pw="svc-pw")
    assert real_ldap and all(c.auto_referrals is False for c in real_ldap)


def _tls_cert(san):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "g8 ldap test")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=1)).add_extension(x509.SubjectAlternativeName([san]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True).sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode("ascii"))


def _tls_listener(tmp_path, cert_pem, key_pem) -> int:
    """One TLS connection on this machine: the handshake, then it closes (no LDAP behind it)."""
    (tmp_path / "c.pem").write_text(cert_pem + key_pem, encoding="ascii")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(tmp_path / "c.pem"))
    if socket.has_dualstack_ipv6():     # "localhost" may be tried as ::1 first
        srv = socket.create_server(("::", 0), family=socket.AF_INET6, dualstack_ipv6=True)
    else:
        srv = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = srv.accept()
        try:
            with ctx.wrap_socket(conn, server_side=True) as s:
                s.recv(1024)
        except (OSError, ssl.SSLError):
            pass
        srv.close()
    threading.Thread(target=serve, daemon=True).start()
    return srv.getsockname()[1]


def test_ldaps_checks_the_server_name_against_its_certificate(tmp_path, monkeypatch):
    """Real ldap3 over a real TLS socket: a trusted certificate for another name is refused; one for this name passes
    the TLS step (and then fails at the bind, there being no LDAP server behind it). The listener is on this machine,
    which enterprise egress refuses (F-082): the egress filter is lifted here, the name check is what is tested."""
    from cryptography import x509
    from spoolwarden.enterprise import egress, ldap_auth
    monkeypatch.setattr(ldap_auth, "_check_host", lambda host: None)
    monkeypatch.setattr(egress, "refused_address", lambda ip: None)
    wrong_cert, wrong_key = _tls_cert(x509.DNSName("other.example"))
    port = _tls_listener(tmp_path, wrong_cert, wrong_key)
    cfg = {**LDAP_CFG, "url": f"ldaps://localhost:{port}"}
    with pytest.raises(ldap_auth.LdapError) as bad:
        ldap_auth.test_connection(cfg, bind_pw="svc-pw", ca_pem=wrong_cert)
    assert re.search(r"match|hostname", str(bad.value), re.I), str(bad.value)
    good_cert, good_key = _tls_cert(x509.DNSName("localhost"))
    port = _tls_listener(tmp_path, good_cert, good_key)
    cfg = {**LDAP_CFG, "url": f"ldaps://localhost:{port}"}
    with pytest.raises(ldap_auth.LdapError) as other:
        ldap_auth.test_connection(cfg, bind_pw="svc-pw", ca_pem=good_cert)
    assert not re.search(r"match|hostname|certificate", str(other.value), re.I), str(other.value)


# ---------------------------------------------------------------- F-013: hashed pins inside the release

def _requirements() -> dict[str, tuple[str, list[str]]]:
    """name -> (version, hashes) from the file; every requirement line must be `name==version`."""
    text = REQS.read_text(encoding="utf-8")
    joined = re.sub(r"\\\s*\n\s*", " ", "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#")))
    out = {}
    for line in filter(None, (ln.strip() for ln in joined.splitlines())):
        m = re.fullmatch(r"([A-Za-z0-9_.-]+)==([0-9][A-Za-z0-9.]*)(?:\s*;[^-]*)?((?:\s+--hash=sha256:[0-9a-f]{64})+)",
                         line)
        assert m, f"not an == pin with sha256 hashes: {line[:100]}"
        out[m[1].lower()] = (m[2], re.findall(r"sha256:([0-9a-f]{64})", m[3]))
    return out


def test_every_enterprise_requirement_is_pinned_with_hashes():
    reqs = _requirements()
    assert {"ldap3", "signxml", "lxml", "pyasn1", "cryptography", "cffi", "pycparser", "certifi"} <= set(reqs)
    assert all(h for _, h in reqs.values())
    extra = tomllib.loads((ROOT / "server/pyproject.toml").read_text(encoding="utf-8"))["project"][
        "optional-dependencies"]["enterprise"]
    for spec in extra:          # the pins satisfy the extra's floors
        name, floor = re.fullmatch(r"([a-z0-9-]+)>=([0-9.]+)", spec).groups()
        assert tuple(map(int, reqs[name][0].split(".")[:2])) >= tuple(map(int, floor.split(".")[:2])), spec


def test_the_pins_the_base_install_is_held_to_satisfy_the_base_requirements():
    """install.sh installs `[station,web]` with the lock's pins as constraints; a pin outside a range anywhere in that
    tree (the program's own, or an installed dependency's Requires-Dist, followed to any depth and through the extras a
    requirement asks for, as mcp -> pyjwt[crypto] -> cryptography) would make that install fail in every mode, so each
    pin is checked against every range that names it. Offline: the test venv's metadata. The test venv has no
    `[station]` extra; nothing else may be missing, so the station packages are the only subtrees not followed (the
    release checklist's network `pip install --dry-run -c <pins>` covers them)."""
    import importlib.metadata as md
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    pins = {canonicalize_name(n): v for n, (v, _) in _requirements().items()}   # PEP 503 names: `_` and `-` match
    project = tomllib.loads((ROOT / "server/pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras = project["optional-dependencies"]
    station = {canonicalize_name(Requirement(r).name) for r in extras["station"]}   # not installed in the test venv
    todo = [Requirement(r) for r in project["dependencies"]]
    todo += [Requirement(r) for e in ("station", "web") for r in extras[e]]
    installed = {canonicalize_name(d.metadata["Name"]): d for d in md.distributions()}   # the venv's distributions
    followed: set[tuple[str, frozenset]] = set()                                # (distribution, extras) already followed
    checked: set[str] = set()                                                   # pinned names some range was tested on
    absent: set[str] = set()                                                    # required here but not installed
    while todo:
        req = todo.pop()
        name = canonicalize_name(req.name)
        if req.marker is not None and not req.marker.evaluate({"extra": ""}):
            continue
        if name in pins:
            assert req.specifier.contains(pins[name], prereleases=True), f"{req}: the lock pins {name}=={pins[name]}"
            checked.add(name)
        key = (name, frozenset(canonicalize_name(x) for x in req.extras))
        if key in followed:
            continue
        followed.add(key)
        dist = installed.get(name)
        if dist is None:
            absent.add(name)
            continue
        for line in dist.requires or []:
            dep = Requirement(line)
            wanted = ["", *req.extras]                                          # the extras this requirement asks for
            if dep.marker is None or any(dep.marker.evaluate({"extra": x}) for x in wanted):
                dep.marker = None                                               # its own markers are settled above
                todo.append(dep)
    assert absent <= station, f"required but not installed, and not a station package: {sorted(absent - station)}"
    assert {"cryptography", "certifi", "pyjwt"} <= checked, checked            # certifi: httpx; pyjwt[crypto]: mcp


PREVIOUS_LOCK = Path(__file__).resolve().parent / "enterprise_lock_previous_release.txt"   # the last release's pins


def test_the_new_lock_never_lowers_a_pin_of_the_previous_release():
    """B-EP6: `modules apply` refuses a lock whose pin is below what a Hub already has, so a release whose lock lowers
    a pin stops apply on every Enterprise Hub that took the earlier lock. The previous lock is a committed copy (names
    and versions, from the v0.7.7 tag), not `git show`: the test boxes stage the tree without .git. Refresh the copy
    at each release; an empty or missing copy fails, it never passes vacuously."""
    from packaging.utils import canonicalize_name
    from packaging.version import Version
    assert PREVIOUS_LOCK.is_file(), f"{PREVIOUS_LOCK.name} is missing: commit the previous release's pins"
    previous = {}
    for line in PREVIOUS_LOCK.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, _, version = line.strip().partition("==")
            previous[canonicalize_name(name)] = version
    assert len(previous) >= 10, f"the previous lock copy holds {len(previous)} pins; expected the whole lock"
    current = {canonicalize_name(n): v for n, (v, _) in _requirements().items()}
    lowered = {n: (v, current[n]) for n, v in previous.items() if n in current and Version(current[n]) < Version(v)}
    assert not lowered, f"the lock lowers pins of the previous release (previous, now): {lowered}"


def test_the_requirements_file_is_package_data_so_the_signed_release_carries_it():
    """The wheel is inside the tarball whose hash SHA256SUMS.sig signs (tools/make_release.sh, release.py)."""
    assert apply_egress.ENTERPRISE_REQUIREMENTS.samefile(REQS)
    data = tomllib.loads((ROOT / "server/pyproject.toml").read_text(encoding="utf-8"))
    assert "enterprise-requirements.txt" in data["tool"]["setuptools"]["package-data"]["spoolwarden"]
    assert "uv build --wheel server" in (ROOT / "tools/make_release.sh").read_text(encoding="utf-8")


def test_modules_apply_installs_the_extra_with_require_hashes_and_wheels_only(tmp_path, monkeypatch, capsys):
    """Before: nothing ran when the modules imported, else `pip install -c <installed> ldap3>=2.9 ...`."""
    ran: list[list[str]] = []
    ex = apply._Exec(ran.append, tmp_path, tmp_path)
    monkeypatch.setattr(ex, "dry", False)
    apply_egress._enterprise_deps(ex)
    assert len(ran) == 1, ran
    cmd = ran[0]
    assert cmd[1:4] == ["-m", "pip", "install"]
    assert "--require-hashes" in cmd and cmd[cmd.index("--only-binary") + 1] == ":all:"
    assert cmd[cmd.index("-r") + 1] == str(apply_egress.ENTERPRISE_REQUIREMENTS)
    assert "-c" not in cmd and not any(">=" in c for c in cmd)


def test_a_failed_hashed_install_is_a_warning_not_an_unpinned_retry(tmp_path, monkeypatch, capsys):
    import subprocess
    ran: list[list[str]] = []

    def fail(cmd):
        ran.append(cmd)
        raise subprocess.CalledProcessError(1, cmd)
    ex = apply._Exec(fail, tmp_path, tmp_path)
    monkeypatch.setattr(ex, "dry", False)
    apply_egress._enterprise_deps(ex)
    assert len(ran) == 1 and "warning" in capsys.readouterr().out


# ---------------------------------------------------------------- F-023 / I6: no Spoolman service, so no bind address to warn about

def _enterprise_on():
    c = config.load()
    c["modules"]["enterprise"] = True
    config.save(c)
    return config.load()


def test_there_is_no_open_inventory_service_check_and_no_unit_helper(owned):  # noqa: F811
    """0.8.0 runs no Spoolman service: no `spoolman.open` check row in any view, and apply has no Spoolman drop-in."""
    cfg = _enterprise_on()
    assert not [r for r in status.collect(cfg) if r.key == "spoolman.open"]
    assert not hasattr(apply_systemd_units, "spoolman_dropin")


def test_no_warning_with_the_module_off(owned):  # noqa: F811
    c = config.load()
    c["modules"]["enterprise"] = False
    config.save(c)
    assert not [r for r in status.collect(config.load()) if r.key == "spoolman.open"]


# ---------------------------------------------------------------- F-029 / I8: egress to the endpoints only

def _pol(**over) -> dict:
    pol = policy._normalize_policy({})
    for section, values in over.items():
        pol[section].update(values)
    return pol


def _no_dns(host):
    raise AssertionError(f"a name lookup for {host}")


def test_ldap_on_with_host_10_1_2_3_allows_10_1_2_3_and_never_any(tmp_path, monkeypatch, pg_store):
    """The reviewer's case through the apply step itself: before, the drop-in said IPAddressAllow=any."""
    policy.save_policy(_pol(toggles={"ldap_sso": True}, ldap={"url": "ldaps://10.1.2.3:636"}))
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    apply.execute([apply.Action("enterprise_egress_dropin", "on")], run=lambda cmd: None, resources=tmp_path,
                  root=tmp_path)
    text = (tmp_path / apply_systemd_units.ENTERPRISE_EGRESS_DROPIN.lstrip("/")).read_text(encoding="utf-8")
    assert "IPAddressAllow=10.1.2.3\n" in text
    assert not re.search(r"\bany\b", text)


def test_every_configured_endpoint_is_resolved_and_listed():
    pol = _pol(toggles={"ldap_sso": True, "oidc_sso": True, "acme_enabled": True, "siem_forwarding": True},
               ldap={"url": "ldaps://dc.corp.example"}, oidc={"issuer_url": "https://login.example.com/t"},
               acme={"directory_url": "https://acme.example.org/directory"},
               siem={"syslog_host": "siem.example.net", "webhook_url": "https://hook.example.io/in"})
    table = {"dc.corp.example": ["10.9.9.9"], "login.example.com": ["198.51.100.1", "2001:db8::1"],
             "tokens.example.com": ["198.51.100.2"], "acme.example.org": ["203.0.113.3"],
             "siem.example.net": ["203.0.113.4"], "hook.example.io": ["203.0.113.5"]}
    text, notes = apply.enterprise_egress_text(
        pol, resolve=lambda h: table[h],
        discover=lambda issuer: {"token_endpoint": "https://tokens.example.com/t", "jwks_uri": "https://login.example.com/k"})
    allow = re.search(r"^IPAddressAllow=(.*)$", text, re.M)[1].split()
    assert sorted(allow) == sorted(a for v in table.values() for a in v) and not notes


def test_an_endpoint_that_does_not_resolve_gets_no_address_and_a_note():
    pol = _pol(toggles={"oidc_sso": True}, oidc={"issuer_url": "https://gone.example"})

    def nx(host):
        raise socket.gaierror("Name or service not known")
    text, notes = apply.enterprise_egress_text(pol, resolve=nx)
    assert text is None and "gone.example" in notes[0]
    text, _ = apply.enterprise_egress_text(pol, resolve=lambda h: ["0.0.0.0", "::"])
    assert text is None                         # an unspecified address would be every address


def test_toggles_off_need_no_drop_in():
    assert apply.enterprise_egress_text(_pol(ldap={"url": "ldaps://10.1.2.3"}), resolve=_no_dns) == (None, [])


def test_with_an_egress_proxy_only_the_proxy_and_ldap_are_allowed():
    pol = _pol(toggles={"oidc_sso": True, "siem_forwarding": True, "ldap_sso": True},
               oidc={"issuer_url": "https://login.example.com"}, siem={"webhook_url": "https://hook.example.io/"},
               ldap={"url": "ldaps://10.1.2.3"}, network={"egress_proxy": "192.0.2.10:3128"})
    text, notes = apply.enterprise_egress_text(pol, resolve=apply_station_sync.default_resolve,
                                               discover=lambda i: pytest.fail("no discovery through a proxy"))
    assert re.search(r"^IPAddressAllow=(.*)$", text, re.M)[1].split() == ["10.1.2.3", "192.0.2.10"] and not notes


def test_the_egress_proxy_is_a_policy_field_checked_and_kept(pg_store):
    egress = _egress()
    saved = policy.save_policy(_pol(network={"egress_proxy": "proxy.corp:3128"}))
    assert saved["network"]["egress_proxy"] == "proxy.corp:3128"
    assert policy.load_policy()["network"]["egress_proxy"] == "proxy.corp:3128"
    assert policy.DEFAULTS["network"]["egress_proxy"] == ""
    for bad in ("http://proxy:3128", "proxy", "proxy:0", "0.0.0.0:3128", "a b:1", "::1:3128", "user@proxy:3128"):
        with pytest.raises(policy.PolicyError, match="egress_proxy"):
            policy._normalize_policy({"network": {"egress_proxy": bad}})
    assert egress.parse_proxy("[2001:db8::5]:8080") == ("2001:db8::5", 8080)


def test_a_saved_change_of_the_endpoints_starts_the_apply_that_rewrites_the_drop_in(env, pg_store):  # noqa: F811
    applied = env
    # a new policy keeps administrators local, and a save needs a local administrator for that
    users.create_user("boss", "administrator", password="Tq7-zebra-lantern-91")
    ops_enterprise_policy._enterprise_policy_set({"toggles": {"ldap_sso": True}, "ldap": {"url": "ldaps://10.1.2.3"}})
    assert applied == [True]
    ops_enterprise_policy._enterprise_policy_set({"sessions": {"browser_idle_s": 3600}})
    assert applied == [True]                    # nothing the drop-in is made from changed
    ops_enterprise_policy._enterprise_policy_set({"ldap": {"url": "ldaps://10.1.2.4"}})
    assert applied == [True, True]


class _Proxy:
    """A one-connection HTTP CONNECT proxy on 127.0.0.1 that answers `status`, then echoes."""

    def __init__(self, status=b"200 Connection established"):
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.status, self.request = status, b""
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        conn, _ = self.srv.accept()
        with conn:
            while b"\r\n\r\n" not in self.request:
                self.request += conn.recv(1024)
            conn.sendall(b"HTTP/1.1 " + self.status + b"\r\n\r\n")
            if self.status.startswith(b"200"):
                conn.sendall(conn.recv(1024))


def test_create_connection_tunnels_to_the_pinned_address_through_the_proxy():
    egress = _egress()
    px = _Proxy()
    with egress.create_connection(("203.0.113.7", 6514), 5, proxy=("127.0.0.1", px.port)) as s:
        s.sendall(b"ping")
        assert s.recv(16) == b"ping"
    assert px.request.startswith(b"CONNECT 203.0.113.7:6514 HTTP/1.1\r\n")


def test_a_proxy_that_refuses_connect_is_a_failed_connection():
    egress = _egress()
    px = _Proxy(b"403 Forbidden")
    with pytest.raises(egress.EgressError, match="403"):
        egress.create_connection(("203.0.113.7", 443), 5, proxy=("127.0.0.1", px.port))


def test_create_connection_reads_the_saved_proxy(monkeypatch, pg_store):
    egress = _egress()
    px = _Proxy()
    policy.save_policy(_pol(network={"egress_proxy": f"{PROXY_IP}:{px.port}"}))
    _proxy_is_local(monkeypatch, px.port)
    egress.create_connection(("2001:db8::9", 443), 5).close()
    assert px.request.startswith(b"CONNECT [2001:db8::9]:443 HTTP/1.1\r\n")


@pytest.mark.parametrize("module", [oidc_auth, acme_client, siem_transport])
def test_the_https_clients_connect_through_egress(module, monkeypatch, pg_store):
    egress = _egress()
    seen = []

    def record(address, *a, **k):
        seen.append(address)
        raise OSError("recorded")
    monkeypatch.setattr(egress, "create_connection", record)
    conn = module._PinnedHTTPSConnection("idp.example", 443, pinned_ip="198.51.100.7",
                                         context=ssl.create_default_context())
    with pytest.raises(OSError, match="recorded"):
        conn.connect()
    assert seen == [("198.51.100.7", 443)]


def test_siem_syslog_connects_through_egress(monkeypatch, pg_store):
    egress = _egress()
    seen = []

    def record(address, *a, **k):
        seen.append(address)
        raise OSError("recorded")
    monkeypatch.setattr(egress, "create_connection", record)
    with pytest.raises(OSError, match="recorded"):
        siem_transport._send_syslog({"kind": "x"}, {"syslog_host": "203.0.113.9", "syslog_port": 6514, "syslog_tls": True})
    assert seen == [("203.0.113.9", 6514)]


# ---------------------------------------------------------------- F-029 rework: host names to the proxy, checked text

def _no_local_dns(monkeypatch):
    """Names do not resolve here (a Hub whose DNS only the proxy has); literal addresses still do."""
    import ipaddress as ipa
    real = socket.getaddrinfo

    def refuse(host, *a, **k):
        try:
            ipa.ip_address(str(host))
        except ValueError:
            raise socket.gaierror("this Hub has no outside DNS") from None
        return real(host, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


# A loopback proxy is refused (F-082): the saved proxy is a documentation address, and the tests that connect send it
# to the local _Proxy (_proxy_is_local).
PROXY_IP = "192.0.2.10"


def _with_proxy(port: int = 3128) -> None:
    policy.save_policy(_pol(network={"egress_proxy": f"{PROXY_IP}:{port}"}))


def _proxy_is_local(monkeypatch, port: int) -> None:
    real = socket.create_connection

    def connect(address, *a, **k):
        if tuple(address) == (PROXY_IP, port):
            address = ("127.0.0.1", port)
        return real(address, *a, **k)
    monkeypatch.setattr(socket, "create_connection", connect)


def test_with_a_proxy_the_clients_leave_names_to_it(monkeypatch, pg_store):
    """Before: every client resolved the name itself first (failing without outside DNS) and sent the proxy an IP."""
    _with_proxy()
    _no_local_dns(monkeypatch)
    assert oidc_auth._resolve_and_pin_ip("https://login.example.com/t") == "login.example.com"
    assert acme_client._resolve_and_pin_ip("https://acme.example.org/directory") == "acme.example.org"
    assert siem_transport._validate_syslog_host("siem.example.net", 6514) == "siem.example.net"
    assert siem_transport._validate_webhook_url("https://hook.example.io/in") == "hook.example.io"


def test_with_a_proxy_a_literal_address_is_still_checked(monkeypatch, pg_store):
    _with_proxy()
    _no_local_dns(monkeypatch)
    with pytest.raises(oidc_auth.OidcError):
        oidc_auth._resolve_and_pin_ip("https://127.0.0.1/t")
    with pytest.raises(siem.SiemError):
        siem_transport._validate_syslog_host("169.254.169.254", 6514)
    with pytest.raises(siem.SiemError):
        siem_transport._validate_webhook_url("https://localhost/in")


def test_syslog_through_the_proxy_connects_by_host_name(monkeypatch, pg_store):
    px = _Proxy()
    _with_proxy(px.port)
    _proxy_is_local(monkeypatch, px.port)
    _no_local_dns(monkeypatch)
    siem_transport._send_syslog({"kind": "x", "at": "2026-01-01T00:00:00Z"},
                      {"syslog_host": "siem.example.net", "syslog_port": 6514, "syslog_tls": False})
    assert px.request.startswith(b"CONNECT siem.example.net:6514 HTTP/1.1\r\n")


def test_a_host_with_control_characters_never_reaches_the_connect_line():
    egress = _egress()
    with pytest.raises(egress.EgressError, match="not a host name"):
        egress.create_connection(("a.example\r\nX-Evil: 1", 443), 5, proxy=("127.0.0.1", 9))


def test_apply_time_discovery_uses_the_enterprise_ca_bundle(monkeypatch):
    """Before: discovery ran without the CA bundle the sign-in uses, so an IdP behind a private CA failed at apply."""
    from spoolwarden.enterprise import users
    seen = []
    monkeypatch.setattr(users, "get_secret", lambda name: "-----PEM-----" if name == "ca_bundle" else None)
    monkeypatch.setattr(oidc_auth, "discover", lambda issuer, ca_pem="", **k: seen.append(ca_pem) or {})
    apply_egress._oidc_discover(_pol())("https://login.example.com")
    assert seen == ["-----PEM-----"]


def test_a_failed_discovery_is_said():
    """Before: a failed discovery was swallowed; the token and JWKS hosts were then silently not allowed."""
    pol = _pol(toggles={"oidc_sso": True}, oidc={"issuer_url": "https://login.example.com"})

    def broken(issuer):
        raise oidc_auth.OidcError("certificate verify failed")
    text, notes = apply.enterprise_egress_text(pol, resolve=lambda h: ["198.51.100.1"], discover=broken)
    assert "IPAddressAllow=198.51.100.1\n" in text
    assert any("OIDC discovery" in n and "certificate verify failed" in n for n in notes), notes


def test_remote_text_from_discovery_never_reaches_the_unit_file():
    """The reviewer's case: a token_endpoint with a NUL and a directive behind it."""
    pol = _pol(toggles={"oidc_sso": True}, oidc={"issuer_url": "https://login.example.com"})
    doc = {"token_endpoint": "https://a\x00IPAddressAllow=any/x", "jwks_uri": "https://keys.example.com/k\nX=1"}
    text, notes = apply.enterprise_egress_text(pol, resolve=lambda h: ["198.51.100.1"], discover=lambda i: doc)
    assert re.fullmatch(r"[\x20-\x7e\n]*", text) and not re.search(r"\bany\b", text, re.I), repr(text)
    assert "login.example.com" not in text      # no host name in the file at all, only parsed addresses
    assert any("left out" in n for n in notes), notes


def test_a_unit_line_with_a_control_character_is_refused():
    for bad in ("[Service]\nIPAddressAllow=1.2.3.4\x00\n", "[Service]\r\nX=1\n", "IPAddressAllow=\x1b\n"):
        with pytest.raises(apply.ApplyError, match="control character"):
            apply_systemd_units._check_unit_text(bad)
    apply_systemd_units._check_unit_text("[Service]\nIPAddressAllow=1.2.3.4\n")


def test_an_egress_proxy_with_a_control_character_is_refused():
    for bad in ("proxy\x00x:3128", "pro\x7fxy:3128", "proxy_x:3128"):
        with pytest.raises(policy.PolicyError, match="egress_proxy"):
            policy._normalize_policy({"network": {"egress_proxy": bad}})


def test_the_skip_rule_on_windows_and_linux():
    """The rule itself, per platform: a missing module fails everywhere; a POSIX-only skip passes on Windows; on Linux
    a SAML or LDAP test may not skip."""
    from enterprise_no_skip import must_fail
    sym = "tests/test_enterprise_fix_g1_rootfs.py::test_refuses_a_symlinked_state_dir"
    assert not must_fail("POSIX only: no symlinks on Windows", sym, platform="win32")
    assert must_fail("needs root (fchown)", sym, platform="linux")       # E8c: no root CI job runs these
    assert must_fail("POSIX only: no symlinks on Windows", sym, platform="linux")
    assert not must_fail("Windows only: no fchown", sym, platform="linux")
    assert must_fail("could not import 'signxml': No module named 'signxml'", sym, platform="win32")
    assert must_fail("ModuleNotFoundError: No module named 'ldap3'", sym, platform="win32")
    saml = "tests/test_enterprise_sso.py::test_saml_process_acs_response_rejections"
    assert must_fail("Windows only", saml, platform="linux")
    assert not must_fail("POSIX only", saml, platform="win32")


SHORTHAND = ["127.1", "2130706433", "0x7f000001", "0177.0.0.1", "169.254.43518", "10.1", "localhost."]


@pytest.mark.parametrize("host", SHORTHAND)
def test_with_a_proxy_every_address_spelling_is_still_refused(host, monkeypatch, pg_store):
    """The refuter's inputs: the proxy would resolve them (inet_aton rules) to loopback, metadata or private
    addresses. Before: handed to the proxy as names, unchecked. Each client refuses them as it does without a proxy."""
    _with_proxy()
    _no_local_dns(monkeypatch)
    with pytest.raises(oidc_auth.OidcError):
        oidc_auth._resolve_and_pin_ip(f"https://{host}/t")
    with pytest.raises(acme_client.AcmeError):
        acme_client._resolve_and_pin_ip(f"https://{host}/directory")
    with pytest.raises(siem.SiemError):
        siem_transport._validate_webhook_url(f"https://{host}/in")
    if host == "10.1":      # syslog allows private collectors, with or without a proxy: the same rule, plain form
        assert siem_transport._validate_syslog_host(host, 6514) == siem_transport._validate_syslog_host("10.0.0.1", 6514) == "10.0.0.1"
    else:
        with pytest.raises(siem.SiemError):
            siem_transport._validate_syslog_host(host, 6514)


def test_the_shared_check_reads_every_address_spelling():
    egress = _egress()
    for spelled, plain in (("127.1", "127.0.0.1"), ("2130706433", "127.0.0.1"), ("0x7f000001", "127.0.0.1"),
                           ("0177.0.0.1", "127.0.0.1"), ("169.254.43518", "169.254.169.254"), ("10.1", "10.0.0.1"),
                           ("[::ffff:127.0.0.1]", "127.0.0.1"), ("::ffff:7f00:1", "127.0.0.1")):
        assert str(egress.literal_address(spelled)) == plain, spelled
    assert egress.literal_address("login.example.com") is None
    allow_all = lambda ip: False  # noqa: E731
    assert egress.name_for_proxy("Login.Example.com.", allow_all) == "login.example.com"
    assert egress.name_for_proxy("0x08080808", allow_all) == "8.8.8.8"      # sent on in its plain form
    for bad in ("localhost", "a.localhost", "999.1", "bad_name.example"):
        with pytest.raises(ValueError):
            egress.name_for_proxy(bad, allow_all)


def _teredo(server: str, client: str) -> str:
    import ipaddress as ipa
    value = (0x20010000 << 96) | (int(ipa.IPv4Address(server)) << 64) | (~int(ipa.IPv4Address(client)) & 0xFFFFFFFF)
    return str(ipa.IPv6Address(value))


EMBEDDED = ["::127.0.0.1", "64:ff9b::7f00:1", "64:ff9b::a00:1", "2002:7f00:1::", "2002:c0a8:101::",
            _teredo("65.54.227.120", "10.0.0.1"), "::ffff:169.254.169.254"]


def _all_clients_refuse(host: str) -> None:
    url_host = f"[{host}]" if ":" in host else host
    with pytest.raises(oidc_auth.OidcError):
        oidc_auth._resolve_and_pin_ip(f"https://{url_host}/t")
    with pytest.raises(acme_client.AcmeError):
        acme_client._resolve_and_pin_ip(f"https://{url_host}/directory")
    with pytest.raises(siem.SiemError):
        siem_transport._validate_webhook_url(f"https://{url_host}/in")
    with pytest.raises(siem.SiemError):
        siem_transport._validate_syslog_host(host, 6514)


@pytest.mark.parametrize("proxied", [True, False])
@pytest.mark.parametrize("host", ["localhost..", "127.0.0.1..", "LOCALHOST...", "a..example.com"])
def test_trailing_and_empty_dots_are_refused_by_the_clients_own_error(host, proxied, monkeypatch, pg_store):
    """Before: one trailing dot was dropped, so `localhost..` reached the proxy as `localhost.` (its own loopback);
    without a proxy the name lookup raised UnicodeError instead of the client's error."""
    if proxied:
        _with_proxy()
        _no_local_dns(monkeypatch)
    _all_clients_refuse(host)       # direct: the real resolver, which raised UnicodeError on an empty label


@pytest.mark.parametrize("proxied", [True, False])
@pytest.mark.parametrize("host", EMBEDDED)
def test_ipv6_carrying_a_private_or_loopback_ipv4_is_refused(host, proxied, monkeypatch, pg_store):
    """IPv4-compatible, NAT64, 6to4, Teredo and mapped forms whose embedded IPv4 is loopback, private or link-local;
    before, the compatible, NAT64, 6to4 and Teredo forms were accepted by all four clients in both modes."""
    if proxied:
        _with_proxy()
    _no_local_dns(monkeypatch)
    _all_clients_refuse(host)


def test_the_embedded_ipv4_of_each_form():
    egress = _egress()
    import ipaddress as ipa
    for v6, v4 in (("::127.0.0.1", "127.0.0.1"), ("64:ff9b::7f00:1", "127.0.0.1"), ("2002:c0a8:101::", "192.168.1.1"),
                   (_teredo("65.54.227.120", "10.0.0.1"), "10.0.0.1"), ("::ffff:10.1.2.3", "10.1.2.3")):
        assert str(egress.embedded_ipv4(ipa.ip_address(v6))) == v4, v6
    for plain in ("::1", "::", "2001:db8::1", "8.8.8.8"):
        assert egress.embedded_ipv4(ipa.ip_address(plain)) is None, plain
    assert not egress.embedded_refused(ipa.ip_address("64:ff9b::808:808"))     # a public IPv4 behind NAT64
