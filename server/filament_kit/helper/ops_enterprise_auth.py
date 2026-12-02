"""Enterprise authentication, user, session, SCIM, and LDAP sync helper ops."""

from __future__ import annotations

from filament_kit.core.plugins import AccessRule, OpSpec

from ._auth_enrol import (
    _enterprise_factor_enrol_begin,
    _enterprise_factor_enrol_confirm,
    _enterprise_factor_revoke,
)
from ._auth_factors import (
    _enterprise_factor_begin,
    _enterprise_factor_step_up,
    _enterprise_factor_verify,
    _enterprise_pkce_create_local,
    _enterprise_pkce_exchange,
    _enterprise_session_create_local,
    _session_seals_drop,
    _session_seals_forget,
    _session_unseal,
)
from ._auth_scim import (
    _enterprise_admin_sign_in_check,
    _enterprise_approver_check,
    _enterprise_ldap_sync_op,
    _enterprise_scim_op,
    _enterprise_sso_status,
)
from ._auth_users import (
    _enterprise_change_password,
    _enterprise_enrol_code_issue,
    _enterprise_ldap_claim,
    _enterprise_mfa_reset,
    _enterprise_sessions_revoke_all,
    _enterprise_user_op,
)
from .protocol import (
    _SEALS,
    _USER_REF,
    _n_choice,
    _n_flag,
    _n_int,
    _n_list,
    _n_number,
    _n_obj,
    _n_raw,
    _n_role,
    _n_text,
)

_USERS_RW = AccessRule(min_role="enterprise.users", allow_local_setup=True, step_up=True, allow_setup_code=True)
_SSO_RW = AccessRule(min_role="enterprise.sso", allow_local_setup=True, step_up=True, allow_setup_code=True)
_ADMIN_RULE = AccessRule(min_role="administrator", allow_local_setup=True, step_up=True, allow_setup_code=True)
_SELF_RULE = AccessRule(allow_local_setup=True, step_up=False, allow_setup_code=False)

OP_SPECS: tuple[OpSpec, ...] = (
    OpSpec("enterprise_user_op", {
        "action": _n_choice("list", "list_credentials", "create", "update", "delete", "set_password"), **_USER_REF,
        "password": _n_raw(1024), "role": _n_role, "display_name": _n_text(200), "email": _n_text(320),
        "source": _n_choice("local", "ldap", "saml", "oidc", "scim"), "external_id": _n_text(512),
        "active": _n_flag, "enabled": _n_flag, "must_change_password": _n_flag, "keep_session_id": _n_text(128),
    }, _USERS_RW, _enterprise_user_op, "enterprise.user_changed"),
    OpSpec("enterprise_factor_begin", {
        "pending_ref": _n_raw(256), "provider": _n_text(64), "username": _n_text(128),
        "user_id": _n_text(128), "purpose": _n_text(64), "client_ip": _n_text(128),
    }, AccessRule(), _enterprise_factor_begin),
    OpSpec("enterprise_factor_verify", {
        "pending_ref": _n_raw(256), "provider": _n_text(64), "proof": _n_obj,
        "username": _n_text(128), "user_id": _n_text(128), "client_ip": _n_text(128),
    }, AccessRule(), _enterprise_factor_verify),
    OpSpec("enterprise_session_create_local", {
        "pending_ref": _n_raw(256), "kind": _n_choice("browser", "client"), "client_type": _n_text(32),
        "client_ip": _n_text(128), "user_agent": _n_raw(512),
    }, AccessRule(), _enterprise_session_create_local),
    OpSpec("enterprise_pkce_create_local", {
        "code_challenge": _n_text(128), "redirect_uri": _n_text(512), "client_type": _n_text(32),
    }, _SELF_RULE, _enterprise_pkce_create_local),
    OpSpec("enterprise_pkce_exchange", {
        "code": _n_raw(256), "code_verifier": _n_raw(256), "redirect_uri": _n_text(512),
        "client_ip": _n_text(128), "user_agent": _n_raw(512),
    }, AccessRule(), _enterprise_pkce_exchange),
    OpSpec("enterprise_factor_step_up", {
        "provider": _n_text(64), "proof": _n_obj, "pending_ref": _n_raw(256), "client_ip": _n_text(128),
    }, _SELF_RULE, _enterprise_factor_step_up, "auth.step_up"),
    OpSpec("enterprise_factor_enrol_begin", {
        "provider": _n_text(64), "user_id": _n_text(128), "name": _n_text(64),
        "enrol_code": _n_raw(64), "step_up_proof": _n_obj,
    }, _SELF_RULE, _enterprise_factor_enrol_begin),
    OpSpec("enterprise_factor_enrol_confirm", {
        "provider": _n_text(64), "user_id": _n_text(128), "credential_id": _n_text(128),
        "proof": _n_obj, "session_id": _n_text(128),
    }, _SELF_RULE, _enterprise_factor_enrol_confirm, "auth.mfa_enrolled"),
    OpSpec("enterprise_factor_revoke", {
        **_USER_REF, "credential_id": _n_text(128), "step_up_proof": _n_obj,
    }, _USERS_RW, _enterprise_factor_revoke, "auth.factor_revoked"),
    OpSpec("enterprise_enrol_code_issue", dict(_USER_REF), _USERS_RW, _enterprise_enrol_code_issue, "enterprise.user_changed"),
    OpSpec("enterprise_ldap_claim", {"old_host": _n_text(512)}, _ADMIN_RULE, _enterprise_ldap_claim, "enterprise.user_changed"),
    OpSpec("enterprise_change_password", {
        **_USER_REF, "current_password": _n_raw(1024), "new_password": _n_raw(1024),
        "password": _n_raw(1024), "keep_session_id": _n_text(128), "step_up_proof": _n_obj,
    }, AccessRule(), _enterprise_change_password, "enterprise.user_changed"),
    OpSpec("enterprise_mfa_reset", dict(_USER_REF), _USERS_RW, _enterprise_mfa_reset, "enterprise.user_changed"),
    OpSpec("enterprise_scim_op", {
        "auth": _n_raw(1024), "action": _n_choice("auth", "list", "get", "groups", "create", "delete", "patch"),
        "payload": _n_obj, "user_id": _n_text(128), "start_index": _n_int, "count": _n_int, "filter": _n_raw(1024),
    }, AccessRule(), _enterprise_scim_op),
    OpSpec("enterprise_approver_check", {
        **_USER_REF, "token": _n_raw(512), "recheck": _n_flag, "approved_at": _n_number, "approval": _n_raw(128),
    }, AccessRule(), _enterprise_approver_check),
    OpSpec("enterprise_sso_status", {}, AccessRule(), _enterprise_sso_status),
    OpSpec("enterprise_admin_sign_in_check", {}, AccessRule(), _enterprise_admin_sign_in_check),
    OpSpec("enterprise_ldap_sync_op", {
        "action": _n_choice("accounts", "apply"), "offset": _n_int, "limit": _n_int,
        "changes": _n_list(_n_obj, 500), "grant_ref": _n_raw(256),
    }, _SSO_RW, _enterprise_ldap_sync_op, "enterprise.user_changed"),
    OpSpec("enterprise_sessions_revoke_all", {}, _ADMIN_RULE, _enterprise_sessions_revoke_all),
    OpSpec("session_unseal", {}, _SELF_RULE, _session_unseal),
    OpSpec("session_seals_drop", dict(_SEALS), _USERS_RW, _session_seals_drop, "enterprise.session_revoked"),
    OpSpec("session_seals_forget", dict(_SEALS), AccessRule(allow_local_setup=True, allow_setup_code=True), _session_seals_forget),
)
