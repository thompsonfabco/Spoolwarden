"""Declarative policy schema table (`POLICY_KEYS`), normalization, XML serialization, and PG row extraction."""
from __future__ import annotations

import copy
import ipaddress
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any
from xml.sax.saxutils import escape, quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from ... import config
from ..ldap_auth import ID_ATTRIBUTE_DEFAULT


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
    "require_phishing_resistant_admins",
    "require_phishing_resistant_all_local",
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

# Sign-in toggles that need a phishing-resistant factor: with none registered they would leave every account they
# cover restricted to enrolment (ctx.begin_user adds enrol_phr), so they are refused at save until one exists.
PHISHING_RESISTANT_TOGGLES = ("require_phishing_resistant_admins", "require_phishing_resistant_all_local")

# A per-function step-up key in section `step_up`: a function, alone or with the level it applies to.
_STEP_UP_FN_RE = re.compile(r"([a-z]+\.[a-z_]+(?:\.[a-z_]+)?)(?::R[WO])?")
MAX_STEP_UP_FUNCTIONS = 64

_ID_ATTRIBUTE_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}")
_DEVICE_ROLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


@dataclass(frozen=True)
class PolicyFieldSpec:
    """Declarative specification of a scalar policy field's default, type, and numeric bounds."""

    kind: str  # "bool", "int", "str"
    default: Any
    minimum: int | None = None
    maximum: int | None = None


