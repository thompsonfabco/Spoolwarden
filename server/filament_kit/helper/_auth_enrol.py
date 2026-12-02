"""Local second-factor enrolment, revocation, and step-up proof helpers."""

from __future__ import annotations

from filament_kit import demo

from ._access_floors import _root_op_max_age_s, _session_proof_fresh, _step_up_refused
from ._auth_crypto import (
    _NO_ROOT_FACTOR,
    _derive_recovery_codes,
    _get_pending_totp,
    _open_totp_seed,
    _refund_helper_attempt,
    _reserve_helper_attempt,
    _reserve_helper_attempt_counted,
    _root_store_broken,
    _seal_totp_seed,
    _session_check_limit,
    _verify_enrol_code_hash,
    _verify_password_phc,
    _verify_recovery_hash,
)
from ._auth_factors import _helper_provider
from .ops_enterprise_policy import _cred_meta_dict
from .protocol import Refused, _text
from .tx import (
    _CALLER,
    _caller_actor,
    _delete_user_sessions_helper,
    _helper_write_tx,
    _pg_get_user,
    _pg_load_policy,
    _repos,
    _store,
    _utc_now,
)

_ENROL_PENDING_TTL_S = 600
_ENROL_CONFIRM_MAX_FAILS = 5


def _verify_step_up_proof_in_tx(tx, user_id: str, step_up_proof: dict | None) -> bool:
    from filament_kit.enterprise import mfa
    if not isinstance(step_up_proof, dict):
        return False
    code = (step_up_proof.get("code") or step_up_proof.get("current_code")
            or step_up_proof.get("mfa_code") or step_up_proof.get("recovery_code"))
    if not isinstance(code, str) or not code.strip():
        return False
    totp_row = _repos().credentials.get_totp_for_update(tx, user_id)
    if totp_row is not None:
        cid, seed_enc, last_step = totp_row
        try:
            seed = _open_totp_seed(user_id, seed_enc, cid)
        except ValueError:
            seed = ""
        if seed:
            ok, matched_step = mfa.verify_totp(seed, code.strip(), last_step=last_step)
            if ok:
                _repos().credentials.update_totp_step(tx, cid, matched_step)
                return True
    return _repos().credentials.consume_recovery_code(tx, user_id, lambda s: _verify_recovery_hash(code, s)) is not None


def _enterprise_factor_enrol_begin(req: dict) -> dict:
    from filament_kit.enterprise import mfa
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    uid = _text(req, "user_id", 128, word=True) if req.get("user_id") else row.user_id
    if uid != row.user_id:
        raise Refused(403, "valid enterprise session required for factor enrolment")
    provider = (req.get("provider") or "").strip().lower()
    _helper_provider(provider)
    if provider != "totp":
        raise Refused(400, f"provider {provider!r} does not support enrolment", code="factor_not_applicable", field="provider")
    name = str(req.get("name") or "").strip()[:64]
    with _store().read.helper() as rtx:
        user = _repos().users.get_by_id(rtx, uid)
        if user is None or not user.active or user.source != "local":
            raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
        has_existing = any(c.type != "password" for c in _repos().credentials.list_meta(rtx, uid, state="active"))
        pol = _pg_load_policy(rtx)
    demo.stop()
    attempt_id = _reserve_helper_attempt(uid, _session_check_limit(pol))
    secret = mfa.generate_totp_secret()
    with _helper_write_tx() as tx:
        if has_existing:
            if not _verify_step_up_proof_in_tx(tx, uid, req.get("step_up_proof")):
                raise Refused(403, "current MFA code is required to re-enroll", field="step_up_proof")
        elif getattr(mfa, "FIRST_ENROL_NEEDS_CODE", True):
            enrol_code = str(req.get("enrol_code") or "").strip()
            if not enrol_code:
                raise Refused(403, "an enrolment code from an administrator is required",
                              field="enrol_code", code="enrol_code_required")
            stored_hash = _repos().credentials.consume_enrol_code(tx, uid)
            if not stored_hash or not _verify_enrol_code_hash(enrol_code, stored_hash):
                raise Refused(403, "invalid or expired enrolment code", field="enrol_code", code="invalid_enrol_code")
        _refund_helper_attempt(tx, attempt_id)
        credential_id, expires_at = _repos().credentials.begin_pending_totp(
            tx, uid, lambda cid: _seal_totp_seed(uid, secret, cid), name=name, ttl_s=_ENROL_PENDING_TTL_S,
        )
    uri = mfa.provisioning_uri(secret, user.username)
    return {"credential_id": credential_id,
            "data": {"secret": secret, "uri": uri, "qr_svg": mfa.qr_svg(uri),
                     "recovery_codes": _derive_recovery_codes(uid, credential_id)},
            "expires_at": float(expires_at.timestamp())}


