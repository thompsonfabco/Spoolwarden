"""OpenID Connect (OIDC) Authorization Code + PKCE discovery, auth URL, PyJWT verification, and back-channel logout."""
from __future__ import annotations

import base64
import contextlib
import contextvars
import datetime as dt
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
from dataclasses import dataclass
from typing import Any, Iterator

from . import egress, pending_cap

STATE_TTL_S = 600
CLOCK_SKEW_S = 120
MAX_STATE_ENTRIES = 1000
MAX_PENDING_PER_CLIENT = pending_cap.MAX_PENDING_PER_CLIENT
SUPPORTED_ALGS = frozenset({"RS256", "ES256", "PS256"})
MIN_RSA_KEY_BITS = 2048

# OpenID Connect Back-Channel Logout 1.0: required event URI and maximum iat age.
BACKCHANNEL_LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
LOGOUT_TOKEN_MAX_AGE_S = 600
MAX_LOGOUT_JTI = 1000
_LOGOUT_ALLOWED_TYP = frozenset({"logout+jwt", "application/logout+jwt", "jwt"})

# RFC 8176 registered Authentication Method Reference Values.
RFC8176_AMR_VALUES: frozenset[str] = frozenset(
    {
        "face",
        "fpt",
        "geo",
        "hwk",
        "iris",
        "kba",
        "mca",
        "mfa",
        "otp",
        "pin",
        "pop",
        "pwd",
        "rba",
        "retina",
        "sc",
        "sms",
        "swk",
        "tel",
        "user",
        "vbm",
        "wia",
    }
)

_BLOCKED_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fe80::/10"),
)
_CGNAT_V4 = ipaddress.ip_network("100.64.0.0/10")


class OidcError(Exception):
    """Raised when OIDC discovery, token exchange, or JWT validation fails."""


class PendingLimit(OidcError):
    """Every pending sign-in slot is held by other clients' live flows: refuse, never evict theirs."""


# A sign-in that reports no sign-in time counts as this old, so it never meets a freshness requirement.
NO_AUTH_TIME_AGE_S = 24 * 3600


@dataclass(frozen=True)
class Reauth:
    """A provider sign-in started to reauthenticate a session short of a floor or of freshness. `required_aal` 2
    asks the provider for a multi-factor sign-in (`mfa_contexts`, policy `sso.mfa_contexts`), 1 for a fresh one;
    `requested_at` (epoch seconds) is when the sign-in began: the answer must have signed in at or after it."""

    required_aal: int
    requested_at: float
    mfa_contexts: tuple[str, ...] = ()


_REAUTH: contextvars.ContextVar[Reauth | None] = contextvars.ContextVar("fk_sso_reauth", default=None)


@contextlib.contextmanager
def reauth_scope(reauth: Reauth | None) -> Iterator[None]:
    """Run a provider's request or answer handling for `reauth` (None: an ordinary sign-in). The sign-in engine
    sets it; `build_auth_url`, `exchange_and_verify` and the SAML request and response read it."""
    token = _REAUTH.set(reauth)
    try:
        yield
    finally:
        _REAUTH.reset(token)


def current_reauth() -> Reauth | None:
    """The reauthentication the current provider step serves, or None."""
    return _REAUTH.get()


def no_auth_time() -> dt.datetime:
    """The sign-in time recorded for an answer that names none."""
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=NO_AUTH_TIME_AGE_S)


def reauth_time_ok(auth_time: dt.datetime | None, reauth: Reauth) -> bool:
    """Whether a provider's reported sign-in time answers `reauth`: present, and at or after the request (within the
    clock skew allowed every other time check here)."""
    if auth_time is None:
        return False
    return auth_time.timestamp() >= float(reauth.requested_at) - CLOCK_SKEW_S


def filter_rfc8176_amr(raw_amr: Any, *, max_items: int = 7) -> tuple[str, ...]:
    """Filter an IdP `amr` claim down to unique RFC 8176 values, preserving order and capping at `max_items`."""
    if isinstance(raw_amr, str):
        items = [raw_amr]
    elif isinstance(raw_amr, (list, tuple)):
        items = list(raw_amr)
    else:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for val in items:
        if not isinstance(val, str):
            continue
        norm = val.strip().lower()
        if norm in RFC8176_AMR_VALUES and norm not in seen:
            seen.add(norm)
            out.append(norm)
            if len(out) >= max_items:
                break
    return tuple(out)


