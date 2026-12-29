"""Enterprise subcommand implementations for users, keys, policy, egress, and LDAP."""
from __future__ import annotations

import copy
import json
import os
import shlex
from pathlib import Path

from .. import apply, config, datastore_mode, event_sink, modules, output, secret_input
from . import context
from .common import _ask_new_password, _err_line, _input_ended

_DEVICE_ROLE_KINDS = (
    ("legacy", "legacy_role"),
    ("web", "web_role"),
    ("intake", "intake_role"),
    ("station", "station_role"),
    ("cli", "cli_role"),
    ("ha", "ha_role"),
)


def _cli_enterprise_actor() -> dict[str, str]:
    uid = str(getattr(os, "getuid", lambda: "")())
    who = os.environ.get("SUDO_USER") or uid
    return {"type": "cli", "id": os.environ.get("SUDO_UID") or uid, "name": who}


def _queue_enterprise_event(tx, kind: str, data: dict) -> None:
    clean = {k: v for k, v in data.items() if v is not None}
    tx.event(kind, {"type": "hub", "id": "enterprise", "name": "Enterprise"}, _cli_enterprise_actor(), clean, has_state_change=True)


def _enterprise_audit(kind: str, data: dict) -> None:
    actor = _cli_enterprise_actor()
    clean = {k: v for k, v in data.items() if v is not None}
    try:
        event_sink.emit_stored(kind, {"type": "hub", "id": "enterprise"}, clean, actor=actor)
    except Exception as exc:  # noqa: BLE001
        try:
            from ..enterprise.store.errors import StoreError
        except ImportError:
            raise exc from None
        if not isinstance(exc, StoreError):
            raise
        from ..enterprise.store import audit_spool

        audit_spool.spool_event(
            kind=kind,
            severity="warning" if kind == "enterprise.break_glass" else "info",
            subject={"type": "hub", "id": "enterprise", "name": "Enterprise"},
            actor=actor,
            data=clean,
            source="root",
        )


def _enterprise_db_unavailable(exc: Exception) -> int:
    from ..enterprise import db_cli
    from ..enterprise.store.errors import RestorePendingError

    if isinstance(exc, RestorePendingError):
        output.emit({"ok": False, "error": "restore_incomplete", "message": db_cli.RESTORE_INCOMPLETE_MSG})
        _err_line(db_cli.RESTORE_INCOMPLETE_MSG)
        return 1
    message = db_cli.unavailable_message(exc)
    output.emit({"ok": False, "error": "ent_db_unavailable", "message": message})
    _err_line(message)
    return 1


def _enterprise_module_on() -> bool:
    return "enterprise" in modules.enabled(config.load())


def _enterprise_off_refusal(what: str) -> int:
    _err_line(f"Enterprise is off on this Hub, so there is no login to {what}; nothing was changed")
    return 1


def _enterprise_module_off_refusal() -> int:
    _err_line("Enterprise is off on this Hub; nothing was changed")
    return 1


