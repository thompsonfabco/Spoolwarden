"""Enterprise policy storage and validation backed by PostgreSQL (`policy.document`, `policy.source_setting`,
`policy.group_rule`, `policy.device_role`)."""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import logging
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import config, safe_fs
from .ldap_auth import ID_ATTRIBUTE_DEFAULT


class PolicyError(ValueError):
    """Raised when an enterprise policy document or change is invalid."""


TOGGLE_KEYS = (
    "multiuser_login",
    "setup_code_fallback",
    "rbac",
    "local_accounts",
    "ldap_sso",
    "saml_sso",
    "activity_audit",
    "cert_management",
    "allow_legacy_device_tokens",
    "mfa_enabled",
    "mfa_require_admins",
    "mfa_require_all_local",
    "siem_forwarding",
    "oidc_sso",
    "scim_enabled",
    "acme_enabled",
    "mtls_enabled",
    "admins_local_only",
)

# The upper bound of sessions.root_op_max_age_s (a day): a longer window would make the check meaningless.
ROOT_OP_MAX_AGE_LIMIT_S = 86400

# LDAP sync runs by default once LDAP is configured (the scheduler pass checks every user
# whenever ldap_sso is on and this is above 0). One place to change the default.
DEFAULT_LDAP_SYNC_INTERVAL_S = 3600

# Local audit retention in days; 0 = unset: effective retention uses events.keep_days with the 365-day Enterprise floor.
SIEM_RETENTION_DEFAULT_DAYS = 0
AUDIT_KEEP_FLOOR_DAYS = 365
AUDIT_KEEP_CAP_DAYS = 3650
AUDIT_KEEP_RAISED_NOTICE = "retention raised to 365 days by the Enterprise module"

DEFAULTS: dict = {
    "toggles": {
        "multiuser_login": False,
        "setup_code_fallback": True,
        "rbac": False,
        "local_accounts": True,
        "ldap_sso": False,
        "saml_sso": False,
        "activity_audit": True,
        "cert_management": True,
        "allow_legacy_device_tokens": False,
        "mfa_enabled": False,
        "mfa_require_admins": False,
        "mfa_require_all_local": False,
        "siem_forwarding": False,
        "oidc_sso": False,
        "scim_enabled": False,
        "acme_enabled": False,
        "mtls_enabled": False,
        # on for every new policy: an administrator is a local account (`create-admin` makes the first one), so a
        # compromised service cannot mint a directory or SSO administrator's session; turned off on the Hub page or
        # the command line, with the existing lock-out checks
        "admins_local_only": True,
    },
    "sessions": {
        "browser_idle_s": 28800,
        "browser_abs_s": 86400,
        "client_sliding_s": 2592000,
        "client_abs_s": 7776000,
        "max_sessions_per_user": 10,
        "sso_client_sliding_s": 2592000,
        "sso_client_abs_s": 7776000,
        "manager_min_aal": 1,
        "admin_min_aal": 1,
        # how recent (seconds) the factor behind a sealed session must be for the root helper's security-critical
        # ops (setup_helper._needs_fresh_proof); 0 turns that check off
        "root_op_max_age_s": 900,
        # the auditor tier's floor (security events): 1 changes nothing; a task `siem` context is exempt
        "auditor_min_aal": 1,
        # how recent (seconds) a session's sign-in must be for writes that change another account and for
        # manager-level reads (signin.step_up_requirement); 0 is no limit, and everyday functions never prompt
        "manage_step_up_max_age_s": 0,
    },
    "password": {
        "min_length": 12,
        "lock_max": 5,
        "lock_window_s": 600,
        "history_count": 5,
        "check_common": True,
        "max_age_days": 0,
        "ip_rate_max": 20,
        "ip_rate_window_s": 300,
    },
    "ldap": {
        "url": "",
        "starttls": False,
        "bind_dn": "",
        "base_dn": "",
        "user_filter": "(&(objectClass=person)(uid={username}))",
        "group_attr": "memberOf",
        "group_map": {},
        "group_rules": [],
        "nested_groups": False,
        "sync_interval_s": DEFAULT_LDAP_SYNC_INTERVAL_S,
        "default_role": "viewer",
        "jit_provision": True,
        "verify_tls": True,
        "id_attribute": ID_ATTRIBUTE_DEFAULT,
    },
    "saml": {
        "sp_base_url": "",
        "idp_entity_id": "",
        "idp_sso_url": "",
        "idp_slo_url": "",
        "idp_cert_pem": "",
        "idp_certs_pem": [],
        "sign_requests": False,
        "role_attr": "groups",
        "group_map": {},
        "group_rules": [],
        "default_role": "viewer",
        "jit_provision": True,
    },
    "oidc": {
        "enabled": False,
        "issuer_url": "",
        "client_id": "",
        "redirect_uri": "",
        "scopes": "openid profile email groups",
        "groups_claim": "groups",
        "group_map": {},
        "group_rules": [],
        "default_role": "viewer",
        "jit_provision": True,
        "allow_private_ip": False,
    },
    "siem": {
        "syslog_host": "",
        "syslog_port": 6514,
        "syslog_tls": True,
        "webhook_url": "",
        "format": "json",
        "retention_days": SIEM_RETENTION_DEFAULT_DAYS,
        "allow_private_ip": False,
    },
    "acme": {
        "directory_url": "https://acme-v02.api.letsencrypt.org/directory",
        "email": "",
        "domains": [],
        "renew_days_before": 30,
        "allow_private_ip": False,
    },
    "network": {
        "trusted_proxies": [],
        "admin_allowlist": [],
        "egress_proxy": "",
    },
    # step-up for LDAP accounts: an LDAP password session meets no floor above 1; `directory_exempt` lifts the floors
    # and freshness for LDAP accounts (the documented off switch). Service-account keys meet every floor and skip the
    # recent-proof window while `service_accounts_exempt` is on.
    # `admin_max_age_s`: how recent (seconds) a session's sign-in must be for writes that need RW on an admin-class
    # function (0: no limit). Per-function step-up is stored here too, one key per function: "<function>" or
    # "<function>:RW" / "<function>:RO" -> {"aal", "max_age_s", "min_level"} (signin.step_up_requirement).
    "step_up": {
        "directory_exempt": False,
        "service_accounts_exempt": True,
        "admin_max_age_s": 0,
    },
    # a service-account key created or renewed by a caller other than the built-in administrator lives at most this
    # many days; 3650 (the global maximum) turns the cap off
    "service_accounts": {
        "delegated_max_days": 90,
    },
    # SSO assurance: a federated sign-in is aal 2 only when the provider asserts a multi-factor sign-in: `amr` holds
    # `mfa`, or values from two distinct factor classes (knowledge pwd/pin/kba, possession otp/hwk/swk/sms/tel/sc,
    # inherence fpt/face/iris/retina/vbm), or its acr / AuthnContextClassRef is listed in `mfa_contexts`. Otherwise
    # aal 1; LDAP is always 1. The site may edit the list.
    "sso": {
        "mfa_contexts": [
            "https://refeds.org/profile/mfa",
            "http://schemas.microsoft.com/claims/multipleauthn",
            "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorContract",
            "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorUnregistered",
        ],
    },
    "devices": {
        "legacy_role": "device",
        "web_role": "device-web",
        "intake_role": "device-intake",
        "station_role": "device-station",
        "cli_role": "device-cli",
        "ha_role": "device-ha",
        "reader_role": "device-reader",
    },
}

