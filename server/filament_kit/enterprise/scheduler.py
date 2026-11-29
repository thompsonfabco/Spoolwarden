"""Periodic enterprise background scheduler (cert expiry alerts, ACME renewal, LDAP sync)."""
from __future__ import annotations

import json
import logging
import os
import socket
import threading
from datetime import datetime, timezone

from .. import demo, event_sink
from . import acme_client, certs, ldap_auth, policy, rbac, secrets_store, sessions, siem, users

log = logging.getLogger("filament_kit.enterprise.scheduler")

_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_THREAD: threading.Thread | None = None

_DEDUP_LOCK = threading.Lock()
_SENT_CERT_ALERTS: set[tuple[str, int]] = set()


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
        # Prune stale days so the set stays bounded across long uptimes.
        for key in list(_SENT_CERT_ALERTS):
            if key[0] != today:
                _SENT_CERT_ALERTS.discard(key)
        if dedup_key in _SENT_CERT_ALERTS:
            return None

    # the shape event_kinds.py gives cert.expiring; the day counts as sent only once the event is written
    data = {"subject": alert.get("subject") or "", "expires": alert.get("not_after") or "",
            "days_left": alert.get("days_left")}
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
    """One request to the root setup helper over its Unix socket; None when there is no helper (tests, a dev PC)."""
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
    setup_helper.store_reply_events(reply)          # cert.changed: the helper cannot write the event store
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
        ca_pem = users.get_secret("ca_bundle") or ""
        csr_reply = _ask_helper({"op": "acme_csr"})
        if csr_reply is None:
            res = acme_client.renew_if_needed(acme_cfg, ca_pem=ca_pem, install=False)
            if isinstance(res, dict) and res.get("cert_pem") and res.get("key_pem"):
                certs.cert_upload(res["cert_pem"], key_pem=res["key_pem"])
            return res is not None
        if not csr_reply.get("ok"):
            log.warning("Scheduled ACME renewal: the helper made no CSR: %s", csr_reply.get("error") or csr_reply.get("status"))
            return False
        res = acme_client.renew_if_needed(acme_cfg, ca_pem=ca_pem, install=False, csr_pem=str(csr_reply.get("csr") or ""))
        if not isinstance(res, dict) or not res.get("cert_pem"):
            return False
        reply = _ask_helper({"op": "acme_install", "cert": res["cert_pem"]})
        if reply is None or not reply.get("ok"):
            log.warning("Scheduled ACME renewal helper install failed: %s", (reply or {}).get("error") or (reply or {}).get("status"))
            return False
        return True
    except OSError as exc:
        log.warning("Scheduled ACME renewal skipped (read-only/permission error: %s)", exc)
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("Scheduled ACME renewal failed: %s", exc)
        return False


# A pass may remove at most this share of the directory accounts it checked (at least one) for "entry gone" answers: a
# directory that suddenly hides most entries (the bind account lost read rights, a wrong base DN) stops the removals of
# the pass instead (X-e-02, F-070), until an administrator confirms them (`enterprise ldap-sync --confirm`, or the
# setup page). Accounts the directory itself marks disabled are always disabled: that answer is authoritative.
LDAP_SYNC_MAX_DISABLE_SHARE = 0.25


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


def ldap_sync_pass(pol: dict, *, confirm: bool = False) -> dict:
    """One LDAP sync pass over the active directory accounts; `confirm` is an administrator's word that the removals
    of a pass the share guard would stop are real (the leavers really left). Returns
    {"checked", "gone", "disabled", "stopped", "removed"}: removed = accounts disabled because their entry is gone."""
    toggles = pol.get("toggles") or {}
    ldap_cfg = pol.get("ldap") or {}
    out = {"checked": 0, "gone": 0, "disabled": 0, "stopped": False, "removed": 0}
    if not toggles.get("ldap_sso"):
        return out

    bind_pw = users.get_secret("ldap_bind_pw") or ""
    ca_pem = users.get_secret("ca_bundle") or ""
    server = ldap_auth.server_identity(ldap_cfg)
    checked: list[tuple[dict, dict | None]] = []
    for user in users.list_users():
        if user.get("source") != "ldap" or not user.get("active"):
            continue
        # The DN stored at sign-in ("" for a SCIM-provisioned record that holds another externalId); None when the
        # account belongs to another directory, which this one can neither confirm nor remove: said every pass, so
        # a renamed server is seen (claim the accounts with `enterprise ldap-claim`).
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
        except Exception as exc:  # noqa: BLE001 - a failed check keeps the account as it is
            log.warning("Scheduled LDAP sync could not check %s (%s); account kept", user.get("username"), exc)
            _sync_event(user, "ldap_sync_failed")
            continue
        checked.append((user, status))

    gone = [u for u, status in checked if status is None]
    out.update(checked=len(checked), gone=len(gone),
               disabled=sum(1 for _u, status in checked if status is not None and not status.get("active", False)))
    allowed = max(1, int(LDAP_SYNC_MAX_DISABLE_SHARE * len(checked)))
    stopped = len(gone) > allowed and not confirm
    out["stopped"] = stopped
    action = None
    if stopped:
        log.warning("LDAP sync: %d of %d entries are gone (more than %d); no account removed until confirmed",
                    len(gone), len(checked), allowed)
        action = f"sync_stopped:{len(gone)}/{len(checked)}"
    elif confirm and len(gone) > allowed:
        action = f"sync_confirmed:{len(gone)}/{len(checked)}"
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

    for user, status in checked:
        try:
            if status is None or not status.get("active", False):
                if status is None and stopped:
                    continue            # "entry gone" answers of a doubtful pass wait for the confirmation
                if status is None:
                    out["removed"] += 1
                try:
                    users.update_user(user["id"], active=False, disabled_by="ldap_sync", deprovision=True)
                except Exception as exc:  # noqa: BLE001 - the sessions are revoked whatever happened
                    log.warning("Could not mark LDAP user %s inactive (%s); revoking sessions anyway", user.get("username"), exc)
                    event_sink.emit(
                        "enterprise.user_changed",
                        {"type": "hub", "id": user.get("username") or user["id"]},
                        {"target": user.get("username") or user["id"], "action": "ldap_sync_disable_failed", "role": ""},
                    )
                sessions.revoke_user_sessions(user["id"])
            else:
                new_role = status.get("role")
                if new_role and new_role != user.get("role") and rbac.is_admin_role(new_role):
                    # A directory group never grants an admin-class role; the current role is kept.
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
                    # An admin-class role given on the Hub is only taken away on the Hub (as at SSO sign-in).
                    log.info("Scheduled LDAP sync keeps the Hub-given role of %s", user.get("username"))
                elif new_role and new_role != user.get("role"):
                    try:
                        users.update_user(user["id"], role=new_role)
                    except OSError as exc:
                        log.warning(
                            "Could not update LDAP user %s role to %s (%s); revoking sessions anyway",
                            user.get("username"),
                            new_role,
                            exc,
                        )
                        sessions.revoke_user_sessions(user["id"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Scheduled LDAP sync failed for %s: %s", user.get("username"), exc)
    return out


def run_once() -> dict:
    """Execute one enterprise scheduler pass (cert expiry, ACME renewal, LDAP sync)."""
    if demo.is_on():
        return {"skipped": "demo"}
    pol = policy.load_policy()
    try:
        users.migrate_federated_ids()
    except Exception as exc:  # noqa: BLE001
        log.warning("Federated account id migration failed: %s", exc)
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
