"""User CRUD, enterprise secret delegation, and credential listing."""
from __future__ import annotations

import hashlib
from typing import Any

from .. import secrets_store
from ..policy import load_policy
from .external_sync import VALID_SOURCES, _split_issuer_subject, federated_external_id
from .passwords import _hash_password, _validate_new_password
from . import roles_binding as _roles_binding
from .roles_binding import (
    MAX_USERNAME_LEN,
    UserError,
    _check_admin_removal,
    _disable_owned_service_accounts,
    _is_root,
    _strip_ctrl,
    fold_username,
    open_account_read,
    revoke_device_markers,
)

SECRET_KEYS = frozenset(
    {
        "ldap_bind_pw",
        "saml_sp_key",
        "saml_sp_cert",
        "ca_bundle",
        "siem_webhook_secret",
        "oidc_client_secret",
        "scim_token",
        "acme_account_key",
    }
)


def _record_to_dict(rec: Any, *, mfa_enrolled: bool = False, password_changed_at: str = "") -> dict:
    issuer = rec.issuer or ""
    subject = rec.subject or ""
    ext_id = federated_external_id(issuer, subject) if (issuer or subject) else ""
    return {
        "id": rec.id,
        "username": rec.username,
        "role": rec.role_id,
        "admin_class": bool(rec.admin_class),
        "display_name": rec.display_name or "",
        "email": rec.email or "",
        "source": rec.source,
        "issuer": issuer,
        "subject": subject,
        "external_id": ext_id,
        "active": bool(rec.active),
        "must_change_password": bool(rec.must_change_password),
        "mfa_enabled": bool(mfa_enrolled),
        "password_changed_at": password_changed_at,
        "created_at": rec.created_at.isoformat(timespec="seconds") if rec.created_at else "",
        "updated_at": rec.updated_at.isoformat(timespec="seconds") if rec.updated_at else "",
        "last_login_at": rec.last_login_at.isoformat(timespec="seconds") if rec.last_login_at else "",
        "disabled_by": rec.disabled_by or "",
        "scim_managed": bool(getattr(rec, "scim_managed", False)),
    }


def _enrich_user(tx: Any, rec: Any) -> dict:
    from ..store.repos import credentials as creds_repo

    mfa_enrolled = False
    pw_changed_at = ""
    if rec.source == "local":
        metas = creds_repo.list_meta(tx, rec.id, state="active")
        for m in metas:
            if m.type == "password" and m.changed_at:
                pw_changed_at = m.changed_at.isoformat(timespec="seconds")
            elif m.type != "password":
                mfa_enrolled = True
    return _record_to_dict(rec, mfa_enrolled=mfa_enrolled, password_changed_at=pw_changed_at)


def list_users(*, include_inactive: bool = True, session_token: str = "", tx: Any = None) -> list[dict]:
    """Return user accounts from PostgreSQL (`identity.app_user`). In the kit server only the rows the caller's
    session sees (`session_token`, see `open_account_read`)."""
    from ..store.repos import users as users_repo

    if tx is not None:
        rows = users_repo.list_users(tx, include_inactive=include_inactive)
        return [_record_to_dict(r) for r in rows]
    with open_account_read(session_token, what="listing accounts") as rtx:
        rows = users_repo.list_users(rtx, include_inactive=include_inactive)
        return [_record_to_dict(r) for r in rows]


def get_user(user_id: str, *, session_token: str = "", tx: Any = None) -> dict | None:
    """Return a user account by id from PostgreSQL, or None. In the kit server through the caller's session
    (`session_token`): an account that session may not see reads as None."""
    if not user_id:
        return None
    from ..store.repos import users as users_repo

    if tx is not None:
        rec = users_repo.get_by_id(tx, user_id)
        return _enrich_user(tx, rec) if rec is not None else None
    with open_account_read(session_token, what="reading an account") as rtx:
        rec = users_repo.get_by_id(rtx, user_id)
        return _enrich_user(rtx, rec) if rec is not None else None


