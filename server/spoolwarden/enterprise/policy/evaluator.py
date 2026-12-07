"""Policy invariants, lockout checks, admins_local_only enforcement, and policy change validation."""
from __future__ import annotations

import ipaddress
import re
import urllib.parse
from typing import Any

from ... import config
from . import break_glass as _break_glass
from . import store as _store
from .schema_table import (
    AUDIT_KEEP_CAP_DAYS,
    AUDIT_KEEP_FLOOR_DAYS,
    DEVICE_ROLE_KEYS,
    LAST_ADMIN_POLICY_REFUSAL,
    NO_ADMIN_DEVICE_ROLE_KEYS,
    PHISHING_RESISTANT_TOGGLES,
    ROOT_OP_MAX_AGE_LIMIT_S,
    PolicyError,
    _normalize_policy,
    _parse_bool,
)


_WEBAUTHN_RP_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")  # DNS label for WebAuthn RP ID validation
_WEBAUTHN_UV_CHOICES = ("preferred", "required")  # Allowed WebAuthn user_verification policy values
_WEBAUTHN_ATTACHMENT_CHOICES = ("any", "platform", "cross-platform")  # Allowed WebAuthn authenticator attachment values
_WEBAUTHN_ATTESTATION_CHOICES = ("none",)  # Allowed WebAuthn attestation conveyance values


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def validate_webauthn_config(cfg: dict) -> str | None:
    """Validate the `webauthn` policy section; return an error string or None when valid."""
    if not isinstance(cfg, dict):
        return "webauthn must be an object"

    raw_rp_id = cfg.get("rp_id", "")
    if raw_rp_id is None:
        raw_rp_id = ""
    if not isinstance(raw_rp_id, str):
        return "webauthn.rp_id must be a string"
    rp_id = raw_rp_id

    raw_origins = cfg.get("allowed_origins", [])
    if raw_origins is None:
        raw_origins = []
    if not isinstance(raw_origins, list) or not all(isinstance(o, str) for o in raw_origins):
        return "webauthn.allowed_origins must be a list of origin strings"

    if "rp_name" in cfg:
        rp_name = cfg["rp_name"]
        if (
            not isinstance(rp_name, str)
            or not rp_name.strip()
            or len(rp_name) > 128
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in rp_name)
        ):
            return "webauthn.rp_name must be a non-empty string of at most 128 printable characters"

    uv = cfg.get("user_verification", "preferred")
    if uv not in _WEBAUTHN_UV_CHOICES:
        return f"webauthn.user_verification must be one of: {', '.join(_WEBAUTHN_UV_CHOICES)}"

    attachment = cfg.get("attachment", "any")
    if attachment not in _WEBAUTHN_ATTACHMENT_CHOICES:
        return f"webauthn.attachment must be one of: {', '.join(_WEBAUTHN_ATTACHMENT_CHOICES)}"

    attestation = cfg.get("attestation", "none")
    if attestation not in _WEBAUTHN_ATTESTATION_CHOICES:
        return f"webauthn.attestation must be one of: {', '.join(_WEBAUTHN_ATTESTATION_CHOICES)}"

    if "device_bound_roles" in cfg and cfg["device_bound_roles"] is not None:
        roles = cfg["device_bound_roles"]
        if not isinstance(roles, list) or any(not isinstance(r, str) or not r.strip() for r in roles):
            return "webauthn.device_bound_roles must be a list of non-empty role strings"

    if not rp_id and not raw_origins:
        return None
    if not rp_id and raw_origins:
        return "webauthn.rp_id is required when webauthn.allowed_origins is non-empty"

    if (
        len(rp_id) > 253
        or _is_ip_literal(rp_id)
        or not all(_WEBAUTHN_RP_LABEL_RE.fullmatch(label) for label in rp_id.split("."))
    ):
        return "webauthn.rp_id must be a valid lowercase DNS hostname without scheme, port, wildcard, or IP literal"

    for origin in raw_origins:
        if not origin or origin != origin.strip() or "?" in origin or "#" in origin or any(ord(c) < 0x20 for c in origin):
            return f"Invalid WebAuthn origin {origin!r}: must be scheme://host[:port] with no query or fragment"
        try:
            parsed = urllib.parse.urlsplit(origin)
            port = parsed.port
        except ValueError:
            return f"Invalid WebAuthn origin {origin!r}"
        if (
            parsed.scheme not in ("https", "http")
            or not origin.startswith(f"{parsed.scheme}://")
            or parsed.username is not None
            or parsed.password is not None
            or "@" in parsed.netloc
            or parsed.path != ""
            or parsed.query != ""
            or parsed.fragment != ""
            or not parsed.hostname
        ):
            return f"Invalid WebAuthn origin {origin!r}: must be exact scheme://host[:port] with no path or userinfo"
        host = parsed.hostname
        expected_netloc = f"{host}:{port}" if port is not None else host
        if parsed.netloc != expected_netloc or _is_ip_literal(host):
            return f"Invalid WebAuthn origin {origin!r}: host must be a lowercase DNS hostname, not an IP literal"
        if host != rp_id and not host.endswith(f".{rp_id}"):
            return f"Invalid WebAuthn origin {origin!r}: host must match or be a subdomain of rp_id {rp_id!r}"
        if parsed.scheme == "http" and not (rp_id == "localhost" and host == "localhost"):
            return f"Invalid WebAuthn origin {origin!r}: https is required (http is only allowed for localhost)"

    return None


