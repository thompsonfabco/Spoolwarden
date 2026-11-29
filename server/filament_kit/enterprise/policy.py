"""Enterprise policy storage and validation (`etc/enterprise/enterprise.xml`)."""
from __future__ import annotations

import contextlib
import copy
import errno
import ipaddress
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import defusedxml.ElementTree as DET
from defusedxml import DefusedXmlException

from .. import config, demo, safe_fs

try:
    import fcntl
except ImportError:  # Windows: msvcrt byte lock fallback
    fcntl = None
    import msvcrt


class PolicyError(ValueError):
    """Raised when an enterprise policy file or change is invalid."""


TOGGLE_KEYS = (
    "multiuser_login",
    "setup_code_fallback",
    "rbac",
    "local_accounts",
    "ldap_sso",
    "saml_sso",
    "activity_audit",
    "cert_management",
    "allow_legacy_device_tokens",
    "mfa_enabled",
    "mfa_require_admins",
    "mfa_require_all_local",
    "siem_forwarding",
    "oidc_sso",
    "scim_enabled",
    "acme_enabled",
    "mtls_enabled",
)

# LDAP sync runs by default once LDAP is configured (the scheduler pass checks every user
# whenever ldap_sso is on and this is above 0). One place to change the default.
DEFAULT_LDAP_SYNC_INTERVAL_S = 3600

# Local audit retention in days; 0 = unset: the event store keeps events.keep_days (D8: turning the module on never
# shortens the history; an administrator who sets it gets the shorter of the two)
SIEM_RETENTION_DEFAULT_DAYS = 0

DEFAULTS: dict = {
    "toggles": {
        "multiuser_login": False,
        "setup_code_fallback": True,
        "rbac": False,
        "local_accounts": True,
        "ldap_sso": False,
        "saml_sso": False,
        "activity_audit": True,
        "cert_management": True,
        # Under multi-user login, tokens of devices paired before it are refused unless an administrator allows them
        # (then they get the role devices.legacy_role). The one place this default lives.
        "allow_legacy_device_tokens": False,
        "mfa_enabled": False,
        "mfa_require_admins": False,
        "mfa_require_all_local": False,
        "siem_forwarding": False,
        "oidc_sso": False,
        "scim_enabled": False,
        "acme_enabled": False,
        "mtls_enabled": False,
    },
    "sessions": {
        "browser_idle_s": 28800,
        "browser_abs_s": 86400,
        "client_sliding_s": 2592000,
        "client_abs_s": 7776000,
        "max_sessions_per_user": 10,
        # Client tokens issued to SAML/OIDC/LDAP sign-ins; defaults equal client_sliding_s/client_abs_s.
        "sso_client_sliding_s": 2592000,
        "sso_client_abs_s": 7776000,
    },
    "password": {
        "min_length": 12,
        "lock_max": 5,
        "lock_window_s": 600,
        "history_count": 5,
        "check_common": True,
        "max_age_days": 0,
        "ip_rate_max": 20,
        "ip_rate_window_s": 300,
    },
    "ldap": {
        "url": "",
        "starttls": False,
        "bind_dn": "",
        "base_dn": "",
        "user_filter": "(&(objectClass=person)(uid={username}))",
        "group_attr": "memberOf",
        "group_map": {},
        "group_rules": [],
        "nested_groups": False,
        "sync_interval_s": DEFAULT_LDAP_SYNC_INTERVAL_S,
        "default_role": "viewer",
        "jit_provision": True,
        "verify_tls": True,
    },
    "saml": {
        "sp_base_url": "",
        "idp_entity_id": "",
        "idp_sso_url": "",
        "idp_slo_url": "",
        "idp_cert_pem": "",
        "idp_certs_pem": [],
        "sign_requests": False,
        "role_attr": "groups",
        "group_map": {},
        "group_rules": [],
        "default_role": "viewer",
        "jit_provision": True,
    },
    "oidc": {
        "enabled": False,
        "issuer_url": "",
        "client_id": "",
        "redirect_uri": "",
        "scopes": "openid profile email groups",
        "groups_claim": "groups",
        "group_map": {},
        "group_rules": [],
        "default_role": "viewer",
        "jit_provision": True,
        "allow_private_ip": False,
    },
    "siem": {
        "syslog_host": "",
        "syslog_port": 6514,
        "syslog_tls": True,
        "webhook_url": "",
        "format": "json",
        "retention_days": SIEM_RETENTION_DEFAULT_DAYS,
        "allow_private_ip": False,
    },
    "acme": {
        "directory_url": "https://acme-v02.api.letsencrypt.org/directory",
        "email": "",
        "domains": [],
        "renew_days_before": 30,
        "allow_private_ip": False,
    },
    "network": {
        "trusted_proxies": [],
        "admin_allowlist": [],
        # host:port of an HTTP CONNECT proxy for the kit's outbound enterprise traffic ("" = none; egress.py)
        "egress_proxy": "",
    },
    # The role each kind of paired device is checked with while multi-user login or RBAC is on (api._rbac_denied).
    # Defaults: the least each device needs for its own job (rbac.DEVICE_ROLES); legacy = paired phones and PCs
    # (with multi-user login on, only those an administrator lets in), "device" (what the phone app and PC sync call).
    "devices": {
        "legacy_role": "device",
        "web_role": "device-web",
        "intake_role": "device-intake",
        "station_role": "device-station",
        "cli_role": "device-cli",
        "ha_role": "device-ha",
        # a Printer Station reader, whose calls the web unit makes for it (E14; api.READER_HEADER)
        "reader_role": "device-reader",
    },
}

DEVICE_ROLE_KEYS = tuple(DEFAULTS["devices"])
# F-109: the device kinds whose role may never be administrator-class (rbac.is_admin_role): the internet-facing web
# unit, the phone web app, Weigh Stations and the command line's own pairing have no administration to do. Legacy
# phones and Home Assistant may be given one by an administrator; it then meets the admin allow-list (api._authed).
NO_ADMIN_DEVICE_ROLE_KEYS = ("web_role", "intake_role", "station_role", "cli_role")


