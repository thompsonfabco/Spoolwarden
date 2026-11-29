"""Tests for enterprise OIDC discovery, PKCE auth URL, JWT signature/claims, and role mapping."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import time
import urllib.error
import urllib.parse
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from filament_kit import config, pairing
from filament_kit.enterprise import oidc_auth
from filament_kit.enterprise.oidc_auth import OidcError


@pytest.fixture(autouse=True)
def enterprise_env(tmp_path, monkeypatch):
    for name in ("etc", "state", "opt"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setenv(f"FK_{name.upper()}", str(d))
    pairing.make_cert("fkhost", [], tmp_path / "etc")
    config.save({"placement": {"box_count": 2}, "modules": {"enterprise": True}})


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_int(val: int, length: int | None = None) -> str:
    if length is None:
        length = max(1, (val.bit_length() + 7) // 8)
    return _b64u(val.to_bytes(length, "big"))


def _make_rsa_keypair(kid: str = "rsa-1"):
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "kid": kid,
        "alg": "RS256",
        "n": _b64u_int(pub_nums.n),
        "e": _b64u_int(pub_nums.e),
    }
    return priv, jwk


def _make_ec_keypair(kid: str = "ec-1"):
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "use": "sig",
        "kid": kid,
        "alg": "ES256",
        "crv": "P-256",
        "x": _b64u_int(pub_nums.x, 32),
        "y": _b64u_int(pub_nums.y, 32),
    }
    return priv, jwk


def _sign_jwt(header: dict, claims: dict, priv_key) -> str:
    h_b64 = _b64u(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64u(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    alg = header["alg"]
    if alg == "RS256":
        sig = priv_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    elif alg == "ES256":
        der = priv_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    else:
        raise ValueError(f"Unsupported test alg {alg}")
    return f"{h_b64}.{p_b64}.{_b64u(sig)}"


class _FakeHttpResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _make_opener(routes: dict[str, dict | Exception], recorded: list | None = None):
    def _open(req, timeout=10.0):
        url = req.full_url
        if recorded is not None:
            recorded.append(
                {
                    "url": url,
                    "data": req.data,
                    "headers": dict(req.header_items()),
                }
            )
        if url not in routes:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"not found"))
        val = routes[url]
        if isinstance(val, Exception):
            raise val
        return _FakeHttpResponse(val)

    return SimpleNamespace(open=_open)


# ---------------------------------------------------------------------------
# 1. Discovery
# ---------------------------------------------------------------------------


def test_discover_valid_and_missing_endpoints():
    issuer = "https://idp.example.com/realms/main"
    disc_url = f"{issuer}/.well-known/openid-configuration"
    valid_doc = {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/auth",
        "token_endpoint": f"{issuer}/token",
        "jwks_uri": f"{issuer}/jwks",
    }
    opener = _make_opener({disc_url: valid_doc})
    doc = oidc_auth.discover(issuer + "/", opener=opener)
    assert doc["authorization_endpoint"] == valid_doc["authorization_endpoint"]
    assert doc["token_endpoint"] == valid_doc["token_endpoint"]
    assert doc["jwks_uri"] == valid_doc["jwks_uri"]

    for missing_key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        incomplete = dict(valid_doc)
        del incomplete[missing_key]
        bad_opener = _make_opener({disc_url: incomplete})
        with pytest.raises(OidcError, match=missing_key):
            oidc_auth.discover(issuer, opener=bad_opener)

    with pytest.raises(OidcError, match="https://"):
        oidc_auth.discover("ftp://idp.example.com", opener=opener)


# ---------------------------------------------------------------------------
# 2. Auth URL + PKCE S256 + single-use state persistence
# ---------------------------------------------------------------------------


def test_build_auth_url_pkce_s256_and_single_use_state():
    cfg = {
        "client_id": "fk-hub-client",
        "authorization_endpoint": "https://idp.example.com/auth?prompt=select_account",
        "scopes": "openid profile email groups",
    }
    redirect_uri = "https://workshop-hub:8710/auth/oidc/callback"
    url, meta = oidc_auth.build_auth_url(cfg, redirect_uri)

    parsed = urllib.parse.urlsplit(url)
    qs = urllib.parse.parse_qs(parsed.query)
    assert qs["prompt"] == ["select_account"]
    assert qs["response_type"] == ["code"]
    assert qs["client_id"] == ["fk-hub-client"]
    assert qs["redirect_uri"] == [redirect_uri]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["state"] == [meta["state"]]
    assert qs["nonce"] == [meta["nonce"]]

    # Persisted flow is single-use and its code_verifier hashes to code_challenge
    flow = oidc_auth._pop_flow(meta["state"], time.time())
    assert flow is not None
    assert flow["nonce"] == meta["nonce"]
    assert flow["redirect_uri"] == redirect_uri
    expected_challenge = _b64u(hashlib.sha256(flow["code_verifier"].encode("ascii")).digest())
    assert qs["code_challenge"] == [expected_challenge]

    # Second pop returns None (single-use)
    assert oidc_auth._pop_flow(meta["state"], time.time()) is None


# ---------------------------------------------------------------------------
# 3. Token exchange, JWT verification (RS256 & ES256), claims, replay, role map
# ---------------------------------------------------------------------------


def _base_cfg():
    return {
        "issuer_url": "https://idp.example.com",
        "client_id": "fk-client-1",
        "authorization_endpoint": "https://idp.example.com/auth",
        "token_endpoint": "https://idp.example.com/token",
        "jwks_uri": "https://idp.example.com/jwks",
        "redirect_uri": "https://workshop-hub:8710/auth/oidc/callback",
        "groups_claim": "groups",
        "default_role": "viewer",
        "group_rules": [
            {"group": "hub-admins", "role": "administrator"},
            {"group": "hub-ops", "role": "operator"},
        ],
    }


def test_exchange_and_verify_rs256_and_es256_and_group_rules():
    rsa_priv, rsa_jwk = _make_rsa_keypair("rsa-1")
    ec_priv, ec_jwk = _make_ec_keypair("ec-1")
    jwks = {"keys": [rsa_jwk, ec_jwk]}
    cfg = _base_cfg()

    # RS256 login + priority-ordered group_rules (hub-admins beats hub-ops)
    _, meta_rsa = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"])
    now = int(time.time())
    rsa_token = _sign_jwt(
        {"alg": "RS256", "typ": "JWT", "kid": "rsa-1"},
        {
            "iss": cfg["issuer_url"],
            "sub": "sub-alice",
            "aud": cfg["client_id"],
            "exp": now + 300,
            "iat": now - 5,
            "nonce": meta_rsa["nonce"],
            "preferred_username": "alice",
            "name": "Alice Admin",
            "email": "alice@example.com",
            "groups": ["hub-ops", "hub-admins"],
        },
        rsa_priv,
    )
    recorded: list = []
    opener = _make_opener({cfg["token_endpoint"]: {"id_token": rsa_token}}, recorded)
    res = oidc_auth.exchange_and_verify(
        "auth-code-1",
        meta_rsa["state"],
        cfg,
        client_secret="sec-123",
        opener=opener,
        jwks_override=jwks,
    )
    assert res == {
        "external_id": f"{cfg['issuer_url']}|sub-alice",
        "username": "alice",
        "display_name": "Alice Admin",
        "email": "alice@example.com",
        "role": "administrator",
        "groups": ["hub-ops", "hub-admins"],
        "sid": "",          # the ID token's provider session id, for back-channel logout (F-042); none sent here
    }
    sent_form = urllib.parse.parse_qs(recorded[0]["data"].decode("utf-8"))
    assert sent_form["grant_type"] == ["authorization_code"]
    assert sent_form["code"] == ["auth-code-1"]
    assert sent_form["client_secret"] == ["sec-123"]
    assert "code_verifier" in sent_form

    # Replay of same state is rejected
    with pytest.raises(OidcError, match="state"):
        oidc_auth.exchange_and_verify(
            "auth-code-1",
            meta_rsa["state"],
            cfg,
            opener=opener,
            jwks_override=jwks,
        )

    # ES256 login + fallback to second rule ("operator")
    _, meta_ec = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"])
    ec_token = _sign_jwt(
        {"alg": "ES256", "typ": "JWT", "kid": "ec-1"},
        {
            "iss": cfg["issuer_url"],
            "sub": "sub-bob",
            "aud": [cfg["client_id"]],
            "exp": now + 300,
            "iat": now - 5,
            "nonce": meta_ec["nonce"],
            "preferred_username": "bob",
            "email": "bob@example.com",
            "groups": ["hub-ops"],
        },
        ec_priv,
    )
    opener_ec = _make_opener({cfg["token_endpoint"]: {"id_token": ec_token}})
    res_ec = oidc_auth.exchange_and_verify(
        "auth-code-2",
        meta_ec["state"],
        cfg,
        opener=opener_ec,
        jwks_override=jwks,
    )
    assert res_ec["external_id"] == f"{cfg['issuer_url']}|sub-bob"
    assert res_ec["role"] == "operator"


@pytest.mark.parametrize(
    "case,override_claims,use_wrong_key,expected_msg",
    [
        ("bad_sig", {}, True, "signature"),
        ("wrong_aud", {"aud": "other-client"}, False, "audience"),
        ("wrong_iss", {"iss": "https://evil.example.com"}, False, "issuer"),
        ("wrong_nonce", {"nonce": "tampered-nonce"}, False, "nonce"),
        ("expired_exp", {"exp": 1000}, False, "expired"),
    ],
)
def test_exchange_and_verify_rejects_invalid_tokens(case, override_claims, use_wrong_key, expected_msg):
    rsa_priv, rsa_jwk = _make_rsa_keypair("rsa-1")
    other_priv, _ = _make_rsa_keypair("rsa-1")
    jwks = {"keys": [rsa_jwk]}
    cfg = _base_cfg()

    _, meta = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"])
    now = int(time.time())
    claims = {
        "iss": cfg["issuer_url"],
        "sub": "sub-user",
        "aud": cfg["client_id"],
        "exp": now + 300,
        "iat": now - 5,
        "nonce": meta["nonce"],
        "email": "u@example.com",
    }
    claims.update(override_claims)
    signing_key = other_priv if use_wrong_key else rsa_priv
    token = _sign_jwt({"alg": "RS256", "typ": "JWT", "kid": "rsa-1"}, claims, signing_key)
    opener = _make_opener({cfg["token_endpoint"]: {"id_token": token}})

    with pytest.raises(OidcError, match=expected_msg):
        oidc_auth.exchange_and_verify(
            "code-x",
            meta["state"],
            cfg,
            opener=opener,
            jwks_override=jwks,
        )
