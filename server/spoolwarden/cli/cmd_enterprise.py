"""Enterprise CLI commands (multi-user logins, break-glass, MFA, keys, LDAP, DB)."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time

from .. import backup, backup_crypt, backup_io as bio, config, datastore_mode, datastore_status, demo, enterprise_removal, hostlayout, modules, output, safe_fs
from . import context, enterprise_ops
from .common import _err_line
from .enterprise_ops import (
    _enterprise_audit,
    _enterprise_create_admin,
    _enterprise_db_unavailable,
    _enterprise_devices,
    _enterprise_egress,
    _enterprise_key,
    _enterprise_module_off_refusal,
    _enterprise_module_on,
    _enterprise_off_refusal,
    _enterprise_reset_password,
    _enterprise_status,
    _queue_enterprise_event,
)
from .registry import ArgSpec, CommandSpec, add_yes_arg


def _disable_login(args) -> int:
    from ..enterprise import db_cli

    if not db_cli.recovery_applies():
        return _enterprise_off_refusal("disable")
    return db_cli.refuse_login_override(_err_line)


def _emergency_unlock(args, sessions, users) -> int:
    from ..enterprise import db_cli
    from ..enterprise.store.errors import StoreUnavailable

    if not db_cli.recovery_applies():
        return _enterprise_off_refusal("unlock")
    stop = context._confirm("Clear all lockouts and revoke active sessions? Sign-in stays unchanged.",
                            "emergency unlock", yes=getattr(args, "yes", False))
    if stop is not None:
        return stop
    try:
        sessions.revoke_all_sessions()
        sessions.clear_seals()
        users.clear_user_fails()
        sessions.clear_rate_limits()
    except StoreUnavailable as exc:
        _enterprise_audit("enterprise.break_glass", {"action": "emergency_unlock", "db_reachable": "false"})
        return _enterprise_db_unavailable(exc)
    _enterprise_audit("enterprise.break_glass", {"action": "emergency_unlock", "db_reachable": "true"})
    _enterprise_audit("enterprise.session_revoked", {"target": "all", "reason": "emergency_unlock"})
    hint = "To reset a local password, run sudo spoolwarden enterprise reset-password <username>"
    output.emit({"unlocked": True, "break_glass": False, "db_reachable": True, "message": hint})
    output.result("Sessions revoked and lockouts cleared. Sign-in is unchanged.")
    output.out(hint)
    return 0


def _enable_local_accounts(args, policy) -> int:
    from ..enterprise.store import get as get_store
    from ..enterprise.store.repos import policy as policy_repo

    stop = context._confirm("Turn local account sign-in back on, so a local administrator can sign in?", "turning local accounts on", yes=getattr(args, "yes", False))
    if stop is not None:
        return stop
    try:
        with get_store("helper").write.helper() as tx:
            policy_repo.lock_saves(tx)       # before the read this save builds on (RTA-X0009)
            pol = policy.load_policy(tx=tx, apply_break_glass=False)
            pol["toggles"]["local_accounts"] = True
            saved = policy.save_policy(pol, tx=tx)
            _queue_enterprise_event(tx, "enterprise.policy_changed", {"setting": "local_accounts", "state": "on"})
    except policy.PolicyError as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    policy.remember_network_policy(saved)
    output.emit({"local_accounts": True})
    output.result("Local account sign-in is on again.")
    return 0


def _reset_mfa(args, sessions, users) -> int:
    from ..enterprise import root_mfa
    from ..enterprise.store import get as get_store
    from ..enterprise.store.repos import sessions as sessions_repo

    target = users.get_by_username(args.username)
    if target is None:
        _err_line(f"User {args.username!r} not found; nothing was changed")
        return 1
    try:
        with get_store("helper").write.helper() as tx:
            root_mfa.clear(target["id"], tx=tx)
            sessions.clear_seals(target["id"], tx=tx)
            sessions_repo.delete_user_sessions(tx, target["id"])
            _queue_enterprise_event(tx, "enterprise.user_changed", {"target": args.username, "action": "mfa_reset"})
    except (users.UserError, ValueError, KeyError, OSError) as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    output.emit({"username": args.username, "mfa_reset": True})
    output.result(f"MFA reset for {args.username!r}.")
    return 0


def _mfa_enrol_code(args, users) -> int:
    from ..enterprise import mfa, root_mfa

    target = users.get_by_username(args.username)
    if target is None:
        _err_line(f"User {args.username!r} not found; nothing was changed")
        return 1
    try:
        if (target.get("source") or "local") != "local":
            raise users.UserError("MFA of an SSO account is handled by its identity provider")
        code, expires_at = root_mfa.issue_enrol_code(target["id"])
    except (users.UserError, ValueError, KeyError, root_mfa.RootMfaError) as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    _enterprise_audit("enterprise.user_changed", {"target": target["username"], "action": "mfa_enrol_code_issued", "role": target.get("role", "")})
    minutes = mfa.ENROL_CODE_TTL_S // 60
    output.emit({"username": args.username, "enrol_code": code, "expires_at": int(expires_at)})
    output.out(f"MFA enrolment code for {args.username!r}: {code}")
    output.result(f"Single use, valid for {minutes} minutes; typed when enrolling an authenticator.")
    return 0


def _restart_web_for_its_key() -> bool:
    """The web unit reads its key when it starts, so a new master key reaches it with a restart. True when that
    restart had not finished within the wait."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or not shutil.which("systemctl"):
        return False
    try:
        subprocess.run(["systemctl", "try-restart", "filament-kit-web.service"], check=True,
                       timeout=hostlayout.UNIT_START_TIMEOUT_S)
    except subprocess.TimeoutExpired:       # systemd goes on with it
        output.error(hostlayout.still_starting(hostlayout.WEB_UNIT))
        return True
    except (OSError, subprocess.SubprocessError):
        if os.path.exists(f"{hostlayout.SYSTEMD_DIR}/{hostlayout.WEB_UNIT}"):     # else: no web feature, no unit
            _err_line("Restart filament-kit-web.service so that it gets its new key.")
    return False


