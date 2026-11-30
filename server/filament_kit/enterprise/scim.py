"""SCIM 2.0 user and group provisioning over PostgreSQL repositories with separate issuer/subject (F-087)."""
from __future__ import annotations

import hashlib
from typing import Literal

from . import ldap_auth, policy, service_accounts
from .store import get as get_store
from .store.errors import ConstraintViolation, StoreError
from .store.repos import federation as federation_repo
from .store.repos import roles as roles_repo
from .store.repos import users as users_repo
from .store.tx import Tx
from .store.types import UserRecord

SCIM_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
SCIM_GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
SCIM_LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SCIM_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"

_ALLOWED_SCIM_SOURCES: frozenset[str] = frozenset({"ldap", "saml", "oidc", "scim"})
_SCIM_FILTER_ATTRS = {"username": "username", "externalid": "subject"}
SCIM_ACTOR = {"type": "service", "id": "scim", "name": "SCIM"}


class ScimError(ValueError):
    """Raised on invalid SCIM 2.0 requests or provisioning errors."""


def _helper_store(what: str):
    """The helper's store, root only. SCIM writes accounts and reads the token hash, both reserved to the helper
    (design 4.2), so the kit server's SCIM routes go through the helper op `enterprise_scim_op`, never here."""
    from .auth import helper_client

    helper_client.require_root(what)
    return get_store("helper")


