"""Test helpers for PostgreSQL-backed Enterprise sign-in, root-held factors, seals, and session seeding.

No session is sealed on a password alone (`SEAL_MIN_AAL = 2`, browser sessions only). Tests that need a
root-sealed browser session verify password + a root-held second factor through the real root helper ops
(`enterprise_factor_verify` -> `enterprise_session_create_local`). Tests that seed sessions or PKCE codes
for fixture setup go through `enterprise.store.repos.sessions` (`auth.session_mint` / `api.session_from_federated`)
instead of touching XML files.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Iterator

from spoolwarden import helper as setup_helper
from spoolwarden.enterprise import mfa, root_mfa, sessions, users
from spoolwarden.enterprise.auth import helper_client, password_hash
from spoolwarden.enterprise.store import get as get_store
from spoolwarden.enterprise.store.repos import credentials as cred_repos
from spoolwarden.enterprise.store.repos import sessions as sess_repos

_FACTORS: dict[tuple[int, str], tuple[str, list[str]]] = {}


def _cache_key(user_id: str) -> tuple[int, str]:
    """Scope cached test TOTP seeds to the active Store instance so fresh per-test DBs never reuse stale state."""
    return (id(get_store("helper")), user_id)


def fast_scrypt(monkeypatch) -> None:
    """Use fast scrypt parameters in tests without changing the PHC format."""
    monkeypatch.setattr(password_hash, "SCRYPT_LN", 10, raising=False)
    monkeypatch.setattr(password_hash, "SCRYPT_N", 2 ** 10, raising=False)
    monkeypatch.setattr(password_hash, "SCRYPT_MAXMEM", 2 ** 26, raising=False)
    from spoolwarden.enterprise.users import passwords as users_passwords
    monkeypatch.setattr(users_passwords, "SCRYPT", {"n": 2 ** 10, "r": 8, "p": 1, "maxmem": 2 ** 26}, raising=False)


@contextlib.contextmanager
def helper_transport(fn=None) -> Iterator[None]:
    """Route `enterprise.auth.helper_client.call` to `fn` (default: `setup_helper.handle`) for the block."""
    target = setup_helper.handle if fn is None else fn
    helper_client.set_transport(target)
    try:
        yield
    finally:
        helper_client.set_transport(None)


def wire_helper_transport(monkeypatch=None, fn=None) -> None:
    """Install `setup_helper.handle` (or `fn`) as the active `helper_client` transport."""
    target = setup_helper.handle if fn is None else fn
    helper_client.set_transport(target)


def clear_helper_transport() -> None:
    """Reset `helper_client` transport after a test."""
    helper_client.set_transport(None)


def _spent_code(secret: str) -> str:
    """The code of the previous time step, which the confirm accepts within its skew. The confirm spends the step it
    matches, so a test's next `mfa.totp_code(secret)` (this step) is not refused as a replay of the enrolment's."""
    return mfa.totp_code(secret, time.time() - 30)


def _confirm_with_spent_code(user_id: str, secret: str) -> None:
    """Confirm a pending enrolment with the previous step's code. Under load the 30 s step can turn between taking the
    code and the confirm, which then sees it two steps back, outside the skew: the code is taken again for the new
    step (at most once more per turn), so the confirm sees a code within its window. root_mfa is not loosened; a
    wrong code is refused exactly as before."""
    for _ in range(3):
        step = int(time.time() // 30)
        if root_mfa.confirm(user_id, _spent_code(secret)):
            return
        if int(time.time() // 30) == step:
            break                                   # refused within one step: a real refusal, not the clock
    raise AssertionError(f"the enrolment confirm of {user_id} was refused")


def root_factor(user_id: str) -> tuple[str, list[str]]:
    """The account's root-held factor (seed, unused recovery codes); enrolled in PostgreSQL on first use."""
    key = _cache_key(user_id)
    known = _FACTORS.get(key)
    if known is None or not root_mfa.enrolled(user_id):
        secret, codes = root_mfa.begin(user_id)
        _confirm_with_spent_code(user_id, secret)
        known = _FACTORS[key] = (secret, list(codes))
    return known


def enrol_totp(user_id: str) -> tuple[str, list[str]]:
    """Enrol a fresh TOTP + recovery codes credential for `user_id` in PostgreSQL and return `(secret, codes)`."""
    secret, codes = root_mfa.begin(user_id)
    _confirm_with_spent_code(user_id, secret)
    _FACTORS[_cache_key(user_id)] = (secret, list(codes))
    return secret, list(codes)


