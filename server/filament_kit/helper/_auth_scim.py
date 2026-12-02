"""SCIM provisioning, connector approver check, LDAP sync, and SSO status helper ops."""

from __future__ import annotations

import hashlib
import hmac

from filament_kit import demo

from ._access_floors import _row_principal
from ._auth_crypto import _mfa_key
from .protocol import Refused, _text
from .tx import (
    _CALLER,
    _caller_actor,
    _helper_write_tx,
    _is_builtin_administrator,
    _pg_get_role,
    _pg_get_toggles,
    _pg_load_policy,
    _pg_role_allows,
    _pg_role_is_subset,
    _repos,
    _sha256_bytes,
    _store,
    _validate_helper_session,
)

_RW = 2
_LDAP_SYNC_FIELDS = ("id", "username", "role", "source", "active", "issuer", "subject", "external_id",
                     "disabled_by", "admin_class", "scim_managed")


def _verify_scim_auth_pg(auth: str) -> bool:
    if not isinstance(auth, str):
        return False
    raw = auth.strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if not raw:
        return False
    with _store().read.helper() as tx:
        return _repos().federation.scim_token_matches(tx, _sha256_bytes(raw))


def _enterprise_scim_op(req: dict) -> dict:
    from filament_kit.enterprise import scim, users
    if not _pg_get_toggles().get("scim_enabled"):
        raise Refused(403, "SCIM provisioning is disabled")
    auth = req.get("auth") or ""
    if not isinstance(auth, str) or not _verify_scim_auth_pg(auth):
        raise Refused(401, "invalid SCIM bearer token")
    action = _text(req, "action", 32, word=True)
    if action not in ("auth", "list", "get", "groups", "create", "delete", "patch"):
        raise Refused(400, f"unknown SCIM action {action!r}", field="action")
    if action == "auth":
        return {}
    try:
        if action == "list":
            start, count, flt = req.get("start_index"), req.get("count"), req.get("filter")
            return {"result": scim.list_users_response(
                start_index=start if isinstance(start, int) and start >= 1 else 1,
                count=min(count, 200) if isinstance(count, int) and count >= 0 else 100,
                filter_expr=flt if isinstance(flt, str) else None,
            )}
        if action == "groups":
            return {"result": scim.list_groups_response()}
        if action == "get":
            return {"user": scim.get_user_response(_text(req, "user_id", 128, word=True))}
        demo.stop()
        client_ip = req["client"] if isinstance(req.get("client"), str) else ""
        if action == "create":
            payload = req.get("payload")
            if not isinstance(payload, dict):
                raise Refused(400, "payload must be an object", field="payload")
            return {"user": scim.create_user_from_scim(payload, client_ip=client_ip)}
        uid = _text(req, "user_id", 128, word=True)
        if action == "delete":
            return {"deleted": scim.delete_user_from_scim(uid, client_ip=client_ip)}
        payload = req.get("payload")
        if not isinstance(payload, dict):
            raise Refused(400, "payload must be an object", field="payload")
        before = scim.get_user_response(uid)
        updated = scim.patch_user_from_scim(uid, payload, client_ip=client_ip)
        role_changed = bool(before is not None and updated is not None and before.get("roles") != updated.get("roles"))
        return {"user": updated, "role_changed": role_changed}
    except (scim.ScimError, users.UserError, ValueError) as e:
        raise Refused(400, str(e)) from e


def _approval_stamp(user_id: str, approved_at: float) -> str:
    msg = f"sw:connector-approval:{user_id}:{float(approved_at):.3f}".encode("utf-8")
    return hmac.new(_mfa_key(create=True), msg, hashlib.sha256).hexdigest()


def _connector_approver_role(role_id: str, pol: dict) -> bool:
    web_role = str(((pol or {}).get("devices") or {}).get("web_role") or "").strip()
    return bool(
        isinstance(role_id, str) and role_id.strip() and web_role
        and _pg_role_allows(role_id, "devices.paired", _RW)
        and _pg_role_is_subset(web_role, role_id)
    )


def _enterprise_approver_check(req: dict) -> dict:
    from filament_kit.enterprise.auth import policy_eval
    uid = _text(req, "user_id", 128, word=True)
    token, recheck, approved_at = req.get("token"), req.get("recheck") is True, req.get("approved_at")
    if recheck:
        approval = req.get("approval")
        if (approved_at is None or not isinstance(approval, str)
                or not hmac.compare_digest(approval.encode("utf-8"), _approval_stamp(uid, approved_at).encode("utf-8"))):
            return {"approver": False}
    elif not (isinstance(token, str) and token.strip()):
        return {"approver": False}
    with _store().read.helper() as tx:
        rec, pol = _repos().users.get_by_id(tx, uid), _pg_load_policy(tx)
    ok = bool(rec is not None and rec.active and _connector_approver_role(rec.role_id, pol))
    if ok and not recheck:
        row = _validate_helper_session(token)
        ok = bool(row is not None and row.user_id == uid and not row.restrictions
                  and policy_eval.floor_ok(_row_principal(row), "admin_function", pol))
        if ok and approved_at is not None:
            return {"approver": True, "approval": _approval_stamp(uid, approved_at)}
    return {"approver": ok}


