"""Enterprise user CRUD, MFA reset, enrolment codes, LDAP claim, and password change."""

from __future__ import annotations

import hmac
import secrets

from spoolwarden import demo

from . import _auth_crypto
from ._access_floors import _FRESH_PROOF_OPS, _root_op_max_age_s, _session_proof_fresh, _step_up_refused
from ._auth_crypto import (
    _hash_password_phc,
    _refund_helper_attempt,
    _reserve_helper_attempt,
    _session_check_limit,
    _verify_password_phc,
)
from ._auth_enrol import _verify_step_up_proof_in_tx
from .access import SEAL_MIN_AAL
from .ops_enterprise_policy import _cred_meta_dict, _hub_list_filter, _user_rec_dict
from .ops_enterprise_secrets import _delegated_caller
from .protocol import Refused, _text
from .tx import (
    _CALLER,
    _caller_actor,
    _delete_user_sessions_helper,
    _emit_code_used,
    _helper_write_tx,
    _is_builtin_administrator,
    _pg_admins_local_only,
    _pg_get_toggles,
    _pg_get_user,
    _pg_get_user_by_username,
    _pg_has_second_factor,
    _pg_load_policy,
    _pg_setup_code_fallback_effective,
    _repos,
    _store,
    _validate_helper_session,
)

_ENROL_CODE_TTL_S = 900


def _resolve_enterprise_user_pg(req: dict, tx=None):
    uid = req.get("user_id")
    if isinstance(uid, str) and uid.strip():
        found = _pg_get_user(uid.strip(), tx=tx)
        if found is None:
            raise Refused(404, f"user {uid.strip()!r} not found", field="user_id")
        return found
    uname = req.get("username")
    if isinstance(uname, str) and uname.strip():
        found = _pg_get_user_by_username(uname.strip(), tx=tx)
        if found is None:
            raise Refused(404, f"user {uname.strip()!r} not found", field="username")
        return found
    raise Refused(400, "user_id or username is required", field="user_id")


def _configured_issuer_for(pol: dict, source: str) -> str:
    from spoolwarden.enterprise import ldap_auth
    if source == "ldap":
        return ldap_auth.server_identity(pol.get("ldap") or {})
    if source == "saml":
        return str((pol.get("saml") or {}).get("idp_entity_id") or "").strip()
    if source == "oidc":
        return str((pol.get("oidc") or {}).get("issuer_url") or "").strip().rstrip("/")
    return ""


def _split_external_id(source: str, external_id: str, pol: dict) -> tuple[str, str]:
    from spoolwarden.enterprise import users as ent_users
    raw = (external_id or "").strip()
    subj = ent_users.federated_subject({"source": source, "external_id": raw})
    if raw and subj and subj != raw:
        iss = raw[: len(raw) - len(subj) - 1].strip()
        if iss and subj.strip():
            return iss, subj.strip()
    issuer = _configured_issuer_for(pol, source)
    if source in ("saml", "oidc") and raw and not issuer:
        raise Refused(400, f"no {source} issuer is configured for external_id", field="external_id")
    return issuer or source, raw


def _leaves_no_admin_who_signs_in(tx, user_id: str, *, locked: bool = False) -> bool:
    from spoolwarden.enterprise import policy
    if not locked:
        _repos().users.lock_active_builtin_admins(tx)
    accounts = [_user_rec_dict(u) for u in _repos().users.list_users(tx, include_inactive=False)]
    return policy.leaves_no_admin_who_signs_in(_pg_get_toggles(tx), accounts, user_id)


def _assert_keeps_an_admin_who_signs_in(tx, user_id: str, takes_builtin: bool, refusal: str) -> None:
    users_repo = _repos().users
    users_repo.lock_active_builtin_admins(tx)
    held = users_repo.lock_for_share(tx, [user_id]).get(user_id)
    if held is None:
        raise Refused(404, f"user {user_id!r} not found", field="user_id")
    cur_role, cur_active = held
    if cur_active and _is_builtin_administrator(cur_role) and takes_builtin \
            and _leaves_no_admin_who_signs_in(tx, user_id, locked=True):
        raise Refused(400, refusal)


def _caller_session_or_none(asked) -> str | None:
    own = _CALLER.get("session_id")
    return asked if isinstance(asked, str) and asked and own and hmac.compare_digest(asked, own) else None


