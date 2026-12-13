"""Certificate management and scheduled ACME renewal helper ops."""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import stat
import time
import warnings

from spoolwarden import config, demo
from spoolwarden.core.plugins import AccessRule, OpSpec

from .ops_system import _restart_kit
from .protocol import PEM_MAX, Refused, _n_flag, _n_int, _n_list, _n_raw, _n_text
from .tx import (
    _CALLER,
    _caller_actor,
    _enterprise_enabled,
    _helper_event,
    _helper_write_tx,
    _pg_load_policy,
    _repos,
    _store,
)

ACME_CSR_TTL_S = 3600


def _pg_get_decrypted_secret(name: str) -> str:
    from spoolwarden.enterprise import secrets_store
    with _store().read.helper() as tx:
        enc = _repos().secrets.get_config_secret(tx, name)
    if not enc:
        return ""
    try:
        return secrets_store.decrypt_secret(name, enc)
    except Exception:  # noqa: BLE001
        return ""


def _cert_info(req: dict) -> dict:
    from spoolwarden.enterprise import certs
    try:
        return {"cert": certs.cert_info()}
    except certs.CertError as e:
        raise Refused(400, str(e)) from e


def _cert_renew_self(req: dict) -> dict:
    from spoolwarden.enterprise import certs
    extra_dns = req.get("extra_dns") if req.get("extra_dns") is not None else req.get("hosts")
    if extra_dns is None:
        extra_dns = ()
    elif not isinstance(extra_dns, (list, tuple)):
        raise Refused(400, "extra_dns must be a list", field="extra_dns")
    days = req.get("days")
    if days is None:
        days_val = 398
    elif isinstance(days, int) and not isinstance(days, bool) and days >= 1:
        days_val = days
    else:
        raise Refused(400, "days must be a positive integer", field="days")
    demo.stop()
    try:
        info = certs.cert_renew_self(extra_dns=extra_dns, days=days_val)
    except (certs.CertError, ValueError) as e:
        raise Refused(400, str(e)) from e
    _restart_kit()
    return {"cert": info}


def _cert_csr(req: dict) -> dict:
    from spoolwarden.enterprise import certs
    sans = req.get("sans")
    if sans is None:
        sans = ()
    elif not isinstance(sans, (list, tuple)):
        raise Refused(400, "sans must be a list", field="sans")
    key_type = req.get("key_type") or "ec256"
    if not isinstance(key_type, str):
        raise Refused(400, "key_type must be a string", field="key_type")
    demo.stop()
    try:
        csr = certs.cert_csr(req.get("cn") or "", sans=sans, key_type=key_type)
    except (certs.CertError, ValueError) as e:
        raise Refused(400, str(e)) from e
    return {"csr": csr}


def _cert_upload(req: dict) -> dict:
    from spoolwarden.enterprise import certs
    cert_pem, key_pem, chain_pem = req.get("cert"), req.get("key"), req.get("chain")
    if not isinstance(cert_pem, str) or not cert_pem.strip():
        raise Refused(400, "cert must be PEM text", field="cert")
    if key_pem is not None:
        if not isinstance(key_pem, str):
            raise Refused(400, "key must be PEM text", field="key")
        if not key_pem.strip():
            key_pem = None
    if chain_pem is not None and not isinstance(chain_pem, str):
        raise Refused(400, "chain must be PEM text", field="chain")
    demo.stop()
    try:
        info = certs.cert_upload(cert_pem, key_pem=key_pem, chain_pem=chain_pem)
    except (certs.CertError, ValueError) as e:
        raise Refused(400, str(e)) from e
    _restart_kit()
    return {"cert": info}


def _cert_ca_bundle(req: dict) -> dict:
    from spoolwarden.enterprise import certs, secrets_store
    if req.get("delete") is not True and req.get("bundle") is None:
        raise Refused(400, "bundle must be PEM text (or delete: true)", field="bundle")
    demo.stop()
    fresh = req.get("ldap_bind_password")
    if fresh is not None and (not isinstance(fresh, str) or not fresh or len(fresh) > 512):
        raise Refused(400, "ldap_bind_password must be a non-empty string", field="ldap_bind_password")
    before = _pg_get_decrypted_secret("ca_bundle")
    try:
        if req.get("delete") is True:
            certs.cert_ca_bundle(None)
        else:
            bundle = req.get("bundle")
            if not isinstance(bundle, str) or not bundle.strip():
                raise Refused(400, "bundle must be PEM text", field="bundle")
            certs.cert_ca_bundle(bundle)
    except (certs.CertError, ValueError) as e:
        raise Refused(400, str(e)) from e
    out: dict = {}
    after = _pg_get_decrypted_secret("ca_bundle")
    with _store().read.helper() as rtx:
        has_ldap_pw = bool(_repos().secrets.get_config_secret(rtx, "ldap_bind_pw"))
    if after != before and has_ldap_pw:
        updated_by = _CALLER.get("username") or _CALLER.get("user_id") or "root"
        with _helper_write_tx() as tx:
            if fresh:
                enc = secrets_store.encrypt_secret("ldap_bind_pw", fresh)
                _repos().secrets.set_config_secret(tx, "ldap_bind_pw", enc, updated_by)
            else:
                _repos().secrets.delete_config_secret(tx, "ldap_bind_pw")
                out["ldap_bind_password_cleared"] = True
                tx.event("enterprise.policy_changed", {"type": "hub"}, _caller_actor(),
                         {"setting": "ldap", "state": "bind_password_cleared", "changes": "the CA bundle changed"})
    _restart_kit()
    return out


