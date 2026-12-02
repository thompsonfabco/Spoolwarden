"""Local factor verification, session minting, PKCE hand-off, enrolment, and seal ops."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import re
import secrets
from urllib.parse import urlparse

from filament_kit import demo

from ._access_floors import _step_up_refused, _root_op_max_age_s, _session_proof_fresh
from ._auth_crypto import (
    _NO_ROOT_FACTOR,
    _derive_recovery_codes,
    _get_pending_totp,
    _open_totp_seed,
    _refund_helper_attempt,
    _refund_helper_attempt_now,
    _reserve_helper_attempt,
    _reserve_helper_attempt_counted,
    _root_store_broken,
    _seal_totp_seed,
    _session_check_limit,
    _verify_enrol_code_hash,
    _verify_password_phc,
    _verify_recovery_hash,
)
from .access import SEAL_MIN_AAL
from .ops_enterprise_policy import _cred_meta_dict
from .protocol import Refused, _text
from .tx import (
    _CALLER,
    _caller_actor,
    _delete_user_sessions_helper,
    _enterprise_enabled,
    _helper_write_tx,
    _inet_or_none,
    _pg_get_toggles,
    _pg_get_user,
    _pg_load_policy,
    _repos,
    _sha256_bytes,
    _store,
    _utc_now,
    _validate_helper_session,
)

_ENROL_PENDING_TTL_S = 600
_ENROL_CONFIRM_MAX_FAILS = 5
_PKCE_CODE_TTL_S = 120
_SIGNIN_PROOF_TTL_S = 300
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_AMR_KINDS = {"pwd": "knowledge", "otp": "possession", "recovery": "possession", "hwk": "possession", "swk": "possession"}


def _helper_provider(provider_id: str):
    from filament_kit.enterprise.auth import registry
    registry.ensure_builtins_loaded()
    try:
        prov = registry.get(provider_id)
    except KeyError:
        prov = None
    if prov is None or getattr(prov, "verifier", "") != "helper":
        raise Refused(400, f"unknown provider {provider_id!r}", code="provider_unknown", field="provider")
    return prov


def _provider_kind(provider_id: str) -> str:
    try:
        prov = _helper_provider(provider_id)
    except Refused:
        return ""
    kind = getattr(prov, "kind", "")
    return str(getattr(kind, "value", kind) or "")


def _credential_free(satisfied: tuple[str, ...]) -> bool:
    if not satisfied:
        return False
    for pid in satisfied:
        try:
            prov = _helper_provider(pid)
        except Refused:
            return False
        if getattr(prov, "credential_type", None) is not None:
            return False
    return True


def _compute_aal_from_satisfied(satisfied: tuple[str, ...], amr: tuple[str, ...] = ()) -> int:
    if len({k for k in (_provider_kind(p) for p in satisfied) if k}) >= 2:
        return 2
    if "uv" in amr or "user" in amr:
        for pid in satisfied:
            try:
                prov = _helper_provider(pid)
            except Refused:
                continue
            roles = frozenset(getattr(prov, "roles", ()) or ())
            if {"first", "second"} <= roles and bool(getattr(prov, "phishing_resistant", False)):
                return 2
    return 1


def _compute_aal_from_amr(amr: tuple[str, ...]) -> int:
    if len({_AMR_KINDS[a] for a in amr if a in _AMR_KINDS}) >= 2:
        return 2
    if ("hwk" in amr or "swk" in amr) and "uv" in amr:
        return 2
    return 1


def _compute_phishing_resistant_from_satisfied(satisfied: tuple[str, ...]) -> bool:
    for pid in satisfied:
        try:
            prov = _helper_provider(pid)
        except Refused:
            continue
        if bool(getattr(prov, "phishing_resistant", False)):
            return True
    return False


def _valid_pkce_redirect_uri(uri: str) -> bool:
    if not isinstance(uri, str) or not uri or any(ch.isspace() or ord(ch) < 0x20 or ch == "\\" for ch in uri):
        return False
    if uri == "spoolwarden://auth/callback":
        return True
    try:
        parsed = urlparse(uri)
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
            and port is not None and 1 <= port <= 65535 and not parsed.username and not parsed.password)


def _merge_signin_proof(tx, ref_hash: bytes, user_id: str, provider: str,
                        factor_amr: tuple[str, ...], cred_id: str) -> tuple[str, ...]:
    existing = _repos().signin.proof_take(tx, ref_hash)
    if existing is not None:
        if existing.user_id != user_id:
            raise Refused(403, "pending sign-in does not match account", code="forbidden")
        satisfied = tuple(dict.fromkeys((*existing.satisfied, provider)))
        amr = tuple(dict.fromkeys((*existing.amr, *factor_amr)))
        cred_ids = tuple(dict.fromkeys(c for c in (*existing.credential_ids, cred_id) if c))
    else:
        satisfied, amr = (provider,), tuple(factor_amr)
        cred_ids = (cred_id,) if cred_id else ()
    _repos().signin.proof_upsert(tx, ref_hash=ref_hash, user_id=user_id, satisfied=satisfied,
                                 amr=amr, credential_ids=cred_ids, ttl_s=_SIGNIN_PROOF_TTL_S)
    return satisfied


def _helper_account_ref(tx, user):
    from filament_kit.enterprise.auth.types import AccountRef
    creds = _repos().credentials.list_meta(tx, user.id, state="active") if user.source == "local" else []
    return AccountRef(
        id=user.id, username=user.username, display_name=user.display_name, email=user.email,
        source=user.source, issuer=user.issuer, subject=user.subject, role_id=user.role_id,
        active=bool(user.active), must_change_password=bool(user.must_change_password),
        admin_class=bool(user.admin_class), credential_types=frozenset(c.type for c in creds),
    )


def _helper_client_ctx(req: dict):
    from filament_kit.enterprise.auth.types import ClientContext
    return ClientContext(kind="client", surface="hub", client_type="",
                         client_ip=str(_inet_or_none(req.get("client_ip") or req.get("client")) or ""))


def _helper_pending(pending_ref: str, user_id: str | None, client):
    from filament_kit.enterprise.auth.pending import PendingSignIn
    now = _utc_now()
    return PendingSignIn(
        ref=pending_ref, ref_hash=_sha256_bytes(pending_ref), user_id=user_id, client_kind=client.kind,
        client_type=client.client_type, client_ip=client.client_ip, network="", pkce_challenge="", redirect_uri="",
        first_method=None, amr=(), phishing_resistant=False, satisfied=(), fails=0, created_at=now,
        expires_at=now + timedelta(seconds=_SIGNIN_PROOF_TTL_S),
    )


def _registered_factor_verify(prov, account, pending_ref: str, proof: dict, pol: dict, client,
                              attempt_id: int | None = None, *, purpose: str | None = None):
    from filament_kit.enterprise.auth.helper_client import HelperRefused
    from filament_kit.enterprise.auth.types import FactorSecretUnusable
    from filament_kit.enterprise.store import errors as store_errors
    pend = _helper_pending(pending_ref, account.id if account is not None else None, client)
    try:
        if purpose and hasattr(prov, "helper_verify"):
            result = prov.helper_verify(pend, account, proof, pol, client, purpose=purpose)
        else:
            result = prov.verify(pend, account, proof, pol, client)
    except Refused as e:
        if e.status != 401:
            _refund_helper_attempt_now(attempt_id)
        raise
    except store_errors.StoreError:
        raise
    except FactorSecretUnusable as e:
        _refund_helper_attempt_now(attempt_id)
        _root_store_broken(ValueError(e.detail or str(e)))
        raise Refused(401, str(e), code="invalid_credentials", verified=False, wait_s=0) from None
    except Exception as e:  # noqa: BLE001
        status = int(getattr(e, "http_status", 0) or getattr(e, "status", 0) or 401)
        code = str(getattr(e, "code", "") or "invalid_credentials")
        if status >= 500:
            raise Refused(status, "the factor could not be checked", code=code) from None
        status = status if 400 <= status < 500 else 401
        if status != 401:
            _refund_helper_attempt_now(attempt_id)
        message = e.error if isinstance(e, HelperRefused) and e.error else "invalid credentials"
        raise Refused(status, message, code=code, verified=False, wait_s=0) from None
    if getattr(result, "verified_by", "") != "helper" or (
        account is not None and result.account_id and result.account_id != account.id
    ):
        raise Refused(401, "invalid credentials", code="invalid_credentials", verified=False, wait_s=0)
    return result


def _helper_factor_dummy(prov, pending_ref: str, proof: dict, pol: dict, client) -> Refused:
    from filament_kit.enterprise.auth.helper_client import HelperRefused
    try:
        prov.verify(_helper_pending(pending_ref, None, client), None, proof, pol, client)
    except HelperRefused as e:
        if e.status == 400 and e.code == "bad_request":
            return Refused(400, e.error, code="bad_request", field="proof")
        if e.status == 401 and e.error:
            return Refused(401, e.error, code="invalid_credentials", verified=False, wait_s=0)
    except Exception:  # noqa: BLE001
        pass
    return Refused(401, "invalid credentials", code="invalid_credentials", verified=False, wait_s=0)


def _helper_signin_user(tx, ref_hash: bytes, prov, req: dict, proof: dict, *, by_name: bool = False):
    proved_uid = _repos().signin.proof_user(tx, ref_hash)
    named = str((proof or {}).get("username") or req.get("username") or "").strip()
    if proved_uid:
        user = _repos().users.get_by_id(tx, proved_uid)
        if user is not None and named and named.casefold() != str(user.username).casefold():
            raise Refused(403, "pending sign-in does not match account", code="forbidden")
    elif named and (by_name or "first" in getattr(prov, "roles", ())):
        user = _repos().users.get_by_username(tx, named)
    else:
        user = None
    claimed = str(req.get("user_id") or "").strip()
    if claimed and user is not None and claimed != user.id:
        raise Refused(403, "pending sign-in does not match account", code="forbidden")
    return user


def _enterprise_factor_begin(req: dict) -> dict:
    if not _enterprise_enabled():
        raise Refused(409, "the Enterprise Feature is off")
    pending_ref = req.get("pending_ref")
    if not isinstance(pending_ref, str) or not pending_ref.strip():
        raise Refused(400, "pending_ref is required", field="pending_ref")
    provider = (req.get("provider") or "").strip().lower()
    prov = _helper_provider(provider)
    if not _pg_get_toggles().get("local_accounts", True):
        raise Refused(403, "Local account authentication is disabled", code="forbidden")
    client = _helper_client_ctx(req)
    ent_tok = req.get("enterprise_session")
    sess_row = _validate_helper_session(ent_tok) if isinstance(ent_tok, str) and ent_tok.strip() else None
    with _store().write.helper() as tx:
        user = _helper_signin_user(tx, _sha256_bytes(pending_ref.strip()), prov, req, {}, by_name=True)
    with _store().read.helper() as rtx:
        account = _helper_account_ref(rtx, user) if user is not None and user.active else None
        pol = _pg_load_policy(rtx)
    if account is not None and not prov.applicable(account, pol, client):
        raise Refused(400, f"provider {provider!r} is not applicable", code="factor_not_applicable", field="provider")
    pend = _helper_pending(pending_ref.strip(), account.id if account else None, client)
    req_purpose = str(req.get("purpose") or "").strip()
    if req_purpose in ("webauthn_step_up", "webauthn_get"):
        purpose = req_purpose
    elif sess_row is not None and user is not None and sess_row.user_id == user.id:
        purpose = "webauthn_step_up"
    else:
        purpose = "webauthn_get"
    if hasattr(prov, "helper_begin"):
        ch = prov.helper_begin(pend, account, pol, client, purpose=purpose)
    else:
        ch = prov.begin(pend, account, pol, client)
    return {"challenge": {"provider_id": prov.id, "input_kind": ch.input_kind, "data": dict(ch.data or {})}}


def _enterprise_factor_verify(req: dict) -> dict:
    if not _enterprise_enabled():
        raise Refused(409, "the Enterprise Feature is off")
    pending_ref = req.get("pending_ref")
    if not isinstance(pending_ref, str) or not pending_ref.strip():
        raise Refused(400, "pending_ref is required", field="pending_ref")
    ref, ref_hash = pending_ref.strip(), _sha256_bytes(pending_ref.strip())
    provider = (req.get("provider") or "").strip().lower()
    prov, proof = _helper_provider(provider), req.get("proof")
    if not isinstance(proof, dict):
        raise Refused(400, "proof must be an object", field="proof")
    if not _pg_get_toggles().get("local_accounts", True):
        raise Refused(403, "Local account authentication is disabled", code="forbidden")
    client = _helper_client_ctx(req)
    with _store().write.helper() as tx:
        user = _helper_signin_user(tx, ref_hash, prov, req, proof)
    with _store().read.helper() as rtx:
        account = _helper_account_ref(rtx, user) if user is not None else None
        pol = _pg_load_policy(rtx)
    is_discoverable = bool(
        user is None
        and getattr(getattr(prov, "ui", None), "challenge_first", False)
        and "first" in (getattr(prov, "roles", ()) or ())
    )
    if not is_discoverable and (user is None or not user.active or user.source != "local"):
        raise _helper_factor_dummy(prov, ref, proof, pol, client)
    if is_discoverable:
        result = _registered_factor_verify(prov, None, ref, proof, pol, client)
        if not result.account_id:
            raise Refused(401, "invalid credentials", code="invalid_credentials", verified=False, wait_s=0)
        with _store().read.helper() as rtx:
            user = _repos().users.get_by_id(rtx, result.account_id)
            account = _helper_account_ref(rtx, user) if user is not None else None
        if user is None or not user.active or user.source != "local" or account is None:
            raise Refused(401, "invalid credentials", code="invalid_credentials", verified=False, wait_s=0)
        if not prov.applicable(account, pol, client):
            raise Refused(400, f"provider {provider!r} is not applicable", code="factor_not_applicable", field="provider")
        attempt_id = _reserve_helper_attempt(user.id)
    else:
        if not prov.applicable(account, pol, client):
            raise Refused(400, f"provider {provider!r} is not applicable", code="factor_not_applicable", field="provider")
        try:
            attempt_id = _reserve_helper_attempt(user.id)
        except Refused:
            _helper_factor_dummy(prov, ref, proof, pol, client)
            raise
        result = _registered_factor_verify(prov, account, ref, proof, pol, client, attempt_id)
    factor_amr, cred_id = tuple(str(a) for a in (result.amr or ())), str(result.credential_id or "")
    resolved_pid = str(getattr(result, "provider_id", "") or prov.id)
    with _helper_write_tx() as tx:
        _refund_helper_attempt(tx, attempt_id)
        satisfied = _merge_signin_proof(tx, ref_hash, user.id, resolved_pid, factor_amr, cred_id)
    return {
        "verified": True, "user_id": user.id, "amr": list(factor_amr),
        "phishing_resistant": bool(prov.phishing_resistant and result.phishing_resistant),
        "credential_id": cred_id, "satisfied": list(satisfied), "wait_s": 0,
    }


def _mint_local_in_tx(tx, ref_hash: bytes, kind: str, client_type: str, client_ip: str | None,
                      user_agent: str, token_hash: bytes) -> tuple[str, bool, list[str], int, datetime]:
    proof = _repos().signin.proof_take(tx, ref_hash)
    if proof is None:
        raise Refused(401, "no verified sign-in proof", code="invalid_credentials")
    auth_time = _utc_now()
    if isinstance(proof.created_at, datetime):
        proof_at = proof.created_at if proof.created_at.tzinfo is not None else proof.created_at.replace(tzinfo=timezone.utc)
        auth_time = min(auth_time, proof_at.astimezone(timezone.utc))
    user = _repos().users.get_by_id(tx, proof.user_id)
    if user is None or not user.active or user.source != "local":
        raise Refused(401, "account is inactive or not local", code="invalid_credentials")
    active_creds = _repos().credentials.list_meta(tx, user.id, state="active")
    active_ids = {c.id for c in active_creds}
    if not set(proof.credential_ids) <= active_ids or (not proof.credential_ids and not _credential_free(proof.satisfied)):
        raise Refused(401, "verified credential is no longer active", code="invalid_credentials")
    has_second = any(c.type != "password" for c in active_creds)
    aal = _compute_aal_from_satisfied(proof.satisfied, proof.amr)
    is_phr = _compute_phishing_resistant_from_satisfied(proof.satisfied)
    if has_second and aal < 2:
        raise Refused(403, "second factor verification required", code="mfa_required")
    should_seal = (kind == "browser" and aal >= SEAL_MIN_AAL and bool(proof.credential_ids))
    session_id, is_sealed = _repos().sessions.mint_local(
        tx, user_id=user.id, token_hash=token_hash, kind=kind, client_type=client_type,
        amr=proof.amr, aal=aal, phishing_resistant=is_phr, auth_time=auth_time,
        client_ip=client_ip, user_agent=user_agent, seal=should_seal,
        credential_ids=proof.credential_ids if should_seal else (),
    )
    return session_id, bool(is_sealed and should_seal), list(proof.amr), aal, auth_time


def _enterprise_session_create_local(req: dict) -> dict:
    if not _enterprise_enabled():
        raise Refused(409, "the Enterprise Feature is off")
    pending_ref = req.get("pending_ref")
    if not isinstance(pending_ref, str) or not pending_ref.strip():
        raise Refused(400, "pending_ref is required", field="pending_ref")
    kind = req.get("kind") or "browser"
    if kind not in ("browser", "client"):
        raise Refused(400, "kind must be browser or client", field="kind")
    if not _pg_get_toggles().get("local_accounts", True):
        raise Refused(403, "Local account authentication is disabled", code="forbidden")
    from filament_kit.enterprise import sessions as ent_sessions
    raw_token = ent_sessions.new_session_token()
    with _helper_write_tx() as tx:
        session_id, is_sealed, amr, aal, auth_time = _mint_local_in_tx(
            tx, _sha256_bytes(pending_ref.strip()), kind, str(req.get("client_type") or "")[:32],
            _inet_or_none(req.get("client_ip") or req.get("client")), str(req.get("user_agent") or "")[:512],
            _sha256_bytes(raw_token),
        )
    return {"token": raw_token, "session_id": session_id, "sealed": is_sealed,
            "amr": amr, "aal": aal, "auth_time": float(auth_time.timestamp())}


def _enterprise_pkce_create_local(req: dict) -> dict:
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    if row.source != "local" or row.kind != "browser":
        raise Refused(403, "a local browser session is required for local PKCE hand-off", code="forbidden")
    if row.restrictions:
        if "change_password" in row.restrictions:
            raise Refused(403, "password change required before client sign-in", code="password_change_required")
        raise Refused(403, "factor enrolment required before client sign-in", code="mfa_enroll_required")
    code_challenge = str(req.get("code_challenge") or "").strip()
    if not _PKCE_CHALLENGE_RE.fullmatch(code_challenge):
        raise Refused(400, "invalid code_challenge", field="code_challenge")
    redirect_uri = str(req.get("redirect_uri") or "").strip()
    if not _valid_pkce_redirect_uri(redirect_uri):
        raise Refused(400, "invalid redirect_uri", field="redirect_uri")
    client_type = str(req.get("client_type") or "client").strip()[:32] or "client"
    raw_code = secrets.token_urlsafe(32)
    expires_at = _utc_now() + timedelta(seconds=_PKCE_CODE_TTL_S)
    with _helper_write_tx() as tx:
        _repos().sessions.pkce_put_local(
            tx, code_hash=_sha256_bytes(raw_code), user_id=row.user_id, client_type=client_type,
            code_challenge=code_challenge, redirect_uri=redirect_uri, amr=row.amr, aal=row.aal,
            phishing_resistant=row.phishing_resistant, auth_time=row.auth_time, ttl_s=_PKCE_CODE_TTL_S,
        )
    return {"code": raw_code, "expires_at": float(expires_at.timestamp())}


def _enterprise_pkce_exchange(req: dict) -> dict:
    if not _enterprise_enabled():
        raise Refused(409, "the Enterprise Feature is off")
    raw_code, verifier, raw_redirect = req.get("code"), req.get("code_verifier"), req.get("redirect_uri")
    if not isinstance(raw_code, str) or not raw_code.strip():
        raise Refused(400, "code is required", field="code")
    if not isinstance(verifier, str) or not _PKCE_VERIFIER_RE.fullmatch(verifier):
        raise Refused(400, "invalid code_verifier", field="code_verifier")
    redirect_uri = raw_redirect.strip() if isinstance(raw_redirect, str) else ""
    verifier_s256 = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    from filament_kit.enterprise import sessions as ent_sessions
    raw_token = ent_sessions.new_session_token()
    with _helper_write_tx() as tx:
        res = _repos().sessions.pkce_exchange_local(
            tx, code_hash=_sha256_bytes(raw_code.strip()), verifier_s256=verifier_s256, redirect_uri=redirect_uri,
            token_hash=_sha256_bytes(raw_token), client_ip=_inet_or_none(req.get("client_ip") or req.get("client")),
            user_agent=str(req.get("user_agent") or "")[:512],
        )
    if res.status != "ok" or not res.session_id:
        raise Refused(401, "invalid or expired PKCE code", code="invalid_code")
    auth_time = res.auth_time or _utc_now()
    return {
        "token": raw_token, "session_id": res.session_id, "user_id": res.user_id,
        "auth_method": res.auth_method or "local", "amr": list(res.amr or ("pwd",)),
        "aal": int(res.aal or 1), "phishing_resistant": bool(res.phishing_resistant),
        "auth_time": float(auth_time.timestamp()),
    }


def _registered_factor_step_up(prov, row, req: dict, proof: dict) -> dict:
    client = _helper_client_ctx(req)
    with _store().read.helper() as rtx:
        user = _pg_get_user(row.user_id, tx=rtx)
        if user is None or not user.active or user.source != "local":
            raise Refused(401, "enterprise session required")
        account, pol = _helper_account_ref(rtx, user), _pg_load_policy(rtx)
    if not prov.applicable(account, pol, client):
        raise Refused(400, f"provider {prov.id!r} is not applicable", code="factor_not_applicable", field="provider")
    attempt_id = _reserve_helper_attempt(row.user_id)
    raw_pref = str(req.get("pending_ref") or "").strip()
    step_ref = raw_pref or ("step-up:" + row.session_id)
    result = _registered_factor_verify(
        prov, account, step_ref, proof, pol, client, attempt_id, purpose="webauthn_step_up"
    )
    factor_amr, factor_cred_id = tuple(str(a) for a in (result.amr or ())), str(result.credential_id or "")
    kind = _provider_kind(prov.id)
    new_amr = tuple(dict.fromkeys((*row.amr, *factor_amr)))
    new_phr = bool(row.phishing_resistant or result.phishing_resistant)
    roles = frozenset(getattr(prov, "roles", ()) or ())
    new_aal = max(int(row.aal), 2) if (row.aal >= 2 or result.phishing_resistant or "second" in roles) else int(row.aal)
    auth_time = max(row.auth_time, _utc_now()) if kind in ("possession", "inherence") else row.auth_time
    with _helper_write_tx() as tx:
        _refund_helper_attempt(tx, attempt_id)
        added: list[str] = []
        if row.kind == "browser" and not row.sealed and new_aal >= SEAL_MIN_AAL:
            pw_row = _repos().credentials.get_password_phc(tx, row.user_id)
            if pw_row is not None:
                added.append(pw_row[0])
        if factor_cred_id:
            added.append(factor_cred_id)
        is_sealed = _repos().sessions.step_up_local(
            tx, session_id=row.session_id, new_aal=new_aal, new_amr=new_amr,
            new_phishing_resistant=new_phr, auth_time=auth_time, added_credential_ids=tuple(dict.fromkeys(added)),
        )
        tx.event("auth.step_up", {"type": "hub", "id": row.user_id, "name": row.username},
                 {"type": "user", "id": row.user_id, "name": row.username},
                 {"method": prov.id, "aal": str(new_aal), "ip": client.client_ip})
    return {"session_id": row.session_id, "aal": new_aal, "amr": list(new_amr),
            "phishing_resistant": new_phr, "auth_time": float(auth_time.timestamp()), "sealed": bool(is_sealed)}


def _enterprise_factor_step_up(req: dict) -> dict:
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    if row.source != "local":
        raise Refused(400, "MFA for this account is handled by its identity provider", code="factor_not_applicable")
    provider = (req.get("provider") or "").strip().lower()
    prov, proof = _helper_provider(provider), req.get("proof")
    if not isinstance(proof, dict):
        raise Refused(400, "proof must be an object", field="proof")
    if _provider_kind(provider) == "knowledge" and int(row.aal) >= 2:
        raise Refused(403, "knowledge-only step-up cannot refresh an AAL2 session",
                      code="factor_not_applicable", field="provider")
    return _registered_factor_step_up(prov, row, req, proof)


def _seal_ids(req: dict) -> list[str]:
    ids = req.get("session_ids")
    if not isinstance(ids, list) or not ids or len(ids) > 10000 or not all(isinstance(i, str) and i for i in ids):
        raise Refused(400, "session_ids must be a list of session ids, or all: true", field="session_ids")
    return ids


def _session_seals_drop(req: dict) -> dict:
    with _helper_write_tx() as tx:
        if req.get("all") is True:
            return {"dropped": _repos().sessions.clear_seals(tx, all_seals=True)}
        ids = _seal_ids(req)
        dropped = _repos().sessions.clear_seals(tx, session_ids=ids)
        revoked = _repos().sessions.delete_sessions_by_id(tx, ids)
        for sid in revoked:
            tx.event("enterprise.session_revoked", {"type": "hub", "id": sid}, _caller_actor(),
                     {"target": sid, "session_id": sid, "reason": "admin_revoke"})
        return {"dropped": dropped, "revoked": len(revoked)}


def _session_seals_forget(req: dict) -> dict:
    with _helper_write_tx() as tx:
        if req.get("all") is True:
            return {"dropped": _repos().sessions.clear_seals(tx, all_seals=True)}
        return {"dropped": _repos().sessions.clear_seals(tx, session_ids=_seal_ids(req))}


def _session_unseal(req: dict) -> dict:
    row = _CALLER.get("row")
    if row is not None and row.sealed:
        with _helper_write_tx() as tx:
            _repos().sessions.clear_seals(tx, session_ids=[row.session_id])
    return {}
