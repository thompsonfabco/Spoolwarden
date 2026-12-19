"""Enterprise policy, role, and overview helper ops."""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager

from spoolwarden import config, demo
from spoolwarden.core.plugins import AccessRule, OpSpec

from . import _jobs
from .ops_enterprise_secrets import _dt_ts
from .ops_system import _restart_kit
from .protocol import Refused, _n_choice, _n_flag, _n_int, _n_obj, _n_raw, _n_text, _text
from .tx import (
    _CALLER,
    _caller_actor,
    _helper_event,
    _helper_write_tx,
    _is_builtin_administrator,
    _pg_admins_local_only,
    _pg_get_toggles,
    _pg_has_second_factor,
    _pg_load_policy,
    _repos,
    _role_effective_perms,
    _store,
)

log = logging.getLogger(__name__)
_RO, _RW = 1, 2


def _user_rec_dict(rec, *, mfa_enrolled: bool = False) -> dict:
    from spoolwarden.enterprise import users as ent_users
    ext = ent_users.federated_external_id(rec.issuer, rec.subject) if rec.issuer and rec.subject else (rec.subject or "")
    return {
        "id": rec.id, "username": rec.username, "display_name": rec.display_name, "email": rec.email,
        "source": rec.source, "issuer": rec.issuer, "subject": rec.subject, "external_id": ext,
        "role": rec.role_id, "admin_class": bool(rec.admin_class), "active": bool(rec.active),
        "must_change_password": bool(rec.must_change_password), "mfa_enabled": bool(mfa_enrolled),
        "created_at": _dt_ts(rec.created_at), "updated_at": _dt_ts(rec.updated_at),
        "last_login_at": _dt_ts(rec.last_login_at), "disabled_at": _dt_ts(rec.disabled_at),
        "disabled_by": rec.disabled_by,
    }


def _role_rec_dict(rec) -> dict:
    return {
        "id": rec.id, "name": rec.name, "builtin": bool(rec.builtin), "device": bool(rec.device),
        "admin_class": bool(rec.admin_class), "sections": dict(rec.sections or {}),
        "functions": dict(rec.functions or {}), "created_at": _dt_ts(rec.created_at), "updated_at": _dt_ts(rec.updated_at),
    }


def _role_baseline(rec) -> str:
    # Include creation identity and the complete grant maps, even when a module is hidden.
    state = _role_rec_dict(rec)
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def _session_rec_dict(rec) -> dict:
    return {
        "id": rec.id, "user_id": rec.user_id, "kind": rec.kind, "client_type": rec.client_type,
        "auth_method": rec.auth_method, "amr": list(rec.amr or ()), "aal": int(rec.aal),
        "phishing_resistant": bool(rec.phishing_resistant), "auth_time": _dt_ts(rec.auth_time),
        "idp_acr": rec.idp_acr, "client_ip": rec.client_ip or "", "user_agent": rec.user_agent,
        "created_at": _dt_ts(rec.created_at), "last_seen_at": _dt_ts(rec.last_seen_at),
        "expires_at": _dt_ts(rec.expires_at), "abs_expires_at": _dt_ts(rec.abs_expires_at),
    }


def _cred_meta_dict(meta) -> dict:
    return {
        "id": meta.id, "user_id": meta.user_id, "type": meta.type, "state": meta.state, "name": meta.name,
        "created_at": _dt_ts(meta.created_at), "changed_at": _dt_ts(meta.changed_at),
        "last_used_at": _dt_ts(meta.last_used_at), "expires_at": _dt_ts(meta.expires_at),
    }


def _caller_hides_admin_records() -> bool:
    role = _CALLER.get("role")
    return isinstance(role, str) and bool(role.strip()) and not _is_builtin_administrator(role)