def _token_sha256(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


def authenticate_scim(auth_header: str) -> bool:
    """Validate `Authorization: Bearer <token>` in constant time against `federation.scim_token`."""
    parts = (auth_header or "").strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    token = parts[1].strip()
    if not token:
        return False
    st = _helper_store("checking the SCIM token")
    with st.read.helper() as tx:
        return federation_repo.scim_token_matches(tx, _token_sha256(token))


def set_scim_token(token: str | None) -> None:
    """Persist SHA-256 hash of the SCIM bearer token (or delete it when `None` / empty)."""
    clean = (token or "").strip()
    token_hash = _token_sha256(clean) if clean else None
    st = _helper_store("setting the SCIM token")
    if st.write is None:
        raise ScimError("Helper write handle is unavailable")
    with st.write.helper() as tx:
        federation_repo.scim_token_set_hash(tx, token_hash)


def _configured_issuer(source: str, pol: dict | None = None) -> str:
    """Authoritative issuer for `source` from Hub policy; a SCIM client can never choose or spoof the issuer."""
    cfg = pol if pol is not None else policy.load_policy()
    if source == "saml":
        return str((cfg.get("saml") or {}).get("idp_entity_id") or "").strip()
    if source == "oidc":
        return str((cfg.get("oidc") or {}).get("issuer_url") or "").strip().rstrip("/")
    if source == "ldap":
        return ldap_auth.server_identity(cfg.get("ldap") or {})
    return ""


def _scim_visible(user: UserRecord | None) -> bool:
    """SCIM sees and changes only non-local accounts; local accounts return 404 as unknown IDs (F-085)."""
    return user is not None and user.source != "local"


def _to_scim_user(user: UserRecord) -> dict:
    email = user.email or ""
    display = user.display_name or ""
    role = user.role_id or ""
    return {
        "schemas": [SCIM_USER_SCHEMA],
        "id": user.id,
        "externalId": user.subject or "",
        "userName": user.username,
        "displayName": display,
        "name": {"formatted": display},
        "emails": [{"value": email, "primary": True}] if email else [],
        "active": bool(user.active),
        "roles": [{"value": role, "display": role, "primary": True}] if role else [],
        "meta": {
            "resourceType": "User",
            "created": user.created_at.isoformat() if user.created_at else "",
            "lastModified": user.updated_at.isoformat() if user.updated_at else "",
        },
    }


def _parse_bool(val: object, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off", ""):
            return False
        return default
    if val is None:
        return default
    return bool(val)


def _extract_email(emails: object) -> str | None:
    if not isinstance(emails, list):
        return None
    if not emails:
        return ""
    for entry in emails:
        if isinstance(entry, dict) and entry.get("primary") and entry.get("value"):
            return str(entry["value"]).strip()
    first = emails[0]
    if isinstance(first, dict) and first.get("value") is not None:
        return str(first["value"]).strip()
    return ""


def _extract_display_name(payload: dict) -> str | None:
    if "displayName" in payload and payload["displayName"] is not None:
        return str(payload["displayName"]).strip()
    name_obj = payload.get("name")
    if isinstance(name_obj, dict):
        if name_obj.get("formatted"):
            return str(name_obj["formatted"]).strip()
        parts = [str(name_obj.get(k) or "").strip() for k in ("givenName", "familyName")]
        joined = " ".join(p for p in parts if p)
        if joined:
            return joined
    return None


def _extract_role(payload: dict) -> str | None:
    roles = payload.get("roles")
    if isinstance(roles, list) and roles:
        first = roles[0]
        if isinstance(first, dict):
            val = str(first.get("value") or first.get("display") or "").strip()
            if val:
                return val
        elif isinstance(first, str) and first.strip():
            return first.strip()
    if payload.get("role"):
        return str(payload["role"]).strip()
    return None


def _parse_scim_filter(raw: str | None) -> tuple[str, str] | None:
    """Parse `userName eq "x"` or `externalId eq "x"`; raise `ScimError` (invalidFilter) for anything else."""
    text = (raw or "").strip()
    if not text:
        return None
    parts = text.split(None, 2)
    if len(parts) != 3 or parts[1].lower() != "eq" or parts[0].lower() not in _SCIM_FILTER_ATTRS:
        raise ScimError("invalidFilter: only userName eq and externalId eq are supported")
    value = parts[2].strip()
    if len(value) < 2 or not (value.startswith('"') and value.endswith('"')):
        raise ScimError("invalidFilter: the filter value must be a quoted string")
    value = value[1:-1]
    if '"' in value.replace('\\"', ""):
        raise ScimError("invalidFilter: only one comparison is supported")
    return _SCIM_FILTER_ATTRS[parts[0].lower()], value.replace('\\"', '"')


def _validate_scim_role(tx: Tx, role_id: str) -> None:
    role = roles_repo.get_role(tx, role_id)
    if role is None:
        raise ScimError(f"Unknown role: {role_id!r}")
    if role.admin_class:
        raise ScimError("SCIM cannot assign administrator or privileged admin/system roles")


def _resolve_scim_source(
    payload: dict,
    explicit_source: str | None,
    pol: dict | None = None,
) -> Literal["ldap", "saml", "oidc", "scim"]:
    if explicit_source is not None:
        cand = str(explicit_source).strip().lower()
        if cand in _ALLOWED_SCIM_SOURCES:
            return cand  # type: ignore[return-value]
        if cand == "local":
            raise ScimError("SCIM cannot provision local accounts")
        raise ScimError(f"Unsupported SCIM user source: {explicit_source!r}")
    raw_src = payload.get("source")
    if isinstance(raw_src, str) and raw_src.strip():
        cand = raw_src.strip().lower()
        if cand in _ALLOWED_SCIM_SOURCES:
            return cand  # type: ignore[return-value]
        if cand == "local":
            raise ScimError("SCIM cannot provision local accounts")
        raise ScimError(f"Unsupported SCIM user source: {raw_src!r}")
    cfg = pol if pol is not None else policy.load_policy()
    toggles = cfg.get("toggles") or {}
    if toggles.get("oidc_sso"):
        return "oidc"
    if toggles.get("ldap_sso"):
        return "ldap"
    return "saml"


def list_users_response(
    start_index: int = 1,
    count: int = 100,
    filter_expr: str | None = None,
) -> dict:
    """Return a SCIM 2.0 `ListResponse` of SCIM-managed (non-local) users, optionally filtered."""
    start = max(1, int(start_index))
    limit = max(0, int(count))
    flt = _parse_scim_filter(filter_expr)
    st = _helper_store("SCIM listing")
    with st.read.helper() as tx:
        all_users = [u for u in users_repo.list_users(tx, include_inactive=True) if _scim_visible(u)]
    if flt is not None:
        key, value = flt
        if key == "username":
            all_users = [u for u in all_users if u.username.lower() == value.lower()]
        else:
            all_users = [u for u in all_users if (u.subject or "") == value]
    page = all_users[start - 1 : start - 1 + limit]
    return {
        "schemas": [SCIM_LIST_SCHEMA],
        "totalResults": len(all_users),
        "startIndex": start,
        "itemsPerPage": len(page),
        "Resources": [_to_scim_user(u) for u in page],
    }


def get_user_response(user_id: str) -> dict | None:
    """Return a SCIM 2.0 User resource by `usr_...` id, or None."""
    st = _helper_store("SCIM reading")
    with st.read.helper() as tx:
        user = users_repo.get_by_id(tx, user_id)
    if not _scim_visible(user):
        return None
    assert user is not None
    return _to_scim_user(user)


def _audit_change(tx: Tx, user: UserRecord, action: str, *, old_role: str = "", client_ip: str = "") -> None:
    """`enterprise.user_changed` for a SCIM change, queued in the transaction that makes it: committed with the change
    or not at all, written by the helper's role, with the role before and after and the account's state."""
    tx.event(
        "enterprise.user_changed",
        {"type": "hub", "id": user.id, "name": user.username},
        SCIM_ACTOR,
        {
            "target": user.username,
            "action": action,
            "role": user.role_id,
            "old_role": old_role,
            "active": "1" if user.active else "0",
            "ip": client_ip,
        },
    )


def create_user_from_scim(payload: dict, source: str | None = None, *, client_ip: str = "") -> dict:
    """Provision a federated user from a SCIM 2.0 User payload using separate `issuer` and `subject` columns. SCIM is
    then the only source of the account's role (`scim_managed`): a later SSO sign-in keeps it."""
    if not isinstance(payload, dict):
        raise ScimError("SCIM payload must be a JSON object")
    username = str(payload.get("userName") or "").strip()
    if not username:
        raise ScimError("SCIM userName is required")

    # Separate issuer and subject (F-087): subject is stored verbatim (even when containing "|"),
    # while issuer is strictly derived from Hub policy and can never be chosen by the SCIM client.
    subject = str(payload.get("externalId") or username).strip()
    display_name = _extract_display_name(payload) or ""
    email = _extract_email(payload.get("emails")) or ""
    role = _extract_role(payload) or "viewer"
    active = _parse_bool(payload["active"], default=True) if "active" in payload else True

    pol = policy.load_policy()
    resolved_source = _resolve_scim_source(payload, source, pol=pol)
    issuer = _configured_issuer(resolved_source, pol=pol)

    st = _helper_store("SCIM provisioning")
    if st.write is None:
        raise ScimError("Helper write handle is unavailable")

    try:
        with st.write.helper() as tx:
            _validate_scim_role(tx, role)
            created = users_repo.create_external(
                tx,
                source=resolved_source,
                issuer=issuer,
                subject=subject,
                username=username,
                display_name=display_name,
                email=email,
                role_id=role,
                active=active,
                scim_managed=True,
            )
            if not active:
                created = users_repo.update_user(tx, created.id, active=False, disabled_by="scim")
            _audit_change(tx, created, "scim_created", client_ip=client_ip)
    except ScimError:
        raise
    except (ConstraintViolation, StoreError, ValueError) as exc:
        raise ScimError(str(exc)) from exc

    return _to_scim_user(created)


def patch_user_from_scim(user_id: str, payload: dict, *, client_ip: str = "") -> dict | None:
    """Apply SCIM 2.0 `PatchOp` or direct `PUT` updates; DB trigger ends sessions on deactivation or role change. The
    account becomes SCIM-managed: its role comes from SCIM only from now on."""
    if not isinstance(payload, dict):
        raise ScimError("SCIM payload must be a JSON object")

    updates: dict = {}

    def _apply_attrs(attrs: dict) -> None:
        if "active" in attrs and attrs["active"] is not None:
            updates["active"] = _parse_bool(attrs["active"])
        dn = _extract_display_name(attrs)
        if dn is not None:
            updates["display_name"] = dn
        if "emails" in attrs:
            em = _extract_email(attrs.get("emails"))
            if em is not None:
                updates["email"] = em
        rl = _extract_role(attrs)
        if rl is not None:
            updates["role_id"] = rl

    ops = payload.get("Operations")
    if isinstance(ops, list):
        for op_item in ops:
            if not isinstance(op_item, dict):
                raise ScimError("Each SCIM Operation must be an object")
            op = str(op_item.get("op") or "").strip().lower()
            path = str(op_item.get("path") or "").strip()
            value = op_item.get("value")

            if op not in ("replace", "add", "remove"):
                raise ScimError(f"Unsupported SCIM PatchOp: {op!r}")

            if not path:
                if op in ("replace", "add") and isinstance(value, dict):
                    _apply_attrs(value)
                continue

            low_path = path.lower()
            if low_path == "active":
                if op == "remove":
                    updates["active"] = False
                elif value is not None:
                    updates["active"] = _parse_bool(value)
            elif low_path == "displayname":
                updates["display_name"] = "" if op == "remove" else str(value or "").strip()
            elif low_path in ("name", "name.formatted"):
                if op == "remove":
                    updates["display_name"] = ""
                elif isinstance(value, dict):
                    dn = _extract_display_name({"name": value})
                    if dn is not None:
                        updates["display_name"] = dn
                elif value is not None:
                    updates["display_name"] = str(value).strip()
            elif low_path == "emails":
                if op == "remove":
                    updates["email"] = ""
                else:
                    em = _extract_email(value)
                    if em is not None:
                        updates["email"] = em
            elif low_path == "roles":
                if op == "remove":
                    updates["role_id"] = "viewer"
                else:
                    rl = _extract_role({"roles": value})
                    if rl is not None:
                        updates["role_id"] = rl
    else:
        _apply_attrs(payload)

    st = _helper_store("SCIM provisioning")
    if st.write is None:
        raise ScimError("Helper write handle is unavailable")

    from . import users as users_mod

    admin_lost: dict | None = None
    existing: UserRecord | None = None
    try:
        with st.write.helper() as tx:
            existing = users_repo.get_by_id(tx, user_id)
            if not _scim_visible(existing):
                return None
            assert existing is not None

            if updates.get("active") is False:
                # Deprovisioning works whatever role the user holds (any new role in the same request is checked below).
                pass
            else:
                _validate_scim_role(tx, existing.role_id)
                if updates.get("active") is True and not existing.active and existing.disabled_by != "scim":
                    raise ScimError("SCIM cannot re-activate an account that was disabled on the Hub")
            if "role_id" in updates:
                _validate_scim_role(tx, updates["role_id"])

            if not updates:
                return _to_scim_user(existing)

            deactivated = bool(existing.active) and updates.get("active") is False
            admin_lost = _admin_loss(tx, existing, deactivated, updates.get("role_id"), deleting=False)
            if deactivated:
                disabled_by: str | None = "scim"
            elif updates.get("active") is True:
                disabled_by = ""
            else:
                disabled_by = None
            updated = users_repo.update_user(
                tx,
                user_id,
                display_name=updates.get("display_name"),
                email=updates.get("email"),
                role_id=updates.get("role_id"),
                active=updates.get("active"),
                disabled_by=disabled_by,
                scim_managed=True,
            )
            if deactivated:
                service_accounts.disable_owned_by(existing.id, existing.username, tx=tx)
            if deactivated or (updates.get("role_id") is not None and updates["role_id"] != existing.role_id):
                from .store.repos import sessions as sessions_repo
                sessions_repo.clear_seals(tx, user_id=existing.id)
                sessions_repo.delete_user_sessions(tx, existing.id)    # in this transaction, with the change
            _audit_change(tx, updated, "scim_updated", old_role=existing.role_id, client_ip=client_ip)
    except ScimError:
        raise
    except users_mod.LastBuiltinAdministrator as exc:
        assert existing is not None
        raise _admin_loss_refused(existing, exc, client_ip=client_ip) from exc
    except (ConstraintViolation, StoreError, ValueError) as exc:
        raise ScimError(str(exc)) from exc

    if admin_lost is not None:
        users_mod._alarm_admin_login_lost(admin_lost, "scim")
    return _to_scim_user(updated)


def _admin_loss(tx: Tx, existing: UserRecord, deactivated: bool, new_role: str | None, *,
                deleting: bool) -> dict | None:
    """The account (as users.py describes one) when this SCIM change leaves the alarm's condition
    (users.update_user's rule for a deprovision). None otherwise. A change that takes away the last active built-in
    administrator who can sign in (an admin-class custom role does not count) raises
    `users.LastBuiltinAdministrator` (the last-administrator rule): nothing is changed."""
    from . import users as users_mod

    was_admin = bool(existing.active) and existing.role_id == "administrator"
    stays_admin = not deleting and not deactivated and (new_role or existing.role_id) == "administrator"
    if not was_admin or stays_admin:
        return None
    target = users_mod._record_to_dict(existing)
    # counted under the built-in administrators' row locks, in the transaction that writes (as update_user does)
    users_repo.lock_active_builtin_admins(tx)
    merged = [users_mod._record_to_dict(r) for r in users_repo.list_users(tx, include_inactive=True)]
    lost = users_mod._check_admin_removal(target, merged, True, deleting=deleting, tx=tx)
    return target if lost else None


def _admin_loss_refused(existing: UserRecord, exc: Exception, *, client_ip: str = "") -> ScimError:
    """The SCIM error for a change the last-administrator rule refused (its transaction rolled back, nothing
    changed), after `enterprise.user_changed` (action `scim_admin_refused`) is written in a transaction of its own."""
    try:
        with _helper_store("SCIM provisioning").write.helper() as tx:
            _audit_change(tx, existing, "scim_admin_refused", old_role=existing.role_id, client_ip=client_ip)
    except (ConstraintViolation, StoreError):
        pass        # the refusal stands whether or not its event could be written
    return ScimError(str(exc))


def delete_user_from_scim(user_id: str, *, client_ip: str = "") -> bool:
    """Delete a non-local user account (cascading active sessions); return False if not found or local."""
    st = _helper_store("SCIM provisioning")
    if st.write is None:
        raise ScimError("Helper write handle is unavailable")
    from . import users as users_mod

    admin_lost: dict | None = None
    existing: UserRecord | None = None
    try:
        with st.write.helper() as tx:
            existing = users_repo.get_by_id(tx, user_id)
            if not _scim_visible(existing):
                return False
            assert existing is not None
            admin_lost = _admin_loss(tx, existing, True, None, deleting=True)
            service_accounts.disable_owned_by(existing.id, existing.username, tx=tx)
            from .store.repos import sessions as sessions_repo
            sessions_repo.delete_user_sessions(tx, existing.id)        # in this transaction, with the delete
            deleted = users_repo.delete_user(tx, user_id)
            if deleted:
                _audit_change(tx, existing, "scim_deleted", old_role=existing.role_id, client_ip=client_ip)
    except users_mod.LastBuiltinAdministrator as exc:
        assert existing is not None
        raise _admin_loss_refused(existing, exc, client_ip=client_ip) from exc
    except (ConstraintViolation, StoreError, ValueError) as exc:
        raise ScimError(str(exc)) from exc
    if deleted and admin_lost is not None:
        users_mod._alarm_admin_login_lost(admin_lost, "scim_deleted")
    return deleted


def list_groups_response() -> dict:
    """Return a SCIM 2.0 `ListResponse` mapping RBAC roles to SCIM Group resources."""
    st = _helper_store("SCIM listing")
    with st.read.helper() as tx:
        roles = roles_repo.list_roles(tx)
        all_users = [u for u in users_repo.list_users(tx, include_inactive=True) if _scim_visible(u)]
    resources = []
    for role in roles:
        rid = role.id
        members = [
            {"value": u.id, "display": u.username}
            for u in all_users
            if u.role_id == rid
        ]
        resources.append(
            {
                "schemas": [SCIM_GROUP_SCHEMA],
                "id": rid,
                "displayName": role.name,
                "members": members,
                "meta": {"resourceType": "Group"},
            }
        )
    return {
        "schemas": [SCIM_LIST_SCHEMA],
        "totalResults": len(resources),
        "startIndex": 1,
        "itemsPerPage": len(resources),
        "Resources": resources,
    }
