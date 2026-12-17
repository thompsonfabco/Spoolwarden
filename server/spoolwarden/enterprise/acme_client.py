"""Pure-cryptography ACME v2 (RFC 8555) HTTP-01 certificate client."""
from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID

from . import certs, egress, policy, secrets_store

_DEFAULT_TIMEOUT = 30
_POLL_INTERVAL = 0.5
_MAX_POLLS = 60
_DEFAULT_DIRECTORY_URL = policy.DEFAULTS["acme"]["directory_url"]

_challenge_lock = threading.Lock()
_challenges: dict[str, str] = {}
_ORIG_URLOPEN = urllib.request.urlopen


class AcmeError(RuntimeError):
    """Raised when an ACME v2 operation fails."""


def register_challenge(token: str, key_auth: str) -> None:
    """Store an HTTP-01 challenge token -> key authorization mapping in memory."""
    with _challenge_lock:
        _challenges[token] = key_auth


def get_challenge(token: str) -> str | None:
    """Return the key authorization for an HTTP-01 token, or None if not present."""
    with _challenge_lock:
        return _challenges.get(token)


def clear_challenge(token: str) -> None:
    """Remove an HTTP-01 challenge token from the in-memory store."""
    with _challenge_lock:
        _challenges.pop(token, None)


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_int(value: int, length: int) -> str:
    return _b64u(value.to_bytes(length, "big"))


def _jwk(account_key: ec.EllipticCurvePrivateKey) -> dict[str, str]:
    nums = account_key.public_key().public_numbers()
    return {
        "crv": "P-256",
        "kty": "EC",
        "x": _b64u_int(nums.x, 32),
        "y": _b64u_int(nums.y, 32),
    }


def _jwk_thumbprint(account_key: ec.EllipticCurvePrivateKey) -> str:
    canonical = json.dumps(_jwk(account_key), separators=(",", ":"), sort_keys=True).encode("utf-8")
    return _b64u(hashlib.sha256(canonical).digest())


def _store_account_key(
    pem: str,
    *,
    directory_url: str = _DEFAULT_DIRECTORY_URL,
    account_url: str = "",
    tx: Any = None,
) -> None:
    from . import store
    from .store.repos import ops as ops_repo

    try:
        enc = secrets_store.encrypt_secret("acme_account_key", pem)
    except (secrets_store.SecretsError, OSError) as exc:
        raise AcmeError(f"cannot encrypt the ACME account key: {exc}") from exc
    dir_key = str(directory_url or _DEFAULT_DIRECTORY_URL).strip()
    if tx is not None:
        ops_repo.acme_account_put(tx, dir_key, str(account_url or ""), enc)
        return
    with store.get("service").write.task("acme") as wtx:
        ops_repo.acme_account_put(wtx, dir_key, str(account_url or ""), enc)


def ensure_account_key(
    directory_url: str = _DEFAULT_DIRECTORY_URL,
    *,
    tx: Any = None,
) -> ec.EllipticCurvePrivateKey:
    """Load or generate and persist the ACME EC P-256 account key in PostgreSQL (`ops.acme_account`)."""
    from . import store
    from .store.repos import ops as ops_repo

    dir_key = str(directory_url or _DEFAULT_DIRECTORY_URL).strip()
    if tx is not None:
        row = ops_repo.acme_account_get(tx, dir_key)
    else:
        with store.get("service").write.task("acme") as wtx:
            row = ops_repo.acme_account_get(wtx, dir_key)

    raw: str | None = None
    if row is not None and row.key_enc:
        stored = row.key_enc.strip()
        if not stored.startswith(secrets_store.ENC_PREFIX):
            raise AcmeError("the stored ACME account key is not encrypted")
        try:
            raw = secrets_store.decrypt_secret("acme_account_key", stored)
        except (secrets_store.SecretsError, OSError) as exc:
            raise AcmeError(f"cannot read the stored ACME account key: {exc}") from exc

    if raw:
        key = serialization.load_pem_private_key(raw.encode("utf-8"), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise AcmeError("Stored acme_account_key is not an EC private key")
        return key

    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    _store_account_key(pem, directory_url=dir_key, account_url="", tx=tx)
    return key


def _build_ssl_context(ca_pem: str) -> ssl.SSLContext | None:
    if ca_pem and ca_pem.strip():
        return ssl.create_default_context(cadata=ca_pem)
    return None


_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
_CGNAT_V4 = ipaddress.ip_network("100.64.0.0/10")


def _is_disallowed_acme_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
    allow_private_ip: bool = False,
) -> bool:
    if egress.embedded_refused(addr):   # ::a.b.c.d, NAT64, 6to4, Teredo carrying a private or loopback address
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_multicast
        or (isinstance(addr, ipaddress.IPv4Address) and addr in _LINK_LOCAL_V4)
        or (
            not allow_private_ip
            and (
                addr.is_private
                or not addr.is_global
                or (isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_V4)
            )
        )
    )