DEVICE_ROLE_KEYS = tuple(DEFAULTS["devices"])
# D-03 / §16.2 #16: no device kind (all 7 keys, including legacy_role, ha_role, and reader_role) may hold an
# administrator-class role; enforced in Python here, in rbac.create_role/update_role, and by PostgreSQL triggers.
NO_ADMIN_DEVICE_ROLE_KEYS = DEVICE_ROLE_KEYS

_DEVICE_ROLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _read_nofollow(path: Path, max_bytes: int = 1024 * 1024) -> bytes:
    """Read a remaining root-owned file (TLS certs, root switches) without following links."""
    try:
        return safe_fs.read_bytes(path, max_bytes=max_bytes)
    except FileNotFoundError:
        return b""


def _write_atomic(dest: Path, data: bytes, mode: int = 0o600) -> None:
    """Delegate atomic writes of remaining root-owned files (TLS `certs.py`, root switches) to `pairing._write_atomic`.
    The file and its folder get what perms.TABLE names for them (the settings folder keeps its setgid bit: F-075)."""
    from .. import pairing, perms

    safe_fs.makedirs(dest.parent)
    fixing = perms.supported() and safe_fs.supported()
    if fixing and perms.lookup(perms.key_of(dest.parent)) is not None:
        try:                        # the folder first: the file is never left in a folder more open than its entry
            perms.fix(dest.parent)
        except OSError:
            pass
    pairing._write_atomic(dest, data, mode)
    if fixing:
        key = perms.key_of(dest)
        if perms.lookup(key) is not None:
            try:
                perms.fix(dest, key)
            except OSError:
                pass


# Sign-in toggles that need a phishing-resistant factor: with none registered they would leave every account they
# cover restricted to enrolment (ctx.begin_user adds enrol_phr), so they are refused at save until one exists.
PHISHING_RESISTANT_TOGGLES = ("require_phishing_resistant_admins", "require_phishing_resistant_all_local")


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


def phishing_resistant_toggle_problem(new_policy: Any) -> str | None:
    """The refusal text when `new_policy` turns on a phishing-resistant requirement while no registered sign-in
    provider is phishing-resistant (from the provider registry); None otherwise."""
    if not isinstance(new_policy, dict):
        return None
    toggles = new_policy.get("toggles") if isinstance(new_policy.get("toggles"), dict) else {}
    asked = [
        key for key in PHISHING_RESISTANT_TOGGLES
        if _parse_bool(toggles.get(key, new_policy.get(key, False)), False)
    ]
    if not asked:
        return None
    from .auth import registry

    if any(bool(getattr(p, "phishing_resistant", False)) for p in registry.all_providers()):
        return None
    return (
        f"Cannot enable {', '.join(asked)}: no phishing-resistant sign-in method is available on this Hub, so "
        "every account it covers could only enrol"
    )


def device_role_problem(devices: dict, *, tx: Any = None) -> str | None:
    """Why the `devices` section may not be saved, or None: a role id that does not exist, or any of the 7
    `NO_ADMIN_DEVICE_ROLE_KEYS` given an administrator-class role (D-03)."""
    from . import rbac

    for key in DEVICE_ROLE_KEYS:
        role = str((devices or {}).get(key) or "").strip().lower()
        if role and rbac.get_role(role, tx=tx) is None:
            return f"devices.{key} names no role {role!r}"
    for key in NO_ADMIN_DEVICE_ROLE_KEYS:
        role = str((devices or {}).get(key) or "").strip().lower()
        if role and rbac.is_admin_role(role, tx=tx):
            return f"devices.{key} cannot be the administrator-class role {role!r}"
    return None


def effective_audit_keep_days(
    pol: dict | None = None,
    *,
    events_keep_days: int | None = None,
) -> tuple[int, str | None]:
    """Compute effective Enterprise audit retention (§6.3, D-07):
    `min(events.keep_days, siem.retention_days if > 0)`, raised to floor 365 (with notice) and capped at 3650."""
    if events_keep_days is None:
        try:
            cfg = config.load()
            events_keep_days = int((cfg.get("events") or {}).get("keep_days", 400))
        except Exception:  # noqa: BLE001
            events_keep_days = 400
    base_days = int(events_keep_days)
    siem_days = int(((pol or {}).get("siem") or {}).get("retention_days", 0) or 0)
    raw = min(base_days, siem_days) if siem_days > 0 else base_days
    if raw < AUDIT_KEEP_FLOOR_DAYS:
        return AUDIT_KEEP_FLOOR_DAYS, AUDIT_KEEP_RAISED_NOTICE
    return min(raw, AUDIT_KEEP_CAP_DAYS), None