def _disable_owned_service_accounts_helper(tx, user_id: str, username: str = "") -> None:
    sa_repo = _repos().service_accounts
    uname = username.strip().lower()
    for sa in sa_repo.list_accounts(tx):
        if not sa.active:
            continue
        if sa.owner_id == user_id:
            sa_repo.disable_as_helper(tx, sa.id, reason="owner_removed")
        elif not sa.owner_id and uname:
            cb = (sa.created_by or "").strip().lower()
            if cb == f"user:{uname}" or (cb == uname and cb != "cli"):
                sa_repo.disable_as_helper(tx, sa.id, reason="owner_removed")


def _user_create(req: dict) -> dict:
    username = _text(req, "username", 128, word=True)
    pw = req.get("password")
    if pw is not None and not isinstance(pw, str):
        raise Refused(400, "password must be a string", field="password")
    source, role_id = req.get("source") or "local", req.get("role") or "viewer"
    with _store().read.helper() as rtx:
        pol, admins_local = _pg_load_policy(rtx), _pg_admins_local_only(rtx)
        role_rec = _repos().roles.get_role(rtx, role_id)
    if role_rec is None:
        raise Refused(400, f"unknown role {role_id!r}", field="role")
    if admins_local and source != "local" and role_rec.admin_class:
        raise Refused(403, f"admins_local_only is enabled: non-local account {username!r} cannot hold "
                           f"administrator-class role {role_id!r}", code="admins_local_only", field="role")
    active = req.get("active") if "active" in req else req.get("enabled")
    phc, issuer, subject = "", "", ""
    if source == "local":
        if not isinstance(pw, str) or not pw:
            raise Refused(400, "password is required for local accounts", field="password")
        _auth_crypto._validate_new_password(pw, pol)
        phc = _hash_password_phc(pw)
    else:
        issuer, subject = _split_external_id(source, req.get("external_id") or "", pol)
    delegated = _delegated_caller() and source == "local"
    with _helper_write_tx() as tx:
        if source == "local":
            rec = _repos().users.create_local(
                tx, username=username, display_name=req.get("display_name") or "", email=req.get("email") or "",
                role_id=role_id, phc=phc, must_change_password=req.get("must_change_password") is True or delegated,
                active=active is not False,
            )
        else:
            rec = _repos().users.create_external(
                tx, source=source, issuer=issuer, subject=subject or username, username=username,
                display_name=req.get("display_name") or "", email=req.get("email") or "",
                role_id=role_id, active=active is not False,
            )
        tx.event("enterprise.user_changed", {"type": "hub", "id": rec.id, "name": rec.username}, _caller_actor(),
                 {"target": rec.username, "action": "created", "role": rec.role_id,
                  **({"delegated": "1"} if delegated else {})})
    return {"user": _user_rec_dict(rec)}


def _user_update(req: dict, target, admins_local: bool, new_role_rec) -> dict:
    uid, active, new_role = target.id, (req.get("active") if "active" in req else req.get("enabled")), req.get("role")
    if new_role is not None and new_role_rec is None:
        raise Refused(400, f"unknown role {new_role!r}", field="role")
    eff_admin = new_role_rec.admin_class if new_role_rec is not None else target.admin_class
    eff_role = new_role if new_role is not None else target.role_id
    eff_active = target.active if active is None else bool(active)
    if admins_local and target.source != "local" and eff_admin and eff_active:
        raise Refused(403, f"admins_local_only is enabled: non-local account {target.username!r} cannot hold "
                           f"administrator-class role {eff_role!r}", code="admins_local_only", field="role")
    if _delegated_caller() and target.source == "local" and req.get("must_change_password") is False:
        raise Refused(403, "only the built-in administrator may clear must_change_password", field="must_change_password")
    disabled_by = (_CALLER.get("username") or _CALLER.get("user_id") or "root") if active is False else None
    with _helper_write_tx() as tx:
        if active is False or new_role is not None:
            _assert_keeps_an_admin_who_signs_in(
                tx, uid, active is False or not _is_builtin_administrator(new_role),
                "cannot disable or demote the last active built-in administrator who can sign in")
        rec = _repos().users.update_user(
            tx, uid, display_name=req.get("display_name"), email=req.get("email"), role_id=new_role,
            active=active, must_change_password=req.get("must_change_password"), disabled_by=disabled_by,
        )
        if active is False:
            _repos().sessions.clear_seals(tx, user_id=uid)
            _disable_owned_service_accounts_helper(tx, uid, target.username)
        if active is False or (new_role is not None and new_role != target.role_id):
            _delete_user_sessions_helper(tx, uid)
        tx.event("enterprise.user_changed", {"type": "hub", "id": rec.id, "name": rec.username},
                 _caller_actor(), {"target": rec.username, "action": "updated", "role": rec.role_id})
        has_2fa = _pg_has_second_factor(uid, tx=tx)
    return {"user": _user_rec_dict(rec, mfa_enrolled=has_2fa)}