def device_role_problem(devices: dict) -> str | None:
    """Why the `devices` section may not be saved, or None: a role id that does not exist, or a kind of
    NO_ADMIN_DEVICE_ROLE_KEYS given an administrator-class role. Checked by every writer of the section
    (validate_policy_change, `enterprise devices`); rbac.create_role/update_role keep it true afterwards, and
    api._authed refuses at request time (F-109, E8b)."""
    from . import rbac
    for key in DEVICE_ROLE_KEYS:
        role = str((devices or {}).get(key) or "").strip().lower()
        if role and rbac.get_role(role) is None:
            return f"devices.{key} names no role {role!r}"
    for key in NO_ADMIN_DEVICE_ROLE_KEYS:
        role = str((devices or {}).get(key) or "").strip().lower()
        if role and rbac.is_admin_role(role):
            return f"devices.{key} cannot be the administrator-class role {role!r}"
    return None

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}


def _thread_lock_for(path: Path) -> threading.RLock:
    key = path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


def _win_lock(lk) -> None:
    deadline = time.monotonic() + 60.0
    while True:
        lk.seek(0)
        try:
            msvcrt.locking(lk.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.005)


def _flock(fd: int, how: int, where: Path) -> None:
    """flock; as root bounded by safe_fs.ROOT_LOCK_WAIT_S and then safe_fs.LockWaitExpired (not an OSError: the
    operation fails, no caller takes it for success), so a service-user process holding a lock (one handed to it by an
    older release) cannot stall root's break-glass commands for good (F-077, E9)."""
    safe_fs.flock(fd, how, where)


def _give_by_table(path: Path, fd: int) -> bool:
    """Give the open file or folder `fd` the owner (as root), group and mode perms.TABLE has for `path`; False (nothing
    done) when the table has no entry for it."""
    from .. import perms
    key = perms.key_of(path)
    if not perms.supported() or perms.lookup(key) is None:
        return False
    perms.apply(key, fd)
    return True


def _give_dir_by_table(folder: Path, dfd: int) -> bool:
    """_give_by_table for the folder of the descriptor `dfd` (a search descriptor: reopened to read it)."""
    from .. import perms
    if not perms.supported() or perms.lookup(perms.key_of(folder)) is None:
        return False
    rfd = safe_fs.reopen_dir(dfd, folder)
    try:
        return _give_by_table(folder, rfd)
    finally:
        os.close(rfd)


