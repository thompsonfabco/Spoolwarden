"""Database/state transaction helpers, PG role/user/policy queries, and helper event emission."""

from __future__ import annotations

import contextvars
import hashlib
import ipaddress
import logging
from contextlib import contextmanager
from datetime import datetime, timezone

from spoolwarden import config, modules

log = logging.getLogger(__name__)

_ACTIVE_TX: contextvars.ContextVar = contextvars.ContextVar("helper_active_tx", default=None)
_ENT_ON_REQ: contextvars.ContextVar = contextvars.ContextVar("helper_ent_on", default=None)
# the decision `_access` took for a session acting on other accounts, re-checked in the op's write transaction
# (`_recheck_in_tx`): (op, request, caller user id, caller role, the caller as the floors measure it)
_AUTHZ_RECHECK: contextvars.ContextVar = contextvars.ContextVar("helper_authz_recheck", default=None)

# Concurrency model: filament-kit-setup@.service is socket-activated with one single-threaded request per
# process, so module globals are never shared across concurrent requests; _handle() clears _CALLER and
# _REPLY_EVENTS for sequential in-process tests, while ContextVars manage scoped set/reset lifecycles.
# The caller as _access resolved it from root-held state (ctx.begin_user + auth.session_seal), for the handlers:
# caller-bound fields (an owner, the session a password change keeps) come from here, never from the request (F-090).
_CALLER: dict = {}

REPLY_EVENT_KINDS = frozenset({"auth.setup_code_used", "cert.changed", "check.failed"})
_REPLY_EVENTS: list[dict] = []

# its own level, so no log_level setting filters these lines out of the journal (the Hub's handler has none)
_SECURITY_LOG = logging.getLogger("spoolwarden.helper.security")
_SECURITY_LOG.setLevel(logging.INFO)


def _enterprise_enabled() -> bool:
    """Whether the Enterprise module is on. A settings file that cannot be read counts as on (fail closed): the
    base install's rules would take the setup code alone where multi-user login refuses it. The database mode wins
    over the settings: in ENTERPRISE_PG, MIGRATING, RECOVERY_REQUIRED, and LEGACY_SPLIT with the settings
    lost, this is on whatever the settings say."""
    try:
        from spoolwarden import datastore_mode
        if datastore_mode.enterprise_auth_forced():
            return True
        return "enterprise" in modules.enabled(config.load())
    except Exception:  # noqa: BLE001
        log.warning("setup helper: the settings could not be read; treating Enterprise as on")
        return True


def _is_enterprise_request() -> bool:
    val = _ENT_ON_REQ.get()
    return _enterprise_enabled() if val is None else bool(val)


def _break_glass_active() -> bool:
    try:
        from spoolwarden.enterprise.store import break_glass
        return bool(break_glass.is_active())
    except Exception:  # noqa: BLE001
        return False


def _store():
    from spoolwarden.enterprise import store
    return store.get("helper")


def _repos():
    from spoolwarden.enterprise.store import repos
    return repos


