"""Assurance floor checks, subset rules, and in-transaction re-authorization for `helper.access`."""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
import json

from spoolwarden import config, modules, trusted

from ._access_subset import _enterprise_subset_violation
from ._jobs import job_of_unit
from .protocol import Refused
from .tx import (
    _AUTHZ_RECHECK,
    _enterprise_enabled,
    _is_builtin_administrator,
    _pg_load_policy,
    _pg_resolve_target_user_optional,
    _pg_role_is_admin,
    _repos,
    _role_effective_perms,
    _store,
    _utc_now,
)

SEAL_MIN_AAL = 2

_RO, _RW = 1, 2
OWN_ACCOUNT_CODE = "own_account_self_service"

# Minimum Enterprise permission and access level for each privileged helper operation.
_ENTERPRISE_OP_PERMS: dict[str, tuple[str, int]] = {
    "enterprise_get": ("enterprise.toggles", _RO),
    "enterprise_policy_set": ("enterprise.toggles", _RW),
    "enterprise_user_op": ("enterprise.users", _RW),
    "enterprise_role_op": ("enterprise.roles", _RW),
    "enterprise_secret_set": ("enterprise.sso", _RW),
    "enterprise_saml_sp_key": ("enterprise.sso", _RW),
    "enterprise_ldap_claim": ("enterprise.sso", _RW),
    "enterprise_mfa_reset": ("enterprise.users", _RW),
    "enterprise_enrol_code_issue": ("enterprise.users", _RW),
    "enterprise_service_account_op": ("enterprise.users", _RW),
    "cert_info": ("enterprise.certs", _RO),
    "cert_renew_self": ("enterprise.certs", _RW),
    "cert_csr": ("enterprise.certs", _RW),
    "cert_upload": ("enterprise.certs", _RW),
    "cert_ca_bundle": ("enterprise.certs", _RW),
    "cert_acme_renew": ("enterprise.certs", _RW),
    "module": ("system.features", _RW),
    "print_drain_end": ("system.features", _RW),
    "apply": ("system.features", _RW),
    "mode": ("system.features", _RW),
    "job": ("system.features", _RW),
    "setting": ("system.settings", _RW),
    "general": ("system.settings", _RW),
    "general_group": ("system.settings", _RW),
    "spoolman_url": ("system.settings", _RW),
    "port_change": ("system.settings", _RW),
    "backup_keep": ("system.backups", _RW),
    "backup_list": ("system.backups", _RW),
    "backup_open": ("system.backups", _RW),
    "backup_assurance": ("system.backups", _RW),
    "backup_password_set": ("system.backups", _RW),
    "backup_password_remove": ("system.backups", _RW),
    "journal": ("system.logs", _RO),
    "report_open": ("system.logs", _RO),
    "station_pairing": ("devices.stations", _RW),
    "reader_usb": ("devices.stations", _RW),
    "klipper_listener": ("printers.manage", _RW),
    "local_intake_token_set": ("devices.paired", _RW),
    "local_intake_token_remove": ("devices.paired", _RW),
    "session_seals_drop": ("enterprise.users", _RW),
    "enterprise_sessions_revoke_all": ("enterprise.users", _RW),
    "enterprise_ldap_sync_op": ("enterprise.sso", _RW),
}

_JOB_PERMISSIONS: dict[str, tuple[str, int]] = {
    "backup": ("system.backups", _RW),
    "restore": ("system.backups", _RW),
    "restore_host_files": ("system.backups", _RW),
    "update": ("system.updates", _RW),
    "rollback": ("system.updates", _RW),
    "report": ("system.logs", _RW),
    "remote_issue": ("system.logs", _RW),
    "station_pair": ("devices.stations", _RW),
    "local_intake_install": ("devices.paired", _RW),
    "library_update": ("spools.inventory", _RW),
}

