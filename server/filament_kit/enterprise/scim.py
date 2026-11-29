"""SCIM 2.0 user and group provisioning helpers."""
from __future__ import annotations

import hmac

from . import policy, rbac, users

SCIM_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
SCIM_GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
SCIM_LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SCIM_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


class ScimError(ValueError):
    """Raised on invalid SCIM 2.0 requests or provisioning errors."""


def authenticate_scim(auth_header: str) -> bool:
    """Validate `Authorization: Bearer <token>` in constant time against `scim_token`."""
    parts = (auth_header or "").strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    token = parts[1].strip()
    expected = users.get_secret("scim_token")
    if not token or not expected:
        return False
    return hmac.compare_digest(token, expected)


def _issuers() -> dict[str, str]:
    pol = policy.load_policy()
    return {src: users.configured_issuer(src, pol) for src in ("saml", "oidc", "ldap")}


def _scim_external_id(user: dict, issuers: dict[str, str] | None = None) -> str:
    """The externalId SCIM shows: a federated record stored as `issuer|subject` shows the subject the IdP knows."""
    iss = (issuers if issuers is not None else _issuers()).get(str(user.get("source") or ""), "")
    return users.federated_subject(user, iss)


def _scim_visible(user: dict | None) -> bool:
    """SCIM sees and changes only the accounts it can provision: never a local account (404, as an unknown id)."""
    return user is not None and user.get("source") != "local"


