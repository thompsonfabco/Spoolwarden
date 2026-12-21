"""Overview, feature toggles, policy, and network policy routes for Setup Console Enterprise."""
from __future__ import annotations

import copy
import ipaddress

import anyio
from starlette.requests import Request

from ... import config, datastore_mode, demo, modules, redact
from ...enterprise import policy
from .context import EnterpriseRouteCtx, _rbac_schema
from .routes_audit_siem import _before_audit_change
from .routes_store import _db_panel_summary


# the address fields the overview shows redacted (`<hidden>` in place of a URL it must not show), per policy section
_ADDRESS_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ldap", ("url",)),
    ("saml", ("sp_base_url", "idp_sso_url", "idp_slo_url")),
    ("oidc", ("issuer_url", "redirect_uri")),
    ("siem", ("webhook_url",)),
    ("acme", ("directory_url",)),
)


def _without_redacted_addresses(section: str, values: dict) -> dict:
    """`values` of one policy section without an address field that still holds the overview's placeholder: a form that
    posts back what it read means `unchanged` by it, never the placeholder as the new address. An empty value is kept
    (an explicit clear), and so is any other field."""
    keys = dict(_ADDRESS_FIELDS).get(section, ())
    return {k: v for k, v in values.items()
            if not (k in keys and isinstance(v, str) and redact.HIDDEN in v)}


