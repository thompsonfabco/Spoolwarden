"""SAML 2.0 Service Provider metadata, AuthnRequest generation, and ACS response verification."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import logging
import secrets
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zlib
from xml.sax.saxutils import escape, quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import demo
from . import pending_cap
from .oidc_auth import current_reauth, no_auth_time, reauth_time_ok

log = logging.getLogger(__name__)

SAML_NS = "urn:oasis:names:tc:SAML:2.0:assertion"
SAMLP_NS = "urn:oasis:names:tc:SAML:2.0:protocol"
MD_NS = "urn:oasis:names:tc:SAML:2.0:metadata"
DS_NS = "http://www.w3.org/2000/09/xmldsig#"
XENC_NS = "http://www.w3.org/2001/04/xmlenc#"
XENC11_NS = "http://www.w3.org/2009/xmlenc11#"
BINDING_REDIRECT = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
BINDING_POST = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
NAMEID_TRANSIENT = "urn:oasis:names:tc:SAML:2.0:nameid-format:transient"
SIG_ALG_RSA_SHA256 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"

REQUEST_TTL_S = 600
CLOCK_SKEW_S = 120
MAX_STATE_ENTRIES = 1000
MAX_PENDING_PER_CLIENT = pending_cap.MAX_PENDING_PER_CLIENT


class SamlError(Exception):
    """Raised when SAML metadata, request, or assertion validation fails."""


class PendingLimit(SamlError):
    """Every pending sign-in slot is held by other clients' live requests: refuse, never evict theirs."""


def _read_config_secret(name: str, *, process: str = "service") -> str:
    """Read and decrypt a config secret via `store.write.task('directory')` (or helper read when `process='helper'`)."""
    from . import secrets_store
    from .store import get as get_store
    from .store.repos import secrets as secrets_repo

    st = get_store(process)
    enc: str | None = None
    if process == "helper":
        with st.read.helper() as tx:
            enc = secrets_repo.get_config_secret(tx, name)
    elif st.write is not None:
        with st.write.task("directory") as tx:
            enc = secrets_repo.get_config_secret(tx, name)
    if not enc:
        return ""
    return secrets_store.decrypt_secret(name, enc)


def get_sp_keypair(*, process: str = "service") -> tuple[str, str]:
    """Read `(sp_cert_pem, sp_key_pem)` via `store.write.task('directory')` (service) or helper read."""
    from . import secrets_store
    from .store import get as get_store
    from .store.repos import secrets as secrets_repo

    st = get_store(process)
    cert_enc: str | None = None
    key_enc: str | None = None
    if process == "helper":
        with st.read.helper() as tx:
            cert_enc = secrets_repo.get_config_secret(tx, "saml_sp_cert")
            key_enc = secrets_repo.get_config_secret(tx, "saml_sp_key")
    elif st.write is not None:
        with st.write.task("directory") as tx:
            cert_enc = secrets_repo.get_config_secret(tx, "saml_sp_cert")
            key_enc = secrets_repo.get_config_secret(tx, "saml_sp_key")
    cert_pem = secrets_store.decrypt_secret("saml_sp_cert", cert_enc) if cert_enc else ""
    key_pem = secrets_store.decrypt_secret("saml_sp_key", key_enc) if key_enc else ""
    return cert_pem, key_pem


def _strip_pem_headers(pem_text: str) -> str:
    lines = [
        line.strip()
        for line in (pem_text or "").splitlines()
        if line.strip() and not line.strip().startswith("-----")
    ]
    return "".join(lines)


def _wrap_cert_pem(b64_body: str) -> str:
    clean = "".join(b64_body.split())
    wrapped = "\n".join(clean[i : i + 64] for i in range(0, len(clean), 64))
    return f"-----BEGIN CERTIFICATE-----\n{wrapped}\n-----END CERTIFICATE-----\n"