def _cert_acme_renew(req: dict) -> dict:
    from spoolwarden.enterprise import acme_client
    pol = _pg_load_policy()
    cfg = dict(pol.get("acme") or {})
    directory_url = str(req.get("directory_url") or cfg.get("directory_url") or "").strip()
    domains = req.get("domains") if req.get("domains") is not None else cfg.get("domains") or []
    if not isinstance(domains, (list, tuple)) or not all(isinstance(d, str) for d in domains):
        raise Refused(400, "domains must be a list of hostnames", field="domains")
    email = str(req.get("email") if req.get("email") is not None else cfg.get("email") or "").strip()
    ca_pem = str(req.get("ca_pem") or "")
    demo.stop()
    try:
        info = acme_client.obtain_certificate(directory_url, list(domains), email=email, ca_pem=ca_pem)
    except (acme_client.AcmeError, ValueError) as e:
        raise Refused(400, str(e)) from e
    _restart_kit()
    return {"cert": info}


def _acme_key_path() -> Path:
    return config.paths().etc / "enterprise" / "acme_csr_key.pem"


def _acme_domains() -> list[str]:
    if not _enterprise_enabled():
        raise Refused(409, "the Enterprise Feature is off")
    pol = _pg_load_policy()
    if not (pol.get("toggles") or {}).get("acme_enabled"):
        raise Refused(403, "ACME certificates are turned off")
    domains = [str(d).strip() for d in ((pol.get("acme") or {}).get("domains") or []) if str(d).strip()]
    if not domains:
        raise Refused(409, "no ACME domains are set")
    return domains


def _pending_acme_key() -> bytes | None:
    from spoolwarden.enterprise import policy
    path = _acme_key_path()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or time.time() - st.st_mtime > ACME_CSR_TTL_S:
        return None
    return policy._read_nofollow(path) or None


def _acme_csr(req: dict) -> dict:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import NameOID
    from spoolwarden.enterprise import acme_client, policy
    domains = _acme_domains()
    demo.stop()
    live = _pending_acme_key()
    if live is None:
        csr_der, key_pem = acme_client._build_csr(domains)
        policy._write_atomic(_acme_key_path(), key_pem, 0o600)
        return {"csr": x509.load_der_x509_csr(csr_der).public_bytes(serialization.Encoding.PEM).decode("ascii")}
    key = serialization.load_pem_private_key(live, password=None)
    sans: list[x509.GeneralName] = []
    for raw in dict.fromkeys(domains):
        try:
            sans.append(x509.IPAddress(ipaddress.ip_address(raw)))
        except ValueError:
            sans.append(x509.DNSName(raw))
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domains[0])]))
           .add_extension(x509.SubjectAlternativeName(sans), critical=False).sign(key, hashes.SHA256()))
    return {"csr": csr.public_bytes(serialization.Encoding.PEM).decode("ascii")}


def _acme_roots() -> list:
    import ssl
    from cryptography import x509
    pems: list[bytes] = []
    try:
        bundle = _pg_get_decrypted_secret("ca_bundle")
    except Exception:  # noqa: BLE001
        bundle = ""
    if bundle.strip():
        pems.append(bundle.encode("utf-8"))
    files = []
    try:
        import certifi
        files.append(certifi.where())
    except ImportError:
        pass
    files.append(ssl.get_default_verify_paths().cafile or "")
    for f in files:
        try:
            if f and os.path.isfile(f):
                pems.append(Path(f).read_bytes())
        except OSError:
            continue
    roots = []
    end = b"-----END CERTIFICATE-----"
    for pem in pems:
        for block in pem.split(end)[:-1]:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    roots.append(x509.load_pem_x509_certificate(block + end + b"\n"))
            except ValueError:
                continue
    return roots


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def _acme_chain_error(leaf, cert_pem: str, chain_pem: str | None, names: set[str]) -> str | None:
    from cryptography import x509
    from cryptography.x509 import verification as xv
    roots = _acme_roots()
    if not roots:
        return "there is no CA to check the certificate against"
    try:
        sent = x509.load_pem_x509_certificates((cert_pem + "\n" + (chain_pem or "")).encode("utf-8"))
    except ValueError:
        return "the certificate chain is not PEM"
    name = sorted(names)[0]
    try:
        subject = x509.IPAddress(ipaddress.ip_address(name)) if _is_ip(name) else x509.DNSName(name)
        verifier = xv.PolicyBuilder().store(xv.Store(roots)).build_server_verifier(subject)
        verifier.verify(leaf, [c for c in sent if c != leaf])
    except (xv.VerificationError, ValueError, TypeError) as e:
        return f"the certificate does not chain to a trusted ACME CA ({str(e)[:120]})"
    return None


