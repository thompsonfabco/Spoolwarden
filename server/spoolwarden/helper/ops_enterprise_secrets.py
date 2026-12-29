"""Key, passphrase, enterprise secret, SAML SP key, and service-account helper ops."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
import ipaddress
import secrets

from spoolwarden import demo
from spoolwarden.core.plugins import AccessRule, OpSpec

from .protocol import (
    _CERT_SECRETS,
    _ENTERPRISE_SECRETS,
    Refused,
    _n_choice,
    _n_flag,
    _n_ignored,
    _n_int,
    _n_list,
    _n_raw,
    _n_role,
    _n_secret_name,
    _n_text,
    _text,
)
from .tx import (
    _CALLER,
    _caller_actor,
    _emit_settings_changed,
    _enterprise_enabled,
    _helper_write_tx,
    _is_builtin_administrator,
    _pg_load_policy,
    _repos,
    _sha256_bytes,
    _store,
    _utc_now,
)

_DELEGATED_MAX_DAYS_DEFAULT = 90
_DEDICATED_SECRET_OPS = {
    "ca_bundle": "cert_ca_bundle",
    "saml_sp_key": "enterprise_saml_sp_key",
    "saml_sp_cert": "enterprise_saml_sp_key",
    "acme_account_key": "cert_acme_renew",
}


def _dt_ts(val) -> float | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return float(val.timestamp())
    return float(val)


def _sa_rec_dict(rec) -> dict:
    return {
        "id": rec.id, "name": rec.name, "role": rec.role_id, "owner_id": rec.owner_id or "",
        "created_by": rec.created_by, "created_at": _dt_ts(rec.created_at), "expires_at": _dt_ts(rec.expires_at),
        "active": bool(rec.active), "last_used_at": _dt_ts(rec.last_used_at),
        "allowed_cidrs": list(rec.allowed_cidrs or ()), "disabled_reason": rec.disabled_reason,
    }


def _delegated_caller() -> bool:
    role = _CALLER.get("role")
    return isinstance(role, str) and bool(role.strip()) and not _is_builtin_administrator(role)


def _delegated_max_days(pol: dict) -> int:
    from spoolwarden.enterprise.service_accounts import MAX_LIFETIME_DAYS
    sect = pol.get("service_accounts") if isinstance(pol.get("service_accounts"), dict) else {}
    raw = sect.get("delegated_max_days", pol.get("service_accounts_delegated_max_days"))
    if isinstance(raw, bool):
        return _DELEGATED_MAX_DAYS_DEFAULT
    try:
        days = int(raw) if raw is not None else _DELEGATED_MAX_DAYS_DEFAULT
    except (TypeError, ValueError):
        return _DELEGATED_MAX_DAYS_DEFAULT
    return max(1, min(days, MAX_LIFETIME_DAYS))


def _multiuser_on() -> bool:
    if not _enterprise_enabled():
        return False
    return bool(_pg_load_policy().get("toggles", {}).get("multiuser_login"))


def _key_change():
    """In the database (S08): one write that the key's change and its settings.changed event join (T05-4)."""
    from spoolwarden import moved_store
    return moved_store.write() if moved_store.in_database("S08") else contextlib.nullcontext()


def _key_set(req: dict) -> dict:
    from spoolwarden import cli
    key = _text(req, "key", 400, word=True)    # checked before the write opens
    with _key_change():
        cli.write_key(key)
        _emit_settings_changed(group="ai", names="anthropic_key")
    return {}


def _key_remove(req: dict) -> dict:
    from spoolwarden import cli
    with _key_change():
        removed = cli.remove_key()
        if removed:
            _emit_settings_changed(group="ai", names="anthropic_key")
    return {"removed": removed}


