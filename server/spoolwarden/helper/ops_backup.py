"""Backup & restore helper ops."""

from __future__ import annotations

import os
import tarfile
import time
import zlib

from spoolwarden import config
from spoolwarden.core.plugins import AccessRule, OpSpec

from . import _jobs
from .protocol import Refused, _n_int, _n_raw
from .tx import _emit_settings_changed


def _backup_keep(req: dict) -> dict:
    days = req.get("days")
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 365:
        raise Refused(400, "days must be a whole number from 1 to 365", field="days")
    _jobs._not_applying()
    with config.editing():
        cfg = config.load()
        cfg.setdefault("backup", {})["keep_days"] = days
        config.save(cfg)
    _emit_settings_changed(group="backup", names="keep_days")
    return {"days": days}


def _backup_password_set(req: dict) -> dict:
    from spoolwarden import backup
    pw = req.get("password")
    if not isinstance(pw, str):
        raise Refused(400, f"Backup password must be at least {backup.MIN_PASSWORD_LEN} characters.",
                      field="password", code="too_short")
    try:
        backup.write_password(pw)
    except ValueError as e:
        raise Refused(400, str(e), field="password", code="too_short") from None
    _emit_settings_changed(group="backup", names="backup_password")
    return {"set": True}


def _backup_password_remove(req: dict) -> dict:
    from spoolwarden import backup
    removed = backup.remove_password()
    if removed:
        _emit_settings_changed(group="backup", names="backup_password")
    return {"set": False}


def _backup_list(req: dict) -> dict:
    from spoolwarden import backup, datastore_mode
    from spoolwarden.backup import policy as backup_policy
    rows = [{"name": e.name, "download": e.download, "size": e.size, "kind": e.kind, "encrypted": e.encrypted,
             "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(e.at))} for e in backup.listing()]
    return {"backups": rows, "keep_days": backup.keep_days(config.load()),
            "folder": str(backup.backups_dir()), "password_set": backup.password_set(),
            "backups_stalled": backup_policy.backups_stalled(),
            "restore_unfinished": datastore_mode.restore_held_text()}     # verify's word, also before the swap


def _backup_last(req: dict | None = None) -> dict:
    """When the newest backup was made, and nothing else about it: no code."""
    from spoolwarden import backup
    found = backup.listing()
    return {"last": time.strftime("%Y-%m-%d %H:%M", time.localtime(found[0].at)) if found else None}


def _pin_summary(m, sha: str) -> dict:
    from spoolwarden import backup
    from spoolwarden.enterprise.store.restore import command
    key, why = command.page_refusal(m)
    if key or why:      # refused before the page offers a confirm
        from spoolwarden.setup_console.texts import say
        backup.forget_pending()
        raise Refused(409, say(key) if key else why)
    return m.summary() | {"sha256": sha, "other_host": bool(m.host) and m.host != backup.host(),
                          "replaces_data": (config.paths().etc / "config.json").exists(),
                          "etc_files": m.etc_files(),
                          "host_files": m.host_files()}


def _restore_pin(req: dict) -> dict:
    from spoolwarden import backup
    try:
        m, sha = backup.pin_upload()
    except backup.NeedsPassword as e:
        return {"needs_password": True, "sha256": e.sha256}
    except backup.Unfit as e:
        raise Refused(409, str(e)) from None
    except backup.BackupError as e:
        raise Refused(400, str(e)) from None
    except OSError as e:
        raise Refused(500, f"the uploaded backup cannot be kept ({type(e).__name__})") from None
    return _pin_summary(m, sha)


def _restore_password(req: dict) -> dict:
    from spoolwarden import backup, backup_crypt
    pw = req.get("password")
    if not isinstance(pw, str) or not pw:
        raise Refused(400, backup_crypt.WRONG_MESSAGE, field="password", code="wrong_password")
    try:
        m, sha = backup.unlock_pending(pw)
    except backup_crypt.WrongPasswordOrDamaged as e:
        raise Refused(400, str(e), field="password", code="wrong_password") from None
    except backup.Unfit as e:
        raise Refused(409, str(e)) from None
    except backup.BackupError as e:
        raise Refused(400, str(e), code="bad_backup") from None
    except OSError as e:
        raise Refused(500, f"the uploaded backup cannot be read ({type(e).__name__})") from None
    return _pin_summary(m, sha)


def _restore_forget(req: dict) -> dict:
    from spoolwarden import backup
    backup.forget_pending()
    return {}


def _backup_assurance(req: dict) -> dict:
    from spoolwarden.backup.assurance import inspect_retained
    from spoolwarden.backup import BackupError
    mode = req.get("mode")
    if mode not in ("verify", "drill"):
        raise Refused(400, "Choose an integrity check or isolated restore.")
    try:
        return inspect_retained(req.get("name"), drill=mode == "drill")
    except (BackupError, OSError, tarfile.TarError, zlib.error, EOFError) as exc:
        raise Refused(400, "The retained backup could not be verified.") from exc


def _backup_open(req: dict) -> dict:
    from spoolwarden import backup
    name = req.get("name")
    if not isinstance(name, str):
        raise Refused(404, "no such backup")
    password = req.get("password")
    if password is not None and not isinstance(password, str):
        raise Refused(400, "password must be text")
    try:
        fd, download = backup.open_for_download(name, password)
    except backup.BackupError as e:
        raise Refused(404, str(e)) from None
    except (OSError, tarfile.TarError, zlib.error, EOFError) as e:
        raise Refused(500, f"the backup cannot be read ({type(e).__name__})") from None
    return {"download": download, "size": os.fstat(fd).st_size, "fd": fd}


_BKP_RULE = AccessRule(min_role="system.backups", allow_local_setup=True, step_up=False, allow_setup_code=True)
_ADMIN_RULE = AccessRule(min_role="administrator", allow_local_setup=True, step_up=False, allow_setup_code=True)

# Backup and restore requests accepted by the helper, with their validators and access rules.
OP_SPECS: tuple[OpSpec, ...] = (
    OpSpec("backup_keep", {"days": _n_int}, _BKP_RULE, _backup_keep, "settings.changed"),
    OpSpec("backup_password_set", {"password": _n_raw(1024)}, _ADMIN_RULE, _backup_password_set, "settings.changed"),
    OpSpec("backup_password_remove", {}, _ADMIN_RULE, _backup_password_remove, "settings.changed"),
    OpSpec("backup_list", {}, _BKP_RULE, _backup_list),
    OpSpec("backup_last", {}, AccessRule(), _backup_last),
    OpSpec("backup_assurance", {"name": _n_raw(255), "mode": _n_raw(10)}, _ADMIN_RULE, _backup_assurance),
    OpSpec("backup_open", {"name": _n_raw(255), "password": _n_raw(1024)}, _ADMIN_RULE, _backup_open),
    OpSpec("restore_pin", {}, _ADMIN_RULE, _restore_pin),
    OpSpec("restore_password", {"password": _n_raw(1024)}, _ADMIN_RULE, _restore_password),
    OpSpec("restore_forget", {}, _ADMIN_RULE, _restore_forget),
)