def get_by_username(username: str, *, session_token: str = "", tx: Any = None) -> dict | None:
    """Return a user account by username (`fold_username`) from PostgreSQL, or None (kit server: as `get_user`)."""
    clean = fold_username(username or "")
    if not clean:
        return None
    from ..store.repos import users as users_repo

    if tx is not None:
        rec = users_repo.get_by_username(tx, clean)
        return _enrich_user(tx, rec) if rec is not None else None
    with open_account_read(session_token, what="reading an account") as rtx:
        rec = users_repo.get_by_username(rtx, clean)
        return _enrich_user(rtx, rec) if rec is not None else None


def create_user(
    username: str,
    role: str,
    password: str | None = None,
    display_name: str = "",
    email: str = "",
    source: str = "local",
    external_id: str = "",
    must_change_password: bool = False,
    active: bool = True,
    *,
    issuer: str | None = None,
    subject: str | None = None,
    tx: Any = None,
) -> dict:
    """Create a local or external user account in PostgreSQL (`identity.app_user`)."""
    from .. import policy as policy_mod
    from .. import store
    from ..store.errors import ConstraintViolation
    from ..store.repos import users as users_repo

    clean_user = _strip_ctrl(username).strip()
    if not clean_user:
        raise UserError("Username cannot be empty")
    if len(clean_user) > MAX_USERNAME_LEN:
        raise UserError(f"Username must be at most {MAX_USERNAME_LEN} characters")
    if source not in VALID_SOURCES:
        raise UserError(f"Invalid user source: {source!r}")
    clean_role = _strip_ctrl(role).strip()
    if not clean_role:
        raise UserError("Role cannot be empty")
    clean_display = _strip_ctrl(display_name)
    clean_email = _strip_ctrl(email)

    def _run(wtx: Any) -> dict:
        # §5.6(b) #5: refuse creating a non-local admin-class account while admins_local_only is enabled.
        try:
            policy_mod.check_admins_local_only_user(source, clean_role, clean_user, tx=wtx)
        except policy_mod.PolicyError as exc:
            raise UserError(str(exc)) from exc

        if source == "local":
            pw_cfg = load_policy(tx=wtx).get("password", {})
            if password is None:
                raise UserError("Password is required for local accounts")
            _validate_new_password(password, pw_cfg, username=clean_user)
            phc = _hash_password(password)
            try:
                rec = users_repo.create_local(
                    wtx,
                    username=clean_user,
                    display_name=clean_display,
                    email=clean_email,
                    role_id=clean_role,
                    phc=phc,
                    must_change_password=bool(must_change_password),
                    active=active is not False,
                )
            except ConstraintViolation as exc:
                raise UserError(str(exc)) from exc
            return _enrich_user(wtx, rec)

        iss, subj = _split_issuer_subject(source, external_id, issuer, subject)
        try:
            rec = users_repo.create_external(
                wtx,
                source=source,  # type: ignore[arg-type]
                issuer=iss,
                subject=subj,
                username=clean_user,
                display_name=clean_display,
                email=clean_email,
                role_id=clean_role,
                active=active is not False,
            )
        except ConstraintViolation as exc:
            raise UserError(str(exc)) from exc
        return _record_to_dict(rec)

    if tx is not None:
        return _run(tx)
    _roles_binding._require_root("creating an account")
    with store.get("helper").write.helper() as wtx:
        return _run(wtx)


