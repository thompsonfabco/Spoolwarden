"""Proving tests for M8 PyJWT OIDC verification (ID tokens & back-channel logout tokens) on PostgreSQL."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import secrets
import subprocess
import sys
import time
import urllib.error
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from spoolwarden.enterprise import oidc_auth, policy
from spoolwarden.enterprise.oidc_auth import BACKCHANNEL_LOGOUT_EVENT, OidcError
from spoolwarden.enterprise.store.repos import sessions as sessions_repo
from spoolwarden.enterprise.store.repos import users as users_repo


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_int(val: int, length: int | None = None) -> str:
    if length is None:
        length = max(1, (val.bit_length() + 7) // 8)
    return _b64u(val.to_bytes(length, "big"))


def _rsa_key(kid: str = "k-rsa", *, alg: str = "RS256", key_size: int = 2048):
    priv = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
    pub = priv.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "kid": kid,
        "alg": alg,
        "n": _b64u_int(pub.n),
        "e": _b64u_int(pub.e),
    }
    return priv, jwk


def _ec_key(kid: str = "k-ec"):
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "use": "sig",
        "kid": kid,
        "alg": "ES256",
        "crv": "P-256",
        "x": _b64u_int(pub.x, 32),
        "y": _b64u_int(pub.y, 32),
    }
    return priv, jwk


class _FakeResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self, size: int = -1) -> bytes:
        return self._raw if size < 0 else self._raw[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _opener(routes: dict[str, dict], fetched: list[str] | None = None):
    def _open(req, timeout=10.0):
        url = req.full_url
        if fetched is not None:
            fetched.append(url)
        if url not in routes:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))
        return _FakeResp(routes[url])

    return SimpleNamespace(open=_open)


def _cfg():
    return {
        "issuer_url": "https://idp.example.org",
        "client_id": "sw-hub",
        "authorization_endpoint": "https://idp.example.org/auth",
        "token_endpoint": "https://idp.example.org/token",
        "jwks_uri": "https://idp.example.org/jwks",
        "redirect_uri": "https://hub.example.org:8710/auth/oidc/callback",
    }


def _make_id_token(priv, header: dict, claims: dict) -> str:
    alg = header["alg"]
    extra = {k: v for k, v in header.items() if k != "alg"}
    return jwt.encode(claims, priv, algorithm=alg, headers=extra)


def _make_logout_token(priv, *, kid: str = "k-rsa", alg: str = "RS256", extra_header: dict | None = None, **overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": "https://idp.example.org",
        "aud": "sw-hub",
        "iat": now - 5,
        "jti": f"jti-{secrets.token_hex(8)}",
        "sid": "sid-target",
        "sub": "sub-target",
        "events": {BACKCHANNEL_LOGOUT_EVENT: {}},
    }
    claims.update(overrides)
    for k in [k for k, v in claims.items() if v is None]:
        del claims[k]
    headers = {"typ": "logout+jwt", "kid": kid, **(extra_header or {})}
    return jwt.encode(claims, priv, algorithm=alg, headers=headers)


# ---------------------------------------------------------------------------
# 1. Lazy import invariant (Enterprise-OFF never loads PyJWT eagerly)
# ---------------------------------------------------------------------------


def test_oidc_auth_imports_pyjwt_lazily():
    code = (
        "import sys; "
        "import spoolwarden.enterprise.oidc_auth; "
        "assert 'jwt' not in sys.modules, 'jwt was eagerly imported!'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


# ---------------------------------------------------------------------------
# 2. PyJWT hardening on ID tokens (crit, none, HS256, JWK alg mismatch, 1024-bit RSA, nbf, azp)
# ---------------------------------------------------------------------------


def test_id_token_rejects_crit_header(pg_store):
    priv, jwk = _rsa_key("k-1")
    cfg = _cfg()
    now = int(time.time())
    for crit_val in (["exp"], ["x-custom"], []):
        _, meta = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.1")
        tok = _make_id_token(
            priv,
            {"alg": "RS256", "kid": "k-1", "crit": crit_val},
            {
                "iss": cfg["issuer_url"],
                "sub": "u1",
                "aud": cfg["client_id"],
                "exp": now + 300,
                "iat": now - 2,
                "nonce": meta["nonce"],
            },
        )
        with pytest.raises(OidcError, match="crit"):
            oidc_auth.exchange_and_verify(
                "code",
                meta["state"],
                cfg,
                opener=_opener({cfg["token_endpoint"]: {"id_token": tok}}),
                jwks_override={"keys": [jwk]},
            )


def test_id_token_rejects_alg_none_and_hs256_confusion(pg_store):
    _, jwk = _rsa_key("k-1")
    cfg = _cfg()
    now = int(time.time())

    # alg=none
    _, meta1 = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.2")
    none_tok = (
        _b64u(json.dumps({"alg": "none", "typ": "JWT"}).encode())
        + "."
        + _b64u(
            json.dumps(
                {
                    "iss": cfg["issuer_url"],
                    "sub": "u1",
                    "aud": cfg["client_id"],
                    "exp": now + 300,
                    "iat": now - 2,
                    "nonce": meta1["nonce"],
                }
            ).encode()
        )
        + "."
    )
    with pytest.raises(OidcError, match="algorithm"):
        oidc_auth.exchange_and_verify(
            "code",
            meta1["state"],
            cfg,
            opener=_opener({cfg["token_endpoint"]: {"id_token": none_tok}}),
            jwks_override={"keys": [jwk]},
        )

    # HS256 symmetric confusion
    _, meta2 = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.2")
    hs_tok = jwt.encode(
        {
            "iss": cfg["issuer_url"],
            "sub": "u1",
            "aud": cfg["client_id"],
            "exp": now + 300,
            "iat": now - 2,
            "nonce": meta2["nonce"],
        },
        "shared-secret-confusion-attempt-32b!",
        algorithm="HS256",
        headers={"kid": "k-1"},
    )
    with pytest.raises(OidcError, match="algorithm"):
        oidc_auth.exchange_and_verify(
            "code",
            meta2["state"],
            cfg,
            opener=_opener({cfg["token_endpoint"]: {"id_token": hs_tok}}),
            jwks_override={"keys": [jwk]},
        )


def test_id_token_rejects_jwk_alg_mismatch_and_weak_rsa_key(pg_store):
    # JWK specifies RS256, token header claims PS256 -> rejected.
    priv, jwk_rs = _rsa_key("k-rs", alg="RS256")
    cfg = _cfg()
    now = int(time.time())
    _, meta1 = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.3")
    tok_ps = _make_id_token(
        priv,
        {"alg": "PS256", "kid": "k-rs"},
        {
            "iss": cfg["issuer_url"],
            "sub": "u1",
            "aud": cfg["client_id"],
            "exp": now + 300,
            "iat": now - 2,
            "nonce": meta1["nonce"],
        },
    )
    with pytest.raises(OidcError, match="No matching JWK"):
        oidc_auth.exchange_and_verify(
            "code",
            meta1["state"],
            cfg,
            opener=_opener({cfg["token_endpoint"]: {"id_token": tok_ps}}),
            jwks_override={"keys": [jwk_rs]},
        )

    # 1024-bit RSA key -> rejected (< 2048 bits).
    weak_priv, weak_jwk = _rsa_key("k-weak", alg="RS256", key_size=1024)
    _, meta2 = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.3")
    weak_tok = _make_id_token(
        weak_priv,
        {"alg": "RS256", "kid": "k-weak"},
        {
            "iss": cfg["issuer_url"],
            "sub": "u1",
            "aud": cfg["client_id"],
            "exp": now + 300,
            "iat": now - 2,
            "nonce": meta2["nonce"],
        },
    )
    with pytest.raises(OidcError, match="2048"):
        oidc_auth.exchange_and_verify(
            "code",
            meta2["state"],
            cfg,
            opener=_opener({cfg["token_endpoint"]: {"id_token": weak_tok}}),
            jwks_override={"keys": [weak_jwk]},
        )


def test_id_token_enforces_multi_aud_azp_and_amr_acr_caps(pg_store):
    priv, jwk = _rsa_key("k-1")
    cfg = _cfg()
    now = int(time.time())

    # Multi-aud without matching azp -> rejected.
    _, meta1 = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.4")
    tok_bad_azp = _make_id_token(
        priv,
        {"alg": "RS256", "kid": "k-1"},
        {
            "iss": cfg["issuer_url"],
            "sub": "u1",
            "aud": [cfg["client_id"], "other-app"],
            "azp": "other-app",
            "exp": now + 300,
            "iat": now - 2,
            "nonce": meta1["nonce"],
        },
    )
    with pytest.raises(OidcError, match="azp"):
        oidc_auth.exchange_and_verify(
            "code",
            meta1["state"],
            cfg,
            opener=_opener({cfg["token_endpoint"]: {"id_token": tok_bad_azp}}),
            jwks_override={"keys": [jwk]},
        )

    # Multi-aud with matching azp + >7 RFC 8176 AMR values + >256-char ACR -> filtered & bounded.
    _, meta2 = oidc_auth.build_auth_url(cfg, cfg["redirect_uri"], client="198.51.100.4")
    tok_ok = _make_id_token(
        priv,
        {"alg": "RS256", "kid": "k-1"},
        {
            "iss": cfg["issuer_url"],
            "sub": "u1",
            "aud": [cfg["client_id"], "other-app"],
            "azp": cfg["client_id"],
            "exp": now + 300,
            "iat": now - 2,
            "nbf": now - 10,
            "nonce": meta2["nonce"],
            "amr": ["pwd", "otp", "hwk", "mfa", "pin", "user", "sc", "sms", "tel", "bogus"],
            "acr": "A" * 400,
        },
    )
    res = oidc_auth.exchange_and_verify(
        "code",
        meta2["state"],
        cfg,
        opener=_opener({cfg["token_endpoint"]: {"id_token": tok_ok}}),
        jwks_override={"keys": [jwk]},
    )
    assert res["idp_amr"] == ("pwd", "otp", "hwk", "mfa", "pin", "user", "sc")
    assert len(res["idp_amr"]) == 7
    assert len(res["idp_acr"]) == 256


# ---------------------------------------------------------------------------
# 3. Back-channel logout tokens with PyJWT + PG oidc_jti_claim + revoke_by_sid
# ---------------------------------------------------------------------------


def test_backchannel_logout_pyjwt_revokes_sid_and_blocks_replay(pg_store):
    oidc_auth.clear_logout_key_cache()
    priv, jwk = _rsa_key("k-rsa")
    cfg = _cfg()

    pol = policy.load_policy()
    pol["toggles"]["oidc_sso"] = True
    pol["toggles"]["sso_jit_provisioning"] = True
    pol["oidc"].update(cfg)
    policy.save_policy(pol)

    # Create an OIDC user and two sessions with different sids.
    with pg_store["service"].write.task("signin") as tx:
        up = users_repo.upsert_federated(
            tx,
            source="oidc",
            issuer=cfg["issuer_url"],
            subject="sub-target",
            username="dana",
            display_name="Dana",
            email="dana@example.org",
            groups=[],
        )
        tok_a = hashlib.sha256(b"oidc-tok-a").digest()
        tok_b = hashlib.sha256(b"oidc-tok-b").digest()
        now_dt = dt.datetime.now(dt.timezone.utc)
        sessions_repo.mint_federated(
            tx,
            token_hash=tok_a,
            user_id=up.user_id,
            kind="browser",
            client_type="hub",
            auth_method="oidc",
            amr=("fed", "pwd"),
            idp_acr="",
            auth_time=now_dt,
            client_ip="198.51.100.30",
            user_agent="pytest",
            oidc_sid="sid-target",
        )
        sessions_repo.mint_federated(
            tx,
            token_hash=tok_b,
            user_id=up.user_id,
            kind="browser",
            client_type="hub",
            auth_method="oidc",
            amr=("fed", "pwd"),
            idp_acr="",
            auth_time=now_dt,
            client_ip="198.51.100.30",
            user_agent="pytest",
            oidc_sid="sid-other",
        )

    logout_jwt = _make_logout_token(priv, kid="k-rsa", sid="sid-target", sub="sub-target")
    result = oidc_auth.process_backchannel_logout(logout_jwt, cfg, jwks_override={"keys": [jwk]})
    assert result["sid"] == "sid-target"
    assert result["revoked"] == 1

    # Session with sid-target is revoked; sid-other remains live.
    with pg_store["service"].read.user(tok_a) as (_tx, row_a):
        assert row_a is None
    with pg_store["service"].read.user(tok_b) as (_tx, row_b):
        assert row_b is not None

    # Replay of the exact same logout token is rejected via api.oidc_jti_claim.
    with pytest.raises(OidcError, match="replayed"):
        oidc_auth.process_backchannel_logout(logout_jwt, cfg, jwks_override={"keys": [jwk]})


def test_backchannel_logout_rejects_bad_tokens_without_outbound_fetch_and_rolls_keys():
    oidc_auth.clear_logout_key_cache()
    priv1, jwk1 = _rsa_key("k-1")
    priv2, jwk2 = _ec_key("k-2")
    cfg = _cfg()
    fetched: list[str] = []
    routes = {cfg["jwks_uri"]: {"keys": [jwk1]}}
    op = _opener(routes, fetched)

    # Bad tokens fail BEFORE any JWKS fetch.
    bad_tokens = [
        _make_logout_token(priv1, kid="k-1", nonce="forbidden-nonce"),
        _make_logout_token(priv1, kid="k-1", events={"other": {}}),
        _make_logout_token(priv1, kid="k-1", sub=None, sid=None),
        _make_logout_token(priv1, kid="k-1", jti=None),
        _make_logout_token(priv1, kid="k-1", iat=int(time.time()) - 3600),
        _make_logout_token(priv1, kid="k-1", extra_header={"crit": ["exp"]}),
        _make_logout_token(priv1, kid="k-1", iss="https://evil.example.org"),
    ]
    for tok in bad_tokens:
        with pytest.raises(OidcError):
            oidc_auth.verify_logout_token(tok, cfg, opener=op)
    assert fetched == []

    # Valid token fetches JWKS once and caches it.
    t1 = _make_logout_token(priv1, kid="k-1")
    c1 = oidc_auth.verify_logout_token(t1, cfg, opener=op)
    assert c1["iss"] == cfg["issuer_url"]
    assert fetched == [cfg["jwks_uri"]]

    # Key roll: provider switches to k-2 (ES256); after JWKS_REFETCH_MIN_S, verify_logout_token refetches.
    routes[cfg["jwks_uri"]] = {"keys": [jwk1, jwk2]}
    future_now = time.time() + oidc_auth.JWKS_REFETCH_MIN_S + 5
    t2 = _make_logout_token(priv2, kid="k-2", alg="ES256", iat=int(future_now) - 5)
    c2 = oidc_auth.verify_logout_token(t2, cfg, opener=op, now=future_now)
    assert c2["iss"] == cfg["issuer_url"]
    assert len(fetched) == 2
