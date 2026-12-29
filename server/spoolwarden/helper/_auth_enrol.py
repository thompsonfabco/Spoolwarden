"""Local second-factor enrolment, revocation, and step-up proof helpers."""

from __future__ import annotations

from spoolwarden import demo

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
from ._auth_factors import _helper_account_ref, _helper_client_ctx, _helper_pending, _helper_provider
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
    _validate_helper_session,
)

_ENROL_PENDING_TTL_S = 600
_ENROL_CONFIRM_MAX_FAILS = 5


def _verify_step_up_proof_in_tx(tx, user_id: str, step_up_proof: dict | None) -> bool:
    from spoolwarden.enterprise import mfa
    if not isinstance(step_up_proof, dict):
        return False
    pid = str(step_up_proof.get("provider") or "").strip().lower()
    if pid and step_up_proof.get("challenge_id") and step_up_proof.get("credential"):
        try:
            prov = _helper_provider(pid)
        except Refused:
            return False
        if not hasattr(prov, "helper_verify"):
            return False
        user = _repos().users.get_by_id(tx, user_id)
        if user is None or not user.active or user.source != "local":
            return False
        account = _helper_account_ref(tx, user)
        pol = _pg_load_policy(tx)
        client = _helper_client_ctx({})
        if getattr(getattr(prov, "ui", None), "challenge_first", False):
            raw_pref = str(step_up_proof.get("pending_ref") or "").strip()
            if not raw_pref:
                raise Refused(401, "pending_ref is required", code="invalid_pending_ref")
            pend = _helper_pending(raw_pref, user_id, client)
        else:
            pend = _helper_pending("step-up:" + user_id, user_id, client)
        try:
            res = prov.helper_verify(pend, account, step_up_proof, pol, client, purpose="webauthn_step_up")
        except Exception:  # noqa: BLE001
            return False
        return bool(getattr(res, "verified_by", "") == "helper" and (not res.account_id or res.account_id == user_id))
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


def _enrol_state(tx, req, caller, prov):
    uid = caller.user_id
    repos = _repos()
    repos.users.lock_credentials(tx, uid)
    row = _validate_helper_session(req.get("enterprise_session"))
    if row is None or row.user_id != uid or row.session_id != caller.session_id:
        raise Refused(401, "enterprise session required")
    user = repos.users.get_by_id(tx, uid)
    if user is None or not user.active or user.source != "local":
        raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
    if "enrol_phr" in (row.restrictions or ()) and not getattr(prov, "phishing_resistant", False):
        raise Refused(403, "a phishing-resistant factor must be enrolled first", code="phr_enroll_required")
    factors = frozenset(c.id for c in repos.credentials.list_meta(tx, uid, state="active")
                        if c.type not in ("password", "recovery_codes"))
    return row, user, factors, _pg_load_policy(tx)


def _enrol_needs_code(tx, req, row, factors, challenge):
    from spoolwarden.enterprise import mfa
    if not factors:
        return getattr(mfa, "FIRST_ENROL_NEEDS_CODE", True)
    if challenge and "enrol_phr" in (row.restrictions or ()):
        return not row.phishing_resistant and not _verify_step_up_proof_in_tx(tx, row.user_id, req.get("step_up_proof"))
    if challenge and int(row.aal) >= 2 and _session_proof_fresh(row, _root_op_max_age_s()):
        return False
    if not _verify_step_up_proof_in_tx(tx, row.user_id, req.get("step_up_proof")):
        raise Refused(403, "current MFA code is required to re-enroll", field="step_up_proof")
    return False


