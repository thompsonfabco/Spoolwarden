"""RBAC, local/setup-code, and `core.hooks` authorization gate for the root helper."""

from __future__ import annotations

from datetime import datetime, timezone
import secrets

from spoolwarden import security_limits, setup_code, trusted
from spoolwarden.core.hooks import DefaultAuthorizationProvider, get_providers
from spoolwarden.core.plugins import AccessRule

from ._access_floors import (
    _ENTERPRISE_OP_PERMS,
    _JOB_PERMISSIONS,
    _RECHECK_OPS,
    SEAL_MIN_AAL,
    _arm_recheck,
    _drops_enterprise,
    _enterprise_subset_violation,
    _floor_refusal,
    job_read,
    job_starters,
    _fresh_or_code,
    _manage_floor_violation,
    _needs_admin_function_floor,
    _needs_fresh_proof,
    _own_account_violation,
    _pending_restore_carries_enterprise_db,
    _recheck_in_tx,
    _restore_zip_needs_builtin,
    _root_op_max_age_s,
    _row_principal,
    _session_proof_fresh,
    _step_up_options,
    _step_up_refused,
    _target_roles,
    OWN_ACCOUNT_CODE,
)
from . import tx as _tx
from .protocol import Refused
from .tx import (
    _break_glass_active,
    _emit_code_used,
    _helper_write_tx,
    _is_builtin_administrator,
    _is_enterprise_request,
    _pg_get_toggles,
    _pg_has_second_factor,
    _pg_load_policy,
    _pg_resolve_target_user_optional,
    _pg_role_allows,
    _pg_setup_code_fallback_effective,
    _repos,
    _sha256_bytes,
    _store,
    _touch_seal,
    _utc_now,
    _validate_helper_session,
)

WRONG = "wrong setup code"
TRUST_GONE = "this computer is no longer trusted: type the setup code"
TRUST_OFF = "trusted computers are turned off (Devices)"
TYPE_THE_CODE = "type the setup code: a trusted computer does not stand in for this"   # refusal of a trusted cookie
# what needs the typed setup code also while the code is not asked: a computer trusted without it would keep its access
# after the switch is on again (the operation that makes a new code belongs here too)
_TYPED_CODE_OPS = frozenset({"trust_add", "setup_code_new", "setup_code_use"})
REQUIRE_CODE_KEY = "security.require_code"    # the switch; turning it off needs the typed code like the operations above
LOCKED = ("too many wrong setup codes: wait 10 minutes (longer after many from everywhere), or make a new code "
          "at the Hub, which also lifts the lock: sudo spoolwarden setup-code --new")
NO_CODE = "no setup code is set on this Hub yet; make one at the Hub: sudo spoolwarden setup-code"
CONFIRM_CODE = "this change also needs the setup code (at the Hub: sudo spoolwarden setup-code)"
_CODE_GRANT_TTL_S = 60

_BREAK_GLASS_OPS = frozenset({
    "trust_add", "trust_enabled", "trust_revoke", "trust_revoke_all",
    "key_set", "key_remove", "passphrase_set",
    "restore_pin", "restore_password", "restore_forget", "inventory_file_upload", "inventory_source_probe",
    "inventory_api_clients", "setup_code_new", "setup_code_use",
})
# Operations that require a fresh setup code even when the session already grants access.
_CODE_ALWAYS_OPS = frozenset({"backup_password_set", "backup_password_remove", "backup_open", "backup_assurance",
                              "enterprise_sessions_revoke_all"})
_CODE_ALWAYS_JOBS = frozenset({"backup", "restore"})
_CODE_OUTSIDE_MAP_OPS = frozenset({"check", "trust_list", "trust_rename"})
_SELF_OPS = frozenset({
    "session_unseal",
    "session_seals_forget",
    "enterprise_pkce_create_local",
    "enterprise_factor_step_up",
    "enterprise_factor_enrol_begin",
    "enterprise_factor_enrol_confirm",
    "enterprise_factor_revoke",
})
_INVENTORY_JOBS = ("inventory_import_url", "inventory_import_file", "klipper_compat", "inventory_old_data_remove")  # the import, listener and old-data jobs: admin only on Enterprise
_FEATURE_JOBS = frozenset({"apply", "check", "library_rollback", "local_intake_plan", "local_intake_remove",
                           "local_intake_share", "corrections_send", "reader_setup", "port_change",
                           "inventory_import_url", "inventory_import_file", "klipper_compat",
                           "inventory_old_data_remove"})
