"""OpenID Connect (OIDC) Authorization Code + PKCE discovery, auth URL, and ID token verification."""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import config, demo
from . import egress, pending_cap
from .policy import _locked_file, _read_nofollow, _write_atomic

STATE_TTL_S = 600
CLOCK_SKEW_S = 120
MAX_STATE_ENTRIES = 1000
MAX_PENDING_PER_CLIENT = pending_cap.MAX_PENDING_PER_CLIENT
SUPPORTED_ALGS = frozenset({"RS256", "ES256", "PS256"})
# OpenID Connect Back-Channel Logout 1.0: the event a logout token must carry, how old its `iat` may be, and how many
# seen token ids (jti) the replay store holds; a store full of live ids refuses further tokens, never drops a live one.
BACKCHANNEL_LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
LOGOUT_TOKEN_MAX_AGE_S = 600
MAX_LOGOUT_JTI = 1000
_BLOCKED_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fe80::/10"),
)
_CGNAT_V4 = ipaddress.ip_network("100.64.0.0/10")


class OidcError(Exception):
    """Raised when OIDC discovery, token exchange, or ID token validation fails."""


class PendingLimit(OidcError):
    """Every pending sign-in slot is held by other clients' live flows: refuse, never evict theirs."""


def _states_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "oidc_states.xml", "enterprise/oidc_states.xml")


def _b64url_decode(data: str) -> bytes:
    if not isinstance(data, str) or not data:
        raise OidcError("Invalid base64url segment")
    pad = "=" * ((4 - len(data) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(data + pad)
    except Exception as exc:
        raise OidcError(f"Invalid base64url encoding: {exc}") from exc


def _b64url_int(data: str) -> int:
    raw = _b64url_decode(data)
    if not raw:
        raise OidcError("Empty JWK integer field")
    return int.from_bytes(raw, "big")


def _ssl_context(ca_pem: str = "") -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if (ca_pem or "").strip():
        try:
            ctx.load_verify_locations(cadata=ca_pem)
        except Exception as exc:
            raise OidcError(f"Invalid CA PEM bundle: {exc}") from exc
    return ctx


def _is_disallowed_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    allow_private_ip: bool = False,
) -> bool:
    if egress.embedded_refused(ip):     # ::a.b.c.d, NAT64, 6to4, Teredo carrying a private or loopback address
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or any(ip in net for net in _BLOCKED_NETS)
        or (
            not allow_private_ip
            and (ip.is_private or not ip.is_global or ip in _CGNAT_V4)
        )
    )