def _hub_list_filter(tx):
    """Visibility filter for Hub user/session/service-account lists."""
    from spoolwarden.enterprise import rbac
    from spoolwarden.enterprise.auth import policy_eval
    row = _CALLER.get("row")
    who = {"kind": "user", "aal": int(getattr(row, "aal", 0) or 0),
           "auth_method": str(getattr(row, "auth_method", "") or "")} if row is not None else None
    pol = _pg_load_policy(tx)
    if not _caller_hides_admin_records():
        if who is None or policy_eval.floor_ok(who, "admin", pol):
            return None
    roles = {r.id: r for r in _repos().roles.list_roles(tx)}
    caller_id = _CALLER.get("user_id") or ""
    rec = roles.get(_CALLER.get("role"))
    mine = _role_effective_perms(rec) if rec is not None else {}
    reads_others = who is None or policy_eval.floor_ok(who, "manager", pol)

    def visible(target_id: str, role_id: str, cli_key: bool = False) -> bool:
        if caller_id and target_id == caller_id:
            return True
        if not reads_others or _is_builtin_administrator(role_id):
            return False
        trec = roles.get(role_id)
        if trec is None:
            return False
        if not trec.admin_class:
            return True
        theirs = _role_effective_perms(trec)
        return bool(
            who is not None and not cli_key
            and int(mine.get("enterprise.users", 0)) >= _RW
            and all(int(lvl) <= int(mine.get(fn, 0)) for fn, lvl in theirs.items())
            and policy_eval.floor_ok(who, "admin_function", pol)
            and policy_eval.floor_ok(who, "manage", pol, target_admin=rbac.is_admin_permissions(theirs))
        )
    return visible


def _enterprise_get(req: dict) -> dict:
    from spoolwarden.enterprise import certs
    try:
        cert = certs.cert_info()
    except certs.CertError:
        cert = None
    with _store().read.helper() as tx:
        pol = _pg_load_policy(tx)
        role_recs = _repos().roles.list_roles(tx)
        role = _CALLER.get("role")
        role_map = {r.id: r for r in role_recs}
        if role:
            rrec = role_map.get(role)
            people = bool(rrec is not None and int(_role_effective_perms(rrec).get("enterprise.users", 0)) >= _RO)
        else:
            people = True
        if people:
            visible = _hub_list_filter(tx)
            all_users = _repos().users.list_users(tx)
            hidden = {u.id for u in all_users if visible is not None and not visible(u.id, u.role_id)}
            users_out = [_user_rec_dict(u, mfa_enrolled=_pg_has_second_factor(u.id, tx=tx))
                         for u in all_users if u.id not in hidden]
            sessions_out = [_session_rec_dict(s) for s in _repos().sessions.list_sessions(tx) if s.user_id not in hidden]
        else:
            users_out, sessions_out = [], []
    return {
        "policy": pol, "users": users_out,
        "roles": [_role_rec_dict(r) for r in role_recs],
        "sessions": sessions_out, "cert_info": cert,
    }


def _egress_inputs(pol: dict) -> tuple:
    from spoolwarden import apply
    from spoolwarden.enterprise import egress
    toggles = pol.get("toggles") or {}
    return (tuple(bool(toggles.get(k)) for k in apply._ENTERPRISE_EGRESS_TOGGLES), tuple(egress.endpoints(pol)),
            str((pol.get("network") or {}).get("egress_proxy") or ""))


def _apply_for_egress(before: dict, after: dict) -> None:
    if _egress_inputs(before) == _egress_inputs(after):
        return
    try:
        with _jobs._job_lock():
            _jobs._start_apply()
    except Refused as e:
        log.warning("setup: enterprise egress changed; the apply did not start (%s)", e.message)