_SECURITY_CRITICAL_TOGGLES = frozenset({
    "multiuser_login", "setup_code_fallback", "rbac", "local_accounts",
    "ldap_sso", "saml_sso", "oidc_sso", "scim_enabled",
    "mfa_enabled", "mfa_require_admins", "mfa_require_all_local",
    "siem_forwarding", "activity_audit", "allow_legacy_device_tokens",
    "mtls_enabled", "cert_management", "acme_enabled", "admins_local_only",
    "require_phishing_resistant_admins", "require_phishing_resistant_all_local",
})
_SECURITY_CRITICAL_SECTIONS = frozenset({
    "sessions", "password", "ldap", "saml", "oidc", "siem", "acme", "network", "devices", "step_up", "sso",
    "service_accounts", "webauthn",
})
# Operations reserved to the built-in administrator when Enterprise access is enabled.
_BUILTIN_ADMIN_OPS = frozenset({
    "enterprise_secret_set", "enterprise_saml_sp_key",
    "cert_upload", "cert_ca_bundle", "cert_csr", "cert_renew_self", "cert_acme_renew",
    "backup_password_set", "backup_password_remove", "backup_open", "backup_assurance",
    "enterprise_ldap_claim",
    "enterprise_sessions_revoke_all",
})


def _check_code(text, client) -> None:
    client = client if isinstance(client, str) else "?"
    tries = security_limits.code_tries()
    lock = setup_code.Lockout(setup_code.lockout_file(), max_fails=tries)
    ticket = lock.attempt(client)
    if ticket is None:
        _, again = lock.standing(client)
        raise Refused(429, LOCKED, field="code", **({"retry_at": setup_code.local_minute(again)} if again else {}))
    ok = setup_code.check(text)
    if ok is None:
        lock.release(ticket)
        raise Refused(503, NO_CODE)
    if not ok:
        left, again = lock.standing(client)
        raise Refused(403, WRONG, **({"tries_left": left} if tries else {}), field="code", **({"retry_at": setup_code.local_minute(again)} if again else {}))
    lock.release(ticket, ok=True)


def _has_admin_code_grant(grant_ref: str, client=None) -> bool:
    if not isinstance(grant_ref, str) or not grant_ref.strip():
        return False
    ref_hash = _sha256_bytes(grant_ref)
    with _store().read.helper() as tx:
        return _repos().sessions.code_grant_admin_level(
            tx, ref_hash, client if isinstance(client, str) else "?",
        ) is True


def _code_grant_admin_level(toggles: dict) -> bool:
    if not bool(toggles.get("multiuser_login")) or _pg_setup_code_fallback_effective(toggles):
        return True
    if bool(_tx._CALLER.get("sealed")) and _is_builtin_administrator(_tx._CALLER.get("role")):
        return True
    row = _tx._CALLER.get("row")
    return row is not None and _builtin_admin_code_suffices(row, toggles)


def _code_only_limits(op, req: dict) -> None:
    if op in (
        "enterprise_factor_revoke", "enterprise_factor_enrol_begin",
        "enterprise_factor_enrol_confirm", "enterprise_enrol_code_issue",
        "enterprise_pkce_create_local", "enterprise_factor_step_up",
    ):
        raise Refused(401, "enterprise session required")
    if op == "enterprise_mfa_reset" or (op == "enterprise_user_op" and req.get("action") == "set_password"):
        target = _pg_resolve_target_user_optional(req)
        if target is not None and _pg_has_second_factor(target.id):
            raise Refused(403, "the setup code cannot reset the second factor or the password of an account that "
                               "has one; sign in as an administrator, or at the Hub: sudo spoolwarden enterprise "
                               "reset-mfa / reset-password")