def _user_delete(target) -> dict:
    uid = target.id
    with _helper_write_tx() as tx:
        _assert_keeps_an_admin_who_signs_in(tx, uid, True, "cannot delete the last active built-in administrator who can sign in")
        _disable_owned_service_accounts_helper(tx, uid, target.username)
        _repos().sessions.clear_seals(tx, user_id=uid)
        _delete_user_sessions_helper(tx, uid)
        _repos().users.delete_user(tx, uid)
        tx.event("enterprise.user_changed", {"type": "hub", "id": uid, "name": target.username},
                 _caller_actor(), {"target": target.username, "action": "deleted", "role": target.role_id})
    return {}


def _user_set_password(req: dict, target, pol: dict) -> dict:
    from spoolwarden.enterprise import users as ent_users
    uid = target.id
    if target.source != "local":
        raise Refused(400, "cannot set a local password for an external account", field="user_id")
    pw = req.get("password")
    if not isinstance(pw, str) or not pw:
        raise Refused(400, "password is required", field="password")
    history_keep = int((pol.get("password") or {}).get("history_count", 5))
    with _store().read.helper() as rtx:
        history_phcs = _repos().credentials.get_password_history(rtx, uid, limit=max(history_keep, 1)) if history_keep > 0 else []
    _auth_crypto._validate_new_password(pw, pol, history_phcs=history_phcs)
    new_phc = _hash_password_phc(pw)
    keep_session_id = _caller_session_or_none(req.get("keep_session_id"))
    delegated = _delegated_caller()
    with _helper_write_tx() as tx:
        _repos().credentials.set_password(tx, uid, new_phc, history_keep=history_keep, clear_must_change=not delegated)
        if delegated:
            _repos().users.update_user(tx, uid, must_change_password=True)
        _repos().sessions.clear_seals(tx, user_id=uid)
        _delete_user_sessions_helper(tx, uid, except_session_id=keep_session_id)
        ent_users.clear_account_lockout(uid, tx=tx)
        tx.event("enterprise.user_changed", {"type": "hub", "id": uid, "name": target.username},
                 _caller_actor(), {"target": target.username, "action": "password_reset", "role": target.role_id})
    return {}