def update_user(
    user_id: str,
    *,
    role: str | None = None,
    display_name: str | None = None,
    email: str | None = None,
    active: bool | None = None,
    must_change_password: bool | None = None,
    disabled_by: str = "hub",
    keep_builtin_admin: bool = False,
    tx: Any = None,
) -> dict:
    """Update user metadata or role in PostgreSQL; enforces last-admin, `admins_local_only` (§5.6(b) #5),
    session revocation, and E22(a) device-marker revocation on P7 changes."""
    from .. import policy as policy_mod
    from .. import sessions, store
    from ..store.errors import ConstraintViolation
    from ..store.repos import users as users_repo

    deactivated = False
    role_changed = False

    def _run(wtx: Any) -> dict:
        nonlocal deactivated, role_changed
        if keep_builtin_admin:
            local_only = bool((load_policy(tx=wtx).get("toggles") or {}).get("admins_local_only"))
            users_repo.lock_active_builtin_admins(wtx, local_only=local_only)
        found = users_repo.get_by_id(wtx, user_id)
        if found is None:
            raise UserError(f"User {user_id!r} not found")

        new_role = str(role).strip() if role is not None else found.role_id
        new_active = bool(active) if active is not None else bool(found.active)
        role_changed = new_role != found.role_id
        deactivated = bool(found.active) and not new_active

        if role_changed or new_active:
            try:
                policy_mod.check_admins_local_only_user(found.source, new_role, found.username, tx=wtx)
            except policy_mod.PolicyError as exc:
                raise UserError(str(exc)) from exc

        was_active_admin = bool(found.active) and found.role_id == "administrator"
        will_be_active_admin = new_active and new_role == "administrator"
        if was_active_admin and not will_be_active_admin:
            users_repo.lock_active_builtin_admins(wtx)
            merged = [_record_to_dict(r) for r in users_repo.list_users(wtx, include_inactive=True)]
            _check_admin_removal(_record_to_dict(found), merged, deleting=False, tx=wtx)

        dis_by: str | None = None
        if deactivated:
            dis_by = _strip_ctrl(disabled_by) or "hub"
        elif new_active and not found.active:
            dis_by = ""

        try:
            updated = users_repo.update_user(
                wtx,
                user_id,
                display_name=_strip_ctrl(display_name) if display_name is not None else None,
                email=_strip_ctrl(email) if email is not None else None,
                role_id=new_role if role is not None else None,
                active=new_active if active is not None else None,
                must_change_password=bool(must_change_password) if must_change_password is not None else None,
                disabled_by=dis_by,
            )
        except ConstraintViolation as exc:
            raise UserError(str(exc)) from exc
        return _enrich_user(wtx, updated)

    if tx is not None:
        out = _run(tx)
    else:
        _roles_binding._require_root("changing an account")
        with store.get("helper").write.helper() as wtx:
            out = _run(wtx)

    if deactivated or role_changed:
        try:
            sessions.revoke_user_sessions(user_id)
        except Exception:  # noqa: BLE001 - DB trigger already ended sessions on role change/deactivation
            pass
        revoke_device_markers(user_id)
    if deactivated:
        _disable_owned_service_accounts(user_id, out.get("username", ""))
    return out


def delete_user(user_id: str, *, tx: Any = None) -> None:
    """Delete a user account in PostgreSQL; enforces last-admin guard, revokes sessions & E22(a) device markers."""
    from .. import sessions, store
    from ..store.repos import users as users_repo

    target_dict: dict | None = None

    def _run(wtx: Any) -> None:
        nonlocal target_dict
        found = users_repo.get_by_id(wtx, user_id)
        if found is None:
            raise UserError(f"User {user_id!r} not found")
        target_dict = _record_to_dict(found)
        if found.active and found.role_id == "administrator":
            users_repo.lock_active_builtin_admins(wtx)
            merged = [_record_to_dict(r) for r in users_repo.list_users(wtx, include_inactive=True)]
            _check_admin_removal(target_dict, merged, deleting=True, tx=wtx)
        users_repo.delete_user(wtx, user_id)

    if tx is not None:
        _run(tx)
    else:
        _roles_binding._require_root("deleting an account")
        with store.get("helper").write.helper() as wtx:
            _run(wtx)

    try:
        sessions.revoke_user_sessions(user_id)
    except Exception:  # noqa: BLE001
        pass
    revoke_device_markers(user_id)
    if target_dict is not None:
        _disable_owned_service_accounts(user_id, target_dict.get("username", ""))


# ---------- Enterprise Secrets Delegation ----------