def _policy_typed_cols(norm_pol: dict) -> dict:
    from spoolwarden.enterprise import policy
    toggles = norm_pol.get("toggles") or {}
    sess_cfg = norm_pol.get("sessions") or {}
    pw_cfg = norm_pol.get("password") or {}
    siem_cfg = norm_pol.get("siem") or {}
    ev_keep = int((config.load().get("events") or {}).get("keep_days", 400) or 400)
    siem_keep = int(siem_cfg.get("retention_days") or 0)
    eff_keep = max(365, min(3650, min(ev_keep, siem_keep) if siem_keep > 0 else ev_keep))
    return {
        "toggles_on": [k for k, v in sorted(toggles.items()) if v is True and k != "admins_local_only"],
        "admins_local_only": bool(toggles.get("admins_local_only", False)),
        "password_max_age_days": int(pw_cfg.get("max_age_days") or 0),
        "browser_idle_s": int(sess_cfg.get("browser_idle_s") or policy.DEFAULTS["sessions"]["browser_idle_s"]),
        "browser_abs_s": int(sess_cfg.get("browser_abs_s") or policy.DEFAULTS["sessions"]["browser_abs_s"]),
        "client_sliding_s": int(sess_cfg.get("client_sliding_s") or policy.DEFAULTS["sessions"]["client_sliding_s"]),
        "client_abs_s": int(sess_cfg.get("client_abs_s") or policy.DEFAULTS["sessions"]["client_abs_s"]),
        "sso_client_sliding_s": int(sess_cfg.get("sso_client_sliding_s") or sess_cfg.get("client_sliding_s")
                                    or policy.DEFAULTS["sessions"]["sso_client_sliding_s"]),
        "sso_client_abs_s": int(sess_cfg.get("sso_client_abs_s") or sess_cfg.get("client_abs_s")
                                or policy.DEFAULTS["sessions"]["sso_client_abs_s"]),
        "max_sessions_per_user": int(sess_cfg.get("max_sessions_per_user")
                                     or policy.DEFAULTS["sessions"]["max_sessions_per_user"]),
        "manager_min_aal": int(sess_cfg.get("manager_min_aal") or 1),
        "admin_min_aal": int(sess_cfg.get("admin_min_aal") or 1),
        "auditor_min_aal": int(sess_cfg.get("auditor_min_aal") or 1),
        "sso_mfa_contexts": list((norm_pol.get("sso") or {}).get("mfa_contexts") or []),
        "step_up_directory_exempt": bool((norm_pol.get("step_up") or {}).get("directory_exempt", False)),
        "step_up_service_accounts_exempt": bool((norm_pol.get("step_up") or {}).get("service_accounts_exempt", True)),
        "service_accounts_delegated_max_days": int((norm_pol.get("service_accounts") or {}).get(
            "delegated_max_days", policy.DEFAULTS["service_accounts"]["delegated_max_days"])),
        "audit_keep_days": eff_keep,
    }


def _policy_sources_and_rules(norm_pol: dict) -> tuple[list[dict], list[dict]]:
    from spoolwarden.enterprise import ldap_auth
    source_settings: list[dict] = []
    group_rules: list[dict] = []
    for src in ("ldap", "saml", "oidc"):
        sc = norm_pol.get(src) or {}
        issuer = (ldap_auth.server_identity(sc) if src == "ldap"
                  else str(sc.get("idp_entity_id") or "").strip() if src == "saml"
                  else str(sc.get("issuer_url") or "").strip().rstrip("/"))
        source_settings.append({"source": src, "issuer": issuer, "jit": bool(sc.get("jit_provision", True)),
                                "default_role": str(sc.get("default_role") or "viewer")})
        for idx, rule in enumerate(sc.get("group_rules") or []):
            if isinstance(rule, dict):
                grp, rid = str(rule.get("group") or "").strip(), str(rule.get("role") or "").strip()
                if grp and rid:
                    group_rules.append({"source": src, "kind": "rule", "ord": idx, "group_exact": grp, "role_id": rid})
        for idx, (grp, rid) in enumerate((sc.get("group_map") or {}).items()):
            grp_s, rid_s = str(grp or "").strip(), str(rid or "").strip()
            if grp_s and rid_s:
                group_rules.append({"source": src, "kind": "map", "ord": idx, "group_exact": grp_s, "role_id": rid_s})
    return source_settings, group_rules