async def overview(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    if demo.is_on():
        cfg = config.load()
        on = modules.enabled(cfg)
        pol = copy.deepcopy(policy.DEFAULTS)
        toggles = dict(pol["toggles"])
        cert_summary = {"configured": False, "demo": True} if toggles.get("cert_management") else None
        return {
            "enabled": "enterprise" in on,
            "toggles": toggles,
            "policy": pol,
            "counts": {"users": 0, "roles": 0, "sessions": 0},
            "cert_summary": cert_summary,
            "rbac": _rbac_schema(),
            "database": None,
        }
    cfg = config.load()
    on = modules.enabled(cfg)
    version = None
    try:
        # the version first: a save between this read and the policy's makes the form's save refused, never missed
        version = (await anyio.to_thread.run_sync(lambda: policy.public_policy(apply_break_glass=False))).version
        toggles = await anyio.to_thread.run_sync(lambda: policy.get_toggles(apply_break_glass=False))
        pol = copy.deepcopy(await anyio.to_thread.run_sync(lambda: policy.load_policy(apply_break_glass=False)))
        eff_toggles = await anyio.to_thread.run_sync(policy.get_toggles)
    except Exception as exc:
        from ...enterprise.store import break_glass, network_lkg
        from ...setup_page import _is_store_unavailable
        if not (_is_store_unavailable(exc) and break_glass.is_active()):
            raise
        pol = copy.deepcopy(policy.DEFAULTS)
        try:
            lkg = await anyio.to_thread.run_sync(network_lkg.fallback)
        except Exception:
            lkg = {}
        if isinstance(lkg, dict):
            pol["toggles"]["mtls_enabled"] = bool(lkg.get("mtls_enabled", pol["toggles"].get("mtls_enabled", False)))
            net = pol.setdefault("network", {})
            if lkg.get("trusted_proxies") is not None:
                net["trusted_proxies"] = list(lkg["trusted_proxies"])
            if lkg.get("admin_allowlist") is not None:
                net["admin_allowlist"] = list(lkg["admin_allowlist"])
        toggles = dict(pol["toggles"])
        database = await anyio.to_thread.run_sync(_db_panel_summary)
        return {
            "enabled": datastore_mode.enterprise_auth_forced() or "enterprise" in on,
            "toggles": toggles,
            "policy": pol,
            "counts": {"users": 0, "roles": 0, "sessions": 0},
            "cert_summary": None,
            "rbac": _rbac_schema(),
            "database": database,
            "db_unavailable": True,
        }
    known = redact.known_values()
    for sec_name, url_keys in _ADDRESS_FIELDS:
        sec = pol.get(sec_name)
        if isinstance(sec, dict):
            for key in url_keys:
                if sec.get(key):
                    sec[key] = redact.text(str(sec[key]), known)
    if not eff_toggles.get("multiuser_login") and not await ctx.page._is_unlocked(request):
        for sec_name, mask_keys in (
            ("ldap", ("url", "bind_dn", "base_dn", "user_filter", "group_attr", "group_map", "group_rules")),
            ("saml", ("sp_base_url", "idp_entity_id", "idp_sso_url", "idp_slo_url", "idp_cert_pem", "idp_certs_pem", "group_map", "group_rules")),
            ("oidc", ("issuer_url", "client_id", "redirect_uri", "group_map", "group_rules")),
            ("siem", ("syslog_host", "webhook_url")),
            ("network", ("trusted_proxies", "admin_allowlist")),
        ):
            sec = pol.get(sec_name)
            if isinstance(sec, dict):
                for key in mask_keys:
                    val = sec.get(key)
                    if isinstance(val, dict):
                        sec[key] = {}
                    elif isinstance(val, list):
                        sec[key] = []
                    elif isinstance(val, str):
                        sec[key] = ""
    counts = {"users": 0, "roles": 0, "sessions": 0}
    counts_locked = False
    cert_summary = None
    if not demo.is_on():
        try:
            st = await ctx.page._helper({"op": "enterprise_get"})
            counts = {
                "users": len(st.get("users") or []),
                "roles": len(st.get("roles") or []),
                "sessions": len(st.get("sessions") or []),
            }
            if toggles.get("cert_management"):
                cert_summary = st.get("cert_info") or {"configured": False}
        except Refused as e:
            explicit = (request.headers.get("x-setup-code") or "").strip()
            if explicit and e.status in (403, 429) and e.extra.get("field") == "code":
                raise
            if e.extra.get("field") == "code":
                counts_locked = True
            if toggles.get("cert_management"):
                cert_summary = {"configured": False}
    elif toggles.get("cert_management"):
        cert_summary = {"configured": False, "demo": True}
    database = await anyio.to_thread.run_sync(_db_panel_summary)
    out = {
        "enabled": datastore_mode.enterprise_auth_forced() or "enterprise" in on,
        "toggles": toggles,
        "policy": pol,
        "counts": counts,
        "cert_summary": cert_summary,
        "rbac": _rbac_schema(),
        "database": database,
        "policy_version": version,
    }
    if counts_locked:
        out["counts_locked"] = True
    return out


async def set_toggles(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    toggles = body.get("toggles")
    pol_arg = body.get("policy")
    sections_arg = {
        k: body[k]
        for k in ("sessions", "password", "ldap", "saml", "oidc", "siem", "acme", "network", "devices", "step_up",
                  "sso", "service_accounts", "webauthn")
        if k in body and body[k] is not None
    }
    if toggles is None and pol_arg is None and not sections_arg:
        raise Refused(400, "toggles or policy object required")
    if toggles is not None:
        if not isinstance(toggles, dict) or not all(
            isinstance(k, str) and isinstance(v, bool) for k, v in toggles.items()
        ):
            raise Refused(400, "toggles must map names to true or false", field="toggles")
    if pol_arg is not None and not isinstance(pol_arg, dict):
        raise Refused(400, "policy must be an object", field="policy")
    for asked in (toggles, (pol_arg or {}).get("toggles")):
        if isinstance(asked, dict) and not asked.keys() <= policy.POLICY_KEYS["toggles"].keys():
            raise Refused(400, "toggles names a switch this Hub does not have", field="toggles")
    for k, v in sections_arg.items():
        if not isinstance(v, dict):
            raise Refused(400, f"{k} must be an object", field=k)
    sections_arg = {k: _without_redacted_addresses(k, v) for k, v in sections_arg.items()}
    if pol_arg is not None:
        pol_arg = {k: (_without_redacted_addresses(k, v) if isinstance(v, dict) else v) for k, v in pol_arg.items()}
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and caller.get("role") != "administrator":
        eff_toggles = dict(toggles or {})
        if isinstance(pol_arg, dict) and isinstance(pol_arg.get("toggles"), dict):
            eff_toggles.update(pol_arg["toggles"])
        sec_toggles = frozenset({
            "multiuser_login", "setup_code_fallback", "rbac", "local_accounts",
            "ldap_sso", "saml_sso", "oidc_sso", "scim_enabled",
            "mfa_enabled", "mfa_require_admins", "mfa_require_all_local",
            "require_phishing_resistant_admins", "require_phishing_resistant_all_local",
            "siem_forwarding", "activity_audit", "allow_legacy_device_tokens",
            "mtls_enabled", "cert_management", "acme_enabled",
            "admins_local_only",
        })
        if eff_toggles:
            cur_toggles = (await anyio.to_thread.run_sync(lambda: policy.load_policy(apply_break_glass=False))).get("toggles") or {}
            if (
                eff_toggles.get("rbac") is False
                or eff_toggles.get("setup_code_fallback") is True
                or any(
                    k in sec_toggles and v != bool(cur_toggles.get(k))
                    for k, v in eff_toggles.items()
                )
            ):
                raise Refused(403, "only administrators may change security-critical toggles")
        restricted_sections = {
            "password", "sessions", "ldap", "saml", "oidc", "network", "siem", "acme", "devices",
            "step_up", "sso", "service_accounts", "webauthn",
        }
        if any(k in restricted_sections for k in sections_arg) or (
            isinstance(pol_arg, dict) and any(k in restricted_sections and pol_arg[k] is not None for k in pol_arg)
        ):
            raise Refused(403, "only administrators may modify authentication, SIEM, ACME, or network policy sections")
    req: dict = {"op": "enterprise_policy_set", "code": body.get("code", "")}
    if toggles is not None:
        req["toggles"] = toggles
    if pol_arg is not None:
        req["policy"] = pol_arg
    if "retire_passkeys" in body and body["retire_passkeys"] is not None:
        if not isinstance(body["retire_passkeys"], bool):
            raise Refused(400, "retire_passkeys must be true or false", field="retire_passkeys")
        req["retire_passkeys"] = body["retire_passkeys"]
    if body.get("policy_version") is not None:
        pv = body["policy_version"]
        if not isinstance(pv, int) or isinstance(pv, bool) or pv < 0:
            raise Refused(400, "policy_version must be a whole number of 0 or more", field="policy_version")
        req["policy_version"] = pv
    req.update(sections_arg)
    before = await anyio.to_thread.run_sync(lambda: policy.load_policy(apply_break_glass=False))
    await _before_audit_change(before, req)
    r = await ctx.page._helper(req)
    saved_pol = r.get("policy") or {}
    from ...enterprise import siem
    ctx.emit("enterprise.policy_changed", {"type": "hub", "id": "enterprise"},
             {"setting": "policy", "state": "updated", "changes": siem.policy_changes(before, saved_pol) or None})
    ctx.page.audit(request, "enterprise policy updated")
    return {"ok": True, "toggles": saved_pol.get("toggles", toggles or {}), "policy": saved_pol,
            "policy_version": r.get("policy_version")}


async def network_get(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    if demo.is_on():
        pol = copy.deepcopy(policy.DEFAULTS)
        net_cfg = dict(pol.get("network") or {})
        return {
            "network": net_cfg,
            "trusted_proxies": list(net_cfg.get("trusted_proxies") or []),
            "admin_allowlist": list(net_cfg.get("admin_allowlist") or []),
        }
    try:
        pol = await anyio.to_thread.run_sync(policy.load_policy)
    except Exception as exc:
        from ...enterprise.store import break_glass, network_lkg
        from ...setup_page import _is_store_unavailable
        if not (_is_store_unavailable(exc) and break_glass.is_active()):
            raise
        try:
            lkg = await anyio.to_thread.run_sync(network_lkg.fallback)
        except Exception:
            lkg = {}
        proxies = list(lkg.get("trusted_proxies") or []) if isinstance(lkg, dict) else []
        allowlist = list(lkg.get("admin_allowlist") or []) if isinstance(lkg, dict) else []
        net_cfg = dict(copy.deepcopy(policy.DEFAULTS).get("network") or {})
        net_cfg["trusted_proxies"] = proxies
        net_cfg["admin_allowlist"] = allowlist
        return {
            "network": net_cfg,
            "trusted_proxies": proxies,
            "admin_allowlist": allowlist,
            "db_unavailable": True,
            "break_glass": True,
        }
    net_cfg = dict(pol.get("network") or {})
    return {
        "network": net_cfg,
        "trusted_proxies": list(net_cfg.get("trusted_proxies") or []),
        "admin_allowlist": list(net_cfg.get("admin_allowlist") or []),
    }


async def network_save(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and caller.get("role") != "administrator":
        raise Refused(403, "Administrator role required")
    trusted_proxies = body.get("trusted_proxies")
    admin_allowlist = body.get("admin_allowlist")
    for fname, val in (("trusted_proxies", trusted_proxies), ("admin_allowlist", admin_allowlist)):
        if val is not None:
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise Refused(400, f"{fname} must be a list of IP/CIDR strings", field=fname)
            for item in val:
                cidr = item.strip()
                if not cidr:
                    raise Refused(400, f"{fname} contains an empty CIDR entry", field=fname)
                try:
                    net = ipaddress.ip_network(cidr, strict=False)
                except ValueError:
                    raise Refused(400, f"invalid CIDR {item!r} in {fname}", field=fname) from None
                if fname == "trusted_proxies" and net.prefixlen == 0:
                    raise Refused(400, "wildcard CIDR (0.0.0.0/0 or ::/0) is not allowed in trusted_proxies", field=fname)
    net_patch: dict = {}
    if trusted_proxies is not None:
        net_patch["trusted_proxies"] = trusted_proxies
    if admin_allowlist is not None:
        net_patch["admin_allowlist"] = admin_allowlist
    if not net_patch:
        raise Refused(400, "trusted_proxies or admin_allowlist is required")
    await ctx.page._helper({
        "op": "enterprise_policy_set",
        "code": body.get("code", ""),
        "network": net_patch,
    })
    ctx.emit("enterprise.policy_changed", {"type": "hub", "id": "network"}, {"setting": "network", "state": "saved"})
    ctx.page.audit(request, "enterprise network policy saved")
    return {"ok": True}


ROUTE_SPECS = (
    ("/enterprise/overview", overview, "GET", False),
    ("/enterprise/toggles", set_toggles, "POST", True),
    ("/enterprise/network", network_get, "GET", False),
    ("/enterprise/network", network_save, "POST", True),
)