def second_step(user_id: str, *, pending_ref: str = "", client_ip: str = "127.0.0.1") -> dict[str, Any]:
    """Verify a fresh recovery code with the root helper (`enterprise_factor_verify`) to satisfy the second factor."""
    _, codes = root_factor(user_id)
    if not codes:
        _, codes = enrol_totp(user_id)
    ref = pending_ref or secrets.token_urlsafe(24)
    r = setup_helper.handle({
        "op": "enterprise_factor_verify",
        "pending_ref": ref,
        "provider": "recovery",
        "user_id": user_id,
        "proof": {"code": codes.pop()},
        "client": "loopback",
        "client_ip": client_ip,
    })
    assert r.get("ok"), r
    return r


def seal_local_browser_session(
    username: str,
    password: str,
    *,
    totp_secret: str | None = None,
    client_ip: str = "127.0.0.1",
    user_agent: str = "pytest",
) -> tuple[str, dict[str, Any]]:
    """Run password + root-held second factor through the real root helper to mint a sealed AAL-2 browser session."""
    pending_ref = secrets.token_urlsafe(24)
    r_pw = setup_helper.handle({
        "op": "enterprise_factor_verify",
        "pending_ref": pending_ref,
        "provider": "password",
        "username": username,
        "proof": {"password": password},
        "client": "loopback",
        "client_ip": client_ip,
    })
    assert r_pw.get("ok"), r_pw
    user_id = r_pw["user_id"]
    if totp_secret is not None:
        r_sf = setup_helper.handle({
            "op": "enterprise_factor_verify",
            "pending_ref": pending_ref,
            "provider": "totp",
            "user_id": user_id,
            "proof": {"code": mfa.totp_code(totp_secret)},
            "client": "loopback",
            "client_ip": client_ip,
        })
        assert r_sf.get("ok"), r_sf
    else:
        second_step(user_id, pending_ref=pending_ref, client_ip=client_ip)
    r_mint = setup_helper.handle({
        "op": "enterprise_session_create_local",
        "pending_ref": pending_ref,
        "kind": "browser",
        "client_type": "hub",
        "client_ip": client_ip,
        "user_agent": user_agent,
        "client": "loopback",
    })
    assert r_mint.get("ok") and r_mint.get("sealed") is True, r_mint
    return r_mint["token"], r_mint


def _user_id_of(user: dict[str, Any] | str) -> str:
    return user if isinstance(user, str) else str(user["id"])


def mint_test_session(
    user: dict[str, Any] | str,
    *,
    kind: str = "browser",
    auth_method: str | None = None,
    client_type: str = "",
    aal: int | None = None,
    amr: tuple[str, ...] | None = None,
    phishing_resistant: bool = False,
    mfa_enrolled: bool | None = None,
    mfa_satisfied: bool = False,
    seal: bool = False,
    client_ip: str = "127.0.0.1",
    user_agent: str = "pytest",
    idp_acr: str = "",
    saml_name_id: str = "",
    saml_session_index: str = "",
    oidc_sid: str = "",
    auth_time: datetime | None = None,
) -> tuple[str, dict[str, Any]]:
    """Seed a real PostgreSQL session through `enterprise.store.repos.sessions` for test fixture setup."""
    del mfa_enrolled  # Derived in PG from identity.credential rows.
    uid = _user_id_of(user)
    if auth_method is None:
        if isinstance(user, dict) and user.get("source") in ("ldap", "saml", "oidc"):
            auth_method = user["source"]
        else:
            rec = users.get_user(uid)
            src = (rec or {}).get("source", "local")
            auth_method = src if src in ("ldap", "saml", "oidc") else "local"

    raw_tok = "fks_" + secrets.token_urlsafe(32)
    tok_hash = hashlib.sha256(raw_tok.encode("utf-8")).digest()
    now = auth_time or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    if auth_method == "local":
        eff_aal = aal if aal is not None else (2 if (mfa_satisfied or seal) else 1)
        eff_amr = amr if amr is not None else (("pwd", "otp") if eff_aal >= 2 else ("pwd",))
        st = get_store("helper")
        assert st.write is not None
        with st.write.helper() as tx:
            cred_ids: tuple[str, ...] = ()
            if seal and kind == "browser" and eff_aal >= 2:
                metas = cred_repos.list_meta(tx, uid, state="active")
                pw_ids = [m.id for m in metas if m.type == "password"]
                sf_ids = [m.id for m in metas if m.type != "password"]
                if pw_ids and sf_ids:
                    cred_ids = (pw_ids[0], sf_ids[0])
            sess_repos.mint_local(
                tx,
                user_id=uid,
                token_hash=tok_hash,
                kind="browser" if kind == "browser" else "client",
                client_type=client_type or ("hub" if kind == "browser" else "client"),
                amr=eff_amr,
                aal=eff_aal,
                phishing_resistant=phishing_resistant,
                auth_time=now,
                client_ip=client_ip,
                user_agent=user_agent,
                seal=bool(seal and kind == "browser" and eff_aal >= 2 and len(cred_ids) >= 2),
                credential_ids=cred_ids,
            )
    else:
        eff_amr = amr if amr is not None else (("pwd",) if auth_method == "ldap" else ("fed",))
        st = get_store("service")
        assert st.write is not None
        with st.write.task("signin") as tx:
            sess_repos.mint_federated(
                tx,
                token_hash=tok_hash,
                user_id=uid,
                kind="browser" if kind == "browser" else "client",
                client_type=client_type or ("hub" if kind == "browser" else "client"),
                auth_method=auth_method,  # type: ignore[arg-type]
                amr=eff_amr,
                idp_acr=idp_acr,
                auth_time=now,
                client_ip=client_ip,
                user_agent=user_agent,
                saml_name_id=saml_name_id,
                saml_session_index=saml_session_index,
                oidc_sid=oidc_sid,
            )

    sess = sessions.validate_session(raw_tok, touch=False)
    assert sess is not None, f"newly minted session for {uid} did not validate"
    return raw_tok, with_stored_fields(sess)