def _touches_builtin_administrator_role(op: str, req: dict) -> bool:
    def _is_admin_role_id(val) -> bool:
        return isinstance(val, str) and val.strip().lower() == "administrator"
    action = req.get("action")
    if op == "enterprise_user_op" and action in ("create", "update"):
        return _is_admin_role_id(req.get("role"))
    if op == "enterprise_service_account_op" and action == "create":
        return _is_admin_role_id(req.get("role"))
    if op == "enterprise_role_op" and action in ("create", "update", "delete"):
        return _is_admin_role_id(req.get("id") if req.get("id") is not None else req.get("role_id"))
    return False


def _enterprise_requires_admin(op: str, req: dict, toggles: dict | None = None) -> bool:
    if op == "session_seals_drop" and req.get("all") is True:
        return True
    if op == "job" and req.get("name") == "restore":
        return req.get("with_host_files") is True or _pending_restore_carries_enterprise_db(req)
    if op == "job" and req.get("name") in ("restore_host_files", *_INVENTORY_JOBS):
        return True
    if op in _BUILTIN_ADMIN_OPS:
        return True
    if op in ("module", "mode", "apply") and _drops_enterprise(op, req):
        return True
    if _touches_builtin_administrator_role(op, req):
        return True
    if op != "enterprise_policy_set":
        return False
    pol_arg = req.get("policy") if isinstance(req.get("policy"), dict) else {}
    if any((k in req and req[k] is not None) or (k in pol_arg and pol_arg[k] is not None)
           for k in _SECURITY_CRITICAL_SECTIONS):
        return True
    toggles_upd: dict = {}
    if isinstance(pol_arg.get("toggles"), dict):
        toggles_upd.update(pol_arg["toggles"])
    if isinstance(req.get("toggles"), dict):
        toggles_upd.update(req["toggles"])
    if not toggles_upd:
        return False
    cur_toggles = _pg_get_toggles() if toggles is None else toggles
    return any(
        k in _SECURITY_CRITICAL_TOGGLES
        and (v != bool(cur_toggles.get(k)) or (k == "rbac" and v is False) or (k == "setup_code_fallback" and v is True))
        for k, v in toggles_upd.items()
    )


def _builtin_admin_code_suffices(row, toggles: dict) -> bool:
    from spoolwarden.enterprise import policy
    if (row is None or row.restrictions or not _is_builtin_administrator(row.role_id)
            or row.auth_method != "local" or row.kind != "browser"):
        return False
    has_2fa = getattr(row, "has_second_factor", None)
    if has_2fa is None:
        uid = getattr(row, "user_id", None)
        if uid and _pg_has_second_factor(uid):
            return False
    elif bool(has_2fa):
        return False
    defaults = policy.DEFAULTS["toggles"]
    return not any(bool(toggles.get(k, defaults[k])) for k in ("mfa_require_admins", "mfa_require_all_local"))


def _admin_session(tok, toggles: dict | None = None) -> bool:
    from spoolwarden.enterprise.auth import policy_eval
    row = _validate_helper_session(tok, renew_seal=False)
    if row is None or row.restrictions or not _is_builtin_administrator(row.role_id):
        return False
    if not row.sealed and not _builtin_admin_code_suffices(row, _pg_get_toggles() if toggles is None else toggles):
        return False
    pol = _pg_load_policy()
    if not policy_eval.floor_ok(_row_principal(row), "admin_function", pol):
        raise Refused(403, _floor_refusal(pol, "admin_min_aal"))
    if row.sealed:
        _touch_seal(row.session_id)
    _tx._CALLER.update(
        user_id=row.user_id, username=row.username, role=row.role_id,
        session_id=row.session_id if row.sealed else "", sealed=row.sealed,
        admin_class=row.role_admin_class, row=row,
    )
    return True


def _set_caller(row, **extra) -> None:
    _tx._CALLER.update(
        user_id=row.user_id, username=row.username, role=row.role_id,
        session_id=row.session_id, sealed=row.sealed,
        admin_class=row.role_admin_class, row=row, **extra,
    )