# The rights of which one set lets a caller start a job, where that is not the `job` request's right alone: a saved setting
# applies itself or sets the label reader, and the port and the Tag Reader on the Hub's USB have their own requests (the page's
# flash route adds one).
_JOB_STARTERS: dict[str, tuple[tuple[tuple[str, int], ...], ...]] = {
    "apply": ((_ENTERPRISE_OP_PERMS["apply"],), (_ENTERPRISE_OP_PERMS["setting"],)),
    "local_intake_share": ((_ENTERPRISE_OP_PERMS["job"],), (_ENTERPRISE_OP_PERMS["general"],)),
    "port_change": ((_ENTERPRISE_OP_PERMS["port_change"],),),
    "reader_setup": ((_ENTERPRISE_OP_PERMS["reader_usb"], ("devices.flash", _RW)),),
}


def job_starters(name: str) -> tuple[tuple[tuple[str, int], ...], ...]:
    """The sets of rights of which one lets a caller start the job `name`."""
    return _JOB_STARTERS.get(name) or ((_JOB_PERMISSIONS.get(name, _ENTERPRISE_OP_PERMS["job"]),),)


def job_read(op: str, req: dict) -> str | None:
    """The job whose log this request reads: a job's log is for those who may start the job, not for `system.logs`."""
    return job_of_unit(req.get("unit")) if op == "journal" else None


_FRESH_PROOF_OPS = frozenset({
    "enterprise_policy_set", "enterprise_user_op", "enterprise_role_op", "enterprise_secret_set",
    "enterprise_saml_sp_key", "enterprise_ldap_claim", "enterprise_mfa_reset", "enterprise_enrol_code_issue",
    "enterprise_service_account_op", "enterprise_factor_revoke", "enterprise_sessions_revoke_all",
    "enterprise_ldap_sync_op", "session_seals_drop", "enterprise_change_password",
    "cert_renew_self", "cert_csr", "cert_upload", "cert_ca_bundle", "cert_acme_renew",
    "station_pairing", "local_intake_token_set", "local_intake_token_remove",
})
_FRESH_PROOF_READ_ACTIONS: dict[str, frozenset] = {
    "enterprise_user_op": frozenset({"list", "list_credentials"}),
    "enterprise_role_op": frozenset({"list"}),
    "enterprise_service_account_op": frozenset({"list"}),
    "enterprise_ldap_sync_op": frozenset({"accounts"}),
}
_FRESH_PROOF_JOBS = frozenset({"update", "rollback", "station_pair", "local_intake_install",  # jobs that need a fresh proof of identity
                               "inventory_import_url", "inventory_import_file", "klipper_compat",
                               "inventory_old_data_remove"})
_RECHECK_OPS = frozenset({
    "enterprise_user_op", "enterprise_mfa_reset", "enterprise_enrol_code_issue", "enterprise_factor_revoke",
    "session_seals_drop", "enterprise_service_account_op",
})


def _drops_enterprise(op: str, req: dict) -> bool:
    """True when this `module` or `mode` request would leave Enterprise off while it is on now."""
    try:
        cfg = config.load()
        on = modules.enabled(cfg)
        if "enterprise" not in on:
            # the settings read off while the database mode keeps Enterprise sign-in:
            # a module, mode or apply request cannot be judged from them, so it needs the fresh proof (fail closed)
            return _enterprise_enabled()
        if op == "module":
            name, want = req.get("name"), req.get("on")
            if name not in modules.MODULES or not isinstance(want, bool):
                return True
            if (name in on) == want:
                return False
            chosen, _notes = modules.toggle(on, name)
            return "enterprise" not in chosen
        if op == "mode":
            mode = modules.canonical_mode(req.get("mode"))
            if mode not in modules.MODES:
                return True
            return "enterprise" not in modules.enabled(modules.set_mode(cfg, mode, say=None))
    except Exception:  # noqa: BLE001 - an unreadable request or setting is treated as dropping Enterprise
        return True
    return False


def _needs_fresh_proof(op: str, req: dict) -> bool:
    if op == "apply" and req.get("trail_word"):     # letting a break in the trail pass is never done on an old sign-in
        return True
    if op in ("module", "mode", "apply"):
        return _drops_enterprise(op, req)
    if op == "job" and req.get("name") in _FRESH_PROOF_JOBS:
        return True
    if op == "job" and req.get("name") == "restore" and req.get("with_host_files") is True:
        return True
    if op == "job" and req.get("name") == "apply":
        return _drops_enterprise("apply", req)
    if op not in _FRESH_PROOF_OPS:
        return False
    return req.get("action") not in _FRESH_PROOF_READ_ACTIONS.get(op, frozenset())


