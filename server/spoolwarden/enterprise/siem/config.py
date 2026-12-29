"""SIEM configuration, cursor constants, policy section merging, and target validation."""
from __future__ import annotations

import os
import urllib.parse

from .. import policy

CURSOR_NOTE = "siem-cursor.xml"
_POLL_S = 30.0                  # the Hub looks at the store this often for events other processes wrote
_BATCH = 200
_RETRY_BASE_S = 1.0             # the pause after a failed delivery doubles up to _RETRY_MAX_S
_RETRY_MAX_S = 300.0
_ALERT_AFTER = 5                # consecutive failed attempts before the Checks row needs a look
_BACKLOG_MAX = 10000            # more events behind than this: the oldest non-security ones are a gap, not sent
_QUARANTINE_AFTER = 5           # failed tries of one event, while the next one is taken, before it is set aside
HEARTBEAT_S = 3600.0            # a `siem.anchor` goes to the SIEM this often, even when nothing changed (F-079)
FLUSH_TIMEOUT_S = 5.0
_TIMEOUT_S = 5.0
_WEBHOOK_RETRIES = 2

POLICY_SECTIONS = (
    "toggles", "sessions", "password", "ldap", "saml", "oidc", "siem", "acme",
    "network", "devices", "step_up", "sso", "service_accounts", "webauthn",
)

# policy fields whose values never go into an event (exact names); a changed one is named, its values not
SECRET_FIELDS = frozenset({
    "ldap.bind_pw", "ldap.bind_password", "oidc.client_secret", "siem.webhook_secret", "scim.token",
})
# certificate fields: their change shows as certificate fingerprints
CERT_FIELDS = frozenset({"saml.idp_cert_pem", "saml.idp_certs_pem"})
URL_FIELDS = frozenset({"siem.webhook_url"})  # shown without user info, query and fragment

# What decides where and how events are delivered (`section.field`): a change to any of these while forwarding is on
# is announced to the current target before it takes effect (F-065: the egress proxy carries every SIEM connection).
# Every policy field is classified here (test_enterprise_c2_d_audit walks policy.DEFAULTS and fails on one that is
# not): a delivery field, an audit switch (announced when it is turned off), or no part of delivery. A whole section
# of NON_DELIVERY_SECTIONS never touches delivery; in the other sections each field is named.
DELIVERY_POLICY_FIELDS = (
    "siem.syslog_host", "siem.syslog_port", "siem.syslog_tls", "siem.webhook_url", "siem.format",
    "siem.allow_private_ip", "siem.retention_days", "network.egress_proxy",
)
AUDIT_SWITCH_FIELDS = ("toggles.siem_forwarding", "toggles.activity_audit")
NON_DELIVERY_SECTIONS = (
    "sessions", "password", "ldap", "saml", "oidc", "acme", "devices", "step_up", "sso", "service_accounts",
    "webauthn",
)
NON_DELIVERY_POLICY_FIELDS = (
    "toggles.multiuser_login", "toggles.setup_code_fallback", "toggles.rbac", "toggles.local_accounts",
    "toggles.ldap_sso", "toggles.saml_sso", "toggles.cert_management", "toggles.allow_legacy_device_tokens",
    "toggles.mfa_enabled", "toggles.mfa_require_admins", "toggles.mfa_require_all_local", "toggles.oidc_sso",
    "toggles.scim_enabled", "toggles.acme_enabled", "toggles.mtls_enabled", "toggles.admins_local_only",
    "toggles.require_phishing_resistant_admins", "toggles.require_phishing_resistant_all_local",
    "network.trusted_proxies", "network.admin_allowlist",
)
DELIVERY_SECRETS = ("siem_webhook_secret", "ca_bundle")


class SiemError(RuntimeError):
    """Raised when synchronous SIEM delivery or configuration fails."""


class CursorUnreadable(SiemError):
    """The cursor kept in the database could not be read: not the same as "no cursor", so nothing may act on it."""


class SectionError(ValueError):
    """A section of a policy change is not an object (`section` names it: "policy" for the whole)."""

    def __init__(self, section: str):
        super().__init__(f"{section} must be an object")
        self.section = section


def _is_root() -> bool:
    return getattr(os, "geteuid", lambda: -1)() == 0


def _int(v, default: int | None = 0) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _strip_crlf(value: str) -> str:
    return str(value).replace("\r", "").replace("\n", "")


def _active_targets(cfg: dict | None = None) -> tuple[str, ...]:
    if cfg is None:
        try:
            cfg = dict((policy.load_policy().get("siem") or {}))
        except Exception:  # noqa: BLE001
            cfg = {}
    targets = []
    if cfg.get("syslog_host"):
        targets.append("syslog")
    if cfg.get("webhook_url"):
        targets.append("webhook")
    return tuple(targets) if targets else ("syslog",)