def _access_self_op(op: str, req: dict, ent_tok, code, multiuser: bool, toggles: dict) -> bool:
    if op == "session_unseal":
        if isinstance(ent_tok, str) and ent_tok.strip():
            row = _validate_helper_session(ent_tok.strip(), renew_seal=False)
            if row is not None:
                _tx._CALLER.update(user_id=row.user_id, username=row.username, role=row.role_id,
                                   session_id=row.session_id, sealed=row.sealed, row=row)
                return True
        raise Refused(403, "only the session itself may drop its seal")
    if op == "session_seals_forget":
        ids = req.get("session_ids") or []
        if req.get("all") is not True and isinstance(ent_tok, str) and ent_tok.strip() and ids:
            row = _validate_helper_session(ent_tok.strip(), renew_seal=False)
            if row is not None and row.sealed and set(ids) == {row.session_id}:
                return True
        if not isinstance(code, str) or not code.strip() or code.startswith(trusted.PREFIX):
            raise Refused(403, "dropping another session's seal needs the setup code", field="code")
        confirmed = False
        if multiuser and not _pg_setup_code_fallback_effective(toggles):
            if not _admin_session(ent_tok, toggles):
                raise Refused(403, "dropping other sessions' seals needs the built-in administrator's session with "
                                   "the setup code")
            confirmed = True
        _check_code(code, req.get("client"))
        if multiuser:
            _emit_code_used(op, req, "confirm" if confirmed else "code_only")
        return True
    if op in ("enterprise_pkce_create_local", "enterprise_factor_step_up",
              "enterprise_factor_enrol_begin", "enterprise_factor_enrol_confirm"):
        row = _validate_helper_session(ent_tok, renew_seal=True)
        if row is None:
            raise Refused(401, "enterprise session required")
        _set_caller(row)
        return True
    if op == "enterprise_factor_revoke":
        return _access_factor_revoke(op, req, ent_tok, code, toggles)
    return False


def _access_factor_revoke(op: str, req: dict, ent_tok, code, toggles: dict) -> bool:
    if isinstance(code, str) and code.startswith(trusted.PREFIX):
        raise Refused(403, "trusted browser token cannot be used to revoke a factor")
    row = _validate_helper_session(ent_tok, renew_seal=False)
    if row is None:
        raise Refused(401, "enterprise session required")
    target = _pg_resolve_target_user_optional(req)
    target_uid = target.id if target is not None else (req.get("user_id") or row.user_id)
    if target_uid == row.user_id:
        if row.sealed:
            _touch_seal(row.session_id)
        _set_caller(row, self_revoke=True)
        return True
    if row.restrictions:
        raise Refused(403, "restricted session cannot manage another user's factors")
    fallback_allowed = _pg_setup_code_fallback_effective(toggles)
    if not _pg_role_allows(row.role_id, "enterprise.users", 2):
        denied = f"role {row.role_id!r} is not permitted to perform {op}"
    else:
        denied = _enterprise_subset_violation(op, req, row.role_id)
    if denied is None:
        denied = _manage_floor_violation(op, req, row)
    if denied is not None:
        raise Refused(403, denied)
    _arm_recheck(op, req, row)
    if row.sealed:
        _touch_seal(row.session_id)
    _set_caller(row, self_revoke=False)
    _tx._CALLER["session_id"] = row.session_id if row.sealed else ""
    if row.sealed:
        if _fresh_or_code(row, op, req):
            return True
        _check_code(code, req.get("client"))
        _emit_code_used(op, req, "confirm")
        return True
    if not fallback_allowed and not _builtin_admin_code_suffices(row, toggles):
        raise Refused(401, "this sign-in was not confirmed by the Hub: sign in again on this page")
    if not isinstance(code, str) or not code.strip():
        raise Refused(403, CONFIRM_CODE, field="code")
    _check_code(code, req.get("client"))
    _emit_code_used(op, req, "unsealed_session")
    return True


