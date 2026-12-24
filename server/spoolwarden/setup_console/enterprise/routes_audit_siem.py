"""Activity audit log and SIEM configuration/test routes for Setup Console Enterprise."""
from __future__ import annotations

import copy
import json

import anyio
from starlette.requests import Request

from ... import alerts_api, demo, events, redact
from ...enterprise import policy, rbac, users
from .context import (
    EnterpriseRouteCtx,
    _bool_field,
    _int_field,
    _str_field,
)

_AUDIT_TOGGLES = ("siem_forwarding", "activity_audit")


async def _before_audit_change(before: dict, req: dict) -> None:
    """Before a change that switches SIEM forwarding or activity audit off, or moves forwarding to another target, the
    change is recorded and sent now to the target set now (the change itself stops or moves forwarding, so this is
    the only moment that target can hear of it). Switching forwarding on for the first time starts its cursor. What
    the change does is read from the policy the helper will save (the same merge, normalized), so no spelling or
    order of the request gets past it."""
    from ... import event_sink
    from ...enterprise import siem
    try:
        after = siem.effective_policy(before, req)
        siem.check_target(after.get("siem") or {})
    except (siem.SectionError, ValueError, TypeError):
        return                                  # the helper refuses it (and records the attempt): nothing changes
    cur, new = before.get("toggles") or {}, after.get("toggles") or {}
    if new.get("siem_forwarding") and not cur.get("siem_forwarding"):
        await anyio.to_thread.run_sync(siem.mark_start)
    off = [k for k in _AUDIT_TOGGLES if cur.get(k) and not new.get(k)]
    moved = bool(cur.get("siem_forwarding")) and bool(siem.delivery_changes(before, after))   # target, proxy, ...
    if not off and not moved:
        return
    changes = siem.policy_changes(before, after)
    if not cur.get("siem_forwarding"):          # nothing forwards now: the notice is only recorded
        event_sink.emit("enterprise.policy_changed", {"type": "hub", "id": "enterprise"},
                        {"setting": ",".join(off), "state": "disabling", "changes": changes})
        return
    await anyio.to_thread.run_sync(lambda: siem.notice(",".join(off) or "siem_target",
                                                       "disabling" if off else "retargeting", changes,
                                                       subject_id="siem" if not off else "enterprise"))