def _to_scim_user(user: dict, issuers: dict[str, str] | None = None) -> dict:
    email = user.get("email") or ""
    display = user.get("display_name") or ""
    role = user.get("role") or ""
    return {
        "schemas": [SCIM_USER_SCHEMA],
        "id": user["id"],
        "externalId": _scim_external_id(user, issuers),
        "userName": user["username"],
        "displayName": display,
        "name": {"formatted": display},
        "emails": [{"value": email, "primary": True}] if email else [],
        "active": bool(user.get("active", True)),
        "roles": [{"value": role, "display": role, "primary": True}] if role else [],
        "meta": {
            "resourceType": "User",
            "created": user.get("created_at") or "",
            "lastModified": user.get("updated_at") or "",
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


_SCIM_FILTER_ATTRS = {"username": "username", "externalid": "external_id"}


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


def list_users_response(start_index: int = 1, count: int = 100, filter_expr: str | None = None) -> dict:
    """Return a SCIM 2.0 `ListResponse` of SCIM-managed (non-local) users, optionally filtered."""
    start = max(1, int(start_index))
    limit = max(0, int(count))
    flt = _parse_scim_filter(filter_expr)
    issuers = _issuers()
    all_users = [u for u in users.list_users() if _scim_visible(u)]
    if flt is not None:
        key, value = flt
        if key == "username":
            all_users = [u for u in all_users if str(u.get("username") or "").lower() == value.lower()]
        else:
            all_users = [u for u in all_users if users.subject_matches(u, value, issuers.get(u.get("source", ""), ""))]
    page = all_users[start - 1 : start - 1 + limit]
    return {
        "schemas": [SCIM_LIST_SCHEMA],
        "totalResults": len(all_users),
        "startIndex": start,
        "itemsPerPage": len(page),
        "Resources": [_to_scim_user(u, issuers) for u in page],
    }


def get_user_response(user_id: str) -> dict | None:
    """Return a SCIM 2.0 User resource by id, or None."""
    user = users.get_user(user_id)
    if not _scim_visible(user):
        return None
    return _to_scim_user(user)


def _validate_scim_role(role: str) -> None:
    if rbac.get_role(role) is None:
        raise ScimError(f"Unknown role: {role!r}")
    if rbac.is_admin_role(role):
        raise ScimError("SCIM cannot assign administrator or privileged admin/system roles")


def _qualified(source: str, subject: str) -> str:
    """The stored id of `subject` for a SCIM account of `source`: SAML, OIDC and LDAP ids are qualified with the
    configured issuer by the one function sign-in uses, whatever the subject holds ("|" included)."""
    if source in ("saml", "oidc", "ldap"):
        return users.federated_external_id(users.configured_issuer(source), subject)
    return subject


def _resolve_scim_source(payload: dict, explicit_source: str | None) -> str:
    allowed = set(getattr(users, "VALID_SOURCES", ("local", "ldap", "saml", "oidc", "scim"))) - {"local"}
    if explicit_source is not None:
        cand = str(explicit_source).strip().lower()
        if cand in allowed:
            return cand
        if cand == "local":
            raise ScimError("SCIM cannot provision local accounts")
        raise ScimError(f"Unsupported SCIM user source: {explicit_source!r}")
    raw_src = payload.get("source")
    if isinstance(raw_src, str) and raw_src.strip():
        cand = raw_src.strip().lower()
        if cand in allowed:
            return cand
        if cand == "local":
            raise ScimError("SCIM cannot provision local accounts")
        raise ScimError(f"Unsupported SCIM user source: {raw_src!r}")
    toggles = policy.load_policy().get("toggles", {})
    if toggles.get("oidc_sso"):
        return "oidc"
    if toggles.get("ldap_sso"):
        return "ldap"
    return "saml"


def create_user_from_scim(payload: dict, source: str | None = None) -> dict:
    """Provision a user from a SCIM 2.0 User payload."""
    if not isinstance(payload, dict):
        raise ScimError("SCIM payload must be a JSON object")
    username = str(payload.get("userName") or "").strip()
    if not username:
        raise ScimError("SCIM userName is required")

    subject = str(payload.get("externalId") or username).strip()
    display_name = _extract_display_name(payload) or ""
    email = _extract_email(payload.get("emails")) or ""
    role = _extract_role(payload) or "viewer"
    _validate_scim_role(role)
    resolved_source = _resolve_scim_source(payload, source)
    # Stored like a sign-in's id, so the record matches only an identity from the configured issuer.
    external_id = _qualified(resolved_source, subject)

    try:
        created = users.create_user(
            username,
            role,
            password=None,
            display_name=display_name,
            email=email,
            source=resolved_source,
            external_id=external_id,
        )
    except users.UserError as exc:
        raise ScimError(str(exc)) from exc

    if "active" in payload and not _parse_bool(payload["active"], default=True):
        try:
            created = users.update_user(created["id"], active=False, disabled_by="scim")
        except users.UserError as exc:
            raise ScimError(str(exc)) from exc

    return _to_scim_user(created)


def patch_user_from_scim(user_id: str, payload: dict) -> dict | None:
    """Apply SCIM 2.0 `PatchOp` or direct `PUT` updates; revokes sessions if `active` becomes False."""
    if not isinstance(payload, dict):
        raise ScimError("SCIM payload must be a JSON object")
    existing = users.get_user(user_id)
    if not _scim_visible(existing):
        return None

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
            updates["role"] = rl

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
                    updates["role"] = "viewer"
                else:
                    rl = _extract_role({"roles": value})
                    if rl is not None:
                        updates["role"] = rl
    else:
        _apply_attrs(payload)

    if updates.get("active") is False:
        # Deprovisioning works whatever role the user holds (a role in the same request is still checked below).
        pass
    else:
        _validate_scim_role(existing.get("role", ""))
        if updates.get("active") is True and not existing.get("active", True) and existing.get("disabled_by") != "scim":
            raise ScimError("SCIM cannot re-activate an account that was disabled on the Hub")
    if "role" in updates:
        _validate_scim_role(updates["role"])

    if not updates:
        return _to_scim_user(existing)

    try:
        updated = users.update_user(
            user_id, disabled_by="scim", deprovision=updates.get("active") is False, **updates
        )
    except users.UserError as exc:
        raise ScimError(str(exc)) from exc
    return _to_scim_user(updated)


def delete_user_from_scim(user_id: str) -> bool:
    """Delete a user account and revoke all active sessions; return False if not found."""
    existing = users.get_user(user_id)
    if not _scim_visible(existing):
        return False
    try:
        users.delete_user(user_id, deprovision=True)
    except users.UserError as exc:
        raise ScimError(str(exc)) from exc
    return True


def list_groups_response() -> dict:
    """Return a SCIM 2.0 `ListResponse` mapping RBAC roles to SCIM Group resources."""
    roles = rbac.list_roles()
    all_users = [u for u in users.list_users() if _scim_visible(u)]
    resources = []
    for role in roles:
        rid = role["id"]
        members = [
            {"value": u["id"], "display": u["username"]}
            for u in all_users
            if u.get("role") == rid
        ]
        resources.append(
            {
                "schemas": [SCIM_GROUP_SCHEMA],
                "id": rid,
                "displayName": role["name"],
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