def get_oidc_secrets() -> tuple[str, str]:
    """Read and decrypt `(oidc_client_secret, ca_bundle)` via `store.write.task('directory')`."""
    from . import secrets_store
    from .store import get as get_store
    from .store.repos import secrets as secrets_repo

    st = get_store("service")
    if st.write is None:
        return "", ""
    with st.write.task("directory") as tx:
        sec_enc = secrets_repo.get_config_secret(tx, "oidc_client_secret")
        ca_enc = secrets_repo.get_config_secret(tx, "ca_bundle")
    client_secret = secrets_store.decrypt_secret("oidc_client_secret", sec_enc) if sec_enc else ""
    ca_pem = secrets_store.decrypt_secret("ca_bundle", ca_enc) if ca_enc else ""
    return client_secret, ca_pem


def _import_pyjwt():
    """Lazy import of PyJWT so base installs without Enterprise never import optional OIDC dependencies."""
    try:
        import jwt
        from jwt import PyJWK

        return jwt, PyJWK
    except ImportError as exc:
        raise OidcError("PyJWT package is not installed") from exc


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
        infos = egress.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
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


pending_victim = pending_cap.pending_victim


def _state_hash(state: str) -> bytes:
    return hashlib.sha256(state.encode("utf-8")).digest()


def _store_flow(
    state: str,
    nonce: str,
    code_verifier: str,
    redirect_uri: str,
    now: float | None = None,
    client: str = "",
    *,
    pending_ref: bytes | None = None,
    ttl_s: int = STATE_TTL_S,
) -> None:
    _ = now
    from .store import get as get_store
    from .store.errors import ConstraintViolation
    from .store.repos import federation as federation_repo

    st = get_store("service")
    if st.write is None:
        raise OidcError("OIDC flow store is not writable")
    network = pending_cap.network_of(client)
    try:
        with st.write.task("signin") as tx:
            federation_repo.oidc_flow_put(
                tx,
                state_hash=_state_hash(state),
                nonce=nonce,
                code_verifier=code_verifier,
                redirect_uri=redirect_uri,
                client=client or "",
                network=network,
                pending_ref=pending_ref,
                ttl_s=int(ttl_s),
            )
    except ConstraintViolation as exc:
        raise PendingLimit("too many OIDC sign-ins are in progress; try again in a few minutes") from exc


def _pop_flow(state: str, now: float | None = None) -> dict | None:
    if not state:
        return None
    from .store import get as get_store
    from .store.repos import federation as federation_repo

    st = get_store("service")
    if st.write is None:
        return None
    with st.write.task("signin") as tx:
        row = federation_repo.oidc_flow_take(tx, _state_hash(state))
    if row is None:
        return None
    check_now = (
        dt.datetime.fromtimestamp(now, tz=dt.timezone.utc)
        if now is not None
        else dt.datetime.now(dt.timezone.utc)
    )
    if row.expires_at <= check_now:
        return None
    return {
        "nonce": row.nonce,
        "code_verifier": row.code_verifier,
        "redirect_uri": row.redirect_uri,
        "client": row.client,
        "network": row.network,
        "pending_ref": row.pending_ref,
        "created_at": row.created_at,
        "expires_at": row.expires_at,
    }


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
    pending_ref: bytes | None = None,
) -> tuple[str, dict]:
    """Generate OIDC Authorization Code + PKCE URL and persist single-use flow in PostgreSQL. A reauthentication
    (`reauth_scope`) sends `prompt=login` and `max_age=0`, and `acr_values` from `sso.mfa_contexts` when aal 2 is
    needed."""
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

    _store_flow(state, nonce, code_verifier, redirect, client=client, pending_ref=pending_ref)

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
    reauth = current_reauth()
    if reauth is not None:
        params["prompt"] = "login"
        params["max_age"] = "0"
        if reauth.required_aal >= 2 and reauth.mfa_contexts:
            params["acr_values"] = " ".join(reauth.mfa_contexts)
    split = urllib.parse.urlsplit(auth_endpoint)
    existing_q = urllib.parse.parse_qsl(split.query, keep_blank_values=True)
    if reauth is not None:
        # the endpoint's own prompt (select_account, say) would leave the provider free to reuse its session
        existing_q = [(k, v) for k, v in existing_q if k not in params]
    merged_q = urllib.parse.urlencode(existing_q + list(params.items()))
    auth_url = urllib.parse.urlunsplit((split.scheme, split.netloc, split.path, merged_q, split.fragment))
    return auth_url, {"state": state, "nonce": nonce}