async def activity(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ... import audit_read
    from ...setup_page import Refused
    caller = getattr(request.state, "enterprise_user", None)
    decision = (await anyio.to_thread.run_sync(
                    lambda: audit_read.decide(caller, caller=audit_read.hub_caller(request)))
                if caller is not None
                else audit_read.decide(None, unlocked=await ctx.page._is_unlocked(request),
                                       caller=audit_read.hub_caller(request)))
    if not decision.allowed:                # F-076: the audit right, whatever the toggles
        raise Refused(403, "insufficient permission")
    q = request.query_params
    since = _int_field(q.get("since"), "since", minimum=0)
    newest = _int_field(q.get("newest"), "newest", minimum=1)
    if newest is not None and since is not None:
        raise Refused(400, "give since or newest, not both", field="newest")
    limit = newest or _int_field(q.get("limit"), "limit", minimum=1) or events.LIMIT_DEFAULT
    user = (q.get("user") or "").strip() or None
    actor = f"user:{user}" if user and ":" not in user else user
    category = (q.get("category") or "").strip() or None
    kinds = category[:-1] if category and category.endswith(".*") else category
    window = {"since": since, "limit": limit} if since is not None else {"newest": limit}
    return await anyio.to_thread.run_sync(
        lambda: alerts_api.events_answer(**window, kinds=kinds, activity=True, actor=actor, audit=decision)
    )


async def siem_get(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    if demo.is_on():
        pol = copy.deepcopy(policy.DEFAULTS)
        toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
        siem_cfg = dict(pol.get("siem") or {})
        return {
            "enabled": bool(toggles.get("siem_forwarding", False)),
            "siem": siem_cfg,
            "webhook_secret_set": False,
            "status": {
                "forwarding": False,
                "waiting": 0,
                "not_delivered": 0,
                "failures": 0,
                "failing": False,
                "last_error": "",
                "cursor_error": "",
                "warnings": [],
            },
        }
    try:
        # Read before the policy: a save in between then makes this card's save the old one, never the newer one.
        version = (await anyio.to_thread.run_sync(lambda: policy.public_policy(apply_break_glass=False))).version
        pol = await anyio.to_thread.run_sync(policy.load_policy)
        toggles = pol.get("toggles") if isinstance(pol.get("toggles"), dict) else {}
        siem_cfg = dict(pol.get("siem") or {})
        known = redact.known_values()
        if siem_cfg.get("webhook_url"):
            siem_cfg["webhook_url"] = redact.text(str(siem_cfg["webhook_url"]), known)
        webhook_secret_set = await anyio.to_thread.run_sync(lambda: bool(users.get_secret("siem_webhook_secret")))
        from ...enterprise import siem
        return {
            "enabled": bool(toggles.get("siem_forwarding", False)),
            "siem": siem_cfg,
            "webhook_secret_set": webhook_secret_set,
            "status": await anyio.to_thread.run_sync(siem.status),
            "policy_version": version,
        }
    except Exception as exc:
        from ...enterprise.store import break_glass
        from ...setup_page import _is_store_unavailable
        if not (_is_store_unavailable(exc) and break_glass.is_active()):
            raise
        pol = copy.deepcopy(policy.DEFAULTS)
        siem_cfg = dict(pol.get("siem") or {})
        return {
            "enabled": False,
            "siem": siem_cfg,
            "webhook_secret_set": False,
            "status": {
                "forwarding": False,
                "waiting": 0,
                "not_delivered": 0,
                "failures": 0,
                "failing": False,
                "last_error": "",
                "cursor_error": "",
                "warnings": [],
            },
            "db_unavailable": True,
            "break_glass": True,
        }


async def siem_save(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and caller.get("role") != "administrator":
        raise Refused(403, "Administrator role required")
    enabled = _bool_field(body, "enabled")
    syslog_host = _str_field(body, "syslog_host", max_len=256)
    syslog_port = _int_field(body.get("syslog_port"), "syslog_port", minimum=1)
    syslog_tls = _bool_field(body, "syslog_tls")
    webhook_url = _str_field(body, "webhook_url", max_len=512)
    webhook_secret = _str_field(body, "webhook_secret", max_len=512)
    fmt = _str_field(body, "format", max_len=32)
    retention_days = _int_field(body.get("retention_days"), "retention_days", minimum=0)
    siem_patch: dict = {}
    for k, v in (
        ("syslog_host", syslog_host),
        ("syslog_port", syslog_port),
        ("syslog_tls", syslog_tls),
        ("webhook_url", webhook_url),
        ("format", fmt),
        ("retention_days", retention_days),
    ):
        if v is not None:
            siem_patch[k] = v
    req: dict = {"op": "enterprise_policy_set", "code": body.get("code", "")}
    if siem_patch:
        req["siem"] = siem_patch
    if enabled is not None:
        req["toggles"] = {"siem_forwarding": enabled}
    if body.get("policy_version") is not None:
        pv = body["policy_version"]
        if not isinstance(pv, int) or isinstance(pv, bool) or pv < 0:
            raise Refused(400, "policy_version must be a whole number of 0 or more", field="policy_version")
        req["policy_version"] = pv
    from ...enterprise import siem
    before = await anyio.to_thread.run_sync(lambda: policy.load_policy(apply_break_glass=False))
    saved_pol = before
    if siem_patch or enabled is not None:
        await _before_audit_change(before, req)
        saved_pol = (await ctx.page._helper(req)).get("policy") or before
    if webhook_secret is not None:
        await anyio.to_thread.run_sync(siem.notice_secret_change, "siem_webhook_secret")
        s_req: dict = {"op": "enterprise_secret_set", "code": body.get("code", ""), "name": "siem_webhook_secret"}
        if webhook_secret == "":
            s_req["delete"] = True
        else:
            s_req["value"] = webhook_secret
        await ctx.page._helper(s_req)
    ctx.emit("enterprise.policy_changed", {"type": "hub", "id": "siem"},
             {"setting": "siem", "state": "saved", "changes": siem.policy_changes(before, saved_pol) or None})
    ctx.page.audit(request, "enterprise SIEM configuration saved")
    return {"ok": True}


async def siem_test(ctx: EnterpriseRouteCtx, request: Request, body: dict):
    from ...setup_page import Refused
    demo.stop()
    caller = getattr(request.state, "enterprise_user", None)
    if caller is not None and not await anyio.to_thread.run_sync(rbac.is_admin_role, caller.get("role", "")):
        raise Refused(403, "Administrator role required")
    from ...enterprise import siem
    pol = await anyio.to_thread.run_sync(policy.load_policy)
    saved_webhook = str((pol.get("siem") or {}).get("webhook_url") or "").strip()
    cfg = dict(pol.get("siem") or {})
    req_webhook = _str_field(body, "webhook_url", max_len=512)
    for k in ("syslog_host", "webhook_url", "format"):
        v = _str_field(body, k, max_len=512)
        if v is not None:
            cfg[k] = v
    if "syslog_port" in body and body["syslog_port"] is not None:
        cfg["syslog_port"] = _int_field(body.get("syslog_port"), "syslog_port", minimum=1)
    if "syslog_tls" in body and body["syslog_tls"] is not None:
        cfg["syslog_tls"] = _bool_field(body, "syslog_tls")
    caller = getattr(request.state, "enterprise_user", None)
    saved_siem = pol.get("siem") or {}
    if caller is not None and caller.get("role") != "administrator":
        if (
            ("syslog_host" in body and body["syslog_host"] is not None and cfg.get("syslog_host") != saved_siem.get("syslog_host"))
            or ("syslog_port" in body and body["syslog_port"] is not None and cfg.get("syslog_port") != saved_siem.get("syslog_port"))
            or ("syslog_tls" in body and body["syslog_tls"] is not None and cfg.get("syslog_tls") != saved_siem.get("syslog_tls"))
        ):
            raise Refused(403, "administrator role required to override syslog settings")
    unsigned_webhook = (
        caller is not None
        and caller.get("role") != "administrator"
        and req_webhook is not None
        and req_webhook.strip() != saved_webhook
        and bool(req_webhook.strip())
    )
    try:
        if unsigned_webhook:
            def _run_unsigned():
                import urllib.request
                from datetime import datetime, timezone
                targets: list[str] = []
                if str(cfg.get("syslog_host") or "").strip():
                    res = siem.test_siem({**cfg, "webhook_url": ""})
                    targets.extend(res.get("targets") or [])
                url = req_webhook.strip()
                pinned_ip = siem._validate_webhook_url(url)
                test_event = {
                    "kind": "siem.test",
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "actor": {"type": "system", "name": "spoolwarden"},
                    "subject": {"type": "siem", "id": "test"},
                    "data": {"message": "Spoolwarden SIEM connectivity test"},
                }
                payload = json.dumps(test_event, separators=(",", ":"), default=str).encode("utf-8")
                ssl_ctx = siem._ssl_context()
                opener = siem._build_https_opener(ssl_ctx, pinned_ip=pinned_ip) if urllib.request.urlopen is siem._ORIG_URLOPEN else None
                req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
                resp_ctx = opener.open(req, timeout=siem._TIMEOUT_S) if opener is not None else urllib.request.urlopen(req, timeout=siem._TIMEOUT_S, context=ssl_ctx)
                with resp_ctx as resp:
                    resp.read(64 * 1024)
                targets.append("webhook")
                return {"ok": True, "targets": targets}
            details = await anyio.to_thread.run_sync(_run_unsigned)
        else:
            details = await anyio.to_thread.run_sync(lambda: siem.test_siem(cfg))
    except Exception as e:  # noqa: BLE001
        raise Refused(400, str(e)) from e
    return {"ok": True, "details": details}


ROUTE_SPECS = (
    ("/enterprise/siem", siem_get, "GET", False),
    ("/enterprise/siem", siem_save, "POST", True),
    ("/enterprise/siem/test", siem_test, "POST", True),
    ("/enterprise/activity", activity, "GET", False),
)