def _passphrase_set(req: dict) -> dict:
    from spoolwarden import cli
    v = req.get("passphrase")
    if not isinstance(v, str) or len(v) > 1024:
        raise Refused(400, "passphrase must be text", field="passphrase")
    try:
        cli.write_passphrase(v)
    except cli.GroupMissing as e:
        raise Refused(500, f"{e}; nothing was changed") from None
    except ValueError as e:
        raise Refused(400, str(e), field="passphrase") from None
    _emit_settings_changed(group="web", names="web_passphrase")
    return {}


def _enterprise_secret_set(req: dict) -> dict:
    from spoolwarden.enterprise import secrets_store
    name = _text(req, "name", 64, word=True)
    if name not in _ENTERPRISE_SECRETS or name in _CERT_SECRETS:
        raise Refused(400, f"unknown enterprise secret {name!r}", field="name")
    if name in _DEDICATED_SECRET_OPS:
        raise Refused(400, f"{name} is set only through the {_DEDICATED_SECRET_OPS[name]} op", field="name")
    demo.stop()
    updated_by = _CALLER.get("username") or _CALLER.get("user_id") or "root"
    deleting = req.get("delete") is True
    val = req.get("value")
    if not deleting:
        if val is None:
            raise Refused(400, "value is required (or delete: true)", field="value")
        if not isinstance(val, str) or not val:
            raise Refused(400, "value must be a non-empty string", field="value")
    try:
        with _helper_write_tx() as tx:
            if name == "scim_token":
                _repos().federation.scim_token_set_hash(tx, None if deleting else _sha256_bytes(val))
            elif deleting:
                _repos().secrets.delete_config_secret(tx, name)
            else:
                enc = secrets_store.encrypt_secret(name, val)
                _repos().secrets.set_config_secret(tx, name, enc, updated_by)
    except (secrets_store.SecretsError, ValueError) as e:
        raise Refused(400, str(e)) from e
    return {}


def _enterprise_saml_sp_key(req: dict) -> dict:
    from spoolwarden.enterprise import saml_auth
    demo.stop()
    cert_pem, _ = saml_auth.ensure_sp_keypair()
    return {"ok": True, "sp_cert": cert_pem}


def _sa_create(req: dict) -> dict:
    from spoolwarden.enterprise.service_accounts import MAX_LIFETIME_DAYS
    name = _text(req, "name", 128)
    role = req.get("role") or "viewer"
    if not isinstance(role, str) or not role.strip():
        raise Refused(400, "role must be a string", field="role")
    if _is_builtin_administrator(role):
        raise Refused(403, "a service account cannot hold the administrator role", field="role")
    raw_exp = req.get("expires_in_days") if req.get("expires_in_days") is not None else req.get("expires_days")
    if raw_exp is None:
        expires_in_days = 90
    elif isinstance(raw_exp, bool) or not isinstance(raw_exp, int) or not 1 <= raw_exp <= MAX_LIFETIME_DAYS:
        raise Refused(400, f"expires_in_days must be a whole number from 1 to {MAX_LIFETIME_DAYS}", field="expires_in_days")
    else:
        expires_in_days = raw_exp
    delegated = _delegated_caller()
    if delegated:
        expires_in_days = min(expires_in_days, _delegated_max_days(_pg_load_policy()))
    raw_cidrs = req.get("allowed_cidrs") if req.get("allowed_cidrs") is not None else req.get("cidr_allowlist")
    cidrs: tuple[str, ...] = ()
    if raw_cidrs is not None:
        if not isinstance(raw_cidrs, (list, tuple)):
            raise Refused(400, "allowed_cidrs must be a list", field="allowed_cidrs")
        try:
            cidrs = tuple(str(ipaddress.ip_network(str(c).strip(), strict=False)) for c in raw_cidrs)
        except ValueError as exc:
            raise Refused(400, f"invalid CIDR: {exc}", field="allowed_cidrs") from exc
    owner_id = _CALLER.get("user_id") or None
    actor_username = (_CALLER.get("username") or "").strip()
    created_by = f"user:{actor_username}" if actor_username else (f"user:{owner_id}" if owner_id else "page")
    if not owner_id and _multiuser_on():
        raise Refused(400, "a service account needs an owner: sign in to make one", field="owner_id")
    raw_token = "fka_" + secrets.token_urlsafe(32)
    with _helper_write_tx() as tx:
        rec = _repos().service_accounts.create_account(
            tx, name=name, token_hash=_sha256_bytes(raw_token), role_id=role.strip(),
            owner_id=owner_id, created_by=created_by,
            expires_at=_utc_now() + timedelta(days=expires_in_days), allowed_cidrs=cidrs,
        )
        tx.event(
            "enterprise.service_account_changed", {"type": "hub", "id": rec.id}, _caller_actor(),
            {"target": rec.name, "action": "created", "role": rec.role_id, **({"delegated": "1"} if delegated else {})},
        )
    return {"token": raw_token, "service_account": _sa_rec_dict(rec)}