def _confirm_totp_in_tx(tx, uid: str, user, asked_cid: str | None, code: str, row, attempt_id: int, fails: int):
    from filament_kit.enterprise import mfa
    pending = _get_pending_totp(tx, uid, credential_id=asked_cid)
    if pending is None:
        raise Refused(400, "no pending MFA enrollment")
    pending_cid, seed_enc = pending
    try:
        seed = _open_totp_seed(uid, seed_enc, pending_cid)
    except ValueError as e:
        _refund_helper_attempt(tx, attempt_id)
        return None, None, None, e
    ok, matched_step = mfa.verify_totp(seed, code.strip(), last_step=0)
    if not ok:
        wrong = Refused(400, "invalid TOTP verification code", field="proof", code="invalid_mfa_code")
        if fails < _ENROL_CONFIRM_MAX_FAILS:
            raise wrong
        _repos().credentials.revoke_credential(tx, uid, pending_cid)
        return None, None, wrong, None
    _refund_helper_attempt(tx, attempt_id)
    recovery_hashes = [mfa._hash_recovery_code(c) for c in _derive_recovery_codes(uid, pending_cid)]
    totp_meta, _ = _repos().credentials.confirm_pending_totp(tx, uid, pending_cid, matched_step, recovery_hashes)
    _repos().sessions.clear_seals(tx, user_id=uid)
    revoked_others = _delete_user_sessions_helper(tx, uid, except_session_id=row.session_id)
    pw_row = _repos().credentials.get_password_phc(tx, uid)
    added = tuple(dict.fromkeys(([pw_row[0]] if pw_row is not None else []) + [totp_meta.id]))
    _repos().sessions.step_up_local(
        tx, session_id=row.session_id, new_aal=max(int(row.aal), 2),
        new_amr=tuple(dict.fromkeys((*row.amr, "otp"))),
        new_phishing_resistant=bool(row.phishing_resistant), auth_time=max(row.auth_time, _utc_now()),
        added_credential_ids=added,
    )
    tx.event("auth.mfa_enrolled", {"type": "hub", "id": user.username},
             {"type": "user", "id": user.id, "name": user.username}, {"username": user.username, "method": "totp"})
    return totp_meta, int(revoked_others), None, None


def _enterprise_factor_enrol_confirm(req: dict) -> dict:
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    uid = _text(req, "user_id", 128, word=True) if req.get("user_id") else row.user_id
    if uid != row.user_id:
        raise Refused(403, "valid enterprise session required for factor enrolment")
    provider = (req.get("provider") or "").strip().lower()
    _helper_provider(provider)
    if provider != "totp":
        raise Refused(400, f"provider {provider!r} does not support enrolment", code="factor_not_applicable", field="provider")
    proof = req.get("proof")
    if not isinstance(proof, dict):
        raise Refused(400, "proof must be an object", field="proof")
    code = proof.get("code") or proof.get("totp")
    if not isinstance(code, str) or not code.strip():
        raise Refused(400, "code is required", field="proof")
    with _store().read.helper() as rtx:
        user = _repos().users.get_by_id(rtx, uid)
        if user is None or not user.active or user.source != "local":
            raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
    demo.stop()
    attempt_id, fails = _reserve_helper_attempt_counted(uid)
    with _helper_write_tx() as tx:
        totp_meta, revoked_others, wrong_exc, broken_exc = _confirm_totp_in_tx(
            tx, uid, user, str(req.get("credential_id") or "").strip() or None, code, row, attempt_id, fails,
        )
    if wrong_exc is not None:
        raise wrong_exc
    if broken_exc is not None:
        _root_store_broken(broken_exc)
        raise Refused(409, _NO_ROOT_FACTOR)
    return {"credential": _cred_meta_dict(totp_meta), "revoked_others": revoked_others}