def _enterprise_factor_enrol_begin(req: dict) -> dict:
    from spoolwarden.enterprise import mfa
    caller = _CALLER.get("row")
    if caller is None:
        raise Refused(401, "enterprise session required")
    uid = _text(req, "user_id", 128, word=True) if req.get("user_id") else caller.user_id
    if uid != caller.user_id:
        raise Refused(403, "valid enterprise session required for factor enrolment")
    provider = (req.get("provider") or "").strip().lower()
    prov = _helper_provider(provider)
    roles = frozenset(getattr(prov, "roles", ()) or ())
    if getattr(prov, "credential_type", None) is None or "second" not in roles:
        raise Refused(400, f"provider {provider!r} does not support enrolment", code="factor_not_applicable", field="provider")
    if "enrol_phr" in (caller.restrictions or ()) and not getattr(prov, "phishing_resistant", False):
        raise Refused(403, "a phishing-resistant factor must be enrolled first", code="phr_enroll_required")
    name = str(req.get("name") or "").strip()[:64]
    with _store().read.helper() as rtx:
        user = _repos().users.get_by_id(rtx, uid)
        if user is None or not user.active or user.source != "local":
            raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
        pol = _pg_load_policy(rtx)
    demo.stop()
    attempt_id = _reserve_helper_attempt(uid, _session_check_limit(pol))
    challenge = hasattr(prov, "helper_enrol_begin")

    def start(tx, user, pol):
        _refund_helper_attempt(tx, attempt_id)
        if challenge:
            ch = prov.helper_enrol_begin(tx, user, pol)
            expiry = float(ch.expires_at.timestamp()) if hasattr(ch.expires_at, "timestamp") else ch.expires_at
            return {"provider": prov.id, "credential_id": ch.credential_id, "data": dict(ch.data or {}), "expires_at": expiry}
        secret = mfa.generate_totp_secret()
        credential_id, expires_at = _repos().credentials.begin_pending_totp(
            tx, uid, lambda cid: _seal_totp_seed(uid, secret, cid), name=name, ttl_s=_ENROL_PENDING_TTL_S,
        )
        return secret, credential_id, expires_at

    # Commit a valid one-use code independently. Step-up proofs stay atomic with the factor write.
    with _helper_write_tx() as tx:
        row, user, factors, pol = _enrol_state(tx, req, caller, prov)
        needs_code = _enrol_needs_code(tx, req, row, factors, challenge)
        if needs_code:
            enrol_code = str(req.get("enrol_code") or "").strip()
            if not enrol_code:
                raise Refused(403, "an enrolment code from an administrator is required",
                              field="enrol_code", code="enrol_code_required")
            stored_hash = _repos().credentials.consume_enrol_code(tx, uid)
            if not stored_hash or not _verify_enrol_code_hash(enrol_code, stored_hash):
                raise Refused(403, "invalid or expired enrolment code", field="enrol_code", code="invalid_enrol_code")
        else:
            result = start(tx, user, pol)
    if needs_code:
        with _helper_write_tx() as tx:
            current, user, active, policy = _enrol_state(tx, req, caller, prov)
            if (active != factors or current.restrictions != row.restrictions or current.role_id != row.role_id
                    or current.policy_version != row.policy_version or policy != pol):
                raise Refused(403, "enrolment requirements changed, start again")
            result = start(tx, user, policy)
    if challenge:
        return result
    secret, credential_id, expires_at = result
    uri = mfa.provisioning_uri(secret, user.username)
    return {"credential_id": credential_id,
            "data": {"secret": secret, "uri": uri, "qr_svg": mfa.qr_svg(uri),
                     "recovery_codes": _derive_recovery_codes(uid, credential_id)},
            "expires_at": float(expires_at.timestamp())}