def _resolve_and_pin_ip(url: str, *, allow_private_ip: bool = False) -> str:
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise AcmeError(f"ACME URL must use https:// scheme: {url!r}")
    host = parsed.hostname
    if not host:
        raise AcmeError(f"ACME URL is missing hostname: {url!r}")
    return _pin_acme_host(host, parsed.port or 443, allow_private_ip=allow_private_ip)


def _pin_acme_host(host: str, port: int, *, allow_private_ip: bool) -> str:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if egress.via_proxy():  # the proxy resolves the name; every address spelling is still checked here
            try:
                return egress.name_for_proxy(
                    host, lambda a: _is_disallowed_acme_ip(a, allow_private_ip=allow_private_ip))
            except ValueError as exc:
                raise AcmeError(f"ACME URL cannot target this host: {exc}") from None
    try:
        egress.check_host(host, lambda a: _is_disallowed_acme_ip(a, allow_private_ip=allow_private_ip),
                          strict_name=False)
    except ValueError as exc:
        raise AcmeError(f"ACME URL cannot target this host: {exc}") from None
    try:
        infos = egress.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise AcmeError(f"Failed to resolve ACME host {host!r}: {exc}") from exc
    if not infos:
        raise AcmeError(f"ACME host {host!r} resolved to no addresses")
    pinned_ip: str | None = None
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise AcmeError(f"Invalid resolved IP {ip_str!r} for ACME host {host!r}") from exc
        if _is_disallowed_acme_ip(addr, allow_private_ip=allow_private_ip):
            raise AcmeError(f"ACME URL resolves to disallowed IP address {ip_str!r}")
        if pinned_ip is None:
            pinned_ip = str(addr)
    if pinned_ip is None:
        raise AcmeError(f"ACME host {host!r} resolved to no usable addresses")
    return pinned_ip


def _http01_identifier(host: object) -> tuple[str, str]:
    """Use the same identity for a requested name and its authorization."""
    if not isinstance(host, str) or not host.isascii() or not egress.valid_host(host):
        raise AcmeError("Invalid host for HTTP-01 authorization")
    try:
        return "ip", str(ipaddress.ip_address(host))
    except ValueError:
        return "dns", host.lower().removesuffix(".")


def _preflight_http01(host: str, token: str, key_auth: str, *, allow_private_ip: bool) -> None:
    """Check the deployment from here. Only the CA can verify its external path."""
    expected = key_auth.encode("ascii")
    conn = http.client.HTTPConnection(host, 80, timeout=5)
    try:
        pinned = _pin_acme_host(host, 80, allow_private_ip=allow_private_ip)
        conn.sock = egress.create_connection((pinned, 80), timeout=conn.timeout)
        conn.request("GET", f"/.well-known/acme-challenge/{token}", headers={"Connection": "close"})
        with conn.getresponse() as response:
            if response.status == 200 and response.read(len(expected) + 1) == expected:
                return
    except (AcmeError, OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    raise AcmeError(
        f"HTTP-01 preflight failed for {host}. Check DNS and firewall rules. Forward HTTP port 80 "
        "requests for /.well-known/acme-challenge/ to the Hub serving the challenge. "
        "In addition to directory HTTPS, check that the Hub can send outbound HTTP to each challenge "
        "host on port 80, including CONNECT to port 80 through any configured egress proxy, then retry. "
        "A successful local check cannot guarantee reachability from the certificate authority."
    )


def _validate_acme_url(url: str, *, allow_private_ip: bool = False) -> str:
    _resolve_and_pin_ip(url, allow_private_ip=allow_private_ip)
    return url


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, *, pinned_ip: str, **kwargs):
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):
        sock = egress.create_connection(        # through network.egress_proxy when one is set
            (self._pinned_ip or self.host, self.port),
            self.timeout,
            self.source_address,
        )
        if self._tunnel_host:
            server_hostname = self._tunnel_host
            self.sock = sock
            self._tunnel()
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, *, context: ssl.SSLContext | None, pinned_ip: str):
        super().__init__(context=context)
        self._pinned_ip = pinned_ip

    def https_open(self, req):
        return self.do_open(
            lambda h, **kw: _PinnedHTTPSConnection(h, pinned_ip=self._pinned_ip, **kw),
            req,
            context=self._context,
        )


