"""Periodic enterprise background scheduler (cert expiry alerts, ACME renewal, LDAP sync)."""
from __future__ import annotations

import json
import logging
import os
import socket
import threading
from datetime import datetime, timezone
from typing import Any

from .. import demo, event_sink
from . import acme_client, certs, ldap_auth, policy, rbac, secrets_store, sessions, siem, users

log = logging.getLogger("filament_kit.enterprise.scheduler")

_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_THREAD: threading.Thread | None = None

_DEDUP_LOCK = threading.Lock()
_SENT_CERT_ALERTS: set[tuple[str, int]] = set()

# A pass may remove at most this share of the directory accounts it checked (at least one) for "entry gone" answers: a
# directory that suddenly hides most entries (the bind account lost read rights, a wrong base DN) stops the removals of
# the pass instead (X-e-02, F-070), until an administrator confirms the exact snapshot (`enterprise ldap-sync --confirm`,
# or the setup page). Accounts the directory itself marks disabled are always disabled: that answer is authoritative.
LDAP_SYNC_MAX_DISABLE_SHARE = 0.25
LDAP_SYNC_SNAPSHOT_NOTE = "ldap_sync_pending_gone"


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
    sock_path = os.environ.get("FK_SETUP_SOCKET", "/run/filament-kit-setup/setup.sock")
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
    from .. import setup_helper
    setup_helper.store_reply_events(reply)          # Enterprise-OFF path: helper cannot write /var/lib/filament-kit/events/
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
    """Persist the stopped pass's `gone` user IDs in `ops.note` so `--confirm` only confirms that snapshot (F-070).
    In the caller's `tx` (a pass the Hub page started with the setup code), a failure is raised, not swallowed."""
    payload = ",".join(sorted(gone_ids))
    if tx is not None:
        from .store.repos import ops as ops_repo

        ops_repo.note_set(tx, LDAP_SYNC_SNAPSHOT_NOTE, payload)
        return
    try:
        from . import store
        from .store.repos import ops as ops_repo

        with store.get("service").write.task("maintenance") as wtx:
            ops_repo.note_set(wtx, LDAP_SYNC_SNAPSHOT_NOTE, payload)
    except Exception:  # noqa: BLE001
        log.debug("Could not store LDAP sync pending snapshot note", exc_info=True)


def _load_gone_snapshot(*, tx: Any = None) -> set[str] | None:
    """Return the saved snapshot of `gone` user IDs from the last stopped pass, or None if none is pending."""
    try:
        from . import store
        from .store.repos import ops as ops_repo

        if tx is not None:
            row = ops_repo.note_get(tx, LDAP_SYNC_SNAPSHOT_NOTE)
        elif hasattr(os, "geteuid") and os.geteuid() == 0:
            with store.get("helper").read.helper() as rtx:
                row = ops_repo.note_get(rtx, LDAP_SYNC_SNAPSHOT_NOTE)
        else:
            with store.get("service").read.task("status") as rtx:
                row = ops_repo.note_get(rtx, LDAP_SYNC_SNAPSHOT_NOTE)
        if row is None or not str(row[1] or "").strip():
            return None
        return {tok.strip() for tok in str(row[1]).split(",") if tok.strip()}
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


def _sync_ldap_users(pol: dict) -> int:
    """The scheduled pass (on while ldap_sso is on and sync_interval_s > 0); returns the count of accounts checked."""
    ldap_cfg = pol.get("ldap") or {}
    try:
        sync_interval_s = int(ldap_cfg.get("sync_interval_s") or 0)
    except (TypeError, ValueError):
        sync_interval_s = 0
    if sync_interval_s <= 0:
        return 0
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


def _root() -> bool:
    from .auth import helper_client

    return helper_client.root_process()


def _ldap_accounts() -> list[dict]:
    """The LDAP accounts a pass checks. Root (the CLI) reads them itself; the kit server has the helper read them
    (`enterprise_ldap_sync_op`): account rows are the helper role's (design 4.2)."""
    if _root():
        return [u for u in users.list_users() if u.get("source") == "ldap"]
    from .auth import helper_client

    return list(helper_client.call("enterprise_ldap_sync_op", {"action": "accounts"}).get("accounts") or [])


def _deactivate(user_id: str) -> None:
    if _root():
        users.update_user(user_id, active=False, disabled_by="ldap_sync", deprovision=True)
        return
    from .auth import helper_client

    helper_client.call("enterprise_ldap_sync_op", {"action": "deactivate", "user_id": user_id})


def _set_role(user_id: str, role: str) -> None:
    if _root():
        users.update_user(user_id, role=role)
        return
    from .auth import helper_client

    helper_client.call("enterprise_ldap_sync_op", {"action": "role", "user_id": user_id, "role": role})