def _pg_save_policy(tx, norm_pol: dict, *, actor_type: str, actor_id: str, actor_name: str, reason: str = "") -> int:
    from spoolwarden.enterprise import policy
    doc_bytes = policy._render_xml(norm_pol)
    source_settings, group_rules = _policy_sources_and_rules(norm_pol)
    dv = norm_pol.get("devices") or {}
    device_roles = {k: str(dv.get(k) or policy.DEFAULTS["devices"][k]).strip() for k in policy.DEVICE_ROLE_KEYS}
    return _repos().policy.append_version(
        tx, document=doc_bytes.decode("utf-8"), document_sha256=hashlib.sha256(doc_bytes).digest(),
        typed_cols=_policy_typed_cols(norm_pol), source_settings=source_settings, group_rules=group_rules,
        device_roles=device_roles, actor_type=actor_type, actor_id=actor_id, actor_name=actor_name, reason=reason,
    )


class _StaleForm(Exception):
    """The form's policy version is not the stored one (RTA-X0009). Raised inside the write transaction, so it rolls
    back, and answered by `_stale_form_answer` outside it, where the refused row is written in a transaction of its
    own (an event queued in the rolled-back one was lost with it)."""

    def __init__(self, opened: int, stored: int) -> None:
        super().__init__(opened, stored)
        self.opened = opened
        self.stored = stored


@contextmanager
def _stale_form_answer(updates: dict, actor: dict):
    try:
        yield
    except _StaleForm as e:
        _helper_event("enterprise.policy_changed", {"type": "hub"},
                      {"setting": ",".join(sorted(updates)), "state": "refused",
                       "changes": f"stale form (version {e.opened}, stored {e.stored})"}, actor)
        raise Refused(409, "The Enterprise policy was changed since this form was opened. Reload it and make your "
                           "change again; nothing was saved.",
                      code="policy_changed", field="policy_version", policy_version=e.stored) from None


def _validate_admins_local_only_policy(new_pol: dict, all_users: list) -> None:
    from spoolwarden.enterprise import policy
    toggles = new_pol.get("toggles") or {}
    if not bool(toggles.get("admins_local_only", False)):
        return
    non_local_admins = [u.username for u in all_users if u.active and u.admin_class and u.source != "local"]
    if non_local_admins:
        raise policy.PolicyError("Cannot enable admins_local_only while active non-local accounts hold an "
                                 "administrator-class role: " + ", ".join(sorted(non_local_admins)))
    if not bool(toggles.get("local_accounts", True)):
        raise policy.PolicyError("Cannot disable local_accounts while admins_local_only is enabled")
    if not policy.builtin_admin_exists([_user_rec_dict(u) for u in all_users], admins_local_only=True):
        raise policy.PolicyError("Cannot enable admins_local_only without at least one active local administrator "
                                 "holding the built-in administrator role")


def _ldap_fresh_bind_password(req: dict, cur: dict, new_pol: dict, *, has_ldap_pw: bool = False) -> str:
    from spoolwarden.enterprise import ldap_auth
    fresh = req.get("ldap_bind_password")
    if fresh is not None and (not isinstance(fresh, str) or not fresh or len(fresh) > 512):
        raise Refused(400, "ldap_bind_password must be a non-empty string", field="ldap_bind_password")
    new_ldap = new_pol.get("ldap") or {}
    changes = {k: new_ldap.get(k) for k in ldap_auth.TARGET_FIELDS}
    if not fresh and ldap_auth.retargets(cur.get("ldap") or {}, changes) and has_ldap_pw:
        _helper_event("enterprise.policy_changed", {"type": "hub"},
                      {"setting": "ldap", "state": "refused", "changes": "LDAP re-target without a fresh bind password"},
                      _caller_actor())
        raise Refused(400, "ldap_bind_password is required when changing the LDAP server URL, TLS settings or bind DN",
                      field="ldap_bind_password")
    return fresh or ""