def _rotate_master_key(args, users) -> int:
    from ..enterprise import secrets_store
    from ..enterprise.store import get as get_store

    stop = context._confirm("Rotate the enterprise secrets master key?", "rotating the master key", yes=getattr(args, "yes", False))
    if stop is not None:
        return stop
    committed = False
    try:
        if secrets_store.key_unusable():
            secrets_store.check_may_make_key()      # names the way on
        # a rotation that was cut off is ended first, on its own: inside the next transaction it would wait for it
        secrets_store.finish_key_rotation(committed=False)
        secrets_store.check_may_make_key()
        try:
            with get_store("helper").write.helper() as tx:
                count = users.rotate_secrets_master_key(tx=tx)
                _queue_enterprise_event(tx, "enterprise.policy_changed", {"setting": "master_key", "state": "rotated"})
            committed = True
        finally:
            secrets_store.finish_key_rotation(committed=committed)
    except secrets_store.SecretsError as e:
        _err_line(f"{e}; the key was not rotated. See: sudo spoolwarden status")
        return output.FAILED
    late = _restart_web_for_its_key()
    output.emit({"rotated": True, "secrets_count": count})
    output.result(f"Enterprise secrets master key rotated ({count} secret(s) re-encrypted).")
    return output.FAILED if late else 0


def _clear_allowlist(args, policy) -> int:
    from ..enterprise.store import get as get_store
    from ..enterprise.store.repos import policy as policy_repo

    stop = context._confirm("Clear the enterprise admin IP allowlist?", "clearing the admin allowlist", yes=getattr(args, "yes", False))
    if stop is not None:
        return stop
    try:
        with get_store("helper").write.helper() as tx:
            policy_repo.lock_saves(tx)       # before the read this save builds on (RTA-X0009)
            pol = policy.load_policy(tx=tx, apply_break_glass=False)
            was = list(pol.setdefault("network", {}).get("admin_allowlist") or [])
            pol["network"]["admin_allowlist"] = []
            saved = policy.save_policy(pol, tx=tx)
            _queue_enterprise_event(tx, "enterprise.policy_changed", {"setting": "admin_allowlist", "state": "cleared", "changes": f"network.admin_allowlist: {json.dumps(was)} -> []"})
    except policy.PolicyError as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    policy.remember_network_policy(saved)
    output.emit({"admin_allowlist": []})
    output.result("Enterprise admin IP allowlist cleared.")
    return 0


def _ldap_sync(args, policy) -> int:
    from ..enterprise import scheduler

    if getattr(args, "scheduled", False):
        try:
            if not datastore_mode.postgres_bound() and "enterprise" not in modules.enabled(config.load()):
                return 0
            checked = scheduler._sync_ldap_users(policy.load_policy())
        except Exception as exc:    # noqa: BLE001 - only an older schema is taken up: an update is between its steps
            if not _schema_behind(exc):
                raise
            output.result("LDAP sync: not run, the database is waiting for the update to finish.")
            return 0
        output.emit({"checked": checked})
        return 0
    if not _enterprise_module_on():
        return _enterprise_module_off_refusal()
    confirm = bool(getattr(args, "confirm", False))
    if confirm:
        stop = context._confirm("Apply the removals of the LDAP sync even if many directory entries look gone?", "confirming the LDAP sync", yes=getattr(args, "yes", False))
        if stop is not None:
            return stop
    res = scheduler.ldap_sync_pass(policy.load_policy(), confirm=confirm)
    _enterprise_audit("enterprise.sso_changed", {"provider": "ldap", "action": f"{'sync_confirmed' if confirm else 'sync_run'}:{res['gone']}/{res['checked']}"})
    output.emit(res)
    if res["stopped"]:
        output.result(
            f"LDAP sync: {res['gone']} gone, {res['disabled']} disabled by the directory and "
            f"{res['role_changes']} role changes of {res['checked']} accounts; "
            f"{len(res['held_ids'])} of these changes are more than the guard allows and were not made. Check the directory, then run with --confirm."
        )
    else:
        output.result(f"LDAP sync: {res['checked']} checked, {res['removed']} removed, {res['disabled']} disabled by the directory.")
    return 0


def _schema_behind(exc: BaseException) -> bool:
    """Whether `exc`, or what it was raised from, says the database's schema is older than this program needs."""
    while exc is not None:
        actual, required = getattr(exc, "actual", None), getattr(exc, "required", None)    # the two schema versions
        if actual is not None and required is not None and actual < required:
            return True
        exc = exc.__cause__
    return False


def _ldap_claim(args, users) -> int:
    from ..enterprise.store import admin_ops

    stop = context._confirm(f"Re-key the LDAP accounts of {args.old_host} to the directory configured now?", "claiming the LDAP accounts", yes=getattr(args, "yes", False))
    if stop is not None:
        return stop
    uid = str(getattr(os, "getuid", lambda: "")())
    actor = {"type": "cli", "id": os.environ.get("SUDO_UID") or uid, "name": os.environ.get("SUDO_USER") or uid}
    try:
        claimed = admin_ops.claim_ldap_accounts(args.old_host, actor=actor)
    except (admin_ops.AdminOpError, users.UserError) as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    output.emit({"claimed": [u["username"] for u in claimed], "claimed_ids": [u["id"] for u in claimed]})
    output.result(f"Claimed {len(claimed)} LDAP account(s) for the configured directory.")
    return 0