def _pending_restore_carries_enterprise_db(req: dict) -> bool:
    """Whether the restore this job confirms is the built-in administrator's (fail closed)."""
    from spoolwarden import backup, backup_io as bio
    try:
        p = backup.pending()
        sha = req.get("sha256")
        if not isinstance(sha, str) or not bio.is_file(p) or not hmac.compare_digest(bio.sha256_file(p), sha):
            return True
        if bio.is_encrypted(p):
            pw_path = backup.backups_dir() / backup.PENDING_PASSWORD
            pw = bio.read_bytes(pw_path, 4 * backup.MAX_PASSWORD_LEN + 16).decode("utf-8")
            with bio.scratch_dir(backup.backups_dir(), ".gate-dec-") as scratch:
                dec = scratch / "backup.zip"
                bio.decrypt_file(p, dec, pw)
                return _restore_zip_needs_builtin(dec)
        return _restore_zip_needs_builtin(p)
    except Exception:  # noqa: BLE001 - unreadable, damaged or swapped: fail closed
        return True


def _restore_zip_needs_builtin(path) -> bool:
    """The checked zip at `path` (root-only): carries the Enterprise dump, or would leave Enterprise off here."""
    from spoolwarden import backup, backup_io as bio
    m = backup.verify(path)
    if m.enterprise_db is not None:
        return True
    if not _enterprise_enabled():
        return False
    if "enterprise" not in (m.modules or []):
        return True
    names = {(i.root, i.path) for i in m.files}
    with bio.open_zip(path) as zf:
        if ("etc/filament-kit", "config.xml") in names:
            with bio.member(zf, "files/etc/filament-kit/config.xml") as fh:
                cfg = bio.parse_statexml(fh.read(16 * 2**20), "config")
        elif ("etc/filament-kit", "config.json") in names:
            with bio.member(zf, "files/etc/filament-kit/config.json") as fh:
                cfg = json.loads(fh.read(16 * 2**20).decode("utf-8"))
        else:
            return True
    return "enterprise" not in modules.enabled(cfg if isinstance(cfg, dict) else {})


def _target_roles(op: str, req: dict) -> list[str]:
    """The roles of the accounts (or service keys) an op acts on, for the assurance floors."""
    if op == "enterprise_user_op" and req.get("action") not in ("update", "delete", "set_password"):
        return []
    if op in ("enterprise_user_op", "enterprise_mfa_reset", "enterprise_enrol_code_issue", "enterprise_factor_revoke"):
        target = _pg_resolve_target_user_optional(req)
        return [target.role_id] if target is not None else []
    if op == "session_seals_drop" and req.get("all") is not True:
        ids = {s for s in (req.get("session_ids") or []) if isinstance(s, str) and s}
        out: list[str] = []
        with _store().read.helper() as tx:
            for sess in _repos().sessions.list_sessions(tx):
                if sess.id in ids and sess.user_id:
                    u = _repos().users.get_by_id(tx, sess.user_id)
                    if u is not None:
                        out.append(u.role_id)
        return out
    if op == "enterprise_service_account_op" and req.get("action") == "revoke":
        sa_id = req.get("sa_id")
        with _store().read.helper() as tx:
            sa = next((a for a in _repos().service_accounts.list_accounts(tx) if a.id == sa_id), None)
        return [sa.role_id] if sa is not None else []
    return []


def _row_principal(row) -> dict:
    """The caller a helper-validated session stands for, as `policy_eval.floor_ok` measures it."""
    return {"kind": "user", "aal": int(getattr(row, "aal", 0) or 0),
            "auth_method": str(getattr(row, "auth_method", "") or "")}


def _floor_refusal(pol: dict, key: str) -> str:
    return f"this needs a sign-in at assurance level {(pol.get('sessions') or {}).get(key, 1)} ({key})"