def _access_enterprise_mapped(op: str, req: dict, ent_tok, code, toggles: dict) -> bool:
    fallback_allowed = _pg_setup_code_fallback_effective(toggles)
    code_always = (op in _CODE_ALWAYS_OPS or (op == "job" and req.get("name") in _CODE_ALWAYS_JOBS)
                   or (op == "session_seals_drop" and req.get("all") is True))
    if isinstance(ent_tok, str) and ent_tok.strip():
        row = _validate_helper_session(ent_tok.strip(), renew_seal=False)
        if row is None:
            raise Refused(401, "enterprise session required")
        _own_account_violation(op, req, row)
        if row.restrictions:
            if not fallback_allowed:
                raise Refused(401, "enterprise session required")
            raise Refused(403, "restricted session cannot make this change")
        # A setup code may confirm a permitted action. It cannot promote an authenticated caller.
        denied = _check_mapped_role(op, req, row, toggles=toggles)
        if denied is None:
            denied = _manage_floor_violation(op, req, row)
        if denied is not None:
            raise Refused(403, denied)
        _arm_recheck(op, req, row)
        if row.sealed:
            _touch_seal(row.session_id)
        _set_caller(row)
        _tx._CALLER["session_id"] = row.session_id if row.sealed else ""
        if row.sealed and not code_always and _fresh_or_code(row, op, req):
            return True
        if not row.sealed and not fallback_allowed and not _builtin_admin_code_suffices(row, toggles):
            raise Refused(401, "this sign-in was not confirmed by the Hub: sign in again on this page")
        if op == "enterprise_ldap_sync_op" and isinstance(req.get("grant_ref"), str) and req["grant_ref"].strip():
            if _has_admin_code_grant(req["grant_ref"], req.get("client")):
                return True
            if not isinstance(code, str) or not code.strip():
                raise Refused(401, "invalid or expired setup code grant", field="grant_ref")
        if not isinstance(code, str) or not code.strip():
            raise Refused(403, CONFIRM_CODE, field="code")
        _check_code(code, req.get("client"))
        _emit_code_used(op, req, "confirm" if row.sealed else "unsealed_session")
        return True
    if op == "enterprise_ldap_sync_op" and isinstance(req.get("grant_ref"), str) and req["grant_ref"].strip():
        if _has_admin_code_grant(req["grant_ref"], req.get("client")):
            return True
        if not isinstance(code, str) or not code.strip():
            raise Refused(401, "invalid or expired setup code grant", field="grant_ref")
    if not fallback_allowed:
        raise Refused(401, "enterprise session required")
    return False


def may_start(name: str, role_id: str, allows) -> bool:
    """Whether this role may start the job `name`; `allows(role, right, level)` answers for one right. A restore counts as the
    built-in administrator's: on an Enterprise Hub only a backup made without Enterprise would not be, and that one is refused
    because it would switch Enterprise off."""
    if name in (*_INVENTORY_JOBS, "restore", "restore_host_files") and not _is_builtin_administrator(role_id):
        return False
    return any(all(allows(role_id, fn, level) for fn, level in need) for need in job_starters(name))


def _check_mapped_role(op: str, req: dict, row, toggles: dict | None = None) -> str | None:
    if job := job_read(op, req):
        return None if may_start(job, row.role_id, _pg_role_allows) else f"role {row.role_id!r} is not permitted to read this log"
    fn_key, need_level = (
        _JOB_PERMISSIONS.get(req.get("name"), _ENTERPRISE_OP_PERMS["job"])
        if op == "job" else _ENTERPRISE_OP_PERMS[op]
    )
    if not _pg_role_allows(row.role_id, fn_key, need_level):
        return f"role {row.role_id!r} is not permitted to perform {op}"
    if _enterprise_requires_admin(op, req, toggles=toggles) and not _is_builtin_administrator(row.role_id):
        return "administrator role required for security-critical policy or secret changes"
    if op in ("enterprise_user_op", "enterprise_mfa_reset", "enterprise_enrol_code_issue",
              "enterprise_role_op", "enterprise_service_account_op", "session_seals_drop"):
        return _enterprise_subset_violation(op, req, row.role_id)
    return None


