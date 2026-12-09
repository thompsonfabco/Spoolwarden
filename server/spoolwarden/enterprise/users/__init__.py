"""Enterprise user accounts, OWASP PHC scrypt password hashing, PostgreSQL-backed lockout & server-issued
device markers (F-067 / E22a), and secret delegation."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from . import crud as _crud
from . import external_sync as _external_sync
from . import passwords as _passwords
from . import roles_binding as _roles_binding
from .crud import SECRET_KEYS, _record_to_dict
from .external_sync import VALID_SOURCES
from .passwords import SCRYPT
from .roles_binding import (
    ADMIN_ACCOUNT_MAX_FAILS,
    ADMIN_ACCOUNT_WINDOW_S,
    ADMIN_BACKOFF_BASE_S,
    ADMIN_BACKOFF_CAP_S,
    ADMIN_FAIL_HORIZON_S,
    ADMIN_KNOWN_LANE_CEILING,
    ADMIN_MAX_DELAY_S,
    ADMIN_PREFIX_FACTOR,
    ADMIN_SIGN_IN_CHECK,
    ADMIN_SIGN_IN_CONDITION,
    ADMIN_TARPIT_CAP_S,
    ADMIN_TARPIT_STEP_S,
    DEVICE_COOKIE,
    DEVICE_HEADER,
    KNOWN_NETWORK_TTL_S,
    MAX_KNOWN_ADDRESSES_PER_USER,
    MAX_KNOWN_NETWORKS_PER_USER,
    MAX_USERNAME_LEN,
    AuthError,
    LastBuiltinAdministrator,
    UserError,
    _check_admin_removal,
    account_lock,
    admin_sign_in_condition_raised,
    check_admin_sign_in,
    clean_device_marker,
    clear_account_lockout,
    clear_reservations,
    clear_user_fails,
    client_network,
    device_marker_known,
    federated_role_for_groups,
    fold_username,
    issue_device_marker,
    lockout_key_for_account,
    lockout_key_for_dn,
    lockout_key_for_name,
    login_precheck,
    new_device_marker,
    open_account_read,
    raise_admin_sign_in_condition,
    refund_attempt,
    remember_network,
    reserve_attempt,
    revoke_device_markers,
)


def _strip_ctrl(val: str | None) -> str:
    return _roles_binding._strip_ctrl(val)


def _is_root() -> bool:
    return _roles_binding._is_root()


def _require_root(what: str) -> None:
    _roles_binding._require_root(what)


def _tarpit_s(account_fails: int, lock_max: int) -> float:
    return _roles_binding._tarpit_s(account_fails, lock_max)


def _hash_password(password: str) -> str:
    return _passwords._hash_password(password)


def _verify_password(password: str, stored: str) -> bool:
    return _passwords._verify_password(password, stored)


def needs_rehash(stored: str) -> bool:
    return _passwords.needs_rehash(stored)


def dummy_verify(password: object) -> None:
    _passwords.dummy_verify(password)


def _validate_new_password(
    password: object,
    pw_cfg: dict,
    *,
    min_len_override: int | None = None,
    history_hashes: list[str] | tuple[str, ...] = (),
    username: str = "",
) -> None:
    _passwords._validate_new_password(
        password, pw_cfg, min_len_override=min_len_override, history_hashes=history_hashes, username=username
    )


def set_password(
    user_id: str,
    password: str,
    min_length: int | None = None,
    *,
    keep_session_id: str | None = None,
    tx: Any = None,
) -> None:
    _passwords.set_password(user_id, password, min_length, keep_session_id=keep_session_id, tx=tx)


def verify_local_password(user_id: str, password: str, *, tx: Any = None) -> bool:
    return _passwords.verify_local_password(user_id, password, tx=tx)


def is_password_expired(user: dict, max_age_days: int) -> bool:
    return _passwords.is_password_expired(user, max_age_days)


def federated_external_id(issuer: str, subject: str) -> str:
    return _external_sync.federated_external_id(issuer, subject)


def configured_issuer(source: str, pol: dict | None = None) -> str:
    return _external_sync.configured_issuer(source, pol=pol)


def federated_subject(user: dict, issuer: str | None = None) -> str:
    return _external_sync.federated_subject(user, issuer=issuer)


def external_id_matches(user: dict, source: str, external_id: str) -> bool:
    return _external_sync.external_id_matches(user, source, external_id)


def subject_matches(user: dict, subject: str, issuer: str | None = None) -> bool:
    return _external_sync.subject_matches(user, subject, issuer=issuer)


def ldap_dn(user: dict, server: str) -> str | None:
    return _external_sync.ldap_dn(user, server)


def find_external_user(
    source: str,
    external_id: str = "",
    *,
    issuer: str | None = None,
    subject: str | None = None,
    session_token: str = "",
    tx: Any = None,
) -> dict | None:
    return _external_sync.find_external_user(
        source, external_id, issuer=issuer, subject=subject, session_token=session_token, tx=tx
    )


def claim_ldap_accounts(old_host: str, *, tx: Any = None) -> list[dict]:
    return _external_sync.claim_ldap_accounts(old_host, tx=tx)


def upsert_external_user(
    source: str,
    external_id: str,
    username: str,
    role: str = "",
    display_name: str = "",
    email: str = "",
    *,
    issuer: str | None = None,
    subject: str | None = None,
    groups: tuple[str, ...] | list[str] = (),
    tx: Any = None,
) -> dict:
    return _external_sync.upsert_external_user(
        source, external_id, username, role, display_name, email, issuer=issuer, subject=subject, groups=groups, tx=tx
    )


def directory_lookup_only(username: str, policy: dict | None = None) -> None:
    _external_sync.directory_lookup_only(username, policy=policy)


def list_users(*, include_inactive: bool = True, session_token: str = "", tx: Any = None) -> list[dict]:
    return _crud.list_users(include_inactive=include_inactive, session_token=session_token, tx=tx)


def get_user(user_id: str, *, session_token: str = "", tx: Any = None) -> dict | None:
    return _crud.get_user(user_id, session_token=session_token, tx=tx)


def get_by_username(username: str, *, session_token: str = "", tx: Any = None) -> dict | None:
    return _crud.get_by_username(username, session_token=session_token, tx=tx)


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
    return _crud.create_user(
        username,
        role,
        password=password,
        display_name=display_name,
        email=email,
        source=source,
        external_id=external_id,
        must_change_password=must_change_password,
        active=active,
        issuer=issuer,
        subject=subject,
        tx=tx,
    )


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
    return _crud.update_user(
        user_id,
        role=role,
        display_name=display_name,
        email=email,
        active=active,
        must_change_password=must_change_password,
        disabled_by=disabled_by,
        keep_builtin_admin=keep_builtin_admin,
        tx=tx,
    )


def delete_user(user_id: str, *, tx: Any = None) -> None:
    _crud.delete_user(user_id, tx=tx)


def get_secret(key: str, *, tx: Any = None) -> str | None:
    return _crud.get_secret(key, tx=tx)


def set_secret(key: str, value: str, *, updated_by: str = "helper", tx: Any = None) -> None:
    _crud.set_secret(key, value, updated_by=updated_by, tx=tx)


def delete_secret(key: str, *, tx: Any = None) -> None:
    _crud.delete_secret(key, tx=tx)


def rotate_secrets_master_key(*, updated_by: str = "cli", tx: Any = None) -> int:
    return _crud.rotate_secrets_master_key(updated_by=updated_by, tx=tx)


def list_credentials(
    user_id: str,
    *,
    session_token: str = "",
    cred_type: str | None = None,
    state: str | None = "active",
    tx: Any = None,
) -> list[Any]:
    return _crud.list_credentials(
        user_id, session_token=session_token, cred_type=cred_type, state=state, tx=tx
    )