def root_op_window_problem(new_policy: Any) -> str | None:
    """The refusal text when `new_policy` sets `sessions.root_op_max_age_s` to anything but a whole number of seconds
    from 0 to ROOT_OP_MAX_AGE_LIMIT_S (a bool, a negative or fractional number, text, or more than a day); None when
    it is not set or fine. Only an explicit 0 turns the root helper's recent-proof check off."""
    if not isinstance(new_policy, dict):
        return None
    sess = new_policy.get("sessions")
    if not isinstance(sess, dict) or "root_op_max_age_s" not in sess:
        return None
    val = sess["root_op_max_age_s"]
    if isinstance(val, str) and val.strip().isdigit():
        val = int(val.strip())
    if isinstance(val, bool) or not isinstance(val, int) or not 0 <= val <= ROOT_OP_MAX_AGE_LIMIT_S:
        return (f"sessions.root_op_max_age_s must be a whole number of seconds from 0 (off) to "
                f"{ROOT_OP_MAX_AGE_LIMIT_S}")
    return None


def phishing_resistant_toggle_problem(new_policy: Any, providers: Any = None) -> str | None:
    """The refusal text when `new_policy` turns on a phishing-resistant requirement while no registered sign-in
    provider is phishing-resistant (from the provider registry) or `webauthn` is unconfigured/invalid; None otherwise."""
    if not isinstance(new_policy, dict):
        return None
    toggles = new_policy.get("toggles") if isinstance(new_policy.get("toggles"), dict) else {}
    asked = [
        key for key in PHISHING_RESISTANT_TOGGLES
        if _parse_bool(toggles.get(key, new_policy.get(key, False)), False)
    ]
    if not asked:
        return None
    if providers is None:
        from ..auth import registry

        providers = registry.all_providers()
    if not any(bool(getattr(p, "phishing_resistant", False)) for p in providers):
        return (
            f"Cannot enable {', '.join(asked)}: no phishing-resistant sign-in method is available on this Hub, so "
            "every account it covers could only enrol"
        )
    webauthn_cfg = new_policy.get("webauthn")
    if isinstance(webauthn_cfg, dict):
        rp_id = str(webauthn_cfg.get("rp_id") or "").strip()
        allowed_origins = webauthn_cfg.get("allowed_origins") or []
        if not rp_id or not allowed_origins:
            return f"Cannot enable {', '.join(asked)}: webauthn.rp_id and webauthn.allowed_origins must be configured"
        wa_err = validate_webauthn_config(webauthn_cfg)
        if wa_err:
            return f"Cannot enable {', '.join(asked)}: {wa_err}"
    return None