def _sa_revoke(req: dict) -> dict:
    sa_id = _text(req, "sa_id", 128, word=True)
    with _helper_write_tx() as tx:
        if not _repos().service_accounts.revoke_account(tx, sa_id):
            raise Refused(404, f"service account {sa_id!r} not found", field="sa_id")
        tx.event("enterprise.service_account_changed", {"type": "hub", "id": sa_id},
                 _caller_actor(), {"target": sa_id, "action": "revoked", "role": ""})
    return {"revoked": True}


def _enterprise_service_account_op(req: dict) -> dict:
    from spoolwarden.enterprise.store import errors as store_errors
    from .ops_enterprise_policy import _hub_list_filter
    action = _text(req, "action", 32, word=True)
    if action not in ("list", "create", "revoke"):
        raise Refused(400, f"unknown service account action {action!r}", field="action")
    if action == "list":
        with _store().read.helper() as tx:
            rows = _repos().service_accounts.list_accounts(tx)
            visible = _hub_list_filter(tx)
            if visible is not None:
                rows = [a for a in rows if visible("", a.role_id, cli_key=not a.owner_id and str(a.created_by or "") == "cli")]
            return {"service_accounts": [_sa_rec_dict(a) for a in rows]}
    demo.stop()
    try:
        return _sa_create(req) if action == "create" else _sa_revoke(req)
    except Refused:
        raise
    except (store_errors.ConstraintViolation, ValueError, KeyError) as e:
        raise Refused(400, str(e)) from e


_ADMIN_RULE = AccessRule(min_role="administrator", allow_local_setup=True, step_up=True, allow_setup_code=True)
_SA_RULE = AccessRule(min_role="enterprise.users", allow_local_setup=True, step_up=True, allow_setup_code=True)

OP_SPECS: tuple[OpSpec, ...] = (
    OpSpec("key_set", {"key": _n_raw(400)}, _ADMIN_RULE, _key_set, "settings.changed"),
    OpSpec("key_remove", {}, _ADMIN_RULE, _key_remove, "settings.changed"),
    OpSpec("passphrase_set", {"passphrase": _n_raw(1024)}, _ADMIN_RULE, _passphrase_set, "settings.changed"),
    OpSpec("enterprise_secret_set", {"name": _n_secret_name, "value": _n_raw(), "delete": _n_flag},
           _ADMIN_RULE, _enterprise_secret_set),
    OpSpec("enterprise_saml_sp_key", {}, _ADMIN_RULE, _enterprise_saml_sp_key),
    OpSpec("enterprise_service_account_op", {
        "action": _n_choice("list", "create", "revoke"), "name": _n_text(128), "role": _n_role,
        "expires_in_days": _n_int, "expires_days": _n_int,
        "allowed_cidrs": _n_list(_n_text(64), 64), "cidr_allowlist": _n_list(_n_text(64), 64),
        "created_by": _n_ignored, "owner_id": _n_ignored, "sa_id": _n_text(128),
    }, _SA_RULE, _enterprise_service_account_op, "enterprise.service_account_changed"),
)