# Single declarative schema table for scalar/bounded policy keys across sections.
# Keeps defaults and normalization bounds in one place so XML parsing, normalization,
# and PG projection cannot drift out of sync.
POLICY_KEYS: dict[str, dict[str, PolicyFieldSpec]] = {
    "toggles": {
        "multiuser_login": PolicyFieldSpec("bool", False),
        "setup_code_fallback": PolicyFieldSpec("bool", True),
        "rbac": PolicyFieldSpec("bool", False),
        "local_accounts": PolicyFieldSpec("bool", True),
        "ldap_sso": PolicyFieldSpec("bool", False),
        "saml_sso": PolicyFieldSpec("bool", False),
        "activity_audit": PolicyFieldSpec("bool", True),
        "cert_management": PolicyFieldSpec("bool", True),
        "allow_legacy_device_tokens": PolicyFieldSpec("bool", False),
        "mfa_enabled": PolicyFieldSpec("bool", False),
        "mfa_require_admins": PolicyFieldSpec("bool", False),
        "mfa_require_all_local": PolicyFieldSpec("bool", False),
        "siem_forwarding": PolicyFieldSpec("bool", False),
        "oidc_sso": PolicyFieldSpec("bool", False),
        "scim_enabled": PolicyFieldSpec("bool", False),
        "acme_enabled": PolicyFieldSpec("bool", False),
        "mtls_enabled": PolicyFieldSpec("bool", False),
        # On for every new policy: an administrator is a local account (`create-admin` makes the first one), so a
        # compromised service cannot mint a directory or SSO administrator's session; turned off on the Hub page or
        # the command line, with the existing lock-out checks.
        "admins_local_only": PolicyFieldSpec("bool", True),
        "require_phishing_resistant_admins": PolicyFieldSpec("bool", False),
        "require_phishing_resistant_all_local": PolicyFieldSpec("bool", False),
    },
    "sessions": {
        "browser_idle_s": PolicyFieldSpec("int", 28800, minimum=60),
        "browser_abs_s": PolicyFieldSpec("int", 86400, minimum=60),
        "client_sliding_s": PolicyFieldSpec("int", 2592000, minimum=60),
        "client_abs_s": PolicyFieldSpec("int", 7776000, minimum=60),
        "max_sessions_per_user": PolicyFieldSpec("int", 10, minimum=1, maximum=1000),
        "sso_client_sliding_s": PolicyFieldSpec("int", 2592000, minimum=60),
        "sso_client_abs_s": PolicyFieldSpec("int", 7776000, minimum=60),
        "manager_min_aal": PolicyFieldSpec("int", 1, minimum=1, maximum=3),
        "admin_min_aal": PolicyFieldSpec("int", 1, minimum=1, maximum=3),
        # How recent (seconds) the factor behind a sealed session must be for the root helper's security-critical
        # ops (setup_helper._needs_fresh_proof); 0 turns that check off.
        "root_op_max_age_s": PolicyFieldSpec("int", 900, minimum=0, maximum=ROOT_OP_MAX_AGE_LIMIT_S),
        # The auditor tier's floor (security events): 1 changes nothing; a task `siem` context is exempt.
        "auditor_min_aal": PolicyFieldSpec("int", 1, minimum=1, maximum=3),
        # How recent (seconds) a session's sign-in must be for writes that change another account and for
        # manager-level reads (signin.step_up_requirement); 0 is no limit, and everyday functions never prompt.
        "manage_step_up_max_age_s": PolicyFieldSpec("int", 0, minimum=0, maximum=ROOT_OP_MAX_AGE_LIMIT_S),
    },
    "password": {
        "min_length": PolicyFieldSpec("int", 12, minimum=8),
        "lock_max": PolicyFieldSpec("int", 5, minimum=1),
        "lock_window_s": PolicyFieldSpec("int", 600, minimum=10),
        "history_count": PolicyFieldSpec("int", 5, minimum=0),
        "check_common": PolicyFieldSpec("bool", True),
        "max_age_days": PolicyFieldSpec("int", 0, minimum=0, maximum=3650),
        "ip_rate_max": PolicyFieldSpec("int", 20, minimum=1),
        "ip_rate_window_s": PolicyFieldSpec("int", 300, minimum=10),
    },
    "ldap": {
        "url": PolicyFieldSpec("str", ""),
        "starttls": PolicyFieldSpec("bool", False),
        "bind_dn": PolicyFieldSpec("str", ""),
        "base_dn": PolicyFieldSpec("str", ""),
        "user_filter": PolicyFieldSpec("str", "(&(objectClass=person)(uid={username}))"),
        "group_attr": PolicyFieldSpec("str", "memberOf"),
        "nested_groups": PolicyFieldSpec("bool", False),
        "sync_interval_s": PolicyFieldSpec("int", DEFAULT_LDAP_SYNC_INTERVAL_S, minimum=0),
        "default_role": PolicyFieldSpec("str", "viewer"),
        "jit_provision": PolicyFieldSpec("bool", True),
        "verify_tls": PolicyFieldSpec("bool", True),
        "id_attribute": PolicyFieldSpec("str", ID_ATTRIBUTE_DEFAULT),
    },
    "saml": {
        "sp_base_url": PolicyFieldSpec("str", ""),
        "idp_entity_id": PolicyFieldSpec("str", ""),
        "idp_sso_url": PolicyFieldSpec("str", ""),
        "idp_slo_url": PolicyFieldSpec("str", ""),
        "idp_cert_pem": PolicyFieldSpec("str", ""),
        "sign_requests": PolicyFieldSpec("bool", False),
        "role_attr": PolicyFieldSpec("str", "groups"),
        "default_role": PolicyFieldSpec("str", "viewer"),
        "jit_provision": PolicyFieldSpec("bool", True),
    },
    "oidc": {
        "enabled": PolicyFieldSpec("bool", False),
        "issuer_url": PolicyFieldSpec("str", ""),
        "client_id": PolicyFieldSpec("str", ""),
        "redirect_uri": PolicyFieldSpec("str", ""),
        "scopes": PolicyFieldSpec("str", "openid profile email groups"),
        "groups_claim": PolicyFieldSpec("str", "groups"),
        "default_role": PolicyFieldSpec("str", "viewer"),
        "jit_provision": PolicyFieldSpec("bool", True),
        "allow_private_ip": PolicyFieldSpec("bool", False),
    },
    "siem": {
        "syslog_host": PolicyFieldSpec("str", ""),
        "syslog_port": PolicyFieldSpec("int", 6514, minimum=1),
        "syslog_tls": PolicyFieldSpec("bool", True),
        "webhook_url": PolicyFieldSpec("str", ""),
        "format": PolicyFieldSpec("str", "json"),
        "retention_days": PolicyFieldSpec("int", SIEM_RETENTION_DEFAULT_DAYS, minimum=0),
        "allow_private_ip": PolicyFieldSpec("bool", False),
    },
    "acme": {
        "directory_url": PolicyFieldSpec("str", "https://acme-v02.api.letsencrypt.org/directory"),
        "email": PolicyFieldSpec("str", ""),
        "renew_days_before": PolicyFieldSpec("int", 30, minimum=1),
        "allow_private_ip": PolicyFieldSpec("bool", False),
    },
    "step_up": {
        "directory_exempt": PolicyFieldSpec("bool", False),
        "service_accounts_exempt": PolicyFieldSpec("bool", True),
        "admin_max_age_s": PolicyFieldSpec("int", 0, minimum=0, maximum=ROOT_OP_MAX_AGE_LIMIT_S),
    },
    "service_accounts": {
        "delegated_max_days": PolicyFieldSpec("int", 90, minimum=1),
    },
    "devices": {
        "legacy_role": PolicyFieldSpec("str", "device"),
        "web_role": PolicyFieldSpec("str", "device-web"),
        "intake_role": PolicyFieldSpec("str", "device-intake"),
        "station_role": PolicyFieldSpec("str", "device-station"),
        "cli_role": PolicyFieldSpec("str", "device-cli"),
        "ha_role": PolicyFieldSpec("str", "device-ha"),
        "reader_role": PolicyFieldSpec("str", "device-reader"),
    },
    "webauthn": {
        "rp_id": PolicyFieldSpec("str", ""),
        "rp_name": PolicyFieldSpec("str", "Spoolwarden"),
        "user_verification": PolicyFieldSpec("str", "preferred"),
        "attachment": PolicyFieldSpec("str", "any"),
        "allow_synced": PolicyFieldSpec("bool", True),
        "allow_passwordless": PolicyFieldSpec("bool", True),
        "attestation": PolicyFieldSpec("str", "none"),
    },
}