def _enterprise_devices(args) -> int:
    from ..enterprise.store.repos import policy as policy_repo
    from ..enterprise import policy, rbac
    from ..enterprise.store import get as get_store

    legacy, changes = getattr(args, "legacy", None), list(getattr(args, "role", None) or [])
    if legacy is None and not changes:
        pol = policy.load_policy()
        allowed, roles = bool(pol["toggles"].get("allow_legacy_device_tokens")), pol.get("devices") or {}
        output.emit({"allow_legacy_device_tokens": allowed, "devices": roles})
        output.out(f"Devices paired before multi-user sign-in: {'allowed' if allowed else 'blocked'}")
        for kind, key in _DEVICE_ROLE_KINDS:
            output.out(f"  {kind}: role {roles.get(key, '')}")
        return 0
    if not context._is_root():
        return output.need_sudo(context._sudo_command("sudo spoolwarden enterprise devices"))
    keys = dict(_DEVICE_ROLE_KINDS)
    parsed_changes: list[tuple[str, str]] = []
    for item in changes:
        kind, sep, role = item.partition("=")
        kind, role = kind.strip(), role.strip()
        if not sep or kind not in keys or not role:
            _err_line(f"--role takes KIND=ROLE, KIND one of {', '.join(keys)}; nothing was changed")
            return output.USAGE
        parsed_changes.append((kind, role))
    try:
        with get_store("helper").write.helper() as tx:
            policy_repo.lock_saves(tx)       # before the read this save builds on (RTA-X0009)
            pol = policy.load_policy(tx=tx, apply_break_glass=False)
            for kind, role in parsed_changes:
                if rbac.get_role(role, tx=tx) is None:
                    _err_line(f"There is no role {role!r}; nothing was changed")
                    return 1
                pol.setdefault("devices", {})[keys[kind]] = role
            problem = policy.device_role_problem(pol.get("devices") or {}, tx=tx)
            if problem:
                _err_line(f"{problem}; nothing was changed")
                return 1
            if legacy is not None:
                pol["toggles"]["allow_legacy_device_tokens"] = legacy == "allow"
            saved = policy.save_policy(pol, tx=tx)
            _queue_enterprise_event(tx, "enterprise.policy_changed", {"setting": "devices", "state": "updated"})
    except policy.PolicyError as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    policy.remember_network_policy(saved)
    output.emit({"allow_legacy_device_tokens": saved["toggles"]["allow_legacy_device_tokens"], "devices": saved["devices"]})
    output.result("Device sign-in settings saved.")
    return 0


def _enterprise_key_mode(args, secrets_store) -> int:
    if getattr(args, "status_word", False):     # for the command wrapper's `status`: nothing is changed or audited
        from ..enterprise import key_anew
        print(key_anew.status_word())
        return 0
    mode = getattr(args, "mode", None)
    if mode is not None:
        failed = ""
        try:
            secrets_store.check_may_make_key()      # before the switch is written
            secrets_store.set_key_mode_setting(mode)
            apply.refresh_enterprise_key_mode()
        except (secrets_store.SecretsError, apply.ApplyError, OSError) as e:
            failed = str(e) or type(e).__name__
            _err_line(failed)
            return 1
        finally:
            _enterprise_audit("enterprise.policy_changed", {"setting": "master_key_mode", "state": mode, "changes": f"failed: {failed}" if failed else None})
    setting = secrets_store.key_mode_setting()
    held = "credential" if secrets_store.credential_configured() else "file"
    output.emit({"key_mode": setting, "key_held_in": held})
    output.out(f"Key mode: {setting}")
    state = secrets_store.key_state()
    if state:
        output.result("The enterprise master key is missing or cannot be used"
                      + (", and the Hub will not start again without it" if state == "stops" else "")
                      + ". Put it back: sudo spoolwarden enterprise key-import FILE. If it is lost for good: "
                        "sudo spoolwarden enterprise key-start-anew")
    elif not secrets_store.key_here() and held == "file":
        output.result("There is no enterprise master key yet.")
    else:
        output.result("The enterprise master key is " + ("an encrypted systemd credential." if held == "credential" else f"the key file {secrets_store._master_key_path()}."))
    return 0


def _enterprise_key_export(args, secrets_store) -> int:
    dest = Path(args.out)
    pw = _ask_new_password("Passphrase for the key file: ")
    if isinstance(pw, int):
        return pw
    try:
        blob = secrets_store.export_wrapped(pw)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    except FileExistsError:
        _err_line(f"{dest} exists; nothing was written")
        return 1
    except (secrets_store.SecretsError, OSError) as e:
        _err_line(f"{e}; nothing was written")
        return 1
    with os.fdopen(fd, "wb") as fh:
        if hasattr(os, "fchmod"):
            os.fchmod(fh.fileno(), 0o600)
        fh.write(blob)
        fh.flush()
        os.fsync(fh.fileno())
    _enterprise_audit("enterprise.policy_changed", {"setting": "master_key", "state": "exported"})
    output.emit({"exported": str(dest)})
    output.result(f"Master key written to {dest} (root only, wrapped under the passphrase). Keep it and the passphrase apart, off this Hub.")
    return 0