def _resolve_and_pin_ip(url: str, *, allow_private_ip: bool = False) -> str:
    """Validate an HTTPS OIDC URL, resolve all A/AAAA records, and return a pinned safe IP."""
    parsed = urllib.parse.urlsplit((url or "").strip())
    if parsed.scheme.lower() != "https":
        raise OidcError("OIDC URL must start with https://")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise OidcError("OIDC URL is missing a hostname")
    if host == "localhost" or host.endswith(".localhost"):
        raise OidcError("OIDC URL cannot target loopback host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_disallowed_ip(ip, allow_private_ip=allow_private_ip):
            raise OidcError("OIDC URL cannot target loopback, link-local, private, or metadata address")
        return str(ip)
    if egress.via_proxy():      # the proxy resolves the name; every address spelling is still checked here
        try:
            return egress.name_for_proxy(host, lambda a: _is_disallowed_ip(a, allow_private_ip=allow_private_ip))
        except ValueError as exc:
            raise OidcError(f"OIDC URL cannot target this host: {exc}") from None
    try:
        egress.check_host(host, lambda a: _is_disallowed_ip(a, allow_private_ip=allow_private_ip), strict_name=False)
    except ValueError as exc:
        raise OidcError(f"OIDC URL cannot target this host: {exc}") from None
    try:
        infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise OidcError(f"OIDC URL hostname resolution failed: {exc}") from exc
    pinned_ip: str | None = None
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if _is_disallowed_ip(resolved_ip, allow_private_ip=allow_private_ip):
            raise OidcError("OIDC URL resolves to a disallowed IP address")
        if pinned_ip is None:
            pinned_ip = str(resolved_ip)
    if pinned_ip is None:
        raise OidcError("OIDC URL hostname resolution failed: no usable IP address")
    return pinned_ip


def _validate_remote_url(url: str, *, allow_http: bool = False, allow_private_ip: bool = False) -> None:
    if not allow_http:
        _resolve_and_pin_ip(url, allow_private_ip=allow_private_ip)
        return
    parsed = urllib.parse.urlsplit((url or "").strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise OidcError("OIDC URL must start with https:// or http://")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise OidcError("OIDC URL is missing a hostname")


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, *, pinned_ip: str, **kwargs):
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):
        sock = egress.create_connection(        # through network.egress_proxy when one is set
            (self._pinned_ip, self.port),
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
    def __init__(
        self,
        *,
        context: ssl.SSLContext,
        pinned_ips: dict[str, str],
        allow_private_ip: bool = False,
    ):
        super().__init__(context=context)
        self._pinned_ips = pinned_ips
        self._allow_private_ip = allow_private_ip

    def https_open(self, req):
        host = (urllib.parse.urlsplit(req.full_url).hostname or "").strip().lower()
        pinned_ip = self._pinned_ips.get(host)
        if not pinned_ip:
            pinned_ip = _resolve_and_pin_ip(req.full_url, allow_private_ip=self._allow_private_ip)
            self._pinned_ips[host] = pinned_ip
        return self.do_open(
            lambda h, **kw: _PinnedHTTPSConnection(h, pinned_ip=pinned_ip, **kw),
            req,
            context=self._context,
        )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise OidcError(f"OIDC HTTP redirect ({code}) is not allowed for token requests")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, pinned_ips: dict[str, str] | None = None, *, allow_private_ip: bool = False):
        super().__init__()
        self._pinned_ips = pinned_ips if pinned_ips is not None else {}
        self._allow_private_ip = allow_private_ip

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        pinned_ip = _resolve_and_pin_ip(newurl, allow_private_ip=self._allow_private_ip)
        new_host = (urllib.parse.urlsplit(newurl).hostname or "").strip().lower()
        if new_host:
            self._pinned_ips[new_host] = pinned_ip
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_default_opener(
    ca_pem: str = "",
    *,
    allow_redirects: bool = True,
    pinned_ips: dict[str, str] | None = None,
    allow_private_ip: bool = False,
) -> urllib.request.OpenerDirector:
    ctx = _ssl_context(ca_pem)
    pins = pinned_ips if pinned_ips is not None else {}
    director = urllib.request.OpenerDirector()
    for handler in (
        _PinnedHTTPSHandler(context=ctx, pinned_ips=pins, allow_private_ip=allow_private_ip),
        urllib.request.HTTPDefaultErrorHandler(),
        _SafeRedirectHandler(pins, allow_private_ip=allow_private_ip) if allow_redirects else _NoRedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        director.add_handler(handler)
    return director


def _open_request(
    req: urllib.request.Request,
    *,
    ca_pem: str = "",
    opener=None,
    timeout: float = 10.0,
    allow_redirects: bool = True,
    allow_private_ip: bool = False,
):
    if opener is not None:
        _validate_remote_url(req.full_url, allow_http=True, allow_private_ip=allow_private_ip)
        if hasattr(opener, "open"):
            return opener.open(req, timeout=timeout)
        return opener(req, timeout=timeout)
    pinned_ip = _resolve_and_pin_ip(req.full_url, allow_private_ip=allow_private_ip)
    host = (urllib.parse.urlsplit(req.full_url).hostname or "").strip().lower()
    return _build_default_opener(
        ca_pem,
        allow_redirects=allow_redirects,
        pinned_ips={host: pinned_ip},
        allow_private_ip=allow_private_ip,
    ).open(req, timeout=timeout)


def _read_bounded(resp, limit: int = 512 * 1024) -> bytes:
    try:
        data = resp.read(limit + 1)
    except TypeError:
        data = resp.read()
    if len(data) > limit:
        raise OidcError(f"OIDC HTTP response exceeds {limit} bytes")
    return data


def _fetch_json(
    url: str,
    *,
    ca_pem: str = "",
    opener=None,
    data: bytes | None = None,
    headers: dict | None = None,
    allow_redirects: bool | None = None,
    allow_private_ip: bool = False,
) -> dict:
    if allow_redirects is None:
        allow_redirects = data is None
    req = urllib.request.Request(url, data=data, headers=headers or {"Accept": "application/json"})
    try:
        with _open_request(
            req,
            ca_pem=ca_pem,
            opener=opener,
            timeout=10.0,
            allow_redirects=allow_redirects,
            allow_private_ip=allow_private_ip,
        ) as resp:
            raw = _read_bounded(resp, 512 * 1024)
    except OidcError:
        raise
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            try:
                err_raw = exc.read(1024)
            except TypeError:
                err_raw = exc.read()
            body = err_raw.decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise OidcError(f"OIDC HTTP {exc.code} from {url}: {body or exc.reason}") from exc
    except Exception as exc:
        raise OidcError(f"OIDC request failed for {url}: {exc}") from exc

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise OidcError(f"Invalid JSON from {url}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise OidcError(f"Expected JSON object from {url}")
    return parsed


def _logout_jti_path() -> Path:
    return demo.where(config.paths().state / "enterprise" / "oidc_logout_jti.xml", "enterprise/oidc_logout_jti.xml")


def _parse_states_xml(raw: bytes) -> dict[str, dict]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise OidcError(f"Malformed OIDC state XML: {exc}") from exc
    states: dict[str, dict] = {}
    for el in root.findall("flow"):
        st = el.attrib.get("state", "")
        if not st:
            continue
        states[st] = {
            "nonce": el.attrib.get("nonce", ""),
            "code_verifier": el.attrib.get("code_verifier", ""),
            "redirect_uri": el.attrib.get("redirect_uri", ""),
            "expires_at": float(el.attrib.get("expires_at", "0")),
            "client": el.attrib.get("client", ""),
        }
    return states


def _render_states_xml(states: dict[str, dict]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<oidc-states version="1">']
    for st, info in sorted(states.items()):
        lines.append(
            "  <flow "
            f"state={quoteattr(st)} "
            f"nonce={quoteattr(str(info.get('nonce', '')))} "
            f"code_verifier={quoteattr(str(info.get('code_verifier', '')))} "
            f"redirect_uri={quoteattr(str(info.get('redirect_uri', '')))} "
            f"expires_at={quoteattr(repr(float(info.get('expires_at', 0.0))))}"
            + (f" client={quoteattr(str(info['client']))}" if info.get("client") else "")
            + "/>"
        )
    lines.append("</oidc-states>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _cap_states(states: dict[str, dict], limit: int = MAX_STATE_ENTRIES) -> dict[str, dict]:
    if len(states) <= limit:
        return states
    kept = sorted(states.items(), key=lambda item: float(item[1].get("expires_at", 0.0)), reverse=True)[:limit]
    return dict(kept)


pending_victim = pending_cap.pending_victim


def _admit_flow(states: dict[str, dict], client: str) -> None:
    """Make room for one more of `client`'s flows (expired ones are already gone), by the caps of
    `pending_cap.drops_for`: the address first, its IPv6 /64 second, the whole store last."""
    aged = [(float(v.get("expires_at", 0.0)), k, str(v.get("client") or "")) for k, v in states.items()]
    try:
        drops = pending_cap.drops_for(aged, client, MAX_STATE_ENTRIES)
    except pending_cap.Full:
        raise PendingLimit("too many OIDC sign-ins are in progress; try again in a few minutes") from None
    for key in drops:
        states.pop(key, None)


def _store_flow(state: str, nonce: str, code_verifier: str, redirect_uri: str, now: float, client: str = "") -> None:
    path = _states_path()
    with _locked_file(path):
        states = _parse_states_xml(_read_nofollow(path))
        states = {k: v for k, v in states.items() if now < v["expires_at"]}
        if client:
            _admit_flow(states, client)
        states[state] = {
            "nonce": nonce,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "expires_at": now + STATE_TTL_S,
            "client": client,
        }
        states = _cap_states(states)
        _write_atomic(path, _render_states_xml(states), 0o600)


def _pop_flow(state: str, now: float) -> dict | None:
    if not state:
        return None
    path = _states_path()
    with _locked_file(path):
        states = _parse_states_xml(_read_nofollow(path))
        flow = states.pop(state, None)
        states = _cap_states({k: v for k, v in states.items() if now < v["expires_at"]})
        _write_atomic(path, _render_states_xml(states), 0o600)
    if flow is None or now >= flow["expires_at"]:
        return None
    return flow


def discover(issuer_url: str, ca_pem: str = "", *, opener=None, allow_private_ip: bool = False) -> dict:
    """Fetch and validate `<issuer_url>/.well-known/openid-configuration`."""
    base = (issuer_url or "").strip().rstrip("/")
    _validate_remote_url(base, allow_http=(opener is not None), allow_private_ip=allow_private_ip)
    doc = _fetch_json(
        f"{base}/.well-known/openid-configuration",
        ca_pem=ca_pem,
        opener=opener,
        allow_private_ip=allow_private_ip,
    )
    for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        val = doc.get(key)
        if not isinstance(val, str) or not val.strip():
            raise OidcError(f"OIDC discovery document missing {key}")
    return doc


def build_auth_url(
    cfg: dict,
    redirect_uri: str,
    *,
    discovery: dict | None = None,
    ca_pem: str = "",
    client: str = "",
) -> tuple[str, dict]:
    """Generate OIDC Authorization Code + PKCE URL and persist single-use state, held for `client` (the caller's
    address; raises PendingLimit when every slot is another client's)."""
    client_id = str(cfg.get("client_id") or "").strip()
    if not client_id:
        raise OidcError("OIDC client_id is not configured")
    redirect = str(redirect_uri or cfg.get("redirect_uri") or "").strip()
    if not redirect:
        raise OidcError("OIDC redirect_uri is not configured")

    disc = discovery
    allow_private_ip = bool(cfg.get("allow_private_ip", False))
    if disc is None:
        if cfg.get("authorization_endpoint"):
            disc = {"authorization_endpoint": cfg["authorization_endpoint"]}
        else:
            disc = discover(
                str(cfg.get("issuer_url") or ""),
                ca_pem=ca_pem,
                allow_private_ip=allow_private_ip,
            )
    auth_endpoint = str(disc.get("authorization_endpoint") or "").strip()
    if not auth_endpoint:
        raise OidcError("OIDC authorization_endpoint is missing")
    parsed_auth = urllib.parse.urlsplit(auth_endpoint)
    if parsed_auth.scheme.lower() != "https" or not parsed_auth.netloc:
        raise OidcError("OIDC authorization_endpoint must start with https://")

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    _store_flow(state, nonce, code_verifier, redirect, time.time(), client)

    scopes = str(cfg.get("scopes") or "openid profile email groups").strip() or "openid"
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect,
        "scope": scopes,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    split = urllib.parse.urlsplit(auth_endpoint)
    existing_q = urllib.parse.parse_qsl(split.query, keep_blank_values=True)
    merged_q = urllib.parse.urlencode(existing_q + list(params.items()))
    auth_url = urllib.parse.urlunsplit((split.scheme, split.netloc, split.path, merged_q, split.fragment))
    return auth_url, {"state": state, "nonce": nonce}


def _select_jwk(jwks: dict, header: dict) -> dict:
    keys = jwks.get("keys")
    if not isinstance(keys, list) or not keys:
        raise OidcError("JWKS contains no keys")
    kid = header.get("kid")
    alg = header.get("alg")
    expected_kty = "EC" if alg == "ES256" else "RSA"
    for k in keys:
        if not isinstance(k, dict):
            continue
        if kid is not None and k.get("kid") != kid:
            continue
        if k.get("kty") and k.get("kty") != expected_kty:
            continue
        if k.get("use") and k.get("use") != "sig":
            continue
        return k
    raise OidcError("No matching JWK found for ID token")


def _verify_jwt_signature(id_token: str, jwks: dict) -> tuple[dict, dict]:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils

    parts = (id_token or "").split(".")
    if len(parts) != 3:
        raise OidcError("Malformed ID token JWT")
    header_b64, payload_b64, sig_b64 = parts

    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except OidcError:
        raise
    except Exception as exc:
        raise OidcError(f"Malformed ID token JSON: {exc}") from exc

    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise OidcError("ID token header and payload must be JSON objects")

    alg = header.get("alg")
    if alg not in SUPPORTED_ALGS:
        raise OidcError(f"Unsupported ID token signing algorithm: {alg!r}")

    jwk = _select_jwk(jwks, header)
    sig = _b64url_decode(sig_b64)
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")

    try:
        if alg in ("RS256", "PS256"):
            n = _b64url_int(jwk.get("n", ""))
            e = _b64url_int(jwk.get("e", ""))
            pub = rsa.RSAPublicNumbers(e, n).public_key()
            pad = (
                padding.PKCS1v15()
                if alg == "RS256"
                else padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)
            )
            pub.verify(sig, signing_input, pad, hashes.SHA256())
        elif alg == "ES256":
            if jwk.get("crv") not in (None, "P-256"):
                raise OidcError(f"Unsupported EC curve for ES256: {jwk.get('crv')!r}")
            x = _b64url_int(jwk.get("x", ""))
            y = _b64url_int(jwk.get("y", ""))
            pub = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
            if len(sig) != 64:
                raise OidcError("Invalid ES256 signature length")
            r = int.from_bytes(sig[:32], "big")
            s = int.from_bytes(sig[32:], "big")
            der_sig = utils.encode_dss_signature(r, s)
            pub.verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))
    except OidcError:
        raise
    except InvalidSignature as exc:
        raise OidcError("ID token signature verification failed") from exc
    except Exception as exc:
        raise OidcError(f"ID token signature verification error: {exc}") from exc

    return header, claims


def _map_role(groups: list[str], cfg: dict) -> str:
    group_rules = cfg.get("group_rules") or []
    lower_groups = {g.lower() for g in groups}
    group_set = set(groups)
    for rule in group_rules:
        if not isinstance(rule, dict):
            continue
        r_grp = str(rule.get("group") or "").strip()
        r_role = str(rule.get("role") or "").strip()
        if r_grp and r_role and (r_grp in group_set or r_grp.lower() in lower_groups):
            return r_role

    group_map = cfg.get("group_map") or {}
    lower_map = {str(k).lower(): str(v) for k, v in group_map.items()}
    for grp in groups:
        if grp in group_map:
            return str(group_map[grp])
        if grp.lower() in lower_map:
            return lower_map[grp.lower()]
    return str(cfg.get("default_role") or "viewer")


def exchange_and_verify(
    code: str,
    state: str,
    cfg: dict,
    client_secret: str = "",
    redirect_uri: str = "",
    ca_pem: str = "",
    *,
    opener=None,
    jwks_override: dict | None = None,
) -> dict:
    """Exchange authorization code for tokens, verify ID token, and map OIDC claims."""
    if not code or not state:
        raise OidcError("Missing OIDC authorization code or state")

    client_id = str(cfg.get("client_id") or "").strip()
    if not client_id:
        raise OidcError("OIDC client_id is not configured")

    now = time.time()
    flow = _pop_flow(state, now)
    if flow is None:
        raise OidcError("Invalid or expired OIDC state")

    allow_private_ip = bool(cfg.get("allow_private_ip", False))
    token_endpoint = str(cfg.get("token_endpoint") or "").strip()
    jwks_uri = str(cfg.get("jwks_uri") or "").strip()
    expected_issuer = str(cfg.get("issuer_url") or "").strip().rstrip("/")
    if not token_endpoint or (jwks_override is None and not jwks_uri):
        disc = discover(
            str(cfg.get("issuer_url") or ""),
            ca_pem=ca_pem,
            opener=opener,
            allow_private_ip=allow_private_ip,
        )
        token_endpoint = token_endpoint or str(disc["token_endpoint"])
        jwks_uri = jwks_uri or str(disc["jwks_uri"])
        if not expected_issuer and disc.get("issuer"):
            expected_issuer = str(disc["issuer"]).strip().rstrip("/")

    redirect = str(redirect_uri or flow.get("redirect_uri") or cfg.get("redirect_uri") or "").strip()
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect,
        "client_id": client_id,
        "code_verifier": flow["code_verifier"],
    }
    if client_secret:
        form["client_secret"] = client_secret

    token_resp = _fetch_json(
        token_endpoint,
        ca_pem=ca_pem,
        opener=opener,
        data=urllib.parse.urlencode(form).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        allow_private_ip=allow_private_ip,
    )
    if token_resp.get("error"):
        desc = token_resp.get("error_description") or token_resp["error"]
        raise OidcError(f"OIDC token exchange error: {desc}")
    id_token = token_resp.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        raise OidcError("OIDC token response missing id_token")

    jwks = (
        jwks_override
        if jwks_override is not None
        else _fetch_json(jwks_uri, ca_pem=ca_pem, opener=opener, allow_private_ip=allow_private_ip)
    )
    _, claims = _verify_jwt_signature(id_token, jwks)

    # Validate standard OIDC ID token claims
    iss = str(claims.get("iss") or "").strip().rstrip("/")
    if not iss or (expected_issuer and iss != expected_issuer):
        raise OidcError(f"OIDC issuer mismatch: {iss!r} != {expected_issuer!r}")

    aud = claims.get("aud")
    if isinstance(aud, str):
        aud_ok = aud == client_id
    elif isinstance(aud, list):
        aud_ok = client_id in aud and (len(aud) == 1 or claims.get("azp") == client_id)
    else:
        aud_ok = False
    if not aud_ok:
        raise OidcError("OIDC audience mismatch")

    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise OidcError("ID token missing numeric exp claim")
    if now - CLOCK_SKEW_S >= float(exp):
        raise OidcError("ID token is expired")

    iat = claims.get("iat")
    if not isinstance(iat, (int, float)) or isinstance(iat, bool):
        raise OidcError("ID token missing numeric iat claim")
    if float(iat) > now + CLOCK_SKEW_S:
        raise OidcError("ID token iat is in the future")

    tok_nonce = str(claims.get("nonce") or "")
    if not hmac.compare_digest(tok_nonce, flow["nonce"]):
        raise OidcError("ID token nonce mismatch")
    sid = claims.get("sid")
    sid = sid.strip() if isinstance(sid, str) else ""

    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise OidcError("ID token missing sub claim")

    groups_claim = str(cfg.get("groups_claim") or "groups").strip() or "groups"
    raw_groups = claims.get(groups_claim)
    if isinstance(raw_groups, str):
        groups = [raw_groups] if raw_groups.strip() else []
    elif isinstance(raw_groups, (list, tuple)):
        groups = [str(g) for g in raw_groups if g is not None and str(g).strip()]
    else:
        groups = []

    email = str(claims.get("email") or "").strip()
    verified_email = email if claims.get("email_verified") is True else ""
    username = str(claims.get("preferred_username") or verified_email or sub).strip()
    display_name = str(claims.get("name") or "").strip()
    role = _map_role(groups, cfg)

    from .users import federated_external_id

    return {
        "external_id": federated_external_id(iss, sub),
        "username": username,
        "display_name": display_name,
        "email": email,
        "role": role,
        "groups": groups,
        "sid": sid[:256],
    }