def _setup_code_fallback(args, policy) -> int:
    from ..enterprise import db_cli

    if args.state == "on":
        if not db_cli.recovery_applies():
            return _enterprise_module_off_refusal()
        return db_cli.refuse_login_override(_err_line)
    policy.set_setup_code_fallback_break_glass(False)
    _enterprise_audit("enterprise.setup_code_fallback", {"state": "off"})
    output.emit({"setup_code_fallback": False})
    output.result("Setup code fallback off.")
    return 0


def _revoke_all_sessions(args, sessions) -> int:
    from ..enterprise.store import get as get_store

    stop = context._confirm("Revoke all active enterprise sessions?", "revoking all sessions", yes=getattr(args, "yes", False))
    if stop is not None:
        return stop
    with get_store("helper").write.helper() as tx:
        count = sessions.revoke_all_sessions(tx=tx)
        sessions.clear_seals(tx=tx)
        _queue_enterprise_event(tx, "enterprise.session_revoked", {"target": "all", "reason": "cli"})
    output.emit({"revoked": count})
    output.result(f"Revoked {count} active session(s).")
    return 0


def _passkey_ts(val) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(val)


def _passkey_list(args, users) -> int:
    from ..enterprise.store import get as get_store
    from ..enterprise.store.repos import credentials as cred_repo

    target = users.get_by_username(args.username)
    if target is None:
        _err_line(f"User {args.username!r} not found")
        return 1
    if (target.get("source") or "local") != "local":
        _err_line(f"Passkeys are only supported for local accounts (user {args.username!r} is {target.get('source')!r})")
        return 1
    with get_store("helper").read.helper() as rtx:
        rows = cred_repo.list_webauthn_credentials(rtx, target["id"], active_only=True)
    items = [
        {
            "id": w.credential_id,
            "name": w.name,
            "rp_id": w.rp_id,
            "created_at": _passkey_ts(w.created_at),
            "last_used_at": _passkey_ts(w.last_used_at),
            "backup_eligible": bool(w.backup_eligible),
        }
        for w in rows
    ]
    output.emit({"username": args.username, "passkeys": items})
    if not items:
        output.result(f"No active passkeys for {args.username!r}.")
        return 0
    for item in items:
        synced = "synced" if item["backup_eligible"] else "device-bound"
        last = item["last_used_at"] or "never"
        output.out(f"  {item['id']}  {item['name'] or '(unnamed)'}  rp_id={item['rp_id']}  {synced}  last_used={last}")
    output.result(f"{len(items)} active passkey(s) for {args.username!r}.")
    return 0


def _passkey_remove(args, sessions, users) -> int:
    from ..enterprise.store import get as get_store
    from ..enterprise.store.repos import credentials as cred_repo
    from ..enterprise.store.repos import sessions as sessions_repo

    target = users.get_by_username(args.username)
    if target is None:
        _err_line(f"User {args.username!r} not found; nothing was changed")
        return 1
    if (target.get("source") or "local") != "local":
        _err_line(f"Passkeys are only supported for local accounts (user {args.username!r} is {target.get('source')!r}); nothing was changed")
        return 1
    uid = target["id"]
    with get_store("helper").write.helper() as tx:
        wa_rows = cred_repo.list_webauthn_credentials(tx, uid, active_only=True)
        match = next((w for w in wa_rows if w.credential_id == args.credential_id), None)
        if match is None:
            _err_line(f"Passkey {args.credential_id!r} not found for {args.username!r}; nothing was changed")
            return 1
        active_creds = cred_repo.list_meta(tx, uid, state="active")
        remaining_second = [
            c for c in active_creds
            if c.type not in ("password", "recovery_codes") and c.id != args.credential_id
        ]
        orphan_codes = [] if remaining_second else [c.id for c in active_creds if c.type == "recovery_codes"]
        revoked = cred_repo.revoke_credential(tx, uid, args.credential_id)
        if revoked:
            for code_id in orphan_codes:
                cred_repo.revoke_credential(tx, uid, code_id)
            sessions.clear_seals(uid, tx=tx)
            sessions_repo.delete_user_sessions(tx, uid)
            tx.event(
                "auth.factor_revoked",
                {"type": "hub", "id": uid, "name": target["username"]},
                enterprise_ops._cli_enterprise_actor(),
                {
                    "target": target["username"],
                    "credential_id": args.credential_id,
                    "type": "webauthn",
                    "actor": "cli",
                    "reason": "cli_remove",
                },
                has_state_change=True,
            )
            _queue_enterprise_event(tx, "enterprise.user_changed", {"target": target["username"], "action": "passkey_removed"})
    output.emit({"username": args.username, "credential_id": args.credential_id, "removed": bool(revoked)})
    output.result(f"Removed passkey {args.credential_id!r} for {args.username!r}.")
    return 0


def _cmd_passkey(args, action: str) -> int:
    from ..enterprise import sessions, users

    if not context._is_root():
        return output.need_sudo(context._sudo_command(f"sudo spoolwarden enterprise passkey {action}"))
    with demo.real_paths():
        try:
            if action == "list":
                return _passkey_list(args, users)
            return _passkey_remove(args, sessions, users)
        except Exception as exc:  # noqa: BLE001
            try:
                from ..enterprise.store.errors import StoreUnavailable
            except ImportError:
                raise exc from None
            if isinstance(exc, StoreUnavailable):
                return _enterprise_db_unavailable(exc)
            raise


