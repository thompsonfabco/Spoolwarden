"""Subset-permission checks for delegated enterprise administration."""

from __future__ import annotations

from .protocol import Refused
from .tx import (
    _is_builtin_administrator,
    _pg_get_role,
    _pg_resolve_target_user_optional,
    _pg_role_is_subset,
    _repos,
    _store,
)


def _subset_user_op(req: dict, caller_role: str) -> str | None:
    action = req.get("action")
    if action == "create":
        target_role = req.get("role") or "viewer"
        if not isinstance(target_role, str) or not _pg_role_is_subset(target_role, caller_role):
            return "cannot create user with role exceeding caller permissions"
        if _is_builtin_administrator(target_role) and not _is_builtin_administrator(caller_role):
            return "only the built-in administrator may assign the administrator role"
    elif action in ("update", "delete", "set_password"):
        target = _pg_resolve_target_user_optional(req)
        if target is not None and not _pg_role_is_subset(target.role_id, caller_role):
            return "cannot manage user whose role exceeds caller permissions"
        if target is not None and not _is_builtin_administrator(caller_role) and _is_builtin_administrator(target.role_id):
            return "only the built-in administrator may manage an account holding the administrator role"
        if action == "update" and req.get("role") is not None:
            new_role = req.get("role")
            if not isinstance(new_role, str) or not _pg_role_is_subset(new_role, caller_role):
                return "cannot assign role exceeding caller permissions"
            if _is_builtin_administrator(new_role) and not _is_builtin_administrator(caller_role):
                return "only the built-in administrator may assign the administrator role"
    return None


def _subset_service_account_op(req: dict, caller_role: str) -> str | None:
    action = req.get("action")
    if action == "create":
        target_role = req.get("role") or "viewer"
        if not isinstance(target_role, str) or not target_role.strip() or not _pg_role_is_subset(target_role.strip(), caller_role):
            return "cannot create service account with role exceeding caller permissions"
        if not _is_builtin_administrator(caller_role) and _is_builtin_administrator(target_role.strip()):
            return "only the built-in administrator may give a service account the administrator role"
    elif action == "revoke":
        sa_id = req.get("sa_id")
        if isinstance(sa_id, str) and sa_id.strip():
            with _store().read.helper() as tx:
                sa = next((i for i in _repos().service_accounts.list_accounts(tx) if i.id == sa_id.strip()), None)
            if sa is not None and not _pg_role_is_subset(sa.role_id, caller_role):
                return "cannot revoke service account whose role exceeds caller permissions"
            if sa is not None and not _is_builtin_administrator(caller_role) and (
                _is_builtin_administrator(sa.role_id)
                or (not getattr(sa, "owner_id", None) and str(getattr(sa, "created_by", "") or "") == "cli")
            ):
                return "only the built-in administrator may revoke this service account"
    return None


def _subset_role_create(req: dict, role_id: str, caller_role: str, rbac) -> str | None:
    sections = req.get("sections")
    functions = req.get("functions") if req.get("functions") is not None else req.get("overrides")
    if (sections is None or isinstance(sections, dict)) and (functions is None or isinstance(functions, dict)):
        try:
            sec_levels = rbac._normalize_sections(sections)
            fn_overrides = rbac._normalize_functions(functions)
        except rbac.RoleError as e:
            raise Refused(400, str(e)) from e
        cand_perms = {fn: fn_overrides.get(fn, sec_levels.get(sec, rbac.NA)) for sec, fns in rbac.SECTIONS.items() for fn in fns}
        if not _pg_role_is_subset(cand_perms, caller_role):
            return "cannot create role with permissions exceeding caller permissions"
        if not _is_builtin_administrator(caller_role) and _is_builtin_administrator(role_id):
            return "only the built-in administrator may create the administrator role"
    return None