def _parse_jti_xml(raw: bytes) -> dict[str, float]:
    if not raw.strip():
        return {}
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise OidcError(f"Malformed OIDC logout replay XML: {exc}") from exc
    seen: dict[str, float] = {}
    for el in root.findall("jti"):
        key = el.attrib.get("key", "")
        if key:
            try:
                seen[key] = float(el.attrib.get("until", "0"))
            except ValueError:
                raise OidcError("Malformed OIDC logout replay XML: bad expiry") from None
    return seen


def _render_jti_xml(seen: dict[str, float]) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<oidc-logout-jti version="1">']
    for key, until in sorted(seen.items()):
        lines.append(f"  <jti key={quoteattr(key)} until={quoteattr(repr(float(until)))}/>")
    lines.append("</oidc-logout-jti>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _logout_jti_key(iss: str, jti: str) -> str:
    return hashlib.sha256(f"{iss}|{jti}".encode("utf-8")).hexdigest()


def _live_logout_jti(now: float) -> dict[str, float]:
    path = _logout_jti_path()
    with _locked_file(path, readonly=True):
        return {k: v for k, v in _parse_jti_xml(_read_nofollow(path)).items() if now < v}


def remember_logout_jti(claims: dict, now: float | None = None) -> None:
    """Record a verified logout token's id once its sessions are revoked (a failed revoke leaves it unrecorded, so the
    provider's retry is not a replay). A second use or a store full of live ids raises OidcError; so does an
    unreadable store."""
    now = time.time() if now is None else now
    key = _logout_jti_key(claims["iss"], claims["jti"])
    path = _logout_jti_path()
    with _locked_file(path):
        seen = {k: v for k, v in _parse_jti_xml(_read_nofollow(path)).items() if now < v}
        if key in seen:
            raise OidcError("logout token replayed")
        if len(seen) >= MAX_LOGOUT_JTI:
            raise OidcError("too many recent logout tokens; replay store is full")
        seen[key] = float(claims["until"])
        _write_atomic(path, _render_jti_xml(seen), 0o600)


# The provider's discovery document and keys, kept so an anonymous POST costs no outbound call: keys are fetched again
# after JWKS_CACHE_S, or at most once per JWKS_REFETCH_MIN_S when a token names a key id the cache lacks.
DISCOVERY_CACHE_S = 3600
JWKS_CACHE_S = 300
JWKS_REFETCH_MIN_S = 60
_LOGOUT_KEY_LOCK = threading.Lock()
_LOGOUT_KEY_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}