def _parse_iso_utc(raw: str) -> float:
    text = (raw or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise SamlError(f"Invalid SAML timestamp: {raw!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def ensure_sp_keypair() -> tuple[str, str]:
    """Return `(sp_cert_pem, sp_key_pem)`, generating and persisting a 10-year SP keypair via helper PG write if missing."""
    cert_pem, key_pem = get_sp_keypair(process="helper")
    if cert_pem and key_pem:
        return cert_pem, key_pem

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    from . import secrets_store
    from .store import get as get_store
    from .store.repos import secrets as secrets_repo

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Spoolwarden SAML SP")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=3650))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")

    cert_enc = secrets_store.encrypt_secret("saml_sp_cert", cert_pem)
    key_enc = secrets_store.encrypt_secret("saml_sp_key", key_pem)
    st = get_store("helper")
    if st.write is None:
        raise SamlError("Helper write handle is unavailable to persist SAML SP keypair")
    with st.write.helper() as tx:
        secrets_repo.set_config_secret(tx, "saml_sp_cert", cert_enc, "system")
        secrets_repo.set_config_secret(tx, "saml_sp_key", key_enc, "system")
    return cert_pem, key_pem


def _require_https_url(url: str, field_name: str) -> str:
    clean = (url or "").strip()
    if not clean:
        return ""
    parsed = urllib.parse.urlsplit(clean)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise SamlError(f"SAML {field_name} must use https:// scheme")
    return clean


def _sp_urls(cfg: dict) -> tuple[str, str, str]:
    base = (cfg.get("sp_base_url") or "").strip().rstrip("/")
    if not base:
        raise SamlError("SAML sp_base_url is not configured")
    entity_id = f"{base}/auth/saml/metadata.xml"
    acs_url = f"{base}/auth/saml/acs"
    slo_url = f"{base}/auth/saml/logout"
    return entity_id, acs_url, slo_url


def sp_metadata_xml(cfg: dict, sp_cert_pem: str) -> str:
    """Build SAML 2.0 Service Provider metadata XML."""
    entity_id, acs_url, slo_url = _sp_urls(cfg)
    cert_b64 = _strip_pem_headers(sp_cert_pem)
    authn_signed = "true" if cfg.get("sign_requests") else "false"
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<md:EntityDescriptor xmlns:md={quoteattr(MD_NS)} xmlns:ds={quoteattr(DS_NS)} '
        f'entityID={quoteattr(entity_id)}>\n'
        f'  <md:SPSSODescriptor AuthnRequestsSigned="{authn_signed}" WantAssertionsSigned="true" '
        f'protocolSupportEnumeration={quoteattr(SAMLP_NS)}>\n'
        '    <md:KeyDescriptor use="signing">\n'
        "      <ds:KeyInfo><ds:X509Data>"
        f"<ds:X509Certificate>{escape(cert_b64)}</ds:X509Certificate>"
        "</ds:X509Data></ds:KeyInfo>\n"
        "    </md:KeyDescriptor>\n"
        '    <md:KeyDescriptor use="encryption">\n'
        "      <ds:KeyInfo><ds:X509Data>"
        f"<ds:X509Certificate>{escape(cert_b64)}</ds:X509Certificate>"
        "</ds:X509Data></ds:KeyInfo>\n"
        "    </md:KeyDescriptor>\n"
        f'    <md:SingleLogoutService Binding={quoteattr(BINDING_REDIRECT)} Location={quoteattr(slo_url)}/>\n'
        f'    <md:AssertionConsumerService Binding={quoteattr(BINDING_POST)} Location={quoteattr(acs_url)} '
        'index="0" isDefault="true"/>\n'
        "  </md:SPSSODescriptor>\n"
        "</md:EntityDescriptor>\n"
    )


def parse_idp_metadata(xml_text: str) -> dict:
    """Parse IdP metadata XML into `{idp_entity_id, idp_sso_url, idp_slo_url, idp_cert_pem, idp_certs_pem}`."""
    try:
        root = DET.fromstring((xml_text or "").encode("utf-8"))
    except (DefusedXmlException, ET.ParseError) as exc:
        raise SamlError(f"Malformed IdP metadata XML: {exc}") from exc

    entity_id = root.attrib.get("entityID", "").strip()
    idp_desc = root.find(f"{{{MD_NS}}}IDPSSODescriptor")
    if idp_desc is None:
        raise SamlError("IDPSSODescriptor not found in IdP metadata")

    sso_url = ""
    for el in idp_desc.findall(f"{{{MD_NS}}}SingleSignOnService"):
        binding = el.attrib.get("Binding", "")
        loc = el.attrib.get("Location", "").strip()
        if binding == BINDING_REDIRECT and loc:
            sso_url = loc
            break
        if not sso_url and loc:
            sso_url = loc

    slo_url = ""
    for el in idp_desc.findall(f"{{{MD_NS}}}SingleLogoutService"):
        loc = el.attrib.get("Location", "").strip()
        if loc:
            slo_url = loc
            break

    certs_pem: list[str] = []
    for kd in idp_desc.findall(f"{{{MD_NS}}}KeyDescriptor"):
        use = kd.attrib.get("use", "signing")
        if use not in ("signing", ""):
            continue
        x509_el = kd.find(f".//{{{DS_NS}}}X509Certificate")
        if x509_el is not None and x509_el.text and x509_el.text.strip():
            pem = _wrap_cert_pem(x509_el.text)
            if pem not in certs_pem:
                certs_pem.append(pem)

    sso_url = _require_https_url(sso_url, "idp_sso_url")
    slo_url = _require_https_url(slo_url, "idp_slo_url")

    return {
        "idp_entity_id": entity_id,
        "idp_sso_url": sso_url,
        "idp_slo_url": slo_url,
        "idp_cert_pem": certs_pem[0] if certs_pem else "",
        "idp_certs_pem": certs_pem,
    }


pending_victim = pending_cap.pending_victim


def _record_request_id(req_id: str, now: float, client: str = "") -> None:
    _ = now
    from .store import get as get_store
    from .store.errors import ConstraintViolation
    from .store.repos import federation as federation_repo

    st = get_store("service")
    if st.write is None:
        raise SamlError("SAML request store is not writable")
    network = pending_cap.network_of(client)
    try:
        with st.write.task("signin") as tx:
            federation_repo.saml_request_put(
                tx,
                req_id,
                client or "",
                network,
                ttl_s=REQUEST_TTL_S,
            )
    except ConstraintViolation as exc:
        raise PendingLimit("too many SAML sign-ins are in progress; try again in a few minutes") from exc