def _remove_journal_path() -> Path:
    """Path of the durable removal journal beside the datastore-mode record."""
    return datastore_mode.record_path().parent / _REMOVE_JOURNAL_NAME


def _write_remove_journal(data: dict[str, str]) -> Path:
    """Atomically persist the Enterprise removal journal."""
    return enterprise_removal.write(_remove_journal_path(), data)


def _clear_remove_journal() -> None:
    """Remove the completed removal journal; one that stays is said."""
    journal = _remove_journal_path()
    why = enterprise_removal.clear(journal)
    if why:
        _err_line(f"Note: {enterprise_removal.stays(journal, why)}.")


def _stop_and_disable_enterprise_units(run=None) -> list[str]:
    """Stop and disable the Enterprise timer units; returns any errors encountered."""
    runner = run or (lambda cmd: subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False))
    errors: list[str] = []
    ent_mod = modules.MODULES.get("enterprise")
    units = ent_mod.units if ent_mod is not None else ()
    for unit in units:
        if not shutil.which("systemctl") and run is None:
            continue
        res = runner(["systemctl", "disable", "--now", unit])
        if res.returncode not in (0, 5):
            errors.append(f"{unit}: {(res.stderr or res.stdout or '').strip() or f'exit {res.returncode}'}")
    return errors


def _verify_encrypted_db_backup(backup_path: Path, password: str) -> str:
    """Decrypt and verify an encrypted backup archive, requiring an Enterprise database dump.

    Returns the SHA-256 hex digest of the encrypted backup file.
    """
    if not backup_path.name.endswith(".enc"):
        raise backup.BackupError("the backup for Enterprise removal must be encrypted (.zip.enc)")
    with bio.scratch_dir(backup_path.parent, ".ent-remove-verify-") as scratch:
        plain = scratch / "plain.zip"
        try:
            bio.decrypt_file(backup_path, plain, password)
        except backup_crypt.WrongPasswordOrDamaged as exc:
            raise backup.BackupError(f"backup decryption verification failed ({exc})") from None
        manifest = backup.verify(plain, with_host_files=True)
        if manifest.enterprise_db is None:
            raise backup.BackupError("the verified backup does not include the Enterprise database dump")
    return bio.sha256_file(backup_path)