def _select_jwk(jwks: dict, header: dict) -> dict:
    """Select a matching JWK, enforcing key type, `kid`, `use`, `key_ops`, and JWK `alg` cross-check."""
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
        if k.get("kty") != expected_kty:
            continue
        if k.get("use") and k.get("use") != "sig":
            continue
        key_ops = k.get("key_ops")
        if isinstance(key_ops, list) and "verify" not in key_ops:
            continue
        jwk_alg = k.get("alg")
        if jwk_alg is not None and jwk_alg != alg:
            continue
        return k
    raise OidcError("No matching JWK found for token")


def _load_verified_jwk_key(PyJWK, jwk_dict: dict, alg: str):
    """Construct a `cryptography` public key via PyJWT and enforce minimum key strength / curve rules."""
    from cryptography.hazmat.primitives.asymmetric import ec, rsa

    try:
        pub_key = PyJWK.from_dict(jwk_dict).key
    except Exception as exc:
        raise OidcError(f"Invalid JWK material: {exc}") from exc

    if alg in ("RS256", "PS256"):
        if not isinstance(pub_key, rsa.RSAPublicKey):
            raise OidcError(f"Expected RSA public key for {alg}")
        if pub_key.key_size < MIN_RSA_KEY_BITS:
            raise OidcError(
                f"RSA JWK key size ({pub_key.key_size} bits) is below minimum {MIN_RSA_KEY_BITS} bits"
            )
    elif alg == "ES256":
        if not isinstance(pub_key, ec.EllipticCurvePublicKey):
            raise OidcError("Expected EC public key for ES256")
        if not isinstance(pub_key.curve, ec.SECP256R1):
            raise OidcError(f"Unsupported EC curve for ES256: {pub_key.curve.name!r}")
    return pub_key


def _check_header(jwt_mod, token: str, *, allowed_typ: frozenset[str] | None = None) -> dict:
    """Validate unverified JWT header (`crit` refusal, optional `typ`, strict `SUPPORTED_ALGS` allow-list)."""
    if not isinstance(token, str) or len(token.split(".")) != 3:
        raise OidcError("Malformed JWT token")
    try:
        header = jwt_mod.get_unverified_header(token)
    except Exception as exc:
        raise OidcError(f"Malformed JWT header: {exc}") from exc
    if not isinstance(header, dict):
        raise OidcError("JWT header must be a JSON object")
    if "crit" in header:
        raise OidcError("Unsupported critical JWT header extension (crit)")
    if allowed_typ is not None:
        typ = str(header.get("typ") or "").strip().lower()
        if typ and typ not in allowed_typ:
            raise OidcError(f"Unexpected JWT type: {typ!r}")
    alg = header.get("alg")
    if alg not in SUPPORTED_ALGS:
        raise OidcError(f"Unsupported JWT signing algorithm: {alg!r}")
    return header