def device_role_problem(devices: dict, *, tx: Any = None) -> str | None:
    """Why the `devices` section may not be saved, or None: a role id that does not exist, or any of the 7
    `NO_ADMIN_DEVICE_ROLE_KEYS` given an administrator-class role (D-03)."""
    from .. import rbac

    for key in DEVICE_ROLE_KEYS:
        role = str((devices or {}).get(key) or "").strip().lower()
        if role and rbac.get_role(role, tx=tx) is None:
            return f"devices.{key} names no role {role!r}"
    for key in NO_ADMIN_DEVICE_ROLE_KEYS:
        role = str((devices or {}).get(key) or "").strip().lower()
        if role and rbac.is_admin_role(role, tx=tx):
            return f"devices.{key} cannot be the administrator-class role {role!r}"
    return None


def _user_is_admin_class(user: dict, *, tx: Any = None) -> bool:
    from .. import rbac

    if user.get("admin_class") is True:
        return True
    role = str(user.get("role") or "").strip()
    if not role:
        return False
    return role == "administrator" or rbac.is_admin_role(role, tx=tx)


def _user_is_builtin_admin(user: dict) -> bool:
    """Holds the built-in `administrator` role (role ids are lower case only)."""
    return str(user.get("role") or "").strip() == "administrator"


def builtin_admin_exists(users: list[dict], *, admins_local_only: bool) -> bool:
    """An active built-in administrator exists: at least one active account in `users` holds the role
    `administrator`, and it is local when `admins_local_only` is on. An admin-class custom role never counts here;
    admin-class decides only the stronger protections."""
    return any(
        u.get("active", True) is True
        and (not admins_local_only or (u.get("source") or "local") == "local")
        and _user_is_builtin_admin(u)
        for u in users
    )


def admin_login_path_exists(toggles: dict, users: list[dict], *, tx: Any = None) -> bool:
    """True when some active built-in administrator signs in by a method `toggles` leaves on.

    Under `admins_local_only` (§5.6(b) #4), counts ONLY active local built-in administrators with `local_accounts` on.
    """
    if toggles.get("admins_local_only"):
        if not toggles.get("local_accounts"):
            return False
        return builtin_admin_exists(users, admins_local_only=True)
    login_sources = {
        src
        for src, on in (
            ("local", toggles.get("local_accounts")),
            ("ldap", toggles.get("ldap_sso")),
            ("saml", toggles.get("saml_sso")),
            ("oidc", toggles.get("oidc_sso")),
        )
        if on
    }
    return any(
        u.get("active", True) is True
        and (u.get("source") or "local") in login_sources
        and _user_is_builtin_admin(u)
        for u in users
    )


def takes_admin_sign_in_to_zero(
    toggles_before: dict, users_before: list[dict], toggles_after: dict, users_after: list[dict]
) -> bool:
    """The last-administrator rule, the one predicate: True when a change takes the active built-in administrators
    who can sign in (`admin_login_path_exists`) from one or more to zero. A Hub that has none before (multi-user login
    off, the setup code its way in) is not blocked by it. Used by user ops, role changes, SCIM, LDAP sync, the policy
    save and a same-host restore."""
    return admin_login_path_exists(toggles_before, users_before) and not admin_login_path_exists(
        toggles_after, users_after
    )


def leaves_no_admin_who_signs_in(toggles: dict, users: list[dict], user_id: str) -> bool:
    """`takes_admin_sign_in_to_zero` for an account `user_id` that stops being an active built-in administrator (is
    deleted, deactivated or given another role) while `toggles` stay."""
    rest = [u for u in users if u.get("id") != user_id]
    return takes_admin_sign_in_to_zero(toggles, users, toggles, rest)


def policy_takes_admin_sign_in_to_zero(current_toggles: dict, new_policy: dict, users: list[dict]) -> bool:
    """`takes_admin_sign_in_to_zero` for a policy change: the accounts stay, the toggles go from `current_toggles`
    (the policy in force) to the normalized `new_policy`'s."""
    before = _normalize_policy({"toggles": dict(current_toggles or {})})["toggles"]
    after = _normalize_policy(new_policy)["toggles"]
    return takes_admin_sign_in_to_zero(before, users, after, users)


def admin_login_lost(toggles: dict, users: list[dict], *, tx: Any = None) -> bool:
    """True when multi-user login is on and no active built-in administrator in `users` could sign in under
    `toggles`."""
    return bool(
        toggles.get("multiuser_login")
        and not _break_glass.setup_code_fallback_effective(toggles, users)
        and not admin_login_path_exists(toggles, users, tx=tx)
    )