def _consume_request_id(req_id: str, now: float) -> bool:
    if not req_id:
        return False
    from .store import get as get_store
    from .store.repos import federation as federation_repo

    st = get_store("service")
    if st.write is None:
        return False
    with st.write.task("signin") as tx:
        row = federation_repo.saml_request_take(tx, req_id)
    if row is None:
        return False
    now_dt = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc)
    return row.expires_at > now_dt


def _record_assertion_id(assertion_id: str, expires_at: float, now: float) -> None:
    if not assertion_id:
        return
    if len(assertion_id) > 256:
        raise SamlError("SAML Assertion ID exceeds maximum length")
    from .store import get as get_store
    from .store.repos import federation as federation_repo

    st = get_store("service")
    if st.write is None:
        raise SamlError("SAML assertion store is not writable")
    exp_ts = max(float(expires_at), float(now) + CLOCK_SKEW_S)
    max_exp = float(now) + 86400.0 - 60.0
    exp_dt = dt.datetime.fromtimestamp(min(exp_ts, max_exp), tz=dt.timezone.utc)
    with st.write.task("signin") as tx:
        claimed = federation_repo.saml_assertion_claim(tx, assertion_id, exp_dt)
    if not claimed:
        raise SamlError("SAML Assertion replay detected (duplicate AssertionID)")


