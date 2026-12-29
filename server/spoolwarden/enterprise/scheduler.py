"""Periodic enterprise background scheduler (cert expiry alerts, ACME renewal, LDAP sync)."""
from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import threading
from datetime import datetime, timezone
from typing import Any

from .. import datastore_mode, demo, envnames, event_sink, hostlayout
from . import acme_client, certs, ldap_auth, policy, rbac, secrets_store, sessions, siem, users

log = logging.getLogger("spoolwarden.enterprise.scheduler")

_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_THREAD: threading.Thread | None = None

_DEDUP_LOCK = threading.Lock()
_SENT_CERT_ALERTS: set[tuple[str, int]] = set()

# A pass may remove at most this share of the directory accounts it checked (at least one) for "entry gone" answers: a
# directory that suddenly hides most entries (the bind account lost read rights, a wrong base DN) stops the removals of
# the pass instead (X-e-02, F-070), until an administrator confirms the exact snapshot (`enterprise ldap-sync --confirm`,
# or the setup page). The same share holds, each on its own, for accounts the directory marks disabled and for role
# changes: a directory whose lock or group data reads wrong for a moment (a lockout attribute left behind, a group
# attribute the bind account can no longer read) does not disable or demote everyone in one pass.
LDAP_SYNC_MAX_DISABLE_SHARE = 0.25

# `disabled_by` of an account the sync disabled because the directory marks it disabled; a later pass that finds the
# entry enabled again turns it back on. An account disabled because its entry is gone keeps "ldap_sync" and stays off.
LDAP_SYNC_DIRECTORY_DISABLED = "ldap_sync_directory"

# How long a pass's note of stable ids no entry carried (`ldap_auth.ID_NOT_FOUND`) waits for the next pass: such an
# account is removed only when the next pass finds no entry with its id either. Longer than the hourly timer's period,
# so one late or failed run does not drop the note.
LDAP_SYNC_PENDING_TTL_S = 3 * 3600