def _parse_bool(val: object, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def _parse_int(val: object, default: int, minimum: int = 1, maximum: int | None = None) -> int:
    try:
        parsed = int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    out = max(minimum, parsed)
    if maximum is not None:
        out = min(maximum, out)
    return out


def _normalize_group_rules(raw_rules: object) -> list[dict[str, str]]:
    if not isinstance(raw_rules, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        grp = str(item.get("group", "")).strip()
        role = str(item.get("role", "")).strip()
        if grp and role:
            out.append({"group": grp, "role": role})
    return out


def _normalize_str_list(raw_list: object) -> list[str]:
    if not isinstance(raw_list, list):
        return []
    return [str(v).strip() for v in raw_list if v is not None and str(v).strip()]


_ID_ATTRIBUTE_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}")


def _parse_id_attribute(raw: object) -> str:
    """`ldap.id_attribute`: `auto`, `dn` (the off switch: accounts keyed on the DN) or one attribute name; anything
    else is the default, never a filter fragment."""
    text = str(raw or "").strip()
    if text.lower() in ("auto", "dn"):
        return text.lower()
    return text if _ID_ATTRIBUTE_RE.fullmatch(text) else ID_ATTRIBUTE_DEFAULT


# A per-function step-up key in section `step_up`: a function, alone or with the level it applies to.
_STEP_UP_FN_RE = re.compile(r"([a-z]+\.[a-z_]+)(?::R[WO])?")
MAX_STEP_UP_FUNCTIONS = 64


def _normalize_step_up_functions(raw_step: dict) -> dict[str, dict[str, int]]:
    """The per-function step-up entries of a `step_up` section: "<function>[:RW|:RO]" -> {"aal" 1-3, "max_age_s"
    0-ROOT_OP_MAX_AGE_LIMIT_S, "min_level" 0-2}. A value of None removes the entry. A key that names no function, or a
    value that is not an object, is refused (never dropped: a step-up asked for must not silently not apply)."""
    from . import rbac

    out: dict[str, dict[str, int]] = {}
    for key, val in raw_step.items():
        if key in DEFAULTS["step_up"] or val is None:
            continue
        m = _STEP_UP_FN_RE.fullmatch(str(key))
        if m is None or m.group(1) not in rbac.ALL_FUNCTIONS:
            raise PolicyError(f"step_up.{key} names no function (use <function> or <function>:RW / :RO)")
        if not isinstance(val, dict):
            raise PolicyError(f"step_up.{key} must be an object with aal, max_age_s and min_level")
        out[str(key)] = {
            "aal": _parse_int(val.get("aal"), 1, minimum=1, maximum=3),
            "max_age_s": _parse_int(val.get("max_age_s"), 0, minimum=0, maximum=ROOT_OP_MAX_AGE_LIMIT_S),
            "min_level": _parse_int(val.get("min_level"), 0, minimum=0, maximum=2),
        }
    if len(out) > MAX_STEP_UP_FUNCTIONS:
        raise PolicyError(f"step_up holds more than {MAX_STEP_UP_FUNCTIONS} per-function entries")
    return out


def _normalize_policy(data: dict | None) -> dict:
    out = copy.deepcopy(DEFAULTS)
    if not isinstance(data, dict):
        return out

    raw_toggles = data.get("toggles")
    if isinstance(raw_toggles, dict):
        for key in TOGGLE_KEYS:
            if key in raw_toggles:
                out["toggles"][key] = _parse_bool(raw_toggles[key], out["toggles"][key])

    raw_sessions = data.get("sessions")
    if isinstance(raw_sessions, dict):
        for key, default in DEFAULTS["sessions"].items():
            if key in raw_sessions:
                if key in ("manager_min_aal", "admin_min_aal", "auditor_min_aal"):
                    out["sessions"][key] = _parse_int(raw_sessions[key], default, minimum=1, maximum=3)
                elif key in ("root_op_max_age_s", "manage_step_up_max_age_s"):
                    out["sessions"][key] = _parse_int(raw_sessions[key], default, minimum=0, maximum=ROOT_OP_MAX_AGE_LIMIT_S)
                elif key == "max_sessions_per_user":
                    out["sessions"][key] = _parse_int(raw_sessions[key], default, minimum=1, maximum=1000)
                else:
                    out["sessions"][key] = _parse_int(raw_sessions[key], default, minimum=60)

    raw_pw = data.get("password")
    if isinstance(raw_pw, dict):
        out["password"]["min_length"] = _parse_int(raw_pw.get("min_length"), DEFAULTS["password"]["min_length"], minimum=8)
        out["password"]["lock_max"] = _parse_int(raw_pw.get("lock_max"), DEFAULTS["password"]["lock_max"], minimum=1)
        out["password"]["lock_window_s"] = _parse_int(raw_pw.get("lock_window_s"), DEFAULTS["password"]["lock_window_s"], minimum=10)
        out["password"]["history_count"] = _parse_int(raw_pw.get("history_count"), DEFAULTS["password"]["history_count"], minimum=0)
        if "check_common" in raw_pw:
            out["password"]["check_common"] = _parse_bool(raw_pw["check_common"], DEFAULTS["password"]["check_common"])
        out["password"]["max_age_days"] = _parse_int(raw_pw.get("max_age_days"), DEFAULTS["password"]["max_age_days"], minimum=0, maximum=3650)
        out["password"]["ip_rate_max"] = _parse_int(raw_pw.get("ip_rate_max"), DEFAULTS["password"]["ip_rate_max"], minimum=1)
        out["password"]["ip_rate_window_s"] = _parse_int(raw_pw.get("ip_rate_window_s"), DEFAULTS["password"]["ip_rate_window_s"], minimum=10)

    raw_ldap = data.get("ldap")
    if isinstance(raw_ldap, dict):
        for key in ("url", "bind_dn", "base_dn", "user_filter", "group_attr", "default_role"):
            if key in raw_ldap and raw_ldap[key] is not None:
                out["ldap"][key] = str(raw_ldap[key])
        if "id_attribute" in raw_ldap:
            out["ldap"]["id_attribute"] = _parse_id_attribute(raw_ldap["id_attribute"])
        for key in ("starttls", "jit_provision", "verify_tls", "nested_groups"):
            if key in raw_ldap:
                out["ldap"][key] = _parse_bool(raw_ldap[key], out["ldap"][key])
        if "sync_interval_s" in raw_ldap:
            out["ldap"]["sync_interval_s"] = _parse_int(raw_ldap["sync_interval_s"], DEFAULTS["ldap"]["sync_interval_s"], minimum=0)
        if isinstance(raw_ldap.get("group_map"), dict):
            out["ldap"]["group_map"] = {
                str(k): str(v) for k, v in raw_ldap["group_map"].items() if str(k).strip() and str(v).strip()
            }
        if "group_rules" in raw_ldap:
            out["ldap"]["group_rules"] = _normalize_group_rules(raw_ldap["group_rules"])

    raw_saml = data.get("saml")
    if isinstance(raw_saml, dict):
        for key in ("sp_base_url", "idp_entity_id", "idp_sso_url", "idp_slo_url", "idp_cert_pem", "role_attr", "default_role"):
            if key in raw_saml and raw_saml[key] is not None:
                out["saml"][key] = str(raw_saml[key])
        for key in ("jit_provision", "sign_requests"):
            if key in raw_saml:
                out["saml"][key] = _parse_bool(raw_saml[key], out["saml"][key])
        if isinstance(raw_saml.get("group_map"), dict):
            out["saml"]["group_map"] = {
                str(k): str(v) for k, v in raw_saml["group_map"].items() if str(k).strip() and str(v).strip()
            }
        if "group_rules" in raw_saml:
            out["saml"]["group_rules"] = _normalize_group_rules(raw_saml["group_rules"])
        if "idp_certs_pem" in raw_saml:
            out["saml"]["idp_certs_pem"] = _normalize_str_list(raw_saml["idp_certs_pem"])
        if not out["saml"]["idp_certs_pem"] and out["saml"]["idp_cert_pem"].strip():
            out["saml"]["idp_certs_pem"] = [out["saml"]["idp_cert_pem"].strip()]
        elif out["saml"]["idp_certs_pem"] and not out["saml"]["idp_cert_pem"].strip():
            out["saml"]["idp_cert_pem"] = out["saml"]["idp_certs_pem"][0]

    raw_oidc = data.get("oidc")
    if isinstance(raw_oidc, dict):
        for key in ("issuer_url", "client_id", "redirect_uri", "scopes", "groups_claim", "default_role"):
            if key in raw_oidc and raw_oidc[key] is not None:
                out["oidc"][key] = str(raw_oidc[key])
        for key in ("enabled", "jit_provision", "allow_private_ip"):
            if key in raw_oidc:
                out["oidc"][key] = _parse_bool(raw_oidc[key], out["oidc"][key])
        if isinstance(raw_oidc.get("group_map"), dict):
            out["oidc"]["group_map"] = {
                str(k): str(v) for k, v in raw_oidc["group_map"].items() if str(k).strip() and str(v).strip()
            }
        if "group_rules" in raw_oidc:
            out["oidc"]["group_rules"] = _normalize_group_rules(raw_oidc["group_rules"])

    raw_siem = data.get("siem")
    if isinstance(raw_siem, dict):
        for key in ("syslog_host", "webhook_url", "format"):
            if key in raw_siem and raw_siem[key] is not None:
                out["siem"][key] = str(raw_siem[key])
        for key in ("syslog_tls", "allow_private_ip"):
            if key in raw_siem:
                out["siem"][key] = _parse_bool(raw_siem[key], out["siem"][key])
        if "syslog_port" in raw_siem:
            out["siem"]["syslog_port"] = _parse_int(raw_siem["syslog_port"], DEFAULTS["siem"]["syslog_port"], minimum=1)
        if "retention_days" in raw_siem:
            out["siem"]["retention_days"] = _parse_int(raw_siem["retention_days"], DEFAULTS["siem"]["retention_days"], minimum=0)

    raw_acme = data.get("acme")
    if isinstance(raw_acme, dict):
        for key in ("directory_url", "email"):
            if key in raw_acme and raw_acme[key] is not None:
                out["acme"][key] = str(raw_acme[key])
        if "allow_private_ip" in raw_acme:
            out["acme"]["allow_private_ip"] = _parse_bool(raw_acme["allow_private_ip"], out["acme"]["allow_private_ip"])
        if "renew_days_before" in raw_acme:
            out["acme"]["renew_days_before"] = _parse_int(raw_acme["renew_days_before"], DEFAULTS["acme"]["renew_days_before"], minimum=1)
        if "domains" in raw_acme:
            out["acme"]["domains"] = _normalize_str_list(raw_acme["domains"])

    raw_net = data.get("network")
    if isinstance(raw_net, dict):
        for key in ("trusted_proxies", "admin_allowlist"):
            if key in raw_net:
                entries = _normalize_str_list(raw_net[key])
                norm_entries: list[str] = []
                for entry in entries:
                    try:
                        net = ipaddress.ip_network(entry, strict=False)
                    except ValueError as exc:
                        raise PolicyError(f"Invalid CIDR in network.{key}: {entry!r}") from exc
                    if key == "trusted_proxies" and net.prefixlen == 0:
                        raise PolicyError(f"Wildcard CIDR {entry!r} is not allowed in network.trusted_proxies")
                    norm_entries.append(str(net))
                out["network"][key] = norm_entries
        if "egress_proxy" in raw_net:
            from .egress import parse_proxy

            try:
                proxy = parse_proxy(raw_net["egress_proxy"])
            except ValueError as exc:
                raise PolicyError(f"Invalid network.egress_proxy: {exc}") from exc
            out["network"]["egress_proxy"] = "" if proxy is None else str(raw_net["egress_proxy"]).strip()

    raw_step = data.get("step_up")
    if isinstance(raw_step, dict) and "directory_exempt" in raw_step:
        out["step_up"]["directory_exempt"] = _parse_bool(raw_step["directory_exempt"], False)
    if isinstance(raw_step, dict) and "service_accounts_exempt" in raw_step:
        out["step_up"]["service_accounts_exempt"] = _parse_bool(raw_step["service_accounts_exempt"], True)
    if isinstance(raw_step, dict) and "admin_max_age_s" in raw_step:
        out["step_up"]["admin_max_age_s"] = _parse_int(raw_step["admin_max_age_s"], 0, minimum=0,
                                                       maximum=ROOT_OP_MAX_AGE_LIMIT_S)
    if isinstance(raw_step, dict):
        out["step_up"].update(_normalize_step_up_functions(raw_step))

    raw_sa = data.get("service_accounts")
    if isinstance(raw_sa, dict) and "delegated_max_days" in raw_sa:
        from .service_accounts import MAX_LIFETIME_DAYS

        out["service_accounts"]["delegated_max_days"] = _parse_int(
            raw_sa["delegated_max_days"], DEFAULTS["service_accounts"]["delegated_max_days"], minimum=1,
            maximum=MAX_LIFETIME_DAYS,
        )

    raw_sso = data.get("sso")
    if isinstance(raw_sso, dict) and "mfa_contexts" in raw_sso:
        out["sso"]["mfa_contexts"] = [c[:256] for c in _normalize_str_list(raw_sso["mfa_contexts"])][:32]

    raw_dev = data.get("devices")
    if isinstance(raw_dev, dict):
        for key in DEVICE_ROLE_KEYS:
            if key in raw_dev and raw_dev[key] is not None:
                val = str(raw_dev[key]).strip().lower()
                if not _DEVICE_ROLE_RE.match(val):
                    raise PolicyError(f"Invalid role id in devices.{key}: {raw_dev[key]!r}")
                out["devices"][key] = val

    return out


def _parse_group_rules_xml(parent: ET.Element) -> list[dict[str, str]]:
    gr_el = parent.find("group_rules")
    if gr_el is None:
        return []
    rules: list[dict[str, str]] = []
    for e in gr_el:
        if e.tag not in ("rule", "entry"):
            continue
        grp = e.attrib.get("group", "").strip()
        role = e.attrib.get("role", "").strip()
        if grp and role:
            rules.append({"group": grp, "role": role})
    return rules


def _parse_xml(raw: bytes | str) -> dict:
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    if not raw_bytes.strip():
        return copy.deepcopy(DEFAULTS)
    try:
        root = DET.fromstring(raw_bytes)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise PolicyError(f"Malformed enterprise policy XML: {exc}") from exc
    if root.tag != "enterprise-policy":
        raise PolicyError("Invalid enterprise policy root element")

    data: dict = {
        "toggles": {},
        "sessions": {},
        "password": {},
        "ldap": {},
        "saml": {},
        "oidc": {},
        "siem": {},
        "acme": {},
        "network": {},
    }

    toggles_el = root.find("toggles")
    if toggles_el is not None:
        for child in toggles_el.findall("toggle"):
            name = child.attrib.get("name", "")
            if name in TOGGLE_KEYS:
                data["toggles"][name] = child.attrib.get("value", "")

    sess_el = root.find("sessions")
    if sess_el is not None:
        for key in DEFAULTS["sessions"]:
            if key in sess_el.attrib:
                data["sessions"][key] = sess_el.attrib[key]

    pw_el = root.find("password")
    if pw_el is not None:
        for key in DEFAULTS["password"]:
            if key in pw_el.attrib:
                data["password"][key] = pw_el.attrib[key]

    ldap_el = root.find("ldap")
    if ldap_el is not None:
        for key in (
            "url", "starttls", "bind_dn", "base_dn", "user_filter", "group_attr",
            "nested_groups", "sync_interval_s", "default_role", "jit_provision", "verify_tls", "id_attribute",
        ):
            if key in ldap_el.attrib:
                data["ldap"][key] = ldap_el.attrib[key]
        gm_el = ldap_el.find("group_map")
        if gm_el is not None:
            data["ldap"]["group_map"] = {
                e.attrib["group"]: e.attrib["role"]
                for e in gm_el.findall("entry")
                if e.attrib.get("group") and e.attrib.get("role")
            }
        if ldap_el.find("group_rules") is not None:
            data["ldap"]["group_rules"] = _parse_group_rules_xml(ldap_el)

    saml_el = root.find("saml")
    if saml_el is not None:
        for key in (
            "sp_base_url", "idp_entity_id", "idp_sso_url", "idp_slo_url",
            "sign_requests", "role_attr", "default_role", "jit_provision",
        ):
            if key in saml_el.attrib:
                data["saml"][key] = saml_el.attrib[key]
        cert_el = saml_el.find("idp_cert_pem")
        if cert_el is not None and cert_el.text is not None:
            data["saml"]["idp_cert_pem"] = cert_el.text
        certs_el = saml_el.find("idp_certs_pem")
        if certs_el is not None:
            data["saml"]["idp_certs_pem"] = [
                c.text.strip() for c in certs_el.findall("cert") if c.text and c.text.strip()
            ]
        gm_el = saml_el.find("group_map")
        if gm_el is not None:
            data["saml"]["group_map"] = {
                e.attrib["group"]: e.attrib["role"]
                for e in gm_el.findall("entry")
                if e.attrib.get("group") and e.attrib.get("role")
            }
        if saml_el.find("group_rules") is not None:
            data["saml"]["group_rules"] = _parse_group_rules_xml(saml_el)

    oidc_el = root.find("oidc")
    if oidc_el is not None:
        for key in (
            "enabled", "issuer_url", "client_id", "redirect_uri", "scopes",
            "groups_claim", "default_role", "jit_provision", "allow_private_ip",
        ):
            if key in oidc_el.attrib:
                data["oidc"][key] = oidc_el.attrib[key]
        gm_el = oidc_el.find("group_map")
        if gm_el is not None:
            data["oidc"]["group_map"] = {
                e.attrib["group"]: e.attrib["role"]
                for e in gm_el.findall("entry")
                if e.attrib.get("group") and e.attrib.get("role")
            }
        if oidc_el.find("group_rules") is not None:
            data["oidc"]["group_rules"] = _parse_group_rules_xml(oidc_el)

    siem_el = root.find("siem")
    if siem_el is not None:
        for key in DEFAULTS["siem"]:
            if key in siem_el.attrib:
                data["siem"][key] = siem_el.attrib[key]

    acme_el = root.find("acme")
    if acme_el is not None:
        for key in ("directory_url", "email", "renew_days_before", "allow_private_ip"):
            if key in acme_el.attrib:
                data["acme"][key] = acme_el.attrib[key]
        domains_el = acme_el.find("domains")
        if domains_el is not None:
            data["acme"]["domains"] = [
                d.text.strip() for d in domains_el.findall("domain") if d.text and d.text.strip()
            ]

    net_el = root.find("network")
    if net_el is not None:
        for key in ("trusted_proxies", "admin_allowlist"):
            sub_el = net_el.find(key)
            if sub_el is not None:
                data["network"][key] = [
                    e.text.strip() for e in sub_el.findall("entry") if e.text and e.text.strip()
                ]
        proxy_el = net_el.find("egress_proxy")
        if proxy_el is not None:
            data["network"]["egress_proxy"] = (proxy_el.text or "").strip()

    step_el = root.find("step_up")
    if step_el is not None:
        data["step_up"] = {
            key: step_el.attrib[key] for key in DEFAULTS["step_up"] if key in step_el.attrib
        }
        for fn_el in step_el.findall("function"):
            name = fn_el.attrib.get("name", "")
            level = fn_el.attrib.get("level", "")
            data["step_up"][f"{name}:{level}" if level else name] = {
                key: fn_el.attrib[key] for key in ("aal", "max_age_s", "min_level") if key in fn_el.attrib
            }

    sa_el = root.find("service_accounts")
    if sa_el is not None:
        data["service_accounts"] = {
            key: sa_el.attrib[key] for key in DEFAULTS["service_accounts"] if key in sa_el.attrib
        }

    sso_el = root.find("sso")
    if sso_el is not None:
        ctx_el = sso_el.find("mfa_contexts")
        if ctx_el is not None:
            data["sso"] = {
                "mfa_contexts": [e.text.strip() for e in ctx_el.findall("entry") if e.text and e.text.strip()]
            }

    dev_el = root.find("devices")
    if dev_el is not None:
        data["devices"] = {key: dev_el.attrib[key] for key in DEVICE_ROLE_KEYS if key in dev_el.attrib}

    return _normalize_policy(data)


def _strip_ctrl(val: str | None, *, keep_newlines: bool = False) -> str:
    """Strip XML-illegal ASCII control characters (ord < 0x20)."""
    if keep_newlines:
        return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20 or ch in ("\n", "\r"))
    return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20)