def _confirm_totp_in_tx(tx, uid: str, user, asked_cid: str | None, code: str, row, attempt_id: int, fails: int):
    from spoolwarden.enterprise import mfa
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
    from spoolwarden.enterprise import mfa
    from spoolwarden.enterprise.auth.helper_client import HelperRefused
    row = _CALLER.get("row")
    if row is None:
        raise Refused(401, "enterprise session required")
    uid = _text(req, "user_id", 128, word=True) if req.get("user_id") else row.user_id
    if uid != row.user_id:
        raise Refused(403, "valid enterprise session required for factor enrolment")
    provider = (req.get("provider") or "").strip().lower()
    prov = _helper_provider(provider)
    roles = frozenset(getattr(prov, "roles", ()) or ())
    if getattr(prov, "credential_type", None) is None or "second" not in roles:
        raise Refused(400, f"provider {provider!r} does not support enrolment", code="factor_not_applicable", field="provider")
    if "enrol_phr" in (getattr(row, "restrictions", ()) or ()) and not getattr(prov, "phishing_resistant", False):
        raise Refused(403, "a phishing-resistant factor must be enrolled first", code="phr_enroll_required")
    proof = req.get("proof")
    if not isinstance(proof, dict):
        raise Refused(400, "proof must be an object", field="proof")
    if hasattr(prov, "helper_enrol_finish"):
        with _store().read.helper() as rtx:
            user = _repos().users.get_by_id(rtx, uid)
            if user is None or not user.active or user.source != "local":
                raise Refused(403, "MFA for this account is handled by its identity provider", code="mfa_handled_by_idp")
            pol = _pg_load_policy(rtx)
        demo.stop()
        attempt_id, _fails = _reserve_helper_attempt_counted(uid)
        # single-use challenge: spent in its own transaction before the registration is checked (a refusal rolls this
        # request's transaction back, and must not give the challenge back)
        finish_kw = {"challenge": prov.helper_enrol_take_challenge(proof)} if hasattr(prov, "helper_enrol_take_challenge") else {}
        with _helper_write_tx() as tx:
            try:
                meta = prov.helper_enrol_finish(tx, user, proof, pol, **finish_kw)
            except HelperRefused as exc:
                raise Refused(exc.status, exc.error or str(exc), code=exc.code) from None
            _refund_helper_attempt(tx, attempt_id)
            plain_recovery = _derive_recovery_codes(uid, meta.id)
            recovery_hashes = [mfa._hash_recovery_code(c) for c in plain_recovery]
            created_recovery = _repos().credentials.ensure_recovery_codes_if_missing(tx, uid, recovery_hashes)
            _repos().sessions.clear_seals(tx, user_id=uid)
            revoked_others = _delete_user_sessions_helper(tx, uid, except_session_id=row.session_id)
            pw_row = _repos().credentials.get_password_phc(tx, uid)
            added = tuple(dict.fromkeys(([pw_row[0]] if pw_row is not None else []) + [meta.id]))
            new_amr = tuple(dict.fromkeys((*row.amr, *(["hwk"] if prov.phishing_resistant else []))))
            _repos().sessions.step_up_local(
                tx,
                session_id=row.session_id,
                new_aal=max(int(row.aal), 2),
                new_amr=new_amr,
                new_phishing_resistant=bool(row.phishing_resistant or prov.phishing_resistant),
                auth_time=max(row.auth_time, _utc_now()),
                added_credential_ids=added,
            )
            tx.event(
                "auth.factor_enrolled",
                {"type": "hub", "id": user.username},
                {"type": "user", "id": user.id, "name": user.username},
                {
                    "username": user.username,
                    "method": prov.id,
                    "provider": prov.id,
                    "credential_id": meta.id,
                    "name": meta.name,
                },
            )
        out = {"credential": _cred_meta_dict(meta), "revoked_others": int(revoked_others)}
        if created_recovery:
            out["recovery_codes"] = plain_recovery
        return out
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
        has_challenge_proof = bool(
            proof_map.get("provider") and proof_map.get("challenge_id") and proof_map.get("credential")
        )
        attempt_id = _reserve_helper_attempt(uid)
        if isinstance(pw_proof, str) and pw_proof:
            with _store().read.helper() as rtx:
                pw_row = _repos().credentials.get_password_phc(rtx, uid)
            if pw_row is None or not _verify_password_phc(pw_proof, pw_row[1])[0]:
                raise Refused(401, "password is incorrect", field="step_up_proof")
        if has_code or has_challenge_proof or not (isinstance(pw_proof, str) and pw_proof):
            with _helper_write_tx() as tx:
                if not _verify_step_up_proof_in_tx(tx, uid, step_up_proof):
                    raise Refused(401, "invalid MFA code", field="step_up_proof")
        with _helper_write_tx() as tx:
            _refund_helper_attempt(tx, attempt_id)
        fresh_by_proof = has_code or has_challenge_proof
    if not fresh_by_proof:
        max_age = _root_op_max_age_s()
        if not _session_proof_fresh(row, max_age):
            raise _step_up_refused(max_age)


