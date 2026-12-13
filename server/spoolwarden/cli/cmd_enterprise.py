"""Enterprise CLI commands (multi-user logins, break-glass, MFA, keys, LDAP, DB)."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os

from .. import config, demo, modules, output
from . import context, enterprise_ops
from .common import _err_line
from .enterprise_ops import (
    _BREAK_GLASS_CLEAR_HINT,
    _enterprise_audit,
    _enterprise_create_admin,
    _enterprise_db_reachable,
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
    from ..enterprise.store import break_glass

    if not _enterprise_module_on():
        return _enterprise_off_refusal("disable")
    stop = context._confirm("Disable login requirement for the Hub?", "disabling enterprise login", yes=getattr(args, "yes", False))
    if stop is not None:
        return stop
    uid = str(getattr(os, "getuid", lambda: "")())
    who = os.environ.get("SUDO_USER") or uid or "root"
    break_glass.set_login_off(reason="disable_login", actor=who)
    db_reachable = _enterprise_db_reachable()
    if not db_reachable:
        output.note("Enterprise database is unreachable; break-glass file written to pause login enforcement.")
    _enterprise_audit("enterprise.break_glass", {"action": "set_login_off", "reason": "disable_login", "db_reachable": "true" if db_reachable else "false"})
    output.emit({"multiuser_login": False, "break_glass": True, "db_reachable": db_reachable})
    output.result("Enterprise login requirement disabled (break-glass)." if db_reachable else "Enterprise login enforcement paused via break-glass (database unreachable).")
    output.out(_BREAK_GLASS_CLEAR_HINT)
    return 0


def _emergency_unlock(args, sessions, users) -> int:
    from ..enterprise.store import break_glass
    from ..enterprise.store.errors import StoreUnavailable

    if not _enterprise_module_on():
        return _enterprise_off_refusal("unlock")
    stop = context._confirm("Unlock all lockouts, revoke active sessions, and disable login requirement?", "emergency unlock", yes=getattr(args, "yes", False))
    if stop is not None:
        return stop
    uid = str(getattr(os, "getuid", lambda: "")())
    who = os.environ.get("SUDO_USER") or uid or "root"
    break_glass.set_login_off(reason="emergency_unlock", actor=who)
    db_reachable = True
    try:
        if hasattr(sessions, "revoke_all_sessions"):
            sessions.revoke_all_sessions()
        else:
            for sess in sessions.list_sessions():
                sessions.revoke_session(sess["id"])
        sessions.clear_seals()
        if hasattr(users, "clear_user_fails"):
            users.clear_user_fails()
        if hasattr(sessions, "clear_rate_limits"):
            sessions.clear_rate_limits()
    except StoreUnavailable:
        db_reachable = False
        output.note("Enterprise database is unreachable; break-glass file written. Sessions and lockout counters were not cleared in the database.")
    _enterprise_audit("enterprise.break_glass", {"action": "set_login_off", "reason": "emergency_unlock", "db_reachable": "true" if db_reachable else "false"})
    if db_reachable:
        _enterprise_audit("enterprise.session_revoked", {"target": "all", "reason": "emergency_unlock"})
    output.emit({"unlocked": True, "break_glass": True, "db_reachable": db_reachable})
    output.result("Emergency unlock complete." if db_reachable else "Emergency unlock complete (break-glass active; database unreachable).")
    output.out(_BREAK_GLASS_CLEAR_HINT)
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


def _rotate_master_key(args, users) -> int:
    from ..enterprise import secrets_store
    from ..enterprise.store import get as get_store

    stop = context._confirm("Rotate the enterprise secrets master key?", "rotating the master key", yes=getattr(args, "yes", False))
    if stop is not None:
        return stop
    committed = False
    try:
        with get_store("helper").write.helper() as tx:
            count = users.rotate_secrets_master_key(tx=tx)
            _queue_enterprise_event(tx, "enterprise.policy_changed", {"setting": "master_key", "state": "rotated"})
        committed = True
    finally:
        secrets_store.finish_key_rotation(committed=committed)
    output.emit({"rotated": True, "secrets_count": count})
    output.result(f"Enterprise secrets master key rotated ({count} secret(s) re-encrypted).")
    return 0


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
        if "enterprise" not in modules.enabled(config.load()):
            return 0
        checked = scheduler._sync_ldap_users(policy.load_policy())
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
    if not _enterprise_module_on():
        return _enterprise_module_off_refusal()
    on = args.state == "on"
    if on:
        stop = context._confirm("Let the setup code stand in for an administrator login under multi-user login?", "turning the setup code fallback on", yes=getattr(args, "yes", False))
        if stop is not None:
            return stop
    policy.set_setup_code_fallback_break_glass(on)
    _enterprise_audit("enterprise.setup_code_fallback", {"state": "on" if on else "off"})
    output.emit({"setup_code_fallback": on})
    output.result("Setup code fallback " + ("on: every use is recorded as a bad event." if on else "off."))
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


def _cmd_enterprise_core(args) -> int:
    from ..enterprise import policy, sessions, users

    sub = getattr(args, "enterprise_cmd", None) or getattr(args, "_sub_1", None)
    if sub == "devices":
        return _enterprise_devices(args)
    if sub == "status":
        return _enterprise_status(policy, sessions, users)
    if not context._is_root():
        return output.need_sudo(context._sudo_command(f"sudo spoolwarden enterprise {sub}"))
    if sub in ("key-export", "key-import", "key-mode"):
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


_YES = ArgSpec(("-y", "--yes"), {"action": "store_true", "help": "answer yes to the question this command asks"})


def _ent(sub: str, help_text: str, args: tuple[ArgSpec, ...] = (), *, requires_root: bool = True) -> CommandSpec:
    return CommandSpec(path=("enterprise", sub), help=help_text, args=args, requires_root=requires_root, handler=lambda a, **_kw: cmd_enterprise(a))


COMMANDS: tuple[CommandSpec, ...] = (
    _ent("status", "show enterprise status, login policy, user and session counts", requires_root=False),
    _ent("create-admin", "create an admin user (root; password typed twice, hidden)", (ArgSpec(("username",), {"help": "username for the new admin"}), ArgSpec(("--display-name",), {"help": "optional display name"}))),
    _ent("reset-password", "reset a local user's password (root; typed twice, hidden)", (ArgSpec(("username",), {"help": "username whose password to reset"}),)),
    _ent("disable-login", "disable login requirement in enterprise policy (root)", (_YES,)),
    _ent("emergency-unlock", "emergency recovery: disable login and revoke sessions (root)", (_YES,)),
    _ent("enable-local-accounts", "break-glass: turn local account sign-in back on (root)", (_YES,)),
    _ent("reset-mfa", "clear MFA enrollment for a user (root)", (ArgSpec(("username",), {"help": "username whose MFA to reset"}),)),
    _ent("mfa-enrol-code", "issue a local user's single-use MFA enrolment code (root)", (ArgSpec(("username",), {"help": "username who will enrol an authenticator"}),)),
    _ent("rotate-master-key", "rotate the enterprise secrets master key (root)", (_YES,)),
    _ent("key-export", "write the master key wrapped under a passphrase you choose (root)", (ArgSpec(("--out",), {"required": True, "metavar": "FILE", "help": "the file to write (never an existing one)"}),)),
    _ent("key-import", "make the master key in a key-export file this Hub's (root)", (ArgSpec(("file",), {"help": "the file key-export wrote"}), _YES)),
    _ent("key-mode", "show or choose where the master key is kept (root)", (ArgSpec(("mode",), {"nargs": "?", "choices": ("auto", "credential", "file"), "help": "auto, credential or file"}),)),
    _ent("clear-allowlist", "clear the enterprise admin IP allowlist (root)", (_YES,)),
    _ent("devices", "show or set how paired devices sign in under multi-user login (root to change)", (ArgSpec(("--legacy",), {"choices": ("allow", "block"), "help": "devices paired before multi-user sign-in: allow or block"}), ArgSpec(("--role",), {"action": "append", "metavar": "KIND=ROLE", "help": "the role a kind of device gets"})), requires_root=False),
    _ent("revoke-all-sessions", "revoke all active enterprise sessions (root)", (_YES,)),
    _ent("setup-code-fallback", "let the setup code stand in for a login once an admin exists, or stop it (root)", (ArgSpec(("state",), {"choices": ("on", "off"), "help": "on (break-glass) or off"}), _YES)),
    _ent("ldap-sync", "run one LDAP sync pass now; --confirm applies removals the share guard stopped (root)", (ArgSpec(("--confirm",), {"action": "store_true", "help": "the directory is right: remove the accounts whose entries are gone"}), ArgSpec(("--scheduled",), {"action": "store_true", "help": "the hourly timer's run"}), _YES)),
    _ent("ldap-claim", "the LDAP server was renamed: re-key the accounts of its old host to the directory configured now (root)", (ArgSpec(("old_host",), {"help": "the old directory host name or ldap(s):// URL"}), _YES)),
    _ent("egress", "rewrite the kit service's outbound allow-list from the enterprise endpoints, or set its egress proxy (root)", (ArgSpec(("--proxy",), {"metavar": "HOST:PORT", "help": "send OIDC, ACME and SIEM traffic through this HTTP CONNECT proxy"}, group="eg"), ArgSpec(("--no-proxy",), {"action": "store_true", "help": "connect to the endpoints directly again"}, group="eg"), ArgSpec(("--scheduled",), {"action": "store_true", "help": "the hourly timer's run"}, group="eg"))),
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