def _check_cert_expiry() -> dict | None:
    try:
        alert = certs.check_cert_expiry_alerts()
    except Exception as exc:  # noqa: BLE001
        log.warning("Certificate expiry check failed: %s", exc)
        return None
    if alert is None:
        return None

    today = datetime.now(timezone.utc).date().isoformat()
    threshold = int(alert.get("threshold") or 0)
    dedup_key = (today, threshold)
    with _DEDUP_LOCK:
        for key in list(_SENT_CERT_ALERTS):
            if key[0] != today:
                _SENT_CERT_ALERTS.discard(key)
        if dedup_key in _SENT_CERT_ALERTS:
            return None

    data = {
        "subject": alert.get("subject") or "",
        "expires": alert.get("not_after") or "",
        "days_left": alert.get("days_left"),
    }
    try:
        ev = event_sink.emit(
            "cert.expiring",
            {"type": "hub", "id": "tls", "name": str(alert.get("subject") or "")[:200]},
            data,
            actor={"type": "hub", "name": "scheduler"},
            severity="bad" if threshold <= 7 else "warn",
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to emit cert.expiring event: %s", exc)
        ev = None
    if ev is not None:
        with _DEDUP_LOCK:
            _SENT_CERT_ALERTS.add(dedup_key)
    return alert


def _ask_helper(req: dict) -> dict | None:
    """One request to the root setup helper over its Unix socket; None when there is no helper (tests, a dev PC).

    Plan Review 2 change 1: keeps `setup_helper.store_reply_events(reply)` intact for the Enterprise-OFF base-install
    path (no-op when Enterprise is ON because the helper emits directly to PG and omits `"events"` from its reply).
    """
    sock_path = envnames.env_for_old("FK_SETUP_SOCKET", hostlayout.SETUP_SOCKET_PATH)
    if not hasattr(socket, "AF_UNIX") or not os.path.exists(sock_path):
        return None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(120)
        s.connect(sock_path)
        s.sendall(json.dumps(req).encode("utf-8") + b"\n")
        s.shutdown(socket.SHUT_WR)
        data = b""
        while len(data) < 1024 * 1024:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    reply = json.loads(data or b"null")
    if not isinstance(reply, dict):
        return {"ok": False, "status": 500, "error": "the setup helper gave no reply"}
    from .. import helper
    helper.store_reply_events(reply)          # Enterprise-OFF path: helper cannot write /var/lib/filament-kit/events/
    if not reply.get("ok") and reply.get("status") == 503:
        return None
    return reply


def _check_acme_renewal(pol: dict) -> bool:
    """The certificate's key is made and kept by the root helper (op acme_csr); this process runs the ACME order for
    that CSR, since it answers the HTTP-01 challenges, and hands back only the certificate (op acme_install)."""
    toggles = pol.get("toggles") or {}
    acme_cfg = pol.get("acme") or {}
    if not (toggles.get("acme_enabled") and acme_cfg.get("directory_url") and acme_cfg.get("domains")):
        return False
    try:
        if certs.cert_info()["days_left"] > int(acme_cfg.get("renew_days_before", 30)):
            return False
        ca_pem = secrets_store.get_config_secret("ca_bundle") or ""
        csr_reply = _ask_helper({"op": "acme_csr"})
        if csr_reply is None:
            res = acme_client.renew_if_needed(acme_cfg, ca_pem=ca_pem, install=False)
            if isinstance(res, dict) and res.get("cert_pem") and res.get("key_pem"):
                certs.cert_upload(res["cert_pem"], key_pem=res["key_pem"])
            return res is not None
        if not csr_reply.get("ok"):
            log.warning("Scheduled ACME renewal: the helper made no CSR: %s", csr_reply.get("error") or csr_reply.get("status"))
            return False
        res = acme_client.renew_if_needed(
            acme_cfg, ca_pem=ca_pem, install=False, csr_pem=str(csr_reply.get("csr") or "")
        )
        if not isinstance(res, dict) or not res.get("cert_pem"):
            return False
        reply = _ask_helper({"op": "acme_install", "cert": res["cert_pem"]})
        if reply is None or not reply.get("ok"):
            log.warning(
                "Scheduled ACME renewal helper install failed: %s",
                (reply or {}).get("error") or (reply or {}).get("status"),
            )
            return False
        return True
    except OSError as exc:
        log.warning("Scheduled ACME renewal skipped (read-only/permission error: %s)", exc)
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("Scheduled ACME renewal failed: %s", exc)
        return False


def _save_gone_snapshot(gone_ids: list[str], *, tx: Any = None) -> None:
    """Persist the stopped pass's `gone` user IDs in `ops.ldap_sync_snapshot` so `--confirm` only confirms that snapshot
    (F-070); an empty list clears it. In the caller's `tx` (a pass the Hub page started with the setup code), a failure
    is raised, not swallowed."""
    from .store.repos import ops as ops_repo

    ids = sorted({str(x).strip() for x in gone_ids if str(x).strip()})
    # a note of unconfirmed ids must outlive the time to the next pass
    ttl_s = (LDAP_SYNC_PENDING_TTL_S if any(x.startswith("pending:") for x in ids)
             else ldap_auth.LDAP_SYNC_SNAPSHOT_TTL_S)
    if tx is not None:
        if not ids:
            ops_repo.ldap_snapshot_clear(tx)
            return
        ops_repo.ldap_snapshot_put(
            tx, pass_id=f"lsnap_{secrets.token_hex(12)}", server="", checked_count=0,
            gone_user_ids=ids, ttl_s=ttl_s,
        )
        return
    try:
        if ids:
            ldap_auth.save_stopped_sync_snapshot("", 0, ids, ttl_s=ttl_s)
        else:
            ldap_auth.clear_stopped_sync_snapshot()
    except Exception:  # noqa: BLE001
        log.debug("Could not store LDAP sync pending snapshot", exc_info=True)


def _load_gone_snapshot(*, tx: Any = None) -> set[str] | None:
    """Return the saved snapshot of `gone` user IDs from the last stopped pass, or None if none is pending."""
    try:
        if tx is not None:
            from .store.repos import ops as ops_repo

            row = ops_repo.ldap_snapshot_get(tx)
            return set(row.gone_user_ids) if row is not None and row.gone_user_ids else None
        snap = ldap_auth.load_stopped_sync_snapshot()
        return set(snap.gone_user_ids) if snap is not None and snap.gone_user_ids else None
    except Exception:  # noqa: BLE001
        if tx is not None:
            raise                       # the caller's transaction is spoilt: its pass ends
        return None


def _clear_gone_snapshot(*, tx: Any = None) -> None:
    _save_gone_snapshot([], tx=tx)


def _sync_event(user: dict, action: str, role: str = "") -> None:
    """One enterprise.user_changed event of the sync; never raises."""
    try:
        event_sink.emit(
            "enterprise.user_changed",
            {"type": "hub", "id": user.get("username") or user["id"]},
            {"target": user.get("username") or user["id"], "action": action, "role": role},
            actor={"type": "hub", "name": "scheduler"},
        )
    except Exception:  # noqa: BLE001
        log.warning("Could not record the LDAP sync event %s of %s", action, user.get("username"))


def _ldap_disable_refused(user: dict, change: dict, res: dict) -> None:
    """A deactivation the last-administrator rule refused: one enterprise.user_changed event (action
    `ldap_disable_refused`, the reason, and what the directory says: `gone` or `disabled`) and the admin-login-lost
    condition raised. Never raises."""
    name = user.get("username") or user["id"]
    log.warning("LDAP sync: %s is the last administrator who can sign in; not deactivated, sessions kept", name)
    try:
        event_sink.emit(
            "enterprise.user_changed",
            {"type": "hub", "id": name},
            {"target": name, "action": "ldap_disable_refused", "role": res.get("role") or "",
             "reason": res.get("reason") or "", "directory": "disabled" if change.get("reason") == "disabled"
             else "gone"},
            actor={"type": "hub", "name": "scheduler"},
        )
    except Exception:  # noqa: BLE001
        log.warning("Could not record the refused LDAP deactivation of %s", name)
    try:
        users.raise_admin_sign_in_condition("ldap_disable_refused")
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not raise the admin-login-lost condition: %s", exc)


def _sync_ldap_users(pol: dict) -> int:
    """The scheduled pass (on while ldap_sso is on and sync_interval_s > 0); returns the count of accounts checked.
    Root only: the hourly filament-kit-ldap-sync.timer runs `enterprise ldap-sync --scheduled`; the kit server's
    loop skips it (it holds no right to change accounts)."""
    ldap_cfg = pol.get("ldap") or {}
    try:
        sync_interval_s = int(ldap_cfg.get("sync_interval_s") or 0)
    except (TypeError, ValueError):
        sync_interval_s = 0
    if sync_interval_s <= 0:
        return 0
    if not _root():
        return 0                        # the kit server: the pass is root's (filament-kit-ldap-sync.timer)
    return ldap_sync_pass(pol)["checked"]


def ldap_sync_pass(
    pol: dict,
    *,
    confirm: bool = False,
    expected_gone: list[str] | set[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """One LDAP sync pass over the active directory accounts: the directory checks (`ldap_sync_check`), then the
    changes they call for (`ldap_sync_apply`).

    `confirm` confirms a previously stopped pass whose share of "entry gone" accounts exceeded
    `LDAP_SYNC_MAX_DISABLE_SHARE` (F-070): if additional unexpected accounts disappeared since the stopped pass's
    snapshot (or `expected_gone`), the pass stops again rather than blindly removing newly missing accounts.
    Returns `{"checked", "gone", "disabled", "stopped", "removed", "gone_ids"}`.
    """
    return ldap_sync_apply(pol, ldap_sync_check(pol), confirm=confirm, expected_gone=expected_gone)


LDAP_SYNC_PAGE = 500     # accounts per helper reply, and changes per helper request


class LdapSyncRefused(RuntimeError):
    """The kit server has no credential for an LDAP pass: the scheduled pass is root's (filament-kit-ldap-sync.timer)."""


def _root() -> bool:
    from .auth import helper_client

    return helper_client.root_process()


def _ask_sync_helper(fields: dict, credential: dict | None) -> dict:
    """`enterprise_ldap_sync_op` with the Hub request's credential (its grant, code, and session); none: refused here."""
    if not credential:
        raise LdapSyncRefused(f"the LDAP sync pass runs as root ({hostlayout.LDAP_SYNC_TIMER}) or from the Hub page")
    from .auth import helper_client

    req = dict(fields)
    if credential.get("grant_ref"):
        req["grant_ref"] = credential["grant_ref"]
    if credential.get("code"):
        req["code"] = credential["code"]
    return helper_client.call(
        "enterprise_ldap_sync_op",
        req,
        client=str(credential.get("client") or ""),
        enterprise_session=str(credential.get("enterprise_session") or ""),
    )


def _ldap_accounts(credential: dict | None = None) -> list[dict]:
    """The LDAP accounts a pass checks. Root reads them itself; the kit server (a Hub-started pass) has the helper
    read them, a page at a time, under the request's credential: account rows are the helper role's (design 4.2)."""
    if _root():
        return [u for u in users.list_users() if u.get("source") == "ldap"]
    out: list[dict] = []
    offset = 0
    while True:
        reply = _ask_sync_helper({"action": "accounts", "offset": offset, "limit": LDAP_SYNC_PAGE}, credential)
        page = list(reply.get("accounts") or [])
        out.extend(page)
        if not reply.get("more") or not page:
            return out
        offset += len(page)


def _caller_refusal(caller_builtin: bool, caller_role_id: str, current: str, new: str = "") -> str:
    """Why the caller of a Hub-started pass may not make one change, "" when it may: an account holding
    `administrator` only for the built-in administrator ("caller_not_administrator"); otherwise the caller's role must
    cover the account's current role and, for a role change, the new one too ("not_subset"; a caller whose role is
    not known covers nothing). The built-in administrator (root's own pass, the setup code, that role's session) covers
    every account."""
    if caller_builtin:
        return ""
    if str(current or "").strip().lower() == "administrator":
        return "caller_not_administrator"
    caller = str(caller_role_id or "").strip()
    if not caller or not all(rbac.is_subset_of(r, caller) for r in (current, new) if r):
        return "not_subset"
    return ""


def apply_ldap_changes(
    pol: dict,
    changes: list[dict],
    *,
    caller_builtin: bool = True,
    caller_role_id: str = "",
    caller_user_id: str = "",
) -> dict[str, dict]:
    """Root only (the CLI pass, or the helper for a Hub-started one): each change is `{"user_id", "deactivate": True}`
    (with `"reason": "disabled"` when the directory marks the entry disabled), `{"user_id", "reactivate": True}` or
    `{"user_id", "groups": [...]}`. Deactivation of a leaver is never refused, except for an account holding
    `administrator`: that one only when the caller is the built-in administrator (`caller_builtin`: root's own pass,
    the setup code, or that role's session), and never when it is the last active built-in administrator who can sign
    in (admin_refused with `"reason": "last_admin"`, nothing changed; the pass raises the admin-login-lost condition).
    A caller other than the built-in administrator (`caller_role_id`, its account `caller_user_id`) is checked per
    change (`_caller_refusal`): a deactivation or reactivation needs its role to cover the account's role, a role
    change the old and the new role; its own account and an account holding `administrator` are refused. A refused
    change is left out (`"result": "refused"` or `"admin_refused"`, with the `"reason"`); the rest is made.
    Groups give the role `api.user_upsert_federated` would: the mapped role
    (`users.federated_role_for_groups`), an administrator-class mapping refused, an existing administrator-class role
    kept, and a SCIM-managed account's role (`scim_managed`: SCIM is its role's only source) kept. Only active LDAP
    accounts of the configured directory; a reactivation only for an inactive one this sync
    disabled because the directory marked it disabled (`LDAP_SYNC_DIRECTORY_DISABLED`). Returns
    `{user_id: {"result", "role"}}`, result one of deactivated, reactivated, role_changed, unchanged, kept,
    admin_refused, refused, skipped, failed."""
    from .auth import helper_client

    helper_client.require_root("the LDAP sync's account changes")
    ldap_cfg = pol.get("ldap") or {}
    server = ldap_auth.server_identity(ldap_cfg)
    results: dict[str, dict] = {}
    for change in changes:
        uid = str(change.get("user_id") or "")
        if not uid:
            continue
        try:
            target = users.get_user(uid)
            if target is None or target.get("source") != "ldap" or users.ldap_dn(target, server) is None:
                results[uid] = {"result": "skipped", "role": ""}
                continue
            if caller_user_id and uid == caller_user_id:
                results[uid] = {"result": "refused", "role": target.get("role") or "", "reason": "own_account"}
                continue
            if change.get("reactivate") is True:
                if target.get("active") or target.get("disabled_by") != LDAP_SYNC_DIRECTORY_DISABLED:
                    results[uid] = {"result": "skipped", "role": ""}
                    continue
                why = _caller_refusal(caller_builtin, caller_role_id, target.get("role") or "")
                if why:
                    results[uid] = {"result": "admin_refused" if why == "caller_not_administrator" else "refused",
                                    "role": target.get("role") or "", "reason": why}
                    continue
                users.update_user(uid, active=True)
                results[uid] = {"result": "reactivated", "role": ""}
                continue
            if not target.get("active"):
                results[uid] = {"result": "skipped", "role": ""}
                continue
            if change.get("deactivate") is True:
                why = _caller_refusal(caller_builtin, caller_role_id, target.get("role") or "")
                if why:
                    results[uid] = {"result": "admin_refused" if why == "caller_not_administrator" else "refused",
                                    "role": target.get("role") or "", "reason": why}
                    continue
                by = LDAP_SYNC_DIRECTORY_DISABLED if change.get("reason") == "disabled" else "ldap_sync"
                try:
                    # the last-built-in-administrator count is taken under the built-in administrators' row locks,
                    # in the transaction that deactivates
                    users.update_user(uid, active=False, disabled_by=by, keep_builtin_admin=True)
                except users.LastBuiltinAdministrator:
                    results[uid] = {"result": "admin_refused", "role": target.get("role") or "",
                                    "reason": "last_admin"}
                    continue
                results[uid] = {"result": "deactivated", "role": ""}
                continue
            groups = [str(g) for g in (change.get("groups") or []) if isinstance(g, str)]
            mapped = users.federated_role_for_groups(ldap_cfg, groups)
            if rbac.get_role(mapped) is None:
                results[uid] = {"result": "failed", "role": mapped}
            elif rbac.is_admin_role(mapped):
                results[uid] = {"result": "admin_refused", "role": mapped}
            elif rbac.is_admin_role(target.get("role") or "") or target.get("scim_managed"):
                results[uid] = {"result": "kept", "role": target.get("role") or ""}
            elif mapped == target.get("role"):
                results[uid] = {"result": "unchanged", "role": mapped}
            elif why := _caller_refusal(caller_builtin, caller_role_id, target.get("role") or "", mapped):
                results[uid] = {"result": "refused", "role": target.get("role") or "", "reason": why}
            else:
                users.update_user(uid, role=mapped)
                results[uid] = {"result": "role_changed", "role": mapped}
        except Exception as exc:  # noqa: BLE001 - one account's failure is recorded; the pass goes on
            log.warning("LDAP sync could not change %s (%s)", uid, exc)
            results[uid] = {"result": "failed", "role": ""}
    return results


def _role_moves(ldap_cfg: dict, user: dict, status: dict) -> bool:
    """Whether a pass's groups would give `user` another role (`apply_ldap_changes`' rule, without the database). A
    Hub-given administrator-class role and a SCIM-managed account's role are kept, so they never count."""
    current = str(user.get("role") or "")
    if user.get("admin_class") or current.strip().lower() == "administrator" or user.get("scim_managed"):
        return False
    groups = [str(g) for g in (status.get("groups") or []) if isinstance(g, str)]
    return users.federated_role_for_groups(ldap_cfg, groups) != current


_REQUEST_BUDGET = 14 * 1024     # under the helper's MAX_REQUEST (16 KiB), leaving room for the code and session


def _mapped_groups(ldap_cfg: dict, groups: list[str]) -> list[str]:
    """Only the groups the policy's rules or map name (case-insensitively): the role comes from those alone, and
    a directory's full membership would not fit the helper's request size."""
    keys = {str(r.get("group") or "").lower() for r in ldap_cfg.get("group_rules") or []}
    keys |= {str(k).lower() for k in (ldap_cfg.get("group_map") or {})}
    return [g for g in groups if isinstance(g, str) and g.lower() in keys]


def _apply_changes(pol: dict, changes: list[dict], credential: dict | None) -> dict[str, dict]:
    if _root():
        return apply_ldap_changes(pol, changes)
    ldap_cfg = pol.get("ldap") or {}
    sendable = [
        dict(c, groups=_mapped_groups(ldap_cfg, list(c.get("groups") or []))) if "groups" in c else c
        for c in changes
    ]
    results: dict[str, dict] = {}
    batch: list[dict] = []
    size = 0
    for change in sendable:
        one = len(json.dumps(change)) + 2
        if batch and (size + one > _REQUEST_BUDGET or len(batch) >= LDAP_SYNC_PAGE):
            results.update(_ask_sync_helper({"action": "apply", "changes": batch}, credential).get("results") or {})
            batch, size = [], 0
        batch.append(change)
        size += one
    if batch:
        results.update(_ask_sync_helper({"action": "apply", "changes": batch}, credential).get("results") or {})
    return results


def ldap_sync_check(pol: dict, *, credential: dict | None = None) -> list[tuple[dict, dict | None]] | None:
    """The directory half of a pass: each active directory account, and each one this sync disabled because the
    directory marked it disabled (`LDAP_SYNC_DIRECTORY_DISABLED`), with the directory's answer (None: entry gone).
    Opens no database transaction of its own beyond the account list, so it may take as long as the directory does.
    None when LDAP sign-in is off."""
    toggles = pol.get("toggles") or {}
    ldap_cfg = pol.get("ldap") or {}
    if not toggles.get("ldap_sso"):
        return None

    bind_pw = secrets_store.get_config_secret("ldap_bind_pw") or ""
    ca_pem = secrets_store.get_config_secret("ca_bundle") or ""
    server = ldap_auth.server_identity(ldap_cfg)
    checked: list[tuple[dict, dict | None]] = []
    for user in _ldap_accounts(credential):
        if user.get("source") != "ldap":
            continue
        if not user.get("active") and user.get("disabled_by") != LDAP_SYNC_DIRECTORY_DISABLED:
            continue
        user_dn = users.ldap_dn(user, server)
        if user_dn is None:
            log.warning("Scheduled LDAP sync: %s belongs to another directory; not checked", user.get("username"))
            _sync_event(user, "ldap_sync_other_directory")
            continue
        # an account keyed on its entry's stable id (ldap.id_attribute) follows that id, wherever the entry now sits
        subject = str(user.get("subject") or "")
        try:
            status = ldap_auth.sync_user_status(
                user["username"],
                ldap_cfg,
                bind_pw=bind_pw,
                ca_pem=ca_pem,
                user_dn=user_dn,
                entry_id=subject if ldap_auth.is_entry_id(subject, ldap_cfg) else "",
            )
        except Exception as exc:  # noqa: BLE001 - a failed check keeps the account as it is (F-070)
            log.warning("Scheduled LDAP sync could not check %s (%s); account kept", user.get("username"), exc)
            _sync_event(user, "ldap_sync_failed")
            continue
        checked.append((user, status))
    return checked


def ldap_sync_apply(
    pol: dict,
    checked: list[tuple[dict, dict | None]] | None,
    *,
    confirm: bool = False,
    expected_gone: list[str] | set[str] | tuple[str, ...] | None = None,
    tx: Any = None,
    credential: dict | None = None,
) -> dict[str, Any]:
    """The changes half of a pass, from `ldap_sync_check`'s answers; `confirm` / `expected_gone` as `ldap_sync_pass`.

    `tx`: a transaction the Hub page opened with its request's setup-code grant, once the checks are done. The
    snapshot note and the session revocations run in it and commit together with it. `users.update_user` commits on its
    own connection (in the kit server: the helper, `enterprise_ldap_sync_op`), so a deactivation or role change it
    made stays even when `tx` later fails. Users are processed one by one: an error on one is recorded as an `enterprise.user_changed` event (`ldap_sync_apply_failed`) and the pass
    goes on. After a database error inside `tx` (the transaction can take no more statements) the remaining users get
    no session revocation in `tx`, and the first such error is raised at the end, so `tx` rolls back and the caller
    reports it.
    """
    out: dict[str, Any] = {
        "checked": 0,
        "gone": 0,
        "disabled": 0,
        "role_changes": 0,
        "stopped": False,
        "removed": 0,
        "reactivated": 0,
        "gone_ids": [],
        "held_ids": [],
        "pending": 0,
        "refused": [],
    }
    if checked is None:
        return out

    # the snapshot note: in `tx` when one is given, else as the scheduler and the command line always did
    def _save(ids: list[str]) -> None:
        _save_gone_snapshot(ids, tx=tx) if tx is not None else _save_gone_snapshot(ids)

    def _load() -> set[str] | None:
        return _load_gone_snapshot(tx=tx) if tx is not None else _load_gone_snapshot()

    ldap_cfg = pol.get("ldap") or {}
    loaded: list[set[str] | None] = []

    def _previous() -> set[str] | None:
        """The last pass's note (its held changes and unconfirmed ids), read once."""
        if not loaded:
            loaded.append({str(x) for x in expected_gone} if expected_gone is not None else _load())
        return loaded[0]

    def _unconfirmed(status: dict | None) -> bool:
        return isinstance(status, dict) and status.get("unconfirmed") is True

    live = [(u, status) for u, status in checked if u.get("active") is not False]
    # a stable id no entry carries (`ldap_auth.ID_NOT_FOUND`) is no authoritative answer: the account counts as gone
    # only when the pass before found no entry with it either; until then it is noted and nothing changes
    previous = _previous() if any(_unconfirmed(status) for _u, status in live) else None
    seen_gone = previous or set()
    gone = [u for u, status in live if status is None
            or (_unconfirmed(status) and {f"pending:{u['id']}", f"gone:{u['id']}"} & seen_gone)]
    gone_set = {str(u["id"]) for u in gone}
    pending = [u for u, status in live if _unconfirmed(status) and str(u["id"]) not in gone_set]
    pending_tags = [f"pending:{u['id']}" for u in pending]
    disabled = [u for u, status in live if status is not None and not _unconfirmed(status)
                and not status.get("active", False)]
    moved = [u for u, status in live if status is not None and status.get("active", False)
             and _role_moves(ldap_cfg, u, status)]
    # accounts the sync disabled for the directory's mark come back on: guarded as a kind of their own, so a lock
    # attribute the bind account can no longer read does not turn every one of them back on in one pass
    back = [u for u, status in checked if u.get("active") is False and status is not None
            and not _unconfirmed(status) and status.get("active", False)]
    statuses = {str(u["id"]): status for u, status in checked}
    gone_ids = sorted(str(u["id"]) for u in gone)
    out.update(
        checked=len(checked),
        gone=len(gone),
        gone_ids=gone_ids,
        disabled=len(disabled),
        role_changes=len(moved),
        pending=len(pending),
    )
    # each kind on its own: "entry gone", "the directory marks it disabled", "its groups give another role", "the
    # directory no longer marks it disabled"
    allowed = max(1, int(LDAP_SYNC_MAX_DISABLE_SHARE * len(live)))
    over = [(kind, group) for kind, group in (("gone", gone), ("disabled", disabled), ("role", moved))
            if len(group) > allowed]
    if len(back) > max(1, int(LDAP_SYNC_MAX_DISABLE_SHARE * len(checked))):
        over.append(("reactivate", back))

    def _tag(kind: str, user: dict) -> str:
        """One held change as the note keeps it: its kind and account, and for a role change the role it gives, so
        a confirm makes only the very changes the stopped pass held."""
        if kind == "role":
            groups = [str(g) for g in ((statuses.get(str(user["id"])) or {}).get("groups") or [])
                      if isinstance(g, str)]
            return f"role:{users.federated_role_for_groups(ldap_cfg, groups)}:{user['id']}"
        return f"{kind}:{user['id']}"

    held_tags = sorted({_tag(kind, u) for kind, group in over for u in group})
    held_ids = sorted({str(u["id"]) for _kind, group in over for u in group})
    stopped = False
    action: str | None = None

    if over:
        if not confirm:
            stopped = True
            _save(held_tags + pending_tags)
            log.warning(
                "LDAP sync: %s of %d accounts (more than %d each); none of these changes made until confirmed",
                ", ".join(f"{len(group)} {kind}" for kind, group in over),
                len(live),
                allowed,
            )
            action = f"sync_stopped:{len(held_ids)}/{len(live)}"
        else:
            # F-070 snapshot confirm: verify no unexpected additional account joined the held changes since the
            # stopped pass.
            snapshot = _previous()
            if snapshot is None:
                # nothing stored (or unreadable) to compare with: stop, never change without comparison; this
                # pass's answers become the snapshot a later confirm is checked against
                stopped = True
                _save(held_tags + pending_tags)
                log.warning("LDAP sync confirm refused: no stopped pass is on record to compare with")
                action = f"sync_stopped_no_snapshot:{len(held_ids)}/{len(live)}"
            elif set(held_tags) - snapshot:
                # another account, or another kind of change for one (or another role), than the stopped pass held
                stopped = True
                _save(held_tags + pending_tags)
                log.warning(
                    "LDAP sync confirm refused: %d unexpected additional change(s) since snapshot",
                    len(set(held_tags) - snapshot),
                )
                action = f"sync_stopped_snapshot_mismatch:{len(held_ids)}/{len(live)}"
            else:
                _save(pending_tags)
                action = f"sync_confirmed:{len(held_ids)}/{len(live)}"
    else:
        _save(pending_tags)

    out["stopped"] = stopped
    out["held_ids"] = held_ids if stopped else []
    if action:
        try:
            event_sink.emit(
                "enterprise.sso_changed",
                {"type": "hub", "id": "ldap"},
                {"provider": "ldap", "action": action},
                actor={"type": "hub", "name": "scheduler"},
            )
        except Exception:  # noqa: BLE001
            log.warning("Could not record the LDAP sync pass event %s", action)

    spoilt: list[BaseException] = []

    def _revoke(user_id: str) -> None:
        if tx is None:
            if helper_client.root_process():
                # root holds only the helper's roles (pg_ident): the helper's direct delete, with the revocation note
                with store.get("helper").write.helper() as wtx:
                    sessions_repo.delete_user_sessions(wtx, user_id)
                users.revoke_device_markers(user_id)
                return
            sessions.revoke_user_sessions(user_id)
            return
        if spoilt:
            raise RuntimeError("the transaction already failed; sessions not revoked in it")
        try:
            sessions.revoke_user_sessions(user_id, tx=tx)
        except Exception as exc:  # noqa: BLE001
            spoilt.append(exc)
            raise

    from . import store
    from .auth import helper_client
    from .store.repos import sessions as sessions_repo

    # the changes the answers call for; made by root (directly, or by the helper for a Hub-started pass). A held
    # change (its kind over the share, not confirmed) waits for the snapshot confirmation.
    held = set(held_ids) if stopped else set()
    planned: list[tuple[dict, dict]] = []
    for user, status in checked:
        if str(user["id"]) in held:
            continue
        if user.get("active") is False:
            if status is not None and not _unconfirmed(status) and status.get("active", False):
                planned.append((user, {"user_id": str(user["id"]), "reactivate": True}))
            continue
        if str(user["id"]) in gone_set:
            out["removed"] += 1
            planned.append((user, {"user_id": str(user["id"]), "deactivate": True}))
        elif status is None or _unconfirmed(status):
            continue                    # noted for the next pass; nothing changes on one empty search
        elif not status.get("active", False):
            planned.append((user, {"user_id": str(user["id"]), "deactivate": True, "reason": "disabled"}))
        elif user.get("scim_managed"):
            continue                    # SCIM is this account's role's only source
        else:
            planned.append((user, {"user_id": str(user["id"]), "groups": list(status.get("groups") or [])}))
    try:
        results = _apply_changes(pol, [c for _u, c in planned], credential) if planned else {}
    except helper_client.HelperRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - nothing known changed: every leaver's sessions still go below
        log.warning("LDAP sync could not apply its changes (%s)", exc)
        results = {}

    for user, change in planned:
        res = results.get(change["user_id"]) or {"result": "failed", "role": ""}
        emitted_fail = False
        try:
            if res.get("result") == "refused" or res.get("reason") == "caller_not_administrator":
                # the caller may not make this change: left out, the account and its sessions as they are (the
                # helper records the refusal)
                log.warning("LDAP sync: the caller may not change %s (%s); left as it is",
                            user.get("username"), res.get("reason"))
                out["refused"].append({"id": str(user["id"]), "username": user.get("username") or "",
                                       "reason": res.get("reason") or ""})
            elif change.get("reactivate"):
                if res.get("result") == "reactivated":
                    out["reactivated"] += 1
                    _sync_event(user, "ldap_sync_reactivated")
                else:
                    log.warning("LDAP sync could not turn %s back on (%s)", user.get("username"), res.get("result"))
            elif change.get("deactivate") and res.get("reason") == "last_admin":
                # refused whole by the last-administrator rule: the account and its sessions stay as they are; a
                # person must act, so the admin-login-lost condition is raised
                _ldap_disable_refused(user, change, res)
            elif change.get("deactivate"):
                if res.get("result") != "deactivated":
                    log.warning("Could not mark LDAP user %s inactive; revoking sessions anyway", user.get("username"))
                    event_sink.emit(
                        "enterprise.user_changed",
                        {"type": "hub", "id": user.get("username") or user["id"]},
                        {"target": user.get("username") or user["id"], "action": "ldap_sync_disable_failed", "role": ""},
                    )
                    _revoke(user["id"])
                elif tx is not None:
                    _revoke(user["id"])     # the trigger ended them; the note and the device markers go in tx
            elif res.get("result") == "admin_refused":
                log.warning("Scheduled LDAP sync refused admin-class role %s for %s; role kept",
                            res.get("role"), user.get("username"))
                event_sink.emit(
                    "enterprise.user_changed",
                    {"type": "hub", "id": user.get("username") or user["id"]},
                    {"target": user.get("username") or user["id"], "action": "ldap_sync_admin_refused",
                     "role": res.get("role") or ""},
                )
            elif res.get("result") == "kept":
                log.info("Scheduled LDAP sync keeps the Hub-given role of %s", user.get("username"))
            elif res.get("result") == "failed":
                log.warning("Could not update the role of LDAP user %s; revoking sessions anyway", user.get("username"))
                _sync_event(user, "ldap_sync_apply_failed")
                emitted_fail = True
                _revoke(user["id"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Scheduled LDAP sync failed for %s: %s", user.get("username"), exc)
            if tx is not None and not emitted_fail:
                _sync_event(user, "ldap_sync_apply_failed")
    if spoilt:
        raise spoilt[0]
    return out


def run_once() -> dict:
    """Execute one enterprise scheduler pass (cert expiry, ACME renewal, LDAP sync)."""
    if demo.is_on():
        return {"skipped": "demo"}
    from .. import config, modules
    if not datastore_mode.postgres_bound() and "enterprise" not in modules.enabled(config.load()):
        return {"skipped": "module_off"}       # switched off while running: the store is not opened any more
    pol = policy.load_policy()
    cert_alert = _check_cert_expiry()
    acme_renewed = _check_acme_renewal(pol)
    ldap_synced = _sync_ldap_users(pol)
    spool_drained = _drain_service_spool()
    return {
        "cert_alert": cert_alert,
        "acme_renewed": acme_renewed,
        "ldap_synced": ldap_synced,
        "spool_drained": spool_drained,
    }


def _drain_service_spool() -> int:
    """The service's own audit spool, drained on every tick (root drains its spool in `enterprise db maintain`);
    the count of events drained. Never raises: the spool stays for the next write or tick."""
    if _root():
        return 0
    try:
        from .store import audit_spool
        drained, _broken = audit_spool.drain_service_spool()
        return drained
    except Exception as exc:  # noqa: BLE001
        log.warning("The service audit spool could not be drained: %s", exc)
        return 0


def _check_admin_sign_in_at_start() -> None:
    """At service start, the state check behind `enterprise.admin_login_lost` (also run by every maintenance pass):
    the accounts are the helper role's, so the kit server asks the root helper (op `enterprise_admin_sign_in_check`).
    Never raises: the next maintenance pass checks again."""
    if demo.is_on():
        return
    try:
        if _root():
            users.check_admin_sign_in("service_start")
        else:
            from .auth import helper_client

            helper_client.call("enterprise_admin_sign_in_check")
    except Exception as exc:  # noqa: BLE001
        log.warning("The administrator sign-in check at start could not run: %s", exc)


def _loop(interval_s: float) -> None:
    _check_admin_sign_in_at_start()
    while not _STOP_EVENT.is_set():
        try:
            run_once()
        except Exception:  # noqa: BLE001
            log.exception("Enterprise scheduler tick failed")
        if _STOP_EVENT.wait(interval_s):
            break


def start(interval_s: float = 3600.0) -> None:
    """Start the enterprise background scheduler thread if not already running (and the SIEM forwarder)."""
    global _THREAD
    siem.start()
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return
        _STOP_EVENT.clear()
        _THREAD = threading.Thread(
            target=_loop,
            args=(max(1.0, float(interval_s)),),
            name="spoolwarden-ent-sched",
            daemon=True,
        )
        _THREAD.start()


def stop(timeout: float = 5.0) -> None:
    """Signal the enterprise background scheduler thread to stop and wait for exit."""
    global _THREAD
    siem.stop(timeout)
    with _LOCK:
        _STOP_EVENT.set()
        thread = _THREAD
        _THREAD = None
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