def _enterprise_key_import(args, secrets_store) -> int:
    state, why = "import_refused", ""
    if "enterprise" in modules.enabled(config.load()) and (config.paths().etc / "enterprise" / "database.xml").exists():
        from ..enterprise.store import get as get_store
        from ..enterprise.store.errors import StoreUnavailable
        try:
            h = get_store("helper").health()
            if isinstance(h, dict) and not h.get("connected"):
                raise StoreUnavailable(str(h.get("error") or "Enterprise database unavailable"))
        except StoreUnavailable as e:
            return _enterprise_db_unavailable(e)
    try:
        try:
            with open(args.file, "rb") as fh:
                blob = fh.read(secrets_store.EXPORT_MAX_BYTES + 1)
        except OSError as e:
            why = f"{args.file}: {e.strerror or e}"
            _err_line(f"{why}; nothing was changed")
            return 1
        try:
            pw = secret_input.ask("Passphrase of the key file: ")
        except EOFError:
            why = "no passphrase"
            return _input_ended()
        try:
            kek = secrets_store.unwrap_export(blob, pw)
        except secrets_store.SecretsError as e:
            why = str(e)
            _err_line(why)
            return 1
        stop = context._confirm("Replace this Hub's enterprise master key with the one in the file? What either key opens stays readable.", "replacing the master key", yes=getattr(args, "yes", False))
        if stop is not None:
            state = "import_cancelled"
            if stop == output.CANCELLED:        # the safe answer: say how to go on, above all inside install.sh
                output.result(f"No key was imported. To import it, run `sudo spoolwarden enterprise key-import "
                              f"{shlex.quote(str(args.file))}` and answer y. If you are restoring a backup, then run "
                              "`sudo spoolwarden restore BACKUP` with your backup file.")
            return stop
        try:
            state = "import_failed"
            held = secrets_store.install_kek(kek)
            state = "imported"
            apply.refresh_enterprise_key_mode()
        except (secrets_store.SecretsError, apply.ApplyError, OSError) as e:
            why = str(e) or type(e).__name__
            _err_line(why)
            return 1
        output.emit({"imported": True, "key_held_in": held})
        output.result("Master key imported; the Hub service was restarted with it.")
        return 0
    finally:
        _enterprise_audit("enterprise.policy_changed", {"setting": "master_key", "state": state, "changes": f"failed: {why}" if why else None})


def _enterprise_key(args, sub: str) -> int:
    from ..enterprise import secrets_store

    if sub == "key-mode":
        return _enterprise_key_mode(args, secrets_store)
    if sub == "key-export":
        return _enterprise_key_export(args, secrets_store)
    if sub == "key-start-anew":
        from .enterprise_key_anew import start_anew
        return start_anew(args)
    return _enterprise_key_import(args, secrets_store)