DEFAULTS: dict = {
    "toggles": {k: spec.default for k, spec in POLICY_KEYS["toggles"].items()},
    "sessions": {k: spec.default for k, spec in POLICY_KEYS["sessions"].items()},
    "password": {k: spec.default for k, spec in POLICY_KEYS["password"].items()},
    "ldap": {
        **{k: spec.default for k, spec in POLICY_KEYS["ldap"].items()},
        "group_map": {},
        "group_rules": [],
    },
    "saml": {
        **{k: spec.default for k, spec in POLICY_KEYS["saml"].items()},
        "idp_certs_pem": [],
        "group_map": {},
        "group_rules": [],
    },
    "oidc": {
        **{k: spec.default for k, spec in POLICY_KEYS["oidc"].items()},
        "group_map": {},
        "group_rules": [],
    },
    "siem": {k: spec.default for k, spec in POLICY_KEYS["siem"].items()},
    "acme": {
        **{k: spec.default for k, spec in POLICY_KEYS["acme"].items()},
        "domains": [],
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
    "step_up": {k: spec.default for k, spec in POLICY_KEYS["step_up"].items()},
    # a service-account key created or renewed by a caller other than the built-in administrator lives at most this
    # many days; 3650 (the global maximum) turns the cap off
    "service_accounts": {k: spec.default for k, spec in POLICY_KEYS["service_accounts"].items()},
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
    "devices": {k: spec.default for k, spec in POLICY_KEYS["devices"].items()},
    "webauthn": {
        **{k: spec.default for k, spec in POLICY_KEYS["webauthn"].items()},
        "allowed_origins": [],
        "device_bound_roles": [],
    },
}

DEVICE_ROLE_KEYS = tuple(DEFAULTS["devices"])
# D-03 / §16.2 #16: no device kind (all 7 keys, including legacy_role, ha_role, and reader_role) may hold an
# administrator-class role; enforced in Python here, in rbac.create_role/update_role, and by PostgreSQL triggers.
NO_ADMIN_DEVICE_ROLE_KEYS = DEVICE_ROLE_KEYS

LAST_ADMIN_POLICY_REFUSAL = (
    "Cannot save a policy that leaves no active built-in administrator who can sign in "
    "(keep a sign-in method on for an administrator)"
)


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


def _normalize_scalar_section(raw_sec: object, out_sec: dict[str, Any], specs: dict[str, PolicyFieldSpec]) -> None:
    if not isinstance(raw_sec, dict):
        return
    for key, spec in specs.items():
        if key not in raw_sec:
            continue
        val = raw_sec[key]
        if spec.kind == "bool":
            out_sec[key] = _parse_bool(val, out_sec[key])
        elif spec.kind == "int":
            out_sec[key] = _parse_int(
                val,
                spec.default,
                minimum=spec.minimum if spec.minimum is not None else 1,
                maximum=spec.maximum,
            )
        elif spec.kind == "str" and val is not None:
            out_sec[key] = str(val)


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


def _parse_id_attribute(raw: object) -> str:
    """`ldap.id_attribute`: `auto`, `dn` (the off switch: accounts keyed on the DN) or one attribute name; anything
    else is the default, never a filter fragment."""
    text = str(raw or "").strip()
    if text.lower() in ("auto", "dn"):
        return text.lower()
    return text if _ID_ATTRIBUTE_RE.fullmatch(text) else ID_ATTRIBUTE_DEFAULT


def _normalize_step_up_functions(raw_step: dict) -> dict[str, dict[str, int]]:
    """The per-function step-up entries of a `step_up` section: "<function>[:RW|:RO]" -> {"aal" 1-3, "max_age_s"
    0-ROOT_OP_MAX_AGE_LIMIT_S, "min_level" 0-2}. A value of None removes the entry. A key that names no function, or a
    value that is not an object, is refused (never dropped: a step-up asked for must not silently not apply)."""
    from .. import rbac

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


def _normalize_group_map_and_rules(raw_sec: dict, out_sec: dict[str, Any]) -> None:
    if isinstance(raw_sec.get("group_map"), dict):
        out_sec["group_map"] = {
            str(k): str(v) for k, v in raw_sec["group_map"].items() if str(k).strip() and str(v).strip()
        }
    if "group_rules" in raw_sec:
        out_sec["group_rules"] = _normalize_group_rules(raw_sec["group_rules"])


def _normalize_policy(data: dict | None) -> dict:
    out = copy.deepcopy(DEFAULTS)
    if not isinstance(data, dict):
        return out

    for sec in ("toggles", "sessions", "password", "siem"):
        _normalize_scalar_section(data.get(sec), out[sec], POLICY_KEYS[sec])

    raw_ldap = data.get("ldap")
    if isinstance(raw_ldap, dict):
        _normalize_scalar_section(raw_ldap, out["ldap"], POLICY_KEYS["ldap"])
        if "id_attribute" in raw_ldap:
            out["ldap"]["id_attribute"] = _parse_id_attribute(raw_ldap["id_attribute"])
        _normalize_group_map_and_rules(raw_ldap, out["ldap"])

    raw_saml = data.get("saml")
    if isinstance(raw_saml, dict):
        _normalize_scalar_section(raw_saml, out["saml"], POLICY_KEYS["saml"])
        _normalize_group_map_and_rules(raw_saml, out["saml"])
        if "idp_certs_pem" in raw_saml:
            out["saml"]["idp_certs_pem"] = _normalize_str_list(raw_saml["idp_certs_pem"])
        if not out["saml"]["idp_certs_pem"] and out["saml"]["idp_cert_pem"].strip():
            out["saml"]["idp_certs_pem"] = [out["saml"]["idp_cert_pem"].strip()]
        elif out["saml"]["idp_certs_pem"] and not out["saml"]["idp_cert_pem"].strip():
            out["saml"]["idp_cert_pem"] = out["saml"]["idp_certs_pem"][0]

    raw_oidc = data.get("oidc")
    if isinstance(raw_oidc, dict):
        _normalize_scalar_section(raw_oidc, out["oidc"], POLICY_KEYS["oidc"])
        _normalize_group_map_and_rules(raw_oidc, out["oidc"])

    raw_acme = data.get("acme")
    if isinstance(raw_acme, dict):
        _normalize_scalar_section(raw_acme, out["acme"], POLICY_KEYS["acme"])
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
            from ..egress import parse_proxy

            try:
                proxy = parse_proxy(raw_net["egress_proxy"])
            except ValueError as exc:
                raise PolicyError(f"Invalid network.egress_proxy: {exc}") from exc
            out["network"]["egress_proxy"] = "" if proxy is None else str(raw_net["egress_proxy"]).strip()

    raw_step = data.get("step_up")
    if isinstance(raw_step, dict):
        _normalize_scalar_section(raw_step, out["step_up"], POLICY_KEYS["step_up"])
        out["step_up"].update(_normalize_step_up_functions(raw_step))

    raw_sa = data.get("service_accounts")
    if isinstance(raw_sa, dict) and "delegated_max_days" in raw_sa:
        from ..service_accounts import MAX_LIFETIME_DAYS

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

    raw_wa = data.get("webauthn")
    if isinstance(raw_wa, dict):
        _normalize_scalar_section(raw_wa, out["webauthn"], POLICY_KEYS["webauthn"])
        for list_key in ("allowed_origins", "device_bound_roles"):
            if list_key in raw_wa:
                out["webauthn"][list_key] = _normalize_str_list(raw_wa[list_key])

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


def _holds_a_setting(value: Any) -> bool:
    """Did the parser read anything into `value` (a container counts only when something in it is a value)?"""
    if isinstance(value, dict):
        return any(_holds_a_setting(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_holds_a_setting(item) for item in value)
    return True


def _parse_xml(raw: bytes | str) -> dict:
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    if not raw_bytes.strip():       # every save writes a whole document, also one with nothing but defaults
        raise PolicyError("The enterprise policy document is blank")
    try:
        root = DET.fromstring(raw_bytes)
    except (DefusedXmlException, ET.ParseError, LookupError, ValueError) as exc:     # the last two: the encoding it names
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
        "webauthn": {},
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

    wa_el = root.find("webauthn")
    if wa_el is not None:
        for key in POLICY_KEYS["webauthn"]:
            if key in wa_el.attrib:
                data["webauthn"][key] = wa_el.attrib[key]
        for list_key in ("allowed_origins", "device_bound_roles"):
            sub_el = wa_el.find(list_key)
            if sub_el is not None:
                data["webauthn"][list_key] = [
                    e.text.strip() for e in sub_el.findall("entry") if e.text and e.text.strip()
                ]

    # a save writes every section, also with the defaults: a document the parser read nothing from (no elements, only
    # unknown ones, sections holding only things it does not read) is damage and is never read as the defaults
    if not _holds_a_setting(data):
        raise PolicyError("The enterprise policy document holds no settings")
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

    wa = pol.get("webauthn") or DEFAULTS["webauthn"]
    lines.append(
        f'  <webauthn rp_id={quoteattr(_strip_ctrl(wa.get("rp_id", "")))} '
        f'rp_name={quoteattr(_strip_ctrl(wa.get("rp_name", "Spoolwarden")))} '
        f'user_verification={quoteattr(_strip_ctrl(wa.get("user_verification", "preferred")))} '
        f'attachment={quoteattr(_strip_ctrl(wa.get("attachment", "any")))} '
        f'allow_synced={quoteattr("true" if wa.get("allow_synced", True) else "false")} '
        f'allow_passwordless={quoteattr("true" if wa.get("allow_passwordless", True) else "false")} '
        f'attestation={quoteattr(_strip_ctrl(wa.get("attestation", "none")))}>'
    )
    for list_key in ("allowed_origins", "device_bound_roles"):
        lines.append(f"    <{list_key}>")
        for val in wa.get(list_key, []):
            lines.append(f"      <entry>{escape(_strip_ctrl(val))}</entry>")
        lines.append(f"    </{list_key}>")
    lines.append("  </webauthn>")

    lines.append("</enterprise-policy>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _extract_pg_rows(pol: dict) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Build typed_cols, source_settings, group_rules, and device_roles for `repos.policy.append_version`."""
    from ..ldap_auth import server_identity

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