def _prepare_policy_update(req: dict) -> tuple[dict, dict, dict, dict, str, bool]:
    from spoolwarden.enterprise import policy, siem
    try:
        updates = siem.policy_updates(req)
    except siem.SectionError as e:
        raise Refused(400, str(e), field=e.section) from None
    if not updates:
        raise Refused(400, "at least one policy section is required", field="policy")
    pol_req = req.get("policy") if isinstance(req.get("policy"), dict) else {}
    for asked in (req, pol_req, {"toggles": updates.get("toggles") or {}}):
        if phr := policy.phishing_resistant_toggle_problem(asked):
            raise Refused(400, phr, field="toggles")
    for asked in (req, pol_req, {"sessions": updates.get("sessions")}):
        if win := policy.root_op_window_problem(asked):
            raise Refused(400, win, field="sessions")
    demo.stop()
    with _store().read.helper() as rtx:
        cur, all_users = _pg_load_policy(rtx), _repos().users.list_users(rtx)
        has_ldap_pw = bool(_repos().secrets.get_config_secret(rtx, "ldap_bind_pw"))
    mtls_before = bool((cur.get("toggles") or {}).get("mtls_enabled"))
    norm_pol, new_pol, fresh_pw = _merge_validated(req, updates, pol_req, cur, all_users, has_ldap_pw)
    return updates, cur, norm_pol, new_pol, fresh_pw, mtls_before


def _merge_validated(req: dict, updates: dict, pol_req: dict, cur: dict, all_users: list, has_ldap_pw: bool):
    """The request's sections laid over `cur`, checked and normalized: (norm_pol, new_pol, fresh bind password). The
    one place a change is merged: `_enterprise_policy_set` runs it again over the stored policy when another change
    landed between its first read and its write lock, so a section nobody asked to change is never put back."""
    from spoolwarden.enterprise import policy, siem
    from spoolwarden.enterprise.policy import evaluator
    new_pol = siem.merged_policy(cur, updates)
    for src_t in (pol_req.get("toggles"), req.get("toggles")):
        if isinstance(src_t, dict) and "admins_local_only" in src_t:
            new_pol.setdefault("toggles", {})["admins_local_only"] = bool(src_t["admins_local_only"])
    fresh_pw = _ldap_fresh_bind_password(req, cur, new_pol, has_ldap_pw=has_ldap_pw)
    try:
        siem.check_target(new_pol.get("siem") or {})
        if wa_err := evaluator.validate_webauthn_config(new_pol.get("webauthn") or {}):
            raise Refused(400, wa_err, field="webauthn")
        _validate_admins_local_only_policy(new_pol, all_users)
        policy.validate_policy_change(new_pol, [_user_rec_dict(u) for u in all_users], current_toggles=cur.get("toggles") or {})
        norm_pol = policy._normalize_policy(new_pol)
        norm_pol.setdefault("toggles", {})["admins_local_only"] = bool((new_pol.get("toggles") or {}).get("admins_local_only", False))
    except (policy.PolicyError, ValueError) as e:
        _helper_event("enterprise.policy_changed", {"type": "hub"},
                      {"setting": ",".join(sorted(updates)), "state": "refused", "changes": str(e)[:300]}, _caller_actor())
        raise Refused(400, str(e)) from e
    return norm_pol, new_pol, fresh_pw