def _enterprise_user_op(req: dict) -> dict:
    from spoolwarden.enterprise.store import errors as store_errors
    action = _text(req, "action", 32, word=True)
    if action not in ("list", "list_credentials", "create", "update", "delete", "set_password"):
        raise Refused(400, f"unknown user action {action!r}", field="action")
    if action == "list":
        with _store().read.helper() as tx:
            rows = _repos().users.list_users(tx)
            visible = _hub_list_filter(tx)
            if visible is not None:
                rows = [u for u in rows if visible(u.id, u.role_id)]
            return {"users": [_user_rec_dict(u, mfa_enrolled=_pg_has_second_factor(u.id, tx=tx)) for u in rows]}
    if action == "list_credentials":
        with _store().read.helper() as rtx:
            target = _resolve_enterprise_user_pg(req, tx=rtx)
            visible = _hub_list_filter(rtx)
            if visible is not None and not visible(target.id, target.role_id):
                raise Refused(403, "cannot view credentials for this user")
            creds = _repos().credentials.list_meta(rtx, target.id, state="active")
            wa_by_id = {
                w.credential_id: w
                for w in _repos().credentials.list_webauthn_credentials(rtx, target.id, active_only=True)
            }
            out: list[dict] = []
            for c in creds:
                item = _cred_meta_dict(c)
                w = wa_by_id.get(c.id)
                if w is not None:
                    item["rp_id"] = w.rp_id
                    item["backup_eligible"] = bool(w.backup_eligible)
                    item["backup_state"] = bool(w.backup_state)
                    item["uv"] = bool(w.uv)
                    item["transports"] = list(w.transports or ())
                out.append(item)
            return {"credentials": out}
    demo.stop()
    try:
        if action == "create":
            return _user_create(req)
        with _store().read.helper() as rtx:
            target = _resolve_enterprise_user_pg(req, tx=rtx)
            pol, admins_local = _pg_load_policy(rtx), _pg_admins_local_only(rtx)
            new_role_rec = _repos().roles.get_role(rtx, req["role"]) if req.get("role") is not None else None
        if action == "update":
            return _user_update(req, target, admins_local, new_role_rec)
        if action == "delete":
            return _user_delete(target)
        return _user_set_password(req, target, pol)
    except Refused:
        raise
    except store_errors.ConstraintViolation as e:
        if action == "create" and e.sqlstate == "23505":
            raise _account_exists(req, e.constraint) from e
        raise Refused(400, str(e)) from e
    except (ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e


def _account_exists(req: dict, constraint: str) -> Refused:
    """The typed conflict for a new account that is already there (no database text): the username taken, or the
    directory identity already holding an account."""
    local = (req.get("source") or "local") == "local"
    if constraint == "app_user_username_key_uq" or (local and constraint != "app_user_federated_uq"):
        return Refused(409, f"a user named {str(req.get('username') or '')!r} already exists", field="username",
                       code="username_taken")
    return Refused(409, "an account for this identity already exists", code="account_exists")


def _enterprise_mfa_reset(req: dict) -> dict:
    from spoolwarden.enterprise import users as ent_users
    with _store().read.helper() as rtx:
        target = _resolve_enterprise_user_pg(req, tx=rtx)
    uid = target.id
    demo.stop()
    with _helper_write_tx() as tx:
        _repos().credentials.clear_second_factors(tx, uid)
        _repos().sessions.clear_seals(tx, user_id=uid)
        _delete_user_sessions_helper(tx, uid)
        ent_users.clear_account_lockout(uid, tx=tx)
        tx.event("enterprise.user_changed", {"type": "hub", "id": uid, "name": target.username},
                 _caller_actor(), {"target": target.username, "action": "mfa_reset", "role": target.role_id})
    return {"user": _user_rec_dict(target, mfa_enrolled=False)}


def _enterprise_enrol_code_issue(req: dict) -> dict:
    from spoolwarden.enterprise import mfa
    with _store().read.helper() as rtx:
        target = _resolve_enterprise_user_pg(req, tx=rtx)
    if target.source != "local":
        raise Refused(400, "MFA of an SSO account is handled by its identity provider", field="user_id")
    raw = secrets.token_hex(8).upper()
    code = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:]}"
    issued_by = _CALLER.get("username") or _CALLER.get("user_id") or "root"
    with _helper_write_tx() as tx:
        expires_at = _repos().credentials.issue_enrol_code(tx, target.id, mfa._hash_recovery_code(code), issued_by, ttl_s=_ENROL_CODE_TTL_S)
        tx.event("enterprise.user_changed", {"type": "hub", "id": target.id, "name": target.username}, _caller_actor(),
                 {"target": target.username, "action": "mfa_enrol_code_issued", "role": target.role_id,
                  **({"delegated": "1"} if _delegated_caller() else {})})
    return {"enrol_code": code, "expires_at": int(expires_at.timestamp()), "ttl_s": _ENROL_CODE_TTL_S}


def _enterprise_ldap_claim(req: dict) -> dict:
    from spoolwarden.enterprise import ldap_auth
    old_host = _text(req, "old_host", 512)
    old_issuer = ldap_auth.server_identity({"url": old_host if "://" in old_host else f"ldap://{old_host}"})
    if not old_issuer:
        raise Refused(400, "Name the old directory host", field="old_host")
    with _store().read.helper() as rtx:
        pol = _pg_load_policy(rtx)
    new_issuer = ldap_auth.server_identity(pol.get("ldap") or {})
    if not new_issuer:
        raise Refused(400, "No LDAP server is configured", field="old_host")
    if old_issuer == new_issuer:
        raise Refused(400, "The old host is the directory configured now", field="old_host")
    demo.stop()
    with _helper_write_tx() as tx:
        claimed_ids = _repos().users.claim_ldap_issuer(tx, old_issuer, new_issuer)
        for uid in claimed_ids:
            tx.event("enterprise.user_changed", {"type": "hub", "id": uid}, _caller_actor(),
                     {"target": uid, "action": "ldap_claimed", "role": ""})
    return {"claimed_ids": list(claimed_ids)}