@contextlib.contextmanager
def _locked_file(path: Path, *, readonly: bool = False):
    """Acquire an in-process RLock and an OS-level flock/msvcrt lock on `path.with_suffix('.lock')`."""
    tlock = _thread_lock_for(path)
    with tlock:
        lock_path = path.with_suffix(".lock")
        if safe_fs.supported():
            # POSIX: the folder is walked from its trusted root and the lock opened through its descriptor, so a
            # link or a hard link the service user put in state/enterprise is refused, never followed (F-001)
            try:
                dfd = safe_fs.open_dir_of(lock_path.parent, create=not readonly)
                try:
                    if not readonly:
                        try:
                            _give_dir_by_table(lock_path.parent, dfd)
                        except OSError:
                            pass
                    if readonly:
                        fd = safe_fs.open_file(dfd, lock_path.name, os.O_RDONLY, where=lock_path)
                    else:
                        fd = safe_fs.open_file(dfd, lock_path.name, os.O_RDWR | os.O_CREAT, 0o600, where=lock_path)
                finally:
                    os.close(dfd)
            except OSError as exc:
                if not readonly or isinstance(exc, safe_fs.Refused):
                    raise
                if isinstance(exc, (FileNotFoundError, PermissionError)) or exc.errno in (
                    errno.ENOENT,
                    errno.EROFS,
                    errno.EACCES,
                    errno.EPERM,
                ):
                    yield
                    return
                raise
            if not readonly:
                try:
                    if not _give_by_table(lock_path, fd):   # a lock in /etc stays root's (F-077), one in state/ the kit's
                        _chown_kit_state(lock_path)
                except OSError:
                    pass
            mode = "rb" if readonly else "r+b"
        elif readonly:
            try:
                fd = os.open(lock_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except OSError as exc:
                if isinstance(exc, (FileNotFoundError, PermissionError)) or exc.errno in (
                    errno.ENOENT,
                    errno.EROFS,
                    errno.EACCES,
                    errno.EPERM,
                ):
                    yield
                    return
                raise
            mode = "rb"
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                _chown_kit_state(lock_path)
            except OSError:
                pass
            mode = "r+b"
        with os.fdopen(fd, mode) as lk:
            win_locked = False
            if fcntl is not None:
                _flock(lk.fileno(), fcntl.LOCK_SH if readonly else fcntl.LOCK_EX, lock_path)
            elif not readonly:
                _win_lock(lk)
                win_locked = True
            try:
                yield
            finally:
                if fcntl is None and win_locked:
                    lk.seek(0)
                    msvcrt.locking(lk.fileno(), msvcrt.LK_UNLCK, 1)


def _read_nofollow(path: Path, max_bytes: int = 1024 * 1024) -> bytes:
    if safe_fs.supported():
        try:
            dfd = safe_fs.open_dir_of(path.parent)
        except FileNotFoundError:
            return b""
        try:
            fd = safe_fs.open_file(dfd, path.name, os.O_RDONLY, where=path)
        except FileNotFoundError:
            return b""
        finally:
            os.close(dfd)
        with os.fdopen(fd, "rb") as fh:
            return fh.read(max_bytes)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return b""
    with os.fdopen(fd, "rb") as fh:
        return fh.read(max_bytes)


def _tighten_win_acl(dest: Path) -> None:
    """Best-effort Windows DACL tightening for sensitive files; skips under pytest."""
    if os.name != "nt" or "PYTEST_CURRENT_TEST" in os.environ:
        return
    icacls = shutil.which("icacls")
    if not icacls:
        return
    grants = ["*S-1-5-18:(F)", "*S-1-5-32-544:(F)"]
    user = os.environ.get("USERNAME", "").strip()
    if user:
        grants.append(f"{user}:(F)")
    try:
        subprocess.run(
            [icacls, str(dest), "/inheritance:r", "/grant:r", *grants],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except Exception:
        pass


def _chgrp_kit(path: Path) -> None:
    """Best-effort chgrp to `filament-kit` on POSIX so the service can read 0640 root-written files."""
    if os.name == "nt":
        return
    try:
        import grp

        gid = grp.getgrnam("filament-kit").gr_gid
        if safe_fs.supported():
            safe_fs.change(path, gid=gid)       # through a descriptor: never a link's target (F-001)
        else:
            os.chown(path, -1, gid)
    except (ImportError, KeyError, PermissionError, OSError):
        pass


def _chown_kit_state(path: Path) -> None:
    """Best-effort chown to `filament-kit:filament-kit` when running as root on POSIX. Through descriptors from the
    state folder down (safe_fs.change): a symlinked or hard-linked name there is refused, never followed (F-001)."""
    if os.name == "nt":
        return
    try:
        if os.geteuid() != 0:
            return
        import grp
        import pwd

        if not safe_fs.below(path, config.paths().state):
            return                  # root's own file (a lock in /etc): never the service user's (F-077)
        uid = pwd.getpwnam("filament-kit").pw_uid
        gid = grp.getgrnam("filament-kit").gr_gid
        state_ent = config.paths().state / "enterprise"
        try:
            if safe_fs.below(path.parent, state_ent):
                safe_fs.change(path.parent, uid=uid, gid=gid)
        except OSError:
            pass
        safe_fs.change(path, uid=uid, gid=gid)
    except (AttributeError, ImportError, KeyError, PermissionError, OSError):
        pass


def _kit_gid() -> int | None:
    try:
        import grp

        return grp.getgrnam("filament-kit").gr_gid
    except (ImportError, KeyError):
        return None


def _write_atomic_fd(dest: Path, data: bytes, mode: int) -> None:
    """POSIX `_write_atomic`: every step through the descriptor of `dest`'s folder, reached from its trusted root
    without following a link (safe_fs); the temporary file is made O_EXCL | O_NOFOLLOW and renamed within that folder,
    never over a link or a hard-linked file (F-001). A file and folder perms.TABLE names get its owner, group and mode
    (the settings folder keeps its setgid bit: F-075); `mode` is for a file the table does not name."""
    from .. import perms
    key = perms.key_of(dest)
    perm = perms.lookup(key)
    dfd = safe_fs.open_dir_of(dest.parent, create=True)
    tmp_name = f"{dest.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    made = False
    try:
        gid = _kit_gid() if mode == 0o640 and perm is None else None
        try:
            folder_done = _give_dir_by_table(dest.parent, dfd)
        except OSError:
            folder_done = True
        if mode == 0o640 and not folder_done:
            try:
                rfd = safe_fs.reopen_dir(dfd, dest.parent)
                try:
                    os.fchmod(rfd, 0o750)
                    if gid is not None:
                        try:
                            os.fchown(rfd, -1, gid)
                        except OSError:
                            pass
                finally:
                    os.close(rfd)
            except OSError:
                pass
        fmode = perm.mode if perm is not None else mode
        fd = safe_fs.open_file(dfd, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, fmode,
                               where=dest.parent / tmp_name)
        made = True
        with os.fdopen(fd, "wb") as fh:
            if perm is not None:
                perms.apply(key, fh.fileno())
            else:
                os.fchmod(fh.fileno(), mode)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
            if gid is not None:
                try:
                    os.fchown(fh.fileno(), -1, gid)
                except OSError:
                    pass
        safe_fs.replace(dfd, tmp_name, dest.name, where=dest)
        made = False
    except BaseException:
        if made:
            try:
                os.unlink(tmp_name, dir_fd=dfd)
            except OSError:
                pass
        raise
    finally:
        os.close(dfd)
    if perm is None:
        is_state_target = mode == 0o640 and dest.name in (
            "sessions.xml",
            "lockouts.xml",
            "mfa_state.xml",
            "sa_usage.xml",
        )
        if not is_state_target:
            is_state_target = safe_fs.below(dest.parent, config.paths().state)
        if is_state_target:
            _chown_kit_state(dest)
    if dest.name in ("enterprise.xml", "roles.xml", "sessions.xml"):
        try:
            from .. import web_access

            web_access.reapply_enterprise_file_acl(dest)
        except Exception:
            pass


def _write_atomic(dest: Path, data: bytes, mode: int = 0o600) -> None:
    if safe_fs.supported():
        _write_atomic_fd(dest, data, mode)
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt" and mode == 0o640:
        try:
            os.chmod(dest.parent, 0o750)
        except OSError:
            pass
        _chgrp_kit(dest.parent)
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        if os.name == "nt":
            tmp.write_bytes(data)
        else:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
            with os.fdopen(fd, "wb") as fh:
                os.fchmod(fh.fileno(), mode)
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if mode == 0o640:
                _chgrp_kit(tmp)
        for tries in range(50):
            try:
                os.replace(tmp, dest)
                break
            except PermissionError:
                if os.name != "nt" or tries == 49:
                    raise
                time.sleep(0.02)
        if os.name != "nt":
            is_state_target = mode == 0o640 and dest.name in (
                "sessions.xml",
                "lockouts.xml",
                "mfa_state.xml",
                "sa_usage.xml",
            )
            if not is_state_target:
                try:
                    state_root = config.paths().state.resolve()
                    is_state_target = state_root in dest.resolve().parents
                except OSError:
                    is_state_target = False
            if is_state_target:
                _chown_kit_state(dest)
            if dest.name in ("enterprise.xml", "roles.xml", "sessions.xml"):
                try:
                    from .. import web_access

                    web_access.reapply_enterprise_file_acl(dest)
                except Exception:
                    pass
        if os.name == "nt" and mode <= 0o600:
            _tighten_win_acl(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _policy_path() -> Path:
    return demo.where(config.paths().etc / "enterprise" / "enterprise.xml", "enterprise/enterprise.xml")


def _parse_bool(val: object, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def _parse_int(val: object, default: int, minimum: int = 1) -> int:
    try:
        parsed = int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(minimum, parsed)


def _normalize_group_rules(raw_rules: object) -> list[dict[str, str]]:
    if not isinstance(raw_rules, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        grp = str(item.get("group", "")).strip()
        role = str(item.get("role", "")).strip()
        if grp and role:
            out.append({"group": grp, "role": role})
    return out


def _normalize_str_list(raw_list: object) -> list[str]:
    if not isinstance(raw_list, list):
        return []
    return [str(v).strip() for v in raw_list if v is not None and str(v).strip()]


_DEVICE_ROLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")   # a role id, as rbac's


def _normalize_policy(data: dict | None) -> dict:
    out = copy.deepcopy(DEFAULTS)
    if not isinstance(data, dict):
        return out

    raw_toggles = data.get("toggles")
    if isinstance(raw_toggles, dict):
        for key in TOGGLE_KEYS:
            if key in raw_toggles:
                out["toggles"][key] = _parse_bool(raw_toggles[key], out["toggles"][key])

    raw_sessions = data.get("sessions")
    if isinstance(raw_sessions, dict):
        for key, default in DEFAULTS["sessions"].items():
            if key in raw_sessions:
                minimum = 1 if key == "max_sessions_per_user" else 60
                out["sessions"][key] = _parse_int(raw_sessions[key], default, minimum=minimum)

    raw_pw = data.get("password")
    if isinstance(raw_pw, dict):
        out["password"]["min_length"] = _parse_int(raw_pw.get("min_length"), DEFAULTS["password"]["min_length"], minimum=8)
        out["password"]["lock_max"] = _parse_int(raw_pw.get("lock_max"), DEFAULTS["password"]["lock_max"], minimum=1)
        out["password"]["lock_window_s"] = _parse_int(raw_pw.get("lock_window_s"), DEFAULTS["password"]["lock_window_s"], minimum=10)
        out["password"]["history_count"] = _parse_int(raw_pw.get("history_count"), DEFAULTS["password"]["history_count"], minimum=0)
        if "check_common" in raw_pw:
            out["password"]["check_common"] = _parse_bool(raw_pw["check_common"], DEFAULTS["password"]["check_common"])
        out["password"]["max_age_days"] = _parse_int(raw_pw.get("max_age_days"), DEFAULTS["password"]["max_age_days"], minimum=0)
        out["password"]["ip_rate_max"] = _parse_int(raw_pw.get("ip_rate_max"), DEFAULTS["password"]["ip_rate_max"], minimum=1)
        out["password"]["ip_rate_window_s"] = _parse_int(raw_pw.get("ip_rate_window_s"), DEFAULTS["password"]["ip_rate_window_s"], minimum=10)

    raw_ldap = data.get("ldap")
    if isinstance(raw_ldap, dict):
        for key in ("url", "bind_dn", "base_dn", "user_filter", "group_attr", "default_role"):
            if key in raw_ldap and raw_ldap[key] is not None:
                out["ldap"][key] = str(raw_ldap[key])
        for key in ("starttls", "jit_provision", "verify_tls", "nested_groups"):
            if key in raw_ldap:
                out["ldap"][key] = _parse_bool(raw_ldap[key], out["ldap"][key])
        if "sync_interval_s" in raw_ldap:
            out["ldap"]["sync_interval_s"] = _parse_int(raw_ldap["sync_interval_s"], DEFAULTS["ldap"]["sync_interval_s"], minimum=0)
        if isinstance(raw_ldap.get("group_map"), dict):
            out["ldap"]["group_map"] = {
                str(k): str(v) for k, v in raw_ldap["group_map"].items() if str(k).strip() and str(v).strip()
            }
        if "group_rules" in raw_ldap:
            out["ldap"]["group_rules"] = _normalize_group_rules(raw_ldap["group_rules"])

    raw_saml = data.get("saml")
    if isinstance(raw_saml, dict):
        for key in ("sp_base_url", "idp_entity_id", "idp_sso_url", "idp_slo_url", "idp_cert_pem", "role_attr", "default_role"):
            if key in raw_saml and raw_saml[key] is not None:
                out["saml"][key] = str(raw_saml[key])
        for key in ("jit_provision", "sign_requests"):
            if key in raw_saml:
                out["saml"][key] = _parse_bool(raw_saml[key], out["saml"][key])
        if isinstance(raw_saml.get("group_map"), dict):
            out["saml"]["group_map"] = {
                str(k): str(v) for k, v in raw_saml["group_map"].items() if str(k).strip() and str(v).strip()
            }
        if "group_rules" in raw_saml:
            out["saml"]["group_rules"] = _normalize_group_rules(raw_saml["group_rules"])
        if "idp_certs_pem" in raw_saml:
            out["saml"]["idp_certs_pem"] = _normalize_str_list(raw_saml["idp_certs_pem"])
        if not out["saml"]["idp_certs_pem"] and out["saml"]["idp_cert_pem"].strip():
            out["saml"]["idp_certs_pem"] = [out["saml"]["idp_cert_pem"].strip()]
        elif out["saml"]["idp_certs_pem"] and not out["saml"]["idp_cert_pem"].strip():
            out["saml"]["idp_cert_pem"] = out["saml"]["idp_certs_pem"][0]

    raw_oidc = data.get("oidc")
    if isinstance(raw_oidc, dict):
        for key in ("issuer_url", "client_id", "redirect_uri", "scopes", "groups_claim", "default_role"):
            if key in raw_oidc and raw_oidc[key] is not None:
                out["oidc"][key] = str(raw_oidc[key])
        for key in ("enabled", "jit_provision", "allow_private_ip"):
            if key in raw_oidc:
                out["oidc"][key] = _parse_bool(raw_oidc[key], out["oidc"][key])
        if isinstance(raw_oidc.get("group_map"), dict):
            out["oidc"]["group_map"] = {
                str(k): str(v) for k, v in raw_oidc["group_map"].items() if str(k).strip() and str(v).strip()
            }
        if "group_rules" in raw_oidc:
            out["oidc"]["group_rules"] = _normalize_group_rules(raw_oidc["group_rules"])

    raw_siem = data.get("siem")
    if isinstance(raw_siem, dict):
        for key in ("syslog_host", "webhook_url", "format"):
            if key in raw_siem and raw_siem[key] is not None:
                out["siem"][key] = str(raw_siem[key])
        for key in ("syslog_tls", "allow_private_ip"):
            if key in raw_siem:
                out["siem"][key] = _parse_bool(raw_siem[key], out["siem"][key])
        if "syslog_port" in raw_siem:
            out["siem"]["syslog_port"] = _parse_int(raw_siem["syslog_port"], DEFAULTS["siem"]["syslog_port"], minimum=1)
        if "retention_days" in raw_siem:
            out["siem"]["retention_days"] = _parse_int(raw_siem["retention_days"], DEFAULTS["siem"]["retention_days"], minimum=0)

    raw_acme = data.get("acme")
    if isinstance(raw_acme, dict):
        for key in ("directory_url", "email"):
            if key in raw_acme and raw_acme[key] is not None:
                out["acme"][key] = str(raw_acme[key])
        if "allow_private_ip" in raw_acme:
            out["acme"]["allow_private_ip"] = _parse_bool(raw_acme["allow_private_ip"], out["acme"]["allow_private_ip"])
        if "renew_days_before" in raw_acme:
            out["acme"]["renew_days_before"] = _parse_int(raw_acme["renew_days_before"], DEFAULTS["acme"]["renew_days_before"], minimum=1)
        if "domains" in raw_acme:
            out["acme"]["domains"] = _normalize_str_list(raw_acme["domains"])

    raw_net = data.get("network")
    if isinstance(raw_net, dict):
        for key in ("trusted_proxies", "admin_allowlist"):
            if key in raw_net:
                entries = _normalize_str_list(raw_net[key])
                norm_entries: list[str] = []
                for entry in entries:
                    try:
                        net = ipaddress.ip_network(entry, strict=False)
                    except ValueError as exc:
                        raise PolicyError(f"Invalid CIDR in network.{key}: {entry!r}") from exc
                    if key == "trusted_proxies" and net.prefixlen == 0:
                        raise PolicyError(f"Wildcard CIDR {entry!r} is not allowed in network.trusted_proxies")
                    norm_entries.append(str(net))
                out["network"][key] = norm_entries
        if "egress_proxy" in raw_net:
            from .egress import parse_proxy
            try:
                proxy = parse_proxy(raw_net["egress_proxy"])
            except ValueError as exc:
                raise PolicyError(f"Invalid network.egress_proxy: {exc}") from exc
            out["network"]["egress_proxy"] = "" if proxy is None else str(raw_net["egress_proxy"]).strip()

    raw_dev = data.get("devices")
    if isinstance(raw_dev, dict):
        for key in DEVICE_ROLE_KEYS:
            if key in raw_dev and raw_dev[key] is not None:
                val = str(raw_dev[key]).strip().lower()
                if not _DEVICE_ROLE_RE.match(val):
                    raise PolicyError(f"Invalid role id in devices.{key}: {raw_dev[key]!r}")
                out["devices"][key] = val

    return out


def _parse_group_rules_xml(parent: ET.Element) -> list[dict[str, str]]:
    gr_el = parent.find("group_rules")
    if gr_el is None:
        return []
    rules: list[dict[str, str]] = []
    for e in gr_el:
        if e.tag not in ("rule", "entry"):
            continue
        grp = e.attrib.get("group", "").strip()
        role = e.attrib.get("role", "").strip()
        if grp and role:
            rules.append({"group": grp, "role": role})
    return rules


def _parse_xml(raw: bytes) -> dict:
    if not raw.strip():
        return copy.deepcopy(DEFAULTS)
    try:
        root = DET.fromstring(raw)
    except (DefusedXmlException, ET.ParseError) as exc:
        raise PolicyError(f"Malformed enterprise policy XML: {exc}") from exc
    if root.tag != "enterprise-policy":
        raise PolicyError("Invalid enterprise policy root element")

    data: dict = {
        "toggles": {},
        "sessions": {},
        "password": {},
        "ldap": {},
        "saml": {},
        "oidc": {},
        "siem": {},
        "acme": {},
        "network": {},
    }

    toggles_el = root.find("toggles")
    if toggles_el is not None:
        for child in toggles_el.findall("toggle"):
            name = child.attrib.get("name", "")
            if name in TOGGLE_KEYS:
                data["toggles"][name] = child.attrib.get("value", "")

    sess_el = root.find("sessions")
    if sess_el is not None:
        for key in DEFAULTS["sessions"]:
            if key in sess_el.attrib:
                data["sessions"][key] = sess_el.attrib[key]

    pw_el = root.find("password")
    if pw_el is not None:
        for key in DEFAULTS["password"]:
            if key in pw_el.attrib:
                data["password"][key] = pw_el.attrib[key]

    ldap_el = root.find("ldap")
    if ldap_el is not None:
        for key in ("url", "starttls", "bind_dn", "base_dn", "user_filter", "group_attr", "nested_groups", "sync_interval_s", "default_role", "jit_provision", "verify_tls"):
            if key in ldap_el.attrib:
                data["ldap"][key] = ldap_el.attrib[key]
        gm_el = ldap_el.find("group_map")
        if gm_el is not None:
            data["ldap"]["group_map"] = {
                e.attrib["group"]: e.attrib["role"]
                for e in gm_el.findall("entry")
                if e.attrib.get("group") and e.attrib.get("role")
            }
        if ldap_el.find("group_rules") is not None:
            data["ldap"]["group_rules"] = _parse_group_rules_xml(ldap_el)

    saml_el = root.find("saml")
    if saml_el is not None:
        for key in ("sp_base_url", "idp_entity_id", "idp_sso_url", "idp_slo_url", "sign_requests", "role_attr", "default_role", "jit_provision"):
            if key in saml_el.attrib:
                data["saml"][key] = saml_el.attrib[key]
        cert_el = saml_el.find("idp_cert_pem")
        if cert_el is not None and cert_el.text is not None:
            data["saml"]["idp_cert_pem"] = cert_el.text
        certs_el = saml_el.find("idp_certs_pem")
        if certs_el is not None:
            data["saml"]["idp_certs_pem"] = [
                c.text.strip() for c in certs_el.findall("cert") if c.text and c.text.strip()
            ]
        gm_el = saml_el.find("group_map")
        if gm_el is not None:
            data["saml"]["group_map"] = {
                e.attrib["group"]: e.attrib["role"]
                for e in gm_el.findall("entry")
                if e.attrib.get("group") and e.attrib.get("role")
            }
        if saml_el.find("group_rules") is not None:
            data["saml"]["group_rules"] = _parse_group_rules_xml(saml_el)

    oidc_el = root.find("oidc")
    if oidc_el is not None:
        for key in ("enabled", "issuer_url", "client_id", "redirect_uri", "scopes", "groups_claim", "default_role", "jit_provision", "allow_private_ip"):
            if key in oidc_el.attrib:
                data["oidc"][key] = oidc_el.attrib[key]
        gm_el = oidc_el.find("group_map")
        if gm_el is not None:
            data["oidc"]["group_map"] = {
                e.attrib["group"]: e.attrib["role"]
                for e in gm_el.findall("entry")
                if e.attrib.get("group") and e.attrib.get("role")
            }
        if oidc_el.find("group_rules") is not None:
            data["oidc"]["group_rules"] = _parse_group_rules_xml(oidc_el)

    siem_el = root.find("siem")
    if siem_el is not None:
        for key in DEFAULTS["siem"]:
            if key in siem_el.attrib:
                data["siem"][key] = siem_el.attrib[key]

    acme_el = root.find("acme")
    if acme_el is not None:
        for key in ("directory_url", "email", "renew_days_before", "allow_private_ip"):
            if key in acme_el.attrib:
                data["acme"][key] = acme_el.attrib[key]
        domains_el = acme_el.find("domains")
        if domains_el is not None:
            data["acme"]["domains"] = [
                d.text.strip() for d in domains_el.findall("domain") if d.text and d.text.strip()
            ]

    net_el = root.find("network")
    if net_el is not None:
        for key in ("trusted_proxies", "admin_allowlist"):
            sub_el = net_el.find(key)
            if sub_el is not None:
                data["network"][key] = [
                    e.text.strip() for e in sub_el.findall("entry") if e.text and e.text.strip()
                ]
        proxy_el = net_el.find("egress_proxy")
        if proxy_el is not None:
            data["network"]["egress_proxy"] = (proxy_el.text or "").strip()

    dev_el = root.find("devices")
    if dev_el is not None:
        data["devices"] = {key: dev_el.attrib[key] for key in DEVICE_ROLE_KEYS if key in dev_el.attrib}

    return _normalize_policy(data)


def _strip_ctrl(val: str | None, *, keep_newlines: bool = False) -> str:
    """Strip XML-illegal ASCII control characters (ord < 0x20)."""
    if keep_newlines:
        return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20 or ch in ("\n", "\r"))
    return "".join(ch for ch in str(val or "") if ord(ch) >= 0x20)


def _render_group_rules(lines: list[str], rules: list[dict], indent: str = "    ") -> None:
    lines.append(f"{indent}<group_rules>")
    for rule in rules:
        lines.append(
            f"{indent}  <rule group={quoteattr(_strip_ctrl(rule['group']))} role={quoteattr(_strip_ctrl(rule['role']))}/>"
        )
    lines.append(f"{indent}</group_rules>")


def _render_xml(pol: dict) -> bytes:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', '<enterprise-policy version="1">']
    lines.append("  <toggles>")
    for key in TOGGLE_KEYS:
        val = "true" if pol["toggles"].get(key) else "false"
        lines.append(f"    <toggle name={quoteattr(_strip_ctrl(key))} value={quoteattr(val)}/>")
    lines.append("  </toggles>")

    s = pol["sessions"]
    lines.append(
        f'  <sessions browser_idle_s={quoteattr(str(int(s["browser_idle_s"])))} '
        f'browser_abs_s={quoteattr(str(int(s["browser_abs_s"])))} '
        f'client_sliding_s={quoteattr(str(int(s["client_sliding_s"])))} '
        f'client_abs_s={quoteattr(str(int(s["client_abs_s"])))} '
        f'max_sessions_per_user={quoteattr(str(int(s["max_sessions_per_user"])))} '
        f'sso_client_sliding_s={quoteattr(str(int(s["sso_client_sliding_s"])))} '
        f'sso_client_abs_s={quoteattr(str(int(s["sso_client_abs_s"])))}/>'
    )

    p = pol["password"]
    lines.append(
        f'  <password min_length={quoteattr(str(int(p["min_length"])))} '
        f'lock_max={quoteattr(str(int(p["lock_max"])))} '
        f'lock_window_s={quoteattr(str(int(p["lock_window_s"])))} '
        f'history_count={quoteattr(str(int(p["history_count"])))} '
        f'check_common={quoteattr("true" if p["check_common"] else "false")} '
        f'max_age_days={quoteattr(str(int(p["max_age_days"])))} '
        f'ip_rate_max={quoteattr(str(int(p["ip_rate_max"])))} '
        f'ip_rate_window_s={quoteattr(str(int(p["ip_rate_window_s"])))}/>'
    )

    ld = pol["ldap"]
    lines.append(
        f'  <ldap url={quoteattr(_strip_ctrl(ld["url"]))} '
        f'starttls={quoteattr("true" if ld["starttls"] else "false")} '
        f'bind_dn={quoteattr(_strip_ctrl(ld["bind_dn"]))} '
        f'base_dn={quoteattr(_strip_ctrl(ld["base_dn"]))} '
        f'user_filter={quoteattr(_strip_ctrl(ld["user_filter"]))} '
        f'group_attr={quoteattr(_strip_ctrl(ld["group_attr"]))} '
        f'nested_groups={quoteattr("true" if ld["nested_groups"] else "false")} '
        f'sync_interval_s={quoteattr(str(int(ld["sync_interval_s"])))} '
        f'default_role={quoteattr(_strip_ctrl(ld["default_role"]))} '
        f'jit_provision={quoteattr("true" if ld["jit_provision"] else "false")} '
        f'verify_tls={quoteattr("true" if ld["verify_tls"] else "false")}>'
    )
    lines.append("    <group_map>")
    for grp, role in ld.get("group_map", {}).items():
        lines.append(f"      <entry group={quoteattr(_strip_ctrl(grp))} role={quoteattr(_strip_ctrl(role))}/>")
    lines.append("    </group_map>")
    _render_group_rules(lines, ld.get("group_rules", []))
    lines.append("  </ldap>")

    sm = pol["saml"]
    lines.append(
        f'  <saml sp_base_url={quoteattr(_strip_ctrl(sm["sp_base_url"]))} '
        f'idp_entity_id={quoteattr(_strip_ctrl(sm["idp_entity_id"]))} '
        f'idp_sso_url={quoteattr(_strip_ctrl(sm["idp_sso_url"]))} '
        f'idp_slo_url={quoteattr(_strip_ctrl(sm["idp_slo_url"]))} '
        f'sign_requests={quoteattr("true" if sm["sign_requests"] else "false")} '
        f'role_attr={quoteattr(_strip_ctrl(sm["role_attr"]))} '
        f'default_role={quoteattr(_strip_ctrl(sm["default_role"]))} '
        f'jit_provision={quoteattr("true" if sm["jit_provision"] else "false")}>'
    )
    lines.append(f"    <idp_cert_pem>{escape(_strip_ctrl(sm.get('idp_cert_pem', ''), keep_newlines=True))}</idp_cert_pem>")
    lines.append("    <idp_certs_pem>")
    for cert in sm.get("idp_certs_pem", []):
        lines.append(f"      <cert>{escape(_strip_ctrl(cert, keep_newlines=True))}</cert>")
    lines.append("    </idp_certs_pem>")
    lines.append("    <group_map>")
    for grp, role in sm.get("group_map", {}).items():
        lines.append(f"      <entry group={quoteattr(_strip_ctrl(grp))} role={quoteattr(_strip_ctrl(role))}/>")
    lines.append("    </group_map>")
    _render_group_rules(lines, sm.get("group_rules", []))
    lines.append("  </saml>")

    oc = pol["oidc"]
    lines.append(
        f'  <oidc enabled={quoteattr("true" if oc["enabled"] else "false")} '
        f'issuer_url={quoteattr(_strip_ctrl(oc["issuer_url"]))} '
        f'client_id={quoteattr(_strip_ctrl(oc["client_id"]))} '
        f'redirect_uri={quoteattr(_strip_ctrl(oc["redirect_uri"]))} '
        f'scopes={quoteattr(_strip_ctrl(oc["scopes"]))} '
        f'groups_claim={quoteattr(_strip_ctrl(oc["groups_claim"]))} '
        f'default_role={quoteattr(_strip_ctrl(oc["default_role"]))} '
        f'jit_provision={quoteattr("true" if oc["jit_provision"] else "false")} '
        f'allow_private_ip={quoteattr("true" if oc["allow_private_ip"] else "false")}>'
    )
    lines.append("    <group_map>")
    for grp, role in oc.get("group_map", {}).items():
        lines.append(f"      <entry group={quoteattr(_strip_ctrl(grp))} role={quoteattr(_strip_ctrl(role))}/>")
    lines.append("    </group_map>")
    _render_group_rules(lines, oc.get("group_rules", []))
    lines.append("  </oidc>")

    si = pol["siem"]
    lines.append(
        f'  <siem syslog_host={quoteattr(_strip_ctrl(si["syslog_host"]))} '
        f'syslog_port={quoteattr(str(int(si["syslog_port"])))} '
        f'syslog_tls={quoteattr("true" if si["syslog_tls"] else "false")} '
        f'webhook_url={quoteattr(_strip_ctrl(si["webhook_url"]))} '
        f'format={quoteattr(_strip_ctrl(si["format"]))} '
        f'retention_days={quoteattr(str(int(si["retention_days"])))} '
        f'allow_private_ip={quoteattr("true" if si["allow_private_ip"] else "false")}/>'
    )

    ac = pol["acme"]
    lines.append(
        f'  <acme directory_url={quoteattr(_strip_ctrl(ac["directory_url"]))} '
        f'email={quoteattr(_strip_ctrl(ac["email"]))} '
        f'renew_days_before={quoteattr(str(int(ac["renew_days_before"])))} '
        f'allow_private_ip={quoteattr("true" if ac["allow_private_ip"] else "false")}>'
    )
    lines.append("    <domains>")
    for dom in ac.get("domains", []):
        lines.append(f"      <domain>{escape(_strip_ctrl(dom))}</domain>")
    lines.append("    </domains>")
    lines.append("  </acme>")

    nw = pol["network"]
    lines.append("  <network>")
    for key in ("trusted_proxies", "admin_allowlist"):
        lines.append(f"    <{key}>")
        for val in nw.get(key, []):
            lines.append(f"      <entry>{escape(_strip_ctrl(val))}</entry>")
        lines.append(f"    </{key}>")
    if nw.get("egress_proxy"):
        lines.append(f"    <egress_proxy>{escape(_strip_ctrl(nw['egress_proxy']))}</egress_proxy>")
    lines.append("  </network>")

    dv = pol.get("devices") or DEFAULTS["devices"]
    lines.append("  <devices " + " ".join(
        f"{key}={quoteattr(_strip_ctrl(dv.get(key, DEFAULTS['devices'][key])))}" for key in DEVICE_ROLE_KEYS) + "/>")

    lines.append("</enterprise-policy>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def load_policy() -> dict:
    """Load the enterprise policy from XML, returning defaults if not yet created."""
    path = _policy_path()
    try:
        os.stat(path)
    except FileNotFoundError:
        return copy.deepcopy(DEFAULTS)
    except OSError as exc:
        raise PolicyError(f"Failed to access enterprise policy {path}: {exc}") from exc
    try:
        with _locked_file(path, readonly=True):
            raw = _read_nofollow(path)
    except OSError as exc:
        raise PolicyError(f"Failed to read enterprise policy {path}: {exc}") from exc
    return _parse_xml(raw)


def save_policy(data: dict) -> dict:
    """Normalize and atomically persist the enterprise policy."""
    pol = _normalize_policy(data)
    path = _policy_path()
    with _locked_file(path):
        _write_atomic(path, _render_xml(pol), 0o640)
    return pol


def get_toggles() -> dict[str, bool]:
    """Return the current boolean feature toggles."""
    pol = load_policy()
    return {key: bool(pol["toggles"].get(key, DEFAULTS["toggles"][key])) for key in TOGGLE_KEYS}


def admin_login_path_exists(toggles: dict, users: list[dict]) -> bool:
    """True when some active `administrator` signs in by a method `toggles` leaves on: a local account with
    local_accounts on, or an LDAP/SAML/OIDC account with that sign-in on (SSO logins and LDAP sync keep an admin
    role given on the Hub, so such an account stays an administrator)."""
    login_sources = {
        src
        for src, on in (
            ("local", toggles.get("local_accounts")),
            ("ldap", toggles.get("ldap_sso")),
            ("saml", toggles.get("saml_sso")),
            ("oidc", toggles.get("oidc_sso")),
        )
        if on
    }
    return any(
        u.get("active", True) and u.get("role") == "administrator" and (u.get("source") or "local") in login_sources
        for u in users
    )


def admin_login_lost(toggles: dict, users: list[dict]) -> bool:
    """True when multi-user login is on and no active administrator in `users` could sign in under `toggles`: no
    enabled sign-in method (admin_login_path_exists) and no setup code standing in for one. The code counts only as
    setup_code_fallback_effective says (off once an administrator exists, I4), never the raw policy toggle."""
    return bool(
        toggles.get("multiuser_login")
        and not setup_code_fallback_effective(toggles, users)
        and not admin_login_path_exists(toggles, users)
    )


def validate_policy_change(new_policy: dict, active_users: list[dict]) -> None:
    """Validate that a proposed policy does not lock out all administrators or disable all auth methods."""
    from . import users

    # Bare SAML/OIDC account ids are claimed by the issuer configured NOW, before this change can switch it.
    users.migrate_federated_ids()
    pol = _normalize_policy(new_policy)
    toggles = pol["toggles"]
    active_admins = [
        u for u in active_users
        if u.get("active", True) and u.get("role") == "administrator"
    ]

    if toggles["multiuser_login"]:
        if not active_admins:
            raise PolicyError("Cannot enable multiuser_login without at least one active administrator")
        if not (toggles["local_accounts"] or toggles["ldap_sso"] or toggles["saml_sso"] or toggles.get("oidc_sso")):
            raise PolicyError(
                "Cannot enable multiuser_login when all authentication methods (local_accounts, ldap_sso, saml_sso, oidc_sso) are disabled"
            )

    if not toggles["setup_code_fallback"] and not active_admins:
        raise PolicyError("Cannot disable setup_code_fallback without at least one active administrator")

    if admin_login_lost(toggles, active_users):
        raise PolicyError(
            "Cannot save a policy under which no active administrator can sign in "
            "(turn on local_accounts or setup_code_fallback, or keep an administrator on an enabled sign-in method)"
        )

    from . import rbac

    for sec in ("ldap", "saml", "oidc"):
        sec_cfg = pol[sec]
        mapped = [sec_cfg.get("default_role") or ""]
        mapped.extend(str(v) for v in (sec_cfg.get("group_map") or {}).values())
        mapped.extend(str(r.get("role") or "") for r in (sec_cfg.get("group_rules") or []) if isinstance(r, dict))
        for role_id in mapped:
            if role_id.strip() and rbac.is_admin_role(role_id.strip()):
                raise PolicyError(f"{sec} cannot map directory or SSO users to the administrator-class role {role_id.strip()!r}")

    problem = device_role_problem(pol.get("devices") or {})
    if problem:
        raise PolicyError(problem)

    from . import egress                # P10: an endpoint written as this machine or a refused address class
    for what, host in egress.endpoints(pol):
        why = egress.host_refused(host)
        if why:
            raise PolicyError(f"{what}: {host!r} is {why}, which enterprise egress may not reach")

    if toggles["saml_sso"] and not str(pol["saml"].get("idp_entity_id") or "").strip():
        raise PolicyError("Cannot enable saml_sso without idp_entity_id (the IdP entity ID every assertion's Issuer must match)")

    if toggles.get("mtls_enabled") and not demo.is_on():
        if not (config.paths().etc / "enterprise" / "mtls_ca.pem").is_file():
            raise PolicyError("Cannot enable mtls_enabled without an installed Enterprise CA bundle (mtls_ca.pem)")


# I4 (F-006): once an active administrator account exists, the setup code stops being an administrator
# credential under multi-user login; only `sudo spoolwarden enterprise setup-code-fallback on` at the Hub turns it
# back on (break-glass). This default is the one place that choice lives.
SETUP_CODE_FALLBACK_AFTER_ADMIN = False


def _setup_code_fallback_path() -> Path:
    """The break-glass switch: written by root only (the command line), read by the kit server and the helper."""
    return config.paths().etc / "enterprise" / "setup_code_fallback"     # never the demo's folder


def setup_code_fallback_break_glass() -> bool | None:
    """True / False as the root command line last set it, None when it never did (the default applies)."""
    try:
        raw = _read_nofollow(_setup_code_fallback_path(), max_bytes=64)
    except OSError:
        return None
    text = raw.decode("ascii", "replace").strip().lower()
    return True if text == "on" else False if text == "off" else None


def set_setup_code_fallback_break_glass(on: bool) -> None:
    """Root command line only: the directory is root's, so the kit server cannot write this file."""
    _write_atomic(_setup_code_fallback_path(), b"on\n" if on else b"off\n", 0o640)


def _active_admin_exists(user_list: list[dict] | None = None) -> bool:
    from . import rbac, users
    try:
        listed = users.list_users() if user_list is None else user_list
    except Exception:  # noqa: BLE001 - an unreadable users store fails closed: as if an administrator existed
        return True
    for u in listed:
        if u.get("active", True) is not True:
            continue
        role = str(u.get("role") or "")
        try:
            admin = role == "administrator" or rbac.is_admin_role(role)
        except Exception:  # noqa: BLE001 - an unreadable roles store fails closed too
            return True
        if admin:
            return True
    return False


def setup_code_fallback_effective(toggles: dict | None = None, user_list: list[dict] | None = None) -> bool:
    """May the setup code stand in for an enterprise login (multi-user login)? The policy toggle can only turn it off;
    while an active administrator exists it is on only when the root command line switched it on (I4)."""
    tg = get_toggles() if toggles is None else toggles
    if not bool(tg.get("setup_code_fallback", DEFAULTS["toggles"]["setup_code_fallback"])):
        return False
    if not _active_admin_exists(user_list):
        return True
    glass = setup_code_fallback_break_glass()
    return SETUP_CODE_FALLBACK_AFTER_ADMIN if glass is None else glass