def admin_sign_in_lost(toggles: dict, users: list[dict]) -> bool:
    """The `enterprise.admin_login_lost` condition: multi-user login is on and no active built-in administrator in
    `users` can sign in under `toggles` (`admin_login_path_exists`, the one "can sign in" rule). The setup-code
    fallback does not enter into it: a Hub left at zero (a `--disaster` restore, an account expired in the directory
    without a sync) raises the condition until an administrator can sign in again."""
    return bool(toggles.get("multiuser_login")) and not admin_login_path_exists(toggles, users)


def check_admins_local_only_user(
    source: str,
    role_id: str,
    username: str = "",
    *,
    pol: dict | None = None,
    tx: Any = None,
) -> None:
    """§5.6(b) #5: refuse giving an administrator-class role to a non-local account while `admins_local_only` is on."""
    from .. import rbac

    src = str(source or "local").strip().lower()
    if src == "local":
        return
    if not rbac.is_admin_role(str(role_id or "").strip(), tx=tx):
        return
    policy_doc = pol if pol is not None else _store.load_policy(tx=tx, apply_break_glass=False)
    if (policy_doc.get("toggles") or {}).get("admins_local_only"):
        who = f" ({username})" if username else ""
        raise PolicyError(
            f"admins_local_only is enabled: non-local account{who} cannot hold administrator-class role {role_id!r}"
        )


def check_admins_local_only_role(
    role_id: str,
    new_perms: dict[str, int],
    *,
    pol: dict | None = None,
    active_users: list[dict] | None = None,
    tx: Any = None,
) -> None:
    """§5.6(b) #5: refuse elevating a role to administrator-class while `admins_local_only` is on and any active
    non-local account holds that role (naming the accounts)."""
    from .. import rbac

    if not rbac.is_admin_permissions(new_perms):
        return
    policy_doc = pol if pol is not None else _store.load_policy(tx=tx, apply_break_glass=False)
    if not (policy_doc.get("toggles") or {}).get("admins_local_only"):
        return
    if active_users is None:
        from .. import users as users_mod

        active_users = users_mod.list_users(include_inactive=False, tx=tx)
    offenders = sorted(
        str(u.get("username") or u.get("id") or "")
        for u in active_users
        if u.get("active", True) is True
        and (u.get("source") or "local") != "local"
        and str(u.get("role") or "") == role_id
    )
    if offenders:
        raise PolicyError(
            f"admins_local_only is enabled: role {role_id!r} cannot become administrator-class while held by "
            f"non-local account(s): {', '.join(offenders)}"
        )