def _enterprise_change_password(req: dict) -> dict:
    from .access import _check_code
    with _store().read.helper() as rtx:
        target, pol = _resolve_enterprise_user_pg(req, tx=rtx), _pg_load_policy(rtx)
    uid = target.id
    if target.source != "local":
        raise Refused(400, "password change is only supported for local accounts", field="user_id")
    ent_tok, row, need_factor_proof = req.get("enterprise_session"), None, False
    if isinstance(ent_tok, str) and ent_tok.strip():
        row = _validate_helper_session(ent_tok.strip(), renew_seal=False)
        if row is None or row.user_id != uid:
            raise Refused(403, "valid enterprise session required for password change")
        if (row.sealed or _pg_has_second_factor(uid)) and "enterprise_change_password" in _FRESH_PROOF_OPS:
            max_age = _root_op_max_age_s()
            if not _session_proof_fresh(row, max_age):
                if not isinstance(req.get("step_up_proof"), dict):
                    raise _step_up_refused(max_age)
                need_factor_proof = True
    else:
        if not _pg_setup_code_fallback_effective():
            raise Refused(401, "enterprise session required")
        _check_code(req.get("code"), req.get("client"))
        _emit_code_used("enterprise_change_password", req, reason="code_only")
    current_pw = req.get("current_password")
    if not isinstance(current_pw, str) or not current_pw:
        raise Refused(400, "current_password is required", field="current_password")
    new_pw = req.get("new_password") if req.get("new_password") is not None else req.get("password")
    if not isinstance(new_pw, str) or not new_pw:
        raise Refused(400, "new_password is required", field="new_password")
    asked, own_id = req.get("keep_session_id"), (row.session_id if row is not None else "")
    keep_sid = asked if own_id and isinstance(asked, str) and hmac.compare_digest(asked, own_id) else None
    demo.stop()
    attempt_id = _reserve_helper_attempt(uid, _session_check_limit(pol))
    history_keep = int((pol.get("password") or {}).get("history_count", 5))
    with _store().read.helper() as rtx:
        pw_row = _repos().credentials.get_password_phc(rtx, uid)
        history_phcs = _repos().credentials.get_password_history(rtx, uid, limit=max(history_keep, 1)) if history_keep > 0 else []
    if pw_row is None or not _verify_password_phc(current_pw, pw_row[1])[0]:
        raise Refused(401, "current password is incorrect", field="current_password")
    _auth_crypto._validate_new_password(new_pw, pol, history_phcs=history_phcs)
    new_phc = _hash_password_phc(new_pw)
    actor = {"type": "user", "id": uid, "name": target.username} if row is not None else {"type": "page"}
    with _helper_write_tx() as tx:
        if need_factor_proof and not _verify_step_up_proof_in_tx(tx, uid, req.get("step_up_proof")):
            raise _step_up_refused(_root_op_max_age_s())
        _refund_helper_attempt(tx, attempt_id)
        new_pw_cid = _repos().credentials.set_password(tx, uid, new_phc, history_keep=history_keep, clear_must_change=True)
        _repos().sessions.clear_seals(tx, user_id=uid)
        _delete_user_sessions_helper(tx, uid, except_session_id=keep_sid)
        if keep_sid and row is not None and row.sealed and row.kind == "browser" and row.aal >= SEAL_MIN_AAL:
            active_second = [c.id for c in _repos().credentials.list_meta(tx, uid, state="active") if c.type != "password"]
            if active_second:
                _repos().sessions.step_up_local(
                    tx, session_id=row.session_id, new_aal=row.aal, new_amr=row.amr,
                    new_phishing_resistant=row.phishing_resistant, auth_time=row.auth_time,
                    added_credential_ids=(new_pw_cid, *active_second),
                )
        tx.event("enterprise.user_changed", {"type": "hub", "id": uid, "name": target.username},
                 actor, {"target": target.username, "action": "password_changed", "role": target.role_id})
    return {}


def _enterprise_sessions_revoke_all(req: dict) -> dict:
    demo.stop()
    with _helper_write_tx() as tx:
        dropped = _repos().sessions.clear_seals(tx, all_seals=True)
        revoked = _repos().sessions.revoke_all(tx)
    return {"dropped": dropped, "revoked": revoked}