def _enterprise_policy_set(req: dict) -> dict:
    from spoolwarden.enterprise import policy, secrets_store, siem
    from spoolwarden.enterprise.store import break_glass
    opened_on = req.get("policy_version")
    if opened_on is not None and opened_on < 0:
        raise Refused(400, "policy_version must be a whole number of 0 or more", field="policy_version")
    updates, cur, norm_pol, _, fresh_bind_pw, mtls_before = _prepare_policy_update(req)
    actor = _caller_actor()
    actor_type = "user" if actor.get("type") == "user" else "cli"
    with _stale_form_answer(updates, actor), _helper_write_tx() as tx:
        # the policy save lock first, before any read: the version compared below and the policy merged over are
        # what this save stores over, with or without an active built-in administrator to lock (RTA-X0009)
        _repos().policy.lock_saves(tx)
        _repos().users.lock_active_builtin_admins(tx)
        locked_users = [_user_rec_dict(u) for u in _repos().users.list_users(tx, include_inactive=False)]
        locked_cur = _pg_load_policy(tx)
        if opened_on is not None:
            # the form says which version it showed (RTA-X0009): a save on an older one would put back what another
            # change set since, so it is refused and nothing is saved; without the field the merge below stands
            doc = _repos().policy.current(tx)
            stored = doc.version if doc is not None else 0
            if stored != opened_on:
                raise _StaleForm(opened_on, stored)
        if locked_cur != cur:
            # another change landed after the first read: merge over what is stored now, not over the stale copy
            pol_req = req.get("policy") if isinstance(req.get("policy"), dict) else {}
            has_ldap_pw = bool(_repos().secrets.get_config_secret(tx, "ldap_bind_pw"))
            norm_pol, _, fresh_bind_pw = _merge_validated(
                req, updates, pol_req, locked_cur, _repos().users.list_users(tx), has_ldap_pw)
            cur = locked_cur
            mtls_before = bool((cur.get("toggles") or {}).get("mtls_enabled"))
        if break_glass.is_active():
            stored_on = {k for k in policy.BREAK_GLASS_OVERLAY_KEYS if (locked_cur.get("toggles") or {}).get(k)}
            overlaid = [k for k in policy.BREAK_GLASS_OVERLAY_KEYS if k in stored_on and not norm_pol["toggles"].get(k)]
            if overlaid:
                _helper_event("enterprise.policy_changed", {"type": "hub"},
                              {"setting": ",".join(sorted(updates)), "state": "refused",
                               "changes": f"break-glass overlay ({', '.join(overlaid)} off)"}, actor)
                raise Refused(400, f"break-glass is on, and this save would store its overlay ({', '.join(overlaid)} off) as the policy; nothing was saved")
        if policy.policy_takes_admin_sign_in_to_zero(locked_cur.get("toggles") or {}, norm_pol, locked_users):
            _helper_event("enterprise.policy_changed", {"type": "hub"},
                          {"setting": ",".join(sorted(updates)), "state": "refused",
                           "changes": policy.LAST_ADMIN_POLICY_REFUSAL[:300]}, actor)
            raise Refused(400, policy.LAST_ADMIN_POLICY_REFUSAL)
        old_rp_id = str((locked_cur.get("webauthn") or {}).get("rp_id") or "").strip().lower()
        new_rp_id = str((norm_pol.get("webauthn") or {}).get("rp_id") or "").strip().lower()
        if old_rp_id != new_rp_id:
            creds_repo = _repos().credentials
            count = creds_repo.count_webauthn_credentials(tx, exclude_rp_id=new_rp_id)
            if count > 0:
                if req.get("retire_passkeys") is not True:
                    raise Refused(
                        409,
                        f"Cannot change WebAuthn RP ID while {count} passkey(s) are registered",
                        code="webauthn_rp_id_in_use",
                        field="webauthn",
                    )
                retired = creds_repo.retire_webauthn_for_other_rp_ids(tx, new_rp_id)
                affected_uids: set[str] = set()
                for item in retired or ():
                    if isinstance(item, dict):
                        uid = str(item.get("user_id") or "")
                        cred_id = str(item.get("credential_id") or item.get("id") or "")
                        uname = str(item.get("username") or "")
                    elif isinstance(item, (tuple, list)):
                        cred_id = str(item[0] or "") if len(item) > 0 else ""
                        uid = str(item[1] or "") if len(item) > 1 else ""
                        uname = str(item[2] or "") if len(item) > 2 else ""
                    elif isinstance(item, str):
                        uid, cred_id, uname = item, "", ""
                    else:
                        uid = str(getattr(item, "user_id", "") or "")
                        cred_id = str(getattr(item, "credential_id", None) or getattr(item, "id", "") or "")
                        uname = str(getattr(item, "username", "") or "")
                    if uid:
                        affected_uids.add(uid)
                        tx.event(
                            "auth.factor_revoked",
                            {"type": "hub", "id": uid, "name": uname or uid},
                            actor,
                            {
                                "target": uname or uid,
                                "credential_id": cred_id,
                                "type": "webauthn",
                                "reason": "rp_id_changed",
                            },
                        )
                for uid in affected_uids:
                    _repos().sessions.clear_seals(tx, user_id=uid)
        saved_version = _pg_save_policy(tx, norm_pol, actor_type=actor_type, actor_id=str(actor.get("id") or ""),
                        actor_name=str(actor.get("name") or ""), reason=",".join(sorted(updates)))
        if fresh_bind_pw:
            enc = secrets_store.encrypt_secret("ldap_bind_pw", fresh_bind_pw)
            _repos().secrets.set_config_secret(tx, "ldap_bind_pw", enc, actor.get("name") or actor.get("id") or "root")
        tx.event("enterprise.policy_changed", {"type": "hub"}, actor,
                 {"setting": ",".join(sorted(updates)), "state": "saved",
                  **({"changes": ch} if (ch := siem.policy_changes(cur, norm_pol)) else {})})
    policy.remember_network_policy(norm_pol)
    if bool((norm_pol.get("toggles") or {}).get("mtls_enabled")) != mtls_before:
        _restart_kit()
    _apply_for_egress(cur, norm_pol)
    return {"policy": norm_pol, "policy_version": saved_version}