def ldap_sync_check(pol: dict) -> list[tuple[dict, dict | None]] | None:
    """The directory half of a pass: each active directory account with the directory's answer (None: entry gone).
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
    for user in _ldap_accounts():
        if user.get("source") != "ldap" or not user.get("active"):
            continue
        user_dn = users.ldap_dn(user, server)
        if user_dn is None:
            log.warning("Scheduled LDAP sync: %s belongs to another directory; not checked", user.get("username"))
            _sync_event(user, "ldap_sync_other_directory")
            continue
        try:
            status = ldap_auth.sync_user_status(
                user["username"],
                ldap_cfg,
                bind_pw=bind_pw,
                ca_pem=ca_pem,
                user_dn=user_dn,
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
        "stopped": False,
        "removed": 0,
        "gone_ids": [],
    }
    if checked is None:
        return out

    # the snapshot note: in `tx` when one is given, else as the scheduler and the command line always did
    def _save(ids: list[str]) -> None:
        _save_gone_snapshot(ids, tx=tx) if tx is not None else _save_gone_snapshot(ids)

    def _load() -> set[str] | None:
        return _load_gone_snapshot(tx=tx) if tx is not None else _load_gone_snapshot()

    def _clear() -> None:
        _save([])

    gone = [u for u, status in checked if status is None]
    gone_ids = sorted(str(u["id"]) for u in gone)
    out.update(
        checked=len(checked),
        gone=len(gone),
        gone_ids=gone_ids,
        disabled=sum(1 for _u, status in checked if status is not None and not status.get("active", False)),
    )
    allowed = max(1, int(LDAP_SYNC_MAX_DISABLE_SHARE * len(checked)))
    over_share = len(gone) > allowed
    stopped = False
    action: str | None = None

    if over_share:
        if not confirm:
            stopped = True
            _save(gone_ids)
            log.warning(
                "LDAP sync: %d of %d entries are gone (more than %d); no account removed until confirmed",
                len(gone),
                len(checked),
                allowed,
            )
            action = f"sync_stopped:{len(gone)}/{len(checked)}"
        else:
            # F-070 snapshot confirm: verify no unexpected additional users vanished since the stopped pass.
            snapshot = (
                {str(uid) for uid in expected_gone}
                if expected_gone is not None
                else _load()
            )
            if snapshot is None:
                # nothing stored (or unreadable) to compare with: stop, never remove without comparison; this
                # pass's answers become the snapshot a later confirm is checked against
                stopped = True
                _save(gone_ids)
                log.warning("LDAP sync confirm refused: no stopped pass is on record to compare with")
                action = f"sync_stopped_no_snapshot:{len(gone)}/{len(checked)}"
            elif set(gone_ids) - snapshot:
                stopped = True
                _save(gone_ids)
                log.warning(
                    "LDAP sync confirm refused: %d unexpected additional account(s) disappeared since snapshot",
                    len(set(gone_ids) - snapshot),
                )
                action = f"sync_stopped_snapshot_mismatch:{len(gone)}/{len(checked)}"
            else:
                _clear()
                action = f"sync_confirmed:{len(gone)}/{len(checked)}"
    else:
        _clear()

    out["stopped"] = stopped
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
            sessions.revoke_user_sessions(user_id)
            return
        if spoilt:
            raise RuntimeError("the transaction already failed; sessions not revoked in it")
        try:
            sessions.revoke_user_sessions(user_id, tx=tx)
        except Exception as exc:  # noqa: BLE001
            spoilt.append(exc)
            raise

    for user, status in checked:
        try:
            if status is None or not status.get("active", False):
                if status is None and stopped:
                    continue            # "entry gone" answers of a doubtful pass wait for snapshot confirmation
                if status is None:
                    out["removed"] += 1
                try:
                    _deactivate(user["id"])
                except Exception as exc:  # noqa: BLE001 - sessions are revoked whatever happened
                    log.warning("Could not mark LDAP user %s inactive (%s); revoking sessions anyway", user.get("username"), exc)
                    event_sink.emit(
                        "enterprise.user_changed",
                        {"type": "hub", "id": user.get("username") or user["id"]},
                        {"target": user.get("username") or user["id"], "action": "ldap_sync_disable_failed", "role": ""},
                    )
                _revoke(user["id"])
            else:
                new_role = status.get("role")
                if new_role and new_role != user.get("role") and rbac.is_admin_role(new_role):
                    log.warning(
                        "Scheduled LDAP sync refused admin-class role %s for %s; role kept",
                        new_role,
                        user.get("username"),
                    )
                    event_sink.emit(
                        "enterprise.user_changed",
                        {"type": "hub", "id": user.get("username") or user["id"]},
                        {"target": user.get("username") or user["id"], "action": "ldap_sync_admin_refused", "role": new_role},
                    )
                elif new_role and new_role != user.get("role") and rbac.is_admin_role(user.get("role") or ""):
                    log.info("Scheduled LDAP sync keeps the Hub-given role of %s", user.get("username"))
                elif new_role and new_role != user.get("role"):
                    try:
                        _set_role(user["id"], new_role)
                    except Exception as exc:  # noqa: BLE001
                        log.warning(
                            "Could not update LDAP user %s role to %s (%s); revoking sessions anyway",
                            user.get("username"),
                            new_role,
                            exc,
                        )
                        _revoke(user["id"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Scheduled LDAP sync failed for %s: %s", user.get("username"), exc)
            if tx is not None:
                _sync_event(user, "ldap_sync_apply_failed")
    if spoilt:
        raise spoilt[0]
    return out


def run_once() -> dict:
    """Execute one enterprise scheduler pass (cert expiry, ACME renewal, LDAP sync)."""
    if demo.is_on():
        return {"skipped": "demo"}
    pol = policy.load_policy()
    cert_alert = _check_cert_expiry()
    acme_renewed = _check_acme_renewal(pol)
    ldap_synced = _sync_ldap_users(pol)
    return {
        "cert_alert": cert_alert,
        "acme_renewed": acme_renewed,
        "ldap_synced": ldap_synced,
    }


def _loop(interval_s: float) -> None:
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