def _verify_acme_leaf(cert_pem: str, chain_pem: str | None, domains: set[str], key_pem: bytes):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    try:
        leaf = x509.load_pem_x509_certificate(cert_pem.encode("utf-8"))
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except (ValueError, x509.ExtensionNotFound):
        raise Refused(400, "cert must be a PEM certificate with subject alternative names", field="cert") from None
    names = {str(n).lower().rstrip(".") for n in san.get_values_for_type(x509.DNSName)}
    names |= {str(a) for a in san.get_values_for_type(x509.IPAddress)}
    if not names or not names <= domains:
        raise Refused(403, "the certificate names are not the ACME domains of the policy", field="cert")
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    try:
        pending_pub = serialization.load_pem_private_key(key_pem, password=None).public_key()
        same = (pending_pub.public_bytes(serialization.Encoding.DER, spki)
                == leaf.public_key().public_bytes(serialization.Encoding.DER, spki))
    except (ValueError, TypeError):
        same = False
    if not same:
        raise Refused(400, "the certificate is not for the ACME key waiting here", field="cert")
    if why := _acme_chain_error(leaf, cert_pem, chain_pem, names):
        raise Refused(403, why, field="cert")


def _acme_install(req: dict) -> dict:
    from spoolwarden.enterprise import certs, policy
    domains = {d.lower().rstrip(".") for d in _acme_domains()}
    cert_pem, chain_pem = req.get("cert"), req.get("chain")
    if not isinstance(cert_pem, str) or not cert_pem.strip() or len(cert_pem) > 256 * 1024:
        raise Refused(400, "cert must be PEM text", field="cert")
    if chain_pem is not None and (not isinstance(chain_pem, str) or len(chain_pem) > 256 * 1024):
        raise Refused(400, "chain must be PEM text", field="chain")
    path = _acme_key_path()
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise Refused(409, "no ACME key is waiting for a certificate") from None
    if not stat.S_ISREG(st.st_mode) or time.time() - st.st_mtime > ACME_CSR_TTL_S:
        path.unlink(missing_ok=True)
        raise Refused(409, "the waiting ACME key has expired; the next renewal makes a new one")
    key_pem = policy._read_nofollow(path)
    _verify_acme_leaf(cert_pem, chain_pem, domains, key_pem)
    demo.stop()
    try:
        info = certs.cert_upload(cert_pem, key_pem=key_pem, chain_pem=chain_pem)
    except (certs.CertError, ValueError) as e:
        raise Refused(400, str(e)) from e
    path.unlink(missing_ok=True)
    _helper_event(
        "cert.changed", {"type": "hub", "id": "tls"},
        {"action": "acme_renewed", "subject": str(info.get("subject") or ""),
         "expires": str(info.get("not_after") or ""), "fingerprint": str(info.get("sha256_fingerprint") or "")},
        {"type": "service", "name": "acme"},
    )
    _restart_kit()
    return {"cert": info}


_CERT_RO = AccessRule(min_role="enterprise.certs", allow_local_setup=True, step_up=False, allow_setup_code=True)
_CERT_ADMIN = AccessRule(min_role="administrator", allow_local_setup=True, step_up=True, allow_setup_code=True)

OP_SPECS: tuple[OpSpec, ...] = (
    OpSpec("cert_info", {}, _CERT_RO, _cert_info),
    OpSpec("cert_renew_self", {"extra_dns": _n_list(_n_text(253), 100), "hosts": _n_list(_n_text(253), 100), "days": _n_int},
           _CERT_ADMIN, _cert_renew_self, "cert.changed"),
    OpSpec("cert_csr", {"cn": _n_text(253), "sans": _n_list(_n_text(253), 100), "key_type": _n_text(16)},
           _CERT_ADMIN, _cert_csr),
    OpSpec("cert_upload", {"cert": _n_raw(PEM_MAX), "key": _n_raw(PEM_MAX), "chain": _n_raw(PEM_MAX)}, _CERT_ADMIN,
           _cert_upload, "cert.changed"),
    OpSpec("cert_ca_bundle", {"delete": _n_flag, "bundle": _n_raw(PEM_MAX), "ldap_bind_password": _n_raw(1024)},
           _CERT_ADMIN, _cert_ca_bundle, "cert.changed"),
    OpSpec("cert_acme_renew", {"directory_url": _n_text(2048), "domains": _n_list(_n_text(253), 100),
                               "email": _n_text(320), "ca_pem": _n_raw(PEM_MAX)}, _CERT_ADMIN, _cert_acme_renew, "cert.changed"),
    OpSpec("acme_csr", {}, AccessRule(), _acme_csr),
    OpSpec("acme_install", {"cert": _n_raw(), "chain": _n_raw()}, AccessRule(), _acme_install, "cert.changed"),
)
