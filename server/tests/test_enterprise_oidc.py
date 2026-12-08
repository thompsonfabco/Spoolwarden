"""Tests for enterprise OIDC discovery, PKCE auth URL, PyJWT verification, PG flow persistence, and DB role mapping."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import time
import urllib.error
import urllib.parse
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from spoolwarden.enterprise import oidc_auth, policy
from spoolwarden.enterprise.oidc_auth import OidcError
from spoolwarden.enterprise.store.repos import roles as roles_repo
from spoolwarden.enterprise.store.repos import users as users_repo


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_int(val: int, length: int | None = None) -> str:
    if length is None:
        length = max(1, (val.bit_length() + 7) // 8)
    return _b64u(val.to_bytes(length, "big"))


def _make_rsa_keypair(kid: str = "rsa-1", *, alg: str = "RS256", key_size: int = 2048):
    priv = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
    pub_nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "kid": kid,
        "alg": alg,
        "n": _b64u_int(pub_nums.n),
        "e": _b64u_int(pub_nums.e),
    }
    return priv, jwk


def _make_ec_keypair(kid: str = "ec-1", *, alg: str = "ES256"):
    priv = ec.generate_private_key(ec.SECP256R1())
    pub_nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "use": "sig",
        "kid": kid,
        "alg": alg,
        "crv": "P-256",
        "x": _b64u_int(pub_nums.x, 32),
        "y": _b64u_int(pub_nums.y, 32),
    }
    return priv, jwk


def _sign_jwt(header: dict, claims: dict, priv_key) -> str:
    alg = header["alg"]
    extra_headers = {k: v for k, v in header.items() if k != "alg"}
    return jwt.encode(claims, priv_key, algorithm=alg, headers=extra_headers)


class _FakeHttpResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self, size: int = -1) -> bytes:
        return self._raw if size < 0 else self._raw[:size]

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
            {"group": "hub-managers", "role": "manager"},
            {"group": "hub-ops", "role": "operator"},
        ],
    }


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
# 2. Auth URL + PKCE S256 + single-use PG state persistence
# ---------------------------------------------------------------------------


def test_build_auth_url_pkce_s256_and_single_use_pg_flow(pg_store):
    cfg = {
        "client_id": "fk-hub-client",
        "authorization_endpoint": "https://idp.example.com/auth?prompt=select_account",
        "scopes": "openid profile email groups",
    }
    redirect_uri = "https://workshop-hub:8710/auth/oidc/callback"
    url, meta = oidc_auth.build_auth_url(cfg, redirect_uri, client="198.51.100.10")

    parsed = urllib.parse.urlsplit(url)
    qs = urllib.parse.parse_qs(parsed.query)
    assert qs["prompt"] == ["select_account"]
    assert qs["response_type"] == ["code"]
    assert qs["client_id"] == ["fk-hub-client"]
    assert qs["redirect_uri"] == [redirect_uri]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["state"] == [meta["state"]]
    assert qs["nonce"] == [meta["nonce"]]

    # Persisted flow in PG is single-use and its code_verifier hashes to code_challenge.
    flow = oidc_auth._pop_flow(meta["state"], time.time())
    assert flow is not None
    assert flow["nonce"] == meta["nonce"]
    assert flow["redirect_uri"] == redirect_uri
    expected_challenge = _b64u(hashlib.sha256(flow["code_verifier"].encode("ascii")).digest())
    assert qs["code_challenge"] == [expected_challenge]

    # Second pop returns None (single-use).
    assert oidc_auth._pop_flow(meta["state"], time.time()) is None


# ---------------------------------------------------------------------------
# 3. Token exchange, PyJWT verification (RS256, ES256, PS256), DB role mapping
# ---------------------------------------------------------------------------


def test_exchange_and_verify_rs256_es256_ps256_and_db_role_mapping(pg_store):
    rsa_priv, rsa_jwk = _make_rsa_keypair("rsa-1", alg="RS256")
    ps_priv, ps_jwk = _make_rsa_keypair("ps-1", alg="PS256")
    ec_priv, ec_jwk = _make_ec_keypair("ec-1", alg="ES256")
    jwks = {"keys": [rsa_jwk, ps_jwk, ec_jwk]}
    cfg = _base_cfg()

    # "manager" is not a built-in role (0001_base.sql seeds administrator, operator, viewer, sync and the device
    # roles): the group rule maps to a custom, non-administrator role, which api.user_upsert_federated must find
    with pg_store["helper"].write.helper() as tx:
        roles_repo.create_role(tx, role_id="manager", name="Manager", sections={"spools": 2}, functions={})

    pol = policy.load_policy()
    pol["toggles"]["oidc_sso"] = True
    pol["toggles"]["sso_jit_provisioning"] = True
    pol["oidc"].update(cfg)
    policy.save_policy(pol)

    # No kit-side _map_role exists on oidc_auth.
    assert not hasattr(oidc_auth, "_map_role")

    # RS256 login with RFC 8176 AMR, ACR, and auth_time.
    _, meta_rsa = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.11")
    now = int(time.time())
    rsa_token = _sign_jwt(
        {"alg": "RS256", "typ": "JWT", "kid": "rsa-1"},
        {
            "iss": cfg["issuer_url"],
            "sub": "sub-alice",
            "aud": cfg["client_id"],
            "exp": now + 300,
            "iat": now - 5,
            "auth_time": now - 10,
            "nonce": meta_rsa["nonce"],
            "amr": ["pwd", "otp", "not-rfc8176"],
            "acr": "urn:mace:incommon:iap:silver",
            "sid": "sid-alice-1",
            "preferred_username": "alice",
            "name": "Alice Manager",
            "email": "alice@example.com",
            "groups": ["hub-ops", "hub-managers"],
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
        "issuer": cfg["issuer_url"],
        "subject": "sub-alice",
        "username": "alice",
        "display_name": "Alice Manager",
        "email": "alice@example.com",
        "groups": ["hub-ops", "hub-managers"],
        "sid": "sid-alice-1",
        "idp_amr": ("pwd", "otp"),
        "idp_acr": "urn:mace:incommon:iap:silver",
        "auth_time": dt.datetime.fromtimestamp(now - 10, tz=dt.timezone.utc),
    }
    sent_form = urllib.parse.parse_qs(recorded[0]["data"].decode("utf-8"))
    assert sent_form["grant_type"] == ["authorization_code"]
    assert sent_form["code"] == ["auth-code-1"]
    assert sent_form["client_secret"] == ["sec-123"]
    assert "code_verifier" in sent_form

    # DB policy.role_for_groups computes the role on upsert_federated (hub-managers beats hub-ops).
    with pg_store["service"].write.task("signin") as tx:
        up = users_repo.upsert_federated(
            tx,
            source="oidc",
            issuer=res["issuer"],
            subject=res["subject"],
            username=res["username"],
            display_name=res["display_name"],
            email=res["email"],
            groups=res["groups"],
        )
    assert up.user_id.startswith("usr_")
    assert up.created is True
    assert up.role_id == "manager"

    # Replay of same state is rejected.
    with pytest.raises(OidcError, match="state"):
        oidc_auth.exchange_and_verify(
            "auth-code-1",
            meta_rsa["state"],
            cfg,
            opener=opener,
            jwks_override=jwks,
        )

    # ES256 login -> DB maps hub-ops to operator.
    _, meta_ec = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.12")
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
    assert res_ec["issuer"] == cfg["issuer_url"]
    assert res_ec["subject"] == "sub-bob"
    with pg_store["service"].write.task("signin") as tx:
        up_ec = users_repo.upsert_federated(
            tx,
            source="oidc",
            issuer=res_ec["issuer"],
            subject=res_ec["subject"],
            username=res_ec["username"],
            display_name=res_ec["display_name"],
            email=res_ec["email"],
            groups=res_ec["groups"],
        )
    assert up_ec.role_id == "operator"

    # PS256 login works too.
    _, meta_ps = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.13")
    ps_token = _sign_jwt(
        {"alg": "PS256", "typ": "JWT", "kid": "ps-1"},
        {
            "iss": cfg["issuer_url"],
            "sub": "sub-carol",
            "aud": cfg["client_id"],
            "exp": now + 300,
            "iat": now - 5,
            "nonce": meta_ps["nonce"],
            "preferred_username": "carol",
        },
        ps_priv,
    )
    res_ps = oidc_auth.exchange_and_verify(
        "auth-code-3",
        meta_ps["state"],
        cfg,
        opener=_make_opener({cfg["token_endpoint"]: {"id_token": ps_token}}),
        jwks_override=jwks,
    )
    assert res_ps["subject"] == "sub-carol"


@pytest.mark.parametrize(
    "case,override_claims,use_wrong_key,expected_msg",
    [
        ("bad_sig", {}, True, "signature"),
        ("wrong_aud", {"aud": "other-client"}, False, "audience"),
        ("wrong_iss", {"iss": "https://evil.example.com"}, False, "issuer"),
        ("wrong_nonce", {"nonce": "tampered-nonce"}, False, "nonce"),
        ("expired_exp", {"exp": 1000}, False, "expired"),
        ("immature_nbf", {"nbf": int(time.time()) + 3600}, False, "nbf"),
    ],
)
def test_exchange_and_verify_rejects_invalid_tokens(pg_store, case, override_claims, use_wrong_key, expected_msg):
    rsa_priv, rsa_jwk = _make_rsa_keypair("rsa-1")
    other_priv, _ = _make_rsa_keypair("rsa-1")
    jwks = {"keys": [rsa_jwk]}
    cfg = _base_cfg()

    _, meta = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.20")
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