def _sha256_bytes(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _inet_or_none(value) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.lower() == "loopback":
        return "127.0.0.1"
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


@contextmanager
def _helper_write_tx():
    """Open a helper write transaction and expose it as `_ACTIVE_TX` for event hooks."""
    from .access import _recheck_in_tx

    with _store().write.helper() as tx:
        tok = _ACTIVE_TX.set(tx)
        try:
            pending = _AUTHZ_RECHECK.get()
            if pending is not None:
                _AUTHZ_RECHECK.set(None)        # once, in the request's first write transaction: the op's own
                _recheck_in_tx(tx, *pending)
            yield tx
        finally:
            _ACTIVE_TX.reset(tok)


def _pg_get_role(role_id: str):
    if not _enterprise_enabled():
        from spoolwarden.enterprise import rbac
        return rbac.get_role(role_id)
    with _store().read.helper() as tx:
        return _repos().roles.get_role(tx, role_id)


def _pg_list_roles() -> list:
    with _store().read.helper() as tx:
        return _repos().roles.list_roles(tx)


def _role_effective_perms(role_rec) -> dict[str, int]:
    from spoolwarden.enterprise import rbac
    return rbac.permission_levels(role_rec.sections or {}, role_rec.functions or {})



def _pg_role_allows(role_id: str, fn_key: str, need_level: int) -> bool:
    rec = _pg_get_role(role_id)
    if rec is None:
        return False
    perms = _role_effective_perms(rec)
    return int(perms.get(fn_key, 0)) >= int(need_level)


def _pg_role_is_admin(role_id: str) -> bool:
    if not isinstance(role_id, str) or not role_id.strip():
        return False
    rec = _pg_get_role(role_id.strip())
    return bool(rec is not None and rec.admin_class)


def _pg_role_is_subset(sub_or_perms, sup_role_id: str) -> bool:
    from spoolwarden.enterprise import rbac
    sup = _pg_get_role(sup_role_id)
    if sup is None:
        return False
    sup_perms = _role_effective_perms(sup)
    if isinstance(sub_or_perms, dict):
        sub_perms = {fn: int(sub_or_perms.get(fn, rbac.NA)) for fn in sup_perms}
    elif isinstance(sub_or_perms, str) and sub_or_perms.strip():
        sub = _pg_get_role(sub_or_perms.strip())
        if sub is None:
            return False
        sub_perms = _role_effective_perms(sub)
    else:
        return False
    return all(sub_perms.get(fn, 0) <= sup_perms.get(fn, 0) for fn in sup_perms)


def _is_builtin_administrator(role_id) -> bool:
    """The only predicate in this helper that grants access as an administrator: the immutable built-in
    `administrator` role. It gates the boundary operations listed in the design, section 8.6 (restoring an Enterprise
    dump, dropping Enterprise, security-critical toggles and policy sections, key material, identity mapping, all
    sessions, the administrator role itself, the break-glass-class ops with a session, the setup-code grant's level,
    the subset rules on the caller's side). Connector approval is plain RBAC (`_connector_approver_role`).
    Admin-class (`role.admin_class`, rbac.is_admin_role: RW on any `system.*`, `enterprise.*` or `devices.paired`
    function) never grants access here; it only marks whom the stronger protections cover (MFA for admins,
    admins_local_only, the administrator lockout tiers, the step-up floors), and on a target it marks what only the
    built-in administrator may hand out or manage. Everything else is plain RBAC (`_pg_role_allows`)."""
    return isinstance(role_id, str) and role_id.strip().lower() == "administrator"


def _pg_load_policy(tx=None) -> dict:
    from spoolwarden.enterprise import policy
    from spoolwarden.enterprise.store import errors as store_errors
    if tx is None:
        with _store().read.helper() as rtx:
            doc = _repos().policy.current(rtx)
    else:
        doc = _repos().policy.current(tx)
    if doc is None or not doc.document.strip():
        raise store_errors.StoreUnavailable("policy document missing", reason="policy_missing")
    pol = policy._parse_xml(doc.document.encode("utf-8"))
    pol.setdefault("toggles", {})["admins_local_only"] = bool(doc.admins_local_only)
    return pol


def _pg_get_toggles(tx=None) -> dict[str, bool]:
    from spoolwarden.enterprise import policy
    from spoolwarden.enterprise.store import break_glass
    pol = _pg_load_policy(tx)
    raw = {key: bool(pol["toggles"].get(key, policy.DEFAULTS["toggles"].get(key, False)))
           for key in (*policy.TOGGLE_KEYS, "admins_local_only")}
    return dict(break_glass.overlay_toggles(raw))


def _pg_admins_local_only(tx=None) -> bool:
    if tx is None:
        with _store().read.helper() as rtx:
            doc = _repos().policy.current(rtx)
    else:
        doc = _repos().policy.current(tx)
    return bool(doc is not None and doc.admins_local_only)


def _pg_setup_code_fallback_effective(toggles: dict | None = None) -> bool:
    from spoolwarden.enterprise import policy
    tg = _pg_get_toggles() if toggles is None else toggles
    if not bool(tg.get("setup_code_fallback", policy.DEFAULTS["toggles"]["setup_code_fallback"])):
        return False
    local_only = bool(tg.get("admins_local_only", False))
    try:
        with _store().read.helper() as tx:
            admin_count = _repos().users.count_active_admins(tx, local_only=local_only, builtin_only=True)
    except Exception:  # noqa: BLE001 - fail closed: assume an administrator exists
        admin_count = 1
    if admin_count == 0:
        return True
    return policy.SETUP_CODE_FALLBACK_AFTER_ADMIN


def _pg_get_user(user_id: str, tx=None):
    if not isinstance(user_id, str) or not user_id.strip():
        return None
    if tx is None:
        with _store().read.helper() as rtx:
            return _repos().users.get_by_id(rtx, user_id.strip())
    return _repos().users.get_by_id(tx, user_id.strip())


def _pg_get_user_by_username(username: str, tx=None):
    if not isinstance(username, str) or not username.strip():
        return None
    if tx is None:
        with _store().read.helper() as rtx:
            return _repos().users.get_by_username(rtx, username.strip())
    return _repos().users.get_by_username(tx, username.strip())


def _pg_resolve_target_user_optional(req: dict, tx=None):
    uid = req.get("user_id")
    if isinstance(uid, str) and uid.strip():
        return _pg_get_user(uid.strip(), tx=tx)
    uname = req.get("username")
    if isinstance(uname, str) and uname.strip():
        return _pg_get_user_by_username(uname.strip(), tx=tx)
    return None


def _pg_has_second_factor(user_id: str | None, tx=None) -> bool:
    """True when `user_id` has an active second-factor credential in PostgreSQL. Fails closed on store error."""
    if not isinstance(user_id, str) or not user_id.strip():
        return False
    try:
        if tx is None:
            with _store().read.helper() as rtx:
                creds = _repos().credentials.list_meta(rtx, user_id.strip(), state="active")
        else:
            creds = _repos().credentials.list_meta(tx, user_id.strip(), state="active")
    except Exception:  # noqa: BLE001 - fail closed (A4)
        _SECURITY_LOG.warning("setup helper: could not read credentials for %s; counting as enrolled", user_id)
        return True
    return any(c.type != "password" for c in creds)


def _touch_seal(session_id: str) -> None:
    """Renew `auth.session_seal.last_used_at` on sealed requests."""
    if not session_id:
        return
    with _store().write.helper() as tx:
        _repos().sessions.touch_seal(tx, session_id)


def _validate_helper_session(tok, *, renew_seal: bool = False):
    """Validate an enterprise session token through `ctx.begin_user` on the helper read handle."""
    if not isinstance(tok, str) or not tok.strip():
        return None
    token_hash = _sha256_bytes(tok.strip())
    with _store().read.helper() as tx:
        row = _repos().sessions.validate(tx, token_hash)
    if row is not None and row.sealed and renew_seal:
        _touch_seal(row.session_id)
    return row


def _delete_user_sessions_helper(tx, user_id: str, *, except_session_id: str | None = None) -> int:
    """Revoke a user's sessions from the helper write transaction."""
    sess_repo = _repos().sessions
    if hasattr(sess_repo, "delete_user_sessions"):
        return int(sess_repo.delete_user_sessions(tx, user_id, except_session_id=except_session_id))
    from spoolwarden.enterprise.store import errors as store_errors
    try:
        return int(sess_repo.revoke_user(tx, user_id, except_session_id=except_session_id))
    except store_errors.PermissionDenied:
        return 0


def _caller_actor() -> dict[str, str]:
    uid = _CALLER.get("user_id")
    if uid:
        return {"type": "user", "id": str(uid), "name": str(_CALLER.get("username") or "")}
    return {"type": "page"}


def _reply_kinds() -> frozenset:
    from spoolwarden import event_kinds
    return REPLY_EVENT_KINDS | event_kinds.SECURITY_KINDS


def _reply_event(kind: str, subject: dict, data: dict, actor: dict) -> None:
    clean = {k: str(v) for k, v in data.items() if v is not None}
    _SECURITY_LOG.warning("setup helper: event %s %s", kind, " ".join(f"{k}={v}" for k, v in sorted(clean.items())))
    _REPLY_EVENTS.append({"kind": kind, "subject": subject, "data": clean, "actor": actor})


def _event_severity(kind: str, severity: str | None = None) -> str:
    if severity:
        return severity
    from spoolwarden import event_kinds
    k = event_kinds.get(kind)
    return k.severity if k is not None else "info"


def _event_condition(kind: str, subject: dict, condition: tuple[str, str] | None = None):
    if condition is not None:
        return condition
    from spoolwarden import event_kinds
    k = event_kinds.get(kind)
    if k is None or k.condition is None:
        return None
    ck = event_kinds.condition_key(k, str(subject.get("id") or ""))
    if not ck:
        return None
    state = "raised" if k.condition == event_kinds.RAISES else "cleared"
    return (ck, state)


def _spool_root_event(
    kind: str, subject: dict, clean: dict[str, str], actor: dict, *, severity: str, condition=None,
) -> None:
    try:
        from spoolwarden.enterprise.store import audit_spool
        audit_spool.spool_event(
            kind=kind, severity=severity, subject=subject, actor=actor,
            data=clean, condition=condition, source="root",
        )
    except Exception:  # noqa: BLE001 - journal line already written; never crash the request
        log.exception("setup helper: could not spool root event %s", kind)


def _helper_event(
    kind: str, subject: dict, data: dict, actor: dict, *,
    severity: str | None = None, condition: tuple[str, str] | None = None, has_state_change: bool = False,
) -> None:
    """Emit a helper event via `_reply_event` (Enterprise-OFF) or `tx.event` / `audit_spool` (Enterprise-ON)."""
    clean = {k: str(v) for k, v in (data or {}).items() if v is not None}
    subj = {"type": subject} if isinstance(subject, str) else dict(subject or {"type": "hub"})
    act = dict(actor or {"type": "page"})
    if not _is_enterprise_request():
        _reply_event(kind, subj, clean, act)
        return
    _SECURITY_LOG.warning("setup helper: event %s %s", kind, " ".join(f"{k}={v}" for k, v in sorted(clean.items())))
    sev = _event_severity(kind, severity)
    cond = _event_condition(kind, subj, condition)
    active_tx = _ACTIVE_TX.get()
    if active_tx is not None:
        active_tx.event(kind, subj, act, clean, severity=sev, condition=cond, has_state_change=has_state_change)
        return
    from spoolwarden import moved_store
    joined = moved_store.event_tx()    # an open moved-store write: the event records its change (T05-4)
    if joined is not None:
        joined.event(kind, subj, act, clean, severity=sev, condition=cond, has_state_change=True)
        return
    try:
        with _store().write.helper() as tx:
            tx.event(kind, subj, act, clean, severity=sev, condition=cond, has_state_change=False)
    except Exception:  # noqa: BLE001 - DB unreachable: spool under root source
        _spool_root_event(kind, subj, clean, act, severity=sev, condition=cond)


def store_reply_events(reply) -> int:
    """Kit server side: store the security events a helper reply carries (_reply_kinds), once."""
    from spoolwarden import event_sink
    n = 0
    kinds = _reply_kinds()
    for ev in (reply.pop("events", None) if isinstance(reply, dict) else None) or ():
        if not isinstance(ev, dict) or ev.get("kind") not in kinds:
            log.warning("setup helper reply: event %r not taken (not a security kind)",
                        str(ev.get("kind"))[:64] if isinstance(ev, dict) else type(ev).__name__)
            continue
        subject = ev.get("subject") if isinstance(ev.get("subject"), dict) else {"type": "hub", "id": ""}
        data = {str(k): str(v) for k, v in (ev.get("data") or {}).items()} if isinstance(ev.get("data"), dict) else {}
        actor = ev.get("actor") if isinstance(ev.get("actor"), dict) else {"type": "page"}
        event_sink.emit(ev["kind"], subject, data, actor=actor)
        n += 1
    return n


def _emit_code_used(op, req: dict, reason: str) -> None:
    """Every time the setup code stands in for (or confirms) an enterprise login: an audit event, severity bad (I4)."""
    _helper_event(
        "auth.setup_code_used",
        {"type": "hub", "id": "setup_code"},
        {"op": str(op), "ip": req["client"] if isinstance(req.get("client"), str) else "?", "reason": reason},
        {"type": "page"},
        severity="bad",
    )


def _emit_settings_changed(**data: str) -> None:
    """settings.changed by whoever made the change (D8)."""
    from spoolwarden import event_sink
    actor = event_sink.current_actor_or("page")
    event_sink.emit_stored("settings.changed", "hub", {k: v for k, v in data.items() if v is not None}, actor=actor)


def _emit_enterprise_event(kind: str, **data: str) -> None:
    """Emit an enterprise event (direct via active PG tx / helper write tx on Enterprise-ON, or via sink)."""
    clean = {k: str(v) for k, v in data.items() if v is not None}
    if _is_enterprise_request():
        _helper_event(kind, {"type": "hub"}, clean, _caller_actor(), has_state_change=True)
        return
    from spoolwarden import event_sink
    actor = event_sink.current_actor_or("page")
    event_sink.emit_stored(kind, "hub", clean, actor=actor)


def _incomplete(text: str) -> None:
    """A saved change whose next step (the apply, a job, the restart) did not go through (F-121)."""
    _helper_event("check.failed", {"type": "hub", "id": "filament_kit.helper"}, {"text": text[:300]}, {"type": "page"})