def _needs_admin_function_floor(op: str, req: dict) -> bool:
    """Whether a session's op is held to the administrator floor whether or not it names an account."""
    from spoolwarden.enterprise import rbac
    if _needs_fresh_proof(op, req):
        return True
    if req.get("action") in _FRESH_PROOF_READ_ACTIONS.get(op, frozenset()):
        return False
    if job := job_read(op, req):
        return any(rbac.is_admin_permissions(dict(need)) for need in job_starters(job))
    if op == "job":
        perm = _JOB_PERMISSIONS.get(req.get("name"), _ENTERPRISE_OP_PERMS["job"])
    else:
        perm = _ENTERPRISE_OP_PERMS.get(op)
    return perm is not None and rbac.is_admin_permissions({perm[0]: perm[1]})


def _manage_floor_violation(op: str, req: dict, row) -> str | None:
    """The assurance floors of a session's op (`policy_eval.floor_ok`)."""
    from spoolwarden.enterprise.auth import policy_eval
    roles = _target_roles(op, req)
    if not roles and not _needs_admin_function_floor(op, req):
        return None
    pol = _pg_load_policy()
    who = _row_principal(row)
    if not policy_eval.floor_ok(who, "admin_function", pol):
        return _floor_refusal(pol, "admin_min_aal")
    for role_id in roles:
        target_admin = _pg_role_is_admin(role_id)
        if not policy_eval.floor_ok(who, "manage", pol, target_admin=target_admin):
            return _floor_refusal(pol, "admin_min_aal")
    return None


def _own_account_violation(op: str, req: dict, row) -> None:
    if op == "enterprise_user_op":
        action = req.get("action")
        if action not in ("update", "delete", "set_password"):
            return
        if action == "update" and all(req.get(k) is None for k in ("role", "active", "enabled", "must_change_password")):
            return
    elif op not in ("enterprise_mfa_reset", "enterprise_enrol_code_issue"):
        return
    target = _pg_resolve_target_user_optional(req)
    if target is not None and row is not None and target.id == row.user_id:
        raise Refused(403, "your own account is changed on your account page (with your current password or "
                           "second factor), not through user management", code=OWN_ACCOUNT_CODE)


def _arm_recheck(op: str, req: dict, row) -> None:
    """Note the decision `_access` took for a session acting on other accounts, for `_recheck_in_tx`."""
    if op not in _RECHECK_OPS or row is None:
        return
    if op == "session_seals_drop" and req.get("all") is True:
        return
    if req.get("action") in ("list", "accounts"):
        return
    _AUTHZ_RECHECK.set((op, dict(req), row.user_id, row.role_id, _row_principal(row)))


def _recheck_targets(tx, op: str, req: dict) -> tuple[list[str], list[str]]:
    users_repo, sessions_repo = _repos().users, _repos().sessions
    target_ids: list[str] = []
    target_role_ids: list[str] = []
    if op == "session_seals_drop":
        target_ids = sessions_repo.user_ids_of_sessions(tx, [s for s in (req.get("session_ids") or []) if isinstance(s, str)])
    elif op == "enterprise_service_account_op":
        sa_id = req.get("sa_id")
        if req.get("action") == "revoke":
            sa = next((a for a in _repos().service_accounts.list_accounts(tx) if a.id == sa_id), None)
            if sa is not None:
                target_role_ids.append(sa.role_id)
        elif req.get("action") == "create":
            target_role_ids.append(str(req.get("role") or "viewer").strip())
    else:
        uid = req.get("user_id")
        if not (isinstance(uid, str) and uid.strip()) and isinstance(req.get("username"), str):
            rec = users_repo.get_by_username(tx, req["username"].strip()) if hasattr(users_repo, "get_by_username") else None
            uid = rec.id if rec is not None else None
        if isinstance(uid, str) and uid.strip():
            target_ids = [uid.strip()]
        if op == "enterprise_user_op" and req.get("role") is not None:
            target_role_ids.append(str(req.get("role")).strip())
    return target_ids, target_role_ids


