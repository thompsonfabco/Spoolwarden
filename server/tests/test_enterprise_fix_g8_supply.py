"""Supply chain and egress of the Enterprise module.

F-012: the test environment has the enterprise extra, no enterprise test can skip on a missing module, and SAML
signatures are checked with the real signxml. F-013: the extra comes from a hashed, == pinned requirements file inside
the release, installed with --require-hashes and wheels only. F-023: Spoolman's bind address is a
setting whose default stays 0.0.0.0, and with the module on every status and health view warns while it listens
beyond localhost. F-029: the kit service's egress drop-in lists the configured endpoints'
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

from filament_kit import apply, cli, config, event_sink, events, health, hub_view, setup_helper, status, watch
from filament_kit.enterprise import acme_client, oidc_auth, policy, saml_auth, siem

ROOT = Path(__file__).resolve().parents[2]
REQS = ROOT / "server" / "filament_kit" / "enterprise-requirements.txt"


def _egress():
    """enterprise/egress.py is new with this fix: imported in the tests that use it, so the file still runs on
    the tree before it and each test fails there for its own reason."""
    from filament_kit.enterprise import egress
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


def test_no_enterprise_test_can_skip_on_a_missing_module():
    """A skip does not fail the run (tools/testenv.sh), so a missing signxml used to pass silently."""
    for p in sorted((ROOT / "server" / "tests").glob("test_enterprise_*.py")):
        assert not re.search(r"\bimportorskip\(",p.read_text(encoding="utf-8")), p.name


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


def test_saml_a_valid_assertion_signature_is_accepted(idp):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a1", groups=("admins",)), idp, "a1")
    info = saml_auth.process_acs_response(_b64(_response(rid, signed)), cfg)
    assert info["external_id"] == "ext-alice" and info["role"] == "administrator"


def test_saml_a_valid_response_signature_is_accepted(idp):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_response(rid, _assertion(rid, "ext-bob", "a2")), idp, "resp_1")
    assert saml_auth.process_acs_response(_b64(signed), cfg)["external_id"] == "ext-bob"


def test_saml_an_unsigned_response_is_refused(idp):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(_b64(_response(rid, _assertion(rid, "ext-alice", "a3"))), cfg)


def test_saml_a_signature_of_another_key_is_refused(idp):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a4"), _keypair(), "a4")
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(_b64(_response(rid, signed)), cfg)


def test_saml_a_changed_signed_assertion_is_refused(idp):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a5"), idp, "a5").replace("ext-alice", "ext-mallory")
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(_b64(_response(rid, signed)), cfg)


@pytest.mark.parametrize("alg,digest", [("rsa-sha1", "sha1"), ("rsa-sha256", "sha1"), ("rsa-sha1", "sha256")])
def test_saml_a_sha1_signature_or_digest_is_refused(idp, alg, digest):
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
def test_saml_an_hmac_or_no_algorithm_is_refused(idp, algorithm):
    """HMAC keyed with the IdP's public certificate (key confusion), an unknown "none" and an empty algorithm."""
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-mallory", "a7"), idp, "a7")
    forged = _with_signature_method(
        signed, algorithm, (lambda data: hmac.new(idp[0].encode("ascii"), data, hashlib.sha256).digest())
        if "hmac" in algorithm else None)
    with pytest.raises(saml_auth.SamlError, match="signature"):
        saml_auth.process_acs_response(_b64(_response(rid, forged)), cfg)


def _refused_or_signed_identity(b64: str, cfg: dict, signed_name: str) -> None:
    """A wrapped response must never sign anyone in as the unsigned assertion's subject."""
    try:
        info = saml_auth.process_acs_response(b64, cfg)
    except saml_auth.SamlError:
        return
    assert info["external_id"] == signed_name and info["role"] == "viewer", info


def test_saml_wrapping_a_duplicated_assertion_never_signs_in_the_unsigned_one(idp):
    cfg = _cfg(idp[0])
    for evil_first in (True, False):
        rid = _req(cfg)
        aid = f"a8-{int(evil_first)}"           # a fresh ID each time: a reused one is refused as a replay
        signed = _signed(_assertion(rid, "ext-alice", aid), idp, aid)
        evil = _assertion(rid, "ext-mallory", f"evil1-{int(evil_first)}", groups=("admins",))
        inner = evil + signed if evil_first else signed + evil
        _refused_or_signed_identity(_b64(_response(rid, inner)), cfg, "ext-alice")


def test_saml_wrapping_a_moved_assertion_never_signs_in_the_unsigned_one(idp):
    """The signed assertion moved into samlp:Extensions, an unsigned one where the SP looks."""
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a9"), idp, "a9")
    evil = _assertion(rid, "ext-mallory", "evil2", groups=("admins",))
    _refused_or_signed_identity(_b64(_response(rid, evil, extensions=signed)), cfg, "ext-alice")