def _verify_jwt(
    token: str,
    jwks: dict,
    *,
    audience: str,
    expected_issuer: str,
    require_claims: list[str],
    verify_exp: bool = True,
    allowed_typ: frozenset[str] | None = None,
    now: float | None = None,
) -> tuple[dict, dict]:
    """Verify JWT signature and standard registered claims via PyJWT (`RS256`, `PS256`, `ES256`)."""
    jwt_mod, PyJWK = _import_pyjwt()
    header = _check_header(jwt_mod, token, allowed_typ=allowed_typ)
    alg = str(header["alg"])
    jwk_dict = _select_jwk(jwks, header)
    pub_key = _load_verified_jwk_key(PyJWK, jwk_dict, alg)

    try:
        unverified = jwt_mod.decode(
            token,
            options={"verify_signature": False, "verify_exp": False, "verify_nbf": False, "verify_aud": False},
        )
    except Exception as exc:
        raise OidcError(f"Malformed JWT payload: {exc}") from exc
    if not isinstance(unverified, dict):
        raise OidcError("JWT payload must be a JSON object")

    raw_iss = str(unverified.get("iss") or "").strip()
    norm_iss = raw_iss.rstrip("/")
    if expected_issuer and norm_iss != expected_issuer:
        raise OidcError(f"OIDC issuer mismatch: {norm_iss!r} != {expected_issuer!r}")
    decode_issuer = raw_iss if expected_issuer else None

    use_native_time = now is None or abs(now - time.time()) <= 1.0
    options: dict[str, Any] = {
        "verify_signature": True,
        "verify_exp": bool(verify_exp and use_native_time),
        "verify_nbf": bool(use_native_time),
        "verify_iat": True,
        "verify_aud": True,
        "verify_iss": bool(decode_issuer),
        "require": list(require_claims),
    }
    decode_kwargs: dict[str, Any] = {
        "algorithms": [alg],
        "audience": audience,
        "leeway": CLOCK_SKEW_S,
        "options": options,
    }
    if decode_issuer:
        decode_kwargs["issuer"] = decode_issuer

    try:
        claims = jwt_mod.decode(token, pub_key, **decode_kwargs)
    except jwt_mod.ExpiredSignatureError as exc:
        raise OidcError("JWT token is expired") from exc
    except jwt_mod.ImmatureSignatureError as exc:
        raise OidcError("JWT token is not yet valid (nbf)") from exc
    except jwt_mod.InvalidAudienceError as exc:
        raise OidcError("OIDC audience mismatch") from exc
    except jwt_mod.InvalidIssuerError as exc:
        raise OidcError("OIDC issuer mismatch") from exc
    except jwt_mod.InvalidSignatureError as exc:
        raise OidcError("JWT token signature verification failed") from exc
    except jwt_mod.InvalidIssuedAtError as exc:
        raise OidcError("JWT token has invalid iat claim") from exc
    except jwt_mod.MissingRequiredClaimError as exc:
        raise OidcError(f"JWT token missing required claim: {exc}") from exc
    except jwt_mod.InvalidTokenError as exc:
        raise OidcError(f"Invalid JWT token: {exc}") from exc

    check_now = time.time() if now is None else float(now)
    for num_claim in ("exp", "iat", "nbf"):
        val = claims.get(num_claim)
        if val is not None and (not isinstance(val, (int, float)) or isinstance(val, bool)):
            raise OidcError(f"JWT token {num_claim} claim must be numeric")
    if "iat" in claims and float(claims["iat"]) > check_now + CLOCK_SKEW_S:
        raise OidcError("JWT token iat is in the future")
    if not use_native_time:
        if verify_exp and "exp" in claims and check_now - CLOCK_SKEW_S >= float(claims["exp"]):
            raise OidcError("JWT token is expired")
        if "nbf" in claims and check_now + CLOCK_SKEW_S < float(claims["nbf"]):
            raise OidcError("JWT token is not yet valid (nbf)")

    return header, claims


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
    pending_ref: bytes | None = None,
) -> dict:
    """Exchange authorization code for tokens, verify ID token via PyJWT, and return normalized claims.

    `pending_ref`: the SHA-256 of the pending sign-in the caller continues. A flow started for a pending sign-in
    completes only that one, so a leaked code and state are worth nothing without the starter's pending reference."""
    if not code or not state:
        raise OidcError("Missing OIDC authorization code or state")

    client_id = str(cfg.get("client_id") or "").strip()
    if not client_id:
        raise OidcError("OIDC client_id is not configured")

    now = time.time()
    flow = _pop_flow(state, now)
    if flow is None:
        raise OidcError("Invalid or expired OIDC state")
    flow_ref = flow.get("pending_ref")
    if flow_ref is not None or pending_ref is not None:
        if flow_ref is None or pending_ref is None or not hmac.compare_digest(bytes(flow_ref), bytes(pending_ref)):
            raise OidcError("OIDC state does not belong to this sign-in")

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
    _, claims = _verify_jwt(
        id_token,
        jwks,
        audience=client_id,
        expected_issuer=expected_issuer,
        require_claims=["exp", "iat", "iss", "sub", "aud"],
        verify_exp=True,
    )

    iss = str(claims.get("iss") or "").strip().rstrip("/")
    if not iss or (expected_issuer and iss != expected_issuer):
        raise OidcError(f"OIDC issuer mismatch: {iss!r} != {expected_issuer!r}")

    # OIDC Core 3.1.3.7 rules 4-5: multi-audience ID tokens require azp, and azp (whenever present) must match client_id.
    aud = claims.get("aud")
    if isinstance(aud, list) and len(aud) > 1 and "azp" not in claims:
        raise OidcError("OIDC audience mismatch (missing azp)")
    if "azp" in claims and claims.get("azp") != client_id:
        raise OidcError("OIDC audience mismatch (missing or mismatched azp)")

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

    idp_amr = filter_rfc8176_amr(claims.get("amr"))
    idp_acr = str(claims.get("acr") or "").strip()[:256]
    raw_auth_time = claims.get("auth_time")
    auth_time: dt.datetime | None = None
    if isinstance(raw_auth_time, (int, float)) and not isinstance(raw_auth_time, bool):
        auth_time = dt.datetime.fromtimestamp(float(raw_auth_time), tz=dt.timezone.utc)
    # never the token's iat: an answer to a request that sent max_age must name a sign-in at or after the request;
    # one with no auth_time otherwise counts as signed in a day ago, so it never meets a freshness requirement
    reauth = current_reauth()
    if reauth is not None and not reauth_time_ok(auth_time, reauth):
        raise OidcError("ID token auth_time missing or before the reauthentication request")
    if auth_time is None:
        auth_time = no_auth_time()

    return {
        "issuer": iss,
        "subject": sub,
        "username": username,
        "display_name": display_name,
        "email": email,
        "groups": groups,
        "sid": sid[:256],
        "idp_amr": idp_amr,
        "idp_acr": idp_acr,
        "auth_time": auth_time,
    }