def _subset_role_update(req: dict, role_id: str, caller_role: str, rbac) -> str | None:
    existing = _pg_get_role(role_id)
    if existing is None:
        return None
    if not _pg_role_is_subset(role_id, caller_role):
        return "cannot modify role exceeding caller permissions"
    if not _is_builtin_administrator(caller_role) and _is_builtin_administrator(role_id):
        return "only the built-in administrator may change the administrator role"
    sections = req.get("sections")
    functions = req.get("functions") if "functions" in req else req.get("overrides")
    if (sections is None or isinstance(sections, dict)) and (functions is None or isinstance(functions, dict)):
        try:
            merged_sec = dict(existing.sections or {})
            if sections is not None:
                for sec, lvl in sections.items():
                    if sec not in rbac.SECTIONS:
                        raise rbac.RoleError(f"Unknown section: {sec!r}")
                    merged_sec[sec] = rbac._coerce_level(lvl)
            merged_fn = rbac._normalize_functions(functions) if functions is not None else dict(existing.functions or {})
        except rbac.RoleError as e:
            raise Refused(400, str(e)) from e
        cand_perms = {fn: merged_fn.get(fn, merged_sec.get(sec, rbac.NA)) for sec, fns in rbac.SECTIONS.items() for fn in fns}
        if not _pg_role_is_subset(cand_perms, caller_role):
            return "cannot update role with permissions exceeding caller permissions"
    return None


def _subset_role_op(req: dict, caller_role: str) -> str | None:
    from filament_kit.enterprise import rbac
    action = req.get("action")
    raw_id = req.get("id") if req.get("id") is not None else req.get("role_id")
    role_id = raw_id.strip() if isinstance(raw_id, str) else ""
    if action == "delete" and role_id:
        if _pg_get_role(role_id) is not None and not _pg_role_is_subset(role_id, caller_role):
            return "cannot delete role exceeding caller permissions"
        if _pg_get_role(role_id) is not None and not _is_builtin_administrator(caller_role) and _is_builtin_administrator(role_id):
            return "only the built-in administrator may delete the administrator role"
    elif action == "create":
        return _subset_role_create(req, role_id, caller_role, rbac)
    elif action == "update" and role_id:
        return _subset_role_update(req, role_id, caller_role, rbac)
    return None


def _subset_seals_drop(req: dict, caller_role: str) -> str | None:
    if req.get("all") is True:
        return None if _is_builtin_administrator(caller_role) else "only an administrator may drop all session seals"
    ids = req.get("session_ids")
    if not isinstance(ids, list) or not ids:
        return None
    id_set = {sid.strip() for sid in ids if isinstance(sid, str) and sid.strip()}
    if not id_set:
        return None
    target_roles: list[str] = []
    with _store().read.helper() as tx:
        sessions_map = {s.id: s for s in _repos().sessions.list_sessions(tx)}
        seen_uids: set[str] = set()
        for sid in id_set:
            sess = sessions_map.get(sid)
            if sess is not None and sess.user_id and sess.user_id not in seen_uids:
                seen_uids.add(sess.user_id)
                u = _repos().users.get_by_id(tx, sess.user_id)
                if u is not None and u.role_id:
                    target_roles.append(u.role_id)
    for target_role in target_roles:
        if not _pg_role_is_subset(target_role, caller_role):
            return "cannot drop session seal for user whose role exceeds caller permissions"
        if not _is_builtin_administrator(caller_role) and _is_builtin_administrator(target_role):
            return "only the built-in administrator may drop the seals of an administrator's session"
    return None


def _enterprise_subset_violation(op: str, req: dict, caller_role: str) -> str | None:
    if op == "enterprise_user_op":
        return _subset_user_op(req, caller_role)
    if op in ("enterprise_mfa_reset", "enterprise_enrol_code_issue", "enterprise_factor_revoke"):
        target = _pg_resolve_target_user_optional(req)
        if target is not None and not _pg_role_is_subset(target.role_id, caller_role):
            return "cannot manage second factor for user whose role exceeds caller permissions"
        if target is not None and not _is_builtin_administrator(caller_role) and _is_builtin_administrator(target.role_id):
            return "only the built-in administrator may manage an account holding the administrator role"
        return None
    if op == "enterprise_service_account_op":
        return _subset_service_account_op(req, caller_role)
    if op == "enterprise_role_op":
        return _subset_role_op(req, caller_role)
    if op == "session_seals_drop":
        return _subset_seals_drop(req, caller_role)
    return None