def test_saml_wrapping_an_assertion_with_the_signed_id_is_refused(idp):
    """An unsigned assertion carrying the signed one's ID, before it: the reference is ambiguous."""
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed = _signed(_assertion(rid, "ext-alice", "a10"), idp, "a10")
    evil = _assertion(rid, "ext-mallory", "a10", groups=("admins",))
    with pytest.raises(saml_auth.SamlError):
        saml_auth.process_acs_response(_b64(_response(rid, evil + signed)), cfg)


def test_saml_wrapping_a_signed_response_inside_an_unsigned_one_never_signs_in_the_unsigned_one(idp):
    cfg = _cfg(idp[0])
    rid = _req(cfg)
    signed_resp = _signed(_response(rid, _assertion(rid, "ext-alice", "a11")), idp, "resp_1")
    signed_resp = re.sub(r"^<\?xml[^>]*>", "", signed_resp)
    outer = _response(rid, _assertion(rid, "ext-mallory", "evil3", groups=("admins",)), rid="resp_evil",
                      extensions=signed_resp)
    _refused_or_signed_identity(_b64(outer), cfg, "ext-alice")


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
        name, floor = re.fullmatch(r"([a-z0-9]+)>=([0-9.]+)", spec).groups()
        assert tuple(map(int, reqs[name][0].split(".")[:2])) >= tuple(map(int, floor.split(".")[:2])), spec


def test_the_requirements_file_is_package_data_so_the_signed_release_carries_it():
    """The wheel is inside the tarball whose hash SHA256SUMS.sig signs (tools/make_release.sh, release.py)."""
    assert apply.ENTERPRISE_REQUIREMENTS.samefile(REQS)
    data = tomllib.loads((ROOT / "server/pyproject.toml").read_text(encoding="utf-8"))
    assert "enterprise-requirements.txt" in data["tool"]["setuptools"]["package-data"]["filament_kit"]
    assert "uv build --wheel server" in (ROOT / "tools/make_release.sh").read_text(encoding="utf-8")


def test_modules_apply_installs_the_extra_with_require_hashes_and_wheels_only(tmp_path, monkeypatch, capsys):
    """Before: nothing ran when the modules imported, else `pip install -c <installed> ldap3>=2.9 ...`."""
    ran: list[list[str]] = []
    ex = apply._Exec(ran.append, tmp_path, tmp_path)
    monkeypatch.setattr(ex, "dry", False)
    apply._enterprise_deps(ex)
    assert len(ran) == 1, ran
    cmd = ran[0]
    assert cmd[1:4] == ["-m", "pip", "install"]
    assert "--require-hashes" in cmd and cmd[cmd.index("--only-binary") + 1] == ":all:"
    assert cmd[cmd.index("-r") + 1] == str(apply.ENTERPRISE_REQUIREMENTS)
    assert "-c" not in cmd and not any(">=" in c for c in cmd)


def test_a_failed_hashed_install_is_a_warning_not_an_unpinned_retry(tmp_path, monkeypatch, capsys):
    import subprocess
    ran: list[list[str]] = []

    def fail(cmd):
        ran.append(cmd)
        raise subprocess.CalledProcessError(1, cmd)
    ex = apply._Exec(fail, tmp_path, tmp_path)
    monkeypatch.setattr(ex, "dry", False)
    apply._enterprise_deps(ex)
    assert len(ran) == 1 and "warning" in capsys.readouterr().out


# ---------------------------------------------------------------- F-023 / I6: Spoolman's bind address

def _plan_cfg(**spoolman):
    cfg = config._merge(config.DEFAULTS, {})
    cfg["spoolman"] = {**cfg.get("spoolman", {}), **spoolman}
    return cfg


def test_spoolman_host_127_renders_host_127_into_the_unit():
    text = apply.spoolman_dropin(_plan_cfg(host="127.0.0.1"))
    assert "--host 127.0.0.1" in text and "ExecStart=\n" in text and "Environment=SPOOLMAN_HOST=127.0.0.1" in text
    (allow,) = [a.arg for a in apply.plan(_plan_cfg(host="127.0.0.1")) if a.kind == "spoolman_allow"]
    assert "--host 127.0.0.1 --port 7912" in allow


def test_the_default_bind_address_does_not_change():
    assert apply.SPOOLMAN_HOST_DEFAULT == "0.0.0.0"
    text = apply.spoolman_dropin(_plan_cfg())
    assert "ExecStart" not in text and "SPOOLMAN_HOST" not in text     # the unit's own line stays in force
    unit = (ROOT / "install/systemd/spoolman.service").read_text(encoding="utf-8")
    assert f"ExecStart={apply.SPOOLMAN_EXEC.format(host='0.0.0.0')}\n" in unit     # the drop-in overrides this line


def test_another_spoolman_host_is_refused():
    with pytest.raises(apply.ModuleError, match="spoolman.host"):
        apply.plan(_plan_cfg(host="192.168.1.5"))