def _recheck_in_tx(tx, op: str, req: dict, caller_id: str, caller_role: str, caller: dict) -> None:
    """Authorize again inside the op's own write transaction, on rows held FOR SHARE."""
    from spoolwarden.enterprise import rbac
    from spoolwarden.enterprise.auth import policy_eval
    target_ids, target_role_ids = _recheck_targets(tx, op, req)
    held = _repos().users.lock_for_share(tx, [caller_id, *target_ids])
    me = held.get(caller_id)
    if me is None or not me[1] or me[0] != caller_role:
        raise Refused(403, "your account or role changed while this was being decided; nothing was changed")
    for tid in target_ids:
        if tid in held:
            target_role_ids.append(held[tid][0])
    rec = _repos().roles.get_role(tx, caller_role)
    mine = _role_effective_perms(rec) if rec is not None else None
    if mine is None:
        raise Refused(403, "your role changed while this was being decided; nothing was changed")
    builtin = _is_builtin_administrator(caller_role)
    pol = _pg_load_policy(tx)
    if any(target_role_ids) and not policy_eval.floor_ok(caller, "admin_function", pol):
        raise Refused(403, _floor_refusal(pol, "admin_min_aal"))
    for role_id in target_role_ids:
        if not role_id:
            continue
        if not builtin and _is_builtin_administrator(role_id):
            raise Refused(403, "only the built-in administrator may manage an account holding the administrator role")
        trec = _repos().roles.get_role(tx, role_id)
        theirs = _role_effective_perms(trec) if trec is not None else None
        if theirs is None or not all(int(theirs.get(fn, 0)) <= int(mine.get(fn, 0)) for fn in theirs):
            raise Refused(403, "cannot manage an account whose role exceeds your permissions")
        if not policy_eval.floor_ok(caller, "manage", pol, target_admin=rbac.is_admin_permissions(theirs)):
            raise Refused(403, _floor_refusal(pol, "admin_min_aal"))


def _root_op_max_age_s() -> int:
    from spoolwarden.enterprise import policy
    default = int(policy.DEFAULTS["sessions"]["root_op_max_age_s"])
    sess = _pg_load_policy().get("sessions") or {}
    try:
        return int(sess.get("root_op_max_age_s", default))
    except (TypeError, ValueError):
        return default


def _session_proof_fresh(row, max_age_s: int) -> bool:
    if max_age_s <= 0:
        return True
    at = getattr(row, "auth_time", None)
    if not isinstance(at, datetime):
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return 0 <= (_utc_now() - at).total_seconds() <= max_age_s


def _step_up_options() -> list[dict]:
    from spoolwarden.enterprise.auth import registry
    registry.ensure_builtins_loaded()
    out = []
    for prov in registry.all_providers():
        kind = str(getattr(prov.kind, "value", prov.kind) or "")
        if "second" not in prov.roles or getattr(prov, "verifier", "") != "helper" or kind == "knowledge":
            continue
        out.append({
            "provider_id": prov.id, "kind": kind, "phishing_resistant": bool(prov.phishing_resistant),
            "label_key": prov.ui.label_key, "prompt_key": prov.ui.prompt_key,
            "input_kind": prov.ui.input_kind, "fields": list(prov.ui.fields),
        })
    return out


def _step_up_refused(max_age_s: int) -> Refused:
    return Refused(403, "step_up_required", code="step_up_required", required_aal=SEAL_MIN_AAL,
                   max_age_s=int(max_age_s), pending_ref="", options=_step_up_options())


def _fresh_or_code(row, op: str, req: dict) -> bool:
    if not _needs_fresh_proof(op, req):
        return True
    max_age = _root_op_max_age_s()
    if _session_proof_fresh(row, max_age):
        return True
    code = req.get("code")
    if isinstance(code, str) and code.strip() and not code.startswith(trusted.PREFIX):
        return False
    if op == "enterprise_ldap_sync_op" and isinstance(req.get("grant_ref"), str) and req["grant_ref"].strip():
        return False
    raise _step_up_refused(max_age)