def get_secret(key: str, *, tx: Any = None) -> str | None:
    """Return a decrypted enterprise secret from PostgreSQL, or None."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    if key in secrets_store.CONFIG_SECRET_NAMES:
        return secrets_store.get_config_secret(key, tx=tx)
    if key == "scim_token":
        from .. import store
        from ..store.repos import federation as fed_repo

        if tx is not None:
            raw_hash = fed_repo.scim_token_get_hash(tx)
        else:
            _roles_binding._require_root("reading the SCIM token")
            with store.get("helper").read.helper() as rtx:
                raw_hash = fed_repo.scim_token_get_hash(rtx)
        return raw_hash.hex() if raw_hash is not None else None
    if key == "acme_account_key":
        from .. import acme_client, store
        from ..store.repos import ops as ops_repo

        dir_url = str((load_policy(tx=tx).get("acme") or {}).get("directory_url") or acme_client._DEFAULT_DIRECTORY_URL)
        if tx is not None:
            row = ops_repo.acme_account_get(tx, dir_url)
        else:
            with store.get("service").write.task("acme") as wtx:
                row = ops_repo.acme_account_get(wtx, dir_url)
        if row is None or not row.key_enc:
            return None
        return secrets_store.decrypt_secret("acme_account_key", row.key_enc)
    return None


def set_secret(key: str, value: str, *, updated_by: str = "helper", tx: Any = None) -> None:
    """Encrypt and store an enterprise secret in PostgreSQL."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    if key in secrets_store.CONFIG_SECRET_NAMES:
        secrets_store.set_config_secret(key, str(value), updated_by=updated_by, tx=tx)
        return
    if key == "scim_token":
        from .. import store
        from ..store.repos import federation as fed_repo

        digest = hashlib.sha256(str(value).encode("utf-8")).digest()
        if tx is not None:
            fed_repo.scim_token_set_hash(tx, digest)
            return
        _roles_binding._require_root("setting the SCIM token")
        with store.get("helper").write.helper() as wtx:
            fed_repo.scim_token_set_hash(wtx, digest)
        return
    if key == "acme_account_key":
        from .. import acme_client

        dir_url = str((load_policy(tx=tx).get("acme") or {}).get("directory_url") or acme_client._DEFAULT_DIRECTORY_URL)
        acme_client._store_account_key(str(value), directory_url=dir_url, tx=tx)


def delete_secret(key: str, *, tx: Any = None) -> None:
    """Delete an enterprise secret from PostgreSQL if present."""
    if key not in SECRET_KEYS:
        raise UserError(f"Unknown secret key: {key!r}")
    if key in secrets_store.CONFIG_SECRET_NAMES:
        secrets_store.delete_config_secret(key, tx=tx)
        return
    if key == "scim_token":
        from .. import store
        from ..store.repos import federation as fed_repo

        if tx is not None:
            fed_repo.scim_token_set_hash(tx, None)
            return
        _roles_binding._require_root("removing the SCIM token")
        with store.get("helper").write.helper() as wtx:
            fed_repo.scim_token_set_hash(wtx, None)


def rotate_secrets_master_key(*, updated_by: str = "cli", tx: Any = None) -> int:
    """Rotate the enterprise master KEK and re-encrypt all PostgreSQL `policy.config_secret` and `ops.acme_account`
    rows in one helper transaction."""
    return secrets_store.rotate_all_secrets(updated_by=updated_by, tx=tx)


def list_credentials(
    user_id: str,
    *,
    session_token: str = "",
    cred_type: str | None = None,
    state: str | None = "active",
    tx: Any = None,
) -> list[Any]:
    """Return credential metadata rows for `user_id` via `repos.credentials.list_meta`."""
    from .. import store
    from ..store.repos import credentials as cred_repo

    if tx is not None:
        return list(cred_repo.list_meta(tx, user_id, cred_type=cred_type, state=state))  # type: ignore[arg-type]
    if _is_root():
        with store.get("helper").read.helper() as rtx:
            return list(cred_repo.list_meta(rtx, user_id, cred_type=cred_type, state=state))  # type: ignore[arg-type]
    if session_token:
        token_hash = hashlib.sha256(str(session_token).encode("utf-8")).digest()
        with store.get("service").read.user(token_hash) as (rtx, _row):
            return list(cred_repo.list_meta(rtx, user_id, cred_type=cred_type, state=state))  # type: ignore[arg-type]
    return []