def _enterprise_egress(args, policy) -> int:
    if getattr(args, "scheduled", False):
        if not datastore_mode.postgres_bound() and "enterprise" not in modules.enabled(config.load()):
            return 0
        try:
            changed = apply.refresh_enterprise_egress()
        except apply.ApplyError as e:
            _err_line(str(e))
            return 1
        output.emit({"changed": changed})
        if changed:
            output.result("Enterprise egress rewritten: an endpoint's addresses changed.")
        return 0
    proxy = "" if getattr(args, "no_proxy", False) else getattr(args, "proxy", None)
    if proxy is not None:
        if not context._is_root():           # the save opens the helper's database role, which only root may use
            return output.need_sudo(context._sudo_command("sudo spoolwarden enterprise egress"))
        from ..enterprise.store import get as get_store
        from ..enterprise.store.repos import policy as policy_repo
        # the SIEM hears of the move first, outside the save's transaction (it records and may send now; the policy
        # save lock is not held over that)
        ahead = policy.load_policy(apply_break_glass=False)
        planned = copy.deepcopy(ahead)
        planned.setdefault("network", {})["egress_proxy"] = proxy
        try:
            from ..enterprise import siem
            siem.notice_delivery_change(ahead, policy._normalize_policy(planned))
        except policy.PolicyError:
            pass
        try:
            with get_store("helper").write.helper() as tx:
                policy_repo.lock_saves(tx)       # before the read this save builds on (RTA-X0009)
                pol = policy.load_policy(tx=tx, apply_break_glass=False)
                pol.setdefault("network", {})["egress_proxy"] = proxy
                saved = policy.save_policy(pol, tx=tx)
        except policy.PolicyError as e:
            _err_line(f"{e}; nothing was changed")
            return 1
        policy.remember_network_policy(saved)
        _enterprise_audit("enterprise.policy_changed", {"setting": "egress_proxy", "state": "set" if saved["network"]["egress_proxy"] else "cleared"})
    try:
        changed = apply.refresh_enterprise_egress()
    except apply.ApplyError as e:
        _err_line(str(e))
        return 1
    if proxy is None:
        _enterprise_audit("enterprise.policy_changed", {"setting": "egress", "state": "rewritten" if changed else "unchanged"})
    current = policy.load_policy()["network"].get("egress_proxy") or ""
    output.emit({"egress_proxy": current, "changed": changed})
    output.result(f"Enterprise egress {'rewritten' if changed else 'unchanged'}" + (f", through the proxy {current}." if current else "."))
    return 0


def _enterprise_status(policy, sessions, users) -> int:
    on = "enterprise" in modules.enabled(config.load())
    if not on:
        output.emit({"enabled": False})
        output.out("Enterprise: off")
        return 0
    pol = policy.load_policy()
    user_list, sess_list = users.list_users(), sessions.list_sessions()
    multiuser = bool(pol.get("toggles", {}).get("multiuser_login", False))
    output.emit({"enabled": on, "policy": pol, "users": len(user_list), "active_sessions": len(sess_list)})
    output.out(f"Enterprise: {'on' if on else 'off'}")
    output.out(f"Login required: {'yes' if multiuser else 'no'}")
    output.out(f"Users: {len(user_list)}")
    output.out(f"Active sessions: {len(sess_list)}")
    return 0


def _enterprise_create_admin(args, users) -> int:
    from ..enterprise.store import get as get_store

    pw = _ask_new_password("Admin password: ")
    if isinstance(pw, int):
        return pw
    try:
        with get_store("helper").write.helper() as tx:
            user = users.create_user(args.username, "administrator", password=pw, display_name=getattr(args, "display_name", None) or args.username, tx=tx)
            _queue_enterprise_event(tx, "enterprise.user_changed", {"target": args.username, "action": "created", "role": "administrator"})
    except (users.UserError, ValueError, KeyError) as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    output.emit({"username": args.username, "role": "administrator", "user": user})
    output.result(f"Admin user {args.username!r} created.")
    output.out("Enrolling an authenticator (MFA) needs a one-time code from:")
    output.out(f"  sudo spoolwarden enterprise mfa-enrol-code {args.username}")
    return 0


def _enterprise_reset_password(args, policy, sessions, users) -> int:
    from ..enterprise.store import get as get_store
    from ..enterprise.store.repos import sessions as sessions_repo

    target = users.get_by_username(args.username)
    if target is None:
        _err_line(f"User {args.username!r} not found; nothing was changed")
        return 1
    pw = _ask_new_password("New password: ")
    if isinstance(pw, int):
        return pw
    try:
        with get_store("helper").write.helper() as tx:
            min_len = int(policy.load_policy(tx=tx)["password"].get("min_length", 12))
            users.set_password(target["id"], pw, min_length=min_len, tx=tx)
            sessions.clear_seals(target["id"], tx=tx)
            sessions_repo.delete_user_sessions(tx, target["id"])
            _queue_enterprise_event(tx, "enterprise.user_changed", {"target": args.username, "action": "password_reset"})
    except (users.UserError, ValueError, KeyError) as e:
        _err_line(f"{e}; nothing was changed")
        return 1
    output.emit({"username": args.username, "reset": True})
    output.result(f"Password updated for {args.username!r}.")
    return 0