def _roles_in_use_pg(tx) -> set[str]:
    used = {str(u.role_id) for u in _repos().users.list_users(tx, include_inactive=True) if u.role_id}
    used |= {str(a.role_id) for a in _repos().service_accounts.list_accounts(tx, include_inactive=True) if a.role_id}
    pol = _pg_load_policy(tx)
    used |= {str(v) for v in (pol.get("devices") or {}).values() if v}
    for section in ("ldap", "saml", "oidc"):
        cfg = pol.get(section) or {}
        used |= {str(v) for v in (cfg.get("group_map") or {}).values() if v}
        used |= {str(r.get("role")) for r in (cfg.get("group_rules") or []) if isinstance(r, dict) and r.get("role")}
        if cfg.get("default_role"):
            used.add(str(cfg["default_role"]))
    return used


def _role_create(req: dict, role_id: str, rbac) -> dict:
    name, sections = req.get("name"), req.get("sections")
    if name is not None and not isinstance(name, str):
        raise Refused(400, "name must be a string", field="name")
    if sections is not None and not isinstance(sections, dict):
        raise Refused(400, "sections must be an object", field="sections")
    functions = req.get("functions") if req.get("functions") is not None else req.get("overrides")
    if functions is not None and not isinstance(functions, dict):
        raise Refused(400, "functions must be an object", field="functions")
    sec_levels, fn_overrides = rbac._normalize_sections(sections), rbac._normalize_functions(functions)
    with _helper_write_tx() as tx:
        rec = _repos().roles.create_role(tx, role_id=role_id, name=name or role_id, sections=sec_levels, functions=fn_overrides)
        tx.event("enterprise.role_changed", {"type": "hub", "id": rec.id}, _caller_actor(), {"role": rec.id, "action": "created"})
    return {"role": _role_rec_dict(rec)}


def _role_update(req: dict, role_id: str, rbac) -> dict:
    sections = req.get("sections")
    if sections is not None and not isinstance(sections, dict):
        raise Refused(400, "sections must be an object", field="sections")
    functions = req.get("functions") if "functions" in req else req.get("overrides")
    if functions is not None and not isinstance(functions, dict):
        raise Refused(400, "functions must be an object", field="functions")
    with _store().read.helper() as rtx:
        existing = _repos().roles.get_role(rtx, role_id)
        if existing is None:
            if "baseline" in req:
                raise Refused(409, "Role changed. Reload roles and review the changes before saving.")
            raise Refused(404, f"role {role_id!r} not found", field="id")
        if existing.builtin:
            raise Refused(400, f"built-in role {role_id!r} cannot be modified", field="id")
        admins_local = _pg_admins_local_only(rtx)
        all_users = _repos().users.list_users(rtx, include_inactive=True) if admins_local else []
    merged_sec = dict(existing.sections or {})
    if sections is not None:
        for sec, lvl in sections.items():
            if sec not in rbac.SECTIONS:
                raise rbac.RoleError(f"Unknown section: {sec!r}")
            merged_sec[sec] = rbac._coerce_level(lvl)
    merged_fn = rbac._normalize_functions(functions) if functions is not None else dict(existing.functions or {})
    cand_perms = rbac.permission_levels(merged_sec, merged_fn)
    if admins_local and rbac.is_admin_permissions(cand_perms):
        non_local = sorted(u.username for u in all_users if u.source != "local" and u.role_id == role_id)
        if non_local:
            raise Refused(403, f"admins_local_only is enabled: making role {role_id!r} administrator-class would "
                               f"affect non-local account(s): {', '.join(non_local)}", code="admins_local_only")
    with _helper_write_tx() as tx:
        if "baseline" in req:
            roles = _repos().roles
            current = roles.get_role(tx, role_id) if roles.lock_role(tx, role_id) else None
            if current is None or _role_baseline(current) != req["baseline"]:
                raise Refused(409, "Role changed. Reload roles and review the changes before saving.")
        rec = _repos().roles.update_role(tx, role_id, name=req.get("name"),
                                         sections=merged_sec if sections is not None else None,
                                         functions=merged_fn if functions is not None else None)
        tx.event("enterprise.role_changed", {"type": "hub", "id": rec.id}, _caller_actor(), {"role": rec.id, "action": "updated"})
    return {"role": _role_rec_dict(rec)}