def _cached_fetch(kind: str, url: str, max_age: float, fetch, now: float, *, refresh: bool = False) -> dict:
    with _LOGOUT_KEY_LOCK:
        hit = _LOGOUT_KEY_CACHE.get((kind, url))
        if hit is not None and now - hit[0] < max_age and not (refresh and now - hit[0] >= JWKS_REFETCH_MIN_S):
            return hit[1]
    doc = fetch()
    with _LOGOUT_KEY_LOCK:
        _LOGOUT_KEY_CACHE[(kind, url)] = (now, doc)
    return doc


def _check_logout_claims(claims: dict, client_id: str, expected_issuer: str, now: float) -> dict:
    iss = str(claims.get("iss") or "").strip().rstrip("/")
    if expected_issuer and iss != expected_issuer:
        raise OidcError(f"OIDC logout issuer mismatch: {iss!r} != {expected_issuer!r}")
    aud = claims.get("aud")
    if not ((isinstance(aud, str) and aud == client_id) or (isinstance(aud, list) and client_id in aud)):
        raise OidcError("OIDC logout audience mismatch")
    iat = claims.get("iat")
    if not isinstance(iat, (int, float)) or isinstance(iat, bool):
        raise OidcError("logout token missing numeric iat claim")
    if float(iat) > now + CLOCK_SKEW_S:
        raise OidcError("logout token iat is in the future")
    if float(iat) < now - LOGOUT_TOKEN_MAX_AGE_S - CLOCK_SKEW_S:
        raise OidcError("logout token is too old")
    exp = claims.get("exp")
    if exp is not None:
        if not isinstance(exp, (int, float)) or isinstance(exp, bool):
            raise OidcError("logout token exp is not a number")
        if now - CLOCK_SKEW_S >= float(exp):
            raise OidcError("logout token is expired")
    events = claims.get("events")
    if not isinstance(events, dict) or not isinstance(events.get(BACKCHANNEL_LOGOUT_EVENT), dict):
        raise OidcError("logout token carries no back-channel logout event")
    if "nonce" in claims:
        raise OidcError("logout token must not carry a nonce")
    sub = claims.get("sub")
    sid = claims.get("sid")
    sub = sub.strip() if isinstance(sub, str) else ""
    sid = sid.strip() if isinstance(sid, str) else ""
    if not sub and not sid:
        raise OidcError("logout token names neither sid nor sub")
    jti = claims.get("jti")
    if not isinstance(jti, str) or not jti.strip():
        raise OidcError("logout token missing jti claim")
    return {"iss": iss, "sub": sub, "sid": sid[:256], "jti": jti.strip(),
            "until": float(iat) + LOGOUT_TOKEN_MAX_AGE_S + 2 * CLOCK_SKEW_S}