def with_stored_fields(sess: dict[str, Any]) -> dict[str, Any]:
    """`sess` (the validated view of a session) plus the columns the database stores for it: created_at,
    last_seen_at, the lifetimes and the SAML NameID / SessionIndex and OIDC sid, which the validated view leaves out.
    Read through root's read handle, which sees every session."""
    st = get_store("helper")
    with st.read.helper() as rtx:
        stored = [r for r in sessions.list_sessions(str(sess["user_id"]), tx=rtx) if r["id"] == sess["id"]]
    assert stored, f"session {sess['id']} is not stored"
    return {**stored[0], **sess}


def create_test_pkce_code(
    user: dict[str, Any] | str,
    client_type: str,
    code_challenge: str,
    redirect_uri: str,
    *,
    auth_method: str | None = None,
    amr: tuple[str, ...] | None = None,
    aal: int = 1,
    phishing_resistant: bool = False,
    idp_acr: str = "",
    saml_name_id: str = "",
    saml_session_index: str = "",
    oidc_sid: str = "",
    ttl_s: int = 120,
) -> str:
    """Seed a real single-use PKCE authorization code in PostgreSQL."""
    uid = _user_id_of(user)
    if auth_method is None:
        if isinstance(user, dict) and user.get("source") in ("ldap", "saml", "oidc"):
            auth_method = user["source"]
        else:
            rec = users.get_user(uid)
            src = (rec or {}).get("source", "local")
            auth_method = src if src in ("ldap", "saml", "oidc") else "local"

    raw_code = "fkc_" + secrets.token_urlsafe(32)
    code_hash = hashlib.sha256(raw_code.encode("utf-8")).digest()
    now = datetime.now(timezone.utc)

    if auth_method == "local":
        st = get_store("helper")
        assert st.write is not None
        with st.write.helper() as tx:
            sess_repos.pkce_put_local(
                tx,
                code_hash=code_hash,
                user_id=uid,
                client_type=client_type,
                code_challenge=code_challenge,
                redirect_uri=redirect_uri,
                amr=amr or (("pwd", "otp") if aal >= 2 else ("pwd",)),
                aal=aal,
                phishing_resistant=phishing_resistant,
                auth_time=now,
                ttl_s=ttl_s,
            )
    else:
        st = get_store("service")
        assert st.write is not None
        with st.write.task("signin") as tx:
            sess_repos.pkce_put_federated(
                tx,
                code_hash=code_hash,
                user_id=uid,
                client_type=client_type,
                code_challenge=code_challenge,
                redirect_uri=redirect_uri,
                auth_method=auth_method,  # type: ignore[arg-type]
                amr=amr or (("pwd",) if auth_method == "ldap" else ("fed",)),
                idp_acr=idp_acr,
                auth_time=now,
                saml_name_id=saml_name_id,
                saml_session_index=saml_session_index,
                oidc_sid=oidc_sid,
                ttl_s=ttl_s,
            )
    return raw_code


def exchange_test_pkce_code(
    code: str,
    verifier: str,
    redirect_uri: str,
    *,
    client_ip: str = "127.0.0.1",
    user_agent: str = "pytest",
) -> tuple[str, dict[str, Any]]:
    """Exchange a PKCE code through the real `enterprise.auth.signin.exchange_pkce` engine."""
    from spoolwarden.enterprise.auth import signin
    from spoolwarden.enterprise.auth.types import ClientContext

    outcome = signin.exchange_pkce(
        code,
        verifier,
        redirect_uri,
        ClientContext(
            kind="client",
            surface="pkce",
            client_type="client",
            client_ip=client_ip,
            user_agent=user_agent,
        ),
    )
    assert outcome.state in ("COMPLETE", "RESTRICTED") and outcome.session_token and outcome.session is not None, outcome
    return outcome.session_token, with_stored_fields(dict(outcome.session))


def s256_challenge(verifier: str) -> str:
    """Compute RFC 7636 S256 PKCE code challenge."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