def _enterprise_role_op(req: dict) -> dict:
    from spoolwarden.enterprise import rbac
    from spoolwarden.enterprise.store import errors as store_errors
    action = _text(req, "action", 32, word=True)
    if action not in ("list", "create", "update", "delete"):
        raise Refused(400, f"unknown role action {action!r}", field="action")
    if action == "list":
        with _store().read.helper() as tx:
            return {"roles": [dict(_role_rec_dict(r), baseline=_role_baseline(r))
                              for r in _repos().roles.editor_roles(tx)]}
    raw_id = req.get("id") if req.get("id") is not None else req.get("role_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise Refused(400, "role id is required", field="id")
    role_id = raw_id.strip()
    demo.stop()
    try:
        if action == "create":
            return _role_create(req, role_id, rbac)
        if action == "update":
            return _role_update(req, role_id, rbac)
        with _store().read.helper() as rtx:
            existing = _repos().roles.get_role(rtx, role_id)
            if existing is None:
                raise Refused(404, f"role {role_id!r} not found", field="id")
            if existing.builtin:
                raise Refused(400, f"built-in role {role_id!r} cannot be deleted", field="id")
            if role_id in _roles_in_use_pg(rtx):
                raise Refused(400, f"role {role_id!r} is currently in use")
        with _helper_write_tx() as tx:
            _repos().roles.delete_role(tx, role_id)
            tx.event("enterprise.role_changed", {"type": "hub", "id": role_id}, _caller_actor(), {"role": role_id, "action": "deleted"})
        return {}
    except Refused:
        raise
    except (rbac.RoleError, store_errors.ConstraintViolation, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e


_POL_RO = AccessRule(min_role="enterprise.toggles", allow_local_setup=True, step_up=False, allow_setup_code=True)
_POL_RW = AccessRule(min_role="enterprise.toggles", allow_local_setup=True, step_up=True, allow_setup_code=True)
_ROLE_RW = AccessRule(min_role="enterprise.roles", allow_local_setup=True, step_up=True, allow_setup_code=True)

OP_SPECS: tuple[OpSpec, ...] = (
    OpSpec("enterprise_get", {}, _POL_RO, _enterprise_get),
    OpSpec("enterprise_policy_set", {
        "policy": _n_obj,
        **{k: _n_obj for k in ("toggles", "sessions", "password", "ldap", "saml", "oidc", "siem",
                               "acme", "network", "devices", "step_up", "sso", "service_accounts", "webauthn")},
        "ldap_bind_password": _n_raw(1024),
        "retire_passkeys": _n_flag,
        "policy_version": _n_int,
    }, _POL_RW, _enterprise_policy_set, "enterprise.policy_changed"),
    OpSpec("enterprise_role_op", {
        "action": _n_choice("list", "create", "update", "delete"), "id": _n_text(64), "role_id": _n_text(64),
        "name": _n_text(100), "sections": _n_obj, "functions": _n_obj, "overrides": _n_obj, "baseline": _n_text(64),
    }, _ROLE_RW, _enterprise_role_op, "enterprise.role_changed"),
)