def _removed_copy_path(backups_dir: Path, removal_id: str) -> Path:
    """The name in `backups_dir` for the moved `database.xml`."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    return backups_dir / f"{_REMOVE_BACKUP_NAME_PREFIX}{stamp}-{removal_id}.xml"


def _move_database_xml(src: Path, dest: Path, expected_sha256: str) -> Path:
    """Copy `database.xml` safely to `dest`, verify its digest, then remove `src`."""
    data = bio.read_bytes(src, _REMOVE_MAX_CONFIG_BYTES + 1)
    if len(data) > _REMOVE_MAX_CONFIG_BYTES:
        raise OSError("database.xml exceeds maximum expected size")
    import hashlib
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise OSError("database.xml changed before it could be moved")
    bio.write_file(dest, data, 0o600, owner_root=True)
    if bio.sha256_file(dest) != expected_sha256:
        bio.unlink(dest)
        raise OSError("copied database.xml digest did not match the original")
    src.unlink()
    if hasattr(safe_fs, "fsync_dir"):
        try:
            safe_fs.fsync_dir(src.parent)
        except OSError:
            pass
    return dest


def _remove_enterprise_refusal(code: str, message: str) -> int:
    output.emit({"ok": False, "error": code, "message": message})
    _err_line(message)
    return 1


def _remove_enterprise_check_eligible() -> tuple[datastore_mode.ModeState, Path, bytes] | int:
    """Validate that this Hub is an eligible saved-off LEGACY_SPLIT installation."""
    datastore_mode.forget_cache()
    state = datastore_mode.read_mode()
    if state.mode == datastore_mode.ENTERPRISE_PG:
        return _remove_enterprise_refusal("enterprise_pg_bound", _REMOVE_REVERSE_EXPORT_REF)
    if state.mode == datastore_mode.HOME:
        return _remove_enterprise_refusal(
            "not_split",
            "Enterprise is not installed as a split Hub (mode is HOME); nothing was changed.",
        )
    if state.mode != datastore_mode.LEGACY_SPLIT:
        reason = f" ({state.reason})" if state.reason else ""
        return _remove_enterprise_refusal(
            "invalid_mode",
            f"Cannot remove Enterprise while database mode is {state.mode}{reason}; nothing was changed.",
        )
    try:
        cfg = config.load()
    except (OSError, ValueError) as exc:
        return _remove_enterprise_refusal(
            "settings_unreadable",
            f"Hub settings cannot be read ({type(exc).__name__}); nothing was changed.",
        )
    if "enterprise" in modules.enabled(cfg):
        return _remove_enterprise_refusal(
            "enterprise_enabled",
            "Enterprise is still enabled in the Hub settings. Turn it off first, then run "
            "`sudo spoolwarden enterprise remove`; nothing was changed.",
        )
    try:
        seals = datastore_mode.find_seals()
    except OSError as exc:
        return _remove_enterprise_refusal(
            "seal_scan_failed",
            f"Could not scan for store seals ({exc.strerror or exc}); nothing was changed.",
        )
    if seals:
        return _remove_enterprise_refusal(
            "sealed_source",
            "Sealed stores were found on this Hub; Enterprise cannot be removed as a split installation. "
            "Use the reverse export and uninstall flow (section 5.6).",
        )
    from ..enterprise.store import cluster

    db_xml = cluster.database_xml_path()
    if not os.path.lexists(db_xml) or os.path.islink(db_xml) or not db_xml.is_file():
        return _remove_enterprise_refusal(
            "missing_database_xml",
            f"Enterprise database configuration ({db_xml}) is missing or not a plain file; nothing was changed.",
        )
    try:
        raw = bio.read_bytes(db_xml, _REMOVE_MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        return _remove_enterprise_refusal(
            "database_xml_unreadable",
            f"Enterprise database configuration ({db_xml}) cannot be read ({exc.strerror or exc}); nothing was changed.",
        )
    if len(raw) > _REMOVE_MAX_CONFIG_BYTES:
        return _remove_enterprise_refusal("invalid_database_xml", "Enterprise database configuration is unexpectedly large; nothing was changed.")
    return state, db_xml, raw


def _stop_started_cluster(started: bool, info) -> None:
    """Stop a cluster this command started, when it gives up before anything else is changed; the journal written for
    the start goes with it."""
    from ..enterprise.store import cluster

    if started and info is not None:
        try:
            cluster.stop_cluster(major=info.major)
        except Exception as exc:  # noqa: BLE001
            _err_line(f"The PostgreSQL cluster this command started could not be stopped ({type(exc).__name__}: {exc}).")
        else:
            _clear_remove_journal()


def _remove_enterprise_prepare_cluster(db_xml: Path, removal_id: str) -> tuple[object | None, bool] | int:
    """Ensure a stopped local Enterprise cluster is running and check for a cutover row."""
    from ..enterprise.store import cluster

    started = False
    info = None
    try:
        answer, _note = datastore_mode.probe_database(db_xml)
        # A row or an unreadable table is already final. Anything else from a local cluster is asked again once it runs.
        if answer not in (datastore_mode.DB_ROW, datastore_mode.DB_UNREADABLE):
            db_cfg = cluster.read_database_config(db_xml)
            if db_cfg is None or db_cfg.get("mode", "local") == "local":
                info = cluster.cluster_info()
                if info is not None and not info.running:
                    try:    # before the start: a stop from here on is seen, and the cluster stopped, at the next start
                        _write_remove_journal(_cluster_start_journal(db_xml, info.major, removal_id))
                    except OSError as exc:
                        return _remove_enterprise_refusal(
                            "journal_write_failed",
                            f"The removal journal could not be written ({exc}); nothing was changed.")
                    started = True    # a start that fails part way is stopped too
                    cluster.start_cluster(major=info.major)
                answer, _note = datastore_mode.probe_database(db_xml)
    except Exception as exc:  # noqa: BLE001
        _stop_started_cluster(started, info)
        return _remove_enterprise_refusal(
            "database_check_failed",
            f"The Enterprise database could not be checked ({type(exc).__name__}: {exc}); nothing was changed.",
        )
    except BaseException:
        _stop_started_cluster(started, info)
        raise
    if answer == datastore_mode.DB_NO_ROW:
        return info, started
    _stop_started_cluster(started, info)
    if answer == datastore_mode.DB_ROW:
        return _remove_enterprise_refusal("cutover_row", _REMOVE_REVERSE_EXPORT_REF)
    if answer == datastore_mode.DB_UNREADABLE:
        return _remove_enterprise_refusal(
            "cutover_unreadable",
            "Could not verify whether PostgreSQL contains a cutover row; nothing was changed.",
        )
    return _remove_enterprise_refusal(
        "database_no_answer",
        "PostgreSQL did not answer, so it is unknown whether Hub data is in use; nothing was changed. "
        "Start the database and run this command again.",
    )


def _cluster_start_journal(db_xml: Path, major: int, removal_id: str) -> dict[str, str]:
    """The journal as it is before this command starts a stopped cluster."""
    import hashlib

    state = datastore_mode.read_mode()
    raw_xml = bio.read_bytes(db_xml, _REMOVE_MAX_CONFIG_BYTES + 1)
    return {"id": removal_id, "stage": enterprise_removal.CLUSTER_STAGE, "prior_mode": state.mode,
            "prior_generation": str(state.record.generation if state.record is not None else 0),
            "source_db_xml": str(db_xml), "db_xml_sha256": hashlib.sha256(raw_xml).hexdigest(),
            "cluster_major": str(major), "cluster_was_running": "false",
            "start_conf": enterprise_removal.start_conf_mode(major)}


def _remove_unfinished_refusal() -> int | None:
    """A new run never starts over a journal an earlier one left."""
    journal = _remove_journal_path()
    if not os.path.lexists(journal):
        return None
    return _remove_enterprise_refusal(
        "removal_unfinished",
        f"An earlier Enterprise removal is unfinished ({journal}); this run did not start. "
        "Run `sudo spoolwarden datastore check-start`, which completes it, undoes it or says what to do.",
    )


def _remove_password() -> str | int:
    password = backup.read_password()
    if not password:
        return _remove_enterprise_refusal(
            "backup_password_missing",
            "A backup password is required to take an encrypted database-inclusive backup before removing Enterprise. "
            "Set one with `sudo spoolwarden backup password`; nothing was changed.",
        )
    return password


def _remove_put_back(found: dict[str, str]) -> list[str]:
    """Put back what this run changed; the journal stays when something could not be."""
    problems = (enterprise_removal.put_back(found) if "stage" in found
                else enterprise_removal.restore_services(found))
    if not problems:
        _clear_remove_journal()
    return problems


def _remove_failed(code: str, message: str, found: dict[str, str]) -> int:
    """Answer a failure after putting the Hub back as it was found, saying what was not."""
    problems = _remove_put_back(found)
    if not problems:
        return _remove_enterprise_refusal(code, f"{message}. Everything was put back as it was found.")
    journal = _remove_journal_path()
    again = (f" Fix that, then run `sudo spoolwarden datastore check-start`. "
             f"{enterprise_removal.delete_when(journal, found)}") if os.path.lexists(journal) else ""
    return _remove_enterprise_refusal(code, f"{message}. Not put back: {'; '.join(problems)}.{again}")


def _remove_abort(found: dict[str, str]) -> None:
    """Ctrl+C or an unforeseen error: put back, unless the removal is final (check-start finishes that)."""
    datastore_mode.forget_cache()
    if (datastore_mode.read_mode().mode == datastore_mode.HOME
            or enterprise_removal.load(_remove_journal_path())[0].get("stage") == enterprise_removal.FINAL):
        return
    for problem in _remove_put_back(found):
        _err_line(f"Not put back: {problem}")


def _remove_enterprise_locked(args) -> int:
    """Repeat every check under the transition lock, then remove Enterprise."""
    enterprise_removal.sweep_leftovers(_remove_journal_path())
    refused = _remove_unfinished_refusal()
    if refused is not None:
        return refused
    eligible = _remove_enterprise_check_eligible()
    if isinstance(eligible, int):
        return eligible
    state, db_xml, raw_xml = eligible
    password = _remove_password()
    if isinstance(password, int):
        return password
    removal_id = secrets.token_hex(6)    # tells this removal's journal, copy and event from any other's
    cluster_state = _remove_enterprise_prepare_cluster(db_xml, removal_id)
    if isinstance(cluster_state, int):
        return cluster_state
    info, started_cluster = cluster_state

    # what was found, so that any failure from here can put it back
    found = {"id": removal_id,
             "cluster_was_running": "true" if info is not None and info.running and not started_cluster else "false"}
    try:
        return _remove_steps(state, db_xml, raw_xml, password, info, started_cluster, found)
    except BaseException:
        _remove_abort(found)
        raise


def _remove_steps(state, db_xml: Path, raw_xml: bytes, password: str, info, started_cluster: bool,
                  found: dict[str, str]) -> int:
    """Back up, record the journal, stop, move and recompute. `found` grows into the journal."""
    import hashlib
    from ..enterprise.store import cluster

    if info is not None:
        found["cluster_major"] = str(info.major)
        found["start_conf"] = enterprise_removal.start_conf_mode(info.major)
    try:
        enabled, active = enterprise_removal.unit_state()
        found["units_enabled"], found["units_active"] = " ".join(enabled), " ".join(active)
        backups_dir = backup.backups_dir()
        backup_path = backup.create(dest=backups_dir, database=True, actor="cli", password=password)
        backup_sha = _verify_encrypted_db_backup(backup_path, password)
    except Exception as exc:  # noqa: BLE001
        return _remove_failed("backup_failed", f"Backup creation or verification failed ({exc}); "
                              "Enterprise was not removed and nothing was moved", found)

    try:
        st = os.stat(db_xml)
        journal_data = dict(
            found,
            prior_mode=state.mode,
            prior_generation=str(state.record.generation if state.record is not None else 0),
            source_db_xml=str(db_xml),
            dest_db_xml=str(_removed_copy_path(backups_dir, found["id"])),
            db_xml_sha256=hashlib.sha256(raw_xml).hexdigest(),
            db_xml_mode=format(st.st_mode & 0o7777, "o"),
            db_xml_uid=str(st.st_uid),
            db_xml_gid=str(st.st_gid),
            backup_path=str(backup_path),
            backup_sha256=backup_sha,
            stage="prepared",
        )
        found.update(journal_data)
        _write_remove_journal(found)
    except OSError as exc:
        return _remove_failed("journal_write_failed", f"The removal journal could not be written ({exc}); "
                              "database.xml was not moved", found)

    try:
        unit_errors = _stop_and_disable_enterprise_units()
    except (OSError, subprocess.SubprocessError) as exc:
        unit_errors = [f"{type(exc).__name__}: {exc}"]
    if unit_errors:
        return _remove_failed("unit_stop_failed", f"Could not stop Enterprise units ({'; '.join(unit_errors)}); "
                              "database.xml was not moved", found)

    if info is not None:
        try:
            cluster.stop_cluster(major=info.major)
            cluster.set_start_conf(info.major, "manual")
        except Exception as exc:  # noqa: BLE001
            return _remove_failed("cluster_stop_failed", "Could not stop the Enterprise cluster "
                                  f"({type(exc).__name__}: {exc}); database.xml was not moved", found)

    dest_xml = Path(found["dest_db_xml"])
    try:
        _move_database_xml(db_xml, dest_xml, found["db_xml_sha256"])
    except OSError as exc:
        return _remove_failed("move_failed", f"Could not move {db_xml} into {backups_dir} ({exc.strerror or exc})",
                              found)

    try:    # the last check is done: from this note on the removal only goes forward
        found["stage"] = enterprise_removal.FINAL
        _write_remove_journal(found)
    except OSError as exc:
        return _remove_failed("journal_write_failed", f"The removal journal could not be written ({exc})", found)
    journal = _remove_journal_path()
    try:    # the event first, then the journal: a stop in between is completed, with one event, at the next start
        failed = enterprise_removal.complete(datastore_mode.record_path(), journal, found, _enterprise_audit)
    except (OSError, datastore_mode.DatastoreRefused) as exc:
        return _remove_enterprise_refusal(
            "recompute_failed",
            f"Enterprise is being removed and this can no longer be taken back, but the database mode could not be "
            f"written ({exc}). Fix that, then run `sudo spoolwarden datastore check-start` (the next start does it "
            f"too): it finishes the removal. Keep the journal {journal}.")
    mode = datastore_mode.HOME    # `complete` wrote it
    output.emit({
        "removed": True,
        "record_open": bool(failed),
        "mode": mode,
        "backup": str(backup_path),
        "backup_sha256": backup_sha,
        "moved_database_xml": str(dest_xml),
    })
    output.result(
        f"Enterprise removed. Mode is now HOME. Verified backup: {backup_path}. "
        f"Moved database configuration: {dest_xml}."
    )
    if failed:
        _err_line(enterprise_removal.open_record(journal, failed))
        return 1
    if os.path.lexists(journal):
        _clear_remove_journal()
    return 0


def _remove_enterprise(args) -> int:
    """Remove Enterprise from an eligible saved-off LEGACY_SPLIT Hub: ask first, then check and act under the
    transition lock."""
    try:
        refused = _remove_unfinished_refusal()
        if refused is not None:
            return refused
        eligible = _remove_enterprise_check_eligible()
        if isinstance(eligible, int):
            return eligible
        password = _remove_password()
        if isinstance(password, int):
            return password
        stop = context._confirm(
            "Remove Enterprise from this split Hub after taking and verifying an encrypted database-inclusive backup?",
            "removing Enterprise",
            yes=getattr(args, "yes", False),
        )
        if stop is not None:
            return stop
        with datastore_mode.transition_lock():
            return _remove_enterprise_locked(args)
    except datastore_mode.TransitionBusy as exc:
        return _remove_enterprise_refusal("transition_busy", f"{exc}. {datastore_status.refusal_fields(exc)['action']}")
    except datastore_mode.DatastoreRefused as exc:
        return _remove_enterprise_refusal("datastore_refused", f"{exc}. {datastore_status.refusal_fields(exc)['action']}")


def _cmd_enterprise_core(args) -> int:
    from ..enterprise import policy, sessions, users

    sub = getattr(args, "enterprise_cmd", None) or getattr(args, "_sub_1", None)
    if sub == "devices":
        return _enterprise_devices(args)
    if sub == "status":
        return _enterprise_status(policy, sessions, users)
    if not context._is_root():
        return output.need_sudo(context._sudo_command(f"sudo spoolwarden enterprise {sub}"))
    if sub in ("key-export", "key-import", "key-mode", "key-start-anew"):
        return _enterprise_key(args, sub)
    dispatch = {
        "create-admin": lambda: _enterprise_create_admin(args, users),
        "reset-password": lambda: _enterprise_reset_password(args, policy, sessions, users),
        "disable-login": lambda: _disable_login(args),
        "emergency-unlock": lambda: _emergency_unlock(args, sessions, users),
        "enable-local-accounts": lambda: _enable_local_accounts(args, policy),
        "reset-mfa": lambda: _reset_mfa(args, sessions, users),
        "mfa-enrol-code": lambda: _mfa_enrol_code(args, users),
        "rotate-master-key": lambda: _rotate_master_key(args, users),
        "clear-allowlist": lambda: _clear_allowlist(args, policy),
        "setup-code-fallback": lambda: _setup_code_fallback(args, policy),
        "revoke-all-sessions": lambda: _revoke_all_sessions(args, sessions),
        "egress": lambda: _enterprise_egress(args, policy),
        "ldap-sync": lambda: _ldap_sync(args, policy),
        "ldap-claim": lambda: _ldap_claim(args, users),
        "remove": lambda: _remove_enterprise(args),
    }
    fn = dispatch.get(sub)
    return fn() if fn is not None else output.USAGE


def _cmd_enterprise(args) -> int:
    sub = getattr(args, "enterprise_cmd", None) or getattr(args, "_sub_1", None)
    if sub in ("db", "break-glass", "audit", "policy"):
        from ..enterprise import db_cli

        return db_cli.dispatch(
            args,
            is_root=context._is_root,
            sudo_command=context._sudo_command,
            confirm=context._confirm,
            err_line=_err_line,
            audit_fn=lambda kind, data: enterprise_ops._enterprise_audit(kind, data),
        )
    try:
        return _cmd_enterprise_core(args)
    except Exception as exc:  # noqa: BLE001
        try:
            from ..enterprise.store.errors import StoreUnavailable
        except ImportError:
            raise exc from None
        if isinstance(exc, StoreUnavailable):
            return _enterprise_db_unavailable(exc)
        raise


def cmd_enterprise(args) -> int:
    """Run an enterprise CLI subcommand against real (non-demo) paths."""
    with demo.real_paths():
        return _cmd_enterprise(args)


def _configure_enterprise_db(parser: argparse.ArgumentParser) -> None:
    from ..enterprise import db_cli

    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    sub.dest = "enterprise_cmd"
    db_cli.add_parsers(sub, add_yes=add_yes_arg)
    for choice_p in sub.choices.values():
        if not hasattr(choice_p.get_default("_spec"), "handler") or choice_p.get_default("_spec") is None:
            choice_p.set_defaults(_spec=CommandSpec(path=("enterprise", "db"), handler=lambda a, **_kw: cmd_enterprise(a)))


_YES = ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"})    # shared yes flag
_REMOVE_JOURNAL_NAME = datastore_mode._REMOVE_JOURNAL_NAME    # durable journal written before anything is changed
_REMOVE_BACKUP_NAME_PREFIX = enterprise_removal.BACKUP_NAME_PREFIX    # prefix of the moved database.xml
_REMOVE_MAX_CONFIG_BYTES = enterprise_removal.MAX_CONFIG_BYTES    # upper bound when reading database.xml
_REMOVE_REVERSE_EXPORT_REF = (                            # refusal pointer for bound ENTERPRISE_PG Hubs (plan 5.6)
    "This Hub is bound to PostgreSQL (ENTERPRISE_PG) and cannot use `enterprise remove`. "
    "Use the reverse export and uninstall flow instead (section 5.6: `sudo spoolwarden datastore export-legacy <dir>`)."
)


def _ent(sub: str, help_text: str, args: tuple[ArgSpec, ...] = (), *, requires_root: bool = True) -> CommandSpec:
    return CommandSpec(path=("enterprise", sub), help=help_text, args=args, requires_root=requires_root, handler=lambda a, **_kw: cmd_enterprise(a))


COMMANDS: tuple[CommandSpec, ...] = (    # every `enterprise` subcommand the CLI registers
    _ent("status", "show enterprise status, login policy, user and session counts", requires_root=False),
    _ent("create-admin", "create an admin user (root; password typed twice, hidden)", (ArgSpec(("username",), {"help": "username for the new admin"}), ArgSpec(("--display-name",), {"help": "optional display name"}))),
    _ent("reset-password", "reset a local user's password (root; typed twice, hidden)", (ArgSpec(("username",), {"help": "username whose password to reset"}),)),
    _ent("disable-login", "retired login override (refused, use reset-password)", (_YES,)),
    _ent("emergency-unlock", "clear lockouts and revoke sessions without changing sign-in (root)", (_YES,)),
    _ent("enable-local-accounts", "turn local account sign-in back on (root)", (_YES,)),
    _ent("reset-mfa", "clear MFA enrollment for a user (root)", (ArgSpec(("username",), {"help": "username whose MFA to reset"}),)),
    _ent("mfa-enrol-code", "issue a local user's single-use MFA enrolment code (root)", (ArgSpec(("username",), {"help": "username who will enrol an authenticator"}),)),
    _ent("rotate-master-key", "rotate the enterprise secrets master key (root)", (_YES,)),
    _ent("key-export", "write the master key wrapped under a passphrase you choose (root)", (ArgSpec(("--out",), {"required": True, "metavar": "FILE", "help": "the file to write (never an existing one)"}),)),
    _ent("key-import", "make the master key in a key-export file this Hub's (root)", (ArgSpec(("file",), {"help": "the file key-export wrote"}), _YES)),
    _ent("key-start-anew", "new master key when the old one is lost for good (root)", ()),
    _ent("key-mode", "show or choose where the master key is kept (root)", (ArgSpec(("mode",), {"nargs": "?", "choices": ("auto", "credential", "file"), "help": "auto, credential or file"}), ArgSpec(("--status-word",), {"action": "store_true", "help": argparse.SUPPRESS}))),
    _ent("clear-allowlist", "clear the enterprise admin IP allowlist (root)", (_YES,)),
    _ent("devices", "show or set how paired devices sign in under multi-user login (root to change)", (ArgSpec(("--legacy",), {"choices": ("allow", "block"), "help": "devices paired before multi-user sign-in: allow or block"}), ArgSpec(("--role",), {"action": "append", "metavar": "KIND=ROLE", "help": "the role a kind of device gets"})), requires_root=False),
    _ent("revoke-all-sessions", "revoke all active enterprise sessions (root)", (_YES,)),
    _ent("setup-code-fallback", "turn off the old setup code fallback (root), on is refused", (ArgSpec(("state",), {"choices": ("on", "off"), "help": "off, or on (refused)"}), _YES)),
    _ent("ldap-sync", "run one LDAP sync pass now; --confirm applies removals the share guard stopped (root)", (ArgSpec(("--confirm",), {"action": "store_true", "help": "the directory is right: remove the accounts whose entries are gone"}), ArgSpec(("--scheduled",), {"action": "store_true", "help": "the hourly timer's run"}), _YES)),
    _ent("ldap-claim", "the LDAP server was renamed: re-key the accounts of its old host to the directory configured now (root)", (ArgSpec(("old_host",), {"help": "the old directory host name or ldap(s):// URL"}), _YES)),
    _ent("egress", "rewrite the kit service's outbound allow-list from the enterprise endpoints, or set its egress proxy (root)", (ArgSpec(("--proxy",), {"metavar": "HOST:PORT", "help": "send OIDC, ACME and SIEM traffic through this HTTP CONNECT proxy"}, group="eg"), ArgSpec(("--no-proxy",), {"action": "store_true", "help": "connect to the endpoints directly again"}, group="eg"), ArgSpec(("--scheduled",), {"action": "store_true", "help": "the hourly timer's run"}, group="eg"))),
    _ent("remove", "remove Enterprise from a saved-off split Hub after a verified encrypted database backup (root)", (_YES,)),
    CommandSpec(
        path=("enterprise", "passkey"),
        help="manage local user passkeys (root)",
    ),
    CommandSpec(
        path=("enterprise", "passkey", "list"),
        help="list active passkeys for a local user (root)",
        args=(ArgSpec(("username",), {"help": "username whose passkeys to list"}),),
        requires_root=True,
        handler=lambda a, **_kw: _cmd_passkey(a, "list"),
    ),
    CommandSpec(
        path=("enterprise", "passkey", "remove"),
        help="remove an active passkey for a local user (root)",
        args=(
            ArgSpec(("username",), {"help": "username whose passkey to remove"}),
            ArgSpec(("credential_id",), {"help": "credential ID of the passkey to remove"}),
        ),
        requires_root=True,
        handler=lambda a, **_kw: _cmd_passkey(a, "remove"),
    ),
    CommandSpec(path=("enterprise",), help="multi-user logins, roles, and recovery (enterprise module)", configure=_configure_enterprise_db),
)