def _render_group_rules(lines: list[str], rules: list[dict], indent: str = "    ") -> None:
    lines.append(f"{indent}<group_rules>")
    for rule in rules:
        lines.append(
            f"{indent}  <rule group={quoteattr(_strip_ctrl(rule['group']))} role={quoteattr(_strip_ctrl(rule['role']))}/>"
        )
    lines.append(f"{indent}</group_rules>")


def _render_xml(pol: dict) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-policy version="1">']
    lines.append("  <toggles>")
    for key in TOGGLE_KEYS:
        val = "true" if pol["toggles"].get(key) else "false"
        lines.append(f"    <toggle name={quoteattr(_strip_ctrl(key))} value={quoteattr(val)}/>")
    lines.append("  </toggles>")

    s = pol["sessions"]
    lines.append(
        f'  <sessions browser_idle_s={quoteattr(str(int(s["browser_idle_s"])))} '
        f'browser_abs_s={quoteattr(str(int(s["browser_abs_s"])))} '
        f'client_sliding_s={quoteattr(str(int(s["client_sliding_s"])))} '
        f'client_abs_s={quoteattr(str(int(s["client_abs_s"])))} '
        f'max_sessions_per_user={quoteattr(str(int(s["max_sessions_per_user"])))} '
        f'sso_client_sliding_s={quoteattr(str(int(s["sso_client_sliding_s"])))} '
        f'sso_client_abs_s={quoteattr(str(int(s["sso_client_abs_s"])))} '
        f'manager_min_aal={quoteattr(str(int(s.get("manager_min_aal", 1))))} '
        f'admin_min_aal={quoteattr(str(int(s.get("admin_min_aal", 1))))} '
        f'root_op_max_age_s={quoteattr(str(int(s.get("root_op_max_age_s", DEFAULTS["sessions"]["root_op_max_age_s"]))))} '
        f'auditor_min_aal={quoteattr(str(int(s.get("auditor_min_aal", 1))))} '
        f'manage_step_up_max_age_s={quoteattr(str(int(s.get("manage_step_up_max_age_s", 0))))}/>'
    )

    p = pol["password"]
    lines.append(
        f'  <password min_length={quoteattr(str(int(p["min_length"])))} '
        f'lock_max={quoteattr(str(int(p["lock_max"])))} '
        f'lock_window_s={quoteattr(str(int(p["lock_window_s"])))} '
        f'history_count={quoteattr(str(int(p["history_count"])))} '
        f'check_common={quoteattr("true" if p["check_common"] else "false")} '
        f'max_age_days={quoteattr(str(int(p["max_age_days"])))} '
        f'ip_rate_max={quoteattr(str(int(p["ip_rate_max"])))} '
        f'ip_rate_window_s={quoteattr(str(int(p["ip_rate_window_s"])))}/>'
    )

    ld = pol["ldap"]
    lines.append(
        f'  <ldap url={quoteattr(_strip_ctrl(ld["url"]))} '
        f'starttls={quoteattr("true" if ld["starttls"] else "false")} '
        f'bind_dn={quoteattr(_strip_ctrl(ld["bind_dn"]))} '
        f'base_dn={quoteattr(_strip_ctrl(ld["base_dn"]))} '
        f'user_filter={quoteattr(_strip_ctrl(ld["user_filter"]))} '
        f'group_attr={quoteattr(_strip_ctrl(ld["group_attr"]))} '
        f'nested_groups={quoteattr("true" if ld["nested_groups"] else "false")} '
        f'sync_interval_s={quoteattr(str(int(ld["sync_interval_s"])))} '
        f'default_role={quoteattr(_strip_ctrl(ld["default_role"]))} '
        f'jit_provision={quoteattr("true" if ld["jit_provision"] else "false")} '
        f'verify_tls={quoteattr("true" if ld["verify_tls"] else "false")} '
        f'id_attribute={quoteattr(_strip_ctrl(ld.get("id_attribute") or ID_ATTRIBUTE_DEFAULT))}>'
    )
    lines.append("    <group_map>")
    for grp, role in ld.get("group_map", {}).items():
        lines.append(f"      <entry group={quoteattr(_strip_ctrl(grp))} role={quoteattr(_strip_ctrl(role))}/>")
    lines.append("    </group_map>")
    _render_group_rules(lines, ld.get("group_rules", []))
    lines.append("  </ldap>")

    sm = pol["saml"]
    lines.append(
        f'  <saml sp_base_url={quoteattr(_strip_ctrl(sm["sp_base_url"]))} '
        f'idp_entity_id={quoteattr(_strip_ctrl(sm["idp_entity_id"]))} '
        f'idp_sso_url={quoteattr(_strip_ctrl(sm["idp_sso_url"]))} '
        f'idp_slo_url={quoteattr(_strip_ctrl(sm["idp_slo_url"]))} '
        f'sign_requests={quoteattr("true" if sm["sign_requests"] else "false")} '
        f'role_attr={quoteattr(_strip_ctrl(sm["role_attr"]))} '
        f'default_role={quoteattr(_strip_ctrl(sm["default_role"]))} '
        f'jit_provision={quoteattr("true" if sm["jit_provision"] else "false")}>'
    )
    lines.append(f"    <idp_cert_pem>{escape(_strip_ctrl(sm.get('idp_cert_pem', ''), keep_newlines=True))}</idp_cert_pem>")
    lines.append("    <idp_certs_pem>")
    for cert in sm.get("idp_certs_pem", []):
        lines.append(f"      <cert>{escape(_strip_ctrl(cert, keep_newlines=True))}</cert>")
    lines.append("    </idp_certs_pem>")
    lines.append("    <group_map>")
    for grp, role in sm.get("group_map", {}).items():
        lines.append(f"      <entry group={quoteattr(_strip_ctrl(grp))} role={quoteattr(_strip_ctrl(role))}/>")
    lines.append("    </group_map>")
    _render_group_rules(lines, sm.get("group_rules", []))
    lines.append("  </saml>")

    oc = pol["oidc"]
    lines.append(
        f'  <oidc enabled={quoteattr("true" if oc["enabled"] else "false")} '
        f'issuer_url={quoteattr(_strip_ctrl(oc["issuer_url"]))} '
        f'client_id={quoteattr(_strip_ctrl(oc["client_id"]))} '
        f'redirect_uri={quoteattr(_strip_ctrl(oc["redirect_uri"]))} '
        f'scopes={quoteattr(_strip_ctrl(oc["scopes"]))} '
        f'groups_claim={quoteattr(_strip_ctrl(oc["groups_claim"]))} '
        f'default_role={quoteattr(_strip_ctrl(oc["default_role"]))} '
        f'jit_provision={quoteattr("true" if oc["jit_provision"] else "false")} '
        f'allow_private_ip={quoteattr("true" if oc["allow_private_ip"] else "false")}>'
    )
    lines.append("    <group_map>")
    for grp, role in oc.get("group_map", {}).items():
        lines.append(f"      <entry group={quoteattr(_strip_ctrl(grp))} role={quoteattr(_strip_ctrl(role))}/>")
    lines.append("    </group_map>")
    _render_group_rules(lines, oc.get("group_rules", []))
    lines.append("  </oidc>")

    si = pol["siem"]
    lines.append(
        f'  <siem syslog_host={quoteattr(_strip_ctrl(si["syslog_host"]))} '
        f'syslog_port={quoteattr(str(int(si["syslog_port"])))} '
        f'syslog_tls={quoteattr("true" if si["syslog_tls"] else "false")} '
        f'webhook_url={quoteattr(_strip_ctrl(si["webhook_url"]))} '
        f'format={quoteattr(_strip_ctrl(si["format"]))} '
        f'retention_days={quoteattr(str(int(si["retention_days"])))} '
        f'allow_private_ip={quoteattr("true" if si["allow_private_ip"] else "false")}/>'
    )

    ac = pol["acme"]
    lines.append(
        f'  <acme directory_url={quoteattr(_strip_ctrl(ac["directory_url"]))} '
        f'email={quoteattr(_strip_ctrl(ac["email"]))} '
        f'renew_days_before={quoteattr(str(int(ac["renew_days_before"])))} '
        f'allow_private_ip={quoteattr("true" if ac["allow_private_ip"] else "false")}>'
    )
    lines.append("    <domains>")
    for dom in ac.get("domains", []):
        lines.append(f"      <domain>{escape(_strip_ctrl(dom))}</domain>")
    lines.append("    </domains>")
    lines.append("  </acme>")

    nw = pol["network"]
    lines.append("  <network>")
    for key in ("trusted_proxies", "admin_allowlist"):
        lines.append(f"    <{key}>")
        for val in nw.get(key, []):
            lines.append(f"      <entry>{escape(_strip_ctrl(val))}</entry>")
        lines.append(f"    </{key}>")
    if nw.get("egress_proxy"):
        lines.append(f"    <egress_proxy>{escape(_strip_ctrl(nw['egress_proxy']))}</egress_proxy>")
    lines.append("  </network>")

    su = pol.get("step_up") or DEFAULTS["step_up"]
    fn_entries = sorted((k, v) for k, v in su.items() if k not in DEFAULTS["step_up"] and isinstance(v, dict))
    lines.append(
        f'  <step_up directory_exempt={quoteattr("true" if su.get("directory_exempt") else "false")}'
        f' service_accounts_exempt={quoteattr("true" if su.get("service_accounts_exempt", True) else "false")}'
        f' admin_max_age_s={quoteattr(str(int(su.get("admin_max_age_s", 0) or 0)))}'
        + (">" if fn_entries else "/>")
    )
    for key, entry in fn_entries:
        name, _sep, level = key.partition(":")
        lines.append(
            f"    <function name={quoteattr(_strip_ctrl(name))}"
            + (f" level={quoteattr(_strip_ctrl(level))}" if level else "")
            + f" aal={quoteattr(str(int(entry.get('aal', 1))))}"
            f" max_age_s={quoteattr(str(int(entry.get('max_age_s', 0))))}"
            f" min_level={quoteattr(str(int(entry.get('min_level', 0))))}/>"
        )
    if fn_entries:
        lines.append("  </step_up>")
    sa = pol.get("service_accounts") or DEFAULTS["service_accounts"]
    lines.append(
        f'  <service_accounts delegated_max_days='
        f'{quoteattr(str(int(sa.get("delegated_max_days", DEFAULTS["service_accounts"]["delegated_max_days"]))))}/>'
    )
    lines.append("  <sso>")
    lines.append("    <mfa_contexts>")
    for val in (pol.get("sso") or {}).get("mfa_contexts", []):
        lines.append(f"      <entry>{escape(_strip_ctrl(val))}</entry>")
    lines.append("    </mfa_contexts>")
    lines.append("  </sso>")

    dv = pol.get("devices") or DEFAULTS["devices"]
    lines.append(
        "  <devices "
        + " ".join(
            f"{key}={quoteattr(_strip_ctrl(dv.get(key, DEFAULTS['devices'][key])))}"
            for key in DEVICE_ROLE_KEYS
        )
        + "/>"
    )

    lines.append("</enterprise-policy>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _extract_pg_rows(pol: dict) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Build typed_cols, source_settings, group_rules, and device_roles for `repos.policy.append_version`."""
    from .ldap_auth import server_identity

    keep_days, _notice = effective_audit_keep_days(pol)
    toggles_on = [k for k in TOGGLE_KEYS if pol["toggles"].get(k)]
    typed_cols: dict[str, Any] = {
        "toggles_on": toggles_on,
        "admins_local_only": bool(pol["toggles"].get("admins_local_only", False)),
        "password_max_age_days": int(pol["password"]["max_age_days"]),
        "browser_idle_s": int(pol["sessions"]["browser_idle_s"]),
        "browser_abs_s": int(pol["sessions"]["browser_abs_s"]),
        "client_sliding_s": int(pol["sessions"]["client_sliding_s"]),
        "client_abs_s": int(pol["sessions"]["client_abs_s"]),
        "sso_client_sliding_s": int(pol["sessions"]["sso_client_sliding_s"]),
        "sso_client_abs_s": int(pol["sessions"]["sso_client_abs_s"]),
        "max_sessions_per_user": int(pol["sessions"]["max_sessions_per_user"]),
        "manager_min_aal": int(pol["sessions"].get("manager_min_aal", 1)),
        "admin_min_aal": int(pol["sessions"].get("admin_min_aal", 1)),
        "auditor_min_aal": int(pol["sessions"].get("auditor_min_aal", 1)),
        "sso_mfa_contexts": list((pol.get("sso") or {}).get("mfa_contexts") or []),
        "step_up_directory_exempt": bool((pol.get("step_up") or {}).get("directory_exempt", False)),
        "step_up_service_accounts_exempt": bool((pol.get("step_up") or {}).get("service_accounts_exempt", True)),
        "service_accounts_delegated_max_days": int(
            (pol.get("service_accounts") or {}).get("delegated_max_days",
                                                    DEFAULTS["service_accounts"]["delegated_max_days"])
        ),
        "audit_keep_days": int(keep_days),
    }

    issuers = {
        "ldap": server_identity(pol["ldap"]),
        "saml": str(pol["saml"].get("idp_entity_id") or "").strip(),
        "oidc": str(pol["oidc"].get("issuer_url") or "").strip().rstrip("/"),
    }
    source_settings: list[dict[str, Any]] = []
    group_rules: list[dict[str, Any]] = []
    for src in ("ldap", "saml", "oidc"):
        cfg = pol[src]
        source_settings.append(
            {
                "source": src,
                "issuer": issuers[src],
                "jit": bool(cfg.get("jit_provision", True)),
                "default_role": str(cfg.get("default_role") or "viewer").strip() or "viewer",
            }
        )
        for ord_idx, rule in enumerate(cfg.get("group_rules") or ()):
            grp = str(rule.get("group") or "").strip()
            role_id = str(rule.get("role") or "").strip()
            if grp and role_id:
                group_rules.append(
                    {
                        "source": src,
                        "kind": "rule",
                        "ord": ord_idx,
                        "group_exact": grp,
                        "role_id": role_id,
                    }
                )
        for ord_idx, (grp, role_id) in enumerate((cfg.get("group_map") or {}).items()):
            g = str(grp).strip()
            r = str(role_id).strip()
            if g and r:
                group_rules.append(
                    {
                        "source": src,
                        "kind": "map",
                        "ord": ord_idx,
                        "group_exact": g,
                        "role_id": r,
                    }
                )

    device_roles: dict[str, str] = {
        key: str(pol["devices"].get(key) or DEFAULTS["devices"][key]).strip().lower()
        for key in DEVICE_ROLE_KEYS
    }
    return typed_cols, source_settings, group_rules, device_roles


# The toggles break-glass overlays off (store/break_glass.overlay_toggles): a policy save never stores them off from
# on while it is active.
BREAK_GLASS_OVERLAY_KEYS = ("multiuser_login", "rbac")


def _apply_break_glass_toggles(toggles: dict[str, bool]) -> dict[str, bool]:
    from .store import break_glass

    return break_glass.overlay_toggles(dict(toggles))


def _outage_toggles() -> dict[str, bool]:
    """The toggles while the store is unavailable under break-glass: the defaults with login and RBAC overlaid off,
    and `mtls_enabled` from the last known network policy (store/network_lkg.py), never the default's off."""
    from .store import network_lkg

    base = dict(DEFAULTS["toggles"])
    base["mtls_enabled"] = bool(network_lkg.fallback()["mtls_enabled"])
    return _apply_break_glass_toggles(base)


def network_policy(*, tx: Any = None) -> dict:
    """The network controls in force: {"mtls_enabled", "admin_allowlist", "trusted_proxies"}. From the current policy;
    while the store is unavailable, from the last known network policy (store/network_lkg.fallback)."""
    from .store import network_lkg
    from .store.errors import StoreUnavailable

    try:
        pol = load_policy(tx=tx, apply_break_glass=False)
    except StoreUnavailable:
        return network_lkg.fallback()
    return network_lkg.from_policy(pol)


_network_generation = 0      # counts this process's policy saves: a reader caching the network controls rereads


def network_generation() -> int:
    """How many policy saves this process made (setup_page's trusted-proxy cache rereads when it changes)."""
    return _network_generation


def remember_network_policy(pol: dict) -> None:
    """Root, after a policy save: write its network controls to network-lkg.xml for an outage. A failure is logged
    and leaves the previous file; the policy save itself stands."""
    from .store import network_lkg

    global _network_generation
    _network_generation += 1
    try:
        network_lkg.write(pol)
    except OSError as exc:
        logging.getLogger("filament_kit.enterprise.policy").warning(
            "could not write the last known network policy: %s", exc
        )


def public_policy(*, read: Any = None, apply_break_glass: bool = True) -> Any:
    """Pre-sign-in policy read via `ctx.public_policy()` (version, toggles_on, admins_local_only, active_admin_exists)."""
    from . import store
    from .store import break_glass
    from .store.errors import StoreUnavailable
    from .store.repos import policy as policy_repo
    from .store.types import PublicPolicyRow

    try:
        if read is None:
            proc = "helper" if _is_root() else "service"
            read = store.get(proc).read
        row = policy_repo.public_policy(read)
    except StoreUnavailable:
        if apply_break_glass and break_glass.is_active():
            overlaid = _outage_toggles()
            return PublicPolicyRow(
                version=0,
                toggles_on=frozenset(k for k, on in overlaid.items() if on),
                admins_local_only=bool(overlaid.get("admins_local_only", False)),
                active_admin_exists=True,
            )
        raise
    if not apply_break_glass:
        return row
    base_toggles = {k: (k in row.toggles_on) for k in TOGGLE_KEYS}
    base_toggles["admins_local_only"] = bool(row.admins_local_only)
    overlaid = _apply_break_glass_toggles(base_toggles)
    return PublicPolicyRow(
        version=row.version,
        toggles_on=frozenset(k for k, on in overlaid.items() if on),
        admins_local_only=bool(overlaid.get("admins_local_only", row.admins_local_only)),
        active_admin_exists=bool(row.active_admin_exists),
    )


def load_policy(*, tx: Any = None, apply_break_glass: bool = True, allow_empty: bool = False) -> dict:
    """Load the latest enterprise policy version from PostgreSQL (`policy.document`)."""
    from . import store
    from .store.errors import StoreUnavailable
    from .store.repos import policy as policy_repo

    if tx is not None:
        rec = policy_repo.current(tx)
    else:
        if _is_root():
            with store.get("helper").read.helper() as rtx:
                rec = policy_repo.current(rtx)
        else:
            with store.get("service").read.task("status") as rtx:
                rec = policy_repo.current(rtx)

    if rec is None or not rec.document:
        if not allow_empty:
            raise StoreUnavailable("policy document missing", reason="policy_missing")
        pol = copy.deepcopy(DEFAULTS)
    else:
        pol = _parse_xml(rec.document)
        pol["toggles"]["admins_local_only"] = bool(rec.admins_local_only)
    if apply_break_glass:
        pol["toggles"] = _apply_break_glass_toggles(pol["toggles"])
    return pol


def policy_history(*, limit: int = 50, tx: Any = None) -> list[Any]:
    """Return recent append-only `PolicyDocumentRecord` versions from PostgreSQL."""
    from . import store
    from .store.repos import policy as policy_repo

    if tx is not None:
        return policy_repo.history(tx, limit=limit)
    if _is_root():
        with store.get("helper").read.helper() as rtx:
            return policy_repo.history(rtx, limit=limit)
    with store.get("service").read.task("status") as rtx:
        return policy_repo.history(rtx, limit=limit)


def save_policy(
    data: dict,
    *,
    actor_type: str = "cli",
    actor_id: str = "",
    actor_name: str = "",
    reason: str = "policy_update",
    tx: Any = None,
) -> dict:
    """Normalize and append a new enterprise policy version in one PostgreSQL transaction
    (`policy.document` + `source_setting` + `group_rule` + `device_role`).

    `data` must come from `load_policy(apply_break_glass=False)`: while break-glass is on, a policy that turns
    multi-user login or RBAC off where the stored one has it on is refused (it is the overlay, not a choice).
    Without `tx` the last known network policy (network-lkg.xml) is written once the save is committed; with `tx` the
    caller writes it with `remember_network_policy` after its own commit, never before (a rollback must not leave a
    network policy that was never saved)."""
    from . import store
    from .store import break_glass
    from .store.errors import ConstraintViolation
    from .store.repos import policy as policy_repo

    phr_problem = phishing_resistant_toggle_problem(data) or root_op_window_problem(data)
    if phr_problem:
        raise PolicyError(phr_problem)
    pol = _normalize_policy(data)
    doc_bytes = _render_xml(pol)
    doc_text = doc_bytes.decode("utf-8")
    doc_sha = hashlib.sha256(doc_bytes).digest()
    typed_cols, source_settings, group_rules, device_roles = _extract_pg_rows(pol)

    def _run(wtx: Any) -> dict:
        if break_glass.is_active():
            stored = policy_repo.current(wtx)
            stored_on = set(stored.toggles_on) if stored is not None else set()
            overlaid = [k for k in BREAK_GLASS_OVERLAY_KEYS if k in stored_on and not pol["toggles"].get(k)]
            if overlaid:
                raise PolicyError(
                    f"break-glass is on, and this save would store its overlay ({', '.join(overlaid)} off) as the "
                    "policy; nothing was saved"
                )
        try:
            policy_repo.append_version(
                wtx,
                document=doc_text,
                document_sha256=doc_sha,
                typed_cols=typed_cols,
                source_settings=source_settings,
                group_rules=group_rules,
                device_roles=device_roles,  # type: ignore[arg-type]
                actor_type=actor_type,  # type: ignore[arg-type]
                actor_id=str(actor_id or ""),
                actor_name=str(actor_name or ""),
                reason=str(reason or "")[:500],
            )
        except ConstraintViolation as exc:
            raise PolicyError(str(exc)) from exc
        return pol

    if tx is not None:
        return _run(tx)
    with store.get("helper").write.helper() as wtx:
        saved = _run(wtx)
    remember_network_policy(saved)
    return saved


def get_toggles(*, tx: Any = None, apply_break_glass: bool = True) -> dict[str, bool]:
    """Return the current boolean feature toggles (uses `ctx.public_policy()` when `tx is None`)."""
    from .store import break_glass
    from .store.errors import StoreUnavailable

    if tx is not None:
        try:
            pol = load_policy(tx=tx, apply_break_glass=apply_break_glass)
            return {key: bool(pol["toggles"].get(key, DEFAULTS["toggles"][key])) for key in TOGGLE_KEYS}
        except StoreUnavailable:
            if apply_break_glass and break_glass.is_active():
                return _outage_toggles()
            raise
    try:
        pub = public_policy(apply_break_glass=apply_break_glass)
    except StoreUnavailable:
        if apply_break_glass and break_glass.is_active():
            return _outage_toggles()
        raise
    out = {key: (key in pub.toggles_on) for key in TOGGLE_KEYS}
    out["admins_local_only"] = bool(pub.admins_local_only)
    return out


def _user_is_admin_class(user: dict, *, tx: Any = None) -> bool:
    from . import rbac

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


LAST_ADMIN_POLICY_REFUSAL = (
    "Cannot save a policy that leaves no active built-in administrator who can sign in "
    "(keep a sign-in method on for an administrator)"
)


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
        and not setup_code_fallback_effective(toggles, users)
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
    from . import rbac

    src = str(source or "local").strip().lower()
    if src == "local":
        return
    if not rbac.is_admin_role(str(role_id or "").strip(), tx=tx):
        return
    policy_doc = pol if pol is not None else load_policy(tx=tx, apply_break_glass=False)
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
    from . import rbac

    if not rbac.is_admin_permissions(new_perms):
        return
    policy_doc = pol if pol is not None else load_policy(tx=tx, apply_break_glass=False)
    if not (policy_doc.get("toggles") or {}).get("admins_local_only"):
        return
    if active_users is None:
        from . import users as users_mod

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

    # §6.3 / D-07: refuse siem.retention_days in 1..364 or > 3650 while Enterprise is on.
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

    from . import rbac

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

    from . import egress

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


# I4 (F-006): once an active administrator account exists, the setup code stops being an administrator
# credential under multi-user login; only `sudo spoolwarden enterprise setup-code-fallback on` at the Hub turns it
# back on (break-glass). This switch file stays a root-owned file outside PG (§13.2).
SETUP_CODE_FALLBACK_AFTER_ADMIN = False


def _setup_code_fallback_path() -> Path:
    """The break-glass switch: written by root only (the command line), read by the kit server and the helper."""
    return config.paths().etc / "enterprise" / "setup_code_fallback"


def setup_code_fallback_break_glass() -> bool | None:
    """True / False as the root command line last set it, None when it never did (the default applies)."""
    try:
        raw = _read_nofollow(_setup_code_fallback_path(), max_bytes=64)
    except OSError:
        return None
    text = raw.decode("ascii", "replace").strip().lower()
    return True if text == "on" else False if text == "off" else None


def set_setup_code_fallback_break_glass(on: bool) -> None:
    """Root command line only: the directory is root's, so the kit server cannot write this file."""
    _write_atomic(_setup_code_fallback_path(), b"on\n" if on else b"off\n", 0o640)


def _active_admin_exists(user_list: list[dict] | None = None, *, admins_local_only: bool = False) -> bool:
    if user_list is None:
        try:
            return bool(public_policy().active_admin_exists)
        except Exception:  # noqa: BLE001 - fail closed: as if an administrator existed
            return True
    return builtin_admin_exists(user_list, admins_local_only=admins_local_only)


def setup_code_fallback_effective(toggles: dict | None = None, user_list: list[dict] | None = None) -> bool:
    """May the setup code stand in for an enterprise login (multi-user login)? The policy toggle can only turn it off;
    while an active built-in administrator exists (via `ctx.public_policy()` pre-sign-in or `user_list`) it is on only when the
    root command line switched it on (I4)."""
    tg = get_toggles() if toggles is None else toggles
    if not bool(tg.get("setup_code_fallback", DEFAULTS["toggles"]["setup_code_fallback"])):
        return False
    if not _active_admin_exists(user_list, admins_local_only=bool(tg.get("admins_local_only", False))):
        return True
    glass = setup_code_fallback_break_glass()
    return SETUP_CODE_FALLBACK_AFTER_ADMIN if glass is None else glass