def _delegate_provider_access(op: str, req: dict, ent_on: bool) -> None:
    authz = get_providers().authorization
    if type(authz) is not DefaultAuthorizationProvider or not ent_on:
        ok, reason = authz.check_helper_access({"root": True}, str(op or ""), req)
        if not ok:
            raise Refused(403, reason)


def _turns_code_off(op, req: dict) -> bool:
    if op == "general":
        return req.get("key") == REQUIRE_CODE_KEY and req.get("value") is not True
    values = req.get("values") if op == "general_group" else None
    return isinstance(values, dict) and values.get(REQUIRE_CODE_KEY, True) is not True


def _access(req: dict, rule: AccessRule | None = None) -> None:
    """Enterprise session, or the code, or a trusted computer's token in its place."""
    op = req.get("op")
    code = req.get("code")
    ent_tok = req.get("enterprise_session")
    if op not in _BREAK_GLASS_OPS | _CODE_OUTSIDE_MAP_OPS | _SELF_OPS | set(_ENTERPRISE_OP_PERMS):
        raise Refused(500, "this operation has no access rule")
    if op == "job" and req.get("name") not in _FEATURE_JOBS | set(_JOB_PERMISSIONS):
        raise Refused(400, "no such job")
    if rule is not None and not rule.allow_setup_code and isinstance(code, str) and code.strip() and not ent_tok:
        raise Refused(401, "enterprise session required")
    ent_on = _is_enterprise_request()
    _delegate_provider_access(str(op), req, ent_on)
    if op == "klipper_listener" and req.get("change") == "remove" and not code and not ent_tok:
        return      # following a removal only takes a gone printer's address off the listener: no proof is asked
    multiuser = False
    toggles: dict = {}
    if ent_on:
        from spoolwarden.enterprise.store import errors as store_errors
        try:
            toggles = _pg_get_toggles()
            multiuser = bool(toggles.get("multiuser_login"))
        except store_errors.StoreUnavailable:
            if not _break_glass_active():
                raise
            toggles, multiuser = {}, False
        if multiuser and isinstance(code, str) and code.startswith(trusted.PREFIX):
            raise Refused(401, "a trusted computer does not stand in for a login under multi-user login: sign in",
                          trust_gone=True)
    if _access_self_op(str(op), req, ent_tok, code, multiuser, toggles):
        return
    confirmed = False
    if op not in _BREAK_GLASS_OPS and op in _ENTERPRISE_OP_PERMS and multiuser:
        if _access_enterprise_mapped(str(op), req, ent_tok, code, toggles):
            return
    elif multiuser:
        if not _pg_setup_code_fallback_effective(toggles):
            if not _admin_session(ent_tok, toggles):
                raise Refused(401, "enterprise session required")
            confirmed = True
    if ent_on and op == "enterprise_ldap_sync_op" and isinstance(req.get("grant_ref"), str) and req["grant_ref"].strip():
        if _has_admin_code_grant(req["grant_ref"], req.get("client")):
            return
        if not isinstance(code, str) or not code.strip():
            raise Refused(401, "invalid or expired setup code grant", field="grant_ref")
    if _turns_code_off(op, req):
        if isinstance(code, str) and code.startswith(trusted.PREFIX):
            raise Refused(403, TYPE_THE_CODE, field="code")
    elif op not in _TYPED_CODE_OPS and not security_limits.code_asked(ent_on):
        return      # the switch is off: what was sent is neither checked, counted nor used
    if isinstance(code, str) and code.startswith(trusted.PREFIX):
        d = trusted.use(code[len(trusted.PREFIX):], req["client"] if isinstance(req.get("client"), str) else "?")
        if d is None:
            raise Refused(403, TRUST_GONE, trust_gone=True)
        req["device"] = d["id"]
    else:
        _check_code(code, req.get("client"))
    if ent_on:
        if not confirmed:
            _code_only_limits(op, req)
        if multiuser:
            _emit_code_used(op, req, "confirm" if confirmed else "code_only")