def validate_policy_change(
    new_policy: dict, active_users: list[dict], *, tx: Any = None, current_toggles: dict | None = None
) -> None:
    """Validate that a proposed policy does not violate lockout, `admins_local_only` (§5.6(b)), device role (D-03),
    audit retention (§6.3), egress, SAML, or mTLS invariants. With `current_toggles` (the policy in force) also the
    last-administrator rule (`policy_takes_admin_sign_in_to_zero`), whatever multi-user login and the fallback say."""
    phr_problem = phishing_resistant_toggle_problem(new_policy) or root_op_window_problem(new_policy)
    if phr_problem:
        raise PolicyError(phr_problem)
    pol = _normalize_policy(new_policy)
    toggles = pol["toggles"]

    # §6.3 / D-07: refuse siem.retention_days in 1..364 or > 3650 while Enterprise is on so audit logs
    # never drop below the 1-year Enterprise floor.
    raw_siem_days = (new_policy.get("siem") or {}).get("retention_days") if isinstance(new_policy, dict) else None
    if raw_siem_days is not None and raw_siem_days != "":
        try:
            siem_days = int(raw_siem_days)
        except (TypeError, ValueError) as exc:
            raise PolicyError(f"Invalid siem.retention_days: {raw_siem_days!r}") from exc
        if siem_days < 0 or (1 <= siem_days < AUDIT_KEEP_FLOOR_DAYS) or siem_days > AUDIT_KEEP_CAP_DAYS:
            raise PolicyError(
                f"siem.retention_days must be 0 (unset) or between {AUDIT_KEEP_FLOOR_DAYS} and "
                f"{AUDIT_KEEP_CAP_DAYS} while the Enterprise module is enabled"
            )

    active_admins = [
        u for u in active_users
        if u.get("active", True) is True and _user_is_admin_class(u, tx=tx)
    ]
    builtin_exists = builtin_admin_exists(active_users, admins_local_only=bool(toggles.get("admins_local_only")))

    # §5.6(b): all admins_local_only checks (#1, #2, #3; #4 lives in admin_login_path_exists; #5 in user/role ops).
    if toggles.get("admins_local_only"):
        non_local_admins = sorted(
            str(u.get("username") or u.get("id") or "")
            for u in active_admins
            if (u.get("source") or "local") != "local"
        )
        if non_local_admins:
            raise PolicyError(
                "Cannot enable admins_local_only while active non-local account(s) hold an administrator-class "
                f"role (demote them first): {', '.join(non_local_admins)}"
            )
        if not toggles.get("local_accounts"):
            raise PolicyError(
                "Cannot disable local_accounts or enable admins_local_only while local_accounts is off"
            )
        if not builtin_exists:
            raise PolicyError(
                "Cannot enable admins_local_only without at least one active local administrator holding the "
                "built-in administrator role"
            )

    if toggles["multiuser_login"]:
        if not builtin_exists:
            raise PolicyError("Cannot enable multiuser_login without at least one active built-in administrator")
        if not (toggles["local_accounts"] or toggles["ldap_sso"] or toggles["saml_sso"] or toggles.get("oidc_sso")):
            raise PolicyError(
                "Cannot enable multiuser_login when all authentication methods "
                "(local_accounts, ldap_sso, saml_sso, oidc_sso) are disabled"
            )
        if toggles.get("admins_local_only") and not toggles.get("local_accounts"):
            raise PolicyError(
                "Cannot disable local_accounts while both admins_local_only and multiuser_login are enabled"
            )

    if not toggles["setup_code_fallback"] and not builtin_exists:
        raise PolicyError("Cannot disable setup_code_fallback without at least one active built-in administrator")

    if admin_login_lost(toggles, active_users, tx=tx):
        raise PolicyError(
            "Cannot save a policy under which no active administrator can sign in "
            "(turn on local_accounts or setup_code_fallback, or keep an administrator on an enabled sign-in method)"
        )
    if current_toggles is not None and policy_takes_admin_sign_in_to_zero(current_toggles, new_policy, active_users):
        raise PolicyError(LAST_ADMIN_POLICY_REFUSAL)

    from .. import rbac

    # Why: directory/SSO group mappings must never auto-provision an administrator-class role,
    # preventing external IdP/LDAP group compromise from escalating to Hub admin.
    for sec in ("ldap", "saml", "oidc"):
        sec_cfg = pol[sec]
        mapped = [sec_cfg.get("default_role") or ""]
        mapped.extend(str(v) for v in (sec_cfg.get("group_map") or {}).values())
        mapped.extend(str(r.get("role") or "") for r in (sec_cfg.get("group_rules") or []) if isinstance(r, dict))
        for role_id in mapped:
            if role_id.strip() and rbac.is_admin_role(role_id.strip(), tx=tx):
                raise PolicyError(
                    f"{sec} cannot map directory or SSO users to the administrator-class role {role_id.strip()!r}"
                )

    problem = device_role_problem(pol.get("devices") or {}, tx=tx)
    if problem:
        raise PolicyError(problem)

    wa_problem = validate_webauthn_config(pol.get("webauthn") or {})
    if wa_problem:
        raise PolicyError(wa_problem)

    from .. import egress

    for what, host in egress.endpoints(pol):
        why = egress.host_refused(host)
        if why:
            raise PolicyError(f"{what}: {host!r} is {why}, which enterprise egress may not reach")

    if toggles["saml_sso"] and not str(pol["saml"].get("idp_entity_id") or "").strip():
        raise PolicyError(
            "Cannot enable saml_sso without idp_entity_id (the IdP entity ID every assertion's Issuer must match)"
        )

    if toggles.get("mtls_enabled"):
        if not (config.paths().etc / "enterprise" / "mtls_ca.pem").is_file():
            raise PolicyError("Cannot enable mtls_enabled without an installed Enterprise CA bundle (mtls_ca.pem)")