def verify_logout_token(
    logout_token: str,
    cfg: dict,
    ca_pem: str = "",
    *,
    opener=None,
    jwks_override: dict | None = None,
    now: float | None = None,
) -> dict:
    """Validate an OpenID Connect Back-Channel Logout 1.0 logout token; return `{"iss", "sub", "sid", "jti", "until"}`.

    Everything that needs no network is checked first, on the token as sent: its shape, `typ`, the algorithm (in
    SUPPORTED_ALGS), `iss` (the configured issuer), `aud` (our client_id), `iat` (at most LOGOUT_TOKEN_MAX_AGE_S old,
    not in the future), `exp` (when present), `events` (the back-channel logout event), `sid` or `sub`, no `nonce`,
    a `jti` not seen before and room in the replay store. Only then are the provider's keys looked up (cached) and
    the signature checked. The jti is recorded by `remember_logout_jti` after the revoke. Any failure raises OidcError.
    """
    if not isinstance(logout_token, str) or not logout_token.strip():
        raise OidcError("logout_token is required")
    token = logout_token.strip()
    client_id = str(cfg.get("client_id") or "").strip()
    if not client_id:
        raise OidcError("OIDC client_id is not configured")
    now = time.time() if now is None else now
    parts = token.split(".")
    if len(parts) != 3:
        raise OidcError("Malformed logout token")
    try:
        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        unverified = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except OidcError:
        raise
    except Exception as exc:
        raise OidcError(f"Malformed logout token: {exc}") from exc
    if not isinstance(header, dict) or not isinstance(unverified, dict):
        raise OidcError("Malformed logout token")
    typ = str(header.get("typ") or "").strip().lower()
    if typ and typ not in ("logout+jwt", "application/logout+jwt", "jwt"):
        raise OidcError(f"Unexpected logout token type: {typ!r}")
    if header.get("alg") not in SUPPORTED_ALGS:
        raise OidcError(f"Unsupported logout token signing algorithm: {header.get('alg')!r}")
    configured_issuer = str(cfg.get("issuer_url") or "").strip().rstrip("/")
    first = _check_logout_claims(unverified, client_id, configured_issuer, now)
    live = _live_logout_jti(now)
    if _logout_jti_key(first["iss"], first["jti"]) in live:
        raise OidcError("logout token replayed")
    if len(live) >= MAX_LOGOUT_JTI:
        raise OidcError("too many recent logout tokens; replay store is full")

    allow_private_ip = bool(cfg.get("allow_private_ip", False))
    expected_issuer = configured_issuer
    jwks_uri = str(cfg.get("jwks_uri") or "").strip()
    if jwks_override is None and not jwks_uri:
        issuer_url = str(cfg.get("issuer_url") or "")
        disc = _cached_fetch("disc", issuer_url, DISCOVERY_CACHE_S, lambda: discover(
            issuer_url, ca_pem=ca_pem, opener=opener, allow_private_ip=allow_private_ip), now)
        jwks_uri = str(disc["jwks_uri"])
        if not expected_issuer and disc.get("issuer"):
            expected_issuer = str(disc["issuer"]).strip().rstrip("/")
    if not expected_issuer:
        raise OidcError("OIDC issuer is not configured")

    def _keys(refresh: bool = False) -> dict:
        if jwks_override is not None:
            return jwks_override
        return _cached_fetch("jwks", jwks_uri, JWKS_CACHE_S, lambda: _fetch_json(
            jwks_uri, ca_pem=ca_pem, opener=opener, allow_private_ip=allow_private_ip), now, refresh=refresh)

    try:
        _, claims = _verify_jwt_signature(token, _keys())
    except OidcError as exc:
        if "No matching JWK" not in str(exc) or jwks_override is not None:
            raise
        _, claims = _verify_jwt_signature(token, _keys(refresh=True))      # the provider may have rolled its key
    return _check_logout_claims(claims, client_id, expected_issuer, now)