def _build_https_opener(ctx: ssl.SSLContext | None, *, pinned_ip: str | None = None) -> urllib.request.OpenerDirector:
    """Build an HTTPS-only OpenerDirector without FileHandler, FTPHandler, or redirect handlers."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.UnknownHandler())
    # always the pinned handler: without a pinned address it connects by name, filtered in egress (E15)
    opener.add_handler(_PinnedHTTPSHandler(context=ctx, pinned_ip=pinned_ip))
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    return opener


def _read_bounded(resp, limit: int = 512 * 1024) -> bytes:
    try:
        data = resp.read(limit + 1)
    except TypeError:
        data = resp.read()
    if len(data) > limit:
        raise AcmeError(f"ACME HTTP response exceeds {limit} bytes")
    return data


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    ca_pem: str = "",
    http_client: Any = None,
    allow_private_ip: bool = False,
) -> tuple[int, dict[str, str], bytes]:
    req_headers = dict(headers or {})
    if http_client is not None:
        if callable(http_client):
            status, resp_headers, resp_body = http_client(method, url, headers=req_headers, body=body)
        elif hasattr(http_client, "request"):
            status, resp_headers, resp_body = http_client.request(method, url, headers=req_headers, body=body)
        else:
            raise AcmeError("http_client must be callable or have a .request() method")
        norm_headers = {str(k).lower(): str(v) for k, v in (resp_headers or {}).items()}
        if isinstance(resp_body, str):
            resp_body = resp_body.encode("utf-8")
        return int(status), norm_headers, resp_body or b""

    pinned_ip = _resolve_and_pin_ip(url, allow_private_ip=allow_private_ip)
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    ctx = _build_ssl_context(ca_pem)
    opener = _build_https_opener(ctx, pinned_ip=pinned_ip) if urllib.request.urlopen is _ORIG_URLOPEN else None
    try:
        resp_ctx = (
            opener.open(req, timeout=_DEFAULT_TIMEOUT)
            if opener is not None
            else urllib.request.urlopen(req, timeout=_DEFAULT_TIMEOUT, context=ctx)
        )
        with resp_ctx as resp:
            norm_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, norm_headers, _read_bounded(resp, 512 * 1024)
    except urllib.error.HTTPError as exc:
        norm_headers = {k.lower(): v for k, v in exc.headers.items()}
        try:
            err_body = exc.read(512 * 1024)
        except TypeError:
            err_body = exc.read()
        return exc.code, norm_headers, err_body[: 512 * 1024]
    except urllib.error.URLError as exc:
        raise AcmeError(f"ACME HTTP request to {url} failed: {exc.reason}") from exc


def _parse_json(body: bytes, context: str) -> dict[str, Any]:
    if not body:
        return {}
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise AcmeError(f"Invalid JSON from ACME {context}: {exc}") from exc
    if not isinstance(data, dict):
        raise AcmeError(f"Expected JSON object from ACME {context}")
    return data


def _sign_es256(account_key: ec.EllipticCurvePrivateKey, signing_input: bytes) -> str:
    der_sig = account_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return _b64u(raw_sig)


def _jws_post(
    url: str,
    payload: dict[str, Any] | None,
    account_key: ec.EllipticCurvePrivateKey,
    nonce: str,
    *,
    kid: str | None = None,
    ca_pem: str = "",
    http_client: Any = None,
    allow_private_ip: bool = False,
) -> tuple[int, dict[str, str], bytes, str]:
    """Send an RFC 8555 ES256-signed JWS POST (or POST-as-GET when payload is None)."""
    current_nonce = nonce
    for attempt in range(2):
        protected: dict[str, Any] = {
            "alg": "ES256",
            "nonce": current_nonce,
            "url": url,
        }
        if kid:
            protected["kid"] = kid
        else:
            protected["jwk"] = _jwk(account_key)

        protected_b64 = _b64u(json.dumps(protected, separators=(",", ":")).encode("utf-8"))
        payload_b64 = "" if payload is None else _b64u(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{protected_b64}.{payload_b64}".encode("ascii")
        jws_body = json.dumps(
            {
                "protected": protected_b64,
                "payload": payload_b64,
                "signature": _sign_es256(account_key, signing_input),
            },
            separators=(",", ":"),
        ).encode("utf-8")

        status, headers, body = _http_request(
            "POST",
            url,
            headers={"Content-Type": "application/jose+json"},
            body=jws_body,
            ca_pem=ca_pem,
            http_client=http_client,
            allow_private_ip=allow_private_ip,
        )
        next_nonce = headers.get("replay-nonce", current_nonce)
        if status == 400 and attempt == 0:
            err = _parse_json(body, "error") if body else {}
            if err.get("type") == "urn:ietf:params:acme:error:badNonce" and next_nonce:
                current_nonce = next_nonce
                continue
        return status, headers, body, next_nonce
    raise AcmeError(f"ACME JWS POST to {url} failed after badNonce retry")


def _fetch_nonce(
    new_nonce_url: str,
    *,
    ca_pem: str = "",
    http_client: Any = None,
    allow_private_ip: bool = False,
) -> str:
    status, headers, _ = _http_request(
        "HEAD",
        new_nonce_url,
        ca_pem=ca_pem,
        http_client=http_client,
        allow_private_ip=allow_private_ip,
    )
    nonce = headers.get("replay-nonce")
    if not nonce:
        status, headers, _ = _http_request(
            "GET",
            new_nonce_url,
            ca_pem=ca_pem,
            http_client=http_client,
            allow_private_ip=allow_private_ip,
        )
        nonce = headers.get("replay-nonce")
    if not nonce or status >= 400:
        raise AcmeError(f"Failed to obtain ACME Replay-Nonce from {new_nonce_url} (status {status})")
    return nonce


def _build_csr(domains: list[str]) -> tuple[bytes, bytes]:
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    builder = x509.CertificateSigningRequestBuilder().subject_name(
        x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domains[0])])
    )
    san_list: list[x509.GeneralName] = []
    for raw in dict.fromkeys(d.strip() for d in domains if d.strip()):
        try:
            san_list.append(x509.IPAddress(ipaddress.ip_address(raw)))
        except ValueError:
            san_list.append(x509.DNSName(raw))
    if san_list:
        builder = builder.add_extension(x509.SubjectAlternativeName(san_list), critical=False)
    csr = builder.sign(leaf_key, hashes.SHA256())
    priv_pem = leaf_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return csr.public_bytes(serialization.Encoding.DER), priv_pem


def _poll_order(
    order_url: str,
    account_key: ec.EllipticCurvePrivateKey,
    nonce: str,
    kid: str,
    *,
    target_statuses: tuple[str, ...],
    ca_pem: str = "",
    http_client: Any = None,
    allow_private_ip: bool = False,
) -> tuple[dict[str, Any], str]:
    current_nonce = nonce
    for _ in range(_MAX_POLLS):
        status, _, body, current_nonce = _jws_post(
            order_url,
            None,
            account_key,
            current_nonce,
            kid=kid,
            ca_pem=ca_pem,
            http_client=http_client,
            allow_private_ip=allow_private_ip,
        )
        if status >= 400:
            raise AcmeError(f"ACME order poll failed ({status}): {body.decode('utf-8', 'ignore')}")
        order = _parse_json(body, "order poll")
        order_status = order.get("status")
        if order_status == "invalid":
            raise AcmeError(f"ACME order became invalid: {order}")
        if order_status in target_statuses:
            return order, current_nonce
        time.sleep(_POLL_INTERVAL)
    raise AcmeError(f"Timed out waiting for ACME order status {target_statuses}")


def obtain_certificate(
    directory_url: str,
    domains: list[str],
    email: str = "",
    ca_pem: str = "",
    *,
    http_client: Any = None,
    install: bool = True,
    allow_private_ip: bool = False,
    csr_pem: str | None = None,
) -> dict:
    """Obtain and install a TLS certificate via ACME v2 HTTP-01. `csr_pem`: finalize with that CSR (the root helper's,
    whose key stays with root); the certificate then comes back with no key, and is never installed here."""
    clean_domains = [str(d).strip() for d in domains if str(d).strip()]
    if not directory_url or not clean_domains:
        raise AcmeError("directory_url and at least one domain are required")
    if csr_pem is not None and install:
        raise AcmeError("a certificate for an outside CSR is installed by the key's owner")

    effective_ca = ca_pem if ca_pem else (secrets_store.get_config_secret("ca_bundle") or "")

    status, _, dir_body = _http_request(
        "GET",
        directory_url,
        ca_pem=effective_ca,
        http_client=http_client,
        allow_private_ip=allow_private_ip,
    )
    if status >= 400:
        raise AcmeError(f"Failed to fetch ACME directory ({status})")
    directory = _parse_json(dir_body, "directory")
    for key in ("newNonce", "newAccount", "newOrder"):
        if not directory.get(key):
            raise AcmeError(f"ACME directory missing {key!r}")

    nonce = _fetch_nonce(
        directory["newNonce"],
        ca_pem=effective_ca,
        http_client=http_client,
        allow_private_ip=allow_private_ip,
    )
    account_key = ensure_account_key(directory_url)
    thumbprint = _jwk_thumbprint(account_key)

    acct_payload: dict[str, Any] = {"termsOfServiceAgreed": True}
    if email and email.strip():
        acct_payload["contact"] = [f"mailto:{email.strip()}"]

    status, acct_headers, acct_body, nonce = _jws_post(
        directory["newAccount"],
        acct_payload,
        account_key,
        nonce,
        ca_pem=effective_ca,
        http_client=http_client,
        allow_private_ip=allow_private_ip,
    )
    if status >= 400:
        raise AcmeError(f"ACME account registration failed ({status}): {acct_body.decode('utf-8', 'ignore')}")
    kid = acct_headers.get("location")
    if not kid:
        raise AcmeError("ACME newAccount response missing Location header")
    try:
        pem = account_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        _store_account_key(pem, directory_url=directory_url, account_url=kid)
    except Exception:  # noqa: BLE001 - account_url update is best-effort once key is stored
        pass

    requested = dict.fromkeys(_http01_identifier(dom) for dom in clean_domains)
    identifiers = [{"type": kind, "value": host} for kind, host in requested]

    status, order_headers, order_body, nonce = _jws_post(
        directory["newOrder"],
        {"identifiers": identifiers},
        account_key,
        nonce,
        kid=kid,
        ca_pem=effective_ca,
        http_client=http_client,
        allow_private_ip=allow_private_ip,
    )
    if status >= 400:
        raise AcmeError(f"ACME newOrder failed ({status}): {order_body.decode('utf-8', 'ignore')}")
    order = _parse_json(order_body, "newOrder")
    order_url = order_headers.get("location") or order.get("url")
    if not order_url:
        raise AcmeError("ACME newOrder response missing order Location")

    registered_tokens: list[str] = []
    pending_urls: list[str] = []
    remaining = set(requested)
    try:
        authorizations = order.get("authorizations")
        if not isinstance(authorizations, list) or len(authorizations) != len(remaining):
            raise AcmeError("HTTP-01 order must include one authorization per requested host")
        for authz_url in authorizations:
            status, _, authz_body, nonce = _jws_post(
                authz_url,
                None,
                account_key,
                nonce,
                kid=kid,
                ca_pem=effective_ca,
                http_client=http_client,
                allow_private_ip=allow_private_ip,
            )
            if status >= 400:
                raise AcmeError(f"ACME authorization fetch failed ({status})")
            authz = _parse_json(authz_body, "authorization")
            identifier = authz.get("identifier")
            if not isinstance(identifier, dict) or authz.get("wildcard", False) is not False:
                raise AcmeError("HTTP-01 requires a non-wildcard authorization identifier")
            kind, host = _http01_identifier(identifier.get("value"))
            if identifier.get("type") != kind or (kind, host) not in remaining:
                raise AcmeError("Unexpected or duplicate HTTP-01 authorization identifier")
            remaining.remove((kind, host))
            if authz.get("status") == "valid":
                continue

            http_chal = next(
                (c for c in authz.get("challenges", []) if c.get("type") == "http-01"),
                None,
            )
            if not http_chal or not http_chal.get("token") or not http_chal.get("url"):
                raise AcmeError(f"No http-01 challenge available for authorization {authz_url}")

            token = http_chal["token"]
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", token):
                raise AcmeError("Invalid HTTP-01 challenge token")
            key_auth = f"{token}.{thumbprint}"
            register_challenge(token, key_auth)
            registered_tokens.append(token)
            _preflight_http01(host, token, key_auth, allow_private_ip=allow_private_ip)
            pending_urls.append(http_chal["url"])

        # A broken route on any requested host must stop the entire order before validation.
        for challenge_url in pending_urls:
            status, _, chal_body, nonce = _jws_post(
                challenge_url,
                {},
                account_key,
                nonce,
                kid=kid,
                ca_pem=effective_ca,
                http_client=http_client,
                allow_private_ip=allow_private_ip,
            )
            if status >= 400:
                raise AcmeError(f"ACME challenge trigger failed ({status}): {chal_body.decode('utf-8', 'ignore')}")

        if order.get("status") not in ("ready", "valid"):
            order, nonce = _poll_order(
                order_url,
                account_key,
                nonce,
                kid,
                target_statuses=("ready", "valid"),
                ca_pem=effective_ca,
                http_client=http_client,
                allow_private_ip=allow_private_ip,
            )
    finally:
        for token in registered_tokens:
            clear_challenge(token)

    if csr_pem is not None:
        try:
            csr_der = x509.load_pem_x509_csr(csr_pem.encode("utf-8")).public_bytes(serialization.Encoding.DER)
        except ValueError as exc:
            raise AcmeError("the CSR is not PEM") from exc
        priv_pem = None
    else:
        csr_der, priv_pem = _build_csr(clean_domains)
    if order.get("status") != "valid" or not order.get("certificate"):
        finalize_url = order.get("finalize")
        if not finalize_url:
            raise AcmeError("ACME order missing finalize URL")
        status, _, fin_body, nonce = _jws_post(
            finalize_url,
            {"csr": _b64u(csr_der)},
            account_key,
            nonce,
            kid=kid,
            ca_pem=effective_ca,
            http_client=http_client,
            allow_private_ip=allow_private_ip,
        )
        if status >= 400:
            raise AcmeError(f"ACME order finalize failed ({status}): {fin_body.decode('utf-8', 'ignore')}")
        fin_order = _parse_json(fin_body, "finalize")
        if fin_order.get("status") == "valid" and fin_order.get("certificate"):
            order = fin_order
        else:
            order, nonce = _poll_order(
                order_url,
                account_key,
                nonce,
                kid,
                target_statuses=("valid",),
                ca_pem=effective_ca,
                http_client=http_client,
                allow_private_ip=allow_private_ip,
            )

    cert_url = order.get("certificate")
    if not cert_url:
        raise AcmeError("ACME valid order missing certificate URL")

    status, _, cert_pem, _ = _jws_post(
        cert_url,
        None,
        account_key,
        nonce,
        kid=kid,
        ca_pem=effective_ca,
        http_client=http_client,
        allow_private_ip=allow_private_ip,
    )
    if status >= 400 or not cert_pem:
        raise AcmeError(f"ACME certificate download failed ({status})")

    if not install:
        return {
            "cert_pem": cert_pem.decode("utf-8"),
            "key_pem": priv_pem.decode("utf-8") if priv_pem is not None else None,
            "domains": list(clean_domains),
        }
    return certs.cert_upload(cert_pem, key_pem=priv_pem)


def renew_if_needed(cfg: dict, ca_pem: str = "", *, install: bool = True, csr_pem: str | None = None) -> dict | None:
    """Renew the active certificate via ACME if `days_left <= renew_days_before`."""
    threshold = int(cfg.get("renew_days_before", 30))
    info = certs.cert_info()
    if info["days_left"] > threshold:
        return None
    directory_url = str(cfg.get("directory_url", "")).strip()
    domains = list(cfg.get("domains") or [])
    email = str(cfg.get("email", "")).strip()
    kwargs: dict = {"email": email, "ca_pem": ca_pem}
    if not install:
        kwargs["install"] = False
    if cfg.get("allow_private_ip"):
        kwargs["allow_private_ip"] = True
    if csr_pem is not None:
        kwargs["csr_pem"] = csr_pem
    return obtain_certificate(directory_url, domains, **kwargs)