def _last_factor_refusal(active_creds: list, target_cred, cred_id: str, second_required: bool,
                         require_phr: bool, phr_types: set) -> Refused | None:
    """The 409 for a self-revocation that would leave a required second (or phishing-resistant) factor missing, judged
    on `active_creds`, else None."""
    remaining_second = [c for c in active_creds if c.type not in ("password", "recovery_codes") and c.id != cred_id]
    if second_required and not remaining_second:
        return Refused(409, "cannot remove the last second factor while required by policy", code="last_factor_required")
    if require_phr and target_cred.type in phr_types:
        if not [c for c in active_creds if c.type in phr_types and c.id != cred_id]:
            return Refused(409, "cannot remove the last phishing-resistant factor while required by policy",
                           code="last_factor_required")
    return None


def _enterprise_factor_revoke(req: dict) -> dict:
    from spoolwarden.enterprise.auth import policy_eval, registry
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
        pol = _pg_load_policy(rtx)
        require_phr = policy_eval._require_phishing_resistant(_helper_account_ref(rtx, target), pol)
    uid = target.id
    target_cred = next((c for c in active_creds if c.id == cred_id), None)
    if target_cred is None:
        raise Refused(404, f"credential {cred_id!r} not found", field="credential_id")
    if target_cred.type == "password":
        raise Refused(400, "password credential cannot be revoked", code="factor_not_applicable", field="credential_id")
    registry.ensure_builtins_loaded()
    phr_types = {
        p.credential_type
        for p in registry.all_providers()
        if p.phishing_resistant and p.credential_type is not None
    }
    if is_self and (refusal := _last_factor_refusal(active_creds, target_cred, cred_id, second_required,
                                                     require_phr, phr_types)) is not None:
        raise refusal
    if is_self:
        _verify_self_revoke_step_up(row, uid, req)
    demo.stop()
    with _helper_write_tx() as tx:
        # the checks above ran on a read: two requests that passed them together would each remove one of two factors.
        # The account row is locked, so the second waits for the first to commit and is judged on what is left.
        _repos().users.lock_credentials(tx, uid)
        if is_self:
            active_creds = _repos().credentials.list_meta(tx, uid, state="active")
            if (refusal := _last_factor_refusal(active_creds, target_cred, cred_id,
                                                _repos().credentials.second_factor_required(tx, uid),
                                                require_phr, phr_types)) is not None:
                raise refusal
        remaining_second = [c for c in active_creds if c.type not in ("password", "recovery_codes") and c.id != cred_id]
        orphan_codes = [] if target_cred.type == "recovery_codes" or remaining_second else [
            c.id for c in active_creds if c.type == "recovery_codes"
        ]
        revoked = _repos().credentials.revoke_credential(tx, uid, cred_id)
        if revoked:
            for code_id in orphan_codes:
                _repos().credentials.revoke_credential(tx, uid, code_id)
            _repos().sessions.clear_seals(tx, user_id=uid)
            _delete_user_sessions_helper(tx, uid, except_session_id=row.session_id if is_self else None)
            tx.event("auth.factor_revoked", {"type": "hub", "id": uid, "name": target.username},
                     _caller_actor(), {"target": target.username, "credential_id": cred_id, "type": target_cred.type})
    return {"revoked": bool(revoked)}