def _enterprise_on(host=None):
    c = config.load()
    c["modules"]["enterprise"] = True
    c["modules"]["spoolman"] = True
    if host is not None:
        c["spoolman"] = {**(c.get("spoolman") or {}), "host": host}
    config.save(c)
    return config.load()


def test_module_on_and_the_default_bind_warns_in_every_view(owned, monkeypatch, capsys):  # noqa: F811
    cfg = _enterprise_on()
    text = status.address_texts.say("check_spoolman_open")
    rows = status.collect(cfg)                       # the Hub page's Overview and the kit API's checks
    (row,) = [r for r in rows if r.key == "spoolman.open"]
    assert row.state == status.FAIL and row.text == text and "spoolman.host" in row.fix
    assert any(c["text"] == text and c["state"] == "look" for c in hub_view.checks(cfg))   # the apps' checks
    cli.cmd_status(None)                             # spoolwarden status
    assert text in " ".join(capsys.readouterr().out.split())       # wrapped to the terminal's width
    store = events.EventStore()                      # the health history, fed by the watcher's check rows
    watch.check_rows(event_sink.StoreSink(store), rows)
    assert any(c["key"] == "spoolman.open" and c["now"] == "look" for c in health.health_view(store=store)["checks"])


def test_no_warning_while_spoolman_is_kept_to_this_machine(owned):  # noqa: F811
    cfg = _enterprise_on(host="127.0.0.1")
    assert not [r for r in status.collect(cfg) if r.key == "spoolman.open"]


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


def test_ldap_on_with_host_10_1_2_3_allows_10_1_2_3_and_never_any(tmp_path, monkeypatch):
    """The reviewer's case through the apply step itself: before, the drop-in said IPAddressAllow=any."""
    policy.save_policy(_pol(toggles={"ldap_sso": True}, ldap={"url": "ldaps://10.1.2.3:636"}))
    monkeypatch.delenv("FK_NO_SYSTEMD", raising=False)
    apply.execute([apply.Action("enterprise_egress_dropin", "on")], run=lambda cmd: None, resources=tmp_path,
                  root=tmp_path)
    text = (tmp_path / apply.ENTERPRISE_EGRESS_DROPIN.lstrip("/")).read_text(encoding="utf-8")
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
    text, notes = apply.enterprise_egress_text(pol, resolve=apply.default_resolve,
                                               discover=lambda i: pytest.fail("no discovery through a proxy"))
    assert re.search(r"^IPAddressAllow=(.*)$", text, re.M)[1].split() == ["192.0.2.10", "10.1.2.3"] and not notes


def test_the_egress_proxy_is_a_policy_field_checked_and_kept():
    egress = _egress()
    saved = policy.save_policy(_pol(network={"egress_proxy": "proxy.corp:3128"}))
    assert saved["network"]["egress_proxy"] == "proxy.corp:3128"
    assert policy.load_policy()["network"]["egress_proxy"] == "proxy.corp:3128"
    assert policy.DEFAULTS["network"]["egress_proxy"] == ""
    for bad in ("http://proxy:3128", "proxy", "proxy:0", "0.0.0.0:3128", "a b:1", "::1:3128", "user@proxy:3128"):
        with pytest.raises(policy.PolicyError, match="egress_proxy"):
            policy._normalize_policy({"network": {"egress_proxy": bad}})
    assert egress.parse_proxy("[2001:db8::5]:8080") == ("2001:db8::5", 8080)


def test_a_saved_change_of_the_endpoints_starts_the_apply_that_rewrites_the_drop_in(env):  # noqa: F811
    applied = env
    setup_helper._enterprise_policy_set({"toggles": {"ldap_sso": True}, "ldap": {"url": "ldaps://10.1.2.3"}})
    assert applied == [True]
    setup_helper._enterprise_policy_set({"sessions": {"browser_idle_s": 3600}})
    assert applied == [True]                    # nothing the drop-in is made from changed
    setup_helper._enterprise_policy_set({"ldap": {"url": "ldaps://10.1.2.4"}})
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


def test_create_connection_reads_the_saved_proxy():
    egress = _egress()
    px = _Proxy()
    policy.save_policy(_pol(network={"egress_proxy": f"127.0.0.1:{px.port}"}))
    egress.create_connection(("2001:db8::9", 443), 5).close()
    assert px.request.startswith(b"CONNECT [2001:db8::9]:443 HTTP/1.1\r\n")


@pytest.mark.parametrize("module", [oidc_auth, acme_client, siem])
def test_the_https_clients_connect_through_egress(module, monkeypatch):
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


def test_siem_syslog_connects_through_egress(monkeypatch):
    egress = _egress()
    seen = []

    def record(address, *a, **k):
        seen.append(address)
        raise OSError("recorded")
    monkeypatch.setattr(egress, "create_connection", record)
    with pytest.raises(OSError, match="recorded"):
        siem._send_syslog({"kind": "x"}, {"syslog_host": "203.0.113.9", "syslog_port": 6514, "syslog_tls": True})
    assert seen == [("203.0.113.9", 6514)]