def _verify_self_revoke_step_up(row, uid: str, req: dict) -> None:
    if not row.sealed:
        raise Refused(403, "changing the second factor the Hub holds needs a sign-in on the Hub page with it",
                      field="enterprise_session")
    step_up_proof, fresh_by_proof = req.get("step_up_proof"), False
    if step_up_proof is not None:
        proof_map = step_up_proof if isinstance(step_up_proof, dict) else {}
        pw_proof = proof_map.get("password")
        has_code = any(isinstance(proof_map.get(k), str) and proof_map.get(k).strip()
                       for k in ("code", "current_code", "mfa_code", "recovery_code"))
        attempt_id = _reserve_helper_attempt(uid)
        if isinstance(pw_proof, str) and pw_proof:
            with _store().read.helper() as rtx:
                pw_row = _repos().credentials.get_password_phc(rtx, uid)
            if pw_row is None or not _verify_password_phc(pw_proof, pw_row[1])[0]:
                raise Refused(401, "password is incorrect", field="step_up_proof")
        if has_code or not (isinstance(pw_proof, str) and pw_proof):
            with _helper_write_tx() as tx:
                if not _verify_step_up_proof_in_tx(tx, uid, step_up_proof):
                    raise Refused(401, "invalid MFA code", field="step_up_proof")
        with _helper_write_tx() as tx:
            _refund_helper_attempt(tx, attempt_id)
        fresh_by_proof = has_code
    if not fresh_by_proof:
        max_age = _root_op_max_age_s()
        if not _session_proof_fresh(row, max_age):
            raise _step_up_refused(max_age)


def _enterprise_factor_revoke(req: dict) -> dict:
    from ._auth_users import _resolve_enterprise_user_pg
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    is_self = bool(_CALLER.get("self_revoke"))
    cred_id = _text(req, "credential_id", 128, word=True)
    with _store().read.helper() as rtx:
        target = (_resolve_enterprise_user_pg(req, tx=rtx) if (req.get("user_id") or req.get("username"))
                  else _pg_get_user(row.user_id, tx=rtx))
        if target is None:
            raise Refused(404, "user not found")
        active_creds = _repos().credentials.list_meta(rtx, target.id, state="active")
        second_required = _repos().credentials.second_factor_required(rtx, target.id)
    uid = target.id
    target_cred = next((c for c in active_creds if c.id == cred_id), None)
    if target_cred is None:
        raise Refused(404, f"credential {cred_id!r} not found", field="credential_id")
    if target_cred.type == "password":
        raise Refused(400, "password credential cannot be revoked", code="factor_not_applicable", field="credential_id")
    remaining_second = [c for c in active_creds if c.type not in ("password", "recovery_codes") and c.id != cred_id]
    if is_self and second_required and not remaining_second:
        raise Refused(409, "cannot remove the last second factor while required by policy", code="last_factor_required")
    if is_self:
        _verify_self_revoke_step_up(row, uid, req)
    demo.stop()
    orphan_codes = [] if target_cred.type == "recovery_codes" or remaining_second else [
        c.id for c in active_creds if c.type == "recovery_codes"
    ]
    with _helper_write_tx() as tx:
        revoked = _repos().credentials.revoke_credential(tx, uid, cred_id)
        if revoked:
            for code_id in orphan_codes:
                _repos().credentials.revoke_credential(tx, uid, code_id)
            _repos().sessions.clear_seals(tx, user_id=uid)
            _delete_user_sessions_helper(tx, uid, except_session_id=row.session_id if is_self else None)
            tx.event("auth.factor_revoked", {"type": "hub", "id": uid, "name": target.username},
                     _caller_actor(), {"target": target.username, "credential_id": cred_id, "type": target_cred.type})
    return {"revoked": bool(revoked)}