def _forwarding_cfg() -> dict | None:
    """The SIEM settings when forwarding is on and a target is set, else None."""
    pol = policy.load_policy()
    if not (pol.get("toggles") or {}).get("siem_forwarding", False):
        return None
    cfg = dict(pol.get("siem") or {})
    return cfg if (cfg.get("syslog_host") or cfg.get("webhook_url")) else None


def _get_config_secret(name: str) -> str:
    """Read an encrypted Enterprise config secret (via `store.write.task('directory')` on PG, Plan Review 2 change 3)."""
    from ... import events
    from .. import users

    if events._use_pg():
        from .. import secrets_store
        from .. import store as ent_store
        from ..store.repos import secrets as secrets_repo

        st = ent_store.get("helper" if _is_root() else "service")
        if _is_root():
            with st.read.helper() as tx:
                enc = secrets_repo.get_config_secret(tx, name)
        else:
            with st.write.task("directory") as tx:
                enc = secrets_repo.get_config_secret(tx, name)
        if not enc:
            return ""
        return secrets_store.decrypt_secret(name, enc)
    return users.get_secret(name) or ""


def check_target(siem_cfg: dict) -> None:
    """Refuse (ValueError) a SIEM target that can never be sent to, before it is saved: a webhook address that is not
    https://host[:port], a port out of range, a host with spaces."""
    from .formatters import _safe_url

    url = str((siem_cfg or {}).get("webhook_url") or "").strip()
    if url:
        try:
            u = urllib.parse.urlsplit(url)
            port = u.port
        except ValueError:
            raise ValueError(f"the SIEM webhook address is not valid: {_safe_url(url)}") from None
        if u.scheme.lower() != "https" or not u.hostname:
            raise ValueError(f"the SIEM webhook address must be https://host[:port]/...: {_safe_url(url)}")
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("the SIEM webhook port must be 1 to 65535")
    host = str((siem_cfg or {}).get("syslog_host") or "").strip()
    if host and (any(c.isspace() for c in host) or "/" in host):
        raise ValueError("the SIEM syslog host must be a host name or an address")
    try:
        sport = int((siem_cfg or {}).get("syslog_port") or 6514)
    except (TypeError, ValueError):
        raise ValueError("the SIEM syslog port must be a number") from None
    if not 1 <= sport <= 65535:
        raise ValueError("the SIEM syslog port must be 1 to 65535")


def policy_updates(req: dict) -> dict[str, dict]:
    """The sections a policy-change request sets (the helper's `enterprise_policy_set` and the page that sends it use
    this one merge): `policy.<section>` first, the request's own `<section>` over it."""
    updates: dict[str, dict] = {}
    pol_arg = req.get("policy")
    if pol_arg is not None:
        if not isinstance(pol_arg, dict):
            raise SectionError("policy")
        for key in POLICY_SECTIONS:
            if key in pol_arg and pol_arg[key] is not None:
                if not isinstance(pol_arg[key], dict):
                    raise SectionError(key)
                updates[key] = dict(pol_arg[key])
    for key in POLICY_SECTIONS:
        if key in req and req[key] is not None:
            if not isinstance(req[key], dict):
                raise SectionError(key)
            updates[key] = {**updates.get(key, {}), **req[key]}
    return updates


def merged_policy(cur: dict, updates: dict[str, dict]) -> dict:
    """`cur` with `updates` laid over it, section by section (not yet normalized)."""
    new_pol = {key: dict(cur.get(key, {})) for key in POLICY_SECTIONS}
    for key, val in updates.items():
        new_pol[key].update(val)
    return new_pol


def effective_policy(cur: dict, req: dict) -> dict:
    """The policy a change request leads to, normalized as `save_policy` stores it (so "off", "0" and False are one)."""
    return policy._normalize_policy(merged_policy(cur, policy_updates(req)))


def audit_state(cfg: dict | None = None) -> dict:
    """What decides whether events reach the SIEM: the module, the two switches and the target (for `notice_*`). With
    the module off the store is not opened (nothing in the base install reaches it): the policy is then `{}`, which
    forwards nothing."""
    from ... import config as fk_config
    from ... import datastore_mode, modules

    try:
        module_on = datastore_mode.enterprise_auth_forced() or "enterprise" in modules.enabled(cfg if cfg is not None else fk_config.load())
    except Exception:  # noqa: BLE001
        module_on = False
    if not module_on:
        return {"module": False, "policy": {}}
    pol = policy.load_policy()
    return {"module": module_on, "policy": pol}


def _forwards(state: dict) -> bool:
    pol = state["policy"]
    t = pol.get("siem") or {}
    return bool(
        state["module"]
        and (pol.get("toggles") or {}).get("siem_forwarding")
        and (t.get("syslog_host") or t.get("webhook_url"))
    )


def delivery_changes(before: dict, after: dict) -> list[str]:
    """The DELIVERY_POLICY_FIELDS whose value differs between two policies (normalized as stored)."""
    out = []
    for name in DELIVERY_POLICY_FIELDS:
        section, field = name.split(".", 1)
        if (before.get(section) or {}).get(field) != (after.get(section) or {}).get(field):
            out.append(name)
    return out