def _logout_jti_hash(iss: str, jti: str) -> bytes:
    return hashlib.sha256(f"{iss}|{jti}".encode("utf-8")).digest()


def _until_datetime(raw_until: Any) -> dt.datetime:
    if isinstance(raw_until, dt.datetime):
        if raw_until.tzinfo is None:
            return raw_until.replace(tzinfo=dt.timezone.utc)
        return raw_until.astimezone(dt.timezone.utc)
    return dt.datetime.fromtimestamp(float(raw_until), tz=dt.timezone.utc)


def remember_logout_jti(claims: dict, now: float | None = None) -> None:
    """Record a verified logout token's JTI in PostgreSQL (`api.oidc_jti_claim`).

    Raises `OidcError` if the JTI was already seen (replay).
    """
    _ = now
    from .store import get as get_store
    from .store.repos import federation as federation_repo

    jti_hash = _logout_jti_hash(claims["iss"], claims["jti"])
    until_dt = _until_datetime(claims["until"])
    st = get_store("service")
    if st.write is None:
        raise OidcError("OIDC logout replay store is not writable")
    with st.write.task("signin") as tx:
        claimed = federation_repo.oidc_jti_claim(tx, jti_hash, until_dt)
    if not claimed:
        raise OidcError("logout token replayed")


# The provider's discovery document and keys, kept in memory so an anonymous POST costs no outbound call:
# keys are fetched again after JWKS_CACHE_S, or at most once per JWKS_REFETCH_MIN_S on an unknown kid.
DISCOVERY_CACHE_S = 3600
JWKS_CACHE_S = 300
JWKS_REFETCH_MIN_S = 60
_LOGOUT_KEY_LOCK = threading.Lock()
_LOGOUT_KEY_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}


def clear_logout_key_cache() -> None:
    """Clear the in-memory OIDC discovery/JWKS cache (for tests or config changes)."""
    with _LOGOUT_KEY_LOCK:
        _LOGOUT_KEY_CACHE.clear()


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
    if not iss or (expected_issuer and iss != expected_issuer):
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
    nbf = claims.get("nbf")
    if nbf is not None:
        if not isinstance(nbf, (int, float)) or isinstance(nbf, bool):
            raise OidcError("logout token nbf is not a number")
        if now + CLOCK_SKEW_S < float(nbf):
            raise OidcError("logout token is not yet valid (nbf)")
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
    until_ts = float(iat) + LOGOUT_TOKEN_MAX_AGE_S + 2 * CLOCK_SKEW_S
    return {
        "iss": iss,
        "sub": sub,
        "sid": sid[:256],
        "jti": jti.strip(),
        "until": dt.datetime.fromtimestamp(until_ts, tz=dt.timezone.utc),
    }