def _build_redirect_url(
    target_url: str,
    param_name: str,
    xml_bytes: bytes,
    sign_requests: bool,
    relay_state: str = "",
) -> str:
    compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    deflated = compressor.compress(xml_bytes) + compressor.flush()
    b64 = base64.b64encode(deflated).decode("ascii")
    query = f"{param_name}={urllib.parse.quote(b64, safe='')}"
    if relay_state:
        query = f"{query}&RelayState={urllib.parse.quote(relay_state, safe='')}"
    if sign_requests:
        sp_key_pem = _read_config_secret("saml_sp_key")
        if not sp_key_pem:
            raise SamlError("SAML SP private key is not configured for request signing")
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        private_key = serialization.load_pem_private_key(sp_key_pem.encode("ascii"), password=None)
        signed_payload = f"{query}&SigAlg={urllib.parse.quote(SIG_ALG_RSA_SHA256, safe='')}"
        sig_bytes = private_key.sign(signed_payload.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
        sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
        query = f"{signed_payload}&Signature={urllib.parse.quote(sig_b64, safe='')}"
    sep = "&" if "?" in target_url else "?"
    return f"{target_url}{sep}{query}"


def request_id_for(pending_ref: str) -> str:
    """The AuthnRequest id of the pending sign-in `pending_ref`: derived from the reference its client holds, so the
    response's InResponseTo names the one sign-in it may complete. The database holds only the reference's plain
    SHA-256, from which this id cannot be worked out."""
    if not isinstance(pending_ref, str) or not pending_ref:
        raise SamlError("SAML request needs a pending sign-in")
    return "fk_" + hashlib.sha256(b"saml-request:" + pending_ref.encode("utf-8")).hexdigest()[:32]


def relay_state_for(pending_ref: str) -> str:
    """The RelayState sent with the AuthnRequest of the pending sign-in `pending_ref`: opaque, and never the reference
    itself, which stays in the browser cookie that began the sign-in. The ACS takes a posted RelayState only when it
    is the one worked out from that browser's cookie, so a captured POST completes no sign-in in another browser."""
    if not isinstance(pending_ref, str) or not pending_ref:
        raise SamlError("SAML request needs a pending sign-in")
    return "fk_rs_" + hashlib.sha256(b"saml-relay:" + pending_ref.encode("utf-8")).hexdigest()[:32]


def build_authn_request(
    cfg: dict, relay_state: str = "", *, client: str = "", request_id: str = ""
) -> tuple[str, str]:
    """Generate a SAML AuthnRequest redirect URL and store its `req_id` with a 600s TTL, held for `client` (the
    caller's address; raises PendingLimit when every slot is another client's). `request_id`: the id to use (a
    sign-in's own, `request_id_for`); a fresh random one when empty.

    A request sent to reauthenticate a session (`oidc_auth.reauth_scope`) carries `ForceAuthn="true"`, and when aal 2
    is needed a `RequestedAuthnContext` (Comparison "minimum") listing policy `sso.mfa_contexts`."""
    entity_id, acs_url, _ = _sp_urls(cfg)
    idp_sso_url = (cfg.get("idp_sso_url") or "").strip()
    if not idp_sso_url:
        raise SamlError("SAML idp_sso_url is not configured")
    idp_sso_url = _require_https_url(idp_sso_url, "idp_sso_url")

    now = time.time()
    req_id = request_id or f"fk_{secrets.token_hex(16)}"
    issue_instant = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _record_request_id(req_id, now, client)

    reauth = current_reauth()
    force_part = ' ForceAuthn="true"' if reauth is not None else ""
    context_part = ""
    if reauth is not None and reauth.required_aal >= 2 and reauth.mfa_contexts:
        refs = "".join(f"<saml:AuthnContextClassRef>{escape(c)}</saml:AuthnContextClassRef>" for c in reauth.mfa_contexts)
        context_part = f'<samlp:RequestedAuthnContext Comparison="minimum">{refs}</samlp:RequestedAuthnContext>'
    xml = (
        f'<samlp:AuthnRequest xmlns:samlp={quoteattr(SAMLP_NS)} xmlns:saml={quoteattr(SAML_NS)} '
        f'ID={quoteattr(req_id)} Version="2.0" IssueInstant={quoteattr(issue_instant)} '
        f'Destination={quoteattr(idp_sso_url)} ProtocolBinding={quoteattr(BINDING_POST)} '
        f'AssertionConsumerServiceURL={quoteattr(acs_url)}{force_part}>'
        f"<saml:Issuer>{escape(entity_id)}</saml:Issuer>"
        f"{context_part}"
        "</samlp:AuthnRequest>"
    ).encode("utf-8")

    redirect_url = _build_redirect_url(
        idp_sso_url, "SAMLRequest", xml, bool(cfg.get("sign_requests")), relay_state=relay_state
    )
    return redirect_url, req_id


def build_logout_request(
    cfg: dict, name_id: str, session_index: str = "", relay_state: str = ""
) -> tuple[str, str]:
    """Generate a SAML LogoutRequest redirect URL to `idp_slo_url`."""
    entity_id, _, _ = _sp_urls(cfg)
    idp_slo_url = (cfg.get("idp_slo_url") or "").strip()
    if not idp_slo_url:
        raise SamlError("SAML idp_slo_url is not configured")
    idp_slo_url = _require_https_url(idp_slo_url, "idp_slo_url")
    clean_name_id = (name_id or "").strip()
    if not clean_name_id:
        raise SamlError("SAML name_id is required for LogoutRequest")

    now = time.time()
    req_id = f"fk_slo_{secrets.token_hex(16)}"
    issue_instant = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _record_request_id(req_id, now)

    session_part = f"<samlp:SessionIndex>{escape(session_index.strip())}</samlp:SessionIndex>" if (session_index or "").strip() else ""
    xml = (
        f'<samlp:LogoutRequest xmlns:samlp={quoteattr(SAMLP_NS)} xmlns:saml={quoteattr(SAML_NS)} '
        f'ID={quoteattr(req_id)} Version="2.0" IssueInstant={quoteattr(issue_instant)} '
        f'Destination={quoteattr(idp_slo_url)}>'
        f"<saml:Issuer>{escape(entity_id)}</saml:Issuer>"
        f"<saml:NameID>{escape(clean_name_id)}</saml:NameID>"
        f"{session_part}"
        "</samlp:LogoutRequest>"
    ).encode("utf-8")

    redirect_url = _build_redirect_url(
        idp_slo_url, "SAMLRequest", xml, bool(cfg.get("sign_requests")), relay_state=relay_state
    )
    return redirect_url, req_id


def _idp_certs(cfg: dict) -> list[str]:
    certs: list[str] = []
    for c in cfg.get("idp_certs_pem") or []:
        c_str = str(c).strip()
        if c_str and c_str not in certs:
            certs.append(c_str)
    single_cert = (cfg.get("idp_cert_pem") or "").strip()
    if single_cert and single_cert not in certs:
        certs.append(single_cert)
    return certs


def _verify_xml_signature(root, certs: list[str], XMLVerifier):
    last_exc: Exception | None = None
    for cert_pem in certs:
        try:
            return XMLVerifier().verify(root, x509_cert=cert_pem)
        except Exception as exc:
            last_exc = exc
    raise SamlError(f"SAML XML signature verification failed: {last_exc}") from last_exc


def process_logout_request(saml_request_b64: str, cfg: dict) -> dict:
    """Parse and validate an IdP-initiated SAML LogoutRequest."""
    demo.stop()
    try:
        from lxml import etree
        from signxml import XMLVerifier
    except ImportError as exc:
        raise SamlError("signxml and lxml packages are required for SAML") from exc

    try:
        raw_bytes = base64.b64decode(saml_request_b64, validate=True)
        try:
            decomp = zlib.decompressobj(-zlib.MAX_WBITS)
            xml_bytes = decomp.decompress(raw_bytes, 512 * 1024)
            if decomp.unconsumed_tail:
                raise SamlError("SAML LogoutRequest payload exceeds maximum decompressed size")
        except zlib.error:
            if len(raw_bytes) > 512 * 1024:
                raise SamlError("SAML LogoutRequest payload exceeds maximum size")
            xml_bytes = raw_bytes
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        root = etree.fromstring(xml_bytes, parser=parser)
    except SamlError:
        raise
    except Exception as exc:
        raise SamlError(f"Invalid SAML LogoutRequest payload: {exc}") from exc

    if root.tag != f"{{{SAMLP_NS}}}LogoutRequest":
        raise SamlError("Expected SAML LogoutRequest element")

    certs = _idp_certs(cfg)
    if not certs:
        raise SamlError("SAML idp_cert_pem is not configured")
    if root.find(f"{{{DS_NS}}}Signature") is None:
        raise SamlError("SAML LogoutRequest signature missing")
    verified = _verify_xml_signature(root, certs, XMLVerifier)
    root = verified.signed_xml
    if root.tag != f"{{{SAMLP_NS}}}LogoutRequest":
        raise SamlError("Expected SAML LogoutRequest element")

    _, _, slo_url = _sp_urls(cfg)
    dest = root.attrib.get("Destination", "").strip()
    if dest != slo_url:
        raise SamlError("SAML LogoutRequest Destination missing or mismatch")

    now = time.time()
    issue_instant = root.attrib.get("IssueInstant", "").strip()
    if not issue_instant:
        raise SamlError("SAML LogoutRequest IssueInstant missing")
    issue_ts = _parse_iso_utc(issue_instant)
    if abs(now - issue_ts) > CLOCK_SKEW_S:
        raise SamlError("SAML LogoutRequest IssueInstant outside allowed clock skew")

    request_id = root.attrib.get("ID", "").strip()
    if not request_id:
        raise SamlError("SAML LogoutRequest ID missing")
    _record_assertion_id(f"slo:{request_id}", now + REQUEST_TTL_S, now)

    idp_entity_id = (cfg.get("idp_entity_id") or "").strip()
    if not idp_entity_id:
        raise SamlError("SAML idp_entity_id is not configured")
    issuer_el = root.find(f"{{{SAML_NS}}}Issuer")
    if issuer_el is None or (issuer_el.text or "").strip() != idp_entity_id:
        raise SamlError("SAML LogoutRequest Issuer mismatch")

    name_id_el = root.find(f"{{{SAML_NS}}}NameID")
    name_id = name_id_el.text.strip() if name_id_el is not None and name_id_el.text else ""
    if not name_id:
        raise SamlError("SAML LogoutRequest NameID missing")

    sess_el = root.find(f"{{{SAMLP_NS}}}SessionIndex")
    session_index = sess_el.text.strip() if sess_el is not None and sess_el.text else ""

    return {
        "name_id": name_id,
        "session_index": session_index,
        "request_id": request_id,
    }


def _hash_from_uri(uri: str | None):
    from cryptography.hazmat.primitives import hashes

    low = (uri or "").strip().lower()
    if "#mgf1sha" in low:       # an xenc11:MGF algorithm (http://www.w3.org/2009/xmlenc11#mgf1sha256): its hash
        low = low.replace("#mgf1sha", "#sha", 1)
    if not low or low.endswith("#sha1"):
        return hashes.SHA1()
    if low.endswith("#sha256"):
        return hashes.SHA256()
    if low.endswith("#sha384"):
        return hashes.SHA384()
    if low.endswith("#sha512"):
        return hashes.SHA512()
    raise SamlError(f"Unsupported SAML digest URI: {uri!r}")


def _decrypt_encrypted_assertion(enc_assertion_el, parser, etree, *, allow_cbc: bool = False):
    sp_key_pem = _read_config_secret("saml_sp_key").strip()
    if not sp_key_pem:
        log.warning("SAML SP private key is not configured for EncryptedAssertion decryption")
        raise SamlError("SAML decryption failed")

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        private_key = serialization.load_pem_private_key(sp_key_pem.encode("ascii"), password=None)
    except Exception as exc:
        log.warning("Failed to load SAML SP private key: %s", exc)
        raise SamlError("SAML decryption failed") from exc

    enc_data = enc_assertion_el.find(f"{{{XENC_NS}}}EncryptedData")
    if enc_data is None:
        log.debug("EncryptedData missing in EncryptedAssertion")
        raise SamlError("SAML decryption failed")

    data_method_el = enc_data.find(f"{{{XENC_NS}}}EncryptionMethod")
    data_alg = data_method_el.attrib.get("Algorithm", "") if data_method_el is not None else ""

    enc_key = enc_data.find(f".//{{{XENC_NS}}}EncryptedKey")
    if enc_key is None:
        enc_key = enc_assertion_el.find(f"{{{XENC_NS}}}EncryptedKey")
    if enc_key is None:
        log.debug("EncryptedKey missing in EncryptedAssertion")
        raise SamlError("SAML decryption failed")

    key_method_el = enc_key.find(f"{{{XENC_NS}}}EncryptionMethod")
    key_alg = key_method_el.attrib.get("Algorithm", "") if key_method_el is not None else ""
    if key_alg not in (f"{XENC_NS}rsa-oaep-mgf1p", f"{XENC11_NS}rsa-oaep"):
        log.warning("Unsupported SAML EncryptedKey algorithm: %s", key_alg)
        raise SamlError("SAML decryption failed")

    digest_el = key_method_el.find(f"{{{DS_NS}}}DigestMethod") if key_method_el is not None else None
    oaep_hash = _hash_from_uri(digest_el.attrib.get("Algorithm", "") if digest_el is not None else "")
    mgf_el = key_method_el.find(f"{{{XENC11_NS}}}MGF") if key_method_el is not None else None
    mgf_hash = _hash_from_uri(mgf_el.attrib.get("Algorithm", "") if mgf_el is not None else "")

    key_cipher_el = enc_key.find(f"{{{XENC_NS}}}CipherData/{{{XENC_NS}}}CipherValue")
    if key_cipher_el is None or not key_cipher_el.text:
        log.debug("EncryptedKey CipherValue missing")
        raise SamlError("SAML decryption failed")
    try:
        key_cipher_bytes = base64.b64decode(key_cipher_el.text.strip(), validate=True)
        cek = private_key.decrypt(
            key_cipher_bytes,
            padding.OAEP(mgf=padding.MGF1(algorithm=mgf_hash), algorithm=oaep_hash, label=None),
        )
    except Exception as exc:
        log.debug("Failed to decrypt SAML EncryptedKey: %s", exc)
        raise SamlError("SAML decryption failed") from exc

    data_cipher_el = enc_data.find(f"{{{XENC_NS}}}CipherData/{{{XENC_NS}}}CipherValue")
    if data_cipher_el is None or not data_cipher_el.text:
        log.debug("EncryptedData CipherValue missing")
        raise SamlError("SAML decryption failed")
    try:
        cipher_bytes = base64.b64decode(data_cipher_el.text.strip(), validate=True)
    except Exception as exc:
        log.debug("Invalid base64 in SAML EncryptedData CipherValue: %s", exc)
        raise SamlError("SAML decryption failed") from exc

    if data_alg in (f"{XENC11_NS}aes128-gcm", f"{XENC11_NS}aes256-gcm"):
        expected_key_len = 16 if data_alg.endswith("aes128-gcm") else 32
        if len(cek) != expected_key_len:
            log.debug("Decrypted CEK length mismatch for AES-GCM: got %d expected %d", len(cek), expected_key_len)
            raise SamlError("SAML decryption failed")
        if len(cipher_bytes) < 12:
            log.debug("EncryptedData CipherValue too short for AES-GCM")
            raise SamlError("SAML decryption failed")
        iv, ct_and_tag = cipher_bytes[:12], cipher_bytes[12:]
        try:
            pt_bytes = AESGCM(cek).decrypt(iv, ct_and_tag, None)
        except Exception as exc:
            log.debug("Failed to decrypt SAML AES-GCM EncryptedData: %s", exc)
            raise SamlError("SAML decryption failed") from exc
    elif data_alg in (f"{XENC_NS}aes128-cbc", f"{XENC_NS}aes256-cbc"):
        if not allow_cbc:
            log.warning("Rejected unauthenticated SAML AES-CBC EncryptedAssertion (%s)", data_alg)
            raise SamlError("SAML decryption failed")
        expected_key_len = 16 if data_alg.endswith("aes128-cbc") else 32
        if len(cek) != expected_key_len:
            log.debug("Decrypted CEK length mismatch for AES-CBC: got %d expected %d", len(cek), expected_key_len)
            raise SamlError("SAML decryption failed")
        if len(cipher_bytes) < 16:
            log.debug("EncryptedData CipherValue too short for AES-CBC")
            raise SamlError("SAML decryption failed")
        iv, ct = cipher_bytes[:16], cipher_bytes[16:]
        try:
            decryptor = Cipher(algorithms.AES(cek), modes.CBC(iv)).decryptor()
            padded = decryptor.update(ct) + decryptor.finalize()
        except Exception as exc:
            log.debug("Failed to decrypt SAML AES-CBC EncryptedData: %s", exc)
            raise SamlError("SAML decryption failed") from exc
        if not padded:
            log.debug("Empty decrypted SAML assertion")
            raise SamlError("SAML decryption failed")
        pad_len = padded[-1]
        if pad_len < 1 or pad_len > 16 or pad_len > len(padded) or any(b != pad_len for b in padded[-pad_len:]):
            log.debug("Invalid padding in decrypted SAML assertion")
            raise SamlError("SAML decryption failed")
        pt_bytes = padded[:-pad_len]
    else:
        log.warning("Unsupported SAML EncryptedData algorithm: %s", data_alg)
        raise SamlError("SAML decryption failed")

    try:
        return etree.fromstring(pt_bytes, parser=parser)
    except Exception as exc:
        log.debug("Invalid XML in decrypted SAML assertion: %s", exc)
        raise SamlError("SAML decryption failed") from exc


def _one_assertion(el) -> None:
    """A Response carries at most one Assertion or EncryptedAssertion, anywhere in it (nested in Extensions, Advice or
    another Response included): a second one is how signature wrapping hides an unsigned subject, so it is refused."""
    tags = (f"{{{SAML_NS}}}Assertion", f"{{{SAML_NS}}}EncryptedAssertion")
    found = sum(1 for e in el.iter() if e.tag in tags)
    if found > 1:
        raise SamlError(f"SAML Response must carry exactly one Assertion (found {found})")


def process_acs_response(saml_response_b64: str, cfg: dict) -> dict:
    """Verify a base64-encoded SAMLResponse (XMLDSig, InResponseTo, Audience, Recipient, time window)."""
    demo.stop()
    try:
        from lxml import etree
        from signxml import XMLVerifier
    except ImportError as exc:
        raise SamlError("signxml and lxml packages are required for SAML") from exc

    certs = _idp_certs(cfg)
    if not certs:
        raise SamlError("SAML idp_cert_pem is not configured")
    entity_id, acs_url, _ = _sp_urls(cfg)

    try:
        raw_xml = base64.b64decode(saml_response_b64, validate=True)
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        root = etree.fromstring(raw_xml, parser=parser)
    except Exception as exc:
        raise SamlError(f"Invalid SAMLResponse payload: {exc}") from exc
    _one_assertion(root)

    # If the Response itself is unsigned and contains an EncryptedAssertion, decrypt first so
    # XMLVerifier can verify the inner Assertion's signature.
    pre_enc = root.find(f"{{{SAML_NS}}}EncryptedAssertion")
    if pre_enc is not None and root.find(f"{{{DS_NS}}}Signature") is None:
        decrypted_el = _decrypt_encrypted_assertion(
            pre_enc, parser, etree, allow_cbc=bool(cfg.get("allow_cbc_encryption", False))
        )
        root.replace(pre_enc, decrypted_el)
        _one_assertion(root)

    verified = _verify_xml_signature(root, certs, XMLVerifier)
    signed_el = verified.signed_xml

    now = time.time()
    is_response_signed = signed_el.tag == f"{{{SAMLP_NS}}}Response"
    if signed_el.tag == f"{{{SAML_NS}}}Assertion":
        if root.tag == f"{{{SAMLP_NS}}}Response" and "Destination" in root.attrib:
            if root.attrib.get("Destination", "").strip() != acs_url:
                raise SamlError("SAML Response Destination mismatch")
        assertion = signed_el
    elif is_response_signed:
        resp_dest = signed_el.attrib.get("Destination", "").strip()
        if resp_dest != acs_url:
            raise SamlError("SAML Response Destination missing or mismatch")
        status_code_el = signed_el.find(f"{{{SAMLP_NS}}}Status/{{{SAMLP_NS}}}StatusCode")
        status_val = status_code_el.attrib.get("Value", "").strip() if status_code_el is not None else ""
        if status_val != "urn:oasis:names:tc:SAML:2.0:status:Success":
            raise SamlError("SAML Response status is not Success")
        assertion = signed_el.find(f"{{{SAML_NS}}}Assertion")
        if assertion is None:
            enc_assertion = signed_el.find(f"{{{SAML_NS}}}EncryptedAssertion")
            if enc_assertion is not None:
                assertion = _decrypt_encrypted_assertion(
                    enc_assertion, parser, etree, allow_cbc=bool(cfg.get("allow_cbc_encryption", False))
                )
                signed_el.replace(enc_assertion, assertion)
                _one_assertion(signed_el)
    else:
        raise SamlError("Signed SAML element must be Assertion or Response")

    if assertion is None:
        raise SamlError("SAML Assertion missing")

    idp_entity_id = (cfg.get("idp_entity_id") or "").strip()
    if not idp_entity_id:
        raise SamlError("SAML idp_entity_id is not configured")
    issuer_el = assertion.find(f"{{{SAML_NS}}}Issuer")
    if issuer_el is None and is_response_signed:
        issuer_el = signed_el.find(f"{{{SAML_NS}}}Issuer")
    if issuer_el is None or (issuer_el.text or "").strip() != idp_entity_id:
        raise SamlError("SAML Issuer mismatch")

    subject = assertion.find(f"{{{SAML_NS}}}Subject")
    if subject is None:
        raise SamlError("SAML Subject missing")
    subj_conf = subject.find(f"{{{SAML_NS}}}SubjectConfirmation")
    if subj_conf is None:
        raise SamlError("SAML SubjectConfirmation missing")
    method = subj_conf.attrib.get("Method", "").strip()
    if method != "urn:oasis:names:tc:SAML:2.0:cm:bearer":
        raise SamlError("SAML SubjectConfirmation Method must be bearer")
    subj_conf_data = subj_conf.find(f"{{{SAML_NS}}}SubjectConfirmationData")
    if subj_conf_data is None:
        raise SamlError("SAML SubjectConfirmationData missing")
    recipient = subj_conf_data.attrib.get("Recipient", "").strip()
    if recipient != acs_url:
        raise SamlError("SAML Recipient mismatch")
    sc_nooa = subj_conf_data.attrib.get("NotOnOrAfter")
    if not sc_nooa:
        raise SamlError("SAML SubjectConfirmationData NotOnOrAfter missing")
    if now - CLOCK_SKEW_S >= _parse_iso_utc(sc_nooa):
        raise SamlError("SAML SubjectConfirmationData has expired (NotOnOrAfter)")
    sc_irt = subj_conf_data.attrib.get("InResponseTo", "").strip()
    if not sc_irt:
        raise SamlError("SAML SubjectConfirmationData InResponseTo missing")
    if is_response_signed:
        resp_irt = signed_el.attrib.get("InResponseTo", "").strip()
        if resp_irt and resp_irt != sc_irt:
            raise SamlError("SAML SubjectConfirmationData InResponseTo mismatch")
    if not _consume_request_id(sc_irt, now):
        raise SamlError("Invalid, expired, or replayed SAML InResponseTo")

    conditions = assertion.find(f"{{{SAML_NS}}}Conditions")
    if conditions is None:
        raise SamlError("SAML Conditions missing")
    nb = conditions.attrib.get("NotBefore")
    nooa = conditions.attrib.get("NotOnOrAfter")
    if not nb or not nooa:
        raise SamlError("SAML Conditions NotBefore/NotOnOrAfter missing")
    if now + CLOCK_SKEW_S < _parse_iso_utc(nb):
        raise SamlError("SAML Assertion is not yet valid (NotBefore)")
    nooa_ts = _parse_iso_utc(nooa)
    if now - CLOCK_SKEW_S >= nooa_ts:
        raise SamlError("SAML Assertion has expired (NotOnOrAfter)")

    assertion_id = assertion.attrib.get("ID", "").strip()
    if not assertion_id:
        raise SamlError("SAML Assertion ID missing")
    _record_assertion_id(assertion_id, nooa_ts + CLOCK_SKEW_S, now)

    audiences = [
        el.text.strip()
        for el in conditions.findall(f"{{{SAML_NS}}}AudienceRestriction/{{{SAML_NS}}}Audience")
        if el.text and el.text.strip()
    ]
    if entity_id not in audiences:
        raise SamlError("SAML Audience mismatch")

    name_id_el = subject.find(f"{{{SAML_NS}}}NameID")
    name_id = name_id_el.text.strip() if name_id_el is not None and name_id_el.text else ""
    if not name_id:
        raise SamlError("SAML NameID missing")
    # an account is keyed on the NameID: a transient one changes at every sign-in and would make a new account each time
    if (name_id_el.attrib.get("Format") or "").strip() == NAMEID_TRANSIENT:
        raise SamlError("SAML transient NameID cannot identify an account")

    authn_stmt = assertion.find(f"{{{SAML_NS}}}AuthnStatement")
    session_index = authn_stmt.attrib.get("SessionIndex", "").strip() if authn_stmt is not None else ""
    authn_instant_raw = authn_stmt.attrib.get("AuthnInstant", "").strip() if authn_stmt is not None else ""
    auth_time: dt.datetime | None = (
        dt.datetime.fromtimestamp(_parse_iso_utc(authn_instant_raw), tz=dt.timezone.utc)
        if authn_instant_raw
        else None
    )
    # an answer to a ForceAuthn request must have signed in at or after it; an assertion without AuthnInstant counts
    # as signed in a day ago, so it never meets a freshness requirement
    reauth = current_reauth()
    if reauth is not None and not reauth_time_ok(auth_time, reauth):
        raise SamlError("SAML AuthnInstant missing or before the reauthentication request")
    if auth_time is None:
        auth_time = no_auth_time()
    acr_el = (
        authn_stmt.find(f"{{{SAML_NS}}}AuthnContext/{{{SAML_NS}}}AuthnContextClassRef")
        if authn_stmt is not None
        else None
    )
    idp_acr = (acr_el.text.strip() if acr_el is not None and acr_el.text else "")[:256]
    # a class ref is never read as methods: it is the session's idp_acr, multi-factor only when policy
    # `sso.mfa_contexts` lists it (policy.federated_aal); the session's amr is ("fed",)
    idp_amr: tuple[str, ...] = ()

    attrs: dict[str, list[str]] = {}
    for attr_el in assertion.findall(f"{{{SAML_NS}}}AttributeStatement/{{{SAML_NS}}}Attribute"):
        aname = attr_el.attrib.get("Name", "").strip()
        if not aname:
            continue
        vals = [
            v.text.strip()
            for v in attr_el.findall(f"{{{SAML_NS}}}AttributeValue")
            if v.text and v.text.strip()
        ]
        attrs.setdefault(aname, []).extend(vals)

    role_attr = cfg.get("role_attr") or "groups"
    groups = attrs.get(role_attr, [])
    email = (attrs.get("email") or attrs.get("mail") or [""])[0]
    display_name = (attrs.get("displayName") or attrs.get("cn") or [name_id])[0]
    username = (attrs.get("uid") or attrs.get("username") or [name_id])[0]

    return {
        "issuer": idp_entity_id,
        "subject": name_id,
        "name_id": name_id,
        "username": username,
        "display_name": display_name,
        "email": email,
        "groups": groups,
        "session_index": session_index,
        "in_response_to": sc_irt,
        "idp_acr": idp_acr,
        "idp_amr": idp_amr,
        "auth_time": auth_time,
    }