def _ldap_sync_caller_refused(res: dict) -> bool:
    return res.get("result") == "refused" or (res.get("result") == "admin_refused"
                                              and res.get("reason") == "caller_not_administrator")


def _ldap_sync_refusals(pol: dict, changes: list[dict], caller_role, caller_builtin: bool,
                        caller_user_id: str) -> dict[str, dict]:
    from filament_kit.enterprise import users
    ldap_cfg = pol.get("ldap") or {}
    out: dict[str, dict] = {}
    for ch in changes:
        uid = ch["user_id"]
        target = users.get_user(uid)
        if target is None:
            continue
        current = str(target.get("role") or "")
        why = ""
        if caller_user_id and uid == caller_user_id:
            why = "own_account"
        elif _is_builtin_administrator(current) and not caller_builtin:
            why = "caller_not_administrator"
        elif not caller_builtin and not _pg_role_is_subset(current, caller_role):
            why = "not_subset"
        elif not caller_builtin and isinstance(ch.get("groups"), list) and not target.get("scim_managed"):
            mapped = users.federated_role_for_groups(ldap_cfg, [g for g in ch["groups"] if isinstance(g, str)])
            if mapped != current and _pg_get_role(mapped) is not None and not _pg_role_is_subset(mapped, caller_role):
                why = "not_subset"
        if why:
            out[uid] = {"result": "admin_refused" if why == "caller_not_administrator" else "refused",
                        "role": current, "reason": why}
    return out


def _enterprise_ldap_sync_op(req: dict) -> dict:
    from filament_kit.enterprise import policy as policy_mod, scheduler, users
    if not _pg_get_toggles().get("ldap_sso"):
        raise Refused(403, "LDAP sign-in is off")
    action = _text(req, "action", 32, word=True)
    if action == "accounts":
        offset = req.get("offset") if isinstance(req.get("offset"), int) and req["offset"] >= 0 else 0
        limit = req.get("limit") if isinstance(req.get("limit"), int) and 1 <= req["limit"] <= 500 else 500
        accounts = [u for u in users.list_users() if u.get("source") == "ldap"]
        page = accounts[offset:offset + limit]
        return {"accounts": [{k: u.get(k) for k in _LDAP_SYNC_FIELDS} for u in page], "more": offset + len(page) < len(accounts)}
    if action != "apply":
        raise Refused(400, f"unknown LDAP sync action {action!r}", field="action")
    demo.stop()
    changes = req.get("changes") or []
    for ch in changes:
        groups = ch.get("groups")
        if (not isinstance(ch.get("user_id"), str) or ch.get("reason") not in (None, "disabled")
                or (ch.get("deactivate") is not True and ch.get("reactivate") is not True
                    and not (isinstance(groups, list) and all(isinstance(g, str) for g in groups)))):
            raise Refused(400, "each change is {user_id, deactivate: true}, {user_id, reactivate: true} or "
                               "{user_id, groups: [...]}", field="changes")
    role, caller_user_id = _CALLER.get("role"), str(_CALLER.get("user_id") or "")
    caller_builtin = not role or _is_builtin_administrator(role)
    pol = policy_mod.load_policy()
    refused = _ldap_sync_refusals(pol, changes, role, caller_builtin, caller_user_id)
    allowed = [ch for ch in changes if ch["user_id"] not in refused]
    results = scheduler.apply_ldap_changes(pol, allowed, caller_builtin=caller_builtin,
                                           caller_role_id=str(role or ""), caller_user_id=caller_user_id) if allowed else {}
    results.update(refused)
    names = {uid: str((users.get_user(uid) or {}).get("username") or uid) for uid, res in results.items()
             if _ldap_sync_caller_refused(res)}
    if names:
        with _helper_write_tx() as tx:
            for uid, name in names.items():
                res = results[uid]
                tx.event("enterprise.user_changed", {"type": "hub", "id": uid, "name": name}, _caller_actor(),
                         {"target": name, "action": "ldap_sync_refused", "role": res.get("role") or "", "reason": res.get("reason") or ""})
    return {"results": results}


def _enterprise_sso_status(req: dict) -> dict:
    with _store().read.helper() as tx:
        token_hash = _repos().federation.scim_token_get_hash(tx)
    return {"scim_token_set": bool(token_hash)}


def _enterprise_admin_sign_in_check(req: dict) -> dict:
    from filament_kit.enterprise import users as ent_users
    ent_users.check_admin_sign_in("service_start")
    return {}