def verify_logout_token(
    logout_token: str,
    cfg: dict,
    ca_pem: str = "",
    *,
    opener=None,
    jwks_override: dict | None = None,
    now: float | None = None,
) -> dict:
    """Validate an OpenID Connect Back-Channel Logout 1.0 logout token using PyJWT.

    Everything that needs no network is checked first (shape, `typ`, `alg`, `crit`, `iss`, `aud`, `iat`, `exp`,
    `nbf`, `events`, `sid`/`sub`, no `nonce`, `jti`) so bad tokens trigger zero outbound calls. Only then are the
    provider's keys fetched (cached via `egress.py`) and verified with PyJWT.
    """
    if not isinstance(logout_token, str) or not logout_token.strip():
        raise OidcError("logout_token is required")
    token = logout_token.strip()
    client_id = str(cfg.get("client_id") or "").strip()
    if not client_id:
        raise OidcError("OIDC client_id is not configured")
    check_now = time.time() if now is None else float(now)

    jwt_mod, _ = _import_pyjwt()
    _check_header(jwt_mod, token, allowed_typ=_LOGOUT_ALLOWED_TYP)
    try:
        unverified = jwt_mod.decode(
            token,
            options={"verify_signature": False, "verify_exp": False, "verify_nbf": False, "verify_aud": False},
        )
    except Exception as exc:
        raise OidcError(f"Malformed logout token: {exc}") from exc
    if not isinstance(unverified, dict):
        raise OidcError("Malformed logout token")

    configured_issuer = str(cfg.get("issuer_url") or "").strip().rstrip("/")
    _check_logout_claims(unverified, client_id, configured_issuer, check_now)

    allow_private_ip = bool(cfg.get("allow_private_ip", False))
    expected_issuer = configured_issuer
    jwks_uri = str(cfg.get("jwks_uri") or "").strip()
    if jwks_override is None and not jwks_uri:
        issuer_url = str(cfg.get("issuer_url") or "")
        disc = _cached_fetch(
            "disc",
            issuer_url,
            DISCOVERY_CACHE_S,
            lambda: discover(issuer_url, ca_pem=ca_pem, opener=opener, allow_private_ip=allow_private_ip),
            check_now,
        )
        jwks_uri = str(disc["jwks_uri"])
        if not expected_issuer and disc.get("issuer"):
            expected_issuer = str(disc["issuer"]).strip().rstrip("/")
    if not expected_issuer:
        raise OidcError("OIDC issuer is not configured")

    def _keys(refresh: bool = False) -> dict:
        if jwks_override is not None:
            return jwks_override
        return _cached_fetch(
            "jwks",
            jwks_uri,
            JWKS_CACHE_S,
            lambda: _fetch_json(jwks_uri, ca_pem=ca_pem, opener=opener, allow_private_ip=allow_private_ip),
            check_now,
            refresh=refresh,
        )

    def _decode_with(jwks_doc: dict) -> dict:
        _, verified = _verify_jwt(
            token,
            jwks_doc,
            audience=client_id,
            expected_issuer=expected_issuer,
            require_claims=["iat", "iss", "aud", "jti", "events"],
            verify_exp="exp" in unverified,
            allowed_typ=_LOGOUT_ALLOWED_TYP,
            now=now,
        )
        return verified

    try:
        claims = _decode_with(_keys())
    except OidcError as exc:
        if "No matching JWK" not in str(exc) or jwks_override is not None:
            raise
        claims = _decode_with(_keys(refresh=True))      # the provider may have rolled its key
    return _check_logout_claims(claims, client_id, expected_issuer, check_now)


def process_backchannel_logout(
    logout_token: str,
    cfg: dict,
    ca_pem: str = "",
    *,
    opener=None,
    jwks_override: dict | None = None,
    now: float | None = None,
) -> dict:
    """Verify an OIDC back-channel logout token, atomically claim its JTI, and revoke matching sessions.

    The token is verified here with the kit's own pinned key fetch (`verify_logout_token`); the JTI claim and the
    revocation then run in one `signin` transaction (`api.session_revoke_by_subject`), always bound to the configured
    issuer: `sub` alone ends every session of that OIDC account, `sid` alone the sessions with that sid, and both
    only that account's sessions with that sid."""
    from .store import get as get_store
    from .store.repos import federation as federation_repo
    from .store.repos import sessions as sessions_repo

    claims = verify_logout_token(
        logout_token,
        cfg,
        ca_pem=ca_pem,
        opener=opener,
        jwks_override=jwks_override,
        now=now,
    )
    st = get_store("service")
    if st.write is None:
        raise OidcError("OIDC logout store is not writable")

    jti_hash = _logout_jti_hash(claims["iss"], claims["jti"])
    until_dt = _until_datetime(claims["until"])
    revoked = 0

    with st.write.task("signin") as tx:
        claimed = federation_repo.oidc_jti_claim(tx, jti_hash, until_dt)
        if not claimed:
            raise OidcError("logout token replayed")
        revoked += sessions_repo.revoke_by_subject(tx, claims["iss"], claims["sub"], claims["sid"])

    return {**claims, "revoked": revoked}
